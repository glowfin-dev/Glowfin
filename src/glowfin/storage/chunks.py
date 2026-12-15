"""LanceDB chunk store: full-text search and vectors, embedded, per repository.

:class:`ChunkStore` keeps two tables:

* ``chunks``: every :class:`~glowfin.ingestion.chunker.IndexChunk` with two search-text columns,
  ``keywords`` (the chunk's header and body as identifier-aware tokens, see
  :mod:`glowfin.ingestion.keywords`, searched with BM25) and ``names`` (the tokens of its path
  and symbol names, searched alongside with a boost, so a question naming a function ranks that
  function's definition above its call sites);
* ``vectors``: each chunk's embedding, by chunk id.

Keeping the vectors apart lets a repository be searched by words and names as soon as its chunks
are stored, while embedding (the slow part of indexing) fills ``vectors`` in batches afterwards;
search by meaning covers whatever is embedded so far, and an interrupted run resumes with the
chunks that have no vector yet (:meth:`ChunkStore.missing_vectors`). Indexes from before the split
(format 2) keep their vectors in a ``vector`` column of ``chunks`` and are still searched.

Both tables update incrementally: re-indexing deletes the rows of changed files and appends their
new rows, and rows not yet folded into the full-text index are still searched.
"""

from __future__ import annotations

import itertools
from dataclasses import asdict, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

import lancedb
import numpy as np

from glowfin.ingestion.chunker import IndexChunk, name_text, search_text
from glowfin.ingestion.keywords import keyword_text
from glowfin.storage.paths import lancedb_path
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from lancedb.table import Table

logger = get_logger("storage.chunks")

_TABLE = "chunks"
_VECTORS = "vectors"
_CHUNK_FIELDS = [f.name for f in fields(IndexChunk)]
# Boost on symbol/path names relative to the chunk text in keyword search.
NAME_BOOST = 2.0
_FTS_OPTIONS: dict[str, Any] = {
    "base_tokenizer": "whitespace",
    "lower_case": False,  # tokens are lowercased already
    "stem": True,  # English stemming: "hashed" finds "hash", "parsing" finds "parse"
    "remove_stop_words": False,
    "ascii_folding": False,
    "with_position": False,
}
_DELETE_BATCH = 200
_FTS_COLUMNS = ("keywords", "names")


def _build_fts(table: Any) -> None:
    for column in _FTS_COLUMNS:
        table.create_fts_index(column, replace=True, **_FTS_OPTIONS)


