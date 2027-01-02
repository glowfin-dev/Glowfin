"""How commands find the repository they are about: id, name, folder, URL or cwd."""

from __future__ import annotations

import io
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import typer
from rich.console import Console

from glowfin.cli import _common
from glowfin.cli import repos as repos_module
from glowfin.cli.repos import index_target
from glowfin.storage import lookup
from glowfin.storage.lookup import AmbiguousRepoError, indexable, match_repo
from glowfin.storage.metadata import RepoRecord
from glowfin.storage.pipeline import IndexProgress, IndexResult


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


def test_complete_repo_filters_names_and_never_leaks_metadata_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = SimpleNamespace(
        list_repos=lambda: [
            _repo("a", "API", tmp_path / "api"),
            _repo("b", "Web", tmp_path / "web"),
        ]
    )
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    assert _common.complete_repo("a") == [("API", _common.display_path(tmp_path / "api"))]
    assert _common.complete_repo("w") == [("Web", _common.display_path(tmp_path / "web"))]
    assert _common.complete_repo("missing") == []

    def broken() -> list[RepoRecord]:
        raise OSError("metadata unavailable")

    monkeypatch.setattr(metadata, "list_repos", broken)
    assert _common.complete_repo("") == []


def test_ago_formats_absolute_relative_and_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 10, 8, 12, tzinfo=UTC)
    monkeypatch.setattr(
        _common,
        "datetime",
        SimpleNamespace(
            now=lambda tz: now,
            fromisoformat=datetime.fromisoformat,
        ),
    )
    assert _common.ago(None) == "never"
    assert _common.ago("not-a-timestamp") == "not-a-timestamp"
    assert _common.ago((now - timedelta(seconds=30)).isoformat()) == "just now"
    assert _common.ago((now - timedelta(minutes=3)).isoformat()) == "3 minutes ago"
    assert _common.ago((now - timedelta(hours=5)).isoformat()) == "5 hours ago"
    assert _common.ago((now - timedelta(days=3)).isoformat()) == "3 days ago"
    assert _common.ago((now - timedelta(days=60)).isoformat()) == "2 months ago"
    assert _common.ago((now + timedelta(days=2)).isoformat()) == "just now"
    assert _common.ago("2026-10-08T12:00:00") == "just now"


def test_print_usage_reports_cache_calls_and_empty_usage() -> None:
    output = io.StringIO()
    console = Console(file=output, force_terminal=False, width=120)
    _common.print_usage({"cached_answer": True}, console)
    assert "From the cache" in output.getvalue()

    output = io.StringIO()
    console = Console(file=output, force_terminal=False, width=120)
    _common.print_usage({"calls": 0}, console)
    assert output.getvalue() == ""

    output = io.StringIO()
    console = Console(file=output, force_terminal=False, width=120)
    _common.print_usage(
        {"calls": 2, "prompt_tokens": 1200, "cached_tokens": 300, "completion_tokens": 75},
        console,
    )
    text = output.getvalue()
    assert "1,200 in" in text
    assert "300 from the provider's cache" in text
    assert "75 out" in text
    assert "2 call(s)" in text


def test_ensure_models_skips_cached_and_downloads_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = SimpleNamespace(name="Embedder", role="embedding")
    monkeypatch.setattr(_common, "configured_models", lambda: [spec])
    models = __import__("glowfin.models", fromlist=[""])
    monkeypatch.setattr(models, "is_cached", lambda _: False)
    downloads: list[Any] = []
    monkeypatch.setattr(models, "download", lambda item: downloads.append(item))

    messages: list[str] = []
    monkeypatch.setattr(_common.err, "print", lambda text: messages.append(str(text)))
    _common.ensure_models()
    assert downloads == [spec]
    assert any("First run" in message for message in messages)
    assert any("Embedder" in message for message in messages)

    monkeypatch.setattr(models, "is_cached", lambda _: True)
    downloads.clear()
    _common.ensure_models()
    assert downloads == []


