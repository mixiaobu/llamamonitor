"""
1.6 项7：用量页「完整性」与历史页「覆盖率」口径一致性验证。

固定时钟（2026-06-15 12:00 本地时区）+ 固定 fixture 库（同一 DB）：
- /api/usage-summary?days=7、/api/history/summary?preset=7d、
  /api/history/summary?start_date&end_date（同自然日区间）三者的
  coverage_percent 与缺口计数必须一致；
- 跨午夜缺口只计 1 次（旧口径逐日求和双计 → 用量页 50 vs 历史页 48）；
- 有 live 样本的日，缺口秒自窗口起点（首样本）起算——首样本前的缺口
  不再侵蚀今日覆盖（1.6 项7 修复B）；
- usage-summary 回显 range（1.6 项7 修复C）。

fixture（全部经 SQL 直接落库，不经采集轮）：
- 7 个自然日 daily 行（06-09..06-15，prompt=10）；
- live 样本：昨日 09:00/12:00/18:00/23:30（窗 14.5h）；今日 09:00..11:30
  步长 30min（窗 ≈2.5h+2×interval）；
- 缺口：G1 跨午夜（昨日 23:00 → 今日 01:00，与 G2 重叠 1h 测并集）；
  G2 今日首样本前（00:00 → 08:00，possible_token_loss=1）；
  G3 昨日午间（12:00 → 13:00）。

期望（修复后）：三方 coverage 相等（≈98.5%）；gap_count=3（旧代码=4，
G1 双计）；gap_seconds=7200（昨日窗内 G1∩1h+G3 1h；旧代码今日再
min(8h 并集, 窗)≈9000 → 16200）。

在项目根目录运行：
    python -m unittest discover -s tests -v
"""

import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from server import build_app


class _FixedClock:
    """固定墙钟 + 真实 monotonic：端点读固定"现在"，调度循环节奏如常。"""

    def __init__(self, wall):
        self._wall = float(wall)

    def now(self):
        return self._wall

    def monotonic(self):
        return time.monotonic()

    def advance(self, seconds):
        self._wall += float(seconds)


def _ts(date_str, hour, minute=0):
    return datetime.strptime(f"{date_str} {hour:02d}:{minute:02d}",
                             "%Y-%m-%d %H:%M").timestamp()


