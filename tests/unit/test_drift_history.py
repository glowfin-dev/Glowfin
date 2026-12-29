"""Tests for how the history engine compares names the docs mention with the words of code."""

from __future__ import annotations

import json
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


def _git_cmd(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _glowfin_json(name: str) -> str:
    return json.dumps(
        {
            "repo": "demo",
            "counts": {"stale": 1, "contradicted": 0, "supported": 0, "not_found": 0},
            "has_contradictions": True,
            "min_confidence": "medium",
            "skipped_docs": {},
            "notes": [],
            "statements": 1,
            "findings": [
                {
                    "fingerprint": "abc123",
                    "doc_file": "README.md",
                    "doc_line": 1,
                    "status": "stale",
                    "kind": "reference",
                    "claim": f"Call `{name}()`.",
                }
            ],
        }
    )


def _glowfin_sarif(name: str) -> str:
    return json.dumps(
        {
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {"driver": {"name": "Glowfin", "rules": []}},
                    "results": [{"message": {"text": f"`{name}` is no longer in the code"}}],
                }
            ],
        }
    )


def test_is_drift_report_matches_glowfin_reports_only() -> None:
    from glowfin.drift.history import _is_drift_report

    assert _is_drift_report(_glowfin_json("load_settings").encode())
    assert _is_drift_report(_glowfin_sarif("load_settings").encode())

    # Ordinary, incomplete, wrong-type, other-tool SARIF, and malformed JSON all return False.
    assert not _is_drift_report(b'{"name": "load_settings", "items": []}')
    assert not _is_drift_report(b'{"findings": [], "counts": {}, "has_contradictions": false}')
    assert not _is_drift_report(
        b'{"findings": [], "counts": {}, "has_contradictions": "no", "min_confidence": "medium"}'
    )
    assert not _is_drift_report(
        json.dumps(
            {
                "version": "2.1.0",
                "runs": [{"tool": {"driver": {"name": "ESLint"}}, "results": []}],
            }
        ).encode()
    )
    assert not _is_drift_report(b'{"findings": broken')


def test_normal_json_other_sarif_and_broken_json_still_count(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text('{"entry": "alpha_sym"}\n', encoding="utf-8")
    (tmp_path / "eslint.sarif").write_text(
        json.dumps(
            {
                "version": "2.1.0",
                "runs": [
                    {
                        "tool": {"driver": {"name": "ESLint"}},
                        "results": [{"message": {"text": "beta_sym"}}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "broken.json").write_text('{"gamma_sym": ', encoding="utf-8")

    present = History(tmp_path).present_now(["alpha_sym", "beta_sym", "gamma_sym"])
    assert present == {"alpha_sym", "beta_sym", "gamma_sym"}


def test_reports_are_excluded_from_words_lines_definitions_and_history(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / ".github").mkdir()
    (root / "app" / "settings.py").write_text("def load_settings():\n    pass\n", encoding="utf-8")
    _git_cmd(root, "init", "-q", ".")
    _git_cmd(root, "add", "-A")
    _git_cmd(root, "commit", "-qm", "initial")

    (root / "app" / "settings.py").write_text("def read_settings():\n    pass\n", encoding="utf-8")
    _git_cmd(root, "add", "-A")
    _git_cmd(root, "commit", "-qm", "rename")

    # Commit a JSON report (renamed extension) and a SARIF report mentioning load_settings.
    # Sort order puts `.github/...` before `app/note.py`, so limit=1 with context=0 proves
    # reports are skipped before the line limit is applied.
    (root / ".github" / "saved.txt").write_text(_glowfin_json("load_settings"), encoding="utf-8")
    (root / ".github" / "drift.sarif").write_text(_glowfin_sarif("load_settings"), encoding="utf-8")
    (root / "app" / "note.py").write_text("# mention load_settings\n", encoding="utf-8")
    _git_cmd(root, "add", "-A")
    _git_cmd(root, "commit", "-qm", "add reports")

    before_note_removed = History(root).lines_now(["load_settings"], context=0, limit=1)
    assert [(rel, line) for rel, line, _, _ in before_note_removed] == [("app/note.py", 1)]

    # Remove the note so load_settings only remains in the reports.
    _git_cmd(root, "rm", "-q", "app/note.py")
    _git_cmd(root, "commit", "-qm", "remove note")

    # Put a report in the working tree as well (uncommitted).
    (root / "untracked-report.json").write_text(_glowfin_json("load_settings"), encoding="utf-8")

    history = History(root)
    assert history.present_now(["load_settings"]) == set()
    assert history.lines_now(["load_settings"], context=0, limit=1) == []
    assert history._defined_now(["load_settings"], lambda name, _p, lines: True) == set()

    # Delete a committed baseline in a later commit: removal commit must still be the rename commit.
    clean = tmp_path / "clean"
    (clean / "app").mkdir(parents=True)
    (clean / ".github").mkdir()
    (clean / "app" / "settings.py").write_text("def load_settings():\n    pass\n", encoding="utf-8")
    _git_cmd(clean, "init", "-q", ".")
    _git_cmd(clean, "add", "-A")
    _git_cmd(clean, "commit", "-qm", "initial")
    (clean / "app" / "settings.py").write_text("def read_settings():\n    pass\n", encoding="utf-8")
    _git_cmd(clean, "add", "-A")
    _git_cmd(clean, "commit", "-qm", "rename")
    expected_sha = _git_cmd(clean, "rev-parse", "HEAD")
    (clean / ".github" / "drift-baseline.json").write_text(
        _glowfin_json("load_settings"), encoding="utf-8"
    )
    _git_cmd(clean, "add", "-A")
    _git_cmd(clean, "commit", "-qm", "commit baseline")
    _git_cmd(clean, "rm", "-q", ".github/drift-baseline.json")
    _git_cmd(clean, "commit", "-qm", "delete baseline")
    removed = History(clean).removals(["load_settings"])
    assert removed["load_settings"].commit is not None
    assert removed["load_settings"].commit.sha == expected_sha
    assert removed["load_settings"].renamed_to == "read_settings"


def test_excluded_baseline_path_ignores_malformed_and_outside_paths(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    baseline = root / ".github" / "drift-baseline.json"
    baseline.parent.mkdir()
    baseline.write_text('{"load_settings": broken', encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"other": 1}', encoding="utf-8")

    history = History(root, exclude=[baseline, outside])
    assert history.present_now(["load_settings"]) == set()
    # Even lines_now with context=0 and limit=1 must skip the excluded path.
    assert history.lines_now(["load_settings"], context=0, limit=1) == []


def test_deeply_nested_json_is_not_a_report() -> None:
    from glowfin.drift.history import _is_drift_report

    data = b'{"findings": ' + b"[" * 100_000
    assert _is_drift_report(data) is False
