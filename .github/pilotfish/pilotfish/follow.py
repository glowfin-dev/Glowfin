"""Following a contributor's pull request until it's merged.

- **Whose turn it is**, as a label: ``waiting-for-author`` after a review, or while a check fails
  or the branch has conflicts; ``needs-review`` when a reviewer is next. When the author pushes
  after a review, that reviewer is asked for another one.
- **Failed tests and conflicts** are told to the author, with what to do.
- **A first merged pull request** gets a thank-you with where to go next.

GitHub starts nothing Pilotfish could act on when a review is submitted on a pull request from a
fork, or when ``main`` moves into a conflict, so ``sweep`` looks at every open pull request once
an hour. It also tries a merge again that only waited for such a review.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

from . import disclosure
from . import review as reviews
from .branch import earlier_heads
from .core import Context, carry_on, is_bot, label_path, parse_time, shown
from .github import GitHubError
from .issues import search

CONFLICTS_MARKER = "<!-- pilotfish:conflicts -->"
THANKS_MARKER = "<!-- pilotfish:thanks -->"
PR_CHECK = "pull request"  # the job that checks the title, description and files
PR_MARKER = "<!-- pilotfish:pull-request -->"  # its comment
SORT_OUT = "Before review, please sort out:"  # what that says when it found problems
_STANDING = "<!-- pilotfish:conflicts-standing -->"
_FAILED = frozenset({"failure", "timed_out"})
_THANK_WITHIN = timedelta(days=1)
_RAN = frozenset({"success", "failure", "timed_out"})  # a cancelled run may never have started
_RUNS_TRIES = 3
_RUNS_SECONDS = 5.0  # a push's runs appear a moment after it
_MERGEABLE_TRIES = 3
_MERGEABLE_SECONDS = 3.0


def by_contributor(ctx: Context, pr: dict[str, Any]) -> bool:
    """Whether it's from a person who isn't a maintainer: maintainers and bots need no telling."""
    author = str(pr["user"]["login"])
    ours = is_bot(pr.get("user")) or author in disclosure.SKIPPED_BOTS
    return not ours and not ctx.is_maintainer(author)


def _settled(ctx: Context, pr: dict[str, Any]) -> dict[str, Any]:
    """The pull request with ``mergeable`` known, if GitHub gets there soon: it works that out
    after a push, once someone asks."""
    for attempt in range(_MERGEABLE_TRIES):
        if pr.get("mergeable") is not None or pr.get("state") == "closed":
            break
        if attempt:
            time.sleep(_MERGEABLE_SECONDS)
        pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{pr['number']}"))
    return pr


def _only_commands(body: Any) -> bool:
    lines = [line.strip() for line in str(body or "").splitlines() if line.strip()]
    return bool(lines) and all(line.startswith("/") for line in lines)


# --- whose turn it is ---------------------------------------------------------------------------


def _told_to_fix(ctx: Context, number: int, sha: str) -> bool:
    """Whether the pull request check found problems. It can also fail by itself, like when
    GitHub doesn't answer, and then the author has nothing to do."""
    told = [c for c in ctx.comments(number) if ctx.marked(c, PR_MARKER)]
    return bool(told) and SORT_OUT in told[-1]["body"] and PR_CHECK in reviews.checks(ctx, sha)[0]


def _tests_failed(ctx: Context, sha: str) -> bool:
    """Whether the newest tests failed in a way that ``tests_finished`` tells the author."""
    newest: dict[str, dict[str, Any]] = {}
    for run in sorted(reviews.test_runs(ctx, sha), key=lambda run: int(run.get("id") or 0)):
        newest[str(run.get("name"))] = run
    return any(
        name in ctx.config.review.workflows and run.get("conclusion") == "failure"
        for name, run in newest.items()
    )


