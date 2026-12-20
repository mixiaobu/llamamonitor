# 变更日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。
版本号由 `version.py` 的 `__version__` 单一来源给出（SemVer，无 `v` 前缀）。

> 版本序列说明：Phase 13 采用 **0.13.x** 里程碑系列（安全更新）。0.13.x 与 1.0.0
> 互相视为"不同系列"：安装器降级保护按数值比较（1.0.0 > 0.13.x），从 1.0.0 安装
> 0.13.x 会被识别为降级并拒绝（实测行为，非缺陷）。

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

## [1.5.0] - 2026-12-17

**功能完善、热配置与实时刷新改造**：中央调度器 v2（polling.js 页面级
调度 + backend_scheduler 统一注册表）、统一数据新鲜度（LM.fresh 口径 +
新鲜度徽标 + /api/scheduler/audit 任务审计）、事务化热配置、监测提醒
区块、延迟/能耗趋势图、查询增量化与死代码清理（AUDIT_1.5.0 全量落地）。

### 新增（阶段三：页面级任务治理与统一新鲜度）
- **polling.js v2 页面级调度**：任务注册支持 `pages` 页面白名单与
  `visibleOnly`；离开页面/窗口隐藏时对应任务自动暂停、返回恢复
  （`setPage` 幂等）；新增 `LM.poll.audit()` 运行时快照
  （intervalMs/currentIntervalMs/pageActive/paused/runs/lastRunAt/
  consecutiveFailures 等），`pages` 缺省=全局任务。
- **统一任务注册表 `backend_scheduler.py`**：轮询任务（status/runtime/
  gpuStatus 等）、Strata 组件（hot/cold/telemetry 等）、GPU/系统采集、
  备份检查、更新检查统一注册调度；新增 `GET /api/scheduler/audit`
  （每任务 interval/last_run_at/runs/last_error/staleness 五态）。
- **`DeadlineScheduler.last_run_at`**：每轮记录轮初时间；provider 自跑
  任务（不经注册表 work 包装器）的 staleness/runs 回退读组件自身
  `last_run_at/round_count`，修复 Strata 组件任务恒 `unknown` 问题。
- **统一新鲜度口径 `LM.fresh`**：3x/10x 间隔阈值（fresh/delayed/stale）；
  GPU 卡徽标、系统页、新增用量页 `usageFreshness` 徽标
  （实时/延迟/数据已过期/无数据/状态未知/服务器不可用）同口径；
  `/api/gpu/live` 与 `/api/system/live` 响应附 `freshness` 字段。
- **配置热生效联动**：设置页保存成功后 `LM.app.applyConfigHot()` 重读
  `/api/config`，热应用 `ui.refresh_interval_seconds`（5 个 R 驱动任务）
  与 `collector.poll_interval_seconds`（新鲜度阈值口径），免刷新页面。
- **浏览器审计脚本 `scripts/ui_audit_150.py`**：阶段三契约审计
  （调度器审计 API/新鲜度字段/页面级轮询停续/性能分析筛选保留/
  usageFreshness 徽标），29/29 通过。
- **概览页「监测提醒」区块（阶段四 B1）**：消费 `/api/overview.attention`
  （severity 排序/前 3 条/total_count/remaining/hidden）；无 item 时
  整块隐藏，remaining>0 卡内提示「还有 N 项提醒」，区块头入口
  「查看监测历史 →」。

### 修复（阶段三）
- **perfAuto 页面注册错误**：性能分析自动刷新误注册到「性能」页
  （TPS/MTP 图表页，`performance`），实际性能分析页为 `perf`——
  修正后性能分析页自动刷新生效，且刷新保留筛选/分页/滚动（B4）。
- **新鲜度判定收敛**：GPU 卡徽标与历史页改用 `LM.fresh` 统一阈值
  （原为散落裸 3x 比较，三处口径不一致）。

### 新增（阶段二：事务化热配置）
- **RuntimeConfigManager 事务化热更新**：`PUT /api/config` 改为
  校验→准备→应用→持久化→确认 的事务流程；校验失败或写盘失败时
  整体回滚（内存与磁盘配置均不变，`changed` 为空并附 `error`），
  不再出现"部分字段已生效、部分未写入"的中间态。
- **配置字段三分类响应**：`PUT /api/config` 响应新增 `hot_applied`
  （后端即时生效：采集/遥测/GPU/系统间隔、Strata 连接受控热切换、
  保留期联动）、`frontend_applied`（前端即时生效：ui 刷新间隔、主题、
  默认天数）、`restart_fields`（需重启：web.host/port、database.path、
  logging.*、updates.* 等）与 `restart_required`；设置页保存 Toast
  按分类提示"N 项更改已即时生效 / M 项更改将在重启后生效"。
- **设置页暴露 `perf.retention_days`**（采集器分类，默认 180 天）：
  此前仅能手改 config.json；修改后 perf_requests 保留窗口即时联动
  （热生效，无需重启）。
- **Strata 连接受控热切换**：修改 `llama_server.url` 后采集器不再
  沿用旧连接——按新地址重建客户端并平滑切换（失败保留旧连接）。

### 新增（阶段四：口径显性化与观测补齐）
- **延迟趋势图（B3）**：`/api/strata/latency` 新增 `series=true`——按时间桶
  聚合的分位数时序（`bucket_s=max(15,minutes)` 恒 ~60 点；无样本桶
  count=0 → null，图断线不插 0）；推理性能页新增 TTFT/ITL/E2E 三线
  趋势图（统计卡 + 对数轴）。
- **延迟口径标注（B2）**：llama.cpp 无原生延迟分位数来源——页面显式
  标注「仅 Strata 提供」；ITL 为每请求平均 token 间隔的估计分布
  （非逐 token 采样）。
- **导出 preset 补全（B5）**：daily.csv / gpu_daily.csv 声明
  `preset`（24h/7d/30d/all）与 `start_date`/`end_date`——此前前端恒带
  `preset=` 而端点未声明，被 FastAPI 静默忽略导致按 preset 导出实际
  拿到全量历史。
- **事件类别「其它」可筛选（B7）**：`/api/events` 的 `categories` 补
  「其它」（未知 event_type 兜底桶一直存在于数据与导出 CSV，筛选
  下拉此前缺失）。
- **GPU 每卡 summary（B11）**：`/api/gpu/live` 每 GPU 条目附 `summary`
  （utilization/memory_usage/temperature/power/fan 各 current/avg/max，
  在降采样前原始样本上计算），与 `/api/system/live` 的 summary 对称。
- **配置档案与事件清理（B12）**：perf_config_profiles / perf_config_events
  纳入保留期清理（`perf.retention_days` 联动，此前只清 perf_requests）。
- **MTP 位置图同窗聚合（B6）/ MTP 周月档（B10）/ 多日能耗趋势图（B8）**；
  **空态文案范围感知（B14）**；**Strata live_samples 同名字段口径显性化
  （A3）**：context_max 为静态窗口、kv_cache_usage_ratio 恒 null、
  busy_slots=活跃请求数（METRICS_DEFINITIONS §11.10 对照表）。

### 修复（阶段四）
- **舍入统一 2 位（A4）**：缓存复用率 / 今日用量复用率。
- **未来 end_date 钳制不 400（A5）**：/api/daily、/api/usage-summary、
  历史范围——end>today 钳制到今日（原直接 400）。
- **系统启动即采（A7）**：system_task 注册后立即执行一轮（原首屏
  等一个采集周期）。
- **GPU 传感器归类（A9）**：hardware_sensor_provider 计数补 gpu 类别。
- **数值回显 `_numOr`（A11）**：设置页数值输入 0 不再被 `||` 当作空。
- **网络接口「合计」选项（A6）/ bridge 缺失因果显性化（A8）/
  uptime 兜底（A10）**。
- **app.js IIFE 中断修复**：applyConfigHot 作用域错误曾使整个初始化
  IIFE 中断（LM.app/applyConfigHot/poll/charts 挂载静默缺失）。
- **test_system_api 预填时序**：lifespan 启动即采（A7）后，测试改为
  `__enter__` 后重新预填 FakeClock 样本（_prefill_latest）。

### 新增（阶段五：查询增量化与死代码清理）
- **D1 查询增量化**：/api/summary 单条 SQL 条件聚合
  （`db.get_summary_aggregates`，语义与旧 Python 聚合同源）；/api/daily、
  /api/usage-summary、完整性趋势改 `get_gap_stats_by_day` 一次批量取缺口；
  today-hourly 改 `get_live_samples_day` 单日索引查询（原全窗口取回后
  前端逐行过滤）。
- **D2 GPU 落库节流**：新增 `gpu.history_interval_seconds`（默认 2s，
  设置页可配、热生效）——采样保持高频，落库按间隔累积（能耗梯形积分
  按 (uuid, date) 合并，失败回滚上一状态与 pending）。
- **D3 GZip 压缩中间件**（`minimum_size=1024`）。
- **D4 `/api/perf/stats` 响应缓存**：TTL 5s + `_perf_write_version`
  写入即失效（闭包级缓存，测试间不共享）。
- **A20 更新检查周期化**：启动 5s 一次性检查 → 60s 小步循环
  （check_interval_hours 热改快速生效）。

### 移除（阶段五）
- **A18 `/api/strata/uptime`**：与 `/api/strata/live` 响应冗余
  （uptime 仍由后者提供）。
- **A19 `/api/range-stats`**：无前端/测试消费者，/api/usage-summary
  为其字段超集。
- **A13-A17 死代码清理**：collector `_cold_tasks/_cold_inflight` 声明与
  stop 展开（从未 append）；strata 启动补采任务未跟踪 → 纳入
  `_cold_tasks`；system/gpu collector 死 `run()`；hardware_sensor_provider
  `force` 参数 no-op；app.js `ovKvCache`/`dqOpenGap` 死代码。

### 文档（阶段六：E1-E12 勘误）
- **API.md**：/api/summary 补 month/month_key（E3）、latency `series` 参数
  （B3）、/api/strata/uptime 移除注记（A18）、system/live 与 gpu/live
  「最近 N 小时」更正为 minutes（E12）、补 /api/system/network-interfaces
  （E12）与 gaps.csv/events.csv 条目 + 导出 preset 说明（E8）、「Dashboard
  每 1s 更新」更正为统一 2s 轮询注册表（E1）、GZip/D4 性能注记。
- **PERF_ANALYSIS.md**：无独立 GET meta 端点（E4）、档案无采样次数字段
  （E6）、9 桶边界更正为与 `CTX_BUCKETS` 一致（8K-32K/…/512K-1M/1M+，
  E5）、回填三触发点（启动/重连/300s 周期兜底，E7）。
- **UI_TEST_MATRIX.md**：轮询 v2 现状段（E2，Phase 15 快照标注为历史）。
- **STORAGE_ESTIMATE.md**：E10——5s 轮询快照标注为 Phase 14 时点，
  1.2 起默认 2s 的换算注记。
- **代码注释**：E9（app.js/charts.js 轮询间隔漂移注释 + `|| 5` 回退
  统一为 2）、E11（db.py/gpu_collector.py「默认 5s」过期注释）。
- **README.md**：1.5.0 核心功能条目（监测提醒区块、延迟趋势图、多日能耗
  趋势、中央调度与数据新鲜度）。
- **ARCHITECTURE.md**：1.5.0 同步——BackendScheduler 注册表任务清单
  （start_loop x3 / register_oneshot x2 / add_provider x2）、async 事件循环
  与关闭序列改注册表口径、依赖图补 backend_scheduler/scheduling、数据流
  2s 口径与 GPU 落库节流（D2）、配置流补 RuntimeConfigManager 事务化。
- **DATA_RELIABILITY.md**：新增「新鲜度与任务可观测」节（LM.fresh 口径 +
  /api/scheduler/audit 五态 + provider 回退）；GPU 统计补落库节流（D2）；
  数据文件清单补 perf 三表；导出 preset（B5）与 perf 保留期（B12）条目。
- **UI_TERMINOLOGY.md**：1.5.0 新增术语段——监测提醒区块（含「还有 N 项
  提醒」「查看监测历史 →」）、数据新鲜度六态徽标（LM.fresh 3x/10x 口径）、
  TTFT/ITL/E2E 与延迟趋势图（ITL 估计分布标注）、能耗趋势、设置保存
  Toast 生效分类文案。

### 验证
- 全量 unittest 回归：**986 用例 OK**（1.4.2 基线 907 → 新增 79）。
- `scripts/ui_audit_150.py`（阶段三~六巡检）：**40/40 通过**——调度器
  audit 五态、新鲜度字段、attention 区块三断言（G1-G3）、能耗趋势图
  canvas（H1-H2）、LM.poll 页面分区一致性（I1）、perfAuto 保留筛选
  （D1-D3）、usageFreshness 徽标（E1-E2）、零 console 错误。
- `scripts/ui_audit.py check`：9 页 × 5 视口 + 断点三元组，
  **page-fails 0 / console-errors 0**，与 v1.4.2 基线零回归
  （artifacts/ui-150-phase6/diagnostics/check-report.json）。
- 性能：阶段一基线脚本同口径重测（16 端点 × 15 轮）——
  /api/perf/stats p50 81.5→21.6ms（-73%；D4 短 TTL 缓存 + 写版本号失效，
  证据 artifacts/ui-150-phase6/perf_recheck.json）；
  其余端点耗时差异由 DB 数据量增长主导（运行时长大于基线时点），
  无代码级劣化；GZip 中间件（minimum_size=1024）对 >1KB 响应生效。
- 2 小时稳定性 soak：**PASS**——120×60s 采样全部成功，RSS 112.3→121.0MB
  （增量 +8.7MB，判据 ≤200MB），日志 ERROR 增量 0（判据 ≤50），无连续 ≥2 次
  端点失败，30 分钟检查点 PASS；调度器累计 31854 轮（12 任务：fresh 10 +
  oneshot unknown 2）（证据 artifacts/ui-150-phase6/soak_result.json）。
- 安装版 + 便携版本地验证：SHA256SUMS.txt 双产物 OK；便携版解压即运行——
  /api/status version=1.5.0、Strata 真实连接、UI 200、关闭事件优雅退出；
  安装器 /VERYSILENT exit 0，注册表 DisplayVersion/InstallLocation/Run 键
  正确，单实例 Named Event 优雅关闭全链路 0.7s（uvicorn→collector→SQLite→
  托盘→互斥体）；用户真实 1.4.2 数据库（26.9MB）直启升级无迁移错误，
  19 表 / 18843 live_samples 完好。

## [1.4.2] - 2026-12-16

**性能分析深化：请求级筛选 / 基线对比 / 配置时间线 / 推理质量观测**：
请求历史与统计支持按结束原因、实例、缓存复用筛选；选定档案时报告附
同窗全量基线对比；新增配置变更时间线（含启动/重连后的历史回填）；
新增推理质量观测列（恢复次数 / 重复覆盖率，仅观测不判定正确性）。

### 新增
- **请求级筛选**：`/api/perf/requests`、`/api/perf/requests.csv`、
  `/api/perf/stats` 新增 `finish`（stop/length/aborted）、`instance_id`、
  `reuse`（fresh/reused，按 cached_tokens>0 划分）三个筛选参数；性能页
  请求历史区新增对应筛选控件，CSV 导出与统计同口径遵守。
- **同窗基线对比**：`/api/perf/stats` 在选定 `profile_id` 时额外返回
  `baseline`——同一时间窗、同筛选、不限档案的全量聚合；报告新增
  "基线对比"表（样本数、Decode 均值/中位/P95、首 Token 均值、草稿
  接受率/覆盖率、命中率的 Δ，覆盖率类以 pp 计），并明示基线含当前
  档案自身。
