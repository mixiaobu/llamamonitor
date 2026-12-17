# TokenMonitor HTTP API（Phase 14，1.1 增补；1.4.0 更名）

> 监听地址：**127.0.0.1:8765**（仅回环；端口被占用时应用启动失败，不静默换端口）。
> 无认证（回环隔离 + 本地单用户假设）；FastAPI `docs_url/redoc_url/openapi_url`
> 全部关闭（AUDIT-SEC-005，无文档信息泄露面）。
> 所有时间戳为 Unix 秒；日期为本机系统日期 `YYYY-MM-DD`。
> 错误形状统一为 `{"error": {"code": "...", "message": "..."}}`。

## 访问控制（AUDIT-SEC-001/002）

所有**修改类/敏感**端点通过 `_require_loopback` 依赖强制 `scope["client"][0]`
为回环地址（127.0.0.1 / ::1）；非回环来源返回 **403**。
只读展示端点不设限（无敏感数据）。下表"回环"列标 **L** 的端点受此保护。

## 端点一览

### 状态 / 概览（只读）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | Dashboard（static/index.html） |
| GET | `/api/status` | 服务器在线状态 + 最近样本 + gauge 快照（1.3.3 起 `Cache-Control: no-store`）。**1.3.6**：`decode_tps`/`prompt_tps` 的 live_samples 历史窗口兜底在统一 activity 判定为新鲜明确空闲（`active=false`）时不再返回（活动/未知/降级状态保留旧语义，§31） |
| GET | `/api/overview` | 概览页只读聚合端点（service/usage/inference/GPU/system/integrity 各域独立，任一域缺失只影响对应 Section）。**1.3.6**：TPS 按实时阶段路由（telemetry 引擎速率优先）；确认新鲜空闲时同上不做历史窗口兜底，避免陈旧样本制造虚假吞吐 |
| GET | `/api/realtime` | 1.3.3 前端实时主入口：activity / throughput（实时 vs 平均）/ requests / slots / tokens / freshness / errors / diagnostics + `sequence`（竞态防护）。缺失字段一律 `null`（绝不假 0）；`Cache-Control: no-store`。前端 1s 前台轮询、2s 超时。**1.3.6 扩展（只增不改）**：`activity.state` 九态状态机（unknown/unloaded/loading/idle/queued/reading/generating/active_unknown_phase/draining）+ `activity.service`（生命周期独立）；`throughput` 增 `engine_decode_tps`/`engine_decode_window_s`（telemetry.rates.answer_tok_s，引擎 2s 窗口口径）/`request_mean_decode_tps`（live.tok_s_mean）/`aggregate_output_tps`（输出 Counter 差分，同 instance.id、不下降、Δt≤30s、首采样 null）/`prefill_mean_tps`；`progress` 增 `prompt_read`/`prompt_total`/`reused`（当前请求口径）；新增 `instance`（id/boot_time/engine gen）、`devices`（Native GPU 遥测）、`request_lifecycle`（事件去重/缺口标记/首引擎 Token/完成时间）；`diagnostics.source` 每端点含 success/failure_count、http_status、duration_ms、skipped_polls、actual_interval_s（§33 采集诊断） |
| GET | `/api/version` | 应用版本 / schema 版本 / 平台信息 |
| GET | `/api/health` | application / database 健康 + journal_mode + 最近有效样本间隔 |
| GET | `/api/summary` | 今日 / 本月 / 累计 token 汇总（含 MTP 派生字段）；响应含 `today`/`month`/`total`/`month_key`。**1.5.0（D6）**：单条 SQL 条件聚合（`db.get_summary_aggregates`，语义与旧 Python 聚合完全同源） |
| GET | `/api/daily` | 最近 N 天 daily_usage + 每日质量字段（coverage/gap） |
| GET | `/api/live` | 最近 N 小时 live_samples 序列 |
| GET | `/api/mtp` | 当前 MTP 接受率明细 |
| GET | `/api/mtp/daily` | 历史每日 MTP（含 per-position） |
| GET | `/api/runtime` | 运行时信息（启动时间、轮询间隔、保留期等）。**1.3.6 扩展（只增不改）**：Strata 后端增 `telemetry`（Native Telemetry 采集状态/实例身份）、`activity`（统一九态活动状态机）、`request_lifecycle`（请求事件去重与生命周期） |
| GET | `/api/data/info` | 数据目录大小 / 各表行数 |
| GET | `/api/events` | 监控事件（counter reset / 缺口 / 状态翻转等，倒序；History 页） |
| GET | `/api/scheduler/audit` | 1.5.0 阶段三：统一任务注册表运行时审计——每任务 `name/category/kind/interval_ms/last_run_at/runs/last_error/staleness`；`staleness` 五态 `fresh/delayed/stale/unknown/never-run`（阈值：age ≤3x interval=fresh，≤10x=delayed，更旧=stale；无周期或从未运行=unknown/never-run）；provider 自跑任务（Strata HOT/COLD 等）回退读组件自身 `last_run_at/round_count` |

