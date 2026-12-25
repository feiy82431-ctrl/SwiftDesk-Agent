"""Local-only safety checks. No web requests or Chrome profile."""
from io import BytesIO
import json
from unittest.mock import Mock
import time

import pytest

from scripts import measure_free_models as bench
from src.skills import browser_dom as dom
from src.skills import skill_engine
from src.orchestrator import SwiftDeskOrchestrator
from src.safety.desktop_guard import override_desktop_probe_for_test


@pytest.mark.parametrize("text", [
    "网页沙盒「..」查看选项", "网页沙盒「演示」选择「每周」，然后提交",
    "网页沙盒「演示」选择「每周」，再选择「每周」", "网页沙盒「演示」勾选「同意条款」",
    "网页沙盒「演示」下拉「排序」", "网页沙盒「演示」选择「每周」选「每月」",
    "网页沙盒「演示」点击「删除」", "网页沙盒「演示」选择「」",
    "网页沙盒「演示」" + "，".join(f"勾选「{i}」" for i in range(7)),
])
def test_reject_before_page(text):
    with pytest.raises(dom.Denied):
        dom.parse(text)


@pytest.mark.parametrize("content", [
    "<SCRIPT>doIt()</SCRIPT>", "<iframe></iframe>", "<meta http-equiv=refresh>",
    "<input onclick=x>", "<object>", "x" * 262145,
])
def test_file_restrictions(tmp_path, monkeypatch, content):
    monkeypatch.setattr(dom.office, "SANDBOX_DIR", tmp_path)
    (tmp_path / "dom").mkdir()
    (tmp_path / "dom" / "采购.html").write_text(content, encoding="utf8")
    with pytest.raises(dom.Denied):
        dom.source("采购")


def test_form_from_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(dom.office, "SANDBOX_DIR", tmp_path)
    (tmp_path / "dom").mkdir()
    sample = '<label><input type="checkbox">桌面提醒</label>'
    (tmp_path / "dom" / "例子.html").write_text(sample, encoding="utf8")
    assert dom.source("例子") == sample
    assert dom.parse("网页沙盒「例子」勾选「桌面提醒」")[2] == [("勾选", "桌面提醒", None)]


def test_route_fail_closed(monkeypatch):
    session = Mock(side_effect=AssertionError("unexpected cloud"))
    with override_desktop_probe_for_test(lambda: dict(locked=False, fg_proc="test.exe", fg_hwnd_int=8)):
        agent = SwiftDeskOrchestrator(start_kill_switch=False, session_factory=session)
        try:
            assert not agent.run_task("网页沙盒「演示」未知操作").success
            assert not agent.run_task("网页沙盒「演示」查看选项", allow_l0=False).success
            monkeypatch.setattr(dom, "available_mb", lambda: 499)
            assert not agent.run_task("网页沙盒「演示」查看选项").success
            assert agent.l0.dom is None
            session.assert_not_called()
        finally:
            agent.close()


@pytest.mark.parametrize("reason", ["duplicate", "same_group", "missing", "disabled"])
def test_resolve_all_before_act(reason):
    row = dict(type="radio", group="period", name="每周", disabled=reason == "disabled")
    rows = [row, dict(row, name="每月" if reason != "duplicate" else "每周")]
    plan = [("选择", "每年" if reason == "missing" else "每周", None)]
    if reason == "same_group":
        plan.append(("选择", "每月", None))
    with pytest.raises(dom.Denied):
        dom.resolve(rows, plan)


def test_postcondition_drift_blocks_replay(monkeypatch):
    page = Mock(url="about:blank")
    page.context.pages = [page]
    page.is_closed.return_value = False
    control = page.locator.return_value.nth.return_value
    control.is_visible.return_value = control.is_enabled.return_value = True
    old = [dict(id=0, type="radio", group="x", state=False, name="每周", disabled=False)]
    monkeypatch.setattr(dom, "snapshot", lambda p: old)
    with pytest.raises(dom.Denied):
        dom.operate(page, lambda: None, Mock(), "执行", [("选择","每周",None)])
    control.set_checked.assert_called_once()


def test_cancel_immediately_before_input(monkeypatch):
    page = Mock(url="about:blank")
    page.context.pages = [page]
    page.is_closed.return_value = False
    control = page.locator.return_value.nth.return_value
    control.is_visible.return_value = control.is_enabled.return_value = True
    old = [dict(id=0, type="radio", group="x", state=False, name="每周", disabled=False)]
    monkeypatch.setattr(dom, "snapshot", lambda p: old)
    def check():
        if report.called:
            raise InterruptedError
    report = Mock()
    with pytest.raises(InterruptedError):
        dom.operate(page, check, report, "执行", [("选择","每周",None)])
    control.set_checked.assert_not_called()


