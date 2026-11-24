from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from streamlit.testing.v1 import AppTest

from blackbox.engine import Settings
from blackbox.storage import TripWriter, own_data_dir, trip_path


class DashboardHistoryTest(unittest.TestCase):
    def test_unreadable_history_keeps_start_and_live_controls_available(self):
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
                writer = TripWriter(trip_path(data_dir, trip_id), trip_id, Settings(), "manual")
                try:
                    writer.ready.result(timeout=5)
                    app.run()
                    self.assertFalse(app.exception)
                    self.assertIn("模拟开盖", [button.label for button in app.button])
                    self.assertIn("无法读取行程数据库", app.error[0].value)
                finally:
                    writer.finish(False)
                    writer.thread.join(timeout=5)
