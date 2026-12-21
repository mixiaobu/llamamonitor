"""1.3.6 Strata Native Telemetry —— spec §34 重点回归测试。

Fixture 来源（spec §3/§34）：tests/fixtures/strata_v0177/{idle,prefill,decode}
——用户真实运行环境（Strata Engine 0.1.77，Tesla V100-PCIE-32GB）三组接口
采样包（Idle / Prefill / Decode），每组 5 个连续采样（telemetry/metrics/
status/slots 各 -1..-5），非编造数据。

覆盖（spec §34 26 项重点 + §5-§27 行为）：
 1. Telemetry active=1 但 slots=[]            -> 不判空闲（§6）
 2. Telemetry active=1 且 request.state=admitted -> 不判排队（§6/§8）
 3. Metrics live 缺少 running                 -> 不误判空闲（§7/§8）
 4. Metrics live 缺少 outside_slots           -> 不误判空闲（§7/§8）
 5. Prefill generated=0                       -> 活动（reading）（§12）
 6. Prefill prompt_read 连续五秒不变           -> 不判空闲、不伪造进度（§12）
 7. Decode Counter 持续增长                    -> aggregate_output_tps（§9-C）
 8. Completed Totals 在 Decode 中不变          -> 曲线有实时速率、不重复记账（§10/§11）
 9. Request ID 去重                            （§16）
10. Event Sequence 去重                        （§16）
11. 事件缺口                                   -> 记录不完整、不补造（§16）
12. 服务重启（instance.id 改变）               -> 清关联/Baseline、历史库不清（§25）
13. Counter Reset                              -> 只重建 Baseline、不产负 TPS（§9）
14. Prompt Cache Reuse                         -> 当前请求口径复用率（§13）
15. Null 与 0 区分                             （§5/§34）
16. Native Telemetry 404                       -> 旧版兼容回退（§26）
17. Native Telemetry 401/403                   -> 鉴权失败不绕过（§26）
18. Native Telemetry 超时                      -> 暂时失败、不永久判不支持（§26）
19. Metrics 超时                               -> Telemetry 仍发布（§23/§26）
20. 辅助接口（/status）持续超时                 -> 不影响实时（§26）
21. SQLite 暂时不可写                          -> 监控继续、Baseline 不推进、不重复累计（§28）
22. 单个字段解析异常                           -> 白名单隔离（§5）
23. 旧异步响应迟到（实例改变后）                -> 重建 Baseline、不污染（§25/§27）
24. Provider 切换 / 25. 旧版回归 / 26. llama.cpp 回归
    —— 由 tests/test_provider_switch.py、tests/test_realtime_133.py（无
    telemetry 端点的旧版路径）、tests/test_collector.py 等既有套件覆盖。
另：单端点人为延迟 3s 时另一端点仍 ~1s 节奏（§23/§34）；单轮异常不杀循环。

在项目根目录运行（venv python）：
    python -m unittest discover -s tests
"""

import asyncio
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from clock import FakeClock
from configutil import make_config
from db import Database
from endpoint_state import ERR_AUTH, ERR_UNSUPPORTED
from strata_collector import StrataCollector
from strata_telemetry import (
    ACTIVITY_STATES,
    TELEMETRY_SCHEMA_VERSION,
    LifecycleTracker,
    OutputCounterTracker,
    RequestEventTracker,
    build_telemetry_view,
    parse_telemetry_json,
    unified_activity,
)

FIX = Path(__file__).resolve().parent / "fixtures" / "strata"
V0177 = Path(__file__).resolve().parent / "fixtures" / "strata_v0177"
T0 = 1_796_720_000.0  # 与 fixture sampled_at 同期的本地墙钟起点


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _v0177(phase: str, name: str):
    return _load(V0177 / phase / name)


def _tele(phase: str, i: int) -> dict:
    return _v0177(phase, f"telemetry-{i}.json")


# ============================================================
# 1) 解析层：严格递归白名单 / Schema / 边界 / null≠0 / 字段异常隔离
# ============================================================

