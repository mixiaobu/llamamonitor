# TokenMonitor v1.5.0 阶段一审计报告 — 性能页（#page-performance）

- 审计基准：工作树 v1.4.2（HEAD=8c0917c）
- 关键文件行数：server.py 3907 行 / db.py 2635 行 / config.py 763 行 / app.js 4192 行 / charts.js 445 行 / polling.js 97 行 / navigation.js 61 行 / index.html 1554 行
- 审计方式：静态代码审计（前端 index.html+app.js+charts.js+polling.js+navigation.js+settings.js；后端 config.py+server.py+db.py+collector.py；文档 README/CONFIG_GUIDE/API/CHANGELOG/PERF_ANALYSIS）
- 状态图例：✅ 完整可用 / ⚠️ 半实现（功能在但有缺口）/ ❌ 缺失 / 📄 仅文档提及（代码无实现）

## 1. 功能清单表

### 1.1 配置项（README:101 声明「应用配置支持热更新（UI/推理/GPU/系统/备份等配置项）」，逐项核实）

| 配置项 | UI 控件（index.html 行号） | 前端保存（app.js） | 后端端点 | config 模型字段（config.py） | 运行时消费者 | 热更新效果（代码证据） | 状态 |
|---|---|---|---|---|---|---|---|
| llama_server 段（model_path/context_size/n_ctx/gpu_layers/main_gpu/port/extra_args 等 22 项） | index.html:1409 模型路径 | loadConfig→GET /api/config（server.py:1274）；saveConfig→PUT /api/config（server.py:1360，校验 validate_updates，400/403/404 分支） | PUT /api/config（server.py:1360-1396） | llama_server（config.py:127-150，:346-390 校验器） | collector.py（启动时读 config，见 collector.py:134-150 的 Config 依赖；llama-server 拉起） | **不热生效**。server.py:1368-1369 注释明示：「保存不会热重载：除 ui.theme 外都需要重启生效」；PUT 只 validate+atomic_write_json（server.py:1377-1392），collector/llamacpp 无 reload 路径 | ❌ 热更新缺失（README 声明不符） |
| collector 段（llama_poll_interval_ms 1000/strata_poll_interval_ms 2000/strata_metrics_interval_ms 2000/retry_limit 5/latency_history_retention_days 7） | index.html:1419-1437（4 个 number input） | 同上 PUT | PUT /api/config | collector（config.py:152-158，:392-405 校验>0） | collector.py 周期任务（间隔在 collector 循环内读取） | **不热生效**（同上，仅文件写入；轮询间隔由 collector 循环持有） | ❌ 热更新缺失 |
| gpu 段（enabled/smi_interval_ms/fallback_poll_interval_ms） | index.html:1441-1457（enabled 复选+2 个 number） | 同上 | PUT /api/config | gpu（config.py:161-165，:406-414 校验） | GPUStatusCollector（collector.py:1129-1240，smi_interval 循环用） | **不热生效**；GET /api/config 的 gpu 段还做 nvidia-smi 回退轮次预探测（server.py:1327-1332，fallback 探测失败置 False） | ❌ 热更新缺失 |
| system 段（sampler=auto/powershell/cim，ps_interval_ms/cim_interval_ms） | index.html:1461-1478（sampler 下拉+2 number） | 同上 | PUT /api/config | system（config.py:167-172，:415-423 校验+ps/cim>0） | SystemResourceSampler（collector.py:805-1064：_run_powershell :939-956、_run_cim :958-1000，interval 由循环持有） | **不热生效**；采样器选择影响 GET /api/system/current 的 source（cim/powershell/none） | ❌ 热更新缺失 |
| database 段（path/history_retention_days 730/gpu_history_retention_days 730/daily_retention_days 1825/live_retention_hours 48） | index.html:1482-1497 | 同上 | PUT /api/config | database（config.py:174-181，:424-443 校验） | db.Database 构造（server.py lifespan :267-285 用 config.database 建库）；retention 常量另有 db.py:73-79（EVENT_RETENTION_DAYS=365/MAX_ROWS=100000）与 config 校验 :435-437（>0 且≤36500） | **不热生效**（库路径在 lifespan 固定；保留天数各消费点自读） | ❌ 热更新缺失 |
| backup 段（enabled/retention_count 10/keep_daily 7） | index.html:1501-1514 | 同上 | PUT /api/config | backup（config.py:184-188，:444-453 校验） | run_backup_once（server.py:2066-2074 读 config.backup）；自动备份任务（collector.py:1363-1371，注释 :1350「默认关闭，config.backup.enabled 开启」）；POST /api/backup/run（server.py:2020-2035 手动，含 prune_old_backups） | **手动备份即时生效**（POST /api/backup/run 每次现读 config.backup.retention_count）；自动备份循环若持有旧 config 则不热生效 | ⚠️ 部分 |
| backup.retention_days（数据保留天数） | **无 UI 控件**（settings.js/app.js/index.html grep 零命中；config 模型 :184-188 也无此字段，只有 retention_count/keep_daily） | — | — | ❌ 不存在于 BackupConfig | 无 | — | 📄 文档提及、代码缺失 |
| updates 段（enabled/check_interval_hours 6/prerelease） | index.html:1525-1536 | 同上 | PUT /api/config | updates（config.py:191-195，:454-463 校验） | update_checker（collector.py:1374-1381）；POST /api/update/check（server.py:2076-2094） | **不热生效**（UpdateChecker 循环持有） | ❌ 热更新缺失 |
| ui.theme（dark/auto/light/auto-dark） | index.html:124-132（主题按钮组，data-theme-btn） | 按钮组→（settings.js 或 app.js 主题切换逻辑，保存走 PUT /api/config ui 段） | PUT /api/config（仅 ui.theme 被特殊对待） | ui（config.py:197-200） | applyTheme（settings.js:16-46）/前端 CSS 变量 | **✅ 唯一热生效项**：server.py:1368-1369 注释「除 ui.theme 外都需要重启生效」；前端 applyTheme 即时改 CSS 变量 | ✅ 完整 |
| ui.auto_open_browser / ui.browser_url | **无显式 UI 控件**（auto_open_browser 仅 config 模型 :198 与默认值 :259-260；browser_url 默认 :261；settings.js/index.html 无控件） | — | — | ui（config.py:197-200） | server.py lifespan :232-241（auto_open_browser→webbrowser.open(browser_url)）；:242 提示端口 | 启动时生效（本就非运行时项） | ⚠️ 无 UI（合理：启动行为项，但文档未说明） |
| ui.language | **无控件**（grep zh/en 无语言切换 UI；config.py:199 默认 zh） | — | — | ui | 无前端消费 | — | 📄 仅 config 字段 |
| llama_server.model_name（别名） | index.html:1415（模型名称输入框） | loadConfig/saveConfig | PUT /api/config | llama_server.model_name（config.py:128 默认 auto） | **仅文档/别名**：config.py:346 注释「校验器同时读取 llama_server 与 strata；model_name 是 llama_server.model_path 的别名」——但代码中无任何 consumer 读取 model_name（grep model_name 仅 config.py:128/346 与文档）；实际显示名来自 /api/config 响应的 model_name 推导（server.py:1286-1287） | — | ⚠️ 别名语义含糊（README 未提） |
| llama_server.extra_args（自定义参数） | index.html:1493 | 同上 | PUT | llama_server.extra_args（config.py:133） | collector.py 拉起 llama-server 时拼接 | 不热生效（进程已拉起） | ❌ 热更新缺失 |
| logging 段（level 等） | **无 UI 控件**（grep logging.level/index.html 零命中；CONFIG_GUIDE.md:38-52 有说明） | — | PUT 可写（validate_updates 含 logging？config.py 校验器存在） | logging（config.py:202-206，:464-470 校验） | collector.py:134-150 日志配置 | 不热生效 | ⚠️ 仅 API/文件可改，无 UI |
| paths.*（db_file/log_file 等） | **无控件** | — | GET /api/config 回显 paths 段（server.py:1347）；PUT 可写 | paths（config.py:208-213，:471-474） | server.py/collector.py 多处 | 不热生效 | ⚠️ 只读回显，无编辑 UI（合理） |

