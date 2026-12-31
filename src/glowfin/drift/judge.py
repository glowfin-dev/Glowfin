"""LLM drift check: is the documentation *wrong* about the code?

What the zero-token checks can't settle (behaviour, limits, values written in prose) goes to an
LLM, set up for precision rather than coverage, since a drift report people learn to ignore is
worthless:

* the question is "is this statement **incorrect**?" with the verdict first. Asking whether docs
  and code are *consistent* makes models flag nearly everything; asking whether the doc is wrong,
  and allowing "unverifiable", doesn't;
* several statements are judged in one call against the code most related to them (excerpts
  labelled ``C1``, ``C2``; statements ``S1``, ``S2``), which cuts calls several-fold;
* every "incorrect" verdict must cite the lines that show it, and is then confirmed by a second,
  narrower call that has to say what the statement claims, quote the code that settles it and say
  what that code does. The quote must be in the code shown (an invented line drops the finding),
  and a confirmation whose two sides say the same thing is dropped too, as is one resting only on
  what the code shown doesn't do (a router mounted without a prefix may set its own): an excerpt
  can show that code does something else, rarely that nothing does what the docs say;
* a statement that leans on the sentence before it ("It is set to 1000 by default.") is shown
  with that sentence, and the second look sees its whole paragraph, since a later sentence may
  limit it ("With this feature enabled, ... instead");
* a contradiction that only test code shows is dropped (a test checks its own example, not the
  one in the docs), and so is one the second look can only quote documentation for: comments
  and docstrings are documentation too, and can be just as out of date;
* a reply that can't be read as JSON (a reason quoting ``\\0`` or ``{type}``) is read verdict by
  verdict, and statements a reply leaves out are asked once more;
* verdicts are cached by statement, context, evidence text and model, so an unchanged
  re-run makes no calls and a run after edits only re-checks what the edits touched.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from itertools import accumulate
from typing import TYPE_CHECKING, Any

from glowfin.generation.citation_paths import CITATION_PATH, decode_path, mark_known_paths
from glowfin.generation.citations import label
from glowfin.generation.prompt import format_excerpt
from glowfin.retrieval.router import is_test_path
from glowfin.utils.cache import DiskCache
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from glowfin.drift.statements import Statement
    from glowfin.generation.llm.base import BaseLLMClient
    from glowfin.generation.prompt import ContextExcerpt

logger = get_logger("drift.judge")

JUDGE_VERSION = 7
BATCH_STATEMENTS = 5
BATCH_EXCERPTS = 8

_JUDGE_SYSTEM = """\
You check whether a project's documentation is wrong about its code.

For each numbered documentation statement, look at the code excerpts and decide:
- "incorrect": the code clearly shows something different from what the statement says: a \
different value, default, limit, name, flag, file or behaviour. Cite the lines that show it.
- "correct": the code clearly shows what the statement says.
- "unverifiable": the excerpts don't settle it, the statement is about something the excerpts \
don't cover (installation, other tools, plans), or you are unsure.
Judge only from the excerpts. Code that is about something else makes a statement \
"unverifiable", never "incorrect".

