"""1.6 问题6：采集链路间隔验证——真实服务 + Fake Strata / Fake llama.cpp。

验证 collector.poll_interval_seconds 在三层一致（每阶段独立判定）：
  1) 配置层：PUT /api/config 返回 hot_applied，GET 读回新值；
  2) 调度层：/api/scheduler/audit 的 strata-warm / llama-warm interval_ms 同步跟随；
  3) 行为层：DB live_samples 写入速率 ≈ 1/poll_interval（timestamp 为整秒，
     故按窗口速率判定而非相邻差值），且实时采样（HOT /metrics）恒 ~1s，
     不随 poll_interval 变化。

场景：
  - Strata：服务以 poll=2 启动，热改 2→3→5→1（验证热生效路径，不重启）；
  - llama.cpp：服务以 poll=5 启动，热改 5→3（抽查第二后端链路）。
  （60→2 长改短场景由 checks/check_backend.py:166-172 覆盖。）

用法：.venv-final\\Scripts\\python.exe scripts\\verify_intervals.py
退出码：0=全部通过，1=存在失败。中间产物（配置/日志/DB）在 _live_test/verify_intervals/。
"""
from __future__ import annotations

import copy
import json
import os
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import config  # noqa: E402
from fakeservers import _LlamaHandler, _StrataHandler, FakeLlamaState, FakeStrataState  # noqa: E402

WORK = REPO_ROOT / "_live_test" / "verify_intervals"


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _http_json(method: str, url: str, payload: dict | None = None, timeout: float = 15):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _recording_handler(base, state, records):
    """包一层 do_GET：先记录 (time.time(), path_with_query)，再走原处理。"""

    class _H(base):
        def do_GET(self):
            records.append((time.time(), self.path))
            base.do_GET(self)

    _H.state = state
    return _H


class _RecServer:
    """Fake 服务器 + 请求时间记录（与 fakeservers.FakeStrataServer 同构）。"""

    def __init__(self, base_handler, state):
        self.state = state
        self.records: list = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""
        self._handler = _recording_handler(base_handler, state, self.records)

    def start(self):
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        return self

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


class ServerProc:
    """以临时配置启动 server.py 子进程（独立端口 + 独立 DB，不污染现有库）。"""

    def __init__(self, cfg_path: Path, log_path: Path, port: int):
        self.port = port
        env = dict(os.environ)
        env["LLAMAMONITOR_CONFIG"] = str(cfg_path)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        self._log = open(log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "server.py"], cwd=str(REPO_ROOT),
            stdout=self._log, stderr=subprocess.STDOUT, env=env)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def wait_ready(self, timeout: float = 60.0):
        deadline = time.time() + timeout
        last_err = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = self._log_path_tail()
                raise RuntimeError(f"server 提前退出 rc={self.proc.returncode}\n{tail}")
            try:
                _http_json("GET", self.base + "/api/health", timeout=2)
                return
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(exc)
                time.sleep(0.4)
        raise RuntimeError(f"server {timeout}s 未就绪: {last_err}\n{self._log_path_tail()}")

    def _log_path_tail(self) -> str:
        try:
            text = Path(self._log.name).read_text(encoding="utf-8", errors="replace")
            return "\n".join(text.splitlines()[-25:])
        except OSError:
            return "(无日志)"

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self._log.close()


def _build_cfg(port: int, provider: str, url: str, poll: int, db_path: Path) -> dict:
    cfg = copy.deepcopy(config.get_default_config())
    cfg["web"]["port"] = port
    cfg["llama_server"].update({
        "url": url, "provider": provider,
        "metrics_path": "/metrics", "timeout_seconds": 3,
    })
    cfg["collector"]["poll_interval_seconds"] = poll
    cfg["database"]["path"] = str(db_path)
    cfg["gpu"]["enabled"] = False            # 隔离变量：GPU 链路不在本验证范围
    cfg["system"]["advanced_sensors"] = False  # 避免传感器桥接子进程噪声
    return cfg


def _live_rows(db_path: Path, t0: float, t1: float) -> list:
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        return [r[0] for r in con.execute(
            "SELECT timestamp FROM live_samples WHERE timestamp > ? AND timestamp <= ? "
            "ORDER BY timestamp", (t0, t1))]
    finally:
        con.close()


def _sample_counts(db_path: Path, table: str, t0: float, t1: float) -> int | None:
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        if "timestamp" not in cols:
            return None
        return con.execute(
            f"SELECT COUNT(*) FROM {table} WHERE timestamp > ? AND timestamp <= ?",
            (t0, t1)).fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 阶段验证
# ---------------------------------------------------------------------------