def whose_turn(
    ctx: Context,
    pr: dict[str, Any],
    same: list[str],
    broken: bool | None = None,
) -> tuple[str, list[str]]:
    """``"author"``, ``"reviewer"`` or ``""`` (nobody's in particular), and the reviewers who
    haven't seen what the author pushed after their review. ``same``: the earlier heads with the
    same change (branch.py). ``broken``: whether the pull request check, still running, has
    found problems."""
    number, head = int(pr["number"]), str(pr["head"]["sha"])
    author = str(pr["user"]["login"]).lower()
    labels = {str(label["name"]) for label in pr.get("labels") or []}
    if pr.get("draft"):
        return "", []
    if broken or pr.get("mergeable") is False or ctx.config.issues.needs_info_label in labels:
        return "author", []
    # Only what the author was told about: another check may fail for reasons of its own.
    if broken is None and _told_to_fix(ctx, number, head) or _tests_failed(ctx, head):
        return "author", []
    happy = {mark.by.lower() for mark in reviews.current(ctx, pr).reviewed(head)}
    if len(happy) >= reviews.lgtms_needed(ctx, pr):
        return "", []

    given = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/reviews")  # oldest first
    newest: dict[str, dict[str, Any]] = {}
    for review in given:
        login = str((review.get("user") or {}).get("login") or "")
        if login and login.lower() not in happy | {author} and reviews.may_review(ctx, login):
            newest[login] = review
    seen = {
        who: review.get("state")
        for who, review in newest.items()
        if review.get("commit_id") in [head, *same]
    }
    if not {"CHANGES_REQUESTED", "COMMENTED"} & set(seen.values()):
        behind = [who for who in newest if who not in seen]
        return "reviewer", [who for who in behind if newest[who].get("state") != "DISMISSED"]

    words = [
        (str(said.get("created_at") or said.get("submitted_at") or ""), who)
        for said in [*ctx.comments(number), *given]
        if not _only_commands(said.get("body"))
        for who in [str((said.get("user") or {}).get("login") or "").lower()]
        if who == author or (who and reviews.may_review(ctx, who))
    ]
    if max(words, default=("", ""))[1] == author:
        return "", []  # they answered: a question for the reviewer, or a promise
    return "author", []


def follow(
    ctx: Context,
    pr: dict[str, Any],
    same: list[str] | None,
    broken: bool | None = None,
    ask: bool = False,
) -> None:
    """Put the label on that says whose turn it is, and ask reviewers to look again when they're
    next: with ``ask``, and whenever ``needs-review`` is put on."""
    if not by_contributor(ctx, pr):
        return
    pr = _settled(ctx, pr)
    if pr.get("state") == "closed":
        return
    number, rules = int(pr["number"]), ctx.config.review
    present = {str(label["name"]) for label in pr.get("labels") or []}
    if same is None or pr.get("mergeable") is None:  # a later look knows more
        if ask and rules.needs_review_label in present:  # and asks when it puts this back on
            ctx.gh.delete(label_path(ctx.gh.base, number, rules.needs_review_label))
        return
    turn, again = whose_turn(ctx, pr, same, broken)
    if ask or rules.needs_review_label not in present:
        reviews.ask_for_review(ctx, pr, again)
    for who, name, colour, description in (
        ("author", rules.waiting_label, "FEF2C0", "The author is next"),
        ("reviewer", rules.needs_review_label, "0052CC", "A maintainer or reviewer is next"),
    ):
        if who == turn and name not in present:
            ctx.ensure_label(name, colour, description)
            ctx.gh.post(f"{ctx.gh.base}/issues/{number}/labels", {"labels": [name]})
        elif who != turn and name in present:
            try:
                ctx.gh.delete(label_path(ctx.gh.base, number, name))
            except GitHubError:
                pass


# --- starting the tests -------------------------------------------------------------------------


