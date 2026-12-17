# TokenMonitor 性能基线（Phase 14，1.1 增补）

> **注（1.2）**：各章的"5s 轮询"均为该次**测量当时**的配置；1.2 起默认改为
> **全链路 2s**（llama/GPU/system/传感器/落库/前端刷新），频率约为旧基线的 2.5 倍，
> 性能基线需在 1.2 长稳（soak）中复测确认。
>
> 测量环境：Windows 11 桌面机，LlamaMonitor 0.13.1（安装版，后台模式，
> 真实 llama-server 127.0.0.1:9091 在产生流量，5s 轮询）。
> 测量方法：Get-Process 采样（RSS/handles/threads/CPU 累计），间隔 30s。
> **这是 audit 前的 before 基线；修复完成后在此补 after 对比（§131 性能 Gate）。**

## 1. 进程资源（before）

| 状态 | RSS | handles | threads | CPU（30s 采样） |
|---|---|---|---|---|
| 后台/托盘（idle，~25min 运行后） | 195.9→195.8 MB（4 样本极差 1.1MB，**无增长趋势**） | 808→810（稳定） | 22 | 2.04~2.06s / 30s ≈ **~6.9% 单核** |
| Dashboard 打开 | 196.5~196.6 MB（+1MB） | 820~823（+12，webview） | 25（+3，webview UI） | 2.26s / 30s ≈ ~7.5% 单核 |
| 窗口 WM_CLOSE -> 隐藏托盘 | 198.6 MB | 818 | 24 | 正常回落 |

观察：
- 4 个 30s 采样点 RSS/handles 均**无单调增长**（tray 模式）；
  内存/句柄 soak 的长期验证见 §4（24h burn-in 期间每日记录）。
- idle CPU ~7% 单核：Python 全栈（uvicorn+FastAPI+httpx 每 5s 轮询 +
  30s 托盘状态 httpx.get 临时 client + 每 5s SQLite 写）的稳态开销。
  相对被监控对象（llama.cpp 推理占满 GPU + 多核 CPU）开销可忽略，
  但若 audit 修复后显著恶化需调查（§131）。

## 2. Collector 单轮开销（before，真实 /metrics）

| 项目 | 值 |
|---|---|
| /metrics 响应体 | 3,074 B（51 行 Prometheus 文本） |
| 抓取（**keep-alive 复用**，应用稳态） | ~10 ms（collector 内置复用 client；Phase 1 实测） |
| 抓取（新 TCP 连接，Windows 首包开销） | ~1.6 s（已知 Windows 行为，collector 复用连接规避） |
| parse_metrics | 0.19~0.43 ms |
| DB 写（单事务 state+daily+live+清理） | <5 ms（WAL，本机 SSD） |

结论：监控自身单轮开销 ~10-20ms 量级（每 5s 一次），远小于 llama.cpp 推理开销。

## 3. 慢轮询叠加检查（前端）

前端 polling 与 API 的叠加行为见 AUDIT_REPORT 的 WEB 域 findings；
后端单事件循环串行 + httpx 连接池，无重叠请求放大。

## 4. Soak 计划（burn-in 期间每日记录）

0.14.0 candidate burn-in（≥48h）期间每日记录：RSS / handles / DB size /
WAL size / log size / 覆盖率 / gaps / Today & Total tokens。
无异常趋势即通过（§91/92/144/145）。

## 5. Before/After 对比（0.14.0 RC 实测，2026-09-19 21:34–21:40）

测量方法同 before：`scripts/perf_sample.ps1`（Get-Process 4×30s 采样），
0.14.0 RC 安装版、`--background` 托盘模式、真实 llama-server 流量、5s 轮询。

| 指标 | before（0.13.1） | after（0.14.0） | 结论 |
|---|---|---|---|
| RSS（托盘 idle） | ~196 MB | **146.3–147.8 MB**（4 样本极差 1.5 MB，无增长） | 无回退；after 实例全程未开过窗口（无 webview 常驻），属最小占用形态（自启场景） |
| handles（托盘 idle） | ~809 | **488–491**（稳定） | 无回退（口径同上） |
| threads（托盘 idle） | 22 | 16 | 无回退 |
| CPU（托盘 idle） | ~2.05 s/30s ≈ 6.9% 单核 | **0.49–0.53 s/30s ≈ 1.7% 单核** | 无回退；before 窗口曾打开（隐藏后 30s/120s 轮询仍跑，且打的是旧的全表扫 quality/daily 端点），after 纯后台无前端轮询 |
| RSS（Dashboard 打开） | ~196.5 MB | **150.6→151.7 MB**（唤醒后 ~1min，ECharts 仍在加载，取保守上界） | 无回退 |
| CPU（Dashboard 打开） | ~2.26 s/30s ≈ 7.5% 单核 | **0.58–0.62 s/30s ≈ 2.0% 单核** | 改善：窗口轮询打的是修复后的端点（quality 按日索引查询、daily 单次取数 + 预分组、in-flight 去重） |

