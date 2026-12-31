"""Tests for the LLM drift judge, with a scripted fake LLM."""

from __future__ import annotations

import json
from pathlib import Path

from glowfin.drift.judge import (
    _DEFEND_SYSTEM,
    Item,
    StatementJudge,
    _evidence,
    _fields,
    _quote_of,
)
from glowfin.drift.statements import Statement
from glowfin.generation.prompt import ContextExcerpt
from glowfin.utils.cache import DiskCache

EXCERPT = ContextExcerpt(
    "config.py",
    4,
    6,
    "Settings",
    "class",
    "python",
    ("class Settings:", "    timeout = 30", "    retries = 2"),
)


class ScriptedLLM:
    """Replies in order. The last look (asked whether the documentation is right) answers from
    ``defend`` when given, else agrees it is wrong, quoting what the second look quoted."""

    model = "fake-model"

    def __init__(self, *replies: object, defend: list[dict[str, object]] | None = None) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.defend = list(defend or [])
        self.prompts: list[tuple[str | None, str]] = []
        self._quote = ""

    async def complete(self, messages: list[dict[str, str]], system: str | None = None) -> str:
        self.prompts.append((system, messages[0]["content"]))
        if system == _DEFEND_SYSTEM:
            if self.defend:
                return json.dumps(self.defend.pop(0))
            return json.dumps({"verdict": "wrong", "code_quote": self._quote, "reason": "So."})
        reply = self.replies.pop(0)
        if "{" in reply and "[" not in reply.split("{", 1)[0]:  # a second look's object
            self._quote = _quote_of(_fields(reply))
        return reply


def _item(text: str = "The timeout is 30 seconds.", line: int = 3) -> Item:
    return Item(Statement("README.md", line, text, "Settings"), [EXCERPT])


def _verdict(verdict: str, evidence: str = "[C1:5-5]", sid: str = "S1") -> dict[str, str]:
    return {"id": sid, "verdict": verdict, "evidence": evidence, "reason": "Because."}


async def test_correct_verdict_with_cited_lines() -> None:
    llm = ScriptedLLM([_verdict("correct")])
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    (judged,) = await judge.judge([_item()])
    assert (judged.verdict, judged.file, judged.start, judged.end) == ("correct", "config.py", 5, 5)
    assert judge.calls == 1
    system, user = llm.prompts[0]
    assert system is not None and "incorrect" in system
    assert "S1. (README.md:3, under 'Settings') The timeout is 30 seconds." in user
    assert "    timeout = 30" in user


def _second_look(wrong: bool = True, **changes: str) -> dict[str, object]:
    reply: dict[str, object] = {
        "doc_says": "timeout 60 seconds",
        "code_quote": "timeout = 30",
        "code_does": "timeout 30",
        "wrong": wrong,
        "reason": "It is 30.",
    }
    return {**reply, **changes}


async def test_incorrect_is_confirmed_by_a_second_call() -> None:
    llm = ScriptedLLM([_verdict("incorrect")], _second_look())
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    (judged,) = await judge.judge([_item("The timeout is 60 seconds.")])
    # The first pass, the second look and the last look, asked with the code in both orders.
    assert judged.verdict == "incorrect" and judge.calls == 4
    assert "60 seconds" in llm.prompts[1][1]


async def test_a_contradiction_stands_only_if_asked_the_opposite_it_still_holds() -> None:
    # Asked whether the documentation is right, the last look may find it could be.
    for reply in (
        {"verdict": "right", "code_quote": "timeout = 30", "reason": "Close enough."},
        {"verdict": "unsure", "code_quote": "", "reason": "Can't tell."},
        {"verdict": "wrong", "code_quote": "", "reason": "No quote."},
        {"verdict": "wrong", "code_quote": "timeout = 99", "reason": "Not in the code."},
    ):
        llm = ScriptedLLM([_verdict("incorrect")], _second_look(), defend=[reply])
        judge = StatementJudge(llm)  # type: ignore[arg-type]
        (judged,) = await judge.judge([_item("The timeout is 60 seconds.")])
        assert judged.verdict == "unverifiable" and judge.calls == 3, reply
    # The opposite question, with the code in the opposite order.
    assert llm.prompts[2][0] == _DEFEND_SYSTEM


