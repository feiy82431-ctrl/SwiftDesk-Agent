"""Regression tests run without global hotkeys, any model call, or real OS input."""
from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
import weakref

import psutil
import pytest
import yaml

from benchmarks.run_suite import RunCheckpoint, make_trial_key
from scripts.run_phase3_iter2_gates import preflight, stop_evidence, wait_for_task
from src.common import paths
from src.common.dpi import is_per_monitor_v2
from src.common.process_isolation import suspend_conflicting_engines
from src.host import agy_session as agy
from src.mcp import swiftdesk_core_mcp as core
from src.orchestrator import SwiftDeskOrchestrator
from src.safety import kill_switch as ks, resources
from src.safety.desktop_guard import (ReversibleKeepAwake, override_desktop_probe_for_test,
                                      session_is_unlocked, WTS_SESSIONSTATE_UNLOCK)
from src.skills import skill_engine as engine, verified_io as io
from src.skills.skill_draft import (generate_skill_draft_from_history, save_validated_skill_draft,
                                    validate_skill_draft_yaml)
from src.ui.desktop_client import SwiftDeskRuntimeController, SwiftDeskOverlayApp
from src.ui.private_runtime import private_json
from src.verifiers.task_results import verifier_for

UNLOCKED = lambda: {"locked":False, "reasons":[], "fg_hwnd_int":42,
                    "fg_proc":"Notepad.exe", "fg_title":"test", "avail_ram_mb":999}


def until(fn, timeout=3):
    end = time.monotonic() + timeout
    while not fn():
        if time.monotonic() >= end:
            raise AssertionError("deadline")
        time.sleep(0.002)


@pytest.fixture
def controller(tmp_path):
    with override_desktop_probe_for_test(UNLOCKED):
        ctrl = SwiftDeskRuntimeController(start_kill_switch=False, history_file=tmp_path / "history.jsonl",
                                          session_factory=Mock(side_effect=AssertionError("model forbidden")))
        try:
            yield ctrl
        finally:
            ctrl.close()


def test_cancellation_before_worker_start_100_generations(controller, monkeypatch):
    ctrl = controller
    push = ctrl._push_step
    ids = set()

    def interrupt(step):
        push(step)
        if step["stage"] == "submitted":
            assert ctrl.cancel()["ok"]
            assert not ctrl.reset_kill_switch_state()["ok"]

    monkeypatch.setattr(ctrl, "_push_step", interrupt)
    with patch.object(ctrl.orchestrator.l0, "execute_prompt", side_effect=AssertionError()) as action:
        for i in range(100):
            sub = ctrl.submit_task(f"打开计算器计算 {i}+1")
            assert sub["ok"] and sub["task_id"] not in ids
            ids.add(sub["task_id"])
            until(lambda: ctrl._state == "idle")
            assert ctrl._last_outcome["task_id"] == sub["task_id"]
            assert ctrl._last_outcome["executed_mode"] == "cancelled"
            assert ctrl._last_outcome["guard_ready"] is True
        action.assert_not_called()
    ctrl.orchestrator._session_factory.assert_not_called()
    assert len(ctrl.get_history()) == 60
    monkeypatch.setattr(ctrl, "_push_step", push)
    ctrl.submit_task("没有对应模板", local_only=True)
    until(lambda: ctrl._state == "idle")
    assert ctrl._last_outcome["executed_mode"] == "l0_miss"


def test_cancel_and_pause_wait_for_checkpoint(controller, monkeypatch):
    ctrl = controller
    gate = threading.Event()
    active = threading.Event()
    def execute(_):
        active.set()
        gate.wait(2)
        assert not ctrl.orchestrator.l0.checkpoint()
        return engine.SkillExecutionResult(True, "test", False, aborted=True)
    monkeypatch.setattr(ctrl.orchestrator.l0, "execute_prompt", execute)
    assert ctrl.submit_task("第一项")["ok"] and active.wait(1)
    assert ctrl.pause()["state"] == "pausing"
    assert not ctrl.submit_task("不应抢占")["ok"]
    assert not ctrl.reset_kill_switch_state()["ok"]
    gate.set()
    until(lambda: ctrl._state == "paused")
    ctrl.cancel()
    until(lambda: ctrl._state == "idle")
    assert ctrl._last_outcome["executed_mode"] == "cancelled"


