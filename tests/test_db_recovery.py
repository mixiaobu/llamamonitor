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

import hashlib
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
    # 注意：`with sqlite3.connect(...)` 只提交事务不关连接——泄漏的读连接
    # 会在 Windows 锁住 inode（硬链接删除场景 WinError 32），必须显式 close
    c = sqlite3.connect(path)
    try:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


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


def _corrupt_page_tail(path: Path, page: int, keep: int = 100) -> None:
    """从页内偏移 keep 起覆写 0xFF——保留页头（page 1 = SQLite 头 100 字节
    + sqlite_master 根），用于「文件合法但 schema 不可读」场景。"""
    ps = _page_size(path)
    with open(path, "r+b") as f:
        f.seek((page - 1) * ps + keep)
        f.write(b"\xff" * (ps - keep))


def _sha(path) -> str | None:
    p = Path(path)
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _build_plain(path: Path, n: int, indexed: bool) -> None:
    """自定义小库（非 Database schema）：单表 t，可选索引 ix_t。"""
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        if indexed:
            c.execute("CREATE INDEX ix_t ON t(v)")
        c.executemany("INSERT INTO t(v) VALUES(?)", [(f"v{i}",) for i in range(n)])
        c.commit()
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _rootpage_of(path: Path, obj: str) -> int:
    with sqlite3.connect(path) as c:
        return c.execute(
            "SELECT rootpage FROM sqlite_master WHERE name=?", (obj,)).fetchone()[0]


