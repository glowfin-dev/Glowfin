"""CLI commands built on answers: ask, explain, guide and usage (fake models and LLM)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from glowfin import cli
from glowfin.cli import _common
from glowfin.config import get_config
from tests.e2e.conftest import index_demo, make_state

_ANSWER = "The handle_route function dispatches to resolve [C1:1-2]."


@pytest.fixture
def cli_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    state = make_state(tmp_path, _ANSWER)
    repo_id = index_demo(state, tmp_path)
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    return state, repo_id


def test_ask_prints_verified_sentences_and_citations(cli_state: tuple[Any, str]) -> None:
    _, repo_id = cli_state
    result = CliRunner().invoke(cli.app, ["ask", "how does routing work", "--repo", repo_id])
    assert result.exit_code == 0, result.output
    assert "dispatches to resolve [router.py:1-2]." in result.output
    assert "router.py:1-2 (handle_route)" in result.output


def test_explain_answers_about_the_definition_at_a_line(cli_state: tuple[Any, str]) -> None:
    state, repo_id = cli_state
    calls: list[str] = []
    original = state.llm_factory

    def recording() -> Any:
        llm = original()
        stream = llm.stream

        async def wrapped(messages: Any, system: Any = None) -> Any:
            calls.append(messages[-1]["content"])
            async for token in stream(messages, system):
                yield token

        llm.stream = wrapped
        return llm

    state.llm_factory = recording
    result = CliRunner().invoke(cli.app, ["explain", "router.py:5", "--repo", repo_id])
    assert result.exit_code == 0, result.output
    assert "Question: Explain what `resolve` in router.py does" in calls[0]
    assert "### C1: router.py" in calls[0]  # the definition at the line comes first


def test_explain_rejects_a_location_without_a_line(cli_state: tuple[Any, str]) -> None:
    _, repo_id = cli_state
    result = CliRunner().invoke(cli.app, ["explain", "router.py", "--repo", repo_id])
    assert result.exit_code == 2
    assert "FILE:LINE" in result.output


def test_guide_writes_one_section_per_question(cli_state: tuple[Any, str], tmp_path: Path) -> None:
    _, repo_id = cli_state
    out = tmp_path / "GUIDE.md"
    result = CliRunner().invoke(cli.app, ["guide", "--repo", repo_id, "--out", str(out)])
    assert result.exit_code == 0, result.output
    text = out.read_text()
    assert text.startswith("# demo: a guide")
    assert text.count("\n## ") == len(cli.GUIDE_SECTIONS)
    assert "[router.py:1-2]" in text


def test_guide_prints_the_same_markdown_it_saves(
    cli_state: tuple[Any, str], tmp_path: Path
) -> None:
    _, repo_id = cli_state
    out = tmp_path / "GUIDE.md"
    saved = CliRunner().invoke(cli.app, ["guide", "--repo", repo_id, "--out", str(out)])
    assert saved.exit_code == 0, saved.output
    printed = CliRunner().invoke(cli.app, ["guide", "--repo", repo_id])
    assert printed.exit_code == 0, printed.output
    assert printed.stdout == out.read_text(encoding="utf-8")


def test_usage_reports_todays_tokens(
    cli_state: tuple[Any, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state, _ = cli_state
    monkeypatch.setenv("GLOWFIN_DATA_DIR", str(state.data_dir))
    get_config.cache_clear()
    try:
        assert "No LLM tokens used today" in CliRunner().invoke(cli.app, ["usage"]).output
        state.metadata.record_usage(
            "groq",
            "openai/gpt-oss-120b",
            "ask",
            {"prompt_tokens": 3000, "cached_tokens": 1000, "completion_tokens": 200, "calls": 2},
        )
        output = CliRunner().invoke(cli.app, ["usage"]).output
    finally:
        get_config.cache_clear()
    assert "openai/gpt-oss-120b" in output
    assert "2,200" in output  # counted: 3,000 in + 200 out - 1,000 cached


@pytest.mark.parametrize("kind", ["notice", "error"])
def test_guide_reports_token_limit(
    cli_state: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    import json

    async def events(*args: Any) -> Any:
        if kind == "notice":
            yield {"event": "token", "data": json.dumps({"text": "Verified answer."})}
        yield {
            "event": kind,
            "data": json.dumps({"type": "token_limit", "message": "Cut off at the token limit."}),
        }

    monkeypatch.setattr("glowfin.api.engine.answer_events", events)
    out = tmp_path / "guide.md"
    result = CliRunner().invoke(cli.app, ["guide", "--repo", cli_state[1], "--out", str(out)])
    assert result.exit_code == 0, result.output
    text = out.read_text()
    assert "Cut off at the token limit." in text
    assert "Not found in this codebase" not in text
    assert ("Verified answer." in text) == (kind == "notice")
