# TokenMonitor v1.5.0 阶段一审计 —— 横向基础设施报告
（audit-backend-core 子代理报告，2026-12-17 13:30 送达，全文存档）

审计范围：前端轮询/导航/API 层、后端采集任务生命周期、DB schema 全景、服务启动装配、数据新鲜度、缺陷清单、阶段二/三集成建议。所有结论基于代码阅读（file:line），文档冲突处以代码为准并标注。当前版本 1.4.2，CURRENT_SCHEMA_VERSION=11（db.py:99）。

## 1. 前端轮询现状全景

### 1.1 LM.poll 现有能力（static/js/polling.js，204 行）

导出 API（polling.js:191-203）：register / start / startAll / refreshAllNow / setAppVisible / isAppVisible / bindBrowserVisibility / audit / streakFail / streakOk / streakReached。

内部机制：
- register(name, opts)（polling.js:32-48）：重复注册幂等返回（UI-023，:33）；intervalMs 下限 1000ms（:36，AUDIT-WEB-007）；支持可选 visibleIntervalMs 前台短间隔（:39, :51-54）；visibleOnly 隐藏跳过（:41, :85）；in-flight 守卫防重叠（:43, :86）。
- 自调度 schedule()（:67-73）：tick 完成后按当时可见性重算间隔续期；无漂移校正（对比后端 DeadlineScheduler）。
- refreshAllNow()（:112-130）：**跳过 in-flight 任务**（:114）——前台瞬间刷新会漏掉正在执行的轮次。
- 可见性 = document.visibilityState AND window.__appVisible（:28-30）；Python 桥 window.__lmSetVisible（:161，UI-024）；恢复可见即 refreshAllNow（:137-147）。
- 连续失败容忍（1.2.1）：FAIL_THRESHOLD=5（:177），与后端 OFFLINE_TOLERANCE=5（gap_tracker.py:38）阈值一致。
- audit()（:165-171）只读诊断：intervalMs/visibleOnly/inFlight/started。

### 1.2 全部 28 个注册点（均在 static/js/app.js，grep 确认无其他文件调用 register）

R = Math.max(1, cfgUi.refreshIntervalSeconds) * 1000（app.js:3834；cfgUi 来自 loadConfig()→GET /api/config 的 ui.refresh_interval_seconds，app.js:3660，默认 2 → R=2000ms）。

