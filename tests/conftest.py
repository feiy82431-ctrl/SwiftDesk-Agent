"""Offline by default. Never share desktop events, IPC, configuration or logs."""
from pathlib import Path
import os
import tempfile
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
isolated = ROOT / ".cache" / "pytest" / uuid4().hex
isolated.mkdir(parents=True)
os.environ.update(SWIFTDESK_EVENT_NAMESPACE="pytest" + isolated.name,
                  SWIFTDESK_UI_RUNTIME_FILE=str(isolated / "offline.json"),
                  TEMP=str(isolated), TMP=str(isolated), TMPDIR=str(isolated),
                  PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
tempfile.tempdir = str(isolated)


def pytest_addoption(parser):
    parser.addoption("--live-desktop", action="store_true", help="Enable single-owner sandbox desktop tests")


def pytest_configure(config):
    config.addinivalue_line("markers", "live_desktop: requires unlocked, exclusive test desktop")
    if config.getoption("--live-desktop"):
        from src.common.process_isolation import suspend_conflicting_engines
        from src.safety.resources import available_mb
        from src.safety.desktop_guard import probe_desktop_state
        suspend_conflicting_engines()
        if (ROOT / "config/ui_ipc_runtime.json").exists() or available_mb() < 500 or probe_desktop_state()["locked"]:
            raise pytest.UsageError("桌面测试前置条件未满足")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--live-desktop"):
        for item in items:
            if item.get_closest_marker("live_desktop"):
                item.add_marker(pytest.mark.skip(reason="requires exclusive --live-desktop"))


@pytest.fixture(autouse=True)
def isolate_test_state(monkeypatch, tmp_path, request):
    if request.node.get_closest_marker("live_desktop"):
        return
    from src.engines import profile_manager as profiles
    from src.safety import desktop_guard
    from src.ui import desktop_client
    from benchmarks import run_suite

    monkeypatch.setattr(profiles, "AGENTS_DIR", tmp_path / ".agents")
    monkeypatch.setattr(profiles, "MCP_CONFIG_FILE", tmp_path / ".agents/mcp_config.json")
    monkeypatch.setattr(profiles, "BENCHMARK_LOCK_FILE", tmp_path / "benchmark_lock.json")
    monkeypatch.setattr(profiles, "CUA_DRIVER_HOME", tmp_path / "cua")
    monkeypatch.setattr(run_suite, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(desktop_client, "HISTORY_FILE", tmp_path / "history.jsonl")
    monkeypatch.setattr(desktop_client, "DEFAULT_RUNTIME_IPC_FILE", tmp_path / "runtime.json")
    monkeypatch.setattr(desktop_guard._k32, "SetThreadExecutionState", lambda state: 0x80000000)


@pytest.fixture
def isolated_hook(tmp_path):
    from src.common.paths import BENCHMARK_LOCK_FILE
    hook = ROOT / ".agents/hooks/pre_tool_guard.py"
    source = hook.read_text(encoding="utf-8")
    assert str(BENCHMARK_LOCK_FILE) in source
    (tmp_path / "benchmark_lock.json").write_text('{"active":false}', encoding="utf-8")
    target = tmp_path / hook.name
    target.write_text(source.replace(str(BENCHMARK_LOCK_FILE), str(tmp_path / "benchmark_lock.json")),
                      encoding="utf-8")
    return str(target)
