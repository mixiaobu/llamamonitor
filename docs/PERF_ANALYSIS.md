# 性能分析说明（PERF_ANALYSIS）

> 1.4.0 新增；1.4.1 统计增强；1.4.2 请求级筛选 / 基线对比 / 配置时间线 /
> 推理质量观测。本文说明"性能分析"页的数据来源、口径与使用方式；
> 指标口径的权威定义见 [METRICS_DEFINITIONS.md](METRICS_DEFINITIONS.md)，
> 后端实现见 `strata_perf.py`（聚合在 `compute_stats`），存储见 `db.py`（schema v11）。

## 功能概览

性能分析页把 llama.cpp 实例的**生效推理配置**与**请求级性能历史**长期留存，
用于回答"这组参数和那组参数相比，实际请求表现差多少"：

1. **配置档案**——从 Strata 遥测采样自动归档的推理配置指纹集合；
2. **请求级历史**——每个请求的 Decode 吞吐、首 Token 延迟、排队、草稿接受率等；
3. **双档案对比**——勾选两份档案，逐参数 + 逐性能指标对比差异（含可比性提示）；
4. **性能报告**——一键生成 Markdown 报告并导出（1.4.1 起含分桶/相关性/异常/能效）；
5. **统计口径**——服务端对筛选窗口内全量行聚合（中位数/P95/相关性），
   分页表格只用于展示，不参与统计。
6. **配置时间线**（1.4.2）——配置指纹变化事件流（启动/轮询/重连/回填），
   帮助解释跨窗口性能差异；
7. **基线对比**（1.4.2）——选定档案时，报告附同窗全量基线的指标对照。

数据流：Strata 遥测采样（`strata_collector.py`）→ `strata_perf.py` 提取/
规范化生效参数并计算配置指纹 → 写入 `perf_config_profiles`（按指纹去重）与
`perf_requests`（按 server+instance+request 去重）→ `/api/perf/*` 端点 → 前端
`static/js/perf.js` 渲染。

## 配置档案（perf_config_profiles）

- **来源**：每次 Strata 采样携带的生效参数（`extract_config`）经数值规范化
  （`_norm_spec`：采样值字符串→数值，剔除易变项）后计算**配置指纹**
  （`config_fingerprint`，稳定短哈希）。同指纹只记一条档案（`UNIQUE(server_id, fingerprint)`），重复命中仅刷新
  `last_seen`——**无采样次数字段**（E6 勘误：旧文档「累加采样次数」与表结构不符）。
- **档案字段**：指纹、生效参数 JSON、首次/最近出现时间
  （生效窗口）、引擎版本、可编辑的**名称**与**备注**。
- **编辑**：`PUT /api/perf/configs/{id}/meta`（仅 loopback 可写）；
  名称留空时前端回退显示 `档案 #序号`。
- **请求归属**：请求行按 `start_ts` 回退映射到档案——请求发生时最近一次
  生效的档案；无法确定为 `null`（前端显示"未知配置"）。

## 请求级历史（perf_requests）

- **去重键**：`(server_id, instance_id, request_id)`，同一请求重复上报不重复入库。
- **字段**：开始时间、配置档案外键、Decode tok/s、首 Token 延迟（s）、排队
  时间（s）、草稿 offered/accepted、缓存命中率、输出 Token、新增 Prompt Token 等。
- **查询**：`GET /api/perf/requests`，参数 `server`、`start`/`end`、
  `limit`/`offset`（分页）、`profile_id`（档案筛选，非法值返回 422）、
  `finish`（stop/length/aborted）、`instance_id`、`reuse`（fresh/reused，按
  `cached_tokens>0` 判定）（1.4.2）；按 `start_ts` 倒序。
- **CSV 导出**：`GET /api/perf/requests.csv`——与 JSON 端点相同的筛选，
  **不分页**（全量），供离线分析。
