"""
1.4.0 性能参数追踪测试：strata_perf 纯函数 / 采集落库管线 / perf DB 层 / perf API。

覆盖任务书 §性能参数追踪 的关键不变量：
- 配置档案只收静态旋钮，动态值（vram_free_mib/arena_mib）绝不进指纹；
- 指纹稳定：键序无关、浮点噪声归一；
- 缺失字段不造默认值；
- 请求行 prompt_new 回退链（prompt_read 优先，其次 prompt_tokens-reused）；
- queue_s 来自 telemetry activity（queued→admitted）映射；
- 档案 upsert 去重 + first_seen 回退映射；
- 请求 INSERT OR IGNORE 去重；profile_id 筛选；保留策略清理；
- API：/api/perf/configs 的 config 已解析（import json 回归）、meta 仅本地可改、
  requests 的 profile_id 筛选与 422 校验。

运行：python -m unittest discover -s tests
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from clock import FakeClock
from configutil import make_config, make_loaded
from db import Database
from server import build_app, build_collector
from strata_collector import StrataCollector
from strata_perf import (
    _num,
    _norm_spec,
    compute_stats,
    config_fingerprint,
    extract_config,
    request_row,
)

T0 = 1_700_000_000.0


def _with_client(app, host):
    """ASGI 包装：显式设置客户端 socket 地址（TestClient 默认不是真实地址）。"""

    async def wrapper(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = dict(scope)
            scope["client"] = (host, 12345)
        await app(scope, receive, send)

    return wrapper


# ---------------------------------------------------------------------------
# 1. strata_perf 纯函数
# ---------------------------------------------------------------------------

class TestPerfPureFunctions(unittest.TestCase):
    def test_num_normalization(self):
        self.assertIsNone(_num(True))          # bool 不当数字
        self.assertIsNone(_num(None))
        self.assertIsNone(_num("8"))           # 字符串不是数字
        self.assertIsNone(_num(float("nan")))
        self.assertIsNone(_num(float("inf")))
        self.assertEqual(_num(8), 8)           # int 保持 int
        self.assertIsInstance(_num(8), int)
        self.assertEqual(_num(1.5), 1.5)
        self.assertIsInstance(_num(1.5), float)

    def test_norm_spec(self):
        self.assertEqual(_norm_spec("8"), 8)   # 任务书提醒：spec 可能是字符串
        self.assertEqual(_norm_spec("1.5"), 1.5)
        self.assertEqual(_norm_spec("x"), "x")  # 非数值原样
        self.assertIsNone(_norm_spec(None))
        self.assertEqual(_norm_spec(4), 4)
        self.assertIsNone(_norm_spec(True))    # bool 不当数字

    def _metrics(self, **engine):
        base = {"model": "m.gguf", "max_context": 4096}
        base.update(engine)
        return {"engine": base}

    def test_extract_config_maps_engine_keys(self):
        cfg = extract_config(self._metrics(
            version="1.3.1", kv="q8_0", spec="8", drafting="lookup"))
        self.assertEqual(cfg["model"], "m.gguf")
        self.assertEqual(cfg["context"], 4096)        # max_context → context
        self.assertEqual(cfg["engine_version"], "1.3.1")  # version → engine_version
        self.assertEqual(cfg["kv"], "q8_0")
        self.assertEqual(cfg["spec"], 8)              # 字符串 spec 归一化为数值
        self.assertEqual(cfg["drafting"], "lookup")

    def test_extract_config_missing_fields_stay_none(self):
        cfg = extract_config(self._metrics())
        for key in ("spec", "kv", "drafting", "prefill_cap", "pcie_frac"):
            self.assertIsNone(cfg[key], f"{key} 缺失时应为 None（不造默认）")

    def test_extract_config_no_engine_returns_empty(self):
        self.assertEqual(extract_config(None), {})
        self.assertEqual(extract_config({}), {})
        self.assertEqual(extract_config({"requests": []}), {})

    def test_extract_config_devices_sorted_and_ram_fallbacks(self):
        m = self._metrics()
        m["hardware_static"] = {
            "devices": [{"name": "RTX 4090"}, {"model": "Apple M2"}],
        }
        cfg = extract_config(m)
        self.assertEqual(cfg["devices"], ["Apple M2", "RTX 4090"])  # 排序稳定
        self.assertIsNone(cfg["ram_total"])
        m2 = self._metrics()
        m2["hardware"] = {"mem_total": 32768}
        self.assertEqual(extract_config(m2)["ram_total"], 32768)
        m3 = self._metrics()
        m3["hardware"] = {"memory_total": 16384}
        self.assertEqual(extract_config(m3)["ram_total"], 16384)

    def test_extract_config_engine_version_fallback(self):
        cfg = extract_config({"engine": {"engine": "strata 1.3.1"}})
        self.assertEqual(cfg["engine_version"], "strata 1.3.1")

    def test_fingerprint_order_independent_and_stable(self):
        a = extract_config(self._metrics(kv="q8_0", spec=8))
        b = dict(reversed(list(a.items())))  # 键序颠倒
        self.assertEqual(config_fingerprint(a), config_fingerprint(b))
        self.assertEqual(config_fingerprint(a), config_fingerprint(a))
        fp = config_fingerprint(a)
        self.assertEqual(len(fp), 16)
        int(fp, 16)  # 必须是 hex

    def test_fingerprint_ignores_volatile_and_float_noise(self):
        base = extract_config(self._metrics(kv="q8_0"))
        fp1 = config_fingerprint(base)
        # 动态值（vram_free_mib/arena_mib）变化 → 档案不变 → 指纹不变
        noisy = extract_config(self._metrics(kv="q8_0", vram_free_mib=1234,
                                             arena_mib=999))
        self.assertNotIn("vram_free_mib", noisy)
        self.assertNotIn("arena_mib", noisy)
        self.assertEqual(fp1, config_fingerprint(noisy))
        # 浮点噪声：0.1+0.2 与 0.3 归一化后同指纹
        c1 = dict(base, pcie_frac=0.1 + 0.2)
        c2 = dict(base, pcie_frac=0.3)
        self.assertEqual(config_fingerprint(c1), config_fingerprint(c2))
        # 真变更 → 指纹不同
        c3 = dict(base, kv="q4_0")
        self.assertNotEqual(fp1, config_fingerprint(c3))

    def test_request_row_requires_id(self):
        self.assertIsNone(request_row({}, server_id="s", instance_id="i"))
        self.assertIsNone(request_row("x", server_id="s", instance_id="i"))

    def test_request_row_time_semantics(self):
        row = request_row({"id": "r1", "time": 100.0, "duration_s": 2.5},
                          server_id="s", instance_id="i")
        self.assertEqual(row["start_ts"], 100.0)
        self.assertEqual(row["end_ts"], 102.5)   # end_ts = time + duration_s
        row2 = request_row({"id": "r2", "time": 100.0},
                           server_id="s", instance_id="i")
        self.assertIsNone(row2["end_ts"])        # duration 缺失 → end_ts=None

    def test_request_row_prompt_new_fallback_chain(self):
        # prompt_read 优先
        row = request_row({"id": "r1", "prompt_read": 10, "prompt_tokens": 100,
                           "reused": 90}, server_id="s", instance_id="i")
        self.assertEqual(row["prompt_new"], 10)
        self.assertEqual(row["cached_tokens"], 90)
        # 回退：prompt_tokens - reused
        row = request_row({"id": "r2", "prompt_tokens": 100, "reused": 90},
                          server_id="s", instance_id="i")
        self.assertEqual(row["prompt_new"], 10)
        # 都缺失 → None（不造默认）
        row = request_row({"id": "r3"}, server_id="s", instance_id="i")
        self.assertIsNone(row["prompt_new"])

    def test_request_row_queue_map(self):
        row = request_row({"id": "r1"}, server_id="s", instance_id="i",
                          queue_map={"r1": 0.42})
        self.assertEqual(row["queue_s"], 0.42)
        row = request_row({"id": "r2"}, server_id="s", instance_id="i",
                          queue_map={"r1": 0.42})
        self.assertIsNone(row["queue_s"])        # 未知 rid → None

    def test_request_row_field_mapping(self):
        row = request_row({"id": 7, "first_engine_token_s": 0.31,
                           "gen": 12, "hit_rate": 0.75},
                          server_id="s", instance_id="i")
        self.assertEqual(row["request_id"], "7")  # id 转字符串
        self.assertEqual(row["first_token_s"], 0.31)
        self.assertEqual(row["gen"], 12)
        self.assertEqual(row["hit_rate"], 0.75)
        self.assertIsNone(row["profile_id"])      # 由调用方填


# ---------------------------------------------------------------------------
# 2. 采集层落库管线（_persist_perf / _note_perf_queue）
# ---------------------------------------------------------------------------

class TestPerfCollectorPipeline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "perf.db")
        cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        self.cfg = cfg
        self.collector = StrataCollector(cfg, self.db, clock=FakeClock(T0))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _metrics(self, requests=None, **engine):
        return {
            "engine": {"model": "m.gguf", "max_context": 4096, **engine},
            "requests": requests or [],
        }

    def test_persist_perf_creates_profile_and_requests(self):
        m = self._metrics(requests=[
            {"id": "r1", "time": T0 - 5, "duration_s": 2.0,
             "prompt_tokens": 100, "reused": 80},
        ], kv="q8_0")
        self.collector._persist_perf(m, T0)
        configs = self.db.list_perf_configs(self.collector.server_id)
        self.assertEqual(len(configs), 1)
        self.assertEqual(json.loads(configs[0]["config_json"])["kv"], "q8_0")
        rows = self.db.get_perf_requests(self.collector.server_id, None, None, 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["request_id"], "r1")
        self.assertEqual(rows[0]["prompt_new"], 20)
        # profile_id 按 start_ts 回退映射
        self.assertEqual(rows[0]["profile_id"], configs[0]["id"])

    def test_persist_perf_same_fingerprint_no_duplicate(self):
        m = self._metrics(kv="q8_0")
        self.collector._persist_perf(m, T0)
        self.collector._persist_perf(m, T0 + 10)
        self.collector._persist_perf(m, T0 + 20)
        self.assertEqual(
            len(self.db.list_perf_configs(self.collector.server_id)), 1)

    def test_persist_perf_fingerprint_change_new_profile(self):
        self.collector._persist_perf(self._metrics(kv="q8_0"), T0)
        self.collector._persist_perf(self._metrics(kv="q4_0"), T0 + 10)
        configs = self.db.list_perf_configs(self.collector.server_id)
        self.assertEqual(len(configs), 2)
        self.assertEqual({json.loads(c["config_json"])["kv"] for c in configs},
                         {"q8_0", "q4_0"})

    def test_persist_perf_dedups_requests(self):
        req = {"id": "r1", "time": T0 - 5, "duration_s": 2.0}
        self.collector._persist_perf(self._metrics(requests=[req]), T0)
        self.collector._persist_perf(self._metrics(requests=[req]), T0 + 5)
        rows = self.db.get_perf_requests(self.collector.server_id, None, None, 10)
        self.assertEqual(len(rows), 1)

    def test_persist_perf_queue_s_from_activity(self):
        # telemetry activity：queued → admitted，queue_s = admitted - queued
        self.collector._note_perf_queue({"activity": {"events": [
            {"event": "queued", "request_id": "r1", "at": T0 - 10.0},
            {"event": "admitted", "request_id": "r1", "at": T0 - 9.2},
        ]}})
        m = self._metrics(requests=[
            {"id": "r1", "time": T0 - 10.0, "duration_s": 1.0}])
        self.collector._persist_perf(m, T0)
        rows = self.db.get_perf_requests(self.collector.server_id, None, None, 10)
        self.assertAlmostEqual(rows[0]["queue_s"], 0.8)

    def test_persist_perf_never_raises_on_garbage(self):
        # 任何垃圾输入只记日志，不抛异常（不中断采集）
        self.collector._persist_perf({"requests": ["bad", None, {}]}, T0)
        self.collector._persist_perf(None, T0)
        self.collector._persist_perf({"engine": None}, T0)

    def test_persist_perf_first_seen_backfills_earliest_request(self):
        # 配置在监控启动前已生效：first_seen 应回填到最早请求时刻，
        # 使该时刻完成的请求也能映射到档案。
        early = T0 - 3600
        m = self._metrics(requests=[
            {"id": "r1", "time": early, "duration_s": 1.0}])
        self.collector._persist_perf(m, T0)
        pid = self.db.get_perf_config_profile_at(self.collector.server_id, early)
        self.assertIsNotNone(pid)


# ---------------------------------------------------------------------------
# 2.5 1.4.1 统计聚合（compute_stats：中位数/P95/分桶/相关性/异常）
# ---------------------------------------------------------------------------

def _stat_rows():
    """3 行固定样本：decode 10/20/30，草稿 1/4+2/4+4/4，prompt 1K/5K/40K。"""
    return [
        {"decode_tok_s": 10, "drafts_offered": 4, "drafts_accepted": 1,
         "prompt_tokens": 1000, "prompt_ms": 100, "cached_tokens": 0,
         "prompt_new": 1000, "output_tokens": 50, "finish": "stop",
         "first_token_s": 0.1, "hit_rate": 0.5, "pcie_share": 0.2,
         "profile_id": None, "start_ts": T0},
        {"decode_tok_s": 20, "drafts_offered": 4, "drafts_accepted": 2,
         "prompt_tokens": 5000, "prompt_ms": 200, "cached_tokens": 100,
         "prompt_new": 4900, "output_tokens": 100, "finish": "stop",
         "first_token_s": 0.2, "hit_rate": 0.6, "pcie_share": 0.3,
         "profile_id": None, "start_ts": T0 + 1},
        {"decode_tok_s": 30, "drafts_offered": 4, "drafts_accepted": 3,
         "prompt_tokens": 40000, "prompt_ms": 400, "cached_tokens": 200,
         "prompt_new": 39800, "output_tokens": 150, "finish": "length",
         "first_token_s": 11.0, "hit_rate": 0.7, "pcie_share": 0.4,
         "profile_id": None, "start_ts": T0 + 2},
    ]


class TestComputeStats(unittest.TestCase):
    def test_empty_input(self):
        s = compute_stats([])
        self.assertEqual(s["n"], 0)
        self.assertEqual(s["profiles"], [])
        self.assertEqual(s["unassigned"]["n"], 0)  # 1.6：未归属计数契约
        self.assertEqual(s["context_buckets"], [])
        self.assertIsNone(s["decode_tok_s"]["mean"])
        for v in s["correlations"].values():
            self.assertIsNone(v["r"])
            self.assertEqual(v["n"], 0)
        self.assertEqual(s["anomalies"]["zero_output"], 0)

    def test_none_input(self):
        self.assertEqual(compute_stats(None)["n"], 0)

    def test_metric_stats_mean_median_p95(self):
        s = compute_stats(_stat_rows())
        d = s["decode_tok_s"]
        self.assertEqual(d["n"], 3)
        self.assertEqual(d["mean"], 20.0)
        self.assertEqual(d["median"], 20.0)
        # 线性插值 P95：pos=0.95*2=1.9 → 20*0.1+30*0.9=29.0
        self.assertAlmostEqual(d["p95"], 29.0, places=4)
        self.assertEqual(d["min"], 10.0)
        self.assertEqual(d["max"], 30.0)

    def test_weighted_draft_rate(self):
        # 任务书 §4：Σaccepted/Σoffered = 6/12，不是逐请求比率的平均
        s = compute_stats(_stat_rows())
        self.assertEqual(s["drafts"]["offered"], 12)
        self.assertEqual(s["drafts"]["accepted"], 6)
        self.assertAlmostEqual(s["drafts"]["rate"], 0.5, places=4)

    def test_context_buckets(self):
        s = compute_stats(_stat_rows())
        # 1.4.2：九桶（含缺失桶），标签 "下界-上界"（K=1024）
        labels = [b["label"] for b in s["context_buckets"]]
        self.assertEqual(labels, ["0-2K", "2K-8K", "32K-64K"])
        self.assertEqual(s["context_buckets"][0]["n"], 1)
        self.assertEqual(s["context_buckets"][2]["n"], 1)
        # 桶内 decode 均值透传（10 / 30）
        self.assertEqual(s["context_buckets"][0]["decode_mean"], 10.0)
        self.assertEqual(s["context_buckets"][2]["decode_mean"], 30.0)

    def test_missing_prompt_not_bucketed(self):
        rows = _stat_rows()
        for r in rows:
            r["prompt_tokens"] = None
        s = compute_stats(rows)
        self.assertEqual(s["context_buckets"], [])

    def test_correlation_perfect_and_insufficient(self):
        s = compute_stats(_stat_rows())
        c = s["correlations"]["accept_vs_decode"]
        # 接受率 0.25/0.5/0.75 与 decode 10/20/30 完全线性 → r=1
        self.assertAlmostEqual(c["r"], 1.0, places=4)
        self.assertEqual(c["n"], 3)
        # 样本 <3 → None（不硬造）
        two = compute_stats(_stat_rows()[:2])
        self.assertIsNone(two["correlations"]["accept_vs_decode"]["r"])
        # 任一侧方差为 0 → None
        flat = _stat_rows()
        for r in flat:
            r["decode_tok_s"] = 10.0
        self.assertIsNone(compute_stats(flat)["correlations"]["accept_vs_decode"]["r"])

    def test_anomalies(self):
        s = compute_stats(_stat_rows())
        an = s["anomalies"]
        self.assertEqual(an["finish_counts"], {"stop": 2, "length": 1})
        self.assertEqual(an["non_stop_finish"], 1)
        self.assertEqual(an["ttft_outliers_gt_10s"], 1)  # 11.0s > 10s
        self.assertEqual(an["zero_output"], 0)

    def test_prefill_and_reuse(self):
        s = compute_stats(_stat_rows())
        pf = s["prefill_tok_s"]
        # 1.4.2：prefill 只用 prompt_new（缓存命中 prefill 近乎零成本，
        # 混入缓存 token 会稀释速率）：1000/0.1=10000、4900/0.2=24500、
        # 39800/0.4=99500 tok/s
        self.assertEqual(pf["n"], 3)
        self.assertEqual(pf["min"], 10000.0)
        self.assertEqual(pf["max"], 99500.0)
        # 总量口径缓存复用率 = 300 / (300 + 45700)（不变）
        self.assertAlmostEqual(s["cache_reuse_rate"],
                               300 / (300 + 45700), places=4)

    def test_prefill_prompt_new_missing_falls_back_to_none(self):
        # prompt_new 缺失/<=0 → 该请求不计入 prefill（不用 prompt_tokens 伪造）
        rows = _stat_rows()
        for r in rows:
            r["prompt_new"] = None
        s = compute_stats(rows)
        self.assertEqual(s["prefill_tok_s"]["n"], 0)
        self.assertIsNone(s["prefill_tok_s"]["mean"])

    def test_profiles_grouping_and_window(self):
        rows = _stat_rows()
        rows[0]["profile_id"] = 1
        rows[1]["profile_id"] = 1
        rows[2]["profile_id"] = None
        s = compute_stats(rows)
        # 1.6 审查修复：未知配置（None）不再进入 profiles，单独计入 unassigned——
        # 已识别配置数/未归属请求数/样本数是三个独立统计
        self.assertEqual(len(s["profiles"]), 1)
        self.assertEqual(s["profiles"][0]["profile_id"], 1)
        self.assertEqual(s["unassigned"]["n"], 1)
        self.assertEqual(s["profiles"][0]["n"], 2)
        self.assertEqual(s["profiles"][0]["first_ts"], T0)
        self.assertEqual(s["profiles"][0]["last_ts"], T0 + 1)
        self.assertEqual(s["tokens"]["output"], 300)


# ---------------------------------------------------------------------------
# 3. DB 层
# ---------------------------------------------------------------------------

class TestPerfDb(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "perf.db")

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _row(self, rid="r1", pid=None, start=T0):
        return {"server_id": "127.0.0.1:9091", "instance_id": "i1",
                "request_id": rid, "profile_id": pid, "start_ts": start,
                "end_ts": start + 1, "duration_s": 1.0}

    def test_day_range_end_is_exclusive_with_milliseconds(self):
        # 1.6 审查修复：自然日左闭右开 [开始日 00:00, 次日 00:00)——
        # 结束日当天 23:59:59.500 必须包含；恰在次日 00:00:00.000 的不包含
        from datetime import datetime
        start = datetime(2025, 6, 15).timestamp()
        end_next = datetime(2025, 6, 16).timestamp()
        sid = "127.0.0.1:9091"
        self.db.record_perf_request(self._row("late", start=end_next - 0.5))
        self.db.record_perf_request(self._row("midnight", start=end_next))
        self.db.record_perf_request(self._row("nextday", start=end_next + 1))
        ids = {r["request_id"] for r in
               self.db.get_perf_requests(sid, start, end_next)}
        self.assertIn("late", ids)
        self.assertNotIn("midnight", ids)
        self.assertNotIn("nextday", ids)
        # count 与列表口径一致（同一开区间条件）
        self.assertEqual(self.db.count_perf_requests(sid, start, end_next),
                         len(ids))
        # 反向日期（start > end）→ 空集，不报错
        self.assertEqual(self.db.get_perf_requests(sid, end_next, start), [])

    def test_day_range_month_and_year_boundaries(self):
        # 跨月/跨年：边界仍是本地自然日 00:00（左闭右开），无月末/年末特例
        from datetime import datetime
        start = datetime(2025, 12, 31).timestamp()
        end_next = datetime(2026, 1, 1).timestamp()
        sid = "127.0.0.1:9091"
        self.db.record_perf_request(self._row("nye", start=end_next - 0.001))
        self.db.record_perf_request(self._row("jan1", start=end_next))
        ids = {r["request_id"] for r in
               self.db.get_perf_requests(sid, start, end_next)}
        self.assertEqual(ids, {"nye"})

    def test_record_perf_config_upsert_dedup(self):
        pid1 = self.db.record_perf_config("s1", "fp_a", {"kv": "q8_0"},
                                          "m", "1.3.1", now=T0)
        pid2 = self.db.record_perf_config("s1", "fp_a", {"kv": "q8_0"},
                                          "m", "1.3.1", now=T0 + 100)
        self.assertEqual(pid1, pid2)                      # 同指纹 → 同一行
        rows = self.db.list_perf_configs("s1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_seen"], T0 + 100)  # 只更 last_seen
        self.assertEqual(rows[0]["first_seen"], T0)       # first_seen 不动

    def test_record_perf_config_different_fingerprint(self):
        self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        self.db.record_perf_config("s1", "fp_b", {}, None, None, now=T0)
        self.assertEqual(len(self.db.list_perf_configs("s1")), 2)

    def test_record_perf_config_first_seen_clamped(self):
        # first_seen 不得晚于 now
        pid = self.db.record_perf_config("s1", "fp_a", {}, None, None,
                                         now=T0, first_seen=T0 + 999)
        rows = self.db.list_perf_configs("s1")
        self.assertLessEqual(rows[0]["first_seen"], T0)

    def test_get_perf_config_profile_at(self):
        p1 = self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        p2 = self.db.record_perf_config("s1", "fp_b", {}, None, None,
                                        now=T0 + 100)
        self.assertIsNone(self.db.get_perf_config_profile_at("s1", T0 - 1))
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0), p1)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 50), p1)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 100), p2)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 500), p2)
        self.assertIsNone(self.db.get_perf_config_profile_at("other", T0 + 1))

    def test_profile_at_event_timeline_beats_first_seen(self):
        # 1.5.1 #1：A-B-A——配置改回旧参数后归因跟事件时间线；
        # profiles 表 first_seen 只记首次出现，表达不了重新生效
        p1 = self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        p2 = self.db.record_perf_config("s1", "fp_b", {}, None, None,
                                        now=T0 + 100)
        self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0 + 200)
        self.db.record_perf_config_event("s1", T0, "fp_a", profile_id=p1,
                                         source="startup")
        self.db.record_perf_config_event("s1", T0 + 100, "fp_b", profile_id=p2)
        self.db.record_perf_config_event("s1", T0 + 200, "fp_a", profile_id=p1)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 201), p1)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 150), p2)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 50), p1)
        self.assertIsNone(self.db.get_perf_config_profile_at("s1", T0 - 1))

    def test_profile_at_same_ts_tie_break_by_id(self):
        # 同一 ts 并列：后写入的事件（id 更大）视为更晚观测
        p1 = self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        p2 = self.db.record_perf_config("s1", "fp_b", {}, None, None, now=T0)
        self.db.record_perf_config_event("s1", T0, "fp_a", profile_id=p1)
        self.db.record_perf_config_event("s1", T0, "fp_b", profile_id=p2)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0), p2)

    def test_profile_at_skips_null_profile_events(self):
        # profile_id=NULL 的事件（档案写入失败）不参与归因，回退更早证据
        p1 = self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        self.db.record_perf_config_event("s1", T0, "fp_a", profile_id=p1)
        self.db.record_perf_config_event("s1", T0 + 50, "fp_b", profile_id=None)
        self.assertEqual(self.db.get_perf_config_profile_at("s1", T0 + 60), p1)

    def test_diff_perf_request_attribution_readonly(self):
        # 1.5.1 #1：旧数据只读差异清单——changed/uncertain 标注，不重写存量
        p1 = self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        p2 = self.db.record_perf_config("s1", "fp_b", {}, None, None,
                                        now=T0 + 100)
        self.db.record_perf_config_event("s1", T0, "fp_a", profile_id=p1)
        self.db.record_perf_config_event("s1", T0 + 100, "fp_b", profile_id=p2)
        self.db.record_perf_config_event("s1", T0 + 200, "fp_a", profile_id=p1)

        def _srow(rid, pid, start):
            return {"server_id": "s1", "instance_id": "i1", "request_id": rid,
                    "profile_id": pid, "start_ts": start,
                    "end_ts": start + 1, "duration_s": 1.0}

        # r_aba 模拟旧逻辑错归的存量：改回后开始却存成 p2
        self.db.record_perf_request(_srow("r_aba", p2, T0 + 201))
        self.db.record_perf_request(_srow("r_ok", p1, T0 + 1))
        # r_unknown：早于一切事件与 first_seen → 无证据
        self.db.record_perf_request(_srow("r_unknown", None, T0 - 500))
        rows = {r["request_id"]: r
                for r in self.db.diff_perf_request_attribution("s1")}
        self.assertEqual(rows["r_aba"]["recomputed_profile_id"], p1)
        self.assertTrue(rows["r_aba"]["changed"])
        self.assertFalse(rows["r_ok"]["changed"])
        self.assertTrue(rows["r_unknown"]["uncertain"])
        self.assertFalse(rows["r_unknown"]["changed"])
        # 只读：存量 profile_id 不被差异清单改写
        stored = {r["request_id"]: r["profile_id"] for r in
                  self.db.get_perf_requests("s1", None, None, 10)}
        self.assertEqual(stored["r_aba"], p2)

    def test_update_perf_config_meta(self):
        pid = self.db.record_perf_config("s1", "fp_a", {"kv": "q8_0"},
                                         None, None, now=T0)
        self.db.update_perf_config_meta(pid, "实验 A", "基线·ctx4096")
        rows = self.db.list_perf_configs("s1")
        self.assertEqual(rows[0]["name"], "实验 A")
        self.assertEqual(rows[0]["note"], "基线·ctx4096")
        # 指纹与 config 不动
        self.assertEqual(rows[0]["fingerprint"], "fp_a")

    def test_update_perf_config_meta_partial(self):
        # 1.5.1 #2：部分更新——未提供 = 不改；显式 None = 清空；
        # 返回值 = 档案是否存在（端点据此映射 404）
        pid = self.db.record_perf_config("s1", "fp_a", {"kv": "q8_0"},
                                         None, None, now=T0)
        self.db.update_perf_config_meta(pid, "实验 A", "基线·ctx4096")
        # 只提供 name -> note 保持
        self.assertTrue(self.db.update_perf_config_meta(pid, name="新名称"))
        rows = self.db.list_perf_configs("s1")
        self.assertEqual(rows[0]["name"], "新名称")
        self.assertEqual(rows[0]["note"], "基线·ctx4096")
        # 显式 None -> 清空
        self.assertTrue(self.db.update_perf_config_meta(pid, note=None))
        rows = self.db.list_perf_configs("s1")
        self.assertEqual(rows[0]["name"], "新名称")
        self.assertIsNone(rows[0]["note"])
        # 未提供字段 -> 仅存在性检查
        self.assertTrue(self.db.update_perf_config_meta(pid))
        self.assertFalse(self.db.update_perf_config_meta(999999, name="x"))
        self.assertFalse(self.db.update_perf_config_meta(999999))

    def test_record_perf_request_dedup(self):
        self.assertTrue(self.db.record_perf_request(self._row("r1")))
        self.assertFalse(self.db.record_perf_request(self._row("r1")))  # 去重
        self.assertTrue(self.db.record_perf_request(self._row("r2")))
        # 去重键 = (server_id, instance_id, request_id)：同键即使 profile_id
        # 不同也不重复插入（首见为准）
        self.assertFalse(self.db.record_perf_request(self._row("r1", pid=7)))
        # 去重键含 instance_id
        other = self._row("r1")
        other["instance_id"] = "i2"
        self.assertTrue(self.db.record_perf_request(other))

    def test_perf_requests_window_and_profile_filter(self):
        pid_a = self.db.record_perf_config("s1", "fp_a", {}, None, None, now=T0)
        self.db.record_perf_request(self._row("r1", pid=pid_a, start=T0))
        self.db.record_perf_request(self._row("r2", pid=None, start=T0 + 10))
        sid = "127.0.0.1:9091"
        rows = self.db.get_perf_requests(sid, None, None, 10)
        self.assertEqual(len(rows), 2)
        # start_ts 倒序
        self.assertEqual(rows[0]["request_id"], "r2")
        # 窗口筛选
        rows = self.db.get_perf_requests(sid, T0 + 5, None, 10)
        self.assertEqual([r["request_id"] for r in rows], ["r2"])
        total = self.db.count_perf_requests(sid, T0 + 5, None)
        self.assertEqual(total, 1)
        # profile_id 筛选
        rows = self.db.get_perf_requests(sid, None, None, 10, 0,
                                         profile_id=pid_a)
        self.assertEqual([r["request_id"] for r in rows], ["r1"])
        self.assertEqual(self.db.count_perf_requests(sid, None, None,
                                                     profile_id=pid_a), 1)

    def test_750_requests_pagination_no_overlap(self):
        """任务书步骤四「超过 700 条请求」：750 条入库——total 精确、
        分页（250/页）遍历不重不漏、start_ts 倒序首页即最新。"""
        sid = "127.0.0.1:9091"
        for i in range(750):
            self.assertTrue(self.db.record_perf_request(
                self._row(f"r{i:04d}", start=T0 + i * 10)))
        self.assertEqual(self.db.count_perf_requests(sid, None, None), 750)
        seen: list = []
        for off in (0, 250, 500, 750):
            rows = self.db.get_perf_requests(sid, None, None, 250, off)
            seen.extend(r["request_id"] for r in rows)
        self.assertEqual(len(seen), 750)                    # 不重不漏
        self.assertEqual(len(set(seen)), 750)
        self.assertEqual(seen[0], "r0749")                  # 倒序：最新在最前
        self.assertEqual(seen[-1], "r0000")

    def _bulk_perf_rows(self, n):
        """问题1（1.6.0 发布前修复轮）：批量灌 n 条请求——output_tokens=1..n
        随 start_ts 递增（最新 = 输出最多）。绕过 record_perf_request 的
        逐行锁/重试开销，让 700/10000 量级测试保持秒级。"""
        conn = self.db._connect()
        conn.executemany(
            "INSERT OR IGNORE INTO perf_requests(server_id, instance_id,"
            " request_id, profile_id, start_ts, end_ts, duration_s,"
            " output_tokens) VALUES(?,?,?,?,?,?,?,?)",
            [("127.0.0.1:9091", "i1", f"r{i:05d}", None,
              T0 + i * 10, T0 + i * 10 + 1, 1.0, i + 1)
             for i in range(n)])
        conn.commit()

    def test_700_sorted_output_pagination_tiles(self):
        """问题1 复现：700 条输出令牌 1..700——按输出降序 200/页翻页恰好
        平铺（首行 700、末行 1、不重不漏）；(start_ts,id) 双键排序保证
        连续插入下分页确定性。"""
        self._bulk_perf_rows(700)
        sid = "127.0.0.1:9091"
        seen = []
        for off in (0, 200, 400, 600):
            rows = self.db.get_perf_requests(sid, None, None, 200, off,
                                             sort="output_tokens", order="desc")
            seen.extend(r["output_tokens"] for r in rows)
        self.assertEqual(seen, list(range(700, 0, -1)))
        # 非法排序列静默回退默认 start_ts desc（最新 = 最大 id 在最前）
        rows = self.db.get_perf_requests(sid, None, None, 3, 0,
                                         sort="bogus_col", order="desc")
        self.assertEqual([r["request_id"] for r in rows],
                         ["r00699", "r00698", "r00697"])

    def test_10000_sorted_pagination_tiles(self):
        """问题1：10000 条量级——output asc × (start_ts,id) 双口径排序
        按 1000 步长翻页平铺不重不漏（db 层不夹 limit，夹取在 API 层）。"""
        self._bulk_perf_rows(10000)
        sid = "127.0.0.1:9091"
        seen = []
        for off in range(0, 10000, 1000):
            rows = self.db.get_perf_requests(sid, None, None, 1000, off,
                                             sort="output_tokens", order="asc")
            seen.extend(r["request_id"] for r in rows)
        self.assertEqual(len(seen), 10000)
        self.assertEqual(len(set(seen)), 10000)
        self.assertEqual(seen[0], "r00000")   # output asc：输出最小在最前
        self.assertEqual(seen[-1], "r09999")

    def test_same_request_id_across_instances_identity(self):
        """RC二节：请求身份 = server_id+instance_id+request_id（DB 主键 id
        稳定）。两实例各自记录同一 request_id → 独立行（UNIQUE 复合键），
        主键 id 互不相同——前端去重/详情展开/滚动锚点不得只按 request_id
        合并（旧 dedupeById 会丢一半）。"""
        base = {"profile_id": None, "start_ts": T0, "end_ts": T0 + 1,
                "duration_s": 1.0}
        row_a = dict(base, server_id="srv-a", instance_id="inst-1",
                     request_id="shared-rid")
        row_b = dict(base, server_id="srv-b", instance_id="inst-2",
                     request_id="shared-rid")
        row_c = dict(base, server_id="srv-a", instance_id="inst-2",
                     request_id="shared-rid")
        self.assertTrue(self.db.record_perf_request(row_a))
        self.assertTrue(self.db.record_perf_request(row_b))
        self.assertTrue(self.db.record_perf_request(row_c))
        # 同实例同 rid 再记 → 去重（不产生第 4 行）
        self.assertFalse(self.db.record_perf_request(
            dict(row_a, start_ts=T0 + 5)))
        a_rows = self.db.get_perf_requests("srv-a", None, None)
        b_rows = self.db.get_perf_requests("srv-b", None, None)
        self.assertEqual(len(a_rows), 2)   # 同 server 两实例
        self.assertEqual(len(b_rows), 1)   # 单 server 筛选不含 srv-a 的行
        shared = a_rows + b_rows
        self.assertEqual(len({r["id"] for r in shared}), 3,
                         "三行独立主键 id 互不相同")
        self.assertEqual(
            len({(r["server_id"], r["instance_id"]) for r in shared}), 3)

    def test_continuous_insert_during_pagination(self):
        """RC二节：连续插入下的分页一致性——先取首页，再插 50 条更新行
        （start_ts 更大 → desc 在前），旧行后移；首页+第二页窗口并集
        覆盖全部 350 行不重不漏。客户端按主键去重后以长度重建 offset
        （不变量 offset==requests.length）。"""
        self._bulk_perf_rows(300)
        sid = "127.0.0.1:9091"
        page1 = self.db.get_perf_requests(sid, None, None, 200, 0)
        self.assertEqual(len(page1), 200)
        first_ids = {r["id"] for r in page1}
        conn = self.db._connect()
        conn.executemany(
            "INSERT OR IGNORE INTO perf_requests(server_id, instance_id,"
            " request_id, profile_id, start_ts, end_ts, duration_s,"
            " output_tokens) VALUES(?,?,?,?,?,?,?,?)",
            [("127.0.0.1:9091", "i1", f"new{i:04d}", None,
              T0 + 100000 + i, T0 + 100000 + i + 1, 1.0, 20000 + i)
             for i in range(50)])
        conn.commit()
        page1b = self.db.get_perf_requests(sid, None, None, 200, 0)
        self.assertEqual(
            len([r for r in page1b if r["id"] not in first_ids]), 50,
            "50 条新行应全部位于新首页（最新在前）")
        page2 = self.db.get_perf_requests(sid, None, None, 200, 200)
        union_ids = {r["id"] for r in page1b} | {r["id"] for r in page2}
        self.assertEqual(len(union_ids), 350,
                         "首页+第二页并集：300 旧 + 50 新，不重不漏")

    def test_prune_perf_requests(self):
        self.db.record_perf_request(self._row("old", start=T0 - 400 * 86400))
        self.db.record_perf_request(self._row("new", start=T0))
        removed = self.db.prune_perf_requests(T0 - 180 * 86400)
        self.assertEqual(removed, 1)
        rows = self.db.get_perf_requests("127.0.0.1:9091", None, None, 10)
        self.assertEqual([r["request_id"] for r in rows], ["new"])

    def test_prune_perf_config_events_and_profiles(self):
        # 1.5.0 B12：事件时间线与配置档案同请求保留口径（此前永久增长）；
        # 仍被保留请求引用的旧档案不删（避免请求详情孤名）
        sid = "127.0.0.1:9091"
        self.db.record_perf_config_event(sid, T0 - 400 * 86400, "fp-old", source="poll")
        self.db.record_perf_config_event(sid, T0, "fp-new", source="poll")
        self.assertEqual(self.db.prune_perf_config_events(T0 - 180 * 86400), 1)
        self.assertEqual(
            [e["fingerprint"] for e in self.db.get_perf_config_events(sid)], ["fp-new"])
        pid_ref = self.db.record_perf_config(sid, "fp_ref", {"k": 1}, "m", "1.0",
                                             now=T0 - 400 * 86400)
        self.db.record_perf_config(sid, "fp_free", {"k": 2}, "m", "1.0",
                                   now=T0 - 400 * 86400)
        self.db.record_perf_request(self._row("kept", pid=pid_ref, start=T0))
        removed = self.db.prune_perf_config_profiles(T0 - 180 * 86400,
                                                     T0 - 180 * 86400)
        self.assertEqual(removed, 1)  # 只删无引用的旧档案
        self.assertEqual({r["fingerprint"] for r in self.db.list_perf_configs(sid)},
                         {"fp_ref"})


# ---------------------------------------------------------------------------
# 4. API 层
# ---------------------------------------------------------------------------

class TestPerfCapability16(unittest.TestCase):
    """1.6 #7：llama.cpp 后端无请求级能力时，perf 端点 200+能力状态（不 500）。

    根因：MetricsCollector 没有 server_id 属性，旧代码直接
    `collector.server_id` → 六端点全部 AttributeError→500。现在统一走
    server._perf_source()：无身份且未显式 server= → 200+空数据+capability；
    显式 server= 仍按该身份查库（既有 Strata 历史按来源查看）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = Database(self.tmp / "perf_cap.db")
        cfg = make_config(url="http://127.0.0.1:1", poll_interval=2.0)
        cfg.llama_server.provider = "llamacpp"
        collector, _gpu = build_collector(cfg, self.db, provider="llamacpp")
        self.assertFalse(hasattr(collector, "server_id"),
                         "MetricsCollector 不应有 server_id（能力判断前提）")
        # 即时"不可达"mock：lifespan 采集轮不做真实网络等待
        async def _no_parsed():
            return None
        async def _no_slots():
            return []
        collector._fetch_parsed = _no_parsed
        collector._fetch_slots = _no_slots
        self.collector = collector
        self._clients = []

    def tearDown(self):
        for c in self._clients:
            try:
                c.__exit__(None, None, None)
            except Exception:
                pass
        try:
            self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def _client(self, host="127.0.0.1"):
        app = build_app(
            self.db, self.collector,
            loaded=make_loaded(make_config(), self.tmp),
        )
        client = TestClient(_with_client(app, host),
                            raise_server_exceptions=False)
        client.__enter__()
        self._clients.append(client)
        return client

    def test_perf_endpoints_no_500_and_capability_status(self):
        client = self._client()
        for name in ("configs", "requests", "requests.csv", "stats",
                     "config-events", "config-diff"):
            with self.subTest(endpoint=name):
                resp = client.get("/api/perf/" + name)
                self.assertLess(resp.status_code, 500,
                                f"/api/perf/{name} 在无能力时不得 500")
        body = client.get("/api/perf/configs").json()
        self.assertEqual(body["server_id"], None)
        self.assertEqual(body["configs"], [])
        self.assertFalse(body["capability"]["request_level"])
        self.assertTrue(body["capability"]["reason"],
                        "无能力必须带清楚的原因文案")
        reqs = client.get("/api/perf/requests").json()
        self.assertEqual(reqs["requests"], [])
        self.assertEqual(reqs["total"], 0)
        csv = client.get("/api/perf/requests.csv")
        self.assertEqual(csv.status_code, 200)
        self.assertIn("text/csv", csv.headers.get("content-type", ""))
        self.assertEqual(client.get("/api/perf/config-events").json()["events"], [])
        diff = client.get("/api/perf/config-diff").json()
        self.assertEqual(diff["diff"], [])
        self.assertEqual(diff["count"], 0)
        stats = client.get("/api/perf/stats").json()
        self.assertIsNone(stats["baseline"])
        self.assertFalse(stats["truncated"])

    def test_explicit_server_param_queries_db(self):
        # 既有 Strata 历史可按来源查看：collector 无 server_id 时，
        # 显式 server= 仍按该身份查库（不与当前后端混算）
        client = self._client()
        sid = "127.0.0.1:9091"

        def _seed():
            pid = self.db.record_perf_config(
                sid, "fp_a", {"kv": "q8_0", "spec": 8}, "m.gguf", "1.3.1",
                now=T0)
            self.db.record_perf_request({
                "server_id": sid, "instance_id": "i1", "request_id": "r1",
                "profile_id": pid, "start_ts": T0, "end_ts": T0 + 1,
                "duration_s": 1.0, "prompt_tokens": 100, "prompt_new": 20,
                "decode_tok_s": 120.5})

        client.portal.call(_seed)
        body = client.get("/api/perf/configs", params={"server": sid}).json()
        self.assertEqual(body["server_id"], sid)
        self.assertEqual(len(body["configs"]), 1)
        reqs = client.get("/api/perf/requests", params={"server": sid}).json()
        self.assertEqual(reqs["total"], 1)
        events = client.get("/api/perf/config-events",
                            params={"server": sid}).json()
        self.assertEqual(len(events["events"]), 0)  # 只建了档案，没有事件


class TestPerfApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = Database(self.tmp / "perf_api.db")
        # perf 端点用 collector.server_id（StrataCollector 才有）——
        # 性能追踪本就是 Strata 能力，与线上一致用 StrataCollector。
        # url 指向不可达端口：lifespan 的采集轮必然失败（不产生真实档案），
        # server_id 仍稳定可断言；也避免撞上开发机上真实在跑的 Strata。
        cfg = make_config(url="http://127.0.0.1:1", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        self.collector = StrataCollector(cfg, self.db, clock=FakeClock(T0))

        # 即时"不可达"mock：lifespan 采集轮不做真实网络等待（端口 1 虽快速
        # 拒绝，但每轮仍有多端点串行；mock 后整个套件快一个数量级）。
        async def _no_fetch_text(path, limit, headers=None, timeout=None,
                                 endpoint=None):
            if endpoint:
                self.collector._record_endpoint(endpoint, T0, 0.0, "unreachable")
            return None, False, "unreachable"

        async def _no_fetch_json(path, limit, timeout=None, endpoint=None):
            return None, False, "unreachable"

        self.collector._fetch_text = _no_fetch_text
        self.collector._fetch_json = _no_fetch_json
        self._clients = []

    def tearDown(self):
        for c in self._clients:
            try:
                c.__exit__(None, None, None)
            except Exception:
                pass
        try:
            self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def _client(self, host="127.0.0.1"):
        app = build_app(
            self.db, self.collector,
            loaded=make_loaded(make_config(), self.tmp),
        )
        client = TestClient(_with_client(app, host),
                            raise_server_exceptions=False)
        client.__enter__()
        self._clients.append(client)
        return client

    def _seed(self):
        """在**调用线程**建档案+请求（必须在 portal 线程跑，见下）。"""
        sid = self.collector.server_id
        pid = self.db.record_perf_config(
            sid, "fp_a", {"kv": "q8_0", "spec": 8}, "m.gguf", "1.3.1", now=T0)
        self.db.record_perf_request({
            "server_id": sid, "instance_id": "i1", "request_id": "r1",
            "profile_id": pid, "start_ts": T0, "end_ts": T0 + 1,
            "duration_s": 1.0, "prompt_tokens": 100, "prompt_new": 20,
            "decode_tok_s": 120.5})
        return pid

    def test_perf_configs_returns_parsed_config(self):
        # 回归：server.py 曾缺 import json → config 永远 {} 被 except 吞掉。
        # 全部 DB 访问走 TestClient portal 线程（test_fake_servers_integration
        # 同模式）：sqlite 连接默认 check_same_thread=True，主线程建的连接
        # 在 portal 线程用会 ProgrammingError。
        client = self._client()
        pid = client.portal.call(self._seed)
        resp = client.get("/api/perf/configs")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["server_id"], self.collector.server_id)
        self.assertEqual(len(body["configs"]), 1)
        cfg = body["configs"][0]["config"]
        self.assertEqual(cfg, {"kv": "q8_0", "spec": 8})  # 已解析，非 {}
        self.assertEqual(body["configs"][0]["id"], pid)

    def test_perf_config_meta_local(self):
        client = self._client()
        pid = client.portal.call(self._seed)
        resp = client.put(f"/api/perf/configs/{pid}/meta",
                          json={"name": "实验 A", "note": "基线·ctx4096"})
        self.assertEqual(resp.status_code, 200)
        rows = client.portal.call(
            self.db.list_perf_configs, self.collector.server_id)
        self.assertEqual(rows[0]["name"], "实验 A")
        self.assertEqual(rows[0]["note"], "基线·ctx4096")

    def test_perf_config_meta_remote_forbidden(self):
        client = self._client(host="192.168.1.50")
        resp = client.put("/api/perf/configs/1/meta", json={"name": "x"})
        self.assertEqual(resp.status_code, 403)

    def test_perf_config_meta_invalid_body(self):
        client = self._client()
        self.assertEqual(
            client.put("/api/perf/configs/1/meta",
                       json={"name": 123}).status_code, 400)
        self.assertEqual(
            client.put("/api/perf/configs/1/meta",
                       json={"note": []}).status_code, 400)

    def test_perf_requests_filter_and_validation(self):
        client = self._client()
        pid = client.portal.call(self._seed)
        resp = client.get("/api/perf/requests")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(len(body["requests"]), 1)
        # profile_id 筛选
        body = client.get("/api/perf/requests",
                          params={"profile_id": str(pid)}).json()
        self.assertEqual(body["total"], 1)
        # 无效 profile_id → 422
        resp = client.get("/api/perf/requests",
                          params={"profile_id": "abc"})
        self.assertEqual(resp.status_code, 422)
        # limit 夹取
        body = client.get("/api/perf/requests",
                          params={"limit": 999999}).json()
        self.assertEqual(body["limit"], 5000)
        body = client.get("/api/perf/requests",
                          params={"limit": "0"}).json()
        self.assertEqual(body["limit"], 1)

    def test_perf_requests_sort(self):
        # 1.6 阶段二：服务端排序——作用于完整筛选集（非仅已加载页）；
        # 白名单外列/方向静默回退 start_ts desc（不 422，前端可重放）
        client = self._client()

        def _seed():
            sid = self.collector.server_id
            pid = self.db.record_perf_config(
                sid, "fp_sort", {"kv": "q8_0"}, "m.gguf", "1.3.1", now=T0)
            # 3 条请求：output 30/10/20、decode 90/110/100、start_ts 升序
            for i, (out, dec) in enumerate([(30, 90.0), (10, 110.0),
                                            (20, 100.0)]):
                self.db.record_perf_request({
                    "server_id": sid, "instance_id": "i1",
                    "request_id": f"sort{i}", "profile_id": pid,
                    "start_ts": T0 + i, "end_ts": T0 + i + 1,
                    "duration_s": 1.0, "prompt_tokens": 100,
                    "prompt_new": 50, "cached_tokens": 50,
                    "output_tokens": out, "decode_tok_s": dec,
                    "drafts_offered": 0, "drafts_accepted": 0,
                    "finish": "stop", "first_token_s": 0.1})
            return pid

        client.portal.call(_seed)
        # 默认 start_ts desc -> sort2, sort1, sort0
        body = client.get("/api/perf/requests").json()
        self.assertEqual([r["request_id"] for r in body["requests"]],
                         ["sort2", "sort1", "sort0"])
        # output_tokens asc -> 10/20/30（完整筛选集排序，非页内）
        body = client.get("/api/perf/requests",
                          params={"sort": "output_tokens",
                                  "order": "asc"}).json()
        self.assertEqual([r["output_tokens"] for r in body["requests"]],
                         [10, 20, 30])
        # decode_tok_s 默认方向 desc -> 110/100/90
        body = client.get("/api/perf/requests",
                          params={"sort": "decode_tok_s"}).json()
        self.assertEqual([r["decode_tok_s"] for r in body["requests"]],
                         [110.0, 100.0, 90.0])
        # 白名单外列 + 非法方向 -> 静默回退 start_ts desc
        body = client.get("/api/perf/requests",
                          params={"sort": "evil; DROP TABLE perf_requests",
                                  "order": "ascending"}).json()
        self.assertEqual([r["request_id"] for r in body["requests"]],
                         ["sort2", "sort1", "sort0"])

    def test_perf_requests_csv_export(self):
        # 1.4.0 §5：CSV 导出（UTF-8 BOM、attachment、含全部匹配行）
        client = self._client()
        pid = client.portal.call(self._seed)
        # 档案改名后导出应带 profile_name 列
        client.put(f"/api/perf/configs/{pid}/meta", json={"name": "实验 A"})
        resp = client.get("/api/perf/requests.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["content-type"])
        self.assertIn("attachment", resp.headers["content-disposition"])
        self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
        text = resp.content.decode("utf-8-sig")
        lines = [ln for ln in text.splitlines() if ln]
        self.assertIn("start_time", lines[0])
        self.assertIn("profile_name", lines[0])
        self.assertEqual(len(lines), 2)  # 表头 + 1 行数据
        self.assertIn("实验 A", lines[1])
        self.assertIn("r1", lines[1])
        # profile_id 筛选：命中 / 未命中
        body = client.get("/api/perf/requests.csv",
                          params={"profile_id": str(pid)}).text
        self.assertEqual(len([ln for ln in body.splitlines() if ln]), 2)
        body = client.get("/api/perf/requests.csv",
                          params={"profile_id": "999"}).text
        self.assertEqual(len([ln for ln in body.splitlines() if ln]), 1)  # 仅表头
        # 无效 profile_id → 422
        self.assertEqual(
            client.get("/api/perf/requests.csv",
                       params={"profile_id": "abc"}).status_code, 422)

    def _seed_stats(self):
        """两个具名档案 + 3 条请求（A×2、B×1），供 /api/perf/stats 断言。"""
        sid = self.collector.server_id
        pid_a = self.db.record_perf_config(
            sid, "fp_a", {"kv": "q8_0"}, "m.gguf", "1.3.1", now=T0)
        pid_b = self.db.record_perf_config(
            sid, "fp_b", {"kv": "f16"}, "m2.gguf", "1.3.1", now=T0)
        self.db.update_perf_config_meta(pid_a, "实验 A", None)
        self.db.update_perf_config_meta(pid_b, "实验 B", None)
        for i, (pid, dec) in enumerate([(pid_a, 100.0), (pid_a, 120.0),
                                        (pid_b, 80.0)]):
            self.db.record_perf_request({
                "server_id": sid, "instance_id": "i1", "request_id": f"s{i}",
                "profile_id": pid, "start_ts": T0 + i, "end_ts": T0 + i + 1,
                "duration_s": 1.0, "prompt_tokens": 100, "prompt_new": 50,
                "cached_tokens": 50, "output_tokens": 10,
                "decode_tok_s": dec, "drafts_offered": 5,
                "drafts_accepted": 2, "finish": "stop", "first_token_s": 0.1})
        return pid_a, pid_b

    def test_perf_stats_aggregation(self):
        # 1.4.1 §4：服务端全量聚合（样本数/中位数/加权接受率/分组+档案名）
        client = self._client()
        pid_a, _pid_b = client.portal.call(self._seed_stats)
        resp = client.get("/api/perf/stats")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["truncated"])
        st = body["stats"]
        self.assertEqual(st["n"], 3)
        self.assertEqual(st["tokens"]["output"], 30)
        # 缓存复用率（总量口径）= 150/(150+150)
        self.assertAlmostEqual(st["cache_reuse_rate"], 0.5, places=4)
        # 加权接受率 = 6/15 = 0.4
        self.assertAlmostEqual(st["drafts"]["rate"], 0.4, places=4)
        d = st["decode_tok_s"]
        self.assertEqual(d["n"], 3)
        self.assertEqual(d["mean"], 100.0)
        self.assertEqual(d["median"], 100.0)
        # 档案分组：2 组，名称已 join
        names = {p["profile_id"]: p["name"] for p in st["profiles"]}
        self.assertEqual(names, {pid_a: "实验 A", _pid_b: "实验 B"})
        # 相关性：3 点但 decode/接受率方差为 0 → None（不硬造）
        self.assertIsNone(st["correlations"]["accept_vs_decode"]["r"])

    def test_perf_stats_filters(self):
        client = self._client()
        pid_a, _pid_b = client.portal.call(self._seed_stats)
        # 档案筛选
        body = client.get("/api/perf/stats",
                          params={"profile_id": str(pid_a)}).json()
        self.assertEqual(body["stats"]["n"], 2)
        # 窗口筛选
        body = client.get("/api/perf/stats",
                          params={"start": T0 + 1}).json()
        self.assertEqual(body["stats"]["n"], 2)
        # 无效 profile_id → 422
        resp = client.get("/api/perf/stats", params={"profile_id": "abc"})
        self.assertEqual(resp.status_code, 422)

    def test_perf_stats_empty(self):
        client = self._client()
        body = client.get("/api/perf/stats").json()
        st = body["stats"]
        self.assertEqual(st["n"], 0)
        self.assertEqual(st["profiles"], [])
        self.assertEqual(st["unassigned"]["n"], 0)


