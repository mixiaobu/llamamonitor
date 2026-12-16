# -*- coding: utf-8 -*-
"""v1.4.2 §1 真实 Strata 接口探测（只读 GET）。

- 地址/鉴权读自 TokenMonitor 现有配置（%LOCALAPPDATA%\\LlamaMonitor\\config.json），
  密钥只用于请求头，绝不打印。
- 敏感路径（/status /props /settings /config /api/requests /mcp）的原始响应
  只落到 _live_test/strata142/（未跟踪目录，用后删除），控制台仅输出结构摘要。
- 不发起任何推理请求；连续样本靠被动轮询观察状态迁移。
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error
import urllib.parse

BASE_FALLBACK = "http://127.0.0.1:9091"
CFG = os.path.join(os.environ.get("LOCALAPPDATA", ""), "LlamaMonitor", "config.json")
OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "_live_test", "strata142")
SENSITIVE = {"/status", "/props", "/settings", "/config", "/api/requests", "/mcp",
             "/v1/status", "/slots"}

PATHS = [
    "/health", "/api/health", "/v1/telemetry", "/metrics", "/metrics?requests=all",
    "/status", "/slots", "/v1/status", "/props", "/v1/models", "/models",
    "/config", "/settings", "/api/expert-heat", "/api/requests", "/mcp",
]


def load_cfg():
    url, key = BASE_FALLBACK, None
    try:
        with open(CFG, encoding="utf-8") as f:
            cfg = json.load(f)
        ls = cfg.get("llama_server") or {}
        url = (ls.get("url") or url).rstrip("/")
        key = ls.get("api_key") or None
    except Exception as e:
        print("cfg read fail (%s) -> fallback %s" % (e, url))
    return url, key


def get(url_base, key, path, timeout=5, accept="application/json"):
    req = urllib.request.Request(url_base + path, headers={"Accept": accept})
    if key:
        req.add_header("Authorization", "Bearer " + key)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return {
                "path": path, "http": r.status,
                "ct": (r.headers.get("Content-Type") or "").split(";")[0],
                "bytes": len(body), "time_s": round(time.time() - t0, 3),
                "body": body,
            }
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()
        except Exception:
            pass
        return {"path": path, "http": e.code, "ct": "", "bytes": len(body),
                "time_s": round(time.time() - t0, 3), "body": body}
    except Exception as e:
        return {"path": path, "http": None, "ct": "", "bytes": 0,
                "time_s": round(time.time() - t0, 3), "body": b"",
                "err": repr(e)}


def struct_summary(obj, depth=0, max_depth=2):
    """敏感端点的结构摘要：键 + 类型 + 容器长度，不含值。"""
    pad = "  " * depth
    if isinstance(obj, dict):
        out = []
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and depth < max_depth:
                out.append("%s%s: %s(len=%d)" % (pad, k, type(v).__name__, len(v)))
                out.append(struct_summary(v, depth + 1, max_depth))
            elif isinstance(v, list):
                out.append("%s%s: list(len=%d)" % (pad, k, len(v)))
            else:
                tv = type(v).__name__
                if v is None:
                    out.append("%s%s: null" % (pad, k))
                elif isinstance(v, (int, float, bool)):
                    out.append("%s%s: %s" % (pad, k, tv))
                else:
                    out.append("%s%s: str(len=%d)" % (pad, k, len(str(v))))
        return "\n".join(x for x in out if x)
    return ""


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    base, key = load_cfg()
    print("base=%s api_key=%s" % (base, "yes" if key else "no"))
    matrix = []
    for p in PATHS:
        r = get(base, key, p)
        name = p.replace("?", "_").replace("=", "-").replace("/", "_")
        fp = os.path.join(OUT_DIR, name + (".txt" if r["http"] == 200 else ".err"))
        try:
            with open(fp, "wb") as f:
                f.write(r["body"])
        except Exception:
            pass
        row = {"path": p, "http": r["http"], "ct": r["ct"], "bytes": r["bytes"],
               "time_s": r["time_s"]}
        if r.get("err"):
            row["err"] = r["err"]
        elif r["http"] == 200:
            # 非敏感：打印小预览；敏感：仅结构摘要
            bare = p.split("?")[0]
            if bare in SENSITIVE:
                try:
                    row["struct"] = struct_summary(json.loads(r["body"].decode("utf-8", "replace")))
                except Exception as e:
                    row["struct"] = "parse fail: %r" % (e,)
            else:
                try:
                    txt = r["body"].decode("utf-8", "replace")
                    row["preview"] = txt[:260].replace("\n", " ")
                except Exception:
                    pass
        matrix.append(row)
        print(json.dumps(row, ensure_ascii=False)[:600])

    # Prometheus 两个变体
    for p, acc in [("/metrics?format=prometheus", "text/plain"),
                   ("/metrics/prometheus", "text/plain")]:
        r = get(base, key, p, accept=acc)
        name = "prom" + p.replace("?", "_").replace("=", "-").replace("/", "_")
        with open(os.path.join(OUT_DIR, name + ".txt"), "wb") as f:
            f.write(r["body"])
        fams = set()
        try:
            for line in r["body"].decode("utf-8", "replace").splitlines():
                if line.startswith("# TYPE "):
                    fams.add(line.split(" ")[2])
        except Exception:
            pass
        print(json.dumps({"path": p, "http": r["http"], "bytes": r["bytes"],
                          "families": sorted(fams)}, ensure_ascii=False)[:900])

    # /v1/models 派生路径
    model_ids = []
    try:
        with open(os.path.join(OUT_DIR, "_v1_models.json"), encoding="utf-8") as f:
            m = json.load(f)
        model_ids = [x.get("id") for x in (m.get("data") or []) if x.get("id")]
    except Exception:
        pass
    print("model_ids:", model_ids)
    for mid in model_ids:
        enc = urllib.parse.quote(mid, safe="")
        for p in ["/v1/models/" + enc, "/models/" + enc, "/props?model=" + enc]:
            r = get(base, key, p)
            print(json.dumps({"path": p, "http": r["http"], "bytes": r["bytes"]},
                             ensure_ascii=False))
            if r["http"] == 200:
                name = "derived_" + p.replace("?", "_").replace("=", "-").replace("/", "_")
                with open(os.path.join(OUT_DIR, name + ".txt"), "wb") as f:
                    f.write(r["body"])

    with open(os.path.join(OUT_DIR, "matrix.json"), "w", encoding="utf-8") as f:
        json.dump(matrix, f, ensure_ascii=False, indent=1)
    print("DONE matrix ->", OUT_DIR)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()