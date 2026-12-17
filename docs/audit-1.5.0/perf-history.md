# TokenMonitor v1.5.0 阶段一审计 — 性能分析页 (#page-perf) + 历史页 (#page-history)
（audit-perf-history 子代理报告，2026-12-17 13:16 送达，全文存档）

审计方式：全量读代码求证（server.py / db.py / strata_perf.py / strata_collector.py / collector.py / config.py / polling.js / navigation.js / perf.js / app.js / index.html / docs / tests）。文档与代码冲突一律以代码为准并标注。只读，未改任何文件。

## 1. 功能清单表

### 1.1 性能分析页 #page-perf（HTML：static/index.html:958-1045；逻辑：static/js/perf.js 全 1087 行）

| # | 用户可见功能 | 前端（file:line） | API（server.py） | 采集/计算 | DB 表.字段 | 状态 |
|---|---|---|---|---|---|---|
| P1 | 时间范围选择（24h/7d/30d/all/自定义日期） | index.html:965-969；perf.js:1010-1026（bind）、state.range:80 | /api/perf/requests:2121、/stats:2214、/requests.csv:2166（start/end 参数） | — | perf_requests.start_ts 窗口过滤（db.py:2483-2524） | ✅ |
| P2 | 手动刷新按钮 | index.html:979；perf.js:1027-1028 → refresh():258-268 | configs+requests+stats+hardware-trend+config-events 五连拉 | — | — | ✅（但无自动刷新，见 §3） |
| P3 | 配置档案列表 + 名称/备注内联编辑 | index.html:983-984；perf.js:189-193 loadConfigs、:282-405 renderConfigs、editing 态:349-376 | GET /api/perf/configs:2081；PUT /api/perf/configs/{id}/meta:2096（仅 loopback） | strata_collector._persist_perf:740-755（指纹变化建档） | perf_config_profiles.name/note（db.py:566-581；update_perf_config_meta:2430） | ✅ |
| P4 | 配置时间线（变更事件） | index.html:991-994；perf.js:250-256 loadEvents、:617-686 renderEvents（空态 hint:623） | GET /api/perf/config-events?limit=500:2275-2288 | record_perf_config_event（strata_collector.py:751-755 poll 链路；:837-845 backfill 链路） | perf_config_events（v11 迁移 db.py:629-665；get:2602-2614 ts DESC） | ✅ |
| P5 | 双档案参数对比 | index.html:998-1004；perf.js:406-536 renderCompare（勾选两份档案） | /api/perf/stats 的 profiles 分组块 | compute_stats profiles 分组（strata_perf.py:407 test 佐证） | perf_config_profiles.config_json | ✅ |
| P6 | 请求级筛选：结束原因/实例 ID/缓存复用 | index.html:1012-1019；perf.js:93 state.filters、:1034-1049 bind、:1077-1083 reloadFiltered | /api/perf/requests:2121 + /stats:2214（finish/instance_id/reuse 透传） | — | db.get_perf_requests:2483-2524（finish=/instance_id=/reuse：fresh→cached IS NULL OR =0，reused→>0） | ✅ |
| P7 | 配置档案筛选下拉 | index.html:1024；perf.js:581-601 renderProfileFilter、:1029-1033 | 同上 profile_id 参数（非法 422，server.py:2121-2164） | — | perf_requests.profile_id | ✅ |
| P8 | 请求历史表 + 「加载更多」分页 | index.html:1029-1032；perf.js:211-225 loadRequests、:537-580 renderRequests、:1055-1059 more 按钮 | GET /api/perf/requests（limit 1..5000 夹取、offset、start_ts DESC） | — | perf_requests 28 列（db.py:583-617，UNIQUE(server,instance,request)） | ✅ |
| P9 | 推理质量列（reasoning 恢复次数/重复覆盖率） | perf.js:565 表格列、:606-607 reasoningCell（缺失显 —，不造 0） | /api/perf/requests 行字段 | request_row（strata_perf.py:274-275） | perf_requests.reasoning_recoveries/reasoning_repeat_coverage（v11 加列 db.py:629-665） | ✅ |
| P10 | CSV 导出（同筛选、不分页、BOM） | index.html:1025；perf.js:1062-1068（window.location 直下） | GET /api/perf/requests.csv:2166-2212（上限 50000、UTF-8 BOM、档案名 join、CSV 构建 to_thread） | _build_perf_csv_body | 同 P8 | ✅ |
| P11 | 服务端全量聚合统计（分位数/相关性/异常/档案分组；报告卡呈现，无独立统计卡） | perf.js:227-236 loadStats、:687-955 buildReport、:940-960 renderReport（卡容器 index.html:1045 #perfReport） | GET /api/perf/stats:2214-2273（50000 行截断+truncated 标志；compute_stats 入 to_thread） | strata_perf.compute_stats（_metric_stats:285-294；_pearson:297-303 n<3→None） | perf_requests 全量窗口行 | ✅ |
| P12 | 上下文分桶（9 桶） | 报告卡内（perf.js buildReport） | /api/perf/stats → context_buckets | CTX_BUCKETS（strata_perf.py:289-298）：0-2K/2K-8K/8K-32K/32K-64K/64K-128K/128K-256K/256K-512K/512K-1M/1M+；聚合:514-528、输出:592 | prompt_tokens | ✅（📄 文档过期：PERF_ANALYSIS.md:69-72 写 8K-16K/16K-32K 分桶+≥512K 单桶，与代码不符，见 §5-B） |
| P13 | TTFT 离群（>10s；小上下文 <32K >10s） | 报告卡（perf.js:795-797） | /api/perf/stats → anomalies | ttft_outliers_gt_10s / ttft_outliers_small_ctx（strata_perf.py:472 初始化、:541-568 计算，:561 <32768） | first_token_s + prompt_tokens | ✅ |
| P14 | 同窗基线对比 | index.html:1041 perfBaselineFilter；perf.js:1050-1054（仅 loadStats+renderReport，不动请求表） | /api/perf/stats baseline 块:2214-2273（选定 profile_id 时同窗同筛选不限档案全量聚合，含自身） | 二次 compute_stats | perf_requests | ✅ |
| P15 | 性能报告（页内预览 + Markdown 导出） | index.html:971 perfExportBtn；perf.js:687-955 buildReport（10 段）、:980-994 exportReport（客户端 Blob 下载） | 无独立端点（用 state.stats/baseline/configs/events） | — | — | ✅ |
| P16 | 硬件与能效趋势（近 24h，仅 Strata） | perf.js:240-248 loadHardware（非 Strata 404→静默为空）、:179/:665 渲染、报告:853 无数据文案 | GET /api/strata/hardware-trend?minutes=1440 | strata_collector 硬件序列落库 | strata 硬件表 | ✅（Strata 专属；空态有提示 perf.js:286/546/623） |
| P17 | 空态引导文案（含 retention 提示） | perf.js:286（"采集到 Strata /metrics 后自动生成"）、:546（"约 2s 内落库（保留期见 perf.retention_days）"）、:623 | — | — | — | ⚠️ 文案引用 perf.retention_days，但用户在 UI 任何地方看不到/改不了该键（见 §4、§5-E） |

