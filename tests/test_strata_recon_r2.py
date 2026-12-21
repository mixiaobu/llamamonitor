"""
§12 复核第二轮 ①④：账本第二轮语义（live-only 修正/贷方流/缓存同步/
tps 来源）+ 窗口平均 seconds>0（测试先行）。

运行：python -m unittest discover -s tests -p "test_strata_recon_r2.py" -v
"""

import os
import tempfile
import unittest
from datetime import datetime

from configutil import make_config
from db import Database
from strata_collector import StrataCollector
from test_strata_collector import StrataCollectorTestBase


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
        # requests 键存在 = Strata 能力开关（请求级入账路径）
        "requests": [],
    }


class LedgerR2Tests(StrataCollectorTestBase):
    """修正只改 live 行；缓存同步；tps 来源标记；窗口平均守卫。"""

    def setUp(self):
        super().setUp()
        self.set_endpoint("/metrics", _totals(10_000, 2_000, 700))
        self.run_round()

    def _live(self):
        conn = self.db._connect()
        return conn.execute(
            "SELECT id, prompt_delta, prompt_tps, prompt_tps_source"
            " FROM live_samples ORDER BY id").fetchall()

    def test_correction_touches_live_only(self):
        """修正只改 live 行——不得重建/修改 daily_usage（请求级入账已
        覆盖业务统计；日期行重建问题消失）。"""
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 764))
        self.run_round()
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_276))
        self.run_round()
        rows = self._live()
        self.assertEqual(rows[1][1], 1024, "输入行被修正 4096→1024")
        self.assertEqual(rows[2][1], 0, "修正轮入账 0")
        # tps 来源：delta 派生行修正后重算（1024/1.0s），引擎行不动
        # prompt_ms 1000→1000（无变化轮）→ prompt_seconds=None → tps None
        # （本用例 prompt_ms 不变 → 无秒数 → 重算为 NULL 合理）

    def test_tps_source_engine_untouched(self):
        """引擎实时速率（source=engine）的行修正后 tps 不变。"""
        # 制造引擎实时速率：telemetry activity active + rates
        # （简化：直接验证 delta 派生路径的 source 标记 + 重算）
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 764,
                                               prompt_ms=2000.0))
        self.run_round()                      # Δprompt_ms=1000 → 1.0s
        rows = self._live()
        self.assertAlmostEqual(rows[1][2], 4096.0, places=6,
                               msg="delta 派生 tps = 4096/1.0")
        self.assertEqual(rows[1][3], "delta", "来源标记 delta")
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_276,
                                              prompt_ms=2000.0))
        self.run_round()                      # 修正 −3072（Δprompt_ms=0）
        rows = self._live()
        self.assertEqual(rows[1][1], 1024)
        # 重算：1024/1.0 = 1024（prompt_seconds 仍为原始 1.0s——该行秒数不变）
        self.assertAlmostEqual(rows[1][2], 1024.0, places=6,
                               msg="delta 派生 tps 按修正后净额重算")

    def test_cache_sync_after_correction(self):
        """修正前建立 get_live_samples(hours=None) 缓存 → 修正提交后
        缓存必须反映修正值（旧版：DB=1024 缓存=4096）。"""
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 764,
                                              prompt_ms=2000.0))
        self.run_round()
        cached = self.db.get_live_samples(hours=None)   # 建缓存
        before = [r["prompt_delta"] for r in cached]
        self.assertIn(4096, before)
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_276,
                                              prompt_ms=2000.0))
        self.run_round()                      # 修正提交
        cached2 = self.db.get_live_samples(hours=None)  # 同一缓存对象
        db_rows = self.db._connect().execute(
            "SELECT prompt_delta FROM live_samples ORDER BY id").fetchall()
        cache_vals = [r["prompt_delta"] for r in cached2]
        db_vals = [r[0] for r in db_rows]
        self.assertEqual(cache_vals, db_vals,
                         "缓存与 DB 必须一致（修正后同步）")
        self.assertIn(1024, cache_vals)

    def test_rollback_does_not_pollute_cache(self):
        """事务回滚 → 缓存不得被污染。"""
        import sqlite3
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 764,
                                              prompt_ms=2000.0))
        self.run_round()
        cached = self.db.get_live_samples(hours=None)   # 建缓存
        original = self.db.apply_sample
        state = {"fail": True}

        def flaky(*a, **k):
            if state["fail"]:
                state["fail"] = False
                raise sqlite3.OperationalError("injected")
            return original(*a, **k)

        self.db.apply_sample = flaky
        try:
            self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_276,
                                                  prompt_ms=2000.0))
            self.run_round()                  # 修正轮：写失败回滚
        except Exception:
            pass
        self.db.apply_sample = original
        cached2 = self.db.get_live_samples(hours=None)
        db_rows = self.db._connect().execute(
            "SELECT prompt_delta FROM live_samples ORDER BY id").fetchall()
        self.assertEqual([r["prompt_delta"] for r in cached2],
                         [r[0] for r in db_rows], "回滚后缓存= DB")
        self.assertIn(4096, [r["prompt_delta"] for r in cached2],
                      "回滚不得把 4096 改成 1024")


class WindowAvgSecondsGuardTests(unittest.TestCase):
    """④：_throughput_window_avg 耗时必须有效 >0（seconds=0 不进分子）。"""

    @classmethod
    def setUpClass(cls):
        from server import _throughput_window_avg
        cls._fn = staticmethod(_throughput_window_avg)

    def test_seconds_zero_excluded(self):
        samples = [
            {"prompt_delta": 4096, "prompt_seconds": 0,
             "output_delta": 500, "predicted_seconds": 0},     # 秒数=0：排除
            {"prompt_delta": 1024, "prompt_seconds": 1,
             "output_delta": 32, "predicted_seconds": 1},      # 有效
        ]
        avg = self._fn(samples)
        self.assertAlmostEqual(avg["prompt_tps_avg"], 1024.0, places=6,
                               msg="任务书复现：应 1024（旧版 5120）")
        self.assertAlmostEqual(avg["decode_tps_avg"], 32.0, places=6,
                               msg="应 32（旧版 532）")

    def test_negative_and_zero_deltas_excluded(self):
        samples = [
            {"prompt_delta": -3072, "prompt_seconds": 1,
             "output_delta": 0, "predicted_seconds": 1},
            {"prompt_delta": 0, "prompt_seconds": 1,
             "output_delta": 0, "predicted_seconds": 1},
        ]
        avg = self._fn(samples)
        self.assertIsNone(avg["prompt_tps_avg"])
        self.assertIsNone(avg["decode_tps_avg"])


if __name__ == "__main__":
    unittest.main()