def test_l0_unknown_effect_never_enters_model(controller):
    incomplete = engine.SkillExecutionResult(True, "test", False, attempted_effects=[{"step":1}])
    with patch.object(controller.orchestrator.l0, "execute_prompt", return_value=incomplete):
        out = controller.orchestrator.run_task("本地操作")
    assert not out.success and out.mode == "l0_hot"
    controller.orchestrator._session_factory.assert_not_called()


def test_approval_expiry_reentry_and_double_decision(controller):
    ctrl = controller
    assert not ctrl._handle_approval_request({"request_id":"old", "deadline":time.monotonic()-1})
    outcomes = []
    wait = threading.Thread(target=lambda: outcomes.append(ctrl._handle_approval_request(
        {"request_id":"one", "timeout_s":1.0})))
    wait.start()
    until(lambda: ctrl.approval_active("one"))
    assert not ctrl._handle_approval_request({"request_id":"two", "timeout_s":0.1})
    assert not ctrl.resolve_approval("old", True)
    assert not ctrl.resolve_approval("one", "false")
    assert ctrl.resolve_approval("one", False)
    assert not ctrl.resolve_approval("one", True)
    wait.join(2)
    assert outcomes == [False]
    assert not ctrl._handle_approval_request({"request_id":"late", "timeout_s":0.015})
    assert not ctrl.resolve_approval("late", True)


def test_cancel_pending_approval_and_redacted_history(controller):
    prompt = "确认支付 测试文本" + "密" * 400
    ctrl = controller
    ctrl.submit_task(prompt, pre_check_high_risk=False)
    until(lambda: ctrl._pending_approval is not None)
    req = ctrl._pending_approval
    assert req["action_summary"] == prompt
    ctrl.cancel()
    until(lambda: ctrl._state == "idle")
    assert not ctrl.resolve_approval(req["request_id"], True)
    assert ctrl._last_outcome["executed_mode"] == "cancelled"
    assert ctrl._history[0]["prompt"] == prompt
    item = json.loads(ctrl.history_file.read_text("utf-8"))
    assert {"prompt", "response", "approval", "active_window"}.isdisjoint(item)
    ctrl.orchestrator._session_factory.assert_not_called()


def test_timeout_and_low_ram_interrupt_before_dispatch(controller, monkeypatch):
    monkeypatch.setattr(resources, "available_mb", lambda: 499.999)
    out = controller.orchestrator.run_task("打开计算器计算 1+2")
    assert not out.success and out.response == "low_ram"
    monkeypatch.setattr(resources, "available_mb", lambda: 500.0)
    with resources.TaskBudget(0.06, controller.orchestrator.cancel_current, lambda: True) as guard:
        assert guard.minimum == 500
        assert controller.orchestrator._cancel_ev.wait(1)
        assert guard.reason == "timeout"
    assert controller.orchestrator.reset_after_abort()


def test_guard_stops_when_watchdog_exits():
    stopped = threading.Event()
    running = threading.Event()
    running.set()
    with resources.TaskBudget(2, stopped.set, running.is_set) as budget:
        running.clear()
        assert stopped.wait(1)
    assert budget.reason == "watchdog_unavailable"


@pytest.mark.parametrize(("hour","week"), [(None,1),(1,None),(float("nan"),1),(1,float("inf")),
                                           (-1,1),(True,1),(0.1499,1),(1,0.1999),(1,1.01)])
def test_quota_rejects_uncertainty_and_below_threshold(hour, week):
    with patch.object(agy, "query_agy_usage", return_value={"gemini_5h":hour,"gemini_weekly":week}):
        with pytest.raises(agy.QuotaThresholdExceeded):
            agy.enforce_quota_guard()


