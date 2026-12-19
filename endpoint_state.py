"""
endpoint_state.py — 单端点健康状态 / 错误分类 / 能力缓存（1.3.3 故障隔离）

背景（1.3.3 §16-§18）：一个推理服务有多个端点（/metrics /status /slots
/health /props /v1/models /models /v1/status prometheus …），任何一个的
timeout / 5xx / 4xx / 坏 JSON 都**只能局部化**——不能让整个监控停摆，
更不能把"该端点暂时不可用"误报成"没有推理活动"。

每个端点独立维护：
    {available, last_success, last_attempt, age_ms,
     consecutive_failures, last_error}

错误分类（§17；1.6 项7 细分）：
    404 / 501            -> unsupported（端点不存在/版本不支持）
    401                  -> authentication_error
    429                  -> rate_limited
    500 / 502 / 503      -> temporarily_unavailable
    连接超时             -> connect_timeout
    读取超时             -> read_timeout
    写超时               -> write_timeout
    连接池超时           -> pool_timeout
    其它超时             -> timeout
    连接拒绝 / 网络错误  -> unreachable
    JSON parse 失败      -> invalid_response

能力缓存（§18）：unsupported / authentication_error / rate_limited 是
**明确结果**——HOT 路径不能每秒重复请求（1s 狂刷），恢复检测按
CAPABILITY_RETRY_SECONDS（15s）节流；temporarily_unavailable / timeout /
unreachable 是瞬时故障，保持正常节奏快速恢复（1s 1s 1s）。

本模块是纯内存状态（无 I/O），采集器在每次端点尝试后调用
record_success / record_failure，API 层读取 to_dict() 组装 diagnostics。
"""

from __future__ import annotations

# ---- 错误分类常量（§17） ----
ERR_UNSUPPORTED = "unsupported"
ERR_AUTH = "authentication_error"
ERR_RATE_LIMITED = "rate_limited"
ERR_TEMP = "temporarily_unavailable"
ERR_TIMEOUT = "timeout"
# 1.6 项7：超时按阶段细分（仅用于诊断展示；重试语义与 timeout 一致——
# 都是瞬时故障，按正常节奏快速恢复，不进能力节流）
ERR_CONNECT_TIMEOUT = "connect_timeout"
ERR_READ_TIMEOUT = "read_timeout"
ERR_WRITE_TIMEOUT = "write_timeout"
ERR_POOL_TIMEOUT = "pool_timeout"
ERR_UNREACHABLE = "unreachable"
ERR_INVALID = "invalid_response"

# 能力型错误：明确结果，重试按恢复间隔节流（不每秒狂刷）
CAPABILITY_ERRORS = (ERR_UNSUPPORTED, ERR_AUTH, ERR_RATE_LIMITED)
# 能力错误的恢复检测间隔（§18：10~30s）
CAPABILITY_RETRY_SECONDS = 15.0

# HTTP 状态码 -> 分类
_STATUS_MAP = {
    401: ERR_AUTH,
    404: ERR_UNSUPPORTED,
    429: ERR_RATE_LIMITED,
    501: ERR_UNSUPPORTED,
}
# 5xx（408 请求超时按 timeout）
_TEMP_CODES = frozenset({500, 502, 503, 504})


def classify_http_status(status_code: int | None) -> str:
    """HTTP 状态码 -> 错误分类（2xx 不应调用；200 也容错返回 ''）。"""
    if status_code is None:
        return ERR_UNREACHABLE
    if 200 <= status_code < 300:
        return ""
    if status_code in _STATUS_MAP:
        return _STATUS_MAP[status_code]
    if status_code == 408:
        return ERR_TIMEOUT
    if status_code in _TEMP_CODES:
        return ERR_TEMP
    # 其它 4xx/5xx：服务可达但异常（保守按暂时不可用）
    return ERR_TEMP


