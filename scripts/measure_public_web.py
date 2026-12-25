"""Real public pages, fresh profile, explicit CLI opt-in. No personal tabs or global input."""
import argparse
from contextlib import closing
import getpass
import json
import math
from pathlib import Path
import statistics
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.common.process_isolation import find_conflicting_processes
from src.orchestrator import SwiftDeskOrchestrator
from src.skills.browser_dom import safe, available_mb
from src.skills.public_web import CHAPTERS, BASE, INDEX
from src.host.zhipu_flash import MODEL

CASES = (
    ("如何捕获程序报错", "错误和异常"),
    ("如何遍历循环并提前退出", "控制流"),
    ("怎样组织字典和集合", "数据结构"),
    ("如何读写文本文件", "输入与输出"),
    ("如何定义对象并继承父类", "类"),
    ("如何导入另一个代码文件里的函数", "模块"),
    ("如何用列表模拟队列", "数据结构"),
    ("如何主动抛出异常", "错误和异常"),
    ("怎样格式化打印输出结果", "输入与输出"),
    ("如何用条件分支判断大小", "控制流"),
    ("面向对象的方法和实例是什么", "类"),
    ("如何把程序拆分成包和模块", "模块"),
)


def summarize(rows):
    for group in dict.fromkeys(r["kind"] for r in rows):
        subset = [r for r in rows if r["kind"] == group]
        v = sorted(r["ms"] for r in subset if r["ok"])
        print(group, f"{len(v)}/{len(subset)}", "median, P95 ms",
              (statistics.median(v), v[math.ceil(.95 * len(v))-1]) if v else "-",
              "tokens", sum(r.get("tokens") or 0 for r in subset))
    print("min available MiB", min(r["available"] for r in rows))


def run(*, key=None):
    print("Other controllers", len(find_conflicting_processes()), "isolated headless Edge, no hooks", flush=True)
    if available_mb() < 1200 or not safe():
        raise RuntimeError("Safety precheck failed")
    dest = ROOT / "logs" / ("web_" + uuid.uuid4().hex[:10] + ".jsonl")
    print(dest.name, flush=True)
    rows = []

    def deny(*args):
        raise AssertionError("Unexpected Google request")

    with closing(SwiftDeskOrchestrator(start_kill_switch=False, session_factory=deny)) as agent, dest.open("x") as log:
        def measure(kind, msg, expected, *, allowed=True, idx=None, mode="auto", local_only=False):
            if not safe():
                raise InterruptedError
            steps = []
            start = time.perf_counter()
            out = agent.run_task("网页助手，" + msg, mode=mode, local_only=local_only, timeout_s=21,
                                 on_step=lambda step: steps.append(step.get("action", step["stage"])))
            ms = (time.perf_counter() - start) * 1000
            ok = (out.success is allowed and all(s in out.response for s in expected)
                  and not out.fallback_triggered and not out.side_effect_replays
                  and out.model_used == (MODEL if kind == "flash" else "none"))
            if kind == "cache":
                ok = ok and out.meta.get("cached") is True
            row = dict(kind=kind, ms=round(ms, 2), case=idx, ok=ok, success=out.success,
                       model=out.model_used, tokens=out.meta.get("flash_tokens"),
                       flash_ms=out.meta.get("flash_ms"), steps=steps, available=round(available_mb()))
            rows.append(row)
            log.write(json.dumps(row) + "\n")
            log.flush()
            if not ok and kind not in ("flash", "cache"):
                raise RuntimeError(kind + " " + out.response[:120])
            return out

        if key is not None:
            agent.flash.enable(key, confirmed_free=True)
            for i, (q, gold) in enumerate(CASES):
                url = BASE + CHAPTERS[gold][0] + ".html"
                began = time.monotonic()
                result = measure("flash", "Python " + q, [url], idx=i, mode="auto" if i % 2 == 0 else "flash")
                if not result.success:
                    print("Stopped", result.response[:100])
                    break
                measure("cache", "Python " + q, [url], idx=i)
                while i + 1 < len(CASES) and time.monotonic() - began < 4:
                    if not safe():
                        raise InterruptedError
                    time.sleep(.1)
        else:
            measure("local_denial", "Python 教程，目录", ["仅本地"], allowed=False, local_only=True)
            measure("cold_form", "测试表单，查看选项", ["Default checkbox", "One、Two、Three"])
            for i in range(12):
                if i % 2 == 0:
                    ops = "勾选默认复选框，再选中默认单选框，再下拉选二"
                    selected = ["Default checkbox", "Default radio", "（Two）"]
                else:
                    ops = "取消勾选默认复选框，再选中第一个单选框，再下拉选三"
                    selected = ["Checked checkbox、Checked radio", "（Three）"]
                measure("three", "测试表单，" + ops, ["实际更改 3 项", "selenium.dev"])
                measure("repeat", "测试表单，" + ops, ["实际更改 0 项"])
                measure("check", "测试表单，核对已选", selected)
            measure("denied", "测试表单，勾选默认复选框，再提交", ["禁止提交"], allowed=False)
            measure("preserved", "测试表单，核对已选", selected)
            measure("contents", "Python 教程，目录", [INDEX, *CHAPTERS])
            for i in range(3):
                for chapter, (slug, label) in CHAPTERS.items():
                    expect = [BASE + slug + ".html", label]
                    measure("first_chapter" if not i else "revisit", "打开 Python 教程的" + chapter, expect)
                    measure("read_again", "Python 教程，" + chapter, expect)
            assert not agent.flash.calls
    summarize(rows)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--confirmed-free-flash", action="store_true")
    args = parser.parse_args()
    if args.confirmed_free_flash and not sys.stdin.isatty():
        raise SystemExit("Use an interactive terminal")
    results = run(key=getpass.getpass("Zhipu session key: ") if args.confirmed_free_flash else None)
    if not all(row["ok"] for row in results):
        raise SystemExit(1)
