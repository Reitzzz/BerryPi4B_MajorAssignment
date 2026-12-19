"""证据包 SHA-256 成员清单、有序事件哈希链、Ed25519 设备签名与离线验真。"""
from __future__ import annotations

import argparse
import base64
import binascii
from contextlib import closing
import csv
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Lock
import zipfile
import zlib

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


FORMAT_VERSION = 1
HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
RULE_VERSION = "stage3-v1"
CHAIN_ENCODING = "length-prefixed-utf8-v1"
MANIFEST_NAME = "manifest.json"
SIGNATURE_NAME = "manifest.sig"
CHAIN_NAME = "events_chain.json"
KEY_DIR_NAME = "keys"
PRIVATE_KEY_FILE = "device_ed25519.key"
PUBLIC_KEY_FILE = "device_ed25519.pub"
EVENT_CSV_HEADER = ("id", "t_ms", "kind", "level", "detail", "parent1", "parent2", "peak_g", "peak_ms")
CORE_MANIFEST_FILES = frozenset({
    "trip.sqlite", "samples.csv", "events.csv", CHAIN_NAME,
    "report.md", "report.html", "timeline.png",
})
BOUNDARY_NOTICE = "结案签名仅证明签名后的文件完整性与事件链连续性，不能证明原始传感器测量正确或签名前未被改写。"

# ZIP 解压资源上限（防压缩炸弹 / 内存耗尽 DoS）
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_ZIP_ENTRIES = 64
MAX_MEMBER_UNCOMPRESSED = 128 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 256 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
RATIO_CHECK_THRESHOLD = 1024 * 1024

# Ed25519 全部 8 个小阶/扭转点（含恒等点）标准 32 字节编码，防低阶公钥通用伪造
SMALL_ORDER_POINTS = frozenset({
    bytes.fromhex("0100000000000000000000000000000000000000000000000000000000000000"),
    bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    bytes.fromhex("0000000000000000000000000000000000000000000000000000000000000000"),
    bytes.fromhex("0000000000000000000000000000000000000000000000000000000000000080"),
    bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"),
    bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85"),
    bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"),
    bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa"),
})

_KEY_LOCK = Lock()


def _lp(text: str) -> bytes:
    """长度前缀 UTF-8 编码，确保 Python 与浏览器端跨语言 100% 比特一致且无分隔符歧义。"""
    encoded = text.encode("utf-8")
    return f"{len(encoded)}:".encode("ascii") + encoded + b"|"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def public_key_id(raw_pub: bytes) -> str:
    if len(raw_pub) != 32:
        raise ValueError("Ed25519 原始公钥长度必须为 32 字节")
    return _sha256_hex(raw_pub)[:16]


def ensure_device_keypair(data_dir: Path) -> tuple[Ed25519PrivateKey, str, bytes]:
    """加载或并发安全地生成设备本地 Ed25519 密钥对；私钥仅保存在本地 data_dir/keys/，绝不打包或同步。"""
    key_dir = data_dir.resolve() / KEY_DIR_NAME
    priv_path = key_dir / PRIVATE_KEY_FILE
    pub_path = key_dir / PUBLIC_KEY_FILE

    with _KEY_LOCK:
        key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(key_dir / ".key.lock", timeout=10)) as lock_db:
            lock_db.execute("BEGIN EXCLUSIVE")
            if priv_path.is_file():
                if os.name == "posix" and (priv_path.stat().st_mode & 0o077):
                    raise ValueError("设备签名私钥文件权限必须为 0600，拒绝加载")
                priv = serialization.load_pem_private_key(priv_path.read_bytes(), password=None)
                if not isinstance(priv, Ed25519PrivateKey):
                    raise ValueError("设备签名私钥不是 Ed25519 类型")
            else:
                if pub_path.exists():
                    raise ValueError("检测到已有设备公钥但签名私钥缺失，拒绝自动生成新密钥覆盖设备身份")
                priv = Ed25519PrivateKey.generate()
                pem_priv = priv.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
                tmp = priv_path.with_name(f".{PRIVATE_KEY_FILE}.{os.getpid()}.tmp")
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                fd = os.open(tmp, flags, 0o600)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(pem_priv)
                except Exception:
                    tmp.unlink(missing_ok=True)
                    raise
                if os.name == "posix":
                    os.chmod(tmp, 0o600)
                tmp.replace(priv_path)

            pub = priv.public_key()
            raw_pub = pub.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
            pem_pub = pub.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if pub_path.exists():
                try:
                    _, existing_raw, _ = load_public_key(pub_path.read_bytes())
                except (OSError, ValueError) as error:
                    raise ValueError("已有设备公钥文件损坏或格式无效，拒绝静默覆盖") from error
                if existing_raw != raw_pub:
                    raise ValueError("已有设备公钥与本地私钥不匹配，拒绝静默覆盖设备身份")
            else:
                tmp_pub = pub_path.with_name(f".{PUBLIC_KEY_FILE}.{os.getpid()}.tmp")
                tmp_pub.write_bytes(pem_pub)
                tmp_pub.replace(pub_path)
            lock_db.rollback()
    return priv, public_key_id(raw_pub), pem_pub


