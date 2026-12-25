"""1.6 项1-4/6：Strata 采集链可靠性 + 热生效测试。

覆盖任务书 1.6 的特别场景：
- 项1：服务切换代际隔离（A pending 按旧身份冲刷 / B 缓存身份失效 /
  C server_identity 可区分 / D 在途旧代结果丢弃）+ 能力退避跳过≠失败；
- 项2：超时跟随 llama_server.timeout_seconds（_t_hot/_t_cold 下限）+
  错误分类细分（connect/read/write/pool timeout）+ 探测诊断字段；
- 项3：状态机一致性（陈旧 status.busy 不钉住 busy；telemetry 权威活动）；
- 项4：新鲜度三时刻（尝试/成功/落库——写失败不推进 persisted）；
- 项6：poll_interval 热生效（strata 与 llama 侧 set_interval 重锚路径）。

在项目根目录运行：
    python -m unittest discover -s tests -p "test_strata_reliability_160.py"
"""

import asyncio
import os
import unittest

import httpx

from collector import MetricsCollector
from configutil import make_config
from db import Database
from endpoint_state import (
    CAPABILITY_RETRY_SECONDS,
    ERR_CONNECT_TIMEOUT,
    ERR_POOL_TIMEOUT,
    ERR_READ_TIMEOUT,
    ERR_TEMP,
    ERR_TIMEOUT,
    ERR_UNREACHABLE,
    ERR_UNSUPPORTED,
    ERR_WRITE_TIMEOUT,
    EndpointRegistry,
    EndpointState,
    classify_exception,
    classify_http_status,
)
from strata_collector import COLD_TIMEOUT, STATE_BUSY, STATE_READY
from strata_parser import counter_state_key, server_identity
from test_strata_collector import StrataCollectorTestBase, loadj


class ServerIdentityTests(unittest.TestCase):
    """项1 场景C：来源身份必须可区分（Counter Baseline 隔离键）。"""

    def test_root_path_keeps_legacy_identity(self):
        # root path 保持 host:port 旧格式（兼容存量 DB 键）
        self.assertEqual(server_identity("http://127.0.0.1:9091"),
                         "127.0.0.1:9091")
        self.assertEqual(server_identity("http://127.0.0.1:9091/"),
                         "127.0.0.1:9091")

    def test_default_ports(self):
        self.assertEqual(server_identity("http://example.com"), "example.com:80")
        self.assertEqual(server_identity("https://example.com"), "example.com:443")

    def test_non_root_base_path_distinguished(self):
        # 1.6 项1：同 host:port 不同 base path 的多服务身份必须不同
        a = server_identity("http://127.0.0.1:9091/strata")
        b = server_identity("http://127.0.0.1:9091/other")
        root = server_identity("http://127.0.0.1:9091")
        self.assertEqual(a, "127.0.0.1:9091/strata")
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, root)

    def test_unparseable_never_raises(self):
        self.assertIsInstance(server_identity("not a url"), str)
        self.assertIsInstance(server_identity(""), str)

    def test_counter_state_key_namespaced(self):
        self.assertEqual(
            counter_state_key("127.0.0.1:9091", "prompt_tokens"),
            "strata:127.0.0.1:9091:prompt_tokens")