async def test_the_last_look_must_find_it_wrong_with_the_code_in_either_order() -> None:
    wrong = {"verdict": "wrong", "code_quote": "timeout = 30", "reason": "It is 30."}
    right = {"verdict": "right", "code_quote": "", "reason": "Could be."}
    llm = ScriptedLLM([_verdict("incorrect")], _second_look(), defend=[wrong, right])
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    (judged,) = await judge.judge([_item("The timeout is 60 seconds.")])
    assert judged.verdict == "unverifiable" and judge.calls == 4


async def test_the_last_look_sees_all_the_code_found() -> None:
    defaults = ContextExcerpt(
        "defaults.py",
        1,
        2,
        "set_defaults",
        "function",
        "python",
        ("def set_defaults(cfg):", "    cfg.timeout = cfg.timeout or 60"),
    )
    item = Item(
        Statement("README.md", 3, "The timeout is 60 seconds.", "Settings"), [EXCERPT, defaults]
    )
    llm = ScriptedLLM([_verdict("incorrect")], _second_look())
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    await judge.judge([item])
    assert "cfg.timeout or 60" not in llm.prompts[1][1]  # the second look: the cited file
    assert "cfg.timeout or 60" in llm.prompts[2][1]  # the last look: everything


async def test_the_later_looks_see_the_code_calling_the_cited_lines() -> None:
    caller = ContextExcerpt(
        "loader.py",
        50,
        53,
        "load",
        "function",
        "python",
        (
            "    if path.exists():",
            "        cfg = Settings.from_disk(path)",
            "    else:",
            "        cfg = Settings()",
        ),
    )
    asked: list[tuple[str, int, int]] = []

    async def around(file: str, start: int, end: int) -> list[ContextExcerpt]:
        asked.append((file, start, end))
        return [caller]

    llm = ScriptedLLM([_verdict("incorrect")], _second_look(wrong=False))
    judge = StatementJudge(llm, around=around)  # type: ignore[arg-type]
    await judge.judge([_item("A missing file falls back to the defaults.")])
    assert asked == [("config.py", 5, 5)]
    assert "Settings.from_disk(path)" in llm.prompts[1][1]


async def test_a_contradiction_resting_only_on_what_the_code_shown_lacks_is_dropped() -> None:
    llm = ScriptedLLM([_verdict("incorrect")], _second_look(only_absent=True))  # type: ignore[arg-type]
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    (judged,) = await judge.judge([_item("The timeout is 60 seconds.")])
    assert judged.verdict == "unverifiable" and "doesn't show" in judged.reason
    llm = ScriptedLLM([_verdict("incorrect")], _second_look(only_absent=False))  # type: ignore[arg-type]
    (judged,) = await StatementJudge(llm).judge([_item("The timeout is 60 seconds.")])  # type: ignore[arg-type]
    assert judged.verdict == "incorrect"


async def test_a_confirmed_contradiction_must_quote_the_code() -> None:
    for reply in (
        _second_look(code_quote="timeout = 60"),  # not in the code shown
        _second_look(code_quote=""),
        {"wrong": True, "reason": "It is 30."},  # no quote at all
    ):
        llm = ScriptedLLM([_verdict("incorrect")], reply)
        (judged,) = await StatementJudge(llm).judge([_item("The timeout is 60 seconds.")])  # type: ignore[arg-type]
        assert judged.verdict == "unverifiable", reply
    # Quoted as shown in the prompt, with its line number, or with other spacing: still found.
    for quote in ("5 |     timeout = 30", "`timeout=30`", "TIMEOUT = 30"):
        llm = ScriptedLLM([_verdict("incorrect")], _second_look(code_quote=quote))
        (judged,) = await StatementJudge(llm).judge([_item("The timeout is 60 seconds.")])  # type: ignore[arg-type]
        assert judged.verdict == "incorrect", quote


