"""
问题7：SQLite error 11（database disk image is malformed）——损坏检测与
抢救式恢复契约（1.6.0 发布前修复轮）。

真实案例（seed160_offline.db，2026-12-20）：非优雅退出遗留 WAL 未
checkpoint（+疑似不一致拷贝）→ quick_check/integrity_check/VACUUM INTO
全部 RAISED "database disk image is malformed"（btreeInitPage error 11 /
Rowid out of order / 2nd reference to page）；仅 backup API（字节级页拷贝）
与逐表抢救能取出数据。全表 COUNT(*) 全绿是假象（planner 走完整索引而非
表 btree）。

恢复契约（db.recover_database；真实验证 _live_test/issue7_recover.py，
repaired.db：18 表、4 表抢救、gpu_samples +40528/-320、system_samples
+19908/-331、终态 integrity bad=0）：
1. 损坏表：整表扫描 RAISED；完好索引 rowid 清单 + 逐行点查抢救；
   单行失败跳过并计数（无静默丢失）；无索引时暴力 rowid 探测。
2. recover_database(src, dst) 不改 src；dst integrity_check 全 ok；
   完好表行数精确一致；损坏表 recovered+skipped == 原行数。
3. 应用能正常打开恢复库（/api/health database=healthy）。

运行：python -m unittest discover -s tests -p "test_db_recovery.py" -v
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database, recover_database
from server import build_app

LIVE_COLS = ("timestamp, prompt_tps, decode_tps,"
             " prompt_delta, output_delta, requests_processing, busy_slots")


def _build(path: Path, n_live: int = 50) -> None:
    """建正常库（live_samples n_live 行）并 checkpoint——页面级损坏的前置。"""
    db = Database(path)
    conn = db._connect()
    conn.executemany(
        f"INSERT INTO live_samples({LIVE_COLS}) VALUES(?,?,?,?,?,?,?)",
        [(1_700_000_000 + i, 1.0, 2.0, 10, 20, 1, 1) for i in range(n_live)])
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


def _page_size(path: Path) -> int:
    with sqlite3.connect(path) as c:
        return c.execute("PRAGMA page_size").fetchone()[0]


def _rootpage(path: Path, table: str) -> int:
    with sqlite3.connect(path) as c:
        return c.execute(
            "SELECT rootpage FROM sqlite_master WHERE name=?",
            (table,)).fetchone()[0]


def _corrupt_page(path: Path, page: int) -> None:
    """整页覆写 0xFF——页头失效 → btreeInitPage error 11（真实案例同签名）。"""
    ps = _page_size(path)
    with open(path, "r+b") as f:
        f.seek((page - 1) * ps)
        f.write(b"\xff" * ps)


def _integrity_ok(path: Path) -> bool:
    with sqlite3.connect(path) as c:
        rows = c.execute("PRAGMA integrity_check").fetchall()
        return all(r[0] == "ok" for r in rows)


def _count(path: Path, table: str) -> int:
    with sqlite3.connect(path) as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class TestDbRecovery(unittest.TestCase):

    def setUp(self):
        # ignore_cleanup_errors：Windows 下残留连接句柄不阻断临时目录清理
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_corrupted_table_scan_raises(self):
        """损坏检测：live_samples 根页整页 0xFF → 整表扫描 RAISED。"""
        p = self.tmp / "corrupt.db"
        _build(p)
        _corrupt_page(p, _rootpage(p, "live_samples"))
        with sqlite3.connect(p) as c:
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("SELECT * FROM live_samples").fetchall()
            try:
                bad = [r[0] for r in c.execute("PRAGMA quick_check").fetchall()
                       if r[0] != "ok"]
            except sqlite3.DatabaseError:
                bad = ["raised"]
            self.assertTrue(bad, "quick_check 应报损坏")

    def test_recover_corrupted_accounting(self):
        """损坏库恢复：dst integrity 全 ok；完好表精确；
        损坏表 recovered+skipped == 原行数（无静默丢失）。"""
        p = self.tmp / "corrupt2.db"
        _build(p, n_live=50)
        _corrupt_page(p, _rootpage(p, "live_samples"))
        out = self.tmp / "out.db"
        stats = recover_database(str(p), str(out))
        self.assertTrue(_integrity_ok(out), "恢复库 integrity_check 应全 ok")
        # 完好表（除损坏的 live_samples）：行数与 src 精确一致
        with sqlite3.connect(p) as c:
            src_tables = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")]
        with sqlite3.connect(out) as c2:
            for t in src_tables:
                if t == "live_samples":
                    continue
                try:
                    want = c.execute(
                        f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                except sqlite3.DatabaseError:
                    continue  # src 侧该表也损坏（本场景不应发生）
                got = c2.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                self.assertEqual(got, want, f"完好表 {t} 行数不一致")
        rec = stats["tables"]["live_samples"]
        self.assertEqual(rec["recovered"] + rec["skipped"], 50,
                         "每行必须被恢复或计入跳过（无静默丢失）")
        self.assertEqual(_count(out, "live_samples"), rec["recovered"])

    def test_recover_healthy_roundtrip(self):
        """健康库往返：行数精确一致、scan 模式零跳过。"""
        p = self.tmp / "healthy.db"
        _build(p, n_live=100)
        out = self.tmp / "out2.db"
        stats = recover_database(str(p), str(out))
        self.assertTrue(_integrity_ok(out))
        self.assertEqual(_count(out, "live_samples"), 100)
        rec = stats["tables"]["live_samples"]
        self.assertEqual((rec["mode"], rec["recovered"], rec["skipped"]),
                         ("scan", 100, 0))

    def test_app_opens_repaired_db(self):
        """应用能正常打开恢复库：/api/health database=healthy。"""
        p = self.tmp / "corrupt3.db"
        _build(p, n_live=30)
        _corrupt_page(p, _rootpage(p, "live_samples"))
        out = self.tmp / "out3.db"
        recover_database(str(p), str(out))
        db2 = Database(out)
        collector = MetricsCollector(make_config(), db2)
        app = build_app(db2, collector)
        client = TestClient(app)
        h = client.get("/api/health").json()
        self.assertEqual(h["database"], "healthy")


if __name__ == "__main__":
    unittest.main()