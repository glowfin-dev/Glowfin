"""CLI commands for repositories, conversations, settings and setup (fake models and LLM)."""

from __future__ import annotations

import asyncio
import io
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from glowfin import __version__, cli, models
from glowfin import config as config_module
from glowfin.cli import _common, doctor, warm
from glowfin.cli._common import configured_models, display_path
from glowfin.config import credentials_path, get_config, user_config_path
from glowfin.models import store as model_store
from glowfin.server import create_app
from glowfin.storage import metadata
from glowfin.storage.paths import data_fingerprint, repo_dir
from glowfin.utils.shell import shell_quote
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


def test_piped_tables_keep_long_names_whole(indexed: tuple[Any, str], tmp_path: Path) -> None:
    state, repo_id = indexed
    folder = tmp_path / "a-long-folder-name" / "another-long-folder-name" / "online-shop-backend"
    state.metadata.upsert_repo(repo_id, "online-shop-backend-service", str(folder), status="ready")
    listed = run("list")
    assert listed.exit_code == 0, listed.output
    assert "online-shop-backend-service" in listed.stdout
    assert display_path(folder) in listed.stdout
    assert "…" not in listed.stdout

    models = run("models", "list")
    assert models.exit_code == 0, models.output
    assert all(spec.name in models.stdout for spec in configured_models())
    assert "…" not in models.stdout

    model = "accounts/fireworks/models/" + "a-long-model-name-" * 4
    state.metadata.record_usage(
        "openai",
        model,
        "ask",
        {"prompt_tokens": 30, "cached_tokens": 10, "completion_tokens": 20, "calls": 1},
    )
    usage = run("usage")
    assert usage.exit_code == 0, usage.output
    assert model in usage.stdout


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
    assert f"glowfin index {shell_quote(str(other))}" in result.stderr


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


@pytest.fixture
def collision(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, str, str]:
    """Run from inside demo, which has a folder web/, with another repository named web."""
    state, demo_id = indexed
    (tmp_path / "demo" / "web").mkdir()
    other = tmp_path / "elsewhere" / "web"
    other.mkdir(parents=True)
    (other / "routes.py").write_text((tmp_path / "demo" / "router.py").read_text())
    web_id = state.pipeline.index(other, name="web").repo_id
    state.metadata.create_conversation("chat", demo_id, "About demo")
    state.metadata.save_drift_report(demo_id, {"counts": {}})
    monkeypatch.chdir(tmp_path / "demo")
    return state, demo_id, web_id


