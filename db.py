"""
db.py — SQLite 持久化（Phase 2 + Phase 7 + Phase 9 + Phase 11）。

表：state / daily_usage / live_samples / mtp_position_daily（v1）、
gpu_samples / gpu_daily（v2）、monitor_events / data_gaps / backup_history（v3）。

- 数据库路径由调用方从统一配置解析后传入（config.AppConfig.database_path：
  database.path 非空用用户值，空则为 %LOCALAPPDATA%\\LlamaMonitor\\monitor.db）；
- wal=True 时启用 WAL 日志模式（config.database.wal）；**不假设**返回值就是 WAL：
  实际 journal_mode 读回并写日志，设置失败 WARNING 后继续可用模式；
- 所有写操作（state 更新 + daily 累加 + live 插入 + 过期清理）在单个事务中完成，
  任一异常整体回滚，不会出现半写入状态（**写失败绝不更新 baseline**——
  state 没提交，下一轮从旧 baseline 重新算完整 delta）；
- Phase 11 可靠性：
  * PRAGMA busy_timeout=5000（避免短暂锁直接失败；不做无限 retry）；
  * 写事务对 SQLITE_BUSY / "database is locked" 做有限 retry（3 次，50/100/200ms）；
  * quick_check（启动时一次，非完整 integrity_check）-> 数据库健康状态机
    healthy / warning / corrupt / unavailable（corrupt 时禁止修改类写，绝不自动删库）；
  * monitor_events / data_gaps 事件与缺口记录（去重、有限保留）。
- 过期时长来自配置 collector.live_retention_hours（retention_seconds 参数，默认 48h）；
  data_gaps 长期保留（历史数据可信度的一部分，不做短保留清理）；
  monitor_events 保留 EVENT_RETENTION_DAYS（365 天）。
- 读写为同步调用，运行在采集事件循环线程内（每 5 秒一次，开销可忽略）。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

__all__ = [
    "Database",
    "local_date",
    "LIVE_SAMPLE_RETENTION_SECONDS",
    "LIVE_SAMPLE_COLUMNS",
    "CURRENT_SCHEMA_VERSION",
    "EVENT_RETENTION_DAYS",
    "DB_HEALTH_HEALTHY",
    "DB_HEALTH_WARNING",
    "DB_HEALTH_CORRUPT",
    "DB_HEALTH_UNAVAILABLE",
    "DB_HEALTH_INCOMPATIBLE",
    "DB_HEALTH_PROTECTIVE",
]

logger = logging.getLogger("llamamonitor.db")


def _readonly_file_uri(path: str) -> str:
    """AUDIT-SEC-016：构建只读 file: URI（percent-encoded，Windows 安全）。

    标准 Windows 形式 file:///C:/... （三斜杠 + 盘符 + 正斜杠路径），
    路径部分 percent-encode（保留 / 分隔符），空格/中文/特殊字符不再破坏解析。
    """
    p = Path(path).as_posix()
    if len(p) >= 2 and p[1] == ":":
        uri = "file:///" + p[0] + ":" + quote(p[2:], safe="/")
    else:
        uri = "file:" + quote(p, safe="/")
    return uri + "?mode=ro"

# Phase 11：写锁 / 健康 / 事件保留
BUSY_TIMEOUT_MS = 5000          # PRAGMA busy_timeout（短暂锁等待上限；不做无限 retry）
TX_RETRY_DELAYS = (0.05, 0.10, 0.20)   # SQLITE_BUSY / "database is locked" 有限重试
# 1.5.1 #2：update_perf_config_meta 部分更新哨兵——区分“参数未提供”
# （保持原值）与显式 None（清空）。
_META_UNSET = object()
EVENT_RETENTION_DAYS = 365      # monitor_events 保留天数（data_gaps 永久保留）
EVENT_RETENTION_MAX_ROWS = 100000  # 事件表行数硬上限（双保险，优先按天数）
# AUDIT-DB-002：backup_history 行数上限（元数据表，文件系统才是备份本体）
BACKUP_HISTORY_MAX_ROWS = 1000

# 数据库健康状态
DB_HEALTH_HEALTHY = "healthy"
DB_HEALTH_WARNING = "warning"
DB_HEALTH_CORRUPT = "corrupt"
DB_HEALTH_UNAVAILABLE = "unavailable"
# Phase 12：数据库 schema 比本程序**更新**（降级保护）——只读、不迁移、不写入；
# 也用于 pre-migration backup 失败后放弃迁移的保护状态。
DB_HEALTH_INCOMPATIBLE = "incompatible"
# "不健康"集合：修改类写入应停止（protective mode）
DB_HEALTH_PROTECTIVE = (DB_HEALTH_CORRUPT, DB_HEALTH_UNAVAILABLE, DB_HEALTH_INCOMPATIBLE)

# 当前 schema 版本：
# v2 = Phase 9（GPU 表 + runtime 列扩展）；v3 = Phase 11（可靠性/数据质量表）；
# v4 = Phase 13（app_state runtime metadata）；
# v5 = 1.1.0（System & Hardware Telemetry：system_samples / system_daily +
#       gpu_samples 高级遥测列扩展）；
# v6 = 1.2.2（gpu_samples 高级遥测）；v7 = 1.3.0（daily_usage_by_source 来源级统计）；
# v8 = 1.3.2（latency_histogram 延迟直方图 delta + strata_hardware 后端硬件采样）
# v9 = 1.3.7（data_gaps 完全重复行清理）
# v10 = 1.4.0（perf_config_profiles 配置指纹档案 + perf_requests 请求级长期历史）
# 版本机制见 _connect/_migrate
CURRENT_SCHEMA_VERSION = 16

# live_samples 默认保留时长：48 小时（实际值来自配置 collector.live_retention_hours）
LIVE_SAMPLE_RETENTION_SECONDS = 48 * 3600

# PERF：live_samples **全量**（hours=None）读取缓存——增量追加（1.5.0 D5）。
# /api/daily、/api/usage-summary、/api/today-hourly 都在 async 事件循环里同步加载
# 全量 live（48h 保留，长期运行可达十万行）并逐行 dict 物化——单次约 1s。旧设计
# 每次 live 写入（apply_sample 每 2s 一次）都整体失效缓存，失效后的首次读取必然
# 重付全量加载。现行设计：缓存记录已加载的最大 rowid，命中时只增量追加
# rowid > 水位的行（索引扫描，通常 0 行）；仅首次访问或 clear/reset 后整体重载。
# 详见 get_live_samples / _invalidate_live_cache。

# D7（1.5.0）：内联保留清理（live/gpu/system 三表）的最小执行间隔（秒）——
# 清理是全表范围 DELETE，每 2s 写入都跑一遍纯浪费；时间门控后最坏情况是
# 保留边界样本多滞留 5 分钟（daily 聚合与 UI 窗口查询不受影响）。
_PRUNE_MIN_INTERVAL_SECONDS = 300.0

# live_samples 的列（不含自增 id），也是 apply_sample 的 live_row 必须提供的键
LIVE_SAMPLE_COLUMNS = (
    "prompt_delta",
    "cached_delta",
    "output_delta",
    "prompt_tps",
    "decode_tps",
    "requests_processing",
    "requests_deferred",
    "context_max",
    "mtp_accept_rate",
    "prompt_tps_source",      # §12-R2 ④：engine/delta（TEXT——_live_col_value 直通；缺失 NULL）
    "kv_cache_usage_ratio",   # v2 新增（gauge 0~1；服务器无该指标时 NULL）
    "busy_slots",             # v2 新增（gauge；服务器无该指标时 NULL）
    "prompt_seconds",         # v6 新增（本轮 prompt_seconds delta；窗口加权平均用）
    "predicted_seconds",      # v6 新增（本轮 predicted_seconds delta；窗口加权平均用）
)


def _live_col_value(col: str, value):
    """live_samples 列值转换：prompt_tps_source 为 TEXT（原样直通/NULL），
    其余数值列经 _num。§12-R2 ④。"""
    if col == "prompt_tps_source":
        return value if (value is None or isinstance(value, str)) else _num(value)
    return _num(value)


# daily_usage 的可累加列（date 为主键）
_DAILY_COLUMNS = (
    "prompt_tokens",
    "cached_tokens",
    "output_tokens",
    "draft_tokens",
    "accepted_tokens",
    "prompt_seconds",
    "predicted_seconds",
    "draft_sequences",        # v2 新增（llamacpp:spec_decode_num_drafts_total 日累计 delta）
)

# 1.3.2：strata_hardware 表的硬件遥测列（缺失字段保持 NULL，不写 0 冒充读数）
_STRATA_HW_COLUMNS = (
    "gpu_util", "gpu_mem_used", "gpu_mem_total", "gpu_temp", "gpu_power",
    "pcie_rx_mb", "pcie_tx_mb", "cpu", "ram_used", "ram_total",
)

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS state (
    metric_name TEXT PRIMARY KEY,   -- llama.cpp 指标全名
    value REAL NOT NULL             -- 上一次保存的 Counter 值
);

CREATE TABLE IF NOT EXISTS daily_usage (
    date TEXT PRIMARY KEY,          -- 本机系统日期 YYYY-MM-DD
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    draft_tokens INTEGER NOT NULL DEFAULT 0,
    accepted_tokens INTEGER NOT NULL DEFAULT 0,
    prompt_seconds REAL NOT NULL DEFAULT 0,
    predicted_seconds REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS live_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,     -- Unix 秒（UTC），采集时刻
    prompt_delta INTEGER,           -- 本轮 prompt token delta
    cached_delta INTEGER,           -- 本轮缓存 token delta
    output_delta INTEGER,           -- 本轮输出 token delta
    prompt_tps REAL,                -- prompt_delta / prompt_seconds_delta（分母<=0 为 NULL）
    decode_tps REAL,                -- output_delta / predicted_seconds_delta（分母<=0 为 NULL）
    requests_processing INTEGER,    -- gauge：处理中请求数（无则 NULL）
    requests_deferred INTEGER,      -- gauge：延迟请求数（无则 NULL）
    context_max INTEGER,            -- gauge：可用上下文（无则 NULL）
    mtp_accept_rate REAL            -- accepted/draft*100（draft_delta=0 为 NULL）
);
CREATE INDEX IF NOT EXISTS idx_live_samples_timestamp ON live_samples(timestamp);

CREATE TABLE IF NOT EXISTS mtp_position_daily (
    date TEXT NOT NULL,
    position TEXT NOT NULL,
    accepted_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, position)
);
"""

_GPU_TABLES = """
CREATE TABLE IF NOT EXISTS gpu_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,        -- Unix 秒（采集时刻）
    gpu_uuid TEXT NOT NULL,         -- 稳定身份：nvidia-smi UUID（index 会随驱动/插拔变化，只用于显示）
    gpu_index INTEGER,
    gpu_name TEXT,
    utilization_percent REAL,       -- N/A / Not Supported 一律解析为 NULL
    memory_used_mb REAL,
    memory_total_mb REAL,
    temperature_c REAL,
    power_draw_w REAL,
    fan_percent REAL,
    sm_clock_mhz REAL,
    memory_clock_mhz REAL,
    pcie_generation INTEGER,
    pcie_width INTEGER
);
CREATE INDEX IF NOT EXISTS idx_gpu_samples_timestamp ON gpu_samples(timestamp);
CREATE INDEX IF NOT EXISTS idx_gpu_samples_uuid_ts ON gpu_samples(gpu_uuid, timestamp);

CREATE TABLE IF NOT EXISTS gpu_daily (
    date TEXT NOT NULL,             -- 本机系统日期 YYYY-MM-DD（与 daily_usage 完全同规则）
    gpu_uuid TEXT NOT NULL,
    gpu_name TEXT,
    sample_count INTEGER NOT NULL DEFAULT 0,
    utilization_count INTEGER NOT NULL DEFAULT 0,
    utilization_sum REAL NOT NULL DEFAULT 0,
    utilization_max REAL,
    memory_used_count INTEGER NOT NULL DEFAULT 0,
    memory_used_sum_mb REAL NOT NULL DEFAULT 0,
    memory_used_max_mb REAL,
    temperature_count INTEGER NOT NULL DEFAULT 0,
    temperature_sum REAL NOT NULL DEFAULT 0,
    temperature_max REAL,
    power_count INTEGER NOT NULL DEFAULT 0,
    power_sum_w REAL NOT NULL DEFAULT 0,
    power_max_w REAL,
    energy_wh REAL NOT NULL DEFAULT 0,   -- 相邻采样梯形积分估算（见 gpu_collector）
    PRIMARY KEY (date, gpu_uuid)
);
"""


# Phase 11：可靠性 / 数据质量表（v3）。
# monitor_events：事件日志（不是采样日志）——只记状态转换/异常，行数远小于 live_samples。
# data_gaps：已知的监控缺口（采样断档）；长期保留（是历史数据可信度的一部分，不做 48h 清理）。
# backup_history：备份元数据（文件系统仍是最终 backup 来源；此表损坏不影响找回备份）。
_SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS monitor_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,       -- Unix 秒（事件发生时刻）
    event_type TEXT NOT NULL,         -- server_online/server_offline/counter_reset/monitor_start/
                                      -- monitor_stop/sleep_gap/invalid_metrics/database_recovery/
                                      -- database_integrity_error/migration/backup_created/data_gap ...
    severity TEXT NOT NULL DEFAULT 'info',  -- info / warning / error
    source TEXT NOT NULL DEFAULT 'collector',  -- collector / gpu / application / database / backup
    details_json TEXT                  -- 结构化详情（JSON 文本）
);
CREATE INDEX IF NOT EXISTS idx_monitor_events_ts ON monitor_events(timestamp);

CREATE TABLE IF NOT EXISTS data_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_timestamp INTEGER NOT NULL,  -- Unix 秒
    end_timestamp INTEGER NOT NULL,    -- Unix 秒（>= start）
    duration_seconds REAL NOT NULL,
    source TEXT NOT NULL,              -- llama / gpu / application
    reason TEXT NOT NULL,              -- server_offline / monitor_restart / system_pause_or_sleep /
                                       -- unknown
    token_recoverable INTEGER NOT NULL DEFAULT 1,      -- gap 期间的 token 能否用 Counter 差值恢复
    possible_token_loss INTEGER NOT NULL DEFAULT 0,    -- 1 = 可能有不可恢复的 token 丢失
    resolved INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_data_gaps_start ON data_gaps(start_timestamp);

CREATE TABLE IF NOT EXISTS backup_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,        -- Unix 秒
    type TEXT NOT NULL,                -- automatic / manual
    path TEXT NOT NULL,
    size INTEGER,
    verified INTEGER NOT NULL DEFAULT 0,   -- 备份后 quick_check 是否通过
    success INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_backup_history_ts ON backup_history(timestamp);
"""

# Phase 13（schema v4）：通用 runtime metadata（key/value）。
# 用途：更新子系统的持久化状态（如 app.update.last_check / app.update.github_etag）。
# **不**用于 metric counter（state 表专属）；updater 永远不 ALTER 既有表（§67）。
_SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,          -- runtime metadata key（app.* 命名空间）
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL    -- Unix 秒
);
"""

# 1.1.0（schema v5）：System & Hardware Telemetry。
# system_samples：系统实时采样（默认 2s 一条，保留 48h 可配置）。
# 只存核心数值列——**不**把动态主板/风扇/存储传感器每 5s 全塞进来
# （高级传感器是 realtime + 短历史，见 system_collector）。
# 所有高级字段可空（None = 该传感器不可用，绝不存 0 冒充）。
# system_daily：每日聚合（avg/max + 流量累计 + 能耗 Wh），长期保留。
_SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS system_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,              -- Unix 秒（采集时刻）
    cpu_usage_percent REAL,               -- CPU 总利用率 %
    cpu_frequency_mhz REAL,               -- 当前 CPU 频率（不可用 NULL）
    cpu_temperature_c REAL,               -- CPU Package 温度（高级传感器；不可用 NULL）
    cpu_package_power_w REAL,             -- CPU Package 功耗（高级传感器；不可用 NULL）
    memory_used_bytes INTEGER,
    memory_total_bytes INTEGER,
    memory_usage_percent REAL,
    disk_read_bps REAL,                   -- 物理磁盘读速率（counter delta / monotonic）
    disk_write_bps REAL,
    network_rx_bps REAL,
    network_tx_bps REAL,
    monitored_component_power_w REAL      -- 已监测组件功耗合计（CPU+GPU；非墙插功耗）
);
CREATE INDEX IF NOT EXISTS idx_system_samples_timestamp ON system_samples(timestamp);

-- system_daily：每日聚合（与 gpu_daily 同模式：count/sum/max，API 层算 avg=sum/count）。
-- 平均值为**样本均值**（只在有效采样的天内有数据，不拿 0 填充缺失传感器）。
CREATE TABLE IF NOT EXISTS system_daily (
    date TEXT PRIMARY KEY,                -- 本机系统日期 YYYY-MM-DD
    cpu_usage_count INTEGER NOT NULL DEFAULT 0,
    cpu_usage_sum REAL NOT NULL DEFAULT 0,
    cpu_usage_max REAL,
    cpu_temp_count INTEGER NOT NULL DEFAULT 0,
    cpu_temp_sum REAL NOT NULL DEFAULT 0,
    cpu_temp_max REAL,
    memory_usage_count INTEGER NOT NULL DEFAULT 0,
    memory_usage_sum REAL NOT NULL DEFAULT 0,
    memory_usage_max REAL,
    disk_read_bytes INTEGER NOT NULL DEFAULT 0,
    disk_write_bytes INTEGER NOT NULL DEFAULT 0,
    network_rx_bytes INTEGER NOT NULL DEFAULT 0,
    network_tx_bytes INTEGER NOT NULL DEFAULT 0,
    cpu_energy_wh REAL NOT NULL DEFAULT 0,
    monitored_component_energy_wh REAL NOT NULL DEFAULT 0
);
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """幂等 ALTER TABLE ADD COLUMN（migration 崩溃-重试时可能重复执行）。"""
    if column not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """
    v1 -> v2（Phase 9）：
    - live_samples 增 kv_cache_usage_ratio / busy_slots（gauge；历史行 NULL）；
    - daily_usage 增 draft_sequences（历史行 0）；
    - 新建 gpu_samples / gpu_daily。
    全部幂等语句：不 DROP、不 DELETE、不动旧数据。
    """
    _add_column_if_missing(conn, "live_samples", "kv_cache_usage_ratio", "REAL")
    _add_column_if_missing(conn, "live_samples", "busy_slots", "INTEGER")
    _add_column_if_missing(conn, "daily_usage", "draft_sequences", "INTEGER NOT NULL DEFAULT 0")
    conn.executescript(_GPU_TABLES)


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """
    v2 -> v3（Phase 11）：新建 monitor_events / data_gaps / backup_history。
    全部 IF NOT EXISTS 幂等语句：不 DROP、不 DELETE、不动旧数据。
    """
    conn.executescript(_SCHEMA_V3)
    # migration 事件本身（事件表刚建好；details 记录来源版本）
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 2, "to": 3})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    """
    v4 -> v5（1.1.0 System & Hardware Telemetry）：
    - 新建 system_samples（系统实时采样：CPU/内存/磁盘/网络/组件功耗）；
    - 新建 system_daily（系统日聚合：真正长期有价值的统计 + CPU/组件能耗）；
    - gpu_samples 增 1.1 高级遥测列（历史行 NULL，向前兼容）：
      memory_controller_percent / power_limit_w / pcie_gen_max / pcie_width_max /
      performance_state / ecc_enabled / ecc_corrected_volatile / ecc_corrected_aggregate /
      ecc_uncorrected_volatile / ecc_uncorrected_aggregate。
    全部幂等语句：不 DROP、不 DELETE、不动旧数据。
    """
    conn.executescript(_SCHEMA_V5)
    # gpu_samples 高级列（幂等 ALTER）
    _add_column_if_missing(conn, "gpu_samples", "memory_controller_percent", "REAL")
    _add_column_if_missing(conn, "gpu_samples", "power_limit_w", "REAL")
    _add_column_if_missing(conn, "gpu_samples", "pcie_gen_max", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "pcie_width_max", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "performance_state", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "ecc_enabled", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "ecc_corrected_volatile", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "ecc_corrected_aggregate", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "ecc_uncorrected_volatile", "INTEGER")
    _add_column_if_missing(conn, "gpu_samples", "ecc_uncorrected_aggregate", "INTEGER")
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 4, "to": 5})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """
    v3 -> v4（Phase 13）：新建 app_state（通用 runtime metadata key/value）。
    全部 IF NOT EXISTS 幂等语句：不 DROP、不 DELETE、不动旧数据。
    """
    conn.executescript(_SCHEMA_V4)
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 3, "to": 4})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    """
    v5 -> v6（Round 5 推理性能页）：
    - live_samples 增 prompt_seconds / predicted_seconds（本轮 counter delta，REAL；
      历史行 NULL）。用途：/api/throughput 的**窗口加权平均吞吐**（Δprompt_tokens /
      Δprompt_seconds 与 Δgenerated_tokens / Δpredicted_seconds），而不是对逐样本
      TPS 做简单平均（§46-§48）。新增列对旧行保持 NULL，向前兼容。
    幂等 ALTER：不 DROP、不 DELETE、不动旧数据。
    """
    _add_column_if_missing(conn, "live_samples", "prompt_seconds", "REAL")
    _add_column_if_missing(conn, "live_samples", "predicted_seconds", "REAL")
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 5, "to": 6})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    """
    v6 -> v7（1.3.0 双推理后端）：新建 daily_usage_by_source（来源级每日统计）。

    设计（§29 历史来源身份）：
    - daily_usage 保持**统一每日汇总**（date 主键，所有历史 UI/导出/托盘的
      口径不变）；
    - 新表按 (date, provider, server_id) 记录来源级明细——未来多实例监控 /
      按 Provider 筛选的基础；
    - 旧历史（升级前 daily_usage 已累加的行）不回填本表——它们来源为
      llama.cpp 默认实例，但 server_id 无法从旧数据恢复；汇总查询只读
      daily_usage，来源查询只读本表，**两表永不相加**（避免双重计数）。
    幂等：IF NOT EXISTS；不 DROP、不 DELETE、不动旧数据。
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS daily_usage_by_source (
            date TEXT NOT NULL,
            provider TEXT NOT NULL,          -- llamacpp / strata
            server_id TEXT NOT NULL,         -- host:port（来源身份）
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            draft_tokens INTEGER NOT NULL DEFAULT 0,
            accepted_tokens INTEGER NOT NULL DEFAULT 0,
            prompt_seconds REAL NOT NULL DEFAULT 0,
            predicted_seconds REAL NOT NULL DEFAULT 0,
            draft_sequences INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (date, provider, server_id)
        );
        """
    )
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 6, "to": 7})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v7_to_v8(conn: sqlite3.Connection) -> None:
    """
    v7 -> v8（1.3.2 双 Provider 增强）：新建两张**追加式**采样表。

    - latency_histogram：Strata 延迟 Histogram 的**窗口 delta**（TTFT / ITL /
      E2E）。每行是"某采样时刻、某 (metric, model, le) 桶的样本数增量"，
      由相邻 Prometheus 累计桶值相减（Counter Reset 感知）得到。P50/P95 在
      查询时按窗口对 delta 求和后用经典 histogram_quantile 估计——
      不重复写入 Strata 的原始 history，也不把累计值跨窗口相减。
    - strata_hardware：Strata 主机（可能远程）硬件遥测的低频采样
      （GPU 利用率/显存/温度/功耗/PCIe 吞吐/CPU/内存），用于 PCIe 趋势等
      历史图。与本机「系统」页的 system_samples 明确区分（来源身份
      server_id + 本表只写 Strata 后端数据）。

    幂等：IF NOT EXISTS；不 DROP、不 DELETE、不动旧数据。
    来源隔离：两表都带 server_id（host:port）；provider 隐含为 strata
    （llama.cpp 无官方延迟 Histogram，不写入本表）。
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS latency_histogram (
            timestamp REAL NOT NULL,
            server_id TEXT NOT NULL,
            metric TEXT NOT NULL,          -- ttft / itl / e2e
            model TEXT NOT NULL,           -- model_name 标签（无标签时 ""）
            le TEXT NOT NULL,              -- 桶上界（原始字符串；+Inf 允许）
            delta REAL NOT NULL            -- 该采样窗口的样本数增量（>=0）
        );
        CREATE INDEX IF NOT EXISTS idx_latency_histogram_query
            ON latency_histogram (metric, server_id, timestamp);

        CREATE TABLE IF NOT EXISTS strata_hardware (
            timestamp REAL NOT NULL,
            server_id TEXT NOT NULL,
            gpu_util REAL,
            gpu_mem_used REAL,
            gpu_mem_total REAL,
            gpu_temp REAL,
            gpu_power REAL,
            pcie_rx_mb REAL,
            pcie_tx_mb REAL,
            cpu REAL,
            ram_used REAL,
            ram_total REAL
        );
        CREATE INDEX IF NOT EXISTS idx_strata_hardware_ts
            ON strata_hardware (server_id, timestamp);
        """
    )
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 7, "to": 8})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v9_to_v10(conn: sqlite3.Connection) -> None:
    """
    v9 -> v10（1.4.0 性能参数追踪）：新增两张**追加/幂等**表。

    - perf_config_profiles：性能配置指纹档案。fingerprint = 规范化生效参数
      （模型/引擎版本/MTP/KV/Prefill/专家缓存/并发/会话缓存/静态硬件）的
      sha256；同一 (server_id, fingerprint) 只一行（重复关联不新增记录），
      first_seen/last_seen 记录生效窗口；name/note 用户可编辑。
      瞬时指标（显存占用/GPU 利用率等）不入指纹。
    - perf_requests：请求级长期历史。去重键 (server_id, instance_id,
      request_id)；profile_id = 请求**开始时刻**生效的配置档案（无法确定
      时 NULL=未知，不把历史请求归到当前配置）；只存统计字段，
      不存请求正文/回答/思考内容/密钥。

    幂等：IF NOT EXISTS / UNIQUE 键 + INSERT OR IGNORE；不 DROP、不 DELETE、
    不动旧数据（旧库 daily_usage/monitor_events 等原样保留）。
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS perf_config_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id TEXT NOT NULL,
            engine_kind TEXT NOT NULL DEFAULT 'strata',
            fingerprint TEXT NOT NULL,
            config_json TEXT NOT NULL,
            model TEXT,
            engine_version TEXT,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            name TEXT,
            note TEXT,
            UNIQUE(server_id, fingerprint)
        );
        CREATE INDEX IF NOT EXISTS idx_perf_config_seen
            ON perf_config_profiles (server_id, first_seen);

        CREATE TABLE IF NOT EXISTS perf_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id TEXT NOT NULL,
            instance_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            profile_id INTEGER,
            start_ts REAL,
            end_ts REAL,
            duration_s REAL,
            finish TEXT,
            gen INTEGER,
            prompt_tokens INTEGER,
            prompt_new INTEGER,
            cached_tokens INTEGER,
            output_tokens INTEGER,
            engine_generated INTEGER,
            prompt_ms REAL,
            decode_ms REAL,
            decode_tok_s REAL,
            first_token_s REAL,
            queue_s REAL,
            drafts_offered INTEGER,
            drafts_accepted INTEGER,
            hit_rate REAL,
            pcie_share REAL,
            ram_blobs INTEGER,
            file_blobs INTEGER,
            file_mb REAL,
            UNIQUE(server_id, instance_id, request_id)
        );
        CREATE INDEX IF NOT EXISTS idx_perf_requests_ts
            ON perf_requests (server_id, start_ts);
        CREATE INDEX IF NOT EXISTS idx_perf_requests_profile
            ON perf_requests (profile_id);
        """
    )
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 9, "to": 10})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v10_to_v11(conn: sqlite3.Connection) -> None:
    """
    v10 -> v11（1.4.2 §3/§5）：
    - perf_requests 增列 reasoning_recoveries / reasoning_repeat_coverage
      （引擎 /v1/requests 实测携带；PRAGMA 守卫，幂等可重跑）；
    - 新建 perf_config_events 配置事件时间线表（启动/轮询/重连/补采各来源的
      配置观测；ts=观测时刻，backfill 来源时 ts=请求自身开始时刻）。
    不删除、不重建任何既有表/数据。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(perf_requests)").fetchall()}
    if "reasoning_recoveries" not in cols:
        conn.execute("ALTER TABLE perf_requests ADD COLUMN reasoning_recoveries INTEGER")
    if "reasoning_repeat_coverage" not in cols:
        conn.execute("ALTER TABLE perf_requests ADD COLUMN reasoning_repeat_coverage REAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS perf_config_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id TEXT NOT NULL,
            ts REAL NOT NULL,
            fingerprint TEXT NOT NULL,
            profile_id INTEGER,
            source TEXT NOT NULL DEFAULT 'poll',
            request_count INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_perf_config_events_ts
            ON perf_config_events (server_id, ts);
        """
    )
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 10, "to": 11})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v11_to_v12(conn: sqlite3.Connection) -> None:
    """
    v11 -> v12（§12 复核轮一）：Strata 跨轮对账账本表。

    双向待匹配账本：借方（debit）= 正 new_prompt 净额入账登记（携带原始输入
    时间桶 date/hour + live 行 id，供迟到缓存修正落回原始桶）；贷方（credit）
    = 负 new_prompt 且无借方可匹配时挂起（等待对应输入到达）。每轮按来源
    (provider, server_id) FIFO 匹配；超额修正入 unattributed state；epoch 变化
    冲入 unattributed 并清空；随 apply_sample 单事务（回滚安全）。
    不删除、不重建任何既有表/数据。
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS strata_recon_pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            side TEXT NOT NULL,              -- debit / credit
            bucket_date TEXT,                -- 借方：原始输入本机日期（贷方 NULL）
            bucket_hour INTEGER,             -- 借方：原始输入本机小时
            live_row_id INTEGER,             -- 借方：原始输入 live_samples 行 id
            provider TEXT NOT NULL,
            server_id TEXT NOT NULL,
            amount REAL NOT NULL,            -- 带符号：借方正 / 贷方负
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_strata_recon_pending_src
            ON strata_recon_pending (provider, server_id, id);
        """
    )
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 11, "to": 12})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