class ServiceSwitchIsolationTests(StrataCollectorTestBase):
    """项1 场景A/B/D：服务切换的代际隔离与缓存身份。"""

    def _switch_to(self, url: str):
        cfg2 = make_config(url=url, poll_interval=2.0)
        cfg2.llama_server.provider = "strata"
        self.collector.apply_config_update(cfg2, ["llama_server.url"])

    def test_switch_flushes_pending_with_old_server_id(self):
        # 场景A：旧服务未落库样本按旧身份冲刷，不静默丢失、不错误归属
        captured = []
        orig = self.collector._persist_valid_sample

        def spy(*a, **k):
            captured.append((a, k))
            return orig(*a, **k)

        self.collector._persist_valid_sample = spy
        self.run_round()
        self.assertTrue(captured, "首轮应落库一个样本")
        a, _ = captured[-1]
        captured.clear()
        epoch0 = self.collector._epoch
        # 合成旧服务 pending（6 元组，sid=旧身份）
        self.collector._pending_sample = (a[0], a[1], a[2], a[3],
                                          "old-svc:9091", epoch0)
        self._switch_to("http://127.0.0.1:9092")
        self.assertEqual(self.collector.server_id, "127.0.0.1:9092")
        self.assertEqual(len(captured), 1, "切换应冲刷且仅冲刷一次 pending")
        self.assertEqual(captured[0][1].get("server_id"), "old-svc:9091")
        self.assertIsNone(self.collector._pending_sample)
        self.assertEqual(self.collector._epoch, epoch0 + 1)
        self.assertFalse(self.collector._state_loaded)

    def test_switch_resets_health_and_freshness(self):
        # 场景A：端点失败史/离线连击/新鲜度/能力缓存全部归零
        self.run_round()
        self.set_endpoint("/metrics", "", ok=False)
        self.run_round()
        st = self.collector.endpoints.get("metrics")
        self.assertGreaterEqual(st.consecutive_failures, 1)
        self.assertEqual(self.collector._offline_streak, 1)
        self._switch_to("http://127.0.0.1:9092")
        st2 = self.collector.endpoints.get("metrics")
        self.assertEqual(st2.consecutive_failures, 0)
        self.assertIsNone(st2.last_error)
        self.assertEqual(self.collector._offline_streak, 0)
        self.assertIsNone(self.collector.sample_timestamp)
        self.assertEqual(self.collector.endpoint_ok, {})

    def test_old_generation_result_discarded(self):
        # 场景D：请求期间服务切换——旧代结果不进内存态/pending
        real = self.collector._fetch_text

        async def fetch_then_switch(path, limit, headers=None,
                                    timeout=None, endpoint=None):
            result = await real(path, limit, headers=headers,
                                timeout=timeout, endpoint=endpoint)
            self.collector._epoch += 1  # 模拟请求在途时发生服务切换
            return result

        self.collector._fetch_text = fetch_then_switch
        asyncio.run(self.collector._hot_round())
        self.assertIsNone(self.collector.sample_timestamp)
        self.assertIsNone(self.collector._pending_sample)

    def test_requests_cache_hit_and_identity(self):
        # 项5/项1 场景B + 1.6 项3：缓存身份键=(server_id, metrics_rel_path, epoch)；TTL 内命中
        self.set_endpoint("/metrics?requests=all", loadj("metrics_idle.json"))
        _entries, ok = asyncio.run(self.collector.fetch_all_requests())
        self.assertTrue(ok)
        cache = self.collector._requests_all_cache
        self.assertIsNotNone(cache)
        self.assertEqual(cache[0], (self.collector.server_id,
                                    self.collector.metrics_rel_path,
                                    self.collector._epoch))
        calls = []
        real = self.collector._fetch_json

        async def counting(path, limit, timeout=None, endpoint=None):
            calls.append(path)
            return await real(path, limit, timeout=timeout, endpoint=endpoint)

        self.collector._fetch_json = counting
        _e2, ok2 = asyncio.run(self.collector.fetch_all_requests())
        self.assertTrue(ok2)
        self.assertEqual(calls, [], "TTL 内第二次调用应命中缓存")

    def test_url_switch_invalidates_requests_cache(self):
        self.set_endpoint("/metrics?requests=all", loadj("metrics_idle.json"))
        asyncio.run(self.collector.fetch_all_requests())
        self.assertIsNotNone(self.collector._requests_all_cache)
        self._switch_to("http://127.0.0.1:9092")
        self.assertIsNone(self.collector._requests_all_cache)

    def test_metrics_path_change_invalidates_requests_cache(self):
        # 项5：metrics_path 变化——旧路径的 requests=all 缓存立即失效
        self.set_endpoint("/metrics?requests=all", loadj("metrics_idle.json"))
        asyncio.run(self.collector.fetch_all_requests())
        self.assertIsNotNone(self.collector._requests_all_cache)
        cfg2 = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg2.llama_server.provider = "strata"
        cfg2.llama_server.metrics_path = "/strata/metrics"
        self.collector.apply_config_update(cfg2, ["llama_server.metrics_path"])
        self.assertIsNone(self.collector._requests_all_cache)

    def test_scenarioD_mid_switch_result_not_cached(self):
        # 场景D：fetch 在途时切换——旧身份结果不写入新服务缓存
        self.set_endpoint("/metrics?requests=all", loadj("metrics_idle.json"))
        real = self.collector._fetch_json

        async def fetch_then_switch(path, limit, timeout=None, endpoint=None):
            result = await real(path, limit, timeout=timeout, endpoint=endpoint)
            self.collector.server_id = "switched:123"  # 请求在途时切换
            return result

        self.collector._fetch_json = fetch_then_switch
        entries, ok = asyncio.run(self.collector.fetch_all_requests())
        # 修复#3 后语义：fetch 在途时身份变化 -> 旧代结果整体丢弃
        # （不再返回 ok=True 的旧代数据让调用方按新身份标注）
        self.assertFalse(ok)
        self.assertEqual(entries, [])
        self.assertIsNone(self.collector._requests_all_cache)


