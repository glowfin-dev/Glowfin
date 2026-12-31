"""Unit tests for the syntax-tree chunker (split along definitions, merge small siblings)."""

from __future__ import annotations

from glowfin.ingestion.chunker import (
    SemanticChunker,
    chunk_header,
    count_tokens,
    doc_summary,
    search_text,
)
from glowfin.ingestion.documents import parse_document
from glowfin.ingestion.parser import TreeSitterParser


def _chunks(source: str, language: str = "python", **kwargs: int) -> list:
    path = {"python": "pkg/mod.py", "go": "a.go", "rust": "src/lib.rs"}[language]
    parsed = TreeSitterParser().parse_file(path, source, language)
    return SemanticChunker(**kwargs).chunk_file(parsed)


def _function(name: str, statements: int) -> str:
    body = "".join(
        f"    value_{i} = compute(arg_{i}, other_{i}) + offset_{i}\n" for i in range(statements)
    )
    return f"def {name}(x):\n{body}    return x\n"


def _assert_disjoint_and_covering(chunks: list, source: str) -> None:
    covered: set[int] = set()
    for chunk in chunks:
        lines = set(range(chunk.start_line, chunk.end_line + 1))
        assert not covered & lines, "chunks must not overlap"
        covered |= lines
    code_lines = {i for i, line in enumerate(source.splitlines(), start=1) if line.strip()}
    assert code_lines <= covered, "every non-blank line belongs to a chunk"


def test_small_definition_is_one_chunk_with_its_name() -> None:
    (chunk,) = _chunks("def add(a, b):\n    '''Add.'''\n    return a + b\n", merge_tokens=0)
    assert (chunk.symbol_name, chunk.symbol_type) == ("add", "function")
    assert chunk.body.startswith("def add")
    assert chunk.token_count == count_tokens(chunk.body)


def test_class_over_budget_splits_into_header_and_methods() -> None:
    source = "class Big:\n    '''Doc.'''\n    LIMIT = 3\n\n" + "".join(
        "    " + line + "\n" for name in ("one", "two") for line in _function(name, 12).splitlines()
    )
    chunks = _chunks(source, max_tokens=200, merge_tokens=0)
    names = [(c.qualified_name, c.symbol_type) for c in chunks]
    assert names == [("Big", "class"), ("Big.one", "method"), ("Big.two", "method")]
    assert "LIMIT = 3" in chunks[0].body
    _assert_disjoint_and_covering(chunks, source)


def test_rust_doc_comment_stays_in_its_methods_chunk() -> None:
    body = "".join(f"        let value_{i} = compute(arg_{i}, other_{i});\n" for i in range(12))
    methods = "".join(
        f"    /// Documents {name}.\n    fn {name}(&self) {{\n{body}    }}\n"
        for name in ("one", "two")
    )
    source = f"struct Big;\n\nimpl Big {{\n{methods}}}\n"
    chunks = {c.qualified_name: c for c in _chunks(source, "rust", max_tokens=200, merge_tokens=0)}
    assert "/// Documents two." in chunks["Big.two"].body
    assert "/// Documents two." not in chunks["Big.one"].body


def test_small_siblings_merge_within_budget() -> None:
    source = "".join(f"def f{i}():\n    return {i}\n\n" for i in range(4))
    merged = _chunks(source, merge_tokens=64)
    assert len(merged) == 1
    assert merged[0].symbol_name == "f0, f1, f2, f3"
    # Unmerged, each one-liner is below the noise floor and would be lost.
    assert _chunks(source, merge_tokens=0) == []
    assert len(_chunks(source, merge_tokens=0, min_tokens=1)) == 4


def test_long_function_becomes_consecutive_windows_without_overlap() -> None:
    source = _function("long", 60)
    assert count_tokens(source) > 200
    chunks = _chunks(source, max_tokens=200)
    assert len(chunks) > 1
    assert [c.part for c in chunks] == list(range(len(chunks)))
    assert all(c.part_total == len(chunks) and c.symbol_name == "long" for c in chunks)
    assert all(c.token_count <= 200 for c in chunks)
    _assert_disjoint_and_covering(chunks, source)


def test_overlap_repeats_lines_when_asked() -> None:
    chunks = _chunks(_function("long", 60), max_tokens=200, overlap_tokens=30)
    assert any(b.start_line <= a.end_line for a, b in zip(chunks, chunks[1:], strict=False))


def test_single_line_longer_than_the_budget_terminates() -> None:
    giant = "ITEMS = [" + ", ".join(f"item_{i}" for i in range(400)) + "]\n"
    chunks = _chunks(giant + "\ndef f():\n    return ITEMS\n", max_tokens=128)
    assert any("item_399" in c.body for c in chunks)


def test_module_code_between_definitions_is_kept() -> None:
    source = '"""Module doc."""\nimport os\n\nTIMEOUT = 30\n\n\n' + _function("f", 30)
    chunks = _chunks(source, max_tokens=200, merge_tokens=0)
    module = chunks[0]
    assert module.symbol_type == "module"
    assert "TIMEOUT = 30" in module.body
    assert module.start_line == 1


def test_notebook_outputs_between_cells_are_not_indexed() -> None:
    content = (
        '{\n "cells": [\n  {\n   "cell_type": "code",\n   "outputs": ["BIG OUTPUT"],\n'
        '   "source": [\n    "x = load()\\n",\n    "print(x)"\n   ]\n  }\n ]\n}\n'
    )
    chunks = SemanticChunker(min_tokens=1).chunk_file(
        parse_document("nb.ipynb", content, "notebook")
    )
    assert len(chunks) == 1
    assert "BIG OUTPUT" not in chunks[0].body
    assert "load()" in chunks[0].body


