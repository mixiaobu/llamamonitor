"""
§12 复核第二轮 ①：Strata 请求级入账（请求证据优先）+ 有界账本（测试先行）。

设计（任务书 m25460 ①）：
- 业务统计（daily_usage/by_source 的 prompt/cached/output）改为**请求级入账**：
  /metrics requests[] 的完成请求携带最终值（prompt_read = prompt_total −
  reused、reused、output_tokens、time=请求开始、finish、id）——每轮扫描
  未入账请求，按**请求开始时间**归桶入账（strata_booked_requests v13 表
  去重 + 重置水位线）。分轮上报的修正问题从根上消失：请求记录只在完成
  时出现一次，值即终值。
- 账本（strata_recon_pending）职责收窄为 **live_samples 行修正**：借方=
  正 new_prompt 轮（live 行 id + 净额），贷方=无借方可配的负修正挂起；
  **expires_at 结算窗口**（SETTLE_WINDOW=300s）——过期借方=已结算退出
  （不得被数天后的无关修正冲减）；修正只改 live 行（不再触碰 daily/
  by_source——日期行重建问题消失）。
- unattributed 重定义：= 孤儿修正（无在窗借方可配）+ 缺字段不可入账请求
  计数。**epoch 冲刷不再把正常已入账输入计入 unattributed**（请求记录
  已入账=正常完成，静默结算）。
- live 行 prompt_tps 加来源标记（engine/delta）：修正只重算 delta 派生
  的 tps，不误改引擎独立上报速率。

运行：python -m unittest discover -s tests -p "test_strata_request_booking.py" -v
"""

import os
import tempfile
import unittest
from datetime import datetime

from configutil import make_config
from db import Database
from strata_collector import StrataCollector
from test_strata_collector import StrataCollectorTestBase

DAY1 = "2024-01-15"
DAY2 = "2024-01-16"


def _totals(prompt, reused, output, since=1000.0, prompt_ms=1000.0,
            decode_ms=2000.0):
    return {
        "totals": {
            "prompt_tokens": prompt, "reused": reused,
            "output_tokens": output, "since": since,
            "drafts_offered": 0, "drafts_accepted": 0,
            "prompt_ms": prompt_ms, "decode_ms": decode_ms,
        },
        "live": {"state": "idle", "running": 0, "outside_slots": 0,
                 "waiting": 0},
    }


def _req(req_id, start_ts, finish, prompt_total, reused, output,
         read=None):
    return {
        "id": req_id, "time": start_ts, "finish": finish,
        "prompt_total": prompt_total, "reused": reused,
        "output_tokens": output,
        "prompt_read": read if read is not None else prompt_total - reused,
        "prompt_ms": 100.0, "decode_ms": 200.0,
    }


def _metrics(totals_payload, requests=None):
    d = dict(totals_payload)
    d["requests"] = requests if requests is not None else []
    return d


