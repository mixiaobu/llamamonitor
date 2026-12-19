# -*- coding: utf-8 -*-
"""
tests/test_interval_hot_reload.py — 1.6 项6：llama.cpp 采集间隔热修改——9 组变更。

apply_config_update 必须走 DeadlineScheduler.set_interval（唤醒+重锚）：run()
每轮锚定 deadline（轮首 deadline = 轮首 + interval）且不自重锚，直接赋
interval 属性会让旧周期跑到自然到期（如 60s 改 2s 后首轮仍等旧 deadline）。
覆盖：
1. 9 组间隔变更（60→2 等：加速/减速/边界 1s/对称对）——set_interval 路径
   + interval_changes 计数 + collector/_gaps 快照同步；
2. 真实时钟节拍：60s 热改 1s（PUT 下限）后 ~2.2s 内出现新轮次（60→2
   全路径由 scripts/verify_intervals.py 实进程验证承载）；
3. _warm_sched 未创建（循环协程未启动）：apply_config_update 不抛、
   属性照常推进。

风格与 test_runtime_config.py 一致：标准库 unittest + tempfile，不碰真实
%LOCALAPPDATA%\\LlamaMonitor。
在项目根目录运行：
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import config as cfgmod
from configutil import make_loaded
from runtime_config import RuntimeConfigManager


class LlamaIntervalHotReloadTests(unittest.TestCase):
    """1.6 项6：llama.cpp 采集间隔热修改——9 组变更。"""

    # 9 组变更（任务书"60→2 等"）：加速 / 减速 / 边界（1s 最小）/ 对称对
    CHANGES = [
        (60.0, 2.0), (2.0, 60.0), (30.0, 1.0), (1.0, 30.0),
        (5.0, 3.0), (3.0, 5.0), (10.0, 1.0), (1.0, 10.0),
        (15.0, 3.0),
    ]

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg_file = self.tmp / "config.json"
        # 默认配置落盘（load_config 语义：文件存在且合法）
        self.cfg_file.write_text(
            json.dumps(cfgmod.get_default_config(), ensure_ascii=False),
            encoding="utf-8",
        )
        self.cfg = cfgmod.AppConfig.default()
        self.loaded = make_loaded(self.cfg, self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def _collector_with_sched(self, interval):
        """注入真实 DeadlineScheduler（模拟循环协程首步创建，collector.py
        llama-warm）；返回 (collector, 独立 mgr)——每对变更独立订阅者，
        避免累积通知旧 collector。interval=None 表示不注入（未创建路径）。"""
        from collector import MetricsCollector
        from scheduling import DeadlineScheduler

        collector = MetricsCollector(self.cfg, db=None)
        if interval is not None:
            collector._warm_sched = DeadlineScheduler(
                interval, collector.clock, name="llama-warm-test")
        mgr = RuntimeConfigManager(self.loaded, db=None)
        mgr.add_subscriber(collector)
        return collector, mgr

    def test_nine_change_sets_go_through_set_interval(self):
        """9 组变更：set_interval 路径 + interval_changes 计数 + 快照同步。"""
        for old, new in self.CHANGES:
            with self.subTest(change=f"{old}->{new}"):
                collector, mgr = self._collector_with_sched(old)
                sched = collector._warm_sched
                result = mgr.commit(
                    {"collector": {"poll_interval_seconds": new}})
                self.assertTrue(result["success"])
                self.assertAlmostEqual(
                    sched.interval, new,
                    msg="set_interval 未生效（旧 bug：直接赋 interval 属性，"
                        "旧周期跑到自然到期）")
                self.assertEqual(
                    sched.interval_changes, 1,
                    msg="interval_changes 应 +1（set_interval 路径）")
                self.assertAlmostEqual(collector.interval, new)
                self.assertAlmostEqual(collector._gaps.interval, new)

    def test_hot_change_speeds_up_real_clock(self):
        """真实时钟节拍：60s 热改 1s（PUT 下限）后 ~2.2s 内 ≥2 轮。

        旧 bug（直接赋 interval 属性）下 60s 内无新轮 → gained=0 即失败。
        """
        collector, mgr = self._collector_with_sched(60.0)
        sched = collector._warm_sched
        calls = []

        async def work():
            calls.append(1)

        async def drive():
            task = asyncio.ensure_future(sched.run(work))
            await asyncio.sleep(0.4)
            n_before = len(calls)
            result = mgr.commit(
                {"collector": {"poll_interval_seconds": 1}})
            self.assertTrue(result["success"])
            await asyncio.sleep(2.2)
            n_after = len(calls)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return n_before, n_after

        n_before, n_after = asyncio.run(drive())
        self.assertLessEqual(
            n_before, 1,
            "60s 间隔阶段至多 1 个在途轮次（run() 锚定 deadline，不补跑）")
        gained = n_after - n_before
        self.assertGreaterEqual(
            gained, 2,
            f"热改 1s 后 2.2s 内应 ≥2 轮（实际 +{gained}）——为 0 即 "
            "set_interval 唤醒+重锚未生效")
        self.assertLessEqual(gained, 5, f"轮次异常多（+{gained}），疑似补跑")

    def test_apply_before_loop_start_does_not_raise(self):
        """_warm_sched 未创建（循环协程未启动）：不抛异常、属性照常推进。"""
        collector, mgr = self._collector_with_sched(None)
        self.assertIsNone(collector._warm_sched)
        result = mgr.commit(
            {"collector": {"poll_interval_seconds": 2.0}})
        self.assertTrue(result["success"])
        self.assertAlmostEqual(collector.interval, 2.0)
        self.assertAlmostEqual(collector._gaps.interval, 2.0)


if __name__ == "__main__":
    unittest.main()