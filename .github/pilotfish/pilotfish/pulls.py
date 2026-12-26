"""The pull request check, labels and welcome, and the ``/retest`` and ``/update`` commands.

The check is one job, "Pilotfish / pull request", that fails until the pull request is in order:

- its title is a conventional commit (``fix(drift): ...``), because the title becomes the commit
  on ``main`` when it is squash-merged;
- a contributor's pull request says which issue it fixes (``Fixes #12``), and that issue isn't
  claimed by someone else;
- a change users will notice (``feat``, ``fix``, ``perf`` or a ``!``) adds a changelog entry in
  ``changelog.d/``, unless a maintainer adds the ``skip-changelog`` label;
- the "AI use" section is filled in (disclosure.py);
- someone who opens several pull requests in a day has explained the big AI-assisted ones in a
  comment, in their own words. Until then the pull request carries the ``needs-info`` label,
  which makes their next comment run this check again. A review does away with the question.

Problems are listed in one comment that is edited as they are fixed.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from . import disclosure, pace
from . import review as reviews
from .core import Context, is_bot, label_path, parse_time, quiet
from .github import GitHubError
from .issues import Outcome, fail
from .releases import FRAGMENT_RE, FRAGMENTS_README

PR_MARKER = "<!-- pilotfish:pull-request -->"
WELCOME_MARKER = "<!-- pilotfish:welcome -->"
_FIRST_TIMERS = frozenset({"FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER"})
_FAILED = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})


_EXPLAIN = (
    "in your own words what was wrong, how your change fixes it, and what you checked yourself. "
    "Please write it without AI, a few lines are enough."
)
_EXPLAINED_WORDS = 30
# What isn't the author's own words in a comment: quotes, code, commands and links.
_NOT_OWN_RE = re.compile(
    r"<!--.*?-->|^[ \t]*(```|~~~).*?(^[ \t]*\1|\Z)|^[ \t]*[>/].*?$|https?://\S+", re.M | re.S
)
_WORD_RE = re.compile(r"[\u3040-\u9fff]|\w+")  # Chinese and Japanese have no spaces between words


@dataclass
class Report:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)  # to add
    size: str = ""
    evidence: list[str] = field(default_factory=list)  # signs of AI tools in the commits
    explain: bool = False  # waiting for the author to explain the change in a comment


def title_problem(title: str, types: list[str]) -> str:
    pattern = rf"^({'|'.join(map(re.escape, types))})(\([^()\s]+\))?!?: \S"
    if re.match(pattern, title):
        return ""
    return (
        "Write the title as a conventional commit, `type(scope): what it does`, for example "
        "`fix(drift): skip vendored folders`. The title becomes the commit message on `main`. "
        "Types: " + ", ".join(f"`{t}`" for t in types) + "."
    )


def _title_type(title: str) -> tuple[str, bool]:
    match = re.match(r"^([a-z]+)(\([^()\s]+\))?(!)?:", title)
    return (match.group(1), bool(match.group(3))) if match else ("", False)


def linked_issues(body: str | None, repo: str) -> list[int]:
    """Issues a description says it fixes: ``Fixes #12``, ``closes <issue URL>`` and so on."""
    pattern = (
        r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+"
        rf"(?:#|https://github\.com/{re.escape(repo)}/issues/)(\d+)\b"
    )
    text = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    return list(dict.fromkeys(int(n) for n in re.findall(pattern, text, re.I)))


def area_labels(files: list[dict[str, Any]], areas: dict[str, list[str]]) -> list[str]:
    names = [str(f.get("filename")) for f in files]
    return [
        label
        for label, prefixes in areas.items()
        if any(name.startswith(tuple(prefixes)) for name in names)
    ]


def size_label(files: list[dict[str, Any]], sizes: dict[str, int], ignore: list[str]) -> str:
    lines = sum(
        int(f.get("additions") or 0) + int(f.get("deletions") or 0)
        for f in files
        if not str(f.get("filename")).startswith(tuple(ignore))
    )
    for suffix, limit in sorted(sizes.items(), key=lambda item: item[1]):
        if lines < limit:
            return f"size/{suffix}"
    return "size/XL"


