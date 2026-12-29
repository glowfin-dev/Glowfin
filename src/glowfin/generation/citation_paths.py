"""Keep filenames separate from citation punctuation without changing old answers."""

from __future__ import annotations

import re
from collections.abc import Iterable

# A literal percent alone never requires marking. Keep slices like items[1::2] intact.
_MARKER_ESCAPE = re.compile(r"%(?:5B|5D|20|3A)")


def path_pattern(char: str) -> str:
    """Match a plain path or an escaped path including its extra colon."""
    return rf"(?:(?={char}*{_MARKER_ESCAPE.pattern}){char}+:|{char}+)"


CITATION_PATH = path_pattern(r"[^\[\]\s:]")
CITATION_RE = re.compile(rf"\[({CITATION_PATH}):(\d+)(?:-(\d+))?\]")
_ESCAPES = {char: f"%{ord(char):02X}" for char in "%[] :"}
_UNESCAPE = re.compile("|".join(_ESCAPES.values()))


def encode_path(path: str) -> str:
    """Mark only paths the original citation syntax cannot represent."""
    if not any(char in path for char in "[] :"):
        return path
    return "".join(_ESCAPES.get(char, char) for char in path) + ":"


def decode_path(token: str) -> str:
    """Decode marked paths once. A literal %20 in an old citation stays literal."""
    if not token.endswith(":") or not _MARKER_ESCAPE.search(token):
        return token
    return _UNESCAPE.sub(lambda m: chr(int(m[0][1:], 16)), token[:-1])


def citation_label(match: re.Match[str], path: str) -> str:
    """Keep the original line range and replace only the path and its marker."""
    return match[0].replace(match[1], path, 1)


def display_citations(text: str) -> str:
    """Restore the filenames in text for readers."""
    return CITATION_RE.sub(lambda m: citation_label(m, decode_path(m[1])), text)


def mark_known_paths(text: str, paths: Iterable[str]) -> str:
    """A model may copy a shown path instead of citing the excerpt ID."""
    for path in set(paths):
        if f"[{path}:" not in text:
            continue
        token = encode_path(path)
        if token != path:
            text = re.sub(rf"\[{re.escape(path)}:(?=\d+(?:-\d+)?\])", lambda _: f"[{token}:", text)
    return text
