"""
Phase 9 测试：SQLite schema migration 机制（PRAGMA user_version）。

覆盖：
1. 全新空库 -> v2：全部表存在（含 gpu_samples / gpu_daily）+ 新列
2. Phase 8 legacy 库（user_version=0 + v1 表 + 历史数据）-> 打开后 v2，
   旧数据原样保留（state / daily_usage / live_samples 行数与值不变）
3. 已 v2 的库再次打开：no-op（版本不变、数据不变）
4. 中断的 migration：首个迁移函数抛错 -> 整体回滚、版本保持 1、
   旧数据完好；重新打开后重试成功 -> v2（幂等）
5. migration 不使用 DROP/DELETE：legacy 数据行内容逐值比对
6. get_schema_version 正确

项目使用标准库 unittest。运行：
    python -m unittest discover -s tests
"""

import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import db as db_module
from db import (
    CURRENT_SCHEMA_VERSION,
    Database,
    _SCHEMA_V1,
)

LEGACY_DAILY_ROW = (
    "2026-09-15", 100, 20, 30, 5, 3, 1.0, 2.0,
)


def _make_legacy_db(path: Path) -> None:
    """模拟一个 Phase 8 时代的库：v1 schema + 历史数据 + user_version=0。"""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_V1)
    conn.execute("PRAGMA user_version = 0")
    conn.execute("INSERT INTO state VALUES('llamacpp:prompt_tokens_total', 12345.0)")
    conn.execute("INSERT INTO state VALUES('llamacpp:tokens_predicted_total', 678.0)")
    conn.execute(
        "INSERT INTO daily_usage VALUES(?,?,?,?,?,?,?,?)", LEGACY_DAILY_ROW
    )
    conn.execute(
        "INSERT INTO live_samples(timestamp, prompt_delta, output_delta, decode_tps) "
        "VALUES(1700000000, 7, 3, 2.5)"
    )
    conn.execute(
        "INSERT INTO mtp_position_daily VALUES('2026-09-15', '0', 42)"
    )
    conn.commit()
    conn.close()