Reply with a JSON array only, one object per statement, verdict first:
[{"id": "S1", "verdict": "incorrect" | "correct" | "unverifiable", "evidence": "[C2:41-44]", \
"reason": "one short sentence"}]"""

_CONFIRM_SYSTEM = """\
A documentation statement was flagged as wrong about the code. Check it carefully and \
independently, in this order:
1. "doc_says": what the statement claims and when it holds (by default, with an option or \
feature on, for some input), in a few words. Read it within its paragraph, if one is given: \
the sentences around it may say what it refers to or when it holds.
2. "code_quote": the exact code that settles it, copied character for character (one line or a \
short part of one), or "" if the code doesn't settle it. Quote code that runs, not a comment: \
comments are documentation too and can be just as out of date.
3. "code_does": what that code does and when it runs, in a few words.
4. "same_case": true if that code runs in the case the statement is about, false if only in \
another. Code that runs only when an option or feature is on says nothing about the default, \
and the other way round.
5. "only_absent": true if the code shown merely doesn't show what the statement says, so it \
could still be done by code not shown (another file, where the object is defined, a default, a \
caller), or uses a variable, constant or setting whose value isn't shown; false if the code \
shown does something that rules the statement out.
6. "wrong": true only if "same_case" is true, "only_absent" is false and "doc_says" and \
"code_does" differ so that a reader following the documentation would do or expect something \
the code doesn't. If they agree, the code doesn't settle it, or the difference is only loose \
wording (say "about a minute" for a 60-second timeout), false.
Reply with JSON only: {"doc_says": "...", "code_quote": "...", "code_does": "...", \
"same_case": true | false, "only_absent": true | false, "wrong": true | false, \
"reason": "one short sentence"}"""

# The last look asks the opposite question, so a model's lean towards agreeing with "this is
# wrong" can't carry a finding through.
_DEFEND_SYSTEM = """You check a project's documentation against its code. Is the documentation statement right \
about this code? Read it within its paragraph, if one is given. Consider every way it could be \
right: the default case, code that calls the code shown and handles the situation, values set \
elsewhere, wording that is loose but not misleading.
- "right": the code shown agrees with it, or could agree with it.
- "wrong": code shown does something that rules it out, so a reader following the \
documentation would do or expect something the code doesn't.
- "unsure": the code shown doesn't settle it.
Reply with JSON only: {"verdict": "right" | "wrong" | "unsure", "code_quote": "the exact code \
that settles it, copied character for character, or \"\"", "reason": "one short sentence"}"""


@dataclass
class Judged:
    """The LLM's verdict on one statement."""

    statement: Statement
    verdict: str  # "incorrect" | "correct" | "unverifiable"
    reason: str = ""
    file: str | None = None
    start: int | None = None
    end: int | None = None
    cached: bool = False
    skipped: bool = False  # no verdict was obtained (LLM unavailable, unreadable reply)


@dataclass
class Item:
    statement: Statement
    excerpts: list[ContextExcerpt]

    @property
    def key(self) -> str:
        evidence = "\n".join(sorted(f"{e.file_path}\n{e.text}" for e in self.excerpts))
        s = self.statement
        parent = f"\n{s.parent}" if s.parent else ""
        around = f"\n{s.lead}\n{s.paragraph}" if s.lead or s.paragraph else ""
        return DiskCache.make_key(
            f"{JUDGE_VERSION}\n{s.doc_file}\n{s.context}{parent}{around}\n{s.text}\n{evidence}"
        )


def _where(s: Statement) -> str:
    """Where a statement stands: its headings, the list item above a nested item, and the
    sentence it follows when it leans on it."""
    where = f", under {s.context!r}" if s.context else ""
    where += f", in the list item {s.parent!r}" if s.parent else ""
    return where + (f", following {s.lead!r}" if s.lead else "")


