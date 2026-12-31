"""Unit tests for indexing another version of a repository through a shared-clone snapshot."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from glowfin.storage.snapshots import (
    SnapshotError,
    checkout_ref,
    is_snapshot,
    repo_origin,
    snapshot_origin,
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "app.py").write_text("TIMEOUT = 30\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "v1")
    _git(root, "tag", "v1")
    (root / "app.py").write_text("TIMEOUT = 60\n")
    _git(root, "commit", "-qam", "v2")
    return root


def test_snapshot_holds_the_old_version_and_leaves_the_repo_alone(
    repo: Path, tmp_path: Path
) -> None:
    data = tmp_path / "data"
    snapshot, sha = checkout_ref(repo, "v1", data)
    assert (snapshot / "app.py").read_text() == "TIMEOUT = 30\n"
    assert (repo / "app.py").read_text() == "TIMEOUT = 60\n"
    assert len(sha) == 40
    assert is_snapshot(snapshot, data) and not is_snapshot(repo, data)
    again, _ = checkout_ref(repo, "v1", data)
    assert again == snapshot  # the same version reuses the same snapshot


def test_unknown_refs_and_non_repositories_are_explained(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(SnapshotError, match="not a commit"):
        checkout_ref(repo, "no-such-tag", tmp_path / "data")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(SnapshotError, match="not a git repository"):
        checkout_ref(plain, "main", tmp_path / "data")


def test_snapshot_records_origin_remote_or_resolved_folder(repo: Path, tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert repo_origin(repo) == str(repo.resolve())
    snapshot, _ = checkout_ref(repo, "v1", data)
    assert snapshot_origin(snapshot) == str(repo.resolve())

    remote = "https://github.com/ann/api"
    _git(repo, "remote", "add", "origin", remote)
    assert repo_origin(repo) == remote
    snapshot_with_remote, _ = checkout_ref(repo, "v1", data)
    assert snapshot_with_remote == snapshot
    assert snapshot_origin(snapshot_with_remote) == remote


def test_repo_origin_strips_credentials_and_checkout_omits_token(
    repo: Path, tmp_path: Path
) -> None:
    data = tmp_path / "data"
    _git(repo, "remote", "add", "origin", "https://user:secret-token@github.com/ann/api")
    assert repo_origin(repo) == "https://github.com/ann/api"
    snapshot, _ = checkout_ref(repo, "v1", data)
    assert snapshot_origin(snapshot) == "https://github.com/ann/api"
    assert "secret-token" not in (snapshot / ".git" / "config").read_text(encoding="utf-8")

    _git(repo, "remote", "set-url", "origin", "https://user:secret-token@github.com:8443/ann/api")
    assert repo_origin(repo) == "https://github.com:8443/ann/api"


def test_checkout_ref_continues_when_snapshot_config_is_locked(repo: Path, tmp_path: Path) -> None:
    data = tmp_path / "data"
    snapshot, _ = checkout_ref(repo, "v1", data)
    _git(repo, "remote", "add", "origin", "https://github.com/ann/api")
    lock = snapshot / ".git" / "config.lock"
    lock.write_text("", encoding="utf-8")
    try:
        again, _ = checkout_ref(repo, "v1", data)
        assert again == snapshot
    finally:
        lock.unlink(missing_ok=True)
