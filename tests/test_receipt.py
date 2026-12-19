from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from blackbox.storage import settings_from_trip, read_trip

from blackbox.engine import Decision, Frame, Settings, TripMonitor, evaluate
from blackbox.evidence import verify_replay, write_csvs, write_replay
from blackbox.inputs import read_frames
from blackbox.replay import rejudge
from blackbox.verify import verify_archive


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings(request_ttl_ms=300000)
        self.monitor = TripMonitor(self.cfg)
        self.frames = []
        self.samples = []
        self.t = 0
        self.advance(160)

    def advance(self, duration, **fields):
        for _ in range(duration // 20):
            self.t += 20
            frame = Frame(self.t, **({"lid_open": False, "button_pressed": False} | fields))
            self.frames.append(frame)
            self.samples.append(self.monitor.feed(frame))

    def request(self):
        self.advance(140, button_pressed=True)
        self.advance(140)
        return self.monitor.request_ms

    def decide(self, request_ms, action="grant", risk=None, **fields):
        self.advance(20, grant_actor="receiver_a", decision=Decision(action, request_ms, risk), **fields)
        return self.monitor.events[-1]["kind"]

    def test_no_request_rejection_retry_and_single_consumption(self):
        self.assertEqual(self.decide(10), "GRANT_DENIED")
        key = self.request()
        self.assertEqual(self.request(), key)
        self.assertEqual(self.decide(key, "reject"), "REJECT")
        new = self.request()
        self.assertNotEqual(key, new)
        self.assertEqual(self.decide(key), "GRANT_DENIED")
        self.assertEqual(self.decide(new), "GRANT")
        self.assertEqual(self.decide(new, "reject"), "GRANT_DENIED")
        self.advance(160, lid_open=True)
        self.assertEqual(self.monitor.events[-1]["kind"], "OPEN_OK")
        self.advance(160)
        self.advance(160, lid_open=True)
        self.assertEqual(self.monitor.events[-1]["kind"], "OPEN_UNAUTH")

    def test_exact_request_deadline_and_loss(self):
        key = self.request()
        self.advance(key + 300000 - self.t - 20)
        self.assertEqual(self.decide(key), "GRANT_DENIED")
        self.assertEqual(self.monitor.events[-2]["kind"], "REQUEST_EXPIRED")
        key = self.request()
        self.advance(1000, lid_open=None)
        self.assertFalse(self.monitor.sign_requested)
        self.advance(160)
        self.assertEqual(self.decide(key), "GRANT_DENIED")

    def test_revised_peak_invalidates_previous_acknowledgement(self):
        key = self.request()
        self.advance(20, accel=(2.2, 0, 0))
        old = self.monitor.risk_ms
        self.assertEqual(self.decide(key, risk=old, accel=(5.2, 0, 0)), "GRANT_DENIED")
        self.assertEqual(self.monitor.risk_ms, self.t)
        self.assertEqual(self.decide(key, risk=self.monitor.risk_ms), "GRANT")

    def test_decision_cannot_replay_as_legacy_grant(self):
        key = self.request()
        self.assertEqual(self.decide(key, accel=(2.2, 0, 0)), "GRANT_DENIED")
        legacy = TripMonitor(Settings())
        with self.assertRaisesRegex(ValueError, "settings_json"):
            for frame in self.frames:
                legacy.feed(frame)

    def test_risk_acknowledgement_and_replay(self):
        key = self.request()
        self.assertEqual(self.decide(key, accel=(2.2, 0, 0)), "GRANT_DENIED")
        risk = self.monitor.risk_ms
        self.advance(20, accel=(0, 0, 1))
        self.assertEqual(self.decide(key, risk=risk, accel=(2.3, 0, 0)), "GRANT_DENIED")
        self.assertEqual(self.decide(key, risk=self.monitor.risk_ms), "GRANT")
        with TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            write_replay(db, "test", "synthetic", self.monitor, self.samples)
            write_csvs(db, Path(directory))
            verify_replay(db, read_frames(Path(directory) / "samples.csv"), self.cfg)
            result = rejudge(db, {})
            self.assertEqual(result["trial"], result["original"])

    def test_original_evidence_package_is_replayable(self):
        source = Path(__file__).resolve().parents[1] / "examples" / "运输黑匣子示例证据.zip"
        with TemporaryDirectory() as directory, ZipFile(source) as archive:
            csv = Path(archive.extract("samples.csv", directory))
            with closing(sqlite3.connect(archive.extract("trip.sqlite", directory))) as db:
                db.row_factory = sqlite3.Row
                verify_replay(db, read_frames(csv), settings_from_trip(read_trip(db)))
                self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0], 1201)
                result = rejudge(db, {})
                self.assertEqual(result["trial"], result["original"])

    def test_signed_demo_sample_verifies_and_replays(self):
        root = Path(__file__).resolve().parents[1] / "examples"
        source = root / "运输黑匣子签名示例证据.zip"
        pub = root / "运输黑匣子签名示例公钥.pub"
        res = verify_archive(source, public_key=pub)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["signature"]["status"], "VALID")
        self.assertEqual(res["members"]["status"], "VALID")
        self.assertEqual(res["event_chain"]["status"], "VALID")
        self.assertEqual(res["event_chain"]["event_count"], 7)
        with TemporaryDirectory() as directory, ZipFile(source) as archive:
            csv = Path(archive.extract("samples.csv", directory))
            with closing(sqlite3.connect(archive.extract("trip.sqlite", directory))) as db:
                db.row_factory = sqlite3.Row
                verify_replay(db, read_frames(csv), settings_from_trip(read_trip(db)))
                self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0], 1201)
                result = rejudge(db, {})
                self.assertEqual(result["trial"], result["original"])

    def test_legacy_replay_keeps_direct_grant(self):
        legacy = TripMonitor(Settings())
        for frame in self.frames:
            legacy.feed(frame)
        self.assertEqual(legacy.feed(Frame(180, lid_open=False, grant_actor="receiver_a"))[-3], "AUTHORIZED")

    def test_no_risk_rejects_non_null_risk_ms_and_requires_actor_for_decision(self):
        # 1. decision 非空但 grant_actor 为空直接报错，且不推进 last_t
        self.request()
        req_ms = self.monitor.request_ms
        self.assertIsNotNone(req_ms)
        prev_t = self.monitor.last_t
        with self.assertRaises(ValueError):
            self.monitor.feed(Frame(prev_t + 20, lid_open=False, grant_actor=None, decision=Decision("grant", req_ms, None)))
        self.assertEqual(self.monitor.last_t, prev_t)

        # 2. 无风险行程携带非空 risk_ms 判为 GRANT_DENIED，不消费请求，允许正确空值重试获批
        self.monitor.feed(Frame(prev_t + 20, lid_open=False, grant_actor="receiver_a", decision=Decision("grant", req_ms, 420)))
        self.assertEqual(self.monitor.events[-1]["kind"], "GRANT_DENIED")
        self.assertEqual(self.monitor.request_ms, req_ms)
        self.assertEqual(self.monitor.grant_end, -1)
        self.monitor.feed(Frame(prev_t + 40, lid_open=False, grant_actor="receiver_a", decision=Decision("grant", req_ms, None)))
        self.assertEqual(self.monitor.events[-1]["kind"], "GRANT")
        self.assertIsNone(self.monitor.request_ms)

    def test_rejudge_cleared_risk_ack_compat_does_not_launder_wrong_ack(self):
        # 构造风险在 200ms 后的行程：先用错误 risk_ms 被拒，再用正确 risk_ms 获批
        self.request()
        req_ms = self.monitor.request_ms
        self.advance(20, accel=(2.2, 0, 0))
        shock_ms = self.t
        self.advance(20, accel=(0, 0, 1))
        self.advance(20, accel=(0, 0, 1), grant_actor="receiver_a", decision=Decision("grant", req_ms, shock_ms - 20))
        denied_t = self.t
        self.advance(20, accel=(0, 0, 1), grant_actor="receiver_a", decision=Decision("grant", req_ms, shock_ms))
        granted_t = self.t
        self.assertEqual(
            [(e["t_ms"], e["kind"]) for e in self.monitor.events],
            [(req_ms, "SIGN_REQUEST"), (shock_ms, "SHOCK"), (denied_t, "GRANT_DENIED"), (granted_t, "GRANT")],
        )
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            write_replay(db, "risk-rejudge", "test", self.monitor, self.samples)
            # 调高冲击阈值至 2.5g 消除冲击：
            # 原错误确认绝不能洗白为 GRANT；原已正确确认冲击的批准保持 GRANT
            comp = rejudge(db, {"shock_g": 2.5})
            self.assertEqual(
                [(e["t_ms"], e["kind"]) for e in comp["trial"]],
                [(req_ms, "SIGN_REQUEST"), (denied_t, "GRANT_DENIED"), (granted_t, "GRANT")],
            )
            # 无阈值变动时严格重放与原事件一致
            self.assertEqual(rejudge(db, {})["trial"], comp["original"])

    def test_rejudge_preserves_grant_and_open_ok_when_shock_peak_revises_after_grant(self):
        # 复现：申请 -> 2.2g 冲击 -> 确认该冲击批准 -> 同次冲击峰值修订至 2.4g -> 合法开盖
        self.request()
        req_ms = self.monitor.request_ms
        self.advance(20, accel=(2.2, 0, 0))
        shock_t = self.t
        # 保持加速度大于 shock_reset_g(1.5g)，使批准发生在该次冲击尚未复位前
        self.advance(20, accel=(1.6, 0, 0), grant_actor="receiver_a", decision=Decision("grant", req_ms, shock_t))
        grant_t = self.t
        # 同次冲击随后出现更高峰值 2.4g，使 events 表中最终 peak_ms > grant_t
        self.advance(20, accel=(2.4, 0, 0))
        peak_t = self.t
        self.advance(20, accel=(0, 0, 1))
        # 开盖并满足去抖确认
        self.advance(140, accel=(0, 0, 1), lid_open=True)
        orig_kinds = [e["kind"] for e in self.monitor.events]
        self.assertEqual(orig_kinds, ["SIGN_REQUEST", "SHOCK", "GRANT", "OPEN_OK"])
        shock_ev = next(e for e in self.monitor.events if e["kind"] == "SHOCK")
        self.assertEqual(shock_ev["peak_ms"], peak_t)
        self.assertGreater(shock_ev["peak_ms"], grant_t)

        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            write_replay(db, "peak-after-grant", "test", self.monitor, self.samples)
            comp = rejudge(db, {"shock_g": 2.5})
            self.assertEqual([e["kind"] for e in comp["trial"]], ["SIGN_REQUEST", "GRANT", "OPEN_OK"])