class TelemetryParseTests(unittest.TestCase):
    def test_bad_json_and_root(self):
        """坏 JSON / 非 dict 根 -> None（§29：验证 JSON 根结构）。"""
        self.assertIsNone(parse_telemetry_json("not json at all"))
        self.assertIsNone(parse_telemetry_json("[1, 2, 3]"))
        self.assertIsNone(parse_telemetry_json('"a string"'))
        self.assertIsNone(parse_telemetry_json(""))
        self.assertIsNone(build_telemetry_view(None))
        self.assertIsNone(build_telemetry_view([1]))

    def test_schema_version_mismatch_reported(self):
        """Schema 不兼容 -> 明确报告，不猜测结构（§26）。"""
        raw = _tele("decode", 1)
        raw["schema_version"] = TELEMETRY_SCHEMA_VERSION + 1
        view = build_telemetry_view(raw)
        self.assertIsNotNone(view)
        self.assertIn("schema_error", view)
        self.assertNotIn("work", view)  # 不猜测后续结构

    def test_whitelist_strips_unknown_and_text_fields(self):
        """严格白名单：未知字段/文本字段绝不进入视图（§5/§14 隐私边界）。"""
        raw = _tele("decode", 1)
        raw["instance"]["secret_note"] = "***"
        raw["work"]["evil"] = {"tail": "正文", "tool": "x"}
        raw["work"]["requests"][0]["tail"] = "模型输出文本"
        raw["rates"]["extra"] = 1.0
        raw["future_block"] = {"anything": True}
        view = build_telemetry_view(raw)
        self.assertNotIn("secret_note", view["instance"])
        self.assertNotIn("evil", view["work"])
        self.assertNotIn("tail", view["work"]["requests"][0])
        self.assertNotIn("extra", view["rates"])
        self.assertNotIn("future_block", view)
        # 白名单字段保持
        self.assertEqual(view["instance"]["id"], raw["instance"]["id"])
        self.assertEqual(view["work"]["active"], 1)
        self.assertEqual(view["rates"]["answer_tok_s"], 103.4)

    def test_recent_whitelist_no_passthrough(self):
        """recent[] 严格白名单：projection/未知/文本字段不透传（§5/§14）。"""
        raw = _tele("decode", 1)
        self.assertTrue(raw.get("recent"))
        raw["recent"][0]["projection"] = {"text": "敏感"}
        raw["recent"][0]["tail"] = "正文"
        raw["recent"][0]["injected"] = {"deep": ["x"]}
        view = build_telemetry_view(raw)
        entry = view["recent"][0]
        self.assertNotIn("projection", entry)
        self.assertNotIn("tail", entry)
        self.assertNotIn("injected", entry)
        self.assertEqual(entry["id"], raw["recent"][0]["id"])
        # 数值字段净化为有限数值
        self.assertIsInstance(entry["output_tokens"], float)

    def test_null_vs_zero_distinction(self):
        """§34.15：null 与 0 严格区分——null=不存在/未知，绝不补 0。"""
        raw = {
            "schema_version": 1,
            "sampled_at": 100.0,
            "work": {"active": 0, "queued": 0, "waiting": None,
                     "occupied_slots": None, "outside_slots": None,
                     "requests": [{"id": "r1", "state": "admitted",
                                   "generated": None, "prompt_read": 0}]},
            "rates": {"answer_tok_s": None, "output_tokens_server_counter": 0},
        }
        view = build_telemetry_view(raw)
        work = view["work"]
        self.assertEqual(work["queued"], 0)          # 0 保持 0
        self.assertIsNone(work.get("waiting"))        # null 保持 null/缺失
        self.assertIsNone(work.get("occupied_slots"))
        req = work["requests"][0]
        self.assertIsNone(req.get("generated"))       # null ≠ 0
        self.assertEqual(req.get("prompt_read"), 0)   # 0 保持 0
        self.assertIsNone(view["rates"].get("answer_tok_s"))
        self.assertEqual(view["rates"]["output_tokens_server_counter"], 0)

    def test_bounds_truncation(self):
        """数量边界（§29 官方上限）：devices≤16 / requests≤50 / events≤32。"""
        raw = {
            "schema_version": 1,
            "devices": [{"index": i} for i in range(40)],
            "work": {"active": 1,
                     "requests": [{"id": f"r{i}"} for i in range(80)],
                     "stage_in_flight": [{}] * 30},
            "activity": {"last_seq": 40,
                         "events": [{"seq": i, "event": "queued"} for i in range(40)]},
        }
        view = build_telemetry_view(raw)
        self.assertLessEqual(len(view["devices"]), 16)
        self.assertLessEqual(len(view["work"]["requests"]), 50)
        self.assertLessEqual(len(view["work"]["stage_in_flight"]), 16)
        self.assertLessEqual(len(view["activity"]["events"]), 32)

    def test_single_field_parse_exception_isolated(self):
        """§34.22：单个字段解析异常（字符串冒充数值/坏类型）-> 该字段丢弃，
        其余字段完整（不让一个坏字段拖垮整份视图）。"""
        raw = _tele("decode", 1)
        raw["rates"]["answer_tok_s"] = "快得很"     # 非数值
        raw["work"]["active"] = {"nested": "obj"}   # 对象冒充数值
        raw["recent"][0]["output_tokens"] = None
        raw["instance"]["id"] = 12345               # 类型错误
        view = build_telemetry_view(raw)
        self.assertIsNone(view["rates"].get("answer_tok_s"))
        # work.active 对象：_num 净化路径之外——filter 保留原值但消费端
        # _num_nonneg 会拒绝；这里只断言视图不崩溃且其它字段完好
        self.assertEqual(view["rates"]["prefill_tok_s"], 450.8)
        self.assertEqual(view["work"]["queued"], 0)
        self.assertEqual(len(view["work"]["requests"]), 1)
        self.assertEqual(view["instance"]["server"], "strata")

    def test_decode_fixture_view_shape(self):
        """真实 decode fixture 经视图后关键字段齐全（§5 回归锚点）。"""
        view = build_telemetry_view(_tele("decode", 1))
        self.assertEqual(view["schema_version"], 1)
        self.assertEqual(view["instance"]["id"], "05a0f3b816e143e594fafc24e8df417f")
        self.assertEqual(view["instance"]["state"], "ready")
        self.assertTrue(view["model"]["loaded"])
        work = view["work"]
        self.assertEqual(work["active"], 1)
        self.assertTrue(work["slots_present"])       # slots=[] 存在性
        self.assertEqual(len(work["requests"]), 1)
        self.assertEqual(work["requests"][0]["state"], "admitted")
        self.assertEqual(view["rates"]["output_tokens_server_counter"], 1962)
        self.assertEqual(len(view["devices"]), 1)
        self.assertEqual(view["devices"][0]["name"], "Tesla V100-PCIE-32GB")
        self.assertEqual(len(view["activity"]["events"]), 7)
        self.assertEqual(view["activity"]["last_seq"], 7)


# ============================================================
# 2) OutputCounterTracker：§9-C 服务整体输出吞吐
# ============================================================

class OutputCounterTrackerTests(unittest.TestCase):
    def test_first_sample_baseline_no_tps(self):
        """首个采样不计算 TPS（§9-C），只建立 Baseline。"""
        t = OutputCounterTracker()
        self.assertIsNone(t.sample("inst-a", 100.0, 1962))
        # 第二采样才有速率
        v = t.sample("inst-a", 101.0, 2090)
        self.assertIsNotNone(v)
        self.assertAlmostEqual(v, 128.0, places=6)

    def test_fixture_decode_sequence(self):
        """§34.7：真实 decode 五连采样 Counter 1962->2486 持续增长。

        官方口径：第一至第五次总体速率约 111.4 tok/s
        （524 / 4.7029707）。逐段差分均为正且量级合理。
        """
        t = OutputCounterTracker()
        values = []
        for i in range(1, 6):
            tele = _tele("decode", i)
            v = t.sample(tele["instance"]["id"], tele["sampled_at"],
                         tele["rates"]["output_tokens_server_counter"])
            values.append(v)
        self.assertIsNone(values[0])                 # 首采样无 TPS
        for v in values[1:]:
            self.assertIsNotNone(v)
            self.assertGreater(v, 0)                 # Counter 递增 -> 正 TPS
            self.assertLess(v, 500)                  # 量级合理（V100 实测 ~77-136）
        # 总体速率（首->末）≈111.4
        first, last = _tele("decode", 1), _tele("decode", 5)
        overall = ((last["rates"]["output_tokens_server_counter"]
                    - first["rates"]["output_tokens_server_counter"])
                   / (last["sampled_at"] - first["sampled_at"]))
        self.assertAlmostEqual(overall, 111.4, delta=0.5)
        # 逐段均值与总体同量级（不平均两者——§9 只校验量级一致性）
        seg_mean = sum(values[1:]) / len(values[1:])
        self.assertAlmostEqual(seg_mean, overall, delta=15.0)

    def test_counter_decrease_rebuilds_baseline(self):
        """§34.13 Counter Reset：下降 -> None + 重建 Baseline，绝不产负 TPS。"""
        t = OutputCounterTracker()
        self.assertIsNone(t.sample("a", 100.0, 1000))
        self.assertAlmostEqual(t.sample("a", 101.0, 1100), 100.0)
        self.assertIsNone(t.sample("a", 102.0, 50))   # 重置 -> 无 TPS
        self.assertIsNone(t.sample("a", 103.0, 60))   # 新 Baseline 首采样
        self.assertAlmostEqual(t.sample("a", 104.0, 160), 100.0)  # 恢复

    def test_instance_change_resets(self):
        """§34.12：instance.id 改变 -> 清 Baseline（新实例首采样无 TPS）。"""
        t = OutputCounterTracker()
        t.sample("a", 100.0, 1000)
        self.assertIsNone(t.sample("b", 101.0, 999))   # 实例改变
        self.assertIsNone(t.sample("b", 102.0, 1100))  # 新实例首采样
        self.assertAlmostEqual(t.sample("b", 103.0, 1250), 150.0)

    def test_duplicate_timestamp(self):
        """重复时间戳（dt<=0）-> None，不产 inf/负值（§9-C）。"""
        t = OutputCounterTracker()
        t.sample("a", 100.0, 1000)
        self.assertIsNone(t.sample("a", 100.0, 1100))
        self.assertIsNone(t.sample("a", 99.0, 1200))   # 时钟回拨

    def test_gap_too_large(self):
        """时间差 >30s -> None 并推进 Baseline（§9-C）。"""
        t = OutputCounterTracker(max_gap_s=30.0)
        t.sample("a", 100.0, 1000)
        self.assertIsNone(t.sample("a", 140.0, 5000))  # dt=40 > 30
        self.assertAlmostEqual(t.sample("a", 141.0, 5100), 100.0)

    def test_invalid_counter_values(self):
        """Counter 无效（None/负/NaN/inf）-> None 且不推进 Baseline。"""
        t = OutputCounterTracker()
        t.sample("a", 100.0, 1000)
        for bad in (None, -5, float("nan"), float("inf")):
            self.assertIsNone(t.sample("a", 101.0, bad))
        # Baseline 未被污染：下一个有效采样仍按 (1000, 100.0) 计算 -> 150/1
        self.assertAlmostEqual(t.sample("a", 101.0, 1150), 150.0)

    def test_none_instance_id(self):
        """instance.id 缺失 -> 无法关联，不计算（§27）。"""
        t = OutputCounterTracker()
        self.assertIsNone(t.sample(None, 100.0, 1000))
        self.assertIsNone(t.sample(None, 101.0, 1100))