def _changelog_problems(
    ctx: Context, title: str, files: list[dict[str, Any]], labels: set[str]
) -> list[str]:
    folder = ctx.config.releases.fragments
    entries = [
        str(f["filename"])
        for f in files
        if str(f["filename"]).startswith(folder + "/")
        and f.get("status") != "removed"
        and PurePosixPath(str(f["filename"])).name != FRAGMENTS_README
    ]
    problems = [
        f"`{name}` isn't a changelog entry name: use `{folder}/<issue number>.<type>.md`, where "
        "the type is added, changed, deprecated, removed, fixed, security or breaking."
        for name in entries
        if not FRAGMENT_RE.match(PurePosixPath(name).name)
    ]
    kind, breaking = _title_type(title)
    rules = ctx.config.pulls
    if (kind in rules.changelog_types or breaking) and not entries:
        if rules.skip_changelog_label not in labels:
            problems.append(
                f"Add a changelog entry: a file `{folder}/<issue number>.<type>.md` with a "
                f"sentence or two for users, such as `{folder}/12.fixed.md` "
                f"([how]({ctx.repo_url}/blob/main/{folder}/{FRAGMENTS_README})). If users won't "
                f"notice this change, a maintainer can add the `{rules.skip_changelog_label}` "
                "label instead."
            )
    return problems


def _issue_problems(
    ctx: Context, pr: dict[str, Any], author: str, labels: set[str], report: Report
) -> None:
    rules = ctx.config.pulls
    numbers = linked_issues(pr.get("body"), ctx.gh.repo)
    contributor = not ctx.is_maintainer(author)
    if not numbers:
        if rules.require_issue and contributor and rules.no_issue_label not in labels:
            report.problems.append(
                "Say which issue this fixes with a line like `Fixes #12` in the description. "
                "For a small fix without an issue, a maintainer can add the "
                f"`{rules.no_issue_label}` label."
            )
        return
    for number in numbers[:5]:
        try:
            issue = ctx.gh.get(f"{ctx.gh.base}/issues/{number}")
        except GitHubError as exc:
            if exc.status != 404:
                raise
            report.problems.append(f"#{number} doesn't exist.")
            continue
        if "pull_request" in issue:
            report.problems.append(f"#{number} is a pull request, not an issue.")
            continue
        holders = [str(a["login"]) for a in issue.get("assignees") or []]
        if holders and author.lower() not in {h.lower() for h in holders}:
            names = ", ".join(quiet(h) for h in holders)
            report.problems.append(
                f"#{number} is assigned to {names}. Please agree with them on the issue first, "
                "or pick an issue that's free."
            )
        elif not holders and contributor:
            report.notes.append(
                f"#{number} has no assignee: comment `/assign` on it so others know it's taken."
            )


def _explained(ctx: Context, number: int, author: str) -> bool:
    for comment in ctx.comments(number):
        if str((comment.get("user") or {}).get("login") or "").lower() == author.lower():
            own = _NOT_OWN_RE.sub("", str(comment.get("body") or "").replace("\r", ""))
            if len(_WORD_RE.findall(own)) >= _EXPLAINED_WORDS:
                return True
    return False


def _needs_explaining(ctx: Context, pr: dict[str, Any], report: Report, labels: set[str]) -> bool:
    """Several big AI-assisted pull requests in a day are more than anyone reads closely, so
    their author says in their own words what each does."""
    rules = ctx.config.pulls
    number, author = int(pr["number"]), str(pr["user"]["login"])
    opened = parse_time(pr.get("created_at"))
    if (
        rules.explain_from <= 0
        or opened is None
        or report.size.removeprefix("size/") not in rules.explain_sizes
        or disclosure.LABEL not in labels | set(report.labels)
        or ctx.can_triage(author)
        or pace.opened_that_day(ctx, author, number, opened) + 1 < rules.explain_from
        or _explained(ctx, number, author)
    ):
        return False
    given = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/reviews")
    people = {str((review.get("user") or {}).get("login") or "") for review in given}
    return not any(reviews.may_review(ctx, name) for name in people if name)


def _wait_for_answer(ctx: Context, event: dict[str, Any], explain: bool) -> None:
    """Keep the ``needs-info`` label on while the question is open: with it, the author's next
    comment takes it off again (__main__.py), and that starts this check."""
    pr = event["pull_request"]
    number, label = int(pr["number"]), ctx.config.issues.needs_info_label
    waiting = any(str(x.get("name")) == label for x in pr.get("labels") or [])
    if explain and not waiting:
        if event.get("action") == "unlabeled" and (event.get("label") or {}).get("name") == label:
            who = pr["user"]["login"]  # they answered, but with only a few words
            ctx.comment(number, f"Thanks, @{who}! Can you tell us a little more? Say {_EXPLAIN}")
        ctx.ensure_label(label, "D4C5F9", "Waiting for details from the author")
        ctx.gh.post(f"{ctx.gh.base}/issues/{number}/labels", {"labels": [label]})
    elif waiting and not explain:
        asked = any(ctx.mine(c) and _EXPLAIN in str(c.get("body")) for c in ctx.comments(number))
        if asked:  # reviewed, or made smaller; a label someone else added stays
            ctx.gh.delete(label_path(ctx.gh.base, number, label))