class CoverageConsistencyTests(unittest.TestCase):
    """同库、固定时钟、同区间三请求口径一致。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        # 固定 2026-06-15 12:00:00（本机时区，与 local_date 同源）
        self.NOW = datetime(2026, 6, 15, 12, 0, 0).timestamp()
        self.TODAY = "2026-06-15"
        self.YESTERDAY = "2026-06-14"
        self.D6 = "2026-06-09"
        self.db = Database(self.tmp / "cov.db")
        self.collector = MetricsCollector(make_config(), self.db)
        # 时钟必须在 __enter__（lifespan 起循环）之前固定
        self.collector.clock = _FixedClock(self.NOW)

        async def _slots_mock():
            return None
        self.collector._fetch_slots = _slots_mock

        async def _fetch_parsed_mock():
            return None  # 后台热轮不产生样本（防写入 fixture）
        self.collector._fetch_parsed = _fetch_parsed_mock

        self.app = build_app(self.db, self.collector)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self._seed()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self._tmp.cleanup()

    def _seed(self):
        def _ins():
            conn = self.db._connect()
            with conn:
                # ① 7 个自然日 daily 行（06-09 .. 06-15）
                for i in range(7):
                    d = (datetime(2026, 6, 9) + timedelta(days=i)).strftime("%Y-%m-%d")
                    conn.execute(
                        "INSERT INTO daily_usage(date, prompt_tokens) VALUES(?, 10) "
                        "ON CONFLICT(date) DO UPDATE SET prompt_tokens = 10", (d,))
                # ② live 样本：昨日 09:00/12:00/18:00/23:30；今日 09:00..11:30 步长 30min
                for t in (_ts(self.YESTERDAY, 9), _ts(self.YESTERDAY, 12),
                          _ts(self.YESTERDAY, 18), _ts(self.YESTERDAY, 23, 30)):
                    conn.execute(
                        "INSERT INTO live_samples(timestamp, prompt_delta, "
                        "cached_delta, output_delta) VALUES(?,?,?,?)",
                        (int(t), 10, 5, 2))
                t = _ts(self.TODAY, 9)
                end = _ts(self.TODAY, 11, 30)
                while t <= end:
                    conn.execute(
                        "INSERT INTO live_samples(timestamp, prompt_delta, "
                        "cached_delta, output_delta) VALUES(?,?,?,?)",
                        (int(t), 10, 5, 2))
                    t += 1800
                # ③ 缺口：G1 跨午夜（与 G2 重叠 1h）；G2 今日首样本前（loss=1）；G3 昨日午间
                gaps = (
                    (_ts(self.YESTERDAY, 23), _ts(self.TODAY, 1), 0),
                    (_ts(self.TODAY, 0), _ts(self.TODAY, 8), 1),
                    (_ts(self.YESTERDAY, 12), _ts(self.YESTERDAY, 13), 0),
                )
                for s, e, loss in gaps:
                    conn.execute(
                        "INSERT INTO data_gaps(start_timestamp, end_timestamp, "
                        "duration_seconds, source, reason, token_recoverable, "
                        "possible_token_loss, resolved) VALUES(?,?,?,?,?,?,?,1)",
                        (int(s), int(e), e - s, "llama", "server_offline", 1, loss))
        self.client.portal.call(_ins)

    def _usage(self, **params):
        r = self.client.get("/api/usage-summary", params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _history(self, **params):
        r = self.client.get("/api/history/summary", params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_three_requests_same_coverage_and_gap_count(self):
        """usage days=7 / history preset=7d / history 自定义同区间：三方口径一致。"""
        u = self._usage(days=7)
        h7 = self._history(preset="7d")
        hc = self._history(start_date=self.D6, end_date=self.TODAY)
        self.assertIsNotNone(u["coverage_percent"])
        self.assertAlmostEqual(u["coverage_percent"], h7["coverage_percent"], places=2)
        self.assertAlmostEqual(u["coverage_percent"], hc["coverage_percent"], places=2)
        self.assertEqual(u["gap_count"], 3)
        self.assertEqual(h7["gap_count_range"], 3)
        self.assertEqual(hc["gap_count_range"], 3)

    def test_cross_midnight_gap_counted_once(self):
        """G1 跨午夜：gap_count 只计 1 次（旧逐日求和口径会得 4）。"""
        u = self._usage(days=7)
        self.assertEqual(u["gap_count"], 3)

    def test_gap_before_first_sample_not_counted(self):
        """G2（今日 00:00-08:00，在今日首样本 09:00 之前）不侵蚀今日覆盖：
        gap_seconds 只含昨日窗内部分（G1∩昨日 1h + G3 1h = 7200s）；
        旧口径会把 min(8h 并集, 今日窗)≈9000s 也计进来（→16200）。"""
        u = self._usage(days=7)
        self.assertAlmostEqual(u["gap_seconds"], 7200.0, delta=1.0)
        # 覆盖不被 G2 拖低：5 整日 100% + 昨日 (52200-7200)/52200 + 今日 ~100%
        self.assertGreater(u["coverage_percent"], 97.0)

    def test_possible_token_loss_and_range_echo(self):
        """G2 loss=1 → possible_token_loss=True；range 回显自然日窗口（修复C）。"""
        u = self._usage(days=7)
        self.assertTrue(u["possible_token_loss"])
        self.assertEqual(u["range"], {"start_date": self.D6, "end_date": self.TODAY})
        self.assertEqual(u["valid_days"], 7)
        self.assertEqual(u["calendar_days"], 7)
        self.assertEqual(u["no_data_days"], 0)

    def test_history_window_seconds_match_usage_coverage(self):
        """历史页 eligible/valid 秒与用量页覆盖同源：
        eligible = 5×86400 + 52200 + 今日窗(≈9000+2×interval)；
        valid = eligible - 7200（唯一窗内缺口=昨日 2h）。"""
        h = self._history(start_date=self.D6, end_date=self.TODAY)
        u = self._usage(days=7)
        self.assertAlmostEqual(h["eligible_seconds"] - h["valid_seconds"],
                               7200.0, delta=1.0)
        # 覆盖率两位小数一致（同一浮点算式）
        self.assertEqual(h["coverage_percent"], u["coverage_percent"])


if __name__ == "__main__":
    unittest.main()