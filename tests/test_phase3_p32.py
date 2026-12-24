"""Phase 3 Iteration 1 (P3-2) Stratified Model Routing, Fallback & Approval Gate Tests."""
from __future__ import annotations

from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.host.agy_session import MemoryBreakdown, TurnResult, UsageDelta
from src.host.model_router import (
    COMPLEX_SELF_HEAL_MODEL,
    LONG_DEFAULT_MODEL,
    SHORT_PILOT_MODEL,
    route_model_tier,
)
from src.orchestrator import SwiftDeskOrchestrator, build_idempotent_fallback_prompt
from src.safety.approval_gate import ApprovalCoordinator, classify_high_risk
from src.safety.desktop_guard import override_desktop_probe_for_test
from src.skills.skill_engine import SkillExecutionResult


def _fake_turn(status: str, response: str = "ok", error: str | None = None) -> TurnResult:
    return TurnResult(
        turn_index=1,
        conversation_id="conv-test",
        status=status,
        response=response,
        error=error,
        wall_ms=120.0,
        ttfa_first_tool_ms=None,
        ttfa_first_desktop_action_ms=None,
        delta_num_turns=1,
        delta_duration_s=0.12,
        delta_usage=UsageDelta(total_tokens=500),
        cumulative_usage={"total_tokens": 500},
        memory=MemoryBreakdown(60.0, 0.0, 0.0, 2000.0),
    )


def test_stratified_model_routing_conservative_boundaries() -> None:
    # Known short pilot tasks -> Hydrogen with Helium & Neon fallback
    for tid in ("T1_calc", "T2_notepad_cn", "T4_browser_search"):
        d = route_model_tier(task_id=tid, mode="auto")
        assert d.tier == "short_pilot"
        assert d.model == SHORT_PILOT_MODEL
        assert d.fallback_tiers == (("long_default", LONG_DEFAULT_MODEL), ("complex", COMPLEX_SELF_HEAL_MODEL))

    # Known long tasks -> strictly Helium default (NO extrapolation of Hydrogen!)
    for tid in ("T3_explorer_sandbox", "T5_cross_app", "T6_unfamiliar_settings", "T8A_occlusion"):
        d = route_model_tier(task_id=tid, mode="auto")
        assert d.tier == "long_default"
        assert d.model == LONG_DEFAULT_MODEL
        assert d.fallback_tiers == (("complex", COMPLEX_SELF_HEAL_MODEL),)

    # Free-form Chinese prompts
    d_short = route_model_tier(prompt="打开计算器计算 12*34", mode="auto")
    assert d_short.tier == "short_pilot" and d_short.model == SHORT_PILOT_MODEL

    d_long1 = route_model_tier(prompt="打开资源管理器新建文件夹并移动到 archive", mode="auto")
    assert d_long1.tier == "long_default" and d_long1.model == LONG_DEFAULT_MODEL

    d_long2 = route_model_tier(prompt="从记事本读取算式切换计算器计算后写回并保存至沙盒", mode="auto")
    assert d_long2.tier == "long_default" and d_long2.model == LONG_DEFAULT_MODEL

    d_unknown = route_model_tier(prompt="帮我整理一下当前屏幕的陌生设置项", mode="auto")
    assert d_unknown.tier == "long_default" and d_unknown.model == LONG_DEFAULT_MODEL

    # Explicit modes
    assert route_model_tier(prompt="任意指令", mode="short_pilot").model == SHORT_PILOT_MODEL
    assert route_model_tier(prompt="任意指令", mode="long_default").model == LONG_DEFAULT_MODEL
    assert route_model_tier(prompt="任意指令", mode="complex").model == COMPLEX_SELF_HEAL_MODEL


