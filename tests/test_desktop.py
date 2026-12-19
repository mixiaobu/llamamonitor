"""
Phase 5/10 测试：桌面入口层（desktop.py）。

覆盖：
- wait_for_ready（真实 uvicorn 线程启动 / 超时）
- run_uvicorn_in_thread / stop_uvicorn（无残留线程、SQLite 已关）
- main() 端到端（注入假 webview 模块 + 假托盘/单实例/监听，不开真实 GUI）：
  * 正常启动 -> 窗口参数正确 -> 点 X 隐藏到托盘（closing 返回 False）
    -> 托盘 Exit -> 优雅关闭（DB 已提交、无残留线程、端口释放）
  * pywebview 失败 -> 浏览器回退 -> 托盘 Exit 退出
- main() 端口已被另一个 LlamaMonitor 占用：浏览器打开 + 对话框、不接管、已有进程不受影响

在项目根目录运行：
    python -m unittest discover -s tests
"""

import os
import sqlite3
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

import config as cfgmod
import desktop
from collector import MetricsCollector
from configutil import make_config, make_loaded
from db import Database
from metrics_parser import parse_metrics
from server import build_app

from test_persistence import TEXT_A


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# 测试替身：假 webview / 托盘 / 单实例 / ShowWindow 监听（隔离真实 GUI 与 Win32 对象）
# ---------------------------------------------------------------------------

class _ClosingSignal:
    """pywebview window.events.closing 的替身：支持 `closing += handler`。"""

    def __init__(self):
        self._handlers = []

    def __iadd__(self, handler):
        self._handlers.append(handler)
        return self

    def call(self, window):
        for h in self._handlers:
            result = h(window)
            if result is False:
                return False  # 关闭被取消
        return None


class _FakeWindow:
    def __init__(self, title, url, **kwargs):
        self.title = title
        self.url = url
        self.kwargs = kwargs
        self.on_top = False
        self.destroyed = False
        self.hidden = False
        self.shown = False
        self.events = types.SimpleNamespace(closing=_ClosingSignal())

    def destroy(self):
        self.destroyed = True

    def show(self):
        self.shown = True

    def hide(self):
        self.hidden = True

    def restore(self):
        pass

    def minimize(self):
        pass


class _FakeTray:
    def __init__(self, icon_path, commands, status_provider):
        self.available = True
        self.reason = ""
        self.commands = commands
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self, timeout=3.0):
        self.stopped = True

    def notify(self, message):
        pass


class _FakeSingle:
    def __init__(self, name="Local\\LlamaMonitor.SingleInstance"):
        self.acquired = False

    def acquire(self):
        self.acquired = True
        return True

    def release(self):
        self.acquired = False


class _FakeListener:
    def __init__(self, on_signal, name="Local\\LlamaMonitor.ShowWindow"):
        self.on_signal = on_signal

    def start(self):
        return True

    def stop(self, timeout=2.0):
        pass