def export_public_key_pem(data_dir: Path) -> tuple[str, str]:
    """返回设备公钥 PEM 文本与 key_id（绝不暴露私钥；若未初始化则会先创建密钥对）。"""
    _, key_id, pem_pub = ensure_device_keypair(data_dir)
    return pem_pub.decode("ascii"), key_id


def read_public_key_pem(data_dir: Path) -> tuple[str, str]:
    """严格只读已生成的设备公钥文件（绝不创建目录或生成私钥）。"""
    pub_path = data_dir.resolve() / KEY_DIR_NAME / PUBLIC_KEY_FILE
    if not pub_path.is_file():
        raise FileNotFoundError(f"未找到设备公钥文件：{pub_path}")
    pem_text = pub_path.read_text(encoding="utf-8")
    _, _, key_id = load_public_key(pem_text)
    return pem_text, key_id


def load_public_key(source: Path | str | bytes) -> tuple[Ed25519PublicKey, bytes, str]:
    """解析外部预信任 Ed25519 公钥（支持 SPKI PEM、64 位十六进制或 32 字节 Base64），拒绝小阶弱公钥。

    跨端分类说明：Python 端依托 cryptography 校验 8 个小阶点及算法类型，浏览器端 crypto_ed25519.js
    执行完整曲线点解压与规范 y 校验；对于非曲线点或非规范 y 编码，两端均保证不通过（绝不 PASS），
    差异仅在失败细分码（浏览器端可能提前报 INVALID_KEY，Python 端可能归入 KEY_MISMATCH 或 INVALID）。
    """
    if isinstance(source, Path):
        raw_text = source.read_text(encoding="utf-8").strip()
    elif isinstance(source, bytes):
        raw_text = source.decode("utf-8").strip()
    elif isinstance(source, str):
        raw_text = source.strip()
    else:
        raise ValueError("公钥来源无效")
    if not raw_text:
        raise ValueError("公钥内容为空")

    if "BEGIN PUBLIC KEY" in raw_text:
        try:
            pub = serialization.load_pem_public_key(raw_text.encode("utf-8"))
        except UnsupportedAlgorithm as error:
            raise ValueError(f"不支持的 PEM 公钥算法：{error}") from error
        if not isinstance(pub, Ed25519PublicKey):
            raise ValueError("提供的 PEM 公钥不是 Ed25519 类型")
        raw_pub = pub.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
        if raw_pub in SMALL_ORDER_POINTS:
            raise ValueError("拒绝小阶/恒等 Ed25519 公钥")
        return pub, raw_pub, public_key_id(raw_pub)

    compact = "".join(raw_text.split())
    raw_bytes: bytes | None = None
    if len(compact) == 64:
        try:
            raw_bytes = bytes.fromhex(compact)
        except ValueError:
            raw_bytes = None
    if raw_bytes is None:
        try:
            decoded = base64.b64decode(compact, validate=True)
            if len(decoded) == 32:
                raw_bytes = decoded
        except Exception:
            raw_bytes = None
    if raw_bytes is None or len(raw_bytes) != 32:
        raise ValueError("无法解析 Ed25519 公钥（支持 PEM、64 位十六进制或 32 字节 Base64）")
    if raw_bytes in SMALL_ORDER_POINTS:
        raise ValueError("拒绝小阶/恒等 Ed25519 公钥")
    pub = Ed25519PublicKey.from_public_bytes(raw_bytes)
    return pub, raw_bytes, public_key_id(raw_bytes)


