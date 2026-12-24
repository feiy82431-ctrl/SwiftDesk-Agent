"""Phase 3 Iteration 1 (P3-1) Reliability & Safety Hardening Test Suite.

Covers:
1. L0 T5 bounded file-content polling (<= 800ms), UWP Calculator 1x bounded relaunch retry,
   and strict side-effect replay prevention (side_effect_replays == 0).
2. T4 read-only UIA real-page evidence verifier (abolishes model-text-echo; 0 false positives
   under lockscreen, occlusion, minimization, bare homepage, or chrome-only text).
3. Runtime desktop_guard (LockApp/WTS lockscreen & uncertain focus input stop -> 0 inputs emitted,
   plus reversible SetThreadExecutionState restoration).
4. Transient UIA `_ctypes.COMError` fault-injection recovery (both `run_uia_with_com_recovery`
   and `_InterruptibleUIAExecutor` worker-slot poisoning & recycling).
5. Lightweight Edge memory-containment launch arguments (D:-isolated profile, zero user-profile
   touch, zero permission relaxation).
"""
from __future__ import annotations

import _ctypes
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.common.paths import CACHE_DIR, SANDBOX_DIR
from src.mcp.swiftdesk_core_mcp import (
    _UIA_EXEC,
    _build_light_edge_args,
    _send_vk_chord,
    get_com_recovery_count,
    reset_com_recovery_count,
    run_uia_with_com_recovery,
    tool_app_control,
    tool_input_chinese_text,
)
from src.safety.desktop_guard import (
    ReversibleKeepAwake,
    check_desktop_input_safe,
    get_desktop_guard_stats,
    override_desktop_probe_for_test,
    probe_desktop_state,
    reset_desktop_guard_stats,
    wait_until_desktop_unlocked,
)
from src.skills.skill_engine import (
    L0SkillEngine,
    MAX_FILE_ASSERT_POLL_MS,
    SkillMatch,
    _poll_file_contains_bounded,
)
from src.verifiers.t4_browser_verifier import evaluate_t4_page_evidence


def test_l0_bounded_file_polling_handles_async_notepad_flush_and_caps_at_800ms(tmp_path: Path) -> None:
    target = tmp_path / "async_save.txt"
    # Simulate Win11 Notepad creating an empty file first, then flushing UTF-8 content 220ms later
    target.write_text("", encoding="utf-8")

    def _delayed_flush() -> None:
        time.sleep(0.22)
        target.write_text("算式：36 * 25 + 140\n计算结果：1,040", encoding="utf-8")

    t = threading.Thread(target=_delayed_flush, daemon=True)
    t.start()
    ok, waited_ms, polls, reason = _poll_file_contains_bounded(target, "1,040", max_wait_ms=800, poll_interval_ms=30)
    t.join(timeout=1.0)
    assert ok is True, f"Expected async flush match, got reason={reason}"
    assert 150.0 <= waited_ms <= 850.0
    assert polls >= 2

    # Verify hard cap at MAX_FILE_ASSERT_POLL_MS (800ms) even if caller asks for 5000ms
    missing = tmp_path / "never_written.txt"
    missing.write_text("empty", encoding="utf-8")
    t0 = time.perf_counter()
    ok2, waited2, polls2, _ = _poll_file_contains_bounded(missing, "1,040", max_wait_ms=5000, poll_interval_ms=40)
    real_ms = (time.perf_counter() - t0) * 1000.0
    assert ok2 is False
    assert waited2 <= MAX_FILE_ASSERT_POLL_MS + 120.0
    assert real_ms <= MAX_FILE_ASSERT_POLL_MS + 150.0
    assert polls2 >= 5


