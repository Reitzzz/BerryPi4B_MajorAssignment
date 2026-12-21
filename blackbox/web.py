"""本地 Web 服务。正式写入经采集进程的控制通道。"""
import argparse
from collections import OrderedDict
from contextlib import closing
from dataclasses import asdict
from functools import lru_cache
import hashlib
import hmac
import json
import logging
from math import ceil
from pathlib import Path
import shutil
import sqlite3
from threading import Lock
from time import monotonic
from uuid import uuid4

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .accounts import Accounts, SESSION_SECONDS
from .cloud import ALLOWED_REMOTE_ACTIONS, DISK_WARN_BYTES, MAX_ARCHIVE_BYTES, MAX_EDGE_JSON_BYTES, sha256_bytes
from .control import (FIELDS, REQUEST_LIMIT, Rejected, checked_thresholds, decode_request,
                      encode_request, request as send, sanitize_unavailable_result, socket_path)
from .engine import Settings, evaluate
from .evidence import write_replay
from .inputs import DEMO_SCENARIO
from .monitoring import from_database
from .replay import inspect_event, rejudge, sampling, window
from .storage import (TRIP_ID, can_read_trip, list_trips, load_trip_metadata, open_readonly,
                      parse_shipment_json, read_trip, settings_from_trip, trip_path)
from .verify import read_public_key_pem


COOKIE = "blackbox_web"
LOG = logging.getLogger("blackbox.web")
STATIC = Path(__file__).with_name("static")
PRIVATE = {"Cache-Control": "private, no-store"}
EDGE_JSON_LIMIT = MAX_EDGE_JSON_BYTES
LOGIN_MAX_CONCURRENT = 2
LOGIN_FAILURE_LIMIT = 10
LOGIN_WINDOW_SECONDS = 60.0
LOGIN_MAX_SOURCES = 1024


class LoginGuard:
    """保护 scrypt 登录入口：限制并发验证数与单来源失败速率，内存严格有界。"""

    def __init__(
        self,
        *,
        max_concurrent: int = LOGIN_MAX_CONCURRENT,
        max_failures: int = LOGIN_FAILURE_LIMIT,
        window_s: float = LOGIN_WINDOW_SECONDS,
        max_sources: int = LOGIN_MAX_SOURCES,
    ):
        self.max_concurrent = max_concurrent
        self.max_failures = max_failures
        self.window_s = window_s
        self.max_sources = max_sources
        self._lock = Lock()
        self._inflight = 0
        self._failures: OrderedDict[str, list[float]] = OrderedDict()

    def _prune_source_locked(self, source: str, now: float) -> list[float]:
        cutoff = now - self.window_s
        times = self._failures.get(source)
        if not times:
            self._failures.pop(source, None)
            return []
        kept = [t for t in times if t > cutoff]
        if kept:
            self._failures[source] = kept
        else:
            self._failures.pop(source, None)
        return kept

    def try_enter(self, source: str, *, now: float | None = None) -> int | None:
        """允许进入返回 None；被限流或并发满时返回建议重试秒数（Retry-After >= 1）。"""
        current = monotonic() if now is None else now
        with self._lock:
            kept = self._prune_source_locked(source, current)
            if len(kept) >= self.max_failures:
                retry_after = max(1, ceil(kept[0] + self.window_s - current))
                return retry_after
            if self._inflight >= self.max_concurrent:
                return 1
            self._inflight += 1
            return None

    def leave(self, source: str, *, success: bool, now: float | None = None):
        current = monotonic() if now is None else now
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1
            if success:
                self._failures.pop(source, None)
                return
            kept = self._prune_source_locked(source, current)
            kept.append(current)
            self._failures[source] = kept
            self._failures.move_to_end(source)
            if len(self._failures) > self.max_sources:
                cutoff = current - self.window_s
                for key in list(self._failures):
                    if not any(t > cutoff for t in self._failures[key]):
                        self._failures.pop(key, None)
                while len(self._failures) > self.max_sources:
                    self._failures.popitem(last=False)


def response(data, status=200, *, extra_headers=None):
    headers = dict(PRIVATE)
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(data, status_code=status, headers=headers)


