"""Runtime read-only Windows desktop safety guard (Lockscreen, Uncertain Focus & Keep-Awake).

Strict compliance guarantees:
- 100% read-only probes for lockscreen, secure desktop, foreground window, and power status.
- NEVER modifies Windows power plans, lockscreen policies, registry, Defender/UAC, or permissions.
- NEVER sends simulated input to lockscreen, logon UI, or UAC secure desktops.
- Process-scoped reversible `SetThreadExecutionState` always restored to `ES_CONTINUOUS`.
- Uses native Win32 APIs (`QueryFullProcessImageNameW`, `DwmGetWindowAttribute`, 64-bit aligned
  `WTSQuerySessionInformationW`) so a full uncached multi-probe executes in < 1 ms without
  psutil process_iter GIL stalls.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import struct
import threading
import time
from typing import Any, Callable, Iterator
import psutil

from src.safety.kill_switch import is_kill_switch_active, wait_kill_switch_ms

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

DWMWA_CLOAKED = 14
WTS_CURRENT_SESSION = 0xFFFFFFFF
WTS_SESSION_INFO_EX = 25
WTS_SESSIONSTATE_LOCK = 0
WTS_SESSIONSTATE_UNLOCK = 1

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GW_OWNER = 4
GA_ROOT = 2
GA_ROOTOWNER = 3

LOCK_PROCESS_NAMES = frozenset({
    "lockapp.exe",
    "logonui.exe",
    "credentialuibroker.exe",
    "consent.exe",
})

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
_wts = ctypes.WinDLL("wtsapi32", use_last_error=True)

_k32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
_k32.SetThreadExecutionState.restype = wintypes.DWORD
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL
_k32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
_k32.QueryFullProcessImageNameW.restype = wintypes.BOOL

_u32.GetForegroundWindow.argtypes = []
_u32.GetForegroundWindow.restype = wintypes.HWND
_u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_u32.GetWindow.restype = wintypes.HWND
_u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_u32.GetAncestor.restype = wintypes.HWND
_u32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
_u32.FindWindowExW.restype = wintypes.HWND
_u32.IsWindow.argtypes = [wintypes.HWND]
_u32.IsWindow.restype = wintypes.BOOL
_u32.IsWindowVisible.argtypes = [wintypes.HWND]
_u32.IsWindowVisible.restype = wintypes.BOOL
_u32.IsIconic.argtypes = [wintypes.HWND]
_u32.IsIconic.restype = wintypes.BOOL
_u32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_u32.OpenInputDesktop.restype = wintypes.HANDLE
_u32.CloseDesktop.argtypes = [wintypes.HANDLE]
_u32.CloseDesktop.restype = wintypes.BOOL
_u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_u32.GetWindowThreadProcessId.restype = wintypes.DWORD
_u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_u32.GetClassNameW.restype = ctypes.c_int
_u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_u32.GetWindowTextW.restype = ctypes.c_int
_dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
_dwm.DwmGetWindowAttribute.restype = ctypes.c_long
_wts.WTSQuerySessionInformationW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(wintypes.DWORD),
]
_wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
_wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
_wts.WTSFreeMemory.restype = None


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


@dataclass
class DesktopGuardDecision:
    allowed: bool
    code: str  # "OK" | "LOCKSCREEN_BLOCKED" | "UNCERTAIN_FOCUS_BLOCKED"
    reason: str
    probe: dict[str, Any] = field(default_factory=dict)


# Thread-safe optional test probe override (used ONLY by unit/simulation tests)
_probe_override_lock = threading.Lock()
_probe_override_fn: Callable[[], dict[str, Any]] | None = None

# Lightweight stats counter for blocked inputs
_guard_stats_lock = threading.Lock()
_guard_stats: dict[str, int] = {
    "lockscreen_blocks": 0,
    "uncertain_focus_blocks": 0,
}


def get_desktop_guard_stats() -> dict[str, int]:
    with _guard_stats_lock:
        return dict(_guard_stats)


def reset_desktop_guard_stats() -> None:
    with _guard_stats_lock:
        _guard_stats["lockscreen_blocks"] = 0
        _guard_stats["uncertain_focus_blocks"] = 0


@contextmanager
def override_desktop_probe_for_test(fn: Callable[[], dict[str, Any]]) -> Iterator[None]:
    """Context manager to inject deterministic read-only desktop state snapshots in tests."""
    global _probe_override_fn
    with _probe_override_lock:
        prev = _probe_override_fn
        _probe_override_fn = fn
    try:
        yield
    finally:
        with _probe_override_lock:
            _probe_override_fn = prev


def _query_proc_name_fast(pid: int) -> str:
    """Native Win32 process basename lookup (~0.015 ms, zero psutil overhead)."""
    if pid <= 0:
        return ""
    h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            path = buf.value
            idx = path.rfind("\\")
            return path[idx + 1:] if idx >= 0 else path
        return ""
    finally:
        _k32.CloseHandle(h)


def _get_window_cloaked(hwnd: int) -> int:
    cl = wintypes.DWORD(0)
    hr = _dwm.DwmGetWindowAttribute(wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(cl), ctypes.sizeof(cl))
    return int(cl.value) if hr == 0 else -1


def _hwnd_belongs_to_expected(fg_hwnd: int, expected_hwnd: int) -> bool:
    """Allow fg_hwnd if it equals expected_hwnd or is an owned child/dialog (e.g. Save As)."""
    if fg_hwnd == expected_hwnd:
        return True
    if not fg_hwnd or not expected_hwnd:
        return False
    try:
        if int(_u32.GetWindow(wintypes.HWND(fg_hwnd), GW_OWNER) or 0) == expected_hwnd:
            return True
        if int(_u32.GetAncestor(wintypes.HWND(fg_hwnd), GA_ROOTOWNER) or 0) == expected_hwnd:
            return True
        if int(_u32.GetAncestor(wintypes.HWND(fg_hwnd), GA_ROOT) or 0) == expected_hwnd:
            return True
    except Exception:
        pass
    return False


def session_is_unlocked(info: dict | None) -> bool:
    return bool(info and info.get("level") == 1 and info.get("session_state") == 0
                and info.get("session_flags") == WTS_SESSIONSTATE_UNLOCK)


_LOCK_CLASSES = ("Windows.UI.Core.CoreWindow", "ApplicationFrameWindow", "ScreenSaverClass")


def _lock_candidates(foreground: int):
    """Filter by class in User32. Never cache a safety decision across input events."""
    seen = set()
    for name in _LOCK_CLASSES:
        previous = None
        while True:
            ctypes.set_last_error(0)
            handle = _u32.FindWindowExW(None, previous, name, None)
            if not handle:
                if ctypes.get_last_error() or (previous and not _u32.IsWindow(previous)):
                    return None
                break
            if handle in seen or len(seen) >= 256:
                return None
            seen.add(handle)
            previous = handle
    if foreground:
        seen.add(foreground)
    return seen


def probe_desktop_state(include_ram: bool = True, *, include_title: bool = True) -> dict[str, Any]:
    """Execute read-only Windows multi-probe for lockscreen, foreground, WTS session, and power."""
    with _probe_override_lock:
        override = _probe_override_fn
    if override is not None:
        return dict(override())

    reasons: list[str] = []

    # 1. Power status (read-only)
    sps = _SYSTEM_POWER_STATUS()
    _k32.GetSystemPowerStatus(ctypes.byref(sps))
    ac_online = int(sps.ACLineStatus) == 1
    batt_pct = int(sps.BatteryLifePercent)

    # 2. OpenInputDesktop (fails on Winlogon/UAC secure desktop)
    hdesk = _u32.OpenInputDesktop(0, False, 0x0001)
    input_desktop_open = bool(hdesk)
    if hdesk:
        _u32.CloseDesktop(hdesk)
    if not input_desktop_open:
        reasons.append("OpenInputDesktop_failed_secure_desktop")

    # 3. Foreground window process/class/title
    fg = int(_u32.GetForegroundWindow() or 0)
    fg_pid = wintypes.DWORD(0)
    fg_proc = ""
    fg_class = ""
    fg_title = ""
    fg_cloaked = 0
    fg_visible = False
    if fg:
        _u32.GetWindowThreadProcessId(wintypes.HWND(fg), ctypes.byref(fg_pid))
        fg_proc = _query_proc_name_fast(int(fg_pid.value))
        cbuf = ctypes.create_unicode_buffer(128)
        _u32.GetClassNameW(wintypes.HWND(fg), cbuf, 128)
        fg_class = cbuf.value
        # Reading a same-process caption can synchronously wait on the UI thread.
        # Character dispatch validates HWND, focus, process and lock state without reading captions.
        if include_title:
            tbuf = ctypes.create_unicode_buffer(256)
            _u32.GetWindowTextW(wintypes.HWND(fg), tbuf, 256)
            fg_title = tbuf.value
        fg_cloaked = _get_window_cloaked(fg)
        fg_visible = bool(_u32.IsWindowVisible(wintypes.HWND(fg)))
    # Only treat foreground lock/credential UI as active lock when actually visible & NOT DWM-cloaked
    # (Win11 keeps suspended CredentialUIBroker/LockApp shells cloaked with DWMWA_CLOAKED=1/2).
    if fg_proc.lower() in LOCK_PROCESS_NAMES and fg_visible and fg_cloaked <= 0:
        reasons.append(f"foreground_is_{fg_proc}")

    # 4. Inspect the same top-level classes and foreground on every probe.
    lock_windows: list[dict[str, Any]] = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(h: int, _lp: int) -> bool:
        hi = int(h or 0)
        if not hi:
            return True
        vis = bool(_u32.IsWindowVisible(wintypes.HWND(hi)))
        if not vis and hi != fg:
            return True
        cb = ctypes.create_unicode_buffer(64)
        _u32.GetClassNameW(wintypes.HWND(hi), cb, 64)
        cls = cb.value
        # Fast filter: Win11 LockApp/LogonUI are CoreWindow/ApplicationFrameWindow/LogonUI/Credential
        if cls not in _LOCK_CLASSES and hi != fg:
            return True
        pid = wintypes.DWORD(0)
        _u32.GetWindowThreadProcessId(wintypes.HWND(hi), ctypes.byref(pid))
        pn = _query_proc_name_fast(int(pid.value)).lower()
        if pn in LOCK_PROCESS_NAMES:
            cloaked = _get_window_cloaked(hi)
            tb = ctypes.create_unicode_buffer(128)
            _u32.GetWindowTextW(wintypes.HWND(hi), tb, 128)
            info = {
                "hwnd": hex(hi),
                "proc": pn,
                "visible": vis,
                "cloaked": cloaked,
                "is_fg": hi == fg,
                "title": tb.value,
            }
            lock_windows.append(info)
            if vis and cloaked <= 0:
                reasons.append(f"lock_window_active:{pn}:{hex(hi)}:cloaked={cloaked}")
        return True

    candidates = _lock_candidates(fg)
    if candidates is None:
        # A changing Z-order or a failed lookup must never mean "no lock".
        if not _u32.EnumWindows(EnumProc(_cb), 0):
            reasons.append("lock_window_scan_unconfirmed")
    else:
        for handle in candidates:
            _cb(handle, 0)

    # 5. WTSQuerySessionInformationW(WTSSessionInfoEx) — 64-bit aligned WTSINFOEXW
    # Offset 0: DWORD Level, 4: pad, 8: ULONG SessionId, 12: DWORD SessionState, 16: LONG SessionFlags
    wts_info: dict[str, Any] | None = None
    buf = ctypes.c_void_p()
    blen = wintypes.DWORD(0)
    if _wts.WTSQuerySessionInformationW(
        None,
        wintypes.DWORD(WTS_CURRENT_SESSION),
        WTS_SESSION_INFO_EX,
        ctypes.byref(buf),
        ctypes.byref(blen),
    ):
        try:
            if buf.value and blen.value >= 20 and ctypes.sizeof(ctypes.c_void_p) == 8:
                raw = ctypes.string_at(buf.value, 20)
                lvl, _pad, sid, sstate, sflags = struct.unpack("<IIIil", raw)
                wts_info = {
                    "level": lvl,
                    "session_id": sid,
                    "session_state": sstate,
                    "session_flags": sflags,
                    "locked_flag": (lvl == 1 and sflags == WTS_SESSIONSTATE_LOCK),
                }
                if lvl == 1 and sflags == WTS_SESSIONSTATE_LOCK:
                    reasons.append("wts_session_state_locked")
        finally:
            _wts.WTSFreeMemory(buf)

    if not session_is_unlocked(wts_info):
        if "wts_session_state_locked" not in reasons:
            reasons.append("wts_session_state_unconfirmed")
    avail_ram_mb = round(psutil.virtual_memory().available / (1024 * 1024), 1) if include_ram else 0.0
    return {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "locked": len(reasons) > 0,
        "reasons": reasons,
        "ac_online": ac_online,
        "battery_pct": batt_pct,
        "input_desktop_open": input_desktop_open,
        "fg_hwnd_int": fg,
        "fg_hwnd": hex(fg) if fg else "0x0",
        "fg_proc": fg_proc,
        "fg_class": fg_class,
        "fg_title": fg_title[:80],
        "fg_cloaked": fg_cloaked,
        "fg_visible": fg_visible,
        "lock_windows": lock_windows,
        "wts": wts_info,
        "avail_ram_mb": avail_ram_mb,
    }


def check_desktop_input_safe(
    expected_hwnd: int | None = None,
    require_foreground: bool = False,
    allow_same_process: bool = False,
    *,
    include_title: bool = True,
) -> DesktopGuardDecision:
    """Gate executed before sending desktop inputs.

    - Always blocks if lockscreen / secure desktop is detected (never sends input to lock UI).
    - Blocks on uncertain focus when `require_foreground=True` and `fg_hwnd == 0` or foreground
      does not match `expected_hwnd` (or its owned dialogs/same-process popups when allowed).
    """
    st = probe_desktop_state(include_ram=False, include_title=include_title)
    if st.get("locked"):
        with _guard_stats_lock:
            _guard_stats["lockscreen_blocks"] += 1
        return DesktopGuardDecision(
            allowed=False,
            code="LOCKSCREEN_BLOCKED",
            reason=f"Desktop locked or secure desktop active: {st.get('reasons')}",
            probe=st,
        )

    fg_int = int(st.get("fg_hwnd_int") or 0)
    fg_proc = str(st.get("fg_proc") or "").lower()
    fg_cloaked = int(st.get("fg_cloaked") or 0)
    fg_visible = bool(st.get("fg_visible", True))
    if fg_proc in LOCK_PROCESS_NAMES and fg_visible and fg_cloaked <= 0:
        with _guard_stats_lock:
            _guard_stats["lockscreen_blocks"] += 1
        return DesktopGuardDecision(
            allowed=False,
            code="LOCKSCREEN_BLOCKED",
            reason=f"Foreground process is protected lock/logon UI: {fg_proc}",
            probe=st,
        )

    if require_foreground and st.get("fg_class") in ("#32770", "Credential Dialog Xaml Host", "TaskDialog"):
        with _guard_stats_lock:
            _guard_stats["uncertain_focus_blocks"] += 1
        return DesktopGuardDecision(
            allowed=False, code="MODAL_BLOCKED",
            reason="检测到系统对话框，已停止输入，请人工核实。", probe=st)

    if require_foreground and (not fg_int or not fg_visible or fg_cloaked != 0 or not fg_proc):
        with _guard_stats_lock:
            _guard_stats["uncertain_focus_blocks"] += 1
        return DesktopGuardDecision(
            allowed=False,
            code="UNCERTAIN_FOCUS_BLOCKED",
            reason="无法确认前台窗口，已停止输入。",
            probe=st,
        )

    if expected_hwnd is not None and int(expected_hwnd) > 0:
        exp = int(expected_hwnd)
        if fg_int == 0:
            with _guard_stats_lock:
                _guard_stats["uncertain_focus_blocks"] += 1
            return DesktopGuardDecision(
                allowed=False,
                code="UNCERTAIN_FOCUS_BLOCKED",
                reason=f"Foreground HWND is 0x0 while expecting {hex(exp)}; refusing desktop input.",
                probe=st,
            )
        if fg_int != exp and not (allow_same_process and _hwnd_belongs_to_expected(fg_int, exp)):
            same_pid_ok = False
            if allow_same_process and _u32.IsWindow(wintypes.HWND(exp)):
                exp_pid = wintypes.DWORD(0)
                fg_pid = wintypes.DWORD(0)
                _u32.GetWindowThreadProcessId(wintypes.HWND(exp), ctypes.byref(exp_pid))
                _u32.GetWindowThreadProcessId(wintypes.HWND(fg_int), ctypes.byref(fg_pid))
                if exp_pid.value and exp_pid.value == fg_pid.value:
                    same_pid_ok = True
            if not same_pid_ok:
                with _guard_stats_lock:
                    _guard_stats["uncertain_focus_blocks"] += 1
                return DesktopGuardDecision(
                    allowed=False,
                    code="UNCERTAIN_FOCUS_BLOCKED",
                    reason=(
                        f"Foreground mismatch: expected hwnd={hex(exp)} but actual foreground is "
                        f"hwnd={hex(fg_int)} ({st.get('fg_proc')}: {st.get('fg_title', '')[:40]})."
                    ),
                    probe=st,
                )

    return DesktopGuardDecision(allowed=True, code="OK", reason="desktop_unlocked_and_focus_safe", probe=st)


def wait_until_desktop_unlocked(
    timeout_s: float = 0.0,
    poll_interval_ms: int = 500,
    on_locked_tick: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Read-only suspend loop waiting for user to unlock desktop (never sends any input).

    If `timeout_s <= 0`, checks once and returns immediately without waiting.
    Returns `(unlocked, last_probe)`.
    """
    st = probe_desktop_state(include_ram=False)
    if not st.get("locked"):
        return (True, st)
    if timeout_s <= 0:
        return (False, st)

    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if on_locked_tick:
            try:
                on_locked_tick(st)
            except Exception:
                pass
        if is_kill_switch_active() or wait_kill_switch_ms(poll_interval_ms):
            return (False, st)
        st = probe_desktop_state(include_ram=False)
        if not st.get("locked"):
            return (True, st)
    return (False, st)


