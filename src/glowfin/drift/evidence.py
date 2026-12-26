"""The code a documentation statement is checked against.

The LLM can only judge what it is shown, and it is shown little (about 900 tokens per
statement), so what goes in decides whether a statement can be settled at all. Search by
meaning finds the right area of the code; these helpers make sure the lines that decide the
statement are in what is shown:

* **definitions** (:func:`definitions_for`): where the names a statement mentions are defined,
  for names only code would use (``teardown_request``, ``Request.max_form_parts``) or defined just
  once; a plain word (``replace``, ``auto``) would pull in whatever function has that name;
* **anchors** (:func:`anchors_of`): the exact text a statement names, as the code would write it:
  the last part of a qualified name (``~flask.Flask.teardown_request`` -> ``teardown_request``),
  a value (``15d``, ``500_000``), a flag both as written and as most flag libraries declare it
  (``--color`` and ``"color"``) with its value (``--enable-feature=x`` -> ``x``), a route's last
  segment as a router registers it under a prefix (``/api/v1/series`` -> ``"/series"``), a quoted
  message;
* **anchor hits** (:func:`rank_anchor_hits`): code chunks holding the most distinct anchors,
  counting only anchors that are rare in the code (``path`` or ``line`` say nothing), in code
  lines before comments and docstrings (which are documentation too);
* **listed values** (:func:`listed_values`): values a statement names together ("one of
  ``path``, ``line``, ``column`` or ``match``") are each common, but code that holds most of
  them as strings is where the code decides what each means;
* **focus** (:func:`focus`): a long chunk is cut to the lines around its rare anchors and the
  statement's words rather than to its first lines, so a flag table or a long ``main`` keeps the
  line that matters.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from glowfin.drift.judge import documentation_lines
from glowfin.drift.statements import code_spans, span_target
from glowfin.retrieval.router import is_test_path

if TYPE_CHECKING:
    from glowfin.drift.statements import Statement
    from glowfin.ingestion.chunker import IndexChunk
    from glowfin.storage.symbols import SymbolTable

# Definitions that aren't code: documentation headings, configuration keys, build targets.
NON_CODE_KINDS = frozenset({"section", "config", "target", "stage", "cell", "markdown cell"})

# Code in the documentation's own folder builds the docs (plugins, tables for the site): it
# is documentation, not the code the docs describe.
_DOC_TREE_RE = re.compile(r"^(?:docs?|documentation|website)/")

_DOC_SUFFIXES = frozenset({"md", "mdx", "markdown", "rst", "adoc", "asciidoc", "txt"})
_CODE_SUFFIXES = frozenset(
    (
        "py go rs js jsx mjs cjs ts tsx java kt rb php cs c h cc cpp hpp swift scala sh dart m "
        "ml mli"
    ).split()
)
_MIN_DOC_FILES = 5

MAX_ANCHORS = 6
# An anchor found in more chunks than this is common in the code: it doesn't pick a chunk.
COMMON_ANCHOR_HITS = 25

_QUALIFIED_RE = re.compile(r"\.?[A-Za-z_][\w$]*(?:(?:\.|::|#)[A-Za-z_][\w$]*)+")
_CALL_RE = re.compile(r"^([A-Za-z_][\w.:#$]*)\(.*\)$")
_FLAG_RE = re.compile(r"^--?([A-Za-z][\w.-]*)(?:[= ].*)?$")
_ROUTE_RE = re.compile(r"(?:/[\w.{}<>:-]+)*/([A-Za-z][\w.-]*)/?")
_CODE_LIKE_RE = re.compile(r"_|[a-z0-9][A-Z]|\.|::|#|\(\)$")
_QUOTED_RE = re.compile(r"\"([^\"\n]{4,80})\"")
_VALUE_RE = re.compile(r"^[A-Za-z][\w-]{0,30}$")
_RAISES_RE = re.compile(r"\b(?:raise[sd]?|raising|throws?|thrown|throwing)\b", re.IGNORECASE)
_TYPE_NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*$")
MAX_LISTED = 8
# String literals on one line: a name inside one is mentioned (a log message), not used. Single
# quotes only outside Rust, where they also mark lifetimes (`&'a str`).
_DOUBLE_QUOTED_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|`[^`\n]*`')
_SINGLE_QUOTED_RE = re.compile(r"'(?:\\.|[^'\\\n])*'")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][\w$]*")
# A statement about what happens when a setting is left out ("enabled even when the config has no
# `waitForPodsReady` section", "defaults to 30").
_UNSET_RE = re.compile(
    r"\b(?:by default|defaults?\b|defaulted|unset|not set|isn't set|omit(?:ted|s)?|missing|"
    r"absent|even (?:when|if|without)|has no|have no)",
    re.IGNORECASE,
)
_SETTING_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
MAX_SETTING_ANCHORS = 4
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,}")
_STOPWORDS = frozenset(
    "that this with from when then than they them their there these those will would should "
    "could have has been being into only also each such which what where while your other more "
    "most some same just like used uses using does done make makes made must need needs".split()
)


def anchors_of(statement: Statement) -> list[str]:
    """The exact texts that place ``statement`` in the code (see the module docstring)."""
    spans = [span_target(s) for s in statement.code_spans or code_spans(statement.lead)]
    found: list[str] = []
    if _RAISES_RE.search(statement.text):
        # "raises Timeout": where the code raises it says when, the class definition doesn't.
        for span in spans:
            name = re.split(r"\.|::", span.strip().strip("~!:").removesuffix("()"))[-1]
            if _TYPE_NAME_RE.match(name):
                found += [f"raise {name}", f"throw new {name}"]
    for span in spans:
        text = span.strip().strip("'\"").lstrip("~!:").strip()
        call = _CALL_RE.match(text)
        if call:
            text = call.group(1)  # fromJson(Reader, TypeToken) -> fromJson
        flag = _FLAG_RE.match(text)
        if flag and text.startswith("-"):
            name, _, value = text.partition("=")
            found += [name.split(" ", 1)[0], f'"{flag.group(1)}"']
            if len(value.strip("'\"")) >= 3:
                found.append(value.strip("'\""))  # --enable-feature=x: the feature x
            continue
        route = _ROUTE_RE.fullmatch(text)
        if route:
            if text.endswith("/"):
                # A prefix (`/api/`): code registers paths as strings starting with it.
                found += [f'"{text}', f"'{text}", text]
            else:
                found += [text, f'"/{route.group(1)}"']  # registered under a prefix: "/series"
            continue
        if _QUALIFIED_RE.fullmatch(text):
            text = re.split(r"\.|::|#", text)[-1]  # the name itself, however it is reached
        text = text.lstrip(".")
        if 3 <= len(text) <= 80 and "\n" not in text:
            found.append(text)
    found += [m.group(1) for m in _QUOTED_RE.finditer(statement.text)]
    return list(dict.fromkeys(found))[:MAX_ANCHORS]


def setting_anchors(statement: Statement) -> list[str]:
    """Where the code assigns the settings a statement about defaults names
    (``.WaitForPodsReady = ``, ``self.timeout = ``): what happens when a setting is left out is
    decided where it is filled in, often far from where it is read."""
    if not _UNSET_RE.search(statement.text):
        return []
    found: list[str] = []
    for span in statement.code_spans:
        name = re.split(r"\.|::", span_target(span).strip().strip("'\"").removesuffix("()"))[-1]
        if not _SETTING_RE.fullmatch(name):
            continue
        pascal = "".join(p[:1].upper() + p[1:] for p in name.split("_") if p)
        found += [f".{form} = " for form in (name, pascal)]  # Python/JS/Go field, Go export
    return list(dict.fromkeys(found))[:MAX_SETTING_ANCHORS]


def definitions_for(statement: Statement, symbols: SymbolTable) -> list[str]:
    """Chunk ids of the code definitions of the names ``statement`` mentions (the names of the
    sentence it leans on when it names none): names only code would use, defined in at most
    three places, or any name defined in one place. Overloads in one class are one place; a
    qualified name (``Gson.fromJson``) looks in its class first, and a call written with its
    parameter types (``fromJson(Reader, TypeToken)``) picks the overload that takes them."""
    spans = [span_target(s) for s in statement.code_spans or code_spans(statement.lead)]
    ids: list[str] = []
    for span in spans:
        text = span.strip().strip("'\"").lstrip("~!:")
        call = _CALL_RE.match(text)
        params = _WORD_RE.findall(text[call.end(1) :]) if call else []
        text = call.group(1) if call else text.removesuffix("()")
        parts = [p for p in re.split(r"\.|::|#", text) if p]
        if not parts or not parts[-1].isidentifier():
            continue
        defs = [
            d
            for d in symbols.lookup(".".join(parts[-2:]))  # Gson.fromJson: in Gson, else anywhere
            if d.chunk_id and d.kind not in NON_CODE_KINDS and not is_test_path(d.file)
        ]
        places = {(d.file, d.parent) for d in defs}
        code_like = bool(_CODE_LIKE_RE.search(text.lstrip(".")))
        if defs and (len(places) == 1 or (code_like and len(places) <= 3)):
            best = max(defs, key=lambda d: sum(p in d.signature for p in params))
            if best.chunk_id:
                ids.append(best.chunk_id)
    return list(dict.fromkeys(ids))


def listed_values(statement: Statement) -> list[str]:
    """Three or more plain values a statement names together (``{type}`` is one of ``path``,
    ``line``, ``column`` or ``match``), at most :data:`MAX_LISTED`; none if it names fewer."""
    values = [span.strip() for span in statement.code_spans]
    values = [v for v in dict.fromkeys(values) if _VALUE_RE.match(v)][:MAX_LISTED]
    return values if len(values) >= 3 else []


def quoted(value: str) -> tuple[str, str]:
    """``value`` as code writes a string holding it."""
    return f'"{value}"', f"'{value}'"


def doc_folders(files: Iterable[str]) -> frozenset[str]:
    """Top-level folders that hold mostly documentation (mdBook's ``guide/``, a Hugo ``site/``):
    the code in them builds the docs or is an example in them."""
    docs: Counter[str] = Counter()
    code: Counter[str] = Counter()
    for path in files:
        top, sep, rest = path.partition("/")
        if not sep:
            continue
        suffix = rest.rsplit(".", 1)[-1].lower() if "." in rest else ""
        if suffix in _DOC_SUFFIXES:
            docs[top] += 1
        elif suffix in _CODE_SUFFIXES:
            code[top] += 1
    return frozenset(
        t
        for t, n in docs.items()
        # Test folders full of Markdown fixtures stay tests (shown for docs about tests).
        if n >= _MIN_DOC_FILES and n >= code[t] and not is_test_path(f"{t}/x.py")
    )


def is_product_code(
    path: str, about_tests: bool = False, docs: frozenset[str] = frozenset()
) -> bool:
    """Whether code at ``path`` can be evidence: not in the documentation's own folders
    (``docs``, see :func:`doc_folders`), and not a test unless the documentation is about
    tests."""
    return (
        not _DOC_TREE_RE.match(path)
        and path.partition("/")[0] not in docs
        and (about_tests or not is_test_path(path))
    )


def words_of(statement: Statement) -> set[str]:
    """The statement's own words (lowercase, four letters or more, no stopwords)."""
    return {w.lower() for w in _WORD_RE.findall(statement.text)} - _STOPWORDS


def rare_anchors(anchors: Iterable[str], counts: dict[str, int]) -> list[str]:
    """The anchors held by at most :data:`COMMON_ANCHOR_HITS` chunks (``counts``)."""
    return [a for a in anchors if 0 < counts.get(a, 0) <= COMMON_ANCHOR_HITS]


def rank_anchor_hits(
    hits: Sequence[IndexChunk], anchors: Iterable[str], counts: dict[str, int]
) -> list[IndexChunk]:
    """Chunks holding the statement's rare anchors: most distinct anchors in code lines first
    (names counted where the code uses them, not inside its strings: a log message naming a
    type says little about what the code does with it), then in any line, then the shortest
    (where they are most of what the chunk is about). ``counts`` is how many chunks of the code
    hold each anchor."""
    rare = rare_anchors(anchors, counts)

    def key(chunk: IndexChunk) -> tuple[int, int, int, int]:
        code = "\n".join(code_lines(chunk.body.splitlines(), chunk.language))
        used = _without_strings(code, chunk.language)
        return (
            -sum((a in used) if _IDENTIFIER_RE.fullmatch(a) else (a in code) for a in rare),
            -sum(a in code for a in rare),
            -sum(a in chunk.body for a in rare),
            len(chunk.body),
        )

    return sorted((c for c in hits if any(a in c.body for a in rare)), key=key)


def _without_strings(code: str, language: str) -> str:
    code = _DOUBLE_QUOTED_RE.sub('""', code)
    return code if language in {"rust", "ocaml"} else _SINGLE_QUOTED_RE.sub("''", code)


def code_lines(lines: Sequence[str], language: str = "") -> list[str]:
    """``lines`` without comments and docstrings (``#``, ``//``, ``/* */``, triple quotes and, in
    OCaml, ``(* *)``)."""
    flags = documentation_lines(lines, language)
    return [line for line, prose in zip(lines, flags, strict=True) if not prose]


def lines_around(chunk: IndexChunk, line: int, count: int) -> IndexChunk:
    """``chunk`` cut to ``count`` lines with ``line`` (a file line number) near the middle."""
    lines = chunk.body.splitlines()
    if len(lines) <= count:
        return chunk
    at = min(max(line - chunk.start_line - count // 2, 0), len(lines) - count)
    return replace(
        chunk,
        body="\n".join(lines[at : at + count]),
        start_line=chunk.start_line + at,
        end_line=chunk.start_line + at + count - 1,
    )


def focus(chunk: IndexChunk, anchors: Sequence[str], words: set[str], max_lines: int) -> IndexChunk:
    """``chunk`` cut to at most ``max_lines`` lines around what the statement names: its
    (rare) anchors count three times as much as its words. Unchanged when it is short enough
    or holds none of them."""
    lines = chunk.body.splitlines()
    if len(lines) <= max_lines:
        return chunk
    scores = [
        3 * sum(a in line for a in anchors) + sum(w in line.lower() for w in words)
        for line in lines
    ]
    if not any(scores):
        return chunk
    sums = [sum(scores[i : i + max_lines]) for i in range(len(lines) - max_lines + 1)]
    best = max(sums)
    # Of the windows holding the most, the one with its hits nearest the middle.
    hit_lines = [i for i, s in enumerate(scores) if s]
    windows = [i for i, s in enumerate(sums) if s == best]

    def off_centre(start: int) -> float:
        inside = [i for i in hit_lines if start <= i < start + max_lines]
        middle = (inside[0] + inside[-1]) / 2 if inside else start
        return abs(middle - (start + (max_lines - 1) / 2))

    start = min(windows, key=off_centre)
    return replace(
        chunk,
        body="\n".join(lines[start : start + max_lines]),
        start_line=chunk.start_line + start,
        end_line=chunk.start_line + start + max_lines - 1,
    )