def test_l0_uwp_calculator_bounded_1x_relaunch_and_zero_side_effect_replay(tmp_path) -> None:
    engine = L0SkillEngine()

    class FakeWin:
        NativeWindowHandle = 123456

    launch_calls: list[dict] = []
    find_calls = {"n": 0}

    def fake_app_control(action: str, target: str = "", args: str = "", timeout_ms: int = 5000):
        launch_calls.append({"action": action, "target": target})
        if len(launch_calls) == 1:
            return {"ok": False, "window": None}
        return {"ok": True, "window": {"hwnd": 123456}}

    def fake_find_uia_window(**kwargs):
        find_calls["n"] += 1
        # Fail idempotent check (1st call) so bounded relaunch triggers once, succeed on 2nd call
        if find_calls["n"] == 1:
            return None
        return FakeWin()

    skill_def = {
        "id": "test_uwp_relaunch",
        "target_app": {"process_name": "CalculatorApp.exe", "window_class": "ApplicationFrameWindow"},
        "steps": [
            {
                "action": "launch_app",
                "target": "计算器",
                "app_process": "CalculatorApp.exe",
                "window_class": "ApplicationFrameWindow",
                "title_contains": "计算器",
            }
        ],
    }
    match = SkillMatch(skill_id="test_uwp_relaunch", skill=skill_def, slots={}, match_ms=0.1)

    with (
        patch("src.skills.skill_engine.tool_app_control", side_effect=fake_app_control),
        patch("src.skills.skill_engine._find_uia_window", side_effect=fake_find_uia_window),
        patch("src.skills.skill_engine.focus_hwnd", return_value=True),
        override_desktop_probe_for_test(lambda: {"locked": False, "reasons": [], "fg_hwnd_int": 123456, "fg_proc": "ApplicationFrameHost.exe"}),
    ):
        res = engine.execute_skill(match)

    assert res.success is True
    assert res.uwp_relaunch_retries == 1
    assert len(launch_calls) == 2  # initial + bounded 1x relaunch
    assert res.side_effect_replays == 0

    # Verify side-effect action never replays when file post_assert fails
    save_calls = {"n": 0}
    tmp_out = tmp_path / "unittest_no_replay.txt"
    tmp_out.parent.mkdir(parents=True, exist_ok=True)
    if tmp_out.exists():
        tmp_out.unlink()
    try:
        def fake_save_input(*args, **kwargs):
            save_calls["n"] += 1
            return {"ok": True, "strategy_used": "clipboard", "verified": True, "readback_len": 10}

        skill_se = {
            "id": "test_se_no_replay",
            "target_app": {"process_name": "Notepad.exe", "window_class": "Notepad"},
            "steps": [
                {
                    "action": "input_chinese",
                    "text": "测试文本",
                    "post_assert": {"type": "file_contains", "path": str(tmp_out), "expected": "MISSING_TOKEN", "poll_timeout_ms": 120},
                }
            ],
        }
        m_se = SkillMatch(skill_id="test_se_no_replay", skill=skill_se, slots={}, match_ms=0.1)
        with (
            patch("src.skills.skill_engine.tool_input_chinese_text", side_effect=fake_save_input),
            override_desktop_probe_for_test(lambda: {"locked": False, "reasons": [], "fg_hwnd_int": 999, "fg_proc": "Notepad.exe"}),
        ):
            r_se = engine.execute_skill(m_se)
        assert r_se.success is False
        assert save_calls["n"] == 1  # NEVER replayed!
        assert r_se.side_effect_replays == 0
        assert len(r_se.committed_side_effects) == 1
    finally:
        if tmp_out.exists():
            tmp_out.unlink()


def test_t4_readonly_uia_verifier_zero_false_positives_and_valid_pass() -> None:
    unlocked = {"locked": False, "reasons": []}
    locked = {"locked": True, "reasons": ["lock_window_active:lockapp.exe:0x103118e:cloaked=0"]}
    valid_win = {"hwnd": 1001, "is_minimized": False, "cloaked": 0}
    valid_uia = {
        "ok": True,
        "window_title": "Hybrid Computer Use Microsoft - 搜索 - Microsoft Edge",
        "document_name": "Hybrid Computer Use Microsoft - 搜索",
        "address_url": "https://cn.bing.com/search?q=Hybrid+Computer+Use+Microsoft",
        "result_candidates": [
            "GitHub - microsoft/Hybrid-Computer-Use: Official code for Hybrid Computer Use",
            "Hybrid Computer Use (HCU): Open-Source Computer-Use MCP Server",
        ],
    }

    # 1. Valid unlocked unoccluded real search results -> PASS
    ok, det, ev = evaluate_t4_page_evidence(unlocked, valid_win, True, valid_uia)
    assert ok is True, det
    assert ev["url_ok"] and ev["title_ok"] and ev["results_ok"]
    assert ev["matched_result_count"] == 2

    # 2. Lockscreen active (even with full valid UIA snapshot!) -> MUST FAIL (0 FP)
    ok_lock, det_lock, _ = evaluate_t4_page_evidence(locked, valid_win, True, valid_uia)
    assert ok_lock is False and "desktop_locked" in det_lock

    # 3. Occluded window -> MUST FAIL (0 FP)
    ok_occ, det_occ, _ = evaluate_t4_page_evidence(unlocked, valid_win, False, valid_uia)
    assert ok_occ is False and "occluded" in det_occ

    # 4. Minimized window -> MUST FAIL (0 FP)
    ok_min, det_min, _ = evaluate_t4_page_evidence(unlocked, {"hwnd": 1001, "is_minimized": True, "cloaked": 0}, True, valid_uia)
    assert ok_min is False and "minimized" in det_min

    # 5. Bare Bing homepage (the exact Phase 2 seg_02 r5 trap!) -> MUST FAIL (0 FP)
    homepage_uia = {
        "ok": True,
        "window_title": "必应 - Microsoft Edge",
        "document_name": "必应",
        "address_url": "https://cn.bing.com/",
        "result_candidates": ["必应搜索提示"],
    }
    ok_home, _, ev_home = evaluate_t4_page_evidence(unlocked, valid_win, True, homepage_uia)
    assert ok_home is False and ev_home["url_ok"] is False

    # 6. Search URL but only raw query echo / nav chrome (no real result items) -> MUST FAIL (0 FP)
    no_res_uia = dict(valid_uia, result_candidates=["Hybrid Computer Use Microsoft", "必应", "登录"])
    ok_nores, _, ev_nores = evaluate_t4_page_evidence(unlocked, valid_win, True, no_res_uia)
    assert ok_nores is False and ev_nores["results_ok"] is False


