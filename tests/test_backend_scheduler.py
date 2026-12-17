"""
test_backend_scheduler.py — 1.5.0 阶段三：BackendScheduler 注册表

覆盖（AUDIT_1.5.0 §3.4 C3/C4 修复）：
1. start_loop：周期执行 + 诊断（runs/last_run_at/task_state）；
2. 异常双保险：work 抛错 -> last_error/consecutive_failures，循环不退出；
3. set_interval/pause/resume 经注册表路由到 DeadlineScheduler；
4. provider 惰性物化 + 引用刷新（组件重建调度器场景）；
5. audit 输出形状（spec 要求 8 字段全集）；
6. 未知任务/非法参数 -> False；oneshot 不可周期控制。

驱动方式：真实 asyncio 计时 + 宽松窗口（与 test_scheduler_v2 一致）。
"""
from __future__ import annotations

import asyncio
import time
import unittest

from backend_scheduler import BackendScheduler, ScheduledTask


def _run(coro):
    return asyncio.run(coro)


class BackendSchedulerTests(unittest.TestCase):
    def test_start_loop_runs_and_reports(self):
        async def main():
            reg = BackendScheduler()
            calls = []

            async def work():
                calls.append(1)

            entry = reg.start_loop("t-ok", "test", 0.05, work)
            await asyncio.sleep(0.4)
            n = len(calls)
            entry.task.cancel()
            try:
                await entry.task
            except asyncio.CancelledError:
                pass
            return reg, n

        reg, n = _run(main())
        self.assertGreaterEqual(n, 3, "0.05s 间隔 0.4s 内应至少 3 轮")
        audit = reg.audit()
        row = next(r for r in audit["tasks"] if r["name"] == "t-ok")
        self.assertEqual(row["runs"], n)
        self.assertIsNotNone(row["last_run_at"])
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["category"], "test")
        self.assertEqual(row["kind"], "deadline")
        self.assertGreaterEqual(audit["task_count"], 1)

    def test_exception_double_insurance(self):
        async def main():
            reg = BackendScheduler()
            calls = []

            async def work():
                calls.append(1)
                raise RuntimeError("boom")  # 每轮都炸：循环必须存活

            entry = reg.start_loop("t-exc", "test", 0.05, work)
            await asyncio.sleep(0.3)
            entry.task.cancel()
            try:
                await entry.task
            except asyncio.CancelledError:
                pass
            return reg

        reg = _run(main())
        audit = reg.audit()
        row = next(r for r in audit["tasks"] if r["name"] == "t-exc")
        self.assertGreaterEqual(row["runs"], 3, "异常轮后循环必须继续")
        self.assertIn("RuntimeError: boom", row["last_error"] or "")
        self.assertGreaterEqual(row["consecutive_failures"], 2)
        # 成功轮清零语义（另一任务验证）
        async def main2():
            reg2 = BackendScheduler()
            state = {"fail": True}

            async def work2():
                if state["fail"]:
                    raise ValueError("first")

            entry2 = reg2.start_loop("t-recover", "test", 0.05, work2)
            await asyncio.sleep(0.15)
            state["fail"] = False
            await asyncio.sleep(0.15)
            entry2.task.cancel()
            try:
                await entry2.task
            except asyncio.CancelledError:
                pass
            return reg2

        reg2 = _run(main2())
        row2 = next(r for r in reg2.audit()["tasks"] if r["name"] == "t-recover")
        self.assertIsNone(row2["last_error"], "成功轮应清空 last_error")
        self.assertEqual(row2["consecutive_failures"], 0)

    def test_control_routes_to_scheduler(self):
        async def main():
            reg = BackendScheduler()
            calls = []

            async def work():
                calls.append(1)

            entry = reg.start_loop("t-ctl", "test", 0.5, work)
            await asyncio.sleep(0.1)
            self.assertTrue(reg.pause("t-ctl"))
            n_paused_at = len(calls)
            await asyncio.sleep(0.4)          # 暂停期（0.5s 间隔）不应有新轮
            n_during = len(calls)
            self.assertTrue(reg.resume("t-ctl"))
            self.assertTrue(reg.set_interval("t-ctl", 0.05))
            await asyncio.sleep(0.35)         # 0.05s 间隔 -> 明显加速
            n_after = len(calls)
            entry.task.cancel()
            try:
                await entry.task
            except asyncio.CancelledError:
                pass
            return n_paused_at, n_during, n_after, reg

        n0, n1, n2, reg = _run(main())
        self.assertLessEqual(n1, n0 + 1, "暂停期至多一个在途轮")
        self.assertGreaterEqual(n2 - n1, 3, "set_interval(0.05) 后应加速")
        audit = reg.audit()
        row = next(r for r in audit["tasks"] if r["name"] == "t-ctl")
        self.assertGreaterEqual(row["diagnostics"]["interval_changes"], 1)

    def test_unknown_and_invalid(self):
        reg = BackendScheduler()
        self.assertFalse(reg.set_interval("nope", 1.0))
        self.assertFalse(reg.pause("nope"))
        self.assertFalse(reg.resume("nope"))

        async def main():
            entry = reg.start_loop("t-inv", "test", 0.5,
                                   lambda: asyncio.sleep(0))
            await asyncio.sleep(0)  # 让循环启动一轮
            self.assertFalse(reg.set_interval("t-inv", 0))
            self.assertFalse(reg.set_interval("t-inv", -1))
            self.assertFalse(reg.set_interval("t-inv", "x"))
            entry.task.cancel()
            try:
                await entry.task
            except asyncio.CancelledError:
                pass

        _run(main())

    def test_provider_lazy_and_refresh(self):
        from scheduling import DeadlineScheduler

        reg = BackendScheduler()
        holder = {}

        def provider():
            return {"comp-a": ("comp", holder["sched"])} if "sched" in holder else {}

        reg.add_provider(provider)
        # 未物化：audit 不含 comp-a
        self.assertNotIn("comp-a", [r["name"] for r in reg.audit()["tasks"]])
        # 物化后出现（即使 provider 之后"消失"，缓存条目保持审计可见）
        holder["sched"] = DeadlineScheduler(0.05, name="comp-a")
        names = [r["name"] for r in reg.audit()["tasks"]]
        self.assertIn("comp-a", names)
        # 组件重建调度器 -> provider 刷新引用（同名条目同一性保持）
        holder["sched"] = DeadlineScheduler(0.9, name="comp-a-v2")
        self.assertTrue(reg.set_interval("comp-a", 0.25))
        row = next(r for r in reg.audit()["tasks"] if r["name"] == "comp-a")
        self.assertEqual(row["interval_ms"], 250)
        # provider 抛异常 -> 不影响 audit
        def bad():
            raise RuntimeError("provider down")
        reg.add_provider(bad)
        self.assertGreaterEqual(reg.audit()["task_count"], 1)

    def test_oneshot_not_controllable(self):
        async def main():
            reg = BackendScheduler()

            async def work():
                await asyncio.sleep(0.05)

            task = asyncio.ensure_future(work())
            reg.register_oneshot("t-once", "test", task)
            await task
            self.assertFalse(reg.pause("t-once"))
            self.assertFalse(reg.set_interval("t-once", 1.0))
            audit = reg.audit()
            row = next(r for r in audit["tasks"] if r["name"] == "t-once")
            self.assertEqual(row["kind"], "oneshot")
            self.assertEqual(row["task_state"], "done")
            self.assertIsNone(row["interval_ms"])

        _run(main())