class StatementJudge:
    """Judges documentation statements against code excerpts, in batches, with a cache."""

    def __init__(
        self,
        llm: BaseLLMClient,
        cache: DiskCache | None = None,
        around: Callable[[str, int, int], Awaitable[list[ContextExcerpt]]] | None = None,
    ) -> None:
        self.llm = llm
        self.cache = cache
        # More code for a cited span (file, start, end): where the cited code is called from.
        self.around = around
        self.calls = 0
        self.error: Exception | None = None  # why the LLM stopped answering, if it did

    async def judge(self, items: list[Item]) -> list[Judged]:
        results: dict[int, Judged] = {}
        pending: list[tuple[int, Item]] = []
        for index, item in enumerate(items):
            hit = self._cached(item)
            if hit is not None:
                results[index] = hit
            else:
                pending.append((index, item))
        for batch in _batches(pending):
            try:
                answered = await self._judge_batch(batch)
                results.update(answered)
                # Statements the reply left out (cut short, unreadable) are asked once more.
                again = [pair for pair, (_, j) in zip(batch, answered, strict=True) if j.skipped]
                if again:
                    results.update(
                        (i, j) for i, j in await self._judge_batch(again) if not j.skipped
                    )
            except Exception as exc:  # rate limit, outage, bad key: keep what was decided
                logger.warning("The LLM stopped answering drift checks: %s", exc)
                self.error = exc
                break
        for index, item in pending:
            judged = results.get(index) or Judged(
                item.statement,
                "unverifiable",
                "Not checked: the LLM was unavailable.",
                skipped=True,
            )
            results[index] = judged
            if not judged.skipped:
                self._store(item, judged)  # only real verdicts, so a later run retries the rest
        return [results[i] for i in range(len(items))]

    def known(self, item: Item) -> bool:
        """Whether ``item`` has a cached verdict (judging it costs no call)."""
        return self.cache is not None and self.cache.has(self._cache_key(item))

    # --- cache --------------------------------------------------------------------------------

    def _cache_key(self, item: Item) -> str:
        return DiskCache.make_key(f"{self.llm.model}\n{item.key}")

    def _cached(self, item: Item) -> Judged | None:
        if self.cache is None:
            return None
        raw = self.cache.get(self._cache_key(item))
        if not isinstance(raw, dict):
            return None
        return Judged(item.statement, cached=True, **raw)

    def _store(self, item: Item, judged: Judged) -> None:
        if self.cache is None:
            return
        self.cache.set(
            self._cache_key(item),
            {
                "verdict": judged.verdict,
                "reason": judged.reason,
                "file": judged.file,
                "start": judged.start,
                "end": judged.end,
            },
        )

    # --- calls ---------------------------------------------------------------------------------

    async def _judge_batch(self, batch: list[tuple[int, Item]]) -> list[tuple[int, Judged]]:
        excerpts: list[ContextExcerpt] = []
        for _, item in batch:
            for excerpt in item.excerpts:
                if excerpt not in excerpts:
                    excerpts.append(excerpt)
        statements = "\n".join(
            f"S{n}. ({item.statement.doc_file}:{item.statement.line}{_where(item.statement)}) "
            f"{item.statement.text}"
            for n, (_, item) in enumerate(batch, start=1)
        )
        code = "\n\n".join(format_excerpt(e, label(i)) for i, e in enumerate(excerpts))
        user = f"Documentation statements:\n{statements}\n\nCode excerpts:\n\n{code}"
        self.calls += 1
        raw = await self.llm.complete([{"role": "user", "content": user}], _JUDGE_SYSTEM)
        verdicts = {str(v.get("id", "")).upper(): v for v in _json_list(raw)}
        out: list[tuple[int, Judged]] = []
        for n, (index, item) in enumerate(batch, start=1):
            data = verdicts.get(f"S{n}")
            if data is None or data.get("verdict") not in {"incorrect", "correct", "unverifiable"}:
                out.append(
                    (index, Judged(item.statement, "unverifiable", "No verdict.", skipped=True))
                )
                continue
            judged = Judged(item.statement, str(data["verdict"]), str(data.get("reason", "")))
            span = _evidence(str(data.get("evidence", "")), excerpts)
            if span is not None:
                judged.file, judged.start, judged.end = span
            if judged.verdict == "incorrect":
                if span is None:
                    judged.verdict, judged.reason = "unverifiable", "No evidence lines were cited."
                elif is_test_path(span[0]):
                    judged.verdict = "unverifiable"
                    judged.reason = "Only test code was cited: a test checks its own example."
                else:
                    judged = await self._confirm(judged, excerpts)
            out.append((index, judged))
        return out

    async def _confirm(self, judged: Judged, excerpts: list[ContextExcerpt]) -> Judged:
        """Second, narrow look at a statement the first pass called incorrect, then a last
        look asking the opposite question. Both see the cited file's excerpts and the code
        that calls the cited lines, which may handle what the statement describes; the last
        look sees all the code found too."""
        shown = [e for e in excerpts if e.file_path == judged.file][:3] or excerpts[:1]
        if self.around is not None and judged.file and judged.start and judged.end:
            callers = await self.around(judged.file, judged.start, judged.end)
            shown += [e for e in callers if e not in shown][:3]
        s = judged.statement
        paragraph = f"Its paragraph: {_window(s.paragraph, s.text)}\n\n" if s.paragraph else ""
        user = (
            f"Statement (from {s.doc_file}:{s.line}{_where(s)}): {s.text}\n\n{paragraph}"
            "Code:\n\n" + "\n\n".join(format_excerpt(e) for e in shown)
        )
        self.calls += 1
        raw = await self.llm.complete([{"role": "user", "content": user}], _CONFIRM_SYSTEM)
        data = _fields(raw)
        reason = _unconfirmed(data, shown)
        if reason is None:
            # The opposite question, with all the code found: what makes the statement right
            # may be in a file the contradiction didn't cite (a default filled in elsewhere).
            # Asked with the code in both orders, and both must find it wrong: a small model's
            # answer can turn on which code it reads first.
            every = shown + [e for e in excerpts if e not in shown]
            for order in (every[::-1], every):
                asked = (
                    f"Statement (from {s.doc_file}:{s.line}{_where(s)}): {s.text}\n\n{paragraph}"
                    "Code:\n\n" + "\n\n".join(format_excerpt(e) for e in order)
                )
                self.calls += 1
                raw = await self.llm.complete([{"role": "user", "content": asked}], _DEFEND_SYSTEM)
                reason = _undefended(_fields(raw), every)
                if reason is not None:
                    break
        if reason is None:
            return judged
        judged.verdict = "unverifiable"
        judged.reason = reason
        return judged


