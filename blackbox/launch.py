"""Start collector and dashboard with one data directory and the current interpreter."""

import argparse
from contextlib import ExitStack
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
from time import sleep


from .storage import add_storage_options


LOG = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]


def stop_child(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=30)
        except subprocess.TimeoutExpired:
            LOG.error("进程 %s 未在 30 秒内退出，强制终止；下次启动将恢复中断行程", child.pid)
            child.kill()
            child.wait()


def main():
    parser = argparse.ArgumentParser(description="同时运行运输采集和手机看板；Ctrl+C 停止两者")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--mode", choices=("simulator", "hardware"), default="simulator")
    parser.add_argument("--hardware-config", type=Path)
    parser.add_argument("--host", default="127.0.0.1", help="同网手机访问时显式设为 0.0.0.0")
    parser.add_argument("--port", type=int, default=8501)
    add_storage_options(parser)
    args = parser.parse_args()
    if os.name != "posix":
        parser.error("正式采集与看板联动入口需要 Linux")
    if not 1 <= args.port <= 65535:
        parser.error("端口须为 1..65535")
    if (args.mode == "hardware") != (args.hardware_config is not None):
        parser.error("硬件模式必须且仅在该模式下指定 --hardware-config")
    data_dir = args.data_dir.resolve()
    collector_command = [sys.executable, "-m", "blackbox.collector", "--data-dir", str(data_dir), "--mode", args.mode,
                         "--zip-level", str(args.zip_level), "--commit-window-ms", str(args.commit_window_ms)]
    if args.hardware_config is not None:
        collector_command.extend(["--hardware-config", str(args.hardware_config.resolve())])
    dashboard_command = [sys.executable, "-m", "streamlit", "run", str(ROOT / "blackbox/dashboard.py"),
                         "--server.address", args.host, "--server.port", str(args.port), "--server.headless", "true"]
    environment = os.environ | {"BLACKBOX_DATA_DIR": str(data_dir)}
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    stopping = False

    def request_stop(*_):
        # 信号可在 Popen、登记清理或 wait 中送达；只置位，不抛异常或获取锁。
        nonlocal stopping
        stopping = True

    with ExitStack() as cleanup:
        for number in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(number, request_stop)
            cleanup.callback(signal.signal, number, previous)
        if stopping:
            return
        collector = subprocess.Popen(collector_command, cwd=ROOT, env=environment)
        cleanup.callback(stop_child, collector)
        if stopping:
            return
        # 看板自行查询采集就绪状态；历史遗留套接字不能证明本次子进程已启动。
        dashboard = subprocess.Popen(dashboard_command, cwd=ROOT, env=environment)
        cleanup.callback(stop_child, dashboard)
        LOG.info("采集模式 %s；看板监听 %s:%s；数据目录 %s", args.mode, args.host, args.port, data_dir)
        while not stopping and collector.poll() is None and dashboard.poll() is None:
            sleep(0.2)
        if not stopping:
            parser.exit(1, f"子进程结束：collector={collector.poll()}, dashboard={dashboard.poll()}\n")
        LOG.info("停止看板与采集，等待记录收尾")


if __name__ == "__main__":
    main()