- **推理质量列**（1.4.2）：`reasoning_recoveries`（思考恢复次数）与
  `reasoning_repeat_coverage`（重复内容覆盖率）——**引擎行为观测，不是
  回答正确性判定**；引擎未上报时保持 NULL（前端显示 —，不造 0）。
- **历史回填**（1.4.2）：对保留窗口内缺失的请求行补拉，减少监控重启造成
  的请求历史空洞。三个触发点（E7 勘误：旧文档「一次性」与周期任务自相矛盾）：
  启动一次性（`source=startup`）、重连后一次（`source=reconnect`）、
  **每 5 分钟周期兜底**（`PERF_BACKFILL_INTERVAL=300s`，COLD 任务，
  `source=backfill`）；`_perf_backfill_running` 防重入。
- **时间范围**：24 小时 / 7 天 / 30 天 / 全部 / **自定义**（1.4.1：起止
  日期，结束日含全天；起>止自动对调）。请求历史、统计、CSV 与报告全部
  遵守同一范围。

## 统计口径与聚合（1.4.1）

所有统计由服务端 `GET /api/perf/stats` 对筛选窗口内**全量**请求行计算
（`strata_perf.compute_stats`，纯函数、可单测），前端分页加载仅用于展示：

- **样本数**：每个指标单独计数（缺失值不参与，绝不补默认）；
- **分位数**：均值 / 中位数 / P95（线性插值，与 numpy 默认定义一致）/ 最小 / 最大；
- **加权草稿接受率**：`sum(drafts_accepted) / sum(drafts_offered)`——跨请求
  加权，而非各请求接受率的算术平均；
- **上下文长度分桶**（1.4.2 细化为 9 桶；E5 勘误：旧文档桶边界与
  `strata_perf.CTX_BUCKETS` 不符）：按 `prompt_tokens` 分
  `0-2K / 2K-8K / 8K-32K / 32K-64K / 64K-128K / 128K-256K / 256K-512K /
  512K-1M / 1M+`（区间 `[lo, hi)`，上界不含，空桶不输出）；缺失 prompt
  长度的请求不归桶；
- **草稿覆盖率**（1.4.2）：`valid_rows / 窗口总行数`——offered/accepted
  缺失或非法（负数、accepted>offered）的行不计入接受率分子分母，但计入
  覆盖率分母，避免"高接受率 + 低覆盖"被掩盖；
- **相关性**：4 组 Pearson r（草稿接受率 vs Decode、缓存复用率 vs Prefill、
  专家命中率 vs Decode、PCIe 占用 vs Decode）。有效样本 <3 或任一侧无变化
  时返回 `null`（前端显示"—"，**不硬造数字**）；判读只表述"当前样本内的
  线性相关"，**相关不等于因果**；
- **异常与稳定性**：结束原因分布、零输出 / 零速请求数、首 Token >10s 离群、
  非 stop 结束计数；小上下文（<32K）首 Token >10s 单独计数
  （`ttft_outliers_small_ctx`，1.4.2——此类请求通常不是 prefill 慢）；
- **同窗基线**（1.4.2）：`/api/perf/stats` 选定 `profile_id` 时额外返回
  `baseline`——同一时间窗、同筛选、**不限档案**的全量聚合（含当前档案
  自身）；未选档案时 `baseline=null`；
- **硬件与能效**：近 24h Strata 遥测的 GPU 功率 / 显存均值与峰值；能效
  估算 = 报告范围输出 Token ÷（窗口平均功率 × 时长），为**粗估**（未接
  墙插功率计，实际随负载变化）；无功率遥测时明确"不可估算"，不以配置值反推；
- **截断**：统计上限 50000 行，达到上限时 `truncated=true`，前端与报告
  明确提示"统计基于最近部分"。

## 双档案对比

- 在档案列表勾选**至多两份**档案（第三份勾选会提示"最多对比两份档案"）。
- 对比表只列出**两份档案都声明过的键中值不同者**，外加**单侧缺失的键**
  （缺失侧标"—"）；键按中文显示名排序展示（模型、上下文窗口、KV 缓存类型、
  投机 Token 数、Prefill 级数、专家槽位等，见 `perf.js` 的 `CFG_LABELS`）。
