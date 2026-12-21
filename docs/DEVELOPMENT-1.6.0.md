# 开发文档：1.6.0 发布前修复轮（过程记录）

> 本文件由 CHANGELOG.md 迁移而来（2026-12-21 最终工程验收轮）：原 [1.6.0] 与
> 从未发布的 [1.5.1] 小节（阶段记录/提交链/测试过程/内部审计细节）整体移入。
> 面向普通用户的发布说明见 CHANGELOG.md 的 [1.6.0] 节。

---

## [1.6.0] - 2026-12-19（验收进行中，暂未打 tag/发布）

**版本范围**（任务书建议分组）：步骤三界面改版、公共样式、审查修复批、步骤四覆盖
补齐与终批证据。提交：79104d4（概览改版）/ 42cd840（分析+用量）/ 86ae070（其余六页
+ 步骤四证据）/ 164e267（步骤四覆盖补齐）/ 5610ce2（审查修复批）/ d216dd6（问题6
采集链口径）/ 90d8c86（阶段二公共规范）/ a0ec3a8（阶段三用量页全时间轴）。步骤一
checks 包与步骤二正确性修复（1–9）+ 风险复核见 [1.5.1]。

### 步骤三：页面改版（概览 / 分析 / 用量 / 性能）
- **概览页**（79104d4）：单行页头（标题+操作+新鲜度同行）；服务状态卡
  重构（在线态/版本/运行时长/来源）；推理状态突出当前阶段
  （`inference.activity`：Prefill/Decode/排队/ draining + 空闲标注），
  TPS 空闲不再假 0——streak 语义保留上次速率并附「上次 X tok/s · N 前」
  （`last_value`/`last_seconds_ago`，monotonic 计时）；MTP 接受率附
  分子/分母（`draft_tokens`/`accepted_tokens`）；统计窗口口径标签
  （`window_label`：引擎实时速率 vs 采样窗口 Ns）；GPU+主机会话紧凑
  行；监测提醒摘要收起可展开；详情收纳 `<details>`。修复两布局缺陷：
  作者侧 `display` 覆盖 `[hidden]`、`.ov-details` flex 挤压。
- **分析页**：四视图（直方图/时间线/配置对比/配置事件）+ 统计条
  （请求数/P50/P95/成功率/吞吐）+ 表格全量展开（`.table-full`）+
  每日报告（`buildReport` 口径与报告区一致；能效同窗积分见风险1）；
  失败不清空+过期响应失效（filterKey+序号，见风险2）；加载更多
  offset 累加修复（见 #8）。
- **用量页**：标题栏改版（`#usageRangeTitle`「近 N 天 · M 天有数据」+
  新鲜度徽标/数据更新时间/区间完整性入 `#urb-meta`；删除
  `sumRangeLabel` 与 `us-comp-legend`/`us-insights` 旧块）；术语对齐
  charts.js/表格（Prompt Token→输入 Token、生成 Token→输出 Token）；
  汇总卡复用率 hint 改口径说明（输入+缓存复用为分母）；趋势区新增
  「全部/仅计算」模式（复用率 ≥30% 显示；仅计算=输入/输出两段、
  tooltip 显示实际计算 Token；`state.usageChartMode` 跨页保持）；
  右栏日均 Token（÷ 有效数据 N 天）+峰值日；口径说明行
  `#usageNoteRow`（缺口按钮→历史页 + 可能 Token 损失 + 恒定口径说明）。
- **性能页**：主区重排为 KPI→实时推理状态→Token 吞吐率→延迟分布→运行时
  状态→Slot 监控（任务书 :81「主区先看实时阶段/吞吐/延迟」）——「实时推理
  状态」「延迟分布」两段从 `#strataOnly` 前置到吞吐区前后，改挂
  `.js-strata-only`（`applyProviderLayout` 新增循环随 provider 显隐）；重复
  数字去重：G 段删「处理中请求/等待请求」卡、C 段删「活跃 Slot / 总 Slot」
  卡，顶部 KPI（`perfProcessing`/`perfQueued`/`perfActiveSlots`）唯一承载，
  等待 KPI tooltip 注明唯一展示与 Strata 数据源优先级（Telemetry
  work.active→live.running）；app.js 清理死写入端（`_stText("stRunning"`/
  `"stWaiting"`、`$("rtSlots")` 分支与 `req`/`slots` 未用变量）。
- **显卡页**：单卡拉满整行（`#gpuCards.is-single`）；卡片与 `gpuPick`
  勾选联动（`syncGpuCardPick`：未勾选卡 `.is-off` 淡化、曲线不画它，
  突出选中卡）；设备颜色与顺序保持稳定（既有调色板按设备索引）；
  功率 W 与能耗 Wh/kWh 分行分单位展示。
- **系统页**：采集异常与硬件不支持分开（`capLast` 记忆上次读数：曾有值
  而现在缺失 =「上次读数 · 采集中」采集异常；从未有值 =「不支持」硬件
  不支持，title 说明口径）；每核心热图/传感器/硬件清单按需展开。
- **历史页**：顶部「筛选范围 + 受影响时长」摘要行（`updateHistoryRangeSummary`：
  预设=标签时长、自定义=天数与起止日、全部=自监测开始；切范围即时反馈
  不等数据返回）；缺口与事件分表；导出跟随当前范围；概览提醒条目/
  「还有 N 项」可点击跳转历史并保留范围与筛选（`role=button`+tabindex+
  Enter/Space 键盘可达，定位条件不重置）。
- **分析页横幅归位**：能力横幅（`#perfUnsupported`）与刷新失败条
  （`#perfStaleNote`）此前误置「推理性能」页节内——perf.js 的取数域
  （configs/stats/hardware/events/requests）属「性能分析」页，失败发生在
  分析页时横幅渲染在隐藏节内永远不可见；移入 `#page-perf` 节首，
  `Step3` 契约测试新增节归属断言（`test_stale_note_element_exists`）。
- **设置页**：分类内汇总「即时生效 / 需重启」——`renderSettingsEffSummary`
  按逐项 eff 徽标动态注入汇总行（徽标为唯一事实源，不手写计数）；保存后
  字段名级明细持久显示在保存栏（`renderSaveResultDetail` + `fieldLabelFor`
  将配置路径 g.k 映射为 setting-title 文本：即时生效 / 待重启 / 热更失败
  三段；Toast 只报数量、明细可复查）；未保存输入不清空（draft 机制保留）；
  关于页新增「检查更新」入口（`btnAboutUpdate` → 设置页更新分区）。
- **关于页**：版本/平台/诊断与更新按钮优先；目录、Schema、安装方式、
  工作方式与隐私、许可（MIT，链接仓库 LICENSE）收纳进
  `<details class="about-details">`（3 处）；分区头改「说明与许可」避免
  与内层 summary 重复。
- **通用规范**：字号沿用 tokens.css 层级；时间/百分比/功耗等宽数字
  （tabular-nums）；键盘焦点与浅深主题对比保留；错误/空结果/未采集/
  不支持/刷新失败五态文案分页明确；新增 CSS 只引用既有变量（不重新引入
  `--font-weight-medium` 等未定义 token）。
- **通用**：`[hidden]` 覆盖修复；元素截图全白=内层滚动容器折线捕获
  伪影（以视口截图+DOM 文本审计为准）；契约测试
  `UsagePageRedesignContractTests`（7 用例）与既有
  `Risk3UsageBadgeContractTests` 三分支顺序兼容。

### 审查修复批与问题 6 采集链口径（5610ce2 / d216dd6）

- `formatAgo` 统一阶梯、Strata `metrics_path` 跟随配置（WARM 与 COLD
  `?format=prometheus` 两路同改）、perf 日区间改左闭右开、远程地址路径掩码、
  未归属统计。
- 问题 6 采集链口径统一：fake 去标签对齐实机（tracked 计数器不再带标签）、
  `checks/verify_intervals.py` 改真变 PUT 序列、采集周期文案修正（对齐 3s 下限）。

### 步骤四：覆盖补齐（164e267）

- 三卡（2×V100-PCIE-32GB + T400）/ 长模型名（~95 字符，health + v1/models fixture）/
  3 秒采集间隔（collector/gpu/system 三链路）/ 750 条请求分页不重不漏——四个新测试；
  全量回归 1051 OK。

### 阶段二：公共设计规范统一（90d8c86）

- 品牌 LM→TM、导航分组标签（监控/硬件/记录）、页头统一（概览独立服务信息栏 +
  系统/显卡徽标移入右侧动作区）、hero 30→28px 入规范、CSS 变量引用清零
  （`--font-weight-medium`→`semibold`）；frontend 18/18 + 契约 92 + mobile 25 全绿。

### 阶段三：用量页趋势图全时间轴（a0ec3a8）

- 三标题去重（删「使用汇总」区题）；趋势图全时间轴——日图按 range 展开缺失日
  `_missing` 占位（不画柱、tooltip「未采集数据」，与用量 0 区分）；时图扩 0–23 全轴；
  汇总卡/明细表仍用原始行；契约测试更新 + 新增阶段三断言。

### 终批证据（本节）

- `artifacts/ui-160-final/` 22 文件：九页 × 1366×768 与 ×390×844（含移动端展开态）、
  用量页 1600×900 / 1920×1080 重拍、概览首屏检查 fold_overview + summary.json
  （溢出矩阵）。首屏检查：服务状态/推理状态/今日用量 hero/Prompt·Decode TPS/
  紧凑行全部位于首屏（1366×768，innerHeight=768）。

### 验证（终批）

- 全量 `unittest discover -s tests`：**1059 例 OK**、0 失败（1.5.0 基线 986 →
  1047（阶段一）→ 1051（覆盖补齐）→ 1059（终批），本轮累计 +73）。
- `checks/run_ui_audit.py` 40/40（后端 8/8、前端 18/18、术语 92 项、ui_audit 40/40、
  mobile 25/25；终批产物 artifacts/ui-160-final，含首屏检查与 100/125/150% 缩放）。
- 阶段一验证快照（1047 时代）：checks 三件套全绿；证据 `artifacts/ui-170-usage/`、
  `ui-190-perf-reorder/`、`ui-180-sixpages/`、`ui-180-settings-about/`（DOM 审计：
  无横向溢出、0 console error）。
- 已知遗留：390px 各页节内 8px 横向溢出（设置页 16px——rail 横滚），docOverflow
  全 0（无横向文档滚动）——page-header/rail 为既有模式，经阶段二页头统一推广到
  全部页面，非本轮引入缺陷；Strata 链（9091）实机验证期间每 5–30s 已连接↔已断开
  交替（GPU 争用 + timeout 3s 偏紧），版式证据不受影响。

### 可靠性专项批（1.6.0 项 1–8，2026-12-19）

> 发布前数据可靠性专项：P0×4（服务切换污染 / Strata 反复断连 / busy-idle 矛盾
> 收敛 / 采样时间假象）+ P1×3（自定义路径 / 间隔热修改 / 统计口径）+ 验收。
> 提交按文件域分批（strata 链 / llama 链 / 统计口径 / 隔离测试 / 文档）；
> 不打 tag、不发布、version.py 保持 1.5.0。终批遗留的「Strata 每 5–30s 断连」
> 由本批项 2 消解（见下）。