def test_ensure_models_reports_download_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = SimpleNamespace(name="Embedder", role="embedding")
    monkeypatch.setattr(_common, "configured_models", lambda: [spec])
    models = __import__("glowfin.models", fromlist=[""])
    monkeypatch.setattr(models, "is_cached", lambda _: False)

    class Missing(models.ModelNotAvailableError):
        pass

    def fail(_: Any) -> None:
        raise Missing("model unavailable")

    monkeypatch.setattr(models, "download", fail)
    messages: list[str] = []
    monkeypatch.setattr(_common.err, "print", lambda text: messages.append(str(text)))
    with pytest.raises(typer.Exit) as raised:
        _common.ensure_models()
    assert raised.value.exit_code == 1
    assert any("model unavailable" in message for message in messages)


def test_preload_models_uses_configured_embedding_and_rerankers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SimpleNamespace(
        index=SimpleNamespace(embedding_model="embed-model"),
        retrieval=SimpleNamespace(reranker="reranker-a", precise_reranker=None),
    )
    config_module = __import__("glowfin.config", fromlist=[""])
    models = __import__("glowfin.models", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    calls: list[Any] = []
    monkeypatch.setattr(models, "preload", lambda *args: calls.append(args))

    _common.preload_models()
    assert calls == [("embed-model", ["reranker-a"])]


def test_resolve_repo_returns_match_without_index_offer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _repo("repo-id", "demo", tmp_path)
    metadata = SimpleNamespace(list_repos=lambda: [record])
    monkeypatch.setattr(_common, "match_repo", lambda *_: record)
    assert _common.resolve_repo("demo", metadata) is record


def test_resolve_repo_reports_ambiguous_and_missing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _repo("1111", "Web", tmp_path)
    second = _repo("2222", "web-fork", tmp_path)
    metadata = SimpleNamespace(list_repos=lambda: [first, second])
    monkeypatch.setattr(
        _common,
        "match_repo",
        lambda *_: (_ for _ in ()).throw(AmbiguousRepoError("web", [first, second])),
    )
    messages: list[str] = []
    monkeypatch.setattr(_common.err, "print", lambda text: messages.append(str(text)))
    with pytest.raises(typer.Exit) as raised:
        _common.resolve_repo("web", metadata)
    assert raised.value.exit_code == 2
    assert any("Name one by its id" in message for message in messages)

    monkeypatch.setattr(_common, "match_repo", lambda *_: None)
    monkeypatch.setattr(_common, "indexable", lambda *_: None)
    with pytest.raises(typer.Exit) as raised:
        _common.resolve_repo("missing", metadata)
    assert raised.value.exit_code == 1
    assert any("No indexed repository matches" in message for message in messages)


def test_resolve_repo_offers_or_explains_unindexed_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "checkout"
    folder.mkdir()
    metadata = SimpleNamespace(list_repos=lambda: [])
    monkeypatch.setattr(_common, "match_repo", lambda *_: None)
    monkeypatch.setattr(_common, "indexable", lambda *_: str(folder))
    monkeypatch.setattr(_common, "interactive", lambda: True)

    indexed = _repo("new-id", "checkout", folder)
    monkeypatch.setattr(_common.typer, "confirm", lambda *_, **__: True)
    assert _common.resolve_repo(str(folder), metadata, index=lambda _: indexed) is indexed

    monkeypatch.setattr(_common.typer, "confirm", lambda *_, **__: False)
    messages: list[str] = []
    monkeypatch.setattr(_common.err, "print", lambda text: messages.append(str(text)))
    with pytest.raises(typer.Exit) as raised:
        _common.resolve_repo(str(folder), metadata, index=lambda _: indexed)
    assert raised.value.exit_code == 1
    assert any("isn't indexed yet" in message for message in messages)


def test_resolve_repo_handles_cwd_and_missing_target_without_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = SimpleNamespace(list_repos=lambda: [])
    monkeypatch.setattr(_common, "match_repo", lambda *_: None)
    monkeypatch.setattr(_common, "indexable", lambda *_: None)
    messages: list[str] = []
    monkeypatch.setattr(_common.err, "print", lambda text: messages.append(str(text)))

    with pytest.raises(typer.Exit) as raised:
        _common.resolve_repo(None, metadata)
    assert raised.value.exit_code == 1
    assert any("current folder isn't in an indexed repository" in message for message in messages)
    assert any("Index one with" in message for message in messages)


def test_display_path_code_link_emit_json_and_print_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _common.display_path(Path.home()) == "~"
    assert _common.display_path(tmp_path / "folder").startswith(("~", str(tmp_path)))

    links = __import__("glowfin.utils.links", fromlist=[""])
    monkeypatch.setattr(links, "editor_url", lambda *_: "vscode://open/file.py:7")
    assert _common.code_link("code", tmp_path, "file.py", 7).startswith("vscode://")
    monkeypatch.setattr(links, "editor_url", lambda *_: None)
    assert _common.code_link("code", tmp_path, "file.py", 7).endswith("file.py")

    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    _common.emit_json({"ok": True})
    assert '"ok": true' in output.getvalue()

    table = SimpleNamespace()
    printed: list[Any] = []
    fake_console = SimpleNamespace(
        is_terminal=True,
        print=lambda item: printed.append(item),
    )
    monkeypatch.setattr(_common, "console", fake_console)
    _common.print_table(table)
    assert printed == [table]

    measured: list[Any] = []
    options = SimpleNamespace(update=lambda **_: SimpleNamespace())
    fake_console = SimpleNamespace(
        is_terminal=False,
        options=options,
        measure=lambda *_, **__: SimpleNamespace(maximum=80),
        print=lambda *args, **kwargs: measured.append((args, kwargs)),
    )
    monkeypatch.setattr(_common, "console", fake_console)
    _common.print_table(table)
    assert table.width == 80
    assert measured and measured[0][1]["crop"] is False


def test_meaning_coverage_and_state_label_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = _repo("r", "demo", tmp_path)
    ready.status = "ready"
    ready.num_chunks = 100
    ready.vectors_pending = 30
    assert (
        repos_module.meaning_coverage(ready) == "search by meaning covers 70 of 100 sections (70%)"
    )

    ready.status = "pending"
    assert repos_module.meaning_coverage(ready) is None
    ready.status = "ready"
    ready.vectors_pending = 0
    assert repos_module.meaning_coverage(ready) is None

    config = SimpleNamespace()
    monkeypatch.setattr("glowfin.storage.health.index_problem", lambda *_: None)
    ready.status = "pending"
    assert "indexing" in repos_module._state_label(config, ready)
    ready.status = "error"
    assert "failed" in repos_module._state_label(config, ready)
    ready.status = "ready"
    missing = tmp_path / "missing"
    ready.source = str(missing)
    assert "folder missing" in repos_module._state_label(config, ready)
    ready.source = str(tmp_path)
    assert "ready" in repos_module._state_label(config, ready)
    ready.status = "ready"
    ready.vectors_pending = 20
    ready.num_chunks = 100
    monkeypatch.setattr("glowfin.storage.health.index_problem", lambda *_: "rebuild")
    assert "needs rebuild" in repos_module._state_label(config, ready)
    monkeypatch.setattr("glowfin.storage.health.index_problem", lambda *_: None)
    assert "meaning" in repos_module._state_label(config, ready)


def test_head_success_failure_and_execution_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    success = SimpleNamespace(returncode=0, stdout="a1b2c3\n")
    monkeypatch.setattr(repos_module.subprocess, "run", lambda *_, **__: success)
    assert repos_module._head(str(tmp_path)) == "a1b2c3"

    failure = SimpleNamespace(returncode=128, stdout="")
    monkeypatch.setattr(repos_module.subprocess, "run", lambda *_, **__: failure)
    assert repos_module._head(str(tmp_path)) is None

    monkeypatch.setattr(
        repos_module.subprocess,
        "run",
        lambda *_, **__: (_ for _ in ()).throw(OSError("git unavailable")),
    )
    assert repos_module._head(str(tmp_path)) is None


def test_run_pipeline_emits_early_ready_notice_and_updates_progress(
    tmp_path: Path,
) -> None:
    output = io.StringIO()
    out = Console(file=output, force_terminal=False, width=120)
    result = IndexResult(
        repo_id="repo-id",
        name="demo",
        num_files=1,
        num_chunks=400,
        languages=["Python"],
        head_sha="a1b2c3",
    )

    class Pipeline:
        def index(self, *_args: Any, **_kwargs: Any) -> IndexResult:
            callback = _args[3]
            callback(IndexProgress(stage="ready", current=400, total=400))
            callback(IndexProgress(stage="done", current=400, total=400))
            return result

    state = SimpleNamespace(pipeline=Pipeline())
    assert repos_module._run_pipeline(state, str(tmp_path), "repo-id", None, False, out) is result
    assert "can be asked about now" in output.getvalue()


def test_index_target_indexes_an_existing_folder_and_reports_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    result = IndexResult(
        repo_id="repo-id",
        name="demo",
        num_files=2,
        num_chunks=4,
        languages=["Python"],
        head_sha="a1b2c3",
        changed_files=1,
        full_rebuild=False,
    )
    received: list[tuple[Any, ...]] = []

    def run_pipeline(*args: Any, **_kwargs: Any) -> IndexResult:
        received.append(args)
        return result

    monkeypatch.setattr(repos_module, "_run_pipeline", run_pipeline)
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    out = Console(file=io.StringIO(), force_terminal=False, width=120)

    returned = repos_module.index_target(state, str(folder), out=out)
    assert returned is record
    assert received[0][1:5] == (str(folder), None, None, False)
    rendered = out.file.getvalue()
    assert "demo" in rendered
    assert "changed" in rendered


def test_index_target_rejects_unknown_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = SimpleNamespace(list_repos=lambda: [])
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, "no-such-repo", out=out)
    assert raised.value.exit_code == 1


