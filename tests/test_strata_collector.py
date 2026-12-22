"""strata_collector.py 单元测试（1.3.0）。

在项目根目录运行：
    python -m unittest discover -s tests

模式：monkeypatch _fetch_text/_fetch_json 注入 fixture（无真实网络）；
FakeClock 控制时间；临时 SQLite 数据库。
"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from clock import FakeClock
from configutil import make_config
from db import Database
from strata_collector import (
    STATE_BUSY,
    STATE_LOADING,
    STATE_READY,
    STATE_WAITING,
    StrataCollector,
)

FIX = Path(__file__).resolve().parent / "fixtures" / "strata"
T0 = 1_700_000_000.0


def loadj(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class StrataCollectorTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(
            os.path.join(self.tmp.name, "strata.db"),
            wal=True,
            retention_seconds=48 * 3600,
        )
        self.clock = FakeClock(T0)
        self.cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        self.cfg.llama_server.provider = "strata"
        self.collector = StrataCollector(self.cfg, self.db, clock=self.clock)
        # 端点 -> (text, ok) 的脚本表（默认全可用）
        self._endpoints = {}
        for path, name in (
            ("/metrics", "metrics_idle.json"),
            ("/status", "status_idle.json"),
            ("/slots", "slots.json"),
            ("/health", "health_ok.json"),
            ("/props", "props.json"),
            ("/v1/models", "models.json"),
        ):
            self._set_endpoint_default(path, name)
        self._install_mocks()

    def tearDown(self):
        loop = getattr(self, "_round_loop", None)
        if loop is not None and not loop.is_closed():
            loop.close()
        self.db.close()
        self.tmp.cleanup()

    def _set_endpoint_default(self, path: str, name: str):
        text = json.dumps(loadj(name))
        self._endpoints[path] = (lambda t=text: (t, True))

    def set_endpoint(self, path: str, payload, ok: bool = True):
        if isinstance(payload, dict) or isinstance(payload, list):
            text = json.dumps(payload)
        else:
            text = payload
        self._endpoints[path] = (lambda t=text, o=ok: (t, o))

    def set_endpoint_raw(self, path: str, text: str, ok: bool = True):
        self._endpoints[path] = (lambda t=text, o=ok: (t, o))

    def _install_mocks(self):
        # 1.3.3：_fetch_text/_fetch_json 新签名（timeout/endpoint 分端点超时 +
        # 错误分类），返回 (text, ok, error) 三元组；同步更新 EndpointState
        #（health_fresh / should_poll 等依赖它，与真实 _fetch_* 行为一致）
        def _record(endpoint, ok, err):
            if endpoint:
                self.collector._record_endpoint(
                    endpoint, self.clock.now(), self.clock.monotonic(),
                    None if ok else err)

        async def fetch_text(path, limit, headers=None, timeout=None, endpoint=None):
            fn = self._endpoints.get(path)
            if fn is None:
                _record(endpoint, False, "unreachable")
                return None, False, "unreachable"
            text, ok = fn()
            _record(endpoint, ok, "temporarily_unavailable" if not ok else None)
            return text, ok, None

        async def fetch_json(path, limit, timeout=None, endpoint=None):
            text, ok, err = await fetch_text(path, limit, timeout=timeout,
                                             endpoint=endpoint)
            if not ok or text is None:
                return None, False, err
            try:
                payload = json.loads(text)
                return payload, True, None
            except Exception:
                _record(endpoint, False, "invalid_response")
                return None, False, "invalid_response"

        self.collector._fetch_text = fetch_text
        self.collector._fetch_json = fetch_json

    def run_round(self, advance: float = 2.0) -> dict:
        self.clock.advance(advance)
        # 复用同一事件循环：10000 批随机对账需连续 2000 轮，asyncio.run 每轮
        # 新建 ProactorEventLoop，其 self-pipe socketpair 在 Windows 上耗尽
        # Winsock 缓冲（WinError 10055）。复用循环避免 2000 次 socketpair，
        # 不改变采集语义。
        loop = getattr(self, "_round_loop", None)
        if loop is None or loop.is_closed():
            loop = asyncio.new_event_loop()
            self._round_loop = loop
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(self.collector.collect_once())


class PerfIdentitySwitchTests(StrataCollectorTestBase):
    """1.6 #4：服务身份切换后重建 perf 归属基线（同指纹不得跨库混算）。

    根因：apply_config_update 只换 server_id，_perf_last_fp/_perf_last_pid/
    _perf_event_seen/_perf_queue 不重置——新服务与旧服务同指纹时被误判
    "配置未变"，不建档案、不发 startup 事件，新请求全部落 profile_id=null。
    """

    def _sample(self, spec=2, at=None, rid=None):
        return {"engine": {"model": "example", "kv": "int8", "spec": spec,
                           "context": 1048576},
                "requests": [] if rid is None else
                [{"id": rid, "time": at, "duration_s": 1, "output_tokens": 90}]}

    def _switch(self, port=9092):
        cfg = make_config(url=f"http://127.0.0.1:{port}", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        self.collector.apply_config_update(cfg, ["llama_server.url"])

    def test_server_switch_rebuilds_perf_baseline(self):
        t = self.clock.now()
        self.collector._persist_perf(self._sample(2), t)
        old_sid = self.collector.server_id
        self._switch()
        self.assertNotEqual(old_sid, self.collector.server_id)
        # 新服务首观测：同指纹必须建出自己的档案 + startup 事件
        self.collector._persist_perf(self._sample(2), t + 10)
        self.collector._persist_perf(self._sample(2, t + 11, "r1"), t + 15)
        profiles = self.db.list_perf_configs(self.collector.server_id)
        self.assertEqual(len(profiles), 1, "新服务必须有自己的档案")
        rows = self.db.get_perf_requests(self.collector.server_id, None, None, 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["profile_id"], profiles[0]["id"])
        events = self.db.get_perf_config_events(self.collector.server_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source"], "startup")
        # 旧服务的档案原封不动（first_seen 不被新观测推后）
        old_profiles = self.db.list_perf_configs(old_sid)
        self.assertEqual(len(old_profiles), 1)
        self.assertAlmostEqual(old_profiles[0]["first_seen"], t)

    def test_late_response_before_switch_stays_unknown(self):
        t = self.clock.now()
        self.collector._persist_perf(self._sample(2), t)
        self._switch()
        self.collector._persist_perf(self._sample(2), t + 10)  # 新档案 first_seen=t+10
        # 旧响应晚到：请求开始于切换前（t+5）、落库在切换后——新服务上
        # 没有任何证据，必须标 unknown（None），不得错归旧档案
        self.collector._persist_perf(self._sample(2, t + 5, "old1"), t + 12)
        rows = self.db.get_perf_requests(self.collector.server_id, None, None, 10)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(
            rows[0]["profile_id"],
            "新服务上无证据的请求应标为未知，而不是归到旧档案")


class PersistenceTests(StrataCollectorTestBase):
    def test_baseline_first_round_writes_state(self):
        snap = self.run_round()
        self.assertTrue(snap["online"])
        state = self.db.get_state()
        prefix = "strata:127.0.0.1:9091:"
        keys = [k for k in state if k.startswith(prefix)]
        self.assertIn(prefix + "totals.prompt_tokens", keys)
        self.assertIn(prefix + "totals.since", keys)
        self.assertEqual(state[prefix + "totals.prompt_tokens"], 9080209.0)
        # live 行写入（首轮 delta=0）
        live = self.db.get_latest_live_sample()
        self.assertIsNotNone(live)
        self.assertEqual(live["prompt_delta"], 0)

    def test_daily_source_rows(self):
        self.run_round()
        # 无变化 delta：daily 行应存在（0 增量）——统一汇总与来源明细同事务
        self.run_round()
        by_source = self.db.get_daily_usage_by_source()
        self.assertTrue(any(
            r["provider"] == "strata" and r["server_id"] == "127.0.0.1:9091"
            for r in by_source
        ))
        daily = self.db.get_daily_usage()
        self.assertEqual(len(by_source), len(daily))  # 同事务写入，行数一致

    def test_delta_round_updates_daily(self):
        # §12-R2：剥离 requests 键 → 能力关（旧 Strata/llama 形态），钉扎 delta 路径
        idle_noreq = {k: v for k, v in loadj("metrics_idle.json").items()
                      if k != "requests"}
        self.set_endpoint("/metrics", idle_noreq)
        self.run_round()
        # 第二轮：totals 前进（包进完整 /metrics 文档）
        new_totals = dict(loadj("metrics_epoch_change.json")["totals"])
        new_totals["since"] = loadj("metrics_idle.json")["totals"]["since"]  # 同 epoch
        self.set_endpoint("/metrics", {**idle_noreq, "totals": new_totals})
        self.run_round()
        daily = self.db.get_daily_usage()
        row = [r for r in daily if r["date"]]
        self.assertTrue(row)
        r = row[-1]
        # Δprompt_total = 2634494, Δreused = 2630882 -> new_prompt = 3612
        self.assertEqual(r["prompt_tokens"], 3612)
        self.assertEqual(r["cached_tokens"], 2630882)
        self.assertEqual(r["output_tokens"], 6907)

    def test_invalid_sample_keeps_baseline(self):
        self.run_round()
        self.set_endpoint("/metrics", loadj("metrics_invalid_reused_gt_prompt.json"))
        snap = self.run_round()
        self.assertFalse(snap.get("_valid", True))
        state = self.db.get_state()
        key = "strata:127.0.0.1:9091:totals.prompt_tokens"
        self.assertEqual(state[key], 9080209.0)  # 保持旧 baseline

    def test_epoch_change_event_and_baselines(self):
        self.run_round()
        self.set_endpoint("/metrics", loadj("metrics_epoch_change.json"))
        self.run_round()
        state = self.db.get_state()
        key = "strata:127.0.0.1:9091:totals.prompt_tokens"
        self.assertEqual(state[key], 11714703.0)  # 新周期 baseline
        events = self.db.get_events_range(limit=50)
        self.assertTrue(any(e["event_type"] == "strata_instance_changed" for e in events))

    def test_offline_round_opens_gap(self):
        self.run_round()
        self.set_endpoint("/metrics", None, ok=False)
        snap = self.run_round()
        # 1.3.1 容忍：单次失败保留上次数据（online 保持 True），但缺口立即开启
        self.assertTrue(snap["online"])
        open_gap = self.collector.open_gap_property()
        self.assertIsNotNone(open_gap)
        self.assertEqual(open_gap["reason"], "server_offline")
        # 连续 >=5 次失败才切离线表现
        for _ in range(4):
            self.run_round(advance=1)
            snap = self.collector.last_snapshot
        self.assertFalse(snap["online"])
        # 恢复后缺口关闭并落库
        self.set_endpoint("/metrics", loadj("metrics_idle.json"))
        self.run_round(advance=10)
        gaps = self.db.get_gaps_range(limit=10)
        self.assertTrue(any(g["reason"] == "server_offline" for g in gaps))


class StateMachineTests(StrataCollectorTestBase):
    def test_ready_when_idle(self):
        self.run_round()
        self.assertEqual(self.collector.server_state, STATE_READY)

    def test_busy_when_generating(self):
        self.set_endpoint("/metrics", loadj("metrics_generating.json"))
        self.set_endpoint("/status", loadj("status_busy.json"))
        self.run_round()
        self.assertEqual(self.collector.server_state, STATE_BUSY)
        self.assertTrue(self.collector.live["busy"])

    def test_loading_when_health_loaded_false(self):
        self.set_endpoint("/health", loadj("health_loading.json"))
        self.run_round()
        self.assertEqual(self.collector.server_state, STATE_LOADING)

    def test_waiting_when_unreachable(self):
        for p in ("/metrics", "/status", "/slots", "/health", "/props", "/v1/models"):
            self.set_endpoint(p, None, ok=False)
        self.run_round()
        self.assertEqual(self.collector.server_state, STATE_WAITING)
        self.assertFalse(self.collector.last_snapshot["online"])

    def test_unreachable_after_online(self):
        self.run_round()
        for p in ("/metrics", "/status", "/slots", "/health", "/props", "/v1/models"):
            self.set_endpoint(p, None, ok=False)
        # 1.3.1 容忍：前 4 次失败状态机保持不变（不翻转）
        for _ in range(4):
            self.run_round()
            self.assertEqual(self.collector.server_state, STATE_READY)
        # 连续第 5 次失败才切 unreachable
        self.run_round()
        self.assertEqual(self.collector.server_state, "unreachable")

    def test_sleeping_from_props(self):
        self.set_endpoint("/props", loadj("props_sleeping.json"))
        self.run_round()
        self.assertEqual(self.collector.server_state, "sleeping")


class SnapshotShapeTests(StrataCollectorTestBase):
    def test_snapshot_has_strata_block(self):
        snap = self.run_round()
        self.assertEqual(snap["provider"], "strata")
        st = snap["strata"]
        self.assertEqual(st["state"], STATE_READY)
        self.assertEqual(st["state_label"], "就绪")
        self.assertEqual(st["model"], "qwen3.8-flash-next-unsloth-ud-q4_k_xl")
        self.assertEqual(st["context_window"], 262144.0)
        self.assertTrue(st["images_supported"])

    def test_tail_never_in_snapshot(self):
        self.set_endpoint("/status", loadj("status_busy.json"))
        self.set_endpoint("/metrics", loadj("metrics_generating.json"))
        snap = self.run_round()
        blob = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("这是模型正在生成的实际文本", blob)


class EventTests(StrataCollectorTestBase):
    def test_online_offline_events(self):
        self.run_round()
        self.set_endpoint("/metrics", None, ok=False)
        # 1.3.1 容忍：单次失败不记事件；连续第 5 次失败才记 strata_offline
        for i in range(5):
            snap = self.run_round()
            if i < 4:
                self.assertTrue(snap["online"], "容忍期内保持在线表现")
        events = self.db.get_events_range(limit=50)
        types = [e["event_type"] for e in events]
        self.assertIn("strata_offline", types)
        self.assertNotIn("strata_online", types)
        self.set_endpoint("/metrics", loadj("metrics_idle.json"))
        self.run_round()
        events = self.db.get_events_range(limit=50)
        types = [e["event_type"] for e in events]
        self.assertIn("strata_offline", types)
        self.assertIn("strata_online", types)
        # 来源标签
        self.assertTrue(all(e["source"] == "strata" for e in events
                            if e["event_type"] in ("strata_offline", "strata_online")))

    def test_model_loaded_event_on_transition(self):
        self.set_endpoint("/health", loadj("health_loading.json"))
        self.run_round()
        self.assertEqual(self.collector.server_state, STATE_LOADING)
        self.set_endpoint("/health", loadj("health_ok.json"))
        # health 每 HEALTH_EVERY(5) 轮探测一次：跑到第 6 轮触发重新探测
        for _ in range(5):
            self.run_round()
        events = self.db.get_events_range(limit=50)
        self.assertTrue(any(e["event_type"] == "strata_model_loaded" for e in events))


class PrivacyTests(StrataCollectorTestBase):
    def test_no_tail_or_chat_template_in_memory_state(self):
        self.set_endpoint("/status", loadj("status_busy.json"))
        self.set_endpoint("/metrics", loadj("metrics_generating.json"))
        self.run_round()
        blob = json.dumps({
            "live": self.collector.live,
            "engine": self.collector.engine_info,
            "model": self.collector.model_info,
            "requests": self.collector.recent_requests,
            "cc": self.collector.conversation_cache,
            "slots": self.collector._slots,
        }, ensure_ascii=False, default=str)
        self.assertNotIn("这是模型正在生成的实际文本", blob)
        self.assertNotIn("Jinja", blob)
        # model_path 完整本地路径不进内存快照
        self.assertNotIn("C:\\Users\\mixiaobu\\Models", blob)
        self.assertNotIn("C:/Users/mixiaobu/Models", blob)


class ApiSurfaceTests(StrataCollectorTestBase):
    def test_last_valid_property(self):
        self.assertIsNone(self.collector._last_valid)
        self.run_round()
        self.assertIsNotNone(self.collector._last_valid)

    def test_capabilities(self):
        self.run_round()
        self.assertEqual(self.collector.capabilities.get("request_history"), "supported")
        self.assertEqual(self.collector.capabilities.get("draft_position_statistics"), "unsupported")

    def test_server_id(self):
        self.assertEqual(self.collector.server_id, "127.0.0.1:9091")
        self.assertEqual(self.collector.metrics_url, "http://127.0.0.1:9091/metrics")


class StrataOfflineToleranceTests(StrataCollectorTestBase):
    """1.3.1：连续 <5 次 /metrics 抓取失败保留上次 live 数据与 server_state；
    连续 >=5 次才切离线；成功一次立即清零。"""

    def _fail_all(self):
        for p in ("/metrics", "/status", "/slots", "/health", "/props", "/v1/models"):
            self.set_endpoint(p, None, ok=False)

    def test_blip_keeps_live_and_state(self):
        snap0 = self.run_round()
        live0 = self.collector.live
        self._fail_all()
        # 单次失败：保留 live 数据 + ready 状态 + online 表现
        snap = self.run_round()
        self.assertTrue(snap["online"], "容忍期内保持在线表现")
        self.assertIs(self.collector.live, live0, "内存 live 必须保留（同一对象）")
        self.assertEqual(self.collector.server_state, STATE_READY)
        self.assertEqual(snap["requests_processing"],
                         snap0["requests_processing"],
                         "快照值必须保留上次（不为 0/None）")
        self.assertEqual(snap["strata"]["running"], snap0["strata"]["running"])

    def test_four_tolerated_fifth_flips_unreachable(self):
        self.run_round()
        self._fail_all()
        for i in range(1, 5):
            snap = self.run_round()
            self.assertTrue(snap["online"], f"第 {i} 次失败仍在容忍期")
            self.assertEqual(self.collector.server_state, STATE_READY,
                             "容忍期内状态机不翻转")
        snap = self.run_round()  # 第 5 次
        self.assertFalse(snap["online"])
        self.assertEqual(self.collector.server_state, "unreachable")

    def test_recovery_resets_streak(self):
        self.run_round()
        self._fail_all()
        for _ in range(3):
            self.run_round()
        # 恢复一次：计数清零，状态回 ready
        for p, name in (("/metrics", "metrics_idle.json"), ("/status", "status_idle.json"),
                        ("/slots", "slots.json"), ("/health", "health_ok.json"),
                        ("/props", "props.json"), ("/v1/models", "models.json")):
            self.set_endpoint(p, loadj(name))
        snap = self.run_round()
        self.assertTrue(snap["online"])
        self.assertEqual(self.collector.server_state, STATE_READY)
        self.assertEqual(self.collector._offline_streak, 0)

    def test_first_round_failure_waits_not_online(self):
        # 从未在线：首轮失败保持 waiting + 离线快照（不假装在线）
        self._fail_all()
        snap = self.run_round()
        self.assertFalse(snap["online"])
        self.assertEqual(self.collector.server_state, STATE_WAITING)


class MetricsPathTests(StrataCollectorTestBase):
    """1.6 审查修复：HOT 轮实际请求路径必须跟随 llama_server.metrics_path。

    旧版 _hot_round 硬编码 "/metrics"——配置 /strata/custom 后连接测试通过、
    正式采集却永远 404。这里用 _fetch_text 间谍断言真实请求路径（fake 按
    path 查表，等价于真实 HTTP 层 base_url + path 的请求目标）。
    """

    def _spy_paths(self):
        requested = []
        inner = self.collector._fetch_text

        async def spy(path, limit, headers=None, timeout=None, endpoint=None):
            requested.append(path)
            return await inner(path, limit, headers, timeout, endpoint)

        self.collector._fetch_text = spy
        return requested

    def _cfg_with_metrics_path(self, path):
        cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        cfg.llama_server.metrics_path = path
        return cfg

    def test_custom_metrics_path_is_requested(self):
        self.set_endpoint("/strata/custom", loadj("metrics_idle.json"))
        self.collector.apply_config_update(
            self._cfg_with_metrics_path("/strata/custom"),
            ["llama_server.metrics_path"])
        requested = self._spy_paths()
        self.run_round()
        self.assertIn("/strata/custom", requested)
        self.assertNotIn("/metrics", requested)

    def test_hot_reload_switches_metrics_path(self):
        self.set_endpoint("/strata/custom2", loadj("metrics_idle.json"))
        self.collector.apply_config_update(
            self._cfg_with_metrics_path("/strata/custom2"),
            ["llama_server.metrics_path"])
        requested = self._spy_paths()
        self.run_round()
        self.assertIn("/strata/custom2", requested)
        self.assertNotIn("/metrics", requested)

    def test_default_metrics_path_still_requested(self):
        # 默认 /metrics 行为不变（Strata 与 llama.cpp 兼容）
        requested = self._spy_paths()
        self.run_round()
        self.assertIn("/metrics", requested)

    def test_metrics_path_without_leading_slash_normalized(self):
        self.set_endpoint("/strata/m1", loadj("metrics_idle.json"))
        self.collector.apply_config_update(
            self._cfg_with_metrics_path("strata/m1"),
            ["llama_server.metrics_path"])
        requested = self._spy_paths()
        self.run_round()
        self.assertIn("/strata/m1", requested)


if __name__ == "__main__":
    unittest.main()
