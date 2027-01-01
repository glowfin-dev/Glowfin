"""Deeply nested files, which generated code can be: they are indexed like any other, and a file
that is still too deep for some step is indexed as plain text instead of stopping the run."""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pytest

from glowfin.config import Config
from glowfin.drift.runner import symbols_from_source
from glowfin.ingestion.chunker import SemanticChunker
from glowfin.ingestion.embedder import CodeEmbedder
from glowfin.ingestion.keywords import query_tokens
from glowfin.ingestion.parser import MAX_DEFINITION_DEPTH, ParsedFile, TreeSitterParser
from glowfin.ingestion.walker import WalkedFile
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.pipeline import IndexingPipeline
from glowfin.storage.symbols import SymbolStore


def _parts(count: int) -> str:
    """``first() + "a" + ... + last()``, a line for each part. The first part is the deepest."""
    return " +\n".join(["first()", *['"a"'] * (count - 2), "last()"])


def _else_ifs(count: int) -> str:
    return "if (x == 0) { first(); }" + "".join(
        f"\nelse if (x == {i}) {{ {'last' if i == count else 'other'}(); }}"
        for i in range(1, count + 1)
    )


def _functions(depth: int) -> str:
    """``depth`` functions, each inside the one before, a line for each brace."""
    opening = "".join(f"function f{i}() {{\n" for i in range(depth))
    return "import a from './a.js';\n" + opening + "leaf();\n" + "}\n" * depth


def _parse(path: str, source: str, language: str) -> ParsedFile:
    return TreeSitterParser().parse_file(path, source, language)


@pytest.mark.parametrize(
    ("path", "language", "template"),
    [
        ("a.js", "javascript", "const s = {};\nfunction after() {{}}\n"),
        ("a.py", "python", "s = ({})\ndef after(): pass\n"),
        ("A.java", "java", "class A {{ String s = {};\nvoid after() {{}} }}\n"),
        ("a.go", "go", "package a\nvar s = {}\nfunc after() {{}}\n"),
        ("a.scala", "scala", "object A {{ val s = {}\ndef after() = 1 }}\n"),
    ],
)
def test_a_string_built_from_a_thousand_parts(path: str, language: str, template: str) -> None:
    source = template.format(_parts(1_000))
    parsed = _parse(path, source, language)
    lines = source.splitlines()
    first = next(n for n, line in enumerate(lines, start=1) if "first()" in line)
    calls = [(r.name, r.line) for r in parsed.references]
    assert calls == [("first", first), ("last", first + 999)]
    after = next(d for d in parsed.walk() if d.name == "after")
    assert "after" in lines[after.start_line - 1]


def test_perl_package_scope_survives_a_deep_expression() -> None:
    expression = _parts(1_000).replace("last()", "finish()")  # last is a Perl keyword
    source = (
        "package Outer;\n"
        "{ package Inner;\n"
        f"my $value = {expression};\n"
        "sub inside {} }\n"
        "sub outside {}\n"
    )
    parsed = _parse("Outer.pm", source, "perl")
    parents = {d.name: d.parent for d in parsed.walk()}
    assert parents["inside"] == "Inner"
    assert parents["outside"] == "Outer"
    assert [r.name for r in parsed.references] == ["first", "finish"]


@pytest.mark.parametrize(
    ("path", "language", "head"),
    [("a.c", "c", "void f(int x) {"), ("a.ts", "typescript", "function f(x: number) {")],
)
def test_a_long_chain_of_else_ifs(path: str, language: str, head: str) -> None:
    parsed = _parse(path, f"{head}\n{_else_ifs(495)}\n}}\n", language)
    assert [(d.name, d.start_line, d.end_line) for d in parsed.definitions] == [("f", 1, 498)]
    calls = [(r.name, r.line) for r in parsed.references]
    assert (len(calls), calls[0], calls[-1]) == (496, ("first", 2), ("last", 497))


def test_a_long_chain_of_calls() -> None:
    source = "app" + "".join(f"\n  .use(a{i})" for i in range(500)) + ";\nfunction after() {}\n"
    parsed = _parse("a.js", source, "javascript")
    assert [d.name for d in parsed.definitions] == ["after"]
    assert [r.name for r in parsed.references] == ["use"] * 500
    # The outermost call is the last one written, so it comes first.
    qualifiers = [r.qualifier for r in parsed.references]
    assert qualifiers[-3:] == ["app.use(a0).use(a1)", "app.use(a0)", "app"]


