"""The Ollama client keeps the reason and status of a failed request."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from glowfin.api.engine import friendly_llm_error
from glowfin.generation.llm.ollama import OllamaClient, OllamaError

_HI = [{"role": "user", "content": "hi"}]


@contextmanager
def _ollama(status: int, body: bytes) -> Iterator[str]:
    """A local server that answers every chat request with ``status`` and ``body``."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()


async def test_a_model_that_is_not_pulled_is_reported_as_unavailable() -> None:
    body = json.dumps({"error": "model 'qwen-not-pulled' not found"}).encode()
    with _ollama(404, body) as url, pytest.raises(OllamaError) as raised:
        await OllamaClient(url, "qwen-not-pulled").complete(_HI)
    assert raised.value.status_code == 404
    assert str(raised.value) == "model 'qwen-not-pulled' not found"
    assert friendly_llm_error(raised.value)[1] == "llm_model_unavailable"


@pytest.mark.parametrize(
    ("reason", "command"),
    [
        ("model 'qwen-not-pulled' not found", "`ollama pull qwen-not-pulled`"),
        ('model "Qwen2.5:7B" not found, try pulling it first', "`ollama pull Qwen2.5:7B`"),
        ("model not found", "`ollama pull <model>`"),
    ],
)
def test_a_missing_ollama_model_says_how_to_pull_it(reason: str, command: str) -> None:
    message, error_type = friendly_llm_error(OllamaError(reason, 404))
    assert command in message
    assert "retired" not in message
    assert error_type == "llm_model_unavailable"


async def test_an_error_that_is_not_json_keeps_its_text_and_stays_a_generic_failure() -> None:
    with _ollama(500, b"llama runner crashed") as url, pytest.raises(OllamaError) as raised:
        await OllamaClient(url, "qwen").complete(_HI)
    assert raised.value.status_code == 500
    assert str(raised.value) == "llama runner crashed"
    assert friendly_llm_error(raised.value)[1] == "llm_error"


async def test_a_404_that_is_not_about_the_model_stays_a_generic_failure() -> None:
    # A wrong ollama_url (say one ending in /v1) gets "404 page not found" from Ollama.
    with _ollama(404, b"404 page not found") as url, pytest.raises(OllamaError) as raised:
        await OllamaClient(url, "qwen").complete(_HI)
    assert raised.value.status_code == 404
    assert str(raised.value) == "404 page not found"
    assert friendly_llm_error(raised.value)[1] == "llm_error"


async def test_an_empty_error_reply_falls_back_to_the_status_text() -> None:
    with _ollama(404, b"") as url, pytest.raises(OllamaError, match="Not Found"):
        await OllamaClient(url, "qwen").complete(_HI)


async def test_a_normal_answer_still_streams_its_tokens_and_records_usage() -> None:
    lines = [
        {"message": {"content": "Hel"}},
        {"message": {"content": "lo"}},
        {"done": True, "prompt_eval_count": 7, "eval_count": 2},
    ]
    body = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    with _ollama(200, body) as url:
        client = OllamaClient(url, "qwen")
        assert await client.complete(_HI) == "Hello"
    assert (client.last_usage.prompt_tokens, client.last_usage.completion_tokens) == (7, 2)
