"""The "AI use" part of Pilotfish's pull request check (.github/pilotfish/pilotfish/disclosure.py)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github" / "pilotfish"))
TEMPLATE = (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def check() -> ModuleType:
    from pilotfish import disclosure

    return disclosure


def fill(no_ai: bool = False, used_ai: bool = False, read: bool = False, tools: str = "") -> str:
    """The real template with some boxes ticked."""
    body = TEMPLATE
    if no_ai:
        body = body.replace("- [ ] I did not use AI tools", "- [x] I did not use AI tools")
    if used_ai:
        body = body.replace("- [ ] I used AI tools", "- [X] I used AI tools")
    if read:
        body = body.replace(
            "- [ ] I have read and understood every line",
            "- [x] I have read and understood every line",
        )
    return body.replace("Tools and what they did:", f"Tools and what they did: {tools}")


def commit(message: str, author: str = "someone") -> dict[str, object]:
    return {"sha": "abcdef1234", "commit": {"message": message}, "author": {"login": author}}


def test_template_has_every_question(check: ModuleType) -> None:
    unfilled = check.parse_disclosure(TEMPLATE)
    assert not unfilled.no_ai and not unfilled.used_ai and not unfilled.read_every_line
    assert unfilled.tools == ""  # the template's hint is a comment, not an answer
    assert check.parse_disclosure(fill(used_ai=True, read=True, tools="x")).used_ai


def test_no_ai_and_read_passes_without_label(check: ModuleType) -> None:
    verdict = check.decide(check.parse_disclosure(fill(no_ai=True, read=True)), [])
    assert verdict.problems == [] and not verdict.label


def test_ai_use_is_labelled_and_needs_tools_named(check: ModuleType) -> None:
    unnamed = check.decide(check.parse_disclosure(fill(used_ai=True, read=True)), [])
    assert (
        unnamed.label and len(unnamed.problems) == 1 and "name the AI tools" in unnamed.problems[0]
    )
    named = check.parse_disclosure(fill(used_ai=True, read=True, tools="Cursor wrote the tests."))
    assert named.tools == "Cursor wrote the tests."
    verdict = check.decide(named, [])
    assert verdict.label and verdict.problems == []


def test_unfilled_section_fails(check: ModuleType) -> None:
    verdict = check.decide(check.parse_disclosure(TEMPLATE), [])
    assert len(verdict.problems) == 2 and not verdict.label
    assert check.decide(check.parse_disclosure(None), []).problems


def test_both_boxes_ticked_fails(check: ModuleType) -> None:
    both = check.parse_disclosure(fill(no_ai=True, used_ai=True, read=True, tools="Copilot"))
    assert "exactly one" in check.decide(both, []).problems[0]


def test_ai_marks_label_even_when_no_ai_is_ticked(check: ModuleType) -> None:
    marks = check.find_ai_marks(
        [commit("fix: x\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>")], "fix-x", "dev"
    )
    assert marks == [
        "commit abcdef1 has the trailer `Co-Authored-By: Claude Opus <noreply@anthropic.com>`"
    ]
    verdict = check.decide(check.parse_disclosure(fill(no_ai=True, read=True)), marks)
    assert verdict.label and "says no AI tools were used" in verdict.problems[0]
    from pilotfish.pulls import Report, comment_text

    report = Report(problems=verdict.problems, evidence=verdict.evidence)
    assert "Signs of an AI tool in the commits" in comment_text(report)


@pytest.mark.parametrize(
    ("commits", "branch", "author"),
    [
        ([commit("feat: y\n\nAssisted-by: Gemini 3.5 Pro")], "main-fix", "dev"),
        ([commit("docs: z\n\nGenerated with [Claude Code](https://claude.com)")], "z", "dev"),
        ([commit("fix: w")], "copilot/fix-w", "dev"),
        ([commit("fix: w")], "w", "copilot-swe-agent[bot]"),
        ([commit("fix: w", author="devin-ai-integration[bot]")], "w", "dev"),
    ],
)
def test_ai_marks(
    check: ModuleType, commits: list[dict[str, object]], branch: str, author: str
) -> None:
    assert check.find_ai_marks(commits, branch, author)


def test_human_coauthors_and_ordinary_names_are_not_ai_marks(check: ModuleType) -> None:
    commits = [
        commit("fix: cursor position in the editor\n\nCo-authored-by: Ana Lima <ana@example.com>"),
        commit("feat: add a Gemini backend"),  # a commit about a model is not a mark
    ]
    assert check.find_ai_marks(commits, "fix/cursor", "ana") == []


def test_comment_is_short_when_everything_is_filled_in(check: ModuleType) -> None:
    from pilotfish.pulls import Report, comment_text

    assert "in order" in comment_text(Report())


def squash(*messages: str, by: str = "dev", name: str = "Dev", email: str = "d@x.org") -> list[Any]:
    who = {"name": name, "email": email}
    return [{"author": {"login": by}, "commit": {"message": m, "author": who}} for m in messages]


@pytest.mark.parametrize(
    "line",
    [
        "Assisted-by: Jcode (claude-opus-5-6)",
        "Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>",
        "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>",
        "Co-authored-by: Cursor <cursoragent@cursor.com>",
        "Co-authored-by: google-labs-jules[bot] <1+google-labs-jules[bot]@users.noreply.github.com>",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
        "Generated by Copilot",
    ],
)
def test_lines_ai_tools_add_are_left_out(check: ModuleType, line: str) -> None:
    commits = squash(f"fix: x\n\nWhy it broke.\n\n{line}\n", "test: y")
    assert check.merge_message(commits, "dev") == "* fix: x\n\nWhy it broke.\n\n* test: y"


@pytest.mark.parametrize(
    "line",
    [
        "Co-authored-by: Claude Dupont <claude@dupont.fr>",
        "Co-authored-by: Devin Smith <12+devin@users.noreply.github.com>",
        "Co-authored-by: dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>",
        "The Gemini backend is generated with Copilot in mind.",
        "Signed-off-by: Ana Lima <ana@example.com>",
    ],
)
def test_people_and_ordinary_lines_stay(check: ModuleType, line: str) -> None:
    assert check.merge_message(squash(f"fix: x\n\n{line}"), "dev") == ""  # GitHub's own will do
    commits = squash(f"fix: x\n\n{line}\nAssisted-by: Codex")
    assert line in check.merge_message(commits, "dev")


def test_one_commit_keeps_its_own_text_as_the_message(check: ModuleType) -> None:
    [merge] = squash("Merge branch 'main' into x", by="mia", name="Mia", email="mia@x.org")
    merge["parents"] = [{}, {}]
    commits = [*squash("fix: x\n\nWhy.\n\nAssisted-by: Codex"), merge]
    assert check.merge_message(commits, "dev") == "Why.\n\nCo-authored-by: Mia <mia@x.org>"
    # GitHub writes its own message for an empty one, trailers included.
    assert check.merge_message(squash("fix: x\n\nAssisted-by: Codex"), "dev") == "fix: x"


def test_co_authors_are_credited_once_at_the_end(check: ModuleType) -> None:
    ana = "Co-authored-by: Ana <ana@x.org>"
    commits = [
        *squash(f"fix: x\n\nAssisted-by: Codex\n{ana}", f"fix: y\n\n{ana}"),
        *squash("docs: say so", by="maint", name="Mia", email="mia@x.org"),
        *squash("fix: z", by="Claude[bot]", name="Claude", email="noreply@anthropic.com"),
    ]
    assert check.merge_message(commits, "Dev") == (
        "* fix: x\n\n* fix: y\n\n* docs: say so\n\n* fix: z\n\n---------\n\n"
        f"{ana}\nCo-authored-by: Mia <mia@x.org>"
    )
