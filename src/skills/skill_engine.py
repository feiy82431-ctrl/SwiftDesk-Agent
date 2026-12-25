"""Local Windows skills. Publish a verified new sandbox copy without using Save As."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any, Callable
from src.skills.verified_io import (expression_value, matches_document, matches_result,
                                    publish_new_text, sandbox_text)
import yaml
from src.skills.experience import revision
from src.skills.spoken import calculator_prompt

from src.common.dpi import enable_per_monitor_dpi_aware_v2
from src.common.paths import SKILLS_L0_DIR
from src.mcp.swiftdesk_core_mcp import (
    _send_vk_chord,
    focus_hwnd,
    get_com_recovery_count,
    run_uia_with_com_recovery,
    tool_app_control,
    tool_input_chinese_text,
)
from src.safety.desktop_guard import check_desktop_input_safe
from src.safety.kill_switch import is_kill_switch_active, wait_kill_switch_ms

enable_per_monitor_dpi_aware_v2()

SIDE_EFFECT_ACTIONS = frozenset({
    "save_notepad_file",
    "input_chinese",
    "uia_click",
    "calc_enter_expression",
    "send_keys",
})
MAX_FILE_ASSERT_POLL_MS = 800
MAX_UWP_RELAUNCH_RETRIES = 1

CALC_CHAR_TO_AUTOMATION_ID: dict[str, str] = {
    "0": "num0Button",
    "1": "num1Button",
    "2": "num2Button",
    "3": "num3Button",
    "4": "num4Button",
    "5": "num5Button",
    "6": "num6Button",
    "7": "num7Button",
    "8": "num8Button",
    "9": "num9Button",
    ".": "decimalSeparatorButton",
    "+": "plusButton",
    "-": "minusButton",
    "*": "multiplyButton",
    "×": "multiplyButton",
    "/": "divideButton",
    "÷": "divideButton",
    "=": "equalButton",
    "(": "openParenthesisButton",
    ")": "closeParenthesisButton",
}

VK_MAP: dict[str, int] = {
    "CTRL": 0x11,
    "ALT": 0x12,
    "SHIFT": 0x10,
    "ENTER": 0x0D,
    "ESC": 0x1B,
    "TAB": 0x09,
    "DEL": 0x2E,
    "DELETE": 0x2E,
    "BACKSPACE": 0x08,
    "F2": 0x71,
    "S": 0x53,
    "A": 0x41,
    "C": 0x43,
    "V": 0x56,
    "W": 0x57,
    "N": 0x4E,
    "O": 0x4F,
    "L": 0x4C,
}


@dataclass
class SkillMatch:
    skill_id: str
    skill: dict[str, Any]
    slots: dict[str, str]
    match_ms: float


@dataclass
class SkillExecutionResult:
    matched: bool
    skill_id: str | None
    success: bool
    extracted_result: str | None = None
    failed_step: int | None = None
    failure_reason: str | None = None
    aborted: bool = False
    match_ms: float = 0.0
    first_desktop_action_ms: float | None = None
    first_desktop_action_done_ms: float | None = None
    exec_ms: float = 0.0
    step_logs: list[dict[str, Any]] = field(default_factory=list)
    committed_side_effects: list[dict[str, Any]] = field(default_factory=list)
    skill_revision: str = ""
    attempted_effects: list[dict[str, Any]] = field(default_factory=list)
    side_effect_replays: int = 0
    uwp_relaunch_retries: int = 0
    post_assert_poll_ms_total: float = 0.0
    com_recoveries: int = 0


def _normalize_prompt(text: str) -> str:
    return text.strip()



def _render_template(value: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return re.sub(r"\{(\w+)\}", lambda m: str(ctx.get(m[1], m[0])), value)
    if isinstance(value, list):
        return [_render_template(x, ctx) for x in value]
    if isinstance(value, dict):
        return {k: _render_template(v, ctx) for k, v in value.items()}
    return value


def _wait_for_focus(hwnd, stopped, timeout_s=1.5):
    """Wait for shell activation/uncloaking. Never dispatch or refocus in the wait."""
    deadline = time.monotonic() + timeout_s
    while not stopped():
        decision = check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True)
        if decision.allowed:
            return True
        if (decision.code != "UNCERTAIN_FOCUS_BLOCKED" or
                decision.probe.get("fg_hwnd_int") not in (0, hwnd) or
                time.monotonic() >= deadline or wait_kill_switch_ms(20)):
            return False
    return False


def _snapshot_keypad(win):
    """One read-only UIA call scoped to the bound Calculator. Never cache across steps."""
    import comtypes.client
    from comtypes.gen import UIAutomationClient as uia
    import uiautomation as auto

    client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    request = client.CreateCacheRequest()
    request.AddProperty(uia.UIA_AutomationIdPropertyId)
    request.AddPattern(uia.UIA_InvokePatternId)
    predicate = client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_ButtonControlTypeId)
    items = win.Element.FindAllBuildCache(uia.TreeScope_Descendants, predicate, request)
    result = {}
    for index in range(items.Length):
        element = items.GetElement(index)
        key = element.CachedAutomationId
        if key in CALC_CHAR_TO_AUTOMATION_ID.values() or key == "clearButton":
            if key in result:
                raise RuntimeError("ambiguous_keypad")
            control = auto.Control(element=element)
            try:
                raw = element.GetCachedPattern(uia.UIA_InvokePatternId)
                if raw:
                    control._sd_cached_invoke = auto.CreatePattern(uia.UIA_InvokePatternId, raw)
            except Exception:
                pass  # Fall back to GetCurrentPattern before dispatch.
            result[key] = control
    return result


def _collect_calc_buttons(win) -> dict[str, Any]:
    """Shallow BFS (depth<=4) for Calculator keypad groups (~95ms total vs 7000ms DFS!)."""
    if is_kill_switch_active():
        return {}
    try:
        snapshot = _snapshot_keypad(win)
        if {"clearButton", "num0Button", "equalButton"} <= snapshot.keys():
            return snapshot
    except RuntimeError:
        raise
    except Exception:
        pass  # A provider without cache support can still serve the bounded tree walk.
    target_groups = {"NumberPad", "StandardOperators", "DisplayControls"}
    found: dict[str, Any] = {}
    deadline = time.perf_counter() + 3.0
    while time.perf_counter() < deadline:
        if is_kill_switch_active():
            return found
        found.clear()
        groups_hit = 0
        q: list[tuple[Any, int]] = [(win, 0)]
        while q:
            node, d = q.pop(0)
            try:
                aid = node.AutomationId or ""
                if aid in target_groups:
                    groups_hit += 1
                    for btn in node.GetChildren():
                        try:
                            baid = btn.AutomationId
                            if baid:
                                found[baid] = btn
                        except Exception:
                            continue
                    continue
                if d < 4:
                    for ch in node.GetChildren():
                        q.append((ch, d + 1))
            except Exception:
                continue
        if groups_hit >= 2 and "num0Button" in found and "equalButton" in found:
            return found
        if wait_kill_switch_ms(35):
            return {}
    return found


def _poll_file_contains_bounded(
    fp: Path,
    expected: str,
    max_wait_ms: int = MAX_FILE_ASSERT_POLL_MS,
    poll_interval_ms: int = 40,
) -> tuple[bool, float, int, str]:
    """Bounded read-only polling (<= 800 ms) for async disk flush after Save As.

    Strictly read-only: NEVER replays file writes or Save As dialogs.
    Returns `(matched, waited_ms, poll_count, reason)`.
    """
    cap_ms = max(0, min(int(max_wait_ms), MAX_FILE_ASSERT_POLL_MS))
    t0 = time.perf_counter()
    deadline = t0 + (cap_ms / 1000.0)
    polls = 0
    last_reason = ""
    while True:
        polls += 1
        if is_kill_switch_active():
            return (False, round((time.perf_counter() - t0) * 1000.0, 1), polls, "aborted_by_kill_switch")
        if not fp.exists():
            last_reason = f"missing file {fp}"
        else:
            try:
                txt = fp.read_text(encoding="utf-8", errors="replace")
                if expected in txt:
                    return (True, round((time.perf_counter() - t0) * 1000.0, 1), polls, "matched")
                last_reason = f"'{expected}' not in {fp} (len={len(txt)})"
            except OSError as exc:
                last_reason = f"transient_read_err:{exc}"
        if time.perf_counter() >= deadline:
            return (False, round((time.perf_counter() - t0) * 1000.0, 1), polls, last_reason)
        if wait_kill_switch_ms(poll_interval_ms):
            return (False, round((time.perf_counter() - t0) * 1000.0, 1), polls, "aborted_by_kill_switch")


def _is_uwp_calculator_target(target_app: dict[str, Any], target_name: str = "") -> bool:
    p = str(target_app.get("process_name") or "").lower()
    c = str(target_app.get("window_class") or "").lower()
    t = str(target_app.get("title_contains") or target_name or "").lower()
    return ("calculator" in p) or ("计算器" in t) or ("calculator" in t) or (c == "applicationframewindow" and "calc" in p)


def _find_uia_window(
    process_name: str | None = None,
    window_class: str | None = None,
    title_contains: str | None = None,
    hwnd: int | None = None,
    timeout_s: float = 3.0,
):
    import uiautomation as auto

    deadline = time.perf_counter() + timeout_s
    p_low = (process_name or "").lower()
    t_low = (title_contains or "").lower()
    while True:
        if is_kill_switch_active():
            return None
        try:
            children = run_uia_with_com_recovery(
                lambda: [auto.ControlFromHandle(int(hwnd))] if hwnd else auto.GetRootControl().GetChildren(),
                retries=2)
        except Exception:
            if time.perf_counter() >= deadline:
                return None
            if wait_kill_switch_ms(50):
                return None
            continue
        for win in children:
            try:
                if window_class and win.ClassName != window_class:
                    continue
                if title_contains and t_low not in (win.Name or "").lower():
                    continue
                if p_low:
                    import psutil
                    pid = win.ProcessId
                    try:
                        pname = psutil.Process(pid).name().lower()
                    except Exception:
                        pname = ""
                    if pname != p_low and not (
                        p_low in ("calculatorapp.exe", "systemsettings.exe")
                        and pname == "applicationframehost.exe" and title_contains):
                        continue
                    if pname == "applicationframehost.exe" and title_contains and t_low not in (win.Name or "").lower():
                        continue
                return win
            except Exception:
                continue
        if time.perf_counter() >= deadline:
            return None
        if wait_kill_switch_ms(25):
            return None


def _find_uia_control(win, anchor: dict[str, Any], timeout_s: float = 2.0):
    import uiautomation as auto

    kwargs: dict[str, Any] = {"searchDepth": int(anchor.get("depth", 10))}
    if anchor.get("automation_id"):
        kwargs["AutomationId"] = anchor["automation_id"]
    if anchor.get("name"):
        kwargs["Name"] = anchor["name"]
    if anchor.get("name_regex"):
        kwargs["RegexName"] = anchor["name_regex"]
    if anchor.get("class_name"):
        kwargs["ClassName"] = anchor["class_name"]
    if anchor.get("control_type"):
        ct_name = anchor["control_type"]
        ct_val = getattr(auto.ControlType, f"{ct_name}Control", None)
        if ct_val is not None:
            kwargs["ControlType"] = ct_val

    deadline = time.perf_counter() + timeout_s
    while True:
        if is_kill_switch_active():
            return None
        try:
            ctrl = win.Control(**kwargs)
            if ctrl.Exists(0.15, 0.02):
                return ctrl
        except Exception:
            pass
        if time.perf_counter() >= deadline:
            return None
        if wait_kill_switch_ms(24):
            return None


def _ensure_control_focused(win, ctrl, hwnd: int | None = None) -> tuple[bool, str]:
    import uiautomation as auto

    ident = tuple(ctrl.GetRuntimeId())
    if not ident or not hwnd:
        return False, "missing_identity"
    for attempt in range(8):
        if is_kill_switch_active() or not check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed:
            break
        fc = auto.GetFocusedControl()
        if fc and tuple(fc.GetRuntimeId()) == ident:
            return True, "verified"
        if attempt == 0:
            ctrl.SetFocus()
        if wait_kill_switch_ms(20):
            break
    return False, "editor_focus_not_verified"


def _classic_blank_editor(win, info, new_process):
    """Recognize only a new, owned, untitled classic Windows Notepad with one empty edit."""
    import os
    import psutil
    from src.mcp.swiftdesk_core_mcp import _owned
    if not new_process or not _owned(info) or info["pid"] != win.ProcessId:
        return None
    owner = psutil.Process(info["pid"])
    if Path(owner.exe()) != Path(os.environ["SystemRoot"]) / "System32/notepad.exe":
        return None
    if win.NativeWindowHandle != info["hwnd"] or win.Name not in ("无标题 - 记事本", "Untitled - Notepad"):
        raise RuntimeError("classic_document_not_new")
    edits = [ctrl for ctrl in win.GetChildren() if ctrl.ClassName == "Edit"]
    if len(edits) != 1 or edits[0].IsPassword or not matches_document(_read_control_text(edits[0]), ""):
        raise RuntimeError("classic_editor_not_empty")
    identity = tuple(edits[0].GetRuntimeId())
    if not identity or not owner.is_running():
        raise RuntimeError("classic_editor_identity_missing")
    return identity


def _selected_tab(win):
    import uiautomation as auto

    if is_kill_switch_active():
        return None
    try:
        import comtypes.client
        from comtypes.gen import UIAutomationClient as uia
        client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
        cond = client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_TabControlTypeId)
        strip = win.Element.FindFirst(uia.TreeScope_Descendants, cond)
        selection = auto.Control(element=strip).GetPattern(auto.PatternId.SelectionPattern) if strip else None
        if selection:
            selected = selection.GetSelection()
            if len(selected) != 1 or is_kill_switch_active():
                return None
            node = selected[0]
            item = node.GetPattern(auto.PatternId.SelectionItemPattern)
            if node.ControlTypeName != "TabItemControl" or not item or not item.IsSelected:
                return None
            identity = tuple(node.GetRuntimeId())
            return (identity, (node.Name or "").strip().casefold()) if identity else None
    except Exception:
        return None  # An unstable tab must be reacquired before any input.

    queue = [(win, 0)]
    while queue and not is_kill_switch_active():
        node, depth = queue.pop(0)
        if node.ControlTypeName == "TabItemControl":
            pattern = node.GetPattern(auto.PatternId.SelectionItemPattern)
            if pattern and pattern.IsSelected:
                identity = tuple(node.GetRuntimeId())
                if identity:
                    return identity, (node.Name or "").strip().casefold()
        elif depth < 7 and node.ClassName != "RichEditD2DPT":
            queue.extend((ch, depth + 1) for ch in node.GetChildren())
    return None


def _read_control_text(ctrl) -> str:
    import uiautomation as auto

    try:
        tp = ctrl.GetPattern(auto.PatternId.TextPattern)
        if tp:
            return tp.DocumentRange.GetText(65537) or ""
    except Exception:
        pass
    try:
        vp = ctrl.GetPattern(auto.PatternId.ValuePattern)
        if vp:
            return vp.Value or ""
    except Exception:
        pass
    return ctrl.Name or ""


class L0SkillEngine:
    """Fast local YAML skill router & semantic UIA executor."""

    def __init__(self, skills_dir: Path | None = None) -> None:
        self.dom = None
        self.skills_dir = skills_dir or SKILLS_L0_DIR
        self._skills: list[dict[str, Any]] = []
        self._compiled: list[tuple[dict[str, Any], list[re.Pattern[str]]]] = []
        self.checkpoint: Callable[[], bool] | None = None
        self.on_step: Callable[[int, str], None] | None = None
        self.reload()

    def reload(self) -> int:
        skills, compiled = [], []
        if not self.skills_dir.exists():
            self._skills, self._compiled = [], []
            return 0
        for p in sorted(self.skills_dir.glob("*.yaml")):
            try:
                source = p.read_bytes()
                data = yaml.safe_load(source.decode("utf-8-sig"))
                if not isinstance(data, dict) or not data.get("id") or not data.get("steps"):
                    continue
                if any(item["id"] == data["id"] for item in skills):
                    raise ValueError(f"技能标识重复 {data['id']}")
                data["_file_path"] = str(p)
                data["_revision"] = revision(str(data["id"]), source)
                data.setdefault("enabled", True)
                pats = [re.compile(pat, re.IGNORECASE) for pat in data["match"]["patterns"]]
            except (OSError, KeyError, TypeError, yaml.YAMLError, re.error):
                continue
            skills.append(data)
            compiled.append((data, pats))
        self._skills, self._compiled = skills, compiled
        return len(self._skills)

    def list_skills(self, include_disabled: bool = True) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in self._skills:
            enabled = bool(s.get("enabled", True))
            if not include_disabled and not enabled:
                continue
            steps = s.get("steps") or []
            anchors: list[str] = []
            for st in steps:
                if isinstance(st, dict) and isinstance(st.get("anchor"), dict):
                    a = st["anchor"]
                    tok = a.get("automation_id") or a.get("class_name") or a.get("name") or a.get("control_type")
                    if tok:
                        anchors.append(str(tok))
            out.append({
                "id": s["id"],
                "revision": s["_revision"],
                "name": s.get("name", s["id"]),
                "description": s.get("description", ""),
                "enabled": enabled,
                "file_name": Path(str(s.get("_file_path") or "")).name,
                "target_app": s.get("target_app") or {},
                "patterns": list((s.get("match") or {}).get("patterns") or []),
                "step_count": len(steps),
                "anchors": anchors,
                "sample_prompt": s.get("sample_prompt") or "",
            })
        return out

    def set_skill_enabled(self, skill_id: str, enabled: bool) -> tuple[bool, str]:
        safe_id = str(skill_id or "").strip()
        for p in sorted(self.skills_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id") == safe_id:
                    data["enabled"] = bool(enabled)
                    from src.skills.skill_draft import write_skill_file
                    write_skill_file(p, yaml.safe_dump(data, allow_unicode=True, sort_keys=False), overwrite=True)
                    self.reload()
                    return (True, f"{'enabled' if enabled else 'disabled'} {safe_id}")
            except Exception:
                continue
        return (False, f"skill_not_found:{safe_id}")

    def match(self, prompt: str, skill_id: str | None = None) -> SkillMatch | None:
        t0 = time.perf_counter()
        norm = _normalize_prompt(prompt)
        for skill, patterns in self._compiled:
            if (skill_id and skill["id"] != skill_id) or skill.get("enabled", True) is not True:
                continue
            for pat in patterns:
                m = pat.fullmatch(norm)
                if not m and skill["id"] == "calc_expression":
                    spoken = calculator_prompt(norm)
                    if spoken != norm:
                        m = pat.fullmatch(spoken)
                if m:
                    slots = {k: (v if isinstance(v, str) else "") for k, v in m.groupdict().items() if v is not None}
                    return SkillMatch(
                        skill_id=skill["id"],
                        skill=skill,
                        slots=slots,
                        match_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    )
        return None

    def execute_prompt(self, prompt: str) -> SkillExecutionResult:
        t_overall = time.perf_counter()
        if "网页沙盒" in prompt:
            from src.skills.browser_dom import execute
            return execute(prompt, self)
        if "办公沙盒" in prompt:
            from src.skills.office import execute
            return execute(prompt, self)
        m = self.match(prompt)
        if not m:
            return SkillExecutionResult(matched=False, skill_id=None, success=False)
        return self.execute_skill(m, overall_t0=t_overall)

    def execute_skill(self, match: SkillMatch, overall_t0: float | None = None) -> SkillExecutionResult:
        t0 = overall_t0 if overall_t0 is not None else time.perf_counter()
        skill = match.skill
        if len(skill["steps"]) == 1 and skill["steps"][0].get("action") == "open_or_focus":
            from src.skills.quick_app import activate
            result = SkillExecutionResult(True, match.skill_id, False, match_ms=match.match_ms,
                                          skill_revision=skill["_revision"])
            if self.on_step:
                self.on_step(1, "open_or_focus")
            result.first_desktop_action_ms = round((time.perf_counter() - t0) * 1000, 2)
            result.attempted_effects.append({"step": 1, "action": "open_or_focus"})
            try:
                result.extracted_result = activate(skill["steps"][0]["target"], match.slots["verb"],
                                                   self.checkpoint, match.slots.get("layout"))
                result.success = True
            except Exception as exc:
                result.aborted, result.failed_step = True, 1
                result.failure_reason = str(exc) if isinstance(exc, (ValueError, InterruptedError)) else "无法核实窗口"
            result.exec_ms = result.first_desktop_action_done_ms = round((time.perf_counter() - t0) * 1000, 2)
            result.step_logs.append(dict(step=1, action="open_or_focus", ok=result.success, ms=result.exec_ms))
            return result
        ctx: dict[str, Any] = dict(match.slots)
        step_logs: list[dict[str, Any]] = []
        committed_side_effects: list[dict[str, Any]] = []
        attempted_effects = []
        windows = {}
        committed_step_keys: set[str] = set()

        def stopped():
            return is_kill_switch_active() or (self.checkpoint is not None and not self.checkpoint())

        def require_target():
            if stopped():
                raise InterruptedError
            hwnd = ctx.get("last_hwnd")
            if not hwnd or not check_desktop_input_safe(
                    expected_hwnd=hwnd, require_foreground=True, include_title=False).allowed:
                raise RuntimeError("UNCERTAIN_FOCUS_BLOCKED")

        def invoke_once(control, anchor=None):
            from src.safety.kill_switch import check_before_business_uia_mutation, record_business_uia_mutation
            try:
                pattern = getattr(control, "__dict__", {}).get("_sd_cached_invoke") or control.GetPattern(auto.PatternId.InvokePattern)
            except Exception:
                pattern = None
            if not pattern and anchor:
                # Only rebind before dispatch. An Invoke exception has unknown effects.
                require_target()
                fresh = _find_uia_control(active_win, anchor, timeout_s=0.45)
                pattern = fresh.GetPattern(auto.PatternId.InvokePattern) if fresh else None
            require_target()
            if not pattern or not check_before_business_uia_mutation():
                raise RuntimeError("invoke_unavailable")
            stamp = time.perf_counter_ns()
            pattern.Invoke(waitTime=0)
            record_business_uia_mutation(stamp)

        dispatch_counts: dict[str, int] = {}
        uwp_relaunch_retries = 0
        post_assert_poll_ms_total = 0.0
        com_rec_start = get_com_recovery_count()

        active_win = None
        last_extracted: str | None = None
        first_action_ms: float | None = None
        first_action_done_ms: float | None = None

        import uiautomation as auto

        def _make_result(
            *,
            success: bool,
            failed_step: int | None = None,
            failure_reason: str | None = None,
            aborted: bool = False,
        ) -> SkillExecutionResult:
            return SkillExecutionResult(
                matched=True,
                skill_id=match.skill_id,
                success=success,
                extracted_result=last_extracted,
                failed_step=failed_step,
                failure_reason=failure_reason,
                aborted=aborted,
                match_ms=match.match_ms,
                first_desktop_action_ms=first_action_ms,
                first_desktop_action_done_ms=first_action_done_ms,
                exec_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                step_logs=step_logs,
                committed_side_effects=committed_side_effects,
                skill_revision=skill.get("_revision", ""),
                attempted_effects=attempted_effects,
                side_effect_replays=sum(max(0, count - 1) for count in dispatch_counts.values()),
                uwp_relaunch_retries=uwp_relaunch_retries,
                post_assert_poll_ms_total=round(post_assert_poll_ms_total, 1),
                com_recoveries=max(0, get_com_recovery_count() - com_rec_start),
            )

        try:
            if "src_file" in ctx or "dst_file" in ctx:
                source = sandbox_text(ctx["src_file"])
                sandbox_text(ctx["dst_file"], new=True)
                ctx["src_name"] = source.name
                ctx["source_text"] = source.read_text(encoding="utf-8-sig")
            if "expr" in ctx:
                expression_value(ctx["expr"])
        except (OSError, ValueError, KeyError) as exc:
            return _make_result(success=False, failed_step=0, failure_reason=str(exc), aborted=True)

        with auto.UIAutomationInitializerInThread():
            for idx, raw_step in enumerate(skill.get("steps") or [], start=1):
                if "classic_id" in ctx:
                    if raw_step.get("action") == "send_keys" and raw_step.get("keys") == ["CTRL", "N"]:
                        raw_step = {"action": "confirm_new_document"}
                    elif raw_step.get("action") in ("input_chinese", "read_control"):
                        edit_anchor = {"class_name": "Edit", "depth": 1}
                        raw_step = dict(raw_step, anchor=edit_anchor)
                        if raw_step.get("post_assert"):
                            raw_step["post_assert"] = dict(raw_step["post_assert"], anchor=edit_anchor)
                if self.on_step:
                    self.on_step(idx, raw_step["action"])
                if stopped():
                    return _make_result(
                        success=False,
                        failed_step=idx,
                        failure_reason="ABORTED_BY_KILL_SWITCH",
                        aborted=True,
                    )

                # Runtime lockscreen guard before every step (never send input to lockscreen!)
                guard = check_desktop_input_safe(require_foreground=False, include_title=False)
                if not guard.allowed:
                    return _make_result(
                        success=False,
                        failed_step=idx,
                        failure_reason=f"{guard.code}: {guard.reason}",
                        aborted=True,
                    )

                st_t0 = time.perf_counter()
                step = _render_template(raw_step, ctx)
                action = step.get("action")
                if first_action_ms is None and action in (
                    "launch_app", "focus_window", "uia_click", "calc_enter_expression",
                    "input_chinese", "send_keys", "read_control", "save_notepad_file",
                ):
                    first_action_ms = round((st_t0 - t0) * 1000.0, 2)

                ok = True
                detail = ""
                step_key = f"{idx}:{action}:{step.get('path') or step.get('target') or ''}"

                # Strict side-effect idempotency guard: never replay an already committed side-effect step
                if action in SIDE_EFFECT_ACTIONS and step_key in committed_step_keys:
                    ok = False
                    detail = f"side_effect_replay_blocked:{step_key}"
                    step_logs.append({"step": idx, "action": action, "ok": False, "detail": detail, "ms": 0.0})
                    return _make_result(success=False, failed_step=idx, failure_reason=detail)

                try:
                    if action in SIDE_EFFECT_ACTIONS:
                        dispatch_counts[step_key] = dispatch_counts.get(step_key, 0) + 1
                    if action in SIDE_EFFECT_ACTIONS or action in ("launch_app", "focus_window"):
                        attempted_effects.append({"step": idx, "action": action})
                    if action == "launch_app":
                        active_win = None
                        target_app_meta = {
                            "process_name": step.get("app_process") or skill.get("target_app", {}).get("process_name"),
                            "window_class": step.get("window_class") or skill.get("target_app", {}).get("window_class"),
                            "title_contains": step.get("title_contains"),
                        }
                        res = tool_app_control(
                            "launch",
                            target=step["target"],
                            args=step.get("args", ""),
                            timeout_ms=int(step.get("timeout_ms", 5000)),
                        )
                        if res.get("code") in ("LOCKSCREEN_BLOCKED", "UNCERTAIN_FOCUS_BLOCKED"):
                            return _make_result(success=False, failed_step=idx, failure_reason=f"{res['code']}: {res.get('error')}", aborted=True)
                        ok = bool(res.get("ok"))
                        win_info = res.get("window") or {}
                        hwnd = win_info.get("hwnd")
                        detail = f"hwnd={hwnd}"
                        if ok and hwnd:
                            ctx["last_hwnd"] = hwnd
                            active_win = _find_uia_window(
                                hwnd=hwnd,
                                process_name=target_app_meta["process_name"],
                                window_class=target_app_meta["window_class"],
                                title_contains=target_app_meta["title_contains"],
                                timeout_s=2.0,
                            )
                        # Bounded 1x UWP Calculator cold-start relaunch retry (idempotent: only if window truly absent)
                        if (not ok or not active_win) and _is_uwp_calculator_target(target_app_meta, step["target"]) and uwp_relaunch_retries < MAX_UWP_RELAUNCH_RETRIES:
                            existing = _find_uia_window(
                                process_name=target_app_meta["process_name"],
                                window_class=target_app_meta["window_class"],
                                title_contains=target_app_meta["title_contains"] or "计算器",
                                timeout_s=0.6,
                            )
                            if existing:
                                active_win = existing
                                ctx["last_hwnd"] = existing.NativeWindowHandle
                                focus_hwnd(existing.NativeWindowHandle)
                                ok = True
                                detail += ",uwp_idempotent_attached"
                            else:
                                if stopped():
                                    raise InterruptedError
                                uwp_relaunch_retries += 1
                                res2 = tool_app_control(
                                    "launch",
                                    target=step["target"],
                                    args=step.get("args", ""),
                                    timeout_ms=int(step.get("timeout_ms", 5000)),
                                )
                                win_info2 = res2.get("window") or {}
                                hwnd2 = win_info2.get("hwnd")
                                active_win = _find_uia_window(
                                    hwnd=hwnd2,
                                    process_name=target_app_meta["process_name"],
                                    window_class=target_app_meta["window_class"],
                                    title_contains=target_app_meta["title_contains"] or "计算器",
                                    timeout_s=3.5,
                                )
                                ok = bool(active_win)
                                if active_win:
                                    ctx["last_hwnd"] = active_win.NativeWindowHandle
                                    focus_hwnd(active_win.NativeWindowHandle)
                                detail += f",uwp_relaunch_retry=1(ok={ok},hwnd={ctx.get('last_hwnd')})"

                        ok = bool(ok and active_win)
                        if ok:
                            windows[target_app_meta["process_name"]] = ctx["last_hwnd"]
                            if match.skill_id == "notepad_chinese_input":
                                classic = _classic_blank_editor(active_win, win_info, res.get("new_process"))
                                if classic:
                                    ctx["classic_id"] = classic

                    elif action == "focus_window":
                        target_app = step.get("target_app") or skill.get("target_app") or {}
                        hint_hwnd = windows.get(target_app.get("process_name"))
                        active_win = _find_uia_window(
                            hwnd=hint_hwnd,
                            process_name=target_app.get("process_name"),
                            window_class=target_app.get("window_class"),
                            title_contains=target_app.get("title_contains"),
                            timeout_s=float(step.get("timeout_s", 3.0)),
                        )
                        # Bounded 1x UWP Calculator cold-start relaunch retry if focus_window missed UWP host startup
                        if (not active_win) and _is_uwp_calculator_target(target_app) and uwp_relaunch_retries < MAX_UWP_RELAUNCH_RETRIES:
                            if stopped():
                                raise InterruptedError
                            uwp_relaunch_retries += 1
                            tool_app_control("launch", target="计算器", timeout_ms=5000)
                            active_win = _find_uia_window(
                                process_name=target_app.get("process_name"),
                                window_class=target_app.get("window_class"),
                                title_contains=target_app.get("title_contains"),
                                timeout_s=4.0,
                            )
                            detail_suffix = f",uwp_relaunch_retry=1(found={active_win is not None})"
                        else:
                            detail_suffix = ""
                        if not active_win:
                            ok = False
                            detail = f"window_not_found({target_app}){detail_suffix}"
                        else:
                            hwnd = active_win.NativeWindowHandle
                            if stopped():
                                raise InterruptedError
                            focused = focus_hwnd(hwnd)
                            ctx["last_hwnd"] = hwnd
                            if focused and _is_uwp_calculator_target(target_app):
                                if not _wait_for_focus(hwnd, stopped):
                                    raise RuntimeError("UNCERTAIN_FOCUS_BLOCKED")
                            require_target()
                            detail = f"focused hwnd={hwnd}{detail_suffix}"

                    elif action == "uia_click":
                        if not active_win:
                            raise RuntimeError("No active UIA window bound")
                        ctrl = _find_uia_control(active_win, step["anchor"], timeout_s=float(step.get("timeout_s", 2.0)))
                        if not ctrl:
                            ok = False
                            detail = f"control_not_found({step['anchor']})"
                        else:
                            invoke_once(ctrl, step["anchor"])
                            detail = "invoked"

                    elif action == "calc_enter_expression":
                        require_target()
                        expression_value(step["expression"])
                        expr = re.sub(r"\s", "", step["expression"])
                        btn_map = _collect_calc_buttons(active_win)
                        buttons = []
                        for aid in ["clearButton"] + [CALC_CHAR_TO_AUTOMATION_ID[ch] for ch in expr + "="]:
                            btn = btn_map.get(aid) or _find_uia_control(
                                active_win, {"automation_id": aid, "depth": 8}, timeout_s=1)
                            if not btn:
                                raise RuntimeError(f"Calculator button not found: {aid}")
                            buttons.append((btn, aid))
                        for btn, aid in buttons:
                            invoke_once(btn, {"automation_id": aid, "depth": 8})
                        ctx["calculated"] = expr
                        detail = f"buttons={len(buttons)}"

                    elif action == "confirm_new_document" and "classic_id" in ctx:
                        require_target()
                        if _classic_blank_editor(active_win, win_info, res.get("new_process")) != ctx["classic_id"]:
                            raise RuntimeError("classic_editor_changed")
                        detail = "fresh_empty_document_verified"

                    elif action == "input_chinese":
                        identity = None
                        if step.get("anchor"):
                            require_target()
                            ctrl = _find_uia_control(active_win, step["anchor"], timeout_s=2)
                            if not ctrl:
                                raise RuntimeError("editor_not_found")
                            focused, why = _ensure_control_focused(active_win, ctrl, ctx["last_hwnd"])
                            if not focused:
                                raise RuntimeError(why)
                            identity = tuple(ctrl.GetRuntimeId())
                            if "classic_id" in ctx and identity != ctx["classic_id"]:
                                raise RuntimeError("classic_editor_changed")
                            ctx["editor_id"] = identity
                            if "new_tab" in ctx and (_selected_tab(active_win) or (None,))[0] != ctx["new_tab"]:
                                raise RuntimeError("tab_changed")
                        if stopped():
                            raise InterruptedError
                        result = tool_input_chinese_text(
                            text=step["text"], strategy=step.get("strategy", "auto"),
                            hwnd=ctx.get("last_hwnd"), expected_control=identity,
                            clear_existing=bool(step.get("clear_existing")), verify=True)
                        dispatch_counts[step_key] = int(result.get("attempts", 1))
                        ok = (result.get("ok") is True and result.get("verified") is True
                              and dispatch_counts[step_key] == 1)
                        detail = f"input={result.get('code')} verified={ok}"
                        if ok:
                            ctx["verified_text"] = step["text"]

                    elif action == "send_keys":
                        require_target()
                        keys = [str(k).upper() for k in step["keys"]]
                        new_tab = keys == ["CTRL", "N"]
                        previous = _selected_tab(active_win) if new_tab else None
                        if new_tab and not previous:
                            raise RuntimeError("previous_tab_unconfirmed")
                        require_target()
                        if not _send_vk_chord([VK_MAP[k] for k in keys], expected_hwnd=ctx["last_hwnd"]):
                            raise RuntimeError("chord_not_confirmed")
                        if new_tab:
                            until = time.monotonic() + 3
                            while time.monotonic() < until:
                                require_target()
                                current = _selected_tab(active_win)
                                if current and current[0] != previous[0]:
                                    ctx["new_tab"] = current[0]
                                    break
                                if wait_kill_switch_ms(20):
                                    raise InterruptedError
                            if "new_tab" not in ctx:
                                raise RuntimeError("new_tab_unconfirmed")
                        detail = f"keys={'+'.join(keys)}"

                    elif action == "read_control":
                        require_target()
                        if step.get("select_tab_contains"):
                            name = Path(step["select_tab_contains"])
                            until = time.monotonic() + 3
                            while True:
                                tab = _selected_tab(active_win)
                                if tab and tab[1] in (name.name.casefold(), name.stem.casefold()):
                                    break
                                if time.monotonic() >= until or stopped():
                                    raise RuntimeError("source_tab_unconfirmed")
                                wait_kill_switch_ms(25)
                        ctrl = _find_uia_control(active_win, step["anchor"], timeout_s=float(step.get("timeout_s", 4.0)))
                        if not ctrl:
                            ok = False
                            detail = f"control_not_found({step['anchor']})"
                        else:
                            val = ""
                            matched_val: str | None = None
                            regex_pat = step.get("extract_regex")
                            r_deadline = time.perf_counter() + float(step.get("non_empty_wait_s", 2.0))
                            while True:
                                require_target()
                                val = _read_control_text(ctrl)
                                if "classic_id" in ctx:
                                    if (tuple(ctrl.GetRuntimeId()) != ctx["classic_id"]
                                            or not matches_document(val, ctx["verified_text"])):
                                        raise RuntimeError("classic_document_changed")
                                    require_target()
                                if step.get("save_as") == "calc_result":
                                    number = re.search(r"(?<![\d.,])-?\d[\d,.]*\s*$", val.replace("−", "-"))
                                    if number and matches_result(number[0], ctx["calculated"]):
                                        matched_val = number[0].strip()
                                        break
                                    if time.perf_counter() >= r_deadline:
                                        raise RuntimeError("calculator_result_mismatch")
                                    wait_kill_switch_ms(16)
                                    continue
                                if "source_text" in ctx and step.get("save_as") == "expr" and not matches_document(val, ctx["source_text"]):
                                    raise RuntimeError("source_document_changed")
                                if regex_pat:
                                    m_val = re.search(regex_pat, val)
                                    if m_val:
                                        matched_val = m_val.group(1) if m_val.lastindex else m_val.group(0)
                                        break
                                elif val.strip():
                                    matched_val = val
                                    break
                                if time.perf_counter() >= r_deadline:
                                    break
                                if wait_kill_switch_ms(32):
                                    raise InterruptedError
                            if regex_pat and matched_val is None:
                                ok = False
                                detail = "readback_pattern_mismatch"
                            else:
                                final_v = (matched_val or val).strip()
                                var_name = step.get("save_as", "result")
                                ctx[var_name] = final_v
                                last_extracted = final_v
                                detail = f"{var_name} length={len(final_v)}"

                    elif action == "save_notepad_file":
                        require_target()
                        editor = _find_uia_control(active_win, {"class_name": "RichEditD2DPT", "depth": 8})
                        expected = ctx["verified_text"]
                        if (not editor or tuple(editor.GetRuntimeId()) != ctx["editor_id"] or
                                (_selected_tab(active_win) or (None,))[0] != ctx["new_tab"] or
                                not matches_document(_read_control_text(editor), expected)):
                            raise RuntimeError("editor_changed_before_save")
                        publish_new_text(step["path"], expected, stopped)
                        detail = "sandbox_copy_verified"

                    elif action == "read_file_expr":
                        p = sandbox_text(step["path"])
                        if not p.exists():
                            ok = False
                            detail = f"file_not_found:{p}"
                        else:
                            content = p.read_text(encoding="utf-8")
                            m_expr = re.search(step.get("regex", r"([0-9]+(?:\.[0-9]+)?(?:\s*[+\-*/×÷]\s*[0-9]+(?:\.[0-9]+)?)+)"), content)
                            if not m_expr:
                                ok = False
                                detail = "expr_not_found_in_file"
                            else:
                                ctx[step.get("save_as", "expr")] = m_expr.group(1)
                                detail = f"extracted_expr={m_expr.group(1)}"
                    else:
                        ok = False
                        detail = f"unknown_action:{action}"

                    if ok and action in SIDE_EFFECT_ACTIONS:
                        committed_step_keys.add(step_key)
                        committed = {"step": idx, "action": action}
                        if action == "save_notepad_file":
                            committed["path"] = step["path"]
                        committed_side_effects.append(committed)
                    if stopped():
                        raise InterruptedError
                    post = step.get("post_assert")
                    if ok and post:
                        ptype = post.get("type")
                        if ptype == "control_contains":
                            c = _find_uia_control(active_win, post["anchor"], timeout_s=2.0)
                            actual = _read_control_text(c) if c else ""
                            expected = str(post["expected"])
                            if not c or not matches_document(actual, expected):
                                ok = False
                                detail += " | document_mismatch"
                        elif ptype == "control_non_empty":
                            require_target()
                            # Read the live property again. Rebind once on stale or missing data.
                            c = ctrl if action == "read_control" and post["anchor"] == step["anchor"] else None
                            try:
                                actual = _read_control_text(c).strip() if c else ""
                            except Exception:
                                actual = ""
                            if not actual:
                                c = _find_uia_control(active_win, post["anchor"], timeout_s=2.0)
                                actual = _read_control_text(c).strip() if c else ""
                            require_target()
                            if action == "read_control" and step.get("save_as") == "calc_result":
                                if actual.replace("−", "-") != val.strip().replace("−", "-"):
                                    raise RuntimeError("calculator_result_changed")
                            if not actual:
                                ok = False
                                detail += " | post_assert_failed: empty control"
                        elif ptype == "file_contains":
                            fp = Path(post["path"])
                            expected = str(post["expected"])
                            poll_ok, waited_ms, polls, poll_reason = _poll_file_contains_bounded(
                                fp=fp,
                                expected=expected,
                                max_wait_ms=int(post.get("poll_timeout_ms", MAX_FILE_ASSERT_POLL_MS)),
                            )
                            post_assert_poll_ms_total += waited_ms
                            if poll_ok and action == "save_notepad_file":
                                poll_ok = fp.read_bytes() == ctx["verified_text"].encode("utf-8")
                            if poll_ok:
                                detail += f" | post_assert_ok(poll_ms={waited_ms},polls={polls})"
                            else:
                                ok = False
                                detail += f" | post_assert_failed(poll_ms={waited_ms},polls={polls}): {poll_reason}"
                        else:
                            raise ValueError("unknown_post_assert")
                except InterruptedError:
                    return _make_result(
                        success=False,
                        failed_step=idx,
                        failure_reason="ABORTED_BY_KILL_SWITCH",
                        aborted=True,
                    )
                except Exception as exc:
                    ok = False
                    detail = f"exception:{exc}"

                if first_action_done_ms is None and first_action_ms is not None:
                    first_action_done_ms = round((time.perf_counter() - t0) * 1000.0, 1)

                step_logs.append({
                    "step": idx,
                    "action": action,
                    "ok": ok,
                    "detail": detail,
                    "ms": round((time.perf_counter() - st_t0) * 1000.0, 1),
                })

                if not ok:
                    return _make_result(
                        success=False,
                        failed_step=idx,
                        failure_reason=detail,
                    )

        return _make_result(success=True)
