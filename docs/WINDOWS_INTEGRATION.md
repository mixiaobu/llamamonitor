# Windows 集成（托盘 / 单实例 / 开机自启 / 优雅关闭 / 回环安全）

## 系统托盘 + 关闭不等于退出

- 关闭窗口（右上角 X）**只隐藏到托盘**：FastAPI、Collector、GPU 采集、SQLite、
  托盘图标全部继续运行，监控不中断；首次关闭时托盘气泡提示一次。
- **真正退出**只有三种方式：托盘菜单 → Exit；设置 → 应用 → 退出 LlamaMonitor
  （需确认）；`POST /api/app/exit`。
- 托盘菜单：Open Dashboard（左键单击托盘图标也是打开）、后端 / GPU / Today
  只读状态、Open Data/Log Folder、Start with Windows、Exit。
- `--background`：完整启动但主窗口隐藏创建（不闪窗）——开机自启固定使用此模式。

## 单实例（Named Mutex，不是锁文件）

- 启动最早期获取命名互斥体 `Local\LlamaMonitor.SingleInstance`；已存在 → 判定
  已有实例在运行。
- 第二实例**唤醒第一实例**（命名事件 + 单线程 UI 分发器恢复窗口置顶），
  第二实例正常退出（不启动任何采集/服务）。
- 用 mutex 而不是锁文件：进程崩溃/断电时 OS 自动释放，永无 stale 锁文件；
  `Local\` 前缀保证每会话独立。
- 端口防御兜底：极端情况下用默认浏览器打开已有实例的 Dashboard 并弹框说明。

## Start with Windows（开机自启）

- 设置 → 应用 的 **Start with Windows** 开关：写入
  `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的值 `LlamaMonitor`，
  内容为 `"<EXE 绝对路径>" --background`。
- 只写 **HKCU**（当前用户，登录时启动），不需要管理员、不是 Windows Service。
- 状态永远**读真实注册表**：Enabled / Disabled / **Stale**（EXE 路径变化——
  不静默修改，显示 Repair 按钮，用户明确点击才修复）。

## 优雅关闭

- 状态机 RUNNING → STOPPING → STOPPED，幂等（连点两次 Exit 只执行一次）。
- 关闭顺序（每阶段有超时预算，总计约 8~12s，超时记 WARNING 后继续，
  不用 os._exit/taskkill 硬杀）：停止托盘 → 停 FastAPI（lifespan 取消
  Collector/GPU 任务并等待在途采样结束，最后关 SQLite）→ 销毁窗口 →
  停 UI 命令分发器 → 停 ShowWindow 监听 → 释放单实例 Mutex → 退出。
- Token 统计安全：每轮采集的 daily_usage 累加与 state（计数器 baseline）
  更新在**同一个数据库事务**里提交，任何退出/崩溃都不会重复计入或遗漏。
- 所有启动失败与关闭过程写入 `%LOCALAPPDATA%\LlamaMonitor\logs\monitor.log`。

## 本地管理 API（loopback-only）

修改类 API 只接受本机连接（按实际 socket 地址 127.0.0.1/::1 判定，
**不信任 X-Forwarded-For**），局域网客户端可读 Dashboard 数据但不能改设置：

- `PUT /api/config`、`POST /api/config/test-connection`
- `POST /api/data/backup` / `clear-live` / `reset-statistics`
- `PUT /api/app/autostart`、`POST /api/app/open-folder`、`POST /api/app/exit`
- 全部 5 个 `/api/update/*` 端点
- **敏感只读** API 也回环保护：`GET /api/config`、`GET /api/app/integration`
  （其余只读 API /api/status、/api/summary、/api/daily、/api/live、GPU 等远程可读）。

完整端点清单见 [`API.md`](API.md)。