"""
strata_telemetry.py — Strata Native Telemetry（/v1/telemetry）解析与统一状态判定（1.3.6）

背景（1.3.6 spec §5-§9/§16/§23-§27）：
Strata 0.1.77 提供 GET /v1/telemetry（Schema Version 1）——服务活动、实例
身份、请求关联、原生速率（rates.answer_tok_s / prefill_tok_s）、服务整体
输出 Counter（rates.output_tokens_server_counter）、活动事件流（activity）、
每卡传感器（devices[]）与选中设备（topology.selected_devices）。

单卡推理环境的真实形态（spec §6，实测 2026-12-08）：
    work.active = 1 但 work.slots = []、occupied_slots = null、
    requests[0].state = "admitted"、generated = null——模型实际正在 Decode。
因此 Telemetry 不能单独作为活动判定：
    - Telemetry 负责服务活动、实例身份、请求关联和原生速率；
    - Metrics 负责具体推理阶段、Token 进度、完整统计；
    - Status 负责必要的辅助验证；Slots 负责补充 Slot 信息。
本模块提供**唯一**的统一 activity 判定（unified_activity），Parser /
Collector / Overview / Performance 全部使用它，禁止各自实现 busy 判断。

隐私边界：与 strata_parser 相同——只保留白名单数值/状态字段，任何文本类
字段（tail / tool / 正文）绝不进入。

纯函数 + 内存态跟踪器，无 I/O。
"""

from __future__ import annotations

import json
import math
from typing import Any

__all__ = [
    "TELEMETRY_SCHEMA_VERSION",
    "MAX_TELEMETRY_BYTES",
    "ACTIVITY_STATES",
    "parse_telemetry_json",
    "build_telemetry_view",
    "OutputCounterTracker",
    "LifecycleTracker",
    "RequestEventTracker",
    "unified_activity",
]

# 官方 Schema 版本（1.3.6 时点为 1；不兼容版本明确报告，不猜测结构）
TELEMETRY_SCHEMA_VERSION = 1

# 官方响应上限（spec §29：建议 2 MiB——流式/有界读取，不先下载再检查）
MAX_TELEMETRY_BYTES = 2 * 1024 * 1024

# 统一活动状态（spec §8；服务生命周期与请求活动分别表达，不互相覆盖）
ACTIVITY_STATES = (
    "unknown",               # 信号缺失/冲突/过期——绝不显示为空闲
    "unloaded",              # 服务在线但模型未加载
    "loading",               # 模型加载中
    "idle",                  # 新鲜明确的空闲数据确认
    "queued",                # 有排队请求（等待准入）
    "reading",               # Prompt 处理中
    "generating",            # 生成中（Decode）
    "active_unknown_phase",  # 有活动请求但阶段未知
    "draining",              # 服务排空/关闭中
)

# 活动事件白名单（spec §16；outcome 仅 finished 事件携带）
_EVENT_WHITELIST = ("seq", "at", "request_id", "event", "outcome")
# 活动事件类型（官方 server 保留 128 条、每次返回最新 32 条；未知事件安全保留）
_KNOWN_EVENTS = frozenset({"queued", "admitted", "first_token", "finished",
                           "cancelled", "errored", "rejected", "timeout"})

# ---- 白名单（递归、严格；缺失字段 = 不存在，绝不补 0） ----

_INSTANCE_ALLOWED = {"boot_time", "server", "id", "state"}
_MODEL_ALLOWED = {"id", "loaded", "context"}
_WORK_SCALAR_ALLOWED = {
    "slots_requested", "slots_effective", "active", "occupied_slots",
    "queued", "waiting", "outside_slots", "requests_omitted",
    "max_queue", "admission_limit", "admission_reserved",
    "admission_rejected", "oldest_queue_s", "queue_timeout_s",
    "queue_timeouts", "client_disconnect_cancels",
    # 批处理/流水线遥测（spec §21；单请求模式下均为 null——可选字段解析，
    # 默认不显示空白大卡片，由 UI 层决定）
    "effective_rows_window", "batch_active_rows_window",
    "batch_sample_windows", "batch_sample_rows", "batch_sample_active_rows",
    "batch_sample_span_s", "batch_sample_age_s",
    "stage_sample_span_s", "stage_sample_age_s",
}
_TELEMETRY_REQUEST_ALLOWED = {
    "id", "state", "queued_at", "admitted_at", "prompt_tokens",
    "first_engine_token_s", "slot", "group", "replica",
    "generated", "prompt_read",
}
_RATES_ALLOWED = {
    "answer_tok_s", "answer_window_s", "prefill_tok_s",
    "output_tokens_server_counter",
}
_TOPOLOGY_ALLOWED = {"mode", "selected_devices", "resolved", "source"}
_DEVICE_ALLOWED = {
    "index", "name", "mem_used", "mem_total", "util", "temp",
    "power", "power_limit", "pcie_gen", "pcie_gen_max",
    "pcie_width", "pcie_width_max",
}
_RAM_ALLOWED = {"used", "total"}
_TOTALS_ALLOWED = {"since", "requests", "prompt_tokens", "output_tokens"}
# recent[]（已完成请求摘要）白名单（spec §17 字段；纯数值/短标识——
# projection 等语义不明字段与任何潜在文本字段绝不透传，§5/§14 隐私边界）
_RECENT_ALLOWED = {
    "id", "time", "duration_s", "finish", "gen", "prompt_tokens", "reused",
    "output_tokens", "first_engine_token_s", "prompt_total", "prompt_read",
    "reasoning_recoveries", "reasoning_repeat_coverage", "engine_generated",
    "prompt_ms", "decode_ms", "decode_tok_s", "hit_rate", "pcie_share",
    "ram_blobs", "file_blobs", "file_mb", "drafts_offered", "drafts_accepted",
}
_RECENT_STR_KEYS = {"id", "finish"}
_QUALITY_ALLOWED = {
    "request_correlation", "batch_window_rows", "stage_in_flight",
    "per_device", "placement", "batch_window_source", "stage_in_flight_source",
}

