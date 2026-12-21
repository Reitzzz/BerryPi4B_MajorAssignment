from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
import json
import socket
from socketserver import StreamRequestHandler, TCPServer, ThreadingMixIn

from .engine import Decision, Settings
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
    "grant": ({"trip_id", "request_ms", "risk_ms"}, True),
    "reject": ({"trip_id", "request_ms"}, True),
    "set_lid": ({"trip_id", "open"}, False),
    "press_button": ({"trip_id"}, True),
}


class Rejected(ValueError):
    """客户端可修正的命令错误。"""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Command:
    action: str
    actor: str
    trip_id: str | None
    settings: Settings | None = None
    scenario: str = "manual"
    lid_open: bool | None = None
    stimulus: str | None = None
    decision: Decision | None = None
    shipment: dict | None = None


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
    if action == "start" and "shipment" in raw:
        keys = keys | {"shipment"}
    if raw.keys() != keys | {"action", "token"}:
        raise Rejected("命令字段无效")
    actor = accounts.identify(raw["token"])
    if actor is None:
        raise Rejected("请重新登录")
    if action not in ("grant", "reject", "status") and actor != "shipper":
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
        shipment = raw.get("shipment", {})
        lengths = {"task": 64, "instrument": 96, "notes": 256}
        if not isinstance(shipment, dict) or any(
            key not in lengths or not isinstance(text, str) or len(text) > lengths[key]
            for key, text in shipment.items()
        ):
            raise Rejected("发运信息字段或长度无效")
        return Command(action, actor, trip_id, settings, scenario, shipment=shipment or None)

    if action in ("grant", "reject"):
        try:
            decision = Decision(action, raw["request_ms"], raw.get("risk_ms"))
        except ValueError as error:
            raise Rejected(str(error)) from error
        return Command(action, actor, trip_id, decision=decision)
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
            if error.code:
                result["code"] = error.code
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


UNAVAILABLE_REASON_MESSAGES = {
    "device_offline": "设备已失联，云端暂停远程审批；请在设备所在局域网本地操作",
    "collector_unavailable": "设备本地采集器暂不可用，云端已暂停远程审批；请在现场核查采集器",
    "monitoring_stalled": "设备采集进度停顿，云端已暂停远程审批",
    "sync_lagging": "远程同步滞后，请等待元数据同步追平后再试",
    "events_incomplete": "风险事件摘要尚未同步完整，请稍后再试",
    "metadata_unavailable": "行程元数据暂不可用，命令未发出",
}

SAFE_UNAVAILABLE_MESSAGES = frozenset({
    *UNAVAILABLE_REASON_MESSAGES.values(),
    "行程元数据尚未同步，命令未发出",
    "审批服务暂时不可用，命令未发出",
    "审批服务暂时不可用，请核对当前行程状态",
    "审批服务暂时不可用，请先核对本趟最新记录",
    "审批服务暂时不可用，请稍后重试",
    "设备未在时限内回执，请先核对本趟最新记录",
    "审批命令在派发前已到期，未发送至设备",
    "远程审批命令到达边端时已过期，未执行",
    "远程审批命令发送前已过期，未执行",
    "本地采集器暂不可用，命令未送达",
    "命令超时，请核对行程当前状态",
    "操作执行状态未确认，请核对当前行程状态",
    "设备操作失败，请核对当前行程状态",
    "关闭声光失败，行程已按中断收尾，请核对当前行程状态",
    "采集器未确认，请核对记录",
    "未连接审批执行通道",
    "记录中断，存储服务暂不可用",
    "行程创建失败，存储服务暂不可用",
    "采样中断，采集服务暂不可用",
    "写入队列已满，记录中断",
})


def sanitize_unavailable_result(
    result: dict, *, action: str | None = None, stage: str | None = None,
) -> dict:
    """统一收口对外 503 不可用回执：保留全部结构化状态字段，按操作与阶段输出固定安全文案，避免泄漏底层异常或误报未执行。"""
    sanitized = dict(result)
    msg = sanitized.get("message")
    if isinstance(msg, str) and msg in SAFE_UNAVAILABLE_MESSAGES:
        return sanitized
    if isinstance(msg, str):
        if msg.startswith("行程创建失败"):
            sanitized["message"] = "行程创建失败，存储服务暂不可用"
            return sanitized
        if msg.startswith("记录中断"):
            sanitized["message"] = "记录中断，存储服务暂不可用"
            return sanitized
        if msg.startswith("采样中断"):
            sanitized["message"] = "采样中断，采集服务暂不可用"
            return sanitized
        if msg.startswith("关闭声光失败"):
            sanitized["message"] = "关闭声光失败，行程已按中断收尾，请核对当前行程状态"
            return sanitized
    block_reason = sanitized.get("approval_block_reason")
    if isinstance(block_reason, str) and block_reason in UNAVAILABLE_REASON_MESSAGES:
        sanitized["message"] = UNAVAILABLE_REASON_MESSAGES[block_reason]
        return sanitized
    is_approval = action in ("grant", "reject")
    if sanitized.get("collector_available") is False:
        sanitized["message"] = UNAVAILABLE_REASON_MESSAGES["collector_unavailable"]
    elif sanitized.get("device_offline"):
        sanitized["message"] = UNAVAILABLE_REASON_MESSAGES["device_offline"]
    elif sanitized.get("command_status") == "EXPIRED":
        sanitized["message"] = "审批命令在派发前已到期，未发送至设备"
    elif sanitized.get("command_status") == "TIMEOUT" or sanitized.get("outcome_unknown"):
        sanitized["message"] = (
            "审批执行状态未确认，请先核对本趟最新记录"
            if is_approval
            else "操作执行状态未确认，请核对当前行程状态"
        )
    elif is_approval:
        if stage in ("cloud_command", "card_callback", "remote_reply") and sanitized.get("outcome_unknown") is False:
            sanitized["message"] = "审批服务暂时不可用，命令未发出"
        else:
            sanitized["message"] = "审批服务暂时不可用，请核对当前行程状态"
    else:
        sanitized["message"] = "设备操作失败，请核对当前行程状态"
    return sanitized


def encode_request(token, action, **fields):
    """生成控制通道单行 UTF-8 命令报文，统一 ensure_ascii=False 与紧凑分隔符。"""
    return json.dumps(
        {"action": action, "token": token, **fields},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"


def request(path, token, action, **fields):
    message = encode_request(token, action, **fields)
    if len(message) > REQUEST_LIMIT:
        raise Rejected("命令必须是一行不超过 4096 字节的 JSON")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(REQUEST_TIMEOUT + 1)
        client.connect(str(path))
        client.sendall(message)
        with client.makefile("rb") as stream:
            return json.loads(stream.readline())