def test_no_implicit_full_quota_and_safe_command():
    incoming = {"command":{"data":{"groups":[{"buckets":[{"id":"gemini-5h"}]}]}}}
    with patch.object(agy.subprocess, "run", return_value=SimpleNamespace(
            stdout=json.dumps(incoming), returncode=0)):
        assert agy.query_agy_usage()["gemini_5h"] is None
    with patch.object(agy, "query_agy_usage", return_value={"gemini_5h":.15,"gemini_weekly":.20}):
        assert agy.enforce_quota_guard()["gemini_5h"] == .15
    cmd = agy.AgySession()._build_cmd()
    assert "--dangerously-skip-permissions" not in cmd
    settings = json.loads(Path(cmd[cmd.index("--settings")+1]).read_text("utf-8"))
    assert settings["useG1Credits"] is False and settings["toolPermission"] == "request-review"
    with pytest.raises(ValueError):
        agy.AgySession(skip_permissions=True)._build_cmd()


def test_cancel_before_send_and_broken_pipe_not_replayed():
    stop = threading.Event()
    stop.set()
    sess = agy.AgySession()
    with patch.object(agy, "enforce_quota_guard") as quota, patch.object(sess, "start") as start:
        with pytest.raises(InterruptedError):
            sess.send_turn("test", cancel_event=stop)
        quota.assert_not_called()
        start.assert_not_called()
        stop.clear()
        quota.side_effect = stop.set
        with pytest.raises(InterruptedError):
            sess.send_turn("test", cancel_event=stop)
        start.assert_not_called()
    sess._proc = Mock(pid=12345)
    sess._proc.poll.return_value = None
    sess._proc.stdin.flush.side_effect = BrokenPipeError()
    with patch.object(agy, "enforce_quota_guard"), patch.object(sess, "reset_session") as reset, \
            patch.object(agy, "sample_disaggregated_memory", return_value=(0, agy.MemoryBreakdown())):
        with pytest.raises(RuntimeError, match="禁止自动重发"):
            sess.send_turn("test")
        assert sess._proc.stdin.write.call_count == 1
        reset.assert_called_once()


def test_late_stdout_and_eof_stay_in_old_generation():
    sess = agy.AgySession()
    old = queue.Queue()
    sess._read_stdout_loop(SimpleNamespace(stdout=['{"event":"old"}\n']), old)
    assert old.get_nowait() == {"event":"old"} and old.get_nowait() is None
    assert sess._stdout_q.empty()


def test_isolated_cache_and_settings_paths():
    old = os.environ.copy()
    env = paths.get_agy_env()
    for key in ("TEMP","TMP","HOME","APPDATA","LOCALAPPDATA","XDG_CACHE_HOME","USERPROFILE",
                "PYTHONPYCACHEPREFIX","HF_HOME","PLAYWRIGHT_BROWSERS_PATH","CARGO_TARGET_DIR"):
        assert Path(env[key]).resolve().is_relative_to(paths.CACHE_DIR)
    assert os.environ == old


def test_readonly_preflight_and_no_foreign_trim():
    with patch("src.common.process_isolation.find_conflicting_processes",return_value=[{"name":"other"}]), \
            patch.object(psutil.Process, "terminate") as kill:
        with pytest.raises(RuntimeError, match="其他桌面引擎"):
            suspend_conflicting_engines()
        kill.assert_not_called()
    with patch.object(psutil, "process_iter", side_effect=AssertionError("no global scan")):
        assert agy.trim_swiftdesk_working_sets(None, include_host=False)["pids_considered"] == 0
    with patch.object(core, "list_visible_windows", return_value=[
            {"process_name":"msedge.exe","pid":1,"hwnd":42},{"process_name":"chrome.exe","pid":2,"hwnd":43}]), \
            patch.object(core._user32, "PostMessageW") as close:
        assert core.reclaim_light_edge_processes()["closed_windows"] == 0
        close.assert_not_called()


def test_real_com_worker_timeout_and_event_drain():
    ex = core._InterruptibleUIAExecutor(pool_size=1)
    release = threading.Event()
    try:
        ex.warmup()
        assert ex.run(lambda a: release.wait(3), timeout_ms=25)[0] == "timeout"
        assert not ex.drain()
        assert ex.run(lambda a: 42)[0] == "error"
        release.set()
        assert ex.drain(2)
        for i in range(100):
            assert ex.run(lambda a: i) == ("ok", i)
    finally:
        release.set()
        assert ex.close()
    assert ex.run(lambda a: 42)[0] == "error"


