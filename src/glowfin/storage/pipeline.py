"""Indexing pipeline.

:class:`IndexingPipeline` ties the index-time flow together::

    walker -> parser / document splitter -> chunker -> chunk store (text)  -> embedder -> vectors
                                         \\-> symbol table -> repo map
           -> metadata store (repo, per-file content hashes)

It is the single entry point the CLI (``glowfin index``) and the API (``POST /api/repos``) call.

Indexing runs in two phases. Scanning, parsing and chunking take seconds even on large
repositories, so the chunks, the symbol table and the repo map are stored first and the repository
is marked ready: it can be searched by words and names at once (progress stage ``ready``).
Embedding, the slow part (minutes per thousand chunks on a CPU), follows: the code people ask
about first, then docs and configuration, then tests, written in batches, so search by meaning
covers more as it goes. An interrupted run leaves a usable index, and the next run embeds only
the chunks that still have no vector.

Re-indexing is incremental: every file's content hash is compared with the one stored last time,
and only new or changed files are parsed, chunked and embedded; the chunks and symbols of changed
and deleted files are replaced. A full rebuild happens only when the index format, the embedding
model or the chunking settings changed (or when asked for). Embeddings are cached by content, so
even a rebuild only runs the model on text it hasn't seen.

One repository is indexed by one process at a time (a lock file under the data directory). An
optional progress callback (with an estimated time left while embedding) drives the CLI progress
bar and the SSE endpoint ``GET /api/repos/{id}/index``.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from git import GitError, Repo

from glowfin.config import Config, get_config
from glowfin.ingestion.chunker import IndexChunk, SemanticChunker, search_text
from glowfin.ingestion.documents import TEXT_LANGUAGES, parse_document
from glowfin.ingestion.embedder import CodeEmbedder
from glowfin.ingestion.parser import ParsedFile, TreeSitterParser
from glowfin.ingestion.walker import CODE_LANGUAGES, GitWalker, WalkedFile
from glowfin.retrieval.repomap import build_repo_map
from glowfin.retrieval.router import is_test_path
from glowfin.storage.chunks import ChunkStore
from glowfin.storage.metadata import INDEX_FORMAT_VERSION, MetadataStore, RepoRecord
from glowfin.storage.paths import (
    embedding_cache_dir,
    legacy_index_files,
    repomap_path,
    symbols_db_path,
)
from glowfin.storage.symbols import DefRow, FileSymbols, RefRow, SymbolStore
from glowfin.utils.cache import DiskCache
from glowfin.utils.lines import split_lines
from glowfin.utils.logger import get_logger

logger = get_logger("storage.pipeline")

# Part of the settings fingerprint: bump when the same files and settings would give different
# chunks (boundaries, names, headers) or symbol-table rows (definition names, call sites), so that
# indexes rebuild in full instead of mixing old and new files. 2: named module-level chunks,
# statement-boundary windows, Go methods named after their receiver. 3: Rust impls named after
# the implementing type (not the trait, not <anonymous> when generic), Java enum constants with
# bodies own their methods. 4: Rust `///` doc comments kept with the definition they describe,
# definitions linked to the chunk with their code, not one with only their doc comment.
# 6: Kotlin imports and packages recorded, Kotlin signatures start after annotations, JS and
# TS functions written as class fields indexed as methods.
_CHUNKER_VERSION = 6
# Chunks embedded between writes to the vector table (and progress saves).
_VECTOR_BATCH = 256
_FETCH_BATCH = 500


@dataclass
class IndexProgress:
    """A progress update emitted during indexing."""

    # "scan" | "parse" | "store" | "ready" (searchable by words and names) | "embed" | "done"
    stage: str
    message: str = ""
    current: int = 0
    total: int = 0
    eta_seconds: float | None = None


@dataclass
class IndexResult:
    """Summary returned after indexing completes."""

    repo_id: str
    name: str
    num_files: int
    num_chunks: int
    languages: list[str]
    head_sha: str | None
    changed_files: int = 0
    removed_files: int = 0
    embedded_chunks: int = 0
    full_rebuild: bool = True


ProgressCallback = Callable[[IndexProgress], None]


class IndexBusyError(RuntimeError):
    """Another indexing run holds the repository (message is user-facing)."""


class IndexStoppedError(RuntimeError):
    """The run was asked to stop (the repository is being removed, or the server is closing)."""


@dataclass
class _RunState:
    wrote: bool = False  # the stored index was changed
    published: bool = False  # the new chunks are stored and the repo is marked ready


def embed_priority(chunk: IndexChunk) -> int:
    """Embedding order: the code people ask about, then docs and configuration, then tests."""
    if is_test_path(chunk.file_path):
        return 2
    return 0 if chunk.category == "code" else 1


if sys.platform == "win32":
    import msvcrt

    def _try_lock(handle: BinaryIO) -> bool:
        # Windows locks byte ranges (locking past the end of the file is allowed).
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(handle: BinaryIO) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(handle: BinaryIO) -> bool:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(handle: BinaryIO) -> None:
        fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def repo_lock(data_dir: Path, repo_id: str, name: str) -> Iterator[None]:
    """One indexing run per repository at a time, across processes (server, CLI, MCP)."""
    path = data_dir / "locks" / f"{repo_id}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        locked = _try_lock(handle)
        if not locked:
            time.sleep(0.05)  # `is_indexing` holds the lock for a moment when it looks
            locked = _try_lock(handle)
        if not locked:
            raise IndexBusyError(
                f"{name} is already being indexed (by glowfin serve or another glowfin index). "
                "Wait for that run to finish."
            )
        try:
            yield
        finally:
            _unlock(handle)


@dataclass
class _File:
    walked: WalkedFile
    content_hash: str


class IndexingPipeline:
    """Runs and persists the ingestion pipeline for a repository."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        config: Config | None = None,
        embedder: CodeEmbedder | None = None,
    ) -> None:
        self.config = config or get_config()
        self.data_dir = Path(data_dir).expanduser() if data_dir else self.config.data_dir
        self.metadata = MetadataStore(self.data_dir)
        self.parser = TreeSitterParser()
        self.chunker = SemanticChunker(
            max_tokens=self.config.index.max_chunk_tokens,
            overlap_tokens=self.config.index.chunk_overlap_tokens,
        )
        self._embedder = embedder

    @property
    def embedder(self) -> CodeEmbedder:
        if self._embedder is None:
            self._embedder = CodeEmbedder(
                model_name=self.config.index.embedding_model,
                cache=DiskCache(embedding_cache_dir(self.data_dir), namespace="embeddings"),
            )
        return self._embedder

    def settings_fingerprint(self) -> str:
        """The chunking settings an index depends on; a change forces a full rebuild."""
        c = self.chunker
        return (
            f"chunker{_CHUNKER_VERSION}:max{c.max_tokens}:overlap{c.overlap_tokens}"
            f":merge{c.merge_tokens}:min{c.min_tokens}"
        )

    def index(
        self,
        repo_path: str | Path,
        repo_id: str | None = None,
        name: str | None = None,
        on_progress: ProgressCallback | None = None,
        *,
        full: bool = False,
        stop: threading.Event | None = None,
    ) -> IndexResult:
        """Index ``repo_path``, updating only what changed since the last run.

        Indexing a path that is already indexed updates that repo in place (same id, same
        conversations and drift history) instead of registering a duplicate. ``full`` rebuilds
        everything from scratch. Setting ``stop`` ends the run at the next progress report with
        :class:`IndexStoppedError`; what was stored stays usable, as after Ctrl-C.
        """
        root = Path(repo_path).expanduser().resolve()
        if repo_id is None:
            existing = self.metadata.find_repo_by_source(str(root))
            repo_id = existing.id if existing else str(uuid.uuid4())
        previous = self.metadata.get_repo(repo_id)
        # Indexing again keeps the name the repository already has.
        name = name or (previous.name if previous else None) or root.name
        report = on_progress or (lambda _e: None)

        def progress(event: IndexProgress) -> None:
            if stop is not None and stop.is_set() and event.stage != "done":
                raise IndexStoppedError(f"Indexing {name} was stopped")
            report(event)

        with repo_lock(self.data_dir, repo_id, name):
            self.metadata.upsert_repo(repo_id, name, str(root), status="indexing")
            run = _RunState()
            try:
                return self._run(root, repo_id, name, progress, full, previous, run)
            except BaseException as exc:
                if run.published:
                    # Searchable already: only embedding stopped, and the next run resumes it.
                    logger.warning("Embedding stopped for %s: %r", root, exc)
                    raise
                if isinstance(exc, Exception) and not isinstance(exc, IndexStoppedError):
                    logger.error("Indexing failed for %s: %s", root, exc)
                    logger.debug("Indexing failure detail for %s", root, exc_info=True)
                    self.metadata.update_status(repo_id, "error", error=str(exc))
                elif previous is not None and previous.status == "ready" and not run.wrote:
                    self.metadata.update_status(repo_id, "ready")  # stopped before any change
                else:
                    self.metadata.update_status(
                        repo_id, "error", error="Indexing was interrupted. Index it again."
                    )
                raise

    def is_indexing(self, repo_id: str) -> bool:
        """Whether a run holds the repository's lock, in this process or another. A crash
        releases the lock, but leaves the repository's status as it was."""
        path = self.data_dir / "locks" / f"{repo_id}.lock"
        try:
            if not path.exists():
                return False
            with path.open("a+b") as handle:
                if not _try_lock(handle):
                    return True
                _unlock(handle)
        except OSError:  # for example a lock file left by a run as root
            return False
        return False

    def parse(self, walked: WalkedFile) -> ParsedFile:
        if walked.language in TEXT_LANGUAGES:
            return parse_document(walked.path, walked.content, walked.language)
        return self.parser.parse_file(walked.path, walked.content, walked.language)

    def _index_file(self, walked: WalkedFile) -> tuple[list[IndexChunk], FileSymbols]:
        """One file's chunks and symbols. A file nested too deeply for a step that calls itself
        (reading YAML, say) doesn't stop the run: it is indexed as plain text."""
        try:
            parsed = self.parse(walked)
            chunks = self.chunker.chunk_file(parsed)
            return chunks, file_symbols(parsed, chunks)
        except RecursionError:
            logger.warning(
                "%s is nested too deeply to parse, so it is indexed without its definitions",
                walked.path,
            )
        # Its own language and lines, like a file whose language has no grammar, so it is found and
        # cited as usual. A notebook's outputs stay out of the index, as when it can't be read.
        plain = ParsedFile(walked.path, walked.language, split_lines(walked.content))
        plain.index_gaps = walked.language != "notebook"
        chunks = self.chunker.chunk_file(plain)
        return chunks, file_symbols(plain, chunks)

    def _run(
        self,
        root: Path,
        repo_id: str,
        name: str,
        progress: ProgressCallback,
        full: bool,
        previous: RepoRecord | None,
        run: _RunState,
    ) -> IndexResult:
        from glowfin.models import embedder_fingerprint

        index_cfg = self.config.index
        embedder_id = embedder_fingerprint(index_cfg.embedding_model)
        settings = self.settings_fingerprint()
        store = ChunkStore(repo_id, self.data_dir)
        # Opening the table creates the file, so see first whether it is there. It is created
        # only when the index is written: a run stopped before that finds it missing again.
        symbols_db = symbols_db_path(self.data_dir, repo_id)
        has_symbols = symbols_db.is_file()
        if has_symbols and not full:
            SymbolStore(repo_id, self.data_dir)  # stops here if the file is damaged
        rebuild = (
            full
            or not has_symbols
            or previous is None
            or previous.index_version != INDEX_FORMAT_VERSION
            or previous.embedder != embedder_id
            or previous.index_settings != settings
            or store.count() == 0
        )

        # 1. Scan: which files exist now, and which changed since the last index.
        progress(IndexProgress(stage="scan", message="Scanning repository"))
        walker = GitWalker(
            root,
            languages=set(index_cfg.languages),
            include_docs=index_cfg.include_docs,
            ignore_file=index_cfg.ignore_file,
        )
        current: dict[str, _File] = {}
        for walked in walker.walk():
            digest = hashlib.sha256(walked.content.encode("utf-8")).hexdigest()
            current[walked.path] = _File(walked, digest)
        known = (
            {} if rebuild else {f.path: f.content_hash for f in self.metadata.list_files(repo_id)}
        )
        changed = [p for p, f in current.items() if known.get(p) != f.content_hash]
        removed = [p for p in known if p not in current]
        update = rebuild or bool(changed) or bool(removed)

        # 2. Parse and chunk the changed files.
        chunks: list[IndexChunk] = []
        symbols: list[FileSymbols] = []
        file_rows: list[tuple[str, str, int, str]] = []
        for i, path in enumerate(changed, start=1):
            entry = current[path]
            file_chunks, facts = self._index_file(entry.walked)
            chunks.extend(file_chunks)
            symbols.append(facts)
            file_rows.append((path, entry.walked.language, len(file_chunks), entry.content_hash))
            if i % 25 == 0 or i == len(changed):
                progress(IndexProgress(stage="parse", message=path, current=i, total=len(changed)))

        # 3. Store the text: replace the changed files' rows, drop the removed files' rows.
        if update:
            progress(IndexProgress(stage="store", message="Writing the index"))
            run.wrote = True
            if rebuild:
                store.reset()
                self.metadata.clear_files(repo_id)
                # Only now that no file counts as indexed, so a run stopped from here on is
                # done over. A damaged table can't be emptied, so its file is deleted.
                if full:
                    symbols_db.unlink(missing_ok=True)
                symbol_store = SymbolStore(repo_id, self.data_dir)
                symbol_store.reset()
                for legacy in legacy_index_files(self.data_dir, repo_id):
                    legacy.unlink(missing_ok=True)
            else:
                symbol_store = SymbolStore(repo_id, self.data_dir)
                store.delete_files(changed + removed)
                symbol_store.delete_files(removed)
                self.metadata.delete_files(repo_id, removed)
            store.add(chunks)
            symbol_store.replace_files(symbols)
            self.metadata.upsert_files(repo_id, file_rows)

        # 4. Searchable by words and names from here on. Tests are embedded only when asked
        # for (vectors an earlier run made for them go, so search behaves the same either way).
        skip = None if index_cfg.embed_tests else is_test_path
        if skip is not None:
            store.drop_vectors(skip)
        missing = store.missing_vectors(skip)
        wanted = store.vector_count() + len(missing)
        num_chunks = self._publish(
            root,
            repo_id,
            current,
            store,
            embedder_id,
            settings,
            (len(missing), wanted),
            refresh_map=update,
        )
        run.published = True
        progress(
            IndexProgress(
                stage="ready",
                message="Searchable by words and names",
                current=0,
                total=len(missing),
            )
        )

        # 5. Embed what has no vector yet (only text the cache hasn't seen reaches the model).
        embedded = self._embed(store, repo_id, chunks, missing, progress)
        if update or embedded:
            store.optimize()
        progress(IndexProgress(stage="done", message="Indexing complete", total=num_chunks))
        languages = self._languages(current)
        logger.info(
            "Indexed %s: %d files (%d changed, %d removed), %d chunks, %d embedded%s",
            name,
            len(current),
            len(changed),
            len(removed),
            num_chunks,
            embedded,
            " (full rebuild)" if rebuild else "",
        )
        return IndexResult(
            repo_id,
            name,
            len(current),
            num_chunks,
            languages,
            self._head_sha(root),
            changed_files=len(changed),
            removed_files=len(removed),
            embedded_chunks=embedded,
            full_rebuild=rebuild,
        )

    def _publish(
        self,
        root: Path,
        repo_id: str,
        current: dict[str, _File],
        store: ChunkStore,
        embedder_id: str,
        settings: str,
        vectors: tuple[int, int],
        *,
        refresh_map: bool,
    ) -> int:
        """Mark the stored chunks ready to search; returns how many there are."""
        map_file = repomap_path(self.data_dir, repo_id)
        if refresh_map or not map_file.is_file():
            table = SymbolStore(repo_id, self.data_dir).load()
            build_repo_map(table, sorted(current)).save(map_file)
        num_chunks = store.count()
        self.metadata.update_stats(
            repo_id, len(current), num_chunks, self._languages(current), self._head_sha(root)
        )
        pending, wanted = vectors
        self.metadata.set_vectors_pending(repo_id, pending, wanted)
        self.metadata.mark_indexed(repo_id, embedder_id, settings)
        self.metadata.update_status(repo_id, "ready")
        return num_chunks

    def _embed(
        self,
        store: ChunkStore,
        repo_id: str,
        fresh: list[IndexChunk],
        missing: list[str],
        progress: ProgressCallback,
    ) -> int:
        """Embed the chunks without a vector, most useful first, saving each batch as it is
        done. Returns how many were embedded."""
        if not missing:
            return 0
        by_id = {c.chunk_id: c for c in fresh}
        stored = [cid for cid in missing if cid not in by_id]  # left by an interrupted run
        for i in range(0, len(stored), _FETCH_BATCH):
            by_id.update((c.chunk_id, c) for c in store.get_by_ids(stored[i : i + _FETCH_BATCH]))
        todo = [by_id[cid] for cid in missing if cid in by_id]
        size = {c.chunk_id: len(search_text(c)) for c in todo}
        # Longest first within a group, so each embedding batch pads little.
        todo.sort(key=lambda c: (embed_priority(c), -size[c.chunk_id]))

        total = len(todo)
        total_chars = sum(size.values()) or 1
        started = time.monotonic()

        def report(done: int, done_chars: int) -> None:
            # Time grows with the text embedded, not the number of chunks (the long ones come
            # first), so the estimate goes by characters.
            elapsed = time.monotonic() - started
            eta = elapsed / done_chars * (total_chars - done_chars) if done_chars else None
            progress(
                IndexProgress(
                    stage="embed",
                    message=f"Embedding {done}/{total} sections",
                    current=done,
                    total=total,
                    eta_seconds=round(eta, 1) if eta is not None else None,
                )
            )

        report(0, 0)
        done = done_chars = 0
        for start in range(0, total, _VECTOR_BATCH):
            batch = todo[start : start + _VECTOR_BATCH]
            # The embedder runs a batch longest first; ``prefix[d]`` is the text of its first d.
            lengths = sorted((size[c.chunk_id] for c in batch), reverse=True)
            prefix = [0, *itertools.accumulate(lengths)]
            base, base_chars = done, done_chars

            def on_embed(
                d: int, _total: int, base: int = base, base_chars: int = base_chars
            ) -> None:
                report(base + d, base_chars + prefix[d])

            vectors = self.embedder.embed(batch, on_progress=on_embed)
            store.add_vectors(batch, vectors)
            done += len(batch)
            done_chars += prefix[-1]
            self.metadata.set_vectors_pending(repo_id, total - done)
            report(done, done_chars)
        return total

    @staticmethod
    def _languages(current: dict[str, _File]) -> list[str]:
        code_languages = {f.walked.language for f in current.values()} & CODE_LANGUAGES
        return sorted(code_languages or {f.walked.language for f in current.values()})

    @staticmethod
    def _head_sha(root: Path) -> str | None:
        try:
            # Closed at once: GitPython's helper git processes run in the folder, and Windows
            # can't delete a folder while a process is using it.
            with Repo(root, search_parent_directories=True) as repo:
                return repo.head.commit.hexsha
        except (GitError, ValueError):
            return None


def file_symbols(parsed: ParsedFile, chunks: list[IndexChunk]) -> FileSymbols:
    """One file's definitions, call sites and imports, each tied to the chunk holding it."""
    starts = [c.start_line for c in chunks]

    def chunk_at(line: int) -> str | None:
        i = bisect.bisect_right(starts, line) - 1
        if i >= 0 and chunks[i].start_line <= line <= chunks[i].end_line:
            return chunks[i].chunk_id
        return None

    defs = [
        DefRow(
            parsed.path,
            d.name,
            d.parent,
            d.kind,
            d.start_line,
            d.end_line,
            # A long doc comment can fill the chunk with the first line: link the one with the code.
            chunk_at(d.code_line) or chunk_at(d.start_line),
            d.signature,
        )
        for d in parsed.walk()
    ]
    refs = [
        RefRow(parsed.path, chunk_at(r.line), r.name, r.qualifier, r.line)
        for r in parsed.references
    ]
    imports = [(i.name, i.module, i.original) for i in parsed.imports]
    opens = [(i.module, i.start, i.end) for i in parsed.imports if i.end]
    return FileSymbols(parsed.path, parsed.language, defs, refs, imports, opens, parsed.packages)
