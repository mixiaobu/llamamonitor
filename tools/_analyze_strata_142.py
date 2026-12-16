# -*- coding: utf-8 -*-
"""v1.4.2 §1 深入分析：派生路径 + 已保存响应的结构解析。"""
import json
import os
import sys
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(ROOT, "_live_test", "strata142")
BASE = "http://127.0.0.1:9091"
MID = "qwen4-35b-a3b-ud-q8_k_xl"


def get(path, timeout=5):
    req = urllib.request.Request(BASE + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def load(name):
    with open(os.path.join(D, name), encoding="utf-8") as f:
        return json.load(f)


def main():
    enc = urllib.parse.quote(MID, safe="")
    # 1) 派生路径
    for p in ["/v1/models/" + enc, "/models/" + enc, "/props?model=" + enc]:
        try:
            code, body = get(p)
            print("DERIVED %s -> %d (%d bytes)" % (p, code, len(body)))
            if code == 200:
                name = "derived_" + p.replace("?", "_").replace("=", "-").replace("/", "_")
                with open(os.path.join(D, name), "wb") as f:
                    f.write(body)
                try:
                    j = json.loads(body.decode("utf-8"))
                    print("  keys:", list(j.keys())[:20] if isinstance(j, dict) else type(j).__name__)
                except Exception:
                    pass
        except Exception as e:
            print("DERIVED %s -> ERR %r" % (p, e))

    # 2) /metrics engine 全量
    m = load("_metrics.txt")
    print("\n== /metrics top keys:", list(m.keys()))
    print("== engine ==")
    print(json.dumps(m.get("engine"), ensure_ascii=False, indent=1))

    # 3) /v1/telemetry 全量
    t = load("_v1_telemetry.txt")
    print("\n== /v1/telemetry ==")
    print(json.dumps(t, ensure_ascii=False, indent=1))

    # 4) /config keys
    c = load("_config.txt")
    print("\n== /config ==")
    print(json.dumps(c, ensure_ascii=False, indent=1))

    # 5) /v1/status 全量
    s = load("_v1_status.txt")
    print("\n== /v1/status ==")
    print(json.dumps(s, ensure_ascii=False, indent=1))

    # 6) /props 安全部分（排除 chat_template / 路径）
    pr = load("_props.txt")
    print("\n== /props (safe subset) ==")
    safe = {k: v for k, v in pr.items()
            if k not in ("chat_template",) and not isinstance(v, str)}
    print(json.dumps(safe, ensure_ascii=False, indent=1)[:3000])
    print("props all keys:", list(pr.keys()))
    for k in ("model_path", "model_description", "build_info", "build_config", "modalities"):
        if k in pr:
            print("props[%s] =" % k, json.dumps(pr[k], ensure_ascii=False)[:400])

    # 7) /metrics?requests=all 摘要
    ra = load("_metrics_requests-all.txt")
    print("\n== /metrics?requests=all ==")
    print("top keys:", list(ra.keys()))
    print("requests_kept:", ra.get("requests_kept"), "requests len:", len(ra.get("requests") or []))
    reqs = ra.get("requests") or []
    if reqs:
        allkeys = {}
        for r in reqs:
            for k, v in r.items():
                allkeys.setdefault(k, set()).add(type(v).__name__)
        print("request row field union:")
        for k in sorted(allkeys):
            print("  %-28s %s" % (k, sorted(allkeys[k])))
        print("\nnewest row:")
        print(json.dumps(reqs[0], ensure_ascii=False, indent=1))
        print("\noldest row:")
        print(json.dumps(reqs[-1], ensure_ascii=False, indent=1))
    for k in ("totals", "conversation_cache", "hardware", "hardware_static", "history", "time", "live"):
        if k in ra:
            print("\n== ra[%s] ==" % k)
            print(json.dumps(ra[k], ensure_ascii=False, indent=1)[:2500])

    # 8) /status /slots 全量（小）
    print("\n== /status ==")
    print(json.dumps(load("_status.txt"), ensure_ascii=False))
    print("== /slots ==")
    print(json.dumps(load("_slots.txt"), ensure_ascii=False))
    print("\nDONE-ANALYZE")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()