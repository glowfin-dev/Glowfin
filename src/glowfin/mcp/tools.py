"""The tools Glowfin offers over MCP, on the engine the CLI and the web app use.

Free and local (no LLM, no tokens): ``list_repositories``, ``search_code``, ``find_symbol``,
``read_code``, ``locate_issue`` and ``drift_report`` (its default checks). Through the LLM
configured in Glowfin, with Glowfin's own key and budget: ``ask`` (an answer whose every
sentence cites the lines it comes from and is checked against them) and ``check_statement``.
``index_repository`` indexes a folder or clone URL, or updates an index after edits.

Each tool answers in Markdown for the model to read, and with the same facts as structured
data. A repository is named by name, id, folder or URL; without one, it is the repository the
client's workspace is in (its roots, or the folder it started the server in). Results say
when a file changed after it was indexed, since line numbers then refer to the indexed text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from glowfin.mcp.protocol import Progress, Tool, ToolError, ToolResult
from glowfin.storage.lookup import AmbiguousRepoError, is_url, match_repo
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from glowfin.api.engine import AppState
    from glowfin.generation.prompt import ContextExcerpt
    from glowfin.storage.metadata import RepoRecord
    from glowfin.storage.symbols import DefRow, SymbolTable

logger = get_logger("mcp")

INSTRUCTIONS = """\
Glowfin answers questions about code repositories on this machine from the code itself, with \
every answer sentence citing the lines it comes from, and finds documentation that no longer \
matches the code.

- search_code and find_symbol locate code by meaning, words or name; read_code reads lines. \
They are local and cost no tokens.
- ask gives an answer whose every sentence cites file:line ranges and is checked against them. \
Use it for "how does X work / where is Y handled" in a large or unfamiliar codebase. It uses \
the LLM configured in Glowfin (its own key and budget), not yours.
- locate_issue maps a GitHub issue link or bug report to the code: where to start, the \
definitions to read in order, and the tests that call them.
- check_statement verifies one claim (from docs, an issue, a pull request, or your own \
conclusion) against the code: supported, contradicted, or not settled.
- drift_report lists documentation that names code that no longer exists or says what the \
code no longer does.
- index_repository indexes a folder or clone URL, and updates an index after edits: search \
and answers use the last index.

`repo` is optional everywhere: by default, the repository the workspace is in. \
list_repositories shows what is indexed."""

_REPO = {
    "type": "string",
    "description": "The repository: its name, id, folder or URL. Default: the repository "
    "the workspace is in.",
    "maxLength": 500,
}
_SEARCH_TOKENS = 6000  # code returned by one search, at most
_SEARCH_LINES = 60  # lines of one result, at most
_SYMBOL_LINES = 80  # lines of a definition shown, at most
_READ_LINES = 400  # lines one read returns, at most
_MAX_FILE_BYTES = 2_000_000
_DRIFT_PROBLEMS = ("contradicted", "stale")
_CONFIDENCE = {"low": 0, "medium": 1, "high": 2}


def _ambiguous(exc: AmbiguousRepoError) -> ToolError:
    """The error for a name several repositories match, with the ids to choose from."""
    names = ", ".join(f"{r.name} ({r.id[:8]})" for r in exc.matches)
    return ToolError(f"{exc} Name one by its id: {names}.")


class Engine:
    """Glowfin's search and answer machinery, loaded the first time a tool needs it, and the
    folders "this repository" is looked for in."""

    def __init__(self, default_repo: str | None = None, cwd: Path | None = None) -> None:
        self.default_repo = default_repo
        self.cwd = (cwd or Path.cwd()).resolve()
        self.roots: Callable[[], list[Path] | None] = lambda: None
        self._state: AppState | None = None
        self._lock = threading.Lock()

    def _load(self) -> AppState:
        with self._lock:
            if self._state is None:
                from glowfin.api.engine import build_state
                from glowfin.config import get_config
                from glowfin.models import (
                    ModelNotAvailableError,
                    configured_models,
                    download,
                    is_cached,
                    preload,
                )

                config = get_config()
                for spec in configured_models(config):
                    if not is_cached(spec):
                        logger.warning("Downloading the local model %s (once)", spec.name)
                        try:
                            download(spec)
                        except ModelNotAvailableError as exc:
                            raise ToolError(str(exc)) from None
                rerankers = [config.retrieval.reranker, config.retrieval.precise_reranker]
                preload(config.index.embedding_model, [name for name in rerankers if name])
                self._state = build_state(config)
            return self._state

    async def state(self) -> AppState:
        return await asyncio.to_thread(self._load)

    def folders(self) -> list[Path]:
        """Where "this repository" is looked for: the client's roots, else the start folder."""
        return self.roots() or [self.cwd]

    def find(self, state: AppState, target: str | None) -> RepoRecord:
        repos = state.metadata.list_repos()
        target = target or self.default_repo
        try:
            if target:
                found = match_repo(repos, target, self.cwd)
            else:
                found = next(
                    (r for f in self.folders() if (r := match_repo(repos, None, f)) is not None),
                    None,
                )
        except AmbiguousRepoError as exc:
            raise _ambiguous(exc) from None
        if found is not None:
            return found
        indexed = ", ".join(sorted(r.name for r in repos)) or "none yet"
        if target:
            raise ToolError(
                f"No indexed repository matches {target!r}. Indexed: {indexed}. Call "
                "index_repository with its folder or URL to index it."
            )
        where = " or ".join(str(f) for f in self.folders())
        raise ToolError(
            f"The workspace ({where}) isn't in an indexed repository. Call index_repository to "
            f"index it, or pass `repo`. Indexed: {indexed}."
        )

    async def repo(self, target: str | None) -> tuple[AppState, RepoRecord]:
        """The engine and the ready-to-use repository ``target`` names."""
        from glowfin.api.engine import index_problem

        state = await self.state()
        record = self.find(state, target)
        if record.status in ("pending", "indexing"):
            raise ToolError(f"{record.name} is still being indexed. Try again in a moment.")
        if record.status == "error":
            raise ToolError(
                f"Indexing {record.name} failed ({record.error or 'unknown error'}). Call "
                "index_repository to index it again."
            )
        problem = index_problem(state, record)
        if problem:
            raise ToolError(f"{problem} Call index_repository with full=true.")
        return state, record


