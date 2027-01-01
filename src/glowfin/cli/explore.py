"""Exploring the code: ``tour`` (a reading path through a feature) and ``diagram`` (call flows
and module maps).

Diagrams need no models and no LLM: they come straight from the symbol table, so they print at
once. Tours search like a question does, then spend one LLM call on notes for every stop (or
none with ``--no-llm``).
"""

from __future__ import annotations

import asyncio
import codecs
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.markup import escape
from rich.padding import Padding
from rich.text import Text
from rich.tree import Tree

from glowfin.cli import _common
from glowfin.cli._app import EXPLORE, app, console, err
from glowfin.cli._common import REPO_HELP, complete_repo, emit_json, print_usage
from glowfin.cli.answers import _check_ready, _Engine, styled_answer
from glowfin.cli.repos import index_offer
from glowfin.generation.citation_paths import display_citations

if TYPE_CHECKING:
    from collections.abc import Callable

    from glowfin.explore.diagrams import Diagram, Node
    from glowfin.storage.metadata import RepoRecord

_REPO_OPTION = typer.Option(
    None, "--repo", "-r", help=REPO_HELP, autocompletion=complete_repo, show_default=False
)


def _location_link(record: RepoRecord, editor: str) -> Callable[[str, int], str]:
    return lambda file, line: _common.code_link(editor, record.source, file, line)


def _permalinks(record: RepoRecord) -> Callable[[str, int, int], str | None] | None:
    from glowfin.utils.links import forge_for, permalink

    forge = forge_for(str(Path(record.source).resolve()))
    if forge is None or not record.head_sha:
        return None
    sha = record.head_sha
    return lambda path, start, end: permalink(forge, sha, path, start, end)


# --- diagram -------------------------------------------------------------------------------------


@app.command(rich_help_panel=EXPLORE)
def diagram(
    target: str = typer.Argument(
        None,
        help="A function, class or method: its name (Parent.name works) or FILE:LINE. Leave it "
        "out for a map of the main modules.",
        show_default=False,
    ),
    repo: str = _REPO_OPTION,
    depth: int = typer.Option(2, "--depth", min=1, max=4, help="Levels of calls to follow down."),
    path: str = typer.Option(
        "", "--path", help="Module map: only files under this folder.", show_default=False
    ),
    limit: int = typer.Option(18, "--limit", min=2, max=60, help="Module map: how many files."),
    mermaid: bool = typer.Option(
        False, "--mermaid", help="Print the diagram as Mermaid instead of a tree."
    ),
    out: Path = typer.Option(
        None,
        "--out",
        "-o",
        help="Save the diagram: .md (Mermaid in Markdown, renders on GitHub) or .mmd.",
        show_default=False,
    ),
    json_out: bool = typer.Option(False, "--json", help="Print nodes, edges and Mermaid as JSON."),
) -> None:
    """Draw what calls a function and what it calls, or how the main modules depend on each other.

    Built from the index, so it is instant and costs no LLM tokens. Names defined in several
    places (like `get`) aren't guessed: those calls are left out.
    """
    from glowfin.config import get_config
    from glowfin.explore.diagrams import (
        AmbiguousTargetError,
        DiagramError,
        call_flow,
        find_definition,
        module_map,
    )
    from glowfin.retrieval.repomap import RepoMap
    from glowfin.storage.paths import repomap_path, symbols_db_path
    from glowfin.storage.symbols import SymbolStore

    if out is not None and out.suffix.lower() not in {".md", ".mmd", ".markdown"}:
        err.print("[red]Save diagrams as .md (Markdown) or .mmd (Mermaid).[/red]")
        raise typer.Exit(2)
    if out is not None and not json_out:
        (out,) = _common.prepare_outputs(out)
    config = get_config()
    record = _common.resolve_repo(repo)
    _check_ready(record)
    if not symbols_db_path(config.data_dir, record.id).exists():
        err.print(
            f"[red]{escape(record.name)} was indexed by an older version without a symbol "
            f"table.[/red] Index it again: glowfin index {escape(record.name)}"
        )
        raise typer.Exit(1)
    table = SymbolStore(record.id, config.data_dir).load()
    try:
        if target:
            file, _, line = target.rpartition(":")
            if file and line.isdigit():
                target = f"{_common.repo_path(record, file)}:{line}"
            drawing = call_flow(table, find_definition(table, target), depth=depth)
        else:
            repo_map = RepoMap.load(repomap_path(config.data_dir, record.id))
            ranked = [f.path for f in repo_map.files] if repo_map else []
            drawing = module_map(table, ranked, prefix=path, limit=limit)
    except AmbiguousTargetError as exc:
        err.print(f"[red]{escape(str(exc))}[/red]")
        for d in exc.candidates[:10]:
            err.print(f"  {escape(d.qualified_name)}  [dim]{escape(d.file)}:{d.start}[/dim]")
        raise typer.Exit(2) from None
    except DiagramError as exc:
        err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None

    permalinks = _permalinks(record)
    node_link = (lambda n: permalinks(n.file, n.start, n.end)) if permalinks else None
    if json_out:
        emit_json(drawing.to_dict(node_link))
        return
    if out is not None:
        text = drawing.to_mermaid(node_link)
        if out.suffix.lower() != ".mmd":
            notes = "".join(f"\n- {note}" for note in drawing.notes)
            commit = f" at commit `{record.head_sha[:10]}`" if record.head_sha else ""
            text = (
                f"# {drawing.title}\n\n_{record.name}{commit}, drawn by Glowfin from the code._"
                f"\n\n```mermaid\n{text}```\n{notes}\n"
            )
        out.write_text(text, encoding="utf-8")
        err.print(f"Wrote {escape(str(out))}")
        return
    if mermaid:
        sys.stdout.write(drawing.to_mermaid(node_link))
        return
    link = _location_link(record, config.ui.editor)
    if drawing.kind == "calls":
        _print_call_flow(drawing, link)
    else:
        _print_module_map(drawing, link)
    for note in drawing.notes:
        console.print(Text(note, style="dim"))
    console.print(
        "[dim]--mermaid prints it as a Mermaid diagram; --out diagram.md saves one.[/dim]"
    )


