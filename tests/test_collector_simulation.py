from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

from blackbox.collector import Collector, SimulatedOutput
from blackbox.control import Command
from blackbox.engine import Settings
from blackbox.storage import open_readonly, own_data_dir, trip_path


class CollectorSimulationTest(unittest.TestCase):
    def test_fixed_replay_groups_stimuli_in_persisted_frames(self):
        with TemporaryDirectory(prefix="bb-demo-") as directory:
            data_dir = Path(directory)
            collector = Collector(data_dir)
            trip_id = f"TR-{uuid4().hex}"
            path = trip_path(data_dir, trip_id)
            with own_data_dir(data_dir), patch.object(collector.output, "set") as output:
                try:
                    for offset in range(0, 140, 20):
                        collector.tick(100 + offset / 1000)
                    start_reply = Future()
                    start = Command("start", "shipper", trip_id, Settings(), "demo")
                    collector.commands.put_nowait((start, start_reply))
                    collector.tick(100.14)
                    writer = collector.active.writer
                    writer.ready.result(timeout=5)
                    timeout = monotonic() + 8
                    for offset in range(20, 24_021, 20):
                        while writer.queue.qsize() >= 100:
                            self.assertLess(monotonic(), timeout, "采样队列未被写端消费")
                            sleep(0.002)
                        collector.tick(100.14 + offset / 1000)
                    self.assertTrue(start_reply.result(timeout=1)["ok"])
                    writer.finish(False)
                    writer.finished.result(timeout=5)
                    self.assertTrue(any(call.args[0] == "RED_FLASH" and call.args[1] is not None
                                        for call in output.call_args_list))
                finally:
                    collector.stop.set()
                    collector.run()

            with closing(open_readonly(path)) as db:
                events = [row[0] for row in db.execute("SELECT kind FROM events ORDER BY id")]
                self.assertEqual(events, ["SHOCK", "TILT", "SHOCK_TILT", "OPEN_UNAUTH", "TEMP_RISE",
                                          "OPEN_TEMP", "CLOSE"])
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_buzzer_replaces_its_deadline_and_ignores_stale_callback(self):
        output = SimulatedOutput()
        with (patch("blackbox.collector.monotonic", return_value=100),
              patch("blackbox.collector.Timer") as timer,
              self.assertLogs("blackbox.collector", level="INFO") as logs):
            output.set("RED_FLASH", 103)
            output.set("RED_FLASH", 103)
            self.assertEqual(timer.call_count, 1)
            output.set("RED_FLASH", 104)
            self.assertEqual(timer.call_count, 2)
            timer.return_value.cancel.assert_called_once()
            output.silence(103)
            self.assertEqual(output.deadline, 104)
            output.silence(104)
            self.assertIsNone(output.deadline)
        self.assertEqual(sum("模拟蜂鸣器 静音" in entry for entry in logs.output), 1)
