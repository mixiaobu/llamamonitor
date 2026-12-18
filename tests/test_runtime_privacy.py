"""
1.1.0 Stage A 测试：llama.cpp Runtime 采集器 + 隐私边界 + 新 API 形状。

覆盖（spec 绑定约束）：
1. sanitize_slot 白名单：prompt / generation_prompt / chat_template / messages
   等一切文本字段绝不进入快照（隐私边界：Slot 监控只读数字/状态/采样参数）。
2. build_model_info 白名单：chat_template / generation_prompt / media_marker
   绝不进入 LlamaModelInfo；model_path 只取文件名进 model_file_name。
3. Server State 状态机：/health 200 {"status":"ok"} -> ready；
   "loading"/其他 -> loading；网络失败 -> unavailable；转换才记 llama_health_changed。
4. 能力探测：/slots 501 -> capabilities.slots 保持 False（不报错）。
5. /api/llama/info 远程只读客户端：model_path 只返回文件名（不泄漏完整路径）。
6. /api/llama/slots 的 cache_reuse_percent = n_prompt_tokens_cache / n_prompt_tokens
   （当前请求缓存复用率；n_prompt_tokens<=0 时 None）。

项目使用标准库 unittest。运行：
    python -X utf8 -m unittest discover -s tests
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from clock import FakeClock
from collector import MetricsCollector
from configutil import make_config, remote_app, loopback_app
from db import Database
from llama_runtime_collector import (
    LlamaRuntimeCollector,
    build_model_info,
    model_change_signature,
    sanitize_slot,
)
from server import build_app


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _mk_client(responses: dict):
    """构造一个 httpx.AsyncClient 替身：get(url) 按 URL 子串返回固定 JSON。

    1.3.2：value 为 ("EXC", None) 时 get 抛 ConnectError（模拟网络层失败，
    区别于"HTTP 层有响应但状态码异常"）。
    """
    import httpx

    import json as _json

    class _Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self.content = _json.dumps(payload).encode("utf-8")

    class _Client:
        def __init__(self, responses):
            self._r = responses
            self.closed = False

        async def get(self, url):
            for key, (status, payload) in self._r.items():
                if key in url:
                    if status == "EXC":
                        raise httpx.ConnectError("simulated network failure")
                    return _Resp(status, payload)
            return _Resp(404, {})

        async def aclose(self):
            self.closed = True

    return _Client(responses)


class SlotSanitizeTests(unittest.TestCase):
    def test_text_fields_are_dropped(self):
        raw = {
            "id": 3,
            "n_ctx": 4096,
            "speculative": {"draft": True},
            "is_processing": True,
            "id_task": 7,
            "n_prompt_tokens": 128,
            "n_prompt_tokens_processed": 100,
            "n_prompt_tokens_cache": 96,
            "n_decoded": 42,
            "is_stream": True,
            # 隐私：这些文本字段绝不进入快照
            "prompt": "secret user prompt text",
            "generation_prompt": "template {{ . }}",
            "chat_template": "{% for m in messages %}",
            "messages": [{"role": "user", "content": "hi"}],
            "params": {
                "temperature": 0.7,
                "top_p": 0.9,
                "max_tokens": 512,
                "reasoning_format": "secret",
                "seed": 1,
            },
        }
        snap = sanitize_slot(raw)
        # 白名单数字/状态保留
        self.assertEqual(snap["id"], 3)
        self.assertEqual(snap["n_ctx"], 4096)
        self.assertTrue(snap["is_processing"])
        self.assertEqual(snap["n_prompt_tokens_cache"], 96)
        # 采样参数：常用集合保留，非常用键丢弃
        self.assertEqual(snap["params"]["temperature"], 0.7)
        self.assertEqual(snap["params"]["max_tokens"], 512)
        self.assertIn("reasoning_format", snap["params"])
        # 隐私：任何文本字段都不在快照
        for k in ("prompt", "generation_prompt", "chat_template", "messages"):
            self.assertNotIn(k, snap)
        # 序列化后的快照不含任何 prompt 文本
        import json as _json
        blob = _json.dumps(snap)
        self.assertNotIn("secret user prompt", blob)

    def test_malformed_input_returns_empty(self):
        self.assertEqual(sanitize_slot(None), {})
        self.assertEqual(sanitize_slot("not-a-dict"), {})
        self.assertEqual(sanitize_slot([]), {})

    def test_next_token_object_form(self):
        """1.3.2：next_token 官方形态是对象（此前只认数组，对象被丢弃）。"""
        raw = {
            "id": 1, "is_processing": True, "n_ctx": 8192,
            "next_token": {
                "has_next_token": True, "has_new_line": False,
                "n_remain": 128, "n_decoded": 512,
            },
        }
        snap = sanitize_slot(raw)
        self.assertTrue(snap["next_token"]["has_next_token"])
        self.assertFalse(snap["next_token"]["has_new_line"])
        self.assertEqual(snap["next_token"]["n_remain"], 128)
        self.assertEqual(snap["next_token"]["n_decoded"], 512)

    def test_next_token_list_form_compat(self):
        """旧版本数组形态仍兼容（取第一个位置的数字字段）。"""
        raw = {
            "id": 2, "is_processing": True,
            "next_token": [
                {"has_next_token": True, "has_new_line": True, "n_remain": 7, "n_decoded": 3},
                {"has_next_token": False, "n_remain": 0, "n_decoded": 0},
            ],
        }
        snap = sanitize_slot(raw)
        self.assertTrue(snap["next_token"]["has_next_token"])
        self.assertEqual(snap["next_token"]["n_remain"], 7)
        self.assertEqual(snap["next_token"]["n_decoded"], 3)


class ModelInfoTests(unittest.TestCase):
    def test_privacy_fields_never_enter_info(self):
        props = {
            "model_alias": "my-model",
            "model_ftype": "Q8_0",
            "model_path": "C:\\Users\\alice\\models\\my-model.gguf",
            "total_slots": 4,
            "modalities": {"vision": True, "video": False, "audio": False},
            "chat_template": "{{ .Prompt }}",
            "generation_prompt": "system prompt",
            "media_marker": "[IMG]",
            "default_generation_settings": {"n_ctx": 8192},
        }
        info = build_model_info(props, None)
        self.assertEqual(info["model_alias"], "my-model")
        self.assertEqual(info["model_ftype"], "Q8_0")
        # 完整路径进 model_path（内存用），只取文件名进 model_file_name
        self.assertEqual(info["model_path"], "C:\\Users\\alice\\models\\my-model.gguf")
        self.assertEqual(info["model_file_name"], "my-model.gguf")
        self.assertEqual(info["context_size"], 8192)
        self.assertTrue(info["vision_supported"])
        self.assertFalse(info["video_supported"])
        # 隐私字段绝不进入结构
        for k in ("chat_template", "generation_prompt", "media_marker"):
            self.assertNotIn(k, info)

    def test_no_source_returns_none(self):
        self.assertIsNone(build_model_info(None, None))

    def test_change_signature_differs_on_context(self):
        a = build_model_info({"model_alias": "m", "default_generation_settings": {"n_ctx": 4096}}, None)
        b = build_model_info({"model_alias": "m", "default_generation_settings": {"n_ctx": 8192}}, None)
        self.assertNotEqual(model_change_signature(a), model_change_signature(b))
        self.assertEqual(model_change_signature(None), "")


class ServerStateTests(unittest.TestCase):
    def _collector(self, responses, db=None):
        cfg = make_config(url="http://127.0.0.1:9")
        return LlamaRuntimeCollector(cfg, db=db, clock=FakeClock(1_700_000_000.0),
                                     http_client=_mk_client(responses))

    def test_health_ok_is_ready(self):
        c = self._collector({"/health": (200, {"status": "ok"})})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "ready")
        self.assertTrue(c.capabilities["health"])

    def test_health_loading(self):
        c = self._collector({"/health": (200, {"status": "loading model"})})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "loading")

    def test_health_network_fail_is_unavailable(self):
        # 1.3.1：连续 5 次**网络层**失败才判定不可用（与 OFFLINE_TOLERANCE 统一）
        c = self._collector({"/health": ("EXC", None)})  # 网络层失败
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "unavailable")  # 初始即 unavailable；计数=1
        self.assertEqual(c._health_fail_count, 1)
        # 重新置回 ready 再连续失败，验证"连续"语义
        c2 = self._collector({"/health": (200, {"status": "ok"})})
        _run(c2.fetch_health())
        self.assertEqual(c2.server_state, "ready")
        c2._http = _mk_client({"/health": ("EXC", None)})  # 之后网络层失败
        for i in range(1, 5):
            _run(c2.fetch_health())  # 第 1-4 次失败：去抖，保持 ready
            self.assertEqual(c2.server_state, "ready")
        _run(c2.fetch_health())  # 第 5 次失败：判定 unavailable
        self.assertEqual(c2.server_state, "unavailable")

    def test_health_http_error_is_degraded_not_unavailable(self):
        """1.3.2：HTTP 层有响应（端口可达）不算网络失败——500 是服务异常（degraded）。"""
        c = self._collector({"/health": (500, {})})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "degraded")
        self.assertEqual(c._health_fail_count, 0)
        # 恢复
        c._http = _mk_client({"/health": (200, {"status": "ok"})})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "ready")

    def test_health_503_loading_model_is_loading(self):
        """1.3.2：/health 503 {"error":{"code":503,"message":"Loading model"}} = 加载中。"""
        c = self._collector({
            "/health": (503, {"error": {"code": 503, "message": "Loading model"}}),
        })
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "loading")

    def test_health_503_other_is_degraded(self):
        c = self._collector({
            "/health": (503, {"error": {"code": 503, "message": "Service unavailable"}}),
        })
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "degraded")

    def test_health_401_is_auth_error(self):
        c = self._collector({"/health": (401, {"detail": "Not authenticated"})})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "auth_error")

    def test_sleeping_state_from_props(self):
        """1.3.2：props.is_sleeping=true 且 health ready -> sleeping；false -> ready。"""
        cfg = make_config(url="http://127.0.0.1:9")
        c = LlamaRuntimeCollector(cfg, db=None, clock=FakeClock(1_700_000_000.0),
                                  http_client=_mk_client({
                                      "/health": (200, {"status": "ok"}),
                                      "/props": (200, {"model_alias": "m", "is_sleeping": True}),
                                      "/v1/models": (200, {"data": []}),
                                  }))
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "ready")
        _run(c.fetch_props_and_models(force=True))
        self.assertEqual(c.server_state, "sleeping")
        self.assertTrue(c.model_info["is_sleeping"])
        # 唤醒：is_sleeping=false -> 回到 ready
        c._http = _mk_client({
            "/props": (200, {"model_alias": "m", "is_sleeping": False}),
            "/v1/models": (200, {"data": []}),
        })
        _run(c.fetch_props_and_models(force=True))
        self.assertEqual(c.server_state, "ready")
        self.assertFalse(c.model_info["is_sleeping"])

    def test_is_sleeping_field_official_name(self):
        """1.3.2：官方字段是 is_sleeping（此前误读 sleeping 恒为 None）。"""
        info = build_model_info({"model_alias": "m", "is_sleeping": True}, None)
        self.assertTrue(info["is_sleeping"])
        info2 = build_model_info({"model_alias": "m", "is_sleeping": False}, None)
        self.assertFalse(info2["is_sleeping"])
        info3 = build_model_info({"model_alias": "m"}, None)
        self.assertIsNone(info3["is_sleeping"])  # 缺失 = None（不猜）

    def test_health_single_transient_fail_does_not_flip(self):
        """AUDIT-1.1.1 REL-1111-005 回归：单次偶发**网络层**失败不翻转 Server State。"""
        c = self._collector({"/health": (200, {"status": "ok"})})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "ready")
        # 一次偶发网络层失败（端口短暂不可达）：计数=1，仍 ready
        c._http = _mk_client({"/health": ("EXC", None)})
        _run(c.fetch_health())
        self.assertEqual(c.server_state, "ready")
        self.assertEqual(c._health_fail_count, 1)
        # 恢复一次：计数清零
        c._http = _mk_client({"/health": (200, {"status": "ok"})})
        _run(c.fetch_health())
        self.assertEqual(c._health_fail_count, 0)
        self.assertEqual(c.server_state, "ready")

    def test_slots_501_capability_stays_false(self):
        c = self._collector({"/slots": (501, {})})
        _run(c.fetch_slots())
        self.assertFalse(c.capabilities["slots"])

    def test_health_change_records_event(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "t.db", wal=False)
            try:
                c = self._collector({"/health": (200, {"status": "ok"})}, db=db)
                # 初始状态 unavailable -> 第一次 ready 不记（prev 为初始）；
                # 先置一个非初始状态再转，确保记录转换
                c.server_state = "loading"
                c._last_state = "loading"
                _run(c.fetch_health())  # loading -> ready
                types = [
                    r["event_type"]
                    for r in db.get_events(limit=50)
                ]
                self.assertIn("llama_health_changed", types)
            finally:
                db.close()


class LlamaApiShapeTests(unittest.TestCase):
    """/api/llama/info 与 /api/llama/slots 的形状与隐私。

    注意：用 TestClient 但**不进入** with 上下文（不触发 lifespan）——
    本测试直接预填 runtime 状态，不需要 run 循环；若触发 lifespan，
    run() 的 health 抓取会用 mock 的 404 把 server_state 打回 unavailable。
    """

    def _start(self):
        td = tempfile.TemporaryDirectory()
        db = Database(Path(td.name) / "api.db")
        cfg = make_config(url="http://127.0.0.1:9")
        collector = MetricsCollector(cfg, db)
        runtime = LlamaRuntimeCollector(cfg, db=db, clock=FakeClock(1_700_000_000.0),
                                        http_client=_mk_client({}))
        # 预填模型信息 + slots（避免依赖异步 run 循环）
        runtime.model_info = build_model_info(
            {
                "model_alias": "llama-3",
                "model_ftype": "Q4_K_M",
                "model_path": "C:\\Models\\llama-3.gguf",
                "total_slots": 2,
            }, None)
        runtime.slots = [
            {
                "id": 0, "n_ctx": 4096, "is_processing": True,
                "n_prompt_tokens": 200, "n_prompt_tokens_cache": 150,
                "n_prompt_tokens_processed": 180,
            },
        ]
        runtime.last_slots_update = 1_700_000_000.0
        runtime.server_state = "ready"
        app = build_app(db, collector, runtime=runtime)
        return td, db, runtime, app

    def test_info_model_path_filename_only_for_remote(self):
        td, db, runtime, app = self._start()
        try:
            client = TestClient(app)
            # 默认 TestClient 客户端是 ("testclient", ...) -> 非 loopback -> 只文件名
            data = client.get("/api/llama/info")
            self.assertEqual(data.status_code, 200)
            model = data.json()["model"]
            self.assertEqual(model["model_file_name"], "llama-3.gguf")
            self.assertEqual(model["model_path"], "llama-3.gguf")  # 远程只文件名
            # 隐私字段不返回
            self.assertNotIn("chat_template", model)
            self.assertNotIn("generation_prompt", model)
            self.assertNotIn("media_marker", model)
            # server_state 存在
            self.assertEqual(data.json()["server_state"], "ready")
        finally:
            db.close()
            td.cleanup()

    def test_data_info_remote_paths_basename_any_separator(self):
        # 1.6 审查修复：_expose_path 走 _basename_any——即使路径是 Windows 风格
        # （反斜杠），在 Linux 上远程客户端也只看到文件名，不再整串泄漏
        td, db, runtime, app = self._start()
        try:
            client = TestClient(app)
            info = client.get("/api/data/info").json()
            v = info.get("database_path")
            self.assertTrue(v)
            self.assertNotIn("\\", v)  # 反斜杠已按分隔符处理
            self.assertNotIn("/", v)   # 只剩文件名
            self.assertEqual(v, v.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
        finally:
            db.close()
            td.cleanup()

    def test_slots_cache_reuse_percent(self):
        td, db, runtime, app = self._start()
        try:
            client = TestClient(app)
            data = client.get("/api/llama/slots")
            self.assertEqual(data.status_code, 200)
            slots = data.json()["slots"]
            self.assertEqual(len(slots), 1)
            # 150 / 200 = 75.0（当前请求缓存复用率 = cache / n_prompt_tokens）
            self.assertAlmostEqual(slots[0]["cache_reuse_percent"], 75.0, places=3)
            # 隐私：prompt 文本不在返回里
            self.assertNotIn("prompt", slots[0])
        finally:
            db.close()
            td.cleanup()

    def test_slots_cache_reuse_none_when_no_tokens(self):
        td, db, runtime, app = self._start()
        runtime.slots = [
            {"id": 1, "n_ctx": 1024, "is_processing": False,
             "n_prompt_tokens": 0, "n_prompt_tokens_cache": None},
        ]
        try:
            client = TestClient(app)
            slots = client.get("/api/llama/slots").json()["slots"]
            self.assertIsNone(slots[0]["cache_reuse_percent"])
        finally:
            db.close()
            td.cleanup()


if __name__ == "__main__":
    unittest.main()
