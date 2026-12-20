"""
验收②（1.6.0）：历史页深分页——服务端 cursor 分页契约（1000+ 行）。

前端 _histFetchChunks 按 cursor 以服务端单页上限（gaps le=200 / events
le=100）分块重拉已加载范围；本测试钉扎后端契约（旧版无任何 cursor 测试）：
- 1200 行 gaps 以 limit=200 分页 → 6 页，并集=全集、无重复、顺序保持；
- 连续插入：页 1 与页 2 之间插入更新行 → 后续页不重复、不丢失（cursor
  为 ts_id，新行在 cursor 之上不再出现；重新拉首页则新行置顶）；
- events 端点同契约（limit=100；排除迁移种子 'migration' 事件）。

跨线程契约（同 test_throughput_gaps RC3 模式）：schema 在主线程建好后
db._conn=None 重置，灌数用独立 sqlite3.connect；TestClient __enter__ 常驻
portal——分页多次请求同线程，避免 SQLite 跨线程 ProgrammingError。

运行：python -m unittest discover -s tests -p "test_history_pagination.py" -v
"""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from collector import MetricsCollector
from configutil import make_config
from db import Database
from metrics_parser import parse_metrics
from server import build_app

GAP_COLS = ("start_timestamp, end_timestamp, duration_seconds, source, reason,"
            " token_recoverable, possible_token_loss, resolved")
EV_COLS = "timestamp, event_type, severity, source, details_json"


def _mk_client(tmp: Path):
    db = Database(tmp / "hist.db")
    collector = MetricsCollector(make_config(), db)

    async def _fetch_parsed():
        return parse_metrics(
            "llamacpp:prompt_tokens_total 100\n"
            "llamacpp:tokens_predicted_total 50\n")
    collector._fetch_parsed = _fetch_parsed

    async def _fetch_slots():
        return None
    collector._fetch_slots = _fetch_slots
    app = build_app(db, collector)
    return db, TestClient(app)


class TestHistoryCursorPagination(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.db, self.client = _mk_client(self.tmp)
        self.db._connect()        # 主线程建 schema（迁移+种子事件）
        self.db._conn = None      # 重置：应用连接在 portal 线程懒建（跨线程契约）
        self.client.__enter__()   # 常驻 portal：分页多次请求同线程
        self.addCleanup(self.client.__exit__, None, None, None)
        self.now = int(time.time())
        conn = sqlite3.connect(str(self.db.path), timeout=5)
        # 1200 条 gaps：start_timestamp 互异、全部落在最近 24h（默认范围内）
        # id i+1 ↔ start = now-(1200-i)*60 → start 降序 = id 降序（1200..1）
        conn.executemany(
            f"INSERT INTO data_gaps({GAP_COLS}) VALUES(?,?,?,?,?,?,?,?)",
            [(self.now - (1200 - i) * 60, self.now - (1200 - i) * 60 + 30,
              30.0, "llama", "server_offline", 1, 0, 1)
             for i in range(1200)])
        # 350 条事件：timestamp = now-10-i*10（降序）；id 连续（迁移种子在前）。
        # 端点范围是半开区间 timestamp < int(end_ts=请求时刻 now)——ts=now 的
        # 事件在同秒请求下会被排除（跨秒又包含 → 竞态假阴 349/350），故从
        # now-10 起倒退，稳定落在区间内。
        conn.executemany(
            f"INSERT INTO monitor_events({EV_COLS}) VALUES(?,?,?,?,?)",
            [(self.now - 10 - i * 10, "monitor_start", "info", "collector", "{}")
             for i in range(350)])
        conn.commit()
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _paginate(self, url, key, limit, max_pages=20):
        seen, cursor, pages = [], None, 0
        while pages < max_pages:
            params = {"limit": str(limit)}
            if cursor:
                params["cursor"] = cursor
            d = self.client.get(url, params=params).json()
            arr = d.get(key) or []
            seen.extend(arr)
            pages += 1
            if not d.get("has_more") or not arr or not d.get("next_cursor"):
                return seen
            cursor = d["next_cursor"]
        return seen

    def test_gaps_1200_rows_full_pagination(self):
        """1200 行 gaps 以 limit=200 分页 → 并集=全集、无重复、id 严格降序。"""
        seen = self._paginate("/api/history/gaps", "gaps", 200)
        ids = [g["id"] for g in seen]
        self.assertEqual(len(ids), 1200, "并集=全集（6 页 cursor 链）")
        self.assertEqual(len(set(ids)), 1200, "无重复")
        self.assertEqual(ids, list(range(1200, 0, -1)), "顺序保持（start 降序）")

    def test_gaps_continuous_insert_between_pages(self):
        """页 1 与页 2 之间插入 50 条更新 gaps → cursor 续拉不重复不丢失；
        重新拉首页则新行置顶（id 1250..1201 降序）。"""
        d1 = self.client.get("/api/history/gaps",
                             params={"limit": "200"}).json()
        self.assertEqual(len(d1["gaps"]), 200)
        first_ids = [g["id"] for g in d1["gaps"]]
        conn = sqlite3.connect(str(self.db.path), timeout=5)
        conn.executemany(
            f"INSERT INTO data_gaps({GAP_COLS}) VALUES(?,?,?,?,?,?,?,?)",
            [(self.now - 50 + i, self.now - 50 + i + 10,
              10.0, "gpu", "unknown", 1, 0, 1)
             for i in range(50)])
        # 新行 start = now-50..now-1：全部比现有最大 start（now-60）更新（在
        # cursor 之上、续拉不重复），又全部 < int(end_ts=请求时刻)——不能用
        # 未来时间戳（半开区间 timestamp < end_ts 会把未来行整体排除）。
        conn.commit()
        conn.close()
        # cursor 续拉后续页：新行在 cursor 之上，不应重复出现
        seen = list(first_ids)
        cur = d1.get("next_cursor")
        pages = 0
        while cur and pages < 20:
            d = self.client.get("/api/history/gaps",
                                params={"limit": "200", "cursor": cur}).json()
            arr = d.get("gaps") or []
            seen.extend(g["id"] for g in arr)
            pages += 1
            if not d.get("has_more") or not arr:
                break
            cur = d.get("next_cursor")
        self.assertEqual(len(seen), 1200, "旧全集仍完整（连续插入不丢失）")
        self.assertEqual(len(set(seen)), 1200, "连续插入不重复")
        # 重新拉首页：50 条新行置顶（id 1250..1201 降序）
        d2 = self.client.get("/api/history/gaps",
                             params={"limit": "200"}).json()
        top = [g["id"] for g in d2["gaps"][:50]]
        self.assertEqual(top, list(range(1250, 1200, -1)),
                         "新插入行置顶（start 降序）")

    def test_events_350_rows_pagination(self):
        """350 行 events 以 limit=100 分页 → 并集=全集、无重复、时间降序
        （排除迁移种子 'migration' 事件）。"""
        seen = self._paginate("/api/events", "events", 100)
        mine = [e for e in seen if e.get("event_type") == "monitor_start"]
        self.assertEqual(len(mine), 350, "并集=全集（4 页 cursor 链）")
        ids = [e["id"] for e in mine]
        self.assertEqual(len(set(ids)), 350, "无重复")
        ts = [e["timestamp"] for e in mine]
        self.assertEqual(ts, sorted(ts, reverse=True), "顺序保持（timestamp 降序）")


if __name__ == "__main__":
    unittest.main()