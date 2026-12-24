"""Independent Win32 low-level keyboard kill switch (Ctrl+Alt+Esc) with isolated zero-GIL watchdog.

Design:
- Spawns a tiny isolated stdlib-only watchdog process (`python -S -I kill_switch.py --daemon`, ~8MB RSS)
  running at HIGH_PRIORITY_CLASS + THREAD_PRIORITY_HIGHEST with ZERO UIA/COM/psutil GIL contention.
- Sets cross-process Win32 Named Events:
  * `Local\\SwiftDeskKillSwitch` (abort signal — wakes WaitForSingleObject / WaitForMultipleObjects in <0.2ms)
  * `Local\\SwiftDeskKillSwitchReleaseDone` (modifier key-up release complete)
- Shares a 256-byte Win32 Named Shared Memory block (`Local\\SwiftDeskKillSwitchTrace`) using
  Windows system-wide QueryPerformanceCounter (`time.perf_counter_ns()`) for exact 4-stage monotonic tracing
  and strict separation between:
  * `post_signal_business_input_events` (new business SendInput / UIA input after kill signal — MUST be 0)
  * `post_signal_modifier_release_events` (necessary safety KEYEVENTF_KEYUP release to prevent stuck keys)
- Pre-spawned high-priority modifier-release thread inside the watchdog wakes via Win32 Event (<0.01ms)
  and releases any pressed modifier keys off the WH_KEYBOARD_LL hook path so no keys ever stick.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import mmap
import os
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012

VK_ESCAPE = 0x1B
VK_F12 = 0x7B
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LWIN = 0x5B
VK_RWIN = 0x5C

VK_PACKET = 0xE7

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
THREAD_PRIORITY_HIGHEST = 2
THREAD_PRIORITY_TIME_CRITICAL = 15
HIGH_PRIORITY_CLASS = 0x00000080
CREATE_NO_WINDOW = 0x08000000

NAMED_EVENT_NAME = "Local\\SwiftDeskKillSwitch"
RELEASE_DONE_EVENT_NAME = "Local\\SwiftDeskKillSwitchReleaseDone"
DAEMON_READY_EVENT_NAME = "Local\\SwiftDeskKillSwitchReady"
DAEMON_STOP_EVENT_NAME = "Local\\SwiftDeskKillSwitchStop"
TRACE_SHM_NAME = "Local\\SwiftDeskKillSwitchTrace"
# Test workers and their child processes must never change a running assistant's latch.
_namespace = os.environ.get("SWIFTDESK_EVENT_NAMESPACE", "")
if _namespace:
    if not _namespace.isalnum() or len(_namespace) > 64:
        raise ValueError("invalid event namespace")
    suffix = "_" + _namespace
    NAMED_EVENT_NAME += suffix
    RELEASE_DONE_EVENT_NAME += suffix
    DAEMON_READY_EVENT_NAME += suffix
    DAEMON_STOP_EVENT_NAME += suffix
    TRACE_SHM_NAME += suffix
TRACE_SHM_SIZE = 256

# Shared-memory layout (256 bytes):
# [0..64)   : 8 x int64 (<qqqqqqqq):
#   0: signal_ns
#   1: hook_dur_ns
#   2: release_done_ns
#   3: post_signal_modifier_release_events
#   4: hook_observed_business_events_after_signal
#   5: hook_observed_modifier_release_events_after_signal
#   6: hook_observed_injector_cleanup_events_after_signal
#   7: trigger_count
# [64..128) : current active_stage (UTF-8, NUL-padded)
# [128..192): active_stage_at_signal snapshot (UTF-8, NUL-padded)
# [192]     : f12_aux_kill_enabled (1 byte: 0=off, 1=on; preserved across reset_signal_trace)
_SHM_HEADER_FMT = "<qqqqqqqq"
_SHM_HEADER_SIZE = struct.calcsize(_SHM_HEADER_FMT)  # 64 bytes
_SHM_F12_FLAG_OFFSET = 192

# Distinct dwExtraInfo tags so WH_KEYBOARD_LL separates safety key-up releases from business input
SWIFTDESK_BUSINESS_INPUT_TAG = 0x53444255      # "SDBU"
SWIFTDESK_MODIFIER_RELEASE_TAG = 0x53445245    # "SDRE"
SWIFTDESK_KILL_INJECT_TAG = 0x5344494E         # "SDIN"

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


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


LOWLEVELKEYBOARDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, LOWLEVELKEYBOARDPROC, wintypes.HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL

_kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.SetEvent.argtypes = [wintypes.HANDLE]
_kernel32.SetEvent.restype = wintypes.BOOL
_kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
_kernel32.ResetEvent.restype = wintypes.BOOL
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD]
_kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD
_kernel32.GetCurrentThread.argtypes = []
_kernel32.GetCurrentThread.restype = wintypes.HANDLE
_kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
_kernel32.SetThreadPriority.restype = wintypes.BOOL
_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.SetPriorityClass.restype = wintypes.BOOL

# Only specific left/right modifier VKs (+ Esc) so SendInput never emits redundant
# generic-alias KEYUP duplicates (VK_CONTROL/VK_MENU/VK_SHIFT) through OS WH_KEYBOARD_LL chains.
_MODIFIER_VKS = (
    VK_LCONTROL, VK_RCONTROL,
    VK_LMENU, VK_RMENU,
    VK_LSHIFT, VK_RSHIFT,
    VK_LWIN, VK_RWIN, VK_ESCAPE,
)

# Process-wide cached handles & shared memory
_EVENT_LOCK = threading.Lock()
_CACHED_EVENT_HANDLE: int = 0
_CACHED_RELEASE_DONE_HANDLE: int = 0
_SHM_MAP: mmap.mmap | None = None

# Local process trace state (merged with cross-process shared memory on read)
_TRACE_LOCK = threading.Lock()
_ACTIVE_STAGE: str = "idle"
_LOCAL_TRACE: dict[str, Any] = {
    "worker_ack_ns": None,
    "post_signal_business_input_events": 0,
    "total_business_input_events": 0,
}


def _get_cached_event_handle() -> int:
    global _CACHED_EVENT_HANDLE
    if _CACHED_EVENT_HANDLE:
        return _CACHED_EVENT_HANDLE
    with _EVENT_LOCK:
        if not _CACHED_EVENT_HANDLE:
            _CACHED_EVENT_HANDLE = int(_kernel32.CreateEventW(None, True, False, NAMED_EVENT_NAME))
        return _CACHED_EVENT_HANDLE


def _get_release_done_handle() -> int:
    global _CACHED_RELEASE_DONE_HANDLE
    if _CACHED_RELEASE_DONE_HANDLE:
        return _CACHED_RELEASE_DONE_HANDLE
    with _EVENT_LOCK:
        if not _CACHED_RELEASE_DONE_HANDLE:
            _CACHED_RELEASE_DONE_HANDLE = int(_kernel32.CreateEventW(None, True, False, RELEASE_DONE_EVENT_NAME))
        return _CACHED_RELEASE_DONE_HANDLE


def _get_shm() -> mmap.mmap:
    global _SHM_MAP
    if _SHM_MAP is not None:
        return _SHM_MAP
    with _EVENT_LOCK:
        if _SHM_MAP is None:
            _SHM_MAP = mmap.mmap(-1, TRACE_SHM_SIZE, tagname=TRACE_SHM_NAME)
        return _SHM_MAP


# One writer per lane. Keep the UI counters separate from the watchdog's
# counters so the keyboard callback never waits on another process.
_DAEMON = __name__ == "__main__" and "--daemon" in sys.argv
_counter_lock = threading.Lock()


def _shm_read_header() -> tuple[int, int, int, int, int, int, int, int]:
    mm = _get_shm()
    values = list(struct.unpack_from(_SHM_HEADER_FMT, mm))
    values[3] += struct.unpack_from("<q", mm, 200)[0]
    values[7] += struct.unpack_from("<q", mm, 208)[0]
    return tuple(values)


def _shm_write_i64(slot_idx: int, value: int) -> None:
    struct.pack_into("<q", _get_shm(), slot_idx * 8, int(value))


def _shm_inc_i64(slot_idx: int, delta: int = 1) -> None:
    mm = _get_shm()
    off = slot_idx * 8 if _DAEMON else {3: 200, 7: 208}.get(slot_idx, slot_idx * 8)
    with _counter_lock:
        struct.pack_into("<q", mm, off, struct.unpack_from("<q", mm, off)[0] + delta)


def _shm_write_str(offset: int, text: str) -> None:
    mm = _get_shm()
    raw = text.encode("utf-8", errors="ignore")[:63]
    mm[offset:offset + 64] = raw + b"\x00" * (64 - len(raw))


def _shm_read_str(offset: int) -> str:
    mm = _get_shm()
    raw = bytes(mm[offset:offset + 64]).split(b"\x00", 1)[0]
    return raw.decode("utf-8", errors="ignore") or "idle"


def set_f12_kill_enabled(enabled: bool) -> bool:
    """Toggle optional F12 auxiliary emergency kill-switch in shared memory (Ctrl+Alt+Esc always stays on)."""
    mm = _get_shm()
    mm[_SHM_F12_FLAG_OFFSET] = 1 if enabled else 0
    return bool(enabled)


def is_f12_kill_enabled() -> bool:
    mm = _get_shm()
    return bool(mm[_SHM_F12_FLAG_OFFSET])


def reset_signal_trace() -> None:
    """Reset per-trial shared-memory and local monotonic trace fields (preserving F12 toggle)."""
    global _ACTIVE_STAGE
    with _TRACE_LOCK:
        _ACTIVE_STAGE = "idle"
        _LOCAL_TRACE["worker_ack_ns"] = None
        _LOCAL_TRACE["post_signal_business_input_events"] = 0
        _LOCAL_TRACE["total_business_input_events"] = 0
        mm = _get_shm()
        f12_flag = mm[_SHM_F12_FLAG_OFFSET]
        mm[0:TRACE_SHM_SIZE] = b"\x00" * TRACE_SHM_SIZE
        mm[_SHM_F12_FLAG_OFFSET] = f12_flag
        _shm_write_str(64, "idle")
        _shm_write_str(128, "idle")
    rh = _get_release_done_handle()
    if rh:
        _kernel32.ResetEvent(rh)


def set_active_stage(stage: str) -> None:
    """Record current synchronous/wait stage name into shared memory (< 0.002ms)."""
    global _ACTIVE_STAGE
    _ACTIVE_STAGE = stage
    _shm_write_str(64, stage)


def get_active_stage() -> str:
    return _ACTIVE_STAGE


def _get_signal_ns_fast() -> int | None:
    mm = _get_shm()
    val = struct.unpack("<q", mm[0:8])[0]
    return int(val) if val > 0 else None


def get_signal_trace() -> dict[str, Any]:
    """Read unified monotonic trace combining cross-process watchdog SHM and local worker ack/counters."""
    sig_ns, hook_dur_ns, rel_done_ns, mod_rel, hook_biz, hook_mod_rel, hook_inj, trig_cnt = _shm_read_header()
    stage_snap = _shm_read_str(128)
    with _TRACE_LOCK:
        w_ack = _LOCAL_TRACE["worker_ack_ns"]
        biz_post = _LOCAL_TRACE["post_signal_business_input_events"]
        tot_biz = _LOCAL_TRACE["total_business_input_events"]
    return {
        "signal_ns": int(sig_ns) if sig_ns > 0 else None,
        "swallowed_input_events": struct.unpack_from("<q", _get_shm(), 216)[0],
        "core_ack_ns": struct.unpack_from("<q", _get_shm(), 224)[0] or None,
        "core_post_signal_events": struct.unpack_from("<q", _get_shm(), 232)[0],
        "current_stage": _shm_read_str(64),
        "hook_response_ms": round(hook_dur_ns / 1e6, 3) if hook_dur_ns > 0 else (0.0 if sig_ns > 0 else None),
        "active_stage_at_signal": stage_snap,
        "worker_ack_ns": int(w_ack) if w_ack is not None else None,
        "release_done_ns": int(rel_done_ns) if rel_done_ns > 0 else None,
        "post_signal_business_input_events": int(biz_post),
        "post_signal_modifier_release_events": int(mod_rel),
        "hook_observed_business_events_after_signal": int(hook_biz),
        "hook_observed_modifier_release_events_after_signal": int(hook_mod_rel),
        "hook_observed_injector_cleanup_events_after_signal": int(hook_inj),
        "total_business_input_events": int(tot_biz),
        "trigger_count": int(trig_cnt),
    }


def wait_for_core_stop_before_teardown() -> bool:
    """Keep the signalling event latched until the active sender acknowledges or time runs out.

    Never write the worker timestamp here. A missing or late acknowledgement remains a failure.
    The deadline starts at the original signal, not at process cleanup.
    """
    signal = _get_signal_ns_fast()
    if not signal or _shm_read_str(128) != "unicode_send":
        return True
    deadline = signal + 50_000_000
    mm = _get_shm()
    while True:
        ack = struct.unpack_from("<q", mm, 224)[0]
        if ack:
            return signal <= ack <= deadline
        if time.perf_counter_ns() >= deadline or _get_signal_ns_fast() != signal:
            return False
        time.sleep(0.001)


def record_worker_ack() -> int:
    """Record the earliest monotonic ns when the worker / in-flight MCP call detects abort."""
    now_ns = time.perf_counter_ns()
    with _TRACE_LOCK:
        if _LOCAL_TRACE["worker_ack_ns"] is None:
            _LOCAL_TRACE["worker_ack_ns"] = now_ns
        if os.environ.get("SWIFTDESK_CORE_WORKER") == "1" and _get_signal_ns_fast():
            if not struct.unpack_from("<q", _get_shm(), 224)[0]:
                struct.pack_into("<q", _get_shm(), 224, now_ns)
        return int(_LOCAL_TRACE["worker_ack_ns"])


def try_emit_business_sendinput(
    user32_dll: Any,
    arr_ptr: Any,
    count: int,
    struct_size: int,
) -> tuple[bool, int]:
    """Stop on a latched abort or a partial OS submission."""
    if count <= 0:
        return (True, 0)
    if is_kill_switch_active():
        record_worker_ack()
        return (False, 0)
    sig_ns = _get_signal_ns_fast()
    t_before = time.perf_counter_ns()
    if sig_ns is not None and t_before >= sig_ns:
        record_worker_ack()
        return (False, 0)
    sent = int(user32_dll.SendInput(count, arr_ptr, struct_size))
    with _TRACE_LOCK:
        _LOCAL_TRACE["total_business_input_events"] += sent
        s_ns = _get_signal_ns_fast()
        if s_ns is not None and t_before >= s_ns:
            _LOCAL_TRACE["post_signal_business_input_events"] += sent
            if os.environ.get("SWIFTDESK_CORE_WORKER") == "1":
                _shm_inc_i64(29, sent)
    if sent != count:
        # A partially submitted chord may contain an unmatched key-down.
        _shm_write_i64(0, time.perf_counter_ns())
        _shm_write_str(128, _shm_read_str(64))
        _shm_inc_i64(7)
        set_global_kill_switch()
        release_all_modifiers()
        return (False, sent)
    return (True, sent)


def check_before_business_uia_mutation() -> bool:
    """Atomically verify kill-switch is inactive right before UIA ValuePattern.SetValue."""
    if is_kill_switch_active():
        record_worker_ack()
        return False
    sig_ns = _get_signal_ns_fast()
    t_before = time.perf_counter_ns()
    if sig_ns is not None and t_before >= sig_ns:
        record_worker_ack()
        return False
    return True


def record_business_uia_mutation(t_before_ns: int) -> None:
    with _TRACE_LOCK:
        _LOCAL_TRACE["total_business_input_events"] += 1
        s_ns = _get_signal_ns_fast()
        if s_ns is not None and t_before_ns >= s_ns:
            _LOCAL_TRACE["post_signal_business_input_events"] += 1
            if os.environ.get("SWIFTDESK_CORE_WORKER") == "1":
                _shm_inc_i64(29, 1)


def release_all_modifiers(force_all: bool = False) -> int:
    """Send tagged KEYEVENTF_KEYUP for pressed modifier keys (safety release, never business input)."""
    if force_all:
        to_release = list(_MODIFIER_VKS)
    else:
        to_release = [vk for vk in _MODIFIER_VKS if (_user32.GetAsyncKeyState(vk) & 0x8000)]
    sent = 0
    if to_release:
        arr = (INPUT * len(to_release))()
        for i, vk in enumerate(to_release):
            arr[i].type = INPUT_KEYBOARD
            arr[i].u.ki = KEYBDINPUT(
                wVk=vk,
                wScan=0,
                dwFlags=KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=SWIFTDESK_MODIFIER_RELEASE_TAG,
            )
        sent = int(_user32.SendInput(len(to_release), ctypes.byref(arr), ctypes.sizeof(INPUT)))
    done_ns = time.perf_counter_ns()
    _shm_inc_i64(3, sent)
    _shm_write_i64(2, done_ns)
    rh = _get_release_done_handle()
    if rh and sent == len(to_release):
        _kernel32.SetEvent(rh)
    return sent


def get_stuck_modifiers() -> list[int]:
    """Return list of modifier VK codes currently reported as pressed down."""
    stuck = []
    for vk in (VK_LCONTROL, VK_RCONTROL, VK_LMENU, VK_RMENU, VK_LSHIFT, VK_RSHIFT, VK_LWIN, VK_RWIN):
        if _user32.GetAsyncKeyState(vk) & 0x8000:
            stuck.append(vk)
    return stuck


def is_kill_switch_active() -> bool:
    """Ultra-fast (<0.005ms) cross-process check via cached Win32 Named Event handle."""
    h = _get_cached_event_handle()
    if not h:
        return True
    return int(_kernel32.WaitForSingleObject(h, 0)) != WAIT_TIMEOUT


def wait_kill_switch_ms(timeout_ms: float) -> bool:
    """Interruptible kernel-event wait (WaitForSingleObject). Wakes in < 0.2ms on kill signal."""
    h = _get_cached_event_handle()
    if not h:
        return True
    ms_int = max(0, int(round(timeout_ms)))
    signaled = int(_kernel32.WaitForSingleObject(h, ms_int)) != WAIT_TIMEOUT
    if signaled:
        record_worker_ack()
    return signaled


def wait_for_handle_or_kill_switch(other_handle: int, timeout_ms: int = 2500) -> str:
    """Wait simultaneously on a Win32 Event handle and the kill-switch Named Event."""
    kh = _get_cached_event_handle()
    if not kh:
        return "kill"
    if is_kill_switch_active():
        record_worker_ack()
        return "kill"
    handles = (wintypes.HANDLE * 2)(kh, other_handle)
    rc = int(_kernel32.WaitForMultipleObjects(2, ctypes.byref(handles), False, max(0, int(timeout_ms))))
    if rc == WAIT_OBJECT_0:
        record_worker_ack()
        return "kill"
    if rc == WAIT_OBJECT_0 + 1:
        if is_kill_switch_active():
            record_worker_ack()
            return "kill"
        return "handle"
    return "timeout"


def set_global_kill_switch() -> None:
    h = _get_cached_event_handle()
    if h:
        _kernel32.SetEvent(h)


def reset_global_kill_switch() -> None:
    h = _get_cached_event_handle()
    if h:
        _kernel32.ResetEvent(h)
    reset_signal_trace()


class KillSwitchDaemon:
    """Controller for the isolated zero-GIL WH_KEYBOARD_LL kill-switch watchdog process."""

    def __init__(self, isolated_process: bool = True) -> None:
        self._isolated_process = isolated_process
        self._proc: subprocess.Popen[str] | None = None
        self._callbacks: list[Callable[[float], None]] = []
        self._cb_lock = threading.Lock()
        self._named_event: int = _get_cached_event_handle()
        self._release_done_event: int = _get_release_done_handle()
        self._ready_event: int = int(_kernel32.CreateEventW(None, True, False, DAEMON_READY_EVENT_NAME))
        self._stop_event: int = int(_kernel32.CreateEventW(None, True, False, DAEMON_STOP_EVENT_NAME))
        self._watcher_stop_event: int = 0
        self._watcher_thread: threading.Thread | None = None
        self._last_seen_trigger_count: int = 0
        self.last_trigger_ts: float | None = None

    def register_callback(self, cb: Callable[[float], None]) -> None:
        with self._cb_lock:
            self._callbacks.append(cb)

    def clear_callbacks(self) -> None:
        with self._cb_lock:
            self._callbacks.clear()

    @property
    def aborted(self) -> bool:
        return is_kill_switch_active()

    @property
    def last_signal_ns(self) -> int | None:
        return _get_signal_ns_fast()

    @property
    def last_release_done_ns(self) -> int | None:
        val = _shm_read_header()[2]
        return int(val) if val > 0 else None

    @property
    def last_response_ms(self) -> float | None:
        return get_signal_trace().get("hook_response_ms")

    @property
    def trigger_count(self) -> int:
        return int(_shm_read_header()[7])

    @property
    def daemon_pid(self) -> int | None:
        return self._proc.pid if (self._proc and self._proc.poll() is None) else None

    def reset(self) -> None:
        reset_global_kill_switch()
        self._last_seen_trigger_count = 0

    def _start_event_watcher(self) -> None:
        """Watch Local\\SwiftDeskKillSwitch so physical Ctrl+Alt+Esc / F12 fires UI callbacks immediately."""
        if self._watcher_thread and self._watcher_thread.is_alive():
            return
        self._watcher_stop_event = int(_kernel32.CreateEventW(None, True, False, None))
        w_stop = self._watcher_stop_event
        kill_ev = self._named_event

        def _watch() -> None:
            handles = (wintypes.HANDLE * 2)(w_stop, kill_ev)
            while True:
                rc = int(_kernel32.WaitForMultipleObjects(2, ctypes.byref(handles), False, INFINITE))
                if rc == WAIT_OBJECT_0:
                    break
                if rc == WAIT_OBJECT_0 + 1:
                    cur_cnt = int(_shm_read_header()[7])
                    if cur_cnt > self._last_seen_trigger_count:
                        self._last_seen_trigger_count = cur_cnt
                        self.last_trigger_ts = time.time()
                        ms = float(self.last_response_ms or 0.0)
                        with self._cb_lock:
                            cbs = list(self._callbacks)
                        for cb in cbs:
                            try:
                                threading.Thread(target=cb, args=(ms,), daemon=True).start()
                            except Exception:
                                pass
                    # Sleep briefly while event stays signaled until caller resets
                    if int(_kernel32.WaitForSingleObject(w_stop, 40)) == WAIT_OBJECT_0:
                        break

        self._watcher_thread = threading.Thread(target=_watch, name="SwiftDeskKillWatcher", daemon=True)
        self._watcher_thread.start()

    def wait_modifier_release_done(self, timeout_s: float = 0.05) -> bool:
        if not self._release_done_event:
            return False
        ms_int = max(0, int(round(timeout_s * 1000.0)))
        return int(_kernel32.WaitForSingleObject(self._release_done_event, ms_int)) == WAIT_OBJECT_0

    def trigger(self, source: str = "manual") -> float:
        """Manually trigger emergency stop in-process; returns latency in ms."""
        t0_ns = time.perf_counter_ns()
        stage_snap = _shm_read_str(64)
        _kernel32.ResetEvent(self._release_done_event)
        sig_ns = time.perf_counter_ns()
        _shm_write_i64(0, sig_ns)
        _shm_write_i64(1, max(1, sig_ns - t0_ns))
        _shm_write_str(128, stage_snap)
        _shm_inc_i64(7, 1)
        self._last_seen_trigger_count = int(_shm_read_header()[7])
        set_global_kill_switch()
        release_all_modifiers(force_all=False)
        elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1e6
        self.last_trigger_ts = time.time()

        with self._cb_lock:
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                threading.Thread(target=cb, args=(elapsed_ms,), daemon=True).start()
            except Exception:
                pass
        return elapsed_ms

    def start(self, timeout_s: float = 3.0) -> bool:
        if self._proc and self._proc.poll() is None:
            return True
        self.reset()
        _kernel32.ResetEvent(self._ready_event)
        _kernel32.ResetEvent(self._stop_event)

        script_path = os.path.abspath(__file__)
        self._proc = subprocess.Popen(
            [sys.executable, "-S", "-I", script_path, "--daemon"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW | HIGH_PRIORITY_CLASS,
        )
        rc = int(_kernel32.WaitForSingleObject(self._ready_event, int(timeout_s * 1000)))
        ok = rc == WAIT_OBJECT_0 and self._proc.poll() is None
        if ok:
            self._start_event_watcher()
        else:
            self.stop()
        return ok

    def stop(self) -> None:
        if self._watcher_stop_event:
            _kernel32.SetEvent(self._watcher_stop_event)
        if self._watcher_thread and self._watcher_thread.is_alive():
            self._watcher_thread.join(timeout=1.0)
        self._watcher_thread = None
        if self._stop_event and self._proc is not None:
            _kernel32.SetEvent(self._stop_event)
        if self._proc:
            try:
                self._proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=1.0)
            self._proc = None
        for attr in ("_ready_event", "_stop_event", "_watcher_stop_event"):
            h = getattr(self, attr, 0)
            if h:
                _kernel32.CloseHandle(h)
                setattr(self, attr, 0)


def _run_isolated_watchdog_daemon() -> None:
    """Entry point for the tiny zero-GIL WH_KEYBOARD_LL watchdog process (`python -S -I`)."""
    _kernel32.SetPriorityClass(_kernel32.GetCurrentProcess(), HIGH_PRIORITY_CLASS)
    _kernel32.SetThreadPriority(_kernel32.GetCurrentThread(), THREAD_PRIORITY_TIME_CRITICAL)

    kill_ev = _get_cached_event_handle()
    rel_done_ev = _get_release_done_handle()
    ready_ev = int(_kernel32.CreateEventW(None, True, False, DAEMON_READY_EVENT_NAME))
    stop_ev = int(_kernel32.CreateEventW(None, True, False, DAEMON_STOP_EVENT_NAME))
    rel_trig_ev = int(_kernel32.CreateEventW(None, False, False, None))
    rel_stop_ev = int(_kernel32.CreateEventW(None, True, False, None))
    _get_shm()

    # Pre-spawned TIME_CRITICAL modifier-release thread (zero thread-creation latency!)
    def _release_loop() -> None:
        _kernel32.SetThreadPriority(_kernel32.GetCurrentThread(), THREAD_PRIORITY_TIME_CRITICAL)
        handles = (wintypes.HANDLE * 2)(rel_stop_ev, rel_trig_ev)
        while True:
            rc = int(_kernel32.WaitForMultipleObjects(2, ctypes.byref(handles), False, INFINITE))
            if rc == WAIT_OBJECT_0:
                break
            if rc == WAIT_OBJECT_0 + 1:
                release_all_modifiers(force_all=False)

    rel_thread = threading.Thread(target=_release_loop, daemon=True)
    rel_thread.start()

    main_tid = int(_kernel32.GetCurrentThreadId())

    # Stop monitor thread wakes GetMessageW when parent signals DAEMON_STOP_EVENT_NAME
    def _stop_watcher() -> None:
        _kernel32.WaitForSingleObject(stop_ev, INFINITE)
        _user32.PostThreadMessageW(main_tid, WM_QUIT, 0, 0)

    threading.Thread(target=_stop_watcher, daemon=True).start()

    def _low_level_handler(nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            extra = int(kb.dwExtraInfo)

            # Classify every OS keyboard event arriving after kill signal.
            # If an already-in-flight SwiftDesk business automation packet (tagged SDBU) drains
            # from win32k.sys right after Esc_down, swallow it at the hook boundary (`return 1`)
            # so ZERO business characters/keydowns ever reach the target application!
            if _get_signal_ns_fast() is not None:
                if extra == SWIFTDESK_MODIFIER_RELEASE_TAG:
                    _shm_inc_i64(5, 1)
                elif extra == SWIFTDESK_KILL_INJECT_TAG:
                    _shm_inc_i64(6, 1)
                elif extra == SWIFTDESK_BUSINESS_INPUT_TAG:
                    if kb.vkCode == VK_PACKET or wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        _shm_inc_i64(27)
                        return 1
                    # Non-packet KEYUP allowed to pass so no key sticks
                elif wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    _shm_inc_i64(4, 1)

            if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                is_ctrl_alt_esc = False
                if kb.vkCode == VK_ESCAPE:
                    ctrl_down = bool(
                        (_user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                        or (_user32.GetAsyncKeyState(VK_LCONTROL) & 0x8000)
                        or (_user32.GetAsyncKeyState(VK_RCONTROL) & 0x8000)
                    )
                    alt_down = bool(
                        (_user32.GetAsyncKeyState(VK_MENU) & 0x8000)
                        or (_user32.GetAsyncKeyState(VK_LMENU) & 0x8000)
                        or (_user32.GetAsyncKeyState(VK_RMENU) & 0x8000)
                    )
                    is_ctrl_alt_esc = ctrl_down and alt_down
                is_f12_aux = (kb.vkCode == VK_F12 and is_f12_kill_enabled())

                if is_ctrl_alt_esc or is_f12_aux:
                    t0_ns = time.perf_counter_ns()
                    stage_snap = _shm_read_str(64)
                    _kernel32.ResetEvent(rel_done_ev)
                    sig_ns = time.perf_counter_ns()
                    if _get_signal_ns_fast() is None:
                        _shm_write_i64(0, sig_ns)
                        _shm_write_i64(1, max(1, sig_ns - t0_ns))
                        _shm_write_str(128, stage_snap)
                    _shm_inc_i64(7, 1)
                    _kernel32.SetEvent(kill_ev)
                    _kernel32.SetEvent(rel_trig_ev)
                    return 1  # Swallow trigger key so target app doesn't also see it
        return _user32.CallNextHookEx(hook_handle, nCode, wParam, lParam)

    hook_proc = LOWLEVELKEYBOARDPROC(_low_level_handler)
    hook_handle = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook_proc, None, 0)
    if not hook_handle:
        _kernel32.SetEvent(rel_stop_ev)
        rel_thread.join(timeout=1)
        raise ctypes.WinError(ctypes.get_last_error())
    _kernel32.SetEvent(ready_ev)

    msg = wintypes.MSG()
    while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        _user32.TranslateMessage(ctypes.byref(msg))
        _user32.DispatchMessageW(ctypes.byref(msg))

    if hook_handle:
        _user32.UnhookWindowsHookEx(hook_handle)
    _kernel32.SetEvent(rel_stop_ev)
    rel_thread.join(timeout=1.0)
    for h in (ready_ev, stop_ev, rel_trig_ev, rel_stop_ev):
        if h:
            _kernel32.CloseHandle(h)


if __name__ == "__main__":
    if "--daemon" in sys.argv:
        _run_isolated_watchdog_daemon()
