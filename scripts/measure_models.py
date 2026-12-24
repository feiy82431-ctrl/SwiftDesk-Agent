"""Counterbalanced cold and repeated CLI office trials. Logs only metrics from controlled tasks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if __name__ == "__main__":
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "models" + uuid4().hex

from scripts import run_phase3_iter2_gates as g
from src.host.agy_session import query_agy_usage, QuotaThresholdExceeded
from src.host.model_router import route_model_tier

MODES = ("short_pilot", "long_default", "complex")
CALC = "打开 Windows 计算器，计算 43 * 17 + 6，核对计算器显示结果并返回最终数值。"


def schedule():
    for name, order in (("settings", MODES), ("calculator", MODES[::-1])):
        for mode in order:
            yield name, mode


def run_trial(check, name, mode, call):
    check()
    if g.available_mb() < 500 or g.get_stuck_modifiers():
        raise RuntimeError("unsafe desktop")
    settings = name == "settings"
    check()
    started = time.time()
    out, sample, _ = g.task(call, g.SETTINGS if settings else CALC, False, mode)
    check()
    state = g._read_gate_control(settings, created_after=started)
    hwnd = g.probe_desktop_state()["fg_hwnd_int"]
    if settings:
        verified = state in (0, 1) and out["response"].strip() == ("开" if state else "关")
        if state in (0, 1):
            g.close_verified_settings(hwnd, state, started)
    else:
        verified = state == "737" and out["response"].strip() == "737"
        if state == "737":
            g.close_verified_calculator(hwnd, state)
    ok = (verified and out["success"] and out["guard_ready"] and out["tool_call_count"] > 0
          and out["model_used"] == route_model_tier(mode=mode).model and not out["fallback_triggered"])
    timing = out["cloud_timing"]
    data = dict(control_ok=state in (0, 1) if settings else state == "737",
                response_ok=verified if settings else out["response"].strip() == "737",
                name=name, mode=mode, model=out["model_used"], ok=ok, verified=verified,
                task_ms=out["wall_ms"], dispatch_ms=out["first_dispatch_ms"],
                tools=out["tool_call_count"], tokens=out["delta_tokens"], timing=timing, **sample)
    return data


def main():
    import msvcrt
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--settings-pairs", action="store_true",
                        help="Hydrogen and Helium only, one cold and two reused read-only sessions each")
    args = parser.parse_args()
    target = g.LOGS_DIR / (time.strftime("office_models_%Y%m%d_%H%M%S_") + uuid4().hex[:8] + ".jsonl")
    shared = g.CACHE_DIR / "validation"
    shared.mkdir(exist_ok=True, parents=True)
    with (shared / "runner.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        signature = g.hashes()
        print(target, flush=True)
        with g.monitor_test_desktop() as check:
            for name, mode in schedule():
                # Wait for the preceding verified window to finish normal process teardown.
                deadline = time.monotonic() + 5
                while g.preflight()["active_apps"] and time.monotonic() < deadline:
                    check()
                    time.sleep(.2)
                pre = g.preflight()
                check()
                if set(pre["blocked"]) - {"desktop_control_in_use"} or signature != g.hashes():
                    raise RuntimeError("Desktop busy or signature changed")
                if args.settings_pairs and (name != "settings" or mode == "complex"):
                    continue
                with g.test_ui() as (call, owner, runtime):
                    for index in range(3 if args.settings_pairs else 1):
                        check()
                        if index:
                            deadline = time.monotonic() + 6
                            while set(g.preflight()["active_apps"]) - {"agy.exe"}:
                                check()
                                if time.monotonic() > deadline:
                                    raise RuntimeError("Application did not exit")
                                time.sleep(.1)
                        if g.available_mb() < 500 or g.probe_desktop_state()["locked"]:
                            raise RuntimeError("Desktop no longer safe")
                        before = g.enforce_quota_guard()
                        if name == "calculator" and before["gemini_weekly"] < .204:
                            print("Insufficient margin for another calculator trial", flush=True)
                            return
                        record = run_trial(check, name, mode, call)
                        record["signature"] = signature
                        record["round"] = index + 1
                        try:
                            after = query_agy_usage()
                            actual = record["timing"].get("remaining", {})
                            for key in ("gemini_5h", "gemini_weekly"):
                                start = actual.get(key)
                                end = after.get(key)
                                reset = before["reset_times"].get(key.replace("_", "-"))
                                comparable = (start is not None and end is not None and start >= end and reset
                                              and reset == after["reset_times"].get(key.replace("_", "-")))
                                record[key] = dict(start=start, end=end, delta_pp=round(100*(start-end), 6)
                                                   if comparable else None)
                        finally:
                            with target.open("a", encoding="utf-8") as fp:
                                fp.write(json.dumps(record) + "\n")
                            print(name, mode, record["ok"], record["task_ms"], flush=True)
                        if (after.get("gemini_5h") or 0) < .15 or (after.get("gemini_weekly") or 0) < .20:
                            raise QuotaThresholdExceeded("Quota cutoff")
                        check()
                        if not record["timing"] or signature != g.hashes():
                            raise RuntimeError("Missing timings or changed signature")


if __name__ == "__main__":
    main()
