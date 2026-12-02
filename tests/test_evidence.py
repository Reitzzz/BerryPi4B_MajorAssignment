from contextlib import closing
import sqlite3
import unittest

from blackbox.engine import Frame, Settings, TripMonitor, evaluate
from blackbox.inputs import DEMO_SCENARIO
from blackbox.evidence import timeline_series, verify_replay, write_replay


class ReplayTest(unittest.TestCase):
    def test_latest_valid_temperature_uses_sparse_index(self):
        monitor, rows = evaluate([Frame(0), Frame(20, temp_c=21), Frame(40)], Settings())
        query = "SELECT t_ms, temp_c FROM samples WHERE temp_c IS NOT NULL ORDER BY t_ms DESC LIMIT 1"
        with closing(sqlite3.connect(":memory:")) as db:
            write_replay(db, "温度", "test", monitor, rows)
            self.assertIn("samples_valid_temp", str(db.execute("EXPLAIN QUERY PLAN " + query).fetchall()))
            self.assertEqual(db.execute(query).fetchone(), (20, 21))
            db.execute("DROP INDEX samples_valid_temp")
            self.assertEqual(db.execute(query).fetchone(), (20, 21))
            db.execute("UPDATE samples SET temp_c=NULL")
            self.assertIsNone(db.execute(query).fetchone())

    def test_streamed_replay_checks_lengths_samples_and_revised_events(self):
        frames = [Frame(0, (2, 0, 0)), Frame(20, (3, 0, 0))]
        settings = Settings()
        monitor, samples = evaluate(frames, settings)
        with closing(sqlite3.connect(":memory:")) as db:
            write_replay(db, "test", "synthetic", monitor, samples)
            verify_replay(db, iter(frames), settings)
            for altered in (frames[:1], frames + [Frame(40)], [frames[0], Frame(20)]):
                with self.assertRaises(ValueError):
                    verify_replay(db, iter(altered), settings)
            db.execute("UPDATE events SET peak_g=1")
            with self.assertRaisesRegex(ValueError, "事件"):
                verify_replay(db, iter(frames), settings)


class LiveEventsTest(unittest.TestCase):
    def test_live_deltas_reconstruct_offline_history_including_peak_and_parents(self):
        settings = Settings()
        frames = list(DEMO_SCENARIO.frames())
        frames += [Frame(25_000, (2, 0, 0)), Frame(25_020, (4, 0, 0))]
        history, samples = evaluate(frames, settings)
        live = TripMonitor(settings, retain_events=False)
        persisted = {}
        for frame, expected in zip(frames, samples, strict=True):
            update = live.feed_update(frame)
            self.assertEqual(update.sample, expected)
            for event in (*update.new_events, *update.updated_events):
                persisted[event["id"]] = event
            self.assertFalse(live.events)
        self.assertEqual(list(persisted.values()), history.events)
        self.assertTrue(any(e["parent2"] for e in history.events))
        self.assertEqual(history.events[-1]["peak_g"], 4)


class TimelineTest(unittest.TestCase):
    def test_bucket_preserves_short_extrema_gaps_and_switch_edges(self):
        frames = [Frame(t, (v, 0, 0) if v is not None else None, lid_open=t == 2)
                  for t, v in enumerate((1, -4, 6, 2, None, 1, 1, 1))]
        monitor, samples = evaluate(frames, Settings())
        with closing(sqlite3.connect(":memory:")) as db:
            write_replay(db, "plot", "test", monitor, samples)
            analog, switches = timeline_series(db, pixels=1)
        self.assertEqual(analog[0], [(0, 1), (1, -4), (2, 6), (3, 2), (4, None), (5, 1), (7, 1)])
        self.assertEqual(switches[0], [(0, 0), (2, 1), (3, 0), (7, 0)])