class ReversibleKeepAwake:
    """Process-scoped reversible `SetThreadExecutionState` context manager.

    Prevents idle sleep/display-off ONLY while the process holds the context;
    guarantees restoration to `ES_CONTINUOUS` on `__exit__` and `atexit`.
    """

    def __init__(self) -> None:
        self.record: dict[str, Any] = {
            "enabled_at": None,
            "enable_prev_state_hex": None,
            "restored_at": None,
            "restore_prev_state_hex": None,
            "active": False,
        }
        self._lock = threading.Lock()
        self._active = False

    def enable(self) -> bool:
        with self._lock:
            if self._active:
                return True
            prev = int(_k32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED))
            self.record["enabled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.record["enable_prev_state_hex"] = hex(prev)
            self._active = (prev != 0)
            self.record["active"] = self._active
            if self._active:
                atexit.register(self.restore)
            return self._active

    def restore(self) -> None:
        with self._lock:
            if not self._active:
                return
            prev = int(_k32.SetThreadExecutionState(ES_CONTINUOUS))
            self.record["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.record["restore_prev_state_hex"] = hex(prev)
            self._active = False
            self.record["active"] = False
            atexit.unregister(self.restore)

    def __enter__(self) -> "ReversibleKeepAwake":
        self.enable()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.restore()
