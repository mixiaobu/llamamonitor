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


class ContextBucketBoundaryTests(unittest.TestCase):
    """§12-⑥ 分桶边界钉扎：[lo,hi) 左闭右开——边界值各归其桶。"""

    @staticmethod
    def _rows_for(values):
        return [{"prompt_tokens": v, "output_tokens": 10, "decode_tok_s": 5.0,
                 "first_token_s": 1.0, "drafts_offered": 0,
                 "drafts_accepted": 0, "reused": 0, "prompt_total": v,
                 "finish": "stop", "duration_s": 1.0, "start_ts": 0.0}
                for v in values]

    def test_boundaries_left_closed_right_open(self):
        from strata_perf import compute_stats
        cases = {
            0: "0-2K", 1: "0-2K", 999: "0-2K", 1000: "0-2K",
            1023: "0-2K", 1024: "0-2K", 1025: "0-2K", 2047: "0-2K",
            2048: "2K-8K", 2049: "2K-8K", 8191: "2K-8K",
            8192: "8K-32K", 32767: "8K-32K",
            32768: "32K-64K", 65535: "32K-64K",
            65536: "64K-128K", 131071: "64K-128K",
            131072: "128K-256K", 262143: "128K-256K",
            262144: "256K-512K", 524287: "256K-512K",
            524288: "512K-1M", 1048575: "512K-1M",
            1048576: "1M+", 2000000000: "1M+",
        }
        for v, want in cases.items():
            out = compute_stats(self._rows_for([v]))
            labels = {b["label"]: b["n"] for b in out["context_buckets"]}
            self.assertEqual(labels, {want: 1}, f"prompt_tokens={v} → {want}")

    def test_missing_prompt_not_bucketed(self):
        from strata_perf import compute_stats
        out = compute_stats([{"output_tokens": 5, "decode_tok_s": 1.0}])
        self.assertEqual(out["context_buckets"], [],
                         "缺失 prompt_tokens 不归任何桶（不造值）")


if __name__ == "__main__":
    unittest.main()