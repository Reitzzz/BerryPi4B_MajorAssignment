"""边端断点续传器。

只读消费本地正式行程目录（绝不同步隔离实验、账号或私钥），
优先同步心跳/审批指令与事件摘要，再分批续传原始帧与归档包。
云端确认持久化后才推进本地游标，延迟或断网不得阻塞本地采集。
"""
import argparse
from contextlib import closing
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import secrets
import shutil
import signal
import socket
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .accounts import Accounts
from .cloud import (
    ALLOWED_REMOTE_ACTIONS, MAX_DIAGNOSTICS_BATCH, MAX_EDGE_JSON_BYTES, MAX_EVENTS_BATCH,
    MAX_SAMPLES_BATCH, load_edge_secret, sha256_bytes, sha256_file, sign_edge_request,
)
from .control import (
    Command, REQUEST_LIMIT, REQUEST_TIMEOUT, Rejected, encode_request,
    sanitize_unavailable_result, socket_path,
)
from .engine import Decision
from .evidence import EVENT_FIELDS, SAMPLE_FIELDS
from .storage import TRIP_ID, history_revision, list_trips, open_readonly, read_trip, trip_path


LOG = logging.getLogger(__name__)
CURSOR_FILE = "edge_sync_cursor.json"
REPLY_RETRY_DELAYS = (0.15, 0.40, 0.80)