def _unconfirmed(data: dict[str, Any], shown: list[ContextExcerpt]) -> str | None:
    """Why the second look's reply doesn't confirm the contradiction (None if it does)."""
    quote = _quote_of(data)
    if data.get("wrong") is not True or data.get("same_case") is False:
        return "Not confirmed on a second look."
    if data.get("only_absent") is True:
        return "Not confirmed: the code shown only doesn't show it; other code may do it."
    if (found := _quoted_lines(quote, shown)) is None:
        return "Not confirmed: the second look did not quote the code shown."
    if _only_documentation(found, shown):
        return "Not confirmed: the second look quoted a comment or docstring, not code."
    if _same(str(data.get("doc_says") or ""), str(data.get("code_does") or "")):
        return "Not confirmed: the second look found the code saying the same thing."
    return None


def _undefended(data: dict[str, Any], shown: list[ContextExcerpt]) -> str | None:
    """Why the last look's reply doesn't keep the contradiction (None if it does)."""
    if data.get("verdict") != "wrong":
        return (
            "Not confirmed: asked whether the documentation is right, the last look said it may be."
        )
    if (found := _quoted_lines(_quote_of(data), shown)) is None or _only_documentation(
        found, shown
    ):
        return "Not confirmed: the last look did not quote code that rules it out."
    return None


def _batches(pending: list[tuple[int, Item]]) -> list[list[tuple[int, Item]]]:
    """Group statements that share evidence, up to the batch limits."""
    batches: list[list[tuple[int, Item]]] = []
    for index, item in pending:
        keys = {(e.file_path, e.start_line) for e in item.excerpts}
        placed = False
        for batch in batches:
            shown = {(e.file_path, e.start_line) for _, i in batch for e in i.excerpts}
            if (
                len(batch) < BATCH_STATEMENTS
                and keys & shown
                and len(shown | keys) <= BATCH_EXCERPTS
            ):
                batch.append((index, item))
                placed = True
                break
        if not placed:
            batches.append([(index, item)])
    # Pack single leftovers together so a call is never spent on one easy statement alone.
    packed: list[list[tuple[int, Item]]] = []
    for batch in batches:
        last = packed[-1] if packed else None
        shown = (
            {(e.file_path, e.start_line) for _, i in last for e in i.excerpts} if last else set()
        )
        keys = {(e.file_path, e.start_line) for _, i in batch for e in i.excerpts}
        if (
            last is not None
            and len(last) + len(batch) <= BATCH_STATEMENTS
            and len(shown | keys) <= BATCH_EXCERPTS
        ):
            last.extend(batch)
        else:
            packed.append(batch)
    return packed


