# TokenMonitor v1.5.0 全量审计报告（阶段一：现状盘点）

审计日期：2026-12-17。审计基线：v1.4.2（commit e049694）。
方法：只读审计（未修改代码/文档），6 个子代理并行盘点九页面 + 横向基础设施，主代理汇总。
详细报告（逐功能清单表/数据流/行号证据）：

| 报告 | 范围 |
|---|---|
| [audit-1.5.0/overview-usage.md](audit-1.5.0/overview-usage.md) | 总览页 #page-overview + 使用量页 #page-usage |
| [audit-1.5.0/performance.md](audit-1.5.0/performance.md) | 性能页配置消费视角（config.json 各段 → UI 控件映射） |
| [audit-1.5.0/performance-detail.md](audit-1.5.0/performance-detail.md) | 性能页逐区块 + llama vs Strata 指标口径链路 |
| [audit-1.5.0/perf-history.md](audit-1.5.0/perf-history.md) | 性能分析页 #page-perf + 历史页 #page-history |
| [audit-1.5.0/settings-about.md](audit-1.5.0/settings-about.md) | 设置页 #page-settings + 关于页 #page-about |
| [audit-1.5.0/system-gpu.md](audit-1.5.0/system-gpu.md) | 系统页 #page-system + 显卡页 #page-gpu |
| [audit-1.5.0/backend-core.md](audit-1.5.0/backend-core.md) | 横向基础设施：轮询/采集生命周期/DB schema/装配/新鲜度 |

index.html 页面行号（实测，共 2263 行）：overview 121 / usage 330 / performance 469 / perf 958 / system 1051 / gpu 1320 / history 1430 / settings 1631 / about 2161。

---

## 1. 基线结果（发布门槛）

| 项 | 结果 |
|---|---|
| 单元测试 | **907 tests OK**（python -m unittest discover -s tests，650s，0.6s） |
| UI 巡检 | **0 失败 / 0 控制台错误**：九导航断点（showPage+hash）PASS；性能页 provider=llamacpp 与 strata 全断点 PASS；使用量 07d/30d+自定义范围 PASS；历史页全范围+事件筛选 PASS；设置/关于页 PASS；设置保存（ui.refresh_interval_seconds=2.0→4.0 往返）PASS |
| API 延迟（dev 8912，Strata 9091 在线） | 最慢聚合：/api/perf/stats p50 81.5ms、/api/history/summary p50 78.9ms、/api/today-hourly p50 74.4ms、/api/overview p50 60.7ms。大载荷：/api/gpu/live 403KB、/api/system/live 238KB、/api/throughput 195KB。其余多数 p50 < 20ms |
| 资源 | 服务进程 RSS 97MB / 9 线程 / 261 句柄；dev140.db 6.85MB + WAL 4MB |
| 巡检脚本 | _live_test\ui_audit_150.py、_live_test\perf_baseline_150.py、_live_test\check_ui140.py（旧）；数据 artifacts\ui-150-baseline\（gitignore） |

## 2. 横向架构现状（摘要，证据见 backend-core.md）

- **前端轮询**：LM.poll（polling.js 204 行）28 个注册点全在 app.js；间隔硬编码（R=2s 默认/2000/30000/1000 混用）；缺 update/restart/refresh(name)/pause/resume/remove；refreshAllNow 跳过 in-flight；页面隔离靠 run() 内 currentPage() 判断，隐藏页定时器空转。
- **后端采集**：lifespan 内 6 处手工 create_task（server.py:887/915/934/948/987/1001）无注册表；DeadlineScheduler（scheduling.py）interval 构造期固定（:55）；裸 sleep 循环 ×3（gpu/backup/system）；GPU 链路 = nvidia-smi.exe 子进程（**非 pynvml**，gpu_collector.py:5-7）；Strata 7 任务间隔硬编码（strata_collector.py:106-118）。
- **配置**：PUT /api/config（server.py:1360-1396）校验→原子写盘→restart_required=any(key≠ui.theme)；**内存 config 对象不回读**，所有采集循环读冻结属性 → 除 ui.theme 外全部重启生效。
- **DB**：18 表 schema v11；单连接单线程（uvicorn 事件循环）；保留清理内联在写事务（无独立清理任务）；_live_all_cache 短 TTL 缓存 hours=None 全量读。
- **新鲜度**：素材齐备但碎片化——阈值（3×poll、5 次 streak）硬编码前端多处；/api/gpu/live 与 /api/system/live 无域级新鲜度字段；无后端统一 freshness 端点。