def test_index_target_rejects_unsafe_clone_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = __import__("glowfin.api.security", fromlist=[""])
    monkeypatch.setattr(security, "is_safe_clone_url", lambda _: False)
    metadata = SimpleNamespace(list_repos=lambda: [])
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, "http://example.com/acme/demo.git", out=out)
    assert raised.value.exit_code == 2


def test_index_target_supports_snapshot_ref_and_removes_replaced_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    old_snapshot = tmp_path / "old-snapshot"
    old_snapshot.mkdir()
    record = _repo("repo-id", "demo@main", old_snapshot)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    result = IndexResult(
        repo_id="repo-id",
        name="demo@main",
        num_files=2,
        num_chunks=4,
        languages=["Python"],
        head_sha="b2c3d4",
    )
    received: list[tuple[Any, ...]] = []

    def run_pipeline(*args: Any, **_kwargs: Any) -> IndexResult:
        received.append(args)
        return result

    monkeypatch.setattr(repos_module, "_run_pipeline", run_pipeline)
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(snapshots, "checkout_ref", lambda *_: (snapshot, "b2c3d4e"))
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: True)
    monkeypatch.setattr(snapshots, "snapshot_origins", lambda *_: [str(folder)])
    out = Console(file=io.StringIO(), force_terminal=False, width=120)

    returned = repos_module.index_target(state, str(folder), ref="main", out=out)
    assert returned is record
    assert not old_snapshot.exists()
    assert snapshot.exists()
    assert received[0][1:5] == (str(snapshot), "repo-id", "demo@main", False)
    rendered = out.file.getvalue()
    assert "Indexing main" in rendered
    assert "demo@main" in rendered


