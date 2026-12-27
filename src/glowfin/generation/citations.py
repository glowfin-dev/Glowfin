"""Excerpt-ID citations, resolved and repaired locally.

The model cites the excerpts it was shown by their short id, ``[C2:41-44]`` (lines 41 to 44 of
excerpt C2) or just ``[C2]``, instead of writing out file paths. That is fewer output tokens, and
the model can't invent a path. Before an answer sentence is shown, every such citation is turned
into a checkable ``[path:start-end]`` span here:

* line numbers are clamped to the excerpt they name (a citation can only point at lines that
  were shown);
* a bare ``[C2]``, or one spanning most of a long excerpt, is narrowed to the lines that hold
  the identifiers the sentence names, so a citation points at the few lines that matter;
* a sentence with no citation gets one when its identifiers appear in exactly one place in the
  excerpts; otherwise it stays uncited and is dropped later.

Fixing citations locally replaces most of the full-answer regenerations the validator used to
trigger (each of which resent the whole prompt).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from glowfin.generation.citation_paths import encode_path
from glowfin.generation.identifiers import identifiers
from glowfin.generation.validator import SENTENCE_ENDS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from glowfin.generation.prompt import ContextExcerpt

# [C2], [C2:41], [C2:41-44], and several in one bracket: [C2:41-44, C5:3].
_REF_GROUP_RE = re.compile(
    r"\[\s*(C\d+(?:\s*:\s*\d+(?:\s*[-–]\s*\d+)?)?(?:\s*[,;]\s*C\d+(?:\s*:\s*\d+(?:\s*[-–]\s*\d+)?)?)*)\s*\]"
)
_REF_RE = re.compile(r"(C\d+)(?:\s*:\s*(\d+)(?:\s*[-–]\s*(\d+))?)?")
# A slip some models make: line numbers with no excerpt id ([C155-160] for [C2:155-160]).
BARE_LINES_RE = re.compile(r"\[\s*C(\d+)\s*[-–]\s*(\d+)\s*\]")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
# A citation wider than this many lines is narrowed to the lines the sentence talks about.
WIDE_SPAN_LINES = 12
_STOPWORDS = frozenset(
    "the and for that this with from are was were has have its into when then than not but "
    "which what where who how why does each also only uses used use returns return".split()
)


@dataclass
class Resolution:
    """The outcome of resolving one sentence's citations."""

    text: str
    unknown_refs: list[str] = field(default_factory=list)
    clamped: int = 0
    narrowed: int = 0
    repaired: bool = False


def label(index: int) -> str:
    """The id of the ``index``-th excerpt (0-based) in the prompt: ``C1``, ``C2``, ..."""
    return f"C{index + 1}"


def resolve_sentence(sentence: str, excerpts: Sequence[ContextExcerpt]) -> Resolution:
    """Rewrite the excerpt-id citations in ``sentence`` as ``[path:start-end]`` spans."""
    by_ref = {label(i): e for i, e in enumerate(excerpts)}
    result = Resolution(text=sentence)

    def bare(match: re.Match[str]) -> str:
        # Point it at the one excerpt holding those lines; leave it out when that is unclear.
        start, end = sorted((int(match.group(1)), int(match.group(2))))
        homes = [i for i, e in enumerate(excerpts) if e.start_line <= start and end <= e.end_line]
        if len(homes) == 1:
            return f"[{label(homes[0])}:{start}-{end}]"
        result.unknown_refs.append(match.group(0))
        return ""

    sentence = BARE_LINES_RE.sub(bare, sentence)
    body = _REF_GROUP_RE.sub("", sentence)

    def rewrite(group: re.Match[str]) -> str:
        spans: list[str] = []
        for ref in _REF_RE.finditer(group.group(1)):
            excerpt = by_ref.get(ref.group(1))
            if excerpt is None:
                result.unknown_refs.append(ref.group(1))
                continue
            start, end = _requested_lines(ref, excerpt)
            clamped = (max(start, excerpt.start_line), min(end, excerpt.end_line))
            if clamped[0] > clamped[1]:  # entirely outside the excerpt: fall back to narrowing
                clamped = (excerpt.start_line, excerpt.end_line)
            if clamped != (start, end):
                result.clamped += 1
            if clamped[1] - clamped[0] + 1 > WIDE_SPAN_LINES:
                narrowed = narrow(body, excerpt, clamped)
                if narrowed != clamped:
                    result.narrowed += 1
                    clamped = narrowed
            spans.append(_span(excerpt.file_path, *clamped))
        return " ".join(dict.fromkeys(spans))

    text = _REF_GROUP_RE.sub(rewrite, sentence)
    result.text = re.sub(
        r"\s+([.,;:!?。！？।॥؟۔｡،؛、，；])", r"\1", re.sub(r"[ \t]{2,}", " ", text)
    ).strip()
    return result


