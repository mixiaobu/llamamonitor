# 数据可靠性与数据管理（Data Reliability）

TokenMonitor 是只读 sidecar：Token 统计全部来自 llama-server 的**累计 Counter delta**，
因此"server 重启 / 断网 / 程序重启 / 睡眠 / 时钟跳变"等事件下的正确性由以下规则保证。
完整验证见 [`REAL_SOAK_TEST.md`](REAL_SOAK_TEST.md)（确定性 soak 模拟 + ground truth 恒等式）。

## Token 统计规则

- **counter reset 检测**：某 Counter `current < previous` 判定为 server 重启 ——
  delta = current（只计重启后的新增），并记 `counter_reset` 事件
  （monitor_events 表，含 counter 名与前后值）；`current >= previous` ⇒ 正常 delta。
- **per-metric 独立 baseline**：每个 Counter 的 baseline 独立持久化在 `state` 表；
  某个 Counter 本轮缺失 ⇒ 保持其旧 baseline（**绝不**把缺失当 0 或当 reset），
  恢复后继续正常累计。
- **sample_invalid**：HTTP 200 但核心 Counter（prompt/output）**全部**缺失 ⇒
  本轮判为无效样本：不产生 delta、不更新任何 baseline、不落 live_sample；
  单独某个 Counter 缺失只影响该 Counter（上一条）。
- **恢复后不重复计入**：baseline 持久化 ⇒ 程序重启、写失败重试、离线恢复都不会
  把旧 Token 重复计入（写失败时保持旧 baseline，下一轮重算完整 delta）。

## 监控缺口（data_gaps，永久保留）

有效样本间 monotonic 间隔 > `poll_interval * 3` ⇒ 记录一条已知缺口：

| reason | 含义 |
|---|---|
| server_offline | 期间有轮询轮次但 metrics 不可达（server 宕机/断网） |
| invalid_metrics | 期间 metrics 可达但核心 Counter 缺失 |
| monitor_restart | TokenMonitor 自身重启（上一进程停止 → 本进程首个有效样本） |
| system_pause_or_sleep | 期间**没有任何轮询轮次**且 monotonic 跳变超阈值（系统睡眠/挂起） |
| unknown | GPU 侧无法区分原因的短断档 |

- **possible_token_loss**：缺口期间核心 Counter 发生 reset（盲区 + server 重启）⇒
  该缺口标记"可能有不可恢复 token 丢失"；否则 token_recoverable。
- 缺口判定**只用 monotonic**：wall clock 被修改/时区跳变/跨 DST 不影响缺口检测与时长。
- 界面「数据质量」区域显示：数据库状态、当天 Monitoring Coverage、
  当天/历史已知缺口数、token 丢失提示、未结束缺口、最近缺口明细。
  **Coverage = 当天首样本→末样本窗口内无已知缺口的比例**；它衡量监控断档，
  不是 Token 统计准确率（Token 按 Counter delta 精确累计 + 上述 reset/丢失判定）。

## GPU 统计

- **能耗 = monotonic 三角积分**（相邻采样功率均值 × monotonic Δt）：
  wall clock 跳变（改时间/时区）不会伪造出几小时的假能耗；
  进程重启后首个 GPU 采样不积分（误差 ≤ 一个采样周期）。
- **跨日分割**：跨午夜的能耗按本机午夜 00:00:00 用 wall 比例精确拆分到两个自然日，
  总能量不变；GPU 采样缺档 > 阈值 ⇒ 记 GPU 缺口（reason: system_pause_or_sleep / unknown）。
- **落库节流（1.5.0 D2）**：采样保持采集间隔，落库按 `gpu.history_interval_seconds`
  （默认 2s，可热改）累积——能耗积分仍逐采样进行（monotonic 三角积分不受节流影响），
  写入按 (uuid, date) 合并，失败回滚上一状态与 pending。

## 新鲜度与任务可观测（1.5.0 新增）

- **统一新鲜度口径**：前端 `LM.fresh` 按采集间隔 3x/10x 阈值判定
  （fresh/delayed/stale）；GPU 卡徽标、系统页、用量页徽标与历史页同基准；
  `/api/gpu/live` 与 `/api/system/live` 响应附 `freshness` 字段
  （source_timestamp/age/stale_seconds/state 等）。
