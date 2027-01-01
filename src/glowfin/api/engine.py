"""Application engine: shared state and the ask/drift orchestration.

This module wires the retrieval and generation pieces into the two end-to-end flows the
product exposes (answering a question and detecting documentation drift) as async generators of
SSE-shaped events. Keeping the orchestration here (rather than inside route handlers) lets the
FastAPI endpoints and the typer CLI share exactly the same logic, and lets tests drive it with
injected fake models instead of downloading the real ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from glowfin.config import Config, RetrievalConfig, get_config
from glowfin.drift.docset import DriftConfigError
from glowfin.drift.findings import DriftFinding
from glowfin.drift.reporter import DriftReporter
from glowfin.drift.runner import DriftRun, check_statements, detect_drift
from glowfin.drift.statements import Statement, code_spans
from glowfin.generation.answering import SentenceStream
from glowfin.generation.llm import EndpointNotAllowedError, create_llm_client
from glowfin.generation.llm.base import OllamaStreamError
from glowfin.generation.llm.ollama import OllamaError
from glowfin.generation.prompt import (
    PROMPT_VERSION,
    ContextExcerpt,
    build_system_prompt,
    build_user_message,
    select_context,
    shown_correction,
)
from glowfin.generation.redact import redact_excerpts
from glowfin.generation.scorer import GroundingScorer
from glowfin.generation.validator import (
    CITATION_RE,
    CitationValidator,
    parse_citations,
    split_answer,
)
from glowfin.ingestion.embedder import CodeEmbedder
from glowfin.retrieval.expander import GraphExpander
from glowfin.retrieval.glossary import Glossary, Term, build_glossary, with_terms
from glowfin.retrieval.hybrid import HybridRetriever, rank_literal_hits
from glowfin.retrieval.repomap import RepoMap
from glowfin.retrieval.reranker import CrossEncoderReranker
from glowfin.retrieval.router import QueryPlan, is_test_path, plan_query
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.health import index_problem as stored_index_problem
from glowfin.storage.metadata import MetadataStore, RepoRecord
from glowfin.storage.paths import embedding_cache_dir, repomap_path, symbols_db_path
from glowfin.storage.pipeline import IndexingPipeline
from glowfin.storage.symbols import DefRow, SymbolStore, SymbolTable
from glowfin.utils.cache import DiskCache
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from glowfin.generation.llm.base import BaseLLMClient
    from glowfin.ingestion.chunker import IndexChunk

logger = get_logger("api.engine")

LLMFactory = Callable[[], "BaseLLMClient"]
# Splits an answer into output tokens (a word plus its trailing whitespace) for SSE streaming.
_TOKEN_RE = re.compile(r"\S+\s*")


def sse(event: str, data: dict[str, Any]) -> dict[str, str]:
    """Build an sse-starlette event payload."""
    return {"event": event, "data": json.dumps(data)}


@dataclass
class IndexFeed:
    """The events of one indexing run. Clients read the list from the start, at their own pace,
    and wait on ``changed`` for more."""

    events: list[dict[str, Any]] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def publish(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        self.changed.set()
        self.changed = asyncio.Event()


@dataclass
class AppState:
    """Process-wide shared state: config, stores, and (heavy) models loaded once."""

    config: Config
    metadata: MetadataStore
    pipeline: IndexingPipeline
    embedder: CodeEmbedder
    reranker: CrossEncoderReranker
    scorer: GroundingScorer
    llm_factory: LLMFactory
    precise_reranker: CrossEncoderReranker | None = None
    # repo id -> the events of its running indexing job.
    index_feeds: dict[str, IndexFeed] = field(default_factory=dict)
    # repo id -> latest progress event while it is being indexed (for the repo list).
    index_progress: dict[str, dict[str, Any]] = field(default_factory=dict)
    # repo id -> (running indexing task, its stop signal); a repo stays ready while embedding.
    index_jobs: dict[str, tuple[asyncio.Task[None], threading.Event]] = field(default_factory=dict)
    # repo id -> (symbols.db modification time, loaded table); reloaded after a re-index.
    _symbols: dict[str, tuple[float, SymbolTable]] = field(default_factory=dict)
    _glossaries: dict[str, tuple[tuple[int, float], Glossary]] = field(default_factory=dict)

    @property
    def data_dir(self) -> Any:
        return self.config.data_dir

    def symbol_table(self, repo_id: str) -> SymbolTable | None:
        """The repo's symbol table, loaded once per index build."""
        path = symbols_db_path(self.data_dir, repo_id)
        try:
            stamp = path.stat().st_mtime
        except OSError:
            return None
        cached = self._symbols.get(repo_id)
        if cached is None or cached[0] != stamp:
            cached = (stamp, SymbolStore(repo_id, self.data_dir).load())
            self._symbols[repo_id] = cached
        return cached[1]

    def glossary(self, repo_id: str) -> Glossary | None:
        """The repo's vocabulary (see :mod:`glowfin.retrieval.glossary`), built once per index
        build and per change to the repository's ``.glowfin.toml``."""
        table = self.symbol_table(repo_id)
        record = self.metadata.get_repo(repo_id)
        if table is None or record is None:
            return None
        source = Path(record.source)
        root = source if source.is_dir() else None
        config = root / ".glowfin.toml" if root is not None else None
        stamp = (id(table), config.stat().st_mtime if config and config.is_file() else 0.0)
        cached = self._glossaries.get(repo_id)
        if cached is None or cached[0] != stamp:
            store = ChunkStore(repo_id, self.data_dir)

            def search(texts: Sequence[str]) -> list[IndexChunk]:
                return store.search_literals(list(texts), 2000, where="category = 'code'")

            files = [f.path for f in self.metadata.list_files(repo_id)]
            cached = (stamp, build_glossary(root, table, files, search))
            self._glossaries[repo_id] = cached
        return cached[1]

    async def stop_indexing(self, repo_id: str | None = None, timeout: float = 60.0) -> None:
        """Ask running indexing jobs (one repo's, or all) to stop and wait for them to end.
        Embedding stops within seconds; what was stored stays usable."""
        jobs = [job for rid, job in self.index_jobs.items() if repo_id is None or rid == repo_id]
        for _task, stop in jobs:
            stop.set()
        tasks = {task for task, _stop in jobs if not task.done()}
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    def build_retriever(
        self,
        repo_id: str,
        llm_client: BaseLLMClient | None = None,
        config: Config | None = None,
    ) -> HybridRetriever:
        return HybridRetriever(
            store=ChunkStore(repo_id, self.data_dir),
            embedder=self.embedder,
            symbols=self.symbol_table(repo_id),
            llm_client=llm_client,
            config=config or self.config,
        )


