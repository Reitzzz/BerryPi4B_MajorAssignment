from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import csv
from io import TextIOWrapper
import json
import sqlite3
from uuid import uuid4
import zipfile

from .engine import RAW_FIELDS, TripMonitor
from .monitoring import report_lines as monitoring_lines


SCHEMA = """
CREATE TABLE trip (id TEXT PRIMARY KEY, name TEXT, source TEXT, replayed_utc TEXT,
                   settings_json TEXT, baseline_c REAL, reference_json TEXT);
CREATE TABLE samples (
    t_ms INTEGER PRIMARY KEY, ax_g REAL, ay_g REAL, az_g REAL, temp_c REAL,
    lid_open INTEGER, button_pressed INTEGER, grant_actor TEXT,
    total_g REAL, tilt_deg REAL, delta_c REAL, decision_json TEXT,
    phase TEXT, led TEXT, buzzer INTEGER);
CREATE INDEX samples_valid_temp ON samples(t_ms) WHERE temp_c IS NOT NULL;
CREATE TABLE events (
    id INTEGER PRIMARY KEY, t_ms INTEGER NOT NULL REFERENCES samples(t_ms),
    kind TEXT NOT NULL, level TEXT NOT NULL, detail TEXT NOT NULL,
    parent1 INTEGER REFERENCES events(id), parent2 INTEGER REFERENCES events(id),
    peak_g REAL, peak_ms INTEGER REFERENCES samples(t_ms));
"""

SAMPLE_FIELDS = (*RAW_FIELDS, "total_g", "tilt_deg", "delta_c", "decision_json", "phase", "led", "buzzer")
EVENT_FIELDS = ("id", "t_ms", "kind", "level", "detail", "parent1", "parent2", "peak_g", "peak_ms")
SAMPLE_INSERT = f"INSERT INTO samples VALUES ({', '.join('?' for _ in SAMPLE_FIELDS)})"
EVENT_INSERT = f"INSERT INTO events VALUES ({', '.join(f':{field}' for field in EVENT_FIELDS)})"


def write_replay(db, name, source, monitor, samples):
    trip_id = f"TR-{uuid4().hex}"
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    with db:
        db.execute(
            "INSERT INTO trip VALUES (?, ?, ?, ?, ?, ?, ?)",
            (trip_id, name, source, datetime.now(timezone.utc).isoformat(),
             json.dumps(asdict(monitor.cfg)), monitor.baseline, json.dumps(monitor.reference)),
        )
        db.executemany(SAMPLE_INSERT, samples)
        db.executemany(EVENT_INSERT, monitor.events)
    return trip_id


def verify_replay(db, frames, settings):
    monitor = TripMonitor(settings)
    fields = SAMPLE_FIELDS if has_decisions(db) else ["NULL" if f == "decision_json" else f for f in SAMPLE_FIELDS]
    rows = db.execute(f"SELECT {', '.join(fields)} FROM samples ORDER BY t_ms")
    for frame, row in zip(frames, rows, strict=True):
        if monitor.feed(frame) != tuple(row):
            raise ValueError(f"回放采样与 SQLite 不符，行程毫秒 {frame.t_ms}")
    if monitor.last_t is None:
        raise ValueError("行程需要至少一帧输入")
    events = db.execute(f"SELECT {', '.join(EVENT_FIELDS)} FROM events ORDER BY id")
    for event, row in zip(monitor.events, events, strict=True):
        if tuple(event[key] for key in EVENT_FIELDS) != tuple(row):
            raise ValueError(f"回放事件与 SQLite 不符，事件编号 {event['id']}")


def has_decisions(db):
    return any(row[1] == "decision_json" for row in db.execute("PRAGMA table_info(samples)"))


def csv_tables(db):
    fields = (*RAW_FIELDS, "decision_json") if has_decisions(db) else RAW_FIELDS
    yield "samples", fields, "t_ms"
    yield "events", EVENT_FIELDS, "id"
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='diagnostics' AND type='table'").fetchone():
        yield "diagnostics", ("t_ms", "detail_json"), "t_ms"


def write_table(db, table, fields, order, stream):
    writer = csv.writer(stream)
    writer.writerow(fields)
    writer.writerows(db.execute(f"SELECT {', '.join(fields)} FROM {table} ORDER BY {order}"))


