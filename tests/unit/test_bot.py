"""The /glowfin bot: which comments are commands, who may run them, what it posts and where."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from glowfin import bot
from glowfin.bot import MARKER, Command, may_use, parse_command, target_of

POLICY = {"where": "everyone", "ask": "collaborators", "check": "nobody"}


@pytest.mark.parametrize(
    ("body", "command"),
    [
        ("/glowfin where", Command("where", "")),
        (
            "Thanks!\n  /glowfin ask how are retries configured?  \nmore",
            Command("ask", "how are retries configured?"),
        ),
        ("/glowfin locate", Command("where", "")),
        ("/glowfin verify Timeouts default to 30s.", Command("check", "Timeouts default to 30s.")),
        ("/glowfin", Command("help", "")),
        ("/glowfin frobnicate", Command("help", "")),
        ("/glowfin dismiss 0123456789abcdef stale", None),  # the drift Action's
        ("> /glowfin ask quoted from someone else", None),
        ("```\n/glowfin ask in a code block\n```", None),
        ("see /glowfin ask in the middle of a line", None),
        ("/glowfinder where", None),
    ],
)
def test_parse_command(body: str, command: Command | None) -> None:
    assert parse_command(body) == command


def test_long_text_is_cut() -> None:
    command = parse_command("/glowfin ask " + "x" * 5000)
    assert command is not None and len(command.text) == 2000


@pytest.mark.parametrize(
    ("verb", "association", "allowed"),
    [
        ("where", "NONE", True),
        ("ask", "CONTRIBUTOR", False),
        ("ask", "COLLABORATOR", True),
        ("ask", "OWNER", True),
        ("check", "OWNER", False),
    ],
)
def test_who_may_run_what(verb: str, association: str, allowed: bool) -> None:
    assert may_use(verb, association, POLICY) is allowed


def test_a_long_reply_is_cut_between_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[Any] = []
    monkeypatch.setattr(bot, "_gh", lambda *args, body: posted.append(body["body"]))
    monkeypatch.setattr(bot, "_MAX_BODY", 30)
    target = target_of("issue_comment", comment_event("/glowfin help"), auto_locate=False)
    assert target is not None
    bot._post("o/r", target, "first line\nsecond `<a href=x>` line")
    assert posted == ["first line"]


def test_help_is_only_for_people_who_may_run_something() -> None:
    event = comment_event("/glowfin help", association="NONE")
    target = target_of("issue_comment", event, auto_locate=False)
    assert target is not None
    assert bot.permitted(target, POLICY)  # anyone may run `where`
    closed = {"where": "collaborators", "ask": "collaborators", "check": "nobody"}
    assert not bot.permitted(target, closed)


def test_help_says_who_may_use_each_command() -> None:
    text = bot.help_reply(POLICY)
    assert "| `/glowfin where` |" in text and "| anyone |" in text
    assert "| maintainers |" in text and "| off |" in text and MARKER in text


# --- events ------------------------------------------------------------------------------------


def comment_event(
    body: str, *, association: str = "MEMBER", login: str = "maintainer"
) -> dict[str, Any]:
    return {
        "action": "created",
        "issue": {
            "number": 42,
            "title": "Crash",
            "body": "It crashes in `send_file`.",
            "node_id": "I_1",
        },
        "comment": {
            "id": 7,
            "node_id": "IC_7",
            "body": body,
            "author_association": association,
            "user": {"login": login, "type": "User"},
        },
    }


def test_a_comment_command_targets_its_issue() -> None:
    target = target_of("issue_comment", comment_event("/glowfin where"), auto_locate=False)
    assert target is not None
    assert (target.kind, target.number, target.comment_id, target.association) == (
        "issue",
        42,
        7,
        "MEMBER",
    )
    assert target.command == Command("where", "") and target.body.startswith("It crashes")


def test_bots_and_its_own_replies_are_ignored() -> None:
    assert (
        target_of(
            "issue_comment", comment_event("/glowfin where", login="github-actions[bot]"), False
        )
        is None
    )
    assert target_of("issue_comment", comment_event(f"/glowfin where {MARKER}"), False) is None
    assert target_of("issue_comment", comment_event("Nice, thanks"), False) is None


def test_new_issues_only_with_auto_locate() -> None:
    event = {
        "action": "opened",
        "issue": {"number": 3, "title": "T", "body": "B", "user": {"login": "x"}},
    }
    assert target_of("issues", event, auto_locate=False) is None
    target = target_of("issues", event, auto_locate=True)
    assert (
        target is not None
        and target.command == Command("where", "")
        and target.association == "AUTO"
    )


def test_assigned_issues_get_where_to_start_only_when_asked() -> None:
    event = {
        "action": "assigned",
        "issue": {"number": 3, "title": "T", "body": "B", "state": "open", "user": {"login": "x"}},
        "assignee": {"login": "ana", "type": "User"},
        "repository": {"owner": {"login": "owner"}},
    }
    assert target_of("issues", event, auto_locate=True) is None
    target = target_of("issues", event, auto_locate=False, locate_on_assign=True)
    assert target is not None and target.command == Command("where", "")
    assert target.association == "AUTO" and "`ana`" in target.intro and "@ana" not in target.intro
    assert target.assignee == "ana"
    for change in (
        {"assignee": {"login": "owner", "type": "User"}},
        {"assignee": {"login": "helper[bot]", "type": "Bot"}},
        {"issue": {**event["issue"], "state": "closed"}},
        {"issue": {**event["issue"], "pull_request": {}}},
    ):
        assert target_of("issues", {**event, **change}, False, locate_on_assign=True) is None


def test_assignments_skip_maintainers_and_issues_already_located(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = bot.Target("issue", 3, "T", "B", None, None, None, "AUTO", None, assignee="ana")
    answers: dict[str, Any] = {}

    def fake_gh(path: str, *args: str, body: Any = None) -> Any:
        if path not in answers:
            raise RuntimeError("HTTP 404")
        return answers[path]

    monkeypatch.setattr(bot, "_gh", fake_gh)
    assert not bot._skip_assignment("o/r", target)  # not a collaborator, nothing posted yet
    answers["repos/o/r/collaborators/ana/permission"] = {"role_name": "write"}
    assert bot._skip_assignment("o/r", target)
    answers["repos/o/r/collaborators/ana/permission"] = {"role_name": "read"}
    answers["repos/o/r/issues/3/comments?per_page=100"] = [
        {"body": f"### Where to look\n\nsrc/a.py {MARKER}"}
    ]
    assert bot._skip_assignment("o/r", target)


def test_discussions_reply_in_the_thread() -> None:
    event = comment_event("/glowfin ask where is X?")
    event["discussion"] = event.pop("issue")
    target = target_of("discussion_comment", event, auto_locate=False)
    assert target is not None
    assert (target.kind, target.discussion_node, target.comment_node) == (
        "discussion",
        "I_1",
        "IC_7",
    )


# --- running -----------------------------------------------------------------------------------


@pytest.fixture()
def github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def gh(*args: str, body: dict[str, Any] | None = None) -> Any:
        calls.append((*args, json.dumps(body, sort_keys=True) if body else ""))
        return {}

    monkeypatch.setattr(bot, "_gh", gh)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "issue_comment")
    return calls


def _event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]) -> None:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))


def test_help_is_answered_without_an_index(
    github: list[tuple[str, ...]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _event(tmp_path, monkeypatch, comment_event("/glowfin help", association="NONE"))
    assert bot.main(["--ask", "collaborators"]) == 0
    assert github[0][0] == "repos/o/r/issues/comments/7/reactions"  # eyes first
    assert github[1][0] == "repos/o/r/issues/42/comments"
    assert "/glowfin where" in json.loads(github[1][-1])["body"]


def test_a_command_someone_may_not_run_is_ignored_quietly(
    github: list[tuple[str, ...]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _event(tmp_path, monkeypatch, comment_event("/glowfin ask why?", association="NONE"))
    assert bot.main(["--needs-index"]) == 0
    assert capsys.readouterr().out.strip() == "false"
    assert bot.main([]) == 0
    assert github == []  # no reaction, no reply


def test_a_failure_is_marked_on_the_comment(
    github: list[tuple[str, ...]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _event(tmp_path, monkeypatch, comment_event("/glowfin where"))

    def no_index(path: Path) -> Any:
        raise RuntimeError("not indexed")

    monkeypatch.setattr(bot, "_engine", no_index)
    assert bot.main(["--needs-index"]) == 0
    assert bot.main([]) == 1
    reactions = [json.loads(c[-1])["content"] for c in github if c[0].endswith("/reactions")]
    assert reactions == ["eyes", "confused"]


async def test_where_on_a_discussion_posts_a_threaded_reply(
    github: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    event = comment_event("/glowfin help")
    event["discussion"] = event.pop("issue")
    target = target_of("discussion_comment", event, auto_locate=False)
    assert target is not None
    bot._post("o/r", target, "hello")
    query = json.loads(github[0][-1])
    assert github[0][0] == "graphql"
    assert "replyToId: $reply" in query["query"]
    assert query["variables"] == {"id": "I_1", "body": "hello", "reply": "IC_7"}


# --- replies without an LLM ---------------------------------------------------------------------


RECORD = SimpleNamespace(head_sha="0123456789abcdef", source="/nonexistent")


async def test_ask_without_an_llm_says_how_to_give_it_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import glowfin.api.engine

    async def events(state: Any, record: Any, question: str) -> Any:
        message = {"message": "The LLM API key is not configured.", "type": "llm_unconfigured"}
        yield {"event": "error", "data": json.dumps(message)}

    monkeypatch.setattr(glowfin.api.engine, "answer_events", events)
    reply = await bot.ask_reply(None, RECORD, "How do @octocat's retries work?")  # type: ignore[arg-type]
    assert reply.startswith("> How do @​octocat's retries work?\n\nThis needs an LLM")
    assert (
        "`llm-api-key`" in reply and "`0123456789`" in reply and reply.endswith(f"{MARKER}</sub>")
    )


async def test_check_without_an_llm_replies_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import glowfin.api.engine

    async def check(state: Any, record: Any, statement: str) -> Any:
        raise glowfin.api.engine.LLMUnavailableError(
            "The LLM API key is not configured on the server."
        )

    monkeypatch.setattr(glowfin.api.engine, "check_statement", check)
    reply = await bot.check_reply(None, RECORD, "Retries default to 3.")  # type: ignore[arg-type]
    assert reply.startswith("> Retries default to 3.\n\nThis needs an LLM")


async def test_an_answer_links_only_to_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    import glowfin.api.engine
    import glowfin.utils.links

    answer = (
        "`handlers[name](event)` calls it [src/a.py:1-2]. "
        "See [this](https://site.example), <a href='https://site.example'>that</a> or @octocat."
    )

    async def events(state: Any, record: Any, question: str) -> Any:
        yield {"event": "token", "data": json.dumps({"text": answer})}

    monkeypatch.setattr(glowfin.api.engine, "answer_events", events)
    record = SimpleNamespace(head_sha="0123456789abcdef", source="/repo")
    forge = glowfin.utils.links.Forge("https://github.com/o/r", "github")
    monkeypatch.setattr(glowfin.utils.links, "forge_for", lambda source: forge)
    reply = await bot.ask_reply(None, record, "Ask <b>@octocat</b>")  # type: ignore[arg-type]
    assert reply.startswith(
        "> Ask &lt;b>@\u200boctocat&lt;/b>\n\n`handlers[name](event)` calls it "
    )
    link = "[src/a.py:1-2](https://github.com/o/r/blob/0123456789abcdef/src/a.py#L1-L2)"
    assert link in reply
    shown = reply.replace(link, "").replace("`handlers[name](event)`", "").split("<sub>")[0]
    assert "](" not in shown.replace("\\](", "") and "://" not in shown and "<a" not in shown
    assert "@octocat" not in shown


async def test_ask_reply_includes_truncation_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    import glowfin.api.engine

    async def events(*args: Any) -> Any:
        yield {"event": "token", "data": json.dumps({"text": "Verified answer."})}
        yield {"event": "notice", "data": json.dumps({"message": "Cut off at the token limit."})}

    monkeypatch.setattr(glowfin.api.engine, "answer_events", events)
    reply = await bot.ask_reply(None, RECORD, "How?")  # type: ignore[arg-type]
    assert "Verified answer." in reply and "Cut off at the token limit." in reply
