"""
§12 复核轮 一/二：Strata 跨轮对账——双向待匹配账本 + 负 TPS/窗口平均（测试先行）。

一（P0）：4dd9016 删 max(0,·) 后负修正直入 daily_usage → 当天/当小时负数。
复现（任务书）：23:59:57 基线 10000/2000/700 → 23:59:59 prompt+4096 →
00:00:01 reused+3072+output+512 → 00:00:03 prompt+1024+output+64。
旧行为：次日 daily prompt=-2048 / cached=3072 / output=576 /
compute=-1472 / logical=1600 / reuse=300%。

设计（双向待匹配账本，strata_recon_pending 表，v12 迁移）：
- 借方（debit）：正 new_prompt 净额入账同时登记（原始输入时间桶 date/hour +
  live 行 id + provider/server_id）；
- 贷方（credit）：负 new_prompt 且无借方可匹配时挂起（等待对应输入到达）；
- 每轮按来源 FIFO 匹配：正轮消费贷方（净额=新 Prompt−已匹配贷方）；负轮消费
  借方（修正落回原始桶：daily_usage[date] + by_source[date,provider,sid] +
  live_samples 原行 prompt_delta），超出部分入 unattributed 状态（统计不完整
  标记，持久化）；
- 本轮入账 = 净额（负轮恒 0）——visible 桶恒 >=0，逻辑>=计算，复用率 0-100%；
- 账本随 apply_sample 单事务（回滚安全）；epoch 变化→该来源挂起额冲入
  unattributed 并清空；服务切换按 (provider, server_id) 隔离；
- 守恒不变量：Σdaily.prompt == Σ原始new_prompt + Σunattributed − Σ挂起贷方。

二（P0）：会计修正≠本轮速度——new_prompt<=0 的轮次 prompt_tps=None（除非
引擎实时速率）；stats.tps 负值守卫；_throughput_window_avg 只统计
delta>0 且 seconds 非 None 的匹配有效样本（禁负 TPS/无穷大/虚假零速率）。

运行：python -m unittest discover -s tests -p "test_strata_recon_ledger.py" -v
"""

import random as _random
import sqlite3
import unittest
from datetime import datetime

from stats import tps
from strata_collector import StrataCollector
from test_strata_collector import StrataCollectorTestBase


def _totals(prompt, reused, output, since=1000.0, drafts=0, accepted=0,
            prompt_ms=1000.0, decode_ms=2000.0):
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


SID_A = "127.0.0.1:9091"
SID_B = "127.0.0.1:9092"


class _RoundMixin:
    """共用 _run/_live_rows 辅助（set_endpoint + run_round + live 行查询）。"""

    def _run(self, payload, advance=2.0):
        self.set_endpoint("/metrics", payload)
        return self.run_round(advance=advance)

    def _live_rows(self):
        conn = self.db._connect()
        return conn.execute(
            "SELECT id, prompt_delta, prompt_tps FROM live_samples"
            " ORDER BY id").fetchall()


