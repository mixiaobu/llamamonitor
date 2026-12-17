# TokenMonitor v1.5.0 阶段一审计 — 性能页（#page-performance）完整功能盘点（closing 版）
（audit-performance 子代理 closing 报告，2026-12-17 13:36 送达，全文存档；与 performance.md 互补——本份侧重指标口径链路与逐区块盘点）

审计范围：static/index.html:469-955（#page-performance；#page-perf「性能分析」是 1.4.0 另一页，不在本页范围）。版本 1.4.2。所有结论经代码求证。

## 1. 功能清单表

状态标记：✅完整 / ⚠️部分 / ❌缺失或损坏 / 📄文档过期 / 🧊死代码

### A. 实时性能摘要（index.html:483-504）+ 新鲜度徽章

| 用户可见功能 | 数据来源 API | 采集任务 | DB 表.字段 | 前端渲染函数 | 状态 |
|---|---|---|---|---|---|
| 新鲜度徽章（实时/轻微延迟/数据延迟/状态未知，index.html:476-478） | /api/realtime（server.py:1113）freshness.sample_timestamp | HOT 2s（collector.py:856-867） | 内存态（不落库） | renderFreshnessBadge app.js:2418-2432+；驱动者 refreshRealtime app.js:2268-2289 | ✅ 四态 ≤2s/2-10s/10-30s/>30s（METRICS_DEFINITIONS.md §10）；离线→"服务器不可用 · 历史值"（app.js:2424-2428） |
| Prompt TPS 卡片（perfPromptTps，index.html:486） | /api/status（server.py:1157）prompt_tps | HOT 2s：llama=/slots 计数器 delta（collector.py:778-838 _update_slot_tps）；Strata=遥测/引擎窗口速率（server.py:638-678 _strata_realtime_tps） | 内存态快照（live_samples 另存 2s 序列） | applyStatus app.js:288-289 | ✅ 0→"0 tok/s"，null→"--" |
| Decode TPS 卡片（perfDecodeTps，index.html:490） | 同上 decode_tps | 同上 | 同上 | 同上 | ✅ |
| 处理中请求（perfProcessing，index.html:494） | /api/runtime（server.py:1998）requests_processing | llama=llamacpp:requests_processing（metrics_parser.py:141-154）；Strata=telemetry work.active→live.running（strata_collector.py:1876-1962） | live_samples.requests_processing（db.py:166-179） | applyRuntime app.js:448-479 | ✅ |
| 等待中请求（perfQueued，index.html:498） | /api/runtime requests_deferred | llama=llamacpp:requests_deferred；Strata=work.queued→live.waiting | live_samples.requests_deferred | 同上 | ⚠️ info-tip 文案 llama 中心（index.html:497），Strata 复用同一元素未区分 |
| 活跃 Slot（perfActiveSlots，index.html:502） | llama：/api/llama/slots（server.py:1685）is_processing 计数；Strata：/api/strata/live（server.py:2024）slots.length/live.running | /slots 直读（2s） | 不落库 | renderActiveSlots app.js:491-499；Strata 分支 app.js:3017-3021 | ✅ |

### B. Token 吞吐率（index.html:506-524）

| 用户可见功能 | API | 采集 | DB | 渲染 | 状态 |
|---|---|---|---|---|---|
| 时间范围分段控件 15/60/360/1440 分钟（perfThroughputRange，index.html:511；默认 60） | —（控件） | — | — | 创建 app.js:3602-3613 → state.throughputRangeMinutes → refreshThroughput app.js:2664-2677 | ✅ 先于 /api/config 创建（手机 403 修复，app.js:3557-3560 注释） |
| 窗口加权平均一行（perfWindowAvg，index.html:515） | /api/throughput?minutes=（server.py:4757-4790，Query ge=15 le=1440 钳制）window_avg | 同上 | live_samples（db.py:166-179，idx timestamp） | _throughput_window_avg server.py:458-500（Σprompt_delta/Σprompt_seconds、Σoutput_delta/Σpredicted_seconds；分母≤0→None 绝不 0/Inf）；前端 renderThroughputMeta app.js:2680-2711 | ✅ 加权平均在原始样本算，降采样只画图（server.py:4780-4782） |
| 可用数据不足标注 + "查看监控历史"链接（index.html:520-522） | 同上 available_minutes/window_minutes/last_activity_ts | — | — | app.js:2698-2710（window_minutes<minutes→partial 注记；link 显示条件=数据不足或 samples<3）；data-goto="history" 跳历史页 | ✅ |
| Prompt TPS / Decode TPS 双序列时序图（chartTps，index.html:516-518） | /api/throughput samples | HOT 2s → WARM 2s 落库（collector.py:840-854 _persist_round、1184-1309 persist_sample） | live_samples.prompt_tps/decode_tps（db.py:166-179）；>2000 点 bucket 降采样（server.py:503-532 _downsample_throughput） | renderTpsChart charts.js:536-617；缺口断线 _gapBreaks charts.js:525-534（阈值=pollIntervalSec×3，默认回退 5） | ⚠️ 仅 Prompt/Decode TPS 两序列——**无 TTFT/TPOT 序列**（llama.cpp 链根本没有延迟 histogram，见缺陷 #4）；空态"暂无推理吞吐数据"（charts.js:547-550）；真实 0 TPS 仍画 0（charts.js:542-543 注释） |
| 图表悬停提示（时间+两路 TPS+处理中请求数） | — | — | — | charts.js tooltip（renderTpsChart 内） | ✅ |

