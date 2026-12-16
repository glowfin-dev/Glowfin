"""CLI commands for repositories, conversations, settings and setup (fake models and LLM)."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from glowfin import __version__, cli
from glowfin import config as config_module
from glowfin.cli import _common, warm
from glowfin.config import credentials_path, get_config
from glowfin.server import create_app
from glowfin.storage.paths import data_fingerprint
from tests.e2e.conftest import index_demo, make_state

_ANSWER = "The handle_route function dispatches to resolve [C1:1-2]."


@pytest.fixture
def indexed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """A demo repository indexed with fake models, in the data folder the CLI reads."""
    state = make_state(tmp_path, _ANSWER)
    repo_id = index_demo(state, tmp_path)
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    monkeypatch.setattr(config_module, "_TOML_CANDIDATES", (tmp_path / ".glowfin.toml",))
    for var in ("GROQ_API_KEY", "GLOWFIN_LLM_BACKEND", "GLOWFIN_LLM_MODEL", "GLOWFIN_LLM_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GLOWFIN_DATA_DIR", str(state.data_dir))
    monkeypatch.chdir(tmp_path)
    get_config.cache_clear()
    return state, repo_id


def run(*args: str, input: str | None = None) -> Any:
    return CliRunner().invoke(cli.app, list(args), input=input)


_AsyncClient = httpx.AsyncClient


def asgi_get(app: Any, path: str) -> httpx.Response:
    """A plain GET against the app, as a CLI on this machine would send it."""

    async def get() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with _AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            return await client.get(path)

    return asyncio.run(get())


def test_version_prints_the_installed_version() -> None:
    for flag in ("--version", "-V"):
        result = CliRunner().invoke(cli.app, [flag])
        assert result.exit_code == 0
        assert result.output.strip() == f"glowfin {__version__}"


def test_list_and_status(indexed: tuple[Any, str]) -> None:
    _, repo_id = indexed
    listed = run("list")
    assert listed.exit_code == 0, listed.output
    assert "demo" in listed.output and repo_id[:8] in listed.output
    data = json.loads(run("list", "--json").stdout)
    assert [(r["id"], r["folder_exists"]) for r in data] == [(repo_id, True)]

    shown = run("status", "demo")
    assert shown.exit_code == 0, shown.output
    assert "Conversations" in shown.output and "never (run: glowfin drift" in shown.output
    status = json.loads(run("status", repo_id[:6], "--json").stdout)
    assert status["name"] == "demo" and status["conversations"] == 0


def test_commands_find_the_repository_from_the_current_folder(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path / "demo")
    result = run("ask", "how does routing work", "--json")
    assert result.exit_code == 0, result.output
    answer = json.loads(result.stdout)
    assert answer["repo"]["name"] == "demo"
    assert "[router.py:1-2]" in answer["answer"]
    assert answer["citations"][0]["file"] == "router.py"
    assert answer["grounding"]["sentences"]


def test_ask_saves_a_conversation(indexed: tuple[Any, str]) -> None:
    state, repo_id = indexed
    answer = json.loads(run("ask", "how does routing work", "-r", "demo", "--json").stdout)
    (conversation,) = state.metadata.list_conversations(repo_id)
    assert conversation.id == answer["conversation_id"]
    roles = [m.role for m in state.metadata.list_messages(conversation.id)]
    assert roles == ["user", "assistant"]


def test_an_unindexed_folder_explains_how_to_index_it(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    monkeypatch.chdir(other)
    result = run("ask", "anything")
    assert result.exit_code == 1
    assert "isn't indexed yet" in result.stderr
    assert f"glowfin index {other}" in result.stderr


def test_chat_keeps_one_conversation_and_continues_it(indexed: tuple[Any, str]) -> None:
    state, repo_id = indexed
    result = run("chat", "demo", input="how does routing work\n/deep\n/help\nand resolve?\n")
    assert result.exit_code == 0, result.output
    assert result.output.count("dispatches to resolve [router.py:1-2].") == 2
    assert "Deep search on." in result.output and "/new" in result.output
    assert "glowfin chat -c" in result.output
    (conversation,) = state.metadata.list_conversations(repo_id)
    messages = state.metadata.list_messages(conversation.id)
    assert [m.role for m in messages] == ["user", "assistant"] * 2
    assert messages[3].meta.get("deep") is True

    again = run("chat", "demo", "--continue", input="one more\n/exit\n")
    assert again.exit_code == 0, again.output
    assert "Continuing" in again.output and "(2 questions so far)" in again.output
    assert len(state.metadata.list_conversations(repo_id)) == 1
    assert len(state.metadata.list_messages(conversation.id)) == 6

    fresh = run("chat", "demo", input="first\n/new\nsecond\n")
    assert fresh.exit_code == 0, fresh.output
    assert len(state.metadata.list_conversations(repo_id)) == 3


def test_index_by_name_updates_in_place(indexed: tuple[Any, str]) -> None:
    _, repo_id = indexed
    result = run("index", "demo", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["id"] == repo_id and data["status"] == "ready"
    assert "already up to date" in result.stderr
    unknown = run("index", "no-such-thing")
    assert unknown.exit_code == 1
    assert "neither a folder, a clone URL nor an indexed repository" in unknown.stderr


def test_remove_asks_first_and_leaves_the_folder(indexed: tuple[Any, str], tmp_path: Path) -> None:
    state, repo_id = indexed
    refused = run("remove", "demo")
    assert refused.exit_code == 2 and "--yes" in refused.stderr
    assert state.metadata.get_repo(repo_id) is not None
    removed = run("remove", "demo", "--yes")
    assert removed.exit_code == 0, removed.output
    assert "is not touched" in " ".join(removed.stdout.split())
    assert state.metadata.get_repo(repo_id) is None
    assert (tmp_path / "demo" / "router.py").is_file()
    assert "No repositories yet" in run("list").output


def test_config_set_show_unset(indexed: tuple[Any, str]) -> None:
    assert run("config", "set", "model", "llama-3.3-70b").exit_code == 0
    assert run("config", "set", "budget", "150,000").exit_code == 0
    assert run("config", "set", "drift.ci_mode", "yes").exit_code == 0
    shown = json.loads(run("config", "show", "--json").stdout)["settings"]
    assert shown["generation"]["llm_model"] == "llama-3.3-70b"
    assert shown["generation"]["daily_token_budget"] == 150_000
    assert shown["drift"]["ci_mode"] is True

    bad = run("config", "set", "editor", "notepad")
    assert bad.exit_code == 2 and "Can't set ui.editor" in bad.stderr
    assert run("config", "set", "nonsense", "1").exit_code == 2
    assert run("config", "set", "generation.nope", "1").exit_code == 2

    unset = run("config", "unset", "model")
    assert unset.exit_code == 0, unset.output
    assert "openai/gpt-oss-120b" in unset.stdout  # the default again
    text = run("config", "show").stdout
    assert 'llm_model = "openai/gpt-oss-120b"' in text and "daily_token_budget = 150000" in text


def test_config_set_key_reads_stdin_and_keeps_the_file_private(indexed: tuple[Any, str]) -> None:
    saved = run("config", "set-key", "groq", input="gsk_test_123\n")
    assert saved.exit_code == 0, saved.output
    assert "gsk_test_123" not in saved.output
    path = credentials_path()
    if sys.platform != "win32":  # Windows has no permission bits; the profile's ACL applies
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    keys = json.loads(run("config", "show", "--json").stdout)["keys"]
    assert keys["groq"] == {"variable": "GROQ_API_KEY", "set": True, "source": "saved"}
    assert run("config", "set-key", "ollama").exit_code == 2
    assert run("config", "set-key", "groq", "--remove").exit_code == 0
    assert "GROQ_API_KEY" not in path.read_text()


def test_doctor_reports_a_missing_key_and_the_index(indexed: tuple[Any, str]) -> None:
    result = run("doctor", "--offline", "--json")
    assert result.exit_code == 1  # no API key for the default backend
    checks = json.loads(result.stdout)
    by_area = {c["area"]: c for c in checks}
    llm = next(c for c in checks if c["area"].startswith("Language model"))
    assert llm["status"] == "fail" and "glowfin config set-key groq" in llm["hint"]
    assert by_area["Settings"]["status"] == "ok"
    assert any(c["area"].startswith("Repositor") for c in checks)

    run("config", "set-key", "groq", input="gsk_test_123\n")
    text = run("doctor", "--offline")
    assert "ready (not checked online)" in text.stdout


def test_doctor_checks_the_key_against_the_providers_model_list(
    indexed: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run("config", "set-key", "groq", input="gsk_test_123\n")
    seen: list[tuple[str, dict[str, str]]] = []

    def fake_get(url: str, headers: dict[str, str] | None = None, **_: object) -> httpx.Response:
        seen.append((url, headers or {}))
        if url.endswith("/api/health"):
            raise httpx.ConnectError("no server")
        return httpx.Response(200, json={"data": [{"id": "openai/gpt-oss-120b"}]})

    monkeypatch.setattr(httpx, "get", fake_get)
    checks = json.loads(run("doctor", "--json").stdout)
    llm = next(c for c in checks if c["area"].startswith("Language model"))
    assert llm["status"] == "ok" and "the model is available" in llm["message"]
    assert seen[0] == (
        "https://api.groq.com/openai/v1/models",
        {"Authorization": "Bearer gsk_test_123"},
    )


def test_doctor_checks_other_llm_backends_and_error_states(
    indexed: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "openai-compatible")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "local-model")
    get_config.cache_clear()
    missing_ep = json.loads(run("doctor", "--json").stdout)
    assert any("No endpoint is set." in c["message"] for c in missing_ep)

    monkeypatch.setenv("GLOWFIN_LLM_BASE_URL", "http://localhost:8080/v1")
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("down")))
    get_config.cache_clear()
    unreachable = json.loads(run("doctor", "--json").stdout)
    assert any(c["status"] == "warn" and "Couldn't reach openai-compatible" in c["message"] for c in unreachable)

    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "anthropic")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "claude-sonnet")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    seen_headers: list[dict[str, str]] = []

    def fake_ant(url: str, headers: dict[str, str] | None = None, **_: object) -> httpx.Response:
        seen_headers.append(headers or {})
        return httpx.Response(401, json={"error": "unauthorized"})

    monkeypatch.setattr(httpx, "get", fake_ant)
    get_config.cache_clear()
    rejected = json.loads(run("doctor", "--json").stdout)
    assert any(c["status"] == "fail" and "rejected the API key" in c["message"] for c in rejected)
    assert seen_headers[0]["x-api-key"] == "sk-ant-test"

    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "openai")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "gpt-missing")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.setattr(
        httpx, "get", lambda *a, **kw: httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})
    )
    get_config.cache_clear()
    missing_model = json.loads(run("doctor", "--json").stdout)
    assert any(c["status"] == "warn" and "doesn't list gpt-missing" in c["message"] for c in missing_model)

    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "ollama")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "qwen2.5")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: httpx.Response(
            200,
            json={"models": [{"name": "llama3:latest"}]},
            request=httpx.Request("GET", url),
        ),
    )
    get_config.cache_clear()
    not_pulled = json.loads(run("doctor", "--json").stdout)
    assert any(c["status"] == "fail" and "isn't pulled" in c["message"] for c in not_pulled)

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: httpx.Response(
            200,
            json={"models": [{"name": "qwen2.5:latest"}]},
            request=httpx.Request("GET", url),
        ),
    )
    pulled = json.loads(run("doctor", "--json").stdout)
    assert any(c["status"] == "ok" and "Ollama is running and has the model" in c["message"] for c in pulled)


def test_doctor_reports_data_model_repo_and_settings_states_and_fixes(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import shutil
    from types import SimpleNamespace

    from glowfin.cli import doctor as doctor_mod

    state, repo_id = indexed
    run("config", "set-key", "groq", input="gsk_test_123\n")

    # 1. Broken settings file stops early with a Settings failure
    bad_toml = tmp_path / ".glowfin.toml"
    bad_toml.write_text("not = [valid toml\n", encoding="utf-8")
    get_config.cache_clear()
    broken = run("doctor", "--offline")
    assert broken.exit_code == 1 and "The settings can't be read" in broken.stdout
    bad_toml.unlink()
    get_config.cache_clear()

    # 2. Missing local models + --fix downloads them, and reindexes an errored repo
    downloaded: list[str] = []
    monkeypatch.setattr("glowfin.models.is_cached", lambda spec: spec.name in downloaded)
    monkeypatch.setattr("glowfin.models.download", lambda spec: downloaded.append(spec.name))
    monkeypatch.setattr("glowfin.models.store.cached_files", lambda spec: {})
    monkeypatch.setattr("glowfin.cli.repos.index_target", lambda *a, **kw: SimpleNamespace(name="demo"))

    record = state.metadata.get_repo(repo_id)
    assert record is not None
    state.metadata.update_status(repo_id, "error", "boom")

    fixed = run("doctor", "--offline", "--fix")
    assert fixed.exit_code == 0
    assert len(downloaded) >= 1
    assert "Downloaded" in fixed.stderr and "Indexed demo again." in fixed.stderr

    # 3. Low disk warning + non-writable data dir + clean "Everything looks good."
    monkeypatch.setattr(
        shutil, "disk_usage", lambda p: SimpleNamespace(total=10**11, used=9**11, free=1024)
    )
    low_disk = json.loads(run("doctor", "--offline", "--json").stdout)
    assert any(c["area"] == "Data" and c["status"] == "warn" for c in low_disk)

    monkeypatch.setattr(
        os, "access", lambda p, mode: False if Path(p) == state.data_dir else True
    )
    no_write = json.loads(run("doctor", "--offline", "--json").stdout)
    assert any(c["area"] == "Data" and c["status"] == "fail" and "isn't writable" in c["message"] for c in no_write)
    monkeypatch.setattr(os, "access", lambda p, mode: True)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda p: SimpleNamespace(total=10**11, used=10**9, free=10**11)
    )

    # Clean offline state with all models cached, repo ready, web app built -> "Everything looks good."
    monkeypatch.setattr("glowfin.models.is_cached", lambda spec: True)
    monkeypatch.setattr("glowfin.models.store.cached_files", lambda spec: {})
    monkeypatch.setattr(doctor_mod, "_check_web_app", lambda: doctor_mod.Check("Web app", "ok", "Web app: built"))
    state.metadata.update_status(repo_id, "ready", None)
    ok_out = run("doctor", "--offline")
    assert ok_out.exit_code == 0 and "Everything looks good." in ok_out.stdout

    # 4. Repo states: old index problem, pending, missing folder, and no repos
    monkeypatch.setattr("glowfin.storage.health.index_problem", lambda cfg, r: "outdated index")
    outdated = json.loads(run("doctor", "--offline", "--json").stdout)
    assert any("outdated index" in c["message"] for c in outdated)

    monkeypatch.setattr("glowfin.storage.health.index_problem", lambda cfg, r: None)
    state.metadata.update_status(repo_id, "pending")
    pending = json.loads(run("doctor", "--offline", "--json").stdout)
    assert any("marked as being indexed" in c["message"] for c in pending)

    state.metadata.update_status(repo_id, "ready", None)
    shutil.rmtree(record.source)
    gone = json.loads(run("doctor", "--offline", "--json").stdout)
    assert any("no longer exists" in c["message"] for c in gone)

    state.metadata.delete_repo(repo_id)
    empty = json.loads(run("doctor", "--offline", "--json").stdout)
    assert any(c["area"] == "Repositories" and "No repositories indexed yet." in c["message"] for c in empty)


async def test_parse_sse_handles_comments_multiline_data_and_a_missing_last_blank() -> None:
    async def lines() -> Any:
        for line in (": ping", "event: token", 'data: {"text": "a"}', "", "event: done"):
            yield line
        yield 'data: {"x": 1}'

    events = [e async for e in warm.parse_sse(lines())]
    assert events == [
        {"event": "token", "data": '{"text": "a"}'},
        {"event": "done", "data": '{"x": 1}'},
    ]


def test_ask_answers_through_a_running_server(
    indexed: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `glowfin serve` running, `ask` streams from it and loads nothing itself."""
    state, repo_id = indexed
    app = create_app(state=state)

    def asgi_client(**kwargs: Any) -> httpx.AsyncClient:
        return _AsyncClient(transport=httpx.ASGITransport(app=app), **kwargs)

    def no_engine() -> None:
        raise AssertionError("the CLI loaded the engine although a server could answer")

    monkeypatch.setattr(
        httpx, "get", lambda url, **kw: asgi_get(app, url.replace("http://127.0.0.1:8000", ""))
    )
    monkeypatch.setattr(httpx, "AsyncClient", asgi_client)
    monkeypatch.setenv("GLOWFIN_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr("glowfin.api.engine.build_state", no_engine)

    assert warm.find_server(get_config()) == "http://127.0.0.1:8000"
    result = run("ask", "how does routing work", "-r", "demo", "--json")
    assert result.exit_code == 0, result.output
    answer = json.loads(result.stdout)
    assert "[router.py:1-2]" in answer["answer"]
    assert answer["conversation_id"] in {c.id for c in state.metadata.list_conversations(repo_id)}


def test_health_names_the_version_and_data_folder_only(indexed: tuple[Any, str]) -> None:
    state, _ = indexed
    data = asgi_get(create_app(state=state), "/api/health").json()
    assert data == {
        "name": "Glowfin",
        "version": __version__,
        "data": data_fingerprint(state.data_dir),
    }
    assert str(state.data_dir) not in json.dumps(data)


def test_index_a_url_clones_once_then_pulls(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess

    from glowfin.storage import sources

    url = "https://github.com/acme/widget"

    def fake_clone(remote: str, target: Path) -> None:
        shutil.copytree(tmp_path / "demo", target)
        subprocess.run(["git", "init", "-q", str(target)], check=True)
        subprocess.run(["git", "-C", str(target), "remote", "add", "origin", remote], check=True)

    pulls: list[Path] = []
    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: pulls.append(source))

    first = json.loads(run("index", url, "--json").stdout)
    assert first["name"] == "widget" and first["web_url"] == url
    assert Path(first["source"]).parent == Path(get_config().data_dir) / "clones"

    again = run("index", url, "--json")
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout)["id"] == first["id"]
    assert pulls == [Path(first["source"])]
    assert json.loads(run("status", "acme/widget", "--json").stdout)["id"] == first["id"]

    removed = run("remove", "widget", "--yes")
    assert removed.exit_code == 0, removed.stderr
    assert "copy of the code Glowfin made is deleted" in " ".join(removed.stdout.split())
    assert not Path(first["source"]).exists()
    assert (tmp_path / "demo").is_dir()