**P0-1 服务切换数据污染（服务身份 + 采集代次）**：strata_collector 引入
`_epoch` 代次——服务切换（server_id 变化）后在途旧代结果按代次比较丢弃
（hot_round/perf 补采/telemetry/histogram/v1status/props/models 全端点守卫）；
`_requests_all_cache` 携带 `(server_id, metrics_rel_path)` 身份键（场景 D 不串服）；
切换时 `_flush_pending_sample`（旧身份 pending 按归属落库，场景 B）+
`_isolate_service`（端点健康/内存态/新鲜度/节流时钟/perf 队列全重置，场景 A
基线串扰；C 补采迟到写入由代次守卫拦截）；`server_identity` 纳入非 root base
path（同 host:port 不同路径的两服务不再混同，root path 保持旧格式兼容存量
DB 键）；llama.cpp 侧 `apply_config_update` 在 metrics_url 变化时先消费
`_pending_sample` 落库（同语义；全局 baseline 键为已知局限，汇报注明）。

**P0-2 Strata 反复断连（超时策略 + 错误分类 + 端点诊断）**：
`llama_server.timeout_seconds` 真正生效——`_t_hot/_t_warm/_t_cold` 三档由配置
派生（旧代码 HOT/WARM/COLD 硬编码 1.5/3.0/5.0，配置值不生效），5 处 fetch 与
诊断全部携带 timeout/effective_timeout_s；capability backoff 跳过不再计为失败
（`record_skip`，should_poll 节流期与失败 streak 解耦——旧代码把跳过当失败累计）；
错误分类细分 connect/read/write/pool_timeout（连接拒绝仍=unreachable）；
`next_probe_at()` 估算下次探测时间；`EndpointRegistry.reset()` 支撑切换全重置。
实机监测（9091 网关，660s/132 轮）：9 端点 100% 成功、0 超时、0 断连/恢复事件、
p50 5–8ms（/status 单次 max 736ms 印证争用尖峰）——此前「每 5–30s 断连」为
采集侧问题（超时不生效 + 跳过计失败），网关本身健康。

**P0-3 推理状态与服务状态统一（单一判定来源）**：`_compute_activity` 为唯一
判定来源（telemetry/metrics/status 三向证据 + confidence + source 标注）；
status 合并按新鲜度门控——过期 status 载荷不再并入 live 快照（旧代码 stale
status.queued/busy 可长期钉住状态，与 stale busy 钉住 busy 同根因）；成功轮
activity 先于 server_state 计算，状态由活动驱动收敛（busy 过期不再钉住）。
概览/性能/托盘同读 `_last_activity`，口径一致。

**P0-4 最近成功采样时间假象（三时刻分离）**：`last_attempt_at`（每轮发起）/
`last_success_at`（解析成功才推进）/`last_persisted_at`（落库成功才推进）——
失败不再伪装「最近已采样」；三时刻随 freshness/诊断接口暴露（实机监测已验证
字段输出，健康时三值相等）。

**P1-5 Metrics 自定义路径**：`_run_perf_backfill` 与 `fetch_all_requests` 不再
硬编码 `/metrics?requests=all`，统一走 `metrics_rel_path`（metrics_path 配置
生效）；metrics_path 变更即时失效 requests 缓存。

**P1-6 llama.cpp 间隔热修改**：`apply_config_update` 改用
`DeadlineScheduler.set_interval`（唤醒 + 重锚）——旧代码直接赋 `.interval`
属性，run() 每轮锚定 deadline 不重锚，改小间隔后首轮仍等旧 deadline（60→2
后第一 round 最多再等 60s）；全调度器同类核查：strata 侧 WarmScheduler 同
机制已修，无其它裸赋值点。新增 tests/test_interval_hot_reload.py：9 组变更
（60→2/2→60/30→1/1→30/5→3/3→5/10→1/1→10/15→3）+ 真实时钟节拍（60→1 后
2.2s 内 ≥2 轮）+ 未启动路径；scripts/verify_intervals.py 5/5（N=2/3/5/1/3）。

**P1-7 统计口径统一（用量页 vs 历史页）**：/api/usage-summary gap_count 改为
区间原始行数（与历史页 get_gap_range_stats 同口径，跨日缺口不再双计——50→48
差异根源）；有 live 样本的日按首样本起算缺口秒（旧 batch 口径全天计，首样本
前缺口侵蚀覆盖——43.5% vs 85.5% 差异根源）；响应回显 `range`
（start_date/end_date）。口径说明：用量页「最近 7 天」=7 自然日（cutoff=
today-6 00:00），历史页 7d=滚动 168h——对账须用同窗（自定义范围）。

### 验收（可靠性专项批）

- 全量 `unittest discover -s tests`：**1094 例 OK**、0 失败（终批 1059 → 本批
  +35：隔离/竞态/超时/状态/新鲜度 27 + 统计口径 5 + 间隔热修改 3）。
- checks：check_backend 8/8、check_frontend 18/18、verify_intervals 5/5；
  `scripts/ui_audit.py check`（8912 实机）：**page-fails 0、console-errors 0**
  （桌面/移动/平板全视口 + 759–762/1099–1101/1365–1367 断点全 PASS；报告
  artifacts/ui-160-audit/diagnostics/check-report.json——上一轮「171 fails」
  为死端口 8790 伪影，活端口复跑全绿）。
- 已知遗留（不变）：390px 节内 8px 横向溢出为既有模式（doc 级 0）；实机
  9091 网关争用尖峰（/status max 736ms）仍在 timeout 预算内。

### 阶段一：可靠性修复（改版八阶段任务书 · 阶段一，2026-12-19）

> 改版八阶段任务书阶段一（数据可靠性）：服务身份基线命名空间、四时刻
> 端到端、异步隔离补漏、flush 落库补全。消解上一「可靠性专项批」的两处
> 遗留——P0-1「llama.cpp 侧全局 baseline 键为已知局限」与 P0-4 三时刻仅
> Strata 侧。不打 tag、不发布、version.py 保持 1.5.0。

**项1 llama.cpp baseline 服务身份命名空间**：state 的 Counter baseline 从
全局裸键改为 `llama:{identity}:{metric}` 命名空间键——identity=基础地址
（host:port + 非 root base path；与 Strata server_identity 派生一致；
metrics_path 变化是同一服务，baseline 延续）。`_namespaced_state` 前缀过滤
（裸键/其它身份/strata: 行全排除）；存量 1.5.x 裸键不作 baseline、不删除
（不混算、与新键共存）；服务切换时 `_flush_pending_sample` 先按旧身份落库
pending + `_isolate_service` 定向重置（旧服务缺口收口/GapTracker 重建/slot
TPS 基线与失败 streak 归零/四时刻归零/内存态清空——避免旧服务攒的 4 次
失败 + 新服务首轮误判离线）；A→B 后 B 首轮 delta=0 建立自己的 baseline
（不再混入 A 的计数器），A→B→A 回原 baseline 继续，同身份重启仍走
counter_reset。

**项2 四时刻端到端（llama 侧 + API + 托盘 + 页头）**：`last_attempt_at`
（每轮发起）/`last_success_at`（解析成功才推进）/`sample_timestamp`（有效
样本）/`last_persisted_at`（落库成功才推进）——llama 采集链补齐（Strata 侧
上批已做），Strata `_isolate_service` 补三时刻归零；`/api/status`（三分支
统一）与 `/api/overview` service 块透传全部四键；概览页头「最近成功采样」
主显示 last_success_at（回退旧字段 last_update），tooltip 区分四时刻
（最近检查/最近成功采样/最近有效样本/最近成功写入）；托盘菜单新增
「最近成功采样」行（空=--）；app_state 携带 last_success_at+service_identity。

**项3 异步隔离补漏（代际守卫扩展）**：Strata `_fetch_text` 请求开始捕获
代际——全部健康写入（`_record_endpoint`/`_fetch_error`/invalid_response）
先比代际，旧服务晚到响应不再污染新服务的 consecutive_failures/backoff
（旧代晚到 404 不再触发 15s capability backoff 跳过新服务首条 metrics）；
`_run_perf_backfill` 请求前捕获 instance_id（抓取期间切换会重置
`_telemetry`，响应后再读会丢旧服务实例 id 或错系新 id）；
`fetch_all_requests` 缓存身份键加入代际（A→B→A 在途结果不写入新 A 的
缓存）；llama 侧 `hot_round` 对称捕获 round_identity，轮中换址后旧身份
在途样本丢弃不落库。

**项4 flush 落库补全（性能数据）**：`_flush_pending_sample` 除 token 外把
性能数据（请求级历史 + 配置档案/事件）同按旧身份落库——
`_persist_perf(metrics, now_wall, server_id=sid)` 独立 try（token 落库失败
不拖垮性能落库，反之亦然）。

**测试适配与修复**：新增 tests/test_llama_namespace_160.py（14 例：A→B /
A→B→A 切换、同身份重启 reset、存量裸键兼容、前缀过滤、代际守卫、pending
按旧身份落库、四时刻推进/归零/API 透传、flush perf 三场景）；
test_lifecycle / test_persistence / test_provider_switch / test_reliability /
test_strata_reliability_160 适配命名空间键与三元组缓存身份键。修复：
`_isolate_service` 对只读属性 `_last_valid` 赋值（AttributeError；GapTracker
重建已重置，删该行——新测试暴露）。

### 阶段二~五：UI 改版（改版八阶段任务书 · 阶段二~五，2026-12-19）

> 改版八阶段任务书阶段二~五：Win11 Fluent 设计方向 + 统一设计基础 +
> 概览页/性能页重构。提交 02a2a06（基础清理）/a9bce69（阶段四）/
> 本提交（阶段五）。不打 tag、不发布、version.py 保持 1.5.0。

**阶段二/三（设计方向+基础，02a2a06）**：tokens.css 已具备字号阶梯/
tabular-nums/间距/圆角 8-12/Win 蓝/状态色体系；圆角旧名（small/medium/
large）14 处迁移主名（micro/control/card，值不变零视觉变化），DEPRECATED
定义删除。审计结论：.stat-value nowrap+ellipsis（mid/small 档刻意允许换行
防窄列截断）；全部图表 setOption animation:false（刷新不抖动）；交互态
hover/active/focus-visible/disabled 已覆盖（focus 为全局 ring）；loading 态
由既有空值/过期提示体系承载。

**阶段四（概览页重构，a9bce69）**：新增横向关键指标条（Prompt TPS/Decode
TPS/今日 Token 总量/上下文已用 四格横排，data-phase 活动阶段突出）；左
60% 由「推理状态」改为吞吐趋势图（复用 renderTpsChart +
/api/throughput?minutes=60，15s 低频轮询，阶段徽章入面板头）；紧凑行改
推理资源（运行中/排队/KV Cache/草稿接受率——KV 为新增字段，llama.cpp
0~1 gauge，Strata 恒 NULL 显示 "--"）；1366×768 首屏预算：图高 176px +
主区垂直内边距 lg→md，服务信息/指标条/60-40/推理资源四区全入首屏（实测
折叠线 766）。