### C. 运行时状态（index.html:526-559）

| 功能 | API | 渲染 | 状态 |
|---|---|---|---|
| 活跃 Slot / 总 Slot（rtSlots，index.html:536） | llama：/api/realtime slots.active/total（1s 独占，app.js:2404-2410）+ /api/llama/slots；Strata：strataLive | renderRealtime/renderActiveSlots | ✅ |
| 平均忙碌 Slot / Decode（rtBusySlots，index.html:540，js-llama-only） | /api/runtime busy_slots ← llamacpp:n_busy_slots_per_decode | applyRuntime app.js:448-479 | ✅（Strata 隐藏该项；但 Strata 落库 busy_slots=_processing 语义不同，见缺陷 #3） |
| 当前序列长度 + 上下文进度条（rtCurrentSeq/CtxBar/CtxHint，index.html:544-546，js-llama-only） | /api/llama/slots 逐 slot n_prompt_tokens+next_token.n_decoded 最大值 | renderCurrentSequence app.js:503-544（bar warn≥85/crit≥95；无活跃→"空闲"） | ✅ |
| 最大观测序列长度（rtTokenMax，index.html:550，js-llama-only） | /api/runtime n_tokens_max ← llamacpp:n_tokens_max | applyRuntime | ✅ |
| 上下文窗口上限（rtContextMax，index.html:554） | /api/runtime context_max → 三级兜底：slots[0].n_ctx → Strata model.context_window | applyRuntime（1.3.7 S4 防 NA 竞态） | ⚠️ Strata 路径=context 静态配置值非运行时剩余（strata_collector.py:1876-1962 注释） |

### D. MTP 段（index.html:561-607，llama.cpp 专属；Strata 由 applyProviderLayout app.js:2771-2794 隐藏）

| 功能 | API | 采集 | DB | 渲染 | 状态 |
|---|---|---|---|---|---|
| 范围控件 today/7/30/全部（perfMtpRange，index.html:567） | — | — | — | app.js:3615-3626 → state.mtpRange → refreshMtpRange app.js:2243-2252 | ✅ |
| 6 项摘要：接受率/Draft Token/已接受/验证步数/平均 Draft 长度/平均接受长度（index.html:573-591） | /api/mtp/range（server.py:4867-4945：days≤365 或 all；区间求和；avg=draft/steps，steps≤0→None server.py:4940-4941） | Counter：llamacpp:spec_decode_*（draft/accepted/per-position 独立 reset 检测 collector.py:1184-1309） | daily_usage.draft_tokens/accepted_tokens/draft_sequences（db.py:155-164） | applyMtpRange app.js:2199-2233（分母 0→"暂无样本"/NA，不 0%） | ✅ |
| 状态注脚三态（mtpStateNote，index.html:592） | 能力位 /api/runtime capabilities.mtp | — | — | mtpEnabled() app.js:1869-1879（capabilities.mtp + slots speculative/speculative.types 综合）；注脚 app.js:2205-2216 | ✅ |
| 接受率趋势图（chartMtp，index.html:595-598） | /api/mtp/range days[]（缺失日 accept_rate=null） | 每日落库 daily_usage | daily_usage（永久，METRICS_DEFINITIONS.md §7） | renderMtpChart charts.js:703-750（category 轴保留全部日期位、null 断线 connectNulls:false、y 0-100%、showSymbol≤7 天） | ✅ 仅按天粒度（无小时级） |
| 按位置已接受 Token 柱图（chartMtpPos，index.html:600-603） | /api/mtp/range positions[]（仅 count 无分母，server.py:4886-4887） | per-position Counter（collector.py 独立 reset） | mtp_position_daily（db.py:181-186，PK(date,position)） | renderMtpPosChart charts.js:757-798（tooltip 禁算分位置接受率） | ⚠️ 空态文案"llama-server **今日**尚未报告…"与区间数据源（7/30/all）不符（缺陷 #2） |
| 子标题随范围（mtpTrendSub/mtpPosSub，index.html:596/601） | — | — | — | rangeTrendLabel app.js:2235-2241 | ✅ |

