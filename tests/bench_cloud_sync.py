"""云端同步热点路径基准脚本（#13）：测量大库 sync_samples / used_nonces / sync_trip 耗时。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from time import perf_counter
from uuid import uuid4

from blackbox.cloud import CloudStore, SAMPLE_FIELDS
from blackbox.storage import trip_path


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * ratio)))
    return ordered[idx]


def bench_samples(base_rows: int = 100_000, batches: int = 20, batch_size: int = 500) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = CloudStore(root, b"bench-secret-key-32bytes-minimum!", online_timeout_s=5.0)
        tid = "TR-" + "11" * 16
        store.sync_trip("pi4b-bench", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 0, "scenario": "hardware",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "shipment_json": json.dumps({"task": "BENCH", "instrument": "IMU", "notes": ""}),
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })
        path = trip_path(root, tid)
        cols = ", ".join(SAMPLE_FIELDS)
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany(
                f"INSERT INTO samples ({cols}) "
                "VALUES (?, 0.0, 0.0, 1.0, 22.0, 0, 0, 0.0, 1.0, 0.0, 0.0, 0, 'ARMED', 'GREEN', 0)",
                [(i * 20,) for i in range(base_rows)],
            )
        times_ms = []
        base_t = base_rows * 20
        for b in range(batches):
            rows = [
                [base_t + (b * batch_size + i) * 20, 0.0, 0.0, 1.0, 22.0, 0, 0, 0.0, 1.0, 0.0, 0.0, 0, "ARMED", "GREEN", 0]
                for i in range(batch_size)
            ]
            t0 = perf_counter()
            res = store.sync_samples("pi4b-bench", {"trip_id": tid, "samples": rows})
            times_ms.append((perf_counter() - t0) * 1000.0)
            assert res["sample_count"] == base_rows + (b + 1) * batch_size
        return {
            "base_rows": base_rows, "batches": batches, "batch_size": batch_size,
            "p50_ms": round(_percentile(times_ms, 0.50), 2),
            "p95_ms": round(_percentile(times_ms, 0.95), 2),
            "total_ms": round(sum(times_ms), 2),
        }


def bench_nonces(expired_rows: int = 10_000, calls: int = 200) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = CloudStore(root, b"bench-secret-key-32bytes-minimum!", online_timeout_s=5.0)
        with closing(store._open_state()) as db, db:
            db.executemany(
                "INSERT INTO used_nonces (nonce, expires_at) VALUES (?, ?)",
                [(f"old-{i}", 100 + (i % 50)) for i in range(expired_rows)],
            )
        times_ms = []
        for i in range(calls):
            now = 200 if i == 0 else 1000 + i
            t0 = perf_counter()
            store.consume_nonce(f"new-{uuid4().hex}", now=now)
            times_ms.append((perf_counter() - t0) * 1000.0)
        return {
            "expired_rows": expired_rows, "calls": calls,
            "first_call_ms": round(times_ms[0], 2),
            "p50_ms": round(_percentile(times_ms[1:], 0.50), 2),
            "p95_ms": round(_percentile(times_ms[1:], 0.95), 2),
            "total_ms": round(sum(times_ms), 2),
        }


def bench_events(base_events: int = 10_000, batches: int = 50, batch_size: int = 100) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = CloudStore(root, b"bench-secret-key-32bytes-minimum!", online_timeout_s=5.0)
        tid = "TR-" + "22" * 16
        store.sync_trip("pi4b-bench", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 0, "scenario": "hardware",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "shipment_json": json.dumps({"task": "BENCH-EV", "instrument": "IMU", "notes": ""}),
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })
        path = trip_path(root, tid)
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany(
                "INSERT INTO events (id, t_ms, kind, level, detail, parent1, parent2, peak_g, peak_ms) "
                "VALUES (?, ?, 'SHOCK', 'WARN', 'shock', NULL, NULL, 2.0, ?)",
                [(i + 1, i * 100, i * 100) for i in range(base_events)],
            )
        times_ms = []
        for b in range(batches):
            start_id = base_events + b * batch_size + 1
            evs = [
                {"id": start_id + i, "t_ms": (start_id + i) * 100, "kind": "SHOCK", "level": "WARN",
                 "detail": "shock", "parent1": None, "parent2": None, "peak_g": 2.1, "peak_ms": (start_id + i) * 100}
                for i in range(batch_size)
            ]
            t0 = perf_counter()
            store.sync_trip("pi4b-bench", {
                "trip": {
                    "id": tid, "status": "RUNNING", "last_t_ms": (start_id + batch_size) * 100,
                    "scenario": "hardware",
                    "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                    "shipment_json": json.dumps({"task": "BENCH-EV", "instrument": "IMU", "notes": ""}),
                },
                "events": evs, "diagnostics": [], "events_complete": True,
            })
            times_ms.append((perf_counter() - t0) * 1000.0)
        return {
            "base_events": base_events, "batches": batches, "batch_size": batch_size,
            "p50_ms": round(_percentile(times_ms, 0.50), 2),
            "p95_ms": round(_percentile(times_ms, 0.95), 2),
            "total_ms": round(sum(times_ms), 2),
        }


def main():
    report = {
        "samples": bench_samples(),
        "nonces": bench_nonces(),
        "events": bench_events(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