**阶段五（性能页重构，本提交）**：Token 吞吐率双图 renderDualTpsChart——
单实例双 grid（上 Prompt/下 Decode，独立 Y 轴各自 +15% headroom 与轴名，
axisPointer link 十字光标，tooltip 从时间戳索引直取双通道值防跨 grid
params 缺失，缺口断线/单点符号/空态沿用原图）；G 段实时推理状态 11 项按
口径分三组（当前请求 5/引擎速率 4/会话状态 2，元素 ID 不变渲染 JS 零
改动）；当前任务收紧（#llmSlotList/#stReqList max-height 320px 内滚）；
MTP 段适配 Strata（注释/tooltip 改 llamacpp/Strata 通用——daily_usage
同源已可用，位置图 Strata 空态如实）。验证：1366×768+1920×1080 双视口
审计 grid=2/series=2/Y 轴名/pointer link/三分组/11 ID 无缺/列表封顶/零
横向溢出（artifacts/ui-160-stage5/）。

### 阶段六~七：分析页升级 + 截图验收（改版八阶段任务书 · 阶段六~七，2026-12-19）

> 改版八阶段任务书阶段六/七：分析页三项升级 + 截图驱动验收（四服务器
> 隔离环境 × 分辨率/缩放/主题/状态矩阵，三轮目检）。提交 39ec291（阶段六）/
> 本提交（阶段七证据 + 阶段八验证）。不打 tag、不发布、version.py 保持 1.5.0。

**阶段六（分析页，39ec291）**：①对比差异方向色——deltaMark 返回
delta-better/worse/flat 语义色 span（改善=success/退化=error/持平与中性=
secondary），调用点去 esc；②配置时间线 A→B→A 阶段带——events 正序合并
连续同指纹为阶段，段宽 ∝ 时长（最小可见宽），字母指派 + 摘要行「配置阶段
N 个 · 切换 M 次 · 模式 A→B→A」，title 给指纹/时长/来源/档案/回填请求数，
末段=进行中；③请求历史表滚动锚点状态保持——data-req-key + 首个可见行
锚点，重渲染后补偿 .content 滚动（自动刷新/加载更多不再跳回顶部；展开态/
筛选/分页本已 state 驱动）。审计结论：统计区（6-7 格）/专业数据表
（CMP_PRIORITY 排序 + 12 指标 + 样本量 + 5 类可比性提示 + 指纹折叠）/
正式报告界面（buildReport 1.4.1 扩展）均已达标。验证：node --check、
check_frontend 18/18、实机 A→B→A→C→D 阶段带（5 阶段）、方向色 3 改善/
7 退化/1 持平。

**阶段七（截图验收，本提交）**：隔离环境 seed_ui160.py（3 档案含 111 字符
长模型名/760 请求/A→B→A 时间线/13 亿大数字/300 点×2s 密集曲线/V100-B
种子卡——与实机 V100+T400 合计恰为 2×V100-PCIE-32GB+T400 三卡/2 缺口）
+ 四服务器（8913 种子/8912 实机/8914 离线死端口/8915 无历史空库）。
矩阵：三重构页 × 1366/1600/1920/2560 × 100/125/150%（deviceScaleFactor
物理分辨率等效法，真实布局回流）× 深/浅主题 + 六页基线 + 状态照（推理中=
/v1/chat/completions 触发、离线、无历史、过期=离线 stale）。42 镜 × 三轮
目检：轮1 发现种子曲线稀疏 + GPU index 冲突 → 轮2 确认三卡/阶段带/方向色/
长模型名折行，发现吞吐图仍稀疏（60s 采样 + prompt 尖峰顶高 Y 轴）→ 轮3
改 300 点×2s 与真实采集同密度。终态：42 镜零横向溢出；概览 1366@100%
首屏（折叠线 742）；125/150% 缩放首屏未达 = 物理缩放后果（可用 CSS 高度
614/512px），如实标注；交付 artifacts/ui-160-redesign/ 三页桌面 1920 深色。

### 阶段八：交付验证（改版八阶段任务书 · 阶段八，2026-12-19）

> 阶段八：全量回归 + checks 五件套 + 性能审计 + 证据归档。不打 tag、不
> 发布、version.py 保持 1.5.0。

**验证数字**：全量回归 **1108/1108 OK**（861s）——前跑唯一失败
test_banned_legacy_terms_gone 系阶段四吞吐趋势注释含废弃术语「最近 60
分钟」（test_ui_terminology.py:94 禁词表）→ 改「滚动窗口」后复跑全绿。
checks 五件套：check_backend 8/8；check_frontend 18/18；verify_intervals
5/5 PASS；UI 审计（8912 实机）page-fails 0 / console-errors 0（1.5.x 时代
171 fails = 死端口 8790 伪影，已消解）；性能审计（_live_test/perf_audit.py）
三重构页 render DOM 2353–4858 节点 / heap 7–11MB / FCP 352ms / 空闲 30s
请求 41–103 次。证据：artifacts/ui-160-redesign/（3 镜）+ ui-160-stage7/
（43 镜）+ ui-160-stage8/（性能审计 JSON）。

### 数据一致性与显示修复批（最终精修六阶段任务书 · 阶段一，2026-12-20）

> 阶段一：独立复核 8 问题修复。不打 tag、不发布、version.py 保持 1.5.0。

- **① 概览服务卡最后样本时间三态**：`renderOvService` 改 `last_success_at`
  字段存在性判断（字段不存在→回退 `last_update`、显式 null→「未采集」、
  有效→时间戳）；Strata 切换 `_isolate_service` 同步重置 `last_update`
  ——切到 B 服务后旧 A 的最后样本时间不再漏入。
- **② fetch_all_requests 旧代结果整体丢弃**：调用前捕获身份
  `(server_id, metrics_rel_path, _epoch)`，fetch 在途时身份变化则
  `return [], False`——旧代数据不再被按新服务身份标注返回；前端
  `loadRequests` 已有 `reqSeq` 序号护栏（1.6 #8），两端闭环。场景D
  测试按新语义更新（在途切换 → ok=False、缓存不写）。
- **③ 测试去真实 9091 依赖**：`test_strata_timestamps_progress_and_reset`
  改 `_fetch_text` stub（fixture metrics_idle.json），不再依赖真实
  Strata 网关；断言补 `last_update` 推进与重置。
- **④ charts.js 每曲线独立 showSymbol**：吞吐双图 `_isolatedPoints`
  孤立点（前后邻皆 null 而实值非 null）散点系列常显，主系列 ≤7 点
  才开 showSymbol，缺口断线不插值——孤立点不再被 `showSymbol:false`
  吞掉。
- **⑤ 「可用数据」重复文案**：概览 `data-note` 去前缀（页头徽标已承载），
  仅保留数据范围说明。
- **⑥ 配置时间线遵守时间筛选**：`loadEvents` 按所选范围取数（limit
  5000 + 窗口参数）；后端 `get_perf_config_events(start_ts, end_ts)` +
  `get_perf_config_baseline`（窗前最后有效配置）；前端：baseline 首段
  （synthetic）、未知来源虚线段（`.phase-unknown`）、窗口含当前时刻才
  标「进行中」、同指纹稳定色（fp 哈希）、`fmtDur` 中文自然时长、带容器
  `overflow-x:auto` 收敛。
- **⑦ /api/throughput 活动语义**：`last_activity_ts` 从「最后样本时间」
  改「最后推理活动时间」（processing/busy>0 或 prompt/output delta>0，
  逆序扫描）；新增 `last_sample_ts` 保留原语义——「最后活跃」不再把
  空闲采样误报为推理活动。
- **⑧ GPU 功耗聚合口径统一**：新增 `_gpu_power_total_w`（device_uuids
  监控过滤 + 非 null 每卡功耗求和），概览 system 功耗与 `/api/gpu`
  列表同源；仅监控 N/A 卡 → 「不可用」（不画 0W）；每 GPU 卡携带
  `sample_timestamp`（`/api/gpu/status` + overview gpus 块 +
  `poll_interval_seconds`），前端超 3×轮询间隔单卡「已过期」徽标
  ——「概览 GPU0 39W / GPU1 不可用 / GPU2 181W 而主机摘要 39W」的双源
  分裂消解。

**测试与验证**：新增 4 例（`test_gpu_api.PowerAggregation160Tests` 三卡
fixture：两卡有功耗+一卡 N/A → 合计 150.5W / 监控过滤 / 仅 N/A → None /
每卡 sample_timestamp）；全量回归 **1112/1112 OK**；checks 五件套：
check_backend 8/8、check_frontend 18/18、verify_intervals 5/5 PASS、UI
审计（8912 实机）page-fails 0 / console-errors 0、性能审计三页 DOM
2373–4888 / heap 10–21MB / 空闲 41–103 请求/30s（与阶段八基线相当）。
受影响模块复跑全绿：gpu 25 / llama_ns 14 / strata_rel 27 / perf 83 /
api 17 / terminology 92 / coverage 5。

### 分析页重构（最终精修六阶段任务书 · 阶段二，2026-12-20）

> 阶段二：分析页（page-perf）完全重新设计。不打 tag、不发布、version.py 保持 1.5.0。

- **配置管理表格替代双列卡片**：`renderConfigs` 改 `table-full` 表格
  （选择/名称+指纹/备注/模型/参数摘要/生效窗口/操作）；模型长名 240px
  截断省略（全量参数在详情面板），保住参数摘要/窗口/操作列可见。
- **A/B 槽位选择**：「设A / 设B」按钮替代复选框（A=基准、B=对比，各占
  一槽天然上限 2）；同槽再点取消、跨槽自动移入；选中行 `cfg-selected`
  高亮。
- **右侧详情面板**：新 `#perfCfgDetail`（grid 2.2fr/1fr、≤1100px 单列、
  sticky）——行点击展示完整 CFG_LABELS 参数 + 指纹复制 + 模型/引擎 +
  窗口内统计（样本数/Decode 中位/首 Token P95/草稿接受率）。
- **请求历史服务端排序**：`/api/perf/requests` + `db.get_perf_requests`
  增 sort/order 参数（白名单 start_ts/prompt_tokens/output_tokens/
  decode_tok_s/first_token_s/finish；非法值静默回退 start_ts desc，不
  422）；排序作用于**完整筛选集**（非仅已加载页），id 同向次级排序保
  OFFSET 分页稳定；列头点击 ▲/▼ 标注 + aria-sort。
- **对比视图沿用阶段一语义**：A=基准/B=对比 meta 行、方向色
  （改善/退化/持平）、可比性提示（样本量<5/模型/引擎版本/上下文/缓存
  复用分布）、完整指纹折叠——新表格布局下复核。

