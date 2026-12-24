"""Native Windows System Tray Icon via Win32 Shell_NotifyIconW (Phase 3 Iteration 2).

- Zero third-party deps, zero auto-start registry edits, zero OS global hotkey hijacking.
- Left-click toggles the SwiftDesk floating command overlay.
- Right-click opens rich daily-use context menu:
  Show/Hide Overlay, Mode Switch (Auto / Short / Long / Complex), Skills & History,
  Live Quota Check, Open Logs Folder, Toggle Wake Hotkey, Toggle F12 Aux Kill-Switch,
  Emergency Stop (Ctrl+Alt+Esc), and Safe Exit.
- Always calls `NIM_DELETE` cleanly on stop so no orphan tray icon remains.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Any, Callable

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MF_STRING = 0x00000000
MF_CHECKED = 0x00000008
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

IDI_APPLICATION = 32512

IDM_TOGGLE = 1001
IDM_MODE_AUTO = 1010
IDM_MODE_SHORT = 1011
IDM_MODE_LONG = 1012
IDM_MODE_COMPLEX = 1013
IDM_OPEN_SKILLS = 1020
IDM_CHECK_QUOTA = 1021
IDM_OPEN_LOGS = 1022
IDM_TOGGLE_HOTKEY = 1030
IDM_TOGGLE_F12 = 1031
IDM_KILL = 1040
IDM_EXIT = 1099

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
    ]


_k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k32.GetModuleHandleW.restype = wintypes.HINSTANCE
_u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.DefWindowProcW.restype = LRESULT
_u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
_u32.RegisterClassW.restype = wintypes.ATOM
_u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_u32.UnregisterClassW.restype = wintypes.BOOL
_u32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
_u32.CreateWindowExW.restype = wintypes.HWND
_u32.DestroyWindow.argtypes = [wintypes.HWND]
_u32.DestroyWindow.restype = wintypes.BOOL
_u32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
_u32.LoadIconW.restype = wintypes.HICON
_u32.CreatePopupMenu.argtypes = []
_u32.CreatePopupMenu.restype = wintypes.HMENU
_u32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR]
_u32.AppendMenuW.restype = wintypes.BOOL
_u32.DestroyMenu.argtypes = [wintypes.HMENU]
_u32.DestroyMenu.restype = wintypes.BOOL
_u32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
]
_u32.TrackPopupMenu.restype = wintypes.BOOL
_u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_u32.GetCursorPos.restype = wintypes.BOOL
_u32.SetForegroundWindow.argtypes = [wintypes.HWND]
_u32.SetForegroundWindow.restype = wintypes.BOOL
_u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.PostMessageW.restype = wintypes.BOOL
_u32.PostQuitMessage.argtypes = [ctypes.c_int]
_u32.PostQuitMessage.restype = None
_u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_u32.GetMessageW.restype = wintypes.BOOL
_u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_shell32.Shell_NotifyIconW.restype = wintypes.BOOL


class Win32TrayIcon:
    """Lightweight native Windows system tray icon with rich context menu."""

    def __init__(
        self,
        tooltip: str = "SwiftDesk Agent (本地就绪)",
        on_toggle: Callable[[], None] | None = None,
        on_kill: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        on_action: Callable[[str, Any], None] | None = None,
        state_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.tooltip = tooltip[:120]
        self.on_toggle = on_toggle
        self.on_kill = on_kill
        self.on_exit = on_exit
        self.on_action = on_action
        self.state_provider = state_provider
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hwnd: int = 0
        self._registered = False
        self._wndproc_ref = None
        self._class_name = f"SwiftDeskTrayCls_{id(self)}"
        self.active = False

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return self.active
        self._ready.clear()
        self._thread = threading.Thread(target=self._loop, name="SwiftDeskTrayThread", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self.active

    def _show_context_menu(self, hwnd: int) -> None:
        menu = _u32.CreatePopupMenu()
        if not menu:
            return
        st = self.state_provider() if self.state_provider else {}
        cur_mode = str(st.get("mode") or "auto")
        hk_label = str(st.get("hotkey_label") or "Ctrl+Alt+Space")
        hk_on = bool(st.get("hotkey_enabled", True))
        f12_on = bool(st.get("f12_kill_enabled", True))
        try:
            _u32.AppendMenuW(menu, MF_STRING, IDM_TOGGLE, f"显示 / 隐藏悬浮窗 ({hk_label})")
            _u32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _u32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if cur_mode == "auto" else 0), IDM_MODE_AUTO, "模式：自动分层 (推荐)")
            _u32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if cur_mode == "short_pilot" else 0), IDM_MODE_SHORT, "模式：短任务试点 (Hydrogen)")
            _u32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if cur_mode == "long_default" else 0), IDM_MODE_LONG, "模式：长任务稳健 (Helium)")
            _u32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if cur_mode == "complex" else 0), IDM_MODE_COMPLEX, "模式：复杂自愈 (Neon)")
            _u32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _u32.AppendMenuW(menu, MF_STRING, IDM_OPEN_SKILLS, "技能管理与历史")
            _u32.AppendMenuW(menu, MF_STRING, IDM_CHECK_QUOTA, "查看当前实时额度 (agy usage)")
            _u32.AppendMenuW(menu, MF_STRING, IDM_OPEN_LOGS, "打开日志目录")
            _u32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _u32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if hk_on else 0), IDM_TOGGLE_HOTKEY, f"唤醒热键开关 ({hk_label})")
            _u32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if f12_on else 0), IDM_TOGGLE_F12, "辅助急停热键 F12")
            _u32.AppendMenuW(menu, MF_STRING, IDM_KILL, "紧急停止 (Ctrl+Alt+Esc)")
            _u32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _u32.AppendMenuW(menu, MF_STRING, IDM_EXIT, "安全退出 SwiftDesk Agent")

            pt = wintypes.POINT()
            _u32.GetCursorPos(ctypes.byref(pt))
            _u32.SetForegroundWindow(hwnd)
            cmd = int(_u32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None))
            if cmd == IDM_TOGGLE and self.on_toggle:
                self.on_toggle()
            elif cmd == IDM_KILL and self.on_kill:
                self.on_kill()
            elif cmd == IDM_EXIT and self.on_exit:
                self.on_exit()
            elif self.on_action:
                action_map = {
                    IDM_MODE_AUTO: ("set_mode", "auto"),
                    IDM_MODE_SHORT: ("set_mode", "short_pilot"),
                    IDM_MODE_LONG: ("set_mode", "long_default"),
                    IDM_MODE_COMPLEX: ("set_mode", "complex"),
                    IDM_OPEN_SKILLS: ("open_tab", "skills"),
                    IDM_CHECK_QUOTA: ("check_quota", None),
                    IDM_OPEN_LOGS: ("open_logs", None),
                    IDM_TOGGLE_HOTKEY: ("toggle_hotkey", None),
                    IDM_TOGGLE_F12: ("toggle_f12", None),
                }
                if cmd in action_map:
                    act, arg = action_map[cmd]
                    self.on_action(act, arg)
        finally:
            _u32.DestroyMenu(menu)

    def _loop(self) -> None:
        hinst = _k32.GetModuleHandleW(None)
        hicon = _u32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR))

        def _proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_TRAYICON:
                if lparam == WM_LBUTTONUP:
                    if self.on_toggle:
                        self.on_toggle()
                    return 0
                if lparam == WM_RBUTTONUP:
                    self._show_context_menu(hwnd)
                    return 0
            elif msg == WM_CLOSE:
                _u32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                _u32.PostQuitMessage(0)
                return 0
            return _u32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hIcon = hicon
        wc.lpszClassName = self._class_name

        atom = _u32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            self._ready.set()
            return
        self._registered = True

        hwnd = _u32.CreateWindowExW(
            0, self._class_name, "SwiftDeskTrayHost", 0,
            0, 0, 0, 0, None, None, hinst, None,
        )
        if not hwnd:
            _u32.UnregisterClassW(self._class_name, hinst)
            self._registered = False
            self._ready.set()
            return
        self._hwnd = int(hwnd)

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = self.tooltip
        added = bool(_shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        self.active = added
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
            self.active = False
            self._hwnd = 0
            if self._registered:
                _u32.UnregisterClassW(self._class_name, hinst)
                self._registered = False

    def update_tooltip(self, text: str) -> None:
        if not self.active or not self._hwnd:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_TIP
        nid.szTip = text[:120]
        _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def stop(self) -> None:
        if self._hwnd:
            try:
                _u32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.active = False
