# TokenMonitor 指标定义（Phase 14，1.1 增补）

> 本文档定义 Dashboard / API / 数据库里每个字段的**精确计算规则**。
> 源：`stats.py`（纯函数）+ `collector.py`（组装）+ `gpu_collector.py`（能耗）+
> `system_collector.py` / `llama_runtime_collector.py` / `hardware_sensor_provider.py`
> （1.1 系统 / Runtime / 硬件遥测，见 §8）。
> 规则与代码一一对应，任何行为以本文档 + 单元测试为准。

## 1. 采样与时间

- **轮询**：默认每 2s 抓取一次 `GET {llama_server}/metrics`（Prometheus 文本）
  （1.2 起全链路默认 2s；1.2 前默认 5s）。
- **时间戳**：`now = clock.now()`（Unix 秒，本机墙钟）。生产用系统时钟；测试可注入
  `FakeClock`。所有 daily 归属、48h 清理、覆盖率窗口都以此 `now` 为唯一时间源
  （AUDIT-ASYNC-005：`/api/daily` 的 cutoff 与 collector 同源，不再错位）。
- **daily 归属日期**：`local_date(now)`（本机 `YYYY-MM-DD`）。跨午夜的一轮，
  delta 归属**该样本时间戳**的日期（不是轮询发起时间）。

## 2. Counter delta 与 reset 检测（stats.counter_delta）

llama-server 重启会让 Prometheus Counter 归零重计。每个 Counter **独立**检测：

| 条件 | delta |
|---|---|
| `current is None`（本轮字段缺失） | `None`（展示 N/A；state 保持旧值） |
| `previous is None`（首次见到） | `0.0`（仅建 baseline，不当历史数据） |
| `current >= previous` | `current - previous` |
| `current < previous`（**判定为 llama-server 重启**） | `current`（整段当作本周期新增） |

- reset 触发 `counter_reset` 事件（每个 Counter 独立记录）。
- 缺失字段**绝不**当 0、**绝不**当 reset。

跟踪的 9 个 Counter（全名 → 短名）：
`prompt_tokens / cached_tokens / prompt_seconds / output_tokens /
predicted_seconds / n_decode / draft_tokens / accepted_tokens / draft_sequences`。

## 3. 派生速率

| 字段 | 公式 | 返回 None 的条件 |
|---|---|---|
| `prompt_tps` | `prompt_tokens_delta / prompt_seconds_delta` | 任一为 None 或秒 delta ≤ 0 |
| `decode_tps` | `output_tokens_delta / predicted_seconds_delta` | 同上 |
| `mtp_accept_rate` | `accepted_delta / draft_delta × 100` | `accepted` 为 None 或 `draft_delta` 为 0/None |

- **MTP 接受率是"接受 token / 草稿 token"的百分比**，不是"接受序列 / 草稿序列"。
- per-position 接受率（`spec_decode_num_accepted_tokens_per_pos_total`）每个 position
  是独立 Counter，同样独立 reset 检测；首次出现的 position 只建 baseline。

## 4. GPU 指标（gpu_collector）

- **能耗 `energy_wh`**：相邻采样功率的**梯形积分**
  `∑ (P_i + P_{i+1}) / 2 × Δt`（Δt 为两样本间隔秒 / 3600）。
  要求 `power_draw_w` 与 `prev_power` **都非 None**（AUDIT-WIN-002：
  上一轮 power 为 None 时不产生能耗段，不再用 0 填充）。
- **利用率 / 显存 / 温度 / 频率**：`N/A` / `Not Supported` 一律解析为 NULL（不猜 0）。
- **GPU 身份**：用 `nvidia-smi` 的 `gpu_uuid`（稳定）；`gpu_index` 仅显示
  （驱动/插拔会变）。

## 5. 数据质量（/api/data/quality）

- **monitoring_coverage_percent（监控覆盖率）**：
  当天**首有效样本 → 末有效样本**（若仍在监控则到 now）时间窗内，
  **无已知缺口**的秒数占比 × 100。
  ```
  coverage = 100 × (1 − 窗口内缺口秒 / 窗口总秒)   （窗口 ≤ 0 时 = 100）
  ```
- **这是"监控连续性"，不是"Token 统计准确率"**。覆盖率 100% 不代表 delta 精确，
  只代表窗口内没有已知断档。
- **gap_count**：当天缺口数（含未结束的 open_gap）。
- **possible_token_loss**：缺口期间核心 Counter 发生 reset，可能有不可恢复 token 丢失。
- **last_valid_sample_seconds_ago**：距最近有效样本的秒数（数据新鲜度）。

### 缺口（data_gaps）模型

- `source`：`llama` / `gpu` / `application`。
- `reason`：`server_offline` / `invalid_metrics` / `monitor_restart` /
  `system_pause_or_sleep` / `unknown`。
- 检测：
  - 离线轮（抓取失败）→ 开 `server_offline` 缺口；
  - 抓到 metrics 但核心 Counter 值无效（NaN/Inf/负值）→ `invalid_metrics`
    （样本不可信，按缺口计；恢复后该缺口闭合）；
  - 有效样本间 monotonic 间隔 > 阈值（默认 15s）且无离线轮 → `system_pause_or_sleep`
    （进程被系统挂起，墙钟跳变）；
  - 应用重启后首个有效样本补记 `monitor_restart`（仅当断档 ≥ 阈值）。
- 缺口**永久保留**（是历史数据可信度的一部分，不做 48h 清理）。

## 6. DB 写失败与 baseline（collector）

