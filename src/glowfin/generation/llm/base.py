"""LLM client interface.

Every backend (Groq, OpenAI, any OpenAI-compatible server, Anthropic, Ollama) implements
:class:`BaseLLMClient` so the rest of the system depends only on this one async streaming
contract and never on a specific SDK. Streaming is the primitive because answers are verified and
forwarded sentence by sentence as they arrive.

Every client also keeps a token :class:`Usage` tally (prompt, cached prompt and completion tokens
per call), so each answer can report what it cost and the daily budget can be enforced.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# A chat message in the provider-neutral ``{"role": ..., "content": ...}`` shape.
Message = dict[str, str]


@dataclass
class Usage:
    """Tokens spent on LLM calls. ``cached_tokens`` is the part of ``prompt_tokens`` the
    provider served from its prompt cache (cheaper, and on Groq not counted against limits)."""

    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def billed_tokens(self) -> int:
        """Tokens that count against rate limits: everything except cached prompt tokens."""
        return self.total_tokens - self.cached_tokens

    def add(self, other: Usage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.cached_tokens += other.cached_tokens
        self.completion_tokens += other.completion_tokens
        self.calls += other.calls

    def as_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "calls": self.calls,
        }


class OllamaStreamError(RuntimeError):
    """An error reported by Ollama after the HTTP stream opened."""


class BaseLLMClient(ABC):
    """Abstract async chat client. Subclasses implement :meth:`stream`."""

    def __init__(self, model: str) -> None:
        self.model = model
        # Reasoning effort hint ("low" / "medium" / "high") for models that support it. Callers
        # doing narrow, high-volume work (drift detection) set "low" to save tokens; backends
        # whose models don't take the hint ignore it.
        self.effort: str | None = None
        # Sampling temperature for callers that want the same answer to the same question
        # (drift verdicts: 0). None keeps the provider's default; a backend whose model rejects
        # the setting drops it.
        self.temperature: float | None = None
        # Tokens spent by this client so far (all calls), and by its most recent call.
        self.usage = Usage()
        self.last_usage = Usage()
        self.stop_reason: str | None = None
        # Set when the client had to change course (for example switched to the fallback model
        # because the daily quota ran out); the caller shows it to the user.
        self.notice: str | None = None

    @abstractmethod
    def stream(self, messages: list[Message], system: str | None = None) -> AsyncIterator[str]:
        """Yield response text tokens for ``messages`` (optionally with a ``system`` prompt)."""
        raise NotImplementedError

    async def complete(self, messages: list[Message], system: str | None = None) -> str:
        """Convenience: consume :meth:`stream` and return the full response string."""
        return "".join([token async for token in self.stream(messages, system)])

    def record_usage(self, prompt: int, completion: int, cached: int = 0) -> None:
        """Record one call's token counts (backends call this when the response ends)."""
        self.last_usage = Usage(prompt, cached, completion, calls=1)
        self.usage.add(self.last_usage)
