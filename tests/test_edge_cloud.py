"""Batch 6 边云同步、断网本地自治与远端停审端到端联调测试。"""
from contextlib import closing
from http.cookiejar import CookieJar
import json
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

import uvicorn

from blackbox.accounts import create_accounts
from blackbox.cloud import CloudStore, PendingCommand, sha256_bytes, sha256_file, sign_edge_request
from blackbox.collector import Collector
from blackbox.control import Command
from blackbox.edge_sync import EdgeSyncClient
from blackbox.engine import Settings
from blackbox.storage import open_readonly, trip_path
from blackbox.web import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _client():
    return build_opener(HTTPCookieProcessor(CookieJar()))


class EdgeCloudTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="bb-cloud-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.edge_dir = root / "edge"
        self.cloud_dir = root / "cloud"
        self.passwords = {
            "shipper": "shipper-pass-06",
            "receiver_a": "receiver-pass-06",
            "visitor": "visitor-pass-06",
        }
        create_accounts(self.edge_dir, self.passwords)
        create_accounts(self.cloud_dir, self.passwords)
        self.secret = b"test-edge-cloud-shared-secret-32bytes-ok"
        self.collector = Collector(self.edge_dir)
        self.collector_thread = Thread(target=self.collector.run, daemon=True)
        self.collector_thread.start()
        self.addCleanup(self._stop_collector)

        self.store = CloudStore(
            self.cloud_dir, self.secret, online_timeout_s=0.6, command_ttl_s=3.0,
            allowed_devices={"pi4b-01"},
        )
        self.app = create_app(self.cloud_dir, cloud=self.store)
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error")
        self.server = uvicorn.Server(config)
        self.server_thread = Thread(target=self.server.run, daemon=True)
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        for _ in range(100):
            try:
                status, data = self.req(_client(), "GET", "/api/mode")
                if status == 200 and data.get("cloud") is True:
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("云端服务未启动")

        # 确认边端预检箱盖闭合，允许开始运输
        for _ in range(40):
            st = self.collector.submit(Command("status", "shipper", None))
            if st.get("lid_closed"):
                break
            time.sleep(0.025)

    def _stop_collector(self):
        self.collector.stop.set()
        self.collector_thread.join(timeout=5)

    def _stop_server(self):
        self.server.should_exit = True
        self.server_thread.join(timeout=5)

    def req(self, opener, method, path, data=None, headers=None):
        body = None if data is None else json.dumps(data).encode("utf-8")
        hdrs = dict(headers or {})
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
        request = Request(self.base_url + path, data=body, method=method, headers=hdrs)
        try:
            with opener.open(request, timeout=10) as resp:
                raw = resp.read()
                ct = resp.headers.get("Content-Type", "")
                return resp.status, json.loads(raw) if "application/json" in ct else raw
        except HTTPError as error:
            raw = error.read()
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, raw

    def login(self, actor):
        opener = _client()
        status, data = self.req(opener, "POST", "/api/session",
                                {"actor": actor, "password": self.passwords[actor]})
        self.assertEqual(status, 200, data)
        return opener

    def _start_edge_trip(self, trip_id, scenario="manual"):
        res = self.collector.submit(Command(
            "start", "shipper", trip_id, Settings(receiver_id="receiver_a"), scenario,
            shipment={"task": "CLOUD-01", "instrument": "精密光谱仪", "notes": "batch6"},
        ))
        self.assertTrue(res["ok"], res)
        time.sleep(0.18)

    def test_online_remote_approval_and_full_resumable_sync(self):
        trip_id = "TR-" + "a1" * 16
        self._start_edge_trip(trip_id, "manual")
        sync = EdgeSyncClient(self.edge_dir, self.base_url, "pi4b-01", self.secret,
                              collector=self.collector, batch_size=50, interval_s=0.1)
        sync.sync_once()

        # 现场按下签收按钮并同步至云端
        self.assertTrue(self.collector.submit(Command("press_button", "shipper", trip_id))["ok"])
        time.sleep(0.25)
        sync.sync_once()

        receiver = self.login("receiver_a")
        status, st = self.req(receiver, "POST", "/api/control/status", {})
        self.assertEqual(status, 200)
        self.assertTrue(st["device_online"])
        req_ms = st["monitoring"]["request_ms"]
        self.assertIsNotNone(req_ms)

        # 启动短时后台心跳，使云端审批同步转交边端采集器执行
        bg = sync.start_background()
        try:
            code, reply = self.req(receiver, "POST", "/api/control/grant", {
                "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
            })
            self.assertEqual(code, 200, reply)
            self.assertTrue(reply["ok"])
        finally:
            sync.stop.set()
            bg.join(timeout=3)

        # 边端模拟开盖再合盖并结案，验证许可已被消费
        self.assertTrue(self.collector.submit(Command("set_lid", "shipper", trip_id, lid_open=True))["ok"])
        time.sleep(0.18)
        self.assertTrue(self.collector.submit(Command("set_lid", "shipper", trip_id, lid_open=False))["ok"])
        time.sleep(0.18)
        end = self.collector.submit(Command("end", "shipper", trip_id))
        self.assertTrue(end["ok"], end)

        # 循环续传直至所有分批采样和 evidence.zip 全部同步完成
        for _ in range(15):
            r = sync.sync_once()
            if r["samples"] == 0 and r["trips"] == 0 and r["archives"] == 0:
                break

        # 核对云端与边端的原始帧、事件和归档 ZIP SHA-256 完全一致
        edge_db_path = trip_path(self.edge_dir, trip_id)
        cloud_db_path = trip_path(self.cloud_dir, trip_id)
        with closing(open_readonly(edge_db_path)) as edb, closing(open_readonly(cloud_db_path)) as cdb:
            self.assertEqual(
                edb.execute("SELECT COUNT(*) FROM samples").fetchone()[0],
                cdb.execute("SELECT COUNT(*) FROM samples").fetchone()[0],
            )
            self.assertEqual(
                [tuple(r) for r in edb.execute("SELECT * FROM events ORDER BY id")],
                [tuple(r) for r in cdb.execute("SELECT * FROM events ORDER BY id")],
            )
        edge_zip = edge_db_path.parent / "evidence.zip"
        cloud_zip = cloud_db_path.parent / "evidence.zip"
        self.assertTrue(cloud_zip.is_file())
        self.assertEqual(sha256_file(edge_zip), sha256_file(cloud_zip))

        # 收货人可通过云端下载正式证据包，字节哈希一致
        code, downloaded = self.req(receiver, "GET", f"/api/trips/{trip_id}/evidence")
        self.assertEqual(code, 200)
        self.assertEqual(sha256_bytes(downloaded), sha256_file(edge_zip))

    def test_offline_local_authority_blocks_remote_approval_and_resumes_cleanly(self):
        trip_id = "TR-" + "b2" * 16
        self._start_edge_trip(trip_id, "manual")
        sync = EdgeSyncClient(self.edge_dir, self.base_url, "pi4b-01", self.secret,
                              collector=self.collector, batch_size=2, interval_s=0.1)
        sync.sync_once()

        # 只同步了部分采样时，云端 detail 应标明可回放区间
        shipper = self.login("shipper")
        code, detail = self.req(shipper, "GET", f"/api/trips/{trip_id}/detail")
        self.assertEqual(code, 200)
        self.assertIsNotNone(detail.get("sync"))
        self.assertLessEqual(detail["sync"]["sample_count"], 2)

        # 模拟断网（超过 online_timeout_s=0.6s 无心跳）
        time.sleep(0.75)

        # 断网期间：边端持续记录并完成本地签收请求与本地审批
        self.assertTrue(self.collector.submit(Command("press_button", "shipper", trip_id))["ok"])
        time.sleep(0.22)
        local_st = self.collector.submit(Command("status", "shipper", None))
        req_ms = local_st["monitoring"]["request_ms"]
        self.assertIsNotNone(req_ms)

        # 同一时刻云端必须拒绝新的远程审批（503），且仍允许只读查历史
        receiver = self.login("receiver_a")
        code, status_data = self.req(receiver, "POST", "/api/control/status", {})
        self.assertEqual(code, 200)
        self.assertFalse(status_data["device_online"])
        self.assertTrue(status_data["cloud_stale"])

        code, denied = self.req(receiver, "POST", "/api/control/grant", {
            "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
        })
        self.assertEqual(code, 503, denied)
        self.assertTrue(denied.get("device_offline"))

        # 历史只读列表仍可读
        code, hist = self.req(receiver, "GET", "/api/trips")
        self.assertEqual(code, 200)
        self.assertEqual(hist["total"], 1)

        # 边端在局域网本地完成审批并结案
        from blackbox.engine import Decision
        grant_res = self.collector.submit(Command(
            "grant", "receiver_a", trip_id, decision=Decision("grant", req_ms, None)
        ))
        self.assertTrue(grant_res["ok"], grant_res)
        time.sleep(0.1)
        self.assertTrue(self.collector.submit(Command("end", "shipper", trip_id))["ok"])

        # 恢复网络后补传全部缺帧、事件与归档包（换用大批量加快同步）
        sync.batch_size = 250
        for _ in range(20):
            r = sync.sync_once()
            if r["samples"] == 0 and r["trips"] == 0 and r["archives"] == 0:
                break

        # 模拟重启并丢失游标：从头重复传输同一行程，云端必须幂等去重不重复入库
        sync.cursor = {"trips": {}}
        sync._save_cursor()
        sync.sync_once()
        edge_db = trip_path(self.edge_dir, trip_id)
        cloud_db = trip_path(self.cloud_dir, trip_id)
        with closing(open_readonly(edge_db)) as edb, closing(open_readonly(cloud_db)) as cdb:
            self.assertEqual(
                edb.execute("SELECT COUNT(*) FROM samples").fetchone()[0],
                cdb.execute("SELECT COUNT(*) FROM samples").fetchone()[0],
            )
            self.assertEqual(
                edb.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                cdb.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            )
            self.assertEqual(cdb.execute("SELECT status FROM trip").fetchone()[0], "COMPLETED")

    def test_out_of_order_peak_revision_and_expired_command_not_replayed(self):
        trip_id = "TR-" + "c3" * 16
        base_trip = {
            "id": trip_id, "name": "手动仿真", "source": "simulator",
            "settings_json": json.dumps({"receiver_id": "receiver_a", "shock_g": 1.8}),
            "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
            "last_t_ms": 6040, "scenario": "manual",
        }
        # 先到达更高峰值修订 2.85 g @ 6040 ms
        self.store.sync_trip("pi4b-01", {
            "trip": base_trip,
            "events": [{
                "id": 1, "t_ms": 6000, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.85, "peak_ms": 6040,
            }],
            "diagnostics": [],
        })
        # 后到达乱序的旧修订 2.20 g @ 6000 ms 与更早的 last_t_ms=6000
        self.store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=6000),
            "events": [{
                "id": 1, "t_ms": 6000, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.20, "peak_ms": 6000,
            }],
            "diagnostics": [],
        })
        with closing(open_readonly(trip_path(self.cloud_dir, trip_id))) as db:
            ev = dict(db.execute("SELECT * FROM events WHERE id=1").fetchone())
            trip = dict(db.execute("SELECT * FROM trip").fetchone())
        self.assertAlmostEqual(ev["peak_g"], 2.85)
        self.assertEqual(ev["peak_ms"], 6040)
        self.assertEqual(trip["last_t_ms"], 6040)

        # 验证过期 pending 命令在设备恢复心跳时被显式标为 EXPIRED 且不下发
        self.store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": trip_id, "scenario": "manual", "request_ms": 6000},
        })
        expired_id = "expired-cmd-001"
        with self.store.lock:
            self.store._pending[expired_id] = PendingCommand(
                cmd_id=expired_id, device_id="pi4b-01", actor="receiver_a",
                action="reject", trip_id=trip_id, payload={"request_ms": 6000},
                expires_at=time.monotonic() - 1.0,
            )
            with closing(self.store._open_state()) as db, db:
                db.execute(
                    """INSERT INTO command_log (cmd_id, device_id, actor, action, trip_id,
                       payload_json, created_utc, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
                    (expired_id, "pi4b-01", "receiver_a", "reject", trip_id,
                     json.dumps({"request_ms": 6000}), "2026-12-18T12:00:00+00:00"),
                )
        hb = self.store.heartbeat("pi4b-01", {"mode": "simulator", "lid_closed": True})
        self.assertEqual(hb["commands"], [])
        self.assertNotIn(expired_id, self.store._pending)
        with closing(self.store._open_state()) as db:
            row = db.execute("SELECT status FROM command_log WHERE cmd_id=?", (expired_id,)).fetchone()
        self.assertEqual(row["status"], "EXPIRED")

        # 同步活跃申请状态以便测试未派发过期与已派发超时
        self.store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=6060, sign_requested=1, request_ms=6000),
            "events": [], "diagnostics": [], "events_complete": True,
        })
        # 验证未派发等待超时 -> EXPIRED 且 outcome_unknown=False（HTTP 503）
        self.store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": trip_id, "scenario": "manual", "request_ms": 6000},
        })
        self.store.command_ttl_s = 0.05
        res_expired = self.store.relay_approval("receiver_a", "reject", {"trip_id": trip_id, "request_ms": 6000})
        self.assertFalse(res_expired["ok"])
        self.assertFalse(res_expired.get("outcome_unknown"))
        self.assertEqual(res_expired.get("command_status"), "EXPIRED")

        receiver = self.login("receiver_a")
        code, http_expired = self.req(receiver, "POST", "/api/control/reject", {
            "trip_id": trip_id, "request_ms": 6000,
        })
        self.assertEqual(code, 503, http_expired)
        self.assertFalse(http_expired.get("outcome_unknown"))
        self.assertEqual(http_expired.get("command_status"), "EXPIRED")

        # 验证已派发但未回执的等待超时 -> TIMEOUT 且 outcome_unknown=True（HTTP 503）
        self.store.command_ttl_s = 0.25
        def dispatch_once():
            time.sleep(0.05)
            self.store.heartbeat("pi4b-01", {
                "mode": "simulator", "lid_closed": True,
                "monitoring": {"trip_id": trip_id, "scenario": "manual", "request_ms": 6000},
            })

        t_disp = Thread(target=dispatch_once)
        t_disp.start()
        code, res_timeout = self.req(receiver, "POST", "/api/control/reject", {
            "trip_id": trip_id, "request_ms": 6000,
        })
        t_disp.join(timeout=2)
        self.assertEqual(code, 503, res_timeout)
        self.assertFalse(res_timeout["ok"])
        self.assertTrue(res_timeout.get("outcome_unknown"))
        self.assertEqual(res_timeout.get("command_status"), "TIMEOUT")

    def test_security_boundaries_replay_and_archive_validation(self):
        # 1. 云端拒绝现场独占控制命令与实验目录查询
        shipper = self.login("shipper")
        for action, body in (
            ("self_check", {}),
            ("set_lid", {"trip_id": None, "open": True}),
            ("start", {"trip_id": "TR-" + "d4" * 16, "receiver_id": "receiver_a",
                       "scenario": "manual", "thresholds": {"shock_g": 1.8, "tilt_deg": 35, "rise_c": 2}}),
        ):
            code, res = self.req(shipper, "POST", f"/api/control/{action}", body)
            self.assertEqual(code, 403, (action, res))
        code, res = self.req(shipper, "GET", "/api/trips?lab=1")
        self.assertEqual(code, 403, res)

        # 2. 访客与匿名仅可访问公开样例
        anon = _client()
        self.assertEqual(self.req(anon, "GET", "/api/demo")[0], 200)
        self.assertEqual(self.req(anon, "GET", "/api/trips")[0], 401)
        visitor = self.login("visitor")
        self.assertEqual(self.req(visitor, "GET", "/api/trips")[0], 403)

        # 3. 边云同步接口拒绝过期时间戳、有效请求重放、篡改 body 与未授权设备 ID
        def signed_req(path, body_bytes, *, dev="pi4b-01", ts=None, nonce="nonce-0123456789abcdef",
                       body_hash_override=None, extra=None):
            ts_str = str(int(time.time())) if ts is None else str(ts)
            bh = body_hash_override or sha256_bytes(body_bytes)
            sig = sign_edge_request(self.secret, dev, "POST", path, ts_str, nonce, bh)
            hdrs = {
                "Content-Type": "application/json", "X-Device-Id": dev,
                "X-Timestamp": ts_str, "X-Nonce": nonce, "X-Body-Sha256": bh, "X-Signature": sig,
            }
            if extra:
                hdrs.update(extra)
            return Request(self.base_url + path, data=body_bytes, method="POST", headers=hdrs)

        hb_body = b'{"mode":"simulator","lid_closed":true}'
        # 3a. 过期时间戳 -> 401
        with self.assertRaises(HTTPError) as ctx:
            _client().open(signed_req("/api/edge/heartbeat", hb_body, ts=int(time.time()) - 600,
                                      nonce="expired-0123456789ab"))
        self.assertEqual(ctx.exception.code, 401)
        # 3b. 有效请求首次成功，同一 nonce 重放 -> 401
        replay_req = signed_req("/api/edge/heartbeat", hb_body, nonce="replay-0123456789abcd")
        with _client().open(replay_req) as resp:
            self.assertEqual(resp.status, 200)
        with self.assertRaises(HTTPError) as ctx:
            _client().open(replay_req)
        self.assertEqual(ctx.exception.code, 401)
        # 3c. 篡改请求体导致摘要不匹配 -> 401
        tampered = signed_req("/api/edge/heartbeat", b'{"mode":"hardware","lid_closed":true}',
                              nonce="tamper-0123456789abcd", body_hash_override=sha256_bytes(hb_body))
        with self.assertRaises(HTTPError) as ctx:
            _client().open(tampered)
        self.assertEqual(ctx.exception.code, 401)
        # 3d. 未授权设备 ID -> 401
        with self.assertRaises(HTTPError) as ctx:
            _client().open(signed_req("/api/edge/heartbeat", hb_body, dev="rogue-pi",
                                      nonce="rogue-0123456789abcde"))
        self.assertEqual(ctx.exception.code, 401)

        # 4. 归档校验：坏哈希、非法 ZIP、拒绝覆盖已发布归档
        tid = "TR-" + "f6" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "name": "手动仿真", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "COMPLETED", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 100, "scenario": "manual",
            },
            "events": [], "diagnostics": [],
        })
        # 非法 ZIP -> 400
        bad_zip = b"not-a-valid-zip-content"
        with self.assertRaises(HTTPError) as ctx:
            _client().open(signed_req(
                f"/api/edge/sync/archive/{tid}", bad_zip, nonce="badzip-0123456789abcd",
                extra={"Content-Type": "application/zip", "X-Archive-Sha256": sha256_bytes(bad_zip)},
            ))
        self.assertEqual(ctx.exception.code, 400)

        # 合法 ZIP 上传成功，相同哈希重复上传幂等，不同哈希拒绝覆盖
        import io, zipfile
        def make_zip(payload: bytes) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("trip.sqlite", payload)
            return buf.getvalue()

        z1 = make_zip(b"sqlite-v1")
        z2 = make_zip(b"sqlite-v2")
        with _client().open(signed_req(
            f"/api/edge/sync/archive/{tid}", z1, nonce="zipok1-0123456789abcd",
            extra={"Content-Type": "application/zip", "X-Archive-Sha256": sha256_bytes(z1)},
        )) as resp:
            self.assertEqual(resp.status, 200)
            self.assertFalse(json.loads(resp.read())["duplicate"])
        # 同哈希重复上传 -> 200 duplicate=True
        with _client().open(signed_req(
            f"/api/edge/sync/archive/{tid}", z1, nonce="zipok2-0123456789abcd",
            extra={"Content-Type": "application/zip", "X-Archive-Sha256": sha256_bytes(z1)},
        )) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read())["duplicate"])
        # 不同哈希尝试覆盖 -> 400
        with self.assertRaises(HTTPError) as ctx:
            _client().open(signed_req(
                f"/api/edge/sync/archive/{tid}", z2, nonce="zipovw-0123456789abcd",
                extra={"Content-Type": "application/zip", "X-Archive-Sha256": sha256_bytes(z2)},
            ))
        self.assertEqual(ctx.exception.code, 400)

        # 5. 隔离实验行程不会同步至云端
        exp_id = "TR-" + "e5" * 16
        self._start_edge_trip(exp_id, "experiment")
        self.assertTrue(self.collector.submit(Command("end", "shipper", exp_id))["ok"])
        sync = EdgeSyncClient(self.edge_dir, self.base_url, "pi4b-01", self.secret, collector=self.collector)
        sync.sync_once()
        self.assertFalse(trip_path(self.cloud_dir, exp_id).exists())

    def test_edge_single_hmac_archive_precheck_without_body_read_and_cloud_missing_frames(self):
        import asyncio
        import io
        from unittest.mock import patch
        import zipfile

        # 1. edge_json 仅做一次头验签（调用 precheck_device，不再重复调用 verify_device）
        hb_body = b'{"mode":"simulator","lid_closed":true}'
        ts_str = str(int(time.time()))
        nonce = "singlehmac-0123456789"
        bh = sha256_bytes(hb_body)
        sig = sign_edge_request(self.secret, "pi4b-01", "POST", "/api/edge/heartbeat", ts_str, nonce, bh)
        req = Request(self.base_url + "/api/edge/heartbeat", data=hb_body, method="POST", headers={
            "Content-Type": "application/json", "X-Device-Id": "pi4b-01",
            "X-Timestamp": ts_str, "X-Nonce": nonce, "X-Body-Sha256": bh, "X-Signature": sig,
        })
        with patch.object(self.store, "precheck_device", wraps=self.store.precheck_device) as m_pre, \
             patch.object(self.store, "verify_device", wraps=self.store.verify_device) as m_ver:
            with _client().open(req) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(m_pre.call_count, 1)
            self.assertEqual(m_ver.call_count, 0)

        # 2. edge_archive 在预检拒绝时不得调用 ASGI receive 读取请求体，也不得创建 .upload-*.zip 临时文件
        tid_run = "TR-" + "a8" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_run, "name": "运行中行程", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 100, "scenario": "manual",
            },
            "events": [{
                "id": 1, "t_ms": 100, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.4, "peak_ms": 120,
            }],
            "diagnostics": [],
        })
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("trip.sqlite", b"payload")
        zbytes = buf.getvalue()
        zhash = sha256_bytes(zbytes)
        bad_hash = sha256_bytes(b"different")

        async def asgi_upload(path_str: str, dev: str, body_hash: str, x_archive: str, nonce_str: str):
            ts_now = str(int(time.time()))
            sig_val = sign_edge_request(self.secret, dev, "POST", path_str, ts_now, nonce_str, body_hash)
            receive_calls = 0
            status_holder = []

            async def receive():
                nonlocal receive_calls
                receive_calls += 1
                return {"type": "http.request", "body": zbytes, "more_body": False}

            async def send(message):
                if message["type"] == "http.response.start":
                    status_holder.append(message["status"])

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "POST", "scheme": "http", "path": path_str, "raw_path": path_str.encode(),
                "query_string": b"",
                "headers": [
                    (b"content-type", b"application/zip"),
                    (b"x-device-id", dev.encode()),
                    (b"x-timestamp", ts_now.encode()),
                    (b"x-nonce", nonce_str.encode()),
                    (b"x-body-sha256", body_hash.encode()),
                    (b"x-signature", sig_val.encode()),
                    (b"x-archive-sha256", x_archive.encode()),
                ],
                "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 80),
            }
            await self.server.config.app(scope, receive, send)
            return status_holder[0], receive_calls

        # 2a. 未同步行程 -> 409 且 receive 未调用
        tid_missing = "TR-" + "a9" * 16
        st, calls = asyncio.run(asgi_upload(
            f"/api/edge/sync/archive/{tid_missing}", "pi4b-01", zhash, zhash, "precheck-miss-0001",
        ))
        self.assertEqual((st, calls), (409, 0))
        # 2b. 运行中行程 -> 400 且 receive 未调用、无临时文件
        st, calls = asyncio.run(asgi_upload(
            f"/api/edge/sync/archive/{tid_run}", "pi4b-01", zhash, zhash, "precheck-run-00002",
        ))
        self.assertEqual((st, calls), (400, 0))
        self.assertEqual(list((trip_path(self.cloud_dir, tid_run).parent).glob(".upload-*.zip")), [])
        # 2c. 摘要与签名摘要不一致 -> 400 且 receive 未调用
        st, calls = asyncio.run(asgi_upload(
            f"/api/edge/sync/archive/{tid_run}", "pi4b-01", zhash, bad_hash, "precheck-hash-0003",
        ))
        self.assertEqual((st, calls), (400, 0))
        # 2d. 其他设备归属冲突 -> 403 且 receive 未调用
        self.store.allowed_devices.add("pi4b-02")
        st, calls = asyncio.run(asgi_upload(
            f"/api/edge/sync/archive/{tid_run}", "pi4b-02", zhash, zhash, "precheck-own-00004",
        ))
        self.assertEqual((st, calls), (403, 0))

        # 3. 云端事件先于采样到达时：/event 返回 200 且 frames_ready=False；本地仍拒绝缺帧
        shipper = self.login("shipper")
        code, ev_res = self.req(shipper, "GET", f"/api/trips/{tid_run}/event?id=1")
        self.assertEqual(code, 200, ev_res)
        self.assertFalse(ev_res["frames_ready"])
        self.assertEqual(ev_res["event"]["id"], 1)
        self.assertEqual(ev_res["waveform"]["samples"], [])

        from blackbox.replay import inspect_event
        with closing(open_readonly(trip_path(self.cloud_dir, tid_run))) as db:
            with self.assertRaises(ValueError):
                inspect_event(db, 1)

        # 4. /api/mode 匿名与访客不暴露设备遥测且不调用 mode_summary；已登录正式账号返回多设备汇总
        anon = _client()
        visitor = self.login("visitor")
        orig_summary = self.store.mode_summary
        calls = []

        def tracked_summary(*a, **kw):
            calls.append(1)
            return orig_summary(*a, **kw)

        self.store.mode_summary = tracked_summary
        try:
            c_anon, m_anon = self.req(anon, "GET", "/api/mode")
            self.assertEqual(c_anon, 200)
            self.assertEqual(m_anon, {"public": False, "cloud": True})
            c_vis, m_vis = self.req(visitor, "GET", "/api/mode")
            self.assertEqual(c_vis, 200)
            self.assertEqual(m_vis, {"public": False, "cloud": True})
            self.assertEqual(len(calls), 0)

            self.store.heartbeat("pi4b-02", {"mode": "simulator", "lid_closed": True, "monitoring": None})
            with self.store.lock:
                self.store._devices_mono["pi4b-01"] = time.monotonic() - 10.0
            code, mode = self.req(shipper, "GET", "/api/mode")
            self.assertEqual(code, 200)
            self.assertTrue(mode["device_online"])
            self.assertEqual(len(calls), 1)
        finally:
            self.store.mode_summary = orig_summary

    def test_post_commit_local_error_returns_503_and_collector_unavailable_blocks_approval(self):
        # 1. 本地采集器成功放行开盖后回执管道断开，云端 HTTP 必须返回 503 + outcome_unknown=True（不得误报 409）
        tid = "TR-" + "de" * 16
        self.collector.submit(Command("set_lid", "shipper", None, lid_open=False))
        self.collector.submit(Command("start", "shipper", tid, settings=Settings(), scenario="manual"))
        time.sleep(0.15)
        self.collector.submit(Command("press_button", "shipper", tid))
        time.sleep(0.15)
        st = self.collector.submit(Command("status", "shipper", None))
        req_ms = st["monitoring"]["request_ms"]

        class PostCommitDisconnectProxy:
            mode = self.collector.mode

            def __init__(self, real):
                self.real = real

            def submit(self, cmd):
                res = self.real.submit(cmd)
                if cmd.action == "grant":
                    raise ConnectionResetError("模拟授权提交后本地回执连接断开")
                return res

        edge = EdgeSyncClient(
            self.edge_dir, self.base_url, "pi4b-01", self.secret,
            collector=PostCommitDisconnectProxy(self.collector), interval_s=0.05,
        )
        edge.sync_once()
        edge_thread = edge.start_background()
        try:
            receiver = self.login("receiver_a")
            code, res = self.req(receiver, "POST", "/api/control/grant", {
                "trip_id": tid, "request_ms": req_ms, "risk_ms": None,
            })
            self.assertEqual(code, 503, res)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("outcome_unknown"))
            # 确认本地确实已授予开盖许可（与云端未误报确定失败一致）
            after = self.collector.submit(Command("status", "shipper", None))
            self.assertGreater(after["monitoring"]["grant_remaining_ms"], 0)
        finally:
            edge.stop.set()
            edge_thread.join(timeout=3)

        # 2. 采集器不可用时上报 mode="unknown", collector_available=False，云端状态如实反馈且审批直接 503
        self.store.heartbeat("pi4b-01", {
            "mode": "unknown", "collector_available": False, "lid_closed": False, "monitoring": None,
        })
        shipper = self.login("shipper")
        code, st_res = self.req(shipper, "POST", "/api/control/status", {})
        self.assertEqual(code, 200)
        self.assertTrue(st_res["device_online"])
        self.assertFalse(st_res["collector_available"])
        self.assertEqual(st_res["mode"], "unknown")
        receiver = self.login("receiver_a")
        code, rej_res = self.req(receiver, "POST", "/api/control/reject", {
            "trip_id": tid, "request_ms": req_ms,
        })
        self.assertEqual(code, 503, rej_res)
        self.assertFalse(rej_res["ok"])
        self.assertIs(rej_res.get("collector_available"), False)

    def test_edge_archive_inflight_dedup_and_cancel_cleanup(self):
        import asyncio
        import io
        import zipfile
        from blackbox.cloud import sign_edge_request

        tid = "TR-" + "e5" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "name": "并发归档测试", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "COMPLETED", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 100, "scenario": "manual",
                "shipment_json": json.dumps({"task": "ARC-DEDUP", "instrument": "IMU", "notes": ""}),
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("trip.sqlite", b"payload-archive-data")
        zbytes = buf.getvalue()
        zhash = sha256_bytes(zbytes)
        path = f"/api/edge/sync/archive/{tid}"

        def make_scope(nonce: str):
            ts = str(int(time.time()))
            sig = sign_edge_request(self.secret, "pi4b-01", "POST", path, ts, nonce, zhash)
            return {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
                "query_string": b"", "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", self.port),
                "headers": [
                    (b"content-type", b"application/zip"),
                    (b"x-device-id", b"pi4b-01"),
                    (b"x-timestamp", ts.encode()),
                    (b"x-nonce", nonce.encode()),
                    (b"x-body-sha256", zhash.encode()),
                    (b"x-signature", sig.encode()),
                    (b"x-archive-sha256", zhash.encode()),
                ],
            }

        async def scenario():
            first_started = asyncio.Event()
            cancel_now = asyncio.Event()
            statuses = {}

            async def recv1():
                if not first_started.is_set():
                    first_started.set()
                    return {"type": "http.request", "body": zbytes[:10], "more_body": True}
                await cancel_now.wait()
                raise asyncio.CancelledError()

            async def send1(msg):
                if msg["type"] == "http.response.start":
                    statuses["first"] = msg["status"]

            async def recv2():
                return {"type": "http.request", "body": zbytes, "more_body": False}

            async def send2(msg):
                if msg["type"] == "http.response.start":
                    statuses["second"] = msg["status"]

            t1 = asyncio.create_task(self.app(make_scope("arc-inflight-1-0000"), recv1, send1))
            await asyncio.wait_for(first_started.wait(), timeout=3.0)
            await asyncio.sleep(0.05)
            # 1. 第一路在途时，第二路同行程上传被 409 拒绝，不落双份临时文件
            await self.app(make_scope("arc-inflight-2-0000"), recv2, send2)
            self.assertEqual(statuses.get("second"), 409)
            staging_dir = trip_path(self.cloud_dir, tid).parent
            self.assertEqual(len(list(staging_dir.glob(".upload-*.zip"))), 1)

            # 2. 第一路中途取消后，临时文件彻底清理且在途锁释放
            cancel_now.set()
            with self.assertRaises(asyncio.CancelledError):
                await t1
            self.assertEqual(list(staging_dir.glob(".upload-*.zip")), [])
            self.assertNotIn(tid, self.app.state.archive_inflight)

            # 3. 释放后重传成功 200
            statuses.clear()
            await self.app(make_scope("arc-inflight-3-0000"), recv2, send2)
            self.assertEqual(statuses.get("second"), 200)
            self.assertEqual(list(staging_dir.glob(".upload-*.zip")), [])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
