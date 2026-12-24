"""Offline protocol, safety and sandboxed file checks. No external service or desktop input."""
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from src.host import providers as p
from src.host.model_router import route_model_tier
from src.orchestrator import SwiftDeskOrchestrator
from src.safety import turn_fence
from src.safety.desktop_guard import check_desktop_input_safe, override_desktop_probe_for_test
from src.skills import office, experience, skill_engine
from scripts.measure_office import check_result


@pytest.fixture
def case(tmp_path, monkeypatch):
    from scripts import measure_office
    monkeypatch.setattr(office, "SANDBOX_DIR", tmp_path)
    monkeypatch.setattr(measure_office, "SANDBOX_DIR", tmp_path)
    return measure_office.fixture("采购")


def desktop():
    return dict(locked=False, fg_hwnd_int=123, fg_proc="test.exe")


def test_session_fence_claim_once_and_expire(monkeypatch):
    lease = turn_fence.TurnFence()
    monkeypatch.setenv(turn_fence.ENV_NAME, lease.name)
    assert not turn_fence.admit()
    lease.begin()
    assert turn_fence.admit("new_tab") and turn_fence.admit("text")
    assert not turn_fence.admit("text") and not turn_fence.admit("new_tab")
    lease.end()
    assert not turn_fence.admit()
    lease.begin()
    assert turn_fence.admit("text")
    lease.pause(True)
    monkeypatch.setattr(turn_fence, "wait_kill_switch_ms", lambda _: True)
    assert not turn_fence.admit("new_tab")
    lease.pause(False)
    monkeypatch.setattr(turn_fence, "available_mb", lambda: 499)
    assert not turn_fence.admit()


def test_resume_never_dispatches_an_old_turn(monkeypatch):
    lease = turn_fence.TurnFence()
    monkeypatch.setenv(turn_fence.ENV_NAME, lease.name)
    lease.begin()
    lease.pause(True)

    def change(_):
        lease.end()
        lease.begin()
        lease.pause(False)
        return False

    monkeypatch.setattr(turn_fence, "wait_kill_switch_ms", change)
    assert not turn_fence.admit("text")
    assert turn_fence.admit("text")


def test_managed_no_lease_denies(monkeypatch):
    monkeypatch.delenv(turn_fence.ENV_NAME, raising=False)
    monkeypatch.setenv("SWIFTDESK_MANAGED", "1")
    assert not turn_fence.admit()


@pytest.mark.parametrize("modal", ["#32770", "Credential Dialog Xaml Host", "TaskDialog"])
def test_modal_is_never_auto_accepted(modal):
    with override_desktop_probe_for_test(lambda: dict(desktop(), fg_class=modal)):
        assert check_desktop_input_safe(123, True, True).code == "MODAL_BLOCKED"


@pytest.mark.parametrize("name", p.MuseProvider.models)
def test_muse_preview_is_inert(name, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=AssertionError))
    provider = p.MuseProvider()
    key = str(uuid4())
    preview = provider.preview(name, key)
    args = preview["argv"]
    assert name in args and key in args and "--json" in args
    assert not {"--yolo", "--disable-approval", "--disable-sandbox"} & set(args)
    assert args[args.index("--contributor-mode") + 1] == "off"
    assert not preview["executable"] and not provider.health().configured
    assert not provider.inspect_event('{"type":"run.usage","tokens":10}')["verified"]
    assert not provider.inspect_event('{"event":"success","result":"done"}')["verified"]
    with pytest.raises(ValueError):
        provider.preview(name, "untrusted")
    with pytest.raises(p.ProviderBlocked):
        provider.connect(name, None)
    with pytest.raises(p.ProviderBlocked):
        provider.quota()


def test_registry_and_default_model():
    registry = p.Registry(p.GoogleProvider(), p.LocalProvider(), p.MuseProvider())
    assert registry.resolve("gemini-helium-low").health().provider == "google"
    with pytest.raises(p.ProviderBlocked):
        registry.resolve("bogus")
    with pytest.raises(ValueError):
        p.Registry(p.MuseProvider(), p.MuseProvider())
    assert p.LocalProvider.classify_reply("send email") == "unknown"
    assert route_model_tier("跨窗口多步排错").tier == "complex"
    assert route_model_tier("跨窗口多步排错", "long_default").tier == "long_default"


@pytest.mark.parametrize("field,value", [
    ("usage_is_partial", True), ("tool_calls", [{"state": "ERROR"}]),
    ("ttfa_first_tool_ms", 0.0), ("ttfa_first_desktop_action_ms", 100),
    ("status", "TIMEOUT"), ("status", "PROCESS_CRASHED"),
])
def test_switch_cannot_replay_uncertain_delivery(field, value):
    turn = SimpleNamespace(tool_calls=[], ttfa_first_tool_ms=None, ttfa_first_desktop_action_ms=None,
                           status="NO_CAPACITY", usage_is_partial=False)
    assert p.safe_to_switch(turn, False)
    setattr(turn, field, value)
    assert not p.safe_to_switch(turn, True)


