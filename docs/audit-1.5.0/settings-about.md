# TokenMonitor v1.5.0 阶段一审计：设置页 + 关于页 + 配置/更新/备份/托盘/桌面集成后端
（audit-settings-about 子代理报告，2026-12-17 13:22 送达，全文存档）

审计范围：C:\Users\mixiaobu\Desktop\ai\LlamaMonitor（只读）。所有结论经代码求证；文档与代码冲突处以代码为准。

## 1. 功能清单表

### 1.1 设置页 #page-settings（8 个 rail 分区：server/collector/appearance/gpu/system/data/application/updates，index.html 卡片 id：sec-server/sec-collector/sec-appearance/sec-gpu/sec-system/sec-storage/sec-backup/sec-data/sec-application/sec-updates/sec-danger）

| 分区/控件 | 前端（settings.js） | API | 后端消费方 | 状态 |
|---|---|---|---|---|
| 推理后端选择 provider（auto/llamacpp/strata）setProvider | readForm:86-144 提交 `llama_server.provider` | PUT /api/config server.py:1360 | build_collector server.py:101-113 构建期定死；resolve_runtime_provider server.py:116-147 仅启动时运行 | ⚠️ 仅重启生效，无运行时切换机制 |
| 服务地址 url setServerUrl | 同上 + lastConfigUrl 回填 | PUT | MetricsCollector.__init__ 快照 collector.py:242；StrataCollector base_url strata_collector.py:169 | ⚠️ 重启生效；httpx client 复用 collector.py:363-383 需重建 |
| metrics 路径 metrics_path setMetricsPath | 同上 | PUT | config.metrics_url→build_metrics_url config.py:213；llamacpp 消费正常；**Strata 硬编码 "/metrics" 忽略该键** strata_collector.py:170 | ❌ Strata 下该键无效（检测用、采集不用） |
| 超时 timeout_seconds setTimeoutSec | num() 校验；test-connection 同源校验 server.py:1423 | PUT | collector.py:244 快照；strata 用分端点固定超时 strata_collector.py:121-123,218（**该键对 Strata 基本无效**） | ⚠️ 重启生效；Strata 语义弱化 |
| API Key setApiKey | 密码框空=保持不变（后端删空键 server.py:1378-1380）；GET 只回 api_key_set server.py:1297 | PUT | **仅 strata 发送** Bearer 头 strata_collector.py:171,309-310；detect_backend/verify 发送 runtime_provider.py:93-94,208；**MetricsCollector/llama_runtime_collector 从不发 Authorization**（collector.py:363-383 无 headers） | ❌ llamacpp+api_key：测试连接成功但采集 401→永久离线（缺陷 D1） |
| 测试连接按钮 | testConnection settings.js:545-581（15s 超时 :548；成功/mismatch/失败三态 :549-570；describeTestFailure :584-593） | POST /api/config/test-connection server.py:1398-1433 | verify_manual_provider runtime_provider.py:195-209 / detect_backend :61-94（GET /health + metrics_path，只读） | ✅ 完整（但受 D1 影响：llamacpp 下结果与实际采集行为不一致） |
| 采集间隔 setPollInterval | readForm | PUT | collector.py:243 快照→DeadlineScheduler scheduling.py:55 构造固定（但每轮读 self.interval :82,:106）；strata_collector.py:167 同快照 | ⚠️ 重启生效；热改技术可行（见 §6） |
| live 保留时长 setLiveRetention | readForm | PUT | server.py:4981 Database(retention_seconds=...) 启动定死 db.py:771-772；DELETE 同事务 db.py:1341 | ⚠️ 重启生效 |
| 主题 setTheme（dark/light/system） | fillForm:146-195；保存即时预览 LM.app.applyTheme | PUT（restart_required 豁免 server.py:1392） | app.js:112-119 applyTheme（data-theme+charts.retheme）；system 模式实时跟随 prefers-color-scheme app.js:155-165；loadConfig app.js:3662,3672 | ✅ 完整（唯一真正"热"的键，纯前端） |
| 刷新间隔 setRefreshInterval | readForm | PUT | app.js:3660 cfgUi.refreshIntervalSeconds；轮询任务注册先于 config 到达 app.js:17-18 注释 | ⚠️ 需刷新浏览器页面（前端不热读） |
| 默认统计范围 setDefaultRange（daily_default_days） | defaultRangeToValue:55 / ValueToDays:66 映射 | PUT | app.js:3661 | ⚠️ 需刷新页面 |
| GPU 启用 setGpuEnabled | applyFieldDependencyStates:324 联动禁用子字段 | PUT | **lifespan 建 gpu_task 时检查一次** server.py:937；poll_once 内再查 gpu_collector.py:621 | ⚠️ 不对称：启动 false→改 true 无效需重启；true→false 实质热生效（缺陷 D4） |
| GPU 轮询/保留时长 setGpuPoll/setGpuRetention | readForm | PUT | gpu_collector.py:889 每轮活读 sleep；retention :677 每次 save 活读 | ⚠️ 代码已活读，但 PUT 不更新内存 loaded.config（缺陷 D9）→ 实际仍重启生效 |
| GPU 设备列表（全选/无/重扫） | readGpuUuids:36；renderGpuDetected:637 | GET /api/gpu/status server.py:1571；PUT device_uuids | gpu_collector.py:610-611 每轮活读过滤 | ⚠️ 同上（活读但 config 不更新） |
| 系统监控启用/轮询/落库间隔/保留/高级传感器/传感器间隔 | readForm；applySysProviderRuntime:711；refreshSysSensorsSettings:731 | PUT | system_collector.py:203 enabled 快照；:709 sleep 活读；:664 retention 活读；lifespan server.py:891 enabled 检查一次 | ⚠️ 同 GPU 不对称问题 |
| 系统监控状态（传感器）+ 重扫 | kvRow:747 | GET /api/system/sensors server.py:1953 | HardwareSensorProvider（powershell Bridge 子进程）system_collector.py:744-782 | ✅ 只读展示 |
| 数据库路径 setDbPath / WAL setWal | updateDbPathHint:210 | PUT | Database 启动时打开 db.py:755；wal 读回不假设成功 db.py:871-879 | ⚠️ 重启生效（连接已建） |
| 数据信息卡（DB 大小/WAL/健康/记录范围/备份数） | refreshDataInfo:772 | GET /api/data/info server.py:2430-2459 | db.path/backup_mgr.list_backups/health/journal_mode | ✅ 完整（远程客户端路径脱敏 _expose_path server.py:717） |
| 立即备份 / 备份列表 | backupDb:855；loadBackups:821 | POST /api/data/backup server.py:2708；GET /api/data/backups server.py:2740 | BackupManager.create_backup backup.py:126-190；list_backups :225-246 | ✅ 完整 |
| 自动备份开关/间隔/保留份数 | readForm | PUT | **build_app 时全部快照** server.py:796-803（keep_count 进构造器，interval_h/automatic 进局部变量）；_backup_periodic 60s 轮询 server.py:953-985；is_due 按文件 mtime backup.py:112-122 | ⚠️ 三键全部重启生效（缺陷 D6） |
| 日志级别/大小/份数 setLogLevel/setMaxLogSize/setLogBackupCount | readForm | PUT | setup_logging config.py:822-857；**幂等：二次调用只改级别** :836-838；maxBytes/backupCount 构造固定 | ⚠️ PUT 根本不调 setup_logging；即使调，大小/份数也需重启（缺陷 D7） |
| Web 范围（loopback/lan/custom）+ host/port setWebHost/setWebPort | hostToScope:74 / scopeToHost:80；updateWebHostHint:218 | PUT | uvicorn.Server(host=cfg.web.host, port=cfg.web.port) server.py:4992 启动绑定 | ⚠️ 重启生效（socket 已绑定） |
| 应用信息卡（版本/运行时长/后台/托盘/单实例） | loadAppIntegration:996 | GET /api/app/integration server.py:4008-4022 | AppIntegrationState app_lifecycle.py:135；app_state.runtime server.py:774-793 | ✅ 完整（浏览器模式降级 app_state=None） |
| 开机自启 setAutostart + 修复 | renderAutostart:1019；putAutostart:1047 | PUT /api/app/autostart server.py:4041-4053 | AutostartManager windows_integration.py:380-478（HKCU\...\Run，无需管理员；非 Windows/EXE 模式 RuntimeError :478） | ✅ 完整（修复=重写注册表值） |
| 打开数据/日志/备份文件夹 | openFolderTarget:1061 | POST /api/app/open-folder server.py:4058 | 纯后端路径映射（os.startfile） | ✅ 完整 |
| 退出应用 exitApp | exitApp:1071（确认框） | POST /api/app/exit server.py:4075-4085 | AppLifecycle.request_stop 幂等 app_lifecycle.py:55-58；UiCommandDispatcher 串行 show/hide/exit :78-122；desktop 模式 request_exit 关窗 | ✅ 完整 |
| 清除 live 历史 / 重置统计 | clearLive:879/doClearLive:889；resetStats:917/doResetStats:929 | POST /api/data/clear-live server.py:3956；POST /api/data/reset-statistics server.py:3978 | db.clear_live_samples_threadsafe db.py:921-936（DELETE live+gpu samples+vacuum）；daily 聚合重置 | ✅ 完整 |
| 数据库检查 | runDbCheck:958 | POST /api/data/check-database server.py:3898 | db.quick_check_threadsafe db.py:899 | ✅ 完整 |
| 更新卡（版本/自动检查/间隔/自动下载/检查/下载/安装/取消/进度/发布说明/签名提示/便携版） | renderUpdateStatus:1091-1171 状态机渲染；loadUpdateStatus:1172；updateAction/doIt:1182-1209 | GET /api/update/status server.py:4109；POST check/download/install/cancel server.py:4119/4132/4145/4158 | UpdateService（见 §4） | ✅ 完整（细节缺陷见 §5） |
| 恢复本页默认 | resetToPageDefaults:437-457（GET /api/config/defaults server.py:1355-1358→fillForm→applySectionDraft 只还原当前分区，其余从 initialConfig 还原；外观分区即时主题预览 :446-448；markDirty 待保存） | GET /api/config/defaults | get_default_config 深拷贝 config.py:606-608 | ✅ 完整（语义=本页默认，非全程序默认，文档 §44 一致） |
| 未保存守卫 | markDirty:196；unsavedGuard:1514；showSection:1322/goToSection:1342 | — | — | ✅ 完整 |
| **perf.retention_days（默认天数）** | **设置页无入口**（全表单无此字段） | **GET /api/config 未暴露 perf 组**（server.py:1290-1352 无 perf） | 仅 strata_collector.py:773-776 每小时 getattr 活读消费；llamacpp 无 perf 采集；tests/ 无引用 | 🧊 纯文件编辑键（确认任务假设成立）+ 测试缺失 |

