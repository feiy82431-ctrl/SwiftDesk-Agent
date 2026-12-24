"""Bounded real Calculator smoke test. Requires an exclusive, unlocked desktop, never calls a model."""
from __future__ import annotations

import argparse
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
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "speed" + uuid.uuid4().hex
    from scripts import run_phase3_iter2_gates as g
    from src.mcp.swiftdesk_core_mcp import list_visible_windows
    pre = g.preflight()
    # This benchmark touches only a fresh Calculator and the test overlay. The broader
    # release suite additionally reserves Settings and Notepad, which it edits.
    if (set(pre["blocked"]) - {"desktop_control_in_use", "existing_application"}
            or set(pre["active_apps"]) & {"calculatorapp.exe", "agy.exe"}):
        raise RuntimeError(pre["blocked"])
    g.LOGS_DIR.mkdir(exist_ok=True)
    path = g.LOGS_DIR / ("responsiveness_" + time.strftime("%Y%m%d_%H%M%S") + ".jsonl")
    print(path.name)
    with g.monitor_test_desktop() as check, g.test_ui() as (call, proc, _), path.open("x", encoding="utf8") as out:
        def measure(label, prompt, expected, before, previous=None):
            check()
            if g.get_stuck_modifiers() or g.available_mb() < 500 or g.probe_desktop_state()["locked"]:
                raise RuntimeError("Unsafe desktop")
            start = time.perf_counter()
            task = call("/task/submit", dict(prompt=prompt, local_only=True, allow_l0=True, timeout_s=12))
            visible = None
            while time.perf_counter() - start < 2:
                state = g.probe_desktop_state(include_ram=False)
                if state["locked"]:
                    raise RuntimeError("Desktop locked")
                if (state["fg_visible"] and state["fg_cloaked"] == 0 and state["fg_title"] in ("计算器", "Calculator")
                        and state["fg_proc"].lower() in ("applicationframehost.exe", "calculatorapp.exe")):
                    visible = round((time.perf_counter() - start) * 1000, 2)
                    break
                time.sleep(.005)
            r, sample, _ = g.wait_for_task(call, task["task_id"], timeout=15)
            check()
            hwnd = g.probe_desktop_state()["fg_hwnd_int"]
            actual = g._read_gate_control(created_after=before)
            ok = (visible is not None and (not previous or hwnd == previous) and actual == expected
                  and r["success"] and r["executed_mode"] == "l0_hot" and r["guard_ready"]
                  and not r["fallback_triggered"] and r["side_effect_replays"] == 0
                  and r["model_used"] == "none" and r["delta_tokens"] == r["tool_call_count"] == 0
                  and sample["peak_rss_mb"] < 150)
            row = dict(case=label, ok=ok, visible_ms=visible, wall_ms=r["wall_ms"],
                       dispatch_ms=r["first_dispatch_ms"], steps=r["timing"], **sample)
            out.write(json.dumps(row) + "\n")
            out.flush()
            print(row, flush=True)
            if not ok:
                print("verification", r["success"], r["executed_mode"], actual == expected,
                      previous == hwnd, r["guard_ready"], r["response"][:80] if not r["success"] else "")
                if actual in ("0", "737", "1030") and (not previous or previous == hwnd):
                    g.close_verified_calculator(hwnd, actual)
                raise RuntimeError("Calculator check failed")
            return hwnd

        for i in range(opts.rounds):
            check()
            if any(w["process_name"].casefold() == "calculatorapp.exe" for w in list_visible_windows()):
                raise RuntimeError("Calculator already present")
            started = time.time()
            hwnd = measure("open", "打开计算器", "0", started)
            overlays = [w for w in list_visible_windows() if w["pid"] == proc.pid and w["title"] == "SwiftDesk Agent"]
            if len(overlays) != 1:
                g.close_verified_calculator(hwnd, "0")
                raise RuntimeError("Unable to identify own overlay")
            target = overlays[0]["hwnd"]
            call("/ui/hide", {})
            deadline = time.monotonic() + 1.0
            while any(w["hwnd"] == target for w in list_visible_windows()):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Overlay did not hide")
                time.sleep(.01)
            check()
            if (not call("/health")["hotkey"]["registered"] or g.get_stuck_modifiers()
                    or not g.check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed):
                raise RuntimeError("Unsafe to invoke hotkey")
            g._send_os_chord([g.VK_LCONTROL, g.VK_LMENU, g.VK_SPACE])
            deadline = time.monotonic() + 1.0
            while not g.check_desktop_input_safe(expected_hwnd=target, require_foreground=True).allowed:
                if time.monotonic() >= deadline:
                    g.close_verified_calculator(hwnd, "0")
                    raise RuntimeError("Unable to confirm own overlay")
                time.sleep(.01)
            measure("switch", "切换到计算器", "0", started, hwnd)
            g.close_verified_calculator(hwnd, "0")
            for label, text, expected in (("calc", g.CALC, "1030"),
                                          ("spoken", "算一下四十三乘以十七加六", "737")):
                check()
                hwnd = measure(label, text, expected, time.time())
                g.close_verified_calculator(hwnd, expected)


if __name__ == "__main__":
    main()
