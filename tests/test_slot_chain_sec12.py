"""
§12 复核轮 ⑤⑥：sanitize_slot 规范化 + max_tokens 预算语义（测试先行，真实链路）。

⑤ 复现：next_token=[{"x":1},{"n_decoded":512}] → sanitize_slot 只读数组首
元素 → /api/overview 仍 busy；顶层 n_remain=1024 被白名单丢弃；顶层
n_remaining 未映射 n_remain。
修复：数组全元素扫描合并（每字段取首个非空值）；n_remain 解析顺序
next_token → 顶层 n_remain → 顶层 n_remaining；白名单增 n_remain。
真实链路：原始 JSON → sanitize_slot → 真实 LlamaRuntimeCollector.slots →
build_app → /api/overview、/api/llama/slots（不得 FakeRuntime 注入整理
好的数据）。

⑥ 复现：n_tokens_max=160974（历史峰值）/slot params 无 max_tokens →
/api/realtime tokens.max_tokens=160974（历史峰值冒充允许输出）。
修复：删除 n_tokens_max 回退；仅 slot params.max_tokens（请求级配置）
→ 否则 null。

运行：python -m unittest discover -s tests -p "test_slot_chain_sec12.py" -v
"""

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from llama_runtime_collector import LlamaRuntimeCollector, sanitize_slot
from server import build_app


class TestSanitizeSlotSec12(unittest.TestCase):
    def test_array_merge_scan(self):
        out = sanitize_slot({
            "id": 0, "is_processing": True,
            "next_token": [{"x": 1}, {"n_decoded": 512, "n_remain": 100}],
        })
        self.assertEqual(out["next_token"]["n_decoded"], 512,
                         "数组形态须扫描合并（旧版只读首元素）")
        self.assertEqual(out["next_token"]["n_remain"], 100)

    def test_top_level_n_remain_preserved(self):
        out = sanitize_slot({"id": 0, "n_remain": 1024, "n_decoded": 7})
        self.assertEqual(out["next_token"]["n_remain"], 1024,
                         "顶层 n_remain 须解析进 next_token")

    def test_top_level_n_remaining_mapped(self):
        out = sanitize_slot({"id": 0, "n_remaining": 1024})
        self.assertEqual(out["next_token"]["n_remain"], 1024,
                         "顶层 n_remaining 须映射 n_remain")

    def test_zero_values_preserved(self):
        out = sanitize_slot({"id": 0, "next_token": {"n_decoded": 0, "n_remain": 0}})
        self.assertEqual(out["next_token"]["n_decoded"], 0)
        self.assertEqual(out["next_token"]["n_remain"], 0,
                         "=0 是合法值（decode 未开始），不得丢弃")

    def test_privacy_no_text(self):
        out = sanitize_slot({
            "id": 0, "prompt": "secret", "generation_prompt": "g",
            "next_token": {"n_decoded": 1, "text": "hello"},
        })
        self.assertNotIn("prompt", out)
        self.assertNotIn("generation_prompt", out)
        self.assertNotIn("text", out.get("next_token", {}))

    def test_malformed_returns_empty(self):
        self.assertEqual(sanitize_slot(None), {})
        self.assertEqual(sanitize_slot("x"), {})


def _runtime_with(raw_slots):
    """真实 LlamaRuntimeCollector + sanitize_slot 输出（真实链路）。"""
    rt = LlamaRuntimeCollector(make_config(url="http://127.0.0.1:9099"))
    rt.capabilities = {"health": True, "slots": True, "props": False,
                       "models": False}
    rt.slots = [sanitize_slot(s) for s in raw_slots]
    return rt


class TestSlotContextRealChain(unittest.TestCase):
    """⑤ 真实 API 链路：任务书测试 n_ctx=1048576 n_prompt=4096 n_decoded=512
    → used=4608。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.db = Database(os.path.join(self.tmp, "slot_chain.db"))
        self.collector = MetricsCollector(make_config(), self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def _overview(self, raw_slots):
        rt = _runtime_with(raw_slots)
        app = build_app(self.db, self.collector, runtime=rt)
        with TestClient(app) as client:
            return client.get("/api/overview").json()

    def test_overview_used_4608_top_level(self):
        data = self._overview([{
            "id": 0, "is_processing": True, "n_ctx": 1048576,
            "n_prompt_tokens": 4096, "n_decoded": 512,
        }])
        cc = data["inference"]["current_context"]
        self.assertEqual(cc["display"], "usage")
        self.assertEqual(cc["used"], 4608)
        self.assertEqual(cc["limit"], 1048576)

    def test_overview_array_form(self):
        data = self._overview([{
            "id": 0, "is_processing": True, "n_ctx": 1048576,
            "n_prompt_tokens": 4096,
            "next_token": [{"x": 1}, {"n_decoded": 512}],
        }])
        cc = data["inference"]["current_context"]
        self.assertEqual(cc["display"], "usage",
                         "数组形态须解析出 n_decoded（旧版仍 busy）")
        self.assertEqual(cc["used"], 4608)

    def test_slots_endpoint_n_remain_chain(self):
        rt = _runtime_with([{
            "id": 0, "is_processing": True, "n_ctx": 4096,
            "n_prompt_tokens": 10, "n_decoded": 5, "n_remain": 1024,
        }])
        app = build_app(self.db, self.collector, runtime=rt)
        with TestClient(app) as client:
            data = client.get("/api/llama/slots").json()
        nt = data["slots"][0].get("next_token") or {}
        self.assertEqual(nt.get("n_remain"), 1024,
                         "顶层 n_remain 须存活于 sanitize+slots 载荷")


class TestRealtimeMaxTokensSec12(unittest.TestCase):
    """⑥：历史峰值 n_tokens_max 不再冒充允许输出。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.db = Database(os.path.join(self.tmp, "rt_max.db"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_no_fallback_to_n_tokens_max(self):
        mc = MetricsCollector(make_config(), self.db)
        mc.slots = []
        mc.last_snapshot = {"n_tokens_max": 160974, "online": True}
        payload = mc.realtime_payload()
        self.assertIsNone(payload["tokens"]["max_tokens"],
                          "无 slot params.max_tokens → null（旧版回退 "
                          "n_tokens_max=160974）")

    def test_slot_param_still_authoritative(self):
        mc = MetricsCollector(make_config(), self.db)
        mc.slots = [{"is_processing": True, "params": {"max_tokens": 200}}]
        mc.last_snapshot = {"n_tokens_max": 160974, "online": True}
        payload = mc.realtime_payload()
        self.assertEqual(payload["tokens"]["max_tokens"], 200.0,
                         "slot params.max_tokens 仍是权威来源")


if __name__ == "__main__":
    unittest.main()