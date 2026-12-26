"""The chunk store's exact-text search (real LanceDB, no models)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import git
import pytest

from glowfin.ingestion.chunker import IndexChunk
from glowfin.storage import sources
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.paths import repo_dir
from glowfin.storage.snapshots import snapshots_dir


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


class _FakeMetadata:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_repo(self, repo_id: str) -> None:
        self.deleted.append(repo_id)


def test_failed_clone_is_reported_and_leaves_no_partial_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_clone(url: str, to_path: Path, **kwargs: Any) -> None:
        Path(to_path).mkdir(parents=True)
        (Path(to_path) / "half.pack").write_text("x", encoding="utf-8")
        raise git.GitCommandError("clone", 128, stderr="fatal: could not resolve host")

    monkeypatch.setattr(git.Repo, "clone_from", staticmethod(failing_clone))
    target = tmp_path / "clones" / "repo"
    with pytest.raises(sources.CloneError, match="Clone failed") as info:
        sources.clone_repository("https://example.invalid/repo.git", target)
    assert "could not resolve host" in str(info.value)
    assert not target.exists()


def test_update_of_a_clone_whose_folder_is_gone_reports_why(tmp_path: Path) -> None:
    reason = sources.update_clone(tmp_path / "gone")
    assert reason is not None and "gone" in reason


def test_update_of_a_repository_without_a_remote_reports_why(tmp_path: Path) -> None:
    git.Repo.init(tmp_path / "local")
    assert sources.update_clone(tmp_path / "local") is not None


def test_git_root_of_a_folder_deleted_inside_a_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / "src" / "pkg").mkdir(parents=True)
    assert sources.git_root(checkout / "src" / "pkg") == checkout
    assert sources.git_root(checkout / "src" / "deleted" / "pkg") == checkout


def test_removing_a_repo_whose_snapshot_was_already_deleted(tmp_path: Path) -> None:
    data = tmp_path / "data"
    index = repo_dir(data, "repo-id")
    index.mkdir(parents=True)
    (index / "chunks.lance").write_text("x", encoding="utf-8")
    gone_snapshot = snapshots_dir(data) / "repo-v1"  # never created, as after a manual delete
    metadata = _FakeMetadata()
    sources.remove_repo(metadata, data, SimpleNamespace(id="repo-id", source=str(gone_snapshot)))
    assert metadata.deleted == ["repo-id"]
    assert not index.exists()


def test_removing_a_repo_keeps_the_users_own_folder(tmp_path: Path) -> None:
    data = tmp_path / "data"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "main.py").write_text("print('hi')\n", encoding="utf-8")
    record = SimpleNamespace(id="repo-id", source=str(checkout))
    sources.remove_repo(_FakeMetadata(), data, record)
    assert (checkout / "main.py").exists()


def test_removing_a_repo_deletes_the_clone_glowfin_made(tmp_path: Path) -> None:
    data = tmp_path / "data"
    clone = sources.clone_dir(data, "repo-id")
    (clone / ".git").mkdir(parents=True)
    record = SimpleNamespace(id="repo-id", source=str(clone))
    sources.remove_repo(_FakeMetadata(), data, record)
    assert not clone.exists()


def test_only_glowfin_made_clones_count_as_clones(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert sources.is_clone(sources.clone_dir(data, "repo-id"), data)
    assert not sources.is_clone(tmp_path / "checkout", data)
    assert sources.repo_name_from_url("https://github.com/psf/requests.git") == "requests"