### 1.2 关于页 #page-about

| 内容 | 前端 | API | 状态 |
|---|---|---|---|
| 版本号 + 版本加载 | loadAbout settings.js:1210-1254；loadAboutVersion:1533 | GET /api/version server.py:1256 | ✅ |
| 安装模式（installed/portable/development） | loadAbout 内联 /api/update/status 的 installation_mode（development 隐藏） | GET /api/update/status server.py:4109 | ✅（模式判定 update_service.py:136-159） |
| 数据目录/日志目录/配置文件路径 | loadAbout 读 GET /api/config 的 paths（loopback-only，远程隐藏） | server.py:1347-1352 | ✅（AUDIT-SEC-001 设计） |
| 复制诊断信息 copyDiagInfo | settings.js:1282-1321（版本/模式/路径聚合到剪贴板）；copyText:1255 | — | ✅ |
| GitHub 链接 | 硬编码仓库地址 | — | ✅（与 update_service UPDATE_REPOSITORY 常量同源） |

### 1.3 托盘 / 桌面集成

| 能力 | 实现 | 状态 |
|---|---|---|
| 托盘图标+tooltip（Online/离线状态，30s 刷新） | TrayManager tray_manager.py:39-144（独立线程 icon.run()，状态变化才重建 menu :131-134，tooltip :112-129） | ✅ |
| 托盘菜单：打开仪表盘(default)/llama.cpp 状态/GPU 状态/今日 tokens/自启开关/打开数据文件夹/打开日志文件夹/退出 | _build_menu tray_manager.py:77-110 | ✅ |
| WebView2 桌面壳 | desktop.py：WINDOW_TITLE:86、Per-Monitor V2 DPI :102、wait_for_ready 端口探测 :304、run_uvicorn_in_thread :326、stop_uvicorn :335、0.0.0.0 时 host 探测修正 :591、致命错误对话框 :377、UI 可见性 worker :403 | ✅ |
| 单实例（Mutex）+ 显示/关闭事件监听 | windows_integration.py SingleInstance:87、notify_show_window:149、ShowWindowListener:191、notify_shutdown:275、ShutdownListener:303、request_shutdown:318 | ✅ |
| 生命周期串行化（exit 只接受一次） | app_lifecycle.py AppLifecycle:27、UiCommandDispatcher:78、AppIntegrationState:135 | ✅ |
| 后台模式（关闭窗口不退出） | app_state.background；/api/status 暴露 server.py:1247-1252 | ✅ |