def test_session_reuse_and_switch():
    factory = Mock(side_effect=lambda model, callback: Mock(model=model))
    orch = SwiftDeskOrchestrator(start_kill_switch=False, session_factory=factory)
    try:
        old = orch._get_session("a")
        assert orch._get_session("a") is old
        assert orch._get_session("b") is not old
        old.close.assert_called_once()
        assert factory.call_count == 2
    finally:
        orch.close()


def test_snapshot_fallback_and_cancel(monkeypatch):
    monkeypatch.setattr(skill_engine, "_snapshot_keypad", lambda _: {"clearButton": 1, "num0Button": 2,
                                                                    "equalButton": 3})
    assert skill_engine._collect_calc_buttons(None)["equalButton"] == 3
    monkeypatch.setattr(skill_engine, "is_kill_switch_active", lambda: True)
    assert not skill_engine._collect_calc_buttons(None)


@pytest.mark.parametrize("verb,action", [(v, a) for v, a in office.ACTIONS.items() if a != "compare"])
def test_office_local_verified(case, verb, action):
    session = Mock(side_effect=AssertionError("no cloud"))
    orch = SwiftDeskOrchestrator(start_kill_switch=False, session_factory=session)
    try:
        with override_desktop_probe_for_test(desktop):
            outcome = orch.run_task(f"办公沙盒「采购」{verb}")
            assert outcome.success and outcome.model_used == "none"
            assert check_result(action, outcome.response, case)
            assert not orch.run_task("办公沙盒「采购」未知操作").success
            assert not orch.run_task(f"办公沙盒「采购」{verb}", allow_l0=False).success
        session.assert_not_called()
    finally:
        orch.close()


def test_resume_after_partial_copy_and_refuse_changed_set(case):
    copies = case / "归档"

    def interrupt():
        if list(copies.glob("*/001_*")):
            raise InterruptedError

    with pytest.raises(InterruptedError):
        office.run_case("采购", "archive", interrupt, lambda _: None)
    first, = copies.glob("*/*")
    timestamp = first.stat().st_mtime_ns
    result = office.run_case("采购", "archive", lambda: None, lambda _: None)
    assert "本次新建 4 份" in result
    assert first.stat().st_mtime_ns == timestamp
    (case / "新增.txt").write_text("new")
    with pytest.raises(FileExistsError):
        office.run_case("采购", "archive", lambda: None, lambda _: None)
    assert len(list(copies.glob("*/*"))) == 5


def test_office_no_overwrite(case):
    dest = case / "汇总.docx"
    dest.write_bytes(b"original")
    from zipfile import BadZipFile
    with pytest.raises(BadZipFile):
        office.run_case("采购", "report", lambda: None, lambda _: None)
    assert dest.read_bytes() == b"original"


@pytest.mark.parametrize("name", ["..", "a/b", "x:y", "CON", "NUL", "file."])
def test_reject_unsafe_case_names(case, name):
    with pytest.raises(ValueError):
        office.run_case(name, "inventory", lambda: None, lambda _: None)


def test_excel_formula_is_never_treated_as_amount(case):
    import openpyxl
    path = case / "明细.xlsx"
    book = openpyxl.load_workbook(path)
    book.active["B3"] = "=2+2"
    book.save(path)
    book.close()
    with pytest.raises(ValueError):
        office.run_case("采购", "report", lambda: None, lambda _: None)
    assert not (case / "汇总.docx").exists()


def test_experience_keeps_only_known_actions():
    from src.ui.desktop_client import SwiftDeskRuntimeController
    data = SimpleNamespace(success=True, step_logs=[dict(action="read_control", ok=True, value="secret"),
                                                     dict(action="secret", ok=True)])
    record = dict(verified_actions=experience.trace(data), executed_mode="l0_hot", success=True,
                  wall_ms=12, prompt="secret", response="secret", skill_revision="v1")
    public = SwiftDeskRuntimeController._history_metadata(record)
    assert "secret" not in json.dumps(public) and public["verified_actions"] == ["read_control"]
    failed = dict(public, success=False)
    score = experience.quality([failed, failed] + [public]*3, "v1")
    assert score["needs_review"] and score["frequent"] and score["median_ms"] == 12
    assert not experience.quality([failed]*3, "v2")["needs_review"]


def test_scratch_dialog_must_match_verified_owner(monkeypatch):
    from scripts import run_phase3_iter2_gates as gates
    st = dict(desktop(), fg_class="#32770", fg_proc="notepad.exe", fg_visible=True, fg_cloaked=0)
    owner = SimpleNamespace(pid=81, is_running=lambda: True)
    def process_id(hwnd, pid):
        pid._obj.value = 81
    monkeypatch.setattr(gates.ctypes.windll.user32, "GetWindowThreadProcessId", process_id)
    monkeypatch.setattr(gates, "get_stuck_modifiers", lambda: [])
    with override_desktop_probe_for_test(lambda: st):
        assert gates.scratch_dialog_ready(123, owner)
        assert not check_desktop_input_safe(123, True).allowed
        assert not gates.scratch_dialog_ready(321, owner)
        for field, invalid in (("fg_visible", False), ("fg_cloaked", 1),
                               ("fg_proc", "other.exe"), ("locked", True)):
            prev, st[field] = st[field], invalid
            assert not gates.scratch_dialog_ready(123, owner)
            st[field] = prev
        owner.pid = 12
        assert not gates.scratch_dialog_ready(123, owner)
