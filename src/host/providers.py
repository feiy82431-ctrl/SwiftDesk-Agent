"""Provider contracts. An offline descriptor cannot be promoted by a prompt or IPC."""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Protocol
from uuid import UUID

from src.common.paths import AGY_BIN, CONFIG_DIR, MCP_CONFIG_FILE, HCU_EXE
from src.host.agy_session import AgySession, TurnResult, query_agy_usage
from src.host.model_router import SHORT_PILOT_MODEL, LONG_DEFAULT_MODEL, COMPLEX_SELF_HEAL_MODEL


class ModelSession(Protocol):
    on_event: Callable | None

    def send_turn(self, prompt: str, **options: Any) -> TurnResult: ...
    def close(self) -> int: ...


@dataclass(frozen=True)
class Health:
    provider: str
    models: tuple[str, ...]
    configured: bool
    billing: str
    reason: str


class Provider(Protocol):
    models: tuple[str, ...]

    def health(self) -> Health: ...
    def quota(self) -> dict: ...
    def connect(self, model: str, on_event: Callable | None) -> ModelSession: ...


class ProviderBlocked(RuntimeError):
    pass


class GoogleProvider:
    models = (SHORT_PILOT_MODEL, LONG_DEFAULT_MODEL, COMPLEX_SELF_HEAL_MODEL)

    def __init__(self, profile="hcu", runtime=None):
        self.profile, self.runtime = profile, runtime

    def _validate(self, model):
        if self.profile != "hcu" or model not in self.models:
            raise ProviderBlocked("仅允许已验证的 Google 型号和 HCU 配置")
        expected = CONFIG_DIR / "mcp_profile_hcu.json"
        if json.loads(expected.read_text("utf-8-sig")) != json.loads(MCP_CONFIG_FILE.read_text("utf-8-sig")):
            raise ProviderBlocked("引擎配置不匹配，已保留原配置")

    def health(self):
        try:
            self._validate(self.models[0])
            AgySession()._build_cmd()
            ok = AGY_BIN.is_file() and HCU_EXE.is_file()
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            ok = False
        return Health("google", self.models, ok, "subscription_only",
                      "本机配置通过，额度须逐轮复核" if ok else "缺少 CLI、HCU 或受控配置")

    def quota(self):
        info = query_agy_usage(timeout_s=12)
        return {k: info.get(k) for k in ("gemini_5h", "gemini_weekly", "reset_times")}

    def connect(self, model, on_event):
        self._validate(model)
        env = {"SWIFTDESK_UI_RUNTIME_FILE": str(self.runtime)} if self.runtime else {}
        return AgySession(model=model, extra_env=env, on_event=on_event)


class OfflineProvider:
    models = ()
    name = "local"
    reason = "无已验证的本地权重及推理服务"

    def health(self):
        return Health(self.name, self.models, False, "disabled", self.reason)

    def quota(self):
        raise ProviderBlocked(self.reason)

    def connect(self, model, on_event):
        raise ProviderBlocked(self.reason)


class MuseProvider(OfflineProvider):
    name = "muse"
    models = ("muse-ember-1.1", "muse-spark-1.3", "muse-wonder-1.0")
    reason = "未核实 Muse Code 独立订阅及零超额计费，禁止发送请求"

    @classmethod
    def preview(cls, model, session_id=None):
        """Validate a proposed CLI contract locally. No credential discovery or subprocess."""
        if model not in cls.models:
            raise ProviderBlocked("未知 Muse 型号")
        args = ["muse", "exec", "--json", "--model", model, "--max-model-steps", "12",
                "--approval-mode", "untrusted", "--approval-judge", "off",
                "--sandbox-network", "restricted", "--contributor-mode", "off"]
        if session_id is not None:
            args.extend(["--session-id", str(UUID(session_id))])
        return {"argv": args,
                "toolset": ("mcp__sd_core__app_control", "mcp__sd_core__input_chinese_text",
                            "mcp__sd_hcu__AX", "mcp__sd_hcu__GUI"),
                "executable": False}

    @staticmethod
    def inspect_event(line):
        if len(line) > 65536:
            raise ValueError("事件过长")
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError("事件无效")
        # Do not interpret unknown event schemas as evidence of a desktop effect or of success.
        return {"usage_event": obj.get("type") == "run.usage" or obj.get("event") == "run.usage",
                "verified": False}


class LocalProvider(OfflineProvider):
    models = ("Qwen3-VL-2B-Instruct", "SmolVLM2-500M-Video-Instruct")

    @staticmethod
    def classify_reply(reply):
        """Experimental classification only. A local model cannot dispatch actions."""
        if reply not in ("calculator", "office", "unknown"):
            return "unknown"
        return reply


class Registry:
    def __init__(self, *providers: Provider):
        self.providers = providers
        self.by_model = {}
        for provider in providers:
            for model in provider.models:
                if model in self.by_model:
                    raise ValueError("重复模型标识")
                self.by_model[model] = provider

    def resolve(self, model):
        provider = self.by_model.get(model)
        if provider is None:
            raise ProviderBlocked("未注册的模型")
        return provider

    def health(self):
        return [provider.health() for provider in self.providers]


def safe_to_switch(turn, independently_rejected):
    """No attempt to replan across a dispatched tool, timeout or ambiguous delivery."""
    if (turn.tool_calls or turn.ttfa_first_tool_ms is not None
            or turn.ttfa_first_desktop_action_ms is not None or turn.usage_is_partial):
        return False
    return turn.status in ("MODEL_UNAVAILABLE", "NO_CAPACITY") or (
        turn.status == "SUCCESS" and independently_rejected)
