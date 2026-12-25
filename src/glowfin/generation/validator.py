"""Citation validation.

The model is instructed to cite ``[path:start-end]`` spans, but instructions are not a guarantee.
:class:`CitationValidator` closes that gap. Every cited span is re-opened on disk and checked to
(a) point at a file that exists and (b) cover a line range that exists in that file. When the
caller passes the spans that were actually shown to the model, a citation must also fall inside
one of them, so the model can't cite lines it never saw. Finally, every sentence of the answer
must carry at least one citation. Any failure invalidates the answer, and the generation loop
regenerates it with the reasons as feedback.

:func:`split_answer` is the single sentence splitter used here and by the grounding scorer. It
requires whitespace after ASCII sentence punctuation, but not after Unicode endings, so the
dots in ``validator.py``, ``os.path`` or ``0.5`` never split a sentence, and it attaches a
citation that follows the full stop to the sentence before it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from glowfin.utils.logger import get_logger

logger = get_logger("generation.validator")

# Matches a citation span like [src/pkg/router.py:42-67] or [main.go:10] (single line).
CITATION_RE = re.compile(r"\[([^\[\]\s:]+):(\d+)(?:-(\d+))?\]")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FENCE_RE = re.compile(r"```.*?(?:```|$)", re.S)
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_LEADING_CITES_RE = re.compile(r"^(?:\s*\[[^\[\]\s:]+:\d+(?:-\d+)?\][\s,;.、，；،؛。！？।॥؟۔｡]*)+")
# Keep punctuation runs together so a following citation attaches to the whole sentence.
SENTENCE_ENDS = ".!?。！？।॥؟۔｡"
_BOUNDARY_RE = re.compile(r"[.!?](?=\s|[*）」』”»«“\"])|[。！？।॥؟۔｡][!?。！？।॥؟۔｡]*")
_ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.", "cf.", "approx.")
# Only uncited text needs a minimum length to distinguish claims from fragments.
_MIN_CLAIM_WORDS = 3
# How an answer says which part of the question the code it read doesn't show. Such a sentence
# claims nothing about the code, so it needs no citation and isn't scored.
GAP_PREFIX = "Not shown:"
_GAP_RE = re.compile(r"^\W*not shown\s*[:：]", re.IGNORECASE)


def is_gap(text: str) -> bool:
    """Whether ``text`` is a "Not shown: ..." note rather than a claim."""
    return bool(_GAP_RE.match(text))


@dataclass(frozen=True)
class AnswerSentence:
    """One sentence of an answer, with the citations attached to it."""

    raw: str
    text: str
    citations: tuple[Citation, ...]

    @property
    def is_gap(self) -> bool:
        """Whether this sentence names what the code read doesn't show ("Not shown: ...")."""
        return is_gap(self.text)

    @property
    def is_claim(self) -> bool:
        """Whether this sentence asserts something (and therefore needs a citation)."""
        if self.is_gap or self.text.rstrip().endswith((":", "：")):
            return False
        if self.citations:
            words = re.findall(r"\w+", self.text.casefold())
            return any(
                word not in {"and", "or", "see", "also"} and any(c.isalnum() for c in word)
                for word in words
            )
        return _has_claim_words(self.text)


def is_han_or_kana(ch: str) -> bool:
    """These letters can border other words without intervening spaces."""
    return unicodedata.name(ch, "").startswith(
        (
            "CJK UNIFIED IDEOGRAPH",
            "CJK COMPATIBILITY IDEOGRAPH",
            "HIRAGANA LETTER",
            "KATAKANA LETTER",
        )
    )


def _has_claim_words(text: str) -> bool:
    """Count Han and kana letters individually and keep combining marks with their word."""
    count = 0
    in_word = False
    for ch in text:
        if ch.isalpha() or ch == "_":
            separate = is_han_or_kana(ch)
            if separate or not in_word:
                count += 1
                if count >= _MIN_CLAIM_WORDS:
                    return True
            in_word = not separate
        elif not ch.isdigit() and not unicodedata.category(ch).startswith("M"):
            in_word = False
    return False


