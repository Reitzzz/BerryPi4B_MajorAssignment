from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic

from .engine import FrameUpdate, Settings
from .evidence import (
    EVENT_INSERT, SAMPLE_INSERT, SCHEMA, make_archive, render_html_report, render_report, timeline_figure,
)
from .verify import ensure_device_keypair


LOG = logging.getLogger(__name__)
TRIP_ID = re.compile(r"TR-[0-9a-f]{32}")


def add_storage_options(parser):
    parser.add_argument("--commit-window-ms", type=int, choices=(100, 500), default=100,
                        help="普通采样的最长攒批等待，默认 100 ms，500 ms 为减少写入的试验档")
    parser.add_argument("--zip-level", type=int, choices=(1, 3, 6), default=6,
                        help="证据包 DEFLATE 压缩级别，默认 6，较低级别可用于比较打包和传输耗时")


def scenario_name(scenario):
    return {"demo": "固定行程回放", "manual": "手动仿真", "hardware": "传感器实测",
            "experiment": "隔离实验"}[scenario]


def scenario_from_trip(trip):
    if "scenario" in trip.keys():
        return trip["scenario"]
    if trip["source"] == "simulator":
        return {"手动仿真": "manual", "固定行程回放": "demo"}.get(trip["name"])
    return None


def settings_from_trip(trip):
    return Settings(**json.loads(trip["settings_json"]))


def can_read_trip(actor, trip):
    if actor == "shipper":
        return True
    if actor != "receiver_a" or trip.get("scenario") == "experiment" or not trip.get("settings_json"):
        return False
    try:
        config = json.loads(trip["settings_json"])
    except (ValueError, TypeError):
        return False
    return isinstance(config, dict) and config.get("receiver_id") == actor


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def open_readonly(path):
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=3)
    connection.row_factory = sqlite3.Row
    return connection


def trip_path(data_dir, trip_id):
    return data_dir / "trips" / trip_id / "trip.sqlite"


def read_trip(db):
    return db.execute("SELECT * FROM trip").fetchone()


def history_revision(path):
    revision = []
    for file in (path, path.with_name(path.name + "-wal"), path.with_suffix(".error")):
        try:
            stat = file.stat()
        except FileNotFoundError:
            revision.append(None)
        else:
            revision.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return tuple(revision)


@lru_cache(maxsize=256)
def history_event_counts(path, revision):
    with closing(open_readonly(path)) as db:
        return db.execute("SELECT kind, COUNT(*) AS count FROM events GROUP BY kind ORDER BY kind").fetchall()


SHIPMENT_LIMITS = {"task": 64, "instrument": 96, "notes": 256}


def parse_shipment_json(raw):
    """解析并校验 trip.shipment_json：空值视为历史无资料，非空须为合法 JSON 对象。"""
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, str):
        raise ValueError("发运信息格式无效")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("发运信息须为 JSON 对象")
    for key, limit in SHIPMENT_LIMITS.items():
        if key in parsed and parsed[key] is not None:
            if not isinstance(parsed[key], str) or len(parsed[key]) > limit:
                raise ValueError(f"发运信息字段 {key} 无效")
    return parsed


