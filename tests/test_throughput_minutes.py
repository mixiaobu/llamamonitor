"""
问题5：/api/throughput available_minutes 语义错误（1.6.0 发布前修复轮）。

复现（任务书）：
- 空库返回 1：旧版 available_minutes = max(1, (now - oldest)/60)，
  samples=[] 时 oldest=now → max(1, 0) = 1，假装「有 1 分钟可用」。
- 59 分钟前单点返回 ~60：oldest 取窗口内最老样本、now 取当前 →
  单个陈旧点即宣称覆盖 59~60 分钟（跨度≠覆盖，采集已停也不知情）。

修复契约（任务书问题5）：区分六种口径——
- range    = minutes（用户选择范围，钳 [5,1440]）
- span     = span_minutes（最老→最新样本的分钟跨度；单点=0，空=0）
- coverage = available_minutes（含样本的分钟桶数 = 真实数据存在时长；
             连续 2s 节奏≈真实跨度，单点=1，空库=0，陈旧数据不再冒充覆盖到现在）
- gaps     = 问题2 已交付（gaps/downsample 键）
- last_sample   = last_sample_ts（最后采样时间，空闲也推进）
- last_inference= last_activity_ts（最后一次真正推理活动的采样时间）

端点测试不进入 TestClient 上下文（跳过 lifespan baseline 注入），
保证「空库」场景真实为空。

运行：python -m unittest discover -s tests -p "test_throughput_minutes.py" -v
"""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from metrics_parser import parse_metrics
from server import build_app


