"""The ``/glowfin`` bot for GitHub issues, pull requests and discussions, run by the bot Action.

Someone writes a command on a line of its own in a comment (or, for ``where``, an issue
opens when the Action has ``auto-locate`` on, or is assigned to someone when it has
``locate-on-assign`` on):

- ``/glowfin where``: where the issue lives in the code, with the places to read in order and
  the tests that call them (no LLM);
- ``/glowfin ask <question>``: an answer from the code whose every sentence cites the lines it
  comes from and was checked against them, linked to them at the checked-out commit;
- ``/glowfin check <statement>``: whether the code supports a statement;
- ``/glowfin help``.

The bot puts an eyes reaction on the comment when it starts and posts one reply. It never
answers a bot (itself included), or commands quoted or inside code blocks. What it posts can't
notify anyone or link anywhere but to the code (:mod:`glowfin.utils.markdown`), since questions,
issues and a model's text are written by others. Who may use which command
is the Action's choice: by default ``where`` is for everyone and ``ask`` and ``check``, which
spend the LLM budget, for the repository's owners, members and collaborators.

Run as ``python -m glowfin.bot`` with ``GITHUB_EVENT_NAME``, ``GITHUB_EVENT_PATH`` and
``GITHUB_REPOSITORY`` set (as on every Actions runner) and the ``gh`` CLI signed in with the
job's token. The parts that decide what to post are plain functions, tested without GitHub.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from glowfin.drift.github import _gh
from glowfin.utils.markdown import code, inert, without_mentions

if TYPE_CHECKING:
    from glowfin.api.engine import AppState
    from glowfin.storage.metadata import RepoRecord

MARKER = "<!-- glowfin-bot -->"
VERBS = ("where", "ask", "check", "help")
_ALIASES = {"locate": "where", "find": "where", "verify": "check", "fact-check": "check"}
_COMMAND_RE = re.compile(r"^\s*/glowfin(?:\s+([\w-]+))?(?:\s+(.*))?$")
_TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_MAX_INPUT = 2000
_MAX_BODY = 60_000
_DOCS = "https://glowfin-dev.github.io/Glowfin/docs/guides/github-bot/"
_NO_LLM = (
    "This needs an LLM, and the bot has none set up. Maintainers can give it one with the "
    "Action's `llm-backend` and `llm-api-key` inputs; `/glowfin where` works without one."
)


@dataclass(frozen=True)
class Command:
    verb: str  # where, ask, check, help
    text: str  # the question or statement (empty for where and help)


def parse_command(body: str) -> Command | None:
    """The first ``/glowfin`` command in a comment, outside code blocks and quotes. Drift's
    ``dismiss`` and ``restore`` belong to the drift Action and are left to it."""
    fence = False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence or line.lstrip().startswith(">"):
            continue
        match = _COMMAND_RE.match(line)
        if match is None:
            continue
        verb = (match.group(1) or "help").lower()
        verb = _ALIASES.get(verb, verb)
        if verb in ("dismiss", "ignore", "restore"):
            return None
        text = (match.group(2) or "").strip()
        if verb not in VERBS:
            return Command("help", "")
        return Command(verb, text[:_MAX_INPUT])
    return None


def may_use(verb: str, association: str, policy: dict[str, str]) -> bool:
    """Whether someone with this ``author_association`` may run ``verb``: ``everyone``,
    ``collaborators`` (owners, members and collaborators) or ``nobody``."""
    rule = policy.get(verb, "collaborators")
    if rule == "everyone":
        return True
    if rule == "collaborators":
        return association in _TRUSTED
    return False


def permitted(target: Target, policy: dict[str, str]) -> bool:
    """Whether the bot answers: a new issue it was set to answer, or a command its author may
    run. Help (and an unknown command) is for those who may run at least one command, so
    nobody else can make the bot post."""
    command = target.command
    if command is None:
        return False
    if target.association == "AUTO":
        return True
    if command.verb == "help":
        return any(may_use(verb, target.association, policy) for verb in VERBS[:3])
    return may_use(command.verb, target.association, policy)


def quoted(text: str) -> str:
    """What someone asked, as a quote above the reply."""
    return "> " + inert(text).replace("\n", "\n> ")


def footer(commit: str | None, what: str) -> str:
    at = f" at `{commit[:10]}`" if commit else ""
    return f"\n\n<sub>{what}{at} by [Glowfin]({_DOCS}). {MARKER}</sub>"


def help_reply(policy: dict[str, str]) -> str:
    def who(verb: str) -> str:
        rule = policy.get(verb, "collaborators")
        return {"everyone": "anyone", "collaborators": "maintainers", "nobody": "off"}[rule]

    return (
        "**Glowfin** answers from this repository's code, with links to the exact lines.\n\n"
        "| Command | What it does | Who |\n|---|---|---|\n"
        f"| `/glowfin where` | On an issue: the code it is about, in the order to read it, and "
        f"the tests that call it | {who('where')} |\n"
        f"| `/glowfin ask <question>` | An answer whose every sentence cites the code and was "
        f"checked against it | {who('ask')} |\n"
        f"| `/glowfin check <statement>` | Whether the code supports a statement | "
        f"{who('check')} |\n"
        f"{MARKER}"
    )


def is_bot(user: dict[str, Any] | None) -> bool:
    user = user or {}
    return user.get("type") == "Bot" or str(user.get("login", "")).endswith("[bot]")


# --- what to answer ------------------------------------------------------------------------------


async def where_reply(state: AppState, record: RepoRecord, title: str, body: str) -> str:
    from glowfin.explore.issues import Issue, issue_markdown, issue_payload, locate

    result = await locate(state, record, Issue(title=title, body=body))
    data = issue_payload(state, record, result)
    text = issue_markdown(data).split("\n", 2)[-1].lstrip()  # the comment sits on the issue
    return (
        "### Where to look\n\n"
        + without_mentions(text)
        + footer(record.head_sha, "Found from the issue's text, traces and names, with no LLM,")
    )


async def ask_reply(state: AppState, record: RepoRecord, question: str) -> str:
    from glowfin.api.engine import answer_events
    from glowfin.utils.links import forge_for, permalink

    tokens: list[str] = []
    notices: list[str] = []
    grounding: dict[str, Any] = {}
    error: dict[str, Any] | None = None
    async for event in answer_events(state, record, question):
        data = json.loads(event["data"])
        if event["event"] == "token":
            tokens.append(data["text"])
        elif event["event"] == "notice":
            notices.append(inert(data["message"]))
        elif event["event"] == "grounding":
            grounding = data
        elif event["event"] == "error":
            error = data
    answer = "".join(tokens).strip()
    if not answer:
        message = (error or {}).get("message") or "The code doesn't answer that."
        if (error or {}).get("type") == "not_found":
            message = f"Not found in this repository's code. {message}"
        elif (error or {}).get("type") == "llm_unconfigured":
            message = _NO_LLM
        return f"{quoted(question)}\n\n{without_mentions(message)}" + footer(
            record.head_sha, "Searched"
        )
    forge = forge_for(record.source) if record.head_sha else None
    sha = record.head_sha

    def link(path: str, start: int, end: int) -> str | None:
        return permalink(forge, sha, path, start, end) if forge and sha else None

    sentences = grounding.get("sentences") or []
    verified = sum(1 for s in sentences if s.get("label") == "verified")
    check = (
        f"{verified} of {len(sentences)} sentences checked against the lines they cite"
        if sentences
        else f"grounding {grounding.get('verdict', 'unknown')}"
    )
    body = "\n\n".join([quoted(question), inert(answer, link), *notices])
    return body + footer(record.head_sha, f"Answered from the code ({check})")


async def check_reply(state: AppState, record: RepoRecord, statement: str) -> str:
    from glowfin.api.engine import LLMUnavailableError, check_statement

    try:
        finding = await check_statement(state, record, statement)
    except LLMUnavailableError as exc:
        message = _NO_LLM if "not configured" in str(exc) else inert(str(exc))
        return f"{quoted(statement)}\n\n{message}" + footer(record.head_sha, "Checked")
    verdict = {
        "supported": "Supported by the code.",
        "contradicted": "Contradicted by the code.",
        "stale": "It names something that doesn't exist in the code.",
        "not_found": "The code doesn't settle it.",
    }[finding.status]
    parts = [quoted(statement), f"**{verdict}**"]
    if finding.reason:
        parts.append(inert(finding.reason))
    if finding.code_file:
        from glowfin.utils.links import forge_for, permalink

        start = finding.code_start or 1
        end = finding.code_end or start
        where = f"{finding.code_file}:{start}-{end}"
        forge = forge_for(record.source) if record.head_sha else None
        sha = record.head_sha
        url = permalink(forge, sha, finding.code_file, start, end) if forge and sha else None
        parts.append(f"Code: [{where}]({url})" if url else f"Code: {code(where)}")
    if finding.suggestion:
        # On lines of its own: a code block in it wouldn't be one after other text.
        parts += ["Suggested wording:", inert(finding.suggestion)]
    return "\n\n".join(parts) + footer(record.head_sha, "Checked")


# --- running in the Action -----------------------------------------------------------------------


@dataclass
class Target:
    """Where the reply goes and what it is about."""

    kind: str  # "issue" (issues and pull requests) or "discussion"
    number: int
    title: str
    body: str  # the issue's or discussion's text, for `where`
    comment_id: int | None  # the comment with the command (REST id), if any
    comment_node: str | None  # its GraphQL id, for discussions
    discussion_node: str | None
    association: str
    command: Command | None
    intro: str = ""  # a line before the reply
    assignee: str = ""  # for a reply to an assignment, who was assigned


def target_of(
    event_name: str, event: dict[str, Any], auto_locate: bool, locate_on_assign: bool = False
) -> Target | None:
    """What an Actions event asks the bot to do, or ``None`` when it asks nothing."""
    if event_name == "issues" and event.get("action") == "assigned":
        issue = event.get("issue") or {}
        person = event.get("assignee") or {}
        owner = ((event.get("repository") or {}).get("owner") or {}).get("login")
        if not locate_on_assign or is_bot(person) or person.get("login") == owner:
            return None
        if issue.get("pull_request") is not None or issue.get("state") != "open":
            return None
        return Target(
            "issue",
            int(issue["number"]),
            str(issue.get("title") or ""),
            str(issue.get("body") or ""),
            None,
            None,
            None,
            "AUTO",
            Command("where", ""),
            intro=f"A place to start for `{person.get('login')}`, who is working on this:",
            assignee=str(person.get("login") or ""),
        )
    if event_name == "issues" and event.get("action") == "opened":
        issue = event.get("issue") or {}
        if not auto_locate or is_bot(issue.get("user")):
            return None
        return Target(
            "issue",
            int(issue["number"]),
            str(issue.get("title") or ""),
            str(issue.get("body") or ""),
            None,
            None,
            None,
            "AUTO",
            Command("where", ""),
        )
    if event_name in ("issue_comment", "discussion_comment") and event.get("action") == "created":
        comment = event.get("comment") or {}
        if is_bot(comment.get("user")) or MARKER in str(comment.get("body") or ""):
            return None
        command = parse_command(str(comment.get("body") or ""))
        if command is None:
            return None
        thread = event.get("issue") or event.get("discussion") or {}
        kind = "issue" if event_name == "issue_comment" else "discussion"
        return Target(
            kind,
            int(thread["number"]),
            str(thread.get("title") or ""),
            str(thread.get("body") or ""),
            int(comment["id"]) if comment.get("id") else None,
            comment.get("node_id"),
            thread.get("node_id"),
            str(comment.get("author_association") or "NONE"),
            command,
        )
    return None


async def reply_for(
    target: Target, state: AppState, record: RepoRecord, policy: dict[str, str]
) -> str | None:
    """The reply to post, or ``None`` when the command isn't allowed (it is then ignored)."""
    command = target.command
    if command is None or not permitted(target, policy):
        return None
    if command.verb == "help":
        return help_reply(policy)
    if command.verb == "where":  # about the text after the command, else the thread's own
        reply = await where_reply(state, record, target.title, command.text or target.body)
        return f"{target.intro}\n\n{reply}" if target.intro else reply
    if not command.text:
        return f"Write it after the command: `/glowfin {command.verb} <text>`. {MARKER}"
    if command.verb == "ask":
        return await ask_reply(state, record, command.text)
    return await check_reply(state, record, command.text)


