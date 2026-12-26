"""Reviews and merging: ``/lgtm``, ``/approve``, ``/hold`` and ``/merge``.

Two different yeses, as in Kubernetes:

- ``/lgtm`` ("looks good to me") is about the code: a reviewer read this exact change and found
  it right. Maintainers and the configured reviewers give it, never the pull request's author. A
  contributor's pull request needs it from two people (``lgtms``), a maintainer's own from one.
  New commits clear it, since they haven't been reviewed; bringing the branch up to date with
  its base doesn't (branch.py). After the first one Pilotfish asks others for the next.
- ``/approve`` is about the project: a maintainer says the change is wanted. It survives pushes.

Pilotfish squash-merges a pull request once it has both, no ``/hold``, and every check on its
head commit has passed, leaving lines about AI tools out of the commit message (disclosure.py). ``/merge`` is a maintainer's shortcut for ``/lgtm`` (unless they wrote
the pull request) plus ``/approve``, merging as soon as the checks allow.

The state lives in a hidden line of Pilotfish's own review comment on the pull request (labels
only mirror it, since anyone with triage rights can add labels). A commit status, "Pilotfish /
review", shows whether the review part is done; making it a required check in the branch rules
stops anyone from merging around the review with GitHub's button.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from . import disclosure
from .core import Context, carry_on, label_path, parse_time, quiet, shown
from .github import GitHubError
from .issues import Outcome, fail

REVIEW_MARKER = "<!-- pilotfish:review -->"
_STATE_RE = re.compile(r"<!-- pilotfish:review-state (\{.*?\}) -->")
_PASSED = frozenset({"success", "neutral", "skipped"})
LABEL_COLOURS = {"lgtm": "0E8A16", "approved": "0E8A16", "hold": "B60205"}


@dataclass
class Mark:
    by: str
    sha: str = ""  # for /lgtm: the head commit that was reviewed


@dataclass
class State:
    lgtms: list[Mark] = field(default_factory=list)  # one per person
    approved: Mark | None = None
    hold: Mark | None = None
    base: str = ""  # the branch the pull request went into when this was given

    @classmethod
    def parse(cls, data: dict[str, Any]) -> State:
        def mark(value: dict[str, Any] | None) -> Mark | None:
            return Mark(str(value["by"]), str(value.get("sha") or "")) if value else None

        # "lgtm" is how one was kept before a pull request could need two.
        lgtms = [mark(value) for value in [data.get("lgtm"), *(data.get("lgtms") or [])]]
        return cls(
            [m for m in lgtms if m],
            mark(data.get("approved")),
            mark(data.get("hold")),
            str(data.get("base") or ""),
        )

    def reviewed(self, head: str) -> list[Mark]:
        """The ``/lgtm`` marks for this commit; those for earlier ones no longer count."""
        return [mark for mark in self.lgtms if mark.sha == head]


def load(ctx: Context, number: int) -> State:
    """The review state from Pilotfish's own comment (anyone else's is ignored)."""
    for comment in reversed(ctx.comments(number)):
        if not ctx.marked(comment, REVIEW_MARKER):
            continue
        match = _STATE_RE.search(str(comment.get("body") or ""))
        if match:
            return State.parse(json.loads(match.group(1)))
    return State()


def current(ctx: Context, pr: dict[str, Any]) -> State:
    """The review state as far as it still holds. Into another branch, the same commits bring
    in something else, so an earlier review doesn't cover them."""
    state = load(ctx, int(pr["number"]))
    if state.base not in ("", str(pr["base"]["ref"])):
        state = State(hold=state.hold)
    return state


def outdated(ctx: Context, pr: dict[str, Any]) -> bool:
    """Whether a review was given for another commit or another base branch than now."""
    state = load(ctx, int(pr["number"]))
    if not (state.lgtms or state.approved):
        return False
    head, base = str(pr["head"]["sha"]), str(pr["base"]["ref"])
    return state.base != base or any(mark.sha != head for mark in state.lgtms)


