"""Safely isolate conflicting desktop automation engines during testing without deleting any files."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import subprocess
import threading
import time
from pathlib import Path
import psutil

from src.common.paths import SUSPENDED_PROCS_FILE

# Processes that compete for desktop UIA/input hooks
CONFLICT_PROCESS_NAMES = {
    "windows-skydive.exe",
    "codex-computer-use-swift.exe",
}
# Preflight is read-only. An unrelated process must never be terminated for a test.
CONFLICT_PROCESS_NAMES.update({"computer-use.exe", "computer-use-windows-provider.exe", "cua-driver.exe"})


_HELPER = "codex-computer-use-swift.exe"
_LEASE = "SWIFTDESK_PAUSED_HELPER"


def _identity(proc):
    return f"{proc.pid}@{proc.create_time()}"


def _thread_states(proc):
    # A kernel wait can keep psutil's process-wide status at "running" after suspend.
    # Check each thread through the public ProcessThread API as well.
    command = (
        f"(Get-Process -Id {int(proc.pid)} -ErrorAction Stop).Threads | "
        "ForEach-Object { if ($_.ThreadState -eq 'Wait') { "
        "Write-Output ([string]$_.Id + ' ' + [string]$_.WaitReason) "
        "} else { Write-Output ([string]$_.Id + ' Runnable') } }"
    )
    result = subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
         "-NoProfile", "-NonInteractive", "-Command", command],
        creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=6, check=True)
    return dict(line.split() for line in result.stdout.decode("ascii").splitlines() if line.strip())


def _paused_here(proc):
    lease = os.environ.get(_LEASE, "").split("|")
    if len(lease) != 2 or _identity(proc) != lease[0]:
        return False
    states = _thread_states(proc)
    return (len(states) == proc.num_threads() and "Suspended" in states.values() and
            all(state == "Suspended" or (tid == lease[1] and state == "Executive")
                for tid, state in states.items()))


def find_conflicting_processes() -> list[dict]:
    conflicts = []
    for proc in psutil.process_iter(["pid", "name"]):
        name = (proc.info["name"] or "").lower()
        if name not in CONFLICT_PROCESS_NAMES:
            continue
        try:
            if name == _HELPER and _paused_here(proc):
                continue
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            pass
        conflicts.append({"pid": proc.pid, "name": name})
    return conflicts


def _idle_sample(proc):
    parent = proc.parent()
    if not parent or parent.name().lower() != "chatgpt.exe":
        raise RuntimeError("Unknown desktop helper owner")
    app = Path(parent.exe()).parent
    expected = app / "resources/cua_node/bin/node_modules/@oai/sky/bin/windows/swift/x64" / _HELPER
    if (app.parent.parent != Path(os.environ["ProgramFiles"]) / "WindowsApps" or
            not app.parent.name.lower().startswith("openai.codex_") or
            Path(proc.exe()) != expected or proc.status() != psutil.STATUS_RUNNING or
            any(c.name().lower() != "conhost.exe" for c in proc.children())):
        raise RuntimeError("Desktop helper is not eligible for test isolation")
    io = proc.io_counters()
    return _identity(proc), _identity(parent), io.read_count, io.write_count


@contextmanager
def exclusive_test_desktop():
    """Explicit live-test opt-in. Pause only the verified idle Codex helper, never its parent."""
    conflicts = find_conflicting_processes()
    if not conflicts:
        yield
        return
    if len(conflicts) != 1 or conflicts[0]["name"] != _HELPER or _LEASE in os.environ:
        raise RuntimeError("Other desktop automation detected")
    proc = psutil.Process(conflicts[0]["pid"])
    before = _idle_sample(proc)
    initial = _thread_states(proc)
    if not initial or "Suspended" in initial.values():
        raise RuntimeError("Desktop helper already partially suspended")
    waiting = [tid for tid, state in initial.items() if state == "Executive"]
    time.sleep(1)
    if before != _idle_sample(proc):
        raise RuntimeError("Active desktop helper")
    proc.suspend()
    try:
        os.environ[_LEASE] = before[0] + "|" + (waiting[0] if len(waiting) == 1 else "")
        if not _paused_here(proc) or find_conflicting_processes():
            raise RuntimeError("Desktop isolation was not established")
        print(f"Verified paused helper pid={proc.pid}", flush=True)
        yield
    finally:
        os.environ.pop(_LEASE, None)
        if proc.is_running():
            proc.resume()
            if "Suspended" in _thread_states(proc).values():
                raise RuntimeError("Desktop helper did not resume")
            print(f"Verified resumed helper pid={proc.pid}", flush=True)


@contextmanager
def monitor_test_desktop():
    """Frozen UIA clients stall other providers. Watch for IPC activity during HCU use."""
    from src.safety import kill_switch
    namespace = os.environ.get("SWIFTDESK_EVENT_NAMESPACE", "")
    if not namespace or not kill_switch.NAMED_EVENT_NAME.endswith("_" + namespace):
        raise RuntimeError("Test stop event is not isolated")
    conflicts = find_conflicting_processes()
    if len(conflicts) > 1 or (conflicts and conflicts[0]["name"] != _HELPER):
        raise RuntimeError("Other desktop engine is active")
    helper = psutil.Process(conflicts[0]["pid"]) if conflicts else None
    before = None
    if helper:
        before = _idle_sample(helper)
        time.sleep(1)
        if before != _idle_sample(helper):
            raise RuntimeError("Desktop helper is busy")
    owner = psutil.Process()
    done, busy = threading.Event(), threading.Event()

    def unchanged():
        if helper:
            io = helper.io_counters()
            if (io.read_count, io.write_count) != before[2:]:
                return False
        return True

    # A provider can finish briefly after its stdio parent. Retain only proven process identities.
    owned_providers = set()

    def check_engines():
        for item in find_conflicting_processes():
            try:
                proc = psutil.Process(item["pid"])
                if helper and proc == helper and _identity(proc) == before[0]:
                    continue
                if item["name"].lower() in {"computer-use.exe", "computer-use-windows-provider.exe"}:
                    identity = _identity(proc)
                    if identity in owned_providers or owner in proc.parents():
                        owned_providers.add(identity)
                        continue
                if proc.is_running():
                    return False
            except psutil.NoSuchProcess:
                # Normal shutdown can race the snapshot. Never reuse a cached PID.
                continue
        return True

    def watch():
        try:
            next_scan = 0
            while not done.wait(0.008):
                if not unchanged():
                    break
                if time.monotonic() >= next_scan:
                    if not check_engines():
                        break
                    next_scan = time.monotonic() + 0.35
            else:
                return
        except Exception:
            pass
        busy.set()
        kill_switch.set_global_kill_switch()

    def verify():
        if busy.is_set() or not unchanged() or not check_engines():
            raise RuntimeError("Competing desktop activity detected")

    verify()
    watcher = threading.Thread(target=watch, name="SwiftDeskTestIsolation", daemon=True)
    watcher.start()
    try:
        yield verify
    finally:
        done.set()
        watcher.join(timeout=2)
        if watcher.is_alive():
            raise RuntimeError("Desktop watcher did not stop")
        verify()


def suspend_conflicting_engines() -> list[dict]:
    """Compatibility entry point for archived gate runners. Never suspend or kill."""
    conflicts = find_conflicting_processes()
    if conflicts:
        raise RuntimeError("检测到其他桌面引擎，本次测试不启动 " +
                           ", ".join(sorted({p["name"] for p in conflicts})))
    return []


def restore_suspended_engines() -> list[str]:
    """Optionally relaunch top-level user apps recorded in suspended_processes.json."""
    if not SUSPENDED_PROCS_FILE.exists():
        return []
    restarted = []
    items = json.loads(SUSPENDED_PROCS_FILE.read_text(encoding="utf-8"))
    for item in items:
        name = (item.get("name") or "").lower()
        exe = item.get("exe") or ""
        if name == "windows-skydive.exe" and exe and Path(exe).exists():
            subprocess.Popen([exe], creationflags=subprocess.DETACHED_PROCESS)
            restarted.append(exe)
    return restarted