### E. Slot 监控（index.html:609-622）

| 功能 | API | 渲染 | 状态 |
|---|---|---|---|
| Slot 表/卡（llmSlotList，index.html:619；Desktop 紧凑 Table / Mobile Card） | llama：/api/llama/slots（server.py:1685）；Strata：/api/strata/live | refreshSlots app.js:3403-3421 → LM.system.renderSlotsOnly；Strata→refreshStrataLive app.js:3405-3409 | ✅ 一次拉取驱动顶部活跃 Slot+运行时+表/卡，避免重复请求（app.js:3861-3862 注释） |

### F. 模型与运行环境（index.html:884-919）

| 功能 | API | 渲染 | 状态 |
|---|---|---|---|
| 别名/量化/参数量/文件大小/上下文窗口/训练上下文/并行 Slot/模态/构建（index.html:892-914） | llama：LM.system.refreshLlamaInfo（/api/llama/info+/props+/v1/models）；Strata：/api/strata/live model | perfModel poller app.js:3869-3876（2s，非 strata；strata 跳过避免互覆）；标签重写 applyProviderLayout app.js:2779-2793 | ✅ |

### G. Strata 专属段（#strataOnly，index.html:625-882；llama 时隐藏）

| 功能 | API | 采集 | 渲染 | 状态 |
|---|---|---|---|---|
| 当前阶段九态（stPhase，index.html:637） | /api/realtime activity.state | 统一活动判定（METRICS_DEFINITIONS.md §10） | renderRealtime app.js:2345-2346；标签表 app.js:2294-2299；1.3.7 S3 非活跃不显示引擎原始 phase | ✅ |
| 当前生成速度 + 窗口副标（stTokS，index.html:641-642） | /api/realtime throughput.current_decode_tps/current_prompt_tps（阶段路由 reading→prompt） | _strata_realtime_tps server.py:638-678（要求 act.active+源佐证/confidence authoritative，否则 None——1.3.7 S2） | app.js:2347-2357；hint="引擎 Ns 窗口" | ✅ |
| 平均生成速度/Prompt 处理速度（stTokSMean/stPrefill，index.html:646/650） | average_decode_tps/average_prompt_tps（live.tok_s_mean/prefill_tok_s_mean） | 同上 | app.js:2358-2359 | ✅ |
| 服务整体输出吞吐（stAggTps，index.html:667-668） | aggregate_output_tps（Telemetry Counter 差分，同实例、不倒退、Δt≤30s、首采样 null） | Native Telemetry | app.js:2360-2365；hint="Counter 差分口径" | ✅ |
| 处理中/等待请求（stRunning/stWaiting，index.html:654/658） | requests.active（telemetry work.active 优先）+slots.active（Slot 外）；requests.waiting | 同上 | app.js:2381-2385 | ✅ |
| 当前请求进度 + Prompt Read 副标（stProgress，index.html:662-663） | tokens.generated/max_tokens、progress.prompt_read/prompt_total/elapsed_s | 同上 | app.js:2386-2403 | ✅ |
| 当前请求缓存复用（stReuse，index.html:672-673） | progress.reused/prompt_tokens（当前请求口径非生命周期累计） | 同上 | app.js:2366-2378 | ✅ |
| 最新请求首 Token（stFirstToken，index.html:677-678） | request_lifecycle.requests[].first_engine_token_s（服务器侧口径，非客户端端到端 TTFT） | 事件跟踪器 | _stFirstToken app.js:2310-2329（<10s 两位小数） | ✅ |
| 思考恢复/引擎运行时长/并发（stRecoveries/stUptime/stConcurrency，index.html:682/686/690） | /api/strata/live live.reasoning_recoveries（仅 busy）、uptime（/v1/status 5min，server.py:2387-2401） | _poll_v1_status（5min+COLD 任务） | renderStrataLive app.js:2830-2843 | ✅ |
| 延迟分布 TTFT/ITL/E2E P50/P95（stLat*，index.html:697-727）+ 范围控件 15/60/360（index.html:702） | /api/strata/latency?minutes=（server.py:2316-2360，≤1440，非 Strata 404） | COLD 15s：_poll_histogram_and_hardware strata_collector.py:1499-1585（vllm:time_to_first_token/inter_token_latency/e2e_request_latency→ttft/itl/e2e :1532-1536；bucket delta reset 感知；仅 delta>0 落库） | latency_histogram（db.py:508-517）；known_le_axes strata_collector.py:1587-1608 补零（否则 (1,2.5] 被当 (0,2.5] P50 偏低）；histogram_quantile 线性插值；count=0→null（server.py:2348-2353）；前端 refreshStrataLatency app.js:3171+；itl_is_estimate=true（server.py:2358） | ✅ ITL 标注"估计"（decode_s/(output-1)，METRICS_DEFINITIONS.md §9.1）；补零有回归测试（test_fake_servers_integration.py:228-257） |
| 会话缓存与 Draft 9 项（stCC*，index.html:729-782） | /api/strata/live conversation_cache（strata_parser 白名单 §55-§59） | /metrics COLD/低频 | 内存态不落库；renderStrataLive app.js:2847+ | ✅ |
| Draft 加权接受率（stDraftRate，index.html:776-777） | draft_aggregate（aggregate_draft_stats Σaccepted/Σoffered，非算术平均，server.py:2060-2062） | recent_requests 内存 | 不落库 | ✅（METRICS_DEFINITIONS.md §9.3） |
| 最近请求列表（stReqList，index.html:795）+ "查看更多"（stReqMoreBtn，index.html:789） | /api/strata/live recent_requests；展开→/api/strata/requests?limit=200（server.py:2362-2385：limit≤20 复用内存，>20 按需全量+30s TTL 缓存，clamp≤200） | Strata 内存态不落库 | toggleStrataReqsMore app.js:3218-3242（strataReqsLoading 防重入） | ✅ |
| 后端硬件 9 项（stHw*，index.html:811-830；标注"Strata 主机"stHwSub） | /api/strata/live hardware（backend_hardware，§62 可能远程） | 15s 复用 /metrics hardware | renderStrataLive app.js:2926+；_memPair 单位去重 app.js:2813-2820 | ✅ |
| PCIe 吞吐趋势图（chartPcie，index.html:832）+ 范围控件 15/60/360（index.html:805） | /api/strata/hardware-trend?minutes=（server.py:2403-2426，≤1440） | strata_hardware 15s 落库（strata_collector.py:1567-1585 record_strata_hardware） | strata_hardware（db.py:519-534，idx(server_id,timestamp)）；renderPcieTrendChart charts.js:623-677（RX/TX MB/s，showSymbol≤40 点 _pcieSeries charts.js:679-697，空态"暂无 PCIe 采样（15 秒/点…）"）；refreshStrataHwTrend app.js:3207-3215 | ✅ |
| 引擎与资源详情 8 项（stEng*，index.html:837-881） | /api/strata/live engine（/metrics engine 块 §60-§61；spec 可能字符串或数字代码 METRICS_DEFINITIONS.md:196-198） | 同上 | renderStrataLive app.js:2962-2971+ | ✅ |