def changed_since_indexed(state: AppState, record: RepoRecord, files: set[str]) -> set[str]:
    """Which of ``files`` differ on disk from the text that was indexed."""
    indexed = {f.path: f.content_hash for f in state.metadata.list_files(record.id)}
    changed = set()
    root = Path(record.source)
    for file in files:
        try:
            text = (root / file).read_bytes().decode("utf-8", errors="replace")
        except OSError:
            changed.add(file)
            continue
        if indexed.get(file) != hashlib.sha256(text.encode("utf-8")).hexdigest():
            changed.add(file)
    return changed


def _permalinks(record: RepoRecord) -> Callable[[str, int, int], str | None]:
    from glowfin.utils.links import forge_for, permalink

    forge = forge_for(str(Path(record.source).resolve())) if record.head_sha else None

    def link(file: str, start: int, end: int) -> str | None:
        if forge is None or record.head_sha is None:
            return None
        return permalink(forge, record.head_sha, file, start, end)

    return link


def _numbered(lines: list[str] | tuple[str, ...], start: int) -> str:
    return _with_numbers(list(enumerate(lines, start)))


def _with_numbers(lines: list[tuple[int, str]]) -> str:
    """``lines`` (number, text) as the tools show code."""
    width = len(str(lines[-1][0] + 1)) if lines else 1
    return "\n".join(f"{n:>{width}}  {line}" for n, line in lines)


def _indexed_lines(state: AppState, repo_id: str, file: str) -> dict[int, str]:
    """The text of ``file`` as it was indexed, by line number. Lines the index doesn't hold
    (blank lines between sections, very small pieces) are missing."""
    from glowfin.storage.chunks import ChunkStore

    chunks = ChunkStore(repo_id, state.data_dir).file_chunks(file, limit=100_000)
    return {n: line for c in chunks for n, line in enumerate(c.body.split("\n"), c.start_line)}


def _fence(language: str, body: str) -> str:
    ticks = "````" if "```" in body else "```"
    return f"{ticks}{language}\n{body}\n{ticks}"


def _changed_note(changed: set[str]) -> str:
    if not changed:
        return ""
    files = ", ".join(sorted(changed)[:5]) + (" ..." if len(changed) > 5 else "")
    return (
        f"\n\nChanged since it was indexed: {files}. Line numbers above refer to the indexed "
        "text; call index_repository to update the index."
    )


def _location(file: str, start: int | None, end: int | None) -> str:
    if not start:
        return file
    return f"{file}:{start}" + (f"-{end}" if end and end != start else "")


