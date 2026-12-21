"""Batch 7 钉钉群聊摘要、预绑定个人互动卡片、并发竞争审批与查询指令联调测试。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.cookiejar import CookieJar
import json
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

import uvicorn

from blackbox.accounts import create_accounts
from blackbox.cloud import CloudStore
from blackbox.collector import Collector
from blackbox.control import Command
from blackbox.dingtalk import (
    DingTalkBridge, DingTalkConfig, compute_dingtalk_sign, sign_card_action, verify_dingtalk_signature,
)
from blackbox.edge_sync import EdgeSyncClient
from blackbox.engine import Settings
from blackbox.storage import open_readonly, trip_path
from blackbox.web import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _client():
    return build_opener(HTTPCookieProcessor(CookieJar()))


class DingTalkIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="bb-dt-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.edge_dir = root / "edge"
        self.cloud_dir = root / "cloud"
        self.passwords = {
            "shipper": "shipper-pass-07",
            "receiver_a": "receiver-pass-07",
            "visitor": "visitor-pass-07",
        }
        create_accounts(self.edge_dir, self.passwords)
        create_accounts(self.cloud_dir, self.passwords)
        self.edge_secret = b"edge-cloud-secret-for-dingtalk-test-32b"
        self.callback_secret = "dingtalk-callback-secret-at-least-32-chars!"
        self.sent: list[tuple[str, dict]] = []

        self.collector = Collector(self.edge_dir)
        self.collector_thread = Thread(target=self.collector.run, daemon=True)
        self.collector_thread.start()
        self.addCleanup(self._stop_collector)

        self.store = CloudStore(
            self.cloud_dir, self.edge_secret, online_timeout_s=0.8, command_ttl_s=4.0,
            allowed_devices={"pi4b-01"},
        )
        self.dt_config = DingTalkConfig(
            base_url="https://blackbox.example.com",
            callback_secret=self.callback_secret,
            group_webhook="https://mock.invalid/group",
            group_secret="group-secret-mock",
            card_webhook="https://mock.invalid/card",
            card_secret="card-secret-mock",
            user_bindings={
                "dt_shipper": "shipper",
                "dt_receiver_a": "receiver_a",
                "dt_visitor": "visitor",
            },
            test_webhook="https://mock.invalid/test",
            enable_experiment_notifications=False,
        )
        self.bridge = DingTalkBridge(
            self.dt_config, self.cloud_dir, cloud=self.store,
            sender=lambda url, payload, secret=None: self.sent.append((url, payload)),
            retry_backoff_s=0.01,
        )
        self.addCleanup(self.bridge.close)
        self.store.on_event = self.bridge.handle_cloud_event

        app = create_app(self.cloud_dir, cloud=self.store, dingtalk=self.bridge)
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self.server = uvicorn.Server(config)
        self.server_thread = Thread(target=self.server.run, daemon=True)
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        for _ in range(100):
            try:
                status, _ = self.req(_client(), "GET", "/api/mode")
                if status == 200:
                    break
            except OSError:
                time.sleep(0.05)
        for _ in range(40):
            st = self.collector.submit(Command("status", "shipper", None))
            if st.get("lid_closed"):
                break
            time.sleep(0.025)

    def _stop_collector(self):
        self.collector.stop.set()
        self.collector_thread.join(timeout=5)

    def _stop_server(self):
        self.server.should_exit = True
        self.server_thread.join(timeout=5)

    def req(self, opener, method, path, data=None, headers=None):
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs = dict(headers or {})
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
        request = Request(self.base_url + path, data=body, method=method, headers=hdrs)
        try:
            with opener.open(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def dt_post(self, path, data, *, ts_ms=None, secret=None, headers_override=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        if headers_override is not None:
            hdrs = dict(headers_override)
        else:
            ts = str(int(time.time() * 1000) if ts_ms is None else ts_ms)
            body_sha = hashlib.sha256(body).hexdigest()
            sig = compute_dingtalk_sign(secret or self.callback_secret, ts, body_sha)
            hdrs = {"timestamp": ts, "sign": sig}
        hdrs["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=body, method="POST", headers=hdrs)
        try:
            with _client().open(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read()), hdrs
        except HTTPError as error:
            return error.code, json.loads(error.read()), hdrs

    def login(self, actor):
        opener = _client()
        code, data = self.req(opener, "POST", "/api/session",
                              {"actor": actor, "password": self.passwords[actor]})
        self.assertEqual(code, 200, data)
        return opener

    def test_web_and_card_race_allows_only_one_decision_and_blocks_invalid_callbacks(self):
        trip_id = "TR-" + "1a" * 16
        self.assertTrue(self.collector.submit(Command(
            "start", "shipper", trip_id, Settings(receiver_id="receiver_a"), "manual",
            shipment={"task": "DT-RACE", "instrument": "光学干涉仪", "notes": ""},
        ))["ok"])
        time.sleep(0.18)
        sync = EdgeSyncClient(self.edge_dir, self.base_url, "pi4b-01", self.edge_secret,
                              collector=self.collector, interval_s=0.05)
        sync.sync_once()
        self.bridge.flush()

        # 发运群聊摘要应已发出且带需认证行程链接
        group_msgs = [p for u, p in self.sent if u == "https://mock.invalid/group"]
        started_msg = next(m for m in group_msgs if m.get("meta", {}).get("kind") == "trip_started")
        self.assertIn(f"https://blackbox.example.com/?trip={trip_id}", started_msg["markdown"]["text"])

        # 现场按按钮 -> 同步后仅向预绑定收货人发送个人互动卡片（含服务端签发的 action_token）
        self.assertTrue(self.collector.submit(Command("press_button", "shipper", trip_id))["ok"])
        time.sleep(0.22)
        sync.sync_once()
        self.bridge.flush()
        cards = [p for u, p in self.sent if u == "https://mock.invalid/card"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["to_user_id"], "dt_receiver_a")
        grant_payload = cards[0]["card"]["actions"][0]["payload"]
        req_ms = grant_payload["request_ms"]
        action_token = grant_payload["action_token"]

        # 1. 坏签名 / 过期时间戳 / 非 ASCII 签名与控制字符头 -> 401（绝不 500）
        code, _, _ = self.dt_post("/api/dingtalk/callback", {
            "callback_id": "cb-bad-sign-001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
            "action_token": action_token,
        }, secret="wrong-secret-01234567890123456789")
        self.assertEqual(code, 401)
        code, _, _ = self.dt_post("/api/dingtalk/callback", {
            "callback_id": "cb-expired-ts-001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
            "action_token": action_token,
        }, ts_ms=int(time.time() * 1000) - 600_000)
        self.assertEqual(code, 401)
        with self.assertRaises(PermissionError):
            verify_dingtalk_signature(
                self.callback_secret,
                {"timestamp": str(int(time.time() * 1000)), "sign": "非ASCII签名"},
                b"{}",
            )
        code, _, _ = self.dt_post("/api/dingtalk/callback", {
            "callback_id": "cb-ctrl-hdr-001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
            "action_token": action_token,
        }, headers_override={"timestamp": str(int(time.time() * 1000)), "sign": "bad\x7f"})
        self.assertEqual(code, 401)

        # 2. 合法签名头配合篡改后的新 body 与新 callback_id -> 因签名绑定 body 摘要必须 401
        orig_payload = {
            "callback_id": "cb-signed-orig-01", "user_id": "dt_unknown",
            "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
            "action_token": action_token,
        }
        code, _, valid_hdrs = self.dt_post("/api/dingtalk/callback", orig_payload)
        self.assertEqual(code, 403)  # dt_unknown 未绑定
        tampered_payload = dict(orig_payload, callback_id="cb-signed-new-02", user_id="dt_receiver_a")
        code, _, _ = self.dt_post("/api/dingtalk/callback", tampered_payload, headers_override=valid_hdrs)
        self.assertEqual(code, 401)

        # 3. 缺失/空/篡改/跨人使用 action_token 或错人（shipper / visitor）-> 403
        for bad_tok, cid in ((None, "cb-miss-tok-001"), ("", "cb-empty-tok-001"), ("0" * 64, "cb-bad-token-001")):
            body = {
                "callback_id": cid, "user_id": "dt_receiver_a",
                "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
            }
            if bad_tok is not None:
                body["action_token"] = bad_tok
            code, _, _ = self.dt_post("/api/dingtalk/callback", body)
            self.assertEqual(code, 403, cid)
        for uid, cid in (("dt_shipper", "cb-shipper-001"), ("dt_visitor", "cb-visitor-001")):
            code, res, _ = self.dt_post("/api/dingtalk/callback", {
                "callback_id": cid, "user_id": uid,
                "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
                "action_token": action_token,
            })
            self.assertEqual(code, 403, (uid, res))

        # 4. 网页端与钉钉个人卡片并发竞争同一请求 -> 严格仅一条决定生效
        web_receiver = self.login("receiver_a")
        sync.sync_once()
        bg = sync.start_background()
        try:
            def web_approve():
                return self.req(web_receiver, "POST", "/api/control/grant", {
                    "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
                })

            def card_approve():
                c, body, _ = self.dt_post("/api/dingtalk/callback", {
                    "callback_id": "cb-race-grant-001", "user_id": "dt_receiver_a",
                    "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
                    "action_token": action_token,
                })
                return c, body

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_web = pool.submit(web_approve)
                f_card = pool.submit(card_approve)
                r_web, r_card = f_web.result(), f_card.result()

            self.assertEqual(sorted([r_web[0], r_card[0]]), [200, 409], (r_web, r_card))

            # 5. 重放同一 callback_id -> 409 且绝不产生新许可
            code, replay_res, _ = self.dt_post("/api/dingtalk/callback", {
                "callback_id": "cb-race-grant-001", "user_id": "dt_receiver_a",
                "action": "grant", "trip_id": trip_id, "request_ms": req_ms, "risk_ms": None,
                "action_token": action_token,
            })
            self.assertEqual(code, 409)
            self.assertTrue(replay_res.get("replayed"))
        finally:
            sync.stop.set()
            bg.join(timeout=3)

        self.assertTrue(self.collector.submit(Command("end", "shipper", trip_id))["ok"])
        with closing(open_readonly(trip_path(self.edge_dir, trip_id))) as db:
            grant_count = db.execute("SELECT COUNT(*) FROM events WHERE kind='GRANT'").fetchone()[0]
        self.assertEqual(grant_count, 1)

    def test_risk_acknowledgement_strict_bool_and_offline_block_on_card(self):
        trip_id = "TR-" + "2b" * 16
        self.store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": trip_id, "scenario": "manual", "request_ms": 12000, "risk_ms": 6000},
        })
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": trip_id, "name": "手动仿真", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 12000, "scenario": "manual", "request_ms": 12000, "risk_ms": 6000,
            },
            "events": [{
                "id": 1, "t_ms": 6000, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.2, "peak_ms": 6000,
            }],
            "diagnostics": [],
        })

        tok = sign_card_action(self.callback_secret, "dt_receiver_a", "grant", trip_id, 12000, 6000)
        # 非布尔值 risk_acknowledged="false" -> 400（防止 bool("false") == True 绕过）
        code, _, _ = self.dt_post("/api/dingtalk/callback", {
            "callback_id": "cb-str-ack-001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": trip_id, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": "false", "action_token": tok,
        })
        self.assertEqual(code, 400)

        # 未确认风险 -> 409
        code, res, _ = self.dt_post("/api/dingtalk/callback", {
            "callback_id": "cb-no-ack-001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": trip_id, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": False, "action_token": tok,
        })
        self.assertEqual(code, 409)
        self.assertTrue(res.get("requires_risk_ack"))

        # 设备失联后即使确认风险也返回 503，绝不产生许可
        time.sleep(0.95)
        code, res, _ = self.dt_post("/api/dingtalk/callback", {
            "callback_id": "cb-offline-001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": trip_id, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": True, "action_token": tok,
        })
        self.assertEqual(code, 503)
        self.assertTrue(res.get("device_offline"))

    def test_async_nonblocking_retry_compensation_and_concurrent_heartbeat_offline(self):
        # 1. 慢且连续失败 3 次（耗尽重试）的 sender：不阻塞心跳，状态不误置在线，网络恢复后的下一次心跳自动补偿发送
        fail_budget = {"remaining": 3}
        slow_sent = []

        def flaky_slow_sender(url, payload, secret=None):
            time.sleep(0.06)
            if fail_budget["remaining"] > 0:
                fail_budget["remaining"] -= 1
                raise ConnectionError("模拟持续短暂断网")
            slow_sent.append((url, payload))

        async_bridge = DingTalkBridge(
            self.dt_config, self.cloud_dir, cloud=self.store,
            sender=flaky_slow_sender, retry_backoff_s=0.01,
        )
        self.addCleanup(async_bridge.close)
        self.store.on_event = async_bridge.handle_cloud_event

        t0 = time.monotonic()
        self.store.heartbeat("pi4b-01", {"mode": "simulator", "lid_closed": True}, now=100.0)
        self.assertLess(time.monotonic() - t0, 0.05, "异步通知不得阻塞心跳主路径")
        async_bridge.flush()
        self.assertEqual(len(slow_sent), 0, "前 3 次耗尽失败不应误判已通知上线")

        # 后续心跳自动补偿发出首次上线通知，且后续稳定心跳不再重复发送
        self.store.heartbeat("pi4b-01", {"mode": "simulator", "lid_closed": True}, now=100.2)
        async_bridge.flush()
        self.store.heartbeat("pi4b-01", {"mode": "simulator", "lid_closed": True}, now=100.4)
        async_bridge.flush()
        online_msgs = [p for _, p in slow_sent if p.get("meta", {}).get("kind") == "device_online"]
        self.assertEqual(len(online_msgs), 1)

        # 2. 超时失联仅通知 1 次；恢复上线再通知 1 次
        self.assertEqual(async_bridge.check_offline_devices(now=101.5), ["pi4b-01"])
        async_bridge.flush()
        self.assertEqual(async_bridge.check_offline_devices(now=102.5), [])
        async_bridge.flush()
        offline_msgs = [p for _, p in slow_sent if p.get("meta", {}).get("kind") == "device_offline"]
        self.assertEqual(len(offline_msgs), 1)

        # 3. 模拟发离线通知过程中并发抵达新心跳：on_success 感知 epoch 前进后自动补发恢复通知，群聊绝不滞留在失联态
        self.store.heartbeat("pi4b-01", {"mode": "simulator", "lid_closed": True}, now=105.0)
        async_bridge.flush()
        online_msgs = [p for _, p in slow_sent if p.get("meta", {}).get("kind") == "device_online"]
        self.assertEqual(len(online_msgs), 2)

        def trigger_offline():
            return async_bridge.check_offline_devices(now=106.5)

        def concurrent_hb():
            time.sleep(0.01)
            return self.store.heartbeat("pi4b-01", {"mode": "simulator", "lid_closed": True}, now=106.6)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(trigger_offline)
            f2 = pool.submit(concurrent_hb)
            f1.result()
            f2.result()
        async_bridge.flush()
        async_bridge.flush()
        self.assertTrue(async_bridge._device_notified_online.get("pi4b-01"))
        online_final = [p for _, p in slow_sent if p.get("meta", {}).get("kind") == "device_online"]
        offline_final = [p for _, p in slow_sent if p.get("meta", {}).get("kind") == "device_offline"]
        self.assertEqual(len(online_final), len(offline_final) + 1)

    def test_query_permissions_security_and_experiment_notification_isolation(self):
        tid_a = "TR-" + "3c" * 16
        tid_other = "TR-" + "4d" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_a, "name": "手动仿真", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "COMPLETED", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 1000, "scenario": "manual",
            },
            "events": [{
                "id": 1, "t_ms": 500, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.1, "peak_ms": 500,
            }],
            "diagnostics": [],
        })
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_other, "name": "旧档", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "other_receiver"}),
                "status": "COMPLETED", "started_utc": "2026-12-18T11:00:00+00:00",
                "last_t_ms": 1000, "scenario": "manual",
            },
            "events": [], "diagnostics": [],
        })

        # 查询接口坏签名 / 畸形 text / 重放
        code, _, _ = self.dt_post("/api/dingtalk/query", {
            "callback_id": "q-badsig-001", "user_id": "dt_receiver_a", "text": "trips",
        }, secret="wrong-secret-01234567890123456789")
        self.assertEqual(code, 401)
        code, _, _ = self.dt_post("/api/dingtalk/query", {
            "callback_id": "q-badtext-001", "user_id": "dt_receiver_a", "text": ["not", "str"],
        })
        self.assertEqual(code, 400)

        # 访客与未绑定用户禁止查询
        for uid, cid in (("dt_visitor", "q-vis-001"), ("dt_unbound", "q-unb-001")):
            code, _, _ = self.dt_post("/api/dingtalk/query", {
                "callback_id": cid, "user_id": uid, "text": "trips",
            })
            self.assertEqual(code, 403)

        # receiver_a 只能查到归属自己的行程，重放同一 callback_id 返回 409，查他人行程返回 404
        code, res, _ = self.dt_post("/api/dingtalk/query", {
            "callback_id": "q-rec-trips-001", "user_id": "dt_receiver_a", "text": "trips",
        })
        self.assertEqual(code, 200)
        self.assertEqual([t["id"] for t in res["trips"]], [tid_a])
        code, replay, _ = self.dt_post("/api/dingtalk/query", {
            "callback_id": "q-rec-trips-001", "user_id": "dt_receiver_a", "text": "trips",
        })
        self.assertEqual(code, 409)
        self.assertTrue(replay.get("replayed"))

        code, _, _ = self.dt_post("/api/dingtalk/query", {
            "callback_id": "q-rec-other-001", "user_id": "dt_receiver_a", "text": f"trip {tid_other}",
        })
        self.assertEqual(code, 404)

        code, res, _ = self.dt_post("/api/dingtalk/query", {
            "callback_id": "q-rec-own-001", "user_id": "dt_receiver_a", "text": f"trip {tid_a}",
        })
        self.assertEqual(code, 200)
        self.assertIn(f"?trip={tid_a}&event=1", res["events"][0]["url"])

        # 实验通知默认关闭，且实验 SIGN_REQUEST 绝不发出正式个人互动卡片
        self.bridge.flush()
        before = len(self.sent)
        exp_trip = {"id": "TR-" + "ee" * 16, "scenario": "experiment",
                    "settings_json": json.dumps({"receiver_id": "receiver_a"})}
        self.bridge.handle_cloud_event("trip_started", {"trip_id": exp_trip["id"], "trip": exp_trip})
        self.bridge.handle_cloud_event("trip_event", {
            "trip_id": exp_trip["id"], "trip": exp_trip,
            "event": {"id": 1, "t_ms": 200, "kind": "SIGN_REQUEST", "level": "INFO", "detail": "实验按键"},
        })
        self.bridge.flush()
        self.assertEqual(len(self.sent), before)

        # 显式开启测试通知后仅发往 test_webhook，实验 SIGN_REQUEST 依然不发正式卡片
        test_cfg = DingTalkConfig(
            base_url=self.dt_config.base_url,
            callback_secret=self.callback_secret,
            user_bindings=self.dt_config.user_bindings,
            group_webhook=self.dt_config.group_webhook,
            card_webhook=self.dt_config.card_webhook,
            test_webhook="https://mock.invalid/test",
            enable_experiment_notifications=True,
        )
        test_sent = []
        test_bridge = DingTalkBridge(test_cfg, self.cloud_dir, sender=lambda u, p, s=None: test_sent.append((u, p)))
        self.addCleanup(test_bridge.close)
        test_bridge.handle_cloud_event("trip_started", {"trip_id": exp_trip["id"], "trip": exp_trip})
        test_bridge.handle_cloud_event("trip_event", {
            "trip_id": exp_trip["id"], "trip": exp_trip,
            "event": {"id": 1, "t_ms": 200, "kind": "SIGN_REQUEST", "level": "INFO", "detail": "实验按键"},
        })
        test_bridge.flush()
        self.assertEqual(len(test_sent), 1)
        self.assertEqual(test_sent[0][0], "https://mock.invalid/test")

    def test_offline_terminal_filters_zombie_cards_and_presend_recheck_cancels_stale_cards(self):
        self.bridge.flush()
        before = len(self.sent)

        # 1. 离线创建并结案的行程含历史 SIGN_REQUEST 与 SHOCK：不发 trip_started，不发僵尸审批卡，仅发 1 次 trip_ended 与历史告警
        tid_done = "TR-" + "5e" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_done, "name": "离线结案", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "COMPLETED", "started_utc": "2026-12-18T12:00:00+00:00",
                "ended_utc": "2026-12-18T12:05:00+00:00", "last_t_ms": 9000,
                "scenario": "manual", "request_ms": None,
            },
            "events": [
                {"id": 1, "t_ms": 2000, "kind": "SHOCK", "level": "WARN",
                 "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                 "peak_g": 2.3, "peak_ms": 2000},
                {"id": 2, "t_ms": 4000, "kind": "SIGN_REQUEST", "level": "INFO",
                 "detail": "现场按下签收按钮", "parent1": None, "parent2": None,
                 "peak_g": None, "peak_ms": None},
            ],
            "diagnostics": [],
        })
        self.bridge.flush()
        new_msgs = self.sent[before:]
        cards = [p for u, p in new_msgs if u == "https://mock.invalid/card"]
        kinds = [p.get("meta", {}).get("kind") for _, p in new_msgs]
        self.assertEqual(cards, [], "已结案历史行程绝不能补发僵尸审批卡片")
        self.assertNotIn("trip_started", kinds)
        self.assertEqual(kinds.count("trip_ended"), 1)
        self.assertIn("SHOCK", kinds)

        # 2. 运行中但申请已被覆盖/过期的 SIGN_REQUEST 不得发卡
        tid_run = "TR-" + "5f" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_run, "name": "申请已过期", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 30000}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 50000, "scenario": "manual", "request_ms": 1000,
            },
            "events": [
                {"id": 1, "t_ms": 1000, "kind": "SIGN_REQUEST", "level": "INFO",
                 "detail": "已过期申请", "parent1": None, "parent2": None,
                 "peak_g": None, "peak_ms": None},
            ],
            "diagnostics": [],
        })
        self.bridge.flush()
        self.assertEqual([p for u, p in self.sent[before:] if u == "https://mock.invalid/card"], [])

        # 3. 发送前复核：卡片入队时仍在 RUNNING，但在退避重试前行程已结案，必须自动 CANCELLED 且不发出
        sub_dir = Path(self.tmp.name) / "presend"
        sub_dir.mkdir()
        sub_store = CloudStore(sub_dir, self.edge_secret, allowed_devices={"pi4b-01"})
        tid_cancel = "TR-" + "6a" * 16
        sub_store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_cancel, "name": "发送前结案", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 2000, "scenario": "manual", "request_ms": 2000,
            },
            "events": [], "diagnostics": [],
        })
        fail_first = {"fail": True}
        sub_sent = []
        def gate_sender(url, payload, secret=None):
            if fail_first["fail"]:
                raise ConnectionError("暂不可达")
            sub_sent.append((url, payload))

        sub_bridge = DingTalkBridge(
            self.dt_config, sub_dir, cloud=sub_store, sender=gate_sender,
            retry_backoff_s=0.005, outbox_retry_base_s=0.04,
        )
        self.addCleanup(sub_bridge.close)
        sub_bridge.handle_cloud_event("trip_event", {
            "trip_id": tid_cancel,
            "trip": {
                "id": tid_cancel, "status": "RUNNING", "request_ms": 2000, "last_t_ms": 2000,
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "scenario": "manual",
            },
            "event": {"id": 1, "t_ms": 2000, "kind": "SIGN_REQUEST", "level": "INFO", "detail": "按键"},
        })
        sub_bridge.flush()
        # 此时卡片已进入 RETRY_WAIT；将行程结案后再恢复网络
        sub_store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_cancel, "status": "COMPLETED", "request_ms": None, "last_t_ms": 5000,
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "scenario": "manual",
            },
            "events": [], "diagnostics": [],
        })
        fail_first["fail"] = False
        time.sleep(0.08)
        sub_bridge.flush()
        self.assertEqual([p for u, p in sub_sent if u == "https://mock.invalid/card"], [])
        with closing(sub_bridge._open_state()) as db:
            row = db.execute("SELECT status, last_error FROM dingtalk_outbox WHERE kind='sign_request_card'").fetchone()
            self.assertEqual(row["status"], "CANCELLED")
            self.assertEqual(row["last_error"], "trip_not_running")

    def test_callback_clock_passthrough_consume_order_and_expired_503(self):
        tid = "TR-" + "6b" * 16
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "name": "时钟与消费顺序", "source": "simulator",
                "settings_json": json.dumps({"receiver_id": "receiver_a"}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 12000, "scenario": "manual", "request_ms": 12000, "risk_ms": 6000,
            },
            "events": [], "diagnostics": [],
        })
        tok = sign_card_action(self.callback_secret, "dt_receiver_a", "grant", tid, 12000, 6000)

        def call_direct(method, body_dict, *, now_ms):
            raw = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
            ts = str(now_ms)
            sig = compute_dingtalk_sign(self.callback_secret, ts, hashlib.sha256(raw).hexdigest())
            hdrs = {"timestamp": ts, "sign": sig}
            return method(hdrs, raw, body_dict, now_ms=now_ms)

        # 1. 未确认风险（409）不得提前消费 callback_id，更正风险确认后同一 callback_id 可继续通过校验进入业务执行
        base_ms = 1_700_000_000_000
        code, res = call_direct(self.bridge.handle_card_callback, {
            "callback_id": "cb-order-0001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": tid, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": False, "action_token": tok,
        }, now_ms=base_ms)
        self.assertEqual(code, 409)
        self.assertTrue(res.get("requires_risk_ack"))

        # 设备在线但未派发 -> EXPIRED 必须映射为 HTTP 503 UNAVAILABLE 且 outcome_unknown=False
        self.store.heartbeat("pi4b-01", {
            "mode": "simulator", "lid_closed": True,
            "monitoring": {"trip_id": tid, "scenario": "manual", "request_ms": 12000, "risk_ms": 6000},
        })
        self.store.command_ttl_s = 0.05
        code, res = call_direct(self.bridge.handle_card_callback, {
            "callback_id": "cb-order-0001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": tid, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": True, "action_token": tok,
        }, now_ms=base_ms + 1000)
        self.assertEqual(code, 503, res)
        self.assertEqual(res.get("card_status"), "UNAVAILABLE")
        self.assertEqual(res.get("command_status"), "EXPIRED")
        self.assertFalse(res.get("outcome_unknown"))

        # 进入业务执行后 callback_id 已被消费：在自定义时钟 TTL 内重放返回 409；超出 600s 后自动过期
        code, replay = call_direct(self.bridge.handle_card_callback, {
            "callback_id": "cb-order-0001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": tid, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": True, "action_token": tok,
        }, now_ms=base_ms + 500_000)
        self.assertEqual(code, 409)
        self.assertTrue(replay.get("replayed"))

        code, after_ttl = call_direct(self.bridge.handle_card_callback, {
            "callback_id": "cb-order-0001", "user_id": "dt_receiver_a",
            "action": "grant", "trip_id": tid, "request_ms": 12000, "risk_ms": 6000,
            "risk_acknowledged": True, "action_token": tok,
        }, now_ms=base_ms + 700_000)
        self.assertEqual(code, 503, after_ttl)
        self.assertFalse(after_ttl.get("replayed", False))

        # 查询接口同样透传 now_ms 且在参数错误前不消费 callback_id
        code, _ = call_direct(self.bridge.handle_query_command, {
            "callback_id": "q-clock-0001", "user_id": "dt_receiver_a", "text": "unknown_cmd",
        }, now_ms=base_ms)
        self.assertEqual(code, 400)
        code, q_ok = call_direct(self.bridge.handle_query_command, {
            "callback_id": "q-clock-0001", "user_id": "dt_receiver_a", "text": "status",
        }, now_ms=base_ms + 1000)
        self.assertEqual(code, 200, q_ok)
        code, q_rep = call_direct(self.bridge.handle_query_command, {
            "callback_id": "q-clock-0001", "user_id": "dt_receiver_a", "text": "status",
        }, now_ms=base_ms + 300_000)
        self.assertEqual(code, 409)
        self.assertTrue(q_rep.get("replayed"))

    def test_persistent_outbox_restart_recovery_backoff_dedup_and_unconfigured_guard(self):
        out_dir = Path(self.tmp.name) / "outbox_test"
        out_dir.mkdir()
        tid_a = "TR-" + "7a" * 16
        tid_b = "TR-" + "7b" * 16

        # 1. 未配置 Webhook 时不产生任何 Outbox 记录
        no_hook_cfg = DingTalkConfig(
            base_url=self.dt_config.base_url,
            callback_secret=self.callback_secret,
            user_bindings=self.dt_config.user_bindings,
        )
        no_hook_bridge = DingTalkBridge(no_hook_cfg, out_dir)
        try:
            no_hook_bridge.handle_cloud_event("trip_ended", {
                "trip_id": tid_a, "status": "COMPLETED",
                "trip": {"id": tid_a, "scenario": "manual", "status": "COMPLETED"},
            })
            no_hook_bridge.flush()
            with closing(no_hook_bridge._open_state()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM dingtalk_outbox").fetchone()[0], 0)
        finally:
            no_hook_bridge.close()

        # 2. 消息 A 首次全部快重试失败进入 RETRY_WAIT（不得阻塞消息 B 投递，flush 不得卡在未来 RETRY_WAIT），
        #    且数据库中不保存任何密钥或明文 Webhook URL
        delivered_1 = []
        def selective_fail(url, payload, secret=None):
            if payload.get("meta", {}).get("trip_id") == tid_a:
                raise ConnectionError(f"发送失败 {url}?access_token=SECRET123")
            delivered_1.append((url, payload))

        b1 = DingTalkBridge(
            self.dt_config, out_dir, sender=selective_fail,
            retry_backoff_s=0.005, outbox_retry_base_s=0.12, outbox_rate_interval_s=0.0,
        )
        try:
            b1.handle_cloud_event("trip_ended", {
                "trip_id": tid_a, "status": "COMPLETED",
                "trip": {"id": tid_a, "scenario": "manual", "status": "COMPLETED"},
            })
            # 重复写入同一 message_id 幂等去重
            b1.handle_cloud_event("trip_ended", {
                "trip_id": tid_a, "status": "COMPLETED",
                "trip": {"id": tid_a, "scenario": "manual", "status": "COMPLETED"},
            })
            b1.handle_cloud_event("trip_ended", {
                "trip_id": tid_b, "status": "COMPLETED",
                "trip": {"id": tid_b, "scenario": "manual", "status": "COMPLETED"},
            })
            t0 = time.monotonic()
            b1.flush()
            self.assertLess(time.monotonic() - t0, 0.5, "flush 不得等待未来的 RETRY_WAIT")
            self.assertEqual([p["meta"]["trip_id"] for _, p in delivered_1], [tid_b])
            with closing(b1._open_state()) as db:
                rows = {r["message_id"]: dict(r) for r in db.execute("SELECT * FROM dingtalk_outbox")}
            self.assertEqual(len(rows), 2)
            row_a = rows[f"trip_ended:{tid_a}"]
            self.assertEqual(row_a["status"], "RETRY_WAIT")
            self.assertNotIn("SECRET123", row_a["last_error"] or "")
            self.assertNotIn(self.callback_secret, row_a["payload_json"])
            self.assertNotIn("group-secret-mock", row_a["payload_json"])
        finally:
            b1.close()

        # 模拟进程异常中断遗留 SENDING 记录，重启后自动恢复投递；且绝不扫描历史 trips 目录生成新通知
        tid_c = "TR-" + "7c" * 16
        with closing(sqlite3.connect(out_dir / "dingtalk_state.sqlite")) as db, db:
            db.execute(
                """INSERT INTO dingtalk_outbox (
                       message_id, kind, channel, trip_id, payload_json, status,
                       attempts, created_at, next_attempt_at, expires_at
                   ) VALUES (?, 'trip_ended', 'group', ?, ?, 'SENDING', 1, ?, ?, ?)""",
                (
                    f"trip_ended:{tid_c}", tid_c,
                    json.dumps({"trip_id": tid_c, "task_label": "CRASH-REC", "status": "INTERRUPTED"}),
                    int(time.time()), time.time(), int(time.time()) + 3600,
                ),
            )
            db.execute(
                "UPDATE dingtalk_outbox SET next_attempt_at=? WHERE message_id=?",
                (time.time() - 1.0, f"trip_ended:{tid_a}"),
            )

        delivered_2 = []
        b2 = DingTalkBridge(
            self.dt_config, out_dir, sender=lambda u, p, s=None: delivered_2.append((u, p)),
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b2.flush()
            recovered_ids = sorted(p["meta"]["trip_id"] for _, p in delivered_2)
            self.assertEqual(recovered_ids, sorted([tid_a, tid_c]))
            with closing(b2._open_state()) as db:
                statuses = {r["message_id"]: r["status"] for r in db.execute("SELECT message_id, status FROM dingtalk_outbox")}
            self.assertEqual(statuses[f"trip_ended:{tid_a}"], "DELIVERED")
            self.assertEqual(statuses[f"trip_ended:{tid_b}"], "DELIVERED")
            self.assertEqual(statuses[f"trip_ended:{tid_c}"], "DELIVERED")
        finally:
            b2.close()

    def test_fast_retry_revalidates_before_each_attempt_and_refreshes_risk_ms(self):
        # 独立目录与 CloudStore（不挂默认 self.bridge），精确验证快速重试循环内的逐次复核与重渲染
        iso_dir = Path(self.tmp.name) / "fast_retry_iso"
        iso_dir.mkdir()
        iso_store = CloudStore(iso_dir, self.store.edge_secret)

        # 1. 首次快速发送 sign_request_card 抛连接异常且期间行程结案，第二次快速重试必须取消而非投递僵尸卡
        tid_cancel = "TR-" + "8a" * 16
        iso_store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_cancel, "status": "RUNNING", "last_t_ms": 200, "scenario": "manual",
                "request_ms": 200, "risk_ms": None,
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300_000}),
            },
            "events": [], "diagnostics": [],
        })
        attempts_1 = []
        def fail_and_complete(url, payload, secret=None):
            attempts_1.append(payload)
            iso_store.sync_trip("pi4b-01", {
                "trip": {
                    "id": tid_cancel, "status": "COMPLETED", "last_t_ms": 300, "scenario": "manual",
                    "request_ms": None, "risk_ms": None,
                    "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300_000}),
                },
                "events": [], "diagnostics": [],
            })
            raise ConnectionError("首次发送瞬断")

        b1 = DingTalkBridge(
            self.dt_config, iso_dir, sender=fail_and_complete,
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b1.handle_cloud_event("trip_event", {
                "trip_id": tid_cancel,
                "trip": {
                    "id": tid_cancel, "status": "RUNNING", "last_t_ms": 200, "scenario": "manual",
                    "request_ms": 200, "risk_ms": None,
                    "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300_000}),
                },
                "event": {"id": 1, "t_ms": 200, "kind": "SIGN_REQUEST", "level": "INFO", "detail": "签收申请"},
            })
            b1.flush()
            self.assertEqual(len(attempts_1), 1)
            with closing(b1._open_state()) as db:
                row = dict(db.execute(
                    "SELECT status, attempts, last_error FROM dingtalk_outbox WHERE message_id=?",
                    (f"sign_request_card:{tid_cancel}:200:dt_receiver_a",),
                ).fetchone())
            self.assertEqual(row["status"], "CANCELLED")
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(row["last_error"], "trip_not_running")
        finally:
            b1.close()

        # 2. 首次发送失败期间新增风险事件（risk_ms 更新），第二次快重试须重新渲染并重签 grant action_token
        tid_risk = "TR-" + "8b" * 16
        iso_store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_risk, "status": "RUNNING", "last_t_ms": 200, "scenario": "manual",
                "request_ms": 200, "risk_ms": None,
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300_000}),
            },
            "events": [], "diagnostics": [],
        })
        sent_risk = []
        def fail_once_with_new_risk(url, payload, secret=None):
            sent_risk.append(payload)
            if len(sent_risk) == 1:
                iso_store.sync_trip("pi4b-01", {
                    "trip": {
                        "id": tid_risk, "status": "RUNNING", "last_t_ms": 260, "scenario": "manual",
                        "request_ms": 200, "risk_ms": 250,
                        "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300_000}),
                    },
                    "events": [], "diagnostics": [],
                })
                raise ConnectionError("首次发送瞬断")

        b2 = DingTalkBridge(
            self.dt_config, iso_dir, sender=fail_once_with_new_risk,
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b2.handle_cloud_event("trip_event", {
                "trip_id": tid_risk,
                "trip": {
                    "id": tid_risk, "status": "RUNNING", "last_t_ms": 200, "scenario": "manual",
                    "request_ms": 200, "risk_ms": None,
                    "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300_000}),
                },
                "event": {"id": 1, "t_ms": 200, "kind": "SIGN_REQUEST", "level": "INFO", "detail": "签收申请"},
            })
            b2.flush()
            self.assertEqual(len(sent_risk), 2)
            self.assertIsNone(sent_risk[0]["card"]["risk_ms"])
            self.assertEqual(sent_risk[1]["card"]["risk_ms"], 250)
            self.assertTrue(sent_risk[1]["card"]["requires_risk_ack"])
            grant_action = sent_risk[1]["card"]["actions"][0]["payload"]
            expected_tok = sign_card_action(
                self.callback_secret, "dt_receiver_a", "grant", tid_risk, 200, 250,
            )
            self.assertEqual(grant_action["action_token"], expected_tok)
        finally:
            b2.close()

        # 3. trip_started 快重试期间行程已结案时同样直接取消
        tid_started = "TR-" + "8c" * 16
        iso_store.sync_trip("pi4b-01", {
            "trip": {"id": tid_started, "status": "RUNNING", "last_t_ms": 100, "scenario": "manual"},
            "events": [], "diagnostics": [],
        })
        started_attempts = []
        def fail_and_end_started(url, payload, secret=None):
            started_attempts.append(payload)
            iso_store.sync_trip("pi4b-01", {
                "trip": {"id": tid_started, "status": "COMPLETED", "last_t_ms": 200, "scenario": "manual"},
                "events": [], "diagnostics": [],
            })
            raise ConnectionError("首次发运通知瞬断")

        b3 = DingTalkBridge(
            self.dt_config, iso_dir, sender=fail_and_end_started,
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b3.handle_cloud_event("trip_started", {
                "trip_id": tid_started,
                "trip": {"id": tid_started, "status": "RUNNING", "last_t_ms": 100, "scenario": "manual"},
            })
            b3.flush()
            self.assertEqual(len(started_attempts), 1)
            with closing(b3._open_state()) as db:
                row = dict(db.execute(
                    "SELECT status, attempts, last_error FROM dingtalk_outbox WHERE message_id=?",
                    (f"trip_started:{tid_started}",),
                ).fetchone())
            self.assertEqual(row["status"], "CANCELLED")
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(row["last_error"], "trip_already_terminal")
        finally:
            b3.close()

    def test_outbox_webhook_target_fingerprint_isolates_group_switch_and_allows_secret_rotation(self):
        out_dir = Path(self.tmp.name) / "webhook_fp_test"
        out_dir.mkdir()
        tid_switch = "TR-" + "9a" * 16
        tid_rotate = "TR-" + "9b" * 16
        cfg_a = DingTalkConfig(
            base_url=self.base_url,
            callback_secret=self.callback_secret,
            user_bindings=dict(self.dt_config.user_bindings),
            group_webhook="https://oapi.dingtalk.com/robot/send?access_token=group-A-token",
            group_secret="group-A-secret-v1",
            card_webhook="https://card.dingtalk.local/send?bot=card-A",
            card_secret="card-secret-v1",
        )
        b_a = DingTalkBridge(
            cfg_a, out_dir,
            sender=lambda u, p, s=None: (_ for _ in ()).throw(ConnectionError("群 A 网络中断")),
            retry_backoff_s=0.005, outbox_retry_base_s=0.2, outbox_rate_interval_s=0.0,
        )
        try:
            for tid in (tid_switch, tid_rotate):
                b_a.handle_cloud_event("trip_ended", {
                    "trip_id": tid, "status": "COMPLETED",
                    "trip": {"id": tid, "scenario": "manual", "status": "COMPLETED"},
                })
            b_a.flush()
            with closing(b_a._open_state()) as db:
                row = dict(db.execute(
                    "SELECT status, target_fingerprint FROM dingtalk_outbox WHERE message_id=?",
                    (f"trip_ended:{tid_switch}",),
                ).fetchone())
            self.assertEqual(row["status"], "RETRY_WAIT")
            self.assertEqual(len(row["target_fingerprint"]), 64)
            self.assertNotIn("group-A-token", row["target_fingerprint"])
            self.assertNotIn("group-A-secret-v1", row["target_fingerprint"])
        finally:
            b_a.close()

        # 1. 仅对 tid_switch 到期并切换为群 B 的 Webhook：必须取消，绝不向群 B 补发旧群 A 消息
        with closing(sqlite3.connect(out_dir / "dingtalk_state.sqlite")) as db, db:
            db.execute(
                "UPDATE dingtalk_outbox SET next_attempt_at=? WHERE message_id=?",
                (time.time() - 1.0, f"trip_ended:{tid_switch}"),
            )
            db.execute(
                "UPDATE dingtalk_outbox SET next_attempt_at=? WHERE message_id=?",
                (time.time() + 3600.0, f"trip_ended:{tid_rotate}"),
            )
        cfg_b = DingTalkConfig(
            base_url=self.base_url,
            callback_secret=self.callback_secret,
            user_bindings=dict(self.dt_config.user_bindings),
            group_webhook="https://oapi.dingtalk.com/robot/send?access_token=group-B-token",
            group_secret="group-B-secret",
            card_webhook="https://card.dingtalk.local/send?bot=card-A",
            card_secret="card-secret-v1",
        )
        sent_to_b = []
        b_b = DingTalkBridge(
            cfg_b, out_dir, sender=lambda u, p, s=None: sent_to_b.append((u, p)),
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b_b.flush()
            self.assertEqual(sent_to_b, [])
            with closing(b_b._open_state()) as db:
                row_sw = dict(db.execute(
                    "SELECT status, last_error FROM dingtalk_outbox WHERE message_id=?",
                    (f"trip_ended:{tid_switch}",),
                ).fetchone())
            self.assertEqual(row_sw["status"], "CANCELLED")
            self.assertEqual(row_sw["last_error"], "webhook_target_changed")
        finally:
            b_b.close()

        # 2. 同群 A 仅轮换 group_secret（Webhook URL 不变）：tid_rotate 应正常补发成功
        with closing(sqlite3.connect(out_dir / "dingtalk_state.sqlite")) as db, db:
            db.execute(
                "UPDATE dingtalk_outbox SET next_attempt_at=? WHERE message_id=?",
                (time.time() - 1.0, f"trip_ended:{tid_rotate}"),
            )
        cfg_a_rot = DingTalkConfig(
            base_url=self.base_url,
            callback_secret=self.callback_secret,
            user_bindings=dict(self.dt_config.user_bindings),
            group_webhook="https://oapi.dingtalk.com:443/robot/send?access_token=group-A-token",
            group_secret="group-A-secret-v2",
            card_webhook="https://card.dingtalk.local/send?bot=card-A",
            card_secret="card-secret-v1",
        )
        sent_rot = []
        b_rot = DingTalkBridge(
            cfg_a_rot, out_dir, sender=lambda u, p, s=None: sent_rot.append((u, p, s)),
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b_rot.flush()
            self.assertEqual(len(sent_rot), 1)
            self.assertEqual(sent_rot[0][1]["meta"]["trip_id"], tid_rotate)
            self.assertEqual(sent_rot[0][2], "group-A-secret-v2")
        finally:
            b_rot.close()

        # 3. 旧版 dingtalk_state.sqlite（无 target_fingerprint 列）自动迁移并恢复既有待发记录
        legacy_dir = Path(self.tmp.name) / "legacy_outbox_fp"
        legacy_dir.mkdir()
        tid_legacy = "TR-" + "9c" * 16
        with closing(sqlite3.connect(legacy_dir / "dingtalk_state.sqlite")) as db, db:
            db.execute(
                """CREATE TABLE dingtalk_outbox (
                    message_id TEXT PRIMARY KEY, kind TEXT NOT NULL, channel TEXT NOT NULL,
                    trip_id TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
                    next_attempt_at REAL NOT NULL, expires_at INTEGER NOT NULL,
                    delivered_at INTEGER, last_error TEXT
                )"""
            )
            db.execute(
                """INSERT INTO dingtalk_outbox VALUES (
                    ?, 'trip_ended', 'group', ?, ?, 'PENDING', 0, ?, ?, ?, NULL, NULL
                )""",
                (
                    f"trip_ended:{tid_legacy}", tid_legacy,
                    json.dumps({"trip_id": tid_legacy, "task_label": "LEGACY", "status": "COMPLETED"}),
                    int(time.time()), time.time() - 1.0, int(time.time()) + 3600,
                ),
            )
        sent_legacy = []
        b_leg = DingTalkBridge(
            cfg_a, legacy_dir, sender=lambda u, p, s=None: sent_legacy.append((u, p)),
            retry_backoff_s=0.005, outbox_retry_base_s=0.05, outbox_rate_interval_s=0.0,
        )
        try:
            b_leg.flush()
            self.assertEqual(len(sent_legacy), 1)
            self.assertEqual(sent_legacy[0][1]["meta"]["trip_id"], tid_legacy)
        finally:
            b_leg.close()

    def test_callback_storage_and_execution_errors_return_503_unavailable(self):
        tid = "TR-" + "9d" * 16
        req_ms = 500
        self.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid, "status": "RUNNING", "last_t_ms": 1000, "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "sign_requested": 1, "request_ms": req_ms, "risk_ms": None,
            },
            "events": [], "diagnostics": [], "events_complete": True,
        })

        def make_signed(payload):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            ts_ms = str(int(time.time() * 1000))
            body_sha = hashlib.sha256(raw).hexdigest()
            sig = compute_dingtalk_sign(self.callback_secret, ts_ms, body_sha)
            return raw, {"x-dingtalk-timestamp": ts_ms, "x-dingtalk-sign": sig}

        class FailingCollector:
            def __init__(self, exc_factory):
                self._exc_factory = exc_factory

            def submit(self, cmd):
                raise self._exc_factory()

        class EmptyCollector:
            def submit(self, cmd):
                return {}

        # 1. 本地提交抛出 sqlite3.OperationalError / OSError 时返回 503 UNAVAILABLE 且不泄露原始文本
        for idx, exc_factory in enumerate([
            lambda: sqlite3.OperationalError("secret_db_path_locked"),
            lambda: OSError("internal_socket_broken"),
        ]):
            bridge = DingTalkBridge(self.dt_config, self.cloud_dir, collector=FailingCollector(exc_factory))
            try:
                token = sign_card_action(self.callback_secret, "dt_receiver_a", "grant", tid, req_ms, None)
                payload = {
                    "callback_id": f"cb-exec-err-{idx}",
                    "user_id": "dt_receiver_a",
                    "action": "grant",
                    "trip_id": tid,
                    "request_ms": req_ms,
                    "risk_ms": None,
                    "risk_acknowledged": False,
                    "action_token": token,
                }
                raw, headers = make_signed(payload)
                status, body = bridge.handle_card_callback(headers, raw, payload)
                self.assertEqual(status, 503)
                self.assertEqual(body["card_status"], "UNAVAILABLE")
                self.assertTrue(body.get("unavailable"))
                self.assertTrue(body.get("outcome_unknown"))
                self.assertNotIn("secret_db_path_locked", body["message"])
                self.assertNotIn("internal_socket_broken", body["message"])
            finally:
                bridge.close()

        # 2. 空回执同样返回 503 UNAVAILABLE + outcome_unknown=True
        bridge_empty = DingTalkBridge(self.dt_config, self.cloud_dir, collector=EmptyCollector())
        try:
            token = sign_card_action(self.callback_secret, "dt_receiver_a", "grant", tid, req_ms, None)
            payload = {
                "callback_id": "cb-empty-reply",
                "user_id": "dt_receiver_a",
                "action": "grant",
                "trip_id": tid,
                "request_ms": req_ms,
                "risk_ms": None,
                "risk_acknowledged": False,
                "action_token": token,
            }
            raw, headers = make_signed(payload)
            status, body = bridge_empty.handle_card_callback(headers, raw, payload)
            self.assertEqual(status, 503)
            self.assertEqual(body["card_status"], "UNAVAILABLE")
            self.assertTrue(body.get("outcome_unknown"))
        finally:
            bridge_empty.close()

        # 3. 回调去重表存储失败返回 503 UNAVAILABLE + outcome_unknown=False（未派发）
        bridge_db = DingTalkBridge(self.dt_config, self.cloud_dir, collector=EmptyCollector())
        try:
            orig_open = bridge_db._open_state
            bridge_db._open_state = lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk_io_err"))
            try:
                token = sign_card_action(self.callback_secret, "dt_receiver_a", "grant", tid, req_ms, None)
                payload = {
                    "callback_id": "cb-precheck-db-err",
                    "user_id": "dt_receiver_a",
                    "action": "grant",
                    "trip_id": tid,
                    "request_ms": req_ms,
                    "risk_ms": None,
                    "risk_acknowledged": False,
                    "action_token": token,
                }
                raw, headers = make_signed(payload)
                status, body = bridge_db.handle_card_callback(headers, raw, payload)
                self.assertEqual(status, 503)
                self.assertEqual(body["card_status"], "UNAVAILABLE")
                self.assertIs(body.get("outcome_unknown"), False)
                self.assertNotIn("disk_io_err", body["message"])
            finally:
                bridge_db._open_state = orig_open
        finally:
            bridge_db.close()

    def test_replay_window_boundary_verify_before_json_and_url_validation(self):
        # 1. +300s 签名窗尾（原 1,000 ms 缝隙）全窗口防重放，窗外可清理
        payload = {"callback_id": "cb-boundary-0001", "user_id": "dt_shipper", "text": "status"}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ts_ms = "1700001300999"
        sig = compute_dingtalk_sign(self.callback_secret, ts_ms, hashlib.sha256(raw).hexdigest())
        headers = {"x-dingtalk-timestamp": ts_ms, "x-dingtalk-sign": sig}
        st1, _ = self.bridge.handle_query_command(headers, raw, now_ms=1700001000999)
        self.assertEqual(st1, 200)
        for check_ms in (1700001599999, 1700001600000, 1700001600999):
            st_dup, body_dup = self.bridge.handle_query_command(headers, raw, now_ms=check_ms)
            self.assertEqual(st_dup, 409)
            self.assertTrue(body_dup.get("replayed"))
        # 超出 +300s 窗外签名过期返回 401
        st_exp, _ = self.bridge.handle_query_command(headers, raw, now_ms=1700001601000)
        self.assertEqual(st_exp, 401)

        # 2. HTTP 入口先验签再解析 JSON：未签名坏 JSON 返回 401，已签名坏 JSON 返回 400
        req_bad = Request(
            f"{self.base_url}/api/dingtalk/query",
            data=b"{bad-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            _client().open(req_bad)
        self.assertEqual(ctx.exception.code, 401)

        bad_raw = b"{not-json"
        now_str = str(int(time.time() * 1000))
        bad_sig = compute_dingtalk_sign(self.callback_secret, now_str, hashlib.sha256(bad_raw).hexdigest())
        req_signed_bad = Request(
            f"{self.base_url}/api/dingtalk/query",
            data=bad_raw,
            headers={
                "Content-Type": "application/json",
                "x-dingtalk-timestamp": now_str,
                "x-dingtalk-sign": bad_sig,
            },
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx2:
            _client().open(req_signed_bad)
        self.assertEqual(ctx2.exception.code, 400)

        # 3. 传入与 raw_body 不一致的 payload 对象被拒 400
        st_mis, _ = self.bridge.handle_query_command(headers, raw, {"callback_id": "other"}, now_ms=1700001000999)
        self.assertEqual(st_mis, 400)

        # 4. DingTalkConfig urlsplit 严格地址校验且错误信息不回显 URL
        valid_bindings = {"u1": "shipper"}
        for bad_base in (
            "http://localhost.evil.com",
            "http://127.0.0.1.evil.com",
            "http://localhost@evil.com",
            "https://example.com/?q=1",
            "https://example.com/#frag",
            "https://example.com:99999",
            "https://example.com/\r\n",
            "https://",
        ):
            with self.assertRaises(ValueError) as err_ctx:
                DingTalkConfig(base_url=bad_base, callback_secret=self.callback_secret, user_bindings=valid_bindings)
            self.assertNotIn(bad_base, str(err_ctx.exception))

        for bad_hook in ("http://evil.example/hook", "file:///etc/passwd", "https://user:pass@evil.example/h"):
            with self.assertRaises(ValueError) as err_ctx:
                DingTalkConfig(
                    base_url="https://blackbox.example.com/sub",
                    callback_secret=self.callback_secret,
                    user_bindings=valid_bindings,
                    group_webhook=bad_hook,
                )
            self.assertNotIn(bad_hook, str(err_ctx.exception))

        ok_cfg = DingTalkConfig(
            base_url="http://localhost:8503/prefix",
            callback_secret=self.callback_secret,
            user_bindings=valid_bindings,
            group_webhook="https://oapi.dingtalk.com/robot/send?access_token=abc",
            card_webhook="",
        )
        self.assertEqual(ok_cfg.base_url, "http://localhost:8503/prefix")

    def test_outbox_bad_row_isolation_runtime_prune_and_no_idle_spin(self):
        sent = []

        def fake_sender(url, payload, secret):
            sent.append((url, payload))
            return 200, {"errcode": 0}

        cfg = DingTalkConfig(
            base_url="https://blackbox.example.com",
            callback_secret=self.callback_secret,
            user_bindings={"dt_receiver_a": "receiver_a"},
            group_webhook="https://oapi.dingtalk.com/robot/send?access_token=group_tok_h",
            card_webhook="https://oapi.dingtalk.com/robot/send?access_token=card_tok_h",
        )
        bridge = DingTalkBridge(
            cfg, self.cloud_dir / "h_test", cloud=self.store, sender=fake_sender,
            retry_backoff_s=0.01, outbox_retry_base_s=0.05, outbox_retention_s=300,
        )
        try:
            # 1. 空载时不产生 0.2s 高频空转连接
            bridge.flush()
            time.sleep(0.05)
            open_calls = []
            orig_open = bridge._open_state

            def counting_open():
                open_calls.append(time.monotonic())
                return orig_open()

            bridge._open_state = counting_open
            time.sleep(0.55)
            self.assertLessEqual(len(open_calls), 1, f"空载期间不应每 0.2s 轮询数据库：{len(open_calls)}")
            bridge._open_state = orig_open

            # 2. 注入两条坏行（缺字段 KeyError + 未知 kind ValueError）和一条正常记录，坏行隔离 CANCELLED、正常记录送达
            now = time.time()
            tid_ok = "TR-" + "h1" * 16
            with closing(sqlite3.connect(bridge.state_path)) as db, db:
                db.execute(
                    """INSERT INTO dingtalk_outbox
                       (message_id, kind, channel, trip_id, payload_json, status, attempts,
                        next_attempt_at, created_at, expires_at, delivered_at, last_error, target_fingerprint)
                       VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, NULL, NULL, NULL)""",
                    ("bad-missing-trip-id", "trip_ended", "group", tid_ok, json.dumps({"status": "COMPLETED"}),
                     now - 2, int(now) - 2, int(now) + 3600),
                )
                db.execute(
                    """INSERT INTO dingtalk_outbox
                       (message_id, kind, channel, trip_id, payload_json, status, attempts,
                        next_attempt_at, created_at, expires_at, delivered_at, last_error, target_fingerprint)
                       VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, NULL, NULL, NULL)""",
                    ("bad-unknown-kind", "bogus_kind", "group", tid_ok, json.dumps({"trip_id": tid_ok}),
                     now - 1, int(now) - 1, int(now) + 3600),
                )
                db.execute(
                    """INSERT INTO dingtalk_outbox
                       (message_id, kind, channel, trip_id, payload_json, status, attempts,
                        next_attempt_at, created_at, expires_at, delivered_at, last_error, target_fingerprint)
                       VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, NULL, NULL, NULL)""",
                    ("good-trip-ended", "trip_ended", "group", tid_ok,
                     json.dumps({"trip_id": tid_ok, "task_label": "GOOD-H", "status": "COMPLETED"}),
                     now, int(now), int(now) + 3600),
                )
                # 插入一条超期终态行用于验证运行期周期清理
                db.execute(
                    """INSERT INTO dingtalk_outbox
                       (message_id, kind, channel, trip_id, payload_json, status, attempts,
                        next_attempt_at, created_at, expires_at, delivered_at, last_error, target_fingerprint)
                       VALUES (?, ?, ?, ?, ?, 'DELIVERED', 1, ?, ?, ?, ?, NULL, NULL)""",
                    ("old-delivered-row", "trip_ended", "group", tid_ok, json.dumps({"trip_id": tid_ok}),
                     now - 1000, int(now) - 1000, int(now) - 500, int(now) - 999),
                )
            bridge._last_prune_mono = time.monotonic() - bridge._outbox_prune_interval_s - 1.0
            bridge.flush()
            self.assertTrue(bridge._worker.is_alive())
            with closing(sqlite3.connect(bridge.state_path)) as db:
                rows = {r[0]: (r[1], r[2]) for r in db.execute(
                    "SELECT message_id, status, last_error FROM dingtalk_outbox"
                )}
            self.assertEqual(rows["bad-missing-trip-id"][0], "CANCELLED")
            self.assertIn("render_error:", rows["bad-missing-trip-id"][1] or "")
            self.assertEqual(rows["bad-unknown-kind"][0], "CANCELLED")
            self.assertIn("render_error:", rows["bad-unknown-kind"][1] or "")
            self.assertEqual(rows["good-trip-ended"][0], "DELIVERED")
            self.assertNotIn("old-delivered-row", rows)
            self.assertTrue(any(p.get("meta", {}).get("message_id") == "good-trip-ended" for _, p in sent))

            # 3. 临时数据库打开失败后后台线程不退出，恢复后仍可正常投递
            fail_once = {"left": 1}

            def flaky_open():
                if fail_once["left"] > 0:
                    fail_once["left"] -= 1
                    raise sqlite3.OperationalError("transient_io_err")
                return orig_open()

            bridge._open_state = flaky_open
            bridge._wake_worker()
            time.sleep(0.08)
            self.assertTrue(bridge._worker.is_alive())
            bridge._open_state = orig_open
            tid_after = "TR-" + "h2" * 16
            bridge.handle_cloud_event("trip_ended", {"trip_id": tid_after, "status": "COMPLETED", "task_label": "AFTER"})
            bridge.flush()
            self.assertTrue(any(p.get("meta", {}).get("trip_id") == tid_after for _, p in sent))

            # 4. #15 Outbox 发送成功但首次写 DELIVERED 失败：不丢状态、退避后自动幂等补记为 DELIVERED 且不重复发送
            tid_pend = "TR-" + "h3" * 16
            orig_update = bridge._update_outbox_status
            deliver_fail = {"left": 1}

            def fail_delivered_once(mid, status, **kwargs):
                if status == "DELIVERED" and mid == f"trip_ended:{tid_pend}" and deliver_fail["left"] > 0:
                    deliver_fail["left"] -= 1
                    raise sqlite3.OperationalError("database is locked during delivered")
                return orig_update(mid, status, **kwargs)

            bridge._update_outbox_status = fail_delivered_once
            bridge.handle_cloud_event("trip_ended", {"trip_id": tid_pend, "status": "COMPLETED", "task_label": "PEND"})
            bridge.flush()
            # 此时应已在运行期幂等补记为 DELIVERED，且仅发送 1 次
            self.assertEqual(sum(1 for _, p in sent if p.get("meta", {}).get("trip_id") == tid_pend), 1)
            with closing(orig_open()) as db:
                row_p = db.execute(
                    "SELECT status, delivered_at FROM dingtalk_outbox WHERE message_id=?",
                    (f"trip_ended:{tid_pend}",),
                ).fetchone()
            self.assertEqual(row_p["status"], "DELIVERED")
            self.assertIsNotNone(row_p["delivered_at"])
        finally:
            bridge.close()

    def test_callback_locate_db_error_not_unknown_and_503_sanitizes_internal_errors(self):
        """验证定位设备开库失败返回 outcome_unknown=False 且 0 行入队；底层 SQLite 异常文本绝不泄漏到钉钉 HTTP 503。"""
        from unittest.mock import patch
        tid = "TR-" + "d9" * 16
        sub_dir = self.cloud_dir / "sanitize-sub"
        store = CloudStore(sub_dir, b"edge-secret-for-dingtalk-sanitize-0123456789")
        store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid,
                "name": "脱敏回归",
                "source": "simulator",
                "status": "RUNNING",
                "scenario": "manual",
                "settings_json": json.dumps({"receiver_id": "receiver_a", "request_ttl_ms": 300000}),
                "last_t_ms": 2000,
                "sign_requested": 1,
                "request_ms": 1000,
                "risk_ms": None,
            },
            "events": [],
            "diagnostics": [],
            "events_complete": True,
        })
        bridge = DingTalkBridge(self.dt_config, sub_dir, cloud=store, sender=lambda ch, p: None)

        def sign_hdrs(raw_bytes: bytes) -> dict[str, str]:
            ts = str(int(time.time() * 1000))
            body_sha = hashlib.sha256(raw_bytes).hexdigest()
            return {"timestamp": ts, "sign": compute_dingtalk_sign(self.dt_config.callback_secret, ts, body_sha)}

        try:
            body_obj = {
                "callback_id": "cb-locate-err-1",
                "user_id": "dt_receiver_a",
                "action": "grant",
                "trip_id": tid,
                "request_ms": 1000,
                "risk_ms": None,
                "action_token": sign_card_action(
                    self.dt_config.callback_secret, "dt_receiver_a", "grant", tid, 1000, None
                ),
            }
            raw = json.dumps(body_obj).encode("utf-8")
            with patch.object(store, "_locate_device_for_trip", side_effect=sqlite3.OperationalError("secret_path.sqlite locked")):
                st, res = bridge.handle_card_callback(sign_hdrs(raw), raw)
            self.assertEqual(st, 503)
            self.assertTrue(res["unavailable"])
            self.assertFalse(res["outcome_unknown"])
            self.assertNotIn("secret_path", res["message"])
            with closing(store._open_state()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)

            # 即使下层回执包含裸底层 SQLite/OSError 文本，钉钉 503 也统一脱敏并保留结构化状态字段
            body_obj2 = dict(body_obj, callback_id="cb-sanitize-err-2")
            raw2 = json.dumps(body_obj2).encode("utf-8")
            leaked = {
                "ok": False,
                "unavailable": True,
                "outcome_unknown": False,
                "message": "记录中断：sqlite3.OperationalError: disk I/O error at /var/lib/private.db",
            }
            with patch.object(store, "relay_approval", return_value=leaked):
                st2, res2 = bridge.handle_card_callback(sign_hdrs(raw2), raw2)
            self.assertEqual(st2, 503)
            self.assertTrue(res2["unavailable"])
            self.assertFalse(res2["outcome_unknown"])
            self.assertEqual(res2["card_status"], "UNAVAILABLE")
            self.assertNotIn("sqlite3", res2["message"])
            self.assertNotIn("private.db", res2["message"])
        finally:
            bridge.close()


if __name__ == "__main__":
    unittest.main()
