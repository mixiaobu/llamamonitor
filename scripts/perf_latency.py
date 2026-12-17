# v1.5.0 阶段一/阶段五：API 延迟基线测量（p50/p95/max + 响应体积）。源自 _live_test/perf_baseline_150.py。
# 只读。用法: python scripts/perf_latency.py [base_url] [rounds] [out_json]
#   base_url 默认 http://127.0.0.1:8912；rounds 默认 20；out_json 可选（给出时把结果 JSON 写到该路径，父目录自动创建）。
import json
import os
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8912"
ROUNDS = int(sys.argv[2]) if len(sys.argv) > 2 else 20
OUT = sys.argv[3] if len(sys.argv) > 3 else None

ENDPOINTS = [
    "/api/status",
    "/api/summary",
    "/api/realtime",
    "/api/strata/live",
    "/api/system/live",
    "/api/gpu/live",
    "/api/overview",
    "/api/throughput",
    "/api/today-hourly",
    "/api/gpu/daily",
    "/api/system/daily",
    "/api/perf/requests?limit=50",
    "/api/perf/configs",
    "/api/perf/stats",
    "/api/history/summary?days=7",
    "/api/config",
]


def get(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "perf-baseline"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=15) as r:
        body = r.read()
    return (time.perf_counter() - t0) * 1000.0, len(body)


def pct(vals, p):
    vals = sorted(vals)
    k = min(len(vals) - 1, max(0, int(round((len(vals) - 1) * p))))
    return vals[k]


def main():
    rows = []
    for path in ENDPOINTS:
        lat, size = [], 0
        for _ in range(ROUNDS):
            try:
                ms, size = get(path)
                lat.append(ms)
                time.sleep(0.05)
            except Exception as e:  # noqa: BLE001
                rows.append({"path": path, "error": str(e)[:80]})
                lat = None
                break
        if lat is None:
            continue
        rows.append({
            "path": path, "n": len(lat), "bytes": size,
            "p50_ms": round(pct(lat, 0.50), 2),
            "p95_ms": round(pct(lat, 0.95), 2),
            "max_ms": round(max(lat), 2),
        })
    text = json.dumps(rows, ensure_ascii=False, indent=1)
    print(text)
    if OUT:
        parent = os.path.dirname(os.path.abspath(OUT))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"RESULT -> {OUT}")


if __name__ == "__main__":
    main()