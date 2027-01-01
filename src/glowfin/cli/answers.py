"""Question commands: ``ask``, ``chat``, ``explain``, ``guide``, ``check`` and ``usage``.

Answers stream as they are verified: progress on a spinner, then the verified sentences as
wrapped prose with clickable citations, then how well the code supports them, the cited lines
and the tokens spent. Questions from ``ask``, ``chat`` and ``explain`` are saved as
conversations, like the web app's, so they can be continued in either.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.style import Style
from rich.table import Table
from rich.text import Text

from glowfin.cli import _common, warm
from glowfin.cli._app import QUESTIONS, app, console, err
from glowfin.cli._common import REPO_HELP, complete_repo, emit_json, print_table, print_usage
from glowfin.cli.repos import index_offer
from glowfin.generation.citation_paths import (
    CITATION_RE,
    citation_label,
    decode_path,
    display_citations,
)
from glowfin.utils.shell import shell_quote

if TYPE_CHECKING:
    from glowfin.api.engine import AppState, Focus
    from glowfin.storage.metadata import RepoRecord

_REPO_OPTION = typer.Option(
    None, "--repo", "-r", help=REPO_HELP, autocompletion=complete_repo, show_default=False
)
# How an answer names what the code it read doesn't show. Same as
# glowfin.generation.validator.GAP_PREFIX, which isn't imported here to keep start-up fast.
GAP_PREFIX = "Not shown:"
# A citation as the answer shows it ([path:12-14]) or inline code (`name`).
_MARKUP_RE = re.compile(CITATION_RE.pattern + r"|`(?P<code>[^`\n]+)`")


def styled_answer(chunk: str, link: Callable[[str, int], str]) -> Text:
    """Answer text for the terminal: citations as clickable links, `code` in bold, and the
    lead-in of a "Not shown:" note in yellow."""
    text = Text()
    pos = 0
    if chunk.startswith(GAP_PREFIX):
        text.append(GAP_PREFIX, style="bold yellow")
        pos = len(GAP_PREFIX)
    for match in _MARKUP_RE.finditer(chunk):
        text.append(chunk[pos : match.start()])
        if match.group("code"):
            text.append(display_citations(match.group("code")), style="bold")
        else:
            path = decode_path(match[1])
            url = link(path, int(match[2]))
            text.append(citation_label(match, path), style=Style(color="cyan", link=url))
        pos = match.end()
    text.append(chunk[pos:])
    return text


class AnswerPrinter:
    """Collects an answer's events and, unless ``quiet``, prints them as they arrive."""

    def __init__(
        self, record: RepoRecord, editor: str, out: Console = console, quiet: bool = False
    ):
        self.record = record
        self.editor = editor
        self.out = out
        self.quiet = quiet
        self.text: list[str] = []
        self.citations: list[dict[str, Any]] = []
        self.notices: list[str] = []
        self.grounding: dict[str, Any] | None = None
        self.usage: dict[str, Any] | None = None
        self.error: dict[str, Any] | None = None
        self.conversation_id: str | None = None
        self.seconds = 0.0
        self._col = 0
        self._width = max(40, min(out.width, 100))
        self._wrote = False
        # How to ask again with Deep search, in the command at hand.
        self.deep_hint = "--deep"

    @property
    def answer(self) -> str:
        return "".join(self.text).strip()

    def link(self, file: str, line: int) -> str:
        return _common.code_link(self.editor, self.record.source, file, line)

    async def consume(self, events: AsyncIterator[dict[str, str]]) -> bool:
        """Handle every event; ``True`` when the answer arrived without an error."""
        started = time.monotonic()
        spinner = None if self.quiet else self.out.status("Searching the code ...")
        if spinner is not None:
            spinner.start()
        try:
            async for event in events:
                kind, data = event["event"], json.loads(event["data"])
                if kind == "status" and spinner is not None:
                    spinner.update(f"{data['message']} ...")
                elif kind == "token":
                    if spinner is not None:
                        spinner.stop()
                        spinner = None
                    self.text.append(data["text"])
                    if not self.quiet:
                        # A "Not shown:" note is set apart from the claims, on its own line.
                        gap = data["text"].startswith(GAP_PREFIX) and self._wrote
                        self._write(("\n" if gap else "") + data["text"])
                elif kind == "citation":
                    self.citations.append(data)
                elif kind == "notice":
                    self.notices.append(data["message"])
                elif kind == "grounding":
                    self.grounding = data
                elif kind == "usage":
                    self.usage = data
                elif kind == "error":
                    self.error = data
                elif kind == "conversation":
                    self.conversation_id = data["id"]
        finally:
            if spinner is not None:
                spinner.stop()
            self.seconds = time.monotonic() - started
            if self._wrote:
                self.out.print()
        if not self.quiet:
            self._print_after()
        return self.error is None

    # --- the answer as wrapped prose -------------------------------------------------------

    def _write(self, chunk: str) -> None:
        """Print streamed text, wrapping at word boundaries without reflowing earlier lines."""
        styled = styled_answer(chunk, self.link)
        for match in re.finditer(r"\n|[^ \n]+", styled.plain):
            if match.group() == "\n":
                if self._wrote:
                    self.out.print()
                    self._col = 0
                continue
            word = styled[match.start() : match.end()]
            size = len(word.plain)
            if self._col and self._col + 1 + size > self._width:
                self.out.print()
                self._col = 0
            elif self._col:
                self.out.print(" ", end="")
                self._col += 1
            self.out.print(word, end="", soft_wrap=True)
            self._col += size
            self._wrote = True

    # --- after the answer --------------------------------------------------------------------

    def _print_after(self) -> None:
        out = self.out
        if self.error:
            style = "yellow" if self.error.get("type") == "not_found" else "red"
            out.print(Text(self.error["message"], style=style))
            if self.error.get("type") == "not_found":
                out.print(
                    f"[dim]Try the names the code uses, or search wider with {self.deep_hint}."
                    "[/dim]"
                )
        for notice in self.notices:
            out.print(Text(notice, style="yellow"))
        if self.grounding:
            out.print()
            self._print_grounding(self.grounding)
        if self.citations:
            out.print("\n[bold]Cited code[/bold]")
            for c in self.citations:
                end = f"-{c['end']}" if c["end"] != c["start"] else ""
                label = f"{c['file']}:{c['start']}{end}"
                symbol = f" ({c['symbol']})" if c.get("symbol") else ""
                url = self.link(c["file"], int(c["start"]))
                out.print(f"  • [link={url}]{escape(label)}[/link]{escape(symbol)}")
        if self.usage:
            print_usage(self.usage, out)

    def _print_grounding(self, data: dict[str, Any]) -> None:
        sentences = data.get("sentences") or []
        verified = sum(1 for s in sentences if s["label"] == "verified")
        unsupported = sum(1 for s in sentences if s["label"] == "unsupported")
        verdict = data.get("verdict", "")
        if sentences and verified == len(sentences):
            self.out.print(f"[green]✓ Every sentence verified[/green] · grounding {verdict}")
        elif sentences:
            tail = f"{unsupported} unsupported" if unsupported else f"grounding {verdict}"
            colour = "red" if unsupported else "yellow"
            self.out.print(
                f"[{colour}]{verified} of {len(sentences)} sentences verified[/{colour}] · {tail}"
            )
            for sentence in sentences:
                if sentence["label"] != "verified":
                    label = "not supported" if sentence["label"] == "unsupported" else "weak"
                    self.out.print(Text(f"  {label}: {sentence['text']}", style="dim"))
        else:
            self.out.print(f"Grounding: {data['score']:.2f} ({verdict})")
        if data.get("below_threshold") and not unsupported:
            self.out.print(
                "[yellow]Low grounding: check the cited code before relying on this answer.[/yellow]"
            )

    def to_json(self, question: str) -> dict[str, Any]:
        return {
            "repo": {"id": self.record.id, "name": self.record.name},
            "question": question,
            "answer": display_citations(self.answer),
            "citations": self.citations,
            "grounding": self.grounding,
            "usage": self.usage,
            "notices": self.notices,
            "error": self.error,
            "conversation_id": self.conversation_id,
            "seconds": round(self.seconds, 1),
        }