async def read_body_limited(request, limit):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            raise HTTPException(413, "请求过大")
    return bytes(raw)


def actor_of(request):
    return request.app.state.accounts.identify(request.cookies.get(COOKIE))


def require_actor(request):
    actor = actor_of(request)
    if not actor:
        raise HTTPException(401, "请先登录")
    if actor == "visitor":
        raise HTTPException(403, "访客仅可查看预置演示")
    return actor


async def payload(request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "需要 JSON")
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "仅接受同源请求")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > REQUEST_LIMIT:
            raise HTTPException(413, "请求过大")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "无效 JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "需要 JSON 对象")
    return data


async def session(request):
    secure_cookie = request.url.scheme == "https"
    if request.method == "DELETE":
        await payload(request)
        result = response({"actor": None})
        result.delete_cookie(COOKIE, path="/", httponly=True, secure=secure_cookie, samesite="strict")
        return result
    if request.method == "POST":
        data = await payload(request)
        actor, password = data.get("actor"), data.get("password")
        if not isinstance(actor, str) or not isinstance(password, str):
            raise HTTPException(400, "账号和密码须为文本")
        source = request.client.host if request.client and request.client.host else "unknown"
        guard = request.app.state.login_guard
        retry_after = guard.try_enter(source)
        if retry_after is not None:
            return response(
                {"ok": False, "message": "登录请求过于频繁，请稍后重试"},
                429,
                extra_headers={"Retry-After": str(retry_after)},
            )
        token = None
        try:
            token = await run_in_threadpool(request.app.state.accounts.login, actor, password)
        finally:
            guard.leave(source, success=bool(token))
        if not token:
            raise HTTPException(401, "账号或密码错误")
        result = response({"actor": actor})
        result.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, path="/", httponly=True,
                          secure=secure_cookie, samesite="strict")
        return result
    return response({"actor": actor_of(request)})


async def command(request):
    actor = require_actor(request)
    action = request.path_params["action"]
    if action not in FIELDS:
        raise HTTPException(404, "未知操作")
    data = await payload(request)
    if "token" in data or "action" in data:
        raise HTTPException(400, "无效命令字段")
    state = request.app.state
    token = request.cookies[COOKIE]
    message = dict(data, token=token, action=action)
    if len(encode_request(token, action, **data)) > REQUEST_LIMIT:
        raise HTTPException(413, "命令过长")
    if state.cloud is not None:
        if action not in ("status", *ALLOWED_REMOTE_ACTIONS):
            raise HTTPException(403, "现场发运与设备控制仅限局域网边端操作")
        try:
            decode_request(message, state.accounts)
        except Rejected as error:
            raise HTTPException(400, str(error)) from error
        if action == "status":
            result = await run_in_threadpool(state.cloud.status_for_actor, actor)
            return response(result)
        try:
            result = await run_in_threadpool(state.cloud.relay_approval, actor, action, data)
        except Rejected as error:
            raise HTTPException(400, str(error)) from error
        except (sqlite3.Error, OSError):
            return response(
                {"ok": False, "unavailable": True, "outcome_unknown": False, "message": "审批服务暂时不可用，请稍后重试"},
                503,
            )
        if result.get("forbidden"):
            return response(result, 403)
        if (
            result.get("unavailable")
            or result.get("device_offline")
            or result.get("outcome_unknown")
            or result.get("command_status") == "EXPIRED"
        ):
            safe = sanitize_unavailable_result(result, action=action, stage="cloud_command")
            if safe.get("message") != result.get("message"):
                LOG.warning(
                    "Web 云端控制回执已脱敏（stage=cloud_command, action=%s, block=%s, unknown=%s）",
                    action, result.get("approval_block_reason"), bool(result.get("outcome_unknown")),
                )
            return response(safe, 503)
        return response(result, 200 if result.get("ok") else 409)
    try:
        parsed = decode_request(message, state.accounts)
        if state.collector is None:
            result = await run_in_threadpool(send, socket_path(state.data_dir), token, action, **data)
        else:
            result = await run_in_threadpool(state.collector.submit, parsed)
    except Rejected as error:
        raise HTTPException(400, str(error)) from error
    except (OSError, ValueError):
        return response({"ok": False, "unavailable": True, "outcome_unknown": True, "message": "采集器未确认，请核对记录"}, 503)
    if result.get("unavailable") or result.get("outcome_unknown"):
        safe = sanitize_unavailable_result(result, action=action, stage="local_command")
        if safe.get("message") != result.get("message"):
            LOG.warning(
                "Web 本地控制回执已脱敏（stage=local_command, action=%s, unknown=%s）",
                action, bool(result.get("outcome_unknown")),
            )
        return response(safe, 503)
    if action == "status" and result.get("ok"):
        try:
            free_bytes = shutil.disk_usage(state.data_dir).free
            result = dict(result, disk_free_bytes=free_bytes, disk_low=free_bytes < DISK_WARN_BYTES)
        except OSError:
            pass
    return response(result, 200 if result["ok"] else 409)


