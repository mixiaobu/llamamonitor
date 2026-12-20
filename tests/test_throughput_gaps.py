"""
问题2：吞吐图长窗降采样假断线（1.6.0 发布前修复轮）。

复现：_downsample_throughput 10800→1800 等宽分桶（bucket=6），桶内相邻点
间隔 = 6×poll（12s），而前端 _gapBreaks 阈值 = poll×3（6s）→ 1799 个连接
点全被误判为采集缺口 → 整条线碎成 1800 个孤立点（假断线）。

修复契约（任务书问题2）：
- 原始层识别真实缺口：间隔 > 3×中位采样周期（与前端同口径），并有节奏
  频次豁免（间隔值出现 ≥ max(3, 5%×总间隔数) 视为持续节奏——间隔热改
  不误报）；
- 降采样只在真实缺口段内合并、绝不跨缺口；短段（≤bucket）逐点保留
  （单点/短突发保真）；
- 返回 (points, gaps, meta)：gaps = 输出层段交界的 [ts_before, ts_after]
  对（前端按输出点精确匹配，不再用间隔阈值猜）；
  meta = {applied, bucket, raw_points, kept} 决定前端是否走精确边界模式。

验证矩阵（任务书）：1/2/3/5/10s 周期 × 5min-24h 窗口 ×
持续/间歇/空闲/单点/跨缺口/间隔热改。

运行：python -m unittest discover -s tests -p "test_throughput_gaps.py" -v
"""

import sqlite3
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from metrics_parser import parse_metrics
from server import _downsample_throughput, build_app


def _mk_samples(intervals, t0=1_700_000_000, v=1.0):
    """按间隔序列生成合成样本（timestamp 取整型秒——与 DB 列类型一致）。"""
    out = []
    ts = t0
    for i, iv in enumerate(intervals):
        out.append({
            "timestamp": ts,
            "prompt_tps": v + (i % 7),
            "decode_tps": v * 2 + (i % 5),
            "requests_processing": i % 3,
            "requests_deferred": 0,
            "busy_slots": 1,
            "prompt_delta": 10 + (i % 4),
            "output_delta": 20 + (i % 6),
            "prompt_seconds": 0.5,
            "predicted_seconds": 1.0,
        })
        ts += iv
    return out


def _cont(n, poll, t0=1_700_000_000):
    """持续节奏 n 点×poll 秒。"""
    return _mk_samples([poll] * n, t0=t0)


