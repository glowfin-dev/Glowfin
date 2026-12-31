"""Unit tests for repository file discovery (git-aware) and the minified-file filter."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from git import GitError

from glowfin.ingestion import walker
from glowfin.ingestion.walker import GitWalker

_MINIFIED = "var a=1;" * 400  # one 3,200-character line, like a bundled JS asset


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    _write(tmp_path, ".gitignore", "build/\n*.secret.py\n")
    _write(tmp_path, "app/main.py", "def main():\n    return 1\n")
    _write(tmp_path, "app/new_module.py", "def fresh():\n    return 2\n")  # untracked
    _write(tmp_path, "build/out.py", "def generated():\n    return 3\n")  # gitignored
    _write(tmp_path, "app/keys.secret.py", "KEY = 'x'\n")  # gitignored by pattern
    _write(tmp_path, "static/assets/index-abc123.js", _MINIFIED)  # tracked but minified
    _write(tmp_path, "README.md", "# Demo\nThe main function returns 1.\n")
    _write(tmp_path, "CHANGELOG.md", "## 1.0\n- Added main.\n")
    _write(tmp_path, ".github/PULL_REQUEST_TEMPLATE.md", "## What changed?\n")
    git = ["git", "-C", str(tmp_path), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run(
        [
            *git,
            "add",
            ".gitignore",
            "app/main.py",
            "static",
            "README.md",
            "CHANGELOG.md",
            ".github",
        ],
        check=True,
    )
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    return tmp_path


def test_walker_honours_gitignore_and_includes_untracked_files(git_repo: Path) -> None:
    paths = {f.path for f in GitWalker(git_repo, include_docs=False).walk()}
    assert paths == {"app/main.py", "app/new_module.py"}


def test_a_folder_inside_a_checkout_keeps_the_checkouts_gitignore(git_repo: Path) -> None:
    _write(git_repo, "app/build/out.py", "def generated():\n    return 3\n")  # gitignored above
    paths = {f.path for f in GitWalker(git_repo / "app", include_docs=False).walk()}
    assert paths == {"main.py", "new_module.py"}


@pytest.fixture
def other_owner(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Make git act as if another user owns every repository, so it refuses to read them.

    The machine's own git settings are left out: GitHub's runners trust every folder in theirs.
    """
    empty = tmp_path_factory.mktemp("git-config") / "empty"
    empty.touch()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")


def _git_refuses(root: Path) -> bool:
    done = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True)
    return b"safe.directory" in done.stderr


@pytest.mark.parametrize("folder", [".", "app"])
def test_ignored_files_stay_out_when_git_refuses_the_checkout(
    git_repo: Path, folder: str, request: pytest.FixtureRequest
) -> None:
    _write(git_repo, "app/.gitignore", "local/\n!kept.secret.py\n")
    _write(git_repo, "app/local/settings.py", "PASSWORD = 'x'\n")  # ignored by the nested file
    _write(git_repo, "app/kept.secret.py", "KEPT = 1\n")  # and this one brought back by it
    _write(git_repo, "app/scratch.py", "SCRATCH = 1\n")
    _write(git_repo, ".git/info/exclude", "scratch.py\n")
    trusted = {f.path for f in GitWalker(git_repo / folder).walk()}
    request.getfixturevalue("other_owner")
    assert _git_refuses(git_repo)
    refused = {f.path for f in GitWalker(git_repo / folder).walk()}
    assert refused == trusted
    names = {path.rpartition("/")[2] for path in refused}
    assert {"main.py", "new_module.py", "kept.secret.py"} <= names
    assert not {"out.py", "keys.secret.py", "settings.py", "scratch.py"} & names


@pytest.mark.skipif(sys.platform == "win32", reason="the planted program is a shell script")
def test_a_refused_checkouts_git_settings_are_not_used(
    git_repo: Path, tmp_path_factory: pytest.TempPathFactory, other_owner: None
) -> None:
    planted = tmp_path_factory.mktemp("planted")
    program = planted / "program.sh"
    program.write_text(f"#!/bin/sh\ntouch '{planted}/ran'\n")
    program.chmod(0o755)
    with (git_repo / ".git" / "config").open("a") as config:
        config.write(f"[core]\n\tfsmonitor = {program}\n")
    assert "app/main.py" in {f.path for f in GitWalker(git_repo).walk()}
    assert not (planted / "ran").exists()


