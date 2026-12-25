"""Offline checks only. No account, network, desktop focus or user pages."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from src.host import zhipu_flash as flash
from src.host.providers import ProviderBlocked
from src.orchestrator import SwiftDeskOrchestrator
from src.skills import public_web as web, browser_dom
from src.safety.desktop_guard import override_desktop_probe_for_test

DUMMY = "a" * 24 + "." + "b" * 12


def mock_flash(monkeypatch, answer="数据结构", status=200):
    connect = MagicMock()
    response = connect.return_value.getresponse.return_value.__enter__.return_value
    response.status = status
    response.read.return_value = json.dumps({
        "choices": [{"finish_reason": "stop", "message": {"content": answer}}],
        "usage": {"total_tokens": 71}
    }).encode()
    monkeypatch.setattr(flash.http.client, "HTTPSConnection", connect)
    return connect


def test_activation_is_explicit_and_resets_cache(monkeypatch):
    provider = flash.FlashProvider()
    connect = mock_flash(monkeypatch)
    question = "如何遍历一个列表"
    with pytest.raises(ProviderBlocked):
        provider.enable(DUMMY)
    with pytest.raises(ProviderBlocked):
        provider.select_chapter(question, lambda: None)
    assert not provider.health().configured
    connect.assert_not_called()
    provider.enable(DUMMY, confirmed_free=True)
    first = provider.select_chapter(question, lambda: None)
    assert first.label == "数据结构" and first.tokens == 71
    cached = provider.select_chapter(question, lambda: None)
    assert cached.cached and cached.tokens == 0
    connect.assert_called_once_with("open.bigmodel.cn", timeout=3)
    req = connect.return_value.request
    assert req.call_count == 1
    method, path, body, headers = req.call_args.args
    assert method == "POST" and path == "/api/paas/v4/chat/completions"
    assert headers["Authorization"] == "Bearer " + DUMMY
    assert DUMMY not in body.decode() and question not in repr(provider._cache)
    content = json.loads(body)
    assert content["model"] == "glm-4-flash-250414" and "tools" not in content
    assert provider.quota()["reported_tokens"] == 71
    provider.close()
    assert not provider._cache and not provider.health().configured
    assert provider._key is None


@pytest.mark.parametrize("answer", ["https://example.org", "数据结构，点击提交", "模块\n数据结构", ""])
def test_unknown_output_denied(monkeypatch, answer):
    mock_flash(monkeypatch, answer)
    p = flash.FlashProvider()
    p.enable(DUMMY, confirmed_free=True)
    with pytest.raises(ProviderBlocked):
        p.select_chapter("如何处理报错", lambda: None)
    assert not p._cache
    p.close()


@pytest.mark.parametrize("status", [301, 401, 402, 403, 429, 500])
def test_no_replay_or_redirect(monkeypatch, status):
    conn = mock_flash(monkeypatch, status=status)
    p = flash.FlashProvider()
    p.enable(DUMMY, confirmed_free=True)
    for _ in range(2):
        with pytest.raises(ProviderBlocked):
            p.select_chapter("如何使用字典", lambda: None)
    assert conn.return_value.request.call_count == 1
    p.close()


@pytest.mark.parametrize("body", [
    "测试表单，提交", "测试表单，勾选默认复选框，再删除", "测试表单，下拉选四", "打开https://example.org",
    "Python 帮我输入验证码", "Python 捕获报错然后发送邮件", "Python 密码是什么", "Python abc123",
    "Python 讨论我的银行卡", "Python 如何运行脚本", "Python 教程，类，登录",
])
def test_no_untrusted_side_effects(body):
    with pytest.raises(web.Denied):
        web.parse("网页助手，" + body)


@pytest.mark.parametrize("changed", [
    dict(url=web.FORM+"?submit"), dict(method="POST"), dict(redirected_from=object()),
    dict(resource_type="script"), dict(frame="subframe"), dict(url="http://localhost"),
])
def test_main_document_only(changed):
    request = SimpleNamespace(url=web.FORM, method="GET", resource_type="document", frame="top",
                              is_navigation_request=lambda: True, redirected_from=None)
    page = SimpleNamespace(main_frame="top")
    assert web.allowed_request(request, page, web.FORM)
    vars(request).update(changed)
    assert not web.allowed_request(request, page, web.FORM)
    assert not web.allowed_request(request, page, None)


def test_auto_routes_obey_local_and_mode(monkeypatch):
    google = Mock(side_effect=AssertionError("must not invoke Google"))
    conn = mock_flash(monkeypatch)
    fake = Mock(return_value=SimpleNamespace(success=True, extracted_result="ok"))
    monkeypatch.setattr(browser_dom, "execute", fake)
    monkeypatch.setattr(browser_dom, "safe", lambda: True)
    monkeypatch.setattr(browser_dom, "available_mb", lambda: 1800)
    worker = Mock()
    monkeypatch.setattr(browser_dom, "DomSession", lambda: worker)
    with override_desktop_probe_for_test(lambda: dict(locked=False, fg_proc="test.exe", fg_hwnd_int=8)):
        agent = SwiftDeskOrchestrator(start_kill_switch=False, session_factory=google)
        try:
            question = "网页助手，Python 如何使用字典"
            assert not agent.run_task(question, mode="flash").success
            agent.flash.enable(DUMMY, confirmed_free=True)
            assert not agent.run_task(question, local_only=True).success
            assert not agent.run_task(question, mode="long_default").success
            assert not agent.run_task("网页助手，未知", allow_l0=False).success
            assert not agent.run_task("无法匹配其他类型", mode="flash").success
            assert agent.run_task("网页助手，打开 Python 教程的数据结构").success
            conn.assert_not_called()
            result = agent.run_task(question)
            assert result.success and result.model_used == flash.MODEL
            assert fake.call_args.kwargs["public_task"] == ("docs", "数据结构")
            assert result.meta["flash_tokens"] == 71
            worker.submit.assert_called_once()
            assert worker.submit.call_args.args[0] == (None, "prepare", None)
            worker.wait.assert_called_once_with(worker.submit.return_value)
            worker.live.is_set.return_value = True
            assert agent.run_task(question, mode="flash").meta["cached"]
            worker.submit.assert_called_once()
            worker.live.is_set.return_value = False
            assert agent.run_task(question, mode="flash").meta["cached"]
            assert worker.submit.call_count == 2
            assert conn.return_value.request.call_count == 1
            google.assert_not_called()
        finally:
            agent.close()



def test_expiry_and_session_isolation(monkeypatch):
    mock_flash(monkeypatch)
    provider = flash.FlashProvider()
    provider.enable(DUMMY, confirmed_free=True)
    provider.select_chapter("如何遍历集合", lambda: None)
    old = provider._expires
    provider.enable(DUMMY, confirmed_free=True)
    provider._expire(old - 1)
    assert provider.health().configured and not provider._cache
    provider._expire(provider._expires)
    assert provider._key is None and not provider._cache and provider._conn is None


def test_cancel_after_response_drops_choice(monkeypatch):
    mock_flash(monkeypatch)
    provider = flash.FlashProvider()
    provider.enable(DUMMY, confirmed_free=True)
    check = Mock(side_effect=[None, None, InterruptedError()])
    with pytest.raises(InterruptedError):
        provider.select_chapter("怎样遍历列表", check)
    assert not provider._cache
    provider.close()


def test_publication_gate_refuses_unexpected_documents():
    gate = web.PublicGate()
    route = Mock()
    gate(route)
    route.abort.assert_called_once()
    route.fetch.assert_not_called()
    page = SimpleNamespace(main_frame="top")
    route.request = SimpleNamespace(method="GET", resource_type="document", frame="top", redirected_from=None,
                                    is_navigation_request=lambda: True, url=web.INDEX)
    gate.expected = web.INDEX
    gate.page, gate.check = page, lambda: None
    route.fetch.return_value.status = 302
    gate(route)
    route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=6500)
    gate(route)
    assert route.fetch.call_count == 1 and route.abort.call_count == 3
    route.fulfill.assert_not_called()


def test_cache_requires_verified_local_output(monkeypatch):
    p = flash.FlashProvider()
    assert set(flash.LABELS) == set(web.CHAPTERS)
    with pytest.raises(ProviderBlocked):
        p.connect(flash.MODEL)
    for topic in web.CHAPTERS:
        assert web.parse("网页助手，打开 Python 教程的" + topic) == ("docs", topic)


def test_edge_cleanup_retries_only_transient_locks(monkeypatch):
    from src.skills import edge_reader
    factory = Mock()
    tmp = factory.return_value
    monkeypatch.setattr(edge_reader.tempfile, "TemporaryDirectory", factory)
    pause = Mock()
    monkeypatch.setattr(edge_reader.time, "sleep", pause)
    err = PermissionError("file in use")
    err.winerror = 32
    tmp.cleanup.side_effect = [err, None, OSError("other failure")]
    with edge_reader._temporary_profile() as path:
        assert path == tmp.name
    assert tmp.cleanup.call_count == 2
    pause.assert_called_once_with(.05)
    with pytest.raises(OSError, match="other failure"):
        with edge_reader._temporary_profile():
            pass
    assert tmp.cleanup.call_count == 3