def build_state(
    config: Config | None = None,
    *,
    embedder: CodeEmbedder | None = None,
    reranker: CrossEncoderReranker | None = None,
    scorer: GroundingScorer | None = None,
    llm_factory: LLMFactory | None = None,
    precise_reranker: CrossEncoderReranker | None = None,
) -> AppState:
    """Construct an :class:`AppState`, defaulting to real (lazily-loaded) models."""
    config = config or get_config()
    embedder = embedder or CodeEmbedder(
        model_name=config.index.embedding_model,
        cache=DiskCache(embedding_cache_dir(config.data_dir), namespace="embeddings"),
    )
    reranker = reranker or CrossEncoderReranker(config.retrieval.reranker)
    if precise_reranker is None and config.retrieval.precise_reranker:
        precise_reranker = CrossEncoderReranker(
            config.retrieval.precise_reranker, max_chars=PRECISE_RERANK_CHARS
        )
    scorer = scorer or GroundingScorer()
    state = AppState(
        config=config,
        metadata=MetadataStore(config.data_dir),
        pipeline=IndexingPipeline(data_dir=config.data_dir, config=config, embedder=embedder),
        embedder=embedder,
        reranker=reranker,
        scorer=scorer,
        llm_factory=llm_factory or (lambda: create_llm_client(state.config)),
        precise_reranker=precise_reranker,
    )
    return state


def _match_symbol(
    file: str, start: int, chunks: list[IndexChunk], symbols: SymbolTable | None = None
) -> str | None:
    """The definition a citation points into, for the citation event.

    The innermost definition containing the cited line wins (a method rather than its class, one
    function of a chunk that holds several); without a symbol table, the chunk's own name.
    """
    if symbols is not None:
        enclosing = [
            d for d in symbols.defs_in(file) if d.start <= start <= d.end and d.kind != "module"
        ]
        if enclosing:
            return min(enclosing, key=lambda d: d.end - d.start).qualified_name
    for chunk in chunks:
        if chunk.file_path == file and chunk.start_line <= start <= chunk.end_line:
            return chunk.qualified_name or None
    return None


def sentence_premises(answer: str, validator: CitationValidator) -> list[tuple[str, list[str]]]:
    """Pair each claim sentence with the exact lines it cites (its NLI premises)."""
    pairs: list[tuple[str, list[str]]] = []
    for sentence in split_answer(answer):
        if not sentence.is_claim:
            continue
        premises = [text for c in sentence.citations if (text := validator.read_span(c))]
        pairs.append((sentence.raw, premises))
    return pairs


class IndexOutdatedError(RuntimeError):
    """The repository's index must be rebuilt before it can answer (message is user-facing)."""


def index_problem(state: AppState, repo: RepoRecord) -> str | None:
    """Why ``repo``'s index can't serve questions as it is, or ``None`` when it is current."""
    return stored_index_problem(state.config, repo)


def budget_problem(state: AppState) -> str | None:
    """Why no more LLM calls can be made today (the daily token budget is spent), or ``None``."""
    budget = state.config.generation.daily_token_budget
    if budget and state.metadata.billed_tokens_today() >= budget:
        return (
            f"Today's LLM token budget ({budget:,} tokens) is used up. Raise "
            "`daily_token_budget` under [generation], or try again tomorrow."
        )
    return None


class LLMUnavailableError(RuntimeError):
    """Raised when the LLM backend can't be used. The message is already user-facing."""


# "retryDelay": "75504s" in a provider's 429 details.
_RETRY_DELAY_RE = re.compile(r"retry_?delay\W+(\d+)s", re.IGNORECASE)
_OLLAMA_MODEL_RE = re.compile(r"model ['\"]([\w./:-]+)['\"]")


def _unconfigured_message(raw: str) -> str:
    """What is missing for the configured LLM backend, and how to set it (CLI or web app)."""
    from glowfin.user_config import KEY_VARS

    if raw.startswith("base_url"):
        return (
            "The openai-compatible backend needs an endpoint: set base_url under [generation] "
            "(or GLOWFIN_LLM_BASE_URL), or the endpoint in the web app's Settings."
        )
    var = raw.split(" ", 1)[0]
    backend = {v: k for k, v in KEY_VARS.items()}.get(var)
    save = f"glowfin config set-key {backend}" if backend else "glowfin config set-key"
    return (
        f"No API key is set for the language model ({var}). Save one with `{save}` or in the "
        "web app's Settings."
    )


def friendly_llm_error(exc: Exception) -> tuple[str, str]:
    """Map an LLM/backend exception to a user-facing ``(message, type)``.

    Keeps provider failures (missing key, rate limits, outages) from surfacing as a raw 500
    with a stack trace. The verdict ``type`` lets the UI distinguish causes.
    """
    if isinstance(exc, OllamaStreamError):
        return f"Ollama: {exc}", "llm_error"
    if isinstance(exc, EndpointNotAllowedError):
        return str(exc), "llm_unconfigured"
    text = str(exc).lower()
    status_code = getattr(exc, "status_code", None)
    if isinstance(exc, ValueError) and "not set" in text:
        return _unconfigured_message(str(exc)), "llm_unconfigured"
    if status_code in (401, 403) or "invalid api key" in text or "invalid_api_key" in text:
        return (
            "The LLM provider rejected the API key. Check the key for the configured backend.",
            "llm_unconfigured",
        )
    if "model" in text and (status_code == 404 or "does not exist" in text or "not found" in text):
        if isinstance(exc, OllamaError):
            # A local model is usually just not downloaded yet, not retired.
            named = _OLLAMA_MODEL_RE.search(str(exc))
            model = named.group(1) if named else "<model>"
            return (
                f"Ollama doesn't have this model. Pull it with `ollama pull {model}`, or set "
                "`llm_model` under [generation] in .glowfin.toml to one it has.",
                "llm_model_unavailable",
            )
        # Providers retire models; retrying can't help, so say exactly what to change.
        return (
            "The configured model is not available from the LLM provider (it may have been "
            "retired). Set `llm_model` under [generation] in .glowfin.toml to a current model.",
            "llm_model_unavailable",
        )
    if status_code == 429 or "rate limit" in text or "rate_limit" in text:
        from glowfin.generation.llm.openai import is_daily_limit

        if is_daily_limit(exc) or "per day" in text or "perday" in text:
            # Waiting a minute won't help: say when it clears and what to do meanwhile.
            delay = _RETRY_DELAY_RE.search(text)
            hours = round(int(delay.group(1)) / 3600) if delay else 0
            when = f"in about {hours} hours" if hours > 1 else "within a day"
            return (
                f"The model's daily limit on this provider is used up; it resets {when}. "
                "Set another model (`llm_model` under [generation], or GLOWFIN_LLM_MODEL) to "
                "go on now.",
                "rate_limited",
            )
        return (
            "The language model is rate-limited right now. Please wait a minute and try again.",
            "rate_limited",
        )
    return ("The language model is currently unavailable. Please try again.", "llm_error")


