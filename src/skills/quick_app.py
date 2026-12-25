"""One verified window activation. Only explicit, fully matched application names are accepted."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import time

from src.mcp.swiftdesk_core_mcp import focus_hwnd, list_visible_windows, tool_app_control
from src.safety.desktop_guard import check_desktop_input_safe, _get_window_cloaked
from src.safety.kill_switch import is_kill_switch_active, wait_kill_switch_ms
from src.safety.resources import available_mb, MIN_AVAILABLE_MB

_WINDOWS = {
    "计算器": ({"calculatorapp.exe", "applicationframehost.exe"},
             {"applicationframewindow", "windows.ui.core.corewindow"}),
    "记事本": ({"notepad.exe"}, {"notepad"}),
    "文件资源管理器": ({"explorer.exe"}, {"cabinetwclass"}),
    "edge": ({"msedge.exe"}, {"chrome_widgetwin_1"}),
    "word": ({"winword.exe"}, {"opusapp"}),
    "excel": ({"excel.exe"}, {"xlmain"}),
}
_LAUNCH = {"计算器", "记事本", "文件资源管理器"}


def _matches(app, process, classname, title):
    processes, classes = _WINDOWS[app]
    return (process.casefold() in processes and classname.casefold() in classes
            and (app != "计算器" or title.strip().casefold() in ("计算器", "calculator")))


_USER = ctypes.WinDLL("user32", use_last_error=True)
_USER.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_USER.GetWindowThreadProcessId.restype = wintypes.DWORD
_USER.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
_USER.ShowWindowAsync.restype = wintypes.BOOL
for _fn in (_USER.IsIconic, _USER.IsZoomed, _USER.IsWindowEnabled):
    _fn.argtypes = (wintypes.HWND,)
    _fn.restype = wintypes.BOOL
_LAYOUTS = {"最大化": 3, "最小化": 6, "还原": 9}


def _layout(hwnd, pid):
    actual = wintypes.DWORD()
    if (not pid or not _USER.GetWindowThreadProcessId(hwnd, ctypes.byref(actual))
            or actual.value != pid or not _USER.IsWindowEnabled(hwnd)):
        raise ValueError("目标窗口已改变或有弹窗，请人工确认")
    if _USER.IsIconic(hwnd):
        return "最小化"
    return "最大化" if _USER.IsZoomed(hwnd) else "还原"


def _resize(hwnd, pid, layout, check):
    # The caller has verified the foreground application. Bind to its original PID as well.
    check()
    if not check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True, include_title=False).allowed:
        raise ValueError("前台已改变，停止调整")
    if _layout(hwnd, pid) != layout:
        if not _USER.ShowWindowAsync(hwnd, _LAYOUTS[layout]):
            raise ValueError("无法请求窗口调整")
    deadline = time.monotonic() + 1
    while True:
        check()
        state = _layout(hwnd, pid)
        if layout != "最小化" and not check_desktop_input_safe(
                expected_hwnd=hwnd, require_foreground=True, include_title=False).allowed:
            raise ValueError("前台已改变，停止调整")
        if state == layout:
            return
        if time.monotonic() >= deadline or wait_kill_switch_ms(8):
            raise ValueError("未能确认窗口状态，未重复执行")


def _candidates(app):
    windows = [w for w in list_visible_windows(classes=_WINDOWS[app][1]) if _matches(
        app, w["process_name"], w["class_name"], w["title"])]
    # Minimized UWP Calculator detaches its CoreWindow. Only its visible frame is actionable.
    if app == "计算器" and len(windows) == 2:
        frames = [w for w in windows if w["class_name"].casefold() == "applicationframewindow"
                  and w.get("is_minimized") and _get_window_cloaked(w["hwnd"]) == 0]
        cores = [w for w in windows if w["class_name"].casefold() == "windows.ui.core.corewindow"
                 and _get_window_cloaked(w["hwnd"]) == 2]
        if len(frames) == len(cores) == 1:
            return frames
    return windows


def activate(app, verb, checkpoint, layout=None):
    app = app.casefold()
    if verb in _LAYOUTS and layout is None:
        layout, verb = verb, "切换到"
    if layout is not None and layout not in _LAYOUTS:
        raise ValueError("不支持此窗口操作")
    if app not in _WINDOWS or verb not in ("打开", "启动", "切换到", "切回", "切到", "切换至", "回到"):
        raise ValueError("不支持此应用或操作")
    launch = verb in ("打开", "启动")
    if launch and app not in _LAUNCH:
        raise ValueError("仅支持切换到已打开的窗口")

    def check():
        if (is_kill_switch_active() or available_mb() < MIN_AVAILABLE_MB or
                (checkpoint and not checkpoint()) or not check_desktop_input_safe(include_title=False).allowed):
            raise InterruptedError("已停止切换窗口")

    check()
    windows = _candidates(app)
    if len(windows) > 1:
        raise ValueError("找到多个匹配窗口，请手动选择")
    check()
    if windows:
        hwnd = windows[0]["hwnd"]
        if layout:
            pid = windows[0]["pid"]
            if _layout(hwnd, pid) == layout == "最小化":
                return f"{app} 已最小化"
        if not focus_hwnd(hwnd):
            raise ValueError("无法确认目标窗口已在前台")
    elif launch:
        result = tool_app_control("launch", target=app)
        hwnd = (result.get("window") or {}).get("hwnd")
        if not result.get("ok") or not hwnd:
            raise ValueError("无法确认启动结果，请检查窗口，未重复启动")
        if layout:
            current = _candidates(app)
            if len(current) != 1 or current[0]["hwnd"] != hwnd:
                raise ValueError("无法唯一确认已启动的窗口")
            pid = current[0]["pid"]
    else:
        raise ValueError("没有找到已打开的目标窗口")
    # A UWP frame can become foreground before it is uncloaked. Never chase lost focus.
    deadline = time.monotonic() + 1.5
    while True:
        check()
        state = check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True)
        p = state.probe
        if state.allowed and _matches(app, p["fg_proc"], p["fg_class"], p["fg_title"]):
            if layout:
                _resize(hwnd, pid, layout, check)
                return f"{app} 已{layout}"
            return f"已切换到 {app}"
        if (state.code != "UNCERTAIN_FOCUS_BLOCKED" or p.get("fg_hwnd_int") not in (0, hwnd)
                or time.monotonic() >= deadline or wait_kill_switch_ms(15)):
            raise ValueError("前台窗口未通过核对，请人工确认")
