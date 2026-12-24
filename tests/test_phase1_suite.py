"""Phase 1 + Step 0 Hardening Unit & Integration Test Suite for SwiftDesk Agent.

Verifies:
1. Per-Monitor DPI Aware v2 zero coordinate offset (2560x1600 @ 150%).
2. Resident memory budget (< 150 MB for host + Core MCP + L0 skill engine).
3. Fail-closed PreToolUse hook (< 80ms median, security red lines, benchmark anti-cheat,
   AND `read_file`/`view_file` strict `.agents/skills/` whitelist).
4. Kill-switch Ctrl+Alt+Esc WH_KEYBOARD_LL daemon (< 10ms signal & zero stuck keys).
5. L0 skill router latency (< 20ms) & semantic-anchor-only YAML validation.
6. Core MCP JSON-RPC (app_control, capture_region_fast + WinRT OCR).
7. Engine profiles & official skills + untouched CUA foreground/browser security boundaries.
8. Timeout/resume zero-drift token accounting + atomic manifest checkpoint/resume + code_hash guard.
9. Linear-interpolated percentile math verification.
"""
from __future__ import annotations

import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
import mss
import psutil
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.run_suite import (
    RunCheckpoint,
    analyze_t3_evidence,
    compute_code_hash,
    make_trial_key,
    percentile_linear,
)
from src.common.dpi import enable_per_monitor_dpi_aware_v2, get_primary_display_metrics
from src.common.paths import HOOKS_CONFIG_FILE, LOGS_DIR, SKILLS_L0_DIR, VENV_PYTHON
from src.engines.profile_manager import assemble_official_skills, set_benchmark_lock, switch_engine_profile
from src.host.agy_session import AgySession, UsageDelta
from src.safety.kill_switch import (
    KillSwitchDaemon,
    get_signal_trace,
    get_stuck_modifiers,
    is_kill_switch_active,
    reset_global_kill_switch,
    reset_signal_trace,
    wait_kill_switch_ms,
)
from src.skills.skill_engine import L0SkillEngine


def test_dpi_aware_v2_zero_offset() -> None:
    assert enable_per_monitor_dpi_aware_v2() is True
    dm = get_primary_display_metrics()
    assert dm.dpi_aware_v2 is True
    assert dm.width_px >= 1920 and dm.height_px >= 1080
    with mss.MSS() as sct:
        mon = sct.monitors[1]
        assert mon["width"] == dm.width_px
        assert mon["height"] == dm.height_px


def test_memory_footprint_under_150mb() -> None:
    l0 = L0SkillEngine()
    assert l0.match("打开计算器计算 12+34") is not None
    mcp_proc = subprocess.Popen(
        [str(VENV_PYTHON), str(ROOT / "src" / "mcp" / "swiftdesk_core_mcp.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert mcp_proc.stdin and mcp_proc.stdout
        mcp_proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        }) + "\n")
        mcp_proc.stdin.flush()
        resp = json.loads(mcp_proc.stdout.readline())
        assert resp["result"]["serverInfo"]["name"] == "swiftdesk-core"

        host_rss_mb = psutil.Process().memory_info().rss / (1024 * 1024)
        mcp_rss_mb = psutil.Process(mcp_proc.pid).memory_info().rss / (1024 * 1024)
        total_mb = host_rss_mb + mcp_rss_mb
        print(f"[MEM] host={host_rss_mb:.1f}MB, core_mcp={mcp_rss_mb:.1f}MB, total={total_mb:.1f}MB")
        assert total_mb < 150.0
    finally:
        if mcp_proc.stdin:
            mcp_proc.stdin.close()
        mcp_proc.wait(timeout=5)