- **配置事件时间线**：新表 `perf_config_events`（server/ts/指纹/档案/
  来源/回填请求数）；采集器在启动、轮询发现指纹变化、重连时记录事件，
  并对历史窗口做一次性回填（`source=backfill`，含当时请求数）；新端点
  `GET /api/perf/config-events`（ts 倒序，limit 1..5000）；性能页新增
  "配置时间线"区（最多 500 条，只记录指纹变化不记录参数内容），报告
  附最近 20 条变更帮助解释跨窗口差异。
- **推理质量观测**：`perf_requests` 新增 `reasoning_recoveries`、
  `reasoning_repeat_coverage` 两列（v11 迁移，旧行保持 NULL 不造 0）；
  请求历史表新增"推理质量"列（次数 / 覆盖率，任一缺失分别显示或
  显示 —）；CSV 同步导出。明示：这是引擎行为观测，不是回答正确性
  判定。
- **草稿覆盖率**：`compute_stats` 的 drafts 块新增 `valid_rows` /
  `invalid_rows` / `coverage`（有效样本/窗口总行数）；对比视图与报告
  新增"草稿覆盖率"行（offered/accepted 缺失或非法的行不计入接受率
  分子分母，但计入覆盖率分母，避免"高接受率+低覆盖"被掩盖）。
- **上下文分桶细化**：4 桶 → 9 桶（0-2K / 2K-8K / 8K-16K / 16K-32K /
  32K-64K / 64K-128K / 128K-256K / 256K-512K / ≥512K），空桶跳过；
  小样本（<32K）首 Token >10s 单独计数（`ttft_outliers_small_ctx`），
  提示此类请求通常不是 prefill 慢。
- **历史回填**：启动与重连后对 `perf.retention_days` 窗口内缺失的请求
  行做一次性回填（周期任务之外的补拉，`_run_perf_backfill`），减少
  监控重启造成的请求历史空洞。
- **测试**：`tests/test_perf.py` 共 64 例（新增 TestStats142 /
  TestPerfDb142 / TestPerfPipeline142 / TestPerfApi142）；
  `tests/test_migration.py` 新增 V10→V11 fixture（旧数据原样保留、
  新列默认 NULL、新表可写可读）与 v11 结构断言。

### 变更
- **数据库 schema v11**：`perf_requests` 加两个推理质量列；新表
  `perf_config_events`。旧库自动迁移，历史数据不变。

## [1.4.1] - 2026-12-16

**性能分析增强：统计口径 / 对比分析 / 报告扩展**（任务书 §4/§5 缺口补齐）：
性能页的统计全部改为服务端对筛选窗口内全量行的聚合（新增
`GET /api/perf/stats`），补齐中位数/P95/样本数、上下文分桶、相关性分析、
异常与稳定性、硬件能效估算与调优参考；自定义时间范围上线。

### 新增
- **`GET /api/perf/stats`**：服务端全量聚合（不受分页影响），返回样本数、
  均值/中位数/P95（线性插值）、加权草稿接受率（Σaccepted/Σoffered）、
  上下文长度分桶（<2K / 2K-8K / 8K-32K / ≥32K，按 prompt_tokens）、
  4 组 Pearson 相关性（接受率 vs Decode、缓存复用 vs Prefill、命中率 vs
  Decode、PCIe vs Decode）、异常计数（结束分布/零输出/零速/首 Token >10s/
  非 stop）、按配置档案分组（含档案名 join）；50000 行防御性截断标志。
- **自定义时间范围**：性能页范围选择新增"自定义"（起止日期，结束日含
  全天；起>止自动对调），请求历史/统计/CSV 导出/报告全部遵守。
- **对比视图性能表**：勾选两档案后除参数差异外，新增性能对比表
  （样本数、Decode 均值/中位/P95、首 Token 均值/P95、排队、加权接受率、
  命中率、输出 Token、缓存复用率 + Δ%），并给出可比性提示（样本 <5、
  模型/引擎版本不同、"相关不等于因果、变量未受控"）。
- **报告扩展**（Markdown 导出同步）：摘要（Token 总量/复用率/加权接受率/
  三项中位与 P95）、按配置性能（含生效窗口与样本数、n<5 提示）、上下文
  分桶表、相关性表（r + 有效样本 + 强弱判读）、异常与稳定性、硬件与能效
  （近 24h GPU 功率/显存 + 输出 Token/kWh 粗估，无功率遥测时明确"不可
  估算"）、调优参考（仅基于当前真实统计的条件性建议，明示相关≠因果、
  未主动发起基准测试）。
- **测试**：`tests/test_perf.py` 新增 13 例（compute_stats 纯函数 10 例 +
  /api/perf/stats 端点 3 例），共 48 例。

### 修复
- `strata_perf._core_block` Token 聚合字段映射（`cached` → `cached_tokens`、
  `output` → `output_tokens`），此前缓存复用率恒为 0。
- `_pearson` 常量侧判定改用精确值集合：浮点噪声会让"常量"输入算出
  ~1e-32 的伪方差并产出误导性的 r=0.0，现在同值输入一律返回 None。

## [1.4.0] - 2026-12-16

**品牌更名 TokenMonitor + 性能分析页**：产品品牌由 LlamaMonitor 更名为
TokenMonitor（自动更新链与既有数据完全兼容）；新增"性能分析"页：配置档案
自动归档、请求级性能历史、双档案参数对比、Markdown 性能报告导出。

### 变更
- **品牌更名**（全部用户可见文本）：应用名、窗口标题、系统托盘、About、
  退出确认弹窗、设置保存提示、事件来源（"TokenMonitor 启动/停止/重启"）、
  PE 文件信息（FileDescription/ProductName=`TokenMonitor`、
  Company=`TokenMonitor Project`）、`--version` 输出、开始菜单快捷方式名、
  README 与文档显示名。
- **兼容性保留**（自动更新/升级链与既有数据不受影响）：安装包文件名
  `LlamaMonitor-Setup-<版本>-win-x64.exe`、Portable ZIP
  `LlamaMonitor-<版本>-win-x64.zip`、应用内可执行 `LlamaMonitor.exe`、
  数据目录 `%LOCALAPPDATA%\LlamaMonitor`、注册表自启动值名 `LlamaMonitor`、
  单实例互斥量、AppId/卸载键 GUID、GitHub 仓库地址、Python 包名
  `llamamonitor`。历史审计报告/发布说明/测试记录中的旧名原文保留。

### 新增
- **性能分析页**（导航新入口；`static/js/perf.js` + `strata_perf.py` +
  `db.py` 两张新表 + `server.py` `/api/perf/*`）：
  - **配置档案**：从 Strata 遥测采样自动归档生效推理参数（采样参数→
    数值规范化→指纹去重），展示采样次数/首次-最近时间/生效窗口；
    档案名称与备注可编辑（`PUT /api/perf/configs/{id}/meta`，仅 loopback）。
  - **请求级性能历史**：每请求 Decode tok/s、首 Token 延迟、排队时间、
    草稿接受率、缓存命中率、输出/新增 Token；按服务器/时间窗（24h/7d/30d/
    全部）/配置档案筛选，分页 JSON + 全量 CSV 导出。
  - **双档案对比**：勾选两份档案对比参数差异（只列两份档案都声明过且值
    不同的键 + 单侧缺失键，中文显示名）。
  - **性能报告**：一键生成 Markdown 报告（配置档案清单 + 按档案分组的
    请求聚合表）并导出 `tokenmonitor-perf-report-<日期>.md`。
- **数据库 schema v10**：`perf_config_profiles`（配置指纹档案）与
  `perf_requests`（请求级长期历史，去重键 server+instance+request）；
  旧库自动迁移，历史数据不变。
- **测试**：`tests/test_perf.py` 35 例（参数提取/规范化/指纹/请求行去重/
  端点筛选/CSV/报告口径）。

## [1.3.10] - 2026-12-16

**字体体系重设计 + 全页面排版精修 + README 精简**：统一字号/字重/行高体系
（token 化，收敛零散硬编码与过度加粗），8 页面 × 9 视口档（含浅色主题）复扫精修；
README 精简为面向用户的一分钟介绍，技术内容迁移 docs 目录。

### 变更
- **字号体系**（`static/css/tokens.css`）：主 token 重排为 micro 11 / caption 12 /
  body 14 / secondary 13 / card 14 / subtitle 16 / title 22 / metric 20 /
  display 26 / hero 30；手机端仅降 title/display/hero（20/24/28），其余档与桌面
  一致——修复"手机字号大于桌面"；未使用整体 CSS zoom/scale。
- **硬编码字号收敛**（layout/components/pages/mobile.css）：34/32/28/18/15/11px
  等零散字号替换为 token；`.section-title`、`.sh-title`、`.hero-num` 字重 700→600，
  减少粗体堆叠让层级更自然。
- **README 精简**（README.md）：仅保留介绍 / 核心功能 / 真实界面截图 / 下载地址 /
  快速使用 / 开发命令 / 文档链接 / 许可；配置、数据可靠性、设置页、Windows 集成
  细节迁移至 `docs/CONFIG_GUIDE.md`、`docs/DATA_RELIABILITY.md`、
  `docs/SETTINGS_GUIDE.md`、`docs/WINDOWS_INTEGRATION.md`；新增 MIT `LICENSE`。

### 修复
- **概览推理状态 1000~1600 视口折行**（`static/css/pages.css`）：6 列单元 150~220px
  下 26px 主指标 + 单位必然断行（实测 1000×650 "143.5 tok/s"、1366×768
  "49.73K / 1.05M" 断两行）；`.ov-inference-grid` 断点 988→1700（<1700 三列），
  `.ov-host-grid`/`.ov-integrity-grid` 988→1240。
- **Strata 请求生命周期事件显示"未知事件"**（`server.py`）：raw event type
  `strata_request_event` 不在 `EVENT_PRESENTATION`，历史页与 CSV 导出中
  first_token/admitted 等事件全部显示"未知事件"；新增按 details.event 的中文
  子标题（请求排队/请求准入/首引擎 Token 生成/请求完成/请求取消/请求错误/
  请求拒绝/请求超时），未知值回退通用标题不崩；`/api/events` 展示层与 CSV
  导出两条路径同步生效。

### 验证
- 截图矩阵 9 视口 × 8 页（深色）+ 2 视口 × 8 页（浅色）共 88 张全页截图：
  无横向溢出、无 console 错误、无未捕获异常（`_live_test/audit1310_shots.py`）。
- 全量 unittest 回归通过（842+ 用例）。

## [1.3.9] - 2026-12-16

**高 DPI 跨屏清晰度 + 第二轮全页面排版审计精修**：修复图表与桌面窗口在
跨不同缩放显示器拖动 / 系统缩放变化后的发糊问题；并对 8 页面 × 7 视口档
（320/375/768/1024/1366/1920/2560）复扫，修复概览主指标溢出单元、窄屏
数值截断与传感器表裁切等六处排版缺陷。

### 修复
- **跨屏/改缩放后图表发糊**（`static/js/charts.js`）：ECharts 的
  `devicePixelRatio` 在 `init` 时固化，`resize()` 不重设 canvas backing
  store；`window.devicePixelRatio` 变化后 canvas 仍按旧 DPR 光栅化。
  新增 `matchMedia("(resolution: Xdppx)")` 监听：变化时 dispose 全部实例、
  按新 DPR re-init 并回放最近一次 `setOption` 快照（`_snapshotWrapper`/
  `_reinitAll`）。因部分环境（CDP 模拟、个别远程桌面路径）不派发 mql
  change 事件，`setOption` 包装内顺带比对 DPR 自愈——最迟下一个轮询周期
  图表恢复清晰（CDP deviceScaleFactor 1→2→1 实测 backing store
  1054→2108→826 同步、回放后图表非空白）。
- **桌面窗口高 DPI 尺寸**（`desktop.py`）：新增 `_set_process_dpi_awareness()`
  （win32 进程 DPI awareness，失败不阻塞启动）与 `_scale_rect_for_dpi()`，
  窗口矩形按实际缩放换算，避免 125%/150% 缩放下窗口物理尺寸错位。
- **概览主指标溢出单元压邻列**（`static/css/pages.css`）：
  `.ov-inference-grid/.ov-host-grid/.ov-integrity-grid .stat-value` 的
  `nowrap+overflow:visible` 在 6 列/3 列网格下 28px 值溢出单元（实测
  stat scrollWidth 208 vs 列宽 127，文字压入邻格）；改为允许换行 +
  `overflow-wrap: anywhere`。
- **mid/small 档数值窄列截断**（`static/css/components.css`）：上下文串/
  速率串（"6.74K / 1.05M" 需 191px vs 127-189px 列宽）nowrap+ellipsis
  裁切数字；`.stat-value.mid/.small` 允许换行（宽列下仍单行）。
- **概览模型行省略号截断**（`static/css/pages.css`）：`.status-strip .ss-model`
  nowrap→normal + `overflow-wrap: anywhere`（无 title 兜底不得静默截断模型名）。
- **系统页 320 盘符标签截断 + 传感器表裁切**（`static/css/pages.css`）：
  `.disk-cap-label` 由 ellipsis 改换行（盘符+文件系统本就短，换行信息量更大）；
  `.sensor-list` 加 `overflow-x: auto`（硬件传感器表 min-content 269px > 320
  容器 258px，表不可压改容器内横滚）。
- **节头标题/操作区挤压**（`static/css/layout.css`）：`.section-header .sh-title`
  加 min-width:0 + ellipsis、`.sh-actions` 加 flex-shrink:0，窄视口下标题
  省略号让位而非撑破节头。

### 测试
- `tests/test_desktop.py` 新增 `TestDpiAwareness` 4 用例（rect 换算保位置、
  四舍五入、下限 1px、awareness 仅 win32 返回 bool）；全量 314 用例通过。

## [1.3.8] - 2026-12-09

**全页面 UI 审计（8 页面 × 7 视口档）精修**：概览/用量/性能/系统/显卡/历史/设置/关于
逐页扫描 1920×1080、2560×1440、1366×768、1000×650、768×1024、390×844、320×568
七档（含深/浅主题与 Console 零错误复验），修复四处横向溢出/裁切与一处
ResizeObserver 同帧重入报错。

### 修复
- **设置页 ≤1366 横向溢出**（`static/css/layout.css`）：1000×650 等视口下设置栏
  两侧各外溢 8px 的根因——`.content-inner` 内边距在 ≤1366 档已收窄为
  `--page-pad-narrow`（24px），但设置栏全宽背景仍按 `margin: 0 calc(-1 * var(--page-pad))`
  （32px）负边距外扩；现 ≤1366 档同步覆写 `--page-pad` 为窄值（与 ≤760 档同模式）。
- **性能页 320 横向溢出**（`static/css/mobile.css`）：后端硬件卡
  `.section-header .sh-actions`（范围分段 + 副标题）min-content 超出容器；
  ≤400 档允许换行并右对齐。
- **系统页 320 值裁切**（`static/css/mobile.css`）：≤360 档中等值列表追加
  `.sys-overview-grid .stat-value.mid`，"1 天 22 小时"等长值换行而非省略号截断。
- **用量页 ≤400 范围分段裁切**（`static/css/mobile.css`）：页头范围分段与自定义
  按钮压缩 padding/字号使 5 段 + 自定义在 390 单行放下；≤360 档整行换行、
  自定义按钮第二行右对齐。
- **ResizeObserver 同帧重入**（`static/js/navigation.js`）：`apply()` 切换 `.compact`
  再次改变 `.app` 尺寸，同帧二次 RO 投递触发未捕获的 "ResizeObserver loop
  completed with undelivered notifications"；rAF 去抖断开同帧重入（根因修复，非吞错）。

## [1.3.7] - 2026-12-08

**移动端视觉审计修复 + 数据口径加固**：针对 390×844 / 1280×900 双档视觉复测发现的
悬空样式、单位与截断问题逐项修复；同时修复三处数据口径缺陷（弱 busy 信号误判活动、
监测开始前日期伪造 100% 覆盖、GPU 断档重复计行）。