def test_remove_command_removes_metadata_and_preserves_external_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        list_conversations=lambda _repo_id: [object()],
    )
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)

    sources = __import__("glowfin.storage.sources", fromlist=[""])
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(sources, "is_clone", lambda *_: False)
    removed: list[tuple[Any, ...]] = []
    monkeypatch.setattr(sources, "remove_repo", lambda *args: removed.append(args))
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: False)

    output = io.StringIO()
    monkeypatch.setattr(repos_module.console, "print", lambda text: output.write(str(text)))

    repos_module.remove("demo", yes=True)
    assert removed == [(metadata, config.data_dir, record)]


def test_status_command_reports_json_without_rendering_grid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    record.status = "ready"
    metadata = SimpleNamespace(
        list_conversations=lambda _repo_id: [],
        latest_drift_report=lambda _repo_id: None,
        latest_drift_report_time=lambda _repo_id: None,
    )
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)
    config_module = __import__("glowfin.config", fromlist=[""])
    config = SimpleNamespace(data_dir=tmp_path / "data")
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(
        repos_module,
        "repo_json",
        lambda *_: {
            "folder_exists": True,
            "name": "demo",
            "id": "repo-id",
        },
    )
    monkeypatch.setattr(repos_module, "_head", lambda *_: "abcdef123")
    emitted: list[Any] = []
    monkeypatch.setattr(repos_module, "emit_json", lambda data: emitted.append(data))

    repos_module.status("demo", json_out=True)
    assert emitted[0]["name"] == "demo"
    assert emitted[0]["head_sha"] == "abcdef123"
    assert emitted[0]["conversations"] == 0
    assert emitted[0]["drift"] is None