def lgtms_needed(ctx: Context, pr: dict[str, Any]) -> int:
    """How many people must ``/lgtm`` this pull request. A maintainer's own needs fewer: its
    author is one of the few who can give it, and can't. So do the project bots' own."""
    author = str(pr["user"]["login"])
    ours = author.lower() == ctx.bot_login.lower() or author in disclosure.SKIPPED_BOTS
    rules = ctx.config.review
    return rules.lgtms_for_maintainers if ours or ctx.is_maintainer(author) else rules.lgtms


def summary(state: State, head: str, needed: int) -> str:
    """What the review still needs, or "" when it's done."""
    missing = []
    have = len(state.reviewed(head))
    if have < needed:
        missing.append("/lgtm" if needed == 1 else f"/lgtm ({have} of {needed})")
    if state.approved is None:
        missing.append("/approve")
    if state.hold is not None:
        return f"On hold ({state.hold.by})"
    return ("Waiting for " + " and ".join(missing)) if missing else ""


def save(ctx: Context, pr: dict[str, Any], state: State, note: str = "") -> None:
    """Record the state: the review comment, the labels and the commit status."""
    number = int(pr["number"])
    head = str(pr["head"]["sha"])
    state.base = str(pr["base"]["ref"])
    data = json.dumps(asdict(state), separators=(",", ":"))
    needed, reviewed = lgtms_needed(ctx, pr), state.reviewed(head)
    count = f"LGTM ({len(reviewed)} of {needed})" if needed > 1 else "LGTM"
    people = ", ".join(f"{quiet(mark.by)} at {mark.sha[:7]}" for mark in reviewed)
    who = "someone other" if needed == 1 else f"{needed} people other"
    rows = [
        (count, people or "not yet"),
        ("Approved", quiet(state.approved.by) if state.approved else "not yet"),
        ("Hold", quiet(state.hold.by) if state.hold else "none"),
    ]
    body = "\n".join(
        [
            f"<!-- pilotfish:review-state {data} -->",
            "**Review**",
            "",
            "| | |",
            "|---|---|",
            *[f"| {name} | {value} |" for name, value in rows],
            "",
            *([note, ""] if note else []),
            f"I merge this once it has `/lgtm` (from {who} than the author) and "
            "`/approve` (from a maintainer), no `/hold`, and every check has passed. New commits "
            f"need a new `/lgtm`, unless they only bring in `{state.base}`.",
        ]
    )
    ctx.upsert_comment(number, REVIEW_MARKER, body)
    settings = ctx.config.review
    present = {str(label["name"]) for label in pr.get("labels") or []}
    for name, on, colour in (
        (settings.lgtm_label, len(reviewed) >= needed, "lgtm"),
        (settings.approved_label, state.approved is not None, "approved"),
        (settings.hold_label, state.hold is not None, "hold"),
    ):
        if on and name not in present:
            ctx.ensure_label(name, LABEL_COLOURS[colour], f"Pilotfish review: {colour}")
            ctx.gh.post(f"{ctx.gh.base}/issues/{number}/labels", {"labels": [name]})
        elif not on and name in present:
            try:
                ctx.gh.delete(label_path(ctx.gh.base, number, name))
            except GitHubError:
                pass
    set_status(ctx, head, summary(state, head, needed))


def set_status(ctx: Context, sha: str, waiting: str) -> None:
    body = {
        "state": "pending" if waiting else "success",
        "context": ctx.config.review.status,
        "description": (waiting or "Reviewed and approved")[:140],
    }
    try:
        ctx.gh.post(f"{ctx.gh.base}/statuses/{sha}", body)
    except GitHubError as exc:  # the App may lack the "Commit statuses" permission
        print(f"::warning::Couldn't set the review status: {exc}")


# --- checks and merging -------------------------------------------------------------------------


