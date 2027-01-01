"""GitHub integration for the drift Action: suggested changes and a tracking issue.

Run by ``action.yml`` (``python -m glowfin.drift.github <command>``) with the ``gh`` CLI that
GitHub's runners provide:

* ``suggest``: on a pull request, a review comment with a ``suggestion`` block for each certain
  fix on a line the pull request touches, so the author applies it with one click. Comments carry
  the finding's fingerprint, so a later run doesn't repeat them. Fixes on other lines are in the
  pull-request comment's report instead (GitHub only allows review comments on the diff).
* ``issue``: one issue that holds the latest report, opened when drift is found, updated on
  every run, and closed when none is left;
* ``pr-body`` and ``fixed-files``: the description of the pull request that carries the fixes
  ``glowfin drift --fix`` made, and the files it changed;
* ``count``: how many problems a report lists, or how many are at a gate's confidence;
* ``dismissed``: the findings maintainers dismissed with ``/glowfin dismiss <ID> <reason>``
  comments on the pull request (or, outside pull requests, on the tracking issue), one ID per
  line. ``/glowfin restore <ID>`` takes a dismissal back. Only comments by the repository's
  owners, members and collaborators count, so nobody else can silence a finding.

The parts that decide what to post are plain functions, tested without GitHub.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from glowfin.drift.findings import DriftFinding, at_least
from glowfin.utils.lines import split_lines

FIX_MARKER = "<!-- glowfin-fix:{} -->"
ISSUE_MARKER = "<!-- glowfin-drift-issue -->"
ISSUE_TITLE = "Documentation drift"
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_COMMAND_RE = re.compile(
    r"^\s*/glowfin\s+(dismiss|ignore|restore)\s+((?:[0-9a-f]{16}(?![0-9a-zA-Z])[\s,]*)+)(.*)$"
)
_TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_WRITE = frozenset({"admin", "maintain", "write"})
_MAX_BODY = 60_000  # GitHub's limit is 65,536 characters


def diff_lines(patch: str) -> set[int]:
    """The new-file lines a unified diff shows (added and context lines): where GitHub accepts
    review comments."""
    lines: set[int] = set()
    number = 0
    for row in split_lines(patch):
        hunk = _HUNK_RE.match(row)
        if hunk:
            number = int(hunk.group(1))
            continue
        if not number or row.startswith("\\"):
            continue
        if row.startswith("-"):
            continue
        lines.add(number)
        number += 1
    return lines


def review_comments(
    findings: Iterable[DriftFinding],
    commentable: dict[str, set[int]],
    posted: set[str],
    level: str = "high",
) -> list[dict[str, Any]]:
    """Review comments with a suggested change for each certain fix on a commentable line.

    ``commentable`` maps a file to the lines the pull request's diff shows; ``posted`` holds
    the fingerprints already suggested in earlier runs."""
    out = []
    for f in findings:
        if not f.fix or f.suppressed or not at_least(f, level) or f.fingerprint in posted:
            continue
        lines = sorted(e["line"] for e in f.fix)
        if lines != list(range(lines[0], lines[-1] + 1)):
            continue  # a suggestion replaces one block of lines
        shown = commentable.get(f.doc_file, set())
        if not all(n in shown for n in lines):
            continue
        after = "\n".join(e["after"] for e in sorted(f.fix, key=lambda e: e["line"]))
        fence = "````" if "```" in after else "```"
        body = "\n".join(
            [
                FIX_MARKER.format(f.fingerprint),
                f"**Documentation drift:** {f.reason}",
                "",
                f"{fence}suggestion",
                after,
                fence,
            ]
        )
        comment: dict[str, Any] = {"path": f.doc_file, "line": lines[-1], "side": "RIGHT"}
        if len(lines) > 1:
            comment.update(start_line=lines[0], start_side="RIGHT")
        comment["body"] = body
        out.append(comment)
    return out


def fixed(findings: Iterable[DriftFinding], level: str = "high") -> list[DriftFinding]:
    """The findings ``glowfin drift --fix`` fixes at ``level``, in the order of the docs."""
    out = [f for f in findings if f.fix and not f.suppressed and at_least(f, level)]
    return sorted(out, key=lambda f: (f.doc_file, f.doc_line))


def pr_body(findings: Iterable[DriftFinding], level: str = "high", run_url: str = "") -> str:
    """The description of the pull request that carries the fixes."""
    done = fixed(findings, level)
    noun = "statement" if len(done) == 1 else "statements"
    lines = [
        f"Glowfin found {len(done)} documentation {noun} that no longer match the code, each "
        "with a certain fix: a name the code renamed, a file it moved, or a default it changed.",
        "",
    ]
    for f in done:
        lines += [f"### `{f.doc_file}:{f.doc_line}`", "", f.reason, "", "```diff"]
        for edit in f.fix or []:
            lines += [f"-{edit['before']}", f"+{edit['after']}"]
        lines += ["```", ""]
    if run_url:
        lines.append(f"Found by [this workflow run]({run_url}).")
    text = "\n".join(lines)
    return text if len(text) <= _MAX_BODY else text[:_MAX_BODY] + "\n\n... (cut short)\n"


def issue_body(markdown: str, run_url: str = "") -> str:
    """The tracking issue's text: the report, cut to GitHub's limit."""
    text = markdown
    if len(text) > _MAX_BODY:
        text = text[:_MAX_BODY] + "\n\n... (cut short: the full report is in the workflow run)\n"
    footer = f"\n---\nUpdated by [this workflow run]({run_url}).\n" if run_url else ""
    return f"{ISSUE_MARKER}\n{text}{footer}"


def _commands(body: str) -> list[tuple[str, list[str], str]]:
    """The ``/glowfin`` commands in a comment: (verb, IDs, reason), outside code blocks."""
    out = []
    fence = False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        match = None if fence else _COMMAND_RE.match(line)
        if match is not None:
            verb, ids, reason = match.groups()
            out.append((verb, re.findall(r"[0-9a-f]{16}", ids), reason))
    return out


def _login(comment: dict[str, Any]) -> str:
    return str((comment.get("user") or {}).get("login") or "")


def dismissals(comments: Iterable[dict[str, Any]], writers: Iterable[str] = ()) -> dict[str, str]:
    """The findings dismissed by ``/glowfin dismiss <ID>... <reason>`` lines in ``comments``
    (oldest first, as GitHub lists them), with the reason; a later ``/glowfin restore <ID>``
    takes one back. Only comments by the repository's owners, members and collaborators count
    (or by ``writers``: people known to have write access, whom GitHub may label otherwise,
    e.g. members whose membership is private); commands quoted or in code blocks don't."""
    allowed = set(writers)
    out: dict[str, str] = {}
    for comment in comments:
        who = _login(comment)
        if comment.get("author_association") not in _TRUSTED and who not in allowed:
            continue
        for verb, ids, reason in _commands(comment.get("body") or ""):
            for fid in ids:
                if verb == "restore":
                    out.pop(fid, None)
                else:
                    out[fid] = reason.strip() or (f"dismissed by @{who}" if who else "")
    return out