- 持久化在**单个事务**（state + daily + live + per-position + 48h 清理）。
- 事务失败 → 本轮不落盘、**保持旧 baseline**，下轮从旧 baseline 重算完整 delta
  （不丢不重）；记 `database_write_failure` 事件。
- 写失败恢复后记 `database_recovery` 事件。
- **"readonly database" 持续失败** → DB 健康置 `unavailable`
  （AUDIT-SEC-004，/api/health 同步反映），写入恢复后回到 `healthy`。

## 7. 数据库保留（见 docs/STORAGE_ESTIMATE.md）

| 表 | 保留 |
|---|---|
| live_samples / gpu_samples / system_samples | 48h（可配置） |
| monitor_events | 365 天 且 ≤ 100,000 行 |
| daily_usage / mtp_position_daily / system_daily | 永久 |
| data_gaps | 永久 |
| backup_history | ≤ 1,000 行 |

## 8. 1.1 新增指标（System / llama Runtime / 硬件传感器）

1.1.0 起新增三类遥测，口径如下（源：`system_collector.py` /
`llama_runtime_collector.py` / `hardware_sensor_provider.py`）。

### 8.1 系统监控（psutil，基础，故障隔离于 llama/GPU 采集）

- **CPU 使用率 / 内存 / 磁盘 / 网络**：psutil 直接读；`poll_interval_seconds`
  周期采样，历史 `history_interval_seconds` 落库。
- **CPU 能耗 `cpu_energy_wh`**：`power_w` 对 monotonic Δt 的梯形积分
  `∑ (P_i + P_{i+1}) / 2 × Δt / 3600`。与 GPU 能耗同口径。
  - 长 gap（monotonic Δt 超阈值）不积分（系统睡眠/挂起不累计假能耗）；
  - 跨午夜的能量按 `prev_wall`/`curr_wall` 所在日期**分段归属**
    （AUDIT-1.1.1 DATA-1111-006：与 GPU 对齐，不再整段归当日）。
- **组件功耗合计**：API 层相加 `CPU package power + 全部 GPU power_draw_w`；
  任一侧无数据 -> 合计 `None`（不猜 0）。

### 8.2 llama Runtime 遥测（/health /slots /props /v1/models，分频调度）

- **运行时状态**：`ready` / `unavailable`。**连续 5 次** health 抓取失败才
  判 `unavailable`（AUDIT-1.1.1 REL-1111-005 防抖；1.3.1 起与 Token 采集器 /
  前端 streak 的 OFFLINE_TOLERANCE=5 统一）；任一次成功立即复位。
- **Slot 槽位**（`/slots`，`is_processing` 区分忙/闲）：
  - 术语统一（见 docs/UI_TERMINOLOGY.md）：上下文窗口上限 / 输入 Token /
    缓存复用 Token / 已处理提示 Token / 输出 Token / 剩余输出 Token /
    缓存复用率 / MTP。
  - **空闲槽位的 per-request 字段是上一次请求的残留**（最长 ~10s 后更新），
    UI 淡化 + 注脚提示（AUDIT-1.1.1 BUG-1111-010），不当当前状态。
- **缓存复用率**（Slot 级）：`cached / (prompt + cached)` × 100 ——
  注意与历史"缓存复用率"（跨请求统计）口径不同；代码字段名区分，无歧义。

### 8.3 高级硬件传感器（LibreHardwareMonitor Bridge，可选）

- **严格只读**：Bridge 只 `Read()`，绝不 Set；GPU Provider 在 Bridge 侧禁用
  （GPU 由 nvidia-smi 负责，避免重复采集）。
- **Provider 不可用 -> 全部高级字段 = None**（UI 显示 `--`，绝不显示 0 冒充）。
- **Fan `control_percent`**：只有 LHM 真实提供 Control 传感器时才有值
  （绝不从 RPM / 假定 MaxRPM 推算）；0 RPM 不是错误。
- **传感器新鲜度**：值 > 30s 视为过期 -> 该字段 None（不返回陈旧读数）。
- **生命周期**：TokenMonitor 启动拉起（CREATE_NO_WINDOW），退出优雅终止
  （关 stdin -> 宽限 -> Terminate）；崩溃指数退避重启（2/4/8/16/30s 上限）；
  **挂死看门狗**：3 × 传感器周期无输出 -> kill 重启（AUDIT-1.1.1 REL-1111-009）；
  启动清理孤儿 Bridge 进程（AUDIT-1.1.1 BUG-1111-007）。

## 9. 1.3.2 新增指标（Strata 延迟直方图 / 硬件趋势 / llama Router）

1.3.2 起新增三类遥测（源：`prometheus_parser.py` / `strata_collector.py` /
`llama_runtime_collector.py`），口径如下。

### 9.1 Strata 延迟分位数（TTFT / ITL / E2E 的 P50/P95）

- **数据源**：`GET /metrics?format=prometheus`（vLLM 延迟 histogram 的
  `_bucket/_sum/_count` 分桶），**每 15s** 采样一次相邻 bucket delta。
- **bucket delta**：按 le 对累计值相减（Counter reset 感知：`curr < prev`
  则 delta = curr；首次采样只建基线不落库）。落库形态是**每桶区间 delta**
  （`bucket_interval_deltas`：`interval[le_i] = cum_delta[le_i] - cum_delta[le_{i-1}]`），
  只有 `delta > 0` 的桶写 `latency_histogram` 表（le 为 TEXT）。
- **分位数**：窗口内按 le 对 delta 求和，**用采集器已知完整 le 轴补零**
  （零 delta 桶不落库，不补零会丢桶下界），再经典 `histogram_quantile`
  线性插值（与 Prometheus 语义一致；负 delta 钳制 0；+Inf 不计入分母）。