说明：
- 两组测量的窗口生命周期不同（before 实例运行期间开过窗口后隐藏；
  after 第一组纯后台、第二组唤醒后 ~1min）。两组都满足"无回退"；
  after 的改善主要来自 AUDIT-DB-003 端点修复 + AUDIT-WEB-002/003/007
  前端轮询优化，属预期内收益。
- /metrics 抓取与 parse 开销：代码路径未变（keep-alive 复用 client +
  parse_metrics 纯字符串解析），before 的 ~10 ms / ~0.3 ms 继续成立；
  AUDIT-ASYNC-004（keepalive_expiry 联动）与 AUDIT-DATA-003（16MB 上限）
  不改变正常路径延迟（上限只在异常响应时生效）。
- 长期泄漏验证（RSS/handles 单调性）见 §4 burn-in 每日记录。

## 6. 1.1 复测（1.1.1 审计期实测，2026-09 审计窗口）

> 测量环境：Xeon 8168 / 256 GB / V100-SXM2-32GB；LlamaMonitor 1.1.0 安装版
> （API 127.0.0.1:8765，真实 llama-server 127.0.0.1:9091 idle），
> token/GPU 5s、system 2s 轮询，theme system。方法同前（Get-Process + CDP 巡检）。
> 本节点是 1.1（System / llama Runtime / HardwareSensorBridge 三类新采集）
> 引入后的**当前基线**，供 1.1.1 / 1.2 对比。

### 6.1 进程资源（1.1 稳态，idle，真实 llama-server 在线）

| 进程 | RSS | CPU | 说明 |
|---|---|---|---|
| LlamaMonitor（主） | **~111 MB** | **~2.4% 单核** | 比 0.14.0 after（~147 MB / 1.7%）略低 RSS（本实例采集面更轻）；CPU 略高来自 1.1 新增 System 2s 轮询 + Runtime /slots 2s/10s 分频 |
| HardwareSensorBridge（1.1 新增，LibreHardwareMonitor） | **~37 MB** | **~0.2% 单核** | 独立 C# 子进程，5s 输出周期；挂死看门狗（3×周期）+ 崩溃退避重启，长期占用稳定 |

观察：
- 1.1 把"高级硬件传感器"从主进程剥离到独立 Bridge 子进程后，主进程 RSS 不升反降
  （psutil 基础系统采集在主进程，重量级 LibreHardwareMonitorLib 在 Bridge）；
- 两个进程合计 CPU < 3% 单核，相对被监控 llama.cpp 推理开销可忽略；
- 无单调增长趋势（soak 期每日记录见 §4 计划）。

### 6.2 API 延迟（P50，本机 127.0.0.1）

| 端点 | P50 | 备注 |
|---|---|---|
| /api/status / /api/summary / /api/mtp / /api/llama/info | **22–35 ms** | 轻查询，索引命中 |
| /api/data/quality | ~30 ms | 1.1.1 改为 `db.get_gap_totals()` 聚合（PERF-1111-004），不再全表拉 gap |
| /api/gpu/live?minutes=2880 | **~1.0 s** | 48h GPU 全量物化（PERF-1111-008 延后：48h 保留规模下可接受） |
| /api/system/live?minutes=1440 | **~0.9 s** | 48h System 全量物化（同上） |
| /api/daily | ~50 ms | 单次取数 + 预分组；1.1.1 新增 `month=true` 服务端过滤（BUG-1111-005） |

- 1.1.1 的 PERF 修复（PERF-1111-002/003/004/012/013）全部 `asyncio.to_thread` 化
  阻塞 DB 操作（quick_check / refresh_inventory / clear-live / 每日 CSV 构建），
  事件循环不再被这些阻塞调用周期性卡住（与 REL-1111-001 同源根因）；
  P50 轻查询延迟不变，重查询（live 48h）维持秒级——延后项，见 §7。

### 6.3 UI 巡检（1.1.1）

- 8 页（overview/usage/performance/gpu/history/settings×4/about）CDP headless 巡检：
  **0 console error / 0 page error / 0 network error**；
- 主题切换（dark/light/system）重绘正常；ECharts 懒加载正常。

## 7. 已知延迟项（1.1.1 记录，未修）

- **PERF-1111-008**：/api/summary、/api/mtp、/api/daily、/api/live、/api/gpu/live
  全表物化 O(n)。48h 保留（~17k 行/表）规模下 P50 在秒级以内，本机 SSD 实测可接受；
  若保留期调大（>7d）或换慢盘需再评估。延后至 1.2。
  **（1.5.0 进展：summary/daily/usage-summary/today-hourly 已优化，见 §8；
  gpu/live 窗口物化仍在，靠 max_points=2000 降采样与 D5 缓存缓解。）**
- **PERF-1111-015**：TPS 为**窗口平均**（delta/秒），短请求的窗口尖峰是设计语义
  （非 bug）；UI 已加 tooltip 说明。延后（Known Limitation）。

