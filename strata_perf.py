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
    # 1.4.2 §3-4：实测 hardware_static 无 devices/mem_total 键（GPU 信息在
    # gpu_name/gpu_count，RAM 在 hardware.ram_total）。此前 `hardware_static or
    # hardware` 短路导致 devices/ram_total 恒 None，指纹丢失硬件维度。现分别
    # 从两个块取，并支持 gpu_name 单卡回退（多卡且无枚举时保持 None，不猜）。
    hw_s = metrics.get("hardware_static")
    hw_s = hw_s if isinstance(hw_s, dict) else {}
    hw_d = metrics.get("hardware")
    hw_d = hw_d if isinstance(hw_d, dict) else {}
    devices = hw_s.get("devices")
    if isinstance(devices, list):
        cfg["devices"] = sorted(
            str(d.get("name") or d.get("model") or "")
            for d in devices if isinstance(d, dict))
    else:
        gpu_name = hw_s.get("gpu_name")
        gpu_count = hw_s.get("gpu_count")
        if isinstance(gpu_name, str) and gpu_name and (
                gpu_count is None or _num(gpu_count) in (None, 1)):
            cfg["devices"] = [gpu_name]
        else:
            cfg["devices"] = None
    mem = (hw_s.get("mem_total") or hw_s.get("ram_total")
           or hw_d.get("ram_total") or hw_d.get("mem_total")
           or hw_d.get("memory_total"))
    cfg["ram_total"] = _num(mem) if mem is not None else None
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
    """指纹值归一化：数值化（int/float 统一）、**数值字符串归一化**、列表排序、其余 str()。

    1.4.2 §3-4：引擎快照里同一旋钮可能以数值或字符串出现（实测 pcie_frac="0.10"、
    spec_min_p="0.50"）。此前字符串原样 str() 入指纹，导致 "0.10" 与 0.1 被当成
    两种配置。现统一：可解析为有限数值的字符串 → 数值（整数值归一为 int）。
    NaN/inf 字符串（"nan"/"1e999"→inf）保持字符串原样，不造值。
    """
    if isinstance(v, str):
        s = v.strip()
        if s:
            try:
                f = float(s)
            except ValueError:
                return v
            if math.isfinite(f):
                return int(f) if f == int(f) else round(f, 6)
            return v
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
        # 1.4.2 §3：推理恢复/重复覆盖（引擎 /v1/requests 实测携带；缺失保持 None）
        "reasoning_recoveries": _num(req.get("reasoning_recoveries")),
        "reasoning_repeat_coverage": _num(req.get("reasoning_repeat_coverage")),
    }


# ---------------------------------------------------------------------------
# 1.4.1 §4/§5：请求级统计聚合（服务端计算，报告/对比/相关性分析的唯一口径）
# 任务书："中位数、P95、样本数"、"接受率使用 Accepted 总量除以 Offered 总量"、
# "只有存在真实数据时才能计算，不能根据配置值反推"、"样本不足…明确提示"。
# 前端分页加载仅用于展示，不参与统计 → 保证"统计口径准确"。
# ---------------------------------------------------------------------------

# 上下文长度分桶（按 prompt_tokens 划分；区间为 [lo, hi)，None 为无上界）。
# 1.4.2 §4：实测存在 60K-120K 长上下文请求，旧四桶（>=32K 一桶）分辨率不足；
# 扩为九桶。空桶不输出（前端可据此隐藏），样本合并由前端按 n 展示承担。
CTX_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("0-2K", 0, 2048),
    ("2K-8K", 2048, 8192),
    ("8K-32K", 8192, 32768),
    ("32K-64K", 32768, 65536),
    ("64K-128K", 65536, 131072),
    ("128K-256K", 131072, 262144),
    ("256K-512K", 262144, 524288),
    ("512K-1M", 524288, 1048576),
    ("1M+", 1048576, None),
)


