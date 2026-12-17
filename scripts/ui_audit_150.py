# -*- coding: utf-8 -*-
"""TokenMonitor 1.5.0 巡检（阶段三~六）— 页面级任务治理 + 统一新鲜度
（C3/C8/C9/B4/B13）+ 阶段六扩展：监测提醒区块（B1）、能耗趋势图（B8）、
调度器分区一致性（I）、与 v1.4.2 基线零回归对比（ui_audit.py check）。

复用 scripts/ui_audit.py 的 Edge CDP 底座（Audit/CDP 类、独立临时 profile、
headless 焦点修复），只做阶段三行为断言：

  A. 后端审计面：/api/scheduler/audit 每任务带 staleness{age_ms,status}；
     kind=deadline 且 runs>0 的任务不得为 unknown（provider 回退修复回归）。
  B. 后端域级新鲜度：/api/gpu/live、/api/system/live 返回统一 freshness 字段。
  C. 页面作用域治理（C3/C9）：LM.poll.audit() 的 pageActive/paused/pages——
     mtp 仅 overview（首载后 paused）；perfAuto 仅 performance；daily 含 usage。
  D. B4 自动刷新保留：性能分析页（perf）设筛选 -> 等 13s（>12s 周期）->
     perfAuto.runs 增长、筛选/范围控件 DOM 保留、/api/perf/requests 查询串
     仍带筛选参数（state 未被 auto-refresh 重置）。
  E. B13 使用页新鲜度 badge：#usageFreshness 可见 + 文案为五态之一。
  F. 巡检期间无新增非噪音控制台错误 / 无 >=400 网络失败。
  G. B1 监测提醒区块（阶段六扩展）：#ovAttentionSection 显隐与
     /api/overview.attention{hidden,items,total_count,remaining} 一致；
     item 行数=items 数（≤3）；remaining>0 才有「还有 N 项提醒」。
  H. B8 能耗趋势图（阶段六扩展）：system 页 #chartSysEnergy 与 gpu 页
     #chartGpuEnergy canvas 已创建（页面钩子触发）。
  I. 调度器分区一致性（阶段六扩展）：LM.poll.audit() 全任务
     pageActive == started && !paused && (!pages || pages 含当前页)。

用法:
  python scripts/ui_audit_150.py --url http://127.0.0.1:8912 --port 9335
退出码: 0=全部通过; 1=有失败; 2=环境错误（Edge/服务不可达）。
"""
import argparse
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from ui_audit import Audit, http_json, noise  # noqa: E402  （同目录复用）

FRESH_KEYS = ("source_timestamp", "received_at", "last_success_at",
              "last_attempt_at", "age_ms", "sample_sequence",
              "consecutive_failures", "last_error", "status")
FRESH_STATES = ("fresh", "delayed", "stale", "unavailable", "unknown")
BADGE_LABELS = ("实时", "延迟", "数据已过期", "无数据", "状态未知", "服务器不可用")