_QUOTES = {'"': '"', "“": "”", "„": '“”"', "»": "«»", "（": "）", "「": "」", "『": "』", "«": "»"}


def _inside_quote(prefix: str, remainder: str) -> bool:
    """Ignore quote marks inside code and recognise “ as either opener or closer."""
    closing: list[str] = []
    in_code = False
    for index, char in enumerate(prefix):
        if char == "`":
            in_code = not in_code
        elif not in_code:
            if closing and char in closing[-1]:
                closing.pop()
            elif char == "»" and (
                (index > 0 and prefix[index - 1].isalpha())
                or prefix[index + 1 : index + 2].isspace()
            ):
                continue  # Menu breadcrumb, as in File » Open.
            elif char in _QUOTES:
                closing.append(_QUOTES[char])
    # A lone » can be a menu separator (File »Open), not a Swedish opener.
    if closing == [_QUOTES["»"]] and not any(c in remainder for c in closing[0]):
        return in_code
    return in_code or bool(closing)


_CLOSERS = re.compile(r'[）」』”»«“"]+')
_EMPHASIS = re.compile(r"\*{1,3}")


def _split_line(line: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    for match in _BOUNDARY_RE.finditer(line):
        end = match.end()
        # Only consume a quote if it closes an existing pair. An opening quote
        # may instead start the next sentence with its own citation.
        closer = _CLOSERS.match(line, end)
        if closer and _inside_quote(line[start:end], line[end:]):
            after = line[closer.end() :].lstrip()
            if after.startswith("[") or (match.group() == "。" and closer.group().endswith("）")):
                end = closer.end()
        emphasis = _EMPHASIS.match(line, end)
        if emphasis and emphasis.group() in line[start:end]:
            # An asterisk can also be part of a glob such as src/*.*.
            after = line[emphasis.end() :].lstrip()
            if match.group() not in ".!?" or not after or CITATION_RE.match(after):
                end = emphasis.end()
        if end == match.end() and match.group() in ".!?" and not line[end : end + 1].isspace():
            continue
        candidate = line[start:end]
        if candidate.lower().endswith(_ABBREVIATIONS) or _inside_quote(candidate, line[end:]):
            continue
        pieces.append(candidate.strip())
        start = end
    tail = line[start:].strip()
    if tail:
        pieces.append(tail)
    return [p for p in pieces if p]


_BRACKET_GROUP_RE = re.compile(r"[\[【]([^\[\]【】\n]{1,400})[\]】]")
_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2212"
_CITATION_PART_RE = re.compile(
    rf"^\s*([^\s:：,;]+)\s*[:：]\s*L?(\d+)\s*(?:[-{_DASHES}]\s*L?(\d+))?\s*$"
)


def normalize_citations(text: str) -> str:
    """Rewrite citation variants models produce into canonical ``[path:start-end]`` spans.

    Handles CJK lenticular brackets (``【path:1-5】``, a habit of the gpt-oss models), Unicode
    dashes, ``L``-prefixed line numbers and several citations in one bracket
    (``[a.py:1-2, b.py:9]``). Bracketed text that isn't entirely citations is left untouched.
    """

    def fix(match: re.Match[str]) -> str:
        parts = re.split(r"[,;]", match.group(1))
        spans = [_CITATION_PART_RE.match(part) for part in parts]
        if not all(spans):
            return match.group(0)
        rendered = []
        for span in spans:
            assert span is not None
            path, start, end = span.group(1), span.group(2), span.group(3)
            rendered.append(f"[{path}:{start}-{end}]" if end else f"[{path}:{start}]")
        return " ".join(rendered)

    return _BRACKET_GROUP_RE.sub(fix, text)


def strip_citations(text: str) -> str:
    """Remove citation spans and markdown emphasis, leaving the plain sentence."""
    text = CITATION_RE.sub("", text).replace("`", "").replace("**", "")
    text = re.sub(r"\s+([.,;:!?。！？।॥؟۔｡،؛、，；])", r"\1", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def split_answer(answer_text: str) -> list[AnswerSentence]:
    """Split an answer into sentences, each paired with the citations that support it.

    Fenced code blocks and markdown headings are skipped (they illustrate, they don't claim).
    """
    pieces: list[str] = []
    for line in _FENCE_RE.sub("\n", answer_text).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pieces.extend(_split_line(_LIST_MARKER_RE.sub("", line)))

    merged: list[str] = []
    for piece in pieces:
        leading = _LEADING_CITES_RE.match(piece)
        if leading and merged:
            merged[-1] = f"{merged[-1]} {leading.group(0).strip()}"
            piece = piece[leading.end() :].strip()
        if piece:
            merged.append(piece)

    return [
        AnswerSentence(raw=p, text=strip_citations(p), citations=tuple(parse_citations(p)))
        for p in merged
    ]


@dataclass(frozen=True)
class Citation:
    """A ``[file:start-end]`` span referenced in an answer."""

    file: str
    start: int
    end: int
    symbol: str | None = None


@dataclass
class CitationCheck:
    """The outcome of validating one citation."""

    citation: Citation
    exists: bool
    similarity: float
    reason: str = ""


@dataclass
class ValidationResult:
    """Aggregate validation outcome for an answer."""

    ok: bool
    checks: list[CitationCheck] = field(default_factory=list)
    invalid_citations: list[Citation] = field(default_factory=list)
    reason: str = ""
    out_of_context: list[Citation] = field(default_factory=list)
    uncited_sentences: list[str] = field(default_factory=list)
    uncited_are_trailing: bool = False

    @property
    def only_uncited(self) -> bool:
        """True when every citation is valid and the sole problem is uncited sentences."""
        return bool(self.uncited_sentences) and not (self.invalid_citations or self.out_of_context)

    @property
    def droppable(self) -> bool:
        """True when the only problem is uncited sentences *after* the last cited one.

        Trailing filler ("Overall, this is robust.") can be removed safely; an uncited sentence
        earlier in the answer usually carries context later sentences depend on.
        """
        return self.only_uncited and self.uncited_are_trailing

    def feedback(self) -> str:
        """Explain the problems to the model so a retry can fix them."""
        lines = ["Your previous answer failed the citation check:"]
        for cit in self.invalid_citations:
            lines.append(f"- [{cit.file}:{cit.start}-{cit.end}] does not exist in the repository.")
        for cit in self.out_of_context:
            lines.append(
                f"- [{cit.file}:{cit.start}-{cit.end}] cites lines that are not in the excerpts."
            )
        for sentence in self.uncited_sentences[:5]:
            lines.append(f'- This sentence has no citation: "{sentence}"')
        lines.append(
            "Rewrite the whole answer. End every sentence with a citation in the form "
            "[path:start-end], using the full file path and line numbers shown in the excerpts, "
            "and leave out anything the excerpts don't show."
        )
        return "\n".join(lines)


Span = tuple[str, int, int]


def drop_uncited(answer_text: str, sentences: list[str]) -> str:
    """Remove the given uncited sentences from ``answer_text``, tidying leftover whitespace."""
    for sentence in sentences:
        answer_text = answer_text.replace(sentence, "", 1)
    answer_text = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s*$", "", answer_text, flags=re.M)
    answer_text = re.sub(r"[ \t]{2,}", " ", answer_text)
    return re.sub(r"\n{3,}", "\n\n", answer_text).strip()


def parse_citations(answer_text: str) -> list[Citation]:
    """Extract unique citations from ``answer_text`` in first-seen order."""
    seen: set[tuple[str, int, int]] = set()
    citations: list[Citation] = []
    for match in CITATION_RE.finditer(answer_text):
        file = match.group(1)
        start = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else start
        key = (file, start, end)
        if key not in seen:
            seen.add(key)
            citations.append(Citation(file=file, start=start, end=end))
    return citations


def _tokens(text: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class CitationValidator:
    """Validates that an answer's citations point at real, in-range file spans."""

    def __init__(self, repo_path: str | Path) -> None:
        self.repo_path = Path(repo_path)

    def validate(
        self,
        answer_text: str,
        citations: list[Citation] | None = None,
        allowed_spans: list[Span] | None = None,
        require_every_sentence: bool = True,
    ) -> ValidationResult:
        """Validate ``citations`` (parsed from ``answer_text`` if not supplied).

        Args:
            allowed_spans: ``(file, start, end)`` ranges that were shown to the model. When
                given, a citation must lie inside one of them.
            require_every_sentence: Fail the answer if any claim sentence has no citation.
        """
        if citations is None:
            citations = parse_citations(answer_text)

        if not citations:
            return ValidationResult(
                ok=False, reason="Answer contains no citations; every sentence must cite a span."
            )

        sentences = split_answer(answer_text)
        sentence_for = {(c.file, c.start, c.end): s.text for s in sentences for c in s.citations}
        checks: list[CitationCheck] = []
        invalid: list[Citation] = []
        out_of_context: list[Citation] = []

        for citation in citations:
            lines = self._read_lines(citation.file)
            if lines is None:
                checks.append(
                    CitationCheck(citation, exists=False, similarity=0.0, reason="file not found")
                )
                invalid.append(citation)
                continue
            if not self._range_ok(citation, len(lines)):
                checks.append(
                    CitationCheck(
                        citation,
                        exists=False,
                        similarity=0.0,
                        reason=f"line range {citation.start}-{citation.end} outside "
                        f"file of {len(lines)} lines",
                    )
                )
                invalid.append(citation)
                continue

            snippet = "\n".join(lines[citation.start - 1 : citation.end])
            sentence = sentence_for.get((citation.file, citation.start, citation.end), answer_text)
            similarity = _jaccard(_tokens(snippet), _tokens(sentence))
            if allowed_spans is not None and not self._within(citation, allowed_spans):
                checks.append(
                    CitationCheck(
                        citation,
                        exists=True,
                        similarity=similarity,
                        reason="cites lines that were not shown to the model",
                    )
                )
                out_of_context.append(citation)
                continue
            checks.append(CitationCheck(citation, exists=True, similarity=similarity))

        uncited = (
            [s.raw for s in sentences if s.is_claim and not s.citations]
            if require_every_sentence
            else []
        )
        last_cited = max((i for i, s in enumerate(sentences) if s.citations), default=-1)
        trailing = all(
            i > last_cited for i, s in enumerate(sentences) if s.is_claim and not s.citations
        )
        problems = []
        if invalid:
            problems.append(f"{len(invalid)} citation(s) point to non-existent spans")
        if out_of_context:
            problems.append(f"{len(out_of_context)} citation(s) cite code that wasn't retrieved")
        if uncited:
            problems.append(f"{len(uncited)} sentence(s) have no citation")
        return ValidationResult(
            ok=not problems,
            checks=checks,
            invalid_citations=invalid,
            reason="; ".join(problems),
            out_of_context=out_of_context,
            uncited_sentences=uncited,
            uncited_are_trailing=bool(uncited) and trailing,
        )

    @staticmethod
    def _within(citation: Citation, spans: list[Span]) -> bool:
        return any(
            file == citation.file and start <= citation.start and citation.end <= end
            for file, start, end in spans
        )

    @staticmethod
    def _range_ok(citation: Citation, num_lines: int) -> bool:
        return 1 <= citation.start <= citation.end <= num_lines

    def read_span(self, citation: Citation) -> str:
        """Return the cited lines as text ("" if the span can't be read)."""
        lines = self._read_lines(citation.file)
        if lines is None or not self._range_ok(citation, len(lines)):
            return ""
        return "\n".join(lines[citation.start - 1 : citation.end])

    def _read_lines(self, rel_path: str) -> list[str] | None:
        path = (self.repo_path / rel_path).resolve()
        if not path.is_relative_to(self.repo_path.resolve()):
            return None  # a citation like [../../etc/passwd:1] must never be read
        try:
            return path.read_text(encoding="utf-8", errors="replace").splitlines()
        except (FileNotFoundError, IsADirectoryError, OSError):
            return None
