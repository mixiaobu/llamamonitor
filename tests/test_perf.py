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

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from clock import FakeClock
from configutil import make_config, make_loaded
from db import Database
from server import build_app
from strata_collector import StrataCollector
from strata_perf import (
    _num,
    _norm_spec,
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

    def test_update_perf_config_meta(self):
        pid = self.db.record_perf_config("s1", "fp_a", {"kv": "q8_0"},
                                         None, None, now=T0)
        self.db.update_perf_config_meta(pid, "实验 A", "基线·ctx4096")
        rows = self.db.list_perf_configs("s1")
        self.assertEqual(rows[0]["name"], "实验 A")
        self.assertEqual(rows[0]["note"], "基线·ctx4096")
        # 指纹与 config 不动
        self.assertEqual(rows[0]["fingerprint"], "fp_a")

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

    def test_prune_perf_requests(self):
        self.db.record_perf_request(self._row("old", start=T0 - 400 * 86400))
        self.db.record_perf_request(self._row("new", start=T0))
        removed = self.db.prune_perf_requests(T0 - 180 * 86400)
        self.assertEqual(removed, 1)
        rows = self.db.get_perf_requests("127.0.0.1:9091", None, None, 10)
        self.assertEqual([r["request_id"] for r in rows], ["new"])


# ---------------------------------------------------------------------------
# 4. API 层
# ---------------------------------------------------------------------------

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


if __name__ == "__main__":
    unittest.main()