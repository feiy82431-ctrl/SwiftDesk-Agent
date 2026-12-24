"""Regressions found by the live desktop validation run. No real desktop operations."""
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from scripts import run_phase3_iter2_gates as gates
from src.common import process_isolation as iso
from src.host import agy_session as agy
from src.skills import skill_engine as engine


def test_helper_isolation_checks_all_threads(monkeypatch):
    proc = Mock(pid=17)
    proc.create_time.return_value = 99.0
    proc.num_threads.return_value = 2
    monkeypatch.setenv(iso._LEASE, "17@99.0|32")
    states = {"31": "Suspended", "32": "Executive"}
    monkeypatch.setattr(iso, "_thread_states", lambda _: states)
    assert iso._paused_here(proc)
    states["32"] = "Runnable"
    assert not iso._paused_here(proc)
    states["32"] = "Suspended"
    assert iso._paused_here(proc)
    proc.create_time.return_value = 100.0
    assert not iso._paused_here(proc)


def test_exception_restores_exact_helper(monkeypatch):
    monkeypatch.delenv(iso._LEASE, raising=False)
    proc = Mock(pid=17)
    proc.is_running.return_value = True
    sample = ("17@99.0", "1@90.0", 1024, 1024)
    with patch.object(iso.psutil, "Process", return_value=proc), \
            patch.object(iso, "_idle_sample", return_value=sample), \
            patch.object(iso, "_thread_states", return_value={"10": "UserRequest"}), \
            patch.object(iso, "_paused_here", return_value=True), \
            patch.object(iso, "find_conflicting_processes", side_effect=[
                [{"pid":17, "name":iso._HELPER}], []]), patch.object(iso.time, "sleep"):
        with pytest.raises(ValueError):
            with iso.exclusive_test_desktop():
                assert os.environ[iso._LEASE] == "17@99.0|"
                raise ValueError("test interrupted")
    proc.suspend.assert_called_once()
    proc.resume.assert_called_once()
    assert iso._LEASE not in os.environ


def test_active_helper_must_not_be_suspended(monkeypatch):
    monkeypatch.delenv(iso._LEASE, raising=False)
    proc = Mock(pid=17)
    with patch.object(iso.psutil, "Process", return_value=proc), \
            patch.object(iso, "_idle_sample", side_effect=[("17", 1), ("17", 2)]), \
            patch.object(iso, "_thread_states", return_value={"10":"UserRequest"}), \
            patch.object(iso, "find_conflicting_processes", return_value=[
                {"pid":17, "name":iso._HELPER}]), patch.object(iso.time, "sleep"):
        with pytest.raises(RuntimeError, match="Active desktop"):
            with iso.exclusive_test_desktop():
                pytest.fail("Must not take over a busy desktop")
    proc.suspend.assert_not_called()
    proc.resume.assert_not_called()


def test_only_wait_for_uncloaking_the_same_hwnd():
    def decision(hwnd, allowed=False, code="UNCERTAIN_FOCUS_BLOCKED"):
        return SimpleNamespace(probe={"fg_hwnd_int":hwnd}, allowed=allowed, code=code)

    with patch.object(engine, "check_desktop_input_safe", side_effect=[
            decision(4), decision(4, True), decision(55), decision(4, code="LOCKSCREEN_BLOCKED")]), \
            patch.object(engine, "wait_kill_switch_ms", return_value=False) as wait, \
            patch.object(engine, "focus_hwnd") as focus:
        assert engine._wait_for_focus(4, lambda: False)
        assert not engine._wait_for_focus(4, lambda: False)
        assert not engine._wait_for_focus(4, lambda: False)
        assert not engine._wait_for_focus(4, lambda: True)
        wait.assert_called_once()
        focus.assert_not_called()


def test_readback_refuses_foreign_window_or_process(monkeypatch):
    import uiautomation as auto
    probe = dict(fg_hwnd_int=42, fg_class="ApplicationFrameWindow", fg_proc="other.exe", fg_title="计算器")
    allowed = SimpleNamespace(allowed=True, probe=probe)
    with patch.object(gates, "check_desktop_input_safe", return_value=allowed), \
            patch.object(auto, "ControlFromHandle") as bind, \
            patch.object(gates.psutil, "Process") as process:
        assert gates._read_gate_control() is None
        bind.assert_not_called()
        probe["fg_proc"] = "ApplicationFrameHost.exe"
        process.return_value.name.return_value = "other.exe"
        ctrl = bind.return_value.Control.return_value
        ctrl.Name = "显示为 1,030"
        assert gates._read_gate_control() is None
        process.return_value.name.return_value = "CalculatorApp.exe"
        assert gates._read_gate_control() == "1030"


def test_login_failure_is_distinct_and_does_not_echo_cli_output():
    result = SimpleNamespace(returncode=1, stdout="", stderr="Please sign in to view account usage. private")
    with patch.object(agy.subprocess, "run", return_value=result):
        with pytest.raises(agy.AgyLoginRequired) as exc:
            agy.enforce_quota_guard()
    assert "private" not in str(exc.value)
    assert "--no-server" in agy.AgySession()._build_cmd()