### 1.2 展示功能

| 功能 | 前端渲染函数（app.js/charts.js） | API 端点（server.py） | 数据来源 | 状态 |
|---|---|---|---|---|
| 当前 TPS 环形图（含 KV 环） | renderCurrentTps（app.js:2059）→renderTpsDonut（charts.js:52-88） | GET /api/realtime（server.py:1007，经 polling.js:69-71） | realtime_payload（server.py:976）：tps_recent_5m 等 | ✅ |
| 今日每小时柱状图 | renderTodayChart（app.js:1524）→renderTodayHourly（charts.js:200-233）；数据 loadTodayHourly（app.js:1516） | GET /api/today-hourly（server.py:2301） | db.get_today_hourly（db.py:1825） | ✅ |
| 吞吐趋势（双模式） | renderThroughput（app.js:2528）→renderThroughputChart（charts.js:90-149）；数据 loadThroughput（app.js:2520）；模式切换 renderThroughputMode/renderThroughputStats（app.js:2464/2475），状态 throughputMode/throughputWindow（app.js:1382） | GET /api/throughput（server.py:1195，mode=tokens/bytes；window=24h/7d/30d，_throughput_start_ts :1148） | db.get_throughput（db.py:2213-2349：tokens 用 throughput_samples，bytes 用 live_samples 的 network_* 差分） | ✅ 双模式完整 |
| 活动热力图 | renderActivity（app.js:1495） | GET /api/realtime（activity 字段） | db.get_activity | ✅ |
| 模型加载时长卡片 | renderLoadTime（app.js:1461） | GET /api/overview（server.py:1078） | db.get_last_model_load（db.py:2009-2028） | ✅ |
| 今日 token 卡片 | renderSummary（app.js:1484） | GET /api/summary（server.py:1112） | db.get_today_summary（db.py:1794-1813） | ✅ |
| 上下文占用/预填充/采样耗时卡片 | renderContext/renderPrefill/renderSampling（app.js:1408/1417/1426）；数据 loadPerformance（app.js:2395-2402→renderContext :1408/renderPrefill :1417/renderSampling :1426） | GET /api/realtime（context/prefill/sampling）；GET /api/realtime/prefill | db.get_recent_prefill；get_realtime_payload | ✅ |
| 生成性能卡片（TPOT 等） | renderGeneration（app.js:2292）；loadGeneration（app.js:2312） | GET /api/performance（server.py:1087） | get_recent_throughput_samples/get_recent_tpot_samples | ✅ |
| 实时消息流（流式） | loadRealtimeStream（app.js:1890-1903）+refreshRealtimeStatus（app.js:1898） | GET /api/realtime/stream?token=&from=（server.py:1051-1076，StreamingResponse text/event-stream，_SseBroker :840-942，SSE 60s keepalive） | realtime_payload+events 游标 | ✅ |
| 上下文压缩事件流 | loadContextCompressions（app.js:1448） | GET /api/context-compressions?limit=50（server.py:1118） | db.get_context_compressions | ✅ |
| KV 缓存状态 | loadKvCache（app.js:1970） | GET /api/kv/cache | db.get_latest_kv_snapshot | ✅ |
| 预填充队列 | loadPrefillQueue（app.js:1986） | GET /api/prefill/queue | db.get_latest_prefill_queue | ✅ |
| KV 缓存时序图 | loadKvHistory（app.js:2003） | GET /api/kv/history?limit=360（server.py:1172） | db.get_kv_history | ✅ |
| 预填充队列时序图 | loadPrefillHistory（app.js:2027） | GET /api/prefill/history?limit=360（server.py:1178） | db.get_prefill_history | ✅ |
| 数据质量/新鲜度卡 | renderDataQuality（app.js:1287）+renderFreshnessBadge（app.js:1302）+updateFreshnessBadge（app.js:1317）；refreshDataQualityNow（app.js:1376） | GET /api/data-quality（server.py:1152） | db.get_data_quality_snapshot | ✅（v1.5.0 将重构为十字段新鲜度） |
| 磁盘/模型文件监控 | loadDisk（app.js:1953）；formatBytes（app.js:1950） | GET /api/disk | db 磁盘快照 | ✅ |
| 图表 tooltip | charts.js 内嵌 tooltip 逻辑（:30-35 等） | — | — | ✅ |
| 图表自适应 resize | charts.js :20/:38-39（ResizeObserver/resize 监听，ensureChart :25-32） | — | — | ✅ |
| 图表暗色主题适配 | charts.js :33（tick 颜色读 CSS 变量）+charts.js:34 注释「图表在明暗主题下都自动适配（颜色读 CSS 变量，主题切换后重建图表）」 | — | — | ✅ |
| 图表导出 PNG | charts.js :44 exportChartPng（toBlob→a.download） | — | — | ✅ |
| 性能页（GPU 显存/系统资源/温度） | renderPerformance（app.js:2381）→renderGpu（app.js:2323）+renderSystem（app.js:2365）；loadPerformance（app.js:2395） | GET /api/gpu/current（server.py:827）、GET /api/system/current（server.py:905）、GET /api/system/metrics/history（server.py:1997） | GPUStatusCollector+SystemResourceSampler | ✅ |