def review(ctx: Context, pr: dict[str, Any]) -> Report:
    """Everything the check says about a pull request, without changing anything."""
    number = int(pr["number"])
    author = str(pr["user"]["login"])
    title = str(pr.get("title") or "")
    labels = {str(label["name"]) for label in pr.get("labels") or []}
    files = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/files")
    commits = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/commits")
    rules = ctx.config.pulls

    report = Report()
    problem = title_problem(title, rules.title_types)
    if problem:
        report.problems.append(problem)
    _issue_problems(ctx, pr, author, labels, report)
    report.problems += _changelog_problems(ctx, title, files, labels)

    verdict = disclosure.decide(
        disclosure.parse_disclosure(pr.get("body")),
        disclosure.find_ai_marks(commits, str(pr["head"]["ref"]), author),
    )
    report.problems += verdict.problems
    report.evidence = verdict.evidence
    if verdict.label:
        report.labels.append(disclosure.LABEL)
    report.labels += area_labels(files, rules.areas)
    report.size = size_label(files, rules.sizes, rules.size_ignore)
    report.explain = _needs_explaining(ctx, pr, report, labels)
    if report.explain:
        report.problems.append(
            "This is a big change, so please help us understand it: in your next comment here, "
            f"say {_EXPLAIN}"
        )
    return report


def comment_text(report: Report) -> str:
    if not report.problems:
        lines = ["Everything in this pull request's description and files is in order. Thanks!"]
        if report.notes:  # worth saying even when nothing blocks it
            lines += ["", *[f"Note: {note}" for note in report.notes]]
        return "\n".join(lines)
    lines = [
        "Thanks for the pull request! Before review, please sort out:",
        "",
        *[f"- {problem}" for problem in report.problems],
    ]
    if report.evidence:
        lines += [
            "",
            "Signs of an AI tool in the commits:",
            "",
            *[f"- {e}" for e in report.evidence],
        ]
    if report.notes:
        lines += ["", *[f"Note: {note}" for note in report.notes]]
    lines += ["", "I check again when you push, edit the description or a label changes."]
    return "\n".join(lines)


def welcome_text(ctx: Context, author: str) -> str:
    url = ctx.repo_url
    return (
        f"Welcome, @{author}, and thanks for your first pull request to Glowfin! A maintainer "
        "will review it within a few working days, and start the tests (CI) once they've looked "
        "at the changes. Meanwhile the check below says if anything needs changing. The [contributing guide]({url}/blob/main/CONTRIBUTING.md) has the "
        f"details, and the [AI policy]({url}/blob/main/AI_POLICY.md) covers AI tools. Comment "
        "`/help` for the commands you can use."
    )


def _apply_labels(ctx: Context, pr: dict[str, Any], report: Report) -> None:
    number = int(pr["number"])
    current = {str(label["name"]) for label in pr.get("labels") or []}
    wanted = [*report.labels, report.size]
    for name in wanted:
        if name in current:
            continue
        if name == disclosure.LABEL:
            ctx.ensure_label(name, disclosure.LABEL_COLOUR, disclosure.LABEL_DESCRIPTION)
        elif name.startswith("size/"):
            ctx.ensure_label(name, "EDEDED", "How many lines the pull request changes")
        else:
            prefixes = ", ".join(ctx.config.pulls.areas.get(name, []))
            ctx.ensure_label(name, "C5DEF5", f"Changes under {prefixes}"[:100])
    missing = [name for name in wanted if name not in current]
    if missing:
        ctx.gh.post(f"{ctx.gh.base}/issues/{number}/labels", {"labels": missing})
    for name in current:
        if name.startswith("size/") and name != report.size:
            try:
                ctx.gh.delete(label_path(ctx.gh.base, number, name))
            except GitHubError:
                pass


