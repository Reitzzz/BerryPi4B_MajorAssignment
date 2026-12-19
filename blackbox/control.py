from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
import json
import socket
from socketserver import StreamRequestHandler, TCPServer, ThreadingMixIn

from .engine import Settings
from .experiment import DURATIONS
from .storage import TRIP_ID


REQUEST_LIMIT = 4096
REQUEST_TIMEOUT = 15
FIELDS = {
    "status": (set(), False),
    "self_check": (set(), False),
    "inject": ({"trip_id", "stimulus"}, True),
    "start": ({"trip_id", "receiver_id", "scenario", "thresholds"}, True),
    "end": ({"trip_id"}, True),
    "grant": ({"trip_id"}, True),
    "set_lid": ({"trip_id", "open"}, False),
    "press_button": ({"trip_id"}, True),
}


class Rejected(ValueError):
    """客户端可修正的命令错误。"""


@dataclass(frozen=True)
class Command:
    action: str
    actor: str
    trip_id: str | None
    settings: Settings | None = None
    scenario: str = "manual"
    lid_open: bool | None = None
    stimulus: str | None = None


def checked_thresholds(thresholds):
    limits = {"shock_g": (1.5, 16), "tilt_deg": (30, 180), "rise_c": (1.0, 100)}
    if not isinstance(thresholds, dict) or not thresholds.keys() <= limits.keys():
        raise Rejected("阈值配置无效")
    for name, value in thresholds.items():
        low, high = limits[name]
        if type(value) not in (int, float) or not low < value <= high:
            raise Rejected(f"{name} 阈值须大于 {low} 且不超过 {high}")
    return thresholds


def decode_request(raw, accounts):
    if not isinstance(raw, dict):
        raise Rejected("命令必须是 JSON 对象")
    action = raw.get("action")
    if not isinstance(action, str) or action not in FIELDS:
        raise Rejected("未知命令")
    keys, requires_trip = FIELDS[action]
    if raw.keys() != keys | {"action", "token"}:
        raise Rejected("命令字段无效")
    actor = accounts.identify(raw["token"])
    if actor is None:
        raise Rejected("请重新登录")
    if action not in ("grant", "status") and actor != "shipper":
        raise Rejected("该操作需要发运人账号")
    if action in ("status", "self_check"):
        return Command(action, actor, None)
    trip_id = raw["trip_id"]
    if (requires_trip or trip_id is not None) and (
        not isinstance(trip_id, str) or not TRIP_ID.fullmatch(trip_id)
    ):
        raise Rejected("行程编号无效")

    if action == "start":
        if raw["receiver_id"] != "receiver_a":
            raise Rejected("请选择预设收货人")
        scenario = raw["scenario"]
        if scenario not in ("manual", "demo", "hardware", "experiment"):
            raise Rejected("未知输入方式")
        thresholds = checked_thresholds(raw["thresholds"])
        settings = Settings(receiver_id=raw["receiver_id"], **thresholds)
        return Command(action, actor, trip_id, settings, scenario)

    if action == "inject":
        kind = raw["stimulus"]
        if not isinstance(kind, str) or kind not in DURATIONS:
            raise Rejected("未知实验输入")
        return Command(action, actor, trip_id, stimulus=kind)
    if action == "set_lid":
        if type(raw["open"]) is not bool:
            raise Rejected("箱盖状态须为布尔值")
        return Command(action, actor, trip_id, lid_open=raw["open"])
    return Command(action, actor, trip_id)


class ControlHandler(StreamRequestHandler):
    timeout = REQUEST_TIMEOUT

    def handle(self):
        try:
            line = self.rfile.readline(REQUEST_LIMIT + 1)
            if len(line) > REQUEST_LIMIT or not line.endswith(b"\n"):
                raise Rejected("命令必须是一行不超过 4096 字节的 JSON")
            try:
                raw = json.loads(line)
            except (UnicodeError, ValueError) as error:
                raise Rejected("命令 JSON 无效") from error
            command = decode_request(raw, self.server.accounts)
            result = self.server.collector.submit(command)
        except Rejected as error:
            result = {"ok": False, "message": str(error)}
        except (FutureTimeout, TimeoutError):
            result = {"ok": False, "outcome_unknown": True, "message": "命令超时，请核对行程当前状态"}
        try:
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            # 客户端已断开时命令已交给采集进程，不必再抛异常刷 traceback。
            return


def socket_path(data_dir):
    return data_dir / ".control" / "collector.sock"


def unix_server(path, accounts, collector):
    class UnixServer(ThreadingMixIn, TCPServer):
        address_family = socket.AF_UNIX
        daemon_threads = True

    server = UnixServer(str(path), ControlHandler)
    server.accounts = accounts
    server.collector = collector
    return server


def request(path, token, action, **fields):
    message = json.dumps({"action": action, "token": token, **fields}).encode("utf-8") + b"\n"
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(REQUEST_TIMEOUT + 1)
        client.connect(str(path))
        client.sendall(message)
        with client.makefile("rb") as stream:
            return json.loads(stream.readline())