- **ITL 是估计分布**：vLLM `inter_token_latency_seconds` 每请求只记一个
  **平均 token 间隙**（`decode_s / (output_tokens - 1)`），不是逐 token 采样——
  UI 必须标注"估计"（API 字段 `itl_is_estimate=true`）。
- **count = 0 的窗口 P50/P95 = null**（不是 0ms）。
- **时间桶时序（1.5.0 B3）**：`GET /api/strata/latency?series=true` 另返回
  `series`——`bucket_s = max(15, minutes)`（任意窗口恒 ~60 点），每桶
  `{t, p50, p95, count}`；无样本桶 `count=0`、p50/p95=null（前端断线，
  绝不插 0）。默认（不带参数）`series=null`，兼容旧响应形状。
- **llama.cpp 口径（B2）**：只有 Strata 写 `latency_histogram`（llama.cpp
  无 histogram 导出）；llama.cpp 的逐请求延迟只能用 `/api/throughput`
  样本的 `prompt_seconds` / `predicted_seconds` 近似（slot 侧口径，
  不是真正的 TTFT/ITL 分位数）。

### 9.2 Strata 主机硬件趋势（PCIe RX/TX / GPU / CPU / 内存）

- **数据源**：每 15s 把上一轮 `/metrics` 的 `hardware.live` 摘要落库
  `strata_hardware`（复用已抓数据，不发额外请求）；实时保留窗口内清理。
- **`server_local` 标注**：`/api/strata/hardware-trend` 返回 `server_local`
  bool，标注数据来自本机还是远程 Strata 主机（Strata 主机不一定是
  TokenMonitor 所在机器）。
- **PCIe 带宽**：`gpu_pcie_rx_mb` / `gpu_pcie_tx_mb`（MB/s）。Expert 卸载
  场景 RX 反映 CPU 内存 → GPU 的专家权重加载流量。
- **PCIe 链路**：`gpu_pcie_gen`（代际）/ `gpu_pcie_width`（通道宽度）/
  对应 `_max`（最大能力），UI 显示"实际（最大）"。

### 9.3 Strata 会话缓存 / Draft 加权接受率 / 引擎详情

- **Draft 加权接受率**：`Σ accepted / Σ offered`（跨请求加权），不是各请求
  接受率的算术平均（避免小样本请求扭曲均值）。来源：每请求
  `draft_tokens_offered/accepted` 求和（`aggregate_draft_stats`）。
- **每请求 Expert 字段**：`expert_hit_rate`（Expert VRAM 命中率，0-1）、
  `expert_pcie_share`（PCIe 份额，0-1）、`prefill_tok_s`（prefill 速度）
  ——均为**每请求原始值**，UI 不做跨请求加权平均。
- **`running`/`outside_slots`**：`outside_slots` 是 `running` 的**子集**
  （Slot 外处理），UI 显示真实总数并标注"（Slot 外 N）"，不再相加双计。
- **`waiting_total` = `waiting + queued`**（合并等待），`admitting` 保持
  独立语义不并入。
- **引擎详情**：`/metrics` engine 块白名单（expert_slots / kv_resident /
  batch_slots / batch_groups / spec / mtp_max / drafting / pool_workers /
  vram_free_mib / arena_mib / pcie_frac 等）。`kv` 可能是量化类型字符串
  （如 "int8"）或数字，`spec` 可能是字符串（如 "mtp"）或数字代码，UI 分别处理。
- **推测解码机制**（v1.6.1 §5）：UI 以 `drafting`（如 "mtp"/"dflash2"）判定机制，
  显示 MTP / DFlash2 / 其他（原样）/ 未知（缺失）；`mtp_max`/`lookup` 仅表深度（×N），
  不再按 spec/参数猜机制；`drafting_note` 供 tooltip 补充。

### 9.4 llama.cpp Router 多实例 + SSE + LoRA

- **Router 检测**：`GET /models` 返回**列表**且条目带 `status` dict ->
  Router 模式。selected = 第一个 `status.value == "loaded"` 的实例；
  变化时保持之前选择（若仍在列表）否则 None。
- **只读**：Router 模式 `/metrics`、`/props`、`/v1/models` 均带
  `model=<urlencoded id>&autoload=false`；**绝不** `GET /models?reload=1`、
  **绝不** POST /lora-adapters 或 slots（不触发加载/卸载）。
- **SSE 事件流**：`/models/sse` 受管单连接（asyncio 任务），指数退避重连
  1s→30s；事件按 `(event, model, status, stage_index, stage_value)` 去重；
  有界缓冲 `deque(maxlen=100)`。`progress.value` 是**阶段内** 0~1
  （不是整模型加载百分比），UI 显示"阶段 N XX%"。
- **LoRA**：`/lora-adapters` 只读 GET；UI 只显 basename + scale
  （完整路径只在本机 Diagnostics 可见）。
- **Server State 扩展**：`ready` / `loading`（Health 503 "Loading model"，
  不是不可达）/ `sleeping`（`is_sleeping` 字段）/ `auth_error`（401）/
  `degraded`（4xx/5xx）/ `unavailable`（**仅网络层失败**连续 5 次）。
  HTTP 层响应（4xx/5xx）计入服务异常，不累计"不可达"计数。
- **训练 vs 运行时上下文**：`n_ctx_train`（训练上下文）与 `n_ctx`
  （运行时上下文）并列展示（`/v1/models` meta）。

## 10. 1.3.3 实时口径（activity / 实时 TPS / 新鲜度 / 故障隔离）

1.3.3 起采集链路重构为 HOT 1s / WARM 2s / COLD 低频分层，`/api/realtime`
成为前端实时主入口。口径如下。