def _make_fake_webview(calls, on_start=None, fail_create=False):
    mod = types.ModuleType("webview")

    def create_window(title, url, **kwargs):
        if fail_create:
            raise RuntimeError("WebView2 runtime missing")
        w = _FakeWindow(title, url, **kwargs)
        calls["window"] = w
        calls["create"] = (title, url, kwargs)
        return w

    def start():
        calls["start"] = True
        if on_start:
            on_start()

    mod.create_window = create_window
    mod.start = start
    return mod


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._servers = []  # (server, thread)，防止失败用例泄漏
        self.tray_instances = []
        self.webview_calls = {}
        self._patches = []

    def tearDown(self):
        for server, thread in self._servers:
            if not thread.is_alive():
                continue
            server.should_exit = True
            thread.join(timeout=5)
        for p in self._patches:
            p.stop()
        cfgmod.reset_logging()
        self._tmp.cleanup()

    def _patch_fakes(self, webview_module=None):
        """把真实 GUI/Win32 依赖替换为测试替身（记录到 self._patches）。"""
        if webview_module is not None:
            self._patches.append(mock.patch.dict(sys.modules, {"webview": webview_module}))
        self._patches.append(mock.patch.object(desktop, "TrayManager", self._make_tray))
        self._patches.append(mock.patch.object(desktop, "SingleInstance", _FakeSingle))
        self._patches.append(mock.patch.object(desktop, "ShowWindowListener", _FakeListener))
        for p in self._patches:
            p.start()

    def _make_tray(self, icon_path=None, commands=None, status_provider=None) -> _FakeTray:
        t = _FakeTray(icon_path, commands or {}, status_provider or (lambda: {}))
        self.tray_instances.append(t)
        return t

    def _make_app(self, name="t.db", text=TEXT_A):
        db = Database(self.tmp / name)
        collector = MetricsCollector(make_config(), db)
        # 1.3.3：/slots 不碰真实网络（黑孔每轮 1.5s ConnectTimeout 拖慢套件）
        async def _slots_mock():
            return None
        collector._fetch_slots = _slots_mock
        parsed = parse_metrics(text)

        async def _fetch_parsed():
            return parsed

        collector._fetch_parsed = _fetch_parsed
        return db, collector, build_app(db, collector)

    def _start_server(self, app, name="t.db"):
        port = _free_port()
        server, thread = desktop.run_uvicorn_in_thread(app, "127.0.0.1", port)
        self._servers.append((server, thread))
        self.assertTrue(
            desktop.wait_for_ready(f"http://127.0.0.1:{port}", timeout=15, poll=0.1),
            "uvicorn 线程启动后 API 应在限时内就绪",
        )
        return port

    def _wait_http(self, url: str, timeout: float = 15.0) -> None:
        """轮询任意 URL 直到 200（用于没有 /api/status 的假 metrics 服务）。

        trust_env=False：轮询的是本机回环的假服务，绝不应走开发机的系统代理
        （RC-004：死系统代理会让这里 15s 全超时，误报"服务未就绪"——与生产
        同一根因，测试基础设施也要代理鲁棒）。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if httpx.get(url, timeout=1.0, trust_env=False).status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.1)
        self.fail(f"服务未在限时内就绪: {url}")

    # ------------------------------------------------------------------
    # 基础工具（与 Phase 5 相同）
    # ------------------------------------------------------------------

    def test_wait_for_ready_and_shutdown_closes_db(self):
        db, collector, app = self._make_app()
        self._start_server(app)
        # 就绪 = lifespan 首次采集完成 -> baseline 已写库
        conn = sqlite3.connect(str(db.path))
        names = {r[0] for r in conn.execute("SELECT metric_name FROM state")}
        conn.close()
        # 1.6 项1：baseline 键带身份前缀 llama:{identity}:（desktop 测试端口动态）
        self.assertTrue(
            any(k.endswith(":llamacpp:prompt_tokens_total") for k in names), names)
        self.assertIsNotNone(db._conn)
        server, thread = self._servers[-1]
        desktop.stop_uvicorn(server, thread, timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(db._conn)  # lifespan 关闭时 SQLite 已关

    def test_wait_for_ready_timeout(self):
        port = _free_port()  # 无监听
        t0 = time.time()
        self.assertFalse(desktop.wait_for_ready(f"http://127.0.0.1:{port}", timeout=1.0, poll=0.1))
        self.assertLess(time.time() - t0, 3.0)

    def test_ready_timeout_accommodates_post_reboot_load(self):
        # RC-002：系统重启后负载高（开机自启任务、GPU 驱动重新初始化）会拖慢
        # uvicorn 事件循环，/api/status 可能 30s 内不返回 200，导致 autostart
        # 实例误判"API 未就绪"而退出（用户需手动重启）。就绪超时必须足够大
        # （>= 60s）容纳重启后负载。
        self.assertGreaterEqual(desktop.READY_TIMEOUT_SECONDS, 60.0)

    def test_no_leftover_uvicorn_threads(self):
        db, collector, app = self._make_app(name="threads.db")
        self._start_server(app)
        server, thread = self._servers[-1]
        desktop.stop_uvicorn(server, thread, timeout=10)
        leftovers = [t for t in threading.enumerate() if t.name == "llamamonitor-uvicorn" and t.is_alive()]
        self.assertEqual(leftovers, [])

    # ------------------------------------------------------------------
    # Phase 10：main() 端到端（假窗口）
    # ------------------------------------------------------------------

    def _start_fake_metrics(self) -> str:
        metrics_port = _free_port()
        metrics_app = FastAPI()

        @metrics_app.get("/metrics")
        async def _fake_metrics():
            return PlainTextResponse(TEXT_A, media_type="text/plain")

        m_server, m_thread = desktop.run_uvicorn_in_thread(metrics_app, "127.0.0.1", metrics_port)
        self._servers.append((m_server, m_thread))
        self._wait_http(f"http://127.0.0.1:{metrics_port}/metrics")
        return f"http://127.0.0.1:{metrics_port}"

    def _run_main(self, port, metrics_url, db_file, argv=None):
        cfg = make_config(url=metrics_url)
        cfg.web.port = port
        loaded = make_loaded(cfg, self.tmp)
        argv = argv or ["desktop.py", "--db", str(db_file)]
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "lad")}), \
             mock.patch.object(sys, "argv", argv):
            return desktop.main(loaded=loaded)

    def test_main_close_window_hides_to_tray_then_exit(self):
        """点 X -> 隐藏到托盘（监控继续）；托盘 Exit -> 优雅关闭。"""
        metrics_url = self._start_fake_metrics()
        port = _free_port()
        db_file = self.tmp / "main.db"

        def on_start():
            w = self.webview_calls["window"]
            # 用户点 X（应用仍在 RUNNING）：closing 应返回 False（取消关闭）
            self.webview_calls["close_result"] = w.events.closing.call(w)
            if self.webview_calls["close_result"] is False:
                # 应用继续运行；随后用户点托盘 Exit
                self.tray_instances[0].commands["exit"]()

        self._patch_fakes(_make_fake_webview(self.webview_calls, on_start=on_start))
        rc = self._run_main(port, metrics_url, db_file)
        self.assertEqual(rc, 0)

        # 窗口参数
        title, url, kwargs = self.webview_calls["create"]
        self.assertEqual(title, desktop.WINDOW_TITLE)
        self.assertEqual(url, f"http://127.0.0.1:{port}/")
        self.assertEqual(kwargs["width"], desktop.WINDOW_WIDTH)
        self.assertEqual(kwargs["height"], desktop.WINDOW_HEIGHT)
        self.assertEqual(kwargs["min_size"], desktop.WINDOW_MIN_SIZE)
        self.assertFalse(kwargs["hidden"])  # 前台模式

        # 点 X：被取消（返回 False）且窗口被隐藏（不是销毁）
        self.assertIs(self.webview_calls["close_result"], False)
        w = self.webview_calls["window"]
        self.assertTrue(w.hidden)
        self.assertTrue(w.destroyed)  # 最终托盘 Exit 时销毁

        # 托盘启动过且已停止
        self.assertTrue(self.tray_instances[0].started)
        self.assertTrue(self.tray_instances[0].stopped)

        # SQLite 已正常提交：baseline state 存在
        conn = sqlite3.connect(db_file)
        try:
            names = {r[0] for r in conn.execute("SELECT metric_name FROM state")}
        finally:
            conn.close()
        # 1.6 项1：baseline 键带身份前缀 llama:{identity}:（fake server 端口动态）
        self.assertTrue(
            any(k.endswith(":llamacpp:prompt_tokens_total") for k in names), names)
        self.assertGreaterEqual(len(names), 8)

    def test_tray_commands_accept_pystray_two_arg_signature(self):
        """
        回归：pystray 以 (icon, menu_item) 两个参数调用菜单 action——
        左键默认项（Menu.__call__）与右键菜单（_handler）两条路径都是
        action(icon, item)。零参 lambda 会抛 TypeError 且被 pystray 内部
        吞掉，表现为"菜单点了没反应"。这里按 pystray 的真实调用约定逐个验证。
        """
        metrics_url = self._start_fake_metrics()
        port = _free_port()
        db_file = self.tmp / "tray2arg.db"

        def on_start():
            cmds = self.tray_instances[0].commands
            icon, item = object(), object()  # pystray 调用约定：action(icon, item)
            for key in ("open", "open_data", "open_logs", "autostart_toggle"):
                cmds[key](icon, item)  # 必须不抛异常
            cmds["exit"](icon, item)   # 最后：触发优雅关闭

        # open_folder 走真实 os.startfile 会弹资源管理器：测试中 mock 掉
        # （由 _patch_fakes 统一 start/stop）
        self._patches.append(mock.patch.object(desktop, "open_folder", lambda target: str(self.tmp / target)))
        self._patch_fakes(_make_fake_webview(self.webview_calls, on_start=on_start))
        rc = self._run_main(port, metrics_url, db_file)
        self.assertEqual(rc, 0)

        # "open" 经由 dispatcher 执行 show（dispatcher.stop 保证命令排空后返回）
        self.assertTrue(self.webview_calls["window"].shown)
        self.assertTrue(self.tray_instances[0].stopped)

        # 停掉假 metrics 服务，再检查端口释放与无残留线程
        m_server, m_thread = self._servers.pop()
        desktop.stop_uvicorn(m_server, m_thread, timeout=10)
        self.assertFalse(desktop._port_in_use("127.0.0.1", port))
        leftovers = [t for t in threading.enumerate() if t.name == "llamamonitor-uvicorn" and t.is_alive()]
        self.assertEqual(leftovers, [])

    def test_main_with_host_0000_reaches_api_via_loopback(self):
        """REL-1.1.4-001 端到端（1.1.6 跟进，用户实机两轮故障）：web.host=0.0.0.0
        （bind-any，让手机走局域网 IP 访问）时：
        - 就绪探测经环回拿到 200 → main() rc==0（1.1.4 前 Winsock connect
          0.0.0.0 失败 10049，120s 后误判"API 未就绪"退出 rc==1）；
        - 桌面窗口加载 127.0.0.1（1.1.5 只修了自探测；窗口仍加载
          http://0.0.0.0:port 时 Edge/WebView2 报 ERR_ADDRESS_INVALID 白屏）。"""
        metrics_url = self._start_fake_metrics()
        port = _free_port()
        db_file = self.tmp / "bindany.db"

        # 服务存活期间的环回可达性记录（on_start 内不 assert：抛异常会破坏
        # 假 webview 流程导致 main 挂起）
        reach = {}

        def on_start():
            # 验证窗口实际加载的地址（环回）可达；重试 6 次（on_start 与
            # 事件循环在高负载下可能有毫秒级竞态/首包延迟，非产品问题）
            import time as _time
            last = None
            for _ in range(6):
                try:
                    r = httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=2.0, trust_env=False)
                    reach["status"] = r.status_code
                    break
                except Exception as e:
                    last = e
                    _time.sleep(0.5)
            if "status" not in reach:
                reach["status"] = f"ERR {type(last).__name__}"
            # 通过托盘 Exit 退出（前台路径，窗口已创建）
            self.tray_instances[0].commands["exit"]()

        self._patch_fakes(_make_fake_webview(self.webview_calls, on_start=on_start))
        cfg = make_config(url=metrics_url)
        cfg.web.host = "0.0.0.0"
        cfg.web.port = port
        loaded = make_loaded(cfg, self.tmp)
        argv = ["desktop.py", "--db", str(db_file)]
        bind_calls = []
        _orig_run = desktop.run_uvicorn_in_thread

        def _capture_bind(app_, host, port_):
            bind_calls.append((host, port_))
            return _orig_run(app_, host, port_)

        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "lad")}), \
             mock.patch.object(sys, "argv", argv), \
             mock.patch.object(desktop, "run_uvicorn_in_thread", side_effect=_capture_bind):
            rc = desktop.main(loaded=loaded)
        # rc==0 意味着 wait_for_ready 拿到 200（API 就绪）
        self.assertEqual(rc, 0)
        # uvicorn 仍绑定原始 0.0.0.0（bind-any）——手机经局域网 IP 可达；
        # 只改"打开/访问"地址，不动监听绑定（防回归：绑定改环回则手机失联）
        self.assertEqual(bind_calls, [("0.0.0.0", port)])
        # 窗口加载环回地址（Edge 对 0.0.0.0 连接目标报 ERR_ADDRESS_INVALID）
        _, url, _ = self.webview_calls["create"]
        self.assertEqual(url, f"http://127.0.0.1:{port}/")
        # 服务存活期间环回可达（窗口实际加载的地址）
        self.assertEqual(reach.get("status"), 200)

    def test_main_background_mode_creates_hidden_window(self):
        """--background：窗口以 hidden=True 创建（不闪一下），其余流程相同。"""
        metrics_url = self._start_fake_metrics()
        port = _free_port()
        db_file = self.tmp / "bg.db"

        def on_start():
            # 后台模式：直接通过托盘 Exit 退出
            self.tray_instances[0].commands["exit"]()

        self._patch_fakes(_make_fake_webview(self.webview_calls, on_start=on_start))
        rc = self._run_main(port, metrics_url, db_file, argv=["desktop.py", "--background", "--db", str(db_file)])
        self.assertEqual(rc, 0)
        _, _, kwargs = self.webview_calls["create"]
        self.assertTrue(kwargs["hidden"])  # 后台隐藏创建

    def test_main_webview_failure_falls_back_to_browser(self):
        """pywebview 创建窗口失败 -> 浏览器回退 -> 托盘 Exit 退出。"""
        metrics_url = self._start_fake_metrics()
        port = _free_port()
        db_file = self.tmp / "fallback.db"
        browser_urls = []

        def on_open(url):
            browser_urls.append(url)
            # 用户在托盘点 Exit（fallback 路径的退出方式）
            self.tray_instances[0].commands["exit"]()

        # 托盘必须先于 webview 创建好（main 的真实顺序），这里确保实例存在
        def on_start():
            pass

        self._patch_fakes(_make_fake_webview(self.webview_calls, on_start=on_start, fail_create=True))
        with mock.patch.object(desktop.webbrowser, "open", side_effect=on_open):
            rc = self._run_main(port, metrics_url, db_file)
        self.assertEqual(rc, 0)
        self.assertEqual(browser_urls, [f"http://127.0.0.1:{port}/"])

    def test_probe_host_maps_bind_any_to_loopback(self):
        """REL-1.1.4-001：bind-any host（0.0.0.0/::）探测改走环回，其余原样。"""
        self.assertEqual(desktop._probe_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(desktop._probe_host("::"), "127.0.0.1")
        self.assertEqual(desktop._probe_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(desktop._probe_host("192.168.1.10"), "192.168.1.10")

    def test_port_in_use_detects_0000_listener_via_loopback(self):
        """REL-1.1.4-001：监听 0.0.0.0:port 时，_port_in_use('0.0.0.0', port) 必须
        为 True（Winsock 直连 0.0.0.0 是 WSAEADDRNOTAVAIL，只能经环回探测）。"""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        s.settimeout(0.2)
        port = s.getsockname()[1]
        stopped = threading.Event()

        def _accept_loop():
            # 持续 accept：Windows 上 backlog 内未 accept 的连接不完成握手，
            # 裸 connect_ex 会失败（与真实监听服务行为一致需要 accept 侧）
            while not stopped.is_set():
                try:
                    conn, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                conn.close()

        t = threading.Thread(target=_accept_loop, daemon=True)
        t.start()
        try:
            # 直连 0.0.0.0 在 Winsock 上永远失败（10049）——探测必须落到 127.0.0.1
            self.assertTrue(desktop._port_in_use("0.0.0.0", port))
            self.assertTrue(desktop._port_in_use("127.0.0.1", port))
        finally:
            stopped.set()
            s.close()
        self.assertFalse(desktop._port_in_use("0.0.0.0", port))

    def test_wait_for_ready_on_0000_listener_via_loopback(self):
        """REL-1.1.4-001 端到端：uvicorn 监听 0.0.0.0 时，内部就绪探测
        必须走环回（http://127.0.0.1:port）才能拿到 200——直连 0.0.0.0
        在 Winsock 上 connect 失败（10049）。"""
        db, collector, app = self._make_app(name="r0.db")
        port = _free_port()
        server, thread = desktop.run_uvicorn_in_thread(app, "0.0.0.0", port)
        self._servers.append((server, thread))
        try:
            self.assertTrue(
                desktop.wait_for_ready(f"http://127.0.0.1:{port}", timeout=15, poll=0.1),
                "uvicorn 监听 0.0.0.0 时经环回应就绪",
            )
            self.assertTrue(desktop._port_in_use("0.0.0.0", port))
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    def test_main_port_occupied_by_existing_llamamonitor(self):
        # 已有 LlamaMonitor 在跑：不接管，浏览器打开，对话框确认后退出，已有进程不受影响
        db, collector, app = self._make_app(name="existing.db")
        port = self._start_server(app)

        def on_start():
            raise AssertionError("端口被占用时不应创建窗口")

        self._patch_fakes(_make_fake_webview(self.webview_calls, on_start=on_start))
        cfg = make_config()
        cfg.web.port = port
        loaded = make_loaded(cfg, self.tmp)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "lad")}), \
             mock.patch.object(desktop.webbrowser, "open") as opened, \
             mock.patch.object(desktop, "_message_box") as mb, \
             mock.patch.object(sys, "argv", ["desktop.py", "--db", str(self.tmp / "x.db")]):
            rc = desktop.main(loaded=loaded)
        self.assertEqual(rc, 0)
        opened.assert_called_once_with(f"http://127.0.0.1:{port}/")
        self.assertTrue(mb.called)  # 阻塞对话框给出退出路径
        # 已有服务仍在运行（未被接管/关闭）
        server, thread = self._servers[-1]
        self.assertFalse(server.should_exit)
        self.assertTrue(thread.is_alive())