def _quantile_sorted(vals: list[float], q: float) -> float:
    """线性插值分位数（与 numpy percentile 默认定义一致）；入参须升序且非空。"""
    n = len(vals)
    if n == 1:
        return float(vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(vals[lo])
    frac = pos - lo
    return float(vals[lo] * (1.0 - frac) + vals[hi] * frac)


def _metric_stats(values) -> dict:
    """单指标聚合：样本数 / 均值 / 中位数 / P95 / 最小 / 最大；None 不参与。"""
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return {"n": 0, "mean": None, "median": None, "p95": None,
                "min": None, "max": None}
    return {
        "n": len(vals),
        "mean": round(sum(vals) / len(vals), 4),
        "median": round(_quantile_sorted(vals, 0.5), 4),
        "p95": round(_quantile_sorted(vals, 0.95), 4),
        "min": round(vals[0], 4),
        "max": round(vals[-1], 4),
    }


def _pearson(pairs) -> float | None:
    """Pearson 相关系数 r∈[-1,1]；有效样本 <3 或任一侧无变化 → None（不硬造）。"""
    pts = [(float(x), float(y)) for x, y in pairs
           if x is not None and y is not None]
    n = len(pts)
    if n < 3:
        return None
    # 常量侧判定用精确值集合（浮点噪声会让"常量"的方差算出 ~1e-32 的伪正数，
    # 进而产出误导性的 r=0.0；同值输入必须走"无变化"分支）
    if len({p[0] for p in pts}) < 2 or len({p[1] for p in pts}) < 2:
        return None
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    syy = sum((p[1] - my) ** 2 for p in pts)
    if sxx <= 0.0 or syy <= 0.0:
        return None
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pts)
    return round(max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy))), 4)


def _prefill_tok_s(row: dict) -> float | None:
    """Prefill 速度（tok/s）= **实际新读 prompt_new** / prompt_ms × 1000。

    1.4.2 §3-1：旧实现用 prompt_tokens（含缓存复用的总长）。实测 93.7% 复用的
    请求被算成 168472 tok/s（正确 ~248）。现只用实际读取量 prompt_new：
    - prompt_new 缺失/<=0（含完全复用）→ None（不产生虚高或 0 速假象）；
    - prompt_ms 缺失/<=0 → None。
    """
    pn = _num(row.get("prompt_new"))
    pms = _num(row.get("prompt_ms"))
    if pn is None or pms is None or float(pn) <= 0 or float(pms) <= 0:
        return None
    return float(pn) / float(pms) * 1000.0


def _reuse_rate(row: dict) -> float | None:
    """单请求缓存复用率 = cached / (cached + prompt_new)；两者皆 0 → None。"""
    cached = float(_num(row.get("cached_tokens")) or 0)
    new = float(_num(row.get("prompt_new")) or 0)
    if cached + new <= 0:
        return None
    return cached / (cached + new)


def _draft_stats(rows: list[dict]) -> dict:
    """草稿接受（加权口径）：Σaccepted / Σoffered（任务书 §4），不是逐请求比率平均。

    1.4.2 §3-2：只统计 **Offered 与 Accepted 均有效** 的样本：
    - 任一侧缺失 → 整行剔除（旧实现把缺失 Accepted 当 0 但 Offered 照计，稀释比率）；
    - 校验 0 <= Accepted <= Offered，越界行剔除并计数（invalid_rows）；
    - offered <= 0（非 MTP 请求）不计入分子分母；
    - 新增 valid_rows / coverage = 有效样本 / 窗口总行数（§3 覆盖率要求）。
    """
    offered = 0
    accepted = 0
    valid_rows = 0
    invalid_rows = 0
    total = len(rows)
    for r in rows:
        o = _num(r.get("drafts_offered"))
        a = _num(r.get("drafts_accepted"))
        if o is None or a is None:
            continue
        o = float(o)
        a = float(a)
        if o <= 0:
            continue
        if a < 0 or a > o:
            invalid_rows += 1
            continue
        valid_rows += 1
        offered += int(o)
        accepted += int(a)
    return {"offered": offered, "accepted": accepted,
            "rate": round(accepted / offered, 4) if offered else None,
            "valid_rows": valid_rows, "invalid_rows": invalid_rows,
            "coverage": round(valid_rows / total, 4) if total else None}


