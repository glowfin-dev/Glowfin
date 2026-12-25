"""Lightweight extraction of code identifiers from answer sentences."""

from __future__ import annotations

import re

from glowfin.generation.validator import CITATION_RE

_IDENTIFIER_RE = re.compile(
    r"`([^`]+)`|\b([A-Za-z_]*[a-z][A-Z][A-Za-z0-9_]*|[A-Za-z0-9]*_[A-Za-z0-9_]+)\b", re.ASCII
)
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def identifiers(sentence: str) -> set[str]:
    """Code identifiers a sentence names (citation spans are ignored)."""
    found: set[str] = set()
    for match in _IDENTIFIER_RE.finditer(CITATION_RE.sub("", sentence)):
        found.update(_NAME_RE.findall(match.group(1) or match.group(2)))
    return found


def identifier_coverage(sentence: str, premises: list[str]) -> float | None:
    """Share of the sentence's identifiers present in premises (None if it names none)."""
    names = identifiers(sentence)
    if not names:
        return None
    text = "\n".join(premises)
    return sum(1 for name in names if name in text) / len(names)
