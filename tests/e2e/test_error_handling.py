"""Errors that reach a real boundary (LLM unavailable, unexpected crash) must be presented
to the user as a short, friendly message, never a raw exception or a stack trace.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from glowfin import cli
from glowfin.api.engine import friendly_llm_error
from glowfin.cli import _common
from glowfin.generation.llm.base import Message
from glowfin.server import create_app
from tests.e2e.conftest import FakeLLM, collect_sse, index_demo, make_state
from tests.e2e.test_drift_endpoint import _VERDICTS, index_drift_demo


def _boom_llm() -> None:
    raise ValueError("ANTHROPIC_API_KEY is not set")


def client_for(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def test_drift_post_reports_friendly_notice_when_llm_unavailable(tmp_path: Path) -> None:
    """Without an LLM the zero-token checks still run; the report says why the rest didn't."""
    state = make_state(tmp_path, "unused")
    repo_id = index_drift_demo(state, tmp_path)
    state.llm_factory = _boom_llm  # type: ignore[assignment]

    async with client_for(create_app(state=state)) as client:
        resp = await client.post(f"/api/repos/{repo_id}/drift")

    assert resp.status_code == 200
    report = resp.json()
    assert sorted(f["status"] for f in report["findings"]) == ["contradicted", "stale"]
    notice = report["notice"]
    assert "not set" not in notice  # the raw provider message must not leak through
    assert "api key" in notice.lower()
    assert "Only the checks that need no LLM ran." in notice