def _valid_draft_accept(row: dict) -> float | None:
    """单请求草稿接受率（仅 Offered/Accepted 均有效且 0<=A<=O 时）；否则 None。"""
    o = _num(row.get("drafts_offered"))
    a = _num(row.get("drafts_accepted"))
    if o is None or a is None:
        return None
    o = float(o)
    a = float(a)
    if o <= 0 or a < 0 or a > o:
        return None
    return a / o


def _core_block(rows: list[dict]) -> dict:
    """核心聚合块（总体与各 profile/上下文桶共用同一口径）。"""
    tokens = {"prompt_new": 0, "cached": 0, "output": 0, "engine_generated": 0}
    # 聚合键 → 行字段名（cached 对应 cached_tokens，output 对应 output_tokens）
    src_map = {"cached": "cached_tokens", "output": "output_tokens"}
    reuse_vals = []
    for r in rows:
        for k in tokens:
            v = _num(r.get(src_map.get(k, k)))
            if v:
                tokens[k] += int(v)
        rr = _reuse_rate(r)
        if rr is not None:
            reuse_vals.append(rr)
    cached_sum = tokens["cached"]
    reuse_total = None
    if cached_sum + tokens["prompt_new"] > 0:
        reuse_total = round(cached_sum / (cached_sum + tokens["prompt_new"]), 4)
    return {
        "n": len(rows),
        "decode_tok_s": _metric_stats(_num(r.get("decode_tok_s")) for r in rows),
        "first_token_s": _metric_stats(_num(r.get("first_token_s")) for r in rows),
        "queue_s": _metric_stats(_num(r.get("queue_s")) for r in rows),
        "duration_s": _metric_stats(_num(r.get("duration_s")) for r in rows),
        "prefill_tok_s": _metric_stats(_prefill_tok_s(r) for r in rows),
        "prompt_tokens": _metric_stats(_num(r.get("prompt_tokens")) for r in rows),
        "output_tokens": _metric_stats(_num(r.get("output_tokens")) for r in rows),
        "hit_rate": _metric_stats(_num(r.get("hit_rate")) for r in rows),
        "drafts": _draft_stats(rows),
        "tokens": tokens,
        "cache_reuse_rate": reuse_total,
        "cache_reuse_rate_mean": (round(sum(reuse_vals) / len(reuse_vals), 4)
                                  if reuse_vals else None),
    }


def _empty_correlations() -> dict:
    return {
        "accept_vs_decode": {"r": None, "n": 0},
        "reuse_vs_prefill": {"r": None, "n": 0},
        "hit_vs_decode": {"r": None, "n": 0},
        "pcie_vs_decode": {"r": None, "n": 0},
    }


def _empty_anomalies() -> dict:
    return {"finish_counts": {}, "zero_output": 0, "zero_decode": 0,
            "ttft_outliers_gt_10s": 0, "ttft_outliers_small_ctx": 0,
            "non_stop_finish": 0}


