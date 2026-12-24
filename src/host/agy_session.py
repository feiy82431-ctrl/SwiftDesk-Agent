"""Module A: Persistent Antigravity CLI (`agy`) stream-json session host.

Hardened telemetry & compliance:
- Always launches unmodified `agy.exe` with `--settings config/agy_session_settings.json` (`useG1Credits: false`).
- Dual-metric TTFA:
  - `ttfa_first_tool_ms`: elapsed ms until first tool step (any tool, incl. reading skill).
  - `ttfa_first_desktop_action_ms`: elapsed ms until first real desktop MCP tool step
    (`mcp_hcu_*`, `mcp_cua_driver_*`, `mcp_swiftdesk_core_*`, or `call_mcp_tool`).
- Zero cross-task Token/Turn drift:
  - Accumulates per-step `usage` strictly within the active turn (`step_usage`).
  - On `TIMEOUT` or `PROCESS_CRASHED`, reports partial `step_usage` (`usage_is_partial=True`)
    and resets the session cleanly so the next task starts from an uncontaminated baseline.
  - Even on session resume, cross-checks `delta_turns` and resyncs cumulative baselines.
- Disaggregated memory telemetry:
  - `swiftdesk_self_rss_mb` (host + swiftdesk_core_mcp + WinRT OCR + active engine binary)
  - `agy_tree_rss_mb` (`agy.exe` + language server children, excluding SwiftDesk & target apps)
  - `target_apps_rss_mb` (Calculator, Notepad, Settings, newly spawned test Explorer/Edge)
  - `system_min_available_ram_mb` (system-wide minimum available RAM during the turn)
- Cached `psutil.Process` handles for accurate non-zero CPU sampling.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import ctypes
from ctypes import wintypes
import gc
import hashlib
import tempfile
from functools import wraps
from src.safety.turn_fence import TurnFence, ENV_NAME
import math
from pathlib import Path
from src.safety.resources import available_mb, MIN_AVAILABLE_MB
import json
import queue
import subprocess
import threading
import time
from typing import Any, Callable
import psutil

from src.common.paths import (AGY_BIN, AGY_SETTINGS_FILE, ROOT_DIR, get_agy_env, CONFIG_DIR,
                              CACHE_DIR, VENV_PYTHON)
from src.safety.kill_switch import is_kill_switch_active, record_worker_ack, wait_for_core_stop_before_teardown

_k32_mem = ctypes.WinDLL("kernel32", use_last_error=True)
_psapi_mem = ctypes.WinDLL("psapi", use_last_error=True)
_k32_mem.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32_mem.OpenProcess.restype = wintypes.HANDLE
_k32_mem.CloseHandle.argtypes = [wintypes.HANDLE]
_k32_mem.CloseHandle.restype = wintypes.BOOL
_psapi_mem.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
_psapi_mem.EmptyWorkingSet.restype = wintypes.BOOL

_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_INFORMATION = 0x0400

SWIFTDESK_ENGINE_EXES = frozenset({
    "computer-use.exe",
    "computer-use-windows-provider.exe",
    "cua-driver.exe",
    "cua-driver-uia.exe",
})
TARGET_APP_EXES = frozenset({
    "calculatorapp.exe",
    "notepad.exe",
    "systemsettings.exe",
    "msedge.exe",
    "chrome.exe",
    "explorer.exe",
    "applicationframehost.exe",
})
DESKTOP_TOOL_PREFIXES = ("mcp_sd_hcu_", "mcp_sd_core_", "mcp_hcu_", "mcp_cua_driver_", "mcp_swiftdesk_core_")


class QuotaThresholdExceeded(RuntimeError):
    """Raised when Gemini 5h (<15%) or weekly (<20%) quota falls below safety threshold."""


@dataclass
class UsageDelta:
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0


@dataclass
class MemoryBreakdown:
    swiftdesk_self_rss_mb: float = 0.0
    agy_tree_rss_mb: float = 0.0
    target_apps_rss_mb: float = 0.0
    system_min_available_ram_mb: float = 0.0


@dataclass
class TurnResult:
    turn_index: int
    conversation_id: str
    status: str
    response: str
    error: str | None
    wall_ms: float
    ttfa_first_tool_ms: float | None
    ttfa_first_desktop_action_ms: float | None
    delta_num_turns: int
    delta_duration_s: float
    delta_usage: UsageDelta
    cumulative_usage: dict[str, int]
    usage_is_partial: bool = False
    usage_baseline_resynced: bool = False
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    peak_cpu_percent: float = 0.0
    memory: MemoryBreakdown = field(default_factory=MemoryBreakdown)
    recovered_from_crash: bool = False
    timing: dict[str, Any] = field(default_factory=dict)


class AgyLoginRequired(RuntimeError):
    """The official CLI requires an interactive sign-in in this isolated home."""


def query_agy_usage(timeout_s: float = 15.0) -> dict[str, Any]:
    """Query official `agy usage --json` and return normalized remaining fractions."""
    proc = subprocess.run(
        [str(AGY_BIN), "usage", "--json"],
        cwd=str(ROOT_DIR),
        env=get_agy_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        if "please sign in" in (proc.stderr + proc.stdout).lower():
            raise AgyLoginRequired("请在 D 盘独立配置完成官方 agy 登录。")
        raise RuntimeError(f"agy usage --json failed (rc={proc.returncode})")
    data = json.loads(proc.stdout.strip())
    buckets: dict[str, float | None] = {}
    reset_times: dict[str, str] = {}
    for grp in (data.get("command", {}).get("data", {}).get("groups") or []):
        for b in (grp.get("buckets") or []):
            bid = b.get("id")
            if bid:
                value = b.get("remaining_fraction")
                valid = (type(value) in (float, int) and 0 <= value <= 1 and math.isfinite(value))
                buckets[bid] = float(value) if valid and bid not in buckets else None
                if b.get("reset_time"):
                    reset_times[bid] = b["reset_time"]
    return {
        "gemini_5h": buckets.get("gemini-5h"),
        "gemini_weekly": buckets.get("gemini-weekly"),
        "3p_5h": buckets.get("3p-5h"),
        "3p_weekly": buckets.get("3p-weekly"),
        "reset_times": reset_times,
        "raw": data,
    }


def enforce_quota_guard(min_5h: float = 0.15, min_weekly: float = 0.20) -> dict[str, Any]:
    """Check official quota and raise QuotaThresholdExceeded if below safe floor."""
    info = query_agy_usage()
    g5 = info.get("gemini_5h")
    gw = info.get("gemini_weekly")
    if any(type(v) not in (float, int) or not 0 <= v <= 1 for v in (g5, gw)):
        raise QuotaThresholdExceeded("无法核实 5h 或周剩余额度，已停止调用")
    if g5 < max(0.15, min_5h):
        raise QuotaThresholdExceeded(f"Gemini 5h quota too low: {g5*100:.1f}% < {min_5h*100:.0f}%")
    if gw < max(0.20, min_weekly):
        raise QuotaThresholdExceeded(f"Gemini weekly quota too low: {gw*100:.1f}% < {min_weekly*100:.0f}%")
    return info


def trim_swiftdesk_working_sets(
    agy_pid: int | None = None,
    include_host: bool = True,
) -> dict[str, Any]:
    """Optional manual working-set trim. RSS delta is not proof of reclaimed private memory."""
    gc.collect()
    target_pids: set[int] = set()
    if include_host:
        target_pids.add(psutil.Process().pid)

    if agy_pid:
        try:
            parent = psutil.Process(agy_pid)
            if parent.ppid() != psutil.Process().pid or parent.name().casefold() != "agy.exe":
                raise ValueError("拒绝裁剪非当前宿主所有的进程")
            for ch in parent.children(recursive=True):
                try:
                    nm = ch.name().lower()
                    cmd_s = " ".join(ch.cmdline() or []).lower()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if nm in SWIFTDESK_ENGINE_EXES or any(n in cmd_s for n in ("swiftdesk_core_mcp.py", "hcu_guard.py")):
                    target_pids.add(ch.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    def _sum_rss(pids: set[int]) -> float:
        tot = 0
        for pid in pids:
            try:
                tot += psutil.Process(pid).memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return round(tot / (1024 * 1024), 1)

    before_mb = _sum_rss(target_pids)
    trimmed = 0
    for pid in target_pids:
        h = _k32_mem.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_QUERY_INFORMATION, False, wintypes.DWORD(pid))
        if h:
            try:
                if _psapi_mem.EmptyWorkingSet(h):
                    trimmed += 1
            finally:
                _k32_mem.CloseHandle(h)
    after_mb = _sum_rss(target_pids)
    return {
        "pids_considered": len(target_pids),
        "trimmed_count": trimmed,
        "rss_before_mb": before_mb,
        "rss_after_mb": after_mb,
        "rss_delta_mb": round(after_mb - before_mb, 1),
    }


def sample_disaggregated_memory(
    host_pid: int,
    agy_pid: int | None,
    psutil_cache: dict[int, psutil.Process],
    baseline_target_pids: set[int] | None = None,
) -> tuple[float, MemoryBreakdown]:
    """Sample CPU% and 4-bucket RSS breakdown (SwiftDesk self, agy tree, target apps, sys avail)."""
    swiftdesk_pids: set[int] = {host_pid}
    agy_pids: set[int] = set()
    target_pids: set[int] = set()

    def _get_proc(pid: int) -> psutil.Process | None:
        p = psutil_cache.get(pid)
        if p is None:
            try:
                p = psutil.Process(pid)
                p.cpu_percent(interval=None)
                psutil_cache[pid] = p
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return None
        return p

    # Classify agy process tree into SwiftDesk MCP/engines vs agy core vs spawned target apps
    if agy_pid:
        root_p = _get_proc(agy_pid)
        if root_p:
            agy_pids.add(agy_pid)
            try:
                for ch in root_p.children(recursive=True):
                    _get_proc(ch.pid)
                    try:
                        name_l = ch.name().lower()
                        cmd_s = " ".join(ch.cmdline() or []).lower()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                    if (
                        name_l in SWIFTDESK_ENGINE_EXES
                        or any(n in cmd_s for n in ("swiftdesk_core_mcp.py", "hcu_guard.py"))
                        or ("powershell.exe" in name_l and "windows.media.ocr" in cmd_s)
                    ):
                        swiftdesk_pids.add(ch.pid)
                    elif name_l in TARGET_APP_EXES:
                        target_pids.add(ch.pid)
                    else:
                        agy_pids.add(ch.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

    # Detached apps are counted only with an explicit pre-task baseline.
    if baseline_target_pids is not None:
        for p in psutil.process_iter(["pid", "name"]):
            if p.pid not in baseline_target_pids and (p.info.get("name") or "").lower() in TARGET_APP_EXES:
                target_pids.add(p.pid)

    # Prune dead processes from cache
    tracked = swiftdesk_pids | agy_pids | target_pids
    for stale in [pid for pid in list(psutil_cache.keys()) if pid not in tracked]:
        psutil_cache.pop(stale, None)

    def _sum_rss_cpu(pids: set[int]) -> tuple[float, float]:
        rss = 0
        cpu = 0.0
        for pid in pids:
            proc = _get_proc(pid)
            if not proc:
                continue
            try:
                rss += proc.memory_info().rss
                cpu += proc.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                psutil_cache.pop(pid, None)
        return (rss / (1024 * 1024), cpu)

    sd_rss, sd_cpu = _sum_rss_cpu(swiftdesk_pids)
    agy_rss, agy_cpu = _sum_rss_cpu(agy_pids - swiftdesk_pids - target_pids)
    tgt_rss, _ = _sum_rss_cpu(target_pids - swiftdesk_pids)
    avail_mb = psutil.virtual_memory().available / (1024 * 1024)

    return (
        sd_cpu + agy_cpu,
        MemoryBreakdown(
            swiftdesk_self_rss_mb=round(sd_rss, 1),
            agy_tree_rss_mb=round(agy_rss, 1),
            target_apps_rss_mb=round(tgt_rss, 1),
            system_min_available_ram_mb=round(avail_mb, 1),
        ),
    )


def _is_desktop_action_tool(tool_name: str, tool_info: dict[str, Any]) -> bool:
    if not tool_name:
        return False
    if tool_name.startswith(DESKTOP_TOOL_PREFIXES):
        return True
    if tool_name == "call_mcp_tool":
        srv = str((tool_info.get("parameters") or {}).get("ServerName") or "").lower()
        return srv in ("hcu", "cua_driver", "swiftdesk_core", "sd_hcu", "sd_core")
    return False


def desktop_workspace() -> Path:
    """Give agy a real, independent repo root to stop discovery of the benchmark MCP profile."""
    source = CONFIG_DIR / "desktop_runtime" / ".agents"
    files = {name: (source / name).read_bytes() for name in ("mcp_config.json", "hooks.json")}
    version = hashlib.sha256(b"\0".join(files.values())).hexdigest()[:16]
    dest = CACHE_DIR / ("desktop-workspace-" + version)
    if dest.resolve() != dest.absolute():
        raise RuntimeError("受控工作区被重定向")
    env = get_agy_env()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=CACHE_DIR, prefix="desktop-stage-") as temp:
            stage = Path(temp) / "root"
            (stage / ".agents").mkdir(parents=True)
            for name, content in files.items():
                (stage / ".agents" / name).write_bytes(content)
            subprocess.run(["git", "init", "--quiet", "--template=", "--initial-branch=runtime"],
                           cwd=stage, env=env, capture_output=True, check=True, timeout=8,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                stage.rename(dest)
            except FileExistsError:
                pass  # A parallel creator must pass the same checks below.
    if (not (dest / ".git").is_dir() or (dest / ".git").resolve() != dest / ".git" or
            {p.name for p in dest.iterdir()} != {".git", ".agents"} or
            {p.name for p in (dest / ".agents").iterdir()} != set(files)):
        raise RuntimeError("受控工作区存在未声明的配置")
    for name, content in files.items():
        path = dest / ".agents" / name
        if path.resolve() != path or path.read_bytes() != content:
            raise RuntimeError("受控工作区副本与配置不一致")
    return dest


def _guard_turn(send):
    @wraps(send)
    def guarded(self, *args, **kwargs):
        if not self._sending.acquire(False):
            raise RuntimeError("当前会话正在执行任务")
        self.timing = {"reused": self.is_alive()}
        try:
            result = send(self, *args, **kwargs)
            result.timing = dict(self.timing)
            return result
        finally:
            self.fence.end()
            self._sending.release()
    return guarded


class AgySession:
    """Single persistent `agy --input-format stream-json --output-format stream-json` host."""

    def __init__(
        self,
        model: str = "gemini-helium-low",
        cwd: str | None = None,
        extra_env: dict[str, str] | None = None,
        skip_permissions: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.model = model
        self.cwd = cwd or str(CONFIG_DIR / "desktop_runtime")
        self.fence = TurnFence()
        self._sending = threading.Lock()
        self.extra_env = {**(extra_env or {}), ENV_NAME: self.fence.name}
        self.skip_permissions = skip_permissions
        self.on_event = on_event

        self._proc: subprocess.Popen | None = None
        self._stdout_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None

        self.conversation_id: str = ""
        self.init_ms: float | None = None
        self.init_payload: dict[str, Any] | None = None

        self._prev_num_turns: int = 0
        self._prev_duration_s: float = 0.0
        self._prev_usage: dict[str, int] = self._zero_usage()
        self._turn_counter: int = 0
        self._psutil_cache: dict[int, psutil.Process] = {}
        self._host_pid: int = psutil.Process().pid

    @staticmethod
    def _zero_usage() -> dict[str, int]:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
        }

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def reset_session(self) -> None:
        """Hard-reset subprocess, conversation ID, and cumulative usage baselines."""
        self.force_kill()
        self.conversation_id = ""
        self.init_ms = None
        self.init_payload = None
        self._prev_num_turns = 0
        self._prev_duration_s = 0.0
        self._prev_usage = self._zero_usage()

    def _build_cmd(self, resume_id: str | None = None) -> list[str]:
        cmd = [
            str(AGY_BIN),
            "--no-server",  # Keep MCP servers in this task's process tree and event namespace.
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", self.model,
            "--settings", str(AGY_SETTINGS_FILE),
        ]
        if self.skip_permissions:
            raise ValueError("不能禁用工具权限检查")
        settings = json.loads(AGY_SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        if (settings.get("useG1Credits") is not False or settings.get("toolPermission") != "request-review"
                or settings.get("agentMode") != "" or Path(self.cwd).resolve() != CONFIG_DIR / "desktop_runtime"
                or not {"command(*)", "write_file(*)"}.issubset(settings.get("permissions", {}).get("deny", []))):
            raise ValueError("云端安全配置或工作区不匹配")
        permissions = settings["permissions"]
        if set(permissions.get("allow", [])) != {"mcp(sd_core/input_chinese_text)",
                "mcp(sd_core/app_control)", "mcp(sd_hcu/AX)", "mcp(sd_hcu/GUI)"}:
            raise ValueError("MCP 权限与受控工作区不一致")
        directory = Path(self.cwd) / ".agents"
        servers = json.loads((directory / "mcp_config.json").read_text(encoding="utf-8-sig"))["mcpServers"]
        if set(servers) != {"sd_hcu", "sd_core"}:
            raise ValueError("受控工作区包含未声明的服务")
        for key, script in (("sd_hcu", "hcu_guard.py"), ("sd_core", "swiftdesk_core_mcp.py")):
            server = servers[key]
            if (Path(server["command"]) != VENV_PYTHON or server["env"] != {"SWIFTDESK_MANAGED":"1"}
                    or server["args"] != ["-B", (ROOT_DIR / "src/mcp" / script).as_posix()]):
                raise ValueError("受控工作区必须使用本地工具检查")
        if (directory / "hooks.json").read_bytes() != (ROOT_DIR / ".agents/hooks.json").read_bytes():
            raise ValueError("工作区审批规则未同步")
        if resume_id:
            cmd.extend(["--conversation", resume_id])
        return cmd

    def start(self, resume_id: str | None = None) -> None:
        if self.is_alive():
            return
        self._stdout_q = queue.Queue()
        self._stderr_lines = []
        cmd = self._build_cmd(resume_id=resume_id)
        workspace = desktop_workspace()
        self._spawn_t0 = time.perf_counter()
        self._proc = subprocess.Popen(
            cmd,
            cwd=workspace,
            env=get_agy_env(self.extra_env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._prev_num_turns = 0
        self._prev_duration_s = 0.0
        self._prev_usage = self._zero_usage()

        self._reader_thread = threading.Thread(target=self._read_stdout_loop, args=(self._proc, self._stdout_q), daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, args=(self._proc, self._stderr_lines), daemon=True)
        self._stderr_thread.start()

    def _read_stdout_loop(self, proc, output) -> None:
        assert proc and proc.stdout
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                output.put(ev)
        finally:
            output.put(None)

    def _read_stderr_loop(self, proc, lines) -> None:
        assert proc and proc.stderr
        for raw in proc.stderr:
            line = raw.rstrip("\r\n")
            if line:
                lines.append(line)
                if len(lines) > 200:
                    del lines[:-200]

    @_guard_turn
    def send_turn(
        self,
        prompt: str,
        timeout_s: float = 120.0,
        auto_recover: bool = True,
        reset_on_error: bool = True,
        baseline_target_pids: set[int] | None = None,
        cancel_event: threading.Event | None = None,
        trim_after_turn: bool = False,
    ) -> TurnResult:
        t_start = time.perf_counter()
        deadline = t_start + timeout_s

        def checkpoint():
            if is_kill_switch_active() or (cancel_event and cancel_event.is_set()):
                raise InterruptedError("任务已取消")
            if time.perf_counter() >= deadline or available_mb() < MIN_AVAILABLE_MB:
                raise InterruptedError("超时或可用内存不足")

        checkpoint()
        self._build_cmd()
        quota_started = time.perf_counter()
        quota = enforce_quota_guard()
        self.timing["quota_ms"] = round((time.perf_counter() - quota_started) * 1000, 1)
        if isinstance(quota, dict):
            self.timing["remaining"] = {k: quota.get(k) for k in ("gemini_5h", "gemini_weekly")}
            if self.on_event:
                self.on_event({"event": "quota", "remaining": self.timing["remaining"]})
        checkpoint()
        recovered = False
        if not self.is_alive():
            if self.conversation_id and auto_recover:
                self.start(resume_id=self.conversation_id)
                recovered = True
            else:
                self.start()

        assert self._proc and self._proc.stdin
        self._turn_counter += 1

        # Prime psutil counters before sending prompt
        _, init_mem = sample_disaggregated_memory(
            self._host_pid, self._proc.pid, self._psutil_cache, baseline_target_pids
        )
        peak_cpu = 0.0
        peak_sd = init_mem.swiftdesk_self_rss_mb
        peak_agy = init_mem.agy_tree_rss_mb
        peak_tgt = init_mem.target_apps_rss_mb
        min_avail = init_mem.system_min_available_ram_mb

        checkpoint()
        self.fence.begin()
        self.timing["send_ms"] = round((time.perf_counter() - t_start) * 1000, 1)
        msg = {"event": "user", "message": {"content": prompt}}
        try:
            self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            self.reset_session()
            raise RuntimeError("无法确认请求是否已送达，已禁止自动重发") from exc

        ttfa_first_tool_ms: float | None = None
        ttfa_first_desktop_ms: float | None = None
        tool_calls: list[dict[str, Any]] = []
        result_payload: dict[str, Any] | None = None
        last_sample = t_start

        # Per-step exact usage accumulator (prevents cross-task token drift on timeout or resume!)
        step_usage = self._zero_usage()
        seen_usage_steps: set[int] = set()
        seen_tools = set()
        previous, repeats = None, 0

        def _update_samples() -> None:
            nonlocal peak_cpu, peak_sd, peak_agy, peak_tgt, min_avail
            pid = self._proc.pid if (self._proc and self._proc.poll() is None) else None
            cpu, mb = sample_disaggregated_memory(self._host_pid, pid, self._psutil_cache, baseline_target_pids)
            peak_cpu = max(peak_cpu, cpu)
            peak_sd = max(peak_sd, mb.swiftdesk_self_rss_mb)
            peak_agy = max(peak_agy, mb.agy_tree_rss_mb)
            peak_tgt = max(peak_tgt, mb.target_apps_rss_mb)
            if mb.system_min_available_ram_mb > 0:
                min_avail = min(min_avail, mb.system_min_available_ram_mb) if min_avail > 0 else mb.system_min_available_ram_mb

        while True:
            now = time.perf_counter()
            if available_mb() < MIN_AVAILABLE_MB:
                self.reset_session()
                raise InterruptedError("可用内存低于 500 MB")
            if is_kill_switch_active() or (cancel_event is not None and cancel_event.is_set()):
                record_worker_ack()
                is_ks = is_kill_switch_active()
                if reset_on_error:
                    self.reset_session()
                else:
                    self.force_kill()
                return TurnResult(
                    turn_index=self._turn_counter,
                    conversation_id=self.conversation_id,
                    status="ABORTED_KILL_SWITCH" if is_ks else "CANCELLED",
                    response="",
                    error="Aborted by emergency kill switch" if is_ks else "Cancelled by user",
                    wall_ms=round((now - t_start) * 1000.0, 1),
                    ttfa_first_tool_ms=ttfa_first_tool_ms,
                    ttfa_first_desktop_action_ms=ttfa_first_desktop_ms,
                    delta_num_turns=1 if step_usage["total_tokens"] > 0 else 0,
                    delta_duration_s=round(now - t_start, 3),
                    delta_usage=UsageDelta(**step_usage),
                    cumulative_usage=dict(self._prev_usage),
                    usage_is_partial=True,
                    tool_calls=tool_calls,
                    peak_cpu_percent=round(peak_cpu, 1),
                    memory=MemoryBreakdown(round(peak_sd, 1), round(peak_agy, 1), round(peak_tgt, 1), round(min_avail, 1)),
                    recovered_from_crash=recovered,
                )

            if now >= deadline:
                _update_samples()
                if reset_on_error:
                    self.reset_session()
                else:
                    self.force_kill()
                return TurnResult(
                    turn_index=self._turn_counter,
                    conversation_id=self.conversation_id,
                    status="TIMEOUT",
                    response="",
                    error=f"Turn exceeded timeout ({timeout_s}s); process circuit-broken and session baseline reset.",
                    wall_ms=round((now - t_start) * 1000.0, 1),
                    ttfa_first_tool_ms=ttfa_first_tool_ms,
                    ttfa_first_desktop_action_ms=ttfa_first_desktop_ms,
                    delta_num_turns=1 if step_usage["total_tokens"] > 0 else 0,
                    delta_duration_s=round(now - t_start, 3),
                    delta_usage=UsageDelta(**step_usage),
                    cumulative_usage=dict(self._prev_usage),
                    usage_is_partial=True,
                    usage_baseline_resynced=reset_on_error,
                    tool_calls=tool_calls,
                    peak_cpu_percent=round(peak_cpu, 1),
                    memory=MemoryBreakdown(round(peak_sd, 1), round(peak_agy, 1), round(peak_tgt, 1), round(min_avail, 1)),
                    recovered_from_crash=recovered,
                )

            if now - last_sample >= 0.3:
                _update_samples()
                last_sample = now

            try:
                ev = self._stdout_q.get(timeout=0.004)
            except queue.Empty:
                continue

            if ev is None:
                _update_samples()
                rc = self._proc.poll() if self._proc else -1
                if reset_on_error:
                    self.reset_session()
                return TurnResult(
                    turn_index=self._turn_counter,
                    conversation_id=self.conversation_id,
                    status="PROCESS_CRASHED",
                    response="",
                    error=f"agy exited unexpectedly (rc={rc}): {' | '.join(self._stderr_lines[-5:])}",
                    wall_ms=round((time.perf_counter() - t_start) * 1000.0, 1),
                    ttfa_first_tool_ms=ttfa_first_tool_ms,
                    ttfa_first_desktop_action_ms=ttfa_first_desktop_ms,
                    delta_num_turns=1 if step_usage["total_tokens"] > 0 else 0,
                    delta_duration_s=round(time.perf_counter() - t_start, 3),
                    delta_usage=UsageDelta(**step_usage),
                    cumulative_usage=dict(self._prev_usage),
                    usage_is_partial=True,
                    usage_baseline_resynced=reset_on_error,
                    tool_calls=tool_calls,
                    peak_cpu_percent=round(peak_cpu, 1),
                    memory=MemoryBreakdown(round(peak_sd, 1), round(peak_agy, 1), round(peak_tgt, 1), round(min_avail, 1)),
                    recovered_from_crash=recovered,
                )

            if self.on_event:
                try:
                    self.on_event(ev)
                except Exception:
                    pass

            ev_type = ev.get("event")
            if ev_type == "init":
                self.init_ms = round((time.perf_counter() - self._spawn_t0) * 1000.0, 1)
                self.conversation_id = ev.get("conversation_id") or self.conversation_id
                self.init_payload = ev.get("init")
                self.timing["init_ms"] = self.init_ms
            elif ev_type == "step_update":
                su = ev.get("step_update") or {}
                st = su.get("step_type")
                if st and "first_step_ms" not in self.timing:
                    self.timing["first_step_ms"] = round((time.perf_counter() - t_start) * 1000, 1)
                state = su.get("state")
                sidx = su.get("step_index")

                # Accumulate exact per-step usage once per DONE step
                if state == "DONE" and su.get("usage") and (sidx is None or sidx not in seen_usage_steps):
                    if sidx is not None:
                        seen_usage_steps.add(int(sidx))
                    u = su["usage"]
                    for k in step_usage:
                        step_usage[k] += int(u.get(k, 0))

                if st == "tool":
                    ti = su.get("tool_info") or {}
                    tname = str(su.get("tool_name") or ti.get("name") or "")
                    now_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                    if ttfa_first_tool_ms is None:
                        ttfa_first_tool_ms = now_ms
                    if ttfa_first_desktop_ms is None and _is_desktop_action_tool(tname, ti):
                        ttfa_first_desktop_ms = now_ms
                    if state in ("DONE", "ERROR"):
                        if sidx is not None:
                            if sidx in seen_tools:
                                continue
                            seen_tools.add(sidx)
                        params = ti.get("parameters") or {}
                        signature = (tname, json.dumps(params, sort_keys=True), str(ti.get("output")))
                        repeats = repeats + 1 if previous == signature else 1
                        previous = signature
                        if repeats >= 4 or len(tool_calls) >= 63:
                            self.fence.end()
                            self.reset_session()
                            raise InterruptedError("重复工具结果或达到单轮工具上限，已停止并禁止重放")
                        tool_calls.append({
                            "tool_name": tname,
                            "state": state,
                            "duration_seconds": su.get("duration_seconds"),
                            "parameters_preview": json.dumps(params, ensure_ascii=False)[:240],
                            "output_preview": str(ti.get("output") or "")[:200],
                            "error": ti.get("error"),
                        })
            elif ev_type == "result":
                self.fence.end()
                result_payload = ev.get("result") or {}
                break

        _update_samples()
        wall_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
        assert result_payload is not None
        self.conversation_id = result_payload.get("conversation_id") or self.conversation_id
        self.timing["first_tool_ms"] = ttfa_first_tool_ms
        self.timing["first_desktop_ms"] = ttfa_first_desktop_ms
        self.timing["cli_wall_ms"] = wall_ms
        self.timing["tool_sum_ms"] = round(sum(
            c["duration_seconds"] for c in tool_calls if type(c["duration_seconds"]) in (int, float)) * 1000, 1)
        cum_turns = int(result_payload.get("num_turns") or 0)
        cum_dur = float(result_payload.get("duration_seconds") or 0.0)
        cum_usage = result_payload.get("usage") or {}

        raw_delta_turns = cum_turns - self._prev_num_turns
        resynced = False

        # Guard against cross-task token contamination if cumulative baseline jumped (e.g. after resume)
        if raw_delta_turns != 1 or cum_usage.get("total_tokens", 0) < self._prev_usage["total_tokens"]:
            resynced = True
            delta_turns = 1
            delta_dur = round(wall_ms / 1000.0, 3)
            if step_usage["total_tokens"] > 0:
                delta_usage = UsageDelta(**step_usage)
            else:
                delta_usage = UsageDelta(
                    input_tokens=max(0, int(cum_usage.get("input_tokens", 0)) - self._prev_usage["input_tokens"]),
                    output_tokens=max(0, int(cum_usage.get("output_tokens", 0)) - self._prev_usage["output_tokens"]),
                    thinking_tokens=max(0, int(cum_usage.get("thinking_tokens", 0)) - self._prev_usage["thinking_tokens"]),
                    cache_read_tokens=max(0, int(cum_usage.get("cache_read_tokens", 0)) - self._prev_usage["cache_read_tokens"]),
                    total_tokens=max(0, int(cum_usage.get("total_tokens", 0)) - self._prev_usage["total_tokens"]),
                )
        else:
            delta_turns = raw_delta_turns
            delta_dur = max(0.0, round(cum_dur - self._prev_duration_s, 3))
            delta_usage = UsageDelta(
                input_tokens=max(0, int(cum_usage.get("input_tokens", 0)) - self._prev_usage["input_tokens"]),
                output_tokens=max(0, int(cum_usage.get("output_tokens", 0)) - self._prev_usage["output_tokens"]),
                thinking_tokens=max(0, int(cum_usage.get("thinking_tokens", 0)) - self._prev_usage["thinking_tokens"]),
                cache_read_tokens=max(0, int(cum_usage.get("cache_read_tokens", 0)) - self._prev_usage["cache_read_tokens"]),
                total_tokens=max(0, int(cum_usage.get("total_tokens", 0)) - self._prev_usage["total_tokens"]),
            )

        # Always resync cumulative baselines to result_payload
        self._prev_num_turns = cum_turns
        self._prev_duration_s = cum_dur
        for k in self._prev_usage:
            self._prev_usage[k] = int(cum_usage.get(k, self._prev_usage[k]))

        if trim_after_turn and available_mb() < 1024:
            pid_now = self._proc.pid if (self._proc and self._proc.poll() is None) else None
            trim_swiftdesk_working_sets(pid_now, include_host=True)

        return TurnResult(
            turn_index=self._turn_counter,
            conversation_id=self.conversation_id,
            status=str(result_payload.get("status") or "UNKNOWN"),
            response=str(result_payload.get("response") or "").strip(),
            error=result_payload.get("error"),
            wall_ms=wall_ms,
            ttfa_first_tool_ms=ttfa_first_tool_ms,
            ttfa_first_desktop_action_ms=ttfa_first_desktop_ms,
            delta_num_turns=delta_turns,
            delta_duration_s=delta_dur,
            delta_usage=delta_usage,
            cumulative_usage=dict(self._prev_usage),
            usage_is_partial=False,
            usage_baseline_resynced=resynced,
            tool_calls=tool_calls,
            peak_cpu_percent=round(peak_cpu, 1),
            memory=MemoryBreakdown(round(peak_sd, 1), round(peak_agy, 1), round(peak_tgt, 1), round(min_avail, 1)),
            recovered_from_crash=recovered,
        )

    def force_kill(self) -> None:
        if not self._proc:
            return
        try:
            if self._proc.poll() is not None:
                self._finish_readers()
                self._proc = None
                return
            if is_kill_switch_active():
                wait_for_core_stop_before_teardown()
            parent = psutil.Process(self._proc.pid)
            for child in parent.children(recursive=True):
                try:
                    # Only kill MCP/agy children, never detached user target apps if still running
                    name_l = child.name().lower()
                    if name_l in SWIFTDESK_ENGINE_EXES or (name_l in ("python.exe", "pythonw.exe") and
                            any(Path(arg).name.casefold() in ("swiftdesk_core_mcp.py", "hcu_guard.py") for arg in child.cmdline())):
                        child.kill()
                except Exception:
                    pass
            parent.kill()
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        try:
            self._proc.wait(timeout=3)
        except Exception:
            pass
        self._finish_readers()
        self._proc = None

    def _finish_readers(self):
        for reader in (self._reader_thread, self._stderr_thread):
            if reader and reader is not threading.current_thread():
                reader.join(0.25)
        self._reader_thread = self._stderr_thread = None
        self._psutil_cache.clear()

    def close(self, timeout_s: float = 10.0) -> int:
        if not self._proc:
            return 0
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except Exception:
            pass
        try:
            rc = self._proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            self.force_kill()
            rc = -1
        self._finish_readers()
        self._proc = None
        return rc
