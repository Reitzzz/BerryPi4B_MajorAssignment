# 公网云端副本与边端续传部署模板

本目录仅提供不含真实域名、账号与密钥的配置模板。实际部署、TLS 域名解析、防火墙与系统服务变更须经用户明确授权后在目标 VPS 与树莓派上执行。

## 职责边界

- **树莓派（边端权威）**：负责传感器采集、事件判定、现场发运与结案、本地审批与落盘；断网期间继续完整运行并可在局域网本地签收。
- **VPS（云端副本）**：仅监听本机 `127.0.0.1:8503`，经独立 HTTPS 子域名反代暴露；保存按设备行程时间排序的可追溯副本、拒绝现场发运/控制命令、在设备在线时转交收货人审批，设备失联超过 `--online-timeout` 后立即拒绝远程审批但保留历史只读查阅。
- **凭据隔离**：`accounts.json` 在云端独立初始化（`python -m blackbox.accounts --data-dir /var/lib/blackbox-cloud`）；边云通道使用独立 HMAC-SHA256 共享密钥 `BLACKBOX_EDGE_SECRET`（权限 `0600`），用户密码、会话 Cookie 与设备签名私钥绝不跨边云同步。云端 `/api/device/public-key` 读取预置公钥 `/var/lib/blackbox-cloud/keys/device_ed25519.pub`；边端生成密钥后只通过受信离线介质或 SSH 复制该 `.pub`（公钥）文件，绝不复制 `device_ed25519.key` 私钥，复制后核对公钥 `key_id` 与边端及离线验真包一致。

## 启动命令参考

1. **云端初始化与运行**（VPS）：
   ```bash
   python3 -m blackbox.accounts --data-dir /var/lib/blackbox-cloud
   # 将 >=32 字符随机密钥写入 /etc/blackbox/cloud.env (chmod 600)
   # 如启用钉钉，参照 config/dingtalk.example.json 填写 /etc/blackbox/dingtalk.json (chmod 600) 并追加 --dingtalk-config
   # 参考 deploy/blackbox-cloud.service.example 与 deploy/Caddyfile.example 启动服务
   ```
2. **边端续传运行**（树莓派 4B，与采集进程同用户）：
   ```bash
   # 将同一密钥写入 /etc/blackbox/edge-sync.env (chmod 600)
   # 复制 deploy/blackbox-edge-sync.service.example 后，将其中的 User/Group 与 /opt/blackbox 替换为本机实际采集用户和目录再启动
   ```

## 公网与实机验收清单（待外部环境执行）

1. 验证独立 HTTPS 子域名 TLS 证书、HSTS 与 `Secure` 会话 Cookie 生效。
2. 断开树莓派外网：确认树莓派局域网持续记录且本地审批生效；确认公网页面标明设备失联并拒绝远程审批（HTTP 503）。
3. 恢复外网：确认未补发过期远程审批，原始帧、峰值修订与 `evidence.zip` 断点续传完整收敛且 SHA-256 一致。
4. 使用访客账号与匿名浏览器抽检公网：确认仅可访问预置公开样例，无法枚举或下载正式行程。
5. 公钥交接：将边端 `data/keys/device_ed25519.pub` 复制到云端 `/var/lib/blackbox-cloud/keys/device_ed25519.pub` 后重启/由受控账号请求 `/api/device/public-key`，确认返回的公钥与边端 `key_id` 一致；检查云端目录仅有 `.pub` 而无 `.key` 私钥，并用该公钥离线验真一件云端已同步的归档。