### 修复
- **S1 弱 busy 信号防抖降级**（`strata_telemetry.py`）：唯一活动信号为 WARM 的
  `status.busy`、而 HOT 遥测 `work.active==0`、无排队且新鲜 metrics 不显示
  reading/generating/running 时，连续 3 轮确认后降级 idle（`secondary` 置信、
  source=`strata.idle_evidence_override`）；确认前保持上一轮活动态作过渡（防抖），
  强信号一旦出现计数立即清零。修复引擎空闲时 UI 长期显示"活动"的误判。
- **S2 实时 TPS 强佐证门控**（`server.py` `_strata_realtime_tps`）：弱 busy/unknown
  活动态不再冒充当前引擎速率（返回 null）；仅 `strata.telemetry`/`strata.metrics`
  或 `authoritative` 置信的活动态才发布速率。
- **S3 非活跃态不显示引擎原始 phase**（`static/js/app.js`）：实时页状态徽标在
  非活跃态显示规范化中文标签，不再泄漏引擎内部 phase 字符串。
- **S4 上下文上限回退链**（`static/js/app.js`）：runtime 缺失 context 时回退到
  Strata `/v1/status` 的 `model.context_window`，性能页不再空白。
- **S5 Strata 硬件网格悬空类**（`static/css/pages.css`）：`.strata-hw-grid` 此前
  无任何 CSS 定义；补 4 列/移动端 2 列栅格 + 长值换行（显存/内存对显示为
  "31.7 / 32.0 GiB" 去重单位）。
- **S6 GPU 断档重复行去重**（`gpu_collector.py` + `db.py` 迁移 v8→v9）：多 GPU 同轮
  断档此前每卡各写一行同时间戳重复 gap（gap_count 被 GPU 数倍乘）；现按时间窗重叠
  去重每轮只记一行；迁移删除历史完全重复行并记 monitor_events。
- **S7 监测前日期不伪造覆盖率**（`server.py` + `db.py` `has_daily_date`）：趋势/区间
  统计对无 `daily_usage` 行的历史自然日不再按 24h 估算窗口（此前显示伪 100% 覆盖）；
  与用量页"未开始监测"同口径返回 null。`/api/data/quality`、`/api/history/trend`、
  `/api/range-stats`、CSV 导出同口径。
- **P3 视觉精修**：推理 TPS 单位统一 `tok/s`（概览 idle 态原为 `t/s`）；TPS/PCIe 趋势
  图 Y 轴整数千分位（`3,000` 而非 `3000.0`）；PCIe RX/TX ≥1000 MB/s 加千分位；
  `fan_percent` 标签改"风扇占空比"（% 占空比非 RPM）；CPU 名/推测解码串截断时悬停
  title 可见全文；移动端页头分段控件与"自定义"按钮保持同排（分段可收缩内部横滚）。

### 测试
- `tests/test_strata_telemetry.py`：S1 防抖降级与强信号清零单测。
- `tests/test_migration.py`：v8→v9 gap 去重迁移单测。
- `tests/test_data_quality.py`：S7 `has_daily_date` 单测 + 趋势/日接口伪覆盖回归。

## [1.3.6] - 2026-12-08

**Strata Native Telemetry 监控升级**：接入 `/v1/telemetry`（Schema 1），修复实时数据延迟、
活动状态误判、Token 统计口径与多接口数据不一致问题。针对 Strata Engine 0.1.77 真实采样
（V100-PCIE-32GB，1M 上下文，int8 KV，MTP 投机解码）开发，保留 llama.cpp 全部既有功能。

### 新增
- **Native Telemetry 采集（HOT A，独立 1s deadline 调度）**：新模块 `strata_telemetry.py`
  实现严格递归白名单解析（schema_version=1，未知字段丢弃不报错；`topology/devices/ram/
  recent/quality/activity` 全部可选）。与 HOT B（`/metrics`）完全独立：独立超时、独立错误
  状态、独立 Last Good Snapshot、Single Flight、互不阻塞、各自新鲜即各自发布。
- **统一活动状态机**：`unknown / unloaded / loading / idle / queued / reading / generating /
  active_unknown_phase / draining` 九态；服务生命周期与请求活动分别表示。判定信号：
  `telemetry.work.active>0`、`metrics.live.state∈{reading,generating}`、`live.running>0`
  （字段存在时）、`status.busy==true`——任一新鲜信号成立即为活动；只有新鲜明确空闲数据
  才确认 idle；信号冲突时保留 `active_unknown_phase` 过渡态等待下一采样。所有页面消费同一
  规范化 activity，禁止各自实现 busy 判断。
- **三种实时速率分离**：A 当前引擎生成速率（`telemetry.rates.answer_tok_s`，窗口
  `answer_window_s`=2s，UI 标注引擎窗口口径；备用 `metrics.live.tok_s`）；B 当前请求平均
  速率（`metrics.live.tok_s_mean`，不被已完成请求覆盖）；C 服务整体实时输出吞吐
  （`telemetry.rates.output_tokens_server_counter` 差分：同 instance.id、counter 有限非负
  不下降、Δt∈(0,30s]、首采样不计算、重启清 Baseline、采样失败形成图表缺口）。
- **请求生命周期追踪**：`telemetry.activity.events[]`（seq 单调），以 `instance.id+seq`
  去重、`instance.id+request.id` 关联；计算排队时间、准入时间、首引擎 Token 耗时、完成
  时间与结果（finished.outcome）。检测 seq 缺口标记历史不完整（官方保留 128 条、每次
  返回最新 32 条），不补造遗漏事件；已处理事件不重复入库。
- **最近请求增强**（`metrics.requests[]` 稳定 `request.id`）：首引擎 Token 耗时、Prompt
  Read、缓存复用率（当前请求口径 = reused/prompt_tokens，非生命周期累计）、RAM/File
  Expert Blobs、File Read MiB、MTP 接受率（drafts_accepted/drafts_offered）、Expert VRAM
  Hit Rate、PCIe Expert Share。完成时间优先 `finished.at` 事件，无事件时 `time+duration_s`
  作明确标记的估计值（time 是请求开始附近时间，不是完成时间）。
- **Expert/引擎信息扩展**：专家缓存槽位（expert_slots/experts 比例，标注为配置槽位而非
  实时命中率）、专家总量、专家缓存容量（expert_cache_mib）、Drafting 类型（mtp 明确显示
  MTP，其它动态适配）、Prefill Cap/Stages、Engine Generation。
- **会话缓存扩展**：拒绝次数（refused_total）、拒绝原因（安全字符串/枚举白名单）、Disk
  Conversation Cache（未开启时隐藏详情不显示零值大卡片）、磁盘缓存数量/容量、读写次数。
  budget_mib 标注为预算而非已用 RAM。
- **Native GPU Telemetry**：`devices[]`（显存 Bytes、Util 百分数、温度 ℃、功耗 W、PCIe
  gen/width 及最大值）；`topology.selected_devices` 标注为配置选中物理设备编号（非请求级
  GPU 计算占比，GPU Index 不与本机其它采集接口未经匹配直接关联）；`metrics.hardware`
  继续提供 PCIe RX/TX 实际吞吐、CPU、磁盘读写（Telemetry devices[] 无 PCIe 吞吐时不删除
  Metrics 硬件采集）。
- **批处理/流水线遥测可选解析**：`quality.batch_window_rows/stage_in_flight/per_device/
  placement` 与 batch/stage 字段全部按可选解析；unavailable 时不显示空白大卡片；batch
  sample 超过 5s 不作实时值；Stage In-flight 标注为主机侧阶段时间比例（≠GPU Kernel
  Utilization）。
- **采集诊断（§33）**：每端点独立 last_attempt/last_success/last_valid_sample/
  consecutive_failures/http_status/duration_ms/error_type/capability/skipped_polls/
  actual poll interval；仅在错误状态变化、恢复、超时、严重延迟时记日志（正常不每秒刷）。
- **故障隔离升级**：404→旧版兼容回退（legacy /metrics 路径继续可用）；401/403→鉴权失败
  不自动降级绕过；Schema 不兼容明确报告不猜测；Timeout/500 为暂时失败按 15s 节奏重试
  不永久判死（`endpoint_state.py` 新增 CAPABILITY_ERRORS 与可重试分类）。Telemetry 失败
  Metrics 正常时继续显示推理状态，反之显示 Activity+Native Rate，双失败保留最后成功数据
  并显示延迟，超 TTL 显示状态未知/监控断开（绝不显示空闲）。
- **服务重启识别**：`instance.id` 改变=HTTP 服务实例改变（清请求关联/速率 Baseline/事件
  游标/不兼容瞬时态，历史库不清空）；`engine.gen` 改变=引擎重载；`totals.since` 改变=
  统计周期变化；分别处理。Counter Reset 安全。
- **数据新鲜度**：区分 server_sampled_at（远端 Unix 秒，不假定时钟同步）与 local
  monotonic receipt age（本地 Age 优先）；一次失败不刷新 last_success；读缓存不刷新
  sample_timestamp；旧响应不覆盖新响应；异步结果绑定 Provider Generation/Server
  Identity，Provider 切换后丢弃迟到返回。
- **真实 Fixture 测试集**：`tests/fixtures/strata_v0177/`（用户脱敏采样包：Idle / Prefill /
  Decode×5 序列，81 次请求全 200）；`tests/test_strata_telemetry.py` 61 项测试覆盖 §34
  全部 26 个重点（active=1 但 slots=[]、live 缺 running/outside_slots 不判空闲、Prefill
  prompt_read 连续不变不判空闲、Decode Counter 增长而 completed totals 不变、Request ID/
  Event Seq 去重、事件缺口、服务重启、Counter Reset、缓存复用、Null vs 0、404/401/403/
  超时、SQLite 暂不可写、单字段异常、迟到响应、Provider 切换、旧版回归、llama.cpp 回归、
  单端点延迟 3-5s 另一端点仍 1s 节奏、单错误不退出采集任务）。

### 修复
- **活动误判（§8 根因）**：旧 Parser 将缺失的 `live.running`/`outside_slots` 转 0 再判
  "无活动"——新版 Strata 单请求模式不返回这些字段，status 暂时不可用时 busy 错误变
  false。现在缺失字段保持 None（不转 0），判定只依据存在的信号+新鲜度。
- **推理中吞吐曲线为空（§10 根因）**：旧实时 TPS 只依赖 completed totals delta，而
  `metrics.totals.output_tokens` 在 Decode 全程不变（1427 恒定）、真实增长的是
  `output_tokens_server_counter`（1962→2486）。实时曲线数据源改为 Native Counter 差分，
  与历史 Token 用量（completed totals）解耦；活动显示、实时曲线、历史用量三者独立。
- **确认空闲时陈旧样本不再制造吞吐（§31）**：`/api/overview` 与 `/api/status` 在统一
  activity 判定为"新鲜明确空闲"（`active=false`，authoritative）时不再用 live_samples
  历史 TPS 窗口兜底（活动/未知/降级状态保留 1.3.5 兜底语义），避免请求结束后的空闲期
  把陈旧正样本喂回 TPS 曲线形成虚假吞吐。
- **Token 用量不重复记账（§11）**：daily_usage 继续只累计 completed totals 增量；实时
  Counter 仅用于实时吞吐，不与 completed 增量同时入账；进行中请求用量预览独立展示。
- **Prefill 真实进度（§12）**：`prompt_read/prompt_total` 直接展示（43451/70040=62.04%）；
  prompt_read 连续多秒不变但 elapsed_s 更新时不判空闲、不插值伪造进度；
  `prefill_tok_s_mean` 标注为报告平均速度非瞬时计算；缓存复用场景区分逻辑 Prompt 总量与
  实际新处理 Token。
- **多接口速度不平均（§14）**：`status.tokens_per_s`（88.2）与 `metrics.live.tok_s`
  （94.5）、`telemetry.rates.answer_tok_s`（103.4）因采样时刻不同而不一致——禁止简单
  平均，按来源优先级分别标注展示。tail/tool/正文/Thinking 文本剥离，只允许安全字段入内存。
- **legacy /slots 补充（§15）**：Telemetry `work.slots=[]` 时用 `/slots` 补充基础 Slot
  监控并标注 legacy 来源；不与 request ID 强行绑定；空闲 Slot 保留的上一请求上下文不计为
  正在处理 Token。
- **HTTP 防护（§29）**：持久化 httpx.AsyncClient（keep-alive、有界连接池、单接口超时、
  整体 deadline、流式读取限 2MiB 上限、拒绝非有限数值、验证 JSON 根结构、禁止无限重试、
  不自动跟随不安全重定向、loopback 不走本机代理）；数量边界 devices≤16/slots≤64/
  active requests≤50/recent≤50/events≤32/stages≤16；API Key 不进日志与浏览器响应。
- **数据库与实时 UI 解耦（§28）**：HOT PATH 不再执行同步数据库读取/事件写入/GapTracker
  持久化/历史聚合；经受管理单写入队列落库；写库失败不影响实时监控、不推进已持久化
  Baseline、下一有效样本恢复、不重复累计、保留数据质量状态。
- **Prometheus 兼容（§22）**：0.1.77 实际只有 `vllm:time_to_first_token_seconds`/
  `inter_token_latency_seconds`/`e2e_request_latency_seconds` 三个 Histogram——不假设其它
  必然存在；TTFT/ITL/E2E 按 Bucket Delta 算窗口 P50/P95；ITL 标注为请求平均 Token 间隔
  估计分布；缺失指标不显示为 0；Prometheus 独立低频（15s+）采集不阻塞 HOT 路径。

### 兼容性
- 旧版 Strata（无 `/v1/telemetry`，404）自动回退 legacy 路径，监控能力保留。
- llama.cpp 采集路径零改动（回归测试覆盖）。
- 历史数据库不清空、不迁移破坏；旧 API 契约兼容（`/api/realtime`、`/api/strata/live`、
  `/api/status`、`/api/runtime` 只增字段不改语义），所有实时 GET `Cache-Control: no-store`。

## [1.3.5] - 2026-10-17

**逐端点采集审计后的 Strata 实时口径补全**：性能页顶部摘要与 /api/realtime 的 TPS 阶段路由。

### 修复
- **性能页顶部摘要 TPS 恒 `--`（Strata 活跃生成中）**：审计发现
  `/api/status` 的 `prompt_tps`/`decode_tps` 仍读 SQLite 2s 窗口样本
  （thinking 阶段 delta=0 返回 null）——这是 1.3.4 修总览页后同根因的
  残留消费点（性能页顶部「Prompt TPS / Decode TPS」摘要）。安装版实测：
  Strata 活跃生成 35.6 tok/s 时该字段仍为 null。现在 Strata 走实时
  `live.tok_s` 阶段路由（与总览页同口径），DB 窗口值仅作 /metrics
  不可用时兜底；llama.cpp 不变。
- **/api/realtime Strata 实时 TPS 阶段路由（契约一致性）**：此前
  `current_decode_tps` 恒等于原始 `live.tok_s`（reading 阶段若报 tok_s
  会被误标为 decode），`current_prompt_tps` 恒 null。现在按活动状态
  路由：reading（Prompt 处理）-> prompt；generating/thinking -> decode；
  无活动 -> 双 None（0-vs-null）。当前 Strata 0.1.43.1 在 reading 阶段
  `tok_s=null`（无实时 Prefill 口径，为服务端限制），行为不变；未来版本
  若在 reading 报 tok_s 会自动路由到 prompt。性能页「当前 tok/s」同步
  改为按阶段取路由后的值。

### 审计记录（逐项核对，均实测通过）
- /api/realtime：activity 200ms 新鲜、0 错误、authoritative；
  requests/slots/tokens 与 Strata 原始 /metrics 字段级一致
