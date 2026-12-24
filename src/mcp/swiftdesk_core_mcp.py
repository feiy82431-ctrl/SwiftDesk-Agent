"""Windows MCP tools for verified text input, application control and bounded capture."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

# Ensure workspace root is importable when launched directly by agy
_WORKSPACE_ROOT = str(Path(__file__).resolve().parents[2])
if _WORKSPACE_ROOT not in sys.path:
    sys.path.insert(0, _WORKSPACE_ROOT)

# Set comtypes' apartment before its first import on a UIA worker.
if "comtypes" not in sys.modules:
    sys.coinit_flags = 0

from src.skills.verified_io import matches_document
import mss
from PIL import Image
import psutil

from src.common.dpi import (
    enable_per_monitor_dpi_aware_v2,
    get_primary_display_metrics,
    get_window_physical_rect,
)
from src.common.paths import CACHE_DIR, SANDBOX_DIR, get_isolated_env
from src.skills.verified_io import sandbox_text
from src.safety.approval_gate import classify_high_risk
from src.safety.turn_fence import admit
from src.safety.resources import available_mb, MIN_AVAILABLE_MB
from urllib.parse import urlsplit
from src.mcp.winrt_ocr import WinRtOcrClient
from src.safety.desktop_guard import check_desktop_input_safe, probe_desktop_state
from src.safety.kill_switch import (
    SWIFTDESK_BUSINESS_INPUT_TAG,
    check_before_business_uia_mutation,
    is_kill_switch_active,
    record_business_uia_mutation,
    record_worker_ack,
    set_active_stage,
    try_emit_business_sendinput,
    wait_for_handle_or_kill_switch,
    wait_kill_switch_ms,
)
import _ctypes
import queue
import threading

_EDGE_LIGHT_PROFILE_DIR = CACHE_DIR / "edge_light_profile"
_EDGE_LIGHT_FLAGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-sync",
    "--disable-background-networking",
    "--disable-component-extensions-with-background-pages",
    "--disable-features=msEdgeSidebarV2,EdgeDiscover,msEdgeCollections,msEdgeShoppingAssistant,msUndersideButton",
    "--renderer-process-limit=2",
    "--force-renderer-accessibility",
)

_com_recovery_lock = threading.Lock()
_com_recovery_count = 0


def get_com_recovery_count() -> int:
    with _com_recovery_lock:
        return _com_recovery_count


def reset_com_recovery_count() -> None:
    global _com_recovery_count
    with _com_recovery_lock:
        _com_recovery_count = 0


def _increment_com_recovery() -> int:
    global _com_recovery_count
    with _com_recovery_lock:
        _com_recovery_count += 1
        return _com_recovery_count


def is_transient_com_error(exc: BaseException) -> bool:
    if isinstance(exc, _ctypes.COMError):
        return True
    if isinstance(exc, OSError):
        winerr = getattr(exc, "winerror", None)
        if winerr in (-2147418113, -2147023174, -2147220991, -2147417848, -2147467259):
            return True
    msg = str(exc).lower()
    return ("comerror" in msg) or ("-2147418113" in msg) or ("灾难性故障" in msg) or ("rpc_e_" in msg)


def run_uia_with_com_recovery(
    fn: Any,
    retries: int = 2,
    retry_delay_ms: int = 100,
    on_recovery: Any = None,
) -> Any:
    """Execute a UIA/COM callable with bounded recovery on transient `_ctypes.COMError`.

    Each retry waits interruptibly via `wait_kill_switch_ms` and re-invokes `fn` so
    callers running inside `UIAutomationInitializerInThread` acquire a fresh COM apartment.
    """
    last_exc: BaseException | None = None
    for attempt in range(retries + 1):
        if is_kill_switch_active():
            raise InterruptedError("ABORTED_BY_KILL_SWITCH")
        try:
            return fn()
        except Exception as exc:
            if not is_transient_com_error(exc) or attempt >= retries:
                raise
            last_exc = exc
            cnt = _increment_com_recovery()
            if on_recovery:
                try:
                    on_recovery(attempt + 1, exc, cnt)
                except Exception:
                    pass
            if wait_kill_switch_ms(retry_delay_ms):
                raise InterruptedError("ABORTED_BY_KILL_SWITCH")
    if last_exc:
        raise last_exc
    return None

# Enable Per-Monitor DPI Aware v2 immediately on import/startup
enable_per_monitor_dpi_aware_v2()

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_RETURN = 0x0D
VK_DELETE = 0x2E
VK_A = 0x41
VK_V = 0x56

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

SW_RESTORE = 9
SW_MINIMIZE = 6
SW_SHOW = 5
WM_CLOSE = 0x0010


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("_pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


_user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.SetEvent.argtypes = [wintypes.HANDLE]
_kernel32.SetEvent.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


_user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GUITHREADINFO)]
_user32.GetGUIThreadInfo.restype = wintypes.BOOL


def _fast_focused_hwnd_class() -> str:
    """Sub-0.05ms pure Win32 user32 lookup of focused control window class (zero COM stall)."""
    fg = _user32.GetForegroundWindow()
    if not fg:
        return ""
    tid = _user32.GetWindowThreadProcessId(fg, None)
    if not tid:
        return ""
    gti = _GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
    if not _user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return ""
    fh = gti.hwndFocus or fg
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(fh, buf, 128)
    return buf.value or ""


class _InterruptibleUIAExecutor:
    """Bounded MTA pool. Each event is closed by the last owner of its job."""

    def __init__(self, pool_size: int = 2) -> None:
        self._lock = threading.Lock()
        self._pool_size = max(1, pool_size)
        self._slots: list[dict[str, Any]] = []
        self._closed = False
        self._drained = threading.Event()
        self._drained.set()

    def _create_slot(self) -> dict[str, Any]:
        slot = {"q": queue.Queue(), "busy": False, "failed": False,
                "ready": threading.Event()}

        def _loop() -> None:
            try:
                import comtypes
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
                try:
                    import uiautomation as auto
                    slot["ready"].set()
                    while True:
                        job = slot["q"].get()
                        if job is None:
                            break
                        fn, ev, box = job
                        try:
                            if not box["cancelled"].is_set():
                                box["result"] = fn(auto)
                        except Exception as exc:
                            box["error"] = exc
                            slot["failed"] = is_transient_com_error(exc)
                        finally:
                            self._complete(slot, ev, box)
                            del job, box, fn
                        if slot["failed"]:
                            break
                finally:
                    comtypes.CoUninitialize()
            except Exception as exc:
                slot["failure"] = repr(exc)
                slot["failed"] = True
            finally:
                slot["ready"].set()
                with self._lock:
                    if slot in self._slots:
                        self._slots.remove(slot)
                    pending = slot["busy"]
                if pending:
                    fn, ev, box = slot["q"].get()
                    box["error"] = RuntimeError(slot.get("failure", "UIA worker exited"))
                    self._complete(slot, ev, box)

        thread = threading.Thread(target=_loop, name="SwiftDeskUIAWorker", daemon=True)
        slot["thread"] = thread
        self._slots.append(slot)
        thread.start()
        return slot

    def _complete(self, slot, ev, box):
        with self._lock:
            slot["busy"] = False
            if box["cancelled"].is_set():
                _kernel32.CloseHandle(ev)
            else:
                box["done"] = True
                _kernel32.SetEvent(ev)
            if not any(s["busy"] for s in self._slots):
                self._drained.set()

    def warmup(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("UIA pool closed")
            while len(self._slots) < self._pool_size:
                self._create_slot()
            slots = list(self._slots)
        for slot in slots:
            if not slot["ready"].wait(3) or slot["failed"]:
                raise RuntimeError(slot.get("failure", "UIA worker failed to start"))

    def drain(self, timeout_s: float = 0.0) -> bool:
        return self._drained.wait(timeout_s)

    def close(self, timeout_s: float = 1.0) -> bool:
        with self._lock:
            self._closed = True
            slots = list(self._slots)
            for slot in slots:
                slot["q"].put(None)
        deadline = time.monotonic() + timeout_s
        for slot in slots:
            slot["thread"].join(max(0, deadline - time.monotonic()))
        return not any(slot["thread"].is_alive() for slot in slots)

    def _run_once(self, fn: Any, timeout_ms: int = 2500) -> tuple[str, Any]:
        if is_kill_switch_active():
            record_worker_ack()
            return ("aborted", None)
        with self._lock:
            if self._closed:
                return ("error", RuntimeError("UIA pool closed"))
            slot = next((s for s in self._slots if not s["busy"] and not s["failed"]), None)
            if slot is None:
                if len(self._slots) >= self._pool_size:
                    return ("error", RuntimeError("UIA pool busy"))
                slot = self._create_slot()
            ev = _kernel32.CreateEventW(None, True, False, None)
            if not ev:
                return ("error", ctypes.WinError(ctypes.get_last_error()))
            box = {"cancelled": threading.Event(), "done": False}
            self._drained.clear()
            slot["busy"] = True
            slot["q"].put((fn, ev, box))
        outcome = wait_for_handle_or_kill_switch(ev, timeout_ms=timeout_ms)
        with self._lock:
            if box["done"]:
                _kernel32.CloseHandle(ev)
            else:
                box["cancelled"].set()
        if outcome != "handle":
            return ("aborted" if outcome == "kill" else "timeout", None)
        if "error" in box:
            return ("error", box["error"])
        return ("ok", box.get("result"))

    def run(self, fn: Any, timeout_ms: int = 2500, com_retries: int = 2) -> tuple[str, Any]:
        deadline = time.monotonic() + timeout_ms / 1000
        for attempt in range(com_retries + 1):
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                return ("timeout", None)
            status, value = self._run_once(fn, remaining)
            if status != "error" or not is_transient_com_error(value) or attempt == com_retries:
                return status, value
            _increment_com_recovery()
            if wait_kill_switch_ms(min(80, remaining)):
                return ("aborted", None)
        return ("error", RuntimeError("invalid retry count"))


_UIA_EXEC = _InterruptibleUIAExecutor()

def _resolve_browser_exe(candidates: list[str], fallback: str) -> str:
    for p in candidates:
        if os.path.exists(p):
            return p
    return fallback


_EDGE_EXE = _resolve_browser_exe(
    [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "msedge.exe",
)
_CHROME_EXE = _resolve_browser_exe(
    [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ],
    "chrome.exe",
)

APP_ALIASES: dict[str, tuple[str, list[str], list[str]]] = {
    "calculator": ("calc.exe", ["calculatorapp.exe", "applicationframehost.exe"], ["计算器", "calculator"]),
    "计算器": ("calc.exe", ["calculatorapp.exe", "applicationframehost.exe"], ["计算器", "calculator"]),
    "calc": ("calc.exe", ["calculatorapp.exe", "applicationframehost.exe"], ["计算器", "calculator"]),
    "notepad.exe": ("notepad.exe", ["notepad.exe"], []),
    "notepad": ("notepad.exe", ["notepad.exe"], []),
    "记事本": ("notepad.exe", ["notepad.exe"], []),
    "explorer": ("explorer.exe", ["explorer.exe"], []),
    "资源管理器": ("explorer.exe", ["explorer.exe"], []),
    "文件资源管理器": ("explorer.exe", ["explorer.exe"], []),
    "edge": (_EDGE_EXE, ["msedge.exe"], []),
    "msedge": (_EDGE_EXE, ["msedge.exe"], []),
    "msedge.exe": (_EDGE_EXE, ["msedge.exe"], []),
    "浏览器": (_EDGE_EXE, ["msedge.exe"], []),
    "browser": (_EDGE_EXE, ["msedge.exe"], []),
    "chrome": (_CHROME_EXE, ["chrome.exe"], []),
    "chrome.exe": (_CHROME_EXE, ["chrome.exe"], []),
    "settings": ("ms-settings:easeofaccess-cursor", ["systemsettings.exe", "applicationframehost.exe"], ["设置", "settings"]),
    "设置": ("ms-settings:easeofaccess-cursor", ["systemsettings.exe", "applicationframehost.exe"], ["设置", "settings"]),
}

_ocr_client = WinRtOcrClient()


def _send_vk_chord(vks: list[int], expected_hwnd: int | None = None) -> bool:
    if is_kill_switch_active():
        record_worker_ack()
        return False
    guard = check_desktop_input_safe(expected_hwnd=expected_hwnd, require_foreground=True)
    if not guard.allowed:
        return False
    events = []
    for vk in vks:
        events.append((vk, 0, 0))
    for vk in reversed(vks):
        events.append((vk, 0, KEYEVENTF_KEYUP))
    arr = (INPUT * len(events))()
    for i, (vk, scan, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(
            wVk=vk,
            wScan=scan,
            dwFlags=flags,
            time=0,
            dwExtraInfo=SWIFTDESK_BUSINESS_INPUT_TAG,
        )
    ok, _ = try_emit_business_sendinput(_user32, ctypes.byref(arr), len(events), ctypes.sizeof(INPUT))
    return ok


def _send_unicode_text(text: str, expected_hwnd: int | None = None, expected_focus: int | None = None) -> tuple[int, bool]:
    """Tier 3: SendInput KEYEVENTF_UNICODE (completely bypasses Chinese IME).

    Uses small atomic 1-char batches guarded by `try_emit_business_sendinput`,
    desktop lock/focus guard, and interruptible `wait_kill_switch_ms` so kill-switch
    aborts in < 1ms with zero post-signal input.
    Returns `(chars_sent, aborted)`.
    """
    set_active_stage("unicode_send")
    sent = 0
    norm = text.replace("\r\n", "\n")

    if not check_desktop_input_safe(expected_hwnd=expected_hwnd, require_foreground=True, include_title=False).allowed:
        return (0, True)

    block_started = time.perf_counter()
    for ch in norm:
        if is_kill_switch_active():
            record_worker_ack()
            return (sent, True)
        if expected_focus and _focus_handle() != expected_focus:
            return (sent, True)
        if not check_desktop_input_safe(expected_hwnd=expected_hwnd, require_foreground=True, include_title=False).allowed:
            return (sent, True)
        batch: list[tuple[int, int, int]] = []
        if ch == "\n":
            batch.append((VK_RETURN, 0, 0))
            batch.append((VK_RETURN, 0, KEYEVENTF_KEYUP))
        else:
            raw_u16 = ch.encode("utf-16-le")
            for idx in range(0, len(raw_u16), 2):
                code_unit = int.from_bytes(raw_u16[idx:idx + 2], "little")
                batch.append((0, code_unit, KEYEVENTF_UNICODE))
                batch.append((0, code_unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        arr = (INPUT * len(batch))()
        for i, (vk, scan, flags) in enumerate(batch):
            arr[i].type = INPUT_KEYBOARD
            arr[i].u.ki = KEYBDINPUT(
                wVk=vk,
                wScan=scan,
                dwFlags=flags,
                time=0,
                dwExtraInfo=SWIFTDESK_BUSINESS_INPUT_TAG,
            )
        ok, _ = try_emit_business_sendinput(_user32, ctypes.byref(arr), len(batch), ctypes.sizeof(INPUT))
        if not ok:
            return (sent, True)
        sent += 1
        if sent % 8 == 0:
            # Include focus, lock and dispatch work in the pacing interval.
            # A zero-time event wait still samples the emergency signal at this boundary.
            remaining = max(0.0, 2.0 - (time.perf_counter() - block_started) * 1000)
            if wait_kill_switch_ms(remaining):
                record_worker_ack()
                return (sent, True)
            block_started = time.perf_counter()
    return (sent, False)


def list_visible_windows(*, classes: set[str] | None = None) -> list[dict[str, Any]]:
    """Enumerate visible top-level windows with process name, class, title, physical rect."""
    windows: list[dict[str, Any]] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, cls_buf, 256)
        cls_name = cls_buf.value
        if classes is not None and cls_name.casefold() not in classes:
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        try:
            proc_name = psutil.Process(pid.value).name()
        except Exception:
            pass

        rect = get_window_physical_rect(hwnd)
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        if w <= 10 or h <= 10:
            return True

        windows.append({
            "hwnd": int(hwnd),
            "pid": int(pid.value),
            "process_name": proc_name,
            "class_name": cls_name,
            "title": title,
            "rect_physical": [rect[0], rect[1], rect[2], rect[3]],
            "is_minimized": bool(_user32.IsIconic(hwnd)),
            "is_foreground": int(_user32.GetForegroundWindow() or 0) == int(hwnd),
        })
        return True

    _user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return windows


def _match_windows(target: str) -> list[dict[str, Any]]:
    t_low = target.strip().lower()
    if not t_low:
        return []
    alias_entry = APP_ALIASES.get(t_low)
    alias_procs = alias_entry[1] if alias_entry else []
    alias_titles = alias_entry[2] if alias_entry else []
    # Avoid fetching titles of unrelated apps (including Tk on the main UI thread).
    classes = None
    if alias_entry and alias_entry[0] == "calc.exe":
        classes = {"applicationframewindow", "windows.ui.core.corewindow"}
    elif alias_entry and alias_entry[0] == "notepad.exe":
        classes = {"notepad"}
    elif alias_entry and alias_entry[0] == "explorer.exe":
        classes = {"cabinetwclass"}
    wins = list_visible_windows(classes=classes) if classes else list_visible_windows()
    matched = []
    for w in wins:
        if str(w["hwnd"]) == t_low:
            matched.append(w)
            continue
        pname = w["process_name"].lower()
        title = w["title"].lower()
        cls = w["class_name"].lower()
        if not alias_entry and (t_low == title or t_low == pname or t_low == cls):
            matched.append(w)
        elif alias_procs and pname in alias_procs:
            if alias_titles:
                if any(k in title for k in alias_titles):
                    matched.append(w)
            else:
                matched.append(w)
        elif t_low.startswith("ms-settings:") and pname in ("systemsettings.exe", "applicationframehost.exe") and any(k in title for k in ("设置", "settings")):
            matched.append(w)
    return matched


def focus_hwnd(hwnd: int) -> bool:
    """Reliably restore and bring a window to foreground on Windows 11 (blocked on lockscreen)."""
    if is_kill_switch_active():
        record_worker_ack()
        return False
    if probe_desktop_state(include_ram=False, include_title=False).get("locked"):
        return False
    if not _user32.IsWindow(hwnd):
        return False
    # Fast-path: already visible & foreground -> zero Win32 round-trip delay
    if int(_user32.GetForegroundWindow() or 0) == int(hwnd) and not _user32.IsIconic(hwnd):
        return True
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        _user32.ShowWindow(hwnd, SW_SHOW)

    fg = _user32.GetForegroundWindow()
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = _user32.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid:
            attached_tgt = bool(_user32.AttachThreadInput(cur_tid, tgt_tid, True))
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached_tgt:
            _user32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(cur_tid, fg_tid, False)

    # A successful activation can arrive just after detaching the input queues.
    # Observe the original request only. Never steal focus back from a third window.
    deadline = time.monotonic() + 0.15
    while not is_kill_switch_active():
        current = int(_user32.GetForegroundWindow() or 0)
        if current == int(hwnd):
            return not is_kill_switch_active()
        if (current not in (0, int(fg or 0)) or time.monotonic() >= deadline
                or wait_kill_switch_ms(5)):
            break
    return False


def _focused_document(auto, hwnd: int, limit: int):
    """Return an immutable identity and snapshot. COM objects stay on their MTA."""
    ctrl = auto.GetFocusedControl()
    if not ctrl or ctrl.IsPassword or ctrl.GetTopLevelControl().NativeWindowHandle != hwnd:
        return None
    rid = tuple(ctrl.GetRuntimeId())
    if not rid or ctrl.ControlTypeName not in ("EditControl", "DocumentControl"):
        return None
    tp = ctrl.GetPattern(auto.PatternId.TextPattern)
    if tp:
        text = tp.DocumentRange.GetText(limit)
    else:
        vp = ctrl.GetPattern(auto.PatternId.ValuePattern)
        if not vp or vp.IsReadOnly:
            return None
        text = vp.Value
    if not isinstance(text, str) or len(text) >= limit:
        return None
    return rid, text, ctrl.ClassName or ""


def _focus_handle() -> int:
    info = _GUITHREADINFO()
    info.cbSize = ctypes.sizeof(info)
    return int(info.hwndFocus or 0) if _user32.GetGUIThreadInfo(0, ctypes.byref(info)) else 0


def tool_input_chinese_text(
    text: str,
    strategy: str = "auto",
    hwnd: int | None = None,
    clear_existing: bool = False,
    verify: bool = True,
    expected_control: tuple | None = None,
) -> dict[str, Any]:
    """Submit once, compare the exact document, never overwrite a nonempty editor.

    The legacy clipboard strategy now uses Unicode. This preserves all formats and
    avoids restoring over a concurrent copy. Verification is mandatory for MCP.
    """
    started = time.perf_counter()
    method = "none"
    attempts = 0

    def result(code: str, verified=False, readback=None, **fields):
        set_active_stage("idle")
        return dict(ok=code == "OK", code=code, verified=verified, strategy_used=method,
                    attempts=attempts, readback_len=len(readback) if readback is not None else None,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2), **fields)

    if is_kill_switch_active():
        record_worker_ack()
        return result("ABORTED_BY_KILL_SWITCH")
    guard = check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True)
    if not guard.allowed:
        return result(guard.code, error=guard.reason)
    if os.environ.get("SWIFTDESK_MANAGED") == "1":
        if str(guard.probe.get("fg_proc", "")).casefold() != "notepad.exe":
            return result("TARGET_BLOCKED")
        clear_existing = True
    if str(guard.probe.get("fg_proc", "")).casefold() in ("qq.exe", "weixin.exe", "wechat.exe"):
        return result("TARGET_BLOCKED")
    hwnd = int(hwnd or guard.probe["fg_hwnd_int"])
    if not text or len(text) > 16000 or "\x00" in text or strategy not in ("auto", "uia", "unicode", "clipboard"):
        return result("INVALID_TEXT_OR_STRATEGY")
    if not _UIA_EXEC.drain():
        return result("UIA_PREVIOUS_CALL_PENDING")
    limit = 32768
    native_focus = _focus_handle()
    snapshot = lambda auto: _focused_document(auto, hwnd, limit)
    st, before = _UIA_EXEC.run(snapshot, timeout_ms=1500)
    if st != "ok" or not before or not native_focus:
        return result("UNCONFIRMED_EDITOR")
    identity, previous, cls = before
    if expected_control is not None and identity != expected_control:
        return result("UNCERTAIN_FOCUS_BLOCKED")
    if matches_document(previous, ""):
        previous = ""
    if previous and clear_existing:
        return result("NONEMPTY_EDITOR_PROTECTED")
    if previous and strategy == "uia":
        return result("APPEND_REQUIRES_UNICODE")
    if len(previous) + len(text) >= limit - 2:
        return result("DOCUMENT_TOO_LONG")
    if previous:
        # Appending at a selection or in the middle could overwrite existing text.
        def at_end(auto):
            c = auto.GetFocusedControl()
            if not c or tuple(c.GetRuntimeId()) != identity:
                return False
            tp = c.GetPattern(auto.PatternId.TextPattern)
            selection = tp.GetSelection() if tp else []
            return (len(selection) == 1 and selection[0].GetText(-1) == "" and
                    selection[0].CompareEndpoints(1, tp.DocumentRange, 1) == 0)
        if _UIA_EXEC.run(at_end, timeout_ms=500) != ("ok", True):
            return result("APPEND_POSITION_UNKNOWN")
    def valid():
        return (not is_kill_switch_active() and native_focus == _focus_handle() and
                check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed)
    if not valid():
        return result("UNCERTAIN_FOCUS_BLOCKED")
    if not previous and strategy in ("auto", "uia") and "\n" not in text:
        abandoned = threading.Event()

        def set_once(auto):
            c = auto.GetFocusedControl()
            if not c or tuple(c.GetRuntimeId()) != identity:
                return "changed"
            vp = c.GetPattern(auto.PatternId.ValuePattern)
            if not vp or vp.IsReadOnly:
                return "unsupported"
            if vp.Value or not valid() or abandoned.is_set() or not check_before_business_uia_mutation():
                return "changed"
            now = time.perf_counter_ns()
            vp.SetValue(text, waitTime=0)
            record_business_uia_mutation(now)
            return "submitted"

        method = "uia_value_pattern"
        attempts = 1
        st, action = _UIA_EXEC.run(set_once, timeout_ms=1500, com_retries=0)
        if st != "ok":
            abandoned.set()
            return result("EFFECT_UNKNOWN", uncertain=True)
        if action == "unsupported" and strategy == "auto":
            attempts = 0
        elif action != "submitted":
            return result("UNCONFIRMED_EDITOR")
    if attempts == 0:
        st, again = _UIA_EXEC.run(snapshot, timeout_ms=500)
        if st != "ok" or not again or again[0] != identity or not matches_document(again[1], previous) or not valid():
            return result("EDITOR_CHANGED")
        method = "sendinput_unicode"
        attempts = 1
        sent, aborted = _send_unicode_text(text, expected_hwnd=hwnd, expected_focus=native_focus)
        if aborted:
            if is_kill_switch_active():
                record_worker_ack()
            return result("ABORTED_BY_KILL_SWITCH" if is_kill_switch_active() else "EFFECT_UNKNOWN",
                          uncertain=True, chars=sent)
    expected = previous + text
    deadline = time.monotonic() + 1.5
    while valid() and time.monotonic() < deadline:
        st, after = _UIA_EXEC.run(snapshot, timeout_ms=500)
        if st != "ok" or not after or after[0] != identity:
            break
        if matches_document(after[1], expected) and valid():
            return result("OK", True, after[1], chars=len(text), focused_class=cls)
        if wait_kill_switch_ms(12):
            break
    return result("EFFECT_UNKNOWN", uncertain=True)


_owned_windows: dict[int, psutil.Process] = {}


def _owned(w: dict) -> bool:
    owner = _owned_windows.get(w["hwnd"])
    return bool(owner and owner.pid == w["pid"] and owner.is_running())


def reclaim_light_edge_processes(baseline_hwnds: set[int] | None = None) -> dict[str, int]:
    """Close only a proven Edge HWND and PID started by this client."""
    closed = 0
    for w in list_visible_windows():
        if w["process_name"].casefold() != "msedge.exe" or w["hwnd"] in (baseline_hwnds or set()):
            continue
        if _owned(w) and not is_kill_switch_active():
            closed += bool(_user32.PostMessageW(w["hwnd"], WM_CLOSE, 0, 0))
            _owned_windows.pop(w["hwnd"], None)
    return {"closed_windows": closed, "reclaimed_light_edge_procs": 0}


def _build_light_edge_args(raw_args: str) -> list[str]:
    urls = [t for t in raw_args.strip().split() if t != "--new-window"]
    if len(urls) > 1 or any(urlsplit(u).scheme not in ("http", "https") or not urlsplit(u).hostname for u in urls):
        raise ValueError("仅支持单个网页地址和独立的 Edge 测试配置")
    if _EDGE_LIGHT_PROFILE_DIR.resolve() != _EDGE_LIGHT_PROFILE_DIR.absolute():
        raise ValueError("浏览器缓存目录重定向")
    _EDGE_LIGHT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return [f"--user-data-dir={_EDGE_LIGHT_PROFILE_DIR}", *_EDGE_LIGHT_FLAGS, "--new-window", *urls]


def _launch_spec(target: str, args: str):
    alias = target.casefold().strip()
    if alias in ("settings", "设置", "ms-settings:easeofaccess-cursor"):
        uri = APP_ALIASES["settings"][0]
        if args.strip().casefold() not in ("", uri):
            raise ValueError("仅支持文本光标设置页")
        return uri, []
    if alias not in APP_ALIASES or alias in ("chrome", "chrome.exe"):
        raise ValueError("应用不在已配置的启动列表中")
    exe = APP_ALIASES[alias][0]
    if exe == _EDGE_EXE:
        return exe, _build_light_edge_args(args)
    if not args:
        return exe, []
    if exe == "notepad.exe":
        return exe, [str(sandbox_text(args))]
    if exe == "explorer.exe":
        folder = Path(args)
        if folder.is_absolute() and folder.resolve().is_relative_to(SANDBOX_DIR) and folder.is_dir():
            return exe, [str(folder.resolve())]
    raise ValueError("未确认的应用参数")


def tool_app_control(
    action: str,
    target: str = "",
    args: str = "",
    timeout_ms: int = 5000,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if is_kill_switch_active():
        return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH", "elapsed_ms": 0.0}

    act = action.strip().lower()
    if os.environ.get("SWIFTDESK_MANAGED") == "1" and act != "list_windows":
        if (target.strip().casefold() not in APP_ALIASES and
                target.strip().casefold() != "ms-settings:easeofaccess-cursor"):
            return {"ok": False, "code": "TARGET_BLOCKED"}
    if act == "list_windows":
        wins = list_visible_windows()
        return {
            "ok": True,
            "action": act,
            "count": len(wins),
            "windows": wins,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # Block mutating window/app operations when Windows lockscreen / secure desktop is active
    guard = check_desktop_input_safe(require_foreground=False)
    if not guard.allowed:
        return {
            "ok": False,
            "code": guard.code,
            "action": act,
            "target": target,
            "error": guard.reason,
            "desktop_probe": guard.probe,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if act == "launch":
        try:
            exe_cmd, extra_args = _launch_spec(target, args)
        except ValueError as exc:
            return {"ok": False, "code": "UNSUPPORTED_TARGET", "error": str(exc)}
        before = {w["hwnd"] for w in _match_windows(target)}
        proc = None
        if is_kill_switch_active() or available_mb() < MIN_AVAILABLE_MB:
            return {"ok": False, "code": "STOPPED"}
        if exe_cmd.startswith("ms-settings:"):
            os.startfile(exe_cmd)
        else:
            proc = subprocess.Popen([exe_cmd] + extra_args, creationflags=subprocess.DETACHED_PROCESS,
                                    env=get_isolated_env())
        # Event-driven 15ms polling until window becomes visible & ready
        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        found = None
        new_process = False
        while time.perf_counter() < deadline:
            if is_kill_switch_active():
                return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH", "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)}
            matches = _match_windows(target)
            if exe_cmd == _EDGE_EXE:
                matches = [w for w in matches if proc and w["pid"] == proc.pid]
            foreground = int(_user32.GetForegroundWindow() or 0)
            candidates = [w for w in matches if w["hwnd"] == foreground] or [
                w for w in matches if w["hwnd"] not in before] or matches
            if len(candidates) == 1 and focus_hwnd(candidates[0]["hwnd"]):
                found = candidates[0]
                if proc and found["pid"] == proc.pid and found["hwnd"] not in before:
                    try:
                        _owned_windows[found["hwnd"]] = psutil.Process(proc.pid)
                        new_process = True
                    except psutil.Error:
                        pass
                break
            if wait_kill_switch_ms(15):
                return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH", "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)}

        return {
            "ok": found is not None,
            "new_process": new_process,
            "action": act,
            "target": target,
            "window": found,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if act in ("focus", "switch", "restore", "minimize", "close", "wait_ready"):
        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        found = None
        while True:
            if is_kill_switch_active():
                return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH", "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)}
            matches = _match_windows(target)
            if len(matches) > 1:
                return {"ok": False, "code": "AMBIGUOUS_TARGET"}
            if matches:
                found = matches[0]
                break
            if act != "wait_ready" or time.perf_counter() >= deadline:
                break
            if wait_kill_switch_ms(15):
                return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH", "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)}

        if not found:
            return {
                "ok": False,
                "action": act,
                "target": target,
                "error": f"window_not_found: {target}",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        hwnd = found["hwnd"]
        if is_kill_switch_active() or found["process_name"].casefold() in ("qq.exe", "weixin.exe", "wechat.exe"):
            return {"ok": False, "code": "TARGET_BLOCKED"}
        if act in ("focus", "switch", "restore"):
            ok = focus_hwnd(hwnd)
        elif act == "minimize":
            _user32.ShowWindow(hwnd, SW_MINIMIZE)
            ok = True
        elif act == "close":
            if not _owned(found):
                return {"ok": False, "code": "WINDOW_NOT_OWNED"}
            ok = bool(_user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
            if ok:
                _owned_windows.pop(hwnd, None)
        else:  # wait_ready
            ok = True

        return {
            "ok": ok,
            "action": act,
            "window": found,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    return {
        "ok": False,
        "error": f"unsupported action: {action}",
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def tool_capture_region_fast(
    hwnd: int | None = None,
    rect: list[int] | None = None,
    ocr: bool = False,
    save_path: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if is_kill_switch_active():
        return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH", "elapsed_ms": 0.0}

    dm = get_primary_display_metrics()
    if rect and len(rect) == 4:
        x, y, w, h = [int(v) for v in rect]
    elif hwnd is not None:
        l, t, r, b = get_window_physical_rect(int(hwnd))
        x, y, w, h = l, t, max(1, r - l), max(1, b - t)
    else:
        x, y, w, h = 0, 0, dm.width_px, dm.height_px

    # Clamp to physical display bounds
    x = max(0, min(x, dm.width_px - 1))
    y = max(0, min(y, dm.height_px - 1))
    w = max(1, min(w, dm.width_px - x))
    h = max(1, min(h, dm.height_px - y))

    cap_dir = SANDBOX_DIR / "captures"
    cap_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(save_path) if save_path else (cap_dir / f"cap_{int(time.time() * 1000)}.png")
    if (not out_path.resolve().is_relative_to(SANDBOX_DIR) or out_path.resolve() != out_path or
            out_path.suffix.lower() != ".png" or out_path.exists() or ":" in out_path.name or
            not check_desktop_input_safe(require_foreground=False).allowed):
        return {"ok": False, "code": "CAPTURE_BLOCKED"}
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with mss.MSS() as sct:
        shot = sct.grab({"left": x, "top": y, "width": w, "height": h})
        img = Image.frombytes("RGB", shot.size, shot.rgb)
        if is_kill_switch_active():
            return {"ok": False, "code": "ABORTED_BY_KILL_SWITCH"}
        with out_path.open("xb") as fp:
            img.save(fp, format="PNG", compress_level=1)

    capture_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    result: dict[str, Any] = {
        "ok": True,
        "path": str(out_path),
        "region_physical": [x, y, w, h],
        "display": {
            "width_px": dm.width_px,
            "height_px": dm.height_px,
            "dpi": dm.dpi_x,
            "scale_percent": dm.scale_percent,
        },
        "capture_ms": capture_ms,
    }

    if ocr:
        ocr_res = _ocr_client.recognize(out_path, offset_x=x, offset_y=y)
        result["ocr"] = ocr_res

    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return result


MCP_TOOLS = [
    {
        "name": "input_chinese_text",
        "description": "Type once into a focused editor. Verify exact content, preserve clipboard and existing text. Stop on uncertainty.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "UTF-8 text (Chinese, punctuation, digits, newlines) to input."},
                "strategy": {"type": "string", "enum": ["auto", "uia", "clipboard", "unicode"], "default": "auto"},
                "hwnd": {"type": "integer", "description": "Expected foreground window HWND."},
                "clear_existing": {"type": "boolean", "default": False, "description": "Require an empty editor. Never deletes existing text."},
                "verify": {"type": "boolean", "default": True, "description": "Read back focused control text via UIA to verify."},
            },
            "required": ["text"],
        },
    },
    {
        "name": "app_control",
        "description": "Millisecond Win32 window/app control: launch, focus, switch, wait_ready, minimize, restore, close, or list_windows without blind sleep.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list_windows", "launch", "focus", "switch", "wait_ready", "minimize", "restore", "close"]},
                "target": {"type": "string", "description": "Launch alias 计算器/记事本/资源管理器/Edge. For text cursor Settings launch target=ms-settings:easeofaccess-cursor without args. For selection use exact HWND, process or title."},
                "args": {"type": "string", "description": "Optional argument for launch (e.g. folder path for explorer or URL for browser)."},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
            "required": ["action"],
        },
    },
    {
        "name": "capture_region_fast",
        "description": "Per-Monitor DPI Aware v2 fast physical-pixel region/window capture with optional native Windows WinRT OCR (zh-Hans-CN + en-US) returning text and screen bounding boxes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "Optional target window HWND."},
                "rect": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4, "description": "Optional [x, y, width, height] in physical screen pixels."},
                "ocr": {"type": "boolean", "default": False, "description": "Run native Windows WinRT OCR on captured region."},
                "save_path": {"type": "string", "description": "Optional PNG save path."},
            },
        },
    },
]


def _send_rpc(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue

            req_id = req.get("id")
            method = req.get("method")

            if method == "initialize":
                _send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "swiftdesk-core", "version": "0.2.0-rc.1"},
                    },
                })
            elif method == "notifications/initialized":
                continue
            elif method == "tools/list":
                _send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": MCP_TOOLS},
                })
            elif method == "tools/call":
                params = req.get("params") or {}
                tname = params.get("name")
                targs = params.get("arguments") or {}
                try:
                    if not admit() or available_mb() < MIN_AVAILABLE_MB or is_kill_switch_active():
                        out = {"ok": False, "code": "STOPPED"}
                    elif classify_high_risk(json.dumps(targs, ensure_ascii=False)).is_high_risk:
                        out = {"ok": False, "code": "REQUIRES_LOCAL_REVIEW"}
                    elif os.environ.get("SWIFTDESK_TEST_SCOPE") == "office" and (
                        tname == "capture_region_fast" or (tname == "app_control" and (
                            targs.get("action") == "list_windows" or
                            str(targs.get("target", "")).casefold() not in {
                                "计算器", "calculator", "calc", "记事本", "notepad", "设置", "settings",
                                "ms-settings:easeofaccess-cursor"} or targs.get("args")))):
                        out = {"ok": False, "code": "OUTSIDE_TEST_SCOPE"}
                    elif tname == "input_chinese_text":
                        out = (tool_input_chinese_text(**targs) if admit("text") else
                               {"ok": False, "code": "ALREADY_ATTEMPTED"})
                    elif tname == "app_control":
                        out = tool_app_control(**targs)
                    elif tname == "capture_region_fast":
                        out = tool_capture_region_fast(**targs)
                    else:
                        _send_rpc({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32601, "message": f"Unknown tool: {tname}"},
                        })
                        continue
                    _send_rpc({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                            "isError": not bool(out.get("ok", True)),
                        },
                    })
                except Exception as exc:
                    _send_rpc({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                            "isError": True,
                        },
                    })
            elif req_id is not None:
                _send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                })
    finally:
        _UIA_EXEC.close()
        _ocr_client.close()


if __name__ == "__main__":
    os.environ["SWIFTDESK_CORE_WORKER"] = "1"
    main()
