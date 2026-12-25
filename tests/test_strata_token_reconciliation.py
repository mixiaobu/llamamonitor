"""
§12-③ Strata 分轮上报重复累计——跨轮计数对账（测试先行）。

复现（外部复核，3659ebe 隔离库已验证）：基线 totals prompt/reused/output =
10000/2000/700；Strata 分两批更新字段——先 prompt=14096（+4096），后
reused=5072（+3072）+ output=1212（+512）。

逐轮 delta new_prompt = Δprompt − Δreused：
- 场景 A（同轮）：4096−3072 = 1024 ✓
- 场景 B（输入先）：轮1 4096−0=4096 累加；轮2 0−3072=−3072 →
  daily_increments 的 max(0,·) 把修正丢掉 → daily prompt=4096（应 1024），
  逻辑总量 7680 ✗（live prompt_delta=−3072 同根因）
- 场景 C（缓存先）：对称 ✗

修复：daily 累加 prompt_tokens 不再按 0 下限截断（原始累加 → telescoping：
Σ(Δprompt−Δreused) = Δprompt_total − Δreused_total，数学上保证同起点终点
在字段上报顺序/采集频率不同下最终一致；A/B/C 终态全为
1024/3072/512）。cached/output 的 max(0,·) 保留（epoch 内计数器单调，
仅作安全网）。负值修正是正当的会计更正，不丢弃、不篡改原始计数器。

任务书期望终态（三场景必须完全一致）：
总输入 4096 = 新计算 1024 + 缓存复用 3072；输出 512；逻辑总量 4608；
计算总量 1536；复用率 75%。

运行：python -m unittest discover -s tests -p "test_strata_token_reconciliation.py" -v
"""

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from db import Database
from strata_collector import StrataCollector
from test_strata_collector import StrataCollectorTestBase, T0

EXP_PROMPT = 1024    # 新计算输入
EXP_CACHED = 3072    # 缓存复用
EXP_OUTPUT = 512     # 输出


def _totals(prompt, reused, output, since=1000.0, drafts=0, accepted=0,
            prompt_ms=1000.0, decode_ms=2000.0):
    """构造 /metrics 响应（totals 累计计数器 + 最小 live 段）。"""
    return {
        "totals": {
            "prompt_tokens": prompt, "reused": reused,
            "output_tokens": output, "since": since,
            "drafts_offered": drafts, "drafts_accepted": accepted,
            "prompt_ms": prompt_ms, "decode_ms": decode_ms,
        },
        "live": {"state": "idle", "running": 0, "outside_slots": 0,
                 "waiting": 0},
    }


