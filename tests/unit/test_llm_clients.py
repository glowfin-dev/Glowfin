"""Unit tests for the OpenAI-compatible clients and client creation (the SDK is faked)."""

from __future__ import annotations

import asyncio
import importlib
import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import openai
import pytest
from pydantic import SecretStr

from glowfin.config import Config
from glowfin.generation.llm import create_llm_client
from glowfin.generation.llm.anthropic import AnthropicClient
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


class _AnthropicStreamContext:
    def __init__(self, chunks: list[str], usage: Any, error: Exception | None = None) -> None:
        self._chunks = chunks
        self._usage = usage
        self._error = error

    async def __aenter__(self) -> _AnthropicStreamContext:
        await asyncio.sleep(0)  # where the request is sent, so calls in flight overlap
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    @property
    def text_stream(self) -> Any:
        async def gen() -> Any:
            for chunk in self._chunks:
                yield chunk

        return gen()

    async def get_final_message(self) -> Any:
        return SimpleNamespace(usage=self._usage, stop_reason="max_tokens")


class _AnthropicMessages:
    def __init__(self, chunks: list[str], usage: Any, errors: list[Exception]) -> None:
        self._chunks = chunks
        self._usage = usage
        self._errors = errors
        self.requests: list[dict[str, Any]] = []

    def stream(self, **kwargs: Any) -> _AnthropicStreamContext:
        self.requests.append(kwargs)
        error = self._errors.pop(0) if self._errors else None
        return _AnthropicStreamContext(self._chunks, self._usage, error)


def _install_anthropic(
    client: AnthropicClient,
    chunks: list[str],
    usage: Any = None,
    errors: list[Exception] | None = None,
) -> _AnthropicMessages:
    """Fake the SDK: each request raises the next of ``errors``, then they stream ``chunks``."""
    messages = _AnthropicMessages(chunks, usage, list(errors or []))
    client._client = SimpleNamespace(messages=messages)  # type: ignore[assignment]
    return messages


async def test_anthropic_streams_text_and_records_cached_usage() -> None:
    client = AnthropicClient("sk-ant-test", "claude-sonnet-4-5", max_tokens=1024)
    client.temperature = 0.2
    usage = SimpleNamespace(
        input_tokens=100,
        output_tokens=40,
        cache_read_input_tokens=500,
        cache_creation_input_tokens=200,
    )
    messages = _install_anthropic(client, ["Hel", "lo!"], usage=usage)
    text = await client.complete([{"role": "user", "content": "hi"}], system="Be concise.")
    assert text == "Hello!"
    assert client.stop_reason == "max_tokens"
    assert messages.requests[0] == {
        "model": "claude-sonnet-4-5",
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hi"}],
        "system": "Be concise.",
        "extra_body": {"temperature": 0.2},
    }
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 800,
        "cached_tokens": 500,
        "completion_tokens": 40,
        "calls": 1,
    }


async def test_anthropic_omits_optional_params_and_handles_none_cache_counts() -> None:
    client = AnthropicClient("sk-ant-test", "claude-sonnet-4-5")
    usage = SimpleNamespace(
        input_tokens=25,
        output_tokens=10,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
    )
    messages = _install_anthropic(client, ["ok"], usage=usage)
    assert await client.complete([{"role": "user", "content": "ping"}]) == "ok"
    assert "system" not in messages.requests[0]
    assert "extra_body" not in messages.requests[0]
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 25,
        "cached_tokens": 0,
        "completion_tokens": 10,
        "calls": 1,
    }


async def test_anthropic_propagates_api_error() -> None:
    client = AnthropicClient("sk-ant-test", "claude-sonnet-4-5")
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(429, request=request, json={"error": {"message": "overloaded"}})
    api_error = anthropic.RateLimitError("overloaded", response=response, body=None)
    _install_anthropic(client, [], errors=[api_error])
    with pytest.raises(anthropic.RateLimitError, match="overloaded"):
        await client.complete([{"role": "user", "content": "hi"}])


_HI = [{"role": "user", "content": "hi"}]
_USAGE = SimpleNamespace(
    input_tokens=25, output_tokens=10, cache_read_input_tokens=0, cache_creation_input_tokens=0
)
_NO_TEMPERATURE = "`temperature` is deprecated for this model."


