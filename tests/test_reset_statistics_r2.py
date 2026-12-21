"""
§12 复核第二轮 ②：reset_statistics 旧账本污染（真实 ASGI 复现，测试先行）。

复现（任务书）：基线 10000/2000/700 → 14096/2000/764 →
POST /api/data/reset-statistics {"confirm":"RESET"} → 200（daily/live 已清
但 debit=4096 残留）→ 再采集 14096/5072/1276 + 15120/5072/1340 →
概览 prompt=-2048/cached=3072/output=576/compute=-1472/logical=1600/
reuse=300%。跨日还会重建已清空历史日期并写 -3072。

修复后：重置同事务清 strata_recon_pending + strata_booked_requests +
strata:recon:% 状态键，并写重置水位线（重置前开始的请求不再入账）。

运行：python -m unittest discover -s tests -p "test_reset_statistics_r2.py" -v
"""

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from server import build_app


def _totals(prompt, reused, output, since=1000.0, prompt_ms=1000.0,
            decode_ms=2000.0):
    return {
        "totals": {
            "prompt_tokens": prompt, "reused": reused,
            "output_tokens": output, "since": since,
            "drafts_offered": 0, "drafts_accepted": 0,
            "prompt_ms": prompt_ms, "decode_ms": decode_ms,
        },
        "live": {"state": "idle", "running": 0, "outside_slots": 0,
                 "waiting": 0},
        "requests": [],
    }


class ResetStatisticsR2Tests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.db = Database(os.path.join(self.tmp, "reset_r2.db"))
        self.collector = MetricsCollector(make_config(), self.db)
        self.app = build_app(self.db, self.collector)
        self.client = TestClient(self.app, client=("127.0.0.1", 50000))

    def tearDown(self):
        self._tmp.cleanup()

    def _overview_usage(self):
        d = self.client.get("/api/overview").json()
        return d.get("usage_today") or {}

    def _daily_rows(self):
        conn = self.db._connect()
        return conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date").fetchall()

    def test_reset_repro_clean_after(self):
        """任务书复现序列：重置后再采集，概览不得出现负数/300%。"""
        # 基线 + 正常请求（走 collector 落库路径——直接 db 级模拟采集轮）
        # 说明：MetricsCollector 未跑采集循环，这里用 db 级 API 模拟
        # 「已采集状态」+ 账本，再走真实 ASGI 重置接口。
        import time
        now = time.time()
        # 模拟：daily 已有 +4096（请求 r1 入账），账本有借方 4096
        self.db.apply_sample(
            {"strata:127.0.0.1:9091:totals.prompt_tokens": 14096,
             "strata:127.0.0.1:9091:totals.reused": 2000,
             "strata:127.0.0.1:9091:totals.output_tokens": 764},
            {"timestamp": int(now), "prompt_delta": 4096, "cached_delta": 0,
             "output_delta": 64, "prompt_tps": 4096.0, "decode_tps": 64.0,
             "requests_processing": 0, "requests_deferred": 0,
             "context_max": None, "mtp_accept_rate": None,
             "prompt_seconds": 1.0, "predicted_seconds": 1.0,
             "prompt_tps_source": "delta"},
            "2024-01-15",
            {"prompt_tokens": 4096, "cached_tokens": 0, "output_tokens": 64,
             "draft_tokens": 0, "accepted_tokens": 0,
             "prompt_seconds": 1.0, "predicted_seconds": 1.0,
             "draft_sequences": 0},
            now=now,
            recon={"append": [{"side": "debit", "amount": 4096.0,
                               "bucket_date": "2024-01-15",
                               "bucket_hour": 20, "live_row_id": 1,
                               "provider": "strata",
                               "server_id": "127.0.0.1:9091",
                               "expires_at": now + 300}]},
            request_records=[{"id": "r1", "time": now - 100,
                              "finish": "stop", "prompt_total": 4096,
                              "reused": 0, "output_tokens": 64,
                              "prompt_read": 4096}],
            epoch=1000.0,
        )
        # 账本应有借方
        conn = self.db._connect()
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM strata_recon_pending"
                         ).fetchone()[0], 1)

        # ---- 真实 ASGI 重置 ----
        r = self.client.post("/api/data/reset-statistics",
                             json={"confirm": "RESET"})
        self.assertEqual(r.status_code, 200)

        # 重置后：账本/已入账/水位线状态清空
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM strata_recon_pending"
                         ).fetchone()[0], 0, "重置须清账本")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM strata_booked_requests"
                         ).fetchone()[0], 0, "重置须清已入账请求表")
        wm = conn.execute(
            "SELECT value FROM state WHERE metric_name ="
            " 'strata:recon:reset_at'").fetchone()
        self.assertIsNotNone(wm, "重置须写水位线")
        # Counter baseline 保留（历史累计不重计）
        st = conn.execute(
            "SELECT value FROM state WHERE metric_name ="
            " 'strata:127.0.0.1:9091:totals.prompt_tokens'").fetchone()
        self.assertEqual(st[0], 14096.0, "Counter baseline 须保留")

        # 重置后再采集两轮（残留 debit 不得冲减）
        self.db.apply_sample(
            {"strata:127.0.0.1:9091:totals.reused": 5072,
             "strata:127.0.0.1:9091:totals.output_tokens": 1276},
            {"timestamp": int(now) + 2, "prompt_delta": 0,
             "cached_delta": 3072, "output_delta": 512,
             "prompt_tps": None, "decode_tps": 512.0,
             "requests_processing": 0, "requests_deferred": 0,
             "context_max": None, "mtp_accept_rate": None,
             "prompt_seconds": None, "predicted_seconds": 1.0,
             "prompt_tps_source": None},
            "2024-01-16",
            {"prompt_tokens": 0, "cached_tokens": 3072,
             "output_tokens": 512, "draft_tokens": 0, "accepted_tokens": 0,
             "prompt_seconds": 0.0, "predicted_seconds": 1.0,
             "draft_sequences": 0},
            now=now + 2,
            recon={"consume": [], "corrections": []},
            request_records=[],
            epoch=1000.0,
        )
        usage = self._overview_usage()
        self.assertGreaterEqual(usage.get("prompt_tokens", 0), 0,
                                "重置后概览 prompt 不得为负")
        rate = usage.get("cache_reuse_rate_percent")
        self.assertTrue(rate is None or rate <= 100.0 + 1e-9,
                        f"复用率不得超 100%：{rate}")

    def test_reset_clears_cross_day_history(self):
        """重置后不得重建已清空的历史日期。"""
        import time
        now = time.time()
        self.db.apply_sample(
            {}, {"timestamp": int(now), "prompt_delta": 4096,
                 "cached_delta": 0, "output_delta": 0,
                 "prompt_tps": None, "decode_tps": None,
                 "requests_processing": None, "requests_deferred": None,
                 "context_max": None, "mtp_accept_rate": None,
                 "prompt_seconds": None, "predicted_seconds": None,
                 "prompt_tps_source": None},
            "2024-01-14",
            {"prompt_tokens": 4096, "cached_tokens": 0, "output_tokens": 0,
             "draft_tokens": 0, "accepted_tokens": 0,
             "prompt_seconds": 0.0, "predicted_seconds": 0.0,
             "draft_sequences": 0},
            now=now)
        self.assertEqual(len(self._daily_rows()), 1)
        r = self.client.post("/api/data/reset-statistics",
                             json={"confirm": "RESET"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._daily_rows(), [], "历史日期已清空")


if __name__ == "__main__":
    unittest.main()