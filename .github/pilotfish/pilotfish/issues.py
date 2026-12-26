"""Commands for issues: claiming work, labels, closing, duplicates and help."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import pace
from .core import Context, label_path, logins, quiet, quote_name
from .github import GitHubError


@dataclass
class Outcome:
    ok: bool = True
    message: str = ""  # said in the reply; empty means a thumbs-up is enough


def fail(message: str) -> Outcome:
    return Outcome(False, message)


def _labels(thread: dict[str, Any]) -> list[str]:
    return [str(label.get("name")) for label in thread.get("labels") or []]


def _search(ctx: Context, query: str) -> tuple[int, list[int]]:
    data = ctx.gh.get("/search/issues", q=f"repo:{ctx.gh.repo} {query}", per_page=20)
    return int(data.get("total_count") or 0), [int(i["number"]) for i in data.get("items") or []]


def _claim_problem(ctx: Context, thread: dict[str, Any], target: str) -> str:
    """Why ``target`` may not claim this issue themselves, or ``""``."""
    rules = ctx.config.assign
    holders = [a["login"] for a in thread.get("assignees") or []]
    if holders:
        names = ", ".join(quiet(h) for h in holders)
        return (
            f"This issue is already assigned to {names}. Please pick another one, or ask on "
            "the issue whether they still need it."
        )
    labels = {name.lower() for name in _labels(thread)}
    blocked = [name for name in rules.unclaimable_labels if name.lower() in labels]
    if blocked:
        return (
            f"This issue isn't open for claiming yet (it's labelled `{blocked[0]}`): the "
            "approach still needs agreeing. Comment on the issue with what you'd do."
        )
    count, numbers = _search(ctx, f"is:issue is:open assignee:{target}")
    if count >= rules.max_open:
        held = ", ".join(f"#{n}" for n in numbers[: rules.max_open])
        return (
            f"You already have {count} open issues ({held}); the limit is {rules.max_open}. "
            "Finish one, or comment `/unassign` on it, and then claim this one."
        )
    first_timer = [n for n in rules.first_timer_labels if n.lower() in labels]
    if first_timer:
        label_query = " ".join(f'label:"{n}"' for n in first_timer)
        holding, _ = _search(ctx, f"is:issue is:open assignee:{target} {label_query}")
        if holding >= rules.first_timer_max_open:
            return (
                f"You already hold a `{first_timer[0]}` issue. Finish that one first, so "
                "others can start too."
            )
    room = pace.room_for_claim(ctx, target)
    if room > ctx.now:
        return (
            "You've taken a few issues already, so let's give others a turn. You can claim this "
            f"one {pace.wait_text(ctx.now, room)} if it's still free.\n\nMeanwhile, take your time "
            "with the code for the issues you have, so you can explain your fix in your own "
            f"words. {pace.guide(ctx)}."
        )
    return ""


def assign(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    if "pull_request" in thread:
        return fail("Assignments are for issues: claim the issue this pull request fixes.")
    if thread.get("state") != "open":
        return fail("This issue is closed.")
    targets = logins(args) or [actor]
    triager = ctx.can_triage(actor)
    if any(t.lower() != actor.lower() for t in targets) and not triager:
        return fail("Only maintainers can assign other people. To take it yourself: `/assign`.")
    held = {a["login"].lower() for a in thread.get("assignees") or []}
    targets = [t for t in targets if t.lower() not in held]
    if not targets:
        return fail("That's already the assignee.")
    if not triager:
        problem = _claim_problem(ctx, thread, actor)
        if problem:
            return fail(problem)
    number = int(thread["number"])
    try:
        result = ctx.gh.post(f"{ctx.gh.base}/issues/{number}/assignees", {"assignees": targets})
    except GitHubError as exc:
        if exc.status != 422:  # 422: GitHub refuses the name outright
            raise
        result = None
    now_held = {a["login"].lower() for a in (result or {}).get("assignees") or []}
    missing = [t for t in targets if t.lower() not in now_held]
    if missing:
        others = [m for m in missing if m.lower() != actor.lower()]
        if others:  # a maintainer assigning someone who hasn't commented here yet
            who = ", ".join(f"@{m}" for m in others)
            return fail(
                f"GitHub won't assign {who} yet: on a public repository, people outside the "
                "organisation can only be assigned once they've commented on the issue. "
                f"{who}, comment `/assign` here to take it."
            )
        return fail(
            f"GitHub didn't accept {quiet(actor)} as an assignee. People can be assigned once "
            "they have commented on the issue."
        )
    contributors = [t for t in targets if not ctx.is_maintainer(t)]
    if not contributors:
        return Outcome()
    rules = ctx.config.assign
    who = ", ".join(f"@{t}" for t in contributors)
    return Outcome(
        message=(
            f"{who}, this issue is yours. Before you start, please write here in your own words "
            "what the problem is and how you'd solve it. When you open a pull request, write "
            f"`Fixes #{number}` in its description. If there's no update for "
            f"{rules.remind_after_days} days I'll check in, and after "
            f"{rules.unassign_after_days} days the issue goes back to the pool. Can't continue? "
            "Comment `/unassign`, no hard feelings."
        )
    )


def unassign(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    targets = logins(args) or [actor]
    if any(t.lower() != actor.lower() for t in targets) and not ctx.can_triage(actor):
        return fail("Only maintainers can unassign other people.")
    held = {a["login"].lower() for a in thread.get("assignees") or []}
    targets = [t for t in targets if t.lower() in held]
    if not targets:
        return fail("There's nobody like that to unassign.")
    number = int(thread["number"])
    ctx.gh.delete(f"{ctx.gh.base}/issues/{number}/assignees", {"assignees": targets})
    if targets == [actor] and not ctx.is_maintainer(actor):
        return Outcome(message="Done: the issue is free for others. Thanks for saying so.")
    return Outcome()


def _label_names(args: str) -> list[str]:
    return [name.strip().strip("\"'`") for name in args.split(",") if name.strip().strip("\"'`")]


def _may_label(ctx: Context, actor: str, names: list[str]) -> bool:
    open_labels = {name.lower() for name in ctx.config.open_labels}
    return ctx.can_triage(actor) or all(name.lower() in open_labels for name in names)


def label(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    names = _label_names(args)
    if not names:
        return fail("Name the label: `/label bug`, or several separated by commas.")
    if not _may_label(ctx, actor, names):
        return fail("Only maintainers can change labels.")
    found: list[str] = []
    missing: list[str] = []
    for name in names:
        try:
            found.append(str(ctx.gh.get(f"{ctx.gh.base}/labels/{quote_name(name)}")["name"]))
        except GitHubError as exc:
            if exc.status != 404:
                raise
            missing.append(name)
    if found:
        ctx.gh.post(f"{ctx.gh.base}/issues/{thread['number']}/labels", {"labels": found})
    if missing:
        return fail("There's no label named " + ", ".join(f"`{m}`" for m in missing) + ".")
    return Outcome()


def remove_label(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    names = _label_names(args)
    if not names:
        return fail("Name the label: `/remove-label bug`.")
    if not _may_label(ctx, actor, names):
        return fail("Only maintainers can change labels.")
    for name in names:
        try:
            ctx.gh.delete(label_path(ctx.gh.base, int(thread["number"]), name))
        except GitHubError as exc:
            if exc.status != 404:
                raise
    return Outcome()


def _author(thread: dict[str, Any]) -> str:
    return str((thread.get("user") or {}).get("login") or "")


def close(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    if actor.lower() != _author(thread).lower() and not ctx.can_triage(actor):
        return fail("Only the author or a maintainer can close this.")
    body: dict[str, Any] = {"state": "closed"}
    if "pull_request" not in thread:
        planned = args.lower().replace("-", " ") != "not planned"
        body["state_reason"] = "completed" if planned else "not_planned"
    ctx.gh.patch(f"{ctx.gh.base}/issues/{thread['number']}", body)
    return Outcome()


def _reopen_held(ctx: Context, thread: dict[str, Any], actor: str) -> Outcome:
    """A pull request closed for being over a limit (pace.py): is there room for it now?"""
    number = int(thread["number"])
    if not ctx.can_triage(actor):
        room = pace.room_for_pull(ctx, _author(thread), number, ctx.now)
        if room > ctx.now:
            return fail(f"Not just yet: comment `/reopen` again {pace.wait_text(ctx.now, room)}.")
    try:
        ctx.gh.patch(f"{ctx.gh.base}/issues/{number}", {"state": "open"})
    except GitHubError as exc:
        if exc.status != 422:
            raise
        return fail(
            "GitHub can't reopen this pull request, most likely because its branch was "
            "force-pushed or deleted. Please open a new one from the same branch."
        )
    pace.let_in(ctx, number)
    return Outcome()


def reopen(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    if actor.lower() != _author(thread).lower() and not ctx.can_triage(actor):
        return fail("Only the author or a maintainer can reopen this.")
    if pace.held(ctx, thread):
        return _reopen_held(ctx, thread, actor)
    ctx.gh.patch(f"{ctx.gh.base}/issues/{thread['number']}", {"state": "open"})
    if "duplicate" in _labels(thread):  # it isn't one any more
        try:
            ctx.gh.delete(label_path(ctx.gh.base, int(thread["number"]), "duplicate"))
        except GitHubError:
            pass
    return Outcome()


def duplicate(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    if not ctx.can_triage(actor):
        return fail("Only maintainers can mark duplicates.")
    words = args.replace("#", " ").split()
    if not words or not words[0].isdigit():
        return fail("Say which issue it duplicates: `/duplicate #12`.")
    original = int(words[0])
    number = int(thread["number"])
    if original == number:
        return fail("An issue can't duplicate itself.")
    try:
        ctx.gh.get(f"{ctx.gh.base}/issues/{original}")
    except GitHubError as exc:
        if exc.status == 404:
            return fail(f"There's no #{original}.")
        raise
    ctx.comment(number, f"Duplicate of #{original}")
    try:
        ctx.gh.post(f"{ctx.gh.base}/issues/{number}/labels", {"labels": ["duplicate"]})
    except GitHubError:
        pass  # the label is a nicety
    try:
        ctx.gh.patch(
            f"{ctx.gh.base}/issues/{number}", {"state": "closed", "state_reason": "duplicate"}
        )
    except GitHubError:
        ctx.gh.patch(
            f"{ctx.gh.base}/issues/{number}", {"state": "closed", "state_reason": "not_planned"}
        )
    return Outcome()


_HELP = [
    # (command, who, what), who: a key of ``who`` in help_text
    ("/assign", "everyone", "Take this issue"),
    ("/unassign", "everyone", "Give this issue back"),
    ("/assign @user, /unassign @user", "maintainers", "Assign or unassign someone else"),
    ("/label name, /remove-label name", "maintainers", "Add or remove labels (commas between)"),
    ("/close, /reopen", "author", "Close or reopen (`/close not planned` for issues)"),
    ("/duplicate #12", "maintainers", "Close as a duplicate of #12"),
    ("/retest", "author or reviewers", "Run the failed checks of a pull request again"),
    ("/update", "author", "Bring a pull request's branch up to date with its base"),
    ("/test", "reviewers", "Run CI on a contributor's latest commit, after looking at it"),
    (
        "/lgtm, /lgtm cancel",
        "reviewers",
        "The code looks right (not the author; new commits clear it)",
    ),
    ("/approve, /approve cancel", "maintainers", "The change is wanted"),
    ("/hold, /unhold", "author or reviewers", "Stop or allow merging"),
    ("/merge", "maintainers", "/lgtm and /approve in one; merges once checks pass"),
    ("/backport 0.2", "maintainers", "Copy a merged fix to the 0.2 release branch"),
    ("/release, /release 0.3.0, /release refresh", "maintainers", "Prepare the release PR"),
    ("/glowfin where", "everyone", "Where an issue lives in the code, from Glowfin"),
    ("/glowfin ask, check", "maintainers", "Glowfin's answers and fact checks from the code"),
    ("/help", "everyone", "This list"),
]


def help_text(ctx: Context, actor: str) -> str:
    maintainer = ctx.can_triage(actor)
    who = {
        "everyone": "anyone",
        "author": "author, maintainers",
        "author or reviewers": "author, reviewers, maintainers",
        "reviewers": "reviewers, maintainers",
        "maintainers": "maintainers",
    }
    rows = [
        f"| `{command}` | {who[role]} | {what} |"
        for command, role, what in _HELP
        if maintainer or role != "maintainers"
    ]
    return "\n".join(
        [
            "Commands go on a line of their own in a comment:",
            "",
            "| Command | Who | What it does |",
            "|---|---|---|",
            *rows,
            "",
            f"More in the [contributing guide]({ctx.repo_url}/blob/main/CONTRIBUTING.md).",
        ]
    )


def help_command(ctx: Context, thread: dict[str, Any], actor: str, args: str) -> Outcome:
    return Outcome(message=help_text(ctx, actor))
