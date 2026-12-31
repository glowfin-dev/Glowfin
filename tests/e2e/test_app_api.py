"""End-to-end tests for the API the web app uses beyond asking: code excerpts, file search,
suggestions, fact-checks, settings, usage, conversations (search, rename, export, feedback)
and regenerate."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest
from git import GitCommandError

import glowfin.api.code as code_module
import glowfin.config as config_module
import glowfin.models as models_module
import glowfin.models.store as model_store_module
import glowfin.user_config as user_config_module
from glowfin.config import credentials_path
from glowfin.models import ModelNotAvailableError, ModelSpec
from glowfin.server import create_app
from tests.e2e.conftest import collect_sse, index_demo, make_state
from tests.e2e.test_drift_endpoint import index_drift_demo

_GROUNDED = "The handle_route function dispatches to resolve [router.py:1-2]."


def client_for(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


@pytest.fixture(autouse=True)
def _no_project_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config_module, "_TOML_CANDIDATES", (tmp_path / ".glowfin.toml",))
    for var in user_config_module.KEY_VARS.values():
        monkeypatch.delenv(var, raising=False)
    for var in ("GLOWFIN_LLM_BACKEND", "GLOWFIN_LLM_MODEL", "GLOWFIN_LLM_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)


async def test_file_excerpt_with_context_and_links(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    demo = tmp_path / "demo"
    subprocess.run(["git", "init", "-q", str(demo)], check=True)
    subprocess.run(
        ["git", "-C", str(demo), "remote", "add", "origin", "git@github.com:o/demo.git"],
        check=True,
    )
    state.metadata.upsert_repo(repo_id, "demo", str(demo), status="ready", head_sha="abc123")
    async with client_for(create_app(state=state)) as client:
        resp = await client.get(
            f"/api/repos/{repo_id}/file", params={"path": "router.py", "start": 5, "context": 2}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert (body["first"], body["start"], body["end"]) == (3, 5, 5)
        assert body["lines"][2] == "def resolve(path):"
        assert body["language"] == "python"
        assert body["links"]["permalink"] == "https://github.com/o/demo/blob/abc123/router.py#L5"
        assert body["links"]["editor"].startswith("vscode://file")

        for bad in ("../outside.txt", "/etc/passwd", ".git/config", "missing.py"):
            resp = await client.get(f"/api/repos/{repo_id}/file", params={"path": bad})
            assert resp.status_code == 404, bad
        resp = await client.get(
            f"/api/repos/{repo_id}/file", params={"path": "router.py", "start": 99}
        )
        assert resp.status_code == 416


async def test_ignored_files_are_not_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    demo = tmp_path / "demo"
    subprocess.run(["git", "init", "-q", str(demo)], check=True)
    (demo / ".gitignore").write_text(".env\nlocal/\n*.log\n")
    (demo / ".glowfinignore").write_text("private.md\n")
    (demo / "local").mkdir()
    hidden = [".env", "local/keys.py", "private.md"]
    shown = ["router.py", "new.py", "kept.log"]  # new.py isn't indexed, kept.log is tracked
    for name in hidden:
        (demo / name).write_text("KEY=secret-value\n")
    for name in shown[1:]:
        (demo / name).write_text("shown\n")
    subprocess.run(["git", "-C", str(demo), "add", "-f", "kept.log"], check=True)
    try:
        (demo / "link.py").symlink_to(demo / ".env")
        hidden.append("link.py")
    except OSError:  # Windows, without the right to make links
        pass
    async with client_for(create_app(state=state)) as client:
        for name in hidden:
            resp = await client.get(f"/api/repos/{repo_id}/file", params={"path": name})
            assert resp.status_code == 404, name
            assert "is ignored" in resp.json()["detail"]
            assert "secret-value" not in resp.text
        for name in shown:
            resp = await client.get(f"/api/repos/{repo_id}/file", params={"path": name})
            assert resp.status_code == 200, name

        (demo / "custom.ignore").write_text("new.py\n")
        monkeypatch.setattr(state.config.index, "ignore_file", "custom.ignore")
        for name, code in (("new.py", 404), ("private.md", 200)):
            resp = await client.get(f"/api/repos/{repo_id}/file", params={"path": name})
            assert resp.status_code == code, name

        def refuse(*args: object) -> bool:
            raise GitCommandError("ls-files", 128)

        monkeypatch.setattr(code_module, "is_hidden", refuse)
        resp = await client.get(f"/api/repos/{repo_id}/file", params={"path": "router.py"})
        assert resp.status_code == 404
        assert "Can't tell" in resp.json()["detail"]


async def test_file_search_and_suggestions(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        files = (await client.get(f"/api/repos/{repo_id}/files", params={"q": "rout"})).json()
        assert [f["path"] for f in files] == ["router.py"]
        defs = (await client.get(f"/api/repos/{repo_id}/symbols", params={"q": "resolve"})).json()
        assert defs[0]["name"] == "resolve" and defs[0]["file"] == "router.py"
        assert defs[0]["start"] <= defs[0]["end"]
        resp = await client.get(f"/api/repos/{repo_id}/suggestions")
    assert resp.status_code == 200
    for item in resp.json():
        assert item["prompt"] and item["title"]


async def test_check_a_statement(tmp_path: Path) -> None:
    state = make_state(tmp_path, "[]")
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        resp = await client.post(
            f"/api/repos/{repo_id}/check", json={"text": "Call `handle_routes()` to route."}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "stale"
    assert body["suggestion"] == "handle_route()"


async def test_settings_save_apply_and_never_leak_keys(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        before = (await client.get("/api/settings")).json()
        assert before["keys"]["groq"]["set"] is False
        assert before["llm_ready"] is False

        resp = await client.put(
            "/api/settings",
            json={
                "generation": {"llm_model": "openai/gpt-oss-20b", "daily_token_budget": 50000},
                "editor": "zed",
                "api_key": "gsk_not_shown",
            },
        )
        assert resp.status_code == 200, resp.text
        after = resp.json()
        assert "gsk_not_shown" not in resp.text
        assert after["keys"]["groq"] == {"variable": "GROQ_API_KEY", "set": True, "source": "saved"}
        assert after["generation"]["llm_model"] == "openai/gpt-oss-20b"
        assert after["ui"]["editor"] == "zed"
        assert after["llm_ready"] is True
        # Applied to the running server without a restart.
        assert state.config.generation.daily_token_budget == 50000

        bad = await client.put("/api/settings", json={"generation": {"llm_backend": "nope"}})
        assert bad.status_code == 422
        usage = (await client.get("/api/usage")).json()
        assert usage["budget"] == 50000 and usage["billed_tokens"] == 0


async def test_settings_backend_readiness_and_base_url_normalisation(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        compatible = await client.put(
            "/api/settings",
            json={
                "generation": {
                    "llm_backend": "openai-compatible",
                    "llm_model": "local-model",
                    "base_url": "http://localhost:11434/v1",
                }
            },
        )
        assert compatible.status_code == 200
        assert compatible.json()["generation"]["llm_model"] == "local-model"
        assert compatible.json()["llm_ready"] is True

        cleared = await client.put("/api/settings", json={"generation": {"base_url": "   "}})
        assert cleared.status_code == 200
        assert cleared.json()["generation"]["base_url"] is None
        assert cleared.json()["llm_ready"] is False

        ollama = await client.put("/api/settings", json={"generation": {"llm_backend": "ollama"}})
        assert ollama.status_code == 200
        assert ollama.json()["llm_ready"] is True


async def test_settings_save_and_clear_an_api_key(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        saved = await client.put(
            "/api/settings",
            json={"api_key_backend": "anthropic", "api_key": "test-secret"},
        )
        assert saved.status_code == 200
        assert "test-secret" not in saved.text
        assert saved.json()["keys"]["anthropic"] == {
            "variable": "ANTHROPIC_API_KEY",
            "set": True,
            "source": "saved",
        }

        cleared = await client.put(
            "/api/settings", json={"api_key_backend": "anthropic", "api_key": ""}
        )
        assert cleared.status_code == 200
        assert cleared.json()["keys"]["anthropic"] == {
            "variable": "ANTHROPIC_API_KEY",
            "set": False,
            "source": None,
        }
        assert "ANTHROPIC_API_KEY" not in credentials_path().read_text(encoding="utf-8")


async def test_settings_reject_bad_input_and_keys_for_keyless_backends(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        keyless = await client.put(
            "/api/settings", json={"api_key_backend": "ollama", "api_key": "not-used"}
        )
        assert keyless.status_code == 400
        assert keyless.json()["detail"] == "The ollama backend doesn't use an API key."
        assert not credentials_path().exists()

        empty_model = await client.put("/api/settings", json={"generation": {"llm_model": ""}})
        assert empty_model.status_code == 422
        negative_budget = await client.put(
            "/api/settings", json={"generation": {"daily_token_budget": -1}}
        )
        assert negative_budget.status_code == 422


async def test_models_reports_cached_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ready = ModelSpec(
        name="ready",
        repo_id="org/ready",
        revision="revision",
        kind="embedder",
        role="embeds code",
    )
    missing = ModelSpec(
        name="missing",
        repo_id="org/missing",
        revision="revision",
        kind="cross-encoder",
        role="reranks",
    )
    model_file = tmp_path / ready.onnx_file
    model_file.parent.mkdir(parents=True)
    model_file.write_bytes(b"model")
    tokenizer = tmp_path / "tokenizer.json"
    tokenizer.write_bytes(b"tokens")

    monkeypatch.setattr(models_module, "configured_models", lambda _config: [ready, missing])
    monkeypatch.setattr(
        model_store_module,
        "cached_files",
        lambda spec: (
            {ready.onnx_file: model_file, "tokenizer.json": tokenizer} if spec is ready else {}
        ),
    )

    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        response = await client.get("/api/models")

    assert response.status_code == 200
    assert response.json() == {
        "models": [
            {
                "name": "ready",
                "role": "embeds code",
                "ready": True,
                "bytes": model_file.stat().st_size + tokenizer.stat().st_size,
            },
            {"name": "missing", "role": "reranks", "ready": False, "bytes": 0},
        ],
        "ready": False,
    }


async def test_model_pull_streams_success_and_download_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cached = ModelSpec(
        name="cached",
        repo_id="org/cached",
        revision="revision",
        kind="embedder",
        role="embeds code",
    )
    missing = ModelSpec(
        name="missing",
        repo_id="org/missing",
        revision="revision",
        kind="cross-encoder",
        role="reranks",
    )
    downloaded: list[ModelSpec] = []
    monkeypatch.setattr(models_module, "configured_models", lambda _config: [cached, missing])
    monkeypatch.setattr(models_module, "is_cached", lambda spec: spec is cached)
    monkeypatch.setattr(models_module, "download", downloaded.append)

    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(client, "POST", "/api/models/pull")

    assert downloaded == [missing]
    assert [event for event, _ in events] == ["progress", "progress", "done"]
    assert events[-1][1] == {"downloaded": 1}

    def fail_download(_spec: ModelSpec) -> None:
        raise ModelNotAvailableError("model download failed")

    monkeypatch.setattr(models_module, "download", fail_download)
    async with client_for(create_app(state=state)) as client:
        failed = await collect_sse(client, "POST", "/api/models/pull")

    assert [event for event, _ in failed] == ["progress", "error"]
    assert failed[-1][1] == {"message": "model download failed"}


async def test_conversations_search_rename_export_feedback_regenerate(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": "how does routing work"}
        )
        conversation_id = events[0][1]["id"]
        message_id = events[-1][1]["id"]
        base = f"/api/repos/{repo_id}/conversations"

        assert [c["id"] for c in (await client.get(base, params={"q": "dispatches"})).json()] == [
            conversation_id
        ]
        assert (await client.get(base, params={"q": "nothing like this"})).json() == []

        renamed = await client.patch(f"{base}/{conversation_id}", json={"title": "Routing"})
        assert renamed.json()["title"] == "Routing"

        rated = await client.post(
            f"{base}/{conversation_id}/messages/{message_id}/feedback", json={"rating": "down"}
        )
        assert rated.json()["meta"]["feedback"]["rating"] == "down"

        export = await client.get(f"{base}/{conversation_id}/export")
        assert export.headers["content-type"].startswith("text/markdown")
        assert "# Routing" in export.text and "**Question:** how does routing work" in export.text

        again = await collect_sse(
            client,
            "POST",
            f"/api/repos/{repo_id}/ask",
            json={"query": "ignored", "conversation_id": conversation_id, "regenerate": True},
        )
        assert "token" in [e for e, _ in again]
        # The new answer replaced the old one; the cache was bypassed.
        assert next(d for e, d in again if e == "done")["cached"] is False
        messages = (await client.get(f"{base}/{conversation_id}")).json()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[1]["id"] != message_id


async def test_deep_search_and_reindex(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client,
            "POST",
            f"/api/repos/{repo_id}/ask",
            json={"query": "how does routing work", "deep": True},
        )
        assert "grounding" in [e for e, _ in events]
        resp = await client.post(f"/api/repos/{repo_id}/reindex")
        assert resp.status_code == 202
        final = await collect_sse(client, "GET", f"/api/repos/{repo_id}/index")
        assert final[-1][1]["stage"] == "done"
        repo = (await client.get(f"/api/repos/{repo_id}")).json()
    assert repo["status"] == "ready" and repo["progress"] is None


async def test_reindexing_a_clone_pulls_its_latest_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from glowfin.api import repos as repos_api

    state = make_state(tmp_path, _GROUNDED)
    index_demo(state, tmp_path)
    clone = Path(state.data_dir) / "clones" / "c1"
    shutil.copytree(tmp_path / "demo", clone)
    repo_id = state.pipeline.index(clone, name="widget").repo_id
    pulls: list[Path] = []
    monkeypatch.setattr(repos_api, "update_clone", lambda source: pulls.append(source))
    async with client_for(create_app(state=state)) as client:
        resp = await client.post(f"/api/repos/{repo_id}/reindex")
        assert resp.status_code == 202
        await collect_sse(client, "GET", f"/api/repos/{repo_id}/index")
    assert pulls == [clone]


async def test_settings_say_when_a_project_sets_the_server(tmp_path: Path) -> None:
    (tmp_path / ".glowfin.toml").write_text(
        '[generation]\nllm_backend = "openai-compatible"\nbase_url = "https://llm.example/v1"\n'
        'allowed_endpoints = ["https://llm.example/v1"]\n'
    )
    config_module.get_config.cache_clear()
    state = make_state(tmp_path, _GROUNDED)
    state.config = config_module.get_config()
    async with client_for(create_app(state=state)) as client:
        body = (await client.get("/api/settings")).json()
        assert body["llm_ready"] is False
        assert "https://llm.example/v1" in body["llm_refused"]
        assert "generation.allowed_endpoints" not in body["locked"]

        user_config_module.update_settings(
            {"generation": {"allowed_endpoints": ["https://llm.example/v1"]}}
        )
        body = (await client.put("/api/settings", json={})).json()
        assert body["llm_ready"] is True
        assert body["llm_refused"] is None
        assert body["generation"]["base_url"] == "https://llm.example/v1"


async def test_file_excerpt_counts_form_feeds_inside_a_line(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    (tmp_path / "demo" / "feed.py").write_text("one\x0cstill one\nsecond line\n", encoding="utf-8")
    async with client_for(create_app(state=state)) as client:
        resp = await client.get(
            f"/api/repos/{repo_id}/file", params={"path": "feed.py", "start": 1}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_lines"] == 2
        assert body["lines"] == ["one\x0cstill one", "second line"]
