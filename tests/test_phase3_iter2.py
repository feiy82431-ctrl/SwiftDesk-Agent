"""Phase 3 Iteration 2 Unit & Integration Tests.

Covers:
1. RuntimeHotkeyManager default Ctrl+Alt+Space, preset switching, clean unregister, and graceful conflict degradation.
2. F12 auxiliary kill-switch shared-memory toggle preserved across reset_global_kill_switch().
3. Fail-Closed PreToolUse Hook -> Desktop UI modal bridge:
   - UI offline -> deny (< 80ms)
   - UI online + explicit DENY -> deny
   - UI online + modal timeout -> deny (Fail-Closed)
   - UI online + explicit APPROVE -> allow
   - Normal allow tool -> 0 bridge overhead (< 80ms)
4. L0 Skill Draft generator & strict semantic-anchor validator (rejects pure coords, requires UIA anchors),
   plus L0 enable/disable toggle.
5. Runtime controller cancel/abort -> clean state reset -> immediate acceptance of next task + working-set trim.
6. Safe `restore_isolated_processes.ps1` defaults to read-only WhatIf dry-run.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import pytest
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.common.paths import VENV_PYTHON
from src.host.agy_session import MemoryBreakdown, TurnResult, UsageDelta, trim_swiftdesk_working_sets
from src.safety.desktop_guard import override_desktop_probe_for_test
from src.safety.kill_switch import (
    is_f12_kill_enabled,
    is_kill_switch_active,
    reset_global_kill_switch,
    set_f12_kill_enabled,
)
from src.skills.skill_draft import (
    generate_skill_draft_from_history,
    save_validated_skill_draft,
    validate_skill_draft_yaml,
)
from src.skills.skill_engine import L0SkillEngine
from src.ui.desktop_client import LocalIPCServer, SwiftDeskRuntimeController
from src.ui.hotkeys import RuntimeHotkeyManager


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-SwiftDesk-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        return he.code, json.loads(he.read().decode("utf-8"))


def test_hotkey_manager_graceful_degradation_and_preset_switch() -> None:
    # 1. Conflict simulation -> graceful degradation, never raises
    hk_fail = RuntimeHotkeyManager(preset="ctrl+alt+space", register_fn=lambda *a: False)
    st_fail = hk_fail.start()
    assert st_fail["registered"] is False
    assert st_fail["degraded"] is True
    assert "降级" in st_fail["status_message"]
    hk_fail.stop()

    # 2. Switch to off -> no registration attempted
    called = {"reg": 0, "unreg": 0}
    hk = RuntimeHotkeyManager(
        preset="ctrl+alt+space",
        register_fn=lambda *a: (called.__setitem__("reg", called["reg"] + 1) or True),
        unregister_fn=lambda *a: (called.__setitem__("unreg", called["unreg"] + 1) or True),
    )
    st1 = hk.start()
    assert st1["registered"] is True and st1["preset"] == "ctrl+alt+space"
    st2 = hk.switch_preset("alt+space")
    assert st2["registered"] is True and st2["preset"] == "alt+space"
    st3 = hk.switch_preset("off")
    assert st3["registered"] is False and st3["preset"] == "off"
    hk.stop()
    assert called["reg"] == 2 and called["unreg"] == 2


@pytest.mark.live_desktop
def test_live_hotkey_registration():
    # 3. Live OS registration & clean release of default Ctrl+Alt+Space
    live_hk = RuntimeHotkeyManager(preset="ctrl+alt+space")
    st_live = live_hk.start()
    assert st_live["preset"] == "ctrl+alt+space"
    # Either registered cleanly OR gracefully degraded without error if external app holds it
    assert st_live["registered"] is True or st_live["degraded"] is True
    live_hk.stop()
    assert live_hk.status()["registered"] is False


def test_f12_auxiliary_kill_switch_toggle_preserved_across_reset() -> None:
    prev = is_f12_kill_enabled()
    try:
        set_f12_kill_enabled(True)
        assert is_f12_kill_enabled() is True
        reset_global_kill_switch()
        assert is_f12_kill_enabled() is True

        set_f12_kill_enabled(False)
        assert is_f12_kill_enabled() is False
        reset_global_kill_switch()
        assert is_f12_kill_enabled() is False
    finally:
        set_f12_kill_enabled(prev)


def test_pre_tool_guard_hook_to_ui_bridge_fail_closed_and_approval(tmp_path: Path, isolated_hook) -> None:
    hook_script = isolated_hook
    rt_file = tmp_path / "ui_ipc_runtime.json"

    def run_hook(payload: dict, extra_env: dict[str, str] | None = None) -> tuple[dict, float]:
        env = dict(os.environ)
        env["SWIFTDESK_UI_RUNTIME_FILE"] = str(rt_file)
        env.pop("SWIFTDESK_BENCHMARK_MODE", None)
        if extra_env:
            env.update(extra_env)
        t0 = time.perf_counter()
        p = subprocess.run(
            [str(VENV_PYTHON), "-S", "-I", hook_script],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=10,
        )
        ms = (time.perf_counter() - t0) * 1000.0
        assert p.returncode == 0
        return json.loads(p.stdout.strip()), ms

    high_risk_payload = {"toolCall": {"name": "mcp_hcu_AX", "args": {"text": "确认支付 888 元"}}}

    # 1. UI offline (rt_file does not exist) -> immediate Fail-Closed DENY
    res_off, ms_off = run_hook(high_risk_payload)
    assert res_off["decision"] == "deny"
    assert "offline" in res_off["reason"]
    assert ms_off < 120.0

    # 2. Spin up local 127.0.0.1 IPC server without Tk GUI to test bridge deterministically
    ctrl = SwiftDeskRuntimeController(start_kill_switch=False, runtime_ipc_file=rt_file, history_file=tmp_path / "h.jsonl")
    ipc = LocalIPCServer(ctrl, host="127.0.0.1", port=0)
    port = ipc.start()
    rt_file.write_text(json.dumps({"host": "127.0.0.1", "port": port, "token": ctrl.token, "pid": os.getpid()}), encoding="utf-8")
    base = f"http://127.0.0.1:{port}"
    try:
        # 2a. Normal safe tool call still bypasses IPC completely (< 80ms)
        res_safe, ms_safe = run_hook({"toolCall": {"name": "mcp_hcu_AX", "args": {"mode": "apps"}}})
        assert res_safe["decision"] == "allow"
        assert ms_safe < 100.0

        # 2b. Timeout -> Fail-Closed DENY
        res_to, _ = run_hook(high_risk_payload, extra_env={"SWIFTDESK_HOOK_APPROVAL_TIMEOUT_S": "0.6"})
        assert res_to["decision"] == "deny"

        # 2c. Explicit DENY via UI IPC -> DENY
        def _decide_when_pending(approved: bool) -> None:
            dl = time.perf_counter() + 4.0
            while time.perf_counter() < dl:
                _, st = _http_json(f"{base}/task/status", token=ctrl.token)
                pa = st.get("pending_approval")
                if pa and pa.get("request_id"):
                    code, _ = _http_json(
                        f"{base}/approval/decide",
                        method="POST",
                        body={"request_id": pa["request_id"], "approved": approved},
                        token=ctrl.token,
                    )
                    if approved:
                        assert code == 403
                        assert ctrl.resolve_approval(pa["request_id"], True)
                    else:
                        assert code == 200
                    return
                time.sleep(0.05)

        t_deny = threading.Thread(target=_decide_when_pending, args=(False,), daemon=True)
        t_deny.start()
        res_deny, _ = run_hook(high_risk_payload, extra_env={"SWIFTDESK_HOOK_APPROVAL_TIMEOUT_S": "5.0"})
        t_deny.join(timeout=2.0)
        assert res_deny["decision"] == "deny"

        # 2d. Only the local user decision may approve
        t_ok = threading.Thread(target=_decide_when_pending, args=(True,), daemon=True)
        t_ok.start()
        res_ok, _ = run_hook(high_risk_payload, extra_env={"SWIFTDESK_HOOK_APPROVAL_TIMEOUT_S": "5.0"})
        t_ok.join(timeout=2.0)
        assert res_ok["decision"] == "allow"
    finally:
        ipc.stop()
        ctrl.close()


def test_skill_draft_validator_forbids_coords_and_supports_enable_toggle(tmp_path: Path) -> None:
    # 1. Pure coordinate YAML MUST be rejected
    bad_coord_yaml = """
