import sqlite3
import unittest

from blackbox.engine import Frame, Settings, evaluate
from blackbox.evidence import write_replay
from blackbox.inputs import DEMO_SCENARIO
from blackbox.replay import inspect_event, rejudge, sampling, window


class ReplayTests(unittest.TestCase):
    def stored(self, frames):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        monitor, samples = evaluate(frames, Settings())
        write_replay(db, "demo", "synthetic", monitor, samples)
        db.execute("PRAGMA query_only=ON")
        return db

    def test_bounded_query_and_parent_frames(self):
        db = self.stored(DEMO_SCENARIO.frames())
        view = window(db, 9980, 10000)
        self.assertEqual([s["t_ms"] for s in view["samples"]], [9980, 10000])
        self.assertEqual(view["previous_temperature"]["t_ms"], 9000)
        self.assertEqual([e["id"] for e in view["events"]], [2, 3])
        result = inspect_event(db, 3)
        self.assertEqual([p["frames"][0]["t_ms"] for p in result["parents"]], [6000, 10000])
        with self.assertRaises(ValueError):
            inspect_event(db, 999)
        for start, end in [(-1, 10), (12, 11), (0, 60001)]:
            with self.assertRaises(ValueError):
                window(db, start, end)

    def test_tilt_progress_does_not_restart_at_window_edge(self):
        db = self.stored(DEMO_SCENARIO.frames())
        self.assertEqual(window(db, 9000, 10000)["tilt_progress_ms"][-2:], [1980, 2000])
        self.assertEqual(window(db, 10000, 10000)["tilt_progress_ms"], [2000])
        self.assertEqual(window(db, 0, 10000)["tilt_progress_ms"][-2:], [1980, 2000])
        angled = (0.866, 0, 0.5)
        db = self.stored([Frame(t, (0, 0, 1), lid_open=False) for t in range(0, 1000, 20)] +
                         [Frame(1000, angled), Frame(1020), Frame(1040, angled), Frame(1160, angled)])
        self.assertEqual(window(db, 1020, 1160)["tilt_progress_ms"], [0, 40, 0])
        db = self.stored([Frame(t, (0, 0, 1), lid_open=False) for t in range(0, 980, 20)] +
                         [Frame(t, angled, lid_open=False) for t in range(980, 3090, 99)] +
                         [Frame(3090, lid_open=False)])
        self.assertEqual(window(db, 0, 3090)["tilt_progress_ms"][-1], 2000)
        self.assertEqual(window(db, 3090, 3090)["tilt_progress_ms"], [2000])

    def test_late_peak(self):
        db = self.stored([Frame(0, (0, 0, 2)), Frame(20, (0, 0, 3))])
        result = inspect_event(db, 1)
        self.assertEqual([s["total_g"] for s in result["event"]["frames"]], [2, 3])

    def test_rejudge_preserves_sources_and_recomputes_ids(self):
        db = self.stored(DEMO_SCENARIO.frames())
        comparison = rejudge(db, {"shock_g": 2.3})
        self.assertEqual(comparison["original"][2]["kind"], "SHOCK_TILT")
        self.assertEqual([e["kind"] for e in comparison["trial"]],
                         ["TILT", "OPEN_UNAUTH", "TEMP_RISE", "OPEN_TEMP", "CLOSE"])
        event = comparison["trial"][3]
        self.assertEqual((event["parent1"], event["parent2"]), (2, 3))
        self.assertEqual(rejudge(db, {})["trial"], comparison["original"])
        for params in ({"shock_g": 1.5}, {"receiver_id": "visitor"}, {"rise_c": float("nan")}):
            with self.assertRaises(ValueError):
                rejudge(db, params)

    def test_split_windows_do_not_resample_a_partial_second(self):
        db = self.stored(DEMO_SCENARIO.frames())
        whole = sampling(db, 6000, 6999, 0)["one_hz"]
        parts = sampling(db, 6000, 6019, 0)["one_hz"] + sampling(db, 6020, 6999, 0)["one_hz"]
        self.assertEqual(whole, [(6000, 2.2)])
        self.assertEqual(parts, whole)
        db = self.stored([Frame(500), Frame(600, (0, 0, 1))])
        self.assertEqual(sampling(db, 501, 700)["one_hz"], [])

    def test_peak_loss_depends_on_offset(self):
        db = self.stored(DEMO_SCENARIO.frames())
        result = sampling(db, 0, 24000)
        self.assertEqual(max(g for t, g in result["one_hz"]), 1)
        self.assertIn((6000, 2.2), result["raw"])
        self.assertIn((6000, 2.2), result["envelope"])
        self.assertIn((6000, 2.2), sampling(db, 0, 24000, 0)["one_hz"])
        with self.assertRaises(ValueError):
            sampling(db, 0, 24000, 1000)
        for bad_start, bad_end in [(-1, 100), (200, 100), (0, 60001)]:
            with self.assertRaises(ValueError):
                sampling(db, bad_start, bad_end)

    def test_sampling_executes_only_minimal_sql_queries(self):
        db = self.stored(DEMO_SCENARIO.frames())
        sqls = []
        db.set_trace_callback(sqls.append)
        try:
            res = sampling(db, 0, 24000)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(sqls), 2, sqls)
        self.assertTrue(all("events" not in q.lower() and "trip" not in q.lower() for q in sqls), sqls)
        self.assertIn((6000, 2.2), res["raw"])