async def test_drift_stream_yields_notice_when_llm_unavailable(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    repo_id = index_drift_demo(state, tmp_path)
    state.llm_factory = _boom_llm  # type: ignore[assignment]

    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(client, "GET", f"/api/repos/{repo_id}/drift/stream")

    kinds = [e for e, _ in events]
    assert "error" not in kinds and kinds[-1] == "done"
    (notice,) = [data["message"] for event, data in events if event == "notice"]
    assert "not set" not in notice
    assert "api key" in notice.lower()


def test_cli_drift_prints_friendly_notice_when_llm_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    state = make_state(tmp_path, "unused")
    repo_id = index_drift_demo(state, tmp_path)
    state.llm_factory = _boom_llm  # type: ignore[assignment]
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    monkeypatch.setattr(sys, "argv", ["glowfin", "drift", "--repo", repo_id, "--ci"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1  # the zero-token checks still found drift
    captured = capsys.readouterr()
    err = " ".join(captured.err.split())
    # The one-line WARNING log may legitimately name the raw cause for operators; what
    # matters is that the user-facing message is the friendly one and there's no traceback.
    assert "No API key is set for the language model (ANTHROPIC_API_KEY)." in err
    assert "glowfin config set-key anthropic" in err
    assert "Traceback" not in captured.out + captured.err
    assert "Names something that isn't in the code" in captured.out


@pytest.mark.parametrize("reply", ["", "I can't help with that."], ids=["empty", "unreadable"])
async def test_statements_the_llm_gives_no_verdict_on_are_reported(
    tmp_path: Path, reply: str
) -> None:
    state = make_state(tmp_path, reply)
    repo_id = index_drift_demo(state, tmp_path)
    statement = 'The `handle_route` function strips the leading and trailing "/" characters.'
    async with client_for(create_app(state=state)) as client:
        report = (await client.post(f"/api/repos/{repo_id}/drift")).json()
        latest = (await client.get(f"/api/repos/{repo_id}/drift/latest")).json()
        check = await client.post(f"/api/repos/{repo_id}/check", json={"text": statement})
    assert "gave no usable answer, so 1 statement wasn't checked" in report["notice"]
    assert sorted(f["status"] for f in report["findings"]) == ["contradicted", "not_found", "stale"]
    assert report["counts"]["not_found"] == 1
    assert latest["counts"]["not_found"] == 1
    (unchecked,) = [f for f in report["findings"] if f["status"] == "not_found"]
    assert unchecked["claim"] == statement and unchecked["doc_file"] == "README.md"
    assert unchecked["code_file"] is None and not unchecked["code_excerpt"]
    assert "not checked" in unchecked["reason"].lower()
    assert check.status_code == 503
    assert "the statement wasn't checked" in check.text


async def test_unanswered_stream_reports_notice_and_count(tmp_path: Path) -> None:
    state = make_state(tmp_path, "")
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(client, "GET", f"/api/repos/{repo_id}/drift/stream")
    assert any(event == "notice" and "wasn't checked" in data["message"] for event, data in events)
    assert events[-1][0] == "done" and events[-1][1]["counts"]["not_found"] == 1


async def test_unverifiable_verdict_has_no_availability_notice(tmp_path: Path) -> None:
    reply = json.dumps([{"id": "S1", "verdict": "unverifiable", "reason": "Unclear."}])
    state = make_state(tmp_path, reply)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        report = (await client.post(f"/api/repos/{repo_id}/drift")).json()
    assert "notice" not in report and report["counts"]["not_found"] == 1


async def test_check_without_evidence_keeps_its_original_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_evidence(*args: object) -> list:
        return []

    monkeypatch.setattr("glowfin.drift.runner._evidence", no_evidence)
    state = make_state(tmp_path, "")
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        response = await client.post(
            f"/api/repos/{repo_id}/check", json={"text": "handle_route strips slashes."}
        )
    assert response.status_code == 200
    assert response.json()["status"] == "not_found"
    assert response.json()["reason"] == "No code related to this statement was found."


async def test_a_fully_answered_drift_check_has_no_notice(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        report = (await client.post(f"/api/repos/{repo_id}/drift")).json()
    assert "notice" not in report


def test_cli_main_turns_unexpected_crash_into_clean_panel(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Regression test for the original bug report: an exception raised deep inside a
    command (e.g. a route-registration AssertionError at server startup) must never reach
    the user as a raw multi-frame traceback."""

    def _boom() -> None:
        raise AssertionError("Status code 204 must not have a response body")

    monkeypatch.setattr(cli, "app", _boom)

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Status code 204 must not have a response body" in err
    assert "Traceback" not in err
    assert "site-packages" not in err


def test_cli_main_shows_square_brackets_in_the_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Square brackets in an error are plain text, not rich markup."""

    def _boom() -> None:
        raise ValueError("bad value [/x] [type=literal_error]")

    monkeypatch.setattr(cli, "app", _boom)

    with pytest.raises(SystemExit):
        cli.main()

    captured = capsys.readouterr()
    assert "[/x]" in captured.err
    assert "[type=literal_error]" in captured.err
    assert captured.out == ""


def test_cli_main_passes_through_typer_exit_cleanly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Expected control flow (e.g. 'repo not found') must stay a single clean line, not
    get caught and re-wrapped by the generic crash handler."""
    state = make_state(tmp_path, "unused")
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    monkeypatch.setattr(sys, "argv", ["glowfin", "ask", "hello", "--repo", "nope"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "no indexed repository matches 'nope'" in captured.err.lower()
    assert "Traceback" not in captured.out + captured.err


class _ProviderError(Exception):
    """Mimics an SDK HTTP error: a message plus a ``status_code`` attribute."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@pytest.mark.parametrize(
    ("exc", "expected_type"),
    [
        (ValueError("GROQ_API_KEY is not set"), "llm_unconfigured"),
        (_ProviderError("Error code: 401 - Invalid API Key", 401), "llm_unconfigured"),
        (
            _ProviderError(
                "Error code: 404 - The model `llama-3.3-70b-versatile` does not exist", 404
            ),
            "llm_model_unavailable",
        ),
        (_ProviderError("model 'qwen' not found, try pulling it first"), "llm_model_unavailable"),
        (_ProviderError("Error code: 429 - rate limit reached", 429), "rate_limited"),
        (_ProviderError("Error code: 503 - upstream unavailable", 503), "llm_error"),
    ],
)
def test_friendly_llm_error_maps_provider_failures(exc: Exception, expected_type: str) -> None:
    message, etype = friendly_llm_error(exc)
    assert etype == expected_type
    assert "Error code" not in message  # never echo the raw provider text


def test_a_used_up_daily_limit_says_when_it_clears_and_what_to_do() -> None:
    exc = _ProviderError(
        "Error code: 429 - Generate content requests per day limit exceeded on Free Tier. "
        "'retryDelay': '75504s'",
        429,
    )
    message, etype = friendly_llm_error(exc)
    assert etype == "rate_limited"
    assert "daily limit" in message and "about 21 hours" in message and "llm_model" in message
    minute, _ = friendly_llm_error(_ProviderError("Error code: 429 - rate limit reached", 429))
    assert "a minute" in minute


class _RetiredModelLLM(FakeLLM):
    """An LLM whose provider has retired the configured model."""

    async def stream(self, messages: list[Message], system: str | None = None):  # type: ignore[override]
        raise _ProviderError("Error code: 404 - The model `old-model` does not exist", 404)
        yield ""  # pragma: no cover - makes this an async generator


def test_cli_ask_exits_nonzero_with_actionable_message_for_retired_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    state = make_state(tmp_path, "unused")
    repo_id = index_demo(state, tmp_path)
    state.llm_factory = lambda: _RetiredModelLLM("unused")  # type: ignore[assignment]
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    monkeypatch.setattr(sys, "argv", ["glowfin", "ask", "how does it work?", "--repo", repo_id])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    # The [generation] section name must survive Rich markup parsing.
    assert "llm_model` under [generation]" in out
    assert "Traceback" not in out
