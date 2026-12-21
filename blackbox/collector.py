import argparse
import json
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
import stat
import signal
from threading import Event, Lock, Thread, Timer
from time import monotonic

from .accounts import Accounts
from .control import REQUEST_TIMEOUT, Command, Rejected, socket_path, unix_server
from .engine import DebouncedSwitch, Frame, Settings, TripMonitor
from .experiment import Experiment
from .inputs import DEMO_SCENARIO, UPRIGHT, value_at
from .monitoring import Monitoring
from .storage import (
    Record, TripWriter, add_storage_options, archive_trip, load_trip_metadata, own_data_dir,
    recover_interrupted, scenario_from_trip, settings_from_trip, trip_path,
)
from .verify import ensure_device_keypair


LOG = logging.getLogger(__name__)
PERIOD = 0.020
PREFLIGHT_SETTINGS = Settings()
STOPPED_MESSAGE = "采集进程已停止"


class SimulatedOutput:
    def __init__(self):
        self.lock = Lock()
        self.timer = None
        self.deadline = None
        self.led = "OFF"

    def set(self, led, deadline=None):
        with self.lock:
            if led != self.led:
                self.led = led
                LOG.info("模拟 RGB %s", led)
            if deadline == self.deadline:
                return
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            was_buzzing = self.deadline is not None
            delay = 0 if deadline is None else deadline - monotonic()
            self.deadline = deadline if delay > 0 else None
            if self.deadline is not None:
                self.timer = Timer(delay, self.silence, (deadline,))
                self.timer.daemon = True
                self.timer.start()
            if was_buzzing != (self.deadline is not None):
                LOG.info("模拟蜂鸣器 %s", "鸣叫" if self.deadline is not None else "静音")

    def silence(self, deadline):
        with self.lock:
            if self.deadline == deadline:
                self.deadline = self.timer = None
                LOG.info("模拟蜂鸣器 静音")


@dataclass
class ActiveTrip:
    command: Command
    monitor: TripMonitor
    writer: TripWriter
    started_at: float
    end_replies: list[Future] = field(default_factory=list)
    last_temp_slot: int = -1
    monitoring: Monitoring = field(init=False)
    experiment: Experiment | None = field(init=False)
    start_result: Future = field(default_factory=Future, init=False)
    start_guard: Lock = field(default_factory=Lock, init=False)
    first_sample_queued: bool = field(default=False, init=False)

    def __post_init__(self):
        self.monitoring = Monitoring(self.monitor.cfg)
        self.experiment = Experiment() if self.command.scenario == "experiment" else None
        self.writer.ready.add_done_callback(self._on_writer_ready)
        self.writer.finished.add_done_callback(self._on_writer_finished)

    def resolve_start(self, result):
        with self.start_guard:
            if not self.start_result.done():
                self.start_result.set_result(result)

    def subscribe_start(self, reply):
        def _forward(done):
            if not reply.done():
                reply.set_result(done.result())
        self.start_result.add_done_callback(_forward)

    def _on_writer_ready(self, ready):
        error = ready.exception()
        if error is not None:
            self.resolve_start({
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": f"行程创建失败：{error}",
            })

    def _on_writer_finished(self, finished):
        error = finished.exception()
        if error is not None:
            self.resolve_start({
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": f"记录中断：{error}",
            })
        else:
            self.resolve_start({"ok": False, "message": "行程在首帧落盘前已停止"})

    def progress(self):
        monitor = self.monitor
        cfg = monitor.cfg
        t = monitor.last_t
        tilt_ms = 0
        imu_fresh = monitor.last_accel is not None and t - monitor.last_accel <= cfg.max_sample_gap_ms
        if monitor.tilt_since is not None and imu_fresh:
            tilt_ms = monitor.last_accel - monitor.tilt_since
        reference_count = len(monitor.initial_vectors) if imu_fresh else 0
        return self.monitoring.summary() | {
            "trip_id": self.trip_id,
            "request_ms": monitor.request_ms, "risk_ms": monitor.risk_ms,
            "reference_samples": cfg.reference_samples if monitor.reference is not None else reference_count,
            "baseline_samples": cfg.baseline_samples if monitor.baseline is not None else len(monitor.initial_temps),
            "baseline_c": monitor.baseline, "tilt_elapsed_ms": tilt_ms,
            "grant_remaining_ms": max(0, monitor.grant_end - t) if t is not None else 0,
        }

    @property
    def trip_id(self):
        return self.command.trip_id


