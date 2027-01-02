"""Grounded prompt construction.

The system prompt is Glowfin's grounding contract turned into instructions: answer only from the
supplied code, end every sentence with a ``[path:start-end]`` citation, and emit a fixed
not-found marker when the context is insufficient rather than answering from memory.

:func:`select_context` turns ranked chunks into the excerpts the model will see: overlapping
chunks are dropped, very long chunks are trimmed, and the total is kept under a character budget
so a question fits comfortably in a free-tier LLM's tokens-per-minute limit. Excerpts are shown
with line numbers so the model can cite the exact lines behind each sentence, and the excerpt
spans are handed to the citation validator so only lines the model actually saw can be cited.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from glowfin.generation.citation_paths import encode_path
from glowfin.utils.lines import split_lines

if TYPE_CHECKING:
    from glowfin.ingestion.chunker import IndexChunk

# Emitted verbatim by the model when retrieval context cannot answer the question. The API layer
# detects this marker and returns a structured "not found" response instead of an answer.
NOT_FOUND_MARKER = "NOT_FOUND_IN_CODEBASE"

# Rough characters-per-token for code; used to turn a token budget into a character budget.
CHARS_PER_TOKEN = 4
DEFAULT_MAX_CONTEXT_TOKENS = 3000
DEFAULT_MAX_EXCERPT_LINES = 80

# The system prompt never changes between questions, so it is the cacheable prefix of every
# request (providers like Groq serve a repeated prefix from cache, cheaper and outside rate
# limits). Everything that varies goes in the user message, after it.
_SYSTEM_PROMPT = f"""\
You are Glowfin. You answer questions about one repository using ONLY the code excerpts in the \
user message. You have no other knowledge of this repository.

Rules:
1. State only what the excerpts show. Never rely on prior knowledge of this or any other \
project, and never invent files, symbols, values or behaviour.
2. End EVERY sentence with a citation of the excerpt and lines that support it, before the full \
stop: [C2:41-44] means lines 41 to 44 of excerpt C2. Use the line numbers printed in the \
excerpts and cite the fewest lines that support the sentence. The only exception is the \
"Not shown:" sentence of rule 6.
3. Answer in 2 to 6 sentences of plain prose: no headings, no bullet lists, no code blocks. Put \
identifiers in `backticks`.
4. Answer the question that was asked, in the language it was asked in. Don't describe unrelated \
code, and don't mention the excerpts, the citations or these rules.
5. Only if the excerpts show none of the code the question names or describes, reply with exactly \
{NOT_FOUND_MARKER} on the first line and, on a second line starting "Look for:", up to three names \
of functions, classes, files or settings that would answer it. If they show any of it, answer as \
rule 6 says. A question about speed, memory, a design reason, a guarantee or what should change is \
never a reason to reply {NOT_FOUND_MARKER} when the code it is about is shown.
6. If the excerpts hold that code but not everything the question asks, answer from what the code \
shows. A question asking why, how safe or how fast is answered with what the code does that bears \
on it (what it calls, stores, caches or checks, and when), even if no comment states the reason; \
a premise the code doesn't show (a bottleneck, a guarantee, an intent) is neither confirmed nor \
assumed. Then end with one sentence starting "Not shown:" that says in plain words, without a \
citation, which part of the question the excerpts don't show (for example: "Not shown: how the \
number of shards changes while running."). It is only for parts of the question itself, never \
for implementation details, set-up or callers the question didn't ask about. Never fill that \
part in from other code or from memory.
"""
# Version 6 also invalidates answers cached before token-limit detection.
PROMPT_VERSION = 6


@dataclass(frozen=True)
class ContextExcerpt:
    """A span of code shown to the model: a chunk, possibly trimmed to fit the budget."""

    file_path: str
    start_line: int
    end_line: int
    symbol: str
    symbol_type: str
    language: str
    lines: tuple[str, ...]

    @property
    def span(self) -> tuple[str, int, int]:
        return (self.file_path, self.start_line, self.end_line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def select_context(
    chunks: list[IndexChunk],
    max_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
    max_lines: int = DEFAULT_MAX_EXCERPT_LINES,
) -> list[ContextExcerpt]:
    """Choose the excerpts to show, in rank order, within a ``max_tokens`` budget.

    A chunk fully inside an already chosen excerpt is skipped, a chunk longer than ``max_lines``
    is trimmed to its first ``max_lines`` lines, and chunks that don't fit the remaining budget
    are skipped (the first chunk is always kept so the model has something to work with).
    """
    budget = max_tokens * CHARS_PER_TOKEN
    used = 0
    chosen: list[ContextExcerpt] = []
    for chunk in chunks:
        if any(
            e.file_path == chunk.file_path
            and e.start_line <= chunk.start_line
            and chunk.end_line <= e.end_line
            for e in chosen
        ):
            continue
        lines = split_lines(chunk.body)[:max_lines] or [""]
        cost = sum(len(line) + 7 for line in lines) + 80  # line-number gutter + header
        if chosen and used + cost > budget:
            continue
        used += cost
        chosen.append(
            ContextExcerpt(
                file_path=chunk.file_path,
                start_line=chunk.start_line,
                end_line=chunk.start_line + len(lines) - 1,
                symbol=chunk.symbol_name or "<module>",
                symbol_type=chunk.symbol_type,
                language=chunk.language,
                lines=tuple(lines),
            )
        )
    return chosen


def build_system_prompt() -> str:
    """Return the grounded system prompt (citations required, null path defined)."""
    return _SYSTEM_PROMPT


def format_excerpt(excerpt: ContextExcerpt, ref: str | None = None) -> str:
    """Render one excerpt: a header followed by line-numbered code.

    With ``ref`` (``C1``, ``C2``, ...) the header leads with that id, which answers cite;
    without it, with the citable ``[path:start-end]`` span (used by drift checks).
    """
    width = len(str(excerpt.end_line))
    numbered = "\n".join(
        f"{excerpt.start_line + i:>{width}} | {line}" for i, line in enumerate(excerpt.lines)
    )
    what = f"{excerpt.symbol} ({excerpt.symbol_type}, {excerpt.language})"
    if ref is not None:
        header = (
            f"### {ref}: {excerpt.file_path} lines {excerpt.start_line}-{excerpt.end_line}, {what}"
        )
    else:
        header = (
            f"### [{encode_path(excerpt.file_path)}:{excerpt.start_line}-{excerpt.end_line}] {what}"
        )
    return f"{header}\n{numbered}"


def format_chunk(chunk: IndexChunk) -> str:
    """Render a single chunk (untrimmed) the way it appears in the prompt."""
    return format_excerpt(select_context([chunk], max_lines=10**6)[0])


def shown_correction(notes: list[str]) -> str:
    """What the model is told when it twice replied not found while naming code it was shown
    (``notes`` say where, as :func:`glowfin.api.engine.where_named` writes them). What it can't
    find is the question's premise (a cost, a load, a reason no comment states), not the code."""
    return (
        f"You replied {NOT_FOUND_MARKER}, but the code you named is in the excerpts: "
        f"{'; '.join(notes)}. {NOT_FOUND_MARKER} is only for when the excerpts show none of the "
        "code the question is about. Answer now from that code: say what it does, with "
        'citations, and end with a "Not shown:" sentence for what the question asks or assumes '
        "that the code doesn't show, such as a measured cost, a load or a reason no comment "
        "states."
    )