class FreshDatabaseTests(unittest.TestCase):
    def test_fresh_db_is_current_with_all_tables(self):
        with tempfile.TemporaryDirectory() as td:
            d = Database(Path(td) / "fresh.db", wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)
                self.assertEqual(d.get_schema_version(), 16)  # v1.7.0 ③：v16（迟到结算残留补修迁移）
                tables = {
                    r[0]
                    for r in d._connect().execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                for expected in (
                    "state", "daily_usage", "live_samples", "mtp_position_daily",
                    "gpu_samples", "gpu_daily",
                    # v3 可靠性 / 数据质量表
                    "monitor_events", "data_gaps", "backup_history",
                    # v4 runtime metadata 表
                    "app_state",
                    # v5（1.1.0）系统遥测表
                    "system_samples", "system_daily",
                    # v7（1.3.0）双推理后端来源级每日统计
                    "daily_usage_by_source",
                    # v8（1.3.2）Strata 延迟 histogram 分桶 + 硬件/PCIe 采样
                    "latency_histogram", "strata_hardware",
                    # v10（1.4.0）性能分析：配置档案 + 请求级历史
                    "perf_config_profiles", "perf_requests",
                    # v11（1.4.2）配置事件时间线
                    "perf_config_events",
                    # v12（§12 复核轮一）Strata 跨轮对账账本
                    "strata_recon_pending",
                    # v13（§12-R2）请求级入账去重表
                    "strata_booked_requests",
                ):
                    self.assertIn(expected, tables)
                # v7 来源表关键列
                src_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(daily_usage_by_source)")}
                for col in ("date", "provider", "server_id", "prompt_tokens",
                            "cached_tokens", "output_tokens", "prompt_seconds",
                            "predicted_seconds"):
                    self.assertIn(col, src_cols)
                # v8（1.3.2）延迟 histogram 分桶表 + 硬件采样表关键列
                histo_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(latency_histogram)")}
                for col in ("timestamp", "server_id", "metric", "model", "le", "delta"):
                    self.assertIn(col, histo_cols)
                hw_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(strata_hardware)")}
                for col in ("timestamp", "server_id", "gpu_util", "gpu_mem_used",
                            "gpu_mem_total", "pcie_rx_mb", "pcie_tx_mb",
                            "cpu", "ram_used", "ram_total"):
                    self.assertIn(col, hw_cols)
                # v10（1.4.0）性能分析表关键列
                perf_cfg_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(perf_config_profiles)")}
                for col in ("server_id", "engine_kind", "fingerprint", "config_json",
                            "model", "engine_version", "first_seen", "last_seen",
                            "name", "note"):
                    self.assertIn(col, perf_cfg_cols)
                perf_req_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(perf_requests)")}
                for col in ("server_id", "instance_id", "request_id", "profile_id",
                            "start_ts", "end_ts", "duration_s", "finish", "gen",
                            "prompt_tokens", "prompt_new", "cached_tokens", "output_tokens",
                            "decode_tok_s", "first_token_s", "queue_s",
                            "drafts_offered", "drafts_accepted", "hit_rate"):
                    self.assertIn(col, perf_req_cols)
                # v11（1.4.2）推理质量列 + 配置事件表关键列
                for col in ("reasoning_recoveries", "reasoning_repeat_coverage"):
                    self.assertIn(col, perf_req_cols)
                perf_evt_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(perf_config_events)")}
                for col in ("server_id", "ts", "fingerprint", "profile_id",
                            "source", "request_count"):
                    self.assertIn(col, perf_evt_cols)
                # v5 系统遥测表关键列
                sys_sample_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(system_samples)")}
                for col in ("timestamp", "cpu_usage_percent", "cpu_frequency_mhz",
                            "cpu_temperature_c", "cpu_package_power_w", "memory_used_bytes",
                            "memory_total_bytes", "memory_usage_percent", "disk_read_bps",
                            "disk_write_bps", "network_rx_bps", "network_tx_bps",
                            "monitored_component_power_w"):
                    self.assertIn(col, sys_sample_cols)
                sys_daily_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(system_daily)")}
                for col in ("date", "cpu_usage_count", "cpu_usage_sum", "cpu_usage_max",
                            "cpu_energy_wh", "monitored_component_energy_wh",
                            "disk_read_bytes", "disk_write_bytes",
                            "network_rx_bytes", "network_tx_bytes"):
                    self.assertIn(col, sys_daily_cols)
                # v5 gpu_samples 高级遥测列
                gpu_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(gpu_samples)")}
                for col in ("memory_controller_percent", "power_limit_w", "pcie_gen_max",
                            "pcie_width_max", "performance_state", "ecc_enabled",
                            "ecc_corrected_volatile", "ecc_corrected_aggregate",
                            "ecc_uncorrected_volatile", "ecc_uncorrected_aggregate"):
                    self.assertIn(col, gpu_cols)
                # v2 新增列
                live_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(live_samples)")}
                self.assertIn("kv_cache_usage_ratio", live_cols)
                self.assertIn("busy_slots", live_cols)
                # v6 新增列（Round 5：窗口加权平均吞吐的秒数 delta）
                self.assertIn("prompt_seconds", live_cols)
                self.assertIn("predicted_seconds", live_cols)
                daily_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(daily_usage)")}
                self.assertIn("draft_sequences", daily_cols)
                # v3 表的关键列
                gap_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(data_gaps)")}
                for col in ("start_timestamp", "end_timestamp", "duration_seconds",
                            "source", "reason", "token_recoverable", "possible_token_loss",
                            "resolved"):
                    self.assertIn(col, gap_cols)
                event_cols = {r[1] for r in d._connect().execute("PRAGMA table_info(monitor_events)")}
                for col in ("timestamp", "event_type", "severity", "source", "details_json"):
                    self.assertIn(col, event_cols)
            finally:
                d.close()


class LegacyMigrationTests(unittest.TestCase):
    def test_legacy_v0_migrates_to_current_data_intact(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "legacy.db"
            _make_legacy_db(p)

            d = Database(p, wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)  # v0 -> 当前
                conn = d._connect()
                # state 原样保留（baseline 不能丢）
                state = {
                    r[0]: r[1]
                    for r in conn.execute("SELECT metric_name, value FROM state")
                }
                self.assertEqual(
                    state,
                    {
                        "llamacpp:prompt_tokens_total": 12345.0,
                        "llamacpp:tokens_predicted_total": 678.0,
                    },
                )
                # daily_usage 逐值保留（旧 8 列 + 新列默认 0）
                row = conn.execute(
                    "SELECT date, prompt_tokens, cached_tokens, output_tokens, "
                    "draft_tokens, accepted_tokens, prompt_seconds, predicted_seconds, "
                    "draft_sequences FROM daily_usage"
                ).fetchone()
                self.assertEqual(tuple(row[:8]), LEGACY_DAILY_ROW)
                self.assertEqual(row[8], 0)
                # live_samples 保留
                live = conn.execute(
                    "SELECT timestamp, prompt_delta, output_delta, decode_tps, "
                    "kv_cache_usage_ratio, busy_slots FROM live_samples"
                ).fetchone()
                self.assertEqual(tuple(live[:4]), (1700000000, 7, 3, 2.5))
                self.assertIsNone(live[4])
                self.assertIsNone(live[5])
                # mtp_position_daily 保留
                pos = conn.execute(
                    "SELECT date, position, accepted_tokens FROM mtp_position_daily"
                ).fetchone()
                self.assertEqual(tuple(pos), ("2026-09-15", "0", 42))
                # GPU 表存在且为空
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM gpu_samples").fetchone()[0], 0
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM gpu_daily").fetchone()[0], 0
                )
            finally:
                d.close()

    def test_open_v2_db_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "legacy.db"
            _make_legacy_db(p)
            d1 = Database(p, wal=False)
            d1.get_schema_version()  # 触发 _connect -> migration（连接是惰性的）
            d1.close()

            before = _snapshot(p)
            d2 = Database(p, wal=False)
            try:
                self.assertEqual(d2.get_schema_version(), CURRENT_SCHEMA_VERSION)
                # no-op：不再插入额外 migration 事件
                # （v2 -> v16：2->3/3->4/…/14->15/15->16 共 14 条；1->2 不记事件）
                self.assertEqual(
                    d2._connect().execute(
                        "SELECT COUNT(*) FROM monitor_events WHERE event_type='migration'"
                    ).fetchone()[0], 14,
                )
                self.assertEqual(_snapshot(p), before)
            finally:
                d2.close()

    def test_interrupted_migration_rolls_back_and_retries(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "legacy.db"
            _make_legacy_db(p)

            def boom(conn):
                raise RuntimeError("simulated crash mid-migration")

            with mock.patch.dict(db_module._MIGRATIONS, {1: boom}):
                d1 = Database(p, wal=False)
                with self.assertRaises(RuntimeError):
                    d1._connect()
                # 第一次连接已关闭前版本应保持 1（v1 已标记、v2 未完成）
                try:
                    d1.close()
                except Exception:
                    pass
            conn = sqlite3.connect(p)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            # GPU 表被回滚（executescript 在失败事务内）
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            self.assertNotIn("gpu_daily", tables)
            # 旧数据完好
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM state").fetchone()[0], 2
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM daily_usage").fetchone()[0], 1
            )
            conn.close()

            # 重新打开：重试成功（v1 -> v2 -> v3 -> v4 -> v5 -> v6）
            d2 = Database(p, wal=False)
            try:
                self.assertEqual(d2.get_schema_version(), CURRENT_SCHEMA_VERSION)
                self.assertEqual(
                    d2._connect().execute("SELECT COUNT(*) FROM state").fetchone()[0], 2
                )
            finally:
                d2.close()


def _snapshot(p: Path) -> dict:
    """
    抓库内容快照（no-op 比对用）。

    只比较 v1 原有列：migration 会新增列（live_samples 等），
    SELECT * 的元组长度在 v1/v2 间本来就会不同。
    """
    conn = sqlite3.connect(p)
    try:
        out = {
            "state": conn.execute(
                "SELECT metric_name, value FROM state ORDER BY 1"
            ).fetchall(),
            "daily": conn.execute(
                "SELECT date, prompt_tokens, cached_tokens, output_tokens, "
                "draft_tokens, accepted_tokens, prompt_seconds, predicted_seconds "
                "FROM daily_usage ORDER BY 1"
            ).fetchall(),
            "live": conn.execute(
                "SELECT id, timestamp, prompt_delta, cached_delta, output_delta, "
                "prompt_tps, decode_tps, requests_processing, requests_deferred, "
                "context_max, mtp_accept_rate FROM live_samples ORDER BY 1"
            ).fetchall(),
            "mtp": conn.execute(
                "SELECT date, position, accepted_tokens FROM mtp_position_daily ORDER BY 1, 2"
            ).fetchall(),
        }
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "gpu_samples" in tables:
            out["gpu_samples_n"] = conn.execute("SELECT COUNT(*) FROM gpu_samples").fetchone()[0]
        if "gpu_daily" in tables:
            out["gpu_daily_n"] = conn.execute("SELECT COUNT(*) FROM gpu_daily").fetchone()[0]
        return out
    finally:
        conn.close()


def _make_v2_db(path: Path) -> None:
    """AUDIT-DB-008 fixture：v2 库（v1 + gpu 表 + v2 新列）带真实数据，user_version=2。"""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_V1)
    conn.execute("ALTER TABLE live_samples ADD COLUMN kv_cache_usage_ratio REAL")
    conn.execute("ALTER TABLE live_samples ADD COLUMN busy_slots INTEGER")
    conn.execute("ALTER TABLE daily_usage ADD COLUMN draft_sequences INTEGER NOT NULL DEFAULT 0")
    conn.executescript(db_module._GPU_TABLES)
    conn.execute("PRAGMA user_version = 2")
    conn.execute("INSERT INTO state VALUES('llamacpp:prompt_tokens_total', 99999.0)")
    conn.execute(
        "INSERT INTO daily_usage(date, prompt_tokens, cached_tokens, output_tokens, "
        "draft_tokens, accepted_tokens, prompt_seconds, predicted_seconds, draft_sequences) "
        "VALUES('2026-08-01', 10, 2, 3, 0, 0, 0.5, 0.2, 0)"
    )
    conn.execute(
        "INSERT INTO gpu_samples(timestamp, gpu_uuid, gpu_index, gpu_name, utilization_percent, "
        "memory_used_mb, temperature_c, power_draw_w) "
        "VALUES(1700000100, 'GPU-TEST-UUID', 0, 'Test GPU', 77.0, 1234.0, 61.0, 210.0)"
    )
    conn.execute(
        "INSERT INTO gpu_daily(date, gpu_uuid, gpu_name, sample_count, "
        "utilization_count, utilization_sum, utilization_max, energy_wh) "
        "VALUES('2026-08-01', 'GPU-TEST-UUID', 'Test GPU', 5, 5, 385.0, 77.0, 0.5)"
    )
    conn.commit()
    conn.close()