def classify_exception(exc: BaseException) -> str:
    """异常 -> 错误分类（httpx 优先；未知异常按暂时不可用）。

    1.6 项7：超时按阶段细分——connect/read/write/pool_timeout 各自归类，
    其它超时仍归 timeout；连接拒绝等网络层错误仍归 unreachable。
    细分仅用于诊断展示（重试语义与 timeout 一致：瞬时故障按正常节奏
    恢复，不进能力节流）。
    """
    name = type(exc).__name__
    if name == "ConnectTimeout":
        return ERR_CONNECT_TIMEOUT
    if name == "ReadTimeout":
        return ERR_READ_TIMEOUT
    if name == "WriteTimeout":
        return ERR_WRITE_TIMEOUT
    if name == "PoolTimeout":
        return ERR_POOL_TIMEOUT
    if name in ("TimeoutException", "HTTPTimeout"):
        return ERR_TIMEOUT
    if name in ("ConnectError", "NetworkError", "RemoteProtocolError"):
        return ERR_UNREACHABLE
    try:
        import httpx
        # 子类优先：Connect/Read/Write/PoolTimeout 都是 TimeoutException
        # 的子类，必须先于父类判定
        if isinstance(exc, httpx.ConnectTimeout):
            return ERR_CONNECT_TIMEOUT
        if isinstance(exc, httpx.ReadTimeout):
            return ERR_READ_TIMEOUT
        if isinstance(exc, httpx.WriteTimeout):
            return ERR_WRITE_TIMEOUT
        if isinstance(exc, httpx.PoolTimeout):
            return ERR_POOL_TIMEOUT
        if isinstance(exc, httpx.TimeoutException):
            return ERR_TIMEOUT
        if isinstance(exc, httpx.ConnectError):
            return ERR_UNREACHABLE
    except Exception:
        pass
    return ERR_TEMP