def _place(node: Node, link: Callable[[str, int], str], count: int = 1) -> Text:
    text = Text()
    text.append(node.name, style="bold")
    text.append("  ")
    text.append(f"{node.file}:{node.start}", style=f"cyan link {link(node.file, node.start)}")
    if count > 1:
        text.append(f"  ×{count}", style="dim")
    return text


def _print_call_flow(drawing: Diagram, link: Callable[[str, int], str]) -> None:
    focus = next(n for n in drawing.nodes if n.role == "focus")
    callers = [(drawing.node(e.source), e.count) for e in drawing.edges if e.target == focus.id]
    callers = [(n, c) for n, c in callers if n.role == "caller"]
    title = _place(focus, link)
    title.append(f"  ({focus.kind})", style="dim")
    console.print(title)
    if callers:
        console.print("[bold]Called by[/bold]")
        for node, count in callers:
            console.print(Text("  ").append_text(_place(node, link, count)))
    children: dict[str, list[tuple[str, int]]] = {}
    for e in drawing.edges:
        if drawing.node(e.target).role != "caller" and e.target != focus.id:
            children.setdefault(e.source, []).append((e.target, e.count))
    if not children.get(focus.id):
        console.print("[dim]It calls nothing else in the index.[/dim]")
        return
    tree = Tree("[bold]Calls[/bold]", guide_style="dim")
    shown: set[str] = set()

    def grow(branch: Tree, node_id: str) -> None:
        for child, count in children.get(node_id, []):
            label = _place(drawing.node(child), link, count)
            if child in shown:
                label.append("  (above)", style="dim")
                branch.add(label)
                continue
            shown.add(child)
            grow(branch.add(label), child)

    shown.add(focus.id)
    grow(tree, focus.id)
    console.print(tree)


def _print_module_map(drawing: Diagram, link: Callable[[str, int], str]) -> None:
    console.print(f"[bold]{escape(drawing.title)}[/bold]")
    uses: dict[str, list[tuple[str, int]]] = {}
    for e in drawing.edges:
        uses.setdefault(e.source, []).append((drawing.node(e.target).name, e.count))
    for node in drawing.nodes:
        line = Text()
        line.append(node.file, style=f"link {link(node.file, 1)}")
        console.print(line)
        targets = sorted(uses.get(node.id, []), key=lambda t: -t[1])
        if targets:
            names = ", ".join(name for name, _ in targets[:6])
            more = f" +{len(targets) - 6}" if len(targets) > 6 else ""
            console.print(Text(f"  uses {names}{more}", style="dim"))


# --- tour ----------------------------------------------------------------------------------------