def _make_v3_db(path: Path) -> None:
    """AUDIT-DB-008 fixture：v3 库（v2 + 可靠性表）带真实数据，user_version=3。"""
    _make_v2_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(db_module._SCHEMA_V3)
    conn.execute("PRAGMA user_version = 3")
    conn.execute(
        "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
        "VALUES(1700000000, 'counter_reset', 'warning', 'collector', '{}')"
    )
    conn.execute(
        "INSERT INTO data_gaps(start_timestamp, end_timestamp, duration_seconds, "
        "source, reason, token_recoverable, possible_token_loss, resolved) "
        "VALUES(1700000000, 1700000060, 60.0, 'llama', 'server_offline', 1, 0, 1)"
    )
    conn.execute(
        "INSERT INTO backup_history(timestamp, type, path, size, verified, success) "
        "VALUES(1700000000, 'automatic', 'auto_monitor_x.db', 123, 1, 1)"
    )
    conn.commit()
    conn.close()


class V2V3MigrationFixtureTests(unittest.TestCase):
    """AUDIT-DB-008：迁移矩阵原只有 fresh + legacy v0 fixture；
    v2->v3 / v3->v4 的数据保留之前只由代码审查证明。本测试补上带真实数据的
    逐级迁移回归网（未来在这两步加数据转换逻辑时立即有测试保护）。"""

    def test_v2_db_with_data_migrates_to_v4_intact(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v2.db"
            _make_v2_db(p)
            d = Database(p, wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)
                conn = d._connect()
                # v1 数据原样保留
                self.assertEqual(
                    conn.execute(
                        "SELECT value FROM state WHERE metric_name='llamacpp:prompt_tokens_total'"
                    ).fetchone()[0], 99999.0)
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT prompt_tokens, cached_tokens, draft_sequences "
                        "FROM daily_usage WHERE date='2026-08-01'").fetchone()),
                    (10, 2, 0))
                # v2 数据原样保留
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT utilization_percent, memory_used_mb, power_draw_w "
                        "FROM gpu_samples WHERE gpu_uuid='GPU-TEST-UUID'").fetchone()),
                    (77.0, 1234.0, 210.0))
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT sample_count, utilization_max, energy_wh "
                        "FROM gpu_daily WHERE gpu_uuid='GPU-TEST-UUID'").fetchone()),
                    (5, 77.0, 0.5))
                # v3/v4 结构就位
                self.assertIsNotNone(conn.execute(
                    "SELECT name FROM sqlite_master WHERE name='app_state'").fetchone())
                self.assertGreaterEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM monitor_events WHERE event_type='migration'"
                    ).fetchone()[0], 2)
            finally:
                d.close()
            # 重开 = no-op（版本不变、无新 migration 事件）
            d2 = Database(p, wal=False)
            try:
                self.assertEqual(d2.get_schema_version(), CURRENT_SCHEMA_VERSION)
            finally:
                d2.close()

    def test_v3_db_with_data_migrates_to_v4_intact(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v3.db"
            _make_v3_db(p)
            d = Database(p, wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)
                conn = d._connect()
                # v3 数据原样保留
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT timestamp, event_type, severity FROM monitor_events"
                    ).fetchone()),
                    (1700000000, "counter_reset", "warning"))
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT duration_seconds, reason, resolved FROM data_gaps"
                    ).fetchone()),
                    (60.0, "server_offline", 1))
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT type, size, verified FROM backup_history"
                    ).fetchone()),
                    ("automatic", 123, 1))
                # v2 数据也还在（v3 库由 v2 升级而来）
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM gpu_samples").fetchone()[0], 1)
            finally:
                d.close()