def device_public_key(request):
    actor = require_actor(request)
    if actor not in ("shipper", "receiver_a"):
        raise HTTPException(403, "仅发运人与指定收货人可读取设备公钥")
    state = request.app.state
    try:
        pem, key_id = read_public_key_pem(state.data_dir)
    except FileNotFoundError:
        msg = "云端未预置设备公钥文件" if state.cloud is not None else "设备签名公钥尚未初始化，请先启动采集进程"
        raise HTTPException(404, msg) from None
    except (OSError, ValueError):
        raise HTTPException(503, "设备公钥文件不可读或格式无效") from None
    return response({"ok": True, "key_id": key_id, "public_key_pem": pem})


def collection(request):
    actor = require_actor(request)
    root = request.app.state.data_dir
    if request.query_params.get("lab") == "1":
        if request.app.state.cloud is not None:
            raise HTTPException(403, "云端不提供隔离实验目录")
        if actor != "shipper":
            raise HTTPException(403, "实验仅限发运人")
        root = root / "experiments"
    return actor, root


def number(request, key, default):
    raw = request.query_params.get(key, str(default))
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 15:
        raise HTTPException(400, "查询参数无效")
    return int(raw)


def brief(trip):
    result = {key: trip.get(key) for key in ("id", "name", "source", "scenario", "started_utc",
              "replayed_utc", "last_commit_utc", "last_t_ms", "status", "sign_requested",
              "request_ms", "risk_ms", "grant_until_ms", "baseline_c")}
    if trip.get("status") == "UNREADABLE":
        result["shipment"] = {}
        if trip.get("error"):
            result["error"] = trip["error"]
    else:
        result["shipment"] = parse_shipment_json(trip.get("shipment_json"))
    if trip.get("status") != "RUNNING":
        result.update(sign_requested=0, request_ms=None, grant_until_ms=-1)
    return result


def history(request):
    actor, root = collection(request)
    start = number(request, "offset", 0)
    state = request.app.state
    with state.history_lock:
        trips = [row for row in list_trips(root, state.history_cache.setdefault(root, {}))
                 if can_read_trip(actor, row)]
    return response({"total": len(trips), "trips": [brief(trip) for trip in trips[start:start + 50]]})


def locate(request):
    actor, root = collection(request)
    trip_id = request.path_params["trip_id"]
    if not TRIP_ID.fullmatch(trip_id):
        raise HTTPException(404, "未找到行程")
    path = trip_path(root, trip_id)
    if not path.is_file():
        raise HTTPException(404, "未找到行程")
    trip = load_trip_metadata(path)
    if not can_read_trip(actor, trip):
        raise HTTPException(404, "未找到行程")
    return path, trip


