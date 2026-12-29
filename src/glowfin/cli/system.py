"""Setup commands: ``serve``, ``models`` and ``config``."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from glowfin.cli import _common
from glowfin.cli._app import INTEGRATIONS, SETUP, app, config_app, console, err, models_app
from glowfin.cli._common import display_path, emit_json, print_table
from glowfin.cli.doctor import doctor

app.add_typer(models_app, name="models", rich_help_panel=SETUP)
app.add_typer(config_app, name="config", rich_help_panel=SETUP)


@app.command(rich_help_panel=SETUP)
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Address to listen on."),
    port: int = typer.Option(8000, "--port", "-p", help="Port to listen on."),
) -> None:
    """Start the web app and API (http://127.0.0.1:8000 by default)."""
    import uvicorn

    from glowfin.api.security import is_loopback
    from glowfin.config import get_config, ignored_access, refused_token
    from glowfin.server import create_app
    from glowfin.utils.logger import configure_logging

    config = get_config()
    configure_logging(config.log_level, force=True)
    refused = refused_token(config)
    if refused is not None:
        err.print(f"[red]{escape(refused)}[/red]", soft_wrap=True)
        raise typer.Exit(2)
    for notice in ignored_access(config):
        err.print(f"[yellow]{escape(notice)}[/yellow]", soft_wrap=True)
    if not is_loopback(host) and config.api_token is None:
        err.print(
            f"[yellow]Glowfin is listening on {escape(host)} without an API token, so anyone who "
            "can reach this port can use it. Set GLOWFIN_API_TOKEN to require one, or publish the "
            "port on 127.0.0.1 only (the bundled docker-compose.yml does).[/yellow]"
        )
    _common.ensure_models()
    _common.preload_models()  # so the first question doesn't wait for model loading
    uvicorn.run(create_app(config, bind_host=host), host=host, port=port)


app.command(rich_help_panel=SETUP)(doctor)


@app.command(rich_help_panel=INTEGRATIONS)
def mcp(
    repo: str = typer.Option(
        None,
        "--repo",
        "-r",
        help="The repository tools use when a call names none. Default: the one the client's "
        "workspace is in.",
        show_default=False,
    ),
) -> None:
    """Run as an MCP server on stdio, for Claude Code, Cursor, VS Code and other agents.

    Add it to Claude Code with: claude mcp add glowfin -- glowfin mcp
    """
    from glowfin import __version__
    from glowfin.mcp.protocol import Server, run_stdio
    from glowfin.mcp.tools import INSTRUCTIONS, Engine, build
    from glowfin.utils.logger import configure_logging

    if sys.stdin.isatty():
        err.print(
            "This is a server for MCP clients, which start it themselves. To use it from "
            "Claude Code, run: claude mcp add glowfin -- glowfin mcp\n"
            "Waiting for a client on stdin (Ctrl-C to stop)."
        )
    configure_logging(os.environ.get("GLOWFIN_LOG_LEVEL", "INFO"), force=True)
    engine = Engine(repo)

    def make(write: Any) -> Server:
        server = Server(
            build(engine),
            name="glowfin",
            title="Glowfin",
            version=__version__,
            instructions=INSTRUCTIONS,
            write=write,
        )
        engine.roots = lambda: server.roots
        return server

    run_stdio(make)


# --- models ------------------------------------------------------------------------------------


@models_app.command("pull")
def models_pull() -> None:
    """Download the models now (for example before going offline, or in a CI cache step)."""
    from glowfin.models import is_cached

    _common.ensure_models()
    for spec in _common.configured_models():
        state = "[green]ready[/green]" if is_cached(spec) else "[red]missing[/red]"
        console.print(f"{spec.name}: {state}")


@models_app.command("list")
def models_list() -> None:
    """Show the models Glowfin uses, their pinned revisions, and whether they are downloaded."""
    from glowfin.models.store import cached_files

    table = Table(show_edge=False, header_style="bold")
    for column in ("Role", "Model", "Revision", "Status", "On disk"):
        table.add_column(column)
    for spec in _common.configured_models():
        files = cached_files(spec)
        ready = all(name in files for name in spec.required_files)
        size = sum(path.stat().st_size for path in files.values()) / 1e6
        table.add_row(
            spec.role,
            spec.name,
            spec.revision[:10],
            "[green]downloaded[/green]" if ready else "[yellow]not downloaded[/yellow]",
            f"{size:,.0f} MB" if ready else "-",
        )
    print_table(table)


# --- config ------------------------------------------------------------------------------------

_SECTIONS = ("generation", "retrieval", "index", "drift", "ui", "server", "links")
# Short names for the settings people change most.
_ALIASES = {
    "backend": "generation.llm_backend",
    "model": "generation.llm_model",
    "endpoint": "generation.base_url",
    "base_url": "generation.base_url",
    "allowed_endpoints": "generation.allowed_endpoints",
    "budget": "generation.daily_token_budget",
    "editor": "ui.editor",
}
_KEY_HELP = (
    "section.key, for example generation.llm_model, or a short name: "
    + ", ".join(sorted(_ALIASES))
    + "."
)


def _toml(value: Any) -> str:
    if value is None:
        return "(not set)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    return json.dumps(value, ensure_ascii=False)


def _split_key(key: str) -> tuple[str, str]:
    full = _ALIASES.get(key, key)
    section, _, name = full.partition(".")
    if not name or section not in _SECTIONS:
        err.print(
            f"[red]{escape(key)} isn't a setting.[/red] Use {_KEY_HELP} "
            "glowfin config show lists them all."
        )
        raise typer.Exit(2)
    return section, name


def _parse_value(raw: str, current: Any) -> Any:
    """``raw`` as the type the setting has now (strings stay strings)."""
    if isinstance(current, bool):
        lowered = raw.strip().lower()
        if lowered in ("true", "yes", "on", "1"):
            return True
        if lowered in ("false", "no", "off", "0"):
            return False
        raise ValueError("expected true or false")
    if isinstance(current, int):
        return int(raw.replace(",", "").replace("_", ""))
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, list):
        if raw.strip().startswith("["):
            value = json.loads(raw)
            if not isinstance(value, list):
                raise ValueError("expected a list")
            return value
        return [part.strip() for part in raw.split(",") if part.strip()]
    return raw