class UIVisibleBridgeTests(unittest.TestCase):
    """RC-005 回归：_notify_ui_visible 从 WinForms UI 线程调用时不得自死锁。

    真实根因（py-spy 定位）：_on_closing 跑在 WinForms UI 线程，调用
    evaluate_js；pywebview(edgechromium) 的 evaluate_js 内部 Invoke(把释放
    回调投到 UI 线程自己的 SyncContext) 后 semaphore.acquire() **无超时**
    ——在 UI 线程上等待 UI 线程自己来释放 => 自死锁，消息泵冻结，
    set_on_top / Collector 落盘 / /api/status 全部停摆直到重启。

    修复后 evaluate_js 一律在后台 worker 线程执行：UI 线程只入队最新值即返回。
    本测试用"会阻塞的 evaluate_js"模拟上述等待，断言扮演 UI 线程的调用方
    不被卡住，且 evaluate_js 确实在非 UI 线程上执行。
    """

    def setUp(self):
        # 重置模块级单例（隔离用例）；旧 worker 是 daemon，park 在共享 wake 上
        # 无害——锁保证每个 pending 只被消费一次。
        self._saved = (
            desktop._ui_vis_state["pending"],
            desktop._ui_vis_worker_started,
        )
        desktop._ui_vis_state["pending"] = None
        desktop._ui_vis_worker_started = False
        desktop._ui_vis_wake.clear()

    def tearDown(self):
        # 释放可能仍阻塞在 evaluate_js 上的 worker，并清空 pending
        desktop._ui_vis_state["pending"] = None

    class _BlockingWindow:
        """evaluate_js 会阻塞（模拟等待 UI 线程消息泵）直到 release。"""

        def __init__(self):
            self.release = threading.Event()
            self.calls = []  # (js, thread_name)

        def evaluate_js(self, js):
            self.calls.append((js, threading.current_thread().name))
            self.release.wait(timeout=5)  # UI 线程被占 => 旧实现永久阻塞于此

    def _call_from_ui_thread(self, w):
        """在独立线程扮演 WinForms UI 线程调用 _notify_ui_visible；
        若自死锁，join 超时会失败。"""
        returned = []
        ui = threading.Thread(
            target=lambda: returned.append(desktop._notify_ui_visible(w, False) or "ok"),
            name="fake-ui-thread",
        )
        ui.start()
        ui.join(timeout=2.0)
        self.assertFalse(
            ui.is_alive(),
            "RC-005：UI 线程上的 _notify_ui_visible 自死锁（evaluate_js 同步阻塞）",
        )
        return returned

    def test_notify_does_not_block_ui_thread(self):
        w = self._BlockingWindow()
        returned = self._call_from_ui_thread(w)
        self.assertEqual(returned, ["ok"])
        # 释放阻塞，让后台 worker 完成 evaluate_js，然后确认它确实执行了
        w.release.set()
        deadline = time.monotonic() + 3.0
        while not w.calls and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(w.calls, "worker 应已在后台执行 evaluate_js")
        js, thr = w.calls[0]
        self.assertNotEqual(
            thr, "fake-ui-thread",
            "evaluate_js 不得在 UI 线程执行（否则自死锁）",
        )
        self.assertIn("false", js)

    def test_none_window_is_noop(self):
        # window 为 None 时静默返回，不启动 worker、不入队
        desktop._notify_ui_visible(None, True)
        self.assertIsNone(desktop._ui_vis_state["pending"])

    def test_latest_value_coalesced(self):
        """快速 hide/show 循环：worker 取"最新值"，不丢最终态。"""
        w = self._BlockingWindow()
        w.release = threading.Event()  # 一开始就放行，便于多次调用快速入队
        for v in (True, False, True):
            desktop._notify_ui_visible(w, v)
        w.release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if w.calls:
                break
            time.sleep(0.02)
        self.assertTrue(w.calls)
        # 最终发送的可见性应为最后一次 True
        self.assertIn("true", w.calls[-1][0])