### K-llama / L-llama（llama.cpp 专属，index.html:920-954）

| 功能 | API | 渲染 | 状态 |
|---|---|---|---|
| Router 实例（routerSelected/routerSseState/routerModelList/routerEventFeed，index.html:928-939） | /api/llama/router（server.py:1731）+ SSE /models/sse 单连接（指数退避 1s→30s、按五元组去重、deque maxlen=100，METRICS_DEFINITIONS.md §9.4） | refreshLlamaRouter app.js:3258-3363（实例表/进度"阶段 N X%"）；_routerEventDetail app.js:3246-3256（progress 阶段内 0~1）；非 router→"未检测到 Router 模式" | ✅ 只读（model=&autoload=false，从不触发加载） |
| LoRA 适配器（loraList，index.html:951） | /api/llama/lora（server.py:1715，5min 后端节流） | refreshLlamaLora app.js:3365-3401（仅 basename+scale；空态"未加载 LoRA"/"暂无 LoRA 数据"） | ✅ |

### 本页缺失的用户可见功能

- **导出按钮**：❌ 本页无（"导出报告"在 #page-perf 性能分析页 index.html:971）。
- **TTFT/TPOT 时序曲线**：❌ 两条链路都没有（Strata 只有窗口聚合 P50/P95 数字卡，无历史趋势图；llama.cpp 无延迟 histogram）。
- **图表数据点下钻/图例切换**：charts.js 各图未提供 legend toggle（renderTpsChart 两序列固定）——⚠️ 轻微。

