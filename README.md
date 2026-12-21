# 精密电子仪器运输黑匣子

树莓派 4B 物联网课程项目，用于记录运输中的冲击、持续倾斜、温升、现场签收请求与收货人手机端开盖授权。Linux VM 可运行常驻采集和本地 Web 工作区，使用模拟输入演示一趟运输并导出证据。

硬件模式支持 MPU6050 和 MPU6500。本机型实测为 MPU6500，配合 DS18B20、箱盖开关、按钮、RGB LED 和有源蜂鸣器。箱盖改用 KY-032，开合判定仍待标定。各单件、驱动路径、整机及实体手机的验收状态分别见[验证记录](docs/软件交付验证记录.md)，接线和启动见[硬件说明](docs/硬件软件运行说明.md)。

[第三阶段开发与交付计划](docs/第三阶段开发与交付计划.md)列出正式网页、钉钉审批、公网部署和离线验真的目标与验收条件。以下命令用于现有局域网版本。新行程须先现场申请，指定收货人在 5 分钟内批准或拒绝，存在风险时须先确认。只有发运人与本趟指定收货人可以下载正式证据。请勿将局域网版本直接暴露到公网。

## 本机验证依赖

本机下载的直接依赖为 Matplotlib（验证证据包曲线导出）、Starlette/Uvicorn（本地 Web 与云端服务）以及 Ed25519 验真所需的 `cryptography`。安装时会一并下载它们所需的间接依赖。

在 Windows 的 PowerShell 中，从仓库根目录运行。已有项目 `.venv` 时，可跳过第一条命令。

```powershell
python -X utf8 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 -m pip install -r requirements-verify.txt
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

## 网页工作区

只看 24 秒样例可运行 `python -m blackbox.web --demo-only`，打开 [本机网页](http://127.0.0.1:8502/)。此模式不加载账号或正式记录。Windows 本地交互演练可先运行 `python -m blackbox.accounts --data-dir data` 初始化账号，再执行 `python -m blackbox.web --data-dir data --simulate`。已有账号可直接使用。仿真进程独占所选目录。

发运人登录后进入「现场监测」自检、发运、模拟按键和结案。另一浏览器登录收货人处理申请。拖动时间轴后会暂停跟随，采集继续。「行程回放」可定位其他时间区间。「运输档案」中可切换实验目录。固定样例的「实验」提供 1.8 g 与 2.3 g 的重判和抽样对照。

初始化账号、启动同一数据目录的采集器后，运行 `python -m blackbox.web --data-dir data`。默认绑定 `127.0.0.1:8502`，见[HTTP 接口和权限](docs/系统架构与接口设计.md)。公开样例可通过 `GET /api/demo` 读取。真实行程与审批须登录，生产采集通道要求 Linux。

## 在 Linux VM 运行采集与本地 Web

在仓库根目录使用 Python 3.10 或以上版本。采集端与网页服务应在同一台 VM 上以同一用户运行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m blackbox.accounts
python -m blackbox.collector
```

初始化账号时分别设置发运人 `shipper`、收货人 `receiver_a` 和访客 `visitor` 的密码。账号配置和每趟证据保存在 `data/`。打开另一个终端，从仓库根目录启动本地 Web 服务。

```bash
source .venv/bin/activate
python -m blackbox.web --data-dir data --host 0.0.0.0
```

将 VM 网卡设为桥接模式，让 VM 和手机处于同一 Wi-Fi 或个人热点。在手机浏览器中打开 `http://<VM 的局域网 IP>:8502`。演示时只在受信的局域网暴露服务。若修改数据目录，初始化、采集和 `blackbox.web` 命令都指定同一 `--data-dir`。

也可在账号初始化后使用 `python -m blackbox.launch --mode simulator --data-dir data --host 0.0.0.0` 同时启动采集与网页服务。默认端口为 8502；Ctrl+C 停止两者；默认省略 `--host` 时仅监听本机。

采集器与联合启动器均接受 `--zip-level {1,3,6}`。默认 6，板端对照试验可用 `--zip-level 3`，同时记录结案耗时、ZIP 大小和手机下载耗时。

普通采样默认最多攒批 100 ms。采集器与联合启动器的 `--commit-window-ms 500` 试验档最多攒 25 帧或 500 ms，可能增加断电时丢失的普通帧数。授权回执、新事件及冲击峰值修订触发当前批次提交，结束时写完尾批。

1. 在电脑上登录发运人账号，选择手动仿真并开始运输。箱盖确认闭合后模拟按箱上按钮，再直接模拟开盖。手机应显示「无许可开盖」和「黄灯」。
2. 结束后模拟合盖，开始新趟。在手机上登录指定收货人账号，等电脑端模拟按键后点击「允许本趟开盖一次」。看到蓝灯后，在 30 秒内从电脑端模拟开盖，手机应显示「许可已使用」。
3. 发运人结束两趟行程后，可在「运输档案」下载各自的证据包。第二趟报告的「开盖授权记录」列出 `grant_actor`，`samples.csv` 保留同一帧的授权账号。

发运人也可选择「固定剧本」，等待约 24 秒后结束，检查冲击后持续倾斜和未授权开箱后温升两条组合告警。实时采样采用单调时钟，事件确认时刻会随 VM 调度略有变化。

## 运行规则回归

```bash
python -m unittest discover -s tests -v
jupyter lab notebooks/transport_blackbox.ipynb
```

在 JupyterLab 中选择「运行 → 运行所有单元格」。默认回放 24 秒的运输数据，验收单元应显示 41/41 个合成场景通过。第 10 秒和第 18 秒分别产生冲击后持续倾斜、未授权开箱后温升的组合告警。输出中的 `evidence.zip` 包含报告、原始数据、曲线及 SQLite 数据库。

## 项目资料

- [回放与验收笔记本](notebooks/transport_blackbox.ipynb)
- [软件方案、输入格式与硬件验收顺序](docs/运输黑匣子软件方案.md)
- [架构图](docs/架构图.md) · [状态机图](docs/状态机图.md) · [答辩剧本](docs/答辩剧本.md)
- [可供比对的历史合成样例](examples/运输黑匣子示例证据.zip) · [签名示例证据](examples/运输黑匣子签名示例证据.zip) 与 [公钥](examples/运输黑匣子签名示例公钥.pub)
- [选题与方案讨论资料](docs/references/)
