from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import patch
import zipfile

from blackbox import cloud as cloud_mod
from blackbox import edge_sync as edge_mod
from blackbox.cloud import (
    CLOUD_TRIP_SCHEMA, CloudStore, MAX_EDGE_JSON_BYTES, PendingCommand,
    sha256_bytes, sha256_file,
)
from blackbox.edge_sync import EdgeSyncClient
from blackbox.evidence import EVENT_FIELDS, SAMPLE_FIELDS
from blackbox.storage import open_readonly, trip_path


def _make_valid_zip(payload: bytes = b"sqlite-placeholder") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("trip.sqlite", payload)
    return buf.getvalue()


def _create_edge_trip(edge_dir: Path, trip_id: str, *, status: str = "COMPLETED",
                      events: list[dict] | None = None, diagnostics: list[dict] | None = None,
                      samples: list[tuple] | None = None, receiver_id: str = "receiver_a",
                      with_archive: bytes | None = None, error_marker: str | None = None) -> Path:
    path = trip_path(edge_dir, trip_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(CLOUD_TRIP_SCHEMA)
        db.execute("PRAGMA user_version=1")
        db.execute(
            """INSERT INTO trip (
                id, name, source, settings_json, status, started_utc, ended_utc,
                last_commit_utc, last_t_ms, scenario
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trip_id, "边缘测试行程", "simulator",
                json.dumps({"receiver_id": receiver_id, "shock_g": 1.8}),
                status, "2026-12-18T12:00:00+00:00",
                "2026-12-18T12:05:00+00:00" if status != "RUNNING" else None,
                "2026-12-18T12:05:00+00:00", 5000, "manual",
            ),
        )
        for ev in (events or []):
            db.execute(
                f"INSERT INTO events ({', '.join(EVENT_FIELDS)}) VALUES ({', '.join('?' for _ in EVENT_FIELDS)})",
                tuple(ev.get(k) for k in EVENT_FIELDS),
            )
        for diag in (diagnostics or []):
            db.execute(
                "INSERT INTO diagnostics (t_ms, detail_json) VALUES (?, ?)",
                (diag["t_ms"], diag["detail_json"]),
            )
        for sample in (samples or []):
            db.execute(
                f"INSERT INTO samples ({', '.join(SAMPLE_FIELDS)}) VALUES ({', '.join('?' for _ in SAMPLE_FIELDS)})",
                sample,
            )
    if with_archive is not None:
        (path.parent / "evidence.zip").write_bytes(with_archive)
    if error_marker is not None:
        path.with_suffix(".error").write_text(error_marker, encoding="utf-8")
    return path


def _make_sample(t_ms: int) -> tuple:
    return (t_ms, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "NORMAL", "GREEN", 0)


def _make_event(eid: int, *, kind: str = "TILT", level: str = "WARN",
                peak_g: float | None = None, peak_ms: int | None = None) -> dict:
    return {
        "id": eid,
        "t_ms": eid * 10,
        "kind": kind,
        "level": level,
        "detail": f"事件 {eid}",
        "parent1": None,
        "parent2": None,
        "peak_g": peak_g,
        "peak_ms": peak_ms,
    }


def _make_inmemory_transport(store: CloudStore, *, on_request=None):
    """直接将 EdgeSyncClient 请求路由至 CloudStore，无需启动 HTTP 端口。"""
    def transport(method: str, path: str, body, headers: dict[str, str]):
        if on_request is not None:
            override = on_request(method, path, body, headers)
            if override is not None:
                return override
        norm_headers = {k.lower(): v for k, v in headers.items()}
        try:
            dev_id, nonce, body_hash = store.precheck_device(norm_headers, method, path)
        except PermissionError as err:
            return 401, {"ok": False, "message": str(err)}
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        else:
            chunks = []
            while True:
                chunk = body.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            raw = b"".join(chunks)
        actual = sha256_bytes(raw)
        if actual != body_hash:
            return 401, {"ok": False, "message": "请求体摘要不匹配"}
        try:
            store.consume_nonce(nonce)
        except PermissionError as err:
            return 401, {"ok": False, "message": str(err)}
        try:
            if path == "/api/edge/heartbeat":
                return 200, store.heartbeat(dev_id, json.loads(raw))
            if path == "/api/edge/sync/trip":
                return 200, store.sync_trip(dev_id, json.loads(raw))
            if path == "/api/edge/sync/samples":
                return 200, store.sync_samples(dev_id, json.loads(raw))
            if path.startswith("/api/edge/sync/archive/"):
                tid = path.rsplit("/", 1)[-1]
                expected = norm_headers.get("x-archive-sha256", "")
                return 200, store.sync_archive(dev_id, tid, raw, expected)
            if path.startswith("/api/edge/commands/") and path.endswith("/reply"):
                cmd_id = path.split("/")[-2]
                return 200, store.complete_command(dev_id, cmd_id, json.loads(raw))
        except PermissionError as err:
            return 403, {"ok": False, "message": str(err)}
        except LookupError as err:
            return 409, {"ok": False, "message": str(err)}
        except ValueError as err:
            return 400, {"ok": False, "message": str(err)}
        return 404, {"ok": False, "message": "unknown path"}

    return transport


class CloudCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.edge_dir = self.root / "edge"
        self.cloud_dir = self.root / "cloud"
        self.edge_dir.mkdir()
        self.cloud_dir.mkdir()
        self.secret = b"core-test-shared-secret-0123456789abcdef"

    def tearDown(self):
        self.tmp.cleanup()

    def test_event_batching_boundaries_and_offline_terminal_notifications(self):
        for count in (0, 1, 499, 500, 501, 1000, 1001):
            with self.subTest(event_count=count):
                sub_edge = self.root / f"edge_{count}"
                sub_cloud = self.root / f"cloud_{count}"
                sub_edge.mkdir()
                sub_cloud.mkdir()
                emitted = []
                store = CloudStore(sub_cloud, self.secret, on_event=lambda t, p: emitted.append((t, p)))
                tid = f"TR-{count:032x}"
                events = [_make_event(i) for i in range(1, count + 1)]
                _create_edge_trip(sub_edge, tid, status="COMPLETED", events=events,
                                  samples=[_make_sample(0)], with_archive=_make_valid_zip())

                trip_batches = []
                def spy(method, path, body, headers):
                    if path == "/api/edge/sync/trip":
                        payload = json.loads(body)
                        trip_batches.append((len(payload["events"]), payload["events_complete"]))
                    return None

                client = EdgeSyncClient(
                    sub_edge, "http://cloud.local", "pi4b-01", self.secret,
                    transport=_make_inmemory_transport(store, on_request=spy),
                )
                client.sync_once()

                with closing(open_readonly(trip_path(sub_cloud, tid))) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], count)
                    self.assertEqual(db.execute("SELECT status FROM trip").fetchone()[0], "COMPLETED")
                self.assertTrue(all(n <= 500 for n, _ in trip_batches), trip_batches)
                self.assertTrue(trip_batches[-1][1])
                self.assertTrue(all(not done for _, done in trip_batches[:-1]))
                # 离线一次性结案补传：不发 trip_started，仅在最终批次发一次 trip_ended，且事件回调看到 COMPLETED
                self.assertEqual([t for t, _ in emitted if t == "trip_started"], [])
                ended = [p for t, p in emitted if t == "trip_ended"]
                self.assertEqual(len(ended), 1)
                self.assertEqual(ended[0]["status"], "COMPLETED")
                trip_events = [p for t, p in emitted if t == "trip_event"]
                self.assertEqual(len(trip_events), count)
                self.assertTrue(all(p["trip"]["status"] == "COMPLETED" for p in trip_events))
                self.assertTrue((trip_path(sub_cloud, tid).parent / "evidence.zip").is_file())

    def test_shock_peak_revision_quota_and_followup_shock(self):
        for new_count, expected_batches in ((499, [500]), (500, [500, 1]), (501, [500, 2]), (1000, [500, 500, 1])):
            with self.subTest(new_count=new_count):
                sub_edge = self.root / f"edge_q_{new_count}"
                sub_cloud = self.root / f"cloud_q_{new_count}"
                sub_edge.mkdir()
                sub_cloud.mkdir()
                store = CloudStore(sub_cloud, self.secret)
                tid = f"TR-a{new_count:031x}"
                # 先同步包含 1 条冲击事件的 RUNNING 行程
                _create_edge_trip(
                    sub_edge, tid, status="RUNNING",
                    events=[_make_event(1, kind="SHOCK", peak_g=2.1, peak_ms=10)],
                )
                batch_sizes = []
                def spy(method, path, body, headers):
                    if path == "/api/edge/sync/trip":
                        batch_sizes.append(len(json.loads(body)["events"]))
                    return None

                client = EdgeSyncClient(
                    sub_edge, "http://cloud.local", "pi4b-01", self.secret,
                    transport=_make_inmemory_transport(store, on_request=spy),
                )
                client.sync_once()
                batch_sizes.clear()

                # 修订冲击 #1 的峰值，并追加 new_count 条新事件（末条为新的 SHOCK）
                with closing(sqlite3.connect(trip_path(sub_edge, tid))) as db, db:
                    db.execute("UPDATE events SET peak_g=3.45, peak_ms=30 WHERE id=1")
                    for eid in range(2, 2 + new_count):
                        is_last = eid == 1 + new_count
                        ev = _make_event(
                            eid,
                            kind="SHOCK" if is_last else "TILT",
                            peak_g=2.8 if is_last else None,
                            peak_ms=eid * 10 if is_last else None,
                        )
                        db.execute(
                            f"INSERT INTO events ({', '.join(EVENT_FIELDS)}) VALUES ({', '.join('?' for _ in EVENT_FIELDS)})",
                            tuple(ev.get(k) for k in EVENT_FIELDS),
                        )

                client.sync_once()
                self.assertEqual(batch_sizes, expected_batches)
                with closing(open_readonly(trip_path(sub_cloud, tid))) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1 + new_count)
                    s1 = db.execute("SELECT peak_g, peak_ms FROM events WHERE id=1").fetchone()
                    self.assertAlmostEqual(s1["peak_g"], 3.45)
                    self.assertEqual(s1["peak_ms"], 30)

                # 确认新的 SHOCK 后续修订也能继续补传
                last_id = 1 + new_count
                with closing(sqlite3.connect(trip_path(sub_edge, tid))) as db, db:
                    db.execute("UPDATE events SET peak_g=4.10, peak_ms=99999 WHERE id=?", (last_id,))
                client.sync_once()
                with closing(open_readonly(trip_path(sub_cloud, tid))) as db:
                    s_last = db.execute("SELECT peak_g, peak_ms FROM events WHERE id=?", (last_id,)).fetchone()
                    self.assertAlmostEqual(s_last["peak_g"], 4.10)
                    self.assertEqual(s_last["peak_ms"], 99999)

    def test_mid_batch_failure_recovery_cursor_loss_and_payload_limit(self):
        emitted = []
        store = CloudStore(self.cloud_dir, self.secret, on_event=lambda t, p: emitted.append((t, p)))
        tid = "TR-" + "b1" * 16
        events = [_make_event(i) for i in range(1, 1002)]
        _create_edge_trip(self.edge_dir, tid, status="COMPLETED", events=events,
                          samples=[_make_sample(0)], with_archive=_make_valid_zip())

        calls = {"trip": 0}
        def flaky(method, path, body, headers):
            if path == "/api/edge/sync/trip":
                calls["trip"] += 1
                if calls["trip"] == 2:
                    raise ConnectionError("模拟第二批中断")
            return None

        client = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            transport=_make_inmemory_transport(store, on_request=flaky),
        )
        client.sync_once()
        # 第一批已落盘并推进游标至 500，但终态通知尚未触发、归档尚未上传
        self.assertEqual(client.cursor["trips"][tid]["last_event_id"], 500)
        self.assertEqual([t for t, _ in emitted if t == "trip_ended"], [])
        self.assertFalse((trip_path(self.cloud_dir, tid).parent / "evidence.zip").is_file())

        # 网络恢复后从 500 续传，最终触发一次 trip_ended 并上传归档
        client.sync_once()
        self.assertEqual(client.cursor["trips"][tid]["last_event_id"], 1001)
        self.assertEqual(len([t for t, _ in emitted if t == "trip_ended"]), 1)
        self.assertTrue((trip_path(self.cloud_dir, tid).parent / "evidence.zip").is_file())

        # 删除游标并写入旧格式游标：重传幂等，不重复触发 trip_ended 或重复事件
        client.cursor_path.write_text(json.dumps({"trips": {tid: {"last_sample_ms": 0, "meta_sig": "old"}}}), encoding="utf-8")
        client.cursor = client._load_cursor()
        client.sync_once()
        self.assertEqual(len([t for t, _ in emitted if t == "trip_ended"]), 1)
        with closing(open_readonly(trip_path(self.cloud_dir, tid))) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1001)

        # 超大诊断负载（总计 > 2 MiB）自动按字节上限拆批，每批 <= MAX_EDGE_JSON_BYTES
        tid_big = "TR-" + "b2" * 16
        big_diags = [{"t_ms": i * 1000, "detail_json": json.dumps({"pad": "x" * 20000})} for i in range(1, 130)]
        _create_edge_trip(self.edge_dir, tid_big, status="COMPLETED", diagnostics=big_diags)
        seen_sizes = []
        def measure(method, path, body, headers):
            if path == "/api/edge/sync/trip":
                seen_sizes.append(len(body))
                self.assertLessEqual(len(body), MAX_EDGE_JSON_BYTES)
            return None

        client2 = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            transport=_make_inmemory_transport(store, on_request=measure),
        )
        client2.sync_once()
        self.assertGreaterEqual(len(seen_sizes), 2)
        with closing(open_readonly(trip_path(self.cloud_dir, tid_big))) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM diagnostics").fetchone()[0], len(big_diags))

    def test_old_sync_state_migration_and_interrupted_sidecar(self):
        # 构造缺少 ended_notified / archive_size / archive_mtime_ns 的旧 sync_state.sqlite
        tid_old = "TR-" + "c1" * 16
        _create_edge_trip(self.cloud_dir, tid_old, status="COMPLETED")
        state_db = self.cloud_dir / "sync_state.sqlite"
        with closing(sqlite3.connect(state_db)) as db, db:
            db.executescript("""
                CREATE TABLE devices (
                    device_id TEXT PRIMARY KEY, last_seen_utc TEXT NOT NULL, mode TEXT NOT NULL,
                    lid_closed INTEGER NOT NULL, active_trip_id TEXT, monitoring_json TEXT,
                    backlog_json TEXT, disk_free_bytes INTEGER
                );
                CREATE TABLE trip_sync (
                    trip_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, sample_min_ms INTEGER,
                    sample_max_ms INTEGER, sample_count INTEGER NOT NULL DEFAULT 0,
                    last_diag_ms INTEGER NOT NULL DEFAULT -1, archive_sha256 TEXT, updated_utc TEXT NOT NULL
                );
                CREATE TABLE command_log (
                    cmd_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, actor TEXT NOT NULL,
                    action TEXT NOT NULL, trip_id TEXT NOT NULL, payload_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT
                );
                CREATE TABLE used_nonces (nonce TEXT PRIMARY KEY, expires_at INTEGER NOT NULL);
            """)
            db.execute(
                "INSERT INTO trip_sync (trip_id, device_id, updated_utc) VALUES (?, ?, ?)",
                (tid_old, "pi4b-01", "2026-12-18T12:00:00+00:00"),
            )

        emitted = []
        store = CloudStore(self.cloud_dir, self.secret, on_event=lambda t, p: emitted.append((t, p)))
        # 升级后再次收到旧已结案行程的同步，不得补发 trip_ended
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid_old, "status": "COMPLETED", "last_t_ms": 5000, "scenario": "manual"},
            "events": [], "diagnostics": [],
        })
        # 迟到 RUNNING 亦不得回退或触发通知
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid_old, "status": "RUNNING", "last_t_ms": 1000, "scenario": "manual"},
            "events": [], "diagnostics": [],
        })
        self.assertEqual([t for t, _ in emitted if t in ("trip_started", "trip_ended")], [])

        # .error 伴随文件标记中断行程，补传应同步为 INTERRUPTED 并触发一次 trip_ended
        tid_err = "TR-" + "c2" * 16
        _create_edge_trip(self.edge_dir, tid_err, status="RUNNING", error_marker="传感器总线断开")
        client = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            transport=_make_inmemory_transport(store),
        )
        client.sync_once()
        with closing(open_readonly(trip_path(self.cloud_dir, tid_err))) as db:
            row = db.execute("SELECT status, error FROM trip").fetchone()
            self.assertEqual(row["status"], "INTERRUPTED")
            self.assertEqual(row["error"], "传感器总线断开")
        ended = [p for t, p in emitted if t == "trip_ended" and p["trip_id"] == tid_err]
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["status"], "INTERRUPTED")

    def test_command_expiration_timeout_late_reply_and_ownership_state_machine(self):
        store = CloudStore(self.cloud_dir, self.secret, command_ttl_s=0.08)
        tid = "TR-" + "d1" * 16
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 1000, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "sign_requested": 1, "request_ms": 1000, "risk_ms": None,
            },
            "events": [], "diagnostics": [],
        })
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 1000},
        })

        # 1. 未派发命令等待超时 -> EXPIRED 且 outcome_unknown=False
        res_undispatched = store.relay_approval("receiver_a", "reject", {"trip_id": tid, "request_ms": 1000})
        self.assertFalse(res_undispatched["ok"])
        self.assertFalse(res_undispatched["outcome_unknown"])
        self.assertEqual(res_undispatched["command_status"], "EXPIRED")
        with closing(store._open_state()) as db:
            row = db.execute("SELECT cmd_id, status FROM command_log ORDER BY rowid DESC LIMIT 1").fetchone()
            self.assertEqual(row["status"], "EXPIRED")
            expired_cmd_id = row["cmd_id"]
        with self.assertRaises(LookupError):
            store.complete_command("pi4b-01", expired_cmd_id, {"ok": True})

        # 2. 已派发但未回执的命令在 heartbeat 到期时 -> TIMEOUT 且 outcome_unknown=True
        disp_id = "cmd-dispatched-hb"
        with store.lock:
            store._pending[disp_id] = PendingCommand(
                cmd_id=disp_id, device_id="pi4b-01", actor="receiver_a",
                action="grant", trip_id=tid, payload={"request_ms": 1000},
                expires_at=time.monotonic() - 0.1, dispatched=True,
            )
            with closing(store._open_state()) as db, db:
                db.execute(
                    """INSERT INTO command_log (cmd_id, device_id, actor, action, trip_id,
                       payload_json, created_utc, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'DISPATCHED')""",
                    (disp_id, "pi4b-01", "receiver_a", "grant", tid, "{}", "2026-12-18T12:00:00+00:00"),
                )
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 1000},
        })
        with closing(store._open_state()) as db:
            row = db.execute("SELECT status, result_json FROM command_log WHERE cmd_id=?", (disp_id,)).fetchone()
            self.assertEqual(row["status"], "TIMEOUT")
            parsed = json.loads(row["result_json"])
            self.assertTrue(parsed["outcome_unknown"])
            self.assertEqual(parsed["command_status"], "TIMEOUT")

        # 3. relay_approval 等待期间被 heartbeat 派发，但未在 TTL 内回执 -> TIMEOUT + outcome_unknown=True，且后续接受迟到回执
        store.command_ttl_s = 0.25
        dispatched_ids = []
        def pull_once():
            time.sleep(0.05)
            hb = store.heartbeat("pi4b-01", {
                "mode": "simulator", "lid_closed": True,
                "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 1000},
            })
            dispatched_ids.extend(c["cmd_id"] for c in hb["commands"])

        t = Thread(target=pull_once)
        t.start()
        res_dispatched = store.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 1000, "risk_ms": None})
        t.join(timeout=2)
        self.assertFalse(res_dispatched["ok"])
        self.assertTrue(res_dispatched["outcome_unknown"])
        self.assertEqual(res_dispatched["command_status"], "TIMEOUT")
        self.assertEqual(len(dispatched_ids), 1)
        late_id = dispatched_ids[0]

        # 错误设备回执必须被拒
        with self.assertRaises(LookupError):
            store.complete_command("pi4b-other", late_id, {"ok": True})
        # 正确设备迟到回执被接受并更新为 COMPLETED
        self.assertEqual(store.complete_command("pi4b-01", late_id, {"ok": True, "granted": True}), {"ok": True})
        # 相同结果重复回执幂等成功
        self.assertEqual(
            store.complete_command("pi4b-01", late_id, {"ok": True, "granted": True}),
            {"ok": True, "duplicate": True},
        )
        # 冲突结果回执被拒绝且不覆盖原记录
        with self.assertRaises(LookupError):
            store.complete_command("pi4b-01", late_id, {"ok": False, "message": "conflict"})
        with closing(store._open_state()) as db:
            row = db.execute("SELECT status, result_json FROM command_log WHERE cmd_id=?", (late_id,)).fetchone()
            self.assertEqual(row["status"], "COMPLETED")
            self.assertEqual(json.loads(row["result_json"]), {"ok": True, "granted": True})

        # 4. 错误设备回执不得提前移除 PENDING/DISPATCHED 命令；PENDING 命令不接受回执
        pending_id = "cmd-still-pending"
        with store.lock:
            store._pending[pending_id] = PendingCommand(
                cmd_id=pending_id, device_id="pi4b-01", actor="receiver_a",
                action="reject", trip_id=tid, payload={"request_ms": 1000},
                expires_at=time.monotonic() + 10.0, dispatched=False,
            )
            with closing(store._open_state()) as db, db:
                db.execute(
                    """INSERT INTO command_log (cmd_id, device_id, actor, action, trip_id,
                       payload_json, created_utc, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
                    (pending_id, "pi4b-01", "receiver_a", "reject", tid, "{}", "2026-12-18T12:00:00+00:00"),
                )
        with self.assertRaises(LookupError):
            store.complete_command("pi4b-other", pending_id, {"ok": True})
        self.assertIn(pending_id, store._pending)
        with self.assertRaises(LookupError):
            store.complete_command("pi4b-01", pending_id, {"ok": True})
        self.assertIn(pending_id, store._pending)

    def test_decoupled_heartbeat_during_slow_archive_and_slow_collector_and_caching(self):
        store = CloudStore(self.cloud_dir, self.secret, online_timeout_s=0.45, command_ttl_s=3.0)
        tid = "TR-" + "e1" * 16
        tid_active = "TR-" + "e9" * 16
        zip_bytes = _make_valid_zip(b"archive-payload" * 1024)
        _create_edge_trip(self.edge_dir, tid, status="COMPLETED", samples=[_make_sample(0)], with_archive=zip_bytes)
        _create_edge_trip(self.edge_dir, tid_active, status="RUNNING", samples=[_make_sample(0)])
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_active, "status": "RUNNING", "last_t_ms": 5000, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "sign_requested": 1, "request_ms": 0, "risk_ms": None,
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })

        hb_times = []
        archive_started = Event()
        archive_release = Event()
        archive_stream_was_filelike = []
        archive_content_lengths = []
        slow_collector_hold = Event()

        class FakeCollector:
            mode = "simulator"

            def __init__(self):
                self.actions = []
                self.t_ms = 5000

            def submit(self, cmd):
                if cmd.action == "status":
                    slow_collector_hold.wait(timeout=1.5)
                    self.t_ms += 40
                    return {"ok": True, "mode": "simulator", "lid_closed": True,
                            "monitoring": {"trip_id": tid_active, "scenario": "manual", "t_ms": self.t_ms, "request_ms": 0}}
                self.actions.append((cmd.action, cmd.actor, cmd.trip_id))
                return {"ok": True, "decision": cmd.action}

        fake_collector = FakeCollector()
        base_transport = _make_inmemory_transport(store)

        def slow_transport(method, path, body, headers):
            if path == "/api/edge/heartbeat":
                hb_times.append(time.monotonic())
            elif path.startswith("/api/edge/sync/archive/"):
                archive_stream_was_filelike.append(hasattr(body, "read") and not isinstance(body, (bytes, bytearray)))
                archive_content_lengths.append(headers.get("Content-Length"))
                archive_started.set()
                archive_release.wait(timeout=3.0)
            return base_transport(method, path, body, headers)

        client = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=fake_collector, interval_s=0.08, timeout_s=2.0, transport=slow_transport,
        )
        bg = client.start_background()
        try:
            # 1. 即使本地采集器 status 阻塞，心跳线程依然在 0.45s 内持续发送心跳
            time.sleep(0.55)
            self.assertGreaterEqual(len(hb_times), 3, f"慢采集器不应阻塞心跳: {hb_times}")
            online, _ = store.check_device_online("pi4b-01")
            self.assertTrue(online)
            slow_collector_hold.set()

            # 2. 等待慢归档上传进入阻塞态，期间心跳保持在线且远程审批能立即完成
            self.assertTrue(archive_started.wait(timeout=3.0))
            hb_before = len(hb_times)
            time.sleep(0.55)
            self.assertGreaterEqual(len(hb_times) - hb_before, 3, "慢归档上传期间心跳不得停摆")
            online, _ = store.check_device_online("pi4b-01")
            self.assertTrue(online)

            # 在旧趟慢归档阻塞期间推进活跃行程本地库，验证 F1 独立归档线程不阻断活跃元数据同步与远程审批
            cur_t = fake_collector.t_ms + 100
            with closing(sqlite3.connect(trip_path(self.edge_dir, tid_active))) as db, db:
                db.execute(
                    "UPDATE trip SET last_t_ms=?, sign_requested=1, request_ms=0, settings_json=? WHERE id=?",
                    (cur_t, json.dumps({"receiver_id": "receiver_a"}), tid_active),
                )
            deadline_meta = time.monotonic() + 2.0
            while time.monotonic() < deadline_meta:
                st_now = store.status_for_actor("receiver_a")
                if st_now.get("approval_block_reason") is None:
                    break
                time.sleep(0.05)
            approval = store.relay_approval("receiver_a", "reject", {"trip_id": tid_active, "request_ms": 0})
            self.assertTrue(approval["ok"], approval)
            self.assertEqual(fake_collector.actions, [("reject", "receiver_a", tid_active)])

            # 放行归档并等待落盘
            archive_release.set()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (trip_path(self.cloud_dir, tid).parent / "evidence.zip").is_file():
                time.sleep(0.05)
            self.assertTrue((trip_path(self.cloud_dir, tid).parent / "evidence.zip").is_file())
            self.assertTrue(archive_stream_was_filelike and all(archive_stream_was_filelike))
            self.assertEqual(archive_content_lengths, [str(len(zip_bytes))])
        finally:
            slow_collector_hold.set()
            archive_release.set()
            client.stop.set()
            bg.join(timeout=3.0)
            self.assertFalse(bg.is_alive())

        # 3. 已追平终态行程（无新变化）在下一轮 sync_once 不应重算 SHA-256 也不应打开已追平的终态 SQLite
        client.stop.clear()
        with closing(sqlite3.connect(trip_path(self.edge_dir, tid_active))) as db, db:
            db.execute("UPDATE trip SET status='COMPLETED'")
        client.sync_once()  # 确保两趟行程 caught_up_rev 已记录
        with patch.object(edge_mod, "sha256_file", wraps=sha256_file) as mock_sha, \
             patch.object(edge_mod, "open_readonly", wraps=open_readonly) as mock_open:
            client.sync_once()
            self.assertEqual(mock_sha.call_count, 0)
            self.assertEqual(mock_open.call_count, 0)

        # 4. 归档包在磁盘被重新生成（mtime 变动但内容相同）时失效缓存、重算一次摘要且不重复上传
        archive_path = trip_path(self.edge_dir, tid).parent / "evidence.zip"
        st_old = archive_path.stat()
        import os
        os.utime(archive_path, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 5_000_000))
        uploads_before = len(archive_content_lengths)
        with patch.object(edge_mod, "sha256_file", wraps=sha256_file) as mock_sha:
            client.sync_once()
            self.assertEqual(mock_sha.call_count, 1)
        self.assertEqual(len(archive_content_lengths), uploads_before)

        # 5. 延后生成归档包（原本无 evidence.zip，之后生成）应被自动识别并上传
        tid_delayed = "TR-" + "e2" * 16
        _create_edge_trip(self.edge_dir, tid_delayed, status="COMPLETED", samples=[_make_sample(0)])
        client.sync_once()
        self.assertIsNotNone(client.cursor["trips"][tid_delayed].get("caught_up_rev"))
        delayed_zip = _make_valid_zip(b"delayed-archive")
        (trip_path(self.edge_dir, tid_delayed).parent / "evidence.zip").write_bytes(delayed_zip)
        res_delayed = client.sync_once()
        self.assertEqual(res_delayed["archives"], 1)
        self.assertTrue((trip_path(self.cloud_dir, tid_delayed).parent / "evidence.zip").is_file())

    def test_cloud_archive_precheck_and_sha_cache_invalidation(self):
        store = CloudStore(self.cloud_dir, self.secret)
        tid = "TR-" + "f1" * 16
        z1 = _make_valid_zip(b"v1")
        z2 = _make_valid_zip(b"v2")
        h1, h2 = sha256_bytes(z1), sha256_bytes(z2)

        # 元数据未同步 -> LookupError
        with self.assertRaises(LookupError):
            store.precheck_archive("pi4b-01", tid, h1)

        # 同步为 RUNNING -> 拒绝归档 ValueError
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid, "status": "RUNNING", "last_t_ms": 100, "scenario": "manual"},
            "events": [], "diagnostics": [],
        })
        with self.assertRaises(ValueError):
            store.precheck_archive("pi4b-01", tid, h1)
        # 归属错误 -> PermissionError
        with self.assertRaises(PermissionError):
            store.precheck_archive("pi4b-02", tid, h1)
        # 摘要格式错误或与签名摘要不一致 -> ValueError
        with self.assertRaises(ValueError):
            store.precheck_archive("pi4b-01", tid, "not-hex")
        with self.assertRaises(ValueError):
            store.precheck_archive("pi4b-01", tid, h1, signed_hash=h2)

        # 结案后上传 z1，再次预检同摘要命中缓存不重算 SHA-256；不同摘要被拒
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid, "status": "COMPLETED", "last_t_ms": 200, "scenario": "manual"},
            "events": [], "diagnostics": [],
        })
        store.sync_archive("pi4b-01", tid, z1, h1)
        with patch.object(cloud_mod, "sha256_file", wraps=sha256_file) as mock_sha:
            self.assertTrue(store.precheck_archive("pi4b-01", tid, h1, signed_hash=h1)["already_present"])
            self.assertEqual(mock_sha.call_count, 0)
            with self.assertRaises(ValueError):
                store.precheck_archive("pi4b-01", tid, h2, signed_hash=h2)
            self.assertEqual(mock_sha.call_count, 0)

        # 磁盘文件被外部改动后，缓存自动失效并重新计算 SHA-256
        archive_path = trip_path(self.cloud_dir, tid).parent / "evidence.zip"
        archive_path.write_bytes(z2)
        with patch.object(cloud_mod, "sha256_file", wraps=sha256_file) as mock_sha:
            with self.assertRaises(ValueError):
                store.precheck_archive("pi4b-01", tid, h1)
            self.assertEqual(mock_sha.call_count, 1)

    def test_multi_device_isolation_and_corrupted_trip_metadata_protection(self):
        store = CloudStore(self.cloud_dir, self.secret, command_ttl_s=0.1)
        tid = "TR-" + "f2" * 16
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 100, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
            },
            "events": [], "diagnostics": [],
        })
        # pi4b-01 有活跃行程，随后空闲的 pi4b-02 发送更新心跳
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 100},
        })
        time.sleep(0.01)
        store.heartbeat("pi4b-02", {"mode": "simulator", "lid_closed": True, "monitoring": None})

        # 发运人与归属收货人均可看到 pi4b-01 的活跃任务，不被空闲的 pi4b-02 遮蔽
        st_shipper = store.status_for_actor("shipper")
        self.assertEqual(st_shipper["device_id"], "pi4b-01")
        self.assertEqual(st_shipper["monitoring"]["trip_id"], tid)

        st_recv_a = store.status_for_actor("receiver_a")
        self.assertEqual(st_recv_a["device_id"], "pi4b-01")
        self.assertEqual(st_recv_a["monitoring"]["trip_id"], tid)

        # 其他收货人看不到 receiver_a 的监测详情
        st_recv_b = store.status_for_actor("receiver_b")
        self.assertTrue(st_recv_b["device_online"])
        self.assertNotIn("monitoring", st_recv_b)

        # 未入 trip_sync 的活跃行程：_locate_device_for_trip 可唯一定位设备，但审批须等元数据归属可确认后才入队
        tid_unsynced = "TR-" + "f3" * 16
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid_unsynced, "scenario": "manual", "request_ms": 50},
        })
        time.sleep(0.01)
        store.heartbeat("pi4b-02", {"mode": "simulator", "lid_closed": True, "monitoring": None})
        online_u, dev_u, err_u = store._locate_device_for_trip(tid_unsynced)
        self.assertTrue(online_u)
        self.assertIsNone(err_u)
        self.assertEqual(dev_u["device_id"], "pi4b-01")

        store.command_ttl_s = 0.05
        res_unsynced = store.relay_approval("receiver_a", "reject", {"trip_id": tid_unsynced, "request_ms": 50})
        self.assertFalse(res_unsynced["ok"])
        self.assertTrue(res_unsynced.get("unavailable"))
        self.assertIs(res_unsynced.get("outcome_unknown"), False)
        with closing(store._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log WHERE trip_id=?", (tid_unsynced,)).fetchone()[0], 0)

        # 若两台在线设备同时声称运行同一未入库行程，必须拒绝转交
        store.heartbeat("pi4b-02", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid_unsynced, "scenario": "manual", "request_ms": 50},
        })
        ambiguous = store.relay_approval("receiver_a", "reject", {"trip_id": tid_unsynced, "request_ms": 50})
        self.assertFalse(ambiguous["ok"])
        self.assertIn("唯一", ambiguous["message"])

        # 非收货人角色（shipper / visitor）在云端前置拒绝（forbidden=True），且不写 command_log
        res_shipper = store.relay_approval("shipper", "reject", {"trip_id": tid, "request_ms": 100})
        self.assertFalse(res_shipper["ok"])
        self.assertTrue(res_shipper.get("forbidden"))
        with closing(store._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log WHERE actor='shipper'").fetchone()[0], 0)

        # sync_trip 拒绝损坏的 shipment_json（400）
        with self.assertRaises(ValueError):
            store.sync_trip("pi4b-01", {
                "trip": {"id": tid, "status": "RUNNING", "last_t_ms": 200, "scenario": "manual", "shipment_json": "{bad"},
                "events": [], "diagnostics": [],
            })

        # 损坏的 trip.sqlite 不得导致 status_for_actor 抛出异常，且不得泄露 monitoring
        trip_path(self.cloud_dir, tid).write_bytes(b"corrupted-sqlite-bytes")
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 100},
        })
        st_corrupt = store.status_for_actor("receiver_a")
        self.assertTrue(st_corrupt["ok"])
        self.assertTrue(st_corrupt["device_online"])
        self.assertNotIn("monitoring", st_corrupt)
        self.assertTrue(st_corrupt.get("metadata_unavailable"))

    def test_reply_retry_on_transient_errors_and_stop_on_4xx(self):
        local_calls = []

        class CountingCollector:
            mode = "simulator"

            def submit(self, cmd):
                local_calls.append(cmd.action)
                return {"ok": True, "action": cmd.action}

        # 1. 前两次回执遇网络中断与 503，第三次成功；每次带新 nonce，本地审批仅执行一次
        attempts = []
        nonces = set()
        def flaky_reply(method, path, body, headers):
            if path.endswith("/reply"):
                attempts.append(len(attempts) + 1)
                nonces.add(headers["X-Nonce"])
                if len(attempts) == 1:
                    raise ConnectionError("瞬断")
                if len(attempts) == 2:
                    return 503, {"ok": False, "message": "temporary unavailable"}
                return 200, {"ok": True}
            return 200, {"ok": True}

        client = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=CountingCollector(), transport=flaky_reply,
        )
        cmd_item = {
            "cmd_id": "retry-cmd-1", "actor": "receiver_a", "action": "reject",
            "trip_id": "TR-" + "12" * 16, "payload": {"request_ms": 1000},
            "ttl_remaining_ms": 5000,
        }
        client._execute_remote_command(cmd_item, time.monotonic(), async_reply=False)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(nonces), 3)
        self.assertEqual(local_calls, ["reject"])

        # 2. 409 属于不可重试业务拒绝，不得继续重试
        reject_attempts = []
        def reject_409(method, path, body, headers):
            if path.endswith("/reply"):
                reject_attempts.append(1)
                return 409, {"ok": False, "message": "conflict"}
            return 200, {"ok": True}

        client2 = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=CountingCollector(), transport=reject_409,
        )
        cmd_item2 = dict(cmd_item, cmd_id="retry-cmd-2")
        client2._execute_remote_command(cmd_item2, time.monotonic(), async_reply=False)
        self.assertEqual(len(reject_attempts), 1)
        self.assertEqual(local_calls, ["reject", "reject"])

    def test_remote_command_local_failure_classification_and_outcome_unknown(self):
        # 1. 本地提交后回执连接中断或 JSON 截断（JSONDecodeError 继承自 ValueError）必须回报 outcome_unknown=True，且不重复执行
        sent_replies = []
        def capture(method, path, body, headers):
            if path.endswith("/reply"):
                sent_replies.append(json.loads(body))
            return 200, {"ok": True}

        exec_count = []
        class PostCommitDisconnectCollector:
            mode = "simulator"

            def __init__(self, exc):
                self.exc = exc

            def submit(self, cmd):
                exec_count.append(cmd.action)
                raise self.exc

        for idx, exc in enumerate((
            ConnectionResetError("回执管道断开"),
            json.JSONDecodeError("Expecting value", "", 0),
        ), start=1):
            client = EdgeSyncClient(
                self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
                collector=PostCommitDisconnectCollector(exc), transport=capture,
            )
            client._execute_remote_command({
                "cmd_id": f"unk-cmd-{idx}", "actor": "receiver_a", "action": "grant",
                "trip_id": "TR-" + "33" * 16, "payload": {"request_ms": 1000, "risk_ms": None},
                "ttl_remaining_ms": 5000,
            }, time.monotonic(), async_reply=False)

        self.assertEqual(len(exec_count), 2)
        self.assertEqual(len(sent_replies), 2)
        for rep in sent_replies:
            self.assertFalse(rep["ok"])
            self.assertTrue(rep.get("outcome_unknown"))

        # 2. 明确业务拒绝（Rejected）回报确定失败（无 outcome_unknown）
        from blackbox.control import Rejected as ControlRejected
        class RejectCollector:
            mode = "simulator"
            def submit(self, cmd):
                raise ControlRejected("该申请已失效")

        sent_replies.clear()
        client_rej = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=RejectCollector(), transport=capture,
        )
        client_rej._execute_remote_command({
            "cmd_id": "rej-cmd-1", "actor": "receiver_a", "action": "grant",
            "trip_id": "TR-" + "33" * 16, "payload": {"request_ms": 1000, "risk_ms": None},
            "ttl_remaining_ms": 5000,
        }, time.monotonic(), async_reply=False)
        self.assertEqual(len(sent_replies), 1)
        self.assertFalse(sent_replies[0]["ok"])
        self.assertNotIn("outcome_unknown", sent_replies[0])

        # 3. 本地未连接采集器（提交前即确定不可达）回报 device_offline=True 且 outcome_unknown=False
        sent_replies.clear()
        client_unavail = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=None, transport=capture,
        )
        client_unavail._execute_remote_command({
            "cmd_id": "unavail-cmd-1", "actor": "receiver_a", "action": "reject",
            "trip_id": "TR-" + "33" * 16, "payload": {"request_ms": 1000},
            "ttl_remaining_ms": 5000,
        }, time.monotonic(), async_reply=False)
        self.assertEqual(len(sent_replies), 1)
        self.assertFalse(sent_replies[0]["ok"])
        self.assertTrue(sent_replies[0].get("device_offline"))
        self.assertIs(sent_replies[0].get("collector_available"), False)
        self.assertIs(sent_replies[0].get("outcome_unknown"), False)

    def test_stale_running_batch_does_not_emit_premature_trip_ended(self):
        emitted = []
        store = CloudStore(self.cloud_dir, self.secret, on_event=lambda k, d: emitted.append((k, d)))
        tid = "TR-" + "44" * 16
        ev1 = {
            "id": 1, "t_ms": 100, "kind": "SHOCK", "level": "HIGH", "detail": "冲击1",
            "parent1": None, "parent2": None, "peak_g": 2.1, "peak_ms": 100,
        }
        ev2 = {
            "id": 2, "t_ms": 200, "kind": "CLOSE", "level": "INFO", "detail": "合盖",
            "parent1": None, "parent2": None, "peak_g": None, "peak_ms": None,
        }
        # 终态第一批（尚未传完事件）
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid, "status": "COMPLETED", "last_t_ms": 200, "scenario": "manual"},
            "events": [ev1], "diagnostics": [], "events_complete": False,
        })
        # 迟到的旧 RUNNING 批次（自带 events_complete=True）不得提前触发 trip_ended
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid, "status": "RUNNING", "last_t_ms": 100, "scenario": "manual"},
            "events": [], "diagnostics": [], "events_complete": True,
        })
        self.assertEqual([k for k, _ in emitted], ["trip_event"])

        # 终态最后一批到达后才触发唯一一次 trip_ended，且顺序在剩余事件之后
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid, "status": "COMPLETED", "last_t_ms": 200, "scenario": "manual"},
            "events": [ev2], "diagnostics": [], "events_complete": True,
        })
        self.assertEqual([k for k, _ in emitted], ["trip_event", "trip_event", "trip_ended"])

    def test_spoofed_device_monitoring_ignored_for_all_actors(self):
        store = CloudStore(self.cloud_dir, self.secret, command_ttl_s=0.05)
        tid = "TR-" + "55" * 16
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 100, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
            },
            "events": [], "diagnostics": [],
        })
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 100},
        })
        time.sleep(0.01)
        # pi4b-02 更新更晚且冒名声明同一已归属 pi4b-01 的行程
        store.heartbeat("pi4b-02", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 100},
        })
        for actor in ("shipper", "receiver_a"):
            st = store.status_for_actor(actor)
            self.assertEqual(st["device_id"], "pi4b-01")
            self.assertEqual(st["monitoring"]["trip_id"], tid)

        # 未入 trip_sync 时若两台在线设备均声称运行同一行程，状态展示同样忽略冲突声明
        tid_conflict = "TR-" + "56" * 16
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid_conflict, "scenario": "manual", "request_ms": 50},
        })
        store.heartbeat("pi4b-02", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid_conflict, "scenario": "manual", "request_ms": 50},
        })
        st_shipper = store.status_for_actor("shipper")
        self.assertNotIn("monitoring", st_shipper)

    def test_collector_unavailable_heartbeat_mode_and_db_migration(self):
        # 1. 无采集器冷启动上报 mode="unknown" 与 collector_available=False，不得伪装 simulator
        client = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret, collector=None)
        st_cold = client._local_status()
        self.assertEqual(st_cold["mode"], "unknown")
        self.assertFalse(st_cold["collector_available"])
        self.assertIsNone(st_cold["monitoring"])

        # 2. 曾连上 hardware 采集器后若临时失效，保留最近可信模式并置 collector_available=False
        class FlakyHardwareCollector:
            mode = "hardware"
            def __init__(self):
                self.fail = False
            def submit(self, cmd):
                if self.fail:
                    raise TimeoutError("collector busy")
                return {"ok": True, "mode": "hardware", "lid_closed": True, "monitoring": None}

        flaky = FlakyHardwareCollector()
        client_hw = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret, collector=flaky)
        ok_st = client_hw._local_status()
        self.assertEqual(ok_st["mode"], "hardware")
        self.assertTrue(ok_st["collector_available"])
        flaky.fail = True
        down_st = client_hw._local_status()
        self.assertEqual(down_st["mode"], "hardware")
        self.assertFalse(down_st["collector_available"])
        self.assertIsNone(down_st["monitoring"])

        # 3. 云端接受 unknown/collector_available=False，并立即拒绝远程审批
        store = CloudStore(self.cloud_dir, self.secret)
        tid = "TR-" + "66" * 16
        store.sync_trip("pi4b-01", {
            "trip": {"id": tid, "status": "RUNNING", "last_t_ms": 100, "scenario": "hardware",
                     "settings_json": json.dumps({"receiver_id": "receiver_a"})},
            "events": [], "diagnostics": [],
        })
        store.heartbeat("pi4b-01", {
            "mode": "unknown", "collector_available": False, "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "hardware", "request_ms": 100},
        })
        view = store.status_for_actor("shipper")
        self.assertTrue(view["device_online"])
        self.assertFalse(view["collector_available"])
        self.assertEqual(view["mode"], "unknown")
        self.assertNotIn("monitoring", view)
        relayed = store.relay_approval("receiver_a", "reject", {"trip_id": tid, "request_ms": 100})
        self.assertFalse(relayed["ok"])
        self.assertTrue(relayed.get("device_offline"))
        self.assertIs(relayed.get("collector_available"), False)

        # 4. 旧版 sync_state.sqlite（devices 表缺 collector_available 列）自动迁移且默认 True
        legacy_dir = self.cloud_dir / "legacy_devices"
        legacy_dir.mkdir()
        with closing(sqlite3.connect(legacy_dir / "sync_state.sqlite")) as db, db:
            db.execute(
                """CREATE TABLE devices (
                    device_id TEXT PRIMARY KEY, last_seen_utc TEXT NOT NULL, mode TEXT NOT NULL,
                    lid_closed INTEGER NOT NULL, active_trip_id TEXT, monitoring_json TEXT,
                    backlog_json TEXT, disk_free_bytes INTEGER
                )"""
            )
            db.execute(
                "INSERT INTO devices VALUES ('pi4b-old', '2026-12-19T00:00:00Z', 'hardware', 1, NULL, NULL, '{}', 1000)"
            )
        migrated = CloudStore(legacy_dir, self.secret)
        _, dev_info = migrated.check_device_online("pi4b-old")
        self.assertIsNotNone(dev_info)
        self.assertTrue(dev_info["collector_available"])

    def test_oversize_single_record_blocked_locally_without_infinite_413_loop(self):
        # 构造一个含单条超过 2 MiB 诊断记录的行程和一个正常行程
        bad_tid = "TR-" + "77" * 16
        good_tid = "TR-" + "78" * 16
        bad_path = _create_edge_trip(
            self.edge_dir, bad_tid, status="RUNNING",
            diagnostics=[{"t_ms": 100, "detail_json": json.dumps({"blob": "X" * (2 * 1024 * 1024 + 1024)})}],
        )
        _create_edge_trip(self.edge_dir, good_tid, status="RUNNING")

        sent_paths = []
        store = CloudStore(self.cloud_dir, self.secret)
        def transport(method, path, body, headers):
            sent_paths.append(path)
            if path == "/api/edge/heartbeat":
                return 200, store.heartbeat("pi4b-01", json.loads(body))
            if path == "/api/edge/sync/trip":
                return 200, store.sync_trip("pi4b-01", json.loads(body))
            return 200, {"ok": True}

        client = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret, transport=transport)
        with self.assertLogs("blackbox.edge_sync", level="ERROR") as logs:
            client.sync_once()
        self.assertTrue(any(bad_tid in line and "diagnostic" in line for line in logs.output))
        # 超限行程在本地被拦截，零次向云端发 /api/edge/sync/trip；正常行程已成功同步
        self.assertTrue(trip_path(self.cloud_dir, good_tid).is_file())
        self.assertFalse(trip_path(self.cloud_dir, bad_tid).is_file())
        self.assertEqual(sent_paths.count("/api/edge/sync/trip"), 1)
        blocked = client.cursor["trips"][bad_tid]["blocked_oversize"]
        self.assertEqual(blocked["kind"], "diagnostic")
        self.assertEqual(blocked["key"], 100)

        # 源文件未变时二次同步不再报错也不再发 HTTP 请求
        sent_paths.clear()
        client.sync_once()
        self.assertEqual(sent_paths.count("/api/edge/sync/trip"), 0)

        # 修复超限记录改变文件版本后，自动解除阻塞并完成同步
        with closing(sqlite3.connect(bad_path)) as db, db:
            db.execute("UPDATE diagnostics SET detail_json=? WHERE t_ms=100", (json.dumps({"ok": True}),))
        time.sleep(0.02)
        sent_paths.clear()
        client.sync_once()
        self.assertIsNone(client.cursor["trips"][bad_tid]["blocked_oversize"])
        self.assertTrue(trip_path(self.cloud_dir, bad_tid).is_file())

    def test_command_publish_after_commit(self):
        store = CloudStore(self.cloud_dir, self.secret, command_ttl_s=0.12)
        tid = "TR-" + "81" * 16
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 1000, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "sign_requested": 1, "request_ms": 500, "risk_ms": None,
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 1000, "request_ms": 500, "risk_ms": None},
        })

        # 1. INSERT 失败：数据库 0 行、内存 0 条待发、后续心跳 0 条下发，返回 unavailable=True, outcome_unknown=False
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute(
                "CREATE TRIGGER fail_cmd_insert BEFORE INSERT ON command_log "
                "BEGIN SELECT RAISE(ABORT, 'inject_insert_fail'); END;"
            )
        res_ins = store.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 500, "risk_ms": None})
        self.assertFalse(res_ins["ok"])
        self.assertTrue(res_ins.get("unavailable"))
        self.assertIs(res_ins.get("outcome_unknown"), False)
        self.assertNotIn("command_status", res_ins)
        self.assertEqual(len(store._pending), 0)
        with closing(sqlite3.connect(store.state_path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_cmd_insert")
        hb_after = store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 1200, "request_ms": 500, "risk_ms": None},
        })
        self.assertEqual(hb_after["commands"], [])

        # 2. 派发 UPDATE 失败（含同批第二条失败回滚整批）：数据库仍 PENDING、内存 dispatched 仍 False、不返回命令
        orig_open = store._open_state

        def insert_pending(cid):
            from blackbox.cloud import PendingCommand
            cmd = PendingCommand(
                cmd_id=cid, device_id="pi4b-01", actor="receiver_a", action="grant",
                trip_id=tid, payload={"request_ms": 500, "risk_ms": None},
                expires_at=time.monotonic() + 5.0,
            )
            with closing(orig_open()) as db, db:
                db.execute(
                    "INSERT INTO command_log (cmd_id, device_id, actor, action, trip_id, payload_json, created_utc, status) "
                    "VALUES (?, 'pi4b-01', 'receiver_a', 'grant', ?, '{}', '2026-12-21T00:00:00Z', 'PENDING')",
                    (cid, tid),
                )
            store._pending[cid] = cmd
            return cmd

        c1 = insert_pending("dispatch-cmd-1")
        c2 = insert_pending("dispatch-cmd-2")
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute(
                "CREATE TRIGGER fail_second_dispatch BEFORE UPDATE OF status ON command_log "
                "WHEN NEW.cmd_id = 'dispatch-cmd-2' AND NEW.status = 'DISPATCHED' "
                "BEGIN SELECT RAISE(ABORT, 'inject_dispatch_fail'); END;"
            )
        prev_epoch = store._device_epochs["pi4b-01"]
        with self.assertRaises(sqlite3.Error):
            store.heartbeat("pi4b-01", {
                "mode": "simulator", "lid_closed": True, "collector_available": True,
                "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 1400, "request_ms": 500, "risk_ms": None},
            })
        self.assertFalse(c1.dispatched)
        self.assertFalse(c2.dispatched)
        self.assertEqual(store._device_epochs["pi4b-01"], prev_epoch)
        with closing(sqlite3.connect(store.state_path)) as db, db:
            statuses = dict(db.execute("SELECT cmd_id, status FROM command_log WHERE cmd_id IN ('dispatch-cmd-1','dispatch-cmd-2')").fetchall())
            self.assertEqual(statuses, {"dispatch-cmd-1": "PENDING", "dispatch-cmd-2": "PENDING"})
            db.execute("DROP TRIGGER fail_second_dispatch")

        # 活跃行程不匹配或采集器不可用时不下发
        hb_mismatch = store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": False,
            "monitoring": None,
        })
        self.assertEqual(hb_mismatch["commands"], [])
        self.assertFalse(c1.dispatched)
        store._pending.clear()
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute("DELETE FROM command_log")

        # 3. 提交阶段 commit() 失败同样不得发布至 _pending
        class FailingCommitConn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    self._inner.rollback()
                    raise sqlite3.OperationalError("inject_commit_fail")
                return self._inner.__exit__(exc_type, exc, tb)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 1600, "request_ms": 500, "risk_ms": None},
        })
        store._open_state = lambda: FailingCommitConn(orig_open())
        try:
            res_commit = store.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 500, "risk_ms": None})
        finally:
            store._open_state = orig_open
        self.assertFalse(res_commit["ok"])
        self.assertTrue(res_commit.get("unavailable"))
        self.assertIs(res_commit.get("outcome_unknown"), False)
        self.assertEqual(len(store._pending), 0)

        # 4. 到期写库失败：不报 EXPIRED、禁止后续心跳再派发，库恢复后心跳补记 EXPIRED
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute(
                "CREATE TRIGGER fail_expire BEFORE UPDATE OF status ON command_log "
                "WHEN NEW.status IN ('EXPIRED', 'TIMEOUT') "
                "BEGIN SELECT RAISE(ABORT, 'inject_expire_fail'); END;"
            )
        res_exp = store.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 500, "risk_ms": None})
        self.assertFalse(res_exp["ok"])
        self.assertTrue(res_exp.get("unavailable"))
        self.assertIs(res_exp.get("outcome_unknown"), False)
        self.assertNotIn("command_status", res_exp)
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute("DROP TRIGGER fail_expire")
        # 即使数据库恢复，该命令已被标 expired_unlogged，心跳绝不派发且补记为 EXPIRED
        hb_recover = store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 2000, "request_ms": 500, "risk_ms": None},
        })
        self.assertEqual(hb_recover["commands"], [])
        self.assertEqual(len(store._pending), 0)
        with closing(sqlite3.connect(store.state_path)) as db:
            row = db.execute("SELECT status FROM command_log ORDER BY rowid DESC LIMIT 1").fetchone()
            self.assertEqual(row[0], "EXPIRED")

        # 5. complete_command 更新失败：事务回滚且不唤醒等待者
        c3 = insert_pending("complete-cmd-3")
        hb_disp = store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 2200, "request_ms": 500, "risk_ms": None},
        })
        self.assertEqual(len(hb_disp["commands"]), 1)
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute(
                "CREATE TRIGGER fail_complete BEFORE UPDATE OF status ON command_log "
                "WHEN NEW.cmd_id = 'complete-cmd-3' AND NEW.status = 'COMPLETED' "
                "BEGIN SELECT RAISE(ABORT, 'inject_complete_fail'); END;"
            )
        with self.assertRaises(sqlite3.Error):
            store.complete_command("pi4b-01", "complete-cmd-3", {"ok": True, "message": "granted"})
        self.assertFalse(c3.done.is_set())
        self.assertIn("complete-cmd-3", store._pending)
        with closing(sqlite3.connect(store.state_path)) as db, db:
            db.execute("DROP TRIGGER fail_complete")
        store.complete_command("pi4b-01", "complete-cmd-3", {"ok": True, "message": "granted"})
        self.assertTrue(c3.done.is_set())
        self.assertEqual(c3.result, {"ok": True, "message": "granted"})

    def test_nonce_replay_boundary_exact_window(self):
        from blackbox.cloud import sign_edge_request, sha256_bytes
        store = CloudStore(self.cloud_dir, self.secret)
        body = b'{"mode":"simulator"}'
        bhash = sha256_bytes(body)
        ts = "1700001300"
        nonce = "nonce-exact-boundary-01"
        sig = sign_edge_request(self.secret, "pi4b-01", "POST", "/api/edge/heartbeat", ts, nonce, bhash)
        headers = {
            "x-device-id": "pi4b-01",
            "x-timestamp": ts,
            "x-nonce": nonce,
            "x-body-sha256": bhash,
            "x-signature": sig,
        }
        self.assertEqual(store.verify_device(headers, "POST", "/api/edge/heartbeat", body, now=1700001000.0), "pi4b-01")
        with self.assertRaises(PermissionError):
            store.verify_device(headers, "POST", "/api/edge/heartbeat", body, now=1700001600.0)
        with self.assertRaises(PermissionError):
            store.precheck_device(headers, "POST", "/api/edge/heartbeat", now=1700001600.0)

    def test_late_reply_keeps_retry_budget_and_posix_preflight_failure_not_unknown(self):
        from unittest.mock import patch
        from blackbox.control import encode_request, REQUEST_LIMIT
        import blackbox.edge_sync as es_mod

        # 1. encode_request 统一 ensure_ascii=False，含最大长度非 BMP 发运信息仍 <= 4096 字节
        shipment = {"task": "\U0001f4e6" * 64, "instrument": "\U0001f52c" * 96, "notes": "\U0001f4dd" * 256}
        encoded = encode_request("tok." + "a" * 64, "start", trip_id="TR-" + "aa" * 16, shipment=shipment)
        self.assertLessEqual(len(encoded), REQUEST_LIMIT)
        self.assertTrue(encoded.endswith(b"\n"))

        # 2. 审批本地执行耗时超过 ttl_ms 后，回执仍享有独立有限重试预算（首次 503，第二次 200 成功）
        attempts = []

        def retry_transport(method, path, body, headers):
            attempts.append((path, json.loads(body)))
            if len(attempts) == 1:
                return 503, {"ok": False, "message": "temporary_503"}
            return 200, {"ok": True}

        class SlowCollector:
            mode = "simulator"

            def submit(self, cmd):
                time.sleep(0.08)
                return {"ok": True, "message": "granted_late"}

        client = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=SlowCollector(), transport=retry_transport, timeout_s=3.0,
        )
        client._execute_remote_command({
            "cmd_id": "late-retry-cmd-1",
            "actor": "receiver_a",
            "action": "grant",
            "trip_id": "TR-" + "82" * 16,
            "payload": {"request_ms": 500, "risk_ms": None},
            "ttl_remaining_ms": 40,  # 本地耗时 80ms > 40ms，结束时已过原 deadline
        }, time.monotonic(), async_reply=False)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1][1]["ok"], True)

        # 3. POSIX 分支下 Accounts.load 失败在发送前确定未执行：0 次 socket 发送，outcome_unknown=False
        replies = []

        def cap_transport(method, path, body, headers):
            replies.append(json.loads(body))
            return 200, {"ok": True}

        sock_calls = []
        client_posix = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            collector=None, transport=cap_transport,
        )
        fake_sock = self.edge_dir / ".control" / "collector.sock"
        fake_sock.parent.mkdir(parents=True, exist_ok=True)
        fake_sock.write_text("", encoding="utf-8")
        with patch.object(es_mod.os, "name", "posix"), \
             patch.object(es_mod.Accounts, "load", side_effect=OSError("bad_accounts")), \
             patch.object(es_mod, "_socket_request_with_timeout", side_effect=lambda *a, **k: sock_calls.append(a)):
            client_posix._execute_remote_command({
                "cmd_id": "posix-acc-err-1",
                "actor": "receiver_a",
                "action": "reject",
                "trip_id": "TR-" + "83" * 16,
                "payload": {"request_ms": 500},
                "ttl_remaining_ms": 5000,
            }, time.monotonic(), async_reply=False)
        self.assertEqual(len(sock_calls), 0)
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].get("device_offline"))
        self.assertTrue(replies[0].get("unavailable"))
        self.assertIs(replies[0].get("outcome_unknown"), False)

        # 4. 退避期间收到 stop 信号时立即做一次排空尝试而非直接丢弃
        drain_attempts = []

        def drain_transport(method, path, body, headers):
            drain_attempts.append(len(drain_attempts) + 1)
            if len(drain_attempts) == 1:
                return 503, {"ok": False, "message": "first_fail"}
            return 200, {"ok": True}

        stop_ev = Event()
        client_drain = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            transport=drain_transport, timeout_s=2.0,
        )
        t = Thread(
            target=lambda: (time.sleep(0.05), stop_ev.set()),
            daemon=True,
        )
        t.start()
        ok = client_drain._send_command_reply(
            "drain-backoff-1", {"ok": True}, time.monotonic() + 5.0, stop_event=stop_ev,
        )
        t.join()
        self.assertTrue(ok)
        self.assertEqual(len(drain_attempts), 2)

    def test_cloud_approval_freshness_model_and_active_trip_priority_over_slow_history(self):
        # 1. 云端新鲜度模型：online_timeout_s=1.0 时，元数据容忍 2*1.0=2.0s；监测停顿 1.0s 停审；events_incomplete 停审
        store = CloudStore(self.cloud_dir, self.secret, online_timeout_s=1.0, command_ttl_s=0.1)
        tid = "TR-" + "84" * 16
        base_t = time.monotonic()
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 1000, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "sign_requested": 1, "request_ms": 500, "risk_ms": None,
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 1000, "request_ms": 500, "risk_ms": None},
        }, now=base_t)
        st_ok = store.status_for_actor("receiver_a")
        self.assertEqual(st_ok["online_timeout_ms"], 1000)
        self.assertIsNone(st_ok["approval_block_reason"])
        self.assertGreater(st_ok["approval_valid_for_ms"], 0)

        # 元数据在 1.5s 未更新（仍小于 2*online_timeout_s=2.0s），而心跳与监测持续前进 -> 仍可审批
        with store.lock:
            mp = store._meta_progress[("pi4b-01", tid)]
            store._meta_progress[("pi4b-01", tid)] = mp[:-1] + (time.monotonic() - 1.5,)
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True, "collector_available": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "t_ms": 2000, "request_ms": 500, "risk_ms": None},
        })
        st_15 = store.status_for_actor("receiver_a")
        self.assertIsNone(st_15["approval_block_reason"])

        # 元数据超过 2*online_timeout_s (2.2s) 未前进 -> sync_lagging 停审，relay_approval 返回 503(unavailable)
        with store.lock:
            mp = store._meta_progress[("pi4b-01", tid)]
            store._meta_progress[("pi4b-01", tid)] = mp[:-1] + (time.monotonic() - 2.2,)
        st_lag = store.status_for_actor("receiver_a")
        self.assertEqual(st_lag["approval_block_reason"], "sync_lagging")
        res_lag = store.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 500, "risk_ms": None})
        self.assertFalse(res_lag["ok"])
        self.assertTrue(res_lag.get("unavailable"))
        self.assertEqual(res_lag.get("approval_block_reason"), "sync_lagging")

        # 补传 events_complete=False 时阻止审批（events_incomplete）
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 2000, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "sign_requested": 1, "request_ms": 500, "risk_ms": None,
            },
            "events": [], "diagnostics": [], "events_complete": False,
        })
        st_inc = store.status_for_actor("receiver_a")
        self.assertEqual(st_inc["approval_block_reason"], "events_incomplete")

        # 2. 边端有两趟慢历史采样时，每趟历史之间会重新推送活跃行程元数据，避免活跃行程被长历史阻塞
        tid_act = "TR-" + "85" * 16
        tid_h1 = "TR-" + "86" * 16
        tid_h2 = "TR-" + "87" * 16
        act_path = _create_edge_trip(self.edge_dir, tid_act, status="RUNNING", samples=[])
        _create_edge_trip(self.edge_dir, tid_h1, status="COMPLETED", samples=[_make_sample(0)])
        _create_edge_trip(self.edge_dir, tid_h2, status="COMPLETED", samples=[_make_sample(0)])

        order = []

        def seq_transport(method, path, body, headers):
            data = json.loads(body)
            if path == "/api/edge/sync/trip":
                tid_sent = data["trip"]["id"]
                order.append(("trip", tid_sent))
                return 200, {"ok": True, "trip_id": tid_sent, "events_total": 0, "max_event_id": 0, "last_diag_ms": -1}
            if path == "/api/edge/sync/samples":
                tid_sent = data["trip_id"]
                order.append(("samples", tid_sent))
                # 在第一趟历史采样期间推进活跃行程元数据，验证完成后立刻重推活跃行程元数据
                if tid_sent == tid_h1:
                    with closing(sqlite3.connect(act_path)) as db, db:
                        db.execute("UPDATE trip SET last_t_ms=500")
                return 200, {"ok": True, "trip_id": tid_sent, "ack_t_ms": 0, "sample_count": 1}
            return 200, {"ok": True}

        client = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret, transport=seq_transport)
        client._sync_all_trips(async_archive=True)
        # 活跃行程元数据排在第一，且在第一趟历史采样后立刻再次推送
        self.assertEqual(order[0], ("trip", tid_act))
        h1_idx = order.index(("samples", tid_h1))
        self.assertIn(("trip", tid_act), order[h1_idx + 1:])

    def test_sync_index_three_scalar_subqueries_and_fair_rotation_accounts_cache(self):
        # 1. used_nonces 过期清理走 idx_used_nonces_exp 索引
        store = CloudStore(self.cloud_dir, self.secret, online_timeout_s=5.0)
        with closing(store._open_state()) as db:
            plan = " ".join(str(r[-1]) for r in db.execute(
                "EXPLAIN QUERY PLAN DELETE FROM used_nonces WHERE expires_at < ?", (1000,)
            ))
        self.assertIn("idx_used_nonces_exp", plan)

        # 2. >500 条事件分块 IN 查询正常去重且不触发 SQLite 参数上限；三标量子查询对乱序/重复帧保持准确
        tid = "TR-" + "c1" * 16
        emitted = []
        store.on_event = lambda kind, data: emitted.append((kind, data))
        events = [
            {"id": i, "t_ms": i * 20, "kind": "SHOCK", "level": "WARN", "detail": "shock",
             "parent1": None, "parent2": None, "peak_g": 2.0, "peak_ms": i * 20}
            for i in range(1, 621)
        ]
        import blackbox.cloud as cloud_mod
        with patch.object(cloud_mod, "MAX_EVENTS_BATCH", 700):
            res1 = store.sync_trip("pi4b-01", {
                "trip": {
                    "id": tid, "status": "RUNNING", "last_t_ms": 12400, "scenario": "manual",
                    "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                    "shipment_json": json.dumps({"task": "CHUNK", "instrument": "IMU", "notes": ""}),
                },
                "events": events, "diagnostics": [], "events_complete": True,
            })
            self.assertEqual(res1["events_total"], 620)
            new_ev_count_1 = sum(1 for k, _ in emitted if k == "trip_event")
            self.assertEqual(new_ev_count_1, 620)
            # 重复重传同一批 620 条事件不再重复触发 trip_event
            store.sync_trip("pi4b-01", {
                "trip": {
                    "id": tid, "status": "RUNNING", "last_t_ms": 12400, "scenario": "manual",
                    "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                    "shipment_json": json.dumps({"task": "CHUNK", "instrument": "IMU", "notes": ""}),
                },
                "events": events, "diagnostics": [], "events_complete": True,
            })
            self.assertEqual(sum(1 for k, _ in emitted if k == "trip_event"), 620)

        # 三标量子查询：空批 -> 乱序 -> 重复
        r0 = store.sync_samples("pi4b-01", {"trip_id": tid, "samples": []})
        self.assertEqual((r0["sample_min_ms"], r0["sample_max_ms"], r0["sample_count"]), (None, None, 0))
        r1 = store.sync_samples("pi4b-01", {"trip_id": tid, "samples": [list(_make_sample(200)), list(_make_sample(100))]})
        self.assertEqual((r1["sample_min_ms"], r1["sample_max_ms"], r1["sample_count"]), (100, 200, 2))
        r2 = store.sync_samples("pi4b-01", {"trip_id": tid, "samples": [list(_make_sample(100)), list(_make_sample(50)), list(_make_sample(400))]})
        self.assertEqual((r2["sample_min_ms"], r2["sample_max_ms"], r2["sample_count"]), (50, 400, 4))

        # 3. 历史行程多批有界续传 + 跨轮公平轮转
        tid_a = "TR-" + "c2" * 16
        tid_b = "TR-" + "c3" * 16
        _create_edge_trip(self.edge_dir, tid_a, status="COMPLETED", samples=[_make_sample(i * 20) for i in range(10)])
        _create_edge_trip(self.edge_dir, tid_b, status="COMPLETED", samples=[_make_sample(i * 20) for i in range(10)])
        sample_seq = []

        def rot_transport(method, path, body, headers):
            data = json.loads(body)
            if path == "/api/edge/sync/trip":
                return 200, {"ok": True, "trip_id": data["trip"]["id"], "events_total": 0, "max_event_id": 0, "last_diag_ms": -1}
            if path == "/api/edge/sync/samples":
                sample_seq.append(data["trip_id"])
                return 200, {"ok": True, "trip_id": data["trip_id"], "ack_t_ms": data["samples"][-1][0], "sample_count": len(data["samples"])}
            return 200, {"ok": True}

        client = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret, batch_size=2, transport=rot_transport)
        r_round1 = client._sync_all_trips(max_sample_batches=2)
        self.assertEqual(r_round1["samples"], 8)  # 两趟各推 2 批 * 2 帧 = 8 帧
        first_round_order = [sample_seq[0], sample_seq[2]]
        sample_seq.clear()
        client._sync_all_trips(max_sample_batches=2)
        second_round_order = [sample_seq[0], sample_seq[2]]
        self.assertEqual(first_round_order, list(reversed(second_round_order)))

        # 4. Accounts stat 缓存：未变更时复用，文件变更后重载
        from blackbox.accounts import Accounts, create_accounts
        create_accounts(self.edge_dir, {"shipper": "shipper-pass-01", "receiver_a": "receiver-pass-01", "visitor": "visitor-pass-01"})
        with patch.object(Accounts, "load", wraps=Accounts.load) as mock_load:
            a1 = client._get_accounts()
            a2 = client._get_accounts()
            self.assertIs(a1, a2)
            self.assertEqual(mock_load.call_count, 1)
            acc_file = self.edge_dir / "accounts.json"
            st = acc_file.stat()
            import os
            os.utime(acc_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
            a3 = client._get_accounts()
            self.assertEqual(mock_load.call_count, 2)
            self.assertIsNot(a1, a3)
            # 模拟同大小、同纳秒 mtime、更换 inode（五元组缓存键失效）并确认仍能为远程命令签发独立令牌
            from types import SimpleNamespace
            st_after = acc_file.stat()
            orig_stat = Path.stat
            fake_stat = SimpleNamespace(
                st_dev=st_after.st_dev,
                st_ino=st_after.st_ino + 1,
                st_mode=st_after.st_mode,
                st_mtime_ns=st_after.st_mtime_ns,
                st_size=st_after.st_size,
            )

            def stat_replace(self_path, *args, **kwargs):
                if self_path == acc_file:
                    return fake_stat
                return orig_stat(self_path, *args, **kwargs)

            with patch.object(Path, "stat", autospec=True, side_effect=stat_replace):
                a4 = client._get_accounts()
            self.assertEqual(mock_load.call_count, 3)
            self.assertIsNot(a3, a4)
            t1 = a4.issue_token("receiver_a")
            t2 = a4.issue_token("receiver_a")
            self.assertNotEqual(t1, t2)

    def test_stale_batch_after_restart_multi_batch_callback_and_locked_approval_recheck(self):
        """覆盖：#1-B 云端重启与六态版本矩阵、#1-A 每批采样/事件回调(含失败)、#14/#3 申请清除与锁内竞态复核及定位异常。"""
        # --- 1. #1-B 全部 6 个版本矩阵场景（含云端重启后首包收到旧批次） ---
        store = CloudStore(self.cloud_dir, self.secret, online_timeout_s=5.0)
        tid = "TR-" + "b2" * 16
        base_trip = {
            "id": tid, "name": "版本矩阵", "source": "simulator", "status": "RUNNING",
            "scenario": "manual", "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
            "sign_requested": 1, "request_ms": 1000, "risk_ms": None,
        }
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 2000, "request_ms": 1000, "risk_ms": None},
        })
        # 场景 1：2000ms 新版本不完整 -> 停审；随后 1000ms 迟到旧完整批次 -> 必须保持不完整停审
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000), "events": [], "diagnostics": [], "events_complete": False,
        })
        st_incomp = store.status_for_actor("receiver_a")
        self.assertEqual(st_incomp["approval_block_reason"], "events_incomplete")
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=1000), "events": [], "diagnostics": [], "events_complete": True,
        })
        st_still_incomp = store.status_for_actor("receiver_a")
        self.assertEqual(st_still_incomp["approval_block_reason"], "events_incomplete")

        # 场景 3：同版本 2000ms False -> True 允许推进并恢复审批
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000), "events": [], "diagnostics": [], "events_complete": True,
        })
        st_ready = store.status_for_actor("receiver_a")
        self.assertIsNone(st_ready["approval_block_reason"])
        mono_after_ready = store._meta_progress[("pi4b-01", tid)][-1]

        # 场景 2：2000ms 完整后收到 1000ms 迟到旧不完整批次 -> 保持完整可审且不刷新新鲜度
        time.sleep(0.03)
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=1000), "events": [], "diagnostics": [], "events_complete": False,
        })
        self.assertIsNone(store.status_for_actor("receiver_a")["approval_block_reason"])
        self.assertEqual(store._meta_progress[("pi4b-01", tid)][-1], mono_after_ready)

        # 场景 4：同版本 2000ms True -> False 禁止回退
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000), "events": [], "diagnostics": [], "events_complete": False,
        })
        self.assertIsNone(store.status_for_actor("receiver_a")["approval_block_reason"])

        # 场景 5：同版本重复完整批次不刷新新鲜度
        time.sleep(0.03)
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000), "events": [], "diagnostics": [], "events_complete": True,
        })
        self.assertEqual(store._meta_progress[("pi4b-01", tid)][-1], mono_after_ready)

        # 场景 6：云端重启后（_meta_progress 清空）首包收到迟到旧批次 1000ms -> 绝不登记为最新可信进度
        restarted = CloudStore(self.cloud_dir, self.secret, online_timeout_s=5.0)
        restarted.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 2000, "request_ms": 1000, "risk_ms": None},
        })
        restarted.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=1000), "events": [], "diagnostics": [], "events_complete": True,
        })
        self.assertNotIn(("pi4b-01", tid), restarted._meta_progress)
        self.assertEqual(restarted.status_for_actor("receiver_a")["approval_block_reason"], "sync_lagging")
        # 待当前版本 2000ms 到达后恢复可审
        restarted.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000), "events": [], "diagnostics": [], "events_complete": True,
        })
        self.assertIsNone(restarted.status_for_actor("receiver_a")["approval_block_reason"])

        # --- 2. #14/#3 现场清除申请（request_ms=None）、缺字段兼容、锁内竞态复核与定位设备异常 ---
        # 2a. 现场拒绝申请后心跳显式上报 request_ms=None（副本仍留旧 request_ms=1000）-> 直接拒，0 行入 command_log
        restarted.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 2050, "request_ms": None, "risk_ms": None},
        })
        r_cleared = restarted.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 1000, "risk_ms": None})
        self.assertFalse(r_cleared["ok"])
        with closing(restarted._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)

        # 2b. 缺 request_ms 键的老心跳仍严格匹配副本 request_ms，且 grant 严格校验 risk_ms（含 None）、reject 不验 risk_ms
        restarted.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 2100},
        })
        r_wrong_req = restarted.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 999, "risk_ms": None})
        self.assertFalse(r_wrong_req["ok"])
        r_wrong_risk = restarted.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 1000, "risk_ms": 500})
        self.assertFalse(r_wrong_risk["ok"])
        with closing(restarted._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)

        # 2c. 竞态窗口：前置检查通过后、持锁写 command_log 前被心跳清除 request_ms=None -> 锁内二次复核拦截，0 行入库
        restarted.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 2200, "request_ms": 1000, "risk_ms": None},
        })
        restarted.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2200, request_ms=1000, risk_ms=None),
            "events": [], "diagnostics": [], "events_complete": True,
        })
        orig_check = restarted._check_approval_versions
        race_fired = {"done": False}

        def race_hook(mon, meta, action, data):
            res = orig_check(mon, meta, action, data)
            if res is None and not race_fired["done"]:
                race_fired["done"] = True
                # 模拟前置检查刚通过后，现场拒绝并由心跳上报 request_ms=None
                restarted.heartbeat("pi4b-01", {
                    "mode": "simulator", "collector_available": True, "lid_closed": True,
                    "monitoring": {"trip_id": tid, "t_ms": 2250, "request_ms": None, "risk_ms": None},
                })
            return res

        with patch.object(restarted, "_check_approval_versions", side_effect=race_hook):
            r_race = restarted.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 1000, "risk_ms": None})
        self.assertFalse(r_race["ok"])
        with closing(restarted._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)

        # 2d. 定位设备开库失败 -> 返回 unavailable=True, outcome_unknown=False, 0 行入库
        with patch.object(restarted, "_locate_device_for_trip", side_effect=sqlite3.OperationalError("state db locked")):
            r_loc_err = restarted.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 1000, "risk_ms": None})
        self.assertFalse(r_loc_err["ok"])
        self.assertTrue(r_loc_err["unavailable"])
        self.assertFalse(r_loc_err["outcome_unknown"])
        self.assertNotIn("state db locked", r_loc_err["message"])
        with closing(restarted._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)

        # --- 3. #1-A 连续 4 批慢历史采样与失败路径：每批后均刷新活跃元数据，绝不触发 meta_only 递归 ---
        tid_act = "TR-" + "c1" * 16
        tid_hist = "TR-" + "c2" * 16
        _create_edge_trip(self.edge_dir, tid_act, status="RUNNING", samples=[_make_sample(i * 20) for i in range(2)])
        _create_edge_trip(self.edge_dir, tid_hist, status="COMPLETED", samples=[_make_sample(i * 20) for i in range(10)])
        act_path = trip_path(self.edge_dir, tid_act)
        act_meta_hits = []
        hist_batches = {"n": 0}

        def slow_four_batch_transport(method, path, body, headers, timeout=None):
            data = json.loads(body)
            if path == "/api/edge/sync/trip":
                t_obj = data["trip"]
                if t_obj["id"] == tid_act:
                    act_meta_hits.append(t_obj["last_t_ms"])
                return 200, {"ok": True, "trip_id": t_obj["id"], "events_total": 0, "max_event_id": 0, "last_diag_ms": -1}
            if path == "/api/edge/sync/samples" and data["trip_id"] == tid_hist:
                hist_batches["n"] += 1
                # 每批历史采样期间推进活跃行程时间，模拟慢网中边端持续采集
                with closing(sqlite3.connect(act_path)) as db, db:
                    db.execute("UPDATE trip SET last_t_ms=?", (5000 + hist_batches["n"] * 100,))
                if hist_batches["n"] == 3:
                    raise TimeoutError("simulated slow batch timeout")
                return 200, {"ok": True, "trip_id": tid_hist, "ack_t_ms": data["samples"][-1][0], "sample_count": len(data["samples"])}
            return 200, {"ok": True, "trip_id": data.get("trip_id"), "ack_t_ms": data["samples"][-1][0]}

        edge_multi = EdgeSyncClient(
            self.edge_dir, "http://cloud.local", "pi4b-01", self.secret,
            batch_size=2, transport=slow_four_batch_transport,
        )
        edge_multi._sync_all_trips(max_sample_batches=4)
        # 初始 5000 + 第 1 批(5100) + 第 2 批(5200) + 第 3 批失败后 finally 仍刷新(5300)
        self.assertEqual(act_meta_hits, [5000, 5100, 5200, 5300])

    def test_partial_two_db_commit_retry_keeps_events_incomplete_and_blocks_approval(self):
        """trip.sqlite 提交成功但 trip_sync 写入失败后，同版本重试不得从旧内存版本继承 events_complete=True。"""
        store = CloudStore(self.cloud_dir, self.secret, online_timeout_s=5.0)
        tid = "TR-" + "d4" * 16
        base_trip = {
            "id": tid, "name": "双库部分提交", "source": "simulator", "status": "RUNNING",
            "scenario": "manual",
            "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
            "shipment_json": json.dumps({"task": "PARTIAL", "instrument": "IMU", "notes": ""}),
            "sign_requested": 1, "request_ms": 1000, "risk_ms": None,
        }
        # 初始完整版本 1500ms：允许远程审批
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 1500, "request_ms": 1000, "risk_ms": None},
        })
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=1500), "events": [], "diagnostics": [], "events_complete": True,
        })
        self.assertIsNone(store.status_for_actor("receiver_a")["approval_block_reason"])

        # 心跳推进到 2000ms；首批 500/501 诊断在 trip.sqlite 提交后注入一次 trip_sync 写入失败
        store.heartbeat("pi4b-01", {
            "mode": "simulator", "collector_available": True, "lid_closed": True,
            "monitoring": {"trip_id": tid, "t_ms": 2000, "request_ms": 1000, "risk_ms": None},
        })
        orig_open_state = store._open_state
        injected = {"failed": False}

        class FailingStateProxy:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, params=()):
                if not injected["failed"] and "INSERT INTO trip_sync" in sql:
                    injected["failed"] = True
                    raise sqlite3.OperationalError("simulated trip_sync failure")
                return self._conn.execute(sql, params)

            def __enter__(self):
                self._conn.__enter__()
                return self

            def __exit__(self, *args):
                return self._conn.__exit__(*args)

            def close(self):
                return self._conn.close()

            def __getattr__(self, name):
                return getattr(self._conn, name)

        first_batch_diags = [{"t_ms": i, "detail_json": "{}"} for i in range(500)]
        with patch.object(store, "_open_state", side_effect=lambda: FailingStateProxy(orig_open_state())):
            with self.assertRaisesRegex(sqlite3.OperationalError, "simulated trip_sync failure"):
                store.sync_trip("pi4b-01", {
                    "trip": dict(base_trip, last_t_ms=2000),
                    "events": [],
                    "diagnostics": first_batch_diags,
                    "events_complete": False,
                })
        self.assertTrue(injected["failed"])
        with closing(open_readonly(trip_path(self.cloud_dir, tid))) as db:
            self.assertEqual(db.execute("SELECT last_t_ms FROM trip WHERE id=?", (tid,)).fetchone()[0], 2000)
        self.assertEqual(store._meta_progress[("pi4b-01", tid)][0], 1500)

        # 介于 mem_ver(1500) 与 db_ver(2000) 之间的迟到旧完整批次不得推进进度
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=1800), "events": [], "diagnostics": [], "events_complete": True,
        })
        self.assertEqual(store._meta_progress[("pi4b-01", tid)][0], 1500)

        # 以同一版本 2000ms 重试首批（events_complete=False）：必须停审且零派发、零命令日志
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000),
            "events": [],
            "diagnostics": first_batch_diags,
            "events_complete": False,
        })
        self.assertEqual(store._meta_progress[("pi4b-01", tid)][0], 2000)
        self.assertFalse(store._meta_progress[("pi4b-01", tid)][1])
        st_retry = store.status_for_actor("receiver_a")
        self.assertEqual(st_retry["approval_block_reason"], "events_incomplete")
        self.assertEqual(st_retry["approval_valid_for_ms"], 0)
        res_grant = store.relay_approval("receiver_a", "grant", {"trip_id": tid, "request_ms": 1000, "risk_ms": None})
        self.assertFalse(res_grant["ok"])
        self.assertTrue(res_grant["unavailable"])
        self.assertFalse(res_grant["outcome_unknown"])
        self.assertEqual(res_grant["approval_block_reason"], "events_incomplete")
        with closing(store._open_state()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)

        # 最后一批诊断到达（events_complete=True）后恢复可审
        store.sync_trip("pi4b-01", {
            "trip": dict(base_trip, last_t_ms=2000),
            "events": [],
            "diagnostics": [{"t_ms": 500, "detail_json": "{}"}],
            "events_complete": True,
        })
        st_done = store.status_for_actor("receiver_a")
        self.assertIsNone(st_done["approval_block_reason"])
        self.assertGreater(st_done["approval_valid_for_ms"], 0)

    def test_accounts_cache_rejects_posix_world_readable_mode_and_recovers(self):
        """POSIX 下 accounts.json 权限从 0600 改为 0604（其余 stat 字段不变）须拒绝加载，恢复 0600 后可用。"""
        import os
        from types import SimpleNamespace
        from blackbox import accounts as accounts_mod
        from blackbox.accounts import Accounts, create_accounts

        class FakePosixOs:
            name = "posix"

            def __getattr__(self, attr):
                return getattr(os, attr)

        create_accounts(self.edge_dir, {
            "shipper": "shipper-pass-01", "receiver_a": "receiver-pass-01", "visitor": "visitor-pass-01",
        })
        acc_file = self.edge_dir / "accounts.json"
        base_st = acc_file.stat()
        orig_stat = Path.stat
        current_mode = {"value": 0o100600}

        def stat_with_mode(self_path, *args, **kwargs):
            if self_path == acc_file:
                return SimpleNamespace(
                    st_dev=base_st.st_dev,
                    st_ino=base_st.st_ino,
                    st_mode=current_mode["value"],
                    st_mtime_ns=base_st.st_mtime_ns,
                    st_size=base_st.st_size,
                )
            return orig_stat(self_path, *args, **kwargs)

        client = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret)
        with (
            patch.object(accounts_mod, "os", FakePosixOs()),
            patch.object(Path, "stat", autospec=True, side_effect=stat_with_mode),
            patch.object(Accounts, "load", wraps=Accounts.load) as mock_load,
        ):
            loaded = client._get_accounts()
            self.assertEqual(mock_load.call_count, 1)

            current_mode["value"] = 0o100604
            with self.assertRaisesRegex(ValueError, "仅允许运行用户读写"):
                client._get_accounts()
            self.assertEqual(mock_load.call_count, 2)

            current_mode["value"] = 0o100600
            self.assertIs(client._get_accounts(), loaded)
            fresh = EdgeSyncClient(self.edge_dir, "http://cloud.local", "pi4b-01", self.secret)
            self.assertIsNot(fresh._get_accounts(), loaded)
            self.assertEqual(mock_load.call_count, 3)


if __name__ == "__main__":
    unittest.main()
