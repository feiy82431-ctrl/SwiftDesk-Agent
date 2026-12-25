"""No microphone, cloud, active desktop or real input is needed for these regressions."""
import threading
import time
from unittest.mock import Mock, patch

import pytest

from src.mcp import swiftdesk_core_mcp as core
from src.safety import desktop_guard as dg, kill_switch as ks
from src.skills import quick_app, skill_engine as engine
from src.ui import voice_input as voice
from src.ui.desktop_client import SwiftDeskOverlayApp


@pytest.mark.parametrize(("phrase", "expression"), [
    ("算一下四十三乘以十七加六", "43*17+6"),
    ("请帮我用计算器算一下 一千零一十减去十。", "1010-10"),
    ("计算 125 乘以 8 加上 45 减去 15", "125*8+45-15"),
    ("计算器 十二除以三", "12/3"),
    ("计算 4.5加二", "4.5+2"),
])
def test_spoken_calc(phrase, expression):
    match = engine.L0SkillEngine().match(phrase)
    assert match.skill_id == "calc_expression" and match.slots == {"expr": expression}


@pytest.mark.parametrize("phrase", [
    "先别打开计算器", "不要打开记事本", "计算一百二加一", "计算 1+2，然后发给别人",
    "切换到微信", "打开Word", "打开计算器并支付", "算一下二除六", "计算 123 456+7",
    "打开记事本输入周报然后保存到桌面", "计算三百十加八", "算一下十二减", "切换到 Excel 并保存",
])
def test_not_a_local_shortcut(phrase):
    assert engine.L0SkillEngine().match(phrase) is None


def test_compatible_notes_and_disabled_skill():
    l0 = engine.L0SkillEngine()
    assert l0.match("帮我打开记事本输入本地周报").slots == {"text": "本地周报"}
    for skill, _ in l0._compiled:
        if skill["id"] in ("calc_expression", "quick_app"):
            skill["enabled"] = False
    assert not l0.match("算一下四乘五")
    assert not l0.match("打开计算器")


@pytest.fixture
def safe_windows(monkeypatch):
    probe = dict(locked=False, fg_hwnd_int=22, fg_class="ApplicationFrameWindow",
                 fg_proc="ApplicationFrameHost.exe", fg_title="计算器", fg_visible=True, fg_cloaked=0)
    win = dict(process_name=probe["fg_proc"], class_name=probe["fg_class"], title="计算器", hwnd=22)
    monkeypatch.setattr(quick_app, "available_mb", lambda: 1024)
    with dg.override_desktop_probe_for_test(lambda: probe), \
            patch.object(quick_app, "list_visible_windows", return_value=[win]) as listing, \
            patch.object(quick_app, "focus_hwnd", return_value=True) as focus, \
            patch.object(quick_app, "tool_app_control") as launch:
        yield probe, listing, focus, launch


def test_switch_existing_once_no_cloud_or_launch(safe_windows):
    _, _, focus, launch = safe_windows
    result = engine.L0SkillEngine().execute_prompt("打开计算器")
    assert result.success and result.side_effect_replays == 0 and result.attempted_effects
    focus.assert_called_once_with(22)
    launch.assert_not_called()


@pytest.mark.parametrize("case", ["multiple", "missing", "locked", "different", "low_ram", "kill"])
def test_switch_blocks_ambiguous_or_unavailable(safe_windows, case, monkeypatch):
    probe, listing, focus, launch = safe_windows
    if case == "multiple":
        listing.return_value *= 2
    elif case == "missing":
        listing.return_value = []
    elif case == "locked":
        probe.update(locked=True)
    elif case == "different":
        probe.update(fg_hwnd_int=23)
    elif case == "low_ram":
        monkeypatch.setattr(quick_app, "available_mb", lambda: 499)
    else:
        monkeypatch.setattr(quick_app, "is_kill_switch_active", lambda: True)
    result = engine.L0SkillEngine().execute_prompt("切换到计算器")
    assert not result.success and result.aborted and result.attempted_effects
    assert focus.call_count == int(case == "different")
    launch.assert_not_called()


def test_voice_stops_at_lock_or_memory_and_rejects_controls(monkeypatch):
    monkeypatch.setattr(voice, "available_mb", lambda: 700)
    with dg.override_desktop_probe_for_test(lambda: {"locked": True}):
        assert voice.guard(42)
    monkeypatch.setattr(voice, "available_mb", lambda: 499)
    assert "内存" in voice.guard(42)
    assert all(not voice.clean_text(s) for s in ["A\nB", "删除\u202e项目", "a"*1025])
    assert voice.clean_text(" 打开计算器 ") == "打开计算器"


