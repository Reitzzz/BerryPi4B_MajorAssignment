# Agent Note: 钉钉卡片与网页共用采集端审批裁决，消息按身份绑定与边沿触发

Status: implemented

## Problem

将签收审批和异常摘要扩展到钉钉后，若在消息服务侧单独保存审批状态或信任回调自报身份，会出现网页与钉钉并发放行两个许可、错人越权审批、回调重放重复放行、失联期间每轮心跳刷屏以及实验噪声进入正式群聊的问题。

## Decision

自 2026-12-18 起，[钉钉桥接模块](../../../../blackbox/dingtalk.py)与[Web 服务](../../../../blackbox/web.py)遵循以下约束：

- **统一审批权威**：钉钉个人互动卡片回调（`/api/dingtalk/callback`）不自行发放许可，而是经云端 `relay_approval`（或本地 `collector.submit`）与网页 `/api/control/{action}` 共用采集端 `TripMonitor` 的单帧串行裁决；任何并发竞争下只有一条决定生效。
- **平台验签、防重放与预绑定**：回调与查询指令（`/api/dingtalk/query`）均先以原始请求体字节核验毫秒级时间戳（±300 s）与绑定请求体 SHA-256 的 HMAC-SHA256 签名，验签通过后再解析 JSON（防止未认证大/深 JSON 消耗资源），并通过落盘 `dingtalk_callbacks` 表按 `callback_id` 去重（TTL 600 s，按 `>=` / `<` 边界并与签名验证共用同一 `now_ms` 时钟基准）；静态参数、身份绑定、动作令牌、行程归属与风险确认校验均在原子消费 `callback_id` 之前完成，避免参数缺漏或元数据瞬时不可读导致原回调被误拦截，一旦进入业务审批执行则保留去重记录不再删除；云端 `EXPIRED`、设备失联、存储异常与结果未知统一映射为 HTTP 503 `UNAVAILABLE` 且不回显原始内部异常。服务端在发送卡片时动态签发绑定操作人与参数的 `action_token`（不将密钥或令牌落盘），回调强制校验该令牌不可缺失或跨人复用。用户身份仅通过离线预配置的 `user_bindings` 映射解析，审批严格校验为本趟指定收货人且在存在风险时要求布尔值 `risk_acknowledged is True`；查询指令校验输入类型并按 `can_read_trip` 过滤，访客与未绑定用户一律拒绝。配置 `base_url` 与各 Webhook URL 均采用 `urlsplit` 严格校验（生产环境 `base_url` 强制 `https://`、仅允许回环主机使用 `http://`，禁止内嵌凭据、控制字符及 `base_url` 携带 query/fragment，校验报错不回显原 URL）。出站自定义机器人遵循钉钉官方 `timestamp\nsecret` 加签规范，入站桥接接口绑定请求体摘要防重放改写；接入真实钉钉企业应用时，由平台事件订阅回调适配层核验钉钉原始签名后转入本接口。
- **独立持久化 Outbox、发送前复核、坏行隔离与按需唤醒**：正式业务通知（`trip_started`、`trip_ended`、`WARN`/`HIGH` 告警、审批结果事件与 `SIGN_REQUEST` 个人卡片）经 `dingtalk_state.sqlite`（WAL 模式）中的独立 `dingtalk_outbox` 表按稳定 `message_id` 去重持久化；未配置对应渠道 Webhook 时不写入记录，入队时仅保存归一化 Webhook URL（不含加签 `secret`）的不可逆 SHA-256 指纹 `target_fingerprint`，绝不在库中保存密钥或明文 Webhook URL（`last_error` 自动脱敏）。后台投递线程将单次查待发、过期处理与计算下一次唤醒时间合并在一次读库内，空载时最长阻塞等待 30 s 且不发起写事务，由新入队/`flush`/`close` 立即唤醒；坏行（缺字段或未知 `kind` 导致渲染异常）被隔离置为 `CANCELLED` 而不阻塞后续消息，外层循环兜底防止瞬时数据库异常杀死后台线程，并按固定周期在运行期清理超期终态记录。先做 3 次快重试，耗尽后转入 `RETRY_WAIT` 指数退避而不阻塞其他消息；重启时仅恢复本表未完成/遗留 `SENDING` 记录并限速补发、清理过期条目，绝不扫描历史行程集中补发。**每一次实际网络发送前**（包含 3 次快速重试的每次尝试）均重新检查 TTL、目标指纹（换群/换机器人取消旧积压，同群仅轮换加签 `secret` 允许继续补发）、行程状态、申请时刻、收货人绑定与最新 `risk_ms`，并按最新状态重新渲染与签发 `action_token`；`SIGN_REQUEST` 卡片非 `RUNNING`/过期/被覆盖/绑定或归属变更/行程缺失均立即 `CANCELLED`，`trip_started` 在行程已终态时自动取消。设备在离线状态沿用内存 `epoch` 状态机按实时心跳判断，不落 Outbox。群聊摘要与卡片链接仅携带 `?trip=<id>&event=<id>`（前端以 `URLSearchParams` 严格解析），不包含免登凭据，未登录打开时弹出登录框，认证后再按行程归属跳转（云端先事件后采样及多批采样补传时直接展示行程信息或事件详情并在关联帧到达后自动启用定位，终态永久缺帧则停止轮询）。隔离实验通知默认关闭且实验 `SIGN_REQUEST` 不发个人卡片，显式启用时仅进入独立内存 `test_webhook`。

## Alternatives considered

- 在云端为钉钉单独加一层本地锁并直接标记许可状态，可减少一次边云往返，但会与树莓派本地局域网审批产生脑裂，因此坚持全部审批最终落到采集端单点裁决。
- 在群聊链接中嵌入一次性免登令牌能省去登录步骤，但群内所有成员均可转发点击导致越权下载，因此改为纯路由参数加常规会话鉴权。
- 将通知队列直接耦合进 `CloudStore` 行程事务可消除事件提交与 Outbox 落盘间的短暂崩溃丢消息窗口，但会让云端副本存储与特定消息平台强耦合；当前坚持由 `DingTalkBridge` 独立持有 `dingtalk_outbox`，通过稳定 `message_id` 支持桥接端幂等去重，并明确记录进程在入库前或投递确认前崩溃的边界。

## Consequences

[钉钉联调回归](../../../../tests/test_dingtalk.py)与[浏览器深链接回归](../../../../tests/browser_web.py)已在本机回环覆盖并发竞争审批、请求体绑定签名与 `action_token` 防篡改、重放与自定义时钟对齐、静态校验不误消费 `callback_id`、`EXPIRED` 映射 503、非布尔 `risk_acknowledged`、畸形输入、持久化 Outbox 跨重启/遗留 `SENDING` 恢复与退避非阻塞投递、未配置渠道不落表、离线终态过滤僵尸卡片、快速重试逐次复核取消与刷新 `risk_ms`/重签 `action_token`、Webhook 目标指纹换群隔离与同群密钥轮换及旧库迁移、设备失联/恢复单次通知、查询权限隔离、深链接认证跳转（含云端无采样态、两批采样补传持续恢复与终态永久缺帧停轮询）与实验通知隔离。边界上，独立 Outbox 在 `CloudStore` 提交后、写入 `dingtalk_outbox` 前崩溃仍存在短暂丢消息窗口，外部接口已收但本地未确认前崩溃可能重投。当前实现采用可替换发送器与桥接 JSON 协议，配置模板位于 `config/dingtalk.example.json`（不含真实 Webhook 或密钥）；真实钉钉企业应用 OAuth/卡片模板字段适配、公网回调穿透与实体手机端卡片交互留待外部账号授权后现场验收。
