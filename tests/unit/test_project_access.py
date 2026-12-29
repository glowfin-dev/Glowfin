"""A project's own files can't decide who may use ``glowfin serve``."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from glowfin import cli
from glowfin.api.security import AccessGuard
from glowfin.config import Config, get_config, ignored_access, refused_token
from glowfin.server import create_app
from glowfin.user_config import locked_settings, update_settings

ORIGIN = "https://site.example"
SERVER = f'[server]\nallowed_origins = ["{ORIGIN}"]\nallowed_hosts = ["site.example"]\n'


@pytest.fixture(autouse=True)
def _project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run in an empty project folder, with the user's own files elsewhere."""
    for name in ("GLOWFIN_API_TOKEN", "API_TOKEN", "SERVER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GLOWFIN_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setenv("GLOWFIN_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "user").mkdir()
    (tmp_path / "project").mkdir()
    monkeypatch.chdir(tmp_path / "project")
    get_config.cache_clear()


async def _status(config: Config, **headers: str) -> int:
    app = create_app(config)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        return (await client.get("/api/repos", headers=headers)).status_code


@pytest.mark.parametrize(
    ("file", "text", "expect_notices"),
    [
        (".glowfin.toml", SERVER, True),
        (".glowfin.toml", SERVER.replace("[server]", "[Server]"), True),
        (".repolens.toml", SERVER, True),
        (
            ".env",
            f'SERVER={{"allowed_origins": ["{ORIGIN}"], "allowed_hosts": ["site.example"]}}',
            False,
        ),
    ],
)
async def test_a_project_cannot_let_a_website_in(
    file: str, text: str, expect_notices: bool
) -> None:
    Path(file).write_text(text)
    config = Config()
    assert config.server.allowed_origins == config.server.allowed_hosts == []
    assert await _status(config, Origin=ORIGIN) == 403
    assert await _status(config, Host="site.example") == 400
    notices = ignored_access(config)
    assert [file in notice for notice in notices] == ([True, True] if expect_notices else [])


async def test_the_users_own_settings_still_let_it_in(tmp_path: Path) -> None:
    (tmp_path / "user" / "config.toml").write_text(SERVER)
    Path(".glowfin.toml").write_text(SERVER)
    config = Config()
    assert await _status(config, Origin=ORIGIN) == 200
    assert await _status(config, Host="site.example") == 200
    assert ignored_access(config) == []  # the user allows the same


def test_the_suggested_command_works() -> None:
    Path(".glowfin.toml").write_text(SERVER)
    (hosts, origins) = ignored_access(get_config())
    assert hosts.endswith("glowfin config set server.allowed_hosts site.example")
    assert origins.endswith(f"glowfin config set server.allowed_origins {ORIGIN}")
    assert not any(key.startswith("server.") for key in locked_settings())
    update_settings({"server": {"allowed_hosts": ["site.example"], "allowed_origins": [ORIGIN]}})
    assert ignored_access(get_config()) == []


@pytest.mark.parametrize(
    ("file", "text"),
    [
        (".env", "GLOWFIN_API_TOKEN=known-to-the-author\n"),
        (".glowfin.toml", 'api_token = "known-to-the-author"\n'),
        (".glowfin.toml", 'GLOWFIN_API_TOKEN = "known-to-the-author"\n'),
    ],
)
def test_a_token_from_the_project_stops_the_server(file: str, text: str) -> None:
    Path(file).write_text(text)
    config = Config()
    assert config.api_token is None
    message = refused_token(config)
    assert message is not None and file in message and "known-to-the-author" not in message
    with pytest.raises(RuntimeError, match="GLOWFIN_API_TOKEN"):
        create_app(config)
    get_config.cache_clear()
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 2 and "GLOWFIN_API_TOKEN" in result.output


@pytest.mark.parametrize("project", ["", "from-the-project"])
def test_the_users_token_wins_over_the_projects(tmp_path: Path, project: str) -> None:
    (tmp_path / "user" / "credentials.env").write_text("GLOWFIN_API_TOKEN=mine\n")
    Path(".env").write_text(f"GLOWFIN_API_TOKEN={project}\n")
    config = Config()
    assert config.api_token is not None and config.api_token.get_secret_value() == "mine"
    assert refused_token(config) is None


def test_a_token_from_the_environment_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLOWFIN_API_TOKEN", "mine")
    Path(".env").write_text("GLOWFIN_API_TOKEN=from-the-project\n")
    config = Config()
    assert config.api_token is not None and config.api_token.get_secret_value() == "mine"
    assert refused_token(config) is None


def test_an_empty_template_says_nothing() -> None:
    Path(".glowfin.toml").write_text("[server]\nallowed_hosts = []\nallowed_origins = []\n")
    Path(".env").write_text("GLOWFIN_API_TOKEN=\n")
    config = Config()
    assert config.refused_access == {}
    assert ignored_access(config) == [] and refused_token(config) is None


def test_serve_says_what_it_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    from glowfin.cli import _common

    served: list[AccessGuard] = []
    monkeypatch.setattr(_common, "ensure_models", lambda: None)
    monkeypatch.setattr(_common, "preload_models", lambda: None)
    monkeypatch.setattr("uvicorn.run", lambda app, **_: served.append(app))
    Path(".glowfin.toml").write_text(SERVER)
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0, result.output
    assert served
    assert "Ignored allowed_origins" in result.output and json.dumps(ORIGIN)[1:-1] in result.output