def query(request, db, action, params=None):
    if action == "event":
        event_id = number(request, "id", 0)
        try:
            return inspect_event(
                db,
                event_id,
                allow_missing_frames=request.app.state.cloud is not None,
            )
        except LookupError as error:
            raise HTTPException(400, str(error)) from error
        except ValueError as error:
            if str(error) in ("未找到事件", "事件没有对应的原始采样帧"):
                raise HTTPException(400, str(error)) from error
            raise
    if action == "summary":
        monitor = from_database(db, settings_from_trip(read_trip(db)))
        return monitor.summary() | {"gaps": monitor.gaps}
    if action == "compare":
        try:
            checked_thresholds(params)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        try:
            return rejudge(db, params)
        except ValueError as error:
            if str(error) == "行程没有可重判的采样":
                raise HTTPException(400, str(error)) from error
            raise
    if action == "events":
        offset = number(request, "offset", 0)
        return {"events": [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100 OFFSET ?",
                                                      (offset,))]}
    start = number(request, "start", 0)
    end = number(request, "end", start + 30000)
    if start < 0 or end < start or end - start > 60_000:
        raise HTTPException(400, "查询窗口必须为 0 至 60 秒")
    if action == "sampling":
        offset = number(request, "offset", 500)
        if not 0 <= offset < 1000:
            raise HTTPException(400, "偏移须在 0 至 999 ms")
        return sampling(db, start, end, offset)
    if action == "window":
        return window(db, start, end)
    raise HTTPException(404, "未知查询")