class Audit150:
    def __init__(self, base, out):
        self.base = base.rstrip("/")
        self.out = out
        self.results = []   # (name, ok, detail)

    def check(self, name, ok, detail=""):
        self.results.append((name, bool(ok), str(detail)))
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}" + (f" — {detail}" if detail and not ok else ""))
        return ok

    # ---------- A/B：后端断言（HTTP） ----------
    def backend_checks(self):
        audit = http_json(self.base + "/api/scheduler/audit")
        tasks = audit.get("tasks") or []
        self.check("A1 audit 任务注册", len(tasks) >= 8, f"task_count={audit.get('task_count')}")
        bad_shape, bad_state, ran_unknown = [], [], []
        for t in tasks:
            st = t.get("staleness")
            if not isinstance(st, dict) or "age_ms" not in st or "status" not in st:
                bad_shape.append(t.get("name"))
                continue
            if st["status"] not in FRESH_STATES:
                bad_state.append(f"{t.get('name')}:{st['status']}")
            if t.get("kind") == "deadline" and (t.get("runs") or 0) > 0 \
                    and st["status"] == "unknown":
                ran_unknown.append(t.get("name"))
        self.check("A2 staleness 字段形状", not bad_shape, f"缺字段: {bad_shape}")
        self.check("A3 staleness 状态合法", not bad_state, f"非法: {bad_state}")
        self.check("A4 已运行任务非 unknown（provider 回退）", not ran_unknown,
                   f"runs>0 仍 unknown: {ran_unknown}")
        # provider 任务（strata-*）必须有真实 runs（sched 回退生效）；
        # 长周期任务（>=60s）首轮未到属正常，只要求短周期任务已运行
        strata = [t for t in tasks if str(t.get("name", "")).startswith("strata-")]
        short_zero = [t["name"] for t in strata
                      if (t.get("interval_ms") or 0) and t["interval_ms"] < 60000
                      and (t.get("runs") or 0) == 0]
        self.check("A5 短周期 strata 任务已运行", not short_zero,
                   f"runs=0: {short_zero}")

        for path in ("/api/gpu/live?minutes=5", "/api/system/live?minutes=5"):
            try:
                d = http_json(self.base + path)
            except Exception as exc:  # noqa: BLE001
                self.check(f"B {path}", False, f"请求失败: {exc}")
                continue
            fr = d.get("freshness")
            ok = isinstance(fr, dict) and all(k in fr for k in FRESH_KEYS) \
                and fr.get("status") in FRESH_STATES
            self.check(f"B {path} freshness", ok,
                       f"keys={sorted(fr) if isinstance(fr, dict) else fr}")

    # ---------- C/D/E：浏览器断言 ----------
    def poll_audit(self, au):
        return au.cdp.eval_json("JSON.stringify(LM.poll.audit())")

    def browser_checks(self, au):
        # 等待 bootstrap 完成（LM.poll + 任务注册）
        end = time.time() + 15
        n_tasks = 0
        while time.time() < end:
            n_tasks = len(self.poll_audit(au) or {})
            if n_tasks >= 20:
                break
            au.cdp.drain(0.5)
        # A6：IIFE 完整性——LM.app 导出字面量在 IIFE 执行期求值，若 init 内
        # 声明的函数被导出引用（如 applyConfigHot），作用域错误会让整个 IIFE
        # 中断：0 任务、0 钩子、0 图表且无可见报错。此断言专防该类回归。
        hot = au.cdp.eval_json(
            "JSON.stringify({app: typeof LM.app === 'object',"
            "hot: typeof (LM.app || {}).applyConfigHot === 'function',"
            "poll: typeof LM.poll === 'object', charts: typeof LM.charts === 'object'})")
        self.check("A6 app.js IIFE 完整（LM.app/applyConfigHot/poll/charts）",
                   hot.get("app") and hot.get("hot") and hot.get("poll")
                   and hot.get("charts"), f"typeof={hot}")
        self.check("C0 任务已注册", n_tasks >= 20, f"audit 任务数={n_tasks}")

        # 初始页 = overview
        page = au.active_page()
        self.check("C1 初始页为 overview", page == "overview", f"active={page}")
        au.cdp.drain(3.0)   # 等 refreshOverview 首载完成（pause mtp）
        a = self.poll_audit(au)

        # --- C3：mtp 注册契约 + overview 页激活 + C9 首载后暂停 ---
        mtp = a.get("mtp") or {}
        self.check("C2 mtp pages=overview", mtp.get("pages") == ["overview"],
                   f"pages={mtp.get('pages')}")
        self.check("C3 mtp overview 页激活", mtp.get("pageActive") is True,
                   f"pageActive={mtp.get('pageActive')}")
        self.check("C4 mtp 首载后 paused（C9）", mtp.get("paused") is True,
                   f"paused={mtp.get('paused')} runs={mtp.get('runs')}")

        # --- perfAuto 注册契约（非 perf 页不激活） ---
        pa = a.get("perfAuto") or {}
        self.check("C5 perfAuto pages=perf", pa.get("pages") == ["perf"],
                   f"pages={pa.get('pages')}")
        self.check("C6 perfAuto 非性能分析页不激活", pa.get("pageActive") is False,
                   f"pageActive={pa.get('pageActive')}")

        # --- 切页治理：gpu 页 -> mtp/daily 停；回 overview -> 恢复 ---
        self.check("N1 切到 gpu 页", au.goto_page("gpu"), f"active={au.active_page()}")
        a = self.poll_audit(au)
        self.check("C7 离开 overview 后 mtp 不激活",
                   (a.get("mtp") or {}).get("pageActive") is False,
                   f"pageActive={(a.get('mtp') or {}).get('pageActive')}")
        runs_mtp_gpu = (a.get("mtp") or {}).get("runs")
        au.cdp.drain(3.0)   # 跨一个 mtp 周期（2s）：不得再增长
        a2 = self.poll_audit(au)
        self.check("C8 mtp 离开页面后停止计时",
                   (a2.get("mtp") or {}).get("runs") == runs_mtp_gpu,
                   f"runs {runs_mtp_gpu} -> {(a2.get('mtp') or {}).get('runs')}")
        self.check("N2 切回 overview", au.goto_page("overview"), f"active={au.active_page()}")
        au.cdp.drain(2.5)
        a = self.poll_audit(au)
        self.check("C9 回到 overview mtp 恢复", (a.get("mtp") or {}).get("pageActive") is True,
                   f"pageActive={(a.get('mtp') or {}).get('pageActive')}")

        # --- G：B1 监测提醒区块（overview 页，紧跟 C9 之后） ---
        # 竞态说明：JSON 与 DOM 读取间隔 <1s，attention 内容在健康服务上稳定；
        # 不一致时优先怀疑渲染中断（IIFE/钩子），其次才是数据竞态。
        try:
            att = (http_json(self.base + "/api/overview") or {}).get("attention") or {}
        except Exception as exc:  # noqa: BLE001
            att = {}
            self.check("G0 /api/overview 可达", False, f"{exc}")
        dom = au.cdp.eval_json(
            "(()=>{var s=document.getElementById('ovAttentionSection');"
            "var l=document.getElementById('ovAttentionList');"
            "if(!s||!l) return JSON.stringify({missing:true});"
            "var m=l.querySelector('.attention-more');"
            "return JSON.stringify({hidden:s.hidden,"
            "items:l.querySelectorAll('.attention-item').length,"
            "more:m?m.textContent:null});})()")
        exp_hidden = bool(att.get("hidden")) or not (att.get("items") or [])
        self.check("G1 attention 区块显隐与 API 一致",
                   (not dom.get("missing")) and dom.get("hidden") == exp_hidden,
                   f"dom={dom} api_hidden={exp_hidden} att={ {k: att.get(k) for k in ('total_count', 'remaining', 'hidden')} }")
        self.check("G2 attention item 行数=API items 数",
                   dom.get("items") == len(att.get("items") or []),
                   f"dom={dom.get('items')} api={len(att.get('items') or [])}")
        rem = att.get("remaining") or 0
        more = dom.get("more")
        self.check("G3 「还有 N 项提醒」仅 remaining>0",
                   (rem > 0) == bool(more) and (rem <= 0 or f"还有 {rem} 项提醒" in (more or "")),
                   f"remaining={rem} more={more}")

        # --- D：B4 性能分析页（perf）自动刷新保留筛选/范围 ---
        self.check("N3 切到 perf（性能分析）", au.goto_page("perf"),
                   f"active={au.active_page()}")
        au.cdp.drain(2.5)
        a = self.poll_audit(au)
        self.check("C10 perfAuto perf 页激活",
                   (a.get("perfAuto") or {}).get("pageActive") is True,
                   f"pageActive={(a.get('perfAuto') or {}).get('pageActive')}")
        # A8 移至 browser_checks 末尾：TPS/PCIe/延迟趋势 canvas 在
        # "performance"（推理性能）页，与 "perf"（性能分析）是不同页键。
        runs0 = (a.get("perfAuto") or {}).get("runs") or 0
        # 设筛选（instance id）并派发 input+change（绑定监听两种都发）
        au.cdp.evaluate(
            "(()=>{var el=document.getElementById('perfInstanceFilter');"
            "el.value='audit150xyz';"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));return el.value;})()")
        snap0 = au.cdp.evaluate(
            "JSON.stringify({range:document.getElementById('perfRange').innerHTML,"
            "inst:document.getElementById('perfInstanceFilter').value,"
            "finish:document.getElementById('perfFinishFilter').value,"
            "reuse:document.getElementById('perfReuseFilter').value})")
        au.cdp.clear_events()
        au.cdp.drain(13.5)   # > 12s 周期：至少 1 轮 auto-refresh
        runs1 = (self.poll_audit(au).get("perfAuto") or {}).get("runs") or 0
        self.check("D1 perfAuto 12s 周期执行", runs1 > runs0, f"runs {runs0} -> {runs1}")
        snap1 = au.cdp.evaluate(
            "JSON.stringify({range:document.getElementById('perfRange').innerHTML,"
            "inst:document.getElementById('perfInstanceFilter').value,"
            "finish:document.getElementById('perfFinishFilter').value,"
            "reuse:document.getElementById('perfReuseFilter').value})")
        self.check("D2 筛选/范围控件保留（B4）", snap0 == snap1,
                   f"before={snap0} after={snap1}")
        # auto-refresh 的请求必须仍带筛选参数（state.filters 未被重置）
        urls = [e.get("params", {}).get("request", {}).get("url", "")
                for e in au.cdp.events_of("Network.requestWillBeSent")]
        perf_urls = [u for u in urls if "/api/perf/requests" in u]
        carried = [u for u in perf_urls if "instance_id=audit150xyz" in u]
        self.check("D3 auto-refresh 请求携带保留筛选", bool(carried) and bool(perf_urls),
                   f"perf 请求={len(perf_urls)} 带筛选={len(carried)}")
        # 清理筛选，避免影响后续巡检
        au.cdp.evaluate(
            "(()=>{var el=document.getElementById('perfInstanceFilter');"
            "el.value='';el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));})()")

        # --- E：B13 使用页新鲜度 badge ---
        self.check("N4 切到 usage", au.goto_page("usage"), f"active={au.active_page()}")
        au.cdp.drain(3.0)
        badge = au.cdp.eval_json(
            "(()=>{var b=document.getElementById('usageFreshness');"
            "if(!b) return JSON.stringify({missing:true});"
            "var t=b.querySelector('.fb-text');"
            "return JSON.stringify({hidden:b.hidden,cls:b.className,"
            "text:t?t.textContent:''});})()")
        ok = (not badge.get("missing")) and badge.get("hidden") is False \
            and any(badge.get("text", "").startswith(x) for x in BADGE_LABELS)
        self.check("E1 usageFreshness badge 可见+文案", ok, f"badge={badge}")
        # daily 任务在 usage 页激活
        a = self.poll_audit(au)
        self.check("E2 daily 在 usage 页激活",
                   (a.get("daily") or {}).get("pageActive") is True,
                   f"pageActive={(a.get('daily') or {}).get('pageActive')}")
        # --- I：调度器分区一致性（全任务，当前页=usage） ---
        inconsistent = []
        for name, t in (a or {}).items():
            if not isinstance(t, dict):
                continue
            pages = t.get("pages")
            expected = bool(t.get("started")) and not t.get("paused") \
                and (not pages or "usage" in pages)
            if bool(t.get("pageActive")) != expected:
                inconsistent.append(f"{name}: pageActive={t.get('pageActive')} "
                                    f"started={t.get('started')} paused={t.get('paused')} pages={pages}")
        self.check("I1 分区一致性（pageActive==started&&!paused&&inPages）",
                   not inconsistent, f"不一致: {inconsistent[:5]}")
        au.shot(os.path.join(self.out, "usage_freshness.png"))

        # --- A8：推理性能页（performance）图表 canvas ---
        # IIFE 死亡/钩子不触发 → 0 canvas。钩子 ensurePageCharts 与 onShow
        # 同帧（navigation.js:72），onShow 时容器已布局，canvas 应在。
        self.check("N5 切到 performance（推理性能）",
                   au.goto_page("performance"), f"active={au.active_page()}")
        au.cdp.drain(2.0)
        canv = au.cdp.eval_json(
            "JSON.stringify(['chartTps','chartPcie','chartLatTrend'].map(function(id){"
            "var el=document.getElementById(id);"
            "return el ? !!el.querySelector('canvas') : null;}))")
        self.check("A8 performance 页三图表 canvas 已创建",
                   canv == [True, True, True], f"canvases={canv}")

        # --- H：B8 能耗趋势图（system / gpu 页 canvas，阶段六扩展） ---
        self.check("N6 切到 system", au.goto_page("system"), f"active={au.active_page()}")
        au.cdp.drain(2.5)
        sys_canvas = au.cdp.eval_json(
            "(()=>{var el=document.getElementById('chartSysEnergy');"
            "return el ? !!el.querySelector('canvas') : null;})()")
        self.check("H1 system 页能耗趋势图 canvas", sys_canvas is True,
                   f"chartSysEnergy canvas={sys_canvas}")
        self.check("N7 切到 gpu", au.goto_page("gpu"), f"active={au.active_page()}")
        au.cdp.drain(2.5)
        gpu_canvas = au.cdp.eval_json(
            "(()=>{var el=document.getElementById('chartGpuEnergy');"
            "return el ? !!el.querySelector('canvas') : null;})()")
        self.check("H2 gpu 页能耗趋势图 canvas", gpu_canvas is True,
                   f"chartGpuEnergy canvas={gpu_canvas}")

    # ---------- F：控制台/网络 ----------
    def hygiene_checks(self, au):
        errs = [e for e in au.errors if not noise(e)]
        self.check("F1 无控制台错误", not errs, f"errors={errs[:5]}")
        self.check("F2 无 >=400 网络失败", not au.net_fail, f"fail={au.net_fail[:5]}")