# ---------------------------------------------------------------------------
# 5. 1.4.2：九桶 / 草稿覆盖率 / 小上下文 TTFT / 时间线事件 / 新筛选 / 基线
# ---------------------------------------------------------------------------

def _stat_row(prompt_tokens=None, decode_tok_s=None, offered=None,
              accepted=None, first_token_s=None, finish="stop",
              profile_id=None, start_ts=T0, **extra):
    r = {"prompt_tokens": prompt_tokens, "decode_tok_s": decode_tok_s,
         "drafts_offered": offered, "drafts_accepted": accepted,
         "first_token_s": first_token_s, "finish": finish,
         "profile_id": profile_id, "start_ts": start_ts}
    r.update(extra)
    return r


class TestStats142(unittest.TestCase):
    def test_context_bucket_boundaries_and_nine_buckets(self):
        # 桶界（下界含、上界不含）：0→0-2K；2048/2049→2K-8K；16384→8K-32K；
        # 32768→32K-64K；65536→64K-128K；131072→128K-256K；262144→256K-512K；
        # 524288→512K-1M；1048576→1M+（九桶全出现）
        pts = [0, 2048, 2049, 16384, 32768, 65536, 131072, 262144, 524288,
               1048576]
        rows = [_stat_row(prompt_tokens=p, decode_tok_s=10.0) for p in pts]
        s = compute_stats(rows)
        labels = [b["label"] for b in s["context_buckets"]]
        self.assertEqual(labels, ["0-2K", "2K-8K", "8K-32K", "32K-64K",
                                  "64K-128K", "128K-256K", "256K-512K",
                                  "512K-1M", "1M+"])
        by_label = {b["label"]: b for b in s["context_buckets"]}
        self.assertEqual(by_label["0-2K"]["n"], 1)
        self.assertEqual(by_label["2K-8K"]["n"], 2)   # 2048 与 2049

    def test_none_prompt_not_bucketed(self):
        s = compute_stats([_stat_row(prompt_tokens=None, decode_tok_s=5.0)])
        self.assertEqual(s["context_buckets"], [])

    def test_draft_coverage_excludes_invalid_rows(self):
        # 有效：4/4、2/4；越界（a>o、a<0）计入 invalid_rows；
        # 任一侧缺失 / offered<=0（非 MTP）整行跳过（不计分子分母，也不算 invalid）
        rows = [
            _stat_row(offered=4, accepted=4),
            _stat_row(offered=4, accepted=2),
            _stat_row(offered=0, accepted=0),      # 非 MTP → 跳过
            _stat_row(offered=2, accepted=5),      # a>o → invalid
            _stat_row(offered=4, accepted=-1),     # a<0 → invalid
            _stat_row(offered=4, accepted=None),   # 缺失 → 跳过
        ]
        s = compute_stats(rows)
        d = s["drafts"]
        self.assertEqual(d["offered"], 8)          # 4+4，仅有效行
        self.assertEqual(d["accepted"], 6)
        self.assertAlmostEqual(d["rate"], 0.75, places=4)
        self.assertEqual(d["valid_rows"], 2)
        self.assertEqual(d["invalid_rows"], 2)
        self.assertAlmostEqual(d["coverage"], round(2 / 6, 4), places=4)

    def test_ttft_small_ctx_anomaly(self):
        rows = [
            _stat_row(first_token_s=15.0, prompt_tokens=1000),    # 小上下文异常
            _stat_row(first_token_s=15.0, prompt_tokens=40000),   # 大上下文，只计总异常
            _stat_row(first_token_s=0.5, prompt_tokens=1000),
        ]
        an = compute_stats(rows)["anomalies"]
        self.assertEqual(an["ttft_outliers_gt_10s"], 2)
        self.assertEqual(an["ttft_outliers_small_ctx"], 1)

    def test_fp_numeric_string_normalization(self):
        # 数值字符串 "8" 与 8 同指纹；"0.10" 与 0.1 同指纹（§3-4 实测痛点）
        self.assertEqual(config_fingerprint({"spec": "8"}),
                         config_fingerprint({"spec": 8}))
        self.assertEqual(config_fingerprint({"pcie_frac": "0.10"}),
                         config_fingerprint({"pcie_frac": 0.1}))
        self.assertEqual(config_fingerprint({"context": "4096.0"}),
                         config_fingerprint({"context": 4096}))
        # NaN 不造值：float nan 与 "nan" 字符串都退化为 "nan"（同指纹，
        # 但绝不当 0 或正常值处理）
        self.assertEqual(config_fingerprint({"kv": "nan"}),
                         config_fingerprint({"kv": float("nan")}))
        # 真变更 → 指纹不同
        self.assertNotEqual(config_fingerprint({"kv": "q8_0"}),
                            config_fingerprint({"kv": "q4_0"}))

    def test_extract_config_numeric_strings_and_gpu_fallback(self):
        # spec 字符串归一化为数值（_norm_spec）
        cfg = extract_config({"engine": {"spec": "8", "kv": "q8_0"}})
        self.assertEqual(cfg["spec"], 8)
        # 单卡回退：hardware_static.gpu_name + gpu_count<=1 → devices=[name]
        p2 = {"engine": {}, "hardware_static": {"gpu_count": 1,
                                                "gpu_name": "RTX 4090"}}
        self.assertEqual(extract_config(p2)["devices"], ["RTX 4090"])
        # 多卡且无枚举 → devices=None（不猜）
        p3 = {"engine": {}, "hardware_static": {"gpu_count": 2}}
        self.assertIsNone(extract_config(p3)["devices"])
        # RAM 回退链：hardware.ram_total 优先于 hardware.mem_total
        p4 = {"engine": {}, "hardware": {"ram_total": 64, "mem_total": 32}}
        self.assertEqual(extract_config(p4)["ram_total"], 64)