- **性能对比表（1.4.1）**：同一筛选范围内的服务端聚合指标 A/B/Δ%——
  样本数、Decode 均值/中位/P95、首 Token 均值/P95、排队均值、加权接受率、
  **草稿覆盖率（1.4.2）**、命中率、输出 Token、缓存复用率。
- **可比性提示**：样本数 <5 时明示"仅供参考"；两份档案模型或引擎版本
  不同时明示"差异不完全由参数导致"；并固定提示"相关不等于因果：两个
  窗口的负载、上下文长度与并发可能不同"。

## 性能报告

- 报告为 Markdown（1.4.2 结构），包含：
  1. **摘要**——输出 Token 总量、缓存复用率、加权接受率、Decode 与首
     Token 的均值/中位/P95、排队均值；
  2. **按配置性能**——每档案样本数、生效窗口、Decode 均值/中位/P95、首
     Token、接受率、**草稿覆盖率**、命中率、输出 Token、缓存复用率
     （n<5 明确提示）；
  3. **上下文长度分桶**表；
  4. **相关性分析**表（r + 有效样本 + 强弱判读 + "相关不等于因果"注）；
  5. **异常与稳定性**（结束分布、零输出/零速/首 Token 离群、小上下文
     TTFT 离群）；
  6. **基线对比**（1.4.2，选定档案时）——当前档案 vs 同窗全量基线的
     指标对照（比率类以 pp 计），明示基线含当前档案自身；
  7. **配置时间线**（1.4.2，最近 20 条变更）；
  8. **硬件与能效**（近 24h 功率/显存 + Token/kWh 粗估；缺遥测如实说明）；
  9. **调优参考**——仅基于当前真实统计的条件性建议（最优/最差档案与主要
     参数差异、相关性判读、异常排查建议、低样本警告），并固定声明
     "未主动发起任何基准测试；参数对比未控制变量"；
  10. **配置档案明细**——指纹、生效窗口、全部生效参数、备注。
- 页内预览用极简 Markdown→HTML 渲染（不引入第三方库）；导出文件名为
  `tokenmonitor-perf-report-<YYYY-MM-DD>.md`。

## API 一览

| 端点 | 说明 |
| --- | --- |
| `GET /api/perf/configs` | 配置档案列表（含指纹/生效窗口/名称/备注/参数；无采样次数字段） |
| `PUT /api/perf/configs/{id}/meta` | 编辑名称/备注（仅 loopback；**无独立 GET meta 端点**——E4 勘误，单档案信息包含在列表响应中） |
| `GET /api/perf/requests` | 请求历史（分页 + 服务器/时间窗/档案/结束原因/实例/复用筛选） |
| `GET /api/perf/requests.csv` | 请求历史全量 CSV（同筛选，不分页） |
| `GET /api/perf/stats` | 1.4.1：同筛选服务端全量聚合（分位数/分桶/相关性/异常/档案分组；上限 50000 行 + truncated 标志）；1.4.2：选定档案时附同窗 `baseline` |
| `GET /api/perf/config-events` | 1.4.2：配置事件时间线（ts 倒序；`limit` 1..5000，默认 500） |

## 存储与迁移

- `db.py` **schema v10**（1.4.0）：新增 `perf_config_profiles` 与
  `perf_requests` 两张表及索引（`server_id+first_seen`、`server_id+start_ts`、
  `profile_id`）。
- `db.py` **schema v11**（1.4.2）：`perf_requests` 新增
  `reasoning_recoveries` / `reasoning_repeat_coverage` 两列（旧行保持
  NULL）；新增 `perf_config_events` 表（配置事件时间线）。
- 旧库启动时自动执行 `CREATE TABLE IF NOT EXISTS` 迁移，**历史数据不变**；
  迁移规则与备份策略见 [DATA_RELIABILITY.md](DATA_RELIABILITY.md)。
