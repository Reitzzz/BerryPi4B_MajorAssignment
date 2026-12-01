from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from blackbox.launch import main, stop_child


class LaunchTest(unittest.TestCase):
    def test_starts_same_interpreter_and_data_dir_then_stops_on_child_exit(self):
        collector = Mock()
        collector.poll.return_value = 1
        dashboard = Mock()
        dashboard.poll.return_value = None
        argv = ["launch", "--data-dir", "data", "--mode", "hardware", "--hardware-config",
                "config/hardware.example.json", "--host", "0.0.0.0", "--port", "8765"]
        with (patch("sys.argv", argv), patch("blackbox.launch.os", SimpleNamespace(name="posix", environ={})),
              patch("blackbox.launch.signal.signal"), patch("blackbox.launch.subprocess.Popen", side_effect=[collector, dashboard]) as popen,
              redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error):
            main()
        self.assertEqual(error.exception.code, 1)
        collector_args, dashboard_args = [call.args[0] for call in popen.call_args_list]
        self.assertEqual(collector_args[0], dashboard_args[0])
        self.assertIn("blackbox.collector", collector_args)
        self.assertIn(str(Path("config/hardware.example.json").resolve()), collector_args)
        environment = popen.call_args_list[1].kwargs["env"]
        self.assertEqual(environment["BLACKBOX_DATA_DIR"], str(Path("data").resolve()))
        self.assertIn("0.0.0.0", dashboard_args)
        dashboard.terminate.assert_called_once()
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