def _evidence(text: str, excerpts: list[ContextExcerpt]) -> tuple[str, int, int] | None:
    """The cited ``[C2:41-44]`` (or ``[path:41-44]``) span, clamped to what was shown."""
    text = mark_known_paths(text, (e.file_path for e in excerpts))
    for match in re.finditer(rf"\[\s*({CITATION_PATH})\s*:\s*(\d+)(?:\s*-\s*(\d+))?\s*\]", text):
        ref, start = match.group(1), int(match.group(2))
        end = int(match.group(3) or start)
        if ref.startswith("C") and ref[1:].isdigit():
            index = int(ref[1:]) - 1
            candidates = [excerpts[index]] if 0 <= index < len(excerpts) else []
        else:
            path = decode_path(ref)
            candidates = [e for e in excerpts if e.file_path == path]
        for excerpt in candidates:
            lo, hi = max(start, excerpt.start_line), min(end, excerpt.end_line)
            if lo <= hi:
                return excerpt.file_path, lo, hi
    return None


_LINE_NUMBER_RE = re.compile(r"^\s*\d+\s*\|", re.MULTILINE)  # "41 | " as excerpts are shown
_SQUASH_RE = re.compile(r"[\s`'\"]+")
# Comment lines: `//`, `/*`, ` * `, `# ` (not `#define` or `#[derive]`), `-- `, `<!--`, `;;`.
COMMENT_LINE_RE = re.compile(r"^\s*(?://|/\*|\*(?:\s|/|$)|#(?:\s|!|#|$)|--\s|<!--|;;)")
_COMMENT_MARK_RE = re.compile(
    r"^\s*(?://+|/\*+|\*+(?=\s|/|$)|#+(?=\s|!|$)|--(?=\s)|<!--|;;|\(\*+(?=\s|$))"
)
_WORDS_RE = re.compile(r"[a-z0-9.]+")


_PARAGRAPH_CHARS = 1200


