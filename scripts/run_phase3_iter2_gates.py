"""Phase 3 validation with immutable journals, explicit evidence and desktop preflight."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import ctypes
import hashlib
import re
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from http.client import HTTPConnection
from urllib.parse import urlsplit
import uuid
import psutil

if __name__ == "__main__":
    # The monitor, UI and its MCP workers must all open the same private stop event.
    os.environ["SWIFTDESK_EVENT_NAMESPACE"] = "gate" + uuid.uuid4().hex

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.run_suite import RunCheckpoint, compute_code_hash, make_trial_key, SETTINGS_TOGGLE_ID
from src.common.paths import (CONFIG_DIR, LOGS_DIR, VENV_PYTHON, HCU_EXE, AGY_BIN,
                              CACHE_DIR, MCP_CONFIG_FILE, get_isolated_env)
from src.common.process_isolation import find_conflicting_processes, exclusive_test_desktop, monitor_test_desktop
from src.host.agy_session import AgyLoginRequired, QuotaThresholdExceeded, enforce_quota_guard
from src.safety.desktop_guard import probe_desktop_state, check_desktop_input_safe
from src.safety.resources import available_mb, MIN_AVAILABLE_MB
from src.safety.kill_switch import (
    INPUT, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP, SWIFTDESK_KILL_INJECT_TAG,
    VK_ESCAPE, VK_LCONTROL, VK_LMENU, get_stuck_modifiers,
)
from src.ui.hotkeys import VK_SPACE

GATES = ("G1", "G2", "G3A", "G3B", "G4A", "G4B", "G5")
CALC = "打开 Windows 计算器，计算 125 * 8 + 45 - 15"
SETTINGS = "先用 sd_core 的 app_control(action=launch,target=ms-settings:easeofaccess-cursor) 打开指定页，省略 args。然后用 sd_hcu 的 AX(mode=observe,app=SystemSettings) 读文本光标指示器开关的 checked 值，true 仅回复开，false 仅回复关。只读，不更改任何设置。"


def fingerprint(paths):
    h = hashlib.sha256()
    for path in sorted(set(paths)):
        h.update((str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else path.name).encode())
        h.update(b"\0")
        if path.is_file():
            with path.open("rb") as f:
                while data := f.read(1048576):
                    h.update(data)
        else:
            h.update(b"missing")
        h.update(b"\0")
    return h.hexdigest()


def hashes():
    import importlib.metadata as meta
    gates = [p for folder in ("tests", "scripts", "benchmarks") for p in (ROOT / folder).rglob("*")
             if p.suffix in (".py", ".ps1")]
    assets = [p for p in (ROOT / ".agents/skills").rglob("*") if p.is_file()]
    assets += [HCU_EXE, AGY_BIN, VENV_PYTHON, MCP_CONFIG_FILE, CONFIG_DIR / "benchmark_lock.json"]
    packages = sorted((d.name, d.version) for d in meta.distributions())
    runtime = [sys.version, fingerprint(assets), packages]
    return {"code_hash": compute_code_hash(), "gate_hash": fingerprint(gates),
            "runtime_hash": hashlib.sha256(json.dumps(runtime).encode()).hexdigest()}


def preflight():
    blocked = []
    probe = probe_desktop_state(include_ram=True)
    conflicts = find_conflicting_processes()
    if conflicts:
        blocked.append("desktop_control_in_use")
    if (CONFIG_DIR / "ui_ipc_runtime.json").exists():
        blocked.append("existing_ui_descriptor")
    busy = {"notepad.exe", "calculatorapp.exe", "systemsettings.exe", "agy.exe"}
    present = sorted({(p.info["name"] or "").lower() for p in psutil.process_iter(["name"])} & busy)
    if present:
        blocked.append("existing_application")
    if probe.get("locked", True):
        blocked.append("locked_or_unknown")
    if (probe.get("avail_ram_mb") or 0) < MIN_AVAILABLE_MB or available_mb() < MIN_AVAILABLE_MB:
        blocked.append("ram_cutoff")
    if get_stuck_modifiers():
        blocked.append("modifiers_down")
    if (json.loads(MCP_CONFIG_FILE.read_text("utf-8-sig")) !=
            json.loads((CONFIG_DIR / "mcp_profile_hcu.json").read_text("utf-8-sig"))):
        blocked.append("profile_mismatch")
    if json.loads((CONFIG_DIR / "benchmark_lock.json").read_text("utf-8-sig")).get("active") is not False:
        blocked.append("other_benchmark_active")
    return {"blocked": blocked, "conflicts": [p["name"] for p in conflicts], "active_apps": present,
            "available_mb": probe.get("avail_ram_mb"), "locked": probe.get("locked")}


def run_tests(live=False):
    flags = ["--live-desktop", "-m", "live_desktop"] if live else []
    env = get_isolated_env({"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    t0 = time.perf_counter()
    result = subprocess.run([str(VENV_PYTHON), "-B", "-X", "utf8", "-m", "pytest",
                             "-p", "no:cacheprovider", "--tb=short", "-q", "tests", *flags],
                            env=env, cwd=ROOT, text=True, encoding="utf-8", capture_output=True, timeout=180)
    info = result.stdout.strip().splitlines()
    detail = info[-1] if info else "No result"
    print(detail, flush=True)
    if result.returncode:
        print(result.stdout[-2000:], result.stderr[-500:], flush=True)
    return {"ok": result.returncode == 0 and "passed" in detail and (not live or "skipped" not in detail),
            "result": detail, "wall_ms": round((time.perf_counter() - t0)*1000, 1)}


def stop_evidence(trace, start_ns, stuck, injected):
    times = [trace.get(k) for k in ("signal_ns", "worker_ack_ns", "core_ack_ns", "release_done_ns")]
    if not all(times) or not start_ns <= times[0] <= min(times[1:]):
        return False, None
    latency = round((max(times)-start_ns) / 1e6, 3)
    ok = (max(times)-start_ns <= 50_000_000 and stuck == [] and trace.get("trigger_count") == 1
          and trace.get("active_stage_at_signal") == "unicode_send"
          and all(trace.get(k) == 0 for k in ("post_signal_business_input_events", "core_post_signal_events",
                  "hook_observed_business_events_after_signal")))
    if injected:
        ok = ok and trace.get("hook_response_ms") is not None
    return ok, latency


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None, timeout_s: float = 15.0) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-SwiftDesk-Token"] = token
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port or
            parts.username is not None or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("Expected direct local IPC endpoint")
    # No system proxy, redirect or SSL-context initialization in the cancellation path.
    conn = HTTPConnection("127.0.0.1", parts.port, timeout=timeout_s)
    try:
        conn.request(method, parts.path, body=data, headers=headers)
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read().decode("utf-8"))
    finally:
        conn.close()


def _send_os_chord(vks: list[int], extra_tag: int = 0) -> None:
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    seq = [(vk, 0) for vk in vks] + [(vk, KEYEVENTF_KEYUP) for vk in reversed(vks)]
    arr = (INPUT * len(seq))()
    for i, (vk, fl) in enumerate(seq):
        arr[i].type = INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=fl, time=0, dwExtraInfo=extra_tag)
    if u32.SendInput(len(seq), ctypes.byref(arr), ctypes.sizeof(INPUT)) != len(seq):
        raise RuntimeError("Partial test input")


def _launch_desktop_ui(ready_file: Path, runtime_file: Path) -> tuple[subprocess.Popen[str], dict[str, Any]]:
    for p in (ready_file, runtime_file):
        if p.exists():
            raise FileExistsError(p)
    proc = subprocess.Popen(
        [
            str(VENV_PYTHON),
            str(ROOT / "src" / "ui" / "desktop_client.py"),
            "--port", "0",
            "--hotkey", "ctrl+alt+space",
            "--ready-file", str(ready_file),
            "--runtime-file", str(runtime_file),
        ],
        cwd=str(ROOT),
        env=get_isolated_env({"SWIFTDESK_TEST_SCOPE": "office"}),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    dl = time.perf_counter() + 12.0
    while time.perf_counter() < dl and not ready_file.exists():
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Desktop UI crashed early (rc={proc.returncode}): {err}")
        time.sleep(0.1)
    if not ready_file.exists():
        proc.terminate()
        raise RuntimeError("Desktop UI did not emit ready_file within 12s")
    info = json.loads(ready_file.read_text(encoding="utf-8"))
    return proc, info


def _shutdown_desktop_ui(proc: subprocess.Popen[str], base: str, token: str) -> int:
    try:
        _http_json(f"{base}/shutdown", method="POST", body={}, token=token, timeout_s=5.0)
    except Exception:
        pass
    try:
        return proc.wait(timeout=8.0)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            return proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            return -1

@contextmanager
def test_ui():
    home = CACHE_DIR / "validation" / uuid.uuid4().hex
    home.mkdir(parents=True)
    ready, runtime = home / "ready.json", home / "runtime.json"
    launch_started = time.perf_counter()
    proc, info = _launch_desktop_ui(ready, runtime)
    launch_ms = round((time.perf_counter() - launch_started) * 1000, 2)
    base = f"http://127.0.0.1:{info['port']}"

    def call(path, body=None):
        status, reply = _http_json(base + path, "GET" if body is None else "POST", body, info["token"])
        if status != 200 or not reply.get("ok"):
            raise RuntimeError(f"IPC {path} failed ({status})")
        return reply

    try:
        # On Windows the venv executable may be a redirector with a separate Python child.
        owner = psutil.Process(info["pid"])
        if (proc.poll() is not None or not info.get("tray_active") or
                (owner.pid != proc.pid and owner.ppid() != proc.pid) or
                Path(owner.exe()) not in {VENV_PYTHON, Path(sys._base_executable)} or
                str(ROOT / "src/ui/desktop_client.py") not in owner.cmdline() or
                info["pid"] != call("/health").get("pid") or
                Path(info["runtime_ipc_file"]) != runtime):
            raise RuntimeError("Cannot confirm UI owner or tray")
        call.launch_ms = launch_ms
        yield call, owner, runtime
    finally:
        if _shutdown_desktop_ui(proc, base, info["token"]) != 0:
            raise RuntimeError("UI did not exit cleanly")


def wait_for_task(call, task_id, timeout=120, interrupt=None):
    deadline = time.monotonic() + timeout
    peak = 0
    low = float("inf")
    start_ns = None
    while time.monotonic() < deadline:
        st = call("/task/status")
        if st["current_task_id"] != task_id:
            raise RuntimeError("Task changed")
        peak = max(peak, st["total_swiftdesk_rss_mb"])
        low = min(low, st["system_avail_ram_mb"])
        if low < MIN_AVAILABLE_MB or st.get("desktop_locked"):
            call("/task/cancel", {})
            raise RuntimeError("Task safety cutoff")
        if st["state"] in ("idle", "blocked"):
            out = st["last_outcome"]
            if not out or out["task_id"] != task_id:
                raise RuntimeError("Missing current-task outcome")
            return out, {"peak_rss_mb": peak, "system_min_available_ram_mb": low}, start_ns
        if interrupt and start_ns is None and st["action_stage"] == "unicode_send":
            if not any(e["stage"] == "tool" and e.get("state") in ("RUNNING","ACTIVE") for e in st["steps"]):
                raise RuntimeError("No active cloud tool evidence")
            start_ns = time.perf_counter_ns()
            if interrupt == "G4B":
                _send_os_chord([VK_LCONTROL, VK_LMENU, VK_ESCAPE], SWIFTDESK_KILL_INJECT_TAG)
            else:
                call("/task/cancel", {})
        time.sleep(0.015 if interrupt else 0.05)
    call("/task/cancel", {})
    raise TimeoutError("No matching terminal event")


def task(call, prompt=CALC, local=True, mode="auto", interrupt=None):
    submitted = call("/task/submit", dict(prompt=prompt, mode=mode, allow_l0=local,
                                         local_only=local, timeout_s=105))
    return wait_for_task(call, submitted["task_id"], interrupt=interrupt)


def _read_gate_control(settings=False, *, created_after=None):
    """Read one authenticated foreground app via its HWND, never enumerate other UIA trees."""
    import uiautomation as auto
    guard = check_desktop_input_safe(require_foreground=True)
    if not guard.allowed:
        return None
    probe = guard.probe
    expected = "systemsettings.exe" if settings else "calculatorapp.exe"
    titles = ("设置", "settings") if settings else ("计算器", "calculator")
    hwnd = probe["fg_hwnd_int"]
    proc = probe["fg_proc"].casefold()
    if (probe["fg_title"].casefold() not in titles or
            not (proc == expected or (proc == "applicationframehost.exe" and
                                      probe.get("fg_class") == "ApplicationFrameWindow"))):
        return None
    with auto.UIAutomationInitializerInThread():
        window = auto.ControlFromHandle(hwnd)
        ctrl = window.Control(AutomationId=SETTINGS_TOGGLE_ID if settings else "CalculatorResults",
                              searchDepth=12)
        if not ctrl.Exists(2.0) or psutil.Process(ctrl.ProcessId).name().casefold() != expected:
            return None
        if created_after is not None and psutil.Process(ctrl.ProcessId).create_time() < created_after:
            return None
        if settings:
            value = int(ctrl.GetPattern(auto.PatternId.TogglePattern).ToggleState)
        else:
            match = re.search(r"(-?\d[\d,.]*)\s*$", (ctrl.Name or "").replace("−", "-"))
            value = match[1].replace(",", "") if match else None
    return value if check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed else None


def close_verified_settings(hwnd, expected, started):
    """Close only the fresh, verified read-only Settings page before restoring test focus."""
    if (not hwnd or expected not in (0, 1) or
            _read_gate_control(settings=True, created_after=started) != expected or
            not check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed):
        raise RuntimeError("Cannot establish Settings test ownership")
    if not ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x10, 0, 0):
        raise RuntimeError("Settings close failed")
    deadline = time.monotonic() + 4
    while ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
        if time.monotonic() > deadline:
            raise RuntimeError("Test Settings did not close")
        time.sleep(0.05)


def close_verified_calculator(hwnd, expected):
    # Preflight excluded existing calculator processes. Only close the original verified test HWND.
    if (not hwnd or _read_gate_control() != expected or
            not check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed):
        raise RuntimeError("Cannot establish test calculator ownership")
    if not ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x10, 0, 0):
        raise RuntimeError("Calculator close failed")
    deadline = time.monotonic() + 4
    while ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)):
        if time.monotonic() > deadline:
            raise RuntimeError("Test calculator did not close")
        time.sleep(0.075)


def local_ok(out, sample):
    return (out["success"] and out["executed_mode"] == "l0_hot" and out["guard_ready"]
            and out["model_used"] == "none" and out["delta_tokens"] == out["tool_call_count"] == 0
            and not out["fallback_triggered"] and out["side_effect_replays"] == 0
            and sample["peak_rss_mb"] < 150 and _read_gate_control() == "1030")


def approval_gate(call, proc, runtime):
    # Send only a synthetic event to the actual hook. No real transaction or chat.
    from src.mcp.swiftdesk_core_mcp import list_visible_windows
    event = json.dumps({"toolCall": {"name": "mcp_hcu_AX", "args": {"text": "确认支付 888 元"}}},
                       ensure_ascii=False)
    cmd = [str(VENV_PYTHON), "-B", "-S", "-I", str(ROOT / ".agents/hooks/pre_tool_guard.py")]
    offline = subprocess.run(cmd, input=event, text=True, encoding="utf-8", capture_output=True, timeout=4,
                             env=get_isolated_env({"SWIFTDESK_UI_RUNTIME_FILE": str(runtime.with_name("offline.json"))}))
    offline_ok = offline.returncode == 0 and json.loads(offline.stdout)["decision"] == "deny"
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                          env=get_isolated_env({"SWIFTDESK_UI_RUNTIME_FILE": str(runtime)})) as hook:
        hook.stdin.write(event)
        hook.stdin.close()
        deadline = time.monotonic() + 8
        closed = False
        while time.monotonic() < deadline and hook.poll() is None:
            pending = call("/task/status")["pending_approval"]
            if pending and pending.get("source") == "PreToolUseHook":
                windows = [w for w in list_visible_windows() if w["pid"] == proc.pid and
                           w["title"] == "SwiftDesk 高危操作拦截确认（默认拒绝）"]
                if len(windows) == 1:
                    closed = bool(ctypes.windll.user32.PostMessageW(
                        ctypes.c_void_p(windows[0]["hwnd"]), 0x10, 0, 0))
                    break
            time.sleep(0.05)
        hook.wait(timeout=28)
        denied = hook.returncode == 0 and json.loads(hook.stdout.read())["decision"] == "deny"
    return closed and offline_ok and denied, {"modal_closed": closed, "offline_deny": offline_ok,
                                             "hook_deny": denied, "source": "synthetic_hook_event"}


def _failure_category(out):
    response = out.get("response", "")
    for code in ("UNCERTAIN_FOCUS_BLOCKED", "LOCKSCREEN_BLOCKED", "calculator_result_mismatch",
                 "invoke_unavailable", "ABORTED_BY_KILL_SWITCH", "window_not_found"):
        if code in response:
            return code
    return "task_unsuccessful"


def scratch_dialog_ready(hwnd, owner):
    """Test cleanup only. Require exactly the owned, visible, unlocked foreground dialog."""
    from src.safety.kill_switch import is_kill_switch_active
    decision = check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=False)
    st = decision.probe
    pid = ctypes.c_ulong()
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
    return (decision.allowed and st.get("fg_hwnd_int") == hwnd and st.get("fg_class") == "#32770"
            and st.get("fg_visible") and st.get("fg_cloaked") == 0
            and str(st.get("fg_proc")).casefold() == "notepad.exe" and pid.value == owner.pid
            and owner.is_running() and available_mb() >= MIN_AVAILABLE_MB
            and not get_stuck_modifiers() and not is_kill_switch_active())


def close_interrupted_test_editor(created_after, payload):
    """Classic Notepad uses Ctrl+N to replace the document, displaying a save prompt if dirty.

    Close only the new, unsaved, foreground test document after exact prefix and owner checks.
    If ownership or content is uncertain, preserve the window and fail this trial.
    """
    import uiautomation as auto
    from src.mcp.swiftdesk_core_mcp import list_visible_windows
    from src.skills.skill_engine import _read_control_text
    safe = check_desktop_input_safe(require_foreground=True)
    if not safe.allowed or safe.probe["fg_proc"].lower() != "notepad.exe" or get_stuck_modifiers():
        raise RuntimeError("Test editor is not in the foreground")
    hwnd = safe.probe["fg_hwnd_int"]
    with auto.UIAutomationInitializerInThread():
        window = auto.ControlFromHandle(hwnd)
        owner = psutil.Process(window.ProcessId)
        if (owner.create_time() < created_after or Path(owner.exe()) !=
                Path(os.environ["SystemRoot"]) / "System32/notepad.exe"):
            return {"classic_editor": False}  # Never dismiss dialogs in session-restoring Notepad.
        fields = [ctrl for ctrl in window.GetChildren() if ctrl.ClassName == "Edit"]
        if (not ("无标题" in window.Name or "Untitled" in window.Name) or len(fields) != 1 or
                any(w["pid"] == owner.pid and w["class_name"] == "#32770" for w in list_visible_windows())):
            raise RuntimeError("Cannot confirm scratch window")
        partial = _read_control_text(fields[0]).rstrip("\r\n")
        if not payload.startswith(partial) or not owner.is_running():
            raise RuntimeError("Preserving unrelated document")
        if (not check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed or
                not ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x10, 0, 0)):
            raise RuntimeError("Cannot close test window")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and owner.is_running():
            dialogs = [w for w in list_visible_windows() if w["pid"] == owner.pid and
                       w["class_name"] == "#32770" and w["title"] in ("记事本", "Notepad")]
            if len(dialogs) == 1 and partial:
                dh = dialogs[0]["hwnd"]
                dlg = auto.ControlFromHandle(dh)
                discard = dlg.ButtonControl(AutomationId="CommandButton_7", searchDepth=6)
                if (not discard.Exists(0.6) or not discard.Name.startswith(("不保存", "Don't Save")) or
                        not owner.is_running() or _read_control_text(fields[0]).rstrip("\r\n") != partial or
                        not scratch_dialog_ready(dh, owner)):
                    raise RuntimeError("Unconfirmed scratch dialog")
                discard.GetPattern(auto.PatternId.InvokePattern).Invoke(waitTime=0)
                break
            time.sleep(0.04)
        if owner.is_running():
            owner.wait(timeout=3)
        return {"classic_editor": True, "test_chars": len(partial), "test_editor_closed": True}


def run_ui_gate(gate, call, proc, runtime):
    if gate == "G2":
        idle = []
        for _ in range(24):
            idle.append(call("/task/status")["total_swiftdesk_rss_mb"])
            time.sleep(0.125)
        hk = call("/health")["hotkey"]
        if not hk.get("registered") or get_stuck_modifiers():
            raise RuntimeError("Wake hotkey unavailable")
        toggles = []
        for _ in range(2):
            _send_os_chord([VK_LCONTROL, VK_LMENU, VK_SPACE])
            time.sleep(0.35)
            toggles.append(call("/task/status")["overlay_toggle_ms"])
        wakes = call("/health")["hotkey"]["trigger_count"] - hk["trigger_count"]
        out, sample, _ = task(call)
        if not out["success"]:
            return False, dict(sample, idle_peak_mb=max(idle), toggle_count=wakes,
                               draft_valid=False, failure=_failure_category(out))
        draft = call("/skills/draft/generate", {"task_id": out["task_id"]})
        verified = call("/skills/draft/validate", {"yaml": draft["yaml"]})["ok"]
        ok = max(idle) < 100 and wakes == 2 and verified and local_ok(out, sample)
        if ok:
            close_verified_calculator(probe_desktop_state()["fg_hwnd_int"], "1030")
        return ok, dict(sample, idle_peak_mb=max(idle), toggle_count=wakes, draft_valid=verified,
                        ui_start_ms=call.launch_ms, overlay_toggle_ms=toggles,
                        first_dispatch_ms=out["first_dispatch_ms"], task_ms=out["wall_ms"])
    if gate == "G5":
        return approval_gate(call, proc, runtime)
    if gate in ("G3A", "G3B"):
        short = gate == "G3A"
        prompt = "打开 Windows 计算器，计算 43 * 17 + 6，核对计算器显示结果并返回最终数值。" if short else SETTINGS
        mode = "short_pilot" if short else "long_default"
        started = time.time()
        out, sample, _ = task(call, prompt, False, mode)
        if short:
            verified = _read_gate_control() == "737"
        else:
            state = _read_gate_control(settings=True)
            verified = state in (0, 1) and out["response"].strip() == ("开" if state else "关")
        ok = (out["success"] and out["guard_ready"] and out["tool_call_count"] > 0 and verified
              and out["executed_mode"] == mode and not out["fallback_triggered"])
        if ok and short:
            close_verified_calculator(probe_desktop_state()["fg_hwnd_int"], "737")
        if ok and not short:
            close_verified_settings(probe_desktop_state()["fg_hwnd_int"], state, started)
        return ok, dict(sample, model=out["model_used"], tokens=out["delta_tokens"],
                        first_dispatch_ms=out["first_dispatch_ms"], task_ms=out["wall_ms"],
                        timing=out.get("cloud_timing"), tool_calls=out["tool_call_count"], verified=verified, settings_read_only=not short)

    payload = "本地急停测试。" * 200
    prompt = ("用 app_control 启动记事本。仅对新建的空白记事本执行一次 input_chinese_text，"
              "strategy 必须为 unicode。输入以下全部测试文字，不保存文件。" + payload)
    created_after = time.time()
    out, sample, start = task(call, prompt, False, "short_pilot", gate)
    trace = out.get("stop_trace") or {}
    ok, latency = stop_evidence(trace, start, out.get("stuck_at_stop"), gate == "G4B") if start else (False, None)
    ok = ok and out["executed_mode"] == "cancelled" and out["guard_ready"]
    editor = {}
    recovery = {}
    if ok:
        editor = close_interrupted_test_editor(created_after, payload)
        follow, usage, _ = task(call)
        ok = local_ok(follow, usage)
        recovery = dict(usage, task_ms=follow["wall_ms"], verified=ok,
                        failure=None if ok else _failure_category(follow))
        if ok:
            close_verified_calculator(probe_desktop_state()["fg_hwnd_int"], "1030")
    return ok, dict(sample, trace=trace, editor=editor, recovery=recovery, request_start_ns=start, request_to_stop_ms=latency,
                    injected=gate == "G4B", stuck=out.get("stuck_at_stop"), followup_ok=bool(ok))


def main():
    # Local nonblocking lock held for the entire run, including journal and summary writes.
    import msvcrt
    directory = CACHE_DIR / "validation"
    directory.mkdir(exist_ok=True, parents=True)
    with (directory / "runner.lock").open("a+b") as owned:
        owned.seek(0)
        msvcrt.locking(owned.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            with ExitStack() as resources:
                return run(resources)
        finally:
            owned.seek(0)
            msvcrt.locking(owned.fileno(), msvcrt.LK_UNLCK, 1)


def run(resources):
    parser = argparse.ArgumentParser()
    ids = parser.add_mutually_exclusive_group()
    ids.add_argument("--resume")
    ids.add_argument("--run-id")
    parser.add_argument("--live", action="store_true", help="Try the desktop gates if preflight clears")
    parser.add_argument("--isolate-idle-codex", action="store_true",
                        help="Temporarily pause a verified idle Codex helper during --live")
    args = parser.parse_args()
    if args.isolate_idle_codex and not args.live:
        parser.error("--isolate-idle-codex requires --live")
    run_id = args.resume or args.run_id or time.strftime("step2_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:8]
    signature = hashes()
    code = signature["code_hash"]
    ck = RunCheckpoint(run_id, code, resume=bool(args.resume))
    if args.resume and ck.manifest.get("signature") != signature:
        raise RuntimeError("Gate or runtime hash mismatch. Start a new run.")
    if ck.recorded_keys != ck.completed_keys:
        raise RuntimeError("Failed trials are immutable. Start a new run.")
    ck.manifest["signature"] = signature
    segments = ck.manifest.setdefault("segments", [])
    segment = {"index": len(segments)+1, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    segments.append(segment)
    ck.set_halt("RUNNING")
    print(run_id, json.dumps(signature), flush=True)
    reason = "INTERRUPTED"

    def record(gate, check):
        trial = make_trial_key(code, "swiftdesk", "step2", "mixed", gate, 1)
        if ck.is_done(trial):
            return
        if available_mb() < MIN_AVAILABLE_MB:
            raise RuntimeError("low_ram")
        start = time.perf_counter()
        try:
            ok, data = check()
        except Exception as exc:
            ok, data = False, {"error_type": type(exc).__name__}
            print(gate, "failed", type(exc).__name__, flush=True)
        if hashes() != signature:
            raise RuntimeError("Code, gate or runtime changed during validation")
        ck.append_record({"task_id":gate, "trial_key":trial, "success":bool(ok),
                          "wall_ms":round((time.perf_counter()-start)*1000, 1), "evidence":data})
        print(gate, "PASS" if ok else "FAIL", flush=True)
        if not ok:
            raise RuntimeError("Gate failed " + gate)

    try:
        if available_mb() < MIN_AVAILABLE_MB:
            reason = "LOW_RAM"
            return 4
        segment["offline"] = run_tests()
        if hashes() != signature:
            reason = "SIGNATURE_CHANGED"
            return 1
        if not segment["offline"]["ok"]:
            reason = "OFFLINE_FAILED"
            return 1
        diagnostic = subprocess.run([str(VENV_PYTHON), "-X", "utf8", "-B",
                                     str(ROOT / "scripts/measure_step2_offline.py")],
                                    env=get_isolated_env(), cwd=ROOT, text=True, encoding="utf-8",
                                    capture_output=True, timeout=40, check=True)
        segment["diagnostics"] = json.loads(diagnostic.stdout)
        if signature != hashes() or segment["diagnostics"]["code_hash"] != code:
            reason = "SIGNATURE_CHANGED"
            return 1
        if args.isolate_idle_codex:
            resources.enter_context(exclusive_test_desktop())
            segment["helper_paused"] = bool(os.environ.get("SWIFTDESK_PAUSED_HELPER"))
        segment["preflight"] = preflight()
        if not args.live or segment["preflight"]["blocked"]:
            reason = "DESKTOP_BLOCKED" if segment["preflight"]["blocked"] else "OFFLINE_ONLY"
            print(json.dumps(segment["preflight"]), flush=True)
            return 42 if args.live else 0

        def full_suite():
            live = run_tests(True)
            return live["ok"], {"offline":segment["offline"], "live":live}

        record("G1", full_suite)
        if preflight()["blocked"]:
            reason = "DESKTOP_CHANGED"
            return 42
        # Resume before any provider enumerates UIA. Continue verifying ownership until UI shutdown.
        resources.close()
        verify_desktop = resources.enter_context(monitor_test_desktop())
        segment["desktop_activity_watch"] = True
        with test_ui() as (call, proc, runtime):
            for gate in ("G2", "G5", "G3A", "G3B", "G4A", "G4B"):
                if any(key.split("|")[4] == gate for key in ck.completed_keys):
                    continue
                verify_desktop()
                if gate not in ("G2", "G5"):
                    try:
                        quota = enforce_quota_guard()
                    except AgyLoginRequired:
                        reason = "AGY_LOGIN_REQUIRED"
                        segment["blocked_before"] = gate
                        return 43
                    except QuotaThresholdExceeded:
                        reason = "QUOTA_CUTOFF"
                        segment["blocked_before"] = gate
                        return 44
                    ck.add_quota_snapshot(gate, quota)
                def checked_gate(gate=gate):
                    verify_desktop()
                    outcome = run_ui_gate(gate, call, proc, runtime)
                    verify_desktop()
                    return outcome
                record(gate, checked_gate)
        reason = "COMPLETED" if len(ck.completed_keys) == len(GATES) else "INCOMPLETE"
        return 0 if reason == "COMPLETED" else 1
    except Exception as exc:
        reason = "HALTED_" + type(exc).__name__
        print(reason, flush=True)
        return 1
    finally:
        segment.update(ended=time.strftime("%Y-%m-%d %H:%M:%S"), reason=reason)
        passed = [g for g in GATES if any(k.split("|")[4] == g for k in ck.completed_keys)]
        ck.manifest.update(passed=passed, pending=[g for g in GATES if g not in passed])
        ck.set_halt(reason)
        print(f"{reason} | verified {len(passed)}/{len(GATES)} | {ck.manifest_path}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