def verify_phase(n: int, srv: ServerProc, records: list, db_path: Path,
                 task_name: str, warm_paths: tuple) -> dict:
    """对单一 poll_interval=n 做配置/调度/行为三层验证（窗口内实测）。"""
    out: dict = {"n": n, "ok": False}

    # 1) 配置层：PUT 热应用 + GET 读回
    put = _http_json("PUT", srv.base + "/api/config",
                     {"collector": {"poll_interval_seconds": n}})
    out["put_hot"] = "collector.poll_interval_seconds" in (put.get("hot_applied") or [])
    out["put_ok"] = bool(put.get("success"))
    readback = _http_json("GET", srv.base + "/api/config")
    out["readback"] = (readback.get("collector") or {}).get("poll_interval_seconds")

    # 2) 调度层：audit 的 warm 任务 interval_ms 跟随
    audit = _http_json("GET", srv.base + "/api/scheduler/audit")
    task = next((t for t in audit.get("tasks", []) if t.get("name") == task_name), None)
    out["task"] = task_name
    out["interval_ms"] = (task or {}).get("interval_ms")

    # 3) 行为层：清记录 → 观测窗口 → DB 速率 + HOT 节奏
    records.clear()
    t0 = time.time()
    time.sleep(3.5 * n + 3)
    t1 = time.time()
    out["window"] = round(t1 - t0, 1)

    rows = _live_rows(db_path, t0, t1 + 0.5)
    out["live_rows"] = len(rows)
    out["live_rate"] = round(len(rows) / (t1 - t0), 3)
    out["rate_band"] = [round(0.7 / n, 3), round(1.5 / n, 3)]

    hot = [ts for ts, p in records if p == "/metrics"]
    hot_diffs = [b - a for a, b in zip(hot, hot[1:])]
    out["hot_count"] = len(hot)
    out["hot_median_s"] = round(statistics.median(hot_diffs), 2) if hot_diffs else None
    # 实时采样固定 1s：中位间隔应在 [0.5, 2.0]（llama.cpp 下 WARM 轮也取 /metrics，
    # 中位数仍由 1s 的 HOT 主导）
    out["hot_ok"] = (out["hot_median_s"] is not None
                     and 0.5 <= out["hot_median_s"] <= 2.0 and len(hot) >= 3)

    # 观察项（不判定）：WARM 端点节流计数 / COLD histogram / 独立链路
    out["endpoint_counts"] = {
        p: sum(1 for _, path in records if path.split("?")[0] == p) for p in warm_paths
    }
    out["histo_count"] = sum(1 for _, p in records if "format=prometheus" in p)
    sys_n = _sample_counts(db_path, "system_samples", t0, t1 + 0.5)
    out["system_samples"] = sys_n  # 应 ≈ 窗口/2s，与 collector 的 n 无关（独立链路）

    out["ok"] = (out["put_ok"] and out["put_hot"] and out["readback"] == float(n)
                 and out["interval_ms"] == n * 1000
                 and 0.7 / n <= out["live_rate"] <= 1.5 / n
                 and out["hot_ok"])
    return out


def _fmt(res: dict) -> str:
    ec = res.get("endpoint_counts") or {}
    return (f"N={res['n']}  PUT热应用={'OK' if res['put_hot'] else 'FAIL'} "
            f"读回={res['readback']}  audit[{res['task']}]={res['interval_ms']}ms  "
            f"live_rows={res['live_rows']}/{res['window']}s "
            f"速率={res['live_rate']}/s(带{res['rate_band']})  "
            f"HOT中位={res['hot_median_s']}s×{res['hot_count']}  "
            f"端点={ec}  histo={res['histo_count']}  system样本={res['system_samples']}"
            f"  => {'PASS' if res['ok'] else 'FAIL'}")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    fatal = ""

    # --- Strata 链路：poll=5 启动，热改 5→2→3→5→1（每次 PUT 都是真变化，
    #     同值 PUT 不重锚调度器——test_runtime_config 语义，热应用判定会落空） ---
    db_a = WORK / "monitor_strata.db"
    db_a.unlink(missing_ok=True)
    fake_s = _RecServer(_StrataHandler, FakeStrataState()).start()
    port_a = _free_port()
    cfg_a = _build_cfg(port_a, "strata", fake_s.url, 5, db_a)
    cfg_path_a = WORK / "cfg_strata.json"
    cfg_path_a.write_text(json.dumps(cfg_a, indent=2, ensure_ascii=False), encoding="utf-8")
    srv_a = ServerProc(cfg_path_a, WORK / "server_strata.log", port_a)
    try:
        srv_a.wait_ready()
        for n in (2, 3, 5, 1):
            results.append(verify_phase(
                n, srv_a, fake_s.records, db_a, "strata-warm",
                ("/status", "/slots", "/health")))
    except RuntimeError as exc:
        fatal = f"Strata 阶段: {exc}"
    finally:
        srv_a.stop()
        fake_s.stop()

    # --- llama.cpp 链路抽查：poll=5 启动，热改 5→3 ---
    if not fatal:
        db_b = WORK / "monitor_llamacpp.db"
        db_b.unlink(missing_ok=True)
        fake_l = _RecServer(_LlamaHandler, FakeLlamaState()).start()
        port_b = _free_port()
        cfg_b = _build_cfg(port_b, "llamacpp", fake_l.url, 5, db_b)
        cfg_path_b = WORK / "cfg_llamacpp.json"
        cfg_path_b.write_text(json.dumps(cfg_b, indent=2, ensure_ascii=False), encoding="utf-8")
        srv_b = ServerProc(cfg_path_b, WORK / "server_llamacpp.log", port_b)
        try:
            srv_b.wait_ready()
            results.append(verify_phase(
                3, srv_b, fake_l.records, db_b, "llama-warm",
                ("/slots", "/health")))
        except RuntimeError as exc:
            fatal = f"llama.cpp 阶段: {exc}"
        finally:
            srv_b.stop()
            fake_l.stop()

    print("=" * 100)
    print("1.6 问题6：采集链路间隔验证（collector.poll_interval_seconds 热改）")
    print("=" * 100)
    for res in results:
        print(_fmt(res))
    print("-" * 100)
    print("判定口径：live 速率带 [0.7/N, 1.5/N]（首轮延时=新周期+整秒时间戳量化）；"
          "HOT 中位 [0.5, 2.0]s（实时采样固定 1s）；")
    print("system_samples 为独立链路观察项（应≈窗口/2s，不随 N 变化）。")
    if fatal:
        print(f"FATAL: {fatal}")
        return 1
    failed = [r for r in results if not r["ok"]]
    if failed:
        print(f"结果：{len(results) - len(failed)}/{len(results)} 通过；"
              f"失败阶段 N={[r['n'] for r in failed]}")
        return 1
    print(f"结果：全部 {len(results)} 个阶段通过。产物目录：{WORK}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