def _bad_request(message: str) -> anthropic.BadRequestError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    response = httpx.Response(400, request=request, json=body)
    return anthropic.BadRequestError(f"Error code: 400 - {body}", response=response, body=body)


async def test_anthropic_drops_a_temperature_the_model_refuses_and_asks_again() -> None:
    client = AnthropicClient("sk-ant-test", "claude-sonnet-5-5")
    client.temperature = 0.0
    messages = _install_anthropic(client, ["ok"], _USAGE, [_bad_request(_NO_TEMPERATURE)])
    assert await client.complete(_HI) == "ok"
    assert client.usage.as_dict() == {
        "prompt_tokens": 25,
        "cached_tokens": 0,
        "completion_tokens": 10,
        "calls": 1,
    }
    assert client.temperature is None
    assert await client.complete(_HI) == "ok"
    sent = [r.get("extra_body") for r in messages.requests]
    assert sent == [{"temperature": 0.0}, None, None]


@pytest.mark.parametrize(
    ("refusals", "requests"),
    [
        (["max_tokens: 100000 is too large"], 1),  # about something else
        ([_NO_TEMPERATURE, _NO_TEMPERATURE], 2),  # asked again once only
    ],
)
async def test_anthropic_raises_other_refusals(refusals: list[str], requests: int) -> None:
    client = AnthropicClient("sk-ant-test", "claude-sonnet-5-5")
    client.temperature = 0.0
    errors = [_bad_request(message) for message in refusals]
    messages = _install_anthropic(client, ["ok"], _USAGE, list(errors))
    with pytest.raises(anthropic.BadRequestError) as raised:
        await client.complete(_HI)
    assert raised.value is errors[-1]
    assert len(messages.requests) == requests
    assert client.temperature == (0.0 if requests == 1 else None)


async def test_anthropic_calls_in_flight_together_all_recover_from_a_refusal() -> None:
    client = AnthropicClient("sk-ant-test", "claude-sonnet-5-5")
    client.temperature = 0.0
    refusals: list[Exception] = [_bad_request(_NO_TEMPERATURE) for _ in range(5)]
    messages = _install_anthropic(client, ["ok"], _USAGE, refusals)
    assert await asyncio.gather(*(client.complete(_HI) for _ in range(5))) == ["ok"] * 5
    assert len(messages.requests) == 10
    assert client.usage.calls == 5


async def test_anthropic_temperature_goes_through_the_real_sdk() -> None:
    """The faked SDK above accepts any argument; the real one doesn't (1.0 has no
    ``temperature``)."""
    # The SDK's own HTTP library: httpx before anthropic 1.0, httpx2 from then on.
    base = next(c for c in anthropic.DefaultAsyncHttpxClient.__mro__ if c.__name__ == "AsyncClient")
    http: Any = importlib.import_module(base.__module__)
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 3,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"message": message}),
        ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
        ("content_block_stop", {"index": 0}),
        (
            "message_delta",
            {
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 2},
            },
        ),
        ("message_stop", {}),
    ]
    sse = "".join(
        f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n" for name, data in events
    )
    sent: list[Any] = []

    def handler(request: Any) -> Any:
        sent.append(json.loads(request.content).get("temperature"))
        if sent[-1] is not None:
            error = {"type": "invalid_request_error", "message": _NO_TEMPERATURE}
            return http.Response(400, json={"type": "error", "error": error})
        return http.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    client = AnthropicClient("sk-ant-test", "claude-sonnet-5-5")
    async with anthropic.AsyncAnthropic(
        api_key="sk-ant-test",
        http_client=http.AsyncClient(transport=http.MockTransport(handler)),
    ) as sdk:
        client._client = sdk
        client.temperature = 0.0
        assert await client.complete(_HI) == "ok"
    assert sent == [0.0, None]
    assert client.stop_reason == "end_turn"
    assert client.usage.as_dict()["completion_tokens"] == 2


async def test_openai_stop_reason_survives_usage_chunk_and_resets() -> None:
    client = OpenAIClient("key", "gpt-4o-mini")
    final = _chunk("")
    final.choices[0].finish_reason = "length"
    _install(client, [_Stream([final, _chunk()]), _Stream([_chunk("ok")])])
    assert await client.complete([]) == ""
    assert client.stop_reason == "length"
    assert await client.complete([]) == "ok"
    assert client.stop_reason is None


