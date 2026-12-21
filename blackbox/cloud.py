"""云端副本存储、边云签名鉴权与远程审批转交。

树莓派持有行程时钟与权威写端；云端只保存按设备同步的可追溯副本，
在设备在线时转交收货人审批，失联时禁止远程审批但保留只读查阅。
"""
import argparse
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock
from time import monotonic, time
from uuid import uuid4
import zipfile

from .control import Rejected
from .engine import Decision
from .evidence import EVENT_FIELDS, SAMPLE_FIELDS
from .storage import TRIP_ID, load_trip_metadata, open_readonly, parse_shipment_json, trip_path, utc_now


LOG = logging.getLogger(__name__)
DEVICE_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
HEX_64 = re.compile(r"[0-9a-f]{64}")
NONCE_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
VALID_STATUSES = frozenset({"RUNNING", "COMPLETED", "INTERRUPTED"})
ALLOWED_REMOTE_ACTIONS = frozenset({"grant", "reject"})
SIGNATURE_WINDOW_S = 300
NONCE_TTL_S = SIGNATURE_WINDOW_S * 2
MAX_SAMPLES_BATCH = 500
MAX_EVENTS_BATCH = 500
MAX_DIAGNOSTICS_BATCH = 500
MAX_EDGE_JSON_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
DISK_WARN_BYTES = 512 * 1024 * 1024

# Note: 云端表结构有意单独定义且事件表不带外键，以支持先事件后采样的分级续传，并非重复维护 — 见 docs/decisions/implemented/architecture/2026-12-15-edge-authority.md
CLOUD_TRIP_SCHEMA = """
CREATE TABLE trip (
    id TEXT PRIMARY KEY, name TEXT, source TEXT, replayed_utc TEXT,
    settings_json TEXT, baseline_c REAL, reference_json TEXT,
    status TEXT NOT NULL, started_utc TEXT NOT NULL, ended_utc TEXT,
    last_commit_utc TEXT, last_t_ms INTEGER, sign_requested INTEGER NOT NULL DEFAULT 0,
    grant_until_ms INTEGER, error TEXT, scenario TEXT NOT NULL, hardware_json TEXT,
    request_ms INTEGER, risk_ms INTEGER, shipment_json TEXT
);
CREATE TABLE samples (
    t_ms INTEGER PRIMARY KEY, ax_g REAL, ay_g REAL, az_g REAL, temp_c REAL,
    lid_open INTEGER, button_pressed INTEGER, grant_actor TEXT,
    total_g REAL, tilt_deg REAL, delta_c REAL, decision_json TEXT,
    phase TEXT, led TEXT, buzzer INTEGER
);
CREATE INDEX samples_valid_temp ON samples(t_ms) WHERE temp_c IS NOT NULL;
CREATE TABLE events (
    id INTEGER PRIMARY KEY, t_ms INTEGER NOT NULL,
    kind TEXT NOT NULL, level TEXT NOT NULL, detail TEXT NOT NULL,
    parent1 INTEGER, parent2 INTEGER,
    peak_g REAL, peak_ms INTEGER
);
CREATE TABLE diagnostics (t_ms INTEGER PRIMARY KEY, detail_json TEXT NOT NULL);
"""

