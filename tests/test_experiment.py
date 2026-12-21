from concurrent.futures import Future
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from blackbox.collector import Collector
from blackbox.control import decode_request, Rejected
from blackbox.monitoring import from_database
from blackbox.storage import list_trips, open_readonly, settings_from_trip, read_trip, trip_path


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.collector = Collector(self.root)
        self.addCleanup(self.collector.run)
        self.addCleanup(self.collector.stop.set)
        self.trip = "TR-" + uuid4().hex
        self.now = 1000
        self.advance(200)

    def advance(self, ms):
        for _ in range(ms // 20):
            self.now += 20
            self.collector.tick(self.now / 1000)

    def submit(self, action, actor="shipper", **fields):
        command = decode_request({"token": actor, "action": action, "trip_id": self.trip, **fields},
                                 SimpleNamespace(identify=lambda token: token))
        reply = Future()
        self.collector.commands.put_nowait((command, reply))
        self.advance(20)
        return reply

    def start(self, scenario):
        reply = self.submit("start", receiver_id="receiver_a", thresholds={}, scenario=scenario)
        self.collector.active.writer.ready.result(timeout=5)
        self.advance(20)
        self.assertTrue(reply.result(timeout=1)["ok"])

    def test_isolated_stimuli_reach_storage(self):
        self.start("experiment")
        self.advance(600)
        self.assertFalse(self.submit("grant", "receiver_a", request_ms=0, risk_ms=None).result()["ok"])
        self.assertFalse(self.submit("set_lid", open=True).result()["ok"])
        for stimulus in ["shock", "tilt", "warm", "open", "temperature_lost", "lid_lost"]:
            reply = self.submit("inject", stimulus=stimulus)
            self.assertTrue(reply.result(timeout=3)["ok"])
        self.advance(1200)
        self.assertEqual(self.collector.active.progress()["sensors"]["lid"]["state"], "missing")
        self.advance(1000)
        writer = self.collector.active.writer
        end = self.submit("end")
        writer.finished.result(timeout=10)
        self.advance(20)
        self.assertTrue(end.result(timeout=1)["archive_ready"])
        path = trip_path(self.root / "experiments", self.trip)
        self.assertTrue((path.parent / "evidence.zip").is_file())
        self.assertEqual(list_trips(self.root), [])
        with closing(open_readonly(path)) as db:
            self.assertEqual(read_trip(db)["scenario"], "experiment")
            self.assertEqual([r[0] for r in db.execute("SELECT kind FROM events ORDER BY id")],
                             ["SHOCK", "TILT", "SHOCK_TILT"])
            self.assertEqual(len(from_database(db, settings_from_trip(read_trip(db))).gaps["lid"]), 1)
            latest = db.execute("SELECT detail_json FROM diagnostics ORDER BY t_ms DESC LIMIT 1").fetchone()
            self.assertEqual(json.loads(latest[0])["stimulus"]["kind"], "lid_lost")
        self.assertFalse(self.submit("start", receiver_id="receiver_a", thresholds={}, scenario="manual").result()["ok"])

    def test_role_and_mode_restrictions(self):
        for actor in ["receiver_a", "visitor"]:
            with self.assertRaises(Rejected):
                self.submit("inject", actor, stimulus="open")
        with self.assertRaises(Rejected):
            self.submit("inject", stimulus="bad")
        self.start("manual")
        self.assertFalse(self.submit("inject", stimulus="open").result()["ok"])
        self.trip = "TR-" + uuid4().hex
        self.assertFalse(self.submit("inject", stimulus="open").result()["ok"])
