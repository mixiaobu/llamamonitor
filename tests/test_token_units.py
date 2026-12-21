"""
§12-① Token 单位统一 1024 进位——desktop.py _format_tokens + strata_perf 分桶核验。

与 static/js/formatters.js formatTokenCount 同表同语义（JS 侧由 check_frontend
acceptance12-1 钉扎）：1024→1K / 1536→1.5K / 4096→4K / 1048576→1M /
1073741824→1G / 1099511627776→1T；小数 floor 到 2 位并去尾零（1048575→0.99M，
绝不造成「满载」假象）；<1024 原样整数；DB/API/计算保持精确整数。
"""
import unittest


class DesktopTokenFormatTests(unittest.TestCase):
    """托盘/通知格式化（desktop.py _format_tokens）——与页面同一张表。"""

    def test_table(self):
        from desktop import _format_tokens
        cases = [
            (999, "999"), (1023, "1023"),
            (1024, "1K"), (1536, "1.5K"), (4096, "4K"), (8192, "8K"),
            (32768, "32K"), (65536, "64K"), (98304, "96K"), (128000, "125K"),
            (131072, "128K"), (262144, "256K"), (524288, "512K"),
            (1048575, "1023.99K"), (1048576, "1M"), (2097152, "2M"),
            (1073741824, "1G"), (1099511627776, "1T"),
        ]
        for n, want in cases:
            self.assertEqual(_format_tokens(n), want, f"{n} → {want}")

    def test_edge(self):
        from desktop import _format_tokens
        self.assertEqual(_format_tokens(0), "0")
        self.assertEqual(_format_tokens(None), "0")
        self.assertEqual(_format_tokens(-1536), "-1.5K")
        self.assertEqual(_format_tokens(1048574), "1023.99K")        # <1M 阈值 → K 单位
        self.assertEqual(_format_tokens(1073741823), "1023.99M")     # floor 边界


class StrataPerfBucketTests(unittest.TestCase):
    """分析页上下文分桶（strata_perf.CTX_BUCKETS）——已是 1024 进位（核验钉扎）。"""

    def test_buckets_1024_based(self):
        from strata_perf import CTX_BUCKETS
        edges = [b[1] for b in CTX_BUCKETS]
        self.assertEqual(
            edges,
            [0, 2048, 8192, 32768, 65536, 131072, 262144, 524288, 1048576],
            "分桶边界必须 1024 进位")
        for label, _lo, _hi in CTX_BUCKETS:
            self.assertTrue(label.endswith(("K", "M", "M+")),
                            f"{label} 单位标注")


if __name__ == "__main__":
    unittest.main()