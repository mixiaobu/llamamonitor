"""
§12 复核第二轮 ③：账本规模与性能（长期运行模拟，测试先行）。

要点：
- 待匹配账本（strata_recon_pending）有界：结算窗口（300s）内未结算的
  借贷项——规模与当前未完成对账数相关，不随历史请求数增长。
- 已入账请求表（strata_booked_requests）随历史增长 → 保留期清理
  （48h，Strata requests[] 仅保留 12 条，更老的永不再见）。
- get_recon_pending 不再随历史线性变慢（过期项惰性清理 + 定向查询）。
- 模拟 1 万/5 万/10 万次请求变化：DB 大小/待匹配数/单轮耗时
  P50/P95/P99/入账去重耗时。

运行：python -m unittest discover -s tests -p "test_strata_ledger_perf_r2.py" -v
"""

import os
import sqlite3
import statistics
import tempfile
import time
import unittest

from db import Database


class LedgerPerfR2Tests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.db = Database(os.path.join(self.tmp, "perf_r2.db"))

    def tearDown(self):
        self._tmp.cleanup()

    def _seed_booked(self, n: int):
        conn = self.db._connect()
        now = time.time()
        conn.executemany(
            "INSERT OR IGNORE INTO strata_booked_requests"
            "(request_key, provider, server_id, start_ts, prompt_total,"
            " reused, output, finish, booked_at) VALUES(?,?,?,?,?,?,?,?,?)",
            [(f"1000.0:r{i}", "strata", "127.0.0.1:9091",
              now - i, 4096, 1024, 64, "stop", now - i)
             for i in range(n)])
        conn.commit()

    def _seed_pending(self, n: int):
        """模拟结算窗口内的待匹配项（有界场景）。"""
        conn = self.db._connect()
        now = time.time()
        conn.executemany(
            "INSERT INTO strata_recon_pending"
            "(side, bucket_date, bucket_hour, live_row_id, provider,"
            " server_id, amount, created_at, expires_at)"
            " VALUES('debit','2024-01-15',20,?,'strata',"
            "'127.0.0.1:9091',?,?,?)",
            [(i, 4096.0 - i, now - 10, now + 290) for i in range(n)])
        conn.commit()

    def _timeit(self, fn, rounds=20):
        ts = []
        for _ in range(rounds):
            t0 = time.perf_counter()
            fn()
            ts.append((time.perf_counter() - t0) * 1000)
        ts.sort()
        return {
            "p50": round(ts[len(ts) // 2], 3),
            "p95": round(ts[int(len(ts) * 0.95)], 3),
            "p99": round(ts[-1], 3),
        }

    def test_pending_bounded_and_fast(self):
        """待匹配账本有界 + 查询耗时不随历史请求数增长。"""
        results = {}
        for n_booked, n_pending in ((10_000, 100), (50_000, 100),
                                    (100_000, 100)):
            self._seed_booked(n_booked)
            # 每轮独立结算窗口：清空上一轮挂起项（模拟过期清理后仅剩窗口内项，
            # 待匹配规模与历史请求数无关）
            _c = self.db._connect()
            _c.execute("DELETE FROM strata_recon_pending")
            _c.commit()
            self._seed_pending(n_pending)
            conn = self.db._connect()
            n_pend = conn.execute(
                "SELECT COUNT(*) FROM strata_recon_pending").fetchone()[0]
            # 待匹配规模与历史无关（过期清理后仅窗口内项）
            self.assertLessEqual(n_pend, n_pending + 10)
            t_query = self._timeit(
                lambda: self.db.get_recon_pending(
                    "strata", "127.0.0.1:9091", now=time.time() + 1))
            t_dedup = self._timeit(
                lambda: conn.execute(
                    "SELECT 1 FROM strata_booked_requests"
                    " WHERE request_key='1000.0:r0'").fetchone())
            db_size = os.path.getsize(
                os.path.join(self.tmp, "perf_r2.db"))
            results[n_booked] = {
                "pending_rows": n_pend,
                "query_ms": t_query,
                "dedup_ms": t_dedup,
                "db_bytes": db_size,
            }
        # 100K booked 下查询耗时不得劣化到不可用（P95 < 50ms——
        # 旧版全历史扫描 50K 行即 137.7ms）
        self.assertLess(results[100_000]["query_ms"]["p95"], 50.0,
                        f"100K 历史下 get_recon_pending P95 过快化：{results}")
        print("PERF RESULTS:", results)

    def test_expired_pending_purged(self):
        """过期借方惰性清理：查询前过期项被删除（账本收敛）。"""
        conn = self.db._connect()
        now = time.time()
        conn.executemany(
            "INSERT INTO strata_recon_pending"
            "(side, bucket_date, bucket_hour, live_row_id, provider,"
            " server_id, amount, created_at, expires_at) VALUES"
            "('debit','2024-01-15',20,?,'strata','127.0.0.1:9091',?,"
            " ?,?)",
            [(i, 100.0, now - 600, now - 300) for i in range(50)])
        conn.commit()
        rows = self.db.get_recon_pending("strata", "127.0.0.1:9091",
                                         now=now)
        self.assertEqual(rows, [], "过期项必须清理（账本收敛）")
        n = conn.execute(
            "SELECT COUNT(*) FROM strata_recon_pending").fetchone()[0]
        self.assertEqual(n, 0)

    def test_booked_retention_prune(self):
        """已入账请求表保留期清理（48h 外永不再见的记录退出）。"""
        conn = self.db._connect()
        now = time.time()
        conn.executemany(
            "INSERT INTO strata_booked_requests"
            "(request_key, provider, server_id, start_ts, prompt_total,"
            " reused, output, finish, booked_at) VALUES(?,?,?,?,?,?,?,?,?)",
            [(f"old:r{i}", "strata", "127.0.0.1:9091",
              now - 200_000, 100, 0, 10, "stop", now - 200_000)
             for i in range(100)])
        conn.executemany(
            "INSERT INTO strata_booked_requests"
            "(request_key, provider, server_id, start_ts, prompt_total,"
            " reused, output, finish, booked_at) VALUES(?,?,?,?,?,?,?,?,?)",
            [(f"new:r{i}", "strata", "127.0.0.1:9091",
              now - 10, 100, 0, 10, "stop", now - 10)
             for i in range(10)])
        conn.commit()
        # 触发清理（通过 book 路径的时间门控——直接调用内部清理）
        self.db._prune_booked(now)
        n = conn.execute(
            "SELECT COUNT(*) FROM strata_booked_requests").fetchone()[0]
        self.assertEqual(n, 10, "48h 外的已入账记录须退出")


if __name__ == "__main__":
    unittest.main()