class ReconLedgerTests(StrataCollectorTestBase):
    """账本核心行为：真跨午夜 / 同轮修正 / 缓存先 / 超额 / epoch / 隔离 / 回滚。"""

    # ---- 查询辅助 ----
    def _daily_by_date(self):
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date").fetchall()
        return {r[0]: tuple(r[1:]) for r in rows}

    def _live_rows(self):
        conn = self.db._connect()
        return conn.execute(
            "SELECT id, prompt_delta, prompt_tps FROM live_samples"
            " ORDER BY id").fetchall()

    def _pending(self):
        conn = self.db._connect()
        return conn.execute(
            "SELECT side, bucket_date, bucket_hour, live_row_id, amount"
            " FROM strata_recon_pending ORDER BY id").fetchall()

    def _unattr(self, sid=SID_A):
        conn = self.db._connect()
        row = conn.execute(
            "SELECT value FROM state WHERE metric_name = ?",
            (f"strata:recon:unattributed:{sid}",)).fetchone()
        return row[0] if row else 0.0

    def _run(self, payload, advance=2.0):
        self.set_endpoint("/metrics", payload)
        return self.run_round(advance=advance)

    # ---- 一：真跨午夜（任务书复现，逐秒指定本地时间）----
    def test_true_cross_midnight(self):
        """输入变化在 23:59:59（日1），缓存/输出变化在 00:00:01（日2），
        再一笔输入在 00:00:03——修正必须落回日1 的原始桶。"""
        self.clock.set_wall(datetime(2024, 1, 15, 23, 59, 57).timestamp())
        self._run(_totals(10_000, 2_000, 700), advance=0.0)     # 基线 23:59:57
        self._run(_totals(14_096, 2_000, 700))                   # 23:59:59 +4096
        self._run(_totals(14_096, 5_072, 1_212))                 # 00:00:01 +3072/+512
        self._run(_totals(15_120, 5_072, 1_276))                 # 00:00:03 +1024/+64
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get("2024-01-15"), (1024, 0, 0),
                         "日1 输入 4096 被次日修正 3072 冲回 1024（不落到达日）")
        self.assertEqual(by_date.get("2024-01-16"), (1024, 3072, 576),
                         "日2：输入2 净额 1024 + 复用 3072 + 输出 576")
        # live 行：输入行被修正为 1024；修正轮入账 0；输入2 行 1024
        deltas = [r[1] for r in self._live_rows()]
        self.assertEqual(deltas, [0, 1024, 0, 1024],
                         "live 展示已结算净额（无负值；原行被修正）")
        # 守恒：Σdaily = ΣS + unattr − 挂起贷方
        total_prompt = sum(v[0] for v in by_date.values())
        self.assertEqual(total_prompt, 2048)
        self.assertEqual(self._unattr(), 0.0)
        pend = self._pending()
        self.assertEqual(len(pend), 2, "日1 借方余额 1024 + 输入2 借方 1024")
        self.assertEqual(sorted(p[4] for p in pend), [1024.0, 1024.0])

    # ---- 一：同日修正落回原始桶 ----
    def test_same_day_correction_lands_on_original_row(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(14_096, 2_000, 700))       # +4096 借方
        self._run(_totals(14_096, 5_072, 1_212))     # −3072 修正
        by_date = self._daily_by_date()
        day = list(by_date)[0]
        self.assertEqual(by_date[day], (1024, 3072, 512))
        rows = self._live_rows()
        self.assertEqual(rows[1][1], 1024, "原始输入行 4096→1024（被修正）")
        self.assertEqual(rows[2][1], 0, "修正轮本轮入账 0")
        self.assertEqual(self._pending()[0][4], 1024.0, "借方余额 1024")

    # ---- 一：缓存先到——贷方挂起，输入到达即净额入账 ----
    def test_cache_first_credit_pending_then_matched(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(10_000, 5_072, 700))       # −3072 无借方 → 贷方挂起
        by_date = self._daily_by_date()
        self.assertEqual(by_date[list(by_date)[0]], (0, 3072, 0),
                         "贷方挂起期间：prompt 不入账，cached 正常")
        pend = self._pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0][0], "credit")
        self.assertEqual(pend[0][4], -3072.0)
        self._run(_totals(14_096, 5_072, 1_212))     # +4096 匹配贷方 3072 → 净 1024
        by_date = self._daily_by_date()
        self.assertEqual(by_date[list(by_date)[0]], (1024, 3072, 512))
        pend = self._pending()
        self.assertEqual(len(pend), 1, "贷方消费完、借方 1024 登记")
        self.assertEqual(pend[0][0], "debit")
        self.assertEqual(pend[0][4], 1024.0)

    # ---- 一：超额修正 → 贷方挂起（等待未来输入；非 unattributed）----
    def test_excess_correction_becomes_pending_credit(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(11_024, 2_000, 700))       # +1024 借方
        self._run(_totals(11_024, 5_072, 700))       # −3072：消费借方 1024 + 超额 2048
        by_date = self._daily_by_date()
        self.assertEqual(by_date[list(by_date)[0]][0], 0,
                         "借方 1024 被全额修正；超额不入今日桶")
        self.assertEqual(self._unattr(), 0.0, "超额是贷方挂起，不是 unattributed")
        pend = self._pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0][0], "credit")
        self.assertEqual(pend[0][4], -2048.0, "超额 2048 挂起为贷方")
        # 守恒：Σdaily(0) == ΣS(1024−3072=−2048) + 0 − (−2048)
        self.assertEqual(sum(v[0] for v in by_date.values()),
                         (1024 - 3072) + 0.0 - (-2048.0))
        # 未来输入到达 → 匹配贷方，净额入账
        self._run(_totals(16_096, 5_072, 700))       # ΔP=5072 → 匹配 2048 → 净 3024
        by_date = self._daily_by_date()
        self.assertEqual(by_date[list(by_date)[0]][0], 3024,
                         "贷方被未来输入匹配：5072−2048=3024")
        pend = self._pending()
        self.assertEqual(len(pend), 1, "贷方消费完、借方 3024 登记")
        self.assertEqual(pend[0][0], "debit")
        self.assertEqual(pend[0][4], 3024.0)

    # ---- 一：贷方永不匹配——保持挂起（不凭空决定）----
    def test_unmatched_credit_stays_pending(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(10_000, 5_072, 700))       # 贷方 −3072
        self._run(_totals(10_000, 5_072, 700))       # 无变化轮
        pend = self._pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0][0], "credit")
        self.assertEqual(self._unattr(), 0.0, "挂起贷方不是 unattributed")
        # 守恒：Σdaily(0) == ΣS(−3072) + 0 − (−3072)
        by_date = self._daily_by_date()
        self.assertEqual(sum(v[0] for v in by_date.values()), 0.0)

    # ---- 一：epoch 变化 → 该来源挂起额冲入 unattributed 并清空 ----
    def test_epoch_change_flushes_pending(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(14_096, 2_000, 700))       # 借方 4096
        self._run(_totals(14_096, 2_000, 700, since=2000.0))  # epoch 变化
        self.assertEqual(self._pending(), [], "epoch 清空该来源挂起")
        # §12-R2：epoch 静默结算——请求级入账已覆盖正常输入，挂起额不再
        # 冲入 unattributed（统计完整时保持 0；旧版会把已入账的 4096 计入）
        self.assertEqual(self._unattr(), 0.0, "epoch 静默结算不计 unattributed")

    # ---- 一：服务切换隔离（账本按 provider+server_id）----
    def test_service_switch_isolated_ledger(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(14_096, 2_000, 700))       # A 借方 4096
        # 切到服务 B（同 DB 同 clock）
        from configutil import make_config
        cfg_b = make_config(url="http://127.0.0.1:9092", poll_interval=2.0)
        cfg_b.llama_server.provider = "strata"
        self.collector = StrataCollector(cfg_b, self.db, clock=self.clock)
        self._install_mocks()
        self._run(_totals(10_000, 2_000, 700), advance=0.0)   # B 基线
        self._run(_totals(10_000, 5_072, 700))       # B −3072：B 无借方 → 贷方挂起
        pend = self._pending()
        self.assertEqual(len(pend), 2, "A 借方 + B 贷方各自独立挂起")
        self.assertEqual(pend[0][0], "debit")
        self.assertEqual(pend[0][4], 4096.0, "A 的借方不受 B 影响")
        self.assertEqual(pend[1][0], "credit")
        self.assertEqual(pend[1][4], -3072.0, "B 的超额挂起为贷方（不污染 A）")
        self.assertEqual(self._unattr(SID_A), 0.0)
        self.assertEqual(self._unattr(SID_B), 0.0, "贷方挂起不是 unattributed")

    # ---- 一：写失败回滚——账本与 daily 同事务 ----
    def test_write_failure_rolls_back_ledger(self):
        self._run(_totals(10_000, 2_000, 700), advance=0.0)
        self._run(_totals(14_096, 2_000, 700))       # 借方 4096 落库
        original = self.db.apply_sample
        state = {"fail": True}

        def flaky(*a, **k):
            if state["fail"]:
                state["fail"] = False
                raise sqlite3.OperationalError("injected write failure")
            return original(*a, **k)

        self.db.apply_sample = flaky
        self._run(_totals(14_096, 5_072, 1_212))     # 修正轮：写失败 → 全回滚
        self.db.apply_sample = original
        by_date = self._daily_by_date()
        day = list(by_date)[0]
        self.assertEqual(by_date[day][0], 4096, "失败轮不得留下半截修正")
        self.assertEqual(self._pending()[0][4], 4096.0, "账本随事务回滚")
        self.assertEqual(self._unattr(), 0.0)
        # 下轮成功：基线=失败轮前状态（14096/2000/700）→ ΔP=1024, ΔR=3072
        # → new=−2048 → 修正消费借方 4096 中 2048（余额 2048），本轮入账 0
        self._run(_totals(15_120, 5_072, 1_276))
        by_date = self._daily_by_date()
        self.assertEqual(by_date[day], (4096 - 2048, 3072, 576),
                         "失败轮 delta 跨轮重算，终态守恒（ΣS=4096−2048=2048）")
        self.assertEqual(self._pending()[0][4], 2048.0, "借方余额 2048")


