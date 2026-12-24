"""Create disabled local drafts from confirmed successful tasks and validate anchors."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import os
import tempfile
import uuid
from typing import Any
import yaml

from src.common.paths import SKILLS_L0_DIR

FORBIDDEN_COORD_KEYS = frozenset({
    "x", "y", "abs_x", "abs_y", "screen_x", "screen_y",
    "coords", "coordinate", "coordinates", "point", "pos",
    "click_xy", "mouse_x", "mouse_y",
})
FORBIDDEN_COORD_ACTIONS = frozenset({
    "click_xy", "mouse_click_xy", "move_to", "click_coordinate", "raw_click",
})
ALLOWED_ACTIONS = frozenset({
    "launch_app",
    "focus_window",
    "uia_click",
    "calc_enter_expression",
    "input_chinese",
    "send_keys",
    "read_control",
    "save_notepad_file",
    "read_file_expr",
})
ALLOWED_POST_ASSERT_TYPES = frozenset({
    "control_contains",
    "control_non_empty",
    "file_contains",
})
SAFE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


@dataclass
class DraftValidationResult:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    parsed: dict[str, Any] | None = None


def _scan_forbidden_coords(obj: Any, path: str, errors: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in FORBIDDEN_COORD_KEYS:
                errors.append(f"严禁纯坐标字段 `{path}.{k}`：L0 技能必须基于窗口与 UIA 控件锚点")
            _scan_forbidden_coords(v, f"{path}.{k}", errors)
    elif isinstance(obj, list):
        for idx, it in enumerate(obj):
            _scan_forbidden_coords(it, f"{path}[{idx}]", errors)


def validate_skill_draft_yaml(yaml_text: str) -> DraftValidationResult:
    """Validate an L0 skill YAML draft strictly against semantic-anchor & safety rules."""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        data = yaml.safe_load(yaml_text)
    except Exception as exc:
        return DraftValidationResult(valid=False, errors=[f"YAML 语法解析失败：{exc}"])

    if not isinstance(data, dict):
        return DraftValidationResult(valid=False, errors=["YAML 根节点必须为字典对象"])

    skill_id = str(data.get("id") or "").strip()
    if not SAFE_ID_RE.match(skill_id):
        errors.append("`id` 必须为 3–64 位小写字母/数字/下划线且以字母开头（如 `custom_notepad_note`）")

    if not str(data.get("name") or "").strip():
        errors.append("缺少技能显示名称 `name`")

    match_blk = data.get("match")
    patterns = (match_blk.get("patterns") if isinstance(match_blk, dict) else None) or []
    if not isinstance(patterns, list) or not patterns:
        errors.append("缺少 `match.patterns` 正则触发规则列表")
    else:
        for i, pat in enumerate(patterns):
            if not isinstance(pat, str) or not pat.strip():
                errors.append(f"`match.patterns[{i}]` 不能为空")
                continue
            try:
                re.compile(pat, re.IGNORECASE)
            except re.error as re_err:
                errors.append(f"`match.patterns[{i}]` 正则无效：{re_err}")

    target_app = data.get("target_app")
    if not isinstance(target_app, dict):
        errors.append("缺少 `target_app` 窗口元信息（必须含 `process_name` 与 `window_class`）")
    else:
        if not str(target_app.get("process_name") or "").strip():
            errors.append("缺少 `target_app.process_name`（进程名锚点）")
        if not str(target_app.get("window_class") or "").strip():
            errors.append("缺少 `target_app.window_class`（窗口类名锚点）")

    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("缺少 `steps` 执行步骤列表")
    else:
        _scan_forbidden_coords(steps, "steps", errors)
        has_semantic_anchor = False
        has_post_assert = False
        for idx, st in enumerate(steps, start=1):
            if not isinstance(st, dict):
                errors.append(f"第 {idx} 步必须为字典")
                continue
            act = str(st.get("action") or "").strip()
            if act in FORBIDDEN_COORD_ACTIONS:
                errors.append(f"第 {idx} 步禁止纯坐标动作 `{act}`")
            elif act not in ALLOWED_ACTIONS:
                errors.append(f"第 {idx} 步动作 `{act}` 不在受控白名单内：{sorted(ALLOWED_ACTIONS)}")

            anc = st.get("anchor")
            if isinstance(anc, dict) and any(
                str(anc.get(k) or "").strip() for k in ("automation_id", "class_name", "name", "name_regex", "control_type")
            ):
                has_semantic_anchor = True
            elif act in ("uia_click", "input_chinese", "read_control"):
                errors.append(f"第 {idx} 步缺少可用控件锚点")
            if act == "send_keys" and st.get("keys") != ["CTRL", "N"]:
                errors.append("仅允许新建标签页快捷键")
            if act == "input_chinese" and (not st.get("text") or st.get("verify") is not True):
                errors.append("输入必须包含正文和回读要求")
            if act == "calc_enter_expression":
                has_semantic_anchor = True

            pa = st.get("post_assert")
            if isinstance(pa, dict):
                ptype = str(pa.get("type") or "").strip()
                if ptype not in ALLOWED_POST_ASSERT_TYPES:
                    errors.append(f"第 {idx} 步 `post_assert.type` 无效：{ptype}")
                else:
                    has_post_assert = True
                    if ptype.startswith("control_") and not (isinstance(pa.get("anchor"), dict) and
                            any(pa["anchor"].get(k) for k in ("automation_id", "name", "class_name"))):
                        errors.append(f"第 {idx} 步未指定验证控件")
                    if ptype.endswith("_contains") and not pa.get("expected"):
                        errors.append(f"第 {idx} 步未指定预期结果")
                    if ptype == "file_contains" and not pa.get("path"):
                        errors.append(f"第 {idx} 步未指定验证路径")
                    if ptype in ("control_contains", "control_non_empty") and isinstance(pa.get("anchor"), dict):
                        has_semantic_anchor = True

        if not has_semantic_anchor:
            errors.append("至少 1 个步骤必须包含 UIA 控件语义锚点（`automation_id` / `class_name` / `name` / `control_type`）")
        if not has_post_assert:
            errors.append("请为关键结束步骤添加 `post_assert` 后置状态断言以增强自愈能力")

    return DraftValidationResult(
        valid=(len(errors) == 0),
        errors=errors,
        warnings=warnings,
        parsed=data if not errors else None,
    )


def generate_skill_draft_from_history(history_item: dict[str, Any]) -> str:
    """Use only supported templates and the complete successful input."""
    prompt = str(history_item.get("prompt") or "").strip()
    if history_item.get("success") is not True or not prompt:
        raise ValueError("仅支持本次会话中已验证成功且保有完整指令的记录")
    for name in ("calc_expression", "notepad_chinese_input", "cross_app_notepad_calc"):
        spec = yaml.safe_load((SKILLS_L0_DIR / (name + ".yaml")).read_text(encoding="utf-8"))
        for pattern in spec["match"]["patterns"]:
            match = re.fullmatch(pattern, prompt, re.IGNORECASE)
            if not match:
                continue
            # Keep the real capture names, but constrain new drafts to the reviewed example.
            spec.update(id="draft_" + uuid.uuid4().hex[:12], enabled=False,
                        sample_prompt=prompt, name=spec["name"] + "（待启用）",
                        match={"patterns": ["(?=" + re.escape(prompt) + r"\Z)" + pattern]})
            return yaml.safe_dump(spec, allow_unicode=True, sort_keys=False)
    raise ValueError("没有与该指令完全匹配的已验证模板")


def write_skill_file(destination: Path, body: str, *, overwrite: bool = False) -> None:
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as fp:
        stage = Path(fp.name)
        try:
            fp.write(body.encode("utf-8"))
            fp.flush()
            os.fsync(fp.fileno())
        except Exception:
            fp.close()
            stage.unlink(missing_ok=True)
            raise
    try:
        if overwrite:
            stage.replace(destination)
        elif os.name == "nt":
            stage.rename(destination)
        else:
            os.link(stage, destination)
    finally:
        stage.unlink(missing_ok=True)


def save_validated_skill_draft(
    yaml_text: str,
    skills_dir: Path | None = None,
    overwrite: bool = False,
) -> tuple[bool, DraftValidationResult, Path | None]:
    """Validate draft strictly and persist to `skills_l0/<id>.yaml` only if valid."""
    val = validate_skill_draft_yaml(yaml_text)
    if not val.valid or not val.parsed:
        return (False, val, None)

    target_dir = skills_dir or SKILLS_L0_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    skill_id = str(val.parsed["id"])
    out_path = target_dir / f"{skill_id}.yaml"
    if out_path.exists() and not overwrite:
        val.valid = False
        val.errors.append(f"技能文件已存在：{out_path.name}（请更换 id 或选择覆盖）")
        return (False, val, None)

    val.parsed["enabled"] = False
    try:
        write_skill_file(out_path, yaml.safe_dump(val.parsed, allow_unicode=True, sort_keys=False),
                         overwrite=overwrite)
    except OSError as exc:
        return False, DraftValidationResult(valid=False, errors=[str(exc)]), None
    return (True, val, out_path)