class ChunkStore:
    """Embedded LanceDB table of one repository's chunks, vectors and search text."""

    def __init__(self, repo_id: str, data_dir: str | Path, table_name: str = _TABLE) -> None:
        self.repo_id = repo_id
        self.path = lancedb_path(data_dir, repo_id)
        self.path.mkdir(parents=True, exist_ok=True)
        self.table_name = table_name
        self.vectors_name = f"{_VECTORS}_{table_name}" if table_name != _TABLE else _VECTORS
        self._db = lancedb.connect(str(self.path))

    # --- writing ----------------------------------------------------------------------------

    def reset(self) -> None:
        """Drop all of this repo's chunks and vectors (before a full rebuild)."""
        names = self._table_names()
        for name in (self.table_name, self.vectors_name):
            if name in names:
                self._db.drop_table(name)

    def add(self, chunks: list[IndexChunk], embeddings: np.ndarray | None = None) -> int:
        """Append ``chunks`` (searchable by words and names at once) and, if given, their
        row-aligned ``embeddings``. Returns the count."""
        if embeddings is not None and len(chunks) != len(embeddings):
            raise ValueError(
                f"chunks ({len(chunks)}) and embeddings ({len(embeddings)}) length mismatch"
            )
        if not chunks:
            return 0
        rows = [
            {
                **asdict(chunk),
                "category": chunk.category,
                "keywords": keyword_text(search_text(chunk)),
                "names": name_text(chunk),
            }
            for chunk in chunks
        ]
        table = self._table()
        if table is None:
            table = self._db.create_table(self.table_name, data=rows)
            _build_fts(table)
        else:
            table.add(rows)
        if embeddings is not None:
            self.add_vectors(chunks, embeddings)
        return len(rows)

    def add_vectors(self, chunks: list[IndexChunk], embeddings: np.ndarray) -> int:
        """Store the embeddings of chunks already added. Returns the count."""
        if len(chunks) != len(embeddings):
            raise ValueError(
                f"chunks ({len(chunks)}) and embeddings ({len(embeddings)}) length mismatch"
            )
        if not chunks:
            return 0
        rows = [
            {
                "chunk_id": chunk.chunk_id,
                "file_path": chunk.file_path,
                "category": chunk.category,
                "vector": np.asarray(vector, dtype=np.float32).tolist(),
            }
            for chunk, vector in zip(chunks, embeddings, strict=True)
        ]
        table = self._open(self.vectors_name)
        if table is None:
            self._db.create_table(self.vectors_name, data=rows)
        else:
            table.add(rows)
        return len(rows)

    def delete_files(self, paths: Iterable[str]) -> None:
        """Remove every chunk (and vector) of the given files."""
        paths = list(paths)
        for table in (self._table(), self._open(self.vectors_name)):
            if table is None:
                continue
            for i in range(0, len(paths), _DELETE_BATCH):
                batch = paths[i : i + _DELETE_BATCH]
                table.delete(f"file_path IN ({', '.join(_quote(p) for p in batch)})")

    def optimize(self) -> None:
        """Fold appended rows into the indexes and compact deleted ones away."""
        table = self._table()
        if table is not None:
            try:
                table.optimize()
            except Exception as exc:
                # LanceDB before 0.38 (lance-index 7) can panic merging new rows into a
                # full-text index (lance issue 8310). The rows are stored; a full-text index
                # built anew holds them all, and nothing is left to merge.
                logger.warning("Rebuilding the keyword index of %s (%r)", self.repo_id, exc)
                _build_fts(table)
                table.optimize()
        vectors = self._open(self.vectors_name)
        if vectors is not None:
            vectors.optimize()

    # --- reading ----------------------------------------------------------------------------

    def search(
        self, query_embedding: np.ndarray, top_k: int = 20, *, where: str | None = None
    ) -> list[IndexChunk]:
        """The ``top_k`` embedded chunks nearest to ``query_embedding`` (closest first).

        ``where`` filters on ``category`` or ``file_path``."""
        vector = np.asarray(query_embedding, dtype=np.float32).reshape(-1).tolist()
        vectors = self._open(self.vectors_name)
        if vectors is None:
            table = self._table()
            if table is None or "vector" not in table.schema.names:
                return []
            query = table.search(vector)  # an index from before vectors had their own table
            if where:
                query = query.where(where, prefilter=True)
            return [self._row_to_chunk(row) for row in query.limit(top_k).to_list()]
        query = vectors.search(vector)
        if where:
            query = query.where(where, prefilter=True)
        rows = query.select(["chunk_id", "_distance"]).limit(top_k).to_list()
        return self.get_by_ids([row["chunk_id"] for row in rows])

    def has_vectors(self) -> bool:
        """Whether any chunk can be searched by meaning yet."""
        vectors = self._open(self.vectors_name)
        if vectors is not None:
            return bool(vectors.count_rows() > 0)
        table = self._table()
        return table is not None and "vector" in table.schema.names and table.count_rows() > 0

    def vector_count(self) -> int:
        """How many chunks have a vector."""
        vectors = self._open(self.vectors_name)
        if vectors is not None:
            return int(vectors.count_rows())
        table = self._table()
        return table.count_rows() if table is not None and "vector" in table.schema.names else 0

    def missing_vectors(self, skip: Callable[[str], bool] | None = None) -> list[str]:
        """Ids of the chunks without a vector yet (embedding still to do), in table order,
        leaving out the chunks of files ``skip`` is true for."""
        table = self._table()
        if table is None or "vector" in table.schema.names:
            return []
        rows = self._columns(table, ["chunk_id", "file_path"])
        vectors = self._open(self.vectors_name)
        done = set(self._column(vectors, "chunk_id")) if vectors is not None else set()
        return [cid for cid, path in rows if cid not in done and (skip is None or not skip(path))]

    def drop_vectors(self, skip: Callable[[str], bool]) -> int:
        """Delete the vectors of the files ``skip`` is true for (an earlier run embedded them,
        and they are no longer wanted); returns how many files had some."""
        vectors = self._open(self.vectors_name)
        if vectors is None:
            return 0
        paths = sorted({p for p in self._column(vectors, "file_path") if skip(p)})
        for i in range(0, len(paths), _DELETE_BATCH):
            batch = paths[i : i + _DELETE_BATCH]
            vectors.delete(f"file_path IN ({', '.join(_quote(p) for p in batch)})")
        return len(paths)

    def search_keywords(
        self, tokens: list[str], top_k: int = 20, *, where: str | None = None
    ) -> list[IndexChunk]:
        """BM25 over the chunk text, plus boosted matches on names. Best first."""
        table = self._table()
        if table is None or not tokens:
            return []
        from lancedb.query import BooleanQuery, MatchQuery, Occur

        text = " ".join(tokens)
        # MatchQuery's options all have defaults, but LanceDB declares them as keyword-only
        # pydantic fields, which mypy reads as required.
        query = BooleanQuery(
            [
                (Occur.SHOULD, MatchQuery(text, "keywords")),  # type: ignore[call-arg]
                (Occur.SHOULD, MatchQuery(text, "names", boost=NAME_BOOST)),  # type: ignore[call-arg]
            ]
        )
        search = table.search(query, query_type="fts")
        if where:
            search = search.where(where, prefilter=True)
        try:
            rows = search.limit(top_k).to_list()
        except Exception as exc:  # an index missing on an old table, an unparseable query
            logger.warning("Keyword search failed (%s); using vector search only", exc)
            return []
        return [self._row_to_chunk(row) for row in rows]

    def search_literals(
        self, literals: list[str], limit: int = 200, *, where: str | None = None
    ) -> list[IndexChunk]:
        """Chunks whose text holds any of ``literals`` exactly (case and punctuation included).

        Unranked: the caller knows what counts for the question. A scan, not an index: about
        30 ms over 14k chunks.
        """
        table = self._table()
        literals = [text for text in dict.fromkeys(literals) if text]
        if table is None or not literals:
            return []
        # LIKE narrows the scan (its `_` and `%` only widen it); containment is checked below.
        match = " OR ".join(_like(text) for text in literals)
        condition = f"({match}) AND ({where})" if where else match
        try:
            rows = table.search().where(condition).select([*_CHUNK_FIELDS]).limit(limit).to_list()
        except Exception as exc:  # a literal the filter can't parse
            logger.warning("Exact-text search failed (%s)", exc)
            return []
        return [
            self._row_to_chunk(row) for row in rows if any(text in row["body"] for text in literals)
        ]

    def search_together(
        self,
        groups: list[tuple[str, ...]],
        at_least: int,
        limit: int = 20,
        *,
        where: str | None = None,
    ) -> list[IndexChunk]:
        """Chunks holding at least ``at_least`` of ``groups``, a group being held when the text
        holds any of its texts exactly (``('"path"', "'path'")``: the string either way it is
        quoted). Unranked, like :meth:`search_literals`."""
        table = self._table()
        groups = [g for g in groups if g]
        if table is None or not groups or not 1 <= at_least <= len(groups):
            return []

        def holds(group: tuple[str, ...]) -> str:
            return "(" + " OR ".join(_like(text) for text in group) + ")"

        # Lance filters can't count matches, so "any `at_least` of them" is spelled out.
        match = " OR ".join(
            "(" + " AND ".join(holds(g) for g in combo) + ")"
            for combo in itertools.combinations(groups, at_least)
        )
        condition = f"({match}) AND ({where})" if where else match
        try:
            rows = table.search().where(condition).select([*_CHUNK_FIELDS]).limit(limit).to_list()
        except Exception as exc:  # a text the filter can't parse
            logger.warning("Exact-text search failed (%s)", exc)
            return []
        return [
            self._row_to_chunk(row)
            for row in rows
            if sum(any(text in row["body"] for text in g) for g in groups) >= at_least
        ]

    def get_by_ids(self, chunk_ids: list[str]) -> list[IndexChunk]:
        """Fetch chunks by id, preserving the order of ``chunk_ids`` (missing ids skipped)."""
        table = self._table()
        if table is None or not chunk_ids:
            return []
        ids = list(dict.fromkeys(chunk_ids))
        quoted = ", ".join(_quote(cid) for cid in ids)
        rows = table.search().where(f"chunk_id IN ({quoted})").limit(len(ids)).to_list()
        by_id = {row["chunk_id"]: self._row_to_chunk(row) for row in rows}
        return [by_id[cid] for cid in ids if cid in by_id]

    def file_chunks(self, path: str, limit: int = 400) -> list[IndexChunk]:
        """Every chunk of one file, in line order (at most ``limit``)."""
        table = self._table()
        if table is None:
            return []
        rows = (
            table.search()
            .where(f"file_path = {_quote(path)}")
            .select([*_CHUNK_FIELDS])
            .limit(limit)
            .to_list()
        )
        return [self._row_to_chunk(r) for r in sorted(rows, key=lambda r: r["start_line"])]

    def first_chunks(self, paths: list[str]) -> list[IndexChunk]:
        """The opening chunk of each file (module docstring, title section), in ``paths`` order."""
        table = self._table()
        if table is None or not paths:
            return []
        quoted = ", ".join(_quote(p) for p in paths)
        rows = (
            table.search()
            .where(f"file_path IN ({quoted})")
            .select([*_CHUNK_FIELDS])
            .limit(100_000)
            .to_list()
        )
        first: dict[str, dict[str, Any]] = {}
        for row in rows:
            current = first.get(row["file_path"])
            if current is None or row["start_line"] < current["start_line"]:
                first[row["file_path"]] = row
        return [self._row_to_chunk(first[p]) for p in paths if p in first]

    def count(self) -> int:
        table = self._table()
        return table.count_rows() if table is not None else 0

    def has_keyword_index(self) -> bool:
        table = self._table()
        if table is None:
            return False
        return any("keywords" in idx.columns for idx in table.list_indices())

    # --- helpers ----------------------------------------------------------------------------

    def _table(self) -> Table | None:
        return self._open(self.table_name)

    def _open(self, name: str) -> Table | None:
        if name in self._table_names():
            return self._db.open_table(name)
        return None

    @staticmethod
    def _columns(table: Table, columns: list[str]) -> list[tuple[str, ...]]:
        """Some columns of every row, in one projected scan."""
        rows = table.count_rows()
        if not rows:
            return []
        data = table.search().select(columns).limit(rows).to_arrow()
        values = [data.column(c).to_pylist() for c in columns]
        return [tuple(str(v) for v in row) for row in zip(*values, strict=True)]

    @staticmethod
    def _column(table: Table, column: str) -> list[str]:
        """One column of every row (a projected scan, not the whole table)."""
        rows = table.count_rows()
        if not rows:
            return []
        data = table.search().select([column]).limit(rows).to_arrow()
        return [str(v) for v in data.column(column).to_pylist()]

    def _table_names(self) -> list[str]:
        # list_tables() may return a paginated listing object; normalise to a name list.
        listing = self._db.list_tables()
        names = getattr(listing, "tables", listing)
        return list(names)

    @staticmethod
    def _row_to_chunk(row: dict[str, Any]) -> IndexChunk:
        return IndexChunk(**{name: row[name] for name in _CHUNK_FIELDS if name in row})


def _like(text: str) -> str:
    """A filter for bodies holding ``text`` (LIKE narrows the scan: its `_` and `%` only widen
    it, so callers check containment)."""
    return f"body LIKE {_quote('%' + text.replace(chr(92), chr(92) * 2) + '%')}"


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
