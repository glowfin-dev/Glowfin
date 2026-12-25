"""``glowfin doctor``: check that everything Glowfin needs is in place, and fix what it can.

It checks the settings, the language model (the key is tried against the provider's model
list, which costs no tokens), the local models, the data folder, every index, and the web
app build. ``--fix`` downloads missing models and rebuilds indexes that are out of date.
"""

from __future__ import annotations

import os
import platform
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import typer
from rich.markup import escape

from glowfin.cli import _common
from glowfin.cli._app import console, err
from glowfin.cli._common import display_path, emit_json

if TYPE_CHECKING:
    from glowfin.config import Config

Status = Literal["ok", "info", "warn", "fail"]
_ICONS = {
    "ok": "[green]✓[/green]",
    "info": "[cyan]•[/cyan]",
    "warn": "[yellow]![/yellow]",
    "fail": "[red]✗[/red]",
}
_LOW_DISK = 2 * 1024**3


@dataclass
class Check:
    area: str
    status: Status
    message: str
    hint: str | None = None
    # Repairs the problem and says what it did; ``--fix`` runs it.
    fix: Callable[[], str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "area": self.area,
            "status": self.status,
            "message": self.message,
            "hint": self.hint,
            "fixable": self.fix is not None,
        }


def _size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _gb(size: float) -> str:
    return f"{size / 1024**3:.1f} GB" if size >= 1024**3 else f"{size / 1024**2:,.0f} MB"


# --- the checks ---------------------------------------------------------------------------------


def _check_settings() -> tuple[Check, Config | None]:
    from glowfin.config import _TOML_CANDIDATES, get_config, user_config_path
    from glowfin.user_config import locked_settings

    try:
        config = get_config()
    except Exception as exc:  # noqa: BLE001 - any parse/validation error is the finding
        first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        return (
            Check(
                "Settings",
                "fail",
                f"The settings can't be read: {first}",
                f"Fix or remove {display_path(user_config_path())} (or the project's "
                ".glowfin.toml).",
            ),
            None,
        )
    files = [p for p in (user_config_path(), *_TOML_CANDIDATES) if p.is_file()]
    where = ", ".join(display_path(p.resolve()) for p in files) or "defaults (no settings file)"
    overrides = sorted(
        {by.split()[1] for by in locked_settings().values() if by.startswith("the ")}
    )
    if overrides:
        where += f"; overridden by {', '.join(overrides)}"
    return Check("Settings", "ok", f"Settings: {where}"), config


def _api_key(config: Config) -> str | None:
    secret = {
        "groq": config.groq_api_key,
        "anthropic": config.anthropic_api_key,
        "openai": config.openai_api_key,
        "openai-compatible": config.llm_api_key,
    }.get(config.generation.llm_backend)
    value = secret.get_secret_value().strip() if secret is not None else ""
    return value or None


def _model_list_request(config: Config) -> tuple[str, dict[str, str]]:
    gen = config.generation
    key = _api_key(config)
    bearer = {"Authorization": f"Bearer {key}"} if key else {}
    if gen.llm_backend == "groq":
        return "https://api.groq.com/openai/v1/models", bearer
    if gen.llm_backend == "anthropic":
        headers = {"x-api-key": key or "", "anthropic-version": "2023-06-01"}
        return "https://api.anthropic.com/v1/models", headers
    if gen.llm_backend == "openai":
        return f"{(gen.base_url or 'https://api.openai.com/v1').rstrip('/')}/models", bearer
    return f"{(gen.base_url or '').rstrip('/')}/models", bearer