### 1.2 历史页 #page-history（HTML：static/index.html history 段；逻辑：static/js/app.js:753-1200+）

| # | 用户可见功能 | 前端（file:line） | API（server.py） | 采集/计算 | DB 表.字段 | 状态 |
|---|---|---|---|---|---|---|
| H1 | 汇总卡（覆盖率/有效秒/缺口数/丢失数/时间不确定/总缺口秒/最后采样/监控起点） | app.js:753 renderHistorySummary | GET /api/history/summary:3343-3398（coverage=Σ有效秒/Σ预期秒，逐日 _coverage_window_for_day） | — | live_samples + gaps 聚合 | ✅ |
| H2 | 数据库状态卡（schema_status 4 态） | app.js:755-759 | GET /api/health（schema_status：server.py:2772 _schema_status_from_health、:2823 输出） | — | PRAGMA/schema 版本 | ✅ |
| H3 | 完整性趋势图（bucket 自动 hour/day/week/month；点柱钻取缺口子窗） | app.js:824 renderHistoryTrend、:861 onTrendBucketClick、charts.js renderIntegrityTrend（chartHistoryTrend，ensurePageCharts app.js:3819） | GET /api/history/trend:3400-3550（preset 24h→hour；7d/30d→day；all→≤92d day/≤370d week/否则 month；custom 按时长；hour 桶受 live 48h 保留限制:窗口=[first, min(b_end, last+2×interval, now)]） | — | live_samples（48h）+ daily_usage（db.get_gap_stats 逐日聚合） | ✅ |
| H4 | 缺口表（source/risk 筛选 + cursor「加载更多」+ 详情行展开 + 趋势桶联动） | app.js:877 refreshHistoryGaps、:904 renderGapsTable、:963 gapDetailRow、:973 bindGapRowExpand、:984 initHistoryGapsFilters | GET /api/history/gaps:3563-3620（cursor='ts_id'、source∈{llama,gpu,application,system}、risk∈{lost,time_uncertain}、limit+1 探 has_more、sub_start_ts/sub_end_ts 子窗:q_start=sub_start−900）；_present_gaps:3622+（reason 中文化/休眠推定 inferred/token 3 态） | gap_tracker.py 落库 | gaps 表（db.get_gaps:1503、get_gaps_range:1618） | ✅ |
| H5 | 事件时间线（分类/级别/搜索筛选 + cursor 分页 + 详情行） | app.js:990-1016 refreshEvents（分类下拉由 API categories 动态填充:1010-1013）、:1018 evSeverityIcon、:1024 renderEventsList、:1045 renderEventsTable、:1076 evDetailRow、:1082 renderEvTimeline、:1095-1099 筛选绑定（搜索 300ms 防抖:1098） | GET /api/events:3821-3896（limit 夹 1..100 默认 30；_present 补 display_title/category/severity；EVENT_PRESENTATION 映射；_STRATA_REQUEST_EVENT_LABELS:3805-3814；categories 固定返回 8 中文类；search→_event_title_match_types:3738；category→event_type 集合 _EVENT_CATEGORY_TYPES:3817-3819） | 各 collector record_event（collector.py:414/656/661/672/676/1099/1114/1128/1389 等） | events 表（db.get_events_range:1683-1711，category→event_type IN:1709-1711；保留 EVENT_RETENTION_DAYS=365 db.py:73 + MAX_ROWS=100000:74） | ✅（小缺口见 §5-I：「其它」类不可筛选） |
| H6 | 时间范围选择（24h/7d/30d/all/自定义日历弹层） | app.js:1102-1152 initHistoryRange、:1154-1173 applyHistoryRange（hard/soft 双模）、range 状态:1111-1114 | 四端点共用 preset/start_date/end_date（_history_range_ts:3553-3561，all→start_ts=None） | — | — | ✅ |
| H7 | CSV 导出 ×4（daily/gpu_daily/gaps/events） | app.js:1176-1190 exportHistoryCsv（4 种都拼 historyRangeParams:1183）、:1191 bindHistoryExports | /api/data/export/daily.csv:2481-2516（仅 start_date/end_date 成对）；gpu_daily.csv:2518-2559（**无任何范围参数，恒全量**）；gaps.csv:2584-2639（preset+筛选，cursor 200/页）；events.csv:2641-2706（同） | — | daily_usage/gpu_daily/gaps/events | ⚠️ 部分：前端对 daily/gpu_daily 也发 preset，后端静默忽略（app.js:1188 注释半承认）；gpu_daily 恒全量 |
| H8 | 自动刷新（可见时 2s soft：不清屏、第 1 页原子替换） | app.js:3851-3854 poll 任务（visibleOnly、currentPage==="history"→refreshHistoryNow(false):1174）；applyHistoryRange(false) soft 路径:1154-1158 | summary+trend+gaps+events（+health:1162）四连 soft 拉 | — | — | ✅（📄 注释过期:3849「前台 20s/后台 60s」vs 代码 2000/2000，见 §5-J） |

