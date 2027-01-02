"""The chunk store's exact-text search (real LanceDB, no models)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from git import GitError

from glowfin.ingestion.chunker import IndexChunk
from glowfin.storage import sources
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.sources import CloneError


def _chunk(path: str, body: str = "def f():\n    return 1\n") -> IndexChunk:
    return IndexChunk(
        file_path=path,
        symbol_name="f",
        symbol_type="function",
        signature="def f()",
        docstring="",
        body=body,
        start_line=1,
        end_line=2,
        language="python",
        token_count=8,
    )


def test_search_literals_finds_exact_text_only(tmp_path: Path) -> None:
    store = ChunkStore("repo", tmp_path)
    routes = _chunk("web.go", 'router.Get("/federate", h.federation)\nrouter.Get("/query", h.q)')
    longer = _chunk("api.go", 'router.Get("/federateX", nil)')
    message = _chunk("msg.py", 'raise TimeoutError("context deadline exceeded: it\'s late")\n# n%')
    store.add([routes, longer, message, _chunk("other.py")])

    def found(*literals: str) -> set[str]:
        return {c.file_path for c in store.search_literals(list(literals))}

    assert found("/federate") == {"web.go", "api.go"}
    assert found('"/federate"') == {"web.go"}
    assert found("deadline exceeded: it's") == {"msg.py"}  # a quote inside the text
    assert found("# n%") == {"msg.py"}  # LIKE's wildcards in the text are matched as text
    assert found("_n%") == set()
    assert found() == set() and ChunkStore("empty", tmp_path).search_literals(["/x"]) == []


def test_a_failed_optimize_rebuilds_the_keyword_index(tmp_path: Path, monkeypatch: Any) -> None:
    """LanceDB can panic merging new rows into a full-text index; the index is built anew."""
    store = ChunkStore("repo", tmp_path)
    store.add([_chunk("a.py", "def send_file():\n    pass\n")])
    table = store._table()
    assert table is not None
    real_optimize = type(table).optimize
    calls: list[str] = []

    def optimize(self: Any, **kwargs: Any) -> None:
        calls.append("optimize")
        if calls.count("optimize") == 1:
            raise RuntimeError("rust future panicked: unknown error")
        real_optimize(self, **kwargs)

    def create_fts_index(self: Any, column: str, **kwargs: Any) -> None:
        calls.append(f"index {column}")
        real_create(self, column, **kwargs)

    real_create = type(table).create_fts_index
    monkeypatch.setattr(type(table), "optimize", optimize)
    monkeypatch.setattr(type(table), "create_fts_index", create_fts_index)
    store.add([_chunk("b.py", "def send_bytes():\n    pass\n")])
    store.optimize()
    assert calls == ["optimize", "index keywords", "index names", "optimize"]
    assert {c.file_path for c in store.search_keywords(["send"])} == {"a.py", "b.py"}


def test_clone_repository_passes_url_and_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, Path]] = []

    def fake_clone(url: str, target: Path) -> None:
        calls.append((url, target))

    monkeypatch.setattr("git.Repo.clone_from", fake_clone)
    target = tmp_path / "clone"
    sources.clone_repository("https://example.com/repo.git", target)
    assert calls == [("https://example.com/repo.git", target)]


def test_clone_repository_cleans_up_failed_clone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "clone"
    target.mkdir()
    (target / "partial.txt").write_text("partial", encoding="utf-8")

    def fail(url: str, path: Path) -> None:
        raise GitError("simulated clone failure")

    monkeypatch.setattr("git.Repo.clone_from", fail)
    with pytest.raises(CloneError, match="Clone failed: simulated clone failure") as exc_info:
        sources.clone_repository("https://example.com/repo.git", target)
    assert not target.exists()
    assert isinstance(exc_info.value.__cause__, GitError)


def test_update_clone_fast_forwards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pulls: list[tuple[Path, dict[str, Any]]] = []

    class FakeRepo:
        def __init__(self, source: Path) -> None:
            self.source = source
            self.remotes = SimpleNamespace(
                origin=SimpleNamespace(pull=lambda **kwargs: pulls.append((source, kwargs)))
            )

        def __enter__(self) -> FakeRepo:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr("git.Repo", FakeRepo)
    assert sources.update_clone(tmp_path) is None
    assert pulls == [(tmp_path, {"ff_only": True})]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            GitError("cannot fast-forward\nfatal: Not possible to fast-forward"),
            "fatal: Not possible to fast-forward",
        ),
        (ValueError(""), "ValueError"),
    ],
)
def test_update_clone_reports_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception, expected: str
) -> None:
    class FakeRepo:
        def __init__(self, source: Path) -> None:
            def pull(**_kwargs: Any) -> None:
                raise error

            self.remotes = SimpleNamespace(origin=SimpleNamespace(pull=pull))

        def __enter__(self) -> FakeRepo:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr("git.Repo", FakeRepo)
    assert sources.update_clone(tmp_path) == expected


def test_update_clone_reports_deleted_source(tmp_path: Path) -> None:
    missing = tmp_path / "moved-or-deleted"
    problem = sources.update_clone(missing)
    assert problem is not None
    assert "moved-or-deleted" in problem