@unittest.skipUnless(sys.platform == "win32", "仅 Windows（pywebview winforms 平台）")
class SetOnTopPatchTests(unittest.TestCase):
    """RC-005(2/2) 回归：pywebview(winforms) set_on_top 打补丁后走非阻塞投递。

    真实根因（0.16.4 托盘 20 次 hide/show 实测复现，py-spy --native 定位）：
    原 set_on_top 跨线程**直接**写 Control.TopMost（不经 Invoke，与 show/hide/
    restore 不同）-> 触发 NtUserSetWindowPos（阻塞式 Win32 调用），调用方 Python
    线程停在该调用上并继续持有 GIL；同时 WinForms UI 线程执行 Python 回调需
    PyGILState_Ensure 获取 GIL => 循环等待 => GIL 星型饿死 => asyncio 事件循环
    （/api/status + 事件循环内 Collector）停摆直到进程重启。
    dump 实证：Thread-5 park 在 NtUserSetWindowPos（持 GIL），UI 线程 park 在
    PyGILState_Ensure（等 GIL）。
    修复：create_window 前 monkeypatch 模块级 set_on_top，改为 BeginInvoke 非阻塞
    投递 + 纯 .NET 方法组委托。本测试断言打补丁后 set_on_top 走 BeginInvoke、
    不跨线程直写 TopMost；句柄未建/同线程时回退同线程直写；未知 uid 无副作用。
    """

    def _wf(self):
        try:
            from webview.platforms import winforms as wf
        except Exception:
            self.skipTest("winforms 不可导入（无 pythonnet/clr）")
        return wf

    def _apply_and_restore(self, wf):
        original = wf.set_on_top
        self.assertTrue(desktop._patch_pywebview_set_on_top())
        return original

    def _restore(self, wf, original):
        wf.set_on_top = original
        try:
            del wf._llamamonitor_set_on_top_patched
        except AttributeError:
            pass

    def test_patch_applies_and_is_idempotent(self):
        wf = self._wf()
        original = wf.set_on_top
        try:
            self._apply_and_restore(wf)
            self.assertIsNot(wf.set_on_top, original, "补丁应替换模块级 set_on_top")
            first = wf.set_on_top
            self.assertTrue(desktop._patch_pywebview_set_on_top(), "二次调用应幂等返回 True")
            self.assertIs(wf.set_on_top, first, "幂等：不得再次替换")
        finally:
            self._restore(wf, original)

    def test_patched_uses_begininvoke_not_direct_cross_thread_write(self):
        wf = self._wf()
        original = wf.set_on_top
        try:
            self._apply_and_restore(wf)
            fake = _FakeControlCrossThread()
            wf.BrowserView.instances["rc005-x"] = fake
            try:
                wf.set_on_top("rc005-x", True)
            finally:
                wf.BrowserView.instances.pop("rc005-x", None)
            self.assertEqual(fake.begin_invoked, [True], "应经 BeginInvoke 非阻塞投递")
            self.assertEqual(fake.direct_set, [], "不得跨线程直写 Control.TopMost")
        finally:
            self._restore(wf, original)

    def test_patched_falls_back_to_direct_write_when_no_handle(self):
        wf = self._wf()
        original = wf.set_on_top
        try:
            self._apply_and_restore(wf)
            fake = _FakeControlNoHandle()
            wf.BrowserView.instances["rc005-y"] = fake
            try:
                wf.set_on_top("rc005-y", False)
            finally:
                wf.BrowserView.instances.pop("rc005-y", None)
            self.assertEqual(fake.direct_set, [False], "句柄未建/同线程时应回退同线程直写")
        finally:
            self._restore(wf, original)

    def test_unknown_uid_is_noop(self):
        wf = self._wf()
        original = wf.set_on_top
        try:
            self._apply_and_restore(wf)
            wf.set_on_top("no-such-uid-rc005", True)  # 不得抛异常
        finally:
            self._restore(wf, original)


