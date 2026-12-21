from http.client import HTTPConnection
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep, time as wall_clock
from concurrent.futures import ThreadPoolExecutor
import unittest
from uuid import uuid4
from unittest.mock import patch
import sqlite3
from contextlib import closing

import uvicorn

from blackbox.accounts import create_accounts, ROLES
from blackbox.collector import Collector
from blackbox.web import create_app
from blackbox.storage import trip_path


class WebTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.passwords = {name: uuid4().hex for name in ROLES}
        create_accounts(root, self.passwords)
        collector = Collector(root)
        worker = Thread(target=collector.run)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(collector.stop.set)
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        app = create_app(root, collector=collector)
        self.app = app
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", lifespan="off", ws="none", proxy_headers=False)
        )
        thread = Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(setattr, server, "should_exit", True)
        self.wait(lambda: server.started)
        self.cookies = {}
        for actor, password in self.passwords.items():
            result = self.fetch("session", body={"actor": actor, "password": password})
            self.assertEqual(result["actor"], actor)

    def wait(self, test):
        until = monotonic() + 5
        while monotonic() < until:
            result = test()
            if result:
                return result
            sleep(.03)
        self.fail("未收到预期的服务或行程状态")

    def fetch(self, path, actor=None, body=None, status=200, origin=None, method=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            headers = {"Content-Type": "application/json"}
            if actor:
                headers["Cookie"] = self.cookies[actor]
            if origin:
                headers["Origin"] = origin
            conn.request(method or ("POST" if body is not None else "GET"), "/api/" + path,
                         json.dumps(body).encode() if body is not None else None, headers)
            r = conn.getresponse()
            raw = r.read()
            if status is None:
                self.assertIn(r.status, (200, 409))
            else:
                self.assertEqual(r.status, status, raw[:200])
            if r.getheader("content-type") == "application/zip":
                return raw
            result = json.loads(raw)
            if path == "session" and body and status == 200:
                cookie = r.getheader("set-cookie")
                self.assertIn("HttpOnly", cookie)
                self.cookies[result["actor"]] = cookie.split(";")[0]
            return result
        finally:
            conn.close()

    def test_public_and_sessions(self):
        demo = self.fetch("demo")
        self.assertEqual(len(demo["samples"]), 1201)
        self.assertEqual(len(demo["events"]), 7)
        self.fetch("trips", status=401)
        self.fetch("trips", "visitor", status=403)
        self.fetch("control/status", "visitor", {}, 403)
        self.fetch("control/status", "shipper", {}, 403, "https://example.invalid")
        self.fetch("control/status", "shipper", {"token": "wrong"}, 400)
        self.fetch("control/self_check", "receiver_a", {}, 400)
        self.fetch("session", body={"actor": "shipper", "password": "bad"}, status=401)
        self.assertTrue(self.fetch("control/self_check", "shipper", {})["simulated"])
        self.assertIsNone(self.fetch("session", "shipper", {}, method="DELETE")["actor"])

    def test_control_uncertain_result(self):
        self.app.state.collector = None
        result = {"ok": False, "outcome_unknown": True, "message": "timeout"}
        with patch("blackbox.web.send", return_value=result):
            got = self.fetch("control/status", "shipper", {}, 503)
            self.assertFalse(got["ok"])
            self.assertTrue(got["outcome_unknown"])
            self.assertNotIn("timeout", got["message"])
            self.assertIn("未确认", got["message"])
        raw_err = {
            "ok": False,
            "unavailable": True,
            "outcome_unknown": False,
            "message": "记录中断：sqlite3.OperationalError: disk I/O error /var/lib/secret.db",
        }
        with patch("blackbox.web.send", return_value=raw_err):
            got_err = self.fetch("control/status", "shipper", {}, 503)
            self.assertFalse(got_err["ok"])
            self.assertTrue(got_err["unavailable"])
            self.assertFalse(got_err["outcome_unknown"])
            self.assertNotIn("sqlite3", got_err["message"])
            self.assertNotIn("secret.db", got_err["message"])

        # 本地非审批命令返回未识别异常时，不得误报“审批服务”或“命令未发出”
        unrecognized = {
            "ok": False,
            "unavailable": True,
            "outcome_unknown": False,
            "message": "GPIO hardware failure detail",
        }
        with patch("blackbox.web.send", return_value=unrecognized):
            got_end = self.fetch("control/end", "shipper", {"trip_id": "TR-" + "a1" * 16}, 503)
            self.assertFalse(got_end["ok"])
            self.assertNotIn("GPIO hardware failure detail", got_end["message"])
            self.assertNotIn("命令未发出", got_end["message"])
            self.assertEqual(got_end["message"], "设备操作失败，请核对当前行程状态")

        from blackbox.control import sanitize_unavailable_result
        self.assertEqual(
            sanitize_unavailable_result(unrecognized)["message"],
            "设备操作失败，请核对当前行程状态",
        )
        self.assertEqual(
            sanitize_unavailable_result(
                {"ok": False, "unavailable": True, "outcome_unknown": True, "message": "raw"},
                action="end", stage="local_command",
            )["message"],
            "操作执行状态未确认，请核对当前行程状态",
        )
        self.assertEqual(
            sanitize_unavailable_result(
                {"ok": False, "unavailable": True, "outcome_unknown": False, "message": "raw"},
                action="grant", stage="cloud_command",
            )["message"],
            "审批服务暂时不可用，命令未发出",
        )
        self.assertEqual(
            sanitize_unavailable_result(
                {"ok": False, "unavailable": True, "message": "raw"},
                action="grant", stage="cloud_command",
            )["message"],
            "审批服务暂时不可用，请核对当前行程状态",
        )

    def test_end_output_failure_reports_interrupted_without_leaking_or_claiming_unsent(self):
        collector = self.app.state.collector
        ident = "TR-" + uuid4().hex
        self.fetch("control/start", "shipper", {
            "trip_id": ident, "receiver_id": "receiver_a", "scenario": "manual",
            "thresholds": {}, "shipment": {"instrument": "示波器", "task": "END-ERR"},
        })
        self.wait(lambda: (self.fetch(f"trips/{ident}/detail", "shipper")["latest"] or {}).get("phase") == "ARMED")
        orig_set = collector.output.set

        def fail_off(mode, *args, **kwargs):
            if mode == "OFF":
                raise OSError("GPIO hardware failure detail")
            return orig_set(mode, *args, **kwargs)

        with patch.object(collector.output, "set", side_effect=fail_off):
            got = self.fetch("control/end", "shipper", {"trip_id": ident}, 503)
            self.assertFalse(got["ok"])
            self.assertTrue(got["unavailable"])
            self.assertNotIn("GPIO hardware failure detail", got["message"])
            self.assertNotIn("命令未发出", got["message"])
            self.assertIn("中断", got["message"])
            self.assertIn("核对", got["message"])
            detail = self.wait(
                lambda: (row := self.fetch(f"trips/{ident}/detail", "shipper")) and row.get("status") == "INTERRUPTED" and row
            )
            self.assertEqual(detail["status"], "INTERRUPTED")
            self.wait(lambda: collector.active is None)

    def test_public_site(self):
        app = create_app(None)
        self.assertEqual({r.path for r in app.routes}, {"/", "/verify", "/static", "/api/demo", "/api/mode"})
        self.assertFalse(hasattr(app.state, "accounts"))
        self.assertEqual(self.fetch("mode"), {"public": False})
        self.assertEqual(self.fetch("demo")["summary"]["peak_g"], 2.2)

    def test_sidecar_revokes_visible_request_and_permit(self):
        ident = "TR-" + uuid4().hex
        path = trip_path(self.app.state.data_dir, ident)
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trip(id, name, settings_json, status, request_ms, sign_requested, grant_until_ms)")
            db.execute("INSERT INTO trip VALUES (?, 'x', '{}', 'RUNNING', 300, 1, 6000)", (ident,))
            db.execute("CREATE TABLE samples(t_ms, phase)")
            db.execute("INSERT INTO samples VALUES(400, 'AUTHORIZED')")
            db.execute("CREATE TABLE events(id, kind, level, peak_g)")
        path.with_suffix(".error").write_text("interrupted", encoding="utf-8")
        detail = self.fetch("trips/" + ident + "/detail", "shipper")
        self.assertEqual(detail["latest"]["phase"], "AUTHORIZED")
        for row in (detail, self.fetch("trips", "shipper")["trips"][0]):
            self.assertEqual(row["status"], "INTERRUPTED")
            self.assertIsNone(row["request_ms"])
            self.assertFalse(row["sign_requested"])
            self.assertEqual(row["grant_until_ms"], -1)

    def test_evidence_download_authorization_and_status_boundaries(self):
        data_dir = self.app.state.data_dir
        ident = "TR-" + uuid4().hex
        path = trip_path(data_dir, ident)
        path.parent.mkdir(parents=True)
        archive = path.parent / "evidence.zip"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trip(id TEXT, name TEXT, settings_json TEXT, status TEXT, "
                       "scenario TEXT, started_utc TEXT, last_t_ms INTEGER)")
            db.execute("INSERT INTO trip VALUES (?, 'x', '{\"receiver_id\":\"receiver_a\"}', 'RUNNING', "
                       "'manual', NULL, NULL)", (ident,))
        base = f"trips/{ident}/evidence"
        self.fetch(base, status=401)
        self.cookies["invalid"] = "blackbox_web=invalid"
        self.fetch(base, "invalid", status=401)
        token = self.app.state.accounts.issue_token("shipper", ttl=60)
        self.cookies["expired"] = f"blackbox_web={token}"
        with patch("blackbox.accounts.time", return_value=wall_clock() + 3600):
            self.fetch(base, "expired", status=401)
        self.fetch("trips/not-a-trip/evidence", "shipper", status=404)
        self.fetch("trips/TR-" + uuid4().hex + "/evidence", "shipper", status=404)
        self.fetch(base, "shipper", status=404)
        archive.write_bytes(b"PK\x03\x04demo")
        self.fetch(base, "shipper", status=404)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE trip SET status='INTERRUPTED'")
        self.fetch(base, "shipper", status=404)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE trip SET status='COMPLETED'")
        self.fetch(base, "visitor", status=403)
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", "/api/" + base, headers={"Cookie": self.cookies["shipper"]})
            r = conn.getresponse()
            raw = r.read()
            self.assertEqual(r.status, 200)
            self.assertEqual(r.getheader("content-type"), "application/zip")
            self.assertEqual(r.getheader("cache-control"), "private, no-store")
            self.assertTrue(raw.startswith(b"PK"))
        finally:
            conn.close()
        self.fetch(base, "receiver_a", status=200)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE trip SET settings_json='{\"receiver_id\":\"receiver_b\"}'")
        self.fetch(base, "receiver_a", status=404)
        self.fetch(base, "shipper", status=200)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE trip SET scenario='experiment', settings_json='{\"receiver_id\":\"receiver_a\"}'")
        self.fetch(base, "receiver_a", status=404)
        self.fetch(base, "shipper", status=200)

    def test_unreadable_history_is_listed_without_blocking_mode(self):
        ident = "TR-" + uuid4().hex
        path = trip_path(self.app.state.data_dir, ident)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"broken sqlite")
        trips = self.fetch("trips", "shipper")["trips"]
        row = next(t for t in trips if t["id"] == ident)
        self.assertEqual(row["status"], "UNREADABLE")
        self.assertEqual(self.fetch("control/status", "shipper", {})["mode"], "simulator")

    def test_risk_link_selects_highest_peak_then_first_equal_event(self):
        ident = "TR-" + uuid4().hex
        path = trip_path(self.app.state.data_dir, ident)
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trip(id, name, settings_json, status)")
            db.execute("INSERT INTO trip VALUES (?, 'x', '{}', 'COMPLETED')", (ident,))
            db.execute("CREATE TABLE samples(t_ms)")
            db.execute("CREATE TABLE events(id, kind, level, peak_g)")
            db.executemany("INSERT INTO events VALUES (?, 'SHOCK', 'WARN', ?)", [(1, 2.2), (3, 5.2), (5, 5.2)])
        detail = self.fetch("trips/" + ident + "/detail", "shipper")
        self.assertEqual(detail["risks"], [{"kind": "SHOCK", "level": "WARN", "id": 3, "count": 3, "peak_g": 5.2}])

    def test_receipt_competition_and_evidence(self):
        ident = "TR-" + uuid4().hex
        base = "trips/" + ident + "/"
        ref = {"trip_id": ident}
        start = dict(ref, receiver_id="receiver_a", scenario="manual", thresholds={},
                     shipment={"instrument": "示波器", "task": "TASK-1"})
        self.fetch("control/start", "receiver_a", start, 400)
        self.fetch("control/start", "shipper", start)
        immediate_detail = self.fetch(base + "detail", "shipper")
        self.assertIsNotNone(immediate_detail["latest"])
        conflict = self.fetch("control/start", "shipper", dict(start, shipment={"task": "other"}), 409)
        self.assertEqual(conflict.get("code"), "trip_id_conflict")
        self.assertEqual(self.fetch("trips", "receiver_a")["trips"][0]["shipment"], start["shipment"])
        self.fetch("control/grant", "receiver_a", ref, 400)
        self.fetch("control/grant", "receiver_a", dict(ref, request_ms=1, risk_ms=None), 409)
        self.wait(lambda: (self.fetch(base + "detail", "receiver_a")["latest"] or {}).get("phase") == "ARMED")
        self.fetch("control/press_button", "shipper", ref)
        pending = self.wait(lambda: self.fetch(base + "detail", "receiver_a")["request_ms"])

        def vote(action):
            fields = dict(ref, request_ms=pending)
            if action == "grant":
                fields["risk_ms"] = None
            return self.fetch("control/" + action, "receiver_a", fields, status=None)["ok"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(vote, ["grant", "reject"]), [True, False])
        self.fetch(base + "evidence", "receiver_a", status=404)
        self.fetch("control/end", "shipper", ref)
        detail = self.fetch(base + "detail", "receiver_a")
        self.assertIsNone(detail["request_ms"])
        self.assertEqual(detail["grant_until_ms"], -1)
        self.fetch(base + "window?end=60001", "shipper", status=400)
        window = self.fetch(base + "window", "shipper")
        self.assertEqual(len(window["events"]), 4)
        self.assertEqual(self.fetch(base + "event?id=2", "shipper")["event"]["kind"], "SIGN_REQUEST")
        self.assertEqual(self.fetch(base + "summary", "receiver_a")["peak_g"], 1)
        preview = self.fetch(base + "preview", "receiver_a")
        self.assertTrue(preview["ready"])
        self.assertEqual(preview["points"][0][1], 1)
        self.fetch(base + "preview", "visitor", status=403)
        self.fetch(base + "compare", "receiver_a", {}, 403)
        self.assertEqual(self.fetch(base + "compare", "shipper", {})["trial"], window["events"])
        self.fetch(base + "evidence", "visitor", status=403)
        self.assertTrue(self.fetch(base + "evidence", "receiver_a").startswith(b"PK"))
        self.fetch("trips?lab=1", "receiver_a", status=403)
        self.assertEqual(self.fetch("trips?lab=1", "shipper")["total"], 0)

    def test_corrupted_shipment_json_isolated_as_unreadable_and_bad_settings_503(self):
        # 正常行程与损坏 shipment_json 行程共存于同一页，不应导致整页 503
        good_id = "TR-" + "c1" * 16
        bad_ship_id = "TR-" + "c2" * 16
        bad_cfg_id = "TR-" + "c3" * 16
        data_dir = self.app.state.data_dir
        for tid in (good_id, bad_ship_id, bad_cfg_id):
            self.fetch("control/start", "shipper", {
                "trip_id": tid, "receiver_id": "receiver_a", "scenario": "manual",
                "thresholds": {}, "shipment": {"instrument": "示波器", "task": "T1"},
            })
            self.fetch("control/end", "shipper", {"trip_id": tid})
            self.wait(lambda tid=tid: (trip_path(data_dir, tid).parent / "evidence.zip").is_file())

        with closing(sqlite3.connect(trip_path(data_dir, bad_ship_id))) as db, db:
            db.execute("UPDATE trip SET shipment_json='{corrupted'")
        with closing(sqlite3.connect(trip_path(data_dir, bad_cfg_id))) as db, db:
            db.execute("UPDATE trip SET settings_json='{corrupted'")

        # 发运人可看到完整列表，损坏 shipment_json 的记录被隔离为 UNREADABLE
        listing = self.fetch("trips", "shipper")
        by_id = {row["id"]: row for row in listing["trips"]}
        self.assertEqual(by_id[good_id]["status"], "COMPLETED")
        self.assertEqual(by_id[bad_ship_id]["status"], "UNREADABLE")
        self.assertTrue(by_id[bad_ship_id].get("error"))
        # 收货人看不到无法证明归属的 UNREADABLE 记录
        recv_listing = self.fetch("trips", "receiver_a")
        recv_ids = {row["id"] for row in recv_listing["trips"]}
        self.assertIn(good_id, recv_ids)
        self.assertNotIn(bad_ship_id, recv_ids)

        # 损坏 settings_json 时 summary/compare 必须返回 503（而非误报 400）
        self.fetch(f"trips/{bad_cfg_id}/summary", "shipper", status=503)
        self.fetch(f"trips/{bad_cfg_id}/compare", "shipper", {}, status=503)
        # 客户端非法查询参数仍返回 400
        self.fetch(f"trips/{good_id}/compare", "shipper", {"shock_g": 0.5}, status=400)
        self.fetch(f"trips/{good_id}/window?start=100&end=50", "shipper", status=400)

    def test_login_rate_limit_concurrency_content_type_and_cookie_symmetry(self):
        import asyncio
        from http.cookiejar import CookieJar
        from urllib.error import HTTPError
        from urllib.request import HTTPCookieProcessor, Request, build_opener
        from blackbox.web import LoginGuard

        # 1. Content-Type 大小写无关（Application/JSON; charset=utf-8）与对称 delete_cookie
        client = build_opener(HTTPCookieProcessor(CookieJar()))
        req = Request(
            f"http://127.0.0.1:{self.port}/api/session",
            data=json.dumps({"actor": "shipper", "password": self.passwords["shipper"]}).encode(),
            headers={"Content-Type": "Application/JSON; charset=utf-8"},
            method="POST",
        )
        with client.open(req) as resp:
            self.assertEqual(resp.status, 200)
            set_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=strict", set_cookie.lower().replace("samesite=strict", "SameSite=strict"))
            self.assertIn("Path=/", set_cookie)

        del_req = Request(
            f"http://127.0.0.1:{self.port}/api/session",
            data=b"{}",
            headers={"Content-Type": "APPLICATION/JSON"},
            method="DELETE",
        )
        with client.open(del_req) as resp:
            self.assertEqual(resp.status, 200)
            del_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("httponly", del_cookie.lower())
            self.assertIn("samesite=strict", del_cookie.lower())
            self.assertIn("path=/", del_cookie.lower())

        # HTTPS scope 下 DELETE /api/session 也必须带 Secure 属性
        async def https_delete_cookie():
            captured = []

            async def recv():
                return {"type": "http.request", "body": b"{}", "more_body": False}

            async def send(msg):
                if msg["type"] == "http.response.start":
                    captured.extend(msg.get("headers", []))

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "DELETE", "scheme": "https", "path": "/api/session", "raw_path": b"/api/session",
                "query_string": b"", "client": ("127.0.0.1", 12345), "server": ("example.com", 443),
                "headers": [(b"content-type", b"application/json")],
            }
            await self.app(scope, recv, send)
            return [v.decode() for k, v in captured if k.lower() == b"set-cookie"]

        https_cookies = asyncio.run(https_delete_cookie())
        self.assertTrue(any("secure" in c.lower() and "httponly" in c.lower() for c in https_cookies), https_cookies)

        # 2. LoginGuard 并发上限（2）与单来源 10 次/60s 失败限流 + 内存有界淘汰
        g = LoginGuard(max_concurrent=2, max_failures=3, window_s=60.0, max_sources=3)
        self.assertIsNone(g.try_enter("10.0.0.1", now=100.0))
        self.assertIsNone(g.try_enter("10.0.0.2", now=100.0))
        self.assertEqual(g.try_enter("10.0.0.3", now=100.0), 1)
        g.leave("10.0.0.1", success=False, now=100.0)
        g.leave("10.0.0.2", success=False, now=100.0)
        for t in (101.0, 102.0):
            self.assertIsNone(g.try_enter("10.0.0.1", now=t))
            g.leave("10.0.0.1", success=False, now=t)
        retry_after = g.try_enter("10.0.0.1", now=103.0)
        self.assertIsNotNone(retry_after)
        self.assertGreaterEqual(retry_after, 57)
        # 超过 max_sources=3 时淘汰旧来源
        for ip in ("10.0.0.4", "10.0.0.5", "10.0.0.6"):
            self.assertIsNone(g.try_enter(ip, now=104.0))
            g.leave(ip, success=False, now=104.0)
        self.assertLessEqual(len(g._failures), 3)

        # 3. 端到端 HTTP 限流：伪造 X-Forwarded-For 无法绕过基于 client.host 的限流
        self.app.state.login_guard = LoginGuard(max_concurrent=2, max_failures=3, window_s=60.0)
        try:
            for i in range(3):
                bad = Request(
                    f"http://127.0.0.1:{self.port}/api/session",
                    data=json.dumps({"actor": "shipper", "password": "wrong"}).encode(),
                    headers={"Content-Type": "application/json", "X-Forwarded-For": f"198.51.100.{i + 1}"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    client.open(bad)
                self.assertEqual(ctx.exception.code, 401)
            blocked = Request(
                f"http://127.0.0.1:{self.port}/api/session",
                data=json.dumps({"actor": "shipper", "password": self.passwords["shipper"]}).encode(),
                headers={"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.9"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx:
                client.open(blocked)
            self.assertEqual(ctx.exception.code, 429)
            self.assertTrue(int(ctx.exception.headers.get("Retry-After", "0")) >= 1)
        finally:
            self.app.state.login_guard = LoginGuard()
