"""
§12 复核 ③/⑦ + §12-R5：schema 迁移链（至当前 v14、幂等、高版本只读）。

 v13 = strata_booked_requests 表 + strata_recon_pending.expires_at +
live_samples.prompt_tps_source。v14 = strata_booked_requests 增
booked_prompt/booked_cached/booked_output（逐字段入账进度）+
strata_booked_keys 持久幂等键表。v12 旧库：expires_at 回填 created_at+300。

运行：python -m unittest discover -s tests -p "test_schema_v13.py" -v
"""

import os
import sqlite3
import tempfile
import unittest

from db import CURRENT_SCHEMA_VERSION, Database


class SchemaV13Tests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_fresh_db_is_current_with_new_structures(self):
        self.assertEqual(CURRENT_SCHEMA_VERSION, 16)
        p = os.path.join(self.tmp, "fresh.db")
        db = Database(p)
        conn = db._connect()
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], 16)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("strata_booked_requests", tables)
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(strata_recon_pending)")}
        self.assertIn("expires_at", cols, "v12 表须增列（不重建）")
        lcols = {r[1] for r in conn.execute(
            "PRAGMA table_info(live_samples)")}
        self.assertIn("prompt_tps_source", lcols)
        bcols = {r[1] for r in conn.execute(
            "PRAGMA table_info(strata_booked_requests)")}
        for _c in ("booked_prompt", "booked_cached", "booked_output"):
            self.assertIn(_c, bcols, "v14 须增逐字段入账进度列")
        self.assertIn("strata_booked_keys", tables, "v14 须建持久幂等键表")
        db.close()

    def test_v12_to_v13_upgrade_backfills_expires(self):
        """v12 旧库升级：expires_at 回填 created_at+300；数据保留。"""
        p = os.path.join(self.tmp, "v12.db")
        db = Database(p)
        db._connect()   # 构造函数不迁移——此处触发 schema + 迁移（至 v13）
        db.close()
        # 模拟 v12：回退 v13 新增结构（DROP 新表/新列），版本置 12
        conn = sqlite3.connect(p)
        conn.execute("DROP TABLE IF EXISTS strata_booked_requests")
        try:
            conn.execute(
                "ALTER TABLE strata_recon_pending DROP COLUMN expires_at")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "ALTER TABLE live_samples DROP COLUMN prompt_tps_source")
        except sqlite3.OperationalError:
            pass
        conn.execute("INSERT INTO strata_recon_pending"
                     "(side, bucket_date, bucket_hour, live_row_id,"
                     " provider, server_id, amount, created_at)"
                     " VALUES('debit','2024-01-15',20,1,'strata',"
                     "'127.0.0.1:9091',4096.0,1700000000.0)")
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
        conn.close()
        # 重开 → 迁移 v12→v13
        db2 = Database(p)
        conn2 = db2._connect()
        self.assertEqual(
            conn2.execute("PRAGMA user_version").fetchone()[0], 16)
        row = conn2.execute(
            "SELECT amount, expires_at FROM strata_recon_pending").fetchone()
        self.assertIsNotNone(row, "v12 数据须保留")
        self.assertAlmostEqual(row[1], 1700000000.0 + 300.0, places=3,
                               msg="expires_at 须回填 created_at+300")
        db2.close()

    def test_reopen_idempotent(self):
        """重复打开（重复升级）：幂等无错、版本稳定。"""
        p = os.path.join(self.tmp, "idem.db")
        for _ in range(2):
            db = Database(p)
            db.close()
        db = Database(p)
        conn = db._connect()
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], 16)
        n = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            " AND name='strata_booked_requests'").fetchone()[0]
        self.assertEqual(n, 1, "重复迁移不得产生重复表")
        db.close()

    def test_higher_version_readonly(self):
        """未来版本（v17+）→ 只读 incompatible 降级保护。"""
        p = os.path.join(self.tmp, "future.db")
        db = Database(p)
        db.close()
        conn = sqlite3.connect(p)
        conn.execute("PRAGMA user_version = 17")
        conn.commit()
        conn.close()
        db2 = Database(p)
        db2._connect()   # 触发版本检查（v14 > v13 → incompatible 只读）
        self.assertNotEqual(db2.health, "healthy",
                            "高版本库须进入保护（只读）")
        db2.close()


if __name__ == "__main__":
    unittest.main()
