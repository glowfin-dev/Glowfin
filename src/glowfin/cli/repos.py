"""Repository commands: ``index``, ``list``, ``status`` and ``remove``.

``list``, ``status`` and ``remove`` read the metadata store directly, without loading the
search machinery, so they answer at once.
"""

from __future__ import annotations

import subprocess
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from glowfin.cli import _common
from glowfin.cli._app import REPOS, app, console, err
from glowfin.cli._common import (
    REPO_HELP,
    ago,
    complete_repo,
    display_path,
    emit_json,
    print_table,
)
from glowfin.storage.lookup import _web_key, _web_port, is_url, match_repo, repo_at
from glowfin.utils.files import remove_tree
from glowfin.utils.shell import shell_quote

if TYPE_CHECKING:
    from glowfin.api.engine import AppState
    from glowfin.config import Config
    from glowfin.storage.metadata import RepoRecord

_STAGES = {
    "scan": "Scanning files",
    "parse": "Reading code",
    "store": "Writing index",
    "ready": "Embedding",
    "embed": "Embedding",
    "done": "Done",
}
# Below this many sections to embed, the run ends too soon to point out it is searchable early.
_EARLY_NOTICE_SECTIONS = 300


def meaning_coverage(record: RepoRecord) -> str | None:
    """How much of a ready repo can be searched by meaning, while embedding is unfinished."""
    if record.status != "ready" or record.vectors_pending <= 0 or not record.num_chunks:
        return None
    done, total = record.meaning_progress()
    return f"search by meaning covers {done:,} of {total:,} sections ({done * 100 // total}%)"


def _fail(message: str, code: int = 1) -> typer.Exit:
    err.print(f"[red]{escape(message)}[/red]")
    return typer.Exit(code)