## 2. 每个配置键的运行时消费方式盘点（v1.5.0 热配置关键输入）

**总前提（核心缺陷 D9）**：PUT /api/config 只 `atomic_write_json` 落盘（server.py:1389），**从不更新内存 `loaded.config`**。因此无论消费方是"启动快照"还是"每轮活读"，当前一律重启才生效。活读消费方（下表标注）是热改造的现成挂载点。

| 键 | 消费方式 | 改动后当前行为 | 热应用障碍 |
|---|---|---|---|
| llama_server.url | MetricsCollector 启动快照 collector.py:242（→cfg.metrics_url config.py:213）；StrataCollector 快照 strata_collector.py:169 | 重启生效 | httpx.AsyncClient 复用（collector.py:255,363-383，keepalive=interval*4）：URL/trust_env 变更需重建 client；trust_env_for 按 URL 判定 config.py:41-96 |
| llama_server.metrics_path | 同上（llamacpp 有效）；**Strata 硬编码 /metrics** strata_collector.py:170 | 重启生效（llamacpp） | 同上；Strata 需先修硬编码 |
| llama_server.timeout_seconds | collector.py:244 快照→client timeout :374；strata 用固定分端点超时 strata_collector.py:121-123 | 重启生效 | client 重建；Strata 语义需先定义 |
| llama_server.provider | build_collector server.py:101-113 构建期二选一；resolve_runtime_provider :116-147 仅启动 | 重启生效 | **无采集器热切换机制**：需 stop_tasks→构建新 collector→start→aclose 旧（两者 duck-type 兼容 strata_collector.py:156-161 已为此铺路）；lifespan 中 gpu_task/system 循环持有旧引用处需重接线 |
| llama_server.api_key | strata Bearer 头 strata_collector.py:309-310；detect/verify runtime_provider.py:93-94,208；**llamacpp 两采集器不发**（缺陷 D1） | 重启生效（strata） | 先修 D1；client headers 变更需重建 client |
| collector.poll_interval_seconds | collector.py:243 快照→DeadlineScheduler scheduling.py:55 固定构造，但循环每轮读 self.interval :82,:106；strata :167 同 | 重启生效 | 低：直接赋值 sched.interval（下轮生效，锚定不叠加 :106，落后>1 周期重同步 :108-109） |
| collector.live_retention_hours | server.py:4981→Database.retention_seconds 启动定死 db.py:771-772；DELETE 同事务 db.py:1341 | 重启生效 | 低：db.retention_seconds 是普通属性，PUT 后改写即可 |
| perf.retention_days | **仅 Strata** 每小时 getattr 活读 strata_collector.py:773-776；GET /api/config 未暴露、设置页无入口、无测试 | 文件编辑+重启（或重启后 Strata 自动用新值） | 极低（已活读）；需先暴露 GET/PUT + UI 入口 |
| gpu.enabled | lifespan 建任务检查一次 server.py:937；poll_once 内查 gpu_collector.py:621；lifespan GPU 首采 :867 | false→true 需重启；true→false 实质热生效 | 需可重启的 gpu_task（当前 task 在 lifespan 闭包内） |
| gpu.poll_interval_seconds | 循环每轮活读 gpu_collector.py:889；max_gap :579 活读 | 代码活读，但 config 对象不更新→重启生效 | 极低（PUT 更新内存对象即生效） |
| gpu.history_retention_hours | 每次 save_gpu_samples 活读 gpu_collector.py:677→db.py:2005 DELETE | 同上 | 极低 |
| gpu.device_uuids | 每轮活读过滤 gpu_collector.py:610-611 | 同上 | 极低 |
| system.enabled | lifespan server.py:891 检查一次；SystemCollector.enabled 快照 system_collector.py:203 | 同 GPU 不对称 | 同 gpu.enabled |
| system.poll_interval_seconds | lifespan 循环每轮活读 server.py:894；collector run() 活读 system_collector.py:709 | 代码活读→config 不更新则重启 | 极低 |
| system.history_interval_seconds | 落库节流快照 system_collector.py:214；能耗 max_gap 活读 :378 | 部分活读 | 低（节流值需可更新） |
| system.history_retention_hours | 每次落库活读 system_collector.py:664→db.py:2189 | 代码活读 | 极低 |
| system.advanced_sensors / advanced_sensor_interval_seconds | HardwareSensorProvider（Bridge 子进程 stdin/stdout）system_collector.py:744-782；设置页 applySysProviderRuntime:711 | 重启生效 | Bridge 子进程重建成本；传感器停/启需控制子进程生命周期 |
| web.host / web.port | uvicorn.Server 启动绑定 server.py:4992 | 重启生效 | **硬障碍**：socket 已绑定；需 uvicorn.Server 重绑定能力（should_exit/重启 serve）或桌面壳重建窗口指向新端口（desktop.py:304 wait_for_ready 可复用） |
| database.path / database.wal | Database 启动打开 db.py:755-779；WAL 读回 :871-879；backup/备份目录引用 db.path | 重启生效 | **硬障碍**：连接已建；需关旧连接→开新→迁移校验（quick_check）→原子替换 db 引用；所有持 db 引用的任务需重新注入 |
| ui.refresh_interval_seconds | app.js:3660 页面加载时读一次（轮询注册先于 config app.js:17-18） | 刷新页面生效 | 前端改造：loadConfig 后重算 polling intervalMs（polling.js:36 下限 1000ms） |
| ui.daily_default_days | app.js:3661 加载时读 | 刷新页面生效 | 同上 |
| ui.theme | app.js:112-119,3662,3672；保存即时预览 | **已热生效**（restart_required 豁免 server.py:1392） | 无 |
| logging.level | setup_logging 幂等二次调用只改级别 config.py:836-838；**但 PUT 不调 setup_logging** | 重启生效 | 低：PUT 后调 setup_logging(cfg.logging) 即热改级别；httpx/uvicorn 降 WARNING :855-856 不受影响 |
| logging.max_size_mb / backup_count | RotatingFileHandler 构造固定 config.py:822-857 | 重启生效 | 中：handler.maxBytes/backupCount 属性可运行时改写（标准库支持），需重建或改写 handler 属性 |
| backup.automatic / interval_hours / keep_count | build_app 快照 server.py:796-803；_backup_periodic 60s 循环读局部变量 :953-985；BackupManager.keep_count 构造 backup.py:72 | 重启生效 | 低：把快照改为读 get_config lambda（UpdateService 已有此模式 server.py:758）；循环条件/间隔改活读 |
| updates.check_enabled / check_interval_hours / auto_download | UpdateService.get_config lambda 每次活读 loaded.config server.py:758,320-332；**但自动检查是一次性的**（启动+5s 单次 server.py:989-1001） | check_enabled 等活读但 config 不更新→重启；且长运行进程 interval 无意义（缺陷 D5） | 低-中：PUT 更新内存对象即让 should_auto_check 活读生效；需把一次性检查改为常驻定时器（见 §6） |