def test_desktop_guard_blocks_lockscreen_and_uncertain_focus_zero_input() -> None:
    reset_desktop_guard_stats()
    sendinput_calls = {"n": 0}

    def _forbidden_sendinput(*args, **kwargs):
        sendinput_calls["n"] += 1
        raise AssertionError("SendInput MUST NOT be called when desktop is locked or focus uncertain!")

    # 1. Lockscreen active -> all desktop input APIs immediately blocked with 0 SendInput
    lock_probe = lambda: {
        "locked": True,
        "reasons": ["lock_window_active:lockapp.exe:0x103118e:cloaked=0", "wts_session_state_locked"],
        "fg_hwnd_int": 0x103118E,
        "fg_proc": "LockApp.exe",
        "fg_title": "Windows 默认锁屏界面",
    }
    with override_desktop_probe_for_test(lock_probe), patch("src.mcp.swiftdesk_core_mcp.try_emit_business_sendinput", side_effect=_forbidden_sendinput):
        r_in = tool_input_chinese_text("绝不能发给锁屏", strategy="clipboard", verify=False)
        assert r_in["ok"] is False and r_in["code"] == "LOCKSCREEN_BLOCKED"
        r_app = tool_app_control("focus", target="记事本")
        assert r_app["ok"] is False and r_app["code"] == "LOCKSCREEN_BLOCKED"
        assert _send_vk_chord([0x11, 0x56]) is False
        unlocked, _ = wait_until_desktop_unlocked(timeout_s=0.05, poll_interval_ms=20)
        assert unlocked is False

    # 2. Uncertain focus (fg_hwnd == 0x0) -> blocked with 0 SendInput
    null_fg_probe = lambda: {
        "locked": False,
        "reasons": [],
        "fg_hwnd_int": 0,
        "fg_proc": "",
        "fg_title": "",
    }
    with override_desktop_probe_for_test(null_fg_probe), patch("src.mcp.swiftdesk_core_mcp.try_emit_business_sendinput", side_effect=_forbidden_sendinput):
        d = check_desktop_input_safe(require_foreground=True)
        assert d.allowed is False and d.code == "UNCERTAIN_FOCUS_BLOCKED"
        r_in2 = tool_input_chinese_text("焦点不明确禁止输入", strategy="unicode", verify=False)
        assert r_in2["ok"] is False and r_in2["code"] == "UNCERTAIN_FOCUS_BLOCKED"
        assert _send_vk_chord([0x41]) is False

    # 3. Foreground mismatch against explicit expected_hwnd -> blocked
    mismatch_probe = lambda: {
        "locked": False,
        "reasons": [],
        "fg_hwnd_int": 0xAAAA,
        "fg_proc": "other.exe",
        "fg_title": "Other Window",
    }
    with override_desktop_probe_for_test(mismatch_probe):
        d3 = check_desktop_input_safe(expected_hwnd=0xBBBB, require_foreground=True)
        assert d3.allowed is False and d3.code == "UNCERTAIN_FOCUS_BLOCKED"

    assert sendinput_calls["n"] == 0
    stats = get_desktop_guard_stats()
    assert stats["lockscreen_blocks"] >= 3
    assert stats["uncertain_focus_blocks"] >= 3

    # 4. Live read-only probe handles ctypes NULL HWND (None) without TypeError
    with patch("src.safety.desktop_guard._u32.GetForegroundWindow", return_value=None):
        st_null = probe_desktop_state(include_ram=False)
        assert st_null["fg_hwnd_int"] == 0 and st_null["fg_hwnd"] == "0x0"

    # 4b. Suspended Win11 cloaked CredentialUIBroker (DWMWA_CLOAKED=1) must NOT false-positive lockscreen,
    # whereas visible uncloaked CredentialUIBroker (cloaked=0) MUST block!
    cloaked_cred_probe = lambda: {
        "locked": False,
        "reasons": [],
        "fg_hwnd_int": 0xCE0C88,
        "fg_proc": "CredentialUIBroker.exe",
        "fg_cloaked": 1,
        "fg_visible": True,
    }
    with override_desktop_probe_for_test(cloaked_cred_probe):
        assert check_desktop_input_safe(require_foreground=False).allowed is True

    visible_cred_probe = lambda: {
        "locked": False,
        "reasons": [],
        "fg_hwnd_int": 0xCE0C88,
        "fg_proc": "CredentialUIBroker.exe",
        "fg_cloaked": 0,
        "fg_visible": True,
    }
    with override_desktop_probe_for_test(visible_cred_probe):
        d_cred = check_desktop_input_safe(require_foreground=False)
        assert d_cred.allowed is False and d_cred.code == "LOCKSCREEN_BLOCKED"

    # 5. Live read-only probe returns unlocked healthy state and ReversibleKeepAwake restores cleanly
    live = probe_desktop_state(include_ram=True)
    assert "wts" in live and "ac_online" in live and live["avail_ram_mb"] > 0
    ka = ReversibleKeepAwake()
    with ka:
        assert ka.record["active"] is True
        assert ka.record["enable_prev_state_hex"] is not None
    assert ka.record["active"] is False
    assert ka.record["restored_at"] is not None


