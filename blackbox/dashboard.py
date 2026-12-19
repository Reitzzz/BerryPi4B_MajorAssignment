from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
import os
from pathlib import Path
import sqlite3
from threading import Lock
from uuid import uuid4

import streamlit as st
from starlette.responses import FileResponse, Response
from starlette.routing import Route
from streamlit.starlette import App

from blackbox.accounts import Accounts, ROLES, SESSION_SECONDS
from blackbox.control import request, socket_path
from blackbox.engine import Settings
from blackbox.evidence import PlotEnvelope
from blackbox.storage import (
    TRIP_ID, can_read_trip, history_event_counts, history_revision, list_trips, load_trip_metadata, open_readonly,
    scenario_from_trip, settings_from_trip, trip_path,
)


COOKIE = "berrypi_blackbox_session"
DEFAULTS = Settings()
STATUS_NAMES = {
    "RUNNING": "运输中",
    "COMPLETED": "已完成",
    "INTERRUPTED": "记录中断",
    "UNREADABLE": "无法读取",
}
PHASE_NAMES = {
    "ARMED": "箱盖已合",
    "AUTHORIZED": "一次开盖许可有效",
    "OPEN_OK": "许可已使用",
    "OPEN": "无许可开盖",
    "LID_UNKNOWN": "等待确认箱盖",
    "OPEN_UNKNOWN": "箱盖已开 · 开盖时刻未知",
}
LED_NAMES = {"OFF": "熄灭", "GREEN": "绿灯", "BLUE": "蓝灯", "YELLOW": "黄灯", "RED_FLASH": "红灯闪烁"}


@st.cache_resource
def load_accounts(data_dir):
    return Accounts.load(data_dir)


@st.cache_resource
def history_cache(data_dir):
    return Lock(), {}


def configured_data_dir():
    return Path(os.environ.get("BLACKBOX_DATA_DIR", "data")).resolve()


def download_evidence(request):
    data_dir = configured_data_dir()
    token = request.cookies.get(COOKIE)
    try:
        accounts = load_accounts(data_dir)
    except (OSError, ValueError):
        # 账号文件缺失或损坏不是鉴权结论，明确告诉客户端稍后重试。
        return Response(status_code=503, headers={"Cache-Control": "no-store"})
    actor = accounts.identify(token)
    if actor is None:
        return Response(status_code=401, headers={"Cache-Control": "no-store"})
    trip_id = request.path_params["trip_id"]
    if not TRIP_ID.fullmatch(trip_id):
        return Response(status_code=404)
    path = trip_path(data_dir, trip_id)
    archive = path.parent / "evidence.zip"
    if not archive.is_file():
        return Response(status_code=404)
    try:
        trip = load_trip_metadata(path)
    except (OSError, ValueError, sqlite3.Error):
        return Response(status_code=404)
    if not can_read_trip(actor, trip) or trip.get("status") not in ("COMPLETED", None):
        return Response(status_code=404)
    return FileResponse(archive, filename=f"{trip_id}.zip", media_type="application/zip",
                        headers={"Cache-Control": "private, no-store"})


@lru_cache(maxsize=1)
def session_component():
    """组件声明只需构造一次；每次登录/退出重复注册会白建一份前端资源。"""
    return st.components.v2.component(
        "berrypi_session",
        html='<p role="status" hidden>请允许此站点保存会话 Cookie。</p>',
        js="""
        export default function({data, parentElement}) {
            const {name, token, age} = data;
            const secure = window.location.protocol === "https:" ? "; Secure" : "";
            const prefix = name + "=";
            document.cookie = prefix + token + "; Max-Age=" + age + "; Path=/; SameSite=Strict" + secure;
            const stored = document.cookie.split("; ").find(value => value.startsWith(prefix));
            if (token ? stored === prefix + token : stored === undefined) {
                window.location.reload();
            } else {
                parentElement.querySelector("p").hidden = false;
            }
        }
        """,
    )


def write_session_cookie(token):
    session_component()(data={"name": COOKIE, "token": token, "age": SESSION_SECONDS if token else 0})


def login(accounts):
    with st.form("login"):
        actor = st.selectbox("账号", list(ROLES), format_func=lambda name: f"{ROLES[name]} · {name}")
        password = st.text_input("密码", type="password", autocomplete="current-password")
        submitted = st.form_submit_button("登录", type="primary", width="stretch")
    if submitted:
        token = accounts.login(actor, password)
        if token is None:
            st.error("账号或密码错误")
        else:
            write_session_cookie(token)