def test_index_target_without_target_indexes_git_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "project"
    repo_root.mkdir()
    record = _repo("repo-id", "project", repo_root)
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    monkeypatch.setattr(sources, "git_root", lambda _cwd: repo_root)
    result = IndexResult(
        repo_id="repo-id",
        name="project",
        num_files=1,
        num_chunks=1,
        languages=["Python"],
        head_sha="abc",
        full_rebuild=True,
    )
    received: list[tuple[Any, ...]] = []

    def run_pipeline(*args: Any, **_kwargs: Any) -> IndexResult:
        received.append(args)
        return result

    monkeypatch.setattr(repos_module, "_run_pipeline", run_pipeline)
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    assert repos_module.index_target(state, None, out=out) is record
    assert received[0][1] == str(repo_root)


def test_index_target_existing_url_pulls_or_reports_pull_problem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "clone"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    security = __import__("glowfin.api.security", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    monkeypatch.setattr(security, "is_safe_clone_url", lambda _: True)
    monkeypatch.setattr(_common, "match_or_exit", lambda *_: record)
    monkeypatch.setattr(sources, "is_clone", lambda *_: True)
    monkeypatch.setattr(sources, "update_clone", lambda *_: "offline")
    warnings: list[str] = []
    monkeypatch.setattr(repos_module.err, "print", lambda text: warnings.append(str(text)))
    result = IndexResult(
        repo_id="repo-id",
        name="demo",
        num_files=1,
        num_chunks=2,
        languages=["Python"],
        head_sha="abc",
    )
    monkeypatch.setattr(repos_module, "_run_pipeline", lambda *_args, **_kwargs: result)
    out_output = io.StringIO()
    out = Console(file=out_output, force_terminal=False, width=120)
    assert repos_module.index_target(state, "https://github.com/acme/demo.git", out=out) is record
    assert any("Couldn't pull" in warning for warning in warnings)


def test_index_target_new_url_clones_and_handles_clone_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = __import__("glowfin.api.security", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    monkeypatch.setattr(security, "is_safe_clone_url", lambda _: True)
    monkeypatch.setattr(repos_module, "match_repo", lambda *_: None)
    monkeypatch.setattr(sources, "repo_name_from_url", lambda _: "demo")
    folder = tmp_path / "clone"
    monkeypatch.setattr(sources, "clone_dir", lambda *_: folder)
    monkeypatch.setattr(sources, "is_clone", lambda *_: False)
    monkeypatch.setattr(sources, "clone_repository", lambda *_: folder.mkdir())

    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    result = IndexResult(
        repo_id="repo-id",
        name="demo",
        num_files=1,
        num_chunks=2,
        languages=["Python"],
        head_sha="abc",
    )
    monkeypatch.setattr(repos_module, "_run_pipeline", lambda *_args, **_kwargs: result)
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    assert repos_module.index_target(state, "https://github.com/acme/demo.git", out=out) is record


def test_index_target_missing_indexed_folder_and_index_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "missing"
    record = _repo("repo-id", "missing", missing)
    metadata = SimpleNamespace(list_repos=lambda: [record])
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    monkeypatch.setattr(_common, "match_or_exit", lambda *_: record)
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, "missing", out=out)
    assert raised.value.exit_code == 1

    existing = tmp_path / "existing"
    existing.mkdir()
    record.source = str(existing)
    pipeline = __import__("glowfin.storage.pipeline", fromlist=["IndexBusyError"])
    monkeypatch.setattr(
        repos_module,
        "_run_pipeline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(pipeline.IndexBusyError("index busy")),
    )
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, "missing", out=out)
    assert raised.value.exit_code == 1


def test_index_target_keyboard_interrupt_reports_ready_and_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    record.status = "ready"
    record.num_chunks = 100
    record.vectors_pending = 20
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        find_repo_by_source=lambda _source: record,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    monkeypatch.setattr(
        repos_module,
        "_run_pipeline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    out_output = io.StringIO()
    out = Console(file=out_output, force_terminal=False, width=120)
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, str(folder), out=out)
    assert raised.value.exit_code == 130
    assert "can be asked about" in out_output.getvalue()