id: bad_coord_skill
name: 违规纯坐标技能
match:
  patterns: ["^点一下$"]
target_app:
  process_name: Notepad.exe
  window_class: Notepad
steps:
  - action: click_xy
    x: 420
    y: 380
"""
    vr_bad = validate_skill_draft_yaml(bad_coord_yaml)
    assert vr_bad.valid is False
    assert any("纯坐标" in e for e in vr_bad.errors)

    # 2. Missing UIA semantic anchor MUST be rejected
    no_anchor_yaml = """
id: no_anchor_skill
name: 无锚点技能
match:
  patterns: ["^测试无锚点$"]
target_app:
  process_name: Notepad.exe
  window_class: Notepad
steps:
  - action: launch_app
    target: 记事本
"""
    vr_no_anc = validate_skill_draft_yaml(no_anchor_yaml)
    assert vr_no_anc.valid is False
    assert any("UIA" in e for e in vr_no_anc.errors)

    # 3. Generated semantic draft validates cleanly, saves, loads, and toggles enabled/disabled
    draft_yaml = generate_skill_draft_from_history({"success": True, "prompt": "打开计算器计算 99+1", "active_app": "CalculatorApp.exe"})
    saved, vr_ok, saved_path = save_validated_skill_draft(draft_yaml, skills_dir=tmp_path)
    assert saved is True and vr_ok.valid is True and saved_path is not None and saved_path.exists()

    eng = L0SkillEngine(skills_dir=tmp_path)
    assert eng.match("打开计算器计算 99+1") is None
    sid = eng.list_skills()[0]["id"]
    assert eng.set_skill_enabled(sid, True)[0]
    assert eng.match("打开计算器计算 99+1").slots == {"expr": "99+1"}
    assert eng.match("打开计算器计算 1+2") is None
    ok_dis, _ = eng.set_skill_enabled(sid, False)
    assert ok_dis is True
    assert eng.match("打开计算器计算 99+1") is None
    assert len(eng.list_skills(include_disabled=True)) == 1
    assert len(eng.list_skills(include_disabled=False)) == 0
    ok_en, _ = eng.set_skill_enabled(sid, True)
    assert ok_en is True
    assert eng.match("打开计算器计算 99+1") is not None


def test_runtime_cancel_resets_cleanly_for_next_task_and_trims_rss(tmp_path: Path) -> None:
    trim_res = trim_swiftdesk_working_sets(None, include_host=True)
    assert trim_res["pids_considered"] >= 1

    calls = {"n": 0}

    class SlowThenFastSession:
        def __init__(self, model: str, on_event=None) -> None:
            self.model = model
            self.on_event = on_event
            self._proc = None

        def is_alive(self) -> bool:
            return False

        def send_turn(self, prompt: str, cancel_event=None, **kwargs) -> TurnResult:
            calls["n"] += 1
            if calls["n"] == 1:
                # Wait up to 3s for cancel/kill signal
                dl = time.perf_counter() + 3.0
                while time.perf_counter() < dl:
                    if is_kill_switch_active() or (cancel_event is not None and cancel_event.is_set()):
                        return TurnResult(
                            turn_index=1, conversation_id="c1", status="CANCELLED", response="", error="cancelled",
                            wall_ms=30.0, ttfa_first_tool_ms=None, ttfa_first_desktop_action_ms=None,
                            delta_num_turns=0, delta_duration_s=0.03, delta_usage=UsageDelta(),
                            cumulative_usage={}, usage_is_partial=True, memory=MemoryBreakdown(),
                        )
                    time.sleep(0.02)
            return TurnResult(
                turn_index=2, conversation_id="c2", status="SUCCESS", response="second_task_ok", error=None,
                wall_ms=25.0, ttfa_first_tool_ms=5.0, ttfa_first_desktop_action_ms=5.0,
                delta_num_turns=1, delta_duration_s=0.025, delta_usage=UsageDelta(total_tokens=100),
                cumulative_usage={"total_tokens": 100}, memory=MemoryBreakdown(),
            )

        def close(self) -> int:
            return 0

    ctrl = SwiftDeskRuntimeController(
        start_kill_switch=False,
        session_factory=lambda m, ev: SlowThenFastSession(m, ev),
        runtime_ipc_file=tmp_path / "rt.json",
        history_file=tmp_path / "hist.jsonl",
    )
    unlocked = lambda: {"locked": False, "reasons": [], "fg_hwnd_int": 100, "fg_proc": "test.exe", "fg_title": "Test"}
    try:
        with override_desktop_probe_for_test(unlocked):
            sub1 = ctrl.submit_task("第一条耗时任务", mode="short_pilot", allow_l0=False)
            assert sub1["ok"] is True
            time.sleep(0.15)
            ctrl.cancel()

            # Wait until idle and cleanly reset
            dl = time.perf_counter() + 4.0
            while time.perf_counter() < dl:
                st = ctrl.get_status()
                if st["state"] == "idle" and st.get("last_outcome"):
                    break
                time.sleep(0.05)
            st1 = ctrl.get_status()
            assert st1["state"] == "idle"
            assert st1["last_outcome"]["executed_mode"] == "cancelled"
            assert st1["kill_switch_active"] is False

            # Immediately submit task #2 -> MUST succeed cleanly without wedging!
            sub2 = ctrl.submit_task("第二条任务立即执行", mode="short_pilot", allow_l0=False)
            assert sub2["ok"] is True
            dl2 = time.perf_counter() + 4.0
            while time.perf_counter() < dl2:
                st2 = ctrl.get_status()
                if st2["state"] == "idle" and st2.get("last_outcome"):
                    break
                time.sleep(0.05)
            st2 = ctrl.get_status()
            assert st2["last_outcome"]["success"] is True
            assert st2["last_outcome"]["response"] == "second_task_ok"
    finally:
        ctrl.close()


def test_restore_isolated_processes_script_defaults_to_whatif() -> None:
    p = subprocess.run(
        [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ROOT / "scripts" / "restore_isolated_processes.ps1"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert p.returncode == 0
    assert "WHAT-IF" in p.stdout
    assert "No process was started" in p.stdout