def test_functions_nested_in_functions() -> None:
    depth = 1_500
    source = "".join(f"function f{i}() {{\n" for i in range(depth)) + "leaf();\n" + "}\n" * depth
    parsed = _parse("a.js", source, "javascript")
    found = list(parsed.walk())
    assert [d.name for d in found] == [f"f{i}" for i in range(depth)]
    assert found[2].parent == "f0.f1"
    assert [(d.start_line, d.end_line) for d in found[-1:]] == [(depth, depth + 2)]

    chunks = SemanticChunker(merge_tokens=0, min_tokens=1).chunk_file(parsed)
    covered = [n for c in chunks for n in range(c.start_line, c.end_line + 1)]
    assert covered == list(range(1, 2 * depth + 2))  # every line once, in order


def test_definitions_nested_past_the_limit_are_read_as_plain_text(
    warnings: pytest.LogCaptureFixture,
) -> None:
    parsed = _parse("a.js", _functions(MAX_DEFINITION_DEPTH), "javascript")
    assert len(list(parsed.walk())) == MAX_DEFINITION_DEPTH
    assert warnings.messages == []

    source = _functions(MAX_DEFINITION_DEPTH + 1)
    assert _parse("a.js", source, "javascript") == ParsedFile(
        "a.js", "javascript", source.splitlines()
    )
    (warning,) = warnings.messages
    assert "a.js" in warning


def test_only_nesting_counts_towards_the_limit(warnings: pytest.LogCaptureFixture) -> None:
    count = MAX_DEFINITION_DEPTH + 1
    side_by_side = "".join(f"function f{i}() {{}}\n" for i in range(count))
    assert len(_parse("a.js", side_by_side, "javascript").definitions) == count
    blocks = "{\n" * count + "function f() {}\n" + "}\n" * count
    assert [d.name for d in _parse("a.js", blocks, "javascript").definitions] == ["f"]
    assert warnings.messages == []


def test_a_long_ocaml_pattern() -> None:
    names = "\n  :: ".join(f"x{i}" for i in range(1_500))
    parsed = _parse("a.ml", f"let f = function\n  | {names} -> x1499 (run 1)\n", "ocaml")
    assert [d.name for d in parsed.definitions] == ["f"]
    assert [r.name for r in parsed.references] == ["run"]  # x1499 is bound by the pattern


# --- the index ------------------------------------------------------------------------------


class _Encoder:
    def encode(self, sentences: list[str], **kwargs: object) -> np.ndarray:
        return np.ones((len(sentences), 4), dtype=np.float32)


@pytest.fixture
def pipeline(tmp_path: Path) -> IndexingPipeline:
    return IndexingPipeline(
        data_dir=tmp_path / "data",
        config=Config(data_dir=tmp_path / "data"),  # type: ignore[call-arg]
        embedder=CodeEmbedder(dimension=4, model=_Encoder()),
    )