# §12-R2 ③：账本结算窗口（秒）——借方/贷方挂起超过此窗口未被匹配即过期退出
# （get_recon_pending 惰性清理）。修正只在此窗口内冲减 live 行。
_SETTLE_WINDOW_SECONDS = 300.0
# §12-R2 ③：strata_booked_requests 保留期（秒）——超出即由 _prune_booked 清理
# （有界账本；与 live_samples 保留期一致）。
_BOOKED_RETENTION_SECONDS = 48 * 3600.0


def _migrate_v12_to_v13(conn: sqlite3.Connection) -> None:
    """
    v12 -> v13（§12 复核轮二）：Strata 请求级入账 + 有界账本。
    - strata_booked_requests：完成请求入账表（request_key 去重 + 来源 + 开始
      时间 + 终值），按请求开始时间归桶入账 daily_usage/by_source。
    - strata_recon_pending 增列 expires_at（结算窗口；旧行回填 created_at+300）。
    - live_samples 增列 prompt_tps_source（engine/delta；修正只重算 delta 派生）。
    不删除、不重建任何既有表/数据。
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS strata_booked_requests (
            request_key TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            server_id TEXT NOT NULL,
            start_ts REAL NOT NULL,
            prompt_total INTEGER,
            reused INTEGER,
            output INTEGER,
            finish TEXT,
            booked_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_strata_booked_src
            ON strata_booked_requests (provider, server_id, booked_at);
        """
    )
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(strata_recon_pending)").fetchall()}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE strata_recon_pending ADD COLUMN expires_at REAL")
    # 回填（独立于加列——旧 SQLite 无法 DROP 列时已存在列亦覆盖 NULL 行）
    conn.execute(
        "UPDATE strata_recon_pending SET expires_at = created_at + ?"
        " WHERE expires_at IS NULL", (_SETTLE_WINDOW_SECONDS,))
    lcols = {r[1] for r in conn.execute(
        "PRAGMA table_info(live_samples)").fetchall()}
    if "prompt_tps_source" not in lcols:
        conn.execute("ALTER TABLE live_samples ADD COLUMN prompt_tps_source TEXT")
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 12, "to": 13})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v13_to_v14(conn: sqlite3.Connection) -> None:
    """
    v13 -> v14（§12-R5）：Strata 请求级入账——逐字段入账进度。

    - strata_booked_requests 增列 booked_prompt / booked_cached / booked_output：
      各字段声明量（prompt_read / reused / output）中**已计入 daily_usage** 的
      数量；待匹配余额 = 声明量 − 已入账量。§12-R5 节一要求按三个字段分别确认：
      cached/output 在没有对应累计增量时被提前计入 daily 是分轮双计根源
      （任务书复现 A/B/C/D 逻辑量 5120/7680/8192/9216，应均 4608）。
    - 旧行（v13 按声明量整笔入账）回填 booked = 声明量，语义不变。
    不删除、不重建任何既有表/数据。
    """
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(strata_booked_requests)").fetchall()}
    for _c in ("booked_prompt", "booked_cached", "booked_output"):
        if _c not in cols:
            conn.execute(
                f"ALTER TABLE strata_booked_requests ADD COLUMN {_c} INTEGER")
    conn.execute(
        "UPDATE strata_booked_requests"
        " SET booked_prompt = COALESCE(prompt_total, 0) - COALESCE(reused, 0),"
        "     booked_cached = COALESCE(reused, 0),"
        "     booked_output = COALESCE(output, 0)"
        " WHERE booked_prompt IS NULL")
    # §12-R5 节四：持久幂等键表——只存 request_key（轻），不随 booked 48h
    # 清理删除；重放的旧请求据此跳过（历史日期保持不变）
    conn.execute(
        "CREATE TABLE IF NOT EXISTS strata_booked_keys ("
        " request_key TEXT PRIMARY KEY)")
    # §12-R5 节四：v13 旧行（已足额入账）的 request_key 灌入持久幂等键——
    # 48h 清理 strata_booked_requests 后重放仍据此跳过（不能仅靠 48h booked
    # + 进程内 seen）。INSERT OR IGNORE 幂等。
    conn.execute(
        "INSERT OR IGNORE INTO strata_booked_keys(request_key)"
        " SELECT request_key FROM strata_booked_requests")
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 13, "to": 14})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v14_to_v15(conn: sqlite3.Connection) -> None:
    """
    v14 -> v15（§1.6.1 问题2）：修复 1.6.0 迟到结算残留。

    1.6.0 缺陷：热借方经 300s 结算窗口过期后，迟到修正（−reused）失去
    匹配借方而被挂起为贷方（strata_recon_pending side='credit'），未落回
    原始采集桶。残留特征（按 provider+server_id）：
    - 悬挂贷方（amount<0）；
    - unattr 一对正余额（PROMPT 采集时，应落点）与负余额（END 采集时，
      1.6.0 实际落点）；
    - PROMPT/END 跨日时 daily_usage 把修正记到 END 到达日（跨午夜 day1
      多计 / day2 负数），跨日同时点 daily 虽对但 hourly 分布错。

    修复（幂等/可回滚，user_version 门控只跑一次 + 事务回滚 + 迁移前备份）：
    悬挂贷方(-A)、正 unattr 桶(+A)、负 unattr 桶(-A) 唯一匹配（归属可唯一
    确定）时——跨日把修正从到达日移回 PROMPT 采集日（同日 daily 不变），
    清两 unattr 桶与贷方。匹配不唯一时不伪造、不置零，标记统计异常
    （state 键 strata:recon:legacy_anomaly:*，原样保留）。
    """
    repaired = 0
    anomalies = 0
    sources = conn.execute(
        "SELECT DISTINCT provider, server_id FROM strata_recon_pending"
        " WHERE side = 'credit' AND amount < 0").fetchall()
    for _src in sources:
        _prov, _sid = _src[0], _src[1]
        _credits = conn.execute(
            "SELECT id, amount FROM strata_recon_pending"
            " WHERE provider = ? AND server_id = ? AND side = 'credit'"
            " AND amount < 0", (_prov, _sid)).fetchall()
        _uprefix = f"strata:recon:unattr:{_prov}:{_sid}:"
        _pos, _neg = [], []
        for _row in conn.execute(
                "SELECT metric_name, value FROM state"
                " WHERE metric_name LIKE ?", (_uprefix + "%",)).fetchall():
            _parts = _row[0][len(_uprefix):].rsplit(":", 3)
            if len(_parts) != 4 or _parts[3] != "prompt_tokens":
                continue
            try:
                _hv = float(_row[1])
            except (TypeError, ValueError):
                continue
            if _hv > 1e-9:
                _pos.append((_parts[1], _parts[2], _hv, _row[0]))
            elif _hv < -1e-9:
                _neg.append((_parts[1], _parts[2], _hv, _row[0]))
        # 唯一签名：一贷方、一正桶、一负桶且金额互洽 → 归属可唯一确定
        if (len(_credits) == 1 and len(_pos) == 1 and len(_neg) == 1
                and abs(_credits[0][1] + _pos[0][2]) < 1e-6
                and abs(_credits[0][1] - _neg[0][2]) < 1e-6):
            _cid, _camt = _credits[0][0], float(_credits[0][1])
            _A = -_camt                          # 修正量（正数）
            _tp, _tn = _pos[0][0], _neg[0][0]    # PROMPT 采集日 / END 到达日
            if _tp != _tn:
                # 跨日错位：把修正从到达日移回 PROMPT 采集日
                conn.execute(
                    "UPDATE daily_usage SET prompt_tokens = prompt_tokens - ?"
                    " WHERE date = ?", (_A, _tp))
                conn.execute(
                    "UPDATE daily_usage SET prompt_tokens = prompt_tokens + ?"
                    " WHERE date = ?", (_A, _tn))
                conn.execute(
                    "UPDATE daily_usage_by_source"
                    " SET prompt_tokens = prompt_tokens - ?"
                    " WHERE date = ? AND provider = ? AND server_id = ?",
                    (_A, _tp, _prov, _sid))
                conn.execute(
                    "UPDATE daily_usage_by_source"
                    " SET prompt_tokens = prompt_tokens + ?"
                    " WHERE date = ? AND provider = ? AND server_id = ?",
                    (_A, _tn, _prov, _sid))
            conn.execute("DELETE FROM state WHERE metric_name IN (?, ?)",
                         (_pos[0][3], _neg[0][3]))
            conn.execute("DELETE FROM strata_recon_pending WHERE id = ?", (_cid,))
            repaired += 1
        else:
            # 归属不可唯一确定——不伪造、不置零，标记统计异常（原样保留）
            conn.execute(
                "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                " ON CONFLICT(metric_name) DO UPDATE SET value = excluded.value",
                (f"strata:recon:legacy_anomaly:{_prov}:{_sid}",
                 float(len(_credits))))
            anomalies += 1
    if repaired or anomalies:
        logger.info("v14->v15 迟到结算修复：%d 处唯一归属已修复，%d 个服务标记异常",
                    repaired, anomalies)
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps(
                {"from": 14, "to": 15, "settle_repaired": repaired,
                 "settle_anomalies": anomalies})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v15_to_v16(conn: sqlite3.Connection) -> None:
    """
    v15 -> v16（v1.7.0 ③）：v14→v15 迟到结算残留补修——epoch 校验 + 归属
    证据 + 逐三元组修复。

    v15 的两个结构性盲点（同一证据面：悬挂贷方 + unattr 正/负桶对）：
    ① epoch 盲——unattr 键含 epoch 段（str(epoch):date:hour:field），v15
       解析后却从不读它：同源多 epoch 残留时「唯一签名」（1 贷方/1 正桶/
       1 负桶）必失败（多贷方）→ 整源标异常、一处不修；单贷方时也可能
       与另一 epoch 的同金额正桶跨 epoch 错配（贷方行无 epoch 列）。
    ② 签名是源级 all-or-nothing——多组各自证据齐全的残留全部漏修。

    本版按 (provider, server_id) 分组逐证据补修：
    - 贷方→负桶归属：贷方与其负桶由同一对账轮注册（created_at == 轮内
      now），按 created_at 的本地（日期, 小时）匹配负桶键段；无匹配时回退
      「恰好一笔未归属贷方 + 恰好一个空闲负桶」（v15 唯一签名的保守推广，
      覆盖 created_at 缺失/失配的旧数据）。
    - 正桶校验：credit+pos≈0 且 credit−neg≈0（v15 判据），且正/负桶 epoch
      段一致（跨 epoch 错配在此被拦截；无法解析的键段直接跳过不修）。
    - 三元组证据齐全即修（与 v15 同一 SQL：跨日把修正从 END 到达日移回
      PROMPT 采集日，清两桶与贷方）；不足则留作残余。
    - 残余贷方仍按源标记（legacy_anomaly，value=未修复贷方数；覆盖 v15
      旧标记；全部修复后删除陈旧标记）。

    幂等/可安全重跑：只消费仍存在的证据（修复即删键/删行）；对已升到
    v15 的库（无论 v15 当时修了多少）只做补修、绝不回滚；v15 已清空的
    源无证据自然跳过。健康贷方（①：缓存先到挂起、等待未来正增量）若
    无负桶/三元组则只标记不修复——与 v15 对悬挂贷方的标记语义一致。
    """
    repaired = 0
    anomalies = 0
    sources = conn.execute(
        "SELECT DISTINCT provider, server_id FROM strata_recon_pending"
        " WHERE side = 'credit' AND amount < 0").fetchall()
    for _src in sources:
        _prov, _sid = _src[0], _src[1]
        _credits = conn.execute(
            "SELECT id, amount, created_at FROM strata_recon_pending"
            " WHERE provider = ? AND server_id = ? AND side = 'credit'"
            " AND amount < 0 ORDER BY id", (_prov, _sid)).fetchall()
        _uprefix = f"strata:recon:unattr:{_prov}:{_sid}:"
        # (date, hour:int, val, key, epoch:str)——epoch 段 v16 起参与校验
        _pos: list[tuple] = []
        _neg: list[tuple] = []
        for _row in conn.execute(
                "SELECT metric_name, value FROM state"
                " WHERE metric_name LIKE ?", (_uprefix + "%",)).fetchall():
            _parts = _row[0][len(_uprefix):].rsplit(":", 3)
            if len(_parts) != 4 or _parts[3] != "prompt_tokens":
                continue
            try:
                _hv = float(_row[1])
                _hour = int(_parts[2])
            except (TypeError, ValueError):
                continue
            if _hv > 1e-9:
                _pos.append((_parts[1], _hour, _hv, _row[0], _parts[0]))
            elif _hv < -1e-9:
                _neg.append((_parts[1], _hour, _hv, _row[0], _parts[0]))
        if not _credits:
            continue
        # ① 贷方→负桶归属（同轮证据：created_at 本地日期/小时 == 负桶键段）
        _used_neg: set[int] = set()
        _triples: list[list] = []   # [credit_id, credit_amt, pos|None, neg]
        for _cid, _camt, _cts in _credits:
            _hit = None
            if _cts is not None:
                try:
                    _dt = datetime.fromtimestamp(float(_cts))
                except (OverflowError, OSError, ValueError):
                    _dt = None
                if _dt is not None:
                    _d_str, _h = _dt.strftime("%Y-%m-%d"), _dt.hour
                    for _i, (_d, _h2, _v, _k, _e) in enumerate(_neg):
                        if _i not in _used_neg and _d == _d_str and _h2 == _h:
                            _hit = _i
                            break
            if _hit is None:
                # 回退：恰好一笔未归属贷方 + 恰好一个空闲负桶（保守唯一）
                _free = [i for i in range(len(_neg)) if i not in _used_neg]
                _unattributed = len(_credits) - len(_triples)
                if _unattributed == 1 and len(_free) == 1:
                    _hit = _free[0]
            if _hit is not None:
                _used_neg.add(_hit)
                _triples.append([int(_cid), float(_camt), None, _neg[_hit]])
        # ② 正桶匹配（金额互洽 + epoch 一致）
        _used_pos: set[int] = set()
        for _t in _triples:
            _camt = _t[1]
            for _i, (_d, _h, _v, _k, _e) in enumerate(_pos):
                if _i in _used_pos or abs(_camt + _v) >= 1e-6:
                    continue
                if _t[3][4] != _e:
                    continue   # 跨 epoch 同金额错配——v15 修不掉的就是这类
                _used_pos.add(_i)
                _t[2] = _pos[_i]
                break
        # ③ 逐三元组修复（证据齐全）+ 残余按源标记
        _src_repaired = 0
        for _t in _triples:
            if _t[2] is None or abs(_t[1] - _t[3][2]) >= 1e-6:
                continue   # 证据不足（无正桶/金额不互洽）→ 残余
            _cid, _camt, _p, _n = _t
            _A = -_camt                          # 修正量（正数）
            _tp, _tn = _p[0], _n[0]              # PROMPT 采集日 / END 到达日
            if _tp != _tn:
                # 跨日错位：把修正从到达日移回 PROMPT 采集日（同 v15）
                conn.execute(
                    "UPDATE daily_usage SET prompt_tokens = prompt_tokens - ?"
                    " WHERE date = ?", (_A, _tp))
                conn.execute(
                    "UPDATE daily_usage SET prompt_tokens = prompt_tokens + ?"
                    " WHERE date = ?", (_A, _tn))
                conn.execute(
                    "UPDATE daily_usage_by_source"
                    " SET prompt_tokens = prompt_tokens - ?"
                    " WHERE date = ? AND provider = ? AND server_id = ?",
                    (_A, _tp, _prov, _sid))
                conn.execute(
                    "UPDATE daily_usage_by_source"
                    " SET prompt_tokens = prompt_tokens + ?"
                    " WHERE date = ? AND provider = ? AND server_id = ?",
                    (_A, _tn, _prov, _sid))
            conn.execute("DELETE FROM state WHERE metric_name IN (?, ?)",
                         (_p[3], _n[3]))
            conn.execute(
                "DELETE FROM strata_recon_pending WHERE id = ?", (_cid,))
            repaired += 1
            _src_repaired += 1
        _leftover = len(_credits) - _src_repaired
        _akey = f"strata:recon:legacy_anomaly:{_prov}:{_sid}"
        if _leftover > 0:
            conn.execute(
                "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                " ON CONFLICT(metric_name) DO UPDATE SET value = excluded.value",
                (_akey, float(_leftover)))
            anomalies += 1
        else:
            # 全部修复——删除 v15 可能留下的陈旧标记
            conn.execute("DELETE FROM state WHERE metric_name = ?", (_akey,))
    if repaired or anomalies:
        logger.info("v15->v16 迟到结算补修：%d 处三元组已修复（epoch 校验），"
                    "%d 个服务仍有残余贷方", repaired, anomalies)
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps(
                {"from": 15, "to": 16, "settle_repaired_v16": repaired,
                 "settle_anomaly_sources_v16": anomalies})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


def _migrate_v8_to_v9(conn: sqlite3.Connection) -> None:
    """
    v8 -> v9（1.3.7 S6）：清理 data_gaps 历史重复行。

    1.3.7 之前 gpu_collector.energy_deltas 对**每个 GPU** 各记一行采样断档；
    多 GPU 机器同一次系统暂停会在 data_gaps 产生 start/end/reason 完全相同
    的多行（历史页"重复缺口"观感 + gap_count 被 GPU 数倍乘）。写侧已按
    重叠窗口去重（gpu_collector），本迁移删除既有**完全重复**行
    （同 source+start+end+reason 只保留最小 id）——只删完全重复，
    不同来源（gpu/llama/strata）或不同窗口的记录原样保留。
    """
    dup = conn.execute(
        "SELECT COUNT(*) FROM data_gaps WHERE id NOT IN ("
        "SELECT MIN(id) FROM data_gaps "
        "GROUP BY source, start_timestamp, end_timestamp, reason)"
    ).fetchone()[0]
    if dup:
        conn.execute(
            "DELETE FROM data_gaps WHERE id NOT IN ("
            "SELECT MIN(id) FROM data_gaps "
            "GROUP BY source, start_timestamp, end_timestamp, reason)"
        )
        logger.info("data_gaps 去重迁移：删除 %d 条完全重复行", dup)
    try:
        conn.execute(
            "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
            "VALUES(?, 'migration', 'info', 'database', ?)",
            (int(time.time()), _json_dumps({"from": 8, "to": 9, "gap_rows_removed": int(dup)})),
        )
    except Exception:
        logger.warning("写入 migration 事件失败（不影响迁移本身）", exc_info=True)


# 数据库版本 -> 迁移函数（执行后库从该版本升到 version+1）
_MIGRATIONS: dict[int, object] = {
    1: _migrate_v1_to_v2,
    2: _migrate_v2_to_v3,
    3: _migrate_v3_to_v4,
    4: _migrate_v4_to_v5,
    5: _migrate_v5_to_v6,
    6: _migrate_v6_to_v7,
    7: _migrate_v7_to_v8,
    8: _migrate_v8_to_v9,
    9: _migrate_v9_to_v10,
    10: _migrate_v10_to_v11,
    11: _migrate_v11_to_v12,
    12: _migrate_v12_to_v13,
    13: _migrate_v13_to_v14,
    14: _migrate_v14_to_v15,
    15: _migrate_v15_to_v16,
}


def local_date(now: float | None = None) -> str:
    """本机系统日期 YYYY-MM-DD（daily_usage 的归集依据；now 为 Unix 秒，默认当前时刻）。"""
    if now is None:
        return datetime.now().strftime("%Y-%m-%d")
    return datetime.fromtimestamp(now).strftime("%Y-%m-%d")


def _num(value):
    """None 原样返回；整数值的 float 转 int（展示干净）；其余保持 float。"""
    if value is None:
        return None
    f = float(value)
    if f == f and f not in (float("inf"), float("-inf")) and f.is_integer():
        return int(f)
    return f


def _json_dumps(obj) -> str:
    """事件/缺口 details 的 JSON 序列化（紧凑、非 ASCII 不转义、异常兜底 "{}"）。"""
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return "{}"


def _json_loads(text: str | None) -> dict:
    """details_json 反序列化（None/损坏 -> {}；只接受 dict）。"""
    if not text:
        return {}
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


