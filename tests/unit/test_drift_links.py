"""Tests for broken links: files and headings a commit moved, renamed or removed."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from glowfin.config import Config
from glowfin.drift.docset import Tree
from glowfin.drift.findings import DriftFinding
from glowfin.drift.fixes import apply_fixes
from glowfin.drift.history import History
from glowfin.drift.links import BrokenLink, anchors, check_links, headings, read_links
from glowfin.drift.runner import OfflineState, detect_drift
from glowfin.storage.metadata import RepoRecord


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# --- reading links ----------------------------------------------------------------------------


def test_links_outside_code_comments_and_ignored_lines() -> None:
    doc = """\
See [setup](../setup.md#install "Install") and ![logo](img/logo.png).
Not a link: `[x](code.md)` and https://example.com/a.md.
[ref]: ./guide/
<a href="api.md#client">API</a>
[external](https://example.com/x.md) [mail](mailto:a@b.c) [top](#top)
<!-- [hidden](hidden.md) -->
<!-- glowfin-ignore -->
[skipped](skipped.md)

```markdown
[in a block](block.md)
```

[template]({{ site.url }}/a.md) [code](f='x') [call](npmUrl(dep.name))
"""
    found = [(link.line, link.path, link.anchor) for link in read_links("docs/a.md", doc)]
    assert found == [
        (1, "setup.md", "install"),
        (1, "docs/img/logo.png", ""),
        (3, "docs/guide", ""),
        (4, "docs/api.md", "client"),
        (5, "docs/a.md", "top"),
    ]


def test_links_above_the_repository_and_absolute_links() -> None:
    doc = "[up](../../x.md) [root](/LICENSE) [dir](./sub/)\n"
    links = read_links("docs/a.md", doc)
    assert [(link.path, link.absolute) for link in links] == [
        ("LICENSE", True),
        ("docs/sub", False),
    ]


def test_only_markdown_is_read() -> None:
    assert read_links("docs/a.rst", "`link <x.md>`_ [x](y.md)\n") == []


# --- anchors ----------------------------------------------------------------------------------


def test_anchors_the_way_sites_compute_them() -> None:
    text = """\
# Client options
## The `run()` API & more
## Client options
### [Linked](x.md) heading
Setext title
============
## Custom heading {#custom-id}
[](){#autorefs-anchor}
<a name="html-anchor"></a>

```
# not a heading
```
"""
    assert [h for h, _ in headings(text)] == [
        "Client options",
        "The run() API & more",
        "Client options",
        "Linked heading",
        "Setext title",
        "Custom heading",
    ]
    found = anchors(text)
    assert {
        "client-options",
        "client-options-1",  # a repeated heading
        "the-run-api--more",  # GitHub keeps the double dash
        "the-run-api-more",  # Python-Markdown collapses it
        "linked-heading",
        "setext-title",
        "custom-id",
        "autorefs-anchor",
        "html-anchor",
    } <= found
    assert "not-a-heading" not in found


# --- the check --------------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, "src/app.py", "print(1)\n")
    _write(root, "docs/guide/old.md", "# Old\n")
    _write(root, "docs/gone.md", "# Gone\n")
    _write(root, "docs/reference/cli.md", "# CLI\n")
    _write(root, "crates/tool/a.rs", "fn a() {}\n")
    _write(root, "crates/tool/b.rs", "fn b() {}\n")
    _write(
        root,
        "docs/api.md",
        "# API\n\n## Client options\n\nText.\n\n## Retries\n\nText.\n\n## Timeouts\n",
    )
    readme = """\
# Project

- [Old guide](docs/guide/old.md), [gone](docs/gone.md), [never](docs/never.md)
- [CLI reference](docs/reference/cli.md) and [the tool crate](crates/tool)
- [Options](docs/api.md#client-options), [retries](docs/api.md#retries), [x](docs/api.md#nope)
- [Up](#project) and [usage](#usage)

## Usage

Text.
"""
    _write(root, "README.md", readme)
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "First version")
    # One commit moves a page and deletes another, generates the CLI page at build time now,
    # splits the crate in two, renames one heading, removes another and the README's own.
    _git(root, "mv", "docs/guide/old.md", "docs/guide/new.md")
    _git(root, "rm", "-q", "docs/gone.md", "docs/reference/cli.md")
    _write(root, ".gitignore", "/docs/reference/cli.md\n")
    (root / "crates/tool-a").mkdir()
    (root / "crates/tool-b").mkdir()
    _git(root, "mv", "crates/tool/a.rs", "crates/tool-a/a.rs")
    _git(root, "mv", "crates/tool/b.rs", "crates/tool-b/b.rs")
    _write(root, "docs/api.md", "# API\n\n## Client settings\n\nText.\n\n## Timeouts\n")
    _write(root, "README.md", readme.replace("## Usage", "## Using it"))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "Reorganise the docs")
    return root


def _check(root: Path) -> dict[tuple[int, str], BrokenLink]:
    history = History(root)
    tree = Tree.of(history.files_now())
    docs = [("README.md", (root / "README.md").read_text())]
    return {(b.link.line, b.link.target): b for b in check_links(docs, tree, history, root)}


def test_links_a_commit_broke_are_reported_with_what_replaced_them(repo: Path) -> None:
    broken = _check(repo)
    assert set(broken) == {
        (3, "docs/guide/old.md"),
        (3, "docs/gone.md"),
        (4, "crates/tool"),
        (5, "docs/api.md#client-options"),
        (5, "docs/api.md#retries"),
        (6, "#usage"),
    }
    moved = broken[(3, "docs/guide/old.md")]
    assert (moved.kind, moved.confidence) == ("file", "high")
    assert moved.suggestion == "docs/guide/new.md"
    assert moved.commit is not None and moved.commit.subject == "Reorganise the docs"
    assert "moved to `docs/guide/new.md`" in moved.reason
    assert broken[(3, "docs/gone.md")].suggestion is None
    split = broken[(4, "crates/tool")]
    assert split.folder and split.suggestion is None  # split in two: no one new place
    renamed = broken[(5, "docs/api.md#client-options")]
    assert (renamed.kind, renamed.confidence) == ("anchor", "medium")
    assert renamed.new_heading == "Client settings"
    assert renamed.suggestion == "docs/api.md#client-settings"
    assert "renamed “Client settings”" in renamed.reason
    removed = broken[(5, "docs/api.md#retries")]
    assert removed.suggestion is None and "“Retries” was removed" in removed.reason
    own = broken[(6, "#usage")]
    assert own.suggestion == "#using-it" and "this page" in own.reason


def test_links_history_cant_vouch_for_are_left_alone(repo: Path) -> None:
    targets = {target for _, target in _check(repo)}
    assert "docs/never.md" not in targets  # never existed: a typo or a site route
    assert "docs/reference/cli.md" not in targets  # generated now (ignored)
    assert "docs/api.md#nope" not in targets  # never a heading
    assert "#project" not in targets  # still there


def test_uncommitted_changes_break_links_too(repo: Path) -> None:
    _write(repo, "docs/api.md", "# API\n\n## Client settings\n\n## Limits\n")
    broken = _check(repo)
    timeouts = [b for b in broken.values() if b.heading == "Timeouts"]
    assert timeouts == []  # nothing links to it
    _write(repo, "README.md", (repo / "README.md").read_text() + "[t](docs/api.md#timeouts)\n")
    broken = _check(repo)
    hit = next(b for b in broken.values() if b.link.anchor == "timeouts")
    assert hit.commit is None and "uncommitted changes" in hit.reason
    assert hit.new_heading == "Limits"


def test_a_suggested_anchor_keeps_the_style_of_the_broken_one(tmp_path: Path) -> None:
    root = tmp_path / "r"
    _write(root, "a.md", "# A\n\n## Step 1 -- Build\n")
    _write(root, "README.md", "[github](a.md#step-1----build) [mkdocs](a.md#step-1-build)\n")
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    _write(root, "a.md", "# A\n\n## Step 1 -- Compile\n")
    _git(root, "commit", "-qam", "two")
    broken = _check(root)
    assert {target: b.suggestion for (_, target), b in broken.items()} == {
        "a.md#step-1----build": "a.md#step-1----compile",
        "a.md#step-1-build": "a.md#step-1-compile",
    }


def test_site_routes_are_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "site"
    _write(root, "mkdocs.yml", "site_name: x\n")
    _write(root, "docs/concepts/queues.md", "# Queues\n")
    _write(root, "docs/index.md", "[q](/concepts/queues/) [r](concepts/queues/) [s](q.md)\n")
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    _git(root, "mv", "docs/concepts/queues.md", "docs/concepts/q.md")
    _git(root, "commit", "-qm", "two")
    history = History(root)
    tree = Tree.of(history.files_now())
    docs = [("docs/index.md", (root / "docs/index.md").read_text())]
    assert check_links(docs, tree, history, root) == []


def _findings(root: Path) -> list[DriftFinding]:
    record = RepoRecord(id="offline", name="repo", source=str(root))
    run = asyncio.run(detect_drift(OfflineState(Config(), root), record, llm=None))
    return [f for f in run.findings if (f.evidence or {}).get("mention") in ("link", "anchor")]


def test_drift_reports_broken_links_and_fixes_the_certain_ones(repo: Path) -> None:
    findings = _findings(repo)
    assert {f.subject for f in findings} >= {"docs/guide/old.md", "docs/api.md#client-options"}
    moved = next(f for f in findings if f.subject == "docs/guide/old.md")
    assert moved.kind == "reference" and moved.status == "stale"
    assert moved.evidence and moved.evidence["target"] == "docs/guide/old.md"
    fixed = {f.subject for f in findings if f.fix}
    assert fixed == {"docs/guide/old.md", "docs/api.md#client-options", "#usage"}
    apply_fixes(repo, findings, level="medium")  # anchors are medium: a person should look
    text = (repo / "README.md").read_text()
    assert "[Old guide](docs/guide/new.md)" in text
    assert "[Options](docs/api.md#client-settings)" in text
    assert "[usage](#using-it)" in text
    assert "[gone](docs/gone.md)" in text  # deleted: nothing certain to point at


def test_form_feed_inside_a_line_does_not_shift_link_lines() -> None:
    doc = "Text\x0cstill text\n[setup](setup.md)\n"
    (link,) = read_links("README.md", doc)
    assert (link.line, link.path) == (2, "setup.md")