class TimeoutConfigTests(StrataCollectorTestBase):
    """项2：超时跟随用户配置 + 错误分类细分 + 探测诊断。"""

    def test_hot_round_timeout_follows_config(self):
        recorded = []
        real = self.collector._fetch_text

        async def spy(path, limit, headers=None, timeout=None, endpoint=None):
            recorded.append((endpoint, timeout))
            return await real(path, limit, headers=headers,
                              timeout=timeout, endpoint=endpoint)

        self.collector._fetch_text = spy
        cfg2 = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg2.llama_server.provider = "strata"
        cfg2.llama_server.timeout_seconds = 7.5
        self.collector.apply_config_update(cfg2, ["llama_server.timeout_seconds"])
        self.assertEqual(self.collector._t_hot, 7.5)
        asyncio.run(self.collector._hot_round())
        self.assertIn(("metrics", 7.5), recorded)

    def test_cold_timeout_floor(self):
        # COLD 超时= max(T, COLD_TIMEOUT)：用户调小配置不使慢速端点更紧
        self.collector.timeout = 2.0
        self.assertEqual(self.collector._t_cold, COLD_TIMEOUT)
        self.collector.timeout = 9.0
        self.assertEqual(self.collector._t_cold, 9.0)


class ErrorClassificationTests(unittest.TestCase):
    """项2/项7：异常与状态码分类（仅诊断展示，重试语义不变）。"""

    def test_timeout_stages_subclassified(self):
        self.assertEqual(classify_exception(httpx.ConnectTimeout("x")),
                         ERR_CONNECT_TIMEOUT)
        self.assertEqual(classify_exception(httpx.ReadTimeout("x")),
                         ERR_READ_TIMEOUT)
        self.assertEqual(classify_exception(httpx.WriteTimeout("x")),
                         ERR_WRITE_TIMEOUT)
        self.assertEqual(classify_exception(httpx.PoolTimeout("x")),
                         ERR_POOL_TIMEOUT)
        self.assertEqual(classify_exception(httpx.TimeoutException("x")),
                         ERR_TIMEOUT)

    def test_network_errors_unreachable(self):
        self.assertEqual(classify_exception(httpx.ConnectError("x")),
                         ERR_UNREACHABLE)

    def test_http_status_classification(self):
        self.assertEqual(classify_http_status(404), ERR_UNSUPPORTED)
        self.assertEqual(classify_http_status(408), ERR_TIMEOUT)
        self.assertEqual(classify_http_status(503), ERR_TEMP)
        self.assertEqual(classify_http_status(None), ERR_UNREACHABLE)