class StrataTokenReconciliationTests(StrataCollectorTestBase):
    """采集器级：脚本化 /metrics totals 序列 → 读 daily_usage 终态。"""

    def _daily_totals(self):
        conn = self.db._connect()
        row = conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens),0),"
            " COALESCE(SUM(cached_tokens),0),"
            " COALESCE(SUM(output_tokens),0) FROM daily_usage").fetchone()
        return tuple(row)

    def _daily_by_date(self):
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date").fetchall()
        return {r[0]: tuple(r[1:]) for r in rows}

    def _run_rounds(self, rounds, baseline=None):
        base = baseline or _totals(10_000, 2_000, 700)
        self.set_endpoint("/metrics", base)
        self.run_round()
        for payload in rounds:
            self.set_endpoint("/metrics", payload)
            self.run_round()
        return self._daily_totals()

    # ---------- 任务书三场景（核心复现） ----------

    def test_scenario_a_same_round(self):
        """场景 A：prompt/reused/output 同轮更新 → 1024/3072/512。"""
        got = self._run_rounds([_totals(14_096, 5_072, 1_212)])
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT))

    def test_scenario_b_input_first(self):
        """场景 B：先 prompt(+4096)、后 reused(+3072)+output(+512)。

        旧版：轮2 new_prompt=−3072 被 max(0,·) 丢弃 → (4096,3072,512) ✗；
        修复后：负值修正入账 → (1024,3072,512)。
        """
        got = self._run_rounds([
            _totals(14_096, 2_000, 700),
            _totals(14_096, 5_072, 1_212),
        ])
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                         "分轮上报不得重复累计（场景 B）")

    def test_scenario_c_cache_first(self):
        """场景 C：先 reused(+3072)、后 prompt(+4096)+output(+512)。"""
        got = self._run_rounds([
            _totals(10_000, 5_072, 700),
            _totals(14_096, 5_072, 1_212),
        ])
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                         "分轮上报不得重复累计（场景 C）")

    # ---------- 任务书覆盖面 ----------

    def test_multi_cycle_cache_delay(self):
        """缓存延迟跨多个采集周期（B 的三段版）：终态仍须一致。"""
        got = self._run_rounds([
            _totals(12_048, 2_000, 700),      # Δprompt=2048
            _totals(14_096, 2_000, 700),      # Δprompt=2048
            _totals(14_096, 5_072, 1_212),    # Δreused=3072, Δoutput=512
        ])
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT))

    def test_missing_field_recovery(self):
        """字段缺失一轮（validate 失败保持基线）→ 下轮 delta 跨缺失轮，总量守恒。"""
        missing = {"totals": {"prompt_tokens": 14_096, "output_tokens": 1_212,
                              "since": 1000.0, "prompt_ms": 1000.0,
                              "decode_ms": 2000.0},
                   "live": {"state": "idle", "running": 0}}
        got = self._run_rounds([
            missing,
            _totals(14_096, 5_072, 1_212),
        ])
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT))

    def test_full_cache_hit(self):
        """全命中：Δreused=Δprompt → new_prompt=0，复用全入 cached。"""
        got = self._run_rounds([_totals(14_096, 6_096, 1_212)])
        self.assertEqual(got, (0, 4_096, 512))

    def test_zero_cache_hit(self):
        """零命中：reused 不变 → new_prompt=Δprompt。"""
        got = self._run_rounds([_totals(14_096, 2_000, 1_212)])
        self.assertEqual(got, (4_096, 0, 512))

    def test_counter_reset_epoch_change(self):
        """服务重启 Counter reset（since 变化）：该轮 delta=0 不产负值，
        下轮按新基线差分。"""
        got = self._run_rounds([
            _totals(2_000, 500, 100, since=2000.0),   # 新周期：delta=0
            _totals(3_000, 800, 300, since=2000.0),   # Δprompt=1000, Δreused=300
        ])
        self.assertEqual(got, (700, 300, 200))

    def test_cross_midnight_correction_lands_on_original_day(self):
        """真跨午夜（12 复核轮重写）：输入变化在 23:59:59（日1）、缓存/输出
        变化在 00:00:01（日2）——修正必须落回日1 原始桶，而非到达日。

        旧版（原始累加）：日1=4096（多计）、日2=−3072（负数）✗；
        旧测试缺陷：advance=64800 在第一笔变化之前，两笔变化其实同属一天。
        账本版：日1=(1024,0,0)、日2=(0,3072,512)，合计守恒 (1024,3072,512)。
        """
        self.clock.set_wall(datetime(2024, 1, 15, 23, 59, 57).timestamp())
        self.set_endpoint("/metrics", _totals(10_000, 2_000, 700))
        self.run_round(advance=0.0)                  # 基线 23:59:57
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 700))
        self.run_round(advance=2.0)                  # 23:59:59 +4096（日1）
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_212))
        self.run_round(advance=2.0)                  # 00:00:01 +3072/+512（日2）
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get("2024-01-15"), (1024, 0, 0),
                         "日1 输入 4096 被次日修正 3072 冲回 1024")
        self.assertEqual(by_date.get("2024-01-16"), (0, 3072, 512),
                         "日2 无新输入：复用/输出照常，修正不落到达日")

    def test_process_restart_state_persistence(self):
        """采集进程重启（新 collector 实例、同 DB state 基线）：
        未完成对账跨重启继续，终态一致。"""
        self.set_endpoint("/metrics", _totals(10_000, 2_000, 700))
        self.run_round()
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 700))
        self.run_round()                      # prompt += 4096（旧口径）
        # 模拟进程重启：同 DB 新建 collector（state 基线从 DB 恢复）
        self.collector = StrataCollector(self.cfg, self.db, clock=self.clock)
        self._install_mocks()
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_212))
        self.run_round()
        got = self._daily_totals()
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                         "跨进程重启的未完成对账须继续收敛")

    def test_apply_sample_failure_no_partial_state(self):
        """SQLite 写失败：apply_sample 单事务回滚（state/daily 均不留半截），
        下轮 delta 跨失败轮，终态一致。"""
        self.set_endpoint("/metrics", _totals(10_000, 2_000, 700))
        self.run_round()
        original = self.db.apply_sample
        state = {"fail": True}

        def flaky(*a, **k):
            if state["fail"]:
                state["fail"] = False
                raise sqlite3.OperationalError("injected write failure")
            return original(*a, **k)

        self.db.apply_sample = flaky
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 700))
        try:
            self.run_round()
        except sqlite3.OperationalError:
            pass  # collector 若不吞写异常则在此抛出——同样验证回滚
        self.db.apply_sample = original
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_212))
        self.run_round()
        got = self._daily_totals()
        self.assertEqual(got, (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                         "写失败轮不得留下半截状态（delta 跨失败轮守恒）")

    def test_live_rows_show_settled_bookings(self):
        """live_samples.prompt_delta 展示结算后净额（无负值）——12 复核轮
        账本化重写：场景 B 轮2 修正 −3072 消费轮1 借方 → 轮1 行 4096→1024
        （被修正），轮2 行入账 0。原始负 delta 仅存于解析层/账本（内部诊断）。"""
        self.set_endpoint("/metrics", _totals(10_000, 2_000, 700))
        self.run_round()
        self.set_endpoint("/metrics", _totals(14_096, 2_000, 700))
        self.run_round()
        self.set_endpoint("/metrics", _totals(14_096, 5_072, 1_212))
        self.run_round()
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT prompt_delta FROM live_samples ORDER BY timestamp").fetchall()
        deltas = [r[0] for r in rows]
        self.assertEqual(deltas, [0, 1024, 0],
                         "结算净额：输入行被修正为 1024、修正轮 0、无负值")


def _req(rid="r1", start=None, p=4096, c=3072, o=512):
    """完成请求明细（Strata /metrics requests[] 字段口径）。"""
    return {"id": rid, "time": start, "duration_s": 0.5, "finish": "stop",
            "prompt_tokens": p, "prompt_total": p, "prompt_read": p - c,
            "reused": c, "output_tokens": o, "prompt_ms": 100., "decode_ms": 200.}


def _metrics_req(counters, requests, since=1000.0):
    payload = _totals(*counters, since=since)
    payload["requests"] = requests
    return payload


class StrataCrossHourMidnightBookingTests(StrataCollectorTestBase):
    """§1.6.1 节一：跨整点/跨午夜分轮上报 + 请求级入账回归（场景 A/B/C）。

    净额锚 + 修正落回原始借方桶 + 归属回拨同步消费借方——负余额不再落
    采集小时/日；_avail/回拨/hourly 无需忽略负桶（v1.6.0 旧版：A hourly
    7680≠daily 4608、B 次日 −3072、C 首日 −2048）。
    """

    BASE = (10_000, 2_000, 700)
    PROMPT = (14_096, 2_000, 700)
    CACHE = (10_000, 5_072, 700)
    END = (14_096, 5_072, 1_212)

    def _run_rounds_at(self, rounds):
        for dt, counters, reqs in rounds:
            self.clock.set_wall(dt.timestamp())
            self.set_endpoint("/metrics", _metrics_req(counters, reqs))
            self.run_round(advance=0)

    def _by_date(self):
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date").fetchall()
        return {r[0]: tuple(r[1:]) for r in rows if any(r[1:])}

    def _unattr_keys(self):
        conn = self.db._connect()
        return [r[0] for r in conn.execute(
            "SELECT metric_name FROM state"
            " WHERE metric_name LIKE 'strata:recon:unattr:%'")]

    def _assert_settled(self, start_date, start_hour):
        """终态：仅开始日 (1024,3072,512)、unattr 无残留、开始小时 4608。"""
        self.assertEqual(
            self._by_date(), {start_date: (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT)},
            "仅请求开始日有 (1024,3072,512)，其余日期为 0/不存在")
        self.assertEqual(self._unattr_keys(), [],
                         "归属结算后 unattr 应无残留（含负余额）")
        hours = self.db.get_hourly_business(start_date)
        self.assertEqual(sum(h["logical_tokens"] for h in hours), 4608,
                         "小时合计 == daily 逻辑总量（守恒）")
        target = [h for h in hours if h["hour"] == start_hour]
        self.assertEqual(len(target), 1)
        self.assertEqual(target[0]["logical_tokens"], 4608)
        self.assertEqual(
            (target[0]["prompt_tokens"], target[0]["cached_tokens"],
             target[0]["output_tokens"]),
            (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT))

    def test_a_cross_hour_input_first(self):
        """场景 A（跨整点+输入先到）：12:59:54 基线 / 12:59:58 +4096 /
        13:00:02 终态+明细（开始 12:59:55）。

        旧版：修正 −3072 落 h13 负桶（hourly 忽略）→ h12=7680✗；
        修复后：修正落回 h12 原始桶 → h12=4608、unattr 无残留。
        """
        start = datetime(2024, 1, 15, 12, 59, 55).timestamp()
        self._run_rounds_at([
            (datetime(2024, 1, 15, 12, 59, 54), self.BASE, []),
            (datetime(2024, 1, 15, 12, 59, 58), self.PROMPT, []),
            (datetime(2024, 1, 15, 13, 0, 2), self.END, [_req(start=start)]),
        ])
        self._assert_settled("2024-01-15", 12)

    def test_b_cross_midnight_input_first(self):
        """场景 B（跨午夜+输入先到）：同序列改 23:59:58 → 次日 00:00:02。

        旧版：日1=(4096,3072,512)、日2=(−3072,0,0)、概览负 Token✗；
        修复后：修正落回日1 h23 → 日2 全零、全程无负数。
        """
        start = datetime(2024, 1, 15, 23, 59, 55).timestamp()
        self._run_rounds_at([
            (datetime(2024, 1, 15, 23, 59, 54), self.BASE, []),
            (datetime(2024, 1, 15, 23, 59, 58), self.PROMPT, []),
            (datetime(2024, 1, 16, 0, 0, 2), self.END, [_req(start=start)]),
        ])
        self._assert_settled("2024-01-15", 23)
        conn = self.db._connect()
        negs = conn.execute(
            "SELECT date FROM daily_usage WHERE prompt_tokens < 0"
            " OR cached_tokens < 0 OR output_tokens < 0").fetchall()
        self.assertEqual(negs, [], "daily 不得出现负 Token")

    def test_c_cache_first_cross_midnight(self):
        """场景 C（缓存先到+跨午夜）：中间累计 (10000,5072,700)。

        旧版：日1 p=−2048、日2 p=3072✗；修复后：贷方挂起与次日输入
        结算（净额锚），全部落开始日。
        """
        start = datetime(2024, 1, 15, 23, 59, 55).timestamp()
        self._run_rounds_at([
            (datetime(2024, 1, 15, 23, 59, 54), self.BASE, []),
            (datetime(2024, 1, 15, 23, 59, 58), self.CACHE, []),
            (datetime(2024, 1, 16, 0, 0, 2), self.END, [_req(start=start)]),
        ])
        self._assert_settled("2024-01-15", 23)

    def test_request_late_arrival_settles(self):
        """请求迟到：totals 先行到终态（明细未上报），明细晚一轮再到——
        迟到归属后 daily/hourly 守恒、unattr 清零、不重复入账。"""
        start = datetime(2024, 1, 15, 12, 59, 55).timestamp()
        self._run_rounds_at([
            (datetime(2024, 1, 15, 12, 59, 54), self.BASE, []),
            (datetime(2024, 1, 15, 12, 59, 58), self.PROMPT, []),
            (datetime(2024, 1, 15, 13, 0, 2), self.END, []),      # 明细未到
            (datetime(2024, 1, 15, 13, 0, 6), self.END, [_req(start=start)]),
        ])
        self._assert_settled("2024-01-15", 12)

    def test_rollback_then_retry_cross_hour(self):
        """事务回滚：跨小时修正轮写失败 → daily/unattr/账本整体回滚无半截；
        下轮重试收敛到同一终态。"""
        start = datetime(2024, 1, 15, 12, 59, 55).timestamp()
        self.clock.set_wall(datetime(2024, 1, 15, 12, 59, 54).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.BASE, []))
        self.run_round(advance=0)
        self.clock.set_wall(datetime(2024, 1, 15, 12, 59, 58).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.PROMPT, []))
        self.run_round(advance=0)
        original = self.db.apply_sample
        state = {"fail": True}

        def flaky(*a, **k):
            if state["fail"]:
                state["fail"] = False
                raise sqlite3.OperationalError("injected write failure")
            return original(*a, **k)

        self.db.apply_sample = flaky
        self.clock.set_wall(datetime(2024, 1, 15, 13, 0, 2).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req(start=start)]))
        try:
            self.run_round(advance=0)
        except sqlite3.OperationalError:
            pass  # collector 吞写异常亦同——验证回滚本身
        self.db.apply_sample = original
        self.assertEqual(self._by_date().get("2024-01-15"), (4096, 0, 0),
                         "失败轮整体回滚：daily 停在轮2 锚、修正/归属未落")
        self.clock.set_wall(datetime(2024, 1, 15, 13, 0, 6).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req(start=start)]))
        self.run_round(advance=0)
        self._assert_settled("2024-01-15", 12)

    def test_restart_continues_settlement_cross_hour(self):
        """重启后继续结算：跨小时修正轮之间重建 collector（借方账本/状态
        基线自 DB 恢复）→ 终态一致。"""
        start = datetime(2024, 1, 15, 12, 59, 55).timestamp()
        self.clock.set_wall(datetime(2024, 1, 15, 12, 59, 54).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.BASE, []))
        self.run_round(advance=0)
        self.clock.set_wall(datetime(2024, 1, 15, 12, 59, 58).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.PROMPT, []))
        self.run_round(advance=0)
        self.collector = StrataCollector(self.cfg, self.db, clock=self.clock)
        self._install_mocks()
        self.clock.set_wall(datetime(2024, 1, 15, 13, 0, 2).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req(start=start)]))
        self.run_round(advance=0)
        self._assert_settled("2024-01-15", 12)


