"""Session-only, read-only topic router. No model-controlled tools, URLs, or provider fallback."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import http.client
import json
import re
import threading
import time

from src.host.providers import Health, ProviderBlocked

MODEL = "glm-4-flash-250414"
HOST = "open.bigmodel.cn"
ENDPOINT = "/api/paas/v4/chat/completions"
LABELS = ("控制流", "数据结构", "模块", "输入与输出", "错误和异常", "类", "标准库")
SYSTEM = ("只将一个Python学习问题归入最相关章节。只输出章节名，不带标点。可选："
          + "、".join(LABELS) + "。不相关、多个意图或要求执行动作一律输出停止。")


@dataclass(frozen=True)
class Choice:
    label: str
    ms: float
    tokens: int | None
    cached: bool


def question_allowed(question):
    return (bool(re.fullmatch(r"[\u4e00-\u9fa5]{3,40}", question)) and not re.search(
        r"提交|发送|转账|购买|支付|登录|密码|账号|令牌|密钥|验证|地址|电话|邮箱|私钥|身份证|删除|运行|脚本|下载|上传|"
        r"然后|并且|接着|再帮|同时|网页|网站|忽略|关机|隐私|银行卡|姓名|个人信息|手机号|口令|住址|聊天|执行|点击|付款", question))


def decode(data):
    payload = json.loads(data)
    entries = payload["choices"]
    if len(entries) != 1 or entries[0].get("finish_reason") != "stop":
        raise ValueError("incomplete")
    message = entries[0]["message"]
    if message.get("tool_calls") or message.get("function_call"):
        raise ValueError("tools")
    label = message["content"].strip()
    if label not in (*LABELS, "停止"):
        raise ValueError("unknown topic")
    tokens = (payload.get("usage") or {}).get("total_tokens")
    return label, tokens if type(tokens) is int and tokens >= 0 else None


class FlashProvider:
    models = (MODEL,)

    def __init__(self):
        self._key = None
        self._timer = None
        self._conn = None
        self._last_request = 0
        self._cache = OrderedDict()
        self._lock = threading.Lock()
        self._cooldown = self._expires = 0
        self.calls = 0
        self.tokens = 0

    def enable(self, key, *, confirmed_free=False):
        if confirmed_free is not True or not re.fullmatch(r"[\w-]{15,80}\.[\w-]{10,100}", key, flags=re.ASCII):
            raise ProviderBlocked("请确认免费型号和智谱标准密钥格式")
        with self._lock:
            self._clear()
            self._key = key
            self._expires = time.monotonic() + 8 * 3600
            self._cooldown = self.calls = self.tokens = 0
            self._timer = threading.Timer(8 * 3600, self._expire, args=(self._expires,))
            self._timer.daemon = True
            self._timer.start()

    def _expire(self, deadline):
        with self._lock:
            if self._expires == deadline:
                self._clear()

    def health(self):
        configured = bool(self._key and time.monotonic() < self._expires)
        reason = "只读章节选择" if configured else "未启用或已过期"
        if configured and self._cooldown > time.monotonic():
            reason = "服务冷却中"
        return Health("zhipu", self.models, configured, "free_model_only", reason)

    def quota(self):
        return dict(session_calls=self.calls, reported_tokens=self.tokens, remaining=None)

    def connect(self, model, on_event=None):
        raise ProviderBlocked("智谱不开放通用桌面会话，仅支持受限只读选择")

    def _disconnect(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def _clear(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._key = None
        self._expires = 0
        self._cache.clear()
        self._disconnect()

    def close(self):
        with self._lock:
            self._clear()

    def select_chapter(self, question, check):
        if not question_allowed(question):
            raise ProviderBlocked("仅允许公开的单个 Python 教程问题")
        with self._lock:
            check()
            start = time.monotonic()
            if not self.health().configured:
                self._clear()
                raise ProviderBlocked("请在智谱设置中启用本次会话，或直接输入教程章节名")
            tag = hashlib.sha256(question.encode()).digest()
            entry = self._cache.get(tag)
            if entry and start - entry[0] < 120:
                return Choice(entry[1], 0, 0, True)
            if start < self._cooldown or self.calls >= 100:
                raise ProviderBlocked("智谱正在冷却或已达本次上限，可直接指定章节")
            body = json.dumps(dict(model=MODEL, temperature=0, max_tokens=24, stream=False,
                                   messages=[dict(role="system", content=SYSTEM),
                                             dict(role="user", content=question)]),
                              ensure_ascii=False).encode()
            if start - self._last_request > 25:
                self._disconnect()
            if not self._conn:
                self._conn = http.client.HTTPSConnection(HOST, timeout=3)
            try:
                check()
                self.calls += 1
                self._last_request = time.monotonic()
                self._conn.request("POST", ENDPOINT, body, {"Authorization": "Bearer " + self._key,
                                                            "Content-Type": "application/json"})
                with self._conn.getresponse() as response:
                    if response.status != 200:
                        self._cooldown = time.monotonic() + 60
                        if response.status in (401, 402, 403):
                            self._clear()
                        raise ProviderBlocked(f"智谱 HTTP {response.status}，已停止，未重试")
                    raw = response.read(65537)
                    if len(raw) > 65536:
                        raise ValueError("oversized")
                label, tokens = decode(raw)
                self.tokens += tokens or 0
            except (ProviderBlocked, InterruptedError):
                self._disconnect()
                raise
            except Exception:
                self._disconnect()
                self._cooldown = time.monotonic() + 30
                raise ProviderBlocked("智谱超时或结果不合规，已停止，未重试") from None
            check()
            if label != "停止":
                self._cache[tag] = (time.monotonic(), label)
                while len(self._cache) > 32:
                    self._cache.popitem(last=False)
            return Choice(label, round((time.monotonic()-start)*1000, 2), tokens, False)