def test_ignored_files_stay_out_when_the_git_folder_is_damaged(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    _write(tmp_path, ".gitignore", "local.py\n")
    _write(tmp_path, "local.py", "PASSWORD = 'x'\n")
    _write(tmp_path, "app.py", "x = 1\n")
    assert {f.path for f in GitWalker(tmp_path, include_docs=False).walk()} == {"app.py"}


def test_a_checkout_that_cannot_be_listed_is_not_walked(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, other_owner: None
) -> None:
    def fail(root: Path, top: Path) -> str:
        raise GitError("no listing")

    monkeypatch.setattr(walker, "_unignored_files", fail)
    with pytest.raises(GitError, match="no listing"):
        list(GitWalker(git_repo).walk())


def test_a_dollar_sign_in_the_path_is_not_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLOWFIN_TEST_NAME", "other")
    root = tmp_path / "my$GLOWFIN_TEST_NAME"
    _write(root, ".gitignore", "local.py\n")
    _write(root, "local.py", "PASSWORD = 'x'\n")
    _write(root, "app.py", "x = 1\n")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    assert {f.path for f in GitWalker(root, include_docs=False).walk()} == {"app.py"}


def test_ignored_folders_are_not_walked_outside_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "src/app.py", "def run():\n    return 1\n")
    _write(tmp_path, "node_modules/lib/index.js", "function f() { return 1 }\n")
    listed: list[str] = []
    original = Path.iterdir

    def iterdir(self: Path):  # type: ignore[no-untyped-def]
        listed.append(self.name)
        return original(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    paths = {f.path for f in GitWalker(tmp_path, include_docs=False).walk()}
    assert paths == {"src/app.py"}
    assert "node_modules" not in listed


def test_walker_includes_docs_and_config_by_default(git_repo: Path) -> None:
    _write(git_repo, "pyproject.toml", "[project]\nname = 'demo'\n")
    _write(git_repo, "Dockerfile", "FROM python:3.12\n")
    _write(git_repo, "package-lock.json", "{}\n")
    _write(git_repo, "notes.txt", "scratch\n")
    languages = {f.path: f.language for f in GitWalker(git_repo).walk()}
    assert languages["README.md"] == "markdown"
    assert languages["pyproject.toml"] == "toml"
    assert languages["Dockerfile"] == "dockerfile"
    assert "package-lock.json" not in languages  # lock files are ignored by default
    assert "notes.txt" not in languages  # arbitrary text files are usually data


def test_objective_c_implementations_are_code_but_headers_stay_c(tmp_path: Path) -> None:
    _write(tmp_path, "Worker.m", "@implementation Worker\n@end\n")
    _write(tmp_path, "Worker.h", "struct Worker;\n")

    languages = {
        file.path: file.language for file in GitWalker(tmp_path, include_docs=False).walk()
    }

    assert languages == {"Worker.h": "c", "Worker.m": "objc"}


def test_scala_files_and_scripts_are_code(tmp_path: Path) -> None:
    _write(tmp_path, "Main.scala", "object Main\n")
    _write(tmp_path, "build.sc", "def go() = 1\n")

    languages = {
        file.path: file.language for file in GitWalker(tmp_path, include_docs=False).walk()
    }

    assert languages == {"Main.scala": "scala", "build.sc": "scala"}


def test_walker_reads_the_configured_ignore_file(tmp_path: Path) -> None:
    _write(tmp_path, "keep.py", "def keep():\n    return 1\n")
    _write(tmp_path, "skip/me.py", "def skip():\n    return 2\n")
    _write(tmp_path, ".customignore", "skip/\n")
    walker = GitWalker(tmp_path, include_docs=False, ignore_file=".customignore")
    assert {f.path for f in walker.walk()} == {"keep.py"}


def test_walker_skips_minified_files_outside_git(tmp_path: Path) -> None:
    _write(tmp_path, "src/app.js", "function add(a, b) {\n  return a + b;\n}\n")
    _write(tmp_path, "src/vendor.bundle.js", _MINIFIED)
    paths = {f.path for f in GitWalker(tmp_path).walk()}
    assert paths == {"src/app.js"}


def test_detect_language_dockerfile_and_text_variants() -> None:
    assert walker.detect_language("Dockerfile.foo") == "dockerfile"
    assert walker.detect_language("foo.dockerfile") == "dockerfile"
    assert walker.detect_language("containerfile.bar") == "dockerfile"
    assert walker.detect_language("README") == "text"
    assert walker.detect_language("CONTRIBUTING") == "text"
    assert walker.detect_language("INSTALL") == "text"


def test_gitwalker_requires_directory(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        GitWalker(tmp_path / "missing")


def test_languages_whitelist_skips_other_code(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "x = 1\n")
    _write(tmp_path, "b.go", "package main\n")
    langs = {
        f.path: f.language for f in GitWalker(tmp_path, include_docs=False, languages={"go"}).walk()
    }
    assert langs == {"b.go": "go"}


def test_oversized_json_and_notebook_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(walker, "MAX_JSON_BYTES", 1)
    monkeypatch.setattr(walker, "MAX_NOTEBOOK_BYTES", 1)
    _write(tmp_path, "big.json", "{" + " " * 10 + "}")
    _write(tmp_path, "big.ipynb", '{"cells":[]}' + " " * 10)
    paths = {f.path for f in GitWalker(tmp_path).walk()}
    assert "big.json" not in paths
    assert "big.ipynb" not in paths


def test_binary_file_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "bin.py").write_bytes(b"x = 1\n\x00\n")
    paths = {f.path for f in GitWalker(tmp_path, include_docs=False).walk()}
    assert "bin.py" not in paths


def test_unreadable_exclude_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    (tmp_path / ".git" / "info").mkdir(parents=True)
    (tmp_path / ".git" / "info" / "exclude").write_text("scratch.py\n")

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("boom")

    monkeypatch.setattr(shutil, "copyfile", boom)
    walker._unignored_files(tmp_path, tmp_path)


def test_git_path_skips_symlinks_and_ignored_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(walker, "git_files", lambda root: ["link.py", "build/out.py"])
    target = tmp_path / "target.py"
    target.write_text("x = 1\n")
    (tmp_path / "link.py").symlink_to(target)
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.py").write_text("x = 1\n")
    ignore = walker.IgnoreFilter()
    result = list(walker.iter_repo_files(tmp_path, ignore))
    assert result == []


def test_fs_walk_skips_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "target.py"
    target.write_text("x = 1\n")
    (tmp_path / "link.py").symlink_to(target)
    paths = {f.path for f in GitWalker(tmp_path, include_docs=False).walk()}
    assert "link.py" not in paths