**测试与验证**：新增 `test_perf_requests_sort`（默认 desc/asc/白名单外
注入回退）；全量回归 **1113/1113 OK**；checks：check_backend 8/8、
check_frontend 18/18（新表格布局 mount 测试含内）、verify_intervals
5/5 PASS、UI 审计（8912 实机）page-fails 0 / console-errors 0、性能审计
三页 DOM 2375–4924 / heap 10–16MB / FCP 196ms / 空闲 41–104 请求/30s
（与阶段一基线相当或更好）；截图验收 artifacts/ui-160-stage2-perf/
（6 镜：默认 / A·B 选中 / 详情 / 请求历史 / 排序▼ / 移动 390——ab_on=2、
detail_params=35、delta 3↑/7↓、doc_overflow 0）。

### 概览页精修（最终精修六阶段任务书 · 阶段三，2026-12-20）

> 阶段三：概览页精修（指标条去重 / 吞吐图 / 今日用量 / 推理资源 /
> 硬件摘要 / 离线标注）。不打 tag、不发布、version.py 保持 1.5.0。

- **指标条去重**：横向关键指标条移除「今日 Token 总量」格（与今日用量
  hero 数字同源同口径的纯镜像）——四格变三格（Prompt TPS / Decode TPS /
  上下文已用），grid 4→3 列。
- **吞吐图生成速度优先 + 窗口切换**：`renderTpsChart`（仅概览使用）
  图例/系列/tooltip 序 Decode 在前；面板头新增 5/15/60 分钟 seg
  （`state.ovThroughputMinutes`，切换即后端重查而非前端切片）；
  `/api/throughput` 下限 15→5（`ge=15`→`ge=5` + 两处 `max(15,…)`→
  `max(5,…)`）——修复实测：minutes=5 原被 422 拒绝，seg 切换后图表
  冻结在旧窗口（x 轴不变）。
- **今日用量去嵌套 + 构成比例条**：`.ov-today-card` 移除 `.card` 内嵌
  （融入主区右栏，不再双卡中卡）；breakdown 下新增堆叠比例条 + 图例
  （输入=accent / 缓存复用=success / 输出=warning；总量 0 时 JS 隐藏）。
- **推理资源动态展示**：运行中 >0 accent 高亮、排队 >0 warning 高亮
  （`stat-hot`/`stat-warm`）；KV Cache 无数据源时整格隐藏（不再恒显
  "--"）；MTP unavailable 整格隐藏（disabled/no_data 保留——有意义
  的状态）。
- **硬件摘要高度 + 离线数据源标注**：GPU/主机双面板内容顶格
  （`align-content:start`，不被对侧拉伸）；主机面板头新增 `#ovHostLine`
  提示（「系统采集离线 · 指标不可用」）；服务不可达时统计窗口文案改
  「服务不可达 · 下方为最后成功采样」。

**测试与验证**：概览 DOM 审计全绿（strip_cells=3 / seg×3 / 构成条
2.4%/96.7%/0.9% 与实数据一致 / today_flat / KV 格自动隐藏 / 三视口
doc_overflow 0）；截图验收 artifacts/ui-160-stage3/（桌面 60 分钟默认 /
5 分钟切换 x 轴 11:14→11:18 真实窗口 / 移动 390×844）；perf_audit 三页
DOM 2385–4934 / heap 10–14MB / FCP 196ms / 空闲 41–101 请求/30s（与基线
相当）；check_frontend 18/18、test_ui_terminology 92/92、全量回归
**1113/1113 OK**。

### 性能页精修（最终精修六阶段任务书 · 阶段四，2026-12-20）

> 阶段四：性能页精修（推理状态区中文化 / 0 与 — 语义 / 四时间口径 /
> 双图局部空态）。提交 075ac7e；check_frontend 18→21 断言。

- **阶段全中文化**（`_phaseLabel` 纯函数，app.js）：引擎原始 phase
  （Strata /metrics live.phase 英文自由文本）经精确表映射——thinking→
  思考中 / generating·decode→生成中 / reading·prefill→处理 Prompt /
  queued→排队中 / draining·finalizing→收尾中 / idle→空闲；前缀族兜底
  （think*/tool*·writing*/read*·generat*·decod*·final*·wrap*·summar*）；
  未知 phase 回落状态标签（必为中文），原始串进 `stPhase` 悬停 title
  可核对。info-tip 同步更新。
- **0 与 — 语义统一**：真实 0（空闲 Counter 差分/无请求）显示「0 tok/s」；
  仅 null/缺失/离线显示「--」；「--」且在线、窗口内有推理活动时 title
  补「当前无推理活动 · 最后推理 HH:MM（N 前）」——区分「无数据」与
  「当前无推理」，不再同时出现「0 tok/s」+「暂无速率上报」矛盾表述。
- **四时间口径区分**（推理状态区）：①采样时刻=页头新鲜度 badge；
  ②最后推理活动=`/api/throughput` last_activity_ts（速率副标+进度副标+
  窗口平均行同源）；③引擎运行时长=stUptime；④速率统计窗口=引擎 Ns
  窗口提示。空闲时副标不留白——显示最后推理时刻；进度副标空闲补
  「最后推理 HH:MM（N 前）」。
- **双图局部空态**（renderDualTpsChart）：一侧窗口内完全无采样时在对应
  grid 中心放「该窗口无 Prompt/Decode 采样」占位文字（旧行为整图空白，
  无法区分「本侧无采样」与「采集中断」——中断仍由 _gapBreaks 断线
  表达）；共享时间轴 axisPointer link 同步悬停保留。

**测试与验证**：check_frontend 21/21（新增 _phaseLabel 单测：精确表/
前缀族/未知回落/title 四断言）；阶段四截图验收 artifacts/ui-160-stage4/
（stPhase 中文化桌面+移动实证 / 双图 grid 40→58 间距 / 名称列宽
-8px 溢出修复）；全量回归 1112/1112 OK。

### 前端性能（最终精修六阶段任务书 · 阶段五，2026-12-20）

> 阶段五：前端轮询去重与性能审计（不改后端采集频率）。八指标对称
> 审计（stash 前后对比）+ 30 次切页泄漏检查 + 请求清单。

- **轮询去重（同端点不重复请求）**：summary/dataQuality/sysStatus 三
  poller 加概览页守卫（`LM.nav.currentPage() === "overview" && ovLoaded`
  才拉取——离开概览页即停）；历史页聚合三件套（summary/trend/health）
  从 2s daily poller 迁出，改 `applyHistoryRange` 内 10s 节流
  （`state.histAggAt`，hard 刷新豁免）+ 事件/可见性变化驱动；daily
  任务收敛 `pages: ["usage"]` 单页（历史页无 daily* 元素）。
- **请求计数导出**（api.js）：`_reqCount{total, byUrl}` 按 URL 计数 +
  `requestCount()/clearRequestCount()` 导出——审计脚本与未来诊断可用。
- **审计设施**（_live_test/poll_audit.py）：两轮 30 次切页（首轮=预热
  一次性成本，次轮=稳态口径）+ 八指标（30s 请求总量/CPU 平均/峰值/
  JS Heap/DOM/ECharts 实例/定时器/接口 P95）+ 14 端点一次性采样清单
  （响应大小/耗时）；fetch 包装器记录 {路径, 耗时}。
- **八指标结果**（stash 对称审计，1366×768，真实 Strata；旧→新）：
  概览 30s 请求总量 **94→48**（任务书基线 103 同量级；新代码 5 端点：
  status/runtime/overview 各 15 + throughput 2 + update/status 1，旧
  代码 8 端点各 13）；历史页 10s 46→28；接口 P95 **2346→36ms**（max
  2356→136ms——旧代码 8 端点并发风暴排队消失）；CPU 平均 13.1→12.8%/
  峰值 25.1→23.5%；30 次切页次轮 Δheap **+18.8→+1.1MB**/Δcanvas 0/
  ΔDOM 0/Δwired 0（双侧无泄漏，新代码增长趋平），首轮增量 canvas+12/
  DOM+890/wired+61 双跑一致 = 一次性图表初始化非泄漏；poll 任务 30
  稳定。
- **请求清单发现**：/api/throughput 单次响应 **548KB** 为最大（60 分钟
  窗口全量采样点）；最慢端点 daily 349ms / history-summary 334ms /
  trend 325ms / system-status 173ms（均为 DB 聚合查询）。
- **可见性语义核实**（既有行为，无需改）：polling.js visibleOnly 任务
  页面隐藏跳过本轮（计时器续）；变可见 refreshAllNow + rescheduleAll
  ——「离页停轮询/最小化降频/恢复即刷」全部满足。

**测试与验证**：test_daily_registration_pages 契约更新（pages usage
单页 + histAggAt 节流断言）；check_frontend 21/21、check_backend OK、
node --check 0；审计产物 artifacts/ui-160-stage5/poll_{before2,after3,
   before3}.json。

### 终轮精修与验收（最终精修六阶段任务书 · 阶段六，2026-12-20）

> 阶段六：全矩阵终轮验收（四分辨率 1366×768/1600×900/1920×1080/390×844
> × 缩放 100/125/150% × 深/浅 × 12 状态矩阵，截图前断言真实 activity
> 状态）+ 验收暴露缺陷全修。四轮截图：首轮 46 镜 → 修正轮状态重拍 →
> 修正轮 2 共 17 镜 → 移动重拍 8 镜；证据 artifacts/ui-160-final-polish/。

- **采集链口径修复（strata_collector.py）**：提取 `_request_counts()`
  helper——采样路径与 `_online_snapshot` 共用「Telemetry work.active/
  queued 优先（TELEMETRY_FRESH_TTL 新鲜度判定）、live.running/waiting
  回退」；此前快照只读 live、与采样路径分叉，生成期间 /api/runtime、
  /api/overview 与性能页 KPI 读到过期 0（s04 实测：Strata 1 active+3
  queued 而 perfProcessing=0）。新增 RequestCountsConsistencyTests
  3 用例（telemetry 优先/过期回退/快照端到端一致）。
- **移动面板头折行（pages.css）**：`@container ovpage (max-width:560px)`
 ——「吞吐趋势」标题在 390×844 实测被 5/15/60 分钟 seg 按钮挤成逐字
 竖排（标题宽被压至单字、引擎实时速率被截断）；现头内允许折行、标题
 单行不压缩（实测 112×23）、窗口口径说明独占一行、seg 与查看链接落
 下一行。仅影响使用 .ov-panel-title/.ov-stat-window 的吞吐趋势面板头。
- **验收矩阵结果**：12 状态全达标——s01 空闲（重试 3 次+断言与截图间
  无漂移）/s02 80K 大 prompt「处理 Prompt」两页/s03 2500tok 真「生成
  中」/s04 4 路并发 perfProcessing=1+排队 3（采集链修复后端到端验证；
  概览 ovProcStat 同源一致）/s06 FakeStrataServer 随机端口假上游+全新
  空库 rows=0「暂无请求历史」空态（隔离 9091 历史回填污染）/s07
  #perfConfigs 111 字符长模型名截断显示/s08 3 卡/s09 series 级读取：
  Prompt 孤立点 scatter 17/17 全非空+line 25/308 稀疏、Decode line
  201/308 含 null 缺口（修 nnCount 循环覆盖统计 bug）/s10 统计条 2281
  样本/s11 时间线 A→B→A/s12 自定义区间。横向溢出 0（全部镜组）；
  body 字号 14px 无缩小；浅色×125%/150% 与移动 390×844×4 页×深/浅
  全过（标题几何审计 single_line=true）。
