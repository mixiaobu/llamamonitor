# -*- coding: utf-8 -*-
"""§12-R5 节七：unattr 账本规模 + 空闲写放大测量。

对 1/30/180/365/1000 天分别构建 unattr 账本（每天 72 键 = 24 小时 × 3 字段，
单 epoch、单 provider/server），随后测量：
- 行数 / 库文件大小（账本规模增长）
- _book_requests 空闲轮（无请求 + delta 空）P50/P95 —— 记账读成本随账本增长
  （_book_requests 每轮读全部历史 unattr：db.py:1800-1809 SELECT LIKE 前缀）
- total_changes（200 空闲轮累计）—— §七 fix#3「只写变化余额」（db.py:1929-1934
  比对读取快照 _orig_unattr，未变化键跳过）→ 空闲轮 ≈ 0；修复前会每轮重写
  全部非零键（≈ 行数 / 轮），即空闲写放大。

运行：python measure_r5_writeamp.py（仓库根目录）。
"""
import os
import statistics
import tempfile
import time
from datetime import datetime, timedelta

from db import Database

EPOCH = "1000.0"
PROVIDER, SERVER = "strata", "meas"
FIELDS = ("prompt_tokens", "cached_tokens", "output_tokens")
ROUNDS = 200
WARMUP = 5


def measure(days):
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "m.db")
        db = Database(path, wal=False)
        conn = db._connect()
        # 构建 D 天 unattr 账本：24 小时 × 3 字段 = 72 键/天
        start = datetime(2024, 1, 1)
        rows = []
        for d in range(days):
            date = (start + timedelta(days=d)).strftime("%Y-%m-%d")
            for h in range(24):
                for f in FIELDS:
                    rows.append((
                        f"strata:recon:unattr:{PROVIDER}:{SERVER}:{EPOCH}:"
                        f"{date}:{h}:{f}",
                        100.0))
        conn.executemany(
            "INSERT INTO state(metric_name, value) VALUES(?, ?)", rows)
        conn.commit()
        rowcount = conn.execute(
            "SELECT COUNT(*) FROM state "
            "WHERE metric_name LIKE 'strata:recon:unattr:%'").fetchone()[0]
        db_size = os.path.getsize(path)

        now = time.time()
        daily_date = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        newly = []
        args = (conn, [], EPOCH, (PROVIDER, SERVER), now, daily_date, newly)
        for _ in range(WARMUP):
            db._book_requests(*args, delta={})
        times = []
        base = conn.total_changes
        for _ in range(ROUNDS):
            t0 = time.perf_counter()
            db._book_requests(*args, delta={})
            times.append((time.perf_counter() - t0) * 1000.0)
        changes = conn.total_changes - base
        db.close()
        times.sort()
        p50 = statistics.median(times)
        p95 = times[max(0, int(len(times) * 0.95) - 1)]
        return rowcount, db_size, p50, p95, changes


if __name__ == "__main__":
    print(f"{'days':>5} | {'unattr_rows':>11} | {'db_KB':>9} | "
          f"{'idle_p50_ms':>11} | {'idle_p95_ms':>11} | {'changes_200':>11}")
    print("-" * 78)
    for days in (1, 30, 180, 365, 1000):
        rc, sz, p50, p95, ch = measure(days)
        print(f"{days:>5} | {rc:>11} | {sz / 1024:>9.1f} | "
              f"{p50:>11.3f} | {p95:>11.3f} | {ch:>11}")