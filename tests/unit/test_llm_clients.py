"""Unit tests for the OpenAI-compatible clients and client creation (the SDK is faked)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from pydantic import SecretStr

from glowfin.config import Config
from glowfin.generation.llm import create_llm_client
from glowfin.generation.llm.ollama import OllamaClient
from glowfin.generation.llm.openai import GroqClient, OpenAIClient, is_daily_limit


def _chunk(text: str | None = None, usage: Any = None, x_groq: Any = None) -> Any:
    choices = [SimpleNamespace(delta=SimpleNamespace(content=text))] if text is not None else []
    return SimpleNamespace(
        choices=choices, usage=usage, model_extra={"x_groq": x_groq} if x_groq else {}
    )


class _Stream:
    def __init__(self, chunks: list[Any]) -> None:
        self.chunks = chunks

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            for chunk in self.chunks:
                yield chunk

        return gen()


class _Completions:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.requests: list[dict[str, Any]] = []

    async def create(self, **request: Any) -> Any:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _install(client: OpenAIClient, responses: list[Any]) -> _Completions:
    completions = _Completions(responses)
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))  # type: ignore[assignment]
    return completions


def _rate_limit(message: str) -> openai.RateLimitError:
    request = httpx.Request("POST", "https://example.test/v1/chat/completions")
    response = httpx.Response(429, request=request, json={"error": {"message": message}})
    return openai.RateLimitError(message, response=response, body=None)


async def test_usage_is_read_from_the_last_chunk_including_cached_tokens() -> None:
    client = OpenAIClient("key", "gpt-4o-mini")
    usage = SimpleNamespace(
        prompt_tokens=1200, completion_tokens=80, prompt_tokens_details={"cached_tokens": 1024}
    )
    _install(client, [_Stream([_chunk("Hel"), _chunk("lo"), _chunk(usage=usage)])])
    assert await client.complete([{"role": "user", "content": "hi"}]) == "Hello"
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 1200,
        "cached_tokens": 1024,
        "completion_tokens": 80,
        "calls": 1,
    }


async def test_groq_usage_field_and_reasoning_settings() -> None:
    client = GroqClient("key", "openai/gpt-oss-120b")
    client.effort = "low"
    completions = _install(
        client,
        [
            _Stream(
                [
                    _chunk("ok"),
                    _chunk(x_groq={"usage": {"prompt_tokens": 50, "completion_tokens": 5}}),
                ]
            )
        ],
    )
    await client.complete([{"role": "user", "content": "hi"}], system="rules")
    request = completions.requests[0]
    assert request["extra_body"] == {"reasoning_effort": "low", "include_reasoning": False}
    assert request["stream_options"] == {"include_usage": True}
    assert request["max_completion_tokens"] == 2048
    assert request["messages"][0] == {"role": "system", "content": "rules"}
    assert client.usage.as_dict()["prompt_tokens"] == 50


async def test_daily_quota_switches_to_the_fallback_model_once() -> None:
    client = GroqClient("key", "openai/gpt-oss-120b", fallback_model="openai/gpt-oss-20b")
    daily = _rate_limit("Rate limit reached for model on tokens per day (TPD): Limit 200000")
    completions = _install(client, [daily, _Stream([_chunk("fine")])])
    assert await client.complete([{"role": "user", "content": "hi"}]) == "fine"
    assert [r["model"] for r in completions.requests] == [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]
    assert client.notice is not None and "gpt-oss-20b" in client.notice


async def test_per_minute_limits_are_not_a_reason_to_switch_models() -> None:
    client = GroqClient("key", "openai/gpt-oss-120b", fallback_model="openai/gpt-oss-20b")
    _install(client, [_rate_limit("Rate limit reached on tokens per minute (TPM)")])
    with pytest.raises(openai.RateLimitError):
        await client.complete([{"role": "user", "content": "hi"}])
    assert client.model == "openai/gpt-oss-120b"


def test_daily_limit_detection() -> None:
    assert is_daily_limit(_rate_limit("Limit on requests per day (RPD) reached"))
    assert not is_daily_limit(_rate_limit("tokens per minute (TPM)"))
    # Gemini names its quotas in CamelCase.
    assert is_daily_limit(_rate_limit("quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
    assert not is_daily_limit(_rate_limit("quotaId: GenerateRequestsPerMinutePerProjectPerModel"))
    assert not is_daily_limit(ValueError("per day"))


def test_openai_compatible_backend_needs_a_base_url() -> None:
    config = Config()  # type: ignore[call-arg]
    config.generation.llm_backend = "openai-compatible"
    with pytest.raises(ValueError, match="base_url"):
        create_llm_client(config)
    config.generation.base_url = "http://localhost:1234/v1"
    client = create_llm_client(config)
    assert isinstance(client, OpenAIClient) and client.legacy_params


def test_groq_client_gets_the_smaller_model_as_fallback() -> None:
    config = Config(groq_api_key=SecretStr("k"))  # type: ignore[call-arg]
    config.generation.reasoning_effort = "low"
    client = create_llm_client(config)
    assert isinstance(client, GroqClient)
    assert client.fallback_model == "openai/gpt-oss-20b"
    assert client.effort == "low"
    config.generation.fallback_model = ""
    assert create_llm_client(config).fallback_model is None  # type: ignore[attr-defined]


def test_llm_env_vars_override_the_generation_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "openai-compatible")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "qwen2.5-coder")
    monkeypatch.setenv("GLOWFIN_LLM_BASE_URL", "http://localhost:8080/v1")
    generation = Config().generation  # type: ignore[call-arg]
    assert (generation.llm_backend, generation.llm_model, generation.base_url) == (
        "openai-compatible",
        "qwen2.5-coder",
        "http://localhost:8080/v1",
    )


async def test_servers_that_reject_stream_usage_still_answer() -> None:
    client = OpenAIClient(
        "key", "local-model", base_url="http://localhost:1/v1", legacy_params=True
    )
    request = httpx.Request("POST", "http://localhost:1/v1/chat/completions")
    rejected = openai.BadRequestError(
        "Unrecognized request argument supplied: stream_options",
        response=httpx.Response(400, request=request),
        body=None,
    )
    completions = _install(client, [rejected, _Stream([_chunk("ok")])])
    assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
    assert "stream_options" in completions.requests[0]
    assert "stream_options" not in completions.requests[1]
    assert completions.requests[1]["max_tokens"] == 2048
    assert not client.stream_usage


async def test_a_temperature_is_sent_where_the_model_takes_one() -> None:
    client = OpenAIClient("key", "gemini-3.5-flash-lite", base_url="http://localhost:1/v1")
    completions = _install(client, [_Stream([_chunk("ok")]), _Stream([_chunk("ok")])])
    await client.complete([{"role": "user", "content": "hi"}])
    assert "temperature" not in completions.requests[0]  # the provider's default unless set
    client.temperature = 0.0
    await client.complete([{"role": "user", "content": "hi"}])
    assert completions.requests[1]["temperature"] == 0.0
    # OpenAI's reasoning models only take their default.
    reasoning = OpenAIClient("key", "o3-mini")
    reasoning.temperature = 0.0
    assert "temperature" not in reasoning._request([{"role": "user", "content": "hi"}], None)


async def test_servers_that_reject_a_temperature_still_answer() -> None:
    client = OpenAIClient("key", "local-model", base_url="http://localhost:1/v1")
    client.temperature = 0.0
    request = httpx.Request("POST", "http://localhost:1/v1/chat/completions")
    rejected = openai.BadRequestError(
        "Unsupported value: 'temperature' does not support 0 with this model.",
        response=httpx.Response(400, request=request),
        body=None,
    )
    completions = _install(client, [rejected, _Stream([_chunk("ok")])])
    assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
    assert "temperature" not in completions.requests[1]
    assert client.temperature is None


def _install_ollama_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def _capture(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(_capture)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client(transport=transport, **kwargs),
    )
    return requests


async def test_ollama_streams_answer_and_records_final_line_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = "\n".join(
        [
            json.dumps({"message": {"content": "Hel"}, "done": False}),
            "",
            json.dumps({"message": {"content": "lo"}, "done": False}),
            json.dumps(
                {"message": {"content": ""}, "done": True, "prompt_eval_count": 42, "eval_count": 9}
            ),
            json.dumps({"message": {"content": "ignored"}, "done": False}),
        ]
    )
    requests = _install_ollama_transport(
        monkeypatch, lambda _req: httpx.Response(200, content=lines.encode())
    )
    client = OllamaClient("http://localhost:11434/", "qwen2.5-coder:7b")
    assert await client.complete([{"role": "user", "content": "hi"}]) == "Hello"
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 42,
        "cached_tokens": 0,
        "completion_tokens": 9,
        "calls": 1,
    }
    assert str(requests[0].url) == "http://localhost:11434/api/chat"
    body = json.loads(requests[0].content)
    assert body == {
        "model": "qwen2.5-coder:7b",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }


async def test_ollama_sends_system_prompt_and_temperature_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = json.dumps({"message": {"content": "ok"}, "done": True})
    requests = _install_ollama_transport(
        monkeypatch, lambda _req: httpx.Response(200, content=payload.encode())
    )
    client = OllamaClient("http://localhost:11434", "llama3.2")
    client.temperature = 0.0
    assert await client.complete([{"role": "user", "content": "hi"}], system="rules") == "ok"
    body = json.loads(requests[0].content)
    assert body == {
        "model": "llama3.2",
        "messages": [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "hi"},
        ],
        "stream": True,
        "options": {"temperature": 0.0},
    }
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "calls": 1,
    }


async def test_ollama_raises_on_http_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_ollama_transport(
        monkeypatch,
        lambda _req: httpx.Response(500, json={"error": "model not found"}),
    )
    client = OllamaClient("http://localhost:11434", "missing-model")
    with pytest.raises(httpx.HTTPStatusError):
        await client.complete([{"role": "user", "content": "hi"}])
