"""Selective input, read-only batching, and simulated window state safety."""
from unittest.mock import patch

import pytest

from scripts import measure_office
from src.skills import office, quick_app, skill_engine
from src.safety.desktop_guard import override_desktop_probe_for_test


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(office, "SANDBOX_DIR", tmp_path)
    monkeypatch.setattr(measure_office, "SANDBOX_DIR", tmp_path)
    with override_desktop_probe_for_test(lambda: dict(locked=False, fg_hwnd_int=22, fg_proc="test.exe")):
        yield measure_office.fixture("采购")


def run(text):
    return skill_engine.L0SkillEngine().execute_prompt("办公沙盒「采购」" + text)


def test_one_snapshot(case):
    with patch.object(office, "_read", wraps=office._read) as read:
        result = run("统计文件，然后核对PDF页数，再汇总Excel金额并查找文件「.XLSX」。")
    assert result.success and not result.attempted_effects
    assert all(t in result.extracted_result for t in ("共 5 份", "共 3 页", "19.55 元", "找到 1 份，明细.xlsx"))
    assert sorted(c.args[0].name for c in read.call_args_list) == ["明细.xlsx"]*2 + ["附件.pdf"]*2
    assert not (case / "汇总.docx").exists()
    assert [s["action"] for s in result.step_logs] == ["inventory", "count", "pdf", "sales", "find", "verify"]


def test_metadata_only(case):
    with patch.object(office, "_read", side_effect=AssertionError):
        assert run("列出文件并查找文件「明细」再统计文件").success
        assert run("查找文件「再统计文件」").extracted_result == "找到 0 份"


def test_no_ignored_size_limit(case):
    with (case / "extra.txt").open("wb") as f:
        f.truncate(office.LIMIT + 1)
    for verb in ("统计文件", "核对PDF页数", "查找文件「明细」"):
        assert not run(verb).success


def test_no_ignored_total_limit(case):
    for n in range(4):
        with (case / f"{n}.txt").open("wb") as f:
            f.truncate(office.LIMIT)
    assert not run("列出文件").success


def test_read_verification_retained(case):
    with patch.object(office, "_pages", return_value=3), patch.object(
            office, "_read", side_effect=[b"original", b"changed"]):
        result = run("核对PDF页数")
        assert not result.success and result.aborted and "变更" in result.failure_reason


def test_duplicate_is_exact_and_read_only(case):
    (case / "副本.csv").write_bytes((case / "说明.txt").read_bytes())
    (case / "不重复.txt").write_bytes(b"0")
    result = run("查找重复文件")
    assert result.success and not result.attempted_effects
    assert result.extracted_result == "重复 1 组，副本.csv、说明.txt"
    assert len(list(case.iterdir())) == 7


def test_mkdir_create_once(case):
    request = "创建文件夹「一月」"
    created = run(request)
    assert created.success and created.attempted_effects
    marker = case / "一月" / "keep"
    marker.write_bytes(b"original")
    again = run(request)
    assert again.success and "已存在" in again.extracted_result
    assert marker.read_bytes() == b"original"


@pytest.mark.parametrize("text", ["创建文件夹「..」", "创建文件夹「归档」", "创建文件夹「CON」",
    "创建文件夹「明细.xlsx」", "创建文件夹「一月」并列出文件", "列出文件再列出文件",
    "统计文件再汇总Excel到Word", "列出文件并发送", "汇总Excel到Word然后统计文件",
    "核对PDF页数再分类归档并编号副本", "列出文件再统计文件再查找重复文件再汇总Excel金额再核对PDF页数"])
def test_invalid_before_dispatch(case, text):
    result = run(text)
    assert result.aborted and not result.attempted_effects and len(list(case.iterdir())) == 5


@pytest.mark.parametrize("app", ["Edge", "Excel", "Word", "计算器", "记事本", "资源管理器"])
def test_layout_matching(app):
    l0 = skill_engine.L0SkillEngine()
    assert l0.match(f"切回{app}并最大化").slots == dict(verb="切回", layout="最大化")
    assert l0.match(f"请把{app}窗口最小化").slots == dict(verb="最小化")
    assert l0.match(f"还原{app}").slots == dict(verb="还原")
    assert not l0.match(f"最小化{app}并发送消息")


def test_cloaked_core_not_two_frames():
    frame = dict(hwnd=1, process_name="ApplicationFrameHost.exe", class_name="ApplicationFrameWindow",
                 title="计算器", is_minimized=True)
    core = dict(hwnd=2, process_name="CalculatorApp.exe", class_name="Windows.UI.Core.CoreWindow",
                title="计算器")
    with patch.object(quick_app, "list_visible_windows", return_value=[frame, core]) as listing, \
            patch.object(quick_app, "_get_window_cloaked", side_effect=lambda h: 2 if h == 2 else 0):
        assert quick_app._candidates("计算器") == [frame]
        listing.return_value = [frame, dict(frame, hwnd=3)]
        assert len(quick_app._candidates("计算器")) == 2
        listing.return_value = [frame, dict(core, hwnd=3)]
        assert len(quick_app._candidates("计算器")) == 2


@pytest.mark.parametrize("condition", ["normal", "already", "lost", "cancel", "timeout", "replaced"])
def test_no_repeat_or_blind_resize(condition):
    probe = dict(locked=False, fg_hwnd_int=23 if condition == "lost" else 22, fg_proc="test.exe",
                 fg_visible=True, fg_cloaked=0)
    def check():
        if condition == "cancel":
            raise InterruptedError()
    with patch.object(quick_app, "_USER") as api, override_desktop_probe_for_test(lambda: probe), \
            patch.object(quick_app, "wait_kill_switch_ms", return_value=True):
        def owner(hwnd, pid):
            pid._obj.value = 11 if condition != "replaced" else 33
            return 1
        api.GetWindowThreadProcessId.side_effect = owner
        api.IsIconic.return_value = False
        api.IsZoomed.side_effect = [condition == "already", condition != "timeout"]
        if condition in ("normal", "already"):
            quick_app._resize(22, 11, "最大化", check)
        else:
            with pytest.raises((ValueError, InterruptedError)):
                quick_app._resize(22, 11, "最大化", check)
        assert api.ShowWindowAsync.call_count == int(condition in ("normal", "timeout"))



@pytest.mark.parametrize("failure", ["recover", "permanent", "unrelated"])
def test_bootstrap_retries_only_transient_read(failure):
    from src.ui import desktop_client as ui
    error = ui.tk.TclError("""Can't find a usable init.tcl: couldn't read file "init.tcl": No error""")
    if failure == "unrelated":
        error = ui.tk.TclError("Invalid config")
    with patch.object(ui.tk, "Tk", side_effect=[error, error if failure == "permanent" else "ok"]) as root:
        if failure == "recover":
            assert ui._create_root() == "ok"
        else:
            with pytest.raises(ui.tk.TclError):
                ui._create_root()
        assert root.call_count == (1 if failure == "unrelated" else 2)