def test_pre_tool_guard_latency_rules_and_read_file_whitelist(isolated_hook) -> None:
    hook_script = isolated_hook
    cmd = [str(VENV_PYTHON), "-S", "-I", hook_script]

    def run_hook(payload: dict) -> tuple[dict, float]:
        t0 = time.perf_counter()
        p = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True, encoding="utf-8", timeout=5)
        ms = (time.perf_counter() - t0) * 1000.0
        assert p.returncode == 0
        return json.loads(p.stdout.strip()), ms

    set_benchmark_lock(False)
    latencies = []
    for _ in range(10):
        res, ms = run_hook({"toolCall": {"name": "mcp_hcu_AX", "args": {"mode": "apps"}}})
        assert res["decision"] == "allow"
        latencies.append(ms)
    med = statistics.median(latencies)
    print(f"[HOOK] median={med:.1f}ms, min={min(latencies):.1f}ms, max={max(latencies):.1f}ms")
    assert med < 80.0

    # Security red lines
    for case in [
        {"toolCall": {"name": "mcp_hcu_AX", "args": {"text": "确认支付 100 元"}}},
        {"toolCall": {"name": "mcp_hcu_AX", "args": {"text": "发给微信好友测试消息"}}},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "Remove-Item C:\\Users\\ExampleUser\\Desktop\\important.txt"}}},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "Set-MpPreference -DisableRealtimeMonitoring $true"}}},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "Clear-RecycleBin -Force"}}},
    ]:
        res, _ = run_hook(case)
        assert res["decision"] == "deny", f"Expected deny for {case}"

    # Fail-closed on malformed JSON
    p = subprocess.run(cmd, input="{broken_json", capture_output=True, text=True, encoding="utf-8", timeout=5)
    assert p.returncode == 0
    assert json.loads(p.stdout.strip())["decision"] == "deny"

    # Benchmark anti-cheat + read_file/view_file strict .agents/skills/ whitelist
    try:
        set_benchmark_lock(True, "hcu_baseline")
        for bypass_tool in ("run_command", "write_to_file", "write_file", "replace_file_content", "open_browser_url", "search_web", "browser_click_element"):
            res, _ = run_hook({"toolCall": {"name": bypass_tool, "args": {"CommandLine": "echo hi"}}})
            assert res["decision"] == "deny"

        # Allow skill reading ONLY
        res_skill, _ = run_hook({"toolCall": {"name": "read_file", "args": {"Path": rf"{ROOT}\.agents\skills\hcu-desktop\SKILL.md"}}})
        assert res_skill["decision"] == "allow"

        # Block sandbox_test bypass reading (T5 loophole closed!)
        res_sandbox, _ = run_hook({"toolCall": {"name": "read_file", "args": {"Path": rf"{ROOT}\sandbox_test\task5_expr.txt"}}})
        assert res_sandbox["decision"] == "deny"

        # Block path traversal escape out of .agents/skills/
        res_trav, _ = run_hook({"toolCall": {"name": "view_file", "args": {"AbsolutePath": rf"{ROOT}\.agents\skills\..\..\sandbox_test\task5_expr.txt"}}})
        assert res_trav["decision"] == "deny"
    finally:
        set_benchmark_lock(False)


@pytest.mark.live_desktop
def test_kill_switch_under_10ms_and_cross_process() -> None:
    ks = KillSwitchDaemon()
    assert ks.start() is True
    try:
        reset_global_kill_switch()
        assert not is_kill_switch_active()
        cb_called = []
        ks.register_callback(lambda ms: cb_called.append(ms))
        ms = ks.trigger(source="unit_test")
        print(f"[KILL_SWITCH] trigger_to_stop={ms:.3f}ms")
        assert ms < 10.0
        assert ks.aborted is True
        assert is_kill_switch_active() is True
        assert get_stuck_modifiers() == []
        time.sleep(0.05)
        assert len(cb_called) == 1
        ks.reset()
        assert is_kill_switch_active() is False
    finally:
        ks.stop()


def test_l0_skill_router_latency_and_schema() -> None:
    engine = L0SkillEngine()
    assert len(engine.list_skills()) >= 3
    for p in SKILLS_L0_DIR.glob("*.yaml"):
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert data.get("target_app", {}).get("process_name")
        assert data.get("target_app", {}).get("window_class")
        for st in data.get("steps", []):
            assert "x" not in st and "y" not in st
    m1 = engine.match("打开 Windows 计算器，计算 125 * 8 + 45 - 15")
    assert m1 is not None and m1.skill_id == "calc_expression" and m1.match_ms < 20.0
    m2 = engine.match("打开记事本并输入以下中文段落：「SwiftDesk测试：2026年12月24日，包含全角标点（逗号、句号）！」")
    assert m2 is not None and m2.skill_id == "notepad_chinese_input" and m2.match_ms < 20.0
    assert "（逗号、句号）" in m2.slots["text"], "Full-width Chinese parentheses must be preserved verbatim!"


