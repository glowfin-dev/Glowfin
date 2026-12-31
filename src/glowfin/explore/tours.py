"""Code tours: an ordered reading path through the code behind a feature, with checked notes.

A tour starts with the same search a question does, keeps the code it found (not docs, config
or tests) with one stop per definition, and orders the stops the way you would read them:
callers before the code they call, following each thread before starting the next, search rank
breaking ties. One LLM call then writes a short note for every stop. Each note sentence must
cite lines it is based on and is checked like an answer sentence (the citation, then the NLI
checker); what can't be verified is left out. Without an LLM (none set up, the daily budget
spent, or ``use_llm=False``) the tour is still the ordered reading path, at no token cost.

Tours export to VS Code's CodeTour format (``.tour`` files) and to Markdown.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from glowfin.api.engine import (
    budget_problem,
    friendly_llm_error,
    index_problem,
    prepare_excerpts,
    record_usage,
    retrieve_context,
    sentence_label,
    sse,
    warm_up,
)
from glowfin.explore.diagrams import NON_CODE_KINDS, CallIndex
from glowfin.generation.answering import SentenceStream
from glowfin.generation.citation_paths import citation_label, decode_path
from glowfin.generation.citations import BARE_LINES_RE, label
from glowfin.generation.prompt import ContextExcerpt, format_excerpt
from glowfin.generation.validator import (
    CITATION_RE,
    CitationValidator,
    is_gap,
    parse_citations,
    strip_citations,
)
from glowfin.retrieval.router import in_test_module, is_test_path
from glowfin.storage.paths import embedding_cache_dir
from glowfin.storage.symbols import DefRow
from glowfin.utils.cache import DiskCache
from glowfin.utils.lines import split_lines
from glowfin.utils.links import forge_for, permalink
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from glowfin.api.engine import AppState
    from glowfin.generation.llm.base import BaseLLMClient
    from glowfin.generation.scorer import GroundingScorer
    from glowfin.ingestion.chunker import IndexChunk
    from glowfin.storage.metadata import RepoRecord
    from glowfin.storage.symbols import SymbolTable

logger = get_logger("explore.tours")

DEFAULT_STEPS = 6
MAX_STEPS = 12
# Code shown to the LLM for the whole tour (tokens); each stop gets an equal share of lines.
_TOUR_CONTEXT_TOKENS = 4000
_LINES_PER_STOP = (20, 60)
_MARKDOWN_CODE_LINES = 15

_TOUR_SYSTEM = """\
You are Glowfin. You write a guided tour of how one feature works in a repository, using ONLY \
the code excerpts in the user message. You have no other knowledge of this repository.

The excerpts are the stops of the tour, in reading order (C1 first). Write:
1. A line "### Overview" and then one sentence on how the stops work together, citing the \
lines where it starts.
2. For EVERY excerpt, in order, a line with its id ("### C1") and then one to three sentences, \
each about one thing that code does for the feature.

