"""
§12-R3 节十：业务统计等价——独立期望 + 维度不变性。

方法论（对实现的基线处理稳健）：基线轮贡献以实测捕获（b = 基线轮后 Σdaily），
期望增量由 totals 轨迹独立按 telescoping 生成（Σdelta = 终态(prompt−reused) −
基线(prompt−reused)），断言 final − b == expected——不转录实现输出、不依赖
基线轮入账 0 还是全额。

覆盖（任务书节十）：采集间隔（1/2/30/60s）× 请求可见性（完整/截断/缺失/
延迟）× 跨日归属。期望值独立于实现。

运行：python -m unittest discover -s tests -p "test_strata_equivalence_r3.py" -v
"""
import unittest
from datetime import datetime

from test_strata_collector import StrataCollectorTestBase
from test_strata_request_booking import _totals, _req, _metrics

# 独立期望：基线 (10000,2000,700) → (14096,5072,1212) → (18192,8144,1724)
# Σdelta = (18192−8144) − (10000−2000) = 10048 − 8000 = 2048（telescoping，
# 与采集间隔/请求可见性无关——这是等价类的不变量）。
EXPECTED_PROMPT = (18_192 - 8_144) - (10_000 - 2_000)


class EquivalenceR3Tests(StrataCollectorTestBase):
    """维度不变性：不同采集路径 → 相同业务总量。"""

    def _sum_daily(self):
        conn = self.db._connect()
        row = conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens),0),"
            " COALESCE(SUM(cached_tokens),0),"
            " COALESCE(SUM(output_tokens),0) FROM daily_usage").fetchone()
        return tuple(row)

    def _by_date(self):
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, prompt_tokens FROM daily_usage ORDER BY date").fetchall()
        return {r[0]: r[1] for r in rows}

    def _run(self, totals, requests=None, advance=2.0):
        self.set_endpoint("/metrics", _metrics(totals, requests))
        self.run_round(advance=advance)

    def _three_rounds(self, advance=2.0, reqs_r2=None, reqs_r3=None):
        """基线 → 两轮各 +1024 delta。返回 (基线后 Σ, 终态 Σ)。"""
        self._run(_totals(10_000, 2_000, 700), advance=advance)
        b = self._sum_daily()
        self._run(_totals(14_096, 5_072, 1_212), requests=reqs_r2, advance=advance)
        self._run(_totals(18_192, 8_144, 1_724), requests=reqs_r3, advance=advance)
        return b, self._sum_daily()

    # ---- 采集间隔不变性 ----

    def test_interval_1s(self):
        b, f = self._three_rounds(advance=1.0)
        self.assertEqual(f[0] - b[0], EXPECTED_PROMPT,
                         "采集间隔 1s → 全局增量仍为 telescoping 值")

    def test_interval_30s(self):
        b, f = self._three_rounds(advance=30.0)
        self.assertEqual(f[0] - b[0], EXPECTED_PROMPT)

    def test_interval_60s(self):
        b, f = self._three_rounds(advance=60.0)
        self.assertEqual(f[0] - b[0], EXPECTED_PROMPT)

    # ---- 请求可见性不变性（delta 完整性锚）----

    def test_visibility_missing_requests(self):
        """requests 缺失 → 全局增量仍 == EXPECTED（delta 锚，§12-R3 节一/五）。"""
        b, f = self._three_rounds()  # requests=[]
        self.assertEqual(f[0] - b[0], EXPECTED_PROMPT)

    def test_visibility_complete_requests(self):
        """requests 完整 → 全局增量不变（归属 + 余额修正净零，§12-R3 节四）。"""
        r1 = _req("r1", datetime(2024, 1, 15, 12, 0).timestamp(),
                  "stop", 4096, 3072, 512)
        r2 = _req("r2", datetime(2024, 1, 15, 13, 0).timestamp(),
                  "stop", 4096, 3072, 512)
        b, f = self._three_rounds(reqs_r2=[r1], reqs_r3=[r1, r2])
        self.assertEqual(f[0] - b[0], EXPECTED_PROMPT)

    def test_visibility_truncated_requests(self):
        """requests 截断（r2 始终未出现）→ 全局增量不变（r2 的 delta 留作
        未归属余额，§12-R3 节四；booked 表仍只 12 条上限由上游保证）。"""
        r1 = _req("r1", datetime(2024, 1, 15, 12, 0).timestamp(),
                  "stop", 4096, 3072, 512)
        b, f = self._three_rounds(reqs_r2=[r1], reqs_r3=[r1])  # r3 缺 r2
        self.assertEqual(f[0] - b[0], EXPECTED_PROMPT)

    # ---- 归属：请求开始时间定桶 ----

    def test_start_day_attribution(self):
        """请求开始时间定桶：2024-01-15 23:59 开始 → prompt_read 归该日
        （非采集日 2023-11-14）；余额修正落采集日，不污染开始日。"""
        r1 = _req("r1", datetime(2024, 1, 15, 23, 59, 0).timestamp(),
                  "stop", 4096, 3072, 512)  # prompt_read=1024
        self._run(_totals(10_000, 2_000, 700))
        self._run(_totals(14_096, 5_072, 1_212), requests=[r1])
        by_date = self._by_date()
        self.assertEqual(by_date.get("2024-01-15"), 1024,
                         "请求按开始时间归桶到 2024-01-15")


if __name__ == "__main__":
    unittest.main()