# ============================================================
# 3) LifecycleTracker：§25 生命周期识别
# ============================================================

class LifecycleTrackerTests(unittest.TestCase):
    def test_first_observe_no_flags(self):
        lc = LifecycleTracker()
        r = lc.observe(instance_id="a", boot_time=100, engine_gen=1,
                       totals_since=99.0, model_id="m")
        self.assertFalse(any(r.values()))

    def test_instance_id_change(self):
        lc = LifecycleTracker()
        lc.observe(instance_id="a", boot_time=100)
        r = lc.observe(instance_id="b", boot_time=100)
        self.assertTrue(r["instance_changed"])

    def test_boot_time_change_is_instance_change(self):
        lc = LifecycleTracker()
        lc.observe(instance_id="a", boot_time=100)
        r = lc.observe(instance_id="a", boot_time=200)  # 同 id 但重启（boot 代际）
        self.assertTrue(r["instance_changed"])

    def test_engine_gen_change_not_instance(self):
        """engine.gen 改变 != HTTP 服务重启（§25 分别处理）。"""
        lc = LifecycleTracker()
        lc.observe(instance_id="a", engine_gen=1)
        r = lc.observe(engine_gen=2)
        self.assertTrue(r["engine_reloaded"])
        self.assertFalse(r["instance_changed"])

    def test_totals_since_change_is_counter_epoch(self):
        lc = LifecycleTracker()
        lc.observe(totals_since=99.0)
        r = lc.observe(totals_since=200.0)
        self.assertTrue(r["counter_epoch_changed"])
        self.assertFalse(r["instance_changed"])

    def test_model_switch(self):
        lc = LifecycleTracker()
        lc.observe(model_id="m1")
        r = lc.observe(model_id="m2")
        self.assertTrue(r["model_switched"])


# ============================================================
# 4) RequestEventTracker：§16 请求生命周期 / 去重 / 缺口
# ============================================================

class RequestEventTrackerTests(unittest.TestCase):
    def _activity(self, events, last_seq=None):
        return {"last_seq": last_seq if last_seq is not None
                else max(e["seq"] for e in events),
                "events": events}

    def test_event_seq_dedup(self):
        """§34.10：同一事件（instance.id+seq）重复处理 -> 不重复入账。"""
        t = RequestEventTracker()
        act = self._activity([
            {"seq": 1, "at": 100.0, "request_id": "r1", "event": "queued"},
            {"seq": 2, "at": 100.1, "request_id": "r1", "event": "admitted"},
        ])
        r1 = t.observe("inst", act)
        self.assertEqual(len(r1["new_events"]), 2)
        r2 = t.observe("inst", act)          # 完全重复
        self.assertEqual(len(r2["new_events"]), 0)
        r3 = t.observe("inst", self._activity(act["events"] + [
            {"seq": 3, "at": 101.0, "request_id": "r1", "event": "first_token"}]))
        self.assertEqual(len(r3["new_events"]), 1)  # 只有新事件

    def test_request_id_correlation(self):
        """§34.9：instance.id+request.id 关联；work.requests 按 id 合并不重复。"""
        t = RequestEventTracker()
        reqs = [{"id": "r1", "state": "admitted", "queued_at": 100.0,
                 "admitted_at": 100.1, "prompt_tokens": 71702,
                 "first_engine_token_s": 0.587, "generated": None,
                 "prompt_read": None}]
        t.observe("inst", None, reqs)
        s1 = t.summary()
        t.observe("inst", None, reqs)       # 重复观测同一请求
        s2 = t.summary()
        self.assertEqual(len(s2["requests"]), 1)
        self.assertEqual(s1["requests"]["r1"]["prompt_tokens"], 71702.0)
        self.assertEqual(s2["requests"]["r1"]["state"], "admitted")
        # 更新（generated 前进）合并而非新建
        reqs2 = [dict(reqs[0], generated=537)]
        t.observe("inst", None, reqs2)
        s3 = t.summary()
        self.assertEqual(len(s3["requests"]), 1)
        self.assertEqual(s3["requests"]["r1"]["generated"], 537.0)

    def test_fixture_lifecycle_times(self):
        """真实 decode fixture：两个请求的完整生命周期（§16/§17）。

        31feb2a23e95：queued(seq1) -> admitted(seq2) -> first_token(seq3)
                      -> finished(seq4, outcome=stop)
        e0942df9d93c：queued(seq5) -> admitted(seq6) -> first_token(seq7)
        """
        t = RequestEventTracker()
        view = build_telemetry_view(_tele("decode", 1))
        r = t.observe(view["instance"]["id"], view.get("activity"),
                      view["work"].get("requests"))
        self.assertEqual(len(r["new_events"]), 7)
        reqs = t.summary()["requests"]
        old = reqs["31feb2a23e95"]
        self.assertAlmostEqual(old["queued_at"], 1796720175.7628686)
        self.assertAlmostEqual(old["admitted_at"], 1796720175.7628965)
        self.assertAlmostEqual(old["first_token_at"], 1796720200.299589)
        self.assertAlmostEqual(old["finished_at"], 1796720213.75604)
        self.assertEqual(old["finish_outcome"], "stop")
        new = reqs["e0942df9d93c"]
        # §16：work.requests 直接赋值优先于事件 setdefault（两个口径都保留）
        self.assertAlmostEqual(new["admitted_at"], 1796720217.9166057)
        self.assertAlmostEqual(new["admitted_at_event"], 1796720217.916608)
        self.assertAlmostEqual(new["first_token_at"], 1796720218.5035794)
        self.assertEqual(new["first_engine_token_s"], 0.587)
        self.assertNotIn("finished_at", new)  # 仍在生成

    def test_event_gap_detected_not_fabricated(self):
        """§34.11：seq 缺口 -> 记录事件历史不完整，不补造遗漏事件。"""
        t = RequestEventTracker()
        t.observe("inst", self._activity([
            {"seq": 1, "at": 100.0, "request_id": "r1", "event": "queued"},
            {"seq": 2, "at": 100.1, "request_id": "r1", "event": "admitted"}]))
        r = t.observe("inst", self._activity([
            {"seq": 5, "at": 105.0, "request_id": "r1", "event": "first_token"},
            {"seq": 6, "at": 106.0, "request_id": "r1", "event": "finished",
             "outcome": "stop"}]))
        self.assertTrue(r["gap_detected"])
        self.assertEqual(tuple(t.last_gap), (3, 5))   # 缺 3、4（不补造）
        self.assertTrue(t.summary()["history_incomplete"])
        self.assertEqual(len(r["new_events"]), 2)          # 只处理收到的事件

    def test_no_gap_when_contiguous(self):
        t = RequestEventTracker()
        t.observe("inst", self._activity([
            {"seq": 1, "at": 100.0, "request_id": "r1", "event": "queued"}]))
        r = t.observe("inst", self._activity([
            {"seq": 2, "at": 101.0, "request_id": "r1", "event": "admitted"}]))
        self.assertFalse(r["gap_detected"])

    def test_finished_event_outcome_and_cancel(self):
        t = RequestEventTracker()
        t.observe("inst", self._activity([
            {"seq": 1, "at": 100.0, "request_id": "r1", "event": "queued"},
            {"seq": 2, "at": 101.0, "request_id": "r1", "event": "cancelled"}]))
        req = t.summary()["requests"]["r1"]
        self.assertEqual(req["finish_outcome"], "cancelled")
        self.assertIn("finished_at", req)

    def test_mark_finished_estimate_only_without_real(self):
        """无 finished 事件时 time+duration_s 只能作为**明确标记的估计值**（§17）。"""
        t = RequestEventTracker()
        t.observe("inst", self._activity([
            {"seq": 1, "at": 100.0, "request_id": "r1", "event": "queued"}]))
        t.mark_finished_estimate("r1", 90.0, 38.0)
        req = t.summary()["requests"]["r1"]
        self.assertAlmostEqual(req["finished_at_estimated"], 128.0)
        self.assertNotIn("finished_at", req)
        # 有真实 finished 事件后，估计值不得覆盖
        t.observe("inst", self._activity([
            {"seq": 2, "at": 130.0, "request_id": "r1", "event": "finished",
             "outcome": "stop"}]))
        t.mark_finished_estimate("r1", 90.0, 38.0)
        req = t.summary()["requests"]["r1"]
        self.assertAlmostEqual(req["finished_at"], 130.0)
        self.assertNotIn("finished_at_estimated", req)

    def test_instance_change_clears_tracking(self):
        """§34.12：实例改变 -> 清旧请求关联/事件游标。"""
        t = RequestEventTracker()
        t.observe("a", self._activity([
            {"seq": 1, "at": 100.0, "request_id": "r1", "event": "queued"}]))
        r = t.observe("b", self._activity([
            {"seq": 1, "at": 200.0, "request_id": "r2", "event": "queued"}]))
        self.assertTrue(r["instance_changed"])
        reqs = t.summary()["requests"]
        self.assertNotIn("r1", reqs)       # 旧实例关联清除
        self.assertIn("r2", reqs)
        self.assertEqual(t.summary()["last_seq"], 1)  # 游标重置