@dataclass
class RetrievedContext:
    """What retrieval found for a question.

    ``candidates`` are the first-stage hits, ``chunks`` the reranked and expanded chunks in
    rank order, and ``excerpts`` the part of them that fits the prompt budget (what the LLM sees).
    """

    candidates: list[IndexChunk]
    chunks: list[IndexChunk]
    excerpts: list[ContextExcerpt]
    plan: QueryPlan | None = None
    terms: list[Term] = field(default_factory=list)  # project terms the query used


@dataclass(frozen=True)
class Focus:
    """A line of a file the question is about (``glowfin explain path:line``)."""

    file: str
    line: int


def focus_chunks(
    state: AppState, repo_id: str, focus: Focus
) -> tuple[str | None, list[IndexChunk]]:
    """The definition containing ``focus`` (its qualified name) and the chunks around it: its own
    chunk first, then the chunks of its callees and callers."""
    symbols = state.symbol_table(repo_id)
    if symbols is None:
        return None, []
    enclosing = [
        d for d in symbols.defs_in(focus.file) if d.start <= focus.line <= d.end and d.chunk_id
    ]
    if not enclosing:
        return None, []
    target = min(enclosing, key=lambda d: d.end - d.start)
    assert target.chunk_id is not None
    ids = [
        target.chunk_id,
        *symbols.callees(target.chunk_id, 4),
        *symbols.callers(target.chunk_id, 3),
    ]
    return target.qualified_name, ChunkStore(repo_id, state.data_dir).get_by_ids(ids)


async def retrieve_context(
    state: AppState,
    repo_id: str,
    query: str,
    llm: BaseLLMClient | None = None,
    focus: Focus | None = None,
    deep: bool = False,
    results: int = 0,
) -> RetrievedContext:
    """Find the code that answers ``query``: hybrid search, rerank, graph expansion, budget.

    ``ask`` and the retrieval benchmark both go through here, so the benchmark measures exactly
    what users get. ``llm`` enables query expansion (HyDE); without it no tokens are spent.
    With ``focus``, the definition at that line (and the code it calls and is called by) comes
    first, whatever the search ranks. ``deep`` searches wider and reads twice as much code
    (about twice the tokens). ``results`` keeps at least that many chunks after reranking, for a
    caller that lists more than ``top_k_rerank``.
    """
    retrieval = deepened(state.config.retrieval) if deep else state.config.retrieval
    config = state.config.model_copy(update={"retrieval": retrieval}) if deep else state.config
    usual = retrieval.top_k_rerank
    if results > usual:
        retrieval = retrieval.model_copy(update={"top_k_rerank": results})
    # The project's own terms ("KCP", "CQ") are searched as the names they stand for.
    glossary = await asyncio.to_thread(state.glossary, repo_id)
    terms = await asyncio.to_thread(glossary.find, query) if glossary is not None else []
    query = with_terms(query, terms)
    plan = plan_query(query)
    retriever = state.build_retriever(repo_id, llm_client=llm, config=config)
    candidates = await retriever.retrieve(query, top_k=retrieval.top_k_dense, plan=plan)
    pool = list(candidates)
    if candidates and retrieval.graph_expansion_hops > 0 and retriever.symbols is not None:
        expander = GraphExpander(retriever.symbols, retriever.store)
        pool += await asyncio.to_thread(expander.neighbours, candidates)
    if plan.kind == "overview":
        pool = _merge_unique(await asyncio.to_thread(_overview_chunks, state, repo_id), pool)
    chunks: list[IndexChunk] = []
    if pool:
        chunks = await asyncio.to_thread(_rerank, state, query, pool, plan, retrieval)
        chunks = _keep_exact_match(chunks, pool, plan, retrieval.top_k_rerank, within=usual)
    if focus is not None:
        _, pinned = await asyncio.to_thread(focus_chunks, state, repo_id, focus)
        chunks = _merge_unique(pinned, chunks)[: max(retrieval.top_k_rerank, len(pinned))]
    excerpts = select_context(chunks, max_tokens=retrieval.max_context_tokens) if chunks else []
    return RetrievedContext(
        candidates=candidates, chunks=chunks, excerpts=excerpts, plan=plan, terms=terms
    )


# Reranker scores are logits; a chunk's weight for the question (docs and tests count less for
# questions about behaviour) shifts its score by RERANK_PRIOR * ln(weight): -1.4 at weight 0.5.
RERANK_PRIOR = 2.0
# For questions about behaviour, at most this many docs/config chunks and this many test chunks
# make the final selection, however well they match: the rest of the context is code. A question
# about tests may fill the selection with tests but this many places, for the code they test.
SUPPORTING_CAP = 2


# The precise reranker reads this much of each chunk: its header, signature, doc comment and the
# start of the body carry the signal, and the cost grows with the length.
PRECISE_RERANK_CHARS = 1000
# A long definition is indexed in parts, and the fast reranker often misses the part that holds
# the logic (the loop below the set-up), which then never reaches the precise reranker. The parts
# next to a part it sends on go along (this many at most), without taking another chunk's place.
MAX_NEIGHBOUR_PARTS = 3