def send(data_dir, token, action, **fields):
    try:
        result = request(socket_path(data_dir), token, action, **fields)
    except (OSError, ValueError):
        result = {"ok": False, "outcome_unknown": True, "message": "未收到采集进程响应，请核对行程和事件记录。"}
    if result.get("message"):
        st.session_state["command_message"] = result["ok"], result["message"]
    else:
        st.session_state.pop("command_message", None)
    return result


def new_trip(data_dir, token, mode="simulator"):
    hardware = mode == "hardware"
    if hardware:
        st.info("传感器实测：请静置箱体、合盖，待箱温稳定后开始运输。")
    elif st.button("模拟合盖", key="idle_close"):
        if send(data_dir, token, "set_lid", trip_id=None, open=False)["ok"]:
            st.session_state["command_message"] = True, "采集端已确认合盖。"
    with st.form("start"):
        receiver = st.selectbox("指定收货人", ["receiver_a"])
        scenario = st.selectbox(
            "输入方式", ["hardware"] if hardware else ["manual", "demo"],
            format_func=lambda mode: {"manual": "手动仿真", "demo": "固定行程回放（24 秒）", "hardware": "传感器实测"}[mode]
        )
        with st.expander("本趟判定阈值"):
            shock = st.number_input("冲击（g）", min_value=1.51, max_value=16.0, value=DEFAULTS.shock_g)
            tilt = st.number_input("持续倾斜（°）", min_value=30.1, max_value=180.0, value=DEFAULTS.tilt_deg)
            rise = st.number_input("相对温升（°C）", min_value=1.1, max_value=100.0, value=DEFAULTS.rise_c)
        submitted = st.form_submit_button("开始运输", type="primary", width="stretch")
    if submitted:
        intent = (receiver, scenario, shock, tilt, rise)
        pending = st.session_state.get("starting_trip")
        trip_id = pending[1] if pending is not None and pending[0] == intent else f"TR-{uuid4().hex}"
        result = send(data_dir, token, "start", trip_id=trip_id, receiver_id=receiver,
                      scenario=scenario, thresholds={"shock_g": shock, "tilt_deg": tilt, "rise_c": rise})
        if result.get("outcome_unknown"):
            st.session_state["starting_trip"] = intent, trip_id
        else:
            st.session_state.pop("starting_trip", None)
        if result["ok"]:
            status = result["status"]
            if status in ("COMPLETED", "INTERRUPTED"):
                st.session_state["history_to_select"] = trip_id
                st.session_state["command_message"] = True, f"上次发运的行程{STATUS_NAMES[status]}。"
            st.rerun()


def live_controls(data_dir, token, actor, trip, sample, metadata, risks):
    trip_id = trip["id"]
    if actor == "shipper":
        scenario = scenario_from_trip(trip)
        if scenario == "manual":
            st.subheader("模拟箱端")
            lid, button = st.columns(2)
            opened = sample is not None and sample["phase"] in ("OPEN_OK", "OPEN", "OPEN_UNKNOWN")
            if lid.button("模拟合盖" if opened else "模拟开盖", width="stretch"):
                send(data_dir, token, "set_lid", trip_id=trip_id, open=not opened)
            if button.button("模拟按箱上按钮", width="stretch"):
                send(data_dir, token, "press_button", trip_id=trip_id)
        elif scenario == "demo":
            st.caption("固定回放运行约 24 秒。输入走完后可结束运输。")
        if st.button("结束运输", width="stretch"):
            with st.spinner("正在提交末批采样并生成证据包…"):
                result = send(data_dir, token, "end", trip_id=trip_id)
            if result["ok"]:
                st.session_state["history_to_select"] = trip_id
                st.session_state["command_message"] = True, "行程已完成，证据包可在运输记录下载。"
                st.rerun()
    elif metadata.get("request_ms") is not None:
        request_ms, risk_ms = metadata["request_ms"], metadata["risk_ms"]
        key = f"{trip_id}-{request_ms}"
        if risks:
            st.warning("本趟风险记录：" + " · ".join(
                f"{kind} × {count}" + (f"（峰值 {peak:.2f} g）" if peak is not None else "")
                for kind, count, peak in risks))
        known = risk_ms is None or st.checkbox("我已了解本趟风险", key=f"risk-{key}-{risk_ms}")
        if st.button("允许本趟开盖一次", type="primary", width="stretch", disabled=not known,
                     key=f"grant-{key}-{risk_ms}"):
            send(data_dir, token, "grant", trip_id=trip_id, request_ms=request_ms, risk_ms=risk_ms)
        if st.button("拒绝本次开盖", key=f"reject-{key}"):
            send(data_dir, token, "reject", trip_id=trip_id, request_ms=request_ms)


