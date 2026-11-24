from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from blackbox.engine import Settings
from blackbox.evidence import SCHEMA
from blackbox.storage import TripWriter, list_trips, own_data_dir, recover_interrupted, trip_path


class TripStorageTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="bb-store-")
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)

    def new_path(self):
        trip_id = f"TR-{uuid4().hex}"
        return trip_id, trip_path(self.data_dir, trip_id)

    def test_unreadable_history_does_not_block_recovery(self):
        bad_id, bad_path = self.new_path()
        bad_path.parent.mkdir(parents=True)
        bad_path.write_bytes(b"SQLite file damaged")
        missing_id, missing_path = self.new_path()
        missing_path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(missing_path)) as db, db:
            db.execute("CREATE TABLE other (id INTEGER)")

        live_id, live_path = self.new_path()
        with own_data_dir(self.data_dir):
            writer = TripWriter(live_path, live_id, Settings(), "manual")
            writer.ready.result(timeout=5)
            writer.finish(False)
            writer.thread.join(timeout=5)
            # 只有未完成的状态留在库里，等价于采集进程重启时可见的行程。
            with closing(sqlite3.connect(live_path)) as db, db:
                db.execute("UPDATE trip SET status='RUNNING'")
            recover_interrupted(self.data_dir)

        trips = {trip["id"]: trip for trip in list_trips(self.data_dir)}
        for trip_id in (bad_id, missing_id):
            self.assertEqual(trips[trip_id]["status"], "UNREADABLE")
            self.assertTrue(trips[trip_id]["error"])
        self.assertEqual(trips[live_id]["status"], "INTERRUPTED")
        self.assertIsNone(trips[live_id]["ended_utc"])
        self.assertEqual(bad_path.read_bytes(), b"SQLite file damaged")

    def test_history_accepts_untimed_legacy_replay(self):
        for replayed_utc in (None, "2026-11-23T12:00:00+00:00"):
            trip_id, path = self.new_path()
            path.parent.mkdir(parents=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO trip (id, name, source, replayed_utc) VALUES (?, ?, ?, ?)",
                           (trip_id, "回放", "synthetic", replayed_utc))
        trips = list_trips(self.data_dir)
        self.assertEqual([trip["replayed_utc"] for trip in trips], ["2026-11-23T12:00:00+00:00", None])
