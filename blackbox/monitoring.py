"""按行程时钟计算有效覆盖与暴露量，实时采集和证据重建共用。"""
from dataclasses import dataclass
import json


@dataclass
class Channel:
    fresh_ms: int
    missing_ms: int
    last_ms: int | None = None
    invalid_ms: int | None = None
    covered_ms: int = 0

    def until(self):
        if self.last_ms is None:
            return None
        end = self.last_ms + self.fresh_ms
        return end if self.invalid_ms is None else min(end, self.invalid_ms)

    def update(self, t, present, failed):
        if present:
            self.last_ms, self.invalid_ms = t, None
        elif failed and self.invalid_ms is None:
            self.invalid_ms = t

    def state(self, t, start):
        if t - (self.last_ms if self.last_ms is not None else start) >= self.missing_ms:
            return "missing"
        if self.invalid_ms is not None:
            return "invalid"
        if self.last_ms is None:
            return "waiting" if t - start <= self.fresh_ms else "stale"
        return "online" if t - self.last_ms <= self.fresh_ms else "stale"


class Monitoring:
    def __init__(self, settings, *, keep_gaps=False):
        self.cfg = settings
        self.channels = {
            "imu": Channel(settings.max_sample_gap_ms, 1000),
            "temperature": Channel(1500, 3000),
            "lid": Channel(settings.switch_max_gap_ms, settings.switch_stale_ms),
            "button": Channel(settings.switch_max_gap_ms, settings.switch_stale_ms),
        }
        self.gaps = {name: [] for name in self.channels} if keep_gaps else None
        self.start = self.last = None
        self.peak_g = self.max_rise_c = None
        self.angle = self.rise = None
        self.tilt_ms = self.rise_ms = 0
        self.excess_c_ms = 0.0

    def _advance(self, t):
        # 前次读数只代表其新鲜窗口内的时间。相邻缺测区间合并，避免每帧一个断点。
        for name, channel in self.channels.items():
            end = channel.until()
            duration = 0 if end is None else max(0, min(t, end) - self.last)
            channel.covered_ms += duration
            start = self.last + duration
            if self.gaps is not None and start < t:
                gaps = self.gaps[name]
                if gaps and gaps[-1][1] == start:
                    gaps[-1] = (gaps[-1][0], t)
                else:
                    gaps.append((start, t))
            if name == "imu" and self.angle is not None and self.angle > self.cfg.tilt_deg:
                self.tilt_ms += duration
            if name == "temperature" and self.rise is not None and self.rise > self.cfg.rise_c:
                self.rise_ms += duration
                self.excess_c_ms += duration * (self.rise - self.cfg.rise_c)

    def observe(self, t, accel, angle, temp, rise, lid, button, diagnostics):
        if self.last is None:
            self.start = t
        else:
            self._advance(t)
        self.last = t
        self.channels["imu"].update(t, accel is not None, "imu_error" in diagnostics)
        self.channels["temperature"].update(t, temp is not None, "temperature_error" in diagnostics)
        for name, value in (("lid", lid), ("button", button)):
            self.channels[name].update(t, value is not None, "gpio_error" in diagnostics)
        if accel is not None:
            self.angle = angle
            if self.peak_g is None or accel > self.peak_g:
                self.peak_g = accel
        if temp is not None:
            self.rise = rise
            if rise is not None and (self.max_rise_c is None or rise > self.max_rise_c):
                self.max_rise_c = rise

    def summary(self):
        duration = self.last - self.start if self.last is not None else 0
        sensors = {}
        for name, channel in self.channels.items():
            sensors[name] = {
                "state": channel.state(self.last, self.start) if self.last is not None else "waiting",
                "last_ms": channel.last_ms,
                "covered_ms": channel.covered_ms,
                "coverage": channel.covered_ms / duration if duration else None,
            }
        return {"t_ms": self.last, "duration_ms": duration, "sensors": sensors,
                "peak_g": self.peak_g, "max_rise_c": self.max_rise_c,
                "tilt_ms": self.tilt_ms, "rise_ms": self.rise_ms,
                "excess_c_min": self.excess_c_ms / 60000}


def from_database(db, settings):
    monitor = Monitoring(settings, keep_gaps=True)
    diagnostics = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostics'").fetchone()
    fields = "s.t_ms, total_g, tilt_deg, temp_c, delta_c, lid_open, button_pressed"
    if diagnostics:
        sql = f"SELECT {fields}, detail_json FROM samples s LEFT JOIN diagnostics USING(t_ms)"
    else:
        sql = f"SELECT {fields}, NULL FROM samples s"
    for *values, detail in db.execute(sql + " ORDER BY s.t_ms"):
        monitor.observe(*values, json.loads(detail) if detail is not None else {})
    return monitor


def report_lines(db, settings):
    monitor = from_database(db, settings)
    stats = monitor.summary()
    lines = ["", "## 监测覆盖与暴露量", "",
             "按首末帧之间的有效时长统计。初始等待和失效区间计入未覆盖，末帧后不外推。", "",
             "| 通道 | 有效覆盖率 | 未覆盖区间（行程毫秒，左闭右开） |", "|---|---:|---|"]
    for key, label in (("imu", "IMU"), ("temperature", "温度"), ("lid", "箱盖"), ("button", "按钮")):
        coverage = stats["sensors"][key]["coverage"]
        ratio = "时长不足" if coverage is None else f"{coverage:.2%}"
        gaps = "、".join(f"[{a}, {b})" for a, b in monitor.gaps[key])
        lines.append(f"| {label} | {ratio} | {gaps or '—'} |")
    rise = stats["max_rise_c"]
    lines.extend(["", f"累计超角度 {stats['tilt_ms']} ms，累计超温升 {stats['rise_ms']} ms。",
                  "无有效相对温升。" if rise is None else
                  f"最大相对温升 {rise:.2f} °C，超阈部分积温 {stats['excess_c_min']:.4f} °C·min。"])
    return lines
