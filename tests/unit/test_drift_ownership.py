"""Tests for ``glowfin drift`` on a repository that git won't read because another user owns it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from glowfin.cli import app

FIX = "git config --global --add safe.directory"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository whose README names a function that the second commit renamed."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "settings.py").write_text("def load_settings(): pass\n")
    (root / "README.md").write_text("Call `load_settings()` to read the settings.\n")
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    (root / "settings.py").write_text("def read_settings(): pass\n")
    _git(root, "commit", "-qam", "Rename the function")
    return root


@pytest.fixture
def other_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Make git act as if another user owns every repository.

    The machine's own git settings are ignored: GitHub's runners set ``safe.directory = *``,
    which makes git trust every folder.
    """
    empty = tmp_path / "empty.gitconfig"
    empty.touch()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")


def _drift(root: Path, *extra: str) -> Result:
    return CliRunner().invoke(app, ["drift", str(root), "--no-llm", *extra])


def test_ci_fails_and_shows_the_fix(repo: Path, other_owner: None) -> None:
    result = _drift(repo, "--ci")
    assert result.exit_code == 1
    assert FIX in result.stderr


def test_the_report_shows_the_fix(repo: Path, other_owner: None) -> None:
    result = _drift(repo)
    assert result.exit_code == 0
    assert FIX in result.stdout
    assert "Not a git checkout" not in result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="Windows shells don't read single quotes")
def test_the_fix_can_be_pasted_when_the_folder_name_has_a_dollar(
    repo: Path, other_owner: None
) -> None:
    root = repo.rename(repo.with_name("my$HOME"))
    result = _drift(root, "--ci")
    assert result.exit_code == 1
    assert f"{FIX} '{root.as_posix()}'" in result.stderr  # the shell expands $ in double quotes


def test_a_plain_folder_still_passes_ci(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("Call `load_settings()`.\n")
    result = _drift(tmp_path, "--ci")
    assert result.exit_code == 0
    assert "Not a git checkout" in result.stdout