class _Engine:
    """Loads the search and answer machinery the first time a command needs it."""

    def __init__(self) -> None:
        self._state: AppState | None = None

    def get(self) -> AppState:
        if self._state is None:
            _common.ensure_models()
            _common.preload_models()
            from glowfin.api.engine import build_state

            self._state = build_state()
        return self._state


def _check_ready(record: RepoRecord) -> None:
    if record.status in ("pending", "indexing"):
        err.print(f"[yellow]{escape(record.name)} is still being indexed. Try again soon.[/yellow]")
        raise typer.Exit(1)
    if record.status == "error":
        err.print(
            f"[red]Indexing {escape(record.name)} failed: {escape(record.error or 'unknown')}."
            f"[/red] Index it again with: glowfin index {escape(shell_quote(record.name))}"
        )
        raise typer.Exit(1)
    from glowfin.cli.repos import meaning_coverage

    coverage = meaning_coverage(record)
    if coverage:
        err.print(
            f"[dim]Embedding isn't finished: {coverage}, so code described in other words may be "
            f"missed. Finish with: glowfin index {escape(shell_quote(record.name))}[/dim]"
        )


async def local_events(
    state: AppState,
    record: RepoRecord,
    question: str,
    *,
    conversation_id: str | None = None,
    focus: Focus | None = None,
    deep: bool = False,
) -> AsyncIterator[dict[str, str]]:
    """Answer in this process, saving the question and answer to a conversation."""
    from glowfin.api.ask import conversation_history, recorded_events, start_conversation

    if conversation_id is None:
        conversation_id = start_conversation(state, record, question).id
        history: list[tuple[str, str]] = []
    else:
        history = conversation_history(state, conversation_id)
    state.metadata.add_message(conversation_id, "user", question)
    async for event in recorded_events(
        state, record, conversation_id, question, history, focus, deep=deep
    ):
        yield event