class StrataParserNegativeDeltaTests(unittest.TestCase):
    """解析器级：normalize_totals_sample 不截断负 new_prompt（调用方职责）。"""

    def test_normalize_keeps_negative_new_prompt(self):
        from strata_parser import normalize_totals_sample
        # normalize 的 previous_state 键 = 原始 counter 全名（DB state 键
        # counter_state_key 由采集器加载时剥前缀后传入）
        previous = {
            "totals.prompt_tokens": 10_000.0,
            "totals.reused": 2_000.0,
            "totals.output_tokens": 700.0,
            "totals.since": 1000.0,
        }
        totals = {"prompt_tokens": 10_000, "reused": 5_072,
                  "output_tokens": 700, "since": 1000.0}
        result = normalize_totals_sample(totals, previous)
        self.assertIsNotNone(result)
        self.assertEqual(result["deltas"]["new_prompt"], -3072.0,
                         "解析器保留负 new_prompt（截断是调用方旧 bug）")
        self.assertEqual(result["deltas"]["reused"], 3072.0)


class StrataSettleWindowBoundaryTests(StrataCollectorTestBase):
    """§1.6.1 问题1：300s 结算窗口边界——热借方过期后迟到修正仍按持久
    unattr 余额结算，不再丢失到 daily。

    300s 窗口只是热账本性能优化、非结算时限：_apply_recon settle_unattr 按
    持久 unattr 余额（state 表，不随惰性清理退出）结算未匹配修正，采集日/时
    FIFO 冲减 unattr+daily+by_source；unattr 也不足才挂起贷方。
    """

    BASE = (10_000, 2_000, 700)
    PROMPT = (14_096, 2_000, 700)
    END = (14_096, 5_072, 1_212)
    _T0 = datetime(2024, 1, 15, 12, 0, 0)

    def _run_settle(self, gap):
        """BASE→PROMPT(+4s)→END(+gap 秒)：返回开始日 (prompt,cached,output)。"""
        start = (self._T0 + timedelta(seconds=5)).timestamp()
        self.clock.set_wall(self._T0.timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.BASE, []))
        self.run_round(advance=0)
        self.clock.set_wall((self._T0 + timedelta(seconds=4)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.PROMPT, []))
        self.run_round(advance=0)
        self.clock.set_wall((self._T0 + timedelta(seconds=4 + gap)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req(start=start)]))
        self.run_round(advance=0)
        conn = self.db._connect()
        row = conn.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens FROM daily_usage"
            " WHERE date = '2024-01-15'").fetchone()
        return tuple(row) if row else None

    def test_boundaries_within_and_beyond_window(self):
        """298/299s（借方存活）与 300/301/600/3600s（过期）终态全为
        (1024,3072,512)——300s 不是结算时限。"""
        for gap in (298, 299, 300, 301, 600, 3600):
            self.db.close()
            self.tmp.cleanup()
            self.setUp()
            with self.subTest(gap=gap):
                self.assertEqual(self._run_settle(gap),
                                 (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                                 f"gap={gap}s 应结算为 (1024,3072,512)")

    def test_late_settle_clears_residue(self):
        """迟到（3600s）结算后：unattr prompt 余额归零、pending 无悬挂贷方。"""
        self._run_settle(3600)
        conn = self.db._connect()
        unattr = conn.execute(
            "SELECT COALESCE(SUM(CAST(value AS REAL)),0) FROM state"
            " WHERE metric_name LIKE 'strata:recon:unattr:%'"
            " AND metric_name LIKE '%:prompt_tokens'").fetchone()[0]
        self.assertAlmostEqual(unattr, 0.0, places=6,
                               msg="unattr prompt 余额应清零")
        credits = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM strata_recon_pending"
            " WHERE side='credit'").fetchone()[0]
        self.assertAlmostEqual(credits, 0.0, places=6,
                               msg="足额结算后不应悬挂贷方")

    def test_late_settle_second_request(self):
        """第一笔迟到（600s）结算后第二笔（逻辑总量 8704）：累计 13312 =
        (3072,9216,1024)，互不串档。"""
        start1 = (self._T0 + timedelta(seconds=5)).timestamp()
        self.clock.set_wall(self._T0.timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.BASE, []))
        self.run_round(advance=0)
        self.clock.set_wall((self._T0 + timedelta(seconds=4)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.PROMPT, []))
        self.run_round(advance=0)
        self.clock.set_wall((self._T0 + timedelta(seconds=604)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req("r1", start=start1)]))
        self.run_round(advance=0)
        # 第二笔：prompt_total=8192（新计算 2048+复用 6144）、output=512
        # → 逻辑总量 8192+512=8704
        start2 = (self._T0 + timedelta(seconds=609)).timestamp()
        self.clock.set_wall((self._T0 + timedelta(seconds=608)).timestamp())
        self.set_endpoint("/metrics", _metrics_req((22_288, 5_072, 1_212), []))
        self.run_round(advance=0)
        self.clock.set_wall((self._T0 + timedelta(seconds=612)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(
            (22_288, 11_216, 1_724),
            [_req("r2", start=start2, p=8192, c=6144, o=512)]))
        self.run_round(advance=0)
        conn = self.db._connect()
        row = conn.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens FROM daily_usage"
            " WHERE date = '2024-01-15'").fetchone()
        got = tuple(row)
        self.assertEqual(got, (3072, 9216, 1024))
        self.assertEqual(sum(got), 13312)

    def test_late_settle_cross_midnight(self):
        """跨午夜迟到结算：PROMPT 23:59:58 → END 次日 00:09:58（600s），
        修正仍落回开始日，到达日无 prompt。"""
        t0 = datetime(2024, 1, 15, 23, 59, 54)
        start = (t0 + timedelta(seconds=4)).timestamp()   # 23:59:58
        self.clock.set_wall(t0.timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.BASE, []))
        self.run_round(advance=0)
        self.clock.set_wall((t0 + timedelta(seconds=4)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.PROMPT, []))
        self.run_round(advance=0)
        self.clock.set_wall((t0 + timedelta(seconds=604)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req(start=start)]))
        self.run_round(advance=0)
        conn = self.db._connect()
        rows = dict(conn.execute(
            "SELECT date, prompt_tokens FROM daily_usage").fetchall())
        self.assertEqual(rows.get("2024-01-15"), 1024,
                         "日1 prompt 应被迟到修正冲回 1024")
        self.assertFalse(rows.get("2024-01-16"),
                         "日2 不应落 prompt（修正不落到达日）")

    def test_late_settle_restart(self):
        """跨重启迟到结算：PROMPT 与 END（600s）之间重建 collector，
        unattr/借方账本自 DB 恢复，终态一致。"""
        start = (self._T0 + timedelta(seconds=5)).timestamp()
        self.clock.set_wall(self._T0.timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.BASE, []))
        self.run_round(advance=0)
        self.clock.set_wall((self._T0 + timedelta(seconds=4)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.PROMPT, []))
        self.run_round(advance=0)
        self.collector = StrataCollector(self.cfg, self.db, clock=self.clock)
        self._install_mocks()
        self.clock.set_wall((self._T0 + timedelta(seconds=604)).timestamp())
        self.set_endpoint("/metrics", _metrics_req(self.END, [_req(start=start)]))
        self.run_round(advance=0)
        conn = self.db._connect()
        row = conn.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens FROM daily_usage"
            " WHERE date = '2024-01-15'").fetchone()
        self.assertEqual(tuple(row), (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT))

    def test_late_ledger_bounded(self):
        """连续 30 轮迟到结算：pending/unattr 不随轮次累积（有界账本）。"""
        t = self._T0
        prompt, reused, output = 10_000, 2_000, 700
        for i in range(30):
            start = (t + timedelta(seconds=2)).timestamp()
            self.clock.set_wall(t.timestamp())
            self.set_endpoint("/metrics", _metrics_req((prompt, reused, output), []))
            self.run_round(advance=0)
            self.clock.set_wall((t + timedelta(seconds=1)).timestamp())
            self.set_endpoint("/metrics",
                              _metrics_req((prompt + 4096, reused, output), []))
            self.run_round(advance=0)
            self.clock.set_wall((t + timedelta(seconds=601)).timestamp())
            self.set_endpoint("/metrics", _metrics_req(
                (prompt + 4096, reused + 3072, output + 512),
                [_req(f"r{i}", start=start)]))
            self.run_round(advance=0)
            prompt, reused, output = prompt + 4096, reused + 3072, output + 512
            t = t + timedelta(seconds=602)
        conn = self.db._connect()
        pend = conn.execute(
            "SELECT COUNT(*) FROM strata_recon_pending").fetchone()[0]
        unattr_n = conn.execute(
            "SELECT COUNT(*) FROM state WHERE metric_name LIKE"
            " 'strata:recon:unattr:%'").fetchone()[0]
        self.assertLess(pend, 60, f"pending 应有界（实际 {pend}）")
        self.assertLess(unattr_n, 60, f"unattr 键应有界（实际 {unattr_n}）")


