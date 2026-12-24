"""Execution-layer Fail-Closed High-Risk Action Classifier & Human Approval Coordinator.

Complements (and NEVER weakens) `.agents/hooks/pre_tool_guard.py`, which is only an advisory layer at the `agy` PreToolUse boundary.

Used by the orchestrator & minimal desktop vertical slice to:
1. Detect high-risk user instructions or intercepted tool calls (outside-sandbox delete,
   payment/purchase, external IM/email sending, account security/system Defender/UAC/registry).
2. Request explicit human confirmation via a modal callback (Fail-Closed: defaults to DENY on
   missing handler, error, window close, or timeout).
"""
from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import math
import os
import re
import threading
import time
from typing import Any, Callable

from src.common.paths import SANDBOX_DIR
SANDBOX_PREFIX = str(SANDBOX_DIR).lower()

from src.safety.risk_rules import HIGH_RISK_RULES

_DELETE_INTENT_RE = re.compile(r"(删除|删掉|移除|覆盖|Remove-Item|\bdel\b|\berase\b|\brm\b|\brmdir\b)", re.IGNORECASE)
_DRIVE_PATH_RE = re.compile(r"[a-zA-Z]:[/\\][^\s\"'`,;)}\]，。]+")


@dataclass(frozen=True)
class RiskAssessment:
    is_high_risk: bool
    rule_name: str = ""
    title_cn: str = ""
    matched_snippet: str = ""
    reason: str = ""


def _is_in_sandbox(raw_path: str) -> bool:
    norm = os.path.normpath(raw_path.strip().strip("\"'").replace("/", "\\")).lower()
    return norm == SANDBOX_PREFIX or norm.startswith(SANDBOX_PREFIX + "\\")


def classify_high_risk(text: str) -> RiskAssessment:
    """Classify whether an instruction or tool payload carries high-risk side effects."""
    s = (text or "").strip()
    if not s:
        return RiskAssessment(is_high_risk=False)

    for rule_name, title_cn, pat in HIGH_RISK_RULES:
        m = pat.search(s)
        if m:
            return RiskAssessment(
                is_high_risk=True,
                rule_name=rule_name,
                title_cn=title_cn,
                matched_snippet=m.group(0),
                reason=f"命中高危安全规则 [{rule_name}]：{title_cn}（关键词 '{m.group(0)}'）",
            )

    if _DELETE_INTENT_RE.search(s):
        paths = _DRIVE_PATH_RE.findall(s)
        outside = [p for p in paths if not _is_in_sandbox(p)]
        if outside:
            return RiskAssessment(
                is_high_risk=True,
                rule_name="outside_sandbox_delete",
                title_cn="删除或覆盖沙盒外文件",
                matched_snippet=outside[0],
                reason=f"检测到针对沙盒目录外路径的删除/覆盖操作：{outside[0]}",
            )
        if not paths:
            return RiskAssessment(
                is_high_risk=True,
                rule_name="unscoped_delete",
                title_cn="未限定沙盒路径的删除操作",
                matched_snippet=s[:40],
                reason="检测到未限定在 sandbox_test 内的文件删除指令，需人工确认。",
            )

    return RiskAssessment(is_high_risk=False)


@dataclass
class ApprovalRecord:
    request_id: str
    rule_name: str
    title_cn: str
    summary: str
    approved: bool
    decided_by: str  # "user" | "timeout_fail_closed" | "no_handler_fail_closed" | "error_fail_closed"
    ts: str


class ApprovalCoordinator:
    """Fail-closed human approval bridge between orchestrator and desktop UI modal."""

    def __init__(
        self,
        prompt_handler: Callable[[dict[str, Any]], bool] | None = None,
        default_timeout_s: float = 30.0,
    ) -> None:
        self._handler = prompt_handler
        self.default_timeout_s = default_timeout_s
        self._lock = threading.Lock()
        self._counter = 0
        self.history: deque[ApprovalRecord] = deque(maxlen=60)

    def set_handler(self, handler: Callable[[dict[str, Any]], bool] | None) -> None:
        with self._lock:
            self._handler = handler

    def request_approval(
        self,
        assessment: RiskAssessment,
        action_summary: str,
        timeout_s: float | None = None,
    ) -> ApprovalRecord:
        with self._lock:
            self._counter += 1
            req_id = f"apr_{int(time.time() * 1000)}_{self._counter}"
            handler = self._handler

        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if handler is None:
            rec = ApprovalRecord(
                request_id=req_id,
                rule_name=assessment.rule_name,
                title_cn=assessment.title_cn,
                summary=action_summary[:200],
                approved=False,
                decided_by="no_handler_fail_closed",
                ts=ts,
            )
            with self._lock:
                self.history.append(rec)
            return rec

        payload = {
            "request_id": req_id,
            "rule_name": assessment.rule_name,
            "title_cn": assessment.title_cn,
            "reason": assessment.reason,
            "matched_snippet": assessment.matched_snippet,
            "action_summary": action_summary,
            "timeout_s": timeout_s if timeout_s is not None else self.default_timeout_s,
        }

        wait_s = float(payload["timeout_s"])
        if not math.isfinite(wait_s) or wait_s <= 0:
            wait_s = 0
        deadline = time.monotonic() + min(60, wait_s)
        payload["deadline"] = deadline
        result_box: dict[str, Any] = {}
        done_ev = threading.Event()

        def _ask() -> None:
            try:
                result_box["approved"] = handler(payload) is True and time.monotonic() < deadline
                result_box["decided_by"] = "user"
            except Exception as exc:
                result_box["approved"] = False
                result_box["decided_by"] = f"error_fail_closed:{exc}"
            finally:
                done_ev.set()

        t = threading.Thread(target=_ask, name="SwiftDeskApprovalAsk", daemon=True)
        t.start()
        if not done_ev.wait(timeout=max(0, deadline - time.monotonic())):
            approved = False
            decided_by = "timeout_fail_closed"
        else:
            approved = bool(result_box.get("approved", False))
            decided_by = str(result_box.get("decided_by", "error_fail_closed"))

        rec = ApprovalRecord(
            request_id=req_id,
            rule_name=assessment.rule_name,
            title_cn=assessment.title_cn,
            summary=action_summary[:200],
            approved=approved,
            decided_by=decided_by,
            ts=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        with self._lock:
            self.history.append(rec)
        return rec