def _finish(printer: AnswerPrinter, ok: bool, question: str, json_out: bool) -> None:
    if json_out:
        emit_json(printer.to_json(question))
    if not ok:
        raise typer.Exit(1)


@app.command(rich_help_panel=QUESTIONS)
def ask(
    question: str = typer.Argument(..., help="The question about the repository."),
    repo: str = _REPO_OPTION,
    deep: bool = typer.Option(
        False, "--deep", help="Search wider and read twice as much code (about twice the tokens)."
    ),
    json_out: bool = typer.Option(
        False, "--json", help="Print the answer, citations and checks as JSON."
    ),
    local: bool = typer.Option(
        False, "--local", help="Answer in this process even when `glowfin serve` is running."
    ),
) -> None:
    """Ask a question; the answer cites the lines it comes from, each one checked."""
    from glowfin.config import get_config

    config = get_config()
    server = None if local else warm.find_server(config)
    if server is not None:
        record = _common.resolve_repo(repo)
        _check_ready(record)
        printer = AnswerPrinter(record, config.ui.editor, quiet=json_out)
        events = warm.server_events(server, config, record.id, {"query": question, "deep": deep})
        try:
            ok = asyncio.run(printer.consume(events))
        except warm.ServerError as exc:
            err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1) from None
        _finish(printer, ok, question, json_out)
        return

    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    printer = AnswerPrinter(record, state.config.ui.editor, quiet=json_out)
    ok = asyncio.run(printer.consume(local_events(state, record, question, deep=deep)))
    _finish(printer, ok, question, json_out)


# --- chat ------------------------------------------------------------------------------------

_CHAT_HELP = """\
  /new    start a new conversation
  /deep   turn Deep search on or off (searches wider, reads twice as much code)
  /help   show these commands
  /exit   leave (Ctrl-D works too)"""


def _history_file(state: AppState) -> Callable[[], None]:
    """Line editing and a question history across sessions, where the terminal allows it."""
    if sys.platform == "win32":  # no readline; the Windows console keeps its own history
        return lambda: None
    try:
        import readline
    except ImportError:  # Python built without it
        return lambda: None
    path = Path(state.data_dir).expanduser() / "chat_history"
    try:
        readline.read_history_file(path)
    except OSError:
        pass
    readline.set_history_length(1000)

    def save() -> None:
        try:
            readline.write_history_file(path)
        except OSError:
            pass

    return save