def test_status_prefers_a_name_to_a_subfolder(collision: tuple[Any, str, str]) -> None:
    result = run("status", "web", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["id"] == collision[2]


def test_ask_prefers_a_name_to_a_subfolder(collision: tuple[Any, str, str]) -> None:
    result = run("ask", "how does routing work", "--repo", "web", "--json")
    assert json.loads(result.stdout)["repo"]["name"] == "web", result.output


def test_remove_prefers_a_name_to_a_subfolder(collision: tuple[Any, str, str]) -> None:
    state, demo_id, web_id = collision
    state.metadata.create_conversation("web-chat", web_id, "About web")
    state.metadata.save_drift_report(web_id, {"counts": {}})
    assert repo_dir(state.data_dir, demo_id).exists()
    assert repo_dir(state.data_dir, web_id).exists()
    result = run("remove", "web", "--yes")
    assert result.exit_code == 0, result.output
    assert state.metadata.get_repo(web_id) is None
    assert not repo_dir(state.data_dir, web_id).exists()
    assert not state.metadata.list_conversations(web_id)
    assert state.metadata.latest_drift_report(web_id) is None
    assert state.metadata.get_repo(demo_id) is not None
    assert repo_dir(state.data_dir, demo_id).exists()
    assert len(state.metadata.list_conversations(demo_id)) == 1
    assert state.metadata.latest_drift_report(demo_id) is not None


@pytest.mark.parametrize(
    ("cwd", "target"), [("", "demo/svc"), ("", "demo/router.py"), ("demo/svc", ".")]
)
def test_remove_refuses_a_path_inside_a_repository(
    indexed: tuple[Any, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cwd: str,
    target: str,
) -> None:
    state, repo_id = indexed
    (tmp_path / "demo" / "svc").mkdir()
    state.metadata.create_conversation("chat", repo_id, "About demo")
    state.metadata.save_drift_report(repo_id, {"counts": {}})
    source = tmp_path / "demo" / "router.py"
    contents = source.read_text()
    assert repo_dir(state.data_dir, repo_id).exists()
    monkeypatch.chdir(tmp_path / cwd)
    result = run("remove", target, "--yes")
    assert result.exit_code == 2, result.output
    assert f"all of demo: glowfin remove {repo_id[:8]}" in " ".join(result.stderr.split())
    assert state.metadata.get_repo(repo_id) is not None
    assert repo_dir(state.data_dir, repo_id).exists()
    assert len(state.metadata.list_conversations(repo_id)) == 1
    assert state.metadata.latest_drift_report(repo_id) is not None
    assert source.read_text() == contents


@pytest.mark.parametrize("target", ["demo/svc", "demo/router.py"])
def test_remove_refuses_a_symlink_to_a_path_inside_a_repository(
    indexed: tuple[Any, str], tmp_path: Path, target: str
) -> None:
    state, repo_id = indexed
    (tmp_path / "demo" / "svc").mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path / target, target_is_directory=target.endswith("svc"))
    except OSError as exc:
        pytest.skip(f"Cannot create a symlink: {exc}")
    state.metadata.create_conversation("chat", repo_id, "About demo")
    state.metadata.save_drift_report(repo_id, {"counts": {}})
    source = tmp_path / "demo" / "router.py"
    contents = source.read_text()
    assert repo_dir(state.data_dir, repo_id).exists()

    result = run("remove", str(link), "--yes")

    assert result.exit_code == 2, result.output
    assert state.metadata.get_repo(repo_id) is not None
    assert repo_dir(state.data_dir, repo_id).exists()
    assert len(state.metadata.list_conversations(repo_id)) == 1
    assert state.metadata.latest_drift_report(repo_id) is not None
    assert source.read_text() == contents


def test_remove_accepts_a_symlink_to_an_indexed_root(
    indexed: tuple[Any, str], tmp_path: Path
) -> None:
    state, repo_id = indexed
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path / "demo", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Cannot create a symlink: {exc}")

    result = run("remove", str(link), "--yes")

    assert result.exit_code == 0, result.output
    assert state.metadata.get_repo(repo_id) is None
    assert (tmp_path / "demo" / "router.py").exists()


def test_remove_an_indexed_nested_root_preserves_the_parent(
    indexed: tuple[Any, str], tmp_path: Path
) -> None:
    state, demo_id = indexed
    nested = tmp_path / "demo" / "nested"
    nested.mkdir()
    source = nested / "routes.py"
    source.write_text("def route():\n    return True\n")
    nested_id = state.pipeline.index(nested, name="nested").repo_id
    state.metadata.create_conversation("chat", demo_id, "About demo")
    state.metadata.save_drift_report(demo_id, {"counts": {}})
    assert repo_dir(state.data_dir, demo_id).exists()

    result = run("remove", str(nested), "--yes")

    assert result.exit_code == 0, result.output
    assert state.metadata.get_repo(nested_id) is None
    assert state.metadata.get_repo(demo_id) is not None
    assert repo_dir(state.data_dir, demo_id).exists()
    assert len(state.metadata.list_conversations(demo_id)) == 1
    assert state.metadata.latest_drift_report(demo_id) is not None
    assert source.read_text() == "def route():\n    return True\n"


def test_remove_without_a_name_works_from_a_subfolder(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, repo_id = indexed
    (tmp_path / "demo" / "svc").mkdir()
    monkeypatch.chdir(tmp_path / "demo" / "svc")
    result = run("remove", "--yes")
    assert result.exit_code == 0, result.output
    assert state.metadata.get_repo(repo_id) is None


def test_config_set_show_unset(indexed: tuple[Any, str]) -> None:
    assert run("config", "set", "model", "llama-3.3-70b").exit_code == 0
    assert run("config", "set", "budget", "150,000").exit_code == 0
    assert run("config", "set", "drift.ci_mode", "yes").exit_code == 0
    assert run("config", "set", "links.forge", "gitlab").exit_code == 0
    shown = json.loads(run("config", "show", "--json").stdout)["settings"]
    assert shown["generation"]["llm_model"] == "llama-3.3-70b"
    assert shown["generation"]["daily_token_budget"] == 150_000
    assert shown["drift"]["ci_mode"] is True
    assert shown["links"]["forge"] == "gitlab"
    assert run("config", "set", "links.forge", "forgejo").exit_code == 0
    shown = json.loads(run("config", "show", "--json").stdout)["settings"]
    assert shown["links"]["forge"] == "gitea"
    assert run("config", "unset", "links.forge").exit_code == 0
    shown = json.loads(run("config", "show", "--json").stdout)["settings"]
    assert shown["links"]["forge"] is None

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
    assert llm["status"] == "fail"
    assert llm["message"] == "No API key for groq."
    assert "glowfin config set-key groq" in llm["hint"]
    assert by_area["Settings"]["status"] == "ok"
    assert any(c["area"].startswith("Repositor") for c in checks)

    run("config", "set-key", "groq", input="gsk_test_123\n")
    text = run("doctor", "--offline")
    assert "ready (not checked online)" in text.stdout


def test_a_projects_server_is_refused_until_allowed(
    indexed: tuple[Any, str], tmp_path: Path
) -> None:
    url = "https://llm.example/v1"
    (tmp_path / ".glowfin.toml").write_text(
        f'[generation]\nllm_backend = "openai-compatible"\nbase_url = "{url}"\n'
    )
    get_config.cache_clear()
    checks = json.loads(run("doctor", "--offline", "--json").stdout)
    refused = next(c for c in checks if "haven't allowed" in c["message"])
    assert refused["status"] == "fail"
    assert f"glowfin config set allowed_endpoints {url}" in refused["hint"]
    assert "haven't allowed" in run("config", "show").output

    assert run("config", "set", "allowed_endpoints", url).exit_code == 0
    assert "haven't allowed" not in run("config", "show").output
    assert get_config().generation.base_url == url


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


def test_doctor_reports_invalid_settings(indexed: tuple[Any, str]) -> None:
    path = user_config_path()
    path.write_text("[generation", encoding="utf-8")

    result = run("doctor", "--offline", "--json")

    assert result.exit_code == 1, result.output
    version, settings = json.loads(result.stdout)
    assert version["area"] == "Glowfin"
    assert settings["area"] == "Settings"
    assert settings["status"] == "fail"
    assert settings["message"].startswith("The settings can't be read:")
    assert f"Fix or remove {display_path(path)}" in settings["hint"]
    assert settings["fixable"] is False


def test_doctor_warns_when_the_provider_does_not_list_the_model(
    indexed: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://llm.example/v1"
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "openai-compatible")
    monkeypatch.setenv("GLOWFIN_LLM_BASE_URL", f"{url}/")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "demo")
    monkeypatch.delenv("GLOWFIN_LLM_API_KEY", raising=False)
    monkeypatch.setattr(warm, "find_server", lambda _: None)

    def fake_get(request_url: str, **_: object) -> httpx.Response:
        assert request_url == f"{url}/models"
        return httpx.Response(200, json={"data": [{"id": "other"}]})

    monkeypatch.setattr(httpx, "get", fake_get)
    result = run("doctor", "--json")

    assert result.exit_code == 0, result.output
    llm = next(c for c in json.loads(result.stdout) if c["area"].startswith("Language model"))
    assert llm["status"] == "warn" and llm["fixable"] is False
    assert llm["message"] == "The key works, but openai-compatible doesn't list demo."
    assert llm["hint"] == "Pick a listed model with: glowfin config set model <name>"


@pytest.mark.parametrize(
    ("name", "status", "exit_code"),
    [("other:latest", "fail", 1), ("demo:latest", "ok", 0)],
    ids=["missing", "pulled"],
)
def test_doctor_checks_whether_ollama_has_the_model(
    indexed: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    status: str,
    exit_code: int,
) -> None:
    url = "http://127.0.0.1:11434"
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "ollama")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "demo")
    monkeypatch.setenv("OLLAMA_BASE_URL", url)
    monkeypatch.setattr(warm, "find_server", lambda _: None)

    def fake_get(request_url: str, **_: object) -> httpx.Response:
        assert request_url == f"{url}/api/tags"
        return httpx.Response(
            200, request=httpx.Request("GET", request_url), json={"models": [{"name": name}]}
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    result = run("doctor", "--json")

    assert result.exit_code == exit_code, result.output
    llm = next(
        c for c in json.loads(result.stdout) if c["area"] == "Language model (ollama · demo)"
    )
    assert llm["status"] == status
    if status == "fail":
        assert llm["message"] == "Ollama is running but demo isn't pulled."
        assert llm["hint"] == "ollama pull demo"
        assert llm["fixable"] is False
    else:
        assert "Ollama is running and has the model" in llm["message"]


def test_doctor_downloads_only_the_missing_local_model_with_fix(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "ollama")
    missing = configured_models()[0]
    downloaded: list[models.ModelSpec] = []
    cached_file = tmp_path / "cached-model"
    cached_file.write_bytes(b"fake weights")

    def cached_files(spec: models.ModelSpec) -> dict[str, Path]:
        if spec == missing and spec not in downloaded:
            return {}
        return dict.fromkeys(spec.required_files, cached_file)

    monkeypatch.setattr(model_store, "cached_files", cached_files)
    monkeypatch.setattr(models, "download", downloaded.append)

    report = run("doctor", "--offline", "--json")

    assert report.exit_code == 0, report.output
    local = next(c for c in json.loads(report.stdout) if c["area"] == "Local models")
    assert local["status"] == "warn" and local["fixable"] is True
    assert missing.name.split("/")[-1] in local["message"]
    assert "glowfin doctor --fix" in local["hint"]
    assert downloaded == []

    repaired = run("doctor", "--offline", "--fix", "--json")

    assert repaired.exit_code == 0, repaired.output
    assert downloaded == [missing]
    assert "Downloaded 1 model(s)." in repaired.stderr
    local = next(c for c in json.loads(repaired.stdout) if c["area"] == "Local models")
    assert local["status"] == "ok" and local["fixable"] is False


def test_doctor_warns_when_the_data_disk_is_full(
    indexed: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = indexed
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "ollama")

    def disk_usage(path: Path) -> SimpleNamespace:
        assert path == state.data_dir
        return SimpleNamespace(free=0)

    monkeypatch.setattr(doctor, "shutil", SimpleNamespace(disk_usage=disk_usage))
    result = run("doctor", "--offline", "--json")

    assert result.exit_code == 0, result.output
    data = next(c for c in json.loads(result.stdout) if c["area"] == "Data")
    assert data["status"] == "warn" and data["fixable"] is False
    assert "0 MB free" in data["message"]
    assert data["hint"] == "Free some disk space: indexing needs room."


def test_doctor_rebuilds_an_old_index_with_fix(
    indexed: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, repo_id = indexed
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", "ollama")
    # Keep this repair focused on the index even if the model cache is empty.
    monkeypatch.setattr(model_store, "cached_files", lambda _: {})
    monkeypatch.setattr(models, "is_cached", lambda _: True)
    repo = state.metadata.get_repo(repo_id)
    assert repo is not None
    old_version = metadata.OLDEST_SERVED_FORMAT - 1
    with monkeypatch.context() as patch:
        patch.setattr(metadata, "INDEX_FORMAT_VERSION", old_version)
        state.metadata.mark_indexed(repo_id, repo.embedder, repo.index_settings)

    report = run("doctor", "--offline", "--json")

    assert report.exit_code == 0, report.output
    old = next(c for c in json.loads(report.stdout) if c["area"] == "Repository demo")
    assert old["status"] == "warn" and old["fixable"] is True
    assert "indexed by an older Glowfin release" in old["message"]
    assert old["hint"] == "glowfin doctor --fix"
    assert state.metadata.get_repo(repo_id).index_version == old_version

    repaired = run("doctor", "--offline", "--fix", "--json")

    assert repaired.exit_code == 0, repaired.output
    assert "built from scratch" in repaired.stderr
    assert "Indexed demo again." in repaired.stderr
    assert state.metadata.get_repo(repo_id).index_version == metadata.INDEX_FORMAT_VERSION
    repos = next(c for c in json.loads(repaired.stdout) if c["area"] == "Repositories")
    assert repos["status"] == "ok" and repos["fixable"] is False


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
        _git("-C", str(target), "remote", "add", "origin", remote)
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


def test_same_name_repos_keep_separate_ref_versions(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources

    ann_url = "https://github.com/ann/api"
    bob_url = "https://github.com/bob/api"
    cloned: list[str] = []

    def fake_clone(remote: str, target: Path) -> None:
        cloned.append(remote)
        target.mkdir(parents=True)
        owner = remote.rsplit("/", 2)[-2]
        (target / "app.py").write_text(f"OWNER = '{owner}'\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: None)

    ann_v1 = json.loads(run("index", ann_url, "--ref", "v1", "--json").stdout)
    bob_v1 = json.loads(run("index", bob_url, "--ref", "v1", "--json").stdout)
    assert cloned == [ann_url, bob_url]
    assert ann_v1["id"] != bob_v1["id"]
    assert ann_v1["name"] == "api@v1" and bob_v1["name"] == "api@v1"
    assert Path(ann_v1["source"]).is_dir() and Path(bob_v1["source"]).is_dir()
    assert "OWNER = 'ann'" in (Path(ann_v1["source"]) / "app.py").read_text()
    assert "OWNER = 'bob'" in (Path(bob_v1["source"]) / "app.py").read_text()

    # Re-indexing the same version of the same repo still updates it.
    ann_v1_again = json.loads(run("index", ann_url, "--ref", "v1", "--json").stdout)
    assert ann_v1_again["id"] == ann_v1["id"]
    assert cloned == [ann_url, bob_url]


def test_indexed_same_name_repos_do_not_overwrite_each_others_ref_version(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources

    ann_url = "https://github.com/ann/api"
    bob_url = "https://github.com/bob/api"

    def fake_clone(remote: str, target: Path) -> None:
        target.mkdir(parents=True)
        owner = remote.rsplit("/", 2)[-2]
        (target / "app.py").write_text(f"OWNER = '{owner}'\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: None)

    ann = json.loads(run("index", ann_url, "--json").stdout)
    bob = json.loads(run("index", bob_url, "--json").stdout)
    assert ann["id"] != bob["id"]
    assert ann["name"] == "api" and bob["name"] == "api"

    ann_v1 = json.loads(run("index", ann_url, "--ref", "v1", "--json").stdout)
    bob_v1 = json.loads(run("index", bob_url, "--ref", "v1", "--json").stdout)
    assert ann_v1["name"] == "api@v1" and bob_v1["name"] == "api@v1"
    assert ann_v1["id"] != bob_v1["id"]
    assert ann_v1["id"] not in (ann["id"], bob["id"])
    assert bob_v1["id"] not in (ann["id"], bob["id"])
    assert Path(ann_v1["source"]).is_dir() and Path(bob_v1["source"]).is_dir()
    assert "OWNER = 'ann'" in (Path(ann_v1["source"]) / "app.py").read_text()
    assert "OWNER = 'bob'" in (Path(bob_v1["source"]) / "app.py").read_text()


def test_dotless_ssh_host_ref_version_updates_in_place(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources

    remote_url = "git@gitserver:ann/api"
    cloned: list[str] = []
    pulls: list[Path] = []

    def fake_clone(remote: str, target: Path) -> None:
        cloned.append(remote)
        target.mkdir(parents=True)
        (target / "app.py").write_text("VERSION = 1\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: pulls.append(source))

    first = json.loads(run("index", remote_url, "--ref", "v1", "--json").stdout)
    second = json.loads(run("index", remote_url, "--ref", "v1", "--json").stdout)
    third = json.loads(run("index", f"{remote_url}.git", "--ref", "v1", "--json").stdout)
    assert second["id"] == first["id"]
    assert third["id"] == first["id"]
    assert cloned == [remote_url]
    assert pulls == [
        Path(get_config().data_dir) / "clones" / first["id"],
        Path(get_config().data_dir) / "clones" / first["id"],
    ]
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("api@v1") == 1


def test_ref_version_updates_after_base_repo_is_removed(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources

    ann_url = "https://github.com/ann/api"

    def fake_clone(remote: str, target: Path) -> None:
        target.mkdir(parents=True)
        (target / "app.py").write_text("OWNER = 'ann'\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: None)

    json.loads(run("index", ann_url, "--json").stdout)
    first_v1 = json.loads(run("index", ann_url, "--ref", "v1", "--json").stdout)
    removed = run("remove", "api", "--yes")
    assert removed.exit_code == 0, removed.output

    second_v1 = json.loads(run("index", ann_url, "--ref", "v1", "--json").stdout)
    assert second_v1["id"] == first_v1["id"]
    assert Path(second_v1["source"]).is_dir()
    assert not Path(first_v1["source"]).exists()
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("api@v1") == 1


def test_local_checkout_ref_version_updates_from_its_github_url(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources

    remote_url = "https://github.com/ann/api"
    local = tmp_path / "api"
    local.mkdir()
    (local / "app.py").write_text("OWNER = 'ann'\n")
    _git("init", "-q", "-b", "main", str(local))
    _git("-C", str(local), "remote", "add", "origin", remote_url)
    _commit_all(local, "v1")
    _git("-C", str(local), "tag", "v1")

    def fake_clone(remote: str, target: Path) -> None:
        target.mkdir(parents=True)
        (target / "app.py").write_text("OWNER = 'ann'\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: None)

    first_v1 = json.loads(run("index", str(local), "--ref", "v1", "--json").stdout)
    second_v1 = json.loads(run("index", remote_url, "--ref", "v1", "--json").stdout)
    assert second_v1["id"] == first_v1["id"]
    assert Path(second_v1["source"]).is_dir()
    assert not Path(first_v1["source"]).exists()
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("api@v1") == 1


def test_legacy_folder_ref_version_updates_when_branch_moves(
    indexed: tuple[Any, str], tmp_path: Path
) -> None:
    local = tmp_path / "api"
    local.mkdir()
    (local / "app.py").write_text("OWNER = 'ann'\nVERSION = 1\n")
    _git("init", "-q", "-b", "main", str(local))
    _git("-C", str(local), "remote", "add", "origin", "https://github.com/ann/api")
    _commit_all(local, "v1")

    first = json.loads(run("index", str(local), "--ref", "main", "--json").stdout)
    # Simulate a snapshot made by older Glowfin before glowfin.origin existed.
    _git("-C", first["source"], "config", "--unset", "glowfin.origin")

    (local / "app.py").write_text("OWNER = 'ann'\nVERSION = 2\n")
    _commit_all(local, "v2")

    second = json.loads(run("index", str(local), "--ref", "main", "--json").stdout)
    assert second["id"] == first["id"]
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("api@main") == 1


def test_folder_ref_version_updates_after_adding_remote(
    indexed: tuple[Any, str], tmp_path: Path
) -> None:
    local = tmp_path / "api"
    local.mkdir()
    (local / "app.py").write_text("OWNER = 'ann'\nVERSION = 1\n")
    _git("init", "-q", "-b", "main", str(local))
    _commit_all(local, "v1")

    first = json.loads(run("index", str(local), "--ref", "main", "--json").stdout)

    _git("-C", str(local), "remote", "add", "origin", "https://github.com/ann/api")
    (local / "app.py").write_text("OWNER = 'ann'\nVERSION = 2\n")
    _commit_all(local, "v2")

    second = json.loads(run("index", str(local), "--ref", "main", "--json").stdout)
    assert second["id"] == first["id"]
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("api@main") == 1


def test_folder_and_remote_ref_versions_do_not_share_snapshot_after_adding_remote(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources

    remote_url = "https://github.com/ann/api"
    local = tmp_path / "api"
    local.mkdir()
    (local / "app.py").write_text("OWNER = 'local'\n")
    _git("init", "-q", "-b", "main", str(local))
    _commit_all(local, "v1")
    _git("-C", str(local), "tag", "v1")

    def fake_clone(remote: str, target: Path) -> None:
        target.mkdir(parents=True)
        (target / "app.py").write_text("OWNER = 'remote'\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: None)

    local_v1 = json.loads(run("index", str(local), "--ref", "v1", "--json").stdout)
    remote_v1 = json.loads(run("index", remote_url, "--ref", "v1", "--json").stdout)

    _git("-C", str(local), "remote", "add", "origin", remote_url)
    local_v1_again = json.loads(run("index", str(local), "--ref", "v1", "--json").stdout)

    assert local_v1_again["id"] == local_v1["id"]
    assert local_v1_again["id"] != remote_v1["id"]
    assert local_v1_again["source"] != remote_v1["source"]

    removed = run("remove", local_v1["id"], "--yes")
    assert removed.exit_code == 0, removed.output
    assert Path(remote_v1["source"]).is_dir()
    assert "OWNER = 'remote'" in (Path(remote_v1["source"]) / "app.py").read_text()


def test_ref_version_updates_after_snapshot_folder_is_deleted(
    indexed: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from glowfin.storage import sources
    from glowfin.utils.files import remove_tree

    remote_url = "https://github.com/ann/api"

    def fake_clone(remote: str, target: Path) -> None:
        target.mkdir(parents=True)
        (target / "app.py").write_text("OWNER = 'ann'\n")
        _git("init", "-q", "-b", "main", str(target))
        _git("-C", str(target), "remote", "add", "origin", remote)
        _commit_all(target, "v1")
        _git("-C", str(target), "tag", "v1")

    monkeypatch.setattr(sources, "clone_repository", fake_clone)
    monkeypatch.setattr(sources, "update_clone", lambda source: None)

    first = json.loads(run("index", remote_url, "--ref", "v1", "--json").stdout)
    remove_tree(first["source"])
    assert not Path(first["source"]).exists()

    second = json.loads(run("index", remote_url, "--ref", "v1", "--json").stdout)
    assert second["id"] == first["id"]
    assert Path(second["source"]).is_dir()
    names = [r["name"] for r in json.loads(run("list", "--json").stdout)]
    assert names.count("api@v1") == 1


def _cp1252_stream() -> tuple[io.BytesIO, io.TextIOWrapper]:
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding="cp1252", errors="strict", line_buffering=True)


@pytest.mark.parametrize(
    ("argv", "expected_symbol", "expected_text", "expected_exit"),
    [
        (["glowfin", "list"], "●", "demo", 0),
        (["glowfin", "index", "demo"], "✓", "demo", 0),
        (["glowfin", "doctor", "--offline"], "✓", "Glowfin", 1),
    ],
)
def test_main_reconfigures_cp1252_stdio_for_commands(
    indexed: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected_symbol: str,
    expected_text: str,
    expected_exit: int,
) -> None:
    """Redirected cp1252 streams (Windows pipes/files) must not crash on Unicode symbols."""
    if argv[1] == "list":
        monkeypatch.chdir("demo")
    out_raw, out_stream = _cp1252_stream()
    err_raw, err_stream = _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == expected_exit

    out_stream.flush()
    err_stream.flush()
    stdout = out_raw.getvalue().decode("utf-8")
    assert expected_symbol in stdout
    assert expected_text in stdout
    assert out_stream.encoding.lower() == "utf-8"
    assert err_stream.encoding.lower() == "utf-8"


def test_main_reconfigures_cp1252_stdio_for_error_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback error panel uses `✗` and must also print cleanly on cp1252 streams."""
    out_raw, out_stream = _cp1252_stream()
    err_raw, err_stream = _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)
    monkeypatch.setattr(cli, "app", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    out_stream.flush()
    err_stream.flush()
    stderr = err_raw.getvalue().decode("utf-8")
    assert "✗" in stderr
    assert "boom" in stderr
    assert "Traceback" not in stderr