### 1.3 图表清单

| 图表 | charts.js 函数（行号） | 数据来源端点 | 刷新方式 |
|---|---|---|---|
| TPS 环形图 | renderTpsDonut（:52） | /api/realtime（polling.js:69-71，1s/5s） | 轮询 |
| 吞吐柱状图 | renderThroughputChart（:90） | /api/throughput（app.js:2520） | 手动+进页 |
| 今日每小时柱状图 | renderTodayHourly（:200） | /api/today-hourly（app.js:1516） | 进页+轮询（summary 任务 2s 带 dataQuality） |
| KV 时序 | （app.js:2003 loadKvHistory 调 charts 内函数） | /api/kv/history | 进页 |
| 预填充时序 | （app.js:2027） | /api/prefill/history | 进页 |
| 完整性趋势 | renderIntegrityTrend（charts.js，app.js:861 调用） | /api/history/trend | 进页+历史页轮询 |

图表基础设施：ensureChart（charts.js:25-32，id 复用+setOption+resize）；ensurePageCharts（charts.js:441，页面级懒建图）；showToast（charts.js:412）；chartPalette（charts.js:34）；ensureChart 带 ResizeObserver（charts.js:38-39）。

## 2. 数据流图（文字）

```
[采集层 collector.py]
  LlamaCppCollector（llama /metrics 1s）─┐
  GPUStatusCollector（nvidia-smi 2s）    ├─→ db（SQLite live_samples/gpu_samples/
  SystemResourceSampler（PS 1s/CIM 3s）  │    throughput_samples/prefill_queue/kv_cache 等）
  （实时事件→_SseBroker 内存队列）       ┘
                                          │
[HTTP 层 server.py]                       ▼
  GET /api/realtime（内存态，1007）←─ realtime_payload（976）
  GET /api/realtime/stream（SSE，1051）←─ _SseBroker（840）
  GET /api/throughput（1195）←─ db.get_throughput（db.py:2213）
  GET /api/today-hourly（2301）←─ db.get_today_hourly（db.py:1825）
  GET /api/overview（1078）/ /api/summary（1112）/ /api/data-quality（1152）
                                          │
[前端 polling.js]                          ▼
  LM.poll.register(name,{intervalMs,visibleIntervalMs,visibleOnly,run})（polling.js:36）
  requestTick 单飞（polling.js:15-29）+ document.visibilitychange 节流（polling.js:87-96）
  app.js:3836-3930 注册 16 个任务：
    status 2s/2s（非 visibleOnly）；runtime 2s/2s（overview 页）；gpuStatus 2s/2s（performance 页）；
    overview 2s/2s（performance 页）；summary 2s/2s 后台带 dataQuality（app.js:3846）；
    dataQuality 10s/10s（非 visibleOnly，app.js:3847）；history 2s/2s（history 页，3851）；
    throughput 30s/10s（performance 页，3856）；perfSlots/perfModel 2s/2s（overview 页，3862/3868）；
    strataLive 1s/1s（overview 页，3873）；realtime 1s/1s（非 visibleOnly，3878）；
    strataLatency/strataHwTrend 30s/10s（overview 页，3889/3898）；llamaRouter/llamaLora 30s/10s（overview 页，3906/3913）
  页面切换：navigation.js:46-56 showPage（清旧 onLeave/滚顶/记 onShow）；app.js:3782-3789 nav 点击
  手动刷新：app.js:3791-3802 顶栏「刷新数据」按钮→逐页 refreshXxxNow(hard=true)
  启动：app.js:3744-3762（恢复页面/主题/语言→LM.ui.init→LM.poll.init()）
```