def deepened(retrieval: RetrievalConfig) -> RetrievalConfig:
    """Settings for a deep search: twice the candidates, neighbours, and code for the LLM."""
    return retrieval.model_copy(
        update={
            "top_k_dense": retrieval.top_k_dense * 2,
            "top_k_bm25": retrieval.top_k_bm25 * 2,
            "top_k_rerank": retrieval.top_k_rerank * 2,
            "precise_rerank_top": retrieval.precise_rerank_top * 2,
            "graph_expansion_hops": max(retrieval.graph_expansion_hops, 1),
            "max_context_tokens": retrieval.max_context_tokens * 2,
        }
    )


def _rerank(
    state: AppState,
    query: str,
    pool: list[IndexChunk],
    plan: QueryPlan,
    retrieval: RetrievalConfig | None = None,
) -> list[IndexChunk]:
    """Order ``pool`` for ``query`` and keep the best ``top_k_rerank``.

    The fast reranker scores everything; the precise one, when configured, re-scores the best
    few. Both scores get the question's prior for each kind of chunk.
    """
    retrieval = retrieval or state.config.retrieval
    ranked = _by_prior(state.reranker.rerank_with_scores(query, pool, len(pool)), plan)
    if state.precise_reranker is not None:
        head, tail = _with_neighbour_parts(
            ranked[: retrieval.precise_rerank_top], ranked[retrieval.precise_rerank_top :]
        )
        rescored = state.precise_reranker.rerank_with_scores(query, head, len(head))
        ranked = _by_prior(rescored, plan) + tail
    return _apply_prior([(c, 0.0) for c in ranked], plan, retrieval.top_k_rerank, prior=False)


def _with_neighbour_parts(
    head: list[IndexChunk], tail: list[IndexChunk]
) -> tuple[list[IndexChunk], list[IndexChunk]]:
    """Move the parts just before and after each split definition's part in ``head`` from
    ``tail`` into it (``MAX_NEIGHBOUR_PARTS`` at most, best first)."""
    wanted = {
        (chunk.file_path, chunk.qualified_name, chunk.part_total, chunk.part + step)
        for chunk in head
        if chunk.part_total > 1
        for step in (-1, 1)
    }
    moved = [
        chunk
        for chunk in tail
        if (chunk.file_path, chunk.qualified_name, chunk.part_total, chunk.part) in wanted
    ][:MAX_NEIGHBOUR_PARTS]
    return head + moved, [chunk for chunk in tail if chunk not in moved]


def _by_prior(scored: list[tuple[IndexChunk, float]], plan: QueryPlan) -> list[IndexChunk]:
    adjusted = [
        (chunk, score + RERANK_PRIOR * math.log(max(plan.weight(chunk), 1e-3)))
        for chunk, score in scored
    ]
    adjusted.sort(key=lambda pair: pair[1], reverse=True)
    return [chunk for chunk, _ in adjusted]


def _apply_prior(
    scored: list[tuple[IndexChunk, float]],
    plan: QueryPlan,
    top_k: int,
    *,
    prior: bool = True,
) -> list[IndexChunk]:
    """The ``top_k`` reranked chunks after the question's prior for each kind of chunk.

    With ``prior=False`` the chunks are already in order and only the cap applies.
    """
    ranked = _by_prior(scored, plan) if prior else [chunk for chunk, _ in scored]
    if plan.kind not in {"code", "lookup"} or SUPPORTING_CAP < 0:
        return ranked[:top_k]
    chosen: list[IndexChunk] = []
    held_back: list[IndexChunk] = []
    docs = tests = 0
    test_cap = top_k - SUPPORTING_CAP if plan.about_tests else SUPPORTING_CAP
    for chunk in ranked:
        if chunk.category != "code":
            docs += 1
            if docs > SUPPORTING_CAP:
                held_back.append(chunk)
                continue
        elif is_test_path(chunk.file_path):
            tests += 1
            if tests > test_cap:
                held_back.append(chunk)
                continue
        chosen.append(chunk)
    return (chosen + held_back)[:top_k]


def _keep_exact_match(
    chunks: list[IndexChunk],
    pool: list[IndexChunk],
    plan: QueryPlan,
    top_k: int,
    within: int | None = None,
) -> list[IndexChunk]:
    """Make sure the code holding the question's exact text (``/federate``, a quoted message) is
    read, second after the best match.

    The rerankers read the start of each chunk, so a route registered halfway down a long
    function scores low although it is the one line that answers the question. ``within`` is how
    many of the first ``chunks`` count as already showing the text (all of them when not given): a
    longer list must not leave the match near its end.
    """
    top = chunks[:within]
    if not plan.literals or any(text in chunk.body for chunk in top for text in plan.literals):
        return chunks
    hits = rank_literal_hits([c for c in pool if any(t in c.body for t in plan.literals)], plan)
    if not hits:
        return chunks
    rest = [c for c in chunks[1:] if c.chunk_id != hits[0].chunk_id]
    return [*chunks[:1], hits[0], *rest][: max(top_k, 2)]


def _merge_unique(first: list[IndexChunk], rest: list[IndexChunk]) -> list[IndexChunk]:
    seen = {c.chunk_id for c in first}
    return first + [c for c in rest if c.chunk_id not in seen]


# When the model can't answer, it names up to three things that would ("Look for: ..."). The
# definitions of those not shown yet join the excerpts (this many per name at most: a common name
# defined in many places is left to the search), and the model is told where the others are.
MAX_NAMED_DEFINITIONS = 2


def _shows(excerpt: ContextExcerpt, file: str, line: int) -> bool:
    return excerpt.file_path == file and excerpt.start_line <= line <= excerpt.end_line


def _is_path(name: str) -> bool:
    return "/" in name or bool(re.search(r"\.[a-z]{1,5}$", name))


def named_definitions(
    symbols: SymbolTable | None, names: Sequence[str], excerpts: Sequence[ContextExcerpt]
) -> list[DefRow]:
    """The definitions of ``names`` that no excerpt shows: in the files already shown when the
    name is defined there, else wherever it is defined unless that is many places. Code first."""
    if symbols is None:
        return []
    shown_files = {e.file_path for e in excerpts}
    found: list[DefRow] = []
    for name in names:
        if _is_path(name):
            continue
        defs = [d for d in symbols.lookup(name) if d.chunk_id]
        if not defs or any(_shows(e, d.file, d.start) for d in defs for e in excerpts):
            continue
        near = [d for d in defs if d.file in shown_files]
        picked = near or (defs if len(defs) <= MAX_NAMED_DEFINITIONS else [])
        found += sorted(picked, key=lambda d: is_test_path(d.file))[:MAX_NAMED_DEFINITIONS]
    return found