class TestRecoverSafety(unittest.TestCase):
    """RC 一节：恢复安全契约——前置验证/同路径拒绝/目标不覆盖/WAL 不变/
    中途退出清理。全部隔离临时库，绝不触碰用户真实数据库。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _mk(self, name="src.db", n=10):
        p = self.tmp / name
        _build(p, n_live=n)
        return p

    # ---- 前置验证（零副作用拒绝）----

    def test_reject_src_missing(self):
        p = self.tmp / "nope.db"
        out = self.tmp / "out.db"
        with self.assertRaises(ValueError):
            recover_database(str(p), str(out))
        self.assertFalse(out.exists(), "src 不存在时不得创建 dst")

    def test_reject_not_sqlite(self):
        p = self.tmp / "garbage.db"
        p.write_bytes(b"definitely not a sqlite database" * 8)
        out = self.tmp / "out.db"
        with self.assertRaises(ValueError):
            recover_database(str(p), str(out))
        self.assertFalse(out.exists())

    def test_reject_same_path(self):
        p = self._mk()
        with self.assertRaises(ValueError):
            recover_database(str(p), str(p))
        self.assertEqual(_count(p, "live_samples"), 10, "同路径不得清空原库")

    def test_reject_alias_path(self):
        p = self._mk()
        alias = os.path.join(str(self.tmp), "..", self.tmp.name, "src.db")
        with self.assertRaises(ValueError):
            recover_database(alias, str(p))
        with self.assertRaises(ValueError):
            recover_database(str(p), alias)
        self.assertEqual(_count(p, "live_samples"), 10)

    def test_reject_hardlink(self):
        p = self._mk()
        h = self.tmp / "hard.db"
        os.link(str(p), str(h))
        try:
            with self.assertRaises(ValueError):
                recover_database(str(p), str(h))
            self.assertEqual(_count(p, "live_samples"), 10)
            self.assertEqual(_count(h, "live_samples"), 10, "硬链接另一端不得被清空")
        finally:
            try:
                os.remove(str(h))
            except PermissionError:
                pass  # 其它泄漏读连接持有 inode 时由 tmp 清理兜底

    def test_reject_symlink(self):
        p = self._mk()
        s = self.tmp / "sym.db"
        try:
            os.symlink(str(p), str(s))
        except OSError:
            self.skipTest("symlink 需要权限（Windows 开发者模式）")
        try:
            with self.assertRaises(ValueError):
                recover_database(str(p), str(s))
            self.assertEqual(_count(p, "live_samples"), 10)
        finally:
            s.unlink()

    def test_reject_dst_exists(self):
        p = self._mk()
        out = self._mk("out.db", n=3)
        with self.assertRaises(ValueError):
            recover_database(str(p), str(out))
        self.assertEqual(_count(out, "live_samples"), 3, "已有 dst 不得被覆盖")

    def test_reject_dst_wal_or_shm_sidecar(self):
        p = self._mk()
        for side in ("-wal", "-shm"):
            base = self.tmp / f"out{side}.db"
            sc = Path(str(base) + side)
            sc.write_bytes(b"x")
            try:
                with self.assertRaises(ValueError):
                    recover_database(str(p), str(base))
                self.assertTrue(sc.exists(), f"dst{side} 不得被删除")
                self.assertFalse(base.exists(), "主文件本就不存在")
            finally:
                sc.unlink()

    # ---- 运行中数据库：WAL 数据可见 + src/-wal 字节不变 ----

    def test_running_db_wal_untouched(self):
        """写者持有未 checkpoint WAL：恢复必须看见 WAL 中数据（单快照），
        且 src 与 -wal 字节前后一致（只读 URI + 单事务，不得回写）。"""
        p = self.tmp / "live.db"
        db = Database(p)
        conn = db._connect()
        conn.execute(
            f"INSERT INTO live_samples({LIVE_COLS}) VALUES(?,?,?,?,?,?,?)",
            (1_700_000_100, 1.0, 2.0, 10, 20, 1, 1))
        conn.commit()  # 不 checkpoint、不 close——写者持有 WAL
        wal = Path(str(p) + "-wal")
        self.assertTrue(wal.exists() and wal.stat().st_size > 0, "WAL 应非空")
        h_db, h_wal = _sha(p), _sha(wal)
        out = self.tmp / "out.db"
        try:
            stats = recover_database(str(p), str(out))
            self.assertEqual(_count(out, "live_samples"), 1,
                             "WAL 中未 checkpoint 的行必须可见（不得忽略 WAL）")
            self.assertEqual(stats["status"], "ok")
            self.assertEqual(_sha(p), h_db, "src 主文件字节必须不变")
            self.assertEqual(_sha(wal), h_wal, "src -wal 字节必须不变")
        finally:
            conn.close()
            db.close()

    def test_no_tmp_leftovers_on_success(self):
        p = self._mk()
        out = self.tmp / "out.db"
        recover_database(str(p), str(out))
        self.assertEqual(list(self.tmp.glob("out.db*")), [out],
                         "成功路径不得残留临时文件")

    def test_midway_abort_cleanup(self):
        """异常中途退出：dst 不创建、无临时文件残留、src 完好。"""
        p = self._mk()
        out = self.tmp / "out.db"
        real_connect = sqlite3.connect
        calls = {"n": 0}

        class FlakyConn:
            """连接代理：第 N 个 COMMIT 抛注入失败。sqlite3.Connection
            不允许属性赋值（execute 只读），只能代理。"""
            def __init__(self, c, fail_after):
                object.__setattr__(self, "_c", c)
                object.__setattr__(self, "_commits", 0)
                object.__setattr__(self, "_fail_after", fail_after)

            def execute(self, sql, *a, **k):
                r = self._c.execute(sql, *a, **k)
                if str(sql).strip().upper() == "COMMIT":
                    object.__setattr__(self, "_commits", self._commits + 1)
                    if self._commits == self._fail_after:
                        raise sqlite3.DatabaseError("injected midway failure")
                return r

            def __getattr__(self, name):
                return getattr(self._c, name)

            def __setattr__(self, name, value):
                if name.startswith("_"):
                    object.__setattr__(self, name, value)
                else:
                    setattr(self._c, name, value)

        def flaky_connect(*a, **k):
            calls["n"] += 1
            c = real_connect(*a, **k)
            if calls["n"] == 2:  # 第 2 次连接 = dst 临时文件
                return FlakyConn(c, 2)
            return c

        with mock.patch("sqlite3.connect", flaky_connect):
            with self.assertRaises(sqlite3.DatabaseError):
                recover_database(str(p), str(out))
        self.assertFalse(out.exists(), "中途失败不得创建 dst")
        self.assertEqual(list(self.tmp.glob("out.db*")), [],
                         "中途失败不得残留临时文件")
        self.assertEqual(_count(p, "live_samples"), 10)


class TestRecoverClassification(unittest.TestCase):
    """RC 一节：四态分类 ok/partial/failed/unknown_loss + 恢复后双 check
    + schema/索引/记录/关联核对 + gpu_daily 型「不可确定记录」显式标记。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_status_ok_healthy_with_checks(self):
        p = self.tmp / "h.db"
        _build(p, n_live=40)
        out = self.tmp / "h_out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "ok")
        checks = stats["checks"]
        self.assertTrue(all(r == "ok" for r in checks["integrity"]))
        self.assertEqual(checks["foreign_key"], [])
        self.assertEqual(checks["schema_missing"], [])
        self.assertEqual(checks["index_missing"], [])
        self.assertEqual(checks["count_mismatch"], [])
        self.assertEqual(stats["index_failures"], [])
        # 配置档案 ↔ 请求关联：孤儿 profile_id 必须为 0（若两表存在）
        if "orphan_profile_requests" in checks:
            self.assertEqual(checks["orphan_profile_requests"], 0)

    def test_status_partial_corrupted_table(self):
        p = self.tmp / "c.db"
        _build(p, n_live=50)
        _corrupt_page(p, _rootpage(p, "live_samples"))
        out = self.tmp / "c_out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "partial")
        rec = stats["tables"]["live_samples"]
        self.assertIn(rec["mode"], ("salvage", "probe"))
        self.assertEqual(rec["recovered"] + rec["skipped"], 50)
        self.assertTrue(_integrity_ok(out))

    def test_status_failed_schema_unreadable(self):
        p = self.tmp / "s.db"
        _build(p, n_live=10)
        _corrupt_page_tail(p, 1)  # 保留 100 字节头，毁 sqlite_master 根
        out = self.tmp / "s_out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "failed")
        self.assertTrue(stats.get("error"))
        self.assertFalse(out.exists(), "failed 不得创建 dst")

    def test_status_unknown_loss_probe_root(self):
        """无索引表根页损坏：scan/索引/点查全灭 → probe 模式 →
        「无法确定的丢失」显式标记（不得静默当作成功）。"""
        p = self.tmp / "p.db"
        _build_plain(p, 10, indexed=False)
        _corrupt_page(p, _rootpage_of(p, "t"))
        out = self.tmp / "p_out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["tables"]["t"]["mode"], "probe")
        self.assertEqual(stats["status"], "unknown_loss")
        self.assertIn("t", stats["unknown"])

    def test_status_unknown_loss_probe_leaf(self):
        """无索引表叶子页损坏：多数行可点查恢复，坏叶行跳过——
        probe 完整性超过探测帽不可知 → unknown_loss（部分恢复+未知损失并存）。"""
        p = self.tmp / "pl.db"
        _build_plain(p, 2000, indexed=False)
        root = _rootpage_of(p, "t")
        # 新建库页分配连续：root 的后两页必为叶页（2000 行 ≈ 13+ 叶页）
        _corrupt_page(p, root + 1)
        _corrupt_page(p, root + 2)
        with sqlite3.connect(p) as c:
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("SELECT * FROM t").fetchall()
        out = self.tmp / "pl_out.db"
        stats = recover_database(str(p), str(out))
        rec = stats["tables"]["t"]
        self.assertEqual(rec["mode"], "probe")
        self.assertGreater(rec["recovered"], 0, "好叶页的行必须恢复")
        self.assertEqual(rec["recovered"] + rec["skipped"], 2000)
        self.assertEqual(stats["status"], "unknown_loss")

    def test_gpu_daily_real_specimen(self):
        """真实损坏标本（seed160_offline.db 隔离副本）：gpu_daily
        「源 COUNT=5 vs 恢复 6 行」必须有显式标记，且 src+wal 字节不变。"""
        spec = Path("_live_test/seed160_offline.db")
        if not spec.exists():
            self.skipTest("真实损坏标本不在（_live_test/seed160_offline.db）")
        base = self.tmp / "spec.db"
        shutil.copy2(spec, base)
        for side in ("-wal", "-shm"):
            sc = Path(str(spec) + side)
            if sc.exists():
                shutil.copy2(sc, Path(str(base) + side))
        h_db, h_wal = _sha(base), _sha(base.with_name(base.name + "-wal"))
        out = self.tmp / "spec_out.db"
        stats = recover_database(str(base), str(out))
        self.assertIn(stats["status"], ("partial", "unknown_loss", "ok"))
        rec = stats["tables"].get("gpu_daily")
        if rec is not None:
            marked = (rec.get("extra_rows", 0) != 0
                      or rec.get("src_count") == "unreadable"
                      or rec.get("missing_rows", 0) != 0
                      or rec.get("mode") == "scan_rowwise")
            self.assertTrue(marked,
                            f"gpu_daily 计数差异必须显式标记：{rec}")
        self.assertTrue(_integrity_ok(out))
        self.assertEqual(_sha(base), h_db, "恢复不得修改 src 主文件")
        self.assertEqual(_sha(base.with_name(base.name + "-wal")), h_wal,
                         "恢复不得修改 src WAL")


if __name__ == "__main__":
    unittest.main()