def parse_events_csv(csv_bytes: bytes) -> list[tuple[str, ...]]:
    """按 RFC 4180 解析 events.csv（兼容 UTF-8 BOM），返回 9 列字符串行列表。"""
    try:
        text = csv_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("events.csv 不是有效的 UTF-8 文本") from error
    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        header = tuple(next(reader))
        if header != EVENT_CSV_HEADER:
            raise ValueError(f"events.csv 表头不符：{header!r}")
        rows = []
        for index, row in enumerate(reader, start=1):
            if len(row) != len(EVENT_CSV_HEADER):
                raise ValueError(f"events.csv 第 {index} 行列数无效（期望 {len(EVENT_CSV_HEADER)}，实际 {len(row)}）")
            rows.append(tuple(row))
        return rows
    except StopIteration as error:
        raise ValueError("events.csv 缺少表头") from error
    except csv.Error as error:
        raise ValueError(f"events.csv 格式无效或字段超限：{error}") from error


def event_chain_genesis(trip_id: str) -> str:
    return _sha256_hex(b"BLACKBOX-CHAIN-V1|GENESIS|" + _lp(trip_id))


def event_chain_empty_tail(trip_id: str) -> str:
    return _sha256_hex(b"BLACKBOX-CHAIN-V1|EMPTY|" + _lp(trip_id))


def build_event_chain(trip_id: str, event_rows: list[tuple[str, ...]]) -> dict:
    """根据有序事件行构建锚定 trip_id 的 SHA-256 哈希链。"""
    genesis = event_chain_genesis(trip_id)
    prev_hash = genesis
    prev_id: int | None = None
    entries = []
    for seq, row in enumerate(event_rows):
        if len(row) != len(EVENT_CSV_HEADER):
            raise ValueError(f"事件行 #{seq} 列数无效")
        try:
            event_id = int(row[0])
            t_ms = int(row[1])
        except ValueError as error:
            raise ValueError(f"事件行 #{seq} 编号或时间戳不是整数") from error
        if prev_id is not None and event_id <= prev_id:
            raise ValueError(f"事件编号未严格递增：{prev_id} -> {event_id}")
        prev_id = event_id
        payload = b"BLACKBOX-CHAIN-V1|NODE|" + _lp(prev_hash) + _lp(str(seq)) + b"".join(_lp(cell) for cell in row)
        entry_hash = _sha256_hex(payload)
        entries.append({
            "seq": seq,
            "id": event_id,
            "t_ms": t_ms,
            "kind": row[2],
            "prev_hash": prev_hash,
            "hash": entry_hash,
        })
        prev_hash = entry_hash

    chain_tail = entries[-1]["hash"] if entries else event_chain_empty_tail(trip_id)
    return {
        "version": FORMAT_VERSION,
        "algorithm": "SHA-256",
        "encoding": CHAIN_ENCODING,
        "trip_id": trip_id,
        "genesis_hash": genesis,
        "count": len(entries),
        "chain_tail": chain_tail,
        "entries": entries,
    }


