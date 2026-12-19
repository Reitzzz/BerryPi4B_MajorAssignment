import {
  crc32, decodeBase64, parseEd25519PublicKey, sha256Hex, verifyEd25519,
} from "./crypto_ed25519.js";

const MANIFEST_NAME = "manifest.json";
const SIGNATURE_NAME = "manifest.sig";
const CHAIN_NAME = "events_chain.json";
const CHAIN_ENCODING = "length-prefixed-utf8-v1";
const EVENT_CSV_HEADER = ["id", "t_ms", "kind", "level", "detail", "parent1", "parent2", "peak_g", "peak_ms"];
const CORE_MANIFEST_FILES = new Set([
  "trip.sqlite", "samples.csv", "events.csv", CHAIN_NAME,
  "report.md", "report.html", "timeline.png",
]);
export const MAX_ARCHIVE_BYTES = 128 * 1024 * 1024;
export const MAX_ZIP_ENTRIES = 64;
export const MAX_MEMBER_UNCOMPRESSED = 128 * 1024 * 1024;
export const MAX_TOTAL_UNCOMPRESSED = 256 * 1024 * 1024;
const MAX_COMPRESSION_RATIO = 200;
const RATIO_CHECK_THRESHOLD = 1024 * 1024;
const REPORT_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline';";
export const BOUNDARY_NOTICE =
  "结案签名仅证明签名后的文件完整性与事件链连续性，不能证明原始传感器测量正确或签名前未被改写。";

const UTF8_DEC = new TextDecoder("utf-8", { fatal: true });
const UTF8_ENC = new TextEncoder();
const HEX_64_RE = /^[0-9a-fA-F]{64}$/;
const isPlainObject = (v) => Boolean(v) && typeof v === "object" && !Array.isArray(v);

function concatBytes(parts) {
  let total = 0;
  for (const p of parts) total += p.length;
  const out = new Uint8Array(total);
  let off = 0;
  for (const p of parts) {
    out.set(p, off);
    off += p.length;
  }
  return out;
}

function lp(text) {
  const body = UTF8_ENC.encode(text);
  const head = UTF8_ENC.encode(`${body.length}:`);
  const tail = new Uint8Array([0x7c]); // '|'
  return concatBytes([head, body, tail]);
}

function eventChainGenesis(tripId) {
  return sha256Hex(concatBytes([UTF8_ENC.encode("BLACKBOX-CHAIN-V1|GENESIS|"), lp(tripId)]));
}

function eventChainEmptyTail(tripId) {
  return sha256Hex(concatBytes([UTF8_ENC.encode("BLACKBOX-CHAIN-V1|EMPTY|"), lp(tripId)]));
}

