import base64
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import csv
import hashlib
import html
import io
from io import BytesIO, TextIOWrapper
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
import zipfile

from .engine import RAW_FIELDS, TripMonitor
from .monitoring import from_database as monitoring_from_db, report_lines as monitoring_lines
from .verify import (
    BOUNDARY_NOTICE, CHAIN_NAME, MANIFEST_NAME, RULE_VERSION, SIGNATURE_NAME,
    build_event_chain, build_manifest_and_signature, parse_events_csv, serialize_canonical_json,
)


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


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def render_html_report(db, trip_id, input_name, input_type, trip_settings, *,
                       include_actors=False, timeline_png_bytes=None, device_key_id=None):
    """生成完全自包含、无外网依赖、包含监测盲区明细的 HTML 运输记录报告。"""
    first, last, peak, max_tilt, tmin, tmax, sample_count = db.execute("""
        SELECT MIN(t_ms), MAX(t_ms), MAX(total_g), MAX(tilt_deg), MIN(temp_c), MAX(temp_c), COUNT(*)
        FROM samples
    """).fetchone()
    counts = Counter(dict(db.execute("SELECT kind, COUNT(*) FROM events GROUP BY kind")))
    timeline = db.execute(
        "SELECT id, t_ms, kind, level, detail, parent1, parent2, peak_g, peak_ms FROM events ORDER BY id"
    ).fetchall()
    duration_s = (last - first) / 1000 if sample_count else 0.0

    monitor = monitoring_from_db(db, trip_settings)
    stats = monitor.summary()

    metadata = dict(db.execute("SELECT * FROM trip").fetchone())
    shipment = {}
    if metadata.get("shipment_json"):
        try:
            parsed_ship = json.loads(metadata["shipment_json"])
            if isinstance(parsed_ship, dict):
                shipment = parsed_ship
        except ValueError:
            shipment = {}

    blind_rows = []
    has_any_gap = False
    for key, label in (("imu", "IMU 姿态/冲击"), ("temperature", "箱内温度"), ("lid", "箱盖开关"), ("button", "签收按钮")):
        cov = stats["sensors"][key]["coverage"]
        ratio = "时长不足" if cov is None else f"{cov:.2%}"
        gaps = monitor.gaps[key]
        if gaps:
            has_any_gap = True
            gap_text = "；".join(f"[{a} ms, {b} ms)（{(b - a) / 1000:.2f} s）" for a, b in gaps)
        else:
            gap_text = "无未覆盖盲区"
        row_cls = " class='warn-row'" if gaps or (cov is not None and cov < 0.99) else ""
        blind_rows.append(
            f"<tr{row_cls}><td>{_esc(label)}</td><td class='num'>{_esc(ratio)}</td>"
            f"<td class='mono'>{_esc(gap_text)}</td></tr>"
        )

    event_rows = []
    for eid, t_ms, kind, level, detail, p1, p2, event_peak, peak_t in timeline:
        parents = f"#{p1}、#{p2}" if p1 is not None else "—"
        crest = f"{event_peak:.2f} g @ {peak_t / 1000:.2f} s" if event_peak is not None else "—"
        lvl_cls = "lvl-high" if level == "HIGH" else ("lvl-warn" if level == "WARN" else "lvl-info")
        event_rows.append(
            f"<tr><td class='num'>#{eid}</td><td class='num mono'>{t_ms / 1000:.2f} s</td>"
            f"<td class='mono'>{_esc(kind)}</td><td><span class='badge {lvl_cls}'>{_esc(level)}</span></td>"
            f"<td>{_esc(parents)}</td><td class='mono'>{_esc(crest)}</td><td>{_esc(detail)}</td></tr>"
        )
    if not event_rows:
        event_rows.append("<tr><td colspan='7' class='muted'>本趟未触发异常或签收事件。</td></tr>")

    grant_section = ""
    hardware_section = ""
    if include_actors:
        grants = db.execute("""
            SELECT e.id, e.t_ms, e.kind, s.grant_actor
            FROM events AS e JOIN samples AS s ON s.t_ms = e.t_ms
            WHERE e.kind IN ('GRANT', 'REJECT', 'GRANT_DENIED') ORDER BY e.id
        """).fetchall()
        if grants:
            g_rows = "".join(
                f"<tr><td class='num'>#{eid}</td><td class='num mono'>{t_ms / 1000:.2f} s</td>"
                f"<td class='mono'>{_esc(kind)}</td><td class='mono'>{_esc(actor or '—')}</td></tr>"
                for eid, t_ms, kind, actor in grants
            )
            grant_section = (
                "<section><h2>开盖授权记录</h2>"
                "<table><thead><tr><th>事件编号</th><th>行程秒</th><th>结果</th><th>操作账号</th></tr></thead>"
                f"<tbody>{g_rows}</tbody></table></section>"
            )
        if metadata.get("hardware_json"):
            hw_pretty = json.dumps(json.loads(metadata["hardware_json"]), ensure_ascii=False, indent=2)
            hardware_section = (
                "<section><h2>采集配置快照</h2>"
                "<p class='muted'>声光列记录软件命令，实际灯鸣须结合现场验收；温度交接延迟、覆盖次数和通道缺测原因见 diagnostics.csv。</p>"
                f"<pre class='code'>{_esc(hw_pretty)}</pre></section>"
            )

    chart_html = ""
    if timeline_png_bytes:
        b64_img = base64.b64encode(timeline_png_bytes).decode("ascii")
        chart_html = (
            "<section><h2>行程传感器曲线</h2>"
            f"<figure><img src='data:image/png;base64,{b64_img}' alt='行程曲线'></figure></section>"
        )

    rise_text = (
        "无有效相对温升。"
        if stats["max_rise_c"] is None
        else f"最大相对温升 {stats['max_rise_c']:.2f} °C，超阈部分积温 {stats['excess_c_min']:.4f} °C·min。"
    )
    blind_banner = (
        "<div class='callout callout-warn'><strong>监测盲区提示：</strong>本趟存在未覆盖或初始等待/缺测区间，复核风险时须结合下方盲区明细与 diagnostics.csv。</div>"
        if has_any_gap
        else "<div class='callout callout-ok'><strong>监测连续性：</strong>本趟首末帧之间各通道未记录未覆盖盲区。</div>"
    )
    sig_badge = (
        f"Ed25519 设备签名（key_id={_esc(device_key_id)}）" if device_key_id else "未附带设备签名"
    )
    ship_bits = []
    if shipment.get("task"):
        ship_bits.append(f"任务号：{_esc(shipment['task'])}")
    if shipment.get("instrument"):
        ship_bits.append(f"仪器：{_esc(shipment['instrument'])}")
    if shipment.get("notes"):
        ship_bits.append(f"备注：{_esc(shipment['notes'])}")
    ship_html = f"<p class='meta'>{' · '.join(ship_bits)}</p>" if ship_bits else ""

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BLACKBOX / 01 运输记录报告 · {_esc(trip_id)}</title>
<style>
:root{{--bg:#f5f6f8;--card:#ffffff;--ink:#161c26;--muted:#5c6675;--line:#dde2e9;--warn:#b45309;--warn-bg:#fef3c7;--high:#b91c1c;--high-bg:#fee2e2;--ok:#15803d;--ok-bg:#dcfce7;--accent:#0f4c81}}
*{{box-sizing:border-box}}
body{{margin:0;padding:24px;background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1040px;margin:0 auto;display:grid;gap:18px}}
header,section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 22px}}
header{{border-top:4px solid var(--accent)}}
h1{{margin:0 0 6px;font-size:21px;letter-spacing:.02em}}
h2{{margin:0 0 12px;font-size:16px;border-bottom:1px solid var(--line);padding-bottom:6px}}
.meta{{margin:4px 0;color:var(--muted);font-size:13px}}
.mono{{font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px}}
.kpi{{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:#fafbfc}}
.kpi small{{display:block;color:var(--muted);font-size:12px}}
.kpi strong{{display:block;margin-top:4px;font-size:16px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left;vertical-align:top}}
th{{background:#f8fafc;color:var(--muted);font-weight:600}}
.num{{text-align:right;white-space:nowrap}}
.warn-row td{{background:#fffbeb}}
.badge{{display:inline-block;padding:1px 7px;border-radius:999px;font-size:12px;font-weight:600}}
.lvl-high{{background:var(--high-bg);color:var(--high)}}
.lvl-warn{{background:var(--warn-bg);color:var(--warn)}}
.lvl-info{{background:#e0f2fe;color:#0369a1}}
.callout{{padding:10px 14px;border-radius:8px;margin-bottom:12px;font-size:13px}}
.callout-warn{{background:var(--warn-bg);color:#78350f;border:1px solid #fcd34d}}
.callout-ok{{background:var(--ok-bg);color:#14532d;border:1px solid #86efac}}
figure{{margin:0}}
figure img{{max-width:100%;height:auto;border:1px solid var(--line);border-radius:6px;display:block}}
.code{{background:#f8fafc;border:1px solid var(--line);border-radius:6px;padding:10px 12px;overflow:auto;font-size:12px}}
.muted{{color:var(--muted);font-size:13px}}
footer{{color:var(--muted);font-size:12px;padding:4px 6px}}
@media print{{body{{background:#fff;padding:0}}header,section{{break-inside:avoid;border-color:#ccc}}}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>BLACKBOX / 01 · 运输记录报告</h1>
  <p class="meta mono">行程编号：{_esc(trip_id)} · 来源：{_esc(input_type)} / {_esc(input_name)} · 指定收货人：{_esc(trip_settings.receiver_id)}</p>
  <p class="meta">记录时长：{duration_s:.2f} s · 采样帧：{sample_count} · 完整性保障：{sig_badge}</p>
  {ship_html}
</header>
<section>
  <h2>关键指标汇总</h2>
  <div class="grid">
    <div class="kpi"><small>已采合加速度峰值</small><strong class="mono">{_esc(reading(peak, 'g'))}</strong></div>
    <div class="kpi"><small>最大有效倾角</small><strong class="mono">{_esc(reading(max_tilt, '°'))}</strong></div>
    <div class="kpi"><small>最低 / 最高温度</small><strong class="mono">{_esc(reading(tmin, '°C'))} / {_esc(reading(tmax, '°C'))}</strong></div>
    <div class="kpi"><small>冲击 / 持续倾斜 / 疑似失重</small><strong class="mono">{counts['SHOCK']} / {counts['TILT']} / {counts['LOW_G']}</strong></div>
    <div class="kpi"><small>签收请求 / 授权 / 主动拒绝 / 未生效 / 到期</small><strong class="mono">{counts['SIGN_REQUEST']} / {counts['GRANT']} / {counts['REJECT']} / {counts['GRANT_DENIED']} / {counts['REQUEST_EXPIRED']}</strong></div>
    <div class="kpi"><small>授权开盖 / 无许可开盖 / 初始已开</small><strong class="mono">{counts['OPEN_OK']} / {counts['OPEN_UNAUTH']} / {counts['OPEN_OBSERVED']}</strong></div>
    <div class="kpi"><small>温升 / 组合告警</small><strong class="mono">{counts['TEMP_RISE']} / {counts['SHOCK_TILT'] + counts['OPEN_TEMP']}</strong></div>
  </div>
</section>
<section>
  <h2>监测盲区与覆盖率</h2>
  {blind_banner}
  <p class="muted">按首末帧之间的有效时长统计；初始等待、通道缺测和失联区间计入未覆盖盲区，末帧后不外推。</p>
  <table>
    <thead><tr><th>通道</th><th class="num">有效覆盖率</th><th>未覆盖盲区（行程毫秒，左闭右开）</th></tr></thead>
    <tbody>{"".join(blind_rows)}</tbody>
  </table>
  <p class="meta">累计超倾角：{stats['tilt_ms']} ms · 累计超温升：{stats['rise_ms']} ms · {_esc(rise_text)}</p>
</section>
{chart_html}
<section>
  <h2>事件时间线</h2>
  <table>
    <thead><tr><th class="num">编号</th><th class="num">行程秒</th><th>事件</th><th>级别</th><th>父事件</th><th>已采冲击峰值</th><th>说明</th></tr></thead>
    <tbody>{"".join(event_rows)}</tbody>
  </table>
</section>
{grant_section}
{hardware_section}
<footer>
  <p>异常仅提示复核风险，仪器损坏与责任归属由相关方结合现场检查判断。{_esc(BOUNDARY_NOTICE)}</p>
</footer>
</div>
</body>
</html>
"""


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


def _write_and_hash_file(bundle: zipfile.ZipFile, source_path: Path, arcname: str) -> dict:
    digest = hashlib.sha256()
    size = 0
    with source_path.open("rb") as src, bundle.open(arcname, "w", force_zip64=True) as dst:
        while True:
            chunk = src.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            dst.write(chunk)
    return {"name": arcname, "size": size, "sha256": digest.hexdigest()}


def _write_and_hash_bytes(bundle: zipfile.ZipFile, data: bytes, arcname: str) -> dict:
    bundle.writestr(arcname, data)
    return {"name": arcname, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def make_archive(out, *, csv_db=None, compresslevel=6, trip_id=None,
                 signing_key=None, key_id=None, rule_version=RULE_VERSION):
    archive = out / "evidence.zip"
    records = []
    events_csv_bytes = None
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=compresslevel) as bundle:
        base_files = ["trip.sqlite", "timeline.png", "report.md"]
        if (out / "report.html").is_file():
            base_files.append("report.html")
        for filename in base_files:
            records.append(_write_and_hash_file(bundle, out / filename, filename))
        if csv_db is None:
            for name in ("samples.csv", "events.csv", "diagnostics.csv"):
                if name != "diagnostics.csv" or (out / name).is_file():
                    if name == "events.csv":
                        events_csv_bytes = (out / name).read_bytes()
                        records.append(_write_and_hash_bytes(bundle, events_csv_bytes, name))
                    else:
                        records.append(_write_and_hash_file(bundle, out / name, name))
        else:
            for table, fields, order in csv_tables(csv_db):
                if table == "events":
                    buf = BytesIO()
                    stream = TextIOWrapper(buf, encoding="utf-8-sig", newline="")
                    write_table(csv_db, table, fields, order, stream)
                    stream.flush()
                    events_csv_bytes = buf.getvalue()
                    stream.detach()
                    records.append(_write_and_hash_bytes(bundle, events_csv_bytes, "events.csv"))
                else:
                    digest = hashlib.sha256()
                    size = 0
                    with bundle.open(f"{table}.csv", "w", force_zip64=True) as member:
                        class _HashingSink(io.RawIOBase):
                            def writable(self):
                                return True

                            def write(self, chunk):
                                nonlocal size
                                data = bytes(chunk)
                                digest.update(data)
                                size += len(data)
                                member.write(data)
                                return len(data)

                            def flush(self):
                                return member.flush()

                            def close(self):
                                self.flush()

                        with TextIOWrapper(_HashingSink(), encoding="utf-8-sig", newline="") as stream:
                            write_table(csv_db, table, fields, order, stream)
                    records.append({"name": f"{table}.csv", "size": size, "sha256": digest.hexdigest()})

        if signing_key is not None and key_id is not None and trip_id is not None:
            event_rows = parse_events_csv(events_csv_bytes or b"")
            chain = build_event_chain(trip_id, event_rows)
            chain_bytes = serialize_canonical_json(chain)
            records.append(_write_and_hash_bytes(bundle, chain_bytes, CHAIN_NAME))
            manifest_bytes, sig_bytes = build_manifest_and_signature(
                trip_id, records, chain,
                private_key=signing_key, key_id=key_id, rule_version=rule_version,
            )
            bundle.writestr(MANIFEST_NAME, manifest_bytes)
            bundle.writestr(SIGNATURE_NAME, sig_bytes)
    return archive
