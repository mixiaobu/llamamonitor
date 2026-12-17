"""
test_scheduler_v2.py — 1.5.0 阶段三：DeadlineScheduler 运行时控制 API

覆盖（审计 C4 修复）：
1. set_interval：热改间隔下轮生效（不补跑），interval_changes 计数；
2. set_interval 在 run() 启动前调用：仅更新属性，无异常；
3. pause：暂停期不执行 work；resume：恢复且以 now+interval 重锚（不追赶）；
4. pause 期间 set_interval：恢复/等待唤醒后按新间隔执行；
5. 既有语义回归：单轮异常不杀循环（run 循环重写后）。

驱动方式与 test_realtime_133.SchedulerTests 一致：真实 asyncio 计时 +
宽松断言窗口（Windows 定时器粒度/负载抖动余量）。
"""
from __future__ import annotations

import asyncio
import unittest

from scheduling import DeadlineScheduler


class SchedulerControlTests(unittest.TestCase):
    def test_set_interval_speeds_up_next_round(self):
        """set_interval 后轮次加速（下轮生效，不补跑旧节奏）。"""
        sched = DeadlineScheduler(0.5, name="t-fast")
        calls = []

        async def work():
            calls.append(1)

        async def drive():
            task = asyncio.ensure_future(sched.run(work))
            for _ in range(5):
                await asyncio.sleep(0)
            await asyncio.sleep(1.2)          # ~2 轮（0.5s 间隔）
            n_before = len(calls)
            sched.set_interval(0.1)           # 热改为 0.1s
            await asyncio.sleep(0.6)          # ~6 轮
            n_after = len(calls)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return n_before, n_after

        n_before, n_after = asyncio.run(drive())
        self.assertGreaterEqual(n_before, 1, "慢间隔阶段至少 1 轮")
        self.assertLessEqual(n_before, 3, "慢间隔阶段不得远超 3 轮（不补跑）")
        gained = n_after - n_before
        self.assertGreaterEqual(gained, 3, f"热改 0.1s 后 0.6s 内应明显加速（实际 +{gained}）")
        self.assertEqual(sched.interval_changes, 1)
        self.assertAlmostEqual(sched.interval, 0.1)

    def test_set_interval_before_run(self):
        """run() 未启动时 set_interval 仅更新属性（首轮 deadline 自然用新值）。"""
        sched = DeadlineScheduler(1.0, name="t-early")
        sched.set_interval(0.25)
        self.assertAlmostEqual(sched.interval, 0.25)
        self.assertEqual(sched.interval_changes, 1)
        with self.assertRaises(ValueError):
            sched.set_interval(0)
        with self.assertRaises(ValueError):
            sched.set_interval(-1)

    def test_pause_blocks_rounds_resume_reanchors(self):
        """pause 期不执行 work；resume 后以 now+interval 重锚（暂停不计入追赶）。"""
        sched = DeadlineScheduler(0.15, name="t-pause")
        calls = []

        async def work():
            calls.append(1)

        async def drive():
            task = asyncio.ensure_future(sched.run(work))
            for _ in range(5):
                await asyncio.sleep(0)
            await asyncio.sleep(0.5)          # ~3 轮
            n_run = len(calls)
            self.assertTrue(n_run >= 1)
            sched.pause()
            self.assertTrue(sched.paused)
            await asyncio.sleep(0.6)          # 暂停期：不得有新轮次
            n_paused = len(calls)
            sched.resume()
            self.assertFalse(sched.paused)
            await asyncio.sleep(0.55)         # 恢复后 ~3 轮
            n_resumed = len(calls)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return n_run, n_paused, n_resumed

        n_run, n_paused, n_resumed = asyncio.run(drive())
        # 语义契约：pause() 在一轮内生效——in-flight/临界轮最多 +1，之后静默
        self.assertLessEqual(n_paused, n_run + 1,
                             f"暂停期至多一个在途轮次（{n_run} -> {n_paused}）")
        self.assertGreaterEqual(n_resumed - n_paused, 2, "resume 后应继续执行")

    def test_set_interval_while_paused(self):
        """暂停期间 set_interval：属性即时更新，恢复后按新间隔执行。"""
        sched = DeadlineScheduler(0.5, name="t-pi")
        sched.pause()
        sched.set_interval(0.1)
        self.assertAlmostEqual(sched.interval, 0.1)
        self.assertTrue(sched.paused)

        calls = []

        async def work():
            calls.append(1)

        async def drive():
            task = asyncio.ensure_future(sched.run(work))
            for _ in range(5):
                await asyncio.sleep(0)
            await asyncio.sleep(0.3)          # 暂停期 0 轮
            self.assertEqual(len(calls), 0)
            sched.resume()
            await asyncio.sleep(0.4)          # 新间隔 0.1s -> ~4 轮
            n = len(calls)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return n

        n = asyncio.run(drive())
        self.assertGreaterEqual(n, 2, "恢复后按新间隔（0.1s）执行")

    def test_single_round_exception_does_not_kill_loop(self):
        """run 循环重写回归：单轮异常只记日志，循环继续。"""
        sched = DeadlineScheduler(0.1, name="t-exc")
        calls = []

        async def work():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")

        async def drive():
            task = asyncio.ensure_future(sched.run(work))
            await asyncio.sleep(0.5)
            n = len(calls)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return n

        n = asyncio.run(drive())
        self.assertGreaterEqual(n, 2, "首轮异常后循环必须继续")

    def test_last_run_at_recorded_per_round(self):
        """1.5.0 C8：每轮开始记录 wall last_run_at（audit staleness 数据源——
        provider 注册任务不经注册表包装器，BackendScheduler 回退读本字段）。"""
        import time as _time

        sched = DeadlineScheduler(0.1, name="t-lra")
        calls = []

        async def work():
            calls.append(1)

        async def drive():
            self.assertIsNone(sched.last_run_at, "run() 前不得有记录")
            task = asyncio.ensure_future(sched.run(work))
            await asyncio.sleep(0.35)          # ~3 轮（0.1s 间隔）
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(drive())
        self.assertGreaterEqual(sched.round_count, 2)
        self.assertIsNotNone(sched.last_run_at)
        # 轮初记录：last_run_at 必须在最近一次运行附近（不是 run() 启动时刻）
        self.assertLess(abs(_time.time() - sched.last_run_at), 1.0)


if __name__ == "__main__":
    unittest.main()