@app.command(rich_help_panel=QUESTIONS)
def chat(
    repo: str = typer.Argument(
        None, help=REPO_HELP, autocompletion=complete_repo, show_default=False
    ),
    resume: bool = typer.Option(
        False, "--continue", "-c", help="Continue the latest conversation about the repository."
    ),
    deep: bool = typer.Option(False, "--deep", help="Start with Deep search on."),
) -> None:
    """Have a conversation about a repository: follow-up questions know what came before.

    Conversations are saved and also appear in the web app (glowfin serve).
    """
    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    conversation_id: str | None = None
    if resume:
        previous = state.metadata.list_conversations(record.id)
        if previous:
            conversation_id = previous[0].id
            turns = sum(
                1 for m in state.metadata.list_messages(conversation_id) if m.role == "user"
            )
            console.print(
                f"Continuing “{escape(previous[0].title)}” ({turns} question"
                f"{'s' if turns != 1 else ''} so far)."
            )
        else:
            console.print("No earlier conversation about this repository: starting a new one.")
    commit = f" at {record.head_sha[:7]}" if record.head_sha else ""
    console.print(
        f"[bold]{escape(record.name)}[/bold] [dim]({record.num_files:,} files{commit}). Every "
        "answer cites the lines it comes from. /help for commands, Ctrl-D to leave.[/dim]"
    )
    save_history = _history_file(state) if _common.interactive() else (lambda: None)
    asked = False
    try:
        while True:
            try:
                question = console.input("\n[bold cyan]›[/bold cyan] ").strip()
            except (EOFError, KeyboardInterrupt):
                console.print()
                break
            if not sys.stdin.isatty():
                console.print(Text(question))  # piped input isn't echoed by the terminal
            if not question:
                continue
            command = question.lower()
            if command in ("/exit", "/quit", "/q"):
                break
            if command == "/help":
                console.print(_CHAT_HELP)
                continue
            if command == "/new":
                conversation_id = None
                console.print("[dim]New conversation.[/dim]")
                continue
            if command == "/deep":
                deep = not deep
                console.print(f"[dim]Deep search {'on' if deep else 'off'}.[/dim]")
                continue
            if command.startswith("/"):
                console.print(f"Unknown command {escape(question)}. /help lists them.")
                continue
            console.print()
            printer = AnswerPrinter(record, state.config.ui.editor)
            printer.deep_hint = "/deep"
            events = local_events(
                state, record, question, conversation_id=conversation_id, deep=deep
            )
            try:
                asyncio.run(printer.consume(events))
            except KeyboardInterrupt:
                console.print("\n[yellow]Stopped.[/yellow]")
            conversation_id = printer.conversation_id or conversation_id
            asked = True
    finally:
        save_history()
    if asked:
        console.print(
            "[dim]Saved. Continue with: glowfin chat -c, or in the web app (glowfin serve).[/dim]"
        )


@app.command(rich_help_panel=QUESTIONS)
def explain(
    location: str = typer.Argument(..., help="FILE:LINE, relative to the repository root."),
    repo: str = _REPO_OPTION,
) -> None:
    """Explain the function, method or class at FILE:LINE, with its callers and callees."""
    path, _, line = location.rpartition(":")
    if not path or not line.isdigit():
        err.print("[red]Give the location as FILE:LINE, for example src/app/main.py:42.[/red]")
        raise typer.Exit(2)
    from glowfin.api.engine import Focus, focus_chunks

    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    path = _common.repo_path(record, path)
    focus = Focus(path, int(line))
    name, _ = focus_chunks(state, record.id, focus)
    if name is None:
        err.print(
            f"[red]Nothing is defined at {escape(location)} in the index (index the repository "
            "again if the file changed).[/red]"
        )
        raise typer.Exit(1)
    question = f"Explain what `{name}` in {path} does, how it works and where it is used."
    printer = AnswerPrinter(record, state.config.ui.editor)
    if not asyncio.run(printer.consume(local_events(state, record, question, focus=focus))):
        raise typer.Exit(1)


# The tour `glowfin guide` writes: a heading and the question each section answers.
GUIDE_SECTIONS = (
    ("What it does", "What does this project do, and how is the code organised?"),
    ("Where it starts", "What is the main entry point, and what happens when it runs?"),
    ("Running it", "How do I install, run and test this project?"),
    ("Configuration", "How is configuration read, and what are the most important settings?"),
    ("Key parts", "What are the key modules, and how do they work together?"),
)


