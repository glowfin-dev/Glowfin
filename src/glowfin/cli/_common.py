"""Helpers the commands share: local models, finding the repository a command is about,
links to code, and printing.

Commands call these through the module (``_common.ensure_models()``), so tests can replace them.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.markup import escape

from glowfin.cli._app import console, err
from glowfin.storage.lookup import AmbiguousRepoError, indexable, is_url, match_repo
from glowfin.storage.lookup import repo_at as repo_at  # for the commands
from glowfin.utils.shell import shell_quote

if TYPE_CHECKING:
    from rich.table import Table

    from glowfin.models import ModelSpec
    from glowfin.storage.metadata import MetadataStore, RepoRecord

REPO_HELP = (
    "The repository: its name, id (the first characters are enough), folder or URL. "
    "Default: the repository the current folder is in."
)


# --- local models ------------------------------------------------------------------------


def configured_models() -> list[ModelSpec]:
    """The models the current configuration uses: embedder, rerankers, NLI checker."""
    from glowfin.config import get_config
    from glowfin.models import configured_models as models_for

    return models_for(get_config())


def ensure_models() -> None:
    """Download any missing model once, up front, with a clear message instead of a surprise."""
    from glowfin.models import ModelNotAvailableError, download, is_cached

    missing = [spec for spec in configured_models() if not is_cached(spec)]
    if not missing:
        return
    err.print(
        "[bold]First run:[/bold] downloading the local models Glowfin needs (about 1 GB). This "
        "happens once; after that Glowfin works offline (apart from your LLM provider)."
    )
    for spec in missing:
        err.print(f"  • {spec.name} ({spec.role})")
        try:
            download(spec)
        except ModelNotAvailableError as exc:
            err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1) from None


def preload_models() -> None:
    """Load the search models in the background while the rest of the command starts up.

    The NLI checker is left out on purpose: loading it now would compete with reranking for
    the CPU, and the engine loads it while the LLM writes the answer instead.
    """
    from glowfin.config import get_config
    from glowfin.models import preload

    config = get_config()
    rerankers = [config.retrieval.reranker, config.retrieval.precise_reranker]
    preload(config.index.embedding_model, [name for name in rerankers if name])


# --- finding the repository ----------------------------------------------------------------


def metadata_store() -> MetadataStore:
    from glowfin.config import get_config
    from glowfin.storage.metadata import MetadataStore

    return MetadataStore(get_config().data_dir)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def match_or_exit(repos: list[RepoRecord], target: str | None, cwd: Path) -> RepoRecord | None:
    """:func:`match_repo`, but when several repositories match, lists them with their ids and
    exits."""
    try:
        return match_repo(repos, target, cwd)
    except AmbiguousRepoError as exc:
        err.print(f"[red]{escape(str(exc))}[/red] Name one by its id:")
        for repo in exc.matches:
            err.print(f"  {repo.id[:8]}  {escape(repo.name)}  {escape(display_path(repo.source))}")
        raise typer.Exit(2) from None


def resolve_repo(
    target: str | None,
    metadata: MetadataStore | None = None,
    *,
    index: Callable[[str], RepoRecord] | None = None,
) -> RepoRecord:
    """The repository a command is about (see :func:`match_repo`).

    When it isn't indexed yet and ``index`` is given, offers to index it first (only when
    someone is at the terminal to answer). Otherwise explains what to run, and exits.
    """
    metadata = metadata or metadata_store()
    repos = metadata.list_repos()
    cwd = Path.cwd()
    found = match_or_exit(repos, target, cwd)
    if found is not None:
        return found
    candidate = indexable(target, cwd)
    if candidate is None:
        if target:
            err.print(f"[red]No indexed repository matches {escape(repr(target))}.[/red]")
        else:
            err.print(
                "[red]The current folder isn't in an indexed repository.[/red] Pass --repo, or "
                "run the command inside a repository."
            )
        err.print(
            "See them with: glowfin list" if repos else "Index one with: glowfin index <folder>"
        )
        raise typer.Exit(1)
    shown = candidate if is_url(candidate) else display_path(candidate)
    if (
        index is not None
        and interactive()
        and typer.confirm(f"{shown} isn't indexed yet. Index it now?", default=True, err=True)
    ):
        return index(candidate)
    err.print(f"[red]{escape(shown)} isn't indexed yet.[/red] Index it with:")
    err.print(f"  glowfin index {escape(shell_quote(candidate))}")
    raise typer.Exit(1)


def complete_repo(incomplete: str) -> list[tuple[str, str]]:
    """Shell completion for repository arguments: indexed repository names."""
    try:
        repos = metadata_store().list_repos()
    except Exception:  # noqa: BLE001 - completion must never print a traceback into the shell
        return []
    prefix = incomplete.lower()
    return [
        (repo.name, display_path(repo.source))
        for repo in repos
        if repo.name.lower().startswith(prefix)
    ]


# --- output files ---------------------------------------------------------------------------


def prepare_outputs(*paths: Path) -> list[Path]:
    """Prepare folders before spending time or LLM tokens on a result we can't save.

    Returns the paths to write to, with ``~`` expanded: shells leave it in ``--out=~/file``.
    """
    outs = []
    for path in paths:
        try:
            outs.append(path.expanduser())
        except RuntimeError:
            err.print(
                f"[red]Can't write {escape(str(path))}: its home folder can't be found.[/red]",
                soft_wrap=True,
            )
            raise typer.Exit(1) from None

    # Check the whole set before mkdir can turn another output into a folder.
    if len(outs) > 1:
        destinations = {Path(os.path.realpath(out)): out for out in outs}
        for path, child in destinations.items():
            for parent in path.parents:
                if parent not in destinations:
                    continue
                folder = destinations[parent]
                err.print(
                    f"[red]Can't write {escape(str(child))}: {escape(str(folder))} "
                    "is also an output file, not a folder.[/red]",
                    soft_wrap=True,
                )
                raise typer.Exit(1)

    for out in outs:
        reason = None
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            # An existing file may be writable even where new ones can't be made.
            if out.is_dir():
                reason = "the output is a folder"
            elif out.exists():
                if not os.access(out, os.W_OK):
                    reason = "the file isn't writable"
            elif not os.access(out.parent, os.W_OK | os.X_OK):
                reason = "the folder isn't writable"
        except (FileExistsError, NotADirectoryError):
            reason = "part of that path is a file, not a folder"
        except OSError as exc:
            reason = exc.strerror or str(exc)
        if reason:
            err.print(
                f"[red]Can't write {escape(str(out))}: {escape(reason)}.[/red]", soft_wrap=True
            )
            raise typer.Exit(1)
    return outs


# --- printing -------------------------------------------------------------------------------


def display_path(path: str | Path) -> str:
    """``/home/me/code/app`` -> ``~/code/app``."""
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home) :] if text == home or text.startswith(home + os.sep) else text


def repo_path(record: RepoRecord, path: str) -> str:
    """``./src/a.py`` or ``/home/me/app/src/a.py`` -> ``src/a.py``, as the index stores it."""
    root = Path(record.source).resolve()
    full = (root / path).resolve()
    return full.relative_to(root).as_posix() if full.is_relative_to(root) else path


def ago(timestamp: str | None) -> str:
    """``2026-10-05T14:00:00+00:00`` -> ``3 hours ago``."""
    if not timestamp:
        return "never"
    try:
        when = datetime.fromisoformat(timestamp)
    except ValueError:
        return timestamp
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = max(0, int((datetime.now(UTC) - when).total_seconds()))
    for size, unit in ((86_400 * 30, "month"), (86_400, "day"), (3_600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return "just now"


def code_link(editor: str, root: str | Path, file: str, line: int = 1) -> str:
    """A link that opens ``file`` (relative to ``root``) at ``line``: in the configured editor,
    else as a file URL. Terminals that support hyperlinks make it clickable."""
    from glowfin.utils.links import editor_url

    path = Path(root) / file
    return editor_url(editor, path, line) or path.resolve().as_uri()


def emit_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, default=str, ensure_ascii=False) + "\n")


def print_table(table: Table) -> None:
    """Print a table: fitted to a terminal, or with every cell in full when output is piped."""
    if console.is_terminal:
        console.print(table)
        return
    unlimited = console.options.update(max_width=sys.maxsize)
    table.width = console.measure(table, options=unlimited).maximum
    console.print(table, crop=False)


def print_usage(data: dict[str, Any], out: Console) -> None:
    if data.get("cached_answer"):
        out.print("[dim]From the cache: no tokens used.[/dim]")
        return
    if not data.get("calls"):
        return
    cached = data.get("cached_tokens", 0)
    note = f" ({cached:,} from the provider's cache)" if cached else ""
    out.print(
        f"[dim]Tokens: {data['prompt_tokens']:,} in{note}, "
        f"{data['completion_tokens']:,} out, {data['calls']} call(s).[/dim]"
    )