class _FakeControlCrossThread:
    """模拟真实 WinForms.Form（句柄已建、跨线程）：记录 BeginInvoke vs 直写。"""

    def __init__(self):
        self.begin_invoked = []
        self.direct_set = []
        self.InvokeRequired = True
        self._topmost = None

    def set_TopMost(self, v):
        self.direct_set.append(v)

    @property
    def TopMost(self):
        return self._topmost

    @TopMost.setter
    def TopMost(self, v):
        self.set_TopMost(v)

    def BeginInvoke(self, delegate, args):
        self.begin_invoked.append(args[0])
        return "op"


class _FakeControlNoHandle:
    """模拟句柄未建：BeginInvoke 抛错、InvokeRequired=False（同线程可直写）。"""

    def __init__(self):
        self.direct_set = []
        self.InvokeRequired = False
        self._topmost = None

    def set_TopMost(self, v):
        self.direct_set.append(v)

    @property
    def TopMost(self):
        return self._topmost

    @TopMost.setter
    def TopMost(self, v):
        self.set_TopMost(v)

    def BeginInvoke(self, delegate, args):
        raise Exception("handle not created")


class DisplayFitTests(unittest.TestCase):
    """1.2.2：分辨率/缩放切换时把窗口夹回工作区（纯函数 + watcher 冒烟）。"""

    def test_window_inside_workarea_noop(self):
        self.assertIsNone(desktop._fit_rect_to_workarea(
            (100, 100, 1400, 900), (0, 0, 2560, 1440), desktop.WINDOW_MIN_SIZE))

    def test_smaller_screen_shrinks_and_clamps(self):
        # 1400x900 窗口切到 1366x768（任务栏占位后工作区 720 高）
        fit = desktop._fit_rect_to_workarea(
            (500, 300, 1400, 900), (0, 0, 1366, 720), desktop.WINDOW_MIN_SIZE)
        self.assertIsNotNone(fit)
        x, y, w, h = fit
        self.assertEqual((w, h), (1366, 720))
        self.assertGreaterEqual(x, 0)
        self.assertLessEqual(x + w, 1366)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(y + h, 720)

    def test_offscreen_right_clamped_back(self):
        fit = desktop._fit_rect_to_workarea(
            (2400, 100, 800, 600), (0, 0, 2560, 1440), desktop.WINDOW_MIN_SIZE)
        self.assertIsNotNone(fit)
        x, y, w, h = fit
        self.assertEqual(x, 2560 - 800)
        self.assertEqual((w, h), (800, 600))

    def test_offscreen_left_top_clamped_to_origin(self):
        fit = desktop._fit_rect_to_workarea(
            (-300, -200, 1000, 650), (0, 0, 1920, 1080), desktop.WINDOW_MIN_SIZE)
        self.assertEqual(fit, (0, 0, 1000, 650))

    def test_workarea_smaller_than_min_keeps_min_size(self):
        fit = desktop._fit_rect_to_workarea(
            (0, 0, 1400, 900), (0, 0, 800, 600), desktop.WINDOW_MIN_SIZE)
        self.assertIsNotNone(fit)
        x, y, w, h = fit
        self.assertEqual((w, h), desktop.WINDOW_MIN_SIZE)
        self.assertEqual((x, y), (0, 0))

    def test_second_monitor_offset(self):
        # 工作区在右侧显示器（x 偏移 2560）
        fit = desktop._fit_rect_to_workarea(
            (2560 + 1500, 100, 1400, 900), (2560, 0, 1920, 1080), desktop.WINDOW_MIN_SIZE)
        self.assertIsNotNone(fit)
        x, y, w, h = fit
        self.assertGreaterEqual(x, 2560)
        self.assertLessEqual(x + w, 2560 + 1920)

    @unittest.skipUnless(sys.platform == "win32", "ctypes.windll 仅 Windows")
    def test_watcher_loop_exits_when_stopped(self):
        stop = threading.Event()
        stop.set()
        # stop 已置位：立即返回，不触碰任何窗口 API
        desktop._display_watcher_loop(stop, lambda: 0, poll_s=0.05)

    def test_hwnd_getter_without_native_returns_zero(self):
        class W:
            pass
        self.assertEqual(desktop._make_hwnd_getter(W())(), 0)


