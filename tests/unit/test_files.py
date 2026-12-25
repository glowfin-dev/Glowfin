"""Tests for opening a repository's files without leaving the repository."""

from __future__ import annotations

from pathlib import Path

import pytest

from glowfin.utils.files import OutsideRepoError, repo_file


def link(path: Path, target: Path | str) -> None:
    try:
        path.symlink_to(target)
    except OSError:  # Windows, without the right to make links
        pytest.skip("symbolic links aren't allowed here")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("token")
    (root / "README.md").write_text("hello")
    (tmp_path / "notes.md").write_text("private")
    (tmp_path / "repo-other").mkdir()
    (tmp_path / "repo-other" / "a.md").write_text("private")
    return root


def test_files_of_the_repository_open(repo: Path) -> None:
    assert repo_file(repo, "README.md").read_text() == "hello"
    link(repo / "AGENTS.md", "README.md")
    assert repo_file(repo, "AGENTS.md") == (repo / "README.md").resolve()


@pytest.mark.parametrize("target", ["../notes.md", "../repo-other/a.md", ".git/config"])
def test_links_out_of_the_repository_are_refused(repo: Path, target: str) -> None:
    link(repo / "docs.md", target)
    with pytest.raises(OutsideRepoError):
        repo_file(repo, "docs.md")


def test_a_linked_folder_and_dots_are_refused(repo: Path) -> None:
    with pytest.raises(OutsideRepoError):
        repo_file(repo, "../notes.md")
    link(repo / "docs", repo.parent / "repo-other")
    with pytest.raises(OutsideRepoError):
        repo_file(repo, "docs/a.md")