def build_user_message(
    query: str,
    chunks: list[IndexChunk] | list[ContextExcerpt],
    history: list[tuple[str, str]] | None = None,
    terms: list[str] | None = None,
    look_again: list[str] | None = None,
) -> str:
    """The user message: the excerpts (labelled C1, C2, ...), earlier turns, then the question.

    ``history`` holds earlier ``(question, answer)`` pairs of the conversation, oldest first,
    so a follow-up like "and where is it called?" can be understood. ``terms`` say what the
    project's own terms in the question stand for ("KCP means KubeadmControlPlane").
    ``look_again`` says where the excerpts show the names the model looked for on a first try
    that found no answer ("`load_app` is defined in C2 at line 333"): it asked for code it can
    see, so it is told to answer from it.
    """
    from glowfin.generation.citations import label

    excerpts = [c if isinstance(c, ContextExcerpt) else None for c in chunks]
    if any(e is None for e in excerpts):
        excerpts = list(select_context(list(chunks), max_lines=10**6))  # type: ignore[arg-type]
    body = (
        "\n\n".join(format_excerpt(e, label(i)) for i, e in enumerate(excerpts) if e is not None)
        if excerpts
        else "(no code excerpts were retrieved)"
    )
    earlier = ""
    if history:
        turns = "\n".join(f"Q: {q}\nA: {a}" for q, a in history)
        earlier = (
            f"Earlier in this conversation (for context only, cite the excerpts):\n{turns}\n\n"
        )
    glossary = f"In this project, {'; '.join(terms)}.\n" if terms else ""
    again = (
        f"\n\nThe code you looked for is in the excerpts: {'; '.join(look_again)}. Answer from "
        'what that code does, as rule 6 says, and end with a "Not shown:" sentence for any part '
        "of the question it doesn't settle."
        if look_again
        else ""
    )
    return (
        "Code excerpts from the repository (line numbers on the left):\n\n"
        f"{body}\n\n"
        "----\n"
        f"{earlier}{glossary}Question: {query}{again}"
    )