# 数量边界（spec §29，官方上限；超出按协议异常处理——截断而不是拒收整份）
_MAX_DEVICES = 16
_MAX_WORK_REQUESTS = 50
_MAX_RECENT = 50
_MAX_EVENTS = 32
_MAX_STAGES = 16

# 新鲜度 TTL（秒）：monotonic 接收时刻起算（spec §27：本地 Age 优先
# 使用 monotonic receipt age；sampled_at 是远端时钟，不假定与本机同步）
TELEMETRY_FRESH_TTL = 5.0    # ~5 个采集周期
STATUS_FRESH_TTL = 15.0      # /status 5s 节奏 ×3
COUNTER_MAX_GAP_S = 30.0     # Counter 差分最大时间差（spec §9）

# 信号冲突时的过渡保持轮数（spec §8：保留短暂过渡状态，等待下一次采样确认）
_TRANSITION_ROUNDS = 3
# 1.3.7 S1：唯一活动信号是弱 status.busy 且存在强空闲证据时，连续确认
# 这么多轮（HOT ~1s 节奏）后才降级为 idle——避免请求边界处 busy 旗标
# 短暂滞后造成活动/空闲抖动，也避免 Strata busy 旗标卡死时永远"有活动"。
_WEAK_BUSY_ROUNDS = 3

# instance.state 生命周期白名单（安全枚举透传；未知值不进内存状态）
_SERVICE_STATES = frozenset({"ready", "loading", "unloaded", "sleeping",
                             "starting", "draining"})