class V7V8MigrationFixtureTests(unittest.TestCase):
    """1.3.2：v7 旧库（带旧数据）-> v8（latency_histogram + strata_hardware），
    旧数据原样保留（非破坏性迁移），新表可写可读。"""

    def _make_v7_db(self, path: Path) -> None:
        """v1 schema + _MIGRATIONS[1..6] -> user_version=7（带旧数据）。
        _MIGRATIONS 的键是"迁移前版本"：1->2 ... 6->7。"""
        conn = sqlite3.connect(path)
        conn.executescript(_SCHEMA_V1)
        for v in range(1, 7):  # 应用 1..6 -> user_version=7
            db_module._MIGRATIONS[v](conn)
            conn.execute(f"PRAGMA user_version = {v + 1}")
        conn.execute(
            "INSERT INTO daily_usage(date, prompt_tokens, cached_tokens, "
            "output_tokens) VALUES('2026-10-15', 100, 20, 50)"
        )
        conn.execute(
            "INSERT INTO state(metric_name, value) "
            "VALUES('llamacpp:prompt_tokens_total', 1234.0)"
        )
        conn.execute(
            "INSERT INTO live_samples(timestamp, prompt_delta, output_delta, decode_tps) "
            "VALUES(1700000000, 7, 3, 2.5)"
        )
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
        conn.close()

    def test_v7_db_with_data_migrates_to_v8_intact(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v7.db"
            self._make_v7_db(p)
            d = Database(p, wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)
                conn = d._connect()
                # v1/v7 旧数据原样保留
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT prompt_tokens, cached_tokens, output_tokens "
                        "FROM daily_usage WHERE date='2026-10-15'"
                    ).fetchone()),
                    (100, 20, 50),
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT value FROM state "
                        "WHERE metric_name='llamacpp:prompt_tokens_total'"
                    ).fetchone()[0],
                    1234.0,
                )
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT prompt_delta, output_delta, decode_tps "
                        "FROM live_samples WHERE timestamp=1700000000"
                    ).fetchone()),
                    (7, 3, 2.5),
                )
                # v8 新表就位
                tables = {
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("latency_histogram", tables)
                self.assertIn("strata_hardware", tables)
            finally:
                d.close()
            # 新表可写可读
            d2 = Database(p, wal=False)
            try:
                d2.record_latency_histogram("srv:1", "ttft", "m", {"0.1": 1.0},
                                            now=1000.0)
                self.assertEqual(
                    d2.get_latency_histogram("ttft", 0, 9999), {"0.1": 1.0})
            finally:
                d2.close()


class V8V9GapDedupMigrationTests(unittest.TestCase):
    """1.3.7 S6：v8 旧库 data_gaps 完全重复行 -> v9 去重；
    不同来源 / 不同窗口的记录原样保留（非破坏性，只删完全重复）。"""

    def _insert(self, conn, start, end, source, reason):
        conn.execute(
            "INSERT INTO data_gaps(start_timestamp, end_timestamp, duration_seconds, "
            "source, reason, token_recoverable, possible_token_loss) "
            "VALUES(?, ?, ?, ?, ?, 1, 0)",
            (start, end, end - start, source, reason),
        )

    def test_exact_duplicates_removed_others_kept(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v8.db"
            conn = sqlite3.connect(p)
            conn.executescript(_SCHEMA_V1)
            for v in range(1, 8):  # 应用 1..7 -> user_version=8
                db_module._MIGRATIONS[v](conn)
                conn.execute(f"PRAGMA user_version = {v + 1}")
            self._insert(conn, 100, 106, "gpu", "system_pause_or_sleep")
            self._insert(conn, 100, 106, "gpu", "system_pause_or_sleep")  # 完全重复
            self._insert(conn, 100, 106, "strata", "sleep_gap")           # 不同来源
            self._insert(conn, 200, 210, "gpu", "unknown")                # 不同窗口
            conn.commit()
            conn.close()
            d = Database(p, wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)
                rows = [tuple(r) for r in d._connect().execute(
                    "SELECT source, start_timestamp, end_timestamp, reason "
                    "FROM data_gaps ORDER BY id").fetchall()]
                self.assertEqual(len(rows), 3)
                self.assertEqual(rows[0], ("gpu", 100, 106, "system_pause_or_sleep"))
                self.assertEqual(rows[1], ("strata", 100, 106, "sleep_gap"))
                self.assertEqual(rows[2], ("gpu", 200, 210, "unknown"))
            finally:
                d.close()


class V10V11MigrationFixtureTests(unittest.TestCase):
    """1.4.2：v10 旧库（带性能数据）-> v11（perf_config_events + 推理质量列），
    旧行原样保留（非破坏性迁移），新列默认 NULL、新表可写可读。"""

    def _make_v10_db(self, path: Path) -> None:
        """v1 schema + _MIGRATIONS[1..9] -> user_version=10（带旧数据）。"""
        conn = sqlite3.connect(path)
        conn.executescript(_SCHEMA_V1)
        for v in range(1, 10):  # 应用 1..9 -> user_version=10
            db_module._MIGRATIONS[v](conn)
            conn.execute(f"PRAGMA user_version = {v + 1}")
        conn.execute(
            "INSERT INTO perf_config_profiles(server_id, engine_kind, fingerprint, "
            "config_json, model, engine_version, first_seen, last_seen) "
            "VALUES('s1', 'strata', 'fp_a', '{\"kv\": \"q8_0\"}', 'm.gguf', "
            "'1.4.1', 1700000000, 1700000000)"
        )
        conn.execute(
            "INSERT INTO perf_requests(server_id, instance_id, request_id, "
            "profile_id, start_ts, end_ts, duration_s, finish, decode_tok_s) "
            "VALUES('s1', 'i1', 'r1', 1, 1700000000, 1700000001, 1.0, "
            "'stop', 100.0)"
        )
        conn.execute(
            "INSERT INTO daily_usage(date, prompt_tokens, cached_tokens, "
            "output_tokens) VALUES('2026-12-01', 100, 20, 50)"
        )
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
        conn.close()

    def test_v10_db_with_data_migrates_to_v11_intact(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v10.db"
            self._make_v10_db(p)
            d = Database(p, wal=False)
            try:
                self.assertEqual(d.get_schema_version(), CURRENT_SCHEMA_VERSION)
                conn = d._connect()
                # v10 旧数据原样保留
                self.assertEqual(
                    tuple(conn.execute(
                        "SELECT prompt_tokens, cached_tokens, output_tokens "
                        "FROM daily_usage WHERE date='2026-12-01'"
                    ).fetchone()),
                    (100, 20, 50),
                )
                row = conn.execute(
                    "SELECT request_id, decode_tok_s, reasoning_recoveries, "
                    "reasoning_repeat_coverage FROM perf_requests "
                    "WHERE request_id='r1'").fetchone()
                self.assertEqual(row[0], "r1")
                self.assertEqual(row[1], 100.0)
                # 新列默认 NULL（不伪造 0）
                self.assertIsNone(row[2])
                self.assertIsNone(row[3])
                # v11 新表就位且为空
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM perf_config_events")
                    .fetchone()[0], 0)
            finally:
                d.close()
            # 新表可写可读；新列可回填
            d2 = Database(p, wal=False)
            try:
                d2.record_perf_config_event(
                    "s1", 1700000100.0, "fp_b", profile_id=2,
                    source="poll", request_count=3)
                events = d2.get_perf_config_events("s1")
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["fingerprint"], "fp_b")
                self.assertEqual(events[0]["source"], "poll")
                self.assertEqual(events[0]["request_count"], 3)
            finally:
                d2.close()


class V15ToV16SettleRepairTests(unittest.TestCase):
    """v1.7.0 ③：v15→v16 迟到结算残留补修（epoch 校验 + 归属证据 + 逐三元组）。

    8 个 (provider, server_id, epoch, 金额) 残留组合：
    - S1/S2 唯一签名 → v15 已正确恢复（2 个）；
    - S3/S4 同源多 epoch 同/异金额、S5 跨 epoch 同金额诱饵正桶、
      S6 孤儿贷方 → v15 整源标异常、6 个组合一处不修；
    - v16 按 created_at 同轮证据归属贷方→负桶、正/负桶 epoch 段一致校验：
      S3/S4/S5 共 5 个组合全部补修，S6 证据不足仍标记（value=1）。
    """

    E1, E2 = "1000.0", "2000.0"

    def _ts(self, *dt) -> float:
        return datetime(*dt).timestamp()

    def _build_v14_fixture(self, path: Path) -> None:
        """v14 库 + 8 组合残留（S1/S2 唯一签名可被 v15 修复；S3–S6 漏修）。"""
        d = Database(path, wal=False)
        d._connect()   # 构造函数不建表——显式触发 schema + 迁移（CURRENT）
        d.close()      # 全新库：表就位，下面降级回 14
        conn = sqlite3.connect(path)
        _daily = [
            # S1（v15 修复：跨日移回 PROMPT 采集日）
            ("2024-02-01", 4096, 3072, 512), ("2024-02-02", -3072, 0, 0),
            # S2（v15 修复：同日，仅清残留）
            ("2024-02-03", 3072, 0, 0),
            # S3（多 epoch 同金额 3072——v15 漏修）
            ("2024-02-05", 4096, 3072, 512), ("2024-02-06", -3072, 0, 0),
            ("2024-02-07", 4096, 3072, 512), ("2024-02-08", -3072, 0, 0),
            # S4（多 epoch 异金额——v15 漏修）
            ("2024-02-10", 3072, 0, 0), ("2024-02-11", -2048, 0, 0),
            ("2024-02-12", 4096, 0, 0), ("2024-02-13", -4096, 0, 0),
            # S5（跨 epoch 同金额诱饵正桶——v15 漏修）
            ("2024-02-15", 4096, 3072, 512), ("2024-02-16", -3072, 0, 0),
            ("2024-02-20", 100, 0, 0),
        ]
        for date, p, c, o in _daily:
            conn.execute(
                "INSERT INTO daily_usage(date,prompt_tokens,cached_tokens,"
                "output_tokens) VALUES(?,?,?,?)", (date, p, c, o))
        # S1 的来源级 daily 行（验证 by_source 同步移回）
        conn.execute(
            "INSERT INTO daily_usage_by_source(date,provider,server_id,"
            "prompt_tokens) VALUES('2024-02-01','strata','10.0.0.1:9001',4096)")
        conn.execute(
            "INSERT INTO daily_usage_by_source(date,provider,server_id,"
            "prompt_tokens) VALUES('2024-02-02','strata','10.0.0.1:9001',-3072)")
        _up = {
            # S1: E1 正桶 02-01@23 / 负桶 02-02@0
            "9001": [(self.E1, "2024-02-01", 23, 3072.0),
                     (self.E1, "2024-02-02", 0, -3072.0)],
            # S2: E1 正桶 02-03@10 / 负桶 02-03@11（同日）
            "9002": [(self.E1, "2024-02-03", 10, 2048.0),
                     (self.E1, "2024-02-03", 11, -2048.0)],
            # S3: E1(02-05@23/+3072, 02-06@0/−3072) + E2(02-07@23/+3072, 02-08@0/−3072)
            "9003": [(self.E1, "2024-02-05", 23, 3072.0),
                     (self.E1, "2024-02-06", 0, -3072.0),
                     (self.E2, "2024-02-07", 23, 3072.0),
                     (self.E2, "2024-02-08", 0, -3072.0)],
            # S4: E1(02-10@23/+2048, 02-11@0/−2048) + E2(02-12@23/+4096, 02-13@0/−4096)
            "9004": [(self.E1, "2024-02-10", 23, 2048.0),
                     (self.E1, "2024-02-11", 0, -2048.0),
                     (self.E2, "2024-02-12", 23, 4096.0),
                     (self.E2, "2024-02-13", 0, -4096.0)],
            # S5: E1 正桶 02-15@23/+3072、负桶 02-16@0/−3072 + E2 诱饵正桶 02-20@5/+3072
            "9005": [(self.E1, "2024-02-15", 23, 3072.0),
                     (self.E1, "2024-02-16", 0, -3072.0),
                     (self.E2, "2024-02-20", 5, 3072.0)],
        }
        for _tail, _buckets in _up.items():
            for _ep, _date, _hour, _val in _buckets:
                conn.execute(
                    "INSERT INTO state(metric_name,value) VALUES(?,?)",
                    (f"strata:recon:unattr:strata:10.0.0.1:{_tail}:"
                     f"{_ep}:{_date}:{_hour}:prompt_tokens", _val))
        _credits = [
            ("9001", -3072.0, self._ts(2024, 2, 2, 0, 0, 30)),
            ("9002", -2048.0, self._ts(2024, 2, 3, 11, 0, 10)),
            ("9003", -3072.0, self._ts(2024, 2, 6, 0, 0, 20)),
            ("9003", -3072.0, self._ts(2024, 2, 8, 0, 0, 20)),
            ("9004", -2048.0, self._ts(2024, 2, 11, 0, 0, 10)),
            ("9004", -4096.0, self._ts(2024, 2, 13, 0, 0, 10)),
            ("9005", -3072.0, self._ts(2024, 2, 16, 0, 0, 30)),
            # S6：孤儿贷方（无任何桶——证据不足，v15/v16 都只标记）
            ("9006", -1024.0, self._ts(2024, 2, 25, 5, 0, 0)),
        ]
        for _tail, _amt, _created in _credits:
            conn.execute(
                "INSERT INTO strata_recon_pending(side,bucket_date,bucket_hour,"
                "live_row_id,provider,server_id,amount,created_at,expires_at)"
                " VALUES('credit',NULL,NULL,NULL,'strata',?,?,?,?)",
                (f"10.0.0.1:{_tail}", _amt, _created, _created + 300.0))
        conn.execute("PRAGMA user_version = 14")
        conn.commit()
        conn.close()

    def _daily_map(self, conn) -> dict:
        return {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
            "SELECT date,prompt_tokens,cached_tokens,output_tokens"
            " FROM daily_usage ORDER BY date")}

    def _credits(self, conn) -> list:
        return sorted((r[0], r[1], r[2]) for r in conn.execute(
            "SELECT server_id, amount, created_at FROM strata_recon_pending"
            " WHERE side='credit'"))

    def _markers(self, conn) -> dict:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT metric_name, value FROM state"
            " WHERE metric_name LIKE 'strata:recon:legacy_anomaly:%'")}

    def test_v15_alone_recovers_two_leaves_six_unresolved(self):
        """v15 只恢复唯一签名的 2 个组合；其余 6 个标异常、一处不修。"""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v14.db"
            self._build_v14_fixture(path)
            conn = sqlite3.connect(path)
            db_module._MIGRATIONS[14](conn)   # v14→v15
            conn.commit()
            daily = self._daily_map(conn)
            # S1 跨日移回 / S2 同日仅清残留
            self.assertEqual(daily["2024-02-01"][0], 1024)
            self.assertEqual(daily["2024-02-02"][0], 0)
            self.assertEqual(daily["2024-02-03"][0], 3072)
            # S3–S6 daily 原样（未修复）
            self.assertEqual(daily["2024-02-05"][0], 4096)
            self.assertEqual(daily["2024-02-06"][0], -3072)
            self.assertEqual(daily["2024-02-07"][0], 4096)
            self.assertEqual(daily["2024-02-08"][0], -3072)
            self.assertEqual(daily["2024-02-10"][0], 3072)
            self.assertEqual(daily["2024-02-11"][0], -2048)
            self.assertEqual(daily["2024-02-12"][0], 4096)
            self.assertEqual(daily["2024-02-13"][0], -4096)
            self.assertEqual(daily["2024-02-15"][0], 4096)
            self.assertEqual(daily["2024-02-16"][0], -3072)
            # S1 by_source 同步移回
            _bs = {r[0]: r[1] for r in conn.execute(
                "SELECT date, prompt_tokens FROM daily_usage_by_source"
                " WHERE server_id='10.0.0.1:9001'")}
            self.assertEqual(_bs, {"2024-02-01": 1024, "2024-02-02": 0})
            # 6 个贷方未恢复；4 个源被标记（S3/S4 各 2 笔、S5/S6 各 1 笔）
            self.assertEqual(len(self._credits(conn)), 6)
            self.assertEqual(self._markers(conn), {
                "strata:recon:legacy_anomaly:strata:10.0.0.1:9003": 2.0,
                "strata:recon:legacy_anomaly:strata:10.0.0.1:9004": 2.0,
                "strata:recon:legacy_anomaly:strata:10.0.0.1:9005": 1.0,
                "strata:recon:legacy_anomaly:strata:10.0.0.1:9006": 1.0,
            })
            conn.close()

    def test_v16_repairs_all_eight_combos(self):
        """v15→v16 补修：S3/S4/S5 的 5 个组合全部恢复；S6 证据不足仍标记。"""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v14.db"
            self._build_v14_fixture(path)
            conn = sqlite3.connect(path)
            db_module._MIGRATIONS[14](conn)   # v14→v15
            db_module._MIGRATIONS[15](conn)   # v15→v16
            conn.commit()
            daily = self._daily_map(conn)
            # S3 两组（同金额、不同 epoch）全部移回
            self.assertEqual(daily["2024-02-05"][0], 1024)
            self.assertEqual(daily["2024-02-06"][0], 0)
            self.assertEqual(daily["2024-02-07"][0], 1024)
            self.assertEqual(daily["2024-02-08"][0], 0)
            # S4 两组（异金额）全部移回
            self.assertEqual(daily["2024-02-10"][0], 1024)
            self.assertEqual(daily["2024-02-11"][0], 0)
            self.assertEqual(daily["2024-02-12"][0], 0)
            self.assertEqual(daily["2024-02-13"][0], 0)
            # S5：epoch 校验选中 E1 正桶——E2 诱饵正桶原样保留
            self.assertEqual(daily["2024-02-15"][0], 1024)
            self.assertEqual(daily["2024-02-16"][0], 0)
            self.assertEqual(daily["2024-02-20"][0], 100)
            _left = {r[0]: r[1] for r in conn.execute(
                "SELECT metric_name, value FROM state"
                " WHERE metric_name LIKE 'strata:recon:unattr:%'")}
            self.assertEqual(
                _left,
                {"strata:recon:unattr:strata:10.0.0.1:9005:"
                 f"{self.E2}:2024-02-20:5:prompt_tokens": 3072.0},
                "S5 的 E2 诱饵正桶必须保留（v15 会跨 epoch 错配它）")
            # 仅剩 S6 孤儿贷方；标记只剩 S6（value=1）
            self.assertEqual(
                [(r[0], r[1]) for r in self._credits(conn)],
                [("10.0.0.1:9006", -1024.0)])
            self.assertEqual(self._markers(conn), {
                "strata:recon:legacy_anomaly:strata:10.0.0.1:9006": 1.0})
            conn.close()

    def test_v16_idempotent_rerun(self):
        """重复执行不重复扣减：二次 v16 终态逐值不变。"""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v14.db"
            self._build_v14_fixture(path)
            conn = sqlite3.connect(path)
            db_module._MIGRATIONS[14](conn)
            db_module._MIGRATIONS[15](conn)
            conn.commit()
            _snap1 = (self._daily_map(conn), self._credits(conn),
                      self._markers(conn))
            db_module._MIGRATIONS[15](conn)   # 重跑
            conn.commit()
            _snap2 = (self._daily_map(conn), self._credits(conn),
                      self._markers(conn))
            self.assertEqual(_snap1, _snap2, "重复升级不得重复扣减")
            conn.close()

    def test_v16_from_already_v15_db_via_database_open(self):
        """已升到 v15 的开发库：Database 打开只跑 v16，兼容且幂等。"""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v15.db"
            self._build_v14_fixture(path)
            conn = sqlite3.connect(path)
            db_module._MIGRATIONS[14](conn)
            conn.execute("PRAGMA user_version = 15")
            conn.commit()
            conn.close()
            d = Database(path, wal=False)   # 真实打开链路：15→16（含备份）
            try:
                conn = d._connect()
                self.assertEqual(
                    conn.execute("PRAGMA user_version").fetchone()[0], 16)
                daily = self._daily_map(conn)
                self.assertEqual(daily["2024-02-06"][0], 0)   # S3 已补修
                self.assertEqual(daily["2024-02-13"][0], 0)   # S4 已补修
                self.assertEqual(daily["2024-02-16"][0], 0)   # S5 已补修
                self.assertEqual(len(self._credits(conn)), 1)  # 仅 S6
                ev = conn.execute(
                    "SELECT details_json FROM monitor_events"
                    " WHERE event_type='migration' ORDER BY id DESC"
                    " LIMIT 1").fetchone()[0]
                self.assertIn('"from":15', ev)
                self.assertIn('"to":16', ev)
            finally:
                d.close()
            # 再次打开：no-op
            d2 = Database(path, wal=False)
            try:
                self.assertEqual(d2.get_schema_version(), 16)
                self.assertEqual(
                    len(self._credits(d2._connect())), 1)
            finally:
                d2.close()


if __name__ == "__main__":
    unittest.main()