def repair_uncited(sentence: str, excerpts: Sequence[ContextExcerpt]) -> str | None:
    """A citation for a sentence that has none, if its evidence is unambiguous.

    The sentence's code identifiers must all appear in one excerpt, within a narrow window, and
    in no other excerpt. Returns the sentence with the citation added before its final
    punctuation, or ``None`` when no single place clearly supports it.
    """
    names = identifiers(sentence)
    if not names:
        return None
    homes = [e for e in excerpts if all(n in e.text for n in names)]
    if len(homes) != 1:
        return None
    excerpt = homes[0]
    start, end = narrow(sentence, excerpt, (excerpt.start_line, excerpt.end_line))
    if end - start + 1 > WIDE_SPAN_LINES:
        return None
    stripped = sentence.rstrip()
    core = stripped.rstrip(SENTENCE_ENDS)
    tail = stripped[len(core) :]
    core = core.rstrip()
    return f"{core} {_span(excerpt.file_path, start, end)}{tail or '.'}"


def narrow(sentence: str, excerpt: ContextExcerpt, span: tuple[int, int]) -> tuple[int, int]:
    """The tightest run of lines inside ``span`` that names what the sentence talks about.

    Identifiers the sentence names decide first; without any, its distinctive words do. The
    result covers every line holding them (when that stays narrow), or else the densest window.
    """
    start, end = span
    offset = excerpt.start_line
    lines = excerpt.lines[start - offset : end - offset + 1]
    names = identifiers(sentence)
    # Answers usually name the function they describe ("`parse` returns ..."); that name points
    # at its definition line, not at the evidence, unless it is the only name given.
    names = (names - {excerpt.symbol}) or names
    if not names:
        names = {w for w in _WORD_RE.findall(sentence.lower()) if w not in _STOPWORDS}
        hits = [i for i, line in enumerate(lines) if any(n in line.lower() for n in names)]
    else:
        hits = [i for i, line in enumerate(lines) if any(n in line for n in names)]
    if not hits:
        return span
    if hits[-1] - hits[0] + 1 <= WIDE_SPAN_LINES:
        return start + hits[0], start + hits[-1]
    # Spread out: the window of WIDE_SPAN_LINES lines holding the most hits.
    best = max(hits, key=lambda h: (sum(1 for x in hits if h <= x < h + WIDE_SPAN_LINES), -h))
    window = [x for x in hits if best <= x < best + WIDE_SPAN_LINES]
    return start + window[0], start + window[-1]


def _requested_lines(ref: re.Match[str], excerpt: ContextExcerpt) -> tuple[int, int]:
    if ref.group(2) is None:
        return excerpt.start_line, excerpt.end_line
    start = int(ref.group(2))
    end = int(ref.group(3)) if ref.group(3) else start
    return (start, end) if start <= end else (end, start)


def _span(path: str, start: int, end: int) -> str:
    path = encode_path(path)
    return f"[{path}:{start}-{end}]" if end != start else f"[{path}:{start}]"
