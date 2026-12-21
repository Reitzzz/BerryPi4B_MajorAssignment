# Agent Note: 证据包采用长度前缀事件哈希链、SHA-256 清单与本地 Ed25519 签名，浏览器纯本地离线验真

Status: implemented

## Problem

既有 `evidence.zip` 仅包含原始文件与 ZIP CRC-32，收货人拿到归档后无法独立证实压缩包是否缺件、是否改写过事件或采样行、是否出自指定采集设备，也缺少无需 Markdown 渲染器即可离线阅读且显式标注监测盲区的报告。若仅在服务器端验真或信任压缩包内自带公钥，则在断网或攻击者重签整个包时无法形成有效保障。

## Decision

自 2026-12-18 起，[证据归档](../../../../blackbox/evidence.py)、[存储归档](../../../../blackbox/storage.py)、[签名与验真模块](../../../../blackbox/verify.py)及[浏览器离线验真页](../../../../blackbox/static/verify.html)遵循以下约定：

- **本地 Ed25519 私钥隔离与只读公钥接口**：设备签名私钥仅保存在采集机本地 `data_dir/keys/device_ed25519.key`（POSIX 强制 `0600`，由采集进程启动时通过进程内线程锁 + 文件排他锁原子初始化），正式与实验归档统一复用该设备私钥，绝不写入 `evidence.zip` 也不经边云通道同步；对应公钥以 SPKI PEM 导出至 `device_ed25519.pub` 供包外预信任，`GET /api/device/public-key` 保持严格只读（未初始化返 404 不生钥，损坏返 503）。验真两端均拒绝恒等点与全部 8 个 Ed25519 小阶扭转点公钥或签名点；跨端边界上，Python 端依托 `cryptography` 与 8 个小阶点校验，浏览器端 `crypto_ed25519.js` 额外执行曲线点解压与规范 y 检查，对于非曲线点或非规范 y 公钥两端均保证绝不返回 `PASS`（差异仅在细分失败码 `INVALID_KEY` vs `KEY_MISMATCH`/`INVALID`）。
- **跨语言一致的有序事件哈希链**：[events_chain.json](../../../../blackbox/verify.py) 按 `id` 严格递增顺序对 `events.csv` 每行 9 列字符串采用 `length-prefixed-utf8-v1` 长度前缀 UTF-8 编码串联 SHA-256，并以 `trip_id` 锚定起始哈希和空事件链尾，避免 Python 与 JavaScript 在浮点/JSON 序列化上的格式差异导致跨端验真分歧。
- **清单绑定、ZIP 资源上限与整包签名**：`manifest.json` 绑定 `trip_id`、`rule_version`、`device_key_id`、必填非空字符串 `chain_file`、全部内容成员的字节长度与 64 位 ASCII 十六进制 SHA-256（含自包含 `report.html` 与 `events_chain.json`，输入支持大小写并归一化为小写比对）、事件计数及链尾；`manifest.sig` 对 `manifest.json` 的确切字节做 Ed25519 签名并强制携带有效的 64 位十六进制 `manifest_sha256`（缺失、置空或非 ASCII 即使无外部公钥也报 `INVALID`）。Python 端将不支持的 PEM 公钥算法（`UnsupportedAlgorithm`）在加载边界转为 `ValueError` 返回 `INVALID_KEY`；CLI 与浏览器端均强制执行 ZIP 体积/成员数/解压上限、ZIP64 安全整数（`Number.isSafeInteger`）与区间防越界校验以及压缩比拦截（防压缩炸弹），拒绝加密或重复路径成员；CLI 验真额外交叉核对 `trip.sqlite` 的 `events` 表与 `events.csv`（缺少 `trip.sqlite` 时明确报事件链 `INVALID` 而不宣称已核对 SQLite）。
- **浏览器纯本地断网验真、并发任务隔离与安全报告预览**：`/verify` 使用零外部依赖的纯前端流式受限 ZIP 解析器与 [RFC 8032 Ed25519/SHA 实现](../../../../blackbox/static/crypto_ed25519.js)，在局域网非 HTTPS 或已加载页面的断网环境下无需 `crypto.subtle` 即可离线校验。前端以双递增版本号（`runSeq` 与 `keyLoadSeq`）配合显式公钥加载状态机（`loading`/`ready`/`failed`）隔离所有异步验真与公钥加载任务：选择新公钥文件或点击拉取服务公钥时立即清空旧公钥文本、清除旧 `PASS` 与 `reportFrame` 预览并禁用手动/自动验真；加载失败后进入 `failed` 态并禁止回退旧公钥再次验真；手动输入公钥立即取消挂起的加载任务并恢复 `ready` 态；所有读取异常（含 `DOMException`）均受控兜底，确保展示结果严格对应当前输入。验真强制使用包外预信任公钥，分开报告“设备签名状态”“成员文件完整性”“事件哈希链连续性”，明确识别历史无签名包；仅在三项全部通过时才于 `<iframe sandbox="">` 中注入严格离线 CSP（`default-src 'none'; img-src data:; style-src 'unsafe-inline';`）预览 `report.html`，未通过包禁止渲染。
- **自包含 HTML 报告与验真边界**：`report.html` 内嵌 Base64 行程曲线图与监测盲区明细表，所有动态文本做 HTML 转义，并显式声明：结案签名仅证明签名后的文件完整性与事件链连续性，不能证明原始传感器测量正确或签名前未被改写。

## Alternatives considered

- 直接调用浏览器 `crypto.subtle.verify('Ed25519', ...)` 可省去纯 JS 群运算代码，但在局域网 `http://` 非安全上下文或旧环境中 `crypto.subtle` 不可用，因此内置纯 JS BigInt RFC 8032 验签并与 Python `cryptography` 交叉测试验证比特一致。
- 将公钥一并放入 `manifest.json` 自动验签能省去粘贴公钥步骤，但攻击者可自生成密钥重签篡改包绕过校验，因此强制由验真方提供包外预信任公钥。

## Consequences

[证据验真单元测试](../../../../tests/test_evidence_verify.py)与[浏览器断网回归](../../../../tests/browser_web.py)已覆盖原包、缺件、改行（`events.csv`/`samples.csv`/`trip.sqlite`/多余文件）、替换公钥、签名错误与 `S >= L` 非规范签名拒绝、低阶弱公钥与不支持 PEM 算法（`UnsupportedAlgorithm`）拒绝、缺失/空/非 ASCII `manifest_sha256` 与 `files[].sha256`、非法 `chain_file` 与数组 `chainDoc`、压缩炸弹/路径遍历/重复成员/加密成员/不支持压缩方式/CRC 损坏/超长 CSV 字段拦截、合法与越界 ZIP64、慢/快异步文件与公钥切换并发竞态、新公钥加载延迟/读取失败及拉取服务公钥失败后禁止回退旧公钥输出 `PASS`、手动粘贴取消挂起加载、文件读取 `DOMException` 兜底与立即清旧预览、篡改 `report.html` 注入外部资源禁预览、并发密钥初始化、实验归档密钥一致、空事件链与历史无签名包全部场景，并验证断网期间浏览器零网络上传。本地开发依赖新增 `cryptography>=42,<49`（记录于 `requirements-verify.txt`）。树莓派 4B 实机部署时的密钥备份与收货人预置公钥交接流程留待现场联调确认。
