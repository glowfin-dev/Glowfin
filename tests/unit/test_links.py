"""Tests for permalinks and editor links."""

from __future__ import annotations

import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

from glowfin.config import user_config_path
from glowfin.generation.export import link_citations
from glowfin.utils.links import (
    Forge,
    editor_url,
    forge_for,
    forge_kind,
    permalink,
    web_url_from_remote,
)


@pytest.mark.parametrize(
    ("remote", "web"),
    [
        ("git@github.com:owner/repo.git", "https://github.com/owner/repo"),
        ("https://github.com/owner/repo.git", "https://github.com/owner/repo"),
        ("https://user:token@gitlab.com/group/sub/repo", "https://gitlab.com/group/sub/repo"),
        ("http://localhost:3000/me/repo.git", "http://localhost:3000/me/repo"),
        ("http://gitea:3000/me/repo.git", "http://gitea:3000/me/repo"),
        ("http://[::1]:3000/me/repo.git", None),
        ("https://git.example.com/me/repo.git", "https://git.example.com/me/repo"),
        ("https://git.example.com/@team/repo.git", "https://git.example.com/@team/repo"),
        (
            "https://user:token@git.example.com/@team/repo.git",
            "https://git.example.com/@team/repo",
        ),
        ("ssh://git@bitbucket.org:22/team/repo.git", "https://bitbucket.org/team/repo"),
        ("git@ssh.dev.azure.com:v3/org/a%20b/repo", "https://dev.azure.com/org/a%20b/_git/repo"),
        (
            "org@vs-ssh.visualstudio.com:v3/org/proj/repo",
            "https://dev.azure.com/org/proj/_git/repo",
        ),
        (
            "https://org@dev.azure.com/org/proj/_git/repo",
            "https://dev.azure.com/org/proj/_git/repo",
        ),
        (
            "ssh://org@vs-ssh.visualstudio.com:22/v3/org/proj/repo",
            "https://dev.azure.com/org/proj/_git/repo",
        ),
        ("ssh://org@vs-ssh.visualstudio.com:22/DefaultCollection/proj/_ssh/repo", None),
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


@pytest.mark.parametrize(
    "web", ["https://dev.azure.com/o/p/_git/r", "https://o.visualstudio.com/p/_git/r"]
)
def test_azure_devops_permalinks(web: str) -> None:
    forge = Forge(web, forge_kind(web), "docs/")
    # `lineEnd` is one past the last line: Azure stops before column 1 of it.
    lines = "line=3&lineEnd=6&lineStartColumn=1&lineEndColumn=1"
    assert permalink(forge, "abc", "a b.md", 3, 5) == (
        f"{web}?path=/docs/a%20b.md&version=GCabc&{lines}"
    )
    assert "line=3&lineEnd=4&" in permalink(forge, "abc", "a.md", 3)


def test_azure_can_be_set_for_a_company_server(tmp_path: Path) -> None:
    web = "https://tfs.example.com/tfs/DefaultCollection/proj/_git/repo"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", web], check=True)
    (tmp_path / ".glowfin.toml").write_text('[links]\nforge = "azure"\n')
    assert forge_for(str(tmp_path)) == Forge(web, "azure")


def test_editor_urls(tmp_path: Path) -> None:
    file = tmp_path / "x.py"
    # /home/me/x.py on Linux and macOS, /C:/Users/me/x.py on Windows
    expected = "/" + quote(file.resolve().as_posix().lstrip("/"), safe="/:")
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


@pytest.mark.parametrize(
    ("kind", "suffix"),
    [
        ("gitlab", "-/blob/abc/api/main.py#L1-3"),
        ("gitea", "src/commit/abc/api/main.py#L1-L3"),
        ("bitbucket", "src/abc/api/main.py#lines-1:3"),
        ("github", "blob/abc/api/main.py#L1-L3"),
    ],
)
def test_checkout_forge_overrides_host_for_subfolders(
    tmp_path: Path, kind: str, suffix: str
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@git.example.com:o/r.git"],
        check=True,
    )
    (tmp_path / "api").mkdir()
    (tmp_path / ".glowfin.toml").write_text(f'[links]\nforge = "{kind}"\n')
    user_config_path().write_text('[links]\nforge = "gitea"\n')
    forge = forge_for(str(tmp_path / "api"))
    assert forge is not None and forge.kind == kind
    assert permalink(forge, "abc", "main.py", 1, 3) == f"https://git.example.com/o/r/{suffix}"


def test_forge_uses_checkout_instead_of_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".glowfin.toml").write_text('[links]\nforge = "gitlab"\n')
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:o/r.git"], check=True
    )
    assert forge_for(str(repo)) == Forge("https://github.com/o/r", "github")
    (repo / ".glowfin.toml").write_text('[links]\nforge = "unknown"\n')
    assert forge_for(str(repo)) == Forge("https://github.com/o/r", "github")
    user_config_path().write_text('[links]\nforge = "bitbucket"\n')
    assert forge_for(str(repo)) == Forge("https://github.com/o/r", "github")
    (repo / ".glowfin.toml").write_text('[links]\nforge = "gitlab"\n')
    assert forge_for(str(repo)) == Forge("https://github.com/o/r", "gitlab")


def test_user_forge_is_a_fallback_for_unknown_hosts(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@git.example.com:o/r.git"],
        check=True,
    )
    user_config_path().write_text('[links]\nforge = "gitlab"\n')
    assert forge_for(str(tmp_path)) == Forge("https://git.example.com/o/r", "gitlab")
    (tmp_path / ".glowfin.toml").write_text('[links]\nforge = "forgejo"\n')
    assert forge_for(str(tmp_path)) == Forge("https://git.example.com/o/r", "gitea")


def test_permalinks_of_a_subfolder_index_start_at_the_checkout_root(tmp_path: Path) -> None:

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