class TestPerfDb142(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "perf142.db")

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _row(self, rid="r1", **extra):
        r = {"server_id": "s1", "instance_id": "i1", "request_id": rid,
             "profile_id": None, "start_ts": T0, "end_ts": T0 + 1,
             "duration_s": 1.0}
        r.update(extra)
        return r

    def test_reasoning_columns_roundtrip(self):
        self.db.record_perf_request(self._row(
            "r1", reasoning_recoveries=2, reasoning_repeat_coverage=0.5))
        row = self.db.get_perf_requests("s1", None, None, 10)[0]
        self.assertEqual(row["reasoning_recoveries"], 2)
        self.assertAlmostEqual(row["reasoning_repeat_coverage"], 0.5)

    def test_new_filters_finish_instance_reuse(self):
        self.db.record_perf_request(self._row(
            "r1", finish="stop", instance_id="i1", cached_tokens=0))
        self.db.record_perf_request(self._row(
            "r2", start_ts=T0 + 1, finish="length", instance_id="i2",
            cached_tokens=100))
        self.db.record_perf_request(self._row(
            "r3", start_ts=T0 + 2, finish=None, instance_id="i1",
            cached_tokens=None))
        sid = "s1"
        # finish 精确匹配
        self.assertEqual(
            [r["request_id"] for r in
             self.db.get_perf_requests(sid, None, None, 10, finish="stop")],
            ["r1"])
        # instance_id
        self.assertEqual(
            sorted(r["request_id"] for r in
                   self.db.get_perf_requests(sid, None, None, 10,
                                             instance_id="i1")),
            ["r1", "r3"])
        # reuse：fresh = cached NULL 或 0；reused = cached > 0
        self.assertEqual(
            sorted(r["request_id"] for r in
                   self.db.get_perf_requests(sid, None, None, 10,
                                             reuse="fresh")),
            ["r1", "r3"])
        self.assertEqual(
            [r["request_id"] for r in
             self.db.get_perf_requests(sid, None, None, 10, reuse="reused")],
            ["r2"])
        # 非法 reuse 值 → 不加过滤（不报错）
        self.assertEqual(
            len(self.db.get_perf_requests(sid, None, None, 10,
                                          reuse="bogus")), 3)
        self.assertEqual(self.db.count_perf_requests(
            sid, None, None, finish="stop"), 1)

    def test_config_events_and_last_fingerprint(self):
        self.db.record_perf_config_event("s1", T0, "fp_a",
                                         source="startup")
        self.db.record_perf_config_event(
            "s1", T0 + 10, "fp_b", profile_id=7, source="poll",
            request_count=5)
        events = self.db.get_perf_config_events("s1")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["fingerprint"], "fp_b")   # ts 倒序
        self.assertEqual(events[0]["profile_id"], 7)
        self.assertEqual(events[0]["request_count"], 5)
        self.assertEqual(events[1]["source"], "startup")
        self.assertEqual(self.db.get_last_perf_config_fingerprint("s1"),
                         "fp_b")
        self.assertEqual(len(self.db.get_perf_config_events("s1", limit=1)), 1)
        self.assertEqual(self.db.get_perf_config_events("other"), [])
        self.assertIsNone(self.db.get_last_perf_config_fingerprint("other"))