Rules:
- End EVERY sentence with a citation of the excerpt and lines that support it, before the full \
stop: [C2:41-44] means lines 41 to 44 of excerpt C2. Each excerpt has its own id and line \
numbers: under "### C4" cite C4, like [C4:12-15]. Cite the fewest lines that support the \
sentence.
- Each sentence names the code it is about (functions, variables, fields, values) in \
`backticks`, and never writes line numbers outside the citation.
- State only what the excerpts show. Never rely on prior knowledge of this or any other project.
- Plain prose: no bullet lists, no code blocks.
- Write in the language of the topic. Don't mention the excerpts, the citations or these rules.
- If an excerpt has nothing to do with the topic, write its id line and then only the word SKIP.
"""
# Bump when the prompt changes, so cached tours written with an older prompt are not reused.
TOUR_PROMPT_VERSION = 4

_BLOCK_RE = re.compile(r"^\s*#{2,4}\s*(Overview|C\d+)\b[^\n]*$", re.IGNORECASE | re.MULTILINE)
_EXCERPT_REF_RE = re.compile(r"\[C(\d+):(\d+)(?:-(\d+))?\]")


@dataclass
class TourStep:
    file: str
    start: int
    end: int
    symbol: str
    kind: str
    language: str
    signature: str = ""
    # The first line of the definition's docstring: shown when no note could be verified.
    summary: str = ""
    # Verified sentences, each ending with its [path:start-end] citation ("" without one).
    note: str = ""
    # Each note sentence's check: {"text", "label"} with label verified or weak.
    checks: list[dict[str, str]] = field(default_factory=list)
    # The code at the stop, as the tour shows it (the head of long definitions).
    lines: list[str] = field(default_factory=list)


@dataclass
class Tour:
    topic: str
    repo: str
    commit: str | None
    steps: list[TourStep]
    overview: str = ""
    # Note sentences the LLM wrote that failed verification (left out).
    dropped: int = 0
    written: bool = False  # whether an LLM wrote notes (False: the reading path only)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_codetour(self) -> dict[str, Any]:
        """The tour in VS Code CodeTour's format (save it as ``.tours/<name>.tour``)."""
        steps = []
        for i, step in enumerate(self.steps, 1):
            body = _plain_citations(step.note) or (f"_{step.summary}_" if step.summary else "")
            steps.append(
                {
                    "file": step.file,
                    "line": step.start,
                    "selection": {
                        "start": {"line": step.start, "character": 1},
                        "end": {"line": step.end, "character": 1},
                    },
                    "title": f"{i}. {step.symbol}",
                    "description": f"**{step.symbol}** ({step.kind})\n\n{body}".strip(),
                }
            )
        tour: dict[str, Any] = {
            "$schema": "https://aka.ms/codetour-schema",
            "title": self.topic,
            "description": _plain_citations(self.overview)
            or f"{len(self.steps)} stops in reading order, written by Glowfin from the code.",
            "steps": steps,
        }
        if self.commit:
            tour["ref"] = self.commit
        return tour

    def to_markdown(self, link: Callable[[str, int, int], str | None] | None = None) -> str:
        """The tour as Markdown: each stop with its note and the head of its code."""
        commit = f" at commit `{self.commit[:10]}`" if self.commit else ""
        checked = (
            " Every note cites the lines it is based on and was checked against them."
            if self.written
            else ""
        )
        out = [
            f"# Tour: {self.topic}",
            "",
            f"_{self.repo}{commit}, {len(self.steps)} stops in reading order, written by Glowfin "
            f"on {datetime.now(UTC).date()}.{checked}_",
        ]
        if self.overview:
            out += ["", _linked(self.overview, link)]
        for i, step in enumerate(self.steps, 1):
            where = f"{step.file}:{step.start}-{step.end}"
            url = link(step.file, step.start, step.end) if link else None
            out += [
                "",
                f"## {i}. `{step.symbol}` ({step.kind})",
                "",
                f"[{where}]({url})" if url else f"`{where}`",
            ]
            if step.note:
                out += ["", _linked(step.note, link)]
            elif step.summary:
                out += ["", f"> {step.summary}"]
            code = step.lines[:_MARKDOWN_CODE_LINES]
            if code:
                more = len(step.lines) > len(code) or step.start + len(step.lines) - 1 < step.end
                fence = "````" if any("```" in line for line in code) else "```"
                out += ["", f"{fence}{_fence_language(step.language)}", *code]
                if more:
                    out.append("...")
                out.append(fence)
        return "\n".join(out) + "\n"


# --- choosing and ordering the stops -------------------------------------------------------------


@dataclass(frozen=True)
class Stop:
    """One place the tour visits: a definition (or a module's top-level code)."""

    file: str
    start: int
    end: int
    name: str
    kind: str
    language: str
    signature: str = ""
    docstring: str = ""

    @property
    def unit(self) -> DefRow:
        """The stop as a definition row, to follow the calls made inside it."""
        return DefRow(self.file, self.name, "", self.kind, self.start, self.end, None)