### 10.1 活动判定（activity）

- **Strata**（优先级，权威在前）：
  1. `/metrics.live`：`state ∈ {reading, generating}` 或 `running > 0` 或
     `outside_slots > 0` -> active（source `strata.metrics.live`，authoritative）；
  2. `/status.busy == true` -> active（source `strata.status`，secondary）；
  3. 明确 `live.state == "idle"` 且 `running == 0` 且 status 非 busy -> idle。
  **`/slots[].is_processing` 绝不参与活动判定**（只负责 Slot 数量/明细/辅助诊断）。
- **llama.cpp**（多源联合）：`llamacpp:requests_processing > 0` **或**
  任一 `/slots[].is_processing == true` -> active；**仅当两者皆 0 才 idle**；
  `requests_deferred > 0` = 排队中（`requests.queued`，独立于 active）。
  **绝不用** `predicted_*` / `prompt_tokens_seconds == 0` 判忙闲。
- **Prompt 处理是活动**：Strata `state="reading"`（generated==0，
  phase "reading the prompt"）与 llama `n_prompt_tokens_processed <
  n_prompt_tokens`（phase=prompt）都判 active——长 Prompt 处理期间
  UI 不再显示"空闲"。
- **stale 不翻 idle**：数据源失败轮保留上一轮 activity（source 加 `stale:`
  前缀、confidence=stale）；连续 <5 轮失败保留快照（1.3.1 容忍不变），
  >=5 轮才切离线表现。

### 10.2 实时 TPS（llama.cpp，/slots 计数器 delta）

- decode = Δ`n_decoded`/Δt；prompt = Δ`n_prompt_tokens_processed`/Δt
  （Δt 为 **monotonic** 间隔）；`Δt <= 0.05s` 本轮不计算（防除零）。
- **基线键 = (slot id, id_task)**：slot id 或 id_task 变化 -> 重设基线
  （不跨任务混算）；服务端重启（连续 >=5 轮离线）清零基线。
- 计数器倒退（Δ<0）-> 只重设基线，**绝不产出负 TPS**。
- 无新鲜 delta（首轮/任务刚开始）-> `null`（UI 显示 `--`，绝不假 0）；
  有新鲜 delta 时 `0.0` 是合法测量值（如 Prompt 处理期 decode=0）。
- 多 slot 同时活动按 slot 求和（总吞吐口径）。
- **实时 vs 平均**：`current_*_tps` = 上述实时值；`average_*_tps` =
  Strata 官方会话平均（`tok_s_mean`/`prefill_tok_s_mean`）或 llama 最近
  5 分钟 live_samples 窗口加权平均（与 `/api/throughput` 同口径）。

### 10.3 新鲜度（freshness）与四态

> **1.5.0 注**：本节四态（固定 2s/10s/30s）现仅对性能页 realtime badge
> 继续有效；GPU/历史/使用页徽标与后端域级/调度器新鲜度已收敛到统一五态
> 动态模型（3×/10× poll_interval），见 **§12**。HOT/COLD 口径与竞态防护
> 不变。

- `sample_timestamp` / `live_last_update` = **最近一次 HOT PATH 成功**
  取得实时数据的时刻（Strata=/metrics 成功；llama=/metrics 或 /slots
  任一成功）；COLD 任务（histogram/v1status/metadata）不推进它——
  低频端点卡住不影响"实时"新鲜度。
- 前端新鲜度四态（按 sample 的 age）：**实时**（<=2s）/ **轻微延迟**
  （2~10s）/ **数据延迟**（10~30s）/ **状态未知**（>30s 或尚无数据）。
  数据缺失绝不渲染成"空闲"。
- 竞态防护：`sequence`（单调样本序号）+ `sample_timestamp`；前端迟到旧
  响应（时间戳更旧，或同时间戳但 sequence 更小）不覆盖新数据。

### 10.4 端点健康与故障隔离

- 每端点独立 `{available, last_success, last_attempt, age_ms,
  consecutive_failures, last_error}`（`endpoint_state.py`）；
  一个端点失败绝不影响其它端点与实时链路（§29：单源失败后 active 保持
  active+stale，不翻 idle）。
- 错误分类：404/501→`unsupported`、401→`authentication_error`、
  429→`rate_limited`、5xx→`temporarily_unavailable`、超时→`timeout`、
  连接拒绝→`unreachable`、坏 JSON→`invalid_response`。
- 能力型错误（unsupported/auth/rate_limited）= **明确结果**：恢复探测按
  15s 节流（不 1s 狂刷已知 404 的端点）；瞬时故障（timeout/5xx/
  unreachable）保持正常节奏快速恢复。
- per-endpoint 超时：HOT 1.5s / WARM 3s / COLD 5s；HOT 内 /metrics 与
  /slots **并行**（asyncio.gather，独立超时/独立错误）——慢 /slots
  绝不阻塞 /metrics，反之亦然。
- 日志只在**状态变化**时输出（OK->ERROR / ERROR->OK / 连续失败 1/5/10/30），
  不逐轮刷屏。

## 11. 1.3.6 Strata Native Telemetry 口径

1.3.6 起 Strata 采集接入 `/v1/telemetry`（Schema 1，新模块
`strata_telemetry.py`），HOT 路径变为 **HOT A（telemetry，~1s）+ HOT B
（/metrics，~1s）双独立源**：各自 monotonic deadline 调度、独立超时、
独立错误状态、独立 Last Good Snapshot、Single Flight、互不阻塞、
各自新鲜即各自发布（不是 gather 等齐再发布，更不是串行）。

