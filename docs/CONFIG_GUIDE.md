# 配置指南（Config Guide）

TokenMonitor 的全部运行时配置位于 `config.json`，首次启动自动生成默认值。
本文档说明配置文件定位、字段语义与命令行覆盖。界面化操作见设置页
（概览侧导航「设置」），字段与本文一一对应。

## 配置文件定位（优先级高 → 低）

1. 环境变量 `LLAMAMONITOR_CONFIG` 指定的路径
2. 开发模式：项目根目录存在 `config.json` 时使用它
3. 默认：`%LOCALAPPDATA%\LlamaMonitor\config.json`

项目根目录的 `config.example.json` 只是**参考模板**（包含全部可配置项和默认值），
运行时不会读取它。

> **1.5.0 起支持事务化热更新**：设置页保存（`PUT /api/config`）后大多数
> 字段即时生效（校验→应用→持久化，失败整体回滚）；少数结构性字段
> （`web.*`、`database.path`、`logging.*`、`updates.*`）仍需重启。
> 保存 Toast 会按分类明示生效方式。直接手改 `config.json` 则一律需重启。

## 命令行参数（优先级最高）

| 参数 | 含义 |
| --- | --- |
| `--url` | 推理服务基础地址（llama.cpp / Strata） |
| `--interval` | 采集间隔（秒） |
| `--db` | SQLite 路径 |
| `--background` | 后台模式：完整运行但主窗口隐藏，只进托盘（开机自启固定使用） |
| `--windowed` | 无控制台窗口（打包版默认） |
| `--shutdown-existing` | 请求运行中实例优雅退出（供安装器调用） |
| `--version` | 打印版本并退出 |

## 推理后端（llama_server 段，1.3.0+）

```json
"llama_server": {
  "url": "http://127.0.0.1:9091",
  "metrics_path": "/metrics",
  "timeout_seconds": 3,
  "provider": "auto",
  "api_key": ""
}
```

- `provider`：`auto`（默认，启动时按服务特征识别）/ `llamacpp` / `strata`
  （手动指定；识别失败时回退 llama.cpp 采集并在事件中说明）。
- `api_key`：可选 Bearer Token（Strata / llama-server 启用 API Key 鉴权时使用；
  空 = 不发送）。只出现在 Authorization 请求头，不写入日志 / 数据库 / 监控响应。
- 一个实例同时只监控一个后端；切换后端不丢历史：Counter Baseline 按
  「后端 + 服务地址」隔离，两后端的 Token 统计在同一数据库累积。

## 其他常用段

| 段 | 关键字段 |
| --- | --- |
| `web` | `host`（默认 `127.0.0.1`，改 `0.0.0.0` 开放局域网只读访问）、`port`（默认 8765） |
| `collector` | `poll_interval_seconds`、`live_retention_hours`（实时采样保留） |
| `perf` | `retention_days`（性能请求保留天数，默认 180，1.5.0 起设置页可改） |
| `ui` | `theme`（system / light / dark，即时生效）、刷新间隔、默认统计范围 |
| `gpu` | 启用开关、轮询间隔、历史落库间隔、历史保留时长、勾选监控的 GPU |
| `system` | 启用开关、基础遥测 / 历史落库间隔、高级传感器开关 |
| `backup` | 自动备份开关 / 间隔 / 保留份数 |
| `logging` | 级别 / 滚动大小 / 保留份数 |
| `updates` | 检查开关（默认关）/ 间隔 / 自动下载（只下载不安装） |

完整字段模板见 [`config.example.json`](../config.example.json)。

## 手机访问 Dashboard

默认 `web.host` 为 `127.0.0.1`（仅本机）。想在手机浏览器上看同一块 Dashboard：
把 `web.host` 改为 `0.0.0.0`（保存后重启生效），手机连同一局域网，打开
`http://<电脑局域网IP>:8765/`。

- 手机打开的是**同一套 UI 的真 Mobile 模式**（≤760px）：底部导航 + 「•••」更多菜单，
  触控目标 ≥44px、表格变卡片行。
- 远程（非本机）访问是**只读**的：设置分区隐藏，界面顶部显示只读提示；
  所有修改类 API 仍按实际 socket 地址回环保护（见
  [`docs/WINDOWS_INTEGRATION.md`](WINDOWS_INTEGRATION.md)）。