def _same_origin(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    from glowfin.storage.snapshots import strip_credentials

    a, b = strip_credentials(a), strip_credentials(b)
    key_a, key_b = _web_key(a), _web_key(b)
    if key_a and key_b:
        if key_a != key_b:
            return False
        port_a, port_b = _web_port(a), _web_port(b)
        return port_a is None or port_b is None or port_a == port_b
    if key_a or key_b:
        return False
    if not is_url(a) and not is_url(b):
        pa, pb = Path(a), Path(b)
        if pa.is_absolute() and pb.is_absolute():
            return pa.resolve() == pb.resolve()
    if is_url(a) and is_url(b):
        return a.strip().rstrip("/").removesuffix(".git") == b.strip().rstrip("/").removesuffix(
            ".git"
        )
    return a == b


def index_target(
    state: AppState,
    target: str | None,
    *,
    name: str | None = None,
    full: bool = False,
    ref: str | None = None,
    out: Console = console,
) -> RepoRecord:
    """Index a folder, a clone URL or an indexed repository (by name or id), printing progress.

    A URL is cloned once into Glowfin's data folder; indexing it again pulls the latest
    commits first. Without a target, the repository the current folder is in is indexed.
    """
    from glowfin.storage.snapshots import is_snapshot, repo_origin, snapshot_origins
    from glowfin.storage.sources import (
        CloneError,
        clone_dir,
        clone_repository,
        git_root,
        is_clone,
        repo_name_from_url,
        update_clone,
    )

    def version_origins(record: RepoRecord) -> list[str]:
        origins: list[str] = []
        for raw in snapshot_origins(record.source):
            if not is_url(raw) and is_clone(raw, state.data_dir):
                if (Path(raw) / ".git").exists():
                    origins.append(repo_origin(raw))
            else:
                origins.append(raw)
        clone = clone_dir(state.data_dir, record.id)
        if (clone / ".git").exists():
            origins.append(repo_origin(clone))
        return origins

    def version_named(wanted: str, *origins: str | None) -> RepoRecord | None:
        """The indexed version (a snapshot of a ref) called ``wanted`` from the same repo."""
        versions = [
            (r, version_origins(r))
            for r in state.metadata.list_repos()
            if r.name == wanted and is_snapshot(r.source, state.data_dir)
        ]
        for candidate in origins:
            if not candidate:
                continue
            for record, existing_origins in versions:
                if any(_same_origin(existing, candidate) for existing in existing_origins):
                    return record
        return None

    repo_id: str | None = None
    replaced: str | None = None  # a version's previous snapshot, deleted once re-indexed
    given = name
    cwd = Path.cwd().resolve()
    if target is None:
        source = str(git_root(cwd) or cwd)
        base = Path(source).name
    elif Path(target).expanduser().is_dir():
        source = str(Path(target).expanduser().resolve())
        base = Path(source).name
    elif is_url(target):
        from glowfin.api.security import is_safe_clone_url

        if not is_safe_clone_url(target):
            raise _fail("Only https://, ssh:// and git@host:path URLs can be cloned.", 2)
        existing = _common.match_or_exit(state.metadata.list_repos(), target, cwd)
        base = existing.name if existing is not None else repo_name_from_url(target)
        if existing is not None:
            source, repo_id = existing.source, existing.id
            if is_clone(source, state.data_dir):
                with out.status(f"Pulling the latest commits of {escape(target)} ..."):
                    problem = update_clone(Path(source))
                if problem:
                    err.print(
                        f"[yellow]Couldn't pull the latest commits ({escape(problem)}); "
                        "indexing the copy already here.[/yellow]"
                    )
        else:
            # A version of a URL that isn't indexed itself is made from a clone named after the
            # version's own id, so removing the version removes the clone too. Indexing that
            # version again reuses the clone.
            version = version_named(given or f"{base}@{ref}", target) if ref else None
            repo_id = version.id if version is not None else str(uuid.uuid4())
            folder = clone_dir(state.data_dir, repo_id)
            if (folder / ".git").is_dir():
                with out.status(f"Pulling the latest commits of {escape(target)} ..."):
                    problem = update_clone(folder)
                if problem:
                    err.print(
                        f"[yellow]Couldn't pull the latest commits ({escape(problem)}).[/yellow]"
                    )
            else:
                try:
                    with out.status(f"Cloning {escape(target)} ..."):
                        clone_repository(target, folder)
                except CloneError as exc:
                    raise _fail(str(exc)) from None
            source, name = str(folder), name or base
    else:
        existing = _common.match_or_exit(state.metadata.list_repos(), target, cwd)
        if existing is None:
            raise _fail(f"{target} is neither a folder, a clone URL nor an indexed repository.")
        source, repo_id, base = existing.source, existing.id, existing.name
        if not Path(source).is_dir():
            raise _fail(f"{existing.name}'s folder {source} no longer exists.")

    if ref:
        from glowfin.storage.snapshots import SnapshotError, checkout_ref

        try:
            snapshot, sha = checkout_ref(source, ref, state.data_dir)
        except SnapshotError as exc:
            raise _fail(str(exc)) from None
        out.print(f"Indexing {escape(ref)} ({sha[:10]}) from a snapshot of {escape(source)}")
        name = given or f"{base}@{ref}"
        # The same version again (a branch that moved on) updates that repository rather than
        # adding a second one with its name. A version of a clone made for it keeps the clone's
        # id; any other version is a repository of its own.
        source_origin = repo_origin(source)
        version = version_named(name, str(Path(source).resolve()), source_origin)
        if version is not None:
            repo_id = version.id
        elif repo_id is not None and state.metadata.get_repo(repo_id) is not None:
            repo_id = None
        replaced = version.source if version is not None else None
        source = str(snapshot)

    from glowfin.storage.pipeline import IndexBusyError
    from glowfin.storage.symbols import SymbolTableError

    try:
        result = _run_pipeline(state, source, repo_id, name, full, out)
    except (IndexBusyError, SymbolTableError) as exc:
        raise _fail(str(exc)) from None
    except KeyboardInterrupt:
        record = state.metadata.find_repo_by_source(str(Path(source).resolve()))
        if record is not None and record.status == "ready":
            coverage = meaning_coverage(record)
            again = f"glowfin index {escape(shell_quote(record.name))}"
            out.print(
                f"[yellow]Stopped.[/yellow] {escape(record.name)} can be asked about"
                + (f"; {coverage}. Finish with: {again}" if coverage else ".")
            )
        else:
            out.print("[yellow]Stopped before the index was updated.[/yellow]")
        raise typer.Exit(130) from None
    if replaced and replaced != source and is_snapshot(replaced, state.data_dir):
        remove_tree(replaced)
    if result.full_rebuild:
        what = f"built from scratch, {result.embedded_chunks:,} sections embedded"
    elif result.changed_files or result.removed_files:
        what = (
            f"{result.changed_files} changed and {result.removed_files} removed files updated, "
            f"{result.embedded_chunks:,} sections embedded"
        )
    elif result.embedded_chunks:
        what = f"finished embedding the last {result.embedded_chunks:,} sections"
    else:
        what = "already up to date"
    out.print(
        Panel.fit(
            f"[bold]{escape(result.name)}[/bold]  {escape(display_path(source))}\n"
            f"{result.num_files:,} files, {result.num_chunks:,} sections ({what})\n"
            f"Languages: {', '.join(result.languages) or 'none'}\n\n"
            f"[dim]Ask about it:[/dim] glowfin chat {escape(shell_quote(result.name))}",
            title="✓ Indexed",
            border_style="green",
        )
    )
    record = state.metadata.get_repo(result.repo_id)
    assert record is not None
    return record


def _run_pipeline(
    state: AppState,
    source: str,
    repo_id: str | None,
    name: str | None,
    full: bool,
    out: Console,
) -> Any:
    from rich.progress import BarColumn, Progress, TextColumn, TimeRemainingColumn

    from glowfin.storage.pipeline import IndexProgress

    with Progress(
        TextColumn("[bold]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeRemainingColumn(),
        console=out,
        transient=True,
    ) as bar:
        task = bar.add_task(_STAGES["scan"], total=None)

        def on_progress(event: IndexProgress) -> None:
            if event.stage == "ready" and event.total >= _EARLY_NOTICE_SECTIONS:
                label = name or Path(source).name
                bar.console.print(
                    f"[green]✓[/green] {escape(label)} can be asked about now, by words and "
                    f"names. Adding search by meaning to {event.total:,} sections: Ctrl-C stops "
                    "it, and indexing again picks up where it stopped."
                )
            bar.update(
                task,
                description=_STAGES.get(event.stage, event.stage),
                completed=event.current,
                total=event.total or None,
            )

        return state.pipeline.index(source, repo_id, name, on_progress, full=full)


def index_offer(state: AppState) -> Any:
    """For :func:`_common.resolve_repo`: index what the user agreed to, on stderr."""
    return lambda target: index_target(state, target, out=err)


@app.command(rich_help_panel=REPOS)
def index(
    target: str = typer.Argument(
        None,
        help="A folder, a clone URL, or an indexed repository's name. Default: the repository "
        "the current folder is in.",
        autocompletion=complete_repo,
        show_default=False,
    ),
    name: str = typer.Option(None, "--name", "-n", help="Display name for the repository."),
    full: bool = typer.Option(
        False, "--full", help="Rebuild everything instead of updating only changed files."
    ),
    ref: str = typer.Option(
        None, "--ref", help="Index this tag, branch or commit instead of the working tree."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print the repository as JSON."),
) -> None:
    """Index a repository (again: only files that changed are re-read)."""
    _common.ensure_models()
    from glowfin.api.engine import build_state

    state = build_state()
    record = index_target(
        state, target, name=name, full=full, ref=ref, out=err if json_out else console
    )
    if json_out:
        emit_json(repo_json(state.config, record))


def repo_json(config: Config, record: RepoRecord) -> dict[str, Any]:
    from glowfin.storage.health import index_problem
    from glowfin.utils.links import forge_for

    exists = Path(record.source).is_dir()
    forge = forge_for(str(Path(record.source).resolve())) if exists else None
    return {
        **asdict(record),
        "folder_exists": exists,
        "web_url": forge.web_url if forge else None,
        "problem": index_problem(config, record),
    }


def _state_label(config: Config, record: RepoRecord) -> str:
    from glowfin.storage.health import index_problem

    if record.status in ("pending", "indexing"):
        return "[cyan]indexing[/cyan]"
    if record.status == "error":
        return "[red]failed[/red]"
    if not Path(record.source).is_dir():
        return "[yellow]folder missing[/yellow]"
    if index_problem(config, record):
        return "[yellow]needs rebuild[/yellow]"
    if meaning_coverage(record):
        done, total = record.meaning_progress()
        return f"[green]ready[/green] [dim](meaning {done * 100 // total}%)[/dim]"
    return "[green]ready[/green]"


@app.command("list", rich_help_panel=REPOS)
def list_repos(
    json_out: bool = typer.Option(False, "--json", help="Print the repositories as JSON."),
) -> None:
    """List the indexed repositories."""
    from glowfin.config import get_config

    config = get_config()
    repos = _common.metadata_store().list_repos()
    if json_out:
        emit_json([repo_json(config, r) for r in repos])
        return
    if not repos:
        console.print("No repositories yet. Index one with: glowfin index <folder or URL>")
        return
    here = repo_at(repos, Path.cwd().resolve())
    table = Table(box=None, header_style="bold", pad_edge=False)
    table.add_column("", width=1)
    for column in ("Name", "Status"):
        table.add_column(column)
    table.add_column("Files", justify="right")
    for column in ("Indexed", "Folder", "Id"):
        table.add_column(column)
    for repo in repos:
        folder = escape(display_path(repo.source))
        if Path(repo.source).is_dir():
            folder = f"[link={Path(repo.source).resolve().as_uri()}]{folder}[/link]"
        table.add_row(
            "[cyan]●[/cyan]" if here and repo.id == here.id else "",
            f"[bold]{escape(repo.name)}[/bold]",
            _state_label(config, repo),
            f"{repo.num_files:,}",
            ago(repo.updated_at),
            folder,
            f"[dim]{repo.id[:8]}[/dim]",
        )
    print_table(table)
    if here:
        console.print("[dim]● the repository the current folder is in[/dim]")


def _head(source: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", source, "rev-parse", "HEAD"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


@app.command(rich_help_panel=REPOS)
def status(
    repo: str = typer.Argument(
        None, help=REPO_HELP, autocompletion=complete_repo, show_default=False
    ),
    json_out: bool = typer.Option(False, "--json", help="Print the status as JSON."),
) -> None:
    """Show a repository's index: what it holds, whether it is up to date, and its history."""
    from glowfin.config import get_config

    config = get_config()
    metadata = _common.metadata_store()
    record = _common.resolve_repo(repo, metadata)
    info = repo_json(config, record)
    head = _head(record.source) if info["folder_exists"] else None
    info["head_sha"] = head
    info["conversations"] = len(metadata.list_conversations(record.id))
    report = metadata.latest_drift_report(record.id)
    if report is not None:
        counts = report.get("counts", {})
        info["drift"] = {
            "checked_at": metadata.latest_drift_report_time(record.id),
            "problems": counts.get("contradicted", 0) + counts.get("stale", 0),
            "counts": counts,
        }
    else:
        info["drift"] = None
    if json_out:
        emit_json(info)
        return

    name = shell_quote(record.name)
    console.print(f"[bold]{escape(record.name)}[/bold]  {_state_label(config, record)}")
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim")
    grid.add_column()
    folder = escape(display_path(record.source))
    if info["folder_exists"]:
        folder = f"[link={Path(record.source).resolve().as_uri()}]{folder}[/link]"
    else:
        folder += "  [yellow](no longer exists)[/yellow]"
    grid.add_row("Folder", folder)
    if info["web_url"]:
        grid.add_row("On the web", f"[link={info['web_url']}]{escape(info['web_url'])}[/link]")
    commit = record.head_sha[:7] if record.head_sha else "not a git checkout"
    grid.add_row("Indexed", f"{ago(record.updated_at)}, at commit {commit}")
    if head and record.head_sha and head != record.head_sha:
        grid.add_row(
            "",
            f"[yellow]The checkout is now at {head[:7]}. Update the index with: glowfin index "
            f"{escape(name)}[/yellow]",
        )
    languages = ", ".join(record.languages) or "none"
    grid.add_row(
        "Contents", f"{record.num_files:,} files, {record.num_chunks:,} sections ({languages})"
    )
    coverage = meaning_coverage(record)
    if coverage:
        grid.add_row(
            "Search",
            f"by words and names; {coverage}. Finish with: glowfin index {escape(name)}",
        )
    if record.status == "error" and record.error:
        grid.add_row("Last error", f"[red]{escape(record.error)}[/red]")
    if info["problem"]:
        grid.add_row("Index", f"[yellow]{escape(info['problem'])}[/yellow]")
    grid.add_row("Conversations", f"{info['conversations']:,}")
    drift = info["drift"]
    if drift:
        problems = drift["problems"]
        found = f"{problems} problem{'s' if problems != 1 else ''}" if problems else "no problems"
        grid.add_row("Docs check", f"{ago(drift['checked_at'])}: {found}")
    else:
        grid.add_row("Docs check", f"never (run: glowfin drift --repo {escape(name)})")
    grid.add_row("Id", record.id)
    console.print(grid)


@app.command(rich_help_panel=REPOS)
def remove(
    repo: str = typer.Argument(
        None, help=REPO_HELP, autocompletion=complete_repo, show_default=False
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Remove without asking first."),
) -> None:
    """Remove a repository's index, conversations and drift reports. Your files stay as they are."""
    from glowfin.config import get_config
    from glowfin.storage.snapshots import is_snapshot
    from glowfin.storage.sources import is_clone, remove_repo

    config = get_config()
    metadata = _common.metadata_store()
    record = _common.resolve_repo(repo, metadata)
    # Deleting needs the repository itself to be named, not just a path inside it.
    if repo and match_repo(metadata.list_repos(), repo, Path.cwd(), inside=False) is None:
        raise _fail(
            f"{repo} is inside {record.name}, not a repository of its own. To remove all of "
            f"{record.name}: glowfin remove {record.id[:8]}",
            2,
        )
    chats = len(metadata.list_conversations(record.id))
    made_by_us = is_clone(record.source, config.data_dir) or is_snapshot(
        record.source, config.data_dir
    )
    what = (
        "The copy of the code Glowfin made is deleted too."
        if made_by_us
        else f"The folder {display_path(record.source)} is not touched."
    )
    if not yes:
        if not _common.interactive():
            raise _fail("Pass --yes to remove a repository without being asked.", 2)
        err.print(
            f"This removes [bold]{escape(record.name)}[/bold]: its index, {chats} "
            f"conversation{'s' if chats != 1 else ''} and its drift reports. {escape(what)}"
        )
        if not typer.confirm("Remove it?", default=False, err=True):
            err.print("Nothing was removed.")
            raise typer.Exit(1)
    remove_repo(metadata, config.data_dir, record)
    console.print(f"Removed {escape(record.name)}. {escape(what)}")