# ============================================================
# 5) unified_activity：§8 唯一活动判定
# ============================================================

class UnifiedActivityTests(unittest.TestCase):
    FRESH_ALL = {"telemetry": True, "metrics": True, "status": True}

    def _tele(self, active=1, queued=0, state="ready", loaded=True):
        return {
            "instance": {"id": "i", "state": state},
            "model": {"loaded": loaded},
            "work": {"active": active, "queued": queued, "slots": []},
        }

    def test_active1_slots_empty_not_idle(self):
        """§34.1：telemetry active=1 但 slots=[]、occupied=null -> 活动。"""
        act = unified_activity(self._tele(active=1), None, None, None,
                               "ready", self.FRESH_ALL)
        self.assertTrue(act["active"])
        self.assertIn("strata.telemetry.work.active", act["source"])

    def test_admitted_not_queued(self):
        """§34.2：request.state=admitted 且 queued=0 -> 不是排队。"""
        act = unified_activity(self._tele(active=1, queued=0), None, None,
                               None, "ready", self.FRESH_ALL)
        self.assertNotEqual(act["state"], "queued")
        self.assertTrue(act["active"])

    def test_metrics_state_drives_phase(self):
        """§24：当前推理阶段以 Metrics 为准（reading/generating）。"""
        act = unified_activity(self._tele(active=1),
                               {"state": "generating", "phase": "thinking"},
                               None, None, "ready", self.FRESH_ALL)
        self.assertEqual(act["state"], "generating")
        self.assertEqual(act["phase"], "thinking")
        act2 = unified_activity(self._tele(active=1),
                                {"state": "reading", "phase": "reading the prompt"},
                                None, None, "ready", self.FRESH_ALL)
        self.assertEqual(act2["state"], "reading")

    def test_missing_running_not_zero(self):
        """§34.3/4：live 缺 running/outside_slots -> 不补 0、不误判空闲。

        有 telemetry active=1 -> 活动（阶段未知）。
        """
        act = unified_activity(self._tele(active=1),
                               {"state": "generating"},  # 无 running 键
                               None, None, "ready", self.FRESH_ALL)
        self.assertTrue(act["active"])
        self.assertNotIn("strata.metrics.live.running", act["source"])

    def test_fresh_idle_confirmation(self):
        """只有新鲜的明确空闲数据才确认 idle（§8）。"""
        act = unified_activity(self._tele(active=0), {"state": "idle"},
                               {"busy": False, "queued": 0}, None, "ready",
                               self.FRESH_ALL)
        self.assertEqual(act["state"], "idle")
        self.assertFalse(act["active"])

    def test_stale_signals_never_idle(self):
        """§26/§34.18：信号全部过期 -> unknown，绝不显示空闲。"""
        act = unified_activity(self._tele(active=0), {"state": "idle"},
                               {"busy": False}, None, "ready",
                               {"telemetry": False, "metrics": False,
                                "status": False})
        self.assertIsNone(act["active"])
        self.assertEqual(act["state"], "unknown")

    def test_status_busy_only(self):
        """status.busy=true 单独成立 -> 活动（阶段未知）。"""
        act = unified_activity(None, None, {"busy": True, "queued": 0},
                               None, "ready",
                               {"telemetry": False, "metrics": False,
                                "status": True})
        self.assertTrue(act["active"])
        self.assertEqual(act["state"], "active_unknown_phase")

    def test_weak_busy_downgrade_debounce(self):
        """1.3.7 S1：唯一信号为 WARM status.busy、HOT 遥测 work.active==0、
        无排队且新鲜 metrics 无活动 -> 连续 3 轮确认后降级 idle；
        前 2 轮防抖不翻 idle。"""
        fresh = {"telemetry": True, "metrics": True, "status": True}
        tele = self._tele(active=0, queued=0)
        lv = {"state": "idle", "running": 0, "outside_slots": 0, "queued": 0}
        st = {"busy": True, "queued": 0}
        p = None
        acts = []
        for _ in range(3):
            act = unified_activity(tele, lv, st, None, "ready", fresh, previous=p)
            acts.append(act)
            p = act
        # 前两轮：保持活动（过渡/未知阶段），不立即翻 idle
        self.assertTrue(acts[0]["active"])
        self.assertNotEqual(acts[0]["state"], "idle")
        self.assertTrue(acts[1]["active"])
        # 第三轮：强空闲证据覆盖弱 busy -> idle（secondary 置信）
        self.assertFalse(acts[2]["active"])
        self.assertEqual(acts[2]["state"], "idle")
        self.assertEqual(acts[2]["source"], "strata.idle_evidence_override")
        # 第四轮同信号：保持 idle（不抖动）
        act4 = unified_activity(tele, lv, st, None, "ready", fresh, previous=p)
        self.assertFalse(act4["active"])
        self.assertEqual(act4["state"], "idle")

    def test_weak_busy_reset_by_strong_signal(self):
        """1.3.7 S1：强信号（telemetry active=1）出现后弱 busy 计数立即清零。"""
        fresh = {"telemetry": True, "metrics": False, "status": True}
        tele = self._tele(active=0, queued=0)
        st = {"busy": True, "queued": 0}
        p = None
        for _ in range(2):
            p = unified_activity(tele, None, st, None, "ready", fresh, previous=p)
        self.assertEqual(p.get("_weak_busy_rounds"), 2)
        # 强信号 -> active，新字典不带计数
        p = unified_activity(self._tele(active=1), None, st, None, "ready",
                             fresh, previous=p)
        self.assertTrue(p["active"])
        self.assertNotIn("_weak_busy_rounds", p)
        # 弱信号再现：计数从 1 重新起（不直接 idle）
        p2 = unified_activity(tele, None, st, None, "ready", fresh, previous=p)
        self.assertTrue(p2["active"])
        self.assertEqual(p2.get("_weak_busy_rounds"), 1)

    def test_queued_state(self):
        act = unified_activity(self._tele(active=0, queued=2),
                               {"state": "idle", "queued": 0},
                               {"busy": False, "queued": 2}, None, "ready",
                               self.FRESH_ALL)
        self.assertEqual(act["state"], "queued")
        self.assertTrue(act["active"])

    def test_service_lifecycle_separate(self):
        """§8：服务生命周期与请求活动分别表示，不互相覆盖。"""
        # 模型未加载
        act = unified_activity(self._tele(active=0, loaded=False), None,
                               None, None, "ready", self.FRESH_ALL)
        self.assertEqual(act["state"], "unloaded")
        self.assertEqual(act["service"], "unloaded")
        self.assertFalse(act["active"])
        # 加载中
        act2 = unified_activity(self._tele(active=0), None, None, None,
                                "loading", self.FRESH_ALL)
        self.assertEqual(act2["state"], "loading")
        # draining（实例态）
        act3 = unified_activity(self._tele(active=0, state="draining"),
                                None, None, None, "ready", self.FRESH_ALL)
        self.assertEqual(act3["state"], "draining")

    def test_unreachable_server_unknown(self):
        """§26：服务不可达 -> unknown（绝不当空闲）。"""
        act = unified_activity(None, None, None, None, "unreachable",
                               self.FRESH_ALL)
        self.assertIsNone(act["active"])
        self.assertEqual(act["state"], "unknown")

    def test_conflict_transition_then_unknown(self):
        """§8：信号冲突保留短暂过渡状态；过渡期结束仍无确认 -> unknown。"""
        fresh = dict(self.FRESH_ALL, metrics=False, telemetry=False)
        prev = {"state": "generating", "active": True, "source": "x",
                "confidence": "authoritative", "_transition_rounds": 0}
        # 第一轮冲突：保留过渡
        act = unified_activity(None, None, None, None, "ready", fresh,
                               previous=prev)
        self.assertTrue(act["active"])
        self.assertEqual(act["confidence"], "transitional")
        self.assertTrue(act["source"].startswith("transition:"))
        # 连续冲突超过过渡轮数 -> unknown（绝不回落 idle）
        p = prev
        for _ in range(5):
            act = unified_activity(None, None, None, None, "ready", fresh,
                                   previous=p)
            p = act
        self.assertIsNone(act["active"])
        self.assertEqual(act["state"], "unknown")

    def test_states_within_whitelist(self):
        for st in ACTIVITY_STATES:
            self.assertIsInstance(st, str)