- /api/overview（1.3.4 修复生效）：生成中 decode 实时值 + 当前上下文
  实时占用 + MTP 接受率
- /api/strata/live、/api/strata/latency（TTFT/ITL/E2E 分位数）、
  /api/strata/hardware-trend、/api/throughput（加权窗口平均）、
  /api/summary（今日用量）：数据完整
- DB WARM 落库节奏：最近 359 个样本间隔 1–4s，无缺口
- llama.cpp 路径：/slots 逐 Slot delta 口径不受影响（测试覆盖）

### 验证
- 新增 2 个自动化测试（realtime TPS 阶段路由三态 / /api/status 实时值）；
  全量自动化测试通过。

## [1.3.4] - 2026-10-17

**总览页推理状态实时口径修复（Strata）**：TPS 实时值 + 连续 5 次零值滞后 + Strata 当前上下文。

### 修复
- **Strata TPS 显示 0/「当前无对应推理活动」（thinking 阶段误判）**：
  总览页 TPS 此前只读 SQLite 最新 WARM 窗口样本（2s delta）。Strata 模型在
  thinking（深度思考）阶段 output counter 暂停增长，窗口 delta=0 → UI 闪
  「0 t/s 无活动」，而 Strata /metrics 是 1s 实时更新、服务端实测 tok_s 一直
  有效。现在总览页 Strata TPS 优先取 `live.tok_s` 实时值（按活动状态路由：
  `reading`→Prompt TPS；`generating/thinking`→Decode TPS），DB 窗口值仅兜底；
  llama.cpp 保持 DB 窗口口径不变。
- **TPS 连续 5 次零值滞后（与 5 次失败离线容忍同哲学）**：TPS 掉到
  0/缺失时不再立即翻「0 t/s 当前无对应推理活动」——连续 5 轮观测才切换，
  期间保持最近一次活跃值；正值出现立即恢复。单点抖动/短暂空窗不再闪 0。
- **Strata 当前上下文恒显 `--`**：总览页「当前上下文」此前只认 llama.cpp
  runtime slots（Strata 下 runtime=None）。现在 Strata 显示实时上下文占用
  `prompt_tokens + generated / 上下文窗口`（如 148.0K / 256.0K + 使用率），
  无进度值时退化为 busy/total Slot 显示。

### 验证
- 新增 3 个自动化测试（thinking 阶段实时 decode TPS / 5 次零值滞后序列 /
  Strata 当前上下文占用）；全量自动化测试通过（见交付记录）。

## [1.3.3] - 2026-10-17

**实时监控链路重构 + Strata/llama.cpp 采集准确性修复 + 单点接口异常故障隔离**。

### 新增
- **`GET /api/realtime` 前端实时主入口**：一次调用返回驱动性能页"当前状态"
  区块所需的全部高频数据——activity（active/state/phase/source/confidence）、
  throughput（实时 vs 平均 decode/prompt TPS）、requests（processing/waiting/
  queued）、slots（active/total）、tokens（prompt/generated/max_tokens）、
  freshness（sample_timestamp/age_ms/source）、errors（不可用端点）、
  diagnostics（HOT 循环间隔/耗时/超期 + 各端点健康）。
  **严格 0-vs-null**：不支持/缺失字段一律 `null`，绝不假 0。
  `Cache-Control: no-store`（前端 GET 亦带 `cache: "no-store"`）。
- **分层采集（HOT 1s / WARM 2s / COLD 低频）**：
  - HOT 1s（`DeadlineScheduler` monotonic deadline 锚定：不漂移、不重叠、
    卡住不无限追赶、单轮超期检测）：strata = `/metrics`；
    llama.cpp = `/metrics` 与 `/slots` **并行**抓取（各自独立 1.5s 超时与
    端点健康记录，慢 `/slots` 绝不阻塞 `/metrics`，反之亦然）；
  - WARM 2s：DB 落库（HOT 预校验通过的 pending 样本，**绝不重放旧样本**）
    + strata `/status`(5s) `/slots`(10s) `/health`(10s) 节流轮询；
  - COLD：strata histogram(15s) / v1status(300s) / metadata(600s) 独立
    single-flight 后台任务；llama.cpp 的 /health /props /models /lora /
    router /SSE 由 runtime collector 独立子任务承担（/slots 提升为 1s 镜像
    主采集器数据，避免重复后端请求）。
- **实时 TPS（llama.cpp，/slots 计数器 delta）**：decode = Δn_decoded/Δt、
  prompt = Δn_prompt_tokens_processed/Δt（monotonic 间隔）；slot id 或
  id_task 变化 -> 重设基线（不跨任务混算）；计数器倒退只重设基线（绝不产
  负 TPS）；首轮/任务刚开始 = `null`（UI 显示 `--`，绝不假 0）；多 slot
  同时活动按 slot 求和。服务端重启（连续 >=5 轮离线）清零基线。
- **每端点健康状态**（`EndpointState`/`EndpointRegistry`）：每端点独立
  `{available, last_success, last_attempt, age_ms, consecutive_failures,
  last_error}`；一个端点失败绝不影响其它端点与实时链路。
  错误分类：404/501→unsupported、401→authentication_error、
  429→rate_limited、5xx→temporarily_unavailable、timeout、unreachable、
  invalid_response。能力型错误（unsupported/auth/rate_limited）按 15s
  恢复探测节流（不 1s 狂刷已知 404 的端点）；瞬时故障保持正常节奏快速恢复。
- **新鲜度四态 badge**（性能页 Page Header）：实时（<=2s）/ 轻微延迟
  （2~10s）/ 数据延迟（10~30s）/ 状态未知（>30s 或尚无数据）——数据缺失
  绝不显示成"空闲"。`live_last_update` 只随 HOT PATH 成功推进
  （COLD 任务卡住不影响它）。
- **竞态防护**：`sequence`（单调样本序号）+ `freshness.sample_timestamp`；
  前端迟到旧响应（时间戳更旧或同时间戳序号更小）不覆盖新数据。

### 修复
- **Strata 活动判定（§4/§5）**：活动权威来源改为 `/metrics.live`
  （state=reading/generating 或 running>0 或 outside_slots>0）->
  `/status.busy` 次级 -> 明确 idle 才 idle；**`/slots[].is_processing`
  绝不参与活动判定**（它只负责 Slot 信息/数量/辅助诊断）。
  `generated==0`（phase "reading the prompt"）= **Prompt 处理中（活动）**，
  不再误判为空闲。
- **llama.cpp 活动判定（§6）**：`requests_processing>0` 或
  任一 slot `is_processing==true` -> 活动；仅当两者皆 0 才 idle；
  `requests_deferred>0` = 排队中。**绝不用 predicted/prompt_tokens_seconds
  == 0 判忙闲**。
- **stale 不翻 idle**：任一数据源失败轮保留上一轮 activity（标注
  `stale:` 前缀 + confidence=stale）——metrics 超时不会把"生成中"显示成
  "空闲"（§15/§29/§30）。
- **单点接口异常不再拖慢/中断整个采集**：per-endpoint 超时
  （HOT 1.5s / WARM 3s / COLD 5s）+ 故障隔离 + single-flight COLD 任务——
  prometheus 慢 3s 不影响 1s 实时链路；任何端点 404/5xx/timeout 只局部化
  （记日志于状态变化时，不逐轮刷屏）。
- **采集循环健壮性（GAP-006 语义保持）**：HOT/WARM/COLD 单轮异常只记日志
  继续下一轮；每轮仍有输出（最近快照兜底）；run 被 cancel 时同步停止后台
  任务（不泄漏）。
- **`/api/status` `/api/runtime` `/api/llama/slots` `/api/strata/live`
  `/api/realtime` 统一 `Cache-Control: no-store`**（1s 轮询数据绝不允许被
  浏览器缓存导致"实时"停更）。

### 变更
- 性能页"当前状态"区块改由**单一 1s 实时任务**驱动（`/api/realtime`，
  前台 1s / 2s 超时）：Strata G 段当前值（阶段/实时速度/平均速度/Prompt
  速度/处理中/等待/进度）与 llama.cpp 运行时状态「活跃/总 Slot」。
  会话缓存/最近请求/硬件/运行时长等低频段仍由原任务驱动（无重复 DOM 写入）。
- Strata `/slots` 从每轮 2s 降为 10s 节奏（Slot 数量/明细不是 1s 实时数据；
  活动判定不依赖它）。

## [1.3.2] - 2026-10-17

**Strata 延迟直方图 + PCIe 实时/趋势 + 引擎详情；llama.cpp Router 多实例只读监控 + SSE 事件流 + LoRA；数据准确性与隐私加固**。

### 新增
- **Strata 延迟分布（TTFT / ITL / E2E 的 P50/P95）**：从 vLLM 延迟
  histogram（`/metrics?format=prometheus` 的 `_bucket/_sum/_count` 分桶）
  每 15 秒采样 bucket delta 落库（新增 `latency_histogram` 表），按窗口
  聚合后用经典 histogram_quantile（桶边界线性插值）估计 P50/P95；
  Counter 重置（服务重启）自动按新周期重建基线，不产生负 delta；
  无样本窗口显示 `--`（不是 0ms）。ITL 是**逐请求平均 token 间隙**的
  估计分布（`decode_s/(output-1)`），UI 明确标注"估计"。
  性能页新增「延迟分布」段（15 分钟/1 小时/6 小时范围切换）。
- **Strata PCIe 实时 + 吞吐趋势**：后端硬件段新增 PCIe RX/TX 实时带宽
  与 PCIe 链路代际/宽度（实际/最大）；新增 PCIe 吞吐趋势图
  （`/api/strata/hardware-trend`，每 15 秒采样落库到新增 `strata_hardware`
  表，实时保留窗口内）。
- **Strata 引擎与资源详情**：新增「引擎与资源详情」段（Expert Slots /
  KV 驻留 / Batch Slots 与组 / 推测解码方式与 MTP 深度 / Pool Workers /
  VRAM 空闲 / Arena / PCIe 占用比，来自 `/metrics` engine 块白名单）。
- **Strata 引擎运行时长 + 并发**：实时推理状态段新增引擎 uptime 与
  服务中/已请求并发（`/v1/status`，5 分钟低频，服务重启后从 0 重新计）。
- **Strata 最近请求增强**：请求表新增 Prefill 速度、Expert VRAM 命中率、
  PCIe 份额（均为每请求原始值，不做跨请求加权平均）；新增「查看更多」
  按钮（按需触发 `/metrics?requests=all`，30 秒内存缓存 + 上限 200 条）。
- **Strata 会话缓存完整块**：会话缓存段扩展为完整块（缓存预算 MiB /
  缓存 Slot 与 parked / 当前占用 / Park·Restore 次数 / 驱逐次数 /
  最后事件及时间 / 复用 Token / 缓存请求）。
- **llama.cpp Router 多实例只读监控**：检测到 llama-server 运行在
  Router 模式（`/models` 返回带 status 的对象列表）时，只读监控第一个
  已加载实例——`/metrics`、`/props`、`/v1/models` 均带
  `model=<id>&autoload=false`，绝不触发模型加载/卸载/重载；加载实例
  变化时自动切换。性能页新增「Router 实例」段（实例列表 + 状态 +
  阶段进度；basename only，不含完整路径）。
- **llama.cpp Router SSE 事件流**：受管单连接订阅 `/models/sse`
  （指数退避重连 1s→30s、事件按 `(event,model,status,stage)` 去重、
  有界缓冲 100 条）；性能页展示连接状态与最近事件（阶段进度为
  **阶段内** 0~1，不是整模型百分比）。
- **llama.cpp LoRA 适配器只读**：新增「LoRA 适配器」段
  （`/lora-adapters`，只读 GET，basename + scale，绝不 POST 触发加载）。
- **llama.cpp 训练上下文 vs 运行时上下文**：「模型与运行环境」新增
  训练上下文（`n_ctx_train`），与运行时上下文（`n_ctx`）并列展示。

### 修复
- **llama.cpp `is_sleeping` 字段名**：此前读取错误字段名，休眠状态
  无法识别；现按官方字段名解析，Server State 新增 `sleeping`（休眠中）。
- **llama.cpp Health 503 "Loading model"**：此前被当成"不可达"，
  现正确识别为 `loading`（模型加载中）而非 offline。
- **llama.cpp Server State 扩展**：新增 `auth_error`（401 鉴权失败）
  与 `degraded`（4xx/5xx 服务异常）状态；HTTP 层响应（4xx/5xx）计入
  服务异常，只有网络层失败才累计"不可达"计数（5 次容忍不变）。
- **llama.cpp slot `next_token` 对象形态**：新版 llama-server 的
  `next_token` 为对象（`has_next_token/has_new_line/n_remain/n_decoded`），
  现按对象解析（兼容旧 list 形态）。
- **Strata `running`/`outside_slots` 不再双计**：处理中请求显示为
  真实总数（`outside_slots` 是 `running` 的子集，以"（Slot 外 N）"
  标注，不再相加显示成 N+M）。
- **Strata Draft 加权接受率**：会话缓存段的 Draft 接受率改为跨请求
  加权口径（`Σ accepted / Σ offered`），不再是各请求接受率的算术
  平均——避免单请求小样本（如 1/1）扭曲均值。
- **Strata `queued`/`waiting`/`admitting` 语义**：等待请求显示
  `waiting + queued` 合并值（`waiting_total`），`admitting` 保持独立
  语义不并入等待。

### 数据与隐私
- **非破坏性 DB 迁移 v7→v8**：新增 `latency_histogram` 与
  `strata_hardware` 两张表（`CREATE TABLE IF NOT EXISTS`），旧数据
  原样保留（含 daily_usage / state / live_samples），迁移事件记录。
- **隐私自动测试**：`SECRET_PROMPT/SECRET_OUTPUT/SECRET_REASONING/
  SECRET_API_KEY` 不得泄漏进 API 响应 / SQLite / 日志 / CSV 导出 /
  诊断导出（新增集成测试扫描）。

## [1.3.1] - 2026-10-16

**修复：单次抓取失败不再把数据打 0 / 翻状态——5 次容忍覆盖到采集层**。

1.2.1 引入的「连续 <5 次采集失败保留上一次数据与状态」此前只覆盖前端的
4 个独立数据源（/api/status 拉取、GPU、系统、传感器）。推理服务（被监控的
llama-server / Strata）发生**一次**抓取失败时，采集器会立即输出离线/清零
表现：性能页「处理中/等待中」变 0 或 "--"、Strata 实时段归零、概览徽章直接
翻成「不可达 / 监测异常 / 不可用」。现在采集层统一执行同一 5 次容忍
（阈值 `gap_tracker.OFFLINE_TOLERANCE = 5`，与前端 streak 一致）：

- **llama.cpp /metrics 采集器**：连续 <5 次抓取失败（或无效 metrics）保留
  最近一次有效快照——数值与 online 状态不变、不记 server_offline /
  invalid_metrics 事件；连续第 5 次才切换离线/无效表现；成功一次立即清零
  （中断的失败序列不累计）。
- **Strata /metrics 采集器**：连续 <5 次 /metrics 抓取失败保留全部内存态
  （live 实时值 / 引擎 / 会话缓存 / 最近请求 / 后端硬件）且状态机不翻转
  （徽章保持原状态、实时数值不归零）；连续第 5 次才按原规则切
  「不可达 / 监测异常」；从未在线过时首轮失败保持「等待服务响应」+ 离线
  快照（不假装在线）。
- **llama.cpp /health 运行时采集器**：Server State 判「不可用」的去抖阈值
  由 2 次统一为 5 次（语义对齐）。