def where_named(
    symbols: SymbolTable | None, names: Sequence[str], excerpts: Sequence[ContextExcerpt]
) -> list[str]:
    """Where the excerpts show each of ``names``: its definition, else the first line that uses
    it (attributes, settings and other projects' names have no definition here)."""
    from glowfin.generation.citations import label

    notes: list[str] = []
    for name in names:
        if _is_path(name):
            shown = [label(i) for i, e in enumerate(excerpts) if e.file_path.endswith(name)]
            if shown:
                notes.append(f"`{name}` is {' and '.join(shown[:2])}")
            continue
        defs = symbols.lookup(name) if symbols is not None else []
        spots = [
            f"{label(i)} at line {d.start}"
            for d in defs
            for i, e in enumerate(excerpts)
            if _shows(e, d.file, d.start)
        ]
        if spots:
            notes.append(f"`{name}` is defined in {' and '.join(spots[:2])}")
            continue
        word = re.compile(rf"(?<![\w$]){re.escape(name.rsplit('.', 1)[-1])}(?![\w$])")
        use = next(
            (
                (i, e.start_line + k)
                for i, e in enumerate(excerpts)
                for k, line in enumerate(e.lines)
                if word.search(line)
            ),
            None,
        )
        if use is not None:
            notes.append(f"`{name}` appears in {label(use[0])} at line {use[1]}")
    return notes


def follow_up_chunks(
    named: list[IndexChunk],
    context: RetrievedContext,
    excerpts: Sequence[ContextExcerpt],
    pointed: Sequence[str],
    retry: RetrievedContext,
) -> list[IndexChunk]:
    """The chunks for a second try: the definitions the model asked for, the shown code its
    names point at, the new search's results, then the rest of the first context."""
    from glowfin.generation.citations import label

    held = [
        chunk
        for i, e in enumerate(excerpts)
        if any(f"{label(i)} " in note or note.endswith(label(i)) for note in pointed)
        for chunk in context.chunks
        if chunk.file_path == e.file_path and chunk.start_line == e.start_line
    ]
    merged = _merge_unique(named, held)
    merged = _merge_unique(merged, retry.chunks)
    return _merge_unique(merged, context.chunks)


_OVERVIEW_FILES = 6


def _overview_chunks(state: AppState, repo_id: str) -> list[IndexChunk]:
    """The README's opening and the opening chunks of the repo map's most central files."""
    repo_map = RepoMap.load(repomap_path(state.data_dir, repo_id))
    if repo_map is None:
        return []
    files = [
        f.path for f in repo_map.files if "/" not in f.path and f.path.lower().startswith("readme")
    ][:1]
    files += repo_map.top_files(_OVERVIEW_FILES)
    return ChunkStore(repo_id, state.data_dir).first_chunks(files)


# Per-sentence verification labels from the grounding score (NLI + identifier evidence).
# Calibrated on 91 sentences of real answers, each also paired with lines another answer cited:
# 75% of the real ones score >= 0.5 against 4% of the misattributed ones, and 92% of the
# misattributed ones score < 0.2 (the NLI model, trained on prose, often misses code support).
VERIFIED_AT = 0.5
WEAK_AT = 0.2
# Words that make a short question a follow-up to the previous one ("and where is it called?").
_FOLLOW_UP_RE = re.compile(
    r"^(and|but|also|so|then|why|what about|how about)\b|\b(it|its|it's|this|that|these|those|"
    r"they|them|their|there|here|same|above|previous|earlier)\b",
    re.IGNORECASE,
)


def search_query(query: str, history: list[tuple[str, str]] | None) -> str:
    """What to search for: a short follow-up borrows the previous question's words."""
    if history and len(query.split()) <= 14 and _FOLLOW_UP_RE.search(query):
        return f"{history[-1][0]} {query}"
    return query


def sentence_label(score: float) -> str:
    if score >= VERIFIED_AT:
        return "verified"
    if score >= WEAK_AT:
        return "weak"
    return "unsupported"


