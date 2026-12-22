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

import sqlite3
import unittest
from datetime import datetime, timedelta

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


if __name__ == "__main__":
    unittest.main()