# --- GitHub calls (through the gh CLI) ------------------------------------------------------


def _gh(*args: str, body: dict[str, Any] | None = None) -> Any:
    command = ["gh", "api", *args]
    if body is not None:
        command += ["--input", "-"]
    done = subprocess.run(
        command,
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"gh api {args[0]}: {done.stderr.strip() or done.stdout.strip()}")
    return json.loads(done.stdout) if done.stdout.strip() else None


def _pages(path: str) -> list[Any]:
    out: list[Any] = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        batch = _gh(f"{path}{sep}per_page=100&page={page}")
        if not batch:
            return out
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def _load(report: Path) -> list[DriftFinding]:
    data = json.loads(report.read_text(encoding="utf-8"))
    return [DriftFinding.from_dict(f) for f in data.get("findings", [])]


def count(report: Path, level: str | None = None) -> int:
    """How many problems a JSON report has at ``level`` or above, or (no level) how many it
    lists: those at its own ``min_confidence``, dismissed ones left out."""
    from glowfin.drift.reporter import DriftReporter

    found = DriftReporter.from_json(json.loads(report.read_text(encoding="utf-8")))
    return len(found.failing(level) if level else found.problems)


def suggest(report: Path, repo: str, pr: int, sha: str, level: str) -> int:
    findings = _load(report)
    if not any(f.fix for f in findings):
        return 0
    files = _pages(f"repos/{repo}/pulls/{pr}/files")
    commentable = {f["filename"]: diff_lines(f.get("patch") or "") for f in files}
    existing = _pages(f"repos/{repo}/pulls/{pr}/comments")
    posted = {
        m.group(1)
        for c in existing
        for m in [re.search(r"<!-- glowfin-fix:([0-9a-f]+) -->", c.get("body") or "")]
        if m
    }
    comments = review_comments(findings, commentable, posted, level)
    if not comments:
        return 0
    noun = "fix" if len(comments) == 1 else "fixes"
    _gh(
        f"repos/{repo}/pulls/{pr}/reviews",
        "-X",
        "POST",
        body={
            "commit_id": sha,
            "event": "COMMENT",
            "body": f"Glowfin found documentation drift with {len(comments)} certain {noun}.",
            "comments": comments,
        },
    )
    return len(comments)