class EdgeHttpError(RuntimeError):
    """云端拒绝同步或返回非 200 时的结构化错误，保留 HTTP 状态码供重试分类。"""

    def __init__(self, status: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.data = data or {}


class LocalCollectorUnavailable(RuntimeError):
    """请求尚未发送至本地采集器前即可确认采集器不可达（确定未执行）。"""


class CommandExpiredBeforeSend(RuntimeError):
    """远程审批命令在真正发送至本地采集器之前已超过有效期限（确定未执行）。"""


class OversizeRecordError(RuntimeError):
    """单条记录或行程元数据超过云端 JSON 负载上限且无法进一步拆分。"""

    def __init__(self, trip_id: str, record_kind: str, record_key, size_bytes: int):
        super().__init__(
            f"行程 {trip_id} 单条 {record_kind}（key={record_key}）序列化后 {size_bytes} 字节，"
            f"超过云端上限 {MAX_EDGE_JSON_BYTES} 字节且不可拆分"
        )
        self.trip_id = trip_id
        self.record_kind = record_kind
        self.record_key = record_key
        self.size_bytes = size_bytes


class _InterruptibleFileReader:
    """流式读取归档文件并在分块间响应停止信号，避免整包读入内存或退出悬挂。"""

    def __init__(self, stream, expected_size: int, stop: Event):
        self._stream = stream
        self._expected_size = expected_size
        self._stop = stop
        self._read_bytes = 0

    def __len__(self) -> int:
        return self._expected_size

    def read(self, size: int = -1) -> bytes:
        if self._stop.is_set():
            raise ConnectionError("边端续传已停止，中止归档上传")
        chunk_size = 65536 if size is None or size < 0 else min(size, 65536)
        chunk = self._stream.read(chunk_size)
        if not chunk:
            if self._read_bytes != self._expected_size:
                raise OSError("归档文件在上传期间大小发生变化")
            return b""
        self._read_bytes += len(chunk)
        if self._read_bytes > self._expected_size:
            raise OSError("归档文件在上传期间大小超过预期")
        return chunk


def _stat_tuple(path: Path) -> list[int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def _trip_revision(path: Path) -> list:
    rev = [list(item) if item is not None else None for item in history_revision(path)]
    rev.append(_stat_tuple(path.parent / "evidence.zip"))
    return rev


def _socket_request_with_timeout(
    path: Path,
    token: str,
    action: str,
    fields: dict,
    timeout: float,
    *,
    send_deadline: float | None = None,
) -> dict:
    try:
        message = encode_request(token, action, **fields)
    except (TypeError, ValueError) as error:
        raise LocalCollectorUnavailable("本地控制命令编码失败，命令未发出") from error
    if len(message) > REQUEST_LIMIT:
        raise LocalCollectorUnavailable("本地控制命令超出长度上限，命令未发出")
    if send_deadline is not None and monotonic() >= send_deadline:
        raise CommandExpiredBeforeSend("远程审批命令到达发送阶段前已过期，未执行")
    with socket.socket(socket.AF_UNIX) as client:
        connect_timeout = min(timeout, max(0.05, send_deadline - monotonic())) if send_deadline is not None else timeout
        client.settimeout(connect_timeout)
        try:
            client.connect(str(path))
        except OSError as error:
            raise LocalCollectorUnavailable("无法连接本地采集器，命令未发出") from error
        if send_deadline is not None and monotonic() >= send_deadline:
            raise CommandExpiredBeforeSend("远程审批命令连接后已过期，未发送")
        read_deadline = monotonic() + timeout
        client.settimeout(max(0.05, read_deadline - monotonic()))
        client.sendall(message)
        buf = bytearray()
        while True:
            remaining = read_deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("等待本地采集器回执超时")
            client.settimeout(remaining)
            chunk = client.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk or len(buf) > REQUEST_LIMIT * 4:
                break
        line = bytes(buf).splitlines()[0] if buf else b""
        if not line:
            raise ValueError("本地采集器回执为空")
        res = json.loads(line)
        if not isinstance(res, dict):
            raise ValueError("本地采集器回执格式无效")
        return res


class EdgeSyncClient:
    def __init__(self, data_dir: Path, cloud_url: str, device_id: str, edge_secret: bytes, *,
                 collector=None, batch_size: int = 250, timeout_s: float = 8.0,
                 interval_s: float = 1.0, transport=None):
        self.data_dir = data_dir.resolve()
        self.cloud_url = cloud_url.rstrip("/")
        self.device_id = device_id
        self.edge_secret = edge_secret
        self.collector = collector
        self.batch_size = max(1, min(batch_size, MAX_SAMPLES_BATCH))
        self.timeout_s = timeout_s
        self.interval_s = interval_s
        self.transport = transport or self._http_request
        self.stop = Event()
        self.cursor_path = self.data_dir / CURSOR_FILE
        self.cursor = self._load_cursor()

        self._trip_list_cache: dict = {}
        self._backlog_cache: dict[str, tuple[list, int, str | None, int, int]] = {}
        self._backlog_lock = Lock()
        self._backlog_snapshot: dict = {"pending_samples": 0, "pending_archives": 0}
        self._status_lock = Lock()
        self._last_trusted_mode: str | None = (
            self.collector.mode
            if self.collector is not None and getattr(self.collector, "mode", None) in ("simulator", "hardware")
            else None
        )
        default_mode = self._last_trusted_mode or "unknown"
        self._status_snapshot: dict = {
            "mode": default_mode,
            "collector_available": self.collector is not None,
            "lid_closed": False,
            "monitoring": None,
        }
        self._command_queue: Queue = Queue()
        self._reply_queue: Queue = Queue()
        self._archive_queue: Queue = Queue(maxsize=16)
        self._archive_results: Queue = Queue()
        self._archive_lock = Lock()
        self._archive_inflight: set[tuple[str, int, int]] = set()
        self._executed_lock = Lock()
        self._executed_cmds: set[str] = set()
        self._accounts_lock = Lock()
        self._accounts_cache: tuple[tuple[int, int, int, int, int] | None, Accounts] | None = None
        self._history_cursor = 0

    def _load_cursor(self) -> dict:
        if not self.cursor_path.is_file():
            return {"trips": {}}
        try:
            data = json.loads(self.cursor_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("trips"), dict):
                return data
        except (OSError, ValueError):
            LOG.warning("续传游标损坏，将从头安全补传（云端按主键幂等去重）")
        return {"trips": {}}

    def _save_cursor(self):
        tmp = self.cursor_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cursor, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.cursor_path)

    def _trip_cursor(self, trip_id: str) -> dict:
        cur = self.cursor["trips"].get(trip_id)
        if not isinstance(cur, dict):
            cur = {}
            self.cursor["trips"][trip_id] = cur
        cur.setdefault("last_sample_ms", -1)
        cur.setdefault("last_diag_ms", -1)
        cur.setdefault("last_event_id", 0)
        cur.setdefault("last_shock", None)
        cur.setdefault("meta_sig", "")
        cur.setdefault("terminal_events_done", False)
        cur.setdefault("archive_sha256", None)
        cur.setdefault("archive_size", None)
        cur.setdefault("archive_mtime_ns", None)
        cur.setdefault("archive_cached_sha256", None)
        cur.setdefault("archive_cached_size", None)
        cur.setdefault("archive_cached_mtime_ns", None)
        cur.setdefault("caught_up_rev", None)
        cur.setdefault("blocked_oversize", None)
        return cur

    def _http_request(self, method: str, path: str, body, extra_headers: dict[str, str],
                      *, timeout: float | None = None):
        url = self.cloud_url + path
        req = Request(url, data=body, method=method, headers=extra_headers)
        req_timeout = self.timeout_s if timeout is None else timeout
        try:
            with urlopen(req, timeout=req_timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else {}
        except HTTPError as error:
            raw = error.read()
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"message": raw.decode("utf-8", errors="replace")}
            return error.code, parsed
        except (URLError, OSError, TimeoutError) as error:
            raise ConnectionError(f"边云通信失败：{error}") from error

    def _send_request(self, method: str, path: str, body, headers: dict[str, str], *, timeout: float | None = None):
        if self.transport == self._http_request:
            return self._http_request(method, path, body, headers, timeout=timeout)
        return self.transport(method, path, body, headers)

    def _post_signed(self, path: str, body, content_type: str = "application/json",
                     extra: dict[str, str] | None = None, *, body_hash: str | None = None,
                     timeout: float | None = None) -> dict:
        ts = str(int(time()))
        nonce = secrets.token_hex(16)
        digest = sha256_bytes(body) if body_hash is None else body_hash
        parsed_path = urlparse(self.cloud_url + path).path
        sig = sign_edge_request(self.edge_secret, self.device_id, "POST", parsed_path, ts, nonce, digest)
        headers = {
            "Content-Type": content_type,
            "X-Device-Id": self.device_id,
            "X-Timestamp": ts,
            "X-Nonce": nonce,
            "X-Body-Sha256": digest,
            "X-Signature": sig,
        }
        if extra:
            headers.update(extra)
        status, data = self._send_request("POST", path, body, headers, timeout=timeout)
        if status != 200 or not data.get("ok"):
            raise EdgeHttpError(status, data.get("message") or f"云端拒绝同步（HTTP {status}）", data)
        return data

    def _post_json(self, path: str, payload: dict, *, timeout: float | None = None) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._post_signed(path, body, "application/json", timeout=timeout)

    def _get_accounts(self) -> Accounts:
        path = self.data_dir / "accounts.json"
        try:
            st = path.stat()
            stamp: tuple[int, int, int, int, int] | None = (
                st.st_dev, st.st_ino, st.st_mode, st.st_mtime_ns, st.st_size,
            )
        except OSError:
            stamp = None
        with self._accounts_lock:
            if self._accounts_cache is not None and self._accounts_cache[0] == stamp:
                return self._accounts_cache[1]
            accounts = Accounts.load(self.data_dir)
            self._accounts_cache = (stamp, accounts)
            return accounts

    def _submit_local(
        self, actor: str, action: str, fields: dict, *,
        decision: Decision | None = None, send_deadline: float | None = None,
    ) -> dict:
        if self.collector is not None:
            if send_deadline is not None and monotonic() >= send_deadline:
                raise CommandExpiredBeforeSend("远程审批命令发送前已过期，未执行")
            if action == "status":
                return self.collector.submit(Command("status", actor, None))
            dec = decision if decision is not None else Decision(action, fields.get("request_ms"), fields.get("risk_ms"))
            return self.collector.submit(Command(action, actor, fields["trip_id"], decision=dec))
        if os.name == "posix":
            sock = socket_path(self.data_dir)
            if sock.exists():
                try:
                    token = self._get_accounts().issue_token(actor, ttl=30)
                except (OSError, ValueError) as error:
                    raise LocalCollectorUnavailable("本地账号配置不可用，命令未发出") from error
                timeout = min(self.timeout_s, 2.0) if action == "status" else float(REQUEST_TIMEOUT + 1)
                return _socket_request_with_timeout(
                    sock, token, action, fields, timeout, send_deadline=send_deadline,
                )
        raise LocalCollectorUnavailable("边端未连接到本地采集器")

    def _local_status(self) -> dict:
        try:
            res = self._submit_local("shipper", "status", {})
            if not isinstance(res, dict) or not res.get("ok", True):
                raise RuntimeError("本地采集器状态异常")
        except Exception:
            fallback_mode = self._last_trusted_mode or (
                self.collector.mode
                if self.collector is not None and getattr(self.collector, "mode", None) in ("simulator", "hardware")
                else "unknown"
            )
            return {
                "mode": fallback_mode,
                "collector_available": False,
                "lid_closed": False,
                "monitoring": None,
            }
        monitoring = res.get("monitoring")
        if monitoring and monitoring.get("scenario") == "experiment":
            monitoring = None
        reported_mode = res.get("mode")
        if reported_mode in ("simulator", "hardware"):
            self._last_trusted_mode = reported_mode
            mode = reported_mode
        else:
            mode = self._last_trusted_mode or (
                self.collector.mode
                if self.collector is not None and getattr(self.collector, "mode", None) in ("simulator", "hardware")
                else "unknown"
            )
        return {
            "mode": mode,
            "collector_available": True,
            "lid_closed": bool(res.get("lid_closed", False)),
            "monitoring": monitoring,
        }

    def _get_status_snapshot(self) -> dict:
        with self._status_lock:
            return dict(self._status_snapshot)

    def _set_status_snapshot(self, status: dict):
        with self._status_lock:
            self._status_snapshot = dict(status)

    def _get_backlog_snapshot(self) -> dict:
        with self._backlog_lock:
            return dict(self._backlog_snapshot)

    def _set_backlog_snapshot(self, backlog: dict):
        with self._backlog_lock:
            self._backlog_snapshot = dict(backlog)

    def _formal_trips(self) -> list[dict]:
        # 只扫描正式行程目录并复用目录缓存，绝不同步 experiments/
        return [
            t for t in list_trips(self.data_dir, self._trip_list_cache)
            if TRIP_ID.fullmatch(t.get("id", "")) and t.get("status") != "UNREADABLE"
            and t.get("scenario") != "experiment"
        ]

    def _compute_backlog(self, *, trips: list[dict] | None = None) -> dict:
        pending_samples = 0
        pending_archives = 0
        trips = self._formal_trips() if trips is None else trips
        seen_ids = set()
        for trip in trips:
            tid = trip["id"]
            seen_ids.add(tid)
            cur = self._trip_cursor(tid)
            path = trip_path(self.data_dir, tid)
            if not path.is_file():
                continue
            rev = _trip_revision(path)
            if cur.get("caught_up_rev") == rev:
                self._backlog_cache[tid] = (rev, cur["last_sample_ms"], cur.get("archive_sha256"), 0, 0)
                continue
            cached = self._backlog_cache.get(tid)
            if (
                cached is not None
                and cached[0] == rev
                and cached[1] == cur["last_sample_ms"]
                and cached[2] == cur.get("archive_sha256")
            ):
                pending_samples += cached[3]
                pending_archives += cached[4]
                continue
            try:
                with closing(open_readonly(path)) as db:
                    last_ms = cur["last_sample_ms"]
                    p_samples = db.execute(
                        "SELECT COUNT(*) FROM samples WHERE t_ms > ?", (last_ms,)
                    ).fetchone()[0]
            except (OSError, sqlite3.Error):
                continue
            archive = path.parent / "evidence.zip"
            p_archives = 0
            if trip.get("status") == "COMPLETED" and archive.is_file():
                st = archive.stat()
                uploaded_same = (
                    cur.get("archive_sha256") is not None
                    and cur.get("archive_size") == st.st_size
                    and cur.get("archive_mtime_ns") == st.st_mtime_ns
                )
                if not uploaded_same:
                    p_archives = 1
            self._backlog_cache[tid] = (rev, cur["last_sample_ms"], cur.get("archive_sha256"), p_samples, p_archives)
            pending_samples += p_samples
            pending_archives += p_archives
        for stale in list(self._backlog_cache):
            if stale not in seen_ids:
                del self._backlog_cache[stale]
        snapshot = {"pending_samples": pending_samples, "pending_archives": pending_archives}
        self._set_backlog_snapshot(snapshot)
        return snapshot

    def _send_command_reply(self, cmd_id: str, result: dict, deadline: float, *,
                            draining: bool = False, stop_event: Event | None = None) -> bool:
        max_attempts = 1 if draining else (1 + len(REPLY_RETRY_DELAYS))
        for attempt in range(max_attempts):
            remaining = deadline - monotonic()
            if attempt > 0 and remaining <= 0.05:
                break
            if draining:
                attempt_timeout = max(0.2, min(self.timeout_s, 1.0, remaining if remaining > 0 else 1.0))
            else:
                attempt_timeout = max(0.2, min(self.timeout_s, remaining)) if remaining > 0 else min(self.timeout_s, 1.0)
            try:
                self._post_json(f"/api/edge/commands/{cmd_id}/reply", result, timeout=attempt_timeout)
                return True
            except EdgeHttpError as error:
                retryable = error.status == 429 or error.status >= 500
                if not retryable:
                    LOG.warning("回传云端审批回执被拒绝（cmd_id=%s, HTTP %s）：%s", cmd_id, error.status, error)
                    return False
                last_error = error
            except ConnectionError as error:
                last_error = error
            except Exception as error:
                LOG.warning("回传云端审批回执发生异常（cmd_id=%s）：%s", cmd_id, error)
                return False

            if attempt < len(REPLY_RETRY_DELAYS) and not draining:
                if stop_event is not None and stop_event.is_set():
                    draining = True
                    deadline = min(deadline, monotonic() + min(self.timeout_s, 1.5))
                    continue
                wait_s = min(REPLY_RETRY_DELAYS[attempt], max(0.0, deadline - monotonic() - 0.05))
                if wait_s <= 0:
                    break
                if stop_event is not None:
                    if stop_event.wait(wait_s):
                        # 停机信号恰好在退避期间到达：若仍在排空预算内则立即做最后一次尝试
                        draining = True
                        deadline = min(deadline, monotonic() + min(self.timeout_s, 1.5))
                        continue
                else:
                    Event().wait(wait_s)
        LOG.warning("回传云端审批回执失败（cmd_id=%s，已耗尽重试）：%s", cmd_id, locals().get("last_error"))
        return False

    def _execute_remote_command(self, item: dict, received_at: float, *, async_reply: bool = False):
        cmd_id = item.get("cmd_id")
        action = item.get("action")
        actor = item.get("actor")
        trip_id = item.get("trip_id")
        payload = item.get("payload") or {}
        ttl_ms = item.get("ttl_remaining_ms", 0)
        if not cmd_id or action not in ALLOWED_REMOTE_ACTIONS:
            return
        with self._executed_lock:
            if cmd_id in self._executed_cmds:
                return
            self._executed_cmds.add(cmd_id)
            if len(self._executed_cmds) > 2048:
                self._executed_cmds.clear()
                self._executed_cmds.add(cmd_id)

        elapsed_ms = (monotonic() - received_at) * 1000
        if not isinstance(ttl_ms, (int, float)) or ttl_ms - elapsed_ms <= 0:
            result = {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": "远程审批命令到达边端时已过期，未执行",
            }
            reply_deadline = monotonic() + min(self.timeout_s, 1.5)
        else:
            send_deadline = received_at + float(ttl_ms) / 1000.0
            fields = {"trip_id": trip_id, "request_ms": payload.get("request_ms")}
            if action == "grant":
                fields["risk_ms"] = payload.get("risk_ms")
            decision = None
            try:
                decision = Decision(action, fields.get("request_ms"), fields.get("risk_ms"))
            except (Rejected, ValueError) as error:
                result = {"ok": False, "message": str(error)}
            else:
                try:
                    result = self._submit_local(
                        actor, action, fields, decision=decision, send_deadline=send_deadline,
                    )
                    if not isinstance(result, dict):
                        raise ValueError("本地审批回执不是对象")
                except Rejected as error:
                    result = {"ok": False, "message": str(error)}
                except CommandExpiredBeforeSend as error:
                    result = {
                        "ok": False,
                        "unavailable": True,
                        "outcome_unknown": False,
                        "message": str(error),
                    }
                except LocalCollectorUnavailable as error:
                    result = {
                        "ok": False,
                        "device_offline": True,
                        "collector_available": False,
                        "unavailable": True,
                        "outcome_unknown": False,
                        "message": str(error),
                    }
                except Exception as error:
                    # 请求可能已送达本地采集器（含超时、断连或回执 JSON 截断），严禁回报确定失败
                    result = {
                        "ok": False,
                        "unavailable": True,
                        "outcome_unknown": True,
                        "message": f"本地审批回执异常，结果未知，请核对本趟记录：{type(error).__name__}",
                    }
            # 审批已得出结果（含迟到完成）：为回执保留独立有限重试预算，支持云端 TIMEOUT -> COMPLETED 收敛
            reply_deadline = max(send_deadline, monotonic() + min(self.timeout_s, 3.0))

        if result.get("unavailable") or result.get("outcome_unknown"):
            safe = sanitize_unavailable_result(result, action=action, stage="remote_reply")
            if safe.get("message") != result.get("message"):
                LOG.warning(
                    "边端远程审批回执已脱敏（stage=remote_reply, cmd_id=%s, unknown=%s）",
                    cmd_id,
                    bool(result.get("outcome_unknown")),
                )
            result = safe

        if async_reply:
            self._reply_queue.put((cmd_id, result, reply_deadline))
        else:
            self._send_command_reply(cmd_id, result, reply_deadline)

    @staticmethod
    def _fit_trip_batch(trip_row: dict, revised_events: list[dict], new_events: list[dict],
                        diags: list[dict]) -> tuple[list[dict], list[dict]]:
        """确保单次 /api/edge/sync/trip 序列化负载不超过 MAX_EDGE_JSON_BYTES；不可再拆且仍超限时显式报错。"""
        cur_new = list(new_events)
        cur_diags = list(diags)
        tid = str(trip_row.get("id") or "")
        while True:
            body = json.dumps(
                {
                    "trip": trip_row,
                    "events": revised_events + cur_new,
                    "diagnostics": cur_diags,
                    "events_complete": False,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            if len(body) <= MAX_EDGE_JSON_BYTES:
                return cur_new, cur_diags
            if len(cur_new) + len(cur_diags) <= 1:
                if revised_events and (cur_new or cur_diags):
                    cur_new = []
                    cur_diags = []
                    continue
                if len(cur_diags) == 1:
                    raise OversizeRecordError(tid, "diagnostic", cur_diags[0].get("t_ms"), len(body))
                if len(cur_new) == 1:
                    raise OversizeRecordError(tid, "event", cur_new[0].get("id"), len(body))
                if revised_events:
                    raise OversizeRecordError(tid, "revised_event", revised_events[0].get("id"), len(body))
                raise OversizeRecordError(tid, "trip_meta", tid, len(body))
            if len(cur_diags) >= len(cur_new) and cur_diags:
                cur_diags = cur_diags[: len(cur_diags) // 2]
            elif cur_new:
                cur_new = cur_new[: len(cur_new) // 2]
            else:
                raise OversizeRecordError(tid, "trip_meta", tid, len(body))

    @staticmethod
    def _fit_samples_batch(trip_id: str, sample_rows: list) -> list:
        cur_rows = list(sample_rows)
        while True:
            body = json.dumps({"trip_id": trip_id, "samples": cur_rows}, ensure_ascii=False).encode("utf-8")
            if len(body) <= MAX_EDGE_JSON_BYTES:
                return cur_rows
            if len(cur_rows) <= 1:
                key = cur_rows[0][0] if cur_rows and isinstance(cur_rows[0], (list, tuple)) else None
                raise OversizeRecordError(trip_id, "sample", key, len(body))
            cur_rows = cur_rows[: len(cur_rows) // 2]

    def _read_trip_row(self, db, path: Path) -> dict:
        trip_row = dict(read_trip(db))
        failure = path.with_suffix(".error")
        if failure.is_file() and trip_row.get("status") == "RUNNING":
            try:
                trip_row["status"] = "INTERRUPTED"
                trip_row["error"] = failure.read_text(encoding="utf-8")
            except OSError:
                pass
        return trip_row

    def _sync_trip_record(
        self, trip_meta: dict, *, stop_event: Event | None = None,
        meta_only: bool = False, async_archive: bool = False,
        max_sample_batches: int = 1, on_batch_done=None,
    ) -> dict:
        tid = trip_meta["id"]
        path = trip_path(self.data_dir, tid)
        cur = self._trip_cursor(tid)
        stats = {"meta": False, "samples": 0, "archive": False}
        is_stopped = (lambda: stop_event is not None and stop_event.is_set())
        batch_callback = None if meta_only else on_batch_done

        rev = _trip_revision(path)
        if cur.get("caught_up_rev") == rev:
            return stats
        blocked = cur.get("blocked_oversize")
        if isinstance(blocked, dict):
            if blocked.get("rev") == rev:
                return stats
            cur["blocked_oversize"] = None
            self._save_cursor()

        # 1. 增量分批同步行程元数据、事件（含冲击峰值修订）与诊断
        trip_row = None
        meta_sig = ""
        max_event_id = 0
        max_diag_ms = -1
        while not is_stopped():
            with closing(open_readonly(path)) as db:
                db.execute("BEGIN")
                trip_row = self._read_trip_row(db, path)
                max_event_id = db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
                revised_events = []
                last_shock = cur.get("last_shock")
                if isinstance(last_shock, dict) and type(last_shock.get("id")) is int:
                    srow = db.execute(
                        f"SELECT {', '.join(EVENT_FIELDS)} FROM events WHERE id=?",
                        (last_shock["id"],),
                    ).fetchone()
                    if srow is not None and (
                        srow["peak_g"] != last_shock.get("peak_g")
                        or srow["peak_ms"] != last_shock.get("peak_ms")
                    ):
                        revised_events.append(dict(srow))

                event_quota = max(0, MAX_EVENTS_BATCH - len(revised_events))
                new_events = []
                if event_quota > 0:
                    new_events = [
                        dict(r) for r in db.execute(
                            f"SELECT {', '.join(EVENT_FIELDS)} FROM events WHERE id > ? ORDER BY id LIMIT ?",
                            (cur["last_event_id"], event_quota),
                        )
                    ]

                diags = []
                max_diag_ms = -1
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='diagnostics' AND type='table'").fetchone():
                    max_diag_row = db.execute("SELECT COALESCE(MAX(t_ms), -1) FROM diagnostics").fetchone()
                    max_diag_ms = max_diag_row[0]
                    diags = [
                        dict(r) for r in db.execute(
                            "SELECT t_ms, detail_json FROM diagnostics WHERE t_ms > ? ORDER BY t_ms LIMIT ?",
                            (cur["last_diag_ms"], MAX_DIAGNOSTICS_BATCH),
                        )
                    ]

            meta_sig = sha256_bytes(json.dumps(trip_row, sort_keys=True, ensure_ascii=False).encode("utf-8"))
            try:
                batch_new_events, batch_diags = self._fit_trip_batch(trip_row, revised_events, new_events, diags)
            except OversizeRecordError as err:
                cur["blocked_oversize"] = {
                    "rev": rev, "kind": err.record_kind, "key": err.record_key, "size": err.size_bytes,
                }
                self._save_cursor()
                LOG.error("行程 %s 存在不可拆分的超限记录，已暂停该行程同步直至源文件修正：%s", tid, err)
                return stats
            batch_events = revised_events + batch_new_events

            sent_max_event_id = batch_new_events[-1]["id"] if batch_new_events else cur["last_event_id"]
            sent_max_diag_ms = batch_diags[-1]["t_ms"] if batch_diags else cur["last_diag_ms"]
            has_more_events = max_event_id > sent_max_event_id
            has_more_diags = max_diag_ms > sent_max_diag_ms
            events_complete = not has_more_events and not has_more_diags

            is_terminal = trip_row.get("status") in ("COMPLETED", "INTERRUPTED")
            need_terminal_ack = is_terminal and not cur.get("terminal_events_done")
            need_send = (
                meta_sig != cur["meta_sig"]
                or bool(batch_events)
                or bool(batch_diags)
                or need_terminal_ack
            )
            if not need_send:
                break

            try:
                reply = self._post_json("/api/edge/sync/trip", {
                    "trip": trip_row,
                    "events": batch_events,
                    "diagnostics": batch_diags,
                    "events_complete": events_complete,
                })
                if sent_max_event_id > cur["last_event_id"]:
                    cur["last_event_id"] = sent_max_event_id
                latest_shock_in_batch = None
                for ev in batch_new_events:
                    if ev.get("kind") == "SHOCK":
                        latest_shock_in_batch = ev
                if latest_shock_in_batch is not None:
                    cur["last_shock"] = {
                        "id": latest_shock_in_batch["id"],
                        "peak_g": latest_shock_in_batch.get("peak_g"),
                        "peak_ms": latest_shock_in_batch.get("peak_ms"),
                    }
                elif revised_events:
                    rev_ev = revised_events[-1]
                    cur["last_shock"] = {
                        "id": rev_ev["id"],
                        "peak_g": rev_ev.get("peak_g"),
                        "peak_ms": rev_ev.get("peak_ms"),
                    }
                diag_ack = max(sent_max_diag_ms, reply.get("last_diag_ms", -1))
                if diag_ack > cur["last_diag_ms"]:
                    cur["last_diag_ms"] = diag_ack
                if events_complete:
                    cur["meta_sig"] = meta_sig
                    if is_terminal:
                        cur["terminal_events_done"] = True
                self._save_cursor()
                stats["meta"] = True
            finally:
                if batch_callback is not None and not is_stopped():
                    batch_callback()
            if not (has_more_events or has_more_diags):
                break

        if is_stopped() or trip_row is None or meta_only:
            return stats

        # 2. 分批同步原始采样帧（有界多批续传），仅在云端确认持久化后推进游标
        max_sample_t = None
        for _ in range(max(1, max_sample_batches)):
            if is_stopped():
                break
            with closing(open_readonly(path)) as db:
                db.execute("BEGIN")
                sample_rows = [
                    list(r) for r in db.execute(
                        f"SELECT {', '.join(SAMPLE_FIELDS)} FROM samples WHERE t_ms > ? ORDER BY t_ms LIMIT ?",
                        (cur["last_sample_ms"], self.batch_size),
                    )
                ]
                max_sample_t = db.execute("SELECT MAX(t_ms) FROM samples").fetchone()[0]

            if not sample_rows:
                break
            try:
                sample_rows = self._fit_samples_batch(tid, sample_rows)
            except OversizeRecordError as err:
                cur["blocked_oversize"] = {
                    "rev": rev, "kind": err.record_kind, "key": err.record_key, "size": err.size_bytes,
                }
                self._save_cursor()
                LOG.error("行程 %s 存在不可拆分的超限采样记录，已暂停该行程同步直至源文件修正：%s", tid, err)
                return stats
            try:
                reply = self._post_json("/api/edge/sync/samples", {
                    "trip_id": tid,
                    "samples": sample_rows,
                })
                ack = reply.get("ack_t_ms", -1)
                if ack > cur["last_sample_ms"]:
                    cur["last_sample_ms"] = ack
                    self._save_cursor()
                stats["samples"] += len(sample_rows)
            finally:
                if batch_callback is not None and not is_stopped():
                    batch_callback()
            if max_sample_t is None or cur["last_sample_ms"] >= max_sample_t:
                break

        if is_stopped():
            return stats

        # 3. 结案归档包在事件、诊断、采样均已追平后流式上传并缓存摘要
        events_caught_up = cur["last_event_id"] >= max_event_id and (
            trip_row.get("status") not in ("COMPLETED", "INTERRUPTED") or bool(cur.get("terminal_events_done"))
        )
        diags_caught_up = cur["last_diag_ms"] >= max_diag_ms
        samples_caught_up = max_sample_t is None or cur["last_sample_ms"] >= max_sample_t
        archive = path.parent / "evidence.zip"
        archive_synced = True
        if trip_row.get("status") == "COMPLETED" and archive.is_file():
            archive_synced = False
            if events_caught_up and diags_caught_up and samples_caught_up:
                if async_archive:
                    archive_synced = self._schedule_archive_upload(tid, archive, cur, rev)
                else:
                    archive_synced = self._sync_archive_if_needed(tid, archive, cur, stats, stop_event=stop_event)

        # 4. 终态行程完全追平后记录版本指纹，下轮直接跳过扫库与摘要重算
        if (
            trip_row.get("status") in ("COMPLETED", "INTERRUPTED")
            and cur["meta_sig"] == meta_sig
            and events_caught_up
            and diags_caught_up
            and samples_caught_up
            and archive_synced
        ):
            rev_after = _trip_revision(path)
            if rev_after == rev:
                cur["caught_up_rev"] = rev_after
                self._save_cursor()

        return stats

    def _sync_archive_if_needed(self, tid: str, archive: Path, cur: dict, stats: dict,
                                *, stop_event: Event | None = None) -> bool:
        try:
            st1 = archive.stat()
        except FileNotFoundError:
            return False
        if (
            cur.get("archive_sha256") is not None
            and cur.get("archive_size") == st1.st_size
            and cur.get("archive_mtime_ns") == st1.st_mtime_ns
        ):
            return True

        if (
            cur.get("archive_cached_sha256") is not None
            and cur.get("archive_cached_size") == st1.st_size
            and cur.get("archive_cached_mtime_ns") == st1.st_mtime_ns
        ):
            digest = cur["archive_cached_sha256"]
            size2, mtime2 = st1.st_size, st1.st_mtime_ns
        else:
            digest = sha256_file(archive)
            try:
                st2 = archive.stat()
            except FileNotFoundError:
                return False
            if st2.st_size != st1.st_size or st2.st_mtime_ns != st1.st_mtime_ns:
                LOG.info("归档文件 %s 在计算摘要期间变动，下轮重试", tid)
                return False
            size2, mtime2 = st2.st_size, st2.st_mtime_ns
            cur["archive_cached_sha256"] = digest
            cur["archive_cached_size"] = size2
            cur["archive_cached_mtime_ns"] = mtime2
            self._save_cursor()

        if cur.get("archive_sha256") == digest:
            cur["archive_size"] = size2
            cur["archive_mtime_ns"] = mtime2
            self._save_cursor()
            return True

        with archive.open("rb") as raw_stream:
            reader = _InterruptibleFileReader(raw_stream, size2, stop_event or Event())
            self._post_signed(
                f"/api/edge/sync/archive/{tid}",
                reader,
                content_type="application/zip",
                extra={
                    "X-Archive-Sha256": digest,
                    "Content-Length": str(size2),
                },
                body_hash=digest,
            )

        try:
            st_after = archive.stat()
        except FileNotFoundError:
            return False
        if st_after.st_size != size2 or st_after.st_mtime_ns != mtime2:
            LOG.info("归档文件 %s 在上传期间变动，下轮重新校验上传", tid)
            return False

        cur["archive_sha256"] = digest
        cur["archive_size"] = size2
        cur["archive_mtime_ns"] = mtime2
        self._save_cursor()
        stats["archive"] = True
        return True

    def _heartbeat_once(self, *, status: dict, backlog: dict, async_commands: bool = False) -> dict:
        disk_free = shutil.disk_usage(self.data_dir).free
        hb_sent_at = monotonic()
        hb = self._post_json("/api/edge/heartbeat", {
            "mode": status["mode"],
            "collector_available": bool(status.get("collector_available", True)),
            "lid_closed": status["lid_closed"],
            "monitoring": status["monitoring"],
            "backlog": backlog,
            "disk_free_bytes": disk_free,
        })
        # 使用发送心跳前的单调时钟作为命令基准，保守扣除整个心跳往返耗时
        for cmd in hb.get("commands", []):
            if async_commands:
                self._command_queue.put((cmd, hb_sent_at))
            else:
                self._execute_remote_command(cmd, hb_sent_at, async_reply=False)
        return hb

    def _schedule_archive_upload(self, tid: str, archive: Path, cur: dict, rev: list) -> bool:
        """后台模式下将终态归档摘要计算与上传交给独立工作线程，避免慢归档阻塞活跃元数据。"""
        try:
            st = archive.stat()
        except FileNotFoundError:
            return False
        if (
            cur.get("archive_sha256") is not None
            and cur.get("archive_size") == st.st_size
            and cur.get("archive_mtime_ns") == st.st_mtime_ns
        ):
            return True
        task_key = (tid, st.st_size, st.st_mtime_ns)
        with self._archive_lock:
            if task_key in self._archive_inflight:
                return False
            try:
                self._archive_queue.put_nowait((tid, archive, st.st_size, st.st_mtime_ns, rev))
            except Full:
                return False
            self._archive_inflight.add(task_key)
        return False

    def _upload_archive_task(self, tid: str, archive: Path, expected_size: int, expected_mtime: int, rev: list):
        task_key = (tid, expected_size, expected_mtime)
        queued_result = False
        try:
            if self.stop.is_set():
                return
            try:
                st = archive.stat()
            except FileNotFoundError:
                return
            if st.st_size != expected_size or st.st_mtime_ns != expected_mtime:
                return
            digest = sha256_file(archive)
            try:
                st2 = archive.stat()
            except FileNotFoundError:
                return
            if st2.st_size != expected_size or st2.st_mtime_ns != expected_mtime or self.stop.is_set():
                return
            with archive.open("rb") as raw_stream:
                reader = _InterruptibleFileReader(raw_stream, expected_size, self.stop)
                self._post_signed(
                    f"/api/edge/sync/archive/{tid}",
                    reader,
                    "application/zip",
                    extra={
                        "X-Archive-Sha256": digest,
                        "Content-Length": str(expected_size),
                    },
                    body_hash=digest,
                )
            try:
                st_after = archive.stat()
            except FileNotFoundError:
                return
            if st_after.st_size != expected_size or st_after.st_mtime_ns != expected_mtime:
                return
            # 结果入队后保留 inflight 标记，直到数据线程落盘游标后再释放，避免窗口期内重复调度同一归档
            self._archive_results.put((tid, digest, expected_size, expected_mtime, rev))
            queued_result = True
        except Exception as error:
            if not self.stop.is_set():
                LOG.warning("后台归档上传失败（trip_id=%s），下轮重试：%s", tid, error)
        finally:
            if not queued_result:
                with self._archive_lock:
                    self._archive_inflight.discard(task_key)

    def _archive_loop(self):
        while True:
            item = self._archive_queue.get()
            if item is None:
                break
            if self.stop.is_set():
                tid, _, size, mtime, _ = item
                with self._archive_lock:
                    self._archive_inflight.discard((tid, size, mtime))
                continue
            self._upload_archive_task(*item)

    def _drain_archive_results(self) -> int:
        completed = 0
        while True:
            try:
                tid, digest, size, mtime, rev = self._archive_results.get_nowait()
            except Empty:
                break
            try:
                path = trip_path(self.data_dir, tid)
                archive = path.parent / "evidence.zip"
                try:
                    st = archive.stat()
                except FileNotFoundError:
                    continue
                if st.st_size != size or st.st_mtime_ns != mtime:
                    continue
                cur = self._trip_cursor(tid)
                cur["archive_sha256"] = digest
                cur["archive_size"] = size
                cur["archive_mtime_ns"] = mtime
                if _trip_revision(path) == rev:
                    cur["caught_up_rev"] = rev
                self._save_cursor()
                completed += 1
            finally:
                with self._archive_lock:
                    self._archive_inflight.discard((tid, size, mtime))
        return completed

    def _sync_all_trips(
        self, *, stop_event: Event | None = None, trips: list[dict] | None = None,
        async_archive: bool = False, max_sample_batches: int = 1,
    ) -> dict:
        synced = {"trips": 0, "samples": 0, "archives": 0}
        synced["archives"] += self._drain_archive_results()
        all_trips = self._formal_trips() if trips is None else trips
        active_trips = [t for t in all_trips if t.get("status") == "RUNNING"]
        history_trips = [t for t in all_trips if t.get("status") != "RUNNING"]
        if len(history_trips) > 1:
            offset = self._history_cursor % len(history_trips)
            history_trips = history_trips[offset:] + history_trips[:offset]
            self._history_cursor = (offset + 1) % len(history_trips)

        def push_active_meta():
            for trip in active_trips:
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    res = self._sync_trip_record(trip, stop_event=stop_event, meta_only=True)
                except Exception as error:
                    LOG.warning("同步活跃行程元数据 %s 失败，稍后重试：%s", trip.get("id"), error)
                    continue
                if res["meta"]:
                    synced["trips"] += 1

        # 1. 每轮最优先推送全部活跃行程元数据与事件
        push_active_meta()
        on_batch_done = push_active_meta if active_trips else None
        # 2. 推送活跃行程采样（每批后及时复查最新活跃元数据与事件）
        for trip in active_trips:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                res = self._sync_trip_record(
                    trip, stop_event=stop_event, async_archive=async_archive,
                    max_sample_batches=max_sample_batches, on_batch_done=on_batch_done,
                )
            except Exception as error:
                LOG.warning("同步行程 %s 失败，稍后重试：%s", trip.get("id"), error)
                continue
            if res["meta"]:
                synced["trips"] += 1
            synced["samples"] += res["samples"]
        # 3. 历史行程按轮转顺序补传，且每完成/失败一批历史请求都立即复查活跃行程元数据
        for trip in history_trips:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                res = self._sync_trip_record(
                    trip, stop_event=stop_event, async_archive=async_archive,
                    max_sample_batches=max_sample_batches, on_batch_done=on_batch_done,
                )
            except Exception as error:
                LOG.warning("同步行程 %s 失败，稍后重试：%s", trip.get("id"), error)
                continue
            if res["meta"]:
                synced["trips"] += 1
            synced["samples"] += res["samples"]
            if res["archive"]:
                synced["archives"] += 1
        synced["archives"] += self._drain_archive_results()
        return synced

    def sync_once(self) -> dict:
        """执行一轮边云同步：心跳 + 审批指令 + 摘要/事件 + 分批采样 + 归档。"""
        status = self._local_status()
        self._set_status_snapshot(status)
        backlog = self._compute_backlog()
        self._heartbeat_once(status=status, backlog=backlog, async_commands=False)
        return self._sync_all_trips(stop_event=None)

    def _status_loop(self, first_ready: Event):
        while not self.stop.is_set():
            try:
                self._set_status_snapshot(self._local_status())
            except Exception as error:
                LOG.warning("刷新本地状态失败：%s", error)
            finally:
                first_ready.set()
            self.stop.wait(self.interval_s)

    def _data_loop(self):
        while not self.stop.is_set():
            try:
                self._drain_archive_results()
                trips = self._formal_trips()
                self._compute_backlog(trips=trips)
                if not self.stop.is_set():
                    self._sync_all_trips(
                        stop_event=self.stop, trips=trips, async_archive=True, max_sample_batches=4,
                    )
                if not self.stop.is_set():
                    self._compute_backlog(trips=trips)
            except Exception as error:
                LOG.warning("边云数据续传失败（本地采集不受影响）：%s", error)
            self.stop.wait(self.interval_s)

    def _command_loop(self):
        while True:
            item = self._command_queue.get()
            if item is None:
                break
            cmd, received_at = item
            if self.stop.is_set():
                continue
            try:
                self._execute_remote_command(cmd, received_at, async_reply=True)
            except Exception as error:
                LOG.warning("执行远程审批指令失败：%s", error)

    def _reply_loop(self):
        drain_deadline = None
        undelivered = 0
        while True:
            item = self._reply_queue.get()
            if item is None:
                break
            cmd_id, result, deadline = item
            draining = self.stop.is_set()
            if draining:
                if drain_deadline is None:
                    drain_deadline = monotonic() + min(self.timeout_s, 1.5)
                if monotonic() >= drain_deadline:
                    undelivered += 1
                    continue
                deadline = min(deadline, drain_deadline)
            try:
                ok = self._send_command_reply(cmd_id, result, deadline, draining=draining, stop_event=self.stop)
                if not ok and self.stop.is_set():
                    undelivered += 1
            except Exception as error:
                if self.stop.is_set():
                    undelivered += 1
                LOG.warning("发送审批回执失败：%s", error)
        if undelivered > 0:
            LOG.warning("停机排空结束，仍有 %d 条审批回执未送达云端", undelivered)

    def run(self):
        """主协调循环：拆分状态刷新、数据续传、后台归档、指令执行与回执重传线程，退出时回收全部子线程。"""
        first_status = Event()
        status_thread = Thread(target=self._status_loop, args=(first_status,), name="edge-sync-status", daemon=True)
        data_thread = Thread(target=self._data_loop, name="edge-sync-data", daemon=True)
        archive_thread = Thread(target=self._archive_loop, name="edge-sync-archive", daemon=True)
        command_thread = Thread(target=self._command_loop, name="edge-sync-cmd", daemon=True)
        reply_thread = Thread(target=self._reply_loop, name="edge-sync-reply", daemon=True)
        status_thread.start()
        data_thread.start()
        archive_thread.start()
        command_thread.start()
        reply_thread.start()
        try:
            wait_budget = min(0.3, self.timeout_s)
            deadline = monotonic() + wait_budget
            while not self.stop.is_set() and not first_status.is_set():
                rem = deadline - monotonic()
                if rem <= 0:
                    break
                first_status.wait(timeout=min(0.05, rem))
            while not self.stop.is_set():
                try:
                    self._heartbeat_once(
                        status=self._get_status_snapshot(),
                        backlog=self._get_backlog_snapshot(),
                        async_commands=True,
                    )
                except Exception as error:
                    LOG.warning("边云心跳暂不可达（本地采集不受影响）：%s", error)
                self.stop.wait(self.interval_s)
        finally:
            self.stop.set()
            self._command_queue.put(None)
            status_thread.join()
            data_thread.join()
            # 数据线程停止后再投递归档队列结束哨兵，避免队列满阻塞
            while True:
                try:
                    self._archive_queue.put_nowait(None)
                    break
                except Full:
                    try:
                        self._archive_queue.get_nowait()
                    except Empty:
                        break
            archive_thread.join()
            command_thread.join()
            self._reply_queue.put(None)
            reply_thread.join()

    def start_background(self) -> Thread:
        thread = Thread(target=self.run, name="edge-sync", daemon=True)
        thread.start()
        return thread


def main():
    parser = argparse.ArgumentParser(description="运输黑匣子边端断点续传进程")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--cloud-url", required=True, help="云端服务地址，例如 https://blackbox.example.com")
    parser.add_argument("--device-id", default="pi4b-01", help="边端设备标识")
    parser.add_argument("--edge-secret-file", type=Path, help="边云共享密钥文件路径")
    parser.add_argument("--batch-size", type=int, default=250)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--once", action="store_true", help="仅执行一轮同步后退出")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.edge_secret_file is not None:
        secret = load_edge_secret(args.edge_secret_file)
    elif os.environ.get("BLACKBOX_EDGE_SECRET"):
        secret = load_edge_secret(os.environ["BLACKBOX_EDGE_SECRET"])
    else:
        parser.error("须通过 --edge-secret-file 或环境变量 BLACKBOX_EDGE_SECRET 提供边云共享密钥")

    client = EdgeSyncClient(
        args.data_dir.resolve(), args.cloud_url, args.device_id, secret,
        batch_size=args.batch_size, interval_s=args.interval,
    )
    if args.once:
        print(json.dumps(client.sync_once(), ensure_ascii=False))
        return
    old_sigterm = None
    if hasattr(signal, "SIGTERM"):
        try:
            old_sigterm = signal.signal(signal.SIGTERM, lambda *_: client.stop.set())
        except (ValueError, OSError):
            old_sigterm = None
    try:
        client.run()
    except KeyboardInterrupt:
        client.stop.set()
    finally:
        if old_sigterm is not None and hasattr(signal, "SIGTERM"):
            try:
                signal.signal(signal.SIGTERM, old_sigterm)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    main()
