"""Ollama local chat client.

Talks to a local Ollama server's ``/api/chat`` endpoint over HTTP. This is the fully-offline
backend: no API key, no network calls leave the machine. It suits air-gapped use and the
"all data is local" guarantee when a user does not want to send code to a hosted LLM.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx

from glowfin.generation.llm.base import BaseLLMClient, Message, OllamaStreamError
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = get_logger("generation.llm.ollama")


class OllamaError(RuntimeError):
    """Ollama answered with an error status. It keeps ``status_code`` (and Ollama's own reason
    as the message) so ``friendly_llm_error`` can tell a missing model from an outage."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _reason(body: bytes) -> str:
    """The ``error`` text of an Ollama error reply, or the reply itself if it isn't JSON."""
    text = body.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])
    return text


class OllamaClient(BaseLLMClient):
    """Streaming client for a local Ollama server."""

    def __init__(self, base_url: str, model: str) -> None:
        super().__init__(model)
        self.base_url = base_url.rstrip("/")

    async def stream(
        self, messages: list[Message], system: str | None = None
    ) -> AsyncIterator[str]:
        self.stop_reason = None
        payload: list[Message] = list(messages)
        if system:
            payload = [{"role": "system", "content": system}, *payload]
        body: dict[str, Any] = {"model": self.model, "messages": payload, "stream": True}
        if self.temperature is not None:
            body["options"] = {"temperature": self.temperature}
        async with (
            httpx.AsyncClient(timeout=None) as client,
            client.stream("POST", f"{self.base_url}/api/chat", json=body) as response,
        ):
            if response.is_error:
                reason = _reason(await response.aread())
                raise OllamaError(reason or response.reason_phrase, response.status_code)
            async for line in response.aiter_lines():
                if not line.strip():
                    continue
                data = json.loads(line)
                if data.get("error"):
                    raise OllamaStreamError(str(data["error"]))
                token = data.get("message", {}).get("content")
                if token:
                    yield token
                if data.get("done"):
                    self.stop_reason = data.get("done_reason")
                    self.record_usage(
                        int(data.get("prompt_eval_count") or 0), int(data.get("eval_count") or 0)
                    )
                    break