def test_foreign_io_trips_private_stop_event(monkeypatch):
    from src.safety import kill_switch
    import threading
    monkeypatch.setenv("SWIFTDESK_EVENT_NAMESPACE", kill_switch._namespace)
    assert kill_switch._namespace
    proc = Mock(pid=17)
    proc.io_counters.return_value = SimpleNamespace(read_count=3, write_count=2)
    proc.create_time.return_value = 99.0
    stop = threading.Event()
    with patch.object(iso.psutil, "Process", return_value=proc), \
            patch.object(iso, "_idle_sample", return_value=("17@99.0", "1@90.0", 3, 2)), \
            patch.object(iso, "find_conflicting_processes", return_value=[
                {"pid":17, "name":iso._HELPER}]), patch.object(iso.time, "sleep"), \
            patch.object(kill_switch, "set_global_kill_switch", side_effect=stop.set):
        with pytest.raises(RuntimeError, match="Competing"):
            with iso.monitor_test_desktop() as verify:
                verify()
                proc.io_counters.return_value = SimpleNamespace(read_count=4, write_count=2)
                assert stop.wait(2)
    proc.suspend.assert_not_called()
    proc.terminate.assert_not_called()


def test_login_resume_refuses_wrong_signature(tmp_path, monkeypatch):
    import json
    from scripts import login_agy
    run_id = "step2_20260102_030405_11111111"
    monkeypatch.setattr(login_agy, "LOGS_DIR", tmp_path)
    (tmp_path / (run_id + "_manifest.json")).write_text(
        json.dumps({"signature": {}, "halt_reason": "AGY_LOGIN_REQUIRED"}), encoding="utf-8")
    with patch.object(gates, "hashes", return_value={"code_hash": "changed"}), \
            patch.object(login_agy.subprocess, "run") as run:
        with pytest.raises(RuntimeError, match="版本"):
            login_agy.resume_gates(run_id)
        with pytest.raises(ValueError):
            login_agy.resume_gates("../outside")
        run.assert_not_called()


def test_active_core_teardown_waits_for_real_ack_and_does_not_invent_one(monkeypatch):
    import struct
    import threading
    from src.safety import kill_switch as ks
    import time
    memory = bytearray(ks.TRACE_SHM_SIZE)
    monkeypatch.setattr(ks, "_get_shm", lambda: memory)
    ks._shm_write_str(128, "unicode_send")
    ks._shm_write_i64(0, time.perf_counter_ns() - 60_000_000)
    assert not ks.wait_for_core_stop_before_teardown()
    assert struct.unpack_from("<q", memory, 224)[0] == 0
    def reader():
        time.sleep(0.006)
        struct.pack_into("<q", memory, 224, time.perf_counter_ns())
    ks._shm_write_i64(0, time.perf_counter_ns())
    t = threading.Thread(target=reader)
    t.start()
    try:
        assert ks.wait_for_core_stop_before_teardown()
        assert struct.unpack_from("<q", memory, 224)[0] > 0
    finally:
        t.join()


def test_cancel_publishes_stop_before_session_cleanup():
    from src.orchestrator import SwiftDeskOrchestrator
    orch = SwiftDeskOrchestrator(start_kill_switch=False)
    seen = []
    orch._require_guard = True
    try:
        with patch.object(orch.kill_switch, "trigger",
                          side_effect=lambda **kw: seen.append(orch._cancel_ev.is_set())):
            orch.cancel_current()
        assert seen == [False] and orch._cancel_ev.is_set()
    finally:
        orch._require_guard = False
        orch.close()


def test_mcp_workspace_stops_at_own_repo_root(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(agy, "CACHE_DIR", tmp_path)
    target = agy.desktop_workspace()
    top = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=target,
                                  text=True, encoding="utf-8").strip()
    from pathlib import Path
    assert target == Path(top)
    assert target == agy.desktop_workspace()
    (target / ".agents/hooks.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError):
        agy.desktop_workspace()


def test_readback_wording_stays_local_only_for_exact_arithmetic():
    calc = engine.L0SkillEngine()
    prompt = "打开 Windows 计算器，计算 43 * 17 + 6，核对计算器显示结果并返回最终数值。"
    assert calc.match(prompt).skill_id == "calc_expression"
    assert not calc.match(prompt + "再打开浏览器")
    assert not calc.match("打开计算器计算 7+3，并发送给好友")


def test_gate_http_rejects_non_loopback_before_connecting():
    for url in ("http://example.com:80/health","http://127.0.0.1:81@other.invalid/","https://127.0.0.1:80/a"):
        with pytest.raises(ValueError):
            gates._http_json(url)


def test_settings_aliases_only_open_cursor_page():
    from src.mcp.swiftdesk_core_mcp import _launch_spec
    uri = "ms-settings:easeofaccess-cursor"
    for target in ("设置", "Settings", uri):
        for args in ("", uri):
            assert _launch_spec(target, args) == (uri, [])
        with pytest.raises(ValueError):
            _launch_spec(target, "ms-settings:privacy")
    with pytest.raises(ValueError):
        _launch_spec("ms-settings:", "")


def test_settings_cleanup_requires_identity_and_unchanged_toggle(monkeypatch):
    seen = []
    monkeypatch.setattr(gates, "_read_gate_control", lambda **kw: seen.append(kw) or None)
    with pytest.raises(RuntimeError, match="ownership"):
        gates.close_verified_settings(123, 0, 43)
    assert seen == [dict(settings=True, created_after=43)]
    monkeypatch.setattr(gates, "_read_gate_control", lambda **kw: 1)
    with pytest.raises(RuntimeError, match="ownership"):
        gates.close_verified_settings(123, 0, 43)
