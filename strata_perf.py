"""
strata_perf.py — 1.4.0 性能参数归一化 / 配置指纹 / 请求级历史行抽取。

职责（纯函数，不做网络/DB 操作，便于测试）：
- `extract_config(metrics)`：从 `/metrics` 的 engine 块抽取**真实生效**的性能参数。
  区分配置值与生效值；缺失字段保持 None，**不造默认值**（§"缺失字段不造默认"）。
  只收静态配置旋钮；动态运行时值（vram_free_mib/arena_mib 等）排除，
  否则每次快照都变、指纹会疯。
- `config_fingerprint(cfg)`：稳定指纹 = sha256(sorted-key JSON)。
- `request_row(req, ...)`：`/metrics.requests[]` 一条 → `perf_requests` 行 dict。
  时间语义：`requests[].time` = 请求开始（排队）时刻（与 telemetry activity
  queued_at 对齐），end_ts = time + duration_s；duration 缺失 → end_ts=None。

Strata 1.3.1 活体字段清单见任务书 §字段级调研（2026-12-16 探测）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

# 引擎块中纳入配置档案的键（静态旋钮）。顺序无意义（指纹用 sorted keys）。
CONFIG_KEYS: tuple[str, ...] = (
    # 模型与引擎
    "model",
    "engine_version",
    # 上下文 / KV
    "context",          # max_context
    "kv",
    "kv_resident",
    # 投机解码
    "spec",
    "mtp_max",
    "spec_min_p",
    "drafting",
    "lookup",
    # prefill
    "prefill_cap",
    "prefill_stages",
    "prefill_pipe",
    # 专家 / 权重
    "expert_slots",
    "experts",
    "expert_cache_mib",
    "expert_slots_primary",
    "expert_cache_primary_mib",
    # 并行 / PCIe
    "pool_workers",
    "pcie_frac",
    # 会话缓存
    "conversation_cache_mib",
    "conversation_cache_slots",
    "conversation_cache_min_free_mib",
    "conversation_cache_min_tokens",
    # 其它旋钮
    "cvec",
    "vram_elastic",
    "stream_all_min",
    "tail_role_token",
    "logit_bias",
    # 硬件（静态）
    "devices",          # 归一化后的名字列表
    "ram_total",
)

# engine 块 → 档案键 的名字映射（/metrics 用 max_context / version / hardware 等名）
_ENGINE_KEY_MAP: dict[str, str] = {
    "model": "model",
    "max_context": "context",
    "kv": "kv",
    "kv_resident": "kv_resident",
    "spec": "spec",
    "mtp_max": "mtp_max",
    "spec_min_p": "spec_min_p",
    "drafting": "drafting",
    "lookup": "lookup",
    "prefill_cap": "prefill_cap",
    "prefill_stages": "prefill_stages",
    "prefill_pipe": "prefill_pipe",
    "expert_slots": "expert_slots",
    "experts": "experts",
    "expert_cache_mib": "expert_cache_mib",
    "expert_slots_primary": "expert_slots_primary",
    "expert_cache_primary_mib": "expert_cache_primary_mib",
    "pool_workers": "pool_workers",
    "pcie_frac": "pcie_frac",
    "conversation_cache_mib": "conversation_cache_mib",
    "conversation_cache_slots": "conversation_cache_slots",
    "conversation_cache_min_free_mib": "conversation_cache_min_free_mib",
    "conversation_cache_min_tokens": "conversation_cache_min_tokens",
    "cvec": "cvec",
    "vram_elastic": "vram_elastic",
    "stream_all_min": "stream_all_min",
    "tail_role_token": "tail_role_token",
    "logit_bias": "logit_bias",
    "version": "engine_version",
}

# 动态值：绝不进指纹（每快照都在变）
_VOLATILE = {"vram_free_mib", "arena_mib", "gen", "hardware", "hardware_static"}


def _num(v: Any) -> float | int | None:
    """数值归一化：bool 不当数字；NaN/inf → None；其余原样（int 保持 int）。"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return None
        return v
    return None


def _norm_spec(v: Any) -> Any:
    """spec 可能是字符串（任务书提醒）；归一化为数值或原字符串。"""
    if v is None:
        return None
    if isinstance(v, str):
        try:
            f = float(v)
        except ValueError:
            return v
        return int(f) if f == int(f) else f
    return _num(v)