## 2. 指标口径链路（两条链路）

### llama.cpp 链
1. **采集**：HOT 2s GET /metrics（metrics_parser.parse_metrics metrics_parser.py:117-138，llamacpp: 前缀+标签+忽略行尾时间戳；畸形行静默跳过）+ GET /slots。实时 TPS：_update_slot_tps collector.py:778-838——每 slot 计数器 delta/monotonic 间隔；key=(slot id,id_task) 变化重设基线；Δt≤TPS_MIN_DT 保持旧基线；Δ<0 只重设基线不产负值；多 slot 求和；any_fresh→round(x,2)（0.0 合法）否则 None。
2. **计算**：compute_deltas+reset 检测（current<previous→delta=current+counter_reset 事件，collector.py:1184-1309）；prompt_tps=prompt_delta/prompt_seconds_delta（任一 None 或秒≤0→None，METRICS_DEFINITIONS.md §3）；decode_tps 同构；mtp_accept_rate=accepted_delta/draft_delta×100（draft=0→None；是 token 率非序列率 §3）；per-position Counter 独立 reset（_SPEC_PER_POS_METRIC）。
3. **落库**：persist_sample collector.py:1184-1309 → live_samples（db.py:166-179）+ daily_usage/mtp_position_daily（db.py:155-164/181-186），单事务 db.apply_sample（position_increments 仅 delta>0）；WARM 2s 消费 HOT pending（_persist_round collector.py:840-854，无 pending 不写库不重放）。保留：live_samples=live_retention_hours 默认 48h（config.py:114-116）；daily/mtp_position 永久（METRICS_DEFINITIONS.md §7）。
4. **API**：/api/throughput server.py:4757（窗口加权平均 _throughput_window_avg:458-500 + 降采样 _downsample_throughput:503-532 max 2000 点，桶内 avg 字段 round3、sum 字段原始）；/api/mtp server.py:4805（今日，collector.clock.now() 同源——GAP-001 修复 server.py:4815-4820）；/api/mtp/range server.py:4867；/api/status（当前实时 TPS）；/api/realtime server.py:1113。
5. **渲染**：renderTpsChart/renderMtpChart/renderMtpPosChart（charts.js）+ applyStatus/applyRuntime/applyMtpRange（app.js）。

### Strata 链
1. **采集**：HOT 2s GET /metrics（live 块+Native Telemetry 2s 窗口速率）+/status+/slots；COLD 15s GET /metrics?format=prometheus（histogram+hardware，_poll_histogram_and_hardware strata_collector.py:1499-1585，single-flight 不进 HOT PATH）；/v1/status 5min（uptime/concurrency）。
2. **计算**：_live_row_rates strata_collector.py:1848-1874——仅 act.active；reading→prefill 速率（rates.prefill_tok_s→live.prefill_tok_s_mean）；generating/active_unknown_phase/unknown→decode（rates.answer_tok_s→live.tok_s）。设计动机（:1852-1854）：Decode 期间 completed totals 不变（实测 output_tokens 恒 1427 而实时 Counter 增长）——仅窗口 delta 会整段空白。_strata_realtime_tps server.py:638-678 同源阶段路由；_strata_db_fallback_allowed server.py:681-694（return activity.active is not False——确认空闲后 DB 旧正速率不得冒充）。histogram：histogram_bucket_delta reset 感知→bucket_interval_deltas；**仅 any(d>0) 落库**；首次采样只建基线；消失序列基线作废（strata_collector.py:1558-1561）。
3. **落库**：live_samples（prompt_tps=(_rt_prompt if not None else tps(new_prompt,prompt_seconds))；requests_processing=telemetry work.active（_telemetry_fresh=now-_telemetry_received_mono≤TTL）否则 live.running；requests_deferred=work.queued 否则 live.waiting；**kv_cache_usage_ratio 恒 None；busy_slots=_processing；context_max=model_info.context_window 静态配置值**；daily draft_sequences 恒 0——Strata 无逐序列 Counter；daily_increments 全部 max(0,·)；source=("strata",server_id) 写 daily_usage_by_source）；latency_histogram（仅 delta>0 桶，db.py:508-517 注释"llama.cpp 不写本表"）；strata_hardware 15s。
4. **API**：/api/strata/live server.py:2024（内存快照白名单）；/api/strata/latency server.py:2316（le 轴补零+histogram_quantile）；/api/strata/hardware-trend server.py:2403；/api/strata/requests server.py:2362；/api/strata/uptime server.py:2387。
5. **渲染**：renderRealtime/renderStrataLive（app.js:2331/2822）/refreshStrataLatency/renderPcieTrendChart。