def choose_stops(
    chunks: list[IndexChunk], table: SymbolTable | None, limit: int, topic: str = ""
) -> list[Stop]:
    """Up to ``limit`` stops from the search results, in rank order: one definition each.

    A chunk can hold part of a big definition or several small ones (merged siblings). The stop
    is a whole definition: a class rather than its methods, and of several siblings the one
    whose name matches the topic best (then the largest). Siblings the chosen stops call, or
    whose names match the topic, fill any places left. Docs, config and tests are left out,
    stops never overlap, and a module's top-level code is used only when nothing else is left.
    """
    words = _topic_words(topic)
    primary: list[Stop] = []
    siblings: list[Stop] = []
    fallback: list[Stop] = []
    for chunk in chunks:
        if chunk.category != "code" or is_test_path(chunk.file_path):
            continue
        units = [u for u in _units(chunk, table) if not in_test_module(u.name)]
        if not units and in_test_module(chunk.qualified_name):
            continue
        if not units:
            stop = Stop(
                chunk.file_path,
                chunk.start_line,
                chunk.end_line,
                chunk.qualified_name or Path(chunk.file_path).name,
                chunk.symbol_type or "code",
                chunk.language,
                chunk.signature,
                chunk.docstring,
            )
            module_level = chunk.symbol_type == "module" or not chunk.symbol_name
            (fallback if module_level else primary).append(stop)
            continue
        units.sort(key=lambda u: (-_matches(u.name, words), -(u.end - u.start), u.start))
        primary.append(units[0])
        siblings.extend(units[1:])

    stops: list[Stop] = []
    index = CallIndex(table) if table is not None else None

    def take(stop: Stop) -> None:
        if index is not None:
            stop = _main_overload(stop, index)
        if len(stops) < limit and not any(
            _overlap(stop, s) or (stop.file, stop.name) == (s.file, s.name) for s in stops
        ):
            stops.append(stop)

    for stop in primary:
        take(stop)
    if siblings and len(stops) < limit:
        called: set[tuple[str, int]] = set()
        if index is not None:
            called = {(t.file, t.start) for s in stops for t in index.callees(s.unit)}
        for stop in siblings:
            if (stop.file, stop.start) in called or _matches(stop.name, words):
                take(stop)
    for stop in fallback:
        take(stop)
    return stops


def _main_overload(stop: Stop, index: CallIndex) -> Stop:
    """The overload of ``stop`` that does the work, when its name is defined several times on
    one type (Java's `toJson(Object)`, `toJson(Object, Type)`, ...): the one calling the most
    code outside the overloads, as the others mostly hand over to it. One stop covers them all.
    """
    group = [
        d
        for d in index.table.defs_in(stop.file)
        if d.qualified_name == stop.name and d.kind == stop.kind
    ]
    if len(group) < 2:
        return stop
    own = {(d.file, d.start) for d in group}

    def work(d: DefRow) -> tuple[int, int]:
        calls = index.callees(d, overloads=False)
        return sum(n for t, n in calls.items() if (t.file, t.start) not in own), d.end - d.start

    best = max(group, key=work)
    if (best.start, best.end) == (stop.start, stop.end):
        return stop
    return replace(stop, start=best.start, end=best.end, signature=best.signature, docstring="")


def _units(chunk: IndexChunk, table: SymbolTable | None) -> list[Stop]:
    """The outermost definitions a chunk holds, each at its full extent. A part of a definition
    split across chunks stands for the whole definition."""
    if table is None:
        return []
    defs = [d for d in table.by_chunk.get(chunk.chunk_id, ()) if d.kind not in NON_CODE_KINDS]
    if not defs and chunk.part_total > 1:
        defs = [
            d
            for d in table.defs_in(chunk.file_path)
            if d.qualified_name == chunk.qualified_name and d.start <= chunk.start_line <= d.end
        ][:1]
    outer = [
        d
        for d in defs
        if not any(o is not d and o.start <= d.start and d.end <= o.end for o in defs)
    ]
    return [
        Stop(
            d.file,
            d.start,
            d.end,
            d.qualified_name,
            d.kind,
            chunk.language,
            d.signature,
            chunk.docstring if abs(d.start - chunk.start_line) <= 2 else "",
        )
        for d in outer
    ]


_WORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_STOP_WORDS = frozenset(
    "the and for with how does what where when which this that from into are its work works "
    "working code function method class file".split()
)


def _topic_words(topic: str) -> set[str]:
    return {w[:5] for w in (m.lower() for m in _WORD_RE.findall(topic)) if len(w) > 2} - {
        w[:5] for w in _STOP_WORDS
    }


