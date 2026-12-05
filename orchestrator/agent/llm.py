"""Слой модели за интерфейсом: провайдер меняется в .env (LLM_PROVIDER), остальной код не меняется.

openai    — любой OpenAI-совместимый API (wellflow, GLM, DeepSeek, OpenRouter, Qwen…)
anthropic — модели Claude через официальный SDK Anthropic (напрямую или через посредника с форматом Anthropic)

Сессия = одно событие случая: step() даёт ответ модели, add_results() возвращает ей результаты инструментов.
"""
import json
import logging
from dataclasses import dataclass, field

from .settings import LLM_API_KEY, LLM_AUTH, LLM_BASE_URL, LLM_CFG, LLM_MODEL, env

log = logging.getLogger("llm")
PROVIDER = env("LLM_PROVIDER", LLM_CFG.get("provider", "openai"))


class LLMError(Exception):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Reply:
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    refused: bool = False


# ---------------- OpenAI-совместимый ----------------
class OpenAISession:
    def __init__(self, llm, system: str, user: str, tools: list[dict] | None):
        self.llm = llm
        self.messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        self.tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                         "parameters": t["schema"]}} for t in tools or []]

    async def step(self) -> Reply:
        import openai
        kwargs = dict(model=self.llm.model, messages=self.messages, max_tokens=int(LLM_CFG.get("max_tokens", 4000)))
        if self.tools:
            kwargs["tools"] = self.tools
            kwargs["tool_choice"] = "auto"
        if LLM_CFG.get("extra_body"):
            kwargs["extra_body"] = LLM_CFG["extra_body"]
        try:
            resp = await self.llm.client.chat.completions.create(**kwargs)
        except openai.APIError as e:
            raise LLMError(f"{type(e).__name__}: {e}") from e
        choice = resp.choices[0]
        msg = choice.message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_invalid_json": tc.function.arguments}
            calls.append(ToolCall(tc.id, tc.function.name, args))
        assistant = {"role": "assistant", "content": msg.content or ""}
        extra = getattr(msg, "model_extra", None) or {}
        if extra.get("reasoning_content"):  # рассуждающие модели просят вернуть рассуждение вместе с вызовами
            assistant["reasoning_content"] = extra["reasoning_content"]
        if msg.tool_calls:
            assistant["tool_calls"] = [{"id": tc.id, "type": "function",
                                        "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                                       for tc in msg.tool_calls]
        self.messages.append(assistant)
        return Reply(text=(msg.content or "").strip(), calls=calls, refused=choice.finish_reason == "content_filter")

    def add_results(self, results: list[tuple[str, str, bool]]) -> None:
        for call_id, content, is_error in results:
            self.messages.append({"role": "tool", "tool_call_id": call_id,
                                  "content": ("ОШИБКА: " if is_error and not content.startswith(("ОШИБКА", "ОТКАЗ")) else "") + content})


class OpenAILLM:
    def __init__(self, model: str, key: str, base_url: str | None):
        from openai import AsyncOpenAI
        self.model = model
        self.client = AsyncOpenAI(api_key=key, base_url=base_url or None, timeout=60, max_retries=2)

    def session(self, system: str, user: str, tools: list[dict] | None) -> OpenAISession:
        return OpenAISession(self, system, user, tools)


# ---------------- Anthropic (Claude) ----------------
class AnthropicSession:
    def __init__(self, llm, system: str, user: str, tools: list[dict] | None):
        self.llm = llm
        self.system = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        self.messages = [{"role": "user", "content": user}]
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"], "strict": True}
                      for t in tools or []]

    async def step(self) -> Reply:
        import anthropic
        kwargs = dict(model=self.llm.model, max_tokens=16000, system=self.system, messages=self.messages,
                      output_config={"effort": LLM_CFG.get("effort", "low")})
        if self.llm.thinking:  # Sonnet 5.5: between_tools выключает рассуждения — ответ в разы быстрее
            kwargs["thinking"] = {"type": self.llm.thinking}
        if self.tools:
            kwargs["tools"] = self.tools
        try:
            if self.llm.fallbacks:
                try:
                    resp = await self.llm.client.beta.messages.create(
                        **kwargs, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
                except anthropic.BadRequestError as e:  # посредник может не поддерживать fallbacks
                    log.warning("fallbacks отключены: %s", e)
                    self.llm.fallbacks = False
                    resp = await self.llm.client.messages.create(**kwargs)
            else:
                resp = await self.llm.client.messages.create(**kwargs)
        except anthropic.APIError as e:
            raise LLMError(f"{type(e).__name__}: {e}") from e
        if resp.stop_reason == "refusal":
            return Reply(refused=True)
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        if calls:
            self.messages.append({"role": "assistant", "content": resp.content})
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return Reply(text=text, calls=calls if resp.stop_reason == "tool_use" else [])

    def add_results(self, results: list[tuple[str, str, bool]]) -> None:
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": cid, "content": content, "is_error": err} for cid, content, err in results]})


class AnthropicLLM:
    def __init__(self, model: str, key: str, base_url: str | None, auth_style: str = LLM_AUTH):
        import anthropic
        self.model = model
        auth = {"auth_token": key} if auth_style == "bearer" else {"api_key": key}
        self.client = anthropic.AsyncAnthropic(base_url=base_url or None, timeout=60, **auth)
        self.thinking = LLM_CFG.get("thinking") if model == "claude-sonnet-5-5" else None
        # с between_tools запасная модель не примет тот же запрос, поэтому fallbacks не включаем
        self.fallbacks = bool(LLM_CFG.get("fallbacks", True)) and model.startswith("claude-") and not self.thinking

    def session(self, system: str, user: str, tools: list[dict] | None) -> AnthropicSession:
        return AnthropicSession(self, system, user, tools)


def make_llm(provider: str | None = None, model: str | None = None, key: str | None = None,
             base_url: str | None = None):
    key = key or LLM_API_KEY
    if not key:
        return None
    provider, model = provider or PROVIDER, model or LLM_MODEL
    base_url = base_url if base_url is not None else LLM_BASE_URL
    if provider == "anthropic":  # SDK Anthropic сам добавляет /v1/messages — адрес нужен без /v1
        return AnthropicLLM(model, key, (base_url or "").removesuffix("/").removesuffix("/v1") or None)
    return OpenAILLM(model, key, base_url)
