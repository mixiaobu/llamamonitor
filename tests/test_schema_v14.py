"""
§12-R5 节四：v13 -> v14 升级——逐字段入账进度回填 + 持久幂等键 +
重放不双计（真实旧库升级：逻辑量 4608 不得变 9216）。

模拟 v1.5.0（v13）旧库：strata_booked_requests 已有足额入账行（booked_*
为 v14 新列 → NULL），降级 user_version=13 后重开触发 v13->v14 迁移。

运行：python -m unittest discover -s tests -p "test_schema_v14.py" -v
"""

import os
import tempfile
import unittest
from datetime import datetime

from db import CURRENT_SCHEMA_VERSION, Database


class SchemaV14UpgradeTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_v13_upgrade_backfills_keys_and_replay_idempotent(self):
        p = os.path.join(self.tmp, "v13.db")
        db = Database(p)
        conn = db._connect()   # 建当前 schema（v14）
        prompt_total, reused, output = 4096, 3072, 512
        start_ts = 1700000000.0
        daily_date = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
        hour = datetime.fromtimestamp(start_ts).hour
        epoch = 1000.0
        rkey = f"strata:127.0.0.1:9091:{epoch}:r1"
        # v13 已足额入账的请求行（booked_* 为 v14 新列 → NULL）
        conn.execute(
            "INSERT INTO strata_booked_requests"
            "(request_key, provider, server_id, start_ts, prompt_total,"
            " reused, output, finish, booked_at)"
            " VALUES(?, 'strata', '127.0.0.1:9091', ?, ?, ?, ?, 'stop', ?)",
            (rkey, start_ts, prompt_total, reused, output, start_ts + 1.0))
        # 原始入账后的日汇总与未归属余额（未回填时重放会据此双计）
        conn.execute(
            "INSERT INTO daily_usage(date, prompt_tokens, cached_tokens,"
            " output_tokens) VALUES(?, 1024, 3072, 512)", (daily_date,))
        for field, val in (("prompt_tokens", 1024.0), ("cached_tokens", 3072.0),
                           ("output_tokens", 512.0)):
            conn.execute(
                "INSERT INTO state(metric_name, value) VALUES(?, ?)",
                (f"strata:recon:unattr:strata:127.0.0.1:9091:{epoch}:"
                 f"{daily_date}:{hour}:{field}", val))
        conn.execute("PRAGMA user_version = 13")   # 降级触发 v13->v14 迁移
        conn.commit()
        db.close()

        db2 = Database(p)
        conn2 = db2._connect()
        self.assertEqual(
            conn2.execute("PRAGMA user_version").fetchone()[0],
            CURRENT_SCHEMA_VERSION)
        row = conn2.execute(
            "SELECT booked_prompt, booked_cached, booked_output"
            " FROM strata_booked_requests WHERE request_key = ?",
            (rkey,)).fetchone()
        self.assertEqual(tuple(row), (1024, 3072, 512),
                         "booked_* 须回填声明量（prompt_total-reused/reused/output）")
        self.assertEqual(
            conn2.execute("SELECT COUNT(*) FROM strata_booked_keys"
                          " WHERE request_key = ?", (rkey,)).fetchone()[0], 1,
            "v13 旧键须灌入持久幂等键表")

        req = {"id": "r1", "time": start_ts, "duration_s": 0.5,
               "finish": "stop", "prompt_tokens": prompt_total,
               "prompt_total": prompt_total,
               "prompt_read": prompt_total - reused, "reused": reused,
               "output_tokens": output, "prompt_ms": 100.0, "decode_ms": 200.0}
        before = conn2.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage WHERE date = ?", (daily_date,)).fetchone()
        # 重放（48h 内）：凭持久键/回填不双计
        db2._book_requests(conn2, [req], epoch, ("strata", "127.0.0.1:9091"),
                           start_ts + 10.0, daily_date, [], delta=None)
        conn2.commit()
        after = conn2.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage WHERE date = ?", (daily_date,)).fetchone()
        self.assertEqual(tuple(after), tuple(before), "48h 内重放不得双计")

        # 模拟 48h 清理：删 booked 行后重放仍须凭持久键跳过（不双计）
        conn2.execute("DELETE FROM strata_booked_requests")
        db2._book_requests(conn2, [req], epoch, ("strata", "127.0.0.1:9091"),
                           start_ts + 20.0, daily_date, [], delta=None)
        conn2.commit()
        after2 = conn2.execute(
            "SELECT prompt_tokens, cached_tokens, output_tokens"
            " FROM daily_usage WHERE date = ?", (daily_date,)).fetchone()
        self.assertEqual(tuple(after2), tuple(before),
                         "48h 清理后重放须凭 strata_booked_keys 跳过（不双计）")
        db2.close()


if __name__ == "__main__":
    unittest.main()