class TestDownsampleThroughputGaps(unittest.TestCase):
    """单元级：_downsample_throughput v2 契约（红：旧版只返回 list，
    解包即 TypeError）。"""

    def _run(self, samples):
        res = _downsample_throughput(samples)
        self.assertIsInstance(res, tuple, "v2 应返回 (points, gaps, meta)")
        pts, gaps, meta = res
        return pts, gaps, meta

    # ---------- 持续：零假断线（问题复现基线） ----------

    def test_continuous_24h_no_false_gaps(self):
        """持续 24h×2s=43200 点 → bucket=22 → ≤2000 点、零假断线。
        旧版同量级（10800→1800）产 1799 个假断点。"""
        raw = _cont(43200, 2)
        pts, gaps, meta = self._run(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(meta["raw_points"], 43200)
        self.assertLessEqual(len(pts), 2000)
        self.assertEqual(gaps, [], "持续数据应零真实缺口")
        # 段内间隔一致 = bucket×poll（精确边界模式的安全前提）
        b = meta["bucket"]
        for a, c in zip(pts, pts[1:]):
            self.assertEqual(c["timestamp"] - a["timestamp"], b * 2)
        # 求和字段合并后严格守恒（tooltip 计数一致性）
        self.assertEqual(sum(p["output_delta"] for p in raw),
                         sum(p["output_delta"] for p in pts))
        self.assertEqual(sum(p["prompt_delta"] for p in raw),
                         sum(p["prompt_delta"] for p in pts))

    def test_period_window_sweep(self):
        """任务书矩阵：1/2/3/5/10s 周期 × 5/15/60/360/1440 分钟窗口。
        n≤2000 → 原样返回（applied=False、gaps=[]）；
        n>2000 → 降采样 kept≤2000、bucket 正确、持续数据零假断线。"""
        for poll in (1, 2, 3, 5, 10):
            for minutes in (5, 15, 60, 360, 1440):
                n = int(minutes * 60 / poll)
                pts, gaps, meta = self._run(_cont(n, poll))
                if n <= 2000:
                    self.assertFalse(meta["applied"], f"poll={poll} min={minutes}")
                    self.assertEqual(len(pts), n)
                    self.assertEqual(gaps, [])
                else:
                    self.assertTrue(meta["applied"], f"poll={poll} min={minutes}")
                    self.assertLessEqual(len(pts), 2000)
                    self.assertEqual(gaps, [])
                    self.assertEqual(meta["bucket"], -(-n // 2000))

    # ---------- 间歇：真实缺口检出 + 段内不跨并 ----------

    def test_intermittent_real_gaps_detected(self):
        """间歇：3×900 点@2s + 段间 60s 静默（30×poll → 真缺口）。
        真实缺口检出为输出层边界对；段内间隔一致（bucket×poll）无假断线；
        交界间隔显著大于段内间隔。"""
        seg_len, poll, silence = 900, 2, 60
        s0 = 1_700_000_000
        seg1 = _cont(seg_len, poll, t0=s0)
        seg2 = _cont(seg_len, poll, t0=s0 + seg_len * poll + silence)
        seg3 = _cont(seg_len, poll, t0=s0 + 2 * (seg_len * poll + silence))
        raw = seg1 + seg2 + seg3          # 2700 点 > 2000 → bucket=2
        pts, gaps, meta = self._run(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(len(gaps), 2, "两个 60s 静默应检出为两个真实缺口")
        self.assertEqual(meta["bucket"], 2)
        # 边界对 = 输出层相邻点、可被前端精确匹配
        ts_set = {p["timestamp"] for p in pts}
        for before, after in gaps:
            self.assertIn(before, ts_set)
            self.assertIn(after, ts_set)
            # 交界间隔 = 静默 + 段尾收缩（≤(bucket-1)×poll），显著大于段内间隔
            self.assertGreater(after - before, 4 * meta["bucket"] * poll)
        # 非交界的相邻间隔全部 == bucket×poll（段内零假断线）
        gap_pairs = {(b, a) for b, a in gaps}
        for x, y in zip(pts, pts[1:]):
            pair = (x["timestamp"], y["timestamp"])
            d = y["timestamp"] - x["timestamp"]
            if pair in gap_pairs:
                self.assertGreater(d, meta["bucket"] * poll)
            else:
                self.assertEqual(d, meta["bucket"] * poll,
                                 "段内间隔必须严格一致（否则前端精确模式失效）")

    def test_single_point_segment_preserved(self):
        """单点段保真：两处长静默夹 1 点孤段——短段（≤bucket）逐点保留，
        孤点以原 timestamp 出现在输出中，且其两侧交界均检出。"""
        s0 = 1_700_000_000
        seg1 = _cont(1200, 2, t0=s0)
        lone_ts = s0 + 1200 * 2 + 60
        lone = _mk_samples([2], t0=lone_ts)[:1]  # 单点：空间隔列表会返回 []，孤段须给一个间隔
        seg3 = _cont(1200, 2, t0=lone_ts + 60)
        raw = seg1 + lone + seg3                  # 2401 点 → bucket=2
        pts, gaps, meta = self._run(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(len(gaps), 2)
        lone_out = [p for p in pts if p["timestamp"] == lone_ts]
        self.assertEqual(len(lone_out), 1, "孤点必须逐点保留（不被桶合并吃掉）")
        # 孤点两侧都是交界
        self.assertTrue(any(b == lone_ts or a == lone_ts for b, a in gaps))

    def test_gap_spanning_buckets_never_merge(self):
        """跨缺口不合并：构造段长 = bucket+1（合并必产生 2 桶），两段之间
        静默 30s。断言没有任何输出桶的时间窗跨过静默（桶首 ts 单调且
        桶内成员同段——用求和字段守恒间接钉扎：跨段合并会丢/重 delta）。"""
        s0 = 1_700_000_000
        seg1 = _cont(1500, 2, t0=s0)
        seg2 = _cont(1500, 2, t0=s0 + 1500 * 2 + 30)
        raw = seg1 + seg2
        pts, gaps, meta = self._run(raw)
        self.assertEqual(len(gaps), 1)
        # 求和字段严格守恒 = 每个原始点恰好进入一个输出桶（不跨段、不丢失）
        self.assertEqual(sum(p["output_delta"] for p in raw),
                         sum(p["output_delta"] for p in pts))
        self.assertEqual(sum(p["prompt_delta"] for p in raw),
                         sum(p["prompt_delta"] for p in pts))

    # ---------- 空闲：时间轴持续推进，零缺口 ----------

    def test_idle_continuous_no_gaps(self):
        """空闲：TPS/delta 全 0（或 None）但 timestamp 持续推进——空闲不是
        缺口；降采样正常、gaps=[]。"""
        raw = _cont(2500, 2)
        for s in raw:
            s["prompt_tps"] = 0.0
            s["decode_tps"] = 0.0
            s["prompt_delta"] = 0
            s["output_delta"] = 0
        pts, gaps, meta = self._run(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(gaps, [])
        self.assertLessEqual(len(pts), 2000)

    # ---------- 间隔热改：双向都不误报 ----------

    def test_hot_change_2s_to_10s_no_false_gaps(self):
        """热改 2s→10s（无静默）：中位间隔落在 10s 档 → 阈值 30s → 零缺口。"""
        seg1 = _cont(1500, 2, t0=1_700_000_000)
        seg2 = _cont(1500, 10, t0=1_700_000_000 + 1500 * 2)
        pts, gaps, meta = self._run(seg1 + seg2)
        self.assertTrue(meta["applied"])
        self.assertEqual(gaps, [], "节奏热改不是采集缺口")

    def test_hot_change_10s_to_2s_no_false_gaps(self):
        """热改 10s→2s（无静默）：旧节奏段间隔 10s > 3×中位(2s)=6s，但
        10s 值出现 ≥5% 间隔数 → 节奏频次豁免，不误报为缺口。"""
        seg1 = _cont(1500, 10, t0=1_700_000_000)
        seg2 = _cont(1500, 2, t0=1_700_000_000 + 1500 * 10)
        pts, gaps, meta = self._run(seg1 + seg2)
        self.assertTrue(meta["applied"])
        self.assertEqual(gaps, [], "热改后的旧节奏段不是缺口（频次豁免）")

    # ---------- 边界 ----------

    def test_passthrough_identity(self):
        """n≤2000：原样返回（同一对象语义）、applied=False、gaps=[]。"""
        raw = _cont(2000, 2)
        pts, gaps, meta = self._run(raw)
        self.assertFalse(meta["applied"])
        self.assertEqual(len(pts), 2000)
        self.assertEqual(gaps, [])
        self.assertEqual(meta["raw_points"], 2000)
        self.assertEqual(meta["kept"], 2000)

    def test_monotonic_timestamps(self):
        """输出时间戳严格单调（前端 _isolatedPoints/tooltip 索引依赖）。"""
        s0 = 1_700_000_000
        raw = (_cont(1200, 2, t0=s0) + _cont(1200, 2, t0=s0 + 1200 * 2 + 90))
        pts, gaps, meta = self._run(raw)
        for a, b in zip(pts, pts[1:]):
            self.assertLess(a["timestamp"], b["timestamp"])


class TestThroughputEndpointGaps(unittest.TestCase):
    """端点级：/api/throughput 响应携带 gaps + downsample 元数据
    （红：旧响应无这两个键）。"""

    def setUp(self):
        # ignore_cleanup_errors：portal 线程/请求线程创建的 db._conn 在
        # tearDown 时仍持有文件句柄（Windows 锁），跳过清理错误即可。
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _client(self, n_rows, poll):
        db = Database(self.tmp / "tp_gaps.db")
        collector = MetricsCollector(make_config(), db)
        # 黑孔 fetch（不碰真实网络；lifespan 立即采集会落 1 条 baseline）
        async def _fetch_parsed():
            return parse_metrics(
                "llamacpp:prompt_tokens_total 100\n"
                "llamacpp:tokens_predicted_total 50\n")
        collector._fetch_parsed = _fetch_parsed
        async def _fetch_slots():
            return None
        collector._fetch_slots = _fetch_slots
        # 直接 SQL 灌 n_rows 行（绕过逐轮采集；ts 取整型秒、结尾贴近 now）。
        # 先 db._connect() 建表再弃用其主线程连接：主线程不得预占 db._conn，
        # 否则 lifespan（portal 线程）复用主线程连接触发 check_same_thread
        # 竞态；灌数用独立连接（INSERT 失败会跳过 close，连带 tearDown
        # 清理 PermissionError——文件锁）。
        db._connect()
        db._conn = None
        now = int(time.time())
        conn = sqlite3.connect(str(db.path), timeout=5)
        conn.executemany(
            "INSERT INTO live_samples(timestamp, prompt_tps, decode_tps,"
            " prompt_delta, output_delta, requests_processing, busy_slots)"
            " VALUES(?,?,?,?,?,?,?)",
            [(now - (n_rows - i) * poll,
              1.0 + (i % 7), 2.0 + (i % 5), 10, 20, 1, 1)
             for i in range(n_rows)])
        conn.commit()
        conn.close()
        app = build_app(db, collector)
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_endpoint_shape_small_window(self):
        """小窗口（n≤2000）：响应含 gaps=[] + downsample.applied=False。"""
        client = self._client(500, 2)
        data = client.get("/api/throughput", params={"minutes": 60}).json()
        self.assertIn("gaps", data)
        self.assertIn("downsample", data)
        self.assertEqual(data["gaps"], [])
        self.assertFalse(data["downsample"]["applied"])

    def test_endpoint_downsamples_large_window(self):
        """大窗口（2600 行@2s，minutes=1440 全入窗）：samples ≤2000、
        downsample.applied=True、持续数据 gaps=[]、原始计数守恒。"""
        client = self._client(2600, 2)
        data = client.get("/api/throughput", params={"minutes": 1440}).json()
        self.assertTrue(data["downsample"]["applied"])
        self.assertEqual(data["downsample"]["raw_points"], 2601,
                         "lifespan baseline 会追加 1 行")
        self.assertLessEqual(len(data["samples"]), 2000)
        self.assertEqual(data["gaps"], [])


class TestMixedCadenceGaps(unittest.TestCase):
    """1.6.0 RC三节：混合节奏（采样周期热改）缺口识别。

    旧实现「全局中位 + 5% 频次豁免」对混合节奏不足：
    - 5000×2s + 100×10s：10s 段仅占全部间隔 ~2% < 5% → 不豁免 →
      ~100 个假缺口（任务书实测「误判 100 处断连」）；
    - 120×10s + 600×2s（直通，n≤2000）：旧版硬编码 gaps=[]，前端退回
      poll×3 间隔启发式 → 10s 段全被判断连（任务书「误判 120 处断连」）
      ——降采样/非降采样缺口语义分叉。
    新契约：局部节奏（连续 ≥3 个相同间隔 = 节奏段，豁免）+ 频次豁免（OR）
    + 直通路径也返回真实 gaps（语义统一，前端按 gaps 键精确断线）。
    """

    T0 = 1_700_000_000

    def test_downsampled_mixed_cadence_no_false_gaps(self):
        """5000×2s + 100×10s（降采样路径）：10s 段为局部节奏，零假缺口
        （旧版 5% 豁免不足 → ~100 假缺口）。"""
        raw = _cont(5000, 2, t0=self.T0) + _cont(100, 10, t0=self.T0 + 5000 * 2)
        pts, gaps, meta = _downsample_throughput(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(gaps, [], "10s 段（99 连续间隔）为局部节奏，不是缺口")

    def test_passthrough_returns_real_gaps(self):
        """直通（n≤2000）也做真实缺口识别——语义统一：600×2s + 60s 采集
        中断 + 120×10s → 恰 1 个真实缺口；旧版硬编码 gaps=[]（前端启发式
        接管 → 10s 段 120 处假断连）。"""
        seg1 = _cont(600, 2, t0=self.T0)
        hole_ts = self.T0 + 600 * 2 + 60   # 60s 采集中断
        seg2 = _cont(120, 10, t0=hole_ts)
        raw = seg1 + seg2
        pts, gaps, meta = _downsample_throughput(raw)
        self.assertFalse(meta["applied"])
        self.assertEqual(len(pts), 720)
        self.assertEqual(len(gaps), 1, "只有 60s 采集中断是真实缺口")
        self.assertEqual(gaps[0], [seg1[-1]["timestamp"], seg2[0]["timestamp"]])

    def test_rhythm_change_after_true_gap(self):
        """2s 海 + 孤立 62s 间隔 + 10s 海：62s 孤立（run=1）→ 真实缺口；
        10s 海（99 连续）→ 局部节奏豁免。合计恰 1 处缺口。"""
        intervals = [2] * 500 + [62] + [10] * 99
        raw = _mk_samples(intervals, t0=self.T0)
        pts, gaps, meta = _downsample_throughput(raw)
        self.assertFalse(meta["applied"])   # 601 点 ≤ 2000 直通
        self.assertEqual(len(gaps), 1)

    def test_rhythm_run_minimum_three(self):
        """局部节奏最小连续数 = 3：孤立 10s（run=1）→ 真实缺口；
        3 连 10s（run=3）→ 节奏豁免。"""
        iso = _mk_samples([2] * 500 + [10] + [2] * 500, t0=self.T0)
        _, gaps1, _ = _downsample_throughput(iso)
        self.assertEqual(len(gaps1), 1, "孤立 10s 间隔应识别为真实缺口")
        run3 = _mk_samples([2] * 500 + [10, 10, 10] + [2] * 500, t0=self.T0)
        _, gaps2, _ = _downsample_throughput(run3)
        self.assertEqual(gaps2, [], "3 连 10s = 局部节奏，不是缺口")


class TestCadenceJitter(unittest.TestCase):
    """1.6.0 验收④：调度抖动与已知中断记录。

    复现（任务书）：5000×2s + 25×[9,10,11,10] 交替——真实采集调度误差使
    「连续 ≥3 相同间隔」不成立（run 全为长度 1），旧版产 ~100 处假缺口。
    修复：局部周期容差（居中 ±5 邻域中位 + 容差）与 run 豁免 OR；
    已知中断记录（data_gaps llama/application 源）优先——节奏豁免也强制断线。
    """

    T0 = 1_700_000_000

    def test_jittered_cadence_no_false_gaps(self):
        """5000×2s + 25×[9,10,11,10]（降采样路径）：调度抖动零假缺口。"""
        jitter = [9, 10, 11, 10] * 25          # 100 间隔，run 全为长度 1
        raw = (_cont(5000, 2, t0=self.T0)
               + _mk_samples(jitter, t0=self.T0 + 5000 * 2))
        pts, gaps, meta = _downsample_throughput(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(gaps, [], "9/10/11/10 抖动 = 局部节奏（周期容差），不是缺口")

    def test_real_outage_still_breaks_with_jitter(self):
        """2s 海 + 62s 真实中断 + 抖动海：中断仍断线、抖动不误报。"""
        jitter = [9, 10, 11, 10] * 25
        intervals = [2] * 2500 + [62] + jitter
        raw = _mk_samples(intervals, t0=self.T0)
        pts, gaps, meta = _downsample_throughput(raw)
        self.assertTrue(meta["applied"])
        self.assertEqual(len(gaps), 1, "只有 62s 中断是真实缺口")

    def test_known_gaps_overlay_passthrough(self):
        """已知中断记录优先：10s 节奏中 12s delta（容差豁免）+ known_gaps
        → 强制断线；无 known_gaps → 不断线。"""
        intervals = [10] * 250 + [12] + [10] * 250
        raw = _mk_samples(intervals, t0=self.T0)
        _, gaps0, _ = _downsample_throughput(raw)
        self.assertEqual(gaps0, [], "12s≈10s 节奏（容差 2.5s）——无已知记录不断线")
        t_a = self.T0 + 250 * 10   # 12s delta 的样本对：(t_a, t_a+12)
        _, gaps1, _ = _downsample_throughput(raw, known_gaps=[(t_a + 1, t_a + 11)])
        self.assertEqual(len(gaps1), 1, "已知中断记录跨越样本对 → 强制断线")

    def test_known_gaps_overlay_downsampled(self):
        """同上但走降采样路径（>2000 点）。"""
        intervals = [10] * 1300 + [12] + [10] * 1299
        raw = _mk_samples(intervals, t0=self.T0)
        self.assertGreater(len(raw), 2000)
        t_a = self.T0 + 1300 * 10
        _, gaps0, meta0 = _downsample_throughput(raw)
        self.assertTrue(meta0["applied"])
        self.assertEqual(gaps0, [], "无已知记录：节奏豁免零缺口")
        _, gaps1, _ = _downsample_throughput(raw, known_gaps=[(t_a + 1, t_a + 11)])
        self.assertEqual(len(gaps1), 1, "已知中断记录 → 降采样后仍强制断线")


if __name__ == "__main__":
    unittest.main()
