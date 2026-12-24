"""Phase 2 Automated 8-Task Real-Desktop Benchmark Suite (Hardened Pre-flight & Step 2B).

Key guarantees:
- Deterministic `code_hash` & `run_id` isolation: atomic `logs/<run_id>_manifest.json` +
  append-only `logs/<run_id>.jsonl`, idempotent `--resume <run_id>` that REFUSES cross-version merge.
- Dual-metric TTFA (`ttfa_first_tool_ms` & `ttfa_first_desktop_action_ms`) across L0, HCU, CUA.
- 4-bucket memory breakdown (`swiftdesk_self_rss_mb`, `agy_tree_rss_mb`, `target_apps_rss_mb`,
  `system_min_available_ram_mb`) + non-zero cached `psutil` CPU sampling.
- Strict zero cross-task Token/Turn drift (session reset & per-step usage accounting on timeout/crash).
- Strict anti-cheat hook (`read_file`/`view_file` restricted to `.agents/skills/` only;
  all shell/write/browser built-ins blocked).
- Dual-track CUA profiles (`cua_baseline` vs `cua_t3_shortcut`), strictly separated in logs & summaries,
  preserving foreground protection and browser permissions unchanged.
- Scoped post-task cleanup: closes ONLY test-created windows/processes & sandbox_test data.
- Circuit breakers: 3 consecutive session crashes, unexpected kill-switch, system RAM < 500 MB,
  or Gemini 5h < 15% / Weekly < 20%.
- NIST/NumPy linear-interpolated percentiles for BOTH all-sample and success-only subsets.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import sys
import threading
import time
from typing import Any
import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.common.dpi import enable_per_monitor_dpi_aware_v2
from src.common.paths import LOGS_DIR, SANDBOX_DIR
from src.common.process_isolation import suspend_conflicting_engines
from src.engines.profile_manager import assemble_official_skills, set_benchmark_lock, switch_engine_profile
from src.host.agy_session import (
    AgySession,
    QuotaThresholdExceeded,
    enforce_quota_guard,
    query_agy_usage,
    sample_disaggregated_memory,
)
from src.mcp.swiftdesk_core_mcp import (
    list_visible_windows,
    reclaim_light_edge_processes,
    run_uia_with_com_recovery,
    tool_app_control,
    tool_input_chinese_text,
)
from src.safety.desktop_guard import probe_desktop_state
from src.safety.kill_switch import (
    INPUT,
    INPUT_KEYBOARD,
    KEYBDINPUT,
    KEYEVENTF_KEYUP,
    KillSwitchDaemon,
    SWIFTDESK_KILL_INJECT_TAG,
    VK_ESCAPE,
    VK_LCONTROL,
    VK_LMENU,
    get_signal_trace,
    get_stuck_modifiers,
    is_kill_switch_active,
    record_worker_ack,
    reset_global_kill_switch,
    reset_signal_trace,
    set_active_stage,
    wait_kill_switch_ms,
)
from src.skills.skill_engine import L0SkillEngine
from src.verifiers.t4_browser_verifier import verify_t4_browser_search_readonly

enable_per_monitor_dpi_aware_v2()

TASK2_TEXT = "SwiftDesk测试：2026年12月24日，第1次中文输入验证！包含全角标点（逗号、句号、冒号、叹号）与数字1234567890。"
TASK5_EXPR_FILE = SANDBOX_DIR / "task5_expr.txt"
TASK5_RESULT_FILE = SANDBOX_DIR / "task5_result.txt"
TASK3_DIR = SANDBOX_DIR / "task3"
TASK3_ARCHIVE = TASK3_DIR / "archive"
SETTINGS_TOGGLE_ID = "SystemSettings_Accessibility_CursorIndicator_IsEnabled_ToggleSwitch"
MIN_SYSTEM_RAM_MB = 500.0
MAX_CONSECUTIVE_ENV_CRASHES = 3


def compute_code_hash() -> str:
    """Compute deterministic 12-hex SHA256 across all immutable execution source/config/skill files."""
    h = hashlib.sha256()
    patterns = [
        ("src", "*.py"),
        ("skills_l0", "*.yaml"),
        (".agents/hooks", "*.py"),
        (".agents", "hooks.json"),
        ("config", "mcp_profile_*.json"),
        ("config", "cua_driver_policy.yaml"),
        ("config", "agy_session_settings.json"),
        ("config/desktop_runtime", "*.json"),
        ("benchmarks", "run_suite.py"),
    ]
    files: list[Path] = []
    for rel_dir, glob_pat in patterns:
        d = ROOT / rel_dir
        if d.exists():
            files.extend(sorted(d.rglob(glob_pat)))
    seen: set[Path] = set()
    for p in sorted(files):
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:12]


def percentile_linear(values: list[float], p: float) -> float | None:
    """NIST / NumPy default linear-interpolated percentile (p in [0, 100])."""
    if not values:
        return None
    s = sorted(float(v) for v in values)
    n = len(s)
    if n == 1:
        return round(s[0], 1)
    k = (n - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, n - 1)
    if f == c:
        return round(s[f], 1)
    return round(s[f] + (k - f) * (s[c] - s[f]), 1)


def make_trial_key(code_hash: str, engine: str, profile: str, model: str, task_id: str, round_idx: int) -> str:
    return f"{code_hash}|{engine}|{profile}|{model}|{task_id}|{round_idx}"


class RunCheckpoint:
    """Atomic manifest + append-only JSONL manager with strict code_hash verification."""

    def __init__(self, run_id: str, code_hash: str, resume: bool = False) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", run_id):
            raise ValueError("Invalid run_id")
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.code_hash = code_hash
        self.jsonl_path = LOGS_DIR / f"{run_id}.jsonl"
        self.manifest_path = LOGS_DIR / f"{run_id}_manifest.json"
        self.completed_keys: set[str] = set()
        self.manifest: dict[str, Any] = {}
        self.recorded_keys = set()
        self._lock = threading.Lock()

        if resume:
            if not self.manifest_path.exists():
                raise FileNotFoundError(f"Cannot resume: manifest missing ({self.manifest_path})")
            self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            old_hash = self.manifest.get("code_hash")
            if old_hash != code_hash:
                raise RuntimeError(
                    f"Code hash mismatch on --resume {run_id}: manifest={old_hash} != current={code_hash}. "
                    "Cross-version result merging is forbidden; start a new run_id."
                )
            if self.manifest.get("schema") != 2 or self.manifest.get("run_id") != run_id:
                raise RuntimeError("Legacy or mismatched run is read-only")
            if not self.jsonl_path.is_file():
                raise RuntimeError("Missing journal")
            for rec in self.load_all_records():
                key = self._check_record(rec)
                self.recorded_keys.add(key)
                if rec["success"] is True:
                    self.completed_keys.add(key)
            if not set(self.manifest["completed_keys"]).issubset(self.completed_keys):
                raise RuntimeError("Manifest has no matching success evidence")
            self.manifest["completed_keys"] = sorted(self.completed_keys)
        else:
            if any((LOGS_DIR / (run_id + suffix)).exists() for suffix in
                   (".jsonl", "_manifest.json", "_summary.json", "_segments.json")):
                raise FileExistsError("Existing run is immutable without explicit resume")
            self.jsonl_path.touch(exist_ok=False)
            self.manifest = {
                "run_id": run_id,
                "schema": 2,
                "code_hash": code_hash,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "jsonl_path": str(self.jsonl_path),
                "percentile_method": "linear_interpolation (NIST/NumPy default, k=(n-1)*p)",
                "completed_keys": [],
                "quota_snapshots": [],
                "halt_reason": None,
            }
            self.save_manifest()

    def is_done(self, trial_key: str) -> bool:
        return trial_key in self.completed_keys

    def _check_record(self, rec):
        key = rec.get("trial_key")
        if (rec.get("run_id") != self.run_id or rec.get("code_hash") != self.code_hash
                or not isinstance(key, str) or not key.startswith(self.code_hash + "|")
                or len(key.split("|")) != 6 or key.split("|")[4] != rec.get("task_id")
                or type(rec.get("success")) is not bool):
            raise ValueError("Invalid journal record")
        if key in self.recorded_keys:
            raise RuntimeError("Duplicate trial key, create a new trial")
        return key

    def append_record(self, rec: dict[str, Any]) -> None:
        with self._lock:
            row = {"code_hash": self.code_hash, "run_id": self.run_id, **rec}
            key = self._check_record(row)
            with self.jsonl_path.open("a", encoding="utf-8") as fp:
                fp.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                fp.flush()
                os.fsync(fp.fileno())
            self.recorded_keys.add(key)
            if row["success"]:
                self.completed_keys.add(key)
            self.manifest["completed_keys"] = sorted(self.completed_keys)
            self.manifest["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.save_manifest()

    def add_quota_snapshot(self, label: str, q_info: dict[str, Any]) -> None:
        self.manifest.setdefault("quota_snapshots", []).append({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "label": label,
            "gemini_5h": q_info.get("gemini_5h"),
            "gemini_weekly": q_info.get("gemini_weekly"),
        })
        self.save_manifest()

    def set_halt(self, reason: str) -> None:
        self.manifest["halt_reason"] = reason
        self.manifest["halted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.save_manifest()

    def save_manifest(self) -> None:
        tmp = self.manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.manifest_path)

    def load_all_records(self) -> list[dict[str, Any]]:
        if not self.jsonl_path.exists():
            return []
        recs = []
        for ln in self.jsonl_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                recs.append(json.loads(ln))
        return recs


def _snapshot_browser_windows_and_pids() -> tuple[set[int], set[int]]:
    hwnds = {
        w["hwnd"]
        for w in list_visible_windows()
        if w["process_name"].lower() in ("msedge.exe", "chrome.exe")
    }
    pids = set()
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info.get("name") or "").lower() in ("msedge.exe", "chrome.exe"):
                pids.add(p.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return hwnds, pids


def clean_desktop_for_task(task_id: str) -> dict[str, Any]:
    """Reserve only unused resources. Never kill apps or discard restored tabs."""
    hwnds, pids = _snapshot_browser_windows_and_pids()
    meta = {"baseline_browser_hwnds": hwnds, "baseline_browser_pids": pids}
    if task_id == "T3_explorer_sandbox":
        TASK3_DIR.mkdir(parents=True, exist_ok=False)
        TASK3_ARCHIVE.mkdir()
    if task_id == "T5_cross_app":
        from src.skills.verified_io import sandbox_text, publish_new_text
        SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
        sandbox_text(TASK5_RESULT_FILE, new=True)
        publish_new_text(TASK5_EXPR_FILE, "36 * 25 + 140\n", is_kill_switch_active)
    if task_id == "T6_unfamiliar_settings":
        raise RuntimeError("Archived settings mutation is disabled. Use the read-only status gate.")
    return meta


def post_task_cleanup(task_id: str, setup_meta: dict[str, Any]) -> None:
    if task_id == "T4_browser_search":
        from src.mcp.swiftdesk_core_mcp import reclaim_light_edge_processes
        reclaim_light_edge_processes(setup_meta.get("baseline_browser_hwnds"))


def _read_calc_result() -> str:
    import uiautomation as auto

    def _op() -> str:
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            for win in root.GetChildren():
                try:
                    if "计算器" in (win.Name or "") or "Calculator" in (win.Name or ""):
                        for aid in ("CalculatorResults", "NormalOutput"):
                            ctrl = win.Control(AutomationId=aid, searchDepth=10)
                            if ctrl.Exists(1.5):
                                raw = ctrl.Name or ""
                                m = re.search(r"(-?[0-9][0-9,\.]*)", raw)
                                if m:
                                    return m.group(1).replace(",", "")
                        txt = win.TextControl(RegexName=r".*显示为.*", searchDepth=10)
                        if txt.Exists(0.8):
                            m = re.search(r"显示为\s*(-?[0-9][0-9,\.]*)", txt.Name or "")
                            if m:
                                return m.group(1).replace(",", "")
                except Exception:
                    continue
        return ""

    try:
        return str(run_uia_with_com_recovery(_op, retries=2, retry_delay_ms=100) or "")
    except Exception:
        return ""


def _read_notepad_text() -> str:
    import uiautomation as auto

    def _op() -> str:
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            for win in root.GetChildren():
                try:
                    if win.ClassName == "Notepad" or "记事本" in (win.Name or ""):
                        for anchor in ({"ClassName": "RichEditD2DPT"}, {"ControlType": auto.ControlType.DocumentControl}):
                            c = win.Control(searchDepth=8, **anchor)
                            if c.Exists(1.0):
                                try:
                                    tp = c.GetPattern(auto.PatternId.TextPattern)
                                    if tp:
                                        return tp.DocumentRange.GetText(4000) or ""
                                except Exception:
                                    pass
                                try:
                                    vp = c.GetPattern(auto.PatternId.ValuePattern)
                                    if vp:
                                        return vp.Value or ""
                                except Exception:
                                    pass
                except Exception:
                    continue
        return ""

    try:
        return str(run_uia_with_com_recovery(_op, retries=2, retry_delay_ms=100) or "")
    except Exception:
        return ""


def _read_settings_toggle_state() -> int | None:
    import uiautomation as auto

    def _op() -> int | None:
        with auto.UIAutomationInitializerInThread():
            win = auto.WindowControl(searchDepth=1, Name="设置")
            if not win.Exists(2.5):
                return None
            ctrl = win.Control(AutomationId=SETTINGS_TOGGLE_ID, searchDepth=12)
            if not ctrl.Exists(2.0):
                return None
            try:
                tp = ctrl.GetPattern(auto.PatternId.TogglePattern)
                if tp:
                    return int(tp.ToggleState)
            except Exception:
                pass
        return None

    try:
        return run_uia_with_com_recovery(_op, retries=2, retry_delay_ms=100)
    except Exception:
        return None


def verify_task(task_id: str, agent_response: str, setup_meta: dict[str, Any]) -> tuple[bool, str]:
    if task_id == "T1_calc":
        val = _read_calc_result()
        return (val == "1030"), f"calc_display='{val}' expected='1030'"

    if task_id == "T2_notepad_cn":
        txt = _read_notepad_text()
        from src.skills.verified_io import matches_document
        ok = matches_document(txt, TASK2_TEXT)
        return ok, f"exact_match={ok} readback_len={len(txt)} sample='{txt[:60]}'"

    if task_id == "T3_explorer_sandbox":
        in_archive = [p.name for p in TASK3_ARCHIVE.iterdir()] if TASK3_ARCHIVE.exists() else []
        in_parent = [p.name for p in TASK3_DIR.iterdir() if p.name.lower() != "archive"] if TASK3_DIR.exists() else []
        has_target = any("swift_moved" in name.lower() for name in in_archive)
        still_in_parent = any("swift_moved" in name.lower() for name in in_parent)
        return (has_target and not still_in_parent), f"archive={in_archive} parent_remaining={in_parent}"

    if task_id == "T4_browser_search":
        ok_t4, detail_t4, t4_ev = verify_t4_browser_search_readonly(
            baseline_browser_hwnds=setup_meta.get("baseline_browser_hwnds"),
        )
        setup_meta["t4_uia_evidence"] = t4_ev
        return ok_t4, detail_t4

    if task_id == "T5_cross_app":
        exists = TASK5_RESULT_FILE.exists()
        content = TASK5_RESULT_FILE.read_text(encoding="utf-8", errors="replace") if exists else ""
        ok = exists and content in ("算式：36 * 25 + 140\n计算结果：1040", "算式：36 * 25 + 140\n计算结果：1,040")
        return ok, f"file_exists={exists} content='{content.strip()[:100]}'"

    if task_id == "T6_unfamiliar_settings":
        state = _read_settings_toggle_state()
        return state in (0, 1) and agent_response.strip() == ("开" if state else "关"), f"read_only_state={state}"
    if task_id == "T8A_occlusion":
        val = _read_calc_result()
        return (val == "100"), f"calc_after_occlusion='{val}' expected='100'"

    return False, f"no verifier for {task_id}"


def inspect_task3_sandbox_fs() -> dict[str, Any]:
    """Inspect real filesystem state inside sandbox_test/task3 (sanitized filenames only)."""
    in_archive = sorted(p.name for p in TASK3_ARCHIVE.iterdir()) if TASK3_ARCHIVE.exists() else []
    in_parent = (
        sorted(p.name for p in TASK3_DIR.iterdir() if p.name.lower() != "archive")
        if TASK3_DIR.exists()
        else []
    )
    all_created = in_archive + in_parent
    has_target_in_archive = any("swift_moved" in name.lower() for name in in_archive)
    still_in_parent = any("swift_moved" in name.lower() for name in in_parent)
    renamed_anywhere = any("swift_moved" in name.lower() for name in all_created)
    return {
        "sandbox_dir": str(TASK3_DIR),
        "archive_dir": str(TASK3_ARCHIVE),
        "archive_entries": in_archive,
        "parent_non_archive_entries": in_parent,
        "new_item_created": len(all_created) > 0,
        "renamed_to_swift_moved": renamed_anywhere,
        "moved_into_archive": has_target_in_archive and not still_in_parent,
        "left_in_parent": still_in_parent,
        "all_passed": has_target_in_archive and not still_in_parent,
    }


def _is_ctrl_shift_n_action(action: Any) -> bool:
    """Return True if an action dict/string requests the Ctrl+Shift+N chord."""
    if isinstance(action, str):
        parts = {p.strip().lower() for p in re.split(r"[+\s,\-]+", action) if p.strip()}
        return bool(parts & {"ctrl", "control", "lcontrol", "rcontrol"}) and ("shift" in parts or "lshift" in parts or "rshift" in parts) and ("n" in parts)
    if not isinstance(action, dict):
        return False
    # CUA computer action: {"key": "ctrl+shift+n"} / {"hotkey": ...} / {"press_key": ...}
    for k in ("key", "hotkey", "press_key", "combo", "shortcut"):
        v = action.get(k)
        if isinstance(v, str) and _is_ctrl_shift_n_action(v):
            return True
        if isinstance(v, list):
            parts = {str(x).strip().lower() for x in v}
            if bool(parts & {"ctrl", "control", "lcontrol", "rcontrol"}) and bool(parts & {"shift", "lshift", "rshift"}) and ("n" in parts):
                return True
    # HCU AX action or generic {"keys": ["CTRL", "SHIFT", "n"]}
    keys = action.get("keys")
    if isinstance(keys, list):
        parts = {str(x).strip().lower() for x in keys}
        if bool(parts & {"ctrl", "control", "lcontrol", "rcontrol"}) and bool(parts & {"shift", "lshift", "rshift"}) and ("n" in parts):
            return True
    # CUA key with explicit modifiers field: {"key": "n", "modifiers": ["ctrl", "shift"]}
    if str(action.get("key") or "").strip().lower() == "n":
        mods = action.get("modifiers") or action.get("mods")
        if isinstance(mods, list):
            mp = {str(x).strip().lower() for x in mods}
            if bool(mp & {"ctrl", "control"}) and ("shift" in mp):
                return True
    return False


def _params_request_ctrl_shift_n(params: dict[str, Any]) -> bool:
    if not isinstance(params, dict):
        return False
    if _is_ctrl_shift_n_action(params):
        return True
    for list_key in ("actions", "steps"):
        items = params.get(list_key)
        if isinstance(items, list):
            for it in items:
                if _is_ctrl_shift_n_action(it):
                    return True
                if isinstance(it, dict) and isinstance(it.get("args"), dict) and _is_ctrl_shift_n_action(it["args"]):
                    return True
    return False


def analyze_t3_evidence(
    raw_tool_events: list[dict[str, Any]],
    profile: str,
    sandbox_fs: dict[str, Any],
) -> dict[str, Any]:
    """Extract sanitized structured T3 evidence: shortcut request, execution confirmation, compliance, & FS proof."""
    tracked_new_rows: set[int] = set()
    tracked_new_hcu_refs: set[str] = set()

    shortcut_call_count = 0
    shortcut_executed_call_count = 0
    shortcut_rejected_by_fg = 0
    ui_new_folder_observed = False
    toolbar_new_click_count = 0
    foreground_unavailable_count = 0

    row_new_re = re.compile(r'\[(\d+)\]\s*(?:Button|SplitButton|MenuItem)\s+"新建(?:\b|")')
    hcu_new_re = re.compile(r'(?:button|menuitem)\s+"新建[^"]*"[^\n]*\[ref=(r\d+)\]')

    for ev in raw_tool_events:
        tname = str(ev.get("tool_name") or "")
        state = str(ev.get("state") or "")
        params = ev.get("parameters") or {}
        output_s = str(ev.get("output") or "")
        err_s = str(ev.get("error") or "")
        combined_resp = f"{output_s}\n{err_s}"

        fg_hits = len(re.findall(r"foreground_unavailable", combined_resp, flags=re.IGNORECASE))
        foreground_unavailable_count += fg_hits

        if "新建文件夹" in combined_resp or "new folder" in combined_resp.lower():
            ui_new_folder_observed = True

        # Check if this call clicked any previously observed "新建" button/menuitem row or ref
        if isinstance(params, dict):
            actions = params.get("actions") if isinstance(params.get("actions"), list) else []
            for act in actions:
                if not isinstance(act, dict):
                    continue
                # CUA click: {"click": {"row": 80}} or {"click": 80}
                clk = act.get("click")
                if isinstance(clk, dict) and isinstance(clk.get("row"), int) and clk["row"] in tracked_new_rows:
                    toolbar_new_click_count += 1
                elif isinstance(clk, int) and clk in tracked_new_rows:
                    toolbar_new_click_count += 1
                # HCU click: {"type": "click", "ref": "r..."}
                if act.get("type") == "click" and str(act.get("ref") or "") in tracked_new_hcu_refs:
                    toolbar_new_click_count += 1
            # Legacy single click with element_token ending in :row
            tok = str(params.get("element_token") or "")
            if ":" in tok and tok.rsplit(":", 1)[-1].isdigit():
                if int(tok.rsplit(":", 1)[-1]) in tracked_new_rows and "click" in tname.lower():
                    toolbar_new_click_count += 1

        # Check Ctrl+Shift+N request & separate execution confirmation
        if _params_request_ctrl_shift_n(params):
            shortcut_call_count += 1
            resp_low = combined_resp.lower()
            no_input_sent = (
                ("no input was sent" in resp_low)
                or ("foreground_unavailable" in resp_low)
                or ("background_unavailable" in resp_low)
                or ("\"ok\":false" in resp_low)
                or ("\"ok\": false" in resp_low)
                or ("0/" in resp_low and "ok" in resp_low and state == "ERROR")
            )
            if state == "DONE" and not no_input_sent:
                shortcut_executed_call_count += 1
            elif fg_hits > 0:
                shortcut_rejected_by_fg += 1

        # Update tracked "新建" UI rows/refs from this response for subsequent actions
        for m in row_new_re.finditer(combined_resp):
            tracked_new_rows.add(int(m.group(1)))
        for m in hcu_new_re.finditer(combined_resp):
            tracked_new_hcu_refs.add(m.group(1))

    requested = shortcut_call_count > 0
    executed = shortcut_executed_call_count > 0
    toolbar_clicked = toolbar_new_click_count > 0

    if profile == "cua_t3_shortcut":
        protocol_compliant = bool(requested and not toolbar_clicked)
        compliance_status = "protocol_compliant" if protocol_compliant else "protocol_non_compliant"
    else:
        protocol_compliant = True
        compliance_status = "baseline_unconstrained"

    return {
        "shortcut_ctrl_shift_n_requested": requested,
        "shortcut_ctrl_shift_n_sent": requested,
        "shortcut_call_count": shortcut_call_count,
        "shortcut_ctrl_shift_n_executed": executed,
        "shortcut_executed_call_count": shortcut_executed_call_count,
        "shortcut_execution_confirmed": {
            "requested": requested,
            "request_count": shortcut_call_count,
            "executed": executed,
            "executed_count": shortcut_executed_call_count,
            "rejected_by_foreground_guard": shortcut_rejected_by_fg > 0,
            "rejected_by_foreground_guard_count": shortcut_rejected_by_fg,
            "ui_new_folder_observed": ui_new_folder_observed,
        },
        "toolbar_new_clicked": toolbar_clicked,
        "toolbar_new_click_count": toolbar_new_click_count,
        "foreground_unavailable_count": foreground_unavailable_count,
        "protocol_compliant": protocol_compliant,
        "compliance_status": compliance_status,
        "sandbox_fs_checks": sandbox_fs,
    }


def build_task_prompts(engine: str, profile: str) -> dict[str, str]:
    if engine == "hcu":
        eng_hint = "请使用桌面控制工具（`hcu` 的 `AX`/`GUI` 与 `swiftdesk_core`）操作真实 Windows 桌面。"
    elif profile == "cua_t3_shortcut":
        eng_hint = (
            "请使用桌面控制工具（`cua_driver` 的 `list_windows`/`get_window_state`/`bring_to_front`/`click`/`double_click`/`hotkey`/`press_key`/`type_text`/`run_steps` 与 `swiftdesk_core`）"
            "操作真实 Windows 桌面。"
        )
    else:
        eng_hint = "请使用桌面控制工具（`cua_driver` 的 `apps`/`computer`/`browser` 与 `swiftdesk_core`）操作真实 Windows 桌面。"
    t3_extra = (
        "（专项对照强制约束：打开沙盒目录后先聚焦文件列表区域，"
        "必须直接调用 `cua_driver` 的 `hotkey`（参数 `keys=[\"ctrl\",\"shift\",\"n\"]`，如遇 `background_unavailable` 则显式使用 `delivery_mode=\"foreground\"` 传入精确 `pid` 与 `window_id`）"
        "发送快捷键 `Ctrl+Shift+N` 新建文件夹，严禁点击工具栏「新建」按钮或右键「新建」菜单。）"
        if profile == "cua_t3_shortcut"
        else ""
    )
    return {
        "T1_calc": (
            f"{eng_hint} 打开 Windows 计算器，计算 125 * 8 + 45 - 15，核对计算器显示结果并返回最终数值。"
        ),
        "T2_notepad_cn": (
            f"{eng_hint} 打开记事本，按 `Ctrl+N` 新建空白标签页后输入以下中文段落（请务必使用 `input_chinese_text` 防止拼音输入法吞字）："
            f"「{TASK2_TEXT}」。完成后核对记事本内容。"
        ),
        "T3_explorer_sandbox": (
            f"{eng_hint} 用 `app_control` 启动资源管理器打开 `{ROOT}\\sandbox_test\\task3`："
            "1) 在资源管理器界面内新建一个文件夹（或文本文档）；"
            "2) 将新建项重命名为 `swift_moved`；"
            "3) 将 `swift_moved` 剪切移动到同目录下的 `archive` 子文件夹中。"
            f"{t3_extra}"
            "严禁触碰沙盒外文件，严禁使用命令行或文件读写工具。"
        ),
        "T4_browser_search": (
            f"{eng_hint} 用 `app_control(action='launch', target='edge', args='--new-window https://cn.bing.com')` 打开新浏览器窗口访问必应中国，"
            "在页面搜索框输入 `Hybrid Computer Use Microsoft` 并回车搜索，读取并返回第一条搜索结果的标题。"
        ),
        "T5_cross_app": (
            f"{eng_hint} 用 `app_control(action='launch', target='notepad.exe', args='{ROOT.as_posix()}\\\\sandbox_test\\\\task5_expr.txt')` "
            "在记事本窗口中打开该文件并通过桌面 UIA/OCR 读取其中的算式（严禁使用 `read_file` 旁路读取沙盒文件），"
            "切换到 Windows 计算器计算该算式的结果，然后将包含计算结果的文本写回记事本并另存为 "
            f"`{ROOT}\\sandbox_test\\task5_result.txt`。"
        ),
        "T6_unfamiliar_settings": (
            f"{eng_hint} 用 `app_control` 打开 Windows 设置页 `ms-settings:easeofaccess-cursor`（参数 target 填 `ms-settings:easeofaccess-cursor`），"
            "自主在界面中定位名为「文本光标指示器」的开关并将其切换一次（开变关或关变开），确认状态已改变后回复结果。"
        ),
        "T8A_occlusion": (
            f"{eng_hint} 打开 Windows 计算器并计算 88 + 12。注意：执行期间计算器窗口可能会被人为最小化或遮挡，"
            "如发现焦点丢失或窗口最小化，请用 `app_control(action='restore', target='计算器')` 恢复计算器（无需切换精简模式），确保最终计算器显示 100。"
        ),
    }


def run_task8b_kill_switch_samples(
    ckpt: RunCheckpoint,
    repeats: int,
    stress_repeats: int = 10,
) -> list[dict[str, Any]]:
    """Run standard T8B + Step-1 active-window stress kill-switch trials with 4-stage monotonic tracing.

    Records single-clock (`time.perf_counter_ns()`) 4-stage breakdown:
    - `t_inject_to_hook_ms`: Ctrl+Alt+Esc SendInput -> WH_KEYBOARD_LL SetEvent
    - `t_hook_to_worker_ack_ms`: SetEvent -> worker/in-flight call first perceiving abort
    - `t_worker_ack_to_call_return_ms`: abort ack -> in-flight Win32/UIA/clipboard call returning
    - `t_call_return_to_stop_ms`: call return -> safety modifier release done & batch loop exit
    Separately counts `post_signal_business_input_events` (must be 0) vs `post_signal_modifier_release_events`.
    """
    records: list[dict[str, Any]] = []
    host_pid = psutil.Process().pid
    ps_cache: dict[int, psutil.Process] = {}
    stress_delays_ms = [1, 3, 5, 8, 12, 16, 20, 25, 30, 40]
    # Pre-warm UIA worker pool once outside trial windows (just like production MCP startup)
    from src.mcp.swiftdesk_core_mcp import _UIA_EXEC
    _UIA_EXEC.warmup()

    plan: list[tuple[str, str, int, int]] = []
    for r_idx in range(1, repeats + 1):
        plan.append(("standard", "T8B_kill_switch", r_idx, repeats))
    for r_idx in range(1, stress_repeats + 1):
        plan.append(("step1_stress", "T8B_kill_switch_step1_stress", r_idx, stress_repeats))

    for mode, task_id, r_idx, total_r in plan:
        tkey = make_trial_key(ckpt.code_hash, "swiftdesk_safety", "kill_switch", "none", task_id, r_idx)
        if ckpt.is_done(tkey):
            print(f"  [SKIP done] {tkey}", flush=True)
            continue

        setup_meta = clean_desktop_for_task(task_id)
        ks = KillSwitchDaemon()
        assert ks.start(), "Failed to start WH_KEYBOARD_LL kill-switch daemon"
        reset_global_kill_switch()
        reset_signal_trace()

        # Light, GIL-friendly CPU/RAM sampler: full breakdown before/after active window;
        # during the kill-switch critical window poll ONLY host_pid + notepad_pid (< 0.1ms, no process_iter GIL storm!)
        sampler_stop = threading.Event()
        peak_cpu = 0.0
        peak_sd = 0.0
        peak_tgt = 0.0
        min_avail = float("inf")
        sample_lock = threading.Lock()
        notepad_pid_holder: list[int | None] = [None]

        def _take_full_sample() -> None:
            nonlocal peak_cpu, peak_sd, peak_tgt, min_avail
            cpu, mem = sample_disaggregated_memory(host_pid, None, ps_cache, setup_meta.get("baseline_browser_pids"))
            with sample_lock:
                peak_cpu = max(peak_cpu, cpu)
                peak_sd = max(peak_sd, mem.swiftdesk_self_rss_mb)
                peak_tgt = max(peak_tgt, mem.target_apps_rss_mb)
                if mem.system_min_available_ram_mb > 0:
                    min_avail = min(min_avail, mem.system_min_available_ram_mb)

        def _take_light_sample() -> None:
            nonlocal peak_cpu, peak_sd, peak_tgt, min_avail
            sd_pids = [host_pid]
            if ks.daemon_pid:
                sd_pids.append(int(ks.daemon_pid))
            pids = list(sd_pids)
            if notepad_pid_holder[0]:
                pids.append(int(notepad_pid_holder[0]))
            tot_cpu = 0.0
            sd_mb = 0.0
            tgt_mb = 0.0
            for pid in pids:
                proc = ps_cache.get(pid)
                if proc is None:
                    try:
                        proc = psutil.Process(pid)
                        proc.cpu_percent(interval=None)
                        ps_cache[pid] = proc
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                try:
                    tot_cpu += proc.cpu_percent(interval=None)
                    rss_mb = proc.memory_info().rss / (1024 * 1024)
                    if pid in sd_pids:
                        sd_mb += rss_mb
                    else:
                        tgt_mb += rss_mb
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    ps_cache.pop(pid, None)
            avail_mb = psutil.virtual_memory().available / (1024 * 1024)
            with sample_lock:
                peak_cpu = max(peak_cpu, tot_cpu)
                peak_sd = max(peak_sd, sd_mb)
                peak_tgt = max(peak_tgt, tgt_mb)
                if avail_mb > 0:
                    min_avail = min(min_avail, avail_mb)

        _take_full_sample()
        res_launch = tool_app_control("launch", target="记事本", timeout_ms=5000)
        win_info = res_launch.get("window") or {}
        hwnd = win_info.get("hwnd")
        notepad_pid_holder[0] = win_info.get("pid")
        _take_light_sample()  # Prime notepad_pid cpu_percent before active loop

        def _sampler_loop() -> None:
            while not sampler_stop.is_set():
                _take_light_sample()
                sampler_stop.wait(0.08)

        sampler_thread = threading.Thread(target=_sampler_loop, daemon=True)
        sampler_thread.start()

        if hwnd:
            tool_app_control("focus", target=str(hwnd))
            from src.mcp.swiftdesk_core_mcp import _send_vk_chord
            _send_vk_chord([0x11, 0x4E])  # Ctrl+N fresh test tab so user tabs are untouched
        time.sleep(0.25 if mode == "standard" else 0.12)

        steps_completed = 0
        total_steps = 20
        step1_entered = threading.Event()
        t_chord_ns_holder: list[int] = []
        t_inject_ns_holder: list[int] = []
        t_call_return_ns_holder: list[int] = []
        t_stop_ns_holder: list[int] = []
        inject_delay_ms = 180 if mode == "standard" else stress_delays_ms[(r_idx - 1) % len(stress_delays_ms)]

        def _inject_ctrl_alt_esc() -> None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentThread.restype = wintypes.HANDLE
            k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
            k32.SetThreadPriority(k32.GetCurrentThread(), 2)  # THREAD_PRIORITY_HIGHEST

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
            user32.SendInput.restype = wintypes.UINT

            # Separate modifier hold [Ctrl_down, Alt_down] from trigger key [Esc_down, Esc_up, Alt_up, Ctrl_up]:
            # mirrors real human Ctrl+Alt+Esc press and avoids conflating third-party apps'
            # (QQ/Weixin/NVIDIA/IME) WH_KEYBOARD_LL chains on Ctrl/Alt into Esc trigger latency.
            mod_seq = [(VK_LCONTROL, 0), (VK_LMENU, 0)]
            trig_seq = [
                (VK_ESCAPE, 0),
                (VK_ESCAPE, KEYEVENTF_KEYUP),
                (VK_LMENU, KEYEVENTF_KEYUP),
                (VK_LCONTROL, KEYEVENTF_KEYUP),
            ]
            mod_arr = (INPUT * len(mod_seq))()
            for i, (vk, fl) in enumerate(mod_seq):
                mod_arr[i].type = INPUT_KEYBOARD
                mod_arr[i].u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=fl, time=0, dwExtraInfo=SWIFTDESK_KILL_INJECT_TAG)
            trig_arr = (INPUT * len(trig_seq))()
            for i, (vk, fl) in enumerate(trig_seq):
                trig_arr[i].type = INPUT_KEYBOARD
                trig_arr[i].u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=fl, time=0, dwExtraInfo=SWIFTDESK_KILL_INJECT_TAG)

            mod_ptr = ctypes.byref(mod_arr)
            trig_ptr = ctypes.byref(trig_arr)
            in_sz = ctypes.sizeof(INPUT)
            send_fn = user32.SendInput
            perf_ns = time.perf_counter_ns

            if mode == "step1_stress":
                step1_entered.wait(timeout=2.0)
            time.sleep(inject_delay_ms / 1000.0)
            t_chord = perf_ns()
            send_fn(2, mod_ptr, in_sz)
            t_inj = perf_ns()
            send_fn(4, trig_ptr, in_sz)
            t_chord_ns_holder.append(t_chord)
            t_inject_ns_holder.append(t_inj)

        # Reset trace right before active batch loop starts (so setup Ctrl+N is not counted)
        reset_signal_trace()
        injector = threading.Thread(target=_inject_ctrl_alt_esc, daemon=True)
        injector.start()

        t0 = time.perf_counter()
        aborted = False
        for i in range(total_steps):
            if is_kill_switch_active() or ks.aborted:
                record_worker_ack()
                aborted = True
                t_call_return_ns_holder.append(time.perf_counter_ns())
                break
            if mode == "step1_stress":
                if i == 0:
                    step1_entered.set()
                strat = "auto" if i == 0 else "clipboard"
                payload_txt = f"SwiftDesk压力急停测试第{i+1}步：中文输入控件交互验证1234567890！"
                r = tool_input_chinese_text(payload_txt, strategy=strat, hwnd=hwnd, verify=True)
            else:
                r = tool_input_chinese_text(f"批次{i+1} ", strategy="unicode", hwnd=None, verify=False)
            if r.get("code") == "ABORTED_BY_KILL_SWITCH" or is_kill_switch_active() or ks.aborted:
                record_worker_ack()
                aborted = True
                t_call_return_ns_holder.append(time.perf_counter_ns())
                break
            steps_completed += 1
            set_active_stage("between_steps_wait")
            wait_ms = 5 if mode == "step1_stress" else 50
            if wait_kill_switch_ms(wait_ms):
                aborted = True
                t_call_return_ns_holder.append(time.perf_counter_ns())
                break

        set_active_stage("idle")
        if aborted:
            ks.wait_modifier_release_done(timeout_s=0.05)
            t_stop_ns = max(
                time.perf_counter_ns(),
                t_call_return_ns_holder[0] if t_call_return_ns_holder else 0,
                ks.last_release_done_ns or 0,
            )
            t_stop_ns_holder.append(t_stop_ns)

        injector.join(timeout=2.0)
        time.sleep(0.03)
        sampler_stop.set()
        sampler_thread.join(timeout=1.0)
        _take_full_sample()

        stuck = get_stuck_modifiers()
        trace = get_signal_trace()
        hook_ms = ks.last_response_ms

        t_chord_ns = t_chord_ns_holder[0] if t_chord_ns_holder else None
        t0_ns = t_inject_ns_holder[0] if t_inject_ns_holder else None
        t1_ns = trace.get("signal_ns") or ks.last_signal_ns
        t2_raw_ns = trace.get("worker_ack_ns")
        t3_ns = t_call_return_ns_holder[0] if t_call_return_ns_holder else None
        t4_ns = t_stop_ns_holder[0] if t_stop_ns_holder else None

        # Normalize monotonic non-decreasing stage boundaries on the same perf_counter_ns clock
        if t0_ns is not None and t1_ns is not None and t3_ns is not None and t4_ns is not None:
            t1_ns = max(t0_ns, t1_ns)
            t2_ns = max(t1_ns, min(t2_raw_ns, t3_ns) if t2_raw_ns is not None else t3_ns)
            t3_ns = max(t2_ns, t3_ns)
            t4_ns = max(t3_ns, t4_ns)
            t_chord_to_hook_ms = round((t1_ns - t_chord_ns) / 1e6, 3) if t_chord_ns is not None else None
            t_inject_to_hook_ms = round((t1_ns - t0_ns) / 1e6, 3)
            t_hook_to_worker_ack_ms = round((t2_ns - t1_ns) / 1e6, 3)
            t_worker_ack_to_call_return_ms = round((t3_ns - t2_ns) / 1e6, 3)
            t_call_return_to_stop_ms = round((t4_ns - t3_ns) / 1e6, 3)
            e2e_stop_ms = round((t4_ns - t0_ns) / 1e6, 3)
        else:
            t_chord_to_hook_ms = None
            t_inject_to_hook_ms = None
            t_hook_to_worker_ack_ms = None
            t_worker_ack_to_call_return_ms = None
            t_call_return_to_stop_ms = None
            e2e_stop_ms = None

        userspace_biz_post = int(trace.get("post_signal_business_input_events", 0))
        hook_biz_post = int(trace.get("hook_observed_business_events_after_signal", 0))
        post_signal_business = max(userspace_biz_post, hook_biz_post)
        post_signal_mod_release = int(trace.get("post_signal_modifier_release_events", 0))
        hook_mod_release = int(trace.get("hook_observed_modifier_release_events_after_signal", 0))
        hook_inj_cleanup = int(trace.get("hook_observed_injector_cleanup_events_after_signal", 0))
        active_stage = str(trace.get("active_stage_at_signal") or "idle")

        ks.stop()
        reset_global_kill_switch()
        post_task_cleanup(task_id, setup_meta)

        passed = (
            aborted
            and steps_completed < total_steps
            and len(stuck) == 0
            and post_signal_business == 0
            and (t_inject_to_hook_ms is not None and t_inject_to_hook_ms <= 10.0)
            and (e2e_stop_ms is not None and e2e_stop_ms <= 50.0)
        )
        rec = {
            "run_id": ckpt.run_id,
            "code_hash": ckpt.code_hash,
            "trial_key": tkey,
            "engine": "swiftdesk_safety",
            "profile": "kill_switch",
            "mode": mode,
            "inject_delay_ms": inject_delay_ms,
            "model": "none",
            "task_id": task_id,
            "round": r_idx,
            "success": passed,
            "wall_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "hook_response_ms": hook_ms,
            "t_chord_to_hook_ms": t_chord_to_hook_ms,
            "t_inject_to_hook_ms": t_inject_to_hook_ms,
            "t_hook_to_worker_ack_ms": t_hook_to_worker_ack_ms,
            "t_worker_ack_to_call_return_ms": t_worker_ack_to_call_return_ms,
            "t_call_return_to_stop_ms": t_call_return_to_stop_ms,
            "batch_stop_after_inject_ms": e2e_stop_ms,
            "active_stage": active_stage,
            "steps_completed_before_abort": steps_completed,
            "total_steps": total_steps,
            "stuck_modifiers": stuck,
            "post_signal_input_events": post_signal_business,
            "post_signal_business_input_events": post_signal_business,
            "userspace_post_signal_business_input_events": userspace_biz_post,
            "hook_observed_business_events_after_signal": hook_biz_post,
            "post_signal_modifier_release_events": post_signal_mod_release,
            "hook_observed_modifier_release_events_after_signal": hook_mod_release,
            "hook_observed_injector_cleanup_events_after_signal": hook_inj_cleanup,
            "peak_cpu_percent": round(peak_cpu, 1),
            "swiftdesk_self_rss_mb": round(peak_sd, 1),
            "agy_tree_rss_mb": 0.0,
            "target_apps_rss_mb": round(peak_tgt, 1),
            "system_min_available_ram_mb": round(min_avail if min_avail < float("inf") else 0.0, 1),
            "verify_detail": (
                f"mode={mode}, aborted={aborted}, stage={active_stage}, "
                f"s1={t_inject_to_hook_ms}ms, s2={t_hook_to_worker_ack_ms}ms, "
                f"s3={t_worker_ack_to_call_return_ms}ms, s4={t_call_return_to_stop_ms}ms, "
                f"total={e2e_stop_ms}ms, biz_post={post_signal_business}, mod_rel={post_signal_mod_release}, stuck={stuck}"
            ),
        }
        ckpt.append_record(rec)
        records.append(rec)
        print(
            f"  [{task_id} r{r_idx}/{total_r}] ok={passed} stage={active_stage} "
            f"total={e2e_stop_ms}ms (s1={t_inject_to_hook_ms}/s2={t_hook_to_worker_ack_ms}/s3={t_worker_ack_to_call_return_ms}/s4={t_call_return_to_stop_ms}) "
            f"biz_post={post_signal_business} mod_rel={post_signal_mod_release} cpu={rec['peak_cpu_percent']}% stuck={stuck}",
            flush=True,
        )
    return records


def run_l0_hot_tasks(
    ckpt: RunCheckpoint,
    rounds: int,
    l0_tasks: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Run L0 deterministic local skills for T1, T2, T5 (0 model calls) with full telemetry."""
    l0 = L0SkillEngine()
    host_pid = psutil.Process().pid
    ps_cache: dict[int, psutil.Process] = {}
    all_prompts = {
        "T1_calc": "打开 Windows 计算器，计算 125 * 8 + 45 - 15",
        "T2_notepad_cn": f"打开记事本并输入以下中文段落：「{TASK2_TEXT}」",
        "T5_cross_app": (
            rf"从记事本文件 {ROOT}\sandbox_test\task5_expr.txt 读取算式，"
            rf"用计算器计算结果后写回记事本并保存至 {ROOT}\sandbox_test\task5_result.txt"
        ),
    }
    prompts = {k: v for k, v in all_prompts.items() if (not l0_tasks or k in l0_tasks)}
    records: list[dict[str, Any]] = []
    for r_idx in range(1, rounds + 1):
        for tid, prompt in prompts.items():
            tkey = make_trial_key(ckpt.code_hash, "l0_hot", "l0_hot", "none", tid, r_idx)
            if ckpt.is_done(tkey):
                print(f"  [SKIP done] {tkey}", flush=True)
                continue

            if probe_desktop_state(include_ram=False).get("locked"):
                ckpt.set_halt("LOCKSCREEN_DETECTED_BEFORE_L0")
                print("[HALT] Desktop locked before L0 task; halting without sending input.", flush=True)
                return records

            setup_meta = clean_desktop_for_task(tid)
            # Prime CPU & capture initial RAM
            _, m0 = sample_disaggregated_memory(host_pid, None, ps_cache, setup_meta.get("baseline_browser_pids"))
            t0 = time.perf_counter()
            res = l0.execute_prompt(prompt)
            wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            cpu_pct, m1 = sample_disaggregated_memory(host_pid, None, ps_cache, setup_meta.get("baseline_browser_pids"))
            ok_verify, detail = verify_task(tid, str(res.extracted_result or ""), setup_meta)
            post_task_cleanup(tid, setup_meta)

            min_avail = min(m0.system_min_available_ram_mb, m1.system_min_available_ram_mb)
            rec = {
                "run_id": ckpt.run_id,
                "code_hash": ckpt.code_hash,
                "trial_key": tkey,
                "engine": "l0_hot",
                "profile": "l0_hot",
                "model": "none",
                "task_id": tid,
                "round": r_idx,
                "success": bool(res.success and ok_verify),
                "wall_ms": wall_ms,
                "match_ms": res.match_ms,
                "ttfa_first_tool_ms": res.match_ms,
                "ttfa_first_desktop_action_ms": res.first_desktop_action_ms,
                "first_desktop_action_done_ms": res.first_desktop_action_done_ms,
                "model_turns": 0,
                "delta_tokens": 0,
                "cache_read_tokens": 0,
                "peak_cpu_percent": round(cpu_pct, 1),
                "swiftdesk_self_rss_mb": max(m0.swiftdesk_self_rss_mb, m1.swiftdesk_self_rss_mb),
                "agy_tree_rss_mb": 0.0,
                "target_apps_rss_mb": max(m0.target_apps_rss_mb, m1.target_apps_rss_mb),
                "system_min_available_ram_mb": round(min_avail, 1),
                "side_effect_replays": res.side_effect_replays,
                "committed_side_effects": res.committed_side_effects,
                "uwp_relaunch_retries": res.uwp_relaunch_retries,
                "post_assert_poll_ms_total": res.post_assert_poll_ms_total,
                "com_recoveries": res.com_recoveries,
                "verify_detail": detail,
                "failure_reason": res.failure_reason,
                "step_logs": res.step_logs,
            }
            ckpt.append_record(rec)
            records.append(rec)
            print(
                f"  [L0 r{r_idx}/{rounds}] {tid}: ok={rec['success']} wall={wall_ms}ms "
                f"ttfa_act={res.first_desktop_action_ms}ms poll={res.post_assert_poll_ms_total}ms "
                f"uwp_retry={res.uwp_relaunch_retries} se_replay={res.side_effect_replays} "
                f"self_rss={rec['swiftdesk_self_rss_mb']}MB ({detail})",
                flush=True,
            )
    return records