def _react(repo: str, target: Target, content: str) -> None:
    try:
        if target.kind == "issue" and target.comment_id:
            _gh(
                f"repos/{repo}/issues/comments/{target.comment_id}/reactions",
                "-X",
                "POST",
                body={"content": content},
            )
        elif target.kind == "discussion" and target.comment_node:
            emoji = {"eyes": "EYES", "rocket": "ROCKET", "confused": "CONFUSED"}[content]
            _graphql(
                "mutation($id: ID!, $c: ReactionContent!) "
                "{ addReaction(input: {subjectId: $id, content: $c}) { clientMutationId } }",
                id=target.comment_node,
                c=emoji,
            )
    except RuntimeError as exc:
        print(f"::warning::Couldn't react: {exc}", file=sys.stderr)


def _post(repo: str, target: Target, body: str) -> None:
    if len(body) > _MAX_BODY:  # cut between lines, since half a line can turn code into text
        body = body[:_MAX_BODY].rpartition("\n")[0]
    if target.kind == "issue":
        _gh(f"repos/{repo}/issues/{target.number}/comments", "-X", "POST", body={"body": body})
        return
    variables: dict[str, str] = {"id": str(target.discussion_node), "body": body}
    reply_to = ""
    if target.comment_node:
        variables["reply"] = target.comment_node
        reply_to = ", replyToId: $reply"
    _graphql(
        "mutation($id: ID!, $body: String!"
        + (", $reply: ID!" if reply_to else "")
        + ") { addDiscussionComment(input: {discussionId: $id, body: $body"
        + reply_to
        + "}) { clientMutationId } }",
        **variables,
    )


