"""Exercise the real UI task queue without global hotkeys, visible windows or cloud models."""
from pathlib import Path
import json
import math
import os
import statistics
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    namespace = "queue" + uuid.uuid4().hex[:10]
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = namespace
    from src.common.process_isolation import find_conflicting_processes
    from src.skills.browser_dom import available_mb, safe
    from src.ui.desktop_client import SwiftDeskRuntimeController

    print("Other controllers:", len(find_conflicting_processes()), "no global input")
    if available_mb() < 1200 or not safe():
        raise RuntimeError("Safety precheck failed")

    def offline(*args, **kwargs):
        raise AssertionError("Unexpected cloud request")

    dest = ROOT / "logs" / (namespace + ".jsonl")
    print(dest.name, flush=True)
    controller = SwiftDeskRuntimeController(start_kill_switch=False, session_factory=offline,
        runtime_ipc_file=ROOT / ".cache" / (namespace + ".json"), history_file=dest.with_suffix(".history"))
    rows = []

    def run(prompt, expected):
        t = time.perf_counter()
        task = controller.submit_task("网页沙盒演示，" + prompt, mode="long_default", timeout_s=15)
        if not task["ok"]:
            raise RuntimeError(task["error"])
        while True:
            event, rec = controller._ui_queue.get(timeout=20)
            if event == "task_done":
                break
        elapsed = round(1000 * (time.perf_counter() - t), 2)
        if (rec["task_id"] != task["task_id"] or not rec["success"] or rec["model_used"] != "none"
                or expected not in rec["response"] or rec["side_effect_replays"] or rec["fallback_triggered"]):
            raise RuntimeError(rec["response"][:80])
        rss = rec["post_rss"]
        row = dict(ms=elapsed, dispatch=rec["first_dispatch_ms"], host=rss["ui_self_rss_mb"],
                   edge=rss["dom_rss_mb"], handles=rss["host_handles"], free=round(available_mb()))
        rows.append(row)
        with dest.open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    try:
        run("选择每周，再勾选桌面提醒，再下拉排序选按日期", "实际更改 3 项")
        for i in range(300):
            target = ("每天", "每周")[i % 2]
            run("选择" + target, target + "（已选）")
        run("核对已选", "每周、桌面提醒、排序（按日期）")
        print("cold", rows[0]["ms"], "hot", len(rows) - 2, "verified readback", rows[-1]["ms"])
        for name in ("ms", "dispatch", "host", "edge", "handles", "free"):
            vs = [r[name] for r in rows[1:-1] if r[name] is not None]
            if vs:
                print(name, "median/p95/min/max/first/last", statistics.median(vs),
                      sorted(vs)[math.ceil(.95 * len(vs))-1], min(vs), max(vs), vs[0], vs[-1])
        if not any(row["edge"] for row in rows):
            raise RuntimeError("Browser was not counted")
    finally:
        controller.close()
    if controller.get_rss_breakdown()["dom_rss_mb"]:
        raise RuntimeError("Stale browser sample")
    if "每周" in dest.with_suffix(".history").read_text(encoding="utf8"):
        raise RuntimeError("Unexpected unredacted history")


if __name__ == "__main__":
    main()