## 3. 合并缺陷/缺口清单（去重后，按主题）

### A. 正确性

| # | 严重度 | 缺陷 | 证据 | 来源 |
|---|---|---|---|---|
| A1 | 🔴 | 使用页 daily poller 死代码：`return refreshDaily()` 先行，usage 页附加刷新（usage-summary/today-hourly）永不可达 → 停留使用页时汇总卡/时档图不自动刷新，标签与数字不同步 | app.js:3954-3960 | overview-usage D1 |
| A2 | 🔴 | ui.refresh_interval_seconds 失效：R 在 await loadConfig() 之前求值恒 2000ms，改值无效 | app.js:3834 vs 4033-4034 | overview-usage D2 |
| A3 | 🔴 | Strata live_samples 字段语义漂移：kv_cache_usage_ratio 恒 None（无来源）、busy_slots 实为 _processing、context_max 为静态配置——与 llama.cpp 同名不同义 | server.py /api/realtime strata 段；strata_collector | performance-detail #3 |
| A4 | ⚠️ | 缓存复用率舍入精度不一致：overview round(,1) vs usage-summary round(,2) | server.py:541 vs :4646-4755 | overview-usage D14 |
| A5 | ⚠️ | 自定义范围「今天」口径分裂：前端 meta.today 缺失时回退浏览器本地日期，服务端用服务器 local_date → 跨时区可 400 | app.js:3480-3486 vs server.py:4360-4366 | overview-usage D13 |
| A6 | ⚠️ | 网络接口选择器三处矛盾：system.js "sum" 分支不可达（无合计选项）；server.py docstring 称有「接口合计」；历史不随选择器变（per-NIC 不落库） | system.js:274-276/:224-245 vs server.py:1868 | system-gpu #2/#10 |
| A7 | ⚠️ | 系统采集无首轮即时采样：_system_periodic 先 sleep 后采 → 启动后首个 interval 内 /api/system/status 全 null；GPU 有启动即 poll（不对称） | server.py:894 vs :867-868 | system-gpu #3 |
| A8 | ⚠️ | LHM bridge 缺失降级偏静默：仅一次 WARNING；级联致 CPU 温度/功耗 "--"、CPU 能耗积分停用、组件合计只剩 GPU——UI 不提示因果 | hardware_sensor_provider.py:62-90/:227-231；system_collector.py:369-372 | system-gpu #6 |
| A9 | ⚠️ | GPU 传感器计入 "storage" 类 → Settings 分类计数误导 | hardware_sensor_provider.py:430-431 | system-gpu #8 |
| A10 | ⚠️ | Uptime 卡依赖启动时 CIM 一次性读取，CIM 失败恒 "--"，与真实 uptime 脱节 | system.js:155-157；server.py:870-874 | system-gpu #15 |
| A11 | ⚠️ | settings.js 显示回退 `\|\| 2` 把 0/缺失静默当 2 | settings.js:159-160/:183-187 | system-gpu #16 |
| A12 | 🧊 | mtpRange 轮询两分支相同（死分支），注释「历史 60s」未实现 | app.js:3939-3940 | overview-usage D7 / performance #1 |
| A13 | 🧊 | MetricsCollector._cold_tasks 永远为空（无 append；llama 低频端点实际全在 LlamaRuntimeCollector） | collector.py:305/:1031/:1043 | backend-core #7 |
| A14 | 🧊 | Strata 启动补采任务引用未保存，stop_tasks 不取消 → 可能在 db.close() 后写库（WARNING 兜底） | strata_collector.py:1342-1343/:1463-1481 | backend-core #6 |
| A15 | 🧊 | 死代码 SystemCollector.run() 与 GpuCollector.run()（无生产调用点，server 用自建循环） | system_collector.py:692-709；gpu_collector.py:883-889 | system-gpu #1 |
| A16 | 🧊 | no-op 分支 `if state != "unavailable" or force: pass` | hardware_sensor_provider.py:438-439 | system-gpu #7 |
| A17 | 🧊 | dqOpenGap/dqOpenGapWrap、ovKvCache 死代码（HTML 无对应 id） | app.js:639-642/:468 | overview-usage D5/D6 |
| A18 | 🧊 | /api/strata/uptime 无前端调用方 | server.py；grep static/ | performance #8 |
| A19 | 🧊 | /api/range-stats 死端点（功能已被 /api/usage-summary 内联取代） | server.py:4534-4606 | overview-usage D4 |
| A20 | ⚠️ | 更新检查每进程仅一次（sleep 5s 一次性），check_interval_hours 只做启动门槛 → 长驻进程永不自动复查 | server.py:991-999 | backend-core #8 |
| A21 | ⚠️ | 无 GPU 机器页面表现已验证正常（非缺陷，记录在案） | app.js:1431-1461 | system-gpu #17 |