class EndpointState:
    """
    单个端点的健康状态（内存态；线程/协程安全由单事件循环保证）。

    - record_success(now_wall, now_mono)：成功一次（清零失败计数）；
    - record_failure(now_wall, now_mono, error)：失败一次（计数+1，分类）；
    - should_poll(now_mono)：能力型错误期间按恢复间隔节流（True=本轮应请求）；
    - to_dict(now_wall)：API diagnostics 形态（age_ms 毫秒，null=从未成功）。

    1.3.6（spec §33 采集诊断）扩展字段：
    - success_count / failure_count：累计成功/失败次数；
    - last_duration_ms：最近一次响应耗时（毫秒）；
    - http_status：最近一次 HTTP 状态码（成功 200；失败时记录实际码）；
    - skipped_polls：因节流（能力错误恢复间隔）跳过的轮询次数；
    - actual_interval_s：实际轮询间隔（相邻两次尝试的 monotonic 差）。
    """

    __slots__ = (
        "name", "available", "last_success", "last_attempt",
        "last_attempt_mono", "consecutive_failures", "last_error",
        "success_count", "failure_count", "last_duration_ms",
        "http_status", "skipped_polls", "actual_interval_s",
        "probe_interval_s", "effective_timeout_s",
        "_prev_attempt_mono",
    )

    def __init__(self, name: str) -> None:
        self.name = name
        self.available = False            # 最近一次尝试是否成功
        self.last_success: float | None = None   # wall（Unix 秒）
        self.last_attempt: float | None = None   # wall
        self.last_attempt_mono: float | None = None
        self.consecutive_failures = 0
        self.last_error: str | None = None
        # ---- 1.3.6 采集诊断（spec §33） ----
        self.success_count = 0
        self.failure_count = 0
        self.last_duration_ms: float | None = None
        self.http_status: int | None = None
        self.skipped_polls = 0
        self.actual_interval_s: float | None = None
        # 1.6 项2 诊断：探测间隔（调度层注入）与生效超时（fetch 层注入）
        self.probe_interval_s: float | None = None
        self.effective_timeout_s: float | None = None
        self._prev_attempt_mono: float | None = None

    def record_success(self, now_wall: float, now_mono: float,
                       duration_ms: float | None = None,
                       http_status: int | None = 200) -> None:
        self._note_attempt(now_mono)
        self.available = True
        self.last_success = now_wall
        self.last_attempt = now_wall
        self.last_attempt_mono = now_mono
        self.consecutive_failures = 0
        self.last_error = None
        self.success_count += 1
        if duration_ms is not None:
            self.last_duration_ms = duration_ms
        if http_status is not None:
            self.http_status = http_status

    def record_failure(self, now_wall: float, now_mono: float,
                       error: str, duration_ms: float | None = None,
                       http_status: int | None = None) -> None:
        self._note_attempt(now_mono)
        was_available = self.available
        self.available = False
        self.last_attempt = now_wall
        self.last_attempt_mono = now_mono
        self.consecutive_failures += 1
        self.last_error = error
        self.failure_count += 1
        if duration_ms is not None:
            self.last_duration_ms = duration_ms
        if http_status is not None:
            self.http_status = http_status
        if was_available:
            # OK -> ERROR 状态转换：调用方（采集器）负责记日志（本模块不持有 logger）
            pass

    def _note_attempt(self, now_mono: float) -> None:
        """记录一次实际尝试（实际轮询间隔 = 相邻尝试 monotonic 差）。"""
        if self._prev_attempt_mono is not None:
            self.actual_interval_s = max(
                0.0, now_mono - self._prev_attempt_mono)
        self._prev_attempt_mono = now_mono

    def record_skip(self) -> None:
        """本轮因节流跳过请求（skipped_polls 计数——诊断"采样是否被跳过"）。"""
        self.skipped_polls += 1

    def error_changed(self, prev_error: str | None) -> bool:
        """错误分类是否发生变化（日志去重用）。"""
        return prev_error != self.last_error

    def should_poll(self, now_mono: float) -> bool:
        """
        能力缓存（§18）：明确能力错误（unsupported/auth/rate_limited）期间
        按 CAPABILITY_RETRY_SECONDS 节流——避免 HOT 路径每秒重复请求
        一个已知 404 的端点；其它状态（含从未探测）保持正常节奏。
        """
        if self.last_error not in CAPABILITY_ERRORS:
            return True
        if self.last_attempt_mono is None:
            return True
        return (now_mono - self.last_attempt_mono) >= CAPABILITY_RETRY_SECONDS

    def next_probe_at(self) -> float | None:
        """下一次探测时刻（wall 秒，估算值；None = 每轮都探测/尚无尝试）。

        1.6 项2 诊断：能力型错误按 CAPABILITY_RETRY_SECONDS 节流；其它端点
        按 probe_interval_s 每轮探测（实际还受调度层 single-flight/任务
        排队影响，故此值为估算）。
        """
        if self.last_attempt is None:
            return None
        if (self.consecutive_failures > 0
                and self.last_error in CAPABILITY_ERRORS):
            return round(self.last_attempt + CAPABILITY_RETRY_SECONDS, 3)
        if self.probe_interval_s:
            return round(self.last_attempt + self.probe_interval_s, 3)
        return None

    def age_ms(self, now_wall: float) -> int | None:
        """距最近一次成功的毫秒数（从未成功 -> None）。"""
        if self.last_success is None:
            return None
        return int(max(0.0, (now_wall - self.last_success) * 1000))

    def reset_health(self) -> None:
        """重置全部健康史（1.6 项1：服务切换时调用——旧服务的失败史/节流
        不得影响新服务）。name 与 probe_interval_s 是调度层属性保留；
        effective_timeout_s 随 fetch 层注入清空。"""
        self.available = False
        self.last_success = None
        self.last_attempt = None
        self.last_attempt_mono = None
        self.consecutive_failures = 0
        self.last_error = None
        self.success_count = 0
        self.failure_count = 0
        self.last_duration_ms = None
        self.http_status = None
        self.skipped_polls = 0
        self.actual_interval_s = None
        self._prev_attempt_mono = None
        self.effective_timeout_s = None

    def to_dict(self, now_wall: float) -> dict:
        """API diagnostics 形态（1.3.3 §16/§31；1.3.6 §33 扩展）。"""
        return {
            "available": self.available,
            "last_success": self.last_success,
            "last_attempt": self.last_attempt,
            "age_ms": self.age_ms(now_wall),
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            # 1.3.6 采集诊断（spec §33）
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "last_duration_ms": (
                round(self.last_duration_ms, 1)
                if self.last_duration_ms is not None else None),
            "http_status": self.http_status,
            "skipped_polls": self.skipped_polls,
            "actual_interval_s": (
                round(self.actual_interval_s, 3)
                if self.actual_interval_s is not None else None),
            # 1.6 项2 诊断：下一次探测时刻（估算）与生效超时
            "next_probe_at": self.next_probe_at(),
            "effective_timeout_s": self.effective_timeout_s,
        }


class EndpointRegistry:
    """
    采集器的端点状态集合（dict 语义 + 统一 diagnostics 导出）。

    get(name) 自动创建；diagnostics(now_wall) 导出全部端点。
    """

    def __init__(self) -> None:
        self._states: dict[str, EndpointState] = {}

    def get(self, name: str) -> EndpointState:
        st = self._states.get(name)
        if st is None:
            st = EndpointState(name)
            self._states[name] = st
        return st

    def __contains__(self, name: str) -> bool:
        return name in self._states

    def names(self) -> list[str]:
        return list(self._states.keys())

    def diagnostics(self, now_wall: float) -> dict[str, dict]:
        return {name: st.to_dict(now_wall)
                for name, st in self._states.items()}

    def reset(self) -> None:
        """重置全部端点的健康史（1.6 项1：服务切换全量隔离）。"""
        for st in self._states.values():
            st.reset_health()