缺口（数据质量）语义不变：首次失败轮即开启 server_offline / invalid_metrics
缺口展示，低于阈值（3×间隔）的短暂抖动不落库；容忍只影响展示层状态，
不影响 Token 统计与缺口感知（baseline 在失败轮保持不动，恢复后 delta
覆盖整个断档期）。

## [1.3.0] - 2026-10-15

**双推理后端：llama.cpp 与 Strata 统一软件、统一数据库、统一页面，可切换、可共存历史**。

一个 LlamaMonitor 实例同时只监控一个推理后端（设置页可切换，重启生效）；
切换不丢历史：两后端的 Counter Baseline 按「后端 + 服务地址」隔离存储，
Token 统计、缺口、事件在同一个数据库中继续累积，用量/历史页同时呈现两段数据。

### 新增
- **Strata 后端支持**（Strata 0.1.43+，JSON /metrics + /status + /slots +
  /health + /props + /v1/models，全部只读 GET）：
  - 性能页新增 Strata 专属段：实时推理状态（阶段 / 当前与平均生成速度 /
    Prompt 处理速度 / 处理中与等待请求 / 当前请求进度 / 思考恢复）、
    会话缓存与 Draft（缓存状态 / 复用 Token / Draft 接受率）、
    最近请求（内存态列表：结束原因 / Prompt / 缓存复用率 / 生成 /
    生成速度 / Draft 接受率，不落库）、后端硬件（Strata 主机的
    GPU 型号 / 利用率 / 显存 / 温度功耗 / CPU / 内存，与本机「系统」页明确区分）；
  - Slot 监控显示 Strata Slot（保留上下文 / 窗口上限）；
  - 「模型与运行环境」在 Strata 模式显示模型 / 引擎版本 / 上下文 /
    并行 Slot / 模态 / Strata 构建；MTP 段与 llama.cpp 专属运行时指标
    在 Strata 模式自动隐藏（反向同理，llama.cpp 功能完整保留）。
- **推理后端设置**：设置页「连接」卡新增「推理后端」选择
  （自动识别 / llama.cpp / Strata）与「API Key」（可选，只进 Authorization 头，
  值不落日志/数据库；GET 只回显"是否已设置"）。测试连接按所选后端识别并
  报告（识别出的后端 / 模型 / 一致性不一致提示 / 中文失败原因）。
- **Strata 状态机**（概览徽章 + 状态文案）：就绪 / 推理中 / 模型加载中 /
  休眠 / 监测异常 / 不可达 / 等待服务响应（llama.cpp 三态保持不变）。
- **来源级统计**（数据库 v7）：`daily_usage_by_source` 按「日期 × 后端 ×
  服务地址」记录每日增量，与既有汇总 `daily_usage` 并存（UI 只消费其一，
  不重复相加）；既有历史不回填。
- **共享缺口追踪器**（gap_tracker）：llama.cpp 与 Strata 采集器使用同一实现，
  离线 / 无效 / 睡眠 / 重启缺口语义一致；缺口「来源」筛选新增 Strata。

### 变更
- Token 口径统一：Strata `totals.prompt_tokens` 为**含缓存复用**的输入总量；
  展示层拆分「输入（Prompt）/ 缓存复用 / 新处理 Prompt / 输出」，
  缓存复用率 = 复用 / 输入总量（原始整数计算，与 llama.cpp 口径对齐）。
- 设置页「连接」卡标题 llama-server → 推理服务器；「llama-server 地址」
  →「服务地址」（双后端语义）。
- 概览服务卡名称按后端显示（llama.cpp / Strata）；服务状态卡（上下文 /
  并发 Slot / 模态）两后端同形。

### 不变
- 只读、轻量定位不变：全部后端接口只发 GET（测试连接仅 /health + metrics）；
  `status.tail`（模型生成的实时文本）、chat_template、API Key 值、模型完整
  本地路径均不进入内存快照 / API / 数据库 / 日志；
- llama.cpp 采集链路（metrics 解析 / MTP / Slot 详情 / 缺口 / 事件）完整保留；
- 默认配置新增字段取安全默认（provider=auto，api_key 空）。

## [1.2.2] - 2026-10-11

**分辨率/缩放切换适配：窗口自动跟随新屏幕**。

### 修复
- 屏幕分辨率（或显示缩放）切换后，应用窗口不再停留在旧尺寸/旧位置：
  小屏下窗口被截断、跑到屏幕外的问题不再需要手动拖拽调整。

### 实现
- 新增显示 watcher（daemon 线程，2s 轮询）：检测窗口所在显示器工作区变化
  （分辨率切换 / 缩放变化 / 任务栏变化），把窗口尺寸收缩到工作区内
  （不低于最小尺寸 1000×650）并夹回屏幕内（标题栏始终可见可拖动）；
- 只在切换瞬间调整，平时不干预用户的窗口摆放；最大化窗口由系统自动
  重排，watcher 跳过；小屏启动（如 1366×768）首次轮询即完成适配；
- 窗口尺寸变化后前端图表/导航经 ResizeObserver 自动重排（既有能力）。

## [1.2.1] - 2026-10-11

**界面精修：去掉无效提示与开发者向说明 + 采集失败容忍 + 移动端布局修复**。

### 变更
- 移除全部顶部提示（用户反馈"到处写说明"）：
  - 离线/后端不可达 InfoBar、软件更新横幅、远程只读 banner（远程只读状态
    保留在移动端 Overflow Sheet 内）；
  - 概览页「需要关注」列表、顶部「查看 X →」快捷链接行、
    「最后更新 X 秒前」1 秒 ticker（新鲜度由数据本身的"最后采样"表达）；
  - 各页 page-subtitle 说明行（用量/性能/系统/显卡/历史/设置）。
- 精简开发者向说明文字：采集覆盖率/缺口描述、组件功耗缺失明细
  （「CPU Package 不可读（总值非整机）」等）、WAL 状态（正常态不再显示
  「WAL 已启用」）、GPU 图例说明、传感器空态长句、设置页冗长 setting-desc。
- 采集失败容忍（单次抖动不再提示）：
  - 连续 **<5 次**采集失败：保留上一次成功的数据与状态，不提示；
  - 连续 **≥5 次**失败才切换状态（服务「不可达」/ GPU「不可用」/
    系统「采集暂停」/ 传感器暂不可用提示）；成功一次立即清零计数。
  - 统一助手 `LM.poll.streakFail/streakOk`（polling.js），status/GPU/系统/
    传感器四个采集器接入；后端报告的数据级不可用（如 nvidia-smi 缺失）
    同样按 5 次容忍。
- 移动端布局修复：Section 标题与右侧「查看」不再被 `width:100%` 强制分行
  （Round-8 为防长说明撑破的兜底，说明精简后已不需要）。
- 清理死 CSS：`.remote-banner*`、`.ov-attention*`、`.ov-page-links`、
  `.ov-last-update`。

### 不变
- 默认配置值不变（已保存的用户配置保留）；
- 数据驱动的正常状态（采集正常/传感器可用/各卡读数）不变；
- 悬停 info-tip 保留（hover 才显示，非常驻说明）。

## [1.2.0] - 2026-10-08

**全链路 2 秒实时化：所有采集与页面刷新默认统一为 2s**。

### 变更
- 后端采集默认间隔（`config.py` + `DEFAULT_CONFIG`）：
  - llama metrics 轮询（`collector.poll_interval_seconds`）：5s → **2s**
  - GPU 轮询（`gpu.poll_interval_seconds`）：5s → **2s**
  - system 实时采集：保持 **2s**（1.1 起即 2s）
  - system 落库（`history_interval_seconds`）：5s → **2s**
  - 高级传感器 Bridge 输出周期（`advanced_sensor_interval_seconds`）：5s → **2s**
- 前端刷新（`ui.refresh_interval_seconds` 默认 5s → **2s**，且所有页面数据
  轮询任务统一 2s 节奏）：
  - 1.2 前为分层节奏：状态类 5s、图表 10-15s、用量/历史 20-60s、
    库存/传感器 60-300s；1.2 起**所有页面数据更新一律 2s**（含 summary /
    dataQuality / history / throughput / slots / MTP / daily / GPU live /
    GPU daily / system status / system live / 网络接口 / 传感器 / 硬件库存）。
  - 保留不变：更新检查横幅 30s（软件更新检查，非数据采集）、
    更新下载进度 1s、in-flight 去重与页面可见性策略（hidden 页跳过）。
- 前端 settings/app 的旧默认 fallback（`|| 5` / `|| 10`）同步改为 `|| 2`。

### 影响面
- 采样密度约 2.5 倍：48h 保留窗口下每表 ~3.5 万行 → ~8.6 万行，DB 体积与
  查询负载相应增加（2s 长稳 soak 验证无内存/句柄泄漏、无延迟恶化）。
- **已保存过配置的实例**：config.json 里保存的旧间隔值优先于新默认值——
  在「设置」里把对应间隔改为 2 并保存（或 Reset to Defaults）即可生效；
  全新安装默认即 2s。
- 各自适应阈值（缺口判定、stale 横幅、能量 delta、GPU unknown gap）随间隔
  配置自动联动，无需手改。

## [1.1.6] - 2026-10-08

**Hotfix 跟进（REL-1.1.4-001）：`web.host=0.0.0.0` 时桌面窗口加载
`http://0.0.0.0:8765/` 报 `ERR_ADDRESS_INVALID` 白屏**。
1.1.5 只修了"自探测"路径；当时假设"Edge/WinINET 对 0.0.0.0 客户端地址按
环回处理"，1.1.5 实机复测推翻该假设：Edge（含 WebView2 内核）把 `0.0.0.0`
当连接目标同样报地址无效（curl 实测亦失败）。

### 修复
- `desktop.py`：`web.host=0.0.0.0/::` 时，**所有"打开/访问"地址统一用环回
  `127.0.0.1`**——桌面窗口（pywebview）、浏览器回退、就绪探测、托盘更新
  轮询、健康检查、端口探测；`base_url` 直接改为环回（移除 1.1.5 的
  双 URL 结构）。**uvicorn 监听绑定不变**（仍绑定 `0.0.0.0`，手机经
  `http://<局域网IP>:8765` 访问不受影响）。
- 回归测试：`test_main_with_host_0000_reaches_api_via_loopback` 增强——
  窗口加载 URL 必须为 `http://127.0.0.1:port/`；on_start 内真实 GET
  `/api/status` 验证环回可达；断言 uvicorn `config.host` 仍为 `0.0.0.0`
  （防止未来把绑定也改成环回导致手机失联）。

### 影响面
- 仅 `web.host=0.0.0.0/::` 配置的桌面端展示地址变化（地址栏/窗口从
  `0.0.0.0` 变 `127.0.0.1`）；功能与访问范围完全不变。
- `127.0.0.1` / 局域网 IP 配置行为不变。

## [1.1.5] - 2026-10-08

**Hotfix：`web.host=0.0.0.0`（bind-any）时应用误判"API 未就绪"退出**。
（本条中"浏览器/WinINET 对 0.0.0.0 客户端地址按环回处理、窗口保留原始
host"的假设已被 1.1.6 实机复测推翻并跟进修复。）
1.1.4 发布后实机反馈：`web.host` 配置为 `0.0.0.0`（bind-any，让手机走局域网 IP
访问）时，启动失败——日志显示 uvicorn 已在 `0.0.0.0:8765` 正常监听，但恰好 120s
（就绪超时）后报 "API 未能在限时内就绪，退出"。用户观察到"开 v2rayn 能连上、
关掉就连不上"。

### 根因（REL-1.1.4-001，经实测确认，非猜测）
两层叠加，v2rayn 恰好掩盖了第一层：

1. **主因——`0.0.0.0` 作为客户端连接目标在 Windows Winsock 上非法**。
   `wait_for_ready` / 托盘轮询 / 端口探测都把 `web.host` 直接当连接目标，于是
   去 connect `http://0.0.0.0:port/...`。实测：`socket.connect(("0.0.0.0", port))`
   返回 `WSAEADDRNOTAVAIL`（10049，"在其上下文中，该请求的地址无效"）——即使服务
   正监听 0.0.0.0 也一样（0.0.0.0 只是 bind 通配地址，不是有效的 connect 目标）。
   浏览器（WinINET/curl）会把 0.0.0.0 客户端地址当作环回、因此**浏览器能打开**，
   但 Python 原生 socket 不会，所以只有"应用自探测自己"失败。
   - 开 v2rayn 时，系统代理存活，httpx 把 0.0.0.0 的请求**交给代理**去连（代理
     代为连环回成功）→ 自探测恰好成功，掩盖了 10049。
   - 关 v2rayn 后注册表残留 `ProxyEnable=1` 的死代理：走代理 → 请求被吞（超时）；
     即便代理关掉，直连 0.0.0.0 仍是 10049。**两种情况自探测都拿不到 200** →
     120s 超时 → 退出（服务端其实已就绪）。

2. **次因——`trust_env_for()` 漏判 `0.0.0.0`**：RC-004 死代理规避把
   本地/内网地址识别为"不走系统代理"，但漏掉了 `0.0.0.0` / `[::]`，把它们当成
   "远端"走了系统代理——正是上面"开 v2rayn 时恰好被代理救活"的那条路径。

### 修复
- `desktop.py`：`web.host` 为 bind-any（`0.0.0.0` / `[::]`）时，**内部** HTTP
  客户端（`wait_for_ready`、托盘 `/api/update/status` 轮询、启动健康检查、
  `_port_in_use` / `_port_is_llamamonitor` 端口探测）统一改用环回
  `127.0.0.1:port`（服务监听 0.0.0.0 时 127.0.0.1 必然可达）；`base_url`
  仍保留原始 host 用于浏览器 / pywebview（WinINET 对 0.0.0.0 客户端地址按环回
  处理，可用）。新增 `_probe_host()` 供端口探测复用同一映射。
- `config.py: trust_env_for()`：`0.0.0.0` / `[::]` 与 `127.*` / `localhost` /
  `::1` / RFC1918 同等对待——不走系统代理（消除次因，避免"开 v2rayn 时被代理
  救活"的巧合依赖）。
- 回归测试（REL-1.1.4-001）：
  - `tests/test_desktop.py`：`main()` 以 `web.host=0.0.0.0` 启动必须 rc==0
    （就绪探测经环回拿到 200）；`_port_in_use("0.0.0.0", port)` 对活跃监听必须
    为 True；`wait_for_ready` 对监听 0.0.0.0 的 uvicorn 经环回必须就绪；
    `_probe_host` 映射断言。
  - `tests/test_reliability.py`：`http://0.0.0.0:8765/...` 与
    `http://[::]:8765/...` 的 `trust_env_for` 断言。

### 影响面
- 仅 `web.host=0.0.0.0`（或 IPv6 `[::]`）配置受影响；`127.0.0.1` / `localhost`
  / 具体局域网 IP 绑定的自探测与端口探测行为完全不变。
- 手机访问方式不变：仍是 `http://<桌面机局域网IP>:8765`（bind-any 语义不变，
  服务依旧监听所有网卡）；本修复只改"桌面端自探测自己用哪个地址"。

## [1.1.4] - 2026-10-01

**System / GPU / Inference Telemetry + Overview Redesign + Mobile UX Hardening**。
在 1.1.3 的 8 页骨架上补齐深度数据：系统页趋势图与硬件遥测、GPU 进程级监控、
推理性能页（活跃 Slot / 吞吐 / MTP）、概览页 /api/overview 聚合重构、
监控历史页（采集缺口 + 事件 + 范围筛选 + CSV 导出）、设置/关于页完善，
以及 ≤760px 真机级 Mobile UX 全量验证与 6 处布局缺陷修复。
数据库 schema **5 → 6**（迁移幂等，旧数据保留）。测试 530 → **578 全绿**。

### 系统页（系统遥测深化）
- 新增 4 张趋势图：内存 / 磁盘 IO / 网络吞吐 / 功耗（24h 范围，
  `/api/system/live` 降采样 ~1000 点/series）。