def checks(
    ctx: Context, sha: str, ignore: frozenset[str] = frozenset()
) -> tuple[list[str], list[str], list[str]]:
    """The checks on a commit that failed, that are still running, and the required ones that
    haven't run, leaving out Pilotfish's own review status and the names in ``ignore``."""
    failed: list[str] = []
    running: list[str] = []
    seen: set[str] = set()
    runs = ctx.gh.paginate(f"{ctx.gh.base}/commits/{sha}/check-runs", key="check_runs")
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:  # a rerun adds a new run with the same name; the newest counts
        name = str(run.get("name"))
        if name not in latest or int(run.get("id") or 0) > int(latest[name].get("id") or 0):
            latest[name] = run
    for name, run in latest.items():
        if run.get("conclusion") == "action_required":
            continue  # held until a maintainer's /test: it hasn't run
        seen.add(name)
        if name in ignore:
            continue
        if run.get("status") != "completed":
            running.append(name)
        elif run.get("conclusion") not in _PASSED:
            failed.append(name)
    try:
        combined = ctx.gh.get(f"{ctx.gh.base}/commits/{sha}/status") or {}
    except GitHubError as exc:  # the App may lack the "Commit statuses" permission
        print(f"::warning::Couldn't read the commit statuses: {exc}")
        combined = {}
    for status in combined.get("statuses") or []:
        name = str(status.get("context"))
        seen.add(name)
        if name == ctx.config.review.status or name in ignore:
            continue
        if status.get("state") == "pending":
            running.append(name)
        elif status.get("state") != "success":
            failed.append(name)
    missing = [name for name in ctx.config.review.required_checks if name not in seen]
    return failed, running, missing


def blockers(
    ctx: Context, pr: dict[str, Any], state: State, ignore: frozenset[str] = frozenset()
) -> list[str]:
    """Everything that stops a merge now, in words for the pull request's thread."""
    head = str(pr["head"]["sha"])
    found = []
    if pr.get("draft"):
        found.append("it's a draft (mark it ready for review)")
    if state.hold is not None:
        found.append(f"{quiet(state.hold.by)} put it on hold (`/unhold` releases it)")
    needed, reviewed = lgtms_needed(ctx, pr), state.reviewed(head)
    if not reviewed and needed == 1:
        found.append("`/lgtm` from a reviewer other than the author")
    elif not reviewed and needed > 1:
        found.append(f"`/lgtm` from {needed} reviewers other than the author")
    elif len(reviewed) < needed:
        people = ", ".join(quiet(mark.by) for mark in reviewed)
        found.append(f"`/lgtm` from {needed - len(reviewed)} more, besides {people}")
    if state.approved is None:
        found.append("`/approve` from a maintainer")
    asking = [who for who in change_requests(ctx, int(pr["number"])) if ctx.is_maintainer(who)]
    if asking:
        people = ", ".join(quiet(who) for who in asking)
        found.append(
            f"changes requested by {people} (their own `/lgtm` or approving review takes that back)"
        )
    if pr.get("mergeable") is False:
        found.append(f"conflicts with `{pr['base']['ref']}` (`/update` can't fix them; rebase)")
    failed, running, missing = checks(ctx, head, ignore)
    if failed:
        found.append("failing checks: " + ", ".join(f"`{shown(n)}`" for n in failed))
    if running:
        found.append("checks still running: " + ", ".join(f"`{shown(n)}`" for n in running))
    if missing:
        found.append(
            "checks that haven't run yet: "
            + ", ".join(f"`{shown(n)}`" for n in missing)
            + " (a maintainer or reviewer comments `/test` to run them)"
        )
    return found


def change_requests(ctx: Context, number: int) -> dict[str, int]:
    """Who asks for changes in a GitHub review, with that review's id. A person's newest review
    counts, apart from plain comments."""
    newest: dict[str, dict[str, Any]] = {}
    for given in ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/reviews"):  # oldest first
        login = str((given.get("user") or {}).get("login") or "")
        if login and given.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            newest[login] = given
    asking = {who: x for who, x in newest.items() if x["state"] == "CHANGES_REQUESTED"}
    return {who: int(given["id"]) for who, given in asking.items()}