| # | 任务名 | 注册行 | 端点 | 间隔(后台/前台) | visibleOnly | 页面门控 | 所属页面 |
|---|--------|--------|------|------|------|------|------|
| 1 | status | 3836 | /api/status | R/R | ✓ | 无（全局） | 状态条/离线横幅 |
| 2 | runtime | 3837 | /api/llama/info | R/R | ✓ | 无 | 全局（server_state/模型） |
| 3 | gpuStatus | 3838 | /api/gpu/status | R/R | ✓ | 无 | 全局 |
| 4 | overview | 3841-3844 | /api/overview | R/R | ✓ | overview | 概览 |
| 5 | summary | 3846 | /api/summary | 2000/2000 | ✗ | 无 | 用量+概览共用 |
| 6 | dataQuality | 3847 | /api/data/quality | 2000/2000 | ✗ | 无 | 全局 |
| 7 | history | 3851-3854 | /api/history/summary+trend | 2000/2000 | ✓ | history | 历史 |
| 8 | throughput | 3857-3860 | /api/throughput | 2000/R | ✓ | performance | 性能 |
| 9 | perfSlots | 3863-3866 | /api/llama/slots | 2000/R | ✓ | performance | 性能 |
| 10 | perfModel | 3869-3876 | /api/llama/info（经 LM.system.refreshLlamaInfo） | 2000/2000 | ✓ | performance 且 provider≠strata | 性能 |
| 11 | strataLive | 3878-3885 | /api/strata/live | 2000/2000 | ✓ | performance 且 strata | 性能 |
| 12 | realtime | 3889-3896 | /api/realtime | 1000/1000 | ✓ | performance | 性能+新鲜度 badge |
| 13 | strataLatency | 3898-3905 | /api/strata/latency | 2000/30000 | ✓ | performance 且 strata | 性能 |
| 14 | strataHwTrend | 3907-3914 | /api/strata/hardware-trend | 2000/30000 | ✓ | performance 且 strata | 性能 |
| 15 | llamaRouter | 3916-3923 | /api/llama/router | 2000/30000 | ✓ | performance 且 llamacpp | 性能 |
| 16 | llamaLora | 3925-3932 | /api/llama/lora | 2000/30000 | ✓ | performance 且 llamacpp | 性能 |
| 17 | mtpRange | 3934-3942 | /api/mtp/range | 2000/2000 | ✓ | performance 且 llamacpp | 性能 |
| 18 | mtp | 3944-3946 | /api/mtp | 2000/2000 | ✗ | 无 | Overview 摘要卡 |
| 19 | daily | 3947-3962 | /api/daily（+usage/today-hourly 附带） | 2000/2000 | ✓ | usage/history | 用量+历史 |
| 20 | gpuLive | 3963-3966 | /api/gpu/live | 2000/2000 | ✓ | gpu | 显卡 |
| 21 | gpuDaily | 3967-3970 | /api/gpu/daily | 2000/2000 | ✓ | gpu | 显卡 |
| 22 | sysStatus | 3972-3984 | /api/system/status | R/R | ✓ | system/overview | 系统+概览 |
| 23 | sysLive | 3985-3991 | /api/system/live | 2000/2000 | ✓ | system | 系统 |
| 24 | sysNetIface | 3993-3999 | /api/system/network-interfaces | 2000/2000 | ✓ | system | 系统 |
| 25 | sysSensors | 4000-4009 | /api/system/sensors | 2000/2000 | ✓ | system 或 settings.system 分区 | 系统+设置 |
| 26 | sysInventory | 4010-4016 | 硬件清单（system 模块） | 2000/2000 | ✓ | system | 系统 |
| 27 | updates | 4023 | /api/update/*（loadUpdateStatus） | 30000 | ✗ | 无（横幅） | 全局 |
| 28 | updatesProgress | 4024-4031 | 同上（下载进度） | 1000 | ✓ | settings.updates 分区 | 设置 |

启动序列：loadConfig() → bindBrowserVisibility() → 预热 refreshDaily()+loadUpdateStatus() → showPage("overview")（onShow 钩子触发概览数据，避免双 fetch）→ LM.poll.startAll()（app.js:4033-4042）。

导航机制（navigation.js）：registerPage(name, onShow, onLeave)（:23-25）；showPage()（:33）依次执行 navGuard（:43-45）→ 旧页 onLeave（:48-49）→ 滚动位置记忆（:52）→ 新页 onShow（:68-69）。**没有页面级轮询 pause/resume**——页面隔离完全靠 run() 内 LM.nav.currentPage() 判断（app.js:3843 等），隐藏页的定时器仍在空转触发 run() 返回 undefined。

### 1.3 对照 v1.5.0 中央调度器 API 的缺口

| v1.5.0 要求 | 现状 | 缺口证据 |
|---|---|---|
| register | ✅ 有 | polling.js:32 |
| **update**（改间隔/可见性/run） | ❌ 无 | 任务对象创建后 intervalMs/visibleOnly/run 均不可改（polling.js:34-45 一次性快照） |
| **restart**（重置计时/重建任务） | ❌ 无 | 只有 start（幂等，started=true 后 no-op，polling.js:56-61） |
| **refresh(name)**（单任务立即刷新） | ❌ 无 | 只有全局 refreshAllNow（polling.js:112） |
| refreshAllNow | ⚠️ 有但跳过 in-flight | polling.js:114 |
| **pause / resume** | ❌ 无 | 无暂停概念；仅 visibleOnly 随窗口可见性被动跳过（polling.js:85） |
| **remove**（注销任务） | ❌ 无 | tasks Map 只增不减（polling.js:20, :46） |
| audit | ⚠️ 只读快照，无历史/异常统计 | polling.js:165-171；无执行时长、失败计数（失败计数在调用方 streak 里，polling.js:176-188） |

另：无"采集/落库/展示三层频率分离"的前端对应物——ui.refresh_interval_seconds（config.py:178）只驱动展示层；28 个任务间隔硬编码在 app.js（2000/30000/1000/R 混用）。

## 2. 后端采集任务全景

所有后台任务都在 FastAPI lifespan（uvicorn 事件循环线程）内以 asyncio.create_task 手工创建，无统一注册表：

| 任务 | 创建处 | 源文件:行 | 间隔来源 | 落库表 | 停止/重启 | 间隔可运行时改？ |
|---|---|---|---|---|---|---|
| collector 监督循环 | server.py:887（lifespan） | collector.py:974-988 start() | — | — | lifespan cancel+await | — |
| ├ llama-hot | collector.py:974-988 | _hot_loop collector.py:990-1015 | **硬编码** HOT_INTERVAL=1.0 collector.py:98 | 无（内存快照+_pending_sample） | stop_tasks collector.py:1029-1045 | ❌（构造参数，无 setter） |
| ├ llama-warm | 同上 | _warm_loop collector.py:1017-1027 | collector.poll_interval_seconds collector.py:243（config.py:115，默认 2.0，1~3600） | live_samples/daily_usage/mtp_position_daily（apply_sample db.py:1330-1343） | 同上 | ❌（init 后固定） |
| system 循环 | server.py:915 | system_collector.py:693-709（自带 run）/poll_once_async :452-467（psutil to_thread） | system.poll_interval_seconds config.py:139 + history_interval_seconds config.py:140 | system_samples/system_daily（save_system_sample system_collector.py:650-664） | SystemCollector.shutdown :711 + lifespan cancel | ❌ |
| runtime 循环（仅 llamacpp） | server.py:934 | llama_runtime_collector.py:815-833：llama-rt-health/slots/props/router/lora 5 个 DeadlineScheduler 任务 + SSE（:693） | **硬编码**：HEALTH=10s/slots 活跃 2s 空闲 10s/props 600s/router 30s/lora 300s（:62-69） | 无（内存态；/api/llama/* 直读） | aclose :913 + lifespan cancel | ❌ |
| gpu 循环 | server.py:940-948 _gpu_periodic | gpu_collector.py:616 poll_once（nvidia-smi 子进程，3s 超时 kill :9, :897-905） | gpu.poll_interval_seconds config.py:129 | gpu_samples/gpu_daily（save_gpu_samples db.py:1939） | lifespan cancel | ❌ |
| Strata 7 任务（provider=strata 时） | strata_collector.py:1303-1343 start() | telemetry/hot/warm/histo/v1status/metadata/perf-backfill | 硬编码：telemetry 1s/hot 1s/warm 2s/histo 15s/v1status 300s/metadata 600s（:106-118） | perf_requests/latency_histogram/strata_hardware（:772, :1555, :1584） | stop_tasks strata_collector.py:1463-1481 | ❌ |
| 自动备份 | server.py:954-987 | backup.py:45 CHECK_INTERVAL_SECONDS=60；连续失败退避 3600s（AUDIT-DB-002） | backup_history（record_backup） | lifespan cancel | ❌ |
| 更新检查（一次性） | server.py:991-999 | sleep 5s 后 should_auto_check()（updates.check_interval_hours config.py:172 只做门槛） | 无 | lifespan cancel | ❌（每进程仅一次，见 §6-8） |
| 硬件传感器 Bridge | hardware_sensor_provider.py（desktop.py:818 注入） | system.advanced_sensor_interval_seconds config.py:143 | system_samples 高级列 | lifespan cancel | ❌ |

调度原语（scheduling.py，109 行）：DeadlineScheduler(interval, clock, name)（:47-62）deadline 锚定、不漂移/不重叠/落后>1 周期重同步（:105-109）、诊断字段 last_duration_s/last_overrun/overrun_count（:59-62）、CancelledError 传播（:89-90）。**interval 在 __init__ 固定（:55），无 pause/resume/interval 更新 API**。仅 llama.cpp hot/warm、runtime 5 循环、Strata 各循环使用；_gpu_periodic/_backup_periodic/system 循环是裸 asyncio.sleep while 循环（server.py:940-941, 958-960; system_collector.py:709）。

配置保存现状：PUT /api/config（server.py:1360-1396）= read_raw_config→validate_updates→atomic_write_json（临时文件+fsync+os.replace）；返回 {success, restart_required, changed}，restart_required = any(key != "ui.theme")（:1392）。docstring 明示"保存不会热重载：除 ui.theme 外都需要重启生效"（:1369）。前端 settings.js:432-439 据此 toast，保存后不重启任何采集/轮询。**这就是 RuntimeConfigManager 要替换的核心缺口。**

## 3. DB 全景（db.py，2627 行）

### 3.1 表清单（18 张 CREATE TABLE）

| 表 | 用途 | 写入者 | 读取 API | 保留策略 |
|---|---|---|---|---|
| state（:150） | 启动时状态标记 | db 初始化 | /api/health | 永久 |
| daily_usage（:155） | 统一每日 Token 汇总（date 主键） | apply_sample 事务内累加（db.py:1320-1329） | /api/summary /api/daily /api/usage-summary | 永久（reset-statistics 清空 :1882-1883） |
| live_samples（:166） | 实时样本（TPS/MTP 窗口计算源） | apply_sample（:1330-1338） | /api/status /api/realtime /api/history/* | collector.live_retention_hours*3600 默认 48h（desktop.py:800; 清理内联 :1339-1343） |
| mtp_position_daily（:181） | per-position 接受数 | apply_sample（:1344-1355） | /api/mtp /api/mtp/range | 永久 |
| gpu_samples（:190） | GPU 采样（24 列含 v5 高级遥测） | save_gpu_samples（:1939） | /api/gpu/live /api/overview | gpu.history_retention_hours 默认 48h（内联 :2003-2006） |
| gpu_daily（:210） | GPU 每日累计+能量 Wh | save_gpu_samples | /api/gpu/daily | 永久 |
| monitor_events（:238） | 事件日志（迁移/备份/缺口） | record_event（:1366-1395） | /api/history /api/events | EVENT_RETENTION_DAYS + 行数硬上限，**每次 record_event 顺带清理**（:1389, :1429-1446，AUDIT-DB-003 已修 O(N)） |
| data_gaps（:250） | 数据缺口记录 | GapTracker（gap_tracker.py） | /api/data/quality /api/health | **不清理**（:235 注释，长期保留） |
| backup_history（:264） | 备份记录 | record_backup | 设置页 | id 范围清理（:1811） |
| app_state（:280） | runtime KV（v4） | set_app_state（:1405-1427 UPSERT） | get_app_state（:1397） | 永久 |
| system_samples（:294） | 系统采样（v5） | save_system_sample（system_collector.py:650） | /api/system/live /api/overview | system.history_retention_hours 默认 48h（内联 :2189-2190） |
| system_daily（:314） | 系统每日汇总（v5） | save_system_sample | /api/system/status | 永久 |
| daily_usage_by_source（:462，v7） | 来源级每日统计 | collector 双写 | 来源查询 | 永久；**与 daily_usage 永不相加**（:451-457） |
| latency_histogram（:508，v8） | Strata TTFT/ITL/E2E 窗口 delta | record_latency_histogram（:2244，strata_collector.py:1555） | /api/strata/latency | 复用 live retention（内联 :2277-2280） |
| strata_hardware（:519，v8） | Strata 主机硬件低频采样 | record_strata_hardware（:2313，strata_collector.py:1584） | /api/strata/hardware-trend | 复用 live retention（:2335-2336） |
| perf_config_profiles（:566，v10） | 性能配置指纹档案 | perf 关联逻辑 | /api/perf* | 永久 |
| perf_requests（:583，v10） | 请求级长期历史（去重键 server_id+instance_id+request_id） | record_perf_request（:2447，strata_collector.py:772/:832） | /api/perf* | **prune_perf_requests(before_ts)**（:2560-2572），strata_collector 每小时调，perf.retention_days 默认 180（strata_collector.py:775-776） |
| perf_config_events（:645，v11） | 配置事件时间线 | perf 采集 | /api/perf* | 永久 |

**关键结构性事实：保留清理没有独立定时任务**——全部内联在各写方法的事务里（借写入心跳顺带 DELETE），唯一例外是 monitor_events（record_event 内联）与 perf_requests（strata 每小时）。llama.cpp provider 下 latency_histogram/strata_hardware/perf_requests 无写入者。

### 3.2 迁移机制

- CURRENT_SCHEMA_VERSION=11（db.py:99）；_MIGRATIONS 映射 1→v2 … 10→v11（db.py:702-713）；函数 _migrate_v1_to_v2(:345) … _migrate_v10_to_v11(:629)、_migrate_v8_to_v9(:668，data_gaps 去重)。
- 模式统一：executescript + CREATE TABLE IF NOT EXISTS / PRAGMA 列守卫（:638-642），幂等可重跑；成功后向 monitor_events 写 migration 事件（失败仅 WARNING，:484-485）。
- _migrate()（db.py:996-1039）：user_version=0 的 legacy 库先标 v1 再逐步迁移（:1007-1009）；**pre-migration backup 门槛**（:1012-1026，快照失败→放弃迁移、库留原版本、只读打开）；每步独立事务；PRAGMA user_version 在事务外设置（:1038）；库版本>当前 → RuntimeError 路径进只读 incompatible 模式（:833-861，_readonly_file_uri percent-encode，AUDIT-SEC-016）。
- 测试覆盖完整：tests/test_migration.py（v0 legacy:37-40,168；v2/v3→v4:325-426；→v7:462-481；v7→v8:485；→v10:581-603；v10→v11:607）、test_newer_schema_guard.py（user_version=999 只读:69-76；ensure_migrated 重试:211-225）、test_provider_switch.py（v6→v7:243-265）。

### 3.3 连接/线程模型

- **单连接、单线程不变量**：Database._conn 仅 uvicorn 事件循环线程使用（ARCHITECTURE.md:72 确认；sqlite3 check_same_thread=True，连接绑创建线程）；_write_lock=threading.Lock（db.py:778）把该约束显式化（:775-777 注释）。
- busy_timeout=5000ms（db.py:824-828）；WAL 可选（db.py:871-877，读回实际值）；写事务重试 50/100/200ms（_tx_with_retry，:1357-1360），失败整体回滚→下轮从旧 baseline 重算 delta（不丢不双计）。
- _live_all_cache（db.py:793-794）：hours=None 全量 live_samples 读取的短 TTL 缓存——注释（:786-792）明示 /api/daily、/api/usage-summary、/api/today-hourly 各同步全量加载（~1s/次）会阻塞事件循环数秒；任何 live 写入失效缓存（:1361-1362）。
- 跨线程访问：psutil 采样走 asyncio.to_thread（system_collector.py:465）但不碰 DB；DB 写全部回到事件循环线程；托盘状态经 _refresh_app_state 节流读内存（server.py:774-793，app_lifecycle.py:148-152 注释确认"不额外起线程查库"）。quick_check/wal_checkpoint（db.py:885-911, :962-969）供 /api/health 与 check-database。

## 4. 服务装配图（文字版）

**桌面模式**（desktop.py main() :547+）：
```
进程启动 → 单实例 Mutex + 端口探测 → AppLifecycle 状态机(:610)
→ 日志/配置加载(load_config→apply_overrides)
→ Database(路径, wal, retention=live_retention_hours*3600, pre_migration_backup_dir) (:797-802)
→ resolve_runtime_provider(auto→/health+/metrics 识别) (:806)
→ build_collector(cfg,db,provider) (:807) → (runtime=LlamaRuntimeCollector 仅 llamacpp :814-816)
→ SystemCollector(:817) + HardwareSensorProvider(:818)
→ AutostartManager(:822) + AppIntegrationState(回调注入 :825-844)
→ build_app(db,collector,loaded,gpu,app_state,runtime,system,sensors) (:846-847, server.py:730-740)
→ run_uvicorn_in_thread(守护线程 "llamamonitor-uvicorn", :848, :326-331)
→ wait_for_ready(轮询 /api/status 直至 lifespan 首采完成) (:883)
→ Phase13 更新成功检测+旧文件清理 (:893-899)
→ 托盘/窗口/Win32 监听器 → pywebview 主循环
```
lifespan 启动（server.py:887-1001）：立即首采（保证 /api/status 就绪即有数据，:838）→ 依次 create_task：collector 监督(:887)/system(:915)/runtime(:934)/gpu(:948)/backup(:987)/update 一次性(:1001)。

**优雅关闭**（desktop.py _perform_shutdown :853-880，_shutdown_steps_done 保证只执行一次，各 _step 失败仅 WARNING 继续）：
```
托盘/API exit/WM_CLOSE/WM_ENDSESSION → _schedule_shutdown → lifecycle.request_stop(:620,:855, 幂等 app_lifecycle.py:55-66)
→ 步骤：tray.stop → tray_http.close → stop_uvicorn(:871, join 超时 SHUTDOWN_TIMEOUT_SECONDS 仅告警 :340-343)
   └─ lifespan 关闭(server.py:1011-1070)：cancel+await 全部采集任务（ARCHITECTURE.md:100）
      → collector.stop_tasks/aclose → strata stop_tasks → gap finalize → db.close()
→ window.destroy → dispatcher.stop → display watcher → ShowWindow/Shutdown 监听 → 单实例释放 → mark_stopped(:878)
```
UiCommandDispatcher（app_lifecycle.py:78-131）：Win32 事件线程/pywebview 菜单/API exit 只入队，单线程 "llamamonitor-ui" FIFO 串行执行窗口操作，stop() 哨兵+join 3s。
**浏览器模式**（server.py main() :4950-5000）：同一装配链但无托盘/窗口/单实例，uvicorn 在主线程 run()。

## 5. 数据新鲜度现状

### 5.1 已有的提示机制（分散、无统一"数据陈旧"模型）

前端：
- 连续失败 streak（polling.js:176-188，阈值 5）——失败态切换判据，各数据源共用。
- 新鲜度 badge #perfFreshness（index.html:476）：仅性能页，逻辑在 app.js:2417-2466——优先 /api/realtime freshness.sample_timestamp 算 age → live/slow/stale/unknown 四态；未到达时回退 /api/status last_update（:2453-2466）。
- GPU stale badge（app.js:1464-1473）：stale_seconds > 3 × poll_interval_seconds → 保留最后已知值 + "数据已过期" 提示。
- 通用 stale 文本（app.js:743-750）：age > poll*3 → "数据已过期"。
- 恢复可见立即全量刷新（polling.js:111-130, 137-147）。

后端：**没有任何聚合的"任务级陈旧度"API**。/api/health 只有 last_valid_sample_seconds_ago（server.py:2833）与 known_data_gaps（:2834）；缺口判定 = 有效样本 monotonic 间隔 > poll_interval × 3（gap_tracker.py:31, :60-61；DATA_RELIABILITY.md:23 口径一致）。

### 5.2 各端点可用作新鲜度判据的时间戳字段（逐端点）

| 端点 | 时间戳字段 | 位置 |
|---|---|---|
| /api/status | last_update（=collector.last_update，最近采集完成时刻；离线时仍为最近检查时刻） | server.py:1164, :1192, :1222 |
| /api/realtime（llama） | freshness{sample_timestamp, age_ms, source} + diagnostics（每端点 source 健康） | collector.py:954-958, :960-969 |
| /api/realtime（strata） | 逐来源 monotonic age：tele_fresh/metrics_fresh(=HOT×3)/status_fresh + 远端 sampled_at | strata_collector.py:1159-1176, :1144-1146 |
| /api/health | last_valid_sample_seconds_ago、known_data_gaps、possible_token_loss | server.py:2833-2835 |
| /api/gpu/status | last_update + stale_seconds（now−last_update） | server.py:1559-1560 |
| /api/llama/info | last_update=runtime.last_health_update | server.py:1682 |
| /api/llama/slots | last_update=runtime.last_slots_update | server.py:1712 |
| /api/system/status | last_update=system.last_update | server.py:1776, :1829 |
| /api/system/sensors | last_update=sensors.last_bridge_update | server.py:1993 |
| /api/overview | 逐域：service.last_update(:2912)、inference.sample_timestamp(:3068)、system.sample_timestamp(:3074)、gpus.sample_timestamp+stale_seconds(:3125-3126) | server.py:2844-2846 注释明示"各域独立 available/sample_timestamp/stale" |
| /api/data/quality | 逐域 available/sample_timestamp/stale | server.py:2844 |
| /api/gpu/live、/api/system/live | **仅逐点 timestamp，无域级新鲜度字段** | server.py:1605, :1851 |

collector 内存态可用判据：last_update、_last_valid、sample_timestamp、live_last_update、sequence（竞态防护，app.js:2265-2275 消费）。

**结论**：新鲜度素材已齐备但碎片化——阈值（3×、5 次）硬编码在前端多处，/api/gpu/live 与 /api/system/live 缺域级字段，无后端统一 freshness 端点。v1.5.0 的"数据新鲜度状态"应做在中央调度器审计输出里。

## 6. 缺陷/缺口清单（证据明确）

1. **前端调度器 API 不完整**：无 update/restart/refresh(name)/pause/resume/remove（polling.js:191-203 导出面即全部能力）；任务属性创建后不可变（polling.js:34-45）。
2. **refreshAllNow 跳过 in-flight 任务**（polling.js:114）：回到前台瞬间，正在执行的轮次不会被刷新，其结果按发起时的可见性间隔续期（注释自认，polling.js:88-90 有完成后纠正逻辑，但 refreshAllNow 路径无纠正）。
3. **无页面级暂停**：28 个任务全局常跑，页面隔离靠 run() 内 currentPage() 判断（app.js:3843 等）；隐藏页定时器仍触发空 run；visibleOnly 只感知窗口可见性不感知当前页。
4. **注释与代码漂移**：app.js:3839 注"前台 ~5s"但 intervalMs=R(默认 2000)；app.js:3856 注"前台 ~5s，后台 30s"但实为 2000/R；app.js:3849 注"前台 20s / 后台 60s"但实为 2000/2000。
5. **后端间隔全部不可运行时改**：DeadlineScheduler interval 固定（scheduling.py:55）；collector.interval init 后无 setter（collector.py:243）；llama_runtime_collector 间隔是模块级常量（:62-69）；裸 sleep 循环（server.py:941, :960; system_collector.py:709）更无抽象。PUT /api/config 只写文件+restart_required（server.py:1369, :1392-1395）。
6. **Strata 启动补采任务未跟踪**："strata-perf-backfill-startup" create_task 引用未保存（strata_collector.py:1342-1343），stop_tasks（:1463-1481）不会取消它——shutdown 时可能在 db.close() 后仍尝试写库（仅 WARNING 兜底）。
7. **死代码路径**：MetricsCollector _cold_tasks 永远为空（collector.py:305 创建、:1031/:1043 引用，无 append；llama.cpp 低频端点实际全在 LlamaRuntimeCollector）。
8. **更新检查每进程仅一次**：update_task sleep 5s 一次性（server.py:991-999），updates.check_interval_hours 只做启动门槛——长驻进程永不自动复查（手动 /api/update/check 除外）。
9. **文档滞后**：STORAGE_ESTIMATE.md:4 仍按 poll_interval=5s 估算，默认已是 2s（config.py:115）。其余文档（ARCHITECTURE.md:72/:85/:100、DATA_RELIABILITY.md:23、METRICS_DEFINITIONS.md:223/:262/:284、UI_TERMINOLOGY.md:234）与代码一致。
10. **全量 live 加载阻塞风险仍在**：_live_all_cache 仅覆盖 hours=None 突发共享（db.py:786-794）；缓存失效后的首次全量加载仍在事件循环线程同步执行（~1s 量级，注释自认）。
11. **PUT /api/config 无并发保护**：read_raw_config→validate→atomic_write 无锁/无版本戳，两个并发保存可能交错覆盖（低概率，桌面单用户场景影响小）。
12. **前端无 /api/health 周期轮询**：数据库健康/schema_status 只在设置页按需加载，后台任务异常（如备份退避到 1h）前端无感知通道。

## 7. v1.5.0 阶段二/三实现建议（集成点）

### 7.1 RuntimeConfigManager（事务化热配置）

**落点**：新模块 runtime_config.py；改造点：
- **PUT /api/config**（server.py:1360-1396）：validate_updates 之后不再直接 atomic_write 了事，而是 manager.commit(candidate)——事务内：校验→写文件→fsync→os.replace→**提交成功后逐字段分发变更事件**；失败回滚到 loaded 快照。响应保持 {success, restart_required, changed} 契约（settings.js:433-439 依赖；restart_required 语义收窄为"仅 host/port/db 路径/日志等不可热更字段"）。
- **订阅者接口**：LoadedConfig（config.py:701）作为只读快照载体；各 collector 增加 apply_config_update(new_cfg) -> list[field]：
  - MetricsCollector：新增 set_interval()（collector.py:243 的 self.interval 改为可变 + llama-warm 的 DeadlineScheduler 支持 interval 更新或 cancel+重建，scheduling.py:55 需加 set_interval 或 reschedule）；HOT_INTERVAL 若开放需同样处理（collector.py:98）。
  - SystemCollector/GPU/backup 循环：裸 sleep 循环（server.py:941, :960; system_collector.py:709）改为每轮重读 manager 当前值（最小改动）或纳入中央调度器（见 7.2）。
  - LlamaRuntimeCollector：间隔是模块常量（llama_runtime_collector.py:62-69），改为实例属性+构造参数注入才能热更；阶段二可先保持只读。
- **不可热更清单**（保持 restart_required=true）：web.host/port（desktop.py:326-331 启动时绑定）、database_path、logging、单实例。
- **向后兼容**：GET /api/config 响应结构不变（server.py:1274+）；config.py 校验器（validate_updates，含 1~3600 范围）原样复用；api_key 空串语义保留（server.py:1376-1380）。

### 7.2 中央轮询调度器（后端）

**落点**：新模块 backend_scheduler.py，替代 lifespan 内 6 处手工 create_task（server.py:887, :915, :934, :948, :987, :1001）：
- 注册表条目 = {name, interval_source（配置键引用，运行时可解析新值）, tier（HOT/WARM/COLD 对应采集/落库/展示三层）, pause/resume/remove/restart/refresh_now, last_run/last_duration/last_error, audit()}。
- 底层复用 DeadlineScheduler（scheduling.py），**先给它加 set_interval()/pause()/resume()**（当前只有构造期 interval，:55）；裸 sleep 循环（gpu/backup/system）一并收编。
- 新增只读端点 GET /api/scheduler/audit（仿前端 polling.js:165-171 的字段 + 后端诊断 last_overrun/overrun_count，scheduling.py:59-62），供 Settings 页"调度器"分区与新鲜度展示。
- **三层频率分离的配置键**：采集层=collector/gpu/system.poll_interval_seconds（已有）；落库层=system.history_interval_seconds（已有，config.py:140）但 live/gpu 落库目前与采集同拍（apply_sample 在 warm 轮内，collector.py:840-854）——需新增 collector.persist_interval_seconds/gpu.persist_interval_seconds（默认=采集间隔，向后兼容）；展示层=ui.refresh_interval_seconds（已有，config.py:178）。
- **集成顺序建议**：先收编 gpu/backup/system 三个裸循环（风险最低）→ 再收编 collector hot/warm（涉及 GapTracker interval 联动，gap_tracker.py:60-61 的 threshold=interval×3 会随间隔变化，需同步更新 GapTracker.interval）→ 最后 runtime/strata（任务多、依赖 _cold_tasks 结构）。

### 7.3 前端调度器 v2

**落点**：polling.js 重写为完整 API（register/update/restart/refresh(name)/refreshAllNow/pause/resume/remove/audit），**保留现有导出名作为兼容 shim**（app.js 28 处注册点与 streakFail/streakOk 调用方不改）；新增：
- 任务元数据加 page 字段，把 app.js:3843 式的 currentPage() 判断上移为调度器内建页面门控（配合 navigation.js showPage 的 onShow/onLeave 钩子，navigation.js:23-25，实现 pause/resume 联动）；
- refreshAllNow 补 in-flight 任务的"完成后补刷"标记（修 §6-2）；
- 28 个任务的硬编码间隔（app.js:3836-4031）改由 /api/config 的 ui 段驱动，与后端三层频率对齐。

### 7.4 数据新鲜度统一

在调度器 audit 输出中为每个任务计算 staleness = now − last_success 对比 expected_interval × 阈值，前端现有 badge 逻辑（app.js:2417-2466、:1464-1473、:743-750）收敛为消费该统一字段；/api/gpu/live、/api/system/live 补域级 last_update（对齐 /api/overview 的逐域 sample_timestamp 模式，server.py:3125-3126）。

### 7.5 顺手修复（低成本、独立于大重构）

- strata_collector.py:1342-1343 的启动补采任务纳入 _cold_tasks 跟踪；
- 删除 collector.py _cold_tasks 死路径或真正启用；
- 修正 app.js:3839/:3849/:3856 过期注释与 STORAGE_ESTIMATE.md:4；
- update_task 增加周期复查循环（间隔=updates.check_interval_hours）。

**总体判断**：代码成熟度高（迁移/保留/竞态防护/审计注释体系完整），v1.5.0 三大目标的真正缺口集中在：①配置只落盘不生效（server.py:1369 明示无热重载）；②后端无调度注册表、间隔全部构造期固化（scheduling.py:55 + 6 处手工 create_task）；③前端 polling.js 能力面只有 v1.5.0 API 的约一半且无页面级暂停。三者都有清晰的现有集成点，可按 7.2 的顺序渐进落地而不破坏 28 个前端注册点与 PUT /api/config 契约。
