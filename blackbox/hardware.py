"""Linux device adapters. Optional native dependencies are loaded only on opening hardware."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass, fields
import json
import logging
from pathlib import Path
import re
import struct
from threading import Event, Lock, Thread
from time import monotonic, sleep


LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class HardwareConfig:
    i2c_bus: int = 1
    imu_address: int = 0x68
    accel_range_g: int = 8
    dlpf: int = 3
    gpio_chip: str = "/dev/gpiochip0"
    gpio_label: str = "pinctrl-bcm2711"
    lid_pin: int = 17
    button_pin: int = 27
    red_pin: int = 22
    green_pin: int = 23
    blue_pin: int = 24
    buzzer_pin: int = 25
    lid_active_low: bool = False
    button_active_low: bool = True
    rgb_active_low: bool = False
    buzzer_active_low: bool = False
    lid_bias: str = "disabled"
    button_bias: str = "pull_up"
    w1_device: str | None = None

    @classmethod
    def load(cls, path):
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.keys() - {item.name for item in fields(cls)}:
            raise ValueError("硬件配置必须是仅含已知字段的 JSON 对象")
        config = cls(**raw)
        for item in fields(cls):
            value = getattr(config, item.name)
            expected = type(getattr(cls(), item.name))
            if item.name != "w1_device" and type(value) is not expected:
                raise ValueError(f"硬件配置 {item.name} 类型无效")
        if not 0 <= config.i2c_bus <= 255 or config.imu_address not in (0x68, 0x69):
            raise ValueError("IMU 总线地址无效")
        if config.accel_range_g not in (2, 4, 8, 16) or not 1 <= config.dlpf <= 6:
            raise ValueError("IMU 量程须为 2/4/8/16 g，DLPF 须为 1..6")
        pins = [getattr(config, name) for name in (
            "lid_pin", "button_pin", "red_pin", "green_pin", "blue_pin", "buzzer_pin")]
        if len(set(pins)) != len(pins) or any(not 0 <= pin <= 27 or pin in (2, 3, 4) for pin in pins):
            raise ValueError("GPIO 引脚须互不重复，且不能占用 I²C BCM2/3 或 1-Wire BCM4")
        if any(bias not in ("disabled", "pull_up", "pull_down") for bias in (config.lid_bias, config.button_bias)):
            raise ValueError("输入 bias 须为 disabled/pull_up/pull_down")
        if not re.fullmatch(r"/dev/gpiochip\d+", config.gpio_chip) or not config.gpio_label:
            raise ValueError("须指定 GPIO 字符设备路径和预期芯片标签")
        if config.w1_device is not None and (
            not isinstance(config.w1_device, str) or
            not re.fullmatch(r"/sys/bus/w1/devices/28-[0-9a-f]{12}", config.w1_device)
        ):
            raise ValueError("w1_device 须为 DS18B20 的 sysfs 目录或 null（唯一探头自动识别）")
        return config


class MPU6050:
    # 丝印 MPU6050 的廉价模块常贴 MPU6500 硅片；两者寄存器序列与量程换算一致，
    # 差别只在 WHO_AM_I 与加速度低通位置（6500 的 CONFIG(0x1A) 只滤陀螺仪）。
    IDENTITIES = {0x68: "MPU6050", 0x70: "MPU6500"}
    ACCEL_CONFIG2 = 0x1D
    DRIFT_WATCHED = (0x19, 0x1B, 0x1C)
    DRIFT_CHECK_SECONDS = 1.0

    def __init__(self, bus, address, range_g, dlpf):
        self.bus, self.address = bus, address
        self.scale = 32768 / range_g
        identity = bus.read_byte_data(address, 0x75)
        if identity not in self.IDENTITIES:
            raise ValueError("WHO_AM_I 与 MPU6050/MPU6500 不符，请核对设备和 I²C 地址")
        self.who_am_i = identity
        self.dlpf_register = self.ACCEL_CONFIG2 if identity == 0x70 else 0x1A
        # PLL 时钟、全轴开启、关闭 FIFO，启用 DATA_RDY 状态供轮询，50 Hz 更新。
        self.settings = {0x6B: 1, 0x6C: 0, 0x1A: dlpf, 0x19: 19,
                         0x1B: 0, 0x1C: (2, 4, 8, 16).index(range_g) << 3, 0x23: 0, 0x38: 1, 0x6A: 0}
        if identity == 0x70:
            # 0x1D 在 MPU6050 上是保留位，不能无条件写。
            self.settings[self.ACCEL_CONFIG2] = dlpf
        bus.write_byte_data(address, 0x6B, 0x80)
        sleep(0.1)
        self.configure()
        sleep(0.1)
        self.checked_at = monotonic()

    def configure(self):
        for register, value in self.settings.items():
            self.bus.write_byte_data(self.address, register, value)
            if self.bus.read_byte_data(self.address, register) != value:
                raise OSError(f"IMU 寄存器 0x{register:02x} 配置回读不符")

    def read(self):
        # 触碰或供电瞬断会让器件回到上电默认值：量程掉回 ±2 g、分频掉回 1 kHz，
        # 读数被放大 4 倍却没有任何报错，所以必须周期性核对关键配置。
        now = monotonic()
        if now - self.checked_at >= self.DRIFT_CHECK_SECONDS:
            self.checked_at = now
            if any(self.bus.read_byte_data(self.address, register) != self.settings[register]
                   for register in self.DRIFT_WATCHED):
                self.configure()
                # 本帧读数已按错误配置采过，丢弃并计入缺测诊断。
                raise OSError("IMU 配置被复位，已重新下发（本帧丢弃）")
        # DATA_RDY 在状态字节最低位，与三轴读数一次块读取出，省一半总线事务。
        raw = bytes(self.bus.read_i2c_block_data(self.address, 0x3A, 7))
        if len(raw) != 7:
            raise OSError("IMU 加速度读数不完整")
        if not raw[0] & 1:
            return None
        return tuple(value / self.scale for value in struct.unpack(">hhh", raw[1:]))


def read_temperature(path):
    """w1_slave 的一次 open/read 发起转换；失败时第二行可能仍是旧读数。"""
    lines = path.read_text(encoding="ascii").splitlines()
    if len(lines) != 2 or not lines[0].endswith("YES"):
        raise ValueError("DS18B20 转换或 CRC 校验失败")
    scratchpad = lines[0].split(" : ", 1)[0].split()
    match = re.search(r"\bt=(-?\d+)$", lines[1])
    if len(scratchpad) != 9 or match is None:
        raise ValueError("DS18B20 返回格式无效")
    values = bytes(int(value, 16) for value in scratchpad)
    value = int(match[1]) / 1000
    # 内核文档定义的转换失败特征，不按 85°C 数值本身过滤有效测温。
    if values[6] == 0x0C and value in (85.0, 127.937):
        raise ValueError("DS18B20 尚无有效转换结果")
    if not -55 <= value <= 125:
        raise ValueError("DS18B20 温度超出器件量程")
    return value


class TemperatureWorker:
    """只有最新一次完成的转换可交接，成功和失败均覆盖旧槽。"""
    def __init__(self, read, clock=monotonic):
        self.read, self.clock = read, clock
        self.lock, self.stop = Lock(), Event()
        self.pending = None
        self.overwritten = 0
        self.started = None
        self.thread = Thread(target=self.run, name="temperature", daemon=True)
        self.failure = None

    def begin_trip(self, started):
        with self.lock:
            self.started = started
            self.pending = None
            self.overwritten = 0

    def publish(self, value, completed, error=None):
        with self.lock:
            # 转换可能已完成，但到新行程清槽后才取得发布锁。
            if self.started is not None and completed < self.started:
                return
            if self.pending is not None:
                self.overwritten += 1
            self.pending = value, completed, error

    @staticmethod
    def _format_reading(pending, overwritten, now, started):
        if pending is None:
            return None, {}
        value, completed, error = pending
        delay = (now - completed) * 1000
        if started is not None and completed < started:
            error = "转换在本趟开始前完成"
        elif delay > 1000:
            error = "转换结果超过一个采样周期"
        diagnostic = {"temperature_delay_ms": round(delay, 3), "temperature_overwritten": overwritten}
        if started is not None:
            diagnostic["temperature_completed_ms"] = round((completed - started) * 1000, 3)
        if error:
            diagnostic["temperature_error"] = error
        return None if error else value, diagnostic

    def peek(self, now, started=None):
        """非消费读取最近一次温度转换，供发运前自检连续查询而不吞掉主采样值。"""
        if self.failure is not None:
            raise RuntimeError("温度采集线程异常退出") from self.failure
        with self.lock:
            if self.pending is not None and self.pending[1] > now:
                return None, {}
            pending = self.pending
            overwritten = self.overwritten
        return self._format_reading(pending, overwritten, now, started)

    def take(self, now, started):
        if self.failure is not None:
            raise RuntimeError("温度采集线程异常退出") from self.failure
        with self.lock:
            if self.pending is not None and self.pending[1] > now:
                return None, {}
            pending, self.pending = self.pending, None
            overwritten, self.overwritten = self.overwritten, 0
        return self._format_reading(pending, overwritten, now, started)

    def run(self):
        try:
            while not self.stop.is_set():
                began = self.clock()
                try:
                    value, error = self.read(), None
                except (OSError, ValueError) as failure:
                    value, error = None, str(failure)
                self.publish(value, self.clock(), error)
                self.stop.wait(max(0, 1 - (self.clock() - began)))
        except Exception as error:
            self.failure = error
            LOG.exception("温度线程终止")

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=2)
            if self.thread.is_alive():
                LOG.error("温度读取仍阻塞；已停止消费，退出时由操作系统释放 sysfs 读取")


class GPIO:
    def __init__(self, config, gpiod):
        self.config, self.gpiod = config, gpiod
        self.lock = Lock()
        direction, bias, value = gpiod.line.Direction, gpiod.line.Bias, gpiod.line.Value
        with gpiod.Chip(config.gpio_chip) as chip:
            if chip.get_info().label != config.gpio_label:
                raise ValueError("GPIO 芯片标签不符，请核对 4B 的 gpiochip 与 BCM 映射")
        line_config = {
            config.lid_pin: gpiod.LineSettings(direction=direction.INPUT, active_low=config.lid_active_low,
                                             bias=getattr(bias, config.lid_bias.upper())),
            config.button_pin: gpiod.LineSettings(direction=direction.INPUT, active_low=config.button_active_low,
                                                bias=getattr(bias, config.button_bias.upper())),
        }
        for pin in (config.red_pin, config.green_pin, config.blue_pin, config.buzzer_pin):
            active_low = config.buzzer_active_low if pin == config.buzzer_pin else config.rgb_active_low
            line_config[pin] = gpiod.LineSettings(direction=direction.OUTPUT, active_low=active_low,
                                                output_value=value.INACTIVE)
        self.request = gpiod.request_lines(config.gpio_chip, consumer="transport-blackbox", config=line_config)

    def read_lid(self):
        with self.lock:
            return self.request.get_value(self.config.lid_pin) == self.gpiod.line.Value.ACTIVE

    def read(self):
        with self.lock:
            return tuple(value == self.gpiod.line.Value.ACTIVE for value in
                         self.request.get_values([self.config.lid_pin, self.config.button_pin]))

    def write(self, red, green, blue, buzzer):
        cfg, value = self.config, self.gpiod.line.Value
        with self.lock:
            self.request.set_values({pin: value.ACTIVE if on else value.INACTIVE for pin, on in
                                     zip((cfg.red_pin, cfg.green_pin, cfg.blue_pin, cfg.buzzer_pin),
                                         (red, green, blue, buzzer))})

    def close(self):
        try:
            self.write(False, False, False, False)
        finally:
            self.request.release()


class HardwareInput:
    def __init__(self, imu, gpio, temperature):
        self.imu, self.gpio, self.temperature = imu, gpio, temperature

    def read_lid(self):
        try:
            return self.gpio.read_lid()
        except OSError:
            # 发运前没有行程可记录诊断，交给箱盖消抖处理缺测。
            return None

    def read(self):
        errors = {}
        try:
            accel = self.imu.read()
        except OSError as error:
            accel = None
            errors["imu_error"] = str(error)
        try:
            lid, button = self.gpio.read()
        except OSError as error:
            lid = button = None
            errors["gpio_error"] = str(error)
        return accel, lid, button, errors


class Hardware:
    def __init__(self, config):
        self.config = config
        self.resources = ExitStack()

    def __enter__(self):
        from .outputs import HardwareOutput
        try:
            import gpiod
            from smbus2 import SMBus
        except ImportError as error:
            raise RuntimeError("硬件模式需要 requirements-hardware.txt 中的依赖") from error
        try:
            gpio = GPIO(self.config, gpiod)
            self.resources.callback(gpio.close)
            bus = SMBus(self.config.i2c_bus)
            self.resources.callback(bus.close)
            imu = MPU6050(bus, self.config.imu_address, self.config.accel_range_g, self.config.dlpf)
            candidates = ([Path(self.config.w1_device)] if self.config.w1_device else
                          sorted(Path("/sys/bus/w1/devices").glob("28-*")))
            if len(candidates) != 1 or not (candidates[0] / "w1_slave").is_file():
                raise ValueError("须找到唯一 DS18B20，多个探头时请显式配置 w1_device")
            temperature = TemperatureWorker(lambda: read_temperature(candidates[0] / "w1_slave"))
            self.resources.callback(temperature.close)
            temperature.thread.start()
            self.output = HardwareOutput(gpio.write)
            self.resources.callback(self.output.close)
            self.input = HardwareInput(imu, gpio, temperature)
            self.metadata = asdict(self.config) | {
                "w1_device": str(candidates[0]),
                "imu_who_am_i": imu.who_am_i,
                "imu_dlpf_register": imu.dlpf_register,
            }
            return self
        except BaseException:
            self.resources.close()
            raise

    def __exit__(self, *args):
        return self.resources.__exit__(*args)