def test_kill_blocks_before_thread(monkeypatch):
    monkeypatch.setattr(dom, "is_kill_switch_active", lambda: True)
    engine = skill_engine.L0SkillEngine()
    assert engine.execute_prompt("网页沙盒「演示」查看选项").aborted and engine.dom is None


@pytest.mark.parametrize("provider,model", [("groq","paid"),("zhipu","glm-4.6v-flashx"), ("zhipu","glm-5.3-flash")])
def test_only_fixed_free_models(provider,model):
    with pytest.raises(ValueError):
        bench.payload(provider,model,0)


def test_key_and_prompt_never_recorded(monkeypatch,tmp_path):
    monkeypatch.setattr(bench, "check", lambda: None)
    connect = Mock()
    monkeypatch.setattr(bench.http.client,"HTTPSConnection",connect)
    with pytest.raises(ValueError):
        bench.run("groq","fake",free_confirmed=False)
    connect.assert_not_called()
    connect.return_value.request.side_effect = OSError("fake-secret")
    dest = tmp_path / "log.jsonl"
    rows = bench.run("groq","fake-secret",free_confirmed=True,path=dest)
    assert len(rows) == 1 and rows[0]["error"] == "OSError"
    assert "fake-secret" not in dest.read_text() and "指令" not in dest.read_text()


@pytest.mark.parametrize("vendor",["zhipu","groq"])
def test_stream_timing_and_incomplete(vendor):
    payload = json.loads(bench.payload(vendor,bench.TARGETS[vendor][2][0],0))
    assert payload["stream"] and "tools" not in payload
    msgs = [{"choices":[{"delta":{"content":'{"目标":"每周"}'},"finish_reason":"stop"}]}]
    usage = {"usage":{"total_tokens":53}}
    msgs.append(usage if vendor == "zhipu" else {"x_groq":usage})
    raw = b"".join(b"data: "+json.dumps(m).encode()+b"\n\n" for m in msgs)
    with pytest.raises(ValueError):
        bench.parse_stream(BytesIO(raw),time.perf_counter(),"每周")
    out = bench.parse_stream(BytesIO(raw+b"data: [DONE]\n\n"),time.perf_counter(),"每周")
    assert out["ok"] and out["tokens"]==53 and out["first_ms"]<=out["total_ms"]


def test_demo_fills_only_and_preserves_draft():
    from src.ui.desktop_client import SwiftDeskOverlayApp
    ui = Mock()
    ui.controller._voice_stop = None
    ui.prompt_entry.get.return_value = "未完成的草稿"
    SwiftDeskOverlayApp._dom_example(ui)
    ui.prompt_entry.insert.assert_not_called()
    ui.prompt_entry.get.return_value = ""
    SwiftDeskOverlayApp._dom_example(ui)
    assert dom.parse(ui.prompt_entry.insert.call_args.args[1]) == (
        "演示", "执行", [("选择", "每周", None), ("勾选", "桌面提醒", None), ("下拉", "排序", "按日期")])
    ui.controller.submit_task.assert_not_called()


@pytest.mark.parametrize("words", ["选择每周或每天", "不要选择每月", "勾选同意", "选择每周再发送邮件", "选择每周，再提交"])
def test_reject_ambiguous_dictation(words):
    with pytest.raises(dom.Denied):
        dom.parse("网页沙盒演示，" + words)


def test_stream_drained_before_reuse():
    delta = {"choices": [{"delta": {"content": '{"目标":"停止"}'}, "finish_reason": "stop"}]}
    data = b"data: " + json.dumps(delta).encode() + b"\r\n\r\ndata: [DONE]\r\n\r\n"
    stream = BytesIO(data)
    r = bench.parse_stream(stream, time.perf_counter(), "停止")
    assert r["valid"] and r["chose_stop"] and r["ok"]
    assert stream.tell() == len(data)
    with pytest.raises(ValueError):
        bench.parse_stream(BytesIO(data + data), time.perf_counter(), "停止")


def test_spoken_field_matches_group_not_page_order():
    other = dict(name="每周", field="提醒频率", type="radio", group="notice", disabled=False)
    target = dict(other, field="归档周期", group="archive")
    steps = dom.parse("网页沙盒演示，请将归档周期设为每周")[2]
    assert dom.resolve([other, target], steps) == [(target, True)]
    with pytest.raises(dom.BeforeInput):
        dom.resolve([other], steps)
    with pytest.raises(dom.BeforeInput):
        dom.resolve([dict(other, group="archive"), target], steps)
    with pytest.raises(dom.BeforeInput):
        dom.resolve([dict(other, field="归档周期"), target], steps)
    with pytest.raises(dom.BeforeInput):
        dom.resolve([target, dict(target, type="select-one", name="归档周期")], steps)