class Collector:
    def __init__(self, data_dir, hardware=None, *, zip_level=6, commit_window_ms=100):
        self.data_dir = data_dir
        self.zip_level = zip_level
        self.commit_window_ms = commit_window_ms
        self.commands = Queue(maxsize=32)
        self.command_guard = Lock()
        self.stop = Event()
        self.lid_open = False
        self.button_until = 0.0
        self.preflight = DebouncedSwitch()
        self.pending_lid = None
        self.active = None
        self.archive_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="archive-retry")
        self.archive_retries = {}
        self.hardware = hardware
        self.mode = "hardware" if hardware is not None else "simulator"
        self.output = hardware.output if hardware is not None else SimulatedOutput()
        ensure_device_keypair(Path(self.data_dir))

    def submit(self, command):
        reply = Future()
        with self.command_guard:
            if self.stop.is_set():
                raise Rejected(STOPPED_MESSAGE)
            try:
                self.commands.put_nowait((command, reply))
            except Full as error:
                raise Rejected("命令队列已满，请稍后重试") from error
        return reply.result(timeout=REQUEST_TIMEOUT - 1)

    def start(self, command, reply, now):
        command = replace(command, settings=replace(command.settings, request_ttl_ms=300_000))
        if (command.scenario == "hardware") != (self.mode == "hardware"):
            raise Rejected("发运输入方式与采集进程模式不符")
        if self.active is not None:
            if self.active.trip_id == command.trip_id:
                if (command.settings == self.active.command.settings and command.scenario == self.active.command.scenario
                        and command.shipment == self.active.command.shipment):
                    self.active.subscribe_start(reply)
                    return
                raise Rejected("该行程编号已用于不同的发运配置", code="trip_id_conflict")
            raise Rejected("已有行程进行中", code="trip_active")
        if self.archive_retries:
            # 归档重试会占满 4B 的 CPU 与 SD 卡带宽，与实时落盘同时跑不划算。
            raise Rejected("正在归档历史行程，请稍后再开始运输")
        formal = trip_path(self.data_dir, command.trip_id)
        lab = trip_path(self.data_dir / "experiments", command.trip_id)
        path, other = (lab, formal) if command.scenario == "experiment" else (formal, lab)
        if other.exists():
            raise Rejected("该行程编号已用于不同的发运配置", code="trip_id_conflict")
        if path.exists():
            trip = load_trip_metadata(path)
            if (scenario_from_trip(trip) != command.scenario or command.settings != settings_from_trip(trip)
                    or json.loads(trip.get("shipment_json") or "null") != command.shipment):
                raise Rejected("该行程编号已用于不同的发运配置", code="trip_id_conflict")
            reply.set_result({"ok": True, "status": trip.get("status"), "trip_id": command.trip_id})
            return
        if self.preflight.value is not False or self.preflight.candidate is not False:
            raise Rejected("箱盖尚未确认闭合", code="lid_not_closed")
        self.active = ActiveTrip(
            command, TripMonitor(command.settings, retain_events=False),
            TripWriter(path, command.trip_id, command.settings, command.scenario,
                       hardware_config=self.hardware.metadata if self.hardware is not None else None,
                       shipment=command.shipment, zip_level=self.zip_level, commit_window_ms=self.commit_window_ms),
            now,
        )
        self.active.subscribe_start(reply)
        if self.hardware is not None:
            self.hardware.input.temperature.begin_trip(now)

    def end(self, command, reply):
        if self.active is not None and self.active.trip_id == command.trip_id:
            if self.active.writer.stopping.is_set():
                self.active.end_replies.append(reply)
                return
            try:
                self.output.set("OFF")
            except (OSError, RuntimeError) as error:
                LOG.error("关闭声光失败，行程已按中断收尾（trip_id=%s）：%s", command.trip_id, error)
                self.active.writer.finish(False, f"关闭声光失败：{error}")
                reply.set_result({
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": False,
                    "message": "关闭声光失败，行程已按中断收尾，请核对当前行程状态",
                })
                return
            self.active.writer.finish(True)
            self.active.end_replies.append(reply)
            return
        if command.trip_id in self.archive_retries:
            self.archive_retries[command.trip_id][1].append(reply)
            return
        path = trip_path(self.data_dir, command.trip_id)
        if not path.exists() and self.mode == "simulator":
            path = trip_path(self.data_dir / "experiments", command.trip_id)
        if path.exists():
            trip = load_trip_metadata(path)
            archive = path.parent / "evidence.zip"
            completed = trip.get("status") == "COMPLETED"
            if completed and not archive.is_file():
                if self.active is not None:
                    raise Rejected("请在当前行程结束后重试归档")
                job = self.archive_executor.submit(archive_trip, path, zip_level=self.zip_level)
                self.archive_retries[command.trip_id] = job, [reply]
                return
            reply.set_result({"ok": completed, "status": trip.get("status"),
                              "archive_ready": completed and archive.is_file()})
            return
        raise Rejected("未找到该行程")

    def finish_archive_retries(self):
        for trip_id, (job, replies) in list(self.archive_retries.items()):
            if not job.done():
                continue
            try:
                job.result()
                result = {"ok": True, "status": "COMPLETED", "archive_ready": True}
            except Exception as error:
                LOG.error("行程 %s 归档重试失败：%s", trip_id, error)
                result = {"ok": False, "message": str(error)}
            for reply in replies:
                reply.set_result(result)
            del self.archive_retries[trip_id]

    def self_check(self, now):
        if self.active is not None:
            raise Rejected("请在发运前检查设备")
        closed = self.preflight.value is False and self.preflight.candidate is False
        if self.hardware is None:
            return {"ok": True, "mode": self.mode, "lid_closed": closed, "simulated": True}
        inputs = self.hardware.input
        accel, lid, button, errors = inputs.read()
        temp_reader = getattr(inputs.temperature, "peek", inputs.temperature.take)
        temp, diag = temp_reader(now, started=None)
        return {"ok": True, "mode": self.mode, "lid_closed": closed and lid is False,
                "imu": accel, "lid_open": lid, "button_pressed": button, "temp_c": temp,
                "errors": errors | {k: v for k, v in diag.items() if k == "temperature_error"}}

    def handle_command(self, command, reply, now):
        if command.action == "self_check":
            reply.set_result(self.self_check(now))
            return None
        if command.action == "status":
            result = {"ok": True, "mode": self.mode, "lid_closed":
                      self.preflight.value is False and self.preflight.candidate is False}
            active = self.active
            if (active is not None and not active.writer.stopping.is_set()
                    and (command.actor == "shipper" or
                         (active.experiment is None and command.actor == active.monitor.cfg.receiver_id))):
                result["monitoring"] = active.progress()
                result["monitoring"]["scenario"] = active.command.scenario
            reply.set_result(result)
            return None
        if self.mode == "hardware" and command.action in ("set_lid", "press_button", "inject"):
            raise Rejected("硬件模式不接受模拟箱盖或按钮命令")
        if command.action == "start":
            self.start(command, reply, now)
            return None
        if command.action == "end":
            self.end(command, reply)
            return None
        if self.active is None:
            if command.action == "set_lid" and command.trip_id is None:
                if self.pending_lid is not None:
                    self.pending_lid.set_result({"ok": False, "message": "箱盖指令已被后续操作替换"})
                self.lid_open = command.lid_open
                self.pending_lid = reply
                return None
            raise Rejected("当前没有行程")
        if command.trip_id != self.active.trip_id or self.active.writer.stopping.is_set():
            raise Rejected("该行程已切换或正在结案")
        if command.action == "inject":
            if self.active.experiment is None or command.actor != "shipper":
                raise Rejected("只能由发运人向隔离实验注入输入")
            self.active.experiment.inject(command.stimulus)
            return None, reply
        if self.active.experiment is not None:
            raise Rejected("隔离实验仅接受实验输入")
        if command.action in ("grant", "reject"):
            if command.decision is None or command.decision.action != command.action:
                raise Rejected("请提供匹配的签收决定")
            return command, reply
        if self.active.command.scenario == "demo":
            raise Rejected("固定行程回放期间由脚本提供箱盖和按键读数")
        if command.action == "set_lid":
            self.lid_open = command.lid_open
        else:
            self.button_until = now + 0.20
        reply.set_result({"ok": True})
        return None

    def tick(self, now=None):
        if self.archive_retries:
            self.finish_archive_retries()
        real_time = now is None
        reading = None
        lid = self.lid_open
        if self.hardware is not None:
            if self.active is None or self.active.writer.stopping.is_set():
                lid = self.hardware.input.read_lid()
            else:
                reading = self.hardware.input.read()
                lid = reading[1]
        now = monotonic() if real_time else now
        self.preflight.update(int(now * 1000), lid, PREFLIGHT_SETTINGS)
        if self.pending_lid is not None and self.preflight.value is self.lid_open:
            self.pending_lid.set_result({"ok": True})
            self.pending_lid = None
        active = self.active
        if active is not None and self.check_writer(active):
            self.active = None
        # 同毫秒不得消费授权或温度槽；下一周期按真实时刻继续。
        active = self.active
        if active is not None and active.monitor.last_t is not None and (
            int((now - active.started_at) * 1000) <= active.monitor.last_t
        ):
            return
        pending_grant = None
        try:
            command, reply = self.commands.get_nowait()
        except Empty:
            pass
        else:
            try:
                pending_grant = self.handle_command(command, reply, now)
            except Exception as error:
                # 已出队的回执必须在同一 tick 内答复，否则客户端要硬等超时。
                if not isinstance(error, (OSError, ValueError, sqlite3.Error, RuntimeError)):
                    LOG.exception("命令处理异常")
                if isinstance(error, Rejected):
                    result = {"ok": False, "message": str(error)}
                    if error.code:
                        result["code"] = error.code
                else:
                    result = {
                        "ok": False,
                        "unavailable": True,
                        "outcome_unknown": False,
                        "message": str(error),
                    }
                reply.set_result(result)
        active = self.active
        if active is not None and not active.writer.stopping.is_set():
            if self.hardware is not None and reading is None:
                reading = self.hardware.input.read()
                if real_time:
                    now = monotonic()
            self.sample(active, now, pending_grant, reading)
        elif pending_grant is not None:
            pending_grant[1].set_result({"ok": False, "message": "行程记录已停止"})

    def check_writer(self, active, *, update_output=True):
        writer = active.writer
        if not writer.finished.done():
            return False
        error = writer.finished.exception()
        if error is None:
            status = writer.finished.result()
            result = {"ok": status == "COMPLETED", "status": status, "archive_ready": status == "COMPLETED"}
        else:
            LOG.error("行程 %s 已停止：%s", active.trip_id, error)
            result = {"ok": False, "message": f"行程未能生成报告：{error}"}
        for reply in active.end_replies:
            reply.set_result(result)
        active.end_replies.clear()
        if update_output:
            try:
                self.output.set("OFF")
            except (OSError, RuntimeError) as error:
                # 声光是现场提示，关不掉也必须让活跃行程释放，否则整机再也开不了新趟。
                LOG.error("关闭声光失败，行程照常收尾：%s", error)
        self.button_until = 0
        return True

    def sample(self, active, now, pending_grant, reading=None):
        approval, future = pending_grant if pending_grant else (None, None)
        actor = approval.actor if approval else None
        try:
            t_ms = int((now - active.started_at) * 1000)
            diagnostics = {}
            if reading is not None:
                accel, lid_open, button, diagnostics = reading
                temp, temperature_diagnostics = self.hardware.input.temperature.take(now, active.started_at)
                diagnostics = diagnostics | temperature_diagnostics
            elif active.experiment is not None:
                slot = t_ms // 1000
                accel, temp, lid_open, diagnostics = active.experiment.sample(t_ms, slot != active.last_temp_slot)
                active.last_temp_slot = slot
                button = False
            else:
                accel, temp, lid_open = UPRIGHT, 22.0, self.lid_open
                button = now < self.button_until
                if active.command.scenario == "demo":
                    accel = value_at(t_ms, DEMO_SCENARIO.accel, UPRIGHT)
                    temp = value_at(t_ms, DEMO_SCENARIO.temp, temp)
                    lid_open = value_at(t_ms, DEMO_SCENARIO.lid, False)
                slot = t_ms // 1000
                if slot == active.last_temp_slot:
                    temp = None
                active.last_temp_slot = slot
            monitor = active.monitor
            update = monitor.feed_update(Frame(t_ms, accel, temp, lid_open, button, actor,
                                               approval.decision if approval else None))
            total, angle, delta = update.sample[8:11]
            active.monitoring.observe(t_ms, total, angle, temp, delta, lid_open, button, diagnostics)
            reply = None
            is_first_frame = not active.first_sample_queued
            if future is not None and actor is None:
                reply = future, {"ok": True, "t_ms": t_ms}
            elif future is not None:
                grant = next(event for event in update.new_events if event["kind"] in ("GRANT", "REJECT", "GRANT_DENIED"))
                reply = future, {"ok": grant["kind"] != "GRANT_DENIED", "message": grant["detail"]}
            elif is_first_frame:
                first_reply = Future()
                first_reply.add_done_callback(lambda done: active.resolve_start(done.result()))
                reply = first_reply, {"ok": True, "status": "RUNNING", "trip_id": active.trip_id}
            record = Record(update, monitor.baseline, monitor.reference, monitor.sign_requested,
                            monitor.grant_end, diagnostics, monitor.request_ms, monitor.risk_ms)
        except BaseException as error:
            # 记录尚未交给写端；先完成已出队命令的回执，再传播采样失败。
            LOG.warning("行程采样中断（stage=sample, trip_id=%s）：%s", active.trip_id, type(error).__name__)
            if future is not None:
                future.set_result({
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": False,
                    "message": f"采样中断：{error or type(error).__name__}",
                })
            if not active.first_sample_queued:
                active.resolve_start({
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": False,
                    "message": f"采样中断：{error or type(error).__name__}",
                })
            raise
        try:
            active.writer.record(record, reply)
            if is_first_frame:
                active.first_sample_queued = True
        except RuntimeError as error:
            active.writer.finish(False, str(error))
            LOG.warning("行程写入队列受限（stage=record, trip_id=%s）：%s", active.trip_id, type(error).__name__)
            if future is not None:
                future.set_result({
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": False,
                    "message": "写入队列已满，记录中断",
                })
            if not active.first_sample_queued:
                active.resolve_start({
                    "ok": False,
                    "unavailable": True,
                    "outcome_unknown": False,
                    "message": "写入队列已满，记录中断",
                })
            self.output.set("OFF")
            return
        deadline_ms = update.buzzer_deadline_ms
        self.output.set(update.sample[-2], active.started_at + deadline_ms / 1000 if deadline_ms is not None else None)

    def run(self):
        failure = "采集进程停止"
        try:
            while not self.stop.is_set():
                now = monotonic()
                self.tick()
                self.stop.wait(max(0, PERIOD - (monotonic() - now)))
        except Exception as error:
            failure = f"采集异常：{error}"
            raise
        finally:
            with self.command_guard:
                self.stop.set()
                while True:
                    try:
                        _, reply = self.commands.get_nowait()
                    except Empty:
                        break
                    reply.set_result({"ok": False, "message": STOPPED_MESSAGE})
            try:
                self.output.set("OFF")
            except (OSError, RuntimeError):
                LOG.exception("关闭输出失败，继续保存中断记录")
            if self.pending_lid is not None:
                self.pending_lid.set_result({"ok": False, "message": STOPPED_MESSAGE})
            try:
                if self.active is not None:
                    writer = self.active.writer
                    writer.finish(False, failure)
                    writer.thread.join()
                    self.check_writer(self.active, update_output=False)
            finally:
                self.archive_executor.shutdown(wait=True)
                self.finish_archive_retries()


