"""Code tours: choosing and ordering stops, checking the notes, and the export formats."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from glowfin.explore.tours import (
    Stop,
    Tour,
    TourStep,
    annotate,
    choose_stops,
    reading_order,
    retarget,
    split_blocks,
    stop_excerpt,
    stop_lines,
)
from glowfin.generation.scorer import GroundingScorer
from glowfin.generation.validator import CitationValidator
from glowfin.ingestion.chunker import IndexChunk, SemanticChunker
from glowfin.ingestion.parser import TreeSitterParser
from glowfin.storage.pipeline import file_symbols
from glowfin.storage.symbols import DefRow, RefRow, SymbolStore, SymbolTable
from tests.e2e.conftest import FakeNLI
from tests.unit.test_diagrams import FILES


@pytest.fixture
def indexed(tmp_path: Path) -> tuple[SymbolTable, dict[str, IndexChunk], Path]:
    root = tmp_path / "repo"
    parser, chunker = TreeSitterParser(), SemanticChunker(merge_tokens=0, min_tokens=1)
    store = SymbolStore("repo", tmp_path / "data")
    facts, chunks = [], {}
    for path, source in FILES.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(source, encoding="utf-8")
        parsed = parser.parse_file(path, source, "python")
        file_chunks = chunker.chunk_file(parsed)
        facts.append(file_symbols(parsed, file_chunks))
        chunks.update({c.qualified_name: c for c in file_chunks if c.symbol_name})
    store.replace_files(facts)
    return store.load(), chunks, root


def test_stops_are_code_definitions_without_tests_or_overlaps(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    table, chunks, _ = indexed
    # A chunk the symbol table doesn't know, inside the Store class (lines 2-3).
    method = replace(
        chunks["Store"],
        chunk_id="elsewhere",
        symbol_name="fetch",
        parent="Store",
        symbol_type="method",
        start_line=2,
        end_line=3,
    )
    ranked = [chunks["test_serve"], chunks["Store"], method, chunks["helper"]]
    stops = choose_stops(ranked, table, limit=5)
    assert [s.name for s in stops] == ["Store", "helper"]  # no test, no overlap
    # The class chunk holds Store, Store.fetch and Store._read: the stop is the whole class.
    assert (stops[0].kind, stops[0].start, stops[0].end) == ("class", 1, 6)
    assert len(choose_stops(ranked, table, limit=1)) == 1


def test_a_split_definition_is_one_stop_and_inline_test_modules_are_left_out(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    table, chunks, _ = indexed
    # Two later parts of `serve` (lines 4-7), split across chunks the symbol table doesn't
    # link to a definition, and a Rust-style `mod tests` function in a code file.
    parts = [
        replace(
            chunks["serve"],
            chunk_id=f"part{n}",
            start_line=n + 4,
            end_line=n + 4,
            part=n,
            part_total=3,
        )
        for n in (1, 2)
    ]
    inline_test = replace(
        chunks["helper"], chunk_id="inline", symbol_name="helper_works", parent="tests"
    )
    stops = choose_stops([*parts, inline_test, chunks["helper"]], table, limit=5)
    assert [(s.name, s.start, s.end) for s in stops] == [("serve", 4, 7), ("helper", 1, 2)]


def test_reading_order_puts_callers_first_and_follows_the_thread(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    table, chunks, _ = indexed
    ranked = [chunks[n] for n in ("helper", "Store", "serve", "main")]
    stops = reading_order(choose_stops(ranked, table, limit=4), table)
    order = [s.name for s in stops]
    # main calls serve, which calls helper and Store.
    assert order[:2] == ["main", "serve"]
    assert order[2:] == ["helper", "Store"]  # then by search rank


def test_reading_order_puts_a_constructor_before_the_type_it_builds() -> None:
    go = "scrape/scrape.go"
    table = SymbolTable(
        [
            DefRow(go, "newScrapeLoop", "", "function", 1, 5, None),
            DefRow(go, "checkAddError", "scrapeLoop", "method", 10, 15, None),
            DefRow(go, "append", "scrapeLoopAppender", "method", 20, 30, None),
        ],
        [RefRow(go, None, "checkAddError", "sl", 25)],
        [],
    )

    def stop(name: str, kind: str, start: int, end: int) -> Stop:
        return Stop(go, start, end, name, kind, "go")

    ranked = [
        stop("scrapeLoopAppender.append", "method", 20, 30),
        stop("scrapeLoop.checkAddError", "method", 10, 15),
        stop("newScrapeLoop", "function", 1, 5),
    ]
    order = [s.name for s in reading_order(ranked, table)]
    assert order == ["newScrapeLoop", "scrapeLoopAppender.append", "scrapeLoop.checkAddError"]


def test_overloads_are_one_stop_at_the_one_doing_the_work() -> None:
    java = "src/Gson.java"
    table = SymbolTable(
        [
            DefRow(java, "toJson", "Gson", "method", 1, 3, None),
            DefRow(java, "toJson", "Gson", "method", 5, 7, None),
            DefRow(java, "toJson", "Gson", "method", 9, 14, None),
            DefRow("src/Writer.java", "newWriter", "Writer", "method", 1, 3, None),
            DefRow("src/Writer.java", "writeValue", "Writer", "method", 5, 7, None),
        ],
        [
            RefRow(java, None, "toJson", "", 2),  # each overload hands over to the next
            RefRow(java, None, "toJson", "", 6),
            RefRow(java, None, "newWriter", "writer", 10),  # the last one does the work
            RefRow(java, None, "writeValue", "writer", 11),
        ],
        [],
    )
    chunks = [
        IndexChunk(
            chunk_id=f"c{start}",
            file_path=java,
            language="java",
            symbol_name="toJson",
            symbol_type="method",
            parent="Gson",
            start_line=start,
            end_line=end,
            body="",
            signature="",
            docstring="",
            token_count=1,
        )
        for start, end in ((1, 3), (5, 7))
    ]
    stops = choose_stops(chunks, table, limit=4)
    assert [(s.name, s.start, s.end) for s in stops] == [("Gson.toJson", 9, 14)]


def test_stop_lines_read_the_definition_head_from_the_file(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    table, chunks, root = indexed
    stops = choose_stops([chunks["serve"]], table, limit=1)
    (lines,) = stop_lines(root, stops)
    assert lines[0] == "def serve(key):"
    excerpt = stop_excerpt(stops[0], lines)
    assert excerpt.span == ("app/service.py", 4, 7)


def test_split_blocks_merges_repeated_headings() -> None:
    reply = (
        "### Overview\nIt starts here [C1:1-2].\n\n### C1\n### C1\nFirst [C1:1-2].\n### C2:\nSKIP"
    )
    blocks = split_blocks(reply)
    assert blocks == {"overview": "It starts here [C1:1-2].", "C1": "First [C1:1-2].", "C2": "SKIP"}


def test_retarget_points_another_stops_id_at_the_lines_of_this_one(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    table, chunks, root = indexed
    stops = choose_stops([chunks["main"], chunks["serve"]], table, limit=2)
    excerpts = [
        stop_excerpt(s, lines) for s, lines in zip(stops, stop_lines(root, stops), strict=True)
    ]
    # Under C2 (serve, lines 4-7) the model wrote C1 with serve's lines.
    assert retarget("Calls `helper` [C1:6].", 1, excerpts) == "Calls `helper` [C2:6]."
    # Lines that exist in C1 are left alone.
    assert retarget("Calls `serve` [C1:4].", 1, excerpts) == "Calls `serve` [C1:4]."
    # Lines with no stop id at all ([C5-6]) are this stop's when it has them.
    assert retarget("Calls `helper` [C5-6].", 1, excerpts) == "Calls `helper` [C2:5-6]."
    assert retarget("Calls `helper` [C50-60].", 1, excerpts) == "Calls `helper` [C50-60]."


def _tour(indexed: tuple[SymbolTable, dict[str, IndexChunk], Path]) -> tuple[Tour, list, Path]:
    table, chunks, root = indexed
    stops = choose_stops([chunks["main"], chunks["serve"], chunks["helper"]], table, limit=3)
    code = stop_lines(root, stops)
    excerpts = [stop_excerpt(s, lines) for s, lines in zip(stops, code, strict=True)]
    steps = [
        TourStep(s.file, s.start, s.end, s.name, s.kind, s.language, lines=lines)
        for s, lines in zip(stops, code, strict=True)
    ]
    return Tour("serving a key", "demo", "abc1234def", steps), excerpts, root


def test_annotate_keeps_verified_notes_and_drops_skipped_stops(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    tour, excerpts, root = _tour(indexed)
    reply = (
        "### Overview\n`main` calls `serve` twice [C1:4-5].\n"
        "### C1\n`main` calls `serve` with `a` and `b` [C1:4-5].\n"
        "### C2\n`serve` calls `helper` with the `key` [C2:6]. It uses `made_up_name` [C2:7].\n"
        "### C3\nSKIP\n"
    )
    annotate(tour, reply, excerpts, CitationValidator(root), GroundingScorer(model=FakeNLI()))
    assert [s.symbol for s in tour.steps] == ["main", "serve"]  # C3 was skipped
    assert tour.steps[0].note == "`main` calls `serve` with `a` and `b` [app/main.py:4-5]."
    assert tour.steps[1].note == "`serve` calls `helper` with the `key` [app/service.py:6]."
    assert tour.steps[1].checks[0]["label"] in {"verified", "weak"}
    assert tour.overview.startswith("`main` calls `serve` twice [app/main.py:4-5]")
    assert tour.dropped == 1  # the invented name
    assert tour.written


def test_codetour_and_markdown_exports(
    indexed: tuple[SymbolTable, dict[str, IndexChunk], Path],
) -> None:
    tour, _, _ = _tour(indexed)
    tour.steps[0].note = "`main` calls `serve` [app/main.py:4-5]."
    tour.steps[2].summary = "Returns its argument."
    codetour = tour.to_codetour()
    assert codetour["$schema"] == "https://aka.ms/codetour-schema"
    assert codetour["ref"] == "abc1234def"
    first = codetour["steps"][0]
    assert first["file"] == "app/main.py" and first["line"] == 3
    assert first["selection"]["end"]["line"] == 5
    assert first["description"].endswith("`main` calls `serve` (lines 4-5).")
    json.dumps(codetour)  # serialisable as a .tour file

    markdown = tour.to_markdown(lambda path, start, end: f"https://x/{path}#L{start}-L{end}")
    assert markdown.startswith("# Tour: serving a key\n")
    assert "## 1. `main` (function)" in markdown
    assert "[app/main.py:4-5](https://x/app/main.py#L4-L5)" in markdown
    assert "> Returns its argument." in markdown
    assert "```python\ndef main():" in markdown


def test_stop_summaries_are_the_docstrings_first_sentence() -> None:
    from glowfin.explore.tours import _first_line

    javadoc = (
        "/**\n   * Writes {@code src} to a JSON writer, one field of the\n   * object at a time."
        " Fields are visited in order.\n   *\n   * @param src the object\n   */"
    )
    assert _first_line(javadoc) == "Writes src to a JSON writer, one field of the object at a time."
    assert _first_line('"""Dispatch the request.\n\n    .. versionadded:: 0.7\n    """') == (
        "Dispatch the request."
    )
    assert _first_line("// newScrapeLoop constructs new scrapeLoop.") == (
        "newScrapeLoop constructs new scrapeLoop."
    )
    assert _first_line("") == ""


def test_stop_lines_count_only_newlines(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\x0cstill line one\ndef run():\n    return 1\n")
    stop = Stop("a.py", 2, 3, "run", "function", "python")
    assert stop_lines(tmp_path, [stop]) == [["def run():", "    return 1"]]
