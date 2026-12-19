"""
collector.py — llama.cpp 纯旁路 Metrics 采集器（Phase 1/2/7 + Phase 11 可靠性）

行为：
- 定期 GET llama-server 的 /metrics（地址/间隔/超时全部来自统一配置，
  见 config.py：config.json 的 llama_server / collector 段），解析后打印结构化 JSON 快照；
- 只读取 /metrics 端点：不代理 OpenAI API、不修改请求、不启停/重启 llama-server、
  不接管 9091 端口。llama-server 独立运行，本进程崩溃也不影响它；
- llama-server 离线 / 超时 / 解析异常：本轮快照 online=false、全部字段 None，
  采集循环继续运行，程序不会因单次失败退出；服务器恢复后自动继续采集；
- 每次采集成功后，在一个 SQLite 事务内完成
  1) 更新 state（最后一次 Counter）
  2) 累加 daily_usage（按成功采集样本的时间戳归属本机日期——
     "Token usage is bucketed by the timestamp of the successful collection sample"）
  3) 插入 live_samples
  4) 删除超过保留时长的 live_samples（config.collector.live_retention_hours）
  数据库写入失败（重试后仍失败）只记录日志 + 状态不变（baseline 不更新，
  下一轮从旧 baseline 重新计算完整 delta），不破坏采集循环（stdout 保持纯 JSON）。

Counter delta 规则（llama-server 重启会让 Counter 从 0 重新开始）：
- 程序首次读到该 Counter：只建 baseline，delta = 0；
- current >= previous：delta = current - previous；
- current < previous：判定重启，delta = current，并记录 counter_reset 事件；
- 每个 Counter 独立做 reset detection（缺失的 Counter 保持旧 baseline，
  绝不把 None 当 0）；程序重启后从 state 表恢复，避免重复/漏计。

Phase 11 可靠性 / 数据正确性：
- 时间：wall clock 只用于日期/时间戳/日志；间隔与 gap 检测用 monotonic
  （clock.Clock 注入；FakeClock 用于测试/soak）；
- 样本有效性：HTTP 200 但两个核心 Counter（prompt / output）都缺失/不可解析
  -> sample_invalid：不更新 state、不产生 delta（保持最后有效 baseline）；
- 单指标 NaN/Inf/负值 -> 视为本轮缺失（保持旧 baseline）+ invalid_metric_value 事件；
- 已知缺口（data_gaps）：server_offline / monitor_restart / system_pause_or_sleep /
  invalid_metrics；缺口结束（下一个有效样本）时才写库并判定 possible_token_loss：
  核心 Counter 在恢复样本上发生 reset 且缺口 > poll*3 -> 可能有不可恢复 token 丢失
  （绝不"造数"补全丢失量）；
- 监控中（在线、无断档）的 counter reset 最多丢一个采集间隔的数据（采样粒度，
  不记 gap，README 已声明）；
- 日志：只记录状态转换 / 异常（不逐轮刷 ERROR）。

运行方式（项目根目录）：
    python collector.py                 # 常驻采集 + 落库（间隔见 config.json）
    python collector.py --once          # 只抓取一次后退出
    python collector.py --file f.txt    # 解析本地 metrics 文件（仅显示，不落库）
    python collector.py --no-db         # 不落库（纯显示）
    python collector.py --db PATH       # 覆盖数据库路径
    python collector.py --url URL --interval 10   # 覆盖 llama-server 地址 / 采集间隔
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

import httpx

from clock import Clock, default_clock
from config import AppConfig, apply_overrides, load_config, setup_logging, trust_env_for
from db import Database, local_date
from endpoint_state import (
    EndpointRegistry,
    classify_exception,
    classify_http_status,
)
from gap_tracker import GAP_THRESHOLD_FACTOR, OFFLINE_TOLERANCE, GapTracker
from metrics_parser import get_metric_by_label, get_metric_value, parse_metrics
from scheduling import DeadlineScheduler
from stats import TRACKED_COUNTERS, COUNTER_SHORT_NAMES, compute_deltas, counter_delta, mtp_accept_rate, tps
from strata_parser import server_identity

logger = logging.getLogger("llamamonitor.collector")

# Phase 11：核心 Counter（prompt / output）。两个都缺失/不可解析 -> sample_invalid。
# （cached / MTP 等辅助 Counter 缺失时只保持各自 baseline，不影响样本有效性。）
CORE_COUNTERS = (
    "llamacpp:prompt_tokens_total",
    "llamacpp:tokens_predicted_total",
)

# 缺口判定阈值倍数：相邻有效样本（monotonic）间隔 > poll_interval * 该值 -> 已知缺口
# （1.3.0：定义下沉到共享 gap_tracker.GapTracker，两个推理后端采集器共用）

# AUDIT-DATA-003：/metrics 响应大小上限（16 MB）。正常 llama-server 的 /metrics
# 只有几 KB；超过即视为异常响应（防御性上限），按离线处理，保护 TokenMonitor 内存。
MAX_METRICS_BYTES = 16 * 1024 * 1024

# 1.3.3：/slots 响应大小上限（防御性；正常几十 slot * 几 KB 字段）
MAX_SLOTS_BYTES = 1 * 1024 * 1024

# ---- 1.3.3：分层调度（秒）----
# HOT PATH（~1s）：/metrics + /slots **并行**（asyncio.gather；独立超时/故障隔离
# §28/§29）——activity = metrics + slots 联合判定（§6），实时 TPS 来自
# /slots 计数器 delta（§7）。慢 /slots 绝不阻塞 /metrics，反之亦然。
HOT_INTERVAL = 1.0       # HOT 循环 deadline 锚定间隔
HOT_TIMEOUT = 1.5        # HOT 端点请求超时（/metrics、/slots 各自独立）
# slot TPS 基线保护：monotonic 间隔 <= 该值不计算（防除零/抖动）
TPS_MIN_DT = 0.05

# 1.3.1 连续失败容忍（OFFLINE_TOLERANCE 定义在共享 gap_tracker，两个推理后端
# 采集器与前端 LM.poll.streakFail 共用同一阈值）：
# 连续 <5 次抓取失败（或无效 metrics）保留最近一次有效快照——数据与状态不变、
# 不翻转 online 标志、不记离线/无效事件；连续 >=5 次才切换。成功一次立即清零。

# llama.cpp 指标全名 -> 快照键名
# 键名与后续阶段 UI / 数据库使用的字段保持一致；缺失的指标一律为 None。
_METRIC_KEYS: dict[str, str] = {
    "llamacpp:prompt_tokens_total": "prompt_tokens_total",
    "llamacpp:prompt_tokens_cached_total": "cached_tokens_total",
    "llamacpp:prompt_seconds_total": "prompt_seconds_total",
    "llamacpp:tokens_predicted_total": "output_tokens_total",
    "llamacpp:tokens_predicted_seconds_total": "output_seconds_total",
    "llamacpp:n_decode_total": "n_decode_total",
    "llamacpp:n_tokens_max": "n_tokens_max",
    "llamacpp:spec_decode_num_draft_tokens_total": "draft_tokens_total",
    "llamacpp:spec_decode_num_accepted_tokens_total": "accepted_tokens_total",
    "llamacpp:spec_decode_num_drafts_total": "spec_drafts_total",
    "llamacpp:requests_processing": "requests_processing",
    "llamacpp:requests_deferred": "requests_deferred",
    "llamacpp:n_busy_slots_per_decode": "n_busy_slots_per_decode",
    "llamacpp:kv_cache_usage_ratio": "kv_cache_usage_ratio",  # Phase 9：KV Cache 使用率（0~1 gauge，存在才显示）
}

# Capability Detection（Phase 9）：llama.cpp 版本之间指标集合不完全一致，
# 每次成功解析后记录哪些功能可用（只记布尔值，不存原始 Prometheus 文本）
_CAPABILITY_SOURCES = {
    "kv_cache": "llamacpp:kv_cache_usage_ratio",
    "mtp": "llamacpp:spec_decode_num_draft_tokens_total",
    "requests": "llamacpp:requests_processing",
    "busy_slots": "llamacpp:n_busy_slots_per_decode",
    "n_tokens_max": "llamacpp:n_tokens_max",
    "drafts": "llamacpp:spec_decode_num_drafts_total",
}


def detect_capabilities(parsed: dict) -> dict:
    """
    由一次成功解析的结果计算能力位图（功能是否存在）。

    - 指标存在 -> True；不存在 -> False（缺失不报错、不崩溃）；
    - mtp_positions：仅当 per-position accepted 指标存在时为 True。
    """
    caps = {key: get_metric_value(parsed, name) is not None for key, name in _CAPABILITY_SOURCES.items()}
    caps["mtp_positions"] = parsed.get(_SPEC_PER_POS_METRIC) is not None
    return caps

# 特殊带标签指标：spec-decode 按位置的接受 token 数
_SPEC_PER_POS_METRIC = "llamacpp:spec_decode_num_accepted_tokens_per_pos_total"
_SPEC_PER_POS_KEY = "spec_accepted_per_position"


def _llama_identity(url: str) -> str:
    """1.6 项1：Counter baseline 命名空间身份（host:port[+非 root 路径]）。

    复用 Strata 的 server_identity（解析失败回退截断原串）——同主机端口换
    进程/多实例并行时 baseline 不互相污染（A→B 后 B 首轮不混入 A 的
    计数器）；同身份重启仍走 reset 检测（current < previous）。
    输入=基础地址（llama_server.url）而非 metrics_url：metrics_path 变化
    是同一服务（baseline 必须延续）；非 root 基础路径（网关路由）才区分服务。
    """
    return server_identity(url)


def _spec_pos_state_key(position: str) -> str:
    """
    per-position accepted 计数器在 state 表中的键。

    形如 'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position=0}'，
    与无标签指标的全名天然区分，互不冲突。
    """
    return f"{_SPEC_PER_POS_METRIC}{{position={position}}}"

# context_max 的候选指标：优先 llamacpp:context_max，
# 部分构建只提供 llamacpp:context_available（可用上下文），都没有则 None（UI 显示 N/A）
_CONTEXT_CANDIDATES = ("llamacpp:context_max", "llamacpp:context_available")


def _to_json_number(value: float | None):
    """
    把 Prometheus float 转成便于 JSON 展示的数字：

    - None / NaN -> None（NaN 不是合法 JSON 数值，按不可用处理）；
    - +-Inf -> None（标准 JSON 无法表达，按不可用处理）；
    - 整数值 float -> int（168507.0 -> 168507，保持输出干净）；
    - 其余保持 float。
    """
    if value is None or value != value:  # NaN
        return None
    if value in (float("inf"), float("-inf")):
        return None
    return int(value) if float(value).is_integer() else float(value)


def _context_max(parsed: dict) -> float | None:
    """读取 context_max gauge；候选指标都缺失时返回 None。"""
    for name in _CONTEXT_CANDIDATES:
        value = get_metric_value(parsed, name)
        if value is not None:
            return value
    return None


def build_snapshot(parsed: dict) -> dict:
    """由 parse_metrics 结果构建结构化快照；缺失字段一律为 None。"""
    snapshot: dict = {"online": True}
    for metric_name, key in _METRIC_KEYS.items():
        snapshot[key] = _to_json_number(get_metric_value(parsed, metric_name))
    per_position = get_metric_by_label(parsed, _SPEC_PER_POS_METRIC, "position")
    if per_position is None:
        snapshot[_SPEC_PER_POS_KEY] = None
    else:
        # position 为数字时按数值排序，非数字排在后面
        ordered = sorted(
            per_position.items(),
            key=lambda kv: (0, int(kv[0])) if kv[0].isdigit() else (1, kv[0]),
        )
        snapshot[_SPEC_PER_POS_KEY] = {pos: _to_json_number(val) for pos, val in ordered}
    # context_max gauge（候选指标都缺失时为 None）
    snapshot["context_max"] = _to_json_number(_context_max(parsed))
    return snapshot


def offline_snapshot() -> dict:
    """离线快照：键集与 build_snapshot 完全一致，字段全 None，online=false。"""
    snapshot: dict = {"online": False}
    for key in _METRIC_KEYS.values():
        snapshot[key] = None
    snapshot[_SPEC_PER_POS_KEY] = None
    snapshot["context_max"] = None
    return snapshot


class MetricsCollector:
    """
    常驻异步采集器。

    - 单次抓取的任何异常都视为离线，绝不向外抛出；
    - 配置 db（Database）后，每次采集成功会在单事务内落库（见模块 docstring）。
    """

    def __init__(self, config: AppConfig, db: Database | None = None, clock: Clock | None = None) -> None:
        """
        显式接收统一配置（config.load_config() 的结果），不在 import 时创建全局单例。
        metrics_url / interval / timeout 全部由 config 派生：
        config.llama_server.{url,metrics_path,timeout_seconds} /
        config.collector.poll_interval_seconds

        clock：Phase 11 时间抽象（None -> SystemClock）。测试/soak 注入 FakeClock。
        """
        self.config = config
        self.metrics_url = config.metrics_url
        # 1.6 项1：Counter baseline 命名空间身份——state 表键前缀
        # llama:{identity}:{metric}；服务切换/重启不跨服务混算 delta。
        # 身份=基础地址（llama_server.url）而非 metrics_url：metrics_path
        # 变化是同一服务（baseline 必须延续）。
        self._identity = _llama_identity(config.llama_server.url)
        self.interval = config.collector.poll_interval_seconds
        self.timeout = config.llama_server.timeout_seconds
        # 1.5.0 阶段二：API Key（Authorization: Bearer；空 = 不发送，1.4.x 行为）
        # + WARM 调度器引用（poll_interval 热更经 apply_config_update 改 sched.interval）
        self.api_key = getattr(config.llama_server, "api_key", "") or ""
        self._warm_sched = None
        self._hot_sched = None  # 1.5.0 阶段三：BackendScheduler 审计/运行时控制引用
        self.db = db
        self.clock = clock or default_clock
        self.last_db_error: Exception | None = None
        self.last_snapshot: dict | None = None  # 最近一次快照（含离线轮）
        self.last_update: float | None = None   # 最近一次采集完成时刻（Unix 秒）
        self._last_online: bool | None = None   # 上一轮在线状态（用于状态变化日志）
        # Phase 9：最近一次成功解析的指标能力位图（/api/runtime 的 capabilities 用）
        self.capabilities: dict = {}
        # 跨轮复用的 HTTP 客户端（keep-alive 连接池）：部分 Windows 机器上"每次
        # 新建连接的首个请求"有 ~1s 级开销，复用连接后单轮抓取从 ~1.5s 降到 ~10ms。
        self._http: httpx.AsyncClient | None = None
        self._http_loop = None
        self._http_sig = None  # 客户端重建签名（timeout, api_key, metrics_url）——1.5.0 阶段二
        # ---- Phase 11：缺口 / 数据质量追踪（1.3.0 起由共享 GapTracker 承载；
        # ---- Strata 采集器使用同一实现，保证两个后端的缺口语义完全一致） ----
        self._gaps = GapTracker(self.interval, self.clock)
        # 上一轮是否"有效样本"（用于 sample_invalid 状态转换日志/事件）
        self._last_sample_valid: bool | None = None
        # 上一轮检测到 reset 的核心 Counter（用于"恢复样本"判定 possible_token_loss）
        self._core_reset_on_last_sample: bool = False
        # 本轮值不可用（NaN/Inf/负值）的指标名集合（invalid_metric_value 状态转换去重用）
        self._invalid_metrics: set[str] = set()
        # 1.3.1：连续抓取失败 / 连续无效 metrics 计数（<OFFLINE_TOLERANCE 保留上次快照）
        self._offline_streak = 0
        self._invalid_streak = 0
        # 1.3.2：Router 多模型模式——runtime collector 检测到 llama Router 后
        # 注入被监控模型：/metrics?model=<urlencoded>&autoload=false
        # （autoload=false 保证只读：绝不触发模型自动加载）
        self.router_model: str | None = None
        # ---- 1.3.3：分层采集状态（HOT 并行 /metrics+/slots + 实时 TPS +
        # ---- 端点健康 + 新鲜度；与 StrataCollector 同架构）----
        self.hot_interval = HOT_INTERVAL
        # 端点健康状态（§16 故障隔离：每端点独立 available/age/连续失败/错误分类）
        self.endpoints = EndpointRegistry()
        # 新鲜度（§14：live_last_update = 最近一次 HOT PATH 成功取得实时数据
        # 的时刻——/metrics 与 /slots 任一成功即推进；COLD 任务不推进它）
        self.sample_timestamp: float | None = None
        self.live_last_update: float | None = None
        self.sequence: int = 0          # 单调样本序号（前端竞态防护 §23）
        # 1.6 项4：采集链诊断时间戳（attempt=实际发起抓取；success=取得新鲜
        # 数据；persisted=落库成功——三者分离才能区分"没抓/抓了没存/存了没见"）
        self.last_attempt_at: float | None = None
        self.last_success_at: float | None = None
        self.last_persisted_at: float | None = None
        # activity（§6 判定规则；每 HOT 轮重算，失败保留上一轮并标注 stale）
        self.activity_state: dict | None = None
        self._last_activity: dict | None = None
        # requests/slots 摘要（§12；严格 0-vs-null）
        self.requests_state: dict | None = None
        # /slots 白名单快照（HOT 轮更新；/api/llama/slots 与 runtime 镜像共用）
        self.slots: list[dict] = []
        self.last_slots_update: float | None = None
        # 实时 TPS（§7：/slots 计数器 delta / monotonic 间隔；None = 尚无新鲜 delta）
        self.realtime_decode_tps: float | None = None
        self.realtime_prompt_tps: float | None = None
        # 每 slot 的 TPS 基线：{(slot_id, id_task): {"dec","prp","mono"}}
        # slot id 或 id_task 变化 -> 重设基线（不跨任务混算）；server 重启清零
        self._slot_tps_state: dict[tuple, dict] = {}
        # HOT 循环诊断（§31：/api/realtime diagnostics）
        self.last_hot_duration_s: float = 0.0
        self.hot_overrun: bool = False
        self.hot_overrun_count: int = 0
        # 后台任务句柄（single-flight：每类任务最多一个 in-flight）
        self._started = False
        self._hot_task: asyncio.Task | None = None
        self._warm_task: asyncio.Task | None = None
        # 1.5.0 A13：_cold_tasks/_cold_inflight 死声明已删除——声明后从未填充
        # （llama 低频端点采集在 strata_collector 的 COLD 循环）。
        # 每 HOT 轮完成后的回调（server 层刷新 app_state / runtime 同步）
        self.on_hot_round = None
        # HOT 预校验通过的待落库样本 (parsed, snapshot, now_wall, now_mono)；
        # WARM 轮消费。失败/无效轮置 None——绝不拿旧样本重算 delta（会误关缺口）
        self._pending_sample: tuple | None = None

    # ---- 1.3.2：Router 模型查询参数 ----

    def set_router_model(self, model_id: str | None) -> None:
        """由 server 层在 runtime collector 报告 Router 模型变化时调用。"""
        self.router_model = (model_id or None)

    @property
    def metrics_fetch_url(self) -> str:
        """实际抓取的 /metrics 地址（Router 模式追加 model + autoload=false）。"""
        if not self.router_model:
            return self.metrics_url
        from urllib.parse import quote
        sep = "&" if "?" in self.metrics_url else "?"
        return f"{self.metrics_url}{sep}model={quote(self.router_model, safe='')}&autoload=false"

    # ---- Phase 11：缺口 / 重启 钩子（1.3.0：实现下沉到共享 gap_tracker.GapTracker）----

    @property
    def _last_valid(self) -> tuple[float, float] | None:
        """最近一次"有效样本"的 (wall, mono)（server 端点直接读；API 兼容）。"""
        return self._gaps._last_valid

    def gap_threshold(self) -> float:
        """相邻有效样本（monotonic）间隔超过该秒数视为已知缺口。"""
        return self._gaps.gap_threshold()

    def maybe_note_restart_gap(self) -> None:
        """
        启动时调用一次：若 state 表已有 baseline（说明本进程不是第一次运行 monitor），
        记录"上一进程最后写库时刻"，首个有效样本到来时补记 monitor_restart 缺口。
        全新库（无任何 baseline）不记（没有可对比的上一段）。
        """
        if self.db is None:
            return
        self._gaps.maybe_note_restart_gap(
            lambda: (self.db.get_first_and_last_sample() or (None, None))[1]
        )

    def open_gap_property(self) -> dict | None:
        """供 API 读取当前未结束缺口（{start_timestamp, reason, duration_seconds}）。"""
        return self._gaps.open_gap_property()

    def _maybe_open_gap(self, now_wall: float, now_mono: float, reason: str) -> None:
        """在 now 时刻开启一个缺口（若已有未结束缺口则不重复开启）。"""
        self._gaps.open_gap(reason, now_wall, now_mono, source="llama")

    def _close_open_gap(self, now_wall: float, core_reset: bool) -> None:
        """在 now 时刻结束未结束缺口并写库（possible_token_loss 判定见 gap_tracker）。"""
        self._gaps.close_open_gap(self.db, now_wall, core_reset, source="llama")

    def _get_client(self) -> httpx.AsyncClient:
        """懒创建并复用 AsyncClient；事件循环变化（测试多 asyncio.run 场景）
        或 timeout/api_key/metrics_url 热更（1.5.0 阶段二）时重建。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        sig = (self.timeout, self.api_key, self.metrics_url)
        if self._http is None or self._http_loop is not loop or self._http_sig != sig:
            # AUDIT-ASYNC-004：keepalive 过期时间必须显著大于采集间隔——默认 5s 与
            # 常见 5s 间隔相等，导致每轮 TCP 全重连（稳态 ~48 个 TIME_WAIT/小时）。
            # 下限 30s，并覆盖 interval 的 4 倍（interval 大时 keep-alive 仍然有效）。
            keepalive = max(30.0, self.interval * 4)
            headers = {}
            # 1.5.0 阶段二（C6）：llama.cpp 也发送 API Key（1.4.x 仅 Strata 发送）
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._http = httpx.AsyncClient(
                timeout=self.timeout,
                limits=httpx.Limits(keepalive_expiry=keepalive),
                # RC-004：指向本地/内网地址的 metrics 端点不走系统代理——
                # 死代理（注册表 ProxyEnable=1 但客户端未运行）会把环回请求
                # 全发到一个无人监听的 127.0.0.1:port，采集永远离线。
                trust_env=trust_env_for(self.metrics_url),
                headers=headers,
            )
            self._http_loop = loop
            self._http_sig = sig
        return self._http

    async def aclose(self) -> None:
        """关闭 HTTP 客户端（幂等；由 lifespan 关闭路径调用）。"""
        # 1.3.3：先取消全部后台采集任务（HOT/WARM），再关 HTTP client
        if self._started:
            await self.stop_tasks()
        if self._http is not None:
            try:
                await self._http.aclose()
            except Exception:
                pass
            self._http = None
            self._http_loop = None

    def shutdown(self) -> None:
        """
        优雅停止（幂等；lifespan/desktop 关闭路径调用）：
        1) 落盘当前未结束缺口（进程退出前最后已知状态）；
        2) 记 monitor_stop 事件。
        与 aclose() 分工：shutdown 管 DB 侧收尾，aclose 管 HTTP 收尾。
        """
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        if self.db is None:
            return
        now = self.clock.now()
        # 落盘未结束缺口 + 重启断档补记（共享 GapTracker；source=llama/application）
        self._gaps.finalize_on_shutdown(self.db, now)
        try:
            self.db.record_event("monitor_stop", "info", "collector", {}, now=now)
        except Exception as exc:
            logger.warning("写入 monitor_stop 事件失败: %r", exc)

    @property
    def slots_url(self) -> str:
        """/slots 地址（与 /metrics 同基址；1.3.3 HOT PATH 并行抓取）。"""
        base = (self.config.llama_server.url or "").rstrip("/")
        return base + "/slots"

    def _record_endpoint(self, name: str, now_wall: float, now_mono: float,
                         error: str | None) -> None:
        """记录端点尝试结果（状态转换才记日志，不逐轮刷屏 §32）。"""
        st = self.endpoints.get(name)
        prev_error = st.last_error
        if error is None:
            was_available = st.available
            st.record_success(now_wall, now_mono)
            if not was_available:
                logger.info("llama 端点 %s 恢复可用", name)
        else:
            st.record_failure(now_wall, now_mono, error)
            if not st.available and (prev_error != error
                                     or st.consecutive_failures in (1, 5, 10, 30)):
                logger.warning("llama 端点 %s 不可用（%s，连续 %d 次）",
                               name, error, st.consecutive_failures)

    async def _fetch_parsed(self) -> dict | None:
        """
        抓取并解析 /metrics（1.3.3：HOT PATH，独立 HOT_TIMEOUT 超时 +
        端点健康记录）。

        成功返回 parse_metrics 结果；任何失败（网络错误/超时/非 200）返回 None（按离线处理）。
        测试中可用同名属性覆盖此方法来注入固定文本。

        AUDIT-DATA-003：流式读取 + MAX_METRICS_BYTES 上限——原 `response.text` 无大小
        限制，异常 metrics server 一次返回数 GB 会把 TokenMonitor 内存打爆。
        """
        now_wall = self.clock.now()
        now_mono = self.clock.monotonic()
        try:
            client = self._get_client()
            fetch_url = self.metrics_fetch_url
            async with client.stream("GET", fetch_url,
                                     timeout=HOT_TIMEOUT) as response:
                # 显式状态码判定（501->unsupported 等，不能靠 raise_for_status
                # 的 HTTPStatusError 兜底成 temporarily_unavailable）
                if response.status_code != 200:
                    self._record_endpoint(
                        "metrics", now_wall, now_mono,
                        classify_http_status(response.status_code))
                    return None
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_METRICS_BYTES:
                        logger.warning(
                            "/metrics 响应超过 %.0f MB 上限，按离线处理: %s",
                            MAX_METRICS_BYTES / 1048576, fetch_url,
                        )
                        self._record_endpoint("metrics", now_wall, now_mono,
                                              "response_too_large")
                        return None
                    chunks.append(chunk)
            text = b"".join(chunks).decode("utf-8", "replace")
            self._record_endpoint("metrics", now_wall, now_mono, None)
            return parse_metrics(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_endpoint("metrics", now_wall, now_mono,
                                  classify_exception(exc))
            return None

    async def _fetch_slots(self) -> list | None:
        """
        1.3.3 HOT PATH：GET /slots（与 /metrics **并行**、独立 HOT_TIMEOUT 超时、
        独立端点健康记录——§28/§29 故障隔离：/slots 失败不影响 /metrics，
        activity 由 metrics 侧独立判定；反之亦然）。

        成功返回白名单 slot list（sanitize_slot；prompt 文本一律丢弃）；
        失败（网络/超时/非 200/超大/坏 JSON/非 list）返回 None。
        """
        now_wall = self.clock.now()
        now_mono = self.clock.monotonic()
        try:
            client = self._get_client()
            response = await client.get(self.slots_url, timeout=HOT_TIMEOUT)
            if response.status_code != 200:
                self._record_endpoint(
                    "slots", now_wall, now_mono,
                    classify_http_status(response.status_code))
                return None
            body = response.content
            if len(body) > MAX_SLOTS_BYTES:
                self._record_endpoint("slots", now_wall, now_mono,
                                      "response_too_large")
                return None
            payload = json.loads(body.decode("utf-8", "replace"))
            if not isinstance(payload, list):
                self._record_endpoint("slots", now_wall, now_mono,
                                      "invalid_response")
                return None
            self._record_endpoint("slots", now_wall, now_mono, None)
            from llama_runtime_collector import sanitize_slot
            return [sanitize_slot(s) for s in payload if isinstance(s, dict)]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_endpoint("slots", now_wall, now_mono,
                                  classify_exception(exc))
            return None

    # ---- 1.3.3 分层采集：HOT（并行 /metrics + /slots）/ WARM（落库） ----

    def _is_usable_counter_values(self, parsed: dict) -> bool:
        """sample_invalid 判定（1.3.2 语义不变）：没有任何可用 Counter -> 无效。"""
        counter_values = [get_metric_value(parsed, name) for name in TRACKED_COUNTERS]
        per_pos = get_metric_by_label(parsed, _SPEC_PER_POS_METRIC, "position") or {}
        counter_values.extend(per_pos.values())
        return any(self._is_usable_number(v) for v in counter_values)

    async def hot_round(self) -> dict:
        """
        1.3.3 HOT PATH（~1s，由 _hot_loop 的 deadline 调度驱动）：

        **并行**抓取 /metrics + /slots（asyncio.gather；各自独立 1.5s 超时与
        独立端点健康记录——慢 /slots 绝不阻塞 /metrics，反之亦然，§28/§29），
        然后**立即**更新内存态：快照 / capabilities / slots / activity /
        实时 TPS / sample_timestamp / sequence。不写数据库（WARM 轮负责）。

        activity 判定（§6，绝不单一指标、绝不用
        predicted/prompt_tokens_seconds==0 判忙闲）：
        - metrics requests_processing > 0 -> active；
        - 任一 /slots[].is_processing == true -> active；
        - 仅当 requests_processing == 0 且全部 slot 为 false 才 idle；
        - requests_deferred > 0 = 排队中；
        - 故障隔离：metrics processing=1 但 /slots 失败 -> 仍 active；
          metrics=0 但某 slot is_processing=true -> active。
        metrics 失败轮保留上一轮 activity（标注 stale，不翻 idle，§15/§29）。

        实时 TPS（§7）：/slots 每 slot 计数器 delta / monotonic 间隔
        （decode=Δn_decoded/Δt，prompt=Δn_prompt_tokens_processed/Δt）；
        slot id 或 id_task 变化 -> 重设基线（不跨任务混算）；
        服务端重启（连续 >=5 轮离线）清零基线。

        失败语义（1.3.1 容忍不变）：连续 <5 次失败保留上一快照与 activity
        （不翻 idle、不记离线事件）；>=5 次才切离线表现。
        """
        now_wall = self.clock.now()
        now_mono = self.clock.monotonic()
        self.last_attempt_at = now_wall  # 1.6 项4：本轮实际发起抓取（含节流轮）
        # 1.6 项1：轮首捕获身份——抓取期间服务地址切换时，pending/落库仍按
        # 旧身份命名空间写入（旧请求延迟返回不污染新服务 baseline）
        round_identity = self._identity

        # 1) 并行抓取 /metrics + /slots（独立错误处理，互不阻塞）
        # §18：/metrics 能力型错误（unsupported/auth/rate_limited）期间
        # 恢复探测按 15s 节流——不每秒重复请求已知 501 的端点
        metrics_skipped = False
        if self.endpoints.get("metrics").should_poll(now_mono):
            parsed, slots_raw = await asyncio.gather(
                self._fetch_parsed(), self._fetch_slots())
        else:
            # 1.6：能力退避节流轮（skip≠failure）——不计失败、不开缺口、
            # 不清 pending（/slots 本轮成功则快照仍为最近有效值）
            metrics_skipped = True
            parsed = None
            slots_raw = await self._fetch_slots()
        # 1.6 项1：抓取期间服务已切换——旧服务在途结果整体丢弃：pending 已由
        # apply_config_update 按旧身份 flush；内存态归新服务，旧轮不回写
        # （避免旧 /slots 计数器混入新服务的 slot TPS 基线）
        if round_identity != self._identity:
            return (self.last_snapshot
                    if self.last_snapshot is not None
                    else offline_snapshot())
        slots_ok = slots_raw is not None
        if slots_ok:
            self.slots = slots_raw
            self.last_slots_update = now_wall

        if parsed is None:
            if metrics_skipped:
                # 节流轮快照保持最近有效值（与容忍分支同语义，但不计 streak）
                snapshot = (self.last_snapshot
                            if self.last_snapshot is not None
                            else offline_snapshot())
            else:
                self._offline_streak += 1
                # 离线轮：开启 server_offline 缺口（起点 = 上一个有效样本的 wall+mono）
                start_wall, start_mono = (
                    (self._last_valid[0], self._last_valid[1]) if self._last_valid else (now_wall, now_mono)
                )
                self._maybe_open_gap(start_wall, start_mono, "server_offline")
                self._pending_sample = None  # 失败轮不重放旧样本（会误关缺口/重复落库）
                if self._offline_streak < OFFLINE_TOLERANCE:
                    # 1.3.1 容忍：连续 <5 次抓取失败保留最近一次有效快照——
                    # 数据与 online 标志不变（不翻转状态、不记 server_offline 事件）；
                    # 连续 >=5 次才切离线。
                    snapshot = (self.last_snapshot
                                if self.last_snapshot is not None
                                else offline_snapshot())
                else:
                    snapshot = offline_snapshot()
                    # 服务端离线（**越限时刻一次性**清零实时 TPS 基线，恢复后重建，
                    # 不跨重启混算）。只在 streak 恰好越过阈值的那一轮清——离线持续
                    # 期间（如 /metrics 501 被 15s 节流的构建）每轮都清会让
                    # /slots 计数器 delta 永远没有存活两轮的机会（TPS 恒 None）。
                    if self._offline_streak == OFFLINE_TOLERANCE:
                        self._slot_tps_state = {}
        else:
            # 成功一次即清零连续失败计数（离线容忍 + 无效容忍）
            self._offline_streak = 0
            snapshot = build_snapshot(parsed)
            self.capabilities = detect_capabilities(parsed)
            # sample_invalid 判定：HTTP 200 但**没有任何可用 Counter**（metrics 为空 /
            # 全是不可解析值）。个别 Counter 缺失（含核心 prompt/output）不算 invalid——
            # 按"缺失保持旧 baseline"的 per-metric 规则处理。
            if not self._is_usable_counter_values(parsed):
                self._invalid_streak += 1
                # 不更新 state、不产生 delta（保持最后有效 baseline）
                start_wall, start_mono = (
                    (self._last_valid[0], self._last_valid[1])
                    if self._last_valid else (now_wall, now_mono)
                )
                self._maybe_open_gap(start_wall, start_mono, "invalid_metrics")
                self._pending_sample = None
                if self._invalid_streak < OFFLINE_TOLERANCE:
                    # 1.3.1 容忍：连续 <5 次无效 metrics 保留最近一次快照——
                    # 字段不置空、online 保持（前端不清空），不记 invalid_metrics 事件；
                    # 连续 >=5 次才按无效快照暴露（字段 None）。
                    snapshot = (self.last_snapshot
                                if self.last_snapshot is not None
                                else snapshot)
            else:
                self._invalid_streak = 0
                # 预校验通过：快照即刻发布；DB 写入在 WARM 轮
                # （_persist_round 消费 pending——绝不拿旧样本重算 delta）
                snapshot["_valid"] = True
                # 1.6 项1：5 元组携带轮首身份——WARM 落库/切换 flush 按样本
                # 所属服务命名空间写入（旧请求延迟返回不重复计数）
                self._pending_sample = (parsed, snapshot, now_wall, now_mono,
                                        round_identity)

        # 2) 实时 TPS（/slots delta；失败轮不动旧值，恢复后自然更新）
        if slots_ok:
            self._update_slot_tps(self.slots, now_mono)

        # 3) activity（成功轮按最新数据重算；失败轮保留上一轮并标注 stale）
        self._compute_activity(parsed, slots_ok)

        # 4) 新鲜度（仅 HOT 成功时推进——/metrics 与 /slots 任一成功即已取得
        #    实时数据；COLD 任务不推进它，§14）
        if parsed is not None or slots_ok:
            self.sample_timestamp = now_wall
            self.live_last_update = now_wall
            self.last_success_at = now_wall  # 1.6 项4：本轮取得新鲜数据
            self.sequence += 1

        # 5) 在线/离线 + 有效/无效 状态转换才写日志与事件（正常每轮不打日志）
        online = snapshot["online"]
        sample_valid = bool(parsed is not None and snapshot.get("_valid", False))
        if self._last_online is not None and online != self._last_online:
            if online:
                logger.info("llama-server 恢复在线: %s", self.metrics_url)
                if self.db is not None:
                    self.db.record_event("server_online", "info", "collector",
                                         {"url": self.metrics_url}, now=now_wall)
            else:
                logger.warning("llama-server 离线（%s 抓取失败），采集循环继续", self.metrics_url)
                if self.db is not None:
                    self.db.record_event("server_offline", "warning", "collector",
                                         {"url": self.metrics_url}, now=now_wall)
        self._last_online = online
        # valid/invalid 转换只在 metrics 实际可读（parsed 非 None）时判定：
        # 离线轮（抓取失败）的"无效"由 server_offline 状态/缺口表达，
        # 不在此处重复记 invalid_metrics 事件（避免一次离线开始产生两条事件）
        if parsed is not None:
            if self._last_sample_valid is not None and sample_valid != self._last_sample_valid:
                if sample_valid:
                    logger.info("metrics 恢复有效（核心 Counter 可读）")
                    if self.db is not None:
                        self.db.record_event("metrics_valid", "info", "collector", {}, now=now_wall)
                else:
                    logger.warning("sample_invalid：metrics 可读但核心 Counter（prompt/output）缺失或不可解析，本轮不落盘")
                    if self.db is not None:
                        self.db.record_event("invalid_metrics", "warning", "collector", {}, now=now_wall)
            self._last_sample_valid = sample_valid
        # 记录最新快照与完成时刻（供 FastAPI /api/status 读取）
        self.last_snapshot = snapshot
        self.last_update = self.clock.now()
        return snapshot

    def _compute_activity(self, parsed: dict | None, slots_ok: bool) -> None:
        """
        activity 判定（1.3.3 §6；多源联合、绝不单一指标）：
        1) metrics requests_processing > 0 -> active；
        2) 任一 /slots[].is_processing == true -> active；
        3) 仅当 requests_processing == 0 且全部 slot 为 false 才 idle；
        4) requests_deferred > 0 = queued（排队中）；
        5) 两源都失败的轮：保留上一轮 activity（stale，不翻 idle）。
        请求/槽位计数存 self.requests_state（/api/realtime 的 requests/slots 块）。
        """
        rp = rd = None
        if parsed is not None:
            rp = get_metric_value(parsed, "llamacpp:requests_processing")
            rd = get_metric_value(parsed, "llamacpp:requests_deferred")
            if not self._is_usable_number(rp):
                rp = None
            if not self._is_usable_number(rd):
                rd = None
            rp = float(rp) if rp is not None else None
            rd = float(rd) if rd is not None else None
        slots_processing = (
            any(bool(s.get("is_processing")) for s in self.slots) if slots_ok else False
        )

        if parsed is not None or slots_ok:
            active = (rp is not None and rp > 0) or slots_processing
            if parsed is not None and slots_ok:
                source, confidence = "llama.metrics+slots", "authoritative"
            elif parsed is not None:
                source, confidence = "llama.metrics", "secondary"  # slots 失败
            else:
                source, confidence = "llama.slots", "secondary"    # metrics 失败
            # phase（由 /slots 派生）：
            # 首选 n_decoded——>0 = decode 已开始，==0 = Prompt 处理中（§5）。
            # 不能用 n_prompt_tokens_processed < n_prompt_tokens 判据：
            # 1.3.3 实测新构建该字段受 prompt cache 影响（cached 部分不计数，
            # 永不满），且 decode 期间 n_prompt_tokens 持续增长——会把整个
            # decode 误判成 prompt。
            phase = None
            if slots_ok:
                for s in self.slots:
                    if not s.get("is_processing"):
                        continue
                    n_dec = s.get("n_decoded")
                    if not self._is_usable_number(n_dec):
                        nt = s.get("next_token")
                        if isinstance(nt, dict):
                            n_dec = nt.get("n_decoded")
                    if self._is_usable_number(n_dec):
                        phase = "decode" if float(n_dec) > 0 else "prompt"
                        break
                    # n_decoded 不可读（旧构建）：回退旧判据
                    n_pt = s.get("n_prompt_tokens")
                    n_pp = s.get("n_prompt_tokens_processed")
                    if (self._is_usable_number(n_pt)
                            and self._is_usable_number(n_pp)
                            and float(n_pp) < float(n_pt)):
                        phase = "prompt"
                        break
                    if phase is None:
                        phase = "decode"
            state = ("prompt" if phase == "prompt" else "decode") if active else "idle"
            act = {
                "active": active, "state": state, "phase": phase,
                "source": source, "confidence": confidence,
            }
        else:
            # 两源都失败：保留上一轮 activity（不翻 idle；§15/§29）。
            # stale: 前缀只加一层（上一轮已是 stale 时不重复累积）
            if self._last_activity is not None:
                act = dict(self._last_activity)
                _src = str(act.get("source") or "none")
                if _src.startswith("stale:"):
                    _src = _src[len("stale:"):]
                act["source"] = "stale:" + _src
                act["confidence"] = "stale"
            else:
                act = {
                    "active": False, "state": "unknown", "phase": None,
                    "source": "none", "confidence": "unknown",
                }
        self._last_activity = act
        self.activity_state = act
        # requests / slots 摘要（§12；严格 0-vs-null：拿不到 = None，绝不假 0）
        active_slots = sum(1 for s in self.slots if s.get("is_processing")) \
            if slots_ok else None
        total_slots = len(self.slots) if slots_ok else None
        self.requests_state = {
            "processing": int(rp) if rp is not None else (active_slots if active_slots is not None else None),
            "waiting": None,
            "queued": int(rd) if rd is not None else None,
            "slots_active": active_slots,
            "slots_total": total_slots if total_slots else None,
        }

    def _update_slot_tps(self, slots: list, now_mono: float) -> None:
        """
        实时 TPS（1.3.3 §7）：/slots 每 slot 计数器 delta / monotonic 间隔。

        - decode = Δn_decoded / Δt；prompt = Δn_prompt_tokens_processed / Δt；
        - key = (slot id, id_task)：slot id 或 id_task 变化 -> 重设基线
          （不跨任务混算）；服务端重启（连续 >=5 轮离线）清零基线；
        - Δt <= TPS_MIN_DT：本轮不计算（防除零；保持旧基线不丢区间）；
        - 计数器倒退（Δ<0）：异常 -> 只重设基线（绝不产出负 TPS）；
        - 无新鲜 delta（首轮 / 任务刚开始）：None（UI 显示 --，绝不假 0）。
        多 slot 同时活动时按 slot 求和（总吞吐口径）。
        """
        new_state: dict[tuple, dict] = {}
        dec_sum = 0.0
        prp_sum = 0.0
        any_fresh = False
        for s in slots:
            key = (s.get("id"), s.get("id_task"))
            # n_decoded：部分构建不在 slot 顶层，而在 next_token 归一化对象内
            # （1.3.3 实测 llama.cpp 新构建 /slots 顶层无 n_decoded）
            dec = s.get("n_decoded")
            if not self._is_usable_number(dec):
                nt = s.get("next_token")
                if isinstance(nt, dict):
                    dec = nt.get("n_decoded")
            prp = s.get("n_prompt_tokens_processed")
            if not self._is_usable_number(dec) and not self._is_usable_number(prp):
                continue  # 该 slot 无可读计数器（空闲占位）：不建基线
            cur = {
                "dec": float(dec) if self._is_usable_number(dec) else None,
                "prp": float(prp) if self._is_usable_number(prp) else None,
                "mono": now_mono,
            }
            prev = self._slot_tps_state.get(key)
            if prev is None:
                new_state[key] = cur  # 首次见到该任务：只建基线
                continue
            dt = now_mono - prev["mono"]
            if dt <= TPS_MIN_DT:
                new_state[key] = prev  # 间隔过短：保持旧基线（防除零）
                continue
            if prev["dec"] is not None and cur["dec"] is not None:
                d = cur["dec"] - prev["dec"]
                if d > 0:
                    dec_sum += d / dt
                    any_fresh = True
                # d < 0：倒退 -> 异常，只重设基线（不产负值）
            if prev["prp"] is not None and cur["prp"] is not None:
                p = cur["prp"] - prev["prp"]
                if p > 0:
                    prp_sum += p / dt
                    any_fresh = True
            new_state[key] = cur
        self._slot_tps_state = new_state
        if any_fresh:
            # 有新鲜 delta：0.0 是合法测量值（如 Prompt 处理中 decode 速度 = 0）
            self.realtime_decode_tps = round(dec_sum, 2) if dec_sum > 0 else 0.0
            self.realtime_prompt_tps = round(prp_sum, 2) if prp_sum > 0 else 0.0
        else:
            self.realtime_decode_tps = None
            self.realtime_prompt_tps = None

    def _persist_round(self) -> None:
        """
        1.3.3 WARM：消费 HOT 轮预校验通过的 pending 样本 -> 落库（2s 节奏）。

        HOT 轮只更新内存；历史库写入保持既有 2s 节奏（1s 实时刷新不会
        加倍 SQLite 写入，spec §24）。无 pending（离线/无效/已消费）时不写库
        ——绝不重放旧样本（会误关缺口、重复计数 delta）。落库时间戳用样本
        自身的采集时刻（HOT 轮 now），缺口判定以采样间隔为准。
        """
        pending = self._pending_sample
        if pending is None:
            return
        self._pending_sample = None
        # 1.6 项1：5 元组（identity=轮首捕获）；4 元组兼容（测试直接注入）
        if len(pending) >= 5:
            parsed, snapshot, now_wall, now_mono, identity = pending
        else:
            parsed, snapshot, now_wall, now_mono = pending
            identity = self._identity
        self._handle_valid_sample(parsed, snapshot, now_wall, now_mono,
                                  identity=identity)

    async def collect_once(self) -> dict:
        """一轮完整采集（1.3.3 兼容入口：测试 / 独立模式 / lifespan 首轮）。

        = HOT 轮（并行 /metrics+/slots + 内存态 + activity + 实时 TPS）
        + WARM 落库。1.3.3 生产路径改用 start() 多任务分层（HOT 1s / WARM 2s）。
        """
        snapshot = await self.hot_round()
        try:
            self._persist_round()
        except Exception as exc:
            logger.exception("llama WARM 落库轮错误（不影响 HOT）: %r", exc)
        return snapshot

    def realtime_payload(self) -> dict:
        """
        1.3.3 /api/realtime 数据源（spec §12/§31）：HOT PATH 最新态聚合。

        - activity：_compute_activity（§6 多源联合：metrics + slots）；
        - throughput：current = 实时 TPS（/slots 计数器 delta，§7；
          尚无新鲜 delta = None，绝不假 0）；average 由 server 层从
          live_samples 窗口计算（5 分钟加权平均，与 /api/throughput 同口径）；
        - requests / slots：_compute_activity 维护的 requests_state（0-vs-null）；
        - tokens：当前活动 slot 的 prompt/generated（无活动 slot = None）；
          max_tokens = slot 参数 max_tokens 或 n_tokens_max；
        - freshness：sample_timestamp = 最近 HOT 成功（/metrics 或 /slots）；
        - diagnostics：HOT 循环诊断 + 各端点健康（§16/§31）。
        严格 0-vs-null：缺失/不支持字段 = None。
        """
        now = self.clock.now()
        act = self.activity_state or {}
        req = self.requests_state or {}
        snap = self.last_snapshot or {}
        # 当前活动 slot 的 token 进度（无活动 slot = None，绝不假 0）
        prompt_now = generated_now = max_tokens_now = None
        for s in self.slots:
            if not s.get("is_processing"):
                continue
            n_pt = s.get("n_prompt_tokens")
            # n_decoded：部分构建在 next_token 归一化对象内（非 slot 顶层）
            n_dec = s.get("n_decoded")
            if not self._is_usable_number(n_dec):
                nt = s.get("next_token")
                if isinstance(nt, dict):
                    n_dec = nt.get("n_decoded")
            if self._is_usable_number(n_pt):
                prompt_now = float(n_pt)
            if self._is_usable_number(n_dec):
                generated_now = float(n_dec)
            mt = s.get("params", {}).get("max_tokens") \
                if isinstance(s.get("params"), dict) else None
            if not self._is_usable_number(mt):
                mt = None
            if self._is_usable_number(mt):
                max_tokens_now = float(mt)
            break
        if max_tokens_now is None and self._is_usable_number(
                (snap or {}).get("n_tokens_max")):
            max_tokens_now = float(snap["n_tokens_max"])
        age_ms = (
            int(max(0.0, (now - self.sample_timestamp) * 1000))
            if self.sample_timestamp is not None else None
        )
        # errors：仅不可用端点（可用端点不占 payload）
        _errors = {}
        for _name in self.endpoints.names():
            _st = self.endpoints.get(_name)
            if not _st.available:
                _errors[_name] = _st.to_dict(now)
        return {
            "provider": "llamacpp",
            "server_online": bool(snap.get("online")),
            "activity": {
                "active": act.get("active"),
                "state": act.get("state"),
                "phase": act.get("phase"),
                "source": act.get("source"),
                "confidence": act.get("confidence"),
            },
            "throughput": {
                "current_decode_tps": self.realtime_decode_tps,
                "current_prompt_tps": self.realtime_prompt_tps,
                "average_decode_tps": None,   # server 层填（DB 窗口平均）
                "average_prompt_tps": None,
            },
            "requests": {
                "processing": req.get("processing"),
                "waiting": req.get("waiting"),
                "queued": req.get("queued"),
            },
            "slots": {
                "active": req.get("slots_active"),
                "total": req.get("slots_total"),
            },
            "tokens": {
                "prompt": prompt_now,
                "generated": generated_now,
                "max_tokens": max_tokens_now,
            },
            "freshness": {
                "sample_timestamp": self.sample_timestamp,
                "age_ms": age_ms,
                "source": "llama.metrics+slots",
            },
            "errors": _errors,
            "diagnostics": {
                "hot_loop_interval_ms": int(round(self.hot_interval * 1000)),
                "last_hot_duration_ms": int(round(self.last_hot_duration_s * 1000)),
                "hot_overrun": self.hot_overrun,
                "hot_overrun_count": self.hot_overrun_count,
                "source": {
                    name: self.endpoints.get(name).to_dict(now)
                    for name in ("metrics", "slots", "status")
                },
            },
        }

    # ---- 1.3.3 任务编排（start / 循环 / 取消） ----

    def start(self) -> None:
        """
        启动 1.3.3 分层采集任务（幂等；lifespan 在首轮 collect_once 后调用）。

        - HOT 任务（1s deadline）：hot_round（并行 /metrics+/slots + 内存更新）；
        - WARM 任务（poll_interval，默认 2s）：_persist_round（Token 落库）。
        低频频点（/health /props /v1/models /lora /router /SSE）由
        LlamaRuntimeCollector 的独立任务负责（single-flight 见 1.3.3 改造）。
        """
        if self._started:
            return
        self._started = True
        loop = asyncio.get_running_loop()
        self._hot_task = loop.create_task(self._hot_loop(), name="llama-hot")
        self._warm_task = loop.create_task(self._warm_loop(), name="llama-warm")

    async def _hot_loop(self) -> None:
        """HOT 循环：monotonic deadline 调度（不漂移/不重叠/不追赶）。

        GAP-006 语义：hot_round 抛异常（理论上已内部捕获一切）只记日志，
        本轮仍用最近快照输出（每轮都有输出，循环不空转）。
        """
        sched = DeadlineScheduler(self.hot_interval, self.clock, name="llama-hot")
        self._hot_sched = sched  # 1.5.0 阶段三：注册表 provider 引用（public_scheds）

        async def _work() -> None:
            try:
                snap = await self.hot_round()
            except Exception:
                logger.exception("llama HOT 轮异常（已记录，继续下一轮）")
                snap = self.last_snapshot
            # 诊断镜像（/api/realtime diagnostics）
            self.last_hot_duration_s = sched.last_duration_s
            self.hot_overrun = sched.last_overrun
            self.hot_overrun_count = sched.overrun_count
            cb = self.on_hot_round
            if cb is not None and snap is not None:
                try:
                    cb(snap)
                except Exception:
                    logger.exception("llama on_hot_round 回调异常（不影响采集）")

        await sched.run(_work)

    async def _warm_loop(self) -> None:
        """WARM 循环：DB 落库（2s deadline）。"""
        sched = DeadlineScheduler(self.interval, self.clock, name="llama-warm")
        self._warm_sched = sched  # 1.5.0 阶段二：poll_interval 热更引用（apply_config_update）

        async def _work() -> None:
            try:
                self._persist_round()
            except Exception as exc:
                logger.exception("llama WARM 落库轮错误: %r", exc)

        await sched.run(_work)

    async def stop_tasks(self) -> None:
        """取消全部后台采集任务（shutdown；幂等；CancelledError 不外泄）。"""
        # 1.5.0 A13：_cold_tasks 死路径已删（声明后从未填充）
        tasks = [t for t in (self._hot_task, self._warm_task) if t is not None]
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._hot_task = None
        self._warm_task = None
        self._started = False

    def apply_config_update(self, new_cfg: "AppConfig", changed: list[str]) -> None:
        """
        1.5.0 阶段二：配置热生效（RuntimeConfigManager 提交成功后通知）。

        段对象已在共享 AppConfig 上原地替换（活读路径如 slots_url//health
        base 自动看到新值）；self.config 同时重绑为 new_cfg（内容与共享
        AppConfig 一致；测试注入场景下二者可能不是同一对象）。这里只刷新
        __init__ 期快照属性。HTTP 客户端按 (timeout, api_key, metrics_url)
        签名在下次 _get_client 时自动重建，无需显式动作。
        """
        old_metrics_url = self.metrics_url
        old_identity = self._identity
        self.config = new_cfg
        self.metrics_url = new_cfg.metrics_url
        # 1.6 项1：身份随基础地址重算（host:port[+非 root 路径]；
        # metrics_path 变化是同一服务，身份不变）
        self._identity = _llama_identity(new_cfg.llama_server.url)
        self.interval = new_cfg.collector.poll_interval_seconds
        self.timeout = new_cfg.llama_server.timeout_seconds
        self.api_key = getattr(new_cfg.llama_server, "api_key", "") or ""
        self._gaps.interval = self.interval
        if self._warm_sched is not None:
            # 1.6 项6：必须走 set_interval——DeadlineScheduler.run 每轮锚定
            # deadline（轮首 deadline = 轮首 + interval）且不自重锚，直接改
            # interval 属性会让旧周期跑到自然到期（如 60s 改 2s 后首轮仍等
            # 旧 deadline）。set_interval 唤醒等待 + 重锚。
            self._warm_sched.set_interval(self.interval)
        if self._identity != old_identity:
            # 1.6 项1（llama 侧）：服务身份变化（换地址/端口/路径）——旧服务
            # pending 先按旧身份落库（不静默丢失），再做定向隔离。
            if self._pending_sample is not None:
                pending = self._pending_sample
                self._pending_sample = None
                if len(pending) >= 5:
                    parsed, snapshot, now_wall, now_mono, ident = pending
                else:
                    parsed, snapshot, now_wall, now_mono = pending
                    ident = old_identity
                try:
                    self._handle_valid_sample(parsed, snapshot, now_wall,
                                              now_mono, identity=ident)
                except Exception:
                    logger.warning("服务切换：旧服务待落库样本落库失败（丢弃，identity=%s）",
                                   ident, exc_info=True)
            self._isolate_service(old_identity)

    def _isolate_service(self, old_identity: str) -> None:
        """1.6 项1：服务身份变化后的定向状态重置（对应 Strata _isolate_service）。

        - 旧服务未结束缺口显式收口，GapTracker 重建（新服务缺口从零开始）；
        - slot TPS 基线/失败 streak/有效样本参照不延续（否则旧服务攒的
          4 次失败 + 新服务首轮 = 误判离线）；
        - 四时间戳归零（1.6 项2：数据年龄从切换时刻起算，不继承旧服务）；
        - 内存态（快照/slots/activity/实时 TPS）清空，新服务首轮重建。
        """
        now_wall = self.clock.now()
        try:
            self._gaps.close_open_gap(self.db, now_wall, False, source="llama")
        except Exception:
            logger.debug("服务切换收口缺口异常（忽略）", exc_info=True)
        self._gaps = GapTracker(self.interval, self.clock)  # 重建即重置 _last_valid（只读属性）
        self._slot_tps_state = {}
        self._offline_streak = 0
        self._invalid_streak = 0
        self._core_reset_on_last_sample = False
        self._invalid_metrics = set()
        # 1.6 项2：四时间戳 + 实时新鲜度归零
        self.last_attempt_at = None
        self.last_success_at = None
        self.last_persisted_at = None
        self.sample_timestamp = None
        self.live_last_update = None
        self.last_update = None
        # 内存态（新服务首轮重建；容忍分支自然回退离线快照）
        self.last_snapshot = None
        self.slots = []
        self.last_slots_update = None
        self.capabilities = {}
        self.activity_state = None
        self._last_activity = None
        self.requests_state = None
        self.realtime_decode_tps = None
        self.realtime_prompt_tps = None
        self._last_online = None
        self._last_sample_valid = None
        self.router_model = None
        logger.info("llama-server 服务切换隔离完成: %s -> %s",
                    old_identity, self._identity)

    def public_scheds(self) -> dict:
        """
        1.5.0 阶段三：BackendScheduler provider（server lifespan 注册）。

        返回 {name: (category, sched, task)}——调度器在循环协程首步创建，
        注册表惰性解析（未创建时缺席，创建后自动出现）。
        """
        out: dict = {}
        if self._hot_sched is not None:
            out["llama-hot"] = ("collector", self._hot_sched, self._hot_task)
        if self._warm_sched is not None:
            out["llama-warm"] = ("collector", self._warm_sched, self._warm_task)
        return out

    def _is_usable_number(self, value) -> bool:
        """Counter 值是否可用：非 None、非 NaN/Inf、非负（负值视为不可解析）。"""
        if value is None:
            return False
        try:
            f = float(value)
        except (TypeError, ValueError):
            return False
        return f == f and f not in (float("inf"), float("-inf")) and f >= 0

    def _namespaced_state(self, identity: str | None = None) -> dict:
        """1.6 项1：读取指定服务身份的 Counter baseline（返回裸键 dict）。

        state 表全局共享（metric_name 主键），llama 按 `llama:{identity}:
        {metric}` 前缀命名空间隔离（Strata 同理用 `strata:{server_id}:`）；
        旧版裸键行与其它 provider 的行被前缀过滤天然排除——服务切换/重启
        不重复统计。identity 缺省=当前服务；切换 flush 的旧样本传旧身份。
        """
        if self.db is None:
            return {}
        ident = identity if identity is not None else self._identity
        prefix = f"llama:{ident}:"
        all_state = self.db.get_state()
        return {k[len(prefix):]: v for k, v in all_state.items()
                if k.startswith(prefix)}

    def _handle_valid_sample(self, parsed: dict, snapshot: dict, now_wall: float,
                             now_mono: float, identity: str | None = None) -> dict:
        """有效样本的完整处理：结束缺口 / 睡眠检测 / 持久化 / 重启缺口。

        1.6 项1：identity=样本所属服务身份（None=当前）——baseline 读取与
        state 写入均按该身份的命名空间。
        """
        # 1) 本轮是否检测到核心 Counter reset（persist 前预判，供缺口判定 possible_token_loss）
        #    1.6 项1：按身份命名空间读 baseline（旧版裸键/Strata 行被过滤）
        previous_state = self._namespaced_state(identity)
        core_reset = False
        for name in CORE_COUNTERS:
            current = get_metric_value(parsed, name)
            previous = previous_state.get(name)
            if self._is_usable_number(current) and previous is not None and float(current) < float(previous):
                core_reset = True

        # 2) 结束未结束缺口（server_offline / invalid_metrics）。
        #    保持开缺口时的原因：期间有轮询轮次发生（缺口由离线/无效轮开启）说明
        #    进程一直在运行，不能仅凭"monotonic 跨度大"改判为睡眠——5 分钟的
        #    真实 server 离线同样有 5 分钟的 monotonic 跨度。真正的睡眠/暂停
        #    （期间**没有**任何轮询轮次）由下面第 3 步的 mono 跳变检测记录。
        gap_was_open = self._gaps.open_gap_was_open
        if self._gaps.open_gap_was_open:
            self._close_open_gap(now_wall, core_reset)

        # 3) 睡眠/系统暂停：上一轮与本轮都有效（期间无离线/无效轮，即本样本前
        #    没有开启过缺口），但 monotonic 间隔超阈值（进程被系统挂起：
        #    offline 轮根本没发生，只能靠 monotonic 跳变发现）
        if not gap_was_open:
            self._gaps.on_sleep_gap(self.db, now_wall, now_mono, core_reset, source="llama")

        # 4) 持久化（单事务；失败 -> 保持旧 baseline，下轮重算完整 delta）
        # AUDIT-SEC-004：unavailable 若由**本进程写失败**触发（last_db_error 非空），
        # 必须继续尝试写——否则 protective mode 会跳过 persist，恢复分支永远执行不到，
        # 状态永久卡死。unavailable 来自启动 quick_check（last_db_error 为空）时保持
        # 原来的只读保护。
        write_blocked = (
            self.db is not None
            and self.db.health in ("corrupt", "unavailable", "incompatible")
            and self.last_db_error is None
        )
        if write_blocked:
            # protective mode：数据库不健康 -> 只读展示，停止修改类写（状态转换才记日志）
            if not getattr(self, "_protective_logged", False):
                logger.error("数据库处于 %s 状态（protective mode）：暂停写入，只读继续",
                             self.db.health)
                self._protective_logged = True
                self.db.record_event("database_protective_mode", "warning", "database",
                                     {"health": self.db.health}, now=now_wall)
        elif self.db is not None:
            if getattr(self, "_protective_logged", False):
                self._protective_logged = False
                logger.info("数据库恢复健康，写入继续")
            try:
                detail = self.persist_sample(parsed, now=now_wall,
                                             core_reset_seen=core_reset,
                                             identity=identity)
                self.last_persisted_at = now_wall  # 1.6 项4：落库成功才推进
                # 数据库从错误中恢复：上一轮写失败、本轮成功
                if self.last_db_error is not None:
                    logger.info("数据库写入恢复（上轮失败: %r）", self.last_db_error)
                    # AUDIT-SEC-004：配对恢复——上轮因只读置为 unavailable 的 health
                    # 在本轮写成功后回到 healthy（protective mode 自动解除）
                    if self.db.health == "unavailable":
                        self.db.set_health("healthy", None)
                    self.db.record_event("database_recovery", "info", "collector",
                                         {"previous_error": repr(self.last_db_error)}, now=now_wall)
                    self.last_db_error = None
            except Exception as exc:
                self.last_db_error = exc
                logger.warning("数据库写入失败（重试后仍失败），本轮跳过落盘、保持旧 baseline: %r", exc)
                # AUDIT-SEC-004："read-only database" 是持续状态（如整个数据目录被
                # 设为只读 / 磁盘满），原实现 health 永远保持 "healthy"，/api/health
                # 一直报 healthy 而数据实际全部丢失——现在更新健康状态。
                # （事件写入在只读库上也会失败，静默忽略：health 状态本身就是信号）
                if "readonly" in str(exc).lower() and self.db is not None and self.db.health == "healthy":
                    self.db.set_health("unavailable", f"database write failed: {exc!r}")
                    logger.error("数据库进入持续只读状态：health 更新为 unavailable（/api/health 同步反映）")
                    try:
                        self.db.record_event("database_write_failure", "error", "collector",
                                             {"error": repr(exc)}, now=now_wall)
                    except Exception:
                        pass

        # 5) monitor_restart 缺口：启动时置位 -> 首个有效样本时补记（上一进程断档）
        self._gaps.finalize_restart_gap(self.db, now_wall, core_reset, source="application")

        # 记录有效样本时刻（wall + mono）
        self._gaps.on_valid_sample(now_wall, now_mono)
        snapshot["_valid"] = True
        return snapshot

    # 非 seconds 的 Counter 都是"整数计数"（token / 次数），以 int 存储；
    # *_seconds_total 是真实小数（秒），以 float 存储。
    @staticmethod
    def _is_seconds_counter(name: str) -> bool:
        return name.endswith("_seconds_total")

    def _sanitize_counters(self, parsed: dict, previous_state: dict, now: float) -> dict:
        """
        读取所有被跟踪 Counter 的当前值并做 Phase 11 净化：
        - NaN / +Inf / -Inf / 负值 -> 视为本轮缺失（返回 None），保持旧 baseline，
          且（状态转换时）记一条 invalid_metric_value 事件——绝不把坏值当 0 或当 reset；
        - 合法值原样返回（float）。
        返回 {指标全名: float | None}。
        """
        raw = {name: get_metric_value(parsed, name) for name in TRACKED_COUNTERS}
        # per-position 也纳入净化（独立 Counter）
        per_pos = get_metric_by_label(parsed, _SPEC_PER_POS_METRIC, "position") or {}
        for pos, value in per_pos.items():
            raw[_spec_pos_state_key(pos)] = value

        new_invalid: set[str] = set()
        cleaned: dict[str, float | None] = {}
        for name, value in raw.items():
            if value is None:
                cleaned[name] = None
                continue
            if self._is_usable_number(value):
                cleaned[name] = float(value)
            else:
                cleaned[name] = None
                new_invalid.add(name)

        # invalid_metric_value 事件：只在"上轮可用 -> 本轮坏值"的状态转换时记（不逐轮刷屏）
        if self.db is not None:
            newly_bad = new_invalid - getattr(self, "_invalid_metrics", set())
            for name in sorted(newly_bad):
                self.db.record_event(
                    "invalid_metric_value", "warning", "collector",
                    {"metric": name, "raw": raw[name]}, now=now,
                )
        self._invalid_metrics = new_invalid
        return cleaned

    def persist_sample(
        self,
        parsed: dict,
        now: float | None = None,
        daily_date: str | None = None,
        core_reset_seen: bool = False,
        identity: str | None = None,
    ) -> dict:
        """
        由解析结果计算 delta / TPS / MTP，并在单个事务内写库（只在采集成功后调用）。

        - now: Unix 秒（默认当前时刻），同时用于 daily 归属日期与 48h 清理；
        - daily_date: 显式指定 daily 归属日期（测试用），默认取 now 对应的本机日期；
        - identity: Counter baseline 命名空间身份（1.6 项1；默认=当前服务——
          服务切换时 flush 的旧服务样本传旧身份）；
        - 缺失/坏值的 Counter 字段：delta=None，state 保持最后一次保存的值不更新
          （绝不把 None 当 0，也绝不把 None 当 reset）；
        - Counter reset（current < previous）：记 counter_reset 事件 + 日志；
        - core_reset_seen: 调用方（collect_once）在本轮已判定的核心 reset，
          用于缺口 possible_token_loss（persist 内独立重算用于事件，二者同源一致）。
        返回本轮计算明细（deltas / prompt_tps / decode_tps / mtp_accept_rate / daily_date）。
        """
        now = self.clock.now() if now is None else now
        daily = daily_date if daily_date is not None else local_date(now)

        # 1.6 项1：按身份命名空间读 baseline（旧版裸键/Strata 行被前缀过滤）
        previous_state = self._namespaced_state(identity)
        # Phase 11：先净化（NaN/Inf/负值 -> None + invalid_metric_value 事件）
        current_values = self._sanitize_counters(parsed, previous_state, now)
        deltas = compute_deltas(current_values, previous_state)

        # Counter reset 检测 -> 日志 + counter_reset 事件（llama-server 重启；每个 Counter 独立）
        for name in TRACKED_COUNTERS:
            current = current_values.get(name)
            previous = previous_state.get(name)
            if current is not None and previous is not None and current < previous:
                logger.warning("检测到 Counter 重置: %s (%.0f -> %.0f)", name, previous, current)
                if self.db is not None:
                    self.db.record_event(
                        "counter_reset", "warning", "collector",
                        {"metric": name, "previous": previous, "current": current},
                        now=now,
                    )

        # 本轮要保存的 Counter：缺失/坏值字段不出现（state 保持旧值）；
        # token 计数以 int 存储，seconds 以 float 存储
        # 1.6 项1：键带服务身份命名空间（llama:{identity}:{metric}）——多服务
        # 共库不互相污染；旧版裸键行成孤儿（被前缀过滤忽略，不重复统计）
        ident = identity if identity is not None else self._identity
        prefix = f"llama:{ident}:"
        state_values: dict[str, float | int] = {}
        for name, value in current_values.items():
            if value is None:
                continue
            state_values[prefix + name] = (
                value if self._is_seconds_counter(name) else int(value))

        # per-position accepted 计数器：每个 position 都是独立 Counter，
        # 同样的 reset detection；首次出现的 position 只建 baseline（delta=0）
        per_position = {
            k.split("position=")[-1].rstrip("}"): v
            for k, v in current_values.items()
            if k.startswith(_SPEC_PER_POS_METRIC) and v is not None
        }
        position_deltas: dict[str, float] = {}
        for pos, value in per_position.items():
            previous = previous_state.get(_spec_pos_state_key(pos))
            if previous is not None and value < previous:
                logger.warning("检测到 Counter 重置: %s (position=%s)", _SPEC_PER_POS_METRIC, pos)
                if self.db is not None:
                    self.db.record_event(
                        "counter_reset", "warning", "collector",
                        {"metric": f"{_SPEC_PER_POS_METRIC}{{position={pos}}}",
                         "previous": previous, "current": value},
                        now=now,
                    )
            delta = counter_delta(value, previous)
            state_values[prefix + _spec_pos_state_key(pos)] = int(value)
            if delta is not None:
                position_deltas[pos] = delta

        # TPS / MTP（分母 <=0 或分子缺失时为 None）
        prompt_tps = tps(deltas["prompt_tokens"], deltas["prompt_seconds"])
        decode_tps = tps(deltas["output_tokens"], deltas["predicted_seconds"])
        mtp = mtp_accept_rate(deltas["accepted_tokens"], deltas["draft_tokens"])

        # live_samples 行（gauge 直接取本轮值，缺失为 None）
        live_row = {
            "timestamp": int(now),
            "prompt_delta": deltas["prompt_tokens"],
            "cached_delta": deltas["cached_tokens"],
            "output_delta": deltas["output_tokens"],
            "prompt_tps": prompt_tps,
            "decode_tps": decode_tps,
            "requests_processing": get_metric_value(parsed, "llamacpp:requests_processing"),
            "requests_deferred": get_metric_value(parsed, "llamacpp:requests_deferred"),
            "context_max": _context_max(parsed),
            "mtp_accept_rate": mtp,
            # Phase 9：KV Cache 使用率 / 忙碌槽位（服务器无该指标时 NULL）
            "kv_cache_usage_ratio": get_metric_value(parsed, "llamacpp:kv_cache_usage_ratio"),
            "busy_slots": get_metric_value(parsed, "llamacpp:n_busy_slots_per_decode"),
            # Round 5：本轮 prompt/predicted 秒数 delta（窗口加权平均吞吐用；
            # 分母 <=0 / 缺失时为 None，与 prompt_tps/decode_tps 同口径）
            "prompt_seconds": deltas["prompt_seconds"],
            "predicted_seconds": deltas["predicted_seconds"],
        }

        # daily 累加增量（缺失字段按 0 计）
        daily_increments = {
            "prompt_tokens": deltas["prompt_tokens"] or 0,
            "cached_tokens": deltas["cached_tokens"] or 0,
            "output_tokens": deltas["output_tokens"] or 0,
            "draft_tokens": deltas["draft_tokens"] or 0,
            "accepted_tokens": deltas["accepted_tokens"] or 0,
            "prompt_seconds": deltas["prompt_seconds"] or 0,
            "predicted_seconds": deltas["predicted_seconds"] or 0,
            "draft_sequences": int(deltas["draft_sequences"] or 0),  # Phase 9
        }

        self.db.apply_sample(
            state_values,
            live_row,
            daily,
            daily_increments,
            now=now,
            position_increments={pos: delta for pos, delta in position_deltas.items() if delta > 0},
        )
        return {
            "deltas": deltas,
            "position_deltas": position_deltas,
            "prompt_tps": prompt_tps,
            "decode_tps": decode_tps,
            "mtp_accept_rate": mtp,
            "daily_date": daily,
        }

    async def run(self, out=None) -> None:
        """常驻采集（1.3.3：start() 分层多任务；独立进程模式）。

        注意：默认参数不能写成 `out=sys.stdout.write`——默认值在**类定义（import）
        时求值**，而 PyInstaller --windowed 下 sys.stdout 是 None，会把整个 EXE
        启动直接崩掉（'NoneType' object has no attribute 'write'）。
        out 每 HOT 轮（1s）收到一份 JSON 快照文本（独立模式调试输出）。

        AUDIT-1.1.1 GAP-006 语义（1.3.3 版）：任何单轮异常（collect/HOT 轮、
        输出）都记日志后继续下一轮，仅 task 被 cancel（停机）才退出；
        run 被 cancel 时同步停止后台任务（不泄漏）。
        """
        if out is None:
            out = sys.stdout.write if sys.stdout is not None else (lambda *_a, **_k: None)

        def _emit(snapshot: dict) -> None:
            # _valid 是内部标记（Phase 11 样本有效性），不进 JSON 输出
            out_json = {k: v for k, v in snapshot.items() if not k.startswith("_")}
            out(json.dumps(out_json, ensure_ascii=False, indent=2) + "\n")

        # 首轮完整采集（与 1.3.3 前一致：并行 /metrics+/slots + 落库）
        try:
            snapshot = await self.collect_once()
        except Exception as exc:  # 双保险，理论上 collect_once 已捕获一切
            snapshot = offline_snapshot()
            snapshot["error"] = repr(exc)
        try:
            _emit(snapshot)
        except Exception as exc:
            logger.exception("采集首轮输出异常（已记录，后续 HOT 轮继续）: %r", exc)
        self.on_hot_round = _emit
        self.start()
        if self._hot_task is not None:
            try:
                await self._hot_task
            except asyncio.CancelledError:
                # run 被 cancel（停机/Ctrl+C）：同步停止后台任务，不泄漏
                if self._started:
                    await self.stop_tasks()
                raise


def main() -> None:
    parser = argparse.ArgumentParser(description="llama.cpp 纯旁路 metrics 采集器（参数来自 config.json）")
    parser.add_argument("--url", default=None, help="llama-server 基础地址（覆盖 config.json）")
    parser.add_argument("--interval", type=float, default=None, help="采集间隔秒数（覆盖 config.json）")
    parser.add_argument("--once", action="store_true", help="只抓取一次后退出（验证用）")
    parser.add_argument("--file", default=None, help="解析本地 metrics 文本文件一次后退出（仅显示，不落库）")
    parser.add_argument("--db", default=None, help="SQLite 路径（覆盖 config.json）")
    parser.add_argument("--no-db", action="store_true", help="不写数据库（纯显示）")
    args = parser.parse_args()

    if args.file is not None:
        # 离线模式：直接解析本地文件，不依赖 llama-server，也不落库
        text = Path(args.file).read_text(encoding="utf-8")
        print(json.dumps(build_snapshot(parse_metrics(text)), ensure_ascii=False, indent=2))
        return

    # 先挂载日志 handler（默认级别），保证 load_config 的警告/错误能写入 monitor.log
    setup_logging()
    loaded = load_config()
    cfg = loaded.config
    apply_overrides(cfg, url=args.url, db_path=args.db, interval=args.interval)
    setup_logging(cfg.logging)  # 幂等：按配置调整级别

    db = None
    if not args.no_db:
        db = Database(
            cfg.database_path,
            wal=cfg.database.wal,
            retention_seconds=cfg.collector.live_retention_hours * 3600,
        )

    collector = MetricsCollector(cfg, db)
    # Phase 11：monitor 启动事件 + monitor_restart 缺口检测（上一进程断档）
    if db is not None:
        collector.maybe_note_restart_gap()
        try:
            db.record_event("monitor_start", "info", "collector",
                            {"poll_interval_seconds": cfg.collector.poll_interval_seconds},
                            now=collector.clock.now())
        except Exception:
            logger.warning("写入 monitor_start 事件失败", exc_info=True)
    try:
        if args.once:
            async def _once():
                try:
                    return await collector.collect_once()
                finally:
                    await collector.aclose()

            print(json.dumps(asyncio.run(_once()), ensure_ascii=False, indent=2))
        else:
            async def _run_loop():
                try:
                    await collector.run()
                finally:
                    await collector.aclose()  # 同一事件循环内关闭

            asyncio.run(_run_loop())
    except KeyboardInterrupt:
        pass
    finally:
        collector.shutdown()  # Phase 11：落未结束缺口 + monitor_stop 事件
        if db is not None:
            db.close()


if __name__ == "__main__":
    main()