def start_held(ctx: Context, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Approve the runs GitHub holds until someone has looked at the code; returns them."""
    held = [run for run in runs if "action_required" in (run.get("status"), run.get("conclusion"))]
    for run in held:
        ctx.gh.post(f"{ctx.gh.base}/actions/runs/{run['id']}/approve", None)
    return held


def start_again(
    ctx: Context, pr: dict[str, Any], same: list[str], tries: int = _RUNS_TRIES
) -> None:
    """Start the tests after an update from the base alone, if they ran on one of the ``same``
    heads: someone looked at this code then, and no other code came in."""
    expected = set(ctx.config.review.workflows)
    if not any(
        run.get("name") in expected
        and (run.get("conclusion") in _RAN or run.get("status") == "in_progress")
        for sha in same
        for run in reviews.test_runs(ctx, sha)
    ):
        return
    runs: list[dict[str, Any]] = []
    for attempt in range(tries):
        if attempt:
            time.sleep(_RUNS_SECONDS)
        runs = reviews.test_runs(ctx, str(pr["head"]["sha"]))
        if expected <= {run.get("name") for run in runs}:
            break
    started = start_held(ctx, runs)
    print("Started again:", ", ".join(str(run.get("name")) for run in started) or "nothing")


# --- failed tests and conflicts -----------------------------------------------------------------


def tests_finished(ctx: Context, run: dict[str, Any], numbers: list[int]) -> None:
    """Tell the author which tests failed, once per commit, and when they pass after all."""
    if str(run.get("name")) not in ctx.config.review.workflows:
        return
    sha = str(run.get("head_sha"))
    marker = f"<!-- pilotfish:tests {sha} -->"
    passed = run.get("conclusion") == "success"
    for number in numbers:
        pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}"))
        if pr.get("state") != "open" or pr["head"]["sha"] != sha or not by_contributor(ctx, pr):
            continue
        if passed:
            ctx.upsert_comment(number, marker, f"The tests pass on {sha[:7]} now.", create=False)
            continue
        jobs = ctx.gh.paginate(f"{ctx.gh.base}/actions/runs/{run['id']}/jobs", key="jobs")
        failed = [
            f"- [`{shown(job.get('name'))[:100]}`]({job.get('html_url')})"
            for job in jobs
            if job.get("conclusion") in _FAILED
        ]
        ctx.upsert_comment(
            number,
            marker,
            f"@{pr['user']['login']}, these tests failed on {sha[:7]}:\n\n"
            + "\n".join(failed[:10] or [f"- [{run.get('name')}]({run.get('html_url')})"])
            + "\n\nThe log behind each link says why. If it's your change, push a fix. If it has "
            "nothing to do with it, like a download that failed, comment `/retest` to run them "
            "again. Not sure? Just ask here.",
        )


def tell_conflicts(ctx: Context, pr: dict[str, Any]) -> None:
    """Tell the author when the branch gets conflicts, and take that back once they're gone."""
    number, base = int(pr["number"]), str(pr["base"]["ref"])
    told = [c for c in ctx.comments(number) if ctx.marked(c, CONFLICTS_MARKER)]
    standing = told[-1] if told and _STANDING in str(told[-1]["body"]) else None
    if pr.get("mergeable") is False and standing is None and not pr.get("draft"):
        ctx.comment(
            number,
            f"{CONFLICTS_MARKER}{_STANDING}\n@{pr['user']['login']}, this branch has conflicts "
            f"with `{base}` now. Please merge `{base}` into it, fix them and push. The tests "
            "can't run until then.",
        )
    elif pr.get("mergeable") is True and standing is not None:
        ctx.gh.patch(
            f"{ctx.gh.base}/issues/comments/{standing['id']}",
            {"body": f"{CONFLICTS_MARKER}\nThe conflicts with `{base}` are fixed, thanks!"},
        )


def look(ctx: Context, pr: dict[str, Any]) -> None:
    """Bring a pull request's labels up to date, and whatever the check of its latest push
    couldn't finish."""
    if pr.get("state") == "closed" or PR_CHECK in reviews.checks(ctx, str(pr["head"]["sha"]))[1]:
        return  # the check is running, and does all this at the end
    same = earlier_heads(ctx, pr)
    if reviews.outdated(ctx, pr):
        reviews.on_push(ctx, pr, same)
    if same:
        with carry_on("start the tests again"):
            start_again(ctx, pr, same, tries=1)
    follow(ctx, pr, same)


def sweep(ctx: Context) -> list[str]:
    """Once an hour: everything about the open pull requests that no event tells Pilotfish."""
    done: list[str] = []
    items: list[dict[str, Any]] = []
    with carry_on("list the open pull requests"):
        items = ctx.gh.paginate(f"{ctx.gh.base}/pulls", state="open")
    for item in items:
        with carry_on(f"follow #{item['number']}"):
            pr = _settled(ctx, item)  # the list leaves "mergeable" out
            look(ctx, pr)
            if by_contributor(ctx, pr):
                tell_conflicts(ctx, pr)
            reviews.merge_ready(ctx, [int(item["number"])])
            done.append(f"looked at #{item['number']}")
    return done


# --- after the merge ----------------------------------------------------------------------------


def thank(ctx: Context) -> list[str]:
    """Thank the authors of a first merged pull request, unless a maintainer already has. It
    looks at the last day's merges, since a newer push to ``main`` can cancel the run for this
    one."""
    text = ctx.config.pulls.first_merge_text
    done: list[str] = []
    closed: list[dict[str, Any]] = []
    if text:
        with carry_on("list the merged pull requests"):
            closed = ctx.gh.paginate(
                f"{ctx.gh.base}/pulls", limit=50, state="closed", sort="updated", direction="desc"
            )
    for pr in closed:
        merged, author = parse_time(pr.get("merged_at")), str(pr["user"]["login"])
        if merged is None or ctx.now - merged > _THANK_WITHIN:
            continue
        with carry_on(f"thank {author} on #{pr['number']}"):
            if not by_contributor(ctx, pr) or _thanked(ctx, int(pr["number"]), merged):
                continue
            earlier, _ = search(ctx, f"is:pr is:merged author:{author} merged:<{pr['merged_at']}")
            if earlier == 0:
                said = text.replace("{author}", f"@{author}")
                ctx.comment(int(pr["number"]), f"{THANKS_MARKER}\n{said}")
                done.append(f"thanked {author} on #{pr['number']}")
    return done


def _thanked(ctx: Context, number: int, merged: datetime) -> bool:
    for comment in ctx.comments(number):
        if ctx.marked(comment, THANKS_MARKER):
            return True
        said, user = parse_time(comment.get("created_at")), comment.get("user") or {}
        if said and said >= merged and not is_bot(user) and ctx.is_maintainer(str(user["login"])):
            return True
    return False