class EndpointStateDiagnosticsTests(unittest.TestCase):
    """项2 诊断：next_probe_at / effective_timeout_s / reset_health。"""

    def test_probe_diagnostics_and_reset(self):
        st = EndpointState("metrics")
        st.effective_timeout_s = 3.0
        st.record_failure(100.0, 50.0, "unsupported")
        self.assertEqual(st.consecutive_failures, 1)
        self.assertFalse(st.available)
        # 能力型错误：下一次探测 = 最近尝试(wall) + CAPABILITY_RETRY_SECONDS
        self.assertEqual(st.next_probe_at(), 100.0 + CAPABILITY_RETRY_SECONDS)
        self.assertFalse(st.should_poll(55.0))
        self.assertTrue(st.should_poll(66.0))
        st.probe_interval_s = 10.0
        st.record_success(200.0, 150.0)
        self.assertEqual(st.consecutive_failures, 0)
        self.assertEqual(st.next_probe_at(), 210.0)
        st.record_failure(300.0, 250.0, "unsupported")
        # 能力节流优先于 probe_interval
        self.assertEqual(st.next_probe_at(), 315.0)
        d = st.to_dict(400.0)
        self.assertIn("next_probe_at", d)
        self.assertIn("effective_timeout_s", d)
        st.reset_health()
        self.assertEqual(st.consecutive_failures, 0)
        self.assertIsNone(st.last_error)
        self.assertIsNone(st.next_probe_at())
        self.assertFalse(st.available)
        self.assertEqual(st.probe_interval_s, 10.0)   # 调度层属性保留
        self.assertIsNone(st.effective_timeout_s)     # fetch 层注入清空

    def test_registry_reset(self):
        reg = EndpointRegistry()
        a = reg.get("metrics")
        b = reg.get("status")
        a.record_failure(1.0, 1.0, "unsupported")
        b.record_failure(2.0, 2.0, "timeout")
        reg.reset()
        self.assertEqual(a.consecutive_failures, 0)
        self.assertEqual(b.consecutive_failures, 0)
        self.assertIsNone(a.last_error)


class CapabilitySkipTests(StrataCollectorTestBase):
    """项1 要求9：能力退避期间的跳过≠失败。"""

    def test_capability_backoff_skip_not_counted_as_failure(self):
        self.run_round()  # 在线基线
        st = self.collector.endpoints.get("metrics")
        # 手动注入能力型错误（等价 /metrics 返回 404/501）
        self.collector._record_endpoint(
            "metrics", self.clock.now(), self.clock.monotonic(), "unsupported")
        self.assertEqual(st.consecutive_failures, 1)
        skipped = st.skipped_polls
        snap = self.run_round(advance=2.0)  # 15s 节流窗内 -> 跳过
        self.assertGreater(st.skipped_polls, skipped)
        self.assertEqual(st.consecutive_failures, 1, "跳过不得计为失败")
        self.assertEqual(self.collector._offline_streak, 0, "跳过不得判离线")
        self.assertTrue(snap.get("online"), "跳过轮保留在线表现")
        snap2 = self.run_round(advance=16.0)  # 退避到期 -> 重探成功
        self.assertEqual(st.consecutive_failures, 0)
        self.assertTrue(snap2.get("online"))


