"""OpenAI-compatible chat clients.

:class:`OpenAIClient` talks to any OpenAI-compatible Chat Completions endpoint: OpenAI itself,
Groq, OpenRouter, Gemini's OpenAI endpoint, LM Studio, vLLM, llama.cpp and others.
:class:`GroqClient` is the same client pointed at Groq's free hosted inference with its
reasoning settings applied, which is why Groq can be the default backend without a second SDK.

Token usage is read from the last streamed chunk (``stream_options.include_usage``), including
the prompt tokens served from the provider's cache. When a provider reports that the *daily*
quota is used up, the client switches once to a configured fallback model (Groq gives each model
its own quota) and leaves a notice for the caller to show.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, cast

import openai

from glowfin.generation.llm.base import BaseLLMClient, Message
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from openai import AsyncStream
    from openai.types.chat import ChatCompletionChunk

logger = get_logger("generation.llm.openai")

DEFAULT_MAX_TOKENS = 2048
# A 429 that names a daily limit ("tokens per day (TPD)", "requests per day") won't clear by
# waiting a minute; a per-minute one will (and the SDK already retries those).
_DAILY_LIMIT_RE = re.compile(r"per[\s_-]?day|\bTPD\b|\bRPD\b|daily", re.IGNORECASE)


def supports_reasoning_effort(model: str) -> bool:
    """Whether ``model`` accepts the ``reasoning_effort`` parameter (others reject it)."""
    name = model.lower().rsplit("/", 1)[-1]
    return name.startswith(("gpt-oss", "o1", "o3", "o4", "gpt-5", "gemini-"))


def takes_temperature(model: str) -> bool:
    """Whether ``model`` accepts a temperature (OpenAI's reasoning models only take their
    default)."""
    name = model.lower().rsplit("/", 1)[-1]
    return not name.startswith(("o1", "o3", "o4", "gpt-5"))


def is_daily_limit(exc: Exception) -> bool:
    """Whether ``exc`` is a rate-limit error for a daily (not per-minute) quota."""
    return getattr(exc, "status_code", None) == 429 and bool(_DAILY_LIMIT_RE.search(str(exc)))


class OpenAIClient(BaseLLMClient):
    """Streaming client for OpenAI's (or any compatible) Chat Completions API.

    Args:
        api_key: Provider API key (local servers accept any non-empty string).
        model: Model id.
        base_url: Endpoint (``None`` for OpenAI itself).
        max_tokens: Cap on generated tokens, reasoning included.
        max_retries: SDK retries on 429/5xx, honouring the provider's ``retry-after``.
        fallback_model: Model to switch to once if the daily quota for ``model`` runs out.
        legacy_params: Send ``max_tokens`` instead of ``max_completion_tokens`` (what most
            OpenAI-compatible servers accept).
    """

    # Extra request fields this provider wants for reasoning models (Groq hides the reasoning
    # text so it isn't streamed back).
    reasoning_extras: dict[str, Any] = {}

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        max_retries: int = 2,
        fallback_model: str | None = None,
        legacy_params: bool = False,
    ) -> None:
        super().__init__(model)
        self.max_tokens = max_tokens
        self.fallback_model = fallback_model or None
        self.legacy_params = legacy_params
        # Ask for token usage in the stream until a server says it doesn't support that.
        self.stream_usage = True
        self._client = openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, max_retries=max_retries
        )

    def _request(self, messages: list[Message], system: str | None) -> dict[str, Any]:
        payload: list[Message] = list(messages)
        if system:
            payload = [{"role": "system", "content": system}, *payload]
        request: dict[str, Any] = {"model": self.model, "messages": payload, "stream": True}
        extra: dict[str, Any] = {}
        if supports_reasoning_effort(self.model):
            if self.effort:
                extra["reasoning_effort"] = self.effort
            extra.update(self.reasoning_extras)
        if self.legacy_params:
            request["max_tokens"] = self.max_tokens
        else:
            request["max_completion_tokens"] = self.max_tokens
        if self.stream_usage:
            request["stream_options"] = {"include_usage": True}
        if self.temperature is not None and takes_temperature(self.model):
            request["temperature"] = self.temperature
        if extra:
            request["extra_body"] = extra
        return request

    async def _create(self, messages: list[Message], system: str | None) -> Any:
        try:
            return await self._client.chat.completions.create(**self._request(messages, system))
        except openai.BadRequestError as exc:
            if self.stream_usage and "stream_options" in str(exc):
                logger.info(
                    "%s doesn't report token usage in streams; continuing without", self.model
                )
                self.stream_usage = False
            elif self.temperature is not None and "temperature" in str(exc):
                logger.info("%s doesn't take a temperature; using its default", self.model)
                self.temperature = None
            else:
                raise
            return await self._client.chat.completions.create(**self._request(messages, system))

    async def stream(
        self, messages: list[Message], system: str | None = None
    ) -> AsyncIterator[str]:
        self.stop_reason = None
        try:
            response = await self._create(messages, system)
        except openai.RateLimitError as exc:
            if not (self.fallback_model and self.fallback_model != self.model):
                raise
            if not is_daily_limit(exc):
                raise
            logger.warning(
                "Daily quota for %s is used up; switching to %s", self.model, self.fallback_model
            )
            self.notice = (
                f"The daily limit for {self.model} is used up, so this answer comes from "
                f"{self.fallback_model}."
            )
            self.model = self.fallback_model
            response = await self._create(messages, system)
        stream = cast("AsyncStream[ChatCompletionChunk]", response)
        prompt = completion = cached = 0
        async for chunk in stream:
            usage = chunk.usage or _groq_usage(chunk)
            if usage is not None:
                prompt = _field(usage, "prompt_tokens")
                completion = _field(usage, "completion_tokens")
                details = _field(usage, "prompt_tokens_details", None)
                cached = _field(details, "cached_tokens") if details is not None else 0
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if reason := getattr(choice, "finish_reason", None):
                self.stop_reason = reason
            delta = choice.delta.content
            if delta:
                yield delta
        self.record_usage(prompt, completion, cached)


def _groq_usage(chunk: Any) -> Any:
    """Groq also reports usage in an ``x_groq`` field on the final chunk."""
    extra = getattr(chunk, "model_extra", None) or {}
    x_groq = extra.get("x_groq") or {}
    return x_groq.get("usage") if isinstance(x_groq, dict) else None


def _field(obj: Any, name: str, default: Any = 0) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        value = obj.get(name, default)
    else:
        value = getattr(obj, name, default)
    return default if value is None else value


class GroqClient(OpenAIClient):
    """OpenAI-compatible client for Groq's free hosted inference (default backend)."""

    BASE_URL = "https://api.groq.com/openai/v1"

    # Free-tier limits are per minute, so a burst (a drift run) needs to wait a few times.
    MAX_RETRIES = 5

    # gpt-oss streams its reasoning unless told not to; the answer doesn't need it.
    reasoning_extras = {"include_reasoning": False}

    def __init__(
        self,
        api_key: str,
        model: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        fallback_model: str | None = None,
    ) -> None:
        super().__init__(
            api_key,
            model,
            base_url=self.BASE_URL,
            max_tokens=max_tokens,
            max_retries=self.MAX_RETRIES,
            fallback_model=fallback_model,
        )