## 3. 保存/应用流程现状

**保存链路**：settings.js readForm:86-144 收集 10 个分组（llama_server/collector/gpu/web/database/ui/logging/backup/updates/system，**不含 perf**）→ validateField:280/validateAll:307 前端校验 → saveSettings:422 POST PUT /api/config → server.py:1360-1396：read_raw_config 读原文件 :1375 → api_key 空串删键（保持不变语义）:1378-1380 → validate_updates（深合并+已知路径校验，未知字段静默忽略 config.py:631-646,664-675）:1381 → 有错 400 CONFIG_VALIDATION_ERROR（带 field）:1382-1388 → atomic_write_json（临时文件+fsync+os.replace config.py:678-692）:1389 → 日志只记 changed 点路径不记值 :1391 → **restart_required = any(key != "ui.theme" for key in changed)** :1392 → 前端 toast：restart_required ? "部分更改将在重启后生效" : "设置已保存"（settings.js:423-425）。**内存 loaded.config 永不更新（D9）**。

**测试连接**：settings.js:545-581 → POST /api/config/test-connection（15s API 超时）→ server.py:1398-1428 同口径校验（url http(s)/path 以/开头/timeout 0.5-60/provider 枚举）→ 手动后端走 verify_manual_provider（runtime_provider.py:195-209，带 api_key :208），auto 走 detect_backend :61-94（GET /health + /metrics，_MAX_METRICS_DETECT_BYTES 截断）→ 响应 provider/provider_display/strata 详情/mismatch/latency_ms → 前端三态渲染（成功+mismatch+失败分类 :558-570,584-593）。

