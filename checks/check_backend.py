"""TokenMonitor v1.5.0 regression checks. Run from the project root with Python 3.12.
Uses temporary files, the project's loopback fakes and an in-process ASGI client.
"""
import asyncio
import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from contextlib import asynccontextmanager
from datetime import datetime

ROOT = Path.cwd()
if not (ROOT / "strata_collector.py").exists() or not (ROOT / "tests" / "fakeservers.py").exists():
    raise SystemExit("Run from the TokenMonitor project root.")
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
sys.dont_write_bytecode = True
if sys.platform != "win32":
    # Import adapters only. These checks do not exercise Windows functionality.
    import mimetypes
    mimetypes.init()
    sys.modules.setdefault("winreg", types.ModuleType("winreg"))
    if not hasattr(ctypes, "WINFUNCTYPE"):
        ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE

import httpx
from config import get_default_config, load_config
from configutil import make_config
from db import Database
from fakeservers import FakeLlamaServer, FakeStrataServer
from server import build_app, build_collector
from strata_collector import StrataCollector
from version import __version__

@asynccontextmanager
async def service(tmp, kind):
    fake = (FakeStrataServer() if kind == "strata" else FakeLlamaServer()).start()
    try:
        cfg = get_default_config()
        cfg["llama_server"].update(provider=kind, url=fake.url, api_key="")
        cfg["collector"]["poll_interval_seconds"] = 5
        cfg["gpu"]["enabled"] = False
        cfg["system"]["enabled"] = False
        cfg["updates"]["check_enabled"] = False
        cfg["backup"]["automatic"] = False
        cfg["database"]["path"] = str(tmp / "service.db")
        file = tmp / "config.json"
        file.write_text(json.dumps(cfg), encoding="utf-8")
        loaded = load_config(file)
        db = Database(tmp / "service.db")
        try:
            collector, _ = build_collector(loaded.config, db, provider=kind)
            app = build_app(db, collector, loaded)
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234), raise_app_exceptions=False)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", trust_env=False) as api:
                    await asyncio.sleep(0.1)
                    try:
                        yield api, db, collector
                    finally:
                        await asyncio.sleep(0.12)
        finally:
            db.close()
    finally:
        fake.stop()

def sample(spec, at=None, rid=None):
    return {"engine":{"model":"example","kv":"int8","spec":spec,"context":1048576},
            "requests":[] if rid is None else [{"id":rid,"time":at,"duration_s":1,"output_tokens":90}]}

def run_async(fn):
    from functools import wraps
    @wraps(fn)
    def run(self):
        return asyncio.run(fn(self))
    return run