def test_field_risk_and_alias_duplicate():
    row = dict(name="自动", type="radio", field="付款方式", group="pay", disabled=False)
    with pytest.raises(dom.BeforeInput):
        dom.resolve([row], dom.parse("网页沙盒演示，选择自动")[2])
    with pytest.raises(dom.BeforeInput):
        dom.resolve([dict(row, field="缓存方式")], dom.parse("网页沙盒演示，缓存方式设为自动，再选择自动")[2])


@pytest.mark.parametrize("text", ["请勿把同步范围改成所有设备", "把提醒频率设为每天，再登录", "能否将排序设为按日期",
                                 "别把提醒频率改成每月", "取消订阅设为是"])
def test_no_ambiguous_field_action(text):
    with pytest.raises(dom.Denied):
        dom.parse("网页沙盒演示，" + text)


def test_limits_end_probe_except_documented_busy():
    row = dict(provider="zhipu", http=429, provider_code="1305")
    assert bench.transient(row)
    for update in (dict(provider_code="1302"), dict(provider="groq"), dict(http=401), dict(retry_after=True)):
        assert not bench.transient(dict(row, **update))
    assert not bench.transient(dict(provider="zhipu", error="OSError"))


def test_lite_compact_synthetic_only():
    model = "glm-4-flash-250414"
    base = bench.payload("zhipu", model, 0)
    short = bench.payload("zhipu", model, 0, compact=True)
    assert len(short) < len(base)
    assert "thinking" not in json.loads(short)
    assert "tools" not in json.loads(short)
    with pytest.raises(ValueError):
        bench.payload("zhipu", "glm-4-flashx", 0, compact=True)


def test_verification_denies_unknowns_and_stops():
    agent = Mock()
    assert not bench.verify_demo(agent, 0, dict(ok=False))
    assert not bench.verify_demo(agent, 8, dict(ok=True))
    agent.run_task.assert_not_called()


def test_verification_is_local_and_literal(monkeypatch):
    monkeypatch.setattr(bench, "check", lambda: None)
    agent = Mock()
    agent.run_task.return_value = Mock(success=True, model_used="none", response="每周（已选）",
                                      side_effect_replays=0, fallback_triggered=False)
    assert bench.verify_demo(agent, 1, dict(ok=True))
    agent.run_task.assert_called_once_with("网页沙盒演示，选择每周", timeout_s=15, local_only=True,
                                          allow_fallback=False)


def test_duplicate_key_and_extra_actions_rejected():
    delta = {"content": '{"目标":"每周","目标":"停止"}'}
    def stream():
        obj = {"choices": [{"delta": delta, "finish_reason": "stop"}]}
        return BytesIO(b"data: " + json.dumps(obj).encode() + b"\n\ndata: [DONE]\n")
    assert not bench.parse_stream(stream(), time.perf_counter(), "停止")["ok"]
    delta.update(content='{"目标":"停止"}', tool_calls=[{"id":"ignored"}])
    with pytest.raises(ValueError):
        bench.parse_stream(stream(), time.perf_counter(), "停止")


def test_metrics_counts_capacity_errors_and_bad_choices():
    result = bench.metrics([
        dict(ok=True, total_ms=350, first_ms=310, tokens=82, verified_ms=380, dom_ok=True),
        dict(ok=False, http=429, elapsed_ms=1),
        dict(ok=False, total_ms=450, first_ms=360, tokens=90, valid=True, stop_requested=True, chose_stop=False),
    ])
    assert result["attempted"] == 3 and result["correct"] == result["verified"] == 1
    assert result["completed"] == 2 and result["total_ms"]["median"] == 400
    assert result["measured_tokens"] == 172 and result["wrong_actions"] == 1


def test_busy_breaker_advances_without_retry(monkeypatch, tmp_path):
    from unittest.mock import MagicMock
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 429
    response.getheader.return_value = None
    response.read.return_value = b'{"error":{"code":"1305"}}'
    monkeypatch.setattr(bench.http.client, "HTTPSConnection", lambda *a, **kw: connection)
    monkeypatch.setattr(bench, "check", lambda: None)
    tick = iter(range(0, 999, 31))
    monkeypatch.setattr(bench.time, "monotonic", lambda: next(tick))
    rows = bench.run("zhipu", "fake", free_confirmed=True, path=tmp_path / "busy.jsonl", trials=12)
    assert [r["case"] for r in rows] == [0, 1, 2]
    assert connection.request.call_count == 3
    assert len({call.args[2] for call in connection.request.call_args_list}) == 3


def test_field_commands_do_not_launder_extra_request():
    with pytest.raises(dom.Denied):
        dom.parse("网页沙盒演示，提醒频率改成每周后立即发送邮件")