**重置默认**：resetToPageDefaults settings.js:437-457 → GET /api/config/defaults（get_default_config 深拷贝）→ fillForm(d) 全表单写默认 → applySectionDraft(section) 仅保留当前分区为默认、其余分区从 initialConfig（Saved State）还原 → 外观分区即时主题预览 :446-448 → markDirty（**不直接落盘**，需再点保存）。

## 4. 更新/备份链路

**更新状态机**（update_service.py 1051 行）：IDLE→CHECKING→（UPDATE_AVAILABLE→DOWNLOADING→VERIFYING→READY_TO_INSTALL→INSTALLING）/UP_TO_DATE/ERROR；BUSY_STATES=(CHECKING,DOWNLOADING,VERIFYING,INSTALLING) :96，busy 时 409 UPDATE_BUSY（内部 asyncio.Lock）。
- 信任链：exe 内置 Ed25519 公钥（update_keys.py）→验 release-manifest.sig（key_id+Base64，≤64KB :78）→manifest（filename/size/sha256，≤1MB :77）→只从代码常量 UPDATE_REPOSITORY 下载（不信 manifest/config）。
- check :334-356：GitHub ETag 条件请求 :369 → 缺 manifest/sig→BAD_SIGNATURE/BAD_MANIFEST :432-436 → 验签 :447 → 字段校验 :459 → GitHub asset size 交叉核对 :466-482 → 写回 last_check/etag（app_state DB 键 :99-100）→ 版本对比 :497-525 → auto_download 且非 manual 时后台 _auto_download_guarded :531-544（**仍不自动安装**）。
- download :600-739：须 UPDATE_AVAILABLE :606；development 拒绝 :612；.part 流式+边下边 SHA-256 :673-689；>2GiB 三检 :640,666,684；磁盘余量检查 :645-656；VERIFYING size+hash 双验失败删 .part :691-704；os.replace 转正→READY_TO_INSTALL :705-708；cancel 仅 DOWNLOADING 有效 :751-756（set event 不强杀）。
- install :760-881：须 READY_TO_INSTALL :775；portable 拒绝（不覆盖自身）:784；DB corrupt 拒绝 :804；**TOCTOU 复验**（Popen 前重算 SHA-256 比对 manifest，fail-closed）:810-828；**Pre-Update Backup** :830-838,888-934（SQLite Online Backup API→quick_check 必须 ok→config.json 安全复制→pre_update_v{from}_to_v{to}_*.db/_config.json，失败 BACKUP_FAILED 不启动安装器）；写 pending_update.json 恢复标记 :840-854；Popen [installer,/SILENT,/NORESTART,/APPUPDATE|/APPUPDATE_BG]（无 shell）:856-868；INSTALLING+request_exit() 优雅退出 :870-880（Installer 等 Mutex 释放后替换文件并拉起新版）。
- cleanup_stale :938-959 启动时清 >24h .part、版本目录留 2 个。
- UI（settings.js renderUpdateStatus:1091-1171）：按 state 渲染进度/按钮可用性；download 仅 UPDATE_AVAILABLE 且非 development；install 仅 READY_TO_INSTALL 且 installed；cancel 仅 DOWNLOADING 显示；便携版/开发模式有专门提示与 portable 动作。
- 测试覆盖：test_update_api.py / test_update_check_download.py / test_update_install_modes.py / test_update_signature.py / test_update_version.py / test_release_manifest.py / test_release_paths.py / update_util.py。