class NegativeTpsTests(_RoundMixin, StrataCollectorTestBase):
    """二：会计修正轮 prompt_tps=None；引擎实时速率优先；stats.tps 守卫。"""

    def test_correction_round_prompt_tps_none(self):
        self._run(_totals(10_000, 2_000, 700, prompt_ms=1000.0), advance=0.0)
        self._run(_totals(14_096, 2_000, 700, prompt_ms=2000.0))   # Δ1.0s
        self._run(_totals(14_096, 5_072, 700, prompt_ms=4000.0))   # Δ2.0s 修正轮
        rows = self._live_rows()
        self.assertAlmostEqual(rows[1][2], 1024.0, places=6,
                               msg="§12-R2 ④：修正结算净额——输入轮 prompt_tps=(4096−3072)/1.0s")
        self.assertIsNone(rows[2][2],
                          "修正轮（new_prompt<0）prompt_tps=None（非 −3072/2.0）")

    def test_stats_tps_negative_guard(self):
        self.assertIsNone(tps(-3072, 1.0), "负 delta → None（会计修正非速度）")
        self.assertEqual(tps(0, 1.0), 0.0, "真实零速率仍是 0")
        self.assertIsNone(tps(5, None))
        self.assertIsNone(tps(5, 0))
        self.assertAlmostEqual(tps(1024, 2.0), 512.0)