- **服务器基座修正**：四服务器显式 `LLAMAMONITOR_CONFIG=_live_test\cfg_*.json`
  （web.port 8912/8913/8914/8915）+ `--db` 显式库文件（cfg 内
  database.path 与实际库脱节、旧实例端口/DB 来源不可考，改显式声明）；
  8915 以假上游 cfg_nohist2.json+empty160b.db 隔离历史回填。

**测试与验证**：全量回归 **1116/1116 OK**（942s；基线 1113+新增 3）；
strata 全家 187 OK；check_backend 8/8、check_frontend 21/21、
verify_intervals 5/5、node --check 0；ui_audit（8912）全 PASS
（桌面 9 页+mobile 360x740/390x844/414x896/430x932+tablet 768x1024/
820x1180 共 68 镜，page-fails 0、console-errors 0）；
截图审计 audit_final_polish{,_fix,_fix2}.json + audit_mobile_recheck.json。

### 发布前修复轮（1.6.0 发布前：问题 1–7 + 二节六页精修/三节三页收尾，2026-12-20）

**问题 1–7（各自红→绿测试与提交：cb26519 / aaa6fe1 / bf6137b / 5eb3094 / e8d79dc / 192f427 / de79d97；问题①②⑦深化：521ffd1 / 0324e63 / 6431570）：**

1. **请求历史排序/分页/自动刷新一致性**（cb26519）：服务端排序白名单 6 列（`db.get_perf_requests` ORDER BY+分页）；前端请求代次计数防过期响应覆盖新选择；自动刷新保留用户筛选与排序。RC二节深化（521ffd1）：请求身份统一 `reqIdentity`（稳定 DB id 优先；server+instance+request_id 复合兜底、缺失段省略兼容旧数据）——跨实例同名 request_id 不再互相吞并/去重误删；加载更多 `moreSeq` 代次（守卫通过才占用，过期响应不锁死列表）；`refresh`/`refreshAuto` 计数 loading（范围切换等用户操作不再被 `state.loading` 吞掉）；分页稳定性测试（700/5400/10000 条+持续插入：首页∪次页=全集、不丢不重）。
2. **吞吐图长窗降采样假断线**（bf6137b）：`_downsample_throughput` v2——原始层识别真实缺口（间隔 > 3×中位采样周期 + 节奏频次豁免 ≥max(3, 5%)），降采样只在缺口段内合并、短段（≤bucket）逐点保留；响应携带 `gaps`+`downsample` 元数据，前端 `_gapBreaks` 精确边界模式。10800→1800 不再产 1799 个假断点。RC三节深化（0324e63）：`_cadence_analysis` 双豁免——局部节奏（连续 ≥3 相同间隔整段豁免）+频次豁免，修复混合节奏 5000×2s+100×10s（10s 段仅占 ~2%<5% → 旧版 ~100 处假缺口）与 120×10s+600×2s（直通硬编码 `gaps=[]` → 前端启发式误判 120 处断连）；直通路径也返回真实 gaps（`_throughput_gap_pairs`）——降采样/非降采样语义统一；`_gapBreaks` 有 gaps 键即精确模式（`/api/live` 等无 gaps 键旧路径保留间隔启发式）；`coverage = min(分钟桶数, 整跨度+1)`（5 分钟连续数据不再虚报 available_minutes=6）。
3. **时间范围切换异步竞态**（aaa6fe1）：概览/分析窗口切换请求代次守卫（`createReqGuard`），逆序返回丢弃，最终画面与最后选择一致；5→15→60 快速切换+慢网络+逆序返回测试。
4. **历史页轮询打断用户**（5eb3094）：soft 刷新保留已加载范围（`_histSoftLimit` 纯函数导出单测），聚合代次与范围代次分离，showAll 展开态不被收起。
5. **available_minutes 语义错误**（e8d79dc）：六口径区分——range/span/coverage/gaps/last_sample/last_inference；空库=0（旧版 `max(1,0)` 假装 1 分钟）、59 分钟前单点=1（旧版按 oldest→now 跨度宣称 ~59/60，采集已停不知情）；`_throughput_coverage` 纯函数 + 8 用例钉扎。
6. **Strata 活跃 Slot 口径**（192f427）：`perfActiveSlots` 钉住 Slot 语义（`/slots` is_processing 计数/总 Slot 数，`_strataActiveSlots` 纯函数）；活跃请求/排队由 perfProcessing/perfQueued（Telemetry work，含 Slot 外请求）、并发配置由 stConcurrency 承载——四口径各归其位；slots 空显式 `--`（旧 guard 保留上一轮旧值）。
7. **SQLite 损坏恢复**（de79d97）：`db.recover_database(src, dst)` 抢救式重建——每表独立连接整表扫描；扫描 RAISED→完好索引 rowid 清单+逐行点查（单行失败跳过并计数，无静默丢失）；无可用索引→暴力 rowid 探测；显式事务；终态 VACUUM；绝不修改 src。真实验证：seed160_offline.db（非优雅退出遗留 WAL 未 checkpoint→btreeInitPage error 11/Rowid out of order；全表 COUNT 全绿是索引扫描假象）18 表 4 抢救（gpu_samples +40528/-320、system_samples +19908/-331、gpu_daily +6/-4、system_daily +2/-2），integrity bad=0。4 契约测试 + E2E 三轮（离线 :9/恢复 9091/断连 :9，全新隔离库）9/9 PASS。RC一节深化（6431570）：`recover_database` 安全契约 v2——前置验证零副作用（src 存在/SQLite 头合法；src=dst 以 samefile+realpath 双判拒绝；dst 主文件/-wal/-shm 任一存在即拒绝——绝不覆盖用户数据）；src 只读 URI（mode=ro）+单一读事务（运行中库未 checkpoint 的 WAL 数据完整可见，src 字节绝不回写）；dst 临时文件构建+os.replace 原子改名；批量插入失败回退逐行（scan_rowwise）并计数核对；恢复后五项核对（integrity/foreign_key/schema 缺失/逐表行数/档案↔请求孤儿）；四态分类 ok/partial/unknown_loss/failed。gpu_daily「COUNT=5 但恢复 6 行」谜底：内联 UNIQUE(date,gpu_uuid) autoindex 损坏丢条目（COUNT 少报 5 vs 物理 10 行/唯一键 6），v2 保留 6 唯一键、拒收 4 重复份并显式标记。测试 4→21 用例（拒绝路径/原子性/WAL 字节不变/四态/真实标本 src 哈希不变；symlink skip=1 需 Windows 权限）。

**二节 · 六页精修（本节提交）：**
- 关于页：品牌统一 TokenMonitor（static/ 零 LlamaMonitor 残留）；双支持——tagline/隐私改「llama.cpp / Strata 本地只读监控工具（启动时自动识别后端）」。
- 系统页：磁盘 I/O/网络吞吐断行修复——`.host-dual` 列规则原仅 `.host-grid` 作用域，系统概览条 6 格 inline span 中途断行（「↑」粘上一行、单位拆行）；补无作用域兜底规则（↓/↑ 各占一行 + tabular-nums）。实测 ↓71.3 KB/s / ↑1.6 MB/s 两行干净。
- 显卡页：「三卡同排指标对齐」——meta 区条件 push（无值整行隐藏）改固定 5 槽位（风扇占空比/P-State/SM 时钟/显存时钟/PCIe），缺失值显 dim `--`（不显 0）；V100（无风扇）与 T400 同排行完全对齐。
- 历史页：头部空圆角条——`.schema-banner{display:flex}` 盖过 UA `[hidden]{display:none}`，空 banner 仍占位；补 `.schema-banner[hidden]{display:none}` 守卫（`.ov-details`/`.attention-card` 同款坑唯一漏网）。
- 用量页/设置页：审计达标零改动（用量四项：层级/口径/稀疏单条诚实/日均+峰值日；设置八组+生效徽标「4 即时 · 1 重启」）。

**三节 · 三页收尾（本节提交）：**
- 概览页：「Prompt/Decode 共轴压扁」——吞吐图单 Y 轴改双 Y 轴（左轴 Decode 主、右轴 Prompt，各自自动缩放 +15% headroom，网格线仅左轴绘制）；同窗双通道时 Decode 不再被压底。实测：左 0–180 绿带 / 右 0–2792 蓝散点各读各的。
- 分析页：「1366 列宽」——统计条 `minmax(150px→140px)`，1366 下 7 格一行放下（原第 7 格孤行）；「详情面板默认选中」——loadConfigs 回退选中首条档案（原占位文案致右侧长期空白；用户点击行接管后不再覆盖）；「横向滚动」项核查 `.perf-config-table{overflow-x:auto}`（pages.css:664）已满足，零改动。
- 性能页：审计达标零改动（缺失值 `--` 统一/窗口+当前语义/双轴图 14px 不缩字体/Strata 专属段标注）。

**验证**：全量回归 1168 Ran（基线 1144+RC一节 17+RC二节 2+RC三节 5）——唯一失败=术语字典未同步关于页新文案（已修：字典术语更新为「llama.cpp / Strata 本地只读监控工具」，复跑 92/92 OK；此后仅测试侧变更，未再全量重跑）；1 skipped=symlink 恢复测试（需 Windows 权限）；check_backend 8/8（RC3 服务器复跑）；check_frontend 46/46（+8：RC二节请求身份 5+RC三节混合节奏 3；此前另有 +4 接线测试：CSS 守卫/GPU 固定槽位/双 Y 轴/默认选中）；verify_intervals 5/5（RC3 复跑全阶段 PASS）；node --check ×3 exit 0；ui_audit(8912) 两轮均 exit 0、page-fails 0、console-errors 0（issue7 postfix + RC3 HEAD postfix，含 bp 1366/1367）；quick 截图 18/18 零溢出（9 页×深浅 @1366×768，artifacts/ui-160-issue7/quick/）；acceptance_matrix 270/270 零溢出（e74e9ed HEAD，acc_{theme}_z{zoom}_{res}_{page}.png，artifacts/ui-160-acceptance/）。

**未验证/未做**：RC2/RC3 为行为级修复（check_frontend 46+gaps 16+minutes 9+perf 90+db_recovery 21 用例钉扎），无布局改动——acceptance_matrix 270 镜保持 e74e9ed HEAD 记录，ui_audit 已于 RC3 HEAD postfix 复核零 page-fails/console-errors；poll_audit 复测（RC3 HEAD）=verdict PASS（active 5、history 页，artifacts/ui-160-stage5/poll_rc_final.json）；symlink 恢复用例需 Windows 权限（skip=1）；tag/发布仍未打（version.py 保持 1.5.0）。

## [1.5.1] - 2026-12-18（验收进行中，暂未打 tag/发布）

**正确性修复（任务书第二步）**：9 项已复现缺陷 + 4 项源码风险复核。
审查基线 458b49f（v1.5.0，Schema 11）。

