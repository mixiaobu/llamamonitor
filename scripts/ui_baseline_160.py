#!/usr/bin/env python3
"""1.5.1/1.6 第三步——改前画面基线截图（任务书 :44「先用同一批数据截取改前画面」）。

用同一运行中的 dev server（默认 8912，真实 llama.cpp 数据）对三个改版目标页
（概览 overview / 分析 perf / 用量 usage）在四个关键视口截图，另存其余六页
1920×1080 基线与三页浅色主题基线。产出 artifacts/ui-160-before/。

复用 ui_audit.py 的 Audit/CDP（headless Edge + _fix_visibility 防 visibleOnly
任务休眠 + goto_page 真实点击导航）。改版完成后用同一脚本/同一数据重拍
「改后」对照（--out artifacts/ui-160-after）。

用法：
    python scripts/ui_baseline_160.py [--url http://127.0.0.1:8912] [--out 目录]
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_audit import Audit  # noqa: E402

VIEWPORTS = [
    (1366, 768, False),
    (1600, 900, False),
    (1920, 1080, False),
    (390, 844, True),
]
KEY_PAGES = ["overview", "perf", "usage"]          # 第三步改版三页
ALL_PAGES = ["overview", "usage", "performance", "perf",
             "system", "gpu", "history", "settings", "about"]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://127.0.0.1:8912")
    ap.add_argument("--port", type=int, default=9341)
    ap.add_argument("--out", default=os.path.join("artifacts", "ui-160-before"))
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--settle", type=float, default=4.0,
                    help="首屏导航后的数据 priming 等待秒数")
    args = ap.parse_args()

    au = Audit(args.url, args.port, args.out, headed=args.headed).start()
    shots = 0
    try:
        if not au.navigate(settle=args.settle):
            print("FATAL: 页面未加载完成")
            return 2
        # 数据 priming：等实时轮询至少完成一轮（1s 级任务 + 页面数据渲染）
        au.cdp.drain(4.0)

        # 1) 三个改版目标页 × 四视口
        for (w, h, mob) in VIEWPORTS:
            au.set_viewport(w, h, mob)
            au.cdp.drain(1.5)
            for key in KEY_PAGES:
                if not au.goto_page(key):
                    print(f"WARN: goto {key} 失败 @ {w}x{h}（mobile={mob}）")
                au.cdp.drain(3.0)
                p = os.path.join(args.out, f"before-{key}-{w}x{h}.png")
                au.shot(p)
                shots += 1
                print(f"shot {p}")

        # 2) 其余六页 @1920×1080（公共规范/六页改版的改前基线）
        au.set_viewport(1920, 1080, False)
        au.cdp.drain(1.0)
        for key in ALL_PAGES:
            if key in KEY_PAGES:
                continue
            if not au.goto_page(key):
                print(f"WARN: goto {key} 失败")
            au.cdp.drain(2.5)
            p = os.path.join(args.out, f"before-{key}-1920x1080.png")
            au.shot(p)
            shots += 1
            print(f"shot {p}")

        # 3) 三页浅色主题基线 @1920×1080（主题对比检查用）
        theme = au.set_theme("light")
        au.cdp.drain(1.0)
        for key in KEY_PAGES:
            if not au.goto_page(key):
                print(f"WARN: goto {key}(light) 失败")
            au.cdp.drain(2.5)
            p = os.path.join(args.out, f"before-{key}-1920x1080-light.png")
            au.shot(p)
            shots += 1
            print(f"shot {p}")
        au.set_theme("dark")

        print(f"theme_hook={theme} errors={len(au.errors)} "
              f"net_fail={len(au.net_fail)} shots={shots}")
        for e in au.errors[:10]:
            print(f"  console-error: {e}")
        for e in au.net_fail[:10]:
            print(f"  net-fail: {e}")
        return 0
    finally:
        au.stop()


if __name__ == "__main__":
    sys.exit(main())