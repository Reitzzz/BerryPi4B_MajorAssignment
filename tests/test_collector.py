from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from concurrent.futures import Future
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from blackbox.accounts import Accounts, ROLES, create_accounts
from blackbox.collector import Collector
from blackbox.control import Command, REQUEST_LIMIT, ControlHandler, request, unix_server
from blackbox.engine import evaluate
from blackbox.inputs import read_frames
from blackbox.storage import open_readonly, read_trip, settings_from_trip, trip_path


class CollectorTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="bb-")
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.passwords = {actor: uuid4().hex for actor in ROLES}
        create_accounts(self.data_dir, self.passwords)
        self.accounts = Accounts.load(self.data_dir)
        self.tokens = {actor: self.accounts.login(actor, password) for actor, password in self.passwords.items()}
        self.collector = Collector(self.data_dir)
        thread = Thread(target=self.collector.run)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.collector.stop.set)
        self.server_path = self.data_dir / "collector.sock"
        if hasattr(socket, "AF_UNIX"):
            server = unix_server(self.server_path, self.accounts, self.collector)
            server_thread = Thread(target=server.serve_forever)
            server_thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server_thread.join)
            self.addCleanup(server.shutdown)

    def command(self, actor, action, **fields):
        token = self.tokens.get(actor)
        if hasattr(socket, "AF_UNIX"):
            return request(self.server_path, token, action, **fields)
        payload = json.dumps({"action": action, "token": token, **fields}).encode() + b"\n"
        return self.raw_command(payload)

    def raw_command(self, payload):
        # 用相同的流处理器解析输入，包括无法由常规请求函数构造的报文。
        client, server = socket.socketpair()
        thread = Thread(target=ControlHandler, args=(server, ("local-test", 0), self))
        with client, server:
            thread.start()
            try:
                client.settimeout(12)
                client.sendall(payload)
                with client.makefile("rb") as stream:
                    return json.loads(stream.readline())
            finally:
                thread.join()

    def start(self, trip_id, actor="shipper"):
        return self.command(actor, "start", trip_id=trip_id, scenario="manual",
                            thresholds={}, receiver_id="receiver_a")

    def state(self, trip_id, condition):
        path = trip_path(self.data_dir, trip_id)
        deadline = monotonic() + 5
        while monotonic() < deadline:
            with closing(open_readonly(path)) as db:
                trip = read_trip(db)
                latest = db.execute("SELECT * FROM samples ORDER BY t_ms DESC LIMIT 1").fetchone()
                if latest is not None and condition(trip, latest):
                    return latest
            sleep(0.02)
        self.fail("采集结果未达到期望状态")

    def check_archive(self, trip_id, expected_events, expected_actors):
        path = trip_path(self.data_dir, trip_id)
        with closing(open_readonly(path)) as db:
            actual_events = [row["kind"] for row in db.execute("SELECT kind FROM events ORDER BY id")]
            self.assertEqual(actual_events, expected_events)
            self.assertEqual(read_trip(db)["status"], "COMPLETED")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            settings = settings_from_trip(read_trip(db))
        with ZipFile(path.parent / "evidence.zip") as archive:
            self.assertIsNone(archive.testzip())
            report = archive.read("report.md").decode("utf-8")
            csv_file = self.data_dir / "replay.csv"
            csv_file.write_bytes(archive.read("samples.csv"))
            frames = list(read_frames(csv_file))
        self.assertEqual([frame.grant_actor for frame in frames if frame.grant_actor], expected_actors)
        for actor in expected_actors:
            self.assertIn(f"| {actor} |", report)
        for event in expected_events:
            self.assertIn(f"| {event} |", report)
        monitor, _ = evaluate(frames, settings)
        self.assertEqual([event["kind"] for event in monitor.events], expected_events)

    def test_button_and_phone_authorization_take_different_paths(self):
        self.assertIsNone(self.accounts.login("receiver_a", "invalid"))
        self.assertIsNone(self.accounts.identify("!" + self.tokens["receiver_a"][1:]))
        trip_id = f"TR-{uuid4().hex}"
        self.assertFalse(self.start(trip_id, "visitor")["ok"])
        self.assertFalse(self.start(trip_id, "anonymous")["ok"])
        self.assertTrue(self.command("shipper", "set_lid", trip_id=None, open=True)["ok"])
        self.assertFalse(self.start(trip_id)["ok"])
        self.assertTrue(self.command("shipper", "set_lid", trip_id=None, open=False)["ok"])
        self.assertTrue(self.start(trip_id)["ok"])
        self.assertTrue(self.start(trip_id)["ok"])
        conflicting = self.command("shipper", "start", trip_id=trip_id, scenario="demo",
                                   thresholds={}, receiver_id="receiver_a")
        self.assertFalse(conflicting["ok"])
        self.state(trip_id, lambda _, row: row["phase"] == "ARMED")
        self.assertTrue(self.command("shipper", "press_button", trip_id=trip_id)["ok"])
        self.state(trip_id, lambda trip, _: trip["sign_requested"])
        self.assertTrue(self.command("shipper", "set_lid", trip_id=trip_id, open=True)["ok"])
        opened = self.state(trip_id, lambda _, row: row["phase"] == "OPEN")
        self.assertEqual(opened["led"], "YELLOW")
        self.assertTrue(self.command("shipper", "end", trip_id=trip_id)["archive_ready"])
        self.check_archive(trip_id, ["SIGN_REQUEST", "OPEN_UNAUTH"], [])
        self.assertEqual(self.start(trip_id), {"ok": True, "status": "COMPLETED", "trip_id": trip_id})

        trip_id = f"TR-{uuid4().hex}"
        self.assertTrue(self.command("shipper", "set_lid", trip_id=None, open=False)["ok"])
        self.assertTrue(self.start(trip_id)["ok"])
        self.state(trip_id, lambda _, row: row["phase"] == "ARMED")
        self.assertTrue(self.command("shipper", "press_button", trip_id=trip_id)["ok"])
        self.state(trip_id, lambda trip, _: trip["sign_requested"])
        pending = self.command("receiver_a", "status")["monitoring"]
        fields = {"trip_id": trip_id, "request_ms": pending["request_ms"], "risk_ms": None}
        self.assertFalse(self.command("visitor", "grant", **fields)["ok"])
        self.assertTrue(self.command("receiver_a", "grant", **fields)["ok"])
        authorized = self.state(trip_id, lambda trip, row: not trip["sign_requested"] and row["phase"] == "AUTHORIZED")
        self.assertEqual(authorized["led"], "BLUE")
        self.assertFalse(self.command("receiver_a", "grant", **fields)["ok"])
        self.assertTrue(self.command("shipper", "set_lid", trip_id=trip_id, open=True)["ok"])
        self.state(trip_id, lambda _, row: row["phase"] == "OPEN_OK")
        self.assertTrue(self.command("shipper", "end", trip_id=trip_id)["archive_ready"])
        self.check_archive(trip_id, ["SIGN_REQUEST", "GRANT_DENIED", "GRANT", "GRANT_DENIED", "OPEN_OK"],
                           ["visitor", "receiver_a", "receiver_a"])

    def test_control_rejects_bad_messages_without_dispatch(self):
        trip_id = f"TR-{uuid4().hex}"
        with patch.object(self.collector, "submit", wraps=self.collector.submit) as dispatch:
            for payload in (b"{invalid}\n", b" " * REQUEST_LIMIT + b"\n"):
                with self.subTest(payload_size=len(payload)):
                    self.assertFalse(self.raw_command(payload)["ok"])
            for value in (1.5, 16.1, float("nan"), float("inf"), True):
                with self.subTest(threshold=value):
                    result = self.command("shipper", "start", trip_id=trip_id, scenario="manual",
                                          receiver_id="receiver_a", thresholds={"shock_g": value})
                    self.assertFalse(result["ok"])
                    self.assertIn("阈值", result["message"])
            result = self.command("shipper", "start", trip_id=trip_id, scenario="manual", thresholds={})
            self.assertFalse(result["ok"])
            self.assertIn("字段", result["message"])
            dispatch.assert_not_called()

    def test_control_timeout_identifies_an_uncertain_receipt(self):
        with patch.object(self.collector, "submit", side_effect=TimeoutError):
            result = self.command("shipper", "set_lid", trip_id=None, open=False)
        self.assertFalse(result["ok"])
        self.assertTrue(result["outcome_unknown"])

    def test_retry_leaves_status_responsive_and_joins_duplicate_request(self):
        trip_id = f"TR-{uuid4().hex}"
        self.assertTrue(self.command("shipper", "set_lid", trip_id=None, open=False)["ok"])
        self.assertTrue(self.start(trip_id)["ok"])
        self.assertTrue(self.command("shipper", "end", trip_id=trip_id)["archive_ready"])
        archive = trip_path(self.data_dir, trip_id).parent / "evidence.zip"
        archive.unlink()
        entered, release = Event(), Event()

        def blocked_archive(path, *, zip_level):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("重试未释放")
            from blackbox.storage import archive_trip
            archive_trip(path, zip_level=zip_level)

        with patch("blackbox.collector.archive_trip", side_effect=blocked_archive) as worker:
            replies = [Future(), Future()]
            try:
                for reply in replies:
                    self.collector.commands.put((Command("end", "shipper", trip_id), reply))
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.command("visitor", "status")["ok"])
                self.assertFalse(any(reply.done() for reply in replies))
            finally:
                release.set()
            for reply in replies:
                self.assertTrue(reply.result(timeout=5)["archive_ready"])
            worker.assert_called_once()
        self.assertTrue(archive.is_file())

    def legacy_replay_trip(self, *, with_row=True):
        # 离线回放库没有 status 列，直接索引 Row 会抛 IndexError 并击穿采集主循环。
        trip_id = f"TR-{uuid4().hex}"
        path = trip_path(self.data_dir, trip_id)
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE trip (id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL,"
                       " settings_json TEXT NOT NULL, replayed_utc TEXT)")
            if with_row:
                db.execute("INSERT INTO trip VALUES (?, ?, ?, ?, ?)",
                           (trip_id, "回放", "synthetic", json.dumps({}), None))
            db.execute("PRAGMA user_version=0")
        return trip_id

    def test_legacy_replay_database_does_not_break_the_loop(self):
        for with_row in (True, False):
            with self.subTest(with_row=with_row):
                result = self.command("shipper", "end", trip_id=self.legacy_replay_trip(with_row=with_row))
                self.assertFalse(result["ok"])
                self.assertTrue(self.command("shipper", "status")["ok"])

    def test_archiving_history_blocks_starting_a_new_trip(self):
        self.collector.archive_retries = {"TR-busy": (Future(), [])}
        self.addCleanup(setattr, self.collector, "archive_retries", {})
        result = self.command("shipper", "start", trip_id=f"TR-{uuid4().hex}", scenario="manual",
                              thresholds={}, receiver_id="receiver_a")
        self.assertFalse(result["ok"])
        self.assertIn("归档", result["message"])

    def test_archive_retry_preserves_completed_trip(self):
        trip_id = f"TR-{uuid4().hex}"
        self.assertTrue(self.command("shipper", "set_lid", trip_id=None, open=False)["ok"])
        self.assertTrue(self.start(trip_id)["ok"])
        self.state(trip_id, lambda _, row: row["phase"] == "ARMED")
        path = trip_path(self.data_dir, trip_id)
        archive = path.parent / "evidence.zip"
        archive.mkdir()
        self.assertFalse(self.command("shipper", "end", trip_id=trip_id)["ok"])
        with closing(open_readonly(path)) as db:
            self.assertEqual(read_trip(db)["status"], "COMPLETED")
        occupied = self.command("shipper", "end", trip_id=trip_id)
        self.assertFalse(occupied["ok"])
        self.assertFalse(occupied.get("archive_ready", False))
        self.assertTrue(archive.is_dir())
        archive.rmdir()
        self.assertTrue(self.command("shipper", "end", trip_id=trip_id)["archive_ready"])
        self.check_archive(trip_id, [], [])

    def test_start_waits_for_first_frame_commit_and_shares_result_across_paths(self):
        from blackbox.engine import Settings
        from blackbox.storage import TripWriter

        # 1. 500 ms 攒批档下，阻塞首帧提交时 start 不得提前返回；释放后首帧已持久化且无需额外 tick
        for window_ms in (100, 500):
            with self.subTest(commit_window_ms=window_ms), TemporaryDirectory(prefix="bb-start-") as td:
                root = Path(td)
                collector = Collector(root, commit_window_ms=window_ms)
                try:
                    for i in range(10):
                        collector.tick(100.0 + i * 0.02)
                    entered, release = Event(), Event()
                    real_write = TripWriter.write_batch

                    def slow_first_write(writer, db, batch):
                        entered.set()
                        self.assertTrue(release.wait(5))
                        return real_write(writer, db, batch)

                    trip_id = f"TR-{uuid4().hex}"
                    first_reply = Future()
                    dup_reply = Future()
                    cmd = Command("start", "shipper", trip_id, Settings(), "manual")
                    with patch.object(TripWriter, "write_batch", slow_first_write):
                        collector.commands.put_nowait((cmd, first_reply))
                        collector.tick(100.20)
                        self.assertTrue(entered.wait(3))
                        # 重复 start 在首帧落盘前订阅同一共享结果
                        collector.commands.put_nowait((cmd, dup_reply))
                        collector.tick(100.22)
                        self.assertFalse(first_reply.done())
                        self.assertFalse(dup_reply.done())
                        release.set()
                        # 不再推进后续 tick，首帧落盘回调应直接完成两个 Future
                        self.assertEqual(first_reply.result(timeout=3),
                                         {"ok": True, "status": "RUNNING", "trip_id": trip_id})
                        self.assertEqual(dup_reply.result(timeout=3),
                                         {"ok": True, "status": "RUNNING", "trip_id": trip_id})
                    with closing(open_readonly(trip_path(root, trip_id))) as db:
                        self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 1)
                    # 首帧已落盘后再次重复 start 应立即得到成功结果
                    late_dup = Future()
                    collector.start(cmd, late_dup, 100.24)
                    self.assertTrue(late_dup.result(timeout=1)["ok"])
                finally:
                    collector.stop.set()
                    collector.run()

        # 2. 首帧事务失败时 start 明确失败且不挂起
        with TemporaryDirectory(prefix="bb-fail-write-") as td:
            collector = Collector(Path(td), commit_window_ms=500)
            try:
                for i in range(10):
                    collector.tick(100.0 + i * 0.02)
                reply = Future()
                cmd = Command("start", "shipper", f"TR-{uuid4().hex}", Settings(), "manual")
                with patch.object(TripWriter, "write_batch", side_effect=RuntimeError("首帧写盘失败")):
                    collector.commands.put_nowait((cmd, reply))
                    collector.tick(100.20)
                    res = reply.result(timeout=3)
                self.assertFalse(res["ok"])
                self.assertIn("首帧写盘失败", res["message"])
            finally:
                collector.stop.set()
                collector.run()

        # 3. 建库 publish 失败（即便早于 tick 0 sample）时 start 明确失败
        with TemporaryDirectory(prefix="bb-fail-pub-") as td:
            collector = Collector(Path(td))
            try:
                for i in range(10):
                    collector.tick(100.0 + i * 0.02)
                reply = Future()
                cmd = Command("start", "shipper", f"TR-{uuid4().hex}", Settings(), "manual")
                with patch.object(TripWriter, "publish", side_effect=OSError("磁盘只读")):
                    collector.commands.put_nowait((cmd, reply))
                    collector.tick(100.20)
                    res = reply.result(timeout=3)
                self.assertFalse(res["ok"])
                self.assertIn("行程创建失败", res["message"])
            finally:
                collector.stop.set()
                collector.run()

        # 4. 首帧采样在入队前抛异常时，start Future 必须释放而非挂起
        with TemporaryDirectory(prefix="bb-fail-sample-") as td:
            collector = Collector(Path(td))
            try:
                for i in range(10):
                    collector.tick(100.0 + i * 0.02)
                reply = Future()
                cmd = Command("start", "shipper", f"TR-{uuid4().hex}", Settings(), "manual")
                with patch("blackbox.engine.TripMonitor.feed_update", side_effect=RuntimeError("首帧计算异常")):
                    collector.commands.put_nowait((cmd, reply))
                    with self.assertRaisesRegex(RuntimeError, "首帧计算异常"):
                        collector.tick(100.20)
                res = reply.result(timeout=1)
                self.assertFalse(res["ok"])
                self.assertIn("采样中断", res["message"])
            finally:
                collector.stop.set()
                collector.run()
