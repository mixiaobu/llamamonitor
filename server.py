"""
server.py — TokenMonitor FastAPI 后端（Phase 3 + Phase 7）

- 监听 web.host:web.port（来自统一配置 config.json，默认 127.0.0.1:8765，
  loopback 绑定，仅本机访问，不对外暴露）；
- 使用 lifespan（不使用已废弃的 on_event("startup"/"shutdown")）：
  * 启动时先立即采集一次（程序首次运行即建立 baseline；llama-server 离线时
    按离线快照返回，不阻塞启动），随后启动 Collector 定期采集的 asyncio
    后台任务（先睡后采，每 interval 一轮）；
  * 关闭时优雅取消采集任务（取消会传播到在途 HTTP 请求）并等待其结束，
    最后关闭数据库连接；
- API 是纯读层：数据全部来自采集器建立的 SQLite，不触碰 9091 端口的任何功能；
- 处理器为 async 并在事件循环线程内直接读 DB（与采集器写入同线程，
  避免 SQLite 连接跨线程使用）；单次读取亚毫秒级，不阻塞事件循环；
- Phase 7：/api/config 返回前端可用的非敏感配置（显式选字段）；
  /api/status 增加 config 加载状态（path/loaded/using_defaults/has_errors）。

运行方式（项目根目录，参数来自 config.json，可用 --url/--db/--interval 覆盖）：
    python server.py                    # 默认 %LOCALAPPDATA%\\LlamaMonitor\\monitor.db
    python server.py --db ./data/monitor.db   # 开发模式
    python server.py --url http://127.0.0.1:9091 --interval 5

前端（Phase 4）：
    浏览器打开 http://127.0.0.1:8765/ 即为 Dashboard（static/index.html，
    原生 HTML/CSS/JS + 本地 static/echarts.min.js，无 CDN / 无前端框架）。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import platform
import re
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from starlette.responses import FileResponse, JSONResponse  # starlette 1.x 起 fastapi 顶层不再再导出
from starlette.middleware.gzip import GZipMiddleware  # 1.5.0 D3：API 响应压缩

from app_lifecycle import AppIntegrationState
from backup import BackupManager, CHECK_INTERVAL_SECONDS
from collector import MetricsCollector
from clock import default_clock
from gpu_collector import GpuCollector
from hardware_sensor_provider import HardwareSensorProvider
from llama_runtime_collector import LlamaRuntimeCollector
from runtime_provider import (
    PROVIDER_STRATA,
    detect_backend,
    resolve_provider,
    verify_manual_provider,
)
from strata_collector import StrataCollector, strata_state_label
from backend_scheduler import BackendScheduler  # 1.5.0 阶段三：任务注册表
import strata_perf
from system_collector import SystemCollector
from windows_integration import FOLDER_TARGETS, is_frozen, open_folder
from config import (
    LoadedConfig,
    app_data_dir,
    apply_overrides,
    atomic_write_json,
    build_metrics_url,
    get_default_config,
    load_config,
    read_raw_config,
    setup_logging,
    trust_env_for,
    validate_updates,
)
from db import CURRENT_SCHEMA_VERSION, Database, local_date
from runtime_config import RuntimeConfigManager
from update_service import UpdateError, UpdateService
from version import APP_NAME, __version__

logger = logging.getLogger("llamamonitor.server")

# 前端静态文件目录（与 server.py 同级的 static/）
_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _backups_dir() -> Path:
    """备份目录：只扫描/写入 %LOCALAPPDATA%\\LlamaMonitor\\backups（由后端确定，不接受任意路径）。"""
    return app_data_dir() / "backups"


def _err(code: str, message: str, field: str | None = None) -> dict:
    """统一错误响应体（不返回 Traceback，Traceback 只写日志）。"""
    error: dict = {"code": code, "message": message}
    if field:
        error["field"] = field
    return {"success": False, "error": error}


def build_collector(cfg, db, provider: str | None = None) -> tuple:
    """
    创建 Token 采集器 + GPU 采集器（server/desktop 两个入口共用）。

    1.3.0 双推理后端：provider 为解析后的实际后端（llamacpp/strata）；
    None 时取 cfg.llama_server.provider（auto 应由调用方先用
    resolve_runtime_provider 解析）。
    """
    provider = (provider or cfg.llama_server.provider or "auto").lower()
    gpu = GpuCollector(cfg, db)
    if provider == PROVIDER_STRATA:
        return StrataCollector(cfg, db), gpu
    return MetricsCollector(cfg, db), gpu


def resolve_runtime_provider(cfg) -> str:
    """
    启动时解析实际推理后端（1.3.0）：

    - 配置为具体后端 -> 直接用配置值（用户意图优先）；
    - auto -> GET /health + /metrics 识别（只读，见 runtime_provider）；
      识别失败/无特征 -> llama.cpp（与升级前行为一致的默认兼容路径）。

    在主线程、uvicorn 事件循环启动前调用（asyncio.run 安全）。
    """
    configured = (cfg.llama_server.provider or "auto").strip().lower()
    if configured in ("llamacpp", "strata"):
        return configured
    try:
        detected = asyncio.run(detect_backend(
            cfg.llama_server.url,
            metrics_path=cfg.llama_server.metrics_path,
            timeout_seconds=cfg.llama_server.timeout_seconds,
            api_key=cfg.llama_server.api_key or None,
        ))
    except RuntimeError:
        return "llamacpp"  # 当前上下文已有事件循环（边缘场景）：跳过识别
    except Exception as exc:
        logger.warning("推理后端自动识别异常（按默认 llama.cpp 处理）: %r", exc)
        return "llamacpp"
    provider = resolve_provider("auto", detected)
    if provider != "llamacpp":
        logger.info(
            "推理后端自动识别: %s（%s）",
            detected.get("provider_display"), detected.get("server_id"),
        )
    return provider


def _memory_usage_percent(used, total) -> float | None:
    """GPU 显存使用率（后端计算，前端不重复算）；total<=0/缺失 -> None。"""
    if used is None or total is None or total <= 0:
        return None
    return round(used / total * 100.0, 2)


_GPU_LIVE_FIELDS = (
    "utilization_percent",
    "memory_used_mb",
    "memory_total_mb",
    "temperature_c",
    "power_draw_w",
    "fan_percent",
    "sm_clock_mhz",
    "memory_clock_mhz",
    # 1.1 高级遥测（schema v5 列；旧行 -> None）
    "memory_controller_percent",
    "power_limit_w",
    "pcie_gen_max",
    "pcie_width_max",
    "performance_state",
)

# Round-3 系统页：/api/system/live 返回的历史字段（降采样时按此聚合，勿漏）。
_SYS_LIVE_FIELDS = (
    "cpu_usage_percent",
    "cpu_frequency_mhz",
    "cpu_temperature_c",
    "cpu_package_power_w",
    "memory_usage_percent",
    "memory_used_bytes",
    "memory_total_bytes",
    "disk_read_bps",
    "disk_write_bps",
    "network_rx_bps",
    "network_tx_bps",
    "monitored_component_power_w",
)


def _downsample(points: list[dict], max_points: int = 2000, fields: tuple | list | None = None) -> list[dict]:
    """
    简单 bucket 聚合降采样（纯 Python，无 numpy/pandas）：

    - 点数 <= max_points：原样返回；
    - 否则按等宽分桶，每桶取各数值字段的非空均值（时间戳取桶内第一个）。
    前端不需要一次画几万个点。

    fields：要聚合的数值字段。None（缺省）= 从第一个点自动检测所有数值字段
    （排除 timestamp）。GPU 传 _GPU_LIVE_FIELDS、System 传 _SYS_LIVE_FIELDS——
    不显式指定会漏字段（曾发生 system 24h 因字段列表是 GPU-only 导致全 None 的 bug）。
    """
    if len(points) <= max_points:
        return points
    if fields is None:
        ref = points[0]
        fields = [k for k in ref.keys()
                  if k != "timestamp" and isinstance(ref.get(k), (int, float)) and ref.get(k) is not None]
    bucket = (len(points) + max_points - 1) // max_points
    out: list[dict] = []
    for start in range(0, len(points), bucket):
        chunk = points[start:start + bucket]
        merged: dict = {"timestamp": chunk[0]["timestamp"]}
        for field in fields:
            values = [p[field] for p in chunk if p.get(field) is not None]
            merged[field] = round(sum(values) / len(values), 2) if values else None
        out.append(merged)
    return out


def _sys_stats(values: list) -> dict:
    """一组（可能含 None 的）浮点 -> {current(末个非空), avg, max}；全空 -> 全 None。
    用于 /api/system/live summary（chart header 当前/平均/峰值，§46-§48）。"""
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"current": None, "avg": None, "max": None}
    return {"current": vals[-1], "avg": sum(vals) / len(vals), "max": max(vals)}


def _system_live_summary(points: list[dict]) -> dict:
    """所选范围系统历史摘要（chart header 分析摘要；在原始样本上算，准确）。"""
    return {
        "cpu": _sys_stats([p.get("cpu_usage_percent") for p in points]),
        "memory": _sys_stats([p.get("memory_usage_percent") for p in points]),
        "disk_read": _sys_stats([p.get("disk_read_bps") for p in points]),
        "disk_write": _sys_stats([p.get("disk_write_bps") for p in points]),
        "network_rx": _sys_stats([p.get("network_rx_bps") for p in points]),
        "network_tx": _sys_stats([p.get("network_tx_bps") for p in points]),
        "power": _sys_stats([p.get("monitored_component_power_w") for p in points]),
    }


def _gpu_live_summary(points: list[dict]) -> dict:
    """所选范围 GPU 历史摘要（B11，1.5.0 阶段四：与 _system_live_summary 对称，
    chart header 当前/平均/峰值能力对齐；在降采样前的原始样本上算，准确）。"""
    return {
        "utilization": _sys_stats([p.get("utilization_percent") for p in points]),
        "memory_usage": _sys_stats([p.get("memory_usage_percent") for p in points]),
        "temperature": _sys_stats([p.get("temperature_c") for p in points]),
        "power": _sys_stats([p.get("power_draw_w") for p in points]),
        "fan": _sys_stats([p.get("fan_percent") for p in points]),
    }


def _system_adapters_public(system) -> dict[str, dict]:
    """每接口当前速率 + 元数据（接口选择器 / §107-108 errors-drops）。
    合并 system.adapter_rates()（rx/tx）与 system.network_interfaces()（kind/speed/err/...）。"""
    try:
        rates = system.adapter_rates() or {}
    except Exception:
        rates = {}
    try:
        meta = {itf["name"]: itf for itf in (system.network_interfaces() or [])}
    except Exception:
        meta = {}
    out: dict[str, dict] = {}
    for name in set(list(rates.keys()) + list(meta.keys())):
        r = rates.get(name) or {}
        m = meta.get(name) or {}
        out[name] = {
            "rx_bps": r.get("rx_bps"),
            "tx_bps": r.get("tx_bps"),
            "kind": m.get("kind"),
            "is_default": m.get("is_default"),
            "is_virtual": m.get("is_virtual"),
            "speed_mbps": m.get("speed_mbps"),
            "errin": m.get("errin"),
            "errout": m.get("errout"),
            "dropin": m.get("dropin"),
            "dropout": m.get("dropout"),
        }
    return out


def _model_summary_public(runtime, request: Request) -> dict | None:
    """
    模型摘要（/api/status 用；完整信息见 /api/llama/info）。
    远程只读客户端不泄漏完整模型路径（只返回文件名）。
    """
    info = runtime.model_info
    if info is None:
        return None
    return {
        "model_alias": info.get("model_alias"),
        "model_file_name": info.get("model_file_name"),
        "model_ftype": info.get("model_ftype"),
        "parameter_count": info.get("parameter_count"),
        "model_size_bytes": info.get("model_size_bytes"),
        "context_size": info.get("context_size"),
        "training_context_size": info.get("training_context_size"),
        "total_slots": info.get("total_slots"),
        "vision_supported": info.get("vision_supported"),
        "video_supported": info.get("video_supported"),
        "audio_supported": info.get("audio_supported"),
        "build_info": info.get("build_info"),
        "is_sleeping": info.get("is_sleeping"),
    }


def _slot_next_token_objs(s: dict) -> list:
    """next_token 兼容形态 → 候选对象列表（§12-⑤）：对象=[obj]；
    数组=全部 dict 元素（部分构建为数组）；其余=[]。"""
    nt = s.get("next_token")
    if isinstance(nt, dict):
        return [nt]
    if isinstance(nt, list):
        return [i for i in nt if isinstance(i, dict)]
    return []


def _slot_field(s: dict, name: str):
    """Slot 数值字段规范化（§12-⑤）：顶层优先（=0 是合法值——decode 未
    开始，与 collector._update_slot_tps 顶层优先语义一致）；缺失/null/
    非数字（bool/str）回退 next_token 候选对象（数组形态扫描到带该字段
    的首个 dict 元素）；全都缺失 → None（前端 --，不伪造 0）。"""
    v = s.get(name)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    for obj in _slot_next_token_objs(s):
        v = obj.get(name)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
    return None


def _slots_public(runtime) -> list[dict]:
    """Slot 摘要（/api/status 用；完整白名单字段见 /api/llama/slots）。"""
    out = []
    for s in runtime.slots:
        out.append({
            "id": s.get("id"),
            "is_processing": bool(s.get("is_processing")),
            "n_ctx": s.get("n_ctx"),
            "n_prompt_tokens": s.get("n_prompt_tokens"),
            "n_prompt_tokens_cache": s.get("n_prompt_tokens_cache"),
            "n_prompt_tokens_processed": s.get("n_prompt_tokens_processed"),
            # §12-⑤：规范化顶层 n_decoded（顶层/next_token 对象/数组统一解析）
            "n_decoded": _slot_field(s, "n_decoded"),
            "next_token": s.get("next_token"),
        })
    return out


def _gpu_power_total_w(gpu) -> float | None:
    """
    1.6 阶段一·修复8：GPU 总功耗 = live 采集卡中"被监控且功耗可读取"的卡之和。

    与 /api/gpu/status 列表同口径：device_uuids 过滤（空=全部监控）。
    DB-only 陈旧卡（如种子注入/采集中断后的历史行）不计入当前功耗——列表侧
    以每卡 sample_timestamp 标注陈旧；无任何可读取功耗 -> None（UI "不可用"，
    不画 0）。
    """
    if gpu is None or not getattr(gpu, "available", False):
        return None
    monitored = set(getattr(gpu.config.gpu, "device_uuids", None) or [])
    powers = [s.power_draw_w for s in (getattr(gpu, "latest", None) or [])
              if s.power_draw_w is not None
              and (not monitored or s.uuid in monitored)]
    return float(sum(powers)) if powers else None


def _power_percent(draw_w: float | None, limit_w: float | None) -> float | None:
    """GPU 功耗占比 = draw / limit * 100。**只有两个值都存在且 limit > 0 才计算**
    （1.1 语义：缺任一 -> None，绝不显示假数值；UI 显示 --）。"""
    if draw_w is None or limit_w is None or limit_w <= 0:
        return None
    return round(draw_w / limit_w * 100.0, 1)


def _pstate_label(state: int | None) -> str | None:
    """P-state int -> 'P0' 标签（None -> None）。P0 只表示最高性能状态，
    **不**等于 100% 性能（UI tooltip 说明）。"""
    return f"P{state}" if state is not None else None


def _gpu_ecc_payload(gpu, uuid: str) -> dict | None:
    """
    GPU ECC 健康 payload（slow health，60s 周期）。

    - 不支持 ECC 的 GPU（ecc_enabled 未查到 / None）-> None（UI 整个 ECC 区隐藏，
      不显示一排 --）；
    - 支持时返回 {enabled, corrected/uncorrected volatile/aggregate,
      retired_pages_single_bit/double_bit/pending, remapped_rows}；
      细项缺失（如消费卡无 SRAM / 驱动未提供退役页细分）-> 该计数 None。
    """
    if gpu is None or not gpu.available:
        return None
    health = gpu.slow_health.get(uuid)
    if not health or health.get("ecc_enabled") is None:
        return None
    return {
        "enabled": bool(health.get("ecc_enabled")),
        "corrected_volatile": health.get("ecc_corrected_volatile"),
        "corrected_aggregate": health.get("ecc_corrected_aggregate"),
        "uncorrected_volatile": health.get("ecc_uncorrected_volatile"),
        "uncorrected_aggregate": health.get("ecc_uncorrected_aggregate"),
        # Round-4：退役页细分（单比特/双比特/待处理）；None = 该驱动未提供
        "retired_pages_single_bit": health.get("retired_pages_single_bit"),
        "retired_pages_double_bit": health.get("retired_pages_double_bit"),
        "retired_pages_pending": health.get("retired_pages_pending"),
        "remapped_rows": health.get("remapped_rows"),
    }


def _with_derived(row: dict) -> dict:
    """为 daily 行附加派生字段。

    compute_tokens = prompt + output
    logical_tokens = prompt + cached + output
    mtp_accept_rate = accepted / draft * 100（draft 为 0 时为 None）
    """
    out = dict(row)
    out["compute_tokens"] = out["prompt_tokens"] + out["output_tokens"]
    out["logical_tokens"] = out["prompt_tokens"] + out["cached_tokens"] + out["output_tokens"]
    draft = out.get("draft_tokens", 0) or 0
    out["mtp_accept_rate"] = (out.get("accepted_tokens", 0) or 0) / draft * 100.0 if draft > 0 else None
    return out


def _recent_dates(days: int, now: float | None = None) -> list[str]:
    """最近 days 个自然日（含今天）的 'YYYY-MM-DD' 列表，升序。

    AUDIT-ASYNC-005：now 可注入（与 /api/daily 的 cutoff 用同一个
    collector.clock.now()，FakeClock 测试下两条路径日期窗口不再错位）。
    """
    if now is None:
        now = time.time()
    return [local_date(now - i * 86400) for i in range(days - 1, -1, -1)]


def _csv_safe_text(value) -> str:
    """AUDIT-SEC-003：CSV 公式注入缓解——外部文本（GPU 名称/UUID 来自 nvidia-smi）
    以 = + - @ 开头时前置单引号（Excel/LibreOffice 按文本处理，不解析公式）。
    纯数字/日期字段不需要（csv.QUOTE_MINIMAL 已处理 , " 换行）。"""
    s = "" if value is None else str(value)
    if s[:1] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _build_perf_csv_body(rows: list, names: dict) -> bytes:
    """1.4.0 §5：perf_requests 行 -> CSV bytes（UTF-8 BOM；纯函数，可 to_thread）。

    外部文本（request_id/instance_id/server_id/finish/档案名）一律过
    _csv_safe_text（公式注入缓解）；None -> 空单元格（不伪造 0）。"""

    def _iso(ts) -> str:
        if ts is None:
            return ""
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
        except (TypeError, ValueError, OSError):
            return ""

    def _num(v):
        return v if v is not None else ""

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "start_time", "end_time", "start_ts", "duration_s",
        "request_id", "instance_id", "server_id", "profile_id", "profile_name",
        "gen", "finish",
        "prompt_tokens", "prompt_new", "cached_tokens", "output_tokens",
        "prompt_ms", "decode_ms", "decode_tok_s", "first_token_s", "queue_s",
        "drafts_offered", "drafts_accepted", "hit_rate", "pcie_share",
        "ram_blobs", "file_blobs", "file_mb",
        "reasoning_recoveries", "reasoning_repeat_coverage",
    ])
    for r in rows:
        pid = r.get("profile_id")
        writer.writerow([
            _iso(r.get("start_ts")),
            _iso(r.get("end_ts")),
            _num(r.get("start_ts")),
            _num(r.get("duration_s")),
            _csv_safe_text(r.get("request_id")),
            _csv_safe_text(r.get("instance_id")),
            _csv_safe_text(r.get("server_id")),
            _num(pid),
            _csv_safe_text(names.get(pid, "") if pid is not None else ""),
            _num(r.get("gen")),
            _csv_safe_text(r.get("finish")),
            _num(r.get("prompt_tokens")),
            _num(r.get("prompt_new")),
            _num(r.get("cached_tokens")),
            _num(r.get("output_tokens")),
            _num(r.get("prompt_ms")),
            _num(r.get("decode_ms")),
            _num(r.get("decode_tok_s")),
            _num(r.get("first_token_s")),
            _num(r.get("queue_s")),
            _num(r.get("drafts_offered")),
            _num(r.get("drafts_accepted")),
            _num(r.get("hit_rate")),
            _num(r.get("pcie_share")),
            _num(r.get("ram_blobs")),
            _num(r.get("file_blobs")),
            _num(r.get("file_mb")),
            _num(r.get("reasoning_recoveries")),
            _num(r.get("reasoning_repeat_coverage")),
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # utf-8-sig：BOM + UTF-8


def _throughput_window_avg(samples: list[dict]) -> dict:
    """
    选定窗口的**加权平均吞吐**（Round 5 §46-§48）。

    不是对逐样本 prompt_tps/decode_tps 做简单平均（那样每个 5s 样本等权，
    短促 burst 会被稀释/夸大），而是：
      prompt_tps_avg = Δprompt_tokens / Δprompt_seconds
      decode_tps_avg = Δgenerated_tokens / Δpredicted_seconds
    其中 Δ 取窗口内所有样本的 token delta 与 seconds delta 之和。

    - 分母 <= 0（含无秒数推进、全 idle）或分子缺失 -> 该平均为 None（§48，
      绝不返回 0 或 Infinity，也不把"无吞吐"当 0 tok/s 误报）。
    - 仅统计匹配有效样本：token delta > 0 且对应 seconds 非 None（§12 复核轮二：
      会计修正轮 delta<=0 排除——禁负 TPS/无穷大/虚假零速率；分子分母同批）。
    """
    prompt_tok = 0.0
    prompt_sec = 0.0
    decode_tok = 0.0
    decode_sec = 0.0
    has_prompt_tok = False
    has_decode_tok = False
    for s in samples or []:
        dt = s.get("prompt_delta")
        ds = s.get("prompt_seconds")
        # §12 复核轮二④：seconds>0 才计入（seconds=0 的修正轮不得污染分子；
        # 否则 4096/0 与 1024/1 混算 → 5120/1 而非 1024/1）
        if dt is not None and dt > 0 and ds is not None and ds > 0:
            prompt_tok += dt
            prompt_sec += ds
            has_prompt_tok = True
        ot = s.get("output_delta")
        os_ = s.get("predicted_seconds")
        if ot is not None and ot > 0 and os_ is not None and os_ > 0:
            decode_tok += ot
            decode_sec += os_
            has_decode_tok = True
    prompt_avg = (prompt_tok / prompt_sec) if (has_prompt_tok and prompt_sec > 0) else None
    decode_avg = (decode_tok / decode_sec) if (has_decode_tok and decode_sec > 0) else None
    return {
        "prompt_tps_avg": prompt_avg,
        "decode_tps_avg": decode_avg,
        "prompt_seconds": prompt_sec if prompt_sec > 0 else None,
        "predicted_seconds": decode_sec if decode_sec > 0 else None,
    }


def _estimate_poll_sec(samples: list[dict]):
    """中位采样间隔（上中位）——名义采集周期的稳健估计。
    间隔热改（如 2s↔10s）时中位数可能落在任一节奏档，由
    _cadence_analysis 的局部节奏+频次双豁免兜底不误报。"""
    deltas = sorted(b["timestamp"] - a["timestamp"]
                    for a, b in zip(samples, samples[1:])
                    if b["timestamp"] > a["timestamp"])
    if not deltas:
        return None
    return deltas[len(deltas) // 2]


def _cadence_analysis(samples: list[dict]):
    """间隔节奏分析（1.6.0 RC三节）——_throughput_gap_pairs 与
    _downsample_throughput 共用，保证降采样/直通两条路径缺口口径一致。

    返回 (deltas, counts, exempt, thresh, in_rhythm)：
    - deltas：相邻样本次元差（秒）；
    - counts：间隔值频次表；
    - exempt：频次豁免阈值 = max(3, 5%×总间隔数)；
    - thresh：真实缺口间隔阈值 = 3×中位采样周期；
    - in_rhythm：逐间隔的局部节奏标记（双信号 OR）：
      ① run 豁免——连续 ≥3 个相同间隔的最大 run 整段标 True（间隔热改
        2s↔10s 时少数派节奏段即使不足总间隔数 5% 也豁免）；
      ② 局部周期容差（验收④）——每个 delta 与其中位 ±5 邻域中位数比较：
        |d-med| <= max(1.0, 0.25×med) → 局部节奏。真实采集存在调度误差，
        「连续 ≥3 完全相等」在抖动下不成立（9/10/11/10 交替 → run 全为
        长度 1 → 旧版产 ~100 处假缺口）；真实中断（如 2s 海中 60s 洞）
        远超容差，仍标记为缺口。
    """
    n = len(samples)
    deltas = [samples[i]["timestamp"] - samples[i - 1]["timestamp"]
              for i in range(1, n)]
    if not deltas:
        return [], {}, 0, None, []
    poll = _estimate_poll_sec(samples)
    thresh = (poll if poll else 2.0) * 3
    counts: dict = {}
    for d in deltas:
        counts[d] = counts.get(d, 0) + 1
    exempt = max(3, 0.05 * len(deltas))
    in_rhythm = [False] * len(deltas)
    i = 0
    while i < len(deltas):
        j = i
        while j + 1 < len(deltas) and deltas[j + 1] == deltas[i]:
            j += 1
        if j - i + 1 >= 3:
            for k in range(i, j + 1):
                in_rhythm[k] = True
        i = j + 1
    # 验收④：局部周期容差（与 run 豁免 OR）——调度抖动不再依赖完全相等
    nd = len(deltas)
    for i in range(nd):
        if in_rhythm[i]:
            continue
        lo = i - 5 if i >= 5 else 0
        hi = i + 6 if i + 6 <= nd else nd
        window = sorted(deltas[lo:hi])
        med = window[len(window) // 2]
        if abs(deltas[i] - med) <= max(1.0, 0.25 * med):
            in_rhythm[i] = True
    return deltas, counts, exempt, thresh, in_rhythm


def _throughput_gap_pairs(samples: list[dict], known_gaps=None) -> list:
    """1.6.0 RC三节+验收④：原始层真实缺口边界对 [ts_before, ts_after]（直通路径用）。

    真实缺口 = 间隔 > thresh 且 非局部节奏（in_rhythm）且 非频次节奏
    （counts < exempt），或 样本对跨越已知中断记录（known_gaps——data_gaps
    llama/application 源：明确记录优先，节奏豁免也强制断线）。与
    _downsample_throughput 的分段判定同一口径。直通（n≤2000）借此返回
    真实 gaps，前端按 gaps 键精确断线（混合节奏曾误判 120 处断连）。
    """
    deltas, counts, exempt, thresh, in_rhythm = _cadence_analysis(samples)
    if not deltas or thresh is None:
        return []
    pairs = []
    for i, d in enumerate(deltas):
        if ((d > thresh and counts[d] < exempt and not in_rhythm[i])
                or _spans_known_gap(known_gaps,
                                    samples[i]["timestamp"],
                                    samples[i + 1]["timestamp"])):
            pairs.append([samples[i]["timestamp"], samples[i + 1]["timestamp"]])
    return pairs


def _spans_known_gap(known_gaps, ts_before, ts_after) -> bool:
    """1.6.0 验收④：样本对 (ts_before, ts_after) 是否跨越已知中断记录
    [start, end]（data_gaps，llama/application 源）。明确的中断记录优先——
    即使节奏豁免也强制断线。gpu 源缺口不在 live_samples 产生空洞，调用方
    已过滤；查询失败传 None 即可（节奏识别照常）。
    """
    if not known_gaps:
        return False
    for gs, ge in known_gaps:
        if ts_before < ge and ts_after > gs:
            return True
    return False


def _downsample_throughput(samples: list[dict], max_points: int = 2000,
                           known_gaps=None):
    """
    throughput 窗口的 bucket 降采样（纯 Python）——1.6.0 问题2 重写。

    24h / 5s 采集 = ~1.7 万点；折线一次画 ~2000 点足够。分桶规则：
    - 时间戳取桶内第一个；
    - prompt_tps / decode_tps / requests_* / busy_slots 取桶内非空均值
      （速率类：均值是桶内该速率的近似，用于画图即可；**加权平均吞吐**
      另由 _throughput_window_avg 在原始样本上计算，不走降采样，保证精确）；
    - prompt_delta / output_delta / prompt_seconds / predicted_seconds 取桶内
      求和（保持窗口加权平均与 tooltip 计数在降采样后仍一致）。

    假断线修复（问题2：10800→1800 曾产 1799 个假断点）：旧版整条等宽分桶，
    桶内相邻间隔 = bucket×poll 恒大于前端 _gapBreaks 阈值 poll×3 → 全线碎成
    孤立点。新契约（tests/test_throughput_gaps.py 钉扎）：
    - 原始层识别真实缺口：间隔 > 3×中位采样周期（与前端同口径），双节奏
      豁免（RC三节，_cadence_analysis 统一）——局部节奏：连续 ≥3 个相同
      间隔即节奏段（间隔热改 2s↔10s 不误报，少数派节奏段不再因不足总
      间隔 5% 而漏豁免）或 周期容差（验收④：|delta−居中±5 邻域中位| ≤
      max(1s, 25%×中位)——调度抖动 9/10/11/10 不误报）；频次豁免：间隔值
      出现 ≥ max(3, 5%×总间隔数)（交替节奏兜底）；
    - 已知中断记录（验收④）：known_gaps=[(start,end),...]（data_gaps
      llama/application 源、与窗口重叠）——跨越中断边界的样本对即使节奏
      豁免也强制断线（明确记录优先）；
    - 直通（n≤max_points）同样返回真实 gaps——降采样/非降采样语义统一
      （RC三节；旧版直通硬编码 gaps=[]，前端退回启发式误判混合节奏）；
    - 降采样只在真实缺口段内合并、绝不跨缺口；短段（≤bucket）逐点保留
      （单点/短突发保真）；
    - 返回 (points, gaps, meta)：gaps = 输出层段交界的 [ts_before, ts_after]
      对（前端按输出点精确匹配——降采样时不再用间隔阈值猜）；
      meta = {applied, bucket, raw_points, kept}（applied=False 时前端维持
      间隔启发式，向后兼容 /api/live 等未降采样路径）。
    """
    n = len(samples)
    if n <= max_points:
        # RC三节：直通也做真实缺口识别（语义统一——前端按 gaps 键精确
        # 断线，不再退回 poll×3 启发式误判混合节奏为 120 处断连）
        return samples, _throughput_gap_pairs(samples, known_gaps), {
            "applied": False, "bucket": 1, "raw_points": n, "kept": n}
    # RC三节：间隔节奏分析与 _throughput_gap_pairs 同源（局部节奏+频次双豁免）
    deltas, counts, exempt, thresh, in_rhythm = _cadence_analysis(samples)
    avg_fields = ("prompt_tps", "decode_tps", "requests_processing",
                  "requests_deferred", "busy_slots")
    sum_fields = ("prompt_delta", "output_delta", "prompt_seconds",
                  "predicted_seconds")
    bucket = (n + max_points - 1) // max_points
    out: list[dict] = []
    junctions: list[int] = []   # out 中"真实缺口前最后一个点"的下标

    def _emit(seg):
        if len(seg) <= bucket:
            out.extend(seg)          # 短段逐点保留（单点/短突发保真）
            return
        for st in range(0, len(seg), bucket):
            chunk = seg[st:st + bucket]
            merged: dict = {"timestamp": chunk[0]["timestamp"]}
            for f in avg_fields:
                vals = [c[f] for c in chunk if c.get(f) is not None]
                merged[f] = round(sum(vals) / len(vals), 3) if vals else None
            for f in sum_fields:
                vals = [c[f] for c in chunk if c.get(f) is not None]
                merged[f] = (sum(vals) if vals else None)
            out.append(merged)

    seg_start = 0
    for i, d in enumerate(deltas, start=1):
        # 真实缺口 = 间隔超阈值 且 非局部节奏 且 非频次节奏，
        # 或 跨越已知中断记录（验收④：明确记录优先，节奏豁免也强制断线）
        if ((d > thresh and counts[d] < exempt and not in_rhythm[i - 1])
                or _spans_known_gap(known_gaps,
                                    samples[i - 1]["timestamp"],
                                    samples[i]["timestamp"])):
            _emit(samples[seg_start:i])
            junctions.append(len(out) - 1)
            seg_start = i
    _emit(samples[seg_start:])
    gaps = [[out[j]["timestamp"], out[j + 1]["timestamp"]] for j in junctions]
    meta = {"applied": True, "bucket": bucket, "raw_points": n,
            "kept": len(out)}
    return out, gaps, meta


def _throughput_coverage(samples: list[dict], now: float) -> tuple[int, int]:
    """1.6.0 问题5：返回 (span_minutes, coverage_minutes)，区分两种口径。

    - span_minutes：最老→最新样本的分钟跨度（单点=0，空=0）。
    - coverage_minutes：真实数据存在时长 = min(分钟桶数, 整跨度+1)
      （RC三节：自然分钟桶计数把两端不足整分钟的 partial 桶多算一个——
      5 分钟连续数据曾虚报 available_minutes=6；单个陈旧点=1；空库=0）。

    旧版以「最老样本→now」的跨度冒充可用时长：空库 max(1,0)=1 假装
    可用，59 分钟前的单个陈旧点即宣称覆盖 ~60 分钟（采集已停也不知情）。
    """
    if not samples:
        return 0, 0
    oldest = samples[0]["timestamp"]
    newest = samples[-1]["timestamp"]
    span = max(0, int(round((newest - oldest) / 60)))
    buckets = len({int(s["timestamp"]) // 60 for s in samples})
    cover = min(buckets, max(0, int((newest - oldest) // 60)) + 1)
    return span, cover


def _summary_shape(prompt: int, cached: int, output: int) -> dict:
    """summary 的统一字段形状（含派生字段）。"""
    return {
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "output_tokens": output,
        "compute_tokens": prompt + output,
        "logical_tokens": prompt + cached + output,
    }


def _attention_rank(sev: str) -> int:
    """Attention 排序权重：Error(0) > Warning(1) > Info(2)（同级保持输入序）。"""
    return {"error": 0, "warning": 1, "info": 2}.get(sev, 3)


def build_attention_items(items: list[dict]) -> dict:
    """
    「需要关注」聚合（Round-6 §需要关注）：**只消费**各模块已产出的可靠状态
    （service/gpu/system/integrity 域在端点内组装成 item 列表传入），本函数
    只做排序与截断，不重新发明健康判断。

    - 排序：severity Error > Warning > Info；同级保持传入顺序（各域组装顺序）；
    - 截断：最多返回 3 条（items[:3]），total_count 为全量条数，
      remaining = max(0, total - 3)（UI 显示「还有 N 项 查看监控历史 →」）。
    每项形如 {key, severity("error"/"warning"/"info"), title, subtitle}。
    """
    ordered = sorted(items, key=lambda it: _attention_rank(it.get("severity", "info")))
    shown = ordered[:3]
    total = len(ordered)
    return {
        "items": shown,
        "total_count": total,
        "remaining": max(0, total - 3),
        "hidden": total == 0,  # 0 项 -> 前端整块 display:none
    }


def _base_address_public(metrics_url: str) -> str:
    """
    从完整 metrics 地址（如 http://127.0.0.1:9091/metrics）提取公开展示的基础地址
    （127.0.0.1:9091）：去 scheme、去 path。失败时回退为原始串去 scheme。
    Overview 服务卡只展示 host:port（§服务卡地址），/metrics 走 tooltip。
    """
    s = metrics_url or ""
    low = s.lower()
    for pre in ("http://", "https://"):
        if low.startswith(pre):
            s = s[len(pre):]
            break
    slash = s.find("/")
    if slash != -1:
        s = s[:slash]
    return s


def _overview_tps_display(value, online: bool, metric_supported: bool) -> dict:
    """
    TPS 展示语义（Round-6 §推理状态：绝不混淆「0」与「不可用」）：
    - 离线 -> {value: None, display: "unavailable", tip: None}；
    - 在线且指标受支持（collector 已上报该 counter，即使本轮无 delta -> 空闲）
      -> 空闲显示 0：{value: 0.0, display: "idle", tip: "当前无对应推理活动"}；
    - 在线但指标不受支持（旧版 llama.cpp 无该 counter）-> unavailable。
    value 非 None（真实速率）-> display "active"。
    """
    if not online:
        return {"value": None, "display": "unavailable", "tip": None}
    if value is not None:
        return {"value": value, "display": "active", "tip": None}
    if not metric_supported:
        return {"value": None, "display": "unavailable", "tip": None}
    return {"value": 0.0, "display": "idle", "tip": "当前无对应推理活动"}


_OV_TPS_ZERO_STREAK_LIMIT = 5


def _ov_tps_display_with_streak(
    streak_state: dict, field: str, value,
    online: bool, metric_supported: bool,
) -> dict:
    """
    TPS 显示 + 连续 5 次零值滞后（1.3.4，与 5 次失败离线容忍同哲学）：
    value 掉到 None/0 时不立即翻成「0 t/s 当前无对应推理活动」——
    连续观测不足 5 轮时保持最近一次活跃值；第 5 次连续零/缺失才切 idle 0。
    正值出现立即恢复 active 并清零计数；启动无历史时直接 idle（无可保持值）。
    单点抖动/短暂空窗（如 thinking 阶段输出 counter 暂停增长）不再闪 0。
    """
    st = streak_state.setdefault(field, {"streak": 0, "last": None, "last_ts": None})
    if not online:
        st["streak"] = 0
        return _overview_tps_display(None, False, metric_supported)
    if value is not None and value > 0:
        st["streak"] = 0
        st["last"] = value
        st["last_ts"] = time.monotonic()
        return _overview_tps_display(value, True, True)
    st["streak"] += 1
    if st["streak"] < _OV_TPS_ZERO_STREAK_LIMIT and st["last"] is not None:
        # 保持最近活跃值（显示上延续最后已知速率，绝不假 0）
        return _overview_tps_display(st["last"], True, True)
    d = _overview_tps_display(None, True, metric_supported)
    # 1.6 步骤三：空闲时附带「上次速度 + 距今时间」——前端副标「上次 X tok/s · N 前」，
    # 空闲语义不被抹掉（0 仍是 0），但用户能看到上一次活跃速率与时刻
    if st.get("last") is not None and st.get("last_ts") is not None:
        d["last_value"] = st["last"]
        d["last_seconds_ago"] = round(max(0.0, time.monotonic() - st["last_ts"]), 1)
    return d


def _strata_realtime_tps(collector, kind: str):
    """
    Strata 实时 TPS（1.3.4；1.3.6 §9/§24 来源优先级升级）：

    - state=reading（Prompt 处理中）-> Prompt 速率：首选 Telemetry
      rates.prefill_tok_s（§24：当前引擎速率首选 Telemetry），回退
      metrics.live.prefill_tok_s_mean（报告的平均速度，§12——不是瞬时值，
      但它是 Prefill 期间唯一可靠的速率口径）；
    - state=generating/active_unknown_phase/unknown（生成/thinking）->
      Decode 速率：首选 Telemetry rates.answer_tok_s（引擎报告，通常
      2s 窗口，§9-A），回退 metrics.live.tok_s；
    - 无活动/无速率 -> None（调用方回退 DB 样本；显示层三态处理）。

    注意：这里是"当前引擎速率"；服务整体实时输出吞吐用
    aggregate_output_tps（Telemetry Counter 差分，§9-C/§10），
    请求平均用 tok_s_mean（§9-B）——三者口径不同，禁止简单平均。
    """
    act = getattr(collector, "activity_state", None) or {}
    if not act.get("active"):
        return None
    # 1.3.7 S2：当前引擎速率必须有强佐证（Telemetry/Metrics 信号或
    # authoritative 置信）才采信。仅弱 status.busy 旗标（或无信号
    # unknown）时引擎速率大概率陈旧（并无请求在跑），不得冒充当前
    # TPS——回退 DB 窗口样本由调用方按既有语义处理（§31）。
    _src = str(act.get("source") or "")
    if not ("strata.telemetry" in _src or "strata.metrics" in _src
            or act.get("confidence") == "authoritative"):
        return None
    state = act.get("state")
    live = getattr(collector, "live", None) or {}
    rates = (collector.engine_rates()
             if hasattr(collector, "engine_rates") else {})
    if kind == "prompt":
        if state != "reading":
            return None
        v = rates.get("prefill_tok_s")
        return v if v is not None else live.get("prefill_tok_s_mean")
    if state in ("generating", "active_unknown_phase", "unknown"):
        v = rates.get("answer_tok_s")
        return v if v is not None else live.get("tok_s")
    return None


def _strata_db_fallback_allowed(collector) -> bool:
    """
    1.3.6（§8/§26/§31）：DB 窗口样本兜底是否允许。

    1.3.5 语义：DB 窗口值仅作 /metrics 不可用时兜底。1.3.6 §10 起
    live_samples.decode_tps 优先写引擎实时速率——请求完成后若采集器已
    确认新鲜空闲（activity.active=False，unified_activity 只由新鲜明确
    空闲证据产生该值），DB 里的旧正速率绝不能再冒充当前吞吐（否则陈旧
    样本会持续制造虚假「活跃」，违反 §31）。活动未知/活跃/过渡
    （/metrics 不可用、信号过期等）时保持 1.3.5 兜底语义——保留最后
    成功数据并配合 source_health/新鲜度展示数据延迟（§26）。
    """
    act = getattr(collector, "activity_state", None) or {}
    return act.get("active") is not False


def _require_loopback(request: Request) -> None:
    """
    Phase 10 安全加固：高权限本地操作（改配置/清数据/备份/注册表/退出/开文件夹）
    只允许 loopback（127.0.0.1 / ::1）访问——用户把 web.host 改成 0.0.0.0 后，
    局域网仍可读 dashboard，但不能触发修改类 API。

    判断用实际 socket 地址 request.client.host（不信任 X-Forwarded-For：
    本阶段没有反向代理认证机制）。只读 API 不受限。
    """
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="local-only endpoint")


def _client_is_loopback(request: Request) -> bool:
    """客户端是否本机（127.0.0.1 / ::1）。只读端点据此决定泄露多少本地信息。"""
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1")


def _basename_any(path) -> str:
    """兼容 Windows/Linux 两种分隔符的文件名提取（1.6 审查修复）。

    Path(...).name 在 Linux 上不拆分反斜杠（"C:\\Models\\x.gguf" 会整串
    泄漏给远程客户端）；model_path / 配置路径 / 数据库路径的远程脱敏
    统一走这里。
    """
    return str(path or "").replace("\\", "/").rsplit("/", 1)[-1]


def _expose_path(request: Request, full: str) -> str:
    """
    本地系统路径的远程泄露防护（Phase 10 补强）：
    - 本机客户端（loopback）-> 返回完整路径（设置页需要显示数据库/配置文件位置）；
    - 远程只读客户端（web.host=0.0.0.0 后局域网可达）-> 只返回文件名 basename，
      不泄漏 Windows 用户名 / %LOCALAPPDATA% 目录结构。
    只读端点（/api/status、/api/data/info）据此收敛，修改类端点仍走 _require_loopback。
    """
    if _client_is_loopback(request):
        return full
    return _basename_any(full)


def build_app(
    db: Database,
    collector: MetricsCollector,
    loaded: LoadedConfig | None = None,
    gpu: GpuCollector | None = None,
    app_state: AppIntegrationState | None = None,
    update_service: UpdateService | None = None,
    runtime: "LlamaRuntimeCollector | None" = None,
    system: "SystemCollector | None" = None,
    sensors: "HardwareSensorProvider | None" = None,
) -> FastAPI:
    """
    创建 FastAPI 应用。db / collector / gpu / loaded / app_state 注入，便于测试指向
    临时数据库、注入固定 metrics 文本 / GPU runner / 配置状态（见 tests/）。

    gpu 为 None（测试）时 GPU 相关 API 返回 available=false，不影响其他功能。
    app_state 为 None（浏览器模式 / 测试）时 /api/app/* 返回降级值，不影响其他功能。
    update_service 为 None（测试/浏览器模式）时创建默认 UpdateService；测试可注入
    带 MockTransport 客户端 / 固定 installation_mode 的实例（Phase 13）。

    1.1.0：runtime（llama Health/Model/Slot）/ system（CPU/内存/磁盘/网络）/
    sensors（高级硬件传感器）均为可选注入——None（测试/浏览器模式）时相应
    API 返回 available=false / 降级值，**绝不影响** Token 采集与其他功能
    （四个 Collector 故障隔离）。
    """
    if update_service is None:
        update_service = UpdateService(
            db=db,
            get_config=(lambda: loaded.config if loaded is not None else None),
            config_path=(lambda: loaded.path if loaded is not None else None),
            request_exit=(
                (lambda: app_state.request_exit())
                if (app_state is not None and app_state.request_exit is not None)
                else None
            ),
            is_background=(
                (lambda: bool(app_state.background)) if app_state is not None else (lambda: False)
            ),
        )

    # 1.3.3 /api/realtime：llama.cpp 平均吞吐窗口结果的 2s 节流缓存
    #（1s 轮询不重复查库；strata 用官方会话平均，不经过这里）
    _realtime_avg_cache: dict = {"at": 0.0, "decode": None, "prompt": None}

    def _refresh_app_state() -> None:
        """
        每轮采集后在事件循环线程刷新 app_state.runtime（托盘 / /api/status 复用，
        不额外起线程查库；DB 读取与采集同线程，遵守单连接不变量）。
        """
        if app_state is None:
            return
        try:
            snapshot = collector.last_snapshot
            online = bool(snapshot and snapshot.get("online")) if snapshot else None
            gpu_available = bool(gpu is not None and gpu.config.gpu.enabled and gpu.available)
            gpu_count = len(gpu.detected) if gpu_available else 0
            app_state.runtime.update(
                llama_online=online,
                gpu_available=gpu_available,
                gpu_count=gpu_count,
                today_logical_tokens=db.get_today_logical_tokens(),
                # 1.6 项2：托盘"最近成功采样"+ 服务身份（切换归零后托盘
                # 读到 None 自然显示空）
                last_success_at=getattr(collector, "last_success_at", None),
                service_identity=(getattr(collector, "_identity", None)
                                  or getattr(collector, "server_id", None)),
            )
        except Exception:
            logger.exception("刷新应用状态失败（不影响采集）")

    # ---- Phase 11：备份管理器（备份 I/O 走 to_thread；元数据在本事件循环线程写） ----
    cfg_backup = loaded.config.backup if loaded is not None else None
    backup_mgr = BackupManager(
        db_path=db.path,
        backups_dir=_backups_dir(),
        keep_count=(cfg_backup.keep_count if cfg_backup else 14),
    )
    auto_backup_enabled = bool(cfg_backup.automatic) if cfg_backup else True
    auto_backup_interval_h = cfg_backup.interval_hours if cfg_backup else 24.0

    # ---- 1.5.0 阶段二：运行时配置管理器（PUT /api/config 事务化提交 + 热生效） ----
    # 订阅者 = 各采集器的 apply_config_update（快照属性刷新）；gpu/system/sensors/
    # runtime 活读 config，重绑引用即可。backup.automatic/interval_hours 在备份
    # 循环内活读（见 _backup_periodic），backup.keep_count 在 PUT 端点热更实例属性。
    config_manager = RuntimeConfigManager(loaded, db=db) if loaded is not None else None
    if config_manager is not None:
        for _sub in (collector, gpu, runtime, system, sensors):
            config_manager.add_subscriber(_sub)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # ---- 启动（Phase 11 顺序：DB 健康检查 -> 重启缺口检测 -> 首采 -> 服务） ----
        # 1) quick_check（比 integrity_check 快）：损坏 -> protective mode（只读，
        #    禁修改类写、禁采集写循环），绝不自动删库/重建
        try:
            ok, detail = db.quick_check()
            if ok:
                # Phase 12：_connect 的 schema 版本检查可能已置 incompatible
                # （数据库由更新版本创建）——此时 quick_check 仍通过，不得覆盖
                if db.health == "incompatible":
                    logger.info("数据库 quick_check 通过，但 schema 版本更新（只读 incompatible 模式）")
                else:
                    db.set_health("healthy", None)
                    logger.info("数据库 quick_check 通过（schema v%s）", db.journal_mode)
            else:
                db.set_health("corrupt", detail)
                logger.error("数据库 quick_check 失败（protective mode，只读）: %s", detail)
                db.record_event("database_integrity_error", "error", "database",
                                {"detail": detail}, now=default_clock.now())
        except Exception as exc:
            db.set_health("unavailable", repr(exc))
            logger.error("数据库 quick_check 异常: %r", exc)
        # 2) monitor_start 事件 + monitor_restart 缺口检测（上一进程断档）
        try:
            collector.maybe_note_restart_gap()
            db.record_event("monitor_start", "info", "collector",
                            {"poll_interval_seconds": collector.interval},
                            now=default_clock.now())
        except Exception:
            logger.warning("记录 monitor_start 事件失败", exc_info=True)
        # 3) 启动：立即采集一次 —— 程序首次运行在这一刻建立 baseline；
        #    corrupt/unavailable 时仍采集（供 UI 展示状态）但不落盘（见 collect_once 的
        #    db.health 检查）；保证应用就绪时 /api/status 已有数据
        await collector.collect_once()
        # 1.3.3：首轮完整采集后启动分层多任务（旧 _periodic 单循环退役）：
        # - HOT 1s：strata=/metrics；llama=/metrics+/slots 并行（独立超时/故障隔离）；
        # - WARM 2s：DB 落库（llama）/ DB 落库 + status/slots/health 节流（strata）；
        # - COLD：低频端点独立 single-flight 后台任务（strata histo/v1status/metadata；
        #   llama /health /props /models /lora /router /SSE 由 runtime 子任务承担）。
        collector.start()

        # 1.5.0 阶段三：后端任务统一注册表（审计 + 运行时控制；
        # AUDIT_1.5.0 §3.4 C3/C4）。注册表纯记账——任何注册失败都不影响
        # 采集主路径（全部 try/except 包裹）。
        scheduler_registry = BackendScheduler()
        app.state.scheduler = scheduler_registry
        try:
            # collector（llama 或 strata 后端）内部调度器惰性注册
            scheduler_registry.add_provider(collector.public_scheds)
        except Exception:
            logger.warning("注册 collector 调度器 provider 失败（审计不完整）",
                           exc_info=True)

        # on_hot_round：每 HOT 轮完成后同步 online 状态给 runtime + 刷新 app_state
        #（app_state 含一次轻量 DB 读，节流到 2s——1s HOT 循环不逐秒查库 §33）
        _app_state_throttle = {"mono": 0.0}

        def _on_hot_round(_snap: dict) -> None:
            if runtime is not None:
                try:
                    runtime.set_metrics_online(
                        bool((collector.last_snapshot or {}).get("online")))
                except Exception:
                    pass
            now_mono = default_clock.monotonic()
            if now_mono - _app_state_throttle["mono"] >= 2.0:
                _app_state_throttle["mono"] = now_mono
                _refresh_app_state()

        try:
            collector.on_hot_round = _on_hot_round
        except Exception:
            pass
        if gpu is not None and gpu.config.gpu.enabled:
            await gpu.poll_once()
        # 1.1：启动 system / sensors / runtime（故障隔离：任何失败不影响 Token 采集）
        if system is not None:
            try:
                system.inventory = system.read_inventory()  # 静态库存：启动读一次
            except Exception:
                logger.warning("系统静态库存读取失败（不影响基础监控）", exc_info=True)
        if sensors is not None:
            sensors.start()
        _refresh_app_state()

        # 1.3.3：主采集任务句柄（shutdown 兼容路径）。采集循环本身由 collector
        # 内部分层多任务驱动（start() 已调用）；本 supervisor 任务在 HOT 任务
        # 结束时结束，仅作为既有 `app.state.collector_task` 取消路径的锚点。
        async def _collector_supervisor() -> None:
            t = getattr(collector, "_hot_task", None)
            if t is not None:
                await t

        app.state.collector_task = asyncio.create_task(_collector_supervisor())
        scheduler_registry.register_oneshot(
            "collector-supervisor", "collector", app.state.collector_task)

        # 1.6.0 验收⑤：事件循环滞后监视——每轮 sleep(0.1) 实测流逝时间，
        # 差值 = 该窗口内 loop 被阻塞的毫秒数（同步计算/GC/子进程都会现形）；
        # 环形缓冲保留最近 600 样本（≈60s），经 /api/_diag/looplag 暴露。
        app.state.looplag = {"max_ms": 0.0, "over_50ms": 0, "over_200ms": 0,
                             "samples": 0, "last": []}

        async def _looplag_monitor() -> None:
            st = app.state.looplag
            while True:
                t0 = time.perf_counter()
                await asyncio.sleep(0.1)
                lag = (time.perf_counter() - t0 - 0.1) * 1000
                st["samples"] += 1
                if lag > st["max_ms"]:
                    st["max_ms"] = round(lag, 1)
                if lag > 50:
                    st["over_50ms"] += 1
                if lag > 200:
                    st["over_200ms"] += 1
                st["last"].append((round(time.time(), 2), round(lag, 1)))
                if len(st["last"]) > 600:
                    del st["last"][:len(st["last"]) - 600]

        app.state.looplag_task = asyncio.create_task(_looplag_monitor())

        # 1.1：System 采集任务（独立循环，每 poll_interval_seconds 一轮；故障隔离）
        # 1.5.0 阶段三：裸 while+sleep 转 DeadlineScheduler + 注册表
        # （deadline 锚定/single-flight/overrun 诊断；异常由注册表双保险
        # 包装记录 last_error/consecutive_failures，循环不退出）。
        system_task = None
        if system is not None and system.enabled:
            sys_entry = None

            async def _system_work() -> None:
                # 配置热更保真：原裸循环每轮活读 poll_interval_seconds——
                # 这里每轮开始同步调度器间隔（set_interval 下轮生效）。
                if sys_entry is not None and sys_entry.sched is not None:
                    want = float(system.config.system.poll_interval_seconds)
                    if want != sys_entry.sched.interval:
                        sys_entry.sched.set_interval(want)
                # 同步 GPU 功耗（1.6 阶段一·修复8：与 /api/gpu/status 列表同
                # 口径——只计"被监控（device_uuids）且功耗可读取"的 live 卡；
                # GPU 无数据 -> None，UI 显示"不可用"而非 0W）
                if gpu is not None:
                    system.set_gpu_power_total(_gpu_power_total_w(gpu))
                # 同步高级传感器（provider 不可用时字段保持 None -> UI 显示 --）
                if sensors is not None:
                    snap = sensors.snapshot()
                    system.set_advanced_sensor_values(
                        {"cpu_temperature_c": snap["cpu_temperature_c"],
                         "cpu_package_power_w": snap["cpu_package_power_w"]},
                        fans=snap["fans"], all_sensors=snap["sensors"],
                        available=(snap["state"] == "available"),
                    )
                # AUDIT-1.1.1 REL-1111-001：阻塞的 psutil 采样在 to_thread，
                # 事件循环不再被每 2s 的 10~50ms WMI 调用周期性卡住
                await system.poll_once_async()

            sys_entry = scheduler_registry.start_loop(
                "system-poll", "system",
                float(system.config.system.poll_interval_seconds), _system_work)
            system_task = sys_entry.task
            # A7（1.5.0 阶段四）：启动即采——DeadlineScheduler 首轮等一个周期
            # （scheduling.py run() deadline=now+interval），不补这一次的话启动后
            # 首个 interval 内 /api/system/status 全 null（GPU 有启动即 poll_once，
            # 此前不对称）。复用 _system_work 保证 GPU 功耗/传感器同步同路径。
            try:
                await _system_work()
            except Exception:
                logger.warning("系统启动即采失败（不影响后续周期）", exc_info=True)

        # 1.1：llama Runtime 采集任务（1.3.3：/health /props /v1/models /lora /router
        # /SSE 独立子任务；/slots 由主采集器 HOT PATH 1s 提供，runtime 镜像）
        runtime_task = None
        if runtime is not None:
            runtime.set_metrics_online(bool((collector.last_snapshot or {}).get("online")))
            # 1.3.3：/slots 提升到主采集器 HOT PATH（1s 并行 /metrics）——
            # 注入主采集器引用，runtime 优先镜像其新鲜 slots（避免重复后端请求）
            try:
                runtime.metrics_collector = collector
            except Exception:
                pass
            # 1.3.2：Router 模型变化 -> 主采集器 /metrics 查询参数
            # （model=<id>&autoload=false；只读，绝不自动加载）
            try:
                runtime.on_router_model_change = lambda m: collector.set_router_model(m)
            except Exception:
                pass
            runtime_task = asyncio.create_task(runtime.run())
            # 1.5.0 阶段三：runtime 子任务调度器（health/slots/props/router/lora）
            try:
                scheduler_registry.add_provider(runtime.public_scheds)
            except Exception:
                logger.warning("注册 runtime 调度器 provider 失败（审计不完整）",
                               exc_info=True)

        gpu_task = None
        if gpu is not None and gpu.config.gpu.enabled:
            # 1.5.0 阶段三：裸 while+sleep 转 DeadlineScheduler + 注册表
            gpu_entry = None

            async def _gpu_work() -> None:
                # GPU 独立循环：周期与 llama.cpp metrics 分别配置（config.gpu）；
                # 每轮活读配置同步间隔（热更保真，原裸循环语义）
                if gpu_entry is not None and gpu_entry.sched is not None:
                    want = float(gpu.config.gpu.poll_interval_seconds)
                    if want != gpu_entry.sched.interval:
                        gpu_entry.sched.set_interval(want)
                await gpu.poll_once()

            gpu_entry = scheduler_registry.start_loop(
                "gpu-poll", "gpu",
                float(gpu.config.gpu.poll_interval_seconds), _gpu_work)
            gpu_task = gpu_entry.task

        # 4) 自动备份后台任务：每 CHECK_INTERVAL 秒检查一次是否到期（只 stat 文件，
        #    开销可忽略）；到期才真正备份（to_thread 不阻塞事件循环）。
        #    1.5.0 阶段二：任务恒创建，automatic/interval_hours 循环内活读
        #    （启用/停用自动备份与改间隔即时生效，无需重启）。
        #    1.5.0 阶段三：裸 while+sleep 转 DeadlineScheduler + 注册表；
        #    AUDIT-DB-002 退避改为 set_interval 热切换（语义等价：失败后
        #    下一轮等 1h，恢复后回 CHECK_INTERVAL_SECONDS）。
        consecutive_failures = 0
        backup_entry = None

        async def _backup_work() -> None:
            nonlocal consecutive_failures
            cfg_b = loaded.config.backup if loaded is not None else None
            if cfg_b is not None and not cfg_b.automatic:
                return  # 1.5.0 阶段二：自动备份已停用（热生效）
            interval_h = cfg_b.interval_hours if cfg_b is not None else auto_backup_interval_h
            try:
                if await asyncio.to_thread(backup_mgr.is_due, interval_h):
                    result = await asyncio.to_thread(backup_mgr.create_backup, "automatic")
                    if result.success:
                        if consecutive_failures > 0:
                            logger.info("自动备份恢复（此前连续失败 %d 次）", consecutive_failures)
                        consecutive_failures = 0
                        db.record_backup("automatic", result.path, result.size,
                                         result.verified, success=True,
                                         now=default_clock.now())
                        db.record_event("backup_created", "info", "backup",
                                        {"path": result.path, "type": "automatic",
                                         "rotated": result.rotated},
                                        now=default_clock.now())
                    else:
                        consecutive_failures += 1
                        db.record_backup("automatic", result.path, None, False,
                                         success=False, now=default_clock.now())
                        db.record_event("backup_created", "error", "backup",
                                        {"path": result.path, "type": "automatic",
                                         "error": result.error},
                                        now=default_clock.now())
            except Exception:
                consecutive_failures += 1
                logger.warning("自动备份任务异常（不影响采集）", exc_info=True)
            # 间隔热切换（AUDIT-DB-002）：失败状态变化 -> set_interval 下轮生效
            want = CHECK_INTERVAL_SECONDS if consecutive_failures == 0 else 3600
            if backup_entry is not None and backup_entry.sched is not None \
                    and backup_entry.sched.interval != want:
                backup_entry.sched.set_interval(want)

        backup_entry = scheduler_registry.start_loop(
            "backup-check", "backup", CHECK_INTERVAL_SECONDS, _backup_work)
        backup_task = backup_entry.task

        # 5) Phase 13：自动更新检查（§69）——1.5.0 A20：周期循环（旧实现只在
        #    启动 5s 后查一次，长运行进程除非手动触发否则永不复查）。
        #    should_auto_check 纯读无副作用（check_enabled 且距上次检查 >=
        #    check_interval_hours 才访问 GitHub）；60s 轮询成本可忽略；
        #    网络错误绝不影响监控。
        async def _update_auto_check() -> None:
            try:
                await asyncio.sleep(5.0)  # 等应用就绪（DB/采集/健康检查完成）
                while True:
                    try:
                        if update_service.should_auto_check():
                            await update_service.check(manual=False)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.warning("自动更新检查失败（不影响监控）", exc_info=True)
                    # 小步休眠：check_interval_hours 热改快速生效、关闭响应快
                    await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("自动更新检查任务异常退出（不影响监控）", exc_info=True)

        update_task = asyncio.create_task(_update_auto_check())
        scheduler_registry.register_oneshot(
            "update-auto-check", "update", update_task)

        if runtime is not None:
            app.state.runtime = runtime
        if system is not None:
            app.state.system = system
        if sensors is not None:
            app.state.sensors = sensors

        yield
        # ---- 关闭：优雅停止 ----
        if update_task is not None:
            update_task.cancel()
            try:
                await update_task
            except asyncio.CancelledError:
                pass
        if backup_task is not None:
            backup_task.cancel()
            try:
                await backup_task
            except asyncio.CancelledError:
                pass
        # 1.3.3：停止分层采集任务（HOT/WARM/COLD 全部取消；幂等——
        # collector.aclose 会再次调用，双保险）
        try:
            await collector.stop_tasks()
        except Exception:
            pass
        app.state.collector_task.cancel()
        try:
            await app.state.collector_task
        except asyncio.CancelledError:
            pass
        if getattr(app.state, "looplag_task", None) is not None:
            app.state.looplag_task.cancel()
            try:
                await app.state.looplag_task
            except asyncio.CancelledError:
                pass
        if gpu_task is not None:
            gpu_task.cancel()
            try:
                await gpu_task
            except asyncio.CancelledError:
                pass
        # 1.1：停止 system / runtime / sensors（优雅终止，不留孤儿进程/线程）
        if runtime_task is not None:
            runtime_task.cancel()
            try:
                await runtime_task
            except asyncio.CancelledError:
                pass
            try:
                await runtime.aclose()
            except Exception:
                pass
        if system_task is not None:
            system_task.cancel()
            try:
                await system_task
            except asyncio.CancelledError:
                pass
            try:
                system.shutdown()
            except Exception:
                pass
        if sensors is not None:
            try:
                sensors.stop()  # 优雅终止 Bridge（关 stdin -> 宽限 -> Terminate）
            except Exception:
                logger.warning("停止硬件传感器 provider 失败", exc_info=True)
        collector.shutdown()  # Phase 11：落未结束缺口 + monitor_stop 事件
        await collector.aclose()  # 关闭跨轮复用的 HTTP 客户端（幂等）
        db.checkpoint("PASSIVE")  # Phase 11：graceful shutdown 前 WAL 落盘（不用 TRUNCATE 高频）
        db.close()

    # AUDIT-SEC-005：production 关闭 /docs、/openapi.json、/redoc（完整 API 清单
    # 公开只是信息面暴露；写操作本就 loopback-only，无权限升级，但没必要留着）
    app = FastAPI(title="TokenMonitor", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    # 1.5.0 D3：响应压缩——JSON API 载荷大且高度重复（长数值列/重复字段名），
    # GZip 6 级典型压到 10-15%；minimum_size=1024 跳过小响应（压缩开销大于
    # 收益）。静态文件只压一次，浏览器按 ETag 缓存。
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    # 前端静态文件（/static/echarts.min.js、/static/index.html 等）
    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    # 16D：静态文件强制 revalidate（no-cache + ETag）。
    # FastAPI StaticFiles 不带 Cache-Control，浏览器会启发式缓存旧 JS/CSS ——
    # 原地升级便携版后新 app.js 配旧 formatters.js 会报 "F.formatClock is not a function"。
    # no-cache 不增加流量（ETag 304），只保证导航后必向服务端校验。
    # 1.3.3：实时 API 强制 no-store（spec §20）——1s 轮询数据绝不允许被浏览器
    # 缓存（缓存了 /api/realtime 就等于"实时"数据停更）；no-store 连中间代理
    # 缓存也禁止。
    _NO_STORE_PATHS = (
        "/api/realtime", "/api/status", "/api/runtime",
        "/api/llama/slots", "/api/strata/live",
    )

    @app.middleware("http")
    async def _static_no_cache(request, call_next):
        response = await call_next(request)
        if (request.url.path == "/" or request.url.path.startswith("/static/")) and \
                "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-cache"
        elif request.url.path in _NO_STORE_PATHS:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        """Dashboard 首页（static/index.html）。"""
        index_file = _STATIC_DIR / "index.html"
        if not index_file.is_file():
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="static/index.html 不存在")
        return FileResponse(index_file, media_type="text/html")

    # ---- 1.5.0 阶段三：后端任务调度器审计/运行时控制（AUDIT_1.5.0 §3.4） ----

    @app.get("/api/scheduler/audit")
    async def api_scheduler_audit() -> dict:
        """
        后端任务审计快照（spec §四 阶段三 要求 8）。

        每任务：name/category/kind/interval_ms/paused/runs/last_run_at/
        last_error/consecutive_failures/task_state + diagnostics
        （round_count/last_duration_s/overrun/overrun_count/interval_changes）。
        """
        registry = getattr(app.state, "scheduler", None)
        if registry is None:
            return {"generated_at": None, "task_count": 0,
                    "paused_count": 0, "tasks": []}
        return registry.audit()

    @app.post("/api/scheduler/tasks/{name}/interval")
    async def api_scheduler_set_interval(name: str, payload: dict) -> dict:
        """热改任务间隔（下轮生效）。非法值 -> 400；未知/不可控任务 -> 404。"""
        from fastapi import HTTPException

        registry = getattr(app.state, "scheduler", None)
        seconds = payload.get("interval_s")
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0:
            raise HTTPException(status_code=400, detail="interval_s 必须为正数")
        if registry is None or not registry.set_interval(name, float(seconds)):
            raise HTTPException(status_code=404, detail=f"任务不存在或不可控: {name}")
        return {"ok": True, "name": name, "interval_s": float(seconds)}

    @app.post("/api/scheduler/tasks/{name}/pause")
    async def api_scheduler_pause(name: str) -> dict:
        """暂停任务调度（in-flight 轮正常结束；恢复前不执行后续轮）。"""
        from fastapi import HTTPException

        registry = getattr(app.state, "scheduler", None)
        if registry is None or not registry.pause(name):
            raise HTTPException(status_code=404, detail=f"任务不存在或不可控: {name}")
        return {"ok": True, "name": name, "paused": True}

    @app.post("/api/scheduler/tasks/{name}/resume")
    async def api_scheduler_resume(name: str) -> dict:
        """恢复任务调度（以 now+interval 重锚，暂停期不计入追赶）。"""
        from fastapi import HTTPException

        registry = getattr(app.state, "scheduler", None)
        if registry is None or not registry.resume(name):
            raise HTTPException(status_code=404, detail=f"任务不存在或不可控: {name}")
        return {"ok": True, "name": name, "paused": False}

    @app.get("/api/realtime")
    async def api_realtime() -> dict:
        """
        1.3.3 前端实时主入口（spec §12/§21/§22）：一次调用拿到驱动性能页
        "当前状态"区块所需的全部高频数据——activity / 吞吐（实时 vs 平均）/
        请求与槽位 / token 进度 / 新鲜度 / 端点健康诊断。

        - 由采集器 HOT PATH（~1s）内存态直接组装，**不查历史库、不做聚合**
          （§24/§33：1s 轮询不打 SQLite）；唯一例外：llama.cpp 的平均吞吐
          用最近 5 分钟 live_samples 窗口加权平均（§7：实时 vs 平均必须区分），
          窗口极小（~150 行）且 2s 节流缓存；
        - 严格 0-vs-null：不支持/缺失字段 = null，绝不假 0；
        - sequence + freshness.sample_timestamp 供前端竞态防护（§23：
          旧响应不得覆盖新响应）；
        - Cache-Control: no-store（§20 中间件）。
        """
        payload = collector.realtime_payload()
        payload["sequence"] = getattr(collector, "sequence", 0)
        # 平均吞吐（llama：DB 5 分钟窗口加权平均，与 /api/throughput 同口径，
        # 2s 节流缓存避免 1s 轮询重复查库；
        # strata：collector 已给官方会话平均 tok_s_mean，不覆盖）
        avg = payload.get("throughput") or {}
        if avg.get("average_decode_tps") is None:
            try:
                now = default_clock.now()
                if now - _realtime_avg_cache["at"] < 2.0:
                    avg["average_decode_tps"] = _realtime_avg_cache["decode"]
                    avg["average_prompt_tps"] = _realtime_avg_cache["prompt"]
                else:
                    samples = db.get_live_samples(hours=5 / 60.0)
                    window = [s for s in samples if now - s["timestamp"] <= 300]
                    wavg = _throughput_window_avg(window) if window else None
                    _realtime_avg_cache["at"] = now
                    _realtime_avg_cache["decode"] = \
                        (wavg.get("decode_tps_avg") if wavg else None)
                    _realtime_avg_cache["prompt"] = \
                        (wavg.get("prompt_tps_avg") if wavg else None)
                    avg["average_decode_tps"] = _realtime_avg_cache["decode"]
                    avg["average_prompt_tps"] = _realtime_avg_cache["prompt"]
            except Exception:
                logger.debug("/api/realtime 平均吞吐窗口计算失败（保持 null）",
                             exc_info=True)
        return payload

    @app.get("/api/status")
    async def api_status(request: Request) -> dict:
        """
        当前状态：服务器在线情况 + 最新 gauge + 最近一轮的 TPS / MTP + 配置状态。

        - server_online: true/false；启动后尚未完成首次采集时为 null；
        - 离线时数值字段均为 null（last_update 仍为最近一次检查时刻）；
        - last_update: Unix 秒，最近一次采集完成时刻；
        - config: {path, loaded, using_defaults, has_errors}（配置加载状态）；
          远程只读客户端的 path 只返回文件名（不泄漏 Windows 用户名/目录）。
        """
        snapshot = collector.last_snapshot
        provider = getattr(collector, "provider_id", "llamacpp")
        if snapshot is None:
            result = {
                "server_online": None,
                "llama_server_url": collector.metrics_url,
                "requests_processing": None,
                "requests_deferred": None,
                "context_max": None,
                "prompt_tps": None,
                "decode_tps": None,
                "mtp_accept_rate": None,
                "last_update": None,
            }
        elif not snapshot["online"]:
            result = {
                "server_online": False,
                "llama_server_url": collector.metrics_url,
                "requests_processing": None,
                "requests_deferred": None,
                "context_max": None,
                "prompt_tps": None,
                "decode_tps": None,
                "mtp_accept_rate": None,
                "last_update": collector.last_update,
            }
        else:
            latest = db.get_latest_live_sample()
            if provider == "strata":
                # 1.3.5：Strata TPS = 实时 tok_s 阶段路由（/metrics 1s 实时更新；
                # DB 窗口样本在 thinking 阶段 delta=0 会误判"无数据"——性能页
                # 顶部摘要此前因此恒显 --）。DB 窗口值仅作 /metrics 不可用兜底
                # （1.3.6：确认新鲜空闲时禁用，见 _strata_db_fallback_allowed）。
                _pt = _strata_realtime_tps(collector, "prompt")
                _dt = _strata_realtime_tps(collector, "decode")
                _fb = _strata_db_fallback_allowed(collector)
                _prompt_tps = (
                    _pt if _pt is not None
                    else ((latest or {}).get("prompt_tps") if _fb else None))
                _decode_tps = (
                    _dt if _dt is not None
                    else ((latest or {}).get("decode_tps") if _fb else None))
            else:
                _prompt_tps = latest["prompt_tps"] if latest else None
                _decode_tps = latest["decode_tps"] if latest else None
            result = {
                "server_online": True,
                "llama_server_url": collector.metrics_url,
                "requests_processing": snapshot["requests_processing"],
                "requests_deferred": snapshot["requests_deferred"],
                "context_max": snapshot["context_max"],
                "prompt_tps": _prompt_tps,
                "decode_tps": _decode_tps,
                "mtp_accept_rate": latest["mtp_accept_rate"] if latest else None,
                "last_update": collector.last_update,
            }
        # 1.6 项2：采集链四时间戳（三分支统一补）——前端/托盘区分
        # "没抓/抓了没存/存了没见"；服务切换时采集器归零
        result["last_attempt_at"] = getattr(collector, "last_attempt_at", None)
        result["last_success_at"] = getattr(collector, "last_success_at", None)
        result["sample_timestamp"] = getattr(collector, "sample_timestamp", None)
        result["last_persisted_at"] = getattr(collector, "last_persisted_at", None)
        if loaded is not None:
            result["config"] = {
                "path": _expose_path(request, str(loaded.path)),
                "loaded": loaded.loaded,
                "using_defaults": loaded.using_defaults,
                "has_errors": loaded.has_errors,
            }
        # 1.1：llama.cpp Runtime（Health State / 模型摘要 / 当前 Slot）。
        # 全部内存态（llama_runtime_collector）；runtime collector 未注入时 -> None。
        # 1.3.0：provider 标识 + Strata 专属状态块（llama.cpp 时 strata=None）。
        result["provider"] = provider
        result["provider_display"] = {"llamacpp": "llama.cpp", "strata": "Strata"}.get(provider, provider)
        if runtime is not None:
            result["server_state"] = runtime.server_state  # ready / loading / unavailable
            result["llama_model"] = _model_summary_public(runtime, request)
            result["llama_slots"] = _slots_public(runtime)
        if provider == "strata":
            result["server_state"] = getattr(collector, "server_state", None)
            result["server_state_label"] = strata_state_label(getattr(collector, "server_state", None))
            result["strata"] = (snapshot or {}).get("strata") if snapshot else None
        # Phase 12：应用版本（与 /api/version、About 同一来源 version.py）
        result["version"] = __version__
        # Phase 10：应用级状态（不暴露 Mutex handle 等 Windows 内部句柄）
        if app_state is not None:
            result["application"] = {
                "background": app_state.background,
                "tray_available": app_state.tray_available,
                "single_instance": app_state.single_instance,
                "uptime_seconds": int(time.monotonic() - app_state.start_monotonic),
            }
        return result

    @app.get("/api/version")
    async def api_version() -> dict:
        """
        应用版本信息（Phase 12，唯一来源 version.py）：
        {name, version, app_version(=version), schema_version(当前数据库实际版本)}
        前端 About 区域从这里取版本与 schema 版本——不要硬编码。
        """
        try:
            schema_version = db.get_schema_version()
        except Exception:
            schema_version = None
        return {
            "name": APP_NAME,
            "version": __version__,
            "app_version": __version__,
            "schema_version": schema_version,
        }

    @app.get("/api/config", dependencies=[Depends(_require_loopback)])
    async def api_config() -> dict:
        """
        当前生效配置（Settings 页面初始化用）。

        显式选择已知字段（经 config.py 校验后的有效值），不直接返回原始文件
        （未知字段不暴露）；paths 为后端确定的实际路径。
        前端不得硬编码默认值——默认值只由 config.py 定义。

        AUDIT-SEC-001：loopback-only——响应含 4 个完整本地路径（C:\\Users\\<用户>...）
        与 llama_server.url；远程只读客户端只需要 status/summary/metrics 视图，
        不该拿到本地路径信息（web.host 改 0.0.0.0 时的暴露面）。
        """
        if loaded is None:
            raise HTTPException(status_code=404, detail="config not loaded")
        cfg = loaded.config
        return {
            "llama_server": {
                "url": cfg.llama_server.url,
                "metrics_path": cfg.llama_server.metrics_path,
                "timeout_seconds": cfg.llama_server.timeout_seconds,
                "provider": cfg.llama_server.provider,
                # 1.3.0：密钥只暴露"是否已设置"（值不落远程 API 响应）
                "api_key_set": bool(cfg.llama_server.api_key),
                "metrics_url": cfg.metrics_url,
            },
            "collector": {
                "poll_interval_seconds": cfg.collector.poll_interval_seconds,
                "live_retention_hours": cfg.collector.live_retention_hours,
            },
            # 1.5.0 阶段二（B6）：性能分析保留天数（perf_requests/config_changes 清理）
            "perf": {
                "retention_days": cfg.perf.retention_days,
            },
            "gpu": {
                "enabled": cfg.gpu.enabled,
                "poll_interval_seconds": cfg.gpu.poll_interval_seconds,
                "history_interval_seconds": cfg.gpu.history_interval_seconds,
                "history_retention_hours": cfg.gpu.history_retention_hours,
                "device_uuids": cfg.gpu.device_uuids,
            },
            # 1.1：系统监控段（放在 gpu 之后，与设置页分区顺序一致）
            "system": {
                "enabled": cfg.system.enabled,
                "poll_interval_seconds": cfg.system.poll_interval_seconds,
                "history_interval_seconds": cfg.system.history_interval_seconds,
                "history_retention_hours": cfg.system.history_retention_hours,
                "advanced_sensors": cfg.system.advanced_sensors,
                "advanced_sensor_interval_seconds": cfg.system.advanced_sensor_interval_seconds,
            },
            "web": {
                "host": cfg.web.host,
                "port": cfg.web.port,
            },
            "database": {
                "path": cfg.database.path,
                "wal": cfg.database.wal,
            },
            "ui": {
                "refresh_interval_seconds": cfg.ui.refresh_interval_seconds,
                "daily_default_days": cfg.ui.daily_default_days,
                "theme": cfg.ui.theme,
            },
            "logging": {
                "level": cfg.logging.level,
                "max_size_mb": cfg.logging.max_size_mb,
                "backup_count": cfg.logging.backup_count,
            },
            "backup": {
                "automatic": cfg.backup.automatic,
                "interval_hours": cfg.backup.interval_hours,
                "keep_count": cfg.backup.keep_count,
            },
            "updates": {
                "check_enabled": cfg.updates.check_enabled,
                "check_interval_hours": cfg.updates.check_interval_hours,
                "auto_download": cfg.updates.auto_download,
            },
            "paths": {
                "config": str(loaded.path),
                "database": str(cfg.database_path),
                "log_directory": str(cfg.log_directory),
                "backups": str(_backups_dir()),
            },
        }

    @app.get("/api/config/defaults")
    async def api_config_defaults() -> dict:
        """完整默认配置（Reset to Defaults 用；默认值只由 config.py 定义）。"""
        return get_default_config()

    @app.put("/api/config", dependencies=[Depends(_require_loopback)])
    async def api_put_config(payload: dict) -> Response:
        """
        保存配置（Settings 页面）：

        - 只更新已知字段（请求中的未知字段被忽略，不写入文件）；
        - 逐字段类型 + 范围校验（复用 config.py 的校验器）；
        - 保留原文件中的未知字段与用户未修改的字段（在原始 dict 上合并）；
        - 原子写入：临时文件 + fsync + os.replace（config.py 实现）。

        1.5.0 阶段二：事务化提交 + 热生效（runtime_config.RuntimeConfigManager）——
        校验失败不写盘不动内存；写盘成功后原地替换内存段对象并通知采集器
        （间隔/URL/超时/API Key 等即时生效）。响应新增 hot_applied /
        frontend_applied / restart_fields 三分类（restart_required 语义不变）。
        """
        if loaded is None:
            raise HTTPException(status_code=404, detail="config not loaded")
        result = config_manager.commit(payload)
        if not result.get("success"):
            return JSONResponse(status_code=400, content=_err(
                result.get("error_code", "CONFIG_VALIDATION_ERROR"),
                result.get("message", "配置无效"),
                result.get("field"),
            ))
        # backup.keep_count 热更（BackupManager 实例属性；轮换在下次备份时生效）
        if "backup.keep_count" in result.get("changed", []):
            try:
                backup_mgr.keep_count = max(1, int(loaded.config.backup.keep_count))
            except Exception:
                logger.exception("backup.keep_count 热更失败（不影响提交）")
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/config/test-connection", dependencies=[Depends(_require_loopback)])
    async def api_test_connection(payload: dict) -> dict:
        """
        测试推理服务连接并识别后端（1.3.0）：只 GET /health + <metrics_path>，
        绝不触碰任何控制接口。由后端发起请求（避免前端 CORS 问题）。

        响应（兼容旧字段 success/latency_ms/http_status/metrics_detected）：
        - provider: llamacpp / strata / unknown
        - provider_display: 显示名
        - strata: {model, loaded, max_context, images, ...}（识别为 Strata 时）
        - mismatch / mismatch_detail: 手动选择与实际不符时
        - error: 失败原因（面向用户）
        """
        if not isinstance(payload, dict):
            return {"success": False, "error": "请求体必须是 JSON 对象"}
        url = payload.get("url")
        path = payload.get("metrics_path", "/metrics")
        timeout = payload.get("timeout_seconds", 3)
        provider = payload.get("provider", "auto")
        api_key = payload.get("api_key") or ""
        # 与 config.py 相同的校验口径
        if not (isinstance(url, str) and (url.startswith("http://") or url.startswith("https://"))):
            return {"success": False, "error": "无效的 URL"}
        if not (isinstance(path, str) and path.startswith("/")):
            return {"success": False, "error": "无效的 metrics_path"}
        if not (isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 0.5 <= timeout <= 60):
            return {"success": False, "error": "无效的 timeout_seconds"}
        if not (provider in ("auto", "llamacpp", "strata")):
            return {"success": False, "error": "无效的推理后端"}
        if not isinstance(api_key, str):
            return {"success": False, "error": "无效的 API 密钥"}

        t0 = time.perf_counter()
        try:
            if provider in ("llamacpp", "strata"):
                result = await verify_manual_provider(
                    url, provider, metrics_path=path,
                    timeout_seconds=float(timeout), api_key=api_key or None,
                )
            else:
                result = await detect_backend(
                    url, metrics_path=path,
                    timeout_seconds=float(timeout), api_key=api_key or None,
                )
                result["mismatch"] = False
                result["mismatch_detail"] = None
        except Exception as exc:
            logger.warning("Test connection failed: %r (%s)", exc, url)
            return {"success": False, "error": str(exc) or exc.__class__.__name__}

        latency_ms = (time.perf_counter() - t0) * 1000
        provider_id = result.get("provider", "unknown")
        mismatch = bool(result.get("mismatch"))
        ok = provider_id in ("llamacpp", "strata") and not mismatch
        out = {
            "success": ok,
            "latency_ms": round(latency_ms, 1),
            "http_status": result.get("http_status"),
            "provider": provider_id,
            "provider_display": result.get("provider_display"),
            # 兼容旧前端：llama.cpp 的 metrics 检测结果
            "metrics_detected": bool(
                (result.get("llamacpp") or {}).get("metrics_detected")
            ),
            "strata": result.get("strata"),
            "mismatch": mismatch,
            "mismatch_detail": result.get("mismatch_detail"),
            "error": None if ok else (
                result.get("mismatch_detail") or result.get("error")
                or "服务可达，但未能识别推理后端"
            ),
        }
        if ok:
            logger.info("Test connection OK: %s (%s) %s",
                        out["provider_display"], result.get("server_id"), url)
        else:
            logger.warning("Test connection failed: %s: %s", url, out["error"])
        return out

    # ---------- GPU（Phase 9） ----------

    def _gpu_status_payload() -> dict:
        """GPU 状态响应（/api/gpu/status）；gpu 未注入 / 未启用 / 不可用都给出明确原因。"""
        if gpu is None:
            return {
                "available": False,
                "provider": "nvidia-smi",
                "reason": "GPU 采集器未配置",
                "last_update": None,
                "detected": [],
                "gpu_uuids_monitored": [],
                "gpus": [],
            }
        if not gpu.config.gpu.enabled:
            return {
                "available": False,
                "provider": "nvidia-smi",
                "reason": "gpu monitoring disabled",
                "last_update": gpu.last_update,
                "detected": gpu.detected,
                "gpu_uuids_monitored": list(gpu.config.gpu.device_uuids),
                "gpus": [],
            }
        gpus = []
        if gpu.available:
            # device_uuids 非空 = 只监控指定 GPU；gpus 只列被监控的卡。
            # 未选中的卡（如升级前曾监控、后来取消勾选）历史保留在 gpu_samples，
            # 但 /api/gpu/status 不再展示其**陈旧**的"最新采样"——那会误导成"还在监控"。
            # 未选中的卡仍通过 detected + gpu_uuids_monitored 暴露给前端（标记"未监控"）。
            monitored = set(gpu.config.gpu.device_uuids)
            for row in db.get_gpu_latest():
                if monitored and row["gpu_uuid"] not in monitored:
                    continue
                gpus.append({
                    "index": row["gpu_index"],
                    "uuid": row["gpu_uuid"],
                    "name": row["gpu_name"],
                    "utilization_percent": row["utilization_percent"],
                    "memory_used_mb": row["memory_used_mb"],
                    "memory_total_mb": row["memory_total_mb"],
                    "memory_usage_percent": _memory_usage_percent(
                        row["memory_used_mb"], row["memory_total_mb"]
                    ),
                    "temperature_c": row["temperature_c"],
                    "power_draw_w": row["power_draw_w"],
                    "fan_percent": row["fan_percent"],
                    "sm_clock_mhz": row["sm_clock_mhz"],
                    "memory_clock_mhz": row["memory_clock_mhz"],
                    "pcie_generation": row["pcie_generation"],
                    "pcie_width": row["pcie_width"],
                    # ---- 1.1 高级遥测（旧字段全部保留；新字段缺失 -> None）----
                    # 1.6 阶段一·修复8：每卡采样时间——页级新鲜但单卡陈旧
                    # （DB-only 历史卡/单卡采集中断）时前端据此单独标注
                    "sample_timestamp": row.get("timestamp"),
                    "memory_controller_percent": row.get("memory_controller_percent"),
                    "power_limit_w": row.get("power_limit_w"),
                    "power_percent": _power_percent(row.get("power_draw_w"), row.get("power_limit_w")),
                    "pcie_gen_max": row.get("pcie_gen_max"),
                    "pcie_width_max": row.get("pcie_width_max"),
                    "performance_state": _pstate_label(row.get("performance_state")),
                    "driver_version": (gpu.driver_version or None),
                    # slow health（60s 周期；不支持 -> None -> UI 隐藏 ECC 区）
                    "ecc": _gpu_ecc_payload(gpu, row["gpu_uuid"]),
                    # Round-4：静态字段（PCI Bus ID / Compute Mode / Persistence；None -> UI 不显示）
                    "pci_bus_id": (gpu.gpu_static or {}).get(row["gpu_uuid"], {}).get("pci_bus_id"),
                    "compute_mode": (gpu.gpu_static or {}).get(row["gpu_uuid"], {}).get("compute_mode"),
                    "persistence_mode": (gpu.gpu_static or {}).get(row["gpu_uuid"], {}).get("persistence_mode"),
                    # 性能限制原因（非故障；0x0 时 []）
                    "throttle_reasons": list(gpu.latest_throttle.get(row["gpu_uuid"], []))
                    if hasattr(gpu, "latest_throttle") else [],
                })
        # 1.1：GPU 进程（只读；WDDM 下 used_memory 常 None -> UI 显示 --）
        processes = gpu.processes if gpu.available else []
        # Round-4：数据新鲜度（§13-14）。stale_seconds = now - last_update（>0）；
        # 前端 stale_seconds > 3 × poll_interval 时显示"数据已过期"（Last Known Values）。
        now_ts = time.time()
        stale_seconds = (
            round(now_ts - gpu.last_update, 1)
            if gpu.available and gpu.last_update else None
        )
        return {
            "available": gpu.available,
            "provider": "nvidia-smi",
            "reason": None if gpu.available else gpu.unavailable_reason,
            "last_update": gpu.last_update,
            "stale_seconds": stale_seconds,
            "poll_interval_seconds": gpu.config.gpu.poll_interval_seconds,
            "detected": gpu.detected,
            # 当前被监控的 GPU uuid 集合（device_uuids；空 = 全部）。
            # 前端据此给 detected 里"检测到但未监控"的卡打标记，而不是直接隐藏
            # （检测列表是 Settings 勾选的数据来源，必须可见）。
            "gpu_uuids_monitored": list(gpu.config.gpu.device_uuids),
            "gpus": gpus,
            "processes": processes,
        }

    @app.get("/api/gpu/status")
    async def api_gpu_status() -> dict:
        """
        GPU 当前状态（每张 GPU 一条，按 UUID 去重取最新采样）。

        - available=false 时 reason 说明原因（nvidia-smi 不存在/调用失败/被禁用）；
          前端显示 "GPU Monitoring Unavailable"，历史曲线不受影响；
        - detected：nvidia-smi 报告过的全部 GPU（Settings 页面勾选用）；
        - 某张 GPU 从系统中消失：不再出现在 gpus 中，但 gpu_samples 历史保留。
        """
        return _gpu_status_payload()

    def _domain_freshness(rows: list, now_ts: float, interval_s) -> dict:
        """1.5.0 C8：域级新鲜度（规格 §218-4 统一 8 字段）。
        source_timestamp = 最近一次真实样本时间——不得用当前时间覆盖采样时间；
        HTTP 成功 != 数据已更新（窗口无新样本时 age_ms 仍表达数据年龄）。
        status 五态：fresh(<=3x interval) / delayed(<=10x) / stale(>10x) /
        unavailable(无样本) / unknown(interval 未知)。"""
        last_ts = None
        for r in rows:
            try:
                t = r.get("timestamp")
            except AttributeError:
                t = None
            if t is not None and (last_ts is None or t > last_ts):
                last_ts = t
        if last_ts is None:
            status = "unavailable"
        elif not interval_s or interval_s <= 0:
            status = "unknown"
        else:
            age = now_ts - last_ts
            status = ("fresh" if age <= interval_s * 3
                      else "delayed" if age <= interval_s * 10 else "stale")
        return {
            "source_timestamp": last_ts,
            "received_at": now_ts,
            "last_success_at": now_ts if rows else None,
            "last_attempt_at": now_ts,
            "age_ms": round((now_ts - last_ts) * 1000, 1) if last_ts else None,
            "sample_sequence": len(rows),
            "consecutive_failures": 0,
            "last_error": None,
            "status": status,
        }

    @app.get("/api/gpu/live")
    async def api_gpu_live(
        minutes: int = Query(60, ge=1, le=2880),
        max_points: int = Query(2000, ge=100, le=2000),
    ) -> dict:
        """
        最近 N 分钟（1~2880）的 GPU 历史，按 UUID 分组。

        每个 GPU 最多返回 max_points 个点（默认 2000；超出时后端 bucket 降采样，
        纯 Python）。Round-4：max_points 可配（24h 页面用 ~1000 控制传输量；
        现有前端不传时行为与之前完全一致）。
        字段：utilization_percent / memory_used_mb / memory_total_mb /
        temperature_c / power_draw_w / fan_percent / sm_clock_mhz / memory_clock_mhz。
        """
        since = time.time() - minutes * 60
        rows = db.get_gpu_samples_since(since)
        per_gpu: dict[str, list[dict]] = {}
        for row in rows:
            per_gpu.setdefault(row["gpu_uuid"], []).append(row)
        gpus = []
        for uuid, points in per_gpu.items():
            clean = [
                {"timestamp": p["timestamp"], **{f: p[f] for f in _GPU_LIVE_FIELDS}}
                for p in points
            ]
            down = _downsample(clean, max_points=max_points)
            # 显存使用率在（可能的）降采样之后计算，保证每点都有
            for p in down:
                p["memory_usage_percent"] = _memory_usage_percent(
                    p["memory_used_mb"], p["memory_total_mb"]
                )
            gpus.append({
                "uuid": uuid,
                "name": points[-1]["gpu_name"],
                "index": points[-1]["gpu_index"],
                "points": down,
                # B11（1.5.0 阶段四）：原始样本摘要（降采样不损当前/均值/峰值）
                "summary": _gpu_live_summary(points),
            })
        # 1.5.0 C8：域级新鲜度（统一 8 字段；阈值 = GPU 采集周期 3x/10x）
        return {
            "gpus": gpus,
            "freshness": _domain_freshness(
                rows, time.time(),
                gpu.config.gpu.poll_interval_seconds if gpu is not None else None),
        }

    @app.get("/api/gpu/daily")
    async def api_gpu_daily(days: int = Query(30, ge=1, le=365)) -> dict:
        """
        GPU 每日累计（最近 N 个自然日，按 UUID 分组，日期升序）。

        平均值由后端计算：avg = sum / count（count=0 -> null）；
        energy_wh 为采样梯形积分估算（UI 需注明 "estimated"）。
        """
        rows = db.get_gpu_daily(days)
        per_gpu: dict[str, dict] = {}
        for r in rows:
            entry = per_gpu.setdefault(r["gpu_uuid"], {"uuid": r["gpu_uuid"], "name": r["gpu_name"], "days": []})
            entry["name"] = entry["name"] or r["gpu_name"]
            entry["days"].append({
                "date": r["date"],
                "sample_count": r["sample_count"],
                "avg_utilization": round(r["utilization_sum"] / r["utilization_count"], 2) if r["utilization_count"] else None,
                "max_utilization": r["utilization_max"],
                "avg_memory_used_mb": round(r["memory_used_sum_mb"] / r["memory_used_count"], 1) if r["memory_used_count"] else None,
                "max_memory_used_mb": r["memory_used_max_mb"],
                "avg_temperature": round(r["temperature_sum"] / r["temperature_count"], 1) if r["temperature_count"] else None,
                "max_temperature": r["temperature_max"],
                "avg_power_w": round(r["power_sum_w"] / r["power_count"], 1) if r["power_count"] else None,
                "max_power_w": r["power_max_w"],
                "energy_wh": round(r["energy_wh"], 3),
            })
        # Round-4：power_available = 该 GPU 任一自然日是否有真实功耗采样
        # （power_count > 0）。前端据此区分「今日能耗 0.x Wh（真实为 0）」与
        # 「不可估算（无功耗遥测）」——power 恒 N/A 的卡绝不显示 0Wh（§122-131）。
        for e in per_gpu.values():
            e["power_available"] = any((d["avg_power_w"] is not None) for d in e["days"])
        return {"gpus": list(per_gpu.values())}

    # ---------- 1.1 llama.cpp Runtime（Health / Model / Slot） ----------

    @app.get("/api/llama/info")
    async def api_llama_info(request: Request) -> dict:
        """
        llama.cpp 模型与服务信息（1.1）。

        - 只读端点；远程只读客户端的 model_path 只返回文件名（不泄漏完整 Windows 路径，
          与 /api/status 的 config.path 同一策略）；
        - 能力探测：该 llama.cpp 版本无 /props 或 /v1/models 时对应字段为 null
          （前端按"不可用"处理，不报错）；
        - chat_template / generation_prompt / media_marker 绝不返回（隐私边界）。
        """
        if runtime is None:
            return {"available": False, "model": None, "capabilities": {}}
        info = runtime.model_info
        model = None
        if info is not None:
            model = dict(info)
            # 完整路径只允许本机 Diagnostics 查看
            if model.get("model_path") and not _client_is_loopback(request):
                model["model_path"] = _basename_any(model["model_path"])
        return {
            "available": info is not None,
            "model": model,
            "capabilities": dict(runtime.capabilities),
            "server_state": runtime.server_state,
            "last_update": runtime.last_health_update,
        }

    @app.get("/api/llama/slots")
    async def api_llama_slots() -> dict:
        """
        当前 Slot 运行时（1.1，只读白名单字段：状态/计数/采样参数）。

        - 隐私边界：prompt / generation_prompt / chat_template / 消息文本绝不返回；
        - 该版本无 /slots（501）时 available=false（前端显示"不可用"，不报错）；
        - cache_reuse_percent 仅当 n_prompt_tokens > 0 时计算
          （n_prompt_tokens_cache / n_prompt_tokens）——当前请求缓存复用率，
          与历史 Token 缓存复用率是不同指标。
        """
        if runtime is None:
            return {"available": False, "slots": []}
        slots = []
        for s in runtime.slots:
            entry = dict(s)
            # §12-⑤：载荷保证顶层规范化字段——前端统一读 s.n_decoded/
            # s.n_remain，不再关心构建差异（顶层/next_token 对象/数组）。
            # 缺失 → None（前端 --，不伪造 0）。
            entry["n_decoded"] = _slot_field(s, "n_decoded")
            entry["n_remain"] = _slot_field(s, "n_remain")
            n_prompt = s.get("n_prompt_tokens")
            n_cache = s.get("n_prompt_tokens_cache")
            entry["cache_reuse_percent"] = (
                round(n_cache / n_prompt * 100.0, 2)
                if n_prompt and n_cache is not None and n_prompt > 0
                else None
            )
            slots.append(entry)
        return {
            "available": bool(runtime.capabilities.get("slots")),
            "slots": slots,
            "last_update": runtime.last_slots_update,
        }

    @app.get("/api/llama/lora")
    async def api_llama_lora() -> dict:
        """
        LoRA 适配器只读状态（1.3.2；/lora-adapters，basename only）。

        - 只读：绝不 POST（不加载/卸载/切换）；
        - 端点不存在（404）-> adapters=[]（能力不可用，不报错）；
        - 完整路径不进 API（只保留 id / 文件名 / scale）。
        """
        if runtime is None:
            return {"available": False, "adapters": []}
        return {
            "available": True,
            "adapters": list(getattr(runtime, "lora_adapters", [])),
        }

    @app.get("/api/llama/router")
    async def api_llama_router() -> dict:
        """
        Router 多模型状态 + 加载事件（1.3.2）。

        - is_router=false 时 models=[]（普通 llama-server 无 Router 语义）；
        - 被监控模型 selected 由采集器选择（第一个 loaded；无 loaded 时保持
          旧选择）；server 层据此给 /metrics 追加 model=<id>&autoload=false；
        - sse_events：/models/sse 最近事件（有界，去重；progress 为**阶段内**
          0~1，不是整模型百分比）；sse_connected 指示当前是否有活动 SSE 连接；
        - 全部内存态（不落库）。
        """
        if runtime is None:
            return {"available": False, "is_router": False, "models": [],
                    "selected": None, "sse_events": [], "sse_connected": False}
        router = getattr(runtime, "router", None) or {}
        return {
            "available": True,
            "is_router": bool(router.get("is_router")),
            "models": router.get("models") or [],
            "selected": router.get("selected"),
            "sse_events": list(getattr(runtime, "router_events", ())),
            "sse_connected": bool(getattr(runtime, "_sse_connected", False)),
        }

    # ---------- 1.1 System Telemetry（CPU/内存/磁盘/网络/功耗/传感器） ----------

    @app.get("/api/system/status")
    async def api_system_status() -> dict:
        """
        当前系统状态（1.1 实时摘要）。

        - null = 不可用（前端显示 --）；**绝不**把 None 变 0（尤其风扇/功耗/温度）；
        - monitored_components_w = 所有**可读取（非 null）**组件功耗之和（CPU Package +
          被监控 GPU）。1.1.4 精修：null != 0，缺失组件不参与求和；全缺失 -> null。
          **非**墙插整机功耗；
        - wall_power_w 恒为 null（1.1 无外部功率计；数据模型预留）。
        """
        if system is None:
            return {"available": False, "cpu": None, "memory": None, "disk": None,
                    "network": None, "power": None, "last_update": None}
        latest = system.latest
        if latest is None:
            return {"available": system.available, "cpu": None, "memory": None,
                    "disk": None, "network": None, "power": None,
                    "last_update": system.last_update}
        # 组件功耗：按**当前**可读取组件求和（cpu 取自样本，gpu 取 live），
        # 与返回的 cpu_package_w / gpu_total_w 同源一致（1.1.4 精修 §110-§114）。
        _pw_parts = [latest.cpu_package_power_w, system.gpu_power_total_w]
        _pw_present = [p for p in _pw_parts if p is not None]
        _monitored_w = float(sum(_pw_present)) if _pw_present else None
        _cpu_has = latest.cpu_package_power_w is not None
        _gpu_has = system.gpu_power_total_w is not None
        # 内存：Windows Available 语义（§69）：used = total - available（采集器已算），
        # available_bytes = total - used（回推，供 UI"可用"）。
        _mem_avail = None
        if latest.memory_used_bytes is not None and latest.memory_total_bytes is not None:
            _mem_avail = latest.memory_total_bytes - latest.memory_used_bytes
        return {
            "available": system.available,
            "cpu": {
                "usage_percent": latest.cpu_usage_percent,
                # 1.1.3：逐逻辑核利用率（live-only，Heat Grid 真 per-core 数据源）
                "per_core_percent": latest.cpu_per_core_percent,
                # Round-3（§11-§12/§63-§65）：current 与 base 区分（不再都叫"CPU 频率"）
                "frequency_mhz": latest.cpu_frequency_mhz,
                "base_frequency_mhz": latest.cpu_base_frequency_mhz,
                "temperature_c": latest.cpu_temperature_c,
                "package_power_w": latest.cpu_package_power_w,
            },
            "memory": {
                "used_bytes": latest.memory_used_bytes,
                "available_bytes": _mem_avail,
                "total_bytes": latest.memory_total_bytes,
                "usage_percent": latest.memory_usage_percent,
            },
            "disk": {
                "read_bps": latest.disk_read_bps,
                "write_bps": latest.disk_write_bps,
            },
            "network": {
                "rx_bps": latest.network_rx_bps,
                "tx_bps": latest.network_tx_bps,
                # Round-3（§98/§100）：当前速率对应的接口名；None=全接口合计（未识别默认接口）
                "interface": latest.network_interface,
                # 所有接口当前速率（接口选择器即时显示；含 errors/drops，§107-§108）
                "adapters": _system_adapters_public(system),
            },
            "power": {
                "monitored_components_w": _monitored_w,
                "cpu_package_w": latest.cpu_package_power_w,
                "gpu_total_w": system.gpu_power_total_w,
                "wall_power_w": None,  # 无外部测量源：恒 null（UI 显示"未配置"，不显示 --，§121）
                # 已读取组件数 + 缺失标记（§112-§113 部分数据提示 + §28 sub"X 个组件可读取"）
                "components_present": sum((_cpu_has, _gpu_has)),
                "cpu_package_available": _cpu_has,
                "gpu_available": _gpu_has,
            },
            "last_update": system.last_update,
        }

    @app.get("/api/system/live")
    async def api_system_live(minutes: int = Query(60, ge=1, le=1440),
                              max_points: int = Query(1500, ge=50, le=3000)) -> dict:
        """
        最近 N 分钟（1~1440）的系统采样（schema v5 system_samples）。
        超过 max_points 时后端 bucket 降采样（纯 Python；保留缺口不插 0）。

        Round-3 系统页（§46-§55/§185-§190）：
        - max_points 由前端按 range 选择（15m→~450 原始，1h→~720，6h/24h→~1200-1500），
          避免向前端推 24h×5s≈1.7 万点；
        - 附 summary（当前/平均/峰值）用于 chart header 分析摘要（§46-§48）；
        - 降采样按 _SYS_LIVE_FIELDS 聚合（曾漏字段导致 24h 全 None 的 bug 已修）。
        """
        if system is None:
            return {"points": [], "summary": {},
                    "freshness": _domain_freshness([], time.time(), None)}
        since = time.time() - minutes * 60
        rows = db.get_system_samples_since(since)
        points = [
            {k: r.get(k) for k in (
                "timestamp", "cpu_usage_percent", "cpu_frequency_mhz",
                "cpu_temperature_c", "cpu_package_power_w",
                "memory_usage_percent", "memory_used_bytes", "memory_total_bytes",
                "disk_read_bps", "disk_write_bps",
                "network_rx_bps", "network_tx_bps", "monitored_component_power_w",
            )}
            for r in rows
        ]
        return {"points": _downsample(points, max_points, _SYS_LIVE_FIELDS),
                "summary": _system_live_summary(points),
                # 1.5.0 C8：域级新鲜度（阈值 = 系统采集周期 3x/10x）
                "freshness": _domain_freshness(
                    rows, time.time(), system.config.system.poll_interval_seconds)}

    @app.get("/api/system/network-interfaces")
    async def api_system_network_interfaces() -> dict:
        """
        Round-3（§97-§102）：网络接口列表（供"接口选择器"）。
        - default_interface = 拥有默认路由的主接口（自动模式的选中项）；
        - interfaces = [{name, kind, is_default, is_virtual, speed_mbps, errin, errout, dropin, dropout}]；
        - 前端"自动" = default_interface；选"接口合计" = 全 NIC 求和（当前历史口径）。
        无 system 时返回空。
        """
        if system is None:
            return {"available": False, "default_interface": None, "interfaces": []}
        try:
            ifs = system.network_interfaces()
        except Exception:
            ifs = []
        default_name = None
        for itf in ifs:
            if itf.get("is_default"):
                default_name = itf.get("name")
                break
        return {
            "available": True,
            "default_interface": default_name,
            "interfaces": ifs,
        }

    @app.get("/api/system/daily")
    async def api_system_daily(days: int = Query(30, ge=1, le=365)) -> dict:
        """
        系统每日聚合（1.1 schema v5 system_daily）。
        avg = sum / count（count=0 -> null：只有有效采样的天才有均值）。
        """
        rows = db.get_system_daily(days)
        # "已监测组件今日能耗" = CPU（system_daily 列）+ GPU（gpu_daily，同窗口按日求和）。
        # system_daily.monitored_component_energy_wh 列只存 CPU 部分——GPU 能量由
        # gpu_daily 维护（采集器按 device_uuids 过滤后才落库，口径与 GPU 页每日能耗
        # 一致），组件合计按 design comment 在此 API 层相加。
        gpu_energy_by_date: dict[str, float] = {}
        for g in db.get_gpu_daily(days):
            if g["energy_wh"]:
                gpu_energy_by_date[g["date"]] = (
                    gpu_energy_by_date.get(g["date"], 0.0) + g["energy_wh"]
                )
        out = []
        for r in rows:
            out.append({
                "date": r["date"],
                "cpu_usage_avg": round(r["cpu_usage_sum"] / r["cpu_usage_count"], 2) if r["cpu_usage_count"] else None,
                "cpu_usage_max": r["cpu_usage_max"],
                "cpu_temp_avg": round(r["cpu_temp_sum"] / r["cpu_temp_count"], 1) if r["cpu_temp_count"] else None,
                "cpu_temp_max": r["cpu_temp_max"],
                "memory_usage_avg": round(r["memory_usage_sum"] / r["memory_usage_count"], 2) if r["memory_usage_count"] else None,
                "memory_usage_max": r["memory_usage_max"],
                "disk_read_bytes": r["disk_read_bytes"],
                "disk_write_bytes": r["disk_write_bytes"],
                "network_rx_bytes": r["network_rx_bytes"],
                "network_tx_bytes": r["network_tx_bytes"],
                "cpu_energy_wh": round(r["cpu_energy_wh"], 3),
                "monitored_component_energy_wh": round(
                    r["monitored_component_energy_wh"] + gpu_energy_by_date.get(r["date"], 0.0), 3
                ),
            })
        return {"days": out}

    @app.get("/api/system/inventory")
    async def api_system_inventory(request: Request) -> dict:
        """
        静态硬件库存（1.1）：OS / CPU / 主板 / BIOS / RAM / 磁盘 / BootTime。
        启动时读取一次；manual=true 时重新读取（手动刷新，低频 CIM 安全）。

        AUDIT-1.1.1 PERF-1111-003：CIM/PowerShell 子进程 10s+ 直接在事件循环里跑
        会卡死所有 HTTP 端点——放到 asyncio.to_thread；加 60s 节流防重复点击。
        """
        if system is None:
            return {"available": False, "inventory": {}}
        manual = request.query_params.get("manual", "").lower() == "true"
        if manual:
            now = time.time()
            if not hasattr(app.state, "_last_inventory_manual") or \
               now - app.state._last_inventory_manual >= 60.0:
                app.state._last_inventory_manual = now
                # CIM 子进程是阻塞的（10s+）；to_thread 不卡事件循环
                inv = await asyncio.to_thread(system.refresh_inventory)
                return {"available": True, "inventory": inv,
                        "refreshed_at": time.time(), "manual_refreshed": True}
            return {"available": True, "inventory": system.inventory,
                    "refreshed_at": time.time(), "manual_refreshed": False,
                    "throttled": True}
        return {"available": True, "inventory": system.inventory,
                "refreshed_at": time.time()}

    @app.get("/api/system/sensors")
    async def api_system_sensors() -> dict:
        """
        高级硬件传感器（1.1）：状态 + 传感器列表 + 风扇。

        - state: available / partial / unavailable（Provider 状态机）；
        - fans：[{name, rpm, control_percent, source}]——control_percent 只有 Provider
          真实提供 Control 传感器时才有值（绝不从 RPM 推算）；
        - counts：分类计数（CPU / 主板 / 散热 / 存储）——Settings 页面显示。
        """
        if sensors is None:
            return {"available": False, "state": "unavailable", "sensors": [],
                    "fans": [], "counts": {}, "last_update": None, "reason": None}
        snap = sensors.snapshot()
        # 传感器列表按 (hardware_type, sensor_type) 去重计数（Settings 分类列表用）
        grouped: dict[str, dict] = {}
        for s in snap["sensors"]:
            key = f"{s['hardware_type']}/{s['sensor_type']}"
            g = grouped.setdefault(key, {
                "hardware_type": s["hardware_type"], "sensor_type": s["sensor_type"],
                "names": set(), "values": [],
            })
            g["names"].add(s["sensor_name"])
            g["values"].append(s["value"])
        groups = [
            {
                "hardware_type": g["hardware_type"], "sensor_type": g["sensor_type"],
                "names": sorted(g["names"])[:8], "count": len(g["values"]),
                "latest": round(sum(g["values"]) / len(g["values"]), 1),
            }
            for g in grouped.values()
        ]
        return {
            "available": True,
            "state": snap["state"],
            "sensors": groups,
            "fans": snap["fans"],
            "counts": snap["counts"],
            "cpu_temperature_c": snap["cpu_temperature_c"],
            "cpu_package_power_w": snap["cpu_package_power_w"],
            "last_update": sensors.last_bridge_update,
            # 1.5.0 A8：不可用因果（bridge 缺失/启动失败时非 None；前端显性提示）
            "reason": snap.get("reason"),
        }

    # ---------- Server Runtime（Phase 9） ----------

    @app.get("/api/runtime")
    async def api_runtime() -> dict:
        """
        推理服务运行时状态（最新一轮 gauge 值，缺失指标为 null）。

        capabilities：服务器当前提供了哪些功能（Metric Capability Detection；
        llama.cpp 为布尔，1.3.0 Strata 为四态状态值：
        supported / unsupported / temporarily_unavailable / unknown）；
        gpu = GPU 监控当前是否可用。
        """
        snap = collector.last_snapshot
        caps = dict(collector.capabilities)
        caps["gpu"] = bool(gpu is not None and gpu.available)
        provider = getattr(collector, "provider_id", "llamacpp")
        return {
            "server_online": snap["online"] if snap is not None else None,
            "provider": provider,
            "requests_processing": (snap or {}).get("requests_processing"),
            "requests_deferred": (snap or {}).get("requests_deferred"),
            "busy_slots": (snap or {}).get("n_busy_slots_per_decode"),
            "n_decode_total": (snap or {}).get("n_decode_total"),
            "n_tokens_max": (snap or {}).get("n_tokens_max"),
            "kv_cache_usage_ratio": (snap or {}).get("kv_cache_usage_ratio"),
            "capabilities": caps,
        }

    @app.get("/api/strata/live")
    async def api_strata_live() -> dict:
        """
        Strata 专属实时监控（1.3.0，§30-§63；内存态，非 Strata 后端 404）。

        全部字段来自规范化后的内存快照（strata_parser 白名单）：
        - live: 实时状态 + 当前请求进度（§33-§39）
        - slots: /slots 原始白名单（§47）
        - recent_requests: 最近请求（§49-§54，不持久化）
        - conversation_cache: 会话缓存（§55-§59）
        - engine: 引擎/运行配置（§60-§61）
        - hardware: Strata 主机硬件摘要（§62；本机监控仍用 Windows/nvidia-smi 源）
        - model: 模型元数据（§15）
        """
        provider = getattr(collector, "provider_id", "llamacpp")
        if provider != "strata":
            raise HTTPException(status_code=404, detail="not a Strata backend")
        c = collector
        hardware = c.backend_hardware
        # 本机 vs Strata 主机标签（§62/§78）：server_id 与本机回环/主机名关系
        from strata_parser import aggregate_draft_stats, server_identity
        server_id = c.server_id
        local_host = _is_local_server(server_id)
        return {
            "provider": "strata",
            "server_id": server_id,
            "server_local": local_host,
            "state": c.server_state,
            "state_label": strata_state_label(c.server_state),
            "live": c.live,
            "slots": [
                {k: s.get(k) for k in ("id", "n_ctx", "is_processing", "n_prompt_tokens")
                 if s.get(k) is not None}
                for s in (c._slots or []) if isinstance(s, dict)
            ],
            "recent_requests": c.recent_requests,
            # 1.3.2：Draft 加权接受率（sum(accepted)/sum(offered)，跨请求口径；
            # 不是各请求接受率的算术平均——单请求小样本会扭曲均值）
            "draft_aggregate": aggregate_draft_stats(c.recent_requests),
            "conversation_cache": c.conversation_cache,
            "engine": c.engine_info,
            "hardware": hardware,
            "hardware_static": (hardware or {}).get("static") if hardware else None,
            "model": _strata_model_public(c),
            # 1.3.2：uptime + 并发（/v1/status 低频；内存态）
            "uptime": getattr(c, "_uptime_info", None),
            "capabilities": c.capabilities,
            "last_update": c.last_update,
            # 1.3.6（spec §5/§20/§16）：Native Telemetry 视图（仅新鲜时非
            # null）+ 统一活动判定 + 请求生命周期（事件跟踪；估计值已标记）
            "telemetry": c.telemetry_public(),
            "activity": (c.activity_state or None),
            "request_lifecycle": c._event_tracker.summary(),
        }

    # ---------- 1.4.0：性能参数追踪（配置档案 + 请求级长期历史）----------

    def _perf_source() -> tuple[str | None, dict]:
        """
        1.6 #7：perf 端点统一的服务身份与能力判断。

        strata collector 有 server_id（请求级数据由 Strata 采集产生）；其它
        后端（llama.cpp 的 MetricsCollector）没有该属性——旧代码直接
        `collector.server_id`，这些模式下六个端点全部 AttributeError→500。
        现在统一返回 (server_id, capability)：server_id=None 且请求未显式
        指定 server= 时，端点返回 200+空数据+capability（不是错误），前端
        据此停无效轮询并说明原因；显式 server= 仍按该身份查库（既有
        Strata 历史可按来源查看，避免与当前后端混算）。
        """
        sid = getattr(collector, "server_id", None)
        if sid:
            return sid, {"request_level": True, "reason": None}
        return None, {
            "request_level": False,
            "reason": ("当前后端（llama.cpp 直采）不提供请求级历史："
                       "配置档案/请求列表/统计/配置时间线仅由 Strata 后端产生"),
        }

    @app.get("/api/perf/configs")
    async def api_perf_configs(server: str | None = None) -> dict:
        """配置档案列表（first_seen 升序 = 变更历史顺序；config 已解析）。

        1.6 #7：无请求级能力且未显式 server= 时返回 200+空列表+capability
        （不是 500）；显式 server= 仍按该身份查库（既有 Strata 历史按来源查看）。
        """
        sid, capability = _perf_source()
        server_id = server or sid
        if server_id is None:
            return {"server_id": None, "configs": [], "capability": capability}
        out = []
        for r in db.list_perf_configs(server_id):
            try:
                cfg = json.loads(r.get("config_json") or "{}")
            except Exception:
                cfg = {}
            row = dict(r)
            row["config"] = cfg
            out.append(row)
        return {"server_id": server_id, "configs": out,
                "capability": capability}

    @app.put(
        "/api/perf/configs/{profile_id}/meta",
        dependencies=[Depends(_require_loopback)],
    )
    async def api_perf_config_meta(profile_id: int, request: Request) -> dict:
        """
        编辑配置档案名称/备注（仅元数据，1.5.1 #2 部分更新）。

        字段三态语义：键缺失 = 不改该字段（perf.js saveEdit 每次只提交
        一项）；键存在且为 null = 显式清空；键存在且为字符串 = 更新
        （纯空白字符串视同清空）。未知 profile_id → 404；写失败 → 500
        （带原错误），不再静默返回 200。
        """
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid json")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be object")
        kwargs: dict = {}
        for field in ("name", "note"):
            if field not in body:
                continue
            value = body[field]
            if value is not None and not isinstance(value, str):
                raise HTTPException(status_code=400,
                                    detail=f"{field} must be string")
            if isinstance(value, str):
                value = value.strip() or None
            kwargs[field] = value
        if not kwargs:
            raise HTTPException(status_code=400,
                                detail="no fields to update (name/note)")
        try:
            updated = db.update_perf_config_meta(profile_id, **kwargs)
        except Exception as exc:
            logger.exception("更新配置档案元数据失败")
            raise HTTPException(status_code=500,
                                detail=f"写入失败：{exc}") from exc
        if not updated:
            raise HTTPException(status_code=404,
                                detail=f"配置档案不存在：{profile_id}")
        return {"ok": True, "updated": sorted(kwargs)}

    @app.get("/api/perf/requests")
    async def api_perf_requests(
        server: str | None = None,
        start: float | None = None,
        end: float | None = None,
        limit: int = 500,
        offset: int = 0,
        profile_id: str | None = None,
        finish: str | None = None,
        instance_id: str | None = None,
        reuse: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        """请求级长期历史（start_ts 倒序；可选 server/窗口/配置档案筛选）。

        1.4.2 §5：新增 finish（精确匹配结束原因）、instance_id（实例）、
        reuse（请求类型：fresh=无缓存复用 / reused=有缓存复用）筛选。
        1.6 #7：无请求级能力且未显式 server= 时返回 200+空列表+capability。
        1.6 阶段二：sort/order 服务端排序（白名单列，完整筛选集口径；
        无效值回退 start_ts desc）。
        """
        sid, capability = _perf_source()
        server_id = server or sid
        try:
            limit = max(1, min(int(limit), 5000))
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            limit, offset = 500, 0
        pid: int | None = None
        if profile_id not in (None, ""):
            try:
                pid = int(profile_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="profile_id 无效")
        if server_id is None:
            return {"server_id": None, "total": 0, "limit": limit,
                    "offset": offset, "requests": [],
                    "capability": capability}
        # 1.6 阶段二：排序白名单——非法列/方向静默回退默认（不 422，前端可重放）
        _sort_cols = {"start_ts", "prompt_tokens", "output_tokens",
                      "decode_tok_s", "first_token_s", "finish"}
        sort_col = sort if sort in _sort_cols else "start_ts"
        sort_order = "asc" if order == "asc" else "desc"
        rows = db.get_perf_requests(
            server_id, start, end, limit, offset, profile_id=pid,
            finish=finish or None, instance_id=instance_id or None,
            reuse=reuse or None, sort=sort_col, order=sort_order)
        total = db.count_perf_requests(
            server_id, start, end, profile_id=pid,
            finish=finish or None, instance_id=instance_id or None,
            reuse=reuse or None)
        return {
            "server_id": server_id,
            "total": total,
            "limit": limit,
            "offset": offset,
            "requests": rows,
            "capability": capability,
        }

    @app.get("/api/perf/requests.csv")
    async def api_perf_requests_csv(
        server: str | None = None,
        start: float | None = None,
        end: float | None = None,
        profile_id: str | None = None,
        finish: str | None = None,
        instance_id: str | None = None,
        reuse: str | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> Response:
        """
        1.4.0 §5：请求级性能历史 CSV 导出（UTF-8 with BOM，Excel 直接打开）。

        - 与 /api/perf/requests 相同的 server/窗口/配置档案筛选，但**不分页**
          （§1.6.1 ④：limit=None 单条原子查询导出**全部**匹配行——不再 50000
          截断；并发新增下快照一致、不重不漏）；
        - 时间列输出 ISO-8601 本地时间（与页面一致），另附 epoch 秒原始值；
        - 只含指标数据，绝不含请求正文/回答/思考内容（表里本来就没有）；
        - 1.6 #7：无请求级能力且未显式 server= 时导出仅表头的空 CSV（200）。
        """
        sid, _capability = _perf_source()
        server_id = server or sid
        pid: int | None = None
        if profile_id not in (None, ""):
            try:
                pid = int(profile_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="profile_id 无效")
        # 与 daily.csv 相同模式：DB 读在事件循环线程（快），CSV 构建放 to_thread
        # （to_thread 工作线程里再用 sqlite 连接会触发 check_same_thread）。
        if server_id is None:
            rows, names = [], {}
        else:
            # 1.6.0 问题1：CSV 导出遵循与 JSON 端点相同的排序白名单（非法
            # 值静默回退 start_ts desc）——前端导出按钮携带用户当前排序
            _sort_cols = {"start_ts", "prompt_tokens", "output_tokens",
                          "decode_tok_s", "first_token_s", "finish"}
            sort_col = sort if sort in _sort_cols else "start_ts"
            sort_order = "asc" if order == "asc" else "desc"
            rows = db.get_perf_requests(
                server_id, start, end, None, 0, pid,
                finish=finish or None, instance_id=instance_id or None,
                reuse=reuse or None, sort=sort_col, order=sort_order)
            # 配置档案 id -> 名称（导出里带上人类可读名，未知档案留空）
            names = {}
            try:
                for c in db.list_perf_configs(server_id):
                    if c.get("id") is not None:
                        names[int(c["id"])] = c.get("name") or ""
            except Exception:
                logger.warning("perf CSV: 读取配置档案名称失败（不影响导出）", exc_info=True)
        body = await asyncio.to_thread(_build_perf_csv_body, rows, names)
        filename = "TokenMonitor_perf_requests_" + time.strftime("%Y%m%d_%H%M%S") + ".csv"
        logger.info("Perf CSV exported: %s (%d rows)", filename, len(rows))
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # 1.5.0 D4：/api/perf/stats 短 TTL 缓存——键=(规范化参数)，值=(db 写版本,
    # computed_at, payload)。对比页/报告页高频轮询同参数，compute_stats 最多
    # 扫 5 万行 ×2（主查询 + 基线）；命中直接返回。任何 perf 写入（db.py
    # record/prune 递增 _perf_write_version）立即失效——滑动窗口（end=None）
    # 的数据变化必伴随写入，版本一致即不会读到旧数据；TTL 只是兜底。
    # 缓存只存在于本 app 实例（build_app 闭包），测试间不共享。
    _perf_stats_cache: dict = {}
    _PERF_STATS_CACHE_TTL_S = 5.0

    @app.get("/api/perf/stats")
    async def api_perf_stats(
        server: str | None = None,
        start: float | None = None,
        end: float | None = None,
        profile_id: str | None = None,
        baseline_id: str | None = None,
        finish: str | None = None,
        instance_id: str | None = None,
        reuse: str | None = None,
    ) -> dict:
        """
        1.4.1 §4/§5：请求级统计聚合（对比页/报告的唯一统计口径）。

        - 服务端对筛选窗口内**全量**请求行计算：样本数/均值/中位数/P95、
          加权草稿接受率（Σaccepted/Σoffered）、上下文分桶、相关性、异常计数、
          按配置档案分组；分页接口只用于展示，不参与统计；
        - 上限 50000 行防御性截断（truncated=true 时前端明确提示）；
        - 1.4.2 §5：选定配置档案时返回 **同窗对比基线** baseline——同一时间窗、
          同筛选（finish/instance_id/reuse）、不限配置档案的全量统计；未选档案
          时 baseline=null（自己和自己比没有意义）；
        - 1.6 #9：baseline_id 显式指定基线档案——同窗同筛选、仅该档案的统计
          （优先于 1.4.2 的"不限档案"回退）；无效值 422；
        - 纯聚合计算放 to_thread，不阻塞事件循环，也不影响 1s 采集；
        - 1.6 #7：无请求级能力且未显式 server= 时返回 200+空统计+capability
          （compute_stats([]) 本就是 Strata 无数据的合法路径；不写缓存）。
        """
        sid, capability = _perf_source()
        server_id = server or sid
        pid: int | None = None
        if profile_id not in (None, ""):
            try:
                pid = int(profile_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="profile_id 无效")
        # 1.6 #9：baseline_id 显式基线档案——同窗同筛选、仅该档案；无效值 422
        bid: int | None = None
        if baseline_id not in (None, ""):
            try:
                bid = int(baseline_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="baseline_id 无效")
        f_kw = dict(finish=finish or None, instance_id=instance_id or None,
                    reuse=reuse or None)
        if server_id is None:
            return {
                "server_id": None,
                "window": {"start": start, "end": end},
                "truncated": False,
                "stats": strata_perf.compute_stats([]),
                "baseline": None,
                "capability": capability,
            }
        # D4 缓存查找：参数 + 写版本 + TTL 三条件同时满足才命中
        cache_key = (server_id, start, end, pid, bid,
                     f_kw["finish"], f_kw["instance_id"], f_kw["reuse"])
        version = getattr(db, "_perf_write_version", 0)
        hit = _perf_stats_cache.get(cache_key)
        if hit is not None and hit[0] == version \
                and (time.time() - hit[1]) <= _PERF_STATS_CACHE_TTL_S:
            return hit[2]
        if len(_perf_stats_cache) > 256:  # 防御：参数空间异常大（脚本扫描）时清空重聚
            _perf_stats_cache.clear()
        # §12-R2（§4）：取 50001 行区分"正好 50000"与">50000"——旧
        # len(rows)>=50000 在正好 50000 行时误报截断（LIMIT 50000 无法区分）；
        # 多取一行，>50000 才截断并裁回 50000。
        rows = db.get_perf_requests(server_id, start, end, 50001, 0, pid, **f_kw)
        truncated = len(rows) > 50000
        if truncated:
            rows = rows[:50000]
        stats = await asyncio.to_thread(strata_perf.compute_stats, rows)
        # 同窗基线：1.6 #9 baseline_id 指定时仅该档案（同窗同筛选）；
        # 否则按 1.4.2 §5——选定档案时用不限档案的全量，未选档案时 null
        baseline = None
        if bid is not None:
            base_rows = db.get_perf_requests(
                server_id, start, end, 50000, 0, bid, **f_kw)
            baseline = await asyncio.to_thread(strata_perf.compute_stats, base_rows)
        elif pid is not None:
            base_rows = db.get_perf_requests(
                server_id, start, end, 50000, 0, None, **f_kw)
            baseline = await asyncio.to_thread(strata_perf.compute_stats, base_rows)
        # 档案分组补人类可读名（未知档案保持 null，不造名）
        if stats.get("profiles"):
            names: dict[int, str] = {}
            try:
                for c in db.list_perf_configs(server_id):
                    if c.get("id") is not None:
                        names[int(c["id"])] = c.get("name") or ""
            except Exception:
                logger.warning("perf stats: 读取配置档案名称失败（不影响聚合）", exc_info=True)
            for p in stats["profiles"]:
                key = p.get("profile_id")
                if key is not None:
                    p["name"] = names.get(int(key)) or None
        payload = {
            "server_id": server_id,
            "window": {"start": start, "end": end},
            "truncated": truncated,
            "stats": stats,
            "baseline": baseline,
        }
        _perf_stats_cache[cache_key] = (version, time.time(), payload)
        return payload

    @app.get("/api/perf/config-events")
    async def api_perf_config_events(server: str | None = None,
                                     limit: int = 500,
                                     start: float | None = None,
                                     end: float | None = None) -> dict:
        """1.4.2 §5：配置事件时间线（startup/poll/reconnect/backfill 观测）。

        ts 倒序；source 标明观测来源；request_count 为 backfill 轮拉取条数。
        1.6 #7：无请求级能力且未显式 server= 时返回 200+空列表+capability。
        1.6 阶段一·修复6：start/end 窗口参数（[start, end) epoch 秒）——events
        只含窗口内事件；baseline=窗口起点前最后一条配置事件（时间线首段的既有
        配置起点；None 时前端标"未知配置"段）。
        """
        sid, capability = _perf_source()
        server_id = server or sid
        try:
            limit = max(1, min(int(limit), 5000))
        except (TypeError, ValueError):
            limit = 500
        if server_id is None:
            return {"server_id": None, "events": [], "baseline": None,
                    "capability": capability}
        events = db.get_perf_config_events(server_id, limit,
                                           start_ts=start, end_ts=end)
        baseline = None
        if start is not None:
            baseline = db.get_perf_config_baseline(server_id, start)
        return {"server_id": server_id, "events": events,
                "baseline": baseline, "capability": capability}

    @app.get("/api/perf/config-diff")
    async def api_perf_config_diff(server: str | None = None,
                                    start: float | None = None,
                                    end: float | None = None,
                                    limit: int = 2000) -> dict:
        """1.5.1 #1：旧数据只读差异清单——每条已存请求的 profile_id 与
        "事件时间线优先"重算结果对比，不改写任何表。uncertain=True 的行
        无任何事件/档案证据，保留原 profile_id 并标识不确定（不当作确定
        修正）；changed=True 的行重算结果不同且确有证据。
        1.6 #7：无请求级能力且未显式 server= 时返回 200+空清单+capability。"""
        sid, capability = _perf_source()
        server_id = server or sid
        try:
            limit = max(1, min(int(limit), 5000))
        except (TypeError, ValueError):
            limit = 2000
        if server_id is None:
            return {"server_id": None, "count": 0, "changed": 0,
                    "uncertain": 0, "diff": [], "capability": capability}
        rows = db.diff_perf_request_attribution(server_id, start, end, limit)
        return {
            "server_id": server_id,
            "count": len(rows),
            "changed": sum(1 for r in rows if r["changed"]),
            "uncertain": sum(1 for r in rows if r["uncertain"]),
            "diff": rows,
            "capability": capability,
        }

    def _is_local_server(server_id: str) -> bool:
        """server_id (host:port) 是否本机（回环地址 / localhost）。"""
        host = server_id.split(":")[0].lower() if server_id else ""
        return host in ("127.0.0.1", "localhost", "::1")

    def _strata_model_public(c) -> dict | None:
        """Strata 模型元数据（API 暴露；model_file_name 已按文件名脱敏）。"""
        info = c.model_info
        if not info:
            return None
        out = {
            "model": info.get("model"),
            "model_loaded": info.get("model_loaded"),
            "context_window": info.get("context_window"),
            "vision_supported": info.get("vision_supported"),
            "input_modalities": info.get("input_modalities"),
            "output_modalities": info.get("output_modalities"),
            "total_slots": info.get("total_slots"),
            "is_sleeping": info.get("is_sleeping"),
            "build_info": info.get("build_info"),
            "model_file_name": info.get("model_file_name"),
        }
        return out

    # ---------- 1.3.2：Strata 延迟直方图 / 按需请求 / uptime / 硬件趋势 ----------

    @app.get("/api/strata/latency")
    async def api_strata_latency(request: Request, minutes: int = 60, series: bool = False) -> dict:
        """
        请求延迟分位数（1.3.2；TTFT / ITL / E2E 的 P50/P95）。

        - 数据源：latency_histogram 表（采集层 15s 采样的 bucket delta）；
          窗口内按 le 对 delta 求和后用经典 histogram_quantile 估计；
        - ITL 是**每请求平均 token 间隔**的估计分布（decode_s/(output-1) 构造），
          不是逐 token 采样——UI 必须标注；
        - count=0 的窗口 p50/p95=null（不是 0ms）；
        - minutes 上限 24h（防大查询）；非 Strata 后端 404。
        - series=true（1.5.0 B3）：另返回按时间桶聚合的分位数时序——
          bucket_s=max(15,minutes) 使任意窗口恒 ~60 点；无样本桶
          count=0 → p50/p95=null（前端断线，不插 0）。默认 false 不返回。
        """
        provider = getattr(collector, "provider_id", "llamacpp")
        if provider != "strata":
            raise HTTPException(status_code=404, detail="not a Strata backend")
        from prometheus_parser import histogram_quantile, le_sort_key
        minutes = max(1, min(int(minutes or 60), 1440))
        end = collector.clock.now()
        start = end - minutes * 60
        # 零 delta 桶不落库：用采集器已知的完整 le 轴补零，
        # 否则窗口聚合丢失桶下界，histogram_quantile 插值偏低
        # （如 (1, 2.5] 的样本被当成 (0, 2.5]）。
        le_axes = {}
        if hasattr(collector, "known_le_axes"):
            le_axes = collector.known_le_axes()
        out: dict = {}
        for mkey in ("ttft", "itl", "e2e"):
            bucket_totals = db.get_latency_histogram(mkey, start, end)
            axis = le_axes.get(mkey) or []
            if axis:
                for le_raw in axis:
                    bucket_totals.setdefault(le_raw, 0.0)
            total = sum(v for k, v in bucket_totals.items() if k != "+Inf")
            out[mkey] = {
                "p50": histogram_quantile(0.50, bucket_totals, total_count=total),
                "p95": histogram_quantile(0.95, bucket_totals, total_count=total),
                "count": int(total) if total else 0,
            }
        out_series = None
        if series:
            # 1.5.0 B3：时间桶分位数时序。bucket_s 取整秒（15min→15s 桶 …
            # 1440min→1440s 桶，恒 ~60 点）；纯整数运算避免引入 math。
            bucket_s = max(15, int(minutes))
            n_buckets = (int(minutes) * 60 + bucket_s - 1) // bucket_s
            out_series = {"bucket_s": bucket_s, "metrics": {}}
            for mkey in ("ttft", "itl", "e2e"):
                bucketed = db.get_latency_histogram_series(mkey, start, end, bucket_s)
                axis = le_axes.get(mkey) or []
                points = []
                for i in range(n_buckets):
                    t = start + i * bucket_s
                    totals = bucketed.get(i)
                    if totals is None:
                        points.append({"t": t, "p50": None, "p95": None, "count": 0})
                        continue
                    b_totals = dict(totals)
                    for le_raw in axis:
                        b_totals.setdefault(le_raw, 0.0)
                    b_total = sum(v for k, v in b_totals.items() if k != "+Inf")
                    points.append({
                        "t": t,
                        "p50": histogram_quantile(0.50, b_totals, total_count=b_total),
                        "p95": histogram_quantile(0.95, b_totals, total_count=b_total),
                        "count": int(b_total) if b_total else 0,
                    })
                out_series["metrics"][mkey] = points
        return {
            "provider": "strata",
            "minutes": minutes,
            "metrics": out,
            "series": out_series,
            "itl_is_estimate": True,
            "server_id": collector.server_id,
        }

    @app.get("/api/strata/requests")
    async def api_strata_requests(request: Request, limit: int = 60) -> dict:
        """
        按需"查看更多"最近请求（1.3.2；/metrics?requests=all，30s 内存缓存）。

        - limit<=20 时直接复用轮询循环已抓的内存数据（不发额外请求）；
        - limit>20 时触发一次按需全量抓取（TTL 缓存防抖）；
        - 非 Strata 后端 404。
        """
        provider = getattr(collector, "provider_id", "llamacpp")
        if provider != "strata":
            raise HTTPException(status_code=404, detail="not a Strata backend")
        limit = max(1, min(int(limit or 60), 200))
        c = collector
        entries, ok = c.recent_requests, True
        if limit > len(c.recent_requests):
            entries, ok = await c.fetch_all_requests(limit=limit)
        return {
            "provider": "strata",
            "available": ok,
            "count": len(entries),
            "limit": limit,
            "requests": entries,
        }

    # 1.5.0 A18：/api/strata/uptime 已删除——无前端消费者；uptime 数据仍由
    # /api/strata/live 的 "uptime" 字段暴露（collector._uptime_info 不变）。

    @app.get("/api/strata/hardware-trend")
    async def api_strata_hardware_trend(request: Request, minutes: int = 60) -> dict:
        """
        Strata 主机硬件历史趋势（1.3.2；PCIe RX/TX / GPU 利用率等）。

        - 数据源：strata_hardware 表（采集层 15s 采样落库）；
        - 与本机「系统」页的 system_samples 明确区分（来源=Strata 主机，
          可能远程）；超过 2000 点自动降采样；非 Strata 后端 404。
        """
        provider = getattr(collector, "provider_id", "llamacpp")
        if provider != "strata":
            raise HTTPException(status_code=404, detail="not a Strata backend")
        minutes = max(1, min(int(minutes or 60), 1440))
        end = collector.clock.now()
        start = end - minutes * 60
        rows = db.get_strata_hardware_range(collector.server_id, start, end)
        return {
            "provider": "strata",
            "server_id": collector.server_id,
            "server_local": _is_local_server(collector.server_id),
            "minutes": minutes,
            "points": len(rows),
            "series": rows,
        }

    # ---------- 数据管理（Phase 8） ----------

    @app.get("/api/data/info")
    async def api_data_info(request: Request) -> dict:
        """
        存储信息：数据库路径/大小、WAL 大小、记录日期范围、行数、备份数/总大小、
        数据库健康（Phase 11：health / journal_mode / 最近成功自动备份）。

        数据库文件尚不存在（尚未有成功采集）时返回 0 / null，不报 500。
        远程只读客户端：database_path / last_auto_backup.path 只返回文件名
        （不泄漏 Windows 用户名 / %LOCALAPPDATA% 目录结构）。
        """
        p = Path(db.path)
        backups = backup_mgr.list_backups()
        backup_count = len(backups)
        backup_total_size = sum(b["size"] for b in backups)
        wal_p = Path(str(p) + "-wal")
        wal_size = wal_p.stat().st_size if wal_p.is_file() else 0
        last_auto = db.get_last_backup("automatic") if p.is_file() else None
        base = {
            "database_path": _expose_path(request, str(db.path)),
            "database_size_bytes": p.stat().st_size if p.is_file() else 0,
            "wal_size_bytes": wal_size,
            "database_health": db.health,
            "database_health_detail": db.health_detail,
            "journal_mode": db.journal_mode,
            "first_recorded_date": None,
            "last_recorded_date": None,
            "recorded_days": 0,
            "daily_rows": 0,
            "live_samples": 0,
            "gpu_samples": 0,
            "backup_count": backup_count,
            "backup_total_size_bytes": backup_total_size,
            "last_auto_backup": (
                {"path": _expose_path(request, last_auto["path"]),
                 "timestamp": last_auto["timestamp"]}
                if last_auto else None
            ),
        }
        if not p.is_file():
            return base
        info = db.get_data_info()
        base.update({
            "first_recorded_date": info["first_recorded_date"],
            "last_recorded_date": info["last_recorded_date"],
            "recorded_days": info["daily_rows"],
            "daily_rows": info["daily_rows"],
            "live_samples": info["live_samples"],
            "gpu_samples": db.get_gpu_sample_count(),
        })
        return base

    def _export_date_range(preset: str | None, start_date: str | None,
                           end_date: str | None) -> tuple[str | None, str | None]:
        """
        B5（1.5.0 阶段四）：导出范围参数 -> 日历日期区间（与 /api/daily 同源）。

        自定义 start/end 优先（此处校验合法性）；preset 24h/7d/30d 映射自然日
        窗口（24h=今天；7d=近 7 个日历日；30d=近 30 个），all/无参数 = 不限。
        此前 daily.csv/gpu_daily.csv 未声明 preset，FastAPI 静默忽略未声明
        查询参数——按 preset 导出实际拿到全部历史（静默失配）。
        """
        if start_date is not None or end_date is not None:
            if start_date is None or end_date is None:
                raise HTTPException(status_code=400, detail="start_date 与 end_date 必须同时提供")
            s_s = _parse_calendar_date(start_date)
            e_s = _parse_calendar_date(end_date)
            if s_s is None or e_s is None or s_s > e_s:
                raise HTTPException(status_code=400, detail="start_date / end_date 非法")
            return s_s, e_s
        now = collector.clock.now()
        if not preset or preset == "all":
            return None, None
        days = {"24h": 1, "7d": 7, "30d": 30}.get(preset)
        if days is None:
            raise HTTPException(status_code=400, detail="未知 preset")
        return local_date(now - (days - 1) * 86400), local_date(now)

    @app.get("/api/data/export/daily.csv")
    async def api_export_daily_csv(preset: str | None = None,
                                   start_date: str | None = None,
                                   end_date: str | None = None) -> Response:
        """
        导出 daily_usage 为 CSV：UTF-8 with BOM（Windows Excel 直接打开不乱码），
        数字为原始整数（不做 1.2M 缩写），日期 YYYY-MM-DD。

        1.1.2：支持 start_date / end_date（'YYYY-MM-DD'，服务器本机日历日）
        按当前查看范围导出（使用页"导出 CSV"按钮传参）；不传 = 全部历史。
        1.5.0（B5）：支持 preset（24h/7d/30d/all，历史页 Range 同源口径）——
        此前前端恒带 preset= 而端点未声明，被静默忽略导致导出全量历史。
        新增 reuse_rate_percent 列 = 缓存复用 Token / (Prompt + 缓存复用) * 100
        （分母为 0 时为空；术语与页面一致——缓存复用率）。
        """
        s_s, e_s = _export_date_range(preset, start_date, end_date)
        rows = db.get_daily_usage() if Path(db.path).is_file() else []
        if s_s:
            rows = [r for r in rows if s_s <= r["date"] <= e_s]
        # AUDIT-DB-003：同 /api/daily——live 样本一次取全按日分组（避免逐日全量扫）
        try:
            all_live = db.get_live_samples(hours=None)
        except Exception:
            all_live = []
        # AUDIT-1.1.1 PERF-1111-013：DB 读取在事件循环线程（快），CSV 构建
        # （逐行 _day_quality 的 gap_stats 聚合查询，数百~数千行）放 to_thread
        body = await asyncio.to_thread(_build_daily_csv_body, rows, all_live)
        filename = "TokenMonitor_daily_" + time.strftime("%Y%m%d_%H%M%S") + ".csv"
        logger.info("CSV exported: %s (%d rows)", filename, len(rows))
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/data/export/gpu_daily.csv")
    async def api_export_gpu_daily_csv(preset: str | None = None,
                                       start_date: str | None = None,
                                       end_date: str | None = None) -> Response:
        """
        导出 gpu_daily 为 CSV（UTF-8 with BOM，Excel 直接打开）。

        平均值由后端计算（avg = sum/count；count=0 为空）；
        energy_wh 为采样估算值，随原样导出。
        1.5.0（B5）：与 daily.csv 同支持 preset / start_date / end_date 范围
        （此前无任何参数，历史页按 Range 导出 GPU 日报实际拿到全部历史）。
        """
        s_s, e_s = _export_date_range(preset, start_date, end_date)
        rows = db.get_gpu_daily()
        if s_s:
            rows = [r for r in rows if s_s <= r["date"] <= e_s]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "date", "gpu_uuid", "gpu_name",
            "avg_utilization", "max_utilization",
            "avg_memory_used_mb", "max_memory_used_mb",
            "avg_temperature", "max_temperature",
            "avg_power_w", "max_power_w",
            "energy_wh",
        ])
        for r in rows:
            writer.writerow([
                r["date"],
                _csv_safe_text(r["gpu_uuid"]),   # AUDIT-SEC-003：外部文本（nvidia-smi）
                _csv_safe_text(r["gpu_name"]),
                round(r["utilization_sum"] / r["utilization_count"], 2) if r["utilization_count"] else "",
                r["utilization_max"] if r["utilization_max"] is not None else "",
                round(r["memory_used_sum_mb"] / r["memory_used_count"], 1) if r["memory_used_count"] else "",
                r["memory_used_max_mb"] if r["memory_used_max_mb"] is not None else "",
                round(r["temperature_sum"] / r["temperature_count"], 1) if r["temperature_count"] else "",
                r["temperature_max"] if r["temperature_max"] is not None else "",
                round(r["power_sum_w"] / r["power_count"], 1) if r["power_count"] else "",
                r["power_max_w"] if r["power_max_w"] is not None else "",
                round(r["energy_wh"], 3) if r["energy_wh"] else "",
            ])
        filename = "TokenMonitor_gpu_daily_" + time.strftime("%Y%m%d_%H%M%S") + ".csv"
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")  # utf-8-sig：BOM + UTF-8
        logger.info("GPU CSV exported: %s (%d rows)", filename, len(rows))
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # ---------- Round-5 History 页：采集缺口 / 监控事件 CSV 导出 ----------
    # Gap 来源/原因/风险的中英文标签（导出用；与前端展示层同一语义）。
    _GAP_SOURCE_CSV = {"llama": "llama.cpp", "gpu": "GPU", "application": "TokenMonitor",
                       "system": "系统"}
    _GAP_REASON_CSV = {
        "server_offline": "llama.cpp 服务不可达",
        "monitor_restart": "TokenMonitor 重启",
        "system_pause_or_sleep": "系统休眠",
        "invalid_metrics": "采集超时/异常",
        "unknown": "原因未确定",
    }
    _GAP_RISK_CSV = {
        # token_recoverable + possible_token_loss -> 风险级别
        (0, 1): "可能丢失",
        (0, 0): "时间归属不确定",
        (1, 0): "无",
        (1, 1): "可能丢失",
    }

    def _gap_risk_csv(recov: int, lost: int) -> str:
        return _GAP_RISK_CSV.get((bool(recov), bool(lost)),
                                 "可能丢失" if lost else ("时间归属不确定" if not recov else "无"))

    @app.get("/api/data/export/gaps.csv")
    async def api_export_gaps_csv(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        source: str | None = None,
        risk: str | None = None,
    ) -> Response:
        """
        采集缺口 CSV（UTF-8 BOM，Excel 直接打开）。遵守当前时间范围 + 来源/风险筛选
        （§199-205）。分页拉取全部范围内缺口（cursor 循环，避免单次物化整表）。
        文件名 TokenMonitor-Gaps-<start>_to_<end>.csv（§205）。
        """
        start_ts, end_ts = _history_range_ts(preset, start_date, end_date)
        if source not in (None, "llama", "gpu", "application", "system"):
            source = None
        if risk not in (None, "lost", "time_uncertain"):
            risk = None
        all_rows: list[dict] = []
        cursor = None
        while True:
            rows = db.get_gaps_range(start_ts=start_ts, end_ts=end_ts, source=source,
                                     risk=risk, cursor=cursor, limit=200)
            all_rows.extend(rows)
            if not rows or len(rows) < 200:
                break
            cursor = (rows[-1]["start_timestamp"], rows[-1]["id"])
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["start_time", "end_time", "duration_seconds", "source",
                         "reason", "token_risk", "token_loss_possible"])
        for g in all_rows:
            def _iso(ts):
                try:
                    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    return ""
            writer.writerow([
                _iso(g["start_timestamp"]),
                _iso(g["end_timestamp"]),
                round(float(g["duration_seconds"]), 2),
                _GAP_SOURCE_CSV.get(g["source"], g["source"] or ""),
                _GAP_REASON_CSV.get(g["reason"], g["reason"] or "原因未确定"),
                _gap_risk_csv(int(g["token_recoverable"]), int(g["possible_token_loss"])),
                "yes" if g["possible_token_loss"] else "no",
            ])
        s_iso = datetime.fromtimestamp(int(start_ts)).strftime("%Y-%m-%d") if start_ts else "all"
        e_iso = datetime.fromtimestamp(int(end_ts)).strftime("%Y-%m-%d")
        filename = f"TokenMonitor-Gaps-{s_iso}_to_{e_iso}.csv"
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")
        logger.info("Gaps CSV exported: %s (%d rows)", filename, len(all_rows))
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/data/export/events.csv")
    async def api_export_events_csv(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        category: str | None = None,
        search: str | None = None,
        min_severity: str | None = None,
        source: str | None = None,
        server: str | None = None,
        model: str | None = None,
    ) -> Response:
        """
        监控事件 CSV（UTF-8 BOM）。遵守当前时间范围 + 分类/搜索筛选（§206-210）。
        v1.7 Iris：与事件列表同口径——补 min_severity/source/server/model 筛选。
        分页拉取全部范围内事件。字段 timestamp/category/event_type/display_title/
        source/detail/severity/raw_event_type（§208）。
        """
        start_ts, end_ts = _history_range_ts(preset, start_date, end_date)
        cat_types, cat_excl = _event_category_filter(category)
        search = (search or "").strip() or None
        title_types = _event_title_match_types(search) if search else None
        if min_severity not in (None, "warning", "error"):
            min_severity = None
        all_rows: list[dict] = []
        cursor = None
        while True:
            rows = db.get_events_range(start_ts=start_ts, end_ts=end_ts, category=cat_types,
                                       category_exclude=cat_excl,
                                       min_severity=min_severity,
                                       search=search, cursor=cursor, limit=200,
                                       title_match_types=title_types,
                                       source=(source or "").strip() or None,
                                       server_url=(server or "").strip() or None,
                                       model=(model or "").strip() or None)
            all_rows.extend(rows)
            if not rows or len(rows) < 200:
                break
            cursor = (rows[-1]["timestamp"], rows[-1]["id"])
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["timestamp", "category", "event_type", "display_title",
                         "source", "detail", "severity", "raw_event_type"])
        for r in all_rows:
            et = r["event_type"]
            if et == "strata_request_event":
                ev_label = _STRATA_REQUEST_EVENT_LABELS.get(
                    (r.get("details") or {}).get("event"))
                title = ev_label or "Strata 请求事件"
                cat, sev = "服务", (r.get("severity") or "info")
            else:
                pres = EVENT_PRESENTATION.get(et)
                title = pres[0] if pres else "未知事件"
                cat = pres[1] if pres else "其它"
                sev = pres[2] if (pres and pres[2] is not None) else (r.get("severity") or "info")
            try:
                detail = json.dumps(r.get("details") or {}, ensure_ascii=False)
            except Exception:
                detail = str(r.get("details") or "")
            def _iso(ts):
                try:
                    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    return ""
            writer.writerow([
                _iso(r["timestamp"]), cat, title, r.get("source") or "",
                detail, sev, et,
            ])
        s_iso = datetime.fromtimestamp(int(start_ts)).strftime("%Y-%m-%d") if start_ts else "all"
        e_iso = datetime.fromtimestamp(int(end_ts)).strftime("%Y-%m-%d")
        filename = f"TokenMonitor-Events-{s_iso}_to_{e_iso}.csv"
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")
        logger.info("Events CSV exported: %s (%d rows)", filename, len(all_rows))
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/data/backup", dependencies=[Depends(_require_loopback)])
    async def api_backup_db() -> Response:
        """
        手动数据库备份（Phase 11）：SQLite Backup API 一致性快照（WAL 安全，
        非文件复制）-> manual_monitor_YYYYMMDD_HHMMSS.db；备份后 quick_check 验证。
        手动备份永不参与自动轮转。to_thread 执行，不阻塞事件循环。
        corrupt 数据库也允许备份（救援路径）。local-only。
        """
        result = await asyncio.to_thread(backup_mgr.create_backup, "manual")
        now = default_clock.now()
        if result.success:
            db.record_backup("manual", result.path, result.size, result.verified,
                             success=True, now=now)
            db.record_event("backup_created", "info", "backup",
                            {"path": result.path, "type": "manual"}, now=now)
            logger.info("Database backup created: %s (%d bytes, verified)",
                        Path(result.path).name, result.size or 0)
            return JSONResponse(status_code=200, content={
                "success": True,
                "file": result.path,
                "size_bytes": result.size,
                "verified": result.verified,
                "created_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            })
        db.record_backup("manual", result.path, None, False, success=False, now=now)
        db.record_event("backup_created", "error", "backup",
                        {"path": result.path, "type": "manual", "error": result.error}, now=now)
        return JSONResponse(status_code=200, content={
            "success": False,
            "error": {"code": "BACKUP_FAILED", "message": result.error or "备份失败"},
        })

    @app.get("/api/data/backups")
    async def api_list_backups() -> list[dict]:
        """
        备份列表（newest first，最近 20 个）：automatic / manual / legacy 三类。
        verified: backup_history 中最近一次该文件的验证结果
        （true=quick_check 通过 / false=未通过 / null=无记录，如早期 legacy 备份）。
        """
        hist = {}
        if db.health not in ("corrupt", "unavailable"):
            for h in db.get_backup_history(limit=200):
                name = Path(h["path"]).name if h.get("path") else None
                if name and name not in hist:
                    hist[name] = bool(h["verified"])
        out: list[dict] = []
        for item in backup_mgr.list_backups()[:20]:
            out.append({
                "filename": item["name"],
                "kind": item["kind"],
                "created_at": datetime.fromtimestamp(item["mtime"]).isoformat(timespec="seconds"),
                "size_bytes": item["size"],
                "verified": hist.get(item["name"]),
            })
        return out

    # ------------------------------------------------------------------
    # Phase 11：数据健康 / 数据质量 / 数据库检查
    # ------------------------------------------------------------------

    def _db_healthy_guard() -> bool:
        """corrupt / unavailable / incompatible 时返回 True（调用方应拒绝修改类操作）。"""
        return db.health in ("corrupt", "unavailable", "incompatible")

    def _schema_status_from_health() -> str:
        """
        History 页数据库状态模型（§240-262）：把 db.health 映射为 4 态展示语义。
        - healthy      -> normal          （版本匹配或已迁移，可读写）
        - incompatible -> readonly_compat （DB schema 比 app 新，只读打开，§241-247）
        - warning      -> readonly        （降级/保护态，只读）
        - corrupt/unavailable -> abnormal （损坏/不可用，§249-250）
        WAL 只作 Secondary，不改变该 4 态。
        """
        return {
            "healthy": "normal",
            "incompatible": "readonly_compat",
            "warning": "readonly",
            "corrupt": "abnormal",
            "unavailable": "abnormal",
        }.get(db.health, "normal")

    @app.get("/api/_diag/looplag")
    async def api_looplag() -> dict:
        """1.6.0 验收⑤：事件循环滞后诊断——监视窗口内最大滞后/超阈计数/
        最近 600 样本环（timestamp, lag_ms）。内部端点，前端不消费。"""
        return getattr(app.state, "looplag",
                       {"error": "monitor not started", "last": []})

    @app.get("/api/_diag/dbprobe")
    async def api_dbprobe() -> dict:
        """1.6.0 验收⑤：按需 SQLite 诊断探针——代表查询计时 + PRAGMA 快照。

        内部诊断端点（下划线前缀）：前端不消费，供性能复测使用。
        查询同步执行于事件循环（正是要测的口径：同步计算阻塞 loop），
        计时含 Python→SQLite 完整往返；锁等待见 PRAGMA busy_timeout 与
        服务端日志「database is locked」。
        """
        from time import perf_counter
        conn = db._connect()
        now = time.time()

        def _q(sql, params=()):
            t0 = perf_counter()
            rows = conn.execute(sql, params).fetchall()
            return {"ms": round((perf_counter() - t0) * 1000, 3),
                    "rows": len(rows)}

        queries = {
            "count_live": _q("SELECT COUNT(*) FROM live_samples"),
            "live_window_1h": _q(
                "SELECT timestamp FROM live_samples WHERE timestamp >= ? "
                "ORDER BY timestamp", (now - 3600,)),
            "perf_page100": _q(
                "SELECT * FROM perf_requests ORDER BY id DESC LIMIT 100"),
            "events_page100": _q(
                "SELECT * FROM monitor_events ORDER BY timestamp DESC, id DESC LIMIT 100"),
            "gaps_recent100": _q(
                "SELECT * FROM data_gaps ORDER BY start_timestamp DESC LIMIT 100"),
            "daily_recent30": _q(
                "SELECT * FROM daily_usage ORDER BY date DESC LIMIT 30"),
        }
        pragma = {}
        for p in ("page_size", "page_count", "freelist_count",
                  "journal_mode", "busy_timeout"):
            try:
                pragma[p] = conn.execute("PRAGMA " + p).fetchone()[0]
            except Exception:
                pragma[p] = None
        return {"queries": queries, "pragma": pragma,
                "note": "synchronous query timing includes Python round-trip"}

    @app.get("/api/health")
    async def api_health() -> dict:
        """
        系统健康总览（只读）：
        - application: healthy / degraded（protective mode）
        - database: healthy / warning / corrupt / unavailable（quick_check 状态）
        - collector / gpu: 在线状态
        - last_valid_sample_seconds_ago: 最近一次有效样本距今（None = 尚无）
        - known_data_gaps: 当前未结束缺口（含开始时间/原因）
        - possible_token_loss: 今日是否存在"可能 token 丢失"的缺口
        now 取自 collector.clock（与数据时间戳同源；生产=系统时钟，测试可注入 FakeClock）。
        """
        now = collector.clock.now()
        _, last_valid_ts = db.get_first_and_last_sample()
        # 最近有效样本：collector 内存（本进程）优先，其次 DB 最后一条 live_sample
        collector_last = collector._last_valid[0] if collector._last_valid else None
        valid_ts = max(t for t in (collector_last, last_valid_ts) if t is not None) if (collector_last or last_valid_ts) else None
        today = local_date(now)
        gap_stats = db.get_gap_stats(today) if not _db_healthy_guard() else {
            "gap_count": 0, "possible_token_loss": False,
            "total_gap_seconds": 0.0, "token_recoverable": True,
        }
        open_gap = collector.open_gap_property()
        return {
            "application": "degraded" if db.health != "healthy" else "healthy",
            "database": db.health,
            "database_detail": db.health_detail,
            "journal_mode": db.journal_mode,
            # Round-5：History 页数据库状态模型（§240-262）。
            # schema_status = 数据库健康态 + schema 版本关系的最终展示语义：
            #   normal          正常（版本匹配或已迁移）
            #   readonly_compat 只读兼容模式（DB schema 比当前 app 新，只读打开）
            #   readonly        只读（文件系统只读等保护态）
            #   abnormal        异常（损坏 / 不可用 / 警告）
            "schema_status": _schema_status_from_health(),
            "db_schema_version": db.get_schema_version(),
            "app_schema_version": CURRENT_SCHEMA_VERSION,
            "collector": {
                "llama_online": bool(collector.last_snapshot and collector.last_snapshot.get("online"))
                if collector.last_snapshot else None,
            },
            "gpu": {
                "available": bool(gpu is not None and gpu.available),
            } if gpu is not None else {"available": False},
            "last_valid_sample_seconds_ago": (now - valid_ts) if valid_ts is not None else None,
            "known_data_gaps": open_gap,
            "possible_token_loss": gap_stats["possible_token_loss"],
        }

    # ---------- Round-6 Overview 页：只读聚合端点（§247-§283） ----------
    @app.get("/api/overview")
    async def api_overview(request: Request) -> dict:
        """
        Overview 页只读聚合端点：一次请求返回全部域的**摘要**（不含图表/明细/路径/键）。

        各域独立可用：available / sample_timestamp / stale 逐域给出；前端按域隔离
        渲染与错误处理（单域失败只影响该 Section）。attention 聚合器只消费各模块
        已产出的可靠状态（不重新发明健康判断，§254-§256）。
        """
        now = collector.clock.now()
        today_str = local_date(now)

        # ---- service（推理服务健康 + 指标采集；1.3.0 支持 llama.cpp / Strata） ----
        snap = collector.last_snapshot
        online = None
        if snap is not None:
            online = bool(snap.get("online"))
        provider = getattr(collector, "provider_id", "llamacpp")
        server_state = runtime.server_state if runtime is not None else None
        model_info = runtime.model_info if runtime is not None else None
        if provider == "strata":
            server_state = getattr(collector, "server_state", None)
            # Strata 状态机 -> 服务状态（§32）
            _ST = {
                "ready": "ready", "busy": "busy", "loading": "loading",
                "sleeping": "sleeping", "monitoring_error": "monitoring_error",
                "waiting": "unreachable", "unreachable": "unreachable",
            }
            if server_state in _ST:
                service_status = _ST[server_state]
            elif online is True:
                service_status = "ready"
            elif online is False:
                service_status = "unreachable"
            else:
                service_status = "detecting"
            _si = getattr(collector, "model_info", None)
            service_model = {
                "model_alias": (_si or {}).get("model"),
                "model_file_name": (_si or {}).get("model_file_name"),
                "model_ftype": None,
                "parameter_count": None,
                "model_size_bytes": None,
                "context_size": (_si or {}).get("context_window"),
                "total_slots": (_si or {}).get("total_slots"),
                "vision_supported": (_si or {}).get("vision_supported"),
                "video_supported": None,
                "audio_supported": None,
                "build_info": (_si or {}).get("build_info"),
                "is_sleeping": (_si or {}).get("is_sleeping"),
            } if _si else None
        else:
            if online is True:
                service_status = "ready"  # 就绪
            elif online is False:
                # 健康检查仍正常但指标端点不可达 = 监测异常；健康也失败 = 不可达
                # （1.3.2：sleeping/degraded 也属于"服务层有响应"，指标不可达=监测异常）
                service_status = (
                    "monitoring_error"
                    if server_state in ("ready", "loading", "sleeping", "degraded")
                    else "unreachable"
                )
            else:
                service_status = "detecting"  # 首轮采集未完成
            service_model = _model_summary_public(runtime, request) if runtime is not None else None
        service = {
            "status": service_status,
            "provider": provider,
            "provider_display": {"llamacpp": "llama.cpp", "strata": "Strata"}.get(provider, provider),
            "online": online,
            "server_state": server_state,
            "address": _base_address_public(collector.metrics_url),
            "model": service_model,
            "last_update": collector.last_update,
            # 1.6 项2：采集链四时间戳（检查/成功采样/有效样本/成功写入）——
            # 页头与托盘消费 last_success_at；服务切换时归零
            "last_attempt_at": getattr(collector, "last_attempt_at", None),
            "last_success_at": getattr(collector, "last_success_at", None),
            "sample_timestamp": getattr(collector, "sample_timestamp", None),
            "last_persisted_at": getattr(collector, "last_persisted_at", None),
            "available": online is not None,
        }
        # 上下文窗口：运行时 context_max 优先，回退模型配置 n_ctx（/props 或 /v1/models）
        ctx = None
        if online and snap is not None:
            ctx = snap.get("context_max")
        if ctx is None and model_info:
            ctx = model_info.get("context_size")
        if ctx is None and provider == "strata" and service_model:
            ctx = service_model.get("context_size")
        service["context_window"] = ctx
        # 静态模型元数据（上下文/Slot/模态）——内存态，无 I/O，无需额外缓存

        # ---- usage_today（daily_usage 按本机日历日；与 /api/summary 同源） ----
        rows = db.get_daily_usage()
        today_row = next((r for r in rows if r["date"] == today_str), None) or {}
        usage = _summary_shape(
            (today_row.get("prompt_tokens", 0) or 0),
            (today_row.get("cached_tokens", 0) or 0),
            (today_row.get("output_tokens", 0) or 0),
        )
        denom = usage["prompt_tokens"] + usage["cached_tokens"]
        usage["cache_reuse_rate_percent"] = (
            round(usage["cached_tokens"] / denom * 100.0, 2) if denom > 0 else None
        )  # 分母 0 -> None（UI 显示 --，不显示 0%）；A4：与 usage-summary/range 统一 2 位
        schema_status = _schema_status_from_health()
        usage["db_status"] = schema_status
        usage["available"] = True
        usage["sample_timestamp"] = now

        # ---- inference（实时 live 口径 + runtime slots + 当日 MTP） ----
        latest = db.get_latest_live_sample() if online else None
        # TPS 三态（绝不混淆 0 与不可用）+ 实时口径 + 连续 5 次零值滞后（1.3.4）：
        # - Strata /metrics 是 1s 实时更新，live.tok_s 是服务端实测权威口径
        #   （thinking 阶段 output counter 不增长，DB 窗口 delta=0，不能只靠 DB 样本）；
        # - llama.cpp 保持 DB 窗口口径（/metrics counter delta，/slots 不可用时仍稳健）；
        # - 单次零/缺失保持最近活跃值，连续 5 轮才翻「当前无对应推理活动」。
        _tps_streak = getattr(collector, "_ov_tps_streak", None)
        if _tps_streak is None:
            _tps_streak = {}
            collector._ov_tps_streak = _tps_streak
        if provider == "strata":
            _rt_prompt = _strata_realtime_tps(collector, "prompt")
            _rt_decode = _strata_realtime_tps(collector, "decode")
            # 1.3.6（§8/§26/§31）：确认新鲜空闲时禁用 DB 窗口兜底——
            # live_samples 现优先写引擎实时速率（§10），请求完成后旧样本的
            # 正速率不得再冒充当前吞吐；活动未知/活跃时保持 1.3.5 兜底。
            _fb = _strata_db_fallback_allowed(collector)
            _prompt_value = (
                _rt_prompt if _rt_prompt is not None
                else ((latest or {}).get("prompt_tps") if _fb else None))
            _decode_value = (
                _rt_decode if _rt_decode is not None
                else ((latest or {}).get("decode_tps") if _fb else None))
        else:
            _prompt_value = (latest or {}).get("prompt_tps")
            _decode_value = (latest or {}).get("decode_tps")
        prompt_disp = _ov_tps_display_with_streak(
            _tps_streak, "prompt", _prompt_value,
            bool(online), (latest or {}).get("prompt_delta") is not None,
        )
        decode_disp = _ov_tps_display_with_streak(
            _tps_streak, "decode", _decode_value,
            bool(online), (latest or {}).get("output_delta") is not None,
        )
        # 1.3.6（§31）：有活动推理但暂无速率上报时，提示语不得说
        # 「当前无对应推理活动」——明确当前阶段，等待速率上报/下一轮确认
        if provider == "strata":
            _act_state = (getattr(collector, "activity_state", None)
                          or {}).get("state")
            if prompt_disp.get("display") == "idle" and _act_state in (
                    "reading", "queued"):
                prompt_disp = dict(prompt_disp,
                                   tip="正在处理 Prompt（暂无速率上报）")
            if decode_disp.get("display") == "idle" and _act_state in (
                    "generating", "active_unknown_phase", "draining"):
                decode_disp = dict(decode_disp,
                                   tip="正在生成（暂无速率上报）")
        # MTP 三态：未启用 / 暂无数据 / 百分比
        mtp_cap = bool(collector.capabilities.get("mtp"))
        slots_spec = False
        if runtime is not None:
            for s in runtime.slots:
                if s.get("speculative"):
                    slots_spec = True
                    break
        mtp_enabled = mtp_cap or slots_spec
        draft = (today_row.get("draft_tokens", 0) or 0)
        accepted = (today_row.get("accepted_tokens", 0) or 0)
        if not online:
            mtp_state = "unavailable"
        elif not mtp_enabled:
            mtp_state = "disabled"
        elif draft <= 0:
            mtp_state = "no_data"
        else:
            mtp_state = "value"
        mtp = {
            "state": mtp_state,
            "accept_rate": (accepted / draft * 100.0) if (mtp_state == "value" and draft > 0) else None,
            # 1.6 步骤三：来源分子/分母——前端「接受 X / 草稿 Y」说明接受率口径
            "draft_tokens": int(draft),
            "accepted_tokens": int(accepted),
        }
        # 当前上下文（§85-§91 优先级：可靠 Slot 占用 > Busy Slot > 省略；
        # 用 n_prompt_tokens + n_decoded，不用 n_prompt_tokens_processed 冒充）
        current_context = None
        if runtime is not None and runtime.capabilities.get("slots") and runtime.slots:
            active = [s for s in runtime.slots if s.get("is_processing")]
            busy = len(active)
            total_slots = (model_info or {}).get("total_slots")
            if len(active) == 1:
                s = active[0]
                # §12-⑤：统一规范化解析（顶层/next_token 对象/数组）——
                # 嵌套构建不再因 n_decoded 缺失而落入仅 busy
                np_ = _slot_field(s, "n_prompt_tokens")
                nd = _slot_field(s, "n_decoded")
                limit = _slot_field(s, "n_ctx")
                if np_ is not None and nd is not None and limit:
                    current_context = {
                        "display": "usage", "used": np_ + nd, "limit": limit,
                        "busy_slots": 1, "total_slots": total_slots,
                    }
            if current_context is None:
                current_context = {
                    "display": "busy", "busy_slots": busy, "total_slots": total_slots,
                }
        elif provider == "strata" and online:
            # Strata（1.3.4）：实时上下文占用 = live prompt_tokens + generated / 上下文窗口
            # （/metrics 1s 实时更新；此前该块只认 llama runtime slots，Strata 恒显 --）
            _slive = getattr(collector, "live", None) or {}
            _used_pt = _slive.get("prompt_tokens")
            _gen = _slive.get("generated")
            _limit = (snap or {}).get("context_max")
            if _limit is None:
                _limit = (getattr(collector, "model_info", None) or {}).get("context_window")
            _srunning = _slive.get("running")
            _stotal = (getattr(collector, "_props", None) or {}).get("total_slots")
            if _used_pt is not None and _limit:
                current_context = {
                    "display": "usage",
                    "used": int(_used_pt) + int(_gen or 0),
                    "limit": int(_limit),
                    "busy_slots": _srunning,
                    "total_slots": _stotal,
                }
            elif _srunning is not None or _stotal is not None:
                current_context = {
                    "display": "busy",
                    "busy_slots": _srunning, "total_slots": _stotal,
                }
        # 1.6 步骤三：当前阶段（前端「当前阶段」大字 + Prefill/Decode 突出 + 空闲标注）。
        # activity_state：{active,state,phase,source,confidence}；双源失败保留上轮
        # （source 带 stale: 前缀）。state 词汇：llama.cpp=prompt/decode/idle/unknown；
        # Strata=reading/queued/generating/active_unknown_phase/draining。
        _act_raw = getattr(collector, "activity_state", None)
        _act_payload = None
        if isinstance(_act_raw, dict):
            _act_payload = {
                "active": _act_raw.get("active"),
                "state": _act_raw.get("state"),
                "phase": _act_raw.get("phase"),
                "confidence": _act_raw.get("confidence"),
            }
        inference = {
            "online": online,
            "prompt_tps": prompt_disp,
            "decode_tps": decode_disp,
            "requests_processing": (snap or {}).get("requests_processing") if online else None,
            "requests_deferred": (snap or {}).get("requests_deferred") if online else None,
            "mtp": mtp,
            "current_context": current_context,
            # 1.6 阶段四（推理资源）：KV Cache 使用率——llama.cpp 0~1 gauge，
            # Strata 无来源恒 None（前端"存在才显示"，null → "--"）
            "kv_cache_usage_ratio": (snap or {}).get("kv_cache_usage_ratio") if online else None,
            "activity": _act_payload,
            # 1.6 步骤三：统计窗口口径——Strata=引擎实时速率（Telemetry 短窗）；
            # llama.cpp=DB 采样差分（collector.poll_interval_seconds 窗）。无法确定
            # 实时值时前端不拿窗口均值顶替，此标签说明数字口径。
            "window_label": ("引擎实时速率" if provider == "strata"
                             else f"采样窗口 {collector.interval:.0f}s"),
            "available": online is not None,
            "sample_timestamp": (latest or {}).get("timestamp") if latest else None,
        }

        # ---- system（主机遥测；与 /api/system/status 同源数据） ----
        sys_payload: dict = {"available": False, "sample_timestamp": None}
        if system is not None:
            sys_payload["sample_timestamp"] = system.last_update
            sys_payload["available"] = bool(system.available)
            if system.latest is not None:
                L = system.latest
                _pw_parts = [L.cpu_package_power_w, system.gpu_power_total_w]
                _pw_present = [p for p in _pw_parts if p is not None]
                sys_payload["cpu"] = {
                    "usage_percent": L.cpu_usage_percent,
                    "temperature_c": L.cpu_temperature_c,
                }
                sys_payload["memory"] = {
                    "usage_percent": L.memory_usage_percent,
                    "used_bytes": L.memory_used_bytes,
                    "total_bytes": L.memory_total_bytes,
                }
                sys_payload["disk"] = {"read_bps": L.disk_read_bps, "write_bps": L.disk_write_bps}
                sys_payload["network"] = {"rx_bps": L.network_rx_bps, "tx_bps": L.network_tx_bps}
                sys_payload["power"] = {
                    "monitored_components_w": float(sum(_pw_present)) if _pw_present else None,
                    "components_present": len(_pw_present),
                    "cpu_package_available": L.cpu_package_power_w is not None,
                    "gpu_available": system.gpu_power_total_w is not None,
                }
            boot = (system.inventory or {}).get("boot_time")
            if boot is None:
                # 1.5.0 A10：启动时 inventory 读取失败不再恒 "--"——实时兜底
                # psutil.boot_time()（Windows 内核级调用，非启动期一次性 CIM/WMI）
                try:
                    import psutil
                    boot = psutil.boot_time()
                except Exception:
                    boot = None
            sys_payload["uptime_seconds"] = (
                int(now - boot) if boot and now - boot > 0 else None
            )

        # ---- gpus（与 /api/gpu/status 同源；每卡仅 4 项摘要） ----
        gpu_payload = _gpu_status_payload()
        gpus_out = []
        for g in gpu_payload.get("gpus", []):
            name = g.get("name") or ""
            gpus_out.append({
                "index": g.get("index"),
                "name": name,
                "name_short": name.replace("NVIDIA ", "", 1) if name else None,
                "utilization_percent": g.get("utilization_percent"),
                "memory_used_mb": g.get("memory_used_mb"),
                "memory_total_mb": g.get("memory_total_mb"),
                "temperature_c": g.get("temperature_c"),
                "power_draw_w": g.get("power_draw_w"),
                "power_limit_w": g.get("power_limit_w"),
                "sample_timestamp": g.get("sample_timestamp"),  # 1.6 修复8：每卡采样时间
                "throttle_reasons": g.get("throttle_reasons") or [],
                "ecc_uncorrected_volatile": (g.get("ecc") or {}).get("uncorrected_volatile"),
            })
        gpus = {
            "available": bool(gpu_payload.get("available")),
            "reason": gpu_payload.get("reason"),
            "count": len(gpus_out),
            "gpus": gpus_out,
            "sample_timestamp": gpu_payload.get("last_update"),
            "stale_seconds": gpu_payload.get("stale_seconds"),
            # 1.6 修复8：前端按 3×poll_interval 阈值标注单卡陈旧
            "poll_interval_seconds": gpu_payload.get("poll_interval_seconds"),
        }

        # ---- integrity（今日窗口；与 /api/data/quality + /api/health 同源） ----
        today_first, today_last = db.get_day_sample_bounds(today_str)
        today_gap = db.get_gap_stats(today_str)
        coverage = None
        if today_first is not None:
            window_end = today_last if today_last is not None else now
            window = max(0.0, window_end - today_first)
            in_window = min(today_gap["total_gap_seconds"], window) if window > 0 else 0.0
            coverage = 100.0 if window <= 0 else round(max(0.0, 100.0 * (1.0 - in_window / window)), 2)
        last_valid = db.get_latest_live_sample()
        last_valid_ts = (last_valid or {}).get("timestamp") if last_valid else None
        collector_last = collector._last_valid[0] if collector._last_valid else None
        valid_ts = max(t for t in (collector_last, last_valid_ts, today_last) if t is not None) \
            if any(t is not None for t in (collector_last, last_valid_ts, today_last)) else None
        last_age = (now - valid_ts) if valid_ts is not None else None
        if today_gap["possible_token_loss"]:
            token_risk = "lost"
        elif not today_gap["token_recoverable"]:
            token_risk = "time_uncertain"
        else:
            token_risk = "none"
        db_v = db.get_schema_version()
        if schema_status == "readonly_compat":
            db_secondary = f"Schema v{db_v} · 当前版本支持至 v{CURRENT_SCHEMA_VERSION}"
        elif schema_status == "abnormal":
            db_secondary = db.health_detail or db.health
        elif schema_status == "readonly":
            db_secondary = "保护模式（只读）"
        else:
            # 1.2.1：正常态不再展示「WAL 已启用」等开发者向细节（WAL 状态仍可在
            # 设置页数据库区查看）
            db_secondary = ""
        integrity = {
            "coverage_percent": coverage,
            "gap_count_today": today_gap["gap_count"] + (1 if collector.open_gap_property() else 0),
            "possible_token_loss": bool(today_gap["possible_token_loss"]),
            "token_risk": token_risk,
            "db_status": schema_status,
            "db_secondary": db_secondary,
            "last_sample_ts": valid_ts,
            "last_sample_seconds_ago": round(last_age, 1) if last_age is not None else None,
            "available": True,
        }

        # ---- attention（聚合各域可靠状态；排序 + 截断） ----
        items: list[dict] = []
        if service_status == "unreachable":
            items.append({
                "key": "service_unreachable", "severity": "error",
                "title": "llama.cpp 服务不可达",
                "subtitle": "实时推理与 Token 采集暂停，历史数据已保留",
            })
        elif service_status == "monitoring_error":
            items.append({
                "key": "service_metrics", "severity": "warning",
                "title": "llama.cpp 指标采集异常",
                "subtitle": "服务健康检查正常，但指标端点暂不可达",
            })
        if schema_status == "readonly_compat":
            items.append({
                "key": "db_readonly_compat", "severity": "warning",
                "title": "数据库处于只读兼容模式",
                "subtitle": f"Schema v{db_v} · 当前版本支持至 v{CURRENT_SCHEMA_VERSION}（统计暂停累计，数据不会丢失）",
            })
        elif schema_status == "readonly":
            items.append({
                "key": "db_readonly", "severity": "warning",
                "title": "数据库处于只读模式",
                "subtitle": "保护模式：只读展示，写入暂停",
            })
        elif schema_status == "abnormal":
            items.append({
                "key": "db_abnormal", "severity": "error",
                "title": "数据库状态异常",
                "subtitle": db.health_detail or db.health,
            })
        stale_threshold = max(30.0, collector.interval * 3)
        if last_age is not None and last_age > stale_threshold:
            items.append({
                "key": "stale", "severity": "warning",
                "title": "实时采样已过期",
                "subtitle": "最近有效采样距今超过预期间隔",
            })
        if today_gap["possible_token_loss"]:
            items.append({
                "key": "token_loss", "severity": "warning",
                "title": "今日可能存在 Token 丢失",
                "subtitle": "存在可能导致 Token 丢失的采集缺口",
            })
        if coverage is not None and coverage < 99.9:
            items.append({
                "key": "coverage", "severity": "info",
                "title": "今日采集覆盖率未达 100%",
                "subtitle": f"{integrity['gap_count_today']} 个已知缺口",
            })
        if gpu is not None and not gpu.available:
            items.append({
                "key": "gpu_unavailable", "severity": "warning",
                "title": "GPU 采集异常",
                "subtitle": gpu_payload.get("reason") or "nvidia-smi 不可用",
            })
        if system is not None and not system.available:
            items.append({
                "key": "system_unavailable", "severity": "warning",
                "title": "系统遥测采集异常",
                "subtitle": "CPU / 内存 / 磁盘 / 网络指标暂不可读",
            })
        for g in gpus_out:
            if g["throttle_reasons"]:
                items.append({
                    "key": f"gpu_throttle_{g['index']}", "severity": "info",
                    "title": f"GPU {g['index']} 性能受限",
                    "subtitle": "、".join(g["throttle_reasons"]),
                })
                break
        for g in gpus_out:
            if (g["ecc_uncorrected_volatile"] or 0) > 0:
                items.append({
                    "key": f"gpu_ecc_{g['index']}", "severity": "warning",
                    "title": f"GPU {g['index']} 出现 ECC 不可纠正错误",
                    "subtitle": f"{g['ecc_uncorrected_volatile']} 个（波动值）",
                })
                break
        # 严重磁盘空间（静态库存，取容量最大盘）
        disk_list = (system.inventory or {}).get("disk_list") if system is not None else []
        if disk_list:
            main = max(disk_list, key=lambda d: d.get("total_bytes") or 0)
            if main.get("total_bytes") and main.get("used_bytes") is not None:
                du = main["used_bytes"] / main["total_bytes"] * 100.0
                if du > 90.0:
                    items.append({
                        "key": "disk_severe", "severity": "warning",
                        "title": "磁盘空间紧张",
                        "subtitle": f"{main.get('mountpoint') or main.get('device')} 已用 {du:.0f}%",
                    })

        return {
            "service": service,
            "usage_today": usage,
            "inference": inference,
            "system": sys_payload,
            "gpus": gpus,
            "integrity": integrity,
            "attention": build_attention_items(items),
            "timestamps": {"now": now},
        }

    @app.get("/api/data/quality")
    async def api_data_quality() -> dict:
        """
        数据质量（只读）：
        - today: monitoring_coverage_percent（监控覆盖率 = 当天"首样本->末样本"
          时间窗内无已知缺口的比例）/ gap_count / possible_token_loss /
          last_valid_sample_seconds_ago；
        - total: 历史全部缺口的 gap_count / possible_token_loss 是否存在；
        - last_gap: 最近一个已知缺口详情。
        注意：覆盖率不是"Token 统计准确率"——定义见 README。
        now 取自 collector.clock（与数据时间戳同源；生产=系统时钟，测试可注入 FakeClock）。
        """
        now = collector.clock.now()
        today = local_date(now)
        # 当天首/末有效样本（AUDIT-DB-003 同类扩展：按日范围索引查询；
        # 原实现每次轮询取全部 live_samples 再 Python 过滤——~3.4万行/轮，
        # 且顺带删掉了未使用的 get_first_and_last_sample() 调用）
        today_first, today_last = db.get_day_sample_bounds(today)
        today_gap = db.get_gap_stats(today)
        # 覆盖率：窗口 = 当天首样本 -> 当天末样本（或现在，若当天仍在监控）
        coverage = None
        if today_first is not None:
            window_end = today_last if today_last is not None else now
            window = max(0.0, window_end - today_first)
            in_window = min(today_gap["total_gap_seconds"], window) if window > 0 else 0.0
            coverage = 100.0 if window <= 0 else max(0.0, 100.0 * (1.0 - in_window / window))
            coverage = round(coverage, 2)
        # 未结束缺口（进行中）也要计入"已知缺口"
        open_gap = collector.open_gap_property()
        last_gap = None
        gaps = db.get_gaps(limit=1)
        if gaps:
            g = gaps[0]
            last_gap = {
                "start": g["start_timestamp"], "end": g["end_timestamp"],
                "duration_seconds": g["duration_seconds"], "source": g["source"],
                "reason": g["reason"], "possible_token_loss": bool(g["possible_token_loss"]),
            }
        # AUDIT-1.1.1 PERF-1111-004：total 统计走 SQL 聚合，不再物化最多 10 万行
        total_gap_count, total_possible_loss = db.get_gap_totals()
        # 最近缺口明细（Dashboard 展开用）
        def _gap_view(g: dict) -> dict:
            return {
                "start": g["start_timestamp"], "end": g["end_timestamp"],
                "duration_seconds": g["duration_seconds"], "source": g["source"],
                "reason": g["reason"], "possible_token_loss": bool(g["possible_token_loss"]),
            }
        return {
            "today": {
                "date": today,
                "monitoring_coverage_percent": coverage,
                "gap_count": today_gap["gap_count"] + (1 if open_gap else 0),
                "possible_token_loss": bool(today_gap["possible_token_loss"]),
                "last_valid_sample_seconds_ago": (
                    (now - today_last) if today_last is not None else None
                ),
            },
            "total": {
                "gap_count": total_gap_count,
                "possible_token_loss": total_possible_loss,
            },
            "last_gap": last_gap,
            "open_gap": open_gap,
            "recent_gaps": [_gap_view(g) for g in db.get_gaps(limit=20)],
        }

    # ---------- Round-5 History 页：监测完整性 Summary + 完整性趋势 ----------
    @app.get("/api/history/summary")
    async def api_history_summary(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict:
        """
        监测完整性 Summary（随时间范围变化）：
        - 采集覆盖率 = Σ(有效秒) / Σ(预期秒) × 100（范围内加权，**不是**逐日算术平均，
          §52-54；监测开始前 / 未来时段不计入预期，§57-59）。
        - 范围内缺口 / 累计缺口 / Token 数据风险（可能丢失 / 时间归属不确定）。
        - 最后采样（实时）+ 监测开始时间。
        数据库状态 / WAL 不受范围影响（前端另取 /api/health）。
        """
        start_ts, end_ts, _label = _history_range(preset, start_date, end_date)
        now = collector.clock.now()
        today = local_date(now)
        # 一次性取全 live（48h 保留，~数万行）按日分组（AUDIT-DB-003 同法）
        try:
            all_live = db.get_live_samples(hours=None)
        except Exception:
            all_live = []
        live_by_date: dict[str, list] = {}
        for s in all_live:
            live_by_date.setdefault(local_date(s["timestamp"]), []).append(s)
        # 逐自然日累计窗口（与 _day_quality 同源口径），再与范围求交
        total_window = 0.0
        total_valid = 0.0
        d = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
        end_date_s = local_date(end_ts)
        while d <= end_date_s:
            window, valid, _full = _coverage_window_for_day(
                d, live_by_date.get(d, []), today, now, start_ts, end_ts)
            total_window += window
            total_valid += valid
            d = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        coverage = round(max(0.0, 100.0 * total_valid / total_window), 2) if total_window > 0 else None
        # 范围内缺口聚合 + 全量累计
        range_stats = db.get_gap_range_stats(start_ts=start_ts, end_ts=end_ts)
        total_count, _ = db.get_gap_totals()
        last_ts = db.get_live_bounds()[1]
        last_age = (now - last_ts) if last_ts is not None else None
        return {
            "coverage_percent": coverage,
            "eligible_seconds": round(total_window, 1),
            "valid_seconds": round(total_valid, 1),
            "gap_count_range": range_stats["gap_count"],
            "gap_count_total": total_count,
            "lost_count": range_stats["lost_count"],
            "time_uncertain_count": range_stats["time_uncertain_count"],
            "total_gap_seconds_range": round(range_stats["total_gap_seconds"], 1),
            "last_sample_ts": last_ts,
            "last_sample_seconds_ago": round(last_age, 1) if last_age is not None else None,
            "monitoring_start_ts": db.get_live_bounds()[0],
            "server_now": now,
        }

    @app.get("/api/history/trend")
    async def api_history_trend(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict:
        """
        完整性趋势（桶化）：采集覆盖率 0-100% 主序列 + 每桶缺口计数（小标记，非双 Y 轴，§70-71）。
        分桶：24h=按小时；7d/30d=按日；>90d=按周；非常长=按月（§65-68）。
        桶 coverage = 有效秒 / 预期秒；监测前 / 无窗口 -> null（tooltip 显示"未开始监测"，§74）；
        有预期但 0 有效 -> 0%（§76）。tooltip 给 有效/预期秒 + 缺口数 + 可能丢失。
        """
        start_ts, end_ts, _label = _history_range(preset, start_date, end_date)
        now = collector.clock.now()
        today = local_date(now)
        try:
            all_live = db.get_live_samples(hours=None)
        except Exception:
            all_live = []
        live_by_date: dict[str, list] = {}
        for s in all_live:
            live_by_date.setdefault(local_date(s["timestamp"]), []).append(s)
        span = end_ts - start_ts
        # 分桶粒度（§65-68，按 preset 语义而非裸时长）：
        #   24h -> 按小时；7d/30d -> 按日；
        #   all -> ≤90d 按日 / ≤1yr 按周 / 更长按月。
        #   custom -> 按时长（≤2d 按小时 / ≤92d 按日 / ≤370d 按周 / 更长按月）。
        if preset == "24h":
            bucket = "hour"
        elif preset in ("7d", "30d"):
            bucket = "day"
        elif preset == "all":
            if span <= 92 * 86400:
                bucket = "day"
            elif span <= 370 * 86400:
                bucket = "week"
            else:
                bucket = "month"
        else:
            if span <= 2 * 86400:
                bucket = "hour"
            elif span <= 92 * 86400:
                bucket = "day"
            elif span <= 370 * 86400:
                bucket = "week"
            else:
                bucket = "month"
        # 逐日窗口（日粒度），再按桶聚合
        daily: list[dict] = []
        d = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
        end_date_s = local_date(end_ts)
        # 1.5.0 D1：整窗缺口统计一次 SQL（get_gap_stats_by_day 零值填充）——
        # 旧实现循环内逐日 get_gap_stats（data_gaps 不清理，"全部"预设
        # 年级窗口 = 数千次全表聚合）
        try:
            trend_gaps = db.get_gap_stats_by_day(d, end_date_s)
        except Exception:
            trend_gaps = {}
        while d <= end_date_s:
            window, valid, _full = _coverage_window_for_day(
                d, live_by_date.get(d, []), today, now, start_ts, end_ts)
            gs = trend_gaps.get(d)
            if gs is None:
                gs = db.get_gap_stats(d)
            daily.append({"date": d, "window": window, "valid": valid,
                          "gap_count": gs["gap_count"],
                          "lost": 1 if gs["possible_token_loss"] else 0,
                          "time_uncertain": 0})  # 日粒度 time_uncertain 由范围聚合提供
            d = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        # 聚合到桶
        out: list[dict] = []
        if bucket == "hour":
            # 按小时：只有今天/昨天有 live（48h 保留），其余桶窗口 0 -> null
            cur = datetime.fromtimestamp(start_ts)
            cur = cur.replace(minute=0, second=0, microsecond=0)
            while cur.timestamp() < end_ts:
                b_start = cur.timestamp()
                b_end = b_start + 3600.0
                day = cur.strftime("%Y-%m-%d")
                ds = live_by_date.get(day, [])
                # 该小时窗口 = [b_start, min(b_end, 末样本, now)] ∩ 有样本
                in_hour = [s for s in ds if b_start <= s["timestamp"] < b_end]
                window = 0.0
                valid = 0.0
                hour_gaps = db.get_gaps_range(start_ts=b_start, end_ts=b_end, limit=500)
                gc = len(hour_gaps)
                lost = any(g["possible_token_loss"] for g in hour_gaps)
                if in_hour:
                    first = in_hour[0]["timestamp"]
                    last = in_hour[-1]["timestamp"]
                    w_end = min(b_end, last + collector.interval * 2, now)
                    if w_end > first:
                        window = w_end - first
                        # 本小时内的实际缺口秒（各 gap 与本小时窗口求交，累加）
                        in_w = 0.0
                        for g in hour_gaps:
                            ov = min(float(g["end_timestamp"]), w_end) - max(float(g["start_timestamp"]), first)
                            in_w += max(0.0, ov)
                        valid = max(0.0, window - in_w)
                out.append({
                    "ts": int(b_start),
                    "ts_end": int(b_start + 3600),
                    "label": cur.strftime("%H:%M") if day == today else day + " " + cur.strftime("%H:%M"),
                    "coverage": round(100.0 * valid / window, 2) if window > 0 else None,
                    "valid_seconds": round(valid, 1),
                    "eligible_seconds": round(window, 1),
                    "gap_count": gc,
                    "possible_token_loss": lost,
                    "is_today": day == today,
                })
                cur = (cur + timedelta(hours=1))
        else:
            # 按日/周/月：把 daily 聚合到桶
            def _bucket_key(day: str) -> tuple:
                dt = datetime.strptime(day, "%Y-%m-%d")
                if bucket == "day":
                    return day
                if bucket == "week":
                    # ISO 周起始（周一）
                    monday = dt - timedelta(days=dt.weekday())
                    return monday.strftime("%Y-%m-%d")
                return dt.strftime("%Y-%m")
            buckets: dict[str, dict] = {}
            order: list[str] = []
            for row in daily:
                k = _bucket_key(row["date"])
                if k not in buckets:
                    buckets[k] = {"window": 0.0, "valid": 0.0, "gap_count": 0, "lost": 0}
                    order.append(k)
                buckets[k]["window"] += row["window"]
                buckets[k]["valid"] += row["valid"]
                buckets[k]["gap_count"] += row["gap_count"]
                buckets[k]["lost"] += row["lost"]
            # 桶大小：day=1天, week=7天, month=到下月1号
            def _bucket_end_ts(k: str) -> int:
                dt = datetime.strptime(k, "%Y-%m-%d")
                if bucket == "day":
                    return int((dt + timedelta(days=1)).timestamp())
                if bucket == "week":
                    return int((dt + timedelta(days=7)).timestamp())
                # month
                if dt.month == 12:
                    nxt = dt.replace(year=dt.year + 1, month=1)
                else:
                    nxt = dt.replace(month=dt.month + 1)
                return int(nxt.timestamp())
            for k in order:
                b = buckets[k]
                out.append({
                    "ts": int(datetime.strptime(k, "%Y-%m-%d").timestamp()),
                    "ts_end": _bucket_end_ts(k),
                    "label": k,
                    "coverage": round(100.0 * b["valid"] / b["window"], 2) if b["window"] > 0 else None,
                    "valid_seconds": round(b["valid"], 1),
                    "eligible_seconds": round(b["window"], 1),
                    "gap_count": b["gap_count"],
                    "possible_token_loss": b["lost"] > 0,
                    "is_today": k == today,
                })
        return {"bucket": bucket, "points": out}

    # ---------- Round-5 History 页：采集缺口（范围 + 筛选 + cursor 分页） ----------
    def _history_range_ts(
        preset: str | None, start_date: str | None, end_date: str | None
    ) -> tuple[float | None, float | None]:
        """History 范围 -> (start_ts, end_ts)；preset=all 时 start_ts=None（不限下界）。"""
        now = collector.clock.now()
        start_ts, end_ts, label = _history_range(preset, start_date, end_date)
        if label == "all":
            start_ts = None
        return start_ts, end_ts

    @app.get("/api/history/gaps")
    async def api_history_gaps(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        source: str | None = None,
        risk: str | None = None,
        cursor: str | None = None,
        limit: int = Query(20, ge=1, le=200),
        sub_start_ts: int | None = None,
        sub_end_ts: int | None = None,
    ) -> dict:
        """
        采集缺口列表（时间倒序，cursor 分页 + 来源/风险筛选，§82-119）。
        cursor = 'ts_id'（上一页最后一条）。返回 gaps + next_cursor + has_more。
        未结束缺口（open_gap）置顶，标记 ongoing。
        sub_start_ts/sub_end_ts：趋势点击 → 筛选到该桶（缺口与桶窗口有重叠即命中，§81-83）。
        """
        start_ts, end_ts = _history_range_ts(preset, start_date, end_date)
        cur = None
        if cursor:
            try:
                ts_s, id_s = str(cursor).split("_", 1)
                cur = (int(float(ts_s)), int(id_s))
            except ValueError:
                cur = None
        if source not in (None, "llama", "gpu", "application", "system"):
            source = None
        if risk not in (None, "lost", "time_uncertain"):
            risk = None
        q_start, q_end = start_ts, end_ts
        if sub_start_ts is not None and sub_end_ts is not None:
            # 桶窗口（重叠需允许 start 略早于桶开始；缺口最长 ~数分钟，宽 900s 足够）
            q_start = sub_start_ts - 900
            if start_ts is not None:
                q_start = max(q_start, min(start_ts, q_start))
            q_end = sub_end_ts
            if end_ts is not None:
                q_end = min(q_end, end_ts)
        rows = db.get_gaps_range(start_ts=q_start, end_ts=q_end, source=source,
                                 risk=risk, cursor=cur, limit=limit + 1)
        # 趋势桶精确筛选：缺口与桶窗口重叠（start < sub_end 且 end > sub_start）
        if sub_start_ts is not None and sub_end_ts is not None:
            rows = [g for g in rows
                    if g["start_timestamp"] < sub_end_ts and g["end_timestamp"] > sub_start_ts]
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = "%d_%d" % (last["start_timestamp"], last["id"])
        open_gap = collector.open_gap_property()
        return {
            "gaps": _present_gaps(rows, start_ts, end_ts),
            "next_cursor": next_cursor,
            "has_more": has_more,
            "open_gap": open_gap,
        }

    def _present_gaps(rows: list[dict], start_ts: float | None,
                      end_ts: float | None) -> list[dict]:
        """
        缺口展示层（§88-127）：
        - reason 中文化：系统休眠 / TokenMonitor 重启 / llama.cpp 服务不可达 /
          采集超时 / 采集器异常 / 数据源不可用 / 原因未确定（弃 raw unknown/sleep_gap 上主 UI）。
        - **原因推定**（§113）：reason=unknown 且缺口时段附近有 sleep_gap 事件
          -> reason_label 标"系统休眠（推定）"+ inferred=True + tooltip 说明证据；
          无证据 -> "原因未确定"（不崩溃、不臆测）。
        - token 风险：后端只有 2 bool（token_recoverable / possible_token_loss），
          UI 表达 false=无已知风险、true=存在风险（§107-109），不假造三态：
            lost=1            -> risk=lost        "可能丢失"
            lost=0,recov=0    -> risk=time_uncertain "时间归属不确定"
            其余              -> risk=none         "无"
        """
        # 一次取范围内休眠证据（sleep_gap / system_monitor_stop）
        evidence: list = []
        try:
            evidence = db.get_sleep_events(start_ts, end_ts)
        except Exception:
            evidence = []
        # 休眠证据窗口：事件时间戳 + 其 monotonic_gap_seconds（暂停持续时长）。
        # gpu/unknown 缺口 start≈暂停开始，end≈暂停结束；只要 gap 的 [start,end]
        # 与某个休眠段 [ts-gap_seconds, ts] 重叠（含 60s 容差）即推定。
        def _sleep_windows() -> list[tuple[float, float]]:
            wins = []
            for e in evidence:
                ts = e["timestamp"]
                det = e["details"] or {}
                gap_s = det.get("monotonic_gap_seconds")
                if gap_s is None:
                    # system_monitor_stop 无 duration：用 120s 默认暂停窗
                    gap_s = 120.0
                try:
                    gap_s = float(gap_s)
                except (TypeError, ValueError):
                    gap_s = 120.0
                wins.append((ts - gap_s - 60.0, ts + 60.0))
            return wins
        sleep_wins = _sleep_windows()
        out = []
        for g in rows:
            lost = bool(g["possible_token_loss"])
            recov = bool(g["token_recoverable"])
            if lost:
                risk, risk_label = "lost", "可能丢失"
            elif not recov:
                risk, risk_label = "time_uncertain", "时间归属不确定"
            else:
                risk, risk_label = "none", "无"
            reason = g["reason"] or "unknown"
            label, inferred, inferred_note = _reason_label(reason, g.get("source"))
            if reason == "unknown" and not lost:
                s0, e0 = float(g["start_timestamp"]), float(g["end_timestamp"])
                for ws, we in sleep_wins:
                    if s0 <= we and e0 >= ws:  # 区间重叠
                        label = "系统休眠（推定）"
                        inferred = True
                        inferred_note = (
                            "同时段检测到系统休眠/采集暂停事件（monotonic 断档），"
                            "推定为系统休眠；原始原因为 unknown（GPU 侧未达休眠阈值）。")
                        break
            out.append({
                "id": g["id"],
                "start": g["start_timestamp"],
                "end": g["end_timestamp"],
                "duration_seconds": g["duration_seconds"],
                "source": g["source"],
                "reason": reason,              # raw（Developer Detail）
                "reason_label": label,          # 主 UI 中文
                "reason_inferred": inferred,
                "reason_inferred_note": inferred_note,
                "token_recoverable": recov,
                "possible_token_loss": lost,
                "token_risk": risk,
                "token_risk_label": risk_label,
            })
        return out

    def _reason_label(reason: str, source: str | None = None) -> tuple[str, bool, str]:
        """
        raw reason -> (中文 label, inferred=False, note="")（§97-104 正式分类）。
        1.3.0：按缺口 source 区分 Provider（strata 缺口不显示 llama.cpp 字样）。
        未知 -> 原因未确定。
        """
        if source == "strata":
            return {
                "system_pause_or_sleep": ("系统休眠", False, ""),
                "monitor_restart": ("TokenMonitor 重启", False, ""),
                "server_offline": ("Strata 服务不可达", False, ""),
                "invalid_metrics": ("采集超时 / 异常", False, ""),
                "unknown": ("原因未确定", False, ""),
            }.get(reason, ("原因未确定", False, ""))
        return {
            "system_pause_or_sleep": ("系统休眠", False, ""),
            "monitor_restart": ("TokenMonitor 重启", False, ""),
            "server_offline": ("llama.cpp 服务不可达", False, ""),
            "invalid_metrics": ("采集超时 / 异常", False, ""),
            "unknown": ("原因未确定", False, ""),
        }.get(reason, ("原因未确定", False, ""))

    # ---------- Round-5 History 页：监控事件 Presentation Layer ----------
    # 事件来源中文展示（前端 来源 列不再出现 raw key collector/database/...）。
    # 未知 source 原样保留（Developer Detail 可查）。
    EVENT_SOURCE_LABELS: dict[str, str] = {
        "collector": "llama.cpp 采集器",
        "strata": "Strata 采集器",
        "application": "TokenMonitor",
        "system": "系统",
        "gpu": "GPU",
        "database": "数据库",
        "backup": "备份",
        "update": "更新",
        "llama.cpp": "llama.cpp",
    }

    def _event_title_match_types(search: str) -> list[str]:
        """展示层标题匹配（§166-168 搜索增强）：用户按**看到的中文标题**搜，
        把 display_title 含关键词的 raw event_type 收集起来，供 SQL IN 匹配。
        未知事件标题"未知事件"不入表，raw LIKE 仍兜底。"""
        s = (search or "").strip().lower()
        if not s:
            return []
        # 匹配用户可见的展示标题 或 展示分类（两者都出现在事件行/详情里）
        return [et for et, pres in EVENT_PRESENTATION.items()
                if s in pres[0].lower() or s in pres[1].lower()]

    # 单一事实源：raw event_type -> (display_title, category, severity_override)。
    # severity_override=None 表示沿用 DB 里存的 severity；否则用此值（§146-148：
    # 休眠=info 不标红、恢复=success、不可达=warning、损坏=error）。
    # category ∈ 服务/应用/系统/GPU/传感器/数据库/备份/更新/其它（§132；
    # 「其它」= 未知 event_type 兜底桶，1.5.0 B7 起可筛选）。
    EVENT_PRESENTATION: dict[str, tuple[str, str, str | None]] = {
        # 服务
        "server_online": ("llama.cpp 服务已恢复", "服务", "success"),
        "server_offline": ("llama.cpp 服务不可达", "服务", "warning"),
        "llama_health_changed": ("llama.cpp 健康状态变化", "服务", None),
        # 服务（Strata，1.3.0）
        "strata_online": ("Strata 服务已恢复", "服务", "success"),
        "strata_offline": ("Strata 服务不可达", "服务", "warning"),
        "strata_model_loaded": ("Strata 模型加载完成", "服务", "info"),
        "strata_state_changed": ("Strata 服务状态变化", "服务", None),
        "strata_instance_changed": ("Strata 累计周期变化（服务重启）", "服务", "info"),
        # Strata 请求生命周期（raw=strata_request_event）：标题按 details.event 细化
        "strata_request_event": ("Strata 请求事件", "服务", None),
        # 应用（TokenMonitor 生命周期）
        "monitor_start": ("TokenMonitor 已启动", "应用", "info"),
        "monitor_stop": ("TokenMonitor 已停止", "应用", "info"),
        "monitor_restart_gap": ("TokenMonitor 已重启", "应用", "info"),
        "metrics_valid": ("指标采集有效", "应用", "info"),
        "invalid_metrics": ("采集到无效指标", "应用", "warning"),
        "counter_reset": ("Token 计数器重置", "应用", "warning"),
        "model_changed": ("模型已切换", "应用", "info"),
        # 系统
        "sleep_gap": ("系统休眠 / 采集暂停", "系统", "info"),
        "system_monitor_stop": ("系统监控已停止", "系统", "info"),
        # 传感器
        "hardware_sensor_provider_recovered": ("硬件传感器已连接", "传感器", "success"),
        "hardware_sensor_provider_unavailable": ("硬件传感器不可用", "传感器", "warning"),
        # GPU
        "gpu_unavailable": ("GPU 采集不可用", "GPU", "warning"),
        "gpu_available": ("GPU 采集已恢复", "GPU", "success"),
        # 数据库
        "migration": ("数据库结构已升级", "数据库", "info"),
        "backup_created": ("数据库备份完成", "备份", "info"),
        "database_recovery": ("数据库已恢复", "数据库", "success"),
        "database_integrity_error": ("数据库完整性错误", "数据库", "error"),
        "database_write_failure": ("数据库写入失败", "数据库", "error"),
        "database_protective_mode": ("数据库进入只读兼容模式", "数据库", "warning"),
        # 更新
        "update_check": ("更新检查", "更新", "info"),
        "update_check_failed": ("更新检查失败", "更新", "warning"),
        "update_available": ("发现新版本", "更新", "info"),
        "update_download_started": ("更新下载开始", "更新", "info"),
        "update_download_complete": ("更新下载完成", "更新", "info"),
        "update_download_cancelled": ("更新下载取消", "更新", "info"),
        "update_verification_failed": ("更新校验失败", "更新", "error"),
        "update_install_started": ("更新安装开始", "更新", "info"),
        "update_install_aborted": ("更新安装中止", "更新", "warning"),
        "update_backup_failed": ("更新前备份失败", "更新", "error"),
        "update_success": ("更新完成", "更新", "success"),
    }
    # strata_request_event 的中文子标题：按 details.event 取值；
    # 未知 event 值回退通用标题（§145 未知安全，不崩不假造）。
    _STRATA_REQUEST_EVENT_LABELS: dict[str, str] = {
        "queued": "请求排队",
        "admitted": "请求准入",
        "first_token": "首引擎 Token 生成",
        "finished": "请求完成",
        "cancelled": "请求取消",
        "errored": "请求错误",
        "rejected": "请求拒绝",
        "timeout": "请求超时",
    }

    # category -> raw event_type 集合（供后端 category 过滤）
    _EVENT_CATEGORY_TYPES: dict[str, list[str]] = {}
    for _etype, (_t, _cat, _sv) in EVENT_PRESENTATION.items():
        _EVENT_CATEGORY_TYPES.setdefault(_cat, []).append(_etype)

    def _event_category_filter(category: str | None) -> tuple[list[str] | None, list[str] | None]:
        """B7（1.5.0 阶段四）：category 筛选 -> (IN 列表, NOT IN 排除集)。

        「其它」是未知 event_type 的兜底桶（_present 的 fallback），没有固定
        raw 类型集合，用 NOT IN 已知类型表达；此前下拉缺该项且映射查不到
        会静默退化为不过滤。未知 category 返回 (None, None) = 不过滤。"""
        if not category:
            return None, None
        if category == "其它":
            return None, list(EVENT_PRESENTATION.keys())
        if category == "配置变更":
            # v1.7 Iris：横向伪分类（不在 EVENT_PRESENTATION 的 category 集合里）——
            # 模型切换 + 数据库结构升级算「配置变更」；状态/重启类变化不算
            return ["model_changed", "migration"], None
        return _EVENT_CATEGORY_TYPES.get(category), None

    @app.get("/api/events")
    async def api_events(
        limit: int = Query(30, ge=1, le=100),
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        category: str | None = None,
        min_severity: str | None = None,
        search: str | None = None,
        cursor: str | None = None,
        source: str | None = None,
        server: str | None = None,
        model: str | None = None,
    ) -> dict:
        """
        监控事件（时间倒序 + 范围/分类/级别/搜索 + cursor 分页）。

        Presentation Layer（§130-145）：后端为每条事件补 display_title /
        display_category / display_severity（前端主 UI 不再出现 sleep_gap 等
        raw key）。raw event_type 仍原样返回（Developer Detail 用）。
        未知 event_type -> display_title="未知事件"，category 兜底"其它"，不崩（§145）。
        v1.7 Iris：新增 source（提供商/来源）/ server / model 筛选 +
        「配置变更」伪分类（model_changed + migration）。server/model 匹配
        details_json 字段（$.url / $.model / $.model_alias），与 /api/events/facets 同口径。
        """
        start_ts, end_ts = _history_range_ts(preset, start_date, end_date)
        cat_types, cat_excl = _event_category_filter(category)
        cur = None
        if cursor:
            try:
                ts_s, id_s = str(cursor).split("_", 1)
                cur = (int(float(ts_s)), int(id_s))
            except ValueError:
                cur = None
        if min_severity not in (None, "warning", "error"):
            min_severity = None
        search = (search or "").strip() or None
        title_types = _event_title_match_types(search) if search else None
        source = (source or "").strip() or None
        server = (server or "").strip() or None
        model = (model or "").strip() or None
        rows = db.get_events_range(start_ts=start_ts, end_ts=end_ts, category=cat_types,
                                   category_exclude=cat_excl,
                                   min_severity=min_severity, search=search,
                                   cursor=cur, limit=limit + 1,
                                   title_match_types=title_types,
                                   source=source, server_url=server, model=model)
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = "%d_%d" % (last["timestamp"], last["id"])

        def _present(r: dict) -> dict:
            et = r["event_type"]
            if et == "strata_request_event":
                ev_label = _STRATA_REQUEST_EVENT_LABELS.get(
                    (r.get("details") or {}).get("event"))
                title = ev_label or "Strata 请求事件"
                category_name, sev_override = "服务", None
            else:
                pres = EVENT_PRESENTATION.get(et)
                if pres is not None:
                    title, category_name, sev_override = pres
                else:
                    title, category_name, sev_override = "未知事件", "其它", None
            sev = sev_override if sev_override is not None else r.get("severity") or "info"
            return {
                "id": r.get("id"),
                "timestamp": r["timestamp"],
                "event_type": et,               # raw（Developer Detail）
                "severity": sev,
                "source": r.get("source"),
                "display_source": EVENT_SOURCE_LABELS.get(r.get("source"), r.get("source") or "—"),
                "details": r.get("details") or {},
                "display_title": title,
                "display_category": category_name,
                "display_severity": sev,
            }
        return {
            "events": [_present(r) for r in rows],
            "next_cursor": next_cursor,
            "has_more": has_more,
            # 供前端分类 Filter 的可选项（固定展示顺序；前端按当前数据计数显示）
            # B7（1.5.0 阶段四）：补「其它」——未知 event_type 兜底桶（_present
            # fallback 同字）一直存在于数据与导出 CSV，筛选下拉缺它导致不可筛选。
            # v1.7 Iris：补「配置变更」伪分类（_event_category_filter 同字）。
            "categories": ["服务", "应用", "系统", "GPU", "传感器", "数据库", "备份", "更新", "配置变更", "其它"],
        }

    @app.get("/api/events/facets")
    async def api_events_facets(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict:
        """
        v1.7 Iris 历史页：事件筛选下拉选项（范围内详情中出现过的 distinct
        服务器 URL / 模型）。与 /api/events 同一时间范围口径（_history_range_ts）；
        只读端点（远程客户端与事件列表同权限——详情里本就含这些字段）。
        """
        start_ts, end_ts = _history_range_ts(preset, start_date, end_date)
        return db.get_event_facets(start_ts, end_ts)

    @app.post("/api/events/clear", dependencies=[Depends(_require_loopback)])
    async def api_events_clear(payload: dict) -> Response:
        """
        v1.7 Iris 历史页「清空需确认」：删除全部监控事件（仅本地）。
        必须显式 {"confirm": true}，否则 400。采集缺口 / 实时采样 / 每日聚合 /
        计数器基线不受影响。Phase 11：数据库 corrupt/unavailable 时拒绝（409）。
        """
        if _db_healthy_guard():
            return JSONResponse(status_code=409, content=_err(
                "DB_UNHEALTHY", f"数据库处于 {db.health} 状态（protective mode），先运行 Database Check 或从备份恢复"))
        if not isinstance(payload, dict) or payload.get("confirm") is not True:
            return JSONResponse(status_code=400, content=_err("CONFIRMATION_REQUIRED", '必须传 {"confirm": true}'))
        # DELETE 在独立连接的工作线程执行（与 clear-live 同模式），不阻塞事件循环
        try:
            deleted = await asyncio.to_thread(db.clear_events)
        except Exception as exc:
            logger.warning("清空事件列表失败: %r", exc)
            return JSONResponse(status_code=500, content=_err("INTERNAL_ERROR", f"清空事件列表失败: {exc!r}"))
        return JSONResponse(status_code=200, content={"success": True, "deleted": deleted})

    @app.post("/api/data/check-database", dependencies=[Depends(_require_loopback)])
    async def api_check_database() -> Response:
        """
        手动数据库检查（local-only）：PRAGMA quick_check（只读检查，不修复、
        不删库）。结果更新 db.health 健康状态机：
        - 通过：healthy（若之前是 corrupt 则恢复写入，记 database_recovery 事件）；
        - 失败：corrupt（protective mode，采集停止写入）。
        """
        # AUDIT-1.1.1 PERF-1111-002：quick_check 在独立连接的工作线程执行
        # （大库可达秒级），不阻塞事件循环。健康状态/事件更新仍在主连接线程。
        try:
            ok, detail = await asyncio.to_thread(db.quick_check_threadsafe)
        except Exception as exc:
            db.set_health("unavailable", repr(exc))
            return JSONResponse(status_code=200, content={
                "success": True, "healthy": False, "status": "unavailable",
                "detail": repr(exc),
            })
        previously = db.health
        if ok:
            # Phase 12：quick_check 通过后核对 schema 版本
            # （"更新版本只读" 保持 incompatible；"迁移被放弃"（如 pre-migration
            #   backup 上次失败）则在此重试 migration，成功后恢复 healthy）
            try:
                db.ensure_migrated()  # 已是最新/更高版本时为 no-op
            except Exception as exc:
                logger.warning("Schema migration 重试失败: %r", exc)
            version = db.get_schema_version()
            if version > CURRENT_SCHEMA_VERSION:
                db.set_health(
                    "incompatible",
                    f"database schema v{version} is newer than this app "
                    f"(supports v{CURRENT_SCHEMA_VERSION}); opened read-only",
                )
                return JSONResponse(status_code=200, content={
                    "success": True, "healthy": False, "status": "incompatible",
                    "detail": db.health_detail,
                })
            if version < CURRENT_SCHEMA_VERSION:
                return JSONResponse(status_code=200, content={
                    "success": True, "healthy": False, "status": "incompatible",
                    "detail": db.health_detail or f"schema migration incomplete (v{version} -> v{CURRENT_SCHEMA_VERSION})",
                })
            db.set_health("healthy", None)
            if previously in ("corrupt", "incompatible"):
                db.record_event("database_recovery", "info", "database",
                                {"detail": f"quick_check passed after {previously}"},
                                now=default_clock.now())
            return JSONResponse(status_code=200, content={
                "success": True, "healthy": True, "status": "healthy", "detail": None,
            })
        db.set_health("corrupt", detail)
        db.record_event("database_integrity_error", "error", "database",
                        {"detail": detail}, now=default_clock.now())
        return JSONResponse(status_code=200, content={
            "success": True, "healthy": False, "status": "corrupt", "detail": detail,
        })

    @app.post("/api/data/clear-live", dependencies=[Depends(_require_loopback)])
    async def api_clear_live(payload: dict) -> Response:
        """
        清空实时历史：live_samples + gpu_samples（不影响 daily_usage / gpu_daily / state）。
        必须显式 {"confirm": true}，否则 400。删除后 VACUUM 收缩文件。
        Phase 11：数据库 corrupt/unavailable 时拒绝（409 DB_UNHEALTHY）。
        """
        if _db_healthy_guard():
            return JSONResponse(status_code=409, content=_err(
                "DB_UNHEALTHY", f"数据库处于 {db.health} 状态（protective mode），先运行 Database Check 或从备份恢复"))
        if not isinstance(payload, dict) or payload.get("confirm") is not True:
            return JSONResponse(status_code=400, content=_err("CONFIRMATION_REQUIRED", '必须传 {"confirm": true}'))
        # AUDIT-1.1.1 PERF-1111-012：DELETE + VACUUM 在独立连接的工作线程执行
        # （VACUUM 收缩文件可达数百 ms~秒级），不阻塞事件循环与其他 HTTP 端点
        try:
            deleted = await asyncio.to_thread(db.clear_live_samples_threadsafe, True)
        except Exception as exc:
            logger.warning("清空实时历史失败: %r", exc)
            return JSONResponse(status_code=500, content=_err("INTERNAL_ERROR", f"清空实时历史失败: {exc!r}"))
        logger.info("Live history cleared: %d sample(s) deleted", deleted)
        return JSONResponse(status_code=200, content={"success": True, "deleted": deleted})

    @app.post("/api/data/reset-statistics", dependencies=[Depends(_require_loopback)])
    async def api_reset_statistics(payload: dict) -> Response:
        """
        重置历史统计（Phase 9 扩展）：同一事务删除
        daily_usage + live_samples + gpu_samples + gpu_daily + mtp_position_daily
        + data_gaps（已知监控缺口，0.16.12 起随重置清除——历史页随之干净），
        **保留 state（Counter baseline，含 per-position MTP baseline）**——
        重置后只统计新增 delta，旧 Token 不会重新计入；GPU 从 0 开始新的 daily。
        必须显式 {"confirm": "RESET"}，否则 400。
        Phase 11：数据库 corrupt/unavailable 时拒绝（409 DB_UNHEALTHY）；
        monitor_events（应用生命周期审计日志）不受重置影响。
        """
        if _db_healthy_guard():
            return JSONResponse(status_code=409, content=_err(
                "DB_UNHEALTHY", f"数据库处于 {db.health} 状态（protective mode），先运行 Database Check 或从备份恢复"))
        if not isinstance(payload, dict) or payload.get("confirm") != "RESET":
            return JSONResponse(status_code=400, content=_err("CONFIRMATION_REQUIRED", '必须传 {"confirm": "RESET"}'))
        deleted = db.reset_statistics()
        logger.info(
            "Statistics reset: %d daily row(s), %d live sample(s), %d gpu sample(s), %d gpu daily row(s), "
            "%d mtp position row(s), %d gap record(s) deleted (state baseline + monitor_events preserved)",
            deleted["daily_deleted"], deleted["live_deleted"], deleted["gpu_samples_deleted"],
            deleted["gpu_daily_deleted"], deleted["mtp_position_deleted"], deleted.get("gaps_deleted", 0),
        )
        return JSONResponse(status_code=200, content={"success": True, **deleted})

    # ------------------------------------------------------------------
    # Phase 10：应用集成（托盘 / 单实例 / 开机自启 / 打开文件夹 / 退出）
    # ------------------------------------------------------------------

    @app.get("/api/app/integration", dependencies=[Depends(_require_loopback)])
    async def api_app_integration() -> dict:
        """
        Windows 集成状态（Settings -> Application）：platform / frozen /
        tray / single_instance / background + autostart（enabled/stale/command
        来自**真实注册表**，不是 config.json 的假设值）。

        桌面模式由 desktop.py 注入 provider；浏览器模式 / 测试返回降级值。

        AUDIT-SEC-002：loopback-only——暴露 executable 路径、app_data 路径、
        autostart.command（注册表完整命令行，含 EXE 路径）与 Python 版本；
        这些是本地实现细节，不属于"远程只读视图"。
        """
        if app_state is not None and app_state.integration_provider is not None:
            return app_state.integration_provider()
        return {
            "platform": "windows" if sys.platform == "win32" else sys.platform,
            "frozen": is_frozen(),
            "python": platform.python_implementation() + " " + platform.python_version(),
            "tray_supported": False,
            "single_instance": False,
            "background": False,
            "executable": None,
            "app_data": str(app_data_dir()),
            "autostart": {
                "supported": False,
                "enabled": False,
                "stale": False,
                "command": "",
                "expected_command": "",
            },
        }

    @app.put("/api/app/autostart", dependencies=[Depends(_require_loopback)])
    async def api_app_autostart(payload: dict) -> Response:
        """
        启用/禁用开机自启（HKCU Run 注册表，仅 EXE 模式）。Body {"enabled": bool}。
        只在用户明确请求时修改注册表（stale 不自动修复，需用户点 Enable/Repair）。
        删除不存在的值仍返回 success（幂等）。local-only。
        """
        if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
            return JSONResponse(status_code=400, content=_err("INVALID_BODY", '必须传 {"enabled": true|false}'))
        if app_state is None or app_state.set_autostart is None:
            return JSONResponse(status_code=503, content=_err("NOT_DESKTOP", "需要桌面模式（pywebview 入口）"))
        try:
            state = app_state.set_autostart(payload["enabled"])
        except RuntimeError as exc:
            return JSONResponse(status_code=400, content=_err("UNSUPPORTED", str(exc)))
        return JSONResponse(status_code=200, content={"success": True, "autostart": state})

    @app.post("/api/app/open-folder", dependencies=[Depends(_require_loopback)])
    async def api_app_open_folder(payload: dict) -> Response:
        """
        打开固定映射的文件夹：{"target": "data" | "logs" | "backups"}。
        后端固定映射到 %LOCALAPPDATA%\\LlamaMonitor（目录不存在先创建），
        不接受任意路径。local-only。
        """
        if not isinstance(payload, dict) or payload.get("target") not in FOLDER_TARGETS:
            return JSONResponse(status_code=400, content=_err(
                "INVALID_TARGET", 'target 必须是: ' + " | ".join(sorted(FOLDER_TARGETS))))
        try:
            path = open_folder(payload["target"])
        except Exception:
            logger.exception("打开文件夹失败: %r", payload.get("target"))
            return JSONResponse(status_code=500, content=_err("OPEN_FAILED", "打开文件夹失败，详见 monitor.log"))
        return JSONResponse(status_code=200, content={"success": True, "path": path})

    @app.post("/api/app/exit", dependencies=[Depends(_require_loopback)])
    async def api_app_exit() -> Response:
        """
        请求完整退出（Tray -> Exit 的 API 等价物）。先返回响应，
        桌面调度器在请求返回后异步执行优雅 shutdown（不在 handler 内同步拆毁，
        避免 HTTP 响应中断/死锁）。重复请求由 AppLifecycle 状态机幂等忽略。
        local-only。
        """
        if app_state is None or app_state.request_exit is None:
            return JSONResponse(status_code=503, content=_err("NOT_DESKTOP", "需要桌面模式（pywebview 入口）"))
        accepted = app_state.request_exit()
        return JSONResponse(status_code=200, content={"success": True, "shutting_down": accepted})

    # ---------------- Phase 13：安全更新（全部 loopback-only） ----------------
    # 信任链见 update_service.py / docs/UPDATE_SECURITY.md：
    # 内置 Ed25519 公钥 -> 验证 manifest 签名 -> manifest 的 size/sha256 校验下载产物。
    # 并发保护：UpdateService 内部 asyncio.Lock，busy 时 409 UPDATE_BUSY。

    def _update_error_response(exc: UpdateError) -> JSONResponse:
        if exc.code in ("UPDATE_BUSY", "NOT_DOWNLOADING"):
            status = 409
        elif exc.code == "CANCELLED":
            status = 200
        else:
            status = 400
        return JSONResponse(
            status_code=status,
            content={
                "error": exc.code,
                "message": exc.message,
                "state": update_service.state,
            },
        )

    @app.get("/api/update/status", dependencies=[Depends(_require_loopback)])
    async def api_update_status() -> dict:
        """
        更新状态快照（§29）：state / current_version / available_version /
        downloaded_bytes / total_bytes / progress_percent / last_check / error，
        另有 installation_mode、settings、release 详情（前端 Settings→Updates 用）。
        local-only。
        """
        return update_service.status()

    @app.post("/api/update/check", dependencies=[Depends(_require_loopback)])
    async def api_update_check() -> Response:
        """
        检查 GitHub Release（§13-§17）：latest stable release -> manifest + .sig ->
        Ed25519 验签 -> 字段验证 -> 版本比较（remote <= current 一律不更新）。
        失败返回 {error, message, state}；busy 时 409 UPDATE_BUSY。local-only。
        """
        try:
            status = await update_service.check(manual=True)
        except UpdateError as exc:
            return _update_error_response(exc)
        return JSONResponse(status)

    @app.post("/api/update/download", dependencies=[Depends(_require_loopback)])
    async def api_update_download() -> Response:
        """
        流式下载更新（§31-§38）：到 updates\\{version}\\*.part，边下载边算 SHA-256，
        完成后 size + hash 双校验，os.replace 转正；失败删除 .part 并进入 ERROR。
        要求 state=UPDATE_AVAILABLE（先 Check）。busy 时 409 UPDATE_BUSY。local-only。
        """
        try:
            status = await update_service.download()
        except UpdateError as exc:
            return _update_error_response(exc)
        return JSONResponse(status)

    @app.post("/api/update/install", dependencies=[Depends(_require_loopback)])
    async def api_update_install() -> Response:
        """
        安装更新（§47-§58）：Pre-Update Backup（DB + config）-> 写 pending marker ->
        启动已验证 Installer（/SILENT /NORESTART /APPUPDATE[_BG]）-> 本应用优雅退出。
        要求 state=READY_TO_INSTALL。busy 时 409 UPDATE_BUSY。local-only。
        """
        try:
            status = await update_service.install()
        except UpdateError as exc:
            return _update_error_response(exc)
        return JSONResponse(status)

    @app.post("/api/update/cancel", dependencies=[Depends(_require_loopback)])
    async def api_update_cancel() -> Response:
        """
        取消下载（§40）：只允许 state=DOWNLOADING（置 cancel event，不强杀线程），
        下载循环检测到 event 后删除 .part 回到 UPDATE_AVAILABLE。local-only。
        """
        try:
            status = await update_service.cancel()
        except UpdateError as exc:
            return _update_error_response(exc)
        return JSONResponse(status)

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request, exc: Exception) -> JSONResponse:
        """兜底：Traceback 只写日志，前端拿到人类可读错误。"""
        logger.exception("未处理异常 %s: %r", request.url.path, exc)
        return JSONResponse(status_code=500, content=_err("INTERNAL_ERROR", "内部错误，详见 monitor.log"))

    @app.get("/api/summary")
    async def api_summary() -> dict:
        """
        今日 / 本月 / 累计总量（daily_usage 按本机系统日期归集）。

        compute_tokens = prompt + output
        logical_tokens = prompt + cached + output

        Phase 16B（BUG-A 修复）：month 改由后端计算。此前前端用浏览器本地
        'YYYY-MM' 字符串前缀匹配 /api/daily 返回的行，日期来源与 daily_usage
        的归集日期（collector 采集时刻的 local_date）分离，且仅在页面首次加载
        时取一次快照（月内不更新）——跨月/重置/时钟边界等场景下"今日 > 0 但
        本月 = 0"。现在 month 与 today 同源：同一批行、同一个 local_date()
        前缀判定，无时区/双日期源问题。
        """
        now = collector.clock.now()
        today_str = local_date(now)
        month_key = today_str[:7]  # 'YYYY-MM'，与 local_date 完全同源
        # 1.5.0 D6：一条 SQL 条件聚合（CASE 按日期段 + COALESCE）——旧实现
        # 全量物化 daily_usage 行再在 Python 里 3×3 组求和，数据随使用年限
        # 线性增长；聚合语义与旧实现完全同源（见 db.get_summary_aggregates）。
        agg = db.get_summary_aggregates(today_str, month_key)
        return {
            "today": _summary_shape(agg["today"]["prompt_tokens"],
                                    agg["today"]["cached_tokens"],
                                    agg["today"]["output_tokens"]),
            "month": _summary_shape(agg["month"]["prompt_tokens"],
                                    agg["month"]["cached_tokens"],
                                    agg["month"]["output_tokens"]),
            "total": _summary_shape(agg["total"]["prompt_tokens"],
                                    agg["total"]["cached_tokens"],
                                    agg["total"]["output_tokens"]),
            "month_key": month_key,
        }

    def _day_quality(date: str, day_samples: list | None = None,
                     gap_stats: dict | None = None) -> dict:
        """
        某自然日的 Monitoring Coverage / 缺口统计（Phase 11）。

        Monitoring Coverage = 当天监控时间窗内无已知采集缺口的时间占比
        （**不是** Token 统计准确率，定义见 README）。
        时间窗规则：
        - 当天仍有 live_samples（48h 保留内）：窗 = 首个样本 -> 末个样本
          （今天则到"现在"，上限为末样本 + 2 个采集间隔，避免把正常等待算进窗口）；
        - 更早的自然日（live 已清理）但有 daily 行：窗按 24h 估算（该日确实
          运行过监控——daily 行就是证据；已知缺口按实际时长扣减）；
        - 无任何数据：coverage = null。
        now 取自 collector.clock（与数据时间戳同源）。

        AUDIT-DB-003：day_samples 可预传（按日分组好的样本）——原实现在**每次调用**
        都全量加载 live_samples 再过滤，/api/daily 对 30 天循环 => 30 次全量扫描
        （48h 保留下每次 ~1.7 万行）。调用方在循环外取一次并分组后传入。

        1.5.0 D1：gap_stats 可预传（get_gap_stats_by_day 批量结果按日分发）——
        调用方整窗一次 SQL；未预传时回退逐日查询（原行为）。
        """
        now = collector.clock.now()
        today = local_date(now)
        if day_samples is None:
            try:
                all_samples = db.get_live_samples(hours=None)
            except Exception:
                all_samples = []
            day_samples = [s for s in all_samples if local_date(s["timestamp"]) == date]
        if gap_stats is None:
            gap_stats = db.get_gap_stats(date)
        coverage = None
        if day_samples:
            first = day_samples[0]["timestamp"]
            last = day_samples[-1]["timestamp"]
            if date == today:
                window_end = min(now, last + collector.interval * 2)
            else:
                window_end = last
            window = max(0.0, window_end - first)
            in_window = min(gap_stats["total_gap_seconds"], window) if window > 0 else 0.0
            coverage = 100.0 if window <= 0 else round(max(0.0, 100.0 * (1.0 - in_window / window)), 2)
        elif date < today and db.has_daily_date(date):
            # 过去某天：daily 行存在 => 当天有监控运行；按 24h 窗估算
            # 1.3.7 S7：无 daily 行 -> coverage 保持 None（"未开始监测"），
            # 不伪造 100%（与完整性趋势同口径）
            in_day = min(gap_stats["total_gap_seconds"], 86400.0)
            coverage = round(max(0.0, 100.0 * (1.0 - in_day / 86400.0)), 2)
        return {
            "monitoring_coverage_percent": coverage,
            "gap_count": gap_stats["gap_count"],
            "possible_token_loss": bool(gap_stats["possible_token_loss"]),
        }

    def _build_daily_csv_body(rows: list, all_live: list) -> bytes:
        """
        AUDIT-1.1.1 PERF-1111-013：daily CSV 构建（工作线程执行，经
        asyncio.to_thread 调用）。

        逐行的 Monitoring Coverage 需要 db.gap_stats_threadsafe（独立连接，
        不跨线程复用主连接），数百~数千行在事件循环里跑会周期性卡住所有
        HTTP 端点。DB 读取（get_daily_usage / get_live_samples）已在端点的
        事件循环线程完成，这里只算 + 拼 CSV。
        """
        live_by_date: dict[str, list] = {}
        for s in all_live:
            live_by_date.setdefault(local_date(s["timestamp"]), []).append(s)
        now = collector.clock.now()
        today = local_date(now)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "date", "prompt_tokens", "cached_tokens", "output_tokens",
            "compute_tokens", "logical_tokens", "draft_tokens", "accepted_tokens",
            "mtp_accept_rate", "prompt_seconds", "predicted_seconds",
            # Phase 11：数据质量字段
            "monitoring_coverage_percent", "gap_count", "possible_token_loss",
            # 1.1.2：缓存复用率（缓存复用 / (Prompt + 缓存复用) * 100）
            "reuse_rate_percent",
        ])
        for r in rows:
            prompt = r.get("prompt_tokens") or 0
            cached = r.get("cached_tokens") or 0
            output = r.get("output_tokens") or 0
            draft = r.get("draft_tokens") or 0
            accepted = r.get("accepted_tokens") or 0
            rate = round(accepted / draft * 100.0, 2) if draft > 0 else ""
            date = r.get("date")
            coverage, gap_count, possible_loss = "", 0, False
            if date:
                day_samples = live_by_date.get(date, [])
                gap_stats = db.gap_stats_threadsafe(date)
                coverage = None
                if day_samples:
                    first = day_samples[0]["timestamp"]
                    last = day_samples[-1]["timestamp"]
                    if date == today:
                        window_end = min(now, last + collector.interval * 2)
                    else:
                        window_end = last
                    window = max(0.0, window_end - first)
                    in_window = min(gap_stats["total_gap_seconds"], window) if window > 0 else 0.0
                    coverage = 100.0 if window <= 0 else round(max(0.0, 100.0 * (1.0 - in_window / window)), 2)
                elif date < today:
                    in_day = min(gap_stats["total_gap_seconds"], 86400.0)
                    coverage = round(max(0.0, 100.0 * (1.0 - in_day / 86400.0)), 2)
                gap_count = gap_stats["gap_count"]
                possible_loss = bool(gap_stats["possible_token_loss"])
            # 1.1.2：缓存复用率（与页面 /api/daily 口径一致：缓存复用 / (Prompt + 缓存复用)）
            reuse_denom = prompt + cached
            reuse_rate = round(cached / reuse_denom * 100.0, 2) if reuse_denom > 0 else ""
            writer.writerow([
                date, prompt, cached, output,
                prompt + output, prompt + cached + output,
                draft, accepted, rate,
                r.get("prompt_seconds") if r.get("prompt_seconds") is not None else 0,
                r.get("predicted_seconds") if r.get("predicted_seconds") is not None else 0,
                coverage if coverage is not None else "",
                gap_count, "yes" if possible_loss else "no",
                reuse_rate,
            ])
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    _DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    def _parse_calendar_date(value: str | None) -> str | None:
        """'YYYY-MM-DD' 严格校验（合法日历日期 + 格式），非法返回 None。"""
        if value is None:
            return None
        if not _DATE_RE.match(value):
            return None
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            return None
        return value

    # ---------- Round-5 History 页：全局时间范围 ----------
    def _history_range(
        preset: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> tuple[float, float, str]:
        """
        解析 History 页时间范围 -> (start_ts, end_ts, label)。

        preset ∈ {24h, 7d, 30d, all}（now - N -> now）；
        或 start_date/end_date（'YYYY-MM-DD'，服务器本机日历日，§19 自定义范围）。
        自定义优先；两者都不合法 -> 400。end_ts 统一为 now（今天桶只计到当前，§57-58）。
        """
        now = collector.clock.now()
        today = local_date(now)
        if (start_date is not None) or (end_date is not None):
            if _parse_calendar_date(start_date) is None or _parse_calendar_date(end_date) is None:
                raise HTTPException(status_code=400, detail="自定义范围需同时提供合法 start_date / end_date")
            s_s, e_s = start_date, end_date
            if s_s > e_s:
                raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
            if e_s > today:
                # A5（1.5.0 阶段四）：同 /api/summary——服务器日历日为准，钳制不 400。
                e_s = today
            start_ts = datetime.strptime(s_s, "%Y-%m-%d").timestamp()
            # end_ts = end_date 当日 24:00（但今天则到 now；§57-58 未来时段不入 expected）
            end_next = (datetime.strptime(e_s, "%Y-%m-%d") + timedelta(days=1)).timestamp()
            end_ts = min(now, end_next)
            return start_ts, end_ts, "custom"
        preset = preset or "7d"
        span = {"24h": 86400.0, "7d": 7 * 86400.0, "30d": 30 * 86400.0}.get(preset)
        if span is None:
            if preset == "all":
                # 全部：监测开始（最早 live 样本）-> now；无数据则 30 天兜底
                lo, hi = db.get_live_bounds()
                start_ts = lo if lo is not None else now - 30 * 86400.0
                return start_ts, now, "all"
            raise HTTPException(status_code=400, detail="未知 preset")
        return now - span, now, preset

    def _coverage_window_for_day(
        date: str, day_samples: list, today: str, now: float,
        start_ts: float, end_ts: float,
    ) -> tuple[float, float, bool]:
        """
        某自然日（或"今天到 now"）的监控时间窗，**与请求范围 [start_ts, end_ts] 求交**。
        返回 (窗口秒, 有效秒=窗口-缺口秒, 是否完整)。监测开始前 / 未来时段不计（§59-58）。
        口径与 _day_quality 同源：窗口 = 首样本->末样本（今天到 min(now, 末+2 间隔)），
        过去无 live 但有 daily 行 -> 24h 估算；再与 [start_ts, end_ts] 取交集。
        """
        win = None  # (window_start, window_end)
        if day_samples:
            first = day_samples[0]["timestamp"]
            last = day_samples[-1]["timestamp"]
            w_end = min(now, last + collector.interval * 2) if date == today else last
            win = (first, w_end)
        elif date < today and db.has_daily_date(date):
            # 过去自然日（live 已清理）但有 daily 行：整日 24h 估算
            # 1.3.7 S7：无 daily 行 = 监测未开始/未运行 -> 窗口 0（null），
            # 绝不伪造 100% 覆盖（与用量页"未开始监测"同口径）
            day0 = datetime.strptime(date, "%Y-%m-%d").timestamp()
            win = (day0, day0 + 86400.0)
        if win is None:
            return 0.0, 0.0, False
        # 与请求范围求交（未来时段 / 监测开始前不计）
        ws = max(win[0], start_ts)
        we = min(win[1], end_ts, now)
        if we <= ws:
            return 0.0, 0.0, False
        window = we - ws
        # 缺口秒：用 [ws, 次日00:00) 收窄的当日统计，再按窗口占比粗估（小时桶见 trend）
        gap_stats = db.get_gap_stats(date, start_ts=ws)
        in_window = min(gap_stats["total_gap_seconds"], window) if window > 0 else 0.0
        valid = max(0.0, window - in_window)
        full = (date < today) and (we - ws) >= 86400.0 - 1.0
        return window, valid, full

    @app.get("/api/daily")
    async def api_daily(days: int = Query(30, ge=1, le=3650), all: bool = False,
                        month: bool = False,
                        start_date: str | None = None,
                        end_date: str | None = None) -> dict:
        """
        最近 N 个自然日的统计（日期升序）；all=true 时返回全部历史（无上限）；
        month=true 时只返回**当前自然月**（本机日期前缀 YYYY-MM）；
        start_date/end_date（'YYYY-MM-DD'，**服务器本机日历日**）给出自定义
        闭区间时按区间过滤（优先级最高，其余参数忽略）。

        只返回实际有数据的天（无使用量的天没有行，空档由前端补齐）；
        每行含原始字段 + compute_tokens / logical_tokens 派生字段
        + Phase 11 数据质量字段（monitoring_coverage_percent / gap_count /
        possible_token_loss）。

        响应附 `range` 元数据：{mode, start_date, end_date, today}。
        mode ∈ "recent" | "all" | "month" | "custom"；start/end 为实际返回
        窗口的闭区间（recent 模式 end = 今天，start = 今天-(days-1)），
        供前端补全缺失日、标注"今天"、渲染自定义范围标签。

        AUDIT-1.1.1 BUG-1111-005：month 过滤移到服务端——此前前端取 31 天再按
        浏览器本地 'YYYY-MM' 前缀过滤，日期来源与 daily_usage 归集日期分离
        （跨月/时钟边界下"本月"可能漏行），且仅在页面加载时取一次快照。现在与
        /api/summary 的 month_key 同源（同一 collector.clock、同一 local_date 前缀）。
        自定义范围（1.1.2）：起止与 all 同一 local_date 日历口径——服务器本机
        日期，前端不再用浏览器时区推算窗口；非法格式 / 起>止 / 止>今天 / 跨度
        >3650 天 → 400。
        """
        now = collector.clock.now()
        today = local_date(now)
        start_s = end_s = None
        if start_date is not None or end_date is not None:
            start_s = _parse_calendar_date(start_date)
            end_s = _parse_calendar_date(end_date)
            if start_date is None or end_date is None or start_s is None or end_s is None:
                raise HTTPException(status_code=400, detail="start_date 与 end_date 必须同时提供且为 YYYY-MM-DD 日期")
            if start_s > end_s:
                raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
            if end_s > today:
                # A5（1.5.0 阶段四）：服务器本机日历日为准——前端 meta.today 跨
                # 时区可能滞后，未来 end_date 不再 400；钳制到今天并在响应 range
                # 回显钳制值（前端以 meta.today 重新同步）。
                end_s = today
            span = (datetime.strptime(end_s, "%Y-%m-%d") - datetime.strptime(start_s, "%Y-%m-%d")).days
            if span + 1 > 3650:
                raise HTTPException(status_code=400, detail="时间范围最多 3650 天")
        all_rows = db.get_daily_usage()
        mode = "recent"
        if start_s:
            rows = [r for r in all_rows if start_s <= r["date"] <= end_s]
            mode = "custom"
        elif all:
            rows = all_rows
            mode = "all"
            start_s, end_s = (all_rows[0]["date"], today) if all_rows else (today, today)
        elif month:
            month_key = today[:7]
            rows = [r for r in all_rows if r["date"].startswith(month_key)]
            mode = "month"
            start_s, end_s = today[:7] + "-01", today
        else:
            cutoff = local_date(now - (days - 1) * 86400)
            rows = [r for r in all_rows if r["date"] >= cutoff]
            start_s, end_s = cutoff, today
        # AUDIT-DB-003：live 样本一次取全、按日分组（原实现在循环内每天全量扫一次）
        try:
            all_live = db.get_live_samples(hours=None)
        except Exception:
            all_live = []
        live_by_date: dict[str, list] = {}
        for s in all_live:
            live_by_date.setdefault(local_date(s["timestamp"]), []).append(s)
        # 1.5.0 D1：整窗缺口统计一次 SQL（同 _day_quality 的 gap_stats 预传）
        try:
            gap_dates = [r["date"] for r in rows]
            batch_gaps = (db.get_gap_stats_by_day(min(gap_dates), max(gap_dates))
                          if gap_dates else {})
        except Exception:
            batch_gaps = {}
        out = []
        for r in rows:
            row = _with_derived(r)
            row.update(_day_quality(r["date"], live_by_date.get(r["date"], []),
                                    batch_gaps.get(r["date"])))
            out.append(row)
        return {
            "days": out,
            "range": {
                "mode": mode, "start_date": start_s, "end_date": end_s, "today": today,
                # 服务器当前时刻（供前端渲染"今天 · 截至 HH:MM"部分日标注，
                # 与 local_date 同一时钟，浏览器时区不参与"今天"判定）
                "server_now_iso": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M"),
                "server_now_hhmm": datetime.fromtimestamp(now).strftime("%H:%M"),
            },
        }

    def _range_coverage_window(gap_stats: dict, date: str, today: str,
                               day_samples: list, now: float) -> tuple[float, bool] | None:
        """
        与 _day_quality 同口径的覆盖窗口（秒）：
        - 当日有 live 样本：首样本 → 末样本（今天到 min(now, 末样本+2 间隔)）；
        - 过去自然日（live 已清理）但 daily 行存在：按 24h 估算（监控当天运行过）；
        - 今天但无 live 样本：窗 0（尚未积累可观测时间）。
        返回 (窗口秒, 窗口是否完整一天)；无窗口时返回 None。
        """
        if day_samples:
            first = day_samples[0]["timestamp"]
            last = day_samples[-1]["timestamp"]
            if date == today:
                window_end = min(now, last + collector.interval * 2)
            else:
                window_end = last
            window = max(0.0, window_end - first)
            return window, (date < today)
        # 1.3.7 S7：与 _day_quality/_coverage_window_for_day 同口径——
        # 无 daily 行 = 监测未开始，不伪造 24h 窗
        if date < today and db.has_daily_date(date):
            return 86400.0, True
        if date == today:
            return 0.0, False
        return None

    # 1.5.0 A19：/api/range-stats 已删除——全仓无消费者（前端/测试从未调用）。
    # 其口径由 /api/usage-summary 完全超集承接（coverage_percent/gap_seconds/
    # gap_count/possible_token_loss/valid_days/no_data_days/calendar_days）；
    # _range_coverage_window 保留（usage-summary 仍是该口径消费者）。

    @app.get("/api/today-hourly")
    async def api_today_hourly() -> dict:
        """
        今日按小时聚合的 Token 用量（1.1.2，供使用趋势的"小时"视图）。

        数据源为 live_samples（48h 保留）；小时桶**服务器本机时间**
        （local_date 同口径）。只返回有样本的小时桶（0-23），前端按缺失
        小时不画值（空 ≠ 0）。含 today（YYYY-MM-DD）供前端标注。
        """
        now = collector.clock.now()
        today = local_date(now)
        # §12-R4 节⑧：Strata 请求级入账 → 小时桶按请求**开始时间**（业务时间
        # 口径，与 daily_usage 归属一致）；吞吐曲线仍用 live_samples 采样时间。
        # llama 等不入账 → live_samples 采集时间口径（与其 daily 差分一致）。
        if getattr(collector, "provider_id", None) == "strata":
            try:
                out = db.get_hourly_business(today)
            except Exception:
                out = []
            return {"date": today, "hours": out}
        try:
            # 1.5.0 D1：只取今日行（SQL 日期范围，走 timestamp 索引）——旧实现
            # hours=None 全量取回再逐行过滤（48h 保留 = 白扫两天的行）
            samples = db.get_live_samples_day(today)
        except Exception:
            samples = []
        # live_samples 存的是本轮 delta（prompt/cached/output）；
        # logical = prompt + cached + output，compute = prompt + output
        buckets: dict[int, dict] = {}
        for s in samples:
            hour = datetime.fromtimestamp(s["timestamp"]).hour
            b = buckets.get(hour)
            if b is None:
                b = buckets[hour] = {"hour": hour, "logical_tokens": 0,
                                     "compute_tokens": 0, "cached_tokens": 0,
                                     "prompt_tokens": 0, "output_tokens": 0}
            p = int(s.get("prompt_delta") or 0)
            c = int(s.get("cached_delta") or 0)
            o = int(s.get("output_delta") or 0)
            b["prompt_tokens"] += p
            b["cached_tokens"] += c
            b["output_tokens"] += o
            b["compute_tokens"] += p + o
            b["logical_tokens"] += p + c + o
        out = [buckets[h] for h in sorted(buckets)]
        return {"date": today, "hours": out}

    @app.get("/api/usage-summary")
    async def api_usage_summary(days: int = Query(30, ge=1, le=3650), all: bool = False,
                                month: bool = False,
                                start_date: str | None = None,
                                end_date: str | None = None) -> dict:
        """
        使用汇总块的**区间级**聚合（1.1.2）——/api/daily 同参数、同窗口，
        一次请求给出汇总卡全部数字，前端不再自行求和：

        - totals：Prompt / 缓存复用 / 生成 / 实际计算 / Token 总量（区间求和）；
        - cache_reuse_rate_percent：缓存复用 / (Prompt + 缓存复用) * 100
          （分母 0 -> null；术语=缓存复用率，**不是**缓存命中率）；
        - daily_avg_logical：Token 总量 / 有效数据天数（无有效天 -> null）；
        - peak_day：区间内 Token 总量最大的日子 {date, logical_tokens}（无 -> null）；
        - coverage_percent：采集覆盖率 = Σ窗口内有效时间 / Σ窗口总时间 * 100
          （**加权**，非逐日算术平均；无窗口 -> null）；
        - gap_seconds / gap_count / possible_token_loss：区间内采集缺口聚合
          （1.6 项7：gap_count = start_timestamp 落入区间的原始行数，与历史页
          get_gap_range_stats 同语义——跨午夜缺口只计 1 次；有 live 样本的日
          缺口秒自窗口起点（首样本）起算，首样本前的缺口不再侵蚀覆盖）；
        - valid_days / calendar_days / no_data_days；
        - range：回显 {start_date, end_date}（自然日窗口）。

        参数校验与 /api/daily 自定义范围一致（非法 400）。

        窗口口径为自然日（cutoff = 今天-(days-1)）；历史页 preset=7d 是滚动
        168h——两页对同区间对账时请用历史页自定义范围（start_date/end_date）。
        """
        now = collector.clock.now()
        today = local_date(now)
        # —— 窗口选择：与 /api/daily 完全同构 ——
        start_s = end_s = None
        if start_date is not None or end_date is not None:
            start_s = _parse_calendar_date(start_date)
            end_s = _parse_calendar_date(end_date)
            if start_date is None or end_date is None or start_s is None or end_s is None:
                raise HTTPException(status_code=400, detail="start_date 与 end_date 必须同时提供且为 YYYY-MM-DD 日期")
            if start_s > end_s:
                raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
            if end_s > today:
                # A5（1.5.0 阶段四）：服务器本机日历日为准——前端 meta.today 跨
                # 时区可能滞后，未来 end_date 不再 400；钳制到今天并在响应 range
                # 回显钳制值（前端以 meta.today 重新同步）。
                end_s = today
            if (datetime.strptime(end_s, "%Y-%m-%d") - datetime.strptime(start_s, "%Y-%m-%d")).days + 1 > 3650:
                raise HTTPException(status_code=400, detail="时间范围最多 3650 天")
        all_rows = db.get_daily_usage()
        if start_s:
            rows = [r for r in all_rows if start_s <= r["date"] <= end_s]
        elif all:
            rows = all_rows
            start_s, end_s = (all_rows[0]["date"], today) if all_rows else (today, today)
        elif month:
            month_key = today[:7]
            rows = [r for r in all_rows if r["date"].startswith(month_key)]
            start_s, end_s = today[:7] + "-01", today
        else:
            cutoff = local_date(now - (days - 1) * 86400)
            rows = [r for r in all_rows if r["date"] >= cutoff]
            start_s, end_s = cutoff, today
        # —— Token 汇总（区间求和）——
        prompt = sum(r["prompt_tokens"] or 0 for r in rows)
        cached = sum(r["cached_tokens"] or 0 for r in rows)
        output = sum(r["output_tokens"] or 0 for r in rows)
        logical = prompt + cached + output
        compute = prompt + output
        reuse_denom = prompt + cached
        reuse_rate = round(cached / reuse_denom * 100.0, 2) if reuse_denom > 0 else None
        valid_days = len(rows)
        daily_avg = round(logical / valid_days) if valid_days > 0 else None
        peak = None
        if rows:
            p = max(rows, key=lambda r: (r["prompt_tokens"] or 0) + (r["cached_tokens"] or 0) + (r["output_tokens"] or 0))
            peak = {"date": p["date"],
                    "logical_tokens": (p["prompt_tokens"] or 0) + (p["cached_tokens"] or 0) + (p["output_tokens"] or 0)}
        # —— 采集覆盖（与 _day_quality 同口径的加权窗口；1.5.0 A19 后本端点
        #    是该口径的唯一消费者）——
        try:
            all_live = db.get_live_samples(hours=None)
        except Exception:
            all_live = []
        live_by_date: dict[str, list] = {}
        for s in all_live:
            live_by_date.setdefault(local_date(s["timestamp"]), []).append(s)
        # 1.5.0 D1：整窗缺口统计一次 SQL（同 /api/daily 批量模式）
        try:
            gap_dates = [r["date"] for r in rows]
            batch_gaps = (db.get_gap_stats_by_day(min(gap_dates), max(gap_dates))
                          if gap_dates else {})
        except Exception:
            batch_gaps = {}
        # 1.6 项7：gap_count 用区间原始行数（与历史页 get_gap_range_stats 同
        # 语义，按 start_timestamp ∈ [start_s 00:00, end_s 次日00:00) 计数）——
        # 旧口径逐日求和 gap_count，跨午夜缺口被双计（用量页 50 vs 历史页 48）。
        try:
            _gap_range = db.get_gap_range_stats(
                datetime.strptime(start_s, "%Y-%m-%d").timestamp(),
                (datetime.strptime(end_s, "%Y-%m-%d")
                 + timedelta(days=1)).timestamp())
            gap_count_total = int(_gap_range.get("gap_count") or 0)
        except Exception:
            gap_count_total = sum(v.get("gap_count", 0) for v in batch_gaps.values())
        total_window = 0.0
        valid_window = 0.0
        gap_seconds = 0.0
        possible_loss = False
        for r in rows:
            date = r["date"]
            gap_stats = batch_gaps.get(date)
            if gap_stats is None:
                gap_stats = db.get_gap_stats(date)
            day_samples = live_by_date.get(date, [])
            win = _range_coverage_window(gap_stats, date, today,
                                         day_samples, now)
            if win:
                window, _full = win
                total_window += window
                # 1.6 项7：有 live 样本的日，缺口秒自窗口起点（首样本）起算，
                # 与历史页 _coverage_window_for_day 一致——旧批量口径为整日，
                # 首样本前的缺口也会侵蚀今日覆盖（历史页 85.5% vs 用量页 43.5%）。
                if day_samples:
                    try:
                        gs_day = db.get_gap_stats(
                            date, start_ts=day_samples[0]["timestamp"])
                    except Exception:
                        gs_day = gap_stats
                else:
                    gs_day = gap_stats
                in_window = min(gs_day["total_gap_seconds"], window) if window > 0 else 0.0
                valid_window += max(0.0, window - in_window)
                gap_seconds += in_window
            if gap_stats["possible_token_loss"]:
                possible_loss = True
        cal_days = max(1, (datetime.strptime(end_s, "%Y-%m-%d") - datetime.strptime(start_s, "%Y-%m-%d")).days + 1)
        coverage = None
        if total_window > 0:
            coverage = round(max(0.0, 100.0 * valid_window / total_window), 2)
        return {
            "totals": {"prompt_tokens": prompt, "cached_tokens": cached, "output_tokens": output,
                       "compute_tokens": compute, "logical_tokens": logical},
            "cache_reuse_rate_percent": reuse_rate,
            "daily_avg_logical": daily_avg,
            "peak_day": peak,
            "coverage_percent": coverage,
            "gap_seconds": round(gap_seconds, 1),
            "gap_count": gap_count_total,
            "possible_token_loss": possible_loss,
            "valid_days": valid_days,
            "calendar_days": cal_days,
            "no_data_days": max(0, cal_days - valid_days),
            # 1.6 项7：回显实际窗口（自然日），供前端/历史页对账同区间
            "range": {"start_date": start_s, "end_date": end_s},
        }

    @app.get("/api/throughput")
    async def api_throughput(minutes: int = Query(60, ge=5, le=1440)) -> dict:
        """
        Token 吞吐历史窗口（Round 5 §35-§48）。

        - minutes：5 / 15 / 60 / 360 / 1440（5/15分钟/1/6/24小时），钳到 [5,1440]
          （1.6 阶段三：概览吞吐图 5 分钟窗口接入，下限 15→5）；
          live_samples 保留时长不足 24h 时，available_minutes 反映真实可用窗口
          （§168-§169：不假装 24h 完整）。
        - samples：窗口内逐样本（时间戳/prompt_tps/decode_tps/requests_processing/
          requests_deferred/prompt_delta/output_delta/prompt_seconds/predicted_seconds/
          busy_slots），超过 2000 点做 bucket 降采样（_downsample_throughput）。
        - window_avg：窗口加权平均吞吐（_throughput_window_avg，Δtoken/Δseconds，
          不是逐样本 TPS 简单平均）。
        - 1.6 阶段一·修复7 字段区分：last_sample_ts=最后采样时间（空闲也推进）；
          last_activity_ts=最后一次"真正推理活动"的采样时间（processing/busy
          或 prompt/output delta 非零；窗口内无活动 -> null）；
        - 1.6.0 问题5 六口径区分：minutes=用户选择范围（range）；
          span_minutes=最老→最新样本分钟跨度（span）；available_minutes=
          min(自然分钟桶数, 整跨度+1)（coverage，真实数据存在时长：空库 0/
          单点 1/陈旧数据不冒充覆盖到现在；RC三节：partial 桶不再虚增——
          5 分钟连续数据曾虚报 6）；gaps/downsample=采集缺口（问题2）；
          last_sample_ts=最后采样时间；last_activity_ts=最后推理活动时间；
          window_minutes=有效绘图窗口（≤minutes 且被 coverage 钳制）。
        - 采集缺口（Monitoring Gap）后端统一识别（RC三节，_cadence_analysis）：
          间隔 > 3×中位周期 且 非局部节奏（连续 ≥3 相同间隔）且 非频次节奏
          （≥max(3, 5%×总间隔数)）；直通/降采样同口径，响应含 gaps 边界对 +
          downsample 元数据；前端 _gapBreaks 按 gaps 键精确匹配断线
          （§44-§45），无 gaps 键的旧路径（/api/live 等）退回 poll×3 启发式。
        """
        capped = max(5, min(1440, minutes))
        samples = db.get_live_samples(hours=capped / 60.0)
        # 1.6.0 问题5：六口径区分——range(minutes)/span(span_minutes)/
        # coverage(available_minutes)/gaps(问题2)/last_sample(last_sample_ts)/
        # last_inference(last_activity_ts)。旧版以「最老样本→now」跨度冒充
        # 可用时长：空库 max(1,0)=1、59 分钟前单点宣称 ~60 分钟。
        now = time.time()
        span_minutes, available_minutes = _throughput_coverage(samples, now)
        # 验收④：覆盖率不能超过用户选择窗口——数据多于所选窗口时 available
        # 只报所选量（window_minutes 亦 ≤ minutes）。
        available_minutes = min(available_minutes, capped)
        window = capped if capped <= available_minutes else max(5, available_minutes)
        # 加权平均在**原始**样本上算（精确），降采样只用于画图
        avg = _throughput_window_avg(samples)
        # 验收④：真实采集中断记录优先——data_gaps 与窗口重叠者（llama/
        # application 源；gpu 缺口不在 live_samples 产生空洞，排除），跨越
        # 中断边界的样本对即使节奏豁免也强制断线。since_ts 留 24h 余量覆盖
        # 窗口开始前已久的缺口；查询失败不阻塞主响应（节奏识别照常）。
        win_start = now - capped * 60
        known_gaps = []
        try:
            for g in db.get_gaps(since_ts=int(win_start) - 86400, limit=500):
                if (g.get("source") != "gpu"
                        and g.get("start_timestamp", 0) < now
                        and g.get("end_timestamp", 0) >= win_start):
                    known_gaps.append((g["start_timestamp"], g["end_timestamp"]))
        except Exception:
            known_gaps = []
        # 1.6.0 问题2：降采样返回 (points, gaps, meta)——gaps = 原始层识别的
        # 真实缺口在输出层的边界对；meta.applied 决定前端走精确边界模式
        plot, gaps, ds_meta = _downsample_throughput(samples, known_gaps=known_gaps)
        # 1.6 阶段一·修复7：区分"最后采样时间"与"最后推理活动时间"——
        # live_samples 空闲时照常落 0 delta 样本（timestamp 持续推进），原
        # last_activity_ts=最后样本时间会让空闲页显示"刚刚推理"。活动=
        # requests_processing/busy_slots>0 或 prompt/output delta>0（与 samples
        # 同窗；窗口内无活动 -> null）。
        def _has_activity(s):
            return bool((s.get("requests_processing") or 0) > 0
                        or (s.get("busy_slots") or 0) > 0
                        or (s.get("prompt_delta") or 0) > 0
                        or (s.get("output_delta") or 0) > 0)
        last_active_ts = next(
            (s["timestamp"] for s in reversed(samples) if _has_activity(s)), None)
        return {
            "minutes": capped,
            "available_minutes": available_minutes,
            "span_minutes": span_minutes,
            "window_minutes": window,
            "window_avg": avg,
            "samples": plot,
            "gaps": gaps,
            "downsample": ds_meta,
            "last_sample_ts": (samples[-1]["timestamp"] if samples else None),
            "last_activity_ts": last_active_ts,
        }

    @app.get("/api/live")
    async def api_live(minutes: int = Query(60, ge=1, le=2880)) -> dict:
        """
        最近 N 分钟的实时采样（每采集一轮一条）。

        含 prompt/cached/output delta、prompt_tps、decode_tps、
        requests_processing、requests_deferred、context_max、mtp_accept_rate、
        prompt_seconds/predicted_seconds（v6）。
        上限 2880（48h，live_samples 保留时长）。
        """
        samples = db.get_live_samples(hours=minutes / 60)
        return {"samples": samples}

    @app.get("/api/mtp")
    async def api_mtp() -> dict:
        """
        今日的 MTP / spec-decode 统计。

        - draft / accepted: 当日累计 delta（reset 安全）；
        - accept_rate: accepted / draft * 100，draft 为 0 时为 null；
        - positions: 仅当服务器提供 position 数据且当日有增量时返回，
          为当日 per-position 接受数（按 position 数值排序）。
        """
        # AUDIT-1.1.1 GAP-001："今日"必须与兄弟端点（/api/summary、/api/daily、
        # /api/mtp/daily）同源——collector.clock.now() 的 local_date，而非 wall
        # local_date()。wall 版本在 00:00:00 到当天首个采集之间会读昨天的行
        # （"今日 MTP 显示昨日累计"），且破坏 FakeClock 测试纪律。
        now = collector.clock.now()
        today_date = local_date(now)
        rows = db.get_daily_usage()
        today = next((r for r in rows if r["date"] == today_date), None) or {}
        draft = today.get("draft_tokens", 0) or 0
        accepted = today.get("accepted_tokens", 0) or 0
        num_drafts = today.get("draft_sequences", 0) or 0  # Phase 9：Draft Sequences
        result: dict = {
            "draft": draft,
            "accepted": accepted,
            "accept_rate": (accepted / draft * 100.0) if draft > 0 else None,
            # Phase 9 命名（与旧键并存，向后兼容）
            "draft_tokens": draft,
            "accepted_tokens": accepted,
            "num_drafts": num_drafts,
        }
        positions = db.get_mtp_position_daily(today_date)
        if positions:
            ordered = sorted(
                positions.items(),
                key=lambda kv: (0, int(kv[0])) if kv[0].isdigit() else (1, kv[0]),
            )
            result["positions"] = [
                {"position": pos, "accepted": val, "accepted_tokens": val} for pos, val in ordered
            ]
        return result

    @app.get("/api/mtp/daily")
    async def api_mtp_daily(days: int = Query(30, ge=1, le=365)) -> dict:
        """
        最近 N 个自然日的 MTP 统计（日期升序，无使用量的天也返回，值为 0 / rate=null）。

        供前端绘制 MTP 接受率每日趋势（与 /api/daily 的 mtp_accept_rate 同源）。
        """
        rows = {r["date"]: r for r in db.get_daily_usage()}
        days_out = []
        for date in _recent_dates(days, now=collector.clock.now()):  # AUDIT-ASYNC-005
            row = rows.get(date) or {}
            draft = row.get("draft_tokens", 0) or 0
            accepted = row.get("accepted_tokens", 0) or 0
            days_out.append({
                "date": date,
                "draft": draft,
                "accepted": accepted,
                "accept_rate": accepted / draft * 100.0 if draft > 0 else None,
            })
        return {"days": days_out}

    @app.get("/api/mtp/range")
    async def api_mtp_range(
        days: int | None = Query(None, ge=1, le=365),
        all_: bool = Query(False, alias="all"),
    ) -> dict:
        """
        MTP 区间聚合（Round 5 §82-§109）：今天/7天/30天/全部。

        与 /api/mtp（仅今日）同源（daily_usage + mtp_position_daily），但按区间
        求和，且一次性驱动 MTP Summary + 趋势 + 按位置三块（§84：范围控制整个
        Section，避免"Summary 今天 / Chart 4 天 / Position 又是今天"的混乱）。

        - days：最近 N 个自然日；all=true：全部历史（date <= 今天，升序）；
          都不传 = 今天（days=1）。
        - summary（区间求和）：
            draft_tokens / accepted_tokens / verification_steps（draft_sequences）
            accept_rate = accepted/draft*100（draft<=0 -> None，§94-§95）
            avg_draft_length = draft_tokens/verification_steps（steps<=0 -> None，§87-§88）
            avg_accepted_length = accepted_tokens/verification_steps（§89）
        - positions：区间内各 Draft 位置的已接受 Token 求和（§109；1.5.0 B6：
          与 summary 同窗一次 SQL，窗口天数见 position_window_days）。
          **只有 count**，无 per-position 分母 -> 前端禁止算分位置接受率（§104-§106）。
        - days_out：逐日 {date, draft, accepted, accept_rate}（供趋势折线，缺失日为
          accept_rate=null -> 前端 null 断线/留日期位）。
        """
        now = collector.clock.now()
        all_rows = db.get_daily_usage()
        if all_:
            date_list = sorted(r["date"] for r in all_rows if r["date"] <= local_date(now))
        else:
            d = 1 if days is None else days
            date_list = _recent_dates(d, now=now)
        rows = {r["date"]: r for r in all_rows}

        draft = 0
        accepted = 0
        steps = 0
        days_out = []
        for date in date_list:
            row = rows.get(date) or {}
            dd = row.get("draft_tokens", 0) or 0
            acc = row.get("accepted_tokens", 0) or 0
            st = row.get("draft_sequences", 0) or 0
            draft += dd
            accepted += acc
            steps += st
            days_out.append({
                "date": date,
                "draft": dd,
                "accepted": acc,
                "accept_rate": acc / dd * 100.0 if dd > 0 else None,
            })

        # 按位置求和（1.5.0 B6：与 summary 同窗一次 SQL——旧实现逐日循环
        # N 次查询；窗口取 [date_list 首日, 末日] 含两端，覆盖全部区间日）。
        window_days = 0
        if date_list:
            d0 = datetime.strptime(date_list[0], "%Y-%m-%d")
            d1 = datetime.strptime(date_list[-1], "%Y-%m-%d")
            window_days = (d1 - d0).days + 1
        pos_sum: dict[str, int] = (
            db.get_mtp_position_daily(date_list[-1], days=window_days)
            if window_days else {}
        )
        ordered = sorted(
            pos_sum.items(),
            key=lambda kv: (0, int(kv[0])) if kv[0].isdigit() else (1, kv[0]),
        )
        positions = [
            {"position": pos, "accepted": val, "accepted_tokens": val}
            for pos, val in ordered
        ]

        return {
            "range": "all" if all_ else ("today" if (days in (None, 1)) else str(days)),
            "summary": {
                "draft_tokens": draft,
                "accepted_tokens": accepted,
                "verification_steps": steps,
                "accept_rate": accepted / draft * 100.0 if draft > 0 else None,
                "avg_draft_length": draft / steps if steps > 0 else None,
                "avg_accepted_length": accepted / steps if steps > 0 else None,
            },
            "days": days_out,
            "positions": positions,
            "position_window_days": window_days,
        }

    return app


def main() -> None:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="TokenMonitor FastAPI 后端（参数来自 config.json）")
    parser.add_argument("--url", default=None, help="llama-server 基础地址（覆盖 config.json）")
    parser.add_argument("--db", default=None, help="SQLite 路径（覆盖 config.json）")
    parser.add_argument("--interval", type=float, default=None, help="采集间隔秒数（覆盖 config.json）")
    args = parser.parse_args()

    # 先挂载日志 handler（默认级别），保证 load_config 的警告/错误能写入 monitor.log
    setup_logging()
    loaded = load_config()
    cfg = loaded.config
    apply_overrides(cfg, url=args.url, db_path=args.db, interval=args.interval)
    log = setup_logging(cfg.logging)  # 幂等：按配置调整级别

    db = Database(
        cfg.database_path,
        wal=cfg.database.wal,
        retention_seconds=cfg.collector.live_retention_hours * 3600,
        pre_migration_backup_dir=app_data_dir() / "backups",
    )
    # 1.3.0：解析推理后端（auto -> /health + /metrics 只读识别；失败按 llama.cpp）
    provider = resolve_runtime_provider(cfg)
    collector, gpu = build_collector(cfg, db, provider=provider)
    # 1.1：System & Hardware Telemetry collectors（故障隔离：各自独立，
    # 失败绝不影响 Token 采集 / GPU 采集）。
    # 1.3.0：llama.cpp 运行时采集器仅 llama.cpp 后端需要（Strata 用 StrataCollector
    # 自带的 /health /slots /props /v1/models 轮询）。
    runtime = None
    if provider != PROVIDER_STRATA:
        runtime = LlamaRuntimeCollector(cfg, db=db)
    system = SystemCollector(cfg, db=db)
    sensors = HardwareSensorProvider(cfg, db=db)
    app = build_app(db, collector, loaded, gpu,
                    runtime=runtime, system=system, sensors=sensors)

    log.info("启动 FastAPI: http://%s:%s（Ctrl+C 停止）", cfg.web.host, cfg.web.port)
    # log_config=None：uvicorn 不覆盖全局 logging 配置，
    # 其日志传播到 root（控制台 + monitor.log）；访问日志在 setup_logging 中降到 WARNING
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.web.host, port=cfg.web.port, log_config=None))
    try:
        server.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
