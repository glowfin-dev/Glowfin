"""How fast one contributor may open pull requests and claim issues (``[pace]`` in the settings).

Each limit looks back over the last hours, so there is no fixed time at which it starts again. A
pull request over a limit is closed with a comment and the ``[pace] label``; its author can
``/reopen`` it once there's room. Until then it doesn't count, and afterwards it counts from when
it was let in. Maintainers and triagers have no limits, and can let any pull request in early.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .core import Context, is_bot, label_path, parse_time
from .github import GitHubError

PACE_MARKER = "<!-- pilotfish:pace -->"
HOUR = timedelta(hours=1)
Limit = tuple[int, timedelta]  # at most this many, in any stretch this long


def _limits(ctx: Context) -> list[Limit]:
    rules = ctx.config.pace
    both = [(rules.burst_pulls, rules.burst_hours * HOUR), (rules.pulls_per_day, 24 * HOUR)]
    return [(most, window) for most, window in both if most > 0 and window]


def guide(ctx: Context) -> str:
    return (
        f"Our [contributing guide]({ctx.repo_url}/blob/main/CONTRIBUTING.md) explains the idea "
        "behind this"
    )


def _room(starts: list[datetime], limits: list[Limit], at: datetime) -> datetime:
    """When one more fits every limit: ``at`` itself if it does already."""
    room = at
    for most, window in limits:
        inside = sorted((s for s in starts if at - window < s <= at), reverse=True)
        if len(inside) >= most:
            room = max(room, inside[most - 1] + window)
    return room


def _changed_since(ctx: Context, since: datetime, **who: Any) -> list[dict[str, Any]]:
    """Someone's issues and pull requests that changed after ``since``, closed ones included. A
    listing, because GitHub's search can miss what was opened a moment ago."""
    when = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    return list(ctx.gh.paginate(f"{ctx.gh.base}/issues", state="all", since=when, **who))


def _events(ctx: Context, number: int, name: str) -> list[tuple[datetime, dict[str, Any]]]:
    found = []
    for event in ctx.gh.paginate(f"{ctx.gh.base}/issues/{number}/events"):
        when = parse_time(event.get("created_at"))
        if event.get("event") == name and when is not None:
            found.append((when, event))
    return found


def _labelled(ctx: Context, thread: dict[str, Any]) -> bool:
    return any(str(x.get("name")) == ctx.config.pace.label for x in thread.get("labels") or [])


def _let_in(ctx: Context, number: int) -> list[datetime]:
    """When a pull request that was held back was let in (its label came off)."""
    label = ctx.config.pace.label
    events = _events(ctx, number, "unlabeled")
    return [when for when, event in events if (event.get("label") or {}).get("name") == label]


def room_for_pull(ctx: Context, author: str, number: int, at: datetime) -> datetime:
    """When pull request ``number`` fits the limits: ``at`` itself if it does then."""
    limits = _limits(ctx)
    if not limits:
        return at
    starts = []
    for pr in _changed_since(ctx, at - max(window for _, window in limits), creator=author):
        other, opened = int(pr["number"]), parse_time(pr.get("created_at"))
        if "pull_request" not in pr or other == number or opened is None or _labelled(ctx, pr):
            continue
        start = max([opened, *_let_in(ctx, other)])
        if start < at or (start == at and other < number):
            starts.append(start)
    return _room(starts, limits, at)


def opened_that_day(ctx: Context, author: str, number: int, at: datetime) -> int:
    """How many other pull requests ``author`` opened in the 24 hours before ``at``."""
    since = at - 24 * HOUR
    count = 0
    for pr in _changed_since(ctx, since, creator=author):
        opened = parse_time(pr.get("created_at"))
        if "pull_request" in pr and int(pr["number"]) != number and opened is not None:
            count += since < opened <= at
    return count


def room_for_claim(ctx: Context, login: str) -> datetime:
    """When ``login`` may claim another issue: now, unless they took too many in 24 hours."""
    most = ctx.config.pace.claims_per_day
    if most <= 0:
        return ctx.now
    starts = []
    for issue in _changed_since(ctx, ctx.now - 24 * HOUR, assignee=login):
        taken = [
            when
            for when, event in _events(ctx, int(issue["number"]), "assigned")
            if str((event.get("assignee") or {}).get("login") or "").lower() == login.lower()
        ]
        if taken and "pull_request" not in issue:
            starts.append(max(taken))
    return _room(starts, [(most, 24 * HOUR)], ctx.now)


def wait_text(now: datetime, until: datetime) -> str:
    """``in about 3 hours (after 14:35 UTC on 26 December)``, rounded up to the minute."""
    if until.second or until.microsecond:
        until = until.replace(second=0, microsecond=0) + timedelta(minutes=1)
    minutes = max(1, -((now - until) // timedelta(minutes=1)))
    if minutes < 60:
        wait = f"{minutes} minute{'' if minutes == 1 else 's'}"
    else:
        hours = round(minutes / 60)
        wait = f"about {hours} hour{'' if hours == 1 else 's'}"
    return f"in {wait} (after {until:%H:%M} UTC on {until.day} {until:%B})"


def held(ctx: Context, thread: dict[str, Any]) -> bool:
    """Whether this pull request is closed for being over a limit."""
    return "pull_request" in thread and _labelled(ctx, thread)


def let_in(ctx: Context, number: int) -> None:
    try:
        ctx.gh.delete(label_path(ctx.gh.base, number, ctx.config.pace.label))
    except GitHubError as exc:
        if exc.status != 404:  # 404: it's off already
            raise


def hold_back(ctx: Context, event: dict[str, Any]) -> bool:
    """Close a pull request that was opened over a limit. True while it is held back.

    A newer event cancels a run that hasn't finished, so this looks at every event of a new pull
    request, not just "opened", and a run that finds the label but an open pull request closes it.
    """
    pr = event["pull_request"]
    number, author = int(pr["number"]), str(pr["user"]["login"])
    close = (f"{ctx.gh.base}/issues/{number}", {"state": "closed"})
    if _labelled(ctx, pr):
        sender = event.get("sender") or {}
        if event.get("action") == "reopened" and (
            is_bot(sender) or ctx.can_triage(str(sender.get("login") or ""))
        ):
            let_in(ctx, number)
            return False
        if pr.get("state") == "open":
            ctx.gh.patch(*close)
        return True
    opened, limits = parse_time(pr.get("created_at")), _limits(ctx)
    if pr.get("state") != "open" or opened is None or not limits:
        return False
    if ctx.now - opened > max(window for _, window in limits) or ctx.can_triage(author):
        return False
    until = room_for_pull(ctx, author, number, opened)
    if until <= opened or _let_in(ctx, number):
        return False
    text = (
        f"Thanks for this, @{author}! You've opened a few pull requests in a short time, so I've "
        f"closed this one for now. Nothing is lost: comment `/reopen` "
        f"{wait_text(ctx.now, until)} and I'll open it again.\n\n"
        "Meanwhile, it's a good time to go through your change once more and get to know the code "
        "around it. Using AI is fine, we'd just love you to be able to explain your change in "
        f"your own words. {guide(ctx)}, so please give it another read too.\n\n"
        "You can still push to the branch, but please don't force-push or delete it, or GitHub "
        "can't reopen the pull request."
    )
    ctx.upsert_comment(number, PACE_MARKER, text)
    ctx.ensure_label(ctx.config.pace.label, "FBCA04", "Over the limit for now: /reopen it later")
    ctx.gh.post(f"{ctx.gh.base}/issues/{number}/labels", {"labels": [ctx.config.pace.label]})
    ctx.gh.patch(*close)
    return True