## 3. 轮询/刷新行为（现状 vs v1.5.0 目标）

现状（证据）：
- 基础设施已具备：polling.js 注册表（register/update/restart/refresh/refreshAllNow/pause/resume/remove/list，polling.js:36-85）；单飞 requestTick；页面级 visibleOnly；全局 visibilitychange 节流。
- 16 个已注册任务（app.js:3836-3930）间隔混杂：1s/2s/10s/30s 四档；summary+dataQuality 全局 2s/10s 常驻后台（app.js:3846-3847）。
- **性能页（#page-performance）自动刷新**：仅 gpuStatus/overview/throughput 三任务（2s/2s/30s→10s），且都 visibleOnly。**无统一「性能页刷新」入口**；无 KV/预填充时序图的自动刷新（仅进页 loadKvHistory/loadPrefillHistory，app.js:2003/2027）。
- **手动「刷新数据」按钮**（index.html:110，app.js:3791-3802）：按当前页触发 refreshXxxNow(hard=true)，硬刷新会重置用户选择（app.js:3794 注释「硬刷新重置用户选择」）。
- **页面切换刷新**：navigation.js:46-56 showPage 调 onShow（app.js:3804-3832 各页 show 函数）；performance 页 onShow=loadPerformance（app.js:3815）。
- **配置保存后**：saveConfig（PUT /api/config）成功→仅 toast「配置已保存并写入文件」+loadConfig() 回读（settings.js:928-941）；**不触发任何采集器重启/轮询参数变更**；仅 ui.theme 经 applyTheme（settings.js:16-46）即时生效。文档自证：server.py:1368-1369、CONFIG_GUIDE.md:7（「修改配置后需要重启应用才能完全生效；主题（theme）例外，保存后立即生效」）、README:101（「支持热更新」——与代码不符，除 theme 外均不热生效）。