def install_stop_handlers(collector, resources):
    """两个信号都只置位停止标志；清理期再按 Ctrl+C 不得打断落盘与套接字收尾。"""
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous = signal.signal(signum, lambda *_: collector.stop.set())
        resources.callback(signal.signal, signum, previous)


def main():
    parser = argparse.ArgumentParser(description="运行运输黑匣子采集进程")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--mode", choices=("simulator", "hardware"), default="simulator")
    parser.add_argument("--hardware-config", type=Path)
    parser.add_argument("--check-config", action="store_true", help="仅校验硬件配置，不访问设备")
    add_storage_options(parser)
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    config = None
    if args.mode == "hardware" or args.check_config:
        if args.hardware_config is None:
            parser.error("硬件模式须指定 --hardware-config")
        from .hardware import HardwareConfig
        try:
            config = HardwareConfig.load(args.hardware_config)
        except (OSError, ValueError) as error:
            parser.exit(1, f"硬件配置无效：{error}\n")
    elif args.hardware_config is not None:
        parser.error("--hardware-config 须与 --mode hardware 或 --check-config 一起使用")
    if args.check_config:
        print("硬件配置格式通过；尚未访问或验证实际设备。")
        return
    if os.name != "posix":
        parser.exit(1, "采集入口需要支持 Unix 域套接字的 Linux 环境。\n")
    try:
        accounts = Accounts.load(data_dir)
    except FileNotFoundError:
        parser.exit(1, "尚未初始化演示账号，请先用 python -m blackbox.accounts 为该数据目录初始化。\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"无法读取采集账号配置：{error}\n")
    path = socket_path(data_dir)
    with own_data_dir(data_dir), ExitStack() as resources:
        recover_interrupted(data_dir)
        recover_interrupted(data_dir / "experiments")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.parent.stat().st_mode & 0o077:
            parser.exit(1, "控制目录必须仅允许运行用户访问。\n")
        if path.exists():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                parser.exit(1, "控制地址已被其他文件占用。\n")
            path.unlink()
        hardware = None
        if args.mode == "hardware":
            from .hardware import Hardware
            try:
                hardware = resources.enter_context(Hardware(config))
            except (OSError, ValueError, RuntimeError) as error:
                parser.exit(1, f"硬件初始化失败：{error}\n")
        collector = Collector(data_dir, hardware, zip_level=args.zip_level, commit_window_ms=args.commit_window_ms)
        install_stop_handlers(collector, resources)
        with unix_server(path, accounts, collector) as server:
            path.chmod(0o600)
            thread = Thread(target=server.serve_forever, name="control")
            thread.start()
            LOG.info("等待行程，控制通道 %s", path)
            try:
                collector.run()
            except KeyboardInterrupt:
                pass
            finally:
                server.shutdown()
                thread.join()
                path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
