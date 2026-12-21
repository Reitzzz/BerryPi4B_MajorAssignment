from concurrent.futures import Future
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from blackbox.collector import Collector
from blackbox.control import Command, Rejected, decode_request
from blackbox.engine import Decision, Settings, evaluate
from blackbox.hardware import HardwareInput, TemperatureWorker
from blackbox.inputs import read_frames
from blackbox.storage import archive_trip, open_readonly, read_trip, trip_path


class HardwareCollectorTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="bb-hardware-")
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.worker = TemperatureWorker(lambda: 22)
        self.lid, self.button = False, False
        self.imu = Mock()
        self.imu.read.return_value = (0, 0, 1)
        gpio = SimpleNamespace(read=lambda: (self.lid, self.button), read_lid=lambda: self.lid)
        inputs = HardwareInput(self.imu, gpio, self.worker)
        self.output = Mock()
        hardware = SimpleNamespace(input=inputs, output=self.output, metadata={"accel_range_g": 8})
        self.collector = Collector(self.data_dir, hardware)
        self.addCleanup(self.shutdown)
        self.now = 100.0
        for _ in range(10):
            self.tick()

    def shutdown(self):
        self.output.set.side_effect = None
        self.collector.stop.set()
        self.collector.run()

    def tick(self):
        self.now = round(self.now + 0.02, 6)
        self.collector.tick(self.now)

    def command(self, action, actor="shipper", **kwargs):
        reply = Future()
        trip_id = self.collector.active.trip_id if self.collector.active is not None else None
        command = Command(action, actor, kwargs.pop("trip_id", trip_id), **kwargs)
        self.collector.commands.put_nowait((command, reply))
        self.tick()
        return reply

    def start(self):
        trip_id = f"TR-{uuid4().hex}"
        reply = self.command("start", trip_id=trip_id, settings=Settings(), scenario="hardware")
        self.collector.active.writer.ready.result(timeout=5)
        for _ in range(8):
            self.tick()
        self.assertTrue(reply.result(timeout=1)["ok"])
        return trip_id

    def test_self_check_reads_idle_inputs_without_consuming_active_samples(self):
        accounts = SimpleNamespace(identify=lambda token: token)
        self.assertEqual(decode_request({"action": "self_check", "token": "shipper"}, accounts).action,
                         "self_check")
        with self.assertRaises(Rejected):
            decode_request({"action": "self_check", "token": "visitor"}, accounts)
        self.worker.publish(22.5, self.now)
        self.imu.read.side_effect = OSError("I2C")
        result = self.command("self_check").result()
        self.assertEqual(result["errors"], {"imu_error": "I2C"})
        self.assertEqual(result["temp_c"], 22.5)
        self.assertTrue(result["lid_closed"])
        self.imu.read.side_effect = None
        trip_id = self.start()
        self.worker.publish(23, self.now)
        self.assertFalse(self.command("self_check").result()["ok"])
        result = self.command("status").result()["monitoring"]
        self.assertEqual(result["trip_id"], trip_id)
        self.assertEqual(result["sensors"]["temperature"]["state"], "online")
        self.assertEqual(result["baseline_samples"], 1)
        self.assertGreater(result["reference_samples"], 0)
        self.assertNotIn("monitoring", self.command("status", "visitor").result())

    def test_idle_check_reports_expired_reading(self):
        self.worker.publish(22, self.now - 2)
        result = self.command("self_check").result()
        self.assertIsNone(result["temp_c"])
        self.assertIn("超过", result["errors"]["temperature_error"])

    def test_status_stops_showing_permit_during_archive(self):
        self.start()
        self.button = True
        for _ in range(8):
            self.tick()
        decision = Decision("grant", self.collector.active.monitor.request_ms)
        self.assertTrue(self.command("grant", "receiver_a", decision=decision).result(timeout=3)["ok"])
        self.assertGreater(self.command("status").result()["monitoring"]["grant_remaining_ms"], 0)
        started, release = Event(), Event()

        def hold_archive(*args, **kwargs):
            started.set()
            release.wait(5)

        with patch("blackbox.storage.archive_trip", side_effect=hold_archive):
            writer = self.collector.active.writer
            self.command("end")
            try:
                self.assertTrue(started.wait(3))
                self.assertNotIn("monitoring", self.command("status").result())
            finally:
                release.set()
                writer.finished.result(timeout=5)

    def test_idle_only_reads_lid_and_start_samples_imu_in_same_tick(self):
        self.imu.read.assert_not_called()
        for _ in range(50):
            self.tick()
        self.imu.read.assert_not_called()
        self.command("start", trip_id=f"TR-{uuid4().hex}", settings=Settings(), scenario="hardware")
        self.imu.read.assert_called_once()
        self.assertEqual(self.collector.active.monitor.last_t, 0)

    def test_modes_and_readonly_status_are_checked_by_backend(self):
        self.assertEqual(self.command("status", "visitor").result()["mode"], "hardware")
        for action in ("press_button", "set_lid"):
            self.assertFalse(self.command(action, lid_open=True).result()["ok"])
        self.assertFalse(self.command("inject", stimulus="tilt").result()["ok"])
        for scenario in ("manual", "demo", "experiment"):
            response = self.command("start", trip_id=f"TR-{uuid4().hex}", settings=Settings(), scenario=scenario)
            self.assertFalse(response.result(timeout=1)["ok"])
        simulator = Collector(self.data_dir)
        self.addCleanup(lambda: (simulator.stop.set(), simulator.run()))
        with self.assertRaisesRegex(Rejected, "模式不符"):
            simulator.start(Command("start", "shipper", f"TR-{uuid4().hex}", Settings(), "hardware"), Future(), 0)
        accounts = SimpleNamespace(identify=lambda token: token if token == "visitor" else None)
        self.assertEqual(decode_request({"action": "status", "token": "visitor"}, accounts).actor, "visitor")
        with self.assertRaisesRegex(Rejected, "登录"):
            decode_request({"action": "status", "token": "unknown"}, accounts)

    def test_status_requires_both_confirmed_and_candidate_closed(self):
        for value in (None, False, True):
            for candidate in (None, False, True):
                with self.subTest(value=value, candidate=candidate):
                    self.collector.preflight.value = value
                    self.collector.preflight.candidate = candidate
                    reply = Future()
                    self.collector.handle_command(Command("status", "visitor", None), reply, self.now)
                    self.assertEqual(reply.result()["lid_closed"], (value, candidate) == (False, False))

    def test_new_trip_drops_idle_temperature_diagnostics_even_with_racing_completion(self):
        for racing in (False, True):
            with self.subTest(racing=racing):
                for i in range(60):
                    self.worker.publish(21, self.now - 60 + i)
                sample = self.collector.sample
                first = True

                def collect(*args):
                    nonlocal first
                    if first and racing:
                        self.worker.publish(22.5, args[1] + 0.005)
                    first = False
                    sample(*args)

                with patch.object(self.collector, "sample", side_effect=collect):
                    trip_id = self.start()
                writer = self.collector.active.writer
                ended = self.command("end")
                writer.finished.result(timeout=10)
                self.tick()
                self.assertTrue(ended.result()["ok"])
                with closing(open_readonly(trip_path(self.data_dir, trip_id))) as db:
                    diagnostics = [json.loads(row[0]) for row in db.execute("SELECT detail_json FROM diagnostics")]
                self.assertEqual(len(diagnostics), int(racing))
                if racing:
                    self.assertEqual(diagnostics[0]["temperature_overwritten"], 0)
                    self.assertNotIn("temperature_error", diagnostics[0])

    def test_repeated_start_keeps_current_temperature_slot(self):
        self.start()
        active = self.collector.active
        self.worker.publish(23, self.now)
        self.worker.publish(24, self.now)
        reply = Future()
        self.collector.start(active.command, reply, self.now)
        self.assertEqual(self.worker.take(self.now, active.started_at)[0], 24)
        self.collector.check_writer(active)
        self.assertTrue(reply.result()["ok"])

    def test_missing_lid_cannot_start(self):
        self.lid = None
        for _ in range(55):
            self.tick()
        reply = self.command("start", trip_id=f"TR-{uuid4().hex}", settings=Settings(), scenario="hardware")
        self.assertFalse(reply.result()["ok"])
        self.assertIsNone(self.collector.active)

    def test_hardware_trip_archive_and_csv_replay_keep_authorization_and_diagnostics(self):
        trip_id = self.start()
        self.worker.publish(21, self.now)
        self.worker.publish(22, self.now)
        self.tick()
        # 箱上按钮只记录请求；访客拒绝，指定收货人授权，真实开盖消耗许可。
        self.button = True
        for _ in range(8):
            self.tick()
        decision = Decision("grant", self.collector.active.monitor.request_ms)
        denied = self.command("grant", "visitor", decision=decision)
        self.assertFalse(denied.result(timeout=3)["ok"])
        granted = self.command("grant", "receiver_a", decision=decision)
        self.assertTrue(granted.result(timeout=3)["ok"])
        self.lid = True
        for _ in range(8):
            self.tick()
        writer = self.collector.active.writer
        ended = self.command("end")
        writer.finished.result(timeout=10)
        self.tick()
        self.assertTrue(ended.result()["archive_ready"])
        path = trip_path(self.data_dir, trip_id)
        with closing(open_readonly(path)) as db:
            trip = read_trip(db)
            self.assertEqual((trip["source"], trip["scenario"]), ("hardware", "hardware"))
            self.assertEqual(json.loads(trip["hardware_json"]), {"accel_range_g": 8})
            diagnostic = json.loads(db.execute("SELECT detail_json FROM diagnostics").fetchone()[0])
            self.assertEqual(diagnostic["temperature_overwritten"], 1)
            events = [row[0] for row in db.execute("SELECT kind FROM events ORDER BY id")]
            self.assertEqual(events, ["SIGN_REQUEST", "GRANT_DENIED", "GRANT", "OPEN_OK"])
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        with ZipFile(path.parent / "evidence.zip") as archive:
            self.assertIn("temperature_delay_ms", archive.read("diagnostics.csv").decode("utf-8-sig"))
            report = archive.read("report.md").decode("utf-8")
            self.assertIn("hardware / 传感器实测", report)
            self.assertIn("receiver_a", report)
            replay = self.data_dir / "replay.csv"
            replay.write_bytes(archive.read("samples.csv"))
        monitor, _ = evaluate(list(read_frames(replay)), Settings(request_ttl_ms=300_000))
        self.assertEqual([event["kind"] for event in monitor.events], events)

    def pending_grant(self, trip_id):
        self.button = True
        for _ in range(8):
            self.tick()
        return Command("grant", "receiver_a", trip_id,
                       decision=Decision("grant", self.collector.active.monitor.request_ms))

    def test_same_millisecond_keeps_command_and_temperature_for_next_frame(self):
        trip_id = self.start()
        grant = Future()
        self.collector.commands.put_nowait((self.pending_grant(trip_id), grant))
        self.worker.publish(23, self.now)
        self.collector.tick(self.now)
        self.assertFalse(grant.done())
        self.assertIsNotNone(self.worker.pending)
        self.tick()
        self.assertTrue(grant.result(timeout=3)["ok"])
        self.assertIsNone(self.worker.pending)

    def test_output_failure_still_commits_interrupted_trip(self):
        trip_id = self.start()
        writer = self.collector.active.writer
        self.output.set.side_effect = OSError("GPIO write failed")
        # 使用正式 run 清理路径，而不是测试内手动完成写端。
        with (patch("blackbox.collector.monotonic", return_value=self.now + 0.02),
              self.assertLogs("blackbox.collector", level="ERROR"), self.assertRaises(OSError)):
            self.collector.run()
        writer.thread.join(timeout=5)
        self.assertFalse(writer.thread.is_alive())
        with closing(open_readonly(trip_path(self.data_dir, trip_id))) as db:
            self.assertEqual(read_trip(db)["status"], "INTERRUPTED")
            self.assertIn("GPIO write failed", read_trip(db)["error"])

    def test_grant_receipt_is_completed_when_temperature_fails_before_enqueue(self):
        trip_id = self.start()
        reply = Future()
        self.collector.commands.put_nowait((self.pending_grant(trip_id), reply))
        self.worker.failure = ValueError("temperature worker crashed")
        with (patch("blackbox.collector.monotonic", return_value=self.now + 0.02),
              patch.object(self.collector.stop, "wait", side_effect=lambda _: self.collector.stop.set()),
              self.assertRaisesRegex(RuntimeError, "温度采集线程")):
            self.collector.run()
        self.assertTrue(reply.done())
        self.assertFalse(reply.result()["ok"])
        self.assertIn("温度采集线程", reply.result()["message"])
        with closing(open_readonly(trip_path(self.data_dir, trip_id))) as db:
            self.assertEqual(read_trip(db)["status"], "INTERRUPTED")
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='GRANT'").fetchone()[0], 0)

    def test_grant_receipt_stays_with_writer_after_enqueue_and_output_failure(self):
        trip_id = self.start()
        reply = Future()
        self.collector.commands.put_nowait((self.pending_grant(trip_id), reply))
        self.output.set.side_effect = OSError("output failed after enqueue")
        with (patch("blackbox.collector.monotonic", return_value=self.now + 0.02),
              self.assertLogs("blackbox.collector", level="ERROR"), self.assertRaises(OSError)):
            self.collector.run()
        self.assertTrue(reply.result(timeout=1)["ok"])
        with closing(open_readonly(trip_path(self.data_dir, trip_id))) as db:
            self.assertEqual(read_trip(db)["status"], "INTERRUPTED")
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='GRANT'").fetchone()[0], 1)

    def test_repeated_end_joins_first_completion_without_retouching_output(self):
        trip_id = self.start()
        active = self.collector.active
        entered, release = Event(), Event()

        def archive(path, *, zip_level):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release archive")
            return archive_trip(path, zip_level=zip_level)

        with patch("blackbox.storage.archive_trip", side_effect=archive):
            try:
                first = self.command("end")
                self.assertTrue(entered.wait(5))
                calls = self.output.set.call_count
                self.output.set.side_effect = RuntimeError("asynchronous output failure")
                repeated = self.command("end")
                self.assertFalse(repeated.done())
                self.assertEqual(self.output.set.call_count, calls)
            finally:
                release.set()
                active.writer.thread.join(timeout=10)
        self.collector.check_writer(active, update_output=False)
        self.assertEqual(first.result(), repeated.result())
        self.assertTrue(first.result()["archive_ready"])
        with closing(open_readonly(trip_path(self.data_dir, trip_id))) as db:
            self.assertEqual(read_trip(db)["status"], "COMPLETED")

    def test_end_output_failure_interrupts_trip_without_double_receipt(self):
        for failure in (OSError("OFF failed"), RuntimeError("output thread failed")):
            with self.subTest(failure=failure):
                self.output.set.side_effect = None
                trip_id = self.start()
                writer = self.collector.active.writer
                self.output.set.side_effect = failure
                ended = self.command("end")
                self.assertFalse(ended.result()["ok"])
                self.assertEqual(writer.finished.result(timeout=5), "INTERRUPTED")
                # 后台输出线程死亡后 self.failure 永久非空，下一次关灯仍会抛；不得因此崩退或占住活跃行程。
                self.tick()
                self.assertIsNone(self.collector.active)
                self.assertFalse(writer.complete)
                self.assertFalse((trip_path(self.data_dir, trip_id).parent / "evidence.zip").exists())


class HardwareDashboardTest(unittest.TestCase):
    def test_hardware_form_has_no_simulator_actions(self):
        from streamlit.testing.v1 import AppTest
        app = AppTest.from_string("""
from pathlib import Path
from blackbox.dashboard import new_trip
new_trip(Path('.'), 'test-session', 'hardware')
""").run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox[1].options, ["传感器实测"])
        self.assertNotIn("模拟合盖", [button.label for button in app.button])
        with patch("blackbox.dashboard.request", return_value={"ok": False, "message": "箱盖尚未确认闭合"}) as request:
            app.button[0].click().run()
            self.assertEqual(request.call_args.kwargs["scenario"], "hardware")
            self.assertEqual(app.session_state["command_message"], (False, "箱盖尚未确认闭合"))