def serialize_canonical_json(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def build_manifest_and_signature(
    trip_id: str,
    file_records: list[dict],
    event_chain: dict,
    *,
    private_key: Ed25519PrivateKey,
    key_id: str,
    rule_version: str = RULE_VERSION,
    created_utc: str | None = None,
) -> tuple[bytes, bytes]:
    """生成确定性 manifest.json 字节及覆盖其确切字节的 Ed25519 manifest.sig。"""
    sorted_files = sorted(file_records, key=lambda item: item["name"])
    manifest = {
        "chain_file": CHAIN_NAME,
        "created_utc": created_utc or datetime.now(timezone.utc).isoformat(),
        "device_key_id": key_id,
        "event_chain_tail": event_chain["chain_tail"],
        "event_count": event_chain["count"],
        "files": sorted_files,
        "format_version": FORMAT_VERSION,
        "rule_version": rule_version,
        "signature_algorithm": "Ed25519",
        "trip_id": trip_id,
    }
    manifest_bytes = serialize_canonical_json(manifest)
    sig_bytes = private_key.sign(manifest_bytes)
    sig_doc = {
        "algorithm": "Ed25519",
        "format_version": FORMAT_VERSION,
        "key_id": key_id,
        "manifest_sha256": _sha256_hex(manifest_bytes),
        "signature_b64": base64.b64encode(sig_bytes).decode("ascii"),
    }
    return manifest_bytes, serialize_canonical_json(sig_doc)


def _sqlite_event_rows(sqlite_bytes: bytes) -> tuple[str | None, list[tuple[str, ...]]]:
    """在隔离临时目录只读打开 trip.sqlite，返回 (trip.id, 与 csv.writer 一致的事件字符串行)。"""
    with TemporaryDirectory(prefix="bb-verify-") as tmp:
        db_path = Path(tmp) / "trip.sqlite"
        db_path.write_bytes(sqlite_bytes)
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=3)) as db:
            trip_row = db.execute("SELECT id FROM trip LIMIT 1").fetchone()
            trip_id = trip_row[0] if trip_row else None
            rows = []
            for raw in db.execute(f"SELECT {', '.join(EVENT_CSV_HEADER)} FROM events ORDER BY id"):
                buf = io.StringIO()
                csv.writer(buf).writerow(raw)
                parsed = next(csv.reader(io.StringIO(buf.getvalue(), newline="")))
                rows.append(tuple(parsed))
            return trip_id, rows


def _read_member_limited(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    """流式受限解压并同步验证 CRC-32 与实际长度，防止伪造 header 大小的压缩炸弹。"""
    chunks = []
    total = 0
    crc = 0
    try:
        with zf.open(info, "r") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"成员 {info.filename} 解压体积超过安全上限（疑似压缩炸弹）")
                crc = zlib.crc32(chunk, crc)
                chunks.append(chunk)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, OSError) as error:
        raise ValueError(f"成员 {info.filename} 解压或校验失败：{error}") from error
    if total != info.file_size:
        raise ValueError(f"成员 {info.filename} 实际解压长度与 ZIP 头不符")
    if (crc & 0xffffffff) != info.CRC:
        raise ValueError(f"成员 {info.filename} CRC-32 校验失败")
    return b"".join(chunks)


def _fail_all(result: dict, msg: str) -> dict:
    result["signature"]["message"] = msg
    result["members"]["message"] = msg
    result["event_chain"]["message"] = msg
    return result