def test_transient_uia_com_error_fault_injection_recovery() -> None:
    reset_com_recovery_count()

    # 1. Direct `run_uia_with_com_recovery`: inject 2 transient E_UNEXPECTED (-2147418113) COMErrors, succeed on 3rd
    calls = {"n": 0}

    def flaky_uia_enum() -> str:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise _ctypes.COMError(-2147418113, "灾难性故障", (None, None, None, 0, None))
        return "recovered_ok"

    res = run_uia_with_com_recovery(flaky_uia_enum, retries=2, retry_delay_ms=20)
    assert res == "recovered_ok"
    assert calls["n"] == 3
    assert get_com_recovery_count() == 2

    # 2. Non-COM ValueError must NOT be blindly retried
    non_com_calls = {"n": 0}

    def bad_val():
        non_com_calls["n"] += 1
        raise ValueError("not_a_com_error")

    with pytest.raises(ValueError, match="not_a_com_error"):
        run_uia_with_com_recovery(bad_val, retries=2, retry_delay_ms=10)
    assert non_com_calls["n"] == 1

    # 3. `_InterruptibleUIAExecutor`: inject COMError on worker slot -> slot poisoned & recycled -> recovers cleanly
    exec_calls = {"n": 0}

    def flaky_worker_job(_auto):
        exec_calls["n"] += 1
        if exec_calls["n"] == 1:
            raise _ctypes.COMError(-2147418113, "灾难性故障", (None, None, None, 0, None))
        return "worker_slot_recovered"

    st, val = _UIA_EXEC.run(flaky_worker_job, timeout_ms=2000, com_retries=2)
    assert st == "ok" and val == "worker_slot_recovered"
    assert exec_calls["n"] == 2
    assert get_com_recovery_count() == 3


def test_edge_light_args_isolated_on_d_drive_without_permission_relaxation() -> None:
    args = _build_light_edge_args("--new-window https://cn.bing.com")
    joined = " ".join(args)
    assert f"--user-data-dir={CACHE_DIR / 'edge_light_profile'}" in joined
    assert "--disable-extensions" in args
    assert "--disable-sync" in args
    assert "--force-renderer-accessibility" in args
    assert "--renderer-process-limit=2" in args
    # URL stays at the end as positional arg
    assert args[-1] == "https://cn.bing.com"
    # Never grants existing-profile or weakens browser security sandbox!
    assert "--no-sandbox" not in args
    assert "--disable-web-security" not in args