def run_check(ctx: Context, event: dict[str, Any]) -> int:
    """The "Pilotfish / pull request" job: exits 1 while the pull request has problems."""
    pr = event["pull_request"]
    author = str(pr["user"]["login"])
    if is_bot(pr.get("user")) or author in disclosure.SKIPPED_BOTS:
        print(f"Skipping a pull request by {author}.")
        return 0
    if pace.hold_back(ctx, event):
        print(f"{author} is over the limit for new pull requests ([pace] in the settings).")
        return 1
    report = review(ctx, pr)
    _apply_labels(ctx, pr, report)
    reviews.on_push(ctx, pr)  # a new head commit: clear a stale /lgtm, set the review status
    if event.get("action") == "opened" and pr.get("author_association") in _FIRST_TIMERS:
        ctx.upsert_comment(int(pr["number"]), WELCOME_MARKER, welcome_text(ctx, author))
    _wait_for_answer(ctx, event, report.explain)
    text = comment_text(report)
    ctx.upsert_comment(
        int(pr["number"]), PR_MARKER, text, create=bool(report.problems or report.notes)
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)
    if report.problems:
        return 1
    # This check passes: if CI finished first, nothing else will try the merge.
    reviews.merge_ready(ctx, [int(pr["number"])], ignore=frozenset({"pull request"}))
    return 0


def _pull(ctx: Context, thread: dict[str, Any]) -> dict[str, Any] | None:
    if "pull_request" not in thread:
        return None
    return dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{thread['number']}"))


def test(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    """Run CI on a contributor's pull request: GitHub holds the runs of pull requests from
    outside contributors until a maintainer approves them, and this approves those waiting on
    the latest commit. Each new commit waits again, so new code is always looked at first."""
    pr = _pull(ctx, thread)
    if pr is None:
        return fail("`/test` works on pull requests.")
    if not ctx.is_maintainer(actor):
        return fail("Only maintainers can start the tests, once they've looked at the changes.")
    if pr.get("state") != "open":
        return fail("This pull request isn't open.")
    sha = str(pr["head"]["sha"])
    runs = ctx.gh.paginate(f"{ctx.gh.base}/actions/runs", key="workflow_runs", head_sha=sha)
    waiting = [
        run
        for run in runs
        if "action_required" in (run.get("status"), run.get("conclusion"))
        and run.get("event") == "pull_request"
    ]
    if not waiting:
        if any(run.get("event") == "pull_request" for run in runs):
            return Outcome(message=f"The tests on {sha[:7]} have started already.")
        return fail(
            f"Nothing is waiting to run on {sha[:7]} yet. If it was pushed a moment ago, try "
            "again in a minute."
        )
    for run in waiting:
        ctx.gh.post(f"{ctx.gh.base}/actions/runs/{run['id']}/approve", None)
    names = ", ".join(sorted({f"`{run.get('name')}`" for run in waiting}))
    return Outcome(message=f"Running {names} on {sha[:7]}. New commits need another `/test`.")


def retest(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _pull(ctx, thread)
    if pr is None:
        return fail("`/retest` works on pull requests.")
    if actor.lower() != str(pr["user"]["login"]).lower() and not ctx.is_maintainer(actor):
        return fail("Only the author or a maintainer can run the checks again.")
    sha = str(pr["head"]["sha"])
    runs = ctx.gh.get(f"{ctx.gh.base}/actions/runs", head_sha=sha, per_page=100)
    latest: dict[int, dict[str, Any]] = {}
    for run in runs.get("workflow_runs") or []:  # newest first
        latest.setdefault(int(run["workflow_id"]), run)
    failed = [run for run in latest.values() if run.get("conclusion") in _FAILED]
    if not failed:
        return fail(f"Nothing has failed on the latest commit ({sha[:7]}).")
    for run in failed:
        ctx.gh.post(f"{ctx.gh.base}/actions/runs/{run['id']}/rerun-failed-jobs")
    names = ", ".join(f"`{run.get('name')}`" for run in failed)
    return Outcome(message=f"Running the failed jobs of {names} again.")


def update(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _pull(ctx, thread)
    if pr is None:
        return fail("`/update` works on pull requests.")
    if actor.lower() != str(pr["user"]["login"]).lower() and not ctx.is_maintainer(actor):
        return fail("Only the author or a maintainer can update the branch.")
    base = str(pr["base"]["ref"])
    try:
        ctx.gh.put(
            f"{ctx.gh.base}/pulls/{pr['number']}/update-branch",
            {"expected_head_sha": pr["head"]["sha"]},
        )
    except GitHubError as exc:
        if exc.status in (403, 422):
            return fail(
                f"I couldn't bring the branch up to date with `{base}` ({exc}). If there are "
                f"conflicts, merge `{base}` into your branch locally and resolve them."
            )
        raise
    return Outcome(message=f"Merging the latest `{base}` into this branch.")