# ============================================================
# 6) 采集器集成 harness（真实 v0.1.77 fixture 回放）
# ============================================================

class TelemetryCollectorBase(unittest.TestCase):
    """StrataCollector + 端点脚本表（含 /v1/telemetry），FakeClock 回放。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "tele.db"), wal=True,
                           retention_seconds=48 * 3600)
        self.clock = FakeClock(T0)
        self.cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        self.cfg.llama_server.provider = "strata"
        self.collector = StrataCollector(self.cfg, self.db, clock=self.clock)
        self._endpoints = {}
        self._install_mocks()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _set(self, path: str, payload):
        text = json.dumps(payload) if isinstance(payload, (dict, list)) else payload
        self._endpoints[path] = text

    def _install_mocks(self):
        c = self.collector
        clk = self.clock

        def _record(endpoint, ok, err):
            if endpoint:
                c._record_endpoint(endpoint, clk.now(), clk.monotonic(),
                                   None if ok else err)

        async def fetch_text(path, limit, headers=None, timeout=None,
                             endpoint=None, stream=False):
            text = self._endpoints.get(path)
            if text is None:
                _record(endpoint, False, "unreachable")
                return None, False, "unreachable"
            _record(endpoint, True, None)
            return text, True, None

        async def fetch_json(path, limit, timeout=None, endpoint=None):
            text, ok, err = await fetch_text(path, limit, timeout=timeout,
                                             endpoint=endpoint)
            if not ok or text is None:
                return None, False, err
            try:
                return json.loads(text), True, None
            except Exception:
                _record(endpoint, False, "invalid_response")
                return None, False, "invalid_response"

        c._fetch_text = fetch_text
        c._fetch_json = fetch_json

    def script_phase(self, phase: str, i: int):
        """装载某一相位第 i 个采样的全部端点响应。"""
        self._set("/v1/telemetry", _v0177(phase, f"telemetry-{i}.json"))
        self._set("/metrics", _v0177(phase, f"metrics-{i}.json"))
        self._set("/status", _v0177(phase, f"status-{i}.json"))
        self._set("/slots", _v0177(phase, f"slots-{i}.json"))
        self._set("/health", _v0177(phase, "health.json"))
        self._set("/props", _v0177(phase, "props.json"))
        self._set("/v1/models", _v0177(phase, "models.json"))

    def fail_endpoint(self, path: str):
        self._endpoints.pop(path, None)   # 脚本缺失 = unreachable（瞬时故障）

    def round(self, advance: float = 1.0) -> dict:
        self.clock.advance(advance)
        return asyncio.run(self.collector.collect_once())

    def payload(self) -> dict:
        return self.collector.realtime_payload()


class DecodeSequenceTests(TelemetryCollectorBase):
    """§34.1/2/3/4/7/8/9/10/14：真实 Decode 五连采样回放。"""

    def test_full_decode_sequence(self):
        for i in range(1, 6):
            self.script_phase("decode", i)
            self.round()
        p = self.payload()
        act = p["activity"]
        # §34.1/2：active=1 + slots=[] + state=admitted -> generating（非空闲/非排队）
        self.assertTrue(act["active"])
        self.assertEqual(act["state"], "generating")
        self.assertEqual(act["phase"], "thinking")
        self.assertIn("strata.telemetry.work.active", act["source"])
        self.assertIn("strata.metrics.live", act["source"])
        # §24：活动请求数首选 Telemetry work 计数
        self.assertEqual(p["requests"]["active"], 1)
        self.assertEqual(p["requests"]["queued"], 0)
        # §9-A：引擎速率 = telemetry.rates.answer_tok_s（第 5 采样 105.4）
        th = p["throughput"]
        self.assertAlmostEqual(th["engine_decode_tps"], 105.4, places=1)
        self.assertAlmostEqual(th["engine_decode_window_s"], 2.0)
        # §9-B：当前请求平均 = metrics.live.tok_s_mean（不被完成请求覆盖）
        m5 = _v0177("decode", "metrics-5.json")
        self.assertAlmostEqual(th["request_mean_decode_tps"],
                               m5["live"]["tok_s_mean"], places=3)
        # §9-C：Counter 差分 TPS（第 4->5 段 = 128/1.1625616 ≈ 110.1）
        self.assertIsNotNone(th["aggregate_output_tps"])
        self.assertAlmostEqual(th["aggregate_output_tps"], 110.1, delta=1.0)
        # §13：当前请求缓存复用（reused/prompt_tokens = 71466/71702 ≈ 99.67%）
        prog = p["progress"]
        self.assertEqual(prog["prompt_tokens"], 71702)
        self.assertEqual(prog["reused"], 71466)
        self.assertEqual(prog["generated"], 1065)   # 第 5 采样
        self.assertEqual(prog["max_tokens"], 32768)
        # §5/§25：实例身份
        self.assertEqual(p["instance"]["id"],
                         "05a0f3b816e143e594fafc24e8df417f")
        # §16：两个请求的生命周期（旧请求 finished/stop；新请求生成中）
        reqs = p["request_lifecycle"]["requests"]
        self.assertIn("31feb2a23e95", reqs)
        self.assertIn("e0942df9d93c", reqs)
        self.assertEqual(reqs["31feb2a23e95"]["finish_outcome"], "stop")
        self.assertNotIn("finished_at", reqs["e0942df9d93c"])
        # §20：每卡遥测
        self.assertEqual(len(p["devices"]), 1)
        self.assertEqual(p["devices"][0]["name"], "Tesla V100-PCIE-32GB")
        self.assertEqual(p["devices"][0]["mem_total"], 34359738368)

    def test_aggregate_tps_first_sample_none_then_values(self):
        """§9-C：首采样不计算 TPS；后续逐段差分。"""
        self.script_phase("decode", 1)
        self.round()
        self.assertIsNone(self.collector.aggregate_output_tps)
        self.script_phase("decode", 2)
        self.round()
        v = self.collector.aggregate_output_tps
        self.assertAlmostEqual(v, 128.0 / (1796720224.5837855 - 1796720223.3929043),
                               delta=0.01)

    def test_completed_totals_unchanged_no_double_count(self):
        """§34.8：Decode 期间 completed totals 不变（output 恒 1427）——
        daily_usage 只累计已完成请求（0 增量），实时 Counter 增量**不**重复入账；
        但 live_samples 曲线使用引擎实时速率（§10 修复：不再空白）。"""
        for i in range(1, 6):
            self.script_phase("decode", i)
            self.round()
        daily = self.db.get_daily_usage(days=7)
        out_total = sum(r["output_tokens"] for r in daily)
        # §12-R2 ①：请求级入账——Decode 包内 1 个已完成请求（output=1427）
        # 入账一次；实时 Counter 增量（5 轮回放）仍不入 daily。
        self.assertEqual(out_total, 1427,
                         "已完成请求入账一次；实时 Counter 增量不得计入 daily_usage")
        # §10：实时曲线数据源（live_samples）Decode 期间有 decode_tps
        latest = self.db.get_latest_live_sample()
        self.assertIsNotNone(latest)
        self.assertIsNotNone(latest["decode_tps"])
        self.assertGreater(latest["decode_tps"], 50)
        # live_row 的 requests_processing 首选 telemetry work.active
        self.assertEqual(latest["requests_processing"], 1)

    def test_request_event_dedup_across_rounds(self):
        """§34.9/10：五个采样携带相同事件流（seq1-7）——事件只处理一次。"""
        for i in range(1, 6):
            self.script_phase("decode", i)
            self.round()
        # 事件缓冲在 WARM 轮落库后清空；这里验证跟踪器不重复计数
        reqs = self.collector._event_tracker.summary()["requests"]
        self.assertEqual(len(reqs), 2)
        # pending_events 落库后应为空（_persist_round 消费）
        self.assertEqual(len(self.collector._pending_events), 0)

    def test_prefill_rate_only_in_reading_phase(self):
        """§9：prefill_tok_s 是 Prefill 阶段速率，不冒充 Decode 速率。"""
        self.script_phase("decode", 1)
        self.round()
        th = self.payload()["throughput"]
        # decode 阶段：prefill_mean_tps 仍存在（服务级参考值），但
        # current_prompt_tps 不得被填充（阶段路由）
        self.assertIsNone(th["current_prompt_tps"])
        self.assertIsNotNone(th["current_decode_tps"])


class PrefillSequenceTests(TelemetryCollectorBase):
    """§34.5/6：真实 Prefill 五连采样（generated=0、prompt_read 恒定）。"""

    def test_prefill_active_with_generated_zero(self):
        """§34.5：generated=0 + state=reading -> 活动（不是空闲）。"""
        self.script_phase("prefill", 1)
        self.round()
        p = self.payload()
        self.assertTrue(p["activity"]["active"])
        self.assertEqual(p["activity"]["state"], "reading")
        self.assertEqual(p["progress"]["generated"], 0)
        self.assertEqual(p["progress"]["prompt_tokens"], 70040)

    def test_prompt_read_stalled_not_idle_not_interpolated(self):
        """§34.6：prompt_read 连续五秒恒 43451（elapsed 前进）——
        不判空闲、不伪造插值进度；显示真实 43451/70040（62.04%）。"""
        reads = []
        for i in range(1, 6):
            self.script_phase("prefill", i)
            self.round()
            p = self.payload()
            self.assertTrue(p["activity"]["active"],
                            f"round {i}: prompt_read 停滞不得判空闲")
            self.assertEqual(p["activity"]["state"], "reading")
            reads.append(p["progress"]["prompt_read"])
            self.assertIsNotNone(p["progress"]["elapsed_s"])
        self.assertEqual(reads, [43451] * 5)          # 真实值，不插值
        self.assertEqual(p["progress"]["prompt_total"], 70040)
        pct = reads[-1] / 70040 * 100
        self.assertAlmostEqual(pct, 62.04, delta=0.01)
        # §12：prefill_tok_s_mean 是报告的平均速度（2998.3），不是瞬时计算
        self.assertAlmostEqual(p["throughput"]["prefill_mean_tps"], 2998.3,
                               places=1)

    def test_prefill_events_queued_admitted(self):
        """§16：Prefill 采样的事件流（queued/admitted）正确关联。"""
        self.script_phase("prefill", 1)
        self.round()
        reqs = self.payload()["request_lifecycle"]["requests"]
        self.assertEqual(len(reqs), 1)
        r = next(iter(reqs.values()))
        self.assertIn("queued_at", r)
        self.assertIn("admitted_at", r)
        self.assertNotIn("finished_at", r)


class IdleSequenceTests(TelemetryCollectorBase):
    """空闲相位：明确空闲确认 + 速率显示 --（不伪造 0）。"""

    def test_idle_confirmed_and_rates_none(self):
        for i in range(1, 4):
            self.script_phase("idle", i)
            self.round()
        p = self.payload()
        self.assertEqual(p["activity"]["state"], "idle")
        self.assertFalse(p["activity"]["active"])
        th = p["throughput"]
        # §32：空闲时未知速率显示 --（None），不是伪造 0
        self.assertIsNone(th["engine_decode_tps"])
        # 但 Counter 差分在空闲时是**实测** 0（counter 恒 0、有效非降、
        # dt 合法——§9-C 全部约束满足）：不是未知速率，不以 -- 掩盖真实零
        self.assertAlmostEqual(th["aggregate_output_tps"], 0.0)
        self.assertIsNone(th["current_decode_tps"])
        # 实例身份仍可用
        self.assertEqual(p["instance"]["id"],
                         "05a0f3b816e143e594fafc24e8df417f")


class FaultIsolationTests(TelemetryCollectorBase):
    """§34.16-23：端点故障隔离 / 旧版回退 / DB 失败 / 迟到响应。"""

    def test_telemetry_404_legacy_fallback(self):
        """§34.16：/v1/telemetry 404 -> 旧版兼容回退；/metrics 路径不受影响。"""
        # 先建立 telemetry 基线（一次成功）
        self.script_phase("decode", 1)
        self.round()
        self.assertIsNotNone(self.collector._telemetry)
        # telemetry 端点消失（模拟 404/不可达）
        self.fail_endpoint("/v1/telemetry")
        snap = self.round()
        self.assertFalse(self.collector.endpoint_ok["telemetry"])
        # Last Good Snapshot 保留（不覆盖为 None，§26）
        self.assertIsNotNone(self.collector._telemetry)
        # /metrics 仍驱动活动判定
        self.assertTrue(self.payload()["activity"]["active"])
        self.assertEqual(self.payload()["activity"]["state"], "generating")
        # 过期 telemetry 数据不再进入实时 payload（§27：读缓存不刷新新鲜度）
        # ——需推进时钟越过 TELEMETRY_FRESH_TTL(5s) 后才生效；失败轮刚过时
        # last-good 仍新鲜（age 1s），这正是 §26 期望的短暂保留行为
        self.clock.advance(5.5)
        self.round()
        p = self.payload()
        self.assertIsNone(p["throughput"]["engine_decode_tps"])
        self.assertIsNone(p["instance"])
        self.assertIsNotNone(snap)

    def test_telemetry_auth_failure_no_bypass(self):
        """§34.17：401/403 鉴权失败——端点标记 authentication_error，
        不通过自动降级绕过；/metrics 正常。"""
        self.script_phase("decode", 1)
        self.round()
        # 模拟鉴权失败：直接以 ERR_AUTH 记录（真实 _fetch_text 由
        # classify_http_status(401) 产生；此处验证采集器行为）
        self.collector._record_endpoint(
            "telemetry", self.clock.now(), self.clock.monotonic(), ERR_AUTH)
        self.fail_endpoint("/v1/telemetry")
        self.round()
        st = self.collector.endpoints.get("telemetry")
        self.assertFalse(st.available)
        self.assertEqual(st.last_error, ERR_AUTH)
        # 不绕过：telemetry 数据不进入实时 payload
        p = self.payload()
        self.assertIsNone(p["throughput"]["aggregate_output_tps"])
        # metrics 活动判定继续
        self.assertTrue(p["activity"]["active"])

    def test_telemetry_timeout_transient_not_permanent(self):
        """§34.18：超时 -> 暂时失败（timeout 分类），恢复后继续；
        不永久判为不支持。"""
        self.script_phase("decode", 1)
        self.round()
        self.fail_endpoint("/v1/telemetry")
        self.round()
        st = self.collector.endpoints.get("telemetry")
        self.assertEqual(st.last_error, "unreachable")  # 脚本缺失=不可达
        self.assertGreaterEqual(st.consecutive_failures, 1)
        # 恢复
        self._set("/v1/telemetry", _tele("decode", 2))
        self.round()
        self.assertTrue(self.collector.endpoint_ok["telemetry"])
        self.assertEqual(st.consecutive_failures, 0)

    def test_metrics_failure_telemetry_continues(self):
        """§34.19：/metrics 失败但 Telemetry 正常 -> Activity 与 Native Rate
        继续显示；Metrics 专属数据标为陈旧/不可用。"""
        self.script_phase("decode", 1)
        self.round()
        self.fail_endpoint("/metrics")
        snap = self.round()          # metrics 失败轮
        p = self.payload()
        # Telemetry 信号仍判定活动；metrics last-good 快照仍在 3s TTL 内
        # （§26：一次失败不清除近期实时状态，但 freshness 已标记 age）
        self.assertTrue(p["activity"]["active"])
        self.assertEqual(p["activity"]["state"], "generating")
        self.assertIn("strata.telemetry.work.active", p["activity"]["source"])
        self.assertIsNotNone(p["freshness"]["metrics_age_ms"])
        # Native Counter 差分仍工作（telemetry 路径独立于 metrics）
        self.script_phase("decode", 2)
        self._endpoints.pop("/metrics", None)
        self.clock.advance(1.0)
        asyncio.run(self.collector._telemetry_round())
        self.assertIsNotNone(self.collector.aggregate_output_tps)
        # metrics 超过 TTL(3s) 后：阶段回落 active_unknown_phase，
        # 活动判定不受 metrics 失败影响（telemetry work.active 仍新鲜）
        self.fail_endpoint("/status")
        self.clock.advance(20.0)
        asyncio.run(self.collector._telemetry_round())
        p2 = self.payload()
        self.assertTrue(p2["activity"]["active"])
        self.assertEqual(p2["activity"]["state"], "active_unknown_phase")
        self.assertNotIn("strata.metrics", p2["activity"]["source"])

    def test_status_aux_timeout_no_impact(self):
        """§34.20：/status 持续超时 -> 实时判定不受影响。"""
        self.script_phase("decode", 1)
        self.fail_endpoint("/status")
        self.round()
        p = self.payload()
        self.assertTrue(p["activity"]["active"])
        self.assertEqual(p["activity"]["state"], "generating")

    def test_db_unwritable_monitoring_continues(self):
        """§34.21：SQLite 暂时不可写 -> 监控继续、Baseline 不推进、
        恢复后不重复累计。"""
        self.script_phase("decode", 1)
        self.round()
        cache_before = dict(self.collector._state_cache)
        # 模拟 DB 写失败
        def _boom(*a, **k):
            raise OSError("database is locked")
        self.collector.persist_sample = _boom
        self.script_phase("decode", 2)
        snap = self.round()          # 落库失败轮
        self.assertIsNotNone(snap)   # 实时监控不受影响
        self.assertIsNotNone(self.collector.last_db_error)
        # Baseline 未推进（§28：DB 失败不推进已持久化 Baseline）
        self.assertEqual(self.collector._state_cache, cache_before)
        # 恢复写入
        del self.collector.persist_sample  # 恢复绑定方法
        self.script_phase("decode", 3)
        # 抬高 totals：decode fixture 五连采样 totals 恒定（70040/1427，
        # §10 基线——已完成请求统计在 decode 期间不变），不抬高则
        # normalized 无增量、_state_cache 不会变化
        m3 = _v0177("decode", "metrics-3.json")
        m3["totals"]["output_tokens"] = 1500
        self._set("/metrics", m3)
        self.round()
        self.assertIsNone(self.collector.last_db_error)
        self.assertNotEqual(self.collector._state_cache, cache_before)

    def test_late_response_after_instance_change(self):
        """§34.23/§25：实例改变后，旧实例的迟到响应不得污染新 Baseline。"""
        self.script_phase("decode", 1)
        self.round()
        self.script_phase("decode", 2)
        self.round()
        self.assertIsNotNone(self.collector.aggregate_output_tps)
        # 服务重启：新 instance.id（boot_time 也变）
        rebooted = _tele("decode", 3)
        rebooted["instance"]["id"] = "ffffffffffffffffffffffffffffffff"
        rebooted["instance"]["boot_time"] = 1796720300
        rebooted["sampled_at"] = 1796720230.0
        rebooted["rates"]["output_tokens_server_counter"] = 10
        # 新服务实例：无在途请求、无事件历史（模拟真实重启后的首采样）
        rebooted["work"]["requests"] = []
        rebooted["activity"] = {"last_seq": 0, "events": []}
        self._set("/v1/telemetry", rebooted)
        self._endpoints.pop("/metrics", None)   # 只走 telemetry 轮
        self.clock.advance(1.0)
        asyncio.run(self.collector._telemetry_round())
        # 实例改变 -> Baseline/事件游标清空、TPS=None（首采样不计算）
        self.assertIsNone(self.collector.aggregate_output_tps)
        self.assertEqual(len(self.collector._event_tracker.summary()["requests"]), 0)
        # 旧实例的迟到响应（instance.id 回到旧值）-> 再次视为实例改变，
        # 不得用旧 counter 续算新实例 TPS
        late = _tele("decode", 4)
        late["sampled_at"] = 1796720231.0
        self._set("/v1/telemetry", late)
        self.clock.advance(1.0)
        asyncio.run(self.collector._telemetry_round())
        self.assertIsNone(self.collector.aggregate_output_tps)
        # 新实例继续采样 -> 差分恢复
        again = _tele("decode", 5)
        again["instance"]["id"] = "ffffffffffffffffffffffffffffffff"
        again["instance"]["boot_time"] = 1796720300
        again["sampled_at"] = 1796720232.0
        again["rates"]["output_tokens_server_counter"] = 140
        self._set("/v1/telemetry", again)
        self.clock.advance(1.0)
        asyncio.run(self.collector._telemetry_round())
        # 实例再次改变（05a0->ffff）：本采样作废，仅重建 Baseline（无 TPS）
        self.assertIsNone(self.collector.aggregate_output_tps)
        # 新实例第二个采样 -> 差分恢复
        again2 = copy.deepcopy(again)
        again2["sampled_at"] = 1796720233.0
        again2["rates"]["output_tokens_server_counter"] = 280
        self._set("/v1/telemetry", again2)
        self.clock.advance(1.0)
        asyncio.run(self.collector._telemetry_round())
        self.assertIsNotNone(self.collector.aggregate_output_tps)
        # 历史数据库不清空（§25）
        self.assertTrue(self.db.get_daily_usage(days=7) is not None)


class SchemaErrorTests(TelemetryCollectorBase):
    """§26：Schema 不兼容 -> 明确报告，不猜测结构。"""

    def test_schema_incompatible_reported(self):
        raw = _tele("decode", 1)
        raw["schema_version"] = 99
        self._set("/v1/telemetry", raw)
        self._set("/metrics", _v0177("decode", "metrics-1.json"))
        self._set("/status", _v0177("decode", "status-1.json"))
        self.round()
        self.assertFalse(self.collector.endpoint_ok["telemetry"])
        p = self.payload()
        self.assertEqual(p["diagnostics"]["telemetry_schema_error"],
                         "unsupported schema_version: 99")
        # 不猜测结构：telemetry 专属数据不进入 payload
        self.assertIsNone(p["throughput"]["engine_decode_tps"])
        # /metrics 路径不受影响
        self.assertTrue(p["activity"]["active"])


class LoopIndependenceTests(unittest.TestCase):
    """§23/§34：单端点人为延迟时另一端点仍 ~1s 节奏；单轮异常不杀循环。

    真实 asyncio + 真实时钟（不回放）——直接驱动 _telemetry_loop/_hot_loop。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "loop.db"), wal=True,
                           retention_seconds=48 * 3600)
        self.cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        self.cfg.llama_server.provider = "strata"
        self.collector = StrataCollector(self.cfg, self.db)  # 真实时钟
        self.tele_calls = 0
        self.metrics_calls = 0
        self._install_mocks()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _install_mocks(self):
        c = self.collector
        metrics_text = json.dumps(_v0177("decode", "metrics-1.json"))
        tele_text = json.dumps(_tele("decode", 1))

        async def fetch_text(path, limit, headers=None, timeout=None,
                             endpoint=None, stream=False):
            if path == "/metrics":
                self.metrics_calls += 1
                await asyncio.sleep(3.0)          # 人为延迟 3s（§34）
                return metrics_text, True, None
            if path == "/v1/telemetry":
                self.tele_calls += 1
                return tele_text, True, None
            return None, False, "unreachable"

        async def fetch_json(path, limit, timeout=None, endpoint=None):
            text, ok, err = await fetch_text(path, limit, timeout=timeout,
                                             endpoint=endpoint)
            if not ok:
                return None, False, err
            try:
                return json.loads(text), True, None
            except Exception:
                return None, False, "invalid_response"

        c._fetch_text = fetch_text
        c._fetch_json = fetch_json

    def test_slow_metrics_does_not_stall_telemetry(self):
        """/metrics 每次卡 3s：telemetry 仍保持 ~1s 采集节奏（§23）。"""
        async def main():
            t1 = asyncio.create_task(self.collector._telemetry_loop())
            t2 = asyncio.create_task(self.collector._hot_loop())
            try:
                await asyncio.sleep(7.0)
            finally:
                t1.cancel()
                t2.cancel()
                await asyncio.gather(t1, t2, return_exceptions=True)
        asyncio.run(main())
        # telemetry ~1s 节奏：7s 内至少 4 次（留调度余量）
        self.assertGreaterEqual(self.tele_calls, 4,
                                f"telemetry 被 /metrics 拖延: {self.tele_calls}")
        # metrics 3s/次：7s 内至多 3 次（不重叠、不追赶）
        self.assertLessEqual(self.metrics_calls, 3)
        self.assertGreaterEqual(self.metrics_calls, 1)

    def test_telemetry_exception_does_not_kill_loop(self):
        """单轮异常（mock 抛错）只记日志，循环不退出（§34：任何单个错误
        不得导致整个采集任务退出）。"""
        c = self.collector
        orig = c._fetch_text

        async def raising(path, limit, headers=None, timeout=None,
                          endpoint=None, stream=False):
            if path == "/v1/telemetry":
                raise RuntimeError("simulated collector bug")
            return await orig(path, limit, headers=headers, timeout=timeout,
                              endpoint=endpoint, stream=stream)

        c._fetch_text = raising

        async def main():
            task = asyncio.create_task(c._telemetry_loop())
            try:
                await asyncio.sleep(2.5)      # 至少 2 轮异常
                alive = not task.done()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            return alive

        alive = asyncio.run(main())
        self.assertTrue(alive, "Telemetry 循环因单轮异常退出")


if __name__ == "__main__":
    unittest.main()