async def answer_events(
    state: AppState,
    repo: RepoRecord,
    query: str,
    *,
    history: list[tuple[str, str]] | None = None,
    focus: Focus | None = None,
    deep: bool = False,
    fresh: bool = False,
) -> AsyncIterator[dict[str, str]]:
    """Yield SSE events answering ``query`` against ``repo``.

    ``status`` events report progress from the first moment; each answer sentence is streamed as
    a ``token`` (with its ``citation`` events) as soon as it passes verification; ``grounding``
    scores the verified answer per sentence; ``usage`` reports the tokens it cost; ``done`` ends
    the stream. ``notice`` and ``error`` explain anything that went differently. ``history``
    holds earlier ``(question, answer)`` turns of the conversation, oldest first. ``deep``
    searches wider (see :func:`retrieve_context`); ``fresh`` asks the LLM again even when the
    same question with the same code was answered before (regenerate).
    """
    yield sse("status", {"stage": "searching", "message": "Searching the code"})
    problem = index_problem(state, repo)
    if problem:
        yield sse("error", {"message": problem, "type": "reindex_required"})
        return
    generation = state.config.generation
    spent = budget_problem(state)
    if spent:
        yield sse("error", {"message": spent, "type": "budget_exhausted"})
        return
    try:
        llm = state.llm_factory()
    except Exception as exc:
        message, etype = friendly_llm_error(exc)
        logger.warning("LLM unavailable for ask: %s", exc)
        yield sse("error", {"message": message, "type": etype})
        return

    searched = search_query(query, history)
    context = await retrieve_context(state, repo.id, searched, focus=focus, deep=deep)
    if not context.chunks:
        yield sse(
            "error",
            {"message": "No relevant code found in this repository.", "type": "not_found"},
        )
        return
    excerpts = prepare_excerpts(state, context.excerpts)
    yield _reading_status(excerpts)

    validator = CitationValidator(repo.source)
    system = build_system_prompt()
    turns = [(q, _plain(a)[:600]) for q, a in (history or [])[-2:]]
    cache = DiskCache(embedding_cache_dir(state.data_dir), namespace="answers")
    # The NLI checker is needed right after the answer; load it while the LLM is writing.
    nli_ready = asyncio.ensure_future(asyncio.to_thread(warm_up, state.scorer))

    stream: SentenceStream | None = None
    cached_answer: list[str] | None = None
    notices: list[str] = []
    followed_up = corrected = False
    attempts = generation.max_retries + 1
    attempt = 0
    notes = [term.note for term in context.terms]
    user = build_user_message(query, excerpts, turns, notes)
    messages: list[dict[str, str]] = [{"role": "user", "content": user}]
    emitted_citations: set[tuple[str, int, int]] = set()
    symbols = state.symbol_table(repo.id)
    cache_key = _answer_key(llm.model, system, user)

    while attempt < attempts:
        truncated = False
        attempt += 1
        stream = SentenceStream(excerpts, validator, [e.span for e in excerpts], question=searched)
        if attempt == 1 and not fresh and (cached_answer := cache.get(cache_key)) is not None:
            for sentence in cached_answer:
                stream.kept.append(sentence)
                for event in _sentence_events(sentence, context.chunks, symbols, emitted_citations):
                    yield event
            break
        yield sse("status", {"stage": "drafting", "message": "Writing the answer"})
        try:
            async for token in llm.stream(messages, system):
                for sentence in stream.feed(token):
                    for event in _sentence_events(
                        sentence, context.chunks, symbols, emitted_citations
                    ):
                        yield event
            truncated = llm.stop_reason in {"length", "max_tokens"}
            for sentence in stream.finish(truncated=truncated):
                for event in _sentence_events(sentence, context.chunks, symbols, emitted_citations):
                    yield event
        except Exception as exc:
            message, etype = friendly_llm_error(exc)
            logger.warning("LLM generation failed: %s", exc)
            record_usage(state, llm)
            if llm.notice:
                notices.append(llm.notice)
                llm.notice = None
            if notices:
                yield sse("notice", {"message": " ".join(notices)})
            yield sse("error", {"message": message, "type": etype})
            return
        if llm.notice:
            notices.append(llm.notice)
            llm.notice = None
        searchable = stream.is_not_found or (stream.only_gaps and not stream.cut)
        retryable = stream.dropped and not stream.kept and attempt < attempts
        if truncated and not searchable and not retryable:
            message = "The answer was cut off at the token limit."
            if generation.llm_backend != "ollama":
                message += " Raise max_answer_tokens or lower reasoning_effort."
            notices.append(message)
            if not stream.kept:
                record_usage(state, llm)
                yield sse("usage", llm.usage.as_dict())
                yield sse("error", {"message": " ".join(notices), "type": "token_limit"})
                return
        if stream.kept:
            break
        if searchable:
            names = stream.look_for or ([stream.missing] if stream.missing else [])
            if names and not followed_up:
                followed_up = True
                yield sse(
                    "status",
                    {"stage": "searching", "message": f"Looking for {', '.join(names)}"},
                )
                retry = await retrieve_context(
                    state, repo.id, f"{searched} {' '.join(names)}", deep=deep
                )
                # The model often names code it was already shown (the class, but not the method
                # that answers), or code a search for the whole question ranks too low. Its
                # definitions are added, and the model is told where its names are.
                asked = stream.look_for
                defs = named_definitions(symbols, asked, excerpts)
                named = await asyncio.to_thread(
                    ChunkStore(repo.id, state.data_dir).get_by_ids,
                    [d.chunk_id for d in defs if d.chunk_id],
                )
                pointed = where_named(symbols, asked, excerpts)
                merged = follow_up_chunks(named, context, excerpts, pointed, retry)
                budget = (
                    deepened(state.config.retrieval) if deep else state.config.retrieval
                ).max_context_tokens
                second = prepare_excerpts(state, select_context(merged, max_tokens=budget))
                hints = where_named(symbols, asked, second)
                if hints or {e.span for e in second} != {e.span for e in excerpts}:
                    context = RetrievedContext(
                        candidates=retry.candidates,
                        chunks=merged,
                        excerpts=second,
                        plan=retry.plan,
                        terms=context.terms,
                    )
                    excerpts = second
                    yield _reading_status(excerpts)
                    user = build_user_message(query, excerpts, turns, notes, look_again=hints)
                    messages = [{"role": "user", "content": user}]
                    cache_key = _answer_key(llm.model, system, user)
                    attempt -= 1  # a new search, not a retry of the same one
                    continue
            # Not found again, though everything it asks for is shown: what it can't find is the
            # question's premise (a cost, a reason), not the code. Told so once, in the
            # conversation, it answers from the code and says what it doesn't show. A question
            # about a feature the project lacks has the model ask for something no excerpt shows
            # (a GraphQL view): that stays not found.
            shown = (
                where_named(symbols, stream.look_for, excerpts)
                if followed_up and not corrected
                else []
            )
            if shown and len(shown) == len(stream.look_for):
                corrected = True
                messages = [
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": stream.text},
                    {"role": "user", "content": shown_correction(shown)},
                ]
                attempt -= 1
                continue
            record_usage(state, llm)
            yield sse("usage", llm.usage.as_dict())
            if notices:
                yield sse("notice", {"message": " ".join(notices)})
            yield sse("error", {"message": "Not found in this codebase.", "type": "not_found"})
            return
        logger.info("Answer attempt %d had no verifiable sentence", attempt)
        messages = [
            {"role": "user", "content": user},
            {"role": "assistant", "content": stream.text},
            {"role": "user", "content": stream.feedback()},
        ]

    assert stream is not None
    if notices:
        yield sse("notice", {"message": " ".join(notices)})
    if not stream.kept:
        record_usage(state, llm)
        reason = stream.dropped[0].reason if stream.dropped else "no verifiable sentence"
        yield sse("usage", llm.usage.as_dict())
        yield sse("error", {"message": reason, "type": "validation_failed"})
        return
    if stream.dropped:
        logger.info("Dropped %d unverifiable sentence(s) from the answer", len(stream.dropped))

    yield sse("status", {"stage": "verifying", "message": "Checking the answer against the code"})
    answer = stream.answer
    await nli_ready
    grounding = await asyncio.to_thread(
        state.scorer.score_claims, sentence_premises(answer, validator)
    )
    threshold = generation.grounding_threshold
    yield sse(
        "grounding",
        {
            "score": round(grounding.score, 4),
            "verdict": grounding.verdict,
            "below_threshold": grounding.score < threshold,
            "sentences": [
                {"text": text, "score": round(score, 4), "label": sentence_label(score)}
                for text, score in grounding.sentence_scores
            ],
        },
    )
    if cached_answer is None:
        if not truncated:
            cache.set(cache_key, stream.kept)
        record_usage(state, llm)
    yield sse("usage", {**llm.usage.as_dict(), "cached_answer": cached_answer is not None})
    yield sse(
        "done",
        {
            "total_citations": len(stream.citations),
            "dropped_sentences": len(stream.dropped),
            "cached": cached_answer is not None,
        },
    )