async def test_a_contradiction_whose_two_sides_agree_is_dropped() -> None:
    reply = _second_look(doc_says="timeout is 30 seconds", code_does="Timeout is 30 seconds.")
    llm = ScriptedLLM([_verdict("incorrect")], reply)
    (judged,) = await StatementJudge(llm).judge([_item()])  # type: ignore[arg-type]
    assert judged.verdict == "unverifiable"


async def test_the_sentence_a_statement_leans_on_is_shown() -> None:
    lead = "The `Settings.timeout` option limits a request."
    statement = Statement("README.md", 3, "It defaults to 60 seconds.", "Settings", lead=lead)
    llm = ScriptedLLM([_verdict("incorrect")], _second_look())
    await StatementJudge(llm).judge([Item(statement, [EXCERPT])])  # type: ignore[arg-type]
    assert all(lead in user for _, user in llm.prompts)
    # It is part of the question: the same sentence after another one is judged afresh.
    other = Item(Statement("README.md", 3, "It defaults to 60 seconds.", "Settings"), [EXCERPT])
    assert other.key != Item(statement, [EXCERPT]).key


async def test_unconfirmed_incorrect_becomes_unverifiable() -> None:
    llm = ScriptedLLM([_verdict("incorrect")], _second_look(wrong=False))
    (judged,) = await StatementJudge(llm).judge([_item()])  # type: ignore[arg-type]
    assert judged.verdict == "unverifiable"
    assert judged.reason == "Not confirmed on a second look."


async def test_incorrect_without_evidence_is_not_reported() -> None:
    llm = ScriptedLLM([_verdict("incorrect", evidence="")])
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    (judged,) = await judge.judge([_item()])
    assert judged.verdict == "unverifiable" and judge.calls == 1


async def test_unparseable_reply_is_unverifiable() -> None:
    llm = ScriptedLLM("I think it is fine.")
    (judged,) = await StatementJudge(llm).judge([_item()])  # type: ignore[arg-type]
    assert judged.verdict == "unverifiable"


async def test_verdicts_are_cached(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path, "drift")
    await StatementJudge(ScriptedLLM([_verdict("correct")]), cache).judge([_item()])  # type: ignore[arg-type]
    again = StatementJudge(ScriptedLLM(), cache)  # type: ignore[arg-type]
    (judged,) = await again.judge([_item()])
    assert judged.cached and judged.verdict == "correct" and again.calls == 0
    # A different statement is a different question.
    other = StatementJudge(ScriptedLLM([_verdict("correct")]), cache)  # type: ignore[arg-type]
    await other.judge([_item("The retries are 2.")])
    assert other.calls == 1


async def test_statements_sharing_evidence_are_batched() -> None:
    replies = [_verdict("correct", sid=f"S{n}") for n in range(1, 6)]
    llm = ScriptedLLM(replies, [_verdict("correct")])
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    results = await judge.judge([_item(f"Statement {n}.", n) for n in range(6)])
    assert judge.calls == 2
    assert [r.verdict for r in results] == ["correct"] * 6


def test_evidence_spans_are_clamped_to_what_was_shown() -> None:
    assert _evidence("[C1:1-100]", [EXCERPT]) == ("config.py", 4, 6)
    assert _evidence("see [config.py:5]", [EXCERPT]) == ("config.py", 5, 5)
    assert _evidence("[C2:5-6]", [EXCERPT]) is None
    assert _evidence("[C1:50-60]", [EXCERPT]) is None


def test_a_reply_cut_short_keeps_the_verdicts_it_has() -> None:
    from glowfin.drift.judge import _json_list

    whole = '[{"id": "S1", "verdict": "correct"}, {"id": "S2", "verdict": "unverifiable"}]'
    assert [d["id"] for d in _json_list(whole)] == ["S1", "S2"]
    cut = '```json\n[{"id": "S1", "verdict": "correct"}, {"id": "S2", "verdict": "incor'
    assert [d["id"] for d in _json_list(cut)] == ["S1"]
    broken = '[{"id": "S1", "verdict": "correct"}, {"id": "S2", "reason": "says "x""}]'
    assert [d["id"] for d in _json_list(broken)] == ["S1"]
    assert _json_list("no verdicts") == []