def _matches(name: str, words: set[str]) -> int:
    """How many of the topic's words (first five letters) a definition's name contains."""
    return len({w.lower()[:5] for w in _WORD_RE.findall(name)} & words) if words else 0


def reading_order(stops: list[Stop], table: SymbolTable | None) -> list[Stop]:
    """``stops`` reordered so callers come before what they call, and constructors before the
    type they build.

    After each stop, the next is one of the stops it calls when there is one (following the
    thread), else the stop nothing left calls that leads to most others, then a constructor,
    then the best-ranked. Calls made through functions that aren't stops count too. Cycles are
    broken by rank.
    """
    if table is None or len(stops) < 2:
        return stops
    index = CallIndex(table)
    calls: list[set[int]] = []
    constructs: list[bool] = []  # builds the type of another stop
    for i, stop in enumerate(stops):
        reached = _reachable(index, stop.unit)
        calls.append(
            {
                j
                for target in reached
                for j, other in enumerate(stops)
                if j != i and other.file == target.file and other.start <= target.start <= other.end
            }
        )
        # A constructor comes before the type it builds and its methods (`newScrapeLoop`
        # before `scrapeLoop.checkAddError`), though it doesn't call them.
        built = _constructed_type(stop.name)
        builds = {
            j
            for j, other in enumerate(stops)
            if built and j != i and built in (_owner(other.name), other.name.lower())
        }
        calls[i] |= builds
        constructs.append(bool(builds))
    waiting = [0] * len(stops)
    for outs in calls:
        for j in outs:
            waiting[j] += 1
    order: list[int] = []
    left = set(range(len(stops)))
    while left:
        # Lead with the stop that reaches most of the others (an entry point), then a
        # constructor (what is built before it is used), then rank.
        ready = sorted(
            (i for i in left if waiting[i] == 0),
            key=lambda i: (-len(calls[i] & left), not constructs[i], i),
        ) or [min(left)]
        nxt = ready[0]
        for previous in reversed(order):
            following = [j for j in ready if j in calls[previous]]
            if following:
                nxt = following[0]
                break
        order.append(nxt)
        left.discard(nxt)
        for j in calls[nxt]:
            waiting[j] -= 1
    return [stops[i] for i in order]


_CONSTRUCTOR_RE = re.compile(
    r"^(?:[nN]ew(?P<go>[A-Z]\w*)|new_(?P<snake>\w+)|(?P<owner>\w+)\.(?:new|__init__|create))$"
)


def _constructed_type(name: str) -> str:
    """The type a constructor builds, lowercased: `newScrapeLoop` and `NewScrapeLoop` build
    scrapeloop, `Searcher.new` (Rust) and `Store.__init__` their own type; else ""."""
    match = _CONSTRUCTOR_RE.match(name)
    if not match:
        return ""
    return (match.group("go") or match.group("snake") or match.group("owner")).lower()


def _owner(name: str) -> str:
    """The type a method belongs to, lowercased: `scrapeLoop.run` -> scrapeloop."""
    parent, _, _ = name.rpartition(".")
    return parent.rsplit(".", 1)[-1].lower()


def _reachable(index: CallIndex, unit: DefRow, depth: int = 3, limit: int = 300) -> list[DefRow]:
    """What ``unit`` calls, directly or through up to ``depth - 1`` functions in between."""
    seen: dict[tuple[str, int], DefRow] = {}
    frontier = [unit]
    for _ in range(depth):
        following: list[DefRow] = []
        for current in frontier:
            for target in index.callees(current):
                key = (target.file, target.start)
                if key not in seen and len(seen) < limit:
                    seen[key] = target
                    following.append(target)
        frontier = following
    return list(seen.values())