### 11.1 统一活动状态机（取代 10.1 的 Strata 分支）

九态输出：`unknown / unloaded / loading / idle / queued / reading /
generating / active_unknown_phase / draining`。服务生命周期
（unloaded/loading）与请求活动（idle/queued/reading/generating）
分别表示、互不覆盖。

活动信号（任一**有效且新鲜**即 active）：
1. `telemetry.work.active > 0`；
2. `metrics.live.state == "reading"`；
3. `metrics.live.state == "generating"`;
4. `metrics.live.running > 0`（**字段存在时**——新版单请求模式不返回
   running/outside_slots，缺失绝不转 0 参与判定）；
5. `status.busy == true`。

关键规则：
- 采样结合 `sampled_at` 与 `instance.id`；过期 busy 信号不永久保留。
- **只有新鲜的明确空闲数据才能确认 idle**；信号冲突/数据不足时输出
  `active_unknown_phase` 过渡态，等下一采样确认——绝不因 telemetry
  `work.slots=[]` 或 `request.state="admitted"` 判空闲/判排队。
- 所有页面（Overview/Performance/诊断）消费同一规范化 activity；
  Parser/Collector/前端禁止各自实现 busy 判断。
- legacy `/slots[].is_processing` 绝不参与活动判定（同 10.1）。

### 11.2 三种实时速率（禁止互相平均）

| 速率 | 主来源 | 备用 | 口径标注 |
|---|---|---|---|
| A 当前引擎生成速率 | `telemetry.rates.answer_tok_s`（窗口 `answer_window_s`，实测 2s） | `metrics.live.tok_s`（窗口 `tok_s_window_s`） | UI 每秒刷新但标注"引擎报告的 2s 窗口速率" |
| B 当前请求平均速率 | `metrics.live.tok_s_mean` | — | 不被已完成请求平均覆盖 |
| C 服务整体实时输出吞吐 | `telemetry.rates.output_tokens_server_counter` 差分 | — | 见下 |

C（Aggregate Output TPS）计算与约束：
```python
aggregate_output_tps = (counter_t - counter_t-1) / (sampled_at_t - sampled_at_t-1)
```
- `instance.id` 必须相同；counter 有效、有限、非负、**不下降**；
- Δt > 0 且 ≤ 30s；重复时间戳不计算；
- 服务重启（instance.id 变）清 Baseline；采样失败图表形成缺口；
- 首个采样不计算 TPS（null，UI 显示 `--`）；
- 官方 answer TPS 与 counter 差分 TPS 不完全一致是正常现象
  （统计窗口与采样时刻不同），**不平均**、不互相覆盖。

**数据源解耦（§10 根因）**：实时 TPS 曲线绝不用 completed totals delta
——`metrics.totals.output_tokens` 是已完成请求累计口径，Decode 全程
不变（实测 1427 恒定），而实时 counter 持续增长（1962→2486，
差分 ≈110 tok/s）。活动显示、实时曲线、历史 Token 用量三者独立。

### 11.3 Token 用量记账（不重复）

- daily_usage 主来源仍是 `metrics.totals.{prompt_tokens, reused, output_tokens}`
  （已完成请求累计）：`input = prompt - reused`；`cached = reused`；
  `logical = prompt + output`；`compute = input + output`。
- 实时输出 counter 增量**绝不**与 completed totals 增量同时累计进
  daily_usage（否则请求完成时重复入账）；含进行中请求的用量预览
  独立展示（当前请求已生成 / 进行中输出 / 已完成累计三行分开）。
- 持久化 Baseline 保持事务一致性；写库失败不推进 Baseline。

### 11.4 Prefill 进度与当前请求复用

- Prefill 进度 = `live.prompt_read / live.prompt_total`（实测
  43451/70040 = 62.04%）；`prompt_read` 连续多秒不变但 `elapsed_s`
  更新时**不判空闲、不插值伪造进度**；`prefill_tok_s_mean` 是引擎
  报告的平均速度，不是按最近一秒强算的瞬时速度。
- 缓存复用场景核对 `prompt_read/prompt_total` 范围：逻辑 Prompt 总量
  （prompt_tokens）与实际新处理 Token（prompt_tokens - reused）不混用。
- 当前请求复用率 = `live.reused / live.prompt_tokens`（实测
  71466/71702 = 99.67%）——**当前请求口径**，不是服务生命周期累计
  复用率。

### 11.5 请求生命周期与去重

- 事件去重键 = `instance.id + event.seq`；请求关联键 =
  `instance.id + request.id`。事件可计算：排队时间（queued→admitted）、
  准入时间、首引擎 Token 耗时（`first_engine_token_s`，**不得宣称是
  客户端网络端到端 TTFT**）、完成时间、生命周期、完成结果
  （finished.outcome）。
- 官方保留 128 条事件、每次返回最新 32 条；检测 seq 缺口时标记
  `history_incomplete`，**不补造遗漏事件**；已处理事件不重复写入。
- `metrics.requests[].time` 是请求**开始**附近时间（实测确认），不是
  完成时间；完成时间优先 `finished.at` 事件，无事件时
  `time + duration_s` 作**明确标记的估计值**。
- per-request 增强字段：`first_engine_token_s`、`prompt_read`、
  `reused/prompt_tokens` 复用率、`ram_blobs`、`file_blobs`、`file_mb`
  （单位按来源确认）、MTP 接受率 = `drafts_accepted/drafts_offered`
  （实测 774/1157 = 66.90%）、`hit_rate`（Expert VRAM，实测 0.962）、
  `pcie_share`。

### 11.6 来源优先级（冲突时按此取数）