class Database:
    """SQLite 封装。单连接（同一线程使用），所有写入在单个事务内完成。"""

    def __init__(
        self,
        path: str | os.PathLike,
        wal: bool = True,
        retention_seconds: float | None = None,
        pre_migration_backup_dir: str | os.PathLike | None = None,
    ) -> None:
        self.path = str(path)
        self._wal = wal
        # Phase 12：schema 迁移前的自动快照目录（None = 跳过 pre-migration backup，
        # 例如测试/浏览器模式；生产入口 desktop.py 传入 %LOCALAPPDATA%\LlamaMonitor\backups）。
        # pre_migration_*.db 属于特殊恢复点，不参与 automatic backup 轮换。
        self._pre_migration_backup_dir = (
            str(pre_migration_backup_dir) if pre_migration_backup_dir is not None else None
        )
        # live_samples 保留时长：来自配置 collector.live_retention_hours（None -> 默认 48h）
        self.retention_seconds = (
            LIVE_SAMPLE_RETENTION_SECONDS if retention_seconds is None else retention_seconds
        )
        self._conn: sqlite3.Connection | None = None
        # 写锁：所有写操作（采集落盘 / 清理 / 重置 / 备份）串行化。
        # 生产环境所有 DB 访问都在事件循环线程（单线程不变量），
        # 该锁使这一约束显式化，并防止未来多线程误用。
        self._write_lock = threading.Lock()
        # Phase 11：数据库健康状态（quick_check 之后由外部 set_health 更新）。
        # healthy=正常；warning=可用但有隐患（如 journal_mode 非 WAL）；
        # corrupt=quick_check 失败（禁止修改类写，只读尽量可用）；
        # unavailable=连连接/读取都失败。
        self._health = DB_HEALTH_HEALTHY
        self._health_detail: str | None = None
        self.journal_mode: str | None = None  # 实际 journal_mode（不假设 WAL 一定成功）
        # PERF（1.5.0 D5）：live_samples **全量**（hours=None）增量缓存。
        # _live_all_cache 为物化结果（timestamp 升序）；_live_cache_rowid 为已加载的
        # 最大 rowid（增量水位）。get_live_samples(hours=None)：未缓存时全量加载；
        # 命中时只追加 rowid > 水位的行（索引扫描，通常 0 行）。apply_sample 的写入
        # 不再失效缓存；仅 clear/reset 失效水位（见 _invalidate_live_cache）。
        self._live_all_cache: list[dict] | None = None
        self._live_cache_rowid: int = -1
        # D7：内联保留清理上次执行时刻（每表独立）；至多每 _PRUNE_MIN_INTERVAL_SECONDS 一次
        self._live_prune_at: float = 0.0
        self._gpu_prune_at: float = 0.0
        self._system_prune_at: float = 0.0
        # D4：perf 写入版本号——perf_requests / 配置档案 / 配置事件 / perf 清理写入
        # 成功后递增；/api/perf/stats 按（参数, 版本）缓存，写入即失效。
        self._perf_write_version: int = 0

    @property
    def health(self) -> str:
        return self._health

    @property
    def health_detail(self) -> str | None:
        return self._health_detail

    def set_health(self, status: str, detail: str | None = None) -> None:
        """更新健康状态（status 必须是已知值之一）。"""
        if status not in (
            DB_HEALTH_HEALTHY, DB_HEALTH_WARNING, DB_HEALTH_CORRUPT,
            DB_HEALTH_UNAVAILABLE, DB_HEALTH_INCOMPATIBLE,
        ):
            raise ValueError(f"unknown database health status: {status!r}")
        self._health = status
        self._health_detail = detail

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            # Phase 12：打开前记录"已有数据"状态（pre-migration backup 判定用）
            try:
                self._pre_existing_bytes = os.path.getsize(self.path)
            except OSError:
                self._pre_existing_bytes = 0
            # §12-R2：check_same_thread=False——生产单事件循环线程（见上方写锁
            # 注释，写由 _write_lock 串行化），但 TestClient 的 ASGI 跑在独立
            # 线程，会复用主线程创建的缓存连接（如 reset_statistics），需放开
            # 线程亲和；sqlite 序列化模式 + WAL 下并发读安全。
            conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000.0,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # Phase 11：busy_timeout 显式设置（connect 的 timeout 参数已覆盖，
            # 这里再设一次 PRAGMA 使意图明确；短暂锁等待 5s 而非立即失败，但不无限重试）
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS};")
            try:
                db_version = conn.execute("PRAGMA user_version").fetchone()[0]
            except sqlite3.DatabaseError:
                db_version = 0
            if db_version > CURRENT_SCHEMA_VERSION:
                # Phase 12 降级保护：数据库由**更新**的 LlamaMonitor 版本创建。
                # 绝不建表 / 迁移 / 降低 schema：切换到只读连接，健康=incompatible
                # （protective mode：只读展示，停止修改类写）。
                logger.error(
                    "Database user_version=%d 高于本程序支持的 %d（由更新版本创建）："
                    "进入只读 incompatible 模式（不迁移、不写入）",
                    db_version, CURRENT_SCHEMA_VERSION,
                )
                conn.close()
                # 只读连接：file URI；读取 WAL 库时 SQLite 会自动包含已存在的
                # -wal/-shm 内容。AUDIT-SEC-016：路径 percent-encode（用户数据库路径
                # 可含空格/中文/特殊字符，裸 file:C:/... 遇到空格/引号等会解析失败
                # 或被误解，导致降级保护路径本身打不开库）。
                uri = _readonly_file_uri(self.path)
                conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0,
                                       check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS};")
                self._health = DB_HEALTH_INCOMPATIBLE
                self._health_detail = (
                    f"database schema v{db_version} is newer than this app "
                    f"(supports v{CURRENT_SCHEMA_VERSION}); opened read-only"
                )
                try:
                    self.journal_mode = (conn.execute("PRAGMA journal_mode;").fetchone() or [None])[0]
                except sqlite3.DatabaseError:
                    self.journal_mode = None
                self._conn = conn
                return conn
            try:
                # 1) 确保 v1 基础表存在（新建库或 legacy 库都适用，IF NOT EXISTS 不碰旧数据）
                # 2) 逐版本 schema migration（legacy 库先标记 v1 再升 v3）
                # 1.6 风险4：首次建表/迁移也纳入有限重试——新建库瞬间撞上其它
                # 进程的写事务（双实例同库/备份持锁）时，busy_timeout 耗尽即抛
                # "database is locked"；此前该块在 _tx_with_retry 边界之外，一次
                # 失败就让本次启动库不可用。与写事务同边界重试（TX_RETRY_DELAYS）；
                # 重跑安全：IF NOT EXISTS 幂等 + migration 由 user_version 门控。
                lock_exc: Exception | None = None
                for _attempt, _delay in enumerate((0.0, *TX_RETRY_DELAYS)):
                    if _delay:
                        time.sleep(_delay)
                    try:
                        conn.executescript(_SCHEMA_V1)
                        self._migrate(conn)
                        lock_exc = None
                        break
                    except sqlite3.OperationalError as exc:
                        msg = str(exc).lower()
                        if ("database is locked" in msg) or ("busy" in msg):
                            lock_exc = exc
                            continue
                        raise
                if lock_exc is not None:
                    logger.error(
                        "首次建表/迁移重试 %d 次后仍失败（数据库被其它进程锁定）: %r",
                        len(TX_RETRY_DELAYS), lock_exc,
                    )
                    raise lock_exc
            except Exception:
                # migration 失败：释放连接（不留下打开的文件句柄），异常向上传播
                conn.close()
                raise
            if self._wal:
                # 不假设返回值就是 WAL：读回实际 journal_mode 并写日志
                conn.execute("PRAGMA journal_mode=WAL;")
            self.journal_mode = (conn.execute("PRAGMA journal_mode;").fetchone() or [None])[0]
            jm = (self.journal_mode or "").lower()
            if self._wal and jm != "wal":
                logger.warning("Database journal mode 期望 wal，实际 %r（继续可用模式）", self.journal_mode)
            else:
                logger.info("Database journal mode: %s", self.journal_mode)
            self._conn = conn
        return self._conn

    def quick_check(self) -> tuple[bool, str | None]:
        """
        PRAGMA quick_check（比完整 integrity_check 快，适合每次启动跑一次）。
        返回 (ok, detail)：ok=True 表示返回 'ok'；否则 detail 为首条失败信息。
        **不自动删除/重建数据库**——损坏只上报健康状态，由上层决定是否保护模式。
        """
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA quick_check;").fetchone()
            result = row[0] if row else None
        except sqlite3.DatabaseError as exc:
            return False, str(exc)
        if result == "ok":
            return True, None
        return False, str(result)

    def quick_check_threadsafe(self) -> tuple[bool, str | None]:
        """
        AUDIT-1.1.1 PERF-1111-002：线程安全的 quick_check（供 API 经
        asyncio.to_thread 调用，不阻塞事件循环）。

        与 backup.py 同模式：在**调用线程内新建独立连接**做只读检查，绝不跨线程
        复用主连接（sqlite3 默认 check_same_thread=True）。独立连接打开 WAL 库时
        自动包含已存在的 -wal/-shm 内容，读到的是当前一致状态。
        健康状态更新在主连接线程（端点）完成，这里只返回结果。
        """
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000.0)
        try:
            row = conn.execute("PRAGMA quick_check;").fetchone()
            result = row[0] if row else None
        except sqlite3.DatabaseError as exc:
            return False, str(exc)
        finally:
            conn.close()
        if result == "ok":
            return True, None
        return False, str(result)

    def clear_live_samples_threadsafe(self, vacuum: bool = True) -> int:
        """
        AUDIT-1.1.1 PERF-1111-012：线程安全的"清空实时历史"（DELETE live/gpu
        + 可选 VACUUM），供 clear-live API 经 asyncio.to_thread 调用，不阻塞
        事件循环。

        - DELETE 在调用线程新建的独立连接上执行（busy_timeout 覆盖锁等待），
          与主连接写操作由 SQLite 锁 + busy_timeout 协调（WAL 下读不阻塞）；
        - VACUUM 在独立连接上执行，持 _write_lock 与其他写操作串行化；
          VACUUM 不能在事务内执行，放独立连接最干净（与 backup.py 同模式）。
        """
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000.0)
        try:
            with conn:
                deleted = conn.execute("DELETE FROM live_samples").rowcount
                deleted += conn.execute("DELETE FROM gpu_samples").rowcount
        finally:
            conn.close()
        self._invalidate_live_cache()
        if vacuum:
            self.vacuum_threadsafe()
        return deleted

    def vacuum_threadsafe(self) -> None:
        """
        AUDIT-1.1.1 PERF-1111-012：线程安全的 VACUUM（供 clear-live 经
        asyncio.to_thread 调用，不阻塞事件循环）。

        在调用线程内新建独立连接执行 VACUUM（不能在事务内），持 _write_lock 与
        其他写操作串行化（VACUUM 需独占写，避免与并发写竞争）。WAL 模式下
        读不被阻塞，采集继续。VACUUM 只收缩文件，不丢数据；失败由调用方兜底。
        """
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000.0)
        try:
            with self._write_lock:
                conn.execute("VACUUM")
        finally:
            conn.close()

    def checkpoint(self, mode: str = "PASSIVE") -> None:
        """
        PRAGMA wal_checkpoint（默认 PASSIVE）。
        用于 graceful shutdown / 手动备份前后让 WAL 落盘；**不用 TRUNCATE** 做高频操作。
        失败只 WARNING（不影响数据）。
        """
        if self._conn is None:
            return
        try:
            self._conn.execute(f"PRAGMA wal_checkpoint({mode});")
        except sqlite3.DatabaseError as exc:
            logger.warning("wal_checkpoint(%s) 失败（不影响数据）: %r", mode, exc)

    def _tx_with_retry(self, fn, *, what: str):
        """
        在有限重试下执行一个写事务 `fn(conn)`（fn 内自己 `with conn:` 开事务）。
        只对 SQLITE_BUSY / 'database is locked' 重试（3 次，50/100/200ms）；
        其他异常立即抛出。最终失败抛最后一次异常（调用方负责记录 + 本轮不更新 baseline）。
        """
        last: Exception | None = None
        for attempt, delay in enumerate((0.0, *TX_RETRY_DELAYS)):
            if delay:
                time.sleep(delay)
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("database is locked" in msg) or ("busy" in msg):
                    last = exc
                    continue
                raise
        assert last is not None
        logger.error("写事务 %r 重试 %d 次后仍失败（本轮不更新 baseline，下轮重算）: %r",
                     what, len(TX_RETRY_DELAYS), last)
        raise last

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """
        把数据库从当前 user_version 迁移到 CURRENT_SCHEMA_VERSION。

        - user_version=0：新建库或 Phase 8 legacy 库（表已由 _SCHEMA_V1 就位）——
          先标记为 1，再继续逐级迁移。legacy 库的 daily_usage / live_samples /
          state 数据全部原样保留，不删除、不重建；
        - 每个 migration 在独立事务内执行：失败整体回滚 + ERROR 日志，
          下次启动从同一版本重试（migration 均为幂等语句）；
        - 成功后设置 PRAGMA user_version（放在事务外，避免回滚歧义）。
        """
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            conn.execute("PRAGMA user_version = 1")
            version = 1
            logger.debug("Schema: 标记为基础版本 1（新建库或 Phase 8 legacy 库）")
        if version < CURRENT_SCHEMA_VERSION and self._pre_migration_backup_needed(version):
            # Phase 12：schema 迁移前自动快照（SQLite Backup API + quick_check 验证）。
            # 失败 -> 不继续迁移，进入 incompatible 保护状态（只读、停止写入）；
            # 数据库保持旧版本原样，下次启动（或修复后备份目录问题）会重试。
            if not self._pre_migration_backup(conn, version, CURRENT_SCHEMA_VERSION):
                self.set_health(
                    DB_HEALTH_INCOMPATIBLE,
                    f"pre-migration backup failed before v{version}->v{CURRENT_SCHEMA_VERSION}; "
                    "migration skipped, database kept at v" + str(version) + " (read-only)",
                )
                logger.error(
                    "pre-migration backup 失败：放弃 schema migration v%d->v%d，"
                    "进入只读保护状态（数据库保持 v%d 原样）",
                    version, CURRENT_SCHEMA_VERSION, version,
                )
                return
        while version < CURRENT_SCHEMA_VERSION:
            migrate = _MIGRATIONS.get(version)
            if migrate is None:
                raise RuntimeError(f"未知的 schema 版本 {version}（当前支持到 {CURRENT_SCHEMA_VERSION}）")
            try:
                with conn:  # 事务：任一条目失败 -> 整体回滚
                    migrate(conn)
            except Exception as exc:
                logger.error("Schema migration %d -> %d 失败（已回滚，下次启动重试）: %r", version, version + 1, exc)
                raise
            conn.execute(f"PRAGMA user_version = {version + 1}")
            logger.info("Schema migration %d -> %d 完成", version, version + 1)
            version += 1

    def _pre_migration_backup_needed(self, version: int) -> bool:
        """
        是否需要 pre-migration backup（Phase 12）：
        - 未配置备份目录（测试/浏览器模式）-> 不需要（直接迁移）；
        - 打开前文件已存在且非空（既有库 / legacy 库，有真实数据要保护）-> 需要；
        - 全新空库（文件此前不存在或 0 字节）-> 不需要。
        """
        if not self._pre_migration_backup_dir:
            return False
        return getattr(self, "_pre_existing_bytes", 0) > 0

    def _pre_migration_backup(
        self, conn: sqlite3.Connection, old_version: int, new_version: int
    ) -> bool:
        """
        Schema 迁移前自动快照（Phase 12）：
        - 文件名 `pre_migration_v{old}_to_v{new}_{YYYYmmdd_HHMMSS}.db`，
          放在备份目录（%LOCALAPPDATA%\\LlamaMonitor\\backups）；
        - 用 SQLite Backup API（对当前活连接做一致性快照，WAL 安全，不是文件复制）；
        - 对**备份文件本身** quick_check 验证；
        - 特殊恢复点：不参与 automatic backup 的 keep_count 轮换（前缀不同）。
        失败返回 False（调用方应放弃本次迁移）。
        """
        stamp = time.strftime("%Y%m%d_%H%M%S")
        dest = Path(self._pre_migration_backup_dir) / (
            f"pre_migration_v{old_version}_to_v{new_version}_{stamp}.db"
        )
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dst = sqlite3.connect(str(dest))
            try:
                conn.backup(dst)  # SQLite Backup API：一致性快照
            finally:
                dst.close()
            check = sqlite3.connect(str(dest))
            try:
                ok = (check.execute("PRAGMA quick_check").fetchone() or [None])[0] == "ok"
            finally:
                check.close()
            if not ok:
                with contextlib.suppress(OSError):
                    dest.unlink()
                logger.error("pre-migration backup 文件验证失败（quick_check 非 ok）: %s", dest)
                return False
            logger.info("Pre-migration backup 完成: %s", dest)
            return True
        except Exception as exc:
            logger.error("pre-migration backup 失败: %r", exc)
            with contextlib.suppress(OSError):
                if dest.exists():
                    dest.unlink()
            return False

    def ensure_migrated(self) -> None:
        """
        在当前连接上（重新）执行 schema migration（Phase 12）。
        供 check-database 端点在 quick_check 通过后重试"被放弃的迁移"
        （例如 pre-migration backup 上次失败，修复备份目录后重试）。
        已是最新/更高版本时是 no-op。
        """
        conn = self._connect()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < CURRENT_SCHEMA_VERSION:
            self._migrate(conn)

    def get_schema_version(self) -> int:
        """当前数据库 schema 版本（PRAGMA user_version）。"""
        return self._connect().execute("PRAGMA user_version").fetchone()[0]

    def get_today_logical_tokens(self) -> int:
        """
        今日 Logical Tokens（prompt+cached+output，与 Dashboard/托盘同一口径）。
        单行主键查询；必须在事件循环线程调用（单连接不变量）。
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT prompt_tokens + cached_tokens + output_tokens AS t "
            "FROM daily_usage WHERE date = ?",
            (local_date(),),
        ).fetchone()
        return int(row["t"] or 0) if row else 0

    # ---------- 读取 ----------

    def get_state(self) -> dict[str, float]:
        """上一次保存的 Counter：{指标全名: 值}。"""
        conn = self._connect()
        rows = conn.execute("SELECT metric_name, value FROM state").fetchall()
        return {row["metric_name"]: row["value"] for row in rows}

    def get_summary_aggregates(self, today_str: str, month_key: str) -> dict:
        """
        1.5.0 D6：一条 SQL 条件聚合给出 /api/summary 的今日/本月/累计 Token 和。

        替代旧实现「全量物化 daily_usage 行再在 Python 里三次求和」——
        /api/summary 每轮轮询都取，长期运行后行数随使用年限线性增长。
        归属规则与旧实现完全同源：today = date 等值、本月 = 'YYYY-MM' 前缀
        （'YYYY-MM-DD' 日期下等价 LIKE 'YYYY-MM-%'）、累计 = 全表；NULL 按 0
        （与旧实现 `or 0` 一致）。
        返回 {"today"|"month"|"total": {prompt_tokens, cached_tokens, output_tokens}}。
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN date = ? THEN prompt_tokens END), 0), "
            "COALESCE(SUM(CASE WHEN date = ? THEN cached_tokens END), 0), "
            "COALESCE(SUM(CASE WHEN date = ? THEN output_tokens END), 0), "
            "COALESCE(SUM(CASE WHEN date LIKE ? THEN prompt_tokens END), 0), "
            "COALESCE(SUM(CASE WHEN date LIKE ? THEN cached_tokens END), 0), "
            "COALESCE(SUM(CASE WHEN date LIKE ? THEN output_tokens END), 0), "
            "COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(cached_tokens), 0), "
            "COALESCE(SUM(output_tokens), 0) FROM daily_usage",
            (today_str, today_str, today_str,
             month_key + "-%", month_key + "-%", month_key + "-%"),
        ).fetchone()
        return {
            "today": {"prompt_tokens": row[0], "cached_tokens": row[1],
                      "output_tokens": row[2]},
            "month": {"prompt_tokens": row[3], "cached_tokens": row[4],
                      "output_tokens": row[5]},
            "total": {"prompt_tokens": row[6], "cached_tokens": row[7],
                      "output_tokens": row[8]},
        }

    def get_daily_usage(self, days: int | None = None) -> list[dict]:
        """按日期升序返回每日汇总；days=N 时只取最近 N 天。"""
        conn = self._connect()
        sql = (
            "SELECT date, prompt_tokens, cached_tokens, output_tokens, draft_tokens, "
            "accepted_tokens, prompt_seconds, predicted_seconds, draft_sequences FROM daily_usage"
        )
        if days is not None:
            rows = conn.execute(sql + " ORDER BY date DESC LIMIT ?", (days,)).fetchall()
            rows = list(reversed(rows))
        else:
            rows = conn.execute(sql + " ORDER BY date ASC").fetchall()
        return [dict(row) for row in rows]

    def get_daily_usage_by_source(self, days: int | None = None) -> list[dict]:
        """
        来源级每日明细（1.3.0，按 date 升序；含 provider/server_id）。

        与 get_daily_usage 的关系：本表是**来源明细**，daily_usage 是
        **统一汇总**——页面上二选一展示，严禁相加（避免双重计数）。
        升级前的旧历史不在本表（来源不可恢复），属预期行为。
        """
        conn = self._connect()
        sql = (
            "SELECT date, provider, server_id, prompt_tokens, cached_tokens, "
            "output_tokens, draft_tokens, accepted_tokens, prompt_seconds, "
            "predicted_seconds, draft_sequences FROM daily_usage_by_source"
        )
        if days is not None:
            rows = conn.execute(
                sql + " ORDER BY date DESC, provider, server_id LIMIT ?", (days,)
            ).fetchall()
            rows = list(reversed(rows))
        else:
            rows = conn.execute(
                sql + " ORDER BY date ASC, provider, server_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def _invalidate_live_cache(self) -> None:
        """
        重置全量缓存（clear/reset 等整表删除后调用——rowid 水位失效）。

        1.5.0 D5：apply_sample 不再调用——新行经 rowid 水位增量追加；内联保留
        清理（只删头部过期行）由 apply_sample 提交后的缓存头部裁剪处理。
        """
        self._live_all_cache = None
        self._live_cache_rowid = -1

    def get_live_samples(self, hours: float | None = 48.0) -> list[dict]:
        """
        按 timestamp 升序返回 live_samples。

        hours=None 返回全部行；否则只返回最近 hours 小时内（基于系统当前时间）。

        hours=None 走增量缓存（1.5.0 D5）：首次访问全量加载；后续调用只按
        rowid 水位增量追加新行（INSERT 的 rowid 单调递增，通常 0-1 行/次，索引
        扫描），并返回**同一 list 对象**——突发读取（进入用量页并发触发
        /api/daily、/api/usage-summary、/api/today-hourly）共享一次物化。
        apply_sample 不再失效缓存；仅 clear/reset 失效水位（下次访问全量重载）。
        hours 为具体值时走带 WHERE 的查询（最近 N 小时），不缓存。
        """
        if hours is None:
            conn = self._connect()
            cached = self._live_all_cache
            if cached is None:
                rows = conn.execute(
                    "SELECT * FROM live_samples ORDER BY timestamp ASC").fetchall()
                out = [dict(row) for row in rows]
                mx = conn.execute("SELECT MAX(rowid) FROM live_samples").fetchone()[0]
                self._live_all_cache = out
                self._live_cache_rowid = int(mx) if mx is not None else -1
                return out
            new_rows = conn.execute(
                "SELECT * FROM live_samples WHERE rowid > ? ORDER BY rowid ASC",
                (self._live_cache_rowid,),
            ).fetchall()
            if new_rows:
                cached.extend(dict(row) for row in new_rows)
                mx = conn.execute(
                    "SELECT MAX(rowid) FROM live_samples").fetchone()[0]
                self._live_cache_rowid = int(mx) if mx is not None else -1
                # 新行通常 timestamp 递增；乱序回填（如手工插入旧样本）会破坏
                # timestamp 升序契约——检测到违例即整体重排（正常路径 O(n) 扫描，
                # 仍远小于旧设计的全量重载）
                if any(cached[i]["timestamp"] < cached[i - 1]["timestamp"]
                       for i in range(1, len(cached))):
                    cached.sort(key=lambda s: s["timestamp"])
            return cached
        conn = self._connect()
        rows = conn.execute(
            "SELECT * FROM live_samples WHERE timestamp >= ? ORDER BY timestamp ASC",
            (time.time() - hours * 3600,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_live_samples_day(self, date: str) -> list[dict]:
        """
        1.5.0 D1：指定自然日的 live_samples（timestamp 升序，SQL 范围扫描）。

        日界与 daily_usage 归集同规则（本地 strptime -> timestamp()，次日界
        timedelta(days=1)，DST 回拨日不漏）；走 idx_live_samples_timestamp
        索引——/api/today-hourly 从「hours=None 全量取回再 Python 按日过滤」
        改为只取当天行（物化量约减半，且不触碰 D5 全量缓存对象）。
        """
        start_dt = datetime.strptime(date, "%Y-%m-%d")
        start_ts = start_dt.timestamp()
        end_ts = (start_dt + timedelta(days=1)).timestamp()
        conn = self._connect()
        rows = conn.execute(
            "SELECT * FROM live_samples WHERE timestamp >= ? AND timestamp < ? "
            "ORDER BY timestamp ASC",
            (start_ts, end_ts),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_hourly_business(self, date: str) -> list[dict]:
        """§12-R5 节五：Strata 业务时间小时聚合 = 请求归属（开始时间）+ 未归属
        delta（按采集小时保留）。守恒：sum(hours) == daily_usage[date]。
        - 已入账请求按 start_ts 小时归桶，计 booked_prompt/cached/output（实际
          归属量，与 daily_usage 归属一致；部分入账时 ≠ 终值 claim）；
        - 未归属余额直接读 unattr 账本（键后缀 {date}:{hour}:{field}，
          rsplit(":", 3) 提取，跨 epoch/服务求和），**按原始采集小时保留**
          ——节五：空闲小时不再把余额漂移到当日最后采集小时；
          账本构造恒等式 daily[date] = ΣR(开始于 date) + Σunattr[date]。
        桶结构与 live_samples 口径同构（prompt=新计算、cached=复用、output、
        compute=prompt+output、logical=prompt+cached+output）。"""
        start_dt = datetime.strptime(date, "%Y-%m-%d")
        start_ts = start_dt.timestamp()
        end_ts = (start_dt + timedelta(days=1)).timestamp()
        conn = self._connect()
        buckets: dict[int, dict] = {}

        def _bucket(h: int) -> dict:
            b = buckets.get(h)
            if b is None:
                b = buckets[h] = {"hour": h, "logical_tokens": 0,
                                  "compute_tokens": 0, "cached_tokens": 0,
                                  "prompt_tokens": 0, "output_tokens": 0}
            return b

        def _add(h: int, p: int, c: int, o: int) -> None:
            b = _bucket(h)
            b["prompt_tokens"] += p
            b["cached_tokens"] += c
            b["output_tokens"] += o
            b["compute_tokens"] += p + o
            b["logical_tokens"] += p + c + o

        for r in conn.execute(
                "SELECT start_ts, booked_prompt, booked_cached, booked_output"
                " FROM strata_booked_requests"
                " WHERE start_ts >= ? AND start_ts < ?",
                (start_ts, end_ts)).fetchall():
            h = datetime.fromtimestamp(r["start_ts"]).hour
            _add(h, int(r["booked_prompt"] or 0), int(r["booked_cached"] or 0),
                 int(r["booked_output"] or 0))
        # 未归属余额：按采集小时读 unattr 账本（键后缀 {date}:{hour}:{field}，
        # rsplit(":", 3) 提取日期/小时/字段；跨 epoch/服务求和 = 当日总余额）。
        # 节五：余额留在原始采集小时，不随空闲漂移。
        for row in conn.execute(
                "SELECT metric_name, value FROM state"
                " WHERE metric_name LIKE 'strata:recon:unattr:%'").fetchall():
            _parts = row["metric_name"].rsplit(":", 3)
            if len(_parts) != 4 or _parts[1] != date:
                continue
            try:
                h = int(_parts[2])
            except ValueError:
                continue
            v = float(row["value"])
            # §1.6.1：非正余额参与聚合——旧版（≤1.6.0）跨小时/午夜错位产生的
            # 负 unattr 键必须计入，sum(hours)==daily 守恒才对（v1.6.1 起净额锚
            # + 修正落回原始桶，正常路径不再产生负余额；此处为升级路径兜底）。
            if abs(v) <= 1e-9:
                continue
            _f = _parts[3]
            if _f == "prompt_tokens":
                _add(h, int(v), 0, 0)
            elif _f == "cached_tokens":
                _add(h, 0, int(v), 0)
            elif _f == "output_tokens":
                _add(h, 0, 0, int(v))
        return [buckets[h] for h in sorted(buckets)]

    def get_day_sample_bounds(self, date: str) -> tuple[float | None, float | None]:
        """
        AUDIT-DB-003（同类扩展）：指定自然日的**首个/末个** live_sample 时间戳。

        走 idx_live_samples_timestamp 范围扫描（当天行数 = 采样数，~1.7万行/天上限），
        供 /api/data/quality 每次轮询使用——原实现每次轮询都取**全部** live_samples
        （48h 保留 = ~3.4万行）再在 Python 里按 local_date 过滤。
        边界用本地日期（与 daily_usage 归集完全同规则）；次日边界用
        timedelta(days=1)（DST 回拨日 25h 不漏，同 AUDIT-ASYNC-006）。
        当天无样本时返回 (None, None)。
        """
        start_dt = datetime.strptime(date, "%Y-%m-%d")
        start_ts = start_dt.timestamp()
        end_ts = (start_dt + timedelta(days=1)).timestamp()
        conn = self._connect()
        first = conn.execute(
            "SELECT timestamp FROM live_samples WHERE timestamp >= ? AND timestamp < ? "
            "ORDER BY timestamp ASC LIMIT 1",
            (start_ts, end_ts),
        ).fetchone()
        last = conn.execute(
            "SELECT timestamp FROM live_samples WHERE timestamp >= ? AND timestamp < ? "
            "ORDER BY timestamp DESC LIMIT 1",
            (start_ts, end_ts),
        ).fetchone()
        return (first[0] if first else None, last[0] if last else None)

    def get_mtp_position_daily(self, date: str, days: int | None = None) -> dict[str, int]:
        """
        per-position 接受数：{position: accepted_tokens}。

        不传 days 时查单日（date）；传 days=N 时对最近 N 个自然日
        [date-(N-1)天, date] 求和（1.5.0 B6：MTP 范围控制整个 Section，
        位置图与 summary 必须同窗——旧实现逐日循环求和，语义等价但 N 次
        查询；这里一次 SQL 完成）。服务器不提供 position 数据（或窗口内
        尚无增量）时返回空 dict。
        """
        conn = self._connect()
        if days is None:
            rows = conn.execute(
                "SELECT position, accepted_tokens FROM mtp_position_daily WHERE date = ?",
                (date,),
            ).fetchall()
        else:
            n = max(1, int(days))
            end = datetime.strptime(date, "%Y-%m-%d")
            start = (end - timedelta(days=n - 1)).strftime("%Y-%m-%d")
            rows = conn.execute(
                "SELECT position, SUM(accepted_tokens) AS accepted_tokens "
                "FROM mtp_position_daily WHERE date BETWEEN ? AND ? "
                "GROUP BY position",
                (start, date),
            ).fetchall()
        return {row["position"]: row["accepted_tokens"] for row in rows}

    def get_latest_live_sample(self) -> dict | None:
        """最近一条 live_sample（按插入顺序）；尚无任何采样时返回 None。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM live_samples ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    # ---------- 写入（单事务） ----------

    def get_recon_pending(self, provider: str, server_id: str,
                          now: float | None = None) -> list[dict]:
        """§12-R2 ③：该来源的待对账账本条目（按 id FIFO）。

        now 非 None → 先惰性清理过期条目（expires_at <= now）再查询——账本
        有界，过期借/贷方退出不再参与匹配（不得被数天后的无关修正冲减）。
        """
        conn = self._connect()
        if now is not None:
            expired = conn.execute(
                "SELECT amount FROM strata_recon_pending"
                " WHERE provider = ? AND server_id = ?"
                " AND expires_at IS NOT NULL AND expires_at <= ?",
                (provider, server_id, float(now))).fetchall()
            if expired:
                conn.execute(
                    "DELETE FROM strata_recon_pending"
                    " WHERE provider = ? AND server_id = ?"
                    " AND expires_at IS NOT NULL AND expires_at <= ?",
                    (provider, server_id, float(now)))
                # §12-R2 守恒：被清退的贷方（从未匹配到借方的负额）没有进入
                # 任何日期桶——恰是 unattributed 的语义；被清退的借方已入账
                # daily（勿补）。缺了这一步，Σdaily=ΣS+Σunattr−Σcredits 会被
                # Σ|被清退贷方| 撕开缺口（随机化守恒测试 seed_7/42 实证）。
                purged_credit = sum(abs(float(r["amount"])) for r in expired
                                    if float(r["amount"]) < 0)
                if purged_credit > 0:
                    ukey = f"strata:recon:unattributed:{server_id}"
                    conn.execute(
                        "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                        " ON CONFLICT(metric_name) DO UPDATE"
                        " SET value = value + excluded.value",
                        (ukey, purged_credit))
        rows = conn.execute(
            "SELECT id, side, bucket_date, bucket_hour, live_row_id, amount"
            " FROM strata_recon_pending WHERE provider = ? AND server_id = ?"
            " ORDER BY id", (provider, server_id)).fetchall()
        return [dict(r) for r in rows]

    def _apply_recon(self, conn, recon: dict, live_row_id, now: float,
                     cache_updates: list | None = None) -> None:
        """§12-R2：在 apply_sample 事务内执行账本操作（同成败——回滚安全）。

        recon = {"consume": [(pending_id, new_amount)],
                 "corrections": [(bucket_date, live_row_id, provider,
                                  server_id, take)],
                 "append": [{"side", "amount", "bucket_date", "bucket_hour",
                             "live_row_id", "provider", "server_id",
                             "expires_at"}],
                 "flush_source": (provider, server_id),
                 "corrections_daily": bool}
        - corrections_daily=True（能力关，delta 路径）：修正同改 daily/by_source
          （轮一行为）；False（能力开，请求级入账）：修正只改 live 行——日期行
          由请求入账覆盖，不再被修正重建（§12-R2 ①）。
        - 修正重算 live 行 prompt_tps：仅 prompt_tps_source='delta' 且
          prompt_seconds>0 的行按净额重算（engine 行不动，§12-R2 ④）。
        - append.expires_at：结算窗口（默认 now+_SETTLE_WINDOW_SECONDS）。
        - cache_updates：收集 (live_row_id, neg) 供提交后缓存同步（回滚不执行）。
        """
        corrections_daily = bool(recon.get("corrections_daily", True))
        _epoch = recon.get("epoch")
        for pid, new_amount in recon.get("consume") or []:
            if abs(float(new_amount)) < 1e-9:
                conn.execute(
                    "DELETE FROM strata_recon_pending WHERE id = ?", (pid,))
            else:
                conn.execute(
                    "UPDATE strata_recon_pending SET amount = ? WHERE id = ?",
                    (float(new_amount), pid))
        for (bucket_date, orig_row_id, provider, server_id,
             take, *rest) in recon.get("corrections") or []:
            _bh = rest[0] if rest else None
            neg = -abs(float(take))
            # live 行：prompt_delta += neg；delta 派生 tps 按净额重算（engine 行
            # 与无秒数行不动——§12-R2 ④）
            conn.execute(
                "UPDATE live_samples SET prompt_delta = COALESCE(prompt_delta, 0) + ?,"
                " prompt_tps = CASE"
                " WHEN prompt_tps_source = 'delta' AND prompt_seconds IS NOT NULL"
                "      AND prompt_seconds > 0"
                " THEN (COALESCE(prompt_delta, 0) + ?) / prompt_seconds"
                " ELSE prompt_tps END"
                " WHERE id = ?", (neg, neg, orig_row_id))
            if cache_updates is not None:
                cache_updates.append((orig_row_id, neg))
            if corrections_daily:
                cur = conn.execute(
                    "UPDATE daily_usage SET prompt_tokens = prompt_tokens + ?"
                    " WHERE date = ?", (neg, bucket_date))
                if cur.rowcount == 0:
                    # 病态：原始日行已被清理——补一行只含本修正（Σ 不变量保持；
                    # 其余列 DEFAULT 0）
                    conn.execute(
                        "INSERT INTO daily_usage(date, prompt_tokens) VALUES(?, ?)"
                        " ON CONFLICT(date) DO UPDATE SET"
                        " prompt_tokens = prompt_tokens + excluded.prompt_tokens",
                        (bucket_date, neg))
                cur_src = conn.execute(
                    "UPDATE daily_usage_by_source SET prompt_tokens = prompt_tokens + ?"
                    " WHERE date = ? AND provider = ? AND server_id = ?",
                    (neg, bucket_date, provider, server_id))
                if cur_src.rowcount == 0:
                    conn.execute(
                        "INSERT INTO daily_usage_by_source"
                        "(date, provider, server_id, prompt_tokens) VALUES(?, ?, ?, ?)"
                        " ON CONFLICT(date, provider, server_id) DO UPDATE SET"
                        " prompt_tokens = prompt_tokens + excluded.prompt_tokens",
                        (bucket_date, provider, server_id, neg))
                # §12-R5：corrections_daily 时同步冲减 unattr prompt——daily 与
                # unattr 同步骤减，维持 daily=ΣR+unattr 不变量（hourly 读 unattr
                # 与 daily 一致；test_prompt_first_without_key）。键与 _book_requests
                # 同构（str(epoch):date:hour:field）。_bh None（贷方）跳过。
                if _epoch is not None and _bh is not None:
                    _ukey = (f"strata:recon:unattr:{provider}:{server_id}:"
                             f"{_epoch}:{bucket_date}:{_bh}:prompt_tokens")
                    conn.execute(
                        "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                        " ON CONFLICT(metric_name) DO UPDATE"
                        " SET value = value + excluded.value",
                        (_ukey, neg))
        for a in recon.get("append") or []:
            expires = a.get("expires_at")
            conn.execute(
                "INSERT INTO strata_recon_pending(side, bucket_date, bucket_hour,"
                " live_row_id, provider, server_id, amount, created_at, expires_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (a.get("side", "debit"), a.get("bucket_date"),
                 a.get("bucket_hour"), a.get("live_row_id", live_row_id),
                 a["provider"], a["server_id"], float(a["amount"]),
                 float(now),
                 float(expires) if expires is not None
                 else now + _SETTLE_WINDOW_SECONDS))
        flush = recon.get("flush_source")
        if flush:
            conn.execute(
                "DELETE FROM strata_recon_pending WHERE provider = ? AND server_id = ?",
                (flush[0], flush[1]))
        # §1.6.1 问题1：迟到修正结算——热借方过期（300s 结算窗口只是性能优化）后，
        # 未匹配修正按持久 unattr 余额（state 表，不随惰性清理退出）结算：采集日/时
        # FIFO 冲减 unattr+daily+by_source（live 行无 row_id 跳过）；unattr 也不足才
        # 挂起贷方（守恒：Σdaily = ΣS + Σunattr − Σ挂起贷方）。
        settle = recon.get("settle_unattr")
        if settle:
            _amt = float(settle.get("amount", 0.0))
            _prov = settle.get("provider")
            _sid = settle.get("server_id")
            _ep = str(settle.get("epoch"))
            if _amt > 1e-9 and _prov is not None:
                _suprefix = f"strata:recon:unattr:{_prov}:{_sid}:"
                _buckets = []
                for _row in conn.execute(
                        "SELECT metric_name, value FROM state WHERE metric_name LIKE ?",
                        (_suprefix + "%",)).fetchall():
                    _parts = _row["metric_name"][len(_suprefix):].rsplit(":", 3)
                    if len(_parts) != 4:
                        continue
                    try:
                        _epb, _d, _h, _f = (_parts[0], _parts[1],
                                            int(_parts[2]), _parts[3])
                    except ValueError:
                        continue
                    if (_epb == _ep and _f == "prompt_tokens"
                            and float(_row["value"]) > 1e-9):
                        _buckets.append((_d, _h, float(_row["value"])))
                _buckets.sort(key=lambda b: (b[0], b[1]))
                for (_d, _h, _bal) in _buckets:
                    if _amt <= 1e-9:
                        break
                    if _bal + 1e-9 < _amt:
                        # v1.7.0 ②：桶余额 < 修正额 ⇒ 对端正增量未达（缓存先
                        # 到）或已被结算——同 epoch 内修正 ≤ 其对正增量，余额
                        # 不足的小桶不可能是本次修正的对端，跳过防跨日错扣无关
                        # 桶；余量挂起贷方，等待未来正增量冲减。
                        continue
                    _take = min(_amt, _bal)
                    _amt -= _take
                    _ukey = f"{_suprefix}{_ep}:{_d}:{_h}:prompt_tokens"
                    if abs(_bal - _take) <= 1e-9:
                        conn.execute("DELETE FROM state WHERE metric_name = ?",
                                     (_ukey,))       # 归零→删除（有界账本）
                    else:
                        conn.execute(
                            "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                            " ON CONFLICT(metric_name) DO UPDATE"
                            " SET value = excluded.value", (_ukey, _bal - _take))
                    cur = conn.execute(
                        "UPDATE daily_usage SET prompt_tokens = prompt_tokens - ?"
                        " WHERE date = ?", (_take, _d))
                    if cur.rowcount == 0:
                        conn.execute(
                            "INSERT INTO daily_usage(date, prompt_tokens)"
                            " VALUES(?, ?) ON CONFLICT(date) DO UPDATE SET"
                            " prompt_tokens = prompt_tokens + excluded.prompt_tokens",
                            (_d, -_take))
                    cur_src = conn.execute(
                        "UPDATE daily_usage_by_source"
                        " SET prompt_tokens = prompt_tokens - ?"
                        " WHERE date = ? AND provider = ? AND server_id = ?",
                        (_take, _d, _prov, _sid))
                    if cur_src.rowcount == 0:
                        conn.execute(
                            "INSERT INTO daily_usage_by_source"
                            "(date, provider, server_id, prompt_tokens)"
                            " VALUES(?, ?, ?, ?) ON CONFLICT(date, provider,"
                            " server_id) DO UPDATE SET prompt_tokens ="
                            " prompt_tokens + excluded.prompt_tokens",
                            (_d, _prov, _sid, -_take))
                if _amt > 1e-9:
                    # v1.7.0 ①：挂起贷方不过期——300s 结算窗口只是借方的性能
                    # 优化（热账本有界）；贷方的对端正增量（CACHE 先到序列）
                    # 可能数小时后才到达，惰性清退会使其失去冲减对象 → END 轮
                    # +4096 全额结算（7680✗ 而非 4608）。expires_at=NULL →
                    # get_recon_pending 永不清退；由后续正增量消费，epoch 切换
                    # 时由 flush 清空（_apply_recon epoch_flush 分支）。
                    conn.execute(
                        "INSERT INTO strata_recon_pending(side, bucket_date,"
                        " bucket_hour, live_row_id, provider, server_id, amount,"
                        " created_at, expires_at) VALUES('credit', NULL, NULL,"
                        " NULL, ?, ?, ?, ?, ?)",
                        (_prov, _sid, -_amt, now, None))

    def _book_requests(self, conn, request_records: list, epoch,
                       source, now: float, daily_date: str,
                       newly_booked_keys: list,
                       delta: dict | None = None,
                       is_baseline: bool = False) -> None:
        """§12-R5：三字段独立确认/归属/待匹配（apply_sample 事务内，回滚安全）。

        delta 已由 daily_increments 按原始差额全额入账 daily_date（完整性锚，
        节五）。unattr 按 (epoch, 采集日, 采集小时, 字段) 登记已确认未归属余额
        （节三 epoch 隔离 / 节五采集小时保留）；请求按开始时间归桶，逐字段
        bookable = min(claim − booked, 同 epoch 该字段 unattr 可用余额)，回拨从
        采集时间序（daily_date 优先、其余 FIFO）扣 unattr 及对应 daily 日。
        pending = claim − booked 跨轮保留（请求重现再 exam——节一分轮上报：
        A/B/C/D 三字段独立补齐，请求明细不凭空增加总量）。booked_prompt/cached/
        output 持久化已入账量（节四幂等：48h 清理后重放经 booked 表去重）。
        request_key={provider}:{server_id}:{epoch}:{rid}；缺关键字段计 unbookable。
        """
        if source is not None:
            provider, server_id = source[0], str(source[1])
        else:
            provider, server_id = "strata", "unknown"
        seen = getattr(self, "_recon_seen", None)
        if seen is None:
            seen = self._recon_seen = {}
        _rr = conn.execute(
            "SELECT value FROM state WHERE metric_name = 'strata:recon:reset_at'"
        ).fetchone()
        reset_at = float(_rr[0]) if _rr is not None else None

        def _up_daily(d: str, p, c, o) -> None:
            conn.execute(
                "INSERT INTO daily_usage(date, prompt_tokens, cached_tokens,"
                " output_tokens) VALUES(?, ?, ?, ?)"
                " ON CONFLICT(date) DO UPDATE SET"
                " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
                " cached_tokens = cached_tokens + excluded.cached_tokens,"
                " output_tokens = output_tokens + excluded.output_tokens",
                (d, p, c, o))

        def _up_source(d: str, prov: str, sid: str, p, c, o) -> None:
            conn.execute(
                "INSERT INTO daily_usage_by_source(date, provider, server_id,"
                " prompt_tokens, cached_tokens, output_tokens)"
                " VALUES(?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(date, provider, server_id) DO UPDATE SET"
                " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
                " cached_tokens = cached_tokens + excluded.cached_tokens,"
                " output_tokens = output_tokens + excluded.output_tokens",
                (d, prov, sid, p, c, o))

        # §12-R5 节三/五：unattr 键 = strata:recon:unattr:{provider}:{server_id}:
        # {epoch}:{date}:{hour}:{field}；suffix.rsplit(":", 3) 解析。epoch 隔离
        # （节三：服务重启前后余额不互借），hour 保留采集小时（节五：小时视图
        # 不随空闲漂移）。reset 清 'strata:recon:%' 同步清。
        _uprefix = f"strata:recon:unattr:{provider}:{server_id}:"
        unattr: dict = {}
        for _row in conn.execute(
                "SELECT metric_name, value FROM state WHERE metric_name LIKE ?",
                (_uprefix + "%",)).fetchall():
            _parts = _row["metric_name"][len(_uprefix):].rsplit(":", 3)
            if len(_parts) == 4:
                try:
                    unattr[(_parts[0], _parts[1], int(_parts[2]), _parts[3])] = \
                        float(_row["value"])
                except ValueError:
                    pass
        _epoch = str(epoch)
        _fields = ("prompt_tokens", "cached_tokens", "output_tokens")
        _orig_unattr = dict(unattr)   # §12-R5 节七：读取快照——写回比对，只写变化余额

        def _avail(field: str) -> float:
            # 同 epoch 该字段全部正余额（跨日跨小时）——逐字段 cap 来源
            return sum(v for (ep, _d, _h, f), v in unattr.items()
                       if ep == _epoch and f == field and v > 0)

        # 本轮 delta → unattr[(epoch, daily_date, 采集小时, field)]
        if delta:
            _ch = datetime.fromtimestamp(now).hour
            for _f in _fields:
                _dv = float(delta.get(_f) or 0)
                if _dv:
                    _k = (_epoch, daily_date, _ch, _f)
                    unattr[_k] = unattr.get(_k, 0.0) + _dv

        unbookable = 0
        for rec in request_records:
            if not isinstance(rec, dict):
                continue
            rid = rec.get("id")
            if rid is None:
                # 无 id → 请求开始时间作身份（旧捕获格式；同一请求 time 稳定）
                _t = rec.get("time")
                if _t is not None:
                    rid = f"t:{float(_t)!r}"
            if rid is None:
                unbookable += 1
                continue
            key = f"{provider}:{server_id}:{epoch}:{rid}"
            if key in seen:
                continue                            # 已足额入账（进程内快路径）
            # §12-R5 节四：持久幂等——已足额入账的键不再重入账（booked 表
            # 48h 清理 + 进程重启后仍然生效；键表不随 booked 清理）
            if conn.execute("SELECT 1 FROM strata_booked_keys"
                            " WHERE request_key = ?", (key,)).fetchone():
                continue
            prompt_total = rec.get("prompt_total")
            if prompt_total is None:
                prompt_total = rec.get("prompt_tokens")
            reused = rec.get("reused")
            output = rec.get("output_tokens")
            start_ts = rec.get("time")
            finish = rec.get("finish")
            prompt_read = rec.get("prompt_read")
            if prompt_read is None and prompt_total is not None \
                    and reused is not None:
                prompt_read = prompt_total - reused
            if (prompt_total is None or reused is None or output is None
                    or start_ts is None):
                unbookable += 1                     # 缺字段→不入账、不标 seen
                continue
            if reset_at is not None and float(start_ts) < reset_at:
                continue                            # 重置前开始（持久化水位）
            pr, rc, ot = int(prompt_read), int(reused), int(output)
            _br = conn.execute(
                "SELECT booked_prompt, booked_cached, booked_output"
                " FROM strata_booked_requests WHERE request_key = ?",
                (key,)).fetchone()
            if _br is None:
                conn.execute(
                    "INSERT INTO strata_booked_requests"
                    "(request_key, provider, server_id, start_ts, prompt_total,"
                    " reused, output, finish, booked_at, booked_prompt,"
                    " booked_cached, booked_output) VALUES(?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, 0, 0, 0)",
                    (key, provider, server_id, float(start_ts),
                     int(prompt_total), int(reused), int(output),
                     finish if isinstance(finish, str) else None, float(now)))
                bpr = brc = bot = 0
            else:
                bpr = int(_br["booked_prompt"] or 0)
                brc = int(_br["booked_cached"] or 0)
                bot = int(_br["booked_output"] or 0)
            # 节一：三字段独立待匹配余额 + 逐字段 cap（分轮上报不凭空增加总量）
            pend = (max(0, pr - bpr), max(0, rc - brc), max(0, ot - bot))
            if is_baseline:
                book = pend                        # 基线轮豁免门（既有完成请求）
            else:
                book = (min(pend[0], max(0.0, _avail(_fields[0]))),
                        min(pend[1], max(0.0, _avail(_fields[1]))),
                        min(pend[2], max(0.0, _avail(_fields[2]))))
            if not (book[0] or book[1] or book[2]):
                continue                            # 无确认余额可匹配
            bdate = local_date(float(start_ts))
            _up_daily(bdate, book[0], book[1], book[2])
            _up_source(bdate, provider, server_id, book[0], book[1], book[2])
            conn.execute(
                "UPDATE strata_booked_requests SET booked_prompt = ?,"
                " booked_cached = ?, booked_output = ? WHERE request_key = ?",
                (bpr + int(book[0]), brc + int(book[1]), bot + int(book[2]), key))
            # 回拨：从 unattr（daily_date 优先、其余采集时间 FIFO）扣 book，
            # 对应采集日 daily_usage/by_source 同步扣回（总量恒 = delta）
            for _i, _f in enumerate(_fields):
                _rem = float(book[_i])
                if _rem <= 1e-9:
                    continue
                for _k in sorted(
                        [k for k in unattr
                         if k[0] == _epoch and k[3] == _f and unattr[k] > 0],
                        key=lambda k: (0 if k[1] == daily_date else 1, k[1], k[2])):
                    if _rem <= 1e-9:
                        break
                    _t = min(_rem, unattr[_k])
                    unattr[_k] -= _t
                    _rem -= _t
                    _col = [0.0, 0.0, 0.0]
                    _col[_i] = -_t
                    _up_daily(_k[1], _col[0], _col[1], _col[2])
                    _up_source(_k[1], provider, server_id,
                               _col[0], _col[1], _col[2])
                    if _f == "prompt_tokens":
                        # §1.6.1：归属同步消费对账账本借方（同桶 FIFO）——账本
                        # 与 unattr 保持同步，否则后续缓存修正会 FIFO 错配归属
                        # 已消费的陈旧借方（跨日修正落错桶）。
                        _drem = _t
                        for _dr in conn.execute(
                                "SELECT id, amount FROM strata_recon_pending"
                                " WHERE provider = ? AND server_id = ?"
                                " AND amount > 0 AND bucket_date = ?"
                                " AND bucket_hour = ? ORDER BY id",
                                (provider, server_id, _k[1],
                                 _k[2])).fetchall():
                            if _drem <= 1e-9:
                                break
                            _amt = float(_dr["amount"])
                            _dt = min(_amt, _drem)
                            _drem -= _dt
                            if _amt - _dt <= 1e-9:
                                conn.execute("DELETE FROM strata_recon_pending"
                                             " WHERE id = ?", (_dr["id"],))
                            else:
                                conn.execute(
                                    "UPDATE strata_recon_pending SET amount = ?"
                                    " WHERE id = ?", (_amt - _dt, _dr["id"]))
            if (bpr + int(book[0]) >= pr and brc + int(book[1]) >= rc
                    and bot + int(book[2]) >= ot):
                newly_booked_keys.append(key)       # 足额→提交后才标 seen（节六）
                conn.execute(                       # §12-R5 节四：持久幂等键
                    "INSERT OR IGNORE INTO strata_booked_keys(request_key)"
                    " VALUES(?)", (key,))
        # unattr 写回（§12-R5 节七：只写变化余额——比对读取快照，未变化键跳过，
        # 大幅降低空闲时整表重写的写放大；非零 UPSERT、归零 DELETE——有界）
        for (ep, _d, _h, _f), _v in unattr.items():
            if abs(_v - _orig_unattr.get((ep, _d, _h, _f), 0.0)) <= 1e-9:
                continue                            # 余额未变化——不写回
            _key = f"{_uprefix}{ep}:{_d}:{_h}:{_f}"
            if abs(_v) > 1e-9:
                conn.execute(
                    "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                    " ON CONFLICT(metric_name) DO UPDATE SET value = excluded.value",
                    (_key, _v))
            else:
                conn.execute("DELETE FROM state WHERE metric_name = ?", (_key,))
        if unbookable:
            ukey = f"strata:recon:unbookable_requests:{provider}:{server_id}"
            conn.execute(
                "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                " ON CONFLICT(metric_name) DO UPDATE SET value = value + excluded.value",
                (ukey, float(unbookable)))

    def _prune_booked(self, now: float, conn=None) -> None:
        """§12-R2 ③：清理超出保留期的已入账请求（有界账本）。"""
        if conn is None:
            conn = self._connect()
            conn.execute(
                "DELETE FROM strata_booked_requests WHERE booked_at < ?",
                (now - _BOOKED_RETENTION_SECONDS,))
            conn.commit()
            return
        conn.execute(
            "DELETE FROM strata_booked_requests WHERE booked_at < ?",
            (now - _BOOKED_RETENTION_SECONDS,))

    def _sync_live_cache_after_recon(self, cache_updates: list) -> None:
        """§12-R2 ④：对账修正提交后原地更新 live 缓存行（回滚不执行——缓存不污染）。
        缓存行即 get_live_samples(hours=None) 返回的同一 dict 对象（SELECT * 物化）。"""
        if not cache_updates or self._live_all_cache is None:
            return
        by_id = {r["id"]: r for r in self._live_all_cache
                 if r.get("id") is not None}
        for (row_id, neg) in cache_updates:
            row = by_id.get(row_id)
            if row is None:
                continue
            new_delta = (row.get("prompt_delta") or 0) + neg
            row["prompt_delta"] = new_delta
            if row.get("prompt_tps_source") == "delta":
                psec = row.get("prompt_seconds")
                if psec is not None and psec > 0:
                    row["prompt_tps"] = new_delta / psec
                else:
                    row["prompt_tps"] = None

    def apply_sample(
        self,
        state_values: dict[str, float],
        live_row: dict,
        daily_date: str,
        daily_increments: dict,
        now: float | None = None,
        position_increments: dict | None = None,
        source: tuple | None = None,
        recon: dict | None = None,
        request_records: list | None = None,
        epoch: float | None = None,
        is_baseline: bool = False,
    ) -> None:
        """
        持久化一次成功采集。整个方法在一个事务内完成，异常时整体回滚。

        - state_values: 本轮要保存的 Counter {全名: 值}（缺失字段的指标不出现，保持旧值）
        - live_row: 本轮 live_samples 行，必须覆盖 LIVE_SAMPLE_COLUMNS 全部键
        - daily_date: 本轮归属的本机日期 'YYYY-MM-DD'
        - daily_increments: daily 累加增量 {列名: 增量}（缺失字段传 0 或 None）
        - now: Unix 秒（默认当前时刻），同时用于 48h 清理截断
        - position_increments: 本轮 per-position 接受数增量 {position: 增量}
          （仅当服务器提供 position 数据且增量 >0 时传入）
        - source: (provider, server_id) 来源身份（1.3.0）；非 None 时同一事务内
          累加 daily_usage_by_source（来源级明细；与 daily_usage 汇总同事务，
          要么都写要么都不写）。
        - recon: §12 复核轮一——对账账本操作（consume/corrections/append/
          flush_source），与本事务同执行（回滚安全）；见 _apply_recon。
        - request_records: §12-R2 ①——完成请求列表（None=能力关，走 delta 路径；
          []/非空=请求级入账）。按请求开始时间归桶入 daily/by_source，
          strata_booked_requests 去重 + _recon_seen 进程内去重。
        - epoch: totals.since（request_key 成分，按累计周期去重）。
        """
        conn = self._connect()
        now = time.time() if now is None else now

        # D7：本轮是否执行了保留清理（_do 内记录，事务成功后生效门控/裁剪缓存）
        live_prune_deleted = 0
        live_pruned_at: float | None = None
        # §12-R2 ④：对账修正产生的缓存更新（_do 内收集，提交后原地应用——回滚
        # 不污染缓存）；重试重跑 _do 时先 clear 防重复收集
        recon_cache_updates: list = []
        # §12-R3 节六：本轮 newly 入账的请求键——事务提交后才标 _recon_seen
        # （回滚不污染去重缓存；重试重跑 _do 时先 clear 防重复收集）
        _booked_keys: list = []

        def _do() -> None:
            nonlocal live_prune_deleted, live_pruned_at
            recon_cache_updates.clear()  # 重试重跑 _do——防重复收集（§12-R2）
            _booked_keys.clear()         # §12-R3：重试重跑防重复收集
            with conn:  # 事务上下文：全部成功才提交，任一异常整体回滚
                # 1) 更新 state（最后一次 Counter）
                for name, value in state_values.items():
                    conn.execute(
                        "INSERT INTO state(metric_name, value) VALUES(?, ?) "
                        "ON CONFLICT(metric_name) DO UPDATE SET value = excluded.value",
                        (name, value),
                    )
                # 2) 累加 daily_usage（当天行不存在时自动创建）
                params = [daily_date]
                for col in _DAILY_COLUMNS:
                    v = daily_increments.get(col)
                    if v is None:
                        v = 0 if col.endswith("_tokens") else 0.0
                    params.append(_num(v))
                conn.execute(
                    "INSERT INTO daily_usage(date, "
                    + ", ".join(_DAILY_COLUMNS)
                    + ") VALUES("
                    + ", ".join(["?"] * (len(_DAILY_COLUMNS) + 1))
                    + ") "
                    "ON CONFLICT(date) DO UPDATE SET "
                    + ", ".join(f"{col} = {col} + excluded.{col}" for col in _DAILY_COLUMNS),
                    params,
                )
                # 2b) 来源级明细（1.3.0；与统一汇总同事务，避免部分写入）
                if source is not None:
                    provider, server_id = source[0], str(source[1])
                    src_params = [daily_date, provider, server_id]
                    for col in _DAILY_COLUMNS:
                        v = daily_increments.get(col)
                        if v is None:
                            v = 0 if col.endswith("_tokens") else 0.0
                        src_params.append(_num(v))
                    conn.execute(
                        "INSERT INTO daily_usage_by_source(date, provider, server_id, "
                        + ", ".join(_DAILY_COLUMNS)
                        + ") VALUES("
                        + ", ".join(["?"] * (len(_DAILY_COLUMNS) + 3))
                        + ") "
                        "ON CONFLICT(date, provider, server_id) DO UPDATE SET "
                        + ", ".join(
                            f"{col} = {col} + excluded.{col}" for col in _DAILY_COLUMNS
                        ),
                        src_params,
                    )
                # 3) 插入本轮 live_sample
                _cur_live = conn.execute(
                    "INSERT INTO live_samples(timestamp, "
                    + ", ".join(LIVE_SAMPLE_COLUMNS)
                    + ") VALUES("
                    + ", ".join(["?"] * (len(LIVE_SAMPLE_COLUMNS) + 1))
                    + ")",
                    [live_row["timestamp"]] + [_live_col_value(col, live_row.get(col)) for col in LIVE_SAMPLE_COLUMNS],
                )
                # 3b) §12 复核轮一：对账账本（与本事务同成败——回滚安全）
                if recon:
                    self._apply_recon(conn, recon, _cur_live.lastrowid, now,
                                      recon_cache_updates)
                # 3c) §12-R5：delta→unattr 始终登记（请求明细可能迟到 / requests
                # 键缺失场景，节一）；请求级归属仅在 request_records 存在时发生
                self._book_requests(conn, request_records or [], epoch, source, now,
                                    daily_date, _booked_keys, daily_increments,
                                    is_baseline=is_baseline)
                # 3d) §12-R2 ③：有界账本——清理过期已入账请求（时间门控）
                if now >= getattr(self, "_book_prune_at", 0.0):
                    self._prune_booked(now, conn)
                    self._book_prune_at = now + _PRUNE_MIN_INTERVAL_SECONDS
                # 4) 清理超过保留时长的 live_samples（时长来自配置；1.5.0 D7：
                #    时间门控——至多每 _PRUNE_MIN_INTERVAL_SECONDS 一遍范围 DELETE，
                #    旧实现每 2s 写入都跑）
                if now >= self._live_prune_at:
                    cur = conn.execute(
                        "DELETE FROM live_samples WHERE timestamp < ?",
                        (now - self.retention_seconds,),
                    )
                    live_prune_deleted = cur.rowcount
                    live_pruned_at = now
                # 5) 累加 per-position 接受数（当天行不存在时自动创建）
                if position_increments:
                    for position, increment in position_increments.items():
                        if increment is None:
                            continue
                        conn.execute(
                            "INSERT INTO mtp_position_daily(date, position, accepted_tokens) "
                            "VALUES(?, ?, ?) "
                            "ON CONFLICT(date, position) DO UPDATE SET "
                            "accepted_tokens = accepted_tokens + excluded.accepted_tokens",
                            (daily_date, position, _num(increment) or 0),
                        )

        # Phase 11：有限重试（50/100/200ms）；失败整体回滚 -> 调用方保持旧 baseline，
        # 下一轮从旧 baseline 重新计算完整 delta（不会丢、不会双计）
        with self._write_lock:
            self._tx_with_retry(_do, what="apply_sample")
        # §12-R3 节六：事务已提交 → 标记 newly 入账请求为 seen（回滚路径不达
        # 此处——去重缓存不污染）。有界（FIFO 淘汰最旧）。
        if _booked_keys:
            seen = getattr(self, "_recon_seen", None)
            if seen is None:
                seen = self._recon_seen = {}
            for _k in _booked_keys:
                seen[_k] = True
            if len(seen) > 500:
                for _old in list(seen)[:len(seen) - 400]:
                    seen.pop(_old, None)
        # §12-R2 ④：对账修正已提交 → 原地更新 live 缓存行（回滚路径不达此处——
        # 缓存不污染）
        if recon_cache_updates:
            self._sync_live_cache_after_recon(recon_cache_updates)
        # 1.5.0 D5：不再整体失效缓存——新行由下一次 hours=None 读取按 rowid 水位
        # 增量追加（见 get_live_samples）
        if live_pruned_at is not None:
            self._live_prune_at = live_pruned_at + _PRUNE_MIN_INTERVAL_SECONDS
            # D7：有删除时同步裁剪缓存头部的过期行（缓存按 timestamp 升序，被删
            # 行必在头部），无需等下次全量重载
            if live_prune_deleted and self._live_all_cache is not None:
                cutoff = now - self.retention_seconds
                lst = self._live_all_cache
                i = 0
                while i < len(lst) and lst[i]["timestamp"] < cutoff:
                    i += 1
                if i:
                    del lst[:i]

    # ---------- 事件 / 数据缺口 / 备份（Phase 11） ----------

    def record_event(
        self,
        event_type: str,
        severity: str = "info",
        source: str = "collector",
        details: dict | None = None,
        now: float | None = None,
    ) -> int | None:
        """
        写一条 monitor_events 记录，并顺带执行事件保留清理（有限、幂等）。
        失败只 WARNING（事件日志丢失不应影响采集主流程），返回新行 id 或 None。
        """
        conn = self._connect()
        ts = int(now) if now is not None else int(time.time())
        try:

            def _do() -> int:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO monitor_events(timestamp, event_type, severity, source, details_json) "
                        "VALUES(?, ?, ?, ?, ?)",
                        (ts, event_type, severity, source, _json_dumps(details or {})),
                    )
                    self._enforce_event_retention(conn, ts)
                    return cur.lastrowid

            return self._tx_with_retry(_do, what=f"record_event:{event_type}")
        except sqlite3.Error as exc:
            logger.warning("写入事件 %s 失败（不影响采集）: %r", event_type, exc)
            return None

    def get_app_state(self, key: str) -> str | None:
        """读 runtime metadata（app_state 表，schema v4）；不存在返回 None。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row is not None else None

    def set_app_state(self, key: str, value: str, now: float | None = None) -> bool:
        """
        写 runtime metadata（app_state 表，schema v4；UPSERT）。
        失败只 WARNING（runtime metadata 丢失不应影响主流程），返回是否成功。
        """
        conn = self._connect()
        ts = int(now) if now is not None else int(time.time())
        try:

            def _do() -> None:
                with conn:
                    conn.execute(
                        "INSERT INTO app_state(key, value, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                        "updated_at = excluded.updated_at",
                        (key, value, ts),
                    )

            self._tx_with_retry(_do, what=f"set_app_state:{key}")
            return True
        except sqlite3.Error as exc:
            logger.warning("写入 runtime metadata %s 失败: %r", key, exc)
            return False

    @staticmethod
    def _enforce_event_retention(conn: sqlite3.Connection, now_ts: int) -> None:
        """monitor_events 保留 EVENT_RETENTION_DAYS 天 + 行数硬上限（data_gaps 不清理）。

        AUDIT-DB-003：行数上限的 DELETE 原来用 `id NOT IN (SELECT id ... ORDER BY id DESC
        LIMIT N)`——子查询全表扫描 + NOT IN 匹配，事件表 10 万行时每次 record_event
        都是 O(N)。现改为 `id < (SELECT MIN(id) FROM (最近 N 行))`：内层只走 PK 索引
        取最近 N 行（O(N) 且 N 固定 10 万），外层是单条范围 DELETE。
        """
        conn.execute(
            "DELETE FROM monitor_events WHERE timestamp < ?",
            (now_ts - EVENT_RETENTION_DAYS * 86400,),
        )
        conn.execute(
            "DELETE FROM monitor_events WHERE id < "
            "(SELECT MIN(id) FROM (SELECT id FROM monitor_events ORDER BY id DESC LIMIT ?))",
            (EVENT_RETENTION_MAX_ROWS,),
        )

    def get_events(self, limit: int = 100, since_ts: float | None = None) -> list[dict]:
        """最近 limit 条事件（倒序），details_json 已解析为 dict。"""
        conn = self._connect()
        if since_ts is not None:
            rows = conn.execute(
                "SELECT * FROM monitor_events WHERE timestamp >= ? ORDER BY id DESC LIMIT ?",
                (int(since_ts), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM monitor_events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["details"] = _json_loads(d.pop("details_json", None))
            out.append(d)
        return out

    def record_gap(
        self,
        start_ts: float,
        end_ts: float,
        source: str,
        reason: str,
        token_recoverable: bool = True,
        possible_token_loss: bool = False,
        now: float | None = None,
    ) -> int | None:
        """
        记录一个**已结束**的已知监控缺口（data_gaps 永久保留）。
        duration 用 end-start（秒，float）。失败只 WARNING，返回新行 id 或 None。
        """
        conn = self._connect()
        duration = max(0.0, float(end_ts) - float(start_ts))
        try:

            def _do() -> int:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO data_gaps(start_timestamp, end_timestamp, duration_seconds, "
                        "source, reason, token_recoverable, possible_token_loss, resolved) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, 1)",
                        (
                            int(start_ts), int(end_ts), duration, source, reason,
                            1 if token_recoverable else 0, 1 if possible_token_loss else 0,
                        ),
                    )
                    return cur.lastrowid

            return self._tx_with_retry(_do, what="record_gap")
        except sqlite3.Error as exc:
            logger.warning("写入 data_gap 失败: %r", exc)
            return None

    def get_gaps(
        self,
        date: str | None = None,
        since_ts: float | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """
        查询 data_gaps：
        - date='YYYY-MM-DD'：与该日期有交集的缺口（start<=当天末 且 end>=当天首）；
        - since_ts：start>=since_ts 的缺口；
        - 都不传：最近 limit 条（倒序）。
        """
        conn = self._connect()
        if date is not None:
            start_dt = datetime.strptime(date, "%Y-%m-%d")
            start_day = start_dt.timestamp()
            # AUDIT-ASYNC-006：end_day = 次日本地 00:00（不是 start_day+86400）——
            # DST 回拨日（如美东 11 月）当天有 25 小时，+86400 会漏掉落在
            # 重复小时里的缺口。datetime + timedelta 按本地时区正确跨 DST。
            end_day = (start_dt + timedelta(days=1)).timestamp()
            rows = conn.execute(
                "SELECT * FROM data_gaps WHERE start_timestamp < ? AND end_timestamp >= ? "
                "ORDER BY id DESC LIMIT ?",
                (end_day, start_day, limit),
            ).fetchall()
        elif since_ts is not None:
            rows = conn.execute(
                "SELECT * FROM data_gaps WHERE start_timestamp >= ? ORDER BY id DESC LIMIT ?",
                (int(since_ts), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM data_gaps ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _gap_overlap_stats(spans, win_start: float, win_end: float) -> dict:
        """
        1.6 #6：一批缺口区间 [(start_ts, end_ts, possible_token_loss,
        token_recoverable), ...] 在 [win_start, win_end) 窗口（左闭右开）内的
        交集统计。

        旧语义（≤1.5.x）把每条缺口的完整时长加进每个相交日：一条
        23:50–00:10 的缺口被记成两天各 1200s（两日合计 2400s，真实墙钟
        只有 1200s），重叠缺口还会把共享段重复计数。新语义：
        - 每段先夹取到窗口（左闭右开）：hi <= lo 即无交集，跳过——恰好
          结束于窗口边界的缺口不计入下一窗口；
        - total_gap_seconds = 夹取后区间的并集（排序合并重叠段再求和），
          重叠缺口不重复计时；
        - gap_count = 与窗口有交集的事件条数（与"受影响天数"区分：同一条
          跨日缺口在两天各记 1 条事件，但两天秒数合计恰为一份墙钟时长）；
        - possible_token_loss / token_recoverable 与旧版同口径：任一事件
          有损失 / 任一事件不可恢复。
        """
        count = 0
        any_ptl = False
        all_trec = True
        clipped: list[tuple[float, float]] = []
        for gs, ge, ptl, trec in spans:
            lo = gs if gs > win_start else win_start
            hi = ge if ge < win_end else win_end
            if hi <= lo:
                continue  # 无交集（左闭右开：恰好触界不计）
            count += 1
            clipped.append((lo, hi))
            if ptl:
                any_ptl = True
            if not trec:
                all_trec = False
        union = 0.0
        clipped.sort()
        cur_lo = cur_hi = None
        for lo, hi in clipped:
            if cur_hi is None:
                cur_lo, cur_hi = lo, hi
            elif lo <= cur_hi:  # 重叠或相接：合并（相接=左闭右开无空隙）
                if hi > cur_hi:
                    cur_hi = hi
            else:
                union += cur_hi - cur_lo
                cur_lo, cur_hi = lo, hi
        if cur_hi is not None:
            union += cur_hi - cur_lo
        return {
            "gap_count": count,
            "possible_token_loss": any_ptl,
            "total_gap_seconds": union,
            "token_recoverable": all_trec,
        }

    def get_gap_stats(self, date: str, start_ts: float | None = None) -> dict:
        """
        某自然日的缺口统计：gap_count / possible_token_loss(是否存在) /
        total_gap_seconds / token_recoverable(是否全部可恢复)。

        AUDIT-1.1.1 PERF-1111-004：曾用单条 SQL 聚合避免 Python 物化。
        1.6 #6：聚合口径改为"区间交集"——每条缺口夹取到
        [eff_start, 次日00:00)（左闭右开）后参与统计，total_gap_seconds
        取并集（重叠合并），不再把整段时长重复记给每个相交日；
        见 _gap_overlap_stats。日期边界与 get_gaps(date=) 同一口径
        （本地 00:00，DST 安全）。缺口是稀疏事件，拉相交行有界。

        Round-5：start_ts 可选——把统计窗口从"整个自然日"收窄到
        [start_ts, 次日00:00)（供完整性趋势的小时桶按真实窗口计算缺口，
        避免跨日大缺口把上一小时算满）。缺省 None = 整个自然日。
        """
        start_dt = datetime.strptime(date, "%Y-%m-%d")
        start_day = start_dt.timestamp()
        end_day = (start_dt + timedelta(days=1)).timestamp()
        eff_start = float(start_ts) if start_ts is not None else start_day
        conn = self._connect()
        rows = conn.execute(
            "SELECT start_timestamp, end_timestamp, possible_token_loss, "
            "token_recoverable FROM data_gaps "
            "WHERE start_timestamp < ? AND end_timestamp > ?",
            (end_day, eff_start),
        ).fetchall()
        return self._gap_overlap_stats(
            [(r[0], r[1], r[2], r[3]) for r in rows], eff_start, end_day)

    def get_gap_stats_by_day(self, start_date: str, end_date: str) -> dict[str, dict]:
        """
        1.5.0 D1：多自然日缺口统计批量版——一条 SQL 取与 [start_date, end_date]
        窗口相交的全部缺口，Python 按自然日归属。

        1.6 #6：归属口径升级为 _gap_overlap_stats——每条缺口按各自然日的
        [00:00, 次日00:00)（左闭右开）夹取后参与统计（重叠合并），与逐日
        get_gap_stats(start_ts=None) 完全一致；无缺口日填零值。缺口按
        local_date(gs)..local_date(ge) 分桶（夹窗口），恰触日界的区段被
        helper 的 hi<=lo 自然跳过。/api/daily、/api/usage-summary 由
        「逐日全表聚合」改为整窗一次调用。
        """
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
        start_day = start_dt.timestamp()
        end_day = (end_dt + timedelta(days=1)).timestamp()
        conn = self._connect()
        rows = conn.execute(
            "SELECT start_timestamp, end_timestamp, possible_token_loss, "
            "token_recoverable FROM data_gaps "
            "WHERE start_timestamp < ? AND end_timestamp > ?",
            (end_day, start_day),
        ).fetchall()
        stats: dict[str, dict] = {}
        cur = start_dt
        while cur <= end_dt:
            stats[cur.strftime("%Y-%m-%d")] = {
                "gap_count": 0,
                "possible_token_loss": False,
                "total_gap_seconds": 0.0,
                "token_recoverable": True,
            }
            cur += timedelta(days=1)
        buckets: dict[str, list] = {}
        for r in rows:
            first_d = local_date(r[0])
            last_d = local_date(r[1])
            if last_d < start_date or first_d > end_date:
                continue
            key = first_d if first_d > start_date else start_date
            end_key = last_d if last_d < end_date else end_date
            while key <= end_key:
                buckets.setdefault(key, []).append((r[0], r[1], r[2], r[3]))
                key = (datetime.strptime(key, "%Y-%m-%d")
                       + timedelta(days=1)).strftime("%Y-%m-%d")
        for day, spans in buckets.items():
            day_dt = datetime.strptime(day, "%Y-%m-%d")
            stats[day] = self._gap_overlap_stats(
                spans, day_dt.timestamp(),
                (day_dt + timedelta(days=1)).timestamp())
        return stats

    def gap_stats_threadsafe(self, date: str) -> dict:
        """
        AUDIT-1.1.1 PERF-1111-013：线程安全的 get_gap_stats（供 CSV 导出经
        asyncio.to_thread 逐行调用，不跨线程复用主连接）。与 get_gap_stats 同
        边界约定（DST-safe end_day）；1.6 #6 起同用"区间交集"口径
        （_gap_overlap_stats）；独立连接 + 只读，WAL 下读到一致快照。
        """
        from datetime import datetime as _dt
        start_dt = _dt.strptime(date, "%Y-%m-%d")
        start_day = start_dt.timestamp()
        end_day = (start_dt + timedelta(days=1)).timestamp()
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000.0)
        try:
            rows = conn.execute(
                "SELECT start_timestamp, end_timestamp, possible_token_loss, "
                "token_recoverable FROM data_gaps "
                "WHERE start_timestamp < ? AND end_timestamp > ?",
                (end_day, start_day),
            ).fetchall()
        except sqlite3.DatabaseError:
            return {"gap_count": 0, "possible_token_loss": False,
                    "total_gap_seconds": 0.0, "token_recoverable": True}
        finally:
            conn.close()
        return self._gap_overlap_stats(
            [(r[0], r[1], r[2], r[3]) for r in rows], start_day, end_day)

    def get_gap_totals(self) -> tuple[int, bool]:
        """
        全部缺口的 (count, 是否存在 possible_token_loss)。

        AUDIT-1.1.1 PERF-1111-004：/api/data/quality 的 total 统计此前用
        get_gaps(limit=100000) 物化最多 10 万行只为算这两个值——改为聚合。
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(possible_token_loss), 0) FROM data_gaps"
        ).fetchone()
        return (row[0], bool(row[1]))

    # ---------- Round-5 History 页：范围查询 + cursor 分页 + 趋势桶 ----------
    # cursor 约定：新 -> 旧（start_timestamp DESC, id DESC）。cursor=(ts, id) 取
    # "严格比 (ts,id) 更旧"的下一批——keyset 分页（实时插入不重复/不漏，§218-220）。

    def get_gaps_range(
        self,
        start_ts: float | None = None,
        end_ts: float | None = None,
        source: str | None = None,
        risk: str | None = None,
        cursor: tuple[int, int] | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """
        按范围/来源/Token 风险查询 data_gaps（start_timestamp DESC, id DESC）。

        - start_ts/end_ts：gap 起始时间落在 [start_ts, end_ts] 内（半开：>= start, < end）。
        - source：llama / gpu / application / system / strata（精确匹配）。
        - risk："lost" = possible_token_loss=1；"time_uncertain" = 1-possible_token_loss
          且 token_recoverable=0（总量可恢复但日期归属不确定，§108-109）；其余 = 全部。
        - cursor=(last_ts, last_id)：取严格更旧的一批（keyset，稳定分页）。
        """
        sql = "SELECT * FROM data_gaps WHERE 1=1"
        args: list = []
        if start_ts is not None:
            sql += " AND start_timestamp >= ?"
            args.append(int(start_ts))
        if end_ts is not None:
            sql += " AND start_timestamp < ?"
            args.append(int(end_ts))
        if source:
            sql += " AND source = ?"
            args.append(source)
        if risk == "lost":
            sql += " AND possible_token_loss = 1"
        elif risk == "time_uncertain":
            sql += " AND possible_token_loss = 0 AND token_recoverable = 0"
        if cursor is not None:
            sql += " AND (start_timestamp < ? OR (start_timestamp = ? AND id < ?))"
            args.extend([int(cursor[0]), int(cursor[0]), int(cursor[1])])
        sql += " ORDER BY start_timestamp DESC, id DESC LIMIT ?"
        args.append(int(limit))
        conn = self._connect()
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def get_gap_range_stats(
        self, start_ts: float | None = None, end_ts: float | None = None
    ) -> dict:
        """范围内缺口聚合：count / total_seconds / lost_count / time_uncertain_count。"""
        sql = ("SELECT COUNT(*), COALESCE(SUM(duration_seconds), 0), "
               "COALESCE(SUM(CASE WHEN possible_token_loss = 1 THEN 1 ELSE 0 END), 0), "
               "COALESCE(SUM(CASE WHEN possible_token_loss = 0 AND token_recoverable = 0 "
               "THEN 1 ELSE 0 END), 0) FROM data_gaps WHERE 1=1")
        args: list = []
        if start_ts is not None:
            sql += " AND start_timestamp >= ?"
            args.append(int(start_ts))
        if end_ts is not None:
            sql += " AND start_timestamp < ?"
            args.append(int(end_ts))
        conn = self._connect()
        row = conn.execute(sql, args).fetchone()
        return {
            "gap_count": row[0],
            "total_gap_seconds": row[1] or 0.0,
            "lost_count": row[2] or 0,
            "time_uncertain_count": row[3] or 0,
        }

    def get_events_range(
        self,
        start_ts: float | None = None,
        end_ts: float | None = None,
        category: str | None = None,
        min_severity: str | None = None,
        search: str | None = None,
        cursor: tuple[int, int] | None = None,
        limit: int = 30,
        title_match_types: list[str] | None = None,
        category_exclude: list[str] | None = None,
        source: str | None = None,
        server_url: str | None = None,
        model: str | None = None,
    ) -> list[dict]:
        """
        按范围/分类/最低级别/关键词查询 monitor_events（timestamp DESC, id DESC），
        details_json 已解析。category 过滤由后端按事件分类映射表匹配（与前端
        Presentation Layer 同一映射，单一事实源在 server.py）。
        title_match_types：展示层标题（中文，如"系统休眠"）匹配到的 raw event_type 集合，
        让"按看到的标题搜索"也命中（与 raw LIKE 并列 OR）。
        category_exclude：NOT IN 排除集（B7「其它」兜底桶 = 不在已知映射的
        event_type；与 category IN 互斥使用）。
        source / server_url / model（v1.7 Iris 历史页）：提供商/来源精确匹配
        source 列；server_url / model 匹配 details_json 内字段（json_extract
        精确匹配——详情未记录该字段的事件不命中，前端下拉选项即来自同字段）。
        """
        sql = "SELECT * FROM monitor_events WHERE 1=1"
        args: list = []
        if start_ts is not None:
            sql += " AND timestamp >= ?"
            args.append(int(start_ts))
        if end_ts is not None:
            sql += " AND timestamp < ?"
            args.append(int(end_ts))
        if category:
            sql += " AND event_type IN (" + ",".join("?" for _ in category) + ")"
            args.extend(category)
        if category_exclude:
            sql += " AND event_type NOT IN (" + ",".join("?" for _ in category_exclude) + ")"
            args.extend(category_exclude)
        if source:
            # v1.7 Iris 历史页：提供商/来源筛选（source 列精确匹配）
            sql += " AND source = ?"
            args.append(source)
        if server_url:
            # v1.7 Iris 历史页：服务器筛选——仅匹配详情记录了 $.url 的事件
            # （record_event 写入的 details_json 恒为合法 JSON；json_valid 兜历史脏数据）
            sql += " AND json_valid(details_json) AND json_extract(details_json, '$.url') = ?"
            args.append(server_url)
        if model:
            # v1.7 Iris 历史页：模型筛选——$.model（Strata 模型加载）或
            # $.model_alias（model_changed 模型切换）精确匹配
            sql += (" AND json_valid(details_json)"
                    " AND (json_extract(details_json, '$.model') = ?"
                    " OR json_extract(details_json, '$.model_alias') = ?)")
            args.extend([model, model])
        if min_severity:
            # 级别序 info < warning < error：min_severity="warning" -> 只留 warning+error
            if min_severity == "warning":
                sql += " AND severity IN ('warning','error')"
            elif min_severity == "error":
                sql += " AND severity = 'error'"
        if search:
            # 轻量 LIKE（用户输入时执行，非 2s 轮询；§166-168）
            like = "%" + str(search).strip() + "%"
            if title_match_types:
                inlist = ",".join("?" for _ in title_match_types)
                sql += (" AND (event_type IN (" + inlist + ")"
                        " OR event_type LIKE ? OR source LIKE ? OR details_json LIKE ?)")
                args.extend(title_match_types + [like, like, like])
            else:
                sql += " AND (event_type LIKE ? OR source LIKE ? OR details_json LIKE ?)"
                args.extend([like, like, like])
        if cursor is not None:
            sql += " AND (timestamp < ? OR (timestamp = ? AND id < ?))"
            args.extend([int(cursor[0]), int(cursor[0]), int(cursor[1])])
        sql += " ORDER BY timestamp DESC, id DESC LIMIT ?"
        args.append(int(limit))
        conn = self._connect()
        out = []
        for row in conn.execute(sql, args).fetchall():
            d = dict(row)
            d["details"] = _json_loads(d.pop("details_json", None))
            out.append(d)
        return out

    def clear_events(self) -> int:
        """
        v1.7 Iris 历史页「清空事件列表」：删除全部 monitor_events（手动触发，
        仅本地）。data_gaps / live_samples / daily 聚合 / 计数器基线不受影响。
        返回删除行数。

        与 clear_live_samples_threadsafe 同模式：DELETE 在调用线程新建的独立
        连接上执行（busy_timeout 覆盖锁等待），不触碰缓存的 self._conn。
        """
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000.0)
        try:
            with conn:
                deleted = conn.execute("DELETE FROM monitor_events").rowcount
        finally:
            conn.close()
        logger.info("Monitor events cleared: %d row(s) deleted", deleted)
        return deleted

    def get_event_facets(self, start_ts: float | None = None,
                         end_ts: float | None = None) -> dict:
        """
        v1.7 Iris 历史页事件筛选下拉数据源：范围内事件详情中出现过的
        distinct 服务器 URL（$.url）与模型（$.model / $.model_alias）。
        与 get_events_range 的 server_url / model 过滤同字段同口径（精确匹配）。
        """
        conn = self._connect()
        where = "WHERE details_json IS NOT NULL AND json_valid(details_json)"
        args: list = []
        if start_ts is not None:
            where += " AND timestamp >= ?"
            args.append(int(start_ts))
        if end_ts is not None:
            where += " AND timestamp < ?"
            args.append(int(end_ts))
        servers = [r[0] for r in conn.execute(
            "SELECT DISTINCT json_extract(details_json, '$.url') FROM monitor_events "
            + where + " AND json_extract(details_json, '$.url') IS NOT NULL ORDER BY 1",
            args).fetchall()]
        models = [r[0] for r in conn.execute(
            "SELECT DISTINCT v FROM (SELECT json_extract(details_json, '$.model') AS v"
            " FROM monitor_events " + where +
            " UNION SELECT json_extract(details_json, '$.model_alias') FROM monitor_events "
            + where + ") WHERE v IS NOT NULL ORDER BY 1",
            args + args).fetchall()]
        return {"servers": servers, "models": models}

    def get_live_bounds(self) -> tuple[float | None, float | None]:
        """(最早, 最近) live 样本时间戳——"监测开始时间" 与 最后采样。无数据 -> (None, None)。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT MIN(timestamp), MAX(timestamp) FROM live_samples"
        ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def get_sleep_events(self, start_ts: float | None = None,
                         end_ts: float | None = None) -> list[dict]:
        """
        范围 [start_ts, end_ts) 内的 sleep_gap / 系统暂停事件（timestamp 升序）。

        Round-5 缺口原因推定（§113）：主 collector 在检测到 monotonic 断档时记
        sleep_gap 事件（携带 monotonic_gap_seconds）。GPU 侧对**同一次**暂停因
        阈值不同（GPU SLEEP_HINT=300s vs collector ~15s）常记成 gpu/unknown。
        用这些事件作"休眠证据"推定 gpu/unknown 缺口的真实原因。
        """
        conn = self._connect()
        sql = ("SELECT id, timestamp, details_json FROM monitor_events "
               "WHERE event_type IN ('sleep_gap','system_monitor_stop')")
        args: list = []
        if start_ts is not None:
            sql += " AND timestamp >= ?"
            args.append(int(start_ts))
        if end_ts is not None:
            sql += " AND timestamp < ?"
            args.append(int(end_ts))
        sql += " ORDER BY timestamp ASC"
        out = []
        for row in conn.execute(sql, args).fetchall():
            out.append({"id": row["id"], "timestamp": row["timestamp"],
                        "details": _json_loads(row["details_json"])})
        return out

    def get_first_and_last_sample(self) -> tuple[float | None, float | None]:
        """(首次, 最近) 有效 live_sample 的 timestamp（Unix 秒）；无数据 -> (None, None)。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT MIN(timestamp), MAX(timestamp) FROM live_samples"
        ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def record_backup(
        self,
        btype: str,
        path: str,
        size: int | None,
        verified: bool,
        success: bool = True,
        now: float | None = None,
    ) -> None:
        """写一条 backup_history（文件系统仍是最终备份来源，此表只是元数据）。

        AUDIT-DB-002：同事务内做行数保留（最近 BACKUP_HISTORY_MAX_ROWS 条）——
        原表无保留策略，备份盘持续不可写时每 60s 一次失败记录，1440 行/天无界增长。
        """
        conn = self._connect()
        ts = int(now) if now is not None else int(time.time())
        try:

            def _do() -> None:
                with conn:
                    conn.execute(
                        "INSERT INTO backup_history(timestamp, type, path, size, verified, success) "
                        "VALUES(?, ?, ?, ?, ?, ?)",
                        (ts, btype, path, size, 1 if verified else 0, 1 if success else 0),
                    )
                    conn.execute(
                        "DELETE FROM backup_history WHERE id < "
                        "(SELECT MIN(id) FROM (SELECT id FROM backup_history ORDER BY id DESC LIMIT ?))",
                        (BACKUP_HISTORY_MAX_ROWS,),
                    )

            self._tx_with_retry(_do, what="record_backup")
        except sqlite3.Error as exc:
            logger.warning("写入 backup_history 失败: %r", exc)

    def get_last_backup(self, btype: str | None = None) -> dict | None:
        """最近一条成功的 backup_history（type=None 不限类型）。"""
        conn = self._connect()
        if btype is not None:
            row = conn.execute(
                "SELECT * FROM backup_history WHERE type=? AND success=1 AND verified=1 "
                "ORDER BY id DESC LIMIT 1",
                (btype,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM backup_history WHERE success=1 AND verified=1 "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def get_backup_history(self, limit: int = 50) -> list[dict]:
        """最近的 backup_history 行（倒序）。文件系统仍是最终备份来源，
        此表只提供验证状态等元数据。"""
        conn = self._connect()
        rows = conn.execute(
            "SELECT * FROM backup_history ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]

    # ---------- 数据管理（Phase 8） ----------

    def has_daily_date(self, date: str) -> bool:
        """
        某自然日是否存在 daily_usage 行——"该日确实运行过监控"的证据。
        1.3.7 S7：覆盖率/质量估算过去无 live 样本的自然日时，必须以此
        为前提；否则监测开始前的日期会被伪造 24h 窗口 -> 100% 覆盖。
        """
        row = self._connect().execute(
            "SELECT 1 FROM daily_usage WHERE date = ? LIMIT 1", (date,)
        ).fetchone()
        return row is not None

    def get_data_info(self) -> dict:
        """存储统计信息：日期范围 / 每日行数 / 实时采样行数。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT MIN(date), MAX(date), COUNT(*) FROM daily_usage"
        ).fetchone()
        live = conn.execute("SELECT COUNT(*) FROM live_samples").fetchone()[0]
        return {
            "first_recorded_date": row[0],
            "last_recorded_date": row[1],
            "daily_rows": row[2],
            "live_samples": live,
        }

    def clear_live_samples(self, vacuum: bool = False) -> int:
        """
        清空实时历史：live_samples + gpu_samples（不动 daily_usage / gpu_daily / state）。

        vacuum=True 时在删除事务提交后执行 VACUUM（用户主动清理时才收缩文件；
        VACUUM 不能在事务内执行，所以放在事务外）。
        """
        conn = self._connect()
        with self._write_lock:
            with conn:
                deleted = conn.execute("DELETE FROM live_samples").rowcount
                deleted += conn.execute("DELETE FROM gpu_samples").rowcount
            if vacuum:
                conn.execute("VACUUM")
        self._invalidate_live_cache()
        return deleted

    def reset_statistics(self, now: float | None = None) -> dict:
        """
        重置历史统计：同一事务内 DELETE
        daily_usage + live_samples + gpu_samples + gpu_daily + mtp_position_daily
        + data_gaps（已知监控缺口——历史页"最近缺口"的数据源，用户重置后
        期望历史页干净；0.16.12 起随重置一并清除）。
        §12-R2 ②：同事务清 Strata 对账账本（strata_recon_pending +
        strata_booked_requests）+ strata:recon:% 状态键（孤儿修正/不可入账
        计数/旧水位线），并写重置水位线 'strata:recon:reset_at'——重置前开始
        的请求不再入账（_recon_seen 进程内去重保留，不随重置清空）。

        **保留 state 表中的 Counter baseline（strata:<sid>:totals.* 等不动，
        含 per-position MTP baseline）**：重置后 Collector 继续从上次保存的
        Counter 值计算增量，旧 Token 不会被重新计入。
        **保留 monitor_events（应用/数据库生命周期审计日志，非用量历史）**。
        GPU 数据不是累计 Counter，重置后直接从 0 开始新的 GPU daily。
        返回各表删除行数字典。
        """
        conn = self._connect()
        out: dict[str, int] = {}
        with self._write_lock:
            with conn:
                for key, table in (
                    ("daily_deleted", "daily_usage"),
                    ("live_deleted", "live_samples"),
                    ("gpu_samples_deleted", "gpu_samples"),
                    ("gpu_daily_deleted", "gpu_daily"),
                    ("mtp_position_deleted", "mtp_position_daily"),
                    ("by_source_deleted", "daily_usage_by_source"),
                    ("gaps_deleted", "data_gaps"),
                ):
                    if table == "daily_usage_by_source" and not _table_columns(conn, table):
                        continue  # 旧库（v<7）无此表
                    out[key] = conn.execute(f"DELETE FROM {table}").rowcount
                # §12-R2 ②：Strata 对账账本 + recon 状态键（保留 Counter baseline）
                out["recon_pending_deleted"] = conn.execute(
                    "DELETE FROM strata_recon_pending").rowcount
                out["booked_requests_deleted"] = conn.execute(
                    "DELETE FROM strata_booked_requests").rowcount
                conn.execute(
                    "DELETE FROM state WHERE metric_name LIKE 'strata:recon:%'")
                conn.execute(
                    "INSERT INTO state(metric_name, value) VALUES(?, ?)"
                    " ON CONFLICT(metric_name) DO UPDATE SET value = excluded.value",
                    ("strata:recon:reset_at",
                     time.time() if now is None else float(now)))
        self._invalidate_live_cache()
        return out

    def backup_to(self, dest_path: str | os.PathLike) -> int:
        """
        用 SQLite Backup API 生成一致性快照备份（数据库运行中、WAL 开启均安全；
        禁止直接文件复制）。返回备份文件大小（字节）。
        """
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        dest_conn = sqlite3.connect(str(dest_path))
        try:
            with self._write_lock:
                conn.backup(dest_conn)
        finally:
            dest_conn.close()
        return dest_path.stat().st_size

    # ---------- GPU（Phase 9） ----------

    def save_gpu_samples(
        self,
        samples: list,
        energy_wh: dict | None = None,
        now: float | None = None,
        retention_seconds: float | None = None,
    ) -> None:
        """
        持久化一轮 GPU 采样（单个事务）：
        1) 插入 gpu_samples；
        2) 增量累计 gpu_daily（每条样本按**样本自身的本机日期**归属，午夜跨日正确，
           不重扫全天数据）；
        3) 删除超过保留时长的 gpu_samples（config.gpu.history_retention_hours）。

        samples: list[gpu_collector.GpuSnapshot]
        energy_wh: {gpu_uuid: {date: 本轮新增能量 Wh}}（gpu_collector 用相邻采样的
        **monotonic** 梯形积分算好、并按精确午夜分割到自然日；跨午夜时同一段能量
        出现在两个 date 键下；该 GPU 的第一个采样为空 dict）。
        GPU 不是累计 Counter，重置统计后从 0 开始。
        （兼容旧格式 {gpu_uuid: 单值 Wh}：视为全部归样本自身日期。）
        """
        conn = self._connect()
        now = time.time() if now is None else now
        energy = energy_wh or {}
        gpu_pruned_at: float | None = None  # D7：本轮是否执行保留清理（提交后生效）

        def _do() -> None:
            nonlocal gpu_pruned_at
            with conn:
                for s in samples:
                    # 1.1 高级遥测列（v5）：getattr 兼容旧快照对象（无该属性 -> NULL）
                    conn.execute(
                        "INSERT INTO gpu_samples(timestamp, gpu_uuid, gpu_index, gpu_name, "
                        "utilization_percent, memory_used_mb, memory_total_mb, temperature_c, "
                        "power_draw_w, fan_percent, sm_clock_mhz, memory_clock_mhz, "
                        "pcie_generation, pcie_width, memory_controller_percent, power_limit_w, "
                        "pcie_gen_max, pcie_width_max, performance_state, ecc_enabled, "
                        "ecc_corrected_volatile, ecc_corrected_aggregate, "
                        "ecc_uncorrected_volatile, ecc_uncorrected_aggregate) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            s.timestamp, s.uuid, s.index, s.name, s.utilization_percent,
                            s.memory_used_mb, s.memory_total_mb, s.temperature_c, s.power_draw_w,
                            s.fan_percent, s.sm_clock_mhz, s.memory_clock_mhz,
                            s.pcie_generation, s.pcie_width,
                            getattr(s, "memory_controller_percent", None),
                            getattr(s, "power_limit_w", None),
                            getattr(s, "pcie_gen_max", None),
                            getattr(s, "pcie_width_max", None),
                            getattr(s, "performance_state", None),
                            (1 if getattr(s, "ecc_enabled", None) else None),
                            getattr(s, "ecc_corrected_volatile", None),
                            getattr(s, "ecc_corrected_aggregate", None),
                            getattr(s, "ecc_uncorrected_volatile", None),
                            getattr(s, "ecc_uncorrected_aggregate", None),
                        ),
                    )
                    # 归一化能量：{date: Wh}（旧格式单值 -> 样本自身日期）
                    raw = energy.get(s.uuid)
                    if isinstance(raw, dict):
                        energy_by_date = {d: float(v) for d, v in raw.items() if v}
                    elif raw:
                        energy_by_date = {local_date(s.timestamp): float(raw)}
                    else:
                        energy_by_date = {}
                    self._accumulate_gpu_daily(conn, s, energy_by_date)
                # 1.5.0 D7：保留清理时间门控（至多每 _PRUNE_MIN_INTERVAL_SECONDS 一遍；
                # 旧实现每次 save 都跑范围 DELETE）
                if retention_seconds and now >= self._gpu_prune_at:
                    conn.execute(
                        "DELETE FROM gpu_samples WHERE timestamp < ?",
                        (now - retention_seconds,),
                    )
                    gpu_pruned_at = now

        with self._write_lock:
            self._tx_with_retry(_do, what="save_gpu_samples")
        if gpu_pruned_at is not None:
            self._gpu_prune_at = gpu_pruned_at + _PRUNE_MIN_INTERVAL_SECONDS

    @staticmethod
    def _accumulate_gpu_daily(conn: sqlite3.Connection, s, energy_by_date: dict[str, float]) -> None:
        """单条样本增量累计 gpu_daily（sum/count/max + 能量累加；缺失字段不计数）。

        能量按 energy_by_date 分别累加到对应自然日（跨午夜分割后的两天各自入账）；
        样本自身的 gauge（util/memory/...）永远只归样本自身日期。
        """
        date = local_date(s.timestamp)
        conn.execute(
            "INSERT INTO gpu_daily(date, gpu_uuid, gpu_name, sample_count) VALUES(?, ?, ?, 1) "
            "ON CONFLICT(date, gpu_uuid) DO UPDATE SET "
            "sample_count = sample_count + 1, "
            "gpu_name = COALESCE(excluded.gpu_name, gpu_daily.gpu_name)",
            (date, s.uuid, s.name),
        )
        # 能量：对每个受影响的自然日累加（该日行不存在时按需创建，仅记能量）
        for d, wh in energy_by_date.items():
            if not wh:
                continue
            if d == date:
                conn.execute(
                    "UPDATE gpu_daily SET energy_wh = energy_wh + ? WHERE date = ? AND gpu_uuid = ?",
                    (wh, d, s.uuid),
                )
            else:
                conn.execute(
                    "INSERT INTO gpu_daily(date, gpu_uuid, gpu_name, energy_wh) "
                    "VALUES(?, ?, ?, ?) "
                    "ON CONFLICT(date, gpu_uuid) DO UPDATE SET energy_wh = energy_wh + excluded.energy_wh",
                    (d, s.uuid, s.name, wh),
                )
        if s.utilization_percent is not None:
            conn.execute(
                "UPDATE gpu_daily SET utilization_count = utilization_count + 1, "
                "utilization_sum = utilization_sum + ?, "
                "utilization_max = MAX(COALESCE(utilization_max, ?), ?) "
                "WHERE date = ? AND gpu_uuid = ?",
                (s.utilization_percent, s.utilization_percent, s.utilization_percent, date, s.uuid),
            )
        if s.memory_used_mb is not None:
            conn.execute(
                "UPDATE gpu_daily SET memory_used_count = memory_used_count + 1, "
                "memory_used_sum_mb = memory_used_sum_mb + ?, "
                "memory_used_max_mb = MAX(COALESCE(memory_used_max_mb, ?), ?) "
                "WHERE date = ? AND gpu_uuid = ?",
                (s.memory_used_mb, s.memory_used_mb, s.memory_used_mb, date, s.uuid),
            )
        if s.temperature_c is not None:
            conn.execute(
                "UPDATE gpu_daily SET temperature_count = temperature_count + 1, "
                "temperature_sum = temperature_sum + ?, "
                "temperature_max = MAX(COALESCE(temperature_max, ?), ?) "
                "WHERE date = ? AND gpu_uuid = ?",
                (s.temperature_c, s.temperature_c, s.temperature_c, date, s.uuid),
            )
        if s.power_draw_w is not None:
            conn.execute(
                "UPDATE gpu_daily SET power_count = power_count + 1, "
                "power_sum_w = power_sum_w + ?, power_max_w = MAX(COALESCE(power_max_w, ?), ?) "
                "WHERE date = ? AND gpu_uuid = ?",
                (s.power_draw_w, s.power_draw_w, s.power_draw_w, date, s.uuid),
            )

    def get_gpu_latest(self) -> list[dict]:
        """每张 GPU 的最近一条采样（按 uuid 去重；index 缺失的排后面）。"""
        conn = self._connect()
        rows = conn.execute(
            "SELECT g.* FROM gpu_samples g "
            "JOIN (SELECT gpu_uuid, MAX(timestamp) AS mt FROM gpu_samples GROUP BY gpu_uuid) t "
            "ON g.gpu_uuid = t.gpu_uuid AND g.timestamp = t.mt "
            "ORDER BY (g.gpu_index IS NULL), g.gpu_index, g.gpu_uuid"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_gpu_samples_since(self, since_ts: float, gpu_uuid: str | None = None) -> list[dict]:
        """since_ts 之后的 gpu_samples（时间升序；gpu_uuid 指定时只取该 GPU）。"""
        conn = self._connect()
        if gpu_uuid is not None:
            rows = conn.execute(
                "SELECT * FROM gpu_samples WHERE timestamp >= ? AND gpu_uuid = ? ORDER BY timestamp ASC",
                (since_ts, gpu_uuid),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM gpu_samples WHERE timestamp >= ? ORDER BY timestamp ASC",
                (since_ts,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_gpu_daily(self, days: int | None = None) -> list[dict]:
        """
        GPU 每日累计（日期升序）。

        days=N 时只取最近 N 个自然日（与 /api/daily 同一日期规则）。
        平均值为 API 层由 sum/count 计算；count=0 时为 None。
        """
        conn = self._connect()
        if days is not None:
            cutoff = local_date(time.time() - (days - 1) * 86400)
            rows = conn.execute(
                "SELECT * FROM gpu_daily WHERE date >= ? ORDER BY date ASC, gpu_uuid",
                (cutoff,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM gpu_daily ORDER BY date ASC, gpu_uuid"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_gpu_sample_count(self) -> int:
        conn = self._connect()
        return conn.execute("SELECT COUNT(*) FROM gpu_samples").fetchone()[0]

    # ---------- System（1.1.0 System & Hardware Telemetry） ----------

    def save_system_sample(
        self,
        sample: dict,
        daily_increments: dict | None = None,
        now: float | None = None,
        retention_seconds: float = 48 * 3600,
        cpu_energy_wh_by_date: dict | None = None,
    ) -> None:
        """
        持久化一条 system_samples（schema v5）+ 增量累计 system_daily（单事务）。

        - sample: {列名: 值}，列必须是 system_samples 的数值列（timestamp 必填）；
          缺失/None 列不写入（保持 NULL，绝不写 0 冒充不可用值）；
        - daily_increments: {列名: 增量}（流量累计 bytes、能量 Wh；avg/max 列不在此处理——
          由 system_daily 聚合时从 samples 计算）；
        - cpu_energy_wh_by_date: {date: 本轮新增 CPU 能耗 Wh}（AUDIT-1.1.1 DATA-1111-006；
          跨午夜分割后可能含两个日期；为空时 cpu_energy_wh 仍走 daily_increments 旧路径，
          全部归样本自身日期）；
        - retention_seconds: 超过保留时长的 system_samples 删除（config.system.history_retention_hours）。
        与 GPU 写入同模式：有限重试，失败整体回滚（调用方保留内存基线）。
        """
        conn = self._connect()
        now = time.time() if now is None else now
        daily = daily_increments or {}
        date = local_date(now)
        cpu_energy_by_date = {d: float(v) for d, v in (cpu_energy_wh_by_date or {}).items() if v}
        cols = [c for c in sample if c != "timestamp"]
        system_pruned_at: float | None = None  # D7：本轮是否执行保留清理（提交后生效）

        def _do() -> None:
            nonlocal system_pruned_at
            with conn:
                conn.execute(
                    "INSERT INTO system_samples(timestamp, "
                    + ", ".join(cols)
                    + ") VALUES("
                    + ", ".join(["?"] * (len(cols) + 1))
                    + ")",
                    [sample["timestamp"]] + [_num(sample.get(c)) for c in cols],
                )
                # system_daily：gauge（count/sum/max，同 gpu_daily 模式）+ 流量/能耗累计
                self._accumulate_system_daily_gauges(conn, date, sample)
                for col, v in daily.items():
                    if v is None or v == 0:
                        continue
                    if col in ("disk_read_bytes", "disk_write_bytes",
                               "network_rx_bytes", "network_tx_bytes",
                               "cpu_energy_wh", "monitored_component_energy_wh"):
                        conn.execute(
                            f"INSERT INTO system_daily(date, {col}) VALUES(?, ?) "
                            f"ON CONFLICT(date) DO UPDATE SET {col} = {col} + excluded.{col}",
                            (date, _num(v)),
                        )
                # AUDIT-1.1.1 DATA-1111-006：CPU 能耗按自然日分别入账（跨午夜段
                # 的前一天部分归旧一天）。若 daily_increments 已含 cpu_energy_wh
                # （旧调用方），此处跳过以免双计。
                if cpu_energy_by_date and "cpu_energy_wh" not in daily:
                    for d, wh in cpu_energy_by_date.items():
                        conn.execute(
                            "INSERT INTO system_daily(date, cpu_energy_wh) VALUES(?, ?) "
                            "ON CONFLICT(date) DO UPDATE SET cpu_energy_wh = cpu_energy_wh + excluded.cpu_energy_wh",
                            (d, _num(wh)),
                        )
                # 1.5.0 D7：保留清理时间门控（至多每 _PRUNE_MIN_INTERVAL_SECONDS 一遍；
                # 旧实现每次 save 都跑范围 DELETE）
                if now >= self._system_prune_at:
                    conn.execute(
                        "DELETE FROM system_samples WHERE timestamp < ?",
                        (now - retention_seconds,),
                    )
                    system_pruned_at = now

        with self._write_lock:
            self._tx_with_retry(_do, what="save_system_sample")
        if system_pruned_at is not None:
            self._system_prune_at = system_pruned_at + _PRUNE_MIN_INTERVAL_SECONDS

    @staticmethod
    def _accumulate_system_daily_gauges(conn: sqlite3.Connection, date: str, sample: dict) -> None:
        """一条样本的 gauge（cpu_usage / cpu_temp / memory_usage）增量累计 system_daily。

        count/sum/max 模式（同 gpu_daily）：缺失（None）不计数——平均值只在
        有有效读数的采样上有数据，绝不拿 0 填充缺失传感器。
        """
        conn.execute(
            "INSERT INTO system_daily(date) VALUES(?) ON CONFLICT(date) DO NOTHING", (date,)
        )
        for value, (cnt_col, sum_col, max_col) in {
            sample.get("cpu_usage_percent"): ("cpu_usage_count", "cpu_usage_sum", "cpu_usage_max"),
            sample.get("cpu_temperature_c"): ("cpu_temp_count", "cpu_temp_sum", "cpu_temp_max"),
            sample.get("memory_usage_percent"): ("memory_usage_count", "memory_usage_sum", "memory_usage_max"),
        }.items():
            if value is None:
                continue
            conn.execute(
                f"UPDATE system_daily SET {cnt_col} = {cnt_col} + 1, {sum_col} = {sum_col} + ?, "
                f"{max_col} = MAX(COALESCE({max_col}, ?), ?) WHERE date = ?",
                (float(value), float(value), float(value), date),
            )

    def get_system_samples_since(self, since_ts: float) -> list[dict]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT * FROM system_samples WHERE timestamp >= ? ORDER BY timestamp ASC",
            (since_ts,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_system_daily(self, days: int | None = None) -> list[dict]:
        conn = self._connect()
        if days is not None:
            cutoff = local_date(time.time() - (days - 1) * 86400)
            rows = conn.execute(
                "SELECT * FROM system_daily WHERE date >= ? ORDER BY date ASC", (cutoff,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM system_daily ORDER BY date ASC").fetchall()
        return [dict(r) for r in rows]

    def get_system_sample_count(self) -> int:
        conn = self._connect()
        return conn.execute("SELECT COUNT(*) FROM system_samples").fetchone()[0]

    # ---------- 1.3.2：延迟直方图 delta + Strata 后端硬件采样 ----------

    def record_latency_histogram(
        self,
        server_id: str,
        metric: str,
        model: str,
        bucket_deltas: dict[str, float],
        now: float | None = None,
    ) -> None:
        """
        写一个采样窗口的 histogram bucket delta（P50/P95 查询时按窗口聚合）。

        - bucket_deltas: {le_raw: 样本数增量}（Counter Reset 已在采集层处理）；
          delta=0 的桶不写行（控制行数；查询缺桶=无样本，语义一致）；
        - 保留时长复用 live 保留配置（retention_seconds）。
        失败只 WARNING（延迟遥测丢失不影响 Token 主流程）。
        """
        conn = self._connect()
        now = time.time() if now is None else now
        rows = [
            (now, server_id, metric, model, le, float(d))
            for le, d in (bucket_deltas or {}).items()
            if d is not None and float(d) > 0
        ]
        if not rows:
            return

        def _do() -> None:
            with conn:
                conn.executemany(
                    "INSERT INTO latency_histogram(timestamp, server_id, metric, model, le, delta) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    rows,
                )
                conn.execute(
                    "DELETE FROM latency_histogram WHERE timestamp < ?",
                    (now - self.retention_seconds,),
                )

        try:
            with self._write_lock:
                self._tx_with_retry(_do, what="record_latency_histogram")
        except Exception:
            logger.warning("写入 latency_histogram 失败（本轮延迟样本丢弃）", exc_info=True)

    def get_latency_histogram(
        self,
        metric: str,
        start_ts: float,
        end_ts: float,
        server_id: str | None = None,
        model: str | None = None,
    ) -> dict[str, float]:
        """窗口内各 le 的 delta 总和：{le_raw: 样本总数}（无样本的 le 不在结果中）。"""
        conn = self._connect()
        sql = (
            "SELECT le, SUM(delta) AS d FROM latency_histogram "
            "WHERE metric = ? AND timestamp >= ? AND timestamp <= ?"
        )
        params: list = [metric, start_ts, end_ts]
        if server_id is not None:
            sql += " AND server_id = ?"
            params.append(server_id)
        if model is not None:
            sql += " AND model = ?"
            params.append(model)
        sql += " GROUP BY le"
        rows = conn.execute(sql, params).fetchall()
        return {r["le"]: float(r["d"] or 0.0) for r in rows}

    def get_latency_histogram_series(
        self,
        metric: str,
        start_ts: float,
        end_ts: float,
        bucket_s: float,
        server_id: str | None = None,
    ) -> dict[int, dict[str, float]]:
        """按时间桶聚合的 histogram 桶和（1.5.0 B3：延迟趋势时序）。

        返回 {bucket_ordinal: {le_raw: sum_delta}}，bucket_ordinal =
        (timestamp - start_ts) // bucket_s（截断，窗口起点为原点）。
        无样本桶不出现在结果中——调用方用完整 le 轴补零，count=0 桶
        p50/p95=null（前端断线，绝不插 0）。
        """
        conn = self._connect()
        sql = (
            "SELECT CAST((timestamp - ?) / ? AS INTEGER) AS b, le, SUM(delta) AS d "
            "FROM latency_histogram "
            "WHERE metric = ? AND timestamp >= ? AND timestamp <= ?"
        )
        params: list = [start_ts, bucket_s, metric, start_ts, end_ts]
        if server_id is not None:
            sql += " AND server_id = ?"
            params.append(server_id)
        sql += " GROUP BY b, le"
        rows = conn.execute(sql, params).fetchall()
        out: dict[int, dict[str, float]] = {}
        for r in rows:
            out.setdefault(int(r["b"]), {})[r["le"]] = float(r["d"] or 0.0)
        return out

    def record_strata_hardware(
        self,
        server_id: str,
        sample: dict,
        now: float | None = None,
    ) -> None:
        """写一条 Strata 主机硬件采样（缺失字段保持 NULL，绝不写 0 冒充读数）。"""
        conn = self._connect()
        now = time.time() if now is None else now
        cols = [c for c in _STRATA_HW_COLUMNS if c in sample]

        def _do() -> None:
            with conn:
                conn.execute(
                    "INSERT INTO strata_hardware(timestamp, server_id, "
                    + ", ".join(cols)
                    + ") VALUES("
                    + ", ".join(["?"] * (len(cols) + 2))
                    + ")",
                    [now, server_id] + [_num(sample.get(c)) for c in cols],
                )
                conn.execute(
                    "DELETE FROM strata_hardware WHERE timestamp < ?",
                    (now - self.retention_seconds,),
                )

        try:
            with self._write_lock:
                self._tx_with_retry(_do, what="record_strata_hardware")
        except Exception:
            logger.warning("写入 strata_hardware 失败（本轮硬件样本丢弃）", exc_info=True)

    def get_strata_hardware_range(
        self,
        server_id: str,
        start_ts: float,
        end_ts: float,
        max_points: int = 2000,
    ) -> list[dict]:
        """窗口内的硬件采样（时间升序；超过 max_points 均匀降采样）。"""
        conn = self._connect()
        rows = conn.execute(
            "SELECT * FROM strata_hardware WHERE server_id = ? AND timestamp >= ? AND timestamp <= ? "
            "ORDER BY timestamp ASC",
            (server_id, start_ts, end_ts),
        ).fetchall()
        out = [dict(r) for r in rows]
        if len(out) > max_points:
            step = len(out) / max_points
            out = [out[int(i * step)] for i in range(max_points)]
        return out

    # ---- 1.4.0 性能参数追踪：配置指纹档案 + 请求级长期历史 ----

    def record_perf_config(self, server_id: str, fingerprint: str, config: dict,
                           model: str | None, engine_version: str | None,
                           now: float | None = None,
                           first_seen: float | None = None) -> int | None:
        """
        配置档案 upsert：同 (server_id, fingerprint) 仅更新 last_seen，
        **不新增重复记录**；返回 profile id。失败返回 None（不中断采集）。

        `first_seen` 可选（默认 now）：调用方可传入更早的时刻（如本轮最早
        请求的 start_ts），使"监控启动前已在生效"的配置也能覆盖到该时刻
        之前完成的请求（get_perf_config_profile_at 的回退映射）。
        """
        conn = self._connect()
        now = time.time() if now is None else now
        first_seen = now if first_seen is None else min(first_seen, now)
        cfg_json = _json_dumps(config)

        def _do() -> int:
            with conn:
                row = conn.execute(
                    "SELECT id FROM perf_config_profiles "
                    "WHERE server_id = ? AND fingerprint = ?",
                    (server_id, fingerprint)).fetchone()
                if row:
                    conn.execute(
                        "UPDATE perf_config_profiles SET last_seen = ? WHERE id = ?",
                        (now, row["id"]))
                    return int(row["id"])
                cur = conn.execute(
                    "INSERT INTO perf_config_profiles(server_id, fingerprint, config_json, "
                    "model, engine_version, first_seen, last_seen) VALUES(?,?,?,?,?,?,?)",
                    (server_id, fingerprint, cfg_json, model, engine_version,
                     first_seen, now))
                return int(cur.lastrowid)

        try:
            with self._write_lock:
                pid = self._tx_with_retry(_do, what="record_perf_config")
            self._perf_write_version += 1  # 1.5.0 D4：写入 -> perf 统计缓存失效
            return pid
        except Exception:
            logger.warning("写入 perf_config_profiles 失败（本轮配置档案丢弃）", exc_info=True)
            return None

    def get_perf_config_profile_at(self, server_id: str, ts: float) -> int | None:
        """
        ts 时刻生效的配置档案（1.5.1 #1：事件时间线优先）。

        两级映射（两级都无证据时返回 None = 归属未知）：
        1. perf_config_events：ts <= 给定时刻、profile_id 非空的最晚一条事件
           （同一 ts 并列时按 id DESC —— 后写入的视为更晚观测）。事件时间线
           忠实记录每次生效/观测：A-B-A（配置改回旧参数）能正确归回旧档案；
           profiles 表的 first_seen 只记"首次出现"，表达不了重新生效，
           不再作为主判据（首次与末次出现之间不等于连续生效）。
        2. perf_config_profiles 回退：first_seen <= ts 中最新者——覆盖
           "监控启动前已完成"的请求（record_perf_config 的 first_seen 参数
           把首见提前到首轮事件之前；事件在首轮轮询后才存在）。

        归因只看请求 start_ts：迟到响应/切换后完成的旧请求不受观测时刻影响。
        配置是引擎级的（同服务各实例共享），事件按 server_id 存放，
        实例维度由请求行自带 instance_id 表达。
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT profile_id FROM perf_config_events "
            "WHERE server_id = ? AND ts <= ? AND profile_id IS NOT NULL "
            "ORDER BY ts DESC, id DESC LIMIT 1",
            (server_id, ts)).fetchone()
        if row is not None:
            return int(row["profile_id"])
        row = conn.execute(
            "SELECT id FROM perf_config_profiles WHERE server_id = ? AND first_seen <= ? "
            "ORDER BY first_seen DESC LIMIT 1",
            (server_id, ts)).fetchone()
        return int(row["id"]) if row else None

    def list_perf_configs(self, server_id: str | None = None) -> list[dict]:
        """配置档案列表（first_seen 升序 = 变更历史顺序）。"""
        conn = self._connect()
        if server_id:
            rows = conn.execute(
                "SELECT * FROM perf_config_profiles WHERE server_id = ? "
                "ORDER BY first_seen ASC", (server_id,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM perf_config_profiles ORDER BY first_seen ASC").fetchall()
        return [dict(r) for r in rows]

    def update_perf_config_meta(self, profile_id: int,
                                name=_META_UNSET,
                                note=_META_UNSET) -> bool:
        """
        编辑配置档案名称/备注（仅元数据，不动指纹与窗口）。

        1.5.1 #2 部分更新：参数默认 _META_UNSET = 未提供 = 不改该字段；
        显式传值（含 None）= 更新/清空该字段。perf.js saveEdit 每次只
        提交一个字段——旧版无条件双写 name+note，只改备注会清空名称。

        返回：True = 档案存在且已执行更新；False = 档案不存在（受影响
        行数 0，端点映射 404）；未提供任何字段时仅做存在性检查。
        写失败抛原异常（端点回 500，不再静默吞掉只记 warning）。
        """
        fields: list[str] = []
        args: list = []
        if name is not _META_UNSET:
            fields.append("name = ?")
            args.append(name)
        if note is not _META_UNSET:
            fields.append("note = ?")
            args.append(note)
        conn = self._connect()
        if not fields:
            row = conn.execute(
                "SELECT 1 FROM perf_config_profiles WHERE id = ?",
                (profile_id,)).fetchone()
            return row is not None
        args.append(profile_id)

        def _do() -> int:
            with conn:
                cur = conn.execute(
                    "UPDATE perf_config_profiles SET "
                    + ", ".join(fields) + " WHERE id = ?",
                    tuple(args))
                return cur.rowcount

        with self._write_lock:
            affected = self._tx_with_retry(_do, what="update_perf_config_meta")
        if not affected:
            return False
        self._perf_write_version += 1  # 1.5.0 D4：档案名/备注变化 -> 统计缓存失效
        return True

    def record_perf_request(self, row: dict) -> bool:
        """
        请求级历史落库：去重键 (server_id, instance_id, request_id)，
        INSERT OR IGNORE——同请求重复上报不新增/不覆盖。
        返回 True 表示本轮新插入。失败返回 False（不中断采集）。
        """
        conn = self._connect()

        def _do() -> bool:
            with conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO perf_requests("
                    "server_id, instance_id, request_id, profile_id, start_ts, end_ts, "
                    "duration_s, finish, gen, prompt_tokens, prompt_new, cached_tokens, "
                    "output_tokens, engine_generated, prompt_ms, decode_ms, decode_tok_s, "
                    "first_token_s, queue_s, drafts_offered, drafts_accepted, hit_rate, "
                    "pcie_share, ram_blobs, file_blobs, file_mb, "
                    "reasoning_recoveries, reasoning_repeat_coverage) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tuple(row.get(k) for k in (
                        "server_id", "instance_id", "request_id", "profile_id",
                        "start_ts", "end_ts", "duration_s", "finish", "gen",
                        "prompt_tokens", "prompt_new", "cached_tokens", "output_tokens",
                        "engine_generated", "prompt_ms", "decode_ms", "decode_tok_s",
                        "first_token_s", "queue_s", "drafts_offered", "drafts_accepted",
                        "hit_rate", "pcie_share", "ram_blobs", "file_blobs", "file_mb",
                        "reasoning_recoveries", "reasoning_repeat_coverage")))
                return cur.rowcount > 0

        try:
            with self._write_lock:
                inserted = bool(self._tx_with_retry(_do, what="record_perf_request"))
            if inserted:
                self._perf_write_version += 1  # 1.5.0 D4：仅新插入失效（重复上报被 IGNORE）
            return inserted
        except Exception:
            logger.warning("写入 perf_requests 失败（本轮请求记录丢弃）", exc_info=True)
            return False

    def get_perf_requests(self, server_id: str | None, start_ts: float | None,
                          end_ts: float | None, limit: int = 500,
                          offset: int = 0,
                          profile_id: int | None = None,
                          finish: str | None = None,
                          instance_id: str | None = None,
                          reuse: str | None = None,
                          sort: str = "start_ts",
                          order: str = "desc") -> list[dict]:
        """请求级历史（默认 start_ts 倒序；可选 server/窗口/配置档案筛选）。

        1.4.2 §5 新增筛选：finish（精确匹配结束原因）、instance_id（实例）、
        reuse（请求类型：fresh=无缓存复用 / reused=有缓存复用）。

        1.6 审查修复：end_ts 为开区间上界（start_ts < end_ts）——前端自然日
        范围传 [开始日 00:00, 次日 00:00)，结束日当天 23:59:59.500 这类
        毫秒级请求不再被漏掉（旧版 <= 配 +86399s 会丢）。

        1.6 阶段二：sort/order 服务端排序——排序作用于**完整筛选集**（非仅
        已加载页），白名单外列静默回退 start_ts；id 与主列同向作次级排序，
        OFFSET 分页保持稳定。
        """
        conn = self._connect()
        where, args = [], []
        if server_id:
            where.append("server_id = ?")
            args.append(server_id)
        if start_ts is not None:
            where.append("start_ts >= ?")
            args.append(start_ts)
        if end_ts is not None:
            where.append("start_ts < ?")
            args.append(end_ts)
        if profile_id is not None:
            where.append("profile_id = ?")
            args.append(profile_id)
        if finish:
            where.append("finish = ?")
            args.append(finish)
        if instance_id:
            where.append("instance_id = ?")
            args.append(instance_id)
        if reuse == "fresh":
            where.append("(cached_tokens IS NULL OR cached_tokens = 0)")
        elif reuse == "reused":
            where.append("cached_tokens > 0")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        # 1.6 阶段二：排序白名单（服务端=完整筛选集口径）；id 同向次级排序保分页稳定
        _sort_cols = {"start_ts", "prompt_tokens", "output_tokens",
                      "decode_tok_s", "first_token_s", "finish"}
        col = sort if sort in _sort_cols else "start_ts"
        direction = "ASC" if str(order).lower() == "asc" else "DESC"
        # §1.6.1 ④：limit=None → 不设 LIMIT/OFFSET，单条原子查询取回完整筛选集
        # （CSV 导出全量；并发新增下快照一致、不重不漏）
        if limit is None:
            rows = conn.execute(
                "SELECT * FROM perf_requests" + clause +
                f" ORDER BY {col} {direction}, id {direction}",
                tuple(args)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM perf_requests" + clause +
                # 1.6 #8：主排序列值相同（同秒并发完成）时以自增 id 作第二排序，
                # 保证 OFFSET 分页稳定——否则翻页可能跳行/重复
                f" ORDER BY {col} {direction}, id {direction} LIMIT ? OFFSET ?",
                (*args, limit, offset)).fetchall()
        return [dict(r) for r in rows]

    def count_perf_requests(self, server_id: str | None, start_ts: float | None,
                            end_ts: float | None,
                            profile_id: int | None = None,
                            finish: str | None = None,
                            instance_id: str | None = None,
                            reuse: str | None = None) -> int:
        conn = self._connect()
        where, args = [], []
        if server_id:
            where.append("server_id = ?")
            args.append(server_id)
        if start_ts is not None:
            where.append("start_ts >= ?")
            args.append(start_ts)
        if end_ts is not None:
            where.append("start_ts < ?")
            args.append(end_ts)
        if profile_id is not None:
            where.append("profile_id = ?")
            args.append(profile_id)
        if finish:
            where.append("finish = ?")
            args.append(finish)
        if instance_id:
            where.append("instance_id = ?")
            args.append(instance_id)
        if reuse == "fresh":
            where.append("(cached_tokens IS NULL OR cached_tokens = 0)")
        elif reuse == "reused":
            where.append("cached_tokens > 0")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        return int(conn.execute(
            "SELECT COUNT(*) FROM perf_requests" + clause, args).fetchone()[0])

    def prune_perf_requests(self, before_ts: float) -> int:
        """保留策略：删除 before_ts 之前的请求记录（返回删除行数）。"""
        conn = self._connect()

        def _do() -> int:
            with conn:
                cur = conn.execute(
                    "DELETE FROM perf_requests WHERE start_ts < ?", (before_ts,))
                return cur.rowcount

        try:
            with self._write_lock:
                deleted = int(self._tx_with_retry(_do, what="prune_perf_requests"))
            if deleted:
                self._perf_write_version += 1  # 1.5.0 D4：有删除才失效
            return deleted
        except Exception:
            logger.warning("清理 perf_requests 失败（下轮重试）", exc_info=True)
            return 0

    def prune_perf_config_events(self, before_ts: float) -> int:
        """1.5.0 B12：配置事件时间线清理（与 requests 同 perf.retention_days 口径）。"""
        conn = self._connect()

        def _do() -> int:
            with conn:
                cur = conn.execute(
                    "DELETE FROM perf_config_events WHERE ts < ?", (before_ts,))
                return cur.rowcount

        try:
            with self._write_lock:
                deleted = int(self._tx_with_retry(_do, what="prune_perf_config_events"))
            if deleted:
                self._perf_write_version += 1  # 1.5.0 D4：有删除才失效
            return deleted
        except Exception:
            logger.warning("清理 perf_config_events 失败（下轮重试）", exc_info=True)
            return 0

    def prune_perf_config_profiles(self, before_last_seen: float,
                                   keep_requests_since: float) -> int:
        """1.5.0 B12：配置档案清理——last_seen 早于 cutoff 且**没有被保留中的
        perf_requests 引用**（profile_id）的档案才删：仍被保留请求引用的旧档案
        不孤名（请求详情还能显示配置名），长期不再出现的配置才回收。"""
        conn = self._connect()

        def _do() -> int:
            with conn:
                cur = conn.execute(
                    "DELETE FROM perf_config_profiles WHERE last_seen < ? "
                    "AND id NOT IN (SELECT DISTINCT profile_id FROM perf_requests "
                    "WHERE profile_id IS NOT NULL AND start_ts >= ?)",
                    (before_last_seen, keep_requests_since))
                return cur.rowcount

        try:
            with self._write_lock:
                deleted = int(self._tx_with_retry(_do, what="prune_perf_config_profiles"))
            if deleted:
                self._perf_write_version += 1  # 1.5.0 D4：有删除才失效
            return deleted
        except Exception:
            logger.warning("清理 perf_config_profiles 失败（下轮重试）", exc_info=True)
            return 0

    # ---- 1.4.2 §5：配置事件时间线（perf_config_events） ----

    def record_perf_config_event(self, server_id: str, ts: float, fingerprint: str,
                                 profile_id: int | None = None,
                                 source: str = "poll",
                                 request_count: int | None = None) -> bool:
        """记录一条配置观测事件。失败返回 False（不中断采集）。"""
        conn = self._connect()

        def _do() -> bool:
            with conn:
                cur = conn.execute(
                    "INSERT INTO perf_config_events("
                    "server_id, ts, fingerprint, profile_id, source, request_count) "
                    "VALUES(?,?,?,?,?,?)",
                    (server_id, ts, fingerprint, profile_id, source, request_count))
                return cur.rowcount > 0

        try:
            with self._write_lock:
                ok = bool(self._tx_with_retry(_do, what="record_perf_config_event"))
            if ok:
                self._perf_write_version += 1  # 1.5.0 D4
            return ok
        except Exception:
            logger.warning("写入 perf_config_events 失败（事件丢弃）", exc_info=True)
            return False

    def get_perf_config_events(self, server_id: str | None = None,
                               limit: int = 500,
                               start_ts: float | None = None,
                               end_ts: float | None = None) -> list[dict]:
        """配置事件时间线（ts 倒序）；server_id 为空时跨服务器。

        1.6 阶段一·修复6：start_ts/end_ts 可选窗口过滤（[start_ts, end_ts)，
        左闭右开——与 /api/perf/requests 窗口口径一致）。
        """
        conn = self._connect()
        where, args = [], []
        if server_id:
            where.append("server_id = ?")
            args.append(server_id)
        if start_ts is not None:
            where.append("ts >= ?")
            args.append(start_ts)
        if end_ts is not None:
            where.append("ts < ?")
            args.append(end_ts)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            "SELECT * FROM perf_config_events" + clause +
            " ORDER BY ts DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_perf_config_baseline(self, server_id: str | None,
                                 before_ts: float) -> dict | None:
        """1.6 阶段一·修复6：before_ts 之前最后一条配置事件（窗口起点的既有
        配置状态——时间线首段需要起点）；无事件返回 None。"""
        conn = self._connect()
        where, args = ["ts < ?"], [before_ts]
        if server_id:
            where.insert(0, "server_id = ?")
            args.insert(0, server_id)
        row = conn.execute(
            "SELECT * FROM perf_config_events WHERE " + " AND ".join(where) +
            " ORDER BY ts DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None

    def get_last_perf_config_fingerprint(self, server_id: str) -> str | None:
        """该服务器最近一条配置事件的指纹（无事件返回 None）。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT fingerprint FROM perf_config_events WHERE server_id = ? "
            "ORDER BY ts DESC LIMIT 1", (server_id,)).fetchone()
        return row[0] if row else None

    def diff_perf_request_attribution(self, server_id: str | None = None,
                                       start_ts: float | None = None,
                                       end_ts: float | None = None,
                                       limit: int = 2000) -> list[dict]:
        """
        1.5.1 #1：旧数据只读差异清单（不改写任何表）。

        背景：1.5.1 之前请求归因用 profiles 表 first_seen<=ts 倒序——
        A-B-A 场景（配置改回旧参数）会把重新生效后的请求错归到中间档案。
        现改为事件时间线优先（get_perf_config_profile_at）。本方法对已存
        请求重算"应然归属"并与存量对比：

        - changed=True：事件重算得出不同 profile_id 且有证据 → 原记录已过时
          （可据此评估是否批量重刷；本方法本身不写库）；
        - uncertain=True：重算也无任何事件/档案证据（None）→ 无法可靠修复，
          保留原 profile_id 并标识不确定。

        start_ts/end_ts 按请求 start_ts 过滤；结果按 start_ts 升序、limit 截断。
        """
        conn = self._connect()
        where, args = [], []
        if server_id:
            where.append("server_id = ?")
            args.append(server_id)
        if start_ts is not None:
            where.append("start_ts >= ?")
            args.append(start_ts)
        if end_ts is not None:
            where.append("start_ts < ?")
            args.append(end_ts)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            "SELECT id, server_id, request_id, profile_id, start_ts "
            "FROM perf_requests" + clause + " ORDER BY start_ts ASC LIMIT ?",
            (*args, limit)).fetchall()
        out = []
        for r in rows:
            start = r["start_ts"]
            recomputed = (self.get_perf_config_profile_at(r["server_id"], start)
                          if start is not None else None)
            stored = r["profile_id"]
            uncertain = recomputed is None
            out.append({
                "id": int(r["id"]),
                "server_id": r["server_id"],
                "request_id": r["request_id"],
                "start_ts": start,
                "stored_profile_id": int(stored) if stored is not None else None,
                "recomputed_profile_id": recomputed,
                "uncertain": uncertain,
                "changed": (not uncertain) and (stored != recomputed),
            })
        return out

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def recover_database(src_path, dst_path, probe_cap: int = 200_000) -> dict:
    """
    1.6.0 问题7 + RC 一节：损坏库抢救式重建为新文件（恢复安全契约 v2）。

    真实案例（seed160_offline.db，非优雅退出遗留 WAL 未 checkpoint + 疑似
    不一致拷贝）：quick_check/integrity_check/VACUUM INTO 全部 RAISED
    "database disk image is malformed"（btreeInitPage error 11 / Rowid out
    of order / 2nd reference to page），仅逐表抢救能取出数据。全表
    COUNT(*) 全绿是假象（planner 走完好索引而非表 btree）。

    安全契约（tests/test_db_recovery.py TestRecoverSafety/Classification
    钉扎）：
    1. 前置验证（零副作用）：src 必须存在、是文件、SQLite 头合法；
       src/dst 指向同一文件（路径别名/符号链接/硬链接/大小写差异）即拒绝；
       dst 主文件/-wal/-shm 任一已存在即拒绝——绝不覆盖用户数据。
    2. src 只读 URI（mode=ro）+ 单一读事务：运行中库未 checkpoint 的 WAL
       数据完整可见（快照一致），src 主文件与 -wal 字节绝不回写。
    3. dst 在独占创建的唯一临时文件（mkstemp：<dst 基名>.recover-tmp-<随机>
        .db，同目录同卷；预存同名文件绝不被覆盖/删除）构建后硬链接就位
        （os.link：dst 已存在=恢复期间并发创建 → ValueError 拒绝覆盖；成功
        后才 unlink 临时文件；文件系统不支持硬链接 → 退回 os.replace 并记录
        stats["commit"]="replace_fallback"）；任何异常只清理本次操作创建的
        临时文件，dst 不创建。
    3b. schema 版本与计数器：PRAGMA user_version 从 src 读入写回 dst（恢复
        库不再重跑迁移——旧版 dst=0 → Database 重开触发 v1→v11 全链重跑，
        9 个迁移步骤的 monitor_events 种子 INSERT 翻倍：实测 9→18 条；高于
        CURRENT_SCHEMA_VERSION 的库恢复后仍触发降级保护）；sqlite_sequence
        取 max(src, dst 自动推进)、仅 dst 存在的表、失败显式记录非致命。
    4. 每表拷贝：整表扫描 → RAISED 则抢救（完好索引 rowid 清单 + 逐行
       点查，单行失败跳过并计数）→ 无索引暴力 rowid 1..probe_cap 探测；
       批量插入失败回退逐行（scan_rowwise），失败不静默。
    5. 恢复后核对：integrity_check + foreign_key_check + schema/索引缺失
       比对 + 逐表行数核对 + 配置档案↔请求关联孤儿计数。
    6. 四态分类：ok（全扫描零损失）/ partial（抢救/跳过/索引失败但损失
       可数）/ unknown_loss（probe 模式、点查发现扫描或 COUNT 不可见的
       行、src 计数不可读——损失无界）/ failed（schema 不可读，dst 不
       创建）。索引重建失败、插入失败与无法确定的记录全部显式记录。

    返回 {"status", "tables": {name: {mode, recovered, skipped, ...}},
    "totals", "index_failures", "unknown", "checks"}；兼容旧 "tables"/
    "totals" 键。
    """
    src_s, dst_s = os.fspath(src_path), os.fspath(dst_path)

    # ---- 1. 前置验证（零副作用：不触碰任何文件）----
    if not os.path.exists(src_s):
        raise ValueError(f"源数据库不存在: {src_s}")
    if not os.path.isfile(src_s):
        raise ValueError(f"源路径不是普通文件: {src_s}")
    src_real, dst_real = os.path.realpath(src_s), os.path.realpath(dst_s)
    # samefile 要求两端存在——dst 不存在时仅做规范化路径比较
    if ((os.path.exists(dst_s) and os.path.samefile(src_real, dst_real))
            or os.path.normcase(src_real) == os.path.normcase(dst_real)):
        raise ValueError(
            f"src 与 dst 指向同一文件（不接受别名/符号链接/硬链接）: {src_s}")
    for side in ("", "-wal", "-shm"):
        if os.path.exists(dst_s + side):
            raise ValueError(
                f"dst 已存在（含 WAL/SHM 附属），拒绝覆盖: {dst_s + side}")
    with open(src_s, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise ValueError(f"不是 SQLite 数据库（文件头不符）: {src_s}")

    # 独占创建唯一临时文件（mkstemp=O_EXCL）：旧命名 dst.recover-tmp<PID>
    # 会撞上预存同名文件（PID 复用/同进程并发/上次崩溃残留），异常清理会把它
    # 一并删除。新命名 <dst basename>.recover-tmp-<随机>.db 与 dst 同目录
    # （同卷可硬链接），清理只会删除本次操作实际创建的文件。
    _tmp_fd, tmp_s = tempfile.mkstemp(
        prefix=f"{os.path.basename(dst_s)}.recover-tmp-", suffix=".db",
        dir=os.path.dirname(dst_s) or ".")
    os.close(_tmp_fd)
    stats: dict = {"status": "failed",
                   "tables": {},
                   "totals": {"tables": 0, "salvaged": 0, "skipped_rows": 0},
                   "index_failures": [], "unknown": [], "checks": {}}
    src = dst = None
    finalized = False
    try:
        # ---- 2. src 只读单事务（运行中库一致性 + WAL 不改）----
        uri = Path(src_s).resolve().as_uri() + "?mode=ro"
        src = sqlite3.connect(uri, uri=True)
        src.isolation_level = None
        src.execute("BEGIN")
        try:
            schema = list(src.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name"))
        except sqlite3.DatabaseError as e:
            stats["error"] = f"schema 不可读: {e}"
            return stats  # failed：dst 不创建
        tables = [r[1] for r in schema if r[0] == "table"]
        stats["totals"]["tables"] = len(tables)

        # schema 版本保留：旧版不读 user_version → dst 恒为 0 → Database 重开
        # 时 v1→v11 全链重跑，9 个迁移步骤的 monitor_events 种子 INSERT 重复
        # 执行（实测复现：9 条变 18 条）。保留后 v11 库恢复后仍为 v11；高于
        # CURRENT_SCHEMA_VERSION 的库恢复后仍触发 _connect 的只读 incompatible
        # 降级保护（不会降为 0 再自动迁移）。
        try:
            src_user_version = int(src.execute("PRAGMA user_version").fetchone()[0])
        except (sqlite3.Error, TypeError, ValueError):
            src_user_version = 0
        stats["user_version"] = src_user_version

        # ---- 3. dst 临时文件构建（表先建；索引失败显式记录）----
        dst = sqlite3.connect(tmp_s)
        dst.isolation_level = None
        for _typ, _name, sql in schema:
            if _typ == "table":
                dst.execute(sql)
        for _typ, name, sql in schema:
            if _typ == "index":
                try:
                    dst.execute(sql)
                except sqlite3.Error as e:
                    stats["index_failures"].append(
                        {"index": name, "error": str(e)})
        # 写回 schema 版本（PRAGMA 不支持参数占位，int 插值安全）
        dst.execute(f"PRAGMA user_version = {src_user_version}")

        # ---- 4. 每表拷贝（同一 src 事务快照）----
        for t in tables:
            cols = [r[1] for r in dst.execute(f"PRAGMA main.table_info({t})")]
            ph = ",".join("?" * len(cols))
            rec: dict = {}
            try:
                rows = src.execute(f"SELECT * FROM main.{t}").fetchall()
            except sqlite3.DatabaseError:
                rows = None
            if rows is not None:
                try:
                    dst.execute("BEGIN")
                    dst.executemany(
                        f"INSERT INTO main.{t} VALUES ({ph})", rows)
                    dst.execute("COMMIT")
                    rec = {"mode": "scan", "recovered": len(rows), "skipped": 0}
                except sqlite3.Error as e:
                    # 批量插入失败 → 逐行回退，失败逐个计数（不静默吞掉）
                    dst.execute("ROLLBACK")
                    dst.execute("BEGIN")
                    copied = skipped = 0
                    for row in rows:
                        try:
                            dst.execute(
                                f"INSERT INTO main.{t} VALUES ({ph})", row)
                            copied += 1
                        except sqlite3.Error:
                            skipped += 1
                    dst.execute("COMMIT")
                    rec = {"mode": "scan_rowwise", "recovered": copied,
                           "skipped": skipped,
                           "note": f"批量插入失败，回退逐行: {e}"}
                    # 计数核对：扫描到但被 dst schema 拒绝的行（如 UNIQUE
                    # 重复——唯一索引损坏丢条目会让重复行进入源表）显式
                    # 记录，不静默丢弃
                    rec["src_count"] = len(rows)
                    if copied < len(rows):
                        rec["missing_rows"] = len(rows) - copied
            else:
                idxs = [r[0] for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name=? AND name NOT LIKE 'sqlite_%'", (t,))]
                rowids = None
                for ix in idxs:
                    try:
                        rowids = [r[0] for r in src.execute(
                            f"SELECT rowid FROM main.{t} INDEXED BY {ix}")]
                        rec["via_index"] = ix
                        break
                    except sqlite3.DatabaseError:
                        continue
                probe = rowids is None
                if probe:
                    rowids = range(1, probe_cap + 1)
                copied = skipped = 0
                dst.execute("BEGIN")
                for rid in rowids:
                    try:
                        row = src.execute(
                            f"SELECT * FROM main.{t} WHERE rowid=?",
                            (rid,)).fetchone()
                    except sqlite3.DatabaseError:
                        row = None
                        skipped += 1
                    if row is not None:
                        dst.execute(
                            f"INSERT INTO main.{t} VALUES ({ph})", row)
                        copied += 1
                dst.execute("COMMIT")
                rec["mode"] = "probe" if probe else "salvage"
                rec["recovered"] = copied
                rec["skipped"] = skipped
                stats["totals"]["salvaged"] += 1
                # 计数核对：src COUNT 尽力而为（表损坏时 COUNT 也可能不可读）
                try:
                    src_count = src.execute(
                        f"SELECT COUNT(*) FROM main.{t}").fetchone()[0]
                    rec["src_count"] = src_count
                    if copied > src_count:
                        rec["extra_rows"] = copied - src_count
                        rec["note"] = ("点查/索引发现整表扫描或 COUNT 不可见的行"
                                       "——btree 遍历与点查差异，行真实存在但完整性"
                                       "不可保证")
                    elif copied < src_count:
                        rec["missing_rows"] = src_count - copied
                except sqlite3.DatabaseError:
                    rec["src_count"] = "unreadable"
            stats["totals"]["skipped_rows"] += rec["skipped"]
            stats["tables"][t] = rec

        # ---- 5. 压实 ----
        try:
            dst.execute("VACUUM")
        except sqlite3.DatabaseError as e:
            stats["vacuum_error"] = str(e)

        # ---- 5b. sqlite_sequence（AUTOINCREMENT 计数器）保留 ----
        # 显式 rowid 插入已把 dst 自身 sequence 推进到 max(rowid)；src 的 seq
        # 更高时（历史删除过尾部行/损坏）取较大值——否则新记录 ID 会回用旧值、
        # 与历史引用冲突。仅处理 dst 存在的表；失败非致命（显式记录）。放在
        # VACUUM 之后，以其结果为准。
        seq_failures: list = []
        try:
            src_seq = src.execute(
                "SELECT name, seq FROM main.sqlite_sequence").fetchall()
        except sqlite3.Error:
            src_seq = []
        for _sname, _sseq in src_seq:
            if _sname not in tables:
                continue
            try:
                _cur = dst.execute(
                    "SELECT seq FROM main.sqlite_sequence WHERE name=?",
                    (_sname,)).fetchone()
            except sqlite3.Error:
                _cur = None  # dst 尚无 sqlite_sequence——INSERT 会创建它
            try:
                if _cur is None or _sseq > _cur[0]:
                    # sqlite_sequence 无主键/唯一约束——INSERT OR REPLACE 不会
                    # 冲突而是插出第二行（fetchone 取到旧值）。先 DELETE 再
                    # INSERT 保证单行；dst 自动推进 ≤ src seq（dst 行 ⊆ src
                    # 行），取 src 值安全。
                    dst.execute(
                        "DELETE FROM main.sqlite_sequence WHERE name=?",
                        (_sname,))
                    dst.execute(
                        "INSERT INTO main.sqlite_sequence(name, seq)"
                        " VALUES (?, ?)", (_sname, _sseq))
            except sqlite3.Error as e:
                seq_failures.append({"table": _sname, "error": str(e)})
        if seq_failures:
            stats["sequence_failures"] = seq_failures

        # ---- 6. 恢复后核对 ----
        try:
            integrity = [r[0] for r in dst.execute(
                "PRAGMA integrity_check").fetchall()]
        except sqlite3.DatabaseError as e:
            integrity = [f"raised: {e}"]
        fk = [list(r) for r in dst.execute(
            "PRAGMA foreign_key_check").fetchall()]
        src_objs = {"tables": set(), "indexes": set()}
        try:
            for typ, name in src.execute(
                    "SELECT type, name FROM sqlite_master "
                    "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"):
                if typ == "table":
                    src_objs["tables"].add(name)
                elif typ == "index":
                    src_objs["indexes"].add(name)
        except sqlite3.DatabaseError:
            pass
        dst_objs = {"tables": set(), "indexes": set()}
        for typ, name in dst.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"):
            if typ == "table":
                dst_objs["tables"].add(name)
            elif typ == "index":
                dst_objs["indexes"].add(name)
        schema_missing = sorted(src_objs["tables"] - dst_objs["tables"])
        index_missing = sorted(src_objs["indexes"] - dst_objs["indexes"])
        count_mismatch = []
        for t, rec in stats["tables"].items():
            got = dst.execute(
                f"SELECT COUNT(*) FROM main.{t}").fetchone()[0]
            if got != rec.get("recovered"):
                count_mismatch.append({"table": t,
                                       "expected": rec.get("recovered"),
                                       "got": got})
        orphan_profile = None
        if ("perf_requests" in dst_objs["tables"]
                and "perf_config_profiles" in dst_objs["tables"]):
            try:
                orphan_profile = dst.execute(
                    "SELECT COUNT(*) FROM main.perf_requests r "
                    "LEFT JOIN main.perf_config_profiles p "
                    "ON r.profile_id = p.id "
                    "WHERE r.profile_id IS NOT NULL AND p.id IS NULL"
                ).fetchone()[0]
            except sqlite3.Error:
                orphan_profile = None
        checks = {"integrity": integrity, "foreign_key": fk,
                  "schema_missing": schema_missing,
                  "index_missing": index_missing,
                  "count_mismatch": count_mismatch}
        if orphan_profile is not None:
            checks["orphan_profile_requests"] = orphan_profile
        stats["checks"] = checks

        # ---- 7. 四态分类 ----
        # unknown：probe 模式（超帽不可知）/ 点查多于 COUNT（行真实但遍历
        # 不可见）/ src 计数不可读（隐藏行不可验证）/ 缺失数超出已计数跳过
        # （索引缺条目）。损失已被跳过计数完全解释的不算 unknown。
        unknown = []
        for t, rec in stats["tables"].items():
            if (rec.get("mode") == "probe"
                    or rec.get("extra_rows")
                    or rec.get("src_count") == "unreadable"
                    or rec.get("missing_rows", 0) > rec.get("skipped", 0)):
                unknown.append(t)
        stats["unknown"] = sorted(unknown)
        lossy = (any(rec.get("mode") in ("salvage", "scan_rowwise")
                     for rec in stats["tables"].values())
                 or stats["totals"]["skipped_rows"] > 0
                 or bool(stats["index_failures"])
                 or "vacuum_error" in stats
                 or any(r != "ok" for r in integrity)
                 or bool(fk) or bool(schema_missing)
                 or bool(index_missing) or bool(count_mismatch)
                 or bool(orphan_profile))
        if unknown:
            stats["status"] = "unknown_loss"
        elif lossy:
            stats["status"] = "partial"
        else:
            stats["status"] = "ok"

        # ---- 8. 最终提交——真正不覆盖 ----
        # os.replace 无条件覆盖 dst：恢复期间由其他进程新建的目标文件会被静默
        # 吞掉。硬链接就位：os.link 在 dst 已存在时抛 FileExistsError（原子；
        # tmp 与 dst 同目录必同卷），成功后才 unlink 临时文件。文件系统不支持
        # 硬链接（罕见）→ 退回 os.replace 并显式记录。
        dst.close()
        dst = None
        try:
            os.link(tmp_s, dst_s)
        except FileExistsError:
            raise ValueError(
                f"dst 已存在（恢复期间并发创建），拒绝覆盖: {dst_s}")
        except OSError:
            os.replace(tmp_s, dst_s)
            stats["commit"] = "replace_fallback"
        else:
            stats["commit"] = "hardlink"
            try:
                os.unlink(tmp_s)
            except OSError:
                pass  # 孤儿临时文件无害（如杀软锁），dst 已就位
        finalized = True
        return stats
    finally:
        if src is not None:
            try:
                src.close()
            except sqlite3.Error:
                pass
        if dst is not None:
            try:
                dst.close()
            except sqlite3.Error:
                pass
        if not finalized:
            for side in ("", "-wal", "-shm"):
                try:
                    if os.path.exists(tmp_s + side):
                        os.remove(tmp_s + side)
                except OSError:
                    pass
