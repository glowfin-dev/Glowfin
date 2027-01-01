"""What earlier runs decided about documentation statements, so later runs build on them.

A run asks the LLM about at most ``max_llm_statements`` statements. Without memory, every run
would ask about the same best-ranked ones and the rest of the documentation would never be
checked. The memo keeps each verdict with the code lines it was judged on:

* a statement whose text and surroundings are unchanged (headings, list item, the sentence it
  leans on, its paragraph), and whose evidence lines read the same in the working tree, keeps
  its verdict with no search and no LLM call;
* so the run's LLM budget goes to statements not checked yet, best first: repeated runs cover
  every checkable statement, and each report carries every verdict known so far;
* an edit to the statement, its paragraph or the code lines it was judged on, another model, a
  new judge or a new way of choosing evidence makes it a new question.

Only the lines shown are watched: code added elsewhere that would settle a statement left
unsettled is not noticed until those lines change (or the cache is cleared).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from glowfin.drift.judge import JUDGE_VERSION
from glowfin.utils.cache import DiskCache
from glowfin.utils.files import repo_file
from glowfin.utils.lines import split_lines

if TYPE_CHECKING:
    from glowfin.drift.judge import Judged
    from glowfin.drift.statements import Statement
    from glowfin.generation.prompt import ContextExcerpt

# Bump when the evidence a statement is judged on is chosen differently: earlier verdicts were
# reached on other code and are asked again.
EVIDENCE_VERSION = 2


@dataclass(frozen=True)
class Remembered:
    """A verdict an earlier run reached, still valid."""

    verdict: str  # "incorrect" | "correct" | "unverifiable"
    reason: str
    file: str | None
    start: int | None
    end: int | None
    excerpt: str | None


class StatementMemo:
    """Verdicts by statement, valid while the code lines they were judged on are unchanged."""

    def __init__(self, cache: DiskCache, model: str, root: Path) -> None:
        self.cache = cache
        self.model = model
        self.root = root
        self._files: dict[str, list[str] | None] = {}

    def recall(self, statement: Statement) -> Remembered | None:
        """The verdict reached on ``statement``, if the code it was judged on is unchanged."""
        raw = self.cache.get(self._key(statement))
        if not isinstance(raw, dict) or not raw.get("evidence"):
            return None
        for path, start, end, digest in raw["evidence"]:
            lines = self._lines(path, start, end)
            if lines is None or _digest(lines) != digest:
                return None  # the code it was judged on changed
        return Remembered(
            verdict=str(raw["verdict"]),
            reason=str(raw.get("reason", "")),
            file=raw.get("file"),
            start=raw.get("start"),
            end=raw.get("end"),
            excerpt=raw.get("excerpt"),
        )

    def remember(
        self,
        statement: Statement,
        excerpts: list[ContextExcerpt],
        judged: Judged,
        excerpt: str | None = None,
    ) -> bool:
        """Keep ``judged`` with the lines of ``excerpts`` (as read from the index, before any
        redaction). Not kept, and False, when those lines aren't what the working tree holds
        (an index older than the checkout): a later run couldn't tell if they changed."""
        evidence: list[list[Any]] = []
        for e in excerpts:
            lines = self._lines(e.file_path, e.start_line, e.end_line)
            if lines is None or [x.rstrip() for x in lines] != [x.rstrip() for x in e.lines]:
                return False
            evidence.append([e.file_path, e.start_line, e.end_line, _digest(lines)])
        if not evidence:
            return False
        self.cache.set(
            self._key(statement),
            {
                "verdict": judged.verdict,
                "reason": judged.reason,
                "file": judged.file,
                "start": judged.start,
                "end": judged.end,
                "excerpt": excerpt,
                "evidence": evidence,
            },
        )
        return True

    def _key(self, s: Statement) -> str:
        where = [s.doc_file, s.context, s.parent, s.lead, s.paragraph, s.text]
        version = f"memo {JUDGE_VERSION}.{EVIDENCE_VERSION}"
        return DiskCache.make_key("\n".join([version, self.model, *where]))

    def _lines(self, path: str, start: int, end: int) -> list[str] | None:
        """Lines ``start``..``end`` of ``path`` in the working tree (None if it can't say)."""
        if path not in self._files:
            try:
                text = repo_file(self.root, path).read_text(encoding="utf-8", errors="replace")
                self._files[path] = split_lines(text)
            except OSError:
                self._files[path] = None
        lines = self._files[path]
        if lines is None or start < 1 or end < start or end > len(lines):
            return None
        return lines[start - 1 : end]


def _digest(lines: list[str]) -> str:
    return hashlib.sha1("\n".join(x.rstrip() for x in lines).encode()).hexdigest()
