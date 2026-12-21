"""钉钉群聊摘要、预绑定个人互动卡片、持久化待投递队列、回调验签与查询指令。

网页与钉钉审批共用同一权威裁决链路（云端转交至边端采集器，或本地直连采集器），
保证并发竞争下只有一条决定生效；错人、未绑定、过期、重放、篡改和未确认风险均不产生许可。
正式通知经独立 SQLite Outbox（dingtalk_outbox）持久化并由后台线程退避投递与跨重启恢复，
设备在离线状态与隔离测试通知保留在内存通道中，不阻塞边云心跳与同步主路径。
"""
from base64 import b64encode
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from .accounts import ROLES
from .control import sanitize_unavailable_result
from .storage import TRIP_ID, can_read_trip, list_trips, load_trip_metadata, open_readonly, trip_path, utc_now


LOG = logging.getLogger(__name__)
CALLBACK_WINDOW_MS = 300_000
CALLBACK_REPLAY_TTL_S = 600
MAX_DELIVERY_ATTEMPTS = 3
DEFAULT_OUTBOX_MAX_ATTEMPTS = 8
DEFAULT_OUTBOX_RETRY_BASE_S = 2.0
DEFAULT_OUTBOX_TTL_S = 86_400
DEFAULT_OUTBOX_RETENTION_S = 7 * 86_400
DEFAULT_OUTBOX_IDLE_WAIT_S = 30.0
DEFAULT_OUTBOX_PRUNE_INTERVAL_S = 3600.0
URL_RE = re.compile(r"https?://\S+")

