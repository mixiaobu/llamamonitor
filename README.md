# TokenMonitor

llama.cpp 与 Strata 的纯旁路（sidecar）监控工具 —— 只读、不改、不代理你的推理服务。
一个轻量 Windows 应用（也支持浏览器 / 手机访问），本地 SQLite 存储，
同时监控两种后端并保留各自历史。

> **更名说明（1.4.0 起）**：产品品牌由 LlamaMonitor 更名为 **TokenMonitor**。
> 为兼容既有自动更新链路与升级安装，以下内容**保留原名**：
> 安装包 / 便携版产物文件名（`LlamaMonitor-Setup-…` / `LlamaMonitor-…zip`）、
> 程序可执行文件 `LlamaMonitor.exe`、数据目录 `%LOCALAPPDATA%\LlamaMonitor`、
> 开始菜单与注册表项名。升级安装原位覆盖，数据无损。

| 桌面（1920×1080） | 手机（390×844） |
| --- | --- |
| ![桌面 概览](docs/images/1310_overview_desktop.png) | ![手机 概览](docs/images/1310_overview_mobile.png) |

## 核心功能

- **实时推理监控**：Prompt / Decode TPS、处理中 / 等待请求、活跃 Slot、
  上下文窗口、KV Cache 高水位；性能页吞吐曲线（15 分钟 ~ 24 小时）；
  概览页「监测提醒」区块（服务不可达 / 采集异常 / 数据库只读 / 采样过期 /
  可能 Token 丢失等可靠性信号聚合，1.5.0）。
- **双后端自动识别**：llama.cpp 与 Strata（0.1.43+，含 0.1.77+ Native Telemetry）
  按服务特征自动识别，也可手动指定；切换后端不丢历史。
- **Token 用量统计**：按天 / 累计的输入、缓存复用、输出 Token 与缓存复用率，
  MTP 接受率（含按草稿位置），Counter reset / 监控缺口自动审计，统计可信可追溯。
- **性能分析（1.4.0 新增；1.4.1 统计增强；1.4.2 筛选/基线/时间线）**：配置档案自动归档（采样窗口 / 参数指纹），
  请求级性能历史（按结束原因 / 实例 / 缓存复用筛选，CSV 导出），任选两份档案参数 + 性能对比（中位数 / P95 / Δ%），
  服务端全量聚合统计（上下文分桶 / 相关性 / 异常 / 能效估算），配置变更时间线与同窗基线对比，一键导出 Markdown 性能报告。
- **Strata 实时推理**：推理阶段（Prompt 处理 / 思考 / 生成）、当前与平均速度、
  请求进度、会话缓存复用、每卡传感器与主机硬件；TTFT / ITL / E2E 延迟趋势图
  （分位数时序 + 对数轴，1.5.0）。
- **GPU 与系统监控**：NVIDIA 显卡负载 / 显存 / 温度 / 功耗曲线与今日能耗估算；
  多日能耗趋势（1.5.0）；CPU（每核心热力图）/ 内存 / 磁盘 / 网络 / 硬件传感器。
- **历史与导出**：监控历史查询、每日用量 CSV / GPU 每日 CSV 导出、数据库备份与健康检查。
- **中央调度与数据新鲜度（1.5.0 新增）**：页面级任务轮询（离开页面 / 窗口隐藏
  自动暂停、返回恢复，省资源且不打扰后台）；统一新鲜度口径（实时 / 延迟 /
  已过期徽标，GPU / 系统 / 用量页同基准）；`GET /api/scheduler/audit` 任务审计
  （间隔 / 最近运行 / 次数 / 五态新鲜度）；设置保存事务化热生效（免刷新页面）。
- **安全边界**：只发 HTTP GET 只读请求；修改类 API 仅本机回环可用；
  应用内更新带 Ed25519 签名校验，portable 版从不自我覆盖。
- **Windows 集成**：系统托盘（关闭 = 隐藏到托盘，监控继续）、单实例、开机自启。

## 下载

前往 [Releases](https://github.com/mixiaobu/llamamonitor/releases) 下载最新版
（产物文件名沿用 `LlamaMonitor-` 前缀以保持更新链路兼容）：

- **LlamaMonitor-Setup-\<版本\>-win-x64.exe** —— 安装版（推荐，支持应用内安全更新）
- **LlamaMonitor-\<版本\>-win-x64.zip** —— 便携版（解压即用）

要求 Windows 10/11 x64；WebView2 运行时 Win11 自带。附 `SHA256SUMS.txt` 校验和。

## 快速使用

1. 启动 TokenMonitor（安装版从开始菜单启动，便携版双击 `LlamaMonitor.exe`）。
2. 打开 `http://127.0.0.1:8765/`（安装版会自动打开浏览器；关闭窗口只是隐藏到托盘）。
3. 若推理服务不在默认地址，进入 **设置 → 连接** 填写地址（如 `http://127.0.0.1:9091`），
   点 **Test Connection** 验证后保存并重启应用。
4. 回到 **概览** 查看实时状态；**用量** 看 Token 统计，**性能** 看 TPS 曲线，
   **分析** 看配置档案与请求级报告，**显卡 / 系统** 看硬件监控。
5. 手机查看：设置 → 应用 将 Host 改为 `0.0.0.0` 并重启，手机浏览器打开
   `http://<电脑IP>:8765/`（只读模式）。

## 开发运行

```powershell
pip install -r requirements.txt
python desktop.py     # 桌面版（pywebview + 内嵌 FastAPI）
python server.py      # 浏览器版：http://127.0.0.1:8765/
python -m unittest discover -s tests   # 单元测试
.\build_release.bat   # 发布构建（测试 + 便携 ZIP + 安装器 + 清单签名）
```

## 文档

- [指标口径](docs/METRICS_DEFINITIONS.md) · [API 清单](docs/API.md) · [配置指南](docs/CONFIG_GUIDE.md)
- [数据可靠性与数据管理](docs/DATA_RELIABILITY.md) · [设置页指南](docs/SETTINGS_GUIDE.md)
- [Windows 集成](docs/WINDOWS_INTEGRATION.md) · [更新安全模型](docs/UPDATE_SECURITY.md)
- [发布流程](docs/RELEASE.md) · [架构](docs/ARCHITECTURE.md) · [性能分析](docs/PERF_ANALYSIS.md)

## 许可

[MIT License](LICENSE)
