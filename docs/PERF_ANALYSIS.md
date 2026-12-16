# 性能分析说明（PERF_ANALYSIS）

> 1.4.0 新增。本文说明"性能分析"页的数据来源、口径与使用方式；
> 指标口径的权威定义见 [METRICS_DEFINITIONS.md](METRICS_DEFINITIONS.md)，
> 后端实现见 `strata_perf.py`，存储见 `db.py`（schema v10）。

## 功能概览

性能分析页把 llama.cpp 实例的**生效推理配置**与**请求级性能历史**长期留存，
用于回答"这组参数和那组参数相比，实际请求表现差多少"：

1. **配置档案**——从 Strata 遥测采样自动归档的推理配置指纹集合；
2. **请求级历史**——每个请求的 Decode 吞吐、首 Token 延迟、排队、草稿接受率等；
3. **双档案对比**——勾选两份档案，逐参数对比差异；
4. **性能报告**——一键生成 Markdown 报告并导出。

数据流：Strata 遥测采样（`strata_collector.py`）→ `strata_perf.py` 提取/
规范化生效参数并计算配置指纹 → 写入 `perf_config_profiles`（按指纹去重）与
`perf_requests`（按 server+instance+request 去重）→ `/api/perf/*` 端点 → 前端
`static/js/perf.js` 渲染。

## 配置档案（perf_config_profiles）

- **来源**：每次 Strata 采样携带的生效参数（`extract_config`）经数值规范化
  （`_norm_spec`：采样值字符串→数值，剔除易变项）后计算**配置指纹**
  （`config_fingerprint`，稳定短哈希）。同指纹只记一条档案，累加采样次数。
- **档案字段**：指纹、生效参数 JSON、采样次数、首次/最近出现时间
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
  `limit`/`offset`（分页）、`profile_id`（档案筛选，非法值返回 422）；
  按 `start_ts` 倒序。
- **CSV 导出**：`GET /api/perf/requests.csv`——与 JSON 端点相同的筛选，
  **不分页**（全量），供离线分析。

## 双档案对比

- 在档案列表勾选**至多两份**档案（第三份勾选会提示"最多对比两份档案"）。
- 对比表只列出**两份档案都声明过的键中值不同者**，外加**单侧缺失的键**
  （缺失侧标"—"）；键按中文显示名排序展示（模型、上下文窗口、KV 缓存类型、
  投机 Token 数、Prefill 级数、专家槽位等，见 `perf.js` 的 `CFG_LABELS`）。

## 性能报告

- 报告为 Markdown，包含：生成时间、时间范围、请求总数、**配置档案清单**
  （指纹、生效窗口、全部生效参数、备注）、**按档案分组的请求聚合表**
  （请求数 / 平均 Decode tok/s / 平均首 Token s / 平均排队 s / 草稿接受率 /
  平均命中率 / 输出 Token）。
- **草稿接受率口径**：`sum(drafts_accepted) / sum(drafts_offered)`——跨请求
  加权，而非各请求接受率的算术平均。
- 页内预览用极简 Markdown→HTML 渲染（不引入第三方库）；导出文件名为
  `tokenmonitor-perf-report-<YYYY-MM-DD>.md`。

## API 一览

| 端点 | 说明 |
| --- | --- |
| `GET /api/perf/configs` | 配置档案列表（含指纹/次数/窗口/名称/备注/参数） |
| `GET /api/perf/configs/{id}/meta` | 单个档案元数据 |
| `PUT /api/perf/configs/{id}/meta` | 编辑名称/备注（仅 loopback） |
| `GET /api/perf/requests` | 请求历史（分页 + 服务器/时间窗/档案筛选） |
| `GET /api/perf/requests.csv` | 请求历史全量 CSV（同筛选，不分页） |

## 存储与迁移

- `db.py` **schema v10**（1.4.0）：新增 `perf_config_profiles` 与
  `perf_requests` 两张表及索引（`server_id+first_seen`、`server_id+start_ts`、
  `profile_id`）。
- 旧库启动时自动执行 `CREATE TABLE IF NOT EXISTS` 迁移，**历史数据不变**；
  迁移规则与备份策略见 [DATA_RELIABILITY.md](DATA_RELIABILITY.md)。