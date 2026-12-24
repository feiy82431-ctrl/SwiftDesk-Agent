"""Module C: Control engine profile switching (HCU vs CUA Driver) & benchmark lock."""
from __future__ import annotations

import json
import shutil
import tempfile
import os
from pathlib import Path

from src.common.paths import (
    AGENTS_DIR,
    BENCHMARK_LOCK_FILE,
    CONFIG_DIR,
    CUA_DRIVER_EXE,
    CUA_DRIVER_HOME,
    HCU_EXE,
    MCP_CONFIG_FILE,
    ROOT_DIR,
)

PROFILE_FILES = {
    "hcu": CONFIG_DIR / "mcp_profile_hcu.json",
    "cua": CONFIG_DIR / "mcp_profile_cua.json",
    "cua_t3_shortcut": CONFIG_DIR / "mcp_profile_cua_t3_shortcut.json",
}


def assemble_official_skills() -> dict[str, str]:
    """Assemble official HCU and CUA Driver skills under .agents/skills/."""
    installed = {}

    # 1. HCU official skill (from third_party/Hybrid-Computer-Use/instructions)
    hcu_skill_dir = AGENTS_DIR / "skills" / "hcu-desktop"
    hcu_skill_dir.mkdir(parents=True, exist_ok=True)
    hcu_instr = ROOT_DIR / "third_party" / "Hybrid-Computer-Use" / "instructions"
    base_md = (hcu_instr / "base.md").read_text(encoding="utf-8")
    hybrid_md = (hcu_instr / "hybrid.md").read_text(encoding="utf-8")
    _atomic_write((hcu_skill_dir / "base.md"), base_md.encode("utf-8"))
    _atomic_write((hcu_skill_dir / "hybrid.md"), hybrid_md.encode("utf-8"))

    hcu_skill_md = (
        "---\n"
        "name: hcu-desktop\n"
        "description: >-\n"
        "  Operate real Windows 11 desktop applications via Microsoft Hybrid Computer Use (HCU)\n"
        "  MCP (`AX` and `GUI` tools) paired with `swiftdesk_core` (`input_chinese_text`,\n"
        "  `app_control`, `capture_region_fast`). Use whenever the HCU profile is active.\n"
        "---\n\n"
        "# SwiftDesk HCU Desktop Control Skill\n\n"
        "## SwiftDesk Windows Fast-Path Rules\n"
        "- Use `mcp_swiftdesk_core_app_control` to launch/focus/switch Windows apps in milliseconds.\n"
        "- Use `mcp_hcu_AX` for semantic UI Automation: prefer `mode: \"apps\"` / `mode: \"find\"` / `mode: \"observe\"`,\n"
        "  and batch up to 64 known actions + conditional `wait` steps into ONE `mode: \"act\"` call with `observe: \"diff\"`.\n"
        "- In Calculator or multi-button dialogs, batch ALL button clicks (digits, operators, `=`) into ONE `AX act` call rather than one call per button.\n"
        "- NEVER pass `toolSummary` inside `mcp_hcu_GUI` (HCU GUI schema has `additionalProperties: false`); for a screenshot pass `{\"actions\":[{\"type\":\"screenshot\"}]}`.\n"
        "- For Chinese text (including Chinese punctuation and digits), ALWAYS call `mcp_swiftdesk_core_input_chinese_text`\n"
        "  after focusing the edit field so Windows Pinyin IME never swallows characters.\n"
        "- Use `mcp_hcu_GUI` (`screenshot` / `zoom`) or `mcp_swiftdesk_core_capture_region_fast(ocr=true)` only when AX lacks a label.\n"
        "- Never invent results: always read back and verify the actual UI state or saved file.\n\n"
        "---\n\n"
        + base_md
        + "\n\n---\n\n"
        + hybrid_md
    )
    _atomic_write((hcu_skill_dir / "SKILL.md"), hcu_skill_md.encode("utf-8"))
    installed["hcu"] = str(hcu_skill_dir / "SKILL.md")

    # 2. CUA Driver official skill (from bin/cua-driver/skills/cua-driver-rs-v0.85.0-skills)
    cua_skill_src = ROOT_DIR / "bin" / "cua-driver" / "skills" / "cua-driver-rs-v0.85.0-skills"
    cua_skill_dir = AGENTS_DIR / "skills" / "cua-driver-desktop"
    cua_skill_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("WINDOWS.md", "WORKFLOW.md", "BROWSER.md", "RUNTIME.md", "VISUAL.md"):
        src_f = cua_skill_src / fname
        if src_f.exists():
            shutil.copy2(src_f, cua_skill_dir / fname)

    orig_cua_skill = (cua_skill_src / "SKILL.md").read_text(encoding="utf-8")
    # Replace frontmatter name so directory name `cua-driver-desktop` matches frontmatter `name`
    if orig_cua_skill.startswith("---"):
        parts = orig_cua_skill.split("---", 2)
        body = parts[2]
    else:
        body = orig_cua_skill

    cua_skill_md = (
        "---\n"
        "name: cua-driver-desktop\n"
        "description: >-\n"
        "  Operate real Windows 11 desktop applications via CUA Driver MCP (`apps`, `computer`, `browser`)\n"
        "  paired with `swiftdesk_core` (`input_chinese_text`, `app_control`, `capture_region_fast`).\n"
        "  Use whenever the CUA Driver profile is active.\n"
        "---\n\n"
        "## SwiftDesk Windows Fast-Path Rules\n"
        "- Use `mcp_swiftdesk_core_app_control` or `mcp_cua_driver_apps` to launch/select/focus Windows apps.\n"
        "- Use `mcp_cua_driver_computer` to observe numbered controls and batch up to 12 actions per call using the live `view`.\n"
        "- For Chinese text (punctuation + digits), ALWAYS call `mcp_swiftdesk_core_input_chinese_text` after focusing the text field.\n"
        "- Prefer background/semantic control actions when supported; use foreground focus only when required by the app.\n"
        "- Never invent results: verify from fresh state.\n\n"
        + body.lstrip()
    )
    _atomic_write((cua_skill_dir / "SKILL.md"), cua_skill_md.encode("utf-8"))
    installed["cua"] = str(cua_skill_dir / "SKILL.md")

    return installed


def switch_engine_profile(engine: str) -> Path:
    """Atomically switch .agents/mcp_config.json to `hcu`, `cua`, or `cua_t3_shortcut`."""
    eng = engine.strip().lower()
    if eng not in PROFILE_FILES:
        raise ValueError(f"Unsupported engine profile: {engine}. Expected one of {sorted(PROFILE_FILES)}.")
    if eng == "hcu" and not HCU_EXE.exists():
        raise FileNotFoundError(f"HCU binary missing: {HCU_EXE}")
    if eng in ("cua", "cua_t3_shortcut"):
        if not CUA_DRIVER_EXE.exists():
            raise FileNotFoundError(f"CUA Driver binary missing: {CUA_DRIVER_EXE}")
        CUA_DRIVER_HOME.mkdir(parents=True, exist_ok=True)

    src = PROFILE_FILES[eng]
    MCP_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(MCP_CONFIG_FILE, src.read_bytes())
    return MCP_CONFIG_FILE


def set_benchmark_lock(active: bool, profile: str = "none") -> None:
    """Toggle config/benchmark_lock.json read by .agents/hooks/pre_tool_guard.py."""
    BENCHMARK_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(BENCHMARK_LOCK_FILE, json.dumps(
        {"active": bool(active), "profile": profile}, ensure_ascii=False, indent=2).encode("utf-8"))


def _atomic_write(path: Path, payload: bytes):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