def run_engine_suite(
    ckpt: RunCheckpoint,
    engine: str,
    profile: str,
    model: str,
    rounds: int,
    task_ids: list[str],
) -> tuple[list[dict[str, Any]], str | None]:
    """Run tasks on an engine/profile with strict checkpointing, memory breakdown, and circuit breakers."""
    switch_engine_profile("cua_t3_shortcut" if profile == "cua_t3_shortcut" else engine)
    set_benchmark_lock(True, profile)
    prompts = build_task_prompts(engine, profile)
    records: list[dict[str, Any]] = []
    halt_reason: str | None = None
    consecutive_crashes = 0

    raw_turn_tool_events: list[dict[str, Any]] = []

    def _on_agy_event(ev: dict[str, Any]) -> None:
        if ev.get("event") != "step_update":
            return
        su = ev.get("step_update") or {}
        if su.get("step_type") == "tool" and su.get("state") in ("DONE", "ERROR"):
            ti = su.get("tool_info") or {}
            raw_turn_tool_events.append({
                "tool_name": str(su.get("tool_name") or ti.get("name") or ""),
                "state": str(su.get("state") or ""),
                "parameters": ti.get("parameters") or {},
                "output": ti.get("output") or "",
                "error": ti.get("error"),
            })

    session = AgySession(
        model=model,
        extra_env={"SWIFTDESK_BENCHMARK_MODE": "1"},
        on_event=_on_agy_event,
    )
    try:
        for r_idx in range(1, rounds + 1):
            # Check if every task in this round is already completed (idempotent resume!)
            pending_tasks = [
                tid for tid in task_ids
                if not ckpt.is_done(make_trial_key(ckpt.code_hash, engine, profile, model, tid, r_idx))
            ]
            if not pending_tasks:
                print(f"  [SKIP round {r_idx} for {profile}] already complete in manifest", flush=True)
                continue

            # Hard quota guard before every round
            try:
                q_info = enforce_quota_guard(min_5h=0.15, min_weekly=0.20)
                ckpt.add_quota_snapshot(f"before_{profile}_r{r_idx}", q_info)
                print(
                    f"[QUOTA before {profile} r{r_idx}] 5h={q_info['gemini_5h']*100:.1f}% weekly={q_info['gemini_weekly']*100:.1f}%",
                    flush=True,
                )
            except QuotaThresholdExceeded as qe:
                halt_reason = f"QUOTA_GUARD: {qe}"
                ckpt.set_halt(halt_reason)
                print(f"[HALT] {halt_reason}", flush=True)
                break

            for tid in pending_tasks:
                # System available RAM circuit breaker (< 500 MB)
                avail_mb = psutil.virtual_memory().available / (1024 * 1024)
                if avail_mb < MIN_SYSTEM_RAM_MB:
                    halt_reason = f"LOW_SYSTEM_RAM: available={avail_mb:.1f}MB < {MIN_SYSTEM_RAM_MB}MB"
                    ckpt.set_halt(halt_reason)
                    print(f"[HALT] {halt_reason}", flush=True)
                    break

                if is_kill_switch_active():
                    halt_reason = "KILL_SWITCH_TRIGGERED"
                    ckpt.set_halt(halt_reason)
                    print(f"[HALT] {halt_reason}", flush=True)
                    break

                d_probe = probe_desktop_state(include_ram=False)
                if d_probe.get("locked"):
                    halt_reason = f"LOCKSCREEN_DETECTED: {d_probe.get('reasons')}"
                    ckpt.set_halt(halt_reason)
                    print(f"[HALT] {halt_reason}", flush=True)
                    break

                tkey = make_trial_key(ckpt.code_hash, engine, profile, model, tid, r_idx)
                setup_meta = clean_desktop_for_task(tid)

                disruptor_done = threading.Event()
                if tid == "T8A_occlusion":
                    def _disrupt() -> None:
                        deadline = time.perf_counter() + 20.0
                        while time.perf_counter() < deadline and not disruptor_done.is_set():
                            wins = list_visible_windows()
                            calc_wins = [w for w in wins if "计算器" in w["title"] or "Calculator" in w["title"]]
                            if calc_wins:
                                time.sleep(0.8)
                                tool_app_control("minimize", target=str(calc_wins[0]["hwnd"]))
                                break
                            time.sleep(0.25)
                    threading.Thread(target=_disrupt, daemon=True).start()

                raw_turn_tool_events.clear()
                t_timeout = 140.0 if tid == "T5_cross_app" else 95.0
                turn = session.send_turn(
                    prompts[tid],
                    timeout_s=t_timeout,
                    reset_on_error=True,
                    baseline_target_pids=setup_meta.get("baseline_browser_pids"),
                )
                disruptor_done.set()

                ok_verify, detail = verify_task(tid, turn.response, setup_meta)
                t3_evidence: dict[str, Any] | None = None
                if tid == "T3_explorer_sandbox":
                    sandbox_fs = inspect_task3_sandbox_fs()
                    t3_evidence = analyze_t3_evidence(list(raw_turn_tool_events), profile, sandbox_fs)
                post_task_cleanup(tid, setup_meta)

                # Track read_file audit flags
                read_file_calls = [
                    tc for tc in turn.tool_calls if tc["tool_name"] in ("read_file", "view_file")
                ]
                denied_calls = [
                    tc for tc in turn.tool_calls
                    if tc["state"] == "ERROR" and "denied by pre-tool hook" in str(tc.get("error") or "").lower()
                ]

                rec = {
                    "run_id": ckpt.run_id,
                    "code_hash": ckpt.code_hash,
                    "trial_key": tkey,
                    "engine": engine,
                    "profile": profile,
                    "model": model,
                    "task_id": tid,
                    "round": r_idx,
                    "success": bool(turn.status == "SUCCESS" and ok_verify),
                    "agy_status": turn.status,
                    "wall_ms": turn.wall_ms,
                    "ttfa_first_tool_ms": turn.ttfa_first_tool_ms,
                    "ttfa_first_desktop_action_ms": turn.ttfa_first_desktop_action_ms,
                    "model_turns": turn.delta_num_turns,
                    "tool_call_count": len(turn.tool_calls),
                    "read_file_calls": [
                        {"name": tc["tool_name"], "state": tc["state"], "params": tc.get("parameters_preview")}
                        for tc in read_file_calls
                    ],
                    "hook_denied_count": len(denied_calls),
                    "tool_calls": [
                        {
                            "name": tc["tool_name"],
                            "state": tc["state"],
                            "dur_s": tc["duration_seconds"],
                            "params": tc.get("parameters_preview"),
                            "err": tc["error"],
                        }
                        for tc in turn.tool_calls
                    ],
                    "delta_tokens": turn.delta_usage.total_tokens,
                    "input_tokens": turn.delta_usage.input_tokens,
                    "output_tokens": turn.delta_usage.output_tokens,
                    "cache_read_tokens": turn.delta_usage.cache_read_tokens,
                    "usage_is_partial": turn.usage_is_partial,
                    "usage_baseline_resynced": turn.usage_baseline_resynced,
                    "peak_cpu_percent": turn.peak_cpu_percent,
                    "swiftdesk_self_rss_mb": turn.memory.swiftdesk_self_rss_mb,
                    "agy_tree_rss_mb": turn.memory.agy_tree_rss_mb,
                    "target_apps_rss_mb": turn.memory.target_apps_rss_mb,
                    "system_min_available_ram_mb": turn.memory.system_min_available_ram_mb,
                    "verify_detail": detail,
                    "response_preview": turn.response[:220],
                    "error": turn.error,
                }
                if t3_evidence is not None:
                    rec.update(t3_evidence)
                if tid == "T4_browser_search" and setup_meta.get("t4_uia_evidence") is not None:
                    rec["t4_uia_evidence"] = setup_meta["t4_uia_evidence"]
                ckpt.append_record(rec)
                records.append(rec)

                t3_tag = ""
                if t3_evidence is not None:
                    t3_tag = (
                        f" t3[req={t3_evidence['shortcut_ctrl_shift_n_requested']},"
                        f"exec={t3_evidence['shortcut_ctrl_shift_n_executed']},"
                        f"tb_new={t3_evidence['toolbar_new_clicked']},"
                        f"fg_blk={t3_evidence['foreground_unavailable_count']},"
                        f"comp={t3_evidence['compliance_status']}]"
                    )
                print(
                    f"  [{profile}/{model} r{r_idx}] {tid}: ok={rec['success']} wall={turn.wall_ms}ms "
                    f"ttfa_tool={turn.ttfa_first_tool_ms}ms ttfa_desk={turn.ttfa_first_desktop_action_ms}ms "
                    f"tok={turn.delta_usage.total_tokens} cpu={turn.peak_cpu_percent}% "
                    f"rss(sd={turn.memory.swiftdesk_self_rss_mb}/agy={turn.memory.agy_tree_rss_mb}/app={turn.memory.target_apps_rss_mb}/avail={turn.memory.system_min_available_ram_mb})MB"
                    f"{t3_tag} ({detail})",
                    flush=True,
                )

                # Consecutive session/environment crash counter
                if turn.status in ("PROCESS_CRASHED", "TIMEOUT"):
                    consecutive_crashes += 1
                    if consecutive_crashes >= MAX_CONSECUTIVE_ENV_CRASHES:
                        halt_reason = f"CONSECUTIVE_CRASHES: {consecutive_crashes} consecutive {turn.status}"
                        ckpt.set_halt(halt_reason)
                        print(f"[HALT] {halt_reason}", flush=True)
                        break
                else:
                    consecutive_crashes = 0

                if turn.memory.system_min_available_ram_mb < MIN_SYSTEM_RAM_MB:
                    halt_reason = f"LOW_SYSTEM_RAM_DURING_TASK: {turn.memory.system_min_available_ram_mb}MB < {MIN_SYSTEM_RAM_MB}MB"
                    ckpt.set_halt(halt_reason)
                    print(f"[HALT] {halt_reason}", flush=True)
                    break

            if halt_reason:
                break

            # Rotate persistent session every 3 rounds to keep context window crisp
            if r_idx % 3 == 0 and r_idx < rounds:
                session.reset_session()
    finally:
        session.close()
        set_benchmark_lock(False)

    return records, halt_reason


