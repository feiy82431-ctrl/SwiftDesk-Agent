"""SwiftDesk Agent closed-loop orchestrator (Phase 3 Iteration 1).

Features:
- Stratified model routing (`src/host/model_router.py`):
  - Short-task pilot: `gemini-4-hydrogen-low` (bounded single-app tasks, auto-fallback to Helium)
  - Long-task default & fallback: `gemini-helium-low` (T3/T5/T6/T8A & default tasks)
  - Complex self-healing: `gemini-4-neon-medium` (explicit complex mode or secondary fallback)
- L0 deterministic skill cache with idempotent side-effect guard before fallback (never replays
  already-committed file writes on fallback).
- Runtime read-only lockscreen guard (`src/safety/desktop_guard.py`) + reversible `SetThreadExecutionState`.
- Execution-layer fail-closed high-risk confirmation gate (`src/safety/approval_gate.py`).
- Live step-stream callbacks + Pause / Resume / Cancel controls for the minimal desktop slice.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
from typing import Any, Callable

from src.safety.resources import TaskBudget
from src.safety.kill_switch import get_stuck_modifiers
from src.mcp.swiftdesk_core_mcp import _UIA_EXEC
from src.host.providers import (Registry, GoogleProvider, MuseProvider, LocalProvider, ModelSession,
                                ProviderBlocked, safe_to_switch)
from src.host.zhipu_flash import FlashProvider, MODEL as FLASH_MODEL
from src.host.agy_session import AgySession, TurnResult, QuotaThresholdExceeded
from src.host.model_router import (
    COMPLEX_SELF_HEAL_MODEL,
    LONG_DEFAULT_MODEL,
    SHORT_PILOT_MODEL,
    RoutingDecision,
    route_model_tier,
)
from src.safety.approval_gate import ApprovalCoordinator, ApprovalRecord, classify_high_risk
from src.safety.desktop_guard import ReversibleKeepAwake, check_desktop_input_safe, probe_desktop_state
from src.safety.kill_switch import KillSwitchDaemon, is_kill_switch_active
from src.skills.experience import ACTIONS
from src.skills.skill_engine import L0SkillEngine, SkillExecutionResult

FAST_MODEL = LONG_DEFAULT_MODEL
COMPLEX_MODEL = COMPLEX_SELF_HEAL_MODEL


@dataclass
class TaskOutcome:
    mode: str  # "l0_hot" | "short_pilot" | "long_default" | "complex" | "blocked_*" | "cancelled"
    success: bool
    response: str
    wall_ms: float
    model_used: str = "none"
    routing: RoutingDecision | None = None
    l0_result: SkillExecutionResult | None = None
    agy_result: TurnResult | None = None
    fallback_triggered: bool = False
    fallback_chain_executed: list[dict[str, Any]] = field(default_factory=list)
    side_effect_replays: int = 0
    approval_record: ApprovalRecord | None = None
    meta: dict[str, Any] = field(default_factory=dict)


def build_idempotent_fallback_prompt(prompt: str, l0_res: SkillExecutionResult) -> tuple[bool, str]:
    """Inspect L0 committed side effects before escalating to `agy`.

    Returns `(already_satisfied, effective_prompt)`:
    - If `save_notepad_file` ALREADY committed and the output file exists with the extracted
      result, returns `(True, ...)` so the orchestrator avoids replaying the write!
    - Otherwise constructs a constrained fallback prompt explicitly prohibiting replay of
      any committed side-effect actions.
    """
    committed = l0_res.committed_side_effects or []
    for se in committed:
        if se.get("action") == "save_notepad_file" and se.get("path"):
            fp = Path(str(se["path"]))
            if fp.exists():
                txt = fp.read_text(encoding="utf-8", errors="replace")
                expected = str(l0_res.extracted_result or "").strip()
                if expected and expected in txt:
                    return (True, f"Idempotent check confirmed saved file already contains '{expected}': {fp}")

    se_summary = (
        f"注意：以下带副作用步骤已在本地执行并提交，严禁重复写入或重放：{committed}。请先检查当前桌面/文件状态再补齐未完成步骤。"
        if committed
        else "注意：尚未提交不可逆写入步骤，请直接观察当前桌面状态完成目标。"
    )
    eff = (
        f"本地 L0 技能 `{l0_res.skill_id}` 在第 {l0_res.failed_step} 步失败（原因：{l0_res.failure_reason}）。"
        f"{se_summary}\n原始用户目标：\n{prompt}"
    )
    return (False, eff)


class SwiftDeskOrchestrator:
    """Routes user instructions through safety/lockscreen gate -> L0 cache -> stratified agy tiers."""

    def __init__(
        self,
        engine_profile: str = "hcu",
        short_pilot_model: str = SHORT_PILOT_MODEL,
        long_default_model: str = LONG_DEFAULT_MODEL,
        complex_model: str = COMPLEX_SELF_HEAL_MODEL,
        enable_l0: bool = True,
        start_kill_switch: bool = True,
        approval_coordinator: ApprovalCoordinator | None = None,
        session_factory: Callable[[str, Callable[[dict[str, Any]], None] | None], AgySession] | None = None,
        ui_runtime_file: str | None = None,
        decorate_desktop_prompt: bool = False,
    ) -> None:
        self.engine_profile = engine_profile
        self.short_pilot_model = short_pilot_model
        self.long_default_model = long_default_model
        self.complex_model = complex_model
        self.enable_l0 = enable_l0
        self.ui_runtime_file = ui_runtime_file
        self.decorate_desktop_prompt = decorate_desktop_prompt

        self._run_lock = threading.Lock()
        self._require_guard = start_kill_switch
        self.l0 = L0SkillEngine()
        self.kill_switch = KillSwitchDaemon()
        if start_kill_switch and not self.kill_switch.start():
            raise RuntimeError("急停监听未就绪，未启动桌面控制")

        self.approval = approval_coordinator or ApprovalCoordinator()
        self._session_factory = session_factory
        self.flash = FlashProvider()
        self.providers = Registry(GoogleProvider(engine_profile, ui_runtime_file), MuseProvider(), LocalProvider(),
                                  self.flash)
        self._sessions: dict[str, ModelSession] = {}

        # Runtime pause/cancel controls (used by desktop UI)
        self._pause_ev = threading.Event()
        self._pause_ev.set()  # set = running, cleared = paused
        self._cancel_ev = threading.Event()

    def pause(self) -> None:
        self._pause_ev.clear()
        for session in list(self._sessions.values()):
            if isinstance(session, AgySession):
                session.fence.pause(True)

    def resume(self) -> None:
        for session in list(self._sessions.values()):
            if isinstance(session, AgySession):
                session.fence.pause(False)
        self._pause_ev.set()

    def cancel_current(self) -> None:
        # Publish the cross-process stop before waking the session cleanup path.
        try:
            if self._require_guard and not is_kill_switch_active():
                self.kill_switch.trigger(source="ui_cancel")
        finally:
            self._cancel_ev.set()
            self._pause_ev.set()

    def guard_ready(self) -> bool:
        return not self._require_guard or self.kill_switch.daemon_pid is not None

    def reset_after_abort(self) -> bool:
        if self._run_lock.locked() or not _UIA_EXEC.drain(0.25) or not self.guard_ready():
            return False
        if self._require_guard and is_kill_switch_active():
            if not self.kill_switch.wait_modifier_release_done(0.25) or get_stuck_modifiers():
                return False
            self.kill_switch.reset()
        if is_kill_switch_active():
            return False
        self._cancel_ev.clear()
        self.resume()
        return True

    def ready_for_task(self) -> bool:
        return (not self._run_lock.locked() and not self._cancel_ev.is_set() and
                not is_kill_switch_active() and self.guard_ready() and _UIA_EXEC.drain())

    def _get_session(self, model: str, on_event: Callable[[dict[str, Any]], None] | None = None) -> ModelSession:
        sess = self._sessions.get(model)
        if sess is None:
            for old in list(self._sessions):
                self._sessions.pop(old).close()
            if self._session_factory is not None:
                sess = self._session_factory(model, on_event)
            else:
                sess = self.providers.resolve(model).connect(model, on_event)
            self._sessions[model] = sess
        else:
            sess.on_event = on_event
        return sess

    def get_active_agy_pids(self) -> list[int]:
        pids = []
        for sess in list(self._sessions.values()):
            proc = getattr(sess, "_proc", None)
            if callable(getattr(sess, "is_alive", None)) and sess.is_alive() and proc:
                pids.append(int(proc.pid))
        return pids

    def _emit_step(
        self,
        on_step: Callable[[dict[str, Any]], None] | None,
        stage: str,
        message: str,
        **extra: Any,
    ) -> None:
        if not on_step:
            return
        if stage in ("model_start", "tool", "l0_step"):
            probe = probe_desktop_state(include_ram=False, include_title=stage != "l0_step")
        else:
            probe = {}
        payload = {
            "ts": time.strftime("%H:%M:%S"),
            "stage": stage,
            "message": message,
            "active_app": probe.get("fg_proc") or "",
            "active_window": probe.get("fg_title") or "",
            **extra,
        }
        try:
            on_step(payload)
        except Exception:
            pass

    def _wait_if_paused(self, on_step: Callable[[dict[str, Any]], None] | None) -> bool:
        """Returns False if cancelled/aborted while paused."""
        if not self._pause_ev.is_set():
            self._emit_step(on_step, "paused", "任务已暂停，等待恢复...")
            while not self._pause_ev.is_set():
                if self._cancel_ev.is_set() or is_kill_switch_active():
                    return False
                self._pause_ev.wait(0.02)
            self._emit_step(on_step, "resumed", "任务已恢复执行")
        return not (self._cancel_ev.is_set() or is_kill_switch_active())

    def run_task(self, prompt: str, mode: str = "auto", task_id: str | None = None,
                 complex_mode: bool = False, allow_l0: bool | None = None,
                 allow_fallback: bool = True, timeout_s: float = 120.0,
                 on_step=None, verifier=None, pre_check_high_risk: bool = True,
                 local_only: bool = False, skill_id: str | None = None) -> TaskOutcome:
        if not self._run_lock.acquire(blocking=False):
            return TaskOutcome("busy", False, "已有任务正在执行", 0)
        start = time.monotonic()
        budget = TaskBudget(timeout_s, self.cancel_current, self.guard_ready)
        try:
            if self._cancel_ev.is_set() or is_kill_switch_active():
                return TaskOutcome("cancelled", False, "任务已取消", 0)
            if not _UIA_EXEC.drain():
                return TaskOutcome("blocked", False, "上次控件操作尚未返回", 0)
            with budget:
                if budget.reason:
                    return TaskOutcome("blocked", False, budget.reason, 0)
                self.l0.checkpoint = lambda: self._wait_if_paused(on_step)
                self.l0.on_step = lambda i, action: self._emit_step(
                    on_step, "l0_step", f"第 {i} 步 · {ACTIONS.get(action, action)}", index=i, action=action,
                    tier="l0_hot", model="none")
                try:
                    out = self._execute(prompt, mode, task_id, complex_mode, allow_l0, allow_fallback,
                                        timeout_s, on_step, verifier, True, local_only, skill_id)
                except (InterruptedError, QuotaThresholdExceeded, ProviderBlocked) as exc:
                    out = TaskOutcome("blocked", False, str(exc), 0)
                budget.check()
            out.wall_ms = round((time.monotonic() - start) * 1000, 1)
            out.meta["min_available_mb"] = round(budget.minimum, 1)
            if budget.reason or self._cancel_ev.is_set() or is_kill_switch_active():
                out.mode = "blocked" if budget.reason else "cancelled"
                out.success = False
                out.response = budget.reason or "任务已取消，已停止后续操作"
            return out
        finally:
            self.l0.checkpoint = self.l0.on_step = None
            self._run_lock.release()

    def _execute(
        self,
        prompt: str,
        mode: str = "auto",
        task_id: str | None = None,
        complex_mode: bool = False,
        allow_l0: bool | None = None,
        allow_fallback: bool = True,
        timeout_s: float = 120.0,
        on_step: Callable[[dict[str, Any]], None] | None = None,
        verifier: Callable[[str], tuple[bool, str]] | None = None,
        pre_check_high_risk: bool = True,
        local_only: bool = False,
        skill_id: str | None = None,
    ) -> TaskOutcome:
        t0 = time.perf_counter()


        eff_mode = "complex" if complex_mode else mode
        public = "网页助手" in prompt
        if public:
            routing = RoutingDecision("public_web", "none", reason="bounded_public_web")
        elif eff_mode == "flash":
            routing = RoutingDecision("flash", FLASH_MODEL, reason="explicit_read_only_flash")
        else:
            routing = route_model_tier(prompt=prompt, mode=eff_mode, task_id=task_id)
        self._emit_step(
            on_step,
            "route",
            f"路由判定：{routing.tier} ({routing.model}) | {routing.reason}",
            tier=routing.tier,
            model=routing.model,
        )

        # 1. Execution-layer high-risk fail-closed confirmation gate
        if pre_check_high_risk:
            risk = classify_high_risk(prompt)
            if risk.is_high_risk:
                self._emit_step(on_step, "approval_required", f"拦截高危操作：{risk.title_cn}，等待人工确认...")
                apr = self.approval.request_approval(risk, prompt)
                if not apr.approved:
                    self._emit_step(on_step, "approval_denied", f"高危操作已拒绝（{apr.decided_by}）")
                    return TaskOutcome(
                        mode="blocked_high_risk",
                        success=False,
                        response=f"高危操作被安全门拦截（{risk.title_cn}，决策：{apr.decided_by}）",
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        routing=routing,
                        approval_record=apr,
                    )
                self._emit_step(on_step, "approval_granted", f"人工已授权继续：{risk.title_cn}")

        # 2. Runtime lockscreen check before ANY desktop action
        d_guard = check_desktop_input_safe(require_foreground=False, include_title=False)
        if not d_guard.allowed:
            self._emit_step(on_step, "lockscreen_blocked", f"检测到锁屏/安全桌面，停止所有输入：{d_guard.reason}")
            return TaskOutcome(
                mode="blocked_lockscreen",
                success=False,
                response=f"桌面处于锁屏或安全桌面状态，已挂起并禁止发送输入：{d_guard.reason}",
                wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                routing=routing,
                meta={"desktop_probe": d_guard.probe},
            )

        use_l0 = self.enable_l0 if allow_l0 is None else allow_l0
        if public:
            if local_only or skill_id or "沙盒" in prompt:
                return TaskOutcome("blocked", False, "仅本地模式不访问公网，请使用网页沙盒", 0)
            return self._public_web(prompt, eff_mode, routing, on_step)
        if "办公沙盒" in prompt or "网页沙盒" in prompt or eff_mode == "flash":
            # No sandbox command, including malformed input, may reach a cloud provider.
            local_only = True
        l0_res: SkillExecutionResult | None = None
        fallback_chain_executed: list[dict[str, Any]] = []

        with ReversibleKeepAwake() as keep_awake:
            # 3. L0 deterministic local skill fast path
            if use_l0:
                if not self._wait_if_paused(on_step):
                    return TaskOutcome(
                        mode="cancelled",
                        success=False,
                        response="任务已取消",
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        routing=routing,
                    )
                if skill_id:
                    match = self.l0.match(prompt, skill_id=skill_id)
                    if not match:
                        return TaskOutcome("blocked", False, "所选技能与样例不匹配或已停用", 0)
                    l0_res = self.l0.execute_skill(match)
                else:
                    l0_res = self.l0.execute_prompt(prompt)
                if l0_res.matched:
                    if l0_res.success and not self._wait_if_paused(on_step):
                        return TaskOutcome("cancelled", False, "任务已取消", 0)
                    if l0_res.success:
                        return TaskOutcome(
                            mode="l0_hot",
                            success=True,
                            response=str(l0_res.extracted_result or "L0 技能本地执行完成"),
                            wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                            model_used="none",
                            routing=routing,
                            l0_result=l0_res,
                            side_effect_replays=l0_res.side_effect_replays,
                            meta={"keep_awake": dict(keep_awake.record)},
                        )
                    if (l0_res.aborted or not allow_fallback or l0_res.attempted_effects
                            or l0_res.committed_side_effects or local_only or skill_id):
                        return TaskOutcome(
                            mode="l0_hot",
                            success=False,
                            response=f"已中止：{l0_res.failure_reason}",
                            wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                            model_used="none",
                            routing=routing,
                            l0_result=l0_res,
                            side_effect_replays=l0_res.side_effect_replays,
                            meta={"keep_awake": dict(keep_awake.record)},
                        )

            if local_only or skill_id:
                if eff_mode == "flash":
                    return TaskOutcome("l0_miss", False, "智谱仅支持只读选章。示例：网页助手，Python 如何捕获程序报错", 0)
                return TaskOutcome("l0_miss", False, "未匹配本地技能，未调用模型", 0)

            # 4. Build stratified candidate chain (respecting L0 idempotent check before fallback!)
            effective_prompt = prompt
            l0_fallback = bool(l0_res and l0_res.matched and not l0_res.success)
            if l0_fallback and l0_res is not None:
                already_done, eff_or_msg = build_idempotent_fallback_prompt(prompt, l0_res)
                if already_done:
                    self._emit_step(on_step, "idempotent_ok", eff_or_msg)
                    return TaskOutcome(
                        mode="l0_hot",
                        success=True,
                        response=str(l0_res.extracted_result or eff_or_msg),
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        model_used="none",
                        routing=routing,
                        l0_result=l0_res,
                        fallback_triggered=False,
                        side_effect_replays=0,
                        meta={"idempotent_recovered": True, "keep_awake": dict(keep_awake.record)},
                    )
                effective_prompt = eff_or_msg

            # Candidate tiers: if L0 failed, escalate directly to long_default -> complex
            if l0_fallback:
                candidates: list[tuple[str, str]] = [
                    ("long_default", self.long_default_model),
                    ("complex", self.complex_model),
                ]
            else:
                model_override = {
                    "short_pilot": self.short_pilot_model,
                    "long_default": self.long_default_model,
                    "complex": self.complex_model,
                }
                candidates = [(routing.tier, model_override.get(routing.tier, routing.model))]
                if allow_fallback:
                    for ft, fm in routing.fallback_tiers:
                        candidates.append((ft, model_override.get(ft, fm)))

            last_turn: TurnResult | None = None
            last_tier = candidates[0][0]
            last_model = candidates[0][1]

            for attempt_idx, (tier_name, model_slug) in enumerate(candidates):
                if not self._wait_if_paused(on_step):
                    return TaskOutcome(
                        mode="cancelled",
                        success=False,
                        response="任务已取消",
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        routing=routing,
                        l0_result=l0_res,
                        fallback_triggered=(attempt_idx > 0 or l0_fallback),
                        fallback_chain_executed=fallback_chain_executed,
                    )

                # Re-check lockscreen before every tier attempt
                dg = check_desktop_input_safe(require_foreground=False)
                if not dg.allowed:
                    self._emit_step(on_step, "lockscreen_blocked", f"锁屏中断，停止模型调用：{dg.reason}")
                    return TaskOutcome(
                        mode="blocked_lockscreen",
                        success=False,
                        response=f"任务执行期间检测到锁屏，已立即停止输入：{dg.reason}",
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        model_used=model_slug,
                        routing=routing,
                        l0_result=l0_res,
                        fallback_triggered=(attempt_idx > 0 or l0_fallback),
                        fallback_chain_executed=fallback_chain_executed,
                        meta={"desktop_probe": dg.probe},
                    )

                self._emit_step(
                    on_step,
                    "model_start",
                    f"启动模型层 [{tier_name}]：{model_slug}" + ("（自动兜底回退）" if attempt_idx > 0 else ""),
                    tier=tier_name,
                    model=model_slug,
                )

                def _on_agy_ev(ev: dict[str, Any]) -> None:
                    if ev.get("event") == "quota":
                        self._emit_step(on_step, "quota", "已核对订阅额度", remaining=ev["remaining"])
                    if ev.get("event") == "step_update":
                        su = ev.get("step_update") or {}
                        if su.get("step_type") == "tool" and su.get("state") in ("RUNNING", "ACTIVE", "DONE", "ERROR"):
                            ti = su.get("tool_info") or {}
                            tn = str(su.get("tool_name") or ti.get("name") or "")
                            self._emit_step(on_step, "tool", f"[{tier_name}] {tn} ({su.get('state')})", tool=tn, state=su.get("state"))

                session = self._get_session(model_slug, on_event=_on_agy_ev)
                if not self._wait_if_paused(on_step):
                    return TaskOutcome("cancelled", False, "任务已取消", 0)
                turn_prompt = effective_prompt
                if self.decorate_desktop_prompt:
                    turn_prompt = (
                        "当前任务独立，禁止沿用前次引用。仅用 sd_core app_control 启动或聚焦指定应用。"
                        "用 sd_hcu AX 定向 find/observe，不要全屏或列举其他应用。"
                        "计算器用 AX observe(app=CalculatorApp) 读取当前按键。AX act 只用 type=click 和 ref。"
                        "将数字和紧随其后的运算符合批，运算符后重新 observe 再用新引用。若返回 stale_ref，"
                        "只继续已确认未执行的剩余步骤，禁止重放。记事本前台先单独用 AX act "
                        "执行 CTRL+N 新建空白标签，再用 sd_core input_chinese_text 输入。"
                        "设置只读。禁止操作聊天软件。检查真实结果，不能完成时报告原因。用户指令如下。\n"
                        + turn_prompt
                    )
                if "核对计算器显示结果并返回最终数值" in turn_prompt:
                    turn_prompt += "\n确认显示结果后，仅回复最终数字，不要附加文字、标点或 Markdown。"
                if attempt_idx > 0 and last_turn is not None:
                    turn_prompt = (
                        f"上一档位（{last_tier}/{last_model}）未能可靠完成任务（状态={last_turn.status}，错误={last_turn.error}）。"
                        f"请先观察当前真实桌面与文件状态（严禁重复执行已完成的文件写入等副作用动作），再完成剩余目标：\n{turn_prompt}"
                    )

                turn = session.send_turn(
                    turn_prompt,
                    timeout_s=max(0, timeout_s - (time.perf_counter() - t0)),
                    reset_on_error=True,
                    cancel_event=self._cancel_ev,
                    trim_after_turn=False,
                )
                last_turn = turn
                last_tier = tier_name
                last_model = model_slug

                verified_ok = (turn.status == "SUCCESS" and not self._cancel_ev.is_set()
                               and not is_kill_switch_active())
                verify_note = ""
                if verified_ok and verifier is None and self._session_factory is None:
                    verified_ok = False
                    verify_note = "模型已返回，尚无独立桌面验证"
                if verified_ok and verifier is not None:
                    verify_start = time.perf_counter()
                    verified_ok, verify_note = verifier(turn.response)
                    turn.timing["verify_ms"] = round((time.perf_counter() - verify_start) * 1000, 1)

                fallback_chain_executed.append({
                    "attempt": attempt_idx + 1,
                    "tier": tier_name,
                    "model": model_slug,
                    "status": turn.status,
                    "verified_ok": verified_ok,
                    "verify_note": verify_note,
                    "wall_ms": turn.wall_ms,
                    "delta_tokens": turn.delta_usage.total_tokens,
                    "tool_calls": len(turn.tool_calls),
                })

                if verified_ok:
                    self._emit_step(on_step, "done", f"任务成功 [{tier_name}/{model_slug}] ({turn.wall_ms}ms)")
                    return TaskOutcome(
                        mode=tier_name,
                        success=True,
                        response=turn.response,
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        model_used=model_slug,
                        routing=routing,
                        l0_result=l0_res,
                        agy_result=turn,
                        fallback_triggered=(attempt_idx > 0 or l0_fallback),
                        fallback_chain_executed=fallback_chain_executed,
                        side_effect_replays=l0_res.side_effect_replays if l0_res else 0,
                        meta={"verify_note": verify_note, "keep_awake": dict(keep_awake.record)},
                    )

                if turn.status in ("ABORTED_KILL_SWITCH", "CANCELLED") or self._cancel_ev.is_set() or is_kill_switch_active():
                    self._emit_step(on_step, "aborted", "收到急停/取消信号，已终止在途任务并释放修饰键")
                    return TaskOutcome(
                        mode="cancelled",
                        success=False,
                        response="已由急停或取消指令中止",
                        wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        model_used=model_slug,
                        routing=routing,
                        l0_result=l0_res,
                        agy_result=turn,
                        fallback_triggered=(attempt_idx > 0 or l0_fallback),
                        fallback_chain_executed=fallback_chain_executed,
                    )

                # Only a rejected, undispatched turn or a pure response that failed
                # an independent verifier may proceed to a different model.
                if not safe_to_switch(turn, verifier is not None and not verified_ok):
                    self._emit_step(on_step, "unverified", verify_note or "操作结果未确认，停止自动重试")
                    break
                self._emit_step(
                    on_step,
                    "fallback",
                    f"档位 [{tier_name}/{model_slug}] 未通过（{turn.status} {verify_note}），准备降级回退...",
                )

            return TaskOutcome(
                mode=last_tier,
                success=False,
                response=((verify_note + "。 " if verify_note else "") + (last_turn.response or last_turn.error or "执行失败") if last_turn else "执行失败"),
                wall_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                model_used=last_model,
                routing=routing,
                l0_result=l0_res,
                agy_result=last_turn,
                fallback_triggered=(len(fallback_chain_executed) > 1 or l0_fallback),
                fallback_chain_executed=fallback_chain_executed,
                side_effect_replays=l0_res.side_effect_replays if l0_res else 0,
                meta={"keep_awake": dict(keep_awake.record)},
            )

    def _public_web(self, prompt, mode, routing, on_step):
        from src.skills import browser_dom, public_web
        used = "none"
        meta = {}

        def check():
            if not self._wait_if_paused(on_step) or not browser_dom.safe():
                raise InterruptedError("网页任务已停止")

        try:
            check()
            command, args = public_web.parse(prompt)
            if command == "question":
                if mode not in ("auto", "flash"):
                    raise ProviderBlocked("请选自动分层或智谱，或使用准确章节名。未调用其他模型")
                self._emit_step(on_step, "classify", "智谱只读选择 Python 教程章节",
                                tier="flash", model=FLASH_MODEL)
                provider = self.providers.resolve(FLASH_MODEL)
                before = provider.calls
                warmup = None
                # After idle expiry the owner thread still exists, but its browser has gone.
                if (provider.health().configured and browser_dom.available_mb() >= 1200
                        and (self.l0.dom is None or not self.l0.dom.live.is_set())):
                    if self.l0.dom is None:
                        self.l0.dom = browser_dom.DomSession()
                    warmup = self.l0.dom.submit((None, "prepare", None), check, None)
                    self._emit_step(on_step, "prepare", "正在并行启动隔离 Edge，尚未访问网页")
                try:
                    decision = provider.select_chapter(args, check)
                finally:
                    if provider.calls != before:
                        used = FLASH_MODEL
                    if warmup is not None:
                        try:
                            self.l0.dom.wait(warmup)
                        except InterruptedError:
                            raise
                        except Exception:
                            raise ProviderBlocked("隔离 Edge 启动失败，已停止") from None
                meta.update(flash_ms=decision.ms, flash_tokens=decision.tokens, cached=decision.cached)
                if decision.label not in public_web.CHAPTERS:
                    raise ProviderBlocked("智谱无法确定唯一章节，未访问网页")
                command, args = "docs", decision.label
                self._emit_step(on_step, "topic", ("命中缓存" if decision.cached else "智谱建议")
                                + f" · {args} · {decision.ms} ms · {decision.tokens} tokens")
            check()
            with ReversibleKeepAwake():
                result = browser_dom.execute(prompt, self.l0, public_task=(command, args))
            check()
            return TaskOutcome("public_web", result.success, result.extracted_result or result.failure_reason,
                               0, model_used=used, routing=routing, meta=meta, l0_result=result)
        except (browser_dom.Denied, ProviderBlocked) as exc:
            return TaskOutcome("blocked", False, str(exc), 0, model_used=used, routing=routing, meta=meta)

    def close(self) -> None:
        for sess in list(self._sessions.values()):
            try:
                sess.close()
            except Exception:
                pass
        self._sessions.clear()
        self.flash.close()
        if self.l0.dom is not None:
            self.l0.dom.close()
        self.kill_switch.stop()
