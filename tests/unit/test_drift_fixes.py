"""Tests for certain fixes: renamed names, moved files and changed defaults, written back."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from glowfin.config import Config
from glowfin.drift.findings import DriftFinding
from glowfin.drift.fixes import _form, apply_fixes
from glowfin.drift.runner import OfflineState, detect_drift
from glowfin.storage.metadata import RepoRecord

PYPROJECT = '[project]\nname = "tool"\n\n[project.scripts]\ntool = "pkg.cli:main"\n'

CLI = """\
import argparse


class Settings:
    max_retries: int = {retries}
    log_level: str = "{level}"


def {helper}():
    return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("{flag}", action="store_true")
    return parser
"""

README = """\
# Tool

Call `old_helper()` first, and `old_helper()` again after `tool --verbose`.
The start script is `scripts/run.sh`; `old_helper` in prose
stays as written: old_helper.

```bash
tool --verbose --dry
```

## Settings

| Setting | Default | Notes |
|---|---|---|
| `max_retries` | `3` | Retried 3 times at most. |
| `log_level` | `info` | One of `info`, `debug`. |
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


def _write_cli(root: Path, **values: str) -> None:
    (root / "pkg" / "cli.py").write_text(CLI.format(**values))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "tool"
    (root / "pkg").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "pyproject.toml").write_text(PYPROJECT)
    _write_cli(root, retries="3", level="info", helper="old_helper", flag="--verbose")
    (root / "scripts" / "run.sh").write_text("echo one\necho two\necho three\n")
    (root / "README.md").write_text(README)
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "First version")
    _write_cli(root, retries="5", level="warning", helper="new_helper", flag="--loud")
    _git(root, "mv", "scripts/run.sh", "scripts/start.sh")
    _git(root, "commit", "-qam", "Rename the helper, the flag and the start script")
    return root


def _run(root: Path) -> list[DriftFinding]:
    record = RepoRecord(id="offline", name="tool", source=str(root))
    run = asyncio.run(detect_drift(OfflineState(Config(), root), record, llm=None))
    return [f for f in run.findings if f.status in ("stale", "contradicted")]


def test_fixes_are_exact_line_edits(project: Path) -> None:
    findings = _run(project)
    fixes = {(f.subject, e["line"], e["after"]) for f in findings for e in f.fix or []}
    assert fixes == {
        (
            "old_helper()",
            3,
            "Call `new_helper()` first, and `new_helper()` again after `tool --verbose`.",
        ),
        (
            "--verbose",
            3,
            "Call `old_helper()` first, and `old_helper()` again after `tool --loud`.",
        ),
        ("scripts/run.sh", 4, "The start script is `scripts/start.sh`; `old_helper` in prose"),
        ("old_helper", 4, "The start script is `scripts/run.sh`; `new_helper` in prose"),
        ("--verbose", 8, "tool --loud --dry"),
        ("max_retries", 15, "| `max_retries` | `5` | Retried 3 times at most. |"),
        ("log_level", 16, "| `log_level` | `warning` | One of `info`, `debug`. |"),
    }


def test_applying_fixes_merges_edits_to_one_line(project: Path) -> None:
    done = apply_fixes(project, _run(project))
    assert sum(len(edits) for edits in done.values()) == 7
    text = (project / "README.md").read_text()
    assert text.splitlines()[2:8] == [
        "Call `new_helper()` first, and `new_helper()` again after `tool --loud`.",
        "The start script is `scripts/start.sh`; `new_helper` in prose",
        "stays as written: old_helper.",
        "",
        "```bash",
        "tool --loud --dry",
    ]
    assert "| `max_retries` | `5` | Retried 3 times at most. |" in text
    assert _run(project) == []  # nothing left to fix


def test_a_file_changed_since_the_check_is_left_alone(project: Path) -> None:
    findings = _run(project)
    readme = project / "README.md"
    readme.write_text(readme.read_text().replace("Call `old_helper()`", "Use `old_helper()`"))
    before = readme.read_text()
    assert apply_fixes(project, findings) == {}
    assert readme.read_text() == before


def test_only_certain_findings_are_applied(project: Path) -> None:
    findings = _run(project)
    for f in findings:
        f.confidence = "medium"
    assert apply_fixes(project, findings) == {}
    assert apply_fixes(project, findings, level="medium")


@pytest.mark.parametrize(
    ("documented", "code", "same"),
    [
        ("3", "5", True),
        ("true", "false", True),
        ("30s", "1m", True),
        ("info", "warning", True),
        ("30s", "60", False),  # the unit the docs give would be lost
        ("3", "three", False),
        ("a b", "c d", False),
    ],
)
def test_values_are_replaced_only_by_the_same_form(documented: str, code: str, same: bool) -> None:
    assert (_form(documented) == _form(code) and _form(code) is not None) is same


@pytest.mark.parametrize("target", ["../notes.md", ".env"])
def test_a_doc_that_links_to_a_private_file_is_not_read_or_changed(
    project: Path, target: str
) -> None:
    private = (project / target).resolve()
    private.write_text("My key is hunter2: call `old_helper()` first.\n")
    (project / ".gitignore").write_text(".env\n")
    try:
        (project / "docs.md").symlink_to(target)
    except OSError:  # Windows, without the right to make links
        pytest.skip("symbolic links aren't allowed here")
    _git(project, "add", ".gitignore", "docs.md")
    findings = _run(project)
    assert {f.doc_file for f in findings} == {"README.md"}
    planted = DriftFinding(
        claim="Call `old_helper()` first.",
        status="stale",
        score=1.0,
        doc_file="docs.md",
        doc_line=1,
    )
    planted.fix = [{"line": 1, "before": private.read_text().rstrip(), "after": "changed"}]
    if target.startswith(".."):
        assert apply_fixes(project, [planted]) == {}
        assert "hunter2" in private.read_text()


def test_apply_fixes_ignores_form_feeds_when_finding_lines(tmp_path: Path) -> None:
    doc = tmp_path / "README.md"
    doc.write_text("first\x0cstill first\nCall `old()`.\n", encoding="utf-8")
    finding = DriftFinding(
        claim="Call `old()`.",
        doc_file="README.md",
        doc_line=2,
        status="stale",
        score=1.0,
        kind="reference",
        subject="old()",
        fix=[{"line": 2, "before": "Call `old()`.", "after": "Call `new()`."}],
    )
    done = apply_fixes(tmp_path, [finding])
    assert [(e.line, e.after) for e in done["README.md"]] == [(2, "Call `new()`.")]
    assert doc.read_text() == "first\x0cstill first\nCall `new()`.\n"
