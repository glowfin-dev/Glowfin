"""How commands find the repository they are about: id, name, folder, URL or cwd."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from glowfin.cli import _common
from glowfin.cli.repos import index_target
from glowfin.storage import lookup
from glowfin.storage.lookup import AmbiguousRepoError, indexable, match_repo
from glowfin.storage.metadata import RepoRecord


def _repo(repo_id: str, name: str, source: Path, updated: str = "2026-10-01") -> RepoRecord:
    return RepoRecord(id=repo_id, name=name, source=str(source), updated_at=updated)


@pytest.fixture
def repos(tmp_path: Path) -> list[RepoRecord]:
    for name in ("api", "web", "web-fork", "tools/inner"):
        (tmp_path / name).mkdir(parents=True)
    return [
        _repo("a1b2c3d4-0000", "api", tmp_path / "api"),
        _repo("e5f6a7b8-0000", "Web", tmp_path / "web"),
        _repo("e5f6ffff-0000", "web-fork", tmp_path / "web-fork"),
        _repo("99990000-0000", "tools", tmp_path / "tools"),
        _repo("88880000-0000", "inner", tmp_path / "tools" / "inner"),
    ]


def test_matches_by_id_prefix_and_case_insensitive_name(
    repos: list[RepoRecord], tmp_path: Path
) -> None:
    assert match_repo(repos, "a1b2c3d4-0000", tmp_path).name == "api"  # type: ignore[union-attr]
    assert match_repo(repos, "a1b2", tmp_path).name == "api"  # type: ignore[union-attr]
    assert match_repo(repos, "web", tmp_path).name == "Web"  # type: ignore[union-attr]
    assert match_repo(repos, "nothing", tmp_path) is None
    with pytest.raises(AmbiguousRepoError) as raised:
        match_repo(repos, "e5f6", tmp_path)
    assert {r.name for r in raised.value.matches} == {"Web", "web-fork"}


def test_matches_the_innermost_folder_containing_a_path_or_the_cwd(
    repos: list[RepoRecord], tmp_path: Path
) -> None:
    (tmp_path / "tools" / "inner" / "src").mkdir()
    deep = tmp_path / "tools" / "inner" / "src"
    assert match_repo(repos, None, deep).name == "inner"  # type: ignore[union-attr]
    assert match_repo(repos, None, tmp_path / "tools").name == "tools"  # type: ignore[union-attr]
    assert match_repo(repos, str(deep), tmp_path).name == "inner"  # type: ignore[union-attr]
    assert match_repo(repos, None, tmp_path) is None


def test_an_existing_unindexed_folder_still_matches_by_name(
    repos: list[RepoRecord], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "api").mkdir(parents=True)
    monkeypatch.chdir(elsewhere)  # ./api exists here but isn't the indexed api
    assert match_repo(repos, "api", elsewhere).source == str(tmp_path / "api")  # type: ignore[union-attr]


def test_a_subfolder_never_hides_another_repository(
    repos: list[RepoRecord], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "app"
    for name in ("web", "acme/api", "a1b2", "svc"):
        (app / name).mkdir(parents=True)
    repos.append(_repo("77770000-0000", "app", app))
    monkeypatch.setattr(
        lookup,
        "_repo_web_key",
        lambda repo: "github.com/acme/api" if repo.name == "api" else None,
    )
    monkeypatch.chdir(app)
    for target, name in (("web", "Web"), ("acme/api", "api"), ("a1b2", "api")):
        assert match_repo(repos, target, app).name == name, target  # type: ignore[union-attr]
    for target in ("./web", "svc"):  # nothing else is meant: the surrounding repository
        assert match_repo(repos, target, app).name == "app", target  # type: ignore[union-attr]
        assert match_repo(repos, target, app, inside=False) is None, target
    assert match_repo(repos, ".", app, inside=False).name == "app"  # type: ignore[union-attr]


def test_an_exact_folder_beats_another_repositorys_name(
    repos: list[RepoRecord], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tools" / "web").mkdir()
    repos.append(_repo("66660000-0000", "frontend", tmp_path / "tools" / "web"))
    monkeypatch.chdir(tmp_path / "tools")
    assert match_repo(repos, "web", tmp_path / "tools").name == "frontend"  # type: ignore[union-attr]


def test_same_name_and_folder_picks_the_latest(tmp_path: Path) -> None:
    twins = [
        _repo("11110000", "app", tmp_path, updated="2026-10-01"),
        _repo("22220000", "app", tmp_path, updated="2026-10-05"),
    ]
    assert match_repo(twins, "app", tmp_path / "x").id == "22220000"  # type: ignore[union-attr]


def test_matches_clone_urls_and_owner_repo(
    repos: list[RepoRecord], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosted = {str(tmp_path / "api"): "github.com/acme/api"}
    monkeypatch.setattr(
        lookup, "_repo_web_key", lambda repo: hosted.get(str(Path(repo.source).resolve()))
    )
    for target in (
        "https://github.com/acme/api",
        "https://github.com/Acme/api.git",
        "git@github.com:acme/api.git",
        "acme/api",
    ):
        assert match_repo(repos, target, tmp_path).name == "api", target  # type: ignore[union-attr]
    assert match_repo(repos, "https://github.com/other/api", tmp_path) is None


def test_azure_repositories_match_without_git_in_the_url(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    remote = "git@ssh.dev.azure.com:v3/org/proj/repo"
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", remote], check=True)
    record = _repo("c0ffee00-0000", "api", tmp_path)
    for target in ("proj/repo", remote, "https://dev.azure.com/org/proj/_git/repo"):
        assert match_repo([record], target, tmp_path.parent) is record, target


def test_web_keys_ignore_the_port(tmp_path: Path) -> None:
    checkout = tmp_path / "api"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "origin", "git@gitea.local:me/repo.git"],
        check=True,
    )
    record = _repo("c0ffee00-0000", "api", checkout)
    assert lookup._repo_web_key(record) == "gitea.local/me/repo"
    assert lookup._web_key("http://gitea.local:3000/me/repo") == "gitea.local/me/repo"
    assert lookup._web_key("https://gitea.local/me/repo.git") == "gitea.local/me/repo"
    assert match_repo([record], "http://gitea.local:3000/me/repo", tmp_path).id == "c0ffee00-0000"  # type: ignore[union-attr]


def _cloned(tmp_path: Path, repo_id: str, remote: str) -> RepoRecord:
    checkout = tmp_path / repo_id
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin", remote], check=True)
    return _repo(repo_id, "api", checkout)


def test_ports_must_match_when_both_addresses_give_one(tmp_path: Path) -> None:
    first = _cloned(tmp_path, "aaaa0000-0000", "http://localhost:3000/me/api.git")

    def found(target: str, *records: RepoRecord) -> str | None:
        match = match_repo(list(records), target, tmp_path)
        return match.id if match else None

    assert found("http://localhost:8080/me/api", first) is None
    assert found("https://localhost:8080/me/api.git", first) is None
    assert found("http://localhost:3000/me/api", first) == first.id
    # No port on one side, so the port is ignored.
    assert found("http://localhost/me/api", first) == first.id
    assert found("me/api", first) == first.id

    second = _cloned(tmp_path, "bbbb0000-0000", "http://localhost:8080/me/api.git")
    assert found("http://localhost:3000/me/api", first, second) == first.id
    assert found("http://localhost:8080/me/api", first, second) == second.id
    with pytest.raises(AmbiguousRepoError):
        found("http://localhost/me/api", first, second)


@pytest.mark.parametrize("target", ["https://github.com/ann/api", "ann/api", "api"])
def test_indexing_an_ambiguous_repository_lists_the_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    records = [
        _cloned(tmp_path, repo_id, "https://github.com/ann/api.git")
        for repo_id in ("aaaa0000-0000", "bbbb0000-0000")
    ]
    metadata = SimpleNamespace(list_repos=lambda: records)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(typer.Exit) as status:
        _common.resolve_repo(target, metadata)  # type: ignore[arg-type]
    expected = capsys.readouterr().err

    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    with pytest.raises(typer.Exit) as index:
        index_target(state, target)  # type: ignore[arg-type]
    printed = capsys.readouterr().err

    assert "matches 2 repositories. Name one by its id:" in " ".join(printed.split())
    assert "aaaa0000  api" in printed and "bbbb0000  api" in printed
    assert printed == expected  # the same list as the other commands
    assert index.value.exit_code == status.value.exit_code == 2


def test_an_ssh_port_is_not_compared_with_a_web_port(tmp_path: Path) -> None:
    record = _cloned(tmp_path, "cccc0000-0000", "ssh://git@gitea.local:2222/me/repo.git")
    match = match_repo([record], "http://gitea.local:3000/me/repo", tmp_path)
    assert match is not None and match.id == record.id


def test_indexable_offers_the_git_checkout_or_a_safe_url(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / "src").mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()
    assert indexable(None, checkout / "src") == str(checkout)
    assert indexable(None, plain) is None  # never offer to index an arbitrary folder
    assert indexable(str(checkout / "src"), tmp_path) == str(checkout)
    assert indexable(str(plain), tmp_path) == str(plain)  # named explicitly: fine
    assert indexable("https://github.com/acme/api", tmp_path) == "https://github.com/acme/api"
    assert indexable("file:///etc", tmp_path) is None
    assert indexable("some-name", tmp_path) is None