**备份链路**（backup.py 246 行）：手动=POST /api/data/backup（server.py:2708，loopback-only）→BackupManager.create_backup(manual) backup.py:126-190（Online Backup API 一致性快照、独立连接、to_thread；同秒重名加序号 :145-149；先 quick_check 验证后生效，失败删新保旧；**手动/legacy/pre_* 永不轮转**，只轮转 auto_*，mtime 降序超 keep_count 删除 :208-221）；自动=_backup_periodic 每 60s（失败退避 3600s）is_due 检查（按最新 auto_* 文件 mtime，文件系统为最终事实，不读 backup_history）backup.py:112-122 + server.py:953-985（到期 create_backup("automatic")+record_backup+record_event）；列表 GET /api/data/backups server.py:2740→list_backups :225-246（name/size/mtime/kind）。备份目录固定 %LOCALAPPDATA%\LlamaMonitor\backups（server.py:88，不接受任意路径）。测试：test_backup_rotation.py。

## 5. 缺陷/缺口清单（证据明确）

- **D1 ❌ llamacpp 后端不发 API Key**：collector.py 全文无 Authorization/headers（client 构造 :363-383），llama_runtime_collector __init__:298-320 同样不发；而 detect_backend/verify 发送（runtime_provider.py:93-94,208）、StrataCollector 发送（strata_collector.py:309-310）。后果：llamacpp+api_key 时"测试连接成功"但实际采集 401→永久离线，三处行为不一致。
- **D2 ❌ Strata 忽略 metrics_path**：strata_collector.py:170 硬编码 base_url+"/metrics"；但 test-connection/detect 用用户配置的 path（runtime_provider.py:150-151）→自定义 path+Strata 时检测通过、采集打错端点。timeout_seconds 对 Strata 同样被分端点固定超时架空（strata_collector.py:121-123,218）。
- **D9 ⚠️ PUT /api/config 不更新内存 loaded.config**（server.py:1360-1396 无赋值）：所有"活读"消费方（gpu/system 轮询与保留、perf 清理、updates 开关）实际仍重启生效——这是 v1.5.0 热配置的第一阻塞点。
- **D4 ⚠️ enabled 语义不对称**：gpu.enabled/system.enabled 只在 lifespan 建任务时检查（server.py:891,937）——启动时 false 改 true 无任务；true 改 false 靠 poll_once 内检查（gpu_collector.py:621）实质热生效。
- **D5 ⚠️ 更新自动检查是一次性的**：server.py:989-1001 启动+5s 检查一次后无常驻循环；updates.check_interval_hours 对长运行进程无意义（只在下次启动时经 should_auto_check update_service.py:320-332 生效）。
- **D6 ⚠️ backup 三键 build_app 快照**（server.py:796-803）：automatic/interval_hours/keep_count 改动必须重启。
- **D7 ⚠️ logging 热改能力被浪费**：setup_logging 幂等分支支持只改级别（config.py:836-838），但 PUT 不调用它；max_size_mb/backup_count 即使调用也需重启（handler 构造固定，不过 RotatingFileHandler 属性可改写——未做）。
- **D8 🧊 perf.retention_days 三面缺失**：GET /api/config 未暴露（server.py:1290-1352 无 perf 组）、设置页无入口、tests/ 零引用；仅 Strata 消费（strata_collector.py:773-776）。
- **D10 ⚠️ 前端两键需刷新页面**：ui.refresh_interval_seconds/ui.daily_default_days 只在页面加载时读（app.js:17-18,3660-3661），保存后不重算轮询。
- **D11 📄 文档一致性（核对结果：一致）**：CONFIG_GUIDE.md:16-17（"修改配置后需重启…设置页保存会提示"）与 SETTINGS_GUIDE.md:36（"除主题外所有设置需重启"）及代码 server.py:1392 一致；SETTINGS_GUIDE.md:9 provider"需重启"一致。未发现文档过期。
- **D12 🧊 小瑕疵**：settings.js:168 死三元（`scope === "custom" ? host : host` 两分支相同）；settings.js:409 lastConfigUrl 在 var 声明（:1318 区域）之前赋值（依赖 hoisting，可用但 sloppy）；/api/config/defaults 无 loopback 依赖而 GET /api/config 有（server.py:1355 vs 1274——defaults 不含敏感路径，属有意但不对称）。
- **D13 ⚠️ 远程客户端配置盲区**：GET/PUT /api/config 均 loopback-only（server.py:1274,1360 + _require_loopback :697），远程只见 /api/status 的 config 块与默认值（app.js:3656-3658,260-270,3753）——设计如此，但 v1.5.0 热配置需同步考虑远程只读视图的推送方式（如 SSE/WebSocket）。