async def test_ollama_reports_stop_reason_and_stream_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from glowfin.api.engine import friendly_llm_error
    from glowfin.generation.llm.base import OllamaStreamError

    replies = iter(
        [{"done": True, "done_reason": "length"}, {"error": "model requires more system memory"}]
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=next(replies)))
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw))
    client = OllamaClient("http://localhost", "test")
    await client.complete([])
    assert client.stop_reason == "length"
    with pytest.raises(OllamaStreamError) as error:
        await client.complete([])
    assert friendly_llm_error(error.value) == (
        "Ollama: model requires more system memory",
        "llm_error",
    )
    assert client.stop_reason is None


# ----- Ollama backend -----


def _install_ollama(
    monkeypatch: pytest.MonkeyPatch,
    lines: list[dict[str, Any]],
    *,
    status: int = 200,
) -> list[dict[str, Any]]:
    """Fake an Ollama ``/api/chat`` server via ``httpx.MockTransport``.

    Patches ``httpx.AsyncClient.__init__`` so that every client created during the
    test talks to an in-memory transport instead of the network.  Returns captured
    request bodies for assertion.
    """
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        body = "\n".join(json.dumps(line) for line in lines) + "\n"
        return httpx.Response(status, text=body)

    _orig = httpx.AsyncClient.__init__

    def _patched(self: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        _orig(self, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched)
    return captured


async def test_ollama_streams_text_and_records_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streamed tokens are concatenated; usage is recorded from the final chunk."""
    captured = _install_ollama(
        monkeypatch,
        [
            {"message": {"content": "Hel"}, "done": False},
            {"message": {"content": "lo"}, "done": False},
            {
                "message": {"content": ""},
                "done": True,
                "prompt_eval_count": 100,
                "eval_count": 20,
            },
        ],
    )
    client = OllamaClient("http://localhost:11434/", "llama3.2")
    assert await client.complete([{"role": "user", "content": "hi"}]) == "Hello"
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 100,
        "cached_tokens": 0,
        "completion_tokens": 20,
        "calls": 1,
    }
    req = captured[0]
    assert req["model"] == "llama3.2"
    assert req["stream"] is True
    assert req["messages"] == [{"role": "user", "content": "hi"}]
    assert "options" not in req


async def test_ollama_prepends_system_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When *system* is passed, it appears as the first message in the payload."""
    captured = _install_ollama(
        monkeypatch,
        [
            {
                "message": {"content": "ok"},
                "done": True,
                "prompt_eval_count": 10,
                "eval_count": 2,
            },
        ],
    )
    client = OllamaClient("http://localhost:11434", "llama3.2")
    assert await client.complete([{"role": "user", "content": "hi"}], system="Be brief.") == "ok"
    messages = captured[0]["messages"]
    assert messages[0] == {"role": "system", "content": "Be brief."}
    assert messages[1] == {"role": "user", "content": "hi"}


async def test_ollama_sends_temperature_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``options.temperature`` is included only when temperature is set."""
    done_line = {
        "message": {"content": "ok"},
        "done": True,
        "prompt_eval_count": 5,
        "eval_count": 1,
    }
    captured = _install_ollama(monkeypatch, [done_line])
    client = OllamaClient("http://localhost:11434", "llama3.2")
    # Default: no temperature, no options key.
    await client.complete([{"role": "user", "content": "a"}])
    assert "options" not in captured[0]
    # With temperature set, options.temperature is sent.
    client.temperature = 0.7
    await client.complete([{"role": "user", "content": "b"}])
    assert captured[1]["options"] == {"temperature": 0.7}


async def test_ollama_handles_missing_usage_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``prompt_eval_count`` / ``eval_count`` are absent, record zeros."""
    _install_ollama(
        monkeypatch,
        [{"message": {"content": "hi"}, "done": True}],
    )
    client = OllamaClient("http://localhost:11434", "llama3.2")
    assert await client.complete([{"role": "user", "content": "hi"}]) == "hi"
    assert client.last_usage.as_dict() == {
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "calls": 1,
    }