### 两链路差异（重要）

| 维度 | llama.cpp | Strata |
|---|---|---|
| TTFT/ITL/E2E 分位数 | ❌ 无（/metrics 无官方延迟 Histogram；db.py:508-517；METRICS_DEFINITIONS.md:449-450：Prometheus 0.1.77 实测仅 3 个 Histogram） | ✅ 15s bucket delta→窗口 P50/P95；ITL 是估计分布（每请求一个平均间隙） |
| 实时 TPS 来源 | /slots 计数器 delta/monotonic | Telemetry 引擎 2s 窗口速率→live.tok_s 回退；需源佐证 |
| MTP | per-position+draft_sequences 全有 | draft_sequences 恒 0；Draft 只有最近请求加权接受率（Σacc/Σoffered） |
| busy_slots | n_busy_slots_per_decode | _processing（复用处理中数，语义不同；UI 该项 js-llama-only 故不露出） |
| kv_cache_usage_ratio | 有 | 恒 None（总览 KV 卡依赖 /api/runtime） |
| context_max | 运行时 metrics | 模型静态配置值 |
| 平均吞吐 | live_samples 5min/窗口加权（与 /api/throughput 同口径） | 同左（落库口径一致）；当前值=引擎窗口速率 |

## 3. 数据流图（文字版）

**llama.cpp 链**：llama-server /metrics+/slots →(HOT 2s) collector.collect_once → parse_metrics + _update_slot_tps → persist_sample（reset 检测+delta）→ db.apply_sample 单事务 → live_samples(48h)/daily_usage/mtp_position_daily(永久) → /api/throughput（窗口加权+降采样）、/api/mtp/range、/api/status、/api/realtime → app.js refreshThroughput/refreshMtpRange/refreshStatus/refreshRealtime → charts.renderTpsChart/renderMtpChart/renderMtpPosChart + DOM。

**Strata 链**：Strata /metrics+/status+/slots+/v1/status →(HOT 2s live+telemetry；COLD 15s prometheus+hardware；5min v1_status) strata_collector → _live_row_rates/histogram_bucket_delta/record_strata_hardware → live_samples/latency_histogram/strata_hardware → /api/strata/live（内存快照）、/api/strata/latency（le 补零+分位数）、/api/strata/hardware-trend、/api/realtime（阶段路由）→ renderRealtime/renderStrataLive/refreshStrataLatency/renderPcieTrendChart。

**前端竞态防护**：/api/realtime 1s 轮询带 sequence+sample_timestamp；迟到旧响应丢弃（app.js:2272-2278）；GET 一律 no-store（api.js:38）；1s 节奏 2s 超时（api.js:28-34/93-95）。

## 4. 轮询/刷新行为