def test_a_reply_with_an_excerpt_but_no_verdict_returns_no_verdicts() -> None:
    from glowfin.drift.judge import _json_list

    assert _json_list("I can't tell: excerpt [C1] doesn't show it.") == []


def test_a_list_with_single_quotes_returns_no_verdicts() -> None:
    from glowfin.drift.judge import _json_list

    assert _json_list("[{'id': 'S1', 'verdict': 'correct'}]") == []


def test_a_reply_broken_by_what_its_reasons_quote_is_read_verdict_by_verdict() -> None:
    from glowfin.drift.judge import _json_list

    raw = (
        '[{"id": "S1", "verdict": "correct", "evidence": "[C1:4-5]", '
        '"reason": "`{type}` takes `path` or `line`."},\n'
        ' {"id": "S2", "verdict": "unverifiable", "evidence": "", '
        '"reason": "Prints \\033[0m to reset."}]'
    )
    assert [(d["id"], d["verdict"]) for d in _json_list(raw)] == [
        ("S1", "correct"),
        ("S2", "unverifiable"),
    ]
    assert _json_list(raw)[0]["evidence"] == "[C1:4-5]"


async def test_only_the_batch_without_verdicts_is_asked_once_more() -> None:
    replies = [_verdict("correct", sid=f"S{n}") for n in range(1, 6)]
    llm = ScriptedLLM("I can't tell: excerpt [C1] doesn't show it.", replies, [_verdict("correct")])
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    results = await judge.judge([_item(f"Statement {n}.", n) for n in range(6)])
    assert judge.calls == 3
    assert llm.prompts[0] == llm.prompts[1]
    assert "Statement 5." in llm.prompts[2][1]
    assert [r.verdict for r in results] == ["correct"] * 6


async def test_statements_a_reply_leaves_out_are_asked_once_more() -> None:
    llm = ScriptedLLM(
        [_verdict("correct", sid="S1")],  # S2 left out
        [_verdict("correct", sid="S1")],  # asked again, alone
    )
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    first, second = await judge.judge([_item(), _item("Retries are 2.", line=4)])
    assert (first.verdict, second.verdict, second.skipped) == ("correct", "correct", False)
    assert judge.calls == 2
    assert (
        "Retries are 2." in llm.prompts[1][1]
        and "timeout" not in llm.prompts[1][1].split("Code")[0]
    )


async def test_a_contradiction_resting_on_a_comment_or_another_case_is_dropped() -> None:
    commented = ContextExcerpt(
        "config.py",
        4,
        7,
        "Settings",
        "class",
        "python",
        (
            "class Settings:",
            "    # The timeout is 60 seconds",
            "    # unless retries are off.",
            "    timeout = 30",
        ),
    )
    item = Item(Statement("README.md", 3, "The timeout is 30 seconds.", "Settings"), [commented])
    # Comments are documentation too: one on one line, over two lines, or with its marker.
    for quote in (
        "The timeout is 60 seconds",
        "is 60 seconds unless retries",
        "# The timeout is 60",
    ):
        reply = _second_look(code_quote=quote, doc_says="timeout 30", code_does="timeout 60")
        llm = ScriptedLLM([_verdict("incorrect", "[C1:5-6]")], reply)
        (judged,) = await StatementJudge(llm).judge([item])  # type: ignore[arg-type]
        assert judged.verdict == "unverifiable" and "comment" in judged.reason, quote
    # Code that runs in another case (an option, a feature switched on) says nothing here.
    llm = ScriptedLLM([_verdict("incorrect")], _second_look(same_case=False))  # type: ignore[arg-type]
    (judged,) = await StatementJudge(llm).judge([_item("The timeout is 60 seconds.")])  # type: ignore[arg-type]
    assert judged.verdict == "unverifiable"


