"""Tests for permalinks and editor links."""

from __future__ import annotations

from pathlib import Path

import pytest

from glowfin.generation.export import link_citations
from glowfin.utils.links import Forge, editor_url, forge_kind, permalink, web_url_from_remote


@pytest.mark.parametrize(
    ("remote", "web"),
    [
        ("git@github.com:owner/repo.git", "https://github.com/owner/repo"),
        ("https://github.com/owner/repo.git", "https://github.com/owner/repo"),
        ("https://user:token@gitlab.com/group/sub/repo", "https://gitlab.com/group/sub/repo"),
        ("ssh://git@bitbucket.org:22/team/repo.git", "https://bitbucket.org/team/repo"),
        ("/srv/git/repo.git", None),
        ("", None),
    ],
)
def test_web_url_from_remote(remote: str, web: str | None) -> None:
    assert web_url_from_remote(remote) == web


def test_permalinks_per_forge() -> None:
    gh = Forge("https://github.com/o/r", forge_kind("https://github.com/o/r"))
    assert (
        permalink(gh, "abc", "src/a b.py", 3, 5)
        == "https://github.com/o/r/blob/abc/src/a%20b.py#L3-L5"
    )
    assert permalink(gh, "abc", "a.py", 3) == "https://github.com/o/r/blob/abc/a.py#L3"
    gl = Forge("https://gitlab.com/g/r", "gitlab")
    assert permalink(gl, "abc", "a.py", 3, 5) == "https://gitlab.com/g/r/-/blob/abc/a.py#L3-5"
    bb = Forge("https://bitbucket.org/t/r", "bitbucket")
    assert permalink(bb, "abc", "a.py", 3, 5) == "https://bitbucket.org/t/r/src/abc/a.py#lines-3:5"


@pytest.mark.parametrize(
    ("web", "kind"),
    [
        ("https://codeberg.org/o/r", "gitea"),
        ("https://gitea.com/o/r", "gitea"),
        ("https://forgejo.example.org/o/r", "gitea"),
        ("https://git.example.org/o/r", "other"),
        # Only the host counts, not the owner or the repository's name.
        ("https://github.com/go-gitea/gitea", "github"),
        ("https://git.example.org/mirrors/forgejo", "other"),
    ],
)
def test_gitea_and_forgejo_hosts(web: str, kind: str) -> None:
    assert forge_kind(web) == kind


def test_gitea_and_forgejo_permalinks() -> None:
    web = "https://codeberg.org/o/r"
    forge = Forge(web, forge_kind(web), "docs/")
    assert permalink(forge, "abc", "a b.md", 1, 3) == f"{web}/src/commit/abc/docs/a%20b.md#L1-L3"
    assert permalink(forge, "abc", "a.md", 3) == f"{web}/src/commit/abc/docs/a.md#L3"


def test_editor_urls(tmp_path: Path) -> None:
    file = tmp_path / "x.py"
    # /home/me/x.py on Linux and macOS, /C:/Users/me/x.py on Windows
    expected = "/" + file.resolve().as_posix().lstrip("/")
    assert editor_url("vscode", file, 7) == f"vscode://file{expected}:7"
    assert editor_url("idea", file, 7).endswith("&line=7")  # type: ignore[union-attr]
    assert editor_url("none", file, 7) is None


def test_citations_become_links() -> None:
    forge = Forge("https://github.com/o/r", "github")
    text = "It resolves the path [router.py:1-2] and strips it [router.py:5]."
    linked = link_citations(text, forge, "abc")
    assert "[router.py:1-2](https://github.com/o/r/blob/abc/router.py#L1-L2)" in linked
    assert "[router.py:5](https://github.com/o/r/blob/abc/router.py#L5)" in linked
    assert link_citations(text, None, "abc") == text


def test_repo_dict_sends_the_subfolder_prefix(tmp_path: Path) -> None:
    import subprocess
    from types import SimpleNamespace
    from typing import cast

    from glowfin.api.engine import AppState
    from glowfin.api.repos import repo_dict
    from glowfin.storage.metadata import RepoRecord

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@github.com:o/r.git"],
        check=True,
    )
    (tmp_path / "services" / "api").mkdir(parents=True)
    state = cast(AppState, SimpleNamespace(index_progress={}))

    sub = RepoRecord(id="r1", name="api", source=str(tmp_path / "services" / "api"))
    data = repo_dict(state, sub)
    assert data["web_url"] == "https://github.com/o/r"
    assert data["web_prefix"] == "services/api/"

    root = RepoRecord(id="r2", name="r", source=str(tmp_path))
    assert repo_dict(state, root)["web_prefix"] == ""


def test_permalinks_of_a_subfolder_index_start_at_the_checkout_root(tmp_path: Path) -> None:
    import subprocess

    from glowfin.utils.links import forge_for

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@github.com:o/r.git"],
        check=True,
    )
    (tmp_path / "services" / "api").mkdir(parents=True)
    root, sub = forge_for(str(tmp_path)), forge_for(str(tmp_path / "services" / "api"))
    assert root is not None and sub is not None
    assert permalink(root, "abc", "main.go", 3) == "https://github.com/o/r/blob/abc/main.go#L3"
    assert (
        permalink(sub, "abc", "main.go", 3)
        == "https://github.com/o/r/blob/abc/services/api/main.go#L3"
    )
