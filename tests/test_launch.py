from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import signal
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from blackbox.launch import main, stop_child


class LaunchTest(unittest.TestCase):
    def test_invalid_port_and_hardware_pairing_do_not_spawn(self):
        for options in (["--port", "0"], ["--port", "65536"], ["--mode", "hardware"],
                        ["--hardware-config", "config/hardware.example.json"]):
            with (self.subTest(options=options), patch("sys.argv", ["launch", *options]),
                  patch("blackbox.launch.os", SimpleNamespace(name="posix", environ={})),
                  patch("blackbox.launch.signal.signal"), patch("blackbox.launch.subprocess.Popen") as popen,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error):
                main()
            self.assertEqual(error.exception.code, 2)
            popen.assert_not_called()

    def test_signals_during_spawn_run_and_cleanup_wait_for_every_child(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            for phase in ("collector_spawn", "web_spawn", "running"):
                with self.subTest(signum=signum, phase=phase):
                    children = [Mock(), Mock()]
                    handlers = {signal.SIGTERM: signal.SIG_DFL, signal.SIGINT: signal.default_int_handler}
                    original = handlers.copy()
                    spawned = []

                    def register(number, handler):
                        previous, handlers[number] = handlers[number], handler
                        return previous

                    def stop():
                        handlers[signum](signum, None)

                    def spawn(*args, **kwargs):
                        child = children[len(spawned)]
                        spawned.append(child)
                        if phase == ("collector_spawn" if len(spawned) == 1 else "web_spawn"):
                            stop()
                        return child

                    for child in children:
                        child.poll.return_value = None
                        # 清理期间再次送达信号，仍须走完 wait 并收尾另一子进程。
                        child.wait.side_effect = lambda **kwargs: stop()
                    with (patch("sys.argv", ["launch"]),
                          patch("blackbox.launch.os", SimpleNamespace(name="posix", environ={})),
                          patch("blackbox.launch.signal.signal", side_effect=register),
                          patch("blackbox.launch.subprocess.Popen", side_effect=spawn),
                          patch("blackbox.launch.sleep", side_effect=lambda _: stop())):
                        try:
                            main()
                        except KeyboardInterrupt:
                            self.fail("停止信号打断了子进程登记或清理")
                    self.assertEqual(len(spawned), 1 if phase == "collector_spawn" else 2)
                    for child in spawned:
                        child.terminate.assert_called_once()
                        child.wait.assert_called_once_with(timeout=30)
                        child.kill.assert_not_called()
                    self.assertEqual(handlers, original)

    def test_web_exit_stops_collector(self):
        collector, web = Mock(), Mock()
        collector.poll.return_value, web.poll.return_value = None, 1
        with (patch("sys.argv", ["launch"]),
              patch("blackbox.launch.os", SimpleNamespace(name="posix", environ={})),
              patch("blackbox.launch.signal.signal"),
              patch("blackbox.launch.subprocess.Popen", side_effect=[collector, web]),
              redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error):
            main()
        self.assertEqual(error.exception.code, 1)
        collector.terminate.assert_called_once()
        collector.wait.assert_called_once_with(timeout=30)
        web.terminate.assert_not_called()

    def test_starts_same_interpreter_and_data_dir_then_stops_on_child_exit(self):
        collector = Mock()
        collector.poll.return_value = 1
        web = Mock()
        web.poll.return_value = None
        argv = ["launch", "--data-dir", "data", "--mode", "hardware", "--hardware-config",
                "config/hardware.example.json", "--host", "0.0.0.0", "--port", "8765", "--zip-level", "3", "--commit-window-ms", "500"]
        with (patch("sys.argv", argv), patch("blackbox.launch.os", SimpleNamespace(name="posix", environ={})),
              patch("blackbox.launch.signal.signal"), patch("blackbox.launch.subprocess.Popen", side_effect=[collector, web]) as popen,
              redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error):
            main()
        self.assertEqual(error.exception.code, 1)
        collector_args, web_args = [call.args[0] for call in popen.call_args_list]
        self.assertEqual(collector_args[0], web_args[0])
        self.assertEqual(collector_args[collector_args.index("--zip-level") + 1], "3")
        self.assertEqual(collector_args[collector_args.index("--commit-window-ms") + 1], "500")
        self.assertIn("blackbox.collector", collector_args)
        self.assertIn(str(Path("config/hardware.example.json").resolve()), collector_args)
        self.assertIn("blackbox.web", web_args)
        self.assertEqual(web_args[web_args.index("--data-dir") + 1], str(Path("data").resolve()))
        self.assertEqual(web_args[web_args.index("--host") + 1], "0.0.0.0")
        self.assertEqual(web_args[web_args.index("--port") + 1], "8765")
        web.terminate.assert_called_once()
        collector.terminate.assert_not_called()

    def test_kills_only_child_that_exceeds_shutdown_timeout(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("collector", 30), 1]
        with self.assertLogs("blackbox.launch", level="ERROR"):
            stop_child(child)
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_args_list[0].kwargs, {"timeout": 30})
