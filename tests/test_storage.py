from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from blackbox.engine import Frame, Settings, TripMonitor
from blackbox.evidence import SCHEMA
from blackbox.storage import (
    Record, TripWriter, list_trips, open_readonly, own_data_dir, read_trip, recover_interrupted, scenario_from_trip, trip_path,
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

    def test_writer_terminates_futures_when_archive_raises(self):
        # 归档里的 Matplotlib 渲染异常不在旧捕获列表内；漏掉会永久占住活跃行程。
        trip_id, path = self.new_path()
        with patch("blackbox.storage.archive_trip", side_effect=RuntimeError("渲染失败")):
            writer = TripWriter(path, trip_id, Settings(), "manual")
            writer.ready.result(timeout=5)
            writer.finish(True)
            writer.thread.join(timeout=5)
        self.assertFalse(writer.thread.is_alive())
        self.assertTrue(writer.finished.done())
        self.assertIsInstance(writer.finished.exception(), RuntimeError)

    def test_writer_terminates_futures_when_batch_write_raises(self):
        trip_id, path = self.new_path()
        writer = TripWriter(path, trip_id, Settings(), "manual", commit_window_ms=500)
        monitor = TripMonitor(Settings())
        reply = Future()
        with patch.object(TripWriter, "write_batch", side_effect=RuntimeError("提交失败")):
            try:
                writer.ready.result(timeout=5)
                writer.record(Record(monitor.feed_update(Frame(0, (1, 0, 0))), None, None, False, -1),
                              (reply, {"ok": True}))
            finally:
                writer.finish(False)
                writer.thread.join(timeout=5)
        self.assertFalse(writer.thread.is_alive())
        self.assertIsInstance(writer.finished.exception(), RuntimeError)
        self.assertFalse(reply.result(timeout=1)["ok"])

    def test_recovery_skips_history_that_is_already_settled(self):
        trip_id, path = self.new_path()
        writer = TripWriter(path, trip_id, Settings(), "manual")
        writer.ready.result(timeout=5)
        writer.finish(False)
        writer.thread.join(timeout=5)
        # 已标为中断且没有写盘失败侧车：不应再被写打开。库损坏后仍能启动即为证据。
        path.write_bytes(b"SQLite file damaged")
        recover_interrupted(self.data_dir)
        self.assertEqual(list_trips(self.data_dir)[0]["status"], "UNREADABLE")

    def test_recovery_clears_failure_sidecar_after_sync(self):
        trip_id, path = self.new_path()
        writer = TripWriter(path, trip_id, Settings(), "manual")
        writer.ready.result(timeout=5)
        writer.finish(False)
        writer.thread.join(timeout=5)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE trip SET status='RUNNING'")
        failure = path.with_suffix(".error")
        failure.write_text("写盘失败", encoding="utf-8")
        recover_interrupted(self.data_dir)
        self.assertFalse(failure.exists())
        with closing(open_readonly(path)) as db:
            self.assertEqual(read_trip(db)["status"], "INTERRUPTED")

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

    def test_finished_history_reuses_reads_and_detects_changes(self):
        trip_id, path = self.new_path()
        writer = TripWriter(path, trip_id, Settings(), "manual")
        writer.ready.result(timeout=5)
        writer.finish(False)
        writer.thread.join(timeout=5)
        cache = {}
        with patch("blackbox.storage.open_readonly", wraps=open_readonly) as opening:
            self.assertEqual(list_trips(self.data_dir, cache)[0]["status"], "INTERRUPTED")
            list_trips(self.data_dir, cache)
            opening.reset_mock()
            list_trips(self.data_dir, cache)
            opening.assert_not_called()
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE trip SET name='新名称'")
            self.assertEqual(list_trips(self.data_dir, cache)[0]["name"], "新名称")
        path.unlink()
        self.assertEqual(list_trips(self.data_dir, cache), [])
        self.assertFalse(cache)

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

    def test_data_dir_allows_only_one_writer(self):
        with own_data_dir(self.data_dir):
            with self.assertRaisesRegex(RuntimeError, "已有采集进程"), own_data_dir(self.data_dir):
                self.fail("另一个写端不应取得同一目录的锁")
        with own_data_dir(self.data_dir):
            pass

    def test_experimental_window_flushes_at_25_frames_event_and_shutdown(self):
        trip_id, path = self.new_path()
        batches = []
        original = TripWriter.write_batch

        def observe(writer, db, batch):
            original(writer, db, batch)
            batches.append([r.update.sample[0] for r, _ in batch])

        with patch.object(TripWriter, "write_batch", observe):
            writer = TripWriter(path, trip_id, Settings(), "manual", commit_window_ms=500)
            monitor = TripMonitor(Settings())
            try:
                writer.ready.result(timeout=5)
                for t in range(29):
                    accel = (2, 0, 0) if t == 26 else (1, 0, 0)
                    update = monitor.feed_update(Frame(t, accel))
                    writer.record(Record(update, None, None, False, -1))
            finally:
                writer.finish(False)
                writer.thread.join(timeout=5)
        self.assertEqual(writer.finished.result(timeout=1), "INTERRUPTED")
        self.assertEqual(batches, [list(range(25)), [25, 26], [27, 28]])

    def test_failed_batch_preserves_committed_peak_and_reports_interruption(self):
        for marker in (False, True):
            with self.subTest(error_marker=marker), own_data_dir(self.data_dir):
                trip_id, path = self.new_path()
                writer = TripWriter(path, trip_id, Settings(), "manual")
                monitor = TripMonitor(Settings())

                def update_at(t_ms, peak):
                    return monitor.feed_update(Frame(t_ms, (peak, 0, 0)))

                def submit(update):
                    reply = Future()
                    writer.record(Record(update, None, None, False, -1), (reply, {"ok": True}))
                    return reply.result(timeout=5)

                try:
                    writer.ready.result(timeout=5)
                    self.assertTrue(submit(update_at(0, 2.0))["ok"])
                    self.assertTrue(submit(update_at(20, 2.2))["ok"])
                    if marker:
                        with closing(sqlite3.connect(path)) as db, db:
                            db.execute('''
                                CREATE TRIGGER block_end BEFORE UPDATE OF status ON trip
                                BEGIN SELECT RAISE(ABORT, '注入状态写入失败'); END
                            ''')
                    update = update_at(40, 2.4)
                    invalid_peak = dict(update.updated_events[0], peak_ms=999)
                    self.assertFalse(submit(replace(update, updated_events=(invalid_peak,)))["ok"])
                    with self.assertRaises(sqlite3.IntegrityError):
                        writer.finished.result(timeout=5)
                finally:
                    writer.finish(False)
                    writer.thread.join(timeout=5)

                with closing(open_readonly(path)) as db:
                    self.assertEqual(read_trip(db)["last_t_ms"], 20)
                    rows = db.execute("SELECT t_ms FROM samples ORDER BY t_ms").fetchall()
                    self.assertEqual([row[0] for row in rows], [0, 20])
                    self.assertEqual(tuple(db.execute("SELECT id, peak_g, peak_ms FROM events").fetchone()),
                                     (1, 2.2, 20))
                    self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
                trip = next(trip for trip in list_trips(self.data_dir) if trip["id"] == trip_id)
                self.assertEqual(trip["status"], "INTERRUPTED")
                self.assertTrue(trip["error"])
                self.assertEqual(path.with_suffix(".error").exists(), marker)