def test_chunk_ids_are_stable_and_unique() -> None:
    source = "".join(_function(f"f{i}", 3) + "\n\n" for i in range(5))
    first = [c.chunk_id for c in _chunks(source, merge_tokens=0)]
    again = [c.chunk_id for c in _chunks(source, merge_tokens=0)]
    assert first == again
    assert len(set(first)) == len(first)


def test_header_places_the_chunk() -> None:
    source = "class Store:\n" + "".join(
        "    " + line + "\n" for line in _function("save", 40).splitlines()
    )
    chunks = _chunks(source, max_tokens=150, merge_tokens=0)
    later = next(c for c in chunks if c.part > 0)
    header = chunk_header(later)
    assert header.startswith("pkg/mod.py: Store.save (method, part ")
    assert "def save(x)" in header  # a later window repeats the signature it lacks
    assert search_text(later).endswith(later.body)


def test_overlap_must_be_smaller_than_max() -> None:
    import pytest

    with pytest.raises(ValueError):
        SemanticChunker(max_tokens=10, overlap_tokens=10)


GO_LONG = """package q

// PostingsFor assembles one postings list for the matchers. It is used by every querier.
// The result is not sorted by series.
func PostingsFor(ms []string) []int {
{body}
}
"""


def test_a_window_never_holds_just_the_doc_comment() -> None:
    body = "\n".join(
        f"\tif len(ms) > {i} {{\n\t\tout = append(out, lookup(ms[{i}], {i}))\n\t}}"
        for i in range(60)
    )
    chunks = _chunks(GO_LONG.replace("{body}", body), "go", max_tokens=200)
    first, second = chunks[0], chunks[1]
    assert first.start_line == 3 and "func PostingsFor" in first.body
    assert first.token_count >= 100  # at least half the budget
    for chunk in chunks[:-1]:
        assert chunk.body.rstrip().endswith("}")  # cut after a whole statement
    header = chunk_header(second)
    assert "func PostingsFor(ms []string) []int" in header
    assert header.endswith("PostingsFor assembles one postings list for the matchers.")


def test_python_windows_end_where_a_statement_does() -> None:
    body = "\n".join(f"    if x > {i}:\n        y += {i}\n        z.append(y)" for i in range(80))
    chunks = _chunks(f"def f(x):\n    y = 0\n    z = []\n{body}\n    return z\n", max_tokens=150)
    assert len(chunks) > 2
    for chunk in chunks[:-1]:
        assert chunk.body.rstrip().endswith("z.append(y)")


def test_module_code_is_named_after_what_it_declares() -> None:
    source = (
        "package config\n\nvar (\n\tDefaultGlobalConfig = GlobalConfig{\n"
        "\t\tScrapeInterval: 60,\n\t}\n\tDefaultQueueConfig = QueueConfig{MaxShards: 50}\n)\n"
    )
    (chunk,) = _chunks(source, "go")
    assert chunk.symbol_name == "DefaultGlobalConfig, DefaultQueueConfig"
    assert chunk_header(chunk).startswith("a.go: DefaultGlobalConfig, DefaultQueueConfig (module")


def test_doc_summary_is_the_first_sentence_without_markers() -> None:
    assert doc_summary("// Load reads the file. It may fail.\n// More.") == "Load reads the file."
    assert doc_summary('"""Return the user.\n\n    Longer text."""') == "Return the user."
    assert doc_summary("/**\n * Parses flags.\n * @param x the input\n */") == "Parses flags."
    assert doc_summary("# Retry with backoff") == "Retry with backoff"
    assert doc_summary("") == ""
    assert len(doc_summary("// " + "word " * 100)) <= 204


def test_chunk_header_uses_file_basename_for_empty_non_code_symbol() -> None:
    from glowfin.ingestion.chunker import IndexChunk, chunk_header

    chunk = IndexChunk(
        file_path="docs/readme.md",
        symbol_name="",
        symbol_type="section",
        signature="",
        docstring="",
        body="hi",
        start_line=1,
        end_line=1,
        language="markdown",
        token_count=1,
    )
    assert chunk_header(chunk) == "docs/readme.md: readme.md (section)"


def test_chunker_returns_no_chunks_for_empty_file() -> None:
    parsed = TreeSitterParser().parse_file("m.py", "", "python")
    assert SemanticChunker().chunk_file(parsed) == []


def test_small_function_merges_with_trailing_comment() -> None:
    source = "def f():\n    return 1\n# trailing comment\n"
    parsed = TreeSitterParser().parse_file("m.py", source, "python")
    chunks = SemanticChunker(max_tokens=512, merge_tokens=128, min_tokens=1).chunk_file(parsed)
    assert len(chunks) == 1
    assert chunks[0].symbol_name == "f"
    assert "trailing comment" in chunks[0].body


def test_overlapping_definitions_are_skipped() -> None:
    from glowfin.ingestion.parser import Definition, ParsedFile

    parsed = ParsedFile(
        "m.py",
        "python",
        ["a", "b", "c"],
        definitions=[
            Definition("a", "function", 1, 3),
            Definition("b", "function", 2, 3),
        ],
    )
    # Should not raise; the overlapping second definition is skipped.
    SemanticChunker(min_tokens=1).chunk_file(parsed)
