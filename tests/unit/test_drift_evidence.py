"""Tests for drift evidence scoped by a section heading that names a source file."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from glowfin.drift.runner import _heading_file
from glowfin.ingestion.chunker import IndexChunk
from glowfin.storage.chunks import ChunkStore

_FILES = [
    "src/app/generation/scorer.py",
    "src/app/generation/prompt.py",
    "src/app/api/engine.py",
    "src/app/drift/engine.py",
    "README.md",
]


def _state(files: list[str]) -> Any:
    records = [SimpleNamespace(path=p) for p in files]
    return SimpleNamespace(metadata=SimpleNamespace(list_files=lambda repo_id: records))


def _heading(context: str) -> str | None:
    return _heading_file(_state(_FILES), SimpleNamespace(id="r"), context)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        # A bare file name resolves to the one indexed file that ends with it.
        ("Architecture > Generation > scorer.py: Grounding scorer", "src/app/generation/scorer.py"),
        # A full path is taken as it is.
        ("Reference > src/app/api/engine.py", "src/app/api/engine.py"),
        # The nearest heading that names a file wins over an outer one.
        ("Modules > prompt.py > scorer.py", "src/app/generation/scorer.py"),
        # Headings without a file name are skipped on the way out.
        ("Modules > scorer.py > Thresholds", "src/app/generation/scorer.py"),
    ],
)
def test_a_heading_naming_one_file_scopes_the_evidence(context: str, expected: str) -> None:
    assert _heading(context) == expected


@pytest.mark.parametrize(
    "context",
    [
        "Architecture > Generation > Grounding",  # no file named
        "Architecture > engine.py",  # two indexed files end with engine.py
        "Generation > scorer.py and prompt.py",  # a heading naming two files
        "Generation > validator.py",  # not indexed
        "Usage > Run it with python",  # "python" is not a file name
    ],
)
def test_no_scope_when_the_heading_is_not_about_one_file(context: str) -> None:
    assert _heading(context) is None


def test_table_columns_after_the_headings_are_not_read_as_headings() -> None:
    assert _heading("Generation columns: scorer.py | what it does") is None


def _chunk(path: str, start: int) -> IndexChunk:
    return IndexChunk(
        file_path=path,
        symbol_name=f"f{start}",
        symbol_type="function",
        signature=f"def f{start}()",
        docstring="",
        body=f"def f{start}():\n    return {start}\n",
        start_line=start,
        end_line=start + 1,
        language="python",
        token_count=8,
    )


def test_file_chunks_returns_one_files_chunks_in_line_order(tmp_path: Path) -> None:
    store = ChunkStore("repo", tmp_path)
    store.add([_chunk("a.py", 30), _chunk("b.py", 1), _chunk("a.py", 5), _chunk("a.py", 12)])

    assert [c.start_line for c in store.file_chunks("a.py")] == [5, 12, 30]
    assert store.file_chunks("missing.py") == []
    assert ChunkStore("empty", tmp_path).file_chunks("a.py") == []


def test_ocaml_type_variables_do_not_hide_code_anchors() -> None:
    from dataclasses import replace

    from glowfin.drift.evidence import rank_anchor_hits

    code = replace(
        _chunk("code.ml", 1), language="ocaml", body="let compute (a : 'a) timeout (b : 'b) = a"
    )
    message = replace(_chunk("log.ml", 1), language="ocaml", body='let x = "timeout"')
    assert rank_anchor_hits([message, code], ["timeout"], {"timeout": 2}) == [code, message]