@app.command(rich_help_panel=QUESTIONS)
def guide(
    repo: str = _REPO_OPTION,
    out: Path = typer.Option(
        None, "--out", "-o", help="Write the guide to this Markdown file (default: print it)."
    ),
) -> None:
    """Write a verified tour of a repository: what it does, where it starts, how to run it.

    Each section is a grounded answer; every sentence cites the code that supports it, and
    sentences that can't be verified are left out. Costs one LLM call per section.
    """
    from datetime import UTC, datetime

    from glowfin.api.engine import answer_events

    if out is not None:
        (out,) = _common.prepare_outputs(out)
    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)

    async def section(question: str) -> str:
        text: list[str] = []
        notices: list[str] = []
        async for event in answer_events(state, record, question):
            data = json.loads(event["data"])
            if event["event"] == "token":
                text.append(data["text"])
            elif event["event"] == "notice":
                notices.append("> " + data["message"])
            elif event["event"] == "error":
                if data["type"] == "token_limit":
                    text.append("> " + data["message"])
                elif data["type"] not in {"not_found", "validation_failed"}:
                    err.print(Text(data["message"], style="red"))
                    raise typer.Exit(1)
        answer = display_citations("".join(text).strip()) or "_Not found in this codebase._"
        return "\n\n".join([answer, *notices])

    version = f" at commit {record.head_sha[:10]}" if record.head_sha else ""
    parts = [
        f"# {record.name}: a guide",
        "",
        f"_Written by Glowfin from the code{version} on {datetime.now(UTC).date()}. Every "
        "sentence cites the lines it is based on, and was checked against them._",
    ]
    with err.status("Writing the guide ...") as spinner:
        for heading, question in GUIDE_SECTIONS:
            spinner.update(f"{heading} ...")
            body = asyncio.run(section(question))
            parts += ["", f"## {heading}", "", body]
    markdown = "\n".join(parts) + "\n"
    if out is None:
        sys.stdout.write(markdown)
    else:
        out.write_text(markdown, encoding="utf-8")
        err.print(f"Wrote {escape(str(out))}")


@app.command(rich_help_panel=QUESTIONS)
def check(
    statement: str = typer.Argument(..., help="A statement about the code to verify."),
    repo: str = _REPO_OPTION,
    json_out: bool = typer.Option(False, "--json", help="Print the verdict as JSON."),
) -> None:
    """Fact-check a statement (from docs, a chat answer, a pull request) against the code.

    Exits with 1 when the code contradicts the statement or it names something that doesn't
    exist, so scripts can act on it.
    """
    from glowfin.api.engine import LLMUnavailableError, check_statement

    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    with err.status("Checking against the code ..."):
        try:
            finding = asyncio.run(check_statement(state, record, statement))
        except LLMUnavailableError as exc:
            err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1) from None
    if json_out:
        emit_json(finding.to_dict())
    else:
        verdict = {
            "supported": "[green]Supported by the code[/green]",
            "contradicted": "[red]Contradicted by the code[/red]",
            "stale": "[red]Names something that doesn't exist in the code[/red]",
            "not_found": "[yellow]The code doesn't settle it[/yellow]",
        }[finding.status]
        console.print(verdict)
        if finding.reason:
            console.print(Text(finding.reason))
        if finding.code_file:
            end = f"-{finding.code_end}" if finding.code_end != finding.code_start else ""
            label = f"{finding.code_file}:{finding.code_start}{end}"
            url = _common.code_link(
                state.config.ui.editor, record.source, finding.code_file, finding.code_start or 1
            )
            console.print(f"  [link={url}]{escape(label)}[/link]")
            if finding.code_excerpt:
                console.print(Text(finding.code_excerpt, style="dim"))
    if finding.status in {"contradicted", "stale"}:
        raise typer.Exit(1)


# --- usage -------------------------------------------------------------------------------------

# Free-tier daily token limits for the default models (Groq documents them per model).
_FREE_TIER_DAILY = {
    ("groq", "openai/gpt-oss-120b"): 200_000,
    ("groq", "openai/gpt-oss-20b"): 200_000,
}


@app.command(rich_help_panel=QUESTIONS)
def usage(
    json_out: bool = typer.Option(False, "--json", help="Print today's use as JSON."),
) -> None:
    """Show today's LLM token use per model (and the daily budget, if one is set)."""
    from glowfin.config import get_config

    config = get_config()
    rows = _common.metadata_store().usage_by_model()
    budget = config.generation.daily_token_budget
    counted = [r["prompt_tokens"] + r["completion_tokens"] - r["cached_tokens"] for r in rows]
    if json_out:
        emit_json(
            {
                "models": [{**r, "counted_tokens": c} for r, c in zip(rows, counted, strict=True)],
                "counted_tokens": sum(counted),
                "budget": budget or None,
            }
        )
        return
    if not rows:
        console.print("No LLM tokens used today.")
        return
    table = Table(show_edge=False, header_style="bold")
    table.add_column("Model")
    for column in ("Calls", "In", "Cached", "Out", "Counted"):
        table.add_column(column, justify="right")
    shares: list[str] = []
    for row, total in zip(rows, counted, strict=True):
        table.add_row(
            row["model"],
            f"{row['calls']:,}",
            f"{row['prompt_tokens']:,}",
            f"{row['cached_tokens']:,}",
            f"{row['completion_tokens']:,}",
            f"{total:,}",
        )
        limit = _FREE_TIER_DAILY.get((row["backend"], row["model"]))
        if limit:
            shares.append(
                f"{row['model']}: {total / limit:.0%} of Groq's free {limit:,} tokens a day"
            )
    print_table(table)
    for line in shares:
        console.print(line)
    if budget:
        console.print(f"Daily budget: {sum(counted):,} of {budget:,} tokens used.")
    console.print(
        "[dim]Counted = in + out - cached: what providers like Groq count against limits.[/dim]"
    )


