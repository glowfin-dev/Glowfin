"""The guide command must not publish an incomplete answer on provider failure."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from glowfin import cli
from glowfin.api import engine
from glowfin.cli import answers


@pytest.fixture
def guide_context(monkeypatch: pytest.MonkeyPatch) -> None:
    state = SimpleNamespace(metadata=object())
    record = SimpleNamespace(name="demo", head_sha="")
    monkeypatch.setattr(answers._Engine, "get", lambda self: state)
    monkeypatch.setattr(answers._common, "resolve_repo", lambda *args, **kwargs: record)
    monkeypatch.setattr(answers, "_check_ready", lambda repo: None)


@pytest.mark.parametrize(
    ("fail_after", "error_type", "message"),
    [
        (0, "rate_limited", "The model's daily limit on this provider is used up."),
        (0, "llm_unconfigured", "No API key is set for the language model."),
        (2, "rate_limited", "The language model is rate-limited right now."),
    ],
)
def test_guide_preserves_existing_file_on_error(
    guide_context: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fail_after: int,
    error_type: str,
    message: str,
) -> None:
    calls: list[str] = []

    async def events(*args: object) -> AsyncIterator[dict[str, str]]:
        calls.append(str(args[2]))
        if len(calls) > fail_after:
            yield engine.sse("error", {"type": error_type, "message": message})
        else:
            yield engine.sse("token", {"text": "Verified section."})

    monkeypatch.setattr(engine, "answer_events", events)
    out = tmp_path / "guide.md"
    out.write_text("# Existing verified guide\n", encoding="utf-8")

    result = CliRunner().invoke(cli.app, ["guide", "--repo", "demo", "--out", str(out)])

    assert result.exit_code == 1, result.output
    assert message in result.stderr
    assert "Wrote" not in result.stderr
    assert out.read_text(encoding="utf-8") == "# Existing verified guide\n"
    assert len(calls) == fail_after + 1


def test_guide_does_not_print_partial_guide_on_error(
    guide_context: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def events(*args: object) -> AsyncIterator[dict[str, str]]:
        calls.append(str(args[2]))
        if len(calls) == 1:
            yield engine.sse("token", {"text": "Verified section."})
        else:
            yield engine.sse("error", {"type": "llm_error", "message": "Provider unavailable."})

    monkeypatch.setattr(engine, "answer_events", events)
    result = CliRunner().invoke(cli.app, ["guide", "--repo", "demo"])

    assert result.exit_code == 1, result.output
    assert "Provider unavailable." in result.stderr
    assert result.stdout == ""
    assert len(calls) == 2


@pytest.mark.parametrize("error_type", ["not_found", "validation_failed"])
def test_guide_keeps_not_found_sections(
    guide_context: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_type: str,
) -> None:
    calls: list[str] = []

    async def events(*args: object) -> AsyncIterator[dict[str, str]]:
        calls.append(str(args[2]))
        if len(calls) == 2:
            yield engine.sse(
                "error", {"type": error_type, "message": "No verified answer for this section."}
            )
        else:
            yield engine.sse("token", {"text": "Verified section."})

    monkeypatch.setattr(engine, "answer_events", events)
    out = tmp_path / "guide.md"
    result = CliRunner().invoke(cli.app, ["guide", "--repo", "demo", "--out", str(out)])

    assert result.exit_code == 0, result.output
    text = out.read_text(encoding="utf-8")
    assert text.count("\n## ") == len(answers.GUIDE_SECTIONS)
    assert text.count("_Not found in this codebase._") == 1
    assert text.count("Verified section.") == len(answers.GUIDE_SECTIONS) - 1


def test_guide_keeps_notice_with_not_found(
    guide_context: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def events(*args: object) -> AsyncIterator[dict[str, str]]:
        yield engine.sse("notice", {"message": "Using a smaller model."})
        yield engine.sse("error", {"type": "not_found", "message": "No matches."})

    monkeypatch.setattr(engine, "answer_events", events)
    result = CliRunner().invoke(cli.app, ["guide", "--repo", "demo"])
    assert result.exit_code == 0, result.output
    assert "_Not found in this codebase._\n\n> Using a smaller model." in result.stdout


def test_guide_shows_real_citation_paths_before_notices(
    guide_context: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def events(*args: object) -> AsyncIterator[dict[str, str]]:
        yield engine.sse("token", {"text": "See [docs/a%20b.md::1] and [docs/a%20b.md:2]."})
        yield engine.sse("notice", {"message": "The answer was cut off."})

    monkeypatch.setattr(engine, "answer_events", events)
    result = CliRunner().invoke(cli.app, ["guide", "--repo", "demo"])
    assert result.exit_code == 0, result.output
    assert (
        "See [docs/a b.md:1] and [docs/a%20b.md:2].\n\n> The answer was cut off." in result.stdout
    )