def live_curves(db, latest):
    start = latest - 30_000
    envelopes = [PlotEnvelope() for _ in range(3)]
    rows = db.execute("""
        SELECT t_ms, total_g, tilt_deg, temp_c FROM samples WHERE t_ms >= ? ORDER BY t_ms
    """, (start,))
    for t, accel, tilt, temp in rows:
        bucket = (t - start) // 200
        envelopes[0].add(bucket, t, accel)
        envelopes[1].add(bucket, t, tilt)
        # 温度只在转换完成时有点；加速度与倾角的 None 是缺测或动态段，要断开而不是连线。
        if temp is not None:
            envelopes[2].add(bucket, t, temp)
    for envelope in envelopes:
        envelope.flush()
    return [envelope.points for envelope in envelopes]


def show_active(data_dir, token, actor, trip):
    path = trip_path(data_dir, trip["id"])
    curves = st.session_state.get("show_curves", False)
    with closing(open_readonly(path)) as db, db:
        db.execute("BEGIN")
        metadata = db.execute("SELECT * FROM trip").fetchone()
        sample = db.execute("SELECT * FROM samples ORDER BY t_ms DESC LIMIT 1").fetchone()
        temperature = db.execute("""
            SELECT t_ms, temp_c FROM samples WHERE temp_c IS NOT NULL ORDER BY t_ms DESC LIMIT 1
        """).fetchone()
        events = db.execute("SELECT id, t_ms, kind, detail FROM events ORDER BY id DESC LIMIT 20").fetchall()
        risks = db.execute("SELECT kind, COUNT(*), MAX(peak_g) FROM events "
                           "WHERE level IN ('WARN','HIGH') GROUP BY kind").fetchall() if metadata["sign_requested"] else []
        chart = live_curves(db, sample["t_ms"]) if curves and sample is not None else []

    settings = settings_from_trip(metadata)
    with st.container(border=True):
        st.caption(f"运输中 · {trip['name']} · 收货人 {settings.receiver_id}")
        st.header(PHASE_NAMES[sample["phase"]] if sample else "等待首批采样")
        if sample:
            latest = datetime.fromisoformat(metadata["last_commit_utc"])
            stale = (datetime.now(timezone.utc) - latest).total_seconds() > 3
            if stale:
                st.warning("暂未收到新采样，以下为最后一次提交的数据。")
            buzzer = "蜂鸣请求" if sample["buzzer"] else "静音"
            output_label = "声光命令" if trip["source"] == "hardware" else "模拟声光"
            st.text(f"{output_label}  {LED_NAMES[sample['led']]} · {buzzer}")
            st.caption(f"行程 {sample['t_ms']/1000:.2f} s · 最近提交 {latest:%H:%M:%S} UTC")
            if sample["phase"] == "AUTHORIZED":
                remaining = max(0, metadata["grant_until_ms"] - sample["t_ms"])
                st.info(f"许可剩余约 {remaining / 1000:.0f} 秒")
            if sample["phase"] in ("OPEN_OK", "OPEN"):
                kind = "OPEN_OK" if sample["phase"] == "OPEN_OK" else "OPEN_UNAUTH"
                opening = next((event for event in events if event["kind"] == kind), None)
                if opening is not None:
                    st.caption(f"确认开盖于行程第 {opening['t_ms'] / 1000:.2f} 秒")
        if metadata["sign_requested"]:
            st.warning("收到现场签收请求")
        posture = "已就绪" if metadata["reference_json"] not in (None, "null") else "建立中"
        baseline = metadata["baseline_c"]
        baseline_label = "建立中" if baseline is None else f"{baseline:.1f} °C"
        st.caption(f"姿态参考 {posture} · 温度基线 {baseline_label}")
        if temperature:
            st.caption(f"箱温 {temperature['temp_c']:.1f} °C · 采于第 {temperature['t_ms']/1000:.2f} 秒")

    live_controls(data_dir, token, actor, trip, sample, dict(metadata), risks)
    if events:
        st.markdown("**最近事件**")
        st.dataframe([{"行程秒": round(row["t_ms"] / 1000, 2), "事件": row["kind"], "记录": row["detail"]}
                      for row in events], hide_index=True, width="stretch", height=155)
    if st.toggle("显示最近 30 秒曲线", key="show_curves"):
        if chart:
            for series, name in zip(chart, ("合加速度（g）", "倾角（°）", "箱温（°C）")):
                points = [{"秒": t / 1000, name: value} for t, value in series]
                if points:
                    st.line_chart(points, x="秒", y=name, height=160)
        else:
            st.caption("等待采样数据。")


