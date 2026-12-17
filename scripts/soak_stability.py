# v1.5.0 阶段六：长时间真实运行稳定性观察（soak）。源自 _live_test/soak_150.py（1.5.0 发布用）。
# 只读旁路：每分钟采样一次服务进程 RSS / DB 体积 / 调度器审计 / 关键端点
# 健康度 / 日志 ERROR 增量；服务器运行满 30 分钟与 120 分钟各设检查点。
# 用法: python scripts/soak_stability.py [base_url] [minutes] [interval_s]
#   base_url 默认 http://127.0.0.1:8912（端口用于定位服务进程）；minutes 默认 120；interval 默认 60。
# 日志/DB/结果文件默认取 <repo>/_live_test/ 下 1.5.0 开发实例的同名文件。
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import psutil

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8912"
MINUTES = int(sys.argv[2]) if len(sys.argv) > 2 else 120
INTERVAL = int(sys.argv[3]) if len(sys.argv) > 3 else 60
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = os.path.join(ROOT, "_live_test")
PORT = urllib.parse.urlparse(BASE).port or 8912
LOG = os.path.join(WORK, "dev150_server_d.log")
DB = os.path.join(WORK, "dev140.db")
OUT = os.path.join(WORK, "soak_150_result.json")

ENDPOINTS = [
    "/api/status", "/api/overview", "/api/summary", "/api/daily",
    "/api/gpu/live", "/api/system/live", "/api/strata/live",
    "/api/perf/stats", "/api/scheduler/audit", "/api/today-hourly",
]
ERR_RE = re.compile(r"ERROR|CRITICAL|Traceback")


def get_json(path, timeout=15):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "soak-150"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    return json.loads(body), (time.perf_counter() - t0) * 1000.0


def server_pid():
    for c in psutil.net_connections(kind="inet"):
        if c.laddr and c.laddr.port == PORT and c.status == psutil.CONN_LISTEN:
            return c.pid
    return None


def err_count():
    if not os.path.exists(LOG):
        return 0
    n = 0
    with open(LOG, "rb") as f:
        for raw in f:
            try:
                if ERR_RE.search(raw.decode("utf-8", "replace")):
                    n += 1
            except Exception:  # noqa: BLE001
                pass
    return n