### B. 功能完整性

| # | 严重度 | 缺口 | 证据 | 来源 |
|---|---|---|---|---|
| B1 | ❌ | attention 半实现：后端完整构建（排序/截断/计数），前端零消费（无区块无渲染函数） | server.py:3173-3272；grep attention | overview-usage D3 |
| B2 | ❌ | llama.cpp 无延迟分位数（无 TTFT/TPOT/ITL/E2E 来源；仅 Strata latency_histogram 有）——需 slot 侧近似或显式说明 | /api/realtime；latency_histogram | performance #4 |
| B3 | ❌ | 延迟无历史趋势图：latency_histogram 落库（v8）但无按时间序列的 API/图 | db.py:508；/api/strata/latency 仅当前窗口 | performance #5 |
| B4 | ❌ | 性能分析页无自动刷新；refresh() 重置分页到第 1 页 | perf.js（无 registerPage 轮询） | perf-history F |
| B5 | ⚠️ | 导出参数 preset 静默忽略：daily/gpu_daily 预设无 CSV 实现（自定义范围/全部可用） | server.py /api/data/export/* | perf-history G |
| B6 | ⚠️ | perf.retention_days（默认 180）无 UI 暴露：设置页不显示、改后不回显、需重启 | config.py；settings.js | perf-history E |
| B7 | ⚠️ | 历史页事件类别「其他」不可筛选（导出 CSV 有 category，筛选下拉缺） | app.js 事件筛选 | perf-history I |
| B8 | ⚠️ | GPU 页/系统页无多日能耗趋势图：gpu_daily/system_daily 数据全在、API 支持 days≤365，前端只取 days=1 | app.js:3465-3468；system.js:203-212 | system-gpu #14 |
| B9 | ⚠️ | wall_power_w 恒 null：数据模型预留但无配置键可填（半实现） | server.py:1823/:1767 | system-gpu #12 |
| B10 | ⚠️ | MTP 接受率趋势仅 day 档（无周/月视图） | perf.js mtpRange | performance #11 |
| B11 | ⚠️ | /api/gpu/live 无 summary（系统页 live 有 _system_live_summary）——图表头摘要能力不对等 | server.py:1583-1620 vs :1860 | system-gpu #13 |
| B12 | ⚠️ | perf_config_profiles/perf_config_events 无清理策略（永久增长） | db.py:566/:645 | perf-history K |
| B13 | ⚠️ | 使用页无新鲜度/stale 指示（离线时 /api/daily 持续返回旧数据无从分辨） | — | overview-usage D18 |
| B14 | ⚠️ | renderMtpPosChart 空态文案与范围不一致 | perf.js | performance #2 |
| B15 | ⚠️ | perfQueued info-tip 文案 llama 中心（strata 语义未覆盖） | index.html | performance #7 |
| B16 | ⚠️ | 性能分析/历史页无导出入口（导出在设置页数据管理区） | — | perf-history |

### C. 实时性（v1.5.0 核心目标）

| # | 严重度 | 缺口 | 证据 | 来源 |
|---|---|---|---|---|
| C1 | 🔴 | 前端调度器 API 不完整：无 update/restart/refresh(name)/pause/resume/remove；任务属性创建后不可变 | polling.js:32-48/:191-203 | backend-core #1 |
| C2 | ⚠️ | refreshAllNow 跳过 in-flight 任务 → 回前台瞬间正在执行的轮次不刷新 | polling.js:114 | backend-core #2 |
| C3 | ⚠️ | 无页面级暂停：28 任务全局常跑，隐藏页定时器空转触发空 run | app.js:3843 等 | backend-core #3 |
| C4 | 🔴 | 后端间隔全部不可运行时改：DeadlineScheduler interval 固定；collector.interval 无 setter；llama_runtime 间隔模块常量；裸 sleep 循环无抽象 | scheduling.py:55；collector.py:243；llama_runtime_collector.py:62-69 | backend-core #5 |
| C5 | 🔴 | PUT /api/config 不更新内存 config（只写盘）→ 除 ui.theme 外全部重启生效；无「配置变更→采集/轮询」分发机制 | server.py:1369/:1392 | settings-about D9；backend-core |
| C6 | ⚠️ | llamacpp provider 不发送 API Key（Strata 发送） | settings-about D1 | settings-about |
| C7 | ⚠️ | Strata /metrics 路径硬编码（不可配置） | settings-about D2 | settings-about |
| C8 | ⚠️ | 新鲜度碎片化：阈值硬编码前端多处；gpu/live 与 system/live 无域级新鲜度字段；无后端统一 freshness 端点 | app.js:2417-2466/:1464-1473/:743-750 | backend-core §5 |
| C9 | ⚠️ | 隐藏页空转轮询：summary/dataQuality/mtp visibleOnly:false 每 2s；mtp 输出 ovLoaded 后被丢弃 | app.js:3846/3847/3944-3946 | overview-usage D8/D15；performance #10 |
| C10 | ⚠️ | gpuStatus 轮询无页面守卫（总览/使用页也每 2s 拉 /api/gpu/status 渲染隐藏 GPU 页元素） | app.js:3838 | overview-usage D17 |
| C11 | ⚠️ | 前端无 /api/health 周期轮询 → 后台任务异常（如备份退避 1h）前端无感知通道 | — | backend-core #12 |

### D. 性能

| # | 严重度 | 缺口 | 证据 | 来源 |
|---|---|---|---|---|
| D1 | 🟡 | /api/daily 与 /api/usage-summary 每请求全量扫描（get_live_samples(hours=None) 全量 + 逐日 get_gap_stats）；usage 页 2s 轮询放大 | server.py:4422-4506/:4646-4755；db.py:1176 | overview-usage D9 |
| D2 | 🟡 | GPU 落库无节流：每 2s 全写 gpu_samples + gpu_daily + 每 save 附带保留 DELETE（system 侧有 history_interval 分离） | gpu_collector.py:616；db.py:2005 | system-gpu #4 |
| D3 | 🟡 | 大载荷：/api/gpu/live 403KB、/api/system/live 238KB、/api/throughput 195KB（2s 轮询下传输/解析浪费） | 基线延迟表 | 基线 §1 |
| D4 | 🟡 | /api/perf/stats 最慢聚合（p50 81.5ms，30 天窗口全扫） | 基线延迟表 | 基线 §1 |
| D5 | 🟡 | _live_all_cache 失效后首次全量加载在事件循环线程同步执行（~1s 量级） | db.py:786-794 | backend-core #10 |
| D6 | 🟡 | /api/summary 的 month/total 每 2s 重算但前端无消费者（仅 month_key 用于标签） | server.py:4190-4210；app.js:344-347 | overview-usage D10 |
| D7 | 🟡 | 保留清理无独立任务：DELETE 内联在每次写事务（gpu_samples/system_samples 每 2s 一次） | db.py:2005/:2189 | backend-core §3.1 |

### E. 文档过期（以代码为准，全部待阶段六修正）

| # | 位置 | 问题 | 来源 |
|---|---|---|---|
| E1 | API.md:129 | 「Dashboard 每 1s 更新」→ 实际 1.2 起统一 2s | overview-usage D11 |
| E2 | UI_TEST_MATRIX.md:94-95 | 「12 个细粒度任务差异间隔」→ 实际统一 2s | overview-usage D12 |
| E3 | API.md:27 | /api/summary 描述漏 month/month_key | overview-usage D16 |
| E4 | PERF_ANALYSIS.md:133 | 「meta GET 不存在」表述过期 | perf-history A |
| E5 | PERF_ANALYSIS.md:69-72 | bucket 边界过期 | perf-history B |
| E6 | PERF_ANALYSIS.md:32-33/132 | 「count」字段不存在 | perf-history C |
| E7 | PERF_ANALYSIS.md:54-55 | backfill 描述自相矛盾 | perf-history D |
| E8 | API.md | 缺 gaps.csv/events.csv 条目 + 导出 preset 说明 | perf-history H |
| E9 | app.js:3839/:3849/:3856、charts.js:518-520 | 注释与实现漂移（~5s/20s/60s/历史 60s） | performance #6；perf-history J；backend-core #4 |
| E10 | STORAGE_ESTIMATE.md:4 | 按 poll_interval=5s 估算（默认已 2s） | backend-core #9 |
| E11 | db.py:288、gpu_collector.py:22/:478 | 「默认 5s」过期注释 | system-gpu #5 |
| E12 | API.md:70-74 | 缺 /api/system/network-interfaces；/api/system/live 描述「最近 N 小时」实为 minutes | system-gpu #9 |

## 4. v1.5.0 阶段计划（改进建议 → 阶段映射）

### 阶段二：RuntimeConfigManager（后端热配置，目标 C4/C5/C6/C7/B6）
1. 新模块 runtime_config.py：PUT /api/config 事务化（校验→写文件→fsync→os.replace→提交成功后逐字段分发变更事件；失败回滚快照）；响应保持 {success, restart_required, changed} 契约，restart_required 收窄为仅 host/port/db 路径/logging/单实例；新增 per-key applied 信息。
2. 内存 config 回读（settings-about D9）：PUT 后更新 app.state.config 引用，采集循环读到的即新值。
3. 订阅者接口 apply_config_update(new_cfg)：collector（warm 间隔经 DeadlineScheduler 扩展或重建）、system/gpu（间隔类热更）、sensors（bridge 重启或仍重启）。
4. 修复 C6（llamacpp API Key 发送）、C7（Strata /metrics 路径可配置）。
5. perf.retention_days 设置页暴露 + 回显（B6）。
6. 设置页按 applied/restart_required 分态提示（settings-about 建议 A/B/C 三分法）。

### 阶段三：调度与新鲜度（前端调度器 v2 + 后端中央调度，目标 C1/C2/C3/C8/C9/C10/A1/A2/A12/B4/B13）
1. polling.js v2：register/update/restart/refresh(name)/refreshAllNow/pause/resume/remove/audit，保留现有导出名兼容 shim（28 处注册点不改调用方式）；任务元数据加 page 字段实现内建页面门控；refreshAllNow 补 in-flight 完成后补刷。
2. 修 A1（daily poller 合并 Promise.all）、A2（轮询注册移到 loadConfig 后/间隔可热更）、A12（mtpRange 死分支）、C9（summary/dataQuality/mtp 可见性收敛）、C10（gpuStatus 页面守卫）。
3. scheduling.py 加 set_interval/pause/resume；新模块 backend_scheduler.py 收编裸循环（顺序：gpu/backup/system 风险最低先行 → collector hot/warm（联动 GapTracker.interval）→ runtime/strata）；GET /api/scheduler/audit 只读端点。
4. 新鲜度统一：/api/gpu/live、/api/system/live 补域级 last_update；调度器 audit 输出 staleness；前端 badge 逻辑收敛消费统一字段。
5. 性能分析页自动刷新 + 刷新保持分页（B4）；使用页新鲜度 badge（B13）。
6. 配置热生效联动：阶段二的 RuntimeConfigManager 事件驱动轮询间隔更新（ui.refresh_interval_seconds 真正生效）。

### 阶段四：九页面功能完善（目标 B1-B3/B5/B7-B11/B14-B16/A3-A11）
1. B1 attention 落地：总览页「监测提醒」区块（消费 items/total_count/hidden，无 item 整块隐藏）。
2. B3 延迟历史趋势图：latency_histogram 按时间序列 API + 图（TTFT/TPOT/ITL/E2E 分位趋势）；B2 llama.cpp 延迟口径显式说明（slot 侧近似或「仅 Strata 提供」标注）。
3. B5 导出 preset 补全或禁用提示；B7 事件类别「其他」筛选；B8 GPU/系统多日能耗趋势图；B11 /api/gpu/live summary；B10 MTP 多日视图；B14/B15 文案修正；B12 perf 档案/事件清理策略；B16 页面导出入口。
4. 正确性修复：A3（Strata 字段语义对齐或显式命名）、A4（舍入统一 2 位）、A5（今天口径以服务器为准）、A6（netIface 三处统一）、A7（系统启动即采）、A8（bridge 缺失因果显性化）、A9（传感器计数归类）、A10（Uptime 数据源）、A11（|| 2 回退）。

### 阶段五：性能优化（目标 D1-D7/A13-A20）
1. D1：/api/daily、/api/usage-summary、/api/today-hourly 增量化（按日范围查询替代 hours=None 全扫；gap 聚合 TTL 缓存）。
2. D2/D7：GPU 落库 history_interval 节流；保留清理从写事务内联改为独立周期任务。
3. D3：大载荷瘦身（max_points 默认下调/字段选择/响应压缩评估）。
4. D4：/api/perf/stats 预聚合或缓存。
5. D5：_live_all_cache 预热或异步化。
6. D6：/api/summary 去无消费者计算或降频。
7. 死代码清理：A13（_cold_tasks）、A14（backfill 任务跟踪）、A15（死 run()）、A16（no-op）、A17（dqOpenGap/ovKvCache）、A18（/api/strata/uptime 去留）、A19（/api/range-stats 删除）；A20 更新检查周期化。

### 阶段六：测试 + 文档 + 发布
1. 回归：全量 unittest（基线 907 OK）+ 新增测试（RuntimeConfigManager 事务/回滚/热更、调度器 v2 API、scheduler audit、新鲜度字段、attention 渲染、延迟趋势 API）。
2. UI 巡检扩展：ui_audit_150.py 增加 attention 区块、能耗趋势图、调度器分区断点；与基线对比零回归。
3. 文档（E1-E12 全量）：API.md（含新端点 /api/scheduler/audit、summary month、network-interfaces、导出 preset）、PERF_ANALYSIS.md（A-E 四处）、UI_TEST_MATRIX.md（轮询表重写）、STORAGE_ESTIMATE.md、METRICS_DEFINITIONS.md、DATA_RELIABILITY.md、ARCHITECTURE.md、README、CHANGELOG、UI_TERMINOLOGY.md。
4. 发布 v1.5.0：version.py 1.5.0 → 提交 → tag v1.5.0 → push → CI 确认。

## 5. 优先级总判断

1. **最高**（用户可感知的正确性）：A1 使用页死代码、A2 刷新间隔失效、C5 配置不生效——三个「改了没用/不动」类缺陷直接违背软件承诺。
2. **高**（v1.5.0 主题）：C1-C4 调度器双侧改造、C8 新鲜度统一——中央调度器+数据新鲜度是本版核心目标。
3. **中**（功能补全）：B1 attention、B3 延迟趋势、B4 自动刷新、B8 能耗趋势——后端数据/逻辑已在，缺前端消费。
4. **低**（性能与清理）：D 系列写放大/全扫/大载荷、A 系列死代码——不阻塞发布，阶段五集中处理。
5. **文档**：E 系列 12 处全部过期点随阶段六一次性修正（以代码为准）。