def _num(value: Any) -> float | None:
    """数值净化（与 strata_parser._num 同语义）：None/bool/NaN/Inf -> None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _num_nonneg(value: Any) -> float | None:
    f = _num(value)
    if f is None or f < 0:
        return None
    return f


def parse_telemetry_json(text: str) -> dict | None:
    """解析 /v1/telemetry 响应：非 dict 根（数组/标量/坏 JSON）-> None。"""
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _filter_whitelist(raw: Any, allowed: set, limit: int | None = None) -> dict:
    """一层白名单过滤（dict -> dict；非 dict -> {}）。"""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in list(raw.items())[: limit or len(raw)]
            if k in allowed}


# work.requests[] 数值字段（净化为有限数值；null 保持 None——§34.15 null≠0）
_REQUEST_NUM_KEYS = ("queued_at", "admitted_at", "prompt_tokens",
                     "first_engine_token_s", "generated", "prompt_read")
# slot/group/replica：仅允许 None 或标量标识（int/短字符串）；对象一律丢弃
_REQUEST_ID_KEYS = ("slot", "group", "replica")


def _num_block(raw: Any, allowed: set) -> dict:
    """纯数值块（work 标量 / rates / ram / totals）：白名单 + _num 净化。
    非有限数值/字符串/对象 -> None（null 语义，§34.15/§5：不猜测、不补 0）。"""
    return {k: _num(v) for k, v in _filter_whitelist(raw, allowed).items()}


# 各块的键 -> 类型（"num"=数值净化为 None 保留键；"bool"=仅 True/False；
# "intlist"=整数列表（选中设备编号）；其余按短字符串处理，非字符串丢弃）
_INSTANCE_TYPES = {"boot_time": "num", "server": "str", "id": "str",
                   "state": "str"}
_MODEL_TYPES = {"id": "str", "loaded": "bool", "context": "num"}
_TOPOLOGY_TYPES = {"mode": "str", "selected_devices": "intlist",
                   "resolved": "bool", "source": "str"}
_DEVICE_TYPES = {"name": "str"}  # 其余键均为数值
_DEVICE_NUM_KEYS = frozenset({
    "index", "mem_used", "mem_total", "util", "temp", "power",
    "power_limit", "pcie_gen", "pcie_gen_max", "pcie_width", "pcie_width_max",
})
_QUALITY_TYPES: dict = {}  # quality 值全部为短字符串枚举（measured/unavailable/…）


def _sanitize_typed(raw: Any, allowed: set, types: dict) -> dict:
    """按类型白名单严格净化（spec §5：不能假设字段类型始终正确）。
    num/bool 非法值 -> None（保留键，null=未知）；str 非法值/对象 -> 丢弃键。"""
    out: dict[str, Any] = {}
    for k, v in _filter_whitelist(raw, allowed).items():
        kind = types.get(k, "str")
        if kind == "num":
            out[k] = _num(v)
        elif kind == "bool":
            out[k] = v if isinstance(v, bool) else None
        elif kind == "intlist":
            out[k] = ([x for x in v[:_MAX_DEVICES]
                       if isinstance(x, int) and not isinstance(x, bool)]
                      if isinstance(v, list) else None)
        else:
            if isinstance(v, str):
                out[k] = v[:32]
    return out


def _sanitize_device(d: dict) -> dict:
    """devices[] 单条净化：name 短字符串，其余数值键净化（§20）。"""
    entry: dict[str, Any] = {}
    for k, v in _filter_whitelist(d, _DEVICE_ALLOWED).items():
        if k in _DEVICE_NUM_KEYS:
            entry[k] = _num(v)
        elif k == "name" and isinstance(v, str):
            entry[k] = v[:64]
    return entry


def _sanitize_work_request(r: dict) -> dict:
    """work.requests[] 单条严格净化（§5：白名单 + 数值/字符串分类；
    未知/对象/文本字段绝不透传）。"""
    entry: dict[str, Any] = {}
    for k in _TELEMETRY_REQUEST_ALLOWED:
        if k not in r:
            continue
        v = r[k]
        if k in _REQUEST_NUM_KEYS:
            n = _num(v)
            if n is not None:
                entry[k] = n
        elif k in _REQUEST_ID_KEYS:
            if v is None or (isinstance(v, (int, str)) and not isinstance(v, bool)):
                entry[k] = v[:32] if isinstance(v, str) else v
        elif isinstance(v, str):  # id / state
            entry[k] = v[:32]
    return entry


def build_telemetry_view(raw: dict | None) -> dict | None:
    """
    严格递归白名单解析（spec §5：不能假设所有字段始终存在）。

    返回规范化视图（缺失字段 = 键不存在或 None，绝不补 0）：
    {
      "schema_version", "source", "sampled_at",
      "instance": {id, boot_time, server, state},
      "model": {id, loaded, context},
      "work": {…标量…, "requests": [...], "stage_in_flight": [...]},
      "rates": {answer_tok_s, answer_window_s, prefill_tok_s,
                output_tokens_server_counter},
      "topology": {mode, selected_devices, resolved, source},
      "devices": [...], "ram": {used, total},
      "totals": {since, requests, prompt_tokens, output_tokens},
      "quality": {...},
      "activity": {last_seq, events: [{seq, at, request_id, event, outcome}]},
    }
    raw 非 dict -> None。schema_version 不是受支持版本时返回带
    "schema_error" 的视图（调用方明确报告，不猜测结构）。
    """
    if not isinstance(raw, dict):
        return None

    schema = _num(raw.get("schema_version"))
    view: dict[str, Any] = {
        "schema_version": schema,
        "source": raw.get("source") if isinstance(raw.get("source"), str) else None,
        "sampled_at": _num(raw.get("sampled_at")),
    }
    if schema is None or int(schema) != TELEMETRY_SCHEMA_VERSION:
        # Schema 不兼容：明确报告，不猜测结构（spec §26）
        view["schema_error"] = (
            f"unsupported schema_version: {raw.get('schema_version')!r}"
        )
        return view

    view["instance"] = _sanitize_typed(raw.get("instance"), _INSTANCE_ALLOWED,
                                       _INSTANCE_TYPES)
    view["model"] = _sanitize_typed(raw.get("model"), _MODEL_ALLOWED,
                                    _MODEL_TYPES)

    # work：标量白名单 + requests[]（有界、严格净化）+ stage_in_flight（有界）
    work_raw = raw.get("work")
    work: dict[str, Any] = _num_block(work_raw, _WORK_SCALAR_ALLOWED)
    if isinstance(work_raw, dict):
        reqs_raw = work_raw.get("requests")
        requests: list[dict] = []
        if isinstance(reqs_raw, list):
            for r in reqs_raw[:_MAX_WORK_REQUESTS]:
                if isinstance(r, dict):
                    requests.append(_sanitize_work_request(r))
        work["requests"] = requests
        stages_raw = work_raw.get("stage_in_flight")
        work["stage_in_flight"] = (
            list(stages_raw)[:_MAX_STAGES]
            if isinstance(stages_raw, list) else None
        )
        # slots 原始存在性（空数组 vs 缺失是不同语义——spec §6：
        # slots=[] 不能推断空闲；这里只记录存在性，不做推断）
        work["slots_present"] = isinstance(work_raw.get("slots"), list)
    view["work"] = work

    view["rates"] = _num_block(raw.get("rates"), _RATES_ALLOWED)
    view["topology"] = _sanitize_typed(raw.get("topology"), _TOPOLOGY_ALLOWED,
                                       _TOPOLOGY_TYPES)

    devices_raw = raw.get("devices")
    devices: list[dict] = []
    if isinstance(devices_raw, list):
        for d in devices_raw[:_MAX_DEVICES]:
            if isinstance(d, dict):
                devices.append(_sanitize_device(d))
    view["devices"] = devices

    view["ram"] = _num_block(raw.get("ram"), _RAM_ALLOWED)
    view["totals"] = _num_block(raw.get("totals"), _TOTALS_ALLOWED)
    view["quality"] = _sanitize_typed(raw.get("quality"), _QUALITY_ALLOWED,
                                      _QUALITY_TYPES)

    # activity 事件流（spec §16：instance.id + event.seq 去重；缺口不补造）
    act_raw = raw.get("activity")
    activity: dict[str, Any] = {}
    if isinstance(act_raw, dict):
        activity["last_seq"] = _num(act_raw.get("last_seq"))
        events_raw = act_raw.get("events")
        events: list[dict] = []
        if isinstance(events_raw, list):
            for e in events_raw[:_MAX_EVENTS]:
                if not isinstance(e, dict):
                    continue
                ev: dict[str, Any] = {}
                for k in _EVENT_WHITELIST:
                    if k in e:
                        ev[k] = e[k]
                # 数值字段净化（seq/at 是数值；event/outcome/request_id 是短字符串；
                # 非字符串一律丢弃——绝不透传原始对象，§5/§14 隐私边界）
                ev["seq"] = _num(ev.get("seq"))
                ev["at"] = _num(ev.get("at"))
                for _k in ("request_id", "event", "outcome"):
                    if _k in ev:
                        if isinstance(ev[_k], str):
                            ev[_k] = ev[_k][:32]
                        else:
                            ev.pop(_k, None)
                if ev.get("seq") is not None:
                    events.append(ev)
        activity["events"] = events
    view["activity"] = activity

    # recent[]（已完成请求摘要，官方上限 50；**严格白名单**——数值净化 +
    # 短字符串标识；白名单外/潜在文本字段绝不透传到内存态或 API 响应）
    recent_raw = raw.get("recent")
    recent: list[dict] = []
    if isinstance(recent_raw, list):
        for r in recent_raw[:_MAX_RECENT]:
            if not isinstance(r, dict):
                continue
            entry: dict[str, Any] = {}
            for k, v in r.items():
                if k not in _RECENT_ALLOWED:
                    continue
                if k in _RECENT_STR_KEYS:
                    if isinstance(v, str):
                        entry[k] = v[:32]
                else:
                    n = _num(v)
                    if n is not None:
                        entry[k] = n
            recent.append(entry)
    view["recent"] = recent

    return view


class OutputCounterTracker:
    """
    服务整体实时输出吞吐（spec §9-C / §10）：
    telemetry.rates.output_tokens_server_counter 的差分 TPS。

        delta_tokens = current_counter - previous_counter
        delta_time   = current_sampled_at - previous_sampled_at
        aggregate_output_tps = delta_tokens / delta_time

    约束（任一不满足 -> 本轮返回 None，图表形成缺口，不伪造数值）：
    - instance.id 必须相同（服务重启清空 Baseline）；
    - Counter 必须有效、有限、非负；
    - Counter 不得下降（下降 = reset：重建 Baseline，本轮缺口）；
    - 时间差必须 > 0 且 <= 30 秒；
    - 重复时间戳（dt <= 0）：不除零，本轮缺口，Baseline 推进到当前；
    - 首个采样不计算 TPS（只建 Baseline）。

    注意：该 Counter 与 metrics.totals.output_tokens（已完成请求累计）是
    **不同口径**（spec §10）——Decode 过程中 totals 不变而 Counter 增长。
    本 Tracker 只服务实时吞吐展示，绝不参与 daily_usage 累计。
    """

    def __init__(self, max_gap_s: float = COUNTER_MAX_GAP_S) -> None:
        self.max_gap_s = max_gap_s
        self.reset()

    def reset(self) -> None:
        self._instance_id: str | None = None
        self._prev_at: float | None = None
        self._prev_counter: float | None = None
        self.baseline_ready = False

    def sample(self, instance_id: str | None, sampled_at: float | None,
               counter: Any) -> float | None:
        """输入一次采样 -> 差分 TPS（None = 本轮缺口）。"""
        if instance_id is None:
            # instance.id 缺失：无法关联同一实例，不建立 Baseline（§9/§27）
            return None
        cur_counter = _num_nonneg(counter)
        cur_at = _num(sampled_at)
        if self._instance_id is None:
            # 首个采样：建立 Baseline，不计算 TPS（§9-C）
            self._prev_at = cur_at if (cur_counter is not None
                                       and cur_at is not None) else None
            self._prev_counter = cur_counter if self._prev_at is not None else None
            self.baseline_ready = self._prev_at is not None
            self._instance_id = instance_id
            return None
        if instance_id != self._instance_id:
            # 实例改变：本采样作废（过渡期 counter 语义不明），Baseline 由
            # 下一个采样重建（§25/§34.12——新实例首采样不计算 TPS）
            self.reset()
            self._instance_id = instance_id
            return None
        if cur_counter is None or cur_at is None:
            return None  # 无效字段：缺口（不推进 Baseline——等有效样本）
        if not self.baseline_ready:
            self._prev_at = cur_at
            self._prev_counter = cur_counter
            self.baseline_ready = True
            return None  # 首个采样不计算 TPS
        dt = cur_at - self._prev_at
        if dt <= 0:
            # 重复时间戳：不除零；推进 Baseline（下一轮恢复差分）
            self._prev_at = cur_at
            self._prev_counter = cur_counter
            return None
        if dt > self.max_gap_s:
            # 超过 30s：缺口（采样中断/服务重启后 counter 语义不明）
            self._prev_at = cur_at
            self._prev_counter = cur_counter
            return None
        if cur_counter < self._prev_counter:
            # Counter 下降（reset）：本轮缺口并作废 Baseline——下一个有效
            # 采样只重建 Baseline（不跨 reset 边界差分，§34.13）
            self.baseline_ready = False
            self._prev_at = None
            self._prev_counter = None
            return None
        delta_tokens = cur_counter - self._prev_counter
        self._prev_at = cur_at
        self._prev_counter = cur_counter
        return delta_tokens / dt


class LifecycleTracker:
    """
    生命周期识别（spec §25）：

    - instance.id 改变        -> HTTP 服务重启（实例改变）；
    - instance.boot_time 改变 -> 同上（boot 代际）；
    - engine.gen 改变         -> 引擎重新加载（不一定代表 HTTP 服务重启）；
    - totals.since 改变       -> 统计周期改变（可能重置 Counter 语义）；
    - model.id 改变           -> 模型切换。

    实例变化时调用方必须清除：旧请求关联、实时速率 Baseline、旧事件游标
    和不兼容的瞬时状态（历史数据库不得清空）。
    """

    def __init__(self) -> None:
        self.instance_id: str | None = None
        self.boot_time: float | None = None
        self.engine_gen: float | None = None
        self.totals_since: float | None = None
        self.model_id: str | None = None

    def observe(self, instance_id: str | None = None,
                boot_time: float | None = None,
                engine_gen: float | None = None,
                totals_since: float | None = None,
                model_id: str | None = None) -> dict:
        """输入一次观测 -> 变化标志 dict（全部 False = 无变化）。"""
        result = {
            "instance_changed": False,   # HTTP 服务重启
            "engine_reloaded": False,    # 引擎重新加载
            "model_switched": False,     # 模型切换
            "counter_epoch_changed": False,  # 统计周期改变
        }
        if instance_id is not None and self.instance_id is not None \
                and instance_id != self.instance_id:
            result["instance_changed"] = True
        if boot_time is not None and self.boot_time is not None \
                and boot_time != self.boot_time:
            result["instance_changed"] = True
        if instance_id is not None:
            self.instance_id = instance_id
        if boot_time is not None:
            self.boot_time = boot_time
        if engine_gen is not None and self.engine_gen is not None \
                and engine_gen != self.engine_gen:
            result["engine_reloaded"] = True
        if engine_gen is not None:
            self.engine_gen = engine_gen
        if model_id is not None and self.model_id is not None \
                and model_id != self.model_id:
            result["model_switched"] = True
        if model_id is not None:
            self.model_id = model_id
        if totals_since is not None and self.totals_since is not None \
                and totals_since != self.totals_since:
            result["counter_epoch_changed"] = True
        if totals_since is not None:
            self.totals_since = totals_since
        return result


class RequestEventTracker:
    """
    请求生命周期 + 事件去重（spec §16/§17）。

    去重/关联键：
    - 事件去重：instance.id + event.seq（服务器只保留有限事件——官方 128 条，
      每次返回最新 32 条；不每秒重复写入已处理事件）；
    - 请求关联：instance.id + request.id。

    事件可计算：排队时间（admitted_at - queued_at）、准入时间、首个引擎
    Token 耗时、完成时间、请求生命周期、完成结果。

    约束：
    - 检测 seq 缺口时记录"事件历史不完整"，**不补造**遗漏事件；
    - first_engine_token_s 是服务器侧口径，不宣称为客户端网络端到端 TTFT；
    - 没有 finished 事件时，metrics.requests 的 time + duration_s 只能作为
      明确标记的估计值（finished_at_estimated），不能冒充精确结束时间；
    - instance 改变：清空全部游标与关联（服务重启）。
    """

    _MAX_TRACKED = 256  # 内存中有界（超过后丢弃最旧的已完成请求）

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.instance_id: str | None = None
        self._seen_seqs: set[float] = set()
        self._last_seq: float | None = None
        self._requests: dict[str, dict] = {}
        self.history_incomplete = False  # 检测到 seq 缺口（不补造）
        self.last_gap: tuple | None = None  # (expected_seq, min_new_seq)

    def observe(self, instance_id: str | None, activity: dict | None,
                work_requests: list | None = None) -> dict:
        """
        输入一次 telemetry 的 activity + work.requests -> 处理结果：

        {
          "new_events": [event, ...],     # 本轮首次见到的事件（调用方记录用）
          "requests": {request_id: {...}} # 当前跟踪的请求生命周期（副本）
          "gap_detected": bool,           # 本轮是否检测到 seq 缺口
          "history_incomplete": bool,     # 累计是否不完整
          "instance_changed": bool,
        }
        """
        out: dict[str, Any] = {
            "new_events": [], "requests": {}, "gap_detected": False,
            "history_incomplete": self.history_incomplete,
            "instance_changed": False,
        }
        if instance_id != self.instance_id:
            if self.instance_id is not None:
                out["instance_changed"] = True
            self.reset()
            self.instance_id = instance_id

        # 1) work.requests[]：请求基础关联（状态/时间戳/Token）
        for r in (work_requests or []):
            if not isinstance(r, dict):
                continue
            rid = r.get("id")
            if not isinstance(rid, str) or not rid:
                continue
            entry = self._requests.setdefault(rid, {"id": rid})
            for k in ("state", "queued_at", "admitted_at", "prompt_tokens",
                      "first_engine_token_s", "generated", "prompt_read"):
                if k in r:
                    entry[k] = r[k]
            entry["first_engine_token_s"] = _num(entry.get("first_engine_token_s"))
            for k in ("queued_at", "admitted_at", "prompt_tokens",
                      "generated", "prompt_read"):
                entry[k] = _num(entry.get(k))

        # 2) activity.events[]：seq 去重 + 缺口检测
        events = (activity or {}).get("events") or []
        new_seqs: list[float] = []
        for ev in events:
            seq = _num(ev.get("seq"))
            if seq is None:
                continue
            if seq in self._seen_seqs:
                continue  # 已处理（不重复写入）
            self._seen_seqs.add(seq)
            new_seqs.append(seq)
            out["new_events"].append(ev)
            self._apply_event(ev)
        if new_seqs:
            lo, hi = min(new_seqs), max(new_seqs)
            if self._last_seq is not None and lo > self._last_seq + 1:
                # seq 缺口：事件历史不完整——记录，不补造
                out["gap_detected"] = True
                self.history_incomplete = True
                self.last_gap = (self._last_seq + 1, lo)
            self._last_seq = hi if self._last_seq is None else max(
                self._last_seq, hi)

        # 有界内存：超出上限时丢弃最旧条目
        if len(self._requests) > self._MAX_TRACKED:
            for rid in list(self._requests.keys())[: len(self._requests)
                                                          - self._MAX_TRACKED]:
                del self._requests[rid]
        # 已见 seq 集合有界（服务重启/长期运行时防泄漏）
        if len(self._seen_seqs) > self._MAX_TRACKED * 4:
            keep = sorted(self._seen_seqs)[-self._MAX_TRACKED * 2:]
            self._seen_seqs = set(keep)
            if keep:
                self._last_seq = max(keep)

        out["requests"] = {k: dict(v) for k, v in self._requests.items()}
        out["history_incomplete"] = self.history_incomplete
        return out

    def _apply_event(self, ev: dict) -> None:
        rid = ev.get("request_id")
        if not isinstance(rid, str):
            return
        entry = self._requests.setdefault(rid, {"id": rid})
        etype = ev.get("event")
        at = _num(ev.get("at"))
        if etype == "queued":
            entry.setdefault("queued_at", at)
            entry["queued_at_event"] = at
        elif etype == "admitted":
            entry.setdefault("admitted_at", at)
            entry["admitted_at_event"] = at
        elif etype == "first_token":
            entry["first_token_at"] = at
        elif etype == "finished":
            entry["finished_at"] = at          # 精确完成时间
            # 真实 finished 事件到达：移除之前的估计值（不并存冒充）
            entry.pop("finished_at_estimated", None)
            entry["finish_outcome"] = ev.get("outcome")
        elif etype in ("cancelled", "errored", "rejected", "timeout"):
            entry["finished_at"] = at
            entry.pop("finished_at_estimated", None)
            entry["finish_outcome"] = etype

    def mark_finished_estimate(self, request_id: str, start_time: float | None,
                               duration_s: float | None) -> None:
        """
        无 finished 事件时，用 metrics.requests 的 time + duration_s 作为
        **明确标记的估计值**（spec §17：不能冒充精确结束时间）。
        """
        if not isinstance(request_id, str):
            return
        entry = self._requests.get(request_id)
        if entry is None or entry.get("finished_at") is not None:
            return
        st = _num(start_time)
        du = _num(duration_s)
        if st is not None and du is not None and du >= 0:
            entry["finished_at_estimated"] = st + du

    def summary(self) -> dict:
        """API 形态摘要（当前跟踪请求 + 完整性标志）。"""
        return {
            "history_incomplete": self.history_incomplete,
            "last_gap": list(self.last_gap) if self.last_gap else None,
            "last_seq": self._last_seq,
            "requests": {k: dict(v) for k, v in self._requests.items()},
        }


def unified_activity(
    telemetry: dict | None,
    live: dict | None,
    status: dict | None,
    health: dict | None,
    server_state: str | None,
    fresh: dict | None,
    previous: dict | None = None,
) -> dict:
    """
    统一活动判定（spec §8——**唯一实现**；所有页面使用同一规范化数据）。

    参数：
    - telemetry：build_telemetry_view 规范化视图（可为 None）；
    - live：build_live_state 输出（可为 None）；
    - status：/status 白名单快照（可为 None）；
    - health：/health 白名单快照（可为 None）；
    - server_state：采集器服务状态机（waiting/loading/ready/busy/…）；
    - fresh：{"telemetry": bool, "metrics": bool, "status": bool}——
      各信号源是否新鲜有效（调用方按 monotonic 接收 age 判定；
      读取缓存不刷新新鲜度——spec §27）；
    - previous：上一轮 activity（信号冲突时保留短暂过渡状态）。

    返回：
    {
      "active": bool|None,      # None = 未知（绝不显示为空闲）
      "state": ACTIVITY_STATES 之一,
      "phase": 原始 phase 字符串或 None,
      "source": 判定来源（如 "strata.telemetry.work.active"），
      "confidence": "authoritative"|"secondary"|"degraded"|"stale"|"transitional",
      "service": 服务生命周期（ready/loading/unloaded/…，与请求活动分开）,
    }

    判定规则（任一有效且新鲜的信号成立 => 有活动请求）：
    - telemetry.work.active > 0
    - metrics.live.state == "reading" / "generating"
    - metrics.live.running > 0（字段存在时；缺失不补 0）
    - status.busy == true
    只有新鲜的明确空闲数据才能确认 idle；信号冲突保留短暂过渡状态。
    """
    fresh = fresh or {}
    tele_ok = bool(fresh.get("telemetry")) and isinstance(telemetry, dict)
    live_ok = bool(fresh.get("metrics")) and isinstance(live, dict)
    status_ok = bool(fresh.get("status")) and isinstance(status, dict)

    tele = telemetry if tele_ok else {}
    lv = live if live_ok else {}
    st = status if status_ok else {}

    work = tele.get("work") if isinstance(tele.get("work"), dict) else {}
    rates = tele.get("rates") if isinstance(tele.get("rates"), dict) else {}
    model = tele.get("model") if isinstance(tele.get("model"), dict) else {}
    instance = tele.get("instance") if isinstance(tele.get("instance"), dict) else {}

    phase = lv.get("phase") or st.get("phase") or None
    live_state = lv.get("state")

    _unset = object()  # 区分"未传 active"（按 state 推导）与"显式 None"（未知）

    def _act(state: str, source: str, confidence: str,
             active: bool | None | object = _unset,
             service: str | None = None) -> dict:
        if active is _unset:
            active = state in (
                "queued", "reading", "generating", "active_unknown_phase",
                "draining")
        return {
            "active": active,
            "state": state,
            "phase": phase,
            "source": source,
            "confidence": confidence,
            "service": service,
        }

    # ---- 服务生命周期（与请求活动分别表达，spec §8） ----
    service = None
    if server_state in ("waiting", "unreachable"):
        # 服务不可达：状态未知——绝不能显示为空闲（spec §26）
        return _act("unknown", "strata.server_state", "degraded",
                    active=None, service=server_state)
    if isinstance(model.get("loaded"), bool) and not model["loaded"]:
        service = "unloaded"
    elif health is not None and health.get("loaded") is False:
        service = "unloaded"
    elif server_state == "loading":
        service = "loading"
    elif server_state == "sleeping":
        service = "sleeping"
    if service in ("unloaded", "loading", "sleeping"):
        return _act(service, "strata.lifecycle", "authoritative",
                    active=False, service=service)
    if isinstance(instance.get("state"), str) and instance["state"] == "draining":
        return _act("draining", "strata.telemetry.instance", "authoritative",
                    service=service)
    if service is None and isinstance(instance.get("state"), str) \
            and instance["state"] in _SERVICE_STATES:
        # 服务生命周期正常态（ready 等）——与请求活动分别表达（spec §8）
        service = instance["state"]

    # ---- 活动信号收集（只采信新鲜源） ----
    tele_active = _num_nonneg(work.get("active"))
    live_running = _num_nonneg(lv.get("running"))  # 字段缺失 = None（不补 0）
    live_outside = _num_nonneg(lv.get("outside_slots"))
    status_busy = bool(st.get("busy")) if status_ok else False
    queued = (_num_nonneg(work.get("queued")) or 0) + \
             (_num_nonneg(lv.get("queued")) or 0) + \
             (_num_nonneg(st.get("queued")) or 0)

    signals: list[str] = []
    if tele_ok and tele_active is not None and tele_active > 0:
        signals.append("strata.telemetry.work.active")
    if live_ok and live_state in ("reading", "generating"):
        signals.append("strata.metrics.live")
    if live_ok and live_running is not None and live_running > 0:
        signals.append("strata.metrics.live.running")
    if live_ok and live_outside is not None and live_outside > 0:
        signals.append("strata.metrics.live.outside_slots")
    if status_ok and status_busy:
        signals.append("strata.status.busy")

    # ---- 1.3.7 S1：弱信号降级（status.busy 单信号 + 强空闲证据）----
    # 唯一活动信号是 WARM 的 status.busy，而 HOT 遥测 work.active==0 且
    # （新鲜 metrics 不显示 reading/generating/running>0）且无排队请求时，
    # busy 旗标视为滞后/卡死：连续 _WEAK_BUSY_ROUNDS 轮后降级 idle
    # （secondary 置信、source 注明 override）；确认前保持上一轮活动状态
    # 作过渡，绝不立即翻 idle（防抖）。强信号（telemetry/metrics）一旦出现
    # 立即恢复 active，计数器自然清零。
    _strong_idle = (
        tele_ok and tele_active == 0 and queued == 0
        and (not live_ok or (
            live_state not in ("reading", "generating")
            and (live_running is None or live_running == 0)
            and (live_outside is None or live_outside == 0)
        ))
    )
    if signals == ["strata.status.busy"] and _strong_idle:
        rounds = int((previous or {}).get("_weak_busy_rounds") or 0) + 1
        if rounds >= _WEAK_BUSY_ROUNDS:
            out = _act("idle", "strata.idle_evidence_override",
                       "secondary", active=False, service=service)
            # 携带计数：信号不变时下一轮仍直接判 idle（不抖动）；
            # 强信号一旦出现，_act 新字典不带此键 -> 计数自然清零。
            out["_weak_busy_rounds"] = rounds
            return out
        if previous is not None and previous.get("state") in (
                "queued", "reading", "generating", "active_unknown_phase"):
            out = dict(previous)
            out["active"] = True
            out["confidence"] = "transitional"
            out["source"] = f"transition:{previous.get('source')}"
            out["_transition_rounds"] = \
                int(previous.get("_transition_rounds") or 0) + 1
            out["_weak_busy_rounds"] = rounds
            out["service"] = service
            return out
        out = _act("active_unknown_phase", "strata.status.busy",
                   "secondary", service=service)
        out["_weak_busy_rounds"] = rounds
        return out

    if signals:
        # 有活动请求：阶段判定（Metrics 负责具体阶段）
        if live_ok and live_state == "reading":
            state = "reading"
        elif live_ok and live_state == "generating":
            state = "generating"
        elif queued > 0 and not (live_ok and live_state in ("reading", "generating")):
            state = "queued"
        else:
            state = "active_unknown_phase"
        source = "+".join(signals)
        confidence = ("authoritative" if any(
            s.startswith(("strata.telemetry", "strata.metrics")) for s in signals)
            else "secondary")
        return _act(state, source, confidence, service=service)

    # ---- 无活动信号：只有新鲜的明确空闲数据才能确认 idle ----
    idle_evidence: list[str] = []
    if tele_ok and tele_active == 0:
        idle_evidence.append("strata.telemetry.work.active=0")
    if live_ok and live_state == "idle" and not (
            live_running is not None and live_running > 0):
        idle_evidence.append("strata.metrics.live=idle")
    if status_ok and status_busy is False:
        idle_evidence.append("strata.status.busy=false")

    if idle_evidence:
        # 新鲜明确空闲——但排队请求存在时仍为 queued
        if queued > 0:
            return _act("queued", "+".join(idle_evidence), "authoritative",
                        service=service)
        return _act("idle", "+".join(idle_evidence), "authoritative",
                    active=False, service=service)

    # ---- 信号冲突/缺失/过期：保留短暂过渡状态，等待下一次采样确认 ----
    if previous is not None and previous.get("state") in (
            "queued", "reading", "generating", "active_unknown_phase"):
        rounds = int(previous.get("_transition_rounds") or 0) + 1
        if rounds <= _TRANSITION_ROUNDS:
            out = dict(previous)
            out["state"] = previous.get("state")
            out["active"] = True
            out["confidence"] = "transitional"
            out["source"] = f"transition:{previous.get('source')}"
            out["_transition_rounds"] = rounds
            out["service"] = service
            return out
        # 过渡期结束仍无确认 -> unknown（绝不回落到 idle）
    return _act("unknown", "none", "degraded", active=None, service=service)