class RequestBookingTests(StrataCollectorTestBase):
    """请求级入账：按天/按来源/幂等/归属/缺失/重置水位/epoch。"""

    def setUp(self):
        super().setUp()
        # 基线轮：T0 起（本地 06:13 左右——测试用显式 time 字段控制归属日）
        self.set_endpoint("/metrics", _metrics(_totals(10_000, 2_000, 700)))
        self.run_round()

    def _daily_by_date(self):
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage ORDER BY date").fetchall()
        return {r[0]: tuple(r[1:]) for r in rows}

    def _by_source(self):
        conn = self.db._connect()
        rows = conn.execute(
            "SELECT date, provider, server_id, prompt_tokens, cached_tokens,"
            " output_tokens FROM daily_usage_by_source ORDER BY date").fetchall()
        return {r[0]: (r[1], r[2], r[3], r[4], r[5]) for r in rows}

    def _unattr(self, suffix=""):
        conn = self.db._connect()
        row = conn.execute(
            "SELECT COALESCE(SUM(value),0) FROM state WHERE metric_name LIKE ?",
            (f"strata:recon:unattributed:%{suffix}",)).fetchone()
        return row[0]

    def _pending(self):
        conn = self.db._connect()
        return conn.execute(
            "SELECT side, amount, expires_at FROM strata_recon_pending"
            " ORDER BY id").fetchall()

    # ---- 任务书复现：场景 B 不得污染第一天 ----

    def test_scenario_b_no_cross_day_pollution(self):
        """第一天正常请求 +4096；第二天分轮（先输入后缓存）——第一天必须
        保持 4096（请求级入账按终值，无跨日冲减）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        t2 = datetime(2024, 1, 16, 9, 0, 0).timestamp()
        # 第一天：请求完成（同轮 totals + 请求记录）
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "stop", 4_096, 0, 64)]))
        self.run_round()
        # 第二天轮1：仅输入 +4096（请求未完成，无记录）
        self.set_endpoint("/metrics", _metrics(
            _totals(18_192, 2_000, 764)))
        self.run_round()
        # 第二天轮2：缓存 +3072 / 输出 +512，请求完成
        self.set_endpoint("/metrics", _metrics(
            _totals(18_192, 5_072, 1_276),
            [_req("r1", t1, "stop", 4_096, 0, 64),
             _req("r2", t2, "stop", 4_096, 3_072, 512)]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1), (4_096, 0, 64),
                         "第一天：请求 r1 终值入账，不受第二天修正影响")
        self.assertEqual(by_date.get(DAY2), (1_024, 3_072, 512),
                         "第二天：r2 按终值 1024/3072/512 入账")
        # 逻辑总量/复用率（第二天）
        p, c, o = by_date[DAY2]
        self.assertEqual(p + c + o, 4_608)
        self.assertAlmostEqual(c / (p + c) * 100, 75.0, places=6)

    def test_scenario_a_same_round(self):
        """场景 A：同轮更新——与场景 B 终态完全一致。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        t2 = datetime(2024, 1, 16, 9, 0, 0).timestamp()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "stop", 4_096, 0, 64)]))
        self.run_round()
        self.set_endpoint("/metrics", _metrics(
            _totals(18_192, 5_072, 1_276),
            [_req("r1", t1, "stop", 4_096, 0, 64),
             _req("r2", t2, "stop", 4_096, 3_072, 512)]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1), (4_096, 0, 64))
        self.assertEqual(by_date.get(DAY2), (1_024, 3_072, 512))

    # ---- 72 小时隔离 ----

    def test_72h_orphan_correction_isolated(self):
        """第一天请求已结算；72 小时后孤儿修正（无在窗借方）→ unattributed，
        第一天不受冲减（旧全历史 FIFO 会把修正扣到第一天）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "stop", 4_096, 0, 64)]))
        self.run_round()
        # 72 小时后：totals reused 突增（孤儿修正——对应请求早已结算/被清理）
        self.clock.advance(72 * 3600)
        self.set_endpoint("/metrics", _metrics(_totals(14_096, 5_072, 764)))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1), (4_096, 0, 64),
                         "第一天不被 72 小时后的修正冲减")
        # 修正进入 unattributed（借方已过期结算）或贷方挂起——不得改第一天
        pend = self._pending()
        cred = [p for p in pend if p[0] == "credit"]
        self.assertTrue(cred or self._unattr() > 0,
                        "孤儿修正应挂起贷方或入 unattributed")

    # ---- 归属：按请求开始时间归桶 ----

    def test_request_attributed_to_start_bucket(self):
        """请求 23:59 开始、00:01 完成 → 入账到开始日（跨午夜）。"""
        t_start = datetime(2024, 1, 15, 23, 59, 0).timestamp()
        self.clock.set_wall(datetime(2024, 1, 16, 0, 1, 0).timestamp())
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t_start, "stop", 4_096, 0, 64)]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1), (4_096, 0, 64),
                         "按请求开始时间归桶（完成日=日2 不入账日2）")
        self.assertNotIn(DAY2, [d for d in by_date if by_date[d][0] != 0] or [],
                         "日2 无该请求入账")

    # ---- 幂等 ----

    def test_idempotent_booking(self):
        """同一请求出现在连续多轮 requests[] → 只入账一次。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        req = _req("r1", t1, "stop", 4_096, 0, 64)
        for _ in range(3):
            self.set_endpoint("/metrics", _metrics(
                _totals(14_096, 2_000, 764), [req]))
            self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1), (4_096, 0, 64),
                         "重复出现的请求不得重复入账")
        conn = self.db._connect()
        n = conn.execute(
            "SELECT COUNT(*) FROM strata_booked_requests").fetchone()[0]
        self.assertEqual(n, 1)

    # ---- 缺字段 ----

    def test_missing_fields_unbookable(self):
        """请求缺 reused → 不可入账：计数 unattributed_requests，不入账。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        bad = _req("r1", t1, "stop", 4_096, 0, 64)
        del bad["reused"]
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764), [bad]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1, (0, 0, 0))[0], 0,
                         "缺字段请求不入账（不伪造）")
        conn = self.db._connect()
        row = conn.execute(
            "SELECT value FROM state WHERE metric_name LIKE"
            " 'strata:recon:unbookable_requests%'").fetchone()
        self.assertIsNotNone(row, "缺字段请求须计数（统计不完整标记）")

    # ---- 完成状态变体 ----

    def test_cancel_and_disconnect_booked(self):
        """cancel/disconnect 完成的请求同样入账（消耗了 Token）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        t2 = datetime(2024, 1, 15, 21, 0, 0).timestamp()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "cancel", 2_048, 0, 32),
             _req("r2", t2, "disconnect", 2_048, 1_024, 32)]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1, (0, 0, 0))[0], 4_096 - 1_024,
                         "cancel+disconnect 均入账（新计算=2048+1024−1024）")

    # ---- 重置水位线 ----

    def test_reset_watermark_skips_old_requests(self):
        """重置统计后：requests[] 中重置前开始的请求不得重新入账；
        重置后开始的新请求正常入账。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        t2 = datetime(2024, 1, 15, 22, 0, 0).timestamp()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "stop", 4_096, 0, 64)]))
        self.run_round()
        before = self._daily_by_date().get(DAY1)
        self.assertEqual(before, (4_096, 0, 64))
        # 重置统计（隔离库）——Counter baseline 保留；§12-R3 节三：传注入时钟
        # （FakeClock），避免 reset_at=time.time()（真实 2026）与测试请求时间
        # （2024-01）量纲不一致导致水位误跳过新请求
        self.db.reset_statistics(now=self.clock.now())
        conn = self.db._connect()
        n_pending = conn.execute(
            "SELECT COUNT(*) FROM strata_recon_pending").fetchone()[0]
        n_booked = conn.execute(
            "SELECT COUNT(*) FROM strata_booked_requests").fetchone()[0]
        self.assertEqual(n_pending, 0, "重置须清账本")
        self.assertEqual(n_booked, 0, "重置须清已入账请求表")
        # 重置后下一轮：r1 仍在 requests[]（Strata 保留 12 条）——不得重入账
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "stop", 4_096, 0, 64)]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertNotIn(DAY1, by_date, "重置前开始的请求不得重建历史日期")
        # 重置后开始的新请求 → 正常入账
        self.set_endpoint("/metrics", _metrics(
            _totals(18_192, 2_000, 828),
            [_req("r1", t1, "stop", 4_096, 0, 64),
             _req("r2", t2 + 3600 * 3, "stop", 4_096, 0, 64)]))
        self.run_round()
        by_date = self._daily_by_date()
        # r2 开始于 t2+3h = 次日 01:00 → 归 DAY2（r1 已在 _recon_seen，不重入账）
        self.assertEqual(by_date.get(DAY2), (4_096, 0, 64),
                         "重置后开始的新请求正常入账（按请求开始时间归桶）")

    # ---- epoch：正常输入不计入 unattributed ----

    def test_epoch_flush_normal_input_not_unattributed(self):
        """正常无缓存输入 4096（请求已完成并入账）+ epoch 变化 →
        unattributed 保持 0（旧版会把已正常统计的 4096 计入）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("r1", t1, "stop", 4_096, 0, 64)]))
        self.run_round()
        self.assertEqual(self._unattr(), 0.0)
        # epoch 变化（服务重启）
        self.set_endpoint("/metrics", _metrics(
            _totals(0, 0, 0, since=2000.0)))
        self.run_round()
        self.assertEqual(self._unattr(), 0.0,
                         "正常已入账输入 + epoch 变化 ≠ unattributed")
        conn = self.db._connect()
        n = conn.execute(
            "SELECT COUNT(*) FROM strata_recon_pending").fetchone()[0]
        self.assertEqual(n, 0, "epoch 清空该来源挂起")

    # ---- 借方过期结算 ----

    def test_debit_expiry_settles(self):
        """借方超过结算窗口（300s）→ 退出账本（已结算）；之后的修正
        不得冲减它（对应 live 行保持原值）。"""
        self.set_endpoint("/metrics", _metrics(_totals(14_096, 2_000, 764)))
        self.run_round()                      # 正 delta → 借方（live 行）
        rows_before = self.db._connect().execute(
            "SELECT prompt_delta FROM live_samples ORDER BY id").fetchall()
        self.clock.advance(301)               # 超过结算窗口
        self.set_endpoint("/metrics", _metrics(_totals(14_096, 5_072, 764)))
        self.run_round()                      # 修正 −3072：借方已过期
        pend = self._pending()
        debits = [p for p in pend if p[0] == "debit"]
        self.assertEqual(debits, [], "过期借方必须退出账本")
        # 修正无在窗借方 → 贷方挂起或 unattributed；live 原行不被冲减
        rows_after = self.db._connect().execute(
            "SELECT prompt_delta FROM live_samples ORDER BY id").fetchall()
        # 修正轮自身新增一条 live 行（prompt_delta=0）——须保持原行不被冲减：
        # rows_after 去掉末行（新行）应等于 rows_before。
        self.assertEqual(
            [r[0] for r in rows_before], [r[0] for r in rows_after][:-1],
            "过期借方对应的 live 行不得被无关修正冲减")

    # ---- 按来源 ----

    def test_per_source_booking(self):
        """两个服务身份各自入账（by_source 独立）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        cfg_b = make_config(url="http://127.0.0.1:9092", poll_interval=2.0)
        cfg_b.llama_server.provider = "strata"
        col_b = StrataCollector(cfg_b, self.db, clock=self.clock)
        self.collector = col_b
        self._install_mocks()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764),
            [_req("rB", t1, "stop", 4_096, 1_024, 64)]))
        self.run_round()
        src = self._by_source()
        row = src.get(DAY1)
        self.assertIsNotNone(row)
        self.assertEqual(row[1], "127.0.0.1:9092", "按来源入账")
        self.assertEqual(row[2:], (3_072, 1_024, 64),
                         "来源 B：新计算 3072/复用 1024/输出 64")

    # ---- §12-R3 节二：升级惰性播种 ----

    def test_upgrade_lazy_seed_no_rebook(self):
        """§12-R4 节②/③：惰性播种水位已删（MAX(start_ts) 无法证明更早请求
        已覆盖）。旧版把 r1 记入 perf_requests 但 daily 未入账；升级后首次
        采集 delta+[r1]：门因 delta 覆盖放行 → r1 入账一次、daily=ONE（逻辑
        4608，而非双记 9216）——守恒由 unattr 回拨承接，不再靠水位跳过。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        conn = self.db._connect()
        conn.execute(
            "INSERT INTO perf_requests(server_id, instance_id, request_id,"
            " start_ts, prompt_tokens, prompt_new, cached_tokens,"
            " output_tokens, finish) VALUES(?,?,?,?,?,?,?,?,?)",
            ("127.0.0.1:9091", "inst", "r1", t1, 4_096, 1_024, 3_072, 512,
             "stop"))
        conn.commit()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 5_072, 1_212),
            [_req("r1", t1, "stop", 4_096, 3_072, 512)]))
        self.run_round()
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get("2024-01-15"), (1_024, 3_072, 512),
                         "r1 入账一次 → daily=ONE（逻辑 4608，非 9216 双记）")

    # ---- §12-R3 节六 B：回滚不污染去重缓存 ----

    def test_rollback_does_not_pollute_seen(self):
        """§12-R3 节六问题 B：事务中途 SQL 异常（触发器 ABORT）回滚不得
        污染 _recon_seen；移除触发器重试同一请求正常入账（而非永久标记
        已入账恒 0）。

        轮 1 入 r0（提交，状态缓存推进至 14096）；轮 2 totals 前进至
        18192（delta=4096 再次覆盖 r1）→ r1 过门到达 INSERT → ABORT →
        整事务回滚。状态缓存仅落库成功后推进（strata_collector.py:2283）
        → 回滚不推进 → 轮 3 previous 仍为 14096 → delta=4096 再次覆盖
        r1 → r1 正常入账。"""
        t0 = datetime(2024, 1, 15, 19, 0, 0).timestamp()
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        req0 = _req("r0", t0, "stop", 4_096, 0, 64)
        req1 = _req("r1", t1, "stop", 4_096, 0, 64)
        # 轮 1：成功入账 r0（状态缓存 → 14096；r0 入 seen）
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764), [dict(req0)]))
        self.run_round()
        # 触发器：r1 的 INSERT 中止 → 轮 2 整事务回滚
        conn = self.db._connect()
        conn.execute(
            "CREATE TRIGGER trg_abort_booked BEFORE INSERT ON "
            "strata_booked_requests WHEN NEW.request_key LIKE '%:r1' "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END")
        conn.commit()
        # 轮 2：totals 前进（+4096 prompt 确认 r1）→ unattr 覆盖 r1 →
        # r1 到达 INSERT → ABORT → 回滚（状态缓存不推进）
        self.set_endpoint("/metrics", _metrics(
            _totals(18_192, 2_000, 828), [dict(req0), dict(req1)]))
        try:
            self.run_round()          # r1 INSERT → ABORT → 回滚
        except Exception:
            pass                        # 采集器可能吞异常——无论哪种回滚已发生
        conn.execute("DROP TRIGGER trg_abort_booked")
        conn.commit()
        seen_keys = list(getattr(self.db, "_recon_seen", {}).keys())
        self.assertFalse(any(k.endswith(":r1") for k in seen_keys),
                         "回滚不得污染 _recon_seen（节六问题 B）")
        # 重试：轮 2 回滚 → 状态缓存未推进（仍 14096）→ 本轮 delta=4096
        # 再次覆盖 r1 → r1 正常入账（r0 在 seen 跳过）
        self.set_endpoint("/metrics", _metrics(
            _totals(18_192, 2_000, 828), [dict(req0), dict(req1)]))
        self.run_round()
        keys = [b[0] for b in conn.execute(
            "SELECT request_key FROM strata_booked_requests").fetchall()]
        self.assertEqual(len(keys), 2, "r0+r1 各自入账一次")
        self.assertTrue(any(k.endswith(":r1") for k in keys),
                        "回滚后重试 r1 须正常入账（节六问题 B）")

    # ---- §12-R3 节七：同 epoch+rid 两服务身份 ----

    def test_two_service_same_epoch_rid_isolated(self):
        """§12-R3 节七：相同 epoch(since)+相同 request_id 的两服务不得串档
        ——各自独立入账（旧版键仅 epoch:id 时第二服务得 0）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        req = _req("r1", t1, "stop", 4_096, 0, 64)
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764), [dict(req)]))
        self.run_round()                       # 服务 A 9091
        cfg_b = make_config(url="http://127.0.0.1:9092", poll_interval=2.0)
        cfg_b.llama_server.provider = "strata"
        col_b = StrataCollector(cfg_b, self.db, clock=self.clock)
        self.collector = col_b
        self._install_mocks()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764), [dict(req)]))
        self.run_round()                       # 服务 B 9092——同 epoch+rid
        conn = self.db._connect()
        keys = [b[0] for b in conn.execute(
            "SELECT request_key FROM strata_booked_requests").fetchall()]
        self.assertEqual(len(keys), 2, "两服务各自入账 r1 一次")
        self.assertEqual(len(set(keys)), 2,
                         "身份含服务（provider:server_id）——不得串档")
        rows = conn.execute(
            "SELECT server_id, prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage_by_source WHERE date = ? ORDER BY server_id",
            (DAY1,)).fetchall()
        by_sid = {r[0]: tuple(r[1:]) for r in rows}
        self.assertEqual(by_sid.get("127.0.0.1:9091"), (4_096, 0, 64))
        self.assertEqual(by_sid.get("127.0.0.1:9092"), (4_096, 0, 64),
                         "同 epoch+rid 两服务——第二服务不得为 0")

    # ---- §12-R3 节七：48h 重放持久水位 ----

    def test_48h_replay_watermark_prevents_rebook(self):
        """§12-R3 节七：booked 被 48h 保留清理后上游仍保留旧请求；持久
        覆盖水位防重放重入账（4608→9216 修复）。"""
        t1 = datetime(2024, 1, 15, 20, 0, 0).timestamp()
        req = _req("r1", t1, "stop", 4_096, 0, 64)
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764), [dict(req)]))
        self.run_round()
        conn = self.db._connect()
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM strata_booked_requests").fetchone()[0],
            1, "r1 已入账")
        conn.execute("DELETE FROM strata_booked_requests")   # 模拟 48h 清理
        conn.commit()
        self.set_endpoint("/metrics", _metrics(
            _totals(14_096, 2_000, 764), [dict(req)]))
        self.run_round()                       # 重放——水位防重入账
        by_date = self._daily_by_date()
        self.assertEqual(by_date.get(DAY1), (4_096, 0, 64),
                         "booked 清理后持久水位防旧请求重入账（节七）")


if __name__ == "__main__":
    unittest.main()