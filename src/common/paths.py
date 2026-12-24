"""Central path and cache environment configuration for SwiftDesk Agent."""
from pathlib import Path
import os

ROOT_DIR = Path(__file__).resolve().parents[2]
VENV_PYTHON = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
AGY_BIN = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "agy" / "bin" / "agy.exe"

BIN_DIR = ROOT_DIR / "bin"
HCU_EXE = BIN_DIR / "hcu" / "computer-use.exe"
CUA_DRIVER_DIR = BIN_DIR / "cua-driver" / "cua-driver-rs-0.85.0-windows-x86_64"
CUA_DRIVER_EXE = CUA_DRIVER_DIR / "cua-driver.exe"
CUA_DRIVER_HOME = BIN_DIR / "cua-driver" / "home"

CONFIG_DIR = ROOT_DIR / "config"
AGY_SETTINGS_FILE = CONFIG_DIR / "agy_session_settings.json"
BENCHMARK_LOCK_FILE = CONFIG_DIR / "benchmark_lock.json"
CUA_POLICY_FILE = CONFIG_DIR / "cua_driver_policy.yaml"
SUSPENDED_PROCS_FILE = CONFIG_DIR / "suspended_processes.json"

AGENTS_DIR = ROOT_DIR / ".agents"
MCP_CONFIG_FILE = AGENTS_DIR / "mcp_config.json"
HOOKS_CONFIG_FILE = AGENTS_DIR / "hooks.json"

CACHE_DIR = ROOT_DIR / ".cache"
SANDBOX_DIR = ROOT_DIR / "sandbox_test"
SKILLS_L0_DIR = ROOT_DIR / "skills_l0"
LOGS_DIR = ROOT_DIR / "logs"
DOCS_DIR = ROOT_DIR / "docs"


def get_isolated_env(extra: dict | None = None) -> dict[str, str]:
    """Return environment dict with all tool caches forced onto the repository cache."""
    env = os.environ.copy()
    if extra:
        env.update(extra)
    dirs = {
        "UV_CACHE_DIR": "uv", "PIP_CACHE_DIR": "pip",
        "CARGO_TARGET_DIR": "cargo", "HF_HOME": "hf",
        "TEMP": "tmp", "TMP": "tmp", "TMPDIR": "tmp",
        "XDG_CACHE_HOME": "xdg", "npm_config_cache": "npm",
        "PLAYWRIGHT_BROWSERS_PATH": "browsers", "MPLCONFIGDIR": "mpl",
        "PYTHONPYCACHEPREFIX": "pycache",
    }
    for name, folder in dirs.items():
        target = CACHE_DIR / folder
        if not target.resolve().is_relative_to(ROOT_DIR.resolve()):
            raise RuntimeError(f"缓存目录超出工作区 ({name})")
        target.mkdir(exist_ok=True, parents=True)
        env[name] = str(target)
    env.update(CUA_DRIVER_RS_HOME=str(CUA_DRIVER_HOME), CUA_DRIVER_RS_INSTALL_DIR=str(CUA_DRIVER_DIR),
               PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def get_agy_env(extra: dict | None = None) -> dict[str, str]:
    """Child-only CLI home. Never import credentials from an existing user profile."""
    env = get_isolated_env(extra)
    home = CACHE_DIR / "agy-profile"
    dirs = {"HOME": home, "USERPROFILE": home, "LOCALAPPDATA": home / "local",
            "APPDATA": home / "roaming", "XDG_CONFIG_HOME": home / "config",
            "XDG_DATA_HOME": home / "data", "XDG_STATE_HOME": home / "state"}
    for key, path in dirs.items():
        if not path.resolve().is_relative_to(CACHE_DIR.resolve()):
            raise RuntimeError("CLI 用户目录超出缓存区")
        path.mkdir(exist_ok=True, parents=True)
        env[key] = str(path)
    env.update(HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
    return env
