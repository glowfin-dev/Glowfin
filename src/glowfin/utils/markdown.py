"""Outside text (a model's, an issue's) in Markdown that is posted under the project's name.

GitHub turns a lot of plain text into links and notifications: Markdown and HTML links, bare
URLs, ``@name``, ``#12``. Removing the patterns one can think of leaves the others, so
:func:`inert` escapes everything outside code and writes the code again in its simplest form.
What this module takes for code is then code for GitHub too, and nothing in the text can end it.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from glowfin.generation.citation_paths import (
    CITATION_RE,
    citation_label,
    decode_path,
    display_citations,
)

Link = Callable[[str, int, int], "str | None"]

_ZERO_WIDTH = "\u200b"
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FENCE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})[ \t]*([\w+#.-]*)[^`]*$")
# A backslash escape, a run of backticks, or anything else.
_INLINE_RE = re.compile(r"\\([!-/:-@\[-`{-~])|(`+)|[^\\`]+|\\")
_ACTIVE_RE = re.compile(r"://|www\.|gh-(?=\d)|#(?=\d)|@|[\\`\[\]<&$|~]", re.I)
# GitHub reads `\\$` as the start of a formula too; a `$` in an element of its own isn't.
_ENTITIES = {"&": "&amp;", "<": "&lt;", "$": "<span>$</span>"}
# Languages a code block may name. GitHub draws some others (mermaid, math, geojson), with links.
_LANGUAGES = frozenset(
    "bash c console cpp csharp css dart diff dockerfile go graphql haskell html http ini java "
    "javascript js json jsx kotlin lua make makefile objc ocaml perl php proto python py r ruby "
    "rust scala sh shell solidity sql swift text toml ts tsx txt typescript xml yaml yml zig".split()
)


def code(text: str, limit: int = 300) -> str:
    """``text`` as inline code, whatever backticks or line breaks it has."""
    text = " ".join(_CONTROL_RE.sub("", text).split())
    text = text[: limit - 1] + "…" if len(text) > limit else text
    return _code_span(text) if text else ""


def inert(text: str, link: Link | None = None) -> str:
    """``text`` as Markdown that keeps its code, emphasis and lists, and can't link to or notify
    anyone. Citations (``[file:1-2]``) become links where ``link`` has one: its only links."""
    lines = _CONTROL_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
    out: list[str] = []
    at = 0
    while at < len(lines):
        fence = _FENCE_RE.match(lines[at])
        if fence is None:
            out.append(_inline(lines[at], link))
            at += 1
            continue
        indent, marks, language = fence.groups()
        closing = re.compile(rf"^[ \t]*{re.escape(marks[0])}{{{len(marks)},}}[ \t]*$")
        end = next((i for i in range(at + 1, len(lines)) if closing.match(lines[i])), len(lines))
        out += _code_block([line.removeprefix(indent) for line in lines[at + 1 : end]], language)
        at = end + 1
    return "\n".join(out)


def without_mentions(text: str) -> str:
    """Our own Markdown (its links stay), with every ``@name`` outside code made harmless."""
    parts = re.split(r"(`+[^`\n]*`+)", text)
    return "".join(
        part if i % 2 else part.replace("@", f"@{_ZERO_WIDTH}") for i, part in enumerate(parts)
    )


def _longest_run(text: str) -> int:
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def _code_span(text: str) -> str:
    marks = "`" * (_longest_run(text) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{marks}{pad}{text}{pad}{marks}"


def _code_block(lines: list[str], language: str) -> list[str]:
    # Never indented: inside a list item, a line with less indentation would end the block.
    marks = "`" * max(3, _longest_run("\n".join(lines)) + 1)
    return [marks + (language if language.lower() in _LANGUAGES else ""), *lines, marks]


def _inline(line: str, link: Link | None) -> str:
    out: list[str] = []
    plain = ""  # text outside code, without its backslash escapes
    at = 0
    while at < len(line):
        token = _INLINE_RE.match(line, at)
        assert token is not None  # the pattern matches any character
        at = token.end()
        escaped, marks = token.groups()
        if marks:
            closing = re.compile(rf"(?<!`)`{{{len(marks)}}}(?!`)").search(line, at)
            if closing is not None and line[at : closing.start()].strip():
                literal = line[at : closing.start()].strip()
                out += [
                    _text(plain, link),
                    _code_span(display_citations(literal) if link else literal),
                ]
                plain = ""
                at = closing.end()
                continue
        plain += escaped or token.group(0)
    return "".join([*out, _text(plain, link)])


def _text(text: str, link: Link | None) -> str:
    out: list[str] = []
    at = 0
    for cited in CITATION_RE.finditer(text) if link else ():
        assert link is not None
        path, start = decode_path(cited.group(1)), int(cited.group(2))
        url = link(path, start, int(cited.group(3) or start))
        label = citation_label(cited, path)
        out.append(_ACTIVE_RE.sub(_escape, text[at : cited.start()]))
        if url:
            out.append(f"[{_ACTIVE_RE.sub(_escape, label[1:-1])}]({url})")
        else:
            out.append(_ACTIVE_RE.sub(_escape, label))
        at = cited.end()
    return "".join([*out, _ACTIVE_RE.sub(_escape, text[at:])])


def _escape(match: re.Match[str]) -> str:
    found = match.group(0)
    if found == "://":
        return f":{_ZERO_WIDTH}//"
    if found.lower() == "www.":
        return f"{found[:-1]}{_ZERO_WIDTH}."
    if found in "@#" or len(found) > 1:
        return found + _ZERO_WIDTH
    return _ENTITIES.get(found) or "\\" + found