@config_app.command("show")
def config_show(
    json_out: bool = typer.Option(False, "--json", help="Print the settings as JSON."),
) -> None:
    """Show the settings in effect, what sets the ones you can't change, and the API keys."""
    from glowfin.config import credentials_path, get_config, refused_endpoint, user_config_path
    from glowfin.user_config import key_status, locked_settings

    config = get_config()
    data = config.model_dump(mode="json")
    locked = locked_settings()
    keys = key_status(config)
    files = {
        "settings": str(user_config_path()),
        "api_keys": str(credentials_path()),
        "data": str(config.data_dir),
    }
    if json_out:
        emit_json(
            {
                "settings": {section: data[section] for section in _SECTIONS},
                "locked": locked,
                "keys": keys,
                "files": files,
            }
        )
        return
    for section in _SECTIONS:
        console.print(f"[bold]\\[{section}][/bold]")
        for key, value in data[section].items():
            by = locked.get(f"{section}.{key}")
            note = f"  [dim](set by {escape(display_path(by))})[/dim]" if by else ""
            shown = escape(_toml(value))
            console.print(f"{key} = {'[dim]' + shown + '[/dim]' if value is None else shown}{note}")
        console.print()
    console.print("[bold]API keys[/bold]")
    for backend, status in keys.items():
        where = {"environment": "set (environment)", "saved": "saved", "config": "set"}
        state = where.get(status["source"] or "", "[dim]not set[/dim]")
        console.print(f"{backend:<18} {state}  [dim]{status['variable']}[/dim]")
    console.print()
    for label, key in (
        ("Settings file", "settings"),
        ("API keys file", "api_keys"),
        ("Data", "data"),
    ):
        console.print(f"[dim]{label}:[/dim] {escape(display_path(files[key]))}")
    refused = refused_endpoint(config)
    if refused is not None:
        err.print(f"[yellow]{escape(' '.join(refused))}[/yellow]", soft_wrap=True)