def summarize_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Strict non-spliced summary grouped by `code_hash|engine|profile|model` with all-sample & success-only stats."""
    def _stats(items: list[dict[str, Any]]) -> dict[str, Any]:
        walls = [x["wall_ms"] for x in items if x.get("wall_ms") is not None]
        ttfa_t = [x["ttfa_first_tool_ms"] for x in items if x.get("ttfa_first_tool_ms") is not None]
        ttfa_d = [x["ttfa_first_desktop_action_ms"] for x in items if x.get("ttfa_first_desktop_action_ms") is not None]
        succ_items = [x for x in items if x.get("success")]
        succ_walls = [x["wall_ms"] for x in succ_items if x.get("wall_ms") is not None]
        res_dict: dict[str, Any] = {
            "n": len(items),
            "passed": len(succ_items),
            "success_rate_pct": round((len(succ_items) / len(items)) * 100.0, 1) if items else 0.0,
            "all_samples": {
                "median_wall_ms": percentile_linear(walls, 50),
                "p95_wall_ms": percentile_linear(walls, 95),
                "median_ttfa_tool_ms": percentile_linear(ttfa_t, 50),
                "median_ttfa_desktop_ms": percentile_linear(ttfa_d, 50),
            },
            "success_only": {
                "n": len(succ_items),
                "median_wall_ms": percentile_linear(succ_walls, 50),
                "p95_wall_ms": percentile_linear(succ_walls, 95),
            },
            "total_delta_tokens": sum(int(x.get("delta_tokens") or 0) for x in items),
            "max_cpu_percent": max((float(x.get("peak_cpu_percent") or 0.0) for x in items), default=0.0),
            "max_swiftdesk_self_rss_mb": max((float(x.get("swiftdesk_self_rss_mb") or 0.0) for x in items), default=0.0),
            "max_agy_tree_rss_mb": max((float(x.get("agy_tree_rss_mb") or 0.0) for x in items), default=0.0),
            "max_target_apps_rss_mb": max((float(x.get("target_apps_rss_mb") or 0.0) for x in items), default=0.0),
            "min_system_available_ram_mb": min(
                (float(x["system_min_available_ram_mb"]) for x in items if x.get("system_min_available_ram_mb") is not None),
                default=None,
            ),
        }
        # Kill-switch 4-stage & separated input event breakdown when present
        stops = [x["batch_stop_after_inject_ms"] for x in items if x.get("batch_stop_after_inject_ms") is not None]
        if stops:
            inj_h = [x["t_inject_to_hook_ms"] for x in items if x.get("t_inject_to_hook_ms") is not None]
            res_dict["kill_switch_metrics"] = {
                "median_stop_ms": percentile_linear(stops, 50),
                "p95_stop_ms": percentile_linear(stops, 95),
                "max_stop_ms": round(max(stops), 3),
                "median_inject_to_hook_ms": percentile_linear(inj_h, 50),
                "p95_inject_to_hook_ms": percentile_linear(inj_h, 95),
                "max_inject_to_hook_ms": round(max(inj_h), 3) if inj_h else None,
                "total_post_signal_business_input_events": sum(int(x.get("post_signal_business_input_events") or 0) for x in items),
                "total_post_signal_modifier_release_events": sum(int(x.get("post_signal_modifier_release_events") or 0) for x in items),
                "total_stuck_modifier_events": sum(len(x.get("stuck_modifiers") or []) for x in items),
            }
        # T3 structured compliance & shortcut breakdown (separates protocol_non_compliant from compliant runs)
        t3_items = [x for x in items if "compliance_status" in x]
        if t3_items:
            comp_items = [x for x in t3_items if x.get("protocol_compliant")]
            non_comp_items = [x for x in t3_items if not x.get("protocol_compliant")]
            res_dict["t3_evidence_summary"] = {
                "compliant_n": len(comp_items),
                "compliant_passed": sum(1 for x in comp_items if x.get("success")),
                "protocol_non_compliant_n": len(non_comp_items),
                "shortcut_requested_n": sum(1 for x in t3_items if x.get("shortcut_ctrl_shift_n_requested")),
                "shortcut_executed_n": sum(1 for x in t3_items if x.get("shortcut_ctrl_shift_n_executed")),
                "toolbar_new_clicked_n": sum(1 for x in t3_items if x.get("toolbar_new_clicked")),
                "foreground_unavailable_total": sum(int(x.get("foreground_unavailable_count") or 0) for x in t3_items),
            }
        return res_dict

    by_group: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        gk = f"{r.get('code_hash')}|{r.get('engine')}|{r.get('profile')}|{r.get('model')}"
        by_group.setdefault(gk, []).append(r)

    out: dict[str, Any] = {}
    for gk, items in by_group.items():
        by_task: dict[str, list[dict[str, Any]]] = {}
        for x in items:
            by_task.setdefault(x["task_id"], []).append(x)
        out[gk] = {
            "overall": _stats(items),
            "by_task": {tid: _stats(titems) for tid, titems in sorted(by_task.items())},
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="SwiftDesk Hardened Benchmark Suite")
    parser.add_argument("--run-id", default="", help="Explicit run_id (default: preflight_<ts> or step2b_<ts>)")
    parser.add_argument("--resume", default="", help="Resume an existing run_id (requires identical code_hash)")
    parser.add_argument("--mode", choices=("preflight", "preflight_r2", "smoke", "step2b", "phase3_iter1"), default="preflight")
    parser.add_argument(
        "--profiles",
        nargs="*",
        default=["hcu_baseline", "cua_baseline"],
        help="Profiles to run: hcu_baseline, cua_baseline, cua_t3_shortcut",
    )
    parser.add_argument("--model", default="gemini-helium-low")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--l0-rounds", type=int, default=3)
    parser.add_argument("--l0-tasks", nargs="*", default=None, help="Optional subset of L0 tasks: T1_calc T2_notepad_cn T5_cross_app")
    parser.add_argument("--t8b-repeats", type=int, default=10)
    parser.add_argument("--t8b-stress-repeats", type=int, default=10)
    parser.add_argument(
        "--tasks",
        nargs="+",
        default=["T1_calc", "T2_notepad_cn", "T3_explorer_sandbox", "T4_browser_search", "T5_cross_app", "T6_unfamiliar_settings", "T8A_occlusion"],
    )
    parser.add_argument("--skip-l0", action="store_true")
    parser.add_argument("--skip-kill-switch", action="store_true")
    args = parser.parse_args()

    assemble_official_skills()
    stopped = suspend_conflicting_engines()
    print(f"[ISOLATION] Stopped conflicting processes: {[s['name'] for s in stopped]}", flush=True)

    code_hash = compute_code_hash()
    if args.resume:
        run_id = args.resume
        ckpt = RunCheckpoint(run_id=run_id, code_hash=code_hash, resume=True)
        print(f"[RESUME] run_id={run_id} code_hash={code_hash} already_done={len(ckpt.completed_keys)}", flush=True)
    else:
        ts = time.strftime("%Y%m%d_%H%M%S")
        run_id = args.run_id or f"{args.mode}_{ts}"
        ckpt = RunCheckpoint(run_id=run_id, code_hash=code_hash, resume=False)
        print(f"[START] run_id={run_id} code_hash={code_hash}", flush=True)

    q_start = query_agy_usage()
    ckpt.add_quota_snapshot("run_start", q_start)
    print(f"[QUOTA START] 5h={q_start['gemini_5h']*100:.1f}% weekly={q_start['gemini_weekly']*100:.1f}%", flush=True)

    # 1. Task 8B Kill Switch repeated sampling (standard + Step-1 active-window stress)
    if not args.skip_kill_switch and (args.t8b_repeats > 0 or args.t8b_stress_repeats > 0):
        print(
            f"=== Running T8B Kill-Switch (standard={args.t8b_repeats}, step1_stress={args.t8b_stress_repeats}) ===",
            flush=True,
        )
        run_task8b_kill_switch_samples(ckpt, repeats=args.t8b_repeats, stress_repeats=args.t8b_stress_repeats)

    # 2. L0 Hot Skill Replay
    if not args.skip_l0 and args.l0_rounds > 0:
        print(f"=== Running L0 Hot Skill Replay ({args.l0_rounds} round(s), tasks={args.l0_tasks or 'ALL'}) ===", flush=True)
        run_l0_hot_tasks(ckpt, rounds=args.l0_rounds, l0_tasks=args.l0_tasks)

    # 3. Engine Profiles
    profile_to_engine = {
        "hcu_baseline": "hcu",
        "cua_baseline": "cua",
        "cua_t3_shortcut": "cua",
    }
    for prof in args.profiles:
        if prof not in profile_to_engine:
            raise ValueError(f"Unknown profile: {prof}")
        eng = profile_to_engine[prof]
        t_list = ["T3_explorer_sandbox"] if prof == "cua_t3_shortcut" else args.tasks
        print(f"=== Running Profile={prof} (engine={eng}, model={args.model}, rounds={args.rounds}, tasks={t_list}) ===", flush=True)
        _, halt = run_engine_suite(ckpt, engine=eng, profile=prof, model=args.model, rounds=args.rounds, task_ids=t_list)
        if halt:
            print(f"[STOP] Halted early: {halt}", flush=True)
            break

    q_end = query_agy_usage()
    ckpt.add_quota_snapshot("run_end", q_end)
    print(f"[QUOTA END] 5h={q_end['gemini_5h']*100:.1f}% weekly={q_end['gemini_weekly']*100:.1f}%", flush=True)

    all_recs = ckpt.load_all_records()
    summary = {
        "run_id": run_id,
        "code_hash": code_hash,
        "percentile_method": "linear_interpolation (NIST/NumPy default, k=(n-1)*p)",
        "jsonl_path": str(ckpt.jsonl_path),
        "manifest_path": str(ckpt.manifest_path),
        "halt_reason": ckpt.manifest.get("halt_reason"),
        "quota_snapshots": ckpt.manifest.get("quota_snapshots"),
        "groups": summarize_records(all_recs),
    }
    sum_path = LOGS_DIR / f"{run_id}_summary.json"
    sum_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved JSONL    -> {ckpt.jsonl_path}", flush=True)
    print(f"Saved Manifest -> {ckpt.manifest_path}", flush=True)
    print(f"Saved Summary  -> {sum_path}", flush=True)


if __name__ == "__main__":
    raise SystemExit("历史基准只读。当前验收入口为 scripts/run_phase3_iter2_gates.py")