- CPU 逻辑处理器利用率 Heat Grid（1.1.3 引入真 per-core）补全
  物理核/逻辑核切换 + 96 格手机响应式（轨道对齐、无压叠）。
- 新增网络接口清单（`/api/system/network-interfaces`：状态/链路速率/
  IPv4/IPv6/MAC，只读）。
- 高级传感器（LibreHardwareMonitor 只读桥）与硬件库存
  （`/api/system/sensors` / `/api/system/inventory`）；长列表手机默认折叠。
- 全程只读、null = 不可用（UI 显示 --），不引入新 Provider 依赖。

### GPU 页
- 新增 **GPU 进程表**（nvidia-smi compute-apps，只读不结束进程）：
  应用（basename + 点击展开完整路径）/ PID / GPU / 显存占用；
  按 GPU → 显存降序 → PID 排序；>20 进程分页 + 显示全部；
  显存 N/A 显示"不可用"（WDDM 常态，绝不假 0）。
- 驱动版本 / GPU 计数页头展示；GPU 选择器（monitored uuids 过滤）。
- 高级区：ECC / 驱动 / PCIe 能力等静态遥测；数据陈旧（stale > 3×poll）
  保留最后已知值 + "数据已过期"徽标。
- 每日能耗图（`/api/gpu/daily`）。

### 推理性能页
- 活跃 Slot 监控（`/api/llama/slots` 一次驱动）：顶部活跃 Slot 摘要 +
  下方 Slot 明细表（上下文/Prompt/缓存复用/已生成 Token/剩余预算/MTP，
  详情行可展开）；空闲 Slot 字段弱化。
- **Token 吞吐率**：窗口加权平均（Δprompt_tokens/Δprompt_seconds 与
  Δgenerated_tokens/Δpredicted_seconds），**不是**逐样本 TPS 简单平均
  （schema 6 增 `live_samples.prompt_seconds` / `predicted_seconds`）。
- MTP 指标 + 双图（MTP 接受率 / 逐位置），当前范围控制整个 Section。
- 模型与运行环境（`/api/llama/info` 静态，进页刷新）。
- 实时摘要 + 运行时状态（status/runtime 同源刷新）。

### 概览页（Round-6 重构）
- 统一走 `/api/overview` 只读聚合端点（service/usage/inference/system/
  gpus/integrity/attention 一次取齐，按域隔离渲染）；
  overview 尚未首载时 `/api/gpu/status` bootstrap 填充 GPU 迷你卡。
- 域卡片：今日用量（hero + 3 列 breakdown）/ 推理 / 主机（磁盘/网络
  双值）/ GPU 状态 / 监测完整性（数据质量 2+1）/ 需要关注（attention list）。
- 页头分域跳转链接；副标题去营销化。

### 监控历史页
- 采集缺口表（`/api/history/gaps`）：分页（mobile 8 / desktop 20）+
  "显示更多"（本地余量优先，cursor 翻页）+ 行点击展开详情（时间/持续/
  来源/原因/推定依据/Token 风险）+ 来源/风险筛选 + 趋势图点击按桶筛选。
- 监控事件表（`/api/events`）：类型/严重度展示 + 筛选 + 搜索。
- 范围体系：24h/7d/30d/all 预设 + 自定义日历范围（服务器本机日历日）；
  hard/soft 刷新语义（进页/切范围 hard 清空重拉，轮询 soft 原子替换防闪烁）。
- CSV 导出：gaps / events（UTF-8 BOM，遵守当前范围）。
- 历史趋势图 + 摘要 + DB 健康（`/api/health`）。

### 设置 / 关于
- 设置：应用集成（开机自启/打开数据目录/退出）、GPU 监控选择、
  数据管理（备份/清 live/重置统计/DB 检查，均 loopback-only）、
  自动更新；横向 tab + sticky save bar（mobile 单行横滚）。
- 关于：版本/构建信息、项目链接、操作按钮 2 列（320 降 1 列）。
- 远程只读客户端：loopback-only 端点提前跳过（零 403），设置项禁用并标注。

### Mobile（≤760px）全量验证与修复
- **底部导航点击失效修复**：`.mnav-item` 从未接线（旧实现只绑桌面
  `.nav-item`）→ 统一事件委托到 `showPage`；5 核心页点击切换、
  aria-current、重击回顶、滚动记忆全部恢复（Edge Stable CDP 实测）。
- **z-index 层级体系补齐**：`--z-*` token 此前只被引用从未定义，
  `.mobile-nav` 计算为 `auto` → 页内 sticky 表头（z:1）与 120ms 页面
  切换 fade 的临时 stacking context 会盖住底部导航（切页"闪一下"、
  滚动到图表时导航被遮）。tokens.css 定义 8 级层级
  （sticky 1 → mobile-nav 40 → popover 50 → sheet 60 → modal 70 →
  tooltip 80 → toast 90），同步替换散落魔法数。
- **4 处手机布局缺陷修复**（均为桌面 CSS 语义泄漏到 mobile 卡片模式）：
  1. 性能页 Slot 卡只占一半（`display:block` 的 table 里 `tbody` 仍是
     `table-row-group` 形成匿名 table shrink-to-fit，行 163px/卡 324px）
     → table + tbody 双 `display:block; width:100%`（322/358px 全宽）；
  2. GPU 进程字段 24px 竖排（行 `display:block` 宽度不定下
     `inline-block; width:50%` 无参照 + 桌面 ellipsis 技巧的
     `td{max-width:0}` 泄漏）→ 行改 `grid 1fr 1fr`（卡头跨两列）+
     `max-width:none`（PID/GPU/显存 各 178px@390 / 145px@320，卡高 262→140px）；
  3. CPU 逻辑核小框全挤在一起（`aspect-ratio:1.2` 与 base `min-height:40px`
     冲突，48px > 30.6px 轨道，96 格每格横溢 17px 压叠）
     → 固定 32px 高、宽度由轨道决定（31×32，重叠 0，文字 fits）；
  4. 采集缺口卡列宽未撑开（`.table-gap2` 桌面逐列固定宽 190/92/96/120
     泄漏进 block 卡片行，卡头停在 190px）→ 卡片模式统一
     `th,td{width:auto}`（全部字段行 356px 全宽）。
- 视口矩阵 0 横向溢出：320/360/390/430 竖屏 + 844×390 / 932×430 横屏
  + 988×1394 / 1920×1080 / 2560×1440 回归，8 页全覆盖（CDP 截图矩阵
  `artifacts/r8_final-audit/`）。

### 数据库（schema 5 → 6）
- `live_samples` 增 `prompt_seconds` / `predicted_seconds`（REAL，
  本轮 counter delta；历史行 NULL 向前兼容）；
  幂等 ALTER（不 DROP / 不 DELETE / 不动旧数据），
  迁移前自动备份 + `monitor_events` 记录 migration 事件。

### 测试 / 质量
- 530 → **578 单测全绿**（+48：gpu parser/collector、system collector/api、
  api dashboard、mobile UI、术语审计、persistence、migration 扩展）。
- `tools/`：CDP 巡检/截图/布局探针脚本族（`cdp_m_*.py` 等，
  320–2560 视口矩阵、nav A/B、z-index 探针、泄漏审计）随版本入库
  （后续版本复用）；各 Round 审计产物见 `artifacts/*/`。

## [1.1.3] - 2026-09-27

**Pixel & Interaction Refinement**。不新增后端功能、不新增页面、不改变监控语义、
数据库 schema **保持 5**。重点是：设计 token 唯一视觉源清理、断点体系归并、
Mobile 导航重设计、Heat Grid 真 per-core、图表/表格/交互/状态/对比度/布局的系统性精修。

### 设计体系
- 设计 token 唯一视觉源：content-max 单一定义（+GPU/history 变体）、radius 三档
  别名、**z-index 10 级 token**（content 0 → tooltip 90，全量裸值替换）、
  line-height 3 档、mobile ≤760px 字号体系（caption 13 → hero 32）。
- 断点体系归并为 **1366 / 1099 / 760 / 360** 四档 + 功能查询：旧 900/1100/1200/1400/
  700/640 全部归并（900/1100→1099，1200/1400→1366，700/640→760），消除断点碎片。

### Mobile 导航重设计（≤760px）
- 底部导航 = **5 个核心监控域一键直达**（概览 / 用量 / 性能 / GPU / 系统），
  60px + safe-area；active 态改为 accent icon + `--accent-subtle` pill
  （替代 1.1.2 的 3px 顶线）。
- 辅助页（监控历史 / 设置 / 关于）收进**每页页头右侧 ••• overflow**（44×44）
  打开 More Sheet：焦点陷阱（Tab 循环）+ body 滚动锁 + ESC 关闭 + 焦点归还 +
  aria-expanded/aria-modal。
- 每页 scrollTop 记忆；重击当前页回到顶部；远程只读时设置项禁用并标注。

### Heat Grid 真 per-core（系统页 CPU 负载）
- 1.1.2 用整机聚合值填充 N 个格子（明确标注"非逐核拆分"）；1.1.3 改为
  **真实逐核利用率**：collector 增 `cpu_percent(percpu=True)`（live-only，
  不进 DB），`/api/system/status` 返回 `cpu.per_core_percent`。
- 每格显示真实利用率整数 + 颜色连续映射（accent × opacity）；
  **物理核 / 逻辑核视图切换**（物理核 = 超线程 sibling 取均值，默认）。
- 物理核分组三级回退：Windows GLPIEx（精确）→ Linux cpu_affinity →
  physical/logical 整除 N 倍时确定性配对；全部失败才回退逻辑核平铺。
- 无逐核数据（首条 warmup / 核数过少）→ 只显示聚合口径说明行，**禁止画多格
  假 per-core**。

### 图表
- GPU 温度图 y 轴 nice lower bound（min(data)−10 取整，clamp ≥0）：
  50-70°C 波动不再被 0 基线压扁。
- Token bar 宽度按数据点数分档（≤2→48 / ≤7→32 / ≤31→18 / 更多→12），
  避免稀疏数据 hairline / 密集数据糊块。
- Token 类图表 tooltip 双显：`1.23M (1,234,567)`（紧凑 + 千分位全整数）。

### 表格
- 每日用量表列序按阅读逻辑重排（日期 | Token 总量 | 实际计算 | 输入 |
  缓存复用 | 输出 | 复用率 | 采集覆盖率 | 缺口）；mobile card rows 内
  增加**分组分隔线**（`.td-group-start`）。
- card rows 选择器由 `:has()` 改为显式 `.mobile-card-table` 类（JS 注入），
  规避旧浏览器 `:has` 缺失。
- GPU 进程表包裹 `.table-wrap`：修复 759-1099px 区间长进程名导致的
  页面横向溢出（1059px→容器内横滚）。

### 交互与状态
- 相对时间 ≤5s 显示"刚刚"（6-59s 才 X 秒前）：消除"2秒前/3秒前"逐秒跳动。
- tooltip hover 揭示加 300ms 进入 / 100ms 离开延迟（hover 设备；
  键盘 focus 即时，触屏 tap 路径不受影响）。
- 远程只读 banner 可关闭（sessionStorage 记忆）。
- 布局 bug：概览 status-strip 长 URL/模型路径溢出（mobile 390 下 723px
  内容被 overflow-x:hidden 裁切）→ ellipsis + flex-basis 0 修复。

### 可访问性 / 对比度
- light `--text-muted` #8a8a8a → #6e6e6e（3.39:1 → 4.6:1，正文级 AA）；
  dark muted 0.45 → 0.50（4.49 → ~4.7:1）。
- 输入框 32→34px；**mobile 输入 44px + 16px 字号**（iOS focus 不自动缩放）。
- 暗色主题 success/warning/error/info 对比度实测 5.67-7.46:1（AA 通过）。

### 文档 / 仓库
- README：界面预览置顶、清理 Phase 11/12/13/14 术语、mobile 导航描述更新、
  截图重拍（desktop 57KB / mobile 82KB，真 PNG < 500KB）。
- `docs/UI_AUDIT_1.1.3.md`（27 项编码问题清单）、`docs/UI_REVIEW_1.1.3.md`
  （逐页×主题 PASS/FIXED/KNOWN + gate 结果）。
- 1.1.2 条目日期更正为 2026-09-27。

## [1.1.2] - 2026-09-27

**Mobile & Visual Experience Update**。不新增后端功能、不改变监控语义、
数据库 schema **保持 5**。重点是：≤760px 真 Mobile 模式 + 视觉 token 统一
（Telemetry Fluent 设计语言）+ 触控/可访问性/图表/表格的 Mobile UX 精修。

### 真 Mobile 模式（≤760px）
- 隐藏桌面侧边栏，启用固定 Bottom Navigation（概览 / Token / 性能 / GPU / 更多，
  56px 高 + safe-area-inset-bottom）；"更多"打开底部 Bottom Sheet（系统 / 监控历史 /
  设置 / 关于，顶部圆角 16px，支持点空白 / ESC / 返回关闭，内含版本号）。
- 页头改纵向（标题 + 副标题 + 操作按钮堆叠）；图表 240-280px；stat 网格 2 列；
  正文 15px / 辅助 14px / 指标 24-26px 的 mobile 排版层。
- 触控目标 ≥44×44px（按钮、分段选择 ≥40px、chip/导航 ≥40px）；
  `@media (hover:none)` 收敛装饰性 hover（防点按高亮残留）；允许用户缩放。
- 信息提示（i）按钮支持点按开/关（tap 外部关闭），气泡 `max-width: min(300px, calc(100vw - 32px))` 不超屏。
- Toast 移到 Bottom Navigation 上方；Modal 在手机上改为底部弹出式。
- Windows 高对比（forced-colors）：CanvasText 边框 + Highlight 指示条。

### 表格 → Card Rows（≤760px）
- Token 页"每日明细 / 缺口 / 事件"三张表在小屏变为卡片行：表头隐藏、
  首列作卡片标题、其余字段变"标签: 值"纵向行（`td[data-label]` +
  `content: attr(data-label)`）。GPU 进程表（4 短列）保持表格。

### 视觉统一（Telemetry Fluent）
- `tokens.css` 重写为唯一视觉源：统一 spacing（4-40）、radius（micro→pill 7 级）、
  字号体系、`--touch-target` 44/48、`--bottom-nav-height` 56、逐页 content-max
  （settings 1280 / about 960）、图表高度 token（desktop 320 / mobile 260）。
- 新增 `mobile.css` 承载 ≤760px 全部覆盖（layout 结构在 layout.css 的 760 断点内）。
- 清理 Phase/spec §xx 流水账注释（保留 WHY 说明）。

### 页面 Mobile 精修
- GPU 页：单列布局 + 指标 chips 横滚；"高级遥测 / 健康"（performance_state、
  throttle、ECC）收进可折叠 `<details>`（桌面默认展开观感不变，手机默认收起）。
- System 页：每核心负载 >16 核时渲染 Heat Grid（`core-heat-grid`，每格颜色映射
  当前整机聚合利用率，并注明数据源口径）；传感器列表 / 卷容量 / Heat Grid
  在手机上默认折叠（桌面默认展开，随视口宽度自动切换）。
- Settings ≤760px：分区 rail 单行横向滚动（禁 wrap）；保存栏 sticky 钉在
  Bottom Navigation 上方（含 safe-area）。
- 概览副标题改为"集中查看 llama.cpp 服务、Token、推理性能、GPU、主机与数据采集状态。"

### 远程只读体验
- 非本机访问（`web.host: 0.0.0.0` + 局域网 IP）时界面顶部显示轻量只读 banner，
  并在桌面/移动导航中隐藏"设置"。后端边界不变（修改类 API 仍按实际 socket
  地址回环保护，不信任 X-Forwarded-For）。