### 修复（正确性 1–9）
- **#1 perf 配置档案归属（events-first）**：`get_perf_config_profile_at`
  改为优先查 `perf_config_events` 时间线上最近一条可信生效事件（同刻
  tie-break=id DESC；`profiles.first_seen` 仅作补采/启动前覆盖回退）；
  新增只读差异清单 `get_perf_config_diff`（升序重放、标注切换点、不改写
  旧数据）。A-B-A 重激活不再错归中间档案。
- **#2 perf 配置元数据部分更新**：`api_perf_config_meta` 区分未提交/
  显式清空（空串）/非空更新三态；原子更新指定字段并检查受影响行数；
  未知服务/档案返回 404（不再静默成功）；写入失败向界面回错。
- **#3 Strata poll_interval 热生效**：`apply_config_update` 复用运行中的
  `DeadlineScheduler.set_interval()` 并唤醒旧等待；llama.cpp 同步验证
  长周期改短周期首轮即时执行；保存后配置、调度间隔、实际运行次数与
  数据库时间戳一致（5→2 与 60→2 均验证）。
- **#4 服务地址切换基线**：服务身份变化后重建档案与计数基线
  （`_perf_last_fp`/`_perf_last_pid`/请求队列/直方图/在途归属）；同
  指纹跨服务 `first_seen` 不再被抬高（min 合并，时间线首见序真实）。
- **#5 设置页表单字段注册**：`settings.js` formIds 补
  `setProvider/setApiKey/setGpuHistory/setPerfRetention`；统一注册/校验/
  禁用/恢复默认；GPU 关闭时同步禁用历史间隔；密钥留空保持现值、保存后
  清空输入框。