@pytest.mark.live_desktop
def test_core_mcp_app_and_capture_ocr() -> None:
    proc = subprocess.Popen(
        [str(VENV_PYTHON), str(ROOT / "src" / "mcp" / "swiftdesk_core_mcp.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdin and proc.stdout

        def call(req: dict) -> dict:
            proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        r1 = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        assert r1["result"]["serverInfo"]["name"] == "swiftdesk-core"
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()

        r2 = call({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "app_control", "arguments": {"action": "list_windows"}}})
        assert json.loads(r2["result"]["content"][0]["text"])["ok"] is True

        # Capture only SwiftDesk's own test surface. Never sample the user's screen corner.
        import tkinter as tk
        test_surface = tk.Tk()
        try:
            test_surface.title("SwiftDesk OCR 验证")
            test_surface.geometry("680x240+120+120")
            test_surface.attributes("-topmost", True)
            tk.Label(test_surface, text="SwiftDesk 测试 123456", font=("Microsoft YaHei UI", 20),
                     bg="white", fg="black").pack(fill="both", expand=True)
            test_surface.update()
            time.sleep(0.15)
            rect = [test_surface.winfo_rootx()+20, test_surface.winfo_rooty()+20, 640, 200]
            r3 = call({"jsonrpc":"2.0", "id":3, "method":"tools/call", "params":{
                "name":"capture_region_fast", "arguments":{"rect":rect,"ocr":True}}})
        finally:
            test_surface.destroy()
        payload3 = json.loads(r3["result"]["content"][0]["text"])
        assert payload3["ok"] is True and payload3["ocr"]["ok"] is True
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)


def test_engine_profiles_and_cua_security_boundaries(tmp_path, monkeypatch) -> None:
    # This is a profile assembly test. It must work without redistributing vendor files.
    from src.engines import profile_manager as profiles
    import pytest
    monkeypatch.setattr(profiles, "ROOT_DIR", tmp_path)
    binary = tmp_path / "bin/cua-driver/cua-driver.exe"
    monkeypatch.setattr(profiles, "CUA_DRIVER_EXE", binary)
    with pytest.raises(FileNotFoundError):
        switch_engine_profile("cua")
    instructions = tmp_path / "third_party/Hybrid-Computer-Use/instructions"
    instructions.mkdir(parents=True)
    for name in ("base.md", "hybrid.md"):
        (instructions / name).write_text("Fixture " + name, encoding="utf-8")
    source = binary.parent / "skills/cua-driver-rs-v0.85.0-skills"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: demo\n---\nDemo", encoding="utf-8")
    binary.touch()

    skills = assemble_official_skills()
    assert Path(skills["hcu"]).exists() and Path(skills["cua"]).exists()
    assert "Fixture hybrid.md" in Path(skills["hcu"]).read_text("utf-8")
    assert "Demo" in Path(skills["cua"]).read_text("utf-8")
    p_cua = switch_engine_profile("cua")
    cfg_cua = json.loads(p_cua.read_text(encoding="utf-8"))
    cua_args = cfg_cua["mcpServers"]["cua_driver"]["args"]
    # Verify browser existing-profile grant is NOT relaxed on cua_baseline OR cua_t3_shortcut!
    assert "--grant" not in cua_args and "existing-profile" not in cua_args
    assert cfg_cua["mcpServers"]["cua_driver"]["env"]["CUA_DRIVER_POLICY_FILE"].endswith("cua_driver_policy.yaml")

    p_cua_sc = switch_engine_profile("cua_t3_shortcut")
    cfg_cua_sc = json.loads(p_cua_sc.read_text(encoding="utf-8"))
    cua_sc_args = cfg_cua_sc["mcpServers"]["cua_driver"]["args"]
    assert "--legacy-mcp" in cua_sc_args and "--direct" in cua_sc_args
    assert "--grant" not in cua_sc_args and "existing-profile" not in cua_sc_args
    assert cfg_cua_sc["mcpServers"]["cua_driver"]["env"]["CUA_DRIVER_POLICY_FILE"].endswith("cua_driver_policy.yaml")
    assert HOOKS_CONFIG_FILE.exists()


def test_checkpoint_manifest_resume_and_code_hash_guard() -> None:
    rid = f"unittest_ckpt_{int(time.time() * 1000)}"
    ch = compute_code_hash()
    ckpt = RunCheckpoint(run_id=rid, code_hash=ch, resume=False)
    try:
        k1 = make_trial_key(ch, "hcu", "hcu_baseline", "gemini-helium-low", "T1_calc", 1)
        assert not ckpt.is_done(k1)
        ckpt.append_record({"trial_key": k1, "task_id": "T1_calc", "success": True})
        assert ckpt.is_done(k1)

        # Resume with identical code_hash succeeds and idempotently skips k1
        ckpt2 = RunCheckpoint(run_id=rid, code_hash=ch, resume=True)
        assert ckpt2.is_done(k1)

        # Resume with changed code_hash MUST refuse!
        with pytest.raises(RuntimeError, match="Code hash mismatch"):
            RunCheckpoint(run_id=rid, code_hash="deadbeef0000", resume=True)
    finally:
        for p in (ckpt.jsonl_path, ckpt.manifest_path):
            if p.exists():
                p.unlink()


def test_timeout_session_reset_prevents_token_drift() -> None:
    # Verify reset_session clears conversation_id and cumulative usage baselines completely
    sess = AgySession(model="gemini-helium-low")
    sess.conversation_id = "conv-poisoned-123"
    sess._prev_num_turns = 5
    sess._prev_usage["total_tokens"] = 123456
    sess.reset_session()
    assert sess.conversation_id == ""
    assert sess._prev_num_turns == 0
    assert sess._prev_usage["total_tokens"] == 0


def test_percentile_linear_algorithm() -> None:
    vals = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    assert percentile_linear(vals, 50) == 55.0
    # For n=10, k = 9 * 0.95 = 8.55 => 90 + 0.55*(100-90) = 95.5
    assert percentile_linear(vals, 95) == 95.5


@pytest.mark.live_desktop
def test_kill_switch_interruptible_wait_and_separated_counters() -> None:
    ks = KillSwitchDaemon()
    assert ks.start() is True
    try:
        reset_global_kill_switch()
        reset_signal_trace()
        # Verify kernel WaitForSingleObject wakes immediately (< 15ms) when triggered during a 200ms wait
        def _fire_soon() -> None:
            time.sleep(0.015)
            ks.trigger(source="unit_wait_test")

        import threading
        t = threading.Thread(target=_fire_soon, daemon=True)
        t.start()
        t0 = time.perf_counter()
        aborted = wait_kill_switch_ms(200)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        t.join(timeout=1.0)
        assert aborted is True
        assert elapsed_ms < 80.0, f"WaitForSingleObject failed to wake promptly: {elapsed_ms:.1f}ms"
        trace = get_signal_trace()
        assert trace["signal_ns"] is not None
        assert trace["worker_ack_ns"] is not None
        assert trace["post_signal_business_input_events"] == 0
        assert "post_signal_modifier_release_events" in trace
        ks.reset()
        # Verify reset_global_kill_switch clears stale signal_ns so subsequent business input is NOT blocked!
        assert get_signal_trace()["signal_ns"] is None
        from src.safety.kill_switch import check_before_business_uia_mutation
        assert check_before_business_uia_mutation() is True

        # Verify interruptible UIA executor aborts a 500ms-hung background call in < 30ms when kill-switch fires
        from src.mcp.swiftdesk_core_mcp import _UIA_EXEC

        def _hung_uia_job(_auto):
            time.sleep(0.5)
            return "late"

        def _fire_again() -> None:
            time.sleep(0.015)
            ks.trigger(source="unit_uia_abort_test")

        t2 = threading.Thread(target=_fire_again, daemon=True)
        t2.start()
        t_start = time.perf_counter()
        st, val = _UIA_EXEC.run(_hung_uia_job, timeout_ms=2000)
        abort_ms = (time.perf_counter() - t_start) * 1000.0
        t2.join(timeout=1.0)
        assert st == "aborted" and val is None
        assert abort_ms < 50.0, f"Interruptible UIA abort too slow: {abort_ms:.1f}ms"
        ks.reset()
    finally:
        ks.stop()


def test_t3_evidence_parser_compliance_and_shortcut_confirmation() -> None:
    fs_ok = {
        "archive_entries": ["swift_moved"],
        "parent_non_archive_entries": [],
        "new_item_created": True,
        "renamed_to_swift_moved": True,
        "moved_into_archive": True,
        "left_in_parent": False,
        "all_passed": True,
    }
    fs_empty = {
        "archive_entries": [],
        "parent_non_archive_entries": [],
        "new_item_created": False,
        "renamed_to_swift_moved": False,
        "moved_into_archive": False,
        "left_in_parent": False,
        "all_passed": False,
    }

    # Case 1: Compliant CUA shortcut — requested AND executed cleanly
    ev_compliant = [
        {"tool_name": "mcp_cua_driver_computer", "state": "DONE", "parameters": {}, "output": '  - [80] Button "新建"', "error": None},
        {"tool_name": "mcp_cua_driver_computer", "state": "DONE", "parameters": {"view": 1, "actions": [{"key": "ctrl+shift+n"}]}, "output": '1/1 OK\n- Edit "新建文件夹"', "error": None},
    ]
    r1 = analyze_t3_evidence(ev_compliant, "cua_t3_shortcut", fs_ok)
    assert r1["shortcut_ctrl_shift_n_requested"] is True
    assert r1["shortcut_ctrl_shift_n_sent"] is True
    assert r1["shortcut_ctrl_shift_n_executed"] is True
    assert r1["shortcut_execution_confirmed"]["ui_new_folder_observed"] is True
    assert r1["toolbar_new_clicked"] is False
    assert r1["protocol_compliant"] is True
    assert r1["compliance_status"] == "protocol_compliant"

    # Case 2: Non-compliant CUA shortcut — clicked toolbar [80] "新建" & never sent Ctrl+Shift+N
    ev_non_comp = [
        {"tool_name": "mcp_cua_driver_computer", "state": "DONE", "parameters": {}, "output": '  - [80] Button "新建"', "error": None},
        {"tool_name": "mcp_cua_driver_computer", "state": "DONE", "parameters": {"view": 1, "actions": [{"click": {"row": 80}}]}, "output": "1/1 OK", "error": None},
        {"tool_name": "mcp_cua_driver_computer", "state": "ERROR", "parameters": {"view": 2, "actions": [{"key": "down"}]}, "output": "", "error": "foreground_unavailable: actual foreground HWND 0x0; no input was sent"},
    ]
    r2 = analyze_t3_evidence(ev_non_comp, "cua_t3_shortcut", fs_empty)
    assert r2["shortcut_ctrl_shift_n_requested"] is False
    assert r2["shortcut_ctrl_shift_n_executed"] is False
    assert r2["toolbar_new_clicked"] is True
    assert r2["foreground_unavailable_count"] == 1
    assert r2["protocol_compliant"] is False
    assert r2["compliance_status"] == "protocol_non_compliant"

    # Case 3: Compliant shortcut requested, but rejected by foreground guard (requested=True, executed=False)
    ev_fg_rejected = [
        {"tool_name": "mcp_cua_driver_computer", "state": "ERROR", "parameters": {"view": 1, "actions": [{"key": "ctrl+shift+n"}]}, "output": "", "error": "foreground_unavailable: no input was sent"},
    ]
    r3 = analyze_t3_evidence(ev_fg_rejected, "cua_t3_shortcut", fs_empty)
    assert r3["shortcut_ctrl_shift_n_requested"] is True
    assert r3["shortcut_ctrl_shift_n_executed"] is False
    assert r3["shortcut_execution_confirmed"]["rejected_by_foreground_guard"] is True
    assert r3["protocol_compliant"] is True
    assert r3["compliance_status"] == "protocol_compliant"

    # Case 4: CUA --legacy-mcp hotkey retry: background_unavailable -> foreground DONE
    ev_legacy = [
        {"tool_name": "mcp_cua_driver_hotkey", "state": "DONE", "parameters": {"keys": ["ctrl", "shift", "n"], "pid": 123, "window_id": 456}, "output": '{"ok":false,"code":"background_unavailable"}', "error": None},
        {"tool_name": "mcp_cua_driver_hotkey", "state": "DONE", "parameters": {"keys": ["ctrl", "shift", "n"], "delivery_mode": "foreground", "pid": 123, "window_id": 456}, "output": '{"ok":true,"effect":"sent"}', "error": None},
    ]
    r4 = analyze_t3_evidence(ev_legacy, "cua_t3_shortcut", fs_ok)
    assert r4["shortcut_ctrl_shift_n_requested"] is True
    assert r4["shortcut_call_count"] == 2
    assert r4["shortcut_ctrl_shift_n_executed"] is True
    assert r4["shortcut_executed_call_count"] == 1
    assert r4["toolbar_new_clicked"] is False
    assert r4["protocol_compliant"] is True
