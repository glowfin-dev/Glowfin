"""MetadataStore migrations, drift-report retention and conversations."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from glowfin.storage.metadata import INDEX_FORMAT_VERSION, DataDirError, MetadataStore

# The schema as shipped before migrations existed (RepoLens 0.1.x).
_V0_SCHEMA = """
CREATE TABLE repos (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', head_sha TEXT,
    num_files INTEGER NOT NULL DEFAULT 0, num_chunks INTEGER NOT NULL DEFAULT 0,
    languages TEXT NOT NULL DEFAULT '[]', error TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE files (
    repo_id TEXT NOT NULL, path TEXT NOT NULL, language TEXT NOT NULL,
    num_chunks INTEGER NOT NULL DEFAULT 0, content_hash TEXT NOT NULL,
    PRIMARY KEY (repo_id, path)
);
INSERT INTO repos VALUES ('r1', 'old', '/src/old', 'ready', NULL, 3, 9, '["python"]', NULL,
                          '2026-09-01T00:00:00', '2026-09-01T00:00:00');
"""


def test_old_database_is_migrated_in_place(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "metadata.db")
    conn.executescript(_V0_SCHEMA)
    conn.close()

    store = MetadataStore(tmp_path)
    repo = store.get_repo("r1")
    assert repo is not None
    assert (repo.name, repo.num_chunks, repo.index_version, repo.embedder) == ("old", 9, 0, None)
    assert repo.meaning_progress() == (9, 9)  # no count of sections to embed: all of them

    store.mark_indexed("r1", "model@rev#onnx/model.onnx")
    repo = store.get_repo("r1")
    assert repo is not None
    assert (repo.index_version, repo.embedder) == (
        INDEX_FORMAT_VERSION,
        "model@rev#onnx/model.onnx",
    )

    MetadataStore(tmp_path)  # opening again must not re-run migrations
    with sqlite3.connect(tmp_path / "metadata.db") as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 6


def test_drift_reports_keep_the_latest(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.upsert_repo("r", "r", "/src/r")
    assert store.latest_drift_report("r") is None
    for i in range(25):
        store.save_drift_report("r", {"run": i})
    assert store.latest_drift_report("r") == {"run": 24}
    with sqlite3.connect(tmp_path / "metadata.db") as check:
        assert check.execute("SELECT COUNT(*) FROM drift_reports").fetchone()[0] == 20


def test_conversations_and_cascade_delete(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.upsert_repo("r", "r", "/src/r")
    store.create_conversation("c1", "r", "first question")
    store.add_message("c1", "user", "first question")
    store.add_message("c1", "assistant", "an answer", {"citations": [{"file": "a.py"}]})

    messages = store.list_messages("c1")
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[1].meta == {"citations": [{"file": "a.py"}]}
    assert [c.id for c in store.list_conversations("r")] == ["c1"]

    store.delete_repo("r")
    assert store.get_conversation("c1") is None
    assert store.list_messages("c1") == []


def test_only_the_first_retry_to_finish_saves_an_answer(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.upsert_repo("r", "r", "/src/r")
    store.create_conversation("c1", "r", "first question")
    question = store.add_message("c1", "user", "first question")

    answer = store.save_retry("c1", question.id, "first to finish", {})
    assert answer is not None
    assert store.save_retry("c1", question.id, "late answer", {}) is None
    assert store.list_messages("c1") == [question, answer]


def test_clones_and_snapshots_follow_a_moved_data_folder(tmp_path: Path) -> None:
    import shutil

    old = tmp_path / "old"
    store = MetadataStore(old)
    for kind in ("clones", "snapshots"):
        (old / kind / f"{kind}-1").mkdir(parents=True)
        store.upsert_repo(kind, kind, str(old / kind / f"{kind}-1"), status="ready")
    store.upsert_repo("mine", "mine", str(tmp_path / "gone"), status="ready")

    new = tmp_path / "new"
    shutil.move(old, new)
    moved = MetadataStore(new)
    assert moved.get_repo("clones").source == str(new / "clones" / "clones-1")  # type: ignore[union-attr]
    assert moved.list_repos()[-1].source  # every record still reads
    snapshot = next(r for r in moved.list_repos() if r.id == "snapshots")
    assert snapshot.source == str(new / "snapshots" / "snapshots-1")
    # A folder of the user's own is never redirected.
    assert moved.get_repo("mine").source == str(tmp_path / "gone")  # type: ignore[union-attr]


def test_a_folder_in_place_of_the_database_is_reported_clearly(tmp_path: Path) -> None:
    (tmp_path / "metadata.db").mkdir()
    with pytest.raises(DataDirError, match="is a folder"):
        MetadataStore(tmp_path)
