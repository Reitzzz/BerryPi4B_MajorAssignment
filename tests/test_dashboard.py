from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from streamlit.testing.v1 import AppTest

from blackbox.engine import Settings
from blackbox.storage import TripWriter, own_data_dir, trip_path


class DashboardHistoryTest(unittest.TestCase):
    @patch("blackbox.dashboard.request", return_value={"ok": True, "mode": "simulator", "lid_closed": True})
    def test_unreadable_history_keeps_start_and_live_controls_available(self, request):
        with TemporaryDirectory(prefix="bb-view-") as directory:
            data_dir = Path(directory)
            broken_id = f"TR-{uuid4().hex}"
            broken_path = trip_path(data_dir, broken_id)
            broken_path.parent.mkdir(parents=True)
            broken_path.write_bytes(b"SQLite file damaged")
            app = AppTest.from_string(f"""
from pathlib import Path
from types import SimpleNamespace
from blackbox.dashboard import status_view

status_view(Path({str(data_dir)!r}), SimpleNamespace(identify=lambda _: "shipper"), "unit-test-session")
""").run()
            self.assertFalse(app.exception)
            self.assertIn("开始运输", [button.label for button in app.button])
            self.assertIn("无法读取", app.selectbox[-1].options[0])
            self.assertIn("无法读取行程数据库", app.error[0].value)

            trip_id = f"TR-{uuid4().hex}"
            with own_data_dir(data_dir):
                with patch("blackbox.storage.scenario_name", return_value="新的手动仿真标题"):
                    writer = TripWriter(trip_path(data_dir, trip_id), trip_id, Settings(), "manual")
                    writer.ready.result(timeout=5)
                try:
                    app.run()
                    self.assertFalse(app.exception)
                    self.assertIn("模拟开盖", [button.label for button in app.button])
                    self.assertIn("无法读取行程数据库", app.error[0].value)
                finally:
                    writer.finish(False)
                    writer.thread.join(timeout=5)

            app.session_state["history_to_select"] = trip_id
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(app.selectbox[-1].value, trip_id)
            self.assertFalse(app.error)


class DashboardStartTest(unittest.TestCase):
    def setUp(self):
        endpoint = patch("blackbox.dashboard.request")
        self.request = endpoint.start()
        self.addCleanup(endpoint.stop)
        self.app = AppTest.from_string("""
from pathlib import Path
from blackbox.dashboard import new_trip

new_trip(Path("."), "unit-test-session")
""").run()
        self.assertFalse(self.app.exception)

    def start(self):
        self.app.button[1].click().run()
        self.assertFalse(self.app.exception)
        return self.request.call_args.kwargs["trip_id"]

    def test_start_reuses_id_only_for_an_uncertain_matching_request(self):
        self.request.side_effect = [
            TimeoutError(),
            {"ok": False, "outcome_unknown": True, "message": "未确认"},
            {"ok": False, "message": "明确拒绝"},
            TimeoutError(),
        ]
        first = self.start()
        self.assertEqual(self.start(), first)

        self.app.selectbox[1].select("demo")
        changed = self.start()
        self.assertNotEqual(changed, first)
        self.assertNotEqual(self.start(), changed)

    def test_terminal_receipt_exposes_the_old_trip_and_releases_its_id(self):
        self.request.side_effect = [TimeoutError(), {"ok": True, "status": "INTERRUPTED"}, TimeoutError()]
        original = self.start()
        self.assertEqual(self.start(), original)
        self.assertEqual(self.app.session_state["history_to_select"], original)
        self.assertIn("记录中断", self.app.session_state["command_message"][1])
        self.assertNotEqual(self.start(), original)