class StaleStatusBusyTests(StrataCollectorTestBase):
    """项3：状态机一致性——活动判定单一来源，陈旧信号不钉住状态。"""

    def test_stale_status_busy_does_not_pin_busy(self):
        self.set_endpoint("/status", loadj("status_busy.json"))
        self.run_round()
        # 新鲜 status.busy=true：照常钉住 busy（对照组）
        self.assertEqual(self.collector.server_state, STATE_BUSY)
        # status 变陈旧（端点不可用/不再更新）+ telemetry 权威空闲
        st = self.collector.endpoints.get("status")
        st.available = False
        st.last_attempt_mono = None
        # 真实遥测 work.active 是整数计数（_num_nonneg 拒绝 bool——
        # False 会丢失 telemetry 空闲证据，queued 判定被陈旧值干扰）
        self.collector._telemetry = {"work": {"active": 0}}
        self.collector._telemetry_received_mono = self.clock.monotonic()
        asyncio.run(self.collector._hot_round())
        self.assertEqual(self.collector.server_state, STATE_READY,
                         "陈旧 status.busy 不得长期钉住 busy")
        act = self.collector._last_activity or {}
        self.assertIs(act.get("active"), False)
        self.assertIn("telemetry", act.get("source") or "")

    def test_telemetry_active_overrides_idle_status(self):
        # telemetry 权威活动信号优先于空闲 status
        self.collector._telemetry = {"work": {"active": 2}}
        self.collector._telemetry_received_mono = self.clock.monotonic()
        self.run_round()
        self.assertEqual(self.collector.server_state, STATE_BUSY)
        act = self.collector._last_activity or {}
        self.assertIs(act.get("active"), True)
        self.assertIn("telemetry.work.active", act.get("source") or "")


class FreshnessTests(StrataCollectorTestBase):
    """项4：新鲜度三时刻——尝试/成功/落库语义各异，写失败不推进。"""

    def test_freshness_three_moments(self):
        self.run_round()
        now = self.clock.now()
        p = self.collector.realtime_payload()["freshness"]
        self.assertEqual(p["last_attempt_at"], now)
        self.assertEqual(p["last_success_at"], now)
        self.assertEqual(p["sample_timestamp"], now)
        self.assertEqual(p["last_persisted_at"], now, "同轮落库成功即推进")

    def test_persist_failure_does_not_advance_persisted_at(self):
        self.run_round()
        self.collector.last_persisted_at = 12345.0

        def boom(*a, **k):
            raise RuntimeError("db down")

        self.collector._persist_valid_sample = boom
        self.run_round()
        now = self.clock.now()
        p = self.collector.realtime_payload()["freshness"]
        self.assertEqual(p["last_attempt_at"], now)
        self.assertEqual(p["last_success_at"], now)
        self.assertEqual(p["last_persisted_at"], 12345.0, "写失败不推进")

    def test_diagnostics_lists_nine_endpoints(self):
        self.run_round()
        d = self.collector.realtime_payload()["diagnostics"]["source"]
        for name in ("metrics", "telemetry", "slots", "status", "health",
                     "prometheus", "v1status", "props", "models"):
            self.assertIn(name, d)


class IntervalHotReloadTests(StrataCollectorTestBase):
    """项6：poll_interval 热生效（strata 侧 + llama 侧 set_interval 路径）。"""

    def test_strata_interval_update_propagates(self):
        cfg2 = make_config(url="http://127.0.0.1:9091", poll_interval=5.0)
        cfg2.llama_server.provider = "strata"
        self.collector.apply_config_update(cfg2,
                                           ["llama_server.poll_interval_seconds"])
        self.assertEqual(self.collector.interval, 5.0)
        self.assertEqual(self.collector._gaps.interval, 5.0)
        # run() 未启动：_scheds 为空 -> 跳过 set_interval，不抛异常

    def test_llama_interval_update_without_started_scheduler(self):
        # llama 侧：_warm_sched 未创建（start() 前）时热更不得崩溃；
        # interval/_gaps.interval 同步推进（set_interval 重锚在 start() 后生效）
        c = MetricsCollector(make_config(poll_interval=60.0),
                             Database(os.path.join(self.tmp.name, "llama.db")))
        try:
            self.assertEqual(c.interval, 60.0)
            self.assertIsNone(c._warm_sched)
            cfg2 = make_config(poll_interval=2.0)
            c.apply_config_update(cfg2, ["llama_server.poll_interval_seconds"])
            self.assertEqual(c.interval, 2.0)
            self.assertEqual(c._gaps.interval, 2.0)
        finally:
            c.db.close()