def _check_llm(config: Config, online: bool) -> Check:
    from glowfin.api.settings import llm_ready
    from glowfin.config import refused_endpoint
    from glowfin.user_config import KEY_VARS

    gen = config.generation
    backend, model = gen.llm_backend, gen.llm_model
    label = f"Language model ({backend} · {model})"
    refused = refused_endpoint(config)
    if refused is not None:
        return Check(label, "fail", *refused)
    if not llm_ready(config):
        if backend == "openai-compatible":
            return Check(label, "fail", "No endpoint is set.", "glowfin config set endpoint <url>")
        return Check(
            label,
            "fail",
            f"No API key for {backend}.",
            f"glowfin config set-key {backend} (or set {KEY_VARS[backend]})",
        )
    if not online:
        return Check(label, "ok", f"{label}: ready (not checked online)")
    import httpx

    try:
        if backend == "ollama":
            base = config.ollama_base_url.rstrip("/")
            response = httpx.get(f"{base}/api/tags", timeout=5)
            response.raise_for_status()
            names = {str(m.get("name")) for m in response.json().get("models", [])}
            names |= {name.removesuffix(":latest") for name in names}
            if model in names:
                return Check(label, "ok", f"{label}: Ollama is running and has the model")
            return Check(
                label,
                "fail",
                f"Ollama is running but {model} isn't pulled.",
                f"ollama pull {model}",
            )
        url, headers = _model_list_request(config)
        response = httpx.get(url, headers=headers, timeout=8)
    except (httpx.HTTPError, ValueError) as exc:
        return Check(
            label,
            "warn",
            f"Couldn't reach {backend}: {exc}",
            "Check the network connection" + (" and the endpoint." if gen.base_url else "."),
        )
    if response.status_code in (401, 403):
        return Check(
            label,
            "fail",
            f"{backend} rejected the API key.",
            f"Save a new one with: glowfin config set-key {backend}",
        )
    if response.status_code >= 400:
        return Check(label, "warn", f"{backend} answered {response.status_code} to a model list.")
    try:
        ids = {str(item.get("id")) for item in response.json().get("data", [])}
    except (ValueError, AttributeError):
        ids = set()
    ids |= {i.removeprefix("models/") for i in ids}
    if model in ids:
        return Check(label, "ok", f"{label}: the key works and the model is available")
    if backend == "anthropic" or not ids:  # aliases aren't listed
        return Check(label, "ok", f"{label}: the key works")
    return Check(
        label,
        "warn",
        f"The key works, but {backend} doesn't list {model}.",
        "Pick a listed model with: glowfin config set model <name>",
    )


def _check_models() -> Check:
    from glowfin.models import download, is_cached
    from glowfin.models.store import cached_files

    specs = _common.configured_models()
    missing = [spec for spec in specs if not is_cached(spec)]
    if not missing:
        size = sum(p.stat().st_size for s in specs for p in cached_files(s).values())
        return Check(
            "Local models", "ok", f"Local models: all {len(specs)} downloaded ({_gb(size)})"
        )

    def fix() -> str:
        for spec in missing:
            err.print(f"  Downloading {spec.name} ({spec.role}) ...")
            download(spec)
        return f"Downloaded {len(missing)} model(s)."

    names = ", ".join(spec.name.split("/")[-1] for spec in missing)
    return Check(
        "Local models",
        "warn",
        f"{len(missing)} of {len(specs)} local models aren't downloaded yet: {names}.",
        "glowfin doctor --fix (or glowfin models pull); they download on first use otherwise.",
        fix,
    )


def _check_data(config: Config) -> Check:
    data = Path(config.data_dir).expanduser()
    if not data.exists():
        return Check("Data", "ok", f"Data: {display_path(data)} (created on first use)")
    if not os.access(data, os.W_OK):
        return Check(
            "Data", "fail", f"{display_path(data)} isn't writable.", "Fix its permissions."
        )
    free = shutil.disk_usage(data).free
    used = _size(data)
    message = f"Data: {display_path(data)} ({_gb(used)} used, {_gb(free)} free)"
    if free < _LOW_DISK:
        return Check("Data", "warn", message, "Free some disk space: indexing needs room.")
    return Check("Data", "ok", message)


