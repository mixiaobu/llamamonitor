"""
backend_scheduler.py — 1.5.0 阶段三：后端任务统一注册表（BackendScheduler）

审计来源：AUDIT_1.5.0.md §3.4（C3/C4——28 个前端任务全局常跑无页面暂停；
后端 20 个周期任务散落各处、无运行时控制、无统一审计面）。

职责：
1. 统一登记后端全部周期/一次性任务（lifespan 装配的 gpu/system/backup/
   update/collector-supervisor，以及 collector/runtime/strata 内部经
   provider 暴露的 DeadlineScheduler）；
2. 运行时控制：set_interval（热改间隔，下轮生效）/ pause / resume——
   全部落到 DeadlineScheduler 的新控制 API（scheduling.py 1.5.0）；
3. 诊断聚合：GET /api/scheduler/audit 输出每任务
   name/category/kind/interval/paused/runs/last_run/last_error/
   overrun/round_count/task_state（spec §四 阶段三 要求 8）。

线程模型：全部任务运行在同一事件循环（lifespan 内创建）；audit/控制
仅由 async 端点调用——无跨线程访问，不加锁。

兼容性：注册失败/组件缺失绝不影响采集主路径（server 侧全部 try/except）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Callable, Optional

from scheduling import DeadlineScheduler

logger = logging.getLogger(__name__)

# provider 契约：fn() -> {task_name: (category, DeadlineScheduler)}
# 值也允许 3 元组 (category, sched, task)——task 句柄仅用于审计 task_state。
SchedulerProvider = Callable[["dict"], dict]


class ScheduledTask:
    """注册表条目：一个后端任务（DeadlineScheduler 驱动或一次性）。"""

    __slots__ = ("name", "category", "kind", "sched", "task",
                 "interval_s", "last_run_at", "runs",
                 "last_error", "consecutive_failures")

    def __init__(self, name: str, category: str, kind: str,
                 sched: Optional[DeadlineScheduler] = None,
                 task: Optional[asyncio.Task] = None,
                 interval_s: Optional[float] = None) -> None:
        self.name = name
        self.category = category
        self.kind = kind            # "deadline" | "oneshot"
        self.sched = sched
        self.task = task
        self.interval_s = interval_s
        self.last_run_at: Optional[float] = None   # wall（time.time）
        self.runs: int = 0
        self.last_error: Optional[str] = None
        self.consecutive_failures: int = 0

    @property
    def paused(self) -> bool:
        return bool(self.sched is not None and self.sched.paused)

    @property
    def current_interval_s(self) -> Optional[float]:
        if self.sched is not None:
            return self.sched.interval
        return self.interval_s

    def task_state(self) -> str:
        t = self.task
        if t is None:
            return "none"
        if not t.done():
            return "running"
        return "cancelled" if t.cancelled() else "done"

    def to_audit(self) -> dict:
        """审计行（spec 要求 8 的字段全集 + 调度器原生诊断）。"""
        # 1.5.0 C8 修复：provider 注册任务（组件内部 DeadlineScheduler 自跑）
        # 不经 start_loop 的 work 包装器——entry.last_run_at 恒 None 而
        # diagnostics.round_count 在涨。回退读 sched.last_run_at（轮初记录，
        # 与包装器同一 wall 语义）；runs 同步回退 round_count（审计不得显示
        # "0 次运行"却带着 13 轮诊断）。从未运行 -> unknown。
        last_run = self.last_run_at
        if last_run is None and self.sched is not None:
            last_run = getattr(self.sched, "last_run_at", None)
        runs = self.runs
        if runs == 0 and self.sched is not None:
            runs = getattr(self.sched, "round_count", 0)
        row: dict = {
            "name": self.name,
            "category": self.category,
            "kind": self.kind,
            "paused": self.paused,
            "runs": runs,
            "last_run_at": (
                datetime.fromtimestamp(last_run).astimezone().isoformat()
                if last_run is not None else None),
            "last_error": self.last_error,
            "consecutive_failures": self.consecutive_failures,
            "task_state": self.task_state(),
        }
        interval_s = self.current_interval_s
        row["interval_ms"] = (
            int(round(interval_s * 1000)) if interval_s is not None else None)
        # 1.5.0 C8：调度器 audit 输出 staleness（与 /api/*/live 域级新鲜度同口径：
        # age = now - last_run_at；fresh <=3x interval / delayed <=10x / stale >10x；
        # 从未运行 -> unknown。paused 不豁免——暂停任务的数据年龄如实增长）。
        if last_run is None:
            row["staleness"] = {"age_ms": None, "status": "unknown"}
        else:
            age_ms = max(0.0, round((time.time() - last_run) * 1000, 1))
            if not interval_s or interval_s <= 0:
                st = "unknown"
            else:
                age_s = age_ms / 1000.0
                st = ("fresh" if age_s <= interval_s * 3
                      else "delayed" if age_s <= interval_s * 10 else "stale")
            row["staleness"] = {"age_ms": age_ms, "status": st}
        sched = self.sched
        if sched is not None:
            row["diagnostics"] = {
                "round_count": getattr(sched, "round_count", 0),
                "last_duration_s": round(getattr(sched, "last_duration_s", 0.0), 4),
                "overrun": bool(getattr(sched, "last_overrun", False)),
                "overrun_count": getattr(sched, "overrun_count", 0),
                "interval_changes": getattr(sched, "interval_changes", 0),
            }
        return row


class BackendScheduler:
    """
    后端任务注册表 + 运行时控制 + 审计聚合。

    用法（server.py lifespan）：
        registry = BackendScheduler()
        app.state.scheduler = registry
        entry = registry.start_loop("gpu-poll", "gpu", interval_s, work)
        registry.register_oneshot("update-auto-check", "update", task)
        registry.add_provider(collector.public_scheds)   # 组件内部调度器
    端点：
        GET /api/scheduler/audit            -> registry.audit()
        POST /api/scheduler/{name}/interval -> registry.set_interval(...)
        POST /api/scheduler/{name}/pause    -> registry.pause(...)
        POST /api/scheduler/{name}/resume   -> registry.resume(...)
    """

    def __init__(self) -> None:
        self._tasks: "dict[str, ScheduledTask]" = {}
        self._providers: "list[Callable[[], dict]]" = []
        self._provider_cache: "dict[str, ScheduledTask]" = {}

    # ---- 注册 ----

    def register_deadline(self, name: str, category: str,
                          sched: DeadlineScheduler,
                          task: Optional[asyncio.Task] = None,
                          interval_s: Optional[float] = None) -> ScheduledTask:
        """登记一个 DeadlineScheduler 驱动的任务（组件内部调度器）。"""
        entry = ScheduledTask(name, category, "deadline",
                              sched=sched, task=task, interval_s=interval_s)
        self._tasks[name] = entry
        return entry

    def register_oneshot(self, name: str, category: str,
                         task: Optional[asyncio.Task]) -> ScheduledTask:
        """登记一次性/锚点任务（无周期控制语义，仅审计可见性）。"""
        entry = ScheduledTask(name, category, "oneshot", task=task)
        self._tasks[name] = entry
        return entry

    def start_loop(self, name: str, category: str, interval_s: float,
                   work, clock=None) -> ScheduledTask:
        """
        创建 DeadlineScheduler + 诊断包装的常驻循环任务并登记。

        work 异常只记日志（last_error/consecutive_failures 反映在 audit），
        循环不退出；返回条目持有 sched/task 句柄（server 负责 shutdown 取消）。
        """
        sched = DeadlineScheduler(interval_s, clock, name=name)
        entry = ScheduledTask(name, category, "deadline",
                              sched=sched, interval_s=interval_s)

        async def _wrapped() -> None:
            entry.last_run_at = time.time()
            try:
                await work()
                entry.runs += 1
                entry.last_error = None
                entry.consecutive_failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 双保险：循环不杀
                entry.runs += 1
                entry.last_error = f"{type(exc).__name__}: {exc}"
                entry.consecutive_failures += 1
                logger.debug("后端任务 %s 轮异常（双保险）", name, exc_info=True)

        entry.task = asyncio.ensure_future(sched.run(_wrapped))
        self._tasks[name] = entry
        return entry

    def add_provider(self, provider: "Callable[[], dict]") -> None:
        """
        登记组件调度器提供者：provider() -> {name: (category, sched)}。

        组件内部调度器在循环协程首步才创建（异步），故采用惰性解析：
        audit/控制调用时才物化条目（_resolve 缓存，sched 引用每次刷新）。
        """
        self._providers.append(provider)

    # ---- 解析（自有条目 + provider 惰性物化） ----

    def _entries(self) -> "dict[str, ScheduledTask]":
        """全部条目（含 provider 物化项；同名自有条目优先）。"""
        merged = dict(self._tasks)
        for provider in self._providers:
            try:
                mapping = provider() or {}
            except Exception:
                logger.debug("调度器 provider 解析失败（跳过）", exc_info=True)
                continue
            for name, value in mapping.items():
                if name in merged:
                    continue
                category = value[0]
                sched = value[1]
                task = value[2] if len(value) > 2 else None
                entry = self._provider_cache.get(name)
                if entry is None:
                    # provider 条目不入 _tasks（组件生命周期归组件管），
                    # 挂到 _provider_cache 以便 pause/interval 状态稳定
                    entry = ScheduledTask(name, category, "deadline",
                                          sched=sched, task=task)
                    self._provider_cache[name] = entry
                else:
                    # 组件可能重建调度器/任务：刷新引用（缓存条目保持同一性，
                    # 前端持有的暂停状态语义连续）
                    entry.sched = sched
                    entry.task = task
                    entry.category = category
                merged[name] = entry
        return merged

    def _resolve(self, name: str) -> Optional[ScheduledTask]:
        return self._entries().get(name)

    # ---- 运行时控制（spec 要求 7/8：全部任务可暂停/恢复/改间隔） ----

    def set_interval(self, name: str, seconds: float) -> bool:
        """热改间隔（下轮生效）。未知任务/一次性任务/非法值 -> False。"""
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) \
                or seconds <= 0:
            return False
        entry = self._resolve(name)
        if entry is None or entry.sched is None:
            return False
        try:
            entry.sched.set_interval(float(seconds))
            return True
        except (ValueError, TypeError):
            return False

    def pause(self, name: str) -> bool:
        entry = self._resolve(name)
        if entry is None or entry.sched is None:
            return False
        entry.sched.pause()
        return True

    def resume(self, name: str) -> bool:
        entry = self._resolve(name)
        if entry is None or entry.sched is None:
            return False
        entry.sched.resume()
        return True

    # ---- 审计聚合 ----

    def audit(self) -> dict:
        """
        全任务审计快照（GET /api/scheduler/audit）。

        字段（spec 阶段三 要求 8）：name / interval_ms / paused /
        last_run_at / runs / last_error / consecutive_failures /
        diagnostics{round_count, last_duration_s, overrun(_count),
        interval_changes} / task_state。
        """
        entries = self._entries()
        rows = [entries[name].to_audit() for name in sorted(entries)]
        return {
            "generated_at": datetime.now().astimezone().isoformat(),
            "task_count": len(rows),
            "paused_count": sum(1 for r in rows if r["paused"]),
            "tasks": rows,
        }