def _tracking_issue(repo: str) -> dict[str, Any] | None:
    query = f'repo:{repo} is:issue is:open in:title "{ISSUE_TITLE}"'
    found = _gh("search/issues", "-X", "GET", "-f", f"q={query}") or {}
    return next(
        (i for i in found.get("items", []) if (i.get("body") or "").startswith(ISSUE_MARKER)),
        None,
    )


def dismissed(repo: str, number: int | None) -> dict[str, str]:
    """Dismissals in the comments of pull request ``number``, or of the tracking issue."""
    if number is None:
        tracking = _tracking_issue(repo)
        if tracking is None:
            return {}
        number = int(tracking["number"])
    comments = _pages(f"repos/{repo}/issues/{number}/comments")
    # GitHub may label a member whose membership is private as a contributor: ask about the
    # people who wrote a command without a trusted label.
    unsure = {
        _login(c)
        for c in comments
        if c.get("author_association") not in _TRUSTED
        and _login(c)
        and _commands(c.get("body") or "")
    }
    return dismissals(comments, {who for who in unsure if _can_write(repo, who)})


def _can_write(repo: str, login: str) -> bool:
    try:
        found = _gh(f"repos/{repo}/collaborators/{login}/permission") or {}
    except RuntimeError:  # not a collaborator, or the token may not ask
        return False
    return str(found.get("permission") or "") in _WRITE


def issue(markdown: Path, repo: str, problems: int, run_url: str) -> str:
    """Open, update or close the tracking issue (``problems``: how many the report lists);
    returns what was done."""
    current = _tracking_issue(repo)
    body = issue_body(markdown.read_text(encoding="utf-8"), run_url)
    if problems == 0:
        if current is None:
            return "none"
        _gh(
            f"repos/{repo}/issues/{current['number']}/comments",
            "-X",
            "POST",
            body={"body": "No documentation drift is left. Closing."},
        )
        _gh(
            f"repos/{repo}/issues/{current['number']}",
            "-X",
            "PATCH",
            body={"state": "closed", "state_reason": "completed", "body": body},
        )
        return "closed"
    if current is None:
        _gh(f"repos/{repo}/issues", "-X", "POST", body={"title": ISSUE_TITLE, "body": body})
        return "opened"
    _gh(f"repos/{repo}/issues/{current['number']}", "-X", "PATCH", body={"body": body})
    return "updated"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m glowfin.drift.github")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("suggest", help="suggested changes on a pull request")
    s.add_argument("--report", type=Path, required=True)
    s.add_argument("--repo", required=True)
    s.add_argument("--pr", type=int, required=True)
    s.add_argument("--sha", required=True)
    s.add_argument("--level", default="high", choices=["high", "medium"])
    i = sub.add_parser("issue", help="keep one tracking issue with the report")
    i.add_argument("--markdown", type=Path, required=True)
    i.add_argument("--repo", required=True)
    i.add_argument("--problems", type=int, required=True)
    i.add_argument("--run-url", default="")
    b = sub.add_parser("pr-body", help="the description of the pull request with the fixes")
    b.add_argument("--report", type=Path, required=True)
    b.add_argument("--level", default="high", choices=["high", "medium"])
    b.add_argument("--run-url", default="")
    f = sub.add_parser("fixed-files", help="the files the fixes changed, one per line")
    f.add_argument("--report", type=Path, required=True)
    f.add_argument("--level", default="high", choices=["high", "medium"])
    d = sub.add_parser("dismissed", help="IDs dismissed in maintainers' comments")
    d.add_argument("--repo", required=True)
    d.add_argument("--pr", type=int, help="the pull request (default: the tracking issue)")
    c = sub.add_parser("count", help="how many problems a report lists")
    c.add_argument("--report", type=Path, required=True)
    c.add_argument(
        "--level",
        choices=["high", "medium", "low"],
        help="count those at this confidence or above (default: what the report lists)",
    )
    args = parser.parse_args(argv)
    if args.command == "pr-body":
        print(pr_body(_load(args.report), args.level, args.run_url))
        return 0
    if args.command == "count":
        print(count(args.report, args.level))
        return 0
    if args.command == "fixed-files":
        for name in sorted({f.doc_file for f in fixed(_load(args.report), args.level)}):
            print(name)
        return 0
    try:
        if args.command == "dismissed":
            for fid in sorted(dismissed(args.repo, args.pr)):
                print(fid)
            return 0
        if args.command == "suggest":
            made = suggest(args.report, args.repo, args.pr, args.sha, args.level)
            print(f"Suggested {made} change(s).")
        else:
            print(
                f"Tracking issue: {issue(args.markdown, args.repo, args.problems, args.run_url)}."
            )
    except RuntimeError as exc:
        print(f"::warning::{exc}", file=sys.stderr)
        return 0  # reporting must not fail the job; the check step decides that
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