@app.command(rich_help_panel=EXPLORE)
def tour(
    topic: str = typer.Argument(
        ..., help='The feature or flow to tour, e.g. "how a request is authenticated".'
    ),
    repo: str = _REPO_OPTION,
    steps: int = typer.Option(6, "--steps", min=2, max=12, help="How many stops, at most."),
    out: Path = typer.Option(
        None,
        "--out",
        "-o",
        help="Save the tour: .tour (VS Code CodeTour; put it in .tours/) or .md (Markdown).",
        show_default=False,
    ),
    no_llm: bool = typer.Option(
        False, "--no-llm", help="Only the reading path, without notes (no LLM tokens)."
    ),
    fresh: bool = typer.Option(
        False, "--fresh", help="Write the notes again even if this tour was written before."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print the tour as JSON."),
) -> None:
    """Walk through the code behind a feature, stop by stop, in the order to read it.

    Each stop is a function or class; the notes cite the lines they describe and were checked
    against them (unsupported sentences are left out). Costs one LLM call.
    """
    if out is not None and out.suffix.lower() not in {".tour", ".md", ".markdown", ".json"}:
        err.print("[red]Save tours as .tour (CodeTour) or .md (Markdown).[/red]")
        raise typer.Exit(2)
    if out is not None and not json_out:
        (out,) = _common.prepare_outputs(out)
    from glowfin.explore.tours import tour_events

    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    result: dict[str, Any] = {"tour": None, "notices": [], "usage": None, "error": None}

    async def run() -> None:
        with err.status("Searching the code ...") as spinner:
            async for event in tour_events(
                state, record, topic, steps=steps, use_llm=not no_llm, fresh=fresh
            ):
                kind, data = event["event"], json.loads(event["data"])
                if kind == "status":
                    spinner.update(f"{data['message']} ...")
                elif kind == "notice":
                    result["notices"].append(data["message"])
                elif kind in ("tour", "usage", "error"):
                    result[kind] = data

    asyncio.run(run())
    data = result["tour"]
    if result["error"] or data is None:
        message = (result["error"] or {}).get("message", "The tour couldn't be made.")
        if json_out:
            emit_json({"error": result["error"], "notices": result["notices"]})
        err.print(f"[red]{escape(message)}[/red]")
        raise typer.Exit(1)
    if json_out:
        data["overview"] = display_citations(data["overview"])
        for step in data["steps"]:
            step["note"] = display_citations(step["note"])
        emit_json({**data, "notices": result["notices"], "usage": result["usage"]})
        return
    for notice in result["notices"]:
        err.print(Text(notice, style="yellow"))
    if out is not None:
        suffix = out.suffix.lower()
        if suffix in {".tour", ".json"}:
            out.write_text(json.dumps(data["codetour"], indent=2) + "\n", encoding="utf-8")
            hint = "" if out.parent.name == ".tours" else " (VS Code's CodeTour looks in .tours/)"
            err.print(f"Wrote {escape(str(out))}{hint}")
        else:
            out.write_text(data["markdown"], encoding="utf-8")
            err.print(f"Wrote {escape(str(out))}")
        if result["usage"]:
            print_usage(result["usage"], err)
        return
    _print_tour(data, _location_link(record, state.config.ui.editor))
    if result["usage"]:
        print_usage(result["usage"], console)


def _print_tour(data: dict[str, Any], link: Callable[[str, int], str]) -> None:
    stops = data["steps"]
    console.print(
        f"[bold]Tour: {escape(data['topic'])}[/bold] [dim]({len(stops)} stops, in reading "
        "order)[/dim]"
    )
    if data["overview"]:
        console.print()
        console.print(styled_answer(data["overview"], link))
    for i, step in enumerate(stops, 1):
        console.print()
        heading = Text(f"{i}. ", style="bold")
        heading.append(step["symbol"], style="bold")
        heading.append(f" ({step['kind']})", style="dim")
        console.print(heading)
        where = f"{step['file']}:{step['start']}-{step['end']}"
        location = Text("   ").append(where, style=f"cyan link {link(step['file'], step['start'])}")
        console.print(location)
        if step["note"]:
            console.print(Padding(styled_answer(step["note"], link), (0, 0, 0, 3)))
        elif step["summary"]:
            console.print(Padding(Text(step["summary"], style="italic dim"), (0, 0, 0, 3)))
    console.print()
    if data["written"]:
        written = sum(len(s["checks"]) for s in stops)
        verified = sum(1 for s in stops for c in s["checks"] if c["label"] == "verified")
        if written:
            summary = f"{verified} of {written} note sentences verified"
            if data["dropped"]:
                summary += f"; {data['dropped']} more left out because the code didn't support them"
            console.print(f"[dim]{summary}.[/dim]")
        else:
            console.print("[dim]No note could be verified against the code.[/dim]")
    console.print(
        "[dim]--out tour.tour saves it for VS Code's CodeTour, --out tour.md as Markdown.[/dim]"
    )


# --- issue ---------------------------------------------------------------------------------------


def _read_stdin() -> str:
    """Read piped text, whatever its encoding."""
    data = sys.stdin.buffer.read()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", errors="replace")
    else:
        text = data.decode("utf-8-sig", errors="replace")
    return text


@app.command(rich_help_panel=EXPLORE)
def issue(
    issue: str = typer.Argument(
        ...,
        help="A GitHub issue or pull request link, the issue's text, or - to read the text "
        "from stdin.",
        show_default=False,
    ),
    repo: str = _REPO_OPTION,
    steps: int = typer.Option(6, "--steps", min=1, max=12, help="How many places, at most."),
    out: Path = typer.Option(
        None, "--out", "-o", help="Save it as Markdown (.md).", show_default=False
    ),
    json_out: bool = typer.Option(False, "--json", help="Print it as JSON."),
) -> None:
    """Where an issue lives in the code: the places to read, in order, and the tests to run.

    Uses the issue's stack traces, the names and files it mentions and its text, with no LLM.
    A link is fetched with the GitHub CLI when it is installed, else with GITHUB_TOKEN.
    """
    from glowfin.explore.issues import (
        IssueFetchError,
        fetch_issue,
        is_issue_url,
        issue_from_text,
        issue_markdown,
        issue_payload,
        locate,
    )

    if out is not None and out.suffix.lower() not in {".md", ".markdown"}:
        err.print("[red]Save it as .md (Markdown).[/red]")
        raise typer.Exit(2)
    if out is not None and not json_out:
        (out,) = _common.prepare_outputs(out)
    text = _read_stdin() if issue == "-" else issue
    if not text.strip():
        err.print("[red]The issue is empty.[/red]")
        raise typer.Exit(2)
    if is_issue_url(text):
        try:
            with err.status("Reading the issue ..."):
                found = fetch_issue(text.strip())
        except IssueFetchError as exc:
            err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1) from None
    elif text.strip().startswith(("http://", "https://")) and "\n" not in text.strip():
        err.print(
            "[red]Only GitHub issue and pull request links can be read; paste the issue's text "
            "instead.[/red]"
        )
        raise typer.Exit(2)
    else:
        found = issue_from_text(text)
    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    with err.status("Finding the code ..."):
        result = asyncio.run(locate(state, record, found, steps=steps))
    data = issue_payload(state, record, result)
    if json_out:
        emit_json(data)
        return
    if out is not None:
        out.write_text(issue_markdown(data), encoding="utf-8")
        err.print(f"Wrote {escape(str(out))}")
        return
    _print_issue(data, _location_link(record, state.config.ui.editor))


