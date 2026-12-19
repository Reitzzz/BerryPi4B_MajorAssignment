import sqlite3
import unittest

from blackbox.engine import Settings, evaluate
from blackbox.evidence import render_report, write_replay
from blackbox.inputs import DEMO_SCENARIO
from blackbox.monitoring import Monitoring, from_database


class MonitoringTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.metrics = Monitoring(self.cfg, keep_gaps=True)

    def test_demo_report_and_legacy_database(self):
        monitor, samples = evaluate(DEMO_SCENARIO.frames(), self.cfg)
        trip_id = write_replay(self.db, "demo", "synthetic", monitor, samples)
        result = from_database(self.db, self.cfg).summary()
        self.assertEqual(result["duration_ms"], 24000)
        self.assertEqual(result["peak_g"], 2.2)
        self.assertEqual(result["tilt_ms"], 4000)
        self.assertEqual(result["max_rise_c"], 2.5)
        self.assertEqual(result["rise_ms"], 4000)
        self.assertAlmostEqual(result["excess_c_min"], 2 / 60)
        for sensor in result["sensors"].values():
            self.assertEqual(sensor["coverage"], 1)
        report = render_report(self.db, trip_id, "demo", "synthetic", self.cfg)
        self.assertIn("0.0333 °C·min", report)
        self.assertIn("温度 | 100.00%", report)

    def test_no_false_temperature_drop_and_dynamic_acceleration(self):
        m = self.metrics
        m.observe(20, 1, 60, 25, 3, 0, 0, {})
        self.assertIsNone(m.summary()["sensors"]["imu"]["coverage"])
        m.observe(60, 2.2, None, None, None, 0, 0, {})
        m.observe(90, 1, 0, None, None, 0, 0, {})
        self.assertEqual(m.tilt_ms, 40)
        for sensor in m.summary()["sensors"].values():
            self.assertEqual(sensor["state"], "online")
            self.assertEqual(sensor["coverage"], 1)
        m.observe(1000, None, None, None, None, None, None, {"temperature_error": "CRC"})
        self.assertEqual(m.summary()["sensors"]["temperature"]["state"], "invalid")
        m.observe(3020, 1, 0, None, None, 0, 0, {})
        self.assertEqual(m.summary()["sensors"]["temperature"]["state"], "missing")
        self.assertEqual(m.rise_ms, 980)
        m.observe(3110, 1, 0, 22, 0, 0, 0, {})
        self.assertEqual(m.gaps["temperature"], [(1000, 3110)])
        self.assertEqual(m.summary()["sensors"]["temperature"]["state"], "online")

    def test_irregular_timing_and_first_sample_wait(self):
        m = self.metrics
        m.observe(10, 1, 60, None, None, 0, 0, {})
        m.observe(111, None, None, None, None, None, None, {})
        states = m.summary()["sensors"]
        self.assertEqual(states["imu"]["state"], "stale")
        self.assertEqual(states["temperature"]["state"], "waiting")
        m.observe(1600, 1, 0, None, None, 0, 0, {})
        self.assertEqual(m.summary()["sensors"]["temperature"]["state"], "stale")
        m.observe(1810, 1, 0, 23, None, 1, 0, {})
        self.assertEqual(m.gaps["imu"], [(110, 1600), (1700, 1810)])
        self.assertEqual(m.gaps["lid"], [(70, 1600), (1660, 1810)])
        self.assertEqual(m.gaps["temperature"], [(10, 1810)])
        self.assertEqual(m.tilt_ms, 100)
        self.assertAlmostEqual(m.summary()["sensors"]["imu"]["coverage"], 200 / 1800)

    def test_hardware_diagnostics_can_be_rebuilt(self):
        monitor, samples = evaluate(DEMO_SCENARIO.frames(), self.cfg)
        write_replay(self.db, "demo", "synthetic", monitor, samples)
        self.db.execute("CREATE TABLE diagnostics(t_ms INTEGER PRIMARY KEY, detail_json TEXT)")
        self.db.execute("UPDATE samples SET lid_open=NULL, button_pressed=NULL WHERE t_ms=200")
        self.db.execute("""INSERT INTO diagnostics VALUES (200, '{"gpio_error":"failed"}')""")
        rebuilt = from_database(self.db, self.cfg)
        self.assertEqual(rebuilt.gaps["lid"], [(200, 220)])
        self.assertEqual(rebuilt.gaps["button"], [(200, 220)])
        self.assertEqual(rebuilt.gaps["imu"], [])