class StrataLegacySettleRepairTests(unittest.TestCase):
    """§1.6.1 问题2：v1.6.0 迟到结算残留修复（v14→v15 迁移）。

    残留签名以 v1.6.0 worktree（8cbb50e）真实生成实测为准
    （_dev_local/gen_v160_bad.py）：悬挂贷方(−reused) + 正 unattr 桶
    （PROMPT 采集时）+ 负 unattr 桶（END 采集时）；PROMPT/END 跨日时
    daily 把修正记到 END 到达日。修复：唯一匹配→跨日移回 PROMPT 采集日
    + 清残留；不唯一→标记统计异常（不伪造不置零）。
    """

    _SID = "10.0.0.1:8000"

    def _bad_db(self, tmp, daily_rows, unattr, credits):
        path = os.path.join(tmp, "bad.db")
        db = Database(path, wal=False, retention_seconds=48 * 3600)
        conn = db._connect()
        for date, p, c, o in daily_rows:
            conn.execute(
                "INSERT INTO daily_usage(date,prompt_tokens,cached_tokens,"
                "output_tokens) VALUES(?,?,?,?)", (date, p, c, o))
        up = f"strata:recon:unattr:strata:{self._SID}:1000.0:"
        for date, hour, val in unattr:
            conn.execute(
                "INSERT INTO state(metric_name,value) VALUES(?,?)",
                (f"{up}{date}:{hour}:prompt_tokens", val))
        for amt in credits:
            conn.execute(
                "INSERT INTO strata_recon_pending(side,bucket_date,bucket_hour,"
                "live_row_id,provider,server_id,amount,created_at,expires_at)"
                " VALUES('credit',NULL,NULL,NULL,'strata',?,?,1000.0,1300.0)",
                (self._SID, amt))
        conn.execute("PRAGMA user_version = 14")   # 模拟 1.6.0 库
        conn.commit()
        db.close()
        return path

    def _open(self, path):
        return Database(path, wal=False, retention_seconds=48 * 3600)

    def _state(self, db):
        conn = db._connect()
        daily = [(r[0], r[1], r[2], r[3]) for r in conn.execute(
            "SELECT date,prompt_tokens,cached_tokens,output_tokens"
            " FROM daily_usage ORDER BY date")]
        cred = conn.execute(
            "SELECT COUNT(*) FROM strata_recon_pending"
            " WHERE side='credit'").fetchone()[0]
        unattr = conn.execute(
            "SELECT COUNT(*) FROM state WHERE metric_name LIKE"
            " 'strata:recon:unattr:%'").fetchone()[0]
        anom = conn.execute(
            "SELECT COUNT(*) FROM state WHERE metric_name LIKE"
            " 'strata:recon:legacy_anomaly:%'").fetchone()[0]
        db.close()
        return daily, cred, unattr, anom

    def test_repair_crossmid_moves_correction_back(self):
        """跨午夜：修正从到达日（day2）移回 PROMPT 采集日（day1）。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._bad_db(
                tmp,
                daily_rows=[("2024-01-15", 4096, 3072, 512),
                            ("2024-01-16", -3072, 0, 0)],
                unattr=[("2024-01-15", 23, 3072.0), ("2024-01-16", 0, -3072.0)],
                credits=[-3072.0])
            daily, cred, unattr, anom = self._state(self._open(path))
            self.assertEqual(daily, [("2024-01-15", 1024, 3072, 512),
                                     ("2024-01-16", 0, 0, 0)])
            self.assertEqual((cred, unattr, anom), (0, 0, 0))

    def test_repair_crosshour_daily_unchanged(self):
        """跨日同时点：daily 本已正确，仅清残留（hourly 分布随之恢复）。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._bad_db(
                tmp,
                daily_rows=[("2024-01-15", 1024, 3072, 512)],
                unattr=[("2024-01-15", 12, 3072.0), ("2024-01-15", 13, -3072.0)],
                credits=[-3072.0])
            daily, cred, unattr, anom = self._state(self._open(path))
            self.assertEqual(daily, [("2024-01-15", 1024, 3072, 512)])
            self.assertEqual((cred, unattr, anom), (0, 0, 0))

    def test_repair_idempotent_reopen(self):
        """重复升级（重开）不重复扣减：二次打开终态不变。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._bad_db(
                tmp,
                daily_rows=[("2024-01-15", 4096, 3072, 512),
                            ("2024-01-16", -3072, 0, 0)],
                unattr=[("2024-01-15", 23, 3072.0), ("2024-01-16", 0, -3072.0)],
                credits=[-3072.0])
            first = self._state(self._open(path))
            second = self._state(self._open(path))
            self.assertEqual(first, second, "重复升级不得重复扣减")

    def test_repair_anomaly_not_unique(self):
        """两笔同额悬挂贷方→归属不可唯一确定→标记异常，原样保留。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._bad_db(
                tmp,
                daily_rows=[("2024-01-15", 4096, 3072, 512),
                            ("2024-01-16", -3072, 0, 0)],
                unattr=[("2024-01-15", 23, 3072.0), ("2024-01-16", 0, -3072.0)],
                credits=[-3072.0, -3072.0])
            daily, cred, unattr, anom = self._state(self._open(path))
            self.assertEqual(cred, 2, "异常贷方原样保留（不置零）")
            self.assertEqual(unattr, 2)
            self.assertEqual(anom, 1, "应标记统计异常")
            self.assertEqual(daily, [("2024-01-15", 4096, 3072, 512),
                                     ("2024-01-16", -3072, 0, 0)],
                             "异常 daily 不伪造")