class TestPerfPipeline142(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "perf_pipe.db")
        cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        self.collector = StrataCollector(cfg, self.db, clock=FakeClock(T0))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _metrics(self, requests=None, **engine):
        return {"engine": {"model": "m.gguf", "max_context": 4096, **engine},
                "requests": requests or []}

    def test_timeline_events_on_fp_change(self):
        # 首见 source=startup；指纹变化 source=poll（ts 倒序读出）
        self.collector._persist_perf(self._metrics(kv="q8_0"), T0)
        self.collector._persist_perf(self._metrics(kv="q4_0"), T0 + 10)
        events = self.db.get_perf_config_events(self.collector.server_id)
        self.assertEqual(len(events), 2)
        self.assertEqual([e["source"] for e in events], ["poll", "startup"])
        # 同指纹重复轮不再记事件
        self.collector._persist_perf(self._metrics(kv="q4_0"), T0 + 20)
        self.assertEqual(
            len(self.db.get_perf_config_events(self.collector.server_id)), 2)

    def test_backfill_attributes_by_request_start_ts(self):
        # 配置 A 在 T0 生效（first_seen=T0）；补采包含配置生效前的旧请求
        # （profile_id 应为 None——不落到当前配置）与生效后的新请求（A）。
        self.collector._persist_perf(self._metrics(kv="q8_0"), T0)
        pid_a = self.db.get_perf_config_profile_at(
            self.collector.server_id, T0)
        payload = {
            "engine": {"model": "m.gguf", "max_context": 4096, "kv": "q8_0"},
            "requests": [
                {"id": "r_old", "time": T0 - 100, "duration_s": 1.0},
                {"id": "r_new", "time": T0 + 5, "duration_s": 1.0},
            ],
        }

        async def fake_fetch(path, limit, timeout=None, endpoint=None):
            return payload, True, None

        self.collector._fetch_json = fake_fetch
        inserted = asyncio.run(self.collector._backfill_perf_requests("test"))
        self.assertEqual(inserted, 2)
        rows = {r["request_id"]: r for r in
                self.db.get_perf_requests(self.collector.server_id,
                                          None, None, 10)}
        self.assertIsNone(rows["r_old"]["profile_id"])   # 配置未知，不伪造
        self.assertEqual(rows["r_new"]["profile_id"], pid_a)
        # 同配置补采不重复事件（指纹与最近事件相同）
        self.assertEqual(
            len(self.db.get_perf_config_events(self.collector.server_id)), 1)
        # 幂等：再跑一次不新增行
        inserted2 = asyncio.run(self.collector._backfill_perf_requests("test"))
        self.assertEqual(inserted2, 0)

    def test_return_to_profile_attributes_by_events(self):
        # 1.5.1 #1 管线级（复刻 checks test_return_to_profile）：
        # spec 2→4→2，请求归属应与事件时间线一致 [1,2,1]，
        # 不再按 first_seen 落到中间档案
        T = T0
        for i, kv in enumerate(["q8_0", "q4_0", "q8_0"]):
            at = T + 100 * i
            self.collector._persist_perf(self._metrics(kv=kv), at)
            self.collector._persist_perf(
                self._metrics(requests=[{"id": f"r{i}", "time": at + 1,
                                         "duration_s": 1.0}], kv=kv), at + 5)
        events = self.db.get_perf_config_events(self.collector.server_id)
        pids = [e["profile_id"] for e in reversed(events)]
        got = [r["profile_id"] for r in reversed(
            self.db.get_perf_requests(self.collector.server_id, None, None, 10))]
        self.assertEqual(len(pids), 3)
        self.assertEqual(pids[0], pids[2])       # A→…→A 回到同一档案
        self.assertNotEqual(pids[0], pids[1])
        self.assertEqual(got, pids)              # 请求归属 = 事件时间线

    def test_backfill_new_fingerprint_upserts_profile(self):
        # 1.5.1 #1：补采观测到轮询错过的新指纹——先 upsert 档案再记事件，
        # 事件 profile_id 指向新指纹自己的档案而非最近旧档案
        self.collector._persist_perf(self._metrics(kv="q8_0"), T0)
        pid_a = self.db.get_perf_config_profile_at(self.collector.server_id, T0)
        payload = {
            "engine": {"model": "m.gguf", "max_context": 4096, "kv": "q4_0"},
            "requests": [{"id": "r_new", "time": T0 + 5, "duration_s": 1.0}],
        }

        async def fake_fetch(path, limit, timeout=None, endpoint=None):
            return payload, True, None

        self.collector._fetch_json = fake_fetch
        inserted = asyncio.run(self.collector._backfill_perf_requests("test"))
        self.assertEqual(inserted, 1)
        events = self.db.get_perf_config_events(self.collector.server_id)
        self.assertEqual(len(events), 2)         # startup + backfill 观测
        bf = next(e for e in events if e["source"] == "test")
        profiles = {p["fingerprint"]: p for p in
                    self.db.list_perf_configs(self.collector.server_id)}
        self.assertEqual(len(profiles), 2)       # 新指纹有自己的档案
        pid_b = next(p["id"] for fp, p in profiles.items() if p["id"] != pid_a)
        self.assertEqual(bf["profile_id"], pid_b)
        # backfill 事件之后的请求归到新档案（同 ts 并列按 id DESC 决胜）
        self.assertEqual(
            self.db.get_perf_config_profile_at(self.collector.server_id,
                                               T0 + 100000),
            pid_b)


