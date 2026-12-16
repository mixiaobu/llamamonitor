# -*- coding: utf-8 -*-
"""TokenMonitor 统一 UI 巡检工具（Microsoft Edge CDP）— 1.3.7 起长期复用。

取代历史 scripts/*_111/112/113.js（硬编码 Chrome 路径、版本复制）。
单一入口、版本无关；所有页面/视口/断点集中在此配置。

用法:
  python scripts/ui_audit.py smoke                 # 冒烟：启动 Edge、打开、截图、基础检查
  python scripts/ui_audit.py baseline              # 基线截图矩阵（8 页 × 桌面/手机 × 深浅色 + 滚动分段）
  python scripts/ui_audit.py check                 # 自动检查矩阵（溢出/控制台/网络/轮询/活动页校验）
  python scripts/ui_audit.py interact              # 真实导航往返 + 按钮扫描 + Sheet/Modal
  python scripts/ui_audit.py stress [--minutes N]  # 稳定性压力 + 指标对比
  python scripts/ui_audit.py version               # Edge 版本与 CDP 连通性

选项:
  --url URL        被测应用（默认 http://127.0.0.1:8790）
  --out DIR        输出目录（默认 artifacts/ui-140）
  --port PORT      Edge CDP 调试端口（默认 9333，仅绑定本机）
  --headed         有头模式运行 Edge（默认 headless=new）
  --pages a,b,c    限定页面（默认全部 8 页）
  --theme t        dark|light|system（baseline 默认 dark,light 两轮）

安全约束（规格 §4）：只读连接被测实例；不在正式数据库/端口上运行；
本工具启动的 Edge 使用独立临时 profile，结束时只关闭自己启动的实例。
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

try:
    import websocket  # websocket-client（.venv-final 已捆绑）
except ImportError:  # pragma: no cover
    print("缺少 websocket-client：请用 .venv-final\\Scripts\\python.exe 运行", file=sys.stderr)
    sys.exit(2)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

PAGES = ["overview", "usage", "performance", "perf", "system", "gpu", "history", "settings", "about"]
SHEET_PAGES = {"perf", "history", "settings", "about"}   # 移动端经 ••• Overflow Sheet 到达
MNAV_PAGES = {"overview", "usage", "performance", "gpu", "system"}

# 视口预设（规格 §8-§11）
DESKTOP_VIEWPORTS = [
    (1000, 650, False), (1024, 768, False), (1053, 1394, False), (1280, 800, False),
    (1366, 768, False), (1600, 900, False), (1920, 1080, False), (2560, 1440, False),
    (3840, 2160, False),
]
MOBILE_VIEWPORTS = [
    (320, 568, True), (360, 800, True), (375, 812, True),
    (390, 844, True), (412, 915, True), (430, 932, True),
]
TABLET_VIEWPORTS = [(768, 1024, True), (820, 1180, True), (844, 390, True), (915, 412, True)]
BREAKPOINT_TRIPLES = [[759, 760, 761, 762], [1099, 1100, 1101], [1365, 1366, 1367]]

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
    os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
]

INIT_SCRIPT = r"""
(() => {
  window.__rejections = [];
  window.addEventListener('unhandledrejection', function (e) {
    try { window.__rejections.push(String((e.reason && e.reason.message) || e.reason).slice(0, 200)); }
    catch (_) { window.__rejections.push('unserializable'); }
  });
  var _si = window.setInterval;
  window.__intervals = new Set();
  window.setInterval = function () { var id = _si.apply(window, arguments); window.__intervals.add(id); return id; };
  var _ci = window.clearInterval;
  window.clearInterval = function (id) { window.__intervals.delete(id); return _ci.call(window, id); };
})();
"""


def noise(msg):
    m = str(msg).lower()
    return ("favicon" in m) or ("devtools" in m) or ("download the elmah" in m)


def find_edge():
    for p in EDGE_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    raise RuntimeError("未找到 Microsoft Edge Stable（规格要求 Edge，不得以 Chrome 替代）")


def http_json(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class CDP:
    """最小 CDP 客户端：同步 send + 事件缓冲（模式沿用 _live_test/edge_verify_136.py）。"""

    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=15, suppress_origin=True)
        self._id = 0
        self.events = []

    def send(self, method, params=None, timeout=15):
        self._id += 1
        mid = self._id
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while True:
            try:
                msg = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                if time.time() > end:
                    raise RuntimeError(f"CDP timeout: {method}")
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    def drain(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.ws.settimeout(max(0.05, end - time.time()))
            try:
                self.events.append(json.loads(self.ws.recv()))
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                break

    def events_of(self, method):
        return [e for e in self.events if e.get("method") == method]

    def clear_events(self):
        self.events = []

    def evaluate(self, expr, await_promise=False):
        r = self.send("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": await_promise})
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise RuntimeError(str(d.get("text", "")) + " " +
                               str(d.get("exception", {}).get("description", ""))[:300])
        return r.get("result", {}).get("value")

    def eval_json(self, expr, await_promise=False):
        v = self.evaluate(expr, await_promise=await_promise)
        if isinstance(v, str):
            try:
                return json.loads(v)
            except Exception:
                return {"_raw": v}
        return v or {}


class Audit:
    def __init__(self, url, port, out, headed=False):
        self.url = url.rstrip("/")
        self.port = port
        self.out = out
        self.headed = headed
        self.proc = None
        self.user_data = None
        self.cdp = None
        self.mobile = False
        self._vp = (1920, 1080)
        self.errors = []          # 累计非噪音控制台错误
        self.net_fail = []        # 累计 >=400 / loadingFailed

    # ---------- 生命周期 ----------
    def start(self):
        edge = find_edge()
        self.user_data = tempfile.mkdtemp(prefix="lm_uiaudit_")
        args = [edge, f"--remote-debugging-port={self.port}", "--remote-allow-origins=*",
                f"--user-data-dir={self.user_data}", "--no-first-run",
                "--no-default-browser-check", "--disable-session-crashed-bubble"]
        if not self.headed:
            args.append("--headless=new")
        args += ["--window-size=1440,900", "about:blank"]
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = self._find_target()
        ver = http_json(f"http://127.0.0.1:{self.port}/json/version")
        browser = str(ver.get("Browser", ""))
        if ("Edg/" not in browser) and ("Edge" not in browser):
            raise RuntimeError(f"CDP 端口连接的不是 Microsoft Edge: {browser}")
        self.browser_version = browser
        self.cdp = CDP(ws_url)
        c = self.cdp
        for dom in ("Runtime", "Log", "Network", "Page", "DOM", "Emulation", "Performance"):
            try:
                c.send(f"{dom}.enable")
            except Exception:
                pass
        c.send("Page.addScriptToEvaluateOnNewDocument", {"source": INIT_SCRIPT})
        self._fix_visibility()
        return self

    def _fix_visibility(self):
        # headless 无焦点时页面 report hidden -> visibleOnly 轮询器（含 1s realtime）会正确休眠
        try:
            self.cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            self.cdp.send("Page.setWebLifecycleState", {"state": "active"})
        except Exception:
            pass

    def stop(self):
        try:
            if self.proc:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    self.proc.kill()
        except Exception:
            pass
        # 只清理自己启动的临时 profile；不动用户浏览器
        try:
            if self.user_data and os.path.isdir(self.user_data):
                subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", self.user_data],
                               capture_output=True, timeout=30)
        except Exception:
            pass

    def _find_target(self):
        for _ in range(60):
            try:
                for t in http_json(f"http://127.0.0.1:{self.port}/json/list"):
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return t["webSocketDebuggerUrl"]
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("未找到 Edge page target")

    # ---------- 页面操作 ----------
    def navigate(self, settle=3.0):
        self.cdp.clear_events()
        self.cdp.send("Page.navigate", {"url": self.url})
        end = time.time() + 20
        loaded = False
        while time.time() < end:
            self.cdp.drain(0.4)
            if self.cdp.events_of("Page.loadEventFired"):
                loaded = True
                break
        self._fix_visibility()
        if settle:
            self.cdp.drain(settle)
        self._harvest()
        return loaded

    def set_viewport(self, w, h, mobile, dpr=1):
        self.mobile = mobile
        self._vp = (w, h)
        self.cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": w, "height": h, "deviceScaleFactor": dpr, "mobile": mobile})
        try:
            self.cdp.send("Emulation.setTouchEmulationEnabled",
                          {"enabled": bool(mobile), "maxTouchPoints": 5 if mobile else 0})
        except Exception:
            pass
        self._fix_visibility()

    def set_theme(self, mode):
        got = self.cdp.evaluate(
            "(()=>{ if(!window.LM||!LM.app||!LM.app.applyTheme) return 'no-hook';"
            f"LM.app.applyTheme({json.dumps(mode)});"
            "return document.documentElement.getAttribute('data-theme');})()")
        self.cdp.drain(0.8)
        return got

    def active_page(self):
        return self.cdp.evaluate(
            "(()=>{const s=document.querySelector('section.page.active');"
            "return s?s.id.replace('page-',''):null;})()")

    def _mobile_layout(self):
        """真实布局判定（与 CSS 断点一致）：宽 ≤760，或横屏且高 ≤480。
        平板竖屏（768×1024 / 820×1180）走桌面侧栏布局——不能只看 mobile 标志。"""
        w, h = getattr(self, "_vp", (0, 0))
        return w <= 760 or (w > h and h <= 480)

    def goto_page(self, key, real=True):
        """真实点击导航：桌面 .nav-item；移动 .mnav-item 或 ••• Sheet。real=False 时退回 LM.nav.showPage。"""
        if not real:
            self.cdp.evaluate(f"LM.nav.showPage({json.dumps(key)})")
            self.cdp.drain(1.2)
            return self.active_page() == key
        if not self._mobile_layout():
            ok = self._click(f'.nav-item[data-page="{key}"]')
        elif key in MNAV_PAGES:
            ok = self._click(f'.mnav-item[data-page="{key}"]')
        else:
            ok = self._open_sheet() and self._click(f'.sheet-item[data-page="{key}"]')
        self.cdp.drain(1.6)
        act = self.active_page()
        self._harvest()
        return ok and act == key

    def _open_sheet(self):
        sel = ".page.active .page-overflow"
        if not self.cdp.evaluate(f"!!document.querySelector('{sel}')"):
            sel = ".page-overflow"
        if not self._click(sel):
            return False
        end = time.time() + 3
        while time.time() < end:
            if self.cdp.evaluate("!document.getElementById('moreSheet').hidden"):
                return True
            time.sleep(0.15)
        return False

    def scroll_content(self, fraction):
        self.cdp.evaluate(
            "(()=>{const c=document.querySelector('main.content');"
            f"const max=c.scrollHeight-c.clientHeight;c.scrollTop=Math.round(max*{fraction});"
            "return c.scrollTop;})()")
        self.cdp.drain(0.7)

    def content_metrics(self):
        return self.cdp.eval_json(
            "(()=>{const c=document.querySelector('main.content');"
            "return JSON.stringify({st:c.scrollTop,sh:c.scrollHeight,ch:c.clientHeight,"
            "sw:c.scrollWidth,cw:c.clientWidth});})()")

    def shot(self, path):
        r = self.cdp.send("Page.captureScreenshot", {"format": "png"})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(base64.b64decode(r["data"]))
        return path

    # ---------- 检查 ----------
    def overflow(self):
        return self.cdp.eval_json(
            "(()=>{const d=document.documentElement,b=document.body;"
            "const c=document.querySelector('main.content');"
            "return JSON.stringify({iw:innerWidth,doc:d.scrollWidth,"
            "body:b?b.scrollWidth:0,content:c?c.scrollWidth:0,cw:c?c.clientWidth:0});})()")

    def _harvest(self):
        """把事件缓冲中的错误/网络失败并入累计列表。"""
        c = self.cdp
        for e in c.events_of("Runtime.exceptionThrown"):
            d = e["params"].get("exceptionDetails", {})
            msg = str(d.get("text", "")) + " " + str(d.get("exception", {}).get("description", ""))[:200]
            if not noise(msg):
                self.errors.append(msg.strip())
        for e in c.events_of("Log.entryAdded"):
            en = e["params"].get("entry", {})
            if en.get("level") == "error" and not noise(en.get("text", "")):
                self.errors.append(str(en.get("text", ""))[:200])
        for e in c.events_of("Runtime.consoleAPICalled"):
            if e["params"].get("type") == "error":
                msg = " ".join(str(a.get("value", a.get("description", "")))
                               for a in e["params"].get("args", []))[:200]
                if not noise(msg):
                    self.errors.append(msg)
        for e in c.events_of("Network.responseReceived"):
            resp = e["params"].get("response", {})
            if int(resp.get("status", 200)) >= 400:
                self.net_fail.append(f"HTTP {resp.get('status')} {resp.get('url','')[:120]}")
        for e in c.events_of("Network.loadingFailed"):
            self.net_fail.append(f"FAILED {e['params'].get('errorText','')} "
                                 f"{e['params'].get('type','')}")
        rj = self.cdp.evaluate("(window.__rejections||[]).splice(0)") or []
        self.errors.extend(str(x) for x in rj)

    def net_stats(self, seconds=0.0):
        """统计窗口内请求（用于重复请求/轮询节奏检查）。"""
        if seconds:
            self.cdp.clear_events()
            self.cdp.drain(seconds)
            self._harvest()
        reqs = [e["params"].get("request", {}).get("url", "")
                for e in self.cdp.events_of("Network.requestWillBeSent")]
        from collections import Counter
        paths = Counter()
        for u in reqs:
            p = u.split("?", 1)[0]
            p = p.replace(self.url, "") or u
            paths[p] += 1
        return {"total": len(reqs), "by_path": dict(paths.most_common(12))}

    def metrics(self):
        m = {x["name"]: x["value"] for x in self.cdp.send("Performance.getMetrics")["metrics"]}
        extra = self.cdp.eval_json(
            "(()=>{let inst=0;try{document.querySelectorAll('div,canvas').forEach(el=>{"
            "if(window.echarts&&echarts.getInstanceByDom&&echarts.getInstanceByDom(el))inst++;});}"
            "catch(_){}"
            "return JSON.stringify({echarts:inst,intervals:(window.__intervals||[]).size||0,"
            "rejections:(window.__rejections||[]).length});})()")
        return {"js_heap_mb": round(m.get("JSHeapUsedSize", 0) / 1048576, 1),
                "nodes": int(m.get("Nodes", 0)), "listeners": int(m.get("JSEventListeners", 0)),
                "documents": int(m.get("Documents", 0)), **extra}

    # ---------- 交互原语（真实输入事件） ----------
    def _box_center(self, sel):
        doc = self.cdp.send("DOM.getDocument", {"depth": -1, "pierce": False})
        nid = self.cdp.send("DOM.querySelector",
                            {"nodeId": doc["root"]["nodeId"], "selector": sel}).get("nodeId")
        if not nid:
            return None
        box = self.cdp.send("DOM.getBoxModel", {"nodeId": nid})["model"]["content"]
        xs, ys = box[0::2], box[1::2]
        return sum(xs) / 4, sum(ys) / 4

    def _click(self, sel, settle=0.5):
        try:
            self.cdp.evaluate(
                f"(()=>{{const el=document.querySelector({json.dumps(sel)});"
                "if(el&&el.scrollIntoView)el.scrollIntoView({block:'center'});})()")
            time.sleep(0.15)
            pt = self._box_center(sel)
            if pt:
                x, y = pt
                c = self.cdp
                c.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
                c.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y,
                                                    "button": "left", "clickCount": 1})
                c.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y,
                                                    "button": "left", "clickCount": 1})
            else:
                ok = self.cdp.evaluate(
                    f"(()=>{{const el=document.querySelector({json.dumps(sel)});"
                    "if(!el)return false;el.click();return true;})()")
                if not ok:
                    return False
            self.cdp.drain(settle)
            self._harvest()
            return True
        except Exception:
            return False

    def hover(self, sel):
        pt = self._box_center(sel)
        if not pt:
            return False
        self.cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt[0], "y": pt[1]})
        self.cdp.drain(0.5)
        return True

    def key(self, k, text=None):
        self.cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": k, "text": text or ""})
        self.cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": k})
        self.cdp.drain(0.4)

    def touch_tap(self, x, y):
        c = self.cdp
        c.send("Input.dispatchTouchEvent", {"type": "touchStart",
                                            "touchPoints": [{"x": x, "y": y}]})
        time.sleep(0.08)
        c.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        c.drain(0.6)

    def visible_buttons(self):
        return self.cdp.evaluate(
            "(()=>{const out=[];document.querySelectorAll('section.page.active button,"
            "section.page.active a.btn,section.page.active [role=button]').forEach(el=>{"
            "if(!el.offsetParent)return;const t=(el.innerText||el.title||el.getAttribute('aria-label')||'')"
            ".trim().slice(0,40);const id=el.id?'#'+el.id:'';"
            "const cls=(''+(el.className||'')).split(/\\s+/).filter(c=>c&&c!=='btn').slice(0,3).join('.');"
            "out.push({tag:el.tagName,id:id,cls:cls,text:t,disabled:!!el.disabled});});"
            "return JSON.stringify(out);})()")


# ================= 子命令 =================

def cmd_version(a):
    au = Audit(a.url, a.port, a.out).start()
    try:
        print(json.dumps({"browser": au.browser_version, "url": a.url, "port": a.port},
                         ensure_ascii=False))
        au.navigate(settle=2)
        print(json.dumps({"version_api": au.cdp.eval_json(
            "fetch('/api/version',{cache:'no-store'}).then(r=>r.json())", await_promise=True),
            "active_page": au.active_page(), "metrics": au.metrics()}, ensure_ascii=False))
    finally:
        au.stop()
    return 0


def _iter_baseline_targets(a, pages, themes):
    combos = [("desktop", 1920, 1080, False, "dark"), ("mobile", 390, 844, True, "dark"),
              ("desktop", 1920, 1080, False, "light"), ("mobile", 390, 844, True, "light")]
    for dev, w, h, mob, dflt in combos:
        if themes and dflt not in themes:
            continue
        yield dev, w, h, mob, dflt


def cmd_baseline(a):
    pages = a.pages or PAGES
    themes = [t for t in (a.theme or "dark,light").split(",") if t]
    out = os.path.join(a.out, "before" if a.phase == "before" else "after")
    manifest = {"url": a.url, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "shots": []}
    au = Audit(a.url, a.port, a.out).start()
    print("Edge:", au.browser_version, flush=True)
    try:
        for dev, w, h, mob, theme in _iter_baseline_targets(a, pages, themes):
            d = os.path.join(out, f"{dev}-{theme}")
            au.set_viewport(w, h, mob)
            au.navigate(settle=3.5)
            got = au.set_theme(theme)
            print(f"== {dev} {w}x{h} theme={theme} (data-theme={got})", flush=True)
            for key in pages:
                ok = au.goto_page(key, real=True)
                au.cdp.drain(1.5)
                ov = au.overflow()
                entry = {"device": dev, "theme": theme, "page": key, "nav_ok": ok,
                         "overflow": ov, "shots": []}
                segs = [("top", 0.0)]
                if key != "overview":
                    segs += [("mid", 0.5), ("bottom", 1.0)]
                for name, frac in segs:
                    au.scroll_content(frac)
                    time.sleep(0.5)
                    p = au.shot(os.path.join(d, f"{key}-{name}.png"))
                    entry["shots"].append(os.path.relpath(p, a.out).replace("\\", "/"))
                au.scroll_content(0.0)
                manifest["shots"].append(entry)
                print(f"   {key}: nav_ok={ok} doc_sw={ov.get('doc')}/{ov.get('iw')} "
                      f"errors={len(au.errors)}", flush=True)
        manifest["console_errors"] = au.errors[:50]
        manifest["net_failures"] = au.net_fail[:50]
        manifest["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        mp = os.path.join(out, "manifest.json")
        os.makedirs(out, exist_ok=True)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        print("MANIFEST:", mp, "errors:", len(au.errors), "net_fail:", len(au.net_fail))
    finally:
        au.stop()
    return 0


def cmd_check(a):
    pages = a.pages or PAGES
    out = os.path.join(a.out, "diagnostics")
    os.makedirs(out, exist_ok=True)
    report = {"url": a.url, "viewports": [], "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    au = Audit(a.url, a.port, a.out).start()
    print("Edge:", au.browser_version, flush=True)
    vps = ([("desktop", w, h, m) for w, h, m in DESKTOP_VIEWPORTS] +
           [("mobile", w, h, m) for w, h, m in MOBILE_VIEWPORTS] +
           [("tablet", w, h, m) for w, h, m in TABLET_VIEWPORTS])
    try:
        for dev, w, h, mob in vps:
            au.set_viewport(w, h, mob)
            au.navigate(settle=3)
            vpr = {"device": dev, "size": f"{w}x{h}", "pages": []}
            for key in pages:
                ok = au.goto_page(key, real=True)
                au.cdp.drain(2.5)
                ov = au.overflow()
                hard = (ov.get("doc", 0) <= ov.get("iw", 0) + 1 and
                        ov.get("body", 0) <= ov.get("iw", 0) + 1)
                errs_before = len(au.errors)
                vpr["pages"].append({"page": key, "nav_ok": ok, "overflow": ov,
                                     "no_h_overflow": hard, "errors_total": errs_before})
                status = "PASS" if (ok and hard) else "FAIL"
                print(f"  {dev} {w}x{h} {key}: {status} nav={ok} "
                      f"doc={ov.get('doc')}/{ov.get('iw')} errs={errs_before}", flush=True)
            report["viewports"].append(vpr)
        # 断点三元组（宽度扫描，高度 800）
        bp = []
        for group in BREAKPOINT_TRIPLES:
            for wdt in group:
                au.set_viewport(wdt, 800, wdt <= 760)
                au.navigate(settle=2)
                ov = au.overflow()
                hard = ov.get("doc", 0) <= ov.get("iw", 0) + 1
                bp.append({"w": wdt, "no_h_overflow": hard, "overflow": ov})
                print(f"  bp {wdt}px: {'PASS' if hard else 'FAIL'}", flush=True)
        report["breakpoints"] = bp
        report["console_errors"] = au.errors[:80]
        report["net_failures"] = au.net_fail[:80]
        rp = os.path.join(out, "check-report.json")
        with open(rp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        fails = sum(1 for v in report["viewports"] for p in v["pages"]
                    if not (p["nav_ok"] and p["no_h_overflow"]))
        print("REPORT:", rp, "page-fails:", fails, "console-errors:", len(au.errors))
    finally:
        au.stop()
    return 0


def cmd_interact(a):
    out = os.path.join(a.out, "diagnostics")
    os.makedirs(out, exist_ok=True)
    au = Audit(a.url, a.port, a.out).start()
    res = {"url": a.url, "nav_rounds": [], "button_sweep": [], "sheets": [], "tooltips": []}
    print("Edge:", au.browser_version, flush=True)
    try:
        # --- 桌面：真实侧边栏点击 8 页往返 ---
        au.set_viewport(1920, 1080, False)
        au.navigate(settle=3)
        for key in PAGES + ["overview"]:
            ok = au.goto_page(key, real=True)
            res["nav_rounds"].append({"mode": "desktop-sidebar", "page": key, "ok": ok})
            print(f"  sidebar -> {key}: {'OK' if ok else 'FAIL'}", flush=True)
        # 重复点击当前页回顶部
        au.scroll_content(0.6)
        st1 = au.content_metrics().get("st", -1)
        au.goto_page("overview", real=True)
        st2 = au.content_metrics().get("st", -1)
        res["repeat_click_scroll_top"] = {"before": st1, "after": st2, "ok": st2 == 0}
        # --- 手机：底部导航 + More Sheet 真实点击 ---
        au.set_viewport(390, 844, True)
        au.navigate(settle=3)
        for key in sorted(MNAV_PAGES):
            ok = au.goto_page(key, real=True)
            res["nav_rounds"].append({"mode": "mobile-mnav", "page": key, "ok": ok})
            print(f"  mnav -> {key}: {'OK' if ok else 'FAIL'}", flush=True)
        for key in sorted(SHEET_PAGES):
            ok = au.goto_page(key, real=True)
            res["nav_rounds"].append({"mode": "mobile-sheet", "page": key, "ok": ok})
            print(f"  sheet -> {key}: {'OK' if ok else 'FAIL'}", flush=True)
        # Sheet 打开/遮罩关闭/Escape
        au.goto_page("overview", real=True)
        opened = au._open_sheet()
        vis = au.cdp.evaluate("!document.getElementById('moreSheet').hidden")
        au._click("#moreSheetScrim")
        closed = au.cdp.evaluate("document.getElementById('moreSheet').hidden")
        res["sheets"].append({"open": opened, "visible": vis, "scrim_closes": closed})
        # --- 按钮扫描（每页可见按钮真实点击；危险操作黑名单跳过）---
        BLOCK = ("清空", "重置", "恢复", "删除", "卸载", "危险")
        au.set_viewport(1920, 1080, False)
        au.navigate(settle=2.5)
        for key in PAGES:
            au.goto_page(key, real=True)
            btns = json.loads(au.visible_buttons() or "[]")
            clicked = skipped = 0
            for b in btns:
                label = (b.get("text") or "") + " " + (b.get("id") or "") + " " + (b.get("cls") or "")
                if b.get("disabled") or any(w in label for w in BLOCK):
                    skipped += 1
                    continue
                sel = b["id"] if b["id"] else None
                if not sel:
                    continue  # 无稳定选择器的按钮跳过（记录而非误点）
                before = len(au.errors)
                if au._click(sel, settle=0.6):
                    clicked += 1
                    # 若打开了 modal/sheet，Escape 关闭
                    au.cdp.evaluate(
                        "(()=>{const m=document.querySelector('.modal-scrim:not([hidden]),"
                        ".sheet-scrim:not([hidden])');if(m)m.click();})()")
                    au.cdp.drain(0.3)
                    au.key("Escape")
                new_errs = len(au.errors) - before
                res["button_sweep"].append({"page": key, "sel": sel, "text": b.get("text"),
                                            "new_errors": new_errs})
            print(f"  sweep {key}: clicked={clicked} skipped={skipped} total={len(btns)}",
                  flush=True)
        res["console_errors"] = au.errors[:80]
        res["net_failures"] = au.net_fail[:80]
        rp = os.path.join(out, "interact-report.json")
        with open(rp, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        print("REPORT:", rp, "errors:", len(au.errors))
    finally:
        au.stop()
    return 0


def cmd_stress(a):
    out = os.path.join(a.out, "diagnostics")
    os.makedirs(out, exist_ok=True)
    minutes = a.minutes
    au = Audit(a.url, a.port, a.out).start()
    res = {"url": a.url, "phases": []}
    print("Edge:", au.browser_version, flush=True)
    try:
        au.set_viewport(1920, 1080, False)
        au.navigate(settle=3)
        m0 = au.metrics()
        print("metrics@start:", json.dumps(m0), flush=True)
        # 连续页面切换 200 次（真实点击，交替 8 页）
        t0 = time.time()
        for i in range(200):
            key = PAGES[i % len(PAGES)]
            au._click(f'.nav-item[data-page="{key}"]', settle=0.0)
        au.cdp.drain(3)
        au._harvest()
        m1 = au.metrics()
        res["phases"].append({"name": "nav-switch-200", "secs": round(time.time() - t0, 1),
                              "before": m0, "after": m1})
        print(f"  nav-switch-200 done in {time.time()-t0:.0f}s", json.dumps(m1), flush=True)
        # 主题切换 30 次
        t0 = time.time()
        for i in range(30):
            au.set_theme("light" if i % 2 else "dark")
        au.cdp.drain(2)
        au._harvest()
        res["phases"].append({"name": "theme-toggle-30", "secs": round(time.time() - t0, 1),
                              "after": au.metrics()})
        # 窗口尺寸变化 30 次
        t0 = time.time()
        allv = DESKTOP_VIEWPORTS[:6] + MOBILE_VIEWPORTS[:3]
        for i in range(30):
            w, h, m = allv[i % len(allv)]
            au.set_viewport(w, h, m)
            au.cdp.drain(0.3)
        au._harvest()
        res["phases"].append({"name": "resize-30", "secs": round(time.time() - t0, 1),
                              "after": au.metrics()})
        # 手机 More Sheet 开关 100 次 + Tooltip 100 次
        au.set_viewport(390, 844, True)
        au.navigate(settle=2.5)
        au.goto_page("overview", real=True)
        t0 = time.time()
        for i in range(100):
            au._open_sheet()
            au.cdp.evaluate(
                "(()=>{const s=document.getElementById('moreSheet');"
                "if(s&&!s.hidden){const sc=document.getElementById('moreSheetScrim');if(sc)sc.click();}})()")
            au.cdp.drain(0.05)
        au.cdp.drain(2)
        au._harvest()
        res["phases"].append({"name": "sheet-toggle-100", "secs": round(time.time() - t0, 1),
                              "after": au.metrics()})
        tips = au.cdp.evaluate(
            "(()=>{const t=document.querySelectorAll('.info-tip,[data-tip],.tip');"
            "return t.length?true:false;})()")
        t0 = time.time()
        for i in range(100):
            au.hover(".page.active .info-tip, .page.active [data-tip]")
            au.cdp.drain(0.03)
        au.cdp.drain(1.5)
        au._harvest()
        res["phases"].append({"name": "tooltip-hover-100", "tips_found": tips,
                              "secs": round(time.time() - t0, 1), "after": au.metrics()})
        # 性能页持续打开 N 分钟（指标每 60s 采样）
        au.set_viewport(1920, 1080, False)
        au.goto_page("performance", real=True)
        samples = []
        end = time.time() + minutes * 60
        while time.time() < end:
            au.cdp.drain(60)
            au._harvest()
            mm = au.metrics()
            ns = au.net_stats(0)
            samples.append({"t": round(time.time() - (end - minutes * 60)), **mm})
            print(f"  perf-open {samples[-1]['t']}s:", json.dumps(mm), flush=True)
        res["phases"].append({"name": f"perf-open-{minutes}min", "samples": samples})
        res["console_errors"] = au.errors[:120]
        res["net_failures"] = au.net_fail[:120]
        rp = os.path.join(out, "stress-report.json")
        with open(rp, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        print("REPORT:", rp, "errors:", len(au.errors))
    finally:
        au.stop()
    return 0


def main():
    ap = argparse.ArgumentParser(description="LlamaMonitor Edge CDP UI 巡检")
    ap.add_argument("cmd", choices=["smoke", "baseline", "check", "interact", "stress", "version"])
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    ap.add_argument("--out", default=os.path.join(ROOT, "artifacts", "ui-140"))
    ap.add_argument("--port", type=int, default=9333)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--pages", default="")
    ap.add_argument("--theme", default="")
    ap.add_argument("--phase", default="before", choices=["before", "after"])
    ap.add_argument("--minutes", type=int, default=10)
    a = ap.parse_args()
    a.pages = [p.strip() for p in a.pages.split(",") if p.strip()] or None
    if a.cmd == "smoke":
        a.cmd = "version"
    return {"version": cmd_version, "baseline": cmd_baseline, "check": cmd_check,
            "interact": cmd_interact, "stress": cmd_stress}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