| 数据 | 首选 | 说明 |
|---|---|---|
| 实例身份 | Telemetry | instance.id/boot_time |
| 模型加载 | Telemetry / Health | model.loaded |
| 活动请求数 | Telemetry | work.active |
| 当前推理阶段 | Metrics | live.state/phase |
| Prompt/Decode 进度 | Metrics | prompt_read/generated |
| 当前引擎速率 | Telemetry | rates.answer_tok_s |
| 请求平均速率 | Metrics | live.tok_s_mean |
| 整体实时输出吞吐 | Telemetry counter 差分 | §11.2-C |
| 已完成 Token 用量 | Metrics totals | 记账唯一来源 |
| 请求关联 | Telemetry activity + Metrics requests | request.id |
| Expert/Draft | Metrics | requests[]/engine |
| Conversation Cache | Metrics | conversation_cache |
| 选中 GPU | Telemetry topology | selected_devices（配置口径） |
| 每卡传感器 | Telemetry devices[] | Bytes/百分数/℃/W |
| PCIe 实际吞吐 | Metrics hardware | gpu_pcie_rx/tx_mb |

必须区分来源、采样时间（server_sampled_at 远端 Unix 秒，不假定时钟
同步；本地 Age 优先 monotonic receipt age）与新鲜度。

### 11.7 服务重启与生命周期识别

- `instance.id` 改变 = HTTP 服务实例改变：清旧请求关联、实时速率
  Baseline、事件游标与不兼容瞬时态；**历史数据库不清空**。
- `engine.gen` 改变 = 引擎重新加载（不一定整体重启）。
- `totals.since` 改变 = 统计周期变化（Counter Reset 安全处理）。
- Provider 切换丢弃旧任务迟到返回（绑定 Provider Generation/
  Server Identity）。

### 11.8 故障隔离与新鲜度（Telemetry 增补）

- 每端点独立：last_attempt / last_success / last_valid_sample /
  consecutive_failures / http_status / duration_ms / error_type /
  capability / skipped_polls / 实际轮询间隔（§33 诊断）。
- Telemetry 失败 + Metrics 正常：继续显示 Metrics 实时推理状态；
  Metrics 失败 + Telemetry 正常：继续显示 Activity + Native Rate，
  Metrics 专属数据（进度/专家缓存）标陈旧；双失败：保留最后成功数据
  并显示延迟；超 TTL：**状态未知/监控断开，绝不显示空闲**。
- Telemetry 错误分类：404→旧版兼容回退（legacy 路径保留）；
  401/403→鉴权失败，**不通过自动降级绕过鉴权**；Schema 不兼容→
  明确报告，不猜测结构；Timeout/500→暂时失败（15s 节流重试），
  不永久判为不支持。一次失败不刷新 last_success；读缓存不刷新
  sample_timestamp；旧响应不覆盖新响应。
- HTTP 防护：持久化 httpx.AsyncClient、keep-alive、有界连接池、
  单接口超时+整体 deadline、流式读取限 2MiB、拒绝非有限数值、
  验证 JSON 根结构、禁止无限重试、loopback 不走本机代理、API Key
  不进日志/浏览器响应；数量边界 devices≤16 / slots≤64 /
  active requests≤50 / recent≤50 / events≤32 / stages≤16。

### 11.9 可选能力（不显示空白卡片）

- 批处理/流水线：`quality.batch_window_rows/stage_in_flight/per_device/
  placement` 单请求模式下多为 unavailable——按可选解析，unavailable
  不渲染大卡片；用户无需为此改推理参数；未来开启 batch_telemetry
  按真实数据展示。Stage In-flight 是主机侧阶段时间比例，**不等于
  GPU Kernel Utilization**；batch sample 超过 5s 不作实时值。
- 磁盘会话缓存：`disk_on=false` 时隐藏磁盘详情（不显示零值大卡片）；
  `budget_mib`（64GiB）是预算不是已用 RAM。
- `expert_slots/experts`（7092/10240）是**配置槽位比例**，不得命名
  为实际实时专家命中率。
- Prometheus（0.1.77 实测仅 TTFT/ITL/E2E 三个 Histogram）：不假设
  其它存在；Bucket Delta 窗口 P50/P95；ITL 标注为请求平均 Token 间隔
  估计分布；缺失指标不显示 0；独立低频采集（≥15s）不阻塞 HOT。

### 11.10 live_samples 同名字段跨后端口径对照（1.5.0 A3）

`live_samples` 的下列三个字段在 Strata 后端与 llama.cpp 同名不同义，
UI 统一按「存在才显示 / NULL 显 --」消费；此处显性化差异，避免跨后端
对比误读：

- `kv_cache_usage_ratio`：llama.cpp = `/metrics` 的
  `llamacpp:kv_cache_usage_ratio`（0~1 gauge，无指标则 NULL）；**Strata
  无该指标来源，恒 NULL**（strata_collector live_row 硬编码 None）——UI
  按「存在才显示」隐藏，不显示 0。
- `busy_slots`：llama.cpp = `llamacpp:n_busy_slots_per_decode`（槽位口径）；
  Strata = telemetry `work.active`（回退 `live.running`），即**活跃请求数**
  ——Strata 无 per-slot is_processing 来源，1 请求 1 槽口径下与
  `requests_processing` 数值相等；不表示槽位占用率。
- `context_max`：两后端均为**静态配置**（model_info.context_window；llama
  侧为 /props n_ctx），是上下文窗口上限而非运行时占用值；运行时占用由
  /api/realtime 的 `current_context` 另算（Strata = live prompt+generated
  / 窗口，1.3.4 起）。