class Checks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.db = Database(self.tmp / "local.db")
        self.addCleanup(self.db.close)
        self.c = StrataCollector(make_config(url="http://127.0.0.1:19001",poll_interval=2),self.db)

    def test_return_to_profile(self):
        c, db, t = self.c, self.db, int(time.time()) - 400
        for i,spec in enumerate([2,4,2]):
            at = t + 100*i
            c._persist_perf(sample(spec), at)
            c._persist_perf(sample(spec, at+1, f"r{i}"), at+5)
        ids = [e["profile_id"] for e in reversed(db.get_perf_config_events(c.server_id))]
        got = [r["profile_id"] for r in reversed(db.get_perf_requests(c.server_id,None,None,10))]
        self.assertEqual(len(ids),3)
        self.assertIsNotNone(ids[0])
        self.assertEqual(ids[0],ids[2])
        self.assertNotEqual(ids[0],ids[1])
        self.assertEqual(got,ids,"request profiles must agree with A-B-A events")

    def test_identical_profile_on_new_server(self):
        c, db, t = self.c, self.db, int(time.time()) - 100
        c._persist_perf(sample(2), t)
        sid = c.server_id
        cfg = make_config(url="http://127.0.0.1:19002",poll_interval=2)
        c.apply_config_update(cfg,["llama_server.url"])
        self.assertNotEqual(sid,c.server_id)
        c._persist_perf(sample(2),t+10)
        c._persist_perf(sample(2,t+11,"r1"),t+15)
        profiles = db.list_perf_configs(c.server_id)
        rows = db.get_perf_requests(c.server_id,None,None,10)
        self.assertEqual(len(profiles),1,"new server must have its own profile")
        self.assertEqual(rows[0]["profile_id"],profiles[0]["id"])
        # 1.6 #4 strengthened: new identity records a startup event;
        # the old server's profile stays untouched (first_seen not pushed).
        events = db.get_perf_config_events(c.server_id)
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]["source"],"startup")
        old = db.list_perf_configs(sid)
        self.assertEqual(len(old),1)
        self.assertAlmostEqual(old[0]["first_seen"],t)

    def test_gap_split(self):
        for start,end,expected in [
            ("2026-12-15 23:50","2026-12-16 00:10",[600,600]),
            ("2026-12-12 23:50","2026-12-13 00:00",[600,0])]:
            d1,d2=start[:10],end[:10]
            self.db.record_gap(datetime.fromisoformat(start).timestamp(),datetime.fromisoformat(end).timestamp(),"test","offline")
            batched=self.db.get_gap_stats_by_day(d1,d2)
            for source,rows in [("batched",batched),("single",{d:self.db.get_gap_stats(d) for d in (d1,d2)})]:
                with self.subTest(source=source,start=start):
                    self.assertEqual([rows[d]["total_gap_seconds"] for d in (d1,d2)],expected)

    @run_async
    async def test_warm_after_save(self):
        async with service(self.tmp,"strata") as (api,_,_collector):
            async def warm():
                tasks=(await api.get("/api/scheduler/audit")).json()["tasks"]
                return next(v for v in tasks if v["name"]=="strata-warm")
            await asyncio.sleep(0.1)
            before=await warm()
            self.assertEqual(before["interval_ms"],5000)
            res=await api.put("/api/config",json={"collector":{"poll_interval_seconds":2}})
            self.assertIn("collector.poll_interval_seconds",res.json()["hot_applied"])
            self.assertEqual((await api.get("/api/config")).json()["collector"]["poll_interval_seconds"],2)
            await asyncio.sleep(0.25)
            applied=await warm()
            self.assertEqual(applied["interval_ms"],2000,applied)
            # When the registry reports the new interval, also verify real runs.
            await asyncio.sleep(4.35)
            after=await warm()
            self.assertGreaterEqual(after["runs"]-before["runs"],2)

    @run_async
    async def test_warm_after_save_60_to_2(self):
        # 1.6 #3: 长→短周期（60→2）——set_interval 唤醒旧等待并重锚 deadline=now+新周期，
        # 改后首轮延时≈新周期（2s），既非旧周期（60s）也非旧周期剩余时间。
        async with service(self.tmp,"strata") as (api,_,_collector):
            async def warm():
                tasks=(await api.get("/api/scheduler/audit")).json()["tasks"]
                return next(v for v in tasks if v["name"]=="strata-warm")
            r=await api.put("/api/config",json={"collector":{"poll_interval_seconds":60}})
            self.assertIn("collector.poll_interval_seconds",r.json()["hot_applied"])
            await asyncio.sleep(0.25)
            self.assertEqual((await warm())["interval_ms"],60000)
            before=await warm()
            r2=await api.put("/api/config",json={"collector":{"poll_interval_seconds":2}})
            self.assertIn("collector.poll_interval_seconds",r2.json()["hot_applied"])
            await asyncio.sleep(0.25)
            applied=await warm()
            self.assertEqual(applied["interval_ms"],2000,applied)
            # 首轮约在新周期（2s）后到达：若 set_interval 未接通，此刻仍无轮次（旧周期 60s）
            await asyncio.sleep(2.6)
            after=await warm()
            self.assertGreaterEqual(after["runs"]-before["runs"],1)

    @run_async
    async def test_invalid_config_rejection(self):
        async with service(self.tmp,"strata") as (api,_,_collector):
            path = self.tmp / "config.json"
            before = path.read_bytes()
            r = await api.put("/api/config",json={"collector":{"poll_interval_seconds":0}})
            self.assertEqual(r.status_code,400)
            self.assertEqual(path.read_bytes(),before)
            self.assertEqual((await api.get("/api/config")).json()["collector"]["poll_interval_seconds"],5)

    @run_async
    async def test_metadata_independent(self):
        async with service(self.tmp,"strata") as (api,db,c):
            pid=db.record_perf_config(c.server_id,"probe",{"model":"test"},"test","0")
            db.update_perf_config_meta(pid,"old name","old note")
            url=f"/api/perf/configs/{pid}/meta"
            async def pair():
                items=(await api.get("/api/perf/configs")).json()["configs"]
                entry=next(v for v in items if v["id"]==pid)
                return entry["name"],entry["note"]
            self.assertEqual((await api.put(url,json={"note":"new note"})).status_code,200)
            with self.subTest(field="note"):
                self.assertEqual(await pair(),("old name","new note"))
            self.assertEqual((await api.put(url,json={"name":"new name"})).status_code,200)
            with self.subTest(field="name"):
                self.assertEqual(await pair(),("new name","new note"))
            with self.subTest(field="missing"):
                self.assertEqual((await api.put("/api/perf/configs/999999/meta",json={"name":"x"})).status_code,404)

    @run_async
    async def test_llama_analysis_endpoints(self):
        async with service(self.tmp,"llamacpp") as (api,_,_collector):
            self.assertEqual((await api.get("/api/overview")).status_code,200)
            self.assertEqual((await api.get("/api/realtime")).status_code,200)
            for name in ["configs","requests","requests.csv","stats","config-events","config-diff"]:
                with self.subTest(endpoint=name):
                    result=await api.get("/api/perf/"+name)
                    self.assertLess(result.status_code,500,"unsupported capabilities must not raise internal errors")
            # 1.6 #7: capability status is explicit (not 500, not fake-empty)
            body=(await api.get("/api/perf/configs")).json()
            self.assertFalse(body["capability"]["request_level"])
            self.assertTrue(body["capability"]["reason"])
            self.assertEqual(body["configs"],[])

if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    print("TokenMonitor",__version__,"| Python",sys.version.split()[0],sys.platform)
    with tempfile.TemporaryDirectory() as scratch:
        os.environ["LOCALAPPDATA"]=scratch
        os.environ["LLAMAMONITOR_CONFIG"]=str(Path(scratch)/"config.json")
        result=unittest.main(verbosity=2,exit=False)
    sys.exit(0 if result.result.wasSuccessful() else 1)