### llama.cpp Runtime 遥测（1.1，只读）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/llama/info` | 模型 / 服务信息（/props + /v1/models + build，隐私白名单过滤） |
| GET | `/api/llama/slots` | 当前 Slot 状态（/slots，whitelist 字段；`next_token` 对象形态归一化） |
| GET | `/api/llama/lora` | LoRA 适配器列表（1.3.2，/lora-adapters 只读；basename + scale，无完整路径） |
| GET | `/api/llama/router` | Router 多实例（1.3.2，仅 Router 模式）：实例列表（status/阶段进度，basename）+ selected + SSE 事件流（有界 100，去重）+ 连接状态 |

### Strata 后端遥测（1.3.0+，只读；非 Strata 后端 404）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/strata/live` | Strata 实时快照：live（阶段/速度/请求，含 `waiting_total`）/ 引擎 / 会话缓存 / 最近请求（每请求 expert_hit_rate/pcie_share/prefill_tok_s）/ 后端硬件 / uptime + 并发 / `draft_aggregate`（跨请求加权接受率）。**1.3.6 扩展**：引擎增专家缓存槽位/专家总量/缓存容量/Drafting 类型/Prefill Cap+Stages/Engine Generation；会话缓存增拒绝次数与原因、Disk Cache（未开启隐藏）；最近请求增稳定 `request.id`/首引擎 Token/Prompt Read/当前请求复用率/MTP 接受率/RAM+File Expert Blobs/File Read MiB；完成时间优先 finished 事件，无事件为 `time+duration_s` 估计值（明确标记）。**1.5.0（A18）**：独立 `/api/strata/uptime` 端点已移除（与 /api/strata/live 冗余），uptime/并发仍由本端点提供 |
| GET | `/api/strata/latency?minutes=60` | 1.3.2：TTFT/ITL/E2E 的 P50/P95（vLLM histogram bucket delta 按窗口聚合 + 补零 + 经典分位数插值；`itl_is_estimate=true`；count=0 时 null）。**1.5.0（B3）**：`series=true` 另返回按时间桶聚合的分位数时序（`bucket_s=max(15,minutes)` 使任意窗口恒 ~60 点；无样本桶 count=0 → p50/p95=null，前端断线不插 0），默认 false |
| GET | `/api/strata/requests?limit=60` | 1.3.2：最近请求（≤20 复用轮询内存态；>20 触发 `/metrics?requests=all` 按需抓取，30s TTL + 上限 200） |

| GET | `/api/strata/hardware-trend?minutes=60` | 1.3.2：Strata 主机硬件历史（strata_hardware 表，15s 采样；`server_local` 标注来源；>2000 点降采样） |

### 性能分析（1.4.0+，1.4.1 增统计端点；只读，meta 修改仅回环）

