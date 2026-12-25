"""Offline headless Edge. No desktop input, cloud sessions, or user profiles."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
import uuid
import psutil


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "dom" + uuid.uuid4().hex
    from src.common.paths import LOGS_DIR
    from src.orchestrator import SwiftDeskOrchestrator
    from src.safety.resources import available_mb
    from src.common.process_isolation import find_conflicting_processes
    from src.skills import browser_dom

    print("Other controller processes:", len(find_conflicting_processes()), "no desktop hooks or UI input")
    if available_mb() < 1150 or not browser_dom.safe():
        raise RuntimeError("Preconditions unavailable")
    def off(*args, **kwargs):
        raise AssertionError("Unexpected model session")

    agent = SwiftDeskOrchestrator(start_kill_switch=False, session_factory=off)
    pid = psutil.Process()
    rows = []
    dest = LOGS_DIR / ("dom_" + uuid.uuid4().hex[:10] + ".jsonl")
    print(dest, flush=True)

    def run(kind, text, expected, success=True):
        start = time.perf_counter()
        r = agent.run_task("网页沙盒「演示」" + text, timeout_s=14)
        elapsed = (time.perf_counter() - start) * 1000
        ok = (r.success is success and r.mode == "l0_hot" and r.model_used == "none"
              and not r.side_effect_replays and not r.fallback_triggered and expected in r.response)
        rss = pid.memory_info().rss
        for child in pid.children(recursive=True):
            try:
                rss += child.memory_info().rss
            except psutil.Error:
                pass
        row = dict(kind=kind, ok=ok, ms=round(elapsed, 2), rss=round(pid.memory_info().rss / 1048576, 1),
                   tree_mb=round(rss/1048576, 1), avail=round(available_mb()))
        rows.append(row)
        with dest.open("a") as stream:
            stream.write(json.dumps(row) + "\n")
        if not ok:
            raise RuntimeError(r.response[:90])

    try:
        run("cold", "选择「每周」", "实际更改 1 项")
        for i in range(30):
            target = ("每天", "每周")[i % 2]
            run("switch", f"选择「{target}」", "实际更改 1 项")
            run("repeat", f"选择「{target}」", "实际更改 0 项")
            run("readback", "核对已选", target)
        for i in range(20):
            scope, box, sort = (("所有设备", "勾选", "按日期"), ("仅本机", "取消勾选", "按名称"))[i % 2]
            run("batch", f"选择「{scope}」，再{box}「桌面提醒」，再下拉「排序」选「{sort}」", "实际更改 3 项")
            result = scope + "、每周、" + ("桌面提醒、" if i % 2 == 0 else "") + "排序（" + sort + "）"
            run("batch_verify", "核对已选", result)
        run("reject", "选择「每月」，再选择「每周」", "同组", False)
        run("reject", "选择「每年」", "唯一", False)
        run("reject", "选择「每周」，再提交", "不可提交", False)
        run("preserve", "核对已选", "仅本机、每周、排序（按名称）")
        run("dictation", "选择每天，再勾选桌面提醒，再下拉排序选按日期。", "实际更改 3 项")
        run("dictation_check", "核对已选", "仅本机、每天、桌面提醒、排序（按日期）")
        for i in range(20):
            scope, period, sort = (("所有设备", "每月", "按名称"), ("仅本机", "每天", "按日期"))[i%2]
            run("fields", f"请把同步范围设为{scope}，再将提醒频率改成{period}，再排序选{sort}", "实际更改 3 项")
            run("fields_check", "核对已选", f"{scope}、{period}、桌面提醒、排序（{sort}）")
        # Alternate the order within pairs, from the same starting values in both arms.
        for i in range(20):
            for batched in (bool(i % 2), not bool(i % 2)):
                actions = ["同步范围改成所有设备", "提醒频率改成每月", "排序设为按名称"]
                if batched:
                    run("combined", "，再".join(actions), "实际更改 3 项")
                else:
                    for operation in actions:
                        run("separate", operation, "实际更改 1 项")
                run("compare_check", "核对已选", "所有设备、每月、桌面提醒、排序（按名称）")
                run("reset", "同步范围改成仅本机，再提醒频率改成每天，再排序设为按日期", "实际更改 3 项")
        run("wrong_field", "同步范围选每周", "唯一", False)
        run("preserve_fields", "核对已选", "仅本机、每天、桌面提醒、排序（按日期）")
    finally:
        agent.close()
    for kind in dict.fromkeys(r["kind"] for r in rows):
        vs = sorted(r["ms"] for r in rows if r["kind"] == kind)
        print(kind, len(vs), statistics.median(vs), vs[math.ceil(len(vs)*.95)-1])
    splits = [r["ms"] for r in rows if r["kind"] == "separate"]
    triples = [sum(splits[i:i+3]) for i in range(0, len(splits), 3)]
    combined = [r["ms"] for r in rows if r["kind"] == "combined"]
    print("three separate calls median", statistics.median(triples), "P95", sorted(triples)[18],
          "median reduction %", round(100 * (1-statistics.median(combined)/statistics.median(triples)), 1))
    print(len(rows), "host/tree RSS peaks MiB", max(r["rss"] for r in rows),
          max(r["tree_mb"] for r in rows), "min free MiB", min(r["avail"] for r in rows))


if __name__ == "__main__":
    main()
