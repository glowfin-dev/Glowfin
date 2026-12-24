"""Tests for how the history engine compares names the docs mention with the words of code."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from glowfin.drift.history import History, key, words_of


def _has(name: str, code: bytes, manifest: bool = False) -> bool:
    return key(name) in words_of(code, manifest=manifest)


@pytest.mark.parametrize(
    ("name", "code", "found"),
    [
        # Plain names ignore case and separators stay as written.
        ("max_retries", b"MAX_RETRIES = 3", True),
        ("timeout", b"Timeout int", True),
        ("Kubeconfig", b"kubeconfig := load()", True),
        ("dry-run", b'flag("dry-run")', True),
        ("dry", b'flag("dry-run")', True),
        # UPPER_CASE names match exactly: an environment variable isn't an attribute.
        ("MAX_FORM_PARTS", b"self.max_form_parts = 1000", False),
        ("MAX_FORM_PARTS", b'config["MAX_FORM_PARTS"]', True),
        # CamelCase names match words with capitals inside them, ignoring case.
        ("maxRetries", b'MaxRetries int `json:"x"`', True),
        ("serverUrl", b"serverURL string", True),
        ("TypeAdapters", b"package com.google.gson.typeadapters;", False),
        ("TypeAdapters", b"final class TypeAdapters {}", True),
    ],
)
def test_names_and_words(name: str, code: bytes, found: bool) -> None:
    assert _has(name, code) is found


def test_package_names_in_manifests_ignore_case() -> None:
    assert not _has("MarkupSafe", b'dependencies = ["markupsafe>=2.1"]')
    assert _has("MarkupSafe", b'dependencies = ["markupsafe>=2.1"]', manifest=True)


def test_dashed_words_are_split_but_not_joined() -> None:
    words = words_of(b"--resource-name-next")
    assert key("resource-name-next") in words and key("resource") in words
    assert key("resource-name") not in words


@pytest.mark.parametrize(
    ("path", "counts"),
    [
        ("src/app.py", True),
        ("Makefile", True),
        (".github/workflows/ci.yml", True),
        (".github/actions/spelling/expect.txt", False),
        ("cspell.json", False),
        (".cspell.yaml", False),
        (".codespellrc", False),
        ("_typos.toml", False),
        ("docs/wordlist.txt", False),
        ("project-words.dic", False),
        ("vendor/lib/x.go", False),
        ("website/src/page.js", False),
    ],
)
def test_what_counts_as_evidence_a_name_was_in_the_code(path: str, counts: bool) -> None:
    from glowfin.drift.history import _evidence

    assert _evidence(path) is counts


@pytest.mark.parametrize("folder", [".", "pkg"])
def test_ignored_files_are_not_read_without_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """Git refuses another user's checkout, and a folder inside a checkout has no .git."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / ".gitignore").write_text("local.py\n")
    (root / "pkg" / "app.py").write_text("shown = 1\n")
    (root / "pkg" / "local.py").write_text("hidden = 1\n")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    empty = tmp_path / "empty.gitconfig"
    empty.touch()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    history = History(root / folder)
    assert not history.is_git
    assert key("shown") in history.words_now()
    assert key("hidden") not in history.words_now()
