"""1.6 重构阶段一 · llama.cpp 服务身份基线与新鲜度时刻测试。

覆盖（任务书阶段一 项1/2/3/4 的 llama 侧 + Strata flush 性能侧）：
- 项1：Counter baseline 按服务身份命名空间（llama:{identity}:{metric}）——
  A→B / A→B→A 切换、同身份重启 reset、存量裸键兼容、前缀过滤、
  切换时旧服务 pending 先按旧身份落库；
- 项2：四时刻（last_attempt/last_success/sample/persisted）推进、
  服务切换归零重置、/api/status 与 /api/overview 透传；
- 项3：llama 侧代际守卫——轮中换地址后旧身份在途样本不落库；
- 项4：Strata _flush_pending_sample 按旧身份落库性能数据
  （metrics=None 不落 perf；与 token 落库相互独立；同身份不跨归属）。

在项目根目录运行：
    python -m unittest discover -s tests
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from clock import FakeClock
from collector import MetricsCollector
from configutil import make_config
from db import Database
from metrics_parser import parse_metrics
from server import build_app
from strata_collector import StrataCollector

SAMPLE_FILE = Path(__file__).resolve().parent / "sample_metrics.txt"
T0 = 1_700_000_000.0
PROMPT_LINE = "llamacpp:prompt_tokens_total 168507"


def _text_with_prompt(value: int) -> str:
    text = SAMPLE_FILE.read_text(encoding="utf-8")
    return text.replace(PROMPT_LINE, f"llamacpp:prompt_tokens_total {value}")


class LlamaNamespaceTests(unittest.TestCase):
    """项1/3：llama.cpp baseline 命名空间与代际守卫。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "ns.db"),
                           wal=True, retention_seconds=172800)
        self.clock = FakeClock(T0)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _collector(self, url="http://127.0.0.1:9090", prompt=168507):
        cfg = make_config(url=url, poll_interval=2.0)
        c = MetricsCollector(cfg, self.db, clock=self.clock)
        text = _text_with_prompt(prompt)

        async def _fetch():
            return parse_metrics(text)

        async def _slots():
            return None

        c._fetch_parsed = _fetch
        c._fetch_slots = _slots
        return c

    def _daily_prompt_total(self):
        return sum(r["prompt_tokens"] for r in self.db.get_daily_usage())

    def test_switch_a_to_b_first_round_delta_zero(self):
        # A 采两轮（Counter 前进），B 首轮建立自己的 baseline：delta=0——
        # 不再混入 A 的计数器（1.5.x 共享裸键时 B 首轮会得 500000-169507）
        a = self._collector(prompt=168507)
        asyncio.run(a.collect_once())
        self.clock.advance(2.0)
        a2 = self._collector(prompt=169507)
        asyncio.run(a2.collect_once())
        self.assertEqual(self._daily_prompt_total(), 1000)

        self.clock.advance(2.0)
        b = self._collector(url="http://127.0.0.1:9092", prompt=500000)
        asyncio.run(b.collect_once())
        self.assertEqual(self._daily_prompt_total(), 1000)  # B 首轮 delta=0
        state = self.db.get_state()
        self.assertEqual(state["llama:127.0.0.1:9090:llamacpp:prompt_tokens_total"], 169507.0)
        self.assertEqual(state["llama:127.0.0.1:9092:llamacpp:prompt_tokens_total"], 500000.0)

    def test_switch_back_resumes_original_baseline(self):
        # A→B→A：回到 A 后从 A 的原 baseline 继续计增量
        # （1000 + 0 + 500 = 1500；若 A3 混入 B 的 baseline 会走 reset/负值）
        a = self._collector(prompt=168507)
        asyncio.run(a.collect_once())
        self.clock.advance(2.0)
        a2 = self._collector(prompt=169507)
        asyncio.run(a2.collect_once())
        self.clock.advance(2.0)
        b = self._collector(url="http://127.0.0.1:9092", prompt=500000)
        asyncio.run(b.collect_once())
        self.clock.advance(2.0)
        a3 = self._collector(prompt=170007)
        asyncio.run(a3.collect_once())
        self.assertEqual(self._daily_prompt_total(), 1500)  # 1000 + 0 + 500
        state = self.db.get_state()
        self.assertEqual(state["llama:127.0.0.1:9090:llamacpp:prompt_tokens_total"], 170007.0)

    def test_same_identity_restart_reset_event(self):
        # 同身份（同地址）服务重启：Counter 回退 -> counter_reset 事件 + 状态更新
        a = self._collector(prompt=168507)
        asyncio.run(a.collect_once())
        self.clock.advance(2.0)
        a2 = self._collector(prompt=500)
        asyncio.run(a2.collect_once())
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT details_json FROM monitor_events WHERE event_type='counter_reset'"
        ).fetchall()
        metrics = {json.loads(r[0]).get("metric") for r in rows}
        self.assertIn("llamacpp:prompt_tokens_total", metrics)
        state = self.db.get_state()
        self.assertEqual(state["llama:127.0.0.1:9090:llamacpp:prompt_tokens_total"], 500.0)

    def test_legacy_bare_keys_ignored_and_preserved(self):
        # 存量 1.5.x 库裸键（无身份前缀）：不作 baseline、不删除、不混算
        conn = self.db._connect()
        with conn:
            conn.execute(
                "INSERT INTO state(metric_name, value) VALUES('llamacpp:prompt_tokens_total', 999999.0) "
                "ON CONFLICT(metric_name) DO UPDATE SET value=999999.0")
        c = self._collector(prompt=168507)
        asyncio.run(c.collect_once())
        state = self.db.get_state()
        self.assertEqual(state["llamacpp:prompt_tokens_total"], 999999.0)  # 裸键保留
        self.assertEqual(state["llama:127.0.0.1:9090:llamacpp:prompt_tokens_total"], 168507.0)
        self.assertEqual(self._daily_prompt_total(), 0)  # 首轮 delta=0（裸键非 baseline）

    def test_namespaced_state_prefix_filter(self):
        # _namespaced_state 只返回当前身份前缀键：裸键/其它身份/Strata 行全排除
        conn = self.db._connect()
        with conn:
            for k, v in (("llamacpp:prompt_tokens_total", 1.0),
                         ("llama:127.0.0.1:9092:llamacpp:prompt_tokens_total", 2.0),
                         ("strata:127.0.0.1:9091:totals.prompt_tokens", 3.0)):
                conn.execute(
                    "INSERT INTO state(metric_name, value) VALUES(?, ?) "
                    "ON CONFLICT(metric_name) DO UPDATE SET value=?", (k, v, v))
        c = self._collector()
        self.assertEqual(c._namespaced_state(), {})  # 9090 命名空间为空
        self.assertEqual(c._namespaced_state("127.0.0.1:9092"),
                         {"llamacpp:prompt_tokens_total": 2.0})

    def test_stale_inflight_round_discarded(self):
        # 项3：轮中换地址——旧身份在途样本返回后丢弃，不落库（代际守卫）
        c = self._collector(prompt=168507)
        text = _text_with_prompt(168507)

        async def scenario():
            started = asyncio.Event()

            async def slow_fetch():
                started.set()
                await asyncio.sleep(0.05)
                return parse_metrics(text)

            c._fetch_parsed = slow_fetch
            task = asyncio.create_task(c.hot_round())
            await asyncio.wait_for(started.wait(), timeout=2)
            new_cfg = make_config(url="http://127.0.0.1:9092", poll_interval=2.0)
            c.apply_config_update(new_cfg, ["llama_server.url"])
            return await asyncio.wait_for(task, timeout=2)

        asyncio.run(scenario())
        state = self.db.get_state()
        # 旧身份在途样本已丢弃；新身份尚未轮询 -> 无任何 llama: 键
        self.assertFalse([k for k in state if k.startswith("llama:")])
        self.assertEqual(c._identity, "127.0.0.1:9092")
        self.assertIsNone(c.last_persisted_at)  # 隔离已归零

    def test_pending_flushed_with_old_identity_on_switch(self):
        # 项1：切换时未落库 pending -> 按旧身份落库（不静默丢失、不错误归属）
        c = self._collector(prompt=168507)
        asyncio.run(c.hot_round())  # hot_round 只置 pending，不落库
        self.assertIsNotNone(c._pending_sample)
        new_cfg = make_config(url="http://127.0.0.1:9092", poll_interval=2.0)
        c.apply_config_update(new_cfg, ["llama_server.url"])
        state = self.db.get_state()
        self.assertEqual(state["llama:127.0.0.1:9090:llamacpp:prompt_tokens_total"], 168507.0)
        self.assertIsNone(c._pending_sample)
        self.assertIsNone(c.last_attempt_at)  # _isolate_service 已归零