class StrataCacheFirstSettleWindowTests(StrataCollectorTestBase):
    """v1.7.0 ①：CACHE 先到 300s 结算边界双向验证（PROMPT 先到 vs CACHE 先到）。

    BASE→中间轮（+4096 输入 或 +3072 缓存）→END(+明细) 序列：
    - PROMPT 先到：修正要么消费活借方（<300s，corrections 路径），要么
      借方过期后 settle_unattr 冲减留存桶（≥300s）——两分支终态一致，
      任意间隔均 (1024,3072,512)=4608。
    - CACHE 先到：修正轮无桶可结算 → 贷方挂起等待后续 +4096。旧版贷方
      300s 过期，≥300s 时 END 轮 +4096 失去冲减 → (4096,3072,512)=7680✗；
      修复后挂起贷方不过期 → 任意间隔均 (1024,3072,512)=4608。
    """

    BASE = (10_000, 2_000, 700)
    PROMPT = (14_096, 2_000, 700)
    CACHE = (10_000, 5_072, 700)
    END = (14_096, 5_072, 1_212)
    PHASE2 = (18_192, 5_072, 1_212)

    T0 = datetime(2024, 1, 15, 12, 0, 0)

    def _run(self, dt, counters, reqs=()):
        self.clock.set_wall(dt.timestamp())
        self.set_endpoint("/metrics", _metrics_req(counters, list(reqs)))
        self.run_round(advance=0)

    def _daily_20240115(self):
        conn = self.db._connect()
        row = conn.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage WHERE date = '2024-01-15'").fetchone()
        self.db.close()
        return tuple(row) if row else (0, 0, 0)

    def test_bidirectional_settle_boundaries(self):
        """①：两方向 × 298/299/300/301/600/3600s 间隔，终态均 (1024,3072,512)。"""
        for direction, mid in (("prompt", self.PROMPT), ("cache", self.CACHE)):
            for gap in (298, 299, 300, 301, 600, 3600):
                with self.subTest(direction=direction, gap=gap):
                    self.db.close()
                    self.tmp.cleanup()
                    self.setUp()
                    start = (self.T0 + timedelta(seconds=5)).timestamp()
                    self._run(self.T0, self.BASE)
                    self._run(self.T0 + timedelta(seconds=4), mid)
                    self._run(self.T0 + timedelta(seconds=4 + gap), self.END,
                              [_req(start=start)])
                    self.assertEqual(
                        self._daily_20240115(),
                        (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                        f"{direction} 先到 gap={gap}s 终态应为 4608 分解")

    def test_cache_first_late_then_independent_4096(self):
        """①追加：CACHE 先到 gap=3600 → (1024,3072,512)；其后独立 +4096
        （无明细）→ 累计 (5120,3072,512)，总 8704（旧版 11776）。"""
        start = (self.T0 + timedelta(seconds=5)).timestamp()
        self._run(self.T0, self.BASE)
        self._run(self.T0 + timedelta(seconds=4), self.CACHE)
        self._run(self.T0 + timedelta(seconds=3604), self.END, [_req(start=start)])
        self.assertEqual(
            self._daily_20240115(), (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
            "CACHE 先到 3604s 后终态应为 4608 分解")
        self._run(self.T0 + timedelta(seconds=3608), self.PHASE2)
        got = self._daily_20240115()
        self.assertEqual(got, (5120, 3072, 512))
        self.assertEqual(sum(got), 8704, "追加独立 4096 后总逻辑量应 8704")


class StrataCrossDayUnattrFifoTests(StrataCollectorTestBase):
    """v1.7.0 ②：跨日 unattr FIFO 错扣——day1 无关小额桶不得被 day2 修正扣光。

    day1 +1000 输入（无明细，unattr 桶留存）；day2（24h 后）CACHE 先到
    修正 −3072：旧版 FIFO 不看余额，把 day1 的 1000 全额扣掉（1000<3072
    部分冲减）→ day1=0✗、余 2072 挂贷方被 END +4096 消费 → day2 净
    2024 → 总 5608✗。修复：桶余额 < 修正额 ⇒ 对端正增量尚未到达
    （缓存先到）→ 跳过挂起贷方 → day1=1000✓、day2 贷方被 END 全额冲减
    → (1024,3072,512)=4608✓。禁止跨日同 epoch 的扣减误扣无关日期。
    """

    def test_day1_orphan_bucket_not_mis_deducted(self):
        d1 = datetime(2024, 1, 15, 12, 0, 0)
        d2 = datetime(2024, 1, 16, 12, 0, 0)
        self.clock.set_wall(d1.timestamp())
        self.set_endpoint("/metrics", _metrics_req((10_000, 2_000, 700), []))
        self.run_round(advance=0)
        self.clock.set_wall((d1 + timedelta(seconds=4)).timestamp())
        self.set_endpoint("/metrics", _metrics_req((11_000, 2_000, 700), []))
        self.run_round(advance=0)
        # day2：CACHE 先到（修正 −3072，无桶可结算/小额桶不可错扣）
        self.clock.set_wall(d2.timestamp())
        self.set_endpoint("/metrics", _metrics_req((11_000, 5_072, 700), []))
        self.run_round(advance=0)
        # day2：END +4096 与明细
        start = (d2 + timedelta(seconds=2)).timestamp()
        self.clock.set_wall((d2 + timedelta(seconds=4)).timestamp())
        self.set_endpoint("/metrics",
                          _metrics_req((15_096, 5_072, 1_212),
                                       [_req(start=start)]))
        self.run_round(advance=0)
        conn = self.db._connect()
        rows = {r[0]: tuple(r[1:]) for r in conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date")}
        self.db.close()
        self.assertEqual(rows.get("2024-01-15", (0, 0, 0)), (1000, 0, 0),
                         "day1 无关小额桶不得被 day2 修正跨日错扣")
        self.assertEqual(rows.get("2024-01-16", (0, 0, 0)),
                         (EXP_PROMPT, EXP_CACHED, EXP_OUTPUT),
                         "day2 应仅含本周期净额 (1024,3072,512)=4608")


if __name__ == "__main__":
    unittest.main()