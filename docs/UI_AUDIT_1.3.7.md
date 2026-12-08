# UI / 数据口径审计 1.3.7

审计方式：真实引擎（Strata 0.1.77，V100-PCIE-32GB）运行中，浏览器双档视口
（移动端 390×844、桌面 1280×900）逐页截图复测 + 源码核对 + 数据库核对。
所有修复已落地并通过回归测试；版本 `1.3.7`。

## 1. 视觉发现与修复（P1/P2/P3）

| # | 发现 | 修复 |
|---|------|------|
| S5 | `.strata-hw-grid` 为悬空类：JS 使用但 CSS 无任何定义，硬件栅格依赖默认流式布局，长显存/内存值（"31.7 GiB / 32.0 GiB"）在窄列截断 | `static/css/pages.css` 新增 4 列栅格（≤1099px 2 列）+ `stat-value` 换行；`static/js/app.js` `_memPair()` 去重单位显示 "31.7 / 32.0 GiB" |
| S3 | 实时页状态徽标在非活跃态直接显示引擎原始 phase 字符串 | `static/js/app.js` renderRealtime：非活跃态走 `_strataStateLabel()` 规范化标签 |
| P3 | 概览推理 TPS idle 态单位 `t/s`，性能页为 `tok/s`，同指标两种单位 | `static/js/app.js` 统一 `tok/s`（含注释同步） |
| P3 | TPS 趋势图 Y 轴刻度 `3000.0 / 2500.0`（formatTps 恒 1 位小数） | `static/js/charts.js` 轴刻度改 `F.formatInt`（整数千分位）；tooltip 保留 1 位小数 |
| P3 | PCIe 趋势图 Y 轴 `18000` 无千分位；硬件页 PCIe RX/TX 同问题 | `static/js/charts.js` 轴 `F.formatInt`；`static/js/app.js` ≥1000 加千分位 |
| P3 | GPU 元信息"风扇转速 49%"——`fan_percent` 是 % 占空比，标签与单位错配 | `static/js/app.js` 标签改"风扇占空比" |
| P3 | CPU 全名、推测解码串（`spec 12 · MTP ×3 · look…`）截断后无悬停全文 | `static/js/app.js` 为 `stHwCpuName` / `stEngSpec` 设 `title` |
| P3 | 移动端用量页"自定义"按钮被 `.seg width:100%` 挤到第二行 | `static/css/layout.css` ≤1099px：`.ph-actions` nowrap、`.seg` 收缩+内部横滚、`.range-custom` 不收缩；`static/css/mobile.css` 同步 |

## 2. 数据口径修复（S1/S2/S4/S6/S7）

| # | 缺陷 | 修复 |
|---|------|------|
| S1 | 引擎空闲时 `status.busy` 滞后旗标单独成立 → UI 长期显示"活动" | `strata_telemetry.py`：弱 busy + 强空闲证据（telemetry active==0、无排队、新鲜 metrics 无活动）连续 3 轮确认降级 idle（secondary、`strata.idle_evidence_override`）；确认前过渡防抖；强信号清零计数 |
| S2 | 弱活动态（busy/unknown）冒充当前引擎速率发布实时 TPS | `server.py` `_strata_realtime_tps`：仅 telemetry/metrics 源或 authoritative 置信发布，其余 null |
| S4 | runtime 无 context 上限时性能页上下文空白 | `static/js/app.js` ctxMax 回退 `strataLive.model.context_window` |
| S6 | 多 GPU 同轮断档每卡各写一行同时间戳重复 gap → gap_count 被 GPU 数倍乘、data_gaps 完全重复行 | `gpu_collector.py` 时间窗重叠去重每轮一行；`db.py` 迁移 v8→v9 删除历史完全重复行（记 monitor_events） |
| S7 | 监测开始前的历史自然日（无 `daily_usage` 行）被按 24h 估算窗口 → 伪 100% 覆盖（完整性趋势/区间统计） | `db.py` 新增 `has_daily_date()`；`server.py` `_coverage_window_for_day` / `_day_quality` / `_range_coverage_window` 三处 24h 估算分支加 daily 行存在前提，否则 null（与用量页"未开始监测"同口径） |

## 3. 复测结论

- 移动端/桌面双档复测：悬空类消失、单位统一、轴刻度整数千分位、页头同排。
- 数据库核对：data_gaps 无完全重复行；趋势接口对监测前日期返回 null coverage。
- 回归：`tests/test_strata_telemetry.py`（S1）、`tests/test_migration.py`（S6）、
  `tests/test_data_quality.py`（S7）新增单测；全量 unittest 通过。

## 4. 遗留（不阻塞发布）

- 移动端"自定义"弹层在极窄视口（<320px）仍可能两行换行——可接受，未改交互。
- 概览"并发"空闲态显示语义（serving/requested）已加 tooltip 说明，保持现状。