export function parseCsv(text) {
  const clean = text.startsWith("\ufeff") ? text.slice(1) : text;
  const rows = [];
  let row = [];
  let field = "";
  let inQuotes = false;
  for (let i = 0; i < clean.length; i++) {
    const ch = clean[i];
    if (inQuotes) {
      if (ch === "\"") {
        if (clean[i + 1] === "\"") {
          field += "\"";
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === "\"") {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\r") {
      if (clean[i + 1] === "\n") i++;
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else if (ch === "\n") {
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else {
      field += ch;
    }
  }
  if (inQuotes) throw new Error("CSV 引号未闭合");
  if (field.length > 0 || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

export function rebuildEventChain(tripId, csvBytes) {
  const text = UTF8_DEC.decode(csvBytes);
  const rows = parseCsv(text);
  if (!rows.length) throw new Error("events.csv 缺少表头");
  const header = rows[0];
  if (header.length !== EVENT_CSV_HEADER.length || header.some((h, i) => h !== EVENT_CSV_HEADER[i])) {
    throw new Error("events.csv 表头不符");
  }
  const genesis = eventChainGenesis(tripId);
  let prevHash = genesis;
  let prevId = null;
  const entries = [];
  for (let i = 1; i < rows.length; i++) {
    const r = rows[i];
    if (r.length !== EVENT_CSV_HEADER.length) {
      throw new Error(`events.csv 第 ${i} 行列数无效`);
    }
    if (!/^-?\d+$/.test(r[0]) || !/^-?\d+$/.test(r[1])) {
      throw new Error(`events.csv 第 ${i} 行编号或时间戳不是整数`);
    }
    const id = Number(r[0]);
    const tMs = Number(r[1]);
    if (prevId !== null && id <= prevId) {
      throw new Error(`事件编号未严格递增：${prevId} -> ${id}`);
    }
    prevId = id;
    const seq = i - 1;
    const parts = [UTF8_ENC.encode("BLACKBOX-CHAIN-V1|NODE|"), lp(prevHash), lp(String(seq))];
    for (const cell of r) parts.push(lp(cell));
    const hash = sha256Hex(concatBytes(parts));
    entries.push({ seq, id, t_ms: tMs, kind: r[2], prev_hash: prevHash, hash });
    prevHash = hash;
  }
  const chainTail = entries.length ? entries[entries.length - 1].hash : eventChainEmptyTail(tripId);
  return {
    genesis_hash: genesis,
    count: entries.length,
    chain_tail: chainTail,
    entries,
  };
}

async function inflateRaw(compressed, maxBytes) {
  if (typeof DecompressionStream !== "function") {
    throw new Error("当前浏览器不支持 DecompressionStream，无法离线解压 DEFLATE 成员");
  }
  const ds = new DecompressionStream("deflate-raw");
  const writer = ds.writable.getWriter();
  const writeDone = writer.write(compressed).then(() => writer.close()).catch(() => {});
  const reader = ds.readable.getReader();
  const chunks = [];
  let total = 0;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    total += value.length;
    if (total > maxBytes) {
      try { await reader.cancel(); } catch {}
      throw new Error("ZIP 成员解压体积超过安全上限（疑似压缩炸弹）");
    }
    chunks.push(value);
  }
  await writeDone;
  return concatBytes(chunks);
}

function readU64Number(view, off, label = "ZIP64 字段") {
  if (off < 0 || off + 8 > view.byteLength) {
    throw new Error(`${label}越界`);
  }
  const lo = view.getUint32(off, true);
  const hi = view.getUint32(off + 4, true);
  if (hi > 0x1fffff) {
    throw new Error(`${label}超出安全整数范围`);
  }
  const value = hi * 0x100000000 + lo;
  if (!Number.isSafeInteger(value) || value < 0) {
    throw new Error(`${label}超出安全整数范围`);
  }
  return value;
}

function checkRange(start, len, limit, label) {
  if (
    !Number.isSafeInteger(start) || !Number.isSafeInteger(len)
    || start < 0 || len < 0 || start > limit || len > limit - start
  ) {
    throw new Error(`${label}越界`);
  }
}

export async function parseZip(buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (bytes.length > MAX_ARCHIVE_BYTES) {
    throw new Error(`证据 ZIP 体积超过安全上限（${MAX_ARCHIVE_BYTES} 字节）`);
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (bytes.length < 22) throw new Error("文件过小，不是有效的 ZIP 归档");

  const minEocd = Math.max(0, bytes.length - 65557);
  let eocdOff = -1;
  for (let i = bytes.length - 22; i >= minEocd; i--) {
    if (view.getUint32(i, true) === 0x06054b50) {
      const commentLen = view.getUint16(i + 20, true);
      if (i + 22 + commentLen === bytes.length) {
        eocdOff = i;
        break;
      }
    }
  }
  if (eocdOff < 0) throw new Error("未找到 ZIP 结束目录记录（EOCD）");

  let entryCount = view.getUint16(eocdOff + 10, true);
  let cdSize = view.getUint32(eocdOff + 12, true);
  let cdOffset = view.getUint32(eocdOff + 16, true);
  let cdLimit = eocdOff;

  // 兼容 ZIP64 EOCD Locator (0x07064b50)
  if (eocdOff >= 20 && view.getUint32(eocdOff - 20, true) === 0x07064b50) {
    const z64Off = readU64Number(view, eocdOff - 12, "ZIP64 EOCD 偏移");
    checkRange(z64Off, 56, eocdOff - 20, "ZIP64 EOCD");
    if (view.getUint32(z64Off, true) !== 0x06064b50) {
      throw new Error("ZIP64 EOCD 签名无效");
    }
    entryCount = readU64Number(view, z64Off + 32, "ZIP64 成员数");
    cdSize = readU64Number(view, z64Off + 40, "ZIP64 中央目录大小");
    cdOffset = readU64Number(view, z64Off + 48, "ZIP64 中央目录偏移");
    cdLimit = z64Off;
  }
  if (entryCount > MAX_ZIP_ENTRIES) {
    throw new Error(`ZIP 成员数超过安全上限（${MAX_ZIP_ENTRIES}）`);
  }
  checkRange(cdOffset, cdSize, cdLimit, "ZIP 中央目录");
  const cdEnd = cdOffset + cdSize;

  // 第一遍先完整扫描并校验 Central Directory 元数据与资源上限
  const descriptors = [];
  const seenNames = new Set();
  let declaredTotal = 0;
  let pos = cdOffset;
  for (let idx = 0; idx < entryCount; idx++) {
    checkRange(pos, 46, cdEnd, "ZIP 中央目录记录");
    if (view.getUint32(pos, true) !== 0x02014b50) {
      throw new Error("ZIP 中央目录记录损坏");
    }
    const flags = view.getUint16(pos + 8, true);
    const method = view.getUint16(pos + 10, true);
    const expectedCrc = view.getUint32(pos + 16, true);
    let compSize = view.getUint32(pos + 20, true);
    let uncompSize = view.getUint32(pos + 24, true);
    const nameLen = view.getUint16(pos + 28, true);
    const extraLen = view.getUint16(pos + 30, true);
    const commentLen = view.getUint16(pos + 32, true);
    let localOff = view.getUint32(pos + 42, true);

    checkRange(pos + 46, nameLen, cdEnd, "ZIP 成员名");
    const name = UTF8_DEC.decode(bytes.subarray(pos + 46, pos + 46 + nameLen));
    const extraStart = pos + 46 + nameLen;
    checkRange(extraStart, extraLen, cdEnd, "ZIP 扩展字段");
    const extraEnd = extraStart + extraLen;
    checkRange(extraEnd, commentLen, cdEnd, "ZIP 成员注释");
    pos = extraEnd + commentLen;

    // 处理 ZIP64 extra field (0x0001)
    let ep = extraStart;
    let hasZ64Uncomp = uncompSize !== 0xffffffff;
    let hasZ64Comp = compSize !== 0xffffffff;
    let hasZ64Off = localOff !== 0xffffffff;
    while (ep + 4 <= extraEnd) {
      const tag = view.getUint16(ep, true);
      const sz = view.getUint16(ep + 2, true);
      checkRange(ep + 4, sz, extraEnd, "ZIP 扩展子块");
      const fieldEnd = ep + 4 + sz;
      if (tag === 0x0001) {
        let p64 = ep + 4;
        if (!hasZ64Uncomp) {
          if (p64 + 8 > fieldEnd) throw new Error("ZIP64 解压大小字段截断");
          uncompSize = readU64Number(view, p64, "ZIP64 解压大小");
          p64 += 8;
          hasZ64Uncomp = true;
        }
        if (!hasZ64Comp) {
          if (p64 + 8 > fieldEnd) throw new Error("ZIP64 压缩大小字段截断");
          compSize = readU64Number(view, p64, "ZIP64 压缩大小");
          p64 += 8;
          hasZ64Comp = true;
        }
        if (!hasZ64Off) {
          if (p64 + 8 > fieldEnd) throw new Error("ZIP64 本地偏移字段截断");
          localOff = readU64Number(view, p64, "ZIP64 本地偏移");
          hasZ64Off = true;
        }
      }
      ep = fieldEnd;
    }
    if (!hasZ64Uncomp || !hasZ64Comp || !hasZ64Off) {
      throw new Error(`成员 ${name} 缺少所需的 ZIP64 扩展字段`);
    }

    if (name.startsWith("/") || name.includes("\\") || name.split("/").includes("..")) {
      throw new Error(`ZIP 包含非法成员路径：${name}`);
    }
    if (seenNames.has(name)) {
      throw new Error(`ZIP 包含重复成员路径：${name}`);
    }
    seenNames.add(name);
    if (flags & 0x1) {
      throw new Error(`成员 ${name} 已加密，拒绝验真`);
    }
    if (method !== 0 && method !== 8) {
      throw new Error(`成员 ${name} 使用不支持的压缩方式：${method}`);
    }
    if (compSize > MAX_ARCHIVE_BYTES || uncompSize > MAX_MEMBER_UNCOMPRESSED) {
      throw new Error(`成员 ${name} 声明体积超过安全上限`);
    }
    if (uncompSize > RATIO_CHECK_THRESHOLD && uncompSize > Math.max(compSize, 1) * MAX_COMPRESSION_RATIO) {
      throw new Error(`成员 ${name} 压缩比异常（疑似压缩炸弹）`);
    }
    if (!Number.isSafeInteger(declaredTotal + uncompSize) || declaredTotal + uncompSize > MAX_TOTAL_UNCOMPRESSED) {
      throw new Error("ZIP 累计解压体积超过安全上限（疑似压缩炸弹）");
    }
    declaredTotal += uncompSize;
    descriptors.push({ name, method, expectedCrc, compSize, uncompSize, localOff });
  }

  // 第二遍在受限总预算内逐个解压并核对长度与 CRC-32
  const entries = new Map();
  let actualTotal = 0;
  for (const d of descriptors) {
    checkRange(d.localOff, 30, cdOffset, `成员 ${d.name} 本地文件头`);
    if (view.getUint32(d.localOff, true) !== 0x04034b50) {
      throw new Error(`成员 ${d.name} 本地文件头损坏`);
    }
    const lNameLen = view.getUint16(d.localOff + 26, true);
    const lExtraLen = view.getUint16(d.localOff + 28, true);
    checkRange(d.localOff + 30, lNameLen + lExtraLen, cdOffset, `成员 ${d.name} 本地头变长区`);
    const dataStart = d.localOff + 30 + lNameLen + lExtraLen;
    checkRange(dataStart, d.compSize, cdOffset, `成员 ${d.name} 数据`);
    const dataEnd = dataStart + d.compSize;

    const budget = Math.min(d.uncompSize, MAX_MEMBER_UNCOMPRESSED, MAX_TOTAL_UNCOMPRESSED - actualTotal);
    const compBytes = bytes.subarray(dataStart, dataEnd);
    const raw = d.method === 0 ? compBytes.slice() : await inflateRaw(compBytes, budget);
    if (raw.length !== d.uncompSize) {
      throw new Error(`成员 ${d.name} 解压长度不符（期望 ${d.uncompSize}，实际 ${raw.length}）`);
    }
    if (crc32(raw) !== d.expectedCrc) {
      throw new Error(`成员 ${d.name} CRC-32 校验失败`);
    }
    actualTotal += raw.length;
    entries.set(d.name, raw);
  }
  return entries;
}

function injectStrictReportCsp(htmlText) {
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="${REPORT_CSP}">`;
  if (/<head[^>]*>/i.test(htmlText)) {
    return htmlText.replace(/<head([^>]*)>/i, `<head$1>${cspMeta}`);
  }
  return `${cspMeta}${htmlText}`;
}

export async function verifyEvidenceZip(buffer, publicKeyText = "") {
  const result = {
    ok: false,
    legacyUnsigned: false,
    tripId: null,
    ruleVersion: null,
    deviceKeyId: null,
    createdUtc: null,
    boundaryNotice: BOUNDARY_NOTICE,
    reportHtml: null,
    signature: { status: "INVALID", ok: false, message: "" },
    members: { status: "INVALID", ok: false, message: "", verifiedCount: 0, items: [], missing: [], modified: [], unexpected: [] },
    eventChain: { status: "INVALID", ok: false, message: "", eventCount: 0, chainTail: null },
  };

  let trustedKey = null;
  if (publicKeyText && publicKeyText.trim()) {
    try {
      trustedKey = parseEd25519PublicKey(publicKeyText);
    } catch (err) {
      result.signature = { status: "INVALID_KEY", ok: false, message: `外部预信任公钥无效：${err.message}` };
      result.members.message = "外部预信任公钥无效，未执行成员完整性校验";
      result.eventChain.message = "外部预信任公钥无效，未执行事件链校验";
      return result;
    }
  }

  let entries;
  try {
    entries = await parseZip(buffer);
  } catch (err) {
    const msg = `ZIP 归档读取或校验失败：${err.message}`;
    result.signature.message = msg;
    result.members.message = msg;
    result.eventChain.message = msg;
    return result;
  }

  const hasManifest = entries.has(MANIFEST_NAME);
  const hasSig = entries.has(SIGNATURE_NAME);

  // 1. 历史无签名包
  if (!hasManifest && !hasSig) {
    result.legacyUnsigned = true;
    result.signature = {
      status: "UNSIGNED_LEGACY",
      ok: false,
      message: "历史无签名证据包：不包含 manifest.json 与设备签名",
    };
    result.members = {
      status: "UNAVAILABLE",
      ok: false,
      message: "历史无签名证据包不包含 SHA-256 成员清单，仅确认 ZIP 结构与 CRC-32 正常",
      verifiedCount: 0,
      items: Array.from(entries.keys()).sort().map((name) => ({
        name, size: entries.get(name).length, sha256: sha256Hex(entries.get(name)), status: "UNLISTED_LEGACY",
      })),
      missing: [], modified: [], unexpected: [],
    };
    result.eventChain = {
      status: "UNAVAILABLE",
      ok: false,
      message: "历史无签名证据包不包含事件哈希链",
      eventCount: 0,
      chainTail: null,
    };
    return result;
  }

  if (!hasManifest || !hasSig) {
    const absent = !hasManifest ? MANIFEST_NAME : SIGNATURE_NAME;
    result.signature = { status: "INVALID", ok: false, message: `签名元数据缺件：缺少 ${absent}` };
    if (!hasManifest) {
      result.members.message = `缺少 ${MANIFEST_NAME}`;
      result.eventChain.message = `缺少 ${MANIFEST_NAME}`;
      return result;
    }
  }

  const manifestBytes = entries.get(MANIFEST_NAME);
  let manifest;
  try {
    manifest = JSON.parse(UTF8_DEC.decode(manifestBytes));
    if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) {
      throw new Error("manifest.json 顶层必须为对象");
    }
  } catch (err) {
    const msg = `manifest.json 解析失败：${err.message}`;
    result.signature.message = msg;
    result.members.message = msg;
    result.eventChain.message = msg;
    return result;
  }

  result.tripId = typeof manifest.trip_id === "string" ? manifest.trip_id : null;
  result.ruleVersion = manifest.rule_version || null;
  result.deviceKeyId = manifest.device_key_id || null;
  result.createdUtc = manifest.created_utc || null;

  // 2. 独立校验 Ed25519 设备签名（严格使用外部预信任公钥，覆盖 manifest.json 确切字节）
  if (hasSig) {
    try {
      const sigDoc = JSON.parse(UTF8_DEC.decode(entries.get(SIGNATURE_NAME)));
      if (!isPlainObject(sigDoc) || sigDoc.algorithm !== "Ed25519") {
        throw new Error("manifest.sig 格式或算法无效");
      }
      const sigKeyId = sigDoc.key_id;
      const sigB64 = sigDoc.signature_b64;
      const sigManifestSha = sigDoc.manifest_sha256;
      if (typeof sigKeyId !== "string" || typeof sigB64 !== "string") {
        throw new Error("manifest.sig 缺少关键字段");
      }
      if (typeof sigManifestSha !== "string" || !HEX_64_RE.test(sigManifestSha)) {
        throw new Error("manifest.sig 缺少有效的 64 位十六进制 manifest_sha256");
      }
      const actualManifestSha = sha256Hex(manifestBytes);
      if (sigManifestSha.toLowerCase() !== actualManifestSha) {
        result.signature = {
          status: "INVALID", ok: false,
          message: "manifest.json 摘要与 manifest.sig 不一致，清单已被篡改",
        };
      } else if (manifest.device_key_id !== sigKeyId) {
        result.signature = {
          status: "INVALID", ok: false,
          message: "manifest.json 与 manifest.sig 的 device_key_id 不一致",
        };
      } else if (!trustedKey) {
        result.signature = {
          status: "KEY_REQUIRED", ok: false,
          message: `请提供包外预信任公钥以验证设备签名（包内声明 key_id=${sigKeyId}）`,
        };
      } else {
        const sigRaw = decodeBase64(sigB64);
        if (sigRaw.length !== 64) throw new Error("Ed25519 签名长度不是 64 字节");
        if (trustedKey.keyId !== sigKeyId) {
          result.signature = {
            status: "KEY_MISMATCH", ok: false,
            message: `外部信任公钥（${trustedKey.keyId}）与证据包声明密钥（${sigKeyId}）不匹配`,
          };
        } else if (verifyEd25519(trustedKey.raw, manifestBytes, sigRaw)) {
          result.signature = {
            status: "VALID", ok: true,
            message: `Ed25519 设备签名有效（key_id=${sigKeyId}）`,
          };
        } else {
          result.signature = {
            status: "INVALID", ok: false,
            message: "Ed25519 签名验证失败：清单或签名已被篡改",
          };
        }
      }
    } catch (err) {
      result.signature = { status: "INVALID", ok: false, message: `manifest.sig 无效：${err.message}` };
    }
  }

  // 3. 独立校验 SHA-256 成员清单
  if (!Array.isArray(manifest.files) || !manifest.files.length) {
    result.members.message = "manifest.json 缺少有效的 files 列表";
  } else {
    const seen = new Set();
    const missing = [];
    const modified = [];
    const items = [];
    let verifiedCount = 0;
    let structError = null;

    for (const item of manifest.files) {
      if (!isPlainObject(item)) {
        structError = "manifest.files 包含非对象条目";
        break;
      }
      const { name, size, sha256 } = item;
      if (typeof name !== "string" || !name || name === MANIFEST_NAME || name === SIGNATURE_NAME
          || !Number.isInteger(size) || size < 0 || typeof sha256 !== "string" || !HEX_64_RE.test(sha256)) {
        structError = `manifest.files 条目格式无效：${String(name)}`;
        break;
      }
      if (seen.has(name)) {
        structError = `manifest.files 包含重复成员：${name}`;
        break;
      }
      seen.add(name);
      if (!entries.has(name)) {
        missing.push(name);
        items.push({ name, size, sha256, status: "MISSING" });
        continue;
      }
      const data = entries.get(name);
      const actualSha = sha256Hex(data);
      if (data.length !== size || actualSha !== sha256.toLowerCase()) {
        modified.push({ name, expectedSize: size, actualSize: data.length, expectedSha: sha256, actualSha });
        items.push({ name, size: data.length, sha256: actualSha, status: "MODIFIED" });
      } else {
        verifiedCount++;
        items.push({ name, size: data.length, sha256: actualSha, status: "OK" });
      }
    }

    const missingCore = Array.from(CORE_MANIFEST_FILES).filter((c) => !seen.has(c)).sort();
    const unexpected = Array.from(entries.keys())
      .filter((n) => !seen.has(n) && n !== MANIFEST_NAME && n !== SIGNATURE_NAME)
      .sort();
    for (const u of unexpected) {
      items.push({ name: u, size: entries.get(u).length, sha256: sha256Hex(entries.get(u)), status: "UNEXPECTED" });
    }

    if (structError) {
      result.members = { status: "INVALID", ok: false, message: structError, verifiedCount, items, missing, modified, unexpected };
    } else if (missingCore.length) {
      result.members = {
        status: "INVALID", ok: false,
        message: `manifest.json 缺少核心必选成员：${missingCore.join(", ")}`,
        verifiedCount, items, missing: Array.from(new Set([...missing, ...missingCore])).sort(), modified, unexpected,
      };
    } else if (missing.length || modified.length || unexpected.length) {
      const reasons = [];
      if (missing.length) reasons.push(`缺件 ${missing.length} 项`);
      if (modified.length) reasons.push(`摘要/长度不符 ${modified.length} 项`);
      if (unexpected.length) reasons.push(`未登记多余文件 ${unexpected.length} 项`);
      result.members = {
        status: "INVALID", ok: false,
        message: `成员完整性校验失败：${reasons.join("，")}`,
        verifiedCount, items, missing, modified, unexpected,
      };
    } else {
      result.members = {
        status: "VALID", ok: true,
        message: `全部 ${verifiedCount} 个成员的长度与 SHA-256 摘要一致`,
        verifiedCount, items, missing: [], modified: [], unexpected: [],
      };
    }
  }

  // 4. 独立校验事件哈希链连续性
  const chainFile = manifest.chain_file;
  if (!result.tripId) {
    result.eventChain.message = "manifest.json 缺少有效的 trip_id";
  } else if (typeof chainFile !== "string" || !chainFile.trim()) {
    result.eventChain.message = "manifest.json 缺少有效的 chain_file";
  } else if (!entries.has(chainFile) || !entries.has("events.csv")) {
    const absent = [chainFile, "events.csv"].filter((n) => !entries.has(n));
    result.eventChain.message = `事件链校验缺件：${absent.join(", ")}`;
  } else {
    try {
      const chainDoc = JSON.parse(UTF8_DEC.decode(entries.get(chainFile)));
      if (!isPlainObject(chainDoc)) {
        throw new Error("events_chain.json 顶层必须为对象");
      }
      const rebuilt = rebuildEventChain(result.tripId, entries.get("events.csv"));
      const errs = [];
      if (chainDoc.trip_id !== result.tripId) errs.push("events_chain.json 的 trip_id 与清单不一致");
      if (chainDoc.encoding !== CHAIN_ENCODING) errs.push("events_chain.json 编码规范不符");
      if (chainDoc.genesis_hash !== rebuilt.genesis_hash) errs.push("事件链起始锚点 genesis_hash 不一致");
      if (chainDoc.count !== rebuilt.count || manifest.event_count !== rebuilt.count) {
        errs.push(`事件数量不一致（CSV=${rebuilt.count}，链=${chainDoc.count}，清单=${manifest.event_count}）`);
      }
      if (chainDoc.chain_tail !== rebuilt.chain_tail || manifest.event_chain_tail !== rebuilt.chain_tail) {
        errs.push("事件链尾摘要（chain_tail）与重算结果或清单不一致");
      }
      if (!Array.isArray(chainDoc.entries) || chainDoc.entries.length !== rebuilt.entries.length) {
        errs.push("events_chain.json 条目数量与事件行不匹配");
      } else {
        for (let i = 0; i < rebuilt.entries.length; i++) {
          const exp = rebuilt.entries[i];
          const act = chainDoc.entries[i];
          if (!isPlainObject(act) || act.seq !== exp.seq || act.id !== exp.id || act.t_ms !== exp.t_ms
              || act.kind !== exp.kind || act.prev_hash !== exp.prev_hash || act.hash !== exp.hash) {
            errs.push(`第 ${exp.seq} 条事件（id=${exp.id}）哈希链断裂或内容被改写`);
            break;
          }
        }
      }
      if (errs.length) {
        result.eventChain = {
          status: "INVALID", ok: false, message: errs.join("；"),
          eventCount: rebuilt.count, chainTail: rebuilt.chain_tail,
        };
      } else {
        result.eventChain = {
          status: "VALID", ok: true,
          message: `共 ${rebuilt.count} 条有序事件哈希链完整连续（基于 events.csv 与 events_chain.json；同步核对 SQLite 表请使用 CLI）`,
          eventCount: rebuilt.count, chainTail: rebuilt.chain_tail,
        };
      }
    } catch (err) {
      result.eventChain = {
        status: "INVALID", ok: false, message: `事件链解析或重算失败：${err.message}`,
        eventCount: 0, chainTail: null,
      };
    }
  }

  result.ok = Boolean(result.signature.ok && result.members.ok && result.eventChain.ok);
  // 仅当签名、成员完整性与事件链全部通过时才允许预览包内 HTML 报告，并注入离线 CSP 阻断任何外部资源请求
  if (result.ok && entries.has("report.html")) {
    try {
      result.reportHtml = injectStrictReportCsp(UTF8_DEC.decode(entries.get("report.html")));
    } catch {
      result.reportHtml = null;
    }
  }
  return result;
}

// 页面交互挂载（仅在浏览器 DOM 中执行）
if (typeof document !== "undefined" && document.getElementById("zipInput")) {
  const $ = (id) => document.getElementById(id);
  const zipInput = $("zipInput");
  const keyInput = $("keyInput");
  const keyText = $("keyText");
  const runBtn = $("runVerify");
  const overall = $("overall");
  const sigCard = $("cardSig");
  const memCard = $("cardMembers");
  const chainCard = $("cardChain");
  const metaBox = $("metaBox");
  const memberRows = $("memberRows");
  const previewWrap = $("previewWrap");
  const reportFrame = $("reportFrame");
  const fetchPubBtn = $("fetchPubBtn");

  let selectedFile = null;
  let runSeq = 0;
  let keyLoadSeq = 0;
  let keyState = "ready";
  let keyStateMessage = "";

  function setKeyState(nextState, message = "") {
    keyState = nextState;
    keyStateMessage = message;
    runBtn.disabled = nextState === "loading";
  }

  const badgeText = (status) => ({
    VALID: "通过",
    INVALID: "失败",
    KEY_REQUIRED: "缺少外部公钥",
    KEY_MISMATCH: "公钥不匹配",
    INVALID_KEY: "公钥格式无效",
    UNSIGNED_LEGACY: "历史无签名包",
    UNAVAILABLE: "不可用",
    PENDING: "待验真",
  }[status] || status);

  const badgeClass = (status) => {
    if (status === "VALID") return "ok";
    if (status === "UNSIGNED_LEGACY" || status === "KEY_REQUIRED" || status === "UNAVAILABLE" || status === "PENDING") return "warn";
    return "bad";
  };

  function setCard(el, title, section) {
    el.className = `card ${badgeClass(section.status)}`;
    el.querySelector(".card-title").textContent = title;
    el.querySelector(".pill").textContent = badgeText(section.status);
    el.querySelector(".card-msg").textContent = section.message;
  }

  function clearResults(bannerClass, bannerText, detailMsg = "尚未完成当前输入的离线验真") {
    overall.className = `banner ${bannerClass}`;
    overall.textContent = bannerText;
    const pending = { status: "PENDING", message: detailMsg };
    setCard(sigCard, "1. 设备签名状态（包外预信任公钥）", pending);
    setCard(memCard, "2. 成员文件完整性（SHA-256 清单）", pending);
    setCard(chainCard, "3. 事件哈希链连续性（有序重算）", pending);
    metaBox.hidden = true;
    metaBox.textContent = "";
    memberRows.innerHTML = "";
    previewWrap.hidden = true;
    reportFrame.srcdoc = "";
  }

  async function runVerification() {
    if (keyState === "loading") {
      clearResults(
        "warn",
        keyStateMessage || "正在读取外部公钥，请稍候…",
        "外部公钥尚未加载完成，暂不执行验真",
      );
      return;
    }
    if (keyState === "failed") {
      clearResults(
        "bad",
        keyStateMessage || "外部公钥读取失败，请重新导入或粘贴公钥。",
        "公钥读取失败，已禁止使用旧公钥验真",
      );
      return;
    }
    const seq = ++runSeq;
    const file = selectedFile;
    const fileName = file ? file.name : "";
    const fileSize = file ? file.size : 0;
    const keySnapshot = keyText.value;

    if (!file) {
      clearResults("warn", "请先选择本地 evidence.zip 证据包文件。");
      return;
    }
    if (fileSize > MAX_ARCHIVE_BYTES) {
      clearResults(
        "bad",
        `所选文件超过离线验真安全体积上限（${MAX_ARCHIVE_BYTES} 字节），已拒绝读取。`,
        "文件体积超限，未执行解析",
      );
      return;
    }

    clearResults("warn", `正在离线验真 ${fileName}…`, "正在读取并校验当前选择的证据包…");
    let res;
    try {
      const buf = await file.arrayBuffer();
      if (seq !== runSeq) return;
      res = await verifyEvidenceZip(buf, keySnapshot);
      if (seq !== runSeq) return;
    } catch (err) {
      if (seq !== runSeq) return;
      clearResults(
        "bad",
        `读取或验真文件失败（${fileName}）：${err?.message || String(err)}`,
        "文件读取异常，未生成可信验真结论",
      );
      return;
    }

    if (res.ok) {
      overall.className = "banner ok";
      overall.textContent = `验真通过（PASS） · 行程 ${res.tripId || "未知"} · 签名、成员完整性和事件哈希链均验证一致`;
    } else if (res.legacyUnsigned) {
      overall.className = "banner warn";
      overall.textContent = "历史无签名证据包 · 无法验证设备签名与哈希链，请人工核对来源";
    } else {
      overall.className = "banner bad";
      overall.textContent = `验真未通过（FAIL） · 请检查下方签名、成员完整性与事件连续性三项分报告`;
    }

    setCard(sigCard, "1. 设备签名状态（包外预信任公钥）", res.signature);
    setCard(memCard, "2. 成员文件完整性（SHA-256 清单）", res.members);
    setCard(chainCard, "3. 事件哈希链连续性（有序重算）", res.eventChain);

    metaBox.hidden = false;
    metaBox.textContent = [
      `文件：${fileName}（${fileSize} B）`,
      `行程：${res.tripId || "—"}`,
      `规则版本：${res.ruleVersion || "—"}`,
      `设备密钥 ID：${res.deviceKeyId || "—"}`,
      `事件数：${res.eventChain.eventCount}`,
      `链尾：${res.eventChain.chainTail || "—"}`,
    ].join("   |   ");

    memberRows.innerHTML = "";
    for (const item of res.members.items || []) {
      const tr = document.createElement("tr");
      const statusLabel = {
        OK: "一致", MISSING: "缺件", MODIFIED: "篡改/不符", UNEXPECTED: "未登记多余文件", UNLISTED_LEGACY: "历史包未列清单",
      }[item.status] || item.status;
      [item.name, String(item.size), item.sha256, statusLabel].forEach((val, idx) => {
        const td = document.createElement("td");
        td.textContent = val;
        if (idx === 1) td.className = "num mono";
        if (idx === 2) td.className = "mono hash";
        if (idx === 3) td.className = item.status === "OK" ? "st-ok" : (item.status === "UNLISTED_LEGACY" ? "st-warn" : "st-bad");
        tr.appendChild(td);
      });
      memberRows.appendChild(tr);
    }

    if (res.ok && res.reportHtml) {
      previewWrap.hidden = false;
      reportFrame.setAttribute("sandbox", "");
      reportFrame.srcdoc = res.reportHtml;
    } else {
      previewWrap.hidden = true;
      reportFrame.srcdoc = "";
    }
  }

  zipInput.addEventListener("change", () => {
    selectedFile = zipInput.files && zipInput.files[0] ? zipInput.files[0] : null;
    if (selectedFile) {
      if (keyState === "loading") {
        clearResults(
          "warn",
          keyStateMessage || "正在读取外部公钥，加载完成后将自动验真…",
          "外部公钥尚未加载完成，暂不执行验真",
        );
        return;
      }
      runVerification();
    } else {
      runSeq++;
      clearResults("warn", "已清空证据包选择，请重新选择本地 evidence.zip 文件。");
    }
  });

  keyInput.addEventListener("change", async () => {
    const f = keyInput.files && keyInput.files[0];
    if (!f) return;
    const kseq = ++keyLoadSeq;
    runSeq++;
    keyText.value = "";
    setKeyState("loading", "正在读取外部公钥文件…");
    clearResults("warn", "正在读取外部公钥文件…", "外部公钥读取中，旧公钥已失效");
    try {
      const text = (await f.text()).trim();
      if (kseq !== keyLoadSeq) return;
      keyText.value = text;
      setKeyState("ready");
      if (selectedFile) runVerification();
      else clearResults("warn", "已载入外部公钥，请选择本地 evidence.zip 文件开始验真。");
    } catch (err) {
      if (kseq !== keyLoadSeq) return;
      runSeq++;
      keyText.value = "";
      const msg = `读取公钥文件失败：${err?.message || String(err)}`;
      setKeyState("failed", msg);
      clearResults("bad", msg, "公钥文件读取异常，已禁止回退使用旧公钥");
    }
  });

  keyText.addEventListener("input", () => {
    keyLoadSeq++;
    runSeq++;
    setKeyState("ready");
    clearResults("warn", "外部公钥已变更，请点击“执行本地离线验真”重新验真。");
  });

  runBtn.addEventListener("click", runVerification);

  // 可选辅助：若从本机已登录服务打开，可手动拉取当前设备公钥供参考（验真仍完全在本地完成）
  if (fetchPubBtn) {
    fetchPubBtn.addEventListener("click", async () => {
      const kseq = ++keyLoadSeq;
      runSeq++;
      keyText.value = "";
      setKeyState("loading", "正在读取本机服务公钥…");
      clearResults("warn", "正在读取本机服务公钥…", "本机服务公钥读取中，旧公钥已失效");
      try {
        const resp = await fetch("/api/device/public-key", { credentials: "same-origin" });
        if (kseq !== keyLoadSeq) return;
        if (!resp.ok) {
          runSeq++;
          keyText.value = "";
          const msg = "未能读取本机服务公钥（请先登录或直接粘贴/导入离线保存的 .pub 文件）。";
          setKeyState("failed", msg);
          clearResults("bad", msg, "本机服务公钥读取失败，已禁止回退使用旧公钥");
          return;
        }
        const data = await resp.json();
        if (kseq !== keyLoadSeq) return;
        const pem = (data && typeof data.public_key_pem === "string") ? data.public_key_pem.trim() : "";
        if (!pem) {
          runSeq++;
          keyText.value = "";
          const msg = "本机服务未返回有效公钥，请直接粘贴或导入离线保存的 .pub 文件。";
          setKeyState("failed", msg);
          clearResults("bad", msg, "本机服务公钥为空，已禁止回退使用旧公钥");
          return;
        }
        keyText.value = pem;
        setKeyState("ready");
        if (selectedFile) runVerification();
        else clearResults("warn", "已载入本机服务公钥，请选择本地 evidence.zip 文件开始验真。");
      } catch {
        if (kseq !== keyLoadSeq) return;
        runSeq++;
        keyText.value = "";
        const msg = "当前处于离线状态，未能读取本机服务公钥，请直接粘贴或导入离线保存的 .pub 文件。";
        setKeyState("failed", msg);
        clearResults("bad", msg, "离线拉取服务公钥失败，已禁止回退使用旧公钥");
      }
    });
  }
}