def load_trip_metadata(path):
    trip_id = path.parent.name
    with closing(open_readonly(path)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise ValueError(f"不支持的行程数据库版本 {version}")
        row = read_trip(db)
        if row is None:
            raise ValueError("缺少行程元数据")
        trip = dict(row)
        if trip.get("id") != trip_id or not isinstance(trip.get("name"), str):
            raise ValueError("行程编号或名称无效")
        parse_shipment_json(trip.get("shipment_json"))
    failure = path.with_suffix(".error")
    if failure.is_file() and trip.get("status") == "RUNNING":
        trip.update(status="INTERRUPTED", error=failure.read_text(encoding="utf-8"))
    return trip


def list_trips(data_dir, cache=None):
    trips = []
    for path in (data_dir / "trips").glob("TR-*/trip.sqlite"):
        trip_id = path.parent.name
        if not TRIP_ID.fullmatch(trip_id):
            continue
        try:
            if cache is not None:
                revision = history_revision(path)
                cached = cache.get(path)
                if cached is not None and cached[0] == revision:
                    trips.append(cached[1])
                    continue
            trip = load_trip_metadata(path)
            if cache is not None and trip.get("status") != "RUNNING":
                cache[path] = revision, trip
        except (OSError, ValueError, sqlite3.Error) as error:
            trip = {"id": trip_id, "name": "行程数据库", "status": "UNREADABLE", "error": str(error)}
        trips.append(trip)
    if cache is not None:
        present = {trip["id"] for trip in trips}
        for path in list(cache):
            if path.parent.name not in present:
                del cache[path]
    return sorted(trips, key=lambda row: row.get("started_utc") or row.get("replayed_utc") or "", reverse=True)


@contextmanager
def own_data_dir(data_dir):
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and data_dir.stat().st_mode & 0o022:
        raise ValueError("采集数据目录不得允许其他用户写入")
    with closing(sqlite3.connect(data_dir / "collector.lock", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if str(error) == "database is locked":
                raise RuntimeError("此数据目录已有采集进程") from error
            raise
        yield


def recover_interrupted(data_dir):
    for trip in list_trips(data_dir):
        path = trip_path(data_dir, trip["id"])
        failure = path.with_suffix(".error")
        # 只处理真正停在运行态的库，或仍有写盘失败侧车的库；历史中断行程不再重写。
        if trip.get("status") != "RUNNING" and not failure.is_file():
            continue
        try:
            with closing(sqlite3.connect(path, timeout=3)) as db, db:
                db.execute("UPDATE trip SET status='INTERRUPTED', error=? WHERE status='RUNNING'",
                           (trip.get("error") or "采集进程在完成行程前停止",))
                if "request_ms" in trip:
                    db.execute("UPDATE trip SET sign_requested=0, request_ms=NULL, grant_until_ms=-1 "
                               "WHERE status='INTERRUPTED'")
            failure.unlink(missing_ok=True)
        except (OSError, sqlite3.Error) as error:
            # 单个历史库修不好不应阻断本次启动；本趟行程的状态由写端单独报告。
            LOG.warning("行程 %s 的中断标记未更新：%s", trip["id"], error)


_plot_lock = Lock()


def _resolve_device_key_root(path: Path) -> Path:
    if path.parent.parent.name == "trips":
        candidate = path.parents[2]
        if candidate.name == "experiments":
            return path.parents[3]
        return candidate
    return path.parent


def archive_trip(path, *, zip_level=6, key_root=None):
    device_root = key_root if key_root is not None else _resolve_device_key_root(path)
    signing_key, key_id, _ = ensure_device_keypair(device_root)
    with TemporaryDirectory(prefix=".evidence-", dir=path.parent) as tmp:
        out = Path(tmp)
        with closing(open_readonly(path)) as live, closing(sqlite3.connect(out / "trip.sqlite")) as snapshot:
            if read_trip(live)["status"] != "COMPLETED":
                raise ValueError("仅已完成的行程可归档")
            live.backup(snapshot)
            snapshot.execute("PRAGMA journal_mode=DELETE")
            if snapshot.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("归档快照完整性检查失败")
            if snapshot.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("归档快照外键检查失败")
            snapshot.row_factory = sqlite3.Row
            metadata = read_trip(snapshot)
            trip_id, name, source, baseline = (metadata[key] for key in ("id", "name", "source", "baseline_c"))
            settings = settings_from_trip(metadata)
            report = render_report(snapshot, trip_id, name, source, settings, include_actors=True)
            with _plot_lock:
                figure = timeline_figure(snapshot, trip_id[:11], source, settings, baseline)
                figure.savefig(out / "timeline.png", dpi=150)
            png_bytes = (out / "timeline.png").read_bytes()
            html_report = render_html_report(
                snapshot, trip_id, name, source, settings,
                include_actors=True, timeline_png_bytes=png_bytes, device_key_id=key_id,
            )
            (out / "report.md").write_text(report, encoding="utf-8")
            (out / "report.html").write_text(html_report, encoding="utf-8")
            archive = make_archive(
                out, csv_db=snapshot, compresslevel=zip_level,
                trip_id=trip_id, signing_key=signing_key, key_id=key_id,
            )
        archive.replace(path.parent / "evidence.zip")


@dataclass(frozen=True)
class Record:
    update: FrameUpdate
    baseline: float | None
    reference: tuple | None
    sign_requested: bool
    grant_until: int
    diagnostics: dict = field(default_factory=dict)
    request_ms: int | None = None
    risk_ms: int | None = None


class TripWriter:
    def __init__(self, path, trip_id, settings, scenario, *, hardware_config=None, shipment=None,
                 zip_level=6, commit_window_ms=100):
        self.path = path
        self.trip_id = trip_id
        self.settings = settings
        self.scenario = scenario
        self.hardware_config = hardware_config
        self.shipment = shipment
        self.zip_level = zip_level
        self.batch_seconds = commit_window_ms / 1000
        self.batch_limit = 25 if commit_window_ms == 500 else 32
        self.queue = Queue(maxsize=500)
        self.ready = Future()
        self.finished = Future()
        self.stopping = Event()
        self.guard = Lock()
        self.complete = False
        self.error = None
        self.thread = Thread(target=self.run, name="trip-writer")
        self.thread.start()

    def record(self, record, reply=None):
        with self.guard:
            if self.stopping.is_set():
                raise RuntimeError("写入已停止")
            try:
                self.queue.put_nowait((record, reply))
            except Full as error:
                raise RuntimeError("写入队列已满，记录中断") from error

    def finish(self, complete, error=None):
        with self.guard:
            if not self.stopping.is_set():
                self.complete = complete
                self.error = error
                self.stopping.set()
                try:
                    self.queue.put_nowait(None)
                except Full:
                    # 满队列已有可读记录，写端无需唤醒。
                    pass

    def create(self, db):
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        with db:
            for column in (
                "status TEXT NOT NULL", "started_utc TEXT NOT NULL", "ended_utc TEXT",
                "last_commit_utc TEXT", "last_t_ms INTEGER", "sign_requested INTEGER NOT NULL DEFAULT 0",
                "grant_until_ms INTEGER", "error TEXT", "scenario TEXT NOT NULL", "hardware_json TEXT",
                "request_ms INTEGER", "risk_ms INTEGER", "shipment_json TEXT",
            ):
                db.execute(f"ALTER TABLE trip ADD COLUMN {column}")
            db.execute("PRAGMA user_version=1")
            db.execute("CREATE TABLE diagnostics (t_ms INTEGER PRIMARY KEY REFERENCES samples(t_ms), detail_json TEXT NOT NULL)")
            db.execute(
                """INSERT INTO trip (id, name, source, settings_json, status, started_utc, scenario, hardware_json,
                   shipment_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.trip_id, scenario_name(self.scenario), "hardware" if self.scenario == "hardware" else "simulator",
                 json.dumps(asdict(self.settings)), "RUNNING", utc_now(), self.scenario,
                 json.dumps(self.hardware_config) if self.hardware_config is not None else None,
                 json.dumps(self.shipment, ensure_ascii=False) if self.shipment else None),
            )

    def write_batch(self, db, batch):
        with db:
            db.executemany(SAMPLE_INSERT, (record.update.sample for record, _ in batch))
            db.executemany("INSERT INTO diagnostics VALUES (?, ?)",
                           ((record.update.sample[0], json.dumps(record.diagnostics, ensure_ascii=False))
                            for record, _ in batch if record.diagnostics))
            for record, _ in batch:
                db.executemany(EVENT_INSERT, record.update.new_events)
                db.executemany("UPDATE events SET peak_g=:peak_g, peak_ms=:peak_ms WHERE id=:id",
                               record.update.updated_events)
            last = batch[-1][0]
            db.execute(
                """UPDATE trip SET baseline_c=?, reference_json=?, last_commit_utc=?, last_t_ms=?,
                   sign_requested=?, grant_until_ms=?, request_ms=?, risk_ms=?""",
                (last.baseline, json.dumps(last.reference), utc_now(), last.update.sample[0],
                 last.sign_requested, last.grant_until, last.request_ms, last.risk_ms),
            )
        for _, reply in batch:
            if reply is not None:
                future, result = reply
                future.set_result(result)

    def publish(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            raise FileExistsError(f"行程库已存在：{self.path}")
        staging = self.path.with_suffix(".starting")
        try:
            self.remove_staging(staging)
            with closing(sqlite3.connect(staging, timeout=3)) as db:
                self.create(db)
            staging.rename(self.path)
        except (OSError, sqlite3.Error):
            try:
                self.remove_staging(staging)
            except OSError as error:
                LOG.error("无法清理未发布的行程库：%s", error)
            raise

    @staticmethod
    def remove_staging(staging):
        for suffix in ("", "-wal", "-shm", "-journal"):
            staging.with_name(staging.name + suffix).unlink(missing_ok=True)

    def run(self):
        batch = []
        created = False
        try:
            self.publish()
            created = True
            with closing(sqlite3.connect(self.path, timeout=3)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                self.ready.set_result(None)
                while not self.stopping.is_set() or not self.queue.empty():
                    item = self.queue.get()
                    if item is None:
                        break
                    batch = [item]
                    deadline = monotonic() + self.batch_seconds
                    while len(batch) < self.batch_limit:
                        record, reply = batch[-1]
                        if reply is not None or record.update.new_events or record.update.updated_events:
                            break
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            break
                        try:
                            item = self.queue.get(timeout=0 if self.stopping.is_set() else remaining)
                        except Empty:
                            break
                        if item is None:
                            break
                        batch.append(item)
                    self.write_batch(db, batch)
                    batch = []
                with db:
                    status = "COMPLETED" if self.complete else "INTERRUPTED"
                    db.execute("UPDATE trip SET status=?, ended_utc=?, error=?, "
                               "sign_requested=0, request_ms=NULL, grant_until_ms=-1",
                               (status, utc_now() if self.complete else None, self.error))
        # 任意异常都必须终结 Future：采集端靠 finished/ready 释放活跃行程，线程静默退会永久锁死。
        except Exception as error:
            LOG.warning(
                "行程写入异常（stage=%s）：%s",
                "write" if created else "create",
                type(error).__name__,
            )
            self.finish(False, str(error))
            while not self.queue.empty():
                item = self.queue.get_nowait()
                if item is not None:
                    batch.append(item)
            prefix = "记录中断" if created else "行程创建失败"
            for _, reply in batch:
                if reply is not None:
                    reply[0].set_result({
                        "ok": False,
                        "unavailable": True,
                        "outcome_unknown": False,
                        "message": f"{prefix}：{error}",
                    })
            if created:
                try:
                    with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                        db.execute("UPDATE trip SET status='INTERRUPTED', ended_utc=NULL, error=?, "
                                   "sign_requested=0, request_ms=NULL, grant_until_ms=-1", (str(error),))
                except sqlite3.Error:
                    # 主库不可写时让历史页仍能显示中断。
                    try:
                        self.path.with_suffix(".error").write_text(str(error), encoding="utf-8")
                    except OSError as report_error:
                        LOG.error("无法保存行程中断标记：%s", report_error)
            if not self.ready.done():
                self.ready.set_exception(error)
            self.finished.set_exception(error)
            return

        if self.complete:
            try:
                archive_trip(self.path, zip_level=self.zip_level)
            except Exception as error:
                self.finished.set_exception(error)
                return
        self.finished.set_result(status)