def _print_issue(data: dict[str, Any], link: Callable[[str, int], str]) -> None:
    head = data["issue"]
    title = f"#{head['number']}: {head['title']}" if head["number"] else head["title"]
    console.print(Text("Issue ", style="bold").append(title, style="bold"))
    if not data["places"]:
        console.print(
            f"\nNothing in {escape(data['repo'])} matches this issue. Try its key terms with "
            "[bold]glowfin ask[/bold], or check that this is the right repository."
        )
        return
    start = data["start"]
    console.print(
        Text("Start with ")
        .append(start["symbol"], style="bold")
        .append(" ")
        .append(
            f"{start['file']}:{start['start']}",
            style=f"cyan link {link(start['file'], start['start'])}",
        )
    )
    console.print("\n[bold]Reading path[/bold] [dim](callers before what they call)[/dim]")
    for i, place in enumerate(data["places"], 1):
        line = Text(f" {i}. ").append(place["symbol"], style="bold")
        line.append(f" ({place['kind']}) ", style="dim")
        where = f"{place['file']}:{place['start']}-{place['end']}"
        line.append(where, style=f"cyan link {link(place['file'], place['start'])}")
        console.print(line)
        console.print(Padding(Text("; ".join(place["why"]), style="dim"), (0, 0, 0, 4)))
    if data["tests"] or data["test_files"]:
        console.print("\n[bold]Tests[/bold]")
        for test in data["tests"]:
            line = Text(" - ").append(test["name"], style="bold").append(" ")
            where = f"{test['file']}:{test['line']}"
            line.append(where, style=f"cyan link {link(test['file'], test['line'])}")
            line.append(f"  calls {', '.join(test['covers'])}", style="dim")
            console.print(line)
        for file in data["test_files"]:
            line = Text(" - ").append(file, style=f"cyan link {link(file, 1)}")
            console.print(line.append("  tests the same file", style="dim"))
    if data["missing"]:
        names = ", ".join(data["missing"])
        console.print(f"\n[dim]Named in the issue but not in this checkout: {escape(names)}[/dim]")
    console.print("\n[dim]--out issue.md saves it as Markdown, --json as JSON.[/dim]")