async def test_a_contradiction_only_tests_show_is_dropped() -> None:
    in_tests = ContextExcerpt(
        "tests/test_config.py",
        4,
        5,
        "test_timeout",
        "function",
        "python",
        ("def test_timeout():", "    assert Settings(timeout=60).timeout == 60"),
    )
    llm = ScriptedLLM([_verdict("incorrect")])
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    item = Item(Statement("README.md", 3, "The timeout is 30 seconds."), [in_tests])
    (judged,) = await judge.judge([item])
    assert judged.verdict == "unverifiable" and judge.calls == 1  # no second look needed


async def test_the_second_look_reads_the_whole_paragraph() -> None:
    paragraph = "By default the timeout is 60 seconds. With `fast` on, it is 30 seconds instead."
    statement = Statement(
        "README.md", 3, "By default the timeout is 60 seconds.", "Settings", paragraph=paragraph
    )
    llm = ScriptedLLM([_verdict("incorrect")], _second_look(wrong=False))
    await StatementJudge(llm).judge([Item(statement, [EXCERPT])])  # type: ignore[arg-type]
    assert f"Its paragraph: {paragraph}" in llm.prompts[1][1]
    assert "Its paragraph" not in llm.prompts[0][1]  # the first pass doesn't pay for it


async def test_a_contradiction_citing_only_a_comment_is_dropped() -> None:
    commented = ContextExcerpt(
        "cursor.go",
        10,
        13,
        "formValues",
        "method",
        "go",
        (
            "// formValues returns the parameters, except start and end,",
            "// which the caller sets.",
            "func (c *cursor) formValues() url.Values {",
            "\treturn url.Values{}",
        ),
    )
    # Citing a comment, the first pass may still be right: the second look must quote code.
    quote = "formValues returns the parameters, except start and end"
    llm = ScriptedLLM([_verdict("incorrect", "[C1:10-11]")], _second_look(code_quote=quote))
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    item = Item(Statement("api.md", 3, "A cursor holds start and end."), [commented])
    (judged,) = await judge.judge([item])
    assert judged.verdict == "unverifiable" and "comment" in judged.reason
    assert judge.calls == 2


async def test_a_contradiction_quoting_only_a_docstring_is_dropped() -> None:
    # An excerpt cut out of a long function can start inside its docstring.
    cut = ContextExcerpt(
        "helpers.py",
        66,
        71,
        "stream_with_context",
        "function",
        "python",
        (
            "    request context. This keeps :data:`.request` available, even though",
            "    at the point the generator runs the request context will have ended.",
            '    """',
            "    if isinstance(generator_or_function, Iterator):",
            "        return generator_or_function",
            "    return wrap(generator_or_function)",
        ),
    )
    quote = "This keeps :data:`.request` available"
    llm = ScriptedLLM([_verdict("incorrect", "[C1:66-67]")], _second_look(code_quote=quote))
    judge = StatementJudge(llm)  # type: ignore[arg-type]
    item = Item(Statement("streaming.rst", 67, "The request is not active."), [cut])
    (judged,) = await judge.judge([item])
    assert judged.verdict == "unverifiable" and "docstring" in judged.reason


def test_documentation_lines() -> None:
    from glowfin.drift.judge import documentation_lines

    def doc(*lines: str) -> list[bool]:
        return documentation_lines(lines)

    assert doc("def f():", '    """Docs.', "    More.", '    """', "    return 1") == [
        False,
        True,
        True,
        True,
        False,
    ]
    assert doc('    """One line."""', "    x = 1") == [True, False]
    # Starting inside a docstring, closed after prose.
    assert doc("    will have ended.", '    """', "    return 1") == [True, True, False]
    assert doc('    will have ended."""', "    return 1") == [True, False]
    # A string the code opens is code.
    assert doc('    text = """', "    body", '    """', "    return text")[0] is False
    # Block comments, also when started before the lines do.
    assert doc("/**", " * Docs.", " */", "int x;") == [True, True, True, False]
    assert doc("   more docs */", "int x;") == [True, False]
    assert doc("// note", "#define X 1", "# note") == [True, False, True]


