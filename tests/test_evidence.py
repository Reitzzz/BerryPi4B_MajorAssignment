from contextlib import closing
import sqlite3
import unittest

from blackbox.engine import Frame, Settings, evaluate
from blackbox.evidence import verify_replay, write_replay


class ReplayTest(unittest.TestCase):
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