## 12. v1.5.0 统一数据新鲜度（域级 freshness / 调度器 staleness / LM.fresh）

1.5.0 把此前碎片化的新鲜度判定（§10.3 前端四态、GPU 卡 3x 硬编码、历史页
独立阈值）收敛为**一套五态模型 + 三处消费端**。判定规则全端一致：

| status | 判定 | 语义 |
|---|---|---|
| `fresh` | age <= 3 × poll_interval | 实时 |
| `delayed` | 3× < age <= 10× | 延迟（保留最后有效值 + 标注年龄） |
| `stale` | age > 10× | 数据已过期（Last Known Values） |
| `unavailable` | 无样本 / age 缺失 | 无数据（离线时 UI 标「服务器不可用 · 历史值」） |
| `unknown` | poll_interval 未知（<=0/缺失）或从未运行 | 状态未知 |

核心语义（`server.py:_domain_freshness`，:1728）：**HTTP 成功 != 数据已更新**
——`source_timestamp` 取窗口内最近真实样本时间，绝不用当前时间覆盖采样时间；
`age_ms` 始终表达数据年龄。

### 12.1 域级 freshness 对象（9 字段）

`/api/gpu/live` 与 `/api/system/live` 响应附 `freshness`：
`source_timestamp` / `received_at` / `last_success_at` / `last_attempt_at` /
`age_ms` / `sample_sequence` / `consecutive_failures` / `last_error` /
`status`。采集器停用（gpu/system enabled=false）时返回空 rows →
`status="unavailable"`。字段形状由 `scripts/ui_audit_150.py` B 组断言。

### 12.2 调度器任务 staleness（/api/scheduler/audit）

每任务 `staleness` 复用同一五态（按 `last_run_at` 与该任务 interval）。
注册表自管任务（gpu-poll/system-poll 等）读 entry 自身 `last_run_at`；
provider 组件任务（strata-*）不经注册表 work 包装器，回退读
`DeadlineScheduler.last_run_at`（1.5.0 起每轮记录），`runs` 同步回退
`round_count`。oneshot 任务与从未运行的任务 → `unknown`（预期，非故障）。

### 12.3 前端 LM.fresh（app.js，统一助手）

`LM.fresh.state(ageMs, intervalS)` 与后端同规则（unavailable/unknown 前置
判定，iv=max(1,interval)）；`label`：实时/延迟/数据已过期/无数据/状态未知；
`css`：live/slow/stale/offline/unknown。消费端：GPU 卡徽标、历史页、
使用页 `#usageFreshness`（renderUsageFreshness：实时 · X / 数据延迟 · X，
离线 → 「服务器不可用 · 历史值」）。

**例外（有意保留）**：性能页 realtime badge（renderFreshnessBadge）维持
§10.3 的 1s 域四态文案契约（实时/轻微延迟/数据延迟/状态未知，固定
2s/10s/30s 阈值）——该 badge 面向 1s 高频域，固定阈值更直观；§10.3 仅对
它继续有效，其余页面一律走 LM.fresh 动态阈值。

## 13. 1.6.0 第十二步专项核验增补（Token 单位 / 公式 / 上下文字段 / 对账）

### 13.1 Token 显示单位（1024 进位）

所有 Token 显示缩写一律 **1024 进位**：1K=1024、1M=1048576、
1G=1073741824、1T=1099511627776。唯一实现点：
`static/js/formatters.js formatTokenCount`（全应用 71 个调用点：卡片/
图表轴/tooltip/详情）与 `desktop.py _format_tokens`（托盘/通知）——
同表同语义。小数一律 **floor** 到 2 位并去尾零：1048575 显示
1023.99K（绝不因格式化造成「满载」假象）；<1024 原样整数。
**DB/API/计算/排序/筛选/百分比/分桶/导出全部保持精确整数**——缩写
只发生在展示层，禁先缩写再计算、禁对历史数据换算。
刻意不改动（各自规则，禁机械替换 1000）：参数量（`/1e9`+"B"）、
功率（kW）、频率（GHz）、时间轴（ms→s）、网络、计费——仍 1000 进位。
钉扎：check_frontend acceptance12-1（18 值对照表）+
tests/test_token_units.py（desktop 对照表/边界/分桶核验）。

### 13.2 Token 公式与跨轮对账

- 总输入 = 新计算（prompt_tokens）+ 缓存复用（cached_tokens）
- 逻辑总量 = prompt + cached + output —— **MTP 接受 Token 已含在
  output 内，不得再次计入**（_with_derived 结构保证）
- 计算总量 = prompt + output
- 复用率 = Σcached / Σ(prompt+cached)（区间 = 分子总和/分母总和，
  禁止对每日百分比做算术平均——get_summary_aggregates 全表 SUM）
- MTP 接受率 = Σaccepted / Σdrafted（加权同规则；draft=0 → None）
- 来源语义：**llama.cpp** `prompt_tokens_total`=实际处理（不含缓存）、
  `prompt_tokens_cached_total`=复用；**Strata** `totals.prompt_tokens`=
  **含缓存总量**、`totals.reused`=复用、`totals.output_tokens`=生成。
- Strata 跨轮对账（12 步③）：字段分批更新（输入先/缓存先）使逐轮
  new_prompt=Δprompt−Δreused 出现负值；每日累加**原始记录负修正**
  （旧版 max(0,·) 丢弃修正 → 重复累计：场景 B 逻辑 7680、应 4608）。
  原始累加后 telescoping 成立：Σ(Δprompt−Δreused)=Δprompt_total−
  Δreused_total，同起点终点在上报顺序/采集频率不同下终态一致。
  live_samples.prompt_delta 保留负值（诚实展示）。跨午夜：修正落在
  到达日（两日合计守恒）。钉扎：
  tests/test_strata_token_reconciliation.py（13 用例）。
