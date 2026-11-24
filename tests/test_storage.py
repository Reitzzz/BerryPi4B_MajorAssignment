from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from blackbox.engine import Settings
from blackbox.evidence import SCHEMA
from blackbox.storage import (
    TripWriter, list_trips, open_readonly, own_data_dir, read_trip, recover_interrupted, scenario_from_trip, trip_path,
)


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

    def test_mode_is_stored_independently_of_name(self):
        trip_id, path = self.new_path()
        with own_data_dir(self.data_dir), patch("blackbox.storage.scenario_name", return_value="任意展示文案"):
            writer = TripWriter(path, trip_id, Settings(), "manual")
            writer.ready.result(timeout=5)
            writer.finish(False)
            writer.thread.join(timeout=5)

        with closing(open_readonly(path)) as db:
            trip = read_trip(db)
            self.assertEqual(trip["name"], "任意展示文案")
            self.assertEqual(trip["scenario"], "manual")

    def test_legacy_simulation_modes_follow_names_saved_by_the_old_writer(self):
        trip_id, path = self.new_path()
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA)
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO trip (id, name, source) VALUES (?, ?, ?)",
                       (trip_id, "固定行程回放", "simulator"))
        with closing(open_readonly(path)) as db, patch("blackbox.storage.scenario_name", return_value="新名称"):
            self.assertEqual(scenario_from_trip(read_trip(db)), "demo")

    def test_failed_create_and_leftover_staging_allow_same_trip_retry(self):
        trip_id, path = self.new_path()
        def fail_after_schema(writer, db):
            db.executescript(SCHEMA)
            raise sqlite3.OperationalError("注入建库失败")

        with own_data_dir(self.data_dir):
            with patch.object(TripWriter, "create", autospec=True, side_effect=fail_after_schema):
                failed = TripWriter(path, trip_id, Settings(), "manual")
                with self.assertRaisesRegex(sqlite3.OperationalError, "注入建库失败"):
                    failed.finished.result(timeout=5)
                failed.thread.join(timeout=5)
            self.assertFalse(path.exists())
            self.assertEqual(list(path.parent.glob('*.starting*')), [])

            staging = path.with_suffix(".starting")
            with closing(sqlite3.connect(staging)) as db, db:
                db.executescript(SCHEMA)
            for suffix in ("-wal", "-shm", "-journal"):
                staging.with_name(staging.name + suffix).write_bytes(b"incomplete SQLite sidecar")

            retried = TripWriter(path, trip_id, Settings(), "manual")
            try:
                retried.ready.result(timeout=5)
            finally:
                retried.finish(False)
                retried.thread.join(timeout=5)

        with closing(open_readonly(path)) as db:
            self.assertEqual(read_trip(db)["id"], trip_id)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(list(path.parent.glob("*.starting*")), [])

    def test_retry_cannot_replace_a_published_database(self):
        trip_id, path = self.new_path()
        with own_data_dir(self.data_dir):
            writer = TripWriter(path, trip_id, Settings(), "manual")
            try:
                writer.ready.result(timeout=5)
            finally:
                writer.finish(False)
                writer.thread.join(timeout=5)
            duplicate = TripWriter(path, trip_id, Settings(), "demo")
            with self.assertRaises(FileExistsError):
                duplicate.finished.result(timeout=5)
            duplicate.thread.join(timeout=5)

        with closing(open_readonly(path)) as db:
            self.assertEqual(scenario_from_trip(read_trip(db)), "manual")