def _window(paragraph: str, sentence: str) -> str:
    """The paragraph, or the part of a long one around ``sentence``."""
    if len(paragraph) <= _PARAGRAPH_CHARS:
        return paragraph
    at = max(paragraph.find(sentence), 0)
    start = max(0, at - _PARAGRAPH_CHARS // 3)
    end = start + _PARAGRAPH_CHARS
    return f"{'...' if start else ''}{paragraph[start:end]}{'...' if end < len(paragraph) else ''}"


def _squash(text: str) -> str:
    """Text without spacing, case, backticks or quote marks, which a quote may get wrong."""
    return _SQUASH_RE.sub("", text).lower()


def _quoted_lines(quote: str, excerpts: list[ContextExcerpt]) -> list[int] | None:
    """Where in the excerpts' lines (counted across them, in order) ``quote`` comes from, or
    None if it isn't in them. The quote may keep the line numbers the excerpts were shown with,
    differ in spacing or case, and use ``...`` for left-out text."""
    quote = _LINE_NUMBER_RE.sub("", quote)
    # Comment markers at line starts don't count, so a quote over two comment lines matches
    # with or without them.
    quote = "\n".join(_COMMENT_MARK_RE.sub("", line) for line in quote.splitlines())
    parts = [_squash(p) for p in re.split(r"\.\.\.|\u2026", quote)]
    parts = [p for p in parts if p]
    if sum(len(p) for p in parts) < 3:
        return None
    lines = [line for e in excerpts for line in e.lines]
    code = ""
    owner: list[int] = []  # the line each character of `code` comes from
    for number, line in enumerate(lines):
        squashed = _squash(_COMMENT_MARK_RE.sub("", line))
        code += squashed
        owner += [number] * len(squashed)
    found: set[int] = set()
    for part in parts:
        at = code.find(part)
        if at < 0:
            return None
        found.update(owner[at : at + len(part)])
    return sorted(found)


_CONFIRM_KEYS = frozenset(
    {"doc_says", "code_does", "same_case", "only_absent", "wrong", "reason", "verdict"}
)


def _quote_of(data: dict[str, Any]) -> str:
    """The second look's quote of the code: ``code_quote``, or a text field the model named
    differently (``code_code``, ``quote``)."""
    quote = data.get("code_quote")
    if not quote:
        others = (v for k, v in data.items() if k not in _CONFIRM_KEYS and isinstance(v, str))
        quote = next((v for v in others if v.strip()), "")
    return str(quote or "")


def _only_documentation(found: list[int], excerpts: list[ContextExcerpt]) -> bool:
    """Whether the non-blank lines at ``found`` (counted across ``excerpts``) are all
    documentation: comments or docstrings."""
    lines = [line for e in excerpts for line in e.lines]
    prose = [flag for e in excerpts for flag in documentation_lines(e.lines, e.language)]
    written = [n for n in found if lines[n].strip()]
    return bool(written) and all(prose[n] for n in written)


# OCaml's "..." on one line, and {|...|} or {id|...|id} over any number.
_STRING_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|\{([a-z_]*)\|[\s\S]*?\|\1\}')
_CLOSED_COMMENT_RE = re.compile(r"\(\*(?:(?!\(\*|\*\)).)*\*\)")
_TRIPLE_QUOTES = ('"""', "'''")
# Code that opens a string literal: `x = """`, `f("""`, `return """`.
_OPENS_STRING_RE = re.compile(r"(?:[=(\[{,:+]|\breturn|\byield)\s*[rbuRBUfF]{0,2}$")


def documentation_lines(lines: Sequence[str], language: str = "") -> list[bool]:
    """Which of ``lines`` are documentation, not code: comment lines, block comments and Python
    docstrings, also when the lines start inside one (an excerpt cut out of a long function)."""
    if language == "ocaml":
        return _ocaml_documentation_lines(lines)
    if language == "perl":
        return _perl_documentation_lines(lines)
    if language == "julia":
        return _julia_documentation_lines(lines)
    if language == "elixir":
        return _elixir_documentation_lines(lines)
    flags: list[bool] = []
    closing = _starts_inside(lines)  # the delimiter that ends the comment or docstring we're in
    for line in lines:
        stripped = line.strip()
        if closing is not None:
            flags.append(True)
            if closing in stripped:
                closing = None
            continue
        opener = next((q for q in _TRIPLE_QUOTES if stripped.lstrip("rbuRBU").startswith(q)), None)
        if opener is not None:
            flags.append(True)
            if stripped.count(opener) < 2:
                closing = opener
            continue
        if stripped.startswith("/*"):
            flags.append(True)
            if "*/" not in stripped:
                closing = "*/"
            continue
        flags.append(bool(COMMENT_LINE_RE.match(line)))
    return flags


# A POD directive starts at the beginning of a line: `=head1`, `=pod`, `=cut`, …
_POD_START_RE = re.compile(r"^=[A-Za-z]")


def _perl_documentation_lines(lines: Sequence[str]) -> list[bool]:
    """Which of ``lines`` are POD (``=head1`` … ``=cut``) or comments, not code."""
    flags: list[bool] = []
    in_pod = _starts_in_pod(lines)
    ended = False  # after `__END__`/`__DATA__` nothing is code any more
    for line in lines:
        if ended:
            flags.append(True)
            continue
        if in_pod:
            flags.append(True)
            if line.startswith("=cut"):
                in_pod = False
            continue
        if _POD_START_RE.match(line):
            flags.append(True)
            in_pod = not line.startswith("=cut")
            continue
        if line.strip() in {"__END__", "__DATA__"}:
            flags.append(True)
            ended = True
            continue
        # In Perl only `#` starts a comment: `#my $x` is one, `// 30` is code.
        flags.append(line.lstrip().startswith("#"))
    return flags


def _starts_in_pod(lines: Sequence[str]) -> bool:
    """Whether ``lines`` start inside POD: a ``=cut`` appears before any POD opener."""
    for line in lines:
        if line.startswith("=cut"):
            return True
        if _POD_START_RE.match(line) or line.strip() in {"__END__", "__DATA__"}:
            return False
    return False


def _julia_documentation_lines(lines: Sequence[str]) -> list[bool]:
    """Which of ``lines`` are documentation, not code: ``#`` comments, ``#= ... =#`` block
    comments (which nest), and docstrings, which in Julia stand above their definition."""
    flags: list[bool] = []
    in_docstring = _julia_starts_in_docstring(lines)
    in_code_string = False  # a `"""` string the code opened (`q = """`), not a docstring
    changes = [line.count("#=") - line.count("=#") for line in lines]
    depth = max(0, -min(accumulate(changes, initial=0)))
    for line in lines:
        stripped = line.strip()
        if in_code_string:
            flags.append(False)
            if '"""' in line:
                in_code_string = False
            continue
        if in_docstring:
            flags.append(True)
            if '"""' in line:
                in_docstring = False
            continue
        if depth > 0:
            flags.append(True)
            depth += line.count("#=") - line.count("=#")
            continue
        if stripped.startswith("#="):
            flags.append(True)
            depth = line.count("#=") - line.count("=#")
            continue
        if stripped.startswith('"""'):
            flags.append(True)
            in_docstring = stripped.count('"""') < 2
            continue
        is_comment = stripped.startswith("#")
        flags.append(is_comment)
        if not is_comment and line.count('"""') % 2 == 1:
            in_code_string = True
    return flags


def _julia_starts_in_docstring(lines: Sequence[str]) -> bool:
    """Whether ``lines`` start inside a docstring: its closing ``\"\"\"`` comes first."""
    for i, line in enumerate(lines):
        if '"""' not in line:
            continue
        stripped = line.strip()
        if line.count('"""') != 1:
            return False
        if stripped.startswith('"""'):
            # A lone `"""` closes a docstring the excerpt started inside when the
            # lines right above and below it are not blank, the one above is not
            # `end`, and the one below is not indented (it documents that line).
            above = lines[i - 1] if i > 0 else ""
            below = lines[i + 1] if i + 1 < len(lines) else ""
            return (
                bool(above.strip())
                and bool(below.strip())
                and above.strip() != "end"
                and not below[:1].isspace()
            )
        return not _OPENS_STRING_RE.search(stripped.split('"""', 1)[0])
    return False


_ELIXIR_DOC_ATTR_RE = re.compile(r"^\s*@(?:moduledoc|doc|typedoc|shortdoc)\b")


def _elixir_documentation_lines(lines: Sequence[str]) -> list[bool]:
    """Which of ``lines`` are documentation, not code: ``#`` comments and
    ``@doc``/``@moduledoc`` strings, also when the excerpt starts inside one."""
    flags: list[bool] = []
    closing = _elixir_starts_in_docstring(lines)
    in_code_string: str | None = None
    for line in lines:
        stripped = line.strip()
        if closing is not None:
            flags.append(True)
            if closing in line:
                closing = None
            continue
        if in_code_string is not None:
            flags.append(False)
            if in_code_string in line:
                in_code_string = None
            continue
        if _ELIXIR_DOC_ATTR_RE.match(line):
            flags.append(True)
            opener = next((q for q in _TRIPLE_QUOTES if q in line), None)
            if opener is not None and line.count(opener) == 1:
                closing = opener
            continue
        if stripped.startswith("#"):
            flags.append(True)
            continue
        flags.append(False)
        opener = next((q for q in _TRIPLE_QUOTES if line.count(q) % 2 == 1), None)
        if opener is not None:
            in_code_string = opener
    return flags


def _elixir_starts_in_docstring(lines: Sequence[str]) -> str | None:
    for i, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        if _ELIXIR_DOC_ATTR_RE.match(line):
            return None
        for quote in _TRIPLE_QUOTES:
            if quote not in line:
                continue
            if line.count(quote) != 1:
                return None
            before = line.split(quote, 1)[0]
            if _OPENS_STRING_RE.search(before.rstrip()):
                return None
            if not before.strip():
                above = lines[i - 1] if i > 0 else ""
                return quote if above.strip() else None
            return quote
    return None


def _ocaml_documentation_lines(lines: Sequence[str]) -> list[bool]:
    """Which of ``lines`` are ``(* ... *)`` comments, which can hold other comments."""
    text = _STRING_RE.sub(lambda m: "\n" * m[0].count("\n"), "\n".join(lines))
    code = text.split("\n") if lines else []
    changes = [line.count("(*") - line.count("*)") for line in code]
    # A comment closed more often than opened was already open where the excerpt starts.
    depth = max(0, -min(accumulate(changes), default=0))
    flags = []
    for line, change in zip(code, changes, strict=True):
        rest = line.strip()  # `(* old *) let x = 1` is code
        while _CLOSED_COMMENT_RE.search(rest):  # the innermost comments first
            rest = _CLOSED_COMMENT_RE.sub("", rest).strip()
        opens = line.lstrip().startswith("(*") and (not rest or rest.startswith("(*"))
        flags.append(depth > 0 or opens)
        depth += change
    return flags


def _starts_inside(lines: Sequence[str]) -> str | None:
    """The delimiter closing the docstring or block comment ``lines`` start inside of, if they
    do: prose followed by a closing triple quote or ``*/`` before anything opens one."""
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.endswith("*/") and "/*" not in stripped:
            return "*/"
        if "/*" in stripped:
            return None
        for quote in _TRIPLE_QUOTES:
            at = stripped.find(quote)
            if at < 0:
                continue
            if stripped.count(quote) != 1:
                return None  # a string opened and closed on one line: code so far
            before = stripped[:at]
            if before.strip("rbuRBUfF"):
                # `x = """` opens a string; `... have ended."""` closes a docstring.
                return None if _OPENS_STRING_RE.search(before) else quote
            # Quotes first on the line: a docstring opening after `def f():`, or one closing.
            previous = next((x.strip() for x in reversed(lines[:i]) if x.strip()), "")
            opens = not previous or previous.endswith((":", "(", "=", ",", "[", "{"))
            return None if opens else quote
    return None


def _same(doc_says: str, code_does: str) -> bool:
    """The second look's own two sides say the same thing, so its "wrong" contradicts itself."""

    def words(text: str) -> list[str]:
        return [w for w in (w.strip(".") for w in _WORDS_RE.findall(text.lower())) if w]

    doc = words(doc_says)
    return bool(doc) and doc == words(code_does)


_VERDICT_START_RE = re.compile(r'\{\s*"id"\s*:\s*"(S\d+)"', re.I)
_VERDICT_FIELDS = {
    "verdict": re.compile(r'"verdict"\s*:\s*"(\w+)"'),
    "evidence": re.compile(r'"evidence"\s*:\s*"([^"]*)"'),
    "reason": re.compile(r'"reason"\s*:\s*"(.*?)"\s*[,}]', re.DOTALL),
}


def _json_list(raw: str) -> list[dict[str, Any]]:
    start = raw.find("[")
    if start < 0:
        return []
    match = re.search(r"\[.*\]", raw[start:], re.DOTALL)
    try:
        data = json.loads(match.group(0), strict=False) if match else None
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, list):
        # A reply cut short, or broken by what a reason quotes (a `\0`, a `{type}`, unescaped
        # quotes): read each verdict's fields where they stand.
        data = []
        starts = list(_VERDICT_START_RE.finditer(raw))
        if not starts:
            return []
        for here, after in zip(starts, [*starts[1:], None], strict=True):
            part = raw[here.start() : after.start() if after else len(raw)]
            fields = {"id": here.group(1)}
            for key, pattern in _VERDICT_FIELDS.items():
                if found := pattern.search(part):
                    fields[key] = found.group(1)
            if "verdict" in fields:  # not one cut short before its verdict
                data.append(fields)
        logger.warning("Could not parse every drift verdict as JSON; read %d by field", len(data))
    return [d for d in data if isinstance(d, dict)]


_FIELD_RE = re.compile(r'"(\w+)"\s*:\s*(.*?)\s*(?=,\s*"\w+"\s*:|$)', re.DOTALL)


def _fields(raw: str) -> dict[str, Any]:
    """A reply's JSON object, also when a value broke it with unescaped quotes
    (``"code_quote": "STATIC_DIR = root / "static""``)."""
    data = _json_object(raw)
    if data is not None or "{" not in raw:
        return data or {}
    body = raw[raw.find("{") + 1 : raw.rfind("}")].strip()
    fields: dict[str, Any] = {}
    for match in _FIELD_RE.finditer(body):
        key, value = match.group(1), match.group(2).strip()
        if value in ("true", "false"):
            fields[key] = value == "true"
        elif len(value) >= 2 and value[0] == value[-1] == '"':
            fields[key] = value[1:-1].replace('\\"', '"')
    return fields


def _json_object(raw: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