class WindowAvgTests(unittest.TestCase):
    """二：_throughput_window_avg 只统计匹配有效样本（delta>0 且 seconds 齐）。"""

    @classmethod
    def setUpClass(cls):
        from server import _throughput_window_avg
        cls._fn = staticmethod(_throughput_window_avg)

    def test_excludes_correction_and_zero_samples(self):
        # 通道独立判定：修正轮的 prompt 通道排除；此样本 output 也为 0
        # （无生成活动）→ decode 通道同样排除。若修正轮 output>0，其 decode
        # 分量仍计入（_throughput_window_avg 按通道各自匹配有效样本）。
        samples = [
            {"prompt_delta": -3072, "prompt_seconds": 1.0,
             "output_delta": 0, "predicted_seconds": 2.0},     # 修正轮：双通道排除
            {"prompt_delta": 0, "prompt_seconds": 0.5,
             "output_delta": 0, "predicted_seconds": 0.5},     # 零增量：排除
            {"prompt_delta": 4096, "prompt_seconds": 4.0,
             "output_delta": 512, "predicted_seconds": 8.0},   # 有效
        ]
        avg = self._fn(samples)
        self.assertAlmostEqual(avg["prompt_tps_avg"], 1024.0, places=6,
                               msg="4096/4.0——修正轮的 1.0s 不进分母")
        self.assertAlmostEqual(avg["decode_tps_avg"], 64.0, places=6,
                               msg="512/8.0——修正轮 output=0 不进分子分母")

    def test_no_valid_samples_returns_none(self):
        samples = [
            {"prompt_delta": -3072, "prompt_seconds": 1.0,
             "output_delta": 0, "predicted_seconds": 1.0},
            {"prompt_delta": 0, "prompt_seconds": None,
             "output_delta": None, "predicted_seconds": None},
        ]
        avg = self._fn(samples)
        self.assertIsNone(avg["prompt_tps_avg"], "无有效样本 → None（非 0/负）")
        self.assertIsNone(avg["decode_tps_avg"])

    def test_unmatched_seconds_excluded(self):
        samples = [
            {"prompt_delta": 100, "prompt_seconds": None,
             "output_delta": 50, "predicted_seconds": 5.0},
        ]
        avg = self._fn(samples)
        self.assertIsNone(avg["prompt_tps_avg"], "有 delta 无 seconds → 排除")
        self.assertAlmostEqual(avg["decode_tps_avg"], 10.0, places=6)