### 文档
- README 顶部新增"界面预览"（桌面 1920×1080 + 手机 390×844 真实运行截图，
  `docs/images/`）与"手机访问 Dashboard"章节（`web.host: 0.0.0.0` + 局域网 IP
  访问说明、只读边界说明）。
- 新增 CDP 巡检脚本 `scripts/ui_patrol_112.js`（17 视口 × 8 页矩阵：水平溢出 /
  结构 / 触控目标 gate）与 `scripts/capture_112.js`（README 截图 + 数据断言）。

### 回归
- 新增 `tests/test_mobile_ui.py`（Bottom Nav / More Sheet / card rows /
  sticky save bar / touch / token 源等静态断言）。
- 506 项既有测试 + 新增测试全绿；136 viewport×page 巡检 0 水平溢出 /
  0 结构失败 / 0 触控失败（无真机，Chrome Responsive 覆盖，
  Real device not available）。

## [1.1.1] - 2026-09-27

**Quality & UX 维护版（Quality & UX Maintenance Release）**。基于 1.1.0 的全项目
质量审计（0 BLOCKER / 8 HIGH / 全部 MEDIUM 修复），不新增功能、不改变既有 Token /
GPU / System 监控语义。数据库 schema **保持 5**（1.1.0→1.1.1 直接兼容，无迁移；
已用真实已装库验证无损升级）。

### 正确性
- `/api/mtp` 的"今日"此前用 wall `local_date()`，而兄弟端点全用 `collector.clock`
  （跨午夜 00:00:00→首个采集之间显示昨日数据，与 1.1.0 BUG-A 同类、漏网一个端点）。
  现改为与 `/api/summary` 同源。回归测试 `test_mtp_rollover_across_midnight`。
- CPU 能耗跨午夜不分割（GPU 侧有 `_split_energy_across_midnight`，口径不一致）——
  现对齐。回归测试 `test_midnight_split` / `test_midnight_split_db_attribution`。
- 事件表 / 缺口表 `title='…'` 属性裸拼 reason/detail，单引号截断致 tooltip 残缺 /
  class 被吞。现统一过模块级 `escAttr`（转义 `& < > " '` 五字符）。回归测试
  `test_escattr_escapes_quotes_for_title_attr`。
- "本月"图表/表格此前走浏览器时区前端过滤（与服务端 `month_key` 不同步时差 1 天）。
  现改服务端 `?month=true` 过滤。回归测试 `test_daily_month_filter_server_side`。

### 稳定 / 性能
- system 采集器每 2s 同步 psutil 阻塞事件循环（~20-50ms/次）→ 拆独立任务 +
  `to_thread`。`check-database`/`inventory?manual`/clear-live `VACUUM`/CSV 导出
  同样移出事件循环（`*threadsafe` 系列）。
- `/api/data/quality` 每轮 `get_gaps(limit=100000)` 全量物化 → `get_gap_totals`
  聚合查询。回归测试 `test_quality_endpoint_does_not_scan_all_live_samples`。
- llama Runtime health 状态机无 debounce，单次抖动即翻 Unavailable + 记事件 →
  2 次连续失败才翻转。回归测试 `test_health_single_transient_fail_does_not_flip`。
- poller 循环 `out()`/`sleep` 异常会静默杀循环（无测试）→ 补异常保护 + 回归测试
  （`test_collect_once_exception_does_not_kill_loop` / `test_out_exception_does_not_kill_loop`
  / `test_cancel_cleans_up_loop`）。
- 主进程硬杀后孤儿 `HardwareSensorBridge.exe` → 启动时 `sweep_orphans()` 清扫同签名
  孤儿进程（Job Object 方案延后 1.2）。

### 可靠 / 易用
- bridge reader 线程 `readline` 无超时，静默卡死不重启 → `_pump_stdout` 心跳超时
  （3× 采样间隔无输出 → kill+退避重启）。回归测试 `test_hang_returns_true_and_kills`。
- 全部备份测试 `wal=False`，WAL 模式备份未测 → 补 `WalModeBackupTests`（一致性 /
  完整性 / 关闭前备份）。回归测试 `test_wal_source_backup_is_consistent_and_complete`。
- 未处理异常 500 契约无测试 → 补 `test_unhandled_exception_500_contract`
  （`INTERNAL_ERROR`，不泄 body / traceback）。
- 在线态"最后更新"被清空、数据新鲜度不可见 → 现显示"最后更新 X 秒前"（每秒刷新）。
  回归测试 `test_online_shows_last_update_age`。
- Performance 页 MTP 趋势图停留期间 / 跨页不更新 → 注册独立 `mtp` poller
  （`visibleOnly:false`）。回归测试 `test_mtp_poller_updates_performance_trend`。
- Token 计数格式化精度不一（卡片 2 位 / 图表 1 位）→ `compact()` 统一。
- 事件"查看更多"被轮询全量重建致焦点丢失 → 焦点记录 + 重建后恢复。
- Slot 任务结束后 per-request 字段陈旧最长 ~10s（`is_processing` 正确但数字 stale）
  → 空闲残留值淡化 + 注脚"上一次请求的残留"，不当当前状态。回归测试
  `test_slot_stale_semantics_present`。
- 数据质量卡 DB 状态显示英文 raw 值 → 中文化（健康/警告/降级/不可用）；设置页
  传感器"加载中"占位不再永久残留（刷新失败写终态）。

### 文档一致性
- README：`/metrics` 单一端点声明、设置分区矛盾、废弃术语修正；`config.example.json`
  从 `config.py DEFAULT_CONFIG` 重新生成（消除漂移 + 补 system 段）；
  `docs/API.md` 补全部 1.1 端点；`ARCHITECTURE.md` / `METRICS_DEFINITIONS.md` /
  `PERFORMANCE.md` / `STORAGE_ESTIMATE.md` 更新到 1.1 基线（补 system 指标 + 1.1 复测节）；
  `UI_TERMINOLOGY.md` 补 1.1 新词节；`RELEASE.md` 版本示例参数化。
- 16 个历史审计/发布报告各加 historical 头横幅（"1.1.1 起标注"，仅作追溯参考）。

### 仓库 / 构建卫生
- `.gitignore` 收编 `.venv*/`；97 张 tracked 开发截图移 `artifacts/`（`git mv`）；
  `REAL_SOAK_TEST.md` 移 `docs/`。
- `build.bat` 补 `--add-data` HardwareSensorBridge.exe + DLL（此前"同一套 flags"
  注释失实，便携版可能缺桥）；`THIRD_PARTY_NOTICES.txt` 移除未使用/未导入的
  pefile / xlrd"残留登记"；`release.yml` 注释举例参数化。

### 测试
- 全量 `python -m unittest discover -s tests`：**506 例全绿**（1.1.0 基线 487，
  +19 回归：bridge stdout 泵送 4 + poller 循环 3 + WAL 备份 2 + 500 契约 1 +
  跨午夜 MTP 1 + runtime health debounce 1 + CPU 跨午夜 DB 归属 1 + slot 残留语义
  1 + 前端 HIGH 回归 3：escAttr / MTP poller / lastUpdate）。

## [1.1.0] - 2026-09-26

**System & Hardware Telemetry**。新增系统页（8 个区块）、llama.cpp Runtime
只读遥测、GPU 高级遥测与能耗修正；全程只读，不改变既有 Token / GPU
监控语义。数据库 schema 4 → 5（迁移前自动备份 `pre_migration_v4_to_v5_*.db`）。

### 新增
- **系统监控**（`system_collector.py`，psutil 7.2.2 只读）：CPU 使用率/频率、
  内存、磁盘/网络速率、系统启动时间、静态硬件库存（OS/CPU/主板/BIOS/RAM/
  磁盘）、CPU 能耗积分（CPU Package Power 可用时）。
- **高级硬件传感器**（`hardware_sensor_provider.py` + `native/hardware_bridge/`
  C# 只读桥，LibreHardwareMonitorLib 0.9.2）：CPU 温度/功耗、主板温度、
  风扇转速等；provider 不可用时字段保持 **null**（UI 显示 `--`，绝不 None→0）。
- **llama.cpp Runtime 只读遥测**（`llama_runtime_collector.py`）：/health、
  /slots、/props、/v1/models 分频采集（模型信息 / 当前 Slot 状态 /
  capabilities）；只读，不代理推理请求。
- **GPU 高级遥测**（nvidia-smi fast query 扩展列）：显存控制器利用率、
  功耗上限与功耗百分比、PCIe 链路当前 vs 最大、P-State、驱动版本、
  性能限制原因（位掩码解码）、ECC 错误计数（60s 低频慢查询，
  不支持的卡整组 None → UI 隐藏 ECC 区）、GPU 进程列表（只读，
  WDDM 下显存常 null）。
- **设置页「系统监控」分区**：启用/轮询间隔/历史落库间隔/保留时长/
  高级传感器开关与轮询；`config` 新增 `[system]` 段。
- 新增 API：`/api/system/status|live|daily|inventory|sensors`、
  `/api/runtime`、`/api/mtp`（含 per-position）；GPU API 扩展新字段
  （旧字段全部保留）。

### 修复（1.1.0 审计，逐页实测发现）
- `gpu_collector.driver_version` 从未从解析结果赋值 → `/api/gpu/status`
  驱动版本恒 null（nvidia-smi 明明报告 580.88）。现取任一轮非空值并保留
  最后已知值（N/A 不抹掉已有值）。回归测试
  `test_driver_version_populated_and_sticky`。
- 系统每日「已监测组件能耗」只累加 CPU 部分，与 UI 承诺的「CPU + GPU」
  矛盾（本机 GPU 当日 2000+ Wh 却显示 0 Wh）。现按 design comment 在
  API 层（`api_system_daily`）把 `gpu_daily.energy_wh`（只含被监控卡）
  按日相加。回归测试 `test_daily_component_energy_includes_gpu`。
- GPU 页把**未选中监控**的卡（升级前监控过、后来取消勾选）的陈旧
  最新采样当"还在监控"展示（一排 `--`）。现 `/api/gpu/status` 的
  `gpus` 按 `device_uuids` 过滤；`detected` 保留全集，GPU 页筛选条对
  未监控卡打虚线"未监控"标记（默认不勾选，可手动查看历史）。
  回归测试 `test_status_filters_unmonitored_gpus`。

### 语义与约束
- **只读**：psutil 只查询；LibreHardwareMonitor 桥只调 `Read()`；
  llama Runtime 只发 GET；nvidia-smi 只读查询。
- **null = 不可用**：API 字段 null 时 UI 一律 `--`（高级传感器不可用、
  WDDM 下 GPU 进程显存、消费者卡无 ECC 等）；不拿 0 冒充缺失值。
- 系统采样状态 available / partial / unavailable 三态；provider 故障
  隔离（不影响基础 psutil 监控，更不影响 Token/GPU 采集）。

### 测试
- 全量 `python -m unittest discover -s tests`：**487 例全绿**
  （新增系统采集/系统 API/传感器 provider/运行时隐私/GPU 扩展等模块）。

## [1.0.1] - 2026-09-25

**术语审计与 UI 文案修订版（UI/Text Freeze）**。不改布局、功能、数据库统计逻辑
与 Metrics 采集逻辑，仅术语校准 + llama.cpp metric 语义校准 + 中英文统一 +
tooltip 统一 + 去机器翻译感 + 去开发者内部术语。唯一术语字典：
[`docs/UI_TERMINOLOGY.md`](docs/UI_TERMINOLOGY.md)；回归防护：
`tests/test_ui_terminology.py`（4 例）。

### 术语（详见 UI_TERMINOLOGY.md 完整映射表）
- 「逻辑 Token」→ **Token 总量**、「计算 Token」→ **实际计算 Token**（均标注
  派生指标：输入 + 缓存复用 + 输出 / 输入 + 输出）；「提示」→ **输入 Token**、
  「缓存」→ **缓存复用 Token**、「缓存率」→ **缓存复用率**（= 缓存复用 /（输入 + 缓存复用））。
- MTP 语义校准：「草稿序列」（spec_decode_num_drafts_total 实为验证步骤数）→
  **推测验证轮次**；「接受率」→ **Draft Token 接受率**；「投机解码」→ **推测解码**
  （tooltip Speculative Decoding）；MTP 标题 → **MTP（Multi-Token 预测）**。
- 语义错误修复：「最大 Token 记录」→ **上下文高水位**
  （llamacpp:n_tokens_max = 历史最大序列长度，非上下文上限）；「上下文上限」→
  **上下文窗口上限**（llamacpp:context_max，按真实后端字段核实）；
  「Busy Slots / 忙碌解码槽」→ **平均忙碌 Slot 数**
  （llamacpp:n_busy_slots_per_decode = 每次 llama_decode() 平均，非瞬时状态）；
  「KV 缓存使用率」保留（仅当后端提供 ratio，否则 --）。
- 「排队（延迟）」→ **等待中请求**（requests_deferred 是等待，不是延迟）；
  「处理中」→ **处理中请求**；「服务器运行时」→ **服务器运行状态**；
  「Token 吞吐」→ **Token 吞吐率**；TPS 单位统一 `tok/s`。
- Prompt TPS / Decode TPS 全项目统一英文（卡片、图例、指标条一致）。
- GPU：页标题「GPU」→ **GPU 监控**；「利用率 & 显存」→ **GPU 利用率与显存占用**；
  「硬件趋势」→ **功耗与温度**；指标统一 显存占用/风扇转速/SM 时钟/PCIe 链路；
  能耗说明「根据采样功耗随时间积分估算，仅供参考。」（删 /api/gpu/daily 路径）。