class TestPerfApi142(unittest.TestCase):
    """1.4.2 API：stats 同窗基线 / 新筛选透传 / config-events 端点。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = Database(self.tmp / "perf_api142.db")
        cfg = make_config(url="http://127.0.0.1:1", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        self.collector = StrataCollector(cfg, self.db, clock=FakeClock(T0))

        async def _no_fetch_json(path, limit, timeout=None, endpoint=None):
            return None, False, "unreachable"

        self.collector._fetch_json = _no_fetch_json
        self._clients = []

    def tearDown(self):
        for c in self._clients:
            try:
                c.__exit__(None, None, None)
            except Exception:
                pass
        self.db.close()
        self._tmp.cleanup()

    def _client(self, host="127.0.0.1"):
        from server import build_app
        app = build_app(
            self.db, self.collector,
            loaded=make_loaded(make_config(), self.tmp),
        )
        client = TestClient(_with_client(app, host),
                            raise_server_exceptions=False)
        client.__enter__()
        self._clients.append(client)
        return client

    def _seed(self):
        """档案 A×2（fresh/length 各一）+ 档案 B×1；instance_id 区分。"""
        sid = self.collector.server_id
        pid_a = self.db.record_perf_config(
            sid, "fp_a", {"kv": "q8_0"}, "m.gguf", "1.3.1", now=T0)
        pid_b = self.db.record_perf_config(
            sid, "fp_b", {"kv": "f16"}, "m2.gguf", "1.3.1", now=T0)
        for i, (pid, fin, inst, cached) in enumerate([
                (pid_a, "stop", "i1", 0),
                (pid_a, "length", "i2", 100),
                (pid_b, "stop", "i1", None)]):
            self.db.record_perf_request({
                "server_id": sid, "instance_id": inst, "request_id": f"s{i}",
                "profile_id": pid, "start_ts": T0 + i, "end_ts": T0 + i + 1,
                "duration_s": 1.0, "prompt_tokens": 100, "prompt_new": 50,
                "cached_tokens": cached, "finish": fin})
        return pid_a, pid_b

    def test_stats_baseline_same_window(self):
        client = self._client()
        pid_a, _pid_b = client.portal.call(self._seed)
        # 选档案 A：stats 只含 A 的 2 条；baseline = 同窗全部 3 条
        body = client.get("/api/perf/stats",
                          params={"profile_id": str(pid_a)}).json()
        self.assertEqual(body["stats"]["n"], 2)
        self.assertIsNotNone(body["baseline"])
        self.assertEqual(body["baseline"]["n"], 3)
        # 未选档案：无基线（自己比自己没有意义）
        body2 = client.get("/api/perf/stats").json()
        self.assertIsNone(body2["baseline"])

    def test_stats_new_filters_passthrough(self):
        client = self._client()
        pid_a, _pid_b = client.portal.call(self._seed)
        body = client.get("/api/perf/stats",
                          params={"profile_id": str(pid_a),
                                  "reuse": "reused"}).json()
        self.assertEqual(body["stats"]["n"], 1)
        # baseline 同样应用 reuse 筛选（同窗同筛选、不限档案）
        self.assertEqual(body["baseline"]["n"], 1)
        body = client.get("/api/perf/stats",
                          params={"finish": "length"}).json()
        self.assertEqual(body["stats"]["n"], 1)

    def test_requests_new_filters_api(self):
        client = self._client()
        client.portal.call(self._seed)
        body = client.get("/api/perf/requests",
                          params={"reuse": "fresh"}).json()
        self.assertEqual(body["total"], 2)     # cached 0 / None
        body = client.get("/api/perf/requests",
                          params={"instance_id": "i2"}).json()
        self.assertEqual(body["total"], 1)
        body = client.get("/api/perf/requests",
                          params={"finish": "length"}).json()
        self.assertEqual(body["total"], 1)

    def test_config_events_endpoint(self):
        client = self._client()
        client.portal.call(
            lambda: self.db.record_perf_config_event(
                self.collector.server_id, T0, "fp_a", source="startup"))
        body = client.get("/api/perf/config-events").json()
        self.assertEqual(body["server_id"], self.collector.server_id)
        self.assertEqual(len(body["events"]), 1)
        self.assertEqual(body["events"][0]["source"], "startup")
        # limit 夹取
        body = client.get("/api/perf/config-events",
                          params={"limit": 99999}).json()
        self.assertEqual(len(body["events"]), 1)

    def test_config_diff_endpoint(self):
        # 1.5.1 #1：旧数据只读差异清单端点
        client = self._client()
        sid = self.collector.server_id
        pid_a, pid_b = client.portal.call(self._seed)

        def _seed_events():
            self.db.record_perf_config_event(
                sid, T0 - 10, "fp_a", profile_id=pid_a)
            self.db.record_perf_config_event(
                sid, T0 + 2, "fp_b", profile_id=pid_b)

        client.portal.call(_seed_events)
        # _seed 的 s0@T0/s1@T0+1 归 pid_a、s2@T0+2 归 pid_b——与事件重算一致
        body = client.get("/api/perf/config-diff").json()
        self.assertEqual(body["server_id"], sid)
        self.assertEqual(body["count"], 3)
        self.assertEqual(body["changed"], 0)
        # 模拟旧逻辑错归的存量：s2 存成 pid_a → changed=1，存量不被改写
        # （UPDATE 包进 portal.call：_connect 的连接建在 portal 线程，
        #  测试线程直接用会触发 sqlite 线程检查）
        def _dirty():
            conn = self.db._connect()
            with conn:
                conn.execute(
                    "UPDATE perf_requests SET profile_id = ? "
                    "WHERE request_id = 's2'", (pid_a,))

        client.portal.call(_dirty)
        body = client.get("/api/perf/config-diff").json()
        self.assertEqual(body["changed"], 1)
        row = next(r for r in body["diff"] if r["request_id"] == "s2")
        self.assertEqual(row["stored_profile_id"], pid_a)
        self.assertEqual(row["recomputed_profile_id"], pid_b)
        self.assertTrue(row["changed"])
        self.assertFalse(row["uncertain"])

    def _meta_pid(self, client) -> int:
        return client.portal.call(lambda: self.db.record_perf_config(
            self.collector.server_id, "fp_meta", {}, None, None))

    def _meta_entry(self, client, pid: int) -> tuple:
        items = client.get("/api/perf/configs").json()["configs"]
        entry = next(v for v in items if v["id"] == pid)
        return entry["name"], entry["note"]

    def test_meta_partial_update_preserves_other_field(self):
        # 1.5.1 #2：checks 契约——只交 note 保 name；只交 name 保 note
        client = self._client()
        pid = self._meta_pid(client)
        client.portal.call(
            lambda: self.db.update_perf_config_meta(pid, "旧名称", "旧备注"))
        url = f"/api/perf/configs/{pid}/meta"
        self.assertEqual(
            client.put(url, json={"note": "新备注"}).status_code, 200)
        self.assertEqual(self._meta_entry(client, pid), ("旧名称", "新备注"))
        self.assertEqual(
            client.put(url, json={"name": "新名称"}).status_code, 200)
        self.assertEqual(self._meta_entry(client, pid), ("新名称", "新备注"))

    def test_meta_explicit_null_clears_field(self):
        # 键存在且 null = 显式清空（键缺失 = 不改）
        client = self._client()
        pid = self._meta_pid(client)
        client.portal.call(
            lambda: self.db.update_perf_config_meta(pid, "旧名称", "旧备注"))
        url = f"/api/perf/configs/{pid}/meta"
        self.assertEqual(
            client.put(url, json={"name": None}).status_code, 200)
        self.assertEqual(self._meta_entry(client, pid), (None, "旧备注"))

    def test_meta_unknown_profile_returns_404(self):
        # 1.5.1 #2：未知 profile_id -> 404（旧版无条件 200）
        client = self._client()
        r = client.put("/api/perf/configs/999999/meta", json={"name": "x"})
        self.assertEqual(r.status_code, 404)

    def test_meta_no_fields_returns_400(self):
        # 两键都缺失 -> 无字段可更新 -> 400（不假装成功）
        client = self._client()
        pid = self._meta_pid(client)
        r = client.put(f"/api/perf/configs/{pid}/meta", json={"other": 1})
        self.assertEqual(r.status_code, 400)

    def test_meta_write_failure_returns_500(self):
        # 1.5.1 #2：写失败不再静默吞掉 -> 500 带原错误
        client = self._client()
        pid = self._meta_pid(client)
        url = f"/api/perf/configs/{pid}/meta"

        def _boom(*a, **k):
            raise RuntimeError("disk I/O error")

        self.db.update_perf_config_meta = _boom
        try:
            r = client.put(url, json={"name": "x"})
        finally:
            del self.db.update_perf_config_meta
        self.assertEqual(r.status_code, 500)
        self.assertIn("disk I/O error", r.json()["detail"])

    def _seed_bulk_5400(self):
        """问题1：批量灌 5400 条（output_tokens=1..5400，start_ts 随输出
        递增）——绕过 record_perf_request 逐行开销；sid 与 _perf_source()
        解析一致（collector.server_id）。"""
        conn = self.db._connect()
        sid = self.collector.server_id
        conn.executemany(
            "INSERT OR IGNORE INTO perf_requests(server_id, instance_id,"
            " request_id, profile_id, start_ts, end_ts, duration_s,"
            " output_tokens) VALUES(?,?,?,?,?,?,?,?)",
            [(sid, "i1", f"r{i:05d}", None,
              T0 + i * 10, T0 + i * 10 + 1, 1.0, i + 1)
             for i in range(5400)])
        conn.commit()

    def test_requests_limit_cap_echo_and_chunk_window(self):
        """问题1 复现：API 层 limit 夹取回显夹后值——前端据此对超 5000
        做分块窗口重载（旧行为：offset=5200 单请求 limit=5200 被夹 5000
        → 只回 5000 条但 offset 仍 5200 → 下一页漏 200 条）。两段窗口
        [0,5000)+[5000,5200) 拼接不重不漏。"""
        client = self._client()
        client.portal.call(self._seed_bulk_5400)
        body = client.get("/api/perf/requests", params={"limit": 5200}).json()
        self.assertEqual(body["limit"], 5000)             # 回显 = 夹取值
        self.assertEqual(len(body["requests"]), 5000)
        self.assertEqual(body["total"], 5400)
        body2 = client.get("/api/perf/requests",
                           params={"limit": 200, "offset": 5000}).json()
        ids1 = [r["request_id"] for r in body["requests"]]
        ids2 = [r["request_id"] for r in body2["requests"]]
        self.assertEqual(len(ids2), 200)
        self.assertEqual(set(ids1) & set(ids2), set())      # 不重
        self.assertEqual(len(set(ids1) | set(ids2)), 5200)  # 不漏
        # 排序 + 分页组合：output desc 首行 = 最大输出
        body3 = client.get("/api/perf/requests",
                           params={"limit": 10, "sort": "output_tokens",
                                   "order": "desc"}).json()
        self.assertEqual(body3["requests"][0]["output_tokens"], 5400)

    def test_csv_export_honors_sort_params(self):
        """问题1：CSV 导出遵循与 JSON 端点相同的排序白名单（旧实现恒
        start_ts desc——导出按钮带排序但后端忽略）。asc 是真复现：
        修复前 output asc 请求仍按 start_ts desc 导出（r05399 首行）。"""
        client = self._client()
        client.portal.call(self._seed_bulk_5400)
        r = client.get("/api/perf/requests.csv",
                       params={"sort": "output_tokens", "order": "desc"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("r05399", r.text.splitlines()[1])   # 首数据行 = 最大输出
        r2 = client.get("/api/perf/requests.csv",
                        params={"sort": "output_tokens", "order": "asc"})
        self.assertIn("r00000", r2.text.splitlines()[1])  # asc：输出最小首行

    def _seed_bulk_range(self, a, b):
        """§1.6.1 ④：批量灌 request_id r{a:06d}..r{b-1:06d}——CSV 完整性
        测试（绕过 record_perf_request 逐行开销）。"""
        conn = self.db._connect()
        sid = self.collector.server_id
        conn.executemany(
            "INSERT OR IGNORE INTO perf_requests(server_id, instance_id,"
            " request_id, profile_id, start_ts, end_ts, duration_s,"
            " output_tokens) VALUES(?,?,?,?,?,?,?,?)",
            [(sid, "i1", f"r{i:06d}", None,
              T0 + i * 10, T0 + i * 10 + 1, 1.0, i + 1)
             for i in range(a, b)])
        conn.commit()

    def test_csv_export_complete_beyond_old_cap(self):
        """§1.6.1 ④：CSV 导出完整——不再 50000 截断（limit=None 单条原子
        查询全量）。50001（越界）/100000（规模）完整一致；request_id 不重
        不漏；导出后新增再导出不重复（并发新增快照一致）。统计/基线端点
        各自独立（不受导出影响）。"""
        client = self._client()
        client.portal.call(lambda: self._seed_bulk_range(0, 50001))
        lines = [ln for ln in client.get("/api/perf/requests.csv").content.decode(
            "utf-8-sig").splitlines() if ln]
        self.assertEqual(len(lines), 50002)   # 表头 + 50001 数据行
        ids = [ln.split(",")[4] for ln in lines[1:]]   # request_id 列
        self.assertEqual(len(ids), len(set(ids)), "request_id 不得重复")
        self.assertEqual(len(set(ids)), 50001, "50001 条不得漏")
        client.portal.call(lambda: self._seed_bulk_range(50001, 100000))
        lines = [ln for ln in client.get("/api/perf/requests.csv").content.decode(
            "utf-8-sig").splitlines() if ln]
        self.assertEqual(len(lines), 100001)  # 表头 + 100000
        client.portal.call(lambda: self._seed_bulk_range(100000, 101000))
        lines = [ln for ln in client.get("/api/perf/requests.csv").content.decode(
            "utf-8-sig").splitlines() if ln]
        self.assertEqual(len(lines), 101001)
        ids = [ln.split(",")[4] for ln in lines[1:]]
        self.assertEqual(len(ids), len(set(ids)), "新增后再导出不得重复")
        self.assertEqual(len(set(ids)), 101000)


if __name__ == "__main__":
    unittest.main()
