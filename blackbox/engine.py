from dataclasses import dataclass
import math
from statistics import median


@dataclass(frozen=True)
class Settings:
    shock_g: float = 1.8
    shock_reset_g: float = 1.5
    low_g: float = 0.4
    low_reset_g: float = 0.6
    reference_samples: int = 25
    static_min_g: float = 0.85
    static_max_g: float = 1.15
    tilt_deg: float = 35.0
    tilt_reset_deg: float = 30.0
    tilt_hold_ms: int = 2000
    max_sample_gap_ms: int = 100
    require_closed_for_calibration: bool = True
    baseline_samples: int = 5
    rise_c: float = 2.0
    rise_reset_c: float = 1.0
    debounce_ms: int = 100
    switch_stale_ms: int = 1000
    buzzer_burst_ms: int = 3000
    grant_ms: int = 30_000
    handling_window_ms: int = 15_000
    open_temp_window_ms: int = 30_000
    switch_max_gap_ms: int = 60
    receiver_id: str = "receiver_a"


@dataclass(frozen=True)
class Frame:
    t_ms: int
    accel: tuple[float, float, float] | None = None
    temp_c: float | None = None
    lid_open: bool | None = None
    button_pressed: bool | None = None
    grant_actor: str | None = None


RAW_FIELDS = ("t_ms", "ax_g", "ay_g", "az_g", "temp_c", "lid_open", "button_pressed", "grant_actor")
REQUIRED_RAW_FIELDS = RAW_FIELDS[:-1]


class DebouncedSwitch:
    def __init__(self):
        self.value = None
        self.candidate = None
        self.since = 0
        self.last_sample = None

    def update(self, t, raw, cfg):
        gap = 0 if self.last_sample is None else t - self.last_sample
        if gap >= cfg.switch_stale_ms:
            self.value = self.candidate = None
        if raw is None:
            return None
        self.last_sample = t
        # 缺测期间保留最后一次真实电平，新读数到达时再判断消抖能否接续。
        if raw != self.candidate or gap > cfg.switch_max_gap_ms:
            self.candidate, self.since = raw, t
        if raw != self.value and t - self.since >= cfg.debounce_ms:
            old, self.value = self.value, raw
            return old, raw
        return None


@dataclass(frozen=True)
class FrameUpdate:
    sample: tuple
    new_events: tuple[dict, ...]
    updated_events: tuple[dict, ...]
    buzzer_deadline_ms: int | None  # 行程时钟，到此毫秒停止鸣叫