def _skip_assignment(repo: str, target: Target) -> bool:
    """Whether an assignment needs no "where to start": the assignee is a maintainer (anyone
    with write access), or the bot has said where the issue lives already."""
    try:
        role = _gh(f"repos/{repo}/collaborators/{target.assignee}/permission") or {}
    except RuntimeError:  # 404: not a collaborator
        role = {}
    if role.get("role_name") in ("admin", "maintain", "write"):
        return True
    try:
        comments = _gh(f"repos/{repo}/issues/{target.number}/comments?per_page=100") or []
    except RuntimeError:
        return False
    return any(
        MARKER in str(c.get("body") or "") and "### Where to look" in str(c.get("body") or "")
        for c in comments
    )


def _graphql(query: str, **variables: str) -> Any:
    return _gh("graphql", body={"query": query, "variables": variables})


def _engine(path: Path) -> tuple[AppState, RepoRecord]:
    from glowfin.api.engine import build_state
    from glowfin.config import get_config
    from glowfin.storage.lookup import match_repo

    state = build_state(get_config())
    record = match_repo(state.metadata.list_repos(), None, path.resolve())
    if record is None or record.status != "ready":
        raise RuntimeError(f"{path} isn't indexed; run `glowfin index {path}` first.")
    return state, record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m glowfin.bot")
    parser.add_argument("--path", type=Path, default=Path("."))
    parser.add_argument(
        "--where", default="everyone", choices=["everyone", "collaborators", "nobody"]
    )
    parser.add_argument(
        "--ask", default="collaborators", choices=["everyone", "collaborators", "nobody"]
    )
    parser.add_argument(
        "--check", default="collaborators", choices=["everyone", "collaborators", "nobody"]
    )
    parser.add_argument("--auto-locate", action="store_true")
    parser.add_argument(
        "--locate-on-assign",
        action="store_true",
        help="reply with where to start when an issue is assigned to someone",
    )
    parser.add_argument(
        "--needs-index",
        action="store_true",
        help="print true if the event asks for something the bot will do, else false",
    )
    args = parser.parse_args(argv)
    policy = {"where": args.where, "ask": args.ask, "check": args.check}
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    repo = os.environ["GITHUB_REPOSITORY"]
    target = target_of(event_name, event, args.auto_locate, args.locate_on_assign)
    if target is not None and target.assignee and _skip_assignment(repo, target):
        target = None
    command = target.command if target is not None else None
    allowed = target is not None and permitted(target, policy)
    if args.needs_index:
        print("true" if allowed and command is not None and command.verb != "help" else "false")
        return 0
    if target is None or command is None or not allowed:
        print("Nothing to do for this event.")
        return 0
    _react(repo, target, "eyes")
    try:
        if command.verb == "help":
            body = help_reply(policy)
        else:
            state, record = _engine(args.path)
            body = asyncio.run(reply_for(target, state, record, policy)) or ""
        if body:
            _post(repo, target, body)
            print(f"Replied on #{target.number}.")
    except Exception as exc:
        _react(repo, target, "confused")
        print(f"::error::The bot couldn't answer: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
