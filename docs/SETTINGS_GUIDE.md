# 设置页指南（Settings Guide）

设置页为左侧分类导航 + 右侧表单，共 **八个分区**：连接 / 采集 / 外观 / 显卡 /
系统 / 数据 / 应用 / 更新。另有独立的**关于**页。手机（≤760px）上设置收进
每页右上角「•••」更多菜单或独立设置入口。

## 八个分区

- **连接**：推理后端选择（自动识别 / llama.cpp / Strata，需重启）、服务地址、
  metrics 路径、连接超时、API Key（可选；留空 = 不发送 / 保持不变，值只进
  Authorization 头，不落日志与数据库）；**Test Connection** 由后端发起只读 GET
  （自动模式识别后端并报告结果；不触碰任何控制接口），成功显示后端 + 延迟毫秒数。
- **采集**：采集间隔、实时数据保留时长（小时）、性能请求保留天数
  （`perf.retention_days`，默认 180；1.5.0 起可在设置页修改）。
- **外观**：主题（系统/浅色/深色，即时生效）、界面刷新间隔、默认统计范围（天数）。
- **显卡**：启用开关、轮询间隔（1~3600s）、历史落库间隔、历史保留时长、Detected GPUs 勾选
  （来自 nvidia-smi 实时探测；不勾选任何项 = 监控所有检测到的 GPU）。
- **系统监控**：启用开关、基础遥测轮询间隔、历史落库间隔、历史保留时长、
  高级硬件传感器开关与轮询间隔（经 LibreHardwareMonitor 只读桥，不可用时显示 `--`）。
- **数据与备份**：数据库路径与 WAL 开关、日志级别/滚动/保留、
  数据管理（备份 / 数据库检查 / CSV 导出 / 清实时历史 / 重置统计）、备份策略。
  详见 [`DATA_RELIABILITY.md`](DATA_RELIABILITY.md)。
- **应用**：Host/Port（改 host 离开 127.0.0.1 会提示局域网暴露警告）、
  开机自启开关、退出应用、集成信息（frozen/background/单实例/托盘/数据目录/uptime）。
  详见 [`WINDOWS_INTEGRATION.md`](WINDOWS_INTEGRATION.md)。
- **更新**：应用内安全更新 Check / Download / Install / Cancel。
  详见 [`UPDATE_SECURITY.md`](UPDATE_SECURITY.md)。

## 行为约定

- 表单值全部来自 `GET /api/config`（前端不硬编码默认值）；**Reset to Defaults**
  只重置表单（默认值来自 `GET /api/config/defaults`），显示 "Unsaved changes"，
  点 **Save** 才写 `config.json`。
- **Save** 只在有改动时可用；保存走 `PUT /api/config`：逐字段类型 + 范围校验，
  只更新已知字段，保留文件里的未知字段与未修改字段；写入是原子的
  （临时文件 + `os.replace`），文件永远不会被写成半个 JSON。
  1.5.0 起为**事务化热更新**：校验→应用→持久化，任一步失败整体回滚
  （内存与磁盘均不变），响应附字段分类清单（见下条）。
- **生效方式（1.5.0+）**：保存后 Toast 按分类提示——大多数设置**即时生效**
  （采集/遥测/GPU/系统间隔、Strata 连接受控热切换、perf 保留天数、
  界面刷新间隔、主题等）；少数**需重启**（web.host/port、database.path、
  logging.*、updates.* 等结构性字段），Toast 会明示"N 项更改将在重启
  TokenMonitor 后生效"。
- 有未保存改动时切回 Dashboard 会先确认是否丢弃。
- 设置页表单进入时读取一次，不轮询（避免覆盖未保存的编辑）。

## GPU 监控（NVIDIA）

- 数据只来自系统 NVIDIA 驱动自带的 `nvidia-smi.exe`（PATH 或标准安装路径），
  固定查询参数、只读、3 秒超时；**不需要** CUDA Toolkit / PyTorch / pynvml。
  不打包 nvidia-smi、不做任何 GPU 控制。
- GPU 身份用 **UUID**（驱动升级、插拔后 index 可能变化，UUID 稳定）。
- 界面：每张 GPU 一张卡（负载/显存/温度/功耗/风扇/频率/PCIe），曲线
  （15m/1h/6h/24h 可选）、今日能耗（采样梯形积分估算；睡眠/断线长间隙不积分）、
  按天 GPU 统计（永久保留，可导出 CSV）。
- nvidia-smi 缺失/失败：显示 "GPU Monitoring Unavailable" 横幅并说明原因，
  状态翻转才记日志（不刷屏），llama.cpp 监控完全不受影响；恢复后自动继续。
