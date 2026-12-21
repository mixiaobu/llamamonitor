"""
§12-⑤ llama.cpp 上下文占用字段兼容——Slot 字段规范化（测试先行）。

不同 llama.cpp 构建把 n_decoded 放在 Slot 顶层或 next_token 对象内（部分
构建为数组形态）。后端 current_context 只读顶层（server.py 旧 :3750），
前端（app.js:633 / system.js:687/753）只读嵌套 next_token.n_decoded →
页面不一致：嵌套形态下概览只有 busy、性能页有 used。

修复：后端纯函数规范化（顶层优先含 =0 → next_token 对象 → 数组首个 dict
元素；缺失/null/非数字 → None）+ /api/llama/slots 与 _slots_public 载荷
保证顶层 n_decoded/n_remain + 前端统一读 s.n_decoded/s.n_remain。

任务书测试：n_ctx=1048576、n_prompt=4096、n_decoded=512 → used=4608
（display=usage）；现顶层形态 ✓、嵌套形态 ✗（仅 busy）。

运行：python -m unittest discover -s tests -p "test_slot_normalization.py" -v
"""

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from metrics_parser import parse_metrics
from server import build_app


def _slot(**kw):
    base = {"id": 0, "is_processing": True, "n_ctx": 1_048_576,
            "n_prompt_tokens": 4096, "n_prompt_tokens_cache": 0,
            "n_prompt_tokens_processed": 4096}
    base.update(kw)
    return base


class _FakeRuntime:
    """runtime 鸭子类型替身——覆盖 server.py 对 runtime 的全部属性访问
    （aclose/capabilities/last_health_update/last_slots_update/
    metrics_collector/model_info/on_router_model_change/public_scheds/run/
    server_state/set_metrics_online/slots/update）+ __getattr__ 兜底。"""

    def __init__(self, slots):
        self.slots = slots
        self.capabilities = {"slots": True}
        self.last_slots_update = 0.0
        self.last_health_update = 0.0
        self.model_info = {}
        self.model = None
        self.health = {}
        self.props = {}
        self.public_scheds = []
        self.server_state = "idle"
        self.metrics_collector = None
        self.on_router_model_change = lambda *a, **k: None

    def set_metrics_online(self, *a, **k):
        """lifespan 回调 runtime（鸭子替身 no-op）。"""

    async def run(self, *a, **k):
        """lifespan 采集轮（鸭子替身 no-op）。"""
        return None

    def update(self, *a, **k):
        """app_state.runtime.update（no-op）。"""

    async def aclose(self, *a, **k):
        """关闭（no-op）。"""

    def __getattr__(self, name):
        return None  # 兜底：未枚举属性一律 None（测试只关心 current_context）


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _client(self, runtime):
        db = Database(os.path.join(self.tmp, "slots_norm.db"))
        collector = MetricsCollector(make_config(), db)

        async def _fetch_parsed():
            return parse_metrics(
                "llamacpp:prompt_tokens_total 100\n"
                "llamacpp:tokens_predicted_total 50\n")
        collector._fetch_parsed = _fetch_parsed

        async def _fetch_slots():
            return None
        collector._fetch_slots = _fetch_slots

        app = build_app(db, collector, runtime=runtime)
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client


class SlotFieldNormalizationTests(unittest.TestCase):
    """纯函数 _slot_field：顶层 / next_token 对象 / 数组 / 并存 / =0 / 缺失。"""

    def _field(self, slot, name="n_decoded"):
        from server import _slot_field
        return _slot_field(slot, name)

    def test_top_level(self):
        self.assertEqual(self._field({"n_decoded": 512}), 512)

    def test_nested_object(self):
        self.assertEqual(self._field({"next_token": {"n_decoded": 512}}), 512)

    def test_nested_array_first_dict(self):
        self.assertEqual(self._field({"next_token": [{"n_decoded": 512}]}), 512)
        self.assertEqual(
            self._field({"next_token": [{"x": 1}, {"n_decoded": 512}]}), 512)

    def test_both_present_top_level_wins(self):
        # 并存：顶层优先（=0 是合法值——decode 未开始），与
        # collector._update_slot_tps 顶层优先语义一致
        self.assertEqual(
            self._field({"n_decoded": 0, "next_token": {"n_decoded": 512}}), 0)

    def test_zero_is_valid(self):
        self.assertEqual(self._field({"n_decoded": 0}), 0)

    def test_missing_and_null(self):
        self.assertIsNone(self._field({}))
        self.assertIsNone(self._field({"n_decoded": None}))
        self.assertIsNone(self._field({"next_token": None}))
        self.assertIsNone(self._field({"next_token": {}}))
        self.assertIsNone(self._field({"next_token": []}))

    def test_non_numeric_rejected(self):
        self.assertIsNone(self._field({"n_decoded": "512"}))
        self.assertIsNone(self._field({"n_decoded": True}))
        self.assertIsNone(self._field({"next_token": {"n_decoded": "x"}}))


class OverviewCurrentContextTests(_Base):
    """端点级：/api/overview current_context——各 Slot 形态 → used=4608。"""

    def _context(self, slot):
        client = self._client(_FakeRuntime([slot]))
        data = client.get("/api/overview").json()
        return (data.get("inference") or {}).get("current_context")

    def test_top_level_form(self):
        ctx = self._context(_slot(n_decoded=512))
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.get("display"), "usage")
        self.assertEqual(ctx.get("used"), 4608)
        self.assertEqual(ctx.get("limit"), 1_048_576)

    def test_nested_object_form(self):
        ctx = self._context(_slot(next_token={"n_decoded": 512}))
        self.assertEqual(ctx.get("display"), "usage")
        self.assertEqual(ctx.get("used"), 4608,
                         "嵌套形态必须同样得出 used=4608（旧版仅 busy）")

    def test_nested_array_form(self):
        ctx = self._context(_slot(next_token=[{"n_decoded": 512}]))
        self.assertEqual(ctx.get("used"), 4608)

    def test_zero_decoded_uses_prompt(self):
        ctx = self._context(_slot(n_decoded=0))
        self.assertEqual(ctx.get("display"), "usage")
        self.assertEqual(ctx.get("used"), 4096)

    def test_missing_decoded_busy_only(self):
        ctx = self._context(_slot())
        self.assertEqual(ctx.get("display"), "busy")


class SlotsPayloadNormalizationTests(_Base):
    """/api/llama/slots 载荷：保证顶层 n_decoded/n_remain 已解析（前端统一读取）。"""

    def _payload_slot(self, slot):
        client = self._client(_FakeRuntime([slot]))
        data = client.get("/api/llama/slots").json()
        self.assertTrue(data.get("available"))
        return data["slots"][0]

    def test_nested_form_normalized_to_top(self):
        entry = self._payload_slot(
            _slot(next_token={"n_decoded": 512, "n_remain": 2048}))
        self.assertEqual(entry.get("n_decoded"), 512)
        self.assertEqual(entry.get("n_remain"), 2048)

    def test_top_level_form_preserved(self):
        entry = self._payload_slot(_slot(n_decoded=512))
        self.assertEqual(entry.get("n_decoded"), 512)

    def test_missing_form_null_not_zero(self):
        entry = self._payload_slot(_slot())
        self.assertIsNone(entry.get("n_decoded"),
                          "缺失 → None（前端 --），不得伪造 0")


if __name__ == "__main__":
    unittest.main()