- 节奏基准 R = max(1, cfgUi.refreshIntervalSeconds)*1000（app.js:3834；默认 2s，config.py:177-179）。
- 全局：status/runtime/gpuStatus（R，visibleOnly，app.js:3836-3838）；summary/dataQuality（2000，visibleOnly:false，app.js:3846-3847）；mtp（2000，visibleOnly:false，app.js:3944-3946——仅驱动 Overview 卡，性能页不用；ovLoaded 后不再渲染 app.js:1852 但请求仍发）。
- **性能页专属**（均 visibleOnly:true + LM.nav.currentPage()==="performance" 守卫，hidden 页不跑）：
  - throughput：app.js:3857-3860，intervalMs 2000/visibleIntervalMs R → /api/throughput
  - perfSlots：app.js:3863-3866，2000/R → /api/llama/slots
  - perfModel：app.js:3869-3876，2000/2000，非 strata → refreshLlamaInfo
  - strataLive：app.js:3878-3885，2000/2000，strata → /api/strata/live
  - realtime：app.js:3889-3896，**1000/1000** → /api/realtime（2s 超时）
  - strataLatency：app.js:3898-3905，2000/**30000**，strata
  - strataHwTrend：app.js:3907-3914，2000/**30000**，strata
  - llamaRouter：app.js:3916-3923，2000/**30000**，llama
  - llamaLora：app.js:3925-3932，2000/**30000**，llama
  - mtpRange：app.js:3934-3942，2000/2000，非 strata → /api/mtp/range
- 可见性策略：polling.js:8-10（visibleOnly=false 隐藏仍跑；true 隐藏跳过）；tick inFlight 不重叠（polling.js:84-86）；visibilitychange 绑定 polling.js:149-159；streakFail/streakOk 连续 5 次失败才切失败态（polling.js:174-186）。
- 缺口检测：图内断线阈值=pollIntervalSec×3（charts.js:525-534；state.pollIntervalSec 来自 collector.poll_interval_seconds，app.js:3663-3668，初值 5 app.js:60）。

## 5. 配置键影响（当前仅 ui.theme 热生效，server.py:1369/1392 restart_required = any(key != "ui.theme" ...)）

影响本页的键：
- collector.poll_interval_seconds（config.py:114-116，默认 2.0，1~3600；collector.py:275 HOT_INTERVAL）→ 采集节奏 + 前端缺口阈值（poll*3）
- collector.live_retention_hours（默认 48.0，1~8760）→ live_samples 保留 → /api/throughput available_minutes 上限
- ui.refresh_interval_seconds（config.py:177-179，默认 2.0）→ 前端 R（app.js:3834）
- llama.server.provider（auto/llamacpp/strata，config.py:105-109）→ 整页布局切换（applyProviderLayout）
- llama server URL / Strata server_id → 数据源地址
- CLI --interval（config.py:804-809）覆盖采集间隔
- 注意：配置改后不重启，前端 state.pollIntervalSec 与后端实际采集节奏会 desync（缺口阈值误判）。

## 6. 缺陷/缺口清单

1. 🧊 **mtpRange poller 死分支+注释过期**：app.js:3934-3942——if (state.mtpRange === "today") return refreshMtpRange(); return refreshMtpRange(); 两分支完全相同；注释（app.js:3933 "today 快更，历史 60s"、:3938 "前台 30s"）与实际 intervalMs:2000 不符。历史范围（7/30/all）也被 2s 轮询（每次全表 daily_usage 扫描 server.py:4892）。
2. ⚠️ **renderMtpPosChart 空态文案与范围不符**：charts.js:757-798 空态"llama-server **今日**尚未报告按 Draft 位置的接受数据"，但数据源是区间 /api/mtp/range（today/7/30/all，applyMtpRange app.js:2227）。
3. ⚠️ **Strata live_samples 字段语义漂移**（strata_collector.py:1876-1962）：kv_cache_usage_ratio 恒 None、busy_slots=_processing（非 n_busy_slots_per_decode 语义）、context_max=静态配置值——同名字段两链路含义不同；/api/live（server.py:4792）原样暴露，未来消费者易误读。
4. ❌ **llama.cpp 无延迟分位数**：无 TTFT/TPOT/ITL/E2E 任何指标（db.py:508-517 注释；METRICS_DEFINITIONS.md:449-450）；"延迟分布"段 strataOnly（index.html:625）。任务书假设的"TTFT/TPOT 图表"在 llama.cpp 链完全缺失（只有 prompt/decode TPS）。
5. ❌ **无延迟历史趋势图**：/api/strata/latency 仅窗口聚合 P50/P95（server.py:2342-2353），无逐时间点序列；latency_histogram 表有数据但未做时序 API/图表。
6. ⚠️ **注释漂移**：app.js:3856 "吞吐率图（前台 ~5s，后台 30s；§215）"实际 2000/R（默认 2s/2s）；app.js:3861-3862 "§217 前台 2~5s"同类；charts.js:518-520 头注释 "samples: /api/live samples" 实际由 /api/throughput 驱动（app.js:2665-2673）。
7. ⚠️ **perfQueued info-tip 文案**（index.html:497）llama 中心描述，Strata 复用未区分（work.queued 语义=排队请求，相近但来源不同）。
8. 🧊 **/api/strata/uptime 无前端调用者**（server.py:2387-2401）：前端经 /api/strata/live 的 uptime 字段取数（app.js:2832），static/js 中无 "strata/uptime" 引用（grep 证实）——对外只读 API 保留合理，但属未接线端点。
9. ⚠️ **本页无导出**：导出报告仅在 #page-perf（index.html:971）；性能页图表无 CSV/图片导出。
10. 📄 **mtp poller 隐藏页仍轮询**：app.js:3944-3946 visibleOnly:false（AUDIT_1.1.1.md:219 BUG-1111-003 有意为之，保 Overview 卡新鲜），但 ovLoaded 后（app.js:1852）渲染被跳过而 2s 请求照发——可降频。
11. ⚠️ **MTP 趋势仅按天**：chartMtp 无小时粒度；15/60 分钟窗只覆盖吞吐图。短窗口 MTP 观察需切"今天"看累计。

