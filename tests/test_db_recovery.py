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
from db import DB_HEALTH_INCOMPATIBLE, Database, recover_database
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


class TestRecoverMetadata(unittest.TestCase):
    """1.6.0 验收轮①：schema 版本/计数器/临时文件独占/不覆盖提交/注入测试。

    全部使用隔离临时库（不触碰真实用户库与运行中服务）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _mk(self, n_live: int = 10) -> Path:
        p = self.tmp / "src.db"
        _build(p, n_live=n_live)
        return p

    # ---- schema 版本保留 ----

    def test_user_version_preserved_no_remigration(self):
        """当前版本库（v14）恢复后版本不变；Database 重开不重跑迁移
        （monitor_events 种子不翻倍——旧版复现：9 条变 18 条）。"""
        p = self._mk()
        c = sqlite3.connect(p)
        c.execute("INSERT INTO monitor_events(timestamp, event_type, severity,"
                  " source, details_json)"
                  " VALUES(1700000000, 'marker_evt', 'info', 'test', '{}')")
        c.commit()
        c.close()
        before = _count(p, "monitor_events")
        out = self.tmp / "out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "ok")
        self.assertEqual(stats.get("user_version"), 16)
        c = sqlite3.connect(out)
        try:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 16)
        finally:
            c.close()
        db = Database(out)
        try:
            self.assertEqual(db.get_schema_version(), 16)
        finally:
            db.close()
        self.assertEqual(_count(out, "monitor_events"), before,
                         "迁移重跑会翻倍种子（旧版复现：9→18）")

    def test_higher_version_triggers_downgrade_protection(self):
        """user_version=17（>CURRENT=16）的库恢复后仍触发只读 incompatible
        保护——不能降为 0 再自动迁移。"""
        p = self._mk()
        c = sqlite3.connect(p)
        c.execute("PRAGMA user_version = 17")
        c.commit()
        c.close()
        out = self.tmp / "out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats.get("user_version"), 17)
        db = Database(out)
        try:
            self.assertEqual(db.get_schema_version(), 17)
            self.assertEqual(db._health, DB_HEALTH_INCOMPATIBLE)
            with self.assertRaises(sqlite3.OperationalError):
                db._connect().execute(
                    "INSERT INTO monitor_events(timestamp, event_type,"
                    " severity, source, details_json)"
                    " VALUES(1, 'x', 'info', 't', '{}')")
        finally:
            db.close()

    # ---- AUTOINCREMENT 计数器 / 历史 ID / 档案关联 ----

    def test_sqlite_sequence_gap_not_reused(self):
        """删除尾部行的 ID 间隙恢复后不被回用：sequence 显式保留 src 值。"""
        p = self._mk(n_live=10)
        c = sqlite3.connect(p)
        c.execute(f"INSERT INTO live_samples({LIVE_COLS})"
                  " VALUES(?,?,?,?,?,?,?)",
                  (1700000100, 1.0, 2.0, 10, 20, 1, 1))       # id=11
        c.commit()
        seq0 = c.execute("SELECT seq FROM main.sqlite_sequence"
                         " WHERE name='live_samples'").fetchone()[0]
        self.assertEqual(seq0, 11)
        c.execute("DELETE FROM live_samples WHERE timestamp=1700000100")
        c.commit()   # 删 id=11：max rowid 回到 10，seq 仍 11（间隙）
        seq = c.execute("SELECT seq FROM main.sqlite_sequence"
                        " WHERE name='live_samples'").fetchone()[0]
        c.close()
        self.assertEqual(seq, 11)
        out = self.tmp / "out.db"
        recover_database(str(p), str(out))
        db = Database(out)
        conn = db._connect()
        dst_seq = conn.execute("SELECT seq FROM main.sqlite_sequence"
                               " WHERE name='live_samples'").fetchone()[0]
        self.assertEqual(dst_seq, 11, "sequence 必须显式保留 src 值（间隙 ID 不回用）")
        conn.execute(f"INSERT INTO live_samples({LIVE_COLS})"
                     " VALUES(?,?,?,?,?,?,?)",
                     (1700000200, 1.0, 2.0, 10, 20, 1, 1))
        conn.commit()
        new_id = conn.execute("SELECT MAX(id) FROM live_samples").fetchone()[0]
        self.assertEqual(new_id, 12, "新 ID 续在计数器后，不落回间隙 ID 11")
        db.close()

    def test_profile_association_and_cumulative_intact(self):
        """档案↔请求关联 + 累计数据（daily_usage）恢复后 ID 原样、无孤儿。"""
        p = self._mk()
        c = sqlite3.connect(p)
        c.execute("INSERT INTO perf_config_profiles(id, server_id, engine_kind,"
                  " fingerprint, config_json, first_seen, last_seen)"
                  " VALUES(7, 'srv', 'strata', 'fp-x', '{}', 1.0, 2.0)")
        c.execute("INSERT INTO perf_requests(id, server_id, instance_id,"
                  " request_id, profile_id, start_ts, output_tokens)"
                  " VALUES(42, 'srv', 'inst', 'req-1', 7, 1.5, 100)")
        c.execute("INSERT INTO daily_usage(date, prompt_tokens, cached_tokens,"
                  " output_tokens)"
                  " VALUES('2026-12-01', 10, 5, 3)")
        c.commit()
        c.close()
        out = self.tmp / "out.db"
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "ok")
        self.assertEqual(stats["checks"].get("orphan_profile_requests", 0), 0)
        db = Database(out)
        conn = db._connect()
        self.assertEqual(conn.execute(
            "SELECT profile_id FROM perf_requests WHERE id=42").fetchone()[0], 7)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM perf_config_profiles WHERE id=7").fetchone()[0], 1)
        self.assertEqual(conn.execute(
            "SELECT prompt_tokens FROM daily_usage WHERE date='2026-12-01'"
        ).fetchone()[0], 10)
        db.close()

    # ---- 临时文件独占 / 不覆盖提交 ----

    def test_preexisting_tmp_file_never_touched(self):
        """预存旧命名同名文件（dst.recover-tmp<PID>）：成功/失败路径都绝不
        覆盖、绝不误删——清理只删本次操作实际创建的文件。"""
        p = self._mk()
        out = self.tmp / "out.db"
        stale = self.tmp / f"out.db.recover-tmp{os.getpid()}"
        stale.write_bytes(b"STALE-PREEXISTING")
        stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "ok")
        self.assertTrue(stale.exists(), "预存同名文件不得被清理删除")
        self.assertEqual(stale.read_bytes(), b"STALE-PREEXISTING")
        self.assertEqual(sorted(x.name for x in self.tmp.glob("out.db*")),
                         sorted(["out.db", stale.name]))
        # 失败路径：清理只删本次创建的
        p2 = self.tmp / "src2.db"
        _build(p2, n_live=5)
        out2 = self.tmp / "out2.db"
        stale2 = self.tmp / f"out2.db.recover-tmp{os.getpid()}"
        stale2.write_bytes(b"STALE2")
        real_connect = sqlite3.connect
        calls = {"n": 0}

        class FailConn:
            def __init__(self, c):
                object.__setattr__(self, "_c", c)
                object.__setattr__(self, "_commits", 0)

            def execute(self, sql, *a, **k):
                r = self._c.execute(sql, *a, **k)
                if str(sql).strip().upper() == "COMMIT":
                    object.__setattr__(self, "_commits", self._commits + 1)
                    if self._commits == 1:
                        raise sqlite3.DatabaseError("injected")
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
            if calls["n"] == 2:   # 第 2 次连接 = dst 临时文件
                return FailConn(c)
            return c

        with mock.patch("sqlite3.connect", flaky_connect):
            with self.assertRaises(sqlite3.DatabaseError):
                recover_database(str(p2), str(out2))
        self.assertFalse(out2.exists())
        self.assertTrue(stale2.exists(), "失败清理不得删预存同名文件")
        self.assertEqual(stale2.read_bytes(), b"STALE2")

    def test_concurrent_dst_creation_refuses_overwrite(self):
        """恢复期间他进程新建 dst → ValueError 拒绝覆盖；dst 保持入侵者内容。"""
        p = self._mk()
        out = self.tmp / "out.db"
        real_connect = sqlite3.connect

        class InterloperConn:
            def __init__(self, c):
                object.__setattr__(self, "_c", c)
                object.__setattr__(self, "_commits", 0)

            def execute(self, sql, *a, **k):
                r = self._c.execute(sql, *a, **k)
                if str(sql).strip().upper() == "COMMIT":
                    object.__setattr__(self, "_commits", self._commits + 1)
                    if self._commits == 2 and not out.exists():
                        ic = real_connect(str(out))
                        ic.execute("CREATE TABLE interloper_marker(x INTEGER)")
                        ic.execute("INSERT INTO interloper_marker VALUES(1)")
                        ic.commit()
                        ic.close()
                return r

            def __getattr__(self, name):
                return getattr(self._c, name)

            def __setattr__(self, name, value):
                if name.startswith("_"):
                    object.__setattr__(self, name, value)
                else:
                    setattr(self._c, name, value)

        def interloper_connect(*a, **k):
            return InterloperConn(real_connect(*a, **k))

        with mock.patch("sqlite3.connect", interloper_connect):
            with self.assertRaises(ValueError):
                recover_database(str(p), str(out))
        c = sqlite3.connect(out)
        try:
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM interloper_marker").fetchone()[0], 1,
                "dst 必须保持并发创建版本（不被本次恢复覆盖）")
        finally:
            c.close()
        self.assertEqual([x.name for x in self.tmp.glob("out.db*")], ["out.db"],
                         "本次操作的临时文件应已清理")

    def test_two_thread_race_exactly_one_wins(self):
        """双线程同时恢复同一 src→dst：恰一个 ok、另一个 ValueError；dst 完好。"""
        import threading
        p = self._mk()
        out = self.tmp / "out.db"
        results = []
        lock = threading.Lock()

        def run():
            try:
                st = recover_database(str(p), str(out))["status"]
            except ValueError:
                st = "valueerror"
            with lock:
                results.append(st)

        ts = [threading.Thread(target=run) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        self.assertEqual(len(results), 2, "两线程都应完成")
        self.assertEqual(results.count("ok"), 1, f"恰一个必须成功：{results}")
        self.assertTrue(all(r in ("ok", "valueerror") for r in results),
                        f"意外结果：{results}")
        self.assertEqual(_count(out, "live_samples"), 10)

    # ---- 注入：磁盘满 / 只读源 ----

    def _full_connect(self):
        """连接代理：所有 INSERT 抛磁盘满（同 test_midway_abort_cleanup 模式）。"""
        real_connect = sqlite3.connect

        class FullConn:
            def __init__(self, c):
                object.__setattr__(self, "_c", c)

            def _maybe_fail(self, sql):
                if str(sql).lstrip().upper().startswith("INSERT"):
                    raise sqlite3.OperationalError("database or disk is full")

            def execute(self, sql, *a, **k):
                self._maybe_fail(sql)
                return self._c.execute(sql, *a, **k)

            def executemany(self, sql, rows):
                self._maybe_fail(sql)
                return self._c.executemany(sql, rows)

            def __getattr__(self, name):
                return getattr(self._c, name)

            def __setattr__(self, name, value):
                if name.startswith("_"):
                    object.__setattr__(self, name, value)
                else:
                    setattr(self._c, name, value)

        def full_connect(*a, **k):
            return FullConn(real_connect(*a, **k))

        return full_connect

    def test_disk_full_injection(self):
        """磁盘满（INSERT 全抛）：回退逐行全跳过、status=partial、结构完好、
        user_version 不受影响、sequence 同步失败非致命且显式记录。"""
        p = self._mk()
        out = self.tmp / "out.db"
        with mock.patch("sqlite3.connect", self._full_connect()):
            stats = recover_database(str(p), str(out))
        self.assertEqual(stats["status"], "partial")
        self.assertTrue(out.exists())
        self.assertEqual(_count(out, "live_samples"), 0)
        rec = stats["tables"]["live_samples"]
        self.assertEqual(rec["mode"], "scan_rowwise")
        self.assertEqual(rec["skipped"], 10)
        self.assertEqual(rec["missing_rows"], 10)
        self.assertEqual(stats.get("user_version"), 16, "PRAGMA 不受磁盘满影响")
        self.assertIn("sequence_failures", stats,
                      "sequence 同步失败必须显式记录（非致命）")

    def test_source_readonly_ok(self):
        """源库文件只读（0o444）：恢复照常成功（mode=ro 绝不回写）。"""
        p = self._mk()
        os.chmod(p, 0o444)
        try:
            out = self.tmp / "out.db"
            stats = recover_database(str(p), str(out))
            self.assertEqual(stats["status"], "ok")
            self.assertEqual(_count(out, "live_samples"), 10)
        finally:
            os.chmod(p, 0o666)


if __name__ == "__main__":
    unittest.main()
