"""读取同一个行程快照。调用方在一次请求内持有只读事务。"""
from dataclasses import replace

from .control import checked_thresholds
from .engine import Decision, Frame, TripMonitor
from .evidence import PlotEnvelope, has_decisions
from .storage import read_trip, settings_from_trip


def _records(cursor):
    keys = [column[0] for column in cursor.description]
    return [dict(zip(keys, row)) for row in cursor]


def _tilt_progress(db, start_ms, end_ms):
    """只补读一个判定周期及其边缘，进度到达持续阈值后封顶。"""
    cfg = settings_from_trip(read_trip(db))
    # 起点可能是空帧，回看下界也可能刚错过一帧。两端各留一次采样间隔。
    before = start_ms - cfg.tilt_hold_ms - 2 * cfg.max_sample_gap_ms
    rows = db.execute("SELECT t_ms, total_g, tilt_deg FROM samples WHERE t_ms BETWEEN ? AND ? ORDER BY t_ms",
                      (before, end_ms))
    since = last = None
    progress = []
    for t, total, angle in rows:
        if last is None or t - last > cfg.max_sample_gap_ms:
            since = None
        if total is not None:
            last = t
            if angle is None or angle <= cfg.tilt_deg:
                since = None
            elif since is None:
                since = t
        if t >= start_ms:
            progress.append(None if since is None else min(last - since, cfg.tilt_hold_ms))
    return progress


def _validate_window(start_ms, end_ms):
    if not 0 <= start_ms <= end_ms or end_ms - start_ms > 60_000:
        raise ValueError("采样窗口须在行程内且跨度不超过 60 秒")


def window(db, start_ms, end_ms):
    """含首尾毫秒。分段查询时下一页从 end_ms + 1 开始。"""
    _validate_window(start_ms, end_ms)
    bounds = start_ms, end_ms
    samples = _records(db.execute("SELECT * FROM samples WHERE t_ms BETWEEN ? AND ? ORDER BY t_ms", bounds))
    events = _records(db.execute("SELECT * FROM events WHERE t_ms BETWEEN ? AND ? ORDER BY id", bounds))
    previous = db.execute(
        "SELECT t_ms, temp_c, delta_c FROM samples WHERE t_ms < ? AND temp_c IS NOT NULL ORDER BY t_ms DESC LIMIT 1",
        (start_ms,))
    return {"samples": samples, "events": events, "previous_temperature": next(iter(_records(previous)), None),
            "tilt_progress_ms": _tilt_progress(db, start_ms, end_ms)}


def inspect_event(db, event_id, *, allow_missing_frames=False):
    def resolve(index):
        records = _records(db.execute("SELECT * FROM events WHERE id=?", (index,)))
        if not records:
            raise ValueError(f"事件不存在 #{index}")
        event = records[0]
        frames = _records(db.execute(
            "SELECT * FROM samples WHERE t_ms IN (?, ?) ORDER BY t_ms", (event["t_ms"], event["peak_ms"])))
        expected = {event["t_ms"], event["peak_ms"]} - {None}
        missing = {row["t_ms"] for row in frames} != expected
        if missing and not allow_missing_frames:
            raise ValueError(f"事件 #{index} 缺少关联帧")
        item = event | {"frames": frames}
        if allow_missing_frames:
            item["frames_ready"] = not missing
        return item

    event = resolve(event_id)
    parents = [resolve(event[key]) for key in ("parent1", "parent2") if event[key] is not None]
    focus_ms = event["peak_ms"] if event["peak_ms"] is not None else event["t_ms"]
    result = {"event": event, "parents": parents, "waveform": window(db, max(0, focus_ms - 2000), focus_ms + 3000)}
    if allow_missing_frames:
        result["frames_ready"] = bool(event.get("frames_ready")) and all(p.get("frames_ready") for p in parents)
    return result


def sampling(db, start_ms, end_ms, offset_ms=500):
    """每秒取偏移位置后该秒内第一帧，不跨秒补缺，不寻找下一个有效值。"""
    _validate_window(start_ms, end_ms)
    if not 0 <= offset_ms < 1000:
        raise ValueError("偏移须在 0 至 999 ms")
    raw, sparse = [], []
    envelope = PlotEnvelope()
    rows = db.execute(
        "SELECT t_ms, total_g FROM samples WHERE t_ms BETWEEN ? AND ? ORDER BY t_ms",
        (start_ms, end_ms),
    )
    slot = start_ms // 1000
    # 首秒可能已在前一窗口取过样，即使那一帧没有有效加速度。
    sampled = db.execute("SELECT 1 FROM samples WHERE t_ms >= ? AND t_ms < ? LIMIT 1",
                         (slot * 1000 + offset_ms, start_ms)).fetchone()
    last_slot = slot if sampled else None
    for t, value in rows:
        raw.append((t, value))
        envelope.add(t // 200, t, value)
        slot, position = divmod(t, 1000)
        if position >= offset_ms and slot != last_slot:
            sparse.append((t, value))
            last_slot = slot
    envelope.flush()
    return {"raw": raw, "one_hz": sparse, "envelope": envelope.points}


def rejudge(db, thresholds):
    """仅替换允许调节的阈值，其他规则和审批输入取自原记录。"""
    settings = settings_from_trip(read_trip(db))
    trial = replace(settings, **checked_thresholds(thresholds))
    baseline = TripMonitor(settings, retain_events=False) if trial != settings else None
    monitor = TripMonitor(trial)
    decision_column = "decision_json" if has_decisions(db) else "NULL"
    rows = db.execute(f"SELECT t_ms, ax_g, ay_g, az_g, temp_c, lid_open, button_pressed, grant_actor, {decision_column} "
                      "FROM samples ORDER BY t_ms")
    for t, x, y, z, temp, lid, button, actor, decision in rows:
        frame = Frame(t, None if x is None else (x, y, z), temp,
                      None if lid is None else bool(lid), None if button is None else bool(button), actor,
                      Decision.decode(decision))
        if baseline is not None:
            base_update = baseline.feed_update(frame)
            if (
                frame.decision is not None
                and frame.decision.action == "grant"
                and frame.decision.risk_ms is not None
                and any(ev["kind"] == "GRANT" for ev in base_update.new_events)
            ):
                monitor.allow_cleared_risk_ack(t, frame.decision.risk_ms)
        monitor.feed_update(frame)
    if monitor.last_t is None:
        raise ValueError("行程没有可重判的采样")
    return {"original": _records(db.execute("SELECT * FROM events ORDER BY id")),
            "trial": monitor.events, "source_trip_ms": monitor.last_t}