## 2. 数据流图（文字版）

**链路 A — Strata WARM 轮（2s）→ perf 落库**：strata_collector 轮询 /metrics（WARM 2s）→ 解析 requests 数组 → telemetry activity events（queued/admitted）入 _perf_queue（上限 512，strata_collector.py:718-720）→ _persist_perf（:722-778）：extract_config(:740)→config_fingerprint(:742)→指纹变则 record_perf_config(first_seen=最早请求 start)(:744-747)+record_perf_config_event(source="poll")( :751-755)→queue_s=admitted−queued(:760-761)→每轮仅取最近 200 条请求(:762)→逐请求按 start_ts 归属档案 get_perf_config_profile_at(:768-771)→record_perf_request INSERT OR IGNORE(:772)→每小时 prune_perf_requests(retention_days)(:773-776)。

**链路 B — Strata COLD 回填（三来源）**：启动（:1343 source="startup"）/ 重连（:1063→_schedule_perf_backfill("reconnect"):854-864）/ 300s 周期任务（PERF_BACKFILL_INTERVAL=300.0 :118，注册 :1336-1338 source="backfill"）→ _run_perf_backfill 防重入(:782-793)→GET /metrics?requests=all（≤5000 条）→_backfill_perf_requests(:795-848)：逐请求 profile 归属（旧请求 queue_s=None 不伪造）、record_perf_request 计 inserted、指纹≠库内最近事件指纹→记事件+request_count(:837-845)。

**链路 C — perf 页读取**：onShow（app.js:3806-3808→perf.js show():1071-1074=bind+refresh）→refresh(:258-268) 并行五拉：loadConfigs→GET /api/perf/configs(server.py:2081)→db.list_perf_configs(2418)→perf_config_profiles；loadRequests(true)→/api/perf/requests(2121)→db.get_perf_requests+count(2483/2526)→perf_requests；loadStats→/api/perf/stats(2214)→db 取 ≤50000 行→strata_perf.compute_stats（+选档案时 baseline 二次聚合）；loadHardware→/api/strata/hardware-trend；loadEvents→/api/perf/config-events(2275)→db.get_perf_config_events(2602)→perf_config_events→renderAll(:998-1005)。

**链路 D — CSV/报告导出**：CSV：perfCsvBtn(perf.js:1062-1068)→GET /api/perf/requests.csv(server.py:2166-2212，主线程读 DB+to_thread 构建，BOM)。报告：buildReport(perf.js:687) 纯客户端 Markdown（基于 state.stats/baseline/configs/events）→预览 renderReport(:940-960)+Blob 下载 exportReport(:980-994)。

**链路 E — 历史页读取**：onShow（app.js:3818-3823）→refreshHistoryNow(hard=true)→applyHistoryRange(:1154)：Promise.allSettled 四连（/api/history/summary:3343、/api/history/trend:3400、/api/history/gaps:3563、/api/events:3821，另 +/api/health:1162）→renderHistorySummary/Trend/Gaps/Events。轮询：poll 任务 2s soft（app.js:3851-3854）。趋势柱点击→histGapBucket→gaps 带 sub_start_ts/sub_end_ts 钻取（server.py:3563-3620）。

**链路 F — 历史 CSV 导出**：bindHistoryExports(app.js:1191)→exportHistoryCsv(kind)(:1176-1190)→/api/data/export/{daily:2481|gpu_daily:2518|gaps:2584|events:2641}.csv（gaps/events cursor 200/页拉全量；daily 全量按日期过滤；gpu_daily 无参数恒全量）。

**链路 G — llamacpp 后端**：collector.py 零 perf 引用（grep 'perf|strata_perf' 无匹配）→ perf_requests/configs/events 全空 → perf 页显示空态文案（perf.js:286/546/623）；hardware-trend 404 静默为空（perf.js:240-248）。**perf 三表仅 Strata 后端写入**。

## 3. 轮询/刷新行为（现状 vs v1.5.0 目标）

**perf 分析页：❌ 无任何自动刷新。**
- 无 poll 任务：app.js:3836-3930 注册的全部任务（status/runtime/gpuStatus/overview/summary/dataQuality/history/throughput/perfSlots/perfModel/strataLive/realtime/strataLatency/strataHwTrend/llamaRouter/llamaLora）作用域均为 overview/performance/history 页，**没有 currentPage()==="perf" 的任务**。
- 唯一刷新入口：① 进页 onShow（app.js:3806-3808→perf.js show():1071-1074）；② 手动「刷新」按钮（index.html:979→perf.js:1027-1028）；③ 筛选/范围变更触发 reloadFiltered/refresh（perf.js:1010-1054）。
- 距离 v1.5.0 目标（激活时 10-15s 自动刷新且不重置用户状态）的差距：
  1. 缺一个 poll 任务注册（基础设施已具备：polling.js:36-53 支持 intervalMs/visibleIntervalMs/visibleOnly，navigation.js showPage 有 onShow/onLeave 钩子与 scrollTop 记忆）。
  2. **refresh() 会重置分页状态**：refresh→loadRequests(true)（perf.js:261→211-212：offset=0、requests=[]）——若直接拿 refresh() 当自动刷新，「加载更多」累积的行会被打回第一页。需要新增 soft 路径（类似历史页 applyHistoryRange(false) 的「不清屏、第 1 页原子替换」模式，app.js:1154-1158）：stats/events/configs 可整体替换，requests 应保留已加载行数（或按 total 差量追加），且不得打断 state.editing 内联编辑态（perf.js:97/349-376）。
  3. 用户状态中 range/filters/baseline 本身是模块级 state（perf.js:78-98），跨页保留——这部分已满足「不重置」。

**历史页：✅ 已有自动刷新（比目标更激进）。**
- poll 任务 app.js:3851-3854：intervalMs=2000、visibleIntervalMs=2000、visibleOnly=true，仅 currentPage()==="history" 时跑 refreshHistoryNow(false)（soft：不清屏）。
- 另有全局 summary/dataQuality 任务 2s 常驻（app.js:3846-3847，visibleOnly=false）。
- 注释 app.js:3849「前台 20s / 后台 60s」是 Round-5 旧口径，与代码 2000/2000 不符（以代码为准）。
- v1.5.0 若要求统一 10-15s 低频节奏，历史页 2s 反而需要降频（当前 2s 对 history 四端点+28 列明细的负载偏高，见 §6-性能）。

## 4. 配置键影响

**perf.retention_days**（config.py:123 PerfConfig.retention_days=180；默认 dict config.py:248；校验 config.py:481-486：int 1..3650 默认 180）：
- 唯一消费点：strata_collector.py:773-776 每小时 prune_perf_requests(now−days×86400)（db.py:2560-2575，DELETE start_ts<before）。
- **UI 完全不可达（确认）**：GET /api/config（server.py:1274-1353，loopback-only）显式选字段返回 llama_server/collector/gpu/system/web/database/ui/logging/backup/updates/paths——**无 perf 段**；settings.js 与 index.html 无任何 retention_days/perf 控件（grep 零匹配）；CONFIG_GUIDE.md 零次提及 perf（grep 'perf' 无匹配）。
- PUT /api/config（server.py:1360-1396）走 validate_updates→config.py 校验器，理论上收 {"perf":{"retention_days":N}} 能写入文件，但：① 前端设置页不发这个键；② GET 不回显（保存后刷新即"丢失"显示）；③ server.py:1369 注释「保存不会热重载：除 ui.theme 外都需要重启生效」，server.py 无 reload/watch 机制（grep 零匹配）→ 即使手改 config.json 也要重启 collector 才生效。
- 连带：perf.js:546 空态文案「保留期见 perf.retention_days」引导用户去看一个 UI 里不存在的键。
- **对照**：events 保留期是硬编码常量（EVENT_RETENTION_DAYS=365 db.py:73、MAX_ROWS=100000:74），无配置键；live 样本保留 collector.live_retention_hours（默认 48h，config.py:476-479）限制历史趋势 hour 桶（server.py:3400-3550）；gpu.history_retention_hours 同理。

## 5. 缺陷/缺口清单（证据明确，按严重度排序）

| ID | 类型 | 描述 | 证据 |
|---|---|---|---|
| E | ⚠️ 半实现 | perf.retention_days 无 UI 暴露、无回显、改动需重启（§4 全文） | server.py:1274-1353（GET 无 perf 段）、server.py:1369、config.py:481-486、settings.js/index.html 零匹配、CONFIG_GUIDE.md 零匹配 |
| F | ❌ 缺失（v1.5.0 目标） | perf 页无自动刷新；且现有 refresh() 重置分页，直接复用会破坏「不重置用户状态」 | app.js:3836-3930 无 "perf" 任务；perf.js:258-268+211-212 |
| G | ⚠️ 参数静默忽略 | exportHistoryCsv 对 4 种导出都拼 preset/start_date/end_date（app.js:1183），但 daily.csv 只读 start_date/end_date（server.py:2481-2516），gpu_daily.csv 完全不读参数恒全量（server.py:2518-2559）；前端选 24h 导出 daily.csv 实际得到全历史 | app.js:1176-1190、server.py:2481/2518 |
| A | 📄 文档过期 | PERF_ANALYSIS.md:133 列 `GET /api/perf/configs/{id}/meta`——server.py 只有 PUT（:2096），无该 GET 路由 | server.py:2081-2120 区间仅 PUT |
| B | 📄 文档过期 | PERF_ANALYSIS.md:69-72 九桶含 8K-16K/16K-32K 且 ≥512K 单桶；代码实为 8K-32K 合并桶 + 512K-1M/1M+ 拆分（9 桶数同、边界不同）；测试 test_context_bucket_boundaries_and_nine_buckets 与代码一致 | strata_perf.py:289-298 vs PERF_ANALYSIS.md:69-72 |
| C | 📄 文档过期（或功能缺失） | PERF_ANALYSIS.md:32-33/132 称档案「累加采样次数」、列表含「次数」——perf_config_profiles 无 count 列，同指纹 upsert 只更 last_seen 不累加 | db.py:566-581（schema）、db.py:2384-2400（record_perf_config） |
| D | 📄 文档自相矛盾 | PERF_ANALYSIS.md:54-55 称回填「一次性补拉（source=backfill）」；实际三来源 startup(:1343)/reconnect(:1063)/backfill 300s(:1336)，同文档 :138 又写了三来源 | strata_collector.py:1063/1336-1343 |
| H | 📄 文档缺失 | API.md 只列 daily.csv(:98)/gpu_daily.csv(:99)；gaps.csv、events.csv 未列；全文无 preset 参数说明（grep 'preset' 零匹配） | docs/API.md:98-99 |
| I | ⚠️ 小缺口 | 事件分类筛选下拉选项来自服务端固定 categories（8 中文类，server.py:3821+ 返回）；不在 EVENT_PRESENTATION 的 event_type 显示为「其它」（_present 回退）但 categories 无「其它」项→永远筛不出 | server.py:3817-3819、app.js:1010-1013 |
| J | 📄 注释过期 | app.js:3849 注释「前台 20s/后台 60s」vs 代码 intervalMs/visibleIntervalMs=2000（:3852） | app.js:3849-3854 |
| K | ⚠️ 无清理 | perf_config_profiles/perf_config_events 无 retention 清理（grep 无 prune）；仅 perf_requests 每小时清（strata_collector.py:773-776）。事件量小、风险低，但长期运行两表只增 | db.py:2560-2575 唯一 prune；perf 两表无 |
| L | ✅ 非缺陷（澄清） | ① 无 🧊 死代码：refreshEventsNow/refreshDataQualityNow 由 settings.js:900-904/940-945 调用；② 空态文案齐备（perf.js:286/546/623）；③ 事件分类筛选主链路完整（仅 I 之「其它」缺口） | — |

测试覆盖清单：**只有 tests/test_perf.py**（无 test_strata_perf*.py 文件）。覆盖：strata_perf 纯函数（num 归一/extract_config/fingerprint 稳定性/request_row 映射/queue map/compute_stats 分位数/加权 draft 率/分桶/相关性/异常/prefill/档案分组，:60-437）、db 层（upsert 去重/first_seen 钳制/profile_at/meta/请求去重/窗口筛选/prune，:440-517）、API 层（configs 解析/meta loopback 与 remote 403/requests 筛选校验/CSV/stats 聚合与筛选/新筛选透传/config-events/baseline 同窗/回填按 start_ts 归属/指纹变更时间线，:593-1090+）。历史/导出测试散落在 test_api.py、test_data_management.py、test_migration.py、test_database_health.py、test_strata_collector.py、test_strata_api.py。

## 6. v1.5.0 改进建议（正确性 > 功能完整性 > 实时性 > 性能）

**正确性**
1. 修文档三处过期：PERF_ANALYSIS.md 九桶表（:69-72，按 strata_perf.py:289-298 实边界重写）、「次数」表述（:32-33/132，要么改文案要么实现 sample_count 累加）、meta GET（:133，删行或补路由）；API.md 补 gaps.csv/events.csv 两行 + preset/start_date/end_date 参数说明（含 daily/gpu_daily 不支持 preset 的显式声明）。
2. 统一导出参数口径：exportHistoryCsv 按 kind 决定拼不拼 preset（daily 拼 start/end、gpu_daily 什么都不拼或后端补参数）；gpu_daily.csv 建议补范围参数（server.py:2518），否则历史页选 24h 时该按钮语义误导。
3. perf.retention_days 全链路暴露：GET /api/config 加 perf 段（server.py:1274-1353）+ 设置页加「数据保留」控件 + 借 v1.5.0 配置热生效机制让 prune 间隔/天数免重启（当前 strata_collector.py:773-776 每小时读 self.config，若热加载 config 对象即天然生效）。
4. 事件分类补「其它」：categories 返回值加回退类，或 _EVENT_CATEGORY_TYPES 加 "其它"→补集映射（server.py:3817-3819）。
5. 修过期注释 app.js:3849。

**功能完整性**
6. perf 页 Strata/llamacpp 感知：llamacpp 时档案/请求区显示「perf 数据仅 Strata 后端采集」而非通用空态（当前仅 perf.js:286 间接提及）。
7. perf_config_events/profiles 加保留策略（跟随 retention_days 或固定 365d），在 prune 处顺带清理（strata_collector.py:773-776 旁）。
8. 配置档案「采样次数」若保留文档口径：profiles 加 sample_count 列，record_perf_config 同指纹分支累加（db.py:2384-2400）+ list_perf_configs 返回。

**实时性（v1.5.0 核心目标）**
9. perf 页自动刷新：注册 poll 任务 `LM.poll.register("perfPage", { intervalMs: 12000, visibleOnly: true, run: ... currentPage()==="perf" ... })`（照 app.js:3851-3854 模式）。
10. 配套 soft-refresh 路径（关键，否则重置分页）：perf.js 新增 refresh(soft)——stats/baseline/events/configs 整体替换（数据量小、无用户态）；requests 保留 state.offset 与已加载行，仅当 total 变化时追加/标记（可先做「total 轮询 + 变化才重拉」的轻量版）；刷新期间跳过 renderConfigs 以不打断 state.editing（perf.js:97）；range/filters/baseline 本就在模块级 state 中保留，无需额外处理。
11. 历史页降频对齐：2s→10s（app.js:3852），与 perf 页统一节奏；若 v1.5.0 要「实时数据刷新架构」，建议把 visibleIntervalMs 分层（realtime 1s / 常规 10s / 慢任务 30s 已有先例 app.js:3898-3913）。

**性能**
12. /api/perf/stats 每次全量取 ≤50000 行 + compute_stats（server.py:2214-2273）：自动刷新落地后频率上升，建议加 5-10s 短 TTL 进程内缓存（同参数命中）或 SQL 侧预聚合；CSV 构建已 to_thread（server.py:2166-2212）无需动。
13. loadEvents 固定 limit=500（perf.js:251）：事件多时静默截断，建议 cursor 化或至少显示「仅最近 500 条」。
14. 历史页 soft 刷新四端点 2s 并发（app.js:1154-1173）降频后负载自然减半；gaps cursor 200/页全量拉取（server.py:2584-2639）在超大缺口库下导出耗时线性增长，可接受。