class TestDpiAwareness(unittest.TestCase):
    """1.3.9 跨屏 DPI 适配：进程 awareness 声明 + DPI 缩放纯函数。"""

    def test_scale_rect_for_dpi_scales_size_preserves_position(self):
        self.assertEqual(desktop._scale_rect_for_dpi((0, 0, 1400, 900), 1.5), (0, 0, 2100, 1350))
        self.assertEqual(desktop._scale_rect_for_dpi((10, 20, 100, 50), 1.0), (10, 20, 100, 50))

    def test_scale_rect_for_dpi_rounds_to_nearest_pixel(self):
        self.assertEqual(desktop._scale_rect_for_dpi((0, 0, 100, 100), 1.25), (0, 0, 125, 125))
        self.assertEqual(desktop._scale_rect_for_dpi((0, 0, 101, 101), 1.5), (0, 0, 152, 152))

    def test_scale_rect_for_dpi_floors_to_one_pixel(self):
        self.assertEqual(desktop._scale_rect_for_dpi((0, 0, 2, 2), 0.1), (0, 0, 1, 1))

    @unittest.skipUnless(sys.platform == "win32", "DPI awareness 为 Windows 专属 API")
    def test_set_process_dpi_awareness_returns_bool_without_raising(self):
        self.assertIsInstance(desktop._set_process_dpi_awareness(), bool)


if __name__ == "__main__":
    unittest.main()