_MERGE_ATTEMPTS = 3
_MERGE_RETRY_SECONDS = 5.0


def try_merge(ctx: Context, number: int, ignore: frozenset[str] = frozenset()) -> str:
    """Merge the pull request if nothing stops it; returns what happened, or what's missing."""
    pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}"))
    if pr.get("merged"):
        return "It's merged already."
    if pr.get("state") != "open":
        return "It's closed."
    state = current(ctx, pr)
    found = blockers(ctx, pr, state, ignore)
    if found:
        return "I'll merge it once these are sorted:\n\n" + "\n".join(f"- {b}" for b in found)
    commits = ctx.gh.paginate(f"{ctx.gh.base}/pulls/{number}/commits")
    message = disclosure.merge_message(commits, str(pr["user"]["login"]))
    set_status(ctx, str(pr["head"]["sha"]), "")
    for attempt in range(_MERGE_ATTEMPTS):
        try:
            ctx.gh.put(
                f"{ctx.gh.base}/pulls/{number}/merge",
                {
                    "merge_method": ctx.config.review.merge_method,
                    "sha": pr["head"]["sha"],  # exactly the commit that was reviewed
                    "commit_title": f"{pr['title']} (#{number})",
                    **({"commit_message": message} if message else {}),
                },
            )
            return "Merged."
        except GitHubError as exc:
            again = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}"))
            if again.get("merged"):
                return "It's merged already."
            # Another pull request merged at the same moment; this one is still mergeable.
            if "base branch was modified" in exc.message.lower() and attempt + 1 < _MERGE_ATTEMPTS:
                time.sleep(_MERGE_RETRY_SECONDS)
                continue
            workflows = _workflows_behind(ctx, pr) if exc.status == 403 else []
            if workflows:
                base = pr["base"]["ref"]
                listed = ", ".join(f"`{name}`" for name in workflows)
                return (
                    f"GitHub didn't let me merge it: this branch is behind `{base}`, which has "
                    f"changed workflow files since ({listed}). Merging it would bring those in, "
                    "and I'm not allowed to change workflow files. Merge "
                    f"`{base}` into the branch (or press **Update branch**): every `/lgtm` stays, "
                    "and I try again once the tests have passed. A maintainer can also merge it "
                    "by hand."
                )
            return f"GitHub didn't let me merge it: {exc.message}"
    return "GitHub didn't let me merge it."


def _workflows_behind(ctx: Context, pr: dict[str, Any]) -> list[str]:
    """Workflow files the base branch changed after the pull request's branch left it. A GitHub
    App without the workflows permission can't merge such a branch: GitHub counts the merge as
    changing them."""
    try:
        compare = ctx.gh.get(f"{ctx.gh.base}/compare/{pr['head']['sha']}...{pr['base']['ref']}")
    except GitHubError:
        return []
    return sorted(
        {
            name
            for changed in compare.get("files") or []
            for name in (changed.get("filename", ""), changed.get("previous_filename", ""))
            if name.startswith(".github/workflows/")
        }
    )


def merge_ready(ctx: Context, numbers: list[int], ignore: frozenset[str] = frozenset()) -> None:
    """After checks finish: merge those of ``numbers`` whose review is done (quietly otherwise)."""
    for number in numbers:
        pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}"))
        if pr.get("state") != "open":
            continue
        if summary(current(ctx, pr), str(pr["head"]["sha"]), lgtms_needed(ctx, pr)):
            continue
        said = try_merge(ctx, number, ignore)
        print(f"#{number}: {said.splitlines()[0]}")
        if said.startswith("GitHub didn't") and not any(
            ctx.mine(comment) and said in str(comment.get("body"))
            for comment in ctx.comments(number)
        ):
            ctx.comment(number, said)


