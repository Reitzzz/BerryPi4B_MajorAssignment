from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import sqlite3
from contextlib import closing
import unittest
from unittest.mock import patch
from uuid import uuid4

from streamlit.testing.v1 import AppTest

from blackbox.engine import Settings
from blackbox.storage import TripWriter, own_data_dir, trip_path


class DashboardHistoryTest(unittest.TestCase):
    def test_full_script_reruns_share_history_queries_across_sessions(self):
        from blackbox.evidence import SCHEMA

        with TemporaryDirectory() as directory:
            trip_id = f"TR-{uuid4().hex}"
            path = trip_path(Path(directory), trip_id)
            path.parent.mkdir(parents=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO trip(id,name) VALUES(?,?)", (trip_id, "离线"))
            entry = str(Path(__file__).resolve().parents[1] / "blackbox/dashboard.py")
            sessions = [AppTest.from_file(entry) for _ in range(2)]
            actor = SimpleNamespace(identify=lambda token: "shipper")
            with (patch.dict(os.environ, BLACKBOX_DATA_DIR=directory),
                  patch("blackbox.accounts.Accounts.load", return_value=actor),
                  patch("blackbox.control.request", return_value={"ok": False}),
                  patch("sqlite3.connect", wraps=sqlite3.connect) as opens):
                for index, session in enumerate([*sessions, *sessions]):
                    session.run()
                    self.assertFalse(session.exception)
                    self.assertEqual(session.selectbox[-1].value, trip_id)
                    self.assertEqual(opens.call_count, 2 if index == 0 else 0)
                    opens.reset_mock()
                actor.identify = lambda token: "visitor"
                sessions[0].run()
                self.assertFalse(sessions[0].exception)
                self.assertFalse(sessions[0].selectbox)
                opens.assert_not_called()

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


class LiveCurvesTest(unittest.TestCase):
    def test_extrema_window_and_sparse_temperature(self):
        from contextlib import closing
        import sqlite3
        from blackbox.dashboard import live_curves

        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE samples(t_ms INTEGER PRIMARY KEY, total_g, tilt_deg, temp_c)")
            db.executemany("INSERT INTO samples VALUES (?, ?, ?, ?)",
                           ((t, 9 if t == 1001 else 1, None, 22 if t == 31_000 else None)
                            for t in range(0, 31_001, 1)))
            accel, tilt, temp = live_curves(db, 31_000)
        self.assertEqual((accel[0][0], accel[-1][0]), (1000, 31_000))
        self.assertIn((1001, 9), accel)
        self.assertLess(len(accel), 610)
        self.assertEqual(tilt, [])
        self.assertEqual(temp, [(31_000, 22)])

    def test_missing_readings_and_dynamic_frames_break_the_line(self):
        from contextlib import closing
        import sqlite3
        from blackbox.dashboard import live_curves

        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE samples(t_ms INTEGER PRIMARY KEY, total_g, tilt_deg, temp_c)")
            db.executemany("INSERT INTO samples VALUES (?, ?, ?, ?)",
                           ((t, None if t == 31_500 else 1.0, None if t == 31_500 else 0.0, None)
                            for t in (31_000, 31_400, 31_500, 31_600)))
            accel, tilt, _ = live_curves(db, 31_600)
        # 与归档图一致：缺测/动态段插入断点，不跨缺口连线。
        self.assertIn((31_500, None), accel)
        self.assertIn((31_500, None), tilt)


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
