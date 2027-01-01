"""Tests for the statement memo: verdicts kept while the code they were judged on is unchanged."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from glowfin.config import Config
from glowfin.drift import runner
from glowfin.drift.judge import Judged
from glowfin.drift.memo import StatementMemo
from glowfin.drift.runner import OfflineState, check_statements
from glowfin.drift.statements import Statement
from glowfin.generation.prompt import ContextExcerpt
from glowfin.storage.metadata import RepoRecord
from glowfin.utils.cache import DiskCache

CODE = "import os\n\n\nclass Settings:\n    timeout = 30\n    retries = 2\n\n\ndef load():\n    return Settings()\n"


def _excerpt(
    lines: tuple[str, ...] = ("class Settings:", "    timeout = 30", "    retries = 2"),
) -> ContextExcerpt:
    return ContextExcerpt("config.py", 4, 6, "Settings", "class", "python", lines)


def _statement(text: str = "Settings keep the timeout.", **around: str) -> Statement:
    return Statement("README.md", 3, text, "Settings", **around)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "config.py").write_text(CODE)
    return tmp_path


def _memo(root: Path, model: str = "m") -> StatementMemo:
    return StatementMemo(DiskCache(root / ".cache"), model, root)


def _correct(s: Statement) -> Judged:
    return Judged(s, "correct", "It does.", "config.py", 5, 5)


def test_a_verdict_is_kept_while_the_lines_it_was_judged_on_are_unchanged(root: Path) -> None:
    s = _statement()
    assert _memo(root).remember(s, [_excerpt()], _correct(s), "    timeout = 30")
    kept = _memo(root).recall(s)
    assert kept is not None
    assert (kept.verdict, kept.file, kept.start, kept.end) == ("correct", "config.py", 5, 5)
    assert kept.excerpt == "    timeout = 30"

    # A change outside the lines shown doesn't matter.
    (root / "config.py").write_text(CODE.replace("return Settings()", "return Settings(1)"))
    assert _memo(root).recall(s) is not None

    # A change to them makes it a new question.
    (root / "config.py").write_text(CODE.replace("timeout = 30", "timeout = 60"))
    assert _memo(root).recall(s) is None


def test_lines_moved_by_an_edit_above_them_make_it_a_new_question(root: Path) -> None:
    s = _statement()
    _memo(root).remember(s, [_excerpt()], _correct(s))
    (root / "config.py").write_text("# header\n" + CODE)
    assert _memo(root).recall(s) is None


@pytest.mark.parametrize(
    "changed",
    [
        _statement("Settings keep the timeouts."),
        _statement(lead="The loader reads the file."),
        _statement(paragraph="Settings keep the timeout. Unless it is unset."),
        _statement(parent="Configuration"),
    ],
)
def test_an_edit_to_the_statement_or_its_surroundings_makes_it_a_new_question(
    root: Path, changed: Statement
) -> None:
    s = _statement()
    _memo(root).remember(s, [_excerpt()], _correct(s))
    assert _memo(root).recall(changed) is None


def test_another_model_asks_again(root: Path) -> None:
    s = _statement()
    _memo(root, "a").remember(s, [_excerpt()], _correct(s))
    assert _memo(root, "b").recall(s) is None


def test_evidence_the_working_tree_no_longer_holds_is_not_remembered(root: Path) -> None:
    s = _statement()
    stale = _excerpt(("class Settings:", "    timeout = 10", "    retries = 2"))
    assert not _memo(root).remember(s, [stale], _correct(s))
    assert _memo(root).recall(s) is None
    beyond = ContextExcerpt("config.py", 9, 40, "load", "function", "python", ("def load():",))
    assert not _memo(root).remember(s, [beyond], _correct(s))
    gone = ContextExcerpt("gone.py", 1, 1, "x", "function", "python", ("x = 1",))
    assert not _memo(root).remember(s, [gone], _correct(s))


# --- runs ------------------------------------------------------------------------------------


class CountingLLM:
    """Answers every statement of a batch as correct, citing the timeout line."""

    model = "fake-model"
    temperature: float | None = None

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def complete(self, messages: list[dict[str, str]], system: str | None = None) -> str:
        user = messages[0]["content"]
        listed = [line for line in user.splitlines() if line[:1] == "S" and ". (" in line]
        self.asked += [line.split(") ", 1)[1] for line in listed]
        return json.dumps(
            [
                {"id": f"S{n}", "verdict": "correct", "evidence": "[C1:5-5]", "reason": "Yes."}
                for n in range(1, len(listed) + 1)
            ]
        )


TEXTS = [
    f"Settings keep setting number {word}." for word in ("one", "two", "three", "four", "five")
]


def _run(root: Path, llm: CountingLLM, monkeypatch: pytest.MonkeyPatch, cap: int = 2) -> Any:
    async def evidence(*_: Any) -> list[ContextExcerpt]:
        return [_excerpt(tuple((root / "config.py").read_text().splitlines()[3:6]))]

    monkeypatch.setattr(runner, "_evidence", evidence)
    monkeypatch.setattr(runner, "needs_llm", lambda s: True)
    monkeypatch.setattr(runner, "choose", lambda found, names, limit: found[:limit])
    statements = [Statement("README.md", 10 + i, text, "Settings") for i, text in enumerate(TEXTS)]
    record = RepoRecord(id="offline", name="tool", source=str(root))
    return asyncio.run(
        check_statements(
            OfflineState(Config(), root),
            record,
            statements,
            llm=llm,  # type: ignore[arg-type]
            cache=DiskCache(root / ".cache", "drift"),
            max_llm_statements=cap,
        )
    )


def test_each_run_asks_about_statements_not_checked_yet(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = CountingLLM()
    run = _run(root, first, monkeypatch)
    assert first.asked == TEXTS[:2]
    assert (run.llm_statements, run.llm_remembered) == (2, 0)
    assert any("up to 3 more can be checked. Run again" in note for note in run.notes)

    second = CountingLLM()
    run = _run(root, second, monkeypatch)
    assert second.asked == TEXTS[2:4]
    assert (run.llm_statements, run.llm_remembered) == (2, 2)
    # Every verdict known so far is in the report.
    assert sorted(f.claim for f in run.findings if f.status == "supported") == sorted(TEXTS[:4])

    third = CountingLLM()
    run = _run(root, third, monkeypatch)
    assert third.asked == TEXTS[4:]
    fourth = CountingLLM()
    run = _run(root, fourth, monkeypatch)
    assert fourth.asked == [] and run.llm_calls == 0
    assert not any("Run again" in note for note in run.notes)  # all checked
    assert len([f for f in run.findings if f.status == "supported"]) == len(TEXTS)
    supported = next(f for f in run.findings if f.claim == TEXTS[0])
    assert (supported.code_file, supported.code_start, supported.code_excerpt) == (
        "config.py",
        5,
        "    timeout = 30",
    )


def test_missing_batch_verdict_is_reported_and_retried(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class PartialLLM(CountingLLM):
        async def complete(self, messages: list[dict[str, str]], system: str | None = None) -> str:
            answer = json.loads(await super().complete(messages, system))
            return json.dumps(answer[:1]) if len(answer) > 1 else ""

    run = _run(root, PartialLLM(), monkeypatch)
    assert run.llm_skipped == 1
    assert [(f.claim, f.status) for f in run.findings] == [
        (TEXTS[1], "not_found"),
        (TEXTS[0], "supported"),
    ]
    unchecked = run.findings[0]
    assert "not checked" in unchecked.reason.lower() and unchecked.code_file is None
    recovery = CountingLLM()
    again = _run(root, recovery, monkeypatch)
    assert recovery.asked == TEXTS[1:3]
    assert again.llm_skipped == 0 and again.llm_remembered == 1
    assert all(f.status == "supported" for f in again.findings)


def test_where_a_value_the_cited_lines_compute_is_used_next(tmp_path: Path) -> None:
    from glowfin.drift.runner import _uses_after

    source = [
        "def resolve(config):",
        "    config = run_hooks(config)",
        "    devtools_changed = config.devtools != before",
        *[f"    step_{n}(config)" for n in range(20)],
        "    if devtools_changed:",
        "        warn('devtools cannot be changed from a hook')",
        "    return config",
    ]
    (tmp_path / "config.py").write_text("\n".join(source) + "\n")
    (shown,) = _uses_after(tmp_path, "config.py", 2, 3)
    assert "    if devtools_changed:" in shown.lines and shown.start_line > 3
    assert any("cannot be changed" in line for line in shown.lines)
    # `config` is used on most lines: where it is used next says nothing.
    assert _uses_after(tmp_path, "config.py", 2, 2) == []


def test_a_change_to_the_code_shown_asks_again(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run(root, CountingLLM(), monkeypatch, cap=5)
    (root / "config.py").write_text(CODE.replace("retries = 2", "retries = 3"))
    again = CountingLLM()
    _run(root, again, monkeypatch, cap=5)
    assert again.asked == TEXTS


def test_memo_lines_ignore_form_feeds(tmp_path: Path) -> None:
    (tmp_path / "config.py").write_text("first\x0cstill first\nsecond\n")
    memo = StatementMemo(DiskCache(tmp_path / ".cache"), "m", tmp_path)
    assert memo._lines("config.py", 1, 2) == ["first\x0cstill first", "second"]
