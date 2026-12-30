"""Verified answers, one sentence at a time.

:class:`SentenceStream` sits between the streaming LLM and the user. Text is fed in as it
arrives; each time a sentence is complete it is checked on its own and, if it passes, released
straight away, so the first verified sentence reaches the user long before the answer is done.

For each sentence:

1. excerpt-id citations (``[C2:41-44]``) become ``[path:start-end]`` spans, clamped to the lines
   that were shown and narrowed to the lines that matter (:mod:`glowfin.generation.citations`);
2. a sentence without a citation gets one when its identifiers point at exactly one place;
3. the sentence is validated like a whole answer used to be (files exist, lines exist, lines
   were shown, a claim carries a citation). A sentence that still fails is dropped, with its
   reason, instead of throwing away the answer.

A "Not shown: ..." note, naming the part of the question the excerpts don't cover, claims
nothing about the code, so it needs no citation (any it carries is removed). Notes are held back
and released after the answer's claims, and only if they name something the question asked
(models also write notes like "Not shown: the exact implementation details of `helper`", true of
every answer and so of no use). A reply that is nothing but notes is treated like a not-found
reply, and the notes say what to search for.

Only when *no* claim survives does the caller regenerate. The model's not-found reply is
recognised, including the names it suggests looking for, which drive one follow-up search.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from glowfin.generation.citation_paths import mark_known_paths
from glowfin.generation.citations import repair_uncited, resolve_sentence
from glowfin.generation.identifiers import identifiers
from glowfin.generation.prompt import NOT_FOUND_MARKER
from glowfin.generation.validator import (
    CITATION_RE,
    GAP_PREFIX,
    SENTENCE_ENDS,
    AnswerSentence,
    is_gap,
    normalize_citations,
    parse_citations,
    split_answer,
)
from glowfin.ingestion.keywords import query_tokens

if TYPE_CHECKING:
    from collections.abc import Sequence

    from glowfin.generation.prompt import ContextExcerpt
    from glowfin.generation.validator import Citation, CitationValidator, Span

# The names may follow on the same line or one per line, as a list.
_LOOK_FOR_RE = re.compile(r"look\s*for\s*:\s*(.+)", re.IGNORECASE | re.DOTALL)
_LIST_MARK_RE = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")
# The not-found marker as models sometimes rewrite it: "Not found in codebase.", "**Not found in
# this codebase**", even with a citation after it. A reply that opens this way found nothing.
_NOT_FOUND_RE = re.compile(
    r"^\W*not[\s_]*found[\s_]+in[\s_]+(?:the[\s_]+|this[\s_]+)?code[\s_]*base\b", re.IGNORECASE
)
# An identifier, not a word: has an underscore or an inner capital letter.
_CODE_SHAPED = re.compile(r"_|[a-z0-9][A-Z]")
_LENTICULAR = str.maketrans({"【": "[", "】": "]"})
_BRACKETED = re.compile(r"\s*\[[^\[\]\s]+\]")
_ANY_BRACKETED = re.compile(r"\[[^\[\]]*\]")
# Words that say how deep a note goes, not what it is about: they don't tie a note to the question.
_DEPTH_WORDS = frozenset(
    "implementation implemented implements detail details exact exactly complete full logic "
    "internal internals underlying mechanism specific code function method".split()
)
# Some models (seen with Gemini) mark inline code with a word joiner and a narrow no-break space
# instead of backticks: "\u2060\u202fvalidate\u202f\u2060". Restore the backticks, then drop
# invisible characters and turn no-break spaces into plain ones.
_JOINED_CODE = re.compile(r"\u2060[\u202f\u00a0]?([^\u2060\s]+?)[\u202f\u00a0]?\u2060")
_INVISIBLE = str.maketrans(
    {"\u2060": None, "\u200b": None, "\ufeff": None, "\u202f": " ", "\u00a0": " "}
)


@dataclass
class DroppedSentence:
    text: str
    reason: str


@dataclass
class StreamStats:
    """What it took to verify the answer, for logs and the benchmark."""

    sentences: int = 0
    kept: int = 0
    clamped: int = 0
    narrowed: int = 0
    repaired: int = 0
    unknown_refs: int = 0
    invented: int = 0
    gaps: int = 0


@dataclass
class SentenceStream:
    """Turns streamed model text into verified sentences.

    Args:
        excerpts: The excerpts shown to the model, in prompt order (C1, C2, ...).
        validator: Checks citations against the files on disk.
        allowed_spans: The spans that were shown; citations must fall inside them.
    """

    excerpts: Sequence[ContextExcerpt]
    validator: CitationValidator
    allowed_spans: list[Span]
    question: str = ""  # with it, a note must name something the question asked
    text: str = ""
    kept: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)  # "Not shown" notes, released at the end
    dropped: list[DroppedSentence] = field(default_factory=list)
    stats: StreamStats = field(default_factory=StreamStats)
    cut: bool = False  # an unfinished last sentence was left out
    _done: int = 0  # sentences of `text` already decided

    def feed(self, token: str) -> list[str]:
        """Add streamed text; return the sentences it completed that passed verification."""
        self.text += token
        if self.is_not_found:
            return []
        sentences = self._sentences()
        # The last sentence may still be growing. An unfinished citation can also
        # attach to the preceding sentence, but earlier sentences are ready.
        ready = len(sentences) - 1
        if sentences and (sentences[-1].raw.startswith("[") and "]" not in sentences[-1].raw):
            ready -= 1
        return self._decide([s.raw for s in sentences[self._done : max(ready, 0)]])

    def finish(self, *, truncated: bool = False) -> list[str]:
        """The stream ended: decide the remaining sentences and return those that passed."""
        if self.is_not_found:
            return []
        sentences = self._sentences()
        # A token limit can interrupt even a sentence that already contains a citation.
        if truncated and sentences:
            last = sentences[-1].text.rstrip().rstrip(")］]）」』”’»\"'*")
            if not last.endswith(tuple(SENTENCE_ENDS)):
                sentences.pop()
                self.cut = True
        released = self._decide([s.raw for s in sentences[self._done :]])
        if self.kept:  # notes only accompany an answer; alone they mean "not found"
            notes = [g for g in self.gaps if self._about_the_question(g)]
            for note in self.gaps:
                if note not in notes:
                    self.dropped.append(DroppedSentence(note, "names nothing the question asked"))
            self.gaps = notes
            self.kept += notes
            released += notes
        return released

    @property
    def only_gaps(self) -> bool:
        """The reply had "Not shown" notes but no claim that could be shown."""
        return bool(self.gaps) and not self.kept

    @property
    def missing(self) -> str:
        """What the notes say the excerpts don't show, as search words."""
        return " ".join(g[len(GAP_PREFIX) :].strip(" .") for g in self.gaps)

    @property
    def is_not_found(self) -> bool:
        return bool(_NOT_FOUND_RE.match(self.text)) or (
            NOT_FOUND_MARKER in self.text and not self.kept and len(self.text) < 200
        )

    @property
    def look_for(self) -> list[str]:
        """Names the model suggested looking for when it couldn't answer (at most three)."""
        match = _LOOK_FOR_RE.search(self.text)
        if not match:
            return []
        listed = _ANY_BRACKETED.sub("", match.group(1))  # citations some models add anyway
        names = [_LIST_MARK_RE.sub("", n).strip(" `'\".*") for n in re.split(r"[,;\n]", listed)]
        return [n for n in names if n][:3]

    @property
    def answer(self) -> str:
        return " ".join(self.kept)

    @property
    def citations(self) -> list[Citation]:
        return parse_citations(self.answer)

    def feedback(self) -> str:
        """Tell the model why nothing it wrote could be shown, for a retry."""
        lines = ["None of the sentences in your answer could be verified:"]
        for item in self.dropped[:5]:
            lines.append(f'- "{item.text}": {item.reason}')
        lines.append(
            "Answer again. End every sentence with a citation like [C2:41-44] naming an excerpt "
            "id and line numbers shown in the excerpts, and leave out anything they don't show."
        )
        return "\n".join(lines)

    # --- internals ------------------------------------------------------------------------

    def _about_the_question(self, note: str) -> bool:
        """Whether a note shares a word with the question (always, when the question has no word
        to compare: no question given, or one in a script the keyword tokens don't cover)."""
        asked = _topic_words(self.question)
        return not asked or bool(asked & _topic_words(note[len(GAP_PREFIX) :]))

    def _sentences(self) -> list[AnswerSentence]:
        text = mark_known_paths(self.text, (e.file_path for e in self.excerpts))
        return split_answer(self._clean(text))

    @staticmethod
    def _clean(text: str) -> str:
        text = _JOINED_CODE.sub(r"`\1`", text).translate(_INVISIBLE)
        return normalize_citations(text.translate(_LENTICULAR))

    def _decide(self, raws: list[str]) -> list[str]:
        released: list[str] = []
        for raw in raws:
            self._done += 1
            verified = self._verify(raw)
            if verified is None:
                continue
            if is_gap(verified):
                self.gaps.append(verified)
            else:
                self.kept.append(verified)
                released.append(verified)
        return released

    def _verify(self, raw: str) -> str | None:
        resolution = resolve_sentence(raw, self.excerpts)
        stats = self.stats
        stats.clamped += resolution.clamped
        stats.narrowed += resolution.narrowed
        stats.unknown_refs += len(resolution.unknown_refs)
        pieces = split_answer(resolution.text)
        if pieces and all(p.is_gap for p in pieces):
            stats.gaps += 1
            # No citations, nor bracketed file names standing in for them ("[UserGuide.md]").
            note = _BRACKETED.sub("", CITATION_RE.sub("", resolution.text)).replace("**", "")
            note = re.sub(
                r"\s+([.,;:!?。！？।॥؟۔｡،؛、，；])", r"\1", re.sub(r"\s{2,}", " ", note)
            ).strip()
            # One spelling, so every client recognises the note.
            return GAP_PREFIX + re.split("[:：]", note, maxsplit=1)[1]
        if not any(p.is_claim for p in pieces):
            return None  # a fragment or lead-in ("Here is how:"); nothing to show or check
        stats.sentences += 1
        text = resolution.text
        if not all(p.citations for p in pieces if p.is_claim):
            repaired = repair_uncited(text, self.excerpts)
            if repaired is None:
                self.dropped.append(DroppedSentence(text, "no citation"))
                return None
            text = repaired
            stats.repaired += 1
        result = self.validator.validate(text, allowed_spans=self.allowed_spans)
        if not result.ok:
            self.dropped.append(DroppedSentence(text, result.reason))
            return None
        invented = self._invented_names(text)
        if invented:
            self.dropped.append(
                DroppedSentence(text, f"names {', '.join(invented)}, which the code shown lacks")
            )
            stats.invented += 1
            return None
        stats.kept += 1
        return text

    def _invented_names(self, sentence: str) -> list[str]:
        """Code names in ``sentence`` (snake_case, camelCase, dotted) found in no excerpt.

        Plain words in backticks are left alone; a name shaped like an identifier that appears
        nowhere in what the model was shown can only have come from its memory. The excerpts'
        file paths were shown too: ``test_pprint`` from ``testing/io/test_pprint.py`` is not
        invented.
        """
        shown = "\n".join([e.file_path for e in self.excerpts] + [e.text for e in self.excerpts])
        return sorted(
            name
            for name in identifiers(sentence)
            if _CODE_SHAPED.search(name) and name not in shown
        )


def _topic_words(text: str) -> set[str]:
    """Content words of ``text`` as rough stems ("routing" and "route" both give "rout"), depth
    words left out."""
    words = set()
    for word in query_tokens(text):
        if len(word) < 3 or word in _DEPTH_WORDS:
            continue
        for ending in ("ing", "ed", "es", "s", "e"):
            if word.endswith(ending) and len(word) - len(ending) >= 3:
                word = word[: -len(ending)]
                break
        words.add(word[:5])
    return words