def prepare_excerpts(state: AppState, excerpts: list[ContextExcerpt]) -> list[ContextExcerpt]:
    if redacts_secrets(state):
        excerpts, masked = redact_excerpts(excerpts)
        if masked:
            logger.info("Masked %d secret(s) in the excerpts sent to the LLM", masked)
    return excerpts


def _reading_status(excerpts: list[ContextExcerpt]) -> dict[str, str]:
    files = len({e.file_path for e in excerpts})
    return sse(
        "status",
        {
            "stage": "reading",
            "message": f"Reading {len(excerpts)} excerpts from {files} file{'s' * (files != 1)}",
            "excerpts": len(excerpts),
            "files": files,
        },
    )


def _sentence_events(
    sentence: str,
    chunks: list[IndexChunk],
    symbols: SymbolTable | None,
    emitted: set[tuple[str, int, int]],
) -> list[dict[str, str]]:
    """The events that show one verified sentence: its text, then its new citations."""
    events = [sse("token", {"text": sentence + " "})]
    for cit in parse_citations(sentence):
        key = (cit.file, cit.start, cit.end)
        if key in emitted:
            continue
        emitted.add(key)
        events.append(
            sse(
                "citation",
                {
                    "file": cit.file,
                    "start": cit.start,
                    "end": cit.end,
                    "symbol": _match_symbol(cit.file, cit.start, chunks, symbols),
                },
            )
        )
    return events


def _answer_key(model: str, system: str, user: str) -> str:
    """Same model, same prompt (question, excerpts, earlier turns): same answer."""
    return DiskCache.make_key(f"{PROMPT_VERSION}\n{model}\n{system}\n{user}")


def record_usage(state: AppState, llm: BaseLLMClient, purpose: str = "ask") -> None:
    state.metadata.record_usage(
        state.config.generation.llm_backend, llm.model, purpose, llm.usage.as_dict()
    )


def _plain(answer: str) -> str:
    """An earlier answer without its citations, for conversation history."""
    return CITATION_RE.sub("", answer).replace("  ", " ").strip()


def warm_up(scorer: GroundingScorer) -> None:
    """Load the NLI model ahead of use; a failure is reported by the real call instead."""
    with contextlib.suppress(Exception):
        _ = scorer.model


def redacts_secrets(state: AppState) -> bool:
    """Secrets are masked for hosted LLM backends; a local Ollama model sees code as is."""
    generation = state.config.generation
    return generation.redact_secrets and generation.llm_backend != "ollama"


def _drift_llm(state: AppState) -> BaseLLMClient:
    """An LLM client for drift: many narrow verdict calls, so low reasoning effort keeps a full
    run within free-tier daily token limits, and temperature 0 gives the same verdict for the
    same evidence, so findings don't come and go between runs."""
    llm = state.llm_factory()
    llm.effort = "low"
    llm.temperature = 0.0
    return llm


_NO_USABLE_ANSWER = (
    "its reply was empty, cut short or unreadable. If this keeps happening, raise "
    "`max_answer_tokens` under [generation] or use another model."
)

_DRIFT_STAGES = {
    "references": "Checking the names, commands and files the docs mention",
    "values": "Comparing documented values with the code",
    "links": "Following the links between pages",
    "claims": "Checking the remaining statements with the LLM",
    "done": "Writing the report",
}


async def run_drift(
    state: AppState,
    repo: RepoRecord,
    *,
    use_llm: bool = True,
    progress: Callable[[str, int, int], None] | None = None,
    partial: Callable[[DriftReporter], None] | None = None,
    exclude: Iterable[str | Path] = (),
) -> DriftReporter:
    """Check ``repo``'s docs against its code and save the report.

    Without ``use_llm`` only the zero-token checks run (stale names, paths, flags, commands,
    environment variables and documented values). With it, ``partial`` gets the report of the
    zero-token checks before the LLM's start (it isn't saved).

    Raises:
        IndexOutdatedError: the index must be rebuilt first (user-facing message).
        LLMUnavailableError: with an already user-facing message if the LLM backend can't
            be reached (missing key, rate limit, outage), never the raw provider exception.
    """
    problem = index_problem(state, repo)
    if problem:
        raise IndexOutdatedError(problem)
    llm: BaseLLMClient | None = None
    notice: str | None = None
    if use_llm:
        try:
            llm = _drift_llm(state)
        except Exception as exc:  # no key or no backend: the zero-token checks still run
            notice = f"{friendly_llm_error(exc)[0]} Only the checks that need no LLM ran."
    try:
        run = await detect_drift(
            state,
            repo,
            llm=llm,
            cache=DiskCache(embedding_cache_dir(state.data_dir), namespace="drift"),
            max_llm_statements=state.config.drift.max_llm_statements,
            redact=redacts_secrets(state),
            progress=progress,
            on_findings=(lambda run: partial(_drift_reporter(state, repo, run)))
            if partial
            else None,
            exclude=exclude,
        )
    except DriftConfigError:
        raise  # the repository's own [drift] value is wrong: say so, don't blame the LLM
    except Exception as exc:
        message, _etype = friendly_llm_error(exc)
        logger.warning("Drift check failed for %s: %s", repo.id, exc)
        raise LLMUnavailableError(message) from exc
    finally:
        if llm is not None:
            record_usage(state, llm, "drift")
    if run.llm_error is not None or run.llm_skipped:
        skipped = (
            "1 statement wasn't"
            if run.llm_skipped == 1
            else f"{run.llm_skipped} statements weren't"
        )
        if run.llm_error is not None:
            why = "The LLM stopped answering"
            reason = friendly_llm_error(run.llm_error)[0]
        else:
            why, reason = "The LLM gave no usable answer", _NO_USABLE_ANSWER
        notice = (
            f"{why}, so {skipped} checked: {reason} "
            "Verdicts so far are cached; run again to check the rest."
        )
    reporter = _drift_reporter(state, repo, run)
    reporter.usage = llm.usage.as_dict() if llm is not None else None
    reporter.notice = notice
    state.metadata.save_drift_report(repo.id, reporter.to_json())
    return reporter