def test_hidden_tk_dpi_tray_snapshot_no_hooks(tmp_path):
    with patch.object(ks.KillSwitchDaemon, "start", return_value=True):
        ui = SwiftDeskOverlayApp(enable_tray=False, hotkey_preset="off",
                                 runtime_ipc_file=str(tmp_path / "dummy.json"))
    try:
        ui.root.update_idletasks()
        assert ui.root.state() == "withdrawn" and is_per_monitor_v2(ui.root.winfo_id())
        assert ui.root.winfo_reqwidth() <= ui.root.winfo_screenwidth()
        from src.host.model_router import route_model_tier
        assert ui.mode_var.get() == ui._tray_state_provider()["mode"] == "long_default"
        assert route_model_tier("打开计算器计算 99+1", ui.controller.selected_mode).model == "gemini-helium-low"
        assert ui.l0_var.get()
        ui.mode_var.set("complex")
        result = []
        worker = threading.Thread(target=lambda: result.append(ui._tray_state_provider()["mode"]))
        worker.start()
        worker.join(0.5)
        assert result == ["complex"]
        for i in range(520):
            ui._append_log(str(i))
        assert int(ui.step_text.index("end-1c").split(".")[0]) <= 500
    finally:
        ui.root.destroy()
        ui.controller.close()


def test_private_descriptor_and_owner_protected_acl(tmp_path):
    dest = tmp_path / "descriptor.json"
    for i in range(3):
        private_json(dest, {"test":i})
        assert json.loads(dest.read_text("utf-8")) == {"test":i}
    result = subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",
                             "[System.IO.File]::GetAccessControl($env:SD_TEST_PATH).GetSecurityDescriptorSddlForm([System.Security.AccessControl.AccessControlSections]::Access)"],
                            env={**os.environ, "SD_TEST_PATH":str(dest)}, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0
    assert result.stdout.strip().endswith("D:P(A;;FA;;;OW)(A;;FA;;;SY)")


def test_wts_unknown_is_not_unlocked_and_no_keepawake_retention():
    unlocked = dict(level=1, session_flags=WTS_SESSIONSTATE_UNLOCK, session_state=0)
    assert session_is_unlocked(unlocked)
    for bad in (None, {}, dict(unlocked, level=2), dict(unlocked, session_state=1), dict(unlocked, session_flags=-1)):
        assert not session_is_unlocked(bad)
    refs = []
    for _ in range(50):
        with ReversibleKeepAwake() as guard:
            refs.append(weakref.ref(guard))
        del guard
    gc.collect()
    assert not any(r() for r in refs)


def test_sandbox_real_publish_no_overwrite_and_cancel():
    import tempfile
    assert paths.SANDBOX_DIR.resolve() == paths.SANDBOX_DIR
    with tempfile.TemporaryDirectory(prefix="step2-", dir=paths.SANDBOX_DIR) as folder:
        base = Path(folder)
        dst = base / "测试文件.txt"
        body = "含中文 空格  空格\n结果：1,040。"
        io.publish_new_text(dst, body, lambda: False)
        assert dst.read_bytes() == body.encode("utf-8")
        with pytest.raises(FileExistsError):
            io.publish_new_text(dst, "覆盖", lambda:False)
        assert dst.read_bytes() == body.encode("utf-8")
        cancel = iter((False, True))
        with pytest.raises(InterruptedError):
            io.publish_new_text(base/"cancel.txt", body, lambda:next(cancel))
        assert list(base.iterdir()) == [dst]
        for bad in (paths.ROOT_DIR/"no.txt", base/"a.bin", base/"a:other.txt", Path("a.txt")):
            with pytest.raises(ValueError):
                io.sandbox_text(bad, new=True)
        raced = base/"竞态.txt"
        def competitor():
            if not raced.exists() and any(base.glob(".sd-*.tmp")):
                raced.write_bytes(b"untouched")
            return False
        with pytest.raises(FileExistsError):
            io.publish_new_text(raced, "new", competitor)
        assert raced.read_bytes() == b"untouched"