## 7. v1.5.0 改进建议（正确性 > 功能完整性 > 实时性 > 性能）

**正确性**
1. 修复缺陷 #1：mtpRange poller 按范围分频（today 2s；7/30/all 30-60s），删死分支、同步注释。
2. 修复缺陷 #2：renderMtpPosChart 空态文案改为范围感知（"该时间范围内…"）。
3. 缺陷 #3：Strata live_samples 语义漂移——要么在 /api/live 响应中标注字段语义（provider-aware），要么 Strata 侧 kv_cache_usage_ratio 从 telemetry 补真实值、busy_slots 独立采集；至少文档化（docs/API.md）。
4. 清理缺陷 #6 注释漂移（app.js:3856/3861、charts.js:518-520）。

**功能完整性**
5. 缺陷 #5：新增延迟分位数时序 API（/api/strata/latency?series=true 按时间桶聚合）+ 延迟趋势图（TTFT/ITL/E2E 三序列，复用 renderTpsChart 缺口断线机制）——latency_histogram 数据已在库。
6. 缺陷 #4：llama.cpp 链 TTFT 近似——/slots 轮询已 2s 一次，可从 slot 状态变迁（idle→processing 首 token）推断 TTFT 分布，或明确文档"llama.cpp 无 TTFT"并在 UI 隐藏延迟段时给出提示而非静默。
7. 缺陷 #9：本页增加轻量导出（当前窗口 CSV，复用 /api/data/export 模式）。
8. 缺陷 #11：MTP 趋势增加小时粒度选项（需新落库或 live_samples 聚合——live_samples 已有 mtp_accept_rate 字段 db.py:166-179，48h 内可做小时聚合，零新表）。

**实时性**
9. 配置热生效（v1.5.0 主题）：collector.poll_interval_seconds/live_retention_hours/ui.refresh_interval_seconds 支持 POST /api/config 热应用（collector 已有 on_hot_round 钩子 server.py:847-864 可挂重配置）；前端 R 变化时 rescheduleAll（polling.js:76-82 已有雏形）。
10. 缺陷 #10：ovLoaded 后 mtp poller 降频至 30s 或停（Overview 卡已由 /api/overview 驱动）。
11. Strata 延迟/硬件 30s 前端节奏（app.js:3899/3908）可考虑随页面可见+活动状态自适应（空闲时降 60s）。

**性能**
12. /api/mtp/range 历史范围每次全表 get_daily_usage（server.py:4892）——配合 #1 降频后影响缩小；长期可加日期索引查询。
13. PERF-1111-008 已记录（高频读端点全表物化，docs/AUDIT_1.1.1.md:113）：live_samples 48h 保留规模下实测 1s 级，维持"记录"处置。

**测试基线**（本页已覆盖，回归时引用）：test_api.py:252-349（throughput/mtp/range）、:368-400（GAP-001 跨午夜）、test_realtime_133.py:578-628（realtime 形态/sequence/no-store）、test_fake_servers_integration.py:228-257（le 补零）、test_strata_api.py:335-340（Strata TPS 阶段路由）、test_gpu_api.py:278-353（runtime/mtp positions）、test_ui_terminology.py:298-299。