def verify_archive(zip_path: Path, *, public_key: Path | str | bytes | None = None) -> dict:
    """离线校验 ZIP 证据包，独立报告签名、成员完整性和事件哈希链连续性。"""
    result = {
        "ok": False,
        "archive": str(zip_path),
        "legacy_unsigned": False,
        "trip_id": None,
        "rule_version": None,
        "device_key_id": None,
        "boundary_notice": BOUNDARY_NOTICE,
        "signature": {"status": "INVALID", "ok": False, "message": ""},
        "members": {"status": "INVALID", "ok": False, "message": "", "verified_count": 0,
                    "missing": [], "modified": [], "unexpected": []},
        "event_chain": {"status": "INVALID", "ok": False, "message": "", "event_count": 0, "chain_tail": None},
    }

    pub_obj: Ed25519PublicKey | None = None
    trusted_key_id: str | None = None
    if public_key is not None:
        try:
            pub_obj, _, trusted_key_id = load_public_key(public_key)
        except (OSError, ValueError) as error:
            result["signature"] = {"status": "INVALID_KEY", "ok": False, "message": f"外部预信任公钥无效：{error}"}
            result["members"]["message"] = "外部预信任公钥无效，未执行成员完整性校验"
            result["event_chain"]["message"] = "外部预信任公钥无效，未执行事件链校验"
            return result

    try:
        archive_size = Path(zip_path).stat().st_size
    except OSError as error:
        return _fail_all(result, f"无法访问证据 ZIP：{error}")
    if archive_size > MAX_ARCHIVE_BYTES:
        return _fail_all(result, f"证据 ZIP 体积超过安全上限（{MAX_ARCHIVE_BYTES} 字节）")

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except (OSError, zipfile.BadZipFile) as error:
        return _fail_all(result, f"无法打开证据 ZIP：{error}")

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            return _fail_all(result, f"ZIP 成员数超过安全上限（{MAX_ZIP_ENTRIES}）")

        info_map: dict[str, zipfile.ZipInfo] = {}
        declared_total = 0
        for info in infos:
            name = info.filename
            if name in info_map:
                return _fail_all(result, f"ZIP 包含重复成员路径：{name}")
            if name.startswith("/") or "\\" in name or ".." in Path(name).parts:
                return _fail_all(result, f"ZIP 包含非法成员路径：{name}")
            if info.flag_bits & 0x1:
                return _fail_all(result, f"ZIP 成员 {name} 已加密，拒绝验真")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                return _fail_all(result, f"ZIP 成员 {name} 使用不支持的压缩方式：{info.compress_type}")
            if info.file_size > MAX_MEMBER_UNCOMPRESSED:
                return _fail_all(result, f"ZIP 成员 {name} 声明解压体积超过安全上限")
            if info.file_size > RATIO_CHECK_THRESHOLD and info.file_size > max(info.compress_size, 1) * MAX_COMPRESSION_RATIO:
                return _fail_all(result, f"ZIP 成员 {name} 压缩比异常（疑似压缩炸弹）")
            declared_total += info.file_size
            if declared_total > MAX_TOTAL_UNCOMPRESSED:
                return _fail_all(result, "ZIP 累计解压体积超过安全上限（疑似压缩炸弹）")
            info_map[name] = info

        # 受限解压并核对所有成员实际体积与 CRC-32
        entries: dict[str, bytes] = {}
        actual_total = 0
        for name, info in info_map.items():
            remaining = MAX_TOTAL_UNCOMPRESSED - actual_total
            try:
                raw = _read_member_limited(zf, info, min(MAX_MEMBER_UNCOMPRESSED, remaining))
            except ValueError as error:
                return _fail_all(result, str(error))
            actual_total += len(raw)
            entries[name] = raw

        name_set = set(entries)
        has_manifest = MANIFEST_NAME in name_set
        has_sig = SIGNATURE_NAME in name_set

        # 1. 历史无签名证据包识别
        if not has_manifest and not has_sig:
            result["legacy_unsigned"] = True
            result["signature"] = {
                "status": "UNSIGNED_LEGACY",
                "ok": False,
                "message": "历史无签名证据包：缺少 manifest.json 与 manifest.sig，无法验证设备签名",
            }
            result["members"] = {
                "status": "UNAVAILABLE",
                "ok": False,
                "message": "历史无签名证据包不包含 SHA-256 成员清单，仅确认 ZIP 结构与 CRC-32 正常",
                "verified_count": 0,
                "present": sorted(name_set),
                "missing": [],
                "modified": [],
                "unexpected": [],
            }
            result["event_chain"] = {
                "status": "UNAVAILABLE",
                "ok": False,
                "message": "历史无签名证据包不包含事件哈希链",
                "event_count": 0,
                "chain_tail": None,
            }
            if "trip.sqlite" in name_set:
                try:
                    tid, rows = _sqlite_event_rows(entries["trip.sqlite"])
                    result["trip_id"] = tid
                    result["event_chain"]["event_count"] = len(rows)
                except (OSError, sqlite3.Error):
                    pass
            return result

        if not has_manifest or not has_sig:
            missing_meta = MANIFEST_NAME if not has_manifest else SIGNATURE_NAME
            result["signature"] = {"status": "INVALID", "ok": False, "message": f"签名元数据缺件：缺少 {missing_meta}"}
            if not has_manifest:
                result["members"]["message"] = f"缺少 {MANIFEST_NAME}"
                result["event_chain"]["message"] = f"缺少 {MANIFEST_NAME}"
                return result

        manifest_bytes = entries[MANIFEST_NAME]
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("manifest.json 顶层必须为对象")
        except (UnicodeDecodeError, ValueError) as error:
            return _fail_all(result, f"manifest.json 解析失败：{error}")

        trip_id = manifest.get("trip_id")
        result["trip_id"] = trip_id if isinstance(trip_id, str) else None
        result["rule_version"] = manifest.get("rule_version")
        result["device_key_id"] = manifest.get("device_key_id")

        # 2. 独立校验签名状态（覆盖 manifest.json 确切字节）
        if has_sig:
            try:
                sig_doc = json.loads(entries[SIGNATURE_NAME].decode("utf-8"))
                if not isinstance(sig_doc, dict):
                    raise ValueError("manifest.sig 顶层必须为对象")
                if sig_doc.get("algorithm") != "Ed25519":
                    raise ValueError("不支持的签名算法")
                sig_key_id = sig_doc.get("key_id")
                sig_b64 = sig_doc.get("signature_b64")
                sig_manifest_sha = sig_doc.get("manifest_sha256")
                if not isinstance(sig_b64, str) or not isinstance(sig_key_id, str):
                    raise ValueError("manifest.sig 缺少关键字段")
                if not isinstance(sig_manifest_sha, str) or not HEX_64_RE.fullmatch(sig_manifest_sha):
                    raise ValueError("manifest.sig 缺少有效的 64 位十六进制 manifest_sha256")
                actual_manifest_sha = _sha256_hex(manifest_bytes)
                if not hmac.compare_digest(sig_manifest_sha.lower(), actual_manifest_sha):
                    result["signature"] = {
                        "status": "INVALID", "ok": False,
                        "message": "manifest.json 摘要与 manifest.sig 不一致，清单已被篡改",
                    }
                elif manifest.get("device_key_id") != sig_key_id:
                    result["signature"] = {
                        "status": "INVALID", "ok": False,
                        "message": "manifest.json 与 manifest.sig 的 device_key_id 不一致",
                    }
                elif pub_obj is None:
                    result["signature"] = {
                        "status": "KEY_REQUIRED", "ok": False,
                        "key_id": sig_key_id,
                        "message": "未提供包外预信任公钥，无法验证设备 Ed25519 签名",
                    }
                else:
                    sig_raw = base64.b64decode(sig_b64, validate=True)
                    if len(sig_raw) != 64:
                        raise ValueError("Ed25519 签名长度必须为 64 字节")
                    if sig_raw[:32] in SMALL_ORDER_POINTS:
                        raise ValueError("拒绝小阶签名点 R")
                    if trusted_key_id != sig_key_id:
                        result["signature"] = {
                            "status": "KEY_MISMATCH", "ok": False,
                            "key_id": sig_key_id, "trusted_key_id": trusted_key_id,
                            "message": f"外部信任公钥（{trusted_key_id}）与证据包声明的设备密钥（{sig_key_id}）不匹配",
                        }
                    else:
                        try:
                            pub_obj.verify(sig_raw, manifest_bytes)
                            result["signature"] = {
                                "status": "VALID", "ok": True,
                                "key_id": sig_key_id,
                                "message": f"Ed25519 设备签名有效（key_id={sig_key_id}）",
                            }
                        except InvalidSignature:
                            result["signature"] = {
                                "status": "INVALID", "ok": False,
                                "key_id": sig_key_id,
                                "message": "Ed25519 签名验证失败：清单或签名已被篡改",
                            }
            except (UnicodeDecodeError, ValueError, binascii.Error) as error:
                result["signature"] = {"status": "INVALID", "ok": False, "message": f"manifest.sig 无效：{error}"}

        # 3. 独立校验成员清单完整性
        files_list = manifest.get("files")
        if not isinstance(files_list, list) or not files_list:
            result["members"] = {
                "status": "INVALID", "ok": False, "message": "manifest.json 缺少有效的 files 列表",
                "verified_count": 0, "missing": [], "modified": [], "unexpected": [],
            }
        else:
            seen_manifest_names: set[str] = set()
            missing: list[str] = []
            modified: list[dict] = []
            verified = 0
            manifest_struct_error = None
            for entry in files_list:
                if not isinstance(entry, dict):
                    manifest_struct_error = "manifest.files 包含非对象条目"
                    break
                fname = entry.get("name")
                fsize = entry.get("size")
                fsha = entry.get("sha256")
                if (not isinstance(fname, str) or not fname or fname in (MANIFEST_NAME, SIGNATURE_NAME)
                        or type(fsize) is not int or fsize < 0
                        or not isinstance(fsha, str) or not HEX_64_RE.fullmatch(fsha)):
                    manifest_struct_error = f"manifest.files 条目格式无效：{fname!r}"
                    break
                if fname in seen_manifest_names:
                    manifest_struct_error = f"manifest.files 包含重复成员：{fname}"
                    break
                seen_manifest_names.add(fname)
                if fname not in name_set:
                    missing.append(fname)
                    continue
                data = entries[fname]
                actual_sha = _sha256_hex(data)
                if len(data) != fsize or not hmac.compare_digest(actual_sha, fsha.lower()):
                    modified.append({
                        "name": fname,
                        "expected_size": fsize, "actual_size": len(data),
                        "expected_sha256": fsha, "actual_sha256": actual_sha,
                    })
                else:
                    verified += 1

            missing_core = sorted(CORE_MANIFEST_FILES - seen_manifest_names)
            unexpected = sorted(name_set - seen_manifest_names - {MANIFEST_NAME, SIGNATURE_NAME})
            if manifest_struct_error:
                result["members"] = {
                    "status": "INVALID", "ok": False, "message": manifest_struct_error,
                    "verified_count": verified, "missing": missing, "modified": modified, "unexpected": unexpected,
                }
            elif missing_core:
                result["members"] = {
                    "status": "INVALID", "ok": False,
                    "message": f"manifest.json 缺少核心必选成员：{', '.join(missing_core)}",
                    "verified_count": verified, "missing": sorted(set(missing) | set(missing_core)),
                    "modified": modified, "unexpected": unexpected,
                }
            elif missing or modified or unexpected:
                reasons = []
                if missing:
                    reasons.append(f"缺件 {len(missing)} 项")
                if modified:
                    reasons.append(f"摘要/长度不符 {len(modified)} 项")
                if unexpected:
                    reasons.append(f"未登记多余文件 {len(unexpected)} 项")
                result["members"] = {
                    "status": "INVALID", "ok": False,
                    "message": "成员完整性校验失败：" + "，".join(reasons),
                    "verified_count": verified, "missing": missing, "modified": modified, "unexpected": unexpected,
                }
            else:
                result["members"] = {
                    "status": "VALID", "ok": True,
                    "message": f"全部 {verified} 个成员的长度与 SHA-256 摘要一致",
                    "verified_count": verified, "missing": [], "modified": [], "unexpected": [],
                }

        # 4. 独立校验事件哈希链连续性（交叉核对 events_chain.json、events.csv、manifest.json 与 trip.sqlite）
        chain_file = manifest.get("chain_file")
        if not isinstance(trip_id, str) or not trip_id:
            result["event_chain"]["message"] = "manifest.json 缺少有效的 trip_id"
        elif not isinstance(chain_file, str) or not chain_file.strip():
            result["event_chain"]["message"] = "manifest.json 缺少有效的 chain_file"
        elif chain_file not in name_set or "events.csv" not in name_set:
            absent = [n for n in (chain_file, "events.csv") if n not in name_set]
            result["event_chain"]["message"] = f"事件链校验缺件：{', '.join(absent)}"
        else:
            try:
                chain_doc = json.loads(entries[chain_file].decode("utf-8"))
                if not isinstance(chain_doc, dict):
                    raise ValueError("events_chain.json 顶层必须为对象")
                csv_rows = parse_events_csv(entries["events.csv"])
                rebuilt = build_event_chain(trip_id, csv_rows)

                mismatches = []
                if chain_doc.get("trip_id") != trip_id:
                    mismatches.append("events_chain.json 的 trip_id 与清单不一致")
                if chain_doc.get("encoding") != CHAIN_ENCODING:
                    mismatches.append("events_chain.json 编码规范不符")
                if chain_doc.get("genesis_hash") != rebuilt["genesis_hash"]:
                    mismatches.append("事件链起始锚点 genesis_hash 不一致")
                if chain_doc.get("count") != rebuilt["count"] or manifest.get("event_count") != rebuilt["count"]:
                    mismatches.append(f"事件数量不一致（CSV={rebuilt['count']}，链={chain_doc.get('count')}，清单={manifest.get('event_count')}）")
                if chain_doc.get("chain_tail") != rebuilt["chain_tail"] or manifest.get("event_chain_tail") != rebuilt["chain_tail"]:
                    mismatches.append("事件链尾摘要（chain_tail）与重算结果或清单不一致")

                doc_entries = chain_doc.get("entries")
                if not isinstance(doc_entries, list) or len(doc_entries) != len(rebuilt["entries"]):
                    mismatches.append("events_chain.json 条目数量与事件行不匹配")
                else:
                    for expected_e, actual_e in zip(rebuilt["entries"], doc_entries):
                        if actual_e != expected_e:
                            mismatches.append(f"第 {expected_e['seq']} 条事件（id={expected_e['id']}）哈希链断裂或内容被改写")
                            break

                # 交叉核对 trip.sqlite 中的 events 表，防止仅篡改 SQLite 或仅篡改 CSV
                if "trip.sqlite" not in name_set:
                    mismatches.append("缺少 trip.sqlite，无法交叉核对 SQLite 事件表")
                else:
                    try:
                        db_trip_id, db_rows = _sqlite_event_rows(entries["trip.sqlite"])
                        if db_trip_id != trip_id:
                            mismatches.append("trip.sqlite 中的 trip.id 与清单不一致")
                        elif db_rows != csv_rows:
                            mismatches.append("trip.sqlite 中的 events 表与 events.csv 内容不一致")
                    except (OSError, sqlite3.Error, csv.Error) as db_err:
                        mismatches.append(f"trip.sqlite 无法读取：{db_err}")

                if mismatches:
                    result["event_chain"] = {
                        "status": "INVALID", "ok": False,
                        "message": "；".join(mismatches),
                        "event_count": rebuilt["count"],
                        "chain_tail": rebuilt["chain_tail"],
                    }
                else:
                    result["event_chain"] = {
                        "status": "VALID", "ok": True,
                        "message": f"共 {rebuilt['count']} 条有序事件哈希链完整连续（与 events.csv 及 trip.sqlite 一致）",
                        "event_count": rebuilt["count"],
                        "chain_tail": rebuilt["chain_tail"],
                    }
            except (UnicodeDecodeError, ValueError, csv.Error) as error:
                result["event_chain"] = {
                    "status": "INVALID", "ok": False,
                    "message": f"事件链解析或重算失败：{error}",
                    "event_count": 0, "chain_tail": None,
                }

    result["ok"] = bool(
        result["signature"]["ok"]
        and result["members"]["ok"]
        and result["event_chain"]["ok"]
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运输黑匣子证据包离线验真工具")
    parser.add_argument("archive", type=Path, help="待验证的 evidence.zip 文件路径")
    parser.add_argument("--public-key", type=Path, help="包外预信任的设备 Ed25519 公钥文件（.pub / PEM / Hex / Base64）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出完整验真结果")
    args = parser.parse_args(argv)

    report = verify_archive(args.archive, public_key=args.public_key)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"证据包：{report['archive']}")
        print(f"行程编号：{report['trip_id'] or '未知'}  规则版本：{report['rule_version'] or '历史/未声明'}")
        print(f"[1] 签名状态：{report['signature']['status']} — {report['signature']['message']}")
        print(f"[2] 成员完整：{report['members']['status']} — {report['members']['message']}")
        print(f"[3] 事件链条：{report['event_chain']['status']} — {report['event_chain']['message']}")
        print(f"结论：{'通过 (PASS)' if report['ok'] else '未通过 (FAIL)'}")
        print(f"说明：{report['boundary_notice']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