class RequestCountsConsistencyTests(StrataCollectorTestBase):
    """1.6 阶段六：处理中/等待请求数统一口径。

    _request_counts() 首选 telemetry work.active/queued（新鲜时），回退
    live running/waiting；live_row 与 _online_snapshot 共用。旧实现快照
    只读 live，与采样路径分叉——生成期间 /api/runtime、/api/overview 与
    性能页 KPI（perfProcessing/perfQueued）读到过期 0（采样侧正确、
    展示侧不同源）。
    """

    def test_snapshot_prefers_fresh_telemetry_work_counts(self):
        # telemetry 新鲜时 work.active/queued 优先——不得读过期的 live 0/0
        self.run_round()  # 在线基线
        self.collector.live = {"running": 0, "waiting": 0}
        self.collector._telemetry = {"work": {"active": 2, "queued": 1}}
        self.collector._telemetry_received_mono = self.clock.monotonic()
        snap = self.collector._online_snapshot(None)
        self.assertEqual(snap["requests_processing"], 2)
        self.assertEqual(snap["requests_deferred"], 1)

    def test_request_counts_falls_back_to_live_when_stale_or_missing(self):
        self.run_round()
        self.collector.live = {"running": 7, "waiting": 3}
        self.collector._telemetry = {"work": {"active": 5, "queued": 5}}
        self.collector._telemetry_received_mono = self.clock.monotonic()
        self.assertEqual(self.collector._request_counts(), (5, 5))
        # 过期（越过 TELEMETRY_FRESH_TTL=5s）-> 回退 live
        self.collector._telemetry_received_mono = self.clock.monotonic() - 999.0
        self.assertEqual(self.collector._request_counts(), (7, 3))
        # telemetry 完全缺失 -> 同样回退 live
        self.collector._telemetry = None
        self.collector._telemetry_received_mono = None
        self.assertEqual(self.collector._request_counts(), (7, 3))

    def test_snapshot_telemetry_priority_end_to_end(self):
        # 完整轮询轮：last_snapshot 与采样路径同源（telemetry 优先）
        self.run_round()
        self.collector._telemetry = {"work": {"active": 2, "queued": 1}}
        self.collector._telemetry_received_mono = self.clock.monotonic()
        snap = self.run_round(advance=2.0)
        self.assertEqual(snap["requests_processing"], 2)
        self.assertEqual(snap["requests_deferred"], 1)

    def test_request_counts_respects_presence_flags(self):
        # v1.7.0 ④：parser 输出缺失 running/waiting（has_*=False）且
        # Telemetry 不可用 → (None, None)——不得补 0 把"未知"伪装成"真 0"
        self.run_round()
        self.collector._telemetry = None
        self.collector._telemetry_received_mono = None
        self.collector.live = {"state": "idle", "running": 0, "waiting": 0,
                               "has_running": False, "has_waiting": False}
        self.assertEqual(self.collector._request_counts(), (None, None),
                         "字段未上报 → (None, None) 未知")
        # 显式报告 0（has_*=True）→ 真 0 照常透传
        self.collector.live = {"state": "idle", "running": 0, "waiting": 0,
                               "has_running": True, "has_waiting": True}
        self.assertEqual(self.collector._request_counts(), (0, 0))
        # 无标志的原始 dict → 按键存在性判定（旧行为不变，兼容测试直赋）
        self.collector.live = {"running": 7, "waiting": 3}
        self.assertEqual(self.collector._request_counts(), (7, 3))
        self.collector.live = {"state": "idle"}
        self.assertEqual(self.collector._request_counts(), (None, None))
        # Telemetry 新鲜时优先于标志（work 计数仍在 → 照常采用）
        self.collector.live = {"state": "idle", "running": 0, "waiting": 0,
                               "has_running": False, "has_waiting": False}
        self.collector._telemetry = {"work": {"active": 2, "queued": 1}}
        self.collector._telemetry_received_mono = self.clock.monotonic()
        self.assertEqual(self.collector._request_counts(), (2, 1))


if __name__ == "__main__":
    unittest.main()
