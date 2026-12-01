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
    def test_mpu_configuration_scaling_and_no_new_data(self):
        bus = Mock()
        registers = {0x75: 0x68, 0x3A: 1}
        bus.read_byte_data.side_effect = lambda address, register: registers.get(register, 0)
        bus.write_byte_data.side_effect = lambda address, register, value: registers.update({register: value})
        bus.read_i2c_block_data.return_value = [0x10, 0, 0xF0, 0, 0x7F, 0xFF]
        with patch("blackbox.hardware.sleep"):
            imu = MPU6050(bus, 0x69, 8, 3)
        self.assertEqual(registers[0x19], 19)
        self.assertEqual(registers[0x1C], 16)
        self.assertEqual(registers[0x1A], 3)
        self.assertEqual(registers[0x38], 1)
        self.assertEqual(imu.read(), (1.0, -1.0, 32767 / 4096))
        registers[0x3A] = 0
        self.assertIsNone(imu.read())
        bus.read_i2c_block_data.assert_called_once_with(0x69, 0x3B, 6)
        registers[0x75] = 0x71
        with self.assertRaisesRegex(ValueError, "WHO_AM_I"):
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

    def test_initialization_failure_releases_gpio_and_bus(self):
        bus = Mock()
        with (patch.dict("sys.modules", {"gpiod": Mock(), "smbus2": SimpleNamespace(SMBus=lambda _: bus)}),
              patch("blackbox.hardware.GPIO") as gpio,
              patch("blackbox.hardware.MPU6050", side_effect=ValueError("wrong device"))):
            with self.assertRaisesRegex(ValueError, "wrong device"), Hardware(HardwareConfig()):
                self.fail("不可在初始化失败后继续")
            gpio.return_value.close.assert_called_once()
            bus.close.assert_called_once()


class OutputTest(unittest.TestCase):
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