@app.command("eval", rich_help_panel=QUESTIONS)
def eval_ratings(
    repo: str = _REPO_OPTION,
    export: Path = typer.Option(
        None,
        "--export",
        help="Also write the good answers as a retrieval benchmark suite (.json).",
        show_default=False,
    ),
    json_out: bool = typer.Option(False, "--json", help="Print the results as JSON."),
) -> None:
    """Check that the code your good answers cited is still found (no LLM).

    Rate answers in the web app. Each answer rated good is searched for again, and its cited
    code should still be among the code an answer is written from. Run it after an upgrade, a
    re-index or a change of settings; answers rated bad are listed to look at again.
    """
    from glowfin.feedback import rated_answers, replay, suite, summary

    if export is not None:
        if export.suffix.lower() != ".json":
            err.print("[red]Export to a .json file.[/red]")
            raise typer.Exit(2)
        (export,) = _common.prepare_outputs(export)
    state = _Engine().get()
    record = _common.resolve_repo(repo, state.metadata, index=index_offer(state))
    _check_ready(record)
    answers = rated_answers(state.metadata, record.id)
    good = [a for a in answers if a.rating == "up" and not a.follow_up]
    bad = [a for a in answers if a.rating == "down"]
    skipped = sum(a.rating == "up" and a.follow_up for a in answers)
    with err.status(f"Searching again for {len(good)} questions ..."):
        replays = asyncio.run(replay(state, record, good))
    totals = summary(replays, bad, skipped)
    if export is not None:
        export.write_text(json.dumps(suite(record, replays), indent=1) + "\n", encoding="utf-8")
        err.print(f"Wrote {escape(str(export))} ({totals['replayed']} questions)")
    if json_out:
        emit_json(
            {
                "repo": record.name,
                "commit": record.head_sha,
                "summary": totals,
                "good": [
                    {
                        "question": r.answer.question,
                        "targets": [f"{f}:{s}-{e}" for f, s, e in r.targets],
                        "found": r.found,
                        "rank": r.rank,
                        "in_context": r.in_context,
                        "code_gone": not r.targets,
                        "top": r.top,
                    }
                    for r in replays
                ],
                "bad": [{"question": a.question, "note": a.note} for a in bad],
            }
        )
        return
    if not answers:
        console.print(
            f"No rated answers for {escape(record.name)} yet. Rate answers in the web app "
            "(glowfin serve); each one rated good becomes a check here."
        )
        return
    console.print(f"[bold]Your rated answers for {escape(record.name)}[/bold]")
    if totals["replayed"]:
        n = totals["replayed"]
        console.print(f"  cited code still shown to the LLM: {totals['in_context']} of {n}")
        console.print(f"  among the 3 best search results:   {totals['top3']} of {n}")
        console.print(f"  found by the search at all:        {totals['found']} of {n}")
    missed = [r for r in replays if r.targets and not r.in_context]
    if missed:
        console.print("\n[bold]No longer shown to the LLM[/bold]")
        for r in missed:
            console.print(f" - {escape(r.answer.question[:90])}")
            cited = ", ".join(f"{f}:{s}-{e}" for f, s, e in r.targets[:3])
            console.print(
                f"   [dim]cited {escape(cited)}; found now: {escape(', '.join(r.top))}[/dim]"
            )
    notes = []
    if totals["code_gone"]:
        notes.append(f"{totals['code_gone']} good answers cite code that is gone")
    if skipped:
        notes.append(f"{skipped} follow-up questions are not searched again on their own")
    if notes:
        console.print(f"\n[dim]{escape('; '.join(notes))}.[/dim]")
    if bad:
        console.print(f"\n[bold]Rated bad[/bold] [dim]({len(bad)}, to look at again)[/dim]")
        for a in bad:
            note = f" [dim]({escape(a.note)})[/dim]" if a.note else ""
            console.print(f" - {escape(a.question[:90])}{note}")
