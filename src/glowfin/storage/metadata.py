"""SQLite metadata store.

:class:`MetadataStore` keeps everything Glowfin needs to remember between runs in one SQLite
database (``<data_dir>/metadata.db``): repositories and their files, which index format and
embedding model built each index, saved drift reports, and conversations. A fresh connection is
opened per operation so the store is safe to use from the server's worker threads.

Schema changes are numbered migrations tracked in SQLite's ``user_version``, so a database
created by an older release is upgraded in place on first open.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from glowfin.storage.paths import metadata_db_path

RepoStatus = Literal["pending", "indexing", "ready", "error"]
MessageRole = Literal["user", "assistant"]

# Bump when the on-disk index layout changes. The next ``glowfin index`` rebuilds an index of an
# older format; until then it serves questions if its format is at least OLDEST_SERVED_FORMAT.
# 2: syntax-tree chunks with context headers, docs/config files, full-text index in LanceDB,
#    symbol table instead of the call graph and BM25 pickle.
# 3: vectors in their own table, filled after the chunks are searchable.
# 4: file lines split only at newlines, matching editors and GitHub.
INDEX_FORMAT_VERSION = 4
OLDEST_SERVED_FORMAT = 2
# Saved drift reports kept per repository (older ones are pruned).
_DRIFT_REPORTS_KEPT = 20

_SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    source      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    head_sha    TEXT,
    num_files   INTEGER NOT NULL DEFAULT 0,
    num_chunks  INTEGER NOT NULL DEFAULT 0,
    languages   TEXT NOT NULL DEFAULT '[]',
    error       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    repo_id      TEXT NOT NULL,
    path         TEXT NOT NULL,
    language     TEXT NOT NULL,
    num_chunks   INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL,
    PRIMARY KEY (repo_id, path),
    FOREIGN KEY (repo_id) REFERENCES repos(id) ON DELETE CASCADE
);
"""