@pytest.fixture
def warnings(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> pytest.LogCaptureFixture:
    """What Glowfin warns about (its logger doesn't pass records on by default)."""
    monkeypatch.setattr(logging.getLogger("glowfin"), "propagate", True)
    caplog.set_level(logging.WARNING, logger="glowfin")
    return caplog


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def test_a_deep_file_is_indexed_with_the_rest(
    pipeline: IndexingPipeline, tmp_path: Path, warnings: pytest.LogCaptureFixture
) -> None:
    deep = f"export const s = {_parts(1_000)};\nexport function after() {{ return s; }}\n"
    good = "def good():\n    return 1\n"
    result = pipeline.index(_write(tmp_path / "demo", {"good.py": good, "gen/deep.js": deep}))

    record = pipeline.metadata.get_repo(result.repo_id)
    assert record is not None and (record.status, record.num_files) == ("ready", 2)
    files = {f.path: f.language for f in pipeline.metadata.list_files(result.repo_id)}
    assert files == {"good.py": "python", "gen/deep.js": "javascript"}
    table = SymbolStore(result.repo_id, pipeline.data_dir).load()
    assert {(d.file, d.name) for d in table.defs} == {("good.py", "good"), ("gen/deep.js", "after")}
    assert warnings.messages == []  # parsed in full, not as plain text


def test_a_file_too_deep_to_parse_is_indexed_as_plain_text(
    pipeline: IndexingPipeline,
    tmp_path: Path,
    warnings: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = pipeline.parser.parse_file

    def parse_file(path: str, content: str, language: str) -> ParsedFile:
        if path == "gen/deep.js":
            raise RecursionError("maximum recursion depth exceeded")
        return real(path, content, language)

    monkeypatch.setattr(pipeline.parser, "parse_file", parse_file)
    lines = [f"export const setting_{i} = compute_{i}(1, 2, 3);" for i in range(100)]
    files = {"good.py": "def good():\n    return 1\n", "gen/deep.js": "\n".join(lines) + "\n"}
    result = pipeline.index(_write(tmp_path / "demo", files))

    record = pipeline.metadata.get_repo(result.repo_id)
    assert record is not None and (record.status, record.num_files) == ("ready", 2)
    assert {f.path for f in pipeline.metadata.list_files(result.repo_id)} == set(files)
    (warning,) = warnings.messages
    assert "gen/deep.js" in warning

    store = ChunkStore(result.repo_id, pipeline.data_dir)
    hits = store.search_keywords(query_tokens("setting_70"), top_k=1)
    assert [(c.file_path, c.language, c.category) for c in hits] == [
        ("gen/deep.js", "javascript", "code")
    ]
    assert hits[0].start_line <= 71 <= hits[0].end_line
    assert hits[0].body.splitlines() == lines[hits[0].start_line - 1 : hits[0].end_line]


def test_a_file_past_the_nesting_limit_stays_searchable(
    pipeline: IndexingPipeline, tmp_path: Path, warnings: pytest.LogCaptureFixture
) -> None:
    source = _functions(MAX_DEFINITION_DEPTH + 1)
    files = {"good.py": "def good():\n    return 1\n", "gen/deep.js": source}
    root = _write(tmp_path / "demo", files)
    result = pipeline.index(root)

    record = pipeline.metadata.get_repo(result.repo_id)
    assert record is not None and (record.status, record.num_files) == ("ready", 2)
    table = SymbolStore(result.repo_id, pipeline.data_dir).load()
    assert {(d.file, d.name) for d in table.defs} == {("good.py", "good")}
    (warning,) = warnings.messages
    assert "gen/deep.js" in warning

    store = ChunkStore(result.repo_id, pipeline.data_dir)
    (hit,) = store.search_keywords(query_tokens("f1234"), top_k=1)
    assert (hit.file_path, hit.language) == ("gen/deep.js", "javascript")
    assert "function f1234() {" in hit.body

    # `glowfin drift` parses the code without the index.
    assert {(d.file, d.name) for d in symbols_from_source(root).defs} == {("good.py", "good")}


def test_a_config_file_too_deep_for_its_reader_is_indexed_too(
    pipeline: IndexingPipeline, tmp_path: Path, warnings: pytest.LogCaptureFixture
) -> None:
    deep = "name: app\nvalues:\n" + "  [\n" * 1_000 + "  ]\n" * 1_000
    files = {"good.py": "def good():\n    return 1\n", "pubspec.yaml": deep}
    result = pipeline.index(_write(tmp_path / "demo", files))
    assert {f.path for f in pipeline.metadata.list_files(result.repo_id)} == set(files)
    (warning,) = warnings.messages
    assert "pubspec.yaml" in warning


def test_a_notebook_too_deep_to_read_keeps_its_outputs_out_of_the_index(
    pipeline: IndexingPipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    def parse(walked: WalkedFile) -> ParsedFile:
        raise RecursionError

    monkeypatch.setattr(pipeline, "parse", parse)
    output = '"the output of a cell, which is never indexed: 1, 2, 3, 4"\n'
    chunks, _ = pipeline._index_file(WalkedFile("a.ipynb", "notebook", output))
    assert chunks == []


def test_other_errors_still_stop_the_run(
    pipeline: IndexingPipeline, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def parse(walked: WalkedFile) -> ParsedFile:
        raise ValueError(f"bad {walked.path}")

    monkeypatch.setattr(pipeline, "parse", parse)
    with pytest.raises(ValueError, match=r"bad good\.py"):
        pipeline.index(_write(tmp_path / "demo", {"good.py": "x = 1\n"}))
