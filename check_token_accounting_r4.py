"""TokenMonitor 4a2cbc6 补充回归。放仓库根目录，使用项目测试环境执行
python check_token_accounting_r4.py -v
依赖已入库的 check_token_accounting_r3.py，沿用原模拟上游、时钟及临时数据库。
每个检查从 BASE 开始。累计量顺序是含缓存输入、复用、输出。
数据库预期顺序是新计算输入、复用、输出。随机用例的期望直接从逐请求真值累加。
"""
import asyncio
from datetime import datetime
import logging
from pathlib import Path
import random
import sys
import unittest

import httpx

for directory in (Path.cwd(), Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent):
    if (directory / "check_token_accounting_r3.py").is_file():
        sys.path.insert(0, str(directory))
        break

import check_token_accounting_r3 as r3

BASE, END, PROMPT = r3.BASE, r3.END, r3.PROMPT
ONE, MID, D1, D2, T = r3.ONE, r3.MID, r3.D1, r3.D2, r3.T
request = r3.request


class Supplement(unittest.TestCase):
    def setUp(self):
        self.s = r3.TokenChecks()
        self.s.setUp()
        self.addCleanup(self.s.tearDown)

    def send(self, counters, rows, dt=2, epoch=1000.0):
        packet = r3.payload(counters, rows)
        packet["totals"]["since"] = epoch
        self.s.set_endpoint("/metrics", packet)
        self.s.run_round(advance=dt)
        self.assertIsNone(self.s.collector.last_db_error)

    def split(self, interim, end=END, reused=3072):
        self.s.begin()
        row = request(c=reused)
        self.send(interim, [row])
        self.send(end, [row])
        self.send(end, [row])
        self.s.check_days({D1: (4096 - reused, reused, 512)})
        self.assertEqual(asyncio.run(self.s.views()), (
            4608, 4608 - reused, round(100 * reused / 4096, 2), 4608, 4608))

    def test_control_same_round(self):
        self.split(END)

    def test_output_late(self):
        self.split((14096, 5072, 700))

    def test_reuse_late(self):
        self.split((14096, 2000, 1212))

    def test_reuse_and_output_late(self):
        self.split(PROMPT)

    def test_fully_cached_detail_first(self):
        self.split(BASE, (14096, 6096, 1212), 4096)

    def test_settled_yesterday_not_debited(self):
        # 两次完成相隔不到 300 秒。第一笔已结算，不可再冲减。
        self.s.begin(MID - 15)
        a = request("A", MID - 13, 1, 4096, 0, 64)
        b = request("B", MID + 1, 1)
        self.send((14096, 2000, 764), [a], 5)
        self.send((18192, 2000, 764), [a], 13)
        self.send((18192, 5072, 1276), [a, b])
        self.s.check_days({D1: (4096, 0, 64), D2: ONE})

    def test_no_phantom_balance_after_cache_correction(self):
        self.s.begin(MID - 10)
        a = request("A", MID - 8, 0.25)
        b = request("B", MID + 1, 0.25, 2048, 0, 64)
        self.send(PROMPT, [], 4)
        self.send(END, [a], 2)
        self.s.check_days({D1: ONE})
        self.send(END, [a, b], 7)
        self.send((16144, 5072, 1276), [a, b])
        self.s.check_days({D1: ONE, D2: (2048, 0, 64)})

    def test_no_borrow_across_epochs(self):
        self.s.begin(MID - 10)
        b = request("B", MID + 1.5, 0.25)
        self.send(END, [], 5)
        self.send(BASE, [], 6, MID + 0.1)
        self.send(BASE, [b], 3, MID + 0.1)
        self.send(END, [b], 3, MID + 0.1)
        self.s.check_days({D1: ONE, D2: ONE})

    def test_absent_requests_key_then_list(self):
        self.s.begin(MID - 10)
        self.send(END, None, 12)
        self.send(END, [request(start=MID - 3, duration=4)])
        self.s.check_days({D1: ONE})

    def test_replay_cached_after_prune(self):
        self.s.begin()
        a = request(c=4096)
        counters = (14096, 6096, 1212)
        self.send(counters, [a])
        self.send(counters, [], 49 * 3600)
        self.s.reopen()
        self.send(counters, [a])
        self.s.check_days({D1: (0, 4096, 512)})

    def test_replay_old_detail_with_new_unassigned_delta(self):
        self.s.begin()
        a = request()
        self.send(END, [a])
        self.send(END, [], 49 * 3600)
        self.s.reopen()
        self.send((18192, 8144, 1724), [a])
        self.s.check_days({D1: ONE, "2026-12-22": ONE})

    async def hours(self):
        app = r3.build_app(self.s.db, self.s.collector)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1") as client:
            response = await client.get("/api/today-hourly")
            response.raise_for_status()
            return {h["hour"]: h["logical_tokens"] for h in response.json()["hours"]
                    if h["logical_tokens"]}

    def test_unassigned_hour_stable_during_idle(self):
        self.s.begin()
        self.send(END, [])
        self.assertEqual(asyncio.run(self.hours()), {12: 4608})
        self.send(END, [], 3600)
        self.assertEqual(asyncio.run(self.hours()), {12: 4608})
        self.send((18192, 8144, 1724), [], 3600)
        self.assertEqual(asyncio.run(self.hours()), {12: 4608, 14: 4608})

    def simulate(self, split):
        rng = random.Random(41057)
        self.s.begin()
        counters = BASE
        expected = {}
        first = None
        failures = 0
        for i in range(1000):
            dt = rng.choice([1, 2, 3, 5, 10, 30, 60])
            when = self.s.clock.now()
            rows = []
            for j in range(10):
                p = rng.randrange(128, 2049)
                c = rng.randrange(0, p + 1)
                o = rng.randrange(1, 257)
                ts = when + 0.01 * (j + 1)
                rows.append(request(f"i{10*i+j}", ts, 0.25, p, c, o))
                day = datetime.fromtimestamp(ts).date().isoformat()
                prev = expected.get(day, (0, 0, 0))
                expected[day] = (prev[0] + p - c, prev[1] + c, prev[2] + o)
            fields = ("prompt_tokens", "reused", "output_tokens")
            nxt = tuple(counters[k] + sum(r[f] for r in rows) for k, f in enumerate(fields))
            # 两组使用完全相同的请求和随机序列。掩码 bit0/1/2 对应输入/缓存/输出。
            mask = rng.choice([0, 1, 3, 5, 7])
            interim = tuple(nxt[k] if not split or mask & (1 << k) else counters[k]
                            for k in range(3))
            self.send(interim, rows, dt)
            self.send(nxt, rows, dt)
            counters = nxt
            got = self.s.days("daily_usage")
            sources = self.s.days("daily_usage_by_source")
            if got != expected or sources != expected:
                failures += 1
                if first is None:
                    first = (i + 1, dict(expected), got, sources)
        print(f"split={split}, batches_off={failures}, first={first}, "
              f"expected={expected}, got={got}", flush=True)
        self.assertEqual(failures, 0, "每批第二轮累计量已齐，应逐批核对三个字段")

    def test_10k_control(self):
        self.simulate(False)

    def test_10k_split(self):
        self.simulate(True)


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    unittest.main(verbosity=2)