SYNC_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    last_seen_utc TEXT NOT NULL,
    mode TEXT NOT NULL,
    lid_closed INTEGER NOT NULL,
    active_trip_id TEXT,
    monitoring_json TEXT,
    backlog_json TEXT,
    disk_free_bytes INTEGER,
    collector_available INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS trip_sync (
    trip_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    sample_min_ms INTEGER,
    sample_max_ms INTEGER,
    sample_count INTEGER NOT NULL DEFAULT 0,
    last_diag_ms INTEGER NOT NULL DEFAULT -1,
    archive_sha256 TEXT,
    archive_size INTEGER,
    archive_mtime_ns INTEGER,
    ended_notified INTEGER NOT NULL DEFAULT 0,
    updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS command_log (
    cmd_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    trip_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_utc TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT
);
CREATE TABLE IF NOT EXISTS used_nonces (
    nonce TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_used_nonces_exp ON used_nonces(expires_at);
"""

SAMPLE_UPSERT = (
    f"INSERT OR IGNORE INTO samples ({', '.join(SAMPLE_FIELDS)}) "
    f"VALUES ({', '.join('?' for _ in SAMPLE_FIELDS)})"
)

EVENT_UPSERT = f"""
INSERT INTO events ({', '.join(EVENT_FIELDS)})
VALUES ({', '.join('?' for _ in EVENT_FIELDS)})
ON CONFLICT(id) DO UPDATE SET
    peak_g = CASE
        WHEN excluded.peak_g IS NOT NULL AND (events.peak_g IS NULL OR excluded.peak_g > events.peak_g)
        THEN excluded.peak_g ELSE events.peak_g END,
    peak_ms = CASE
        WHEN excluded.peak_g IS NOT NULL AND (events.peak_g IS NULL OR excluded.peak_g > events.peak_g)
        THEN excluded.peak_ms ELSE events.peak_ms END
"""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sign_edge_request(secret: bytes, device_id: str, method: str, path: str,
                      timestamp: str, nonce: str, body_sha256: str) -> str:
    canonical = f"{device_id}\n{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_sha256}".encode("utf-8")
    return hmac.digest(secret, canonical, "sha256").hex()


def precheck_edge_headers(secret: bytes, headers, method: str, path: str, *,
                          now: float | None = None, allowed_devices: set[str] | None = None) -> tuple[str, str, str, str]:
    """在读取大请求体前先完成廉价头校验与签名核验，拦截未认证流量。"""
    device_id = headers.get("x-device-id", "")
    timestamp = headers.get("x-timestamp", "")
    nonce = headers.get("x-nonce", "")
    body_hash = headers.get("x-body-sha256", "")
    signature = headers.get("x-signature", "")
    if not DEVICE_ID.fullmatch(device_id):
        raise PermissionError("设备标识无效")
    if allowed_devices is not None and device_id not in allowed_devices:
        raise PermissionError("未授权的设备标识")
    if not timestamp.isascii() or not timestamp.isdecimal():
        raise PermissionError("时间戳无效")
    ts = int(timestamp)
    current = time() if now is None else now
    if abs(current - ts) > SIGNATURE_WINDOW_S:
        raise PermissionError("同步请求时间戳已过期")
    if not NONCE_RE.fullmatch(nonce):
        raise PermissionError("缺少有效的防重放随机数")
    if not HEX_64.fullmatch(body_hash) or not HEX_64.fullmatch(signature):
        raise PermissionError("签名或摘要格式无效")
    expected = sign_edge_request(secret, device_id, method, path, timestamp, nonce, body_hash)
    if not hmac.compare_digest(signature, expected):
        raise PermissionError("设备签名无效")
    return device_id, timestamp, nonce, body_hash


def verify_edge_signature(secret: bytes, headers, method: str, path: str, body: bytes,
                          *, now: float | None = None, allowed_devices: set[str] | None = None) -> tuple[str, str]:
    device_id, _, nonce, body_hash = precheck_edge_headers(
        secret, headers, method, path, now=now, allowed_devices=allowed_devices
    )
    actual_hash = sha256_bytes(body)
    if not hmac.compare_digest(body_hash, actual_hash):
        raise PermissionError("请求体摘要不匹配")
    return device_id, nonce


def load_edge_secret(path_or_env: Path | str) -> bytes:
    if isinstance(path_or_env, Path):
        if os.name == "posix" and path_or_env.stat().st_mode & 0o077:
            raise ValueError("边云共享密钥文件必须仅允许运行用户读写（0600）")
        raw = path_or_env.read_text(encoding="utf-8").strip()
    else:
        raw = path_or_env.strip()
    if len(raw) < 32:
        raise ValueError("边云共享密钥长度至少为 32 个字符")
    return raw.encode("utf-8")


@dataclass
class PendingCommand:
    cmd_id: str
    device_id: str
    actor: str
    action: str
    trip_id: str
    payload: dict
    expires_at: float
    dispatched: bool = False
    expired_unlogged: bool = False
    done: Event = field(default_factory=Event)
    result: dict | None = None


class CloudStore:
    """云端副本库与在线审批转交管理器。"""

    def __init__(self, data_dir: Path, edge_secret: bytes, *,
                 online_timeout_s: float = 5.0, command_ttl_s: float = 12.0,
                 allowed_devices: set[str] | None = None, on_event=None):
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "trips").mkdir(parents=True, exist_ok=True)
        self.edge_secret = edge_secret
        self.online_timeout_s = online_timeout_s
        self.command_ttl_s = command_ttl_s
        self.allowed_devices = allowed_devices
        self.on_event = on_event
        self.lock = Lock()
        self.state_path = self.data_dir / "sync_state.sqlite"
        self._devices_mono: dict[str, float] = {}
        self._device_epochs: dict[str, int] = {}
        self._device_live: dict[str, dict] = {}
        self._mon_progress: dict[tuple[str, str], tuple[int | None, float]] = {}
        self._meta_progress: dict[tuple[str, str], tuple[int | None, bool, int | None, int | None, str, int, float]] = {}
        self._pending: dict[str, PendingCommand] = {}
        with closing(self._open_state()) as db, db:
            db.executescript(SYNC_STATE_SCHEMA)
            self._migrate_state_db(db)

    def _migrate_state_db(self, db):
        device_columns = {r["name"] for r in db.execute("PRAGMA table_info(devices)")}
        if "collector_available" not in device_columns:
            db.execute("ALTER TABLE devices ADD COLUMN collector_available INTEGER NOT NULL DEFAULT 1")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(trip_sync)")}
        if "archive_size" not in columns:
            db.execute("ALTER TABLE trip_sync ADD COLUMN archive_size INTEGER")
        if "archive_mtime_ns" not in columns:
            db.execute("ALTER TABLE trip_sync ADD COLUMN archive_mtime_ns INTEGER")
        if "ended_notified" not in columns:
            db.execute("ALTER TABLE trip_sync ADD COLUMN ended_notified INTEGER NOT NULL DEFAULT 0")
            # 升级旧库时将已结案/中断的历史行程回填为已通知，避免升级后对旧行程集中补发通知
            for row in db.execute("SELECT trip_id FROM trip_sync").fetchall():
                tid = row["trip_id"]
                if not isinstance(tid, str) or not TRIP_ID.fullmatch(tid):
                    continue
                path = trip_path(self.data_dir, tid)
                if not path.is_file():
                    continue
                try:
                    with closing(open_readonly(path)) as tdb:
                        trow = tdb.execute("SELECT status FROM trip WHERE id=?", (tid,)).fetchone()
                    if trow is not None and trow["status"] in ("COMPLETED", "INTERRUPTED"):
                        db.execute("UPDATE trip_sync SET ended_notified=1 WHERE trip_id=?", (tid,))
                except (OSError, sqlite3.Error):
                    continue

    def _open_state(self):
        db = sqlite3.connect(self.state_path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def precheck_device(self, headers, method: str, path: str, *, now: float | None = None) -> tuple[str, str, str]:
        """在读取大请求体前校验设备签名与 nonce 未重放，返回 (device_id, nonce, body_hash)。"""
        current = time() if now is None else now
        device_id, _, nonce, body_hash = precheck_edge_headers(
            self.edge_secret, headers, method, path, now=current, allowed_devices=self.allowed_devices
        )
        current_int = int(current)
        with self.lock:
            with closing(self._open_state()) as db:
                if db.execute("SELECT 1 FROM used_nonces WHERE nonce=? AND expires_at >= ?",
                              (nonce, current_int)).fetchone():
                    raise PermissionError("检测到重放请求")
        return device_id, nonce, body_hash

    def consume_nonce(self, nonce: str, *, now: float | None = None):
        current_int = int(time() if now is None else now)
        expires_at = current_int + NONCE_TTL_S
        with self.lock:
            with closing(self._open_state()) as db, db:
                db.execute("DELETE FROM used_nonces WHERE expires_at < ?", (current_int,))
                cur = db.execute("INSERT OR IGNORE INTO used_nonces (nonce, expires_at) VALUES (?, ?)",
                                 (nonce, expires_at))
                if cur.rowcount == 0:
                    raise PermissionError("检测到重放请求")

    def verify_device(self, headers, method: str, path: str, body: bytes, *, now: float | None = None) -> str:
        current = time() if now is None else now
        device_id, nonce = verify_edge_signature(
            self.edge_secret, headers, method, path, body, now=current, allowed_devices=self.allowed_devices
        )
        self.consume_nonce(nonce, now=current)
        return device_id

    def _check_trip_owner(self, sdb, trip_id: str, device_id: str):
        row = sdb.execute("SELECT device_id FROM trip_sync WHERE trip_id=?", (trip_id,)).fetchone()
        if row is not None and row["device_id"] != device_id:
            raise PermissionError("行程已归属其他设备")

    def _ensure_trip_db(self, trip_id: str) -> Path:
        if not TRIP_ID.fullmatch(trip_id):
            raise ValueError("行程编号无效")
        path = trip_path(self.data_dir, trip_id)
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            staging = path.with_suffix(".creating")
            for suffix in ("", "-wal", "-shm", "-journal"):
                staging.with_name(staging.name + suffix).unlink(missing_ok=True)
            with closing(sqlite3.connect(staging, timeout=5)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(CLOUD_TRIP_SCHEMA)
                db.execute("PRAGMA user_version=1")
            staging.rename(path)
        return path

    def _emit(self, event_type: str, payload: dict):
        if self.on_event is not None:
            try:
                self.on_event(event_type, payload)
            except Exception:
                LOG.exception("云端事件通知钩子执行失败（不影响副本落盘）")

    def _enrich_device_locked(self, row, current: float) -> dict:
        info = dict(row)
        seen_mono = self._devices_mono.get(info["device_id"])
        online = seen_mono is not None and (current - seen_mono) <= self.online_timeout_s
        collector_available = bool(info.get("collector_available", 1))
        info["online"] = online
        info["epoch"] = self._device_epochs.get(info["device_id"], 0)
        info["collector_available"] = collector_available
        info["monitoring"] = (
            json.loads(info["monitoring_json"])
            if collector_available and info.get("monitoring_json")
            else None
        )
        if not collector_available:
            info["active_trip_id"] = None
        info["backlog"] = json.loads(info["backlog_json"]) if info.get("backlog_json") else {}
        disk_free = info.get("disk_free_bytes")
        info["disk_low"] = disk_free is not None and disk_free < DISK_WARN_BYTES
        return info

    def _list_devices_locked(self, current: float) -> list[dict]:
        with closing(self._open_state()) as db:
            rows = db.execute("SELECT * FROM devices ORDER BY last_seen_utc DESC").fetchall()
        return [self._enrich_device_locked(r, current) for r in rows]

    def check_device_online(self, device_id: str | None = None, *, now: float | None = None) -> tuple[bool, dict | None]:
        current = monotonic() if now is None else now
        with self.lock:
            if device_id is None:
                devices = self._list_devices_locked(current)
                if not devices:
                    return False, None
                chosen = next((d for d in devices if d["online"]), devices[0])
                return chosen["online"], chosen
            with closing(self._open_state()) as db:
                row = db.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
            if row is None:
                return False, None
            info = self._enrich_device_locked(row, current)
            return info["online"], info

    def mode_summary(self, *, now: float | None = None) -> dict:
        current = monotonic() if now is None else now
        with self.lock:
            devices = self._list_devices_locked(current)
        if not devices:
            return {"device_online": False, "last_sync_utc": None, "disk_low": False}
        online_devices = [d for d in devices if d["online"]]
        any_online = bool(online_devices)
        last_sync_utc = max((d["last_seen_utc"] for d in devices if d.get("last_seen_utc")), default=None)
        pool = online_devices if any_online else devices
        disk_low = any(d["disk_low"] for d in pool)
        return {"device_online": any_online, "last_sync_utc": last_sync_utc, "disk_low": disk_low}

    @staticmethod
    def _build_expire_outcome(dispatched: bool) -> tuple[str, dict]:
        if dispatched:
            return "TIMEOUT", {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": True,
                "command_status": "TIMEOUT",
                "message": "设备未在时限内回执，请先核对本趟最新记录",
            }
        return "EXPIRED", {
            "ok": False,
            "unavailable": True,
            "outcome_unknown": False,
            "command_status": "EXPIRED",
            "message": "审批请求已过期，未发往设备",
        }

    def _stage_expire_command_in_tx(self, db, cmd_id: str, cmd: PendingCommand) -> tuple[str, dict] | None:
        """在打开的事务中尝试落库过期/超时终态，返回 ('publish', res) 或 ('drop', res)；失败抛异常由事务回滚。"""
        status, res = self._build_expire_outcome(cmd.dispatched)
        cur = db.execute(
            "UPDATE command_log SET status=?, result_json=? WHERE cmd_id=? AND status IN ('PENDING', 'DISPATCHED')",
            (status, json.dumps(res, ensure_ascii=False), cmd_id),
        )
        if cur.rowcount == 1:
            return ("publish", res)
        row = db.execute("SELECT status, result_json FROM command_log WHERE cmd_id=?", (cmd_id,)).fetchone()
        if row is not None and row["status"] == "COMPLETED":
            existing = None
            if row["result_json"]:
                try:
                    existing = json.loads(row["result_json"])
                except ValueError:
                    existing = None
            return ("publish", existing if isinstance(existing, dict) else res)
        if row is not None and row["status"] in ("EXPIRED", "TIMEOUT"):
            return ("drop", res)
        raise sqlite3.OperationalError(f"命令 {cmd_id} 到期状态更新行数异常（rowcount={cur.rowcount}）")

    def _expire_command_on_timeout_locked(self, cmd_id: str, cmd: PendingCommand) -> dict:
        """等待线程超时后落库终态，仅在事务提交后发布结果并移出 _pending；写失败时禁止再派发。"""
        try:
            with closing(self._open_state()) as db, db:
                staged = self._stage_expire_command_in_tx(db, cmd_id, cmd)
        except (sqlite3.Error, OSError) as error:
            cmd.expired_unlogged = True
            LOG.warning("命令到期落库失败（stage=expire, cmd_id=%s）：%s", cmd_id, type(error).__name__)
            if cmd.dispatched:
                return {
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": True,
                    "message": "审批服务暂时不可用，请先核对本趟最新记录",
                }
            return {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": "审批服务暂时不可用，命令未发出",
            }
        self._pending.pop(cmd_id, None)
        res = staged[1]
        cmd.result = res
        cmd.done.set()
        return res

    def heartbeat(self, device_id: str, payload: dict, *, now: float | None = None) -> dict:
        current = monotonic() if now is None else now
        mode = payload.get("mode", "simulator")
        if mode not in ("simulator", "hardware", "unknown"):
            raise ValueError("设备模式无效")
        collector_available = payload.get("collector_available", True)
        if type(collector_available) is not bool:
            raise ValueError("采集器可用状态须为布尔值")
        lid_closed = bool(payload.get("lid_closed", False)) if collector_available else False
        monitoring = payload.get("monitoring") if collector_available else None
        if monitoring is not None and not isinstance(monitoring, dict):
            raise ValueError("监测摘要格式无效")
        if monitoring is not None and monitoring.get("scenario") == "experiment":
            monitoring = None
        active_trip_id = monitoring.get("trip_id") if monitoring else None
        if active_trip_id is not None and not TRIP_ID.fullmatch(str(active_trip_id)):
            raise ValueError("活跃行程编号无效")
        backlog = payload.get("backlog")
        if backlog is not None and not isinstance(backlog, dict):
            raise ValueError("积压信息格式无效")
        disk_free = payload.get("disk_free_bytes")
        if disk_free is not None and (type(disk_free) is not int or disk_free < 0):
            raise ValueError("磁盘余量无效")

        commands_to_send = []
        with self.lock:
            next_epoch = self._device_epochs.get(device_id, 0) + 1
            now_utc = utc_now()
            staged_expired: list[tuple[str, PendingCommand, dict | None]] = []
            staged_dispatched: list[tuple[PendingCommand, dict]] = []
            with closing(self._open_state()) as db, db:
                db.execute(
                    """INSERT INTO devices (device_id, last_seen_utc, mode, lid_closed,
                       active_trip_id, monitoring_json, backlog_json, disk_free_bytes, collector_available)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(device_id) DO UPDATE SET
                         last_seen_utc=excluded.last_seen_utc,
                         mode=excluded.mode,
                         lid_closed=excluded.lid_closed,
                         active_trip_id=excluded.active_trip_id,
                         monitoring_json=excluded.monitoring_json,
                         backlog_json=excluded.backlog_json,
                         disk_free_bytes=excluded.disk_free_bytes,
                         collector_available=excluded.collector_available""",
                    (device_id, now_utc, mode, int(lid_closed), active_trip_id,
                     json.dumps(monitoring, ensure_ascii=False) if monitoring is not None else None,
                     json.dumps(backlog or {}, ensure_ascii=False), disk_free, int(collector_available)),
                )
                for cmd_id, cmd in list(self._pending.items()):
                    if cmd.expired_unlogged:
                        # 先前到期写库失败的命令只补记终态，绝不再派发
                        row = db.execute("SELECT status FROM command_log WHERE cmd_id=?", (cmd_id,)).fetchone()
                        if row is None or row["status"] in ("COMPLETED", "EXPIRED", "TIMEOUT"):
                            staged_expired.append((cmd_id, cmd, None))
                        else:
                            outcome = self._stage_expire_command_in_tx(db, cmd_id, cmd)
                            staged_expired.append((cmd_id, cmd, outcome[1] if outcome[0] == "publish" else None))
                    elif current >= cmd.expires_at:
                        outcome = self._stage_expire_command_in_tx(db, cmd_id, cmd)
                        staged_expired.append((cmd_id, cmd, outcome[1] if outcome[0] == "publish" else None))
                    elif (
                        cmd.device_id == device_id
                        and not cmd.dispatched
                        and collector_available
                        and active_trip_id == cmd.trip_id
                    ):
                        cur = db.execute(
                            "UPDATE command_log SET status='DISPATCHED' WHERE cmd_id=? AND status='PENDING'",
                            (cmd_id,),
                        )
                        if cur.rowcount != 1:
                            raise sqlite3.OperationalError(f"命令 {cmd_id} 派发状态更新异常（rowcount={cur.rowcount}）")
                        remaining_ms = max(0, int((cmd.expires_at - current) * 1000))
                        staged_dispatched.append((cmd, {
                            "cmd_id": cmd.cmd_id,
                            "actor": cmd.actor,
                            "action": cmd.action,
                            "trip_id": cmd.trip_id,
                            "payload": cmd.payload,
                            "ttl_remaining_ms": remaining_ms,
                        }))
            # 整批事务成功提交后，才统一发布内存在线态、监测进度、到期唤醒与待发命令列表
            self._devices_mono[device_id] = current
            self._device_epochs[device_id] = next_epoch
            self._device_live[device_id] = {
                "device_id": device_id,
                "collector_available": collector_available,
                "monitoring": dict(monitoring) if monitoring is not None else None,
                "active_trip_id": active_trip_id,
            }
            if collector_available and monitoring is not None and active_trip_id is not None:
                mon_t = monitoring.get("t_ms")
                mon_t_val = mon_t if type(mon_t) is int and mon_t >= 0 else None
                key = (device_id, active_trip_id)
                prev_mon = self._mon_progress.get(key)
                if prev_mon is None:
                    self._mon_progress[key] = (mon_t_val, current)
                elif mon_t_val is not None and (prev_mon[0] is None or mon_t_val > prev_mon[0]):
                    self._mon_progress[key] = (mon_t_val, current)
            for cmd_id, cmd, res in staged_expired:
                self._pending.pop(cmd_id, None)
                if res is not None and not cmd.done.is_set():
                    cmd.result = res
                    cmd.done.set()
            for cmd, item in staged_dispatched:
                cmd.dispatched = True
                commands_to_send.append(item)
        self._emit("device_heartbeat", {"device_id": device_id, "utc": now_utc, "epoch": next_epoch})
        return {"ok": True, "server_utc": now_utc, "commands": commands_to_send}

    def sync_trip(self, device_id: str, payload: dict) -> dict:
        trip = payload.get("trip")
        if not isinstance(trip, dict):
            raise ValueError("缺少行程元数据")
        trip_id = trip.get("id")
        if not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
            raise ValueError("行程编号无效")
        if trip.get("scenario") == "experiment":
            raise ValueError("隔离实验数据不得同步至正式云端")
        new_status = trip.get("status") or "RUNNING"
        if new_status not in VALID_STATUSES:
            raise ValueError("行程状态无效")
        new_last_t = trip.get("last_t_ms")
        if new_last_t is not None and (type(new_last_t) is not int or new_last_t < 0):
            raise ValueError("行程时间戳无效")
        events = payload.get("events", [])
        diagnostics = payload.get("diagnostics", [])
        if not isinstance(events, list) or not isinstance(diagnostics, list):
            raise ValueError("事件或诊断列表格式无效")
        if len(events) > MAX_EVENTS_BATCH or len(diagnostics) > MAX_DIAGNOSTICS_BATCH:
            raise ValueError("单批事件或诊断数量超限")
        events_complete = payload.get("events_complete", True)
        if type(events_complete) is not bool:
            raise ValueError("events_complete 必须是布尔值")
        parse_shipment_json(trip.get("shipment_json"))
        raw_settings = trip.get("settings_json")
        if raw_settings is not None and raw_settings != "":
            if not isinstance(raw_settings, str):
                raise ValueError("settings_json 格式无效")
            parsed_settings = json.loads(raw_settings)
            if not isinstance(parsed_settings, dict):
                raise ValueError("settings_json 必须是 JSON 对象")

        with self.lock:
            with closing(self._open_state()) as sdb:
                self._check_trip_owner(sdb, trip_id, device_id)
            path = self._ensure_trip_db(trip_id)
            with closing(sqlite3.connect(path, timeout=5)) as db, db:
                db.row_factory = sqlite3.Row
                existing = db.execute("SELECT status, last_t_ms FROM trip WHERE id=?", (trip_id,)).fetchone()
                if existing is None:
                    db.execute(
                        """INSERT INTO trip (
                            id, name, source, replayed_utc, settings_json, baseline_c, reference_json,
                            status, started_utc, ended_utc, last_commit_utc, last_t_ms,
                            sign_requested, grant_until_ms, error, scenario, hardware_json,
                            request_ms, risk_ms, shipment_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            trip_id, trip.get("name") or "运输记录", trip.get("source") or "simulator",
                            trip.get("replayed_utc"), trip.get("settings_json"), trip.get("baseline_c"),
                            trip.get("reference_json"), new_status, trip.get("started_utc") or utc_now(),
                            trip.get("ended_utc"), trip.get("last_commit_utc"), new_last_t,
                            int(trip.get("sign_requested") or 0), trip.get("grant_until_ms"),
                            trip.get("error"), trip.get("scenario") or "manual", trip.get("hardware_json"),
                            trip.get("request_ms"), trip.get("risk_ms"), trip.get("shipment_json"),
                        ),
                    )
                else:
                    ex_status = existing["status"]
                    ex_last_t = existing["last_t_ms"]
                    # 终态单调：已终态不被回退；运行态推进或进入终态时 last_t_ms 不得回退
                    if ex_status == "RUNNING":
                        merged_last_t = new_last_t
                        if ex_last_t is not None and (merged_last_t is None or merged_last_t < ex_last_t):
                            merged_last_t = ex_last_t
                        if new_status != "RUNNING" or ex_last_t is None or (new_last_t is not None and new_last_t >= ex_last_t):
                            db.execute(
                                """UPDATE trip SET
                                    baseline_c=?, reference_json=?, status=?, ended_utc=?,
                                    last_commit_utc=?, last_t_ms=?, sign_requested=?,
                                    grant_until_ms=?, error=?, request_ms=?, risk_ms=?, shipment_json=?
                                   WHERE id=?""",
                                (
                                    trip.get("baseline_c"), trip.get("reference_json"), new_status,
                                    trip.get("ended_utc"), trip.get("last_commit_utc"), merged_last_t,
                                    int(trip.get("sign_requested") or 0), trip.get("grant_until_ms"),
                                    trip.get("error"), trip.get("request_ms"), trip.get("risk_ms"),
                                    trip.get("shipment_json"), trip_id,
                                ),
                            )

                effective_trip = dict(db.execute("SELECT * FROM trip WHERE id=?", (trip_id,)).fetchone())

                for event in events:
                    if not isinstance(event, dict) or type(event.get("id")) is not int:
                        raise ValueError("事件记录无效")
                incoming_ids = list({ev["id"] for ev in events})
                existing_events: set[int] = set()
                for offset in range(0, len(incoming_ids), 500):
                    chunk = incoming_ids[offset:offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    existing_events.update(
                        r["id"] for r in db.execute(f"SELECT id FROM events WHERE id IN ({placeholders})", chunk)
                    )
                new_event_rows = []
                for event in events:
                    row = tuple(event.get(k) for k in EVENT_FIELDS)
                    db.execute(EVENT_UPSERT, row)
                    if event["id"] not in existing_events:
                        existing_events.add(event["id"])
                        new_event_rows.append(event)

                max_diag_ms = -1
                for diag in diagnostics:
                    if not isinstance(diag, dict) or type(diag.get("t_ms")) is not int:
                        raise ValueError("诊断记录无效")
                    detail_json = diag.get("detail_json")
                    if not isinstance(detail_json, str):
                        detail_json = json.dumps(detail_json, ensure_ascii=False)
                    db.execute("INSERT OR IGNORE INTO diagnostics VALUES (?, ?)", (diag["t_ms"], detail_json))
                    if diag["t_ms"] > max_diag_ms:
                        max_diag_ms = diag["t_ms"]

                final_events, max_event_id = db.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM events"
                ).fetchone()

            eff_status = effective_trip["status"]
            should_emit_started = existing is None and eff_status == "RUNNING"
            now_utc = utc_now()
            with closing(self._open_state()) as sdb, sdb:
                sync_row = sdb.execute(
                    "SELECT ended_notified FROM trip_sync WHERE trip_id=?", (trip_id,)
                ).fetchone()
                prev_ended_notified = int(sync_row["ended_notified"]) if sync_row is not None else 0
                should_emit_ended = (
                    new_status in ("COMPLETED", "INTERRUPTED")
                    and eff_status in ("COMPLETED", "INTERRUPTED")
                    and events_complete
                    and not prev_ended_notified
                )
                ended_flag = 1 if (prev_ended_notified or should_emit_ended) else 0
                sdb.execute(
                    """INSERT INTO trip_sync (trip_id, device_id, last_diag_ms, ended_notified, updated_utc)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(trip_id) DO UPDATE SET
                         last_diag_ms=MAX(trip_sync.last_diag_ms, excluded.last_diag_ms),
                         ended_notified=MAX(trip_sync.ended_notified, excluded.ended_notified),
                         updated_utc=excluded.updated_utc""",
                    (trip_id, device_id, max_diag_ms, ended_flag, now_utc),
                )
            # 事务提交成功后，以传入批次自身版本对比内存与库内基线，防止迟到旧批次或重启后首包旧批次污染进度
            meta_key = (device_id, trip_id)
            eff_last_t = effective_trip.get("last_t_ms")
            eff_req = effective_trip.get("request_ms")
            eff_risk = effective_trip.get("risk_ms")
            prev_meta = self._meta_progress.get(meta_key)
            meta_now = monotonic()
            in_ver = (1 if new_status != "RUNNING" else 0, -1 if new_last_t is None else new_last_t)
            db_ver = (
                (1 if existing["status"] != "RUNNING" else 0, -1 if existing["last_t_ms"] is None else existing["last_t_ms"])
                if existing is not None
                else None
            )
            if prev_meta is None:
                # 云端重启后首包若严格落后于库内已有版本，绝不将其登记为最新可信进度
                if db_ver is None or in_ver >= db_ver:
                    self._meta_progress[meta_key] = (
                        eff_last_t, events_complete, eff_req, eff_risk, eff_status, max_event_id, meta_now,
                    )
            else:
                prev_t, prev_complete, prev_req, prev_risk, prev_st, prev_ev, prev_mono = prev_meta
                mem_ver = (1 if prev_st != "RUNNING" else 0, -1 if prev_t is None else prev_t)
                min_accepted_ver = max(mem_ver, db_ver) if db_ver is not None else mem_ver
                if in_ver < min_accepted_ver:
                    # 迟到旧批次不得改写新版本的事件完整度、审批快照或新鲜度
                    self._meta_progress[meta_key] = (
                        prev_t, prev_complete, prev_req, prev_risk, prev_st, max(prev_ev, max_event_id), prev_mono,
                    )
                elif in_ver > mem_ver:
                    # 传入版本高于内存已接受版本（含双库部分提交后 in_ver == db_ver 的重试），必须采用本批自身的 events_complete
                    self._meta_progress[meta_key] = (
                        eff_last_t, events_complete, eff_req, eff_risk, eff_status, max(prev_ev, max_event_id), meta_now,
                    )
                else:
                    # 仅当传入版本与内存已接受版本相同时，允许 events_complete 单向 False -> True；重复完整批次不刷新新鲜度
                    next_complete = prev_complete or events_complete
                    progressed = (
                        eff_req != prev_req
                        or eff_risk != prev_risk
                        or eff_status != prev_st
                        or max_event_id > prev_ev
                        or (next_complete and not prev_complete)
                    )
                    next_mono = meta_now if progressed else prev_mono
                    self._meta_progress[meta_key] = (
                        eff_last_t, next_complete, eff_req, eff_risk, eff_status, max(prev_ev, max_event_id), next_mono,
                    )

        if should_emit_started:
            self._emit("trip_started", {"device_id": device_id, "trip_id": trip_id, "trip": effective_trip})
        for event in new_event_rows:
            self._emit("trip_event", {"device_id": device_id, "trip_id": trip_id, "trip": effective_trip, "event": event})
        if should_emit_ended:
            self._emit("trip_ended", {"device_id": device_id, "trip_id": trip_id, "trip": effective_trip, "status": eff_status})
        return {
            "ok": True,
            "trip_id": trip_id,
            "events_total": final_events,
            "max_event_id": max_event_id,
            "last_diag_ms": max_diag_ms,
        }

    def sync_samples(self, device_id: str, payload: dict) -> dict:
        trip_id = payload.get("trip_id")
        if not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
            raise ValueError("行程编号无效")
        samples = payload.get("samples")
        if not isinstance(samples, list) or len(samples) > MAX_SAMPLES_BATCH:
            raise ValueError("采样批次格式或数量无效")
        rows = []
        for item in samples:
            if isinstance(item, dict):
                row = tuple(item.get(k) for k in SAMPLE_FIELDS)
            elif isinstance(item, list) and len(item) == len(SAMPLE_FIELDS):
                row = tuple(item)
            else:
                raise ValueError("采样帧字段无效")
            if type(row[0]) is not int or row[0] < 0:
                raise ValueError("采样时间戳无效")
            rows.append(row)

        with self.lock:
            with closing(self._open_state()) as sdb:
                self._check_trip_owner(sdb, trip_id, device_id)
            path = trip_path(self.data_dir, trip_id)
            if not path.is_file():
                raise LookupError("行程元数据尚未同步")
            with closing(sqlite3.connect(path, timeout=5)) as db, db:
                db.executemany(SAMPLE_UPSERT, rows)
                min_ms, max_ms, count = db.execute(
                    "SELECT (SELECT MIN(t_ms) FROM samples), "
                    "(SELECT MAX(t_ms) FROM samples), "
                    "(SELECT COUNT(*) FROM samples)"
                ).fetchone()
            now_utc = utc_now()
            with closing(self._open_state()) as sdb, sdb:
                sdb.execute(
                    """INSERT INTO trip_sync (trip_id, device_id, sample_min_ms, sample_max_ms, sample_count, updated_utc)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(trip_id) DO UPDATE SET
                         sample_min_ms=excluded.sample_min_ms,
                         sample_max_ms=excluded.sample_max_ms,
                         sample_count=excluded.sample_count,
                         updated_utc=excluded.updated_utc""",
                    (trip_id, device_id, min_ms, max_ms, count, now_utc),
                )
        ack_ms = max((r[0] for r in rows), default=-1)
        return {"ok": True, "trip_id": trip_id, "ack_t_ms": ack_ms, "sample_count": count,
                "sample_min_ms": min_ms, "sample_max_ms": max_ms}

    def _resolve_existing_archive_sha(self, trip_id: str, archive: Path) -> tuple[str, int, int] | None:
        """读取已有归档摘要；优先命中缓存版本，未命中时在锁外计算 SHA-256。"""
        for _ in range(2):
            try:
                st = archive.stat()
            except FileNotFoundError:
                return None
            with self.lock:
                with closing(self._open_state()) as sdb:
                    row = sdb.execute(
                        "SELECT archive_sha256, archive_size, archive_mtime_ns FROM trip_sync WHERE trip_id=?",
                        (trip_id,),
                    ).fetchone()
            if (
                row is not None
                and row["archive_sha256"]
                and row["archive_size"] == st.st_size
                and row["archive_mtime_ns"] == st.st_mtime_ns
            ):
                return row["archive_sha256"], st.st_size, st.st_mtime_ns
            try:
                digest = sha256_file(archive)
                st2 = archive.stat()
            except FileNotFoundError:
                return None
            if st2.st_size == st.st_size and st2.st_mtime_ns == st.st_mtime_ns:
                return digest, st2.st_size, st2.st_mtime_ns
        st_final = archive.stat()
        return sha256_file(archive), st_final.st_size, st_final.st_mtime_ns

    def precheck_archive(self, device_id: str, trip_id: str, expected_sha256: str,
                         signed_hash: str | None = None) -> dict:
        """接收归档流之前校验编号、摘要格式、归属、结案态及已有归档冲突。"""
        if not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
            raise ValueError("行程编号无效")
        if not isinstance(expected_sha256, str) or not HEX_64.fullmatch(expected_sha256):
            raise ValueError("归档包 SHA-256 格式无效")
        if signed_hash is not None and not hmac.compare_digest(signed_hash, expected_sha256):
            raise ValueError("归档包摘要与签名摘要不一致")

        with self.lock:
            with closing(self._open_state()) as sdb:
                self._check_trip_owner(sdb, trip_id, device_id)
            path = trip_path(self.data_dir, trip_id)
            if not path.is_file():
                raise LookupError("行程元数据尚未同步")
            with closing(open_readonly(path)) as db:
                row = db.execute("SELECT status FROM trip WHERE id=?", (trip_id,)).fetchone()
                if row is None or row[0] != "COMPLETED":
                    raise ValueError("仅已结案的行程允许上传归档包")
            archive = path.parent / "evidence.zip"

        existing = self._resolve_existing_archive_sha(trip_id, archive)
        if existing is not None and not hmac.compare_digest(existing[0], expected_sha256):
            raise ValueError("行程归档已存在且摘要不符，拒绝覆盖")
        return {"ok": True, "already_present": existing is not None}

    def sync_archive_file(self, device_id: str, trip_id: str, temp_path: Path,
                          actual_sha256: str, expected_sha256: str) -> dict:
        """从已流式落盘的临时文件校验并发布归档包（校验合法 ZIP、已完成态、防覆盖）。"""
        if not TRIP_ID.fullmatch(trip_id):
            raise ValueError("行程编号无效")
        size = temp_path.stat().st_size
        if size == 0 or size > MAX_ARCHIVE_BYTES:
            raise ValueError("归档包大小无效")
        if not HEX_64.fullmatch(expected_sha256) or not hmac.compare_digest(actual_sha256, expected_sha256):
            raise ValueError("归档包 SHA-256 校验失败")
        try:
            with zipfile.ZipFile(temp_path, "r") as bundle:
                if bundle.testzip() is not None or "trip.sqlite" not in bundle.namelist():
                    raise ValueError("归档包不是有效的证据 ZIP")
        except zipfile.BadZipFile as error:
            raise ValueError("归档包 ZIP 结构损坏") from error

        path = trip_path(self.data_dir, trip_id)
        archive = path.parent / "evidence.zip"
        cached_existing = self._resolve_existing_archive_sha(trip_id, archive)

        for _ in range(3):
            need_rehash = False
            with self.lock:
                with closing(self._open_state()) as sdb:
                    self._check_trip_owner(sdb, trip_id, device_id)
                if not path.is_file():
                    raise LookupError("行程元数据尚未同步")
                with closing(open_readonly(path)) as db:
                    row = db.execute("SELECT status FROM trip WHERE id=?", (trip_id,)).fetchone()
                    if row is None or row[0] != "COMPLETED":
                        raise ValueError("仅已结案的行程允许上传归档包")
                duplicate = False
                if archive.is_file():
                    st = archive.stat()
                    if (
                        cached_existing is not None
                        and cached_existing[1] == st.st_size
                        and cached_existing[2] == st.st_mtime_ns
                    ):
                        existing_sha = cached_existing[0]
                    else:
                        need_rehash = True
                if not need_rehash:
                    if archive.is_file():
                        if not hmac.compare_digest(existing_sha, actual_sha256):
                            raise ValueError("行程归档已存在且摘要不符，拒绝覆盖")
                        duplicate = True
                        pub_st = archive.stat()
                    else:
                        temp_path.replace(archive)
                        pub_st = archive.stat()
                    now_utc = utc_now()
                    with closing(self._open_state()) as sdb, sdb:
                        sdb.execute(
                            """INSERT INTO trip_sync (
                                   trip_id, device_id, archive_sha256, archive_size, archive_mtime_ns, updated_utc
                               ) VALUES (?, ?, ?, ?, ?, ?)
                               ON CONFLICT(trip_id) DO UPDATE SET
                                 archive_sha256=excluded.archive_sha256,
                                 archive_size=excluded.archive_size,
                                 archive_mtime_ns=excluded.archive_mtime_ns,
                                 updated_utc=excluded.updated_utc""",
                            (trip_id, device_id, actual_sha256, pub_st.st_size, pub_st.st_mtime_ns, now_utc),
                        )
                    return {"ok": True, "trip_id": trip_id, "sha256": actual_sha256, "duplicate": duplicate}
            cached_existing = self._resolve_existing_archive_sha(trip_id, archive)
        raise ValueError("归档文件在发布期间持续变动，请重试")

    def sync_archive(self, device_id: str, trip_id: str, data: bytes, expected_sha256: str) -> dict:
        self.precheck_archive(device_id, trip_id, expected_sha256)
        path = trip_path(self.data_dir, trip_id)
        tmp = path.parent / f".cloud-{uuid4().hex}.zip"
        try:
            tmp.write_bytes(data)
            return self.sync_archive_file(device_id, trip_id, tmp, sha256_bytes(data), expected_sha256)
        finally:
            tmp.unlink(missing_ok=True)

    def trip_sync_info(self, trip_id: str) -> dict | None:
        with closing(self._open_state()) as db:
            row = db.execute("SELECT * FROM trip_sync WHERE trip_id=?", (trip_id,)).fetchone()
        if row is None:
            return None
        info = dict(row)
        archive = trip_path(self.data_dir, trip_id).parent / "evidence.zip"
        info["archive_ready"] = archive.is_file()
        return info

    def _locate_device_for_trip(self, trip_id: str) -> tuple[bool, dict | None, str | None]:
        """按行程归属定位设备：优先 trip_sync.device_id，否则按 devices.active_trip_id 精确查找。"""
        sync_info = self.trip_sync_info(trip_id)
        if sync_info is not None:
            online, device = self.check_device_online(sync_info["device_id"])
            return online, device, None

        current = monotonic()
        with self.lock:
            devices = self._list_devices_locked(current)
        matches = [d for d in devices if d.get("active_trip_id") == trip_id]
        if len(matches) == 1:
            return matches[0]["online"], matches[0], None
        if len(matches) > 1:
            online_matches = [d for d in matches if d["online"]]
            if len(online_matches) == 1:
                return True, online_matches[0], None
            return False, None, "无法唯一确定该行程所属设备，拒绝远程审批"
        if any(d["online"] for d in devices):
            return False, None, "该行程当前不在设备活跃运行中"
        return False, None, None

    def _evaluate_approval_freshness_locked(
        self, device: dict | None, trip_id: str | None, *, current: float,
        request_ttl_ms: int | None = None, check_trip_file: bool = True,
    ) -> tuple[int, str | None]:
        """在已持有 self.lock 时计算云端远程审批新鲜度，避免二次加锁或持锁扫库。"""
        if device is None or not device.get("online"):
            return 0, "device_offline"
        if not device.get("collector_available", True):
            return 0, "collector_unavailable"
        device_id = device["device_id"]
        hb_mono = self._devices_mono.get(device_id)
        mon_prog = self._mon_progress.get((device_id, trip_id)) if trip_id else None
        meta_prog = self._meta_progress.get((device_id, trip_id)) if trip_id else None
        if hb_mono is None:
            return 0, "device_offline"
        hb_rem = self.online_timeout_s - (current - hb_mono)
        if hb_rem <= 0:
            return 0, "device_offline"
        if not trip_id:
            return max(0, int(hb_rem * 1000)), None

        rem_candidates = [hb_rem]
        if mon_prog is not None and mon_prog[0] is not None:
            mon_rem = self.online_timeout_s - (current - mon_prog[1])
            if mon_rem <= 0:
                return 0, "monitoring_stalled"
            rem_candidates.append(mon_rem)

        path = trip_path(self.data_dir, trip_id)
        if check_trip_file and not path.is_file():
            return 0, "metadata_unavailable"
        if meta_prog is None:
            return 0, "sync_lagging"
        meta_t, events_complete, meta_req, meta_risk, meta_status, _, meta_mono = meta_prog
        if meta_status != "RUNNING":
            return 0, "trip_not_running"
        if not events_complete:
            return 0, "events_incomplete"
        meta_timeout_s = self.online_timeout_s * 2.0
        meta_rem = meta_timeout_s - (current - meta_mono)
        if meta_rem <= 0:
            return 0, "sync_lagging"
        rem_candidates.append(meta_rem)

        monitoring = device.get("monitoring") or {}
        if monitoring.get("trip_id") == trip_id:
            if "request_ms" in monitoring and monitoring.get("request_ms") != meta_req:
                return 0, "version_mismatch"
            if "risk_ms" in monitoring and monitoring.get("risk_ms") != meta_risk:
                return 0, "version_mismatch"
            mon_t = monitoring.get("t_ms")
            if type(mon_t) is int and type(meta_t) is int and mon_t - meta_t > int(meta_timeout_s * 1000):
                return 0, "sync_lagging"
            mon_req = monitoring.get("request_ms")
            if mon_req is not None and type(mon_t) is int:
                ttl_ms = request_ttl_ms
                if ttl_ms is None:
                    try:
                        trip_meta = load_trip_metadata(path)
                        cfg = json.loads(trip_meta.get("settings_json") or "{}")
                        ttl_ms = cfg.get("request_ttl_ms", 300_000) if isinstance(cfg, dict) else 300_000
                    except (OSError, ValueError, sqlite3.Error):
                        return 0, "metadata_unavailable"
                if type(ttl_ms) is int and ttl_ms > 0:
                    req_rem = (mon_req + ttl_ms - mon_t) / 1000.0
                    if req_rem <= 0:
                        return 0, "request_expired"
                    rem_candidates.append(req_rem)

        return max(0, int(min(rem_candidates) * 1000)), None

    def _evaluate_approval_freshness(
        self, device: dict | None, trip_id: str | None, *, now: float | None = None,
    ) -> tuple[int, str | None]:
        """计算云端远程审批新鲜度，返回 (approval_valid_for_ms, approval_block_reason)。"""
        current = monotonic() if now is None else now
        request_ttl_ms = None
        if trip_id:
            path = trip_path(self.data_dir, trip_id)
            if not path.is_file():
                with self.lock:
                    if device is None or not device.get("online"):
                        return 0, "device_offline"
                    if not device.get("collector_available", True):
                        return 0, "collector_unavailable"
                    hb_mono = self._devices_mono.get(device["device_id"])
                    if hb_mono is None or self.online_timeout_s - (current - hb_mono) <= 0:
                        return 0, "device_offline"
                    mon_prog = self._mon_progress.get((device["device_id"], trip_id))
                    if mon_prog is not None and mon_prog[0] is not None and self.online_timeout_s - (current - mon_prog[1]) <= 0:
                        return 0, "monitoring_stalled"
                return 0, "metadata_unavailable"
            monitoring = (device or {}).get("monitoring") or {}
            if monitoring.get("trip_id") == trip_id and monitoring.get("request_ms") is not None:
                try:
                    trip_meta = load_trip_metadata(path)
                    cfg = json.loads(trip_meta.get("settings_json") or "{}")
                    request_ttl_ms = cfg.get("request_ttl_ms", 300_000) if isinstance(cfg, dict) else 300_000
                except (OSError, ValueError, sqlite3.Error):
                    request_ttl_ms = -1
        with self.lock:
            if request_ttl_ms == -1:
                if device is None or not device.get("online"):
                    return 0, "device_offline"
                if not device.get("collector_available", True):
                    return 0, "collector_unavailable"
                hb_mono = self._devices_mono.get(device["device_id"])
                if hb_mono is None or self.online_timeout_s - (current - hb_mono) <= 0:
                    return 0, "device_offline"
                return 0, "metadata_unavailable"
            return self._evaluate_approval_freshness_locked(
                device, trip_id, current=current, request_ttl_ms=request_ttl_ms, check_trip_file=False,
            )

    @staticmethod
    def _check_approval_versions(monitoring: dict, trip_meta: dict, action: str, data: dict) -> dict | None:
        """严格校验审批请求版本号（request_ms）与批准风险版本号（risk_ms）；reject 不校验风险。"""
        req_ms = data["request_ms"]
        if "request_ms" in monitoring:
            if monitoring["request_ms"] != req_ms:
                return {"ok": False, "message": "当前没有匹配的活跃签收申请"}
        else:
            if trip_meta.get("request_ms") != req_ms:
                return {"ok": False, "message": "当前没有匹配的活跃签收申请"}
        if action == "grant":
            req_risk = data.get("risk_ms")
            if "risk_ms" in monitoring:
                if monitoring["risk_ms"] != req_risk:
                    return {"ok": False, "message": "风险版本已更新，请先刷新并重新确认风险"}
            else:
                if trip_meta.get("risk_ms") != req_risk:
                    return {"ok": False, "message": "风险版本与副本不一致，请稍后刷新"}
        return None

    @staticmethod
    def _block_reason_response(block_reason: str | None) -> dict | None:
        if block_reason in ("device_offline", "collector_unavailable", "metadata_unavailable",
                            "monitoring_stalled", "sync_lagging", "events_incomplete"):
            reason_messages = {
                "device_offline": "设备已失联，云端暂停远程审批；请在设备所在局域网本地操作",
                "collector_unavailable": "设备本地采集器暂不可用，云端已暂停远程审批；请在现场核查采集器",
                "monitoring_stalled": "设备采集进度停顿，云端已暂停远程审批",
                "sync_lagging": "远程同步滞后，请等待元数据同步追平后再试",
                "events_incomplete": "风险事件摘要尚未同步完整，请稍后再试",
                "metadata_unavailable": "行程元数据暂不可用，命令未发出",
            }
            out = {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "approval_block_reason": block_reason,
                "message": reason_messages.get(block_reason, "设备审批状态暂不可用，命令未发出"),
            }
            if block_reason in ("device_offline", "collector_unavailable"):
                out["device_offline"] = True
            if block_reason == "collector_unavailable":
                out["collector_available"] = False
            return out
        if block_reason in ("version_mismatch", "request_expired", "trip_not_running"):
            return {
                "ok": False,
                "approval_block_reason": block_reason,
                "message": "申请或风险状态已变化，请先刷新本趟记录",
            }
        return None

    def relay_approval(self, actor: str, action: str, data: dict) -> dict:
        """在设备在线时转交收货人审批（grant/reject）；设备离线或归属未证实则立即拒绝。"""
        if action not in ALLOWED_REMOTE_ACTIONS:
            raise Rejected("云端仅允许转交签收审批（grant/reject）")
        if actor in ("shipper", "visitor"):
            return {"ok": False, "forbidden": True, "message": "仅本趟指定收货人可处理签收审批"}
        trip_id = data.get("trip_id")
        if not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
            raise Rejected("行程编号无效")
        try:
            Decision(action, data.get("request_ms"), data.get("risk_ms"))
        except ValueError as error:
            raise Rejected(str(error)) from error

        try:
            online, device, routing_error = self._locate_device_for_trip(trip_id)
        except (sqlite3.Error, OSError) as error:
            LOG.warning("云端定位行程设备失败（stage=locate_device, trip_id=%s）：%s", trip_id, type(error).__name__)
            return {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": "审批服务暂时不可用，命令未发出",
            }
        if routing_error is not None:
            return {"ok": False, "message": routing_error}
        if not online or device is None:
            return {"ok": False, "device_offline": True, "unavailable": True, "outcome_unknown": False,
                    "message": "设备已失联，云端暂停远程审批；请在设备所在局域网本地操作"}
        if not device.get("collector_available", True):
            return {"ok": False, "device_offline": True, "collector_available": False,
                    "unavailable": True, "outcome_unknown": False,
                    "message": "设备本地采集器暂不可用，云端已暂停远程审批；请在现场核查采集器"}
        monitoring = device.get("monitoring")
        if not monitoring or monitoring.get("trip_id") != trip_id:
            return {"ok": False, "message": "该行程当前不在设备活跃运行中"}

        # E4：入队前核验云端副本的显式收货人归属与活跃状态，元数据暂缺/损坏返回 503 且不入 command_log
        path = trip_path(self.data_dir, trip_id)
        if not path.is_file():
            return {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": "行程元数据尚未同步，命令未发出",
            }
        try:
            trip_meta = load_trip_metadata(path)
            cfg_raw = trip_meta.get("settings_json")
            cfg = json.loads(cfg_raw) if isinstance(cfg_raw, str) and cfg_raw else {}
            if not isinstance(cfg, dict):
                raise ValueError("settings_json 格式无效")
        except (OSError, ValueError, sqlite3.Error):
            return {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": "行程元数据暂不可用，命令未发出",
            }
        if trip_meta.get("scenario") == "experiment" or cfg.get("receiver_id") != actor:
            return {"ok": False, "forbidden": True, "message": "仅本趟指定收货人可处理签收审批"}
        if trip_meta.get("status") != "RUNNING":
            return {"ok": False, "message": "该行程已结束，无法审批"}
        version_err = self._check_approval_versions(monitoring, trip_meta, action, data)
        if version_err is not None:
            return version_err

        request_ttl_ms = cfg.get("request_ttl_ms", 300_000) if isinstance(cfg, dict) else 300_000
        if type(request_ttl_ms) is not int or request_ttl_ms <= 0:
            request_ttl_ms = 300_000

        cmd_id = uuid4().hex
        payload = {"request_ms": data["request_ms"]}
        if action == "grant":
            payload["risk_ms"] = data.get("risk_ms")
        device_id = device["device_id"]
        with self.lock:
            now = monotonic()
            # 持锁二次复核：在写入 command_log 前按最新心跳与元数据进度重新校验，闭合并发清除/掉线窗口
            live = self._device_live.get(device_id)
            hb_mono = self._devices_mono.get(device_id)
            live_online = hb_mono is not None and (now - hb_mono) <= self.online_timeout_s
            live_device = (
                {
                    "device_id": device_id,
                    "online": live_online,
                    "collector_available": live["collector_available"],
                    "monitoring": live["monitoring"],
                    "active_trip_id": live["active_trip_id"],
                }
                if live is not None
                else dict(device, online=live_online)
            )
            if not live_device["online"]:
                return self._block_reason_response("device_offline")
            if not live_device.get("collector_available", True):
                return self._block_reason_response("collector_unavailable")
            live_mon = live_device.get("monitoring")
            if not live_mon or live_mon.get("trip_id") != trip_id:
                return {"ok": False, "message": "该行程当前不在设备活跃运行中"}
            meta_prog = self._meta_progress.get((device_id, trip_id))
            live_meta_view = trip_meta
            if meta_prog is not None:
                live_meta_view = {
                    "request_ms": meta_prog[2],
                    "risk_ms": meta_prog[3],
                    "status": meta_prog[4],
                }
                if meta_prog[4] != "RUNNING":
                    return {"ok": False, "message": "该行程已结束，无法审批"}
            version_err = self._check_approval_versions(live_mon, live_meta_view, action, data)
            if version_err is not None:
                return version_err
            _, block_reason = self._evaluate_approval_freshness_locked(
                live_device, trip_id, current=now, request_ttl_ms=request_ttl_ms, check_trip_file=False,
            )
            block_resp = self._block_reason_response(block_reason)
            if block_resp is not None:
                return block_resp

            cmd = PendingCommand(
                cmd_id=cmd_id, device_id=device_id, actor=actor,
                action=action, trip_id=trip_id, payload=payload,
                expires_at=now + self.command_ttl_s,
            )
            try:
                with closing(self._open_state()) as db, db:
                    db.execute(
                        """INSERT INTO command_log (cmd_id, device_id, actor, action, trip_id,
                           payload_json, created_utc, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
                        (cmd_id, cmd.device_id, actor, action, trip_id,
                         json.dumps(payload, ensure_ascii=False), utc_now()),
                    )
            except (sqlite3.Error, OSError) as error:
                LOG.warning("审批命令入队失败（stage=enqueue, cmd_id=%s）：%s", cmd_id, type(error).__name__)
                return {
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": False,
                    "message": "审批服务暂时不可用，命令未发出",
                }
            # 数据库事务提交成功后才发布至 _pending，防止未入库幽灵命令被心跳下发
            self._pending[cmd_id] = cmd

        wait_s = max(0.0, cmd.expires_at - monotonic())
        if not cmd.done.wait(timeout=wait_s):
            with self.lock:
                if cmd.done.is_set() and cmd.result is not None:
                    return cmd.result
                return self._expire_command_on_timeout_locked(cmd_id, cmd)
        return cmd.result or {"ok": False, "unavailable": True, "outcome_unknown": True, "command_status": "TIMEOUT", "message": "回执缺失"}

    def complete_command(self, device_id: str, cmd_id: str, result: dict) -> dict:
        if not isinstance(result, dict):
            raise ValueError("回执必须是 JSON 对象")
        with self.lock:
            with closing(self._open_state()) as db, db:
                row = db.execute(
                    "SELECT device_id, status, result_json FROM command_log WHERE cmd_id=?",
                    (cmd_id,),
                ).fetchone()
                if row is None or row["device_id"] != device_id:
                    raise LookupError("未找到对应命令")
                status = row["status"]
                if status == "COMPLETED":
                    existing_result = None
                    if row["result_json"]:
                        try:
                            existing_result = json.loads(row["result_json"])
                        except ValueError:
                            existing_result = None
                    if existing_result == result:
                        return {"ok": True, "duplicate": True}
                    LOG.warning("命令 %s 已完成但收到冲突回执，拒绝覆盖", cmd_id)
                    raise LookupError("命令已完成且回执冲突，拒绝覆盖")
                if status == "PENDING":
                    raise LookupError("命令尚未派发，无法回执")
                if status == "EXPIRED":
                    raise LookupError("命令已过期且未派发，拒绝迟到回执")
                if status not in ("DISPATCHED", "TIMEOUT"):
                    raise LookupError("命令状态不允许写入回执")
                cur = db.execute(
                    "UPDATE command_log SET status='COMPLETED', result_json=? WHERE cmd_id=? AND status IN ('DISPATCHED', 'TIMEOUT')",
                    (json.dumps(result, ensure_ascii=False), cmd_id),
                )
                if cur.rowcount != 1:
                    raise sqlite3.OperationalError(f"命令 {cmd_id} 回执更新行数异常（rowcount={cur.rowcount}）")
            # 事务成功提交后再唤醒等待线程并移出 _pending
            cmd = self._pending.pop(cmd_id, None)
            if cmd is not None:
                cmd.result = result
                cmd.done.set()
        return {"ok": True}

    def _monitoring_visible_to(
        self,
        actor: str,
        monitoring: dict | None,
        *,
        device_id: str | None = None,
        trip_owners: dict[str, str] | None = None,
        conflicting_trips: set[str] | None = None,
    ) -> tuple[bool, bool]:
        """判断活跃行程监测摘要是否归属该设备且对当前账号可见，返回 (visible, metadata_unavailable)。"""
        if not monitoring:
            return False, False
        trip_id = monitoring.get("trip_id")
        if not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
            return False, False
        if device_id is not None:
            owner = trip_owners.get(trip_id) if trip_owners is not None else None
            if owner is None and trip_owners is None:
                sync_info = self.trip_sync_info(trip_id)
                owner = sync_info["device_id"] if sync_info is not None else None
            if owner is not None and owner != device_id:
                return False, False
            if owner is None and conflicting_trips and trip_id in conflicting_trips:
                return False, False
        if actor == "shipper":
            return True, False
        path = trip_path(self.data_dir, trip_id)
        if not path.is_file():
            return False, False
        try:
            with closing(open_readonly(path)) as db:
                row = db.execute("SELECT settings_json FROM trip WHERE id=?", (trip_id,)).fetchone()
                if row and row["settings_json"]:
                    cfg = json.loads(row["settings_json"])
                    if isinstance(cfg, dict) and cfg.get("receiver_id") == actor:
                        return True, False
            return False, False
        except (OSError, sqlite3.Error, ValueError, TypeError) as error:
            LOG.warning("读取行程 %s 归属元数据失败：%s", trip_id, error)
            return False, True

    def status_for_actor(self, actor: str) -> dict:
        current = monotonic()
        with self.lock:
            devices = self._list_devices_locked(current)
            with closing(self._open_state()) as db:
                trip_owners = {
                    r["trip_id"]: r["device_id"]
                    for r in db.execute("SELECT trip_id, device_id FROM trip_sync").fetchall()
                }
        if not devices:
            return {"ok": True, "mode": "cloud", "device_online": False, "collector_available": False,
                    "lid_closed": False, "last_sync_utc": None, "cloud_stale": True,
                    "backlog": {}, "disk_low": False,
                    "online_timeout_ms": int(self.online_timeout_s * 1000),
                    "approval_valid_for_ms": 0, "approval_block_reason": "device_offline"}

        # 统计未入 trip_sync 却被多台在线可用设备同时声明的活跃行程，与审批路由一致地拒绝暴露冲突声明
        unsynced_claims: dict[str, int] = {}
        for dev in devices:
            if not dev["online"] or not dev.get("collector_available", True):
                continue
            tid = (dev.get("monitoring") or {}).get("trip_id")
            if isinstance(tid, str) and TRIP_ID.fullmatch(tid) and tid not in trip_owners:
                unsynced_claims[tid] = unsynced_claims.get(tid, 0) + 1
        conflicting_trips = {tid for tid, count in unsynced_claims.items() if count > 1}

        selected = None
        selected_monitoring = None
        unavailable_device = None
        for dev in devices:
            if not dev["online"] or not dev.get("collector_available", True):
                continue
            visible, unavailable = self._monitoring_visible_to(
                actor,
                dev.get("monitoring"),
                device_id=dev["device_id"],
                trip_owners=trip_owners,
                conflicting_trips=conflicting_trips,
            )
            if visible:
                selected = dev
                selected_monitoring = dev.get("monitoring")
                break
            if unavailable and unavailable_device is None:
                unavailable_device = dev

        metadata_unavailable = False
        if selected is None:
            if unavailable_device is not None:
                selected = unavailable_device
                metadata_unavailable = True
            else:
                selected = (
                    next((d for d in devices if d["online"] and d.get("collector_available", True)), None)
                    or next((d for d in devices if d["online"]), None)
                    or devices[0]
                )

        online = bool(selected["online"])
        collector_available = bool(selected.get("collector_available", True))
        active_tid = selected_monitoring.get("trip_id") if (selected_monitoring is not None and online and collector_available) else None
        if metadata_unavailable:
            valid_for_ms, block_reason = 0, "metadata_unavailable"
        else:
            valid_for_ms, block_reason = self._evaluate_approval_freshness(selected, active_tid, now=current)
        result = {
            "ok": True,
            "mode": selected["mode"],
            "device_id": selected["device_id"],
            "device_online": online,
            "collector_available": collector_available,
            "cloud_stale": not online,
            "last_sync_utc": selected["last_seen_utc"],
            "lid_closed": bool(selected["lid_closed"]) if collector_available else False,
            "backlog": selected.get("backlog") or {},
            "disk_free_bytes": selected.get("disk_free_bytes"),
            "disk_low": bool(selected.get("disk_low")),
            "online_timeout_ms": int(self.online_timeout_s * 1000),
            "approval_valid_for_ms": valid_for_ms,
            "approval_block_reason": block_reason,
        }
        if selected_monitoring is not None and online and collector_available:
            result["monitoring"] = selected_monitoring
        elif metadata_unavailable:
            result["metadata_unavailable"] = True
            result["message"] = "行程元数据暂不可用，请稍后重试"
        elif online and not collector_available:
            result["message"] = "设备本地采集器暂不可用，远程审批已暂停"
        return result


def main():
    from threading import Thread
    import uvicorn
    from .dingtalk import DingTalkBridge, DingTalkConfig
    from .web import create_app

    parser = argparse.ArgumentParser(description="运输黑匣子云端副本与远程服务")
    parser.add_argument("--data-dir", type=Path, default=Path("cloud-data"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8503)
    parser.add_argument("--edge-secret-file", type=Path, help="边云共享密钥文件路径（权限 0600）")
    parser.add_argument("--dingtalk-config", type=Path, help="钉钉集成配置文件路径（权限 0600，可选）")
    parser.add_argument("--device-id", action="append", help="允许接入的边端设备标识（可重复指定）")
    parser.add_argument("--online-timeout", type=float, default=5.0, help="设备在线判定超时秒数")
    parser.add_argument("--command-ttl", type=float, default=12.0, help="云端审批转交超时秒数")
    args = parser.parse_args()

    if args.edge_secret_file is not None:
        secret = load_edge_secret(args.edge_secret_file)
    elif os.environ.get("BLACKBOX_EDGE_SECRET"):
        secret = load_edge_secret(os.environ["BLACKBOX_EDGE_SECRET"])
    else:
        parser.error("须通过 --edge-secret-file 或环境变量 BLACKBOX_EDGE_SECRET 提供边云共享密钥")

    root = args.data_dir.resolve()
    allowed = set(args.device_id) if args.device_id else None
    store = CloudStore(root, secret, online_timeout_s=args.online_timeout,
                       command_ttl_s=args.command_ttl, allowed_devices=allowed)
    dingtalk = None
    stop_watch = Event()
    watcher = None
    if args.dingtalk_config is not None:
        dt_cfg = DingTalkConfig.load(args.dingtalk_config)
        dingtalk = DingTalkBridge(dt_cfg, root, cloud=store)
        store.on_event = dingtalk.handle_cloud_event

        def watch_offline():
            while not stop_watch.is_set():
                try:
                    dingtalk.check_offline_devices()
                except Exception:
                    LOG.exception("设备失联巡检失败")
                stop_watch.wait(max(1.0, args.online_timeout / 2))

        watcher = Thread(target=watch_offline, name="dingtalk-offline-watch", daemon=True)
        watcher.start()

    app = create_app(root, cloud=store, dingtalk=dingtalk)
    try:
        uvicorn.run(app, host=args.host, port=args.port)
    finally:
        stop_watch.set()
        if watcher is not None:
            watcher.join(timeout=3)
        if dingtalk is not None:
            dingtalk.close()


if __name__ == "__main__":
    main()