def _git(*args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


def _commit_all(folder: Path, message: str) -> None:
    _git("-C", str(folder), "add", "-A")
    _git("-C", str(folder), "commit", "-q", "-m", message)


def test_a_version_of_a_url_is_named_after_it_and_removed_with_its_clone(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from glowfin.storage import sources

    url = "https://github.com/acme/widget"

    def fake_clone(remote: str, target: Path) -> None:
        shutil.copytree(tmp_path / "demo", target)
        _git("init", "-q", "-b", "main", str(target))
        _commit_all(target, "first")

    pulls: list[Path] = []
    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: pulls.append(source))

    first = run("index", url, "--ref", "main", "--json")
    assert first.exit_code == 0, first.output
    version = json.loads(first.stdout)
    clone = Path(get_config().data_dir) / "clones" / version["id"]
    assert version["name"] == "widget@main" and clone.is_dir()

    again = json.loads(run("index", url, "--ref", "main", "--json").stdout)
    assert again["id"] == version["id"] and pulls == [clone]

    removed = run("remove", "widget@main", "--yes")
    assert removed.exit_code == 0, removed.output
    assert not clone.exists() and not Path(version["source"]).exists()


def test_a_branch_that_moved_updates_its_version(indexed: tuple[Any, str], tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "app.py").write_text("def start():\n    return 1\n")
    _git("init", "-q", "-b", "main", str(project))
    _commit_all(project, "first")

    first = json.loads(run("index", str(project), "--ref", "main", "--json").stdout)
    assert first["name"] == "proj@main"

    (project / "app.py").write_text("def start():\n    return 2\n")
    _commit_all(project, "second")
    moved = run("index", str(project), "--ref", "main", "--json")
    assert moved.exit_code == 0, moved.output
    second = json.loads(moved.stdout)

    assert second["id"] == first["id"] and second["source"] != first["source"]
    assert not Path(first["source"]).exists()
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("proj@main") == 1