async def test_a_second_look_with_broken_json_still_counts() -> None:
    code = ContextExcerpt(
        "server.py",
        1,
        2,
        "",
        "module",
        "python",
        ('"""Served from ``src/app/static/``."""', 'STATIC = root / "static"'),
    )
    item = Item(Statement("README.md", 3, "It serves dist/."), [code])
    # Unescaped quotes inside a value break the JSON; the fields are still read.
    broken = (
        '```json\n{"doc_says": "serves dist/", "code_quote": "STATIC = root / "static"", '
        '"code_does": "serves static/", "same_case": true, "wrong": true, "reason": "No."}\n```'
    )
    llm = ScriptedLLM([_verdict("incorrect", "[C1:2-2]")], broken)
    (judged,) = await StatementJudge(llm).judge([item])  # type: ignore[arg-type]
    assert judged.verdict == "incorrect"
    # A quote that drops the code's backticks or quote marks still matches.
    reply = _second_look(code_quote="root / static", doc_says="dist", code_does="static")
    llm = ScriptedLLM([_verdict("incorrect", "[C1:2-2]")], reply)
    (judged,) = await StatementJudge(llm).judge([item])  # type: ignore[arg-type]
    assert judged.verdict == "incorrect"


async def test_a_quote_under_a_misspelled_key_still_counts() -> None:
    reply = _second_look()
    reply["code_code"] = reply.pop("code_quote")
    llm = ScriptedLLM([_verdict("incorrect")], reply)
    (judged,) = await StatementJudge(llm).judge([_item("The timeout is 60 seconds.")])  # type: ignore[arg-type]
    assert judged.verdict == "incorrect"


def test_ocaml_comments_are_documentation() -> None:
    from glowfin.drift.judge import documentation_lines

    def flags(*lines: str) -> list[bool]:
        return documentation_lines(lines, "ocaml")

    assert flags("(** Returns 5. *)", "let f () = 6 (* not 5 *)") == [True, False]
    # Comments nest, and can start after code or before the excerpt does.
    assert flags("(* a", "(* b *)", "c *)", "let x = 1") == [True, True, True, False]
    assert flags("let x = 1 (* a", "b *)", "let y = 2") == [False, True, False]
    assert flags("ends here. *)", "let x = 1") == [True, False]
    # An operator, a pattern in a string and a line of multiplication are code.
    assert flags("let f = ( * )", 'let g = "(*.ml"', "  * 2") == [False, False, False]
    assert flags("let g = {|(*|}", "let h = {x|", "(* |}", "|x}", "let y = 2") == [False] * 5
    assert flags("(* old *) let x = 1", "(* a *) (* b *)") == [False, True]
    assert flags("(* a (* b *) c *) let x = 1") == [False]
    # `(*` is a pointer in C.
    assert documentation_lines(["(*f)(x);", "x = 1;"], "c") == [False, False]


def test_perl_pod_is_documentation() -> None:
    from glowfin.drift.judge import documentation_lines

    def flags(*lines: str) -> list[bool]:
        return documentation_lines(lines, "perl")

    assert flags("=head1 NAME", "", "Docs.", "=cut", "sub greet { }") == [
        True,
        True,
        True,
        True,
        False,
    ]
    # Starting inside POD, closed by `=cut` after prose.
    assert flags("pod prose", "=cut", "my $x = 1;") == [True, True, False]
    assert flags("=pod", "Text", "=cut", "=head1 FROM", "More", "=cut", "1;") == [
        True,
        True,
        True,
        True,
        True,
        True,
        False,
    ]
    assert flags("my $x = 1;", "# note") == [False, True]
    # In Perl only `#` starts a comment, with or without a space after it.
    assert flags("#my $old = 5;", "// 30", "my $y = $x // 30;") == [True, False, False]
    # An assignment never starts POD, and nothing after `__END__` is code.
    assert flags("$x =~ s/^=//;", "__END__", "=head1 not code") == [False, True, True]