## 6. v1.5.0 热配置改造建议（逐键分类）

**前置（P0，一切热应用的基础）**：实现 RuntimeConfigManager 的"应用"步——PUT 验证通过后，把 candidate 的已知字段**原位更新到 loaded.config**（dataclass 字段赋值，保留未知字段），再按 changed 点路径分发到各消费方回调；失败回滚=恢复旧 config 对象+重写文件（atomic_write_json 已保证文件原子性）。建议引入 `on_config_changed(changed_paths)` 分发器，替代散落的快照。

**A 类·可直接热应用（消费方已活读或单属性赋值）**：
- gpu.poll_interval_seconds / gpu.history_retention_hours / gpu.device_uuids：只需 P0（gpu_collector.py:889,677,610 已活读）。
- system.poll_interval_seconds / system.history_retention_hours：同上（system_collector.py:709,664；server.py:894）。
- collector.live_retention_hours：P0 + 改写 db.retention_seconds（db.py:771 普通属性）。
- collector.poll_interval_seconds：P0 + `collector._warm_task 的 sched.interval = 新值`（scheduling.py:82,106 每轮读，锚定语义已保证不叠加）；strata 同理。
- perf.retention_days：P0 即生效（strata_collector.py:775 getattr 活读）；**先补 GET /api/config perf 组 + 设置页入口 + 测试**。
- updates.check_enabled / check_interval_hours / auto_download：P0 即生效（should_auto_check 活读 update_service.py:320-332）；**另需把 server.py:989-1001 的一次性检查改为常驻 60s 定时器循环**（复用 _backup_periodic 模式），interval 变化下轮自然生效。
- backup.automatic / interval_hours / keep_count：P0 + 把 server.py:796-803 快照改为 get_config lambda（UpdateService server.py:758 已有现成模式）；循环条件改活读。keep_count 传 BackupManager 属性即可（backup.py:72）。
- ui.theme：已热（现状保留）。
- ui.refresh_interval_seconds / ui.daily_default_days：前端改造——saveSettings 成功后调 LM.app 重算 polling interval（polling.js:36 保留 1000ms 下限）并重渲染默认范围控件，无需刷新页面。

