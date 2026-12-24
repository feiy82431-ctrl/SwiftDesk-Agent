"""One-shot local Mandarin dictation. No keyboard injection, files, task submission or network."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
import unicodedata

from src.safety.desktop_guard import check_desktop_input_safe
from src.safety.kill_switch import is_kill_switch_active
from src.safety.resources import available_mb, MIN_AVAILABLE_MB


def root_hwnd(widget: int) -> int:
    ancestor = ctypes.WinDLL("user32").GetAncestor
    ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
    ancestor.restype = wintypes.HWND
    return int(ancestor(widget, 2) or 0)  # GA_ROOT on Tk's child window


def guard(hwnd: int) -> str:
    if is_kill_switch_active():
        return "急停已触发"
    if available_mb() < MIN_AVAILABLE_MB:
        return "可用内存不足"
    if not hwnd or not check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True, include_title=False).allowed:
        return "窗口失焦或桌面已锁定"
    return ""


def clean_text(value: str) -> str:
    value = value.strip()
    if len(value) > 1024 or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value):
        return ""
    return value


class _Phrase:
    started = False
    done = False
    text = ""
    error = ""

    def StartStream(self, *_):
        self.started = True

    def EndStream(self, *_):
        self.done = True

    def FalseRecognition(self, *_):
        self.done = True

    def Recognition(self, *args):
        if self.done:
            return
        self.done = True
        try:
            self.text = clean_text(args[-1].PhraseInfo.GetText())
        except Exception:
            self.error = "听写结果无效，请重试"


def _recognize(stop, blocked, report):
    """Bind the default Windows audio input only on the dedicated, foreground-gated STA."""
    import comtypes.client as client

    if reason := ("已取消" if stop.is_set() else blocked()):
        return "", reason
    engine = client.CreateObject("SAPI.SpInprocRecognizer")
    from comtypes.gen import SpeechLib as sapi
    engine.State = sapi.SRSInactive
    tokens = engine.GetRecognizers("Language=804")
    token = next((tokens.Item(i) for i in range(tokens.Count)
                  if tokens.Item(i).Id.casefold().endswith(r"\ms-2052-80-desk")), None)
    if not token:
        return "", "未找到受支持的 Windows 简体中文语音引擎，可继续打字"
    engine.Recognizer = token
    if (not engine.SetPropertyNumber("AdaptationOn", 0)
            or tuple(engine.GetPropertyNumber("AdaptationOn")) != (0, True)):
        return "", "无法关闭语音自适应，已停止听写"
    ctx = engine.CreateRecoContext()
    ctx.EventInterests = (sapi.SREStreamStart | sapi.SREStreamEnd | sapi.SRERecognition |
                          sapi.SREFalseRecognition)
    grammar = ctx.CreateGrammar()
    grammar.DictationLoad()
    phrase = _Phrase()
    conn = client.GetEvents(ctx, phrase, interface=sapi._ISpeechRecoContextEvents)
    try:
        if reason := ("已取消" if stop.is_set() else blocked()):
            return "", reason
        try:
            source = client.CreateObject("SAPI.SpMMAudioIn")
            engine.AudioInputStream = source
            grammar.DictationSetState(sapi.SGDSActiveWithAutoPause)
            if reason := ("已取消" if stop.is_set() else blocked()):
                return "", reason
            engine.State = sapi.SRSActive
        except Exception:
            return "", "无法打开麦克风，请检查设备和 Windows 麦克风权限"
        deadline = time.monotonic() + 15
        notified = False
        msg = wintypes.MSG()
        user = ctypes.windll.user32
        while not phrase.done:
            if stop.is_set():
                return "", "已取消"
            reason = blocked()
            if reason:
                return "", reason
            if time.monotonic() >= deadline:
                return "", "听写超时，请说一句简短的指令"
            # SAPI posts window messages to this STA. Never pump messages on Tk's thread.
            for _ in range(32):
                if not user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    break
                user.TranslateMessage(ctypes.byref(msg))
                user.DispatchMessageW(ctypes.byref(msg))
                if phrase.done:
                    break
            if phrase.started and not notified:
                report()
                notified = True
            if not phrase.done:
                user.MsgWaitForMultipleObjects(0, None, False, 20, 0x04FF)
        if reason := ("已取消" if stop.is_set() else blocked()):
            return "", reason
        return phrase.text, phrase.error or ("" if phrase.text else "没有听清，请重试")
    finally:
        try:
            engine.State = sapi.SRSInactiveWithPurge
        finally:
            conn.disconnect()


def listen(stop, blocked, report):
    """Release all COM objects in the worker before returning the result to Tk."""
    try:
        import comtypes
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        try:
            return _recognize(stop, blocked, report)
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return "", "本机语音引擎不可用，请检查简体中文语音组件或改用键盘"