def compute_stats(rows: list[dict] | None) -> dict:
    """
    1.4.1 §4/§5 请求级统计聚合（纯函数；输入 perf_requests 行 dict 列表）。

    口径：
    - 加权草稿接受率 = Σaccepted / Σoffered；
    - 上下文分桶按 prompt_tokens（[lo,hi) 上界不含；缺失不归桶）；
    - 相关性 Pearson r：有效样本 <3 或任一侧方差 0 → r=None（前端显示"—"）；
    - 异常与稳定性：finish 分布 / 零输出 / 零速 / 首 Token >10s / 非 stop 结束。
    所有指标只基于真实行数据，缺失不造值。
    """
    rows = list(rows or [])
    if not rows:
        return {
            **_core_block([]),
            "context_buckets": [],
            "correlations": _empty_correlations(),
            "anomalies": _empty_anomalies(),
            "profiles": [],
            "unassigned": {"n": 0},
        }

    # 相关性（逐请求配对；缺失由 _pearson 自动跳过）
    accept_pairs, reuse_prefill_pairs = [], []
    hit_decode_pairs, pcie_decode_pairs = [], []
    for r in rows:
        # 1.4.2 §3-2：接受率只用有效草稿样本（缺失 Accepted 不再 float(None) 崩溃，
        # 也不再当 0 计入）
        acc = _valid_draft_accept(r)
        accept_pairs.append((acc, _num(r.get("decode_tok_s"))))
        reuse_prefill_pairs.append((_reuse_rate(r), _prefill_tok_s(r)))
        hit_decode_pairs.append((_num(r.get("hit_rate")), _num(r.get("decode_tok_s"))))
        pcie_decode_pairs.append((_num(r.get("pcie_share")), _num(r.get("decode_tok_s"))))

    def _corr(pairs):
        n = sum(1 for x, y in pairs if x is not None and y is not None)
        return {"r": _pearson(pairs), "n": n}

    # 上下文长度分桶
    buckets = []
    for label, lo, hi in CTX_BUCKETS:
        sub = []
        for r in rows:
            pt = _num(r.get("prompt_tokens"))
            if pt is None:
                continue
            pt = float(pt)
            if pt < lo or (hi is not None and pt >= hi):
                continue
            sub.append(r)
        if not sub:
            continue
        blk = _core_block(sub)
        buckets.append({
            "label": label,
            "n": blk["n"],
            "decode_mean": blk["decode_tok_s"]["mean"],
            "decode_median": blk["decode_tok_s"]["median"],
            "decode_p95": blk["decode_tok_s"]["p95"],
            "ttft_mean": blk["first_token_s"]["mean"],
            "accept_rate": blk["drafts"]["rate"],
            "cache_reuse_rate": blk["cache_reuse_rate"],
        })

    # 异常与稳定性（§5）
    finish_counts: dict[str, int] = {}
    zero_output = zero_decode = ttft_out = non_stop = 0
    ttft_out_small_ctx = 0
    for r in rows:
        f = r.get("finish")
        if f:
            finish_counts[str(f)] = finish_counts.get(str(f), 0) + 1
            if str(f) != "stop":
                non_stop += 1
        ot = _num(r.get("output_tokens"))
        if ot is not None and float(ot) == 0:
            zero_output += 1
        dt = _num(r.get("decode_tok_s"))
        if dt is not None and float(dt) == 0:
            zero_decode += 1
        ft = _num(r.get("first_token_s"))
        if ft is not None and float(ft) > 10.0:
            ttft_out += 1
            # 1.4.2 §3-7：长 Prompt 首 Token >10s 可能是正常 prefill 耗时；
            # 只有小上下文（<32K）仍 >10s 才是值得排查的异常信号。
            pt = _num(r.get("prompt_tokens"))
            if pt is not None and float(pt) < 32768:
                ttft_out_small_ctx += 1
    anomalies = {
        "finish_counts": finish_counts,
        "zero_output": zero_output,
        "zero_decode": zero_decode,
        "ttft_outliers_gt_10s": ttft_out,
        "ttft_outliers_small_ctx": ttft_out_small_ctx,
        "non_stop_finish": non_stop,
    }

    # 按配置档案分组（1.6 审查修复：None=未知配置不再进入正式 profiles 列表——
    # 已识别配置数/未归属请求数/样本数是三个独立统计，未知请求不得虚增配置数）
    groups: dict = {}
    for r in rows:
        pid = r.get("profile_id")
        key = int(pid) if pid is not None else None
        groups.setdefault(key, []).append(r)
    profiles = []
    for key in sorted(k for k in groups if k is not None):
        sub = groups[key]
        blk = _core_block(sub)
        starts = [_num(r.get("start_ts")) for r in sub if _num(r.get("start_ts")) is not None]
        profiles.append({
            "profile_id": key,
            "name": None,
            "first_ts": min(starts) if starts else None,
            "last_ts": max(starts) if starts else None,
            **blk,
        })
    unassigned_rows = groups.get(None) or []

    out = _core_block(rows)
    out["context_buckets"] = buckets
    out["correlations"] = {
        "accept_vs_decode": _corr(accept_pairs),
        "reuse_vs_prefill": _corr(reuse_prefill_pairs),
        "hit_vs_decode": _corr(hit_decode_pairs),
        "pcie_vs_decode": _corr(pcie_decode_pairs),
    }
    out["anomalies"] = anomalies
    out["profiles"] = profiles
    out["unassigned"] = {"n": len(unassigned_rows)}
    return out