def test_elixir_doc_attributes_are_documentation() -> None:
    from glowfin.drift.judge import documentation_lines

    def flags(*lines: str) -> list[bool]:
        return documentation_lines(lines, "elixir")

    assert flags(
        '@moduledoc """',
        "Greets people in the app.",
        '"""',
        "defmodule MyApp.Greeter do",
        "  def greet(name), do: name",
    ) == [True, True, True, False, False]
    assert flags('@doc "Formats a greeting."', "def greet(name), do: name") == [True, False]
    assert flags("@doc false", "def hidden(value), do: value") == [True, False]
    assert flags(
        "def render(assigns) do",
        '  ~H"""',
        "  <div>hi</div>",
        '  """',
        "end",
    ) == [False, False, False, False, False]
    assert flags("@spec greet(String.t()) :: String.t()", "def greet(name), do: name") == [
        False,
        False,
    ]
    assert flags("# A comment", "def run, do: :ok") == [True, False]
    # Excerpts can start inside a docstring or a code string.
    assert flags("More docs.", '"""', "def run, do: :ok") == [True, True, False]
    assert flags('text = """', "body", '"""', "def run, do: :ok") == [
        False,
        False,
        False,
        False,
    ]


def test_julia_docstrings_and_block_comments_are_documentation() -> None:
    from glowfin.drift.judge import documentation_lines

    def flags(*lines: str) -> list[bool]:
        return documentation_lines(lines, "julia")

    # The docstring stands above the definition, not below it as in Python.
    assert flags('"""Measure x."""', "function measure(x)", "    return x", "end") == [
        True,
        False,
        False,
        False,
    ]
    assert flags('"""', "Measures x.", '"""', "function measure(x)") == [True, True, True, False]
    # Starting inside a docstring, closed after prose on the same line.
    assert flags('doc prose"""', "x = 1") == [True, False]
    # `#= ... =#` block comments nest, and can start before the excerpt does.
    assert flags("#= block", "still comment =#", "x = 1") == [True, True, False]
    assert flags("#= outer", "#= inner =# still outer", "=#", "x = 1") == [
        True,
        True,
        True,
        False,
    ]
    assert flags("more comment =#", "x = 1") == [True, False]
    assert flags("# note", "x = 1") == [True, False]
    assert flags("#note", "x = 1") == [True, False]
    # A string the code opens is code, not a docstring.
    assert flags('text = """', "body", '"""')[0] is False
    # Starting inside a docstring whose closing quotes stand alone: the prose above
    # is documentation, and the definition below it is code again.
    assert flags("Measures x.", '"""', "function measure(x)") == [True, True, False]
    assert flags("Measures x.", "More prose.", '"""', "function measure(x)", "    return x") == [
        True,
        True,
        True,
        False,
        False,
    ]
    # The closing quotes also stand above a short definition, `mutable struct` and
    # `Base.@kwdef struct`: lines right above and below are not blank, the one
    # above is not `end`, and the one below is not indented.
    assert flags("Measures x.", '"""', "f(x) = 2x") == [True, True, False]
    assert flags("A point.", '"""', "mutable struct Point", "    x::Int", "end") == [
        True,
        True,
        False,
        False,
        False,
    ]
    assert flags("Params.", '"""', "Base.@kwdef struct Params", "    a::Int = 1", "end") == [
        True,
        True,
        False,
        False,
        False,
    ]
    # After `end`, the same lone quotes open the next docstring instead.
    assert flags("function f(x)", "    x + 1", "end", '"""', "Docs for the next one") == [
        False,
        False,
        False,
        True,
        True,
    ]
    # A string the code opens stays code until it closes; what follows stays code.
    assert flags('q = """', "body", '"""', "x = 1") == [False, False, False, False]
    assert flags('"""Docs."""', 'q = """', "body", '"""', "function f(x)") == [
        True,
        False,
        False,
        False,
        False,
    ]