def _check_repos(config: Config) -> list[Check]:
    from glowfin.cli.repos import meaning_coverage
    from glowfin.storage.health import index_problem

    repos = _common.metadata_store().list_repos()
    if not repos:
        return [
            Check(
                "Repositories",
                "info",
                "No repositories indexed yet.",
                "glowfin index <folder or URL>",
            )
        ]
    checks: list[Check] = []
    for repo in repos:
        area = f"Repository {repo.name}"
        exists = Path(repo.source).is_dir()
        problem = index_problem(config, repo)
        if not exists:
            checks.append(
                Check(
                    area,
                    "warn",
                    f"{repo.name}: its folder {display_path(repo.source)} no longer exists.",
                    f"glowfin remove {repo.id[:8]}",
                )
            )
        elif repo.status == "error":
            checks.append(
                Check(
                    area,
                    "warn",
                    f"{repo.name}: the last indexing failed ({repo.error or 'unknown error'}).",
                    "glowfin doctor --fix",
                    _reindex(repo.source, full=False),
                )
            )
        elif problem:
            checks.append(
                Check(area, "warn", problem, "glowfin doctor --fix", _reindex(repo.source))
            )
        elif repo.status in ("pending", "indexing"):
            checks.append(
                Check(
                    area,
                    "info",
                    f"{repo.name} is marked as being indexed. If nothing is indexing it, the last "
                    "run was interrupted.",
                    f"glowfin index {repo.id[:8]}",
                )
            )
        elif coverage := meaning_coverage(repo):
            checks.append(
                Check(
                    area,
                    "info",
                    f"{repo.name}: embedding isn't finished; {coverage}. It is being embedded "
                    "now if glowfin serve or another glowfin index runs on it.",
                    "glowfin doctor --fix",
                    _reindex(repo.source, full=False),
                )
            )
    if not checks:
        checks.append(Check("Repositories", "ok", f"Repositories: {len(repos)} indexed, all ready"))
    return checks


def _reindex(source: str, full: bool = True) -> Callable[[], str]:
    def fix() -> str:
        from glowfin.api.engine import build_state
        from glowfin.cli.repos import index_target

        _common.ensure_models()
        record = index_target(build_state(), source, full=full, out=err)
        return f"Indexed {record.name} again."

    return fix


def _check_web_app() -> Check:
    from glowfin.server import STATIC_DIR

    if (STATIC_DIR / "index.html").is_file():
        return Check("Web app", "ok", "Web app: built")
    return Check(
        "Web app",
        "warn",
        "The web app isn't built in this install, so glowfin serve only offers the API.",
        "In a source checkout, run scripts/build.sh.",
    )


def _check_server(config: Config) -> Check | None:
    from glowfin.cli.warm import find_server

    url = find_server(config)
    if url is None:
        return None
    return Check("Server", "info", f"A Glowfin server is running at {url}; glowfin ask uses it.")


def run_checks(online: bool) -> list[Check]:
    from glowfin import __version__

    checks = [
        Check(
            "Glowfin",
            "ok",
            f"Glowfin {__version__} · Python {platform.python_version()} · {platform.system()}",
        )
    ]
    settings, config = _check_settings()
    checks.append(settings)
    if config is None:
        return checks
    checks.append(_check_llm(config, online))
    checks.append(_check_models())
    checks.append(_check_data(config))
    checks.extend(_check_repos(config))
    checks.append(_check_web_app())
    server = _check_server(config) if online else None
    if server is not None:
        checks.append(server)
    return checks


def _print(checks: list[Check]) -> None:
    for check in checks:
        console.print(f" {_ICONS[check.status]} {escape(check.message)}")
        if check.hint and check.status != "ok":
            console.print(f"     [dim]Fix:[/dim] {escape(check.hint)}")
    fails = sum(c.status == "fail" for c in checks)
    warns = sum(c.status == "warn" for c in checks)
    if not fails and not warns:
        console.print("\n[green]Everything looks good.[/green]")
        return
    parts = []
    if fails:
        parts.append(f"{fails} problem{'s' if fails != 1 else ''}")
    if warns:
        parts.append(f"{warns} warning{'s' if warns != 1 else ''}")
    tail = (
        " Run glowfin doctor --fix to repair the fixable ones."
        if any(c.fix for c in checks)
        else ""
    )
    console.print(f"\n{' and '.join(parts)}.{tail}")


def doctor(
    fix: bool = typer.Option(
        False,
        "--fix",
        help="Download missing models, rebuild out-of-date indexes and finish embedding.",
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Skip the online checks (the API key and a running server)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print the checks as JSON."),
) -> None:
    """Check the setup: settings, API key, local models, disk, indexes and the web app."""
    checks = run_checks(online=not offline)
    fixable = [c for c in checks if c.fix is not None]
    if fix and fixable:
        for check in fixable:
            err.print(f"Fixing: {escape(check.message)}")
            assert check.fix is not None
            try:
                err.print(f"  {escape(check.fix())}")
            except typer.Exit:
                err.print("  [red]That didn't work; see above.[/red]")
        from glowfin.config import get_config

        get_config.cache_clear()
        checks = run_checks(online=not offline)
    if json_out:
        emit_json([c.to_dict() for c in checks])
    else:
        _print(checks)
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(1)
