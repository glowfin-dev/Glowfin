"""Run Pilotfish for the GitHub Actions event that started the job.

``python -m pilotfish`` with ``PYTHONPATH=.github/pilotfish``, in a checkout of the default
branch (never a pull request's code), with:

- ``GH_TOKEN``: the token to act with (the Pilotfish App's, or the workflow's own);
- ``PILOTFISH_LOGIN``: the account that token posts as;
- ``PILOTFISH_TOKEN_KIND``: ``app`` or ``actions``;
- ``PILOTFISH_TASK``: ``pull-request`` for the pull request check, else ``bot``;
- ``PILOTFISH_DISPATCH``: what a scheduled or manual run does: ``daily``, ``sweep`` or
  ``release``;
- the usual ``GITHUB_EVENT_NAME``, ``GITHUB_EVENT_PATH``, ``GITHUB_REPOSITORY``, ``GITHUB_REF_NAME``.

``python -m pilotfish notes 0.3.0`` prints that version's changelog section (for the release).
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import daily, follow, issues, pulls, releases, review
from .config import load
from .core import MARKER, Context, carry_on, is_bot, label_path, parse_commands, parse_time
from .github import GitHub, GitHubError
from .issues import Outcome, fail

Handler = Callable[[Context, dict[str, Any], str, str], Outcome]
HANDLERS: dict[str, Handler] = {
    "assign": issues.assign,
    "unassign": issues.unassign,
    "label": issues.label,
    "remove-label": issues.remove_label,
    "close": issues.close,
    "reopen": issues.reopen,
    "duplicate": issues.duplicate,
    "help": issues.help_command,
    "retest": pulls.retest,
    "update": pulls.update,
    "test": pulls.test,
    "lgtm": review.lgtm,
    "approve": review.approve,
    "hold": review.hold,
    "unhold": review.unhold,
    "merge": review.merge,
    "backport": releases.backport,
    "release": releases.release_command,
}


def on_comment(ctx: Context, event: dict[str, Any]) -> int:
    comment = event["comment"]
    thread = event["issue"]
    body = str(comment.get("body") or "")
    if is_bot(comment.get("user")) or MARKER in body:
        return 0
    actor = str(comment["user"]["login"])
    number = int(thread["number"])
    needs_info = ctx.config.issues.needs_info_label
    author = str((thread.get("user") or {}).get("login") or "")
    labels = {str(label.get("name")) for label in thread.get("labels") or []}
    if actor.lower() == author.lower() and needs_info in labels:
        try:  # the author answered
            ctx.gh.delete(label_path(ctx.gh.base, number, needs_info))
        except GitHubError:
            pass
        if thread.get("state") == "closed" and "pull_request" not in thread:
            # closed for want of an answer, which has now come
            ctx.gh.patch(f"{ctx.gh.base}/issues/{number}", {"state": "open"})
    ctx.said_at = parse_time(comment.get("created_at"))
    commands = parse_commands(body)[:10]
    if not commands:
        return 0
    said: list[str] = []
    failed = False
    for command in commands:
        try:
            outcome = HANDLERS[command.name](ctx, thread, actor, command.args)
        except Exception as exc:  # report it on the thread, and in the job log
            traceback.print_exc()
            outcome = fail(f"Something went wrong: {exc}")
        if outcome.message:
            prefix = f"`/{command.name}`: " if len(commands) > 1 else ""
            said.append(prefix + outcome.message)
        failed = failed or not outcome.ok
    if said:
        ctx.comment(number, f"{MARKER}\n" + "\n\n".join(said))
    if comment.get("id"):
        ctx.react(int(comment["id"]), "confused" if failed else "+1")
    return 0


def run(ctx: Context, event_name: str, event: dict[str, Any]) -> int:
    task = os.environ.get("PILOTFISH_TASK", "bot")
    if task == "pull-request":
        return pulls.run_check(ctx, event)
    if event_name == "issue_comment":
        return on_comment(ctx, event)
    if event_name == "pull_request_target" and event.get("action") == "closed":
        print(releases.tag_release(ctx, event["pull_request"]))
    elif event_name == "push":
        branch = os.environ.get("GITHUB_REF_NAME", "")
        if branch == "main" or branch.startswith("release/"):
            print(releases.sync_release_pr(ctx, branch)[1])
        if branch == "main":
            print("\n".join(follow.thank(ctx)))
    elif event_name == "workflow_run":
        run_info = event.get("workflow_run") or {}
        passed = run_info.get("conclusion") == "success"
        if run_info.get("name") == "Release":
            tag = str(run_info.get("head_branch") or "")
            if passed and tag.startswith("v"):
                print("Announced on", releases.announce(ctx, tag))
        elif run_info.get("event") == "pull_request":
            numbers = review.pulls_for_run(ctx, run_info)
            with carry_on("tell the author about the tests"):
                follow.tests_finished(ctx, run_info, numbers)
            if passed:  # merge what's reviewed
                review.merge_ready(ctx, numbers)
            for number in numbers:
                with carry_on(f"follow #{number}"):
                    follow.follow(ctx, dict(ctx.gh.get(f"{ctx.gh.base}/pulls/{number}")))
    elif event_name in ("schedule", "workflow_dispatch"):
        chosen = os.environ.get("PILOTFISH_DISPATCH")
        if chosen == "release":
            print(releases.sync_release_pr(ctx, "main", force=True)[1])
        elif chosen == "sweep":
            print("\n".join(follow.sweep(ctx)))
        else:
            print("\n".join(daily.run(ctx)))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(os.environ.get("PILOTFISH_ROOT", ".")).resolve()
    config = load(root / ".github" / "pilotfish.toml")
    if args[:1] == ["notes"] and len(args) == 2:
        changelog = (root / config.releases.changelog).read_text(encoding="utf-8")
        print(releases.notes_for(changelog, args[1]))
        return 0
    ctx = Context(
        gh=GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"]),
        config=config,
        bot_login=os.environ.get("PILOTFISH_LOGIN", "pilotfish-bot[bot]"),
        token_kind=os.environ.get("PILOTFISH_TOKEN_KIND", "app"),
        root=root,
    )
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    return run(ctx, event_name, event)


if __name__ == "__main__":
    raise SystemExit(main())
