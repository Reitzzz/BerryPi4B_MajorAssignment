"""仿真实验只改变输入，判定和报告沿用正式实现。"""
from .inputs import SIDE_IMPACT, TILTED_60, UPRIGHT


DURATIONS = {
    "shock": 80, "tilt": 4000, "warm": 4000, "open": 6000,
    "imu_lost": 4000, "temperature_lost": 6000, "lid_lost": 3000,
}


class Experiment:
    def __init__(self):
        self.until = {}
        self.pending = None

    def inject(self, kind):
        if kind not in DURATIONS:
            raise ValueError("未知实验输入")
        self.pending = kind

    def sample(self, t, measure_temp):
        diagnostics = {}
        if self.pending is not None:
            kind, self.pending = self.pending, None
            self.until[kind] = t + DURATIONS[kind]
            diagnostics["stimulus"] = {"kind": kind, "until_ms": self.until[kind]}

        def active(kind):
            return t < self.until.get(kind, 0)

        accel = TILTED_60 if active("tilt") else UPRIGHT
        if active("shock"):
            accel = SIDE_IMPACT
        if active("imu_lost"):
            accel = None
        temp = None
        if measure_temp and not active("temperature_lost"):
            temp = 24.5 if active("warm") else 22.0
        lid = None if active("lid_lost") else active("open")
        return accel, temp, lid, diagnostics