- 取消/失败/思考/工具调用/视觉/多轮请求：计入累计 totals（服务级
  Counter 已包含）；无独立「取消 Token」来源，不凭空推算。

### 13.3 上下文语义字段表（12 步④/⑤）

| 概念 | 字段 | 来源 | 备注 |
|---|---|---|---|
| 训练上限 | n_ctx_train | llama.cpp /props | 理论上限，非运行上限 |
| 服务配置上限 | max_context | Strata /health·engine；llama /props n_ctx | 9091 实测 1048576 |
| 单 Slot 实际上限 | n_ctx | /slots 每 Slot | 运行时实际上限 |
| 当前输入 | n_prompt_tokens | /slots | Slot 当前上下文占用（滑动窗口/压缩后语义，非累计） |
| 当前已生成 | n_decoded | /slots 顶层或 next_token | §12-⑤ 规范化 |
| 当前序列长度 | n_prompt_tokens + n_decoded | 计算 | 概览进度条/Slot 表 |
| KV 实际占用 | kv_cache_usage_ratio | llama.cpp | Strata 恒 NULL（UI 隐藏） |
| KV Resident 容量 | kv_resident | Strata engine | 9091 实测 32768——**非**运行上限 |
| 历史最大观测 | n_tokens_max | llama.cpp | **非**当前上下文；**非**生成预算（§12-⑥ 删除回退——历史峰值≠允许输出） |
| 当前剩余生成预算 | n_remain | next_token（回退顶层 n_remain/n_remaining，§12-⑤） | 本请求还能生成多少；**非**最大允许输出 |
| 单请求允许输出上限 | max_tokens（n_predict） | /slots params / 请求参数 | 请求级配置；缺失→null（不回退 n_tokens_max，§12-⑥） |

Slot 字段规范化（server.py `_slot_field`）：顶层优先（=0 是合法值——
decode 未开始，与 collector._update_slot_tps 语义一致）；回退
next_token（对象，或数组中带该字段的首个 dict 元素）；缺失/null/
非数字（bool/str）→ None（前端 --，不伪造 0）。应用点：
current_context、_slots_public、/api/llama/slots 载荷（保证顶层
n_decoded/n_remain）。多 Slot 并发：单活跃 Slot 才出 usage，多 Slot
保持 busy 显示。钉扎：tests/test_slot_normalization.py（15 用例）。

### 13.4 上下文百分比与分桶边界（12 步⑥）

- `ctxPercent(used, limit)` = min(100, used/limit×100) 全整数除法；
  limit≤0/缺失 → NA；`ctxLevel`：≥95 crit / ≥85 warn / 其余 ok
  （概览进度条与性能页 Slot 表统一阈值来源）。
- `formatCtxPct(used, limit)`（§12-③ 显示文本）：仅 used>=limit 显
  「100%」；接近上限 floor 到 2 位小数（1048575/1048576 → 「99.99%」，
  防 toFixed 舍入满载假象）；缺失/limit≤0 → NA。
- 分子分母同 Slot（§12-④）：当前序列长度与其 n_ctx 必须来自同一
  Slot（`_slotMaxSeq`）——空闲 Slot 排首位不污染分母；多 Slot 取
  最大序列 Slot 的窗口，每 Slot 独立占用看 Slot 表。
- 分析页上下文分桶 CTX_BUCKETS：[lo,hi) 左闭右开（0-2K/2K-8K/8K-32K/
  32K-64K/64K-128K/128K-256K/256K-512K/512K-1M/1M+），缺失
  prompt_tokens 不归任何桶；空桶不输出。
- 未知 → `--`，真实 0 → `0`（不得混淆）。
- 钉扎：check_frontend acceptance12-6 + tests/test_token_units.py
  边界值全集（0/1/999/1000/1023/1024/1025/…/1048575/1048576/十亿级）。

### 13.5 真实数据对账结论（12 步⑦，9091 只读观察）

三层对比（30s 静默窗口 + fire A/B 请求）：

- **写入层（daily_usage）Δ == 原始层（9091 totals）Δ 精确一致**
  （cached 464078==464078、output 540==540、new 517==ΔP−ΔR）——
  公式 1/2 成立。
- **state 基线 == totals 精确一致**（43199641/40553829/352541）——
  基线链连续（venv stub 父+真儿子架构确认单写者）。
- 解析层（live_samples 逐轮 delta）Σ 在精确窗口下 == 净变化；上游
  Strata 为**批量 flush**（~35-70s 一条大行 + 中间全零），窗口边界
  artifact 可解释单行级差异（527834 ≈ 530827 单行）。
- 逐请求（request_id join）：8912 perf_requests 行 == 9091
  requests[] 原始（B：2623/2623+0/60/length 精确一致）；perf_requests
  列为 prompt_tokens/prompt_new/cached_tokens（无 prompt_total/reused
  列——读取方字段名注意）。
- 刚完成的请求（B）不在即时快照 = 采集延迟 ≤2s（下轮出现）——非 bug。
- 9091 存在外部并发流量（74730/73625 token 请求、复用率 95%+）：
  live 段反映并发请求之一，阶段采样受扰动；逐请求对比不受影响。
- 同一 prompt 37s 内二次 fire 未命中 Strata 缓存（B reused=0）——
  缓存策略在 Strata 侧，非记账问题。
- 托盘/历史页：托盘走同一 daily 行源（_format_tokens 1024 ✓）；
  gaps/events 与本轮无关。