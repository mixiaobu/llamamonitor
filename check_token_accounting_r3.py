"""TokenMonitor §12-R3 离线复核，针对 eecdb89，使用项目现有测试依赖。
从仓库根目录运行 python check_token_accounting_r3.py -v
可只跑一项，如 python check_token_accounting_r3.py TokenChecks.test_prompt_first
使用临时 SQLite 库、模拟 Strata 和进程内 HTTP，不读写用户库，不连接真实网关。
失败表示当前结果与所列预期不符。运行时不需要修改版本号或构建安装包。
"""
import asyncio
import logging
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path

import httpx

here = Path(__file__).resolve().parent
root = next((p for p in (Path.cwd(), here, here.parent)
             if (p / "tests/test_strata_collector.py").is_file()
             and (p / "strata_collector.py").is_file()), None)
if root is None:
    raise SystemExit("请从 LlamaMonitor 仓库根目录运行本文件。")
sys.path[:0] = [str(root), str(root / "tests")]

from db import Database
from server import build_app
from strata_collector import StrataCollector
from test_strata_collector import StrataCollectorTestBase

# 输入为 Strata 的累计 (含缓存输入, 复用, 输出)，期望为 (新计算, 复用, 输出)。
BASE = (10000, 2000, 700)
PROMPT = (14096, 2000, 700)
CACHE = (10000, 5072, 700)
END = (14096, 5072, 1212)
ONE = (1024, 3072, 512)  # 逻辑 4608，计算 1536，复用率 75%
T = int(datetime(2026, 12, 20, 12).timestamp())
MID = int(datetime(2026, 12, 21).timestamp())
D1, D2 = "2026-12-20", "2026-12-21"


def payload(counters, requests):
    p, c, o = counters
    out = {
        "totals": {"prompt_tokens": p, "reused": c, "output_tokens": o,
                   "since": 1000.0, "drafts_offered": 0, "drafts_accepted": 0,
                   "prompt_ms": 1000.0, "decode_ms": 2000.0},
        "live": {"state": "idle", "running": 0, "outside_slots": 0, "waiting": 0},
    }
    if requests is not None:  # 明确区分键缺失和空数组
        out["requests"] = requests
    return out


def request(rid="r1", start=T + 1, duration=0.5, p=4096, c=3072, o=512):
    return {"id": rid, "time": start, "duration_s": duration, "finish": "stop",
            "prompt_tokens": p, "prompt_total": p, "prompt_read": p - c,
            "reused": c, "output_tokens": o, "prompt_ms": 100., "decode_ms": 200.}