| 方法 | 路径 | L | 说明 |
|---|---|---|---|
| GET | `/api/perf/configs` | | 配置档案列表（first_seen 升序 = 变更历史顺序；`config` 已解析为对象；采样参数指纹去重） |
| PUT | `/api/perf/configs/{profile_id}/meta` | ✓ | 编辑档案名称/备注（仅元数据；空字符串归一为 NULL；非字符串 400） |
| GET | `/api/perf/requests` | | 请求级性能历史（start_ts 倒序；筛选 `server`/`start`/`end`/`profile_id`/`finish`/`instance_id`/`reuse`（1.4.2：fresh=无缓存复用 / reused=cached_tokens>0，其他值静默忽略）；分页 `limit`≤5000/`offset`；非法 `profile_id` → 422；返回 `total` 供分页） |
| GET | `/api/perf/requests.csv` | | 1.4.0 §5：同筛选全量导出（不分页，防御性上限 50000 行；UTF-8 with BOM；时间列 ISO-8601 本地时间 + epoch 原始值；含档案名；1.4.2 起含推理质量两列；绝不含请求正文） |
| GET | `/api/perf/stats` | | 1.4.1：同筛选（`server`/`start`/`end`/`profile_id`/`finish`/`instance_id`/`reuse`，非法 `profile_id` → 422）服务端全量聚合：样本数、均值/中位数/P95（线性插值）、加权草稿接受率（Σaccepted/Σoffered）与草稿覆盖率（1.4.2）、上下文分桶（1.4.2 起 9 桶）、Pearson 相关性 ×4（r + 有效样本；样本 <3 或常量侧 → null）、异常计数（结束分布/零输出/零速/首 Token >10s/非 stop/小上下文 TTFT 离群）、按档案分组（含名称）；上限 50000 行，`truncated` 标志；1.4.2：选定档案时附同窗不限档案的 `baseline` 聚合 |
| GET | `/api/perf/config-events` | | 1.4.2：配置事件时间线（ts 倒序；`server`/`limit`（1..5000，默认 500）；`source` 标明 startup/poll/reconnect/backfill 观测来源） |

### 系统监控（1.1，只读）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/system/status` | 系统基础状态（CPU/内存/磁盘/网络速率/组件功耗/uptime） |
| GET | `/api/system/live` | 最近 N **分钟** system_samples 序列（`minutes`，默认 60，1..1440；旧文档「最近 N 小时」表述有误，E12）。**1.5.0 阶段三**：响应附 `freshness`（`status/state/stale_seconds/poll_interval_seconds/source_timestamp/...`，与前端 LM.fresh 同口径：3x/10x 间隔阈值） |
| GET | `/api/system/daily` | 每日系统能耗（CPU / 已监测组件合计） |
| GET | `/api/system/inventory` | 静态硬件库存（OS/CPU/主板/BIOS/RAM/磁盘/BootTime）；`?manual=true` 手动刷新 |
| GET | `/api/system/sensors` | 高级硬件传感器（CPU 温度/功耗、主板、风扇；LibreHardwareMonitor 桥，不可用时 state=unavailable） |
| GET | `/api/system/network-interfaces` | 网络接口列表（接口选择器，E12 补录）：`default_interface`（默认路由主接口=「自动」选中项）+ `interfaces[]`（name/kind/is_default/is_virtual/speed_mbps/errin/errout/dropin/dropout）；「接口合计」=全 NIC 求和（当前历史口径） |

### 配置（回环 L = 修改类受 403 保护）

| 方法 | 路径 | L | 说明 |
|---|---|---|---|
| GET | `/api/config` | ✓ | 当前配置（回环保护，AUDIT-SEC-001） |
| PUT | `/api/config` | ✓ | 更新配置（1.5.0 事务化热生效：校验→应用→持久化，失败回滚；响应含分类清单） |
| GET | `/api/config/defaults` | | 默认配置形状 |
| POST | `/api/config/test-connection` | ✓ | 探测 llama-server /metrics 连通性 |

PUT `/api/config` 响应（1.5.0+）：`{"success": true, "changed": [...], "hot_applied": [...], "frontend_applied": [...], "restart_fields": [...], "restart_required": bool, "error": {...}?}`。
字段分三类：`hot_applied`（后端即时生效，如采集/遥测/GPU/系统间隔、Strata 连接受控热切换）、`frontend_applied`（前端即时生效，如 ui.refresh_interval_seconds、主题）、`restart_fields`（需重启，如 web.port、database.path、logging.*）。
校验失败/写盘失败时事务回滚：内存与磁盘配置均不变，`changed` 为空并附 `error`（400 校验错误 / 500 写盘错误）。
GET `/api/config` 响应含 `perf` 段（`{"retention_days": int}`，1.4.0 引入、1.5.0 起可在设置页修改）。

### GPU（只读）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/gpu/status` | GPU 采集可用性 / 最近快照 |
| GET | `/api/gpu/live` | 最近 N **分钟** gpu_samples（`minutes`，默认 60，1..2880；`max_points` 默认 2000，超出后端降采样）。**1.5.0 阶段三**：响应附 `freshness`（同 `/api/system/live`；采集器未启动时 `status=unknown`）。**1.5.0（B11）**：每 GPU 条目附 `summary`（utilization/memory_usage/temperature/power/fan 各 `current/avg/max`，在降采样前原始样本上计算，与 `/api/system/live` 的 summary 对称） |
| GET | `/api/gpu/daily` | 每日 GPU 聚合（利用率/显存/温度/功耗/能耗） |

