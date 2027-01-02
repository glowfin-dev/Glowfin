"""Integration tests for the indexing pipeline: artefacts, incremental updates, rebuilds.

Builds a tiny repo, runs ``IndexingPipeline`` with a fake embedder (no model download), and checks
what lands on disk and how a re-index after edits behaves.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path

import numpy as np
import pytest

from glowfin.config import Config
from glowfin.ingestion.embedder import CodeEmbedder
from glowfin.ingestion.keywords import query_tokens
from glowfin.retrieval.repomap import RepoMap
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.metadata import MetadataStore
from glowfin.storage.paths import lancedb_path, repomap_path, symbols_db_path
from glowfin.storage.pipeline import IndexingPipeline, IndexProgress, IndexStoppedError
from glowfin.storage.symbols import SymbolStore, SymbolTableError

_DIM = 16


class CountingEncoder:
    """Deterministic encoder mapping text to a vector via its hash; counts what it encodes."""

    def __init__(self) -> None:
        self.encoded: list[str] = []

    def encode(self, sentences: list[str], **kwargs: object) -> np.ndarray:
        self.encoded.extend(sentences)
        rows = []
        for text in sentences:
            digest = hashlib.sha256(text.encode()).digest()
            rows.append(np.frombuffer(digest[:_DIM], dtype=np.uint8).astype(np.float32) / 255.0)
        return np.vstack(rows)


FILES = {
    "auth.py": "def hash_password(pw):\n    return _digest(pw)\n\n\ndef _digest(value):\n"
    "    return value[::-1]\n",
    "router.py": 'def handle_route(path):\n    """Dispatch an incoming route."""\n'
    "    return resolve(path)\n\n\ndef resolve(path):\n    return path.strip('/')\n",
    "models.py": "from auth import hash_password\n\n\n"
    "class User:\n    def __init__(self, name):\n        self.name = name\n\n"
    "    def greet(self):\n        return hash_password(self.name)\n",
    "README.md": "# Demo\n\n## Running the tests\n\nRun `pytest` from the repository root.\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    for rel, content in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


@pytest.fixture
def encoder() -> CountingEncoder:
    return CountingEncoder()


@pytest.fixture
def pipeline(tmp_path: Path, encoder: CountingEncoder) -> IndexingPipeline:
    embedder = CodeEmbedder(dimension=_DIM, model=encoder)
    config = Config(data_dir=tmp_path / "data")  # type: ignore[call-arg]
    return IndexingPipeline(data_dir=tmp_path / "data", config=config, embedder=embedder)


def test_first_index_writes_every_artefact(pipeline: IndexingPipeline, repo: Path) -> None:
    events: list[IndexProgress] = []
    result = pipeline.index(repo, name="demo", on_progress=events.append)
    data = pipeline.data_dir

    assert result.full_rebuild
    assert result.num_files == 4
    assert result.languages == ["python"]
    assert lancedb_path(data, result.repo_id).is_dir()
    assert symbols_db_path(data, result.repo_id).is_file()
    assert RepoMap.load(repomap_path(data, result.repo_id)) is not None
    assert events[0].stage == "scan" and events[-1].stage == "done"
    assert any(e.stage == "embed" and e.total for e in events)

    record = MetadataStore(data).get_repo(result.repo_id)
    assert record is not None and record.status == "ready" and record.index_settings
    assert {f.path for f in MetadataStore(data).list_files(result.repo_id)} == set(FILES)


def test_keyword_search_and_docs_are_indexed(pipeline: IndexingPipeline, repo: Path) -> None:
    result = pipeline.index(repo, name="demo")
    store = ChunkStore(result.repo_id, pipeline.data_dir)
    assert store.has_keyword_index()
    hits = store.search_keywords(query_tokens("where is hashPassword defined"), top_k=3)
    assert hits[0].symbol_name.startswith("hash_password")
    docs = store.search_keywords(query_tokens("running the tests"), top_k=3)
    assert docs[0].file_path == "README.md" and docs[0].category == "docs"


def test_symbols_link_calls_across_files(pipeline: IndexingPipeline, repo: Path) -> None:
    result = pipeline.index(repo, name="demo")
    table = SymbolStore(result.repo_id, pipeline.data_dir).load()
    greet = next(d for d in table.defs if d.name == "greet")
    hashing = next(d for d in table.defs if d.name == "hash_password")
    assert hashing.chunk_id in table.callees(greet.chunk_id)  # type: ignore[arg-type]


def test_unchanged_reindex_does_no_work(
    pipeline: IndexingPipeline, repo: Path, encoder: CountingEncoder
) -> None:
    first = pipeline.index(repo, name="demo")
    encoder.encoded.clear()
    again = pipeline.index(repo)
    assert again.repo_id == first.repo_id  # same path, same repo: no duplicate
    assert not again.full_rebuild
    assert (again.changed_files, again.removed_files, again.embedded_chunks) == (0, 0, 0)
    assert encoder.encoded == []
    assert again.num_chunks == first.num_chunks
    assert len(MetadataStore(pipeline.data_dir).list_repos()) == 1


def test_editing_one_file_reindexes_only_that_file(
    pipeline: IndexingPipeline, repo: Path, encoder: CountingEncoder
) -> None:
    first = pipeline.index(repo, name="demo")
    (repo / "router.py").write_text("def handle_route(path):\n    return route_v2(path)\n")
    (repo / "auth.py").unlink()
    (repo / "billing.py").write_text("def charge(amount):\n    return amount * 100\n")
    encoder.encoded.clear()

    result = pipeline.index(repo)
    assert not result.full_rebuild
    assert (result.changed_files, result.removed_files) == (2, 1)
    assert all("auth.py" not in text for text in encoder.encoded)

    store = ChunkStore(first.repo_id, pipeline.data_dir)
    files = {c.file_path for c in store.search_keywords(["route", "charge", "digest"], top_k=20)}
    assert "auth.py" not in files
    assert {"router.py", "billing.py"} <= files
    bodies = [c.body for c in store.search_keywords(["route"], top_k=20)]
    assert not any("resolve(path)" in body for body in bodies), "old version must be gone"
    assert not SymbolStore(first.repo_id, pipeline.data_dir).load().lookup("hash_password")


def test_changed_chunk_settings_force_a_rebuild(
    pipeline: IndexingPipeline, repo: Path, tmp_path: Path, encoder: CountingEncoder
) -> None:
    pipeline.index(repo, name="demo")
    config = Config(data_dir=tmp_path / "data")  # type: ignore[call-arg]
    config.index.max_chunk_tokens = 256
    resized = IndexingPipeline(
        data_dir=tmp_path / "data",
        config=config,
        embedder=CodeEmbedder(dimension=_DIM, model=encoder),
    )
    assert resized.index(repo).full_rebuild
    assert pipeline.index(repo, full=True).full_rebuild


def test_tests_are_searchable_by_words_but_embedded_only_when_asked(
    tmp_path: Path, repo: Path, encoder: CountingEncoder
) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_auth.py").write_text(
        "def test_hash_password():\n    assert hash_password('a') == 'a'\n", encoding="utf-8"
    )

    def index(embed_tests: bool) -> tuple[ChunkStore, str]:
        config = Config(data_dir=tmp_path / "data")  # type: ignore[call-arg]
        config.index.embed_tests = embed_tests
        embedder = CodeEmbedder(dimension=_DIM, model=encoder)
        pipeline = IndexingPipeline(data_dir=tmp_path / "data", config=config, embedder=embedder)
        result = pipeline.index(repo, name="demo")
        return ChunkStore(result.repo_id, pipeline.data_dir), result.repo_id

    store, repo_id = index(embed_tests=False)
    assert not any("test_hash_password" in text for text in encoder.encoded)
    hits = store.search_keywords(query_tokens("test_hash_password"), top_k=3)
    assert hits and hits[0].file_path == "tests/test_auth.py"  # found by its name
    record = MetadataStore(tmp_path / "data").get_repo(repo_id)
    assert record is not None and record.vectors_pending == 0  # nothing left to wait for
    without = store.vector_count()

    store, _ = index(embed_tests=True)
    assert any("test_hash_password" in text for text in encoder.encoded)
    assert store.vector_count() == without + 1

    store, _ = index(embed_tests=False)  # turned off again: its vectors go
    assert store.vector_count() == without


def _symbols_file(pipeline: IndexingPipeline, repo_id: str) -> Path:
    return symbols_db_path(pipeline.data_dir, repo_id)


def _definitions(pipeline: IndexingPipeline, repo_id: str) -> int:
    return len(SymbolStore(repo_id, pipeline.data_dir).load().defs)


def test_a_full_rebuild_repairs_a_damaged_symbol_table(
    pipeline: IndexingPipeline, repo: Path
) -> None:
    first = pipeline.index(repo)
    expected = _definitions(pipeline, first.repo_id)
    _symbols_file(pipeline, first.repo_id).write_bytes(b"not a database" * 100)

    pipeline.index(repo, full=True)

    assert _definitions(pipeline, first.repo_id) == expected


def test_a_damaged_symbol_table_asks_for_a_full_rebuild(
    pipeline: IndexingPipeline, repo: Path
) -> None:
    first = pipeline.index(repo)
    damaged = b"not a database" * 100
    _symbols_file(pipeline, first.repo_id).write_bytes(damaged)

    with pytest.raises(SymbolTableError, match="glowfin index --full"):
        pipeline.index(repo)

    assert _symbols_file(pipeline, first.repo_id).read_bytes() == damaged


def test_a_missing_symbol_table_is_built_again(pipeline: IndexingPipeline, repo: Path) -> None:
    first = pipeline.index(repo)
    expected = _definitions(pipeline, first.repo_id)
    _symbols_file(pipeline, first.repo_id).unlink()

    again = pipeline.index(repo)

    assert again.full_rebuild
    assert _definitions(pipeline, first.repo_id) == expected


def test_a_stopped_rebuild_of_a_missing_symbol_table_is_finished_next_time(
    pipeline: IndexingPipeline, repo: Path
) -> None:
    first = pipeline.index(repo)
    expected = _definitions(pipeline, first.repo_id)
    _symbols_file(pipeline, first.repo_id).unlink()
    stop = threading.Event()

    def stop_while_parsing(event: IndexProgress) -> None:
        if event.stage == "parse":
            stop.set()

    with pytest.raises(IndexStoppedError):
        pipeline.index(repo, on_progress=stop_while_parsing, stop=stop)
    pipeline.index(repo)

    assert _definitions(pipeline, first.repo_id) == expected


def test_a_locked_symbol_table_is_not_reported_as_damaged(
    pipeline: IndexingPipeline, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = pipeline.index(repo)
    connect = sqlite3.connect
    other = connect(_symbols_file(pipeline, first.repo_id))
    other.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(sqlite3, "connect", lambda path, **kw: connect(path, timeout=0))
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            SymbolStore(first.repo_id, pipeline.data_dir)
    finally:
        other.close()


@pytest.mark.parametrize(
    ("owner", "step"),
    [(ChunkStore, "reset"), (MetadataStore, "clear_files"), (SymbolStore, "reset")],
)
def test_a_full_rebuild_stopped_while_writing_is_finished_next_time(
    pipeline: IndexingPipeline,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: type,
    step: str,
) -> None:
    first = pipeline.index(repo)
    expected = _definitions(pipeline, first.repo_id)

    def stop(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(owner, step, stop)
        with pytest.raises(KeyboardInterrupt):
            pipeline.index(repo, full=True)
    pipeline.index(repo)

    assert _definitions(pipeline, first.repo_id) == expected