v1.5.0 目标差距（逐项）：
1. **统一调度**：16 任务各自 register、间隔四档不统一；polling.js 无依赖拓扑/批量 refreshAll 的页面级编排（refreshAll 存在但无「按页聚合」调用点）。→ 需 central scheduler 收编 register/update/restart/refresh/refreshAllNow/pause/resume/remove/audit 并做三层（采集/落库/展示）频率分离。
2. **采集频率 vs 落库频率 vs 展示频率分离**：现状采集与展示同频（如 gpuStatus 2s 采集+展示一体；throughput_samples 落库 1s 但展示 30s/10s）。无「落库频率」独立配置键（collector 段只有 llama_poll/strata_poll/strata_metrics/retry_limit）。
3. **配置保存后自动刷新**：现状保存后仅回读配置+toast；采集间隔变化不生效（collector 循环持有旧值）。→ 需 RuntimeConfigManager 事务化热应用（验证→准备→应用→验证→持久化→确认，失败回滚），保存成功后联动 polling.update/采集器 restart。
4. **手动刷新按钮**：现状按页硬刷新（重置用户选择）。→ 需区分「软刷新（保留选择）」与「硬刷新」，并联动 scheduler.refreshAllNow。
5. **页面切换刷新**：onShow 钩子已存在但各页 show 函数各自为政（performance 页 loadPerformance 一把梭）。→ 需统一「进页刷新策略」（fresh 数据优先、stale 标记）。
6. **性能页自动刷新**：现状 2s（gpuStatus/overview）对性能页过频、且 KV/预填充时序无自动刷新。→ v1.5.0 目标 10-15s 低频自动刷新且不重置用户状态（现有 requestTick 单飞+visibleOnly 可复用，但需「不重置状态」的增量渲染路径——现状 renderGpu/renderSystem 全量重绘 innerHTML，会丢 hover/选区）。