def pulls_for_run(ctx: Context, run: dict[str, Any]) -> list[int]:
    """The open pull requests a finished workflow run tested (forks included)."""
    numbers = [int(pr["number"]) for pr in run.get("pull_requests") or []]
    owner = str(((run.get("head_repository") or {}).get("owner") or {}).get("login") or "")
    branch = str(run.get("head_branch") or "")
    if not numbers and owner and branch:
        found = ctx.gh.get(f"{ctx.gh.base}/pulls", state="open", head=f"{owner}:{branch}")
        numbers = [
            int(pr["number"]) for pr in found or [] if pr["head"]["sha"] == run.get("head_sha")
        ]
    return numbers


def on_push(ctx: Context, pr: dict[str, Any], same: Sequence[str] | None = ()) -> None:
    """New commits on a pull request: an earlier /lgtm no longer covers the code, unless it was
    for one of the ``same`` heads, which only lacked what is new on the base (branch.py). None:
    that isn't known yet, so the earlier ones stay for a later run, and don't count until then."""
    before, state = load(ctx, int(pr["number"])), current(ctx, pr)
    head, base = str(pr["head"]["sha"]), str(pr["base"]["ref"])
    moved = before.base not in ("", base) and (before.lgtms or before.approved)
    if not moved and (same is None or state.reviewed(head) == state.lgtms):
        if not before.base and (before.lgtms or before.approved):
            save(ctx, pr, state)  # from before the base branch was kept
        set_status(ctx, head, summary(state, head, lgtms_needed(ctx, pr)))
        return
    covered = [head, *(same or [])]
    cleared = [mark.by for mark in before.lgtms if moved or mark.sha not in covered]
    state.lgtms = [Mark(mark.by, head) for mark in state.lgtms if mark.sha in covered]
    if moved:
        note = f"This goes into `{base}` now, not `{before.base}`: it needs a new review."
    elif cleared:
        note = "New commits arrived after the `/lgtm`: it needs a new one."
    else:
        note = f"Only `{base}` was merged in since the `/lgtm`, so it still counts."
    # Before saving: that changes labels, which starts a new run that cancels this one.
    ask_for_review(ctx, pr, cleared)
    save(ctx, pr, state, note=note)


# --- commands ---------------------------------------------------------------------------------


def _open_pull(ctx: Context, thread: dict[str, Any]) -> dict[str, Any] | Outcome:
    if "pull_request" not in thread:
        return fail("That works on pull requests.")
    pr = dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{thread['number']}"))
    if pr.get("state") != "open":
        return fail("This pull request isn't open.")
    return pr


def may_review(ctx: Context, actor: str) -> bool:
    reviewers = {name.lower() for name in ctx.config.review.reviewers}
    return ctx.is_maintainer(actor) or actor.lower() in reviewers  # triage rights aren't enough


def test_runs(ctx: Context, sha: str) -> list[dict[str, Any]]:
    """The runs of the pull request's own workflows on a commit."""
    runs = ctx.gh.paginate(f"{ctx.gh.base}/actions/runs", key="workflow_runs", head_sha=sha)
    return [run for run in runs if run.get("event") == "pull_request"]


def arrived(ctx: Context, pr: dict[str, Any]) -> datetime | None:
    """When the latest commit was last pushed, from the push history GitHub keeps of a branch,
    or None while that doesn't show it yet. A commit's own date is whatever its author's
    computer says."""
    sha, branch = str(pr["head"]["sha"]), f"refs/heads/{pr['head']['ref']}"
    repo = (pr["head"].get("repo") or {}).get("full_name")
    pushes: list[dict[str, Any]] | None = None
    if repo:
        with carry_on(f"read the pushes to {repo}"):
            pushes = ctx.gh.get(f"/repos/{repo}/activity", ref=branch, per_page=1) or []
    if pushes:
        newest = pushes[0]
        return parse_time(newest.get("timestamp")) if newest.get("after") == sha else None
    # Without it (the fork is gone, for example), the tests tell: they start for each push.
    times = [parse_time(run.get("created_at")) for run in test_runs(ctx, sha)]
    return max((when for when in times if when), default=None)