@config_app.command("set")
def config_set(
    key: str = typer.Argument(..., help=_KEY_HELP),
    value: str = typer.Argument(..., help="The new value."),
) -> None:
    """Save a setting to your settings file (validated first)."""
    from glowfin.config import get_config, user_config_path
    from glowfin.user_config import SettingsError, locked_settings, update_settings

    section, name = _split_key(key)
    current = get_config().model_dump(mode="json")[section]
    if name not in current:
        err.print(f"[red]{escape(section)}.{escape(name)} isn't a setting.[/red]")
        raise typer.Exit(2)
    try:
        parsed = _parse_value(value, current[name])
        update_settings({section: {name: parsed}})
    except (ValueError, SettingsError) as exc:
        err.print(f"[red]Can't set {escape(section)}.{escape(name)}: {escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    console.print(
        f"Saved {section}.{name} = {escape(_toml(parsed))} to "
        f"{escape(display_path(user_config_path()))}"
    )
    by = locked_settings().get(f"{section}.{name}")
    if by:
        err.print(
            f"[yellow]{escape(display_path(by))} sets it too, and wins over your settings "
            "file.[/yellow]"
        )


@config_app.command("unset")
def config_unset(key: str = typer.Argument(..., help=_KEY_HELP)) -> None:
    """Remove a setting from your settings file, so the default applies again."""
    from glowfin.config import get_config
    from glowfin.user_config import SettingsError, update_settings

    section, name = _split_key(key)
    try:
        config = update_settings({section: {name: None}})
    except SettingsError as exc:
        err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    value = config.model_dump(mode="json")[section].get(name)
    console.print(f"Removed {section}.{name}; it is now {escape(_toml(value))}.")
    get_config.cache_clear()


@config_app.command("set-key")
def config_set_key(
    backend: str = typer.Argument(
        None,
        help="groq, anthropic, openai or openai-compatible. Default: the backend in use.",
        show_default=False,
    ),
    remove: bool = typer.Option(False, "--remove", help="Forget the saved key."),
) -> None:
    """Save an API key. You are asked for it (it isn't shown, and stays out of your shell
    history); a key piped on stdin works too. Only you can read the file it is saved in."""
    from glowfin.config import credentials_path, get_config
    from glowfin.user_config import KEY_VARS, SettingsError, save_api_key

    backend = backend or get_config().generation.llm_backend
    var = KEY_VARS.get(backend)
    if var is None:
        message = (
            "Ollama runs locally and needs no API key."
            if backend == "ollama"
            else f"{backend} isn't a backend: use one of {', '.join(KEY_VARS)}."
        )
        err.print(f"[red]{escape(message)}[/red]")
        raise typer.Exit(2)
    if remove:
        save_api_key(var, None)
        console.print(f"Forgot the saved {backend} key.")
        return
    if _common.interactive():
        secret = typer.prompt(f"{backend} API key", hide_input=True, err=True)
    else:
        secret = sys.stdin.readline()
    secret = secret.strip()
    if not secret:
        err.print("[red]No key given; nothing was saved.[/red]")
        raise typer.Exit(2)
    try:
        save_api_key(var, secret)
    except SettingsError as exc:
        err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    get_config.cache_clear()
    console.print(
        f"Saved the {backend} key to {escape(display_path(credentials_path()))} (only you can "
        "read it)."
    )
    if os.environ.get(var):
        err.print(
            f"[yellow]The {var} environment variable is set too, and wins over the saved "
            "key.[/yellow]"
        )