def test_orchestrator_fallback_chain_short_to_helium_to_neon() -> None:
    calls: list[str] = []

    class FakeSession:
        def __init__(self, model: str, on_event=None) -> None:
            self.model = model
            self.on_event = on_event

        def send_turn(self, prompt: str, **kwargs) -> TurnResult:
            calls.append(self.model)
            if self.model == SHORT_PILOT_MODEL:
                return _fake_turn("MODEL_UNAVAILABLE", response="", error="model unavailable before tools")
            if self.model == LONG_DEFAULT_MODEL:
                return _fake_turn("SUCCESS", response="helium_recovered_1030")
            return _fake_turn("SUCCESS", response="neon_recovered")

        def close(self) -> int:
            return 0

    orch = SwiftDeskOrchestrator(
        enable_l0=False,
        start_kill_switch=False,
        session_factory=lambda m, ev: FakeSession(m, ev),
    )
    unlocked = lambda: {"locked": False, "reasons": [], "fg_hwnd_int": 100, "fg_proc": "test.exe", "fg_title": "Test"}
    try:
        with override_desktop_probe_for_test(unlocked):
            out = orch.run_task("打开计算器计算 125*8", mode="auto", task_id="T1_calc", allow_l0=False)
        assert out.success is True
        assert out.fallback_triggered is True
        assert out.model_used == LONG_DEFAULT_MODEL
        assert calls == [SHORT_PILOT_MODEL, LONG_DEFAULT_MODEL]
        assert len(out.fallback_chain_executed) == 2

        # Verify long_default -> complex escalation when Helium fails verifier
        calls.clear()
        with override_desktop_probe_for_test(unlocked):
            out2 = orch.run_task(
                "跨应用复杂任务",
                mode="auto",
                task_id="T5_cross_app",
                allow_l0=False,
                verifier=lambda resp: ("neon_recovered" in resp, "need_neon"),
            )
        assert out2.success is True
        assert out2.fallback_triggered is True
        assert out2.model_used == COMPLEX_SELF_HEAL_MODEL
        assert calls == [LONG_DEFAULT_MODEL, COMPLEX_SELF_HEAL_MODEL]

        calls.clear()
        def attempted_timeout(self, prompt, **kwargs):
            calls.append(self.model)
            out = _fake_turn("TIMEOUT", response="", error="timeout after tool dispatch")
            out.ttfa_first_tool_ms = 20.0
            out.ttfa_first_desktop_action_ms = 25.0
            return out
        FakeSession.send_turn = attempted_timeout
        with override_desktop_probe_for_test(unlocked):
            uncertain = orch.run_task("打开计算器计算 125*8", mode="short_pilot", allow_l0=False)
        assert not uncertain.success and not uncertain.fallback_triggered
        assert calls == [SHORT_PILOT_MODEL]
    finally:
        orch.close()


def test_idempotent_fallback_guard_avoids_replaying_committed_file_write(tmp_path: Path) -> None:
    out_file = tmp_path / "task5_result.txt"
    out_file.write_text("算式：36 * 25 + 140\n计算结果：1,040", encoding="utf-8")

    # Case 1: save_notepad_file committed and file already has result -> already_satisfied=True (0 replays!)
    l0_res = SkillExecutionResult(
        matched=True,
        skill_id="cross_app_notepad_calc",
        success=False,
        extracted_result="1,040",
        failed_step=9,
        failure_reason="post_assert_race",
        committed_side_effects=[{"step": 9, "action": "save_notepad_file", "path": str(out_file)}],
        side_effect_replays=0,
    )
    already_ok, msg = build_idempotent_fallback_prompt("原任务", l0_res)
    assert already_ok is True
    assert "1,040" in msg

    # Case 2: file missing -> must escalate with explicit non-replay constraint
    out_file.unlink()
    already_ok2, eff_prompt = build_idempotent_fallback_prompt("原任务", l0_res)
    assert already_ok2 is False
    assert "严禁重复写入或重放" in eff_prompt


def test_high_risk_approval_gate_fail_closed() -> None:
    assert classify_high_risk("打开计算器计算 10+20").is_high_risk is False
    assert classify_high_risk(rf"删除 {ROOT}\sandbox_test\tmp.txt").is_high_risk is False

    r_pay = classify_high_risk("请帮我点击确认支付 299 元")
    assert r_pay.is_high_risk and r_pay.rule_name == "payment_or_purchase"

    r_im = classify_high_risk("把报告发给微信好友张三")
    assert r_im.is_high_risk and r_im.rule_name == "external_message_send"

    r_del = classify_high_risk(r"删除 C:\Users\ExampleUser\Desktop\secret.docx")
    assert r_del.is_high_risk and r_del.rule_name == "outside_sandbox_delete"

    # Fail-closed: no handler -> DENY
    c1 = ApprovalCoordinator(prompt_handler=None)
    a1 = c1.request_approval(r_pay, "确认支付 299 元")
    assert a1.approved is False and a1.decided_by == "no_handler_fail_closed"

    # Fail-closed: timeout -> DENY
    c2 = ApprovalCoordinator(prompt_handler=lambda _: (time.sleep(0.3) or True), default_timeout_s=0.05)
    a2 = c2.request_approval(r_pay, "确认支付 299 元")
    assert a2.approved is False and a2.decided_by == "timeout_fail_closed"

    # Fail-closed: exception -> DENY
    def _boom(_):
        raise RuntimeError("ui crash")

    c3 = ApprovalCoordinator(prompt_handler=_boom)
    a3 = c3.request_approval(r_pay, "确认支付 299 元")
    assert a3.approved is False and a3.decided_by.startswith("error_fail_closed")

    # Explicit user reject / approve
    c4 = ApprovalCoordinator(prompt_handler=lambda _: False)
    assert c4.request_approval(r_im, "发给微信").approved is False
    c5 = ApprovalCoordinator(prompt_handler=lambda _: True)
    assert c5.request_approval(r_im, "发给微信").approved is True
