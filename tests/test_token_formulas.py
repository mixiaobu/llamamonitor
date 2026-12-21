"""
§12-② Token 公式核验钉扎——派生公式 + 区间 Σ 比率口径 + MTP 不重复累计。

公式（任务书 §12-②）：
- 总输入 = 新计算（prompt_tokens）+ 缓存复用（cached_tokens）
- 逻辑总量 logical = prompt + cached + output
  （MTP 接受 Token 已含在 output 内，**不得再次计入**）
- 计算总量 compute = prompt + output
- 复用率 = cached / (prompt + cached)；区间口径 = Σ分子 / Σ分母
  （禁止对每日百分比做算术平均）
- MTP 接受率 = Σaccepted / Σdrafted（aggregate_draft_stats 加权——
  test_fake_servers_integration 已钉；_with_derived 行级同口径）
- spec 示例（convert_totals_snapshot 2111583/2032318/5759 →
  79265/logical 2117342/compute 85024/rate 96.25%）已由
  test_strata_parser SpecMathMandatoryTests 钉扎；llama.cpp 映射
  （prompt_tokens_total=实际处理不含缓存 / cached_total=复用）由
  test_collector + test_data_management 钉扎。

运行：python -m unittest discover -s tests -p "test_token_formulas.py" -v
"""

import os
import tempfile
import unittest

from db import Database
from server import _with_derived


class DerivedFormulaTests(unittest.TestCase):
    """_with_derived：逻辑/计算总量与 MTP 接受率（行级 Σ 口径）。"""

    def test_logical_excludes_mtp_accepted(self):
        row = {"prompt_tokens": 100, "cached_tokens": 50,
               "output_tokens": 200, "draft_tokens": 400,
               "accepted_tokens": 300}
        out = _with_derived(row)
        self.assertEqual(
            out["logical_tokens"], 350,
            "MTP accepted 已含在 output——逻辑总量不得重复累计（非 650）")
        self.assertEqual(out["compute_tokens"], 300)   # 100+200
        self.assertAlmostEqual(out["mtp_accept_rate"], 75.0)  # 300/400

    def test_zero_draft_rate_none(self):
        out = _with_derived({"prompt_tokens": 10, "cached_tokens": 0,
                             "output_tokens": 5, "draft_tokens": 0,
                             "accepted_tokens": 0})
        self.assertIsNone(out["mtp_accept_rate"], "draft=0 → None（不显 0%）")


class IntervalSumRatioTests(unittest.TestCase):
    """区间复用率 = Σcached / Σ(prompt+cached)——不是每日百分比的平均。"""

    def test_sum_not_average_of_percentages(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(os.path.join(tmp.name, "usage_sum.db"))
        conn = db._connect()
        # day1 复用率 100/200=50%、day2 0/300=0% →
        # 区间 Σ 口径 = 100/(400+100) = 20%（百分比平均会是 (50+0)/2 = 25%）
        conn.executemany(
            "INSERT INTO daily_usage(date, prompt_tokens, cached_tokens,"
            " output_tokens) VALUES(?,?,?,?)",
            [("2026-12-01", 100, 100, 10), ("2026-12-02", 300, 0, 20)])
        conn.commit()
        summary = db.get_summary_aggregates("2026-12-02", "2026-12")
        total = summary["total"]
        self.assertEqual(
            (total["prompt_tokens"], total["cached_tokens"],
             total["output_tokens"]), (400, 100, 30),
            "total = 全表 SUM（Σ 口径）")
        denom = total["prompt_tokens"] + total["cached_tokens"]
        rate = total["cached_tokens"] / denom * 100
        self.assertAlmostEqual(rate, 20.0, places=2,
                               msg="区间复用率 = Σ/Σ（20%），非百分比平均（25%）")
        db.close()


if __name__ == "__main__":
    unittest.main()