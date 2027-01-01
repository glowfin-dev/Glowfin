"""Semantic chunker.

:class:`SemanticChunker` turns a :class:`~glowfin.ingestion.parser.ParsedFile` into the
:class:`IndexChunk` units that get embedded and searched, following the cAST recipe (split along
the syntax tree, then merge small siblings):

* a definition that fits the token budget becomes one chunk, nested definitions included;
* a definition that doesn't is opened up: its header (signature, docstring, attributes) and each
  nested definition are chunked separately, recursively;
* code between definitions (imports, constants, module docstrings) becomes chunks of its own,
  named after the constants and variables it declares;
* neighbouring small pieces in the same scope are merged up to the budget, so a run of one-line
  helpers or constants is one meaningful chunk instead of several fragments;
* a single definition that is still too big (a long function) is cut into consecutive windows,
  without overlap, each ending at the shallowest statement boundary in the back half of the
  window (never leaving a sliver such as a doc comment on its own); every window after the first
  carries the definition's signature and the first sentence of its doc comment in its header.

Every line of a file lands in exactly one chunk, so no code is embedded twice and an excerpt never
repeats lines another excerpt already shows.

Token counting is approximate by design: a code-aware regex keeps the chunker free of the
embedding model's tokenizer while making consistent size decisions.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from glowfin.ingestion.documents import category
from glowfin.ingestion.keywords import keyword_text
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from glowfin.ingestion.parser import Definition, ParsedFile

logger = get_logger("ingestion.chunker")

# Fixed namespace for deriving stable chunk ids: re-indexing unchanged content yields the same id.
_CHUNK_NAMESPACE = uuid.UUID("5f3c9a1e-2b6d-4e8a-9c47-7a1d0b2f6e30")


def make_chunk_id(file_path: str, start_line: int, body: str) -> str:
    """Deterministically derive a chunk id from its location and content."""
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return str(uuid.uuid5(_CHUNK_NAMESPACE, f"{file_path}|{start_line}|{body_hash}"))


# Splits code into word, number, and single-punctuation tokens: a stable proxy for the
# subword count without loading a model tokenizer.
_TOKEN_RE = re.compile(r"[A-Za-z_]\w*|\d+|[^\s\w]")
_OPENERS = set("([{")
_CLOSERS = set(")]}")


def count_tokens(text: str) -> int:
    """Approximate the token count of ``text`` using a code-aware regex tokenizer."""
    return len(_TOKEN_RE.findall(text))


@dataclass
class IndexChunk:
    """A unit of indexed text with its location, identity and what it defines."""

    file_path: str
    symbol_name: str
    symbol_type: str
    signature: str
    docstring: str
    body: str
    start_line: int
    end_line: int
    language: str
    token_count: int
    chunk_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    part: int = 0  # window index within a definition too big for one chunk (0 if not split)
    part_total: int = 1  # number of windows that definition produced
    parent: str = ""  # qualified name of the enclosing definition, "" at the top level

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.symbol_name}" if self.parent else self.symbol_name

    @property
    def category(self) -> str:
        """``"code"``, ``"docs"`` or ``"config"``."""
        return category(self.language)


def chunk_header(chunk: IndexChunk) -> str:
    """One line placing a chunk in the repository: path, enclosing definition, kind.

    It is embedded and searched with the chunk's code, so a method body is found by its class
    and file name even when neither appears in the body itself.
    """
    if chunk.category == "code":
        where = chunk.qualified_name or "module code"
    else:
        where = chunk.symbol_name or chunk.file_path.rsplit("/", 1)[-1]
    part = f", part {chunk.part + 1} of {chunk.part_total}" if chunk.part_total > 1 else ""
    header = f"{chunk.file_path}: {where} ({chunk.symbol_type}{part})"
    if chunk.part > 0:  # a later window of a long definition lacks its start
        if chunk.signature:
            header += f"\n{chunk.signature}"
        summary = doc_summary(chunk.docstring)
        if summary:
            header += f"\n{summary}"
    return header


_COMMENT_MARK_RE = re.compile(r"^\s*(?:/{2,3}!?|#+|--|\*+/?|/\*+\*?|\(\*+(?=\s)|\"{3}|'{3})\s?")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s")
_SUMMARY_CHARS = 200


def doc_summary(docstring: str) -> str:
    """The first sentence of a doc comment or docstring, without comment markers."""
    text = " ".join(
        stripped
        for line in split_lines(docstring)
        if (stripped := _COMMENT_MARK_RE.sub("", line).strip()) and not stripped.startswith("@")
    )
    first = _SENTENCE_END_RE.split(text, maxsplit=1)[0].strip()
    if len(first) > _SUMMARY_CHARS:
        first = first[:_SUMMARY_CHARS].rsplit(" ", 1)[0] + " ..."
    return first


def search_text(chunk: IndexChunk) -> str:
    """What is embedded and keyword-indexed for a chunk: its header, then its text."""
    return f"{chunk_header(chunk)}\n{chunk.body}"


def name_text(chunk: IndexChunk) -> str:
    stem = chunk.file_path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return keyword_text(f"{stem} {chunk.parent} {chunk.symbol_name}")


@dataclass
class _Piece:
    start: int  # 1-based, inclusive
    end: int
    tokens: int
    name: str = ""
    kind: str = "module"
    signature: str = ""
    docstring: str = ""
    parent: str = ""
    scope: str | None = ""  # pieces merge only within one scope; None never merges
    names: list[str] = field(default_factory=list)
    part: int = 0
    part_total: int = 1


class SemanticChunker:
    """Splits parsed files into chunks along their syntax tree.

    Args:
        max_tokens: Token budget per chunk.
        overlap_tokens: Tokens repeated between consecutive windows of an oversized definition.
        min_tokens: Pieces smaller than this (after merging) are dropped as noise.
        merge_tokens: Pieces smaller than this are merged with their neighbours in the same scope
            (up to ``max_tokens``). ``0`` turns merging off.
        token_counter: Token-counting function (defaults to :func:`count_tokens`).
    """

    def __init__(
        self,
        max_tokens: int = 512,
        overlap_tokens: int = 0,
        min_tokens: int = 8,
        merge_tokens: int = 128,
        token_counter: Callable[[str], int] = count_tokens,
    ) -> None:
        if overlap_tokens >= max_tokens:
            raise ValueError("overlap_tokens must be smaller than max_tokens")
        self.max_tokens = max_tokens
        self.overlap_tokens = overlap_tokens
        self.min_tokens = min_tokens
        self.merge_tokens = merge_tokens
        self._count = token_counter

    def chunk_file(self, parsed: ParsedFile) -> list[IndexChunk]:
        """Chunk one parsed file. Chunks come back in line order and never overlap."""
        lines = parsed.lines
        if not lines:
            return []
        line_tokens = [self._count(line) for line in lines]
        prefix = [0]
        for n in line_tokens:
            prefix.append(prefix[-1] + n)
        walker = _PieceBuilder(self, parsed, line_tokens, prefix)
        pieces = walker.pieces(parsed.definitions, 1, len(lines), owner=None)
        merged = self._merge(pieces, prefix)
        chunks = []
        for piece in merged:
            if piece.tokens < self.min_tokens:
                continue
            chunks.append(self._make(parsed, piece))
        return chunks

    def _merge(self, pieces: list[_Piece], prefix: list[int]) -> list[_Piece]:
        if self.merge_tokens <= 0:
            return pieces
        out: list[_Piece] = []
        for piece in pieces:
            if out:
                last = out[-1]
                span_tokens = prefix[piece.end] - prefix[last.start - 1]
                if (
                    last.scope is not None
                    and piece.scope == last.scope
                    and (last.tokens < self.merge_tokens or piece.tokens < self.merge_tokens)
                    and span_tokens <= self.max_tokens
                ):
                    out[-1] = _combine(last, piece, span_tokens)
                    continue
            out.append(piece)
        return out

    def _make(self, parsed: ParsedFile, piece: _Piece) -> IndexChunk:
        body = "\n".join(parsed.lines[piece.start - 1 : piece.end])
        return IndexChunk(
            file_path=parsed.path,
            symbol_name=piece.name,
            symbol_type=piece.kind,
            signature=piece.signature,
            docstring=piece.docstring,
            body=body,
            start_line=piece.start,
            end_line=piece.end,
            language=parsed.language,
            token_count=piece.tokens,
            chunk_id=make_chunk_id(parsed.path, piece.start, body),
            part=piece.part,
            part_total=piece.part_total,
            parent=piece.parent,
        )


def _shown(names: list[str]) -> str:
    return ", ".join(names[:4]) + (", ..." if len(names) > 4 else "")


def _combine(a: _Piece, b: _Piece, tokens: int) -> _Piece:
    names = a.names + [n for n in b.names if n not in a.names]
    named = [p for p in (a, b) if p.name]
    if len(names) > 1:
        shown = _shown(names)
        kinds = {p.kind for p in named}
        first = named[0]
        return _Piece(
            a.start,
            b.end,
            tokens,
            name=shown,
            kind=kinds.pop() if len(kinds) == 1 else "code",
            signature=first.signature,
            docstring=first.docstring,
            parent=a.parent,
            scope=a.scope,
            names=names,
        )
    keep = named[0] if named else a
    return _Piece(
        a.start,
        b.end,
        tokens,
        name=keep.name,
        kind=keep.kind,
        signature=keep.signature,
        docstring=keep.docstring,
        parent=keep.parent,
        scope=a.scope,
        names=names,
    )


def _by_line(definitions: list[Definition]) -> Iterator[Definition]:
    return iter(sorted(definitions, key=lambda d: d.start_line))


class _PieceBuilder:
    """Walks one file's definitions and produces non-overlapping pieces in line order."""

    def __init__(
        self,
        chunker: SemanticChunker,
        parsed: ParsedFile,
        line_tokens: list[int],
        prefix: list[int],
    ) -> None:
        self.chunker = chunker
        self.parsed = parsed
        self.lines = parsed.lines
        self.line_tokens = line_tokens
        self.prefix = prefix
        self.module_names = sorted(parsed.module_names)
        self.depth = self._depths()

    def tokens(self, start: int, end: int) -> int:
        return self.prefix[end] - self.prefix[start - 1]

    def names_in(self, start: int, end: int) -> list[str]:
        """Top-level constants and variables declared on lines ``start..end``."""
        found: list[str] = []
        for line, name in self.module_names:
            if start <= line <= end and name not in found:
                found.append(name)
        return found

    def pieces(
        self, definitions: list[Definition], start: int, end: int, owner: Definition | None
    ) -> list[_Piece]:
        out: list[_Piece] = []
        # Per scope being cut up: its definitions still to come, the next line, the last line and
        # the definition it is. A stack, not recursion: functions can nest thousands deep.
        stack = [(_by_line(definitions), start, end, owner)]
        while stack:
            rest, cursor, end, owner = stack.pop()
            definition = next(rest, None)
            if definition is None:
                if cursor <= end:
                    out += self.gap(cursor, end, owner)
                continue
            d_start = max(definition.start_line, cursor)
            d_end = min(definition.end_line, end)
            if d_end < d_start:  # overlaps a definition already covered
                stack.append((rest, cursor, end, owner))
                continue
            if d_start > cursor:
                out += self.gap(cursor, d_start - 1, owner)
            stack.append((rest, d_end + 1, end, owner))
            tokens = self.tokens(d_start, d_end)
            if tokens <= self.chunker.max_tokens:
                out.append(
                    _Piece(
                        d_start,
                        d_end,
                        tokens,
                        name=definition.name,
                        kind=definition.kind,
                        signature=definition.signature,
                        docstring=definition.docstring,
                        parent=definition.parent,
                        scope=definition.parent,
                        names=[definition.name],
                    )
                )
            elif definition.children:
                stack.append((_by_line(definition.children), d_start, d_end, definition))
            else:
                out += self.windows(d_start, d_end, definition)
        return out

    def gap(self, start: int, end: int, owner: Definition | None) -> list[_Piece]:
        """Lines outside every child definition: module code, or a container's own header."""
        if not self.parsed.index_gaps:
            return []
        while start <= end and not self.lines[start - 1].strip():
            start += 1
        while end >= start and not self.lines[end - 1].strip():
            end -= 1
        if end < start:
            return []
        if self.tokens(start, end) > self.chunker.max_tokens:
            return self.windows(start, end, owner)
        if owner is None:
            names = self.names_in(start, end)
            return [
                _Piece(
                    start, end, self.tokens(start, end), name=_shown(names), scope="", names=names
                )
            ]
        return [
            _Piece(
                start,
                end,
                self.tokens(start, end),
                name=owner.name,
                kind=owner.kind,
                signature=owner.signature,
                docstring=owner.docstring,
                parent=owner.parent,
                scope=owner.qualified_name,
                names=[owner.name],
            )
        ]

    def windows(self, start: int, end: int, owner: Definition | None) -> list[_Piece]:
        """Consecutive windows over ``start..end``, each ending at the shallowest statement
        boundary (bracket depth) in the back half of the window, the latest on a tie."""
        max_tokens = self.chunker.max_tokens
        spans: list[tuple[int, int]] = []
        s = start
        while s <= end:
            e = s
            running = self.line_tokens[s - 1]
            while e < end and running + self.line_tokens[e] <= max_tokens:
                running += self.line_tokens[e]
                e += 1
            if e < end:
                half = max_tokens // 2
                candidates = [line for line in range(s, e + 1) if self.tokens(s, line) >= half] or [
                    e
                ]
                e = min(reversed(candidates), key=lambda line: self.depth[line])
            spans.append((s, e))
            next_s = e + 1
            if self.chunker.overlap_tokens and e < end:
                back, acc = e, 0
                while back > s and acc < self.chunker.overlap_tokens:
                    acc += self.line_tokens[back - 1]
                    back -= 1
                if back + 1 > s:
                    next_s = back + 1
            s = next_s
        spans = [(a, b) for a, b in spans if self.tokens(a, b) >= self.chunker.min_tokens]
        total = len(spans)
        out = []
        for part, (a, b) in enumerate(spans):
            piece = _Piece(a, b, self.tokens(a, b), scope=None, part=part, part_total=total)
            if owner is not None:
                piece.name, piece.kind = owner.name, owner.kind
                piece.signature, piece.docstring = owner.signature, owner.docstring
                piece.parent, piece.names = owner.parent, [owner.name]
            else:
                piece.names = self.names_in(a, b)
                piece.name = _shown(piece.names)
            out.append(piece)
        return out

    def _depths(self) -> list[int]:
        """``depth[n]``: bracket depth after line ``n`` (1-based), indentation as a tie-break
        for languages without brackets. Lower is a better place to end a window."""
        depth = [0]
        level = 0
        for line in self.lines:
            for ch in line:
                if ch in _OPENERS:
                    level += 1
                elif ch in _CLOSERS:
                    level = max(0, level - 1)
            depth.append(level)
        # Within one bracket depth, a line followed by a less indented one (a block's end) or
        # a blank line closes a statement: weight depth so those win ties.
        out = [0]
        for n in range(1, len(self.lines) + 1):
            following = self.lines[n] if n < len(self.lines) else ""
            indent = len(following) - len(following.lstrip()) if following.strip() else 0
            out.append(depth[n] * 1000 + min(indent, 999))
        return out