def extract_config(metrics: dict | None) -> dict:
    """
    从 /metrics 快照抽取配置档案 dict（键=CONFIG_KEYS）。
    缺失字段 = None（不造默认）。返回 {} 当 metrics 为空/无 engine 块。
    """
    if not isinstance(metrics, dict):
        return {}
    eng = metrics.get("engine")
    if not isinstance(eng, dict):
        return {}
    cfg: dict[str, Any] = {}
    for src_key, cfg_key in _ENGINE_KEY_MAP.items():
        cfg[cfg_key] = eng.get(src_key)
    # spec 字符串归一化
    if "spec" in cfg:
        cfg["spec"] = _norm_spec(cfg["spec"])
    # 硬件静态：设备名列表 + RAM 总量
    hw = metrics.get("hardware_static") or metrics.get("hardware") or {}
    devices = hw.get("devices") if isinstance(hw, dict) else None
    if isinstance(devices, list):
        cfg["devices"] = sorted(
            str(d.get("name") or d.get("model") or "")
            for d in devices if isinstance(d, dict))
    else:
        cfg["devices"] = None
    if isinstance(hw, dict):
        mem = hw.get("mem_total") or hw.get("ram_total") or hw.get("memory_total")
        cfg["ram_total"] = _num(mem) if mem is not None else None
    else:
        cfg["ram_total"] = None
    # 引擎版本号兜底（engine.engine 字符串有时才是版本）
    if cfg.get("engine_version") is None:
        ev = eng.get("engine")
        if isinstance(ev, str) and ev:
            cfg["engine_version"] = ev
    return cfg


def config_fingerprint(cfg: dict) -> str:
    """稳定指纹：sorted-key JSON → sha256 前 16 hex。"""
    norm = {k: _fp_value(cfg.get(k)) for k in sorted(cfg)}
    blob = json.dumps(norm, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _fp_value(v: Any) -> Any:
    """指纹值归一化：数值化（int/float 统一）、列表排序、其余 str()。"""
    n = _num(v)
    if n is not None and isinstance(n, int) and not isinstance(n, bool):
        return n
    if isinstance(n, float):
        return round(n, 6)
    if isinstance(v, list):
        return sorted(str(x) for x in v)
    if v is None:
        return None
    return str(v)


def request_row(req: dict, *, server_id: str, instance_id: str,
                queue_map: dict | None = None) -> dict | None:
    """
    /metrics.requests[] 一条 → perf_requests 行 dict；缺 request id → None。
    queue_map: request_id → queue_s（collector 从 telemetry activity 维护）。
    """
    if not isinstance(req, dict):
        return None
    rid = req.get("id")
    if rid is None:
        return None
    start_ts = _num(req.get("time"))
    dur = _num(req.get("duration_s"))
    end_ts = (start_ts + dur) if (start_ts is not None and dur is not None) else None
    prompt_total = _num(req.get("prompt_tokens"))
    reused = _num(req.get("reused"))
    prompt_read = _num(req.get("prompt_read"))
    if prompt_new_ok := (prompt_read is not None):
        prompt_new = prompt_read
    elif prompt_total is not None and reused is not None:
        prompt_new = prompt_total - reused
    else:
        prompt_new = None
    queue_s = None
    if queue_map and rid in queue_map:
        queue_s = _num(queue_map[rid])
    return {
        "server_id": server_id,
        "instance_id": instance_id,
        "request_id": str(rid),
        "profile_id": None,  # 调用方填（get_perf_config_profile_at(start_ts)）
        "start_ts": start_ts,
        "end_ts": end_ts,
        "duration_s": dur,
        "finish": req.get("finish"),
        "gen": _num(req.get("gen")),
        "prompt_tokens": prompt_total,
        "prompt_new": prompt_new,
        "cached_tokens": reused,
        "output_tokens": _num(req.get("output_tokens")),
        "engine_generated": _num(req.get("engine_generated")),
        "prompt_ms": _num(req.get("prompt_ms")),
        "decode_ms": _num(req.get("decode_ms")),
        "decode_tok_s": _num(req.get("decode_tok_s")),
        "first_token_s": _num(req.get("first_engine_token_s")),
        "queue_s": queue_s,
        "drafts_offered": _num(req.get("drafts_offered")),
        "drafts_accepted": _num(req.get("drafts_accepted")),
        "hit_rate": _num(req.get("hit_rate")),
        "pcie_share": _num(req.get("pcie_share")),
        "ram_blobs": _num(req.get("ram_blobs")),
        "file_blobs": _num(req.get("file_blobs")),
        "file_mb": _num(req.get("file_mb")),
    }