- **任务审计**：`GET /api/scheduler/audit` 列出全部后台任务（轮询、Strata 组件、
  GPU/系统采集、备份/更新检查），含 interval/last_run_at/runs/last_error 与
  staleness 五态（fresh/delayed/stale/unknown/never-run）；组件自跑任务
  （不经注册表包装器）回退读组件自身 `last_run_at/round_count`。
- 缺口判定口径不变（monotonic，见上）；新鲜度是展示层判定，不影响落库与统计正确性。

## 数据库保护（不自动修复、不删库）

- 启动顺序：打开 DB → `PRAGMA quick_check` → 通过才继续（失败进 protective mode）；
  所有写走 `_tx_with_retry`（busy/locked 重试 + busy_timeout 30s）。
- **protective mode**：health ∈ {corrupt, unavailable} 时，修改类写入停止
  （daily/live/state/gaps 不再写，保留最后一致状态），采集与只读展示继续；
  健康恢复（下次 quick_check 通过或手动 Run Check 通过）自动恢复写入并记事件。
- **绝不**：自动 VACUUM 修复、自动恢复备份、删除/覆盖原库、静默继续写可能损坏的库。

## 数据文件（升级不受影响）

全部位于 `%LOCALAPPDATA%\LlamaMonitor\`，与程序目录分离：

```
monitor.db          SQLite：daily_usage / live_samples / state / mtp_position_daily /
                    gpu_samples / gpu_daily / monitor_events / data_gaps / backup_history /
                    perf_requests / perf_config_profiles / perf_config_events
config.json         用户配置
backups\            数据库备份（manual_monitor_*.db / automatic_monitor_*.db）
logs\monitor.log    滚动日志（默认 10MB x 5）
```

升级/替换程序目录不会删除或覆盖上述任何文件。

**数据库 schema 迁移**：monitor.db 用 `PRAGMA user_version` 标记版本，
启动时自动检测并逐版本迁移：旧版本数据无损升级，迁移在独立事务内完成，
失败自动回滚并在下次启动重试；从不 DROP/DELETE 旧数据。
**Counter 事务审计**：所有修改类写都经过统一的 `_tx_with_retry`（单事务 +
busy/locked 重试），任何一步失败整体回滚，不存在"写了一半"的状态。

## 数据管理（设置 → 数据）

- **Export Daily Usage CSV / Export GPU Daily CSV**：UTF-8 with BOM
  （Windows Excel 直接打开不乱码），数字为原始整数，日期 `YYYY-MM-DD`；
  导出遵循所选时间范围 preset（24h/7d/30d/all，1.5.0 B5 修复此前 preset
  被静默忽略、实际导出全量的问题）。
- **性能数据保留期**：`perf.retention_days`（默认 180 天，设置页可改、热生效）
  联动清理 perf_requests / perf_config_profiles / perf_config_events（1.5.0 B12）。
- **Backup Database**：用 SQLite Backup API 生成一致性快照（运行中/WAL 开启均安全，
  不是文件复制），创建后立即 `PRAGMA quick_check` 验证；保存到
  `%LOCALAPPDATA%\LlamaMonitor\backups\`。**备份还原目前不支持**。
- **Automatic Backup**：默认开，间隔 24h，保留 14 份自动备份
  （手动备份永不轮转）。
- **Database Health / Run Integrity Check Now**：只读健康检查（不修复、不删库）；
  失败进入 protective mode，恢复后自动继续写入。
- **Clear Live History**（警告操作，需确认）：删 `live_samples` + `gpu_samples`
  并 VACUUM 收缩文件；每日累计与计数器 baseline 不动。
- **Reset All Statistics**（危险操作，需输入 RESET 确认）：删除统计表，
  **保留 `state`（当前 Counter baseline）**——重置后只累计新增 delta，
  旧 Token 不会重新计入；不会重启或重置 llama-server 的计数器。

## 指标口径

各指标的精确定义（TPS / 缓存复用率 / MTP 接受率 / 活动状态机等）见
[`METRICS_DEFINITIONS.md`](METRICS_DEFINITIONS.md)；API 端点清单见
[`API.md`](API.md)。