def test_remove_command_refuses_in_noninteractive_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _repo("repo-id", "demo", tmp_path)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        list_conversations=lambda _repo_id: [],
    )
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)
    monkeypatch.setattr(_common, "interactive", lambda: False)
    monkeypatch.setattr(sources, "is_clone", lambda *_: False)
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: False)
    with pytest.raises(typer.Exit) as raised:
        repos_module.remove("demo", yes=False)
    assert raised.value.exit_code == 2


def test_status_command_renders_drift_head_and_error_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    record.status = "error"
    record.error = "parser failed"
    record.head_sha = "oldcommit"
    record.num_files = 3
    record.num_chunks = 12
    record.languages = ["Python"]
    record.updated_at = "2026-10-01T00:00:00+00:00"
    metadata = SimpleNamespace(
        list_conversations=lambda _repo_id: [object(), object()],
        latest_drift_report=lambda _repo_id: {"counts": {"contradicted": 1, "stale": 2}},
        latest_drift_report_time=lambda _repo_id: "2026-10-07T00:00:00+00:00",
    )
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)
    monkeypatch.setattr(
        repos_module,
        "repo_json",
        lambda *_: {
            "folder_exists": True,
            "name": "demo",
            "id": "repo-id",
            "web_url": "https://github.com/acme/demo",
            "problem": "rebuild required",
        },
    )
    monkeypatch.setattr(repos_module, "_head", lambda *_: "newcommit")
    monkeypatch.setattr(repos_module, "_state_label", lambda *_: "[red]failed[/red]")
    output = io.StringIO()
    monkeypatch.setattr(
        repos_module,
        "console",
        Console(file=output, force_terminal=False, color_system=None, width=120),
    )

    repos_module.status("demo", json_out=False)
    text = output.getvalue()
    assert "parser failed" in text
    assert "3 problems" in text
    assert "The checkout is now at" in text


def test_remove_command_confirmation_cancel_and_remove_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "clone"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        list_conversations=lambda _repo_id: [object()],
    )
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)
    monkeypatch.setattr(_common, "interactive", lambda: True)
    monkeypatch.setattr(sources, "is_clone", lambda *_: True)
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: False)
    removed: list[tuple[Any, ...]] = []
    monkeypatch.setattr(sources, "remove_repo", lambda *args: removed.append(args))

    messages: list[str] = []
    monkeypatch.setattr(repos_module.err, "print", lambda text: messages.append(str(text)))
    monkeypatch.setattr(repos_module.typer, "confirm", lambda *_, **__: False)
    with pytest.raises(typer.Exit) as raised:
        repos_module.remove("demo", yes=False)
    assert raised.value.exit_code == 1
    assert any("Nothing was removed" in message for message in messages)
    assert removed == []

    monkeypatch.setattr(repos_module.typer, "confirm", lambda *_, **__: True)
    repos_module.remove("demo", yes=False)
    assert removed == [(metadata, config.data_dir, record)]


def test_remove_refuses_a_repository_subfolder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = tmp_path / "repository"
    subfolder = repository / "src"
    subfolder.mkdir(parents=True)
    record = _repo("repo-id", "repository", repository)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        list_conversations=lambda _repo_id: [],
    )
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)
    monkeypatch.setattr(sources, "is_clone", lambda *_: False)
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: False)
    removed: list[tuple[Any, ...]] = []
    monkeypatch.setattr(sources, "remove_repo", lambda *args: removed.append(args))

    with pytest.raises(typer.Exit) as raised:
        repos_module.remove(str(subfolder), yes=True)

    assert raised.value.exit_code == 2
    assert removed == []