def test_complete_match_and_nested_templates_are_single_pass():
    e = engine.L0SkillEngine()
    prompt = "打开记事本并输入以下中文段落：「  空格   {expr}  」"
    match = e.match(prompt)
    assert match.slots["text"] == "  空格   {expr}  "
    assert engine._render_template("{text}", dict(match.slots,expr="no")) == match.slots["text"]
    assert e.match("不要打开计算器计算 99+1") is None
    assert e.match("打开计算器计算 99+1，之后还要做其他事") is None
    assert e.match("从记事本文件 D:\\SwiftDeskExample\\sandbox_test\\任意 文件.txt 读取算式，"
                   "用计算器计算结果后写回记事本并保存至 D:\\SwiftDeskExample\\sandbox_test\\新结果.txt")
    assert io.matches_document("  内容\r\n", "  内容")
    assert not io.matches_document("内容内容", "内容")
    assert not io.matches_document(None, "")
    assert not io.matches_document("内容", " 内容")


@pytest.mark.parametrize(("expression","value"),[("125 * 8 + 45 - 15","1,030"),("1+2*3","7"),
                                                ("0.1 + 0.2","0.3"),("1-3","−2"),("2.4÷2×3","3.6")])
def test_arithmetic_exact_verification(expression, value):
    assert io.matches_result(value, expression)
    assert not io.matches_result("999.875", expression)
    assert not io.matches_result("未知" + value, expression)
    assert not io.matches_result(value, "1/0")
    assert not io.matches_result(value, "0.1+0.2附带其他指令")


def test_source_and_destination_validation_precede_launch(tmp_path,monkeypatch):
    monkeypatch.setattr(io, "SANDBOX_DIR", tmp_path)
    src, dst = tmp_path / "算式.txt", tmp_path / "输出.txt"
    src.write_text("36*25+140",encoding="utf-8")
    dst.write_text("请保留",encoding="utf-8")
    with patch.object(engine,"tool_app_control") as launch:
        res = engine.L0SkillEngine().execute_prompt(
            f"从记事本文件 {src} 读取算式，用计算器计算结果后写回记事本并保存至 {dst}")
    assert res.aborted and res.failed_step == 0 and "已存在" in res.failure_reason
    launch.assert_not_called()
    assert dst.read_text("utf-8") == "请保留"


def test_no_clipboard_write_or_second_attempt_if_effect_unknown(monkeypatch):
    monkeypatch.setattr(core, "_focus_handle", lambda:42)
    with override_desktop_probe_for_test(UNLOCKED), patch.object(core, "_send_unicode_text") as send, \
            patch.object(core._UIA_EXEC, "run", return_value=("ok", ((42,), "保留", "RichEditD2DPT"))) as run:
        assert core.tool_input_chinese_text("中文",clear_existing=True)["code"] == "NONEMPTY_EDITOR_PROTECTED"
        assert core.tool_input_chinese_text("中文",expected_control=(55,))["code"] == "UNCERTAIN_FOCUS_BLOCKED"
        run.side_effect = [("ok", ((42,), "", "Edit")), ("timeout",None)]
        out = core.tool_input_chinese_text("中文")
        assert out["code"] == "EFFECT_UNKNOWN" and out["uncertain"] and out["attempts"] == 1
        assert run.call_args.kwargs["com_retries"] == 0
        send.assert_not_called()


def test_chinese_unicode_exact_readback(monkeypatch):
    monkeypatch.setattr(core,"_focus_handle",lambda:42)
    empty, full = ("ok", ((42,), "", "Edit")), ("ok", ((42,), "你好！", "Edit"))
    with override_desktop_probe_for_test(UNLOCKED), patch.object(core, "_send_unicode_text",return_value=(3,False)) as send, \
            patch.object(core._UIA_EXEC,"run", side_effect=[empty,empty,full]):
        out = core.tool_input_chinese_text("你好！",strategy="clipboard")
        assert out["verified"] and out["strategy_used"] == "sendinput_unicode"
        send.assert_called_once()


