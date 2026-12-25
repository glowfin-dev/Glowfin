"""Tests for what the drift Action posts to GitHub (no GitHub calls)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from glowfin.drift.findings import DriftFinding
from glowfin.drift.github import (
    ISSUE_MARKER,
    _gh,
    _pages,
    _tracking_issue,
    count,
    diff_lines,
    dismissals,
    fixed,
    issue,
    issue_body,
    main,
    pr_body,
    review_comments,
    suggest,
)

PATCH = """\
@@ -1,4 +1,5 @@
 # Tool
-Old intro.
+New intro.
+Another line.

 Call `old()`.
@@ -20,2 +21,3 @@ Settings
 | a | b |
+| `max_retries` | `3` |
 | c | d |
\\ No newline at end of file
"""


def _finding(line: int, confidence: str = "high", **extra: object) -> DriftFinding:
    return DriftFinding(
        claim=f"claim {line}",
        doc_file="README.md",
        doc_line=line,
        status="stale",
        score=1.0,
        reason="`old()` is no longer in the code. It is now `new()`.",
        kind="reference",
        subject="old()",
        suggestion="new()",
        confidence=confidence,  # type: ignore[arg-type]
        fix=[{"line": line, "before": "Call `old()`.", "after": "Call `new()`."}],
        **extra,  # type: ignore[arg-type]
    )


def test_diff_lines_are_the_new_files_shown_lines() -> None:
    assert diff_lines(PATCH) == {1, 2, 3, 4, 5, 21, 22, 23}
    assert diff_lines("") == set()


def test_suggestions_only_on_shown_lines_and_only_once() -> None:
    shown = {"README.md": diff_lines(PATCH)}
    on_diff, off_diff, unsure = _finding(5), _finding(40), _finding(4, "medium")
    (comment,) = review_comments([on_diff, off_diff, unsure], shown, posted=set())
    assert comment["path"] == "README.md" and comment["line"] == 5
    assert comment["side"] == "RIGHT" and "start_line" not in comment
    assert comment["body"].startswith(f"<!-- glowfin-fix:{on_diff.fingerprint} -->")
    assert "```suggestion\nCall `new()`.\n```" in comment["body"]
    assert review_comments([on_diff], shown, posted={on_diff.fingerprint}) == []
    assert len(review_comments([unsure], shown, posted=set(), level="medium")) == 1


def test_a_multi_line_fix_suggests_one_block() -> None:
    finding = _finding(2)
    finding.fix = [
        {"line": 3, "before": "b", "after": "B"},
        {"line": 2, "before": "a", "after": "A"},
    ]
    (comment,) = review_comments([finding], {"README.md": {2, 3}}, posted=set())
    assert (comment["start_line"], comment["line"]) == (2, 3)
    assert "```suggestion\nA\nB\n```" in comment["body"]
    finding.fix = [{"line": 2, "before": "a", "after": "A"}, {"line": 9, "before": "", "after": ""}]
    assert review_comments([finding], {"README.md": {2, 9}}, posted=set()) == []


def test_pr_body_lists_each_fix_as_a_diff() -> None:
    findings = [_finding(9), _finding(3), _finding(5, "medium"), _finding(7, suppressed=True)]
    assert [f.doc_line for f in fixed(findings)] == [3, 9]
    body = pr_body(findings, run_url="https://example.test/run/1")
    assert body.startswith("Glowfin found 2 documentation statements")
    assert "### `README.md:3`" in body and "### `README.md:5`" not in body
    assert "-Call `old()`.\n+Call `new()`." in body
    assert body.rstrip().endswith("Found by [this workflow run](https://example.test/run/1).")


def test_issue_body_is_marked_and_cut_to_size() -> None:
    body = issue_body("# Report\n" + "x" * 70_000, "https://example.test/run/1")
    assert body.startswith(ISSUE_MARKER + "\n# Report")
    assert len(body) < 65_536 and "cut short" in body


def test_fixed_files_command(tmp_path: Path, capsys: object) -> None:
    report = tmp_path / "drift.json"
    other = _finding(2)
    other.doc_file = "docs/guide.md"
    report.write_text(json.dumps({"findings": [_finding(3).to_dict(), other.to_dict()]}))
    assert main(["fixed-files", "--report", str(report)]) == 0
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert out.splitlines() == ["README.md", "docs/guide.md"]


def test_count_what_the_report_lists_or_what_fails(tmp_path: Path, capsys: object) -> None:
    from glowfin.drift.reporter import DriftReporter

    dismissed = _finding(5)
    dismissed.suppressed = True
    findings = [_finding(2), _finding(3, "medium"), _finding(4, "low"), dismissed]
    report = tmp_path / "drift.json"
    report.write_text(json.dumps(DriftReporter(findings).to_json()))
    assert count(report) == 2  # the report lists medium and above
    assert count(report, "high") == 1
    assert count(report, "low") == 3
    assert main(["count", "--report", str(report), "--level", "medium"]) == 0
    assert capsys.readouterr().out == "2\n"  # type: ignore[attr-defined]


A = "9718b996513b22d3"
B = "0123456789abcdef"


def _comment(body: str, who: str = "maintainer", association: str = "MEMBER") -> dict[str, object]:
    return {"body": body, "user": {"login": who}, "author_association": association}


def test_dismissals_from_maintainers_comments() -> None:
    comments = [
        _comment(f"/glowfin dismiss {A} The old name is the migration example."),
        _comment(f"Thanks!\n/glowfin ignore {B}", who="owner", association="OWNER"),
    ]
    assert dismissals(comments) == {
        A: "The old name is the migration example.",
        B: "dismissed by @owner",
    }


def test_only_people_with_write_access_dismiss() -> None:
    comments = [
        _comment(f"/glowfin dismiss {A} spam", who="drive-by", association="NONE"),
        _comment(f"/glowfin dismiss {B} looks fine", association="CONTRIBUTOR"),
        _comment(f"/glowfin dismiss {A} fine", association="COLLABORATOR"),
    ]
    assert set(dismissals(comments)) == {A}


def test_several_ids_restore_and_quoted_commands() -> None:
    comments = [
        _comment(f"/glowfin dismiss {A}, {B} both quote the old flag on purpose"),
        _comment(f"/glowfin restore {B}"),
        _comment(f"```\n/glowfin dismiss {B} inside a code block\n```"),
        _comment(f"> /glowfin dismiss {B} quoted from an earlier comment"),
        _comment("/glowfin dismiss 9718b99 too short"),
        _comment(f"/glowfin dismiss {B}00 too long"),
    ]
    assert dismissals(comments) == {A: "both quote the old flag on purpose"}


def test_writers_github_labels_otherwise_count() -> None:
    comments = [_comment(f"/glowfin dismiss {A} fine", who="private", association="CONTRIBUTOR")]
    assert dismissals(comments) == {}
    assert dismissals(comments, writers={"private"}) == {A: "fine"}


def test_dismissed_command_prints_the_ids(monkeypatch: object, capsys: object) -> None:
    import glowfin.drift.github as github

    pages = {
        "repos/o/r/issues/7/comments": [
            _comment(f"/glowfin dismiss {B} reviewed"),
            _comment(f"/glowfin dismiss {A} ok", who="private", association="CONTRIBUTOR"),
            _comment(f"/glowfin dismiss {A} spam", who="stranger", association="NONE"),
            _comment("Thanks!", who="other", association="NONE"),
        ]
    }
    asked: list[str] = []

    def gh(path: str) -> dict[str, str]:
        asked.append(path)
        return {"permission": "write" if "/private/" in path else "read"}

    monkeypatch.setattr(github, "_pages", lambda path: pages.get(path, []))  # type: ignore[attr-defined]
    monkeypatch.setattr(github, "_gh", gh)  # type: ignore[attr-defined]
    monkeypatch.setattr(github, "_tracking_issue", lambda repo: {"number": 7})  # type: ignore[attr-defined]
    assert main(["dismissed", "--repo", "o/r", "--pr", "7"]) == 0
    assert capsys.readouterr().out.split() == sorted([A, B])  # type: ignore[attr-defined]
    # Only people who wrote a command without a trusted label are asked about.
    assert sorted(asked) == [
        "repos/o/r/collaborators/private/permission",
        "repos/o/r/collaborators/stranger/permission",
    ]
    assert main(["dismissed", "--repo", "o/r"]) == 0  # the tracking issue
    assert capsys.readouterr().out.split() == sorted([A, B])  # type: ignore[attr-defined]
    monkeypatch.setattr(github, "_tracking_issue", lambda repo: None)  # type: ignore[attr-defined]
    assert main(["dismissed", "--repo", "o/r"]) == 0
    assert capsys.readouterr().out == ""  # type: ignore[attr-defined]


def test_gh_returns_json_passes_body_and_raises_on_error(monkeypatch: object) -> None:
    import glowfin.drift.github as github

    calls: list[dict[str, object]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, **kw})
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)  # type: ignore[attr-defined]
    assert _gh("repos/o/r/issues", "-X", "GET") == {"ok": True}
    assert calls[0]["cmd"] == ["gh", "api", "repos/o/r/issues", "-X", "GET"]
    assert calls[0]["input"] is None

    assert _gh("repos/o/r/issues", body={"title": "hi"}) == {"ok": True}
    assert calls[1]["cmd"] == ["gh", "api", "repos/o/r/issues", "--input", "-"]
    assert calls[1]["input"] == json.dumps({"title": "hi"})

    def empty(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="  \n", stderr="")

    monkeypatch.setattr(subprocess, "run", empty)  # type: ignore[attr-defined]
    assert _gh("repos/o/r/issues") is None

    def fail(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad credentials\n")

    monkeypatch.setattr(subprocess, "run", fail)  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError, match=r"gh api repos/o/r/issues: bad credentials"):
        _gh("repos/o/r/issues")


def test_pages_fetches_more_than_one_page(monkeypatch: object) -> None:
    import glowfin.drift.github as github

    seen: list[str] = []

    def fake_gh(path: str) -> list[dict[str, int]]:
        seen.append(path)
        if path.endswith("&page=1"):
            return [{"n": i} for i in range(100)]
        if path.endswith("&page=2"):
            return [{"n": 100}]
        return []

    monkeypatch.setattr(github, "_gh", fake_gh)  # type: ignore[attr-defined]
    items = _pages("repos/o/r/pulls/1/comments?foo=1")
    assert [i["n"] for i in items] == list(range(101))
    assert seen == [
        "repos/o/r/pulls/1/comments?foo=1&per_page=100&page=1",
        "repos/o/r/pulls/1/comments?foo=1&per_page=100&page=2",
    ]


def test_suggest_posts_only_new_fix_comments(monkeypatch: object, tmp_path: Path) -> None:
    import glowfin.drift.github as github

    report = tmp_path / "drift.json"
    on_diff = _finding(5)
    off_diff = _finding(40)
    report.write_text(json.dumps({"findings": [on_diff.to_dict(), off_diff.to_dict()]}))

    page1 = [
        {"body": f"<!-- glowfin-fix:{on_diff.fingerprint} --> old"},
        *[{"body": f"noise {i}"} for i in range(99)],
    ]
    page2 = [{"body": "more noise"}]
    calls: list[tuple[tuple[object, ...], dict[str, object] | None]] = []

    def fake_pages(path: str) -> list[dict[str, object]]:
        if path == "repos/o/r/pulls/9/files":
            return [{"filename": "README.md", "patch": PATCH}]
        if path == "repos/o/r/pulls/9/comments":
            # exercise pagination: 100 on page 1, 1 on page 2
            return page1 + page2
        raise AssertionError(path)

    def fake_gh(*args: object, body: dict[str, object] | None = None) -> None:
        calls.append((args, body))
        return None

    monkeypatch.setattr(github, "_pages", fake_pages)  # type: ignore[attr-defined]
    monkeypatch.setattr(github, "_gh", fake_gh)  # type: ignore[attr-defined]

    # on_diff already posted (on page 1) so nothing new to post
    assert suggest(report, "o/r", 9, "abc123", "high") == 0
    assert calls == []

    # a fresh finding on a commentable line should be posted
    fresh = _finding(3)
    fresh.fix = [{"line": 3, "before": "Another line.", "after": "Changed line."}]
    report.write_text(json.dumps({"findings": [fresh.to_dict(), off_diff.to_dict()]}))
    assert suggest(report, "o/r", 9, "abc123", "high") == 1
    assert len(calls) == 1
    args, body = calls[0]
    assert args == ("repos/o/r/pulls/9/reviews", "-X", "POST")
    assert body is not None
    assert body["commit_id"] == "abc123"
    assert body["event"] == "COMMENT"
    assert body["body"] == "Glowfin found documentation drift with 1 certain fix."
    comments = body["comments"]
    assert isinstance(comments, list) and len(comments) == 1
    assert comments[0]["path"] == "README.md"
    assert comments[0]["line"] == 3
    assert "```suggestion\nChanged line.\n```" in comments[0]["body"]


def test_suggest_returns_zero_when_report_has_no_fixes(monkeypatch: object, tmp_path: Path) -> None:
    import glowfin.drift.github as github

    report = tmp_path / "drift.json"
    nofix = _finding(5)
    nofix.fix = None
    report.write_text(json.dumps({"findings": [nofix.to_dict()]}))

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("should not call GitHub when there are no fixes")

    monkeypatch.setattr(github, "_pages", boom)  # type: ignore[attr-defined]
    monkeypatch.setattr(github, "_gh", boom)  # type: ignore[attr-defined]
    assert suggest(report, "o/r", 1, "sha", "high") == 0


def test_tracking_issue_picks_marked_open_issue(monkeypatch: object) -> None:
    import glowfin.drift.github as github

    def fake_gh(path: str, *args: object, **kwargs: object) -> dict[str, object]:
        assert path == "search/issues"
        assert args == (
            "-X",
            "GET",
            "-f",
            'q=repo:o/r is:issue is:open in:title "Documentation drift"',
        )
        return {
            "items": [
                {"number": 1, "body": "something else"},
                {"number": 2, "body": ISSUE_MARKER + "\ntracked"},
            ]
        }

    monkeypatch.setattr(github, "_gh", fake_gh)  # type: ignore[attr-defined]
    assert _tracking_issue("o/r") == {"number": 2, "body": ISSUE_MARKER + "\ntracked"}


def test_issue_opens_updates_closes_and_noops(monkeypatch: object, tmp_path: Path) -> None:
    import glowfin.drift.github as github

    markdown = tmp_path / "drift.md"
    markdown.write_text("# Drift\n\n- problem\n", encoding="utf-8")
    calls: list[tuple[tuple[object, ...], dict[str, object] | None]] = []

    def fake_gh(*args: object, body: dict[str, object] | None = None) -> None:
        calls.append((args, body))
        return None

    monkeypatch.setattr(github, "_gh", fake_gh)  # type: ignore[attr-defined]

    # no existing issue, problems found -> open
    monkeypatch.setattr(github, "_tracking_issue", lambda repo: None)  # type: ignore[attr-defined]
    assert issue(markdown, "o/r", problems=2, run_url="https://ex/run") == "opened"
    assert calls[0][0] == ("repos/o/r/issues", "-X", "POST")
    opened = calls[0][1]
    assert opened is not None
    assert opened["title"] == "Documentation drift"
    assert str(opened["body"]).startswith(ISSUE_MARKER)
    assert "Updated by [this workflow run](https://ex/run)." in str(opened["body"])

    # existing issue, problems found -> update
    calls.clear()
    monkeypatch.setattr(github, "_tracking_issue", lambda repo: {"number": 77})  # type: ignore[attr-defined]
    assert issue(markdown, "o/r", problems=1, run_url="") == "updated"
    assert calls == [
        (
            ("repos/o/r/issues/77", "-X", "PATCH"),
            {"body": issue_body("# Drift\n\n- problem\n", "")},
        )
    ]

    # existing issue, no problems -> comment + close
    calls.clear()
    assert issue(markdown, "o/r", problems=0, run_url="https://ex/run") == "closed"
    assert calls[0] == (
        ("repos/o/r/issues/77/comments", "-X", "POST"),
        {"body": "No documentation drift is left. Closing."},
    )
    assert calls[1][0] == ("repos/o/r/issues/77", "-X", "PATCH")
    closed = calls[1][1]
    assert closed is not None
    assert closed["state"] == "closed"
    assert closed["state_reason"] == "completed"

    # no existing issue, no problems -> nothing to do
    calls.clear()
    monkeypatch.setattr(github, "_tracking_issue", lambda repo: None)  # type: ignore[attr-defined]
    assert issue(markdown, "o/r", problems=0, run_url="") == "none"
    assert calls == []


def test_main_suggest_issue_pr_body_and_gh_error(
    monkeypatch: object, tmp_path: Path, capsys: object
) -> None:
    import glowfin.drift.github as github

    report = tmp_path / "drift.json"
    report.write_text(json.dumps({"findings": [_finding(3).to_dict()]}))
    markdown = tmp_path / "drift.md"
    markdown.write_text("# report\n", encoding="utf-8")

    # pr-body command prints the body
    assert main(["pr-body", "--report", str(report), "--run-url", "https://ex/run"]) == 0
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "Glowfin found 1 documentation statement" in out
    assert "https://ex/run" in out

    # suggest command uses suggest() and prints count
    monkeypatch.setattr(github, "suggest", lambda *a: 2)  # type: ignore[attr-defined]
    assert main(["suggest", "--report", str(report), "--repo", "o/r", "--pr", "5", "--sha", "abc"]) == 0
    assert capsys.readouterr().out == "Suggested 2 change(s).\n"  # type: ignore[attr-defined]

    # issue command uses issue() and prints action
    monkeypatch.setattr(github, "issue", lambda *a: "updated")  # type: ignore[attr-defined]
    assert main(["issue", "--markdown", str(markdown), "--repo", "o/r", "--problems", "3"]) == 0
    assert capsys.readouterr().out == "Tracking issue: updated.\n"  # type: ignore[attr-defined]

    # a gh error becomes a warning and exit 0 (must not fail the job)
    def boom(*a: object, **kw: object) -> object:
        raise RuntimeError("gh api failed: token can't write")

    monkeypatch.setattr(github, "suggest", boom)  # type: ignore[attr-defined]
    assert main(["suggest", "--report", str(report), "--repo", "o/r", "--pr", "5", "--sha", "abc"]) == 0
    err = capsys.readouterr().err  # type: ignore[attr-defined]
    assert "::warning::gh api failed: token can't write" in err


def test_dismissed_io_handles_no_write_token(monkeypatch: object) -> None:
    import glowfin.drift.github as github

    pages = {
        "repos/o/r/issues/9/comments": [
            _comment(f"/glowfin dismiss {A} from member", who="member", association="CONTRIBUTOR"),
        ]
    }

    def fake_gh(path: str, *args: object, **kwargs: object) -> dict[str, str]:
        if path == "repos/o/r/collaborators/member/permission":
            raise RuntimeError("gh api: forbidden")  # token can't ask
        raise AssertionError(path)

    monkeypatch.setattr(github, "_pages", lambda path: pages.get(path, []))  # type: ignore[attr-defined]
    monkeypatch.setattr(github, "_gh", fake_gh)  # type: ignore[attr-defined]
    # permission check fails closed (RuntimeError -> False) so the command is ignored
    assert github.dismissed("o/r", 9) == {}