def test_index_target_snapshot_error_and_clone_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    metadata = SimpleNamespace(list_repos=lambda: [])
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])

    class SnapshotError(Exception):
        pass

    monkeypatch.setattr(snapshots, "SnapshotError", SnapshotError)
    monkeypatch.setattr(
        snapshots, "checkout_ref", lambda *_: (_ for _ in ()).throw(SnapshotError("bad ref"))
    )
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, str(folder), ref="missing", out=out)
    assert raised.value.exit_code == 1

    security = __import__("glowfin.api.security", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    monkeypatch.setattr(security, "is_safe_clone_url", lambda _: True)
    monkeypatch.setattr(repos_module, "match_repo", lambda *_: None)
    monkeypatch.setattr(sources, "repo_name_from_url", lambda _: "demo")
    monkeypatch.setattr(sources, "clone_dir", lambda *_: tmp_path / "clone")

    class CloneError(Exception):
        pass

    monkeypatch.setattr(sources, "CloneError", CloneError)
    monkeypatch.setattr(
        sources, "clone_repository", lambda *_: (_ for _ in ()).throw(CloneError("clone failed"))
    )
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, "https://github.com/acme/demo.git", out=out)
    assert raised.value.exit_code == 1


def test_index_target_result_summaries_cover_changed_embedded_and_up_to_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    out_output = io.StringIO()
    out = Console(file=out_output, force_terminal=False, width=120)

    summaries = [
        (
            IndexResult(
                "repo-id",
                "demo",
                1,
                2,
                ["Python"],
                "abc",
                changed_files=2,
                removed_files=1,
                full_rebuild=False,
            ),
            "changed",
        ),
        (
            IndexResult(
                "repo-id", "demo", 1, 2, ["Python"], "abc", embedded_chunks=3, full_rebuild=False
            ),
            "embedding",
        ),
        (IndexResult("repo-id", "demo", 1, 2, ["Python"], "abc", full_rebuild=False), "up to date"),
    ]
    for result, expected in summaries:
        out_output.seek(0)
        out_output.truncate()
        monkeypatch.setattr(
            repos_module, "_run_pipeline", lambda *_args, result=result, **_kwargs: result
        )
        repos_module.index_target(state, str(folder), out=out)
        rendered = out_output.getvalue()
        assert result.name in rendered
        assert expected in rendered