class SchedulerStalenessTests(unittest.TestCase):
    """1.5.0 C8：audit staleness 字段（与 /api/*/live 域级新鲜度同口径：
    age = now - last_run_at；fresh <=3x interval / delayed <=10x / stale >10x；
    从未运行或 interval 未知 -> unknown；paused 不豁免——直接构造条目验证）。"""

    def _task(self, interval_s, last_run_at):
        t = ScheduledTask("t-stale", "test", "deadline",
                          sched=None, task=None, interval_s=interval_s)
        t.last_run_at = last_run_at
        return t

    def test_never_run_unknown(self):
        row = self._task(10.0, None).to_audit()
        self.assertEqual(row["staleness"], {"age_ms": None, "status": "unknown"})

    def test_fresh_within_3x(self):
        row = self._task(10.0, time.time() - 5).to_audit()
        self.assertEqual(row["staleness"]["status"], "fresh")
        self.assertGreaterEqual(row["staleness"]["age_ms"], 4000)

    def test_delayed_within_10x(self):
        # interval 10s：3x=30 < 50 <= 10x=100 -> delayed
        row = self._task(10.0, time.time() - 50).to_audit()
        self.assertEqual(row["staleness"]["status"], "delayed")

    def test_stale_beyond_10x(self):
        row = self._task(10.0, time.time() - 200).to_audit()
        self.assertEqual(row["staleness"]["status"], "stale")

    def test_invalid_interval_unknown(self):
        row = self._task(None, time.time() - 50).to_audit()
        self.assertEqual(row["staleness"]["status"], "unknown")

    def test_provider_sched_last_run_fallback(self):
        """1.5.0 C8 修复：provider 注册任务（无 work 包装器）entry.last_run_at
        恒 None -> 回退读 sched.last_run_at；interval 回退 sched.interval；
        runs 回退 round_count（审计不得显示 0 运行却带着 N 轮诊断）。"""
        from scheduling import DeadlineScheduler

        sched = DeadlineScheduler(10.0, name="comp-x")
        sched.last_run_at = time.time() - 50   # 3x=30 < 50 <= 10x=100 -> delayed
        sched.round_count = 13
        t = ScheduledTask("comp-x", "comp", "deadline", sched=sched, task=None)
        row = t.to_audit()
        self.assertEqual(row["staleness"]["status"], "delayed")
        self.assertIsNotNone(row["last_run_at"])
        self.assertEqual(row["interval_ms"], 10000)
        self.assertEqual(row["runs"], 13)
        # 包装器自有记录优先于 sched 回退
        t2 = self._task(10.0, time.time() - 5)   # fresh（自有 last_run_at）
        t2.sched = sched                          # sched 指向 50s 前
        self.assertEqual(t2.to_audit()["staleness"]["status"], "fresh")


if __name__ == "__main__":
    unittest.main()