class Tools:
    """The tool handlers, sharing one :class:`Engine`."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # --- repositories ---------------------------------------------------------------------------

    async def list_repositories(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        state = await self.engine.state()
        repos = sorted(state.metadata.list_repos(), key=lambda r: r.name.lower())
        current: RepoRecord | None
        try:
            current = self.engine.find(state, None)
        except ToolError:
            current = None
        rows = [
            {
                "name": r.name,
                "id": r.id,
                "path": r.source,
                "status": r.status,
                "files": r.num_files,
                "sections": r.num_chunks,
                "languages": r.languages,
                "commit": r.head_sha,
                "updated": r.updated_at,
                "is_workspace": current is not None and r.id == current.id,
            }
            for r in repos
        ]
        if not rows:
            return ToolResult(
                "No repositories are indexed yet. Call index_repository with a folder or clone "
                "URL.",
                {"repositories": []},
            )
        lines = [f"{len(rows)} indexed repositories:"]
        for row in rows:
            here = " (the workspace)" if row["is_workspace"] else ""
            commit = f", commit {str(row['commit'])[:10]}" if row["commit"] else ""
            lines.append(
                f"- {row['name']}{here}: {row['path']}, {row['status']}, {row['files']:,} files, "
                f"{row['sections']:,} sections{commit}"
            )
        return ToolResult("\n".join(lines), {"repositories": rows})

    async def index_repository(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        from glowfin.storage.pipeline import IndexBusyError, IndexProgress, IndexStoppedError

        state = await self.engine.state()
        source, repo_id, name = await asyncio.to_thread(self._source, state, args.get("path"))
        loop = asyncio.get_running_loop()
        stop = threading.Event()
        stages = {
            "scan": "Finding files",
            "parse": "Reading the code",
            "store": "Storing sections",
            "ready": "Searchable by words and names",
            "embed": "Adding search by meaning",
            "done": "Done",
        }

        def report(event: IndexProgress) -> None:
            message = stages.get(event.stage, event.stage)
            if event.total:
                message += f" ({event.current:,}/{event.total:,})"
            asyncio.run_coroutine_threadsafe(progress(event.current, None, message), loop)

        def index() -> Any:
            return state.pipeline.index(
                source, repo_id, name, report, full=bool(args.get("full")), stop=stop
            )

        try:
            result = await asyncio.to_thread(index)
        except asyncio.CancelledError:
            stop.set()  # the indexing thread stops at its next progress report
            raise
        except IndexBusyError as exc:
            raise ToolError(str(exc)) from None
        except IndexStoppedError:
            raise ToolError("Indexing was stopped.") from None
        if result.full_rebuild:
            what = f"built from scratch, {result.embedded_chunks:,} sections embedded"
        elif result.changed_files or result.removed_files:
            what = (
                f"{result.changed_files} changed and {result.removed_files} removed files updated"
            )
        elif result.embedded_chunks:
            what = f"finished embedding the last {result.embedded_chunks:,} sections"
        else:
            what = "already up to date"
        data = {
            "name": result.name,
            "id": result.repo_id,
            "path": source,
            "files": result.num_files,
            "sections": result.num_chunks,
            "languages": result.languages,
            "changed_files": result.changed_files,
            "removed_files": result.removed_files,
        }
        return ToolResult(
            f"Indexed {result.name} ({source}): {result.num_files:,} files, "
            f"{result.num_chunks:,} sections ({what}). Languages: "
            f"{', '.join(result.languages) or 'none'}.",
            data,
        )

    def _source(self, state: AppState, target: str | None) -> tuple[str, str | None, str | None]:
        """The folder to index for ``target`` (a folder, clone URL or indexed repository; by
        default the ``--repo`` the server was started with, else the workspace), the id of its
        existing index, and a name for a new one."""
        from glowfin.storage.sources import (
            CloneError,
            clone_dir,
            clone_repository,
            git_root,
            is_clone,
            repo_name_from_url,
            update_clone,
        )

        repos = state.metadata.list_repos()
        default = self.engine.default_repo
        if not target and default:
            try:
                existing = match_repo(repos, default, self.engine.cwd)
            except AmbiguousRepoError as exc:
                raise _ambiguous(exc) from None
            # Anything else is read like a `path`: an indexed URL's clone is pulled, and a folder
            # or URL that isn't indexed yet is indexed.
            if existing is None or is_url(default):
                target = default
            elif not Path(existing.source).is_dir():
                raise ToolError(f"{existing.name}'s folder {existing.source} no longer exists.")
            else:
                return existing.source, existing.id, None
        if not target:
            folder = self.engine.folders()[0]
            existing = match_repo(repos, None, folder)
            if existing is not None:
                return existing.source, existing.id, None
            return str(git_root(folder) or folder), None, None
        path = Path(target).expanduser()
        if path.is_dir():
            return str(path.resolve()), None, None
        if is_url(target):
            from glowfin.api.security import is_safe_clone_url

            if not is_safe_clone_url(target):
                raise ToolError("Only https://, ssh:// and git@host:path URLs can be cloned.")
            try:
                existing = match_repo(repos, target, self.engine.cwd)
            except AmbiguousRepoError as exc:
                raise _ambiguous(exc) from None
            if existing is not None:
                if is_clone(existing.source, state.data_dir):
                    problem = update_clone(Path(existing.source))
                    if problem:
                        logger.warning("Couldn't pull %s: %s", target, problem)
                return existing.source, existing.id, None
            repo_id = str(uuid.uuid4())
            folder = clone_dir(state.data_dir, repo_id)
            try:
                clone_repository(target, folder)
            except CloneError as exc:
                raise ToolError(str(exc)) from None
            return str(folder), repo_id, repo_name_from_url(target)
        try:
            existing = match_repo(repos, target, self.engine.cwd)
        except AmbiguousRepoError as exc:
            raise _ambiguous(exc) from None
        if existing is None:
            raise ToolError(f"{target} is neither a folder, a clone URL nor an indexed repository.")
        if not Path(existing.source).is_dir():
            raise ToolError(f"{existing.name}'s folder {existing.source} no longer exists.")
        return existing.source, existing.id, None

    # --- code -----------------------------------------------------------------------------------

    async def search_code(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        from glowfin.api.engine import retrieve_context
        from glowfin.generation.prompt import select_context

        state, record = await self.engine.repo(args.get("repo"))
        query = str(args["query"]).strip()
        limit = int(args.get("limit") or 8)
        await progress(1, 2, "Searching the code")
        context = await retrieve_context(state, record.id, query, results=limit)
        excerpts = select_context(
            context.chunks[:limit], max_tokens=_SEARCH_TOKENS, max_lines=_SEARCH_LINES
        )
        if not excerpts:
            return ToolResult(
                f"No code in {record.name} matches {query!r}.",
                {"repo": record.name, "query": query, "results": []},
            )
        changed = await asyncio.to_thread(
            changed_since_indexed, state, record, {e.file_path for e in excerpts}
        )
        link = _permalinks(record)
        results = [_excerpt_data(e, e.file_path in changed, link) for e in excerpts]
        blocks = [
            f"### {_location(e.file_path, e.start_line, e.end_line)}"
            + (f" ({e.symbol})" if e.symbol else "")
            + "\n"
            + _fence(e.language, _numbered(e.lines, e.start_line))
            for e in excerpts
        ]
        text = (
            f"{len(excerpts)} results in {record.name} for {query!r}, best first:\n\n"
            + "\n\n".join(blocks)
            + _changed_note(changed)
        )
        return ToolResult(text, {"repo": record.name, "query": query, "results": results})

    async def find_symbol(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        state, record = await self.engine.repo(args.get("repo"))
        name = str(args["name"]).strip().removesuffix("()")
        limit = int(args.get("limit") or 3)
        symbols: SymbolTable | None = await asyncio.to_thread(state.symbol_table, record.id)
        if symbols is None:
            raise ToolError(
                f"{record.name} has no symbol table yet. Call index_repository with full=true."
            )
        defs = _ranked_definitions(symbols, name)
        if not defs:
            similar = _similar_names(symbols, name)
            hint = f" Similar names: {', '.join(similar)}." if similar else ""
            return ToolResult(
                f"No definition named {name!r} in {record.name}.{hint}",
                {"repo": record.name, "name": name, "definitions": [], "similar": similar},
            )
        root = Path(record.source)
        changed = await asyncio.to_thread(
            changed_since_indexed, state, record, {d.file for d in defs[:limit]}
        )
        # A changed file's lines have moved: its code comes from the index, like its numbers.
        indexed = {
            file: await asyncio.to_thread(_indexed_lines, state, record.id, file)
            for file in changed
        }
        link = _permalinks(record)
        entries = []
        blocks = []
        for d in defs[:limit]:
            callers = _call_sites(symbols, d)
            callees = _calls_in(symbols, d)
            last = min(d.end, d.start + _SYMBOL_LINES - 1)
            if d.file in changed:
                stored = indexed[d.file]
                numbered = [(n, stored[n]) for n in range(d.start, last + 1) if n in stored]
            else:
                numbered = list(enumerate(_read_lines(root / d.file, d.start, last), d.start))
            lines = [line for _, line in numbered]
            entries.append(
                {
                    "name": d.qualified_name,
                    "kind": d.kind,
                    "file": d.file,
                    "start": d.start,
                    "end": d.end,
                    "signature": d.signature,
                    "callers": callers,
                    "callees": callees,
                    "code": "\n".join(lines),
                    "changed_since_index": d.file in changed,
                    "permalink": link(d.file, d.start, d.end),
                }
            )
            total = d.end - d.start + 1
            shown = ""
            if numbered and total > len(lines):
                unbroken = numbered[-1][0] == d.start + len(lines) - 1
                shown = f" ({'first ' if unbroken else ''}{len(lines)} of {total} lines)"
            block = [f"### {d.kind} {d.qualified_name}: {_location(d.file, d.start, d.end)}{shown}"]
            if numbered:
                block.append(_fence(_language(d.file), _with_numbers(numbered)))
            elif d.file in changed:
                block.append("The index has no text for these lines, so no code is shown.")
            if callers:
                block.append(
                    "Called at: "
                    + "; ".join(
                        f"{c['file']}:{c['line']}" + (f" in {c['in']}" if c["in"] else "")
                        for c in callers
                    )
                )
            if callees:
                block.append(
                    "Calls: "
                    + "; ".join(
                        f"{c['name']} (defined at {c['file']}:{c['line']})" for c in callees
                    )
                )
            blocks.append("\n".join(block))
        more = len(defs) - limit
        tail = (
            f"\n\n{more} more definition{'s' if more > 1 else ''} with this name; raise `limit` "
            "to see them."
            if (more > 0)
            else ""
        )
        return ToolResult(
            "\n\n".join(blocks) + tail + _changed_note(changed),
            {"repo": record.name, "name": name, "definitions": entries},
        )

    async def read_code(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        state, record = await self.engine.repo(args.get("repo"))
        root = Path(record.source).resolve()
        rel, file = _inside(root, str(args["path"]), state.config.index.ignore_file)
        try:
            if file.stat().st_size > _MAX_FILE_BYTES:
                raise ToolError(f"{rel} is too large to read here ({file.stat().st_size:,} bytes).")
            data = file.read_bytes()
        except OSError as exc:
            raise ToolError(f"Can't read {rel}: {exc.strerror or exc}") from None
        if b"\0" in data[:8000]:
            raise ToolError(f"{rel} is a binary file.")
        lines = split_lines(data.decode("utf-8", errors="replace"))
        start = max(1, int(args.get("start") or 1))
        end = int(args.get("end") or start + 199)
        if start > len(lines):
            raise ToolError(f"{rel} has {len(lines)} lines; `start` is past the end.")
        if end < start:
            raise ToolError(f"`end` ({end}) is before `start` ({start}).")
        end = min(end, start + _READ_LINES - 1, len(lines))
        shown = lines[start - 1 : end]
        more = (
            f"\n\n{len(lines) - end} more lines; read on with start={end + 1}."
            if (end < len(lines))
            else ""
        )
        text = (
            f"{rel}, lines {start}-{end} of {len(lines)}:\n"
            + _fence(_language(rel), _numbered(shown, start))
            + more
        )
        return ToolResult(
            text,
            {
                "repo": record.name,
                "file": rel,
                "start": start,
                "end": end,
                "total_lines": len(lines),
                "code": "\n".join(shown),
                "permalink": _permalinks(record)(rel, start, end),
            },
        )

    # --- answers (LLM) --------------------------------------------------------------------------

    async def ask(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        from glowfin.api.engine import Focus, answer_events
        from glowfin.generation.citation_paths import display_citations

        state, record = await self.engine.repo(args.get("repo"))
        question = str(args["question"]).strip()
        focus = None
        if args.get("path"):
            root = Path(record.source).resolve()
            rel, _file = _inside(root, str(args["path"]), state.config.index.ignore_file)
            focus = Focus(rel, int(args.get("line") or 1))
        text: list[str] = []
        citations: list[dict[str, Any]] = []
        notices: list[str] = []
        grounding: dict[str, Any] | None = None
        usage: dict[str, Any] | None = None
        error: dict[str, Any] | None = None
        step = 0
        events = answer_events(state, record, question, focus=focus, deep=bool(args.get("deep")))
        async for event in events:
            kind, data = event["event"], json.loads(event["data"])
            if kind == "status":
                step += 1
                await progress(step, None, str(data.get("message", "")))
            elif kind == "token":
                text.append(data["text"])
            elif kind == "citation":
                citations.append(data)
            elif kind == "grounding":
                grounding = data
            elif kind == "notice":
                notices.append(str(data.get("message", "")))
            elif kind == "usage":
                usage = data
            elif kind == "error":
                error = data
        answer = display_citations("".join(text).strip())
        if error is not None and not answer:
            if error.get("type") == "not_found":
                return ToolResult(
                    f"Not found in {record.name}: {error.get('message', '')}",
                    {"repo": record.name, "question": question, "found": False},
                )
            raise ToolError(str(error.get("message") or "The question couldn't be answered."))
        link = _permalinks(record)
        cited = [
            {
                "file": c["file"],
                "start": c["start"],
                "end": c["end"],
                "symbol": c.get("symbol"),
                "permalink": link(c["file"], int(c["start"]), int(c["end"])),
            }
            for c in citations
        ]
        sections = [answer, _verification(grounding)]
        if cited:
            sections.append(
                "Cited code:\n"
                + "\n".join(
                    f"- {_location(c['file'], c['start'], c['end'])}"
                    + (f" ({c['symbol']})" if c.get("symbol") else "")
                    for c in cited
                )
            )
        sections.append("\n".join(f"Note: {n}" for n in notices if n))
        return ToolResult(
            "\n\n".join(s for s in sections if s),
            {
                "repo": record.name,
                "question": question,
                "found": True,
                "answer": answer,
                "citations": cited,
                "grounding": grounding,
                "notices": notices,
                "usage": usage,
            },
        )

    async def check_statement(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        from glowfin.api.engine import LLMUnavailableError, check_statement

        state, record = await self.engine.repo(args.get("repo"))
        statement = str(args["statement"]).strip()
        await progress(1, 2, "Checking against the code")
        try:
            finding = await check_statement(state, record, statement)
        except LLMUnavailableError as exc:
            raise ToolError(str(exc)) from None
        verdict = {
            "supported": "Supported by the code.",
            "contradicted": "Contradicted by the code.",
            "stale": "Names something that doesn't exist in the code.",
            "not_found": "The code doesn't settle it.",
        }[finding.status]
        parts = [verdict]
        if finding.reason:
            parts.append(finding.reason)
        code = None
        if finding.code_file:
            code = {
                "file": finding.code_file,
                "start": finding.code_start,
                "end": finding.code_end,
                "symbol": finding.code_symbol,
                "excerpt": finding.code_excerpt,
                "permalink": _permalinks(record)(
                    finding.code_file,
                    finding.code_start or 1,
                    finding.code_end or finding.code_start or 1,
                ),
            }
            parts.append(
                f"Code: {_location(finding.code_file, finding.code_start, finding.code_end)}"
            )
            if finding.code_excerpt:
                parts.append(_fence(_language(finding.code_file), finding.code_excerpt))
        if finding.suggestion:
            parts.append(f"Suggestion: {finding.suggestion}")
        return ToolResult(
            "\n\n".join(parts),
            {
                "repo": record.name,
                "statement": statement,
                "verdict": finding.status,
                "reason": finding.reason,
                "confidence": finding.confidence,
                "code": code,
                "suggestion": finding.suggestion,
            },
        )

    async def locate_issue(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        from glowfin.explore.issues import (
            IssueFetchError,
            fetch_issue,
            is_issue_url,
            issue_from_text,
            issue_markdown,
            issue_payload,
            locate,
        )

        state, record = await self.engine.repo(args.get("repo"))
        text = str(args["issue"]).strip()
        # A link on its own that can't be read would be searched for as if it were the issue.
        lone_link = len(text.split()) == 1 and text.lower().startswith(("http://", "https://"))
        if lone_link and not is_issue_url(text):
            raise ToolError(
                "Only GitHub issue and pull request links can be read; paste the issue's text "
                "instead."
            )
        if is_issue_url(text):
            await progress(1, 3, "Reading the issue")
            try:
                issue = await asyncio.to_thread(fetch_issue, text)
            except IssueFetchError as exc:
                raise ToolError(str(exc)) from None
        else:
            issue = issue_from_text(text)
        await progress(2, 3, "Finding the code")
        result = await locate(state, record, issue, steps=int(args.get("limit") or 6))
        data = await asyncio.to_thread(issue_payload, state, record, result)
        return ToolResult(issue_markdown(data), data)

    # --- documentation drift --------------------------------------------------------------------

    async def drift_report(self, args: dict[str, Any], progress: Progress) -> ToolResult:
        from glowfin.api.engine import IndexOutdatedError, LLMUnavailableError, run_drift
        from glowfin.drift.docset import DriftConfigError

        state, record = await self.engine.repo(args.get("repo"))
        level = str(args.get("min_confidence") or "medium")
        limit = int(args.get("limit") or 20)
        use_llm = bool(args.get("llm"))
        report: dict[str, Any] | None = (
            None if args.get("run") or use_llm else state.metadata.latest_drift_report(record.id)
        )
        when = state.metadata.latest_drift_report_time(record.id) if report else None
        if report is None:
            loop = asyncio.get_running_loop()
            labels = {
                "references": "Checking names, paths, flags and commands",
                "values": "Checking documented values",
                "links": "Checking links",
                "claims": "Checking statements with the LLM",
            }

            def report_progress(stage: str, done: int, total: int) -> None:
                message = labels.get(stage, stage) + (f" ({done}/{total})" if total else "")
                asyncio.run_coroutine_threadsafe(progress(done, None, message), loop)

            try:
                reporter = await run_drift(state, record, use_llm=use_llm, progress=report_progress)
            except (DriftConfigError, IndexOutdatedError, LLMUnavailableError) as exc:
                raise ToolError(str(exc)) from None
            report = dict(reporter.to_json())
        findings = [
            f
            for f in report.get("findings", [])
            if f.get("status") in _DRIFT_PROBLEMS
            and not f.get("suppressed")
            and _CONFIDENCE.get(str(f.get("confidence")), 2) >= _CONFIDENCE.get(level, 1)
        ]
        findings.sort(
            key=lambda f: (
                -_CONFIDENCE.get(str(f.get("confidence")), 2),
                f["doc_file"],
                f["doc_line"],
            )
        )
        counts = report.get("counts", {})
        source = f"the report from {when}" if when else "a run just now"
        head = (
            f"Documentation drift in {record.name} ({source}): {len(findings)} problems at "
            f"{level} confidence or above. All findings: {counts.get('contradicted', 0)} "
            f"contradicted, {counts.get('stale', 0)} naming what no longer exists, "
            f"{counts.get('supported', 0)} supported."
        )
        lines = [head]
        for f in findings[:limit]:
            line = (
                f"- [{f.get('confidence')}] {f['doc_file']}:{f['doc_line']}: {f.get('reason', '')}"
            )
            if f.get("suggestion"):
                line += f" Suggested: {f['suggestion']}."
            if f.get("code_file"):
                line += (
                    f" Code: {_location(f['code_file'], f.get('code_start'), f.get('code_end'))}."
                )
            lines.append(line)
        if len(findings) > limit:
            lines.append(f"... and {len(findings) - limit} more; raise `limit` to see them.")
        if report.get("notice"):
            lines.append(f"Note: {report['notice']}")
        keep = (
            "fingerprint", "doc_file", "doc_line", "status", "confidence", "claim", "reason",
            "suggestion", "code_file", "code_start", "code_end", "kind",
        )  # fmt: skip
        return ToolResult(
            "\n".join(lines),
            {
                "repo": record.name,
                "report_time": when,
                "counts": counts,
                "findings": [{k: f.get(k) for k in keep} for f in findings[:limit]],
                "total": len(findings),
            },
        )


# --- helpers ------------------------------------------------------------------------------------


def _excerpt_data(
    excerpt: ContextExcerpt, changed: bool, link: Callable[[str, int, int], str | None]
) -> dict[str, Any]:
    return {
        "file": excerpt.file_path,
        "start": excerpt.start_line,
        "end": excerpt.end_line,
        "symbol": excerpt.symbol,
        "kind": excerpt.symbol_type,
        "language": excerpt.language,
        "code": "\n".join(excerpt.lines),
        "changed_since_index": changed,
        "permalink": link(excerpt.file_path, excerpt.start_line, excerpt.end_line),
    }


def _ranked_definitions(symbols: SymbolTable, name: str) -> list[DefRow]:
    """Definitions of ``name`` (``Class.method`` looks in the class): exact names first, code
    before tests, then the shortest paths."""
    from glowfin.retrieval.router import is_test_path

    dotted = name.replace("::", ".")
    wanted = dotted.rsplit(".", 1)[-1].lower()
    found = {(d.file, d.start): d for d in symbols.lookup(name)}
    return sorted(
        found.values(),
        key=lambda d: (
            d.qualified_name.lower() != dotted.lower(),
            d.name.lower() != wanted,
            is_test_path(d.file),
            len(d.file),
            d.file,
            d.start,
        ),
    )


def _similar_names(symbols: SymbolTable, name: str, limit: int = 8) -> list[str]:
    wanted = name.replace("::", ".").rsplit(".", 1)[-1].lower()
    if len(wanted) < 3:
        return []
    names = {
        d.qualified_name
        for defs in symbols.by_file.values()
        for d in defs
        if wanted in d.name.lower() or d.name.lower() in wanted and len(d.name) >= 4
    }
    return sorted(names, key=lambda n: (len(n), n))[:limit]


def _call_sites(symbols: SymbolTable, d: DefRow, limit: int = 8) -> list[dict[str, Any]]:
    """Where ``d`` is called (the call's own line), code before tests."""
    from glowfin.retrieval.router import is_test_path

    sites = sorted(
        symbols.call_sites(d), key=lambda s: (is_test_path(s[0].file), s[0].file, s[0].line)
    )
    return [
        {"file": ref.file, "line": ref.line, "in": caller.qualified_name if caller else None}
        for ref, caller in sites[:limit]
    ]


def _calls_in(symbols: SymbolTable, d: DefRow, limit: int = 8) -> list[dict[str, Any]]:
    """What ``d`` calls, in order: where each is defined and the line of the call."""
    return [
        {"name": t.qualified_name, "file": t.file, "line": t.start, "call_line": ref.line}
        for ref, t in symbols.calls_in(d)[:limit]
    ]


def _read_lines(file: Path, start: int, end: int) -> list[str]:
    try:
        lines = split_lines(file.read_bytes().decode("utf-8", errors="replace"))
    except OSError:
        return []
    return lines[start - 1 : end]


def _inside(root: Path, path: str, ignore_file: str) -> tuple[str, Path]:
    """``path`` (relative to ``root``, or absolute inside it) as a relative path and a file.
    Ignored files are refused: they often hold secrets, and what a tool returns goes to the
    agent's model."""
    from git import GitError

    from glowfin.ingestion.walker import is_hidden

    candidate = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        raise ToolError(f"{path} is outside the repository ({root}).") from None
    if ".git" in rel.parts or not candidate.is_file():
        raise ToolError(f"No file {path!r} in the repository.")
    try:
        hidden = is_hidden(root, rel.as_posix(), ignore_file)
    except GitError as exc:
        raise ToolError(f"Can't tell whether git ignores {path!r}: {exc}") from None
    if hidden:
        raise ToolError(f"{path!r} is ignored (.gitignore or {ignore_file}), so it isn't read.")
    return rel.as_posix(), candidate


def _language(path: str) -> str:
    from glowfin.ingestion.walker import detect_language

    return detect_language(Path(path)) or ""


def _verification(grounding: dict[str, Any] | None) -> str:
    if not grounding:
        return ""
    sentences = grounding.get("sentences") or []
    verified = sum(1 for s in sentences if s.get("label") == "verified")
    verdict = grounding.get("verdict", "")
    if sentences and verified == len(sentences):
        return f"Checked: every sentence is supported by the lines it cites (grounding {verdict})."
    if not sentences:
        return f"Grounding: {grounding.get('score', 0):.2f} ({verdict})."
    weak = [s["text"] for s in sentences if s.get("label") != "verified"]
    return (
        f"Checked: {verified} of {len(sentences)} sentences are supported by the lines they cite "
        f"(grounding {verdict}). Check these against the code before relying on them: "
        + " | ".join(weak)
    )


def build(engine: Engine) -> list[Tool]:
    """The tools, in the order clients list them."""
    t = Tools(engine)
    repo = {"repo": _REPO}
    return [
        Tool(
            "search_code",
            "Search code",
            "Find the code most related to a query (meaning, words or exact names), best "
            "first, as numbered lines with their file and symbol. Local, no tokens.",
            _schema(
                {
                    "query": {
                        "type": "string",
                        "description": "What to find: a behaviour, concept, name or error message.",
                        "maxLength": 2000,
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                    **repo,
                },
                ["query"],
            ),
            t.search_code,
        ),
        Tool(
            "find_symbol",
            "Find a definition",
            "Where a function, class, method or type is defined (`name` or `Class.method`), "
            "with its code, what calls it and what it calls. Local, no tokens.",
            _schema(
                {
                    "name": {"type": "string", "maxLength": 300},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
                    **repo,
                },
                ["name"],
            ),
            t.find_symbol,
        ),
        Tool(
            "read_code",
            "Read code",
            f"Read numbered lines of a file in an indexed repository (up to {_READ_LINES} at a "
            "time). Local, no tokens.",
            _schema(
                {
                    "path": {
                        "type": "string",
                        "description": "File path relative to the repository root.",
                        "maxLength": 1000,
                    },
                    "start": {"type": "integer", "minimum": 1, "default": 1},
                    "end": {"type": "integer", "minimum": 1},
                    **repo,
                },
                ["path"],
            ),
            t.read_code,
        ),
        Tool(
            "ask",
            "Ask about the code",
            "Answer a question from the repository's code. Every sentence cites file:line "
            "ranges and is checked against them; says so when the code doesn't answer it. "
            "Uses the LLM configured in Glowfin.",
            _schema(
                {
                    "question": {"type": "string", "maxLength": 4000},
                    "deep": {
                        "type": "boolean",
                        "description": "Search wider and read twice as much code.",
                        "default": False,
                    },
                    "path": {
                        "type": "string",
                        "description": "Focus on the definition at this file and `line`.",
                        "maxLength": 1000,
                    },
                    "line": {"type": "integer", "minimum": 1},
                    **repo,
                },
                ["question"],
            ),
            t.ask,
            open_world=True,
        ),
        Tool(
            "check_statement",
            "Fact-check a statement",
            "Check one statement about the code (from docs, an issue, a pull request or your "
            "own reasoning): supported, contradicted, names something that doesn't exist, or "
            "not settled, with the code that shows it. Uses the LLM configured in Glowfin when "
            "the free checks can't settle it.",
            _schema({"statement": {"type": "string", "maxLength": 2000}, **repo}, ["statement"]),
            t.check_statement,
            open_world=True,
        ),
        Tool(
            "locate_issue",
            "Locate an issue in the code",
            "Where a GitHub issue (its link) or bug report (its text) lives in the code: the "
            "definitions to read, in call order, each with why it was chosen (a stack trace "
            "frame, a name it mentions, its description), and the tests that call them. Local, "
            "no LLM; a link is read from GitHub.",
            _schema(
                {
                    "issue": {
                        "type": "string",
                        "description": "A GitHub issue or pull request link, or the issue's "
                        "title and text (title on the first line).",
                        "maxLength": 60000,
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6},
                    **repo,
                },
                ["issue"],
            ),
            t.locate_issue,
            open_world=True,
        ),
        Tool(
            "drift_report",
            "Documentation drift",
            "Documentation that no longer matches the code: names, files, flags, commands and "
            "settings it mentions that no longer exist, and values it states that the code "
            "doesn't use. Returns the latest report, or runs the checks (local, no tokens) "
            "when there is none or `run` is set; `llm` also checks statements with the LLM.",
            _schema(
                {
                    "run": {"type": "boolean", "default": False},
                    "llm": {"type": "boolean", "default": False},
                    "min_confidence": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "default": "medium",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                    **repo,
                },
                [],
            ),
            t.drift_report,
            open_world=True,
        ),
        Tool(
            "list_repositories",
            "List repositories",
            "The repositories Glowfin has indexed, and which one the workspace is in.",
            _schema({}, []),
            t.list_repositories,
        ),
        Tool(
            "index_repository",
            "Index a repository",
            "Index a folder or clone URL so it can be searched and asked about, or update an "
            "index after the code changed (only changed files are read again). Default: the "
            "`--repo` the server was started with, else the workspace. Takes seconds to update, "
            "minutes for a large repository the first time.",
            _schema(
                {
                    "path": {
                        "type": "string",
                        "description": "A folder, a clone URL or an indexed repository's name.",
                        "maxLength": 1000,
                    },
                    "full": {
                        "type": "boolean",
                        "description": "Rebuild from scratch.",
                        "default": False,
                    },
                },
                [],
            ),
            t.index_repository,
            read_only=False,
            open_world=True,
        ),
    ]


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema
