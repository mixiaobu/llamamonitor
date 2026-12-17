# TokenMonitor v1.5.0 阶段一审计 — 总览页（#page-overview）+ 使用量页（#page-usage）
（audit-overview-usage 子代理报告，2026-12-17 13:27 送达，全文存档）

审计基线：仓库 C:\Users\mixiaobu\Desktop\ai\LlamaMonitor，版本 1.4.2。只读审计，未修改文件、未跑测试。
文件缩写：app.js=static/js/app.js（4072 行）、charts.js=static/js/charts.js、polling.js=static/js/polling.js（204 行）、index.html=static/index.html、server.py（5000 行）、collector.py、strata_collector.py、db.py、config.py。所有行号均已逐一读码核实。

## 1. 功能清单表

状态图例：✅完整 / ⚠️部分 / ❌缺失或损坏 / 📄文档过期 / 🧊死代码

### 1.1 总览页 #page-overview（index.html:121-327）

| # | 功能（控件 id） | 数据来源 API | 采集任务 | DB 表.字段 | 前端渲染 | 状态 |
|---|---|---|---|---|---|---|
| O1 | 服务状态卡：服务名/状态徽章/地址/模型行（ovServiceName:133、ovServerState:134、ovServerUrl:136、ovModelLine:137） | /api/overview service 域（server.py:2851-2923）+ /api/status（server.py:1157，驱动更细粒度徽章，含加载中中间态，app.js:1922-1924 注释） | collector 热循环（collector.py:537 hot_round→1057 _handle_valid_sample）/ strata_collector | live_samples（db.py:166-178）、state（db.py:150-153） | renderOvService（app.js:1925-1949）+ applyStatus（app.js:184） | ✅ |
| O2 | 服务卡元信息：上下文窗口/并发 Slot/模态（ovContext:144、ovSlots:148、ovModal:152） | /api/overview service（context_window server.py:2916-2923 三级回退；service_model 2876-2889；llama 走 _model_summary_public server.py:273） | collector / strata_collector（/props、model_info） | —（内存快照 + runtime） | renderOvService（app.js:1925-1949） | ✅ |
| O3 | 今日用量卡 6 项：总量/实际计算/输入/缓存复用/输出/复用率（ovTodayLogical:169、ovTodayCompute:173、ovTodayPrompt:179、ovTodayCached:180、ovTodayOutput:181、ovTodayCacheRate:182） | /api/overview usage_today（server.py:2926-2941；_summary_shape server.py:535-543：compute=prompt+output、logical=prompt+cached+output、复用率=round(cached/(prompt+cached)*100,**1**)，分母 0→null）；首载前 bootstrap 由 /api/summary（server.py:4176-4211）填充（app.js:315-321，仅 !ovLoaded） | collector persist_sample（collector.py:1184-1309）→ db.apply_sample（db.py:1256） | daily_usage.prompt_tokens/cached_tokens/output_tokens（db.py:155-164） | renderOvUsage（app.js:1950-1971）；bootstrap renderSummaryCards（app.js:309-325） | ✅（复用率舍入精度与 usage 页不一致，见 D14） |
| O4 | 推理状态卡：Prompt TPS/Decode TPS（含 sub 提示行）（ovPromptTps:200、ovPromptTpsSub:201、ovDecodeTps:204、ovDecodeTpsSub:205） | /api/overview inference（server.py:2943-3069）：TPS 零值 streak 保持（_ov_tps_display_with_streak server.py:612-635，阈值 _OV_TPS_ZERO_STREAK_LIMIT=5 server.py:609，≥5 → idle「当前无对应推理活动」_overview_tps_display server.py:591-606）；strata 实时引擎速率优先（_strata_realtime_tps server.py:638-678，弱 busy 旗标不采信）；DB 窗口兜底门（_strata_db_fallback_allowed server.py:681-694）；1.3.6 阶段提示语（server.py:2980-2990） | collector（prompt_tps/decode_tps 落库 collector.py:1240-1246）/ strata_collector（窗口 delta server.py:1850-1875） | live_samples.prompt_tps/decode_tps（db.py:172-173）；collector._ov_tps_streak 内存 | renderOvInference（app.js:1972-2030） | ✅ |
| O5 | 推理状态卡：活动请求/等待请求（ovRequestsProcessing:210、ovRequestsDeferred:214） | /api/overview inference（server.py:3059-3066，仅 online 时取 snap） | collector（requests_processing/deferred gauge） | live_samples.requests_processing/requests_deferred（db.py:174-175） | renderOvInference（app.js:1972-2030） | ✅ |
| O6 | 推理状态卡：MTP 接受率（ovMtpRate:218） | 主路：/api/overview inference.mtp（server.py:2991-3013 三态：unavailable/disabled/no_data/value，accept_rate=accepted/draft*100）。legacy：/api/mtp（server.py:4805-4844）→ refreshMtp（app.js:3470-3473）→ applyMtp（app.js:2256-2260）→ renderOvMtpRate（app.js:1847-1865，仅 !ovLoaded 生效，1852）；能力位来自 /api/runtime（server.py:1998）capabilities.mtp（applyRuntime app.js:448-479） | collector（draft/accepted Counter 差分，per-position 独立 reset 检测 collector.py:1210-1230） | daily_usage.draft_tokens/accepted_tokens（db.py:160-161）、mtp_position_daily（db.py:181-186） | renderOvInference / renderOvMtpRate | ✅（legacy 路径 ovLoaded 后闲置，🧊 倾向死代码，见 D15） |
| O7 | 推理状态卡：当前上下文（ovCurrentContext:222、ovCurrentContextSub:223） | /api/overview inference.current_context（server.py:3014-3058）：llama 恰 1 个处理中 slot→usage 显示（np+nd / n_ctx），否则 busy 显示「N/M slot 忙碌」；strata 回退（prompt+generated /（context_max 或 model_info.context_window），busy=live.running，total=_props.total_slots） | collector slots（_fetch_slots collector.py:489）/ strata live | live_samples.context_max（db.py:176）；slots 为内存 | renderOvInference（app.js:1972-2030） | ✅ |
| O8 | 主机状态卡 6 项：CPU/内存/磁盘 I/O/网络/监测组件功耗/运行时间（ovHostCpu:241、ovHostMem:245、ovHostDiskR/W:252-253、ovHostNetR/W:259-260、ovHostPower:265、ovHostUptime:270） | /api/overview system（server.py:3071-3100；功耗=cpu_package_power_w+gpu_power_total_w 非 None 求和 server.py:3086-3093；uptime=now−inventory.boot_time 3094-3099） | system_collector（system.poll_interval_seconds=2s config.py:139） | system_samples（db.py:294）、system_daily（db.py:314） | renderOvSystem（app.js:2031-2083） | ✅ |
| O9 | GPU 状态卡：计数徽章/每卡迷你卡（利用率/显存/温度/功耗）/不可用提示（ovGpuState:281、ovGpuLine:281、ovGpuMini:286、ovGpuUnavailable:287） | /api/overview gpus（server.py:3102-3127 → _gpu_status_payload server.py:1479）；失败兜底：refreshOverview catch 中 streakReached("gpu")≥5 → 切「不可用」（app.js:1909-1918）；正常路径 renderOvGpu 内 streakOk（app.js:2098） | gpu_collector（nvidia-smi，gpu.poll_interval_seconds=2s config.py:129） | gpu_samples（db.py:190-208） | renderOvGpu（app.js:2084-2139；迷你卡 2105-2138，功耗 null→「不可用」2120-2121） | ✅ |
| O10 | 监测完整性卡 5 项：今日覆盖率/今日缺口(+丢失次值)/Token 数据风险/数据库状态(+次值)/最后采样(+时间戳)（dqCoverage:302、dqGapsToday:306、dqLossToday:307、dqTokenRisk:311、dqDb:315、dqDbHint:316、dqLastSample:320、dqLastSampleTs:321） | 主路：/api/overview integrity（server.py:3129-3171：coverage=100*(1−min(gap,window)/window) server.py:3140-3147；gap_count_today=get_gap_stats+open_gap 3148-3151；token_risk lost/time_uncertain/none 3152-3157；db_secondary 1.2.1 语义 3158-3165；last_sample_ts 三源 max 3166-3170）。legacy：/api/data/quality（server.py:3276-3340）+ /api/health（server.py:2789-2836）→ refreshDataQuality（app.js:3423-3431）→ renderDataQuality（app.js:587-658，仅 !ovLoaded 填 dq*） | collector gap 机制（collector.py:335 gap_threshold=poll*3、_maybe_open_gap:355、_close_open_gap:359；缺口原因 server_offline/monitor_restart/system_pause_or_sleep） | data_gaps（db.py:250-262：token_recoverable/possible_token_loss/resolved）、live_samples.timestamp | renderOvIntegrity（app.js:2142-2185：覆盖率 ≥99.9 ok/≥95 warn/else bad 2144-2150；风险三态 2160-2166；DB 四态+次值 2167-2176） | ✅ |
| O11 | 注意力/监测提醒（attention items） | /api/overview attention（server.py:3173-3272；build_attention_items server.py:551-570：severity error>warning>info 排序、截断[:3]、total_count/remaining/hidden；触发源：服务不可达/监控异常、DB 只读兼容/异常、样本过期（age>max(30, interval*3) server.py:3196-3197）、token 丢失、覆盖率<99.9、GPU/系统不可用、throttle、ECC、磁盘>90%） | 同上（聚合自各采集域） | 同上 | **无渲染函数**——grep attention 全 static/js 仅 3 处注释（app.js:1884/1888/3775），HTML 无对应区块 | ❌ 半实现：后端完整构建、前端零消费（D3） |
| O12 | 跳转链接：查看→usage/performance/system/gpu/history（data-goto，index.html:163/193/234/283/295） | — | — | — | 事件委托 app.js:3715-3721（注释：曾丢失处理器致点击无响应，已修复） | ✅ |
| O13 | ovKvCache 元素写入 | — | — | — | app.js:468（applyRuntime 内）；HTML 无 id="ovKvCache"（grep 全 static 仅 app.js 两处） | 🧊 死代码（D6） |
| O14 | dqOpenGap/dqOpenGapWrap 更新 | /api/data/quality open_gap | — | data_gaps（resolved=0） | app.js:639-642；HTML 无此 id（有 if 守卫不报错） | 🧊 死代码（D5） |

### 1.2 使用量页 #page-usage（index.html:330-466）

| # | 功能（控件 id） | 数据来源 API | 采集任务 | DB 表.字段 | 前端渲染 | 状态 |
|---|---|---|---|---|---|---|
| U1 | 时间范围分段（今天/7 天/30 天/本月/全部，usageRange:337） | 无直接 API；驱动 U3/U4/U5 查询参数 | — | — | 创建 app.js:3569-3575（ui.segmented，先于 /api/config 创建——手机 403 修复注释 3557-3560）；onChange→state.dailyRangeMode+setDailyRangeMode（app.js:2646-2659：非 today 范围回退日档并丢弃逐小时数据 2649-2655） | ✅ |
| U2 | 默认范围服务端同步 | /api/config（server.py:1274，loopback-only）ui.daily_default_days（config.py:179 默认 7） | — | — | loadConfig app.js:3661/3674-3681：≤1→today/≤7→7d/≤30→30d/≤62→month/else all，与当前不符则 set+setDailyRangeMode | ✅ |
| U3 | 自定义范围（日历按钮+弹层：开始/结束日期/提示/取消/应用，usageRangeCustom:339、usageRangePopover:347、usageRangeStart/End:348-349、usageRangeHint:350、usageRangeCancel/Apply:352-353） | /api/daily?start_date&end_date、/api/usage-summary 同参（dailyQuery app.js:2582-2596）；服务端校验 server.py:4355-4370（400：同给/格式/起≤止/止≤今天/跨度≤3650） | — | — | initCustomRange（app.js:3487-3555）：校验 3529-3531（「服务器今天」取 meta.today，缺失回退浏览器本地日期 3480-3486 ⚠️D13）；Enter 应用 3548；外点/Escape 关闭 3549-3554；弹层定位 3511-3519 | ✅（时区边界 ⚠️） |
| U4 | 使用汇总卡：Token 总量/实际计算（hero）+ Prompt/缓存复用/生成/复用率 4 格 + 构成条 + 日均/峰值日/覆盖率/缺口（sumHeroLogical:371、sumHeroCompute:376、sumPrompt:383、sumCached:384、sumOutput:385、sumReuseRate:388、sumCompTrack:395、sumDailyAvg:408、sumPeakDay:412、sumCoverage:416、sumGap:420、sumGapLoss:421、sumRangeLabel:363） | /api/usage-summary（server.py:4646-4755：与 /api/daily 同参数同窗口同构；totals；复用率=round(cached/(prompt+cached)*100,**2**) 分母 0→null；daily_avg_logical=logical/valid_days；peak_day=max(logical)；加权覆盖率 _range_coverage_window server.py:4508-4532；gap_seconds/gap_count/possible_token_loss 逐日聚合；valid_days/calendar_days/no_data_days） | collector + strata_collector（双 provider 同表累加） | daily_usage（聚合）+ live_samples（窗口）+ data_gaps | refreshUsageSummary（app.js:435-442）→ renderUsageSummary（app.js:354-390+：构成条 total=0 不渲染分段 371-379）；范围标签 rangeLabel（app.js:335-352：今天·截至 HH:MM 取 meta.server_now_hhmm 341-342；本月取 state.ovSummary.month_key 344-347；「N 天有数据」取 state.dailyData.length 357-358） | ⚠️ 数字与标签刷新不同步（D1：标签每 2s 更新、数字停留旧值） |
| U5 | 趋势图·日档（堆叠柱 Prompt/缓存复用/生成 + tooltip 总量 + >31 天 dataZoom + 空态，usageTrendRange:434、usageTrendHint:435、chartUsageBox:439、chartUsage:440） | /api/daily（server.py:4422-4506：days/all/month/custom 参数、_with_derived、_day_quality server.py:4213-4261（1.3.7 S7：过去日无 daily 行→null 不伪造 100%）、range 元数据含 today/server_now_hhmm） | 同 U4 | daily_usage + live_samples + data_gaps | refreshDaily（app.js:2598-2610）→ renderUsageTrend（app.js:2614-2633；>31 天提示「可拖动缩放」2631）→ charts.renderUsageChart（charts.js:380-451：stack 3 series、tooltip「Token 总量」回退 p+c+o、dataZoom longRangeDataZoom、空态文案、animation:false） | ✅ |
| U6 | 趋势图·时档（今天逐小时，仅 today 范围可用） | /api/today-hourly（server.py:4608-4644：live_samples 当日按 local 小时桶累加 delta；只返回有样本小时；返回 date/today/hours） | collector（每轮 delta 落库） | live_samples.prompt_delta/cached_delta/output_delta（db.py:169-171） | 粒度分段 app.js:3577-3586（day/hour）；refreshTodayHourly（app.js:2635-2644）→ charts.renderUsageHourlyChart（charts.js:456-514：x=0-23「HH:00」、缺失小时不插 0（455 注释）、tooltip 各 series 求和）；todayHourlyFetched 惰性首取（app.js:2624-2627） | ⚠️ 停留页面时不随轮询刷新（D1） |
| U7 | 每日明细表 9 列（日期/总量/实际计算/Prompt/缓存复用/生成/复用率/覆盖率/缺口，dailyTbody:461）+ 移动端 Day Cards（dailyDayCards:453） | 同 U5 /api/daily | 同 U4 | daily_usage.* + 每日 coverage/gap_count/possible_token_loss（_day_quality） | renderDailyTable（app.js:2525-2579）：范围日期序列 _dateSeq 补空档 2539-2541；缺失日语义「未开始监测」/「今天 · 暂无有效数据」2547-2553；覆盖率配色 ≥99.9 ok/≥95 warn/else bad 2555-2558；缺口配色（0→ok、丢失→bad、else warn）2559-2561；复用率 c/(p+c) 分母 0→NA 2562-2566；空态单行 2533-2538 | ✅ |
| U8 | （关联）daily_usage CSV 导出 | /api/data/export/daily.csv（server.py:4263-4330：reuse_rate_percent 同口径、公式注入防护 AUDIT-SEC-003；入口在设置/数据管理区，非本页按钮） | — | daily_usage + data_gaps | _build_daily_csv_body（server.py:4263） | ✅（API.md:98 有载） |

## 2. 数据流图（文字版）

**采集侧（两条 provider 链，落同一套表）：**
```
llama.cpp /metrics ──2s──> collector.hot_round (collector.py:537)
   → _handle_valid_sample (collector.py:1057：core_reset 预判→gap 闭合→保护模式跳过→persist_sample)
   → persist_sample (collector.py:1184：counter 消毒/Reset 检测/TPS 计算)
   → db.apply_sample 单事务 (db.py:1256)：state Counter 基线 + live_samples 插入 + daily_usage 累加 + 48h 清理
Strata /metrics+telemetry ──> strata_collector.persist_sample (strata_collector.py:1876-1954)
   → db.apply_sample + daily_usage_by_source（来源分表，与 daily_usage 永不相加 db.py:455-457）
GPU nvidia-smi ──2s──> gpu_collector → gpu_samples/gpu_daily
系统 ──2s──> system_collector → system_samples/system_daily
```

**总览页（全部经 /api/overview 一次取齐，server.py:2839）：**
```
UI 服务卡 ← renderOvService(app.js:1925) ← /api/overview.service ← collector.last_snapshot/_props + db.get_latest_live_sample(db.py:1246)
徽章(检测中/加载中) ← applyStatus(app.js:184) ← /api/status(server.py:1157)
UI 今日用量 ← renderOvUsage(app.js:1950) ← /api/overview.usage_today(server.py:2926) ← db.get_daily_usage(db.py:1132) ← daily_usage
  bootstrap(!ovLoaded) ← renderSummaryCards(app.js:309) ← /api/summary(server.py:4176)
UI 推理状态 ← renderOvInference(app.js:1972) ← /api/overview.inference(server.py:2943) ← live_samples 最新行 + collector._ov_tps_streak + daily_usage(MTP) + slots/runtime
  legacy(!ovLoaded) ← renderOvMtpRate(app.js:1847) ← /api/mtp(server.py:4805) ← daily_usage 今日行 + mtp_position_daily
UI 主机状态 ← renderOvSystem(app.js:2031) ← /api/overview.system(server.py:3071) ← system_samples
UI GPU 卡 ← renderOvGpu(app.js:2084) ← /api/overview.gpus(server.py:3102→1479) ← gpu_samples
UI 监测完整性 ← renderOvIntegrity(app.js:2142) ← /api/overview.integrity(server.py:3129) ← db.get_day_sample_bounds(db.py:1206)+get_gap_stats(db.py:1539)+collector.open_gap_property(collector.py:351)
  legacy(!ovLoaded) ← renderDataQuality(app.js:587) ← /api/data/quality(server.py:3276)+/api/health(server.py:2789)
[未接线] /api/overview.attention(server.py:3173) → （无消费者）
```

**使用量页：**
```
usageRange 分段/自定义弹层 → state.dailyRangeMode/customRange → dailyQuery(app.js:2582)/usageSummaryQuery
  → /api/daily(server.py:4422：参数校验→_resolve 窗口→db.get_daily_usage+get_live_samples(hours=None)+逐日 get_gap_stats→_with_derived+_day_quality(4213))
     → refreshDaily(app.js:2598) → state.dailyData/dailyRangeMeta
        → renderUsageTrend(app.js:2614) → charts.renderUsageChart(charts.js:380)
        → renderDailyTable(app.js:2525)（桌面表+移动日卡）
        → renderUsageSummary(app.js:354)（标签部分）
  → /api/usage-summary(server.py:4646) → refreshUsageSummary(app.js:435) → state.usageSummary → renderUsageSummary 数字
粒度=hour 且范围=today → /api/today-hourly(server.py:4608) → refreshTodayHourly(app.js:2635) → charts.renderUsageHourlyChart(charts.js:456)
```

## 3. 轮询/刷新行为

调度器：polling.js（中央注册、in-flight 守卫 polling.js:86、最小间隔 1000ms polling.js:36、可见性=document.visibilityState AND window.__appVisible polling.js:23-30、回前台立即全量刷新 polling.js:111-139、失败 streak 阈值 5 polling.js:176-188）。注册集中在 init()（app.js:3832-3970），startAll() 在 loadConfig 之后（app.js:4041）。

| 轮询任务 | 端点 | 间隔 | 可见性/页面守卫 | 注册行 | 与两页的关系 |
|---|---|---|---|---|---|
| overview | /api/overview | R（恒 2000ms，见 D2） | visibleOnly:true + currentPage==="overview" 双守卫 | app.js:3841-3844 | 总览页唯一主数据源 |
| status | /api/status | R | visibleOnly:true，全页 | app.js:3836 | 总览徽章/离线横幅 |
| runtime | /api/runtime | R | visibleOnly:true，全页 | app.js:3837 | MTP 能力位（总览）+性能页 |
| gpuStatus | /api/gpu/status | R | visibleOnly:true，**全页无页面守卫** | app.js:3838 | 渲染 GPU 页元素（applyGpuStatus app.js:3433-3454）——在总览/使用页也每 2s 空转 |
| summary | /api/summary | 2000/2000 | visibleOnly:**false**（隐藏页也跑） | app.js:3846 | 总览今日卡 bootstrap + 使用页 month_key/标签 |
| dataQuality | /api/data/quality + /api/health | 2000/2000 | visibleOnly:**false** | app.js:3847 | 总览完整性 legacy 路（!ovLoaded 才填 DOM） |
| mtp | /api/mtp | 2000/2000 | visibleOnly:**false**，全页含隐藏 | app.js:3944-3946 | ovLoaded 后 renderOvMtpRate 直接 return（app.js:1852）→ 纯浪费 |
| daily | /api/daily | 2000/2000 | visibleOnly:true；run 内 usage|history 才刷新 | app.js:3947-3962 | 使用页主数据；**3956-3960 死代码（D1）** |
| updates/updatesProgress | 更新检查 | 30s/1s | 全局 | app.js:4020-4031 | 横幅，与两页无关 |

**进页钩子**（registerPage）：overview → refreshOverview+refreshStatus（app.js:3773-3779）；usage → ensurePageCharts+refreshDaily+refreshUsageSummary+refreshSummary+（today+hour 时）refreshTodayHourly（app.js:3780-3784）。切范围 setDailyRangeMode（app.js:2646-2659）与切粒度（app.js:3582-3585）立即重拉。

**页面不可见时**：浏览器 tab 隐藏或 pywebview 窗口 hide（window.__lmSetVisible polling.js:161）→ visibleOnly:true 任务全部跳过（overview/daily/status/runtime/gpuStatus 停）；summary/dataQuality/mtp 仍每 2s 打（visibleOnly:false）；恢复可见→refreshAllNow 立即全量。使用页停留期间：/api/daily 每 2s、/api/usage-summary 与 /api/today-hourly **不再刷新**（D1 后果），仅标签经 summary→renderUsageSummary 链路每 2s 重渲染。

**R 恒 2s 缺陷**：var R = Math.max(1, cfgUi.refreshIntervalSeconds) * 1000（app.js:3834）在 init() 同步段求值；而 cfgUi.refreshIntervalSeconds 由 await loadConfig()（app.js:4034，IIFE 4033-4042）写入 → 注册时仍是默认值 2 → 所有 R 轮询恒 2000ms，ui.refresh_interval_seconds 改大改小均无效；app.js:3839 注释「前台 ~5s」过期。

## 4. 配置键影响（config.json → 两页）

| 键（config.py 默认） | 影响 | 生效路径 | 现状 |
|---|---|---|---|
| ui.theme（:180 "system"） | 全站主题（含两页） | loadConfig→setThemeMode（app.js:3662/3672）+ 设置页 | ✅ 唯一热生效 |
| ui.daily_default_days（:179 =7，1~3650） | 使用页默认范围（U2 映射） | loadConfig app.js:3661/3674-3681 | 改后需重启（仅启动时读一次） |
| ui.refresh_interval_seconds（:178 =2.0） | 名义上=前端刷新节奏 R | app.js:3834（**恒 2s，D2 失效**）；兜底进 state.pollIntervalSec（app.js:3664-3668，仅当 collector.poll_interval_seconds 缺失） | ❌ 实际无效 |
| collector.poll_interval_seconds（:115 =2.0） | 采集节奏→两页数据新鲜度；gap 阈值=poll*3（collector.py:335）；前端 pollIntervalSec（app.js:3664） | collector._hot_loop（collector.py:990-1016） | 需重启 |
| collector.live_retention_hours（:116 =48） | live_samples 保留→/api/today-hourly、覆盖率窗口、吞吐窗口 | collector 48h 清理（collector.py:13-16 文档） | 需重启 |
| llama_server.url（config.py:105） | 服务卡地址显示（去 scheme）+采集目标 | loadConfig app.js:3670-3671（lastConfigUrl→ovServerUrl） | 需重启 |
| gpu.poll_interval_seconds（:129 =2.0）/ system.poll_interval_seconds（:139 =2.0） | 总览 GPU 卡/主机卡数据新鲜度 | gpu/system 采集循环 | 需重启 |

PUT /api/config（server.py:1360）只写盘不推送前端，无任何「配置变更→轮询器/分段控件热更新」机制。

## 5. 缺陷/缺口清单（证据明确，按严重度）

**正确性**
- **D1 🔴 使用页轮询死代码**：app.js:3954 `if (p === "usage" || p === "history") return refreshDaily();` 先 return，app.js:3956-3960 `if (p === "usage") { extra=[refreshUsageSummary()]; … Promise.all(extra); }` 永不可达。后果：停留使用页时 /api/usage-summary、/api/today-hourly 只在进页/切范围/切粒度时刷新；汇总卡数字随时间陈旧，而 sumRangeLabel「N 天有数据/今天·截至 HH:MM」每 2s 更新（summary poller→renderSummaryCards app.js:324→renderUsageSummary app.js:357-358）→ 标签与数字不一致窗口。时档曲线同理不自动增长。
- **D2 🔴 ui.refresh_interval_seconds 失效**：app.js:3834 在 app.js:4033-4034 await loadConfig() 之前求值 R，恒 2000ms；且轮询注册后不再更新（设置页改值也无法热应用）。app.js:3839 注释「前台 ~5s」与实现不符。
- **D13 ⚠️ 自定义范围「今天」口径分裂**：前端 _serverTodayDate 优先 meta.today、缺失回退浏览器本地日期（app.js:3480-3486），服务端校验用服务器 local_date（server.py:4360-4366 400）→ 跨时区客户端可先通过前端校验再被 400 拒绝（或反之放行超范围日期）。
- **D14 ⚠️ 缓存复用率舍入精度不一致**：/api/overview usage_today round(...,1)（server.py:541）vs /api/usage-summary round(...,2)（server.py:4646-4755）——总览卡与使用页汇总卡同屏可现 0.1pp 级差异。

**功能完整性**
- **D3 ❌ attention 半实现**：后端 server.py:3173-3272 完整构建（排序/截断/计数，build_attention_items server.py:551-570），前端零消费（grep attention 仅 app.js:1884/1888/3775 注释；index.html 无区块）。
- **D4 🟠 /api/range-stats 死端点**：server.py:4534-4606（文档串自称「供使用汇总的采集覆盖区」），grep static/ 无任何 JS 引用；功能已被 /api/usage-summary 内联同口径取代（_range_coverage_window server.py:4508-4532）。
- **D5 🧊 dqOpenGap/dqOpenGapWrap 死代码**：app.js:639-642 引用，HTML 无对应 id（有 if 守卫，不报错但永不执行）。
- **D6 🧊 ovKvCache 死代码**：app.js:468（applyRuntime 写入），HTML 无 id="ovKvCache"（KV Cache 使用率已按 app.js:444-447 注释从主布局移除）。
- **D15 🧊 renderOvMtpRate legacy 链路**：app.js:1847-1865（!ovLoaded 才生效）+ /api/mtp 全页 2s 轮询（app.js:3944-3946）。ovLoaded 后该轮询对总览无输出——v1.5.0 应决策去留。
- **D17 ⚠️ gpuStatus 轮询无页面守卫**：app.js:3838（visibleOnly:true 但 run 无 currentPage 判断）→ 在总览/使用页每 2s 拉 /api/gpu/status 渲染隐藏的 GPU 页元素；总览 GPU 卡实际由 /api/overview 驱动。
- **D18 ⚠️ 使用页无新鲜度/stale 指示**：总览页有状态徽章+失败兜底（app.js:1903-1918），使用页仅有 sumRangeLabel 的「截至 HH:MM」间接信号；服务器离线时 /api/daily 持续返回旧数据，页面无从分辨。

**性能**
- **D9 🟡 /api/daily 与 /api/usage-summary 每请求全量扫描**：db.get_daily_usage() 全行 + db.get_live_samples(hours=None) 全量（48h 保留≈3.4 万行；db.py:1176 默认 48h，此处传 None）+ 逐日 get_gap_stats（server.py:4449-4506 / 4673-4755）。usage 页 2s 轮询 + history 页共用同一 daily poller（app.js:3954）→ SQLite 读放大。/api/today-hourly 同样 hours=None 全扫（server.py:4617）。
- **D8 🟡 隐藏页空转轮询**：summary/dataQuality/mtp visibleOnly:false 每 2s（app.js:3846/3847/3944-3946）；/api/mtp 在 ovLoaded 后输出被丢弃（D15），/api/summary 的 month/total 数字两页均不渲染（前端仅 month_key 用于标签）——D10 并入此条。
- **D7 🟡 mtpRange 轮询两分支相同**：app.js:3939-3940（if today return refreshMtpRange(); return refreshMtpRange();），注释「历史 60s」未实现（性能页，轻微）。

**文档过期（以代码为准）**
- **D11 📄 API.md:129**「前端轮询：Dashboard 每 1s 更新（仅窗口可见时）、daily/gpu/update 各有…」——实际 1.2 起统一 2s；realtime 1s 仅性能页（app.js:3889-3896）。
- **D12 📄 UI_TEST_MATRIX.md:94-95**「拆成 12 个细粒度任务（status/runtime/gpuStatus/gpuLive 5–15s + summary/live/dq 30s + gpuDaily/mtp 60s + daily 120s + updates 30s/1s）」——实际除 realtime/realtime 1s 与 strata 慢任务 30s 外全部 2s。
- **D16 📄 API.md:27**「/api/summary Today & Total token 汇总（含 MTP 派生字段）」——未提及实际返回的 month/month_key（server.py:4196-4207，phase16b 修复产物）。
- METRICS_DEFINITIONS.md:61-67（覆盖率=监控连续性非准确率）、:130-135（slot 级 vs 历史级缓存复用率口径区分）与代码一致 ✅。

## 6. v1.5.0 改进建议（正确性 > 功能完整性 > 实时性 > 性能）

