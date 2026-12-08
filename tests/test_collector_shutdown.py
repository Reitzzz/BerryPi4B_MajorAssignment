from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from blackbox.collector import Collector, install_stop_handlers
from blackbox.control import Command, Rejected


class CollectorShutdownTest(unittest.TestCase):
    def test_shutdown_replies_to_queued_commands_and_rejects_new_commands(self):
        with TemporaryDirectory(prefix="bb-stop-") as directory, patch("blackbox.collector.REQUEST_TIMEOUT", 2):
            collector = Collector(Path(directory))
            command = Command("set_lid", "shipper", None, lid_open=True)
            with ThreadPoolExecutor(max_workers=2) as executor:
                requests = [executor.submit(collector.submit, command) for _ in range(2)]
                deadline = monotonic() + 1
                while collector.commands.qsize() < len(requests) and monotonic() < deadline:
                    sleep(0.005)
                self.assertEqual(collector.commands.qsize(), len(requests))
                collector.stop.set()
                collector.run()
                for response in requests:
                    self.assertEqual(response.result(timeout=0.2), {"ok": False, "message": "采集进程已停止"})
                self.assertEqual(collector.commands.qsize(), 0)
                with self.assertRaisesRegex(Rejected, "采集进程已停止"):
                    collector.submit(command)
                self.assertFalse(collector.lid_open)

    def test_both_signals_only_set_stop_and_are_restored(self):
        with TemporaryDirectory(prefix="bb-signal-") as directory:
            collector = Collector(Path(directory))
            original = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
            with ExitStack() as resources:
                install_stop_handlers(collector, resources)
                self.assertFalse(collector.stop.is_set())
                # 清理期再按 Ctrl+C 也只能置位，不得打断尾批落盘。
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                self.assertTrue(collector.stop.is_set())
            self.assertEqual({signum: signal.getsignal(signum) for signum in original}, original)