def show_history(data_dir, token, actor, trips):
    finished = {trip["id"]: trip for trip in trips if trip.get("status") != "RUNNING"}
    if not finished:
        return
    st.subheader("运输记录")

    def label(trip_id):
        trip = finished[trip_id]
        started = trip.get("started_utc") or trip.get("replayed_utc")
        time_label = f"{started[:16].replace('T', ' ')} UTC" if started else "时间未知"
        return f"{time_label} · {trip_id[:11]} · {STATUS_NAMES.get(trip.get('status'), '离线回放')}"

    preferred = st.session_state.pop("history_to_select", None)
    if preferred in finished:
        st.session_state["selected_history"] = preferred
    selected = st.selectbox("选择行程", list(finished), format_func=label, key="selected_history")
    trip = finished[selected]
    path = trip_path(data_dir, selected)
    st.caption(f"{trip['name']} · {selected}")
    if trip.get("status") == "UNREADABLE":
        st.error(f"无法读取行程数据库：{trip['error']}")
        return
    if trip.get("error"):
        st.error(trip["error"])
        if trip.get("last_commit_utc"):
            st.caption(f"最后成功提交于 {trip['last_commit_utc']}")
    try:
        events = history_event_counts(path, history_revision(path))
    except (OSError, sqlite3.Error) as error:
        st.error(f"无法读取这趟行程的事件：{error}")
        return
    if events:
        st.text(" · ".join(f"{row['kind']} × {row['count']}" for row in events))
    archive = path.parent / "evidence.zip"
    if trip.get("status") in ("COMPLETED", None) and archive.is_file():
        st.link_button("下载证据包", f"./evidence/{selected}.zip")
    elif trip.get("status") == "COMPLETED":
        st.caption("证据包尚未就绪。")
        if actor == "shipper" and st.button("重试归档"):
            send(data_dir, token, "end", trip_id=selected)


@st.fragment(run_every=1)
def status_view(data_dir, accounts, token):
    actor = accounts.identify(token)
    if actor is None:
        st.rerun()
    if actor == "visitor":
        st.info("访客仅可查看公开演示数据。")
        return
    try:
        guard, cache = history_cache(data_dir)
        with guard:
            trips = [trip for trip in list_trips(data_dir, cache) if can_read_trip(actor, trip)]
        pending = st.session_state.get("starting_trip")
        if pending is not None and any(
            trip["id"] == pending[1] and trip.get("status") in ("RUNNING", "COMPLETED", "INTERRUPTED")
            for trip in trips
        ):
            del st.session_state["starting_trip"]
        active = next((trip for trip in trips if trip.get("status") == "RUNNING"), None)
        if active:
            show_active(data_dir, token, actor, active)
        elif actor == "shipper":
            st.header("发运")
            try:
                runtime = request(socket_path(data_dir), token, "status")
            except (OSError, ValueError):
                st.error("采集进程不可达，暂不能发运。运输记录仍可查看。")
            else:
                if runtime.get("ok") and runtime.get("mode") in ("hardware", "simulator"):
                    st.caption("箱盖已确认闭合" if runtime.get("lid_closed") else "箱盖尚未确认闭合")
                    new_trip(data_dir, token, runtime["mode"])
                else:
                    st.error(runtime.get("message", "无法确认采集模式，请检查采集进程版本。"))
        else:
            st.info("等待发运人开始运输。")
        show_history(data_dir, token, actor, trips)
    except (OSError, sqlite3.Error) as error:
        st.error(f"无法读取运输记录：{error}")
    if "command_message" in st.session_state:
        succeeded, message = st.session_state["command_message"]
        (st.success if succeeded else st.error)(message)


def main():
    st.set_page_config(page_title="运输黑匣子", layout="centered")
    st.html("""
        <style>
        .stMain button { min-height: 44px; }
        .stMain [data-testid="stText"] { overflow-wrap: anywhere; white-space: pre-wrap; }
        [data-testid="stMainBlockContainer"] { padding-top: 4rem; }
        </style>
    """)
    st.title("运输黑匣子")
    data_dir = configured_data_dir()
    try:
        accounts = load_accounts(data_dir)
    except (OSError, ValueError, KeyError, TypeError):
        st.error("无法读取账号配置，请先在 VM 初始化演示账号。")
        return
    token = st.context.cookies.get(COOKIE)
    actor = accounts.identify(token)
    if actor is None:
        login(accounts)
        return

    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
        st.caption(f"{ROLES[actor]} · {actor}")
        if st.button("退出"):
            write_session_cookie("")
            return
    status_view(data_dir, accounts, token)


if __name__ == "__main__":
    main()
else:
    app = App(Path(__file__).resolve(), routes=[Route("/evidence/{trip_id}.zip", download_evidence)])