class TokenChecks(StrataCollectorTestBase):
    def begin(self, now=T):
        self.clock.set_wall(now)
        self.sample(BASE, [], 0)

    def sample(self, counters, requests, seconds=2):
        self.set_endpoint("/metrics", payload(counters, requests))
        self.run_round(advance=seconds)

    def reopen(self):
        path = self.db.path
        self.db.close()
        self.db = Database(path)
        self.collector = StrataCollector(self.cfg, self.db, clock=self.clock)
        self._install_mocks()

    def days(self, table):
        rows = self.db._connect().execute(
            "SELECT date, SUM(prompt_tokens), SUM(cached_tokens), SUM(output_tokens) "
            f"FROM {table} GROUP BY date ORDER BY date")
        return {r[0]: tuple(r[1:]) for r in rows if any(r[1:])}

    def check_days(self, expected):
        # 核对整个库，避免检查两天时漏掉第三天的残留。
        self.assertEqual({t: self.days(t) for t in ("daily_usage", "daily_usage_by_source")},
                         {"daily_usage": expected, "daily_usage_by_source": expected})

    async def views(self):
        transport = httpx.ASGITransport(app=build_app(self.db, self.collector))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            async def read(path, key):
                resp = await client.get(path)
                resp.raise_for_status()
                return resp.json()[key]
            overview = await read("/api/overview", "usage_today")
            summary = await read("/api/usage-summary?days=1", "totals")
            hours = await read("/api/today-hourly", "hours")
            return (overview["logical_tokens"], overview["compute_tokens"],
                    overview["cache_reuse_rate_percent"], summary["logical_tokens"],
                    sum(h["logical_tokens"] for h in hours))

    def single(self, series):
        self.begin()
        for counters, requests in series:
            self.sample(counters, requests)
        self.assertEqual(asyncio.run(self.views()), (4608, 1536, 75, 4608, 4608),
                         "概览逻辑量、计算量、复用率、用量汇总、小时之和")
        self.check_days({D1: ONE})

    def test_simultaneous(self):
        self.single([(END, [request()])])

    def test_cache_first(self):
        self.single([(CACHE, []), (END, [request()])])

    def test_prompt_first_without_key(self):
        self.single([(PROMPT, None), (END, None)])

    def test_prompt_first(self):
        self.single([(PROMPT, []), (END, [request()])])

    def test_request_first(self):
        self.single([(BASE, [request()]), (END, [request()])])

    def test_totals_first(self):
        self.single([(END, []), (END, [request()])])

    def test_key_disappears(self):
        self.begin()
        self.sample(PROMPT, [])
        self.sample(END, None)
        self.sample((15120, 5072, 1276), None)
        self.check_days({D1: (2048, 3072, 576)})

    def test_midnight_daily(self):
        self.begin(MID - 10)
        self.sample(END, [request(start=MID - 3, duration=4)], 12)
        self.check_days({D1: ONE})

    def test_midnight_hourly_contract(self):
        # 单独的产品口径检查。若现有接口保留采集时间，应给用量视图增加按开始时间聚合的接口。
        self.begin(MID - 10)
        self.sample(END, [request(start=MID - 3, duration=4)], 12)
        views = asyncio.run(self.views())
        self.assertEqual(views[3:], (0, 0), "今天的日汇总和按归属时间的小时之和")

    def test_late_detail_after_midnight(self):
        self.begin(MID - 10)
        self.sample(END, [], 9)
        self.sample(END, [request(start=MID - 3, duration=1)], 3)
        self.check_days({D1: ONE})

    def test_first_write_rollback(self):
        self.begin(MID - 10)
        r = request(start=MID - 3, duration=4)
        conn = self.db._connect()
        conn.execute("CREATE TEMP TRIGGER stop_book BEFORE INSERT ON strata_booked_requests "
                     "BEGIN SELECT RAISE(ABORT, 'simulated SQL error'); END;")
        try:
            try:
                self.sample(END, [r], 12)
            except sqlite3.IntegrityError as exc:
                self.assertIn("simulated SQL error", str(exc))
        finally:
            conn.execute("DROP TRIGGER stop_book")
        self.check_days({})
        self.sample(END, [r], 3)
        self.sample(END, [r])
        self.check_days({D1: ONE})

    def test_missing_reused_then_complete(self):
        self.begin(MID - 10)
        r = request(start=MID - 3, duration=4)
        incomplete = dict(r)
        del incomplete["reused"]
        self.sample(END, [incomplete], 12)
        self.sample(END, [r], 3)
        self.check_days({D1: ONE})

    def test_out_of_order_completion(self):
        self.begin(MID - 10)
        first = request("long", MID - 3, 6)
        second = request("short", MID + 1, 0.5)
        self.sample(END, [second], 12)
        self.sample((18192, 8144, 1724), [first, second])
        self.check_days({D1: ONE, D2: ONE})

    def truncated(self, cold):
        self.begin(MID - 10)
        rows = [request(f"id-{i}", MID - 9 + i * 0.4, 0.1, 100, 25, 10)
                for i in range(20)]
        counters = (12000, 2500, 900)
        self.sample(counters, rows[-12:], 12)
        if cold:
            self.set_endpoint(self.collector.metrics_rel_path + "?requests=all",
                              payload(counters, rows))
            asyncio.run(self.collector._backfill_perf_requests())
            self.assertEqual(self.db._connect().execute(
                "SELECT COUNT(*) FROM perf_requests").fetchone()[0], 20)
            self.sample(counters, rows[-12:])
        else:
            self.sample(counters, rows)
        self.check_days({D1: (1500, 500, 200)})

    def test_cold_backfill(self):
        self.truncated(True)

    def test_larger_hot_list(self):
        self.truncated(False)

    def test_restart_after_reset(self):
        self.begin()
        self.sample(END, [request()])
        self.db.reset_statistics(now=self.clock.now())
        self.reopen()
        self.sample(END, [request()])
        self.check_days({})
        self.sample((18192, 8144, 1724), [request(), request("fresh", T + 5)])
        self.check_days({D1: ONE})

    def test_replay_49h(self):
        self.begin()
        self.sample(END, [request()])
        self.sample(END, [request()], 49 * 3600)
        self.reopen()
        self.sample(END, [request()])
        self.check_days({D1: ONE})


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    unittest.main(verbosity=2)

