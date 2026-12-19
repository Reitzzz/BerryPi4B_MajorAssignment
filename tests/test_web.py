from http.client import HTTPConnection
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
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

    def test_sidecar_revokes_visible_request_and_permit(self):
        ident = "TR-" + uuid4().hex
        path = trip_path(self.app.state.data_dir, ident)
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trip(id, name, settings_json, status, request_ms, sign_requested, grant_until_ms)")
            db.execute("INSERT INTO trip VALUES (?, 'x', '{}', 'RUNNING', 300, 1, 6000)", (ident,))
            db.execute("CREATE TABLE samples(t_ms, phase)")
            db.execute("INSERT INTO samples VALUES(400, 'AUTHORIZED')")
            db.execute("CREATE TABLE events(kind, level, peak_g)")
        path.with_suffix(".error").write_text("interrupted", encoding="utf-8")
        detail = self.fetch("trips/" + ident + "/detail", "shipper")
        self.assertEqual(detail["latest"]["phase"], "AUTHORIZED")
        for row in (detail, self.fetch("trips", "shipper")["trips"][0]):
            self.assertEqual(row["status"], "INTERRUPTED")
            self.assertIsNone(row["request_ms"])
            self.assertFalse(row["sign_requested"])
            self.assertEqual(row["grant_until_ms"], -1)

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
