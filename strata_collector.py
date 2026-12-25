"""
strata_collector.py — Strata 推理后端采集器（1.3.0）

与 collector.py（llama.cpp）同级的第二推理后端采集器：
- 同一个 TokenMonitor 实例监控一个推理服务（provider 由配置/自动识别决定）；
- 统一落库口径：规范化 Token 写入同一套 daily_usage / live_samples
  （列语义与 llama.cpp 完全一致：prompt_tokens=实际计算 Prompt、
  cached_tokens=缓存复用、output_tokens=生成），Counter Baseline 按
  来源隔离（state 键 `strata:{server_id}:{counter}`，见 strata_parser）；
- Strata 专属数据（live 状态/当前请求/Slot/最近请求/会话缓存/引擎/后端硬件）
  全部**内存态**，经 /api/strata/live 实时服务，不落库（§51：不永久保存
  请求记录；§90：不把整个 metrics JSON 每轮写库）。

采集链路分层（1.3.3 重构；对齐官方 Strata Monitor ~1s 刷新 /metrics 的节奏）：

A. HOT PATH（1s，deadline 调度，不漂移/不重叠/不追赶）：
   - GET /metrics（独立 1.5s 超时）——实时数据第一来源（live state /
     engine / requests / conversation_cache / hardware 全在 /metrics JSON）；
   - 解析后立即更新内存态（live / engine_info / conversation_cache /
     recent_requests / backend_hardware / server_state / 快照 /
     sample_timestamp / sequence）——**HOT 轮不写数据库**；
   - activity 判定：metrics.live 第一优先（state=reading/generating、
     running>0、outside_slots>0），/status.busy 第二优先，明确 idle 才 idle；
     **绝不使用 /slots[].is_processing**（它只负责 Slot 信息/数量/辅助诊断）；
   - 本轮 /metrics 失败：保留上一轮数据与 activity（不翻 idle），
     连续 OFFLINE_TOLERANCE(5) 次才切离线表现（1.3.1 容忍语义不变）。

B. WARM PATH（2s=既有历史采样策略，独立任务；DB 写入 + 辅助端点）：
   - Token 样本落库（live_samples / daily_usage，与 1.3.2 同节奏——
     1s 实时刷新不会加倍历史写入）；
   - /status 5s 节流、/slots 10s、/health 10s（metrics 失败时立即重探
     health 以区分 unreachable / monitoring_error）；
   - 每个辅助端点独立 3s 超时 + EndpointState（故障局部化）。

C. COLD PATH（single-flight 后台任务，绝不阻塞 HOT）：
   - 延迟 histogram + 主机硬件落库（15s，?format=prometheus）；
   - /v1/status uptime/并发（300s）；
   - /props + /v1/models 模型元数据（600s + 重连）；
   - 每类任务最多一个 in-flight；上一轮未完成则跳过本轮；
     exception 捕获；CancelledError 传播；shutdown 正确取消。

只读：全部 GET；绝不调用控制接口、绝不发送推理请求（§84）。

故障隔离：
- 任一辅助端点 timeout / 5xx / 4xx / 坏 JSON 只局部化（EndpointState），
  /metrics 继续 1s 刷新，实时监控不中断；
- 能力型错误（404/501/401）按 15s 恢复间隔节流，不每秒狂刷；
- 单轮任何异常只记日志，循环不退出。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time

import strata_perf

import httpx

from clock import Clock, default_clock
from config import AppConfig, build_metrics_url, metrics_fetch_path, trust_env_for
from db import Database, local_date
from endpoint_state import (
    EndpointRegistry,
    classify_exception,
    classify_http_status,
)
from gap_tracker import OFFLINE_TOLERANCE, GapTracker
from scheduling import DeadlineScheduler
from stats import mtp_accept_rate, tps
from strata_parser import (
    STRATA_COUNTERS,
    build_conversation_cache,
    build_engine_info,
    build_health_info,
    build_live_state,
    build_model_info,
    build_recent_requests,
    counter_state_key,
    normalize_totals_sample,
    parse_metrics_json,
    server_identity,
    strata_capabilities,
)
from strata_telemetry import (
    MAX_TELEMETRY_BYTES,
    STATUS_FRESH_TTL,
    TELEMETRY_FRESH_TTL,
    LifecycleTracker,
    OutputCounterTracker,
    RequestEventTracker,
    build_telemetry_view,
    parse_telemetry_json,
    unified_activity,
)

logger = logging.getLogger("llamamonitor.strata")

# /metrics 响应上限（16MB 防御性；正常 ~12KB）
MAX_METRICS_BYTES = 16 * 1024 * 1024
MAX_SMALL_BYTES = 1 * 1024 * 1024

# ---- 1.3.3 分层调度（秒）----
HOT_INTERVAL = 1.0        # HOT PATH：/metrics（官方 Monitor ~1s 节奏）
# 1.3.6：HOT A = /v1/telemetry（独立 1s deadline 任务，与 HOT B /metrics
# 互不阻塞——各自独立超时/错误状态/Last Good Snapshot/Single Flight）
TELEMETRY_INTERVAL = 1.0
STATUS_INTERVAL = 5.0     # WARM：/status（辅助；activity 权威在 /metrics.live）
SLOTS_INTERVAL = 10.0     # WARM：/slots（Slot 信息/数量/辅助诊断，不参与 activity）
HEALTH_INTERVAL = 10.0    # WARM：/health（loaded/模型/context/模态）
METADATA_INTERVAL = 600.0 # COLD：/props + /v1/models（模型元数据，~10 分钟）
# 1.3.2 低频遥测（COLD 独立任务；monotonic 节流，绝不占 HOT PATH）
HISTOGRAM_INTERVAL = 15.0    # /metrics?format=prometheus 延迟 Histogram 采样
                             # + Strata 主机硬件落库（spec 建议 10~15s）
V1_STATUS_INTERVAL = 300.0   # /v1/status（uptime/concurrency；低频 5 分钟）
PERF_BACKFILL_INTERVAL = 300.0  # 1.4.2 COLD：/metrics?requests=all 低频补采（5 分钟）
REQUESTS_ALL_TTL = 30.0      # 按需"查看更多"请求的内存缓存 TTL
REQUESTS_ALL_MAX = 200       # 按需拉取的最大请求数
# ---- 1.3.3 分端点超时（§19：HOT 短、WARM/COLD 略长；绝不无限）----
HOT_TIMEOUT = 1.5
WARM_TIMEOUT = 3.0
COLD_TIMEOUT = 5.0
REQUESTS_ALL_MAX = 200       # 按需拉取的最大请求数

# 核心 Counter（namespaced）：缺口 possible_token_loss 判定用
_CORE_COUNTERS = ("totals.prompt_tokens", "totals.output_tokens")

# server_state 取值（§32 完整生命周期）
STATE_WAITING = "waiting"          # 等待服务响应（端口不可达——不假装确认"加载中"）
STATE_LOADING = "loading"          # 模型加载中（/health.loaded=false）
STATE_READY = "ready"              # 就绪
STATE_BUSY = "busy"                # 推理中
STATE_SLEEPING = "sleeping"        # 休眠（props.is_sleeping）
STATE_MONITORING_ERROR = "monitoring_error"  # 监测异常（health 可达但 metrics 持续无效）
STATE_UNREACHABLE = "unreachable"  # 不可达（长时间无响应；waiting 的稳态表述）

_STATE_LABELS = {
    STATE_WAITING: "等待服务响应",
    STATE_LOADING: "模型加载中",
    STATE_READY: "就绪",
    STATE_BUSY: "推理中",
    STATE_SLEEPING: "休眠",
    STATE_MONITORING_ERROR: "监测异常",
    STATE_UNREACHABLE: "不可达",
}


def strata_state_label(state: str | None) -> str | None:
    return _STATE_LABELS.get(state) if state else None


class StrataCollector:
    """
    Strata 常驻采集器（duck-type 与 MetricsCollector 兼容：
    last_snapshot / last_update / capabilities / interval / metrics_url /
    collect_once() / aclose() / shutdown()）。
    """

    provider_id = "strata"

    def __init__(
        self, config: AppConfig, db: Database | None = None, clock: Clock | None = None,
    ) -> None:
        self.config = config
        self.interval = config.collector.poll_interval_seconds
        self.timeout = config.llama_server.timeout_seconds
        self.base_url = (config.llama_server.url or "").rstrip("/")
        # 1.5.0 阶段二（C7）：metrics 路径可配置（llama_server.metrics_path，默认 /metrics）
        self.metrics_url = build_metrics_url(config.llama_server.url,
                                             config.llama_server.metrics_path)
        # 1.6 审查修复：HOT 轮实际请求路径跟随 metrics_path（旧版硬编码 "/metrics"）
        self.metrics_rel_path = metrics_fetch_path(self.base_url,
                                                   config.llama_server.metrics_path)
        self.api_key = getattr(config.llama_server, "api_key", "") or ""
        self.server_id = server_identity(config.llama_server.url)
        self.db = db
        self.clock = clock or default_clock
        self.last_db_error: Exception | None = None
        self.last_snapshot: dict | None = None
        self.last_update: float | None = None
        self._last_online: bool | None = None
        self.capabilities: dict = {}
        self._http: httpx.AsyncClient | None = None
        self._http_loop = None
        self._http_sig = None  # 客户端重建签名（timeout, api_key, metrics_url）——1.5.0 阶段二
        self._round = 0
        self._reconnect_pending = True
        self._metrics = None  # 最近一次合法 /metrics dict（内存态）
        self._status = None   # 最近一次 /status dict（隐私字段已剥离）
        self._slots = []
        self._health: dict | None = None
        self._props: dict | None = None
        self._models: dict | None = None
        # 规范化（内存态，供 /api/strata/live 与 /api/status）
        self.server_state: str = STATE_WAITING
        self.live: dict | None = None
        self.model_info: dict | None = None
        self.engine_info: dict | None = None
        self.conversation_cache: dict | None = None
        self.recent_requests: list[dict] = []
        self.backend_hardware: dict | None = None
        self.endpoint_ok: dict[str, bool] = {}
        self._last_state: str | None = None
        self._invalid_streak = 0  # 连续 invalid /metrics 轮数（监测异常判定）
        # 1.3.1：连续 /metrics 抓取失败计数（<OFFLINE_TOLERANCE 保留上次数据与状态）
        self._offline_streak = 0
        self._gaps = GapTracker(self.interval, self.clock)
        self._gaps._gap_source = "strata"
        self._restart_pending_done = False
        # ---- 1.3.2：延迟 Histogram / 后端硬件遥测 / /v1/status ----
        self._last_histo_mono: float = 0.0
        self._last_v1status_mono: float = 0.0
        self._v1status_done: bool = False
        # per (metric, model) 的上一次累计 bucket 快照（delta 计算基线）
        self._histo_prev: dict[tuple, dict] = {}
        self._histo_capable: bool | None = None  # prometheus 端点可达性探测
        self._uptime_info: dict | None = None    # /v1/status 摘要（内存态）
        # ((server_id, metrics_rel_path), mono, [entries])——1.6 项1：身份键含
        # 服务与路径，切服务/改路径后旧缓存自然失效（不会回给新服务）
        self._requests_all_cache: tuple | None = None
        # ---- 1.3.3：分层采集状态（HOT/WARM/COLD + 端点健康 + 新鲜度）----
        self.hot_interval = HOT_INTERVAL
        # 默认（未指定 per-endpoint timeout 时的）请求超时
        self._client_timeout: float = WARM_TIMEOUT
        # 端点健康状态（§16 故障隔离：每端点独立 available/age/连续失败/错误分类）
        self.endpoints = EndpointRegistry()
        # 1.6 项2 诊断：端点 -> 名义轮询间隔（to_dict 据此计算 next_probe_at）
        for _n, _iv in (("metrics", HOT_INTERVAL), ("telemetry", TELEMETRY_INTERVAL),
                        ("status", STATUS_INTERVAL), ("slots", SLOTS_INTERVAL),
                        ("health", HEALTH_INTERVAL), ("prometheus", HISTOGRAM_INTERVAL),
                        ("v1status", V1_STATUS_INTERVAL), ("props", METADATA_INTERVAL),
                        ("models", METADATA_INTERVAL)):
            self.endpoints.get(_n).probe_interval_s = _iv
        # 新鲜度（§14：live_last_update = 最近一次 HOT PATH 成功取得实时数据
        # 的时刻——**不是**所有后台任务完成时刻；/v1/status 卡 3s 不影响它）
        self.sample_timestamp: float | None = None   # 最近成功 HOT /metrics（wall）
        self.live_last_update: float | None = None   # 语义同上（API 明确字段）
        self.sequence: int = 0                       # 单调样本序号（竞态防护）
        # activity（§4 判定规则；每 HOT 轮重算，失败轮保留上一轮）
        self.activity_state: dict | None = None
        self._last_activity: dict | None = None
        # HOT 循环诊断（§31：/api/realtime diagnostics）
        self.last_hot_duration_s: float = 0.0
        self.hot_overrun: bool = False
        self.hot_overrun_count: int = 0
        # 分端点节流（monotonic；WARM/COLD 内部节奏）
        self._last_status_mono: float = 0.0
        self._last_slots_mono: float = 0.0
        self._last_health_mono: float = 0.0
        # 后台任务句柄（single-flight：每类任务最多一个 in-flight）
        self._started = False
        self._hot_task: asyncio.Task | None = None
        self._warm_task: asyncio.Task | None = None
        self._cold_tasks: list[asyncio.Task] = []
        self._cold_inflight: set[str] = set()
        # 1.5.0 阶段三：注册表 provider 缓存（__init__ 初始化——循环协程可能
        # 在 start() 之外被直接驱动（测试），首行写 _scheds 不得 AttributeError）
        self._scheds: dict = {}
        # 每 HOT 轮完成后的回调（server 层刷新 app_state / runtime 同步）
        self.on_hot_round = None
        # HOT 预校验通过的待落库样本 (normalized, metrics, now_wall, now_mono)；
        # WARM 轮消费。失败/无效轮置 None——绝不拿旧样本重算 delta（会误关缺口）
        self._pending_sample: tuple | None = None
        # ---- 1.3.6：Native Telemetry（HOT A，独立任务/超时/错误/快照）----
        self._telemetry: dict | None = None            # 最近 build_telemetry_view 视图
        self._telemetry_received_mono: float | None = None  # 本地 monotonic 接收时刻（§27）
        self._telemetry_sampled_at: float | None = None     # 远端 sampled_at（Unix 秒）
        self._telemetry_schema_error: str | None = None
        # 1.4.0 性能参数追踪：配置指纹缓存 / 请求排队时刻映射 / 清理节拍
        self._perf_last_fp: str | None = None
        self._perf_last_pid: int | None = None
        self._perf_queue: dict[str, tuple[float, float | None]] = {}
        self._perf_prune_next: float = 0.0
        # 1.4.2 配置时间线 + requests=all 补采
        self._perf_event_seen: bool = False            # 已记过配置事件（source=startup 判定）
        self._perf_backfill_running: bool = False      # 补采防重入
        self._perf_backfill_task: asyncio.Task | None = None
        self._last_schema_error_logged: str | None = None
        self._counter_tracker = OutputCounterTracker()
        self._event_tracker = RequestEventTracker()
        self._lifecycle = LifecycleTracker()
        self.aggregate_output_tps: float | None = None  # Counter 差分 TPS（§9-C）
        self._last_metrics_mono: float | None = None    # 最近 /metrics 成功时刻（新鲜度）
        self._pending_events: list = []                 # 事件缓冲（WARM 轮落库，§28）
        self._last_event_gap_logged: tuple | None = None
        self.last_telemetry_duration_s: float = 0.0
        self._telemetry_task: asyncio.Task | None = None
        # ---- 1.3.6 §28：HOT 路径不再同步读 DB——Counter Baseline 状态缓存。
        # 首次使用时从 DB 加载一次；仅在**落库成功**后推进（DB 失败不推进，
        # 下一有效样本重算完整 delta，不重复累计）。
        self._state_cache: dict[str, float] = {}
        self._state_loaded: bool = False
        # ---- 1.6 项1：采集代际（服务切换隔离）----
        self._epoch = 0                    # server_id 切换 +1；在途旧代结果 HTTP 返回后丢弃
        # ---- 1.6 项4：四时刻（尝试/成功/样本/落库语义各异，不得混用）----
        self.last_attempt_at: float | None = None    # 最近一次 HOT 轮开始（不论成败/跳过）
        self.last_success_at: float | None = None    # 最近一次 HOT 成功（=sample_timestamp 语义别名）
        self.last_persisted_at: float | None = None  # 最近一次样本成功落库（写失败不推进）
        # ---- 1.6 项2：旧 HTTP 客户端退役（配置热更重建不泄漏连接池）----
        self._retired_clients: list = []
        self._close_tasks: set = set()

    # ---- 缺口 API（与 MetricsCollector 同名，server 层统一调用） ----

    @property
    def _last_valid(self) -> tuple | None:
        """最近有效样本 (wall, mono)（server 端点直接读；与 MetricsCollector 同契约）。"""
        return self._gaps._last_valid

    def gap_threshold(self) -> float:
        return self._gaps.gap_threshold()

    def maybe_note_restart_gap(self) -> None:
        if self.db is None or self._restart_pending_done:
            return
        self._restart_pending_done = True
        self._gaps.maybe_note_restart_gap(
            lambda: (self.db.get_first_and_last_sample() or (None, None))[1]
        )

    def open_gap_property(self) -> dict | None:
        return self._gaps.open_gap_property()

    # ---- 1.6 项2：生效超时（用户配置=llama_server.timeout_seconds 为唯一来源）----

    @property
    def _t_hot(self) -> float:
        """HOT 生效超时（=T，用户配置）。/metrics、/v1/telemetry 实时跟随。

        政策（1.6 项2）：T=llama_server.timeout_seconds 热配置（默认 3.0，
        PUT 即生效）。旧硬编码 HOT 1.5s/WARM 3s/COLD 5s 退居兜底/下限——
        用户设 9s 时 /metrics 读超时就是 9s（不再被钳在 1.5s）。
        """
        try:
            t = float(self.timeout)
        except (TypeError, ValueError):
            return WARM_TIMEOUT
        return t if t > 0 else WARM_TIMEOUT

    @property
    def _t_warm(self) -> float:
        """WARM 生效超时（=T；/status /slots /health 等实时辅助端点跟随用户配置）。"""
        return self._t_hot

    @property
    def _t_cold(self) -> float:
        """COLD 生效超时 = max(T, COLD_TIMEOUT)——慢速端点（prometheus/v1status/
        metadata/requests=all 补采）不因用户调小配置而更紧（实时与慢速端点
        的独立性，spec 要求 3：结构性隔离在独立任务/独立超时，数值上保留下限）。"""
        return max(self._t_hot, COLD_TIMEOUT)

    # ---- HTTP ----

    def _get_client(self) -> httpx.AsyncClient:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        # 1.5.0 阶段二：timeout/api_key/metrics_url 热更后按签名重建客户端
        sig = (self.timeout, self.api_key, self.metrics_url)
        if self._http is None or self._http_loop is not loop or self._http_sig != sig:
            old = self._http
            keepalive = max(30.0, self.interval * 4)
            headers = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._http = httpx.AsyncClient(
                timeout=self.timeout,
                limits=httpx.Limits(keepalive_expiry=keepalive),
                trust_env=trust_env_for(self.metrics_url),
                headers=headers,
            )
            self._http_loop = loop
            self._http_sig = sig
            if old is not None:
                # 1.6 项2 要求6：旧客户端优雅关闭（连接池不泄漏）
                self._retire_client(old)
        return self._http

    def _retire_client(self, old: httpx.AsyncClient) -> None:
        """1.6 项2 要求6：配置热更重建后旧客户端优雅关闭。

        有事件循环：后台任务关闭（不阻塞配置提交路径）；无循环（同步/测试
        上下文）：保留引用，aclose() 统一关闭。旧客户端上的在途请求由 httpx
        优雅语义自然完成，其结果由 _epoch 代际守卫决定去留。
        """
        self._retired_clients.append(old)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _close() -> None:
            try:
                await old.aclose()
            except Exception:
                logger.debug("旧 HTTP 客户端关闭异常（忽略）", exc_info=True)

        task = asyncio.create_task(_close())
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    async def _fetch_text(self, path: str, limit: int,
                          headers: dict | None = None,
                          timeout: float | None = None,
                          endpoint: str | None = None,
                          stream: bool = False) -> tuple:
        """
        GET base+path -> (text, ok, error)。

        1.3.3：timeout 分端点（HOT 1.5s / WARM 3s / COLD 5s）；
        endpoint 非 None 时同步记录 EndpointState（错误分类 §17）：
        404/501=unsupported、401=authentication_error、429=rate_limited、
        500/502/503=temporarily_unavailable、timeout、unreachable、
        invalid_response（坏 JSON 由 _fetch_json 记录）。

        1.3.6（spec §29/§33）：
        - stream=True：流式有界读取（逐块累加，超限即中止——不先无限下载
          完整响应再检查大小；Native Telemetry 官方 2 MiB 上限）；
        - 非流式路径先检查 Content-Length（声明超限直接拒绝，不下载 body）；
        - 记录响应耗时（duration_ms）与 HTTP 状态码到 EndpointState（§33 诊断）。
        """
        now_wall = self.clock.now()
        now_mono = self.clock.monotonic()
        eff_timeout = timeout if timeout is not None else self._client_timeout
        t0 = self.clock.monotonic()
        # 1.6 项3：请求开始捕获代际——旧代在途结果（服务切换后才返回）不写
        # 当前 EndpointRegistry（否则旧服务的晚到 404 计入新服务 -> 15s
        # capability backoff -> 新服务首条 metrics 被跳过）
        ep = self._epoch
        try:
            client = self._get_client()
            if stream:
                # 流式有界读取（§29：不先无限下载完整响应再检查大小）
                buf = bytearray()
                async with client.stream(
                    "GET", self.base_url + path, headers=headers or None,
                    timeout=eff_timeout,
                ) as response:
                    status = response.status_code
                    if status != 200:
                        return None, False, self._fetch_error(
                            endpoint, now_wall, now_mono,
                            classify_http_status(status), status, t0,
                            timeout=eff_timeout, epoch=ep)
                    async for chunk in response.aiter_bytes(65536):
                        buf.extend(chunk)
                        if len(buf) > limit:
                            logger.warning("Strata %s 响应超过 %.1fMB 上限（流式中止）",
                                           path, limit / 1048576)
                            return None, False, self._fetch_error(
                                endpoint, now_wall, now_mono,
                                "response_too_large", status, t0,
                                timeout=eff_timeout, epoch=ep)
                text = bytes(buf).decode("utf-8", "replace")
            else:
                response = await client.get(
                    self.base_url + path, headers=headers or None,
                    timeout=eff_timeout,
                )
                status = response.status_code
                if status != 200:
                    return None, False, self._fetch_error(
                        endpoint, now_wall, now_mono,
                        classify_http_status(status), status, t0,
                        timeout=eff_timeout, epoch=ep)
                # Content-Length 声明超限：下载前拒绝（不无限下载再检查）
                try:
                    declared = int(response.headers.get("content-length") or 0)
                except (TypeError, ValueError):
                    declared = 0
                if declared > limit:
                    logger.warning("Strata %s 声明响应 %.1fMB 超过 %.1fMB 上限，拒绝",
                                   path, declared / 1048576, limit / 1048576)
                    return None, False, self._fetch_error(
                        endpoint, now_wall, now_mono,
                        "response_too_large", status, t0,
                        timeout=eff_timeout, epoch=ep)
                if len(response.content) > limit:
                    logger.warning("Strata %s 响应超过 %.1fMB 上限，按不可用处理",
                                   path, limit / 1048576)
                    return None, False, self._fetch_error(
                        endpoint, now_wall, now_mono,
                        "response_too_large", status, t0,
                        timeout=eff_timeout, epoch=ep)
                text = response.content.decode("utf-8", "replace")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if endpoint is not None:
                err = classify_exception(exc)
                self._record_endpoint(endpoint, now_wall, now_mono, err,
                                      http_status=None, t0=t0,
                                      timeout=eff_timeout, epoch=ep)
            return None, False, classify_exception(exc)
        if endpoint is not None:
            self._record_endpoint(endpoint, now_wall, now_mono, None,
                                  http_status=status, t0=t0,
                                  timeout=eff_timeout, epoch=ep)
        return text, True, None

    def _fetch_error(self, endpoint: str | None, now_wall: float, now_mono: float,
                     err: str, http_status: int | None, t0: float,
                     timeout: float | None = None,
                     epoch: int | None = None) -> str:
        """记录失败（含 http_status/duration——§33 诊断）并返回错误分类。"""
        if endpoint is not None:
            self._record_endpoint(endpoint, now_wall, now_mono, err,
                                  http_status=http_status, t0=t0,
                                  timeout=timeout, epoch=epoch)
        return err

    def _record_endpoint(self, name: str, now_wall: float, now_mono: float,
                         error: str | None, http_status: int | None = None,
                         t0: float | None = None,
                         timeout: float | None = None,
                         epoch: int | None = None) -> None:
        """记录端点尝试结果（状态转换才记日志，不逐轮刷屏 §32）。

        1.3.6（§33）：附带 http_status 与响应耗时（t0=请求开始 monotonic）。
        1.6 项2：timeout=本次请求实际生效超时（诊断"生效超时"字段来源）。
        1.6 项3：epoch=请求开始捕获的代际——旧代在途结果不写当前注册表。
        """
        # 1.6 项3：代际守卫必须先于一切端点健康写入（旧服务的晚到响应
        # 不计入新服务的 consecutive_failures/backoff/available）
        if epoch is not None and epoch != self._epoch:
            return
        st = self.endpoints.get(name)
        if timeout is not None:
            st.effective_timeout_s = timeout
        prev_error = st.last_error
        duration_ms = (
            round(max(0.0, self.clock.monotonic() - t0) * 1000.0, 1)
            if t0 is not None else None
        )
        if error is None:
            was_available = st.available
            st.record_success(now_wall, now_mono, duration_ms=duration_ms,
                              http_status=http_status)
            if not was_available:
                logger.info("Strata 端点 %s 恢复可用", name)
        else:
            st.record_failure(now_wall, now_mono, error, duration_ms=duration_ms,
                              http_status=http_status)
            if not st.available and (prev_error != error
                                     or st.consecutive_failures in (1, 5, 10, 30)):
                logger.warning("Strata 端点 %s 不可用（%s，连续 %d 次）",
                               name, error, st.consecutive_failures)

    async def _fetch_json(self, path: str, limit: int,
                          timeout: float | None = None,
                          endpoint: str | None = None) -> tuple:
        """GET + JSON 解析 -> (payload, ok, error)。"""
        # 1.6 项3：invalid_response 的健康记录同样按请求开始代际守卫
        ep = self._epoch
        text, ok, err = await self._fetch_text(path, limit, timeout=timeout,
                                               endpoint=endpoint)
        if not ok or text is None:
            return None, False, err
        try:
            return json.loads(text), True, None
        except Exception:
            if endpoint is not None:
                self._record_endpoint(endpoint, self.clock.now(),
                                      self.clock.monotonic(), "invalid_response",
                                      epoch=ep)
            return None, False, "invalid_response"

    async def aclose(self) -> None:
        # 1.3.3：先取消全部后台采集任务（HOT/WARM/COLD），再关 HTTP client
        if self._started:
            await self.stop_tasks()
        # 1.6 项2：退役客户端清理——取消在途优雅关闭任务，统一关闭保留引用
        for t in list(self._close_tasks):
            t.cancel()
        if self._close_tasks:
            try:
                await asyncio.gather(*list(self._close_tasks),
                                     return_exceptions=True)
            except Exception:
                pass
            self._close_tasks.clear()
        for old in self._retired_clients:
            try:
                await old.aclose()
            except Exception:
                pass
        self._retired_clients.clear()
        if self._http is not None:
            try:
                await self._http.aclose()
            except Exception:
                pass
            self._http = None
            self._http_loop = None

    def apply_config_update(self, new_cfg: "AppConfig", changed: list[str]) -> None:
        """
        1.5.0 阶段二：配置热生效（RuntimeConfigManager 提交成功后通知）。

        段对象已在共享 AppConfig 上原地替换（perf.retention_days 等活读
        路径自动看到新值）；self.config 同时重绑为 new_cfg（内容与共享
        AppConfig 一致）。这里刷新 __init__ 期快照属性。注意：llama_server.url
        变化会同时更换 server_id（DB 归属标识）——新样本归新身份，历史行
        保持旧身份（设计决策，见任务书）。
        HTTP 客户端按 (timeout, api_key, metrics_url) 签名自动重建。
        """
        self.config = new_cfg
        self.base_url = (new_cfg.llama_server.url or "").rstrip("/")
        self.metrics_url = build_metrics_url(new_cfg.llama_server.url,
                                             new_cfg.llama_server.metrics_path)
        self.metrics_rel_path = metrics_fetch_path(self.base_url,
                                                   new_cfg.llama_server.metrics_path)
        self.api_key = getattr(new_cfg.llama_server, "api_key", "") or ""
        self.timeout = new_cfg.llama_server.timeout_seconds
        self.interval = new_cfg.collector.poll_interval_seconds
        old_server_id = self.server_id
        self.server_id = server_identity(new_cfg.llama_server.url)
        self._gaps.interval = self.interval
        # 1.6 项5：metrics 路径变化——旧 requests=all 缓存属旧路径，立即失效
        if "llama_server.metrics_path" in changed:
            self._requests_all_cache = None
        # 1.6 项2：客户端默认超时随用户配置同步（per-request eff_timeout 优先）
        self._client_timeout = self._t_warm
        # 1.6 #4：服务身份切换后重建 perf 归属基线——新身份获得全新档案/计数器。
        # 否则新服务与旧服务同指纹时 _perf_last_fp 误判"配置未变"，不建档案、
        # 不发 startup 事件，新请求全部落 profile_id=null（归属丢失/跨库混算）。
        # _perf_backfill_running 不重置：旧补采任务若仍在跑，重置会让两个补采
        # 并发；旧任务结束自然置回 False，新身份首落库轮即触发全量重归属。
        if self.server_id != old_server_id:
            # 1.6 项1：服务切换=显式隔离——先冲刷旧服务未落库样本（按旧身份
            # 落库），再代际+1 与全量状态重置（baseline/端点健康/新鲜度/
            # 节流时钟/缺口重建）。
            self._flush_pending_sample()
            self._isolate_service(old_server_id)
            self._perf_last_fp = None       # 新身份首观测重建档 + startup 事件
            self._perf_last_pid = None
            self._perf_event_seen = False   # 新身份尚未发过 startup 事件
            self._perf_queue.clear()        # 旧请求 id 不污染新服务的排队推断
        # 1.6 #3：poll_interval 热应用到运行中的 strata-warm 调度器——set_interval
        # 唤醒旧等待，run 循环顶重锚 deadline=now+interval 且不补跑轮（长→短改动后
        # 首轮延时=新周期，而非旧周期）。strata-warm 是唯一跟随 poll_interval 的
        # 调度器（HOT/TELEMETRY/COLD 均固定间隔）；run() 未启动时 _scheds 为空，
        # 跳过（首轮 deadline 自然取新值）。
        warm = getattr(self, "_scheds", {}).get("strata-warm")
        if warm is not None and warm[0].interval != self.interval:
            warm[0].set_interval(self.interval)

    def _flush_pending_sample(self) -> None:
        """1.6 项1：切换前显式处理旧服务未落库样本（不静默丢失、不错误归属）。

        调用时机：apply_config_update 发现 server_id 变化、_isolate_service
        之前——此时 _gaps/_state_cache 仍属旧服务。pending 样本身份 ≠ 当前
        （新）身份且 DB 可用时立即按旧身份落库；DB 不可用则丢弃（缺口由
        _isolate_service 收口，新服务首个有效样本重建 baseline）。
        """
        pending = self._pending_sample
        self._pending_sample = None
        if pending is None:
            return
        if len(pending) >= 6:
            normalized, metrics, now_wall, now_mono, sid, _ep = pending
        else:
            normalized, metrics, now_wall, now_mono = pending
            sid = self.server_id
        if sid == self.server_id or self.db is None:
            return
        try:
            self._persist_valid_sample(normalized, metrics, now_wall, now_mono,
                                       server_id=sid)
        except Exception:
            logger.warning("服务切换：旧服务待落库样本落库失败（丢弃，sid=%s）",
                           sid, exc_info=True)
        # 1.6 项4：性能数据（请求级历史 + 配置档案/事件）同按旧身份落库——
        # 独立 try：token 落库失败不拖垮性能落库，反之亦然
        if metrics is not None:
            try:
                self._persist_perf(metrics, now_wall, server_id=sid)
            except Exception:
                logger.warning("服务切换：旧服务待落库性能数据落库失败（丢弃，sid=%s）",
                               sid, exc_info=True)

    def _isolate_service(self, old_server_id: str) -> None:
        """1.6 项1：server_id 变化后的全量状态重置（代际机制，spec 场景 A-E）。

        - 代际+1：旧服务在途结果 HTTP 返回后丢弃（_hot/_telemetry/各 poll/
          backfill 持 ep 守卫）；
        - 旧服务未结束缺口显式收口，GapTracker 重建（新服务缺口从零开始）；
        - Baseline 缓存清空（_state_cache/_state_loaded）-> 首个有效样本从
          新服务 DB 命名空间（strata:{server_id}:*）重建 baseline，不再新旧混算；
        - 端点健康重新初始化（连续失败/错误/available），endpoint_ok 清空；
        - 内存态清空（live/status/slots/health/props/models/telemetry/hardware/
          histogram 基线/v1status 缓存/requests=all 缓存）；
        - 新鲜度归零（sample_timestamp=None -> 数据年龄从切换时刻起算，不继承旧服务）；
        - 节流时钟归零 -> WARM/COLD 立即探测新服务端点；
        - 请求队列映射/跟踪器实例重建（旧服务请求 id 不污染新服务）。
        """
        self._epoch += 1
        now_wall = self.clock.now()
        now_mono = self.clock.monotonic()
        # 1) 缺口：旧服务未结束缺口显式收口，tracker 重建
        try:
            self._gaps.close_open_gap(self.db, now_wall, False, source="strata")
        except Exception:
            logger.debug("服务切换收口缺口异常（忽略）", exc_info=True)
        self._gaps = GapTracker(self.interval, self.clock)
        self._gaps._gap_source = "strata"
        self._restart_pending_done = False
        # 2) Baseline 缓存：从新服务命名空间重建
        self._state_cache = {}
        self._state_loaded = False
        # 3) 端点健康重新初始化（probe_interval_s 由 registry.get 建同一对象保留）
        self.endpoints.reset()
        self.endpoint_ok = {}
        # 4) 内存态
        self._metrics = None
        self._status = None
        self._slots = []
        self._health = None
        self._props = None
        self._models = None
        self.live = None
        self.engine_info = None
        self.conversation_cache = None
        self.recent_requests = []
        self.backend_hardware = None
        self.model_info = None
        self.server_state = STATE_WAITING
        self._last_state = STATE_WAITING
        self._last_loaded = None
        self.activity_state = None
        self._last_activity = None
        self.aggregate_output_tps = None
        self._counter_tracker.reset()
        self._event_tracker.reset()
        self._lifecycle = LifecycleTracker()
        self._telemetry = None
        self._telemetry_received_mono = None
        self._telemetry_sampled_at = None
        self._telemetry_schema_error = None
        self._last_schema_error_logged = None
        self._last_event_gap_logged = None
        self._last_metrics_mono = None
        self._uptime_info = None
        self._v1status_done = False
        self._histo_prev = {}
        self._histo_capable = None
        self._requests_all_cache = None
        self._reconnect_pending = True   # 新服务需重取 /props+/v1/models
        # 5) 新鲜度/序号：归零——数据年龄从切换时刻起算
        self.sample_timestamp = None
        self.live_last_update = None
        self.sequence = 0
        # 1.6 项2：采集链四时间戳归零（检查/成功采样/成功写入——新服务不
        # 继承旧服务的采集历史，页面/托盘从切换时刻起算）
        self.last_attempt_at = None
        self.last_success_at = None
        self.last_persisted_at = None
        # 1.6 阶段一·修复1 配套：旧字段 last_update 一并归零（与 llama 切换
        # 行为一致；否则切换后 /api/overview service.last_update 仍带旧服务值）
        self.last_update = None
        self.last_snapshot = None
        self._last_online = None
        self._offline_streak = 0
        self._invalid_streak = 0
        self._round = 0
        # 6) 节流时钟归零 -> 立即探测新服务（不等旧服务节奏）
        self._last_status_mono = 0.0
        self._last_slots_mono = 0.0
        self._last_health_mono = 0.0
        self._last_histo_mono = 0.0
        self._last_v1status_mono = 0.0
        # 7) 请求队列映射（旧服务请求 id 不污染新服务排队推断）
        self._perf_queue.clear()
        logger.info("Strata 服务切换隔离完成: %s -> %s（代际=%d）",
                    old_server_id, self.server_id, self._epoch)

    def shutdown(self) -> None:
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        if self.db is None:
            return
        now = self.clock.now()
        self._gaps.finalize_on_shutdown(self.db, now)
        try:
            self.db.record_event("monitor_stop", "info", "collector", {}, now=now)
        except Exception as exc:
            logger.warning("写入 monitor_stop 事件失败: %r", exc)

    # ---- 1.3.3 分层采集：HOT / WARM / COLD ----

    async def _hot_round(self) -> dict:
        """
        1.3.3 HOT PATH（~1s，由 _hot_loop 的 deadline 调度驱动）：

        只做一件事——GET /metrics（1.6 项2：超时=llama_server.timeout_seconds，
        经 _t_hot 实时跟随用户配置）-> 解析 -> **立即**更新内存态
        （live / engine_info / conversation_cache / recent_requests /
        backend_hardware / server_state / 快照 / sample_timestamp / sequence）。
        不写数据库、不请求其它端点（WARM/COLD 任务负责）。

        activity 判定（spec §4，绝不使用 /slots[].is_processing）：
        - 第一优先 /metrics.live：state=reading/generating、running>0、
          outside_slots>0 任一 -> active；
        - 第二优先 /status.busy == true -> active；
        - 明确 live.state=="idle" 且 running==0 且 status.busy!=true 才 idle；
        - generated==0 的 "reading the prompt" 是 Prompt Processing（active），
          绝不因为 tok_s==0 判 idle。

        失败语义（1.3.1 容忍不变）：连续 <5 次保留上一轮数据与 activity
        （不翻 idle、状态机不翻转）；>=5 次才切离线表现。
        """
        now_wall = self.clock.now()
        now_mono = self.clock.monotonic()
        self.last_attempt_at = now_wall  # 1.6 项4：最近一次 HOT 轮开始（不论成败/跳过）
        ep = self._epoch                 # 1.6 项1：采集代际（服务切换守卫）

        # 1) /metrics（实时数据第一来源）
        # §18：/metrics 能力型错误（unsupported/auth/rate_limited）期间
        # 恢复探测按 15s 节流——不每秒重复请求已知 501 的端点
        metrics_skipped = False
        if self.endpoints.get("metrics").should_poll(now_mono):
            metrics_text, metrics_ok, _ = await self._fetch_text(
                self.metrics_rel_path, MAX_METRICS_BYTES,
                timeout=self._t_hot, endpoint="metrics")
            if ep != self._epoch:
                # 1.6 项1：请求期间服务切换——旧代结果不进内存态/DB/快照
                return self.last_snapshot
        else:
            # 1.6 项2 要求9：能力退避跳过≠失败——记 skip（不计连续失败）
            metrics_skipped = True
            self.endpoints.get("metrics").record_skip()
            metrics_text, metrics_ok = None, False
        metrics = parse_metrics_json(metrics_text) if metrics_ok else None
        self.endpoint_ok["metrics"] = metrics is not None
        has_totals = metrics is not None and isinstance(metrics.get("totals"), dict)
        # health 新鲜度（替代旧"本轮是否刚探测 health"布尔：WARM 10s 节奏，
        # metrics 失败时 WARM 立即重探——30s 窗口内视为可用权威）
        h = self.endpoints.get("health")
        health_fresh = (
            h.available and h.last_attempt_mono is not None
            and (now_mono - h.last_attempt_mono) <= HEALTH_INTERVAL * 3
        )

        # 1.6 项3 补充：status 合并按新鲜度门控——status 端点陈旧（不可用/
        # 过期）时其 payload 不再并入 live 快照（queued/busy/进度兜底字段
        # 同受门控：陈旧 status.queued 曾长期钉住 queued 态，与陈旧 busy
        # 钉住 busy 同根因）。口径与 _compute_activity.status_fresh 一致。
        _st_ep = self.endpoints.get("status")
        _status_for_live = (
            self._status
            if (_st_ep.available and _st_ep.last_attempt_mono is not None
                and (now_mono - _st_ep.last_attempt_mono)
                <= STATUS_FRESH_TTL)
            else None
        )

        if metrics is None:
            if not metrics_skipped:
                self._offline_streak += 1
                # 离线轮：开启 server_offline 缺口（GapTracker 幂等，起点=最后有效样本）
                self._gaps.on_offline(now_wall, now_mono)
                self._pending_sample = None  # 失败轮不重放旧样本（会误关缺口/重复落库）
            # 1.6 项2 要求9：能力退避跳过≠失败——不计连续失败、不开缺口、
            # 不丢 pending（15s 节流重探不应中途判离线/误关缺口）
            if self._offline_streak < OFFLINE_TOLERANCE:
                if self.last_snapshot is not None and self.last_snapshot.get("online"):
                    # 保留最近一次有效数据与状态（状态机不翻转、不记事件）
                    snapshot = self._online_snapshot(None)
                else:
                    # 从未在线过：保持离线表现（waiting 状态机表达"等待服务响应"）
                    snapshot = self._offline_snapshot()
            else:
                self.live = build_live_state(metrics, _status_for_live)
                self.engine_info = build_engine_info(metrics, self._props)
                self.conversation_cache = build_conversation_cache(metrics)
                self.recent_requests = build_recent_requests(metrics, limit=20)
                self._metrics = metrics
                self._update_capabilities()
                self._update_server_state(metrics, health_fresh)
                snapshot = self._offline_snapshot()
        else:
            self._offline_streak = 0
            self.live = build_live_state(metrics, _status_for_live)
            self.engine_info = build_engine_info(metrics, self._props)
            self.conversation_cache = build_conversation_cache(metrics)
            self.recent_requests = build_recent_requests(metrics, limit=20)
            self._metrics = metrics
            self.backend_hardware = self._sanitize_hardware(metrics)
            self._update_capabilities()
            # 1.6 项3：activity/状态机单一来源——先按 live.busy 算临时状态
            # （unified_activity 对 waiting 短路 unknown 的循环依赖由此解除：
            # 本轮 metrics 已成功，服务必然不再是 waiting），临时状态作为
            # activity 输入，再用 activity 精化 busy/ready：active True ->
            # busy；False -> ready（stale status.busy 不再长期钉住 busy）；
            # None（过渡未收敛）-> 保持临时态（≤3 轮过渡窗收敛）。
            self._last_metrics_mono = now_mono
            provisional = self._compute_server_state(metrics, health_fresh)
            self._compute_activity(server_state=provisional)
            act = self._last_activity or {}
            if provisional in (STATE_BUSY, STATE_READY) and \
                    act.get("active") is not None:
                provisional = STATE_BUSY if act["active"] is True else STATE_READY
            self._set_state(provisional)
            # 1.3.6：新鲜度/生命周期/请求完成估计（§17/§25/§27）
            self._note_engine_gen(metrics)
            for _rr in self.recent_requests:
                _rid = _rr.get("id")
                if _rid:
                    self._event_tracker.mark_finished_estimate(
                        _rid, _rr.get("time"), _rr.get("duration_s"))
            # 预校验（HOT 与 WARM 落库同一口径 normalize_totals_sample）：
            # 避免"快照说 valid、WARM 说 invalid"的不一致
            # 1.3.6 §28：Baseline 用内存状态缓存（不再每轮同步读 DB；
            # 仅在落库成功后推进——DB 失败不推进、不重复累计）
            normalized = normalize_totals_sample(
                metrics.get("totals"), self._ensure_state_cache())
            if normalized is None:
                # 无 totals / 约束违反 / 核心字段缺失：在线但样本无效
                # （保持旧 baseline + invalid_metrics 缺口）
                snapshot = self._online_snapshot(metrics)
                snapshot["_valid"] = False
                self._invalid_streak += 1
                self._gaps.on_invalid(now_wall, now_mono)
                self._pending_sample = None
            else:
                # 有效样本：快照即刻发布；DB 写入在 WARM 轮（_persist_round）
                snapshot = self._online_snapshot(metrics)
                snapshot["_valid"] = True
                self._pending_sample = (normalized, metrics, now_wall, now_mono,
                                        self.server_id, ep)

        # 2) activity：失败/跳过轮按陈旧数据重算并标注 stale（成功轮已在
        #    OK 分支计算——1.6 项3：与 server_state 同源）
        if metrics is None:
            self._compute_activity()

        # 3) 新鲜度（仅 HOT 成功时推进——live_last_update 绝不代表
        #    "所有后台任务完成时刻"，/v1/status 卡 3s 不影响它，spec §14）
        if metrics is not None:
            self.sample_timestamp = now_wall
            self.last_success_at = now_wall  # 1.6 项4：最近成功样本（=sample_timestamp 语义）
            self.live_last_update = now_wall
            self.sequence += 1

        # 4) 状态转换日志/事件（online/offline）
        online = bool(snapshot.get("online"))
        if self._last_online is not None and online != self._last_online:
            if online:
                logger.info("Strata 恢复在线: %s", self.metrics_url)
                self._record_event("strata_online", "success",
                                   {"provider": "strata", "url": self.metrics_url}, now_wall)
            else:
                logger.warning("Strata 离线（/metrics 连续 %d 次抓取失败）",
                               self._offline_streak)
                self._record_event("strata_offline", "warning",
                                   {"provider": "strata", "url": self.metrics_url}, now_wall)
        self._last_online = online

        self.last_snapshot = snapshot
        self.last_update = self.clock.now()
        return snapshot

    def _compute_activity(self, server_state: str | None = None) -> None:
        """
        统一 activity 判定（1.3.6，spec §8——**唯一实现**在
        strata_telemetry.unified_activity；Parser / Collector / Overview /
        Performance 全部使用同一规范化数据，禁止各自实现 busy 判断）。

        判定信号（任一有效且新鲜 => 有活动请求）：
        - telemetry.work.active > 0（HOT A，~1s）；
        - metrics.live.state == "reading" / "generating"（HOT B）；
        - metrics.live.running > 0 / outside_slots > 0（字段存在时；
          新版 Strata 缺失这些字段——缺失不补 0 判定）；
        - status.busy == true（WARM 辅助）。

        只有新鲜的明确空闲数据（telemetry.active==0 / live.state=="idle" /
        status.busy==false）才能确认 idle；信号冲突/缺失/过期 -> 保留短暂
        过渡状态（≤3 轮），之后 unknown——**绝不显示为空闲**（§26）。

        新鲜度（§27）：monotonic 接收时刻起算——Telemetry 5s / Status 15s /
        Metrics 3s（HOT 1s 节奏 ×3）；读取缓存不刷新新鲜度。
        """
        now_mono = self.clock.monotonic()
        tele_fresh = (
            self._telemetry_received_mono is not None
            and (now_mono - self._telemetry_received_mono) <= TELEMETRY_FRESH_TTL
        )
        metrics_fresh = (
            self._last_metrics_mono is not None
            and (now_mono - self._last_metrics_mono) <= HOT_INTERVAL * 3
        )
        st_status = self.endpoints.get("status")
        status_fresh = bool(
            st_status.available
            and st_status.last_attempt_mono is not None
            and (now_mono - st_status.last_attempt_mono) <= STATUS_FRESH_TTL
        )
        act = unified_activity(
            self._telemetry, self.live, self._status, self._health,
            # 1.6 项3：OK 分支传入本轮临时状态（避免对陈旧 waiting 短路
            # unknown 的循环依赖）；失败轮缺省用当前状态机
            server_state if server_state is not None else self.server_state,
            {"telemetry": tele_fresh, "metrics": metrics_fresh,
             "status": status_fresh},
            previous=self._last_activity,
        )
        self._last_activity = act
        self.activity_state = act

    def _persist_round(self) -> None:
        """
        1.3.3 WARM：Token 样本落库（消费 HOT 轮预校验通过的 pending 样本）。

        HOT 轮只更新内存；历史库写入保持既有 2s 节奏（1s 实时刷新不会
        加倍 SQLite 写入，spec §24）。无 pending（离线/无效/上一轮已消费）
        时不写库——绝不重放旧样本（会误关缺口、重复计数 delta）。
        落库时间戳用样本自身的采集时刻（HOT 轮 now），缺口判定以采样
        间隔为准。
        """
        pending = self._pending_sample
        if pending is None and not self._pending_events:
            return
        if pending is not None:
            self._pending_sample = None
            if len(pending) >= 6:
                normalized, metrics, now_wall, now_mono, sid, _ep = pending
            else:
                normalized, metrics, now_wall, now_mono = pending
                sid = self.server_id
            self._persist_valid_sample(normalized, metrics, now_wall, now_mono,
                                       server_id=sid)
            # 1.4.0：性能参数档案 + 请求级历史落库（WARM 节奏；失败不中断采集）
            self._persist_perf(metrics, now_wall, server_id=sid)
        # 1.3.6：Telemetry 事件缓冲落库（§16/§28：已按 instance.id+seq 去重，
        # 不会每秒重复写入；同步 DB 写只发生在 WARM 轮，不进实时发布路径）
        if self._pending_events:
            if self.db is None:
                self._pending_events.clear()  # 无 DB：缓冲不增长
            else:
                events, self._pending_events = self._pending_events, []
                now = self.clock.now()
                for e in events:
                    self._record_event("strata_request_event", "info", "strata",
                                       e, now)

    # ---- 1.4.0 性能参数追踪（配置档案 + 请求级历史）----

    def _note_perf_queue(self, view: dict) -> None:
        """
        维护 request_id → (queued_at, admitted_at) 映射（telemetry activity
        事件：queued/admitted），供 /metrics.requests 行的 queue_s 使用。
        有界：最多保留 512 条（事件按 seq 到达，dict 插入序=时间序）。
        """
        act = view.get("activity") or {}
        events = act.get("events") if isinstance(act, dict) else None
        if not isinstance(events, list) or not events:
            return
        q = self._perf_queue
        for ev in events:
            if not isinstance(ev, dict):
                continue
            rid = ev.get("request_id")
            at = ev.get("at")
            if not isinstance(rid, str) or not isinstance(at, (int, float)):
                continue
            name = ev.get("event")
            if name == "queued":
                q[rid] = (float(at), None)
            elif name == "admitted":
                prev = q.get(rid)
                if prev is not None:
                    q[rid] = (prev[0], float(at))
        if len(q) > 512:
            for rid in list(q.keys())[: len(q) - 512]:
                del q[rid]

    def _persist_perf(self, metrics: dict | None, now_wall: float,
                      server_id: str | None = None) -> None:
        """
        WARM 轮性能落库：
        1. 配置档案：指纹变化 → perf_config_profiles upsert（同指纹只更 last_seen）；
        2. 请求级历史：/metrics.requests[] → perf_requests（INSERT OR IGNORE 去重），
           profile_id 按 start_ts 回退映射（配置改回旧参数时落回同一档案行）；
        3. 保留策略：每小时清理一次超过 perf.retention_days 的记录。
        任何失败只记日志，不中断采集。
        """
        if self.db is None or not isinstance(metrics, dict):
            return
        sid = server_id or self.server_id  # 1.6 项1：归属=样本身份（flush 场景显式传旧服务 id）
        try:
            reqs = [r for r in (metrics.get("requests") or []) if isinstance(r, dict)]
            earliest = None
            for r in reqs:
                t = r.get("time")
                if isinstance(t, (int, float)) and not isinstance(t, bool):
                    earliest = t if earliest is None else min(earliest, t)
            cfg = strata_perf.extract_config(metrics)
            if cfg:
                fp = strata_perf.config_fingerprint(cfg)
                if fp != self._perf_last_fp:
                    self._perf_last_pid = self.db.record_perf_config(
                        sid, fp, cfg,
                        cfg.get("model"), cfg.get("engine_version"), now_wall,
                        first_seen=earliest)
                    self._perf_last_fp = fp
                    # 1.4.2 §5：配置事件时间线——首见 source=startup，
                    # 之后每次指纹变化 source=poll（backfill/重连触发另记）。
                    self.db.record_perf_config_event(
                        sid, now_wall, fp,
                        profile_id=self._perf_last_pid,
                        source="poll" if self._perf_event_seen else "startup")
                    self._perf_event_seen = True
            instance_id = "unknown"
            inst = (self._telemetry or {}).get("instance") or {}
            if isinstance(inst.get("id"), str):
                instance_id = inst["id"]
            qmap = {rid: (adm - queued) for rid, (queued, adm)
                    in self._perf_queue.items() if adm is not None}
            for req in reqs[-200:]:
                row = strata_perf.request_row(
                    req, server_id=sid, instance_id=instance_id,
                    queue_map=qmap)
                if row is None:
                    continue
                start = row.get("start_ts")
                row["profile_id"] = (
                    self.db.get_perf_config_profile_at(sid, start)
                    if start is not None else None)
                self.db.record_perf_request(row)
            if now_wall >= self._perf_prune_next:
                self._perf_prune_next = now_wall + 3600.0
                days = float(getattr(self.config.perf, "retention_days", 180))
                cutoff = now_wall - days * 86400.0
                self.db.prune_perf_requests(cutoff)
                # 1.5.0 B12：配置事件/档案与请求同保留口径（此前永久增长）
                self.db.prune_perf_config_events(cutoff)
                self.db.prune_perf_config_profiles(cutoff, cutoff)
        except Exception:
            logger.warning("性能参数落库失败（本轮跳过，不中断采集）", exc_info=True)

    # ---- 1.4.2 §5：requests=all 低频补采 + 配置事件 ----

    async def _run_perf_backfill(self, source: str = "backfill") -> int:
        """补采入口（防重入 + 异常隔离）；返回新插入行数。"""
        if self.db is None or self._perf_backfill_running:
            return 0
        self._perf_backfill_running = True
        try:
            return await self._backfill_perf_requests(source)
        except Exception:
            logger.warning("requests=all 补采失败（下轮重试）", exc_info=True)
            return 0
        finally:
            self._perf_backfill_running = False

    async def _backfill_perf_requests(self, source: str = "backfill",
                                      limit: int = 5000) -> int:
        """
        /metrics?requests=all 低频补采：覆盖采集断档/监视器重启/引擎重载
        期间漏掉的旧请求。

        - 归因用**每条请求自身的 start_ts**（get_perf_config_profile_at）——
          配置改动前的旧请求不会落到当前配置上；配置未知时 profile_id=None
          （区分"配置未知"与"真实历史"）；
        - INSERT OR IGNORE 去重，重复执行幂等；
        - 本轮回填的指纹与库内最近事件不同 → 记一条 source=<source> 事件；
        - queue_s 只对仍在 telemetry 活动映射内的近期请求可得，旧请求为
          None（不伪造）。
        """
        if self.db is None:
            return 0
        sid = self.server_id   # 1.6 项1 场景C：数据归属=请求时身份（非切换后身份）
        ep = self._epoch       # 代际守卫：旧代补采结果不推进内存指纹
        # 1.6 项3：instance_id 请求前捕获——抓取期间服务切换会把 _telemetry
        # 重置为 None（_isolate_service），响应后再读会丢旧服务实例 id
        # （或错系到新服务 id）
        instance_id = "unknown"
        inst = (self._telemetry or {}).get("instance") or {}
        if isinstance(inst.get("id"), str):
            instance_id = inst["id"]
        payload, ok, _ = await self._fetch_json(
            f"{self.metrics_rel_path}?requests=all", MAX_METRICS_BYTES,
            timeout=self._t_cold)
        if not ok or not isinstance(payload, dict):
            return 0
        reqs = [r for r in (payload.get("requests") or []) if isinstance(r, dict)]
        if not reqs:
            return 0
        inserted = 0
        for req in reqs[:limit]:
            row = strata_perf.request_row(
                req, server_id=sid, instance_id=instance_id)
            if row is None:
                continue
            start = row.get("start_ts")
            row["profile_id"] = (
                self.db.get_perf_config_profile_at(sid, start)
                if start is not None else None)
            if self.db.record_perf_request(row):
                inserted += 1
        # §12-R4 节④：补采入账——把漏记请求归属回各自开始日。delta 已在采集时
        # 全额入到采集日，此处为漏记请求补归属（按开始日入账 + unattr 余额回拨，
        # 净总量恒 = D 不重复）。epoch = totals.since（与采集同源）；seen 去重
        # 已入账请求（不重复计入）；事务提交后才标 seen（回滚不污染，节⑥）。
        # delta=None：补采轮无新 delta。
        _bf_epoch = (payload.get("totals") or {}).get("since")
        if reqs and _bf_epoch is not None:
            _bf_now = self.clock.now()
            _bf_dd = local_date(_bf_now)
            _bf_newly: list = []
            _bf_conn = self.db._connect()

            def _bf_do():
                _bf_newly.clear()   # 重试重跑防重复收集
                with _bf_conn:
                    self.db._book_requests(
                        _bf_conn, reqs, _bf_epoch, ("strata", sid),
                        _bf_now, _bf_dd, _bf_newly,
                        delta=None, is_baseline=False)

            with self.db._write_lock:
                self.db._tx_with_retry(_bf_do, what="backfill")
            if _bf_newly:
                _bf_seen = getattr(self.db, "_recon_seen", None)
                if _bf_seen is None:
                    _bf_seen = self.db._recon_seen = {}
                for _bk in _bf_newly:
                    _bf_seen[_bk] = True
                if len(_bf_seen) > 500:   # 有界（FIFO 淘汰最旧）
                    for _old in list(_bf_seen)[:len(_bf_seen) - 400]:
                        _bf_seen.pop(_old, None)
        cfg = strata_perf.extract_config(payload)
        if cfg:
            fp = strata_perf.config_fingerprint(cfg)
            if fp != self.db.get_last_perf_config_fingerprint(sid):
                now_wall = self.clock.now()
                # 1.5.1 #1：补采观测到新指纹（轮询错过的切换）——先 upsert 档案
                # （指纹=身份）再记事件，保证事件 profile_id 指向本轮观测到的
                # 指纹而不是最近旧档案（否则事件优先归因会把新请求错系到旧档案）。
                # first_seen 用观测时刻：真实生效时刻未知（上一事件与 now 之间
                # 任意点），不伪造更早的覆盖窗。
                pid = self.db.record_perf_config(
                    sid, fp, cfg,
                    cfg.get("model"), cfg.get("engine_version"), now_wall)
                if pid is None:
                    pid = self.db.get_perf_config_profile_at(sid, now_wall)
                    if pid is None and fp == self._perf_last_fp:
                        pid = self._perf_last_pid
                self.db.record_perf_config_event(
                    sid, now_wall, fp, profile_id=pid,
                    source=source, request_count=len(reqs))
                if ep == self._epoch and sid == self.server_id:
                    # 1.6 项1：当前身份才推进内存指纹（旧代不挡新服务建档）
                    self._perf_last_fp = fp
        logger.info("requests=all 补采完成（%s）：新增 %d / 拉取 %d 条",
                    source, inserted, len(reqs))
        return inserted

    async def _perf_backfill_work(self) -> None:
        """COLD：requests=all 低频补采（PERF_BACKFILL_INTERVAL；single-flight）。"""
        await self._run_perf_backfill("backfill")

    def _schedule_perf_backfill(self, source: str) -> None:
        """引擎重载（重连等价）等事件：立即调度一次补采（防重入；不阻塞 HOT）。"""
        t = self._perf_backfill_task
        if t is not None and not t.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._perf_backfill_task = loop.create_task(
            self._run_perf_backfill(source), name="strata-perf-backfill-trigger")

    async def _poll_status(self) -> None:
        """WARM：/status（5s 节流；辅助源，失败保留上一轮值——故障隔离）。"""
        if not self.endpoints.get("status").should_poll(self.clock.monotonic()):
            return
        ep = self._epoch  # 1.6 项1：代际守卫
        raw, ok, _ = await self._fetch_json(
            "/status", MAX_SMALL_BYTES, timeout=self._t_warm, endpoint="status")
        if ep != self._epoch:
            return  # 1.6 项1：请求期间服务切换——旧代结果不进内存态
        if ok and isinstance(raw, dict):
            # 隐私边界：tail / tool 剥离（tail 是正在生成的实际文本）
            self._status = {k: v for k, v in raw.items() if k not in ("tail", "tool")}
            self.endpoint_ok["status"] = True
        else:
            # 保留上一轮值（stale）；端点健康由 EndpointState 表达
            self.endpoint_ok["status"] = False

    async def _poll_slots(self) -> None:
        """WARM：/slots（10s；Slot 信息/数量/辅助诊断——不参与 activity）。"""
        if not self.endpoints.get("slots").should_poll(self.clock.monotonic()):
            return
        ep = self._epoch  # 1.6 项1：代际守卫
        raw, ok, _ = await self._fetch_json(
            "/slots", MAX_SMALL_BYTES, timeout=self._t_warm, endpoint="slots")
        if ep != self._epoch:
            return  # 1.6 项1：请求期间服务切换——旧代结果不进内存态
        if ok and isinstance(raw, list):
            self._slots = raw
            self.endpoint_ok["slots"] = True
        else:
            self.endpoint_ok["slots"] = False

    async def _poll_health(self) -> None:
        """WARM：/health（10s；metrics 失败时立即重探——区分 unreachable/monitoring_error）。"""
        if not self.endpoints.get("health").should_poll(self.clock.monotonic()):
            return
        ep = self._epoch  # 1.6 项1：代际守卫
        raw, ok, _ = await self._fetch_json(
            "/health", MAX_SMALL_BYTES, timeout=self._t_warm, endpoint="health")
        if ep != self._epoch:
            return  # 1.6 项1：请求期间服务切换——旧代结果不进内存态
        if ok and isinstance(raw, dict):
            self._health = build_health_info(raw)
            self._note_model_loaded()
            self.endpoint_ok["health"] = True
        else:
            # 探测失败：旧 health 不可再当权威（否则"整体不可达"误判为"监测异常"）
            self._health = None
            self.endpoint_ok["health"] = False

    async def _poll_metadata(self) -> None:
        """COLD：/props + /v1/models（模型元数据；600s + 重连）。"""
        if not self.endpoints.get("props").should_poll(self.clock.monotonic()):
            return
        ep = self._epoch  # 1.6 项1：代际守卫
        props_raw, props_ok, _ = await self._fetch_json(
            "/props", MAX_SMALL_BYTES, timeout=self._t_cold, endpoint="props")
        models_raw, models_ok, _ = await self._fetch_json(
            "/v1/models", MAX_SMALL_BYTES, timeout=self._t_cold, endpoint="models")
        if ep != self._epoch:
            # 1.6 项1：请求期间服务切换——旧代不写 _props/_models，也不清
            # _reconnect_pending（新服务仍需取自己的元数据）
            return
        self.endpoint_ok["props"] = props_ok and isinstance(props_raw, dict)
        self.endpoint_ok["models"] = models_ok and isinstance(models_raw, dict)
        if props_ok and isinstance(props_raw, dict):
            self._props = props_raw
        if models_ok and isinstance(models_raw, dict):
            self._models = models_raw
        self._refresh_static()
        self._reconnect_pending = False

    # ---- 1.3.6：Native Telemetry（HOT A）----

    def _ensure_state_cache(self) -> dict[str, float]:
        """
        §28：HOT 路径的 Counter Baseline 状态缓存（替代每轮同步 db.get_state()）。
        首次使用时从 DB 加载一次；仅在落库**成功**后推进（见
        _persist_valid_sample）——DB 失败不推进 Baseline，下一有效样本
        重算完整 delta（不重复累计）。
        """
        if not self._state_loaded:
            self._state_cache = self._namespaced_state()
            self._state_loaded = True
        return self._state_cache

    async def _telemetry_round(self) -> None:
        """
        1.3.6 HOT A：GET /v1/telemetry（Native Telemetry，Schema Version 1）。

        独立任务 / 独立超时（HOT_TIMEOUT）/ 独立错误状态 / 独立 Last Good
        Snapshot（self._telemetry）/ Single Flight（由 _telemetry_loop 的
        deadline 调度保证）——与 HOT B（/metrics）互不阻塞，不等待对方
        完成才发布（spec §23）。

        职责（spec §5/§6/§9/§16/§25/§27）：
        - 服务活动、实例身份（instance.id/boot_time）、请求关联（work.requests
          + activity 事件流，seq 去重）、原生速率（rates.answer_tok_s）、
          服务整体输出 Counter 差分 TPS（aggregate_output_tps）；
        - 实例变化 -> 清旧请求关联/速率 Baseline/事件游标（**历史库不清**）；
        - 404/501 -> 旧版兼容回退（/metrics 路径不受影响）；
          401/403 -> 鉴权失败，不通过自动降级绕过；
          Schema 不兼容 -> 明确报告，不猜测结构；
        - 失败只记端点状态——保留上一份 Last Good Snapshot，绝不覆盖为 None。
        """
        now_mono = self.clock.monotonic()
        ep = self._epoch  # 1.6 项1：代际守卫
        st = self.endpoints.get("telemetry")
        if not st.should_poll(now_mono):
            st.record_skip()
            return
        text, ok, _err = await self._fetch_text(
            "/v1/telemetry", MAX_TELEMETRY_BYTES,
            headers={"Accept": "application/json"},
            timeout=self._t_hot, endpoint="telemetry", stream=True)
        if ep != self._epoch:
            return  # 1.6 项1：请求期间服务切换——旧代 telemetry 不进内存态
        if not ok or text is None:
            # 旧版回退（404）：保持旧 /metrics 监控路径；鉴权失败（401/403）
            # 不绕过——两者都只表现为 telemetry 端点不可用
            self.endpoint_ok["telemetry"] = False
            return
        raw = parse_telemetry_json(text)
        if raw is None:
            self._record_endpoint("telemetry", self.clock.now(),
                                  self.clock.monotonic(), "invalid_response")
            self.endpoint_ok["telemetry"] = False
            return
        view = build_telemetry_view(raw)
        if view is None:
            self._record_endpoint("telemetry", self.clock.now(),
                                  self.clock.monotonic(), "invalid_response")
            self.endpoint_ok["telemetry"] = False
            return
        schema_error = view.get("schema_error")
        if schema_error:
            # Schema 不兼容：明确报告，不猜测结构（§26）；同一错误不重复刷日志
            self._telemetry_schema_error = schema_error
            if self._last_schema_error_logged != schema_error:
                logger.warning("Strata Native Telemetry Schema 不兼容: %s", schema_error)
                self._last_schema_error_logged = schema_error
            self._record_endpoint("telemetry", self.clock.now(),
                                  self.clock.monotonic(), "schema_incompatible")
            self.endpoint_ok["telemetry"] = False
            return
        if self._telemetry_schema_error is not None:
            self._telemetry_schema_error = None
            self._last_schema_error_logged = None

        self._telemetry = view
        self._telemetry_received_mono = now_mono   # 本地接收时刻（§27：Age 优先 monotonic）
        self._telemetry_sampled_at = view.get("sampled_at")
        self.endpoint_ok["telemetry"] = True
        self._note_perf_queue(view)

        # ---- 生命周期识别（§25）----
        inst = view.get("instance") or {}
        totals = view.get("totals") or {}
        instance_id = inst.get("id") if isinstance(inst.get("id"), str) else None
        lc = self._lifecycle.observe(
            instance_id=instance_id,
            boot_time=inst.get("boot_time"),
            totals_since=totals.get("since"),
            model_id=(view.get("model") or {}).get("id"),
        )
        if lc["instance_changed"]:
            # 实例改变（HTTP 服务重启/boot 代际变化）：清旧请求关联、实时速率
            # Baseline、旧事件游标和不兼容瞬时状态——**历史数据库不得清空**
            self._counter_tracker.reset()
            self._event_tracker.reset()
            self.aggregate_output_tps = None
            self._last_activity = None
            self._last_event_gap_logged = None
            logger.info("Strata 服务实例改变（instance.id/boot_time）：重建 Telemetry "
                        "Baseline，清除旧请求关联（历史数据保留）")
        if lc["model_switched"]:
            logger.info("Strata 模型切换: %s", (view.get("model") or {}).get("id"))

        # ---- 事件流 + 请求关联（§16：instance.id + event.seq 去重；不补造）----
        ev = self._event_tracker.observe(
            instance_id, view.get("activity"),
            (view.get("work") or {}).get("requests"))
        if ev["gap_detected"] and self._event_tracker.last_gap != self._last_event_gap_logged:
            self._last_event_gap_logged = self._event_tracker.last_gap
            logger.warning("Strata Telemetry 事件 seq 缺口 %s：事件历史不完整"
                           "（记录，不补造遗漏事件）", self._event_tracker.last_gap)
        # 新事件缓冲 -> WARM 轮落库（§28：同步 DB 写不进实时发布路径；
        # 已处理事件去重后不会重复写入；缓冲有界——WARM 停摆时不无限增长）
        for e in ev["new_events"]:
            self._pending_events.append({
                "seq": e.get("seq"), "request_id": e.get("request_id"),
                "event": e.get("event"), "outcome": e.get("outcome"),
            })
        if len(self._pending_events) > 512:
            del self._pending_events[:-512]

        # ---- 服务整体实时输出吞吐（§9-C：Counter 差分；首采样=None）----
        rates = view.get("rates") or {}
        self.aggregate_output_tps = self._counter_tracker.sample(
            instance_id, view.get("sampled_at"),
            rates.get("output_tokens_server_counter"))

        # 合并发布：Telemetry 新鲜成功即刻重算统一 activity（不等 /metrics）
        self._recompute_activity()

    def _note_engine_gen(self, metrics: dict) -> None:
        """engine.gen 变化（引擎重新加载——不一定代表 HTTP 服务重启，§25）。"""
        gen = (metrics.get("engine") or {}).get("gen") if isinstance(metrics, dict) else None
        if gen is None:
            return
        lc = self._lifecycle.observe(engine_gen=gen)
        if lc["engine_reloaded"]:
            logger.info("Strata 引擎重新加载（engine.gen=%s）", gen)
            # 1.4.2：引擎重载≈重连——立即补采一次，把新会话/断档期请求收进来
            self._schedule_perf_backfill("reconnect")

    def _recompute_activity(self) -> None:
        """统一 activity 判定入口（唯一实现：strata_telemetry.unified_activity）。"""
        self._compute_activity()

    async def collect_once(self) -> dict:
        """
        一轮完整采集（1.3.3 兼容入口：测试 / 独立模式 / lifespan 首轮）。

        顺序与 1.3.2 一致（辅助端点先行，live 状态用最新 status 构建）：
        /status 每轮；/slots 每 2 轮、/health 每 5 轮（metrics 失败立即重探）、
        /props+/v1/models 首轮/重连/每 300 轮 -> HOT /metrics 轮 -> WARM 落库。
        1.3.3 生产路径改用 start() 多任务分层（HOT 1s / WARM 2s / COLD）。
        """
        self._round += 1
        await self._poll_status()
        poll_health = (
            self._reconnect_pending
            or self._round % 5 == 1
            or self.endpoints.get("metrics").consecutive_failures > 0
        )
        if self._reconnect_pending or self._round % 2 == 1:
            await self._poll_slots()
        if poll_health:
            await self._poll_health()
        if self._reconnect_pending or self._round % 300 == 1:
            await self._poll_metadata()
        # 1.3.6：Native Telemetry 先行（activity 合并用最新视图；失败不影响后续）
        try:
            await self._telemetry_round()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Strata Telemetry 轮错误（不影响 /metrics）: %r", exc)
        snapshot = await self._hot_round()
        try:
            self._persist_round()
        except Exception as exc:
            logger.exception("Strata WARM 落库轮错误（不影响 HOT）: %r", exc)
        # 1.3.2 低频遥测兼容：未走 start() 的 COLD 任务时（测试 / 独立模式 /
        # lifespan 首轮），保留 15s histogram + 300s /v1/status 轮次调度
        if not self._started:
            now_mono = self.clock.monotonic()
            if now_mono - self._last_histo_mono >= HISTOGRAM_INTERVAL:
                self._last_histo_mono = now_mono
                try:
                    await self._poll_histogram_and_hardware()
                except Exception as exc:
                    logger.debug("Strata 遥测轮错误（延迟/硬件）: %r", exc)
            if (not self._v1status_done) or \
                    (now_mono - self._last_v1status_mono >= V1_STATUS_INTERVAL):
                self._last_v1status_mono = now_mono
                try:
                    await self._poll_v1_status()
                except Exception as exc:
                    logger.debug("Strata /v1/status 轮错误: %r", exc)
        return snapshot

    def realtime_payload(self) -> dict:
        """
        1.3.6 /api/realtime 数据源（spec §30 规范化结构；保持旧契约兼容）：

        - activity：unified_activity 唯一判定（§8；含 service 生命周期字段）；
        - throughput（§9 三种速率 + §10 服务整体输出，明确区分）：
            engine_decode_tps       = telemetry.rates.answer_tok_s（引擎报告，
                                      标注 engine_decode_window_s 窗口——通常 2s）
            request_mean_decode_tps = metrics.live.tok_s_mean（当前请求平均，
                                      不用已完成请求的平均覆盖）
            aggregate_output_tps    = telemetry Counter 差分（服务整体实时输出；
                                      与 completed totals delta 解耦——§10）
            prefill_mean_tps        = telemetry.rates.prefill_tok_s 或
                                      metrics.live.prefill_tok_s_mean
            current_*/average_*     = 1.3.5 阶段路由（保留兼容）；
        - requests：live running/waiting/queued + telemetry work 计数（§24：
          活动请求数首选 Telemetry）；
        - progress：当前请求 Prompt/Decode 进度与**当前请求**缓存复用（§12/§13：
          reused/prompt_tokens = 当前请求复用率，不用生命周期累计）；
        - instance/devices：实例身份（关联键）与每卡遥测（§20）；
        - request_lifecycle：事件跟踪器摘要（§16/§17：首引擎 Token 耗时、
          排队/准入/完成时间；finished_at_estimated 明确标记为估计值）；
        - freshness（§27）：各来源独立 age（monotonic 接收时刻）+ 远端
          sampled_at（不假定与本机时钟同步）；
        - diagnostics：HOT 循环诊断 + 各端点健康（§33 扩展字段）。
        严格 0-vs-null：缺失/不支持字段 = None。
        """
        now = self.clock.now()
        now_mono = self.clock.monotonic()
        act = self.activity_state or {}
        live = self.live or {}
        snap = self.last_snapshot or {}
        total_slots = len(self._slots) if self._slots else None
        age_ms = (
            int(max(0.0, (now - self.sample_timestamp) * 1000))
            if self.sample_timestamp is not None else None
        )
        # 1.3.6：各来源新鲜度（monotonic 接收 age——§27；读缓存不刷新）
        tele_fresh = (
            self._telemetry_received_mono is not None
            and (now_mono - self._telemetry_received_mono) <= TELEMETRY_FRESH_TTL
        )
        metrics_fresh = (
            self._last_metrics_mono is not None
            and (now_mono - self._last_metrics_mono) <= HOT_INTERVAL * 3
        )
        st_status = self.endpoints.get("status")
        status_fresh = bool(
            st_status.available and st_status.last_attempt_mono is not None
            and (now_mono - st_status.last_attempt_mono) <= STATUS_FRESH_TTL
        )

        def _age_ms(mono: float | None) -> int | None:
            return (int(max(0.0, (now_mono - mono) * 1000))
                    if mono is not None else None)

        tele = self._telemetry if tele_fresh else {}
        rates = tele.get("rates") or {}
        work = tele.get("work") or {}
        inst = tele.get("instance") or {}
        # errors：仅不可用端点（可用端点不占 payload）
        _errors = {}
        for _name in self.endpoints.names():
            _st = self.endpoints.get(_name)
            if not _st.available:
                _errors[_name] = _st.to_dict(now)
        # 1.3.5：实时 TPS 阶段路由（与总览页 /api/overview 同口径；见 docstring）
        _tok_s = live.get("tok_s")
        if act.get("active") and _tok_s is not None:
            if act.get("state") == "reading":
                _cur_prompt, _cur_decode = _tok_s, None
            else:
                _cur_prompt, _cur_decode = None, _tok_s
        else:
            _cur_prompt, _cur_decode = None, None
        # 1.3.6 §9-A：当前引擎生成速率优先 telemetry.rates.answer_tok_s
        _engine_decode = rates.get("answer_tok_s") if tele_fresh else None
        _prefill_mean = (rates.get("prefill_tok_s") if tele_fresh else None)
        if _prefill_mean is None:
            _prefill_mean = live.get("prefill_tok_s_mean")
        return {
            "provider": "strata",
            "server_online": bool(snap.get("online")),
            "activity": {
                "active": act.get("active"),
                "state": act.get("state"),
                "phase": act.get("phase"),
                "source": act.get("source"),
                "confidence": act.get("confidence"),
                "service": act.get("service"),
            },
            "throughput": {
                "current_decode_tps": _cur_decode,
                "current_prompt_tps": _cur_prompt,
                "average_decode_tps": live.get("tok_s_mean"),
                "average_prompt_tps": live.get("prefill_tok_s_mean"),
                # 1.3.6（§9/§10）：三种速率 + 服务整体输出（明确区分，不平均）
                "engine_decode_tps": _engine_decode,
                "engine_decode_window_s": (
                    rates.get("answer_window_s") if tele_fresh else None),
                "request_mean_decode_tps": live.get("tok_s_mean"),
                "aggregate_output_tps": (
                    self.aggregate_output_tps if tele_fresh else None),
                "prefill_mean_tps": _prefill_mean,
            },
            "requests": {
                "processing": live.get("running"),
                "waiting": live.get("waiting_total"),
                "queued": live.get("queued"),
                # 1.3.6（§24）：活动请求数首选 Telemetry work 计数
                "active": work.get("active") if tele_fresh else None,
                "slots_requested": work.get("slots_requested") if tele_fresh else None,
                "slots_effective": (
                    work.get("slots_effective") if tele_fresh else None),
                "queued_telemetry": work.get("queued") if tele_fresh else None,
            },
            "slots": {
                "active": live.get("outside_slots"),
                "total": total_slots,
            },
            "tokens": {
                "prompt": live.get("prompt_tokens"),
                "generated": live.get("generated"),
                "max_tokens": live.get("max_tokens"),
                # 1.3.6（§13）：当前请求缓存复用（实时推理区展示）
                "reused": live.get("reused"),
            },
            # 1.3.6（§12/§13）：当前请求进度（Prompt Read 真实进度 +
            # 当前请求复用；generated 含进行中输出——与已完成累计解耦）
            "progress": {
                "prompt_tokens": live.get("prompt_tokens"),
                "generated": live.get("generated"),
                "max_tokens": live.get("max_tokens"),
                "reused": live.get("reused"),
                "prompt_read": live.get("prompt_read"),
                "prompt_total": live.get("prompt_total"),
                "elapsed_s": live.get("elapsed_s"),
            },
            # 1.3.6（§5/§25）：实例身份（请求关联键；重启检测）
            "instance": ({
                "id": inst.get("id"),
                "state": inst.get("state"),
                "boot_time": inst.get("boot_time"),
            } if tele_fresh else None),
            # 1.3.6（§20）：每卡遥测（显存 Bytes/util 百分数/temp 摄氏/power W）
            "devices": list(tele.get("devices") or []),
            # 1.3.6（§16/§17）：请求生命周期（事件跟踪；估计值明确标记）
            "request_lifecycle": self._event_tracker.summary(),
            "freshness": {
                "sample_timestamp": self.sample_timestamp,
                "age_ms": age_ms,
                "source": "strata.metrics",
                # 1.6 项4：四时刻——尝试（轮开始）/成功（样本）/落库（写成功）
                # 语义各异；last_success_at == sample_timestamp（别名，显性暴露）
                "last_attempt_at": self.last_attempt_at,
                "last_success_at": self.last_success_at,
                "last_persisted_at": self.last_persisted_at,
                # 1.3.6（§27）：各来源独立新鲜度（monotonic 接收 age）
                "telemetry_age_ms": _age_ms(self._telemetry_received_mono),
                "metrics_age_ms": _age_ms(self._last_metrics_mono),
                "status_age_ms": _age_ms(
                    st_status.last_attempt_mono if st_status.available else None),
                "server_sampled_at": (
                    self._telemetry_sampled_at if tele_fresh else None),
            },
            "errors": _errors,
            "diagnostics": {
                "hot_loop_interval_ms": int(round(self.hot_interval * 1000)),
                "last_hot_duration_ms": int(round(self.last_hot_duration_s * 1000)),
                "hot_overrun": self.hot_overrun,
                "hot_overrun_count": self.hot_overrun_count,
                # 1.3.6（§33）：Telemetry 循环诊断 + schema 错误（如有）
                "telemetry_loop_interval_ms": int(round(TELEMETRY_INTERVAL * 1000)),
                "last_telemetry_duration_ms": int(
                    round(self.last_telemetry_duration_s * 1000)),
                "telemetry_schema_error": self._telemetry_schema_error,
                "source": {
                    name: self.endpoints.get(name).to_dict(now)
                    for name in ("metrics", "telemetry", "slots", "status",
                                 "health", "prometheus", "v1status",
                                 "props", "models")
                },
            },
        }

    # ---- 1.3.3 任务编排（start / 循环 / 取消） ----

    def start(self) -> None:
        """
        启动 1.3.3 分层采集任务（幂等；lifespan 在首轮 collect_once 后调用）。

        - HOT 任务（1s deadline）：_hot_round（只 /metrics + 内存更新）；
        - WARM 任务（poll_interval，默认 2s）：_warm_round（DB 落库 +
          /status 5s + /slots 10s + /health 10s，各端点独立故障隔离）；
        - COLD 任务（single-flight 后台任务）：histogram 15s /
          /v1/status 300s / props+models 600s——上一轮未完成则跳过本轮，
          绝不阻塞 HOT PATH；exception 捕获、CancelledError 传播。
        """
        if self._started:
            return
        self._started = True
        loop = asyncio.get_running_loop()
        self._scheds = {}  # 1.5.0 阶段三：注册表 provider（各循环首步填充）
        # 1.3.6：HOT A（/v1/telemetry）与 HOT B（/metrics）各自独立 1s
        # deadline 任务——独立超时/错误状态/Last Good Snapshot，互不阻塞，
        # 不等待对方完成才发布（spec §23）
        self._telemetry_task = loop.create_task(
            self._telemetry_loop(), name="strata-telemetry")
        self._hot_task = loop.create_task(self._hot_loop(), name="strata-hot")
        self._warm_task = loop.create_task(self._warm_loop(), name="strata-warm")
        self._cold_tasks = [
            loop.create_task(
                self._cold_loop(self._histo_work, HISTOGRAM_INTERVAL, "histo"),
                name="strata-histo"),
            loop.create_task(
                self._cold_loop(self._v1status_work, V1_STATUS_INTERVAL, "v1status"),
                name="strata-v1status"),
            loop.create_task(
                self._cold_loop(self._metadata_work, METADATA_INTERVAL, "metadata"),
                name="strata-metadata"),
            loop.create_task(
                self._cold_loop(self._perf_backfill_work,
                                PERF_BACKFILL_INTERVAL, "perf-backfill"),
                name="strata-perf-backfill"),
        ]
        # 启动补采：COLD 循环首轮要等一个周期（5 分钟），监视器刚启动时的
        # 断档窗口不宜空等——立即跑一次（lifespan 首轮 collect_once 之后）。
        # 1.5.0 A14：纳入 _cold_tasks 跟踪——stop_tasks 可取消在途的启动补采。
        self._cold_tasks.append(
            loop.create_task(
                self._run_perf_backfill("startup"), name="strata-perf-backfill-startup"))

    def public_scheds(self) -> dict:
        """
        1.5.0 阶段三：BackendScheduler provider（server lifespan 注册）。

        返回 {name: (category, sched, task)}——各循环协程首步创建调度器后出现。
        """
        return {n: ("strata", s, t)
                for n, (s, t) in getattr(self, "_scheds", {}).items()}

    async def _hot_loop(self) -> None:
        """HOT 循环：monotonic deadline 调度（不漂移/不重叠/不追赶）。

        GAP-006 语义：_hot_round 抛异常（理论上已内部捕获一切）只记日志，
        本轮仍用最近快照输出（每轮都有输出，循环不空转）。
        """
        sched = DeadlineScheduler(self.hot_interval, self.clock, name="strata-hot")
        self._scheds["strata-hot"] = (sched, asyncio.current_task())  # 1.5.0 阶段三

        async def _work() -> None:
            try:
                snap = await self._hot_round()
            except Exception:
                logger.exception("Strata HOT 轮异常（已记录，继续下一轮）")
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
                    logger.exception("Strata on_hot_round 回调异常（不影响采集）")

        await sched.run(_work)

    async def _telemetry_loop(self) -> None:
        """1.3.6 HOT A 循环：monotonic deadline 调度（与 _hot_loop 同语义）。

        独立任务/独立调度器：/v1/telemetry 卡 1.5s+ 或持续失败时，
        /metrics 的 1s 节奏完全不受影响（反之亦然）；任何单轮异常只记
        日志，循环不退出；关闭时由 stop_tasks 正确取消。
        """
        sched = DeadlineScheduler(TELEMETRY_INTERVAL, self.clock,
                                  name="strata-telemetry")
        self._scheds["strata-telemetry"] = (sched, asyncio.current_task())  # 1.5.0 阶段三

        async def _work() -> None:
            try:
                await self._telemetry_round()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Strata Telemetry 轮异常（已记录，继续下一轮）")
            self.last_telemetry_duration_s = sched.last_duration_s

        await sched.run(_work)

    async def _warm_loop(self) -> None:
        """WARM 循环：DB 落库 + 辅助端点（各自节流、故障隔离）。"""
        sched = DeadlineScheduler(self.interval, self.clock, name="strata-warm")
        self._scheds["strata-warm"] = (sched, asyncio.current_task())  # 1.5.0 阶段三

        async def _work() -> None:
            try:
                self._persist_round()
            except Exception as exc:
                logger.exception("Strata WARM 落库轮错误: %r", exc)
            now_mono = self.clock.monotonic()
            metrics_dead = self.endpoints.get("metrics").consecutive_failures > 0
            if now_mono - self._last_status_mono >= STATUS_INTERVAL:
                self._last_status_mono = now_mono
                await self._poll_status()
            if now_mono - self._last_slots_mono >= SLOTS_INTERVAL:
                self._last_slots_mono = now_mono
                await self._poll_slots()
            # metrics 失败时立即重探 health（区分 unreachable / monitoring_error）
            if metrics_dead or now_mono - self._last_health_mono >= HEALTH_INTERVAL:
                self._last_health_mono = now_mono
                await self._poll_health()

        await sched.run(_work)

    async def _cold_loop(self, work, interval: float, name: str) -> None:
        """
        COLD single-flight 循环（§10）：每类低频任务最多一个 in-flight；
        上一轮未完成（慢 endpoint 拖延）则跳过本轮——绝不堆积、
        绝不影响 HOT PATH。
        """
        sched = DeadlineScheduler(interval, self.clock, name=f"strata-{name}")
        self._scheds[f"strata-{name}"] = (sched, asyncio.current_task())  # 1.5.0 阶段三

        async def _guarded() -> None:
            if name in self._cold_inflight:
                logger.debug("Strata COLD %s 上一轮未完成，跳过本轮（single-flight）", name)
                return
            self._cold_inflight.add(name)
            try:
                await work()
            finally:
                self._cold_inflight.discard(name)

        await sched.run(_guarded)

    async def _histo_work(self) -> None:
        """COLD：延迟 Histogram + 后端硬件落库（15s；?format=prometheus）。"""
        if not self.endpoints.get("prometheus").should_poll(self.clock.monotonic()):
            return
        try:
            await self._poll_histogram_and_hardware()
        except Exception as exc:
            logger.debug("Strata 遥测轮错误（延迟/硬件，不影响 HOT）: %r", exc)
            self.endpoints.get("prometheus").record_failure(
                self.clock.now(), self.clock.monotonic(), "temporarily_unavailable")

    async def _v1status_work(self) -> None:
        """COLD：/v1/status uptime/并发（300s；重启归零）。"""
        if not self.endpoints.get("v1status").should_poll(self.clock.monotonic()):
            return
        try:
            await self._poll_v1_status()
        except Exception as exc:
            logger.debug("Strata /v1/status 轮错误（不影响 HOT）: %r", exc)
            self.endpoints.get("v1status").record_failure(
                self.clock.now(), self.clock.monotonic(), "temporarily_unavailable")

    async def _metadata_work(self) -> None:
        """COLD：/props + /v1/models 模型元数据（600s + 重连）。"""
        await self._poll_metadata()

    async def stop_tasks(self) -> None:
        """取消全部后台采集任务（shutdown；幂等；CancelledError 不外泄）。"""
        tasks = [t for t in (self._telemetry_task, self._hot_task,
                             self._warm_task, *self._cold_tasks)
                 if t is not None]
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._telemetry_task = None
        self._hot_task = None
        self._warm_task = None
        self._cold_tasks = []
        self._cold_inflight.clear()
        self._started = False


    @staticmethod
    def _sanitize_hardware(metrics: dict) -> dict | None:
        from strata_parser import _HARDWARE_ALLOWED, _HARDWARE_STATIC_ALLOWED
        hw = metrics.get("hardware")
        hw_static = metrics.get("hardware_static")
        if not isinstance(hw, dict) and not isinstance(hw_static, dict):
            return None
        return {
            "live": {k: v for k, v in (hw or {}).items() if k in _HARDWARE_ALLOWED},
            "static": {k: v for k, v in (hw_static or {}).items()
                       if k in _HARDWARE_STATIC_ALLOWED},
        }

    # ---- 1.3.2：低频遥测（延迟 Histogram + 后端硬件 + /v1/status） ----

    async def _poll_histogram_and_hardware(self) -> None:
        """
        15s 低频遥测（spec §8/§10/§13）：
        1) GET /metrics?format=prometheus -> 解析 3 个 vLLM 延迟 Histogram
           （TTFT / ITL / E2E），按 (metric, model) 对相邻采样求 bucket delta
           （Counter Reset 感知）落库 latency_histogram；
        2) 上一轮 /metrics 的 hardware 摘要落库 strata_hardware（PCIe 趋势用；
           复用已抓数据，不发额外请求）。

        失败只记 debug——延迟/硬件遥测缺失不影响 Token 主流程。
        """
        if self.db is None:
            return
        # 1) 延迟 Histogram（content negotiation：?format=prometheus + Accept text/plain）
        # 1.3.3：COLD 独立任务（_histo_work 驱动），绝不进 HOT PATH；
        # 本方法阻塞多久都不影响 /metrics 的 1s 节奏（single-flight 保护）。
        ep = self._epoch  # 1.6 项1：代际守卫
        try:
            text, ok, _ = await self._fetch_text(
                f"{self.metrics_rel_path}?format=prometheus", MAX_METRICS_BYTES,
                headers={"Accept": "text/plain"},
                timeout=self._t_cold, endpoint="prometheus")
        except asyncio.CancelledError:
            raise
        except Exception:
            ok, text = False, None
        if ep != self._epoch:
            # 1.6 项1：请求期间服务切换——旧代 histogram/硬件结果不写库
            # （_histo_prev 基线与 server_id 归属必须同代）
            return
        if ok and text is not None:
            self._histo_capable = True
            self.endpoint_ok["prometheus"] = True
            from prometheus_parser import (
                bucket_interval_deltas, histogram_bucket_delta,
                parse_histogram_series, parse_prometheus,
            )
            fams = parse_prometheus(text)
            _METRIC_MAP = {
                "vllm:time_to_first_token_seconds": "ttft",
                "vllm:inter_token_latency_seconds": "itl",
                "vllm:e2e_request_latency_seconds": "e2e",
            }
            seen: set = set()
            now = self.clock.now()
            for fname, mkey in _METRIC_MAP.items():
                fam = fams.get(fname)
                if fam is None:
                    continue
                for series in parse_histogram_series(fam):
                    model = series.labels.get("model_name") or ""
                    key = (mkey, model)
                    seen.add(key)
                    prev = self._histo_prev.get(key)
                    # 首次采样只建基线（delta 全 0，不落库）
                    if prev is not None:
                        # 每 le 累计差（reset 感知）-> 每桶区间 delta（落库形态）
                        le_deltas = histogram_bucket_delta(
                            prev["buckets"], series.buckets)
                        deltas = bucket_interval_deltas(le_deltas)
                        if any(d > 0 for d in deltas.values()):
                            self.db.record_latency_histogram(
                                self.server_id, mkey, model, deltas, now=now)
                    self._histo_prev[key] = {"buckets": dict(series.buckets)}
            # 周期重置/模型切换：消失的序列基线作废（避免跨周期错误 delta）
            for key in list(self._histo_prev.keys()):
                if key not in seen:
                    del self._histo_prev[key]
        else:
            if self._histo_capable is None:
                self._histo_capable = False
                self.endpoint_ok["prometheus"] = False

        # 2) 后端硬件采样（复用本轮 /metrics 的 hardware，无额外请求）
        hw_live = (self.backend_hardware or {}).get("live") or {}
        from strata_parser import _num
        sample = {
            "gpu_util": _num(hw_live.get("gpu_util")),
            "gpu_mem_used": _num(hw_live.get("gpu_mem_used")),
            "gpu_mem_total": _num(hw_live.get("gpu_mem_total")),
            "gpu_temp": _num(hw_live.get("gpu_temp")),
            "gpu_power": _num(hw_live.get("gpu_power")),
            "pcie_rx_mb": _num(hw_live.get("gpu_pcie_rx_mb")),
            "pcie_tx_mb": _num(hw_live.get("gpu_pcie_tx_mb")),
            "cpu": _num(hw_live.get("cpu")),
            "ram_used": _num(hw_live.get("ram_used")),
            "ram_total": _num(hw_live.get("ram_total")),
        }
        sample = {k: v for k, v in sample.items() if v is not None}
        if sample:
            self.db.record_strata_hardware(self.server_id, sample,
                                           now=self.clock.now())

    def known_le_axes(self) -> dict[str, list[str]]:
        """
        每 metric 已知的完整 le 轴（来自最近一次 /metrics?format=prometheus
        解析的**全部分桶**，含零 delta 桶）。

        用途：latency_histogram 只落 d>0 的桶，窗口聚合会丢失零桶——
        /api/strata/latency 用本轴对聚合结果补零，保证 histogram_quantile
        的桶下界正确（否则 (1, 2.5] 的样本会被当成 (0, 2.5]，P50 偏低）。

        返回 {mkey: [le_raw, ...]}（按 le 数值升序；多模型取并集）。
        从未采样成功时返回 {}。
        """
        from prometheus_parser import le_sort_key
        axes: dict[str, set] = {}
        for (mkey, _model), prev in self._histo_prev.items():
            buckets = prev.get("buckets") if isinstance(prev, dict) else None
            if buckets:
                axes.setdefault(mkey, set()).update(buckets.keys())
        return {
            mkey: sorted(les, key=le_sort_key)
            for mkey, les in axes.items()
        }

    async def _poll_v1_status(self) -> None:
        """
        /v1/status 低频轮询（5 分钟 + 重连）：uptime / concurrency /
        last_request_at（内存态；服务重启后 uptime 归零——不跨重启累加）。
        1.3.3：COLD 独立任务（_v1status_work 驱动）——卡住/失败绝不影响
        实时 activity（它只负责 uptime/并发）。
        """
        ep = self._epoch  # 1.6 项1：代际守卫
        payload, ok, _ = await self._fetch_json(
            "/v1/status", MAX_SMALL_BYTES, timeout=self._t_cold, endpoint="v1status")
        if ep != self._epoch:
            return  # 1.6 项1：请求期间服务切换——旧代 uptime 不进内存态
        if not ok or not isinstance(payload, dict):
            if self._v1status_done:
                self.endpoint_ok["v1status"] = False
            return
        self.endpoint_ok["v1status"] = True
        from strata_parser import _num
        conc = payload.get("concurrency")
        act = payload.get("activity")
        info = {
            "uptime_s": _num(payload.get("uptime_s")),
            "started": _num(payload.get("started")),
            "concurrency_serving": _num(conc.get("serving"))
            if isinstance(conc, dict) else None,
            "concurrency_requested": _num(conc.get("requested"))
            if isinstance(conc, dict) else None,
            "last_request_at": _num(act.get("last_request_at"))
            if isinstance(act, dict) else None,
        }
        # 全部为 None（结构不认识）-> 保持上一次，不覆盖
        if any(v is not None for v in info.values()):
            self._uptime_info = info
        self._v1status_done = True

    async def fetch_all_requests(self, limit: int = 60) -> tuple[list, bool]:
        """
        按需"查看更多"最近请求（spec §15）：/metrics?requests=all 一次性拉取
        （**只**在本端点被调用时发请求——不进轮询循环），30s 内存缓存防抖。
        返回 (entries, ok)；ok=False 时 entries=[]。
        """
        mono = self.clock.monotonic()
        # 1.6 项1/项3：缓存身份键含代际——A→B→A 时旧 A 的在途结果不写入
        # 新 A 的缓存（同 server_id 不同代）
        identity = (self.server_id, self.metrics_rel_path, self._epoch)
        cached = self._requests_all_cache
        if (cached is not None and cached[0] == identity
                and (mono - cached[1]) < REQUESTS_ALL_TTL):
            return cached[2], True
        payload, ok, _ = await self._fetch_json(
            f"{self.metrics_rel_path}?requests=all", MAX_METRICS_BYTES,
            timeout=self._t_warm)
        entries: list = []
        if ok and isinstance(payload, dict):
            entries = build_recent_requests(payload, limit=REQUESTS_ALL_MAX)
        if not ok:
            return [], False
        if identity != (self.server_id, self.metrics_rel_path, self._epoch):
            # 1.6 阶段一·修复2：请求期间服务切换/配置变更——旧代结果整体丢弃
            # （不写缓存也不返回给调用方：旧代 entries 不再被当前页面消费，
            # 调用方 available:false 契约一致；下一轮触发自然拉新服务数据）
            return [], False
        # 1.6 项1 场景D：身份未变才写当前缓存
        self._requests_all_cache = (identity, mono, entries)
        return entries, True

    # ---- 静态信息（props/models/health 合并） ----

    def _refresh_static(self) -> None:
        self.model_info = build_model_info(self._health, self._models, self._props)
        self._update_capabilities()

    def _note_model_loaded(self) -> None:
        """/health.loaded False->True 转换 -> strata_model_loaded 事件。"""
        loaded = bool((self._health or {}).get("loaded"))
        prev = getattr(self, "_last_loaded", None)
        if prev is not None and prev is False and loaded:
            logger.info("Strata 模型加载完成: %s", (self._health or {}).get("model"))
            self._record_event("strata_model_loaded", "info",
                               {"model": (self._health or {}).get("model")},
                               self.clock.now())
        self._last_loaded = loaded

    def _update_capabilities(self) -> None:
        self.capabilities = strata_capabilities(self.endpoint_ok, self._metrics)

    def _compute_server_state(self, metrics: dict | None, health_polled: bool) -> str:
        """
        服务状态机纯计算（§32/§33/§34），返回目标状态、无副作用。
        1.6 项3 拆分：OK 分支用它算临时状态并作为 unified_activity 输入，
        解除"activity 需要 server_state、server_state 需要 activity"的循环
        依赖（旧顺序下首轮 waiting 会让 activity 短路成 unknown）：
        - props.is_sleeping -> sleeping（props 权威；唤醒后下次 /props 刷新恢复）；
        - metrics 有效：
            - 本轮 health 刚探测且 loaded=false -> loading（模型切换中）；
            - 否则临时 busy/ready（live.busy 原始信号 OR，activity 随后精化）；
        - metrics 无效：
            - 本轮 health 可达：loaded=false -> loading；否则 monitoring_error
              （健康正常但指标坏了 = 监测异常）；
            - health 不可达（或未探测到）：本进程从未连上过 -> waiting（服务可能
              尚未启动/端口未就绪，不假装确认）；曾在线 -> unreachable。
        """
        if (self._props or {}).get("is_sleeping") is True:
            return STATE_SLEEPING
        metrics_ok = metrics is not None and isinstance(metrics.get("totals"), dict)
        if metrics_ok:
            if health_polled and self._health and not bool(self._health.get("loaded")):
                return STATE_LOADING
            return STATE_BUSY if (self.live or {}).get("busy") else STATE_READY
        elif health_polled and self._health:
            return (
                STATE_LOADING if not bool(self._health.get("loaded"))
                else STATE_MONITORING_ERROR
            )
        else:
            return (
                STATE_UNREACHABLE
                if self._last_state not in (None, STATE_WAITING)
                else STATE_WAITING
            )

    def _update_server_state(self, metrics: dict | None, health_polled: bool) -> None:
        """应用状态机结果（去重 + 转换日志/事件）；计算见 _compute_server_state。"""
        self._set_state(self._compute_server_state(metrics, health_polled))

    def _set_state(self, state: str) -> None:
        if state == self._last_state:
            return
        prev = self.server_state
        self.server_state = state
        if self._last_state is not None and state != prev:
            (logger.info if state in (STATE_READY, STATE_BUSY) else logger.warning)(
                "Strata 状态变化: %s -> %s",
                _STATE_LABELS.get(prev, prev), _STATE_LABELS.get(state, state),
            )
            self._record_event(
                "strata_state_changed",
                "info" if state in (STATE_READY, STATE_BUSY) else "warning",
                {"previous": prev, "current": state},
                self.clock.now(),
            )
        self._last_state = state

    # ---- Token 样本处理 ----

    def _namespaced_state(self) -> dict[str, float]:
        prefix = f"strata:{self.server_id}:"
        if self.db is None:
            return {}
        try:
            all_state = self.db.get_state()
        except Exception:
            return {}
        return {
            k[len(prefix):]: v
            for k, v in all_state.items()
            if k.startswith(prefix)
        }

    def _handle_metrics_sample(self, metrics: dict, now_wall: float, now_mono: float) -> dict:
        """完整处理一个 /metrics 样本（1.3.2 兼容入口：校验+落库一次完成）。

        1.3.3 分层路径：HOT 轮预校验（_hot_round）+ WARM 轮
        _persist_valid_sample 落库；本方法保留供独立/测试路径。
        """
        totals = metrics.get("totals")
        normalized = normalize_totals_sample(totals, self._namespaced_state())
        if normalized is None:
            # 约束违反/核心字段缺失：保持旧 baseline + invalid_metrics 缺口
            self._invalid_streak += 1
            self._gaps.on_invalid(now_wall, now_mono)
            snap = self._online_snapshot(metrics)
            snap["_valid"] = False
            return snap

        return self._persist_valid_sample(normalized, metrics, now_wall, now_mono)

    def _persist_valid_sample(
        self, normalized: dict, metrics: dict,
        now_wall: float, now_mono: float,
        server_id: str | None = None,
    ) -> dict:
        """1.3.3 WARM：预校验通过的样本落库（单事务）+ 缺口关闭 + 事件。

        1.6 项1：server_id 参数=样本归属身份（None=当前服务）——服务切换
        flush 场景按旧身份显式落库。
        """
        sid = server_id or self.server_id
        totals = metrics.get("totals")
        self._invalid_streak = 0
        core_reset = any(
            c in normalized["reset_metrics"] for c in _CORE_COUNTERS
        ) or normalized["epoch_changed"]

        gap_was_open = self._gaps.open_gap_was_open
        if self._gaps.open_gap_was_open:
            self._gaps.close_open_gap(self.db, now_wall, core_reset, source="strata")
        if not gap_was_open:
            self._gaps.on_sleep_gap(self.db, now_wall, now_mono, core_reset,
                                    source="strata")

        # 周期/重置事件
        now = now_wall
        if normalized["epoch_changed"] and self.db is not None:
            self._record_event(
                "strata_instance_changed", "info",
                {"since": totals.get("since"),
                 "totals_requests": totals.get("requests")},
                now,
            )
            logger.info("Strata 累计周期变化（totals.since 变化）：重建 Baseline，"
                        "本周期之前不计入 delta")
        for counter in normalized["reset_metrics"]:
            logger.warning("Strata Counter 重置: %s", counter)
            self._record_event(
                "counter_reset", "warning", "collector",
                {"provider": "strata", "metric": f"strata:{sid}:{counter}"},
                now,
            )

        # 持久化（单事务；失败 -> 保持旧 baseline，下轮重算完整 delta）
        snapshot = self._online_snapshot(metrics)
        write_blocked = (
            self.db is not None
            and self.db.health in ("corrupt", "unavailable", "incompatible")
            and self.last_db_error is None
        )
        if write_blocked:
            if not getattr(self, "_protective_logged", False):
                logger.error("数据库处于 %s 状态（protective mode）：暂停写入，只读继续",
                             self.db.health)
                self._protective_logged = True
                self._record_event("database_protective_mode", "warning", "database",
                                   {"health": self.db.health}, now)
        elif self.db is not None:
            if getattr(self, "_protective_logged", False):
                self._protective_logged = False
                logger.info("数据库恢复健康，写入继续")
            try:
                self.persist_sample(normalized, now=now, server_id=sid,
                                    requests=metrics.get("requests"))
                # 1.6 项4：落库成功才推进"最近落库时刻"（写失败不推进）
                self.last_persisted_at = now
                # 1.3.6 §28：落库成功才推进 HOT 路径的 Baseline 状态缓存
                #（DB 失败不推进——下一有效样本重算完整 delta，不重复累计）
                for _counter, _value in normalized["counters"].items():
                    self._state_cache[_counter] = _value
                if self.last_db_error is not None:
                    logger.info("数据库写入恢复（上轮失败: %r）", self.last_db_error)
                    if self.db.health == "unavailable":
                        self.db.set_health("healthy", None)
                    self._record_event("database_recovery", "info", "collector",
                                       {"previous_error": repr(self.last_db_error)}, now)
                    self.last_db_error = None
            except Exception as exc:
                self.last_db_error = exc
                logger.warning("数据库写入失败（重试后仍失败），本轮跳过落盘、保持旧 baseline: %r", exc)
                if "readonly" in str(exc).lower() and self.db.health == "healthy":
                    self.db.set_health("unavailable", f"database write failed: {exc!r}")

        self._gaps.finalize_restart_gap(self.db, now_wall, core_reset,
                                        source="application")
        self._gaps.on_valid_sample(now_wall, now_mono)
        snapshot["_valid"] = True
        return snapshot

    def _live_row_rates(self) -> tuple:
        """
        1.3.6（§10/§31）：live_samples（TPS 实时曲线数据源）的实时速率。

        Decode 期间已完成请求累计（metrics.totals）不变（spec §10 实测：
        output_tokens 恒 1427 而实时 Counter 持续增长）——只依赖窗口 delta
        会导致曲线整段空白。有活动请求时优先引擎实时速率：
        - decode：telemetry.rates.answer_tok_s -> live.tok_s（仅
          generating/active_unknown_phase/unknown 阶段）；
        - prompt：telemetry.rates.prefill_tok_s -> live.prefill_tok_s_mean
          （仅 reading 阶段；§12 报告的平均速度口径）。
        返回 (decode_rate, prompt_rate)；None = 无实时速率（调用方回退
        窗口 delta 口径）。daily_usage 仍只累计已完成 totals——不重复记账。
        """
        act = self.activity_state or {}
        if not act.get("active"):
            return None, None
        rates = self.engine_rates()
        live = self.live or {}
        state = act.get("state")
        if state == "reading":
            v = rates.get("prefill_tok_s")
            return None, v if v is not None else live.get("prefill_tok_s_mean")
        if state in ("generating", "active_unknown_phase", "unknown"):
            v = rates.get("answer_tok_s")
            return (v if v is not None else live.get("tok_s")), None
        return None, None

    def persist_sample(self, normalized: dict, now: float | None = None,
                       server_id: str | None = None,
                       requests: list | None = None) -> dict:
        """
        单事务落库（db.apply_sample + 来源级 daily_usage_by_source）：
        state（namespaced baseline）+ daily（统一口径）+ live + by_source。

        1.6 项1：server_id=归属身份（None=当前服务）——服务切换 flush 场景
        按旧身份落库（baseline 键/daily_usage source/by_source 均随之）。
        """
        now = self.clock.now() if now is None else now
        sid = server_id or self.server_id
        daily = local_date(now)
        deltas = normalized["deltas"]
        # §12-R2 ①：请求级入账能力开关——requests 键存在（list，含 []）即开启；
        # None（llama/旧 fixture 无 requests 键）→ delta 路径（向后兼容）。
        _capability = requests is not None

        # state：int 存 token 计数，float 存秒/epoch
        state_values: dict[str, float | int] = {}
        for counter, value in normalized["counters"].items():
            if counter == "totals.since" or counter.endswith("_ms"):
                state_values[counter_state_key(sid, counter)] = float(value)
            else:
                state_values[counter_state_key(sid, counter)] = int(value)

        new_prompt = deltas.get("new_prompt")
        reused = deltas.get("reused")
        output = deltas.get("output")
        prompt_seconds = deltas.get("prompt_seconds")
        decode_seconds = deltas.get("decode_seconds")
        drafts = deltas.get("drafts_offered")
        accepted = deltas.get("drafts_accepted")

        # §12 复核轮一：双向待匹配账本（strata_recon_pending，v12 迁移）。
        # 正 new_prompt=借方（登记原始输入时间桶+live 行 id，净额入账）；负
        # new_prompt=FIFO 消费借方→修正落回原始桶（daily/by_source/live 原行），
        # 无借方可配→贷方挂起等输入；超额→unattributed state（统计不完整标记）。
        # 本轮入账=净额（负轮恒 0）——visible 桶恒 >=0；epoch 变化→该来源挂起额
        # 冲入 unattributed 并清空；随 apply_sample 单事务（回滚安全）；服务
        # 切换按 (provider, server_id) 隔离。守恒：Σdaily.prompt == Σ原始
        # new_prompt + Σunattributed − Σ挂起贷方
        # （tests/test_strata_recon_ledger.py 钉扎）。
        _net_prompt = int(new_prompt) if new_prompt is not None else 0
        _recon: dict | None = None
        if self.db is not None:
            _provider = "strata"
            _pending = self.db.get_recon_pending(_provider, sid, now=now)
            _consume: list = []
            _corrections: list = []
            _append: list = []
            _unattr_delta = 0.0
            _settle_unattr = 0.0   # §1.6.1 问题1：未匹配修正额 → unattr 结算
            _epoch_flush = bool(normalized.get("epoch_changed"))
            if _epoch_flush:
                # §12-R2 ①：新累计周期 → 静默结算：旧挂起由 flush_source 清空
                # （不再冲入 unattributed——请求级入账下日期行由请求承接，
                # epoch 边界不产生孤儿偏差）
                pass
            elif new_prompt is not None and new_prompt > 0:
                _remaining = float(new_prompt)
                for _r in _pending:              # FIFO 消费贷方（缓存修正先到）
                    if _remaining <= 1e-9 or _r["amount"] >= 0:
                        continue
                    _take = min(-float(_r["amount"]), _remaining)
                    _consume.append((_r["id"], float(_r["amount"]) + _take))
                    _remaining -= _take
                _net_prompt = int(_remaining)
                if _net_prompt > 0:
                    _append.append({
                        "amount": float(_net_prompt),
                        "bucket_date": daily,
                        "bucket_hour": time.localtime(now).tm_hour,
                        "provider": _provider,
                        "server_id": sid,
                    })
            elif new_prompt is not None and new_prompt < 0:
                _remaining = -float(new_prompt)
                for _r in _pending:              # FIFO 消费借方（修正落原始桶）
                    if _remaining <= 1e-9 or _r["amount"] <= 0:
                        continue
                    _take = min(float(_r["amount"]), _remaining)
                    _corrections.append((
                        _r["bucket_date"], _r["live_row_id"],
                        _provider, sid, _take, _r.get("bucket_hour")))
                    # ^ §12-R5：附 bucket_hour——_apply_recon 修正同步冲减
                    #   unattr[(epoch,date,hour,prompt)]（维持 daily=ΣR+unattr）
                    _consume.append((_r["id"], float(_r["amount"]) - _take))
                    _remaining -= _take
                _net_prompt = 0                  # 负轮本轮入账恒 0
                if _remaining > 1e-9:
                    # §1.6.1 问题1：未匹配修正（热借方经 300s 结算窗口过期或不足）
                    # ——300s 窗口只是热账本性能优化、不是结算时限。交 _apply_recon
                    # 按持久 unattr 余额（state 表，不随惰性清理退出）结算，修正仍落回
                    # 原始采集桶；unattr 也不足才挂起贷方（守恒：Σdaily = ΣS + Σunattr
                    # − Σ挂起贷方）。
                    _settle_unattr = _remaining
            if (_consume or _corrections or _append or _epoch_flush
                    or _settle_unattr > 1e-9):
                _recon = {}
                # §1.6.1：修正一律落回原始借方桶的 daily+by_source+unattr
                # （corrections_daily=True），与 daily_increments 净额锚配套——
                # 负轮锚净额 0，修正额只扣一次；归属回拨同步消费借方
                # （db._book_requests），账本与 unattr 保持同步，后续修正不再
                # FIFO 错配归属已消费的陈旧借方（复现一：第一天被错扣 3072）。
                _recon["corrections_daily"] = True
                # §12-R5：corrections_daily 时账本修正须同步冲减 unattr——否则
                # 负轮 daily 被冲减而 unattr 不冲，daily=ΣR+unattr 不变量破，
                # hourly（读 unattr）与 daily 不一致（test_prompt_first_without_key
                # hourly 7680 vs daily 4608 根因）
                _recon["epoch"] = normalized["counters"].get("totals.since")
                if _consume:
                    _recon["consume"] = _consume
                if _corrections:
                    _recon["corrections"] = _corrections
                if _append:
                    _recon["append"] = _append
                if _epoch_flush:
                    _recon["flush_source"] = (_provider, sid)
                if _settle_unattr > 1e-9:
                    # §1.6.1 问题1：未匹配修正 → _apply_recon 按 unattr 结算
                    _recon["settle_unattr"] = {
                        "amount": _settle_unattr,
                        "provider": _provider,
                        "server_id": sid,
                        "epoch": normalized["counters"].get("totals.since"),
                    }
            if _unattr_delta > 0:
                _ukey = f"strata:recon:unattributed:{sid}"
                _cur_u = self.db.get_state().get(_ukey, 0.0)
                state_values[_ukey] = float(_cur_u) + _unattr_delta

        # 1.3.6（§10）：TPS 曲线数据源——有活动请求时用引擎实时速率
        #（completed totals 窗口 delta 在 Decode 期间恒 0）；无实时速率
        # 回退窗口 delta 口径。仅影响 live_samples；daily_usage 不变。
        _rt_decode, _rt_prompt = self._live_row_rates()

        # 1.3.6（§8/§24）：处理中/等待请求数首选 Telemetry work 计数
        #（新版 /metrics live 可能缺少 running/waiting——不得补 0 误判）
        # 1.6 阶段六：提取 _request_counts()，与 _online_snapshot 共用同一
        # 口径（此前快照只读 live running/waiting，与采样路径分叉，导致
        # /api/runtime、/api/overview 与性能页 KPI 在生成期间读到过期的 0）。
        _processing, _deferred = self._request_counts()

        # §12-R2 ④：prompt_tps 来源标记（engine=引擎实时速率 / delta=窗口 delta
        # 派生）——会计修正只重算 delta 派生行（db._apply_recon）。
        _prompt_tps_val = (_rt_prompt if _rt_prompt is not None
                           else (tps(_net_prompt, prompt_seconds)
                                 if _net_prompt > 0 else None))
        _prompt_tps_source = ("engine" if _rt_prompt is not None
                              else ("delta" if _prompt_tps_val is not None
                                    else None))

        live_row = {
            "timestamp": int(now),
            "prompt_delta": _net_prompt if new_prompt is not None else None,
            "cached_delta": int(reused) if reused is not None else None,
            "output_delta": int(output) if output is not None else None,
            # 1.3.6：实时速率优先（引擎报告口径）；回退窗口 delta
            #（服务端计时口径，与 llama.cpp 的 prompt_tps/decode_tps 同义）
            # §12 复核轮二：会计修正（净额<=0）不是本轮速度 → None（图表按缺口）
            "prompt_tps": _prompt_tps_val,
            "prompt_tps_source": _prompt_tps_source,
            "decode_tps": (_rt_decode if _rt_decode is not None
                           else tps(output, decode_seconds)),
            "requests_processing": _processing,
            "requests_deferred": _deferred,
            # A3（1.5.0 阶段四）：三字段 Strata 口径显性化（详见
            # docs/METRICS_DEFINITIONS.md §11.10）：context_max 为静态窗口
            # 上限（运行时占用见 /api/realtime current_context）；
            # kv_cache_usage_ratio Strata 无来源恒 NULL（UI 存在才显示）；
            # busy_slots = 活跃请求数（无 per-slot 来源，1 请求 1 槽口径）。
            "context_max": (self.model_info or {}).get("context_window"),
            "mtp_accept_rate": mtp_accept_rate(accepted, drafts),
            "kv_cache_usage_ratio": None,
            "busy_slots": _processing,
            "prompt_seconds": prompt_seconds,
            "predicted_seconds": decode_seconds,
        }

        daily_increments = {
            # 每日累加：new_prompt 原始累加（含负修正）——§12-③ 跨轮计数对账：
            # 字段分批更新（输入先/缓存先）时 Δprompt−Δreused 出现负值，旧版
            # max(0,·) 丢弃修正 → 重复累计（场景 B：prompt 4096+cached 3072+
            # output 512 → 逻辑 7680，应 4608）。原始累加后 telescoping 成立：
            # Σ(Δprompt−Δreused)=Δprompt_total−Δreused_total，同起点终点在
            # 上报顺序/采集频率不同下终态一致（1024/3072/512，
            # tests/test_strata_token_reconciliation.py 钉扎）。cached/output
            # 保留 0 下限（epoch 内计数器单调，仅安全网）。
            # §12-R3：delta 为完整性锚——始终入账。§1.6.1：daily 统一用纸页账本
            # FIFO 净额（_net_prompt）——负轮净额归 0，修正经 _apply_recon 落回
            # 原始借方桶（daily+unattr 同步冲减）。原始 new_prompt 锚定采集日会
            # 跨整点/午夜错位：负桶落采集小时/日，而 _avail/回拨/hourly 均忽略
            # 负余额（场景 A hourly 7680≠daily 4608、B 次日 −3072、C 首日 −2048）。
            # telescoping 不变：Σ净额−Σ修正 = Σ(Δprompt−Δreused)，终态与上报
            # 顺序/采集频率无关。
            "prompt_tokens": int(_net_prompt),
            "cached_tokens": int(max(0, reused or 0)),
            "output_tokens": int(max(0, output or 0)),
            "draft_tokens": int(max(0, drafts or 0)),
            "accepted_tokens": int(max(0, accepted or 0)),
            "prompt_seconds": prompt_seconds or 0.0,
            "predicted_seconds": decode_seconds or 0.0,
            "draft_sequences": 0,
        }

        self.db.apply_sample(
            state_values,
            live_row,
            daily,
            daily_increments,
            now=now,
            source=("strata", sid),
            recon=_recon,
            # §12-R2 ①：请求级入账（requests=None → 能力关，走 delta 路径）
            request_records=requests,
            epoch=normalized["counters"].get("totals.since"),
            # §12-R4 ②：基线轮豁免 pending 门（requests 为既有完成请求）
            is_baseline=normalized.get("is_baseline", False),
        )
        return {"deltas": deltas, "daily_date": daily}

    # ---- 快照 ----

    def _offline_snapshot(self) -> dict:
        return {
            "online": False,
            "provider": self.provider_id,
            "requests_processing": None,
            "requests_deferred": None,
            "context_max": (self.model_info or {}).get("context_window"),
            "strata": self._strata_block(),
        }

    def _request_counts(self) -> tuple:
        """1.6 阶段六：处理中/等待请求数统一来源——首选 Telemetry work
        计数（新版 /metrics live 可能缺少 running/waiting——不得补 0 误判），
        回退 live running/waiting。live_row 与 _online_snapshot 共用，保证
        /api/runtime、/api/overview 与 live_samples 三口径一致。

        v1.7.0 ④：回退路径尊重 parser 存在性标志（has_running/has_waiting）
        ——字段未上报且 Telemetry 不可用/过期 → None（未知），不得补 0 把
        "不知道"伪装成"真 0"；无标志的原始 dict（旧路径/测试直赋）按
        键存在性判定，行为与旧版完全一致。"""
        tele_fresh = (
            self._telemetry_received_mono is not None
            and (self.clock.monotonic() - self._telemetry_received_mono)
            <= TELEMETRY_FRESH_TTL
        )
        work = ((self._telemetry or {}).get("work") or {}) if tele_fresh else {}
        live = self.live or {}
        processing = work.get("active") if tele_fresh else None
        if processing is None:
            # v1.7.0 ④：has_* 标志优先；无标志 dict 回退键存在性（兼容旧行为）
            _has_run = live.get("has_running", live.get("running") is not None)
            processing = live.get("running") if _has_run else None
        deferred = work.get("queued") if tele_fresh else None
        if deferred is None:
            _has_wait = live.get("has_waiting", live.get("waiting") is not None)
            deferred = live.get("waiting") if _has_wait else None
        return processing, deferred

    def _online_snapshot(self, metrics: dict) -> dict:
        _processing, _deferred = self._request_counts()
        return {
            "online": True,
            "provider": self.provider_id,
            "requests_processing": _processing,
            "requests_deferred": _deferred,
            "context_max": (self.model_info or {}).get("context_window"),
            "strata": self._strata_block(),
        }

    def telemetry_public(self) -> dict | None:
        """
        1.3.6：Native Telemetry 规范化视图对外暴露（/api/strata/live）。

        仅新鲜时返回（monotonic 接收 age <= TELEMETRY_FRESH_TTL）；
        过期/从未成功 = None（调用方显示陈旧/不可用，绝不冒充新鲜）。
        """
        if self._telemetry_received_mono is None:
            return None
        if (self.clock.monotonic() - self._telemetry_received_mono) > TELEMETRY_FRESH_TTL:
            return None
        return self._telemetry

    def engine_rates(self) -> dict:
        """
        1.3.6（§9/§24）：当前引擎速率（telemetry.rates 白名单视图）。

        仅 Telemetry 新鲜时返回；过期/从未成功 = {}（调用方回退
        metrics.live 速率，绝不把陈旧值当实时值）。
        """
        if self._telemetry_received_mono is None:
            return {}
        if (self.clock.monotonic() - self._telemetry_received_mono) > TELEMETRY_FRESH_TTL:
            return {}
        return ((self._telemetry or {}).get("rates")) or {}

    def _strata_block(self) -> dict:
        """Strata 专属状态块（/api/status.strata / 快照内复用）。"""
        live = self.live or {}
        # 1.3.6（§24/§9）：Telemetry 原生速率 + Counter 差分 TPS（仅新鲜时输出）
        tele = {}
        if (self._telemetry_received_mono is not None
                and (self.clock.monotonic() - self._telemetry_received_mono)
                <= TELEMETRY_FRESH_TTL):
            tele = self._telemetry or {}
        rates = tele.get("rates") or {}
        return {
            "state": self.server_state,
            "state_label": strata_state_label(self.server_state),
            "phase": live.get("phase"),
            "busy": live.get("busy"),
            "running": live.get("running"),
            "waiting": live.get("waiting"),
            # v1.7.0 ④：存在性标志透传——running/waiting 未上报时前端应显
            # "—"（未知）而非假 0；标志本身恒随 parser 输出（True/False）。
            "has_running": live.get("has_running"),
            "has_waiting": live.get("has_waiting"),
            "queued": live.get("queued"),
            "outside_slots": live.get("outside_slots"),
            "tok_s": live.get("tok_s"),
            "tok_s_mean": live.get("tok_s_mean"),
            "prefill_tok_s_mean": live.get("prefill_tok_s_mean"),
            # 1.3.6 新增（严格 0-vs-null；缺失=None）
            "engine_decode_tps": rates.get("answer_tok_s"),
            "engine_decode_window_s": rates.get("answer_window_s"),
            "prefill_telemetry_tps": rates.get("prefill_tok_s"),
            "aggregate_output_tps": self.aggregate_output_tps,
            "reused": live.get("reused"),
            "prompt_read": live.get("prompt_read"),
            "prompt_total": live.get("prompt_total"),
            "prompt_tokens": live.get("prompt_tokens"),
            "generated": live.get("generated"),
            "max_tokens": live.get("max_tokens"),
            "elapsed_s": live.get("elapsed_s"),
            "slots_count": (self._props or {}).get("total_slots")
            or len((self._slots or [])),
            "model": (self.model_info or {}).get("model"),
            "model_loaded": (self.model_info or {}).get("model_loaded"),
            "version": ((self.model_info or {}).get("build_info")
                        or (self.engine_info or {}).get("version")),
            "context_window": (self.model_info or {}).get("context_window"),
            "images_supported": (self.model_info or {}).get("vision_supported"),
        }

    def _record_event(self, event_type: str, severity: str, source: str = "strata",
                      details: dict | None = None, now: float | None = None) -> None:
        if self.db is None:
            return
        # 兼容两种调用序：
        #   4 参 (type, sev, details, now) —— source 位置是 dict，now 落在 details 位
        #   5 参 (type, sev, source, details, now)
        if isinstance(source, dict):
            now, details = details, source
            source = "strata"
        if now is None:
            now = self.clock.now()
        try:
            self.db.record_event(event_type, severity, source, details or {}, now=now)
        except Exception as exc:
            logger.warning("写入事件 %s 失败: %r", event_type, exc)

    async def run(self, out=None) -> None:
        """常驻采集（1.3.3：start() 分层多任务；独立进程模式，与 MetricsCollector.run 同契约）。

        默认参数不能写成 `out=sys.stdout.write`——默认值在类定义（import）时求值，
        而 PyInstaller --windowed 下 sys.stdout 是 None（与 collector.py 同注意）。
        out 每 HOT 轮（1s）收到一份 JSON 快照文本（独立模式调试输出）。
        """
        if out is None:
            out = sys.stdout.write if sys.stdout is not None else (lambda *_a, **_k: None)

        def _emit(snap: dict) -> None:
            out(json.dumps(
                {k: v for k, v in snap.items() if not k.startswith("_")},
                ensure_ascii=False, indent=2) + "\n")

        # 首轮完整采集（与 1.3.3 前一致：辅助端点 + metrics + 落库）
        try:
            snapshot = await self.collect_once()
        except Exception as exc:
            snapshot = self._offline_snapshot()
            snapshot["error"] = repr(exc)
        try:
            _emit(snapshot)
        except Exception as exc:
            logger.exception("Strata 采集首轮输出异常（已记录，后续 HOT 轮继续）: %r", exc)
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
