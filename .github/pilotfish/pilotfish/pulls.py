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

A contributor gets one comment that lists the problems, or says that all is in order and what
happens next. It is edited as things change, and welcomes people who are new to the project.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from . import disclosure, pace
from . import review as reviews
from .branch import earlier_heads
from .core import Context, carry_on, is_bot, label_path, parse_time, quiet, shown
from .follow import follow
from .github import GitHubError
from .issues import Outcome, fail
from .releases import FRAGMENT_RE, FRAGMENTS_README

PR_MARKER = "<!-- pilotfish:pull-request -->"
_FIRST_TIMERS = frozenset({"FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER"})
_FAILED = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})
_RAN = frozenset({"success", "failure", "timed_out"})  # a cancelled run may never have started
_RUNS_TRIES = 3
_RUNS_SECONDS = 5.0  # a push's runs appear a moment after it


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
        f"`{shown(name)}` isn't a changelog entry name: use `{folder}/<issue number>.<type>.md`, where "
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


def _unseen(ctx: Context, pr: dict[str, Any]) -> bool:
    """Whether a contributor's pull request is open, and no maintainer or reviewer has commented
    on it or reviewed it yet."""
    number, author = int(pr["number"]), str(pr["user"]["login"])
    if pr.get("state") == "closed" or ctx.is_maintainer(author):
        return False
    said = [*ctx.comments(number), *ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/reviews")]
    users = [entry.get("user") or {} for entry in said]
    people = {str(user.get("login") or "") for user in users if not is_bot(user)}
    return not any(reviews.may_review(ctx, name) for name in people - {"", author})


def comment_text(report: Report, unseen: bool = False) -> str:
    """The check's comment, which says what happens next while the pull request is ``unseen``."""
    if not report.problems:
        lines = ["Thanks for the pull request! The description and files are all in order."]
        if unseen:
            lines[0] += (
                " A maintainer or reviewer will look at your changes and then start the tests."
            )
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


def welcome(ctx: Context, author: str, text: str) -> str:
    """The check's comment on someone's first pull request."""
    main = f"{ctx.repo_url}/blob/main"
    return (
        f"Welcome to Glowfin, @{author}! {text}\n\n"
        f"The [contributing guide]({main}/CONTRIBUTING.md) explains how we work, and the "
        f"[AI policy]({main}/AI_POLICY.md) covers AI tools. Comment `/help` for the commands you "
        "can use."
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
    same = earlier_heads(ctx, pr) if pr.get("state") != "closed" else []
    reviews.on_push(ctx, pr, same)  # a new head: clear a stale /lgtm, set the review status
    _start_again(ctx, pr, same)
    _wait_for_answer(ctx, event, report.explain)
    unseen = _unseen(ctx, pr)
    text = comment_text(report, unseen)
    # On every run, not only for "opened": the labels added above start new runs, which cancel it.
    if pr.get("author_association") in _FIRST_TIMERS:
        text = welcome(ctx, author, text)
    create = bool(report.problems or report.notes) or unseen
    ctx.upsert_comment(int(pr["number"]), PR_MARKER, text, create=create)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)
    own = frozenset({"pull request"})  # this check, still running
    with carry_on("follow this pull request"):
        follow(ctx, pr, same, broken=bool(report.problems), ignore=own, ask=True)
    if report.problems:
        return 1
    # This check passes: if CI finished first, nothing else will try the merge.
    reviews.merge_ready(ctx, [int(pr["number"])], ignore=own)
    return 0


def _pull(ctx: Context, thread: dict[str, Any]) -> dict[str, Any] | None:
    if "pull_request" not in thread:
        return None
    return dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{thread['number']}"))


def _runs(ctx: Context, sha: str) -> list[dict[str, Any]]:
    """The runs of the pull request's own workflows on a commit."""
    runs = ctx.gh.paginate(f"{ctx.gh.base}/actions/runs", key="workflow_runs", head_sha=sha)
    return [run for run in runs if run.get("event") == "pull_request"]


def _start_held(ctx: Context, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Approve the runs GitHub holds until someone has looked at the code; returns them."""
    held = [run for run in runs if "action_required" in (run.get("status"), run.get("conclusion"))]
    for run in held:
        ctx.gh.post(f"{ctx.gh.base}/actions/runs/{run['id']}/approve", None)
    return held


def _start_again(ctx: Context, pr: dict[str, Any], same: list[str]) -> None:
    """Start the tests after an update from the base alone, if they ran on one of the ``same``
    heads: someone looked at this code then, and no other code came in."""
    expected = set(ctx.config.review.workflows)
    if not any(
        run.get("name") in expected
        and (run.get("conclusion") in _RAN or run.get("status") == "in_progress")
        for sha in same
        for run in _runs(ctx, sha)
    ):
        return
    runs: list[dict[str, Any]] = []
    for attempt in range(_RUNS_TRIES):
        if attempt:
            time.sleep(_RUNS_SECONDS)
        runs = _runs(ctx, str(pr["head"]["sha"]))
        if expected <= {run.get("name") for run in runs}:
            break
    try:
        started = _start_held(ctx, runs)
    except GitHubError as exc:  # /test still works
        print(f"::warning::Couldn't start the tests again: {exc}")
        return
    print("Started again:", ", ".join(str(run.get("name")) for run in started) or "nothing")


def test(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    """Run CI on a contributor's pull request: GitHub holds the runs of pull requests from
    outside contributors until someone approves them, and this approves those waiting on the
    latest commit. Each new commit waits again, so new code is always looked at first."""
    pr = _pull(ctx, thread)
    if pr is None:
        return fail("`/test` works on pull requests.")
    if not reviews.may_review(ctx, actor):
        return fail(
            "Only maintainers and the project's reviewers can start the tests, once they've "
            "looked at the changes."
        )
    if actor.lower() == str(pr["user"]["login"]).lower() and not ctx.is_maintainer(actor):
        return fail("Someone else looks at your changes first, and then starts the tests.")
    if pr.get("state") != "open":
        return fail("This pull request isn't open.")
    sha = str(pr["head"]["sha"])
    unseen = reviews.newer_than_comment(ctx, sha)
    if unseen:
        return fail(unseen)
    runs = _runs(ctx, sha)
    waiting = _start_held(ctx, runs)
    present = {str(run.get("name")) for run in runs}
    absent = [f"`{name}`" for name in ctx.config.review.workflows if name not in present]
    if present and absent:  # GitHub's list can leave a run out, and then its checks never finish
        return fail(
            f"GitHub doesn't show a run of {', '.join(absent)} for {sha[:7]}, so I couldn't start "
            "it. Please comment `/test` again in a minute. If it's still missing then, close and "
            "reopen this pull request, which makes new runs and keeps every `/lgtm`, and comment "
            "`/test` once more."
        )
    if not waiting:
        if present:
            return Outcome(message=f"The tests on {sha[:7]} have started already.")
        if pr.get("mergeable") is False:  # GitHub makes no runs then
            return fail(
                f"This branch has conflicts with `{pr['base']['ref']}`, and GitHub doesn't run "
                "the tests until they're fixed."
            )
        return fail(
            f"Nothing is waiting to run on {sha[:7]} yet. If it was pushed a moment ago, try "
            "again in a minute."
        )
    names = ", ".join(sorted({f"`{run.get('name')}`" for run in waiting}))
    return Outcome(message=f"Running {names} on {sha[:7]}. New commits need another `/test`.")


def retest(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _pull(ctx, thread)
    if pr is None:
        return fail("`/retest` works on pull requests.")
    if actor.lower() != str(pr["user"]["login"]).lower() and not reviews.may_review(ctx, actor):
        return fail("Only the author, maintainers and reviewers can run the checks again.")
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