def write_csvs(db, out):
    for table, fields, order in csv_tables(db):
        with (out / f"{table}.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            write_table(db, table, fields, order, stream)


def reading(value, unit):
    return "无有效读数" if value is None else f"{value:.2f} {unit}"


def render_report(db, trip_id, input_name, input_type, trip_settings, *, include_actors=False):
    first, last, peak, max_tilt, tmin, tmax, sample_count = db.execute("""
        SELECT MIN(t_ms), MAX(t_ms), MAX(total_g), MAX(tilt_deg), MIN(temp_c), MAX(temp_c), COUNT(*)
        FROM samples
    """).fetchone()
    counts = Counter(dict(db.execute("SELECT kind, COUNT(*) FROM events GROUP BY kind")))
    timeline = db.execute("SELECT id, t_ms, kind, level, parent1, parent2, peak_g, peak_ms FROM events ORDER BY id").fetchall()
    duration_s = (last - first) / 1000 if sample_count else 0
    report_lines = [
        "# 运输记录报告", "", f"运输任务 {trip_id}  ", f"输入 {input_type} / {input_name}  ",
        f"指定收货人 {trip_settings.receiver_id}  ",
        f"记录时长 {duration_s:.2f} s，采样帧 {sample_count}。", "",
        "| 指标 | 本趟结果 |", "|---|---|",
        f"| 已采合加速度峰值 | {reading(peak, 'g')} |",
        f"| 最大有效倾角 | {reading(max_tilt, '°')} |",
        f"| 最低 / 最高温度 | {reading(tmin, '°C')} / {reading(tmax, '°C')} |",
        f"| 冲击 / 持续倾斜 / 疑似失重次数 | {counts['SHOCK']} / {counts['TILT']} / {counts['LOW_G']} |",
        f"| 现场签收请求 / 授权 / 主动拒绝 / 未生效 / 请求到期 | {counts['SIGN_REQUEST']} / {counts['GRANT']} / {counts['REJECT']} / {counts['GRANT_DENIED']} / {counts['REQUEST_EXPIRED']} |",
        f"| 开始或恢复观测时已开盖（未观察到开盖沿） | {counts['OPEN_OBSERVED']} |",
        f"| 由收货人账号授权的开盖 / 无许可开盖次数 | {counts['OPEN_OK']} / {counts['OPEN_UNAUTH']} |",
        f"| 温升 / 组合告警次数 | {counts['TEMP_RISE']} / {counts['SHOCK_TILT'] + counts['OPEN_TEMP']} |",
        "", "## 事件时间线", "", "| 编号 | 行程秒 | 事件 | 级别 | 父事件 | 已采冲击峰值 |", "|---|---:|---|---|---|---|",
    ]
    for eid, t, kind, level, p1, p2, event_peak, peak_t in timeline:
        parents = f"#{p1}、#{p2}" if p1 is not None else "—"
        crest = f"{event_peak:.2f} g @ {peak_t/1000:.2f} s" if event_peak is not None else "—"
        report_lines.append(f"| {eid} | {t/1000:.2f} | {kind} | {level} | {parents} | {crest} |")
    if not timeline:
        report_lines.append("| — | — | 本趟未触发事件 | — | — | — |")
    report_lines.extend(monitoring_lines(db, trip_settings))
    if include_actors:
        metadata = dict(db.execute("SELECT * FROM trip").fetchone())
        if metadata.get("hardware_json"):
            report_lines.extend(["", "## 采集配置", "", "声光列记录软件命令，实际灯鸣须结合现场验收。",
                                 "", "```json", json.dumps(json.loads(metadata["hardware_json"]),
                                                         ensure_ascii=False, indent=2), "```",
                                 "", "温度交接延迟、覆盖次数和通道缺测原因见 diagnostics.csv。"])
        grants = db.execute("""
            SELECT e.id, e.t_ms, e.kind, s.grant_actor
            FROM events AS e JOIN samples AS s ON s.t_ms = e.t_ms
            WHERE e.kind IN ('GRANT', 'REJECT', 'GRANT_DENIED') ORDER BY e.id
        """).fetchall()
        if grants:
            report_lines.extend([
                "", "## 开盖授权记录", "", "| 事件编号 | 行程秒 | 结果 | grant_actor |",
                "|---|---:|---|---|",
            ])
            for event_id, t_ms, kind, actor in grants:
                report_lines.append(f"| {event_id} | {t_ms/1000:.2f} | {kind} | {actor} |")
    report_lines.extend(["", "![行程曲线](timeline.png)", ""])
    return "\n".join(report_lines)


class PlotEnvelope:
    """Keep the first, lowest, highest and last point of each time bucket."""

    def __init__(self):
        self.points = []
        self.first = self.low = self.high = self.last = None
        self.bucket = None

    def flush(self):
        if self.first is not None:
            self.points.extend(sorted({self.first, self.low, self.high, self.last}))
            self.first = None

    def add(self, bucket, t, value):
        if value is None:
            self.flush()
            if self.points and self.points[-1][1] is not None:
                self.points.append((t, None))
            return
        point = (t, value)
        if self.first is None or bucket != self.bucket:
            self.flush()
            self.first = self.low = self.high = point
            self.bucket = bucket
        elif value < self.low[1]:
            self.low = point
        elif value > self.high[1]:
            self.high = point
        self.last = point


def timeline_series(db, pixels):
    start, end = db.execute("SELECT (SELECT MIN(t_ms) FROM samples), (SELECT MAX(t_ms) FROM samples)").fetchone()
    envelopes = [PlotEnvelope() for _ in range(6)]
    switches = [[], []]
    if start is not None:
        span = end - start + 1
        rows = db.execute("""
            SELECT t_ms, ax_g, ay_g, az_g, total_g, tilt_deg, temp_c, lid_open, button_pressed
            FROM samples ORDER BY t_ms
        """)
        for row in rows:
            t = row[0]
            bucket = (t - start) * pixels // span
            for index, value in enumerate(row[1:7]):
                # 温度只在转换完成时有点，散点之间的空帧是正常采样节奏。
                if index != 5 or value is not None:
                    envelopes[index].add(bucket, t, value)
            for series, value in zip(switches, row[7:]):
                if not series or value != series[-1][1]:
                    series.append((t, value))
        for series in switches:
            if series[-1][0] != end:
                series.append((end, series[-1][1]))
    for envelope in envelopes:
        envelope.flush()
    return [envelope.points for envelope in envelopes], switches


def plot_xy(points, offset=0):
    return ([t / 1000 for t, _ in points], [v + offset if v is not None else None for _, v in points])


def timeline_figure(db, chart_label, input_type, settings, baseline):
    from matplotlib.figure import Figure

    analog, switches = timeline_series(db, pixels=1500)
    high_events = db.execute("SELECT t_ms, kind FROM events WHERE level = 'HIGH' ORDER BY id").fetchall()

    fig = Figure(figsize=(10, 7), layout="constrained")
    axes = fig.subplots(4, 1, sharex=True)
    fig.suptitle(f"Transport record  /  {chart_label}  /  {input_type}", x=0.08, ha="left")
    for points, name, color in zip(analog[:3], ("X", "Y", "Z"), ("#ad7747", "#869143", "#7593af")):
        axes[0].plot(*plot_xy(points), color=color, linewidth=1, label=name)
    axes[0].plot(*plot_xy(analog[3]), color="#18556d", linewidth=1.5, label="Total")
    axes[0].legend(loc="upper left", ncol=4, fontsize=8, frameon=False)
    axes[0].axhline(settings.shock_g, color="#b04d22", linestyle="--", linewidth=0.9)
    axes[0].set_ylabel("Accel (g)")
    axes[1].plot(*plot_xy(analog[4]), color="#41682a")
    axes[1].axhline(settings.tilt_deg, color="#b04d22", linestyle="--", linewidth=0.9)
    axes[1].set_ylabel("Tilt (deg)")
    if analog[5]:
        axes[2].scatter(*plot_xy(analog[5]), s=16, color="#a75527")
    if baseline is not None:
        axes[2].axhline(baseline + settings.rise_c, color="#b04d22", linestyle="--", linewidth=0.9)
    axes[2].set_ylabel("Temp (°C)")
    axes[3].step(*plot_xy(switches[0]), where="post", color="#18556d")
    axes[3].step(*plot_xy(switches[1], offset=2), where="post", color="#745185")
    axes[3].set_yticks([0, 1, 2, 3], ["Closed", "Open", "Released", "Pressed"])
    axes[3].set_ylim(-0.3, 3.3)
    axes[3].set_xlabel("Trip time (s)")
    for ax in axes:
        ax.grid(axis="y", alpha=0.18)
        for t, _ in high_events:
            ax.axvline(t / 1000, color="#75407c", linestyle=":", linewidth=1)
    for t, kind in high_events:
        axes[0].annotate(kind, xy=(t / 1000, 0.96), xycoords=("data", "axes fraction"),
                         xytext=(4, 0), textcoords="offset points", fontsize=8, va="top")
    return fig


def make_archive(out, *, csv_db=None, compresslevel=6):
    archive = out / "evidence.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=compresslevel) as bundle:
        for filename in ("trip.sqlite", "timeline.png", "report.md"):
            bundle.write(out / filename, arcname=filename)
        if csv_db is None:
            for name in ("samples.csv", "events.csv", "diagnostics.csv"):
                if name != "diagnostics.csv" or (out / name).is_file():
                    bundle.write(out / name, arcname=name)
        else:
            for table, fields, order in csv_tables(csv_db):
                with bundle.open(f"{table}.csv", "w", force_zip64=True) as member:
                    with TextIOWrapper(member, encoding="utf-8-sig", newline="") as stream:
                        write_table(csv_db, table, fields, order, stream)
    return archive
