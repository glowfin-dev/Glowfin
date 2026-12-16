"""The chunk store's exact-text search (real LanceDB, no models)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from glowfin.ingestion.chunker import IndexChunk
from glowfin.storage.chunks import ChunkStore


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


def test_clone_failure_removes_the_partial_clone(tmp_path: Path, monkeypatch: Any) -> None:
    import git

    from glowfin.storage import sources

    target = tmp_path / "clones" / "repo"

    def failing_clone(url: str, to: Path) -> None:
        Path(to).mkdir(parents=True)
        (Path(to) / "half.py").write_text("x", encoding="utf-8")
        raise git.GitError("fatal: network unreachable")

    monkeypatch.setattr(git.Repo, "clone_from", failing_clone)
    with pytest.raises(sources.CloneError, match="Clone failed"):
        sources.clone_repository("https://example.invalid/r.git", target)
    assert not target.exists()


def test_clone_repository_clones_the_url_into_the_target(tmp_path: Path, monkeypatch: Any) -> None:
    import git

    from glowfin.storage import sources

    seen: list[tuple[str, Path]] = []
    monkeypatch.setattr(git.Repo, "clone_from", lambda url, to: seen.append((url, Path(to))))
    sources.clone_repository("https://example.invalid/r.git", tmp_path / "repo")
    assert seen == [("https://example.invalid/r.git", tmp_path / "repo")]


def test_update_of_a_moved_or_deleted_clone_reports_why(tmp_path: Path) -> None:
    from glowfin.storage import sources

    reason = sources.update_clone(tmp_path / "moved-away")  # no git repository here any more
    assert isinstance(reason, str) and reason


def test_update_clone_reports_the_last_line_of_a_failed_pull(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import git

    from glowfin.storage import sources

    class Diverged:
        def __init__(self, path: object) -> None:
            raise git.GitError("warning: noise\nfatal: Not possible to fast-forward")

    monkeypatch.setattr(git, "Repo", Diverged)
    assert sources.update_clone(tmp_path) == "fatal: Not possible to fast-forward"


def test_update_clone_returns_none_after_a_fast_forward(tmp_path: Path, monkeypatch: Any) -> None:
    import git

    from glowfin.storage import sources

    pulls: list[bool] = []

    class Clean:
        def __init__(self, path: object) -> None:
            self.remotes = SimpleNamespace(
                origin=SimpleNamespace(pull=lambda **k: pulls.append(k["ff_only"]))
            )

        def __enter__(self) -> Clean:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(git, "Repo", Clean)
    assert sources.update_clone(tmp_path) is None
    assert pulls == [True]


def test_a_repository_whose_folder_is_gone_can_still_be_removed(tmp_path: Path) -> None:
    from glowfin.storage import sources
    from glowfin.storage.metadata import MetadataStore
    from glowfin.storage.paths import repo_dir

    data_dir = tmp_path / "data"
    gone = tmp_path / "moved-away" / "project"  # the user moved or deleted this folder
    metadata = MetadataStore(data_dir)
    metadata.upsert_repo("r1", "project", str(gone))
    index = repo_dir(data_dir, "r1")
    index.mkdir(parents=True)
    (index / "chunks.lance").write_text("x", encoding="utf-8")

    record = metadata.get_repo("r1")
    assert record is not None
    assert sources.git_root(gone) is None
    assert sources.is_clone(gone, data_dir) is False
    sources.remove_repo(metadata, data_dir, record)

    assert metadata.get_repo("r1") is None
    assert not index.exists()
    assert gone.parent.exists() is False  # nothing was created at the old location
