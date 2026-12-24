"""Independent readback for supported cloud tasks. Never infer success from prose."""
from __future__ import annotations

import re
from src.skills.verified_io import matches_result
from src.skills.skill_engine import _find_uia_window, _find_uia_control, _read_control_text
from src.safety.desktop_guard import check_desktop_input_safe


def verifier_for(prompt: str):
    calc = re.fullmatch(
        r"(?:请)?(?:打开\s*)?(?:Windows\s*)?计算器[，,\s]*并?计算\s*"
        r"([0-9.+*/×÷ \t-]+)(?:，核对计算器显示结果并返回最终数值)?。?", prompt.strip())
    settings = ("ms-settings:easeofaccess-cursor" in prompt and
                "只读" in prompt and "文本光标指示器" in prompt)
    if not calc and not settings:
        return None

    def verify(response: str):
        import uiautomation as auto
        guard = check_desktop_input_safe(require_foreground=True)
        if not guard.allowed:
            return False, "前台窗口状态不确定"
        hwnd = guard.probe["fg_hwnd_int"]
        try:
            with auto.UIAutomationInitializerInThread():
                if calc:
                    win = _find_uia_window("CalculatorApp.exe", "ApplicationFrameWindow", "计算器", hwnd)
                    anchor = "CalculatorResults"
                else:
                    win = _find_uia_window("SystemSettings.exe", None, "设置", hwnd)
                    anchor = "SystemSettings_Accessibility_CursorIndicator_IsEnabled_ToggleSwitch"
                ctrl = _find_uia_control(win, {"automation_id": anchor, "depth": 12}) if win else None
                if not ctrl:
                    return False, "未找到结果控件"
                if calc:
                    display = _read_control_text(ctrl).replace("−", "-").strip()
                    m = re.search(r"-?\d[\d,.]*$", display)
                    ok = bool(m and matches_result(m[0], calc[1]))
                else:
                    state = int(ctrl.GetPattern(auto.PatternId.TogglePattern).ToggleState)
                    ok = state in (0, 1) and response.strip() == ("开" if state else "关")
                ok = ok and check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed
                return ok, "已核对结果控件" if ok else "控件读数与预期不一致"
        except Exception:
            return False, "无法独立核对结果控件"
    return verify