def moved_since_comment(ctx: Context, pr: dict[str, Any]) -> str:
    """Why a command can't count for the pull request's base branch: it was changed after the
    comment was written. "" when it can."""
    if ctx.said_at is None:
        return ""
    for event in ctx.gh.paginate(f"{ctx.gh.base}/issues/{pr['number']}/timeline"):
        when = parse_time(event.get("created_at"))
        if event.get("event") == "base_ref_changed" and when and when > ctx.said_at:
            return (
                f"This goes into `{pr['base']['ref']}` now, which was changed just after your "
                "comment. Please look at it again, then comment again."
            )
    return ""


def newer_than_comment(ctx: Context, pr: dict[str, Any]) -> str:
    """Why a command can't count for the latest commit: it was pushed after the comment was
    written, so whoever wrote it hasn't seen it. "" when it can."""
    if ctx.said_at is None:
        return ""
    moved = moved_since_comment(ctx, pr)
    if moved:
        return moved
    sha, when = str(pr["head"]["sha"]), arrived(ctx, pr)
    if when is None:
        return "GitHub doesn't show yet when the latest commit arrived. Please comment again soon."
    if when <= ctx.said_at:
        return ""
    return (
        f"New commits arrived just after your comment (the latest is {sha[:7]} now). Please look "
        "at them, then comment again."
    )


def ask_for_review(ctx: Context, pr: dict[str, Any], people: list[str]) -> None:
    """Request a GitHub review from those of ``people`` who aren't asked already."""
    asked = {str(who.get("login")).lower() for who in pr.get("requested_reviewers") or []}
    for login in people:
        if login.lower() in asked:
            continue
        with carry_on(f"ask {login} for a review"):  # they may lack access to the repository
            ctx.gh.post(
                f"{ctx.gh.base}/pulls/{pr['number']}/requested_reviewers", {"reviewers": [login]}
            )


def _ask_next(ctx: Context, pr: dict[str, Any], state: State) -> str:
    """Ask others for the ``/lgtm`` that is still missing after one, or ""."""
    given = state.reviewed(str(pr["head"]["sha"]))
    more = lgtms_needed(ctx, pr) - len(given)
    done = {str(pr["user"]["login"]).lower(), *(mark.by.lower() for mark in given)}
    people = [who for who in ctx.config.review.ask if who.lower() not in done]
    if more <= 0 or state.hold is not None or pr.get("draft") or not people:
        return ""
    ask_for_review(ctx, pr, people)
    who = "could one of you" if len(people) > 1 else "could you"
    names = ", ".join(f"@{login}" for login in people)
    return f"This needs {more} more `/lgtm`. {names}, {who} review it?"


def _cancel(args: str) -> bool:
    return args.split()[:1] == ["cancel"]


def _after(ctx: Context, pr: dict[str, Any], state: State, said: str) -> Outcome:
    save(ctx, pr, state)
    if summary(state, str(pr["head"]["sha"]), lgtms_needed(ctx, pr)):
        return Outcome(message=said)
    result = try_merge(ctx, int(pr["number"]))
    return Outcome(message=result if result == "Merged." else f"{said}\n\n{result}".strip())


def _add_lgtm(ctx: Context, pr: dict[str, Any], state: State, actor: str) -> str:
    """Record the ``/lgtm``, and dismiss the same person's review if it still requests changes:
    GitHub refuses to merge while a maintainer's does, whatever they commented since. Returns
    what went wrong with that, or ""."""
    number, head = int(pr["number"]), str(pr["head"]["sha"])
    # Marks for an earlier head don't count, but on_push may still move them to this one.
    others = [mark for mark in state.lgtms if mark.by.lower() != actor.lower()]
    state.lgtms = [*others, Mark(actor, head)]
    for who, review_id in change_requests(ctx, number).items():
        if who.lower() != actor.lower():
            continue
        try:
            ctx.gh.put(
                f"{ctx.gh.base}/pulls/{number}/reviews/{review_id}/dismissals",
                {"message": f"{actor} gave `/lgtm` on {head[:7]}.", "event": "DISMISS"},
            )
        except (GitHubError, OSError) as exc:
            return (
                "Your review still requests changes, and GitHub didn't let me take it back "
                f"({getattr(exc, 'message', exc)}). Please dismiss it yourself, or approve on GitHub."
            )
    return ""


