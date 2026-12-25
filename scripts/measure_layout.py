"""Verified changes on one fresh Calculator. Requires an idle, unlocked desktop."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import sys
import time
import uuid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=5)
    opts = parser.parse_args()
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "layout" + uuid.uuid4().hex
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts import run_phase3_iter2_gates as g
    from src.mcp.swiftdesk_core_mcp import list_visible_windows

    pre = g.preflight()
    if (set(pre["blocked"]) - {"desktop_control_in_use", "existing_application"}
            or set(pre["active_apps"]) & {"calculatorapp.exe", "agy.exe"}):
        raise RuntimeError(pre["blocked"])
    path = g.LOGS_DIR / ("layout_" + time.strftime("%Y%m%d_%H%M%S") + ".jsonl")
    print(path, flush=True)
    user = ctypes.windll.user32
    with g.monitor_test_desktop() as check, g.test_ui() as (call, _, _), path.open("x") as log:
        def safe():
            check()
            if g.get_stuck_modifiers() or g.available_mb() < 500 or g.probe_desktop_state()["locked"]:
                raise RuntimeError("Desktop unsafe")
        safe()
        if any(w["process_name"].casefold() == "calculatorapp.exe"
               or w["title"] in ("计算器", "Calculator") for w in list_visible_windows()):
            raise RuntimeError("Calculator already present")
        started = time.time()
        r, _, _ = g.task(call, "打开计算器")
        hwnd = g.probe_desktop_state()["fg_hwnd_int"]
        h = ctypes.c_void_p(hwnd)
        if not r["success"] or not hwnd or g._read_gate_control(created_after=started) != "0":
            raise RuntimeError("Cannot establish ownership")

        def state():
            if user.IsIconic(h):
                return "min"
            if not g.check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed:
                return None
            return "max" if user.IsZoomed(h) else "normal"

        initial = state()

        def measure(prompt, target):
            safe()
            start = time.perf_counter()
            submitted = call("/task/submit", dict(prompt=prompt, local_only=True, allow_l0=True, timeout_s=8))
            visible_ms = None
            while time.perf_counter() - start < 2:
                if state() == target:
                    visible_ms = round((time.perf_counter() - start) * 1000, 2)
                    break
                time.sleep(.004)
            result, sample, _ = g.wait_for_task(call, submitted["task_id"], timeout=12)
            safe()
            ok = (result["success"] and result["executed_mode"] == "l0_hot" and result["guard_ready"]
                  and result["model_used"] == "none" and result["delta_tokens"] == result["tool_call_count"] == 0
                  and not result["fallback_triggered"] and not result["side_effect_replays"]
                  and sample["peak_rss_mb"] < 150 and visible_ms is not None and state() == target
                  and (target == "min" or g._read_gate_control(created_after=started) == "0"))
            row = dict(action=prompt, ok=ok, state_ms=visible_ms, wall_ms=result["wall_ms"],
                       dispatch_ms=result["first_dispatch_ms"], rss=sample["peak_rss_mb"])
            log.write(json.dumps(row) + "\n")
            log.flush()
            print(row, flush=True)
            if not ok:
                raise RuntimeError(result["response"][:80])
        try:
            if initial == "max":
                measure("还原计算器", "normal")
            for _ in range(opts.rounds):
                for prompt, target in (("把计算器最大化", "max"), ("还原计算器", "normal"),
                                       ("最小化计算器", "min"), ("切回计算器", "normal")):
                    measure(prompt, target)
            if initial == "max":
                measure("最大化计算器", "max")
        finally:
            safe()
            if state() == initial and g._read_gate_control(created_after=started) == "0":
                g.close_verified_calculator(hwnd, "0")


if __name__ == "__main__":
    main()
