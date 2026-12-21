"""Batch 8 证据包 SHA-256 清单、事件哈希链、Ed25519 签名、HTML 报告与离线验真测试。"""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import uvicorn

from blackbox.accounts import create_accounts
from blackbox.collector import Collector
from blackbox.control import Command
from blackbox.engine import Settings
from blackbox.storage import trip_path
from blackbox.verify import (
    BOUNDARY_NOTICE, CHAIN_NAME, KEY_DIR_NAME, MANIFEST_NAME, PRIVATE_KEY_FILE, PUBLIC_KEY_FILE,
    SIGNATURE_NAME, ensure_device_keypair, load_public_key, main as verify_cli_main, verify_archive,
)
from blackbox.web import create_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_server(app):
    port = _free_port()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    for _ in range(100):
        try:
            with opener.open(base + "/api/mode", timeout=2) as resp:
                if resp.status == 200:
                    break
        except OSError:
            time.sleep(0.05)
    return server, thread, base


def _http(opener, base, method, path, data=None):
    body = None if data is None else json.dumps(data).encode("utf-8")
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    req = Request(base + path, data=body, method=method, headers=hdrs)
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read()
    except HTTPError as error:
        return error.code, error.read()


def _repack_zip(src: Path, dst: Path, mutator):
    with zipfile.ZipFile(src, "r") as zin:
        items = {name: zin.read(name) for name in zin.namelist()}
    mutator(items)
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, data in items.items():
            zout.writestr(name, data)


class EvidenceVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="bb-verify-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self.passwords = {"shipper": "ship-08-pass", "receiver_a": "recv-08-pass", "visitor": "vis-08-pass"}
        create_accounts(self.data_dir, self.passwords)

    def _run_trip(self, scenario="demo", *, inject_open=False) -> tuple[str, Path, Path]:
        collector = Collector(self.data_dir)
        worker = Thread(target=collector.run, daemon=True)
        worker.start()
        try:
            for _ in range(40):
                if collector.submit(Command("status", "shipper", None)).get("lid_closed"):
                    break
                time.sleep(0.025)
            trip_id = f"TR-{'ab' * 16}" if scenario == "demo" else f"TR-{'cd' * 16}"
            res = collector.submit(Command(
                "start", "shipper", trip_id, Settings(receiver_id="receiver_a"), scenario,
                shipment={"task": "EV-08", "instrument": "原子钟模块", "notes": "<script>alert(1)</script>"},
            ))
            self.assertTrue(res["ok"], res)
            if inject_open:
                time.sleep(0.15)
                self.assertTrue(collector.submit(Command("set_lid", "shipper", trip_id, lid_open=True))["ok"])
                time.sleep(0.18)
                self.assertTrue(collector.submit(Command("set_lid", "shipper", trip_id, lid_open=False))["ok"])
                time.sleep(0.12)
            else:
                time.sleep(0.25)
            end = collector.submit(Command("end", "shipper", trip_id))
            self.assertTrue(end["ok"], end)
        finally:
            collector.stop.set()
            worker.join(timeout=5)
        archive = trip_path(self.data_dir, trip_id).parent / "evidence.zip"
        self.assertTrue(archive.is_file())
        pub = self.data_dir / KEY_DIR_NAME / PUBLIC_KEY_FILE
        self.assertTrue(pub.is_file())
        return trip_id, archive, pub

    def test_valid_signed_archive_html_blind_spots_and_tamper_matrix(self):
        trip_id, archive, pub_path = self._run_trip("manual", inject_open=True)
        pub_pem = pub_path.read_text(encoding="utf-8")

        # 1. 验证原包结构、私钥绝不进包、HTML 报告自包含且含监测盲区与 XSS 转义
        with zipfile.ZipFile(archive, "r") as zf:
            names = set(zf.namelist())
            for req in ("trip.sqlite", "samples.csv", "events.csv", "report.md", "report.html",
                        "timeline.png", CHAIN_NAME, MANIFEST_NAME, SIGNATURE_NAME):
                self.assertIn(req, names)
            self.assertNotIn(PRIVATE_KEY_FILE, names)
            for n in names:
                self.assertNotIn("PRIVATE KEY", zf.read(n).decode("utf-8", errors="ignore"))
            html_text = zf.read("report.html").decode("utf-8")
            self.assertIn("监测盲区与覆盖率", html_text)
            self.assertIn("箱盖开关", html_text)
            self.assertIn("OPEN_UNAUTH", html_text)
            self.assertIn("data:image/png;base64,", html_text)
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            self.assertNotIn("<script>alert(1)</script>", html_text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
            self.assertIn(BOUNDARY_NOTICE, html_text)

        # 2. 原包验真（支持 PEM / Hex / Base64 三种外部公钥格式）+ CLI 退出码 0
        res = verify_archive(archive, public_key=pub_path)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["signature"]["status"], "VALID")
        self.assertEqual(res["members"]["status"], "VALID")
        self.assertEqual(res["event_chain"]["status"], "VALID")
        self.assertGreaterEqual(res["event_chain"]["event_count"], 1)

        pub_obj = serialization.load_pem_public_key(pub_pem.encode("utf-8"))
        raw_pub = pub_obj.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.assertTrue(verify_archive(archive, public_key=raw_pub.hex())["ok"])
        self.assertTrue(verify_archive(archive, public_key=base64.b64encode(raw_pub).decode("ascii"))["ok"])
        self.assertEqual(verify_cli_main([str(archive), "--public-key", str(pub_path), "--json"]), 0)

        # 未提供外部公钥 -> KEY_REQUIRED，但成员和事件链仍可独立报告 VALID
        no_key = verify_archive(archive)
        self.assertFalse(no_key["ok"])
        self.assertEqual(no_key["signature"]["status"], "KEY_REQUIRED")
        self.assertTrue(no_key["members"]["ok"])
        self.assertTrue(no_key["event_chain"]["ok"])

        # 3. 缺件测试（缺 report.html / 缺 manifest.sig）
        missing_html = self.root / "missing_html.zip"
        _repack_zip(archive, missing_html, lambda items: items.pop("report.html"))
        r_miss = verify_archive(missing_html, public_key=pub_path)
        self.assertFalse(r_miss["ok"])
        self.assertTrue(r_miss["signature"]["ok"])
        self.assertEqual(r_miss["members"]["status"], "INVALID")
        self.assertIn("report.html", r_miss["members"]["missing"])

        missing_sig = self.root / "missing_sig.zip"
        _repack_zip(archive, missing_sig, lambda items: items.pop(SIGNATURE_NAME))
        r_msig = verify_archive(missing_sig, public_key=pub_path)
        self.assertFalse(r_msig["ok"])
        self.assertFalse(r_msig["legacy_unsigned"])
        self.assertEqual(r_msig["signature"]["status"], "INVALID")

        # 4. 改行测试（篡改 events.csv 一行 & 篡改 samples.csv 一字节 & 塞入多余文件 & 仅改 trip.sqlite）
        tampered_ev = self.root / "tampered_events.zip"
        def _mod_events(items):
            orig = items["events.csv"].decode("utf-8-sig")
            lines = orig.splitlines(keepends=True)
            self.assertGreaterEqual(len(lines), 2, "预期至少包含表头和 1 条事件")
            lines[1] = lines[1].replace("INFO", "HIGH", 1) if "INFO" in lines[1] else (lines[1].rstrip("\r\n")[:-1] + "X\n")
            mutated = "".join(lines).encode("utf-8-sig")
            self.assertNotEqual(mutated, items["events.csv"])
            items["events.csv"] = mutated
        _repack_zip(archive, tampered_ev, _mod_events)
        r_ev = verify_archive(tampered_ev, public_key=pub_path)
        self.assertFalse(r_ev["ok"])
        self.assertTrue(r_ev["signature"]["ok"])
        self.assertEqual(r_ev["members"]["status"], "INVALID")
        self.assertEqual(r_ev["event_chain"]["status"], "INVALID")

        tampered_samples = self.root / "tampered_samples.zip"
        _repack_zip(archive, tampered_samples, lambda items: items.__setitem__("samples.csv", items["samples.csv"] + b" "))
        r_smp = verify_archive(tampered_samples, public_key=pub_path)
        self.assertFalse(r_smp["ok"])
        self.assertEqual(r_smp["members"]["status"], "INVALID")
        self.assertTrue(r_smp["event_chain"]["ok"])

        extra_file = self.root / "extra_file.zip"
        _repack_zip(archive, extra_file, lambda items: items.__setitem__("injected.txt", b"sneaky"))
        r_ext = verify_archive(extra_file, public_key=pub_path)
        self.assertFalse(r_ext["ok"])
        self.assertEqual(r_ext["members"]["unexpected"], ["injected.txt"])

        tampered_sqlite = self.root / "tampered_sqlite.zip"
        def _mod_sqlite(items):
            db_tmp = self.root / "mod.sqlite"
            db_tmp.write_bytes(items["trip.sqlite"])
            with closing(sqlite3.connect(db_tmp)) as db, db:
                db.execute("UPDATE events SET detail='tampered-row' WHERE id=(SELECT MIN(id) FROM events)")
            items["trip.sqlite"] = db_tmp.read_bytes()
        _repack_zip(archive, tampered_sqlite, _mod_sqlite)
        r_db = verify_archive(tampered_sqlite, public_key=pub_path)
        self.assertFalse(r_db["ok"])
        self.assertEqual(r_db["members"]["status"], "INVALID")
        self.assertEqual(r_db["event_chain"]["status"], "INVALID")
        self.assertIn("trip.sqlite", r_db["event_chain"]["message"])

        # 5. 替换公钥测试（外部传入另一台设备的公钥）
        other_pub = Ed25519PrivateKey.generate().public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        r_other_key = verify_archive(archive, public_key=other_pub)
        self.assertFalse(r_other_key["ok"])
        self.assertEqual(r_other_key["signature"]["status"], "KEY_MISMATCH")
        self.assertTrue(r_other_key["members"]["ok"])
        self.assertTrue(r_other_key["event_chain"]["ok"])

        # 6. 签名错误测试（翻转签名 1 bit）
        bad_sig = self.root / "bad_sig.zip"
        def _flip_sig(items):
            doc = json.loads(items[SIGNATURE_NAME].decode("utf-8"))
            raw = bytearray(base64.b64decode(doc["signature_b64"]))
            raw[0] ^= 0x01
            doc["signature_b64"] = base64.b64encode(bytes(raw)).decode("ascii")
            items[SIGNATURE_NAME] = json.dumps(doc).encode("utf-8")
        _repack_zip(archive, bad_sig, _flip_sig)
        r_bsig = verify_archive(bad_sig, public_key=pub_path)
        self.assertFalse(r_bsig["ok"])
        self.assertEqual(r_bsig["signature"]["status"], "INVALID")
        self.assertTrue(r_bsig["members"]["ok"])
        self.assertTrue(r_bsig["event_chain"]["ok"])
        self.assertEqual(verify_cli_main([str(bad_sig), "--public-key", str(pub_path)]), 1)

        # 7. 历史无签名包测试（不含 manifest.json / manifest.sig）
        legacy_zip = self.root / "legacy.zip"
        def _strip_sig(items):
            for k in (MANIFEST_NAME, SIGNATURE_NAME, CHAIN_NAME, "report.html"):
                items.pop(k, None)
        _repack_zip(archive, legacy_zip, _strip_sig)
        r_leg = verify_archive(legacy_zip, public_key=pub_path)
        self.assertFalse(r_leg["ok"])
        self.assertTrue(r_leg["legacy_unsigned"])
        self.assertEqual(r_leg["signature"]["status"], "UNSIGNED_LEGACY")
        self.assertEqual(r_leg["members"]["status"], "UNAVAILABLE")
        self.assertEqual(r_leg["event_chain"]["status"], "UNAVAILABLE")

        # 8. 安全边界：低阶/恒等公钥拒绝、压缩炸弹拦截、路径遍历、重复成员、超长 CSV 字段均返回结构化 INVALID
        identity_pub_hex = "01" + "00" * 31
        with self.assertRaises(ValueError):
            load_public_key(identity_pub_hex)
        r_weak = verify_archive(archive, public_key=identity_pub_hex)
        self.assertFalse(r_weak["ok"])
        self.assertEqual(r_weak["signature"]["status"], "INVALID_KEY")

        bomb_zip = self.root / "bomb.zip"
        with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bz:
            bz.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
        r_bomb = verify_archive(bomb_zip, public_key=pub_path)
        self.assertFalse(r_bomb["ok"])
        self.assertIn("压缩比异常", r_bomb["members"]["message"])

        trav_zip = self.root / "trav.zip"
        with zipfile.ZipFile(trav_zip, "w", compression=zipfile.ZIP_DEFLATED) as tz:
            tz.writestr("../evil.txt", b"x")
        self.assertIn("非法成员路径", verify_archive(trav_zip, public_key=pub_path)["members"]["message"])

        dup_zip = self.root / "dup.zip"
        with zipfile.ZipFile(dup_zip, "w", compression=zipfile.ZIP_DEFLATED) as dz:
            dz.writestr("a.txt", b"1")
            dz.writestr("a.txt", b"2")
        self.assertIn("重复成员路径", verify_archive(dup_zip, public_key=pub_path)["members"]["message"])

        huge_csv_zip = self.root / "huge_csv.zip"
        _repack_zip(
            archive, huge_csv_zip,
            lambda items: items.__setitem__(
                "events.csv",
                ("id,t_ms,kind,level,detail,parent1,parent2,peak_g,peak_ms\n1,100,SHOCK,WARN," + "A" * 200_000 + ",,,,\n").encode("utf-8-sig"),
            ),
        )
        r_huge = verify_archive(huge_csv_zip, public_key=pub_path)
        self.assertFalse(r_huge["ok"])
        self.assertEqual(r_huge["event_chain"]["status"], "INVALID")

        # 9. ZIP 元数据/CRYPTO 边界：加密、不支持压缩、CRC 损坏、S>=L 签名与 ZIP64 成员
        def _single_entry_zip(name, data, compression=zipfile.ZIP_STORED):
            path = self.root / name
            with zipfile.ZipFile(path, "w", compression=compression) as zf:
                zf.writestr("a.txt", data)
            return path

        enc_zip = _single_entry_zip("encrypted.zip", b"hello")
        raw = bytearray(enc_zip.read_bytes())
        raw[raw.find(b"PK\x01\x02") + 8] |= 0x01
        enc_zip.write_bytes(bytes(raw))
        r_enc = verify_archive(enc_zip, public_key=pub_path)
        self.assertFalse(r_enc["ok"])
        self.assertIn("已加密", r_enc["members"]["message"])

        unsup_zip = _single_entry_zip("unsupported.zip", b"hello")
        raw = bytearray(unsup_zip.read_bytes())
        raw[raw.find(b"PK\x01\x02") + 10] = 12
        unsup_zip.write_bytes(bytes(raw))
        r_unsup = verify_archive(unsup_zip, public_key=pub_path)
        self.assertFalse(r_unsup["ok"])
        self.assertIn("不支持的压缩方式", r_unsup["members"]["message"])

        crc_zip = _single_entry_zip("crc_bad.zip", b"hello")
        raw = bytearray(crc_zip.read_bytes())
        raw[raw.find(b"PK\x01\x02") + 16] ^= 0xff
        crc_zip.write_bytes(bytes(raw))
        r_crc = verify_archive(crc_zip, public_key=pub_path)
        self.assertFalse(r_crc["ok"])
        self.assertIn("CRC", r_crc["members"]["message"])

        sig_s_zip = self.root / "sig_s_ge_l.zip"
        def _sig_s_ge_l(items):
            doc = json.loads(items[SIGNATURE_NAME].decode("utf-8"))
            sig = bytearray(base64.b64decode(doc["signature_b64"]))
            sig[32:] = b"\xff" * 32
            doc["signature_b64"] = base64.b64encode(bytes(sig)).decode("ascii")
            items[SIGNATURE_NAME] = json.dumps(doc).encode("utf-8")
        _repack_zip(archive, sig_s_zip, _sig_s_ge_l)
        r_s = verify_archive(sig_s_zip, public_key=pub_path)
        self.assertFalse(r_s["ok"])
        self.assertEqual(r_s["signature"]["status"], "INVALID")
        self.assertTrue(r_s["members"]["ok"])

        zip64_zip = self.root / "zip64.zip"
        with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(zip64_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                with zin.open(info) as src, zout.open(info.filename, "w", force_zip64=True) as dst:
                    dst.write(src.read())
        r_zip64 = verify_archive(zip64_zip, public_key=pub_path)
        self.assertTrue(r_zip64["ok"], r_zip64)

    def test_concurrent_key_init_and_experiment_uses_root_device_key(self):
        # 1. 并发首次生成设备密钥对必须收敛为同一把密钥，绝不覆盖冲突
        fresh_dir = self.root / "concurrent-keys"
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: ensure_device_keypair(fresh_dir)[1], range(6)))
        self.assertEqual(len(set(results)), 1)

        # 2. 隔离实验行程归档也使用 data_dir/keys 设备私钥（与 /api/device/public-key 一致）
        collector = Collector(self.data_dir)
        worker = Thread(target=collector.run, daemon=True)
        worker.start()
        try:
            for _ in range(40):
                if collector.submit(Command("status", "shipper", None)).get("lid_closed"):
                    break
                time.sleep(0.025)
            exp_id = f"TR-{'ef' * 16}"
            self.assertTrue(collector.submit(Command("start", "shipper", exp_id, Settings(receiver_id="receiver_a"), "experiment"))["ok"])
            time.sleep(0.18)
            self.assertTrue(collector.submit(Command("end", "shipper", exp_id))["ok"])
        finally:
            collector.stop.set()
            worker.join(timeout=5)
        exp_zip = trip_path(self.data_dir / "experiments", exp_id).parent / "evidence.zip"
        root_pub = self.data_dir / KEY_DIR_NAME / PUBLIC_KEY_FILE
        self.assertTrue(exp_zip.is_file())
        self.assertFalse((self.data_dir / "experiments" / KEY_DIR_NAME).exists())
        self.assertTrue(verify_archive(exp_zip, public_key=root_pub)["ok"])

    def test_malformed_manifest_sig_hex_chain_file_and_unsupported_key_algorithm(self):
        _, archive, pub_path = self._run_trip("manual", inject_open=True)

        # 1. 不支持的 PEM 公钥算法（未知曲线 EC SPKI，原生抛出 UnsupportedAlgorithm）：load_public_key 转为 ValueError，verify_archive 返回 INVALID_KEY 绝不崩溃
        from cryptography.exceptions import UnsupportedAlgorithm
        unsupported_ec_spki_der = bytes.fromhex("3018301006072a8648ce3d020106052a03040506030400040102")
        bad_alg_pem = (
            "-----BEGIN PUBLIC KEY-----\n"
            + base64.b64encode(unsupported_ec_spki_der).decode("ascii")
            + "\n-----END PUBLIC KEY-----\n"
        )
        with self.assertRaises(UnsupportedAlgorithm):
            serialization.load_pem_public_key(bad_alg_pem.encode("utf-8"))
        with self.assertRaises(ValueError):
            load_public_key(bad_alg_pem)
        r_alg = verify_archive(archive, public_key=bad_alg_pem)
        self.assertFalse(r_alg["ok"])
        self.assertEqual(r_alg["signature"]["status"], "INVALID_KEY")

        # 2. manifest.sig 缺失、置空或含非 ASCII manifest_sha256：即使未传公钥也必须报告 INVALID（绝不落入 KEY_REQUIRED 或抛 TypeError）
        for case, mut in (
            ("missing_sha", lambda doc: doc.pop("manifest_sha256", None)),
            ("empty_sha", lambda doc: doc.__setitem__("manifest_sha256", "")),
            ("non_ascii_sha", lambda doc: doc.__setitem__("manifest_sha256", "中" * 64)),
            ("non_str_sha", lambda doc: doc.__setitem__("manifest_sha256", 12345)),
        ):
            out = self.root / f"sig_{case}.zip"
            def _mut_sig(items, fn=mut):
                doc = json.loads(items[SIGNATURE_NAME].decode("utf-8"))
                fn(doc)
                items[SIGNATURE_NAME] = json.dumps(doc, ensure_ascii=False).encode("utf-8")
            _repack_zip(archive, out, _mut_sig)
            for key_arg in (None, pub_path):
                r = verify_archive(out, public_key=key_arg)
                self.assertFalse(r["ok"], (case, key_arg, r))
                self.assertEqual(r["signature"]["status"], "INVALID", (case, key_arg, r))

        # 3. 合法大写十六进制 manifest_sha256 与 files[].sha256 兼容归一化；64 位非 ASCII files[].sha256 返回 INVALID 不崩溃
        upper_sig_zip = self.root / "upper_sig.zip"
        def _upper_sig(items):
            doc = json.loads(items[SIGNATURE_NAME].decode("utf-8"))
            doc["manifest_sha256"] = doc["manifest_sha256"].upper()
            items[SIGNATURE_NAME] = json.dumps(doc).encode("utf-8")
        _repack_zip(archive, upper_sig_zip, _upper_sig)
        self.assertTrue(verify_archive(upper_sig_zip, public_key=pub_path)["ok"])

        non_ascii_member = self.root / "non_ascii_member_sha.zip"
        def _bad_member_sha(items):
            m = json.loads(items[MANIFEST_NAME].decode("utf-8"))
            m["files"][0]["sha256"] = "汉" * 64
            items[MANIFEST_NAME] = json.dumps(m, ensure_ascii=False).encode("utf-8")
        _repack_zip(archive, non_ascii_member, _bad_member_sha)
        r_msha = verify_archive(non_ascii_member, public_key=pub_path)
        self.assertFalse(r_msha["ok"])
        self.assertEqual(r_msha["members"]["status"], "INVALID")

        # 4. chain_file 缺失、空字符串、列表、字典、整数均返回 event_chain.INVALID 绝不抛 TypeError 或静默回退
        for label, bad_val in (
            ("missing", ...),
            ("empty", ""),
            ("list", ["events_chain.json"]),
            ("dict", {"name": "events_chain.json"}),
            ("int", 42),
        ):
            out = self.root / f"chain_{label}.zip"
            def _mut_chain(items, val=bad_val):
                m = json.loads(items[MANIFEST_NAME].decode("utf-8"))
                if val is ...:
                    m.pop("chain_file", None)
                else:
                    m["chain_file"] = val
                items[MANIFEST_NAME] = json.dumps(m, ensure_ascii=False).encode("utf-8")
            _repack_zip(archive, out, _mut_chain)
            r_cf = verify_archive(out, public_key=pub_path)
            self.assertFalse(r_cf["ok"], (label, r_cf))
            self.assertEqual(r_cf["event_chain"]["status"], "INVALID", (label, r_cf))

    def test_empty_event_chain_and_public_key_endpoint_boundaries(self):
        # 1. 无事件干净行程的空事件链锚点也能通过完整验真
        trip_id, archive, pub_path = self._run_trip("manual", inject_open=False)
        res = verify_archive(archive, public_key=pub_path)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["event_chain"]["event_count"], 0)

        # 2. Web 接口边界：/verify 匿名与公开模式均可访问；/api/device/public-key 仅发运人/收货人可读且绝不返回私钥
        pub_srv, pub_thr, pub_base = _start_server(create_app(None))
        try:
            code, raw = _http(build_opener(), pub_base, "GET", "/verify")
            self.assertEqual(code, 200)
            self.assertIn("证据包本地离线验真", raw.decode("utf-8"))
        finally:
            pub_srv.should_exit = True
            pub_thr.join(timeout=5)

        collector = Collector(self.data_dir)
        worker = Thread(target=collector.run, daemon=True)
        worker.start()
        srv, thr, base = _start_server(create_app(self.data_dir, collector=collector))
        try:
            anon = build_opener(HTTPCookieProcessor(CookieJar()))
            self.assertEqual(_http(anon, base, "GET", "/verify")[0], 200)
            self.assertEqual(_http(anon, base, "GET", "/api/device/public-key")[0], 401)

            # visitor 禁止读取设备公钥
            vis = build_opener(HTTPCookieProcessor(CookieJar()))
            self.assertEqual(_http(vis, base, "POST", "/api/session", {"actor": "visitor", "password": self.passwords["visitor"]})[0], 200)
            self.assertEqual(_http(vis, base, "GET", "/api/device/public-key")[0], 403)

            # receiver_a 可读取设备公钥且不含私钥；status 包含磁盘余量字段
            rec = build_opener(HTTPCookieProcessor(CookieJar()))
            self.assertEqual(_http(rec, base, "POST", "/api/session", {"actor": "receiver_a", "password": self.passwords["receiver_a"]})[0], 200)
            code, raw = _http(rec, base, "GET", "/api/device/public-key")
            self.assertEqual(code, 200)
            body = json.loads(raw)
            self.assertIn("BEGIN PUBLIC KEY", body["public_key_pem"])
            self.assertNotIn("PRIVATE KEY", body["public_key_pem"])
            code, raw = _http(rec, base, "POST", "/api/control/status", {})
            self.assertEqual(code, 200)
            st = json.loads(raw)
            self.assertIsInstance(st.get("disk_free_bytes"), int)
            self.assertIsInstance(st.get("disk_low"), bool)
        finally:
            srv.should_exit = True
            thr.join(timeout=5)
            collector.stop.set()
            worker.join(timeout=5)

    def test_missing_sqlite_noncanonical_pubkey_and_readonly_public_key_endpoint(self):
        # 1. 缺 trip.sqlite 时，event_chain 不得谎称已与 trip.sqlite 一致
        _, archive, pub_path = self._run_trip("manual", inject_open=True)
        missing_sqlite = self.root / "missing-sqlite.zip"
        with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(missing_sqlite, "w") as zout:
            for info in zin.infolist():
                if info.filename != "trip.sqlite":
                    zout.writestr(info, zin.read(info.filename))
        r_no_db = verify_archive(missing_sqlite, public_key=pub_path)
        self.assertFalse(r_no_db["ok"])
        self.assertEqual(r_no_db["event_chain"]["status"], "INVALID")
        self.assertIn("缺少 trip.sqlite", r_no_db["event_chain"]["message"])
        self.assertNotIn("与 events.csv 及 trip.sqlite 一致", r_no_db["event_chain"]["message"])

        # 2. 非规范 y（y >= p，如全 0xff）与非曲线点公钥绝不通过验真
        non_canonical_y = "ff" * 32
        r_nc = verify_archive(archive, public_key=non_canonical_y)
        self.assertFalse(r_nc["ok"])
        self.assertIn(r_nc["signature"]["status"], ("INVALID_KEY", "KEY_MISMATCH", "INVALID"))
        # 非曲线点（x^2 为非二次剩余）：同样绝不通过
        off_curve = "02" + "00" * 31
        r_oc = verify_archive(archive, public_key=off_curve)
        self.assertFalse(r_oc["ok"])
        self.assertIn(r_oc["signature"]["status"], ("INVALID_KEY", "KEY_MISMATCH", "INVALID"))

        # 3. GET /api/device/public-key 严格只读：未初始化返回 404 且不写盘/不生钥；损坏返回 503
        fresh_dir = self.root / "fresh-readonly-web"
        create_accounts(fresh_dir, self.passwords)
        srv, thr, base = _start_server(create_app(fresh_dir))
        try:
            rec = build_opener(HTTPCookieProcessor(CookieJar()))
            self.assertEqual(_http(rec, base, "POST", "/api/session", {"actor": "receiver_a", "password": self.passwords["receiver_a"]})[0], 200)
            code, _ = _http(rec, base, "GET", "/api/device/public-key")
            self.assertEqual(code, 404)
            self.assertFalse((fresh_dir / "keys").exists())

            # 写入损坏的公钥文件 -> 503
            (fresh_dir / "keys").mkdir(parents=True)
            pub_file = fresh_dir / "keys" / "device_ed25519.pub"
            pub_file.write_text("CORRUPT-NOT-A-KEY", encoding="utf-8")
            code_bad, _ = _http(rec, base, "GET", "/api/device/public-key")
            self.assertEqual(code_bad, 503)
            self.assertEqual(pub_file.read_text(encoding="utf-8"), "CORRUPT-NOT-A-KEY")
        finally:
            srv.should_exit = True
            thr.join(timeout=5)

    def test_device_keypair_protects_existing_identity_and_recovers_missing_pub(self):
        # 1. 仅保留已有公钥、缺失私钥时，构造 Collector / ensure_device_keypair 必须报错且绝不覆盖原公钥或生成新私钥
        id_dir = self.root / "identity-protect"
        _, key_id_orig, pem_orig = ensure_device_keypair(id_dir)
        priv_path = id_dir / KEY_DIR_NAME / "device_ed25519.key"
        pub_path = id_dir / KEY_DIR_NAME / PUBLIC_KEY_FILE
        priv_bytes = priv_path.read_bytes()
        priv_path.unlink()
        with self.assertRaisesRegex(ValueError, "签名私钥缺失"):
            Collector(id_dir)
        self.assertFalse(priv_path.exists())
        self.assertEqual(pub_path.read_bytes(), pem_orig)

        # 2. 私钥存在但公钥被替换成另一个身份或损坏时，同样中止初始化且不静默覆盖
        priv_path.write_bytes(priv_bytes)
        priv_path.chmod(0o600)
        other_pub = Ed25519PrivateKey.generate().public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        pub_path.write_bytes(other_pub)
        with self.assertRaisesRegex(ValueError, "与本地私钥不匹配"):
            ensure_device_keypair(id_dir)
        self.assertEqual(pub_path.read_bytes(), other_pub)

        # 3. 私钥存在且公钥缺失时，按私钥派生自动恢复与原身份一致的公钥
        pub_path.unlink()
        _, key_id_rec, pem_rec = ensure_device_keypair(id_dir)
        self.assertEqual(key_id_rec, key_id_orig)
        self.assertEqual(pem_rec, pem_orig)
        self.assertEqual(pub_path.read_bytes(), pem_orig)


if __name__ == "__main__":
    unittest.main()
