"""One verified window activation. Only explicit, fully matched application names are accepted."""
from __future__ import annotations

import time

from src.mcp.swiftdesk_core_mcp import focus_hwnd, list_visible_windows, tool_app_control
from src.safety.desktop_guard import check_desktop_input_safe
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


def activate(app, verb, checkpoint):
    app = app.casefold()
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
    windows = [w for w in list_visible_windows(classes=_WINDOWS[app][1]) if _matches(
        app, w["process_name"], w["class_name"], w["title"])]
    if len(windows) > 1:
        raise ValueError("找到多个匹配窗口，请手动选择")
    check()
    if windows:
        hwnd = windows[0]["hwnd"]
        if not focus_hwnd(hwnd):
            raise ValueError("无法确认目标窗口已在前台")
    elif launch:
        result = tool_app_control("launch", target=app)
        hwnd = (result.get("window") or {}).get("hwnd")
        if not result.get("ok") or not hwnd:
            raise ValueError("无法确认启动结果，请检查窗口，未重复启动")
    else:
        raise ValueError("没有找到已打开的目标窗口")
    # A UWP frame can become foreground before it is uncloaked. Never chase lost focus.
    deadline = time.monotonic() + 1.5
    while True:
        check()
        state = check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True)
        p = state.probe
        if state.allowed and _matches(app, p["fg_proc"], p["fg_class"], p["fg_title"]):
            return f"已切换到 {app}"
        if (state.code != "UNCERTAIN_FOCUS_BLOCKED" or p.get("fg_hwnd_int") not in (0, hwnd)
                or time.monotonic() >= deadline or wait_kill_switch_ms(15)):
            raise ValueError("前台窗口未通过核对，请人工确认")