@pytest.mark.parametrize("mode", ["success", "cancel", "late", "edited", "failure", "focus_lost"])
def test_draft_never_submits_or_overwrites(monkeypatch, tmp_path, mode):
    with patch.object(ks.KillSwitchDaemon, "start", return_value=True):
        ui = SwiftDeskOverlayApp(enable_tray=False, hotkey_preset="off",
                                 runtime_ipc_file=str(tmp_path / "dummy.json"))
    ctrl = ui.controller
    finished = threading.Event()
    def fake_listen(stop, blocked, ready):
        ready()
        finished.wait(2)
        return ("", "设备不可用") if mode == "failure" else ("打开计算器", "")

    try:
        ui.root.update()
        monkeypatch.setattr(ui, "_voice_visible", lambda: True)
        monkeypatch.setattr(voice, "root_hwnd", lambda w: 42)
        monkeypatch.setattr(voice, "guard", lambda h: "")
        monkeypatch.setattr(ctrl.orchestrator, "ready_for_task", lambda: True)
        monkeypatch.setattr(voice, "listen", fake_listen)
        ui.prompt_entry.insert(0, "原文")
        ui.prompt_entry.selection_range(0, "end")
        ui.voice_btn.invoke()
        stop = ctrl._voice_stop
        assert stop is not None and str(ui.run_btn["state"]) == "disabled"
        assert str(ui.local_btn["state"]) == "disabled"
        assert ctrl.submit_task("其他任务")["error"] == "voice_input_active"
        ui._on_submit()
        if mode == "cancel":
            ui._cancel_voice()
        if mode == "late":
            ui._finish_voice(threading.Event(), "过期结果", "")
            assert ctrl._voice_stop is stop
            ctrl.cancel()
        if mode == "focus_lost":
            monkeypatch.setattr(voice, "guard", lambda h: "失焦")
        if mode == "edited":
            ui.prompt_entry.insert("end", "新")
        finished.set()
        deadline = time.monotonic() + 2
        ui._poll_ui_queue()
        while ctrl._voice_stop and time.monotonic() < deadline:
            ui.root.update()
            time.sleep(.005)
        assert ctrl._voice_stop is None and str(ui.run_btn["state"]) == "normal"
        assert ui.prompt_entry.get() == {"edited": "原文新", "success": "打开计算器"}.get(mode, "原文")
        assert ctrl._current_task_id is None and not ctrl.history_file.exists()
        assert "打开计算器" not in ui.step_text.get("1.0", "end")
        assert str(ui.local_btn["state"]) == "normal"
        if mode == "success":
            ui.l0_var.set(False)
            with patch.object(ctrl, "submit_task", return_value={"ok": True}) as submit:
                ui.local_btn.invoke()
                submit.assert_called_once_with(prompt="打开计算器", mode=ui.mode_var.get(),
                                               allow_l0=True, local_only=True)
    finally:
        finished.set()
        ui.shutdown()


def test_lock_candidates_cover_all_classes_and_bound_repeated_handle(monkeypatch):
    handles = iter((1, 0, 2, 0, 3, 0))
    monkeypatch.setattr(dg._u32, "FindWindowExW", lambda *a: next(handles))
    monkeypatch.setattr(dg._u32, "IsWindow", lambda h: True)
    assert dg._lock_candidates(4) == {1, 2, 3, 4}
    monkeypatch.setattr(dg._u32, "FindWindowExW", lambda *a: 1)
    assert dg._lock_candidates(4) is None


def test_caption_not_needed_for_per_character_guard(monkeypatch):
    state = dict(locked=False, fg_proc="notepad.exe", fg_hwnd_int=42)
    with dg.override_desktop_probe_for_test(lambda: state), \
            patch.object(core, "_focus_handle", side_effect=[22, 22, 23]), \
            patch.object(core, "try_emit_business_sendinput", return_value=(True, 2)) as send:
        assert core._send_unicode_text("测试文字", 42, 22) == (2, True)
        assert send.call_count == 2


def test_classic_note_requires_new_empty_owned_edit(monkeypatch):
    import os
    from pathlib import Path
    import psutil
    win = Mock(ProcessId=41, NativeWindowHandle=65)
    win.Name = "无标题 - 记事本"
    field = Mock(ClassName="Edit", IsPassword=False)
    field.GetRuntimeId.return_value = (7, 9)
    win.GetChildren.return_value = [field]
    info = {"hwnd": 65, "pid": 41}
    owner = Mock()
    owner.exe.return_value = str(Path(os.environ["SystemRoot"]) / "System32/notepad.exe")
    with patch.object(core, "_owned", return_value=True), patch.object(psutil, "Process", return_value=owner):
        assert engine._classic_blank_editor(win, info, False) is None
        monkeypatch.setattr(engine, "_read_control_text", lambda c: "已存在")
        with pytest.raises(RuntimeError):
            engine._classic_blank_editor(win, info, True)
        monkeypatch.setattr(engine, "_read_control_text", lambda c: "")
        assert engine._classic_blank_editor(win, info, True) == (7, 9)
