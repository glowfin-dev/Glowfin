"""LLM client backends: base interface plus Groq, OpenAI, Anthropic, and Ollama clients.

Each provider SDK is imported only when its backend is actually created: the Anthropic SDK
alone costs most of a second to import, which every command used to pay even on Groq.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from glowfin.config import Config, get_config, refused_endpoint
from glowfin.generation.llm.base import BaseLLMClient, Message

if TYPE_CHECKING:
    from pydantic import SecretStr

    from glowfin.generation.llm.anthropic import AnthropicClient
    from glowfin.generation.llm.ollama import OllamaClient
    from glowfin.generation.llm.openai import GroqClient, OpenAIClient

_LAZY_CLIENTS = {
    "AnthropicClient": "glowfin.generation.llm.anthropic",
    "GroqClient": "glowfin.generation.llm.openai",
    "OpenAIClient": "glowfin.generation.llm.openai",
    "OllamaClient": "glowfin.generation.llm.ollama",
}


def __getattr__(name: str) -> Any:
    """Import a client class on first access (``from glowfin.generation.llm import GroqClient``)."""
    module = _LAZY_CLIENTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(module), name)


__all__ = [
    "AnthropicClient",
    "BaseLLMClient",
    "EndpointNotAllowedError",
    "GroqClient",
    "Message",
    "OllamaClient",
    "OpenAIClient",
    "create_llm_client",
]


def _require(secret: SecretStr | None, env_var: str) -> str:
    value = secret.get_secret_value() if secret is not None else ""
    if not value.strip():
        raise ValueError(f"{env_var} is not set; required for the selected LLM backend")
    return value


# Groq gives every model its own daily quota, so the smaller gpt-oss can take over for the day.
_GROQ_FALLBACK = "openai/gpt-oss-20b"


class EndpointNotAllowedError(ValueError):
    """A project's file sets an address the user hasn't allowed. The message is user-facing."""


def create_llm_client(config: Config | None = None) -> BaseLLMClient:
    """Build the LLM client for the configured ``generation.llm_backend``.

    Raises :class:`ValueError` if the chosen backend needs an API key that is not configured, and
    :class:`EndpointNotAllowedError` if a project's file chose an address the user hasn't allowed.
    """
    config = config or get_config()
    refused = refused_endpoint(config)
    if refused is not None:
        raise EndpointNotAllowedError(" ".join(refused))
    gen = config.generation
    backend = gen.llm_backend
    client: BaseLLMClient

    if backend == "groq":
        from glowfin.generation.llm.openai import GroqClient

        fallback = _GROQ_FALLBACK if gen.fallback_model is None else gen.fallback_model
        client = GroqClient(
            api_key=_require(config.groq_api_key, "GROQ_API_KEY"),
            model=gen.llm_model,
            max_tokens=gen.max_answer_tokens,
            fallback_model=fallback if fallback != gen.llm_model else None,
        )
        if gen.base_url:
            client = _repoint(client, gen.base_url)
    elif backend in ("openai", "openai-compatible"):
        from glowfin.generation.llm.openai import OpenAIClient

        compatible = backend == "openai-compatible"
        if compatible and not gen.base_url:
            raise ValueError(
                "base_url is not set; required for the openai-compatible backend "
                "([generation] base_url or GLOWFIN_LLM_BASE_URL)"
            )
        secret = config.llm_api_key if compatible else config.openai_api_key
        key = secret.get_secret_value() if secret is not None else ""
        if not compatible:
            key = _require(secret, "OPENAI_API_KEY")
        client = OpenAIClient(
            api_key=key or "not-needed",  # local servers (LM Studio, vLLM) take any key
            model=gen.llm_model,
            base_url=gen.base_url,
            max_tokens=gen.max_answer_tokens,
            fallback_model=gen.fallback_model,
            legacy_params=compatible,
        )
    elif backend == "anthropic":
        from glowfin.generation.llm.anthropic import AnthropicClient

        client = AnthropicClient(
            api_key=_require(config.anthropic_api_key, "ANTHROPIC_API_KEY"),
            model=gen.llm_model,
            max_tokens=gen.max_answer_tokens,
        )
    elif backend == "ollama":
        from glowfin.generation.llm.ollama import OllamaClient

        client = OllamaClient(base_url=config.ollama_base_url, model=gen.llm_model)
    else:
        raise ValueError(f"Unknown LLM backend: {backend!r}")

    client.effort = gen.reasoning_effort
    return client


def _repoint(client: Any, base_url: str) -> Any:
    """Point an OpenAI-SDK client at another endpoint (a Groq-compatible proxy, for example)."""
    client._client = client._client.with_options(base_url=base_url)
    return client