**正确性**
1. 修 D1：daily poller 合并为 if (p==="usage") return Promise.all([refreshDaily(), refreshUsageSummary(), cond&&refreshTodayHourly()])；history 保持只 refreshDaily。
2. 修 D2：轮询注册移到 await loadConfig() 之后（app.js:4033 IIFE 内），或把 intervalMs 改为函数/支持 LM.poll.setInterval(name, ms) 热更新；同步修正 app.js:3839 注释。
3. 统一缓存复用率舍入（D14）：两处同 round 精度（建议 2 位）。
4. 自定义范围「今天」统一以服务器为准（D13）：meta 未达时禁用应用按钮或把客户端日期随请求上送由服务端判定。

**功能完整性**
5. 落地 attention（D3）：总览页新增「监测提醒」区块（或并入监测完整性卡），消费 items/total_count/hidden；无 item 时整块隐藏。
6. 清理死代码：删 /api/range-stats（D4，或标注 deprecated）、dqOpenGap（D5）、ovKvCache（D6）、mtpRange 死分支（D7）；决策 renderOvMtpRate+/api/mtp 去留（D15）——建议保留但降频为 visibleOnly+概览首载前，或并入 /api/overview 后删除。
7. gpuStatus 轮询加 currentPage()==="gpu" 守卫（D17）。
8. 使用页增加数据新鲜度 badge（D18）：复用 freshness-badge 组件，以 dailyRangeMeta.server_now + live_samples 最新时间戳计算 stale 阈值，离线/陈旧时显式提示。

**实时性（v1.5.0 中央调度器+数据新鲜度目标）**
9. 为两页所有数据源标注「数据时间戳+新鲜度阈值」：总览已有 integrity.last_sample_ts（server.py:3166-3170），使用页各卡建议按域拆分时间戳（daily_usage 聚合时刻 vs live_samples 时刻），陈旧域局部降级显示。
10. 配置热生效：PUT /api/config 成功后前端增量应用（轮询间隔、daily_default_days、theme 已热），消除「除 ui.theme 外全部重启」。
11. 可见性策略复核：summary/dataQuality/mtp 改 visibleOnly:true 或按页依赖（仅 overview/usage/history 可见时跑）（D8/D10）。

**性能**
12. /api/daily、/api/usage-summary、/api/today-hourly 增量化（D9）：live_samples 改按日范围查询（get_live_samples 已支持 hours 参数，db.py:1176/1206 有 get_day_sample_bounds 可复用）；gap 聚合结果加 2-5s TTL 缓存或内存增量；/api/summary 去掉无消费者的 month/total 计算或降频。
13. 使用页 2s 全量 /api/daily 可降为「变化驱动」：今天范围按 2s，历史范围（7d/30d/month/all）降频（数据仅随采集日切变化）。

## 7. 附：测试覆盖与文档口径

**覆盖这两页的测试文件**（grep tests/ 实证）：
- tests/test_api_dashboard.py:226-349 —— /api/daily 自定义范围、/api/usage-summary（含空范围 298-322）、/api/today-hourly（349）、daily.csv 自定义范围；67-133 month/all 过滤（AUDIT-1.1.1 BUG-1111-005 回归）。
- tests/test_api.py:169-405 —— /api/summary、/api/daily 参数 422、/api/mtp 三态+跨日（GAP-001 回归 368-405）、/api/mtp/range。
- tests/test_data_quality.py:213-403 —— /api/data/quality+/api/health、AUDIT-DB-003 按日范围、过去无 daily 行不渲染伪 100%（397-403）。
- tests/test_phase16b_summary.py:106-223 —— summary month 后端计算、daily all=true。
- tests/test_strata_api.py:242-367 —— /api/overview provider 感知。
- tests/test_gpu_api.py:328-503 —— /api/mtp num_drafts+positions。
- tests/test_local_only_api.py:113 —— /api/summary loopback-only。
- tests/test_data_management.py:415-455 —— reset-statistics 后 summary/data quality 清空。
- tests/test_ui_terminology.py:298-299 —— refreshMtp 拉 /api/mtp 的文案断言（前端静态断言）。
- 采集/落库层：test_collector.py、test_strata_collector.py、test_persistence.py、test_reliability.py:685、test_migration.py、test_realtime_133.py。
- 缺口：无针对「使用页轮询死代码（D1）」「R 恒 2s（D2）」的前端行为测试（test_ui_terminology 仅做源码字符串断言）。

**文档与代码冲突汇总（以代码为准）**：API.md:129（1s→2s）、UI_TEST_MATRIX.md:94-95（12 任务差异间隔→统一 2s）、API.md:27（summary 漏 month/month_key）；API.md:23（overview 描述）、METRICS_DEFINITIONS.md:61-67/130-135 与代码一致。