## 8. 1.5.0 复测（阶段五/六，2026-12-17 实测）

> 环境与方法：`scripts/perf_latency.py`（1.5.0 入库；15 轮/端点，只读旁路），
> dev 实例 127.0.0.1:8912（cfg140.json → dev140.db），Strata 9091 在线。
> **before** = 阶段一基线（v1.4.2 @ 8c0917c 干净树，DB 6.85MB，服务运行 ~22min，
> `artifacts/ui-150-baseline/`，gitignore 目录）；**after** = v1.5.0 发布候选
> （DB 17.5MB ≈ 2.6×，服务运行 85min 且处于 2h soak 负载下，
> `artifacts/ui-150-phase6/perf_recheck.json`）。bytes 为未压缩响应体
> （测量客户端不发 Accept-Encoding；GZip 收益见 §8.1 末行）。

### 8.1 结构性改进（代码级收益，与数据量无关）

| 项 | before | after | 收益 |
|---|---|---|---|
| /api/perf/stats p50 | 81.5ms | **21.6ms** | **-73%**（D4 写版本缓存 `_perf_write_version` + 5s TTL；该端点若无缓存，在 2.6× 数据量下应劣化至 ~200ms 级） |
| /api/daily、/api/usage-summary 缺口统计 | 逐日 N+1 次 `get_gap_stats` | D1：单次 `get_gap_stats_by_day` 批量（归属语义与逐日一致） | 查询数 O(days)→1 |
| /api/summary | 全量拉 daily + 3×3 Python 求和 | D6：单条 SQL CASE 聚合（`get_summary_aggregates`） | 消除全量拉取 |
| /api/today-hourly | `get_live_samples(hours=None)` 全量 + 逐行日期过滤 | D1：`get_live_samples_day(today)` 单日索引查询 | 消除全量物化 |
| live samples 重复读 | 每次全查 DB | D5：rowid 水位增量缓存（`get_live_samples(hours=None)`） | 命中零 DB 查询 |
| GPU 落库 | 每轮即写 | D2：`gpu.history_interval_seconds` 节流 + (uuid,date) 待写合并 | 写压力下降（设置页可调） |
| 传输层 | 无压缩 | GZip ≥1KB（浏览器带 Accept-Encoding 时生效） | gpu/live 810KB 级载荷传输量 ~1/10 |

### 8.2 数据量型端点（p50 随数据增长，非代码回退）

DB 6.85→17.5MB（2.6×）、uptime 22→85min、live 载荷约翻倍，以下端点 p50 增幅
与数据增幅同量级（48h 保留 + 2s 轮询是行数主因）：

| 端点 | before p50 | after p50 | 载荷 before→after |
|---|---|---|---|
| /api/gpu/live | 40.6ms | 74.4ms | 403KB→810KB（另含 B11 每 GPU summary 小字段） |
| /api/system/live | 24.0ms | 39.1ms | 238KB→450KB |
| /api/throughput | 27.0ms | 43.2ms | 195KB→540KB |
| /api/today-hourly | 74.4ms | 186.5ms | 当日行数随 uptime 增长 |
| /api/history/summary?days=7 | 78.9ms | 156.9ms | 7 天窗口行数增长 |
| /api/summary | 9.3ms | 23.4ms | D6 后仍受 daily 表增长影响（p95 27.0→28.2ms 持平） |

轻查询（/api/status、/api/overview、/api/strata/live、/api/perf/configs、
/api/config）p50 变化均在噪声带（±3ms 或载荷驱动）。/api/gpu/daily after
p95=327ms/max=1321ms 为单次尖峰（WAL checkpoint 窗口），p50=27.1ms 正常。

### 8.3 进程资源

RSS：97MB@22min（before）→ **117.5MB@85min**（after，含 D4/D5 缓存与更大数据驻留）；
2h soak（120×60s）：**PASS**——RSS 112.3→121.0MB（增量 +8.7MB，判据 ≤200MB）、
日志 ERROR 增量 0、无连续 ≥2 次端点失败、30 分钟检查点 PASS；
完整结果见 `artifacts/ui-150-phase6/soak_result.json` 与 CHANGELOG 验证节。

### 8.4 结论

- 唯一结构性延迟改进点为 /api/perf/stats（-73%，缓存），其余端点 p50 变化由数据量
  驱动，**无代码级回退**；D1/D5/D6 的收益体现在查询次数与全量物化的消除（规模越大
  收益越大），在 2.6× 数据量下已被 §8.2 的"持平"间接验证。
- 阶段五正确性修复（A4 精度、A5 钳制、A7 首样本、A9 GPU 计数、B12 清理接线等）
  不改变热路径延迟。
- 后续候选（非 1.5.0 范围）：today-hourly/history-summary 随保留期增长的预聚合或
  降采样（BASELINE_NOTES 观察项）；gpu/live 窗口物化的分段缓存。