**B 类·需受控热切换（有状态资源，需停-建-起序列）**：
- llama_server.url / metrics_path / timeout_seconds / api_key：P0 后重建 httpx client（MetricsCollector._get_client 置 None 惰性重建 collector.py:363-383；StrataCollector._client 同理 :350）；trust_env_for 按新 URL 重判（config.py:41-96）。先修 D1（llamacpp 发 Bearer 头）与 D2（Strata 用 cfg.metrics_url、timeout 接分端点超时）。
- logging.level：P0 后调 setup_logging(cfg.logging)（幂等分支 config.py:836-838 现成）。
- logging.max_size_mb / backup_count：P0 后改写现有 RotatingFileHandler 的 maxBytes/backupCount 属性（标准库支持，config.py:822-857 处加句柄登记），避免重建 handler 丢日志。
- gpu.enabled / system.enabled（false→true 方向）：lifespan 改为把 gpu_task/system 任务句柄与"期望启用"状态登记到 app 级对象，PUT 分发时按需 spawn/cancel 任务（当前闭包内建任务 server.py:891-941 是主要重构点）；true→false 已天然热生效，统一语义即可。
- system.advanced_sensors / advanced_sensor_interval_seconds：受控重启 HardwareSensorProvider 的 Bridge 子进程（stdin 关闭→宽限→Terminate 模式已存在，参照 sensors.stop 关闭序列 server.py:1064）；间隔改动只需重写 provider 内部周期变量。

**C 类·必须重启（硬障碍，建议 UI 明示"需重启"而非静默）**：
- web.host / web.port：uvicorn socket 已绑定（server.py:4992）。方案：保持重启语义；或桌面壳模式下走"新端口拉起→wait_for_ready（desktop.py:304）→WebView2 导航→停旧 server"的受控切换（复杂度高，v1.5.0 不建议）。
- database.path / database.wal：连接已建（db.py:755-779）。方案：关旧 db→开新→quick_check/迁移→原子替换引用+重注入所有持引用方（collector/gpu/system/backup 任务）；风险大，建议 v1.5.0 维持重启，PUT 响应中单独标记。
- llama_server.provider 切换（auto/llamacpp/strata）：建议做成**受控热切换**而非必须重启——两采集器 duck-type 兼容（strata_collector.py:156-161 明示）：新 provider 先构建+collect_once 探测→stop_tasks 旧→替换引用→start 新→旧 aclose；lifespan 中持有 collector 引用的任务（_refresh_app_state、runtime.metrics_collector 注入 server.py:925）需经可变容器间接引用。auto 模式下检测失败回退策略沿用 resolve_runtime_provider（server.py:116-147）。若 v1.5.0 工期紧，此项可暂留重启。

**验证→持久化→确认环节建议**：每类应用失败（如 client 重建抛错、任务 spawn 失败）触发回滚=恢复旧 loaded.config + 重写文件 + 撤销已应用的分发（分发器需记录反向操作）；确认步在 /api/config 响应中返回 per-key `applied: hot|restart_required` 而非单一 restart_required 布尔，前端 toast 分区呈现（settings.js:423-425 现成挂点）。