def stop_lines(root: str | Path, stops: list[Stop]) -> list[list[str]]:
    """The code to show at each stop: the head of the definition, sharing the tour's budget."""
    budget = _TOUR_CONTEXT_TOKENS * 4 // max(1, len(stops))  # characters per stop
    low, high = _LINES_PER_STOP
    files: dict[str, list[str]] = {}
    out: list[list[str]] = []
    for stop in stops:
        if stop.file not in files:
            try:
                text = (Path(root) / stop.file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            files[stop.file] = split_lines(text)
        body = files[stop.file][stop.start - 1 : stop.end] or [""]
        lines: list[str] = []
        used = 0
        for line in body[:high]:
            if len(lines) >= low and used + len(line) + 7 > budget:
                break
            lines.append(line)
            used += len(line) + 7
        out.append(lines)
    return out


def stop_excerpt(stop: Stop, lines: list[str]) -> ContextExcerpt:
    return ContextExcerpt(
        file_path=stop.file,
        start_line=stop.start,
        end_line=stop.start + len(lines) - 1,
        symbol=stop.name,
        symbol_type=stop.kind,
        language=stop.language,
        lines=tuple(lines),
    )


def _overlap(a: Stop, b: Stop) -> bool:
    return a.file == b.file and a.start <= b.end and b.start <= a.end


# --- the notes -----------------------------------------------------------------------------------


def build_tour_message(topic: str, excerpts: list[ContextExcerpt]) -> str:
    body = "\n\n".join(format_excerpt(e, label(i)) for i, e in enumerate(excerpts))
    return (
        "Code excerpts from the repository, in reading order (line numbers on the left):\n\n"
        f"{body}\n\n----\nTopic of the tour: {topic}"
    )


def split_blocks(text: str) -> dict[str, str]:
    """The LLM's reply as ``{"overview": ..., "C1": ..., ...}``."""
    blocks: dict[str, str] = {}
    marks = list(_BLOCK_RE.finditer(text))
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        name = mark.group(1)
        key = "overview" if name.lower() == "overview" else name.upper()
        body = text[mark.end() : end].strip()
        # A heading repeated (seen with Gemini) leaves an empty block before the real one.
        blocks[key] = f"{blocks[key]}\n{body}".strip() if key in blocks else body
    return blocks


def retarget(body: str, own: int, excerpts: list[ContextExcerpt]) -> str:
    """Citations under stop ``own`` that name another stop but give lines only ``own`` has
    (``[C1:657-681]`` under ``### C4``, a slip seen with Gemini), or give its lines with no stop
    at all (``[C657-681]``), are pointed at ``own``."""
    mine = excerpts[own]

    def fix(match: re.Match[str]) -> str:
        index = int(match.group(1)) - 1
        start = int(match.group(2))
        end = int(match.group(3) or start)
        if index == own or not 0 <= index < len(excerpts):
            return match.group(0)
        other = excerpts[index]
        if other.start_line <= start <= other.end_line:
            return match.group(0)
        if mine.start_line <= start and end <= mine.end_line:
            return f"[{label(own)}:{match.group(2)}" + (
                f"-{match.group(3)}]" if match.group(3) else "]"
            )
        return match.group(0)

    def bare(match: re.Match[str]) -> str:
        # [C155-160]: line numbers with no stop id. Under a stop, they are that stop's lines.
        start, end = sorted((int(match.group(1)), int(match.group(2))))
        if mine.start_line <= start and end <= mine.end_line:
            return f"[{label(own)}:{start}-{end}]"
        return match.group(0)

    return BARE_LINES_RE.sub(bare, _EXCERPT_REF_RE.sub(fix, body))


def verified_sentences(
    body: str,
    excerpts: list[ContextExcerpt],
    validator: CitationValidator,
    scorer: GroundingScorer,
) -> tuple[list[tuple[str, str]], int]:
    """The sentences of ``body`` that pass the citation checks and the NLI checker.

    Returns ``(sentence, label)`` pairs (label ``verified`` or ``weak``) and how many sentences
    were left out.
    """
    stream = SentenceStream(excerpts, validator, [e.span for e in excerpts])
    # A tour note is all claims: a "Not shown" aside has no place in it.
    kept = [s for s in stream.feed(body) + stream.finish() if not is_gap(s)]
    dropped = len(stream.dropped)
    if not kept:
        return [], dropped
    claims = [
        (s, [text for c in parse_citations(s) if (text := validator.read_span(c))]) for s in kept
    ]
    result = scorer.score_claims(claims)
    scores = [score for _, score in result.sentence_scores]
    if len(scores) != len(kept):  # can't line them up: keep them, unlabelled as verified
        return [(s, "weak") for s in kept], dropped
    out: list[tuple[str, str]] = []
    for sentence, score in zip(kept, scores, strict=True):
        verdict = sentence_label(score)
        if verdict == "unsupported":
            dropped += 1
            continue
        out.append((sentence, verdict))
    return out, dropped


def annotate(
    tour: Tour,
    reply: str,
    excerpts: list[ContextExcerpt],
    validator: CitationValidator,
    scorer: GroundingScorer,
) -> None:
    """Fill ``tour``'s overview and step notes from the LLM's ``reply``, keeping only what is
    verified; stops the LLM marked as unrelated to the topic are removed (two stay at least)."""
    blocks = split_blocks(reply)
    skipped: list[int] = []
    for i, step in enumerate(tour.steps):
        body = blocks.get(label(i), "")
        if re.fullmatch(r"\W*skip\W*", body, re.IGNORECASE):
            skipped.append(i)
            continue
        body = retarget(body, i, excerpts)
        sentences, dropped = verified_sentences(body, excerpts, validator, scorer)
        tour.dropped += dropped
        step.note = " ".join(s for s, _ in sentences)
        step.checks = [{"text": strip_citations(s), "label": v} for s, v in sentences]
    overview, dropped = verified_sentences(blocks.get("overview", ""), excerpts, validator, scorer)
    tour.overview = " ".join(s for s, _ in overview)
    tour.dropped += dropped
    tour.written = True
    if skipped and len(tour.steps) - len(skipped) >= 2:
        tour.steps = [s for i, s in enumerate(tour.steps) if i not in skipped]


# --- the flow ------------------------------------------------------------------------------------


async def tour_events(
    state: AppState,
    repo: RepoRecord,
    topic: str,
    *,
    steps: int = DEFAULT_STEPS,
    use_llm: bool = True,
    fresh: bool = False,
) -> AsyncIterator[dict[str, str]]:
    """Yield SSE events building a tour of ``topic``: ``status`` while it works, ``notice`` for
    anything that went differently, ``usage`` when the LLM was asked, then ``tour`` (or
    ``error``)."""
    yield sse("status", {"stage": "searching", "message": "Searching the code"})
    problem = index_problem(state, repo)
    if problem:
        yield sse("error", {"message": problem, "type": "reindex_required"})
        return
    steps = max(2, min(steps, MAX_STEPS))
    context = await retrieve_context(state, repo.id, topic, deep=True)
    table = await asyncio.to_thread(state.symbol_table, repo.id)
    stops = choose_stops(context.chunks, table, steps, topic)
    if not stops:
        yield sse(
            "error",
            {"message": "No code about that was found in this repository.", "type": "not_found"},
        )
        return
    stops = await asyncio.to_thread(reading_order, stops, table)
    yield sse(
        "status",
        {"stage": "ordering", "message": f"Found {len(stops)} places to read, in order"},
    )
    code = await asyncio.to_thread(stop_lines, repo.source, stops)
    excerpts = [stop_excerpt(stop, lines) for stop, lines in zip(stops, code, strict=True)]
    tour = Tour(
        topic=topic,
        repo=repo.name,
        commit=repo.head_sha,
        steps=[
            TourStep(
                file=stop.file,
                start=stop.start,
                end=stop.end,
                symbol=stop.name,
                kind=stop.kind,
                language=stop.language,
                signature=stop.signature,
                summary=_first_line(stop.docstring),
                lines=lines,
            )
            for stop, lines in zip(stops, code, strict=True)
        ],
    )
    notices: list[str] = []
    without_notes = " Here is the reading path without notes."
    if use_llm:
        spent = budget_problem(state)
        llm = None
        if spent:
            notices.append(spent + without_notes)
        else:
            try:
                llm = state.llm_factory()
            except Exception as exc:
                message, _ = friendly_llm_error(exc)
                notices.append(message + without_notes)
        if llm is not None:
            async for event in _write_notes(state, repo, llm, tour, excerpts, fresh, notices):
                yield event
    for message in notices:
        yield sse("notice", {"message": message})
    yield sse("tour", tour_payload(state, repo, tour))


async def _write_notes(
    state: AppState,
    repo: RepoRecord,
    llm: BaseLLMClient,
    tour: Tour,
    excerpts: list[ContextExcerpt],
    fresh: bool,
    notices: list[str],
) -> AsyncIterator[dict[str, str]]:
    shown = prepare_excerpts(state, excerpts)
    user = build_tour_message(tour.topic, shown)
    cache = DiskCache(embedding_cache_dir(state.data_dir), namespace="tours")
    key = DiskCache.make_key(f"{TOUR_PROMPT_VERSION}\n{llm.model}\n{_TOUR_SYSTEM}\n{user}")
    reply: str | None = None if fresh else cache.get(key)
    cached = reply is not None
    if reply is None:
        yield sse(
            "status",
            {"stage": "drafting", "message": f"Writing notes for {len(tour.steps)} stops"},
        )
        checker = asyncio.ensure_future(asyncio.to_thread(warm_up, state.scorer))
        try:
            reply = await llm.complete([{"role": "user", "content": user}], _TOUR_SYSTEM)
        except Exception as exc:
            message, _ = friendly_llm_error(exc)
            logger.warning("LLM failed writing a tour: %s", exc)
            notices.append(message + " Here is the reading path without notes.")
        await checker
    if reply:
        yield sse(
            "status", {"stage": "verifying", "message": "Checking the notes against the code"}
        )
        validator = CitationValidator(repo.source)
        await asyncio.to_thread(annotate, tour, reply, shown, validator, state.scorer)
        if not cached and any(step.note for step in tour.steps):
            cache.set(key, reply)
    if not cached:
        record_usage(state, llm, "tour")
    if llm.notice:
        notices.append(llm.notice)
    yield sse("usage", {**llm.usage.as_dict(), "cached_answer": cached})


def tour_payload(state: AppState, repo: RepoRecord, tour: Tour) -> dict[str, Any]:
    """The ``tour`` event: the tour, with links and both export formats."""
    forge = forge_for(str(Path(repo.source).resolve()))

    def link(path: str, start: int, end: int) -> str | None:
        if forge is None or not repo.head_sha:
            return None
        return permalink(forge, repo.head_sha, path, start, end)

    return {
        **tour.to_dict(),
        "codetour": tour.to_codetour(),
        "markdown": tour.to_markdown(link),
    }


# --- helpers -------------------------------------------------------------------------------------


_DOC_TAG_RE = re.compile(r"\{@\w+\s+([^{}]*)\}")  # Javadoc's {@code x}, {@link X}
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_SENTENCE_END_RE = re.compile(r"(?<=[a-z0-9)\]`'\"][.!?])\s+(?=[A-Z`'\"(\[])")


def _first_line(docstring: str) -> str:
    """A docstring's first sentence, with its wrapped lines joined and Javadoc markup removed
    (`{@code src}` is src), up to 200 characters."""
    lines: list[str] = []
    for line in split_lines(docstring.strip().strip("\"'")):
        text = line.strip().strip("\"'#*/ ").strip()
        if not text:
            if lines:
                break  # the end of the first paragraph
            continue
        if text.startswith("@"):
            break  # @param, @return: the summary is over
        lines.append(text)
    text = _HTML_TAG_RE.sub("", _DOC_TAG_RE.sub(r"\1", " ".join(lines))).strip()
    text = _SENTENCE_END_RE.split(text, maxsplit=1)[0]
    return text if len(text) <= 200 else text[:197] + "..."


def _plain_citations(text: str) -> str:
    """``... [src/a.py:41-44].`` -> ``... (lines 41-44).`` for formats that point at the code."""

    def lines(match: re.Match[str]) -> str:
        start, end = match.group(2), match.group(3)
        return f"(line {start})" if not end or end == start else f"(lines {start}-{end})"

    return CITATION_RE.sub(lines, text)


def _linked(text: str, link: Callable[[str, int, int], str | None] | None) -> str:
    """Citations as Markdown links to the code (permalinks) where there is a link."""

    def replace(match: re.Match[str]) -> str:
        path, start = decode_path(match.group(1)), int(match.group(2))
        end = int(match.group(3) or start)
        url = link(path, start, end) if link else None
        label = citation_label(match, path)
        return f"{label}({url})" if url else label

    return CITATION_RE.sub(replace, text)


def _fence_language(language: str) -> str:
    return {"c_sharp": "csharp", "cpp": "cpp", "shell": "bash"}.get(language, language)