def lgtm(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _open_pull(ctx, thread)
    if isinstance(pr, Outcome):
        return pr
    state = current(ctx, pr)
    if _cancel(args):
        if not state.lgtms:
            return fail("There's no `/lgtm` to cancel.")
        others = [mark for mark in state.lgtms if mark.by.lower() != actor.lower()]
        if len(others) < len(state.lgtms):
            state.lgtms = others  # their own
        elif ctx.is_maintainer(actor):
            state.lgtms = []
        else:
            people = ", ".join(quiet(mark.by) for mark in others)
            return fail(f"Only {people} or a maintainer can cancel that `/lgtm`.")
        save(ctx, pr, state)
        return Outcome(message="`/lgtm` cancelled.")
    if not may_review(ctx, actor):
        return fail("Only maintainers and the project's reviewers can give `/lgtm`.")
    if actor.lower() == str(pr["user"]["login"]).lower():
        return fail("Authors can't `/lgtm` their own pull request; someone else reviews it.")
    head = str(pr["head"]["sha"])
    unseen = newer_than_comment(ctx, pr)
    if unseen:
        return fail(unseen)
    again = actor.lower() in {mark.by.lower() for mark in state.reviewed(head)}
    said = [_add_lgtm(ctx, pr, state, actor), "" if again else _ask_next(ctx, pr, state)]
    return _after(ctx, pr, state, "\n\n".join(text for text in said if text))


def approve(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _open_pull(ctx, thread)
    if isinstance(pr, Outcome):
        return pr
    if not ctx.is_maintainer(actor):
        return fail("Only maintainers can `/approve`.")
    state = current(ctx, pr)
    if _cancel(args):
        state.approved = None
        save(ctx, pr, state)
        return Outcome(message="`/approve` cancelled.")
    moved = moved_since_comment(ctx, pr)
    if moved:
        return fail(moved)
    state.approved = Mark(actor)
    return _after(ctx, pr, state, "")


def hold(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _open_pull(ctx, thread)
    if isinstance(pr, Outcome):
        return pr
    author = str(pr["user"]["login"]).lower() == actor.lower()
    if not (author or may_review(ctx, actor)):
        return fail("Only the author, maintainers and reviewers can hold a pull request.")
    state = current(ctx, pr)
    if _cancel(args):
        if state.hold is None:
            return fail("It isn't on hold.")
        state.hold = None
        return _after(ctx, pr, state, "No longer on hold.")
    state.hold = Mark(actor)
    save(ctx, pr, state)
    return Outcome(message="On hold: I won't merge it until someone comments `/unhold`.")


def unhold(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    return hold(ctx, thread, actor, "cancel")


def merge(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    pr = _open_pull(ctx, thread)
    if isinstance(pr, Outcome):
        return pr
    if not ctx.is_maintainer(actor):
        return fail("Only maintainers can `/merge`.")
    unseen = newer_than_comment(ctx, pr)
    if unseen:
        return fail(unseen)
    state = current(ctx, pr)
    state.approved = Mark(actor)
    said = ""
    if actor.lower() != str(pr["user"]["login"]).lower():
        said = _add_lgtm(ctx, pr, state, actor)
    save(ctx, pr, state)
    result = try_merge(ctx, int(pr["number"]))
    if result == "Merged.":
        return Outcome(message=result)
    parts = [said, result, _ask_next(ctx, pr, state)]
    return Outcome(
        ok=result.startswith("I'll merge"), message="\n\n".join(text for text in parts if text)
    )