def main():
    ap = argparse.ArgumentParser(description="1.5.0 UI/后端巡检（阶段三~六）")
    ap.add_argument("--url", default="http://127.0.0.1:8912")
    ap.add_argument("--port", type=int, default=9335, help="Edge CDP 调试端口")
    ap.add_argument("--out", default=os.path.join(ROOT, "artifacts", "ui-150-phase3"))
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--no-browser", action="store_true", help="只跑后端断言 A/B")
    a = ap.parse_args()

    os.makedirs(a.out, exist_ok=True)
    au150 = Audit150(a.url, a.out)
    try:
        au150.backend_checks()
    except Exception as exc:  # noqa: BLE001
        au150.check("A0 后端可达", False, f"{exc}")
        _finish(au150, None)
        return

    if not a.no_browser:
        edge = Audit(a.url, a.port, a.out, headed=a.headed)
        try:
            edge.start()
        except Exception as exc:  # noqa: BLE001
            au150.check("N0 Edge 启动", False, f"{exc}")
            _finish(au150, None)
            return
        try:
            edge.set_viewport(1600, 900, False)
            edge.navigate(settle=4.0)
            au150.browser_checks(edge)
            au150.hygiene_checks(edge)
        finally:
            edge.stop()
    _finish(au150, a.out)


def _finish(au150, out):
    n_fail = sum(1 for _, ok, _ in au150.results if not ok)
    payload = {"total": len(au150.results), "failed": n_fail,
               "results": [{"name": n, "ok": ok, "detail": d}
                           for n, ok, d in au150.results]}
    if out:
        path = os.path.join(out, "audit150_result.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"结果已写入 {path}")
    print(f"== 1.5.0 巡检：{len(au150.results) - n_fail}/{len(au150.results)} 通过 ==")
    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    main()
