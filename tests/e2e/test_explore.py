"""Diagrams and code tours through the API and the CLI (fake models and LLM)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import glowfin.config as config_module
from glowfin import cli
from glowfin.cli import _common
from glowfin.server import create_app
from tests.e2e.conftest import collect_sse, index_demo, make_state
from tests.e2e.test_app_api import client_for

# The demo repo: router.py has handle_route (lines 1-2) calling resolve (lines 5-6).
_TOUR = (
    "### Overview\n`handle_route` returns `resolve` of the `path` [C1:1-2].\n"
    "### C1\n`handle_route` returns `resolve` of the `path` [C1:1-2].\n"
    "### C2\n`resolve` strips the `path` [C2:5-6].\n"
)


@pytest.fixture(autouse=True)
def _no_project_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config_module, "_TOML_CANDIDATES", (tmp_path / ".glowfin.toml",))
    for var in ("GROQ_API_KEY", "GLOWFIN_LLM_BACKEND", "GLOWFIN_LLM_MODEL", "GLOWFIN_LLM_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)


async def test_call_and_module_diagrams(tmp_path: Path) -> None:
    state = make_state(tmp_path, _TOUR)
    repo_id = index_demo(state, tmp_path)
    demo = tmp_path / "demo"
    subprocess.run(["git", "init", "-q", str(demo)], check=True)
    subprocess.run(
        ["git", "-C", str(demo), "remote", "add", "origin", "https://github.com/o/demo"],
        check=True,
    )
    state.metadata.upsert_repo(repo_id, "demo", str(demo), status="ready", head_sha="abc123")
    async with client_for(create_app(state=state)) as client:
        base = f"/api/repos/{repo_id}/diagram"
        by_name = (await client.get(f"{base}/calls", params={"symbol": "handle_route"})).json()
        by_line = (
            await client.get(f"{base}/calls", params={"file": "router.py", "line": 2})
        ).json()
        assert by_name == by_line
        nodes = {n["name"]: n for n in by_name["nodes"]}
        assert nodes["handle_route"]["role"] == "focus"
        assert nodes["resolve"]["role"] == "callee"
        assert by_name["edges"] == [
            {"source": nodes["handle_route"]["id"], "target": nodes["resolve"]["id"], "count": 1}
        ]
        assert 'href "https://github.com/o/demo/blob/abc123/router.py#L5-L6"' in by_name["mermaid"]

        missing = await client.get(f"{base}/calls", params={"symbol": "nothing"})
        assert missing.status_code == 404 and "nothing" in missing.json()["detail"]
        assert (await client.get(f"{base}/calls")).status_code == 422

        modules = (await client.get(f"{base}/modules")).json()
        assert [n["file"] for n in modules["nodes"]] == ["router.py"]
        assert (await client.get(f"{base}/modules", params={"path": "lib"})).status_code == 404


async def test_tour_streams_progress_then_the_verified_tour(tmp_path: Path) -> None:
    state = make_state(tmp_path, _TOUR)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/tour", json={"topic": "how routing works"}
        )
        kinds = [k for k, _ in events]
        assert kinds[0] == "status" and kinds[-1] == "tour"
        assert "usage" in kinds
        tour = events[-1][1]
        assert [s["symbol"] for s in tour["steps"]] == ["handle_route", "resolve"]
        assert tour["steps"][1]["note"] == "`resolve` strips the `path` [router.py:5-6]."
        assert tour["codetour"]["steps"][0]["file"] == "router.py"
        assert tour["markdown"].startswith("# Tour: how routing works")

        # The same tour again comes from the cache.
        again = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/tour", json={"topic": "how routing works"}
        )
        usage = next(d for k, d in again if k == "usage")
        assert usage["cached_answer"] is True

        bad = await client.post(f"/api/repos/{repo_id}/tour", json={"topic": "  "})
        assert bad.status_code == 422


async def test_tour_without_an_llm_is_the_reading_path(tmp_path: Path) -> None:
    state = make_state(tmp_path, _TOUR)

    def broken() -> Any:
        raise ValueError("GROQ_API_KEY is not set")

    state.llm_factory = broken
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/tour", json={"topic": "routing"}
        )
    notices = [d["message"] for k, d in events if k == "notice"]
    assert notices and "without notes" in notices[0]
    tour = events[-1][1]
    assert not tour["written"] and len(tour["steps"]) == 2
    assert all(s["note"] == "" for s in tour["steps"])


@pytest.fixture
def cli_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    state = make_state(tmp_path, _TOUR)
    repo_id = index_demo(state, tmp_path)
    monkeypatch.setattr("glowfin.api.engine.build_state", lambda: state)
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    monkeypatch.setenv("GLOWFIN_DATA_DIR", str(tmp_path / "data"))
    config_module.get_config.cache_clear()
    return state, repo_id


def test_cli_diagram(cli_state: tuple[Any, str], tmp_path: Path) -> None:
    _, repo_id = cli_state
    runner = CliRunner()
    result = runner.invoke(cli.app, ["diagram", "handle_route", "-r", repo_id])
    assert result.exit_code == 0, result.output
    assert "handle_route  router.py:1" in result.output
    assert "Calls" in result.output and "resolve  router.py:5" in result.output

    mermaid = runner.invoke(cli.app, ["diagram", "router.py:5", "-r", repo_id, "--mermaid"])
    assert mermaid.output.startswith("flowchart LR")

    out = tmp_path / "flow.md"
    saved = runner.invoke(cli.app, ["diagram", "handle_route", "-r", repo_id, "-o", str(out)])
    assert saved.exit_code == 0, saved.output
    assert "```mermaid\nflowchart LR" in out.read_text()

    data = json.loads(runner.invoke(cli.app, ["diagram", "-r", repo_id, "--json"]).output)
    assert data["kind"] == "modules"

    missing = runner.invoke(cli.app, ["diagram", "nothing", "-r", repo_id])
    assert missing.exit_code == 1 and "No function" in missing.output


@pytest.mark.parametrize("command", ["explain", "diagram"])
@pytest.mark.parametrize("folder", ["", "./", "{repo}/", "{link}/"])
def test_cli_accepts_the_paths_editors_and_shells_give(
    cli_state: tuple[Any, str], tmp_path: Path, command: str, folder: str
) -> None:
    _, repo_id = cli_state
    link = tmp_path / "link"
    if "link" in folder:
        try:
            link.symlink_to(tmp_path / "demo", target_is_directory=True)
        except OSError:
            pytest.skip("symlinks not supported here")
    location = folder.format(repo=tmp_path / "demo", link=link) + "router.py:5"
    result = CliRunner().invoke(cli.app, [command, location, "-r", repo_id])
    assert result.exit_code == 0, result.output
    assert "resolve" in result.output


def test_cli_diagram_prints_the_same_mermaid_it_saves(
    cli_state: tuple[Any, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_id = cli_state
    url = f"https://github.com/acme-corporation/online-shop-backend-service/blob/{'a' * 40}"
    monkeypatch.setattr(
        "glowfin.cli.explore._permalinks",
        lambda record: lambda path, start, end: f"{url}/{path}#L{start}-L{end}",
    )
    out = tmp_path / "flow.mmd"
    command = ["diagram", "handle_route", "-r", repo_id]
    saved = CliRunner().invoke(cli.app, [*command, "-o", str(out)])
    assert saved.exit_code == 0, saved.output
    printed = CliRunner().invoke(cli.app, [*command, "--mermaid"])
    assert printed.exit_code == 0, printed.output
    assert f'href "{url}/router.py#L1-L2"' in printed.stdout
    assert printed.stdout == out.read_text(encoding="utf-8")


def test_cli_tour(cli_state: tuple[Any, str], tmp_path: Path) -> None:
    _, repo_id = cli_state
    runner = CliRunner()
    result = runner.invoke(cli.app, ["tour", "how routing works", "-r", repo_id])
    assert result.exit_code == 0, result.output
    assert "Tour: how routing works" in result.output
    assert "1. handle_route" in result.output and "2. resolve" in result.output
    assert "strips the path [router.py:5-6]." in result.output

    saved = tmp_path / ".tours" / "routing.tour"
    saved.parent.mkdir()
    written = runner.invoke(cli.app, ["tour", "how routing works", "-r", repo_id, "-o", str(saved)])
    assert written.exit_code == 0, written.output
    assert json.loads(saved.read_text())["$schema"] == "https://aka.ms/codetour-schema"

    plain = runner.invoke(cli.app, ["tour", "routing", "-r", repo_id, "--no-llm", "--json"])
    data = json.loads(plain.output)
    assert data["written"] is False and data["usage"] is None


_ISSUE = (
    "KeyError when routing an unknown path\n\n"
    "Traceback (most recent call last):\n"
    '  File "/home/me/app/main.py", line 9, in <module>\n'
    '  File "/srv/demo/router.py", line 2, in handle_route\n'
    '  File "/srv/demo/router.py", line 6, in resolve\n'
    "KeyError: 'missing'\n\n"
    "It worked before `pkg/old_router.py` was removed."
)


async def test_issue_maps_a_trace_to_the_code_in_reading_order(tmp_path: Path) -> None:
    state = make_state(tmp_path, _TOUR)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        response = await client.post(f"/api/repos/{repo_id}/issue", json={"issue": _ISSUE})
        assert response.status_code == 200, response.text
        data = response.json()
        bad = await client.post(f"/api/repos/{repo_id}/issue", json={"issue": ""})
    assert bad.status_code == 422
    assert data["issue"] == {
        "title": "KeyError when routing an unknown path",
        "url": None,
        "number": None,
    }
    assert data["start"] == {"file": "router.py", "start": 5, "symbol": "resolve"}  # innermost
    assert [p["symbol"] for p in data["places"]] == ["handle_route", "resolve"]  # callers first
    assert any("stack trace (router.py:6)" in why for why in data["places"][1]["why"])
    assert data["missing"] == ["pkg/old_router.py"]  # the reporter's own main.py isn't listed
    assert data["markdown"].startswith("# Where to look: KeyError when routing")


def test_cli_issue(cli_state: tuple[Any, str], tmp_path: Path) -> None:
    _, repo_id = cli_state
    runner = CliRunner()
    result = runner.invoke(cli.app, ["issue", "-", "-r", repo_id], input=_ISSUE)
    assert result.exit_code == 0, result.output
    assert "Start with resolve" in result.output and "router.py:5" in result.output

    out = tmp_path / "where.md"
    saved = runner.invoke(cli.app, ["issue", _ISSUE, "-r", repo_id, "-o", str(out)])
    assert saved.exit_code == 0, saved.output
    assert out.read_text().startswith("# Where to look:")

    data = json.loads(runner.invoke(cli.app, ["issue", _ISSUE, "-r", repo_id, "--json"]).output)
    assert data["start"]["symbol"] == "resolve"


async def test_a_projects_terms_are_searched_as_the_names_they_mean(tmp_path: Path) -> None:
    from glowfin.api.engine import retrieve_context

    state = make_state(tmp_path, _TOUR)
    repo_id = index_demo(state, tmp_path)
    (tmp_path / "demo" / ".glowfin.toml").write_text(
        '[glossary]\nRS = "resolve"\nnothing = "NoSuchName"\n'
    )
    context = await retrieve_context(state, repo_id, "what does RS strip?")
    assert [(t.term, t.names) for t in context.terms] == [("RS", ("resolve",))]
    assert "resolve" in context.chunks[0].symbol_name
    # Edited config is read again without re-indexing.
    (tmp_path / "demo" / ".glowfin.toml").write_text('[glossary]\nRS = "handle_route"\n')
    later = await retrieve_context(state, repo_id, "what does RS strip?")
    assert [t.names for t in later.terms] == [("handle_route",)]


async def test_abbreviations_the_code_explains_are_used_without_a_glossary(
    tmp_path: Path,
) -> None:
    from glowfin.api.engine import retrieve_context
    from glowfin.retrieval.glossary import Glossary, Term

    class FromCode(Glossary):  # lists no terms; the code explains RS when asked
        def find(self, text: str) -> list[Term]:
            return [Term("RS", ("resolve",), "code")] if "RS" in text else []

    state = make_state(tmp_path, _TOUR)
    repo_id = index_demo(state, tmp_path)
    state.glossary = lambda repo_id: FromCode([])
    context = await retrieve_context(state, repo_id, "what does RS strip?")
    assert [t.note for t in context.terms] == ["RS means resolve"]


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1", "utf-16"])
def test_cli_issue_reads_piped_text_in_any_encoding(
    cli_state: tuple[Any, str], encoding: str
) -> None:
    _, repo_id = cli_state
    piped = f"café\n{_ISSUE}".encode(encoding)
    result = CliRunner().invoke(cli.app, ["issue", "-", "-r", repo_id], input=piped)
    assert result.exit_code == 0, result.output
    assert "Start with resolve" in result.output