def test_index_target_existing_clone_folder_reports_update_problem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "clone"
    (folder / ".git").mkdir(parents=True)
    record = _repo("repo-id", "demo", folder)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    security = __import__("glowfin.api.security", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    monkeypatch.setattr(security, "is_safe_clone_url", lambda _: True)
    monkeypatch.setattr(_common, "match_or_exit", lambda *_: record)
    monkeypatch.setattr(sources, "is_clone", lambda *_: True)
    monkeypatch.setattr(sources, "update_clone", lambda *_: "network unavailable")
    result = IndexResult("repo-id", "demo", 1, 2, ["Python"], "abc")
    monkeypatch.setattr(repos_module, "_run_pipeline", lambda *_args, **_kwargs: result)
    messages: list[str] = []
    monkeypatch.setattr(repos_module.err, "print", lambda text: messages.append(str(text)))
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    assert repos_module.index_target(state, "https://github.com/acme/demo.git", out=out) is record
    assert any("network unavailable" in message for message in messages)


def test_index_target_ref_resets_existing_repo_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    record = _repo("repo-id", "demo", snapshot)
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(snapshots, "checkout_ref", lambda *_: (snapshot, "abcdef123456"))
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: True)
    result = IndexResult("repo-id", "demo", 1, 2, ["Python"], "abcdef")
    monkeypatch.setattr(repos_module, "_run_pipeline", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(_common, "match_or_exit", lambda *_: record)
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    assert repos_module.index_target(state, "demo", ref="main", out=out) is record


def test_index_target_keyboard_interrupt_without_ready_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    record.status = "pending"
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        find_repo_by_source=lambda _source: record,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    monkeypatch.setattr(
        repos_module,
        "_run_pipeline",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    out_output = io.StringIO()
    out = Console(file=out_output, force_terminal=False, width=120)
    with pytest.raises(typer.Exit) as raised:
        repos_module.index_target(state, str(folder), out=out)
    assert raised.value.exit_code == 130
    assert "Stopped before" in out_output.getvalue()


def test_status_reports_checkout_and_meaning_search_rendering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    record.status = "ready"
    record.head_sha = "oldcommit"
    record.num_chunks = 100
    record.vectors_pending = 20
    record.updated_at = "2026-10-01T00:00:00+00:00"
    metadata = SimpleNamespace(
        list_conversations=lambda _repo_id: [],
        latest_drift_report=lambda _repo_id: {"counts": {"contradicted": 1, "stale": 2}},
        latest_drift_report_time=lambda _repo_id: "2026-10-07T00:00:00+00:00",
    )
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(_common, "metadata_store", lambda: metadata)
    monkeypatch.setattr(_common, "resolve_repo", lambda *_: record)
    monkeypatch.setattr(
        repos_module,
        "repo_json",
        lambda *_: {
            "folder_exists": True,
            "name": "demo",
            "id": "repo-id",
            "web_url": None,
            "problem": None,
        },
    )
    monkeypatch.setattr(repos_module, "_state_label", lambda *_: "[green]ready[/green]")
    monkeypatch.setattr(repos_module, "_head", lambda *_: "newcommit")
    output = io.StringIO()
    monkeypatch.setattr(
        repos_module,
        "console",
        Console(file=output, force_terminal=False, color_system=None, width=120),
    )

    repos_module.status("demo", json_out=False)
    text = output.getvalue()
    assert "The checkout is now at" in text
    assert "3 problems" in text


def test_list_repos_marks_repository_containing_current_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    record = _repo("repo-id", "demo", folder)
    config = SimpleNamespace(data_dir=tmp_path / "data")
    config_module = __import__("glowfin.config", fromlist=[""])
    monkeypatch.setattr(config_module, "get_config", lambda: config)
    monkeypatch.setattr(
        _common, "metadata_store", lambda: SimpleNamespace(list_repos=lambda: [record])
    )
    monkeypatch.setattr(repos_module, "repo_at", lambda *_: record)
    monkeypatch.setattr(repos_module, "print_table", lambda *_: None)
    messages: list[str] = []
    monkeypatch.setattr(repos_module.console, "print", lambda text: messages.append(str(text)))

    repos_module.list_repos(json_out=False)
    assert any("current folder" in message for message in messages)


def test_index_target_existing_clone_checkout_reports_update_problem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    record = _repo("old-id", "demo", clone)
    metadata = SimpleNamespace(
        list_repos=lambda: [],
        get_repo=lambda repo_id: record if repo_id == "repo-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    security = __import__("glowfin.api.security", fromlist=[""])
    sources = __import__("glowfin.storage.sources", fromlist=[""])
    monkeypatch.setattr(security, "is_safe_clone_url", lambda _: True)
    monkeypatch.setattr(repos_module, "match_repo", lambda *_: None)
    monkeypatch.setattr(sources, "repo_name_from_url", lambda _: "demo")
    monkeypatch.setattr(sources, "clone_dir", lambda *_: clone)
    monkeypatch.setattr(sources, "update_clone", lambda *_: "offline")
    messages: list[str] = []
    monkeypatch.setattr(repos_module.err, "print", lambda text: messages.append(str(text)))
    result = IndexResult("repo-id", "demo", 1, 2, ["Python"], "abc")
    monkeypatch.setattr(repos_module, "_run_pipeline", lambda *_args, **_kwargs: result)
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    assert repos_module.index_target(state, "https://github.com/acme/demo.git", out=out) is record
    assert any("Couldn't pull" in message for message in messages)


def test_index_target_ref_existing_repo_uses_new_repo_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    record = _repo("existing-id", "demo", snapshot)
    metadata = SimpleNamespace(
        list_repos=lambda: [record],
        get_repo=lambda repo_id: record if repo_id == "existing-id" else None,
    )
    state = SimpleNamespace(metadata=metadata, data_dir=tmp_path / "data")
    monkeypatch.setattr(repos_module, "match_repo", lambda *_: record)
    snapshots = __import__("glowfin.storage.snapshots", fromlist=[""])
    monkeypatch.setattr(snapshots, "checkout_ref", lambda *_: (snapshot, "abcdef123456"))
    monkeypatch.setattr(snapshots, "is_snapshot", lambda *_: True)
    result = IndexResult("existing-id", "demo", 1, 2, ["Python"], "abcdef")
    received: list[Any] = []

    def run_pipeline(*args: Any, **_kwargs: Any) -> IndexResult:
        received.append(args[2])
        return result

    monkeypatch.setattr(repos_module, "_run_pipeline", run_pipeline)
    out = Console(file=io.StringIO(), force_terminal=False, width=120)
    assert repos_module.index_target(state, "demo", ref="main", out=out) is record
    assert received == [None]