class FreshnessTimestampTests(unittest.TestCase):
    """项2：四时刻推进、切换归零与 API 透传。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "ts.db"),
                           wal=True, retention_seconds=172800)
        self.clock = FakeClock(T0)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _llama(self):
        cfg = make_config(url="http://127.0.0.1:9090", poll_interval=2.0)
        c = MetricsCollector(cfg, self.db, clock=self.clock)

        async def _fetch():
            return parse_metrics(SAMPLE_FILE.read_text(encoding="utf-8"))

        async def _slots():
            return None

        c._fetch_parsed = _fetch
        c._fetch_slots = _slots
        return c

    def test_llama_timestamps_progress_after_round(self):
        c = self._llama()
        for attr in ("last_attempt_at", "last_success_at", "sample_timestamp",
                     "last_persisted_at"):
            self.assertIsNone(getattr(c, attr), attr)
        asyncio.run(c.collect_once())
        self.assertEqual(c.last_attempt_at, T0)
        self.assertEqual(c.last_success_at, T0)
        self.assertEqual(c.sample_timestamp, T0)
        self.assertEqual(c.last_persisted_at, T0)  # 轮内落库成功即推进

    def test_llama_switch_resets_timestamps(self):
        c = self._llama()
        asyncio.run(c.collect_once())
        new_cfg = make_config(url="http://127.0.0.1:9092", poll_interval=2.0)
        c.apply_config_update(new_cfg, ["llama_server.url"])
        for attr in ("last_attempt_at", "last_success_at", "sample_timestamp",
                     "last_persisted_at", "live_last_update", "last_update"):
            self.assertIsNone(getattr(c, attr), attr)

    def _strata(self):
        cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        return StrataCollector(cfg, self.db, clock=self.clock)

    def test_strata_timestamps_progress_and_reset(self):
        c = self._strata()
        # 1.6 阶段一·修复3：不依赖真实 9091（无 Strata 网关的机器上会失败）——
        # stub _fetch_text：metrics 路径返回 fixture 文本；其余路径走真实实现
        #（端口未监听立即 connection refused -> record_failure，不影响 HOT 轮）
        strata_metrics = (Path(__file__).resolve().parent / "fixtures" / "strata"
                          / "metrics_idle.json").read_text(encoding="utf-8")
        real_fetch = c._fetch_text

        async def _stub_fetch_text(path, limit, *args, **kwargs):
            if path == c.metrics_rel_path:
                return strata_metrics, True, None
            return await real_fetch(path, limit, *args, **kwargs)

        c._fetch_text = _stub_fetch_text
        asyncio.run(c.collect_once())
        self.assertIsNotNone(c.last_attempt_at)
        self.assertIsNotNone(c.last_success_at)
        self.assertIsNotNone(c.sample_timestamp)
        self.assertIsNotNone(c.last_persisted_at)
        new_cfg = make_config(url="http://127.0.0.1:9093", poll_interval=2.0)
        new_cfg.llama_server.provider = "strata"
        c.apply_config_update(new_cfg, ["llama_server.url"])
        # 1.6 修复1 配套：last_update 切换时一并归零（旧服务值不得漏进新服务）
        for attr in ("last_attempt_at", "last_success_at", "sample_timestamp",
                     "last_persisted_at", "last_update"):
            self.assertIsNone(getattr(c, attr), attr)

    def test_status_and_overview_expose_timestamps(self):
        # 真实时钟 + TestClient（test_api_dashboard 同款）：db 的首个使用者必须是
        # portal 线程（lifespan 循环），故不预先 asyncio.run——主线程先占连接会
        # 触发 SQLite 跨线程 ProgrammingError。
        cfg = make_config(url="http://127.0.0.1:9090", poll_interval=2.0)
        cfg.llama_server.provider = "llama"
        db = Database(str(Path(self.tmp.name) / "api_ts.db"),
                      wal=True, retention_seconds=172800)
        c = MetricsCollector(cfg, db)

        async def _fetch():
            return parse_metrics(SAMPLE_FILE.read_text(encoding="utf-8"))

        async def _slots():
            return None

        c._fetch_parsed = _fetch
        c._fetch_slots = _slots
        app = build_app(db, c)
        client = TestClient(app)
        client.__enter__()
        try:
            client.portal.call(c.collect_once)  # portal 线程内落一轮（时间戳推进）
            status = client.get("/api/status").json()
            overview = client.get("/api/overview").json()
            for k in ("last_attempt_at", "last_success_at", "sample_timestamp",
                      "last_persisted_at"):
                self.assertIn(k, status, k)
                self.assertIn(k, overview.get("service", {}), k)
            self.assertIsNotNone(status.get("last_success_at"))
        finally:
            client.__exit__(None, None, None)


class StrataFlushPerfTests(unittest.TestCase):
    """项4：_flush_pending_sample 按旧身份落库性能数据（独立于 token 落库）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "flush.db"),
                           wal=True, retention_seconds=172800)
        self.clock = FakeClock(T0)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _strata(self):
        cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        cfg.llama_server.provider = "strata"
        return StrataCollector(cfg, self.db, clock=self.clock)

    def _wire(self, c):
        calls = {"valid": [], "perf": []}
        c._persist_valid_sample = lambda *a, **k: calls["valid"].append((a, k))
        c._persist_perf = lambda metrics, now, server_id=None: calls["perf"].append(
            (metrics, now, server_id))
        return calls

    def test_flush_persists_perf_with_old_identity(self):
        c = self._strata()
        calls = self._wire(c)
        c._pending_sample = (object(), {"requests": []}, T0, 0.0,
                             "127.0.0.1:9091", c._epoch)
        new_cfg = make_config(url="http://127.0.0.1:9093", poll_interval=2.0)
        new_cfg.llama_server.provider = "strata"
        c.apply_config_update(new_cfg, ["llama_server.url"])
        self.assertEqual(len(calls["valid"]), 1)
        self.assertEqual(calls["valid"][0][1].get("server_id"), "127.0.0.1:9091")
        self.assertEqual(len(calls["perf"]), 1)
        self.assertEqual(calls["perf"][0][0], {"requests": []})
        self.assertEqual(calls["perf"][0][1], T0)
        self.assertEqual(calls["perf"][0][2], "127.0.0.1:9091")  # 旧身份

    def test_flush_skips_perf_when_metrics_missing(self):
        c = self._strata()
        calls = self._wire(c)
        c._pending_sample = (object(), None, T0, 0.0, "127.0.0.1:9091", c._epoch)
        new_cfg = make_config(url="http://127.0.0.1:9093", poll_interval=2.0)
        new_cfg.llama_server.provider = "strata"
        c.apply_config_update(new_cfg, ["llama_server.url"])
        self.assertEqual(len(calls["valid"]), 1)  # token 照常落库
        self.assertEqual(len(calls["perf"]), 0)   # 无 metrics -> 不落 perf

    def test_flush_ignores_same_identity_pending(self):
        c = self._strata()
        calls = self._wire(c)
        c._pending_sample = (object(), {"requests": []}, T0, 0.0,
                             "127.0.0.1:9091", c._epoch)
        # 仅 metrics_path 变化（身份不变）-> 不触发跨归属落库
        new_cfg = make_config(url="http://127.0.0.1:9091", poll_interval=2.0)
        new_cfg.llama_server.provider = "strata"
        c.apply_config_update(new_cfg, ["llama_server.metrics_path"])
        self.assertEqual(len(calls["valid"]), 0)
        self.assertEqual(len(calls["perf"]), 0)


if __name__ == "__main__":
    unittest.main()