def main():
    pid = server_pid()
    if pid is None:
        print(f"FATAL: no listener on {PORT}")
        return 2
    proc = psutil.Process(pid)
    start_wall = time.time()
    boot = proc.create_time()
    samples = []
    consec_fail = 0
    worst_fail = 0
    hard_fail = None
    err0 = err_count()
    db0 = os.path.getsize(DB) if os.path.exists(DB) else 0
    cp30 = False
    print(f"soak start: pid={pid} boot={time.strftime('%H:%M:%S', time.localtime(boot))} "
          f"duration={MINUTES}min interval={INTERVAL}s", flush=True)
    while True:
        elapsed = time.time() - start_wall
        if elapsed >= MINUTES * 60:
            break
        rec = {"t_min": round(elapsed / 60.0, 1),
               "uptime_min": round((time.time() - boot) / 60.0, 1)}
        try:
            rec["rss_mb"] = round(proc.memory_info().rss / 1048576.0, 1)
        except Exception as e:  # noqa: BLE001
            rec["rss_mb"] = None
            rec["rss_err"] = str(e)[:60]
        rec["db_mb"] = round(os.path.getsize(DB) / 1048576.0, 2) if os.path.exists(DB) else 0
        fails = []
        lat = []
        audit = None
        for p in ENDPOINTS:
            try:
                data, ms = get_json(p)
                lat.append(ms)
                if p == "/api/scheduler/audit" and isinstance(data, dict):
                    tasks = data.get("tasks") or []
                    dist = {}
                    for t in tasks:
                        st = t.get("staleness")
                        s = st.get("status", "?") if isinstance(st, dict) else (st or "?")
                        dist[s] = dist.get(s, 0) + 1
                    audit = {"n": len(tasks), "dist": dist,
                             "runs": sum(int(t.get("runs") or 0) for t in tasks)}
            except Exception as e:  # noqa: BLE001
                fails.append({"path": p, "err": str(e)[:80]})
        rec["fail_count"] = len(fails)
        if fails:
            rec["fails"] = fails[:4]
        rec["status_p50_ms"] = round(sorted(lat)[len(lat) // 2], 1) if lat else None
        rec["status_max_ms"] = round(max(lat), 1) if lat else None
        rec["audit"] = audit
        rec["log_errors"] = err_count()
        if fails:
            consec_fail += 1
            worst_fail = max(worst_fail, consec_fail)
            if consec_fail >= 2 and hard_fail is None:
                hard_fail = f"t={rec['t_min']}min 连续 {consec_fail} 次采样有端点失败: {fails[:2]}"
        else:
            consec_fail = 0
        # 30 分钟检查点（按服务器 uptime）
        if not cp30 and rec["uptime_min"] >= 30:
            cp30 = True
            ok = not hard_fail and rec["log_errors"] - err0 <= 20
            print(f"[checkpoint 30min] uptime={rec['uptime_min']} rss={rec['rss_mb']}MB "
                  f"fails={rec['fail_count']} log_err_delta={rec['log_errors'] - err0} "
                  f"-> {'PASS' if ok else 'FAIL'}", flush=True)
            rec["checkpoint_30min"] = "PASS" if ok else "FAIL"
        samples.append(rec)
        print(f"[{rec['t_min']:>6}min] uptime={rec['uptime_min']} rss={rec['rss_mb']}MB "
              f"db={rec['db_mb']}MB fails={rec['fail_count']} p50={rec['status_p50_ms']}ms "
              f"log_err={rec['log_errors']}", flush=True)
        time.sleep(max(1.0, INTERVAL - (time.time() - start_wall - elapsed)))
    rss = [s["rss_mb"] for s in samples if s.get("rss_mb")]
    growth = round(rss[-1] - rss[0], 1) if len(rss) >= 2 else 0
    verdict = "PASS"
    reasons = []
    if hard_fail:
        verdict = "FAIL"
        reasons.append(hard_fail)
    if growth > 200:
        verdict = "FAIL"
        reasons.append(f"RSS 增长 {growth}MB > 200MB")
    if rec.get("log_errors", 0) - err0 > 50:
        verdict = "FAIL"
        reasons.append(f"日志 ERROR 增量 {rec['log_errors'] - err0} > 50")
    result = {
        "verdict": verdict, "reasons": reasons,
        "pid": pid, "duration_min": MINUTES, "samples": len(samples),
        "server_uptime_min_final": samples[-1]["uptime_min"] if samples else None,
        "rss_mb_first": rss[0] if rss else None, "rss_mb_last": rss[-1] if rss else None,
        "rss_mb_max": max(rss) if rss else None, "rss_growth_mb": growth,
        "db_mb_first": samples[0]["db_mb"] if samples else None,
        "db_mb_last": samples[-1]["db_mb"] if samples else None,
        "log_errors_first": err0, "log_errors_last": rec.get("log_errors"),
        "worst_consecutive_fail_samples": worst_fail,
        "checkpoint_30min": next((s.get("checkpoint_30min") for s in samples
                                  if s.get("checkpoint_30min")), None),
        "audit_final": samples[-1].get("audit") if samples else None,
        "samples_brief": [{"t_min": s["t_min"], "uptime_min": s["uptime_min"],
                           "rss_mb": s.get("rss_mb"), "db_mb": s.get("db_mb"),
                           "fails": s.get("fail_count"),
                           "p50": s.get("status_p50_ms"),
                           "log_errors": s.get("log_errors")} for s in samples],
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in result.items() if k != "samples_brief"},
                     ensure_ascii=False, indent=1), flush=True)
    print(f"RESULT -> {OUT}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())