def test_calc_invoke_error_no_click_fallback():
    e = engine.L0SkillEngine()
    match = e.match("打开计算器计算 2+3")
    btn = Mock()
    btn.GetPattern.return_value.Invoke.side_effect = RuntimeError("uncertain")
    with override_desktop_probe_for_test(UNLOCKED), \
            patch.object(engine,"tool_app_control",return_value={"ok":True, "window":{"hwnd":42}}), \
            patch.object(engine,"_find_uia_window",return_value=SimpleNamespace(NativeWindowHandle=42)), \
            patch.object(engine,"_collect_calc_buttons",return_value={}), \
            patch.object(engine,"_find_uia_control",return_value=btn), \
            patch.object(engine,"focus_hwnd",return_value=True):
        result = e.execute_skill(match)
    assert not result.success and "uncertain" in result.failure_reason
    btn.GetPattern.return_value.Invoke.assert_called_once()
    btn.Click.assert_not_called()


def test_draft_errors_disabled_no_overwrite(tmp_path):
    for item in ({"success":False,"prompt":"打开计算器计算 3+4"},{"success":True,"prompt":"没有模板"}):
        with pytest.raises(ValueError):
            generate_skill_draft_from_history(item)
    body = generate_skill_draft_from_history({"success":True,"prompt":"打开记事本并输入以下中文段落：「测试   内容」"})
    ok, val, path = save_validated_skill_draft(body, skills_dir=tmp_path)
    assert ok and not val.parsed["enabled"] and path.is_file()
    assert not save_validated_skill_draft(body, skills_dir=tmp_path)[0]
    bad = yaml.safe_load(body)
    del next(s for s in bad["steps"] if s["action"]=="input_chinese")["anchor"]
    assert not validate_skill_draft_yaml(yaml.safe_dump(bad)).valid


def test_cloud_readback_ignores_unverified_claims():
    import src.verifiers.task_results as results
    verify = verifier_for("打开 Windows 计算器，计算 125 * 8 + 45 - 15，核对计算器显示结果并返回最终数值。")
    assert verifier_for("未知任务") is None
    with override_desktop_probe_for_test(UNLOCKED), patch.object(results,"_find_uia_window",return_value=True), \
            patch.object(results,"_find_uia_control",return_value=True), \
            patch.object(results,"_read_control_text",side_effect=["显示为 1029","显示为 1,030"]):
        assert verify("成功 1030")[0] is False
        assert verify("成功 1030")[0] is True


def test_checkpoint_journal_failure_duplicate_and_corruption():
    code = "123456abcdef"
    ck = RunCheckpoint("private_run", code)
    key = make_trial_key(code,"local","step2","none","G2",1)
    row = {"trial_key":key,"task_id":"G2","success":False}
    ck.append_record(row)
    assert not ck.is_done(key)
    resumed = RunCheckpoint("private_run",code,resume=True)
    assert not resumed.is_done(key) and len(resumed.recorded_keys) == 1
    with pytest.raises(RuntimeError, match="Duplicate"):
        resumed.append_record(dict(row,success=True))
    with pytest.raises(FileExistsError):
        RunCheckpoint("private_run",code)
    with pytest.raises(ValueError):
        RunCheckpoint("../other",code)
    assert len(ck.load_all_records()) == 1
    with ck.jsonl_path.open("a") as fp:
        fp.write("incomplete")
    with pytest.raises(json.JSONDecodeError):
        RunCheckpoint("private_run", code, resume=True)


def test_stop_gate_requires_end_to_end_and_idle_matches_task():
    trace = dict(signal_ns=100,worker_ack_ns=1000,core_ack_ns=10000,release_done_ns=50000001,trigger_count=1,
                 active_stage_at_signal="unicode_send", post_signal_business_input_events=0,core_post_signal_events=0,
                 hook_observed_business_events_after_signal=0,hook_response_ms=0.002)
    assert stop_evidence(trace,1,[],True) == (True,50.0)
    for changes in [dict(release_done_ns=50000002),dict(worker_ack_ns=None),dict(core_ack_ns=None),
                    dict(active_stage_at_signal="idle"),dict(core_post_signal_events=1)]:
        assert not stop_evidence(dict(trace,**changes),1,[],True)[0]
    assert not stop_evidence(trace,1,[1],True)[0]
    with pytest.raises(RuntimeError,match="Task changed"):
        wait_for_task(lambda _: {"current_task_id":"other"},"mine")


