"""Glowfin command-line interface.

A thin typer layer over the same engine the server uses, grouped by purpose:

* repositories (``index``, ``list``, ``status``, ``remove``) in :mod:`glowfin.cli.repos`;
* questions (``ask``, ``chat``, ``explain``, ``guide``, ``check``, ``usage``) in
  :mod:`glowfin.cli.answers`;
* exploring the code (``tour``, ``diagram``) in :mod:`glowfin.cli.explore`;
* documentation drift (``drift``) in :mod:`glowfin.cli.drift`;
* setup (``serve``, ``models``, ``config``, ``doctor``) in :mod:`glowfin.cli.system` and
  :mod:`glowfin.cli.doctor`.

Commands find their repository by name, id, folder or URL, or from the current folder.
Heavy modules (the engine, storage, model runtime, LLM SDKs) are imported inside the commands
that need them, so ``glowfin --help`` and typos answer instantly.
"""

from __future__ import annotations

import sys

import click
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from glowfin.cli._app import app, console
from glowfin.utils.logger import get_logger

# isort: off
# Registers the commands, in the order `glowfin --help` lists them.
from glowfin.cli import repos, answers, explore, drift, system  # noqa: F401
from glowfin.cli.answers import GUIDE_SECTIONS
# isort: on

__all__ = ["GUIDE_SECTIONS", "app", "legacy_main", "main"]

logger = get_logger("cli")


def _ensure_utf8_stdio() -> None:
    """Use UTF-8 on stdout and stderr so Unicode symbols work when redirected on Windows."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
        if encoding not in ("utf-8", "utf8"):
            reconfigure = getattr(stream, "reconfigure", None)
            if callable(reconfigure):
                reconfigure(encoding="utf-8", errors="replace")


def main() -> None:
    """Entry point: run the Typer app, turning unexpected crashes into a clean message.

    Typer/Click already exit cleanly for expected control flow (``typer.Exit``,
    ``--help``, argument errors, Ctrl-C). Anything else reaching here is a bug or an
    environment problem the user can't do anything about by reading a stack trace,
    so it's logged (visible with ``--verbose`` or ``GLOWFIN_LOG_LEVEL=DEBUG``) and
    summarized instead of dumped raw.
    """
    _ensure_utf8_stdio()
    try:
        app()
    except (typer.Exit, click.exceptions.ClickException, click.exceptions.Abort):
        raise
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/yellow]")
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - last-resort boundary between us and the user
        logger.debug("Unhandled error in %s", sys.argv, exc_info=True)
        Console(stderr=True).print(
            Panel.fit(
                escape(f"{exc}"),
                title=f"[bold red]✗ {type(exc).__name__}[/bold red]",
                border_style="red",
                subtitle="run with --verbose for the full traceback",
            )
        )
        sys.exit(1)


def legacy_main() -> None:
    """Entry point for the pre-rename ``repolens`` command: the same CLI, plus a notice."""
    Console(stderr=True).print(
        "[yellow]RepoLens is now called Glowfin. `repolens` still works for now, but it will be "
        "removed in a future release: use `glowfin` instead.[/yellow]"
    )
    main()
