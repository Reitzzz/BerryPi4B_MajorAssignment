import csv
from dataclasses import dataclass, replace
import math
from pathlib import Path

from .engine import Decision, Frame, REQUIRED_RAW_FIELDS


UPRIGHT = (0.0, 0.0, 1.0)
SIDE_IMPACT = (2.2, 0.0, 0.0)
TILTED_60 = (math.sin(math.radians(60)), 0.0, 0.5)


def value_at(t, periods, default):
    for start, end, value in periods:
        if start <= t < end:
            return value
    return default


@dataclass(frozen=True)
class Scenario:
    end_ms: int = 10_000
    accel: tuple = ()
    temp: tuple = ()
    lid: tuple = ()
    button: tuple = ()
    grants: tuple = ()
    channels: tuple = ("imu", "temp", "lid", "button")

    def settings_for_replay(self, cfg):
        if "lid" in self.channels:
            return cfg
        return replace(cfg, require_closed_for_calibration=False)

    def frames(self):
        grants_by_t = {}
        for t, actor in self.grants:
            if t % 20 != 0 or not 0 <= t <= self.end_ms:
                raise ValueError(f"授权时刻 {t} ms 必须落在 20 ms 采样网格内")
            if t in grants_by_t:
                raise ValueError(f"同一帧 {t} ms 不能重复配置授权")
            grants_by_t[t] = actor
        for t in range(0, self.end_ms + 1, 20):
            accel = value_at(t, self.accel, UPRIGHT) if "imu" in self.channels else None
            temp = None
            if "temp" in self.channels and t % 1000 == 0:
                temp = value_at(t, self.temp, 22.0)
            lid = value_at(t, self.lid, False) if "lid" in self.channels else None
            button = value_at(t, self.button, False) if "button" in self.channels else None
            yield Frame(t, accel, temp, lid, button, grants_by_t.get(t))


DEMO_SCENARIO = Scenario(
    24_000,
    accel=((6000, 6080, SIDE_IMPACT), (8000, 12000, TILTED_60)),
    lid=((14000, 20000, True),),
    temp=((18000, 22000, 24.5),),
)


def read_frames(path):
    def number(value):
        if value == "":
            return None
        result = float(value)
        if not math.isfinite(result):
            raise ValueError(f"数值必须有限，收到 {value!r}")
        return result

    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fieldnames = reader.fieldnames or []
        if not set(REQUIRED_RAW_FIELDS).issubset(fieldnames):
            raise ValueError(f"CSV 必须包含 {', '.join(REQUIRED_RAW_FIELDS)}")
        has_grant_col = "grant_actor" in fieldnames
        switches = {"0": False, "1": True, "": None}
        for row in reader:
            try:
                xyz = tuple(number(row[key]) for key in ("ax_g", "ay_g", "az_g"))
                if xyz.count(None) not in (0, 3):
                    raise ValueError("三轴数据应成组提供或全部留空")
                raw_actor = row["grant_actor"] if has_grant_col else ""
                if raw_actor is None:
                    raise ValueError("grant_actor 列缺失")
                if raw_actor != "" and (not raw_actor.strip() or raw_actor != raw_actor.strip()):
                    raise ValueError(f"授权账号格式无效：{raw_actor!r}")
                decision = Decision.decode(row.get("decision_json"))
                if decision is not None and not raw_actor:
                    raise ValueError("审批记录缺少操作账号")
                yield Frame(int(row["t_ms"]), None if xyz[0] is None else xyz,
                            number(row["temp_c"]), switches[row["lid_open"]],
                            switches[row["button_pressed"]], raw_actor or None, decision)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"CSV 第 {reader.line_num} 行格式有误：{error}") from error