# Applied in order to databases whose user_version is lower than the migration's position + 1.
_MIGRATIONS: tuple[str, ...] = (
    # 1: index versioning, saved drift reports, conversations.
    """
    ALTER TABLE repos ADD COLUMN index_version INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE repos ADD COLUMN embedder TEXT;

    CREATE TABLE IF NOT EXISTS drift_reports (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        repo_id     TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        report      TEXT NOT NULL,
        FOREIGN KEY (repo_id) REFERENCES repos(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS drift_reports_by_repo ON drift_reports (repo_id, id);

    CREATE TABLE IF NOT EXISTS conversations (
        id          TEXT PRIMARY KEY,
        repo_id     TEXT NOT NULL,
        title       TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        FOREIGN KEY (repo_id) REFERENCES repos(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS conversations_by_repo ON conversations (repo_id, updated_at);

    CREATE TABLE IF NOT EXISTS messages (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id  TEXT NOT NULL,
        role             TEXT NOT NULL,
        content          TEXT NOT NULL,
        meta             TEXT NOT NULL DEFAULT '{}',
        created_at       TEXT NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages (conversation_id, id);
    """,
    # 2: the chunking settings an index was built with (a change means a full rebuild).
    """
    ALTER TABLE repos ADD COLUMN index_settings TEXT;
    """,
    # 3: tokens spent per LLM call, for answer costs, the daily budget and `glowfin usage`.
    """
    CREATE TABLE IF NOT EXISTS llm_usage (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        day                TEXT NOT NULL,
        created_at         TEXT NOT NULL,
        backend            TEXT NOT NULL,
        model              TEXT NOT NULL,
        purpose            TEXT NOT NULL,
        prompt_tokens      INTEGER NOT NULL,
        cached_tokens      INTEGER NOT NULL,
        completion_tokens  INTEGER NOT NULL,
        calls              INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS llm_usage_by_day ON llm_usage (day, model);
    """,
    # 4: drift findings a person dismissed (by line-independent fingerprint).
    """
    CREATE TABLE IF NOT EXISTS drift_suppressions (
        repo_id      TEXT NOT NULL,
        fingerprint  TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        PRIMARY KEY (repo_id, fingerprint),
        FOREIGN KEY (repo_id) REFERENCES repos(id) ON DELETE CASCADE
    );
    """,
    # 5: chunks still waiting for a vector (searchable by words and names, not yet by meaning).
    """
    ALTER TABLE repos ADD COLUMN vectors_pending INTEGER NOT NULL DEFAULT 0;
    """,
    # 6: chunks meant to be searchable by meaning (tests only with embed_tests), so progress is
    # measured against what will be embedded rather than against every chunk.
    """
    ALTER TABLE repos ADD COLUMN vectors_total INTEGER NOT NULL DEFAULT 0;
    """,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class RepoRecord:
    id: str
    name: str
    source: str
    status: RepoStatus = "pending"
    head_sha: str | None = None
    num_files: int = 0
    num_chunks: int = 0
    languages: list[str] = field(default_factory=list)
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""
    index_version: int = 0
    embedder: str | None = None
    index_settings: str | None = None
    vectors_pending: int = 0  # chunks not yet searchable by meaning
    vectors_total: int = 0  # chunks meant to be searchable by meaning (0: not recorded)

    def meaning_progress(self) -> tuple[int, int]:
        """``(embedded, to embed in all)``: how far search by meaning has got."""
        total = self.vectors_total or self.num_chunks
        return max(total - self.vectors_pending, 0), total


@dataclass
class Conversation:
    id: str
    repo_id: str
    title: str
    created_at: str = ""
    updated_at: str = ""


@dataclass
class Message:
    id: int
    conversation_id: str
    role: MessageRole
    content: str
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""


@dataclass
class FileRecord:
    repo_id: str
    path: str
    language: str
    num_chunks: int
    content_hash: str


class DataDirError(RuntimeError):
    """The data directory can't hold Glowfin's database."""


class MetadataStore:
    """SQLite-backed registry of repositories and their files."""

    def __init__(self, data_dir: str | Path) -> None:
        self.db_path = metadata_db_path(data_dir)
        if self.db_path.is_dir():
            # sqlite only says "unable to open database file", which hides the cause.
            raise DataDirError(
                f"{self.db_path} is a folder, but Glowfin keeps its database in a file with that "
                "name. Move the folder aside, or point GLOWFIN_DATA_DIR at another directory."
            )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            for number, script in enumerate(_MIGRATIONS, start=1):
                if version < number:
                    conn.executescript(script)
                    conn.execute(f"PRAGMA user_version = {number}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # --- repos ---------------------------------------------------------------
    def upsert_repo(
        self,
        repo_id: str,
        name: str,
        source: str,
        status: RepoStatus = "pending",
        head_sha: str | None = None,
        num_files: int = 0,
        num_chunks: int = 0,
        languages: list[str] | None = None,
        error: str | None = None,
    ) -> RepoRecord:
        """Create a repo row, or update its mutable fields if it already exists."""
        now = _now()
        langs = json.dumps(languages or [])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO repos
                    (id, name, source, status, head_sha, num_files, num_chunks,
                     languages, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    source=excluded.source,
                    status=excluded.status,
                    head_sha=excluded.head_sha,
                    num_files=excluded.num_files,
                    num_chunks=excluded.num_chunks,
                    languages=excluded.languages,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    repo_id,
                    name,
                    source,
                    status,
                    head_sha,
                    num_files,
                    num_chunks,
                    langs,
                    error,
                    now,
                    now,
                ),
            )
        record = self.get_repo(repo_id)
        assert record is not None
        return record

    def update_status(self, repo_id: str, status: RepoStatus, error: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE repos SET status=?, error=?, updated_at=? WHERE id=?",
                (status, error, _now(), repo_id),
            )

    def update_stats(
        self,
        repo_id: str,
        num_files: int,
        num_chunks: int,
        languages: list[str],
        head_sha: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE repos
                   SET num_files=?, num_chunks=?, languages=?, head_sha=?, updated_at=?
                   WHERE id=?""",
                (num_files, num_chunks, json.dumps(languages), head_sha, _now(), repo_id),
            )

    def mark_indexed(self, repo_id: str, embedder: str, settings: str | None = None) -> None:
        """Record that the repo's index is current: built with this format, embedder and
        chunking ``settings``."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE repos SET index_version=?, embedder=?, index_settings=?, updated_at=? "
                "WHERE id=?",
                (INDEX_FORMAT_VERSION, embedder, settings, _now(), repo_id),
            )

    def set_vectors_pending(self, repo_id: str, pending: int, total: int | None = None) -> None:
        """Record how many chunks still wait for a vector (0: search by meaning is complete)
        and, when given, how many are meant to have one in all."""
        with self._connect() as conn:
            if total is None:
                conn.execute("UPDATE repos SET vectors_pending=? WHERE id=?", (pending, repo_id))
            else:
                conn.execute(
                    "UPDATE repos SET vectors_pending=?, vectors_total=? WHERE id=?",
                    (pending, total, repo_id),
                )

    def get_repo(self, repo_id: str) -> RepoRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM repos WHERE id=?", (repo_id,)).fetchone()
        return self._to_repo(row) if row else None

    def find_repo_by_source(self, source: str) -> RepoRecord | None:
        """The repo indexed from ``source`` (an absolute path), if any."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM repos WHERE source=? ORDER BY created_at LIMIT 1", (source,)
            ).fetchone()
        return self._to_repo(row) if row else None

    def list_repos(self) -> list[RepoRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM repos ORDER BY created_at DESC").fetchall()
        return [self._to_repo(row) for row in rows]

    def delete_repo(self, repo_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM repos WHERE id=?", (repo_id,))
        return cur.rowcount > 0

    # --- drift reports -------------------------------------------------------
    def save_drift_report(self, repo_id: str, report: dict[str, Any]) -> None:
        """Store a drift report, keeping the most recent few per repository."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO drift_reports (repo_id, created_at, report) VALUES (?, ?, ?)",
                (repo_id, _now(), json.dumps(report)),
            )
            conn.execute(
                """DELETE FROM drift_reports WHERE repo_id=? AND id NOT IN (
                       SELECT id FROM drift_reports WHERE repo_id=? ORDER BY id DESC LIMIT ?)""",
                (repo_id, repo_id, _DRIFT_REPORTS_KEPT),
            )

    def latest_drift_report(self, repo_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT report FROM drift_reports WHERE repo_id=? ORDER BY id DESC LIMIT 1",
                (repo_id,),
            ).fetchone()
        return json.loads(row["report"]) if row else None

    def latest_drift_report_time(self, repo_id: str) -> str | None:
        """When the latest drift report was made (ISO 8601, UTC), if there is one."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT created_at FROM drift_reports WHERE repo_id=? ORDER BY id DESC LIMIT 1",
                (repo_id,),
            ).fetchone()
        return str(row["created_at"]) if row else None

    def replace_latest_drift_report(self, repo_id: str, report: dict[str, Any]) -> None:
        """Rewrite the latest report in place (after a finding is suppressed or restored)."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE drift_reports SET report=? WHERE id=(
                       SELECT MAX(id) FROM drift_reports WHERE repo_id=?)""",
                (json.dumps(report), repo_id),
            )

    def drift_suppressions(self, repo_id: str) -> set[str]:
        """Fingerprints of the findings dismissed for ``repo_id``."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT fingerprint FROM drift_suppressions WHERE repo_id=?", (repo_id,)
            ).fetchall()
        return {row["fingerprint"] for row in rows}

    def set_drift_suppressed(self, repo_id: str, fingerprint: str, suppressed: bool) -> None:
        with self._connect() as conn:
            if suppressed:
                conn.execute(
                    "INSERT OR IGNORE INTO drift_suppressions (repo_id, fingerprint, created_at) "
                    "VALUES (?, ?, ?)",
                    (repo_id, fingerprint, _now()),
                )
            else:
                conn.execute(
                    "DELETE FROM drift_suppressions WHERE repo_id=? AND fingerprint=?",
                    (repo_id, fingerprint),
                )

    # --- conversations -------------------------------------------------------
    def create_conversation(self, conversation_id: str, repo_id: str, title: str) -> Conversation:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO conversations (id, repo_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (conversation_id, repo_id, title, now, now),
            )
        return Conversation(conversation_id, repo_id, title, now, now)

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
        return self._to_conversation(row) if row else None

    def list_conversations(self, repo_id: str) -> list[Conversation]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM conversations WHERE repo_id=? ORDER BY updated_at DESC", (repo_id,)
            ).fetchall()
        return [self._to_conversation(row) for row in rows]

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
        return cur.rowcount > 0

    def add_message(
        self,
        conversation_id: str,
        role: MessageRole,
        content: str,
        meta: dict[str, Any] | None = None,
    ) -> Message:
        with self._connect() as conn:
            return self._insert_message(conn, conversation_id, role, content, meta or {})

    def save_retry(
        self, conversation_id: str, retry_from: int, content: str, meta: dict[str, Any]
    ) -> Message | None:
        """Save a retry only if the conversation still ends at the message it started from."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute(
                "SELECT id, role FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if last is None or last["id"] != retry_from:
                return None
            message = self._insert_message(conn, conversation_id, "assistant", content, meta)
            if last["role"] == "assistant":
                conn.execute("DELETE FROM messages WHERE id=?", (retry_from,))
            return message

    def _insert_message(
        self,
        conn: sqlite3.Connection,
        conversation_id: str,
        role: MessageRole,
        content: str,
        meta: dict[str, Any],
    ) -> Message:
        now = _now()
        cur = conn.execute(
            "INSERT INTO messages (conversation_id, role, content, meta, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (conversation_id, role, content, json.dumps(meta), now),
        )
        conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))
        return Message(int(cur.lastrowid or 0), conversation_id, role, content, meta, now)

    def list_messages(self, conversation_id: str) -> list[Message]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,)
            ).fetchall()
        return [
            Message(
                id=row["id"],
                conversation_id=row["conversation_id"],
                role=row["role"],
                content=row["content"],
                meta=json.loads(row["meta"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def search_conversations(self, repo_id: str, text: str) -> list[Conversation]:
        """Conversations whose title or any message contains ``text`` (case-insensitive)."""
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM conversations c WHERE c.repo_id=? AND (c.title LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id "
                "AND m.content LIKE ? ESCAPE '\\')) ORDER BY c.updated_at DESC",
                (repo_id, pattern, pattern),
            ).fetchall()
        return [self._to_conversation(row) for row in rows]

    def rename_conversation(self, conversation_id: str, title: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE conversations SET title=? WHERE id=?", (title, conversation_id)
            )
        return cur.rowcount > 0

    def get_message(self, message_id: int) -> Message | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            return None
        return Message(
            id=row["id"],
            conversation_id=row["conversation_id"],
            role=row["role"],
            content=row["content"],
            meta=json.loads(row["meta"]),
            created_at=row["created_at"],
        )

    def update_message_meta(self, message_id: int, updates: dict[str, Any]) -> Message | None:
        """Merge ``updates`` into a message's metadata (a ``None`` value removes the key)."""
        message = self.get_message(message_id)
        if message is None:
            return None
        meta = {**message.meta, **updates}
        meta = {k: v for k, v in meta.items() if v is not None}
        with self._connect() as conn:
            conn.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps(meta), message_id))
        message.meta = meta
        return message

    def delete_message(self, message_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM messages WHERE id=?", (message_id,))
        return cur.rowcount > 0

    # --- files ---------------------------------------------------------------
    # --- LLM usage ---------------------------------------------------------------------------

    def record_usage(self, backend: str, model: str, purpose: str, usage: dict[str, int]) -> None:
        """Add one question's (or drift run's) token counts to today's tally."""
        if not usage.get("calls"):
            return
        now = datetime.now(UTC)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO llm_usage (day, created_at, backend, model, purpose, prompt_tokens, "
                "cached_tokens, completion_tokens, calls) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now.date().isoformat(),
                    now.isoformat(),
                    backend,
                    model,
                    purpose,
                    usage.get("prompt_tokens", 0),
                    usage.get("cached_tokens", 0),
                    usage.get("completion_tokens", 0),
                    usage.get("calls", 0),
                ),
            )

    def usage_by_model(self, day: str | None = None) -> list[dict[str, Any]]:
        """Token totals per backend and model for ``day`` (UTC, default today)."""
        day = day or datetime.now(UTC).date().isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT backend, model, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(cached_tokens) AS cached_tokens, SUM(completion_tokens) AS completion_tokens,"
                " SUM(calls) AS calls FROM llm_usage WHERE day=? GROUP BY backend, model "
                "ORDER BY backend, model",
                (day,),
            ).fetchall()
        return [dict(row) for row in rows]

    def billed_tokens_today(self) -> int:
        """Tokens spent today that count against provider limits (cached prompt excluded)."""
        return sum(
            r["prompt_tokens"] + r["completion_tokens"] - r["cached_tokens"]
            for r in self.usage_by_model()
        )

    def upsert_file(
        self, repo_id: str, path: str, language: str, num_chunks: int, content_hash: str
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO files (repo_id, path, language, num_chunks, content_hash)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, path) DO UPDATE SET
                    language=excluded.language,
                    num_chunks=excluded.num_chunks,
                    content_hash=excluded.content_hash
                """,
                (repo_id, path, language, num_chunks, content_hash),
            )

    def upsert_files(self, repo_id: str, files: list[tuple[str, str, int, str]]) -> None:
        """Record many ``(path, language, num_chunks, content_hash)`` rows at once."""
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO files (repo_id, path, language, num_chunks, content_hash)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, path) DO UPDATE SET
                    language=excluded.language,
                    num_chunks=excluded.num_chunks,
                    content_hash=excluded.content_hash
                """,
                [(repo_id, *f) for f in files],
            )

    def delete_files(self, repo_id: str, paths: list[str]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM files WHERE repo_id=? AND path=?", [(repo_id, p) for p in paths]
            )

    def clear_files(self, repo_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM files WHERE repo_id=?", (repo_id,))

    def list_files(self, repo_id: str) -> list[FileRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM files WHERE repo_id=? ORDER BY path", (repo_id,)
            ).fetchall()
        return [
            FileRecord(
                repo_id=row["repo_id"],
                path=row["path"],
                language=row["language"],
                num_chunks=row["num_chunks"],
                content_hash=row["content_hash"],
            )
            for row in rows
        ]

    def _relocated(self, source: str) -> str:
        """A clone or snapshot Glowfin made, at its place in this data folder.

        Their full paths are stored, so after the data folder moves (or is restored elsewhere)
        they would point at the old place; the copy under this folder is used instead.
        """
        path = Path(source)
        if len(path.parts) < 2 or path.parts[-2] not in ("clones", "snapshots"):
            return source
        moved = self.db_path.parent / path.parts[-2] / path.name
        if moved != path and not path.exists() and moved.is_dir():
            return str(moved)
        return source

    def _to_repo(self, row: sqlite3.Row) -> RepoRecord:
        return RepoRecord(
            id=row["id"],
            name=row["name"],
            source=self._relocated(row["source"]),
            status=row["status"],
            head_sha=row["head_sha"],
            num_files=row["num_files"],
            num_chunks=row["num_chunks"],
            languages=json.loads(row["languages"]),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            index_version=row["index_version"],
            embedder=row["embedder"],
            index_settings=row["index_settings"],
            vectors_pending=row["vectors_pending"],
            vectors_total=row["vectors_total"],
        )

    @staticmethod
    def _to_conversation(row: sqlite3.Row) -> Conversation:
        return Conversation(
            id=row["id"],
            repo_id=row["repo_id"],
            title=row["title"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
