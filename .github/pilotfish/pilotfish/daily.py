"""What Pilotfish does once a day: quiet claims, ``needs-info`` issues and the dashboard.

- A contributor's claim with no update (no comment from them and no open pull request of
  theirs that mentions the issue) for ``remind_after_days`` gets a friendly reminder; with no
  answer by ``unassign_after_days`` the issue goes back to the pool.
- An issue labelled ``needs-info`` whose author hasn't replied for
  ``close_needs_info_after_days`` is closed as not planned (the label comes off as soon as the
  author comments, and anyone can reopen).
- A pull request that has waited for its author for ``remind_after_days`` gets a friendly
  reminder, once. Nothing is closed.
- One issue, the maintainer dashboard, lists what is waiting on a maintainer, the claimed issues,
  the next release and open backports.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import follow, review
from .core import Context, is_bot, parse_time, quiet
from .releases import read_version, release_branch

DASHBOARD_MARKER = "<!-- pilotfish:dashboard -->"
PULL_REMINDER_MARKER = "<!-- pilotfish:pull-reminder -->"


def _reminder_marker(login: str) -> str:
    return f"<!-- pilotfish:reminder {login.lower()} -->"


@dataclass
class Claim:
    number: int
    title: str
    login: str
    assigned: datetime
    last: datetime  # assignment or the assignee's latest comment
    reminded: datetime | None  # a reminder newer than ``last``
    pull_request: int | None  # an open pull request of theirs that mentions the issue


def _latest(times: Any) -> datetime | None:
    found = [t for t in times if t is not None]
    return max(found) if found else None


def _timeline(ctx: Context, number: int) -> list[dict[str, Any]]:
    return list(ctx.gh.paginate(f"{ctx.gh.base}/issues/{number}/timeline"))


def claim_of(ctx: Context, issue: dict[str, Any], login: str) -> Claim:
    events = _timeline(ctx, int(issue["number"]))
    key = login.lower()
    assigned = _latest(
        parse_time(e.get("created_at"))
        for e in events
        if e.get("event") == "assigned"
        and str((e.get("assignee") or {}).get("login", "")).lower() == key
    ) or parse_time(issue.get("created_at"))
    assert assigned is not None
    last = assigned
    reminded: datetime | None = None
    pull_request = None
    for event in events:
        when = parse_time(event.get("created_at")) or assigned
        actor = str((event.get("actor") or event.get("user") or {}).get("login", "")).lower()
        if event.get("event") == "commented" and when > assigned:
            if actor == key:
                last = max(last, when)
            elif actor == ctx.bot_login.lower() and str(event.get("body") or "").startswith(
                _reminder_marker(key)
            ):
                reminded = max(reminded or when, when)
        if event.get("event") == "cross-referenced":
            source = (event.get("source") or {}).get("issue") or {}
            author = str((source.get("user") or {}).get("login", "")).lower()
            if "pull_request" in source and source.get("state") == "open" and author == key:
                pull_request = int(source["number"])
    if reminded is not None and reminded < last:
        reminded = None  # they answered the reminder
    return Claim(
        int(issue["number"]), str(issue.get("title") or ""), login, assigned, last, reminded,
        pull_request,
    )  # fmt: skip


def _open_issues(ctx: Context, **params: Any) -> list[dict[str, Any]]:
    return [
        issue
        for issue in ctx.gh.paginate(f"{ctx.gh.base}/issues", state="open", **params)
        if "pull_request" not in issue
    ]


def claims(ctx: Context) -> list[Claim]:
    found = []
    for issue in _open_issues(ctx, assignee="*"):
        for person in issue.get("assignees") or []:
            login = str(person["login"])
            if not is_bot(person) and not ctx.is_maintainer(login):
                found.append(claim_of(ctx, issue, login))
    return found


def check_claims(ctx: Context) -> list[str]:
    rules = ctx.config.assign
    remind = timedelta(days=rules.remind_after_days)
    grace = timedelta(days=rules.unassign_after_days - rules.remind_after_days)
    done = []
    for claim in claims(ctx):
        if claim.pull_request is not None:
            continue
        if claim.reminded is None and ctx.now - claim.last >= remind:
            ctx.comment(
                claim.number,
                f"{_reminder_marker(claim.login)}\n@{claim.login}, how is this going? There's "
                f"been no update for {(ctx.now - claim.last).days} days. Reply here if you're "
                "still on it (questions are welcome), or comment `/unassign` to free it. If "
                f"there's no answer in {grace.days} days, I'll give it back to the pool.",
            )
            done.append(f"reminded {claim.login} on #{claim.number}")
        elif claim.reminded is not None and ctx.now - claim.reminded >= grace:
            ctx.gh.delete(
                f"{ctx.gh.base}/issues/{claim.number}/assignees", {"assignees": [claim.login]}
            )
            ctx.comment(
                claim.number,
                f"I've unassigned {quiet(claim.login)}, since there was no update after the "
                "reminder, so the issue is free again. Thanks for looking at it! You're welcome "
                "to claim it again with `/assign` if it's still free.",
            )
            done.append(f"unassigned {claim.login} from #{claim.number}")
    return done


def _labelled(ctx: Context, number: int, label: str) -> datetime | None:
    """When a label was last put on an issue or pull request."""
    return _latest(
        parse_time(e.get("created_at"))
        for e in _timeline(ctx, number)
        if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == label
    )


def remind_authors(ctx: Context) -> list[str]:
    """Remind authors of pull requests that have waited for them for a while, once each time."""
    label = ctx.config.review.waiting_label
    after = timedelta(days=ctx.config.pulls.remind_after_days)
    done: list[str] = []
    if not after:
        return done
    for pr in ctx.gh.paginate(f"{ctx.gh.base}/pulls", state="open"):
        if label not in {str(x["name"]) for x in pr.get("labels") or []}:
            continue
        number, author = int(pr["number"]), str(pr["user"]["login"])
        since = _labelled(ctx, number, label)
        if since is None or ctx.now - since < after or not follow.by_contributor(ctx, pr):
            continue
        comments = ctx.comments(number)
        active = _latest(
            [review.arrived(ctx, str(pr["head"]["sha"]))]  # their latest push
            + [
                parse_time(c.get("created_at"))
                for c in comments
                if str((c.get("user") or {}).get("login", "")).lower() == author.lower()
            ]
        )
        reminded = _latest(
            parse_time(c.get("created_at")) for c in comments if ctx.marked(c, PULL_REMINDER_MARKER)
        )
        if (active and ctx.now - active < after) or (reminded and reminded > since):
            continue
        ctx.comment(
            number,
            f"{PULL_REMINDER_MARKER}\n@{author}, how is this going? The next step here is yours, "
            f"and it's been quiet for {(ctx.now - max(since, active or since)).days} days. If "
            "you need help or more time, just say so here. Questions are always welcome.",
        )
        done.append(f"reminded {author} on #{number}")
    return done


def close_needs_info(ctx: Context) -> list[str]:
    label = ctx.config.issues.needs_info_label
    after = timedelta(days=ctx.config.issues.close_needs_info_after_days)
    done = []
    for issue in _open_issues(ctx, labels=label):
        labelled = _labelled(ctx, int(issue["number"]), label)
        if labelled is None or ctx.now - labelled < after:
            continue
        ctx.comment(
            int(issue["number"]),
            f"Closing this, since we haven't heard back for {after.days} days. If you can add "
            "the details, comment here and it will reopen.",
        )
        ctx.gh.patch(
            f"{ctx.gh.base}/issues/{issue['number']}",
            {"state": "closed", "state_reason": "not_planned"},
        )
        done.append(f"closed #{issue['number']}")
    return done


def _ago(days: int) -> str:
    return "today" if days == 0 else "1 day ago" if days == 1 else f"{days} days ago"


def last_word(ctx: Context, item: dict[str, Any]) -> tuple[str, datetime | None, str]:
    """Who acted last on an issue or pull request (bots aside), when, and how: opened it,
    commented, or for a pull request also reviewed it or pushed to it."""
    number = int(item["number"])
    author = str((item.get("user") or {}).get("login", ""))
    events: list[tuple[datetime, str, str]] = []

    def add(when: Any, who: str, how: str) -> None:
        moment = parse_time(when)
        if moment is not None and who:
            events.append((moment, who, how))

    add(item.get("created_at"), author, "opened it")
    for comment in ctx.comments(number):
        if not is_bot(comment.get("user")):
            add(comment.get("created_at"), str(comment["user"]["login"]), "commented")
    if "pull_request" in item:
        base = f"{ctx.gh.base}/pulls/{number}"
        for given in ctx.gh.paginate(f"{base}/reviews"):
            if not is_bot(given.get("user")):
                add(given.get("submitted_at"), str(given["user"]["login"]), "reviewed")
        for comment in ctx.gh.paginate(f"{base}/comments"):
            if not is_bot(comment.get("user")):
                add(comment.get("created_at"), str(comment["user"]["login"]), "commented")
        commits = list(ctx.gh.paginate(f"{base}/commits"))
        if commits:
            pushed = ((commits[-1].get("commit") or {}).get("committer") or {}).get("date")
            who = str((commits[-1].get("author") or {}).get("login") or author)
            add(pushed, who, "pushed")
    if not events:
        return author, None, ""
    when, who, how = max(events, key=lambda event: event[0])
    return who, when, how


def _waiting(ctx: Context, dashboard: int | None) -> list[str]:
    """Open issues and pull requests where someone other than a maintainer acted last."""
    limit = timedelta(days=ctx.config.dashboard.waiting_after_days)
    rows = []
    for item in ctx.gh.paginate(f"{ctx.gh.base}/issues", state="open", sort="updated"):
        number = int(item["number"])
        if number == dashboard or is_bot(item.get("user")):
            continue
        who, when, how = last_word(ctx, item)
        if when is None or ctx.is_maintainer(who) or ctx.now - when < limit:
            continue
        kind = "PR" if "pull_request" in item else "Issue"
        rows.append(
            f"| {kind} #{number} | {item.get('title')} | {quiet(who)} {how}, "
            f"{_ago((ctx.now - when).days)} |"
        )
    if not rows:
        return ["Nothing is waiting on a maintainer."]
    return ["| | Title | Last activity |", "|---|---|---|", *rows]


def dashboard_text(ctx: Context, dashboard: int | None) -> str:
    lines = [
        "Pilotfish keeps this issue up to date once a day. It lists what needs a maintainer. "
        "Please don't comment here; act on the linked issues and pull requests.",
        "",
        f"## Waiting on a maintainer for {ctx.config.dashboard.waiting_after_days}+ days",
        "",
        *_waiting(ctx, dashboard),
        "",
        "## Claimed issues",
        "",
    ]
    rows = []
    for claim in claims(ctx):
        state = f"PR #{claim.pull_request}" if claim.pull_request else (
            f"quiet for {(ctx.now - claim.last).days} days"
            + (", reminded" if claim.reminded else "")
        )  # fmt: skip
        rows.append(f"| #{claim.number} | {claim.title} | {quiet(claim.login)} | {state} |")
    lines += ["| Issue | Title | Claimed by | State |", "|---|---|---|---|", *rows] if rows else [
        "No issue is claimed."
    ]  # fmt: skip
    owner = ctx.gh.repo.split("/")[0]
    head = f"{owner}:{release_branch(ctx, 'main')}"
    release = ctx.gh.get(f"{ctx.gh.base}/pulls", state="open", head=head)
    lines += ["", "## Next release", ""]
    if release:
        lines.append(f"#{release[0]['number']} {release[0]['title']}")
    else:
        lines.append(f"Nothing waiting; the current version is {read_version(ctx.root)}.")
    backports = [
        pr
        for pr in ctx.gh.paginate(f"{ctx.gh.base}/pulls", state="open")
        if str(pr["base"]["ref"]).startswith("release/")
    ]
    lines += ["", "## Open backports", ""]
    lines += [f"- #{pr['number']} {pr['title']}" for pr in backports] or ["None."]
    lines += ["", f"Updated {ctx.now:%Y-%m-%d %H:%M} UTC."]
    return "\n".join(lines)


def update_dashboard(ctx: Context) -> str:
    title = ctx.config.dashboard.title
    mine = [
        issue
        for issue in ctx.gh.paginate(f"{ctx.gh.base}/issues", state="open", creator=ctx.bot_login)
        if DASHBOARD_MARKER in str(issue.get("body") or "")
    ]
    number = int(mine[0]["number"]) if mine else None
    body = f"{DASHBOARD_MARKER}\n{dashboard_text(ctx, number)}"
    if number is None:
        created = ctx.gh.post(f"{ctx.gh.base}/issues", {"title": title, "body": body})
        return f"Opened the dashboard, #{created['number']}."
    ctx.gh.patch(f"{ctx.gh.base}/issues/{number}", {"body": body})
    return f"Updated the dashboard, #{number}."


def ensure_labels(ctx: Context) -> list[str]:
    """Create the labels Pilotfish's rules use, if they're missing."""
    pulls, issues, assign = ctx.config.pulls, ctx.config.issues, ctx.config.assign
    wanted = [
        (issues.needs_info_label, "D4C5F9", "Waiting for details from the author"),
        (pulls.no_issue_label, "EDEDED", "This pull request needs no linked issue"),
        (pulls.skip_changelog_label, "EDEDED", "This pull request needs no changelog entry"),
        *[(name, "FBCA04", "The approach isn't agreed yet") for name in assign.unclaimable_labels],
    ]
    for name, colour, description in wanted:
        ctx.ensure_label(name, colour, description)
    return []


def run(ctx: Context) -> list[str]:
    return [
        *ensure_labels(ctx),
        *check_claims(ctx),
        *close_needs_info(ctx),
        update_dashboard(ctx),
        *follow.sweep(ctx),
        *remind_authors(ctx),
    ]
