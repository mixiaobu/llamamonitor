# LlamaMonitor

llama.cpp 与 Strata 的纯旁路（sidecar）监控工具 —— 只读、不改、不代理你的推理服务。
一个轻量 Windows 应用（也支持浏览器 / 手机访问），本地 SQLite 存储，
同时监控两种后端并保留各自历史。

| 桌面（1920×1080） | 手机（390×844） |
| --- | --- |
| ![桌面 概览](docs/images/1310_overview_desktop.png) | ![手机 概览](docs/images/1310_overview_mobile.png) |

## 核心功能

- **实时推理监控**：Prompt / Decode TPS、处理中 / 等待请求、活跃 Slot、
  上下文窗口、KV Cache 高水位；性能页吞吐曲线（15 分钟 ~ 24 小时）。
- **双后端自动识别**：llama.cpp 与 Strata（0.1.43+，含 0.1.77+ Native Telemetry）
  按服务特征自动识别，也可手动指定；切换后端不丢历史。
- **Token 用量统计**：按天 / 累计的输入、缓存复用、输出 Token 与缓存复用率，
  MTP 接受率（含按草稿位置），Counter reset / 监控缺口自动审计，统计可信可追溯。
- **Strata 实时推理**：推理阶段（Prompt 处理 / 思考 / 生成）、当前与平均速度、
  请求进度、会话缓存复用、每卡传感器与主机硬件。
- **GPU 与系统监控**：NVIDIA 显卡负载 / 显存 / 温度 / 功耗曲线与今日能耗估算；
  CPU（每核心热力图）/ 内存 / 磁盘 / 网络 / 硬件传感器。
- **历史与导出**：监控历史查询、每日用量 CSV / GPU 每日 CSV 导出、数据库备份与健康检查。
- **安全边界**：只发 HTTP GET 只读请求；修改类 API 仅本机回环可用；
  应用内更新带 Ed25519 签名校验， portable 版从不自我覆盖。
- **Windows 集成**：系统托盘（关闭 = 隐藏到托盘，监控继续）、单实例、开机自启。

## 下载

前往 [Releases](https://github.com/mixiaobu/llamamonitor/releases) 下载最新版：

- **LlamaMonitor-Setup-\<版本\>-win-x64.exe** —— 安装版（推荐，支持应用内安全更新）
- **LlamaMonitor-\<版本\>-win-x64.zip** —— 便携版（解压即用）

要求 Windows 10/11 x64；WebView2 运行时 Win11 自带。附 `SHA256SUMS.txt` 校验和。

## 快速使用

1. 启动 LlamaMonitor（安装版从开始菜单启动，便携版双击 `LlamaMonitor.exe`）。
2. 打开 `http://127.0.0.1:8765/`（安装版会自动打开浏览器；关闭窗口只是隐藏到托盘）。
3. 若推理服务不在默认地址，进入 **设置 → 连接** 填写地址（如 `http://127.0.0.1:9091`），
   点 **Test Connection** 验证后保存并重启应用。
4. 回到 **概览** 查看实时状态；**用量** 看 Token 统计，**性能** 看 TPS 曲线，
   **显卡 / 系统** 看硬件监控。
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
- [发布流程](docs/RELEASE.md) · [架构](docs/ARCHITECTURE.md)

## 许可

[MIT License](LICENSE)