- **#6 缺口统计日界切分**：`get_gap_stats/get_gap_stats_by_day/
  split_daily_gaps` 采用左闭右开区间，缺口与日界×实际监测窗口求交、
  重叠时段合并后算覆盖——23:50–00:10 缺口不再记成两天各 1200 秒
  （应各 600 秒）；恰在零点结束的缺口不计入次日。
- **#7 llama.cpp 模式 perf 能力**：统一服务身份与能力判断，`/api/perf/`
  五项（configs/requests/requests.csv/stats/config-events）缺
  `collector.server_id` 不再 500；响应含能力状态，前端停止无效轮询并
  说明原因（无能力/请求失败/筛选为空三分）。
- **#8 perf.js 加载更多 offset**：改为 `offset += limit` 累加（静态数据
  期望 0,200,400,600）；稳定排序加唯一键第二排序条件；禁止并发重复
  加载，失败后原页重试。
- **#9 基线筛选与日期边界**：`perfBaselineFilter` 三态显性（关闭/同窗
  全量/指定档案），主档案与基线共享时间/结束原因/实例/缓存筛选；自定义
  日期先排序再按服务端本地日构造边界（含末日小数秒，反选不再得到
  前一日 23:59:59）。

### 风险复核（4 项源码风险；平台与复测结果）
复核平台（本机）：**Windows 11 专业工作站版（NT 10.0.26200）+
Python 3.13.14（.venv-final）**，2026-12-18；原审计环境为 Linux。
- **风险1 能效外推**：`buildReport` 不再用固定 24h 功率均值乘窗口时长；
  能效仅在功率与输出 Token 同时间轴/同设备范围/覆盖足够时给出，按样本
  间隔积分（`/api/perf/hardware-trend` 响应附 `energy`：total_kwh/
  coverage_seconds/samples/attribution 归因说明）；单档案无法归因整卡
  用电时隐藏比值并给出原因；报告区分显卡能耗（Wh/kWh）、已监测组件
  功耗（W）与整机功耗。
- **风险2 失败不清空结果**：`loadConfigs/loadStats/loadEvents/
  loadHardware` 失败保留同筛选条件下上次成功值与时间，`renderCycle`
  标注「刷新失败」（全败仅更新提示条、不动其余 DOM）；切换筛选以
  `filterKey`+序号使过期响应失效；分析页请求失败保留编辑/滚动/选中。
- **风险3 用量徽标独立**：用量新鲜度不再依赖全局 status——请求级成败
  跟踪（usage-summary/today-hourly 各自记 ok/failedAt）；status 正常但
  usage-summary 超时显示「请求失败」而非「实时」；服务离线但历史可读时
  仍显示历史新鲜度；「按小时」非今天范围禁用并说明条件（`setDisabled`
  跟随范围切换）。
- **风险4a SQLite 首次建表写锁（已修复）**：`db.py _connect` 的
  `executescript(_SCHEMA_V1)`+`_migrate` 原在 `_tx_with_retry` 边界外；
  现纳入重试循环（locked/busy 重试、耗尽 raise；`IF NOT EXISTS`+
  `user_version` 门控保证幂等重跑）。新测试
  `SchemaInitLockRetryTests`（占锁→释放后成功且 `user_version==
  CURRENT_SCHEMA_VERSION`；锁不释放→重试耗尽 raise）。
  既有预算测试 `test_lock_held_past_retry_budget_raises` 持锁时长
  1.8s→4.0s：两层重试（首次建表 + 写事务，各 4 次尝试）最坏合计
  ~3.1s，1.8s 锁末次建表尝试会被锁释放打断而成功（复现时间线：
  schema 末次尝试 +1.73s 起等锁，holder +1.82s 提交→schema 成功→
  事务首次即成→不抛错）；4.0s 留 ~0.9s 余量，负载下稳定。
  **复测（Windows 11 / Python 3.13.14）：tests/test_persistence.py
  17 tests OK（23.2s）**；原失败场景出自 Linux 审计环境，本机未复现
  锁竞争（用例以 holder 事务显式构造）。
- **风险4b Windows 文件名提取（复测通过；审计所指测试不存在）**：审计
  所称 `tests/test_remote_model.py::test_windows_unc_filename_extraction`
  全仓检索无匹配（**该测试不存在**）。实际相关测试：
  `tests/test_runtime_privacy.py` ModelInfoTests（Windows 路径
  `C:\Users\...`→`model_file_name` 只留文件名+完整路径不进 API）、
  `tests/test_strata_parser.py` test_merged（fixture C:\ 路径）、
  `tests/test_data_management.py` 远程 basename、
  `tests/test_windows_integration.py`。提取实现
  `Path(mp.replace("\\","/")).name`（strata_parser.py:841 /
  llama_runtime_collector.py:203）跨平台一致。
  **复测（Windows 11 / Python 3.13.14，2026-12-18）：
  test_runtime_privacy 22 OK / test_strata_parser 48 OK /
  test_data_management 16 OK / test_windows_integration 21 OK**；
  Linux 侧失败主张在本机无法复现（无 Linux 环境），标记「待 Linux CI
  复核」。

---

## 最终工程验收轮（2026-12-21 · 任务书十一节 · 基线 c218448）

### 正确性修复（①–④，全部红→绿闭环）

- **① SQLite 恢复**（9cf3ddb）：recover_database 保留 PRAGMA user_version
  （旧版 dst 恒 0 → Database 重开重跑 v1→v11 全链，monitor_events 种子
  9→18 翻倍已复现修复）；sqlite_sequence 取 max(src,dst) + DELETE-then-INSERT
  单行保证（OR REPLACE 在无主键表插出第二行的坑已钉扎）；mkstemp 独占临时
  文件；os.link 硬链接不覆盖提交（replace_fallback 兜底）。测试 21→30
  （RED 6F+1E → GREEN 30 OK）。真实损坏库 repaired.db：18 表 4 抢救
  （gpu_samples +40528/-320 等），integrity bad=0；E2E 离线→恢复→断连 9/9。
- **② 历史页深分页**（3dfc6d3）：_histSoftLimit 不再 Math.min(cap,n) 截断
  （220→200/120→100 回缩根因）；_histFetchChunks 分块 cursor 重拉（代次
  失效/失败 ok=false/hasMore 如实）；soft=分块重拉、append=单页续拉、
  reset=首页。check_frontend +4（RED 5F → 50/50）；新
  tests/test_history_pagination.py 3 用例（1200 行 gaps 6 页/连续插入
  50 行/350 行 events 4 页；半开区间边界竞态已规避）3/3×2 稳定。
- **③ 分析页竞态**（2017af2）：loadEvents 补 eventsSeq 代次守卫（then/catch
  双路）——7d→30d 逆序响应不再覆盖配置时间线/基线。loadConfigs/
  loadHardware 与范围无关（接线测试钉住）。+3 用例（RED 3F → 53/53）。
- **④ 吞吐缺口抖动**（0435bb1）：_cadence_analysis 双信号 OR（run≥3 相同
  + 局部周期容差 |delta−居中±5 中位| ≤ max(1s,25%)）——5000×2s+25×
  [9,10,11,10] 假缺口 100→0；data_gaps 已知中断记录优先（known_gaps
  overlay，llama/application 源，双路径 _spans_known_gap）；coverage 钳
  min(桶数, 所选窗口)。RED gaps 2F+2E / minutes 1F（6≠5）→ GREEN 20+10 OK。

### 性能专项（⑤ · poll_audit2.py + 诊断端点 dfa2f2d）

- 新增 /api/_diag/dbprobe（六查询计时+PRAGMA）与 /api/_diag/looplag
  （事件循环滞后监视环）。
- 4 轮（round1/2/3@8917 固定副本 + real8912）verdict 全 PASS：
  heap_delta 1.347/1.367/1.339/1.331 MB（预热后 100 次切页零泄漏；
  rc_final 的 11.1MB = 首访初始化效应，无预热实测 15.4MB）；
  canvas/dom/wired/jsListeners/netIv Δ≈0；cpu_avg 11.3–14.2%；
  sql_probe 全亚毫秒~低毫秒；minimize probe p50 7–9ms 无尖峰。
- **P95 94→1621ms 之谜**：~1.7s 偶发 loop 阻塞三类触发源——启动首轮
  （strata-telemetry 1.791s/strata-hot 1.750s，一次性）、5 分钟 COLD
  回填（requests=all 拉取 500 条，1.33s，设计内）、Strata 状态翻转
  （1.6–1.8s，环境抖动）；real8912 复现 1703ms ≈ rc_final 1621ms →
  非 RC 回归，是阻塞恰落 30s 窗口。稳态 35s 实验 over200 +0 → 稳态无
  可重复退化。PASS 阈值未动。

### 桌面实机（⑥ · pywebview/WebView2 真实桌面应用）

- A 窗口/托盘/菜单/退出：全 PASS（截图 acceptance\step01-09*.png）；
  B/B2 单实例：Mutex 唤醒+自退 ✓；C 断网恢复：离线→缺口→恢复 ✓；
  D 睡眠模拟：NtSuspendProcess 15s → monotonic 16s>6s 记录 → 恢复 ✓
  （真实系统休眠未实机——进程级挂起等效，标注）；E DPI：100/125/150%
  文字清晰无拉伸（PMv2 重光栅化，1:1 裁片验证）、布局自适应、还原
  DPI/页面/质量干净（怪癖：窗口几何不回基线——WM_DPICHANGED 建议矩形
  直接应用）；F 端口冲突：1.5s 预检 + 明确报错 + _fatal_dialog ✓；
  G 开机启动：Run 键写入/删除/还原 ✓（EXE frozen 模式）；多显示器：
  4 屏实测，竖屏副屏自动移动单列布局、1000×650 最小窗三列完整
  （mm_*.png PrintWindow 捕获）；退出后端口释放/托盘移除/线程退出/
  DB 关闭 ✓（shutdown 日志链）。

### 升级兼容 + 打包（⑦⑧ · 隔离用户目录 + worktree）

- 升级矩阵（LOCALAPPDATA 覆盖隔离，全部不触碰真实用户数据）：
  1.5.0→1.6.0 覆盖升级数据无损（12 项 diff 全可解释：48h 保留清理
  −57/−37/−38、今日 token +494K、seq 单调无回绕、uv 11→11 无迁移重跑）；
  重复升级 ✓；中断安装（3s kill→重跑 exit 0→healthy）✓；恢复备份
  （文件替换：80539→80004 回滚备份点）✓；降级保护（user_version=12 →
  db=incompatible/schema=readonly_compat/只读）✓；写锁（EXCLUSIVE 8s →
  poll 周期 8.08s 等待 → 恢复 healthy）✓；中文+空格路径 ✓；卸载保留
  用户数据（install_150 清零、upgrade_user 5 项全存活）✓；便携版
  1.5.0→1.6.0 覆盖（数据延续 344064B、schema 11）✓；更新检查
  UP_TO_DATE 优雅（GitHub 可达、1.6.0>线上 1.5.0）✓。
- 构建（worktree wt_160 @ dfa2f2d，version.py 临时 1.6.0 不提交；
  无签名私钥隔离子进程环境；--unsigned-development-build
  --require-installer --skip-tests；3 分钟）：
  - release\LlamaMonitor-1.6.0-win-x64.zip 30,866,123 B
    sha256=bf4af3d6c1cd1f0d1f4c5dbad2eef1c28098be44361d563e8c3ca096fadb9726
  - release\LlamaMonitor-Setup-1.6.0-win-x64.exe 24,564,936 B
    sha256=05a024736d9d9a5c76d9ba812d9ce3b989d76c7111a7ae5b96a82f0d65620eeb
  - validate_release：唯一缺项 release-manifest.sig（无签名开发构建预期；
    正式签名验证另行记录，不降低正式更新器要求）。
  - 静态完整性：zip 318 条目、19 static、index.html+6 CSS+双 exe ✓。
- GitHub Actions：62 runs，最近 #62（v1.5.0 Release）success；main
  推送不触发（release.yml 按发布分支/tag 触发，与既往一致）。
- GitHub 无 v1.5.1 tag（核实）→ [1.5.1] 变更并入 [1.6.0]。

### 最终回归（⑩ · 最终代码树 f916fb0）

- unittest discover -v：**Ran 1185 tests, OK (skipped=1), 938.570s**
  （= 基线 1168 + ①9 + ②3 + ④5；reg_final.log 全量逐条）。
- check_backend 8/8 OK；check_frontend 53/53；verify_intervals PASS
  （N=1/N=3）；ui_audit（8912）page-fails 0 / console-errors 0；
  node --check ×5 = 0。

### 九页 UI（⑨）

- shot_final_ui.py（CDP Edge + setDeviceMetricsOverride）：
  artifacts\ui-160-final-ui\ 36 镜（9 页 × 1366×768/1920×1080 ×
  深/浅）横向溢出 0、body 字号 14px 统一 + 2 张概览吞吐 5/60 分钟
  动态镜；WebView2 真实渲染证据 = §⑥ dpi_test\*.png。

### 提交链

c218448（基线）→ 9cf3ddb（①）→ 3dfc6d3（②）→ 2017af2（③）→
0435bb1（④）→ dfa2f2d（⑤诊断）→ f916fb0（⑩文档，HEAD，已推送）---

## 第十二步专项核验（2026-12-21 · 任务书 m24689 · 基线 3659ebe）

### 七节完成情况（全部红→绿闭环）

- **① Token 单位统一 1024**（440d9eb）：formatTokenCount
  （formatters.js，71 调用点）+ desktop.py _format_tokens 同表同语义；
  1K=1024/1M=1048576/1G/1T；floor 边界（1048575→1023.99K，无满载假
  象）；参数量/功率/频率/时间/网络/计费不动；strata_perf 九桶已 1024
  （核验钉扎）。RED：node 1F + python 2F → GREEN 55/55 + 5/5。
- **② 公式核验**（12d5d9f）：_with_derived（logical=prompt+cached+
  output，MTP accepted 不重复计入；compute=prompt+output；mtp=
  accepted/draft，draft=0→None）+ get_summary_aggregates 全表 SUM
  （区间复用率=Σ/Σ：20%≠百分比平均 25% 钉扎）；既有钉扎核对：spec
  示例（79265/2117342/85024/96.25%）/llama 映射/加权接受率/端点
  复用率。
- **③ Strata 跨轮对账**（4dd9016）：daily 累加原始 int(new_prompt or
  0)——旧 max(0,·) 丢弃负修正（场景 B/C 逻辑 7680、应 4608，已复现）；
  telescoping Σ(Δprompt−Δreused)=Δprompt_total−Δreused_total 保证
  顺序/频率无关。13 用例 RED 5F→GREEN；strata 全家 200 OK。
- **④ 上下文窗口核验**（feadb01，无代码改动）：字段语义已正确区分——
  n_ctx_train（训练上限）/max_context=1048576（服务配置，9091 实测）/
  slot n_ctx（单 Slot 实际）/n_prompt_tokens（当前输入）/n_decoded
  （当前已生成）/kv_cache_usage_ratio（KV 占用，Strata 恒 NULL）/
  kv_resident=32768（Resident 容量）/n_tokens_max（历史最大观测，非
  上下文）/n_remain（最大允许输出）；n_predict 未使用。
- **⑤ Slot 字段规范化**（2c624d1）：_slot_field 纯函数（顶层优先 =0
  合法 → next_token 对象/数组扫描 → None）——三应用点（current_
  context/_slots_public/slots 载荷 n_decoded+n_remain）+ 前端 4 读取点
  统一 s.n_decoded/s.n_remain。15 用例 RED 7E+5E→GREEN；
  check_frontend +1 → 54/54。
- **⑥ 百分比/分桶边界**（feadb01）：ctxPercent/ctxLevel 统一纯函数
  （app.js/system.js 内联 pct/85/95 → 单一来源）；check_frontend
  acceptance12-6（3.125%/0→0/钳 100/NA/阈值边界 84.99-85-94.99-95/
  接线）；分桶边界 [lo,hi) 全集钉扎（+2 用例）。
- **⑦ 真实数据对账**（9091 只读观察）：三层一致——写入层 daily Δ ==
  原始层 Δ 精确一致（464078/540/517；公式 1/2 ✓）；state 基线 ==
  totals 精确一致；解析层 live Σ 精确窗口 == 净变化。上游批量 flush
  （~35-70s/条大行+中间全零）+ 窗口边界 artifact（527834≈530827 单行）
  解释解析层窗口差。逐请求 join：B 行 2623/2623+0/60/length 精确一致；
  B 即时快照缺席 = 采集延迟 ≤2s（非 bug）。外部并发流量（74730/73625
  token、复用率 95%+）扰动 live 阶段采样。同 prompt 37s 二次 fire 未
  命中 Strata 缓存（reused=0——Strata 侧策略，非记账问题）。venv stub
  父+真儿子架构确认单写者。详见 docs/METRICS_DEFINITIONS.md §13.5。

### 验证（最终树）

- 全量回归：**Ran 1221 tests, OK (skipped=1), 937.762s**（= 基线 1185
  + ③13 + ⑤15 + ①5 + ②3）。
- check_backend 8/8 OK；check_frontend **56/56**；verify_intervals
  5/5 阶段通过；node --check ×6（app/charts/perf/polling/system/
  formatters）= 0。
- ui_audit（8912）：exit 0，page-fails 0，console-errors 0（68 镜，
  artifacts/ui-160-sec12/）。
- 30 镜：artifacts/ui-160-sec12-tokens/（5 页 × 1366×768/1920×1080/
  390×844 × 深/浅；overflow 0；body 14px）——概览 1M 上下文/
  82.43K/1M 使用率 8.1%、性能页 Slot 1/1 + 当前请求复用 91.97% +
  可用数据 26 分钟等抽检确认。

### 提交链

3659ebe（基线）→ 4dd9016（③）→ 2c624d1（⑤）→ 440d9eb（①）→
12d5d9f（②）→ feadb01（⑥+④ 核验）→（本提交：docs §12 附录 +
METRICS §13 + CHANGELOG 用户节）
---

## 独立复核修复轮（2026-12-21 · 任务书 m25079 · 七节）

### ①② 跨轮对账账本 + 负 TPS/窗口平均（291a971）

- 根因链：4dd9016 删 max(0,·) 后负修正直入 daily_usage → 当天/当小时
  负数（复现：23:59:57 基线→23:59:59 输入+4096→00:00:01 缓存+3072→
  00:00:03 输入+1024：次日 prompt=-2048/reuse=300%）。
- 设计：strata_recon_pending（v12 迁移）双向待匹配账本——借方=正
  new_prompt 净额入账登记（原始时间桶 date/hour + live 行 id +
  provider/server_id）；贷方=负 new_prompt 无借方可配时挂起。每轮
  (provider, server_id) FIFO：正轮消费贷方（净额=新 Prompt−已匹配，
  净额>0 登记借方）；负轮消费借方（修正落回原始桶：daily_usage[date]
  +by_source+live_samples 原行 prompt_delta），超额转贷方挂起。本轮
  入账=净额（负轮恒 0）——visible 桶恒 >=0、逻辑>=计算、复用率
  0-100%。epoch 变化→挂起额冲入 unattributed state
  （strata:recon:unattributed:{sid}）并清空；服务切换按来源隔离；
  账本随 apply_sample 单事务（_apply_recon，回滚安全）。守恒：
  Σdaily.prompt = Σ原始 new_prompt + Σunattributed − Σ挂起贷方。
- ②：stats.tps 负值守卫；prompt_tps=引擎实时速率优先否则 net>0?tps:
  None；_throughput_window_avg 只统计 delta>0 且 seconds 非 None 的
  匹配样本。
- 测试：test_strata_recon_ledger.py 16 用例（RED 7F+8E → GREEN）+
  重写 2 既有（真跨午夜/结算净额）。strata 全家 216 OK。
- 实现期 4 个 bug：get_recon_pending SELECT 缺 provider（KeyError）→
  局部变量；credit append 缺 side 字段（默认 debit）；超额→unattributed
  设计修正为→贷方挂起；测试断言 3 处推导错误。

### ③④⑤⑥ 上下文显示/同 Slot/sanitize/max_tokens（f7e41f9）

- ③ formatCtxPct（floor 2 位；used>=limit→100%；NA 守卫）+ 三处渲染
  接线 + Tooltip 精确整数+剩余 + 概览 70/90→ctxLevel 85/95
  （_ovContextView 纯函数：crit→high/warn→mid/ok→low）。
- ④ _slotMaxSeq：分子分母同 Slot（复现 Slot0 idle 4096+Slot1 active
  1048576/131072 → 128K/1M·12.5%）。
- ⑤ sanitize_slot：数组全元素扫描合并；n_remain 白名单+解析
  （next_token→顶层 n_remain→n_remaining）；真实链路测试（原始
  JSON→sanitize→真实 LlamaRuntimeCollector→build_app→/api/overview
  used=4608 + /api/llama/slots n_remain=1024）。
- ⑥ collector 删 n_tokens_max 回退；METRICS §13.3 三行修正。
- 测试：test_slot_chain_sec12.py 11 用例（RED 4F+2E → GREEN）+
  check_frontend +6（62/62；mountApp 双 vm+全 Proxy 兜底——app.js
  加载期引用 icons.brand/nav.initCompact/api.isLocal/X.register 等
  不可穷举）。
- 验证：v12 迁移真实库（8912/8913 schema 12/12）；check_backend 8/8；
  verify_intervals 5/5；ui_audit 0/0（artifacts/ui-160-sec12-review）；
  30 镜重截（overflow 0/font 14px，artifacts/ui-160-sec12-tokens）。

### ⑦ 收尾

- 全量回归首轮 1248 Ran 7F：5 处 v11 钉扎断言（migration 事件元组/
  user_version×3/fresh 库/迁移事件计数 9→10）+2 桌面线程泄漏（高负载
  偶发，隔离 32/32）。修复后模块级全绿；最终全量复跑
  （_live_test/reg_sec12_final.log）。
- 提交链：c218448（基线）→ 291a971（①②）→ f7e41f9（③④⑤⑥）→
  45168d1（测试同步）→（本提交：docs）。

## 独立复核第二轮（2026-12-21 · 任务书 goal-432c488d · 七节 · 基线 2168d86）

第二次外部独立复核，七节（①②③④⑤⑥⑦），冻结其他功能/页面布局、不扩大
需求。

### ① P0 账本匹配与结算重设计（请求级入账）

全历史 FIFO debit 把今天的缓存修正错扣到昨天的请求（复现场景 B：第一天
+4096 被错改为 1024、第二天新计算 4096/逻辑 7680/复用率 42.86%）。重设计：

- Strata /metrics requests[] 提供可靠请求证据（id/time/finish/prompt_total/
  reused/output_tokens/prompt_read）。requests 键存在=能力开：daily 输入/缓存
  复用/输出改按请求入账（strata_booked_requests v13 去重表，request_key=
  {epoch}:{id|time hash}，INSERT OR IGNORE 幂等），按 local_date(request.time)
  日/时桶（跨午夜归开始日）。
- delta 路径仅留 drafts/seconds（能力开）；能力关（旧 Strata/llama/无 requests
  键）→ 完全走 delta 路径（向后兼容）。
- 账本职责收窄为 live 行修正：正增量仍登记借方（携带原始时间桶 + live_row_id），
  迟到修正 FIFO 消费借方并落回原始桶；超额挂贷方；300s 结算窗口
  （SETTLE_WINDOW），过期借/贷方退出（贷方入 unattributed——它们从未进入任何
  日期桶，恰是 unattr 语义；借方已入账勿补）。
- epoch 切换静默结算（unattributed 不再 += Σ|amount|——正常完成输入不再当
  无法归属）；_recon_seen（内存有界 dict）进程内去重，重置不清。
- 新测试 test_strata_request_booking（10 用例：场景 A/B/72h 隔离/开始时间归桶/
  幂等/缺字段/cancel+disconnect/重置水位/epoch 静默/借方过期/按来源）验证每一
  天/每小时/每个来源/总区间。

### ② P0 reset_statistics 旧账本污染

reset_statistics 未清 strata_recon_pending（复现：重置后再采集概览 prompt=
-2048/复用率 300%）。修复：同事务清 pending + booked + state LIKE
'strata:recon:%'，写 strata:recon:reset_at 水位线；保留原始 Counter baseline
（历史累计不重计）。_apply_recon 不再为原始日行不存在创建负数行（corrections_
daily 开关）。test_reset_statistics_r2（真实 ASGI 复现）+ test_data_management
（reset_at 水位断言）。

### ③ P1 账本无限增长 + 每轮全量扫描

get_recon_pending 每轮全量 SELECT（复现中位：1000 行 1.4ms/10000 行 14ms/
50000 行 137.7ms）。修复：每轮惰性清理过期条目（expires_at<=now）+ booked
记录 48h 保留（_prune_booked）。实测：50000 pending（49000 过期）全扫 44.7ms
→ get_recon_pending 首 call（清理+查询）141.6ms 返回 1000、稳态单轮 3.5ms——
pending 受结算窗口界定，不随历史请求数线性增长。test_strata_ledger_perf_r2
（1 万/5 万/10 万有界 + 过期清理 + 保留期，P95<50ms）。schema v12→v13 迁移
（v12 测试库兼容：expires_at 回填=created_at+300，禁静默改同版本结构）。

### ④ P1 对账后实时缓存/吞吐不同步

复现：输入 4096/prompt_tps=4096 → 缓存修正 3072 → live 行 prompt_delta=1024
但 prompt_tps 仍 4096；get_live_samples(hours=None) 修正前建缓存 → 修正后
DB=1024 缓存=4096。修复：

- _apply_recon 收集 cache_updates（修正行 id）→ 事务提交后
  _sync_live_cache_after_recon 就地更新（_live_all_cache 定向，回滚不执行——
  不提前污染）。
- live_samples 新增 prompt_tps_source 列（engine/delta）：引擎实时上报 TPS 不
  被修正误改，修正轮仅重算 delta 行（(4096−3072)/1.0s=1024）。
- _throughput_window_avg 只计「增量>0 且秒数>0」匹配样本（复现：seconds=0 仍
  进分子致 Prompt 5120/Decode 532 应 1024/32 → 正确）。

test_strata_recon_r2（correction 只改 live/engine 行不动/缓存同步/回滚不污染/
窗口平均 guard）。

### ⑤ P1 上下文显示剩余问题

复现：1048575/1048576 文本 99.99% ✓ 但概览 barWidth=100.0%、性能页 --ctx-pct=
100.00%（文本 floor vs 进度条 toFixed 不一致）。修复：

- formatters.js 新增 ctxPctFloor（数值 floor 到 2 位，仅 used>=limit 返回 100）；
  formatCtxPct/barWidth/--ctx-pct 共用此截断（根因：1048575/1048576=99.9999% →
  floor 99.99，toFixed(1)=100.0/toFixed(2)=100.00）。
- _slotMaxSeq：Prompt/Decoded 同缺→跳过（禁 0/1M·0%）；缺其一→已知部分求和
  （partial 标注）；活跃但全缺→unknown（区别于空闲）；保留同 Slot 分母 +
  85/95 阈值。
- renderCurrentSequence 六态：空闲/未知/真实 0/部分/正常/满载；有效→上限缺失/
  无效（n_ctx<=0）清除上轮进度条/Tooltip/颜色/剩余。
- _ovContextView barWidth=pctText（floor 统一）；_slotContextCell 同缺→NA、
  n_ctx<=0→仅 seq；Slot 表 formatCtxPct + n_ctx>0（禁 0/0）。

check_frontend 新增 4 测试（ctxPctFloor 边界/_slotMaxSeq 六态/renderCurrentSequence
连续渲染验证 textContent/title/style.width/--ctx-pct/hidden/颜色 class/
_ovContextView barWidth）→ 66/66。

### ⑥ 发布目录事故

根 release/ 被误构建覆盖（1.5.0 产物写根目录而非 worktree），1.1.2 两元数据
字段为近似重建（published_at/application_schema）。GitHub v1.1.2 Release（id
397545812，tag v1.1.2，5 资产）仍在。处理：

- 本地 manifest（512B）为重建产物（sig 4f1f6253 孤儿化——manifest 被覆盖但
  sig 未随之，InvalidSignature）；候选重建（GH meta+本地 sha / 无 signing_key_id）
  验签均失败 → 原始本地 manifest 不可恢复。
- 决定 → Option C：从 GitHub 全量恢复 1.1.2 全部 5 文件（唯一自洽态：sig 有效
  key-2026-09 + 校验和匹配 + manifest==files）。下载核对（manifest cb7cda5/542B、
  sig 772af0f、SHA256SUMS 065b49b、ZIP e731c6e5/31402806、EXE 8b2ac8cc/24700809）。
- 旧本地 hash 存档：ZIP 8db343cd…、Setup EXE c794bd42…。
- validate_release.py 1.1.2：§1-§5 全过；仅 §6/§7 报 PE ProductVersion 1.5.0
  （期望 1.1.2）——**§12-R3 节九更正**：:236 §6/§7 实际检查的是
  release_dir/../dist/LlamaMonitor/LlamaMonitor.exe（当前 1.5.0 源码构建的
  dist 主程序，PE=1.5.0 属预期非异常），并非 Setup EXE 自身。四源实测
  （ProductVersion + SHA256 前 16）：dist 主程序=1.5.0（119895f6…）；
  GitHub v1.1.2 Setup EXE（Inno installer，8b2ac8cc…）PE ProductVersion=None
  （Inno Setup 不盖该资源）；ZIP 内 LlamaMonitor.exe=1.1.2 ✓（bbe40fb9…）。
  旧结论"唯 Setup EXE PE=1.5.0 盖章异常"系误attributed——1.5.0 来自 dist
  主程序；v1.1.2 恢复本身无版本异常（§6/§7 的 1.5.0 是 dist 而非发布资产）。
- 教训：内部构建显式确认 worktree/版本/cwd/产物目录（禁再写根目录）。

### ⑦ 最终验收

- 全量回归（pwsh-169f4facc3744b80，_live_test\reg_round2b.log）：Ran 1274 tests
  exit=0 全过（基线 1248+26 新）。
- 前端检查：node --test 66/66；node --check formatters/app/system OK。
- 独立验收（测试全覆盖）：72h 隔离（test_strata_request_booking）/重置
  （test_reset_statistics_r2+test_data_management）/回滚（test_strata_recon_r2+
  ledger write_failure）/缓存一致（test_strata_recon_r2 cache_sync）/10 万模拟
  （test_strata_ledger_perf_r2）/上下文连续渲染（check_frontend §5）/v11→当前
  升级+重复升级+旧版只读（test_schema_v13+test_db_recovery）。
- 9 回归失败修复：版本类（test_database_health:223 元组/test_migration:63+:238
  计数/test_db_recovery×4 → v13/v14）+ reset 类（test_data_management:394
  reset_at）+ 入账类（test_fake_servers:100/test_provider_switch:147 → 能力关
  strip requests 钉 delta 口径）+ node:922（保留 _slotMaxSeq n_decoded 惯用法）。
- 约束：不打 tag/不发布/version.py 1.5.0/无正式私钥/不改正式用户库/不干预
  9091/不清理无关文件/不改远程 Release；提交推送 origin/main。

### 提交链

（基线 2168d86）→ 3f81db3（①②③④⑦ 后端+测试）→ 11c7353（⑤ 前端）→
（本提交：docs）。
