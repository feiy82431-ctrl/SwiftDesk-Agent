"""Native Windows tray and Tk overlay with per-launch IPC and local approvals."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import secrets
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
from uuid import uuid4
from typing import Any
import psutil

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.common.dpi import enable_per_monitor_dpi_aware_v2
from src.common.paths import CONFIG_DIR, LOGS_DIR, SKILLS_L0_DIR
from src.host.agy_session import query_agy_usage
from src.verifiers.task_results import verifier_for
from src.orchestrator import SwiftDeskOrchestrator, TaskOutcome
from src.safety.approval_gate import ApprovalCoordinator
from src.safety.desktop_guard import probe_desktop_state
from src.safety.kill_switch import (
    get_stuck_modifiers,
    get_signal_trace,
    is_f12_kill_enabled,
    is_kill_switch_active,
    set_f12_kill_enabled,
)
from src.skills.experience import quality, trace
from src.skills.skill_draft import (
    generate_skill_draft_from_history,
    save_validated_skill_draft,
    validate_skill_draft_yaml,
)
from src.ui import voice_input
from src.ui.private_runtime import single_client, private_json
from src.ui.hotkeys import PRESET_DEFS, RuntimeHotkeyManager
from src.ui.win32_tray import Win32TrayIcon

enable_per_monitor_dpi_aware_v2()

DEFAULT_RUNTIME_IPC_FILE = CONFIG_DIR / "ui_ipc_runtime.json"
HISTORY_FILE = LOGS_DIR / "ui_task_history.jsonl"

COLORS = {
    "bg": "#0F172A",
    "surface": "#1E293B",
    "surface_alt": "#263449",
    "border": "#334155",
    "text": "#F1F5F9",
    "muted": "#94A3B8",
    "accent": "#38BDF8",
    "ok": "#22C55E",
    "warn": "#F59E0B",
    "danger": "#EF4444",
}

DESKTOP_START_MODE = "long_default"  # Helium. Explicit modes and local skills take priority.
MODE_LABELS = [
    ("自动分层", "auto"),
    ("氢 (Hydrogen)", "short_pilot"),
    ("氦 (Helium)", "long_default"),
    ("复杂(Neon)", "complex"),
    ("智谱轻量", "flash"),
]


class SwiftDeskRuntimeController:
    """Thread-safe controller bridging Local 127.0.0.1 IPC, Hook Approval Bridge, UI & Orchestrator."""

    def __init__(
        self,
        engine_profile: str = "hcu",
        start_kill_switch: bool = True,
        session_factory: Any = None,
        runtime_ipc_file: Path | None = None,
        history_file: Path | None = None,
        enable_f12_kill: bool = True,
    ) -> None:
        self.token = secrets.token_hex(16)
        self.runtime_ipc_file = runtime_ipc_file or DEFAULT_RUNTIME_IPC_FILE
        self.history_file = history_file or HISTORY_FILE
        self._lock = threading.RLock()
        self._closed = False
        self._voice_stop: threading.Event | None = None
        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()

        self.approval = ApprovalCoordinator(prompt_handler=self._handle_approval_request, default_timeout_s=25.0)
        self.orchestrator = SwiftDeskOrchestrator(
            engine_profile=engine_profile,
            enable_l0=True,
            start_kill_switch=start_kill_switch,
            approval_coordinator=self.approval,
            session_factory=session_factory,
            ui_runtime_file=str(self.runtime_ipc_file),
            decorate_desktop_prompt=True,
        )
        self._state: str = "idle"  # "idle" | "running" | "paused" | "awaiting_approval"
        self._current_task_id: str | None = None
        self._current_prompt: str = ""
        self.selected_mode = "auto"
        self._current_mode: str = self.selected_mode
        self._active_tier: str = "idle"
        self._active_model: str = "none"
        self._task_started_at: float | None = None
        self._steps: deque[dict[str, Any]] = deque(maxlen=160)
        self._history: deque[dict[str, Any]] = deque(maxlen=60)
        self._last_outcome: dict[str, Any] | None = None
        self._first_dispatch_ms: float | None = None
        self._last_overlay_ms: float | None = None
        self._worker_thread: threading.Thread | None = None

        # Pending interactive approval (shared by orchestrator & PreToolUse Hook bridge)
        self._approval_lock = threading.Lock()
        self._pending_approval: dict[str, Any] | None = None
        self._pending_approval_event: threading.Event | None = None
        self._pending_approval_result: bool = False
        self._hook_approval_counter: int = 0

        self._host_proc = psutil.Process()
        self._hcu_rss_cache_mb: float = 0.0
        self._core_rss_cache_mb: float = 0.0
        self._hcu_rss_cache_ts: float = 0.0
        self._load_persisted_history()
        if start_kill_switch:
            set_f12_kill_enabled(enable_f12_kill)
            self.orchestrator.kill_switch.register_callback(self._on_kill_switch_fired)

    @staticmethod
    def _history_metadata(rec):
        return {k: rec[k] for k in ("task_id", "ts", "requested_mode", "executed_mode",
                "model_used", "success", "wall_ms", "fallback_triggered", "side_effect_replays",
                "tool_call_count", "delta_tokens", "skill_revision", "verified_actions") if k in rec}

    def _load_persisted_history(self) -> None:
        if not self.history_file.exists():
            return
        try:
            with self.history_file.open("rb") as history:
                end = history.seek(0, 2)
                history.seek(max(0, end - 131072))
                if end > 131072:
                    history.readline(131072)
                lines = history.read(131072).decode("utf-8", errors="replace").splitlines()
            for ln in reversed(lines[-50:]):
                if ln.strip():
                    self._history.append(self._history_metadata(json.loads(ln)))
        except Exception:
            pass

    def _persist_history_record(self, rec: dict[str, Any]) -> None:
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.history_file, "a", encoding="utf-8") as fp:
                fp.write(json.dumps(self._history_metadata(rec), ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _on_kill_switch_fired(self, ms: float) -> None:
        with self._lock:
            if not is_kill_switch_active() or self._closed:
                return
            if self._voice_stop:
                self._voice_stop.set()
            self.orchestrator._cancel_ev.set()
            self.orchestrator.resume()
            if self._state == "idle":
                self._state = "blocked"
        self._push_step({
            "ts": time.strftime("%H:%M:%S"),
            "stage": "kill_switch",
            "message": f"急停触发 ({ms:.2f}ms) — 已请求停止，正在检查修饰键",
            "active_app": "",
            "active_window": "",
        })
        # Also deny any open approval modal immediately on emergency stop
        with self._approval_lock:
            if self._pending_approval_event:
                self._pending_approval_result = False
                self._pending_approval_event.set()
        self._ui_queue.put(("kill_fired", self._current_task_id))

    def _push_step(self, step: dict[str, Any]) -> None:
        with self._lock:
            step = dict(step, task_id=self._current_task_id)
            if step.get("stage") == "paused" and self._state == "pausing":
                self._state = "paused"
            if (self._first_dispatch_ms is None and self._task_started_at is not None and
                    (step.get("stage") == "l0_step" or
                     (step.get("stage") == "tool" and step.get("state") in ("RUNNING", "ACTIVE")
                      and str(step.get("tool", "")).startswith(("mcp_sd_core_", "mcp_sd_hcu_"))))):
                self._first_dispatch_ms = round((time.perf_counter() - self._task_started_at) * 1000, 2)
            self._steps.append(step)
            if step.get("tier"):
                self._active_tier = str(step["tier"])
            if step.get("model"):
                self._active_model = str(step["model"])
        self._ui_queue.put(("step", step))

    def _handle_approval_request(self, payload: dict[str, Any]) -> bool:
        ev = threading.Event()
        now = time.monotonic()
        end = min(float(payload.get("deadline", now + 25)), now + float(payload.get("timeout_s", 25)))
        if not now < end <= now + 25.001 or self._closed or self.orchestrator._cancel_ev.is_set() or is_kill_switch_active():
            return False
        payload = dict(payload, deadline=end)
        with self._approval_lock, self._lock:
            if (self._pending_approval is not None or self._state in ("blocked", "cancelling")
                    or self._closed or is_kill_switch_active() or self.orchestrator._cancel_ev.is_set()):
                return False
            self._pending_approval = dict(payload)
            self._pending_approval_event = ev
            self._pending_approval_result = False
            prev_state = self._state
            task_id = self._current_task_id
            self._state = "awaiting_approval"

        self._ui_queue.put(("approval_modal", dict(payload)))
        resolved = ev.wait(timeout=max(0, end - time.monotonic()))

        with self._approval_lock, self._lock:
            approved = bool(resolved and self._pending_approval_result and time.monotonic() < end
                            and self._current_task_id == task_id and self._state == "awaiting_approval"
                            and not self._closed and not is_kill_switch_active()
                            and not self.orchestrator._cancel_ev.is_set())
            self._pending_approval = None
            self._pending_approval_event = None
            if self._current_task_id == task_id and self._state == "awaiting_approval":
                self._state = "blocked" if is_kill_switch_active() else prev_state

        self._ui_queue.put(("approval_closed", {"request_id": payload["request_id"], "approved": approved}))
        return approved

    def handle_hook_approval(self, req: dict[str, Any]) -> dict[str, Any]:
        """Synchronous fail-closed handler called by `.agents/hooks/pre_tool_guard.py` via 127.0.0.1."""
        with self._approval_lock:
            self._hook_approval_counter += 1
            req_id = f"hook_apr_{int(time.time() * 1000)}_{self._hook_approval_counter}"

        rule_name = str(req.get("rule_name") or "high_risk_tool")
        tool_name = str(req.get("tool_name") or "unknown_tool")
        timeout_s = req.get("timeout_s", 25.0)
        if type(timeout_s) not in (float, int) or not 0 < timeout_s <= 25:
            return {"ok": False, "approved": False, "decision": "deny", "reason": "invalid_deadline"}
        payload = {
            "request_id": req_id,
            "source": "PreToolUseHook",
            "tool_name": tool_name,
            "rule_name": rule_name,
            "title_cn": f"工具层高危拦截 [{rule_name}] ({tool_name})",
            "reason": str(req.get("reason") or f"PreToolUse 拦截高危调用 {tool_name}"),
            "matched_snippet": str(req.get("matched") or ""),
            "action_summary": f"工具: {tool_name}\n参数: {str(req.get('args_summary') or '')}",
            "timeout_s": timeout_s,
        }
        self._push_step({
            "ts": time.strftime("%H:%M:%S"),
            "stage": "hook_approval_required",
            "message": f"PreToolUse 拦截高危工具 `{tool_name}` [{rule_name}]，等待人工确认...",
            "active_app": "",
            "active_window": "",
        })
        approved = self._handle_approval_request(payload)
        self._push_step({
            "ts": time.strftime("%H:%M:%S"),
            "stage": "hook_approval_decided",
            "message": f"高危工具 `{tool_name}` 人工决策：{'允许' if approved else '拒绝 (Fail-Closed)'}",
            "active_app": "",
            "active_window": "",
        })
        return {
            "ok": True,
            "request_id": req_id,
            "approved": approved,
            "decision": "allow" if approved else "deny",
            "reason": "explicit_user_approved_via_desktop_modal" if approved else "denied_or_timed_out_in_desktop_modal",
        }

    def resolve_approval(self, request_id: str, approved: bool) -> bool:
        with self._approval_lock:
            if not self._pending_approval or self._pending_approval.get("request_id") != request_id:
                return False
            ev = self._pending_approval_event
            if (not ev or ev.is_set() or type(approved) is not bool or self._closed or
                    time.monotonic() >= self._pending_approval["deadline"] or
                    is_kill_switch_active() or self.orchestrator._cancel_ev.is_set()):
                return False
            self._pending_approval_result = approved
            ev.set()
            return True

    def approval_active(self, request_id: str) -> bool:
        with self._approval_lock:
            return bool(self._pending_approval and self._pending_approval["request_id"] == request_id
                        and not self._pending_approval_event.is_set()
                        and self._pending_approval["deadline"] > time.monotonic())

    def get_rss_breakdown(self, force_scan: bool = False) -> dict[str, float]:
        host_rss = self._host_proc.memory_info().rss
        ks_rss = 0
        if self.orchestrator.kill_switch.daemon_pid:
            try:
                ks_rss = psutil.Process(self.orchestrator.kill_switch.daemon_pid).memory_info().rss
            except Exception:
                pass
        now = time.perf_counter()
        if force_scan or (now - self._hcu_rss_cache_ts) >= 2.0:
            hcu_rss = 0
            core_rss = 0
            agy_pids = self.orchestrator.get_active_agy_pids()
            seen_hcu: set[int] = set()
            for apid in agy_pids:
                try:
                    for ch in psutil.Process(apid).children(recursive=True):
                        if ch.pid in seen_hcu:
                            continue
                        try:
                            nm = ch.name().lower()
                            if nm in ("computer-use.exe", "computer-use-windows-provider.exe"):
                                seen_hcu.add(ch.pid)
                                hcu_rss += ch.memory_info().rss
                            elif nm in ("python.exe", "pythonw.exe") and any(
                                    Path(arg).name.casefold() in ("swiftdesk_core_mcp.py", "hcu_guard.py")
                                    for arg in ch.cmdline()):
                                seen_hcu.add(ch.pid)
                                core_rss += ch.memory_info().rss
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            continue
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            self._hcu_rss_cache_mb = round(hcu_rss / (1024 * 1024), 1)
            self._core_rss_cache_mb = round(core_rss / 1048576, 1)
            self._hcu_rss_cache_ts = now

        self_total = (host_rss + ks_rss) / (1024 * 1024)
        hcu_mb = self._hcu_rss_cache_mb
        dom_mb = getattr(self.orchestrator.l0.dom, "rss_mb", 0.0)
        return {
            "host_private_mb": round(self._host_proc.memory_info().private / 1048576, 1),
            "host_handles": self._host_proc.num_handles(),
            "host_threads": self._host_proc.num_threads(),
            "ui_self_rss_mb": round(self_total, 1),
            "hcu_rss_mb": hcu_mb,
            "core_rss_mb": self._core_rss_cache_mb,
            "dom_rss_mb": dom_mb,
            "total_swiftdesk_rss_mb": round(self_total + hcu_mb + self._core_rss_cache_mb + dom_mb, 1),
        }

    def get_rss_mb(self) -> float:
        return self.get_rss_breakdown()["ui_self_rss_mb"]

    def get_status(self) -> dict[str, Any]:
        probe = probe_desktop_state(include_ram=True)
        rss = self.get_rss_breakdown()
        with self._approval_lock:
            pending_apr = dict(self._pending_approval) if self._pending_approval else None
        with self._lock:
            elapsed = round((time.perf_counter() - self._task_started_at) * 1000.0, 1) if (self._task_started_at and self._state in ("running", "paused", "pausing", "cancelling", "awaiting_approval")) else 0.0
            return {
                "ok": True,
                "app": "SwiftDesk Agent",
                "pid": self._host_proc.pid,
                "rss_mb": rss["ui_self_rss_mb"],
                "host_private_mb": rss["host_private_mb"],
                "host_handles": rss["host_handles"],
                "host_threads": rss["host_threads"],
                "action_stage": get_signal_trace()["current_stage"],
                "overlay_toggle_ms": self._last_overlay_ms,
                "hcu_rss_mb": rss["hcu_rss_mb"],
                "core_rss_mb": rss["core_rss_mb"],
                "dom_rss_mb": rss["dom_rss_mb"],
                "total_swiftdesk_rss_mb": rss["total_swiftdesk_rss_mb"],
                "system_avail_ram_mb": probe.get("avail_ram_mb", 0.0),
                "state": self._state,
                "current_task_id": self._current_task_id,
                "current_prompt": self._current_prompt,
                "current_mode": self._current_mode,
                "active_tier": self._active_tier,
                "active_model": self._active_model,
                "elapsed_ms": elapsed,
                "kill_switch_active": is_kill_switch_active(),
                "f12_kill_enabled": is_f12_kill_enabled(),
                "stuck_modifiers": get_stuck_modifiers(),
                "desktop_locked": bool(probe.get("locked")),
                "active_app": probe.get("fg_proc") or "",
                "active_window": probe.get("fg_title") or "",
                "steps": list(self._steps),
                "pending_approval": pending_apr,
                "last_outcome": dict(self._last_outcome) if self._last_outcome else None,
            }

    def list_skills(self) -> list[dict[str, Any]]:
        self.orchestrator.l0.reload()
        skills = self.orchestrator.l0.list_skills(include_disabled=True)
        history = self.get_history()
        for item in skills:
            item["quality"] = quality(history, item["revision"])
        return skills

    def toggle_skill(self, skill_id: str, enabled: bool) -> tuple[bool, str]:
        ok, msg = self.orchestrator.l0.set_skill_enabled(skill_id, enabled)
        if ok:
            self._ui_queue.put(("skills_changed", None))
        return ok, msg

    def delete_skill(self, skill_id: str) -> tuple[bool, str]:
        safe_id = str(skill_id or "").strip()
        if not safe_id or "/" in safe_id or "\\" in safe_id or ".." in safe_id:
            return False, "invalid_skill_id"
        for p in SKILLS_L0_DIR.glob("*.yaml"):
            try:
                import yaml
                data = yaml.safe_load(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id") == safe_id:
                    p.unlink()
                    self.orchestrator.l0.reload()
                    self._ui_queue.put(("skills_changed", None))
                    return True, f"deleted {p.name}"
            except Exception:
                continue
        return False, f"skill_not_found:{safe_id}"

    def get_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history)

    def submit_task(
        self,
        prompt: str,
        mode: str | None = None,
        allow_l0: bool = True,
        pre_check_high_risk: bool = True,
        timeout_s: float = 120.0,
        local_only: bool = False,
        skill_id: str | None = None,
    ) -> dict[str, Any]:
        p = (prompt or "").strip()
        if not p:
            return {"ok": False, "error": "empty_prompt"}
        with self._lock:
            if self._voice_stop:
                return {"ok": False, "error": "voice_input_active"}
            if self._state != "idle" or self._pending_approval or (self._worker_thread and self._worker_thread.is_alive()):
                return {"ok": False, "error": "task_already_running", "current_task_id": self._current_task_id}
            if self._closed or not self.orchestrator.ready_for_task():
                return {"ok": False, "error": "guard_not_ready"}
            if mode is None:
                mode = self.selected_mode
            if not 0 < timeout_s < float("inf") or mode not in ("auto", "short_pilot", "long_default", "complex", "fast", "flash"):
                return {"ok": False, "error": "invalid_task_options"}
            task_id = "ui_" + uuid4().hex
            self._state = "running"
            self._current_task_id = task_id
            self._current_prompt = p
            self._current_mode = mode
            self._active_tier = "routing"
            self._active_model = "pending"
            self._first_dispatch_ms = None
            self._task_started_at = time.perf_counter()
            self._steps.clear()
            self._last_outcome = None

        self._push_step({
            "ts": time.strftime("%H:%M:%S"),
            "stage": "submitted",
            "message": f"接收指令 [{mode} | L0={'开' if allow_l0 else '关'}]：{p[:90]}",
            "active_app": "",
            "active_window": "",
        })

        def _run() -> None:
            outcome: TaskOutcome | None = None
            try:
                outcome = self.orchestrator.run_task(
                    prompt=p,
                    mode=mode,
                    allow_l0=allow_l0,
                    timeout_s=timeout_s,
                    on_step=self._push_step,
                    pre_check_high_risk=True,
                    verifier=verifier_for(p) if self.orchestrator._session_factory is None else None,
                    local_only=local_only, skill_id=skill_id,
                    allow_fallback=not (local_only or skill_id or os.environ.get("SWIFTDESK_TEST_SCOPE") == "office"),
                )
            except Exception as exc:
                outcome = TaskOutcome(
                    mode="error",
                    success=False,
                    response=f"执行异常：{exc}",
                    wall_ms=0.0,
                )
            finally:
                # Measure once, before any optional trimming. Do not force working sets cold.
                trim_info = {"trimmed_count": 0, "policy": "manual"}
                try:
                    rss_after = self.get_rss_breakdown(force_scan=True)
                except psutil.Error:
                    rss_after = {"unavailable": True}
                rec = {
                    "task_id": task_id,
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "prompt": p,
                    "requested_mode": mode,
                    "skill_revision": (outcome.l0_result.skill_revision if outcome and outcome.l0_result else ""),
                    "verified_actions": (trace(outcome.l0_result) if outcome and outcome.success else []),
                    "executed_mode": outcome.mode if outcome else "error",
                    "model_used": outcome.model_used if outcome else "none",
                    "success": bool(outcome.success) if outcome else False,
                    "wall_ms": outcome.wall_ms if outcome else 0.0,
                    "first_dispatch_ms": self._first_dispatch_ms,
                    "cloud_timing": (outcome.agy_result.timing if outcome and outcome.agy_result else
                                     {k: outcome.meta[k] for k in ("flash_ms", "cached") if k in outcome.meta}
                                     if outcome else {}),
                    "timing": ([{"action": s["action"], "ms": s["ms"]}
                                for s in outcome.l0_result.step_logs] if outcome and outcome.l0_result else []),
                    "response": (outcome.response if outcome else "")[:360],
                    "fallback_triggered": bool(outcome.fallback_triggered) if outcome else False,
                    "side_effect_replays": int(outcome.side_effect_replays) if outcome else 0,
                    "tool_call_count": (sum(a["tool_calls"] for a in outcome.fallback_chain_executed)
                                        if outcome and outcome.fallback_chain_executed else 0),
                    "delta_tokens": (sum(a["delta_tokens"] for a in outcome.fallback_chain_executed)
                                     if outcome and outcome.fallback_chain_executed else
                                     (outcome.meta.get("flash_tokens") or 0) if outcome else 0),
                    "memory_trim": trim_info,
                    "post_rss": rss_after,
                    "approval": (
                        {
                            "rule_name": outcome.approval_record.rule_name,
                            "approved": outcome.approval_record.approved,
                            "decided_by": outcome.approval_record.decided_by,
                        }
                        if (outcome and outcome.approval_record)
                        else None
                    ),
                }
                with self._lock:
                    if is_kill_switch_active() or self.orchestrator._cancel_ev.is_set():
                        rec["success"] = False
                        if rec["executed_mode"] != "blocked":
                            rec.update(executed_mode="cancelled", response="操作已取消，请核实中止前的状态")
                    if is_kill_switch_active():
                        self.orchestrator.kill_switch.wait_modifier_release_done(0.25)
                        rec["stop_trace"] = get_signal_trace()
                        rec["stuck_at_stop"] = get_stuck_modifiers()
                    ready = self.orchestrator.reset_after_abort()
                    rec["guard_ready"] = ready
                    if not rec["success"]:
                        rec["verified_actions"] = []
                    self._persist_history_record(rec)
                    self._last_outcome = rec
                    self._history.appendleft(rec)
                    self._state = "idle" if ready else "blocked"
                    self._active_tier = "idle"
                    self._active_model = "none"
                    self._task_started_at = None
                    self._worker_thread = None
                self._ui_queue.put(("task_done", rec))

        with self._lock:
            self._worker_thread = threading.Thread(target=_run, name="SwiftDeskTaskWorker", daemon=True)
            try:
                self._worker_thread.start()
            except RuntimeError:
                self._worker_thread = None
                self._state = "blocked"
                raise
        return {"ok": True, "task_id": task_id}

    def pause(self) -> dict[str, Any]:
        with self._lock:
            if self._state == "running":
                self.orchestrator.pause()
                self._state = "pausing"
            return {"ok": self._state in ("pausing", "paused"), "state": self._state}

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self._state in ("pausing", "paused"):
                self.orchestrator.resume()
                self._state = "running"
            return {"ok": self._state == "running", "state": self._state}

    def cancel(self) -> dict[str, Any]:
        with self._approval_lock:
            with self._lock:
                if self._voice_stop:
                    self._voice_stop.set()
                if self._task_started_at is not None and self._state not in ("idle", "blocked", "cancelling"):
                    self._state = "cancelling"
                    self.orchestrator.cancel_current()
                if self._pending_approval_event:
                    self._pending_approval_result = False
                    self._pending_approval_event.set()
        return {"ok": True}

    def reset_kill_switch_state(self) -> dict[str, Any]:
        with self._lock:
            if self._state not in ("idle", "blocked") or self._worker_thread:
                return {"ok": False, "error": "task_in_progress"}
            ready = self.orchestrator.reset_after_abort()
            self._state = "idle" if ready else "blocked"
        return {"ok": ready, "kill_switch_active": is_kill_switch_active(), "stuck_modifiers": get_stuck_modifiers()}

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel()
        wt = self._worker_thread
        if wt and wt.is_alive():
            wt.join(timeout=3.0)
            if wt.is_alive():
                return
        self.orchestrator.close()


class LocalIPCServer:
    """Strictly `127.0.0.1`-only JSON HTTP IPC server with per-launch random token auth."""

    def __init__(
        self,
        controller: SwiftDeskRuntimeController,
        host: str = "127.0.0.1",
        port: int = 18765,
        hotkeys: RuntimeHotkeyManager | None = None,
        on_show_ui: Any = None,
        on_hide_ui: Any = None,
        on_shutdown: Any = None,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("SwiftDesk IPC MUST bind strictly to 127.0.0.1")
        self.controller = controller
        self.hotkeys = hotkeys
        self.host = "127.0.0.1"
        self.requested_port = port
        self.on_show_ui = on_show_ui
        self.on_hide_ui = on_hide_ui
        self.on_shutdown = on_shutdown
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def start(self) -> int:
        ctrl = self.controller
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                tok = self.headers.get("X-SwiftDesk-Token", "")
                if not tok.isascii() or not secrets.compare_digest(tok, ctrl.token):
                    self._send_json(401, {"ok": False, "error": "unauthorized_missing_or_invalid_token"})
                    return False
                return True

            def _read_body(self) -> dict[str, Any]:
                clen = int(self.headers.get("Content-Length", "0") or 0)
                if clen <= 0:
                    return {}
                if clen > 128 * 1024:
                    raise ValueError("body too large")
                body = json.loads(self.rfile.read(clen).decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("object required")
                return body

            def do_GET(self) -> None:
                if self.path == "/health":
                    st = ctrl.get_status()
                    self._send_json(200, {
                        "ok": True,
                        "app": st["app"],
                        "pid": st["pid"],
                        "rss_mb": st["rss_mb"],
                        "hcu_rss_mb": st["hcu_rss_mb"],
                        "dom_rss_mb": st["dom_rss_mb"],
                        "total_swiftdesk_rss_mb": st["total_swiftdesk_rss_mb"],
                        "state": st["state"],
                        "desktop_locked": st["desktop_locked"],
                        "kill_switch_active": st["kill_switch_active"],
                        "f12_kill_enabled": st["f12_kill_enabled"],
                        "hotkey": outer.hotkeys.status() if outer.hotkeys else None,
                        "bind": f"127.0.0.1:{outer.port}",
                    })
                    return
                if not self._check_auth():
                    return
                if self.path == "/task/status":
                    self._send_json(200, ctrl.get_status())
                elif self.path == "/skills":
                    self._send_json(200, {"ok": True, "skills": ctrl.list_skills()})
                elif self.path == "/history":
                    self._send_json(200, {"ok": True, "history": [ctrl._history_metadata(r) for r in ctrl.get_history()]})
                elif self.path == "/hotkeys":
                    self._send_json(200, {
                        "ok": True,
                        "hotkey": outer.hotkeys.status() if outer.hotkeys else None,
                        "f12_kill_enabled": is_f12_kill_enabled(),
                    })
                elif self.path == "/providers":
                    self._send_json(200, {"ok": True, "providers": [
                        asdict(h) for h in ctrl.orchestrator.providers.health()]})
                elif self.path == "/quota":
                    try:
                        q = ctrl.orchestrator.providers.resolve("gemini-helium-low").quota()
                        self._send_json(200, {
                            "ok": True,
                            "gemini_5h": q.get("gemini_5h"),
                            "gemini_weekly": q.get("gemini_weekly"),
                            "reset_times": q.get("reset_times"),
                        })
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                else:
                    self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:
                if not self._check_auth():
                    return
                try:
                    body = self._read_body()
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"bad_json:{exc}"})
                    return

                if self.path == "/task/submit":
                    timeout = body.get("timeout_s", 120.0)
                    if type(timeout) not in (int, float) or not isinstance(body.get("prompt"), str):
                        self._send_json(400, {"ok": False, "error": "invalid_task_options"})
                        return
                    res = ctrl.submit_task(
                        prompt=str(body.get("prompt") or ""),
                        mode=body.get("mode"),
                        allow_l0=bool(body.get("allow_l0", True)),
                        pre_check_high_risk=True,
                        local_only=body.get("local_only") is True,
                        timeout_s=timeout,
                    )
                    self._send_json(200 if res.get("ok") else 409, res)
                elif self.path == "/task/pause":
                    self._send_json(200, ctrl.pause())
                elif self.path == "/task/resume":
                    self._send_json(200, ctrl.resume())
                elif self.path == "/task/cancel":
                    self._send_json(200, ctrl.cancel())
                elif self.path == "/kill_switch/reset":
                    self._send_json(200, ctrl.reset_kill_switch_state())
                elif self.path == "/hook/approval":
                    res = ctrl.handle_hook_approval(body)
                    self._send_json(200, res)
                elif self.path == "/approval/decide":
                    if body.get("approved") is not False:
                        self._send_json(403, {"ok": False, "error": "local_confirmation_required"})
                        return
                    ok = ctrl.resolve_approval(str(body.get("request_id") or ""), False)
                    self._send_json(200 if ok else 404, {"ok": ok})
                elif self.path == "/skills/toggle":
                    if body.get("enabled") is not False:
                        self._send_json(403, {"ok": False, "error": "local_confirmation_required"})
                        return
                    ok, msg = ctrl.toggle_skill(str(body.get("skill_id") or ""), False)
                    self._send_json(200 if ok else 404, {"ok": ok, "detail": msg})
                elif self.path == "/skills/delete":
                    self._send_json(403, {"ok": False, "error": "local_confirmation_required"})
                elif self.path == "/skills/draft/generate":
                    try:
                        item = next((r for r in ctrl.get_history() if r.get("task_id") == body.get("task_id")), {})
                        yaml_txt = generate_skill_draft_from_history(item)
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "yaml": yaml_txt})
                elif self.path == "/skills/draft/validate":
                    vr = validate_skill_draft_yaml(str(body.get("yaml") or ""))
                    self._send_json(200, {"ok": vr.valid, "errors": vr.errors, "warnings": vr.warnings})
                elif self.path == "/skills/draft/save":
                    saved, vr, path = save_validated_skill_draft(
                        str(body.get("yaml") or ""),
                        overwrite=False,
                    )
                    if saved:
                        ctrl.orchestrator.l0.reload()
                        ctrl._ui_queue.put(("skills_changed", None))
                    self._send_json(200 if saved else 400, {
                        "ok": saved,
                        "path": str(path) if path else None,
                        "errors": vr.errors,
                        "warnings": vr.warnings,
                    })
                elif self.path == "/hotkeys/set":
                    out_obj: dict[str, Any] = {"ok": True}
                    if "preset" in body and outer.hotkeys:
                        try:
                            out_obj["hotkey"] = outer.hotkeys.switch_preset(str(body["preset"]))
                        except ValueError as ve:
                            self._send_json(400, {"ok": False, "error": str(ve)})
                            return
                    if "f12_kill" in body:
                        set_f12_kill_enabled(bool(body["f12_kill"]))
                    out_obj["f12_kill_enabled"] = is_f12_kill_enabled()
                    ctrl._ui_queue.put(("hotkeys_changed", out_obj))
                    self._send_json(200, out_obj)
                elif self.path == "/ui/show":
                    if outer.on_show_ui:
                        outer.on_show_ui()
                    self._send_json(200, {"ok": True})
                elif self.path == "/ui/hide":
                    if outer.on_hide_ui:
                        outer.on_hide_ui()
                    self._send_json(200, {"ok": True})
                elif self.path == "/shutdown":
                    self._send_json(200, {"ok": True, "shutting_down": True})
                    if outer.on_shutdown:
                        threading.Thread(target=outer.on_shutdown, daemon=True).start()
                else:
                    self._send_json(404, {"ok": False, "error": "not_found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", self.requested_port), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, name="SwiftDeskLocalIPC", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None


def _create_root():
    """Retry one transient Tcl bootstrap read before registering UI callbacks."""
    try:
        return tk.Tk()
    except tk.TclError as exc:
        message = str(exc)
        if not message.startswith(("Can't find a usable init.tcl", "Can't find a usable tk.tcl")):
            raise
    return tk.Tk()


class SwiftDeskOverlayApp:
    """Original lightweight dark tabbed floating overlay + native Win32 tray + runtime hotkeys."""

    def __init__(
        self,
        port: int = 18765,
        enable_tray: bool = True,
        start_hidden: bool = False,
        ready_file: str | None = None,
        runtime_ipc_file: str | None = None,
        hotkey_preset: str = "ctrl+alt+space",
        enable_f12_kill: bool = True,
        engine_profile: str = "hcu",
    ) -> None:
        self.runtime_ipc_path = Path(runtime_ipc_file) if runtime_ipc_file else DEFAULT_RUNTIME_IPC_FILE
        self.controller = SwiftDeskRuntimeController(
            engine_profile=engine_profile,
            start_kill_switch=True,
            runtime_ipc_file=self.runtime_ipc_path,
            history_file=(self.runtime_ipc_path.parent / "test_history.jsonl") if runtime_ipc_file else None,
            enable_f12_kill=enable_f12_kill,
        )
        self.hotkeys = RuntimeHotkeyManager(
            preset=hotkey_preset,
            on_toggle_overlay=lambda: self.controller._ui_queue.put(("toggle_ui", time.perf_counter())),
        )
        self.ipc = LocalIPCServer(
            self.controller,
            host="127.0.0.1",
            port=port,
            hotkeys=self.hotkeys,
            on_show_ui=lambda: self.controller._ui_queue.put(("show_ui", None)),
            on_hide_ui=lambda: self.controller._ui_queue.put(("hide_ui", None)),
            on_shutdown=lambda: self.controller._ui_queue.put(("shutdown", None)),
        )
        self.tray: Win32TrayIcon | None = None
        self.enable_tray = enable_tray
        self.start_hidden = start_hidden
        self.ready_file = ready_file
        self._active_modal: tk.Toplevel | None = None
        self._modal_request_id = None
        self._closing = False
        self._poll_timer = None
        self._drag_offset = (0, 0)
        self._skills_cache: list[dict[str, Any]] = []
        self._history_cache: list[dict[str, Any]] = []
        self._last_hud_refresh_ts: float = 0.0

        try:
            self.root = _create_root()
            self.root.withdraw()
            from src.common.dpi import is_per_monitor_v2
            if not is_per_monitor_v2(self.root.winfo_id()):
                raise RuntimeError("窗口 DPI 上下文不是 Per-Monitor v2")
            self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96)
            self._build_ui()
        except Exception:
            try:
                if hasattr(self, "root"):
                    self.root.destroy()
            finally:
                self.controller.close()
            raise

    def _build_ui(self) -> None:
        r = self.root
        r.title("SwiftDesk Agent")
        r.configure(bg=COLORS["bg"])
        r.attributes("-topmost", True)
        width = min(round(730*self.scale), r.winfo_screenwidth()-100)
        height = min(round(590*self.scale), r.winfo_screenheight()-120)
        r.geometry(f"{width}x{height}+50+50")
        r.minsize(min(width, round(640*self.scale)), min(height, round(480*self.scale)))
        r.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

        style = ttk.Style(r)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background=COLORS["bg"], borderwidth=0)
        style.configure("TNotebook.Tab", background=COLORS["surface"], foreground=COLORS["muted"], padding=(12, 5), font=("Microsoft YaHei UI", 9))
        style.map("TNotebook.Tab", background=[("selected", COLORS["surface_alt"])], foreground=[("selected", COLORS["accent"])])

        # Header bar
        hdr = tk.Frame(r, bg=COLORS["surface"], height=42, highlightthickness=1, highlightbackground=COLORS["border"])
        hdr.pack(fill="x", side="top")
        hdr.bind("<ButtonPress-1>", self._start_drag)
        hdr.bind("<B1-Motion>", self._on_drag)

        tk.Label(
            hdr, text="SwiftDesk Agent", bg=COLORS["surface"], fg=COLORS["accent"],
            font=("Microsoft YaHei UI", 11, "bold"), padx=12,
        ).pack(side="left", pady=6)

        self.status_badge = tk.Label(
            hdr, text="● 就绪", bg=COLORS["surface"], fg=COLORS["ok"],
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.status_badge.pack(side="left", padx=6)

        self.tier_badge = tk.Label(
            hdr, text="[待命]", bg=COLORS["surface"], fg=COLORS["muted"],
            font=("Consolas", 8),
        )
        self.tier_badge.pack(side="left", padx=6)

        self.rss_label = tk.Label(
            hdr, text="RSS: -- MB", bg=COLORS["surface"], fg=COLORS["muted"],
            font=("Consolas", 8),
        )
        self.rss_label.pack(side="left", padx=8)

        tk.Button(
            hdr, text="退出", command=self.shutdown, bg=COLORS["surface_alt"], fg=COLORS["danger"],
            bd=0, padx=8, pady=2, font=("Microsoft YaHei UI", 8), cursor="hand2",
        ).pack(side="right", padx=(4, 8), pady=6)
        tk.Button(
            hdr, text="托盘", command=self._hide_to_tray, bg=COLORS["surface_alt"], fg=COLORS["text"],
            bd=0, padx=8, pady=2, font=("Microsoft YaHei UI", 8), cursor="hand2",
        ).pack(side="right", padx=2, pady=6)

        # Notebook tabs
        self.notebook = ttk.Notebook(r)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=6)

        self.tab_exec = tk.Frame(self.notebook, bg=COLORS["bg"])
        self.tab_skills = tk.Frame(self.notebook, bg=COLORS["bg"])
        self.tab_history = tk.Frame(self.notebook, bg=COLORS["bg"])
        self.tab_settings = tk.Frame(self.notebook, bg=COLORS["bg"])

        self.notebook.add(self.tab_exec, text="命令执行")
        self.notebook.add(self.tab_skills, text="L0 技能管理")
        self.notebook.add(self.tab_history, text="任务历史与草稿")
        self.notebook.add(self.tab_settings, text="热键与状态")

        self._build_exec_tab()
        self._build_skills_tab()
        self._build_history_tab()
        self._build_settings_tab()

    def _build_exec_tab(self) -> None:
        t = self.tab_exec
        win_bar = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=4)
        win_bar.pack(fill="x")
        self.active_win_var = tk.StringVar(value="当前目标窗口：待命 | 耗时：0.0s")
        tk.Label(
            win_bar, textvariable=self.active_win_var, bg=COLORS["bg"], fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 8), anchor="w",
        ).pack(fill="x")

        mode_bar = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=4)
        mode_bar.pack(fill="x")
        self.controller.selected_mode = DESKTOP_START_MODE
        self.mode_var = tk.StringVar(value=self.controller.selected_mode)
        self.mode_var.trace_add("write", self._mode_changed)
        for lbl, val in MODE_LABELS:
            tk.Radiobutton(
                mode_bar, text=lbl, variable=self.mode_var, value=val,
                bg=COLORS["bg"], fg=COLORS["text"], selectcolor=COLORS["surface_alt"],
                activebackground=COLORS["bg"], activeforeground=COLORS["accent"],
                font=("Microsoft YaHei UI", 8), indicatoron=False, padx=8, pady=4,
                bd=1, relief="flat", cursor="hand2",
            ).pack(side="left", padx=(0, 6))

        self.l0_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            mode_bar, text="L0 本地优先", variable=self.l0_var,
            bg=COLORS["bg"], fg=COLORS["accent"], selectcolor=COLORS["surface"],
            activebackground=COLORS["bg"], font=("Microsoft YaHei UI", 8),
        ).pack(side="right")

        inp_frame = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=6)
        inp_frame.pack(fill="x")
        self.prompt_entry = tk.Entry(
            inp_frame, width=10, bg=COLORS["surface"], fg=COLORS["text"], insertbackground=COLORS["accent"],
            font=("Microsoft YaHei UI", 10), bd=1, relief="solid",
            highlightthickness=1, highlightbackground=COLORS["border"], highlightcolor=COLORS["accent"],
        )
        self.prompt_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        self.prompt_entry.bind("<Return>", lambda _e: self._on_submit())

        self.prompt_entry.bind("<Control-Return>", self._submit_local)

        self.run_btn = tk.Button(
            inp_frame, text="执行", command=self._on_submit,
            bg=COLORS["accent"], fg="#0F172A", font=("Microsoft YaHei UI", 9, "bold"),
            bd=0, padx=16, pady=6, cursor="hand2",
        )
        self.run_btn.pack(side="right")
        self.voice_btn = tk.Button(
            inp_frame, text="语音 F8", command=self._toggle_voice,
            bg=COLORS["surface_alt"], fg=COLORS["accent"], font=("Microsoft YaHei UI", 9, "bold"),
            bd=0, padx=10, pady=6, cursor="hand2",
        )
        self.voice_btn.pack(side="right", padx=(0, 6))
        self.local_btn = tk.Button(
            inp_frame, text="仅本地 Ctrl+Enter", command=self._submit_local,
            bg=COLORS["surface_alt"], fg=COLORS["text"], font=("Microsoft YaHei UI", 9),
            bd=0, padx=8, pady=6, cursor="hand2",
        )
        self.local_btn.pack(side="right", padx=(0, 6))
        self.root.bind("<KeyRelease-F8>", lambda _e: self._toggle_voice())
        self.root.bind("<Escape>", lambda _e: self._cancel_voice())
        self.root.bind("<Unmap>", lambda e: self._cancel_voice() if e.widget == self.root else None)
        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self._cancel_voice())


        ctrl_bar = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=2)
        ctrl_bar.pack(fill="x")
        self.pause_btn = tk.Button(
            ctrl_bar, text="暂停", command=self._on_toggle_pause,
            bg=COLORS["surface"], fg=COLORS["text"], bd=0, padx=10, pady=4,
            font=("Microsoft YaHei UI", 8), cursor="hand2",
        )
        self.pause_btn.pack(side="left", padx=(0, 6))
        tk.Button(
            ctrl_bar, text="取消任务", command=self._on_cancel,
            bg=COLORS["surface"], fg=COLORS["warn"], bd=0, padx=10, pady=4,
            font=("Microsoft YaHei UI", 8), cursor="hand2",
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            ctrl_bar, text="人工接管", command=self._take_over,
            bg=COLORS["surface_alt"], fg=COLORS["text"], bd=0, padx=10, pady=4,
            font=("Microsoft YaHei UI", 8), cursor="hand2",
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            ctrl_bar, text="急停 (Ctrl+Alt+Esc)", command=self._on_kill,
            bg="#7F1D1D", fg="#FEE2E2", bd=0, padx=10, pady=4,
            font=("Microsoft YaHei UI", 8, "bold"), cursor="hand2",
        ).pack(side="left")

        tk.Button(
            ctrl_bar, text="网页演示", command=self._dom_example,
            bg=COLORS["surface_alt"], fg=COLORS["accent"], bd=0, padx=10, pady=4,
            font=("Microsoft YaHei UI", 8), cursor="hand2",
        ).pack(side="right")
        tk.Button(
            ctrl_bar, text="智谱设置", command=self._flash_settings,
            bg=COLORS["surface_alt"], fg=COLORS["accent"], bd=0, padx=8, pady=4,
            font=("Microsoft YaHei UI", 8), cursor="hand2",
        ).pack(side="right", padx=(0, 6))
        self.progress = tk.StringVar(value="F8 听写 · Ctrl+Enter 仅本地 · 联网试用：网页助手，打开 Python 教程的数据结构")
        tk.Label(t, textvariable=self.progress, bg=COLORS["surface_alt"], fg=COLORS["text"],
                 font=("Microsoft YaHei UI", 9), anchor="w", padx=10, pady=4, width=1).pack(
                     fill="x", padx=8, pady=(3, 0))
        log_frame = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=6)
        log_frame.pack(fill="both", expand=True)
        self.step_text = tk.Text(
            log_frame, bg=COLORS["surface"], fg=COLORS["text"], font=("Consolas", 9),
            bd=1, relief="solid", state="disabled", wrap="word",
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        self.step_text.pack(fill="both", expand=True)

    def _build_skills_tab(self) -> None:
        t = self.tab_skills
        top = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=6)
        top.pack(fill="x")
        tk.Label(top, text="已入库 L0 语义技能 (skills_l0/*.yaml)", bg=COLORS["bg"], fg=COLORS["accent"], font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Button(top, text="刷新", command=self._refresh_skills_box, bg=COLORS["surface"], fg=COLORS["text"], bd=0, padx=8, pady=3, font=("Microsoft YaHei UI", 8)).pack(side="right")

        self.skills_listbox = tk.Listbox(t, bg=COLORS["surface"], fg=COLORS["text"], height=7, font=("Consolas", 9), bd=1, relief="solid", selectbackground=COLORS["surface_alt"])
        self.skills_listbox.pack(fill="x", padx=8, pady=4)
        self.skills_listbox.bind("<<ListboxSelect>>", self._on_skill_selected)

        self.skill_detail_text = tk.Text(t, bg=COLORS["surface"], fg=COLORS["muted"], height=7, font=("Consolas", 8), bd=1, relief="solid", state="disabled", wrap="word")
        self.skill_detail_text.pack(fill="both", expand=True, padx=8, pady=4)

        btns = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=6)
        btns.pack(fill="x")
        tk.Button(btns, text="一键试跑", command=self._run_selected_skill, bg=COLORS["accent"], fg="#0F172A", bd=0, padx=10, pady=4, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left", padx=(0, 6))
        tk.Button(btns, text="启用 / 禁用", command=self._toggle_selected_skill, bg=COLORS["surface"], fg=COLORS["warn"], bd=0, padx=10, pady=4, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))
        tk.Button(btns, text="删除技能", command=self._delete_selected_skill, bg="#7F1D1D", fg="#FEE2E2", bd=0, padx=10, pady=4, font=("Microsoft YaHei UI", 8)).pack(side="right")

    def _build_history_tab(self) -> None:
        t = self.tab_history
        top = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=6)
        top.pack(fill="x")
        tk.Label(top, text="任务历史 · 只在本次会话保留原指令", bg=COLORS["bg"], fg=COLORS["accent"], font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Button(top, text="刷新", command=self._refresh_history_box, bg=COLORS["surface"], fg=COLORS["text"], bd=0, padx=8, pady=3, font=("Microsoft YaHei UI", 8)).pack(side="right")

        self.history_listbox = tk.Listbox(t, bg=COLORS["surface"], fg=COLORS["text"], height=12, font=("Consolas", 8), bd=1, relief="solid", selectbackground=COLORS["surface_alt"])
        self.history_listbox.pack(fill="both", expand=True, padx=8, pady=4)

        btns = tk.Frame(t, bg=COLORS["bg"], padx=8, pady=6)
        btns.pack(fill="x")
        tk.Button(btns, text="填入选中指令", command=self._rerun_selected_history, bg=COLORS["accent"], fg="#0F172A", bd=0, padx=12, pady=5, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left", padx=(0, 8))
        tk.Button(btns, text="生成 L0 技能草稿 (审查入库)", command=self._draft_from_selected_history, bg=COLORS["surface_alt"], fg=COLORS["ok"], bd=0, padx=12, pady=5, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")

    def _build_settings_tab(self) -> None:
        t = self.tab_settings
        card1 = tk.Frame(t, bg=COLORS["surface"], padx=12, pady=10, highlightthickness=1, highlightbackground=COLORS["border"])
        card1.pack(fill="x", padx=8, pady=8)
        tk.Label(card1, text="运行期唤醒热键（不修改系统注册表，退出即释放）", bg=COLORS["surface"], fg=COLORS["accent"], font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")

        hk_row = tk.Frame(card1, bg=COLORS["surface"], pady=6)
        hk_row.pack(fill="x")
        self.hotkey_var = tk.StringVar(value=self.hotkeys.preset)
        for key, (_m, _v, lbl) in PRESET_DEFS.items():
            tk.Radiobutton(
                hk_row, text=lbl, variable=self.hotkey_var, value=key,
                command=self._apply_hotkey_preset,
                bg=COLORS["surface"], fg=COLORS["text"], selectcolor=COLORS["surface_alt"],
                activebackground=COLORS["surface"], font=("Microsoft YaHei UI", 8),
                indicatoron=False, padx=10, pady=4, bd=1, relief="flat", cursor="hand2",
            ).pack(side="left", padx=(0, 8))

        self.hotkey_status_var = tk.StringVar(value="热键状态：初始化中...")
        tk.Label(card1, textvariable=self.hotkey_status_var, bg=COLORS["surface"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(2, 6))

        self.f12_var = tk.BooleanVar(value=is_f12_kill_enabled())
        tk.Checkbutton(
            card1, text="启用 F12 辅助紧急停止（主急停 Ctrl+Alt+Esc 始终开启）",
            variable=self.f12_var, command=self._toggle_f12_ui,
            bg=COLORS["surface"], fg=COLORS["text"], selectcolor=COLORS["bg"],
            activebackground=COLORS["surface"], font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")

        card2 = tk.Frame(t, bg=COLORS["surface"], padx=12, pady=10, highlightthickness=1, highlightbackground=COLORS["border"])
        card2.pack(fill="x", padx=8, pady=6)
        tk.Label(card2, text="账号额度与运维工具（仅本机 127.0.0.1，零外部付费）", bg=COLORS["surface"], fg=COLORS["accent"], font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
        self.quota_var = tk.StringVar(value="点击下方按钮实时读取 `agy usage --json`")
        tk.Label(card2, textvariable=self.quota_var, bg=COLORS["surface"], fg=COLORS["text"], font=("Consolas", 9)).pack(anchor="w", pady=6)
        row2 = tk.Frame(card2, bg=COLORS["surface"])
        row2.pack(fill="x")
        tk.Button(row2, text="刷新实时额度", command=self._refresh_quota_async, bg=COLORS["accent"], fg="#0F172A", bd=0, padx=10, pady=4, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left", padx=(0, 8))
        tk.Button(row2, text="打开日志目录", command=self._open_logs_dir, bg=COLORS["surface_alt"], fg=COLORS["text"], bd=0, padx=10, pady=4, font=("Microsoft YaHei UI", 8)).pack(side="left")

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_offset = (event.x, event.y)

    def _on_drag(self, event: tk.Event) -> None:
        x = self.root.winfo_x() + event.x - self._drag_offset[0]
        y = self.root.winfo_y() + event.y - self._drag_offset[1]
        self.root.geometry(f"+{x}+{y}")

    def _append_log(self, line: str) -> None:
        self.step_text.configure(state="normal")
        self.step_text.insert("end", line + "\n")
        lines = int(self.step_text.index("end-1c").split(".")[0])
        if lines > 500:
            self.step_text.delete("1.0", f"{lines - 499}.0")
        self.step_text.see("end")
        self.step_text.configure(state="disabled")

    def _cancel_voice(self):
        stop = self.controller._voice_stop
        if stop:
            stop.set()
            self.progress.set("正在停止听写…")

    def _voice_visible(self):
        return (not self._closing and self.root.state() in ("normal", "zoomed")
                and self.notebook.select() == str(self.tab_exec))

    def _toggle_voice(self):
        ctrl = self.controller
        if ctrl._voice_stop:
            self._cancel_voice()
            return
        if not self._voice_visible():
            return
        hwnd = voice_input.root_hwnd(self.root.winfo_id())
        reason = voice_input.guard(hwnd)
        if reason:
            self.progress.set(reason)
            return
        with ctrl._lock:
            if ctrl._closed or ctrl._state != "idle" or not ctrl.orchestrator.ready_for_task():
                self.progress.set("请在任务结束、急停复位后开始听写")
                return
            stop = ctrl._voice_stop = threading.Event()
        entry = self.prompt_entry
        original = entry.get()
        if entry.selection_present():
            start, end = entry.index("sel.first"), entry.index("sel.last")
        elif original and original == ctrl._current_prompt:
            start, end = 0, entry.index("end")
        else:
            start = end = entry.index("insert")
        self._voice_draft = (hwnd, original, start, end)
        self.run_btn.configure(state="disabled")
        self.local_btn.configure(state="disabled")
        self.voice_btn.configure(text="取消", fg=COLORS["warn"])
        self.progress.set("正在准备本地中文听写，请稍候…")

        def blocked():
            if ctrl._closed or ctrl._state != "idle" or not ctrl.orchestrator.guard_ready():
                return "当前状态不允许听写"
            return voice_input.guard(hwnd)

        def worker():
            def ready():
                ctrl._ui_queue.put(("voice_ready", stop))
            text, error = voice_input.listen(stop, blocked, ready)
            ctrl._ui_queue.put(("voice_done", (stop, text, error)))

        try:
            threading.Thread(target=worker, daemon=True, name="SwiftDeskVoice").start()
        except RuntimeError:
            self._finish_voice(stop, "", "无法启动听写")

    def _finish_voice(self, stop, text, error):
        ctrl = self.controller
        with ctrl._lock:
            if ctrl._voice_stop is not stop:
                return
            ctrl._voice_stop = None
            self.run_btn.configure(state="normal")
            self.local_btn.configure(state="normal")
            self.voice_btn.configure(text="语音 F8", fg=COLORS["accent"])
            hwnd, original, start, end = self._voice_draft
            self._voice_draft = None
            if ctrl._closed or ctrl._state != "idle":
                return
            if stop.is_set() or not self._voice_visible() or voice_input.guard(hwnd):
                self.progress.set("听写已取消，未提交指令")
                return
            entry = self.prompt_entry
            if entry.get() != original:
                self.progress.set("输入框内容有变化，已保留键盘输入")
                return
            if error or not text:
                self.progress.set(error or "没有听清，请重试")
                return
            entry.delete(start, end)
            entry.insert(start, text)
            entry.icursor(start + len(text.encode("utf-16-le")) // 2)
            if end == len(original):
                entry.xview_moveto(1.0)
            entry.focus_set()
            draft = entry.get().strip()
            if self.l0_var.get() and ctrl.orchestrator.l0.match(draft):
                self.progress.set("已匹配本地技能，请核对后按回车执行")
            elif "网页助手" in draft:
                self.progress.set("将访问限定公开网页，智能选章可能使用智谱，请核对后按回车")
            elif "办公沙盒" in draft or "网页沙盒" in draft:
                self.progress.set("沙盒仅允许本地执行，请核对后按回车")
            else:
                self.progress.set("此指令将尝试调用云端，请核对内容后再执行")

    def _mode_changed(self, *_):
        mode = self.mode_var.get()
        self.controller.selected_mode = mode
        if mode == "flash" and hasattr(self, "progress"):
            self.progress.set("智谱仅选 Python 教程章节 · 先点智谱设置 · 示例：网页助手，Python 如何捕获程序报错")

    def _flash_settings(self):
        if self.controller._state != "idle" or self.controller._voice_stop:
            self.progress.set("请等任务或听写结束后再配置")
            return
        provider = self.controller.orchestrator.flash
        if provider.health().configured:
            if messagebox.askyesno("智谱轻量", f"本次已调用 {provider.calls} 次，报告 {provider.tokens} tokens。"
                                   "要断开并清除本机内存中的密钥吗？官网密钥不变。", parent=self.root):
                provider.close()
                self.progress.set("本机智谱会话已断开")
            return
        key = simpledialog.askstring(
            "智谱轻量 · 仅本次启动",
            "仅限免费 glm-4-flash-250414。请先在智谱官网确认仍免费。\n"
            "仅发送“网页助手，Python …”的中文问题，不发网页内容或截图。\n"
            "请勿在问题中包含私人信息。密钥仅留内存，最多 8 小时、100 次。\n"
            "输入标准 API Key 并确定即确认免费且允许上述请求。", show="*", parent=self.root)
        if not key:
            return
        try:
            provider.enable(key.strip(), confirmed_free=True)
            self.mode_var.set("auto")
            self.progress.set("已启用自动分层 · 试试：网页助手，Python 如何捕获程序报错")
        except Exception:
            self.progress.set("智谱密钥格式不正确，未启用")

    def _dom_example(self):
        if self.controller._voice_stop or self.prompt_entry.get().strip():
            self.progress.set("请先结束听写并清空输入框，保留当前草稿")
            return
        self.prompt_entry.insert(0, "网页沙盒演示，选择每周，再勾选桌面提醒，再下拉排序选按日期")
        self.prompt_entry.focus_set()
        self.progress.set("按 Ctrl+Enter 在隔离 Edge 中执行 · 不操作已有标签页 · 空闲 30 秒重置")

    def _submit_local(self, _event=None):
        self._on_submit(local_only=True)
        return "break"

    def _on_submit(self, *, local_only=False) -> None:
        if self.controller._voice_stop:
            return
        p = self.prompt_entry.get().strip()
        if not p:
            return
        res = self.controller.submit_task(prompt=p, mode=self.mode_var.get(), allow_l0=local_only or self.l0_var.get(),
                                          local_only=local_only)
        if not res.get("ok"):
            self._append_log(f"[拒绝] {res.get('error')}")
        else:
            self.status_badge.configure(text="● 执行中", fg=COLORS["accent"])
            self.pause_btn.configure(text="暂停")

    def _on_toggle_pause(self) -> None:
        st = self.controller.get_status()["state"]
        if st in ("pausing", "paused"):
            self.controller.resume()
            self.pause_btn.configure(text="暂停")
            self.status_badge.configure(text="● 执行中", fg=COLORS["accent"])
        elif st == "running":
            self.controller.pause()
            self.pause_btn.configure(text="恢复")
            self.status_badge.configure(text="● 等待安全暂停点", fg=COLORS["warn"])

    def _on_cancel(self) -> None:
        if self.controller._voice_stop:
            self._cancel_voice()
            return
        if self.controller._state == "blocked":
            result = self.controller.reset_kill_switch_state()
            self.status_badge.configure(text="● 就绪" if result["ok"] else "● 仍在等待释放", fg=COLORS["warn"])
            return
        self.controller.cancel()
        self.status_badge.configure(text="● 取消中", fg=COLORS["warn"])

    def _take_over(self):
        self.controller.cancel()
        self._hide_to_tray()

    def _on_kill(self) -> None:
        self.controller.orchestrator.kill_switch.trigger(source="ui_button")
        self.status_badge.configure(text="● 急停触发", fg=COLORS["danger"])

    def _refresh_skills_box(self) -> None:
        self._skills_cache = self.controller.list_skills()
        self.skills_listbox.delete(0, "end")
        for s in self._skills_cache:
            flag = "启用" if s["enabled"] else "禁用"
            stats = s["quality"]
            if stats["needs_review"]:
                flag += " · 连续失败，请复核"
            elif stats["frequent"]:
                flag += " · 常用"
            self.skills_listbox.insert("end", f"[{flag}] {s['id']} | {s['name']} ({s['step_count']}步)")

    def _on_skill_selected(self, _ev: Any = None) -> None:
        sel = self.skills_listbox.curselection()
        if not sel or sel[0] >= len(self._skills_cache):
            return
        s = self._skills_cache[sel[0]]
        info = (
            f"ID: {s['id']}  ({s['file_name']})\n"
            f"状态: {'启用' if s['enabled'] else '禁用'}\n"
            f"版本 {s['revision']}   近期成功 {s['quality']['wins']}/{s['quality']['samples']}   "
            f"中位耗时 {s['quality']['median_ms'] or '—'} ms\n"
            f"目标窗口: {s['target_app']}\n"
            f"UIA 锚点: {s['anchors']}\n"
            f"触发正则: {s['patterns']}\n"
            f"说明: {s['description']}"
        )
        self.skill_detail_text.configure(state="normal")
        self.skill_detail_text.delete("1.0", "end")
        self.skill_detail_text.insert("1.0", info)
        self.skill_detail_text.configure(state="disabled")

    def _run_selected_skill(self) -> None:
        sel = self.skills_listbox.curselection()
        if not sel or sel[0] >= len(self._skills_cache):
            return
        s = self._skills_cache[sel[0]]
        sample = s.get("sample_prompt") or ""
        if not sample:
            if s["id"] == "calc_expression":
                sample = "打开 Windows 计算器，计算 125 * 8 + 45 - 15"
            elif s["id"] == "notepad_chinese_input":
                sample = "打开记事本并输入以下中文段落：「SwiftDesk 技能管理一键试跑验证！」"
            else:
                self._append_log("该技能需要真实参数，请填写完整指令")
                return
        self.notebook.select(self.tab_exec)
        self.prompt_entry.delete(0, "end")
        self.prompt_entry.insert(0, sample)
        if not s["enabled"]:
            self._append_log("此技能已停用，请先审核并启用")
            return
        self.controller.submit_task(sample, local_only=True, skill_id=s["id"])

    def _toggle_selected_skill(self) -> None:
        sel = self.skills_listbox.curselection()
        if not sel or sel[0] >= len(self._skills_cache):
            return
        s = self._skills_cache[sel[0]]
        ok, msg = self.controller.toggle_skill(s["id"], not bool(s["enabled"]))
        self._append_log(f"[技能管理] {msg} (ok={ok})")
        self._refresh_skills_box()

    def _delete_selected_skill(self) -> None:
        sel = self.skills_listbox.curselection()
        if not sel or sel[0] >= len(self._skills_cache):
            return
        s = self._skills_cache[sel[0]]
        if not messagebox.askyesno("确认删除", f"删除技能 {s['name']}？", parent=self.root, default="no"):
            return
        ok, msg = self.controller.delete_skill(s["id"])
        self._append_log(f"[技能管理] {msg} (ok={ok})")
        self._refresh_skills_box()

    def _refresh_history_box(self) -> None:
        self._history_cache = self.controller.get_history()
        self.history_listbox.delete(0, "end")
        for h in self._history_cache:
            tag = "OK" if h.get("success") else "FAIL"
            self.history_listbox.insert(
                "end",
                f"[{h.get('ts', '')[-8:]}] [{tag}] {h.get('executed_mode')}/{h.get('model_used')} {h.get('wall_ms')}ms | {h.get('prompt', '')[:55]}",
            )

    def _rerun_selected_history(self) -> None:
        sel = self.history_listbox.curselection()
        if not sel or sel[0] >= len(self._history_cache):
            return
        item = self._history_cache[sel[0]]
        self.notebook.select(self.tab_exec)
        self.prompt_entry.delete(0, "end")
        if not item.get("prompt"):
            self._append_log("历史仅保留摘要，请重新输入完整指令")
            return
        self.prompt_entry.insert(0, item["prompt"])
        self.prompt_entry.focus_set()
        self._append_log("已填入完整指令，核对后可执行")

    def _draft_from_selected_history(self) -> None:
        sel = self.history_listbox.curselection()
        if not sel or sel[0] >= len(self._history_cache):
            return
        item = self._history_cache[sel[0]]
        try:
            yaml_txt = generate_skill_draft_from_history(item)
        except ValueError as exc:
            messagebox.showinfo("无法生成草稿", str(exc), parent=self.root)
            return
        self._open_skill_draft_modal(yaml_txt)

    def _open_skill_draft_modal(self, initial_yaml: str) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("审查并入库 L0 语义技能草稿（严禁纯坐标）")
        dlg.configure(bg=COLORS["bg"])
        dlg.attributes("-topmost", True)
        dlg.geometry(f"{round(610*self.scale)}x{round(460*self.scale)}+80+80")

        tk.Label(
            dlg, text="请核对锚点、验证条件和样例内容。草稿保存在本机，默认停用。",
            bg=COLORS["bg"], fg=COLORS["accent"], font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w", padx=12, pady=(10, 4))

        ed = tk.Text(dlg, bg=COLORS["surface"], fg=COLORS["text"], font=("Consolas", 9), height=16, bd=1, relief="solid")
        ed.pack(fill="both", expand=True, padx=12, pady=4)
        ed.insert("1.0", initial_yaml)

        msg_var = tk.StringVar(value="待校验...")
        msg_lbl = tk.Label(dlg, textvariable=msg_var, bg=COLORS["bg"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8), wraplength=520, justify="left")
        msg_lbl.pack(anchor="w", padx=12, pady=4)

        def _do_validate() -> None:
            vr = validate_skill_draft_yaml(ed.get("1.0", "end"))
            if vr.valid:
                msg_var.set("✓ 校验通过" + (f"（提示：{'；'.join(vr.warnings)}）" if vr.warnings else ""))
                msg_lbl.configure(fg=COLORS["ok"])
            else:
                msg_var.set("✗ 校验未通过：" + "；".join(vr.errors))
                msg_lbl.configure(fg=COLORS["danger"])

        def _do_save() -> None:
            saved, vr, out_p = save_validated_skill_draft(ed.get("1.0", "end"), overwrite=False)
            if saved:
                self.controller.orchestrator.l0.reload()
                self._refresh_skills_box()
                self._append_log(f"[L0 入库] 已保存草稿，请到技能页审核后启用 {out_p}")
                dlg.destroy()
            else:
                msg_var.set("✗ 拒绝入库：" + "；".join(vr.errors))
                msg_lbl.configure(fg=COLORS["danger"])

        row = tk.Frame(dlg, bg=COLORS["bg"])
        row.pack(fill="x", padx=12, pady=(4, 10))
        tk.Button(row, text="校验草稿", command=_do_validate, bg=COLORS["surface_alt"], fg=COLORS["text"], bd=0, padx=12, pady=5, font=("Microsoft YaHei UI", 8)).pack(side="left")
        tk.Button(row, text="取消", command=dlg.destroy, bg=COLORS["surface"], fg=COLORS["muted"], bd=0, padx=12, pady=5, font=("Microsoft YaHei UI", 8)).pack(side="right", padx=(6, 0))
        tk.Button(row, text="保存为停用草稿", command=_do_save, bg=COLORS["ok"], fg="#0F172A", bd=0, padx=12, pady=5, font=("Microsoft YaHei UI", 8, "bold")).pack(side="right")

    def _apply_hotkey_preset(self) -> None:
        st = self.hotkeys.switch_preset(self.hotkey_var.get())
        self.hotkey_status_var.set(f"热键状态：{st['status_message']}")
        self._append_log(f"[热键] {st['status_message']}")

    def _toggle_f12_ui(self) -> None:
        en = bool(self.f12_var.get())
        set_f12_kill_enabled(en)
        self._append_log(f"[急停] F12 辅助急停已{'启用' if en else '关闭'}（主急停 Ctrl+Alt+Esc 始终开启）")

    def _refresh_quota_async(self) -> None:
        self.quota_var.set("正在查询官方 `agy usage --json`...")

        def _q() -> None:
            try:
                q = query_agy_usage(timeout_s=12.0)
                txt = f"Gemini 5h 剩余: {q['gemini_5h']*100:.2f}%  |  周剩余: {q['gemini_weekly']*100:.2f}%  (useG1Credits: false)"
            except Exception as exc:
                txt = f"额度查询失败: {exc}"
            self.controller._ui_queue.put(("quota_text", txt))

        threading.Thread(target=_q, daemon=True).start()

    def _open_logs_dir(self) -> None:
        try:
            os.startfile(str(LOGS_DIR))
        except Exception:
            pass

    def _show_overlay(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.prompt_entry.focus_force()

    def _hide_to_tray(self) -> None:
        self._cancel_voice()
        if self.tray and self.tray.active:
            self.root.withdraw()
        else:
            self.root.iconify()

    def _toggle_overlay(self) -> None:
        if self.root.state() == "withdrawn":
            self._show_overlay()
        else:
            self._hide_to_tray()

    def _open_approval_modal(self, payload: dict[str, Any]) -> None:
        self._cancel_voice()
        self._show_overlay()
        if self._active_modal and self._active_modal.winfo_exists():
            try:
                self._active_modal.destroy()
            except Exception:
                pass
        req_id = payload["request_id"]
        dlg = tk.Toplevel(self.root)
        self._active_modal = dlg
        self._modal_request_id = req_id
        dlg.title("SwiftDesk 高危操作拦截确认（默认拒绝）")
        dlg.configure(bg=COLORS["bg"])
        dlg.attributes("-topmost", True)
        dlg.geometry(f"{round(580*self.scale)}x{round(385*self.scale)}+80+80")
        dlg.grab_set()

        def _decide(approved: bool) -> None:
            self.controller.resolve_approval(req_id, approved)
            try:
                dlg.destroy()
            except Exception:
                pass

        # Fail-Closed: closing window, Escape, or default Return ALWAYS DENIES!
        dlg.protocol("WM_DELETE_WINDOW", lambda: _decide(False))
        dlg.bind("<Escape>", lambda _e: _decide(False))

        tk.Label(
            dlg, text=f"⚠ 高危操作拦截：{payload.get('title_cn')}",
            bg=COLORS["bg"], fg=COLORS["danger"], font=("Microsoft YaHei UI", 11, "bold"),
            wraplength=round(520*self.scale), justify="left",
        ).pack(anchor="w", padx=16, pady=(14, 4))
        tk.Label(
            dlg, text=payload.get("reason") or "", bg=COLORS["bg"], fg=COLORS["text"],
            font=("Microsoft YaHei UI", 9), wraplength=round(520*self.scale), justify="left",
        ).pack(anchor="w", padx=16, pady=4)
        summary = tk.Text(dlg, height=6, wrap="word", bg=COLORS["surface"], fg=COLORS["text"],
                          font=("Microsoft YaHei UI", 9), padx=8, pady=6)
        summary.insert("1.0", payload.get("action_summary") or "")
        summary.configure(state="disabled")
        summary.pack(fill="x", padx=16, pady=8)
        btns = tk.Frame(dlg, bg=COLORS["bg"])
        btns.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
        deny_btn = tk.Button(
            btns, text="拒绝执行（默认 / 安全）", command=lambda: _decide(False),
            bg=COLORS["danger"], fg="#FFFFFF", font=("Microsoft YaHei UI", 9, "bold"),
            bd=0, padx=14, pady=6, cursor="hand2",
        )
        deny_btn.pack(side="left")
        deny_btn.focus_force()
        dlg.bind("<Return>", lambda _e: _decide(False))

        tk.Button(
            btns, text="我已核实，授权本次执行", command=lambda: _decide(True),
            bg=COLORS["surface_alt"], fg=COLORS["warn"], font=("Microsoft YaHei UI", 9),
            bd=0, padx=14, pady=6, cursor="hand2",
        ).pack(side="right")

    def _on_tray_action(self, act: str, arg: Any) -> None:
        self.controller._ui_queue.put(("tray_action", (act, arg)))

    def _tray_state_provider(self) -> dict[str, Any]:
        hk = self.hotkeys.status()
        return {
            "mode": self.controller.selected_mode,
            "hotkey_label": hk["label"],
            "hotkey_enabled": hk["preset"] != "off",
            "f12_kill_enabled": is_f12_kill_enabled(),
        }

    def _poll_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, payload = self.controller._ui_queue.get_nowait()
                if kind in ("step", "task_done") and payload.get("task_id") != self.controller._current_task_id:
                    continue
                if kind == "voice_ready":
                    if payload is self.controller._voice_stop and not payload.is_set():
                        self.progress.set("● 正在听，请说一句指令，停顿后自动转成文字。Esc 取消")
                elif kind == "voice_done":
                    self._finish_voice(*payload)
                elif kind == "step":
                    if payload.get("stage") == "quota":
                        q = payload["remaining"]
                        label = (f"调用前余量   5 小时 {q['gemini_5h']:.2%}   本周 {q['gemini_weekly']:.2%}")
                        self.quota_var.set(label)
                        self.progress.set(label)
                    elif payload.get("stage") == "tool":
                        self.progress.set(f"桌面工具  {payload['tool']} · {payload.get('active_app', '')}")
                    elif payload.get("stage") == "l0_step":
                        self.progress.set(payload["message"])
                    elif payload.get("stage") == "model_start":
                        self.progress.set(f"正在核对额度并准备 {payload['model']}")
                    else:
                        self.progress.set(payload.get("message", "")[:52])
                    if payload.get("stage") == "paused" and self.controller._state == "paused":
                        self.status_badge.configure(text="● 已暂停", fg=COLORS["warn"])
                    win_info = f" | {payload.get('active_app')}: {payload.get('active_window')[:30]}" if payload.get("active_app") else ""
                    self._append_log(f"[{payload.get('ts')}] [{payload.get('stage')}] {payload.get('message')}{win_info}")
                elif kind == "task_done":
                    ok = payload.get("success")
                    note = "已验证" if ok else "未完成"
                    timing = payload.get("cloud_timing") or {}
                    if timing.get("cached"):
                        detail = "智谱选章缓存 · 本次未调用模型"
                    elif payload.get("model_used") == "glm-4-flash-250414":
                        detail = f"智谱轻量 · {payload.get('delta_tokens', 0)} tokens"
                    elif payload.get("executed_mode") == "public_web":
                        detail = "独立 Edge · 未调用模型"
                    else:
                        detail = f"{payload.get('tool_call_count', 0)} 次模型工具调用"
                    self.progress.set(f"{note}  ·  {payload.get('wall_ms', 0)/1000:.2f} 秒  ·  {detail}")
                    self.status_badge.configure(
                        text="● 就绪 (上次完成)" if ok else "● 就绪 (上次未完成)",
                        fg=COLORS["ok"] if ok else COLORS["warn"],
                    )
                    self.pause_btn.configure(text="暂停")
                    self._append_log(
                        f"[结果] ok={ok} mode={payload.get('executed_mode')} model={payload.get('model_used')} "
                        f"wall={payload.get('wall_ms')}ms | {payload.get('response', '')[:360]}"
                    )
                    self._refresh_history_box()
                elif kind == "approval_modal":
                    if self.controller.approval_active(payload["request_id"]):
                        self.status_badge.configure(text="● 待人工确认", fg=COLORS["danger"])
                        self._open_approval_modal(payload)
                elif kind == "approval_closed":
                    if self._modal_request_id == payload.get("request_id") and self._active_modal and self._active_modal.winfo_exists():
                        try:
                            self._active_modal.destroy()
                        except Exception:
                            pass
                elif kind == "kill_fired" and payload == self.controller._current_task_id and is_kill_switch_active():
                    self.status_badge.configure(text="● 急停触发(复位中)", fg=COLORS["danger"])
                elif kind == "skills_changed":
                    self._refresh_skills_box()
                elif kind == "hotkeys_changed":
                    hk = self.hotkeys.status()
                    self.hotkey_var.set(hk["preset"])
                    self.hotkey_status_var.set(f"热键状态：{hk['status_message']}")
                    self.f12_var.set(is_f12_kill_enabled())
                elif kind == "quota_text":
                    self.quota_var.set(str(payload))
                    self._append_log(f"[额度] {payload}")
                elif kind == "tray_action":
                    act, arg = payload
                    if act == "set_mode":
                        self.mode_var.set(str(arg))
                        self._append_log(f"[托盘] 模式已切换为 {arg}")
                    elif act == "open_tab":
                        self._show_overlay()
                        if arg == "skills":
                            self.notebook.select(self.tab_skills)
                            self._refresh_skills_box()
                    elif act == "check_quota":
                        self._show_overlay()
                        self.notebook.select(self.tab_settings)
                        self._refresh_quota_async()
                    elif act == "open_logs":
                        self._open_logs_dir()
                    elif act == "toggle_hotkey":
                        nxt = "off" if self.hotkeys.preset != "off" else "ctrl+alt+space"
                        self.hotkey_var.set(nxt)
                        self._apply_hotkey_preset()
                    elif act == "toggle_f12":
                        self.f12_var.set(not is_f12_kill_enabled())
                        self._toggle_f12_ui()
                elif kind == "show_ui":
                    self._show_overlay()
                elif kind == "hide_ui":
                    self._hide_to_tray()
                elif kind == "toggle_ui":
                    self._toggle_overlay()
                    if isinstance(payload, float):
                        self.controller._last_overlay_ms = round((time.perf_counter() - payload) * 1000, 2)
                elif kind == "shutdown":
                    self.shutdown()
                    return
        except queue.Empty:
            pass

        now = time.perf_counter()
        visible = self.root.state() not in ("withdrawn", "iconic")
        if visible and now - self._last_hud_refresh_ts >= 0.5:
            self._last_hud_refresh_ts = now
            st = self.controller.get_status()
            if st["state"] == "blocked":
                self.status_badge.configure(text="● 按取消键尝试复位", fg=COLORS["danger"])
            web = f" Edge:{st['dom_rss_mb']:.0f}MB" if st["dom_rss_mb"] else ""
            self.rss_label.configure(text=f"UI:{st['rss_mb']:.1f}MB HCU:{st['hcu_rss_mb']:.1f}MB{web}")
            tier = {"l0_hot": "本地", "short_pilot": "Hydrogen", "long_default": "Helium",
                    "complex": "Neon", "flash": "智谱", "public_web": "网页"}.get(st["active_tier"], "调度")
            self.tier_badge.configure(text=tier if st["state"] != "idle" else "待命")
            self.active_win_var.set(
                f"当前窗口：{st['active_app'] or '无'} — {(st['active_window'] or '')[:42]} | 耗时：{st['elapsed_ms']/1000.0:.1f}s"
            )
        if not self._closing:
            self._poll_timer = self.root.after(16 if visible else 32, self._poll_ui_queue)

    def _write_runtime_ipc_file(self, port: int) -> None:
        data = {
            "host": "127.0.0.1",
            "port": port,
            "token": self.controller.token,
            "pid": psutil.Process().pid,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        private_json(self.runtime_ipc_path, data)

    def _remove_runtime_ipc_file(self) -> None:
        try:
            if self.runtime_ipc_path.exists():
                cur = json.loads(self.runtime_ipc_path.read_text(encoding="utf-8"))
                if int(cur.get("pid") or 0) == psutil.Process().pid:
                    self.runtime_ipc_path.unlink()
        except Exception:
            pass

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._poll_timer is not None:
            self.root.after_cancel(self._poll_timer)
            self._poll_timer = None
        self._cancel_voice()
        self._remove_runtime_ipc_file()
        if self.ready_file:
            ready = Path(self.ready_file)
            try:
                if json.loads(ready.read_text(encoding="utf-8"))["pid"] == os.getpid():
                    ready.unlink()
            except (OSError, KeyError, ValueError):
                pass
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        try:
            self.ipc.stop()
        except Exception:
            pass
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        try:
            self.controller.close()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        # Load UIA while startup work is in flight. COM initialization stays per worker.
        threading.Thread(target=__import__, args=("uiautomation",), daemon=True,
                         name="SwiftDeskUIAImport").start()
        bound_port = self.ipc.start()
        self._write_runtime_ipc_file(bound_port)
        hk_st = self.hotkeys.start()
        self.hotkey_status_var.set(f"热键状态：{hk_st['status_message']}")

        if self.enable_tray:
            self.tray = Win32TrayIcon(
                tooltip=f"SwiftDesk Agent (127.0.0.1:{bound_port})",
                on_toggle=lambda: self.controller._ui_queue.put(("toggle_ui", None)),
                on_kill=lambda: self.controller.orchestrator.kill_switch.trigger(source="tray_menu"),
                on_exit=lambda: self.controller._ui_queue.put(("shutdown", None)),
                on_action=self._on_tray_action,
                state_provider=self._tray_state_provider,
            )
            self.tray.start()

        self._refresh_skills_box()
        self._refresh_history_box()
        self._append_log(
            f"[启动] SwiftDesk Agent 就绪 | IPC=127.0.0.1:{bound_port} | 托盘={'开' if (self.tray and self.tray.active) else '关'} | "
            f"唤醒={hk_st['label']}({'OK' if hk_st['registered'] else '降级/关'}) | 急停=Ctrl+Alt+Esc"
            + ("+F12" if is_f12_kill_enabled() else "")
        )

        if self.ready_file:
            private_json(Path(self.ready_file), {
                    "host": "127.0.0.1",
                    "port": bound_port,
                    "token": self.controller.token,
                    "pid": psutil.Process().pid,
                    "tray_active": bool(self.tray and self.tray.active),
                    "hotkey": hk_st,
                    "runtime_ipc_file": str(self.runtime_ipc_path),
            })
        if not (self.start_hidden and (hk_st["registered"] or (self.tray and self.tray.active))):
            self.root.deiconify()
        self._poll_timer = self.root.after(16, self._poll_ui_queue)
        try:
            self.root.mainloop()
        finally:
            self.shutdown()


def main() -> None:
    ap = argparse.ArgumentParser(description="SwiftDesk Agent Desktop Client (Phase 3 Iteration 2)")
    ap.add_argument("--port", type=int, default=18765, help="Local 127.0.0.1 IPC port (0 = ephemeral)")
    ap.add_argument("--no-tray", action="store_true", help="Disable system tray icon")
    ap.add_argument("--start-hidden", action="store_true", help="Start minimized to tray")
    ap.add_argument("--ready-file", default="", help="Optional path to write local IPC port/token JSON on startup")
    ap.add_argument("--runtime-file", default="", help="Optional path for PreToolUse Hook IPC descriptor file")
    ap.add_argument("--hotkey", default="ctrl+alt+space", choices=("ctrl+alt+space", "alt+space", "off"))
    ap.add_argument("--no-f12-kill", action="store_true", help="Disable optional F12 auxiliary kill-switch")
    ap.add_argument("--engine", default="hcu", choices=("hcu", "cua"))
    args = ap.parse_args()

    with single_client(DEFAULT_RUNTIME_IPC_FILE):
        _run_app(args)


def _run_app(args):
    app = SwiftDeskOverlayApp(
        port=args.port,
        enable_tray=not args.no_tray,
        start_hidden=args.start_hidden,
        ready_file=args.ready_file or None,
        runtime_ipc_file=args.runtime_file or None,
        hotkey_preset=args.hotkey,
        enable_f12_kill=not args.no_f12_kill,
        engine_profile=args.engine,
    )
    try:
        app.run()
    finally:
        app.shutdown()


if __name__ == "__main__":
    main()