def _drift_reporter(state: AppState, repo: RepoRecord, run: DriftRun) -> DriftReporter:
    reporter = DriftReporter(
        run.findings,
        repo_name=repo.name,
        min_confidence=state.config.drift.min_confidence,
        skipped_docs=run.skipped_docs,
        notes=run.notes,
        statements=run.statements,
    )
    return _apply_dismissals(state, repo, reporter)


def _apply_dismissals(
    state: AppState,
    repo: RepoRecord,
    reporter: DriftReporter,
    in_repo: dict[str, str] | None = None,
) -> DriftReporter:
    """Mark the findings dismissed in the app, and in the repository's ``.glowfin.toml``.

    A caller that has already read the repository's dismissals passes them as ``in_repo``.
    """
    from glowfin.drift.docset import repo_dismissals

    return reporter.suppress(
        set(state.metadata.drift_suppressions(repo.id)),
        repo_dismissals(repo.source) if in_repo is None else in_repo,
    )


def suppress_drift_finding(
    state: AppState, repo: RepoRecord, fingerprint: str, suppressed: bool = True
) -> dict[str, Any] | None:
    """Dismiss (or restore) a drift finding for this and later runs; returns the updated latest
    report, or ``None`` if there is no report yet.

    Raises:
        DriftConfigError: the repository's ``.glowfin.toml`` has a ``[drift]`` value that cannot
            be used. It is read before anything is saved, so a dismissal that cannot be shown to
            work is not kept (the message names the key and the file).
    """
    from glowfin.drift.docset import repo_dismissals

    in_repo = repo_dismissals(repo.source)
    state.metadata.set_drift_suppressed(repo.id, fingerprint, suppressed)
    latest = state.metadata.latest_drift_report(repo.id)
    if latest is None:
        return None
    reporter = _apply_dismissals(state, repo, DriftReporter.from_json(latest), in_repo)
    report = reporter.to_json()
    state.metadata.replace_latest_drift_report(repo.id, report)
    return report


async def check_statement(state: AppState, repo: RepoRecord, text: str) -> DriftFinding:
    """Fact-check one statement (from anywhere) against ``repo``'s code: the zero-token checks
    first, then the LLM with the code the statement is about.

    Raises:
        LLMUnavailableError: only the LLM could settle it, and it can't be reached or gave no
            usable answer (user-facing message).
    """
    statement = Statement("<statement>", 1, text.strip(), "", code_spans(text))
    llm: BaseLLMClient | None = None
    unavailable: str | None = None
    try:
        llm = _drift_llm(state)
    except Exception as exc:  # the zero-token checks may still settle it
        unavailable = friendly_llm_error(exc)[0]
    try:
        run = await check_statements(
            state,
            repo,
            [statement],
            llm=llm,
            cache=DiskCache(embedding_cache_dir(state.data_dir), namespace="drift"),
            redact=redacts_secrets(state),
            llm_filter=lambda _s: True,
        )
    except Exception as exc:
        raise LLMUnavailableError(friendly_llm_error(exc)[0]) from exc
    finally:
        if llm is not None:
            record_usage(state, llm, "check")
    if run.llm_error is not None:
        unavailable = friendly_llm_error(run.llm_error)[0]
    elif run.llm_skipped:
        unavailable = (
            f"The LLM gave no usable answer, so the statement wasn't checked: {_NO_USABLE_ANSWER}"
        )
    problems = [f for f in run.findings if f.status in {"stale", "contradicted"}]
    decided = problems or [f for f in run.findings if f.status == "supported"]
    if decided:
        return decided[0]
    if unavailable:
        raise LLMUnavailableError(unavailable)
    if run.findings:
        return run.findings[0]
    return DriftFinding(
        claim=statement.text,
        doc_file=statement.doc_file,
        doc_line=1,
        status="not_found",
        score=0.0,
        reason="No code related to this statement was found.",
    )


async def drift_events(
    state: AppState, repo: RepoRecord, *, use_llm: bool = True
) -> AsyncIterator[dict[str, str]]:
    """Yield SSE progress events while detecting drift, ending with the full report."""
    problem = index_problem(state, repo)
    if problem:
        yield sse("error", {"message": problem, "type": "reindex_required"})
        return
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    def on_progress(stage: str, current: int, total: int) -> None:
        event: dict[str, Any] = {"stage": stage, "message": _DRIFT_STAGES.get(stage, stage)}
        event |= {"current": current, "total": total}
        loop.call_soon_threadsafe(queue.put_nowait, ("progress", event))

    def on_partial(reporter: DriftReporter) -> None:
        # The zero-token findings, shown while the LLM checks the rest.
        loop.call_soon_threadsafe(queue.put_nowait, ("partial", reporter.to_json()))

    task = asyncio.ensure_future(
        run_drift(state, repo, use_llm=use_llm, progress=on_progress, partial=on_partial)
    )
    while not task.done() or not queue.empty():
        getter = asyncio.ensure_future(queue.get())
        done, _ = await asyncio.wait({getter, task}, return_when=asyncio.FIRST_COMPLETED)
        if getter in done:
            name, data = getter.result()
            yield sse(name, data)
        else:
            getter.cancel()
    try:
        reporter = task.result()
    except DriftConfigError as exc:
        yield sse("error", {"message": str(exc), "type": "config_error"})
        return
    except (IndexOutdatedError, LLMUnavailableError) as exc:
        yield sse("error", {"message": str(exc), "type": "llm_error"})
        return
    if reporter.notice:
        yield sse("notice", {"message": reporter.notice})
    if reporter.usage:
        yield sse("usage", reporter.usage)
    yield sse("done", reporter.to_json())
