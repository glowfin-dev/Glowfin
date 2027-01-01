"""Tests for what the drift Action posts to GitHub (no GitHub calls)."""

from __future__ import annotations

import json
from pathlib import Path

from glowfin.drift.findings import DriftFinding
from glowfin.drift.github import (
    ISSUE_MARKER,
    count,
    diff_lines,
    dismissals,
    fixed,
    issue_body,
    main,
    pr_body,
    review_comments,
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


def test_diff_lines_count_form_feeds_as_part_of_a_line() -> None:
    patch = "@@ -1,2 +1,3 @@\n a\x0cb\n+new line\n c\n"
    assert diff_lines(patch) == {1, 2, 3}