class TestThroughputCoverage(unittest.TestCase):
    """单元级：_throughput_coverage 纯函数契约（红：旧版无此函数，ImportError）。"""

    def test_empty_samples(self):
        from server import _throughput_coverage
        span, cover = _throughput_coverage([], 1_700_000_000)
        self.assertEqual((span, cover), (0, 0), "空库：span=0 coverage=0（旧版假装 1 分钟）")

    def test_single_stale_point(self):
        from server import _throughput_coverage
        now = 1_700_000_000
        samples = [{"timestamp": now - 59 * 60}]
        span, cover = _throughput_coverage(samples, now)
        self.assertEqual(span, 0, "单点无跨度")
        self.assertEqual(cover, 1, "单点只覆盖 1 个分钟桶（旧版按 oldest→now 跨度宣称 59）")

    def test_continuous_minute_cadence(self):
        from server import _throughput_coverage
        now = 1_700_003_600  # 整分钟对齐，消除桶边界抖动
        samples = [{"timestamp": now - (29 - i) * 60} for i in range(30)]
        span, cover = _throughput_coverage(samples, now)
        self.assertEqual(span, 29, "最老→最新 = 29 分钟")
        self.assertEqual(cover, 30, "30 个样本各占 1 个分钟桶 = 30 分钟覆盖")

    def test_sparse_old_data_not_counted_to_now(self):
        from server import _throughput_coverage
        now = 1_700_000_000
        # 只有 10 分钟前的 3 个点（采集已停 50 分钟）
        samples = [{"timestamp": now - 600 - i * 2} for i in range(3)]
        span, cover = _throughput_coverage(samples, now)
        self.assertLessEqual(span, 1)
        self.assertEqual(cover, 1, "陈旧稀疏数据只覆盖其所在分钟桶，不冒充覆盖到现在")

    def test_five_minute_continuous_not_six(self):
        """RC三节：5 分钟连续数据 coverage 不得报 6——自然分钟桶计数把
        两端的不足整分钟桶多算一个（任务书实测 available_minutes=6）。
        新口径：coverage = min(分钟桶数, 整跨度+1)，跨分钟边界的partial
        桶不再虚增；空库/单点/稀疏口径不变。"""
        from server import _throughput_coverage
        now = 1_700_000_010          # 整分钟对齐后余 30s（mod 60 = 30）
        samples = [{"timestamp": now - 298 + i * 2} for i in range(150)]
        span, cover = _throughput_coverage(samples, now)
        buckets = len({s["timestamp"] // 60 for s in samples})
        self.assertEqual(buckets, 6, "前提：自然分钟桶确为 6（旧口径虚增来源）")
        self.assertEqual(cover, 5, "5 分钟连续（跨度 4min58s）coverage = 5 而非 6")
        self.assertEqual(span, 5, "span 口径不变（round）")


class TestThroughputEndpointMinutes(unittest.TestCase):
    """端点级：六口径字段与语义（不触发 lifespan baseline——空库场景真实为空）。"""

    def setUp(self):
        # ignore_cleanup_errors：请求线程创建的 db._conn 在 tearDown 时仍
        # 持有文件句柄（Windows 锁），跳过清理错误即可。
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _client(self, offsets):
        """offsets：相对 now 的秒偏移列表（负=过去）。不进上下文=无 baseline 行。"""
        db = Database(self.tmp / "tp_min.db")
        collector = MetricsCollector(make_config(), db)

        async def _fetch_parsed():
            return parse_metrics(
                "llamacpp:prompt_tokens_total 100\n"
                "llamacpp:tokens_predicted_total 50\n")
        collector._fetch_parsed = _fetch_parsed

        async def _fetch_slots():
            return None
        collector._fetch_slots = _fetch_slots
        # 先 db._connect() 建表再弃用其主线程连接：主线程不得预占 db._conn
        # （与 lifespan/请求线程竞态 check_same_thread）；灌数用独立连接。
        db._connect()
        db._conn = None
        now = int(time.time())
        conn = sqlite3.connect(str(db.path), timeout=5)
        conn.executemany(
            "INSERT INTO live_samples(timestamp, prompt_tps, decode_tps,"
            " prompt_delta, output_delta, requests_processing, busy_slots)"
            " VALUES(?,?,?,?,?,?,?)",
            [(now + off, 1.0, 2.0, 10, 20, 1, 1) for off in offsets])
        conn.commit()
        conn.close()
        app = build_app(db, collector)
        client = TestClient(app)
        return client

    def test_empty_db_available_zero(self):
        """空库：available_minutes=0、span_minutes=0（旧版返回 1）。"""
        client = self._client([])
        data = client.get("/api/throughput", params={"minutes": 60}).json()
        self.assertIn("span_minutes", data, "必须显式区分 span 口径")
        self.assertEqual(data["span_minutes"], 0)
        self.assertEqual(data["available_minutes"], 0, "空库不得假装 1 分钟可用")
        self.assertEqual(data["samples"], [])

    def test_single_stale_point_available_one(self):
        """59 分钟前单点：available_minutes=1、span_minutes=0（旧版按 oldest→now 返回 ~59/60）。"""
        client = self._client([-59 * 60])
        data = client.get("/api/throughput", params={"minutes": 60}).json()
        self.assertEqual(data["span_minutes"], 0, "单点无跨度")
        self.assertEqual(data["available_minutes"], 1, "单点只覆盖 1 个分钟桶")

    def test_continuous_cadence_coverage_and_six_fields(self):
        """连续 30 分钟@60s：coverage=30、span=29，六口径字段齐备。"""
        offsets = [-(29 - i) * 60 for i in range(30)]
        client = self._client(offsets)
        data = client.get("/api/throughput", params={"minutes": 60}).json()
        self.assertEqual(data["span_minutes"], 29)
        self.assertEqual(data["available_minutes"], 30)
        # 六口径：range/coverage/gaps/last_sample/last_inference（span 同上）
        self.assertEqual(data["minutes"], 60, "range=用户选择")
        self.assertIn("gaps", data)
        self.assertIsNotNone(data["last_sample_ts"], "最后采样时间")
        self.assertIsNotNone(data["last_activity_ts"], "rows 含 processing=1 → 有推理活动")

    def test_window_clamped_to_coverage(self):
        """coverage(30) < 用户范围(60)：window_minutes 钳到 30（不假装 60 完整）。"""
        offsets = [-(29 - i) * 60 for i in range(30)]
        client = self._client(offsets)
        data = client.get("/api/throughput", params={"minutes": 60}).json()
        self.assertEqual(data["window_minutes"], 30)

    def test_coverage_clamped_to_selected_window(self):
        """验收④：覆盖率不能超过用户选择窗口——跨「现在」的 350s 连续数据
        （now-298..now+52，176 点×2s；最老点在 5 分钟 cutoff 内侧 2s，对
        请求时刻漂移鲁棒）、请求 minutes=5 → available_minutes=5。
        旧口径：自然分钟桶 7 → min(7, floor(350/60)+1=6) = 6 > 所选窗口。"""
        offsets = [-(298 - i * 2) for i in range(176)]
        client = self._client(offsets)
        data = client.get("/api/throughput", params={"minutes": 5}).json()
        self.assertEqual(data["minutes"], 5)
        self.assertLessEqual(data["available_minutes"], 5,
                             "覆盖率不得超过所选窗口（minutes=5）")
        self.assertEqual(data["window_minutes"], 5)


if __name__ == "__main__":
    unittest.main()