class TripMonitor:
    def __init__(self, cfg, *, retain_events=True):
        self.cfg = cfg
        self.retain_events = retain_events
        self.event_count = 0
        self.events = []
        self.recent = {}
        self.risk = 0
        self.buzzer_until = -1
        self.lid, self.button = DebouncedSwitch(), DebouncedSwitch()
        self.grant_end = -1
        self.grant_actor = None
        self.sign_requested = False
        self.open_authorized = False
        self.last_t = self.last_accel = self.tilt_since = None
        self.shock_event = None
        self.in_low_g = self.tilted = self.warm = False
        self.initial_vectors = []
        self.reference = None
        self.initial_temps = []
        self.baseline = None

    def add_event(self, t, kind, level, detail, p1=None, p2=None):
        self.event_count += 1
        event = dict(id=self.event_count, t_ms=t, kind=kind, level=level,
                     detail=detail, parent1=p1, parent2=p2, peak_g=None, peak_ms=None)
        self.events.append(event)
        if level == "HIGH":
            self.buzzer_until = t + self.cfg.buzzer_burst_ms
        self.risk = max(self.risk, {"INFO": 0, "WARN": 1, "HIGH": 2}[level])
        return event

    def warn(self, t, kind, detail):
        event = self.add_event(t, kind, "WARN", detail)
        if kind in ("SHOCK", "OPEN_UNAUTH"):
            self.recent[kind] = event
        rules = {
            "TILT": ("SHOCK", self.cfg.handling_window_ms, "SHOCK_TILT"),
            "TEMP_RISE": ("OPEN_UNAUTH", self.cfg.open_temp_window_ms, "OPEN_TEMP"),
        }
        if kind in rules:
            prior_kind, window, composite = rules[kind]
            prior = self.recent.get(prior_kind)
            if prior and 0 < t - prior["t_ms"] <= window:
                self.add_event(t, composite, "HIGH", f"间隔 {t - prior['t_ms']} ms",
                               prior["id"], event["id"])
                del self.recent[prior_kind]
        return event

    def motion(self, t, accel, can_calibrate):
        if accel is None:
            # 稀疏输入里的空值表示本时刻无新读数，连续性由相邻 IMU 时间判定。
            return None, None
        cfg = self.cfg
        if self.last_accel is None or t - self.last_accel > cfg.max_sample_gap_ms:
            self.tilt_since = None
            self.initial_vectors.clear()
        self.last_accel = t
        a = math.hypot(*accel)
        if a > cfg.shock_g and self.shock_event is None:
            self.shock_event = self.warn(t, "SHOCK", f"首次越阈 {a:.2f} g")
        if self.shock_event is not None:
            peak = self.shock_event["peak_g"]
            if peak is None or a > peak:
                self.shock_event.update(peak_g=a, peak_ms=t)
            if a <= cfg.shock_reset_g:
                self.shock_event = None
        if a < cfg.low_g and not self.in_low_g:
            self.warn(t, "LOW_G", f"疑似失重，合加速度 {a:.2f} g")
            self.in_low_g = True
        elif a >= cfg.low_reset_g:
            self.in_low_g = False

        if not cfg.static_min_g <= a <= cfg.static_max_g:
            self.tilt_since = None
            self.initial_vectors.clear()
            return a, None
        if self.reference is None:
            if not can_calibrate:
                return a, None
            self.initial_vectors.append(accel)
            if len(self.initial_vectors) < cfg.reference_samples:
                return a, None
            mean = tuple(sum(axis) / len(self.initial_vectors) for axis in zip(*self.initial_vectors))
            self.initial_vectors.clear()
            length = math.hypot(*mean)
            if length < cfg.static_min_g:
                return a, None
            self.reference = tuple(v / length for v in mean)
        cosine = sum(v * ref for v, ref in zip(accel, self.reference)) / a
        angle = math.degrees(math.acos(max(-1.0, min(1.0, cosine))))
        if angle > cfg.tilt_deg:
            if self.tilt_since is None:
                self.tilt_since = t
            if not self.tilted and t - self.tilt_since >= cfg.tilt_hold_ms:
                self.warn(t, "TILT", f"{angle:.1f} deg，自 {self.tilt_since} ms 持续")
                self.tilted = True
        else:
            self.tilt_since = None
            if angle <= cfg.tilt_reset_deg:
                self.tilted = False
        return a, angle

    @property
    def lid_confirmed_closed(self):
        return self.lid.value is False and self.lid.candidate is False

    def switches(self, f, lid_edge):
        t, cfg = f.t_ms, self.cfg
        button_edge = self.button.update(t, f.button_pressed, cfg)
        if button_edge == (False, True) and self.lid_confirmed_closed:
            self.sign_requested = True
            self.add_event(t, "SIGN_REQUEST", "INFO", "现场按键请求签收，尚未获得开盖许可")
        if f.grant_actor is not None:
            actor = f.grant_actor
            if actor != cfg.receiver_id:
                self.add_event(t, "GRANT_DENIED", "INFO",
                               f"账号 {actor} 无本趟授权权限（指定收货人 {cfg.receiver_id}）")
            elif not self.lid_confirmed_closed:
                self.add_event(t, "GRANT_DENIED", "INFO",
                               f"账号 {actor} 授权未生效：箱盖未确认闭合")
            elif t < self.grant_end:
                self.add_event(t, "GRANT_DENIED", "INFO",
                               f"账号 {actor} 重复授权无效：已有许可有效至 {self.grant_end} ms 前")
            else:
                self.grant_end = t + cfg.grant_ms
                self.grant_actor = actor
                self.sign_requested = False
                self.add_event(t, "GRANT", "INFO",
                               f"收货人 {actor} 授权开盖一次，有效至 {self.grant_end} ms 前")
        if lid_edge == (False, True):
            self.open_authorized = t < self.grant_end
            granted_by = self.grant_actor if self.open_authorized else None
            self.grant_end = -1
            self.grant_actor = None
            self.sign_requested = False
            if self.open_authorized:
                self.add_event(t, "OPEN_OK", "INFO", f"在收货人 {granted_by} 授权期内确认开盖，许可已使用")
            else:
                self.warn(t, "OPEN_UNAUTH", "开盖时没有有效许可")
        elif lid_edge == (True, False):
            self.open_authorized = False
            self.add_event(t, "CLOSE", "INFO", "确认合盖")
        elif lid_edge == (None, True):
            self.open_authorized = None
            self.grant_end = -1
            self.grant_actor = None
            self.sign_requested = False
            self.add_event(t, "OPEN_OBSERVED", "INFO", "开始或恢复观测时箱盖已开，开盖时刻未知")
        if self.lid.value is None:
            self.grant_end = -1
            self.grant_actor = None
            self.sign_requested = False
            return "LID_UNKNOWN"
        if self.lid.value:
            if self.open_authorized is None:
                return "OPEN_UNKNOWN"
            if self.open_authorized:
                return "OPEN_OK"
            return "OPEN"
        return "AUTHORIZED" if t < self.grant_end else "ARMED"

    def temperature(self, t, temp, can_calibrate):
        if temp is None:
            return None
        cfg = self.cfg
        if self.baseline is None:
            if not can_calibrate:
                return None
            self.initial_temps.append(temp)
            if len(self.initial_temps) < cfg.baseline_samples:
                return None
            self.baseline = median(self.initial_temps)
        delta = temp - self.baseline
        if delta > cfg.rise_c and not self.warm:
            self.warn(t, "TEMP_RISE", f"{temp:.2f} °C，较基线升高 {delta:.2f} °C")
            self.warm = True
        elif delta <= cfg.rise_reset_c:
            self.warm = False
        return delta

    def feed(self, f):
        return self.feed_update(f).sample

    def feed_update(self, f) -> FrameUpdate:
        if f.t_ms < 0 or (self.last_t is not None and f.t_ms <= self.last_t):
            raise ValueError("帧时间必须为非负且严格递增的毫秒数")
        if f.grant_actor is not None and (not f.grant_actor.strip() or f.grant_actor != f.grant_actor.strip()):
            raise ValueError(f"授权账号格式无效：{f.grant_actor!r}")
        first_new_event = len(self.events)
        previous_shock = self.shock_event
        self.last_t = f.t_ms
        lid_edge = self.lid.update(f.t_ms, f.lid_open, self.cfg)
        can_calibrate = not self.cfg.require_closed_for_calibration or self.lid_confirmed_closed
        if not can_calibrate:
            self.initial_vectors.clear()
            self.initial_temps.clear()
        a, angle = self.motion(f.t_ms, f.accel, can_calibrate)
        phase = self.switches(f, lid_edge)
        delta = self.temperature(f.t_ms, f.temp_c, can_calibrate)
        if self.risk:
            led = "RED_FLASH" if self.risk == 2 else "YELLOW"
        elif phase in ("AUTHORIZED", "OPEN_OK"):
            led = "BLUE"
        else:
            led = "OFF" if phase in ("LID_UNKNOWN", "OPEN_UNKNOWN") else "GREEN"
        deadline = self.buzzer_until if f.t_ms < self.buzzer_until else None
        sample = (f.t_ms, *(f.accel or (None, None, None)), f.temp_c, f.lid_open,
                  f.button_pressed, f.grant_actor, a, angle, delta, phase, led, int(deadline is not None))
        # 后续峰值会原地修改引擎的事件。交付给写入端的记录保留本帧的值。
        new_events = tuple(event.copy() for event in self.events[first_new_event:])
        if not self.retain_events:
            self.events.clear()
        updated_events = ()
        if previous_shock is not None and previous_shock["peak_ms"] == f.t_ms:
            updated_events = (previous_shock.copy(),)
        return FrameUpdate(sample, new_events, updated_events, deadline)


def evaluate(frames, cfg):
    monitor = TripMonitor(cfg)
    samples = [monitor.feed(frame) for frame in frames]
    if not samples:
        raise ValueError("行程需要至少一帧输入")
    return monitor, samples