def test_cross_process_latch_without_os_hooks_or_input():
    assert os.environ["SWIFTDESK_EVENT_NAMESPACE"].startswith("pytest")
    ks.reset_global_kill_switch()
    try:
        cmd = ("from src.safety.kill_switch import set_global_kill_switch; set_global_kill_switch()")
        child = subprocess.run([sys.executable, "-B", "-c",cmd],cwd=paths.ROOT_DIR, timeout=6)
        assert child.returncode == 0 and ks.is_kill_switch_active()
        fake = Mock()
        assert ks.try_emit_business_sendinput(fake,None,1,1) == (False,0)
        fake.SendInput.assert_not_called()
    finally:
        ks.reset_global_kill_switch()


def test_guard_stdio_with_real_local_subprocess():
    import io as streams
    from src.mcp.hcu_guard import serve
    # A tiny echo peer tests native pipe framing without launching a desktop engine.
    peer = subprocess.Popen([sys.executable, "-I", "-S", "-B", "-u", "-c",
                             "import sys\nfor line in sys.stdin.buffer: sys.stdout.buffer.write(line)"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    observe = {"jsonrpc":"2.0", "id":1, "method":"tools/call",
               "params":{"name":"AX","arguments":{"mode":"observe"}}}
    denied = {"jsonrpc":"2.0", "id":2, "method":"tools/call",
              "params":{"name":"GUI","arguments":{"actions":[{"type":"click"}]}}}
    incoming = streams.BytesIO(b"".join(json.dumps(o).encode() + b"\n" for o in (observe, denied)))
    outgoing = streams.BytesIO()
    with peer, override_desktop_probe_for_test(UNLOCKED):
        serve(peer,incoming,outgoing)
    messages = {obj["id"]:obj for obj in map(json.loads,outgoing.getvalue().splitlines())}
    assert messages[1] == observe
    assert messages[2]["error"]["code"] == -32001
    assert peer.returncode == 0


def test_hcu_foreground_and_runtime_contract():
    from src.mcp.hcu_guard import permitted
    def call(actions):
        return permitted({"method":"tools/call","params":{"name":"AX",
                         "arguments":{"mode":"act","actions":actions}}})
    click = {"type":"click","ref":"r3"}
    with override_desktop_probe_for_test(UNLOCKED):
        assert not call([click])
        assert call([{"type":"keypress","keys":["CTRL","N"]}])
        assert not call([{"type":"type","text":"中文"}])
    with override_desktop_probe_for_test(lambda:dict(UNLOCKED(),fg_proc="CalculatorApp.exe")):
        assert call([click, click])
        assert not call([click] * 65)
        assert not call([click,{"type":"activate"}])
    session = agy.AgySession()
    assert Path(session.cwd).is_relative_to(paths.ROOT_DIR)
    assert Path(session.cwd) != paths.ROOT_DIR
    session._build_cmd()


def test_tray_uses_auto_prompt_routing(controller, monkeypatch):
    from src.orchestrator import TaskOutcome
    from src.host.model_router import route_model_tier
    seen = []
    def route_only(prompt,mode,**kw):
        seen.append(route_model_tier(prompt,mode,kw.get("task_id")).tier)
        return TaskOutcome("test", False, "done",0)
    monkeypatch.setattr(controller.orchestrator,"run_task",route_only)
    controller.submit_task("打开计算器计算 99+1")
    until(lambda: controller._state == "idle")
    assert seen == ["short_pilot"]
    controller.selected_mode = "long_default"
    for options in ({}, {"mode": "short_pilot"}, {"mode": "auto"}):
        assert controller.submit_task("打开计算器计算 99+1", **options)["ok"]
        until(lambda: controller._state == "idle")
    assert seen == ["short_pilot", "long_default", "short_pilot", "short_pilot"]


def test_local_only_and_cloud_disabled_when_no_quota(controller):
    ctrl = controller
    ctrl.submit_task("不会匹配的普通指令",local_only=True)
    until(lambda: ctrl._state == "idle")
    assert ctrl._last_outcome["executed_mode"] == "l0_miss"
    ctrl.orchestrator._session_factory.assert_not_called()
    session = agy.AgySession()
    with patch.object(agy,"query_agy_usage",return_value={"gemini_5h":.14,"gemini_weekly":1}), \
            patch.object(session,"start") as start:
        with pytest.raises(agy.QuotaThresholdExceeded):
            session.send_turn("test")
        start.assert_not_called()


def test_cross_app_full_sequence_with_simulated_uia_and_real_publish(monkeypatch,tmp_path):
    """Exercise the actual YAML, bindings, result check, tab change and file commit."""
    monkeypatch.setattr(io,"SANDBOX_DIR",tmp_path)
    source, target = tmp_path/"算式 A.txt", tmp_path/"新 结果.txt"
    source.write_text("36 * 25 + 140\n",encoding="utf-8")
    original = source.read_bytes()
    prompt = f"从记事本文件 {source} 读取算式，用计算器计算结果后写回记事本并保存至 {target}"
    state = dict(hwnd=1,tab=1)
    buttons, inputs = [], []
    windows = {i:SimpleNamespace(NativeWindowHandle=i) for i in (1,2)}
    def launch(action,target,**kwargs):
        assert action == "launch"
        state["hwnd"] = 1 if target == "notepad.exe" else 2
        return {"ok":True,"window":{"hwnd":state["hwnd"]}}
    def focus(hwnd):
        state["hwnd"] = hwnd
        return True
    def key(vks,expected_hwnd):
        assert vks == [17,78] and expected_hwnd == 1
        state["tab"] += 1
        return True
    def find(win, anchor, **kwargs):
        assert win.NativeWindowHandle == state["hwnd"]
        aid = anchor.get("automation_id")
        if state["hwnd"] == 1:
            return SimpleNamespace(GetRuntimeId=lambda:(1,state["tab"]),Name="editor")
        if aid == "CalculatorResults":
            return SimpleNamespace(Name="显示为 1,040")
        return SimpleNamespace(GetPattern=lambda p: SimpleNamespace(Invoke=lambda waitTime:buttons.append(aid)))
    def read(ctrl):
        if ctrl.Name != "editor":
            return ctrl.Name
        return "36 * 25 + 140\r\n" if state["tab"] == 1 else inputs[0]
    def type_once(**kw):
        assert kw["expected_control"] == (1,2) and kw["hwnd"] == 1
        inputs.append(kw["text"])
        return {"ok":True,"verified":True,"attempts":1}
    for name,fn in {"tool_app_control":launch,"focus_hwnd":focus,"_send_vk_chord":key,
                    "_find_uia_window":lambda **kw:windows[kw["hwnd"]],
                    "_selected_tab":lambda win:((state["tab"],),source.name.casefold()),
                    "_find_uia_control":find,"_read_control_text":read,
                    "_collect_calc_buttons":lambda win:{}, "_ensure_control_focused":lambda *a:(True,"ok"),
                    "tool_input_chinese_text":type_once}.items():
        monkeypatch.setattr(engine,name,fn)
    with override_desktop_probe_for_test(lambda:dict(UNLOCKED(),fg_hwnd_int=state["hwnd"])):
        out = engine.L0SkillEngine().execute_prompt(prompt)
    assert out.success, out.failure_reason
    assert buttons[0] == "clearButton" and buttons[-1] == "equalButton"
    assert source.read_bytes() == original
    assert inputs == ["算式：36 * 25 + 140\n计算结果：1,040"]
    assert target.read_bytes() == inputs[0].encode()
    assert out.committed_side_effects[-1]["path"] == str(target)
    assert len(out.step_logs) == 10 and not out.side_effect_replays


def test_cancel_standalone_hook_restores_idle(controller):
    reply = []
    waiter = threading.Thread(target=lambda:reply.append(controller.handle_hook_approval(
        {"tool_name":"test","timeout_s":2})))
    waiter.start()
    until(lambda:controller._state == "awaiting_approval")
    controller.cancel()
    waiter.join(1)
    assert reply[0]["decision"] == "deny"
    assert controller._state == "idle" and controller.orchestrator.ready_for_task()
    assert not controller.orchestrator._cancel_ev.is_set()
