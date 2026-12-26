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
from .core import Context, is_bot, label_path, parse_time
from .github import GitHubError
from .issues import search

CONFLICTS_MARKER = "<!-- pilotfish:conflicts -->"
THANKS_MARKER = "<!-- pilotfish:thanks -->"
_STANDING = "<!-- pilotfish:conflicts-standing -->"
_FAILED = frozenset({"failure", "timed_out"})
_THANK_WITHIN = timedelta(days=1)
_MERGEABLE_SECONDS = 3.0  # GitHub works out "mergeable" after the first time it's asked


def by_contributor(ctx: Context, pr: dict[str, Any]) -> bool:
    """Whether it's from a person who isn't a maintainer: maintainers and bots need no telling."""
    author = str(pr["user"]["login"])
    ours = is_bot(pr.get("user")) or author in disclosure.SKIPPED_BOTS
    return not ours and not ctx.is_maintainer(author)


def _only_commands(body: Any) -> bool:
    lines = [line.strip() for line in str(body or "").splitlines() if line.strip()]
    return bool(lines) and all(line.startswith("/") for line in lines)


# --- whose turn it is ---------------------------------------------------------------------------


def _seen_all(commits: list[dict[str, Any]], review: dict[str, Any]) -> bool:
    """Whether ``review`` was of the code as it is now: nothing but the base came in since."""
    shas = [str(commit["sha"]) for commit in commits]
    seen = str(review.get("commit_id"))
    if seen not in shas:  # force-pushed away
        return False
    return all(len(commit.get("parents") or []) > 1 for commit in commits[shas.index(seen) + 1 :])


def whose_turn(
    ctx: Context, pr: dict[str, Any], broken: bool = False, ignore: frozenset[str] = frozenset()
) -> tuple[str, list[str]]:
    """``"author"``, ``"reviewer"`` or ``""`` (nobody's in particular), and the reviewers who
    haven't seen what the author pushed after their review. ``broken``: the pull request check
    found problems."""
    number, head = int(pr["number"]), str(pr["head"]["sha"])
    author = str(pr["user"]["login"]).lower()
    labels = {str(label["name"]) for label in pr.get("labels") or []}
    if pr.get("draft"):
        return "", []
    if broken or pr.get("mergeable") is False or ctx.config.issues.needs_info_label in labels:
        return "author", []
    if reviews.checks(ctx, head, ignore)[0]:
        return "author", []
    happy = {mark.by.lower() for mark in reviews.load(ctx, number).reviewed(head)}
    if len(happy) >= reviews.lgtms_needed(ctx, pr):
        return "", []

    given = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/reviews")  # oldest first
    newest: dict[str, dict[str, Any]] = {}
    for review in given:
        login = str((review.get("user") or {}).get("login") or "")
        if login and login.lower() not in happy | {author} and reviews.may_review(ctx, login):
            newest[login] = review
    asked = {
        who: review
        for who, review in newest.items()
        if review.get("state") in ("CHANGES_REQUESTED", "COMMENTED")
    }
    commits = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/commits") if asked else []
    current = [review for review in asked.values() if _seen_all(commits, review)]
    if not current:
        return "reviewer", list(asked)

    words = [
        (str(said.get("created_at") or said.get("submitted_at") or ""), said["user"]["login"])
        for said in [*ctx.comments(number), *given]
        if said.get("user") and not is_bot(said["user"]) and not _only_commands(said.get("body"))
    ]
    if max(words, default=("", ""))[1].lower() == author:
        return "", []  # they answered: a question for the reviewer, or a promise
    return "author", []


def follow(
    ctx: Context,
    pr: dict[str, Any],
    broken: bool = False,
    ignore: frozenset[str] = frozenset(),
    ask: bool = False,
) -> None:
    """Put the label on that says whose turn it is, and ``ask`` reviewers to look again."""
    if pr.get("state") == "closed" or not by_contributor(ctx, pr):
        return
    turn, again = whose_turn(ctx, pr, broken, ignore)
    number, rules = int(pr["number"]), ctx.config.review
    if ask:
        reviews.ask_for_review(ctx, pr, again)
    present = {str(label["name"]) for label in pr.get("labels") or []}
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
        # The names come from the pull request's own workflow files: nothing in them may count.
        failed = [
            f"- [`{str(job.get('name')).replace('`', '')[:100]}`]({job.get('html_url')})"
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
    told = [c for c in ctx.comments(number) if ctx.mine(c) and CONFLICTS_MARKER in str(c["body"])]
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


def sweep(ctx: Context) -> list[str]:
    """Once an hour: everything about the open pull requests that no event tells Pilotfish."""
    done = []
    for item in ctx.gh.paginate(f"{ctx.gh.base}/pulls", state="open"):
        number = int(item["number"])
        try:
            if by_contributor(ctx, item):
                pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}"))
                if pr.get("mergeable") is None:
                    time.sleep(_MERGEABLE_SECONDS)
                    pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}"))
                tell_conflicts(ctx, pr)
                follow(ctx, pr)
            reviews.merge_ready(ctx, [number])
            done.append(f"looked at #{number}")
        except GitHubError as exc:  # the others still get their turn
            print(f"::warning::Couldn't follow #{number}: {exc}")
    return done


# --- after the merge ----------------------------------------------------------------------------


def thank(ctx: Context) -> list[str]:
    """Thank the authors of a first merged pull request, unless a maintainer already has. It
    looks at the last day's merges, since a newer push to ``main`` can cancel the run for this
    one."""
    text = ctx.config.pulls.first_merge_text
    done: list[str] = []
    if not text:
        return done
    closed = ctx.gh.paginate(
        f"{ctx.gh.base}/pulls", limit=50, state="closed", sort="updated", direction="desc"
    )
    for pr in closed:
        merged, number = parse_time(pr.get("merged_at")), int(pr["number"])
        if merged is None or ctx.now - merged > _THANK_WITHIN or not by_contributor(ctx, pr):
            continue
        author = str(pr["user"]["login"])
        try:
            if _thanked(ctx, number, merged):
                continue
            earlier, _ = search(ctx, f"is:pr is:merged author:{author} merged:<{pr['merged_at']}")
            if earlier == 0:
                ctx.comment(number, f"{THANKS_MARKER}\n{text.replace('{author}', '@' + author)}")
                done.append(f"thanked {author} on #{number}")
        except GitHubError as exc:  # the release pull request, updated next, matters more
            print(f"::warning::Couldn't thank {author} on #{number}: {exc}")
    return done


def _thanked(ctx: Context, number: int, merged: datetime) -> bool:
    for comment in ctx.comments(number):
        if ctx.mine(comment) and THANKS_MARKER in str(comment.get("body") or ""):
            return True
        said, user = parse_time(comment.get("created_at")), comment.get("user") or {}
        if said and said >= merged and not is_bot(user) and ctx.is_maintainer(str(user["login"])):
            return True
    return False