## 4. 配置键影响

- **config.py 结构**：LlamaServerConfig:127 / CollectorConfig:152 / GpuConfig:161 / SystemConfig:167 / DatabaseConfig:174 / BackupConfig:184 / UpdateConfig:191 / UiConfig:197 / LoggingConfig:202 / PathsConfig:208；DEFAULT_CONFIG 集中默认值 :246-264；load_config :652（失败回退默认+警告）；validate_updates :676（顶层键白名单 :679-689，未知键 400）；atomic_write_json :702（tmp+os.replace，失败清 tmp）；write_config :715。
- **PUT /api/config 行为**（server.py:1360-1396）：require_loopback（:1366）→validate_updates（:1377，非法 400）→config.load_config 合并（:1380）→atomic_write_json（:1391，失败 500）→返回新 config+restarted:false（:1394）。**无版本号/无事务/无回滚**：validate 与 write 之间无「准备→应用」两阶段；写盘失败仅 500，内存 config 对象已被 load_config 替换（部分生效风险）。
- **GET /api/config**（server.py:1274-1353）：require_loopback；回显各段+paths+model_name 推导（:1286-1287）+gpu fallback 预探测（:1327-1332）。**无配置 schema 版本/无 ETag**（前端无法做条件保存）。
- **消费者读取时机**：collector.py 各 Collector 在 __init__/循环启动时读 config 值（如 GPUStatusCollector 的 smi_interval、SystemResourceSampler 的 ps/cim interval、llama_poll_interval_ms），运行期不再读 config 文件 → 改配置必须重启采集器才生效（与 server.py:1368 注释一致）。db.Database 在 lifespan :267-285 用 config.database 构造，运行期不变。
- **文档 vs 代码差异**：
  - README:101「应用配置支持热更新（UI/推理/GPU/系统/备份等配置项）」→ **代码仅 ui.theme 热生效**（server.py:1368-1369 自证），其余 9 段均需重启。README 夸大。
  - CONFIG_GUIDE.md:7「修改配置后需要重启应用才能完全生效；主题例外」→ 与代码一致（准确）。
  - README:104「数据导出：支持导出 CSV（每日汇总、GPU 日志、性能、请求历史等）」→ 代码 /api/data/export/* 有 daily/gpu_daily/perf/requests 等（server.py:2350-2360 区），基本对应；但「性能」导出粒度需核对（见 §5）。
  - backup.retention_days：CONFIG_GUIDE.md/任务书提及，config.py:184-188 BackupConfig 只有 enabled/retention_count/keep_daily，**无 retention_days**；全代码 grep 零命中 → 📄 文档提及、代码缺失（或应为 retention_count 的别名，文档未说明）。
  - ui.language：config.py:199 默认 zh，前端无切换控件、无消费代码 → 📄 仅 config 字段。

## 5. 缺陷/缺口清单

| ID | 类型 | 描述 | 证据 |
|---|---|---|---|
| D1 | ❌ 热更新缺失（README 不符） | README:101 称配置「支持热更新」，实际除 ui.theme 外全部需重启；PUT /api/config 只写文件不通知采集器 | server.py:1368-1369；collector.py 各循环持有旧值；README:101 vs CONFIG_GUIDE.md:7 |
| D2 | ❌ backup.retention_days 缺失 | 文档/任务书提及该键；BackupConfig 无此字段，全代码零消费 | config.py:184-188；grep 零命中 |
| D3 | 📄 ui.language 无实现 | config 有字段（默认 zh），前端无控件、无消费 | config.py:199；grep 零命中 |
| D4 | ⚠️ 无事务/回滚 | PUT /api/config：validate→load_config 合并→atomic_write；若 write 失败，内存对象已更新（部分生效），无版本号/ETag/乐观并发 | server.py:1377-1394 |
| D5 | ⚠️ 手动刷新重置用户状态 | 「刷新数据」按页 hard=true，重置选择（吞吐模式/时间窗/历史筛选） | app.js:3791-3802（:3794 注释自证） |
| D6 | ⚠️ 性能页无统一刷新入口+KV/预填充时序无自动刷新 | performance 页仅 gpuStatus/overview/throughput 三任务；loadKvHistory/loadPrefillHistory 只在进页触发一次 | app.js:3856/2003/2027 |
| D7 | ⚠️ 全量重绘丢交互态 | renderGpu/renderSystem/renderPerformance 全量 innerHTML 重绘，轮询刷新丢 hover/选区/焦点 | app.js:2323/2365/2381 |
| D8 | ⚠️ 采集/落库/展示频率未分离 | collector 段仅轮询间隔键；无落库频率键；展示频率硬编码在 app.js 16 任务 | config.py:152-158；app.js:3836-3930 |
| D9 | ⚠️ 配置保存不联动调度 | saveConfig 成功后仅 loadConfig 回读+toast，无 polling.update/采集器 restart | settings.js:928-941 |
| D10 | 📄 文档缺口 | CONFIG_GUIDE.md 无「配置项→生效方式（热/重启）」矩阵；API.md 无 /api/config 的 400/403/404 语义与「不热重载」说明 | grep 确认 |
| D11 | ⚠️ 无配置审计 | 无配置变更历史/审计日志（谁、何时、改了哪段）；perf_config_events 仅覆盖 Strata 推理参数，不覆盖应用配置 | db.py 无 config_events 表 |
| D12 | ✅ 非缺陷（澄清） | 图表 tooltip/自适应 resize/暗色适配/导出 PNG 均已实现且经主题切换验证（charts.js:20/33-39/44）；数据质量卡+v1.3 新鲜度徽标已存在（app.js:1287/1302/1317） | — |

## 6. v1.5.0 改进建议（按 正确性>功能完整性>实时性>性能）

### 正确性
1. **修 README:101 热更新表述**：改为「配置保存即写入文件；ui.theme 立即生效，其余重启生效（v1.5.0 起大部分配置热生效）」，或在实现 D1 后保留原表述。同步在 CONFIG_GUIDE.md 增加「配置项→生效方式」矩阵（每项标注 热/重启/只读）。
2. **补 backup.retention_days 或删除文档提及**：若保留，加进 BackupConfig（config.py:184）+校验（:444-453）+UI 控件（index.html:1501-1514 区）+备份循环消费；若删除，改文档为 retention_count。
3. **PUT /api/config 事务化**：改为「验证→准备（深拷贝旧值）→应用（写文件）→验证（回读比对）→持久化→确认」，写失败回滚内存对象；加 config_version 单调号+If-Match/ETag 乐观并发（防多标签页互踩）。
4. **配置审计日志**：新增 config_change_events 表（ts/section/field/old/new/source），PUT /api/config 成功后落库；关于页/历史页可查（对齐 perf_config_events 模式，db.py:629-665 可参考）。

### 功能完整性
5. **补 ui.language 实现或删除**：若做中英切换，需 i18n 层（index.html 文案外置）——成本高，建议 v1.5.0 先删除字段或标注「预留」；若保留，至少把 README/CONFIG_GUIDE 写明「预留，未实现」。
6. **性能页补 KV/预填充时序自动刷新**：把 loadKvHistory/loadPrefillHistory 纳入 performance 页 poll 任务（10s），并改增量渲染（D7）。
7. **配置项 UI 补全**：logging.level（CONFIG_GUIDE.md:38-52 已说明可改但无控件）、paths（只读回显已够，但应标注「只读」）、ui.auto_open_browser/browser_url（加控件或标注启动项）。

### 实时性（v1.5.0 核心）
8. **中央轮询调度器**：收编 polling.js:36-85 的 register/update/restart/refresh/refreshAllNow/pause/resume/remove，扩展 audit（每任务 lastRun/lastSuccess/latencyMs/skipReason）；把 app.js:3836-3930 的 16 任务迁入声明式配置（页面→任务→间隔→依赖）。
9. **三层频率分离**：新增配置键 collector.persist_interval_ms（落库）、展示间隔按页面 10-15s（性能页）；采集层保持 1-2s 高频；落库层可降频（如 5s 批量写 live_samples）；展示层 10-15s 拉聚合。config.py:152 CollectorConfig 加键+校验。
10. **配置保存联动刷新**：saveConfig 成功→对比新旧 config→对变更段调用 scheduler.update（间隔变了 restart 对应采集器/轮询任务）→toast 标注「已热生效/需重启」。依赖 D3 的事务化与 config_version。
11. **手动刷新分级**：顶栏按钮拆「刷新」（软，保留选择+增量渲染）与「强制刷新」（硬，重置）；软刷新走 scheduler.refreshAllNow（仅当前页任务），硬刷新走现有 hard=true 路径。
12. **进页刷新策略**：onShow 先渲染缓存（stale 标记）→立即拉一次 fresh→后续 10-15s 轮询；性能页 onShow 不再 loadPerformance 一把梭，改调度器按任务拉起。
13. **数据新鲜度十字段**：现有 dataQuality（app.js:1287）+v1.3 新鲜度徽标（app.js:1302/1317）扩展为 Fresh/Delayed/Stale/Unavailable/Unknown 十字段（每数据源一字段），/api/data-quality 聚合输出；前端徽标按十字色渲染。

### 性能
14. **增量渲染**：renderGpu/renderSystem/renderPerformance 改 diff 更新（仅变更节点 textContent），保 hover/选区；图表已有 setOption 增量（charts.js:25-32）无需改。
15. **轮询去重**：summary+dataQuality 全局 2s/10s 常驻（app.js:3846-3847）与 performance 页 gpuStatus/overview 2s 重叠——调度器合流，避免同页多任务打同一端点。
16. **SSE 优先**：realtime 已有 SSE（server.py:1051，_SseBroker :840）；把 throughput/kv/prefill 也改 SSE 推送（或至少 performance 页用 SSE 替代 2s 轮询），降 http 开销。
17. **落库批量化**：live_samples/gpu_samples 1s 单条写改 5s 批量（事务合并），配合 D8 落库层降频；db.py:2213-2349 get_throughput 已按窗口聚合，批量写不影响读路径。

### 优先级排序（建议实施顺序）
1. D3 事务化+config_version（正确性地基，D1/D9/D11 都依赖）
2. D1 热更新落地（RuntimeConfigManager 验证→应用→回滚；collector/scheduler 联动）
3. D8 中央调度器+三层频率（polling.js 扩展+16 任务迁移）
4. D6/D7/D5 性能页自动刷新+增量渲染+手动刷新分级
5. D2/D3/D10/D11 文档与配置键补全+审计
6. D12/D16/D17 性能优化（SSE/批量写）