- 历史：「历史」→ **监控历史**；「覆盖率」→ **采集覆盖率**（时间完整性，非
  Token 精度）；缺口表列 开始时间/结束时间/持续时间/来源/原因/**Token 可能缺失**
  （是/否，不带问号）；缺口原因中文化（llama-server 不可达 / LlamaMonitor 重启 /
  系统休眠 / 采集异常）；来源 llama.cpp / LlamaMonitor / GPU 采集。
- 事件：llama-server **已连接 / 连接中断**（不用上线/离线）；LlamaMonitor
  **启动 / 停止 / 重启**；「备份完成」→ **数据库备份完成**；补 **数据库迁移**
  （detail "Schema 2 → 3"，不再回退显示英文 event name）；counter_reset 细节
  映射中文计数名（不显内部字段）。
- 设置：服务器 desc 重写（仅 HTTP GET 读取指标，不代理/不修改推理请求）；
  「Metrics 路径」→ **指标端点路径**；「采集器」→ **指标采集**；
  「轮询间隔」→ **指标采集间隔 / GPU 采集间隔**；「实时数据保留」→
  **实时采样保留时长**；「面板刷新间隔」→ **界面刷新间隔**；「默认历史范围」→
  **默认统计范围**；GPU desc「通过 NVIDIA nvidia-smi 读取 GPU 状态…不修改
  GPU 配置」；「检测到的 GPU（不勾选=…）」→ **监控的 GPU（未选择时监控所有
  已检测到的 GPU）**；「最大日志大小」→ **单个日志文件上限**；日志「备份数量」
  → **轮转文件保留数**；WAL 说明带 Write-Ahead Logging；数据按钮 刷新状态 /
  立即备份 / 检查数据库完整性；「清空实时历史」→ **清除实时采样历史**、
  「重置所有统计」→ **重置统计数据**（tooltip/确认框说明计数器基线保留）；
  「随 Windows 启动」→ **登录时自动启动**；「API 主机/端口」→ **监听地址/端口**
  （0.0.0.0 显示轻量 Warning：只读接口可能可被局域网访问，管理操作仅本机）；
  运行信息 运行模式/单实例运行/运行环境/应用数据目录；更新 desc 重写
  （GitHub Releases + Ed25519 签名 + SHA-256 完整性校验）；「安装模式」→
  **安装类型**、「最新 Release」→ **最新版本**、「状态」→ **更新状态**；
  更新状态文案全部中文化（未检查/已是最新版本/发现新版本/正在下载/正在验证/
  已准备安装/正在安装/检查失败，禁 IDLE/READY_TO_INSTALL/ERROR 裸显）。
- 关于：副标题「llama.cpp 本地只读监控工具」；「数据库 Schema」→
  **数据库 Schema 版本**；「数据目录」（值为 monitor.db 路径）→ **数据库文件**；
  说明去 /metrics 路径（"仅通过 HTTP GET 读取 llama-server 指标数据…"）。
- 拼写规范：llama.cpp / llama-server / LlamaMonitor / Draft Token（禁 LLama /
  LLM server / llamacpp 裸词；raw metric 名仅允许出现在 tooltip「来源：」行）。

### 测试
- 新增 `tests/test_ui_terminology.py`（4 例：废弃术语消失 / 新术语存在 /
  日志备份数改名 / tok/s 统一）；`test_api_dashboard.py` 页面标记断言同步
  到新术语。全量 `python -m unittest discover -s tests`：**425 例全绿**。

## [1.0.0] - 2026-09-24

**正式首发版本（Final Release）**。在 0.16.x 稳定线基础上完成 75 项 Release Gate
（全量测试 ×10、加速可靠性 7/30/90/365 天仿真 + 10 万+ 采集周期、数据库完整性
矩阵、主题/DPI/分辨率 UI 门、真实 token 精确性、monitor 重启、Windows 4h 燃烧测试、
Ed25519 信任链 + 篡改矩阵、远程只读面安全），Feature / UI / Schema / API 冻结。
完整验收记录：[`docs/FINAL_RELEASE_REPORT_1.0.0.md`](docs/FINAL_RELEASE_REPORT_1.0.0.md)。

### 修复（发布阶段）
- **HIGH（安全）REL-1.0.0-001**：`web.host=0.0.0.0` 时局域网只读客户端可经
  `/api/status`（`config.path`）与 `/api/data/info`（`database_path`、
  `last_auto_backup.path`）读到完整 Windows 路径，泄漏用户名 + 数据目录。
  现只读端点对远程客户端只返回文件名；本机保持完整路径（`server._expose_path`）。
  回归测试：`tests/test_data_management.py::RemotePathLeakTests`（3 例）。
- 默认主题 dark → **system**（跟随系统外观，Win11 Fluent 语义）；
  用量页时间筛选默认 30 天 → **7 天**（前端内置默认与服务端一致）。
- 远程（非 loopback）隐藏设置导航；远程设置页只读；远程不再请求
  local-only 端点（消除 403 噪音）。

### 发布工件（GitHub Release v1.0.0）
- `LlamaMonitor-Setup-1.0.0-win-x64.exe`（Inno Setup 6.7.3，per-user 安装到
  `%LOCALAPPDATA%\Programs\LlamaMonitor`）
- `LlamaMonitor-1.0.0-win-x64.zip`（便携版，顶层 `LlamaMonitor/` 目录）
- `release-manifest.json` + `release-manifest.sig`（Ed25519，key-2026-09）
- `SHA256SUMS.txt`；验签链说明见
  [`docs/UPDATE_SECURITY.md`](docs/UPDATE_SECURITY.md)

## [0.14.0] - 2026-09-19

Pre-1.0 全项目审计修复版（Phase 14，Release Candidate——非 1.0.0）。
全部修复带 Finding ID（`AUDIT-*`）与回归测试，详见
[`docs/AUDIT_REPORT.md`](docs/AUDIT_REPORT.md)（1 HIGH + 13 MEDIUM +
16 LOW 修复；测试 370 → 396+ 例）。

### 修复（节选，完整版见 AUDIT_REPORT.md）
- **HIGH**：Settings 视图选择器笔误（`settingsView` → `settings-view`，
  设置页此前从未显示）。
- **更新安全**：GitHub 响应大小上限（release JSON 5MB / manifest 1MB /
  sig 64KB，流式读取）；安装器 Popen 前 SHA-256 复验（TOCTOU 窗口内被替换
  的文件绝不启动）；下载任务 cancel 时清理 `.part` 并恢复状态；
  自动下载任务强引用（防 GC 中途回收）。
- **API 安全**：`GET /api/config`、`GET /api/app/integration` 改回环-only
  （非回环 403）；关闭 `/docs`/`/redoc`/`/openapi.json` 暴露面；
  CSV 导出公式注入缓解；只读 file URI 对空格/中文 percent-encode。
- **数据库**：只读写失败时 health 置 unavailable（/api/health 如实反映）
  且恢复后自动回 healthy；`/api/daily`、`/api/data/quality`、CSV 导出改
  单次取数 + 按日分组（原 O(天×行) 全表扫）；monitor_events 行数硬上限
  100,000（单条范围 DELETE）；backup_history 行数上限 1,000；
  备份失败退避 3600s（原 60s 刷屏）；迁移矩阵补 v2/v3 带数据 fixture；
  pre_migration/pre_update 备份出现在备份列表（独立 kind，不参与轮转）。
- **GPU**：nvidia-smi 子进程 cancel 时 kill+wait（不再孤儿）；
  能耗积分要求两侧功率都非 None（不再把缺失当 0W）；
  写失败回滚能耗 baseline（不再双计/漏计）。
- **前端**：fetch 30s 超时（AbortController）；轮询 in-flight 去重；
  MTP 卡片单一数据源；轮询间隔下限 1s + 窗口隐藏降频；
  表格渲染 escapeHtml + 外链 `noopener` 防护。
- **生命周期**：线程 join 超时 WARNING；周期任务异常 debug 日志；
  httpx keepalive 与轮询间隔联动；托盘轮询单 client 复用；
  按日缺口窗口 DST 安全（timedelta 而非 +86400）。

### 文档
- 新增 `docs/AUDIT_REPORT.md`（审计发现/修复/接受风险/发布门）、
  `docs/API.md`（端点全清单 + 访问控制）、
  `docs/METRICS_DEFINITIONS.md`（指标精确定义）、
  `docs/STORAGE_ESTIMATE.md`（存储占用实测与增长模型）；
  README 同步（schema v4、回环-only 端点清单、文档索引）。

## [0.13.1] - 2026-09-19

安全更新（Phase 13）部署修复版：

### 修复
- **安装器静默阻塞**：`[Code]` 取参改用 `GetCmdTail` 函数——实测 Inno Setup 6.7.3
  中 `{cmdline}`/`{cmdtail}` **不是**有效的 `ExpandConstant` 常量（运行时抛
  "Unknown constant"），导致静默安装卡死/报错对话框。
- **安装模式对话框阻塞静默安装**：移除 `PrivilegesRequiredOverridesAllowed=dialog`
  ——实测 6.7.3 在 `/SILENT` 下仍弹 "Select Setup Install Mode" 模态框并无限阻塞；
  应用设计即 per-user（固定 `%LOCALAPPDATA%` 数据目录、不写 HKLM），强制 per-user。
- **`update_success` 事件丢失**：`check_pending_update` 在 desktop 线程执行，但
  `Database` 长连接由 uvicorn 线程创建（`check_same_thread=True`）→ 跨线程写事件
  抛 ProgrammingError、marker 已删而事件未落库。改为**短命新连接**写事件
  （WAL 下与主连接并发安全）。

## [0.13.0] - 2026-09-19

### 新增
- **安全更新系统（Phase 13）**：安装版从 GitHub Release 应用内更新
  - **Ed25519 签名 manifest**：`release-manifest.json`（schema 1，canonical bytes）
    + `release-manifest.sig`（JSON sidecar：algorithm/key_id/signature）；
    公钥内置于 `update_keys.py`（多 key 表支持轮换）；验签**先于** JSON 解析。
  - **更新状态机**：IDLE/CHECKING/UPDATE_AVAILABLE/UP_TO_DATE/DOWNLOADING/
    VERIFYING/READY_TO_INSTALL/INSTALLING/ERROR；单 asyncio 工作流 + Lock 串行。
  - **流式下载**：只写 `updates/{version}/*.part`（1MB 分块边下边算 SHA-256），
    2GiB 上限 + 500MB 磁盘余量预检，取消/失败自动清理，完成 `os.replace` 转正。
  - **安装交接**：pre-update backup（SQLite Backup API + quick_check + config 复制）
    → `pending_update.json` 标记 → `Popen` 安装器 `/SILENT /NORESTART
    /APPUPDATE[_BG]`（列表参数、无 shell）→ 应用优雅退出 → Inno 替换文件并自动
    启动新版（后台更新带 `--background`）→ 新版启动核对标记记 `update_success`。
  - **设置页 Updates 分区** + loopback-only API（`/api/update/status|check|
    download|install|cancel`；409 UPDATE_BUSY/NOT_DOWNLOADING）。
  - **构建链**：`build_release.py` 正式构建必须提供签名私钥（环境变量注入，
    私钥不落项目）；`validate_release.py` 先验签再校验；`tools/tamper_test.py`
    篡改回归测试。
  - 测试：`tests/test_update_version.py` / `test_update_signature.py` /
    `test_update_check_download.py` / `test_update_install_modes.py` /
    `test_update_api.py`（共 90+ 例，含 FakeGithub MockTransport 全链路）。
  - 文档：`docs/UPDATE_SECURITY.md`（信任模型/密钥管理/轮换/泄漏响应）、
    README 安全更新章节。

## [1.0.0] - 2026-07-11

首个正式版本。汇总 Phase 1–12 的全部功能。

### 新增
- **Windows 安装器 + 版本管理 + 升级 + 发布打包（Phase 12）**
  - 统一版本号：`version.py` 单一来源（`__version__ = "1.0.0"`，`^\d+\.\d+\.\d+$`）；
    所有制品（PE 元数据 / `/api/version` / About / 安装器文件名 / Portable ZIP /
    `SHA256SUMS.txt` / `release-manifest.json` / 本文件标题）使用同一版本号，
    唯一转换点为 Windows PE `FileVersion` = `x.y.z.0`（由 `scripts/build_release.py` 生成）。
  - `GET /api/version`：`{name, version, app_version, schema_version}`；
    `schema_version` 取自数据库（`PRAGMA user_version`），**不硬编码**；
    `/api/status` 增加 `version`。
  - 设置页 → **About**：Version / Platform / Data Dir / Database Schema（均来自 API），
    **Copy Version Info** 一键复制，Python Runtime（开发模式显示完整运行时信息）。
  - `LlamaMonitor.exe --version`：打印 `LlamaMonitor 1.0.0`，退出码 0；
    不启动 Collector / FastAPI / Tray / DB。
  - `LlamaMonitor.exe --shutdown-existing`：向运行中的第一实例发送 Shutdown
    Named Event（`Local\LlamaMonitor.Shutdown`），等待单实例 Mutex 释放（≤10s）；
    优雅退出成功 = 0，超时仍运行 = 1；不启动任何组件。供安装器升级/卸载前调用。
  - PE 文件元数据（`version.py` 生成，`PyInstaller --version-file`）：
    FileDescription/ProductName = `LlamaMonitor`，ProductVersion = `1.0.0`，
    FileVersion = `1.0.0.0`，Company = `LlamaMonitor Project`（无虚构公司）。
  - Inno Setup 6 安装器（`installer/LlamaMonitor.iss`）：
    - 固定 AppId `{7E811DED-4947-495D-8F9C-1725CF459D43}`（永不更改）；
    - per-user（`{localappdata}\Programs\LlamaMonitor`）、无 UAC、仅 x64、英文；
    - 开始菜单 + 可选桌面快捷方式（默认不勾选）；Finish 可选 Launch（`skipifsilent`）。
    - 运行中升级：先优雅 `--shutdown-existing`，失败再 Retry/Cancel（不 taskkill、不 HTTP exit）。
    - **阻止降级**（DisplayVersion 比较）；autostart 仅当注册表值已存在时更新（不自动启用）；
    - 卸载默认**保留** `%LOCALAPPDATA%\LlamaMonitor`；可选 "Remove data" 任务
      （仅删固定目录，**从不**读取 `config.database.path`）；自定义 DB 路径永不删除。
    - WebView2 运行时检测（检测到即提示，不阻断——已有浏览器回退）。
  - 发布脚本 `scripts/build_release.py`（argparse：`--skip-tests` / `--portable-only` /
    `--require-installer`）：先跑完整测试，再 PyInstaller `--onedir`、
    Portable ZIP（`make_portable.py`）、Inno 安装器、`SHA256SUMS.txt`
    （`generate_checksums.py`，hashlib）、`release-manifest.json`（无 download_url）、
    以及 `validate_release.py` 校验。`build_release.bat` 一键入口。
  - 发布产物（`release/`）：`LlamaMonitor-1.0.0-win-x64.zip`、
    `LlamaMonitor-Setup-1.0.0-win-x64.exe`、`SHA256SUMS.txt`、`release-manifest.json`。
  - 生产依赖锁定（`requirements.txt` 全 `==`）、`requirements-dev.txt`（PyInstaller）。
  - `THIRD_PARTY_NOTICES.txt`（由实际锁定依赖生成，含本地 `static/echarts.min.js`）、
    `docs/RELEASE.md`、`docs/INSTALLER_TEST.md`、可选 GitHub Actions
    （`.github/workflows/release.yml`：Windows runner，tag/`workflow_dispatch`，
    仅 upload-artifact，无发布页面）。
- **数据库 schema 降级保护 + pre-migration backup（Phase 12）**
  - `PRAGMA user_version > CURRENT_SCHEMA_VERSION`：进入**只读 incompatible** 模式
    （不建表、不迁移、不降级、不写入），`/api/health` 报告 `incompatible`，
    UI 提示 "This database was created by a newer version of LlamaMonitor.
    Please upgrade the application."，修改类 API 返回 409。
  - **pre-migration backup**：既有库（打开前文件非空）在迁移前用 SQLite Backup API
    生成 `backups/pre_migration_vOLD_to_vNEW_TIMESTAMP.db` 并 `quick_check` 验证；
    验证失败则**放弃迁移**（库保持旧版本原样，incompatible 保护）。
    全新空库不生成。`pre_migration_*.db` 前缀隔离，不参与自动备份轮转。
- **数据可靠性与质量（Phase 11）**：counter reset 事件审计、监控缺口
  （server 离线 / 程序重启 / 系统睡眠 / 指标无效）与 `possible_token_loss` 标记、
  Monitoring Coverage、`PRAGMA quick_check` 健康检查与 protective mode、
  数据库自动/手动备份（创建后验证 + 轮转）。
- **Windows 集成（Phase 10）**：系统托盘、单实例（Named Mutex）、开机自启
  （HKCU Run）、优雅关闭、本地管理 API（loopback 限定）。
- **核心监控（Phase 1–9）**：llama-server 旁路指标、NVIDIA GPU（nvidia-smi 只读）、
  MTP 深度统计、按天 Token 历史、本地 SQLite（WAL + 版本化迁移）、
  本地 Dashboard（原生 HTML/CSS/JS + ECharts，无框架/无 CDN）、CSV 导出、
  九分区设置页、深色/浅色/跟随系统主题。

### 变更
- 生产依赖全部固定到确切版本（`requirements.txt`）。
- PyInstaller 保持 `--onedir`（`--version-file` 注入版本元数据）。

### 说明
- 许可证：本项目**尚无** LICENSE 文件（许可证选型待定）；第三方许可证见
  `THIRD_PARTY_NOTICES.txt`（标注 VERIFY 的条目发布前需人工确认）。
- 不自动更新、不在线查版本、不 Windows 服务、不 MSIX/MSI/NSIS/WiX（仅 Inno Setup 6）、
  不 winget manifest、不代码签名自动化、不遥测。
