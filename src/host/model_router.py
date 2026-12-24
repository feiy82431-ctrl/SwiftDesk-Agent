"""Stratified Model Router for SwiftDesk Agent (Phase 3 Iteration 1).

Enforces conservative evidence-based routing without extrapolating small-sample Hydrogen
results onto complex multi-step tasks:
- Short-task pilot (`short_pilot`): `gemini-4-hydrogen-low`
  ONLY for bounded single-app short tasks (`T1_calc`, `T2_notepad_cn`, `T4_browser_search`)
  or explicit user short-pilot mode; automatically falls back to `gemini-helium-low` on failure.
- Long-task default & fallback (`long_default`): `gemini-helium-low`
  Default for `T3_explorer_sandbox`, `T5_cross_app`, `T6_unfamiliar_settings`, `T8A_occlusion`,
  multi-app workflows, and unfamiliar tasks (proven 70/70 = 100% in Phase 2).
- Complex self-healing (`complex`): `gemini-4-neon-medium`
  Explicit complex mode or secondary fallback when `gemini-helium-low` / L0 requires deeper reasoning.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re

SHORT_PILOT_MODEL = "gemini-4-hydrogen-low"
LONG_DEFAULT_MODEL = "gemini-helium-low"
COMPLEX_SELF_HEAL_MODEL = "gemini-4-neon-medium"

SHORT_PILOT_TASK_IDS = frozenset({
    "T1_calc",
    "T2_notepad_cn",
    "T4_browser_search",
})

LONG_DEFAULT_TASK_IDS = frozenset({
    "T3_explorer_sandbox",
    "T5_cross_app",
    "T6_unfamiliar_settings",
    "T8A_occlusion",
})

_LONG_OR_COMPLEX_RE = re.compile(
    r"(资源管理器|新建文件夹|重命名|移动|归档|跨应用|写回|保存至|另存为|设置|开关|遮挡|最小化|恢复|批量|多个窗口|explorer|settings|archive|cross.?app)",
    re.IGNORECASE,
)
_SHORT_SINGLE_APP_RE = re.compile(
    r"(计算器|记事本.*输入|搜索|打开.*必应|打开.*bing|calc|notepad.*input)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RoutingDecision:
    tier: str  # "short_pilot" | "long_default" | "complex"
    model: str
    fallback_tiers: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    reason: str = ""


def route_model_tier(
    prompt: str = "",
    mode: str = "auto",
    task_id: str | None = None,
) -> RoutingDecision:
    """Select the initial model tier and ordered fallback chain."""
    m = (mode or "auto").strip().lower()

    if m in ("complex", "复杂", "复杂自愈"):
        return RoutingDecision(
            tier="complex",
            model=COMPLEX_SELF_HEAL_MODEL,
            fallback_tiers=(),
            reason="explicit_complex_mode",
        )

    if m in ("long_default", "long", "长任务", "长任务默认", "helium"):
        return RoutingDecision(
            tier="long_default",
            model=LONG_DEFAULT_MODEL,
            fallback_tiers=(("complex", COMPLEX_SELF_HEAL_MODEL),),
            reason="explicit_long_default_mode",
        )

    if m in ("short_pilot", "short", "fast", "短任务", "短任务试点", "hydrogen"):
        return RoutingDecision(
            tier="short_pilot",
            model=SHORT_PILOT_MODEL,
            fallback_tiers=(
                ("long_default", LONG_DEFAULT_MODEL),
                ("complex", COMPLEX_SELF_HEAL_MODEL),
            ),
            reason="explicit_short_pilot_mode",
        )

    # Auto mode: explicit benchmark/known task_id takes precedence
    if task_id:
        if task_id in SHORT_PILOT_TASK_IDS:
            return RoutingDecision(
                tier="short_pilot",
                model=SHORT_PILOT_MODEL,
                fallback_tiers=(
                    ("long_default", LONG_DEFAULT_MODEL),
                    ("complex", COMPLEX_SELF_HEAL_MODEL),
                ),
                reason=f"auto_known_short_task:{task_id}",
            )
        return RoutingDecision(
            tier="long_default",
            model=LONG_DEFAULT_MODEL,
            fallback_tiers=(("complex", COMPLEX_SELF_HEAL_MODEL),),
            reason=f"auto_known_long_or_default_task:{task_id}",
        )

    # Free-form prompt heuristic: conservative — ONLY route unambiguous short single-app tasks to Hydrogen
    text = (prompt or "").strip()
    if (re.search(r"多步排错|故障诊断|逐项排查|复杂推理", text) or
            (len(text) > 220 and len(re.findall(r"然后|接着|并且|最后|再将", text)) >= 3)):
        return RoutingDecision("complex", COMPLEX_SELF_HEAL_MODEL, reason="auto_diagnostic_or_many_steps")
    if text and not _LONG_OR_COMPLEX_RE.search(text) and _SHORT_SINGLE_APP_RE.search(text) and len(text) <= 220:
        return RoutingDecision(
            tier="short_pilot",
            model=SHORT_PILOT_MODEL,
            fallback_tiers=(
                ("long_default", LONG_DEFAULT_MODEL),
                ("complex", COMPLEX_SELF_HEAL_MODEL),
            ),
            reason="auto_prompt_short_single_app",
        )

    return RoutingDecision(
        tier="long_default",
        model=LONG_DEFAULT_MODEL,
        fallback_tiers=(("complex", COMPLEX_SELF_HEAL_MODEL),),
        reason="auto_default_long_conservative",
    )