DINGTALK_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dingtalk_callbacks (
    callback_id TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dingtalk_outbox (
    message_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    channel TEXT NOT NULL,
    trip_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    next_attempt_at REAL NOT NULL,
    expires_at INTEGER NOT NULL,
    delivered_at INTEGER,
    last_error TEXT,
    target_fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS dingtalk_outbox_due
    ON dingtalk_outbox(status, next_attempt_at);
"""

EVENT_TITLES = {
    "SHOCK": "冲击告警",
    "TILT": "持续倾斜",
    "SHOCK_TILT": "冲击后持续倾斜",
    "OPEN_UNAUTH": "无许可开盖",
    "TEMP_RISE": "箱内温升",
    "OPEN_TEMP": "开盖后温升",
    "CLOSE": "确认合盖",
    "LOW_G": "疑似失重",
    "OPEN_OBSERVED": "初始观测已开盖",
    "SIGN_REQUEST": "现场签收申请",
    "GRANT": "允许开盖一次",
    "REJECT": "已拒绝签收申请",
    "GRANT_DENIED": "审批未生效",
    "OPEN_OK": "许可已使用",
    "REQUEST_EXPIRED": "签收申请到期",
}


def _sanitize_error(error: Exception | str) -> str:
    text = URL_RE.sub("[url]", str(error))
    return text[:240]


def _webhook_fingerprint(url: str | None) -> str | None:
    """对归一化后的 Webhook URL 计算不可逆 SHA-256 摘要（不含 secret），用于换群隔离。"""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{hostname}:{port}" if port is not None else hostname
    path = parts.path or "/"
    query_items = sorted(
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in ("timestamp", "sign")
    )
    normalized = urlunsplit((scheme, netloc, path, urlencode(query_items), ""))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_dingtalk_sign(secret: str, timestamp_ms: str, body_sha256: str = "") -> str:
    canonical = f"{timestamp_ms}\n{secret}\n{body_sha256}" if body_sha256 else f"{timestamp_ms}\n{secret}"
    digest = hmac.digest(secret.encode("utf-8"), canonical.encode("utf-8"), "sha256")
    return b64encode(digest).decode("ascii")


def verify_dingtalk_signature(secret: str, headers, raw_body: bytes, *, now_ms: int | None = None):
    ts = headers.get("timestamp") or headers.get("x-dingtalk-timestamp") or ""
    sign = headers.get("sign") or headers.get("x-dingtalk-sign") or ""
    if not ts.isascii() or not ts.isdecimal() or not (10 <= len(ts) <= 16):
        raise PermissionError("钉钉回调时间戳无效")
    if not sign or not sign.isascii() or len(sign) > 128:
        raise PermissionError("钉钉回调签名格式无效")
    current_ms = int(time() * 1000) if now_ms is None else now_ms
    if abs(current_ms - int(ts)) > CALLBACK_WINDOW_MS:
        raise PermissionError("钉钉回调时间戳已过期")
    body_sha256 = hashlib.sha256(raw_body).hexdigest()
    expected = compute_dingtalk_sign(secret, ts, body_sha256)
    if not hmac.compare_digest(sign, expected):
        raise PermissionError("钉钉回调签名无效")


def sign_card_action(secret: str, user_id: str, action: str, trip_id: str,
                     request_ms: int, risk_ms: int | None) -> str:
    canonical = f"{user_id}\n{action}\n{trip_id}\n{request_ms}\n{'' if risk_ms is None else risk_ms}".encode("utf-8")
    return hmac.digest(secret.encode("utf-8"), canonical, "sha256").hex()


def trip_link(base_url: str, trip_id: str, event_id: int | None = None) -> str:
    root = base_url.rstrip("/")
    params = {"trip": trip_id}
    if event_id is not None:
        params["event"] = str(event_id)
    return f"{root}/?{urlencode(params)}"


def _validate_url(url: str, *, field: str, allow_query: bool) -> None:
    if not isinstance(url, str) or not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f"{field} 地址格式无效")
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{field} 不得包含用户信息")
    if parts.fragment:
        raise ValueError(f"{field} 不得包含片段标识")
    if not allow_query and parts.query:
        raise ValueError(f"{field} 不得包含查询参数")
    try:
        _ = parts.port
    except ValueError as error:
        raise ValueError(f"{field} 端口无效") from error
    hostname = (parts.hostname or "").lower()
    if not hostname:
        raise ValueError(f"{field} 缺少有效主机名")
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and hostname in ("127.0.0.1", "localhost"):
        return
    raise ValueError(f"{field} 须使用 https://（仅本地回环测试允许 http://127.0.0.1 或 localhost）")


@dataclass(frozen=True)
class DingTalkConfig:
    base_url: str
    callback_secret: str
    user_bindings: dict[str, str]
    group_webhook: str | None = None
    group_secret: str | None = None
    card_webhook: str | None = None
    card_secret: str | None = None
    test_webhook: str | None = None
    enable_experiment_notifications: bool = False

    def __post_init__(self):
        _validate_url(self.base_url, field="base_url", allow_query=False)
        for name in ("group_webhook", "card_webhook", "test_webhook"):
            val = getattr(self, name)
            if val is not None and val != "":
                _validate_url(val, field=name, allow_query=True)
        if not isinstance(self.callback_secret, str) or len(self.callback_secret) < 32:
            raise ValueError("callback_secret 长度至少为 32 个字符")
        if not isinstance(self.user_bindings, dict):
            raise ValueError("user_bindings 必须是映射对象")
        for uid, actor in self.user_bindings.items():
            if not isinstance(uid, str) or not uid.strip() or actor not in ROLES:
                raise ValueError(f"无效的钉钉身份绑定：{uid!r} -> {actor!r}")

    @classmethod
    def load(cls, path: Path) -> "DingTalkConfig":
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise ValueError("钉钉配置文件必须仅允许运行用户读写（0600）")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("钉钉配置文件必须是 JSON 对象")
        return cls(
            base_url=raw.get("base_url", ""),
            callback_secret=raw.get("callback_secret", ""),
            user_bindings=raw.get("user_bindings", {}),
            group_webhook=raw.get("group_webhook"),
            group_secret=raw.get("group_secret"),
            card_webhook=raw.get("card_webhook"),
            card_secret=raw.get("card_secret"),
            test_webhook=raw.get("test_webhook"),
            enable_experiment_notifications=bool(raw.get("enable_experiment_notifications", False)),
        )

    def actor_for_user(self, dingtalk_user_id: str) -> str | None:
        return self.user_bindings.get(dingtalk_user_id)

    def users_for_actor(self, actor: str) -> list[str]:
        return [uid for uid, bound in self.user_bindings.items() if bound == actor]


# Note: 出站发送与回调验签有意采用自定义桥接 JSON 协议，真实钉钉企业应用 OAuth 与卡片模板适配留待外部账号阶段 — 见 docs/decisions/implemented/feature/2026-12-18-dingtalk-integration.md
def _default_http_sender(url: str, payload: dict, secret: str | None = None, timeout_s: float = 5.0):
    target = url
    if secret:
        ts = str(int(time() * 1000))
        sig = compute_dingtalk_sign(secret, ts)
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode({'timestamp': ts, 'sign': sig})}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(target, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read()
        if resp.status >= 400:
            raise RuntimeError(f"钉钉 Webhook 返回 HTTP {resp.status}")
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("errcode") not in (None, 0):
                raise RuntimeError(f"钉钉接口业务错误：{parsed.get('errcode')} {parsed.get('errmsg', '')}")
        return resp.status


class DingTalkBridge:
    """钉钉消息异步推送、持久化 Outbox、失联/恢复单次通知与互动卡片审批/查询桥接器。"""

    def __init__(self, config: DingTalkConfig, data_dir: Path, *,
                 cloud=None, collector=None, sender=None, retry_backoff_s: float = 0.05,
                 outbox_max_attempts: int = DEFAULT_OUTBOX_MAX_ATTEMPTS,
                 outbox_retry_base_s: float = DEFAULT_OUTBOX_RETRY_BASE_S,
                 outbox_ttl_s: int = DEFAULT_OUTBOX_TTL_S,
                 outbox_retention_s: int = DEFAULT_OUTBOX_RETENTION_S,
                 outbox_rate_interval_s: float = 0.02):
        self.config = config
        self.data_dir = data_dir.resolve()
        self.cloud = cloud
        self.collector = collector
        self.sender = sender or _default_http_sender
        self.retry_backoff_s = retry_backoff_s
        self.outbox_max_attempts = max(MAX_DELIVERY_ATTEMPTS, outbox_max_attempts)
        self.outbox_retry_base_s = max(0.01, outbox_retry_base_s)
        self.outbox_ttl_s = max(60, outbox_ttl_s)
        self.outbox_retention_s = max(300, outbox_retention_s)
        self.outbox_rate_interval_s = max(0.0, outbox_rate_interval_s)
        self.lock = Lock()
        self._device_notified_online: dict[str, bool] = {}
        self._device_ever_online: set[str] = set()
        self._device_inflight: set[str] = set()
        self._device_epochs: dict[str, int] = {}
        self._outbox: Queue = Queue(maxsize=512)
        self._stop = Event()
        self._recovery_pace = False
        self._outbox_prune_interval_s = DEFAULT_OUTBOX_PRUNE_INTERVAL_S
        self._last_prune_mono = monotonic()
        self._pending_delivered: dict[str, tuple[int, int, float, int]] = {}
        self.state_path = self.data_dir / "dingtalk_state.sqlite"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with closing(self._open_state()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(DINGTALK_STATE_SCHEMA)
            self._migrate_state_db(db)
            self._recover_outbox_locked(db)
        self._worker = Thread(target=self._run_outbox, name="dingtalk-outbox", daemon=True)
        self._worker.start()

    @staticmethod
    def _migrate_state_db(db):
        columns = {r["name"] for r in db.execute("PRAGMA table_info(dingtalk_outbox)")}
        if "target_fingerprint" not in columns:
            db.execute("ALTER TABLE dingtalk_outbox ADD COLUMN target_fingerprint TEXT")

    def _open_state(self):
        db = sqlite3.connect(self.state_path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def _recover_outbox_locked(self, db):
        now = time()
        now_int = int(now)
        db.execute(
            "UPDATE dingtalk_outbox SET status='EXPIRED' "
            "WHERE status IN ('PENDING', 'RETRY_WAIT', 'SENDING') AND expires_at <= ?",
            (now_int,),
        )
        db.execute(
            "UPDATE dingtalk_outbox SET status='FAILED' "
            "WHERE status IN ('PENDING', 'RETRY_WAIT', 'SENDING') AND attempts >= ?",
            (self.outbox_max_attempts,),
        )
        cur = db.execute(
            "UPDATE dingtalk_outbox SET status='PENDING', next_attempt_at=? "
            "WHERE status='SENDING' AND expires_at > ? AND attempts < ?",
            (now, now_int, self.outbox_max_attempts),
        )
        pending_count = db.execute(
            "SELECT COUNT(*) FROM dingtalk_outbox WHERE status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= ?",
            (now,),
        ).fetchone()[0]
        if cur.rowcount > 0 or pending_count > 1:
            self._recovery_pace = True
        self._prune_terminal_outbox_locked(db, now_int)

    def _prune_terminal_outbox_locked(self, db, now_int: int) -> int:
        cutoff = now_int - self.outbox_retention_s
        cur = db.execute(
            "DELETE FROM dingtalk_outbox "
            "WHERE status IN ('DELIVERED', 'EXPIRED', 'CANCELLED', 'FAILED') AND created_at <= ?",
            (cutoff,),
        )
        self._last_prune_mono = monotonic()
        return cur.rowcount

    def close(self):
        self._stop.set()
        try:
            self._outbox.put_nowait(None)
        except Exception:
            pass
        self._worker.join(timeout=3)

    def flush(self, timeout_s: float = 5.0):
        """等待内存队列及当前已到期的持久化 Outbox 记录投递完毕（不等待未来 RETRY_WAIT）。"""
        done = Event()
        self._outbox.put(("__flush__", done, time(), None))
        done.wait(timeout=timeout_s)

    def _wake_worker(self):
        try:
            self._outbox.put_nowait(("__wake__", None, None, None))
        except Exception:
            pass

    def _channel_configured(self, channel: str) -> bool:
        if channel == "test":
            return bool(self.config.enable_experiment_notifications and self.config.test_webhook)
        if channel == "group":
            return bool(self.config.group_webhook)
        if channel == "card":
            return bool(self.config.card_webhook)
        return False

    def _poll_outbox(self, due_before: float | None = None) -> tuple[dict | None, float]:
        """在单次数据库连接内合并检查、按需过期、抢占到期项与计算下次唤醒等待时间。"""
        now = time()
        now_int = int(now)
        cutoff = now if due_before is None else due_before
        need_prune = (monotonic() - self._last_prune_mono) >= self._outbox_prune_interval_s
        with self.lock:
            with closing(self._open_state()) as db:
                summary = db.execute(
                    "SELECT MIN(next_attempt_at) AS next_at, MIN(expires_at) AS next_exp "
                    "FROM dingtalk_outbox WHERE status IN ('PENDING', 'RETRY_WAIT')"
                ).fetchone()
                next_at = summary["next_at"] if summary is not None else None
                next_exp = summary["next_exp"] if summary is not None else None
                if next_at is None:
                    if need_prune:
                        with db:
                            self._prune_terminal_outbox_locked(db, now_int)
                    return None, DEFAULT_OUTBOX_IDLE_WAIT_S
                has_expired = next_exp is not None and int(next_exp) <= now_int
                has_due = float(next_at) <= cutoff
                if not has_expired and not has_due and not need_prune:
                    next_due = min(float(next_at), float(next_exp)) if next_exp is not None else float(next_at)
                    wait_s = max(0.01, min(DEFAULT_OUTBOX_IDLE_WAIT_S, next_due - now))
                    return None, wait_s
                with db:
                    if need_prune:
                        self._prune_terminal_outbox_locked(db, now_int)
                    if has_expired:
                        db.execute(
                            "UPDATE dingtalk_outbox SET status='EXPIRED' "
                            "WHERE status IN ('PENDING', 'RETRY_WAIT') AND expires_at <= ?",
                            (now_int,),
                        )
                    row = None
                    if has_due:
                        row = db.execute(
                            "SELECT * FROM dingtalk_outbox "
                            "WHERE status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= ? "
                            "ORDER BY next_attempt_at ASC, created_at ASC LIMIT 1",
                            (cutoff,),
                        ).fetchone()
                    if row is not None:
                        cur = db.execute(
                            "UPDATE dingtalk_outbox SET status='SENDING' "
                            "WHERE message_id=? AND status IN ('PENDING', 'RETRY_WAIT')",
                            (row["message_id"],),
                        )
                        if cur.rowcount == 1:
                            return dict(row), 0.0
                    rem = db.execute(
                        "SELECT MIN(next_attempt_at) AS next_at, MIN(expires_at) AS next_exp "
                        "FROM dingtalk_outbox WHERE status IN ('PENDING', 'RETRY_WAIT')"
                    ).fetchone()
                if rem is None or rem["next_at"] is None:
                    return None, DEFAULT_OUTBOX_IDLE_WAIT_S
                rem_next = float(rem["next_at"])
                if rem["next_exp"] is not None:
                    rem_next = min(rem_next, float(rem["next_exp"]))
                return None, max(0.01, min(DEFAULT_OUTBOX_IDLE_WAIT_S, rem_next - time()))

    def _claim_due_outbox(self, due_before: float | None = None) -> dict | None:
        row, _ = self._poll_outbox(due_before=due_before)
        return row

    def _update_outbox_status(self, message_id: str, status: str, *, attempts: int,
                              next_attempt_at: float | None = None, delivered_at: int | None = None,
                              last_error: str | None = None):
        with self.lock:
            with closing(self._open_state()) as db, db:
                db.execute(
                    """UPDATE dingtalk_outbox
                       SET status=?, attempts=?, next_attempt_at=COALESCE(?, next_attempt_at),
                           delivered_at=COALESCE(?, delivered_at), last_error=?
                       WHERE message_id=?""",
                    (status, attempts, next_attempt_at, delivered_at, last_error, message_id),
                )

    def _flush_pending_delivered(self, *, force: bool = False) -> float | None:
        """幂等补记发送已成功但首次落库 DELIVERED 失败的 Outbox 记录，带指数退避且仅更新 SENDING 行。"""
        if not self._pending_delivered:
            return None
        now_mono = monotonic()
        next_wait: float | None = None
        for message_id, (attempts, delivered_at, retry_at, failures) in list(self._pending_delivered.items()):
            if not force and now_mono < retry_at:
                rem = max(0.01, retry_at - now_mono)
                next_wait = rem if next_wait is None else min(next_wait, rem)
                continue
            try:
                with self.lock:
                    with closing(self._open_state()) as db, db:
                        db.execute(
                            """UPDATE dingtalk_outbox
                               SET status='DELIVERED', attempts=MAX(attempts, ?),
                                   delivered_at=COALESCE(delivered_at, ?), last_error=NULL
                               WHERE message_id=? AND status='SENDING'""",
                            (attempts, delivered_at, message_id),
                        )
                self._pending_delivered.pop(message_id, None)
            except (sqlite3.Error, OSError) as error:
                next_failures = failures + 1
                backoff = min(30.0, max(0.05, self.retry_backoff_s) * (2 ** min(next_failures - 1, 6)))
                self._pending_delivered[message_id] = (attempts, delivered_at, monotonic() + backoff, next_failures)
                LOG.warning(
                    "钉钉 Outbox 补记 DELIVERED 失败（message_id=%s, failures=%d）：%s",
                    message_id, next_failures, type(error).__name__,
                )
                next_wait = backoff if next_wait is None else min(next_wait, backoff)
        return next_wait

    def _channel_target_fingerprint(self, channel: str) -> str | None:
        if channel == "group":
            return _webhook_fingerprint(self.config.group_webhook)
        if channel == "card":
            return _webhook_fingerprint(self.config.card_webhook)
        if channel == "test":
            return _webhook_fingerprint(self.config.test_webhook)
        return None

    def _validate_before_send(
        self, kind: str, channel: str, data: dict, *, target_fingerprint: str | None = None
    ) -> tuple[str, dict | str]:
        if not self._channel_configured(channel):
            return "cancel", "channel_unconfigured"
        if target_fingerprint:
            current_fp = self._channel_target_fingerprint(channel)
            if not current_fp or not hmac.compare_digest(target_fingerprint, current_fp):
                return "cancel", "webhook_target_changed"
        trip_id = data.get("trip_id")
        if kind == "trip_started" and isinstance(trip_id, str) and TRIP_ID.fullmatch(trip_id):
            path = trip_path(self.data_dir, trip_id)
            if path.is_file():
                try:
                    trip = load_trip_metadata(path)
                except (OSError, sqlite3.Error) as err:
                    return "retry", _sanitize_error(err)
                except ValueError:
                    return "cancel", "trip_metadata_invalid"
                if trip.get("status") in ("COMPLETED", "INTERRUPTED"):
                    return "cancel", "trip_already_terminal"
            return "ok", data

        if kind == "sign_request_card":
            uid = data.get("to_user_id")
            receiver_id = data.get("receiver_id")
            request_ms = data.get("request_ms")
            if not isinstance(uid, str) or self.config.actor_for_user(uid) != receiver_id:
                return "cancel", "binding_changed"
            if not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
                return "cancel", "trip_id_invalid"
            path = trip_path(self.data_dir, trip_id)
            if not path.is_file():
                return "cancel", "trip_missing"
            try:
                trip = load_trip_metadata(path)
                cfg = json.loads(trip.get("settings_json") or "{}")
            except (OSError, sqlite3.Error) as err:
                return "retry", _sanitize_error(err)
            except ValueError:
                return "cancel", "trip_metadata_invalid"
            if not isinstance(cfg, dict) or trip.get("scenario") == "experiment":
                return "cancel", "invalid_scenario"
            if trip.get("status") != "RUNNING":
                return "cancel", "trip_not_running"
            if trip.get("request_ms") != request_ms:
                return "cancel", "request_superseded"
            if cfg.get("receiver_id") != receiver_id:
                return "cancel", "receiver_changed"
            ttl_ms = int(cfg.get("request_ttl_ms") or 300_000)
            last_t = trip.get("last_t_ms")
            if isinstance(last_t, int) and isinstance(request_ms, int) and last_t >= request_ms + ttl_ms:
                return "cancel", "request_expired"
            return "ok", dict(data, risk_ms=trip.get("risk_ms"))

        return "ok", data

    def _render_outbox_payload(self, message_id: str, kind: str, data: dict) -> dict:
        trip_id = data["trip_id"]
        task_label = data.get("task_label") or trip_id[:11]
        if kind == "trip_started":
            link = trip_link(self.config.base_url, trip_id)
            return {
                "msgtype": "markdown",
                "markdown": {
                    "title": f"发运开始 · {task_label}",
                    "text": (
                        f"### 发运开始：{task_label}\n"
                        f"- 行程：`{trip_id}`\n"
                        f"- 仪器：{data.get('instrument') or '精密电子仪器'}\n"
                        f"- 指定收货人：`{data.get('receiver_id') or 'receiver_a'}`\n"
                        f"- 详情（需认证）：[查看行程]({link})"
                    ),
                },
                "meta": {"kind": "trip_started", "trip_id": trip_id, "experiment": False, "message_id": message_id},
            }
        if kind == "trip_ended":
            status = data.get("status") or "COMPLETED"
            link = trip_link(self.config.base_url, trip_id)
            return {
                "msgtype": "markdown",
                "markdown": {
                    "title": f"行程结案 · {task_label}",
                    "text": (
                        f"### 行程结案：{task_label}\n"
                        f"- 行程：`{trip_id}`\n"
                        f"- 状态：{status}\n"
                        f"- 详情与归档（需认证）：[查看行程]({link})"
                    ),
                },
                "meta": {
                    "kind": "trip_ended", "trip_id": trip_id, "status": status,
                    "experiment": False, "message_id": message_id,
                },
            }
        if kind == "trip_event":
            ev_kind = data.get("kind") or ""
            level = data.get("level") or "INFO"
            event_id = data.get("event_id")
            t_ms = data.get("t_ms", 0)
            link = trip_link(self.config.base_url, trip_id, event_id)
            label = EVENT_TITLES.get(ev_kind, ev_kind)
            return {
                "msgtype": "markdown",
                "markdown": {
                    "title": f"{label} · {task_label}",
                    "text": (
                        f"### {label}（{level}）\n"
                        f"- 任务：{task_label}（`{trip_id}`）\n"
                        f"- 行程时刻：{t_ms / 1000:.2f} s\n"
                        f"- 说明：{data.get('detail', '')}\n"
                        f"- 事件详情（需认证）：[定位事件 #{event_id}]({link})"
                    ),
                },
                "meta": {
                    "kind": ev_kind, "level": level, "trip_id": trip_id, "event_id": event_id,
                    "experiment": False, "message_id": message_id,
                },
            }
        if kind == "sign_request_card":
            uid = data["to_user_id"]
            receiver_id = data["receiver_id"]
            t_ms = data["request_ms"]
            risk_ms = data.get("risk_ms")
            event_id = data.get("event_id")
            link = trip_link(self.config.base_url, trip_id, event_id)
            grant_token = sign_card_action(self.config.callback_secret, uid, "grant", trip_id, t_ms, risk_ms)
            reject_token = sign_card_action(self.config.callback_secret, uid, "reject", trip_id, t_ms, None)
            return {
                "msgtype": "interactive_card",
                "to_user_id": uid,
                "actor": receiver_id,
                "card": {
                    "title": f"现场签收开盖申请 · {task_label}",
                    "trip_id": trip_id,
                    "task": task_label,
                    "instrument": data.get("instrument") or "精密电子仪器",
                    "request_ms": t_ms,
                    "risk_ms": risk_ms,
                    "requires_risk_ack": risk_ms is not None,
                    "detail_url": link,
                    "actions": [
                        {
                            "id": "grant", "label": "允许本趟开盖一次（30 秒）",
                            "payload": {"action": "grant", "trip_id": trip_id, "request_ms": t_ms,
                                        "risk_ms": risk_ms, "action_token": grant_token},
                        },
                        {
                            "id": "reject", "label": "拒绝本次申请",
                            "payload": {"action": "reject", "trip_id": trip_id, "request_ms": t_ms,
                                        "action_token": reject_token},
                        },
                    ],
                },
                "meta": {"kind": "sign_request_card", "trip_id": trip_id, "request_ms": t_ms, "message_id": message_id},
            }
        raise ValueError(f"未知的 Outbox 消息类型：{kind}")

    def _process_outbox_row(self, row: dict):
        message_id = row["message_id"]
        kind = row["kind"]
        channel = row["channel"]
        target_fingerprint = row.get("target_fingerprint")
        try:
            attempts = int(row["attempts"])
            expires_at = int(row["expires_at"])
        except (TypeError, ValueError):
            self._update_outbox_status(message_id, "CANCELLED", attempts=0, last_error="invalid_row_meta")
            return

        if time() >= expires_at:
            self._update_outbox_status(message_id, "EXPIRED", attempts=attempts, last_error="ttl_expired")
            return

        try:
            data = json.loads(row["payload_json"])
            if not isinstance(data, dict):
                raise ValueError("outbox payload 必须是对象")
        except (ValueError, TypeError):
            self._update_outbox_status(message_id, "CANCELLED", attempts=attempts, last_error="invalid_payload")
            return

        fast_budget = max(1, min(MAX_DELIVERY_ATTEMPTS, self.outbox_max_attempts - attempts))
        delivered = False
        last_err = None
        used = 0
        for i in range(fast_budget):
            if time() >= expires_at:
                self._update_outbox_status(
                    message_id, "EXPIRED", attempts=attempts + used, last_error=last_err or "ttl_expired",
                )
                return

            verdict, detail = self._validate_before_send(
                kind, channel, data, target_fingerprint=target_fingerprint,
            )
            if verdict == "cancel":
                self._update_outbox_status(
                    message_id, "CANCELLED", attempts=attempts + used, last_error=str(detail),
                )
                return
            if verdict == "retry":
                new_attempts = attempts + used + 1
                if new_attempts >= self.outbox_max_attempts:
                    self._update_outbox_status(
                        message_id, "FAILED", attempts=new_attempts, last_error=str(detail),
                    )
                else:
                    round_idx = max(0, (new_attempts - 1) // MAX_DELIVERY_ATTEMPTS)
                    delay = min(60.0, self.outbox_retry_base_s * (2 ** round_idx))
                    self._update_outbox_status(
                        message_id, "RETRY_WAIT", attempts=new_attempts,
                        next_attempt_at=time() + delay, last_error=str(detail),
                    )
                return

            try:
                payload = self._render_outbox_payload(message_id, kind, detail)
            except (KeyError, ValueError, TypeError) as err:
                LOG.warning("钉钉 Outbox 坏行渲染失败，已隔离取消（%s）：%s", message_id, type(err).__name__)
                self._update_outbox_status(
                    message_id, "CANCELLED", attempts=attempts + used,
                    last_error=f"render_error:{type(err).__name__}",
                )
                return
            used += 1
            try:
                self._send_sync(channel, payload)
                delivered = True
                break
            except Exception as error:
                last_err = _sanitize_error(error)
                LOG.warning("钉钉持久化通知发送失败（%s 第 %d 次）：%s", message_id, attempts + used, last_err)
                if i + 1 < fast_budget:
                    if self._stop.wait(self.retry_backoff_s * (2 ** i)):
                        break

        new_attempts = attempts + used
        if delivered:
            delivered_at = int(time())
            try:
                self._update_outbox_status(
                    message_id, "DELIVERED", attempts=new_attempts, delivered_at=delivered_at, last_error=None,
                )
            except (sqlite3.Error, OSError) as error:
                backoff = min(30.0, max(0.05, self.retry_backoff_s))
                self._pending_delivered[message_id] = (new_attempts, delivered_at, monotonic() + backoff, 1)
                LOG.warning(
                    "钉钉 Outbox 写入 DELIVERED 失败，已登记运行期补记（message_id=%s）：%s",
                    message_id, type(error).__name__,
                )
            if self._recovery_pace and self.outbox_rate_interval_s > 0:
                self._stop.wait(self.outbox_rate_interval_s)
        elif time() >= expires_at:
            self._update_outbox_status(message_id, "EXPIRED", attempts=new_attempts, last_error=last_err)
        elif new_attempts >= self.outbox_max_attempts:
            self._update_outbox_status(message_id, "FAILED", attempts=new_attempts, last_error=last_err)
        else:
            round_idx = max(0, (new_attempts - 1) // MAX_DELIVERY_ATTEMPTS)
            delay = min(60.0, self.outbox_retry_base_s * (2 ** round_idx))
            self._update_outbox_status(
                message_id, "RETRY_WAIT", attempts=new_attempts,
                next_attempt_at=time() + delay, last_error=last_err,
            )

    def _drain_due_outbox(self, due_before: float | None = None):
        self._flush_pending_delivered(force=True)
        while not self._stop.is_set():
            row, _ = self._poll_outbox(due_before=due_before)
            if row is None:
                self._recovery_pace = False
                self._flush_pending_delivered(force=True)
                return
            self._process_outbox_row(row)
            self._flush_pending_delivered()

    def _run_outbox(self):
        while not self._stop.is_set() or not self._outbox.empty():
            wait_s = DEFAULT_OUTBOX_IDLE_WAIT_S
            try:
                if not self._stop.is_set():
                    pending_wait = self._flush_pending_delivered()
                    row, wait_s = self._poll_outbox()
                    if row is not None:
                        self._process_outbox_row(row)
                        continue
                    if pending_wait is not None:
                        wait_s = min(wait_s, pending_wait)
            except Exception:
                LOG.exception("钉钉 Outbox 轮询或投递异常，退避后继续")
                self._stop.wait(min(1.0, max(0.05, self.retry_backoff_s)))
                continue
            try:
                item = self._outbox.get(timeout=wait_s if not self._stop.is_set() else 0.05)
            except Empty:
                continue
            if item is None:
                break
            channel, payload, on_success, on_failure = item
            if channel == "__wake__":
                continue
            if channel == "__flush__":
                try:
                    self._drain_due_outbox(due_before=on_success)
                except Exception:
                    LOG.exception("钉钉 Outbox flush 异常")
                finally:
                    payload.set()
                continue
            delivered = False
            for attempt in range(MAX_DELIVERY_ATTEMPTS):
                try:
                    self._send_sync(channel, payload)
                    delivered = True
                    break
                except Exception as error:
                    LOG.warning("钉钉通知发送失败（第 %d 次）：%s", attempt + 1, _sanitize_error(error))
                    if attempt + 1 < MAX_DELIVERY_ATTEMPTS:
                        self._stop.wait(self.retry_backoff_s * (2 ** attempt))
            if delivered:
                if on_success is not None:
                    try:
                        on_success()
                    except Exception:
                        LOG.exception("钉钉通知成功回调异常")
            elif on_failure is not None:
                try:
                    on_failure()
                except Exception:
                    LOG.exception("钉钉通知失败回调异常")

    def _persist_outbox(self, message_id: str, kind: str, channel: str, trip_id: str,
                        payload_data: dict, *, ttl_s: int | None = None) -> bool:
        """持久化正式通知至 dingtalk_outbox；未配置对应渠道时直接跳过，按 message_id 幂等去重。"""
        if not self._channel_configured(channel):
            return False
        now = time()
        now_int = int(now)
        expires = now_int + (self.outbox_ttl_s if ttl_s is None else max(60, int(ttl_s)))
        target_fp = self._channel_target_fingerprint(channel)
        with self.lock:
            with closing(self._open_state()) as db, db:
                cur = db.execute(
                    """INSERT OR IGNORE INTO dingtalk_outbox (
                           message_id, kind, channel, trip_id, payload_json, status,
                           attempts, created_at, next_attempt_at, expires_at, target_fingerprint
                       ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, ?)""",
                    (
                        message_id, kind, channel, trip_id,
                        json.dumps(payload_data, ensure_ascii=False),
                        now_int, now, expires, target_fp,
                    ),
                )
        if cur.rowcount == 1:
            self._wake_worker()
            return True
        return False

    @staticmethod
    def _validate_callback_id(callback_id):
        if not isinstance(callback_id, str) or not (8 <= len(callback_id) <= 128):
            raise ValueError("缺少有效的 callback_id")

    def _is_callback_consumed(self, callback_id: str, *, now: float | None = None) -> bool:
        self._validate_callback_id(callback_id)
        current = int(time() if now is None else now)
        with self.lock:
            with closing(self._open_state()) as db:
                row = db.execute(
                    "SELECT 1 FROM dingtalk_callbacks WHERE callback_id=? AND expires_at >= ?",
                    (callback_id, current),
                ).fetchone()
                return row is not None

    def _consume_callback_id(self, callback_id: str, *, now: float | None = None) -> bool:
        self._validate_callback_id(callback_id)
        current = int(time() if now is None else now)
        expires = current + CALLBACK_REPLAY_TTL_S
        with self.lock:
            with closing(self._open_state()) as db, db:
                db.execute("DELETE FROM dingtalk_callbacks WHERE expires_at < ?", (current,))
                cur = db.execute(
                    "INSERT OR IGNORE INTO dingtalk_callbacks (callback_id, expires_at) VALUES (?, ?)",
                    (callback_id, expires),
                )
                return cur.rowcount == 1

    def _send_sync(self, channel: str, payload: dict):
        if channel == "test":
            self.sender(self.config.test_webhook, payload, None)
        elif channel == "group":
            self.sender(self.config.group_webhook, payload, self.config.group_secret)
        elif channel == "card":
            self.sender(self.config.card_webhook, payload, self.config.card_secret)

    def _enqueue(self, channel: str, payload: dict, *, on_success=None, on_failure=None) -> bool:
        if not self._channel_configured(channel):
            if on_failure is not None:
                on_failure()
            return False
        try:
            self._outbox.put_nowait((channel, payload, on_success, on_failure))
            return True
        except Exception:
            LOG.warning("钉钉异步通知队列已满，丢弃通知")
            if on_failure is not None:
                on_failure()
            return False

    def notify_device_online(self, device_id: str, utc: str | None = None, *, epoch: int | None = None) -> bool:
        """设备首次上线、失联恢复或前次上线通知失败时入队通知；仅投递成功后才翻转在线态。"""
        with self.lock:
            if epoch is not None:
                if epoch < self._device_epochs.get(device_id, 0):
                    return False
                self._device_epochs[device_id] = epoch
            if self._device_notified_online.get(device_id) is True or device_id in self._device_inflight:
                return False
            if not self.config.group_webhook:
                return False
            is_recovery = device_id in self._device_ever_online
            self._device_inflight.add(device_id)

        def on_success():
            with self.lock:
                self._device_notified_online[device_id] = True
                self._device_ever_online.add(device_id)
                self._device_inflight.discard(device_id)

        def on_failure():
            with self.lock:
                self._device_inflight.discard(device_id)

        title = "设备已恢复在线" if is_recovery else "设备已接入在线"
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": f"BLACKBOX / 01 · {title}",
                "text": (
                    f"### {title}\n"
                    f"- 设备：`{device_id}`\n"
                    f"- 时间：{utc or utc_now()}\n"
                    f"- 远程查阅与在线审批已就绪（点击需登录认证）：[打开监测台]({self.config.base_url.rstrip('/')}/)"
                ),
            },
            "meta": {"kind": "device_online", "device_id": device_id},
        }
        return self._enqueue("group", payload, on_success=on_success, on_failure=on_failure)

    def notify_device_offline(self, device_id: str, last_seen_utc: str | None = None,
                              *, expected_epoch: int | None = None) -> bool:
        """设备由在线转为失联时仅发送一次通知；投递成功后翻转离线态，若期间收到新心跳则自动补发恢复通知。"""
        with self.lock:
            if self._device_notified_online.get(device_id) is not True or device_id in self._device_inflight:
                return False
            if expected_epoch is not None and self._device_epochs.get(device_id, 0) > expected_epoch:
                return False
            if not self.config.group_webhook:
                return False
            self._device_inflight.add(device_id)

        def on_success():
            need_recover = False
            with self.lock:
                self._device_notified_online[device_id] = False
                self._device_inflight.discard(device_id)
                if expected_epoch is not None and self._device_epochs.get(device_id, 0) > expected_epoch:
                    need_recover = True
            if need_recover:
                self.notify_device_online(device_id, utc_now())

        def on_failure():
            with self.lock:
                self._device_inflight.discard(device_id)

        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": "BLACKBOX / 01 · 设备失联预警",
                "text": (
                    f"### 设备失联 · 远程审批已暂停\n"
                    f"- 设备：`{device_id}`\n"
                    f"- 最后同步：{last_seen_utc or '未知'}\n"
                    f"- 现场采集与局域网本地签收不受影响，历史记录可只读查阅（需认证）：[打开监测台]({self.config.base_url.rstrip('/')}/)"
                ),
            },
            "meta": {"kind": "device_offline", "device_id": device_id},
        }
        return self._enqueue("group", payload, on_success=on_success, on_failure=on_failure)

    def check_offline_devices(self, *, now: float | None = None) -> list[str]:
        """巡检已知在线设备是否超时失联；基于单调心跳代际号 epoch 避免与并发心跳竞争。"""
        if self.cloud is None:
            return []
        notified = []
        with self.lock:
            tracked = [
                dev for dev, is_on in self._device_notified_online.items()
                if is_on and dev not in self._device_inflight
            ]
        for device_id in tracked:
            online, info = self.cloud.check_device_online(device_id, now=now)
            if online or info is None:
                continue
            epoch = info.get("epoch", 0)
            last_utc = info.get("last_seen_utc")
            if self.notify_device_offline(device_id, last_utc, expected_epoch=epoch):
                notified.append(device_id)
        return notified

    def handle_cloud_event(self, event_type: str, data: dict):
        """接入 CloudStore.on_event 钩子，非阻塞入队群聊摘要与指定收货人个人卡片。"""
        if event_type in ("device_online", "device_heartbeat"):
            self.notify_device_online(data["device_id"], data.get("utc"), epoch=data.get("epoch"))
            return

        trip = data.get("trip") or {}
        trip_id = data.get("trip_id") or trip.get("id")
        if not trip_id:
            return
        is_experiment = trip.get("scenario") == "experiment"
        try:
            raw_ship = trip.get("shipment_json")
            shipment = json.loads(raw_ship or "{}") if isinstance(raw_ship, str) else (trip.get("shipment") or {})
            if not isinstance(shipment, dict):
                shipment = {}
        except ValueError:
            shipment = {}
        try:
            raw_cfg = trip.get("settings_json")
            cfg = json.loads(raw_cfg or "{}") if isinstance(raw_cfg, str) else (trip.get("settings") or {})
            if not isinstance(cfg, dict):
                cfg = {}
        except ValueError:
            cfg = {}
        task_label = shipment.get("task") or trip_id[:11]
        instrument = shipment.get("instrument") or "精密电子仪器"
        receiver_id = cfg.get("receiver_id") or "receiver_a"

        if event_type == "trip_started":
            if is_experiment:
                link = trip_link(self.config.base_url, trip_id)
                self._enqueue("test", {
                    "msgtype": "markdown",
                    "markdown": {
                        "title": f"发运开始 · {task_label}",
                        "text": (
                            f"### 发运开始：{task_label}\n"
                            f"- 行程：`{trip_id}`\n"
                            f"- 仪器：{instrument}\n"
                            f"- 指定收货人：`{receiver_id}`\n"
                            f"- 详情（需认证）：[查看行程]({link})"
                        ),
                    },
                    "meta": {"kind": "trip_started", "trip_id": trip_id, "experiment": True},
                })
                return
            self._persist_outbox(
                f"trip_started:{trip_id}", "trip_started", "group", trip_id,
                {"trip_id": trip_id, "task_label": task_label, "instrument": instrument, "receiver_id": receiver_id},
            )
            return

        if event_type == "trip_ended":
            status = data.get("status") or trip.get("status") or "COMPLETED"
            if is_experiment:
                link = trip_link(self.config.base_url, trip_id)
                self._enqueue("test", {
                    "msgtype": "markdown",
                    "markdown": {
                        "title": f"行程结案 · {task_label}",
                        "text": (
                            f"### 行程结案：{task_label}\n"
                            f"- 行程：`{trip_id}`\n"
                            f"- 状态：{status}\n"
                            f"- 详情与归档（需认证）：[查看行程]({link})"
                        ),
                    },
                    "meta": {"kind": "trip_ended", "trip_id": trip_id, "status": status, "experiment": True},
                })
                return
            self._persist_outbox(
                f"trip_ended:{trip_id}", "trip_ended", "group", trip_id,
                {"trip_id": trip_id, "task_label": task_label, "status": status},
            )
            return

        if event_type == "trip_event":
            event = data.get("event") or {}
            kind = event.get("kind") or ""
            level = event.get("level") or "INFO"
            event_id = event.get("id")
            t_ms = event.get("t_ms", 0)
            link = trip_link(self.config.base_url, trip_id, event_id)
            label = EVENT_TITLES.get(kind, kind)

            if kind == "SIGN_REQUEST":
                if is_experiment:
                    return
                if trip.get("status") != "RUNNING" or trip.get("request_ms") != t_ms:
                    return
                request_ttl_ms = int(cfg.get("request_ttl_ms") or 300_000)
                last_t = trip.get("last_t_ms")
                if isinstance(last_t, int) and isinstance(t_ms, int) and last_t >= t_ms + request_ttl_ms:
                    return
                targets = self.config.users_for_actor(receiver_id)
                risk_ms = trip.get("risk_ms")
                card_ttl_s = max(60, int((request_ttl_ms + 999) // 1000))
                for uid in targets:
                    self._persist_outbox(
                        f"sign_request_card:{trip_id}:{t_ms}:{uid}",
                        "sign_request_card",
                        "card",
                        trip_id,
                        {
                            "trip_id": trip_id,
                            "task_label": task_label,
                            "instrument": instrument,
                            "receiver_id": receiver_id,
                            "to_user_id": uid,
                            "request_ms": t_ms,
                            "risk_ms": risk_ms,
                            "event_id": event_id,
                        },
                        ttl_s=card_ttl_s,
                    )
                return

            if level in ("WARN", "HIGH") or kind in ("GRANT", "REJECT", "GRANT_DENIED"):
                if is_experiment:
                    self._enqueue("test", {
                        "msgtype": "markdown",
                        "markdown": {
                            "title": f"{label} · {task_label}",
                            "text": (
                                f"### {label}（{level}）\n"
                                f"- 任务：{task_label}（`{trip_id}`）\n"
                                f"- 行程时刻：{t_ms / 1000:.2f} s\n"
                                f"- 说明：{event.get('detail', '')}\n"
                                f"- 事件详情（需认证）：[定位事件 #{event_id}]({link})"
                            ),
                        },
                        "meta": {"kind": kind, "level": level, "trip_id": trip_id, "event_id": event_id,
                                 "experiment": True},
                    })
                    return
                self._persist_outbox(
                    f"trip_event:{trip_id}:{event_id}", "trip_event", "group", trip_id,
                    {
                        "trip_id": trip_id,
                        "task_label": task_label,
                        "event_id": event_id,
                        "kind": kind,
                        "level": level,
                        "t_ms": t_ms,
                        "detail": event.get("detail", ""),
                    },
                )

    def _submit_decision(self, actor: str, action: str, trip_id: str, request_ms: int, risk_ms):
        if self.cloud is not None:
            data = {"trip_id": trip_id, "request_ms": request_ms}
            if action == "grant":
                data["risk_ms"] = risk_ms
            return self.cloud.relay_approval(actor, action, data)
        if self.collector is not None:
            from .control import Command
            from .engine import Decision
            decision = Decision(action, request_ms, risk_ms if action == "grant" else None)
            return self.collector.submit(Command(action, actor, trip_id, decision=decision))
        return {
            "ok": False,
            "device_offline": True,
            "unavailable": True,
            "outcome_unknown": False,
            "message": "未连接审批执行通道",
        }

    def _verify_and_parse_inbound(
        self, headers, raw_body: bytes, payload: dict | None, *, now_ms: int | None = None,
    ) -> tuple[int, dict] | tuple[None, tuple[dict, int]]:
        """先按单次毫秒时钟验签，再解析原始 JSON 正文；若传入 payload 须与签名正文一致。"""
        current_ms = int(time() * 1000) if now_ms is None else int(now_ms)
        try:
            verify_dingtalk_signature(self.config.callback_secret, headers, raw_body, now_ms=current_ms)
        except PermissionError as error:
            return 401, {"ok": False, "message": str(error)}
        try:
            parsed = json.loads(raw_body)
        except (ValueError, UnicodeError, RecursionError):
            return 400, {"ok": False, "message": "无效 JSON"}
        if not isinstance(parsed, dict):
            return 400, {"ok": False, "message": "需要 JSON 对象"}
        if payload is not None and payload != parsed:
            return 400, {"ok": False, "message": "请求正文与签名内容不一致"}
        return None, (parsed, current_ms // 1000)

    def handle_card_callback(self, headers, raw_body: bytes, payload: dict | None = None, *, now_ms: int | None = None) -> tuple[int, dict]:
        """处理钉钉个人互动卡片审批回调：验签 -> 解析 JSON -> 静态参数/权限/风险校验 -> 原子消费 callback_id -> 统一审批裁决。"""
        from .control import Rejected

        err_status, data_or_err = self._verify_and_parse_inbound(headers, raw_body, payload, now_ms=now_ms)
        if err_status is not None:
            return err_status, data_or_err
        payload, now_sec = data_or_err

        callback_id = payload.get("callback_id")
        try:
            replayed = self._is_callback_consumed(callback_id, now=now_sec)
        except ValueError as error:
            return 400, {"ok": False, "message": str(error)}
        except (sqlite3.Error, OSError) as error:
            LOG.warning("钉钉卡片回调预查去重库失败（stage=precheck_callback）：%s", type(error).__name__)
            return 503, {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "card_status": "UNAVAILABLE",
                "message": "审批服务暂时不可用，命令未发出",
            }
        if replayed:
            return 409, {"ok": False, "replayed": True, "message": "重复的卡片回调，已忽略"}

        user_id = payload.get("user_id")
        if not isinstance(user_id, str):
            return 403, {"ok": False, "message": "缺少平台用户标识"}
        actor = self.config.actor_for_user(user_id)
        if actor is None:
            return 403, {"ok": False, "message": "该钉钉账号尚未绑定系统身份"}
        if actor == "visitor":
            return 403, {"ok": False, "message": "访客无权审批"}

        action = payload.get("action")
        trip_id = payload.get("trip_id")
        request_ms = payload.get("request_ms")
        risk_ms = payload.get("risk_ms")
        raw_ack = payload.get("risk_acknowledged", False)
        if type(raw_ack) is not bool:
            return 400, {"ok": False, "message": "risk_acknowledged 须为布尔值"}
        if action not in ("grant", "reject") or not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id):
            return 400, {"ok": False, "message": "审批参数无效"}
        if type(request_ms) is not int or request_ms < 0:
            return 400, {"ok": False, "message": "申请时刻无效"}
        if risk_ms is not None and (type(risk_ms) is not int or risk_ms < 0):
            return 400, {"ok": False, "message": "风险时刻无效"}

        # 强制校验服务端签发的卡片动作令牌，防跨人转发、缺令牌伪造或改写动作参数
        action_token = payload.get("action_token")
        expected_token = sign_card_action(
            self.config.callback_secret, user_id, action, trip_id, request_ms,
            risk_ms if action == "grant" else None,
        )
        if not isinstance(action_token, str) or not action_token or not action_token.isascii() or not hmac.compare_digest(action_token, expected_token):
            return 403, {"ok": False, "message": "卡片动作令牌缺失、无效或与操作人不匹配"}

        path = trip_path(self.data_dir, trip_id)
        if not path.is_file():
            return 404, {"ok": False, "message": "未找到对应行程"}
        try:
            trip = load_trip_metadata(path)
            cfg = json.loads(trip.get("settings_json") or "{}")
            if not isinstance(cfg, dict):
                raise ValueError("settings_json 格式无效")
        except (OSError, ValueError, sqlite3.Error):
            return 503, {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "card_status": "UNAVAILABLE",
                "message": "行程元数据暂时不可读",
            }

        if trip.get("scenario") == "experiment" or cfg.get("receiver_id") != actor:
            return 403, {"ok": False, "message": "仅本趟指定收货人可处理该签收申请"}

        current_risk = trip.get("risk_ms")
        if action == "grant" and (current_risk is not None or risk_ms is not None) and raw_ack is not True:
            return 409, {"ok": False, "requires_risk_ack": True,
                         "message": "本趟存在运输风险，须先确认风险后才能批准开盖"}

        # 静态与风险确认全部通过后、进入业务审批执行前原子消费 callback_id
        try:
            consumed = self._consume_callback_id(callback_id, now=now_sec)
        except (sqlite3.Error, OSError) as error:
            LOG.warning("钉钉卡片回调写入去重库失败（stage=consume_callback）：%s", type(error).__name__)
            return 503, {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "card_status": "UNAVAILABLE",
                "message": "审批服务暂时不可用，命令未发出",
            }
        if not consumed:
            return 409, {"ok": False, "replayed": True, "message": "重复的卡片回调，已忽略"}

        try:
            result = self._submit_decision(actor, action, trip_id, request_ms, risk_ms)
        except (Rejected, ValueError) as error:
            return 400, {"ok": False, "message": str(error)}
        except Exception as error:
            LOG.warning(
                "钉钉卡片审批执行异常（stage=submit_decision, trip_id=%s）：%s",
                trip_id, type(error).__name__,
            )
            return 503, {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": True,
                "card_status": "UNAVAILABLE",
                "message": "审批执行通道暂时不可用，请先核对本趟最新记录",
            }

        if not isinstance(result, dict) or not result:
            LOG.warning("钉钉卡片审批收到空或非法回执（stage=submit_decision, trip_id=%s）", trip_id)
            return 503, {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": True,
                "card_status": "UNAVAILABLE",
                "message": "审批执行通道返回异常，请先核对本趟最新记录",
            }
        if result.get("forbidden"):
            return 403, result | {"card_status": "FORBIDDEN"}
        if (
            result.get("unavailable")
            or result.get("device_offline")
            or result.get("outcome_unknown")
            or result.get("command_status") == "EXPIRED"
        ):
            safe = sanitize_unavailable_result(result, action=action, stage="card_callback")
            if safe.get("message") != result.get("message"):
                LOG.warning(
                    "钉钉卡片审批回执已脱敏（stage=card_callback, trip_id=%s, block=%s, unknown=%s）",
                    trip_id,
                    result.get("approval_block_reason"),
                    bool(result.get("outcome_unknown")),
                )
            return 503, safe | {"card_status": "UNAVAILABLE"}
        if not result.get("ok"):
            return 409, result | {"card_status": "REJECTED_OR_SETTLED"}
        return 200, result | {
            "card_status": "GRANTED" if action == "grant" else "REJECTED",
            "actor": actor,
            "detail_url": trip_link(self.config.base_url, trip_id),
        }

    def handle_query_command(self, headers, raw_body: bytes, payload: dict | None = None, *, now_ms: int | None = None) -> tuple[int, dict]:
        """处理钉钉机器人只读查询指令，按预绑定身份与行程归属严格鉴权。"""
        err_status, data_or_err = self._verify_and_parse_inbound(headers, raw_body, payload, now_ms=now_ms)
        if err_status is not None:
            return err_status, data_or_err
        payload, now_sec = data_or_err

        callback_id = payload.get("callback_id")
        try:
            replayed = self._is_callback_consumed(callback_id, now=now_sec)
        except ValueError as error:
            return 400, {"ok": False, "message": str(error)}
        except (sqlite3.Error, OSError) as error:
            LOG.warning("钉钉查询预查去重库失败（stage=precheck_query）：%s", type(error).__name__)
            return 503, {"ok": False, "unavailable": True, "message": "查询服务暂时不可用，请稍后重试"}
        if replayed:
            return 409, {"ok": False, "replayed": True, "message": "重复的查询请求"}

        user_id = payload.get("user_id")
        actor = self.config.actor_for_user(user_id) if isinstance(user_id, str) else None
        if actor is None or actor == "visitor":
            return 403, {"ok": False, "message": "无权查询正式行程记录"}

        raw_text = payload.get("text", "")
        if not isinstance(raw_text, str) or len(raw_text) > 256:
            return 400, {"ok": False, "message": "查询文本无效"}
        parts = raw_text.strip().split()
        cmd = parts[0].lower() if parts else "status"
        if cmd not in ("status", "trips") and not (cmd == "trip" and len(parts) == 2):
            return 400, {"ok": False, "message": "支持的查询指令：status、trips、trip <TR-...>"}

        try:
            consumed = self._consume_callback_id(callback_id, now=now_sec)
        except (sqlite3.Error, OSError) as error:
            LOG.warning("钉钉查询写入去重库失败（stage=consume_query）：%s", type(error).__name__)
            return 503, {"ok": False, "unavailable": True, "message": "查询服务暂时不可用，请稍后重试"}
        if not consumed:
            return 409, {"ok": False, "replayed": True, "message": "重复的查询请求"}

        if cmd == "status":
            if self.cloud is not None:
                st = self.cloud.status_for_actor(actor)
                return 200, {"ok": True, "command": "status", "status": st,
                             "url": self.config.base_url.rstrip("/") + "/"}
            return 200, {"ok": True, "command": "status",
                         "status": {"device_online": True, "mode": "local"},
                         "url": self.config.base_url.rstrip("/") + "/"}

        if cmd == "trips":
            rows = [
                {
                    "id": t["id"], "status": t.get("status"), "scenario": t.get("scenario"),
                    "started_utc": t.get("started_utc"),
                    "url": trip_link(self.config.base_url, t["id"]),
                }
                for t in list_trips(self.data_dir)
                if can_read_trip(actor, t)
            ][:10]
            return 200, {"ok": True, "command": "trips", "trips": rows}

        trip_id = parts[1]
        if not TRIP_ID.fullmatch(trip_id):
            return 404, {"ok": False, "message": "未找到行程"}
        path = trip_path(self.data_dir, trip_id)
        if not path.is_file():
            return 404, {"ok": False, "message": "未找到行程"}
        try:
            trip = load_trip_metadata(path)
            if not can_read_trip(actor, trip):
                return 404, {"ok": False, "message": "未找到行程"}
            with closing(open_readonly(path)) as db:
                events = [
                    dict(r) for r in db.execute(
                        "SELECT id, t_ms, kind, level, detail FROM events ORDER BY id DESC LIMIT 10"
                    )
                ]
        except (OSError, ValueError, sqlite3.Error):
            return 503, {"ok": False, "message": "行程记录暂时不可读"}
        return 200, {
            "ok": True, "command": "trip",
            "trip": {"id": trip["id"], "status": trip.get("status"), "last_t_ms": trip.get("last_t_ms"),
                     "url": trip_link(self.config.base_url, trip["id"])},
            "events": [e | {"url": trip_link(self.config.base_url, trip["id"], e["id"])} for e in events],
        }
