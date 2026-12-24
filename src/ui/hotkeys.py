"""Runtime-only, toggleable Win32 RegisterHotKey manager (zero registry edits, zero auto-start).

Default preset: `ctrl+alt+space` (low conflict on Windows 11).
User-switchable to `alt+space` or `off`.
Gracefully degrades without error if the OS refuses hotkey registration (e.g. conflict with another app),
and always calls `UnregisterHotKey` cleanly on exit.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Any, Callable

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_SPACE = 0x20

HOTKEY_ID_TOGGLE_OVERLAY = 1

PRESET_DEFS: dict[str, tuple[int, int, str]] = {
    "ctrl+alt+space": (MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE, "Ctrl+Alt+Space"),
    "alt+space": (MOD_ALT | MOD_NOREPEAT, VK_SPACE, "Alt+Space"),
    "off": (0, 0, "已关闭"),
}

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

_u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_u32.RegisterHotKey.restype = wintypes.BOOL
_u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_u32.UnregisterHotKey.restype = wintypes.BOOL
_u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_u32.GetMessageW.restype = wintypes.BOOL
_u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.PostThreadMessageW.restype = wintypes.BOOL
_k32.GetCurrentThreadId.argtypes = []
_k32.GetCurrentThreadId.restype = wintypes.DWORD


class RuntimeHotkeyManager:
    """Manages one optional runtime overlay toggle hotkey with graceful conflict degradation."""

    def __init__(
        self,
        preset: str = "ctrl+alt+space",
        on_toggle_overlay: Callable[[], None] | None = None,
        register_fn: Callable[[Any, int, int, int], bool] | None = None,
        unregister_fn: Callable[[Any, int], bool] | None = None,
    ) -> None:
        self._on_toggle = on_toggle_overlay
        self._register_fn = register_fn or (lambda hwnd, hid, mod, vk: bool(_u32.RegisterHotKey(hwnd, hid, mod, vk)))
        self._unregister_fn = unregister_fn or (lambda hwnd, hid: bool(_u32.UnregisterHotKey(hwnd, hid)))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._ready = threading.Event()
        self.preset: str = preset if preset in PRESET_DEFS else "ctrl+alt+space"
        self.registered: bool = False
        self.degraded: bool = False
        self.status_message: str = "未启动"
        self.trigger_count: int = 0

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "preset": self.preset,
                "label": PRESET_DEFS.get(self.preset, (0, 0, self.preset))[2],
                "registered": self.registered,
                "degraded": self.degraded,
                "status_message": self.status_message,
                "trigger_count": self.trigger_count,
            }

    def start(self, preset: str | None = None) -> dict[str, Any]:
        self.stop()
        with self._lock:
            if preset is not None and preset in PRESET_DEFS:
                self.preset = preset
            cur_preset = self.preset
            self.registered = False
            self.degraded = False

        if cur_preset == "off":
            with self._lock:
                self.status_message = "唤醒热键已关闭（可通过系统托盘点击唤出）"
            return self.status()

        self._ready.clear()
        self._thread = threading.Thread(target=self._loop, args=(cur_preset,), name="SwiftDeskHotkeyThread", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.5)
        return self.status()

    def switch_preset(self, preset: str) -> dict[str, Any]:
        if preset not in PRESET_DEFS:
            raise ValueError(f"Unsupported hotkey preset: {preset}")
        return self.start(preset=preset)

    def _loop(self, preset: str) -> None:
        mod, vk, label = PRESET_DEFS[preset]
        self._tid = int(_k32.GetCurrentThreadId())
        # Ensure thread message queue exists before RegisterHotKey
        msg = wintypes.MSG()
        _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        ctypes.set_last_error(0)
        ok = False
        try:
            ok = bool(self._register_fn(None, HOTKEY_ID_TOGGLE_OVERLAY, mod, vk))
        except Exception as exc:
            with self._lock:
                self.registered = False
                self.degraded = True
                self.status_message = f"热键 {label} 注册异常（已降级，请用托盘唤出）：{exc}"
            self._tid = 0
            self._ready.set()
            return

        if not ok:
            err = ctypes.get_last_error()
            with self._lock:
                self.registered = False
                self.degraded = True
                self.status_message = f"热键 {label} 已被占用或不可用（winerr={err}），已优雅降级至托盘唤出"
            self._tid = 0
            self._ready.set()
            return

        with self._lock:
            self.registered = True
            self.degraded = False
            self.status_message = f"热键 {label} 已就绪（运行期生效，退出即释放）"
        self._ready.set()

        try:
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and int(msg.wParam) == HOTKEY_ID_TOGGLE_OVERLAY:
                    with self._lock:
                        self.trigger_count += 1
                    if self._on_toggle:
                        try:
                            self._on_toggle()
                        except Exception:
                            pass
        finally:
            try:
                self._unregister_fn(None, HOTKEY_ID_TOGGLE_OVERLAY)
            except Exception:
                pass
            with self._lock:
                self.registered = False
                if not self.degraded:
                    self.status_message = "已释放热键"
            self._tid = 0

    def stop(self) -> None:
        tid = self._tid
        if tid:
            try:
                _u32.PostThreadMessageW(wintypes.DWORD(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                raise RuntimeError("上一热键线程未退出")
        self._thread = None
        with self._lock:
            self.registered = False
