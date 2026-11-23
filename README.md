# 精密电子仪器运输黑匣子

树莓派 4B 物联网课程项目，用于记录运输中的冲击、持续倾斜、温升、现场签收请求与收货人手机端开盖授权。本仓库的首个版本提供可运行的传感器回放、异常判定和运输报告。局域网手机看板与硬件驱动属于后续开发阶段。

## 在 Linux VM 上运行

在仓库根目录使用 Python 3.10 或更高版本执行以下命令。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
jupyter lab notebooks/transport_blackbox.ipynb
```

在 JupyterLab 中选择「运行 → 运行所有单元格」。默认演示回放 24 秒的运输数据，验收单元应显示 41/41 个合成场景通过。第 10 秒和第 18 秒分别产生冲击后持续倾斜、未授权开箱后温升的组合告警。运行输出中的 `evidence.zip` 包含报告、原始数据、曲线及 SQLite 数据库。

## 项目资料

- [回放与验收笔记本](notebooks/transport_blackbox.ipynb)
- [软件方案、输入格式与硬件验收顺序](docs/运输黑匣子软件方案.md)
- [可供比对的合成运输样例](examples/运输黑匣子示例证据.zip)
- [选题与方案讨论资料](docs/references/)