def read_record(request, action, params=None):
    path, trip = locate(request)
    if action == "evidence":
        archive = path.parent / "evidence.zip"
        if trip.get("status") not in ("COMPLETED", None) or not archive.is_file():
            raise HTTPException(404, "归档尚未就绪")
        return FileResponse(archive, filename=trip["id"] + ".zip", media_type="application/zip", headers=PRIVATE)
    with closing(open_readonly(path)) as db:
        db.execute("BEGIN")
        # Note: 档案预览有意按需读库不预缓存，长行程统计耗时待树莓派实机验证 — 见 docs/decisions/implemented/architecture/2026-12-15-browser.md
        if action == "preview":
            stats = from_database(db, settings_from_trip(read_trip(db)))
            gap = max(1, (stats.last or 0) // 128)
            points = list(map(tuple, db.execute(
                "SELECT MIN(t_ms), MAX(total_g) FROM samples GROUP BY t_ms / ? ORDER BY MIN(t_ms)", (gap,))))
            risk = db.execute("SELECT MAX(CASE level WHEN 'HIGH' THEN 2 WHEN 'WARN' THEN 1 ELSE 0 END) FROM events").fetchone()[0]
            result = {"points": points, "gap": gap * 2, "gaps": any(stats.gaps.values()),
                      "risk": ["未见风险", "警告", "高风险"][risk or 0],
                      "ready": trip.get("status") in ("COMPLETED", None) and (path.parent / "evidence.zip").is_file()}
        elif action == "detail":
            snapshot = dict(read_trip(db))
            if trip.get("status") == "INTERRUPTED":
                snapshot["status"] = "INTERRUPTED"
            last = db.execute("SELECT * FROM samples ORDER BY t_ms DESC LIMIT 1").fetchone()
            risks = db.execute("""
                SELECT kind, id, level, count, peak_g FROM (
                    SELECT kind, id, level, peak_g,
                           COUNT(*) OVER (PARTITION BY kind, level) AS count,
                           ROW_NUMBER() OVER (PARTITION BY kind, level ORDER BY peak_g DESC, id) AS rank
                    FROM events WHERE level IN ('WARN','HIGH')
                ) WHERE rank = 1 ORDER BY id
            """)
            result = brief(snapshot) | {"settings": asdict(settings_from_trip(snapshot)),
                                        "latest": dict(last) if last else None,
                                        "risks": [dict(r) for r in risks]}
            if request.app.state.cloud is not None:
                result["sync"] = request.app.state.cloud.trip_sync_info(trip["id"])
        else:
            result = query(request, db, action, params)
    return response(result)


def read(request):
    action = request.path_params["view"]
    if action == "compare":
        raise HTTPException(405, "使用 POST")
    return read_record(request, action)


async def compare(request):
    if require_actor(request) != "shipper":
        raise HTTPException(403, "仅发运人可执行重判")
    return await run_in_threadpool(read_record, request, "compare", await payload(request))


@lru_cache(maxsize=1)
def demo_data():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        monitor, samples = evaluate(DEMO_SCENARIO.frames(), Settings())
        write_replay(db, "demo", "synthetic", monitor, samples)
        stats = from_database(db, monitor.cfg)
        return {"meta": {"id": "DEMO-24", "source": "synthetic", "scenario": "demo"},
                "summary": stats.summary() | {"gaps": stats.gaps},
                "cfg": asdict(monitor.cfg), **window(db, 0, 24000),
                "sampling": sampling(db, 0, 24000), "comparison": rejudge(db, {"shock_g": 2.3})}


async def edge_json(request, handler):
    cloud = request.app.state.cloud
    try:
        device_id, nonce, signed_hash = await run_in_threadpool(
            cloud.precheck_device, request.headers, request.method, request.url.path
        )
    except PermissionError as error:
        raise HTTPException(401, str(error)) from error
    raw = await read_body_limited(request, EDGE_JSON_LIMIT)
    if not hmac.compare_digest(signed_hash, sha256_bytes(raw)):
        raise HTTPException(401, "请求体摘要不匹配")
    try:
        await run_in_threadpool(cloud.consume_nonce, nonce)
    except PermissionError as error:
        raise HTTPException(401, str(error)) from error
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "无效 JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "需要 JSON 对象")
    try:
        return response(await run_in_threadpool(handler, device_id, data))
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


async def edge_archive(request):
    cloud = request.app.state.cloud
    try:
        device_id, nonce, signed_hash = await run_in_threadpool(
            cloud.precheck_device, request.headers, request.method, request.url.path
        )
    except PermissionError as error:
        raise HTTPException(401, str(error)) from error
    trip_id = request.path_params["trip_id"]
    expected = request.headers.get("x-archive-sha256", "")
    try:
        await run_in_threadpool(cloud.precheck_archive, device_id, trip_id, expected, signed_hash)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error

    # 预检通过后再登记在途上传并流式写入临时文件，防同行程并发写双份临时文件与断连泄露
    inflight_lock = request.app.state.archive_inflight_lock
    inflight = request.app.state.archive_inflight
    with inflight_lock:
        if trip_id in inflight:
            raise HTTPException(409, "该行程归档正在上传中，请稍后重试")
        inflight.add(trip_id)

    staging_dir = cloud.data_dir / "trips" / trip_id
    tmp = staging_dir / f".upload-{uuid4().hex}.zip"
    digest = hashlib.sha256()
    total = 0
    stream = None
    try:
        stream = await run_in_threadpool(tmp.open, "wb")
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise HTTPException(413, "请求过大")
                if chunk:
                    digest.update(chunk)
                    await run_in_threadpool(stream.write, chunk)
        finally:
            try:
                stream.close()
            except OSError:
                pass
            stream = None
        actual = digest.hexdigest()
        if not hmac.compare_digest(signed_hash, actual):
            raise HTTPException(401, "请求体摘要不匹配")
        try:
            # 长传输结束时复核时间戳仍有效再原子消费 nonce
            await run_in_threadpool(
                cloud.precheck_device, request.headers, request.method, request.url.path
            )
            await run_in_threadpool(cloud.consume_nonce, nonce)
        except PermissionError as error:
            raise HTTPException(401, str(error)) from error
        try:
            result = await run_in_threadpool(cloud.sync_archive_file, device_id, trip_id, tmp, actual, expected)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except LookupError as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        return response(result)
    finally:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        with inflight_lock:
            inflight.discard(trip_id)


async def edge_heartbeat(request):
    return await edge_json(request, request.app.state.cloud.heartbeat)


async def edge_sync_trip(request):
    return await edge_json(request, request.app.state.cloud.sync_trip)


async def edge_sync_samples(request):
    return await edge_json(request, request.app.state.cloud.sync_samples)


async def edge_command_reply(request):
    cmd_id = request.path_params["cmd_id"]
    return await edge_json(request, lambda dev, data: request.app.state.cloud.complete_command(dev, cmd_id, data))


def mode_info(request):
    cloud = getattr(request.app.state, "cloud", None)
    if cloud is None:
        return response({"public": request.app.state.data_dir is None})
    actor = actor_of(request)
    if not actor or actor == "visitor":
        return response({"public": False, "cloud": True})
    summary = cloud.mode_summary()
    return response({
        "public": False,
        "cloud": True,
        "device_online": summary["device_online"],
        "last_sync_utc": summary["last_sync_utc"],
        "disk_low": summary["disk_low"],
    })


async def dingtalk_endpoint(request, handler):
    raw = await read_body_limited(request, 65536)
    status, body = await run_in_threadpool(handler, request.headers, raw)
    return response(body, status)


async def dingtalk_callback(request):
    return await dingtalk_endpoint(request, request.app.state.dingtalk.handle_card_callback)


async def dingtalk_query(request):
    return await dingtalk_endpoint(request, request.app.state.dingtalk.handle_query_command)


def create_app(data_dir, *, collector=None, cloud=None, dingtalk=None):
    async def error(request, exc):
        return response({"ok": False, "message": exc.detail}, exc.status_code)

    async def storage_error(request, exc):
        return response({"ok": False, "message": "行程记录暂时不可读"}, 503)

    routes = [
        Route("/", lambda request: FileResponse(STATIC / "index.html", headers=PRIVATE)),
        Route("/verify", lambda request: FileResponse(STATIC / "verify.html", headers=PRIVATE)),
        Mount("/static", app=StaticFiles(directory=STATIC)),
        Route("/api/mode", mode_info),
        Route("/api/demo", lambda request: response(demo_data())),
    ]
    if data_dir is None:
        app = Starlette(routes=routes)
        app.state.data_dir = None
        app.state.cloud = None
        app.state.dingtalk = None
        return app
    routes.extend([
        Route("/api/session", session, methods=["GET", "POST", "DELETE"]),
        Route("/api/device/public-key", device_public_key, methods=["GET"]),
        Route("/api/control/{action}", command, methods=["POST"]),
        Route("/api/trips", history),
        Route("/api/trips/{trip_id}/compare", compare, methods=["POST"]),
        Route("/api/trips/{trip_id}/{view}", read),
    ])
    if cloud is not None:
        routes.extend([
            Route("/api/edge/heartbeat", edge_heartbeat, methods=["POST"]),
            Route("/api/edge/sync/trip", edge_sync_trip, methods=["POST"]),
            Route("/api/edge/sync/samples", edge_sync_samples, methods=["POST"]),
            Route("/api/edge/sync/archive/{trip_id}", edge_archive, methods=["POST"]),
            Route("/api/edge/commands/{cmd_id}/reply", edge_command_reply, methods=["POST"]),
        ])
    if dingtalk is not None:
        routes.extend([
            Route("/api/dingtalk/callback", dingtalk_callback, methods=["POST"]),
            Route("/api/dingtalk/query", dingtalk_query, methods=["POST"]),
        ])
    app = Starlette(routes=routes, exception_handlers={
        HTTPException: error, sqlite3.Error: storage_error, OSError: storage_error, ValueError: storage_error})
    app.state.accounts = Accounts.load(data_dir)
    app.state.data_dir = data_dir
    app.state.collector = collector
    app.state.cloud = cloud
    app.state.dingtalk = dingtalk
    app.state.history_lock = Lock()
    app.state.history_cache = {}
    app.state.archive_inflight_lock = Lock()
    app.state.archive_inflight = set()
    app.state.login_guard = LoginGuard()
    return app


def main():
    import uvicorn
    parser = argparse.ArgumentParser(description="运输黑匣子局域网服务")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8502)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--demo-only", action="store_true", help="只读样例，不访问账号或行程目录")
    modes.add_argument("--simulate", action="store_true", help="显式在本进程启动仿真采集器")
    args = parser.parse_args()
    root = args.data_dir.resolve()
    if not args.simulate:
        uvicorn.run(
            create_app(None if args.demo_only else root),
            host=args.host, port=args.port, proxy_headers=False,
        )
        return
    from threading import Thread
    from .collector import Collector
    from .storage import own_data_dir, recover_interrupted
    with own_data_dir(root):
        collector = Collector(root)
        app = create_app(root, collector=collector)
        recover_interrupted(root)
        recover_interrupted(root / "experiments")
        worker = Thread(target=collector.run)
        worker.start()
        try:
            uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False)
        finally:
            collector.stop.set()
            worker.join()


if __name__ == "__main__":
    main()