class RandomizedLedgerTests(_RoundMixin, StrataCollectorTestBase):
    """七：随机化时序（字段更新时机/采集频率/跨日/缓存比例/请求数量）→
    守恒 + 各时间桶业务指标合法性。"""

    def _randomized(self, seed):
        rng = _random.Random(seed)
        self.clock.set_wall(datetime(2024, 3, 10, 23, 0, 0).timestamp())
        p, r, o = 10_000, 2_000, 700
        self._run(_totals(p, r, o), advance=0.0)     # 基线
        sum_s = 0.0                                   # Σ 原始 new_prompt
        for _ in range(24):
            mode = rng.choice(["same", "same", "input_first", "cache_first",
                               "idle"])
            dp = 0 if mode == "idle" else rng.choice(
                [0, 512, 1024, 2048, 4096, 8192])
            dr = 0 if mode == "idle" else rng.choice(
                [0, 0, 512, 1024, 3072])
            do = 0 if mode == "idle" else rng.choice([0, 64, 128, 512])
            if mode == "input_first":
                p += dp
                sum_s += dp - dr
                self._run(_totals(p, r, o), advance=rng.choice([2.0, 2.0, 5.0]))
                r += dr
                o += do
                self._run(_totals(p, r, o), advance=2.0)
            elif mode == "cache_first":
                r += dr
                sum_s += dp - dr
                self._run(_totals(p, r, o), advance=rng.choice([2.0, 3.0]))
                p += dp
                o += do
                self._run(_totals(p, r, o), advance=2.0)
            elif mode == "idle":
                self._run(_totals(p, r, o), advance=rng.choice([2.0, 4.0]))
            else:
                p += dp
                r += dr
                o += do
                sum_s += dp - dr
                self._run(_totals(p, r, o), advance=rng.choice([2.0, 2.0, 6.0]))
            if rng.random() < 0.3:
                self.clock.advance(3600.0 * rng.choice([1, 2, 13]))  # 跨小时/午夜

        # ---- 各时间桶合法性 ----
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date").fetchall()
        self.assertTrue(rows, "应产生 daily 行")
        for date, pr, ca, ou in rows:
            self.assertGreaterEqual(pr, 0, f"{date} prompt 负数")
            self.assertGreaterEqual(ca, 0, f"{date} cached 负数")
            self.assertGreaterEqual(ou, 0, f"{date} output 负数")
            compute = pr + ou
            logical = pr + ca + ou
            self.assertGreaterEqual(compute, 0, f"{date} compute 负数")
            self.assertGreaterEqual(logical, compute, f"{date} 逻辑<计算")
            denom = pr + ca
            if denom > 0:
                rate = ca / denom
                self.assertGreaterEqual(rate, 0.0)
                self.assertLessEqual(rate, 1.0 + 1e-9, f"{date} 复用率>100%")

        # ---- 守恒：Σdaily.prompt == ΣS + Σunattr − Σ挂起贷方 ----
        sum_daily = sum(x[1] for x in rows)
        unattr = conn.execute(
            "SELECT COALESCE(SUM(value),0) FROM state"
            " WHERE metric_name LIKE 'strata:recon:unattributed:%'").fetchone()[0]
        credits = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM strata_recon_pending"
            " WHERE amount < 0").fetchone()[0]
        self.assertAlmostEqual(
            sum_daily, sum_s + unattr - credits, places=6,
            msg=f"seed={seed} 守恒破坏：Σdaily={sum_daily} ΣS={sum_s} "
                f"unattr={unattr} credits={credits}")

        # ---- live 行无负 prompt_delta（visible 层）----
        neg = conn.execute(
            "SELECT COUNT(*) FROM live_samples WHERE prompt_delta < 0").fetchone()[0]
        self.assertEqual(neg, 0, "live 层不得出现负 prompt_delta")

    def test_randomized_seed_7(self):
        self._randomized(7)

    def test_randomized_seed_42(self):
        self._randomized(42)

    def test_randomized_seed_2024(self):
        self._randomized(2024)


if __name__ == "__main__":
    unittest.main()