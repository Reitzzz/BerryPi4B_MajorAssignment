from dataclasses import asdict
from enum import Enum
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from blackbox.hardware import GPIO, Hardware, HardwareConfig, HardwareInput, MPU6050, TemperatureWorker, read_temperature
from blackbox.outputs import HardwareOutput


class HardwareConfigTest(unittest.TestCase):
    def test_example_and_invalid_configuration(self):
        example = Path(__file__).resolve().parents[1] / "config/hardware.example.json"
        self.assertEqual(HardwareConfig.load(example), HardwareConfig())
        with TemporaryDirectory() as directory:
            path = Path(directory) / "hardware.json"
            for overrides in ({"lid_pin": 4}, {"lid_pin": 27}, {"lid_active_low": 0}, {"imu_address": 0x70},
                              {"accel_range_g": 3}, {"dlpf": 0}, {"button_bias": "floating"},
                              {"gpio_chip": "GPIO0"}, {"w1_device": "../secret"}, {"misspelled": 1}):
                with self.subTest(overrides=overrides):
                    path.write_text(json.dumps(overrides), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        HardwareConfig.load(path)


class SensorTest(unittest.TestCase):
    def fake_bus(self, identity, registers=None, block=None):
        bus = Mock()
        registers = {0x75: identity} if registers is None else registers
        bus.read_byte_data.side_effect = lambda address, register: registers.get(register, 0)
        bus.write_byte_data.side_effect = lambda address, register, value: registers.update({register: value})
        bus.read_i2c_block_data.return_value = [1, 0x10, 0, 0xF0, 0, 0x7F, 0xFF] if block is None else block
        return bus, registers

    def test_mpu6050_configuration_scaling_and_no_new_data(self):
        bus, registers = self.fake_bus(0x68)
        with patch("blackbox.hardware.sleep"):
            imu = MPU6050(bus, 0x69, 8, 3)
        self.assertEqual(registers[0x19], 19)
        self.assertEqual(registers[0x1C], 16)
        self.assertEqual(registers[0x1A], 3)
        self.assertEqual(registers[0x38], 1)
        self.assertNotIn(0x1D, registers)  # 6050 上 0x1D 是保留位
        self.assertEqual(imu.read(), (1.0, -1.0, 32767 / 4096))
        bus.read_i2c_block_data.return_value = [0, 0x10, 0, 0xF0, 0, 0x7F, 0xFF]
        self.assertIsNone(imu.read())
        bus.read_i2c_block_data.assert_called_with(0x69, 0x3A, 7)
        registers[0x75] = 0x71
        with self.assertRaisesRegex(ValueError, "WHO_AM_I"):
            MPU6050(bus, 0x68, 8, 3)

    def test_mpu6500_sets_accel_dlpf_and_reports_identity(self):
        bus, registers = self.fake_bus(0x70)
        with patch("blackbox.hardware.sleep"):
            imu = MPU6050(bus, 0x68, 8, 3)
        self.assertEqual((imu.who_am_i, imu.dlpf_register), (0x70, 0x1D))
        # 6500 的 CONFIG(0x1A) 只滤陀螺仪，加速度低通必须另写 0x1D。
        self.assertEqual((registers[0x1A], registers[0x1D]), (3, 3))
        self.assertEqual(imu.read(), (1.0, -1.0, 32767 / 4096))

    def test_mpu_rewrites_configuration_after_silent_reset(self):
        bus, registers = self.fake_bus(0x70)
        with patch("blackbox.hardware.sleep"):
            imu = MPU6050(bus, 0x68, 8, 3)
        registers[0x19] = 0     # 分频掉回 1 kHz
        registers[0x1C] = 0     # 量程掉回 ±2 g
        imu.checked_at -= MPU6050.DRIFT_CHECK_SECONDS * 2
        with self.assertRaisesRegex(OSError, "配置被复位"):
            imu.read()
        self.assertEqual((registers[0x19], registers[0x1C]), (19, 16))
        self.assertEqual(imu.read(), (1.0, -1.0, 32767 / 4096))

    def test_mpu_rejects_configuration_that_does_not_read_back(self):
        bus = Mock()
        bus.read_byte_data.side_effect = lambda address, register: 0x68 if register == 0x75 else 0
        with patch("blackbox.hardware.sleep"), self.assertRaisesRegex(OSError, "0x6b.*回读不符"):
            MPU6050(bus, 0x68, 8, 3)

    def test_temperature_crc_stale_scratchpad_and_valid_85(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "w1_slave"
            for body, expected in (
                ("50 05 4b 46 7f ff 10 10 00 : crc=00 YES\n50 05 4b 46 7f ff 10 10 00 t=85000\n", 85),
                ("90 01 4b 46 7f ff 10 10 00 : crc=00 YES\n90 01 4b 46 7f ff 10 10 00 t=25000\n", 25),
                ("50 05 4b 46 7f ff 0c 10 00 : crc=00 YES\n50 05 4b 46 7f ff 0c 10 00 t=85000\n", None),
                ("50 05 4b 46 7f ff 10 10 00 : crc=00 NO\n50 05 4b 46 7f ff 10 10 00 t=85000\n", None),
                ("bad data", None),
            ):
                with self.subTest(body=body):
                    path.write_text(body, encoding="ascii")
                    if expected is None:
                        with self.assertRaises(ValueError):
                            read_temperature(path)
                    else:
                        self.assertEqual(read_temperature(path), expected)

    def test_temperature_enforces_both_range_limits(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "w1_slave"
            for value in (-55001, -55000, 125000, 125001):
                with self.subTest(value=value):
                    path.write_text(f"90 01 4b 46 7f ff 10 10 00 : crc=00 YES\nt={value}\n", encoding="ascii")
                    if value in (-55001, 125001):
                        with self.assertRaisesRegex(ValueError, "量程"):
                            read_temperature(path)
                    else:
                        self.assertEqual(read_temperature(path), value / 1000)

    def test_temperature_handoff_latest_once_stale_and_racing_completion(self):
        worker = TemperatureWorker(lambda: 22)
        worker.publish(21, 10)
        worker.publish(22, 10.02)
        self.assertEqual(worker.take(10.01, 10), (None, {}))
        value, diagnostic = worker.take(10.03, 10)
        self.assertEqual(value, 22)
        self.assertEqual(diagnostic["temperature_overwritten"], 1)
        self.assertEqual(diagnostic["temperature_delay_ms"], 10)
        self.assertEqual(worker.take(10.04, 10), (None, {}))
        worker.publish(25, 10.1)
        self.assertIn("超过", worker.take(11.101, 10)[1]["temperature_error"])
        worker.publish(26, 11.2)
        self.assertIn("开始前", worker.take(11.4, 11.3)[1]["temperature_error"])
        worker.publish(None, 12, "CRC failed")
        self.assertEqual(worker.take(12.01, 10)[0], None)

    def test_trip_boundary_drops_idle_slot_and_delayed_old_publication(self):
        worker = TemperatureWorker(lambda: 22)
        worker.publish(20, 9)
        worker.publish(21, 9.5)
        worker.begin_trip(10)
        self.assertEqual(worker.take(10, 10), (None, {}))
        worker.publish(22, 10.01)
        worker.publish(19, 9.9)  # 旧转换在清槽后才取得发布锁，不能覆盖新结果。
        value, diagnostic = worker.take(10.02, 10)
        self.assertEqual(value, 22)
        self.assertEqual(diagnostic["temperature_overwritten"], 0)
        worker.publish(23, 10.03)
        worker.publish(24, 10.04)
        self.assertEqual(worker.take(10.05, 10)[1]["temperature_overwritten"], 1)

    def test_unexpected_temperature_thread_failure_reaches_consumer(self):
        failure = TypeError("broken reader")
        worker = TemperatureWorker(Mock(side_effect=failure))
        self.addCleanup(worker.close)
        with self.assertLogs("blackbox.hardware", level="ERROR"):
            worker.thread.start()
            worker.thread.join(timeout=1)
        self.assertFalse(worker.thread.is_alive())
        with self.assertRaisesRegex(RuntimeError, "温度采集线程") as raised:
            worker.take(1, 0)
        self.assertIs(raised.exception.__cause__, failure)

    def test_temperature_worker_does_not_block_other_channels(self):
        entered, release = Event(), Event()
        def read():
            entered.set()
            release.wait(2)
            return 23
        worker = TemperatureWorker(read)
        worker.thread.start()
        try:
            self.assertTrue(entered.wait(1))
            gpio = Mock()
            gpio.read.return_value = (False, True)
            imu = Mock()
            imu.read.return_value = (0, 0, 1)
            inputs = HardwareInput(imu, gpio, worker)
            self.assertEqual(inputs.read(), ((0, 0, 1), False, True, {}))
            self.assertEqual(worker.take(monotonic(), 0), (None, {}))
            imu.read.side_effect = OSError("I²C missing")
            self.assertIsNone(inputs.read()[0])
        finally:
            release.set()
            worker.close()

    def test_temperature_worker_peek_is_non_consuming_and_take_still_receives_value(self):
        worker = TemperatureWorker(lambda: 23.5, clock=lambda: 10.0)
        worker.publish(23.5, 10.0, None)
        v1, d1 = worker.peek(10.2, started=None)
        v2, d2 = worker.peek(10.3, started=None)
        self.assertEqual(v1, 23.5)
        self.assertEqual(v2, 23.5)
        self.assertNotIn("temperature_error", d1)
        self.assertNotIn("temperature_error", d2)
        # 消费读取仍能拿到这次温度读数，之后再 take 才清空
        v3, _ = worker.take(10.4, started=None)
        v4, _ = worker.take(10.5, started=None)
        self.assertEqual(v3, 23.5)
        self.assertIsNone(v4)


class GPIOTest(unittest.TestCase):
    def test_gpio_polarity_exclusive_request_off_and_release(self):
        class Value(Enum):
            INACTIVE = 0
            ACTIVE = 1
        api = Mock()
        api.line.Value = Value
        api.line.Direction = SimpleNamespace(INPUT="in", OUTPUT="out")
        api.line.Bias = SimpleNamespace(DISABLED="off", PULL_UP="up", PULL_DOWN="down")
        api.LineSettings.side_effect = lambda **kwargs: kwargs
        api.Chip.return_value.__enter__ = Mock(return_value=SimpleNamespace(
            get_info=lambda: SimpleNamespace(label="pinctrl-bcm2711")))
        api.Chip.return_value.__exit__ = Mock(return_value=False)
        gpio = GPIO(HardwareConfig(), api)
        settings = api.request_lines.call_args.kwargs["config"]
        self.assertTrue(settings[27]["active_low"])
        self.assertEqual(settings[25]["output_value"], Value.INACTIVE)
        api.request_lines.return_value.get_values.return_value = [Value.ACTIVE, Value.INACTIVE]
        self.assertEqual(gpio.read(), (True, False))
        gpio.write(True, True, False, True)
        self.assertEqual(api.request_lines.return_value.set_values.call_args.args[0],
                         {22: Value.ACTIVE, 23: Value.ACTIVE, 24: Value.INACTIVE, 25: Value.ACTIVE})
        gpio.close()
        api.request_lines.return_value.release.assert_called_once()
        self.assertTrue(all(value == Value.INACTIVE for value in
                            api.request_lines.return_value.set_values.call_args.args[0].values()))

    def test_wrong_gpio_label_fails_before_requesting_lines(self):
        api = Mock()
        api.Chip.return_value.__enter__ = Mock(return_value=SimpleNamespace(
            get_info=lambda: SimpleNamespace(label="different-chip")))
        api.Chip.return_value.__exit__ = Mock(return_value=False)
        with self.assertRaisesRegex(ValueError, "芯片标签"):
            GPIO(HardwareConfig(), api)
        api.request_lines.assert_not_called()

    def test_initialization_failure_releases_gpio_and_bus(self):
        bus = Mock()
        with (patch.dict("sys.modules", {"gpiod": Mock(), "smbus2": SimpleNamespace(SMBus=lambda _: bus)}),
              patch("blackbox.hardware.GPIO") as gpio,
              patch("blackbox.hardware.MPU6050", side_effect=ValueError("wrong device"))):
            with self.assertRaisesRegex(ValueError, "wrong device"), Hardware(HardwareConfig()):
                self.fail("不可在初始化失败后继续")
            gpio.return_value.close.assert_called_once()
            bus.close.assert_called_once()

    def test_missing_ambiguous_or_unreadable_temperature_device_fails_initialization(self):
        for candidates, exists in (([], False), ([Path("28-a"), Path("28-b")], True), ([Path("28-a")], False)):
            with (self.subTest(candidates=candidates, exists=exists),
                  patch.dict("sys.modules", {"gpiod": Mock(), "smbus2": SimpleNamespace(SMBus=Mock())}),
                  patch("blackbox.hardware.GPIO") as gpio, patch("blackbox.hardware.MPU6050"),
                  patch("blackbox.hardware.Path.glob", return_value=iter(candidates)),
                  patch("blackbox.hardware.Path.is_file", return_value=exists),
                  patch("blackbox.hardware.TemperatureWorker") as temperature,
                  self.assertRaisesRegex(ValueError, "唯一 DS18B20")):
                with Hardware(HardwareConfig()):
                    self.fail("必要设备未确认，不能完成初始化")
            gpio.return_value.close.assert_called_once()
            temperature.assert_not_called()

    def test_initialized_hardware_stops_workers_before_releasing_devices(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "w1_slave").write_text("90 01 4b 46 7f ff 10 10 00 : crc=00 YES\nt=25000\n", encoding="ascii")
            bus, gpio, imu = Mock(), Mock(), Mock()
            gpio.read.return_value = (False, True)
            imu.read.return_value = (0, 0, 1)
            imu.who_am_i, imu.dlpf_register = 0x70, 0x1D
            with (patch.dict("sys.modules", {"gpiod": Mock(), "smbus2": SimpleNamespace(SMBus=lambda _: bus)}),
                  patch("blackbox.hardware.GPIO", return_value=gpio),
                  patch("blackbox.hardware.MPU6050", return_value=imu)):
                with Hardware(HardwareConfig(w1_device=str(path))) as hardware:
                    self.assertEqual(hardware.metadata["w1_device"], str(path))
                    # 证据包要能自证硅片型号与实际写入的 DLPF 寄存器。
                    self.assertEqual((hardware.metadata["imu_who_am_i"],
                                      hardware.metadata["imu_dlpf_register"]), (0x70, 0x1D))
                    self.assertEqual(hardware.input.read()[:3], ((0, 0, 1), False, True))
                    self.assertTrue(hardware.input.temperature.thread.is_alive())

                    def close_bus():
                        self.assertFalse(hardware.output.thread.is_alive())
                        self.assertFalse(hardware.input.temperature.thread.is_alive())

                    bus.close.side_effect = close_bus
                    gpio.close.side_effect = lambda: bus.close.assert_called_once()
                bus.close.assert_called_once()
                gpio.close.assert_called_once()
                self.assertEqual(gpio.write.call_args.args, (False, False, False, False))


class OutputTest(unittest.TestCase):
    def test_steady_light_does_not_notify_worker_for_identical_commands(self):
        output = HardwareOutput(lambda *pins: None)
        self.addCleanup(output.close)
        output.set("GREEN")
        with patch.object(output.condition, "notify", wraps=output.condition.notify) as notify:
            for _ in range(100):
                output.set("GREEN")
            notify.assert_not_called()
            output.set("OFF")
            notify.assert_called_once()

    def test_background_output_failure_is_reported_on_next_command(self):
        now, fail_next = [10.0], [False]
        failure = OSError("background GPIO write failed")

        def write(*value):
            if fail_next[0]:
                fail_next[0] = False
                raise failure

        output = HardwareOutput(write, clock=lambda: now[0])
        self.addCleanup(output.close)
        output.set("RED_FLASH")
        with self.assertLogs("blackbox.outputs", level="ERROR"):
            with output.condition:
                now[0], fail_next[0] = 10.3, True
                output.condition.notify()
            output.thread.join(timeout=1)
        self.assertFalse(output.thread.is_alive())
        with self.assertRaisesRegex(RuntimeError, "声光输出失败") as raised:
            output.set("OFF")
        self.assertIs(raised.exception.__cause__, failure)

    def test_flash_burst_expiry_extension_and_shutdown_without_sampling(self):
        values = []
        output = HardwareOutput(lambda *value: values.append((monotonic(), value)))
        try:
            start = monotonic()
            output.set("RED_FLASH", start + 0.15)
            output.set("RED_FLASH", start + 0.55)
            sleep(0.35)
            self.assertTrue(any(not value[0] for _, value in values[2:]))
            sleep(0.3)
            self.assertFalse(values[-1][1][3])
            self.assertTrue(any(t > start + 0.15 and value[3] for t, value in values))
            output.set("BLUE", monotonic() + 1)
            output.set("OFF")
            self.assertEqual(values[-1][1], (False, False, False, False))
        finally:
            output.close()
        self.assertFalse(output.thread.is_alive())

    def test_output_failure_is_reported_to_collector(self):
        write = Mock()
        output = HardwareOutput(write)
        try:
            write.side_effect = OSError("GPIO failed")
            with self.assertRaises(OSError):
                output.set("BLUE")
        finally:
            with self.assertLogs("blackbox.outputs", level="ERROR"):
                output.close()