### 数据管理

| 方法 | 路径 | L | 说明 |
|---|---|---|---|
| GET | `/api/data/quality` | | 数据质量：今日覆盖率/缺口 + 历史缺口 + 最近缺口明细 |
| GET | `/api/data/export/daily.csv` | | daily_usage CSV 导出（公式注入防护，AUDIT-SEC-003）。**1.5.0（B5，E8 补录）**：支持 `preset`（24h/7d/30d/all，History 页 Range 同源口径）/`start_date`/`end_date`（自定义优先）——此前前端恒带 `preset=` 而端点未声明该参数，被 FastAPI 静默忽略导致导出恒为全量 |
| GET | `/api/data/export/gpu_daily.csv` | | gpu_daily CSV 导出（同上；1.5.0（B5）起同支持 preset/日期范围） |
| GET | `/api/data/export/gaps.csv` | | 采集缺口 CSV（UTF-8 BOM；`preset`/`start_date`/`end_date` + `source`（llama/gpu/application/system）/`risk`（lost/time_uncertain）筛选，与 /api/data/quality 同口径；列：start_time/end_time/duration_seconds/source/reason/token_risk/token_loss_possible；E8 补录） |
| GET | `/api/data/export/events.csv` | | 监控事件 CSV（UTF-8 BOM；`preset`/`start_date`/`end_date` + `category`/`search` 筛选；列：timestamp/category/event_type/display_title/source/detail/severity/raw_event_type；E8 补录） |
| POST | `/api/data/backup` | ✓ | 触发手动备份 |
| GET | `/api/data/backups` | | 备份列表（kind: automatic/manual/pre_migration/pre_update/legacy） |
| POST | `/api/data/check-database` | ✓ | PRAGMA quick_check（返回 healthy/corrupt + detail） |
| POST | `/api/data/clear-live` | ✓ | 清空 live_samples（需 `{"confirm": true}`） |
| POST | `/api/data/reset-statistics` | ✓ | 重置 daily 统计（需 `{"confirm": "RESET"}`） |

### 应用集成（回环 L）

| 方法 | 路径 | L | 说明 |
|---|---|---|---|
| GET | `/api/app/integration` | ✓ | 自启动 / 开机项 / 托盘状态（AUDIT-SEC-002） |
| PUT | `/api/app/autostart` | ✓ | 开关自启动（注册表 Run 键） |
| POST | `/api/app/open-folder` | ✓ | 打开数据目录 |
| POST | `/api/app/exit` | ✓ | 触发优雅退出 |

### 更新（全部回环 L）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/update/status` | 更新状态机 + 可用版本 + 错误 |
| POST | `/api/update/check` | 手动检查（签名验证 + manifest 解析） |
| POST | `/api/update/download` | 下载 installer（流式 SHA-256） |
| POST | `/api/update/install` | 安装（pre-update backup + Popen 前 TOCTOU 复验，AUDIT-DATA-001） |
| POST | `/api/update/cancel` | 取消下载/安装 |

## 性能注意（AUDIT-DB-003）

- `/api/daily`、`/api/data/quality`、CSV 导出：**全部** live 样本查询走
  索引范围 + 预分组（单次取数），不是按天逐次全表扫；
- 前端轮询：统一任务注册表 LM.poll（1.2 起默认 2s，`ui.refresh_interval_seconds`
  可调；`visibleOnly` 任务页面隐藏时暂停、页面作用域任务在其它页不跑；唯一例外
  `realtime` 1s 仅性能页前台）；daily/gpu/update 各有 in-flight 去重 +
  30s fetch 超时（AUDIT-WEB-002/003）。
- **1.5.0**：GZip 压缩中间件（`minimum_size=1024`，D3）；`/api/perf/stats`
  响应缓存（TTL 5s + `_perf_write_version` 写入即失效，D4）。

## 版本兼容

- API 无版本号（单进程本地应用）；schema 版本见 `/api/version`；
- 更新流程由 Ed25519 签名信任链保护（见 docs/UPDATE_SECURITY.md）。
