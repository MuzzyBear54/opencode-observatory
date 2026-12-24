"""The Observatory's own SQLite index.

This database is **separate** from the OpenCode source database and is written
only by :mod:`opencode_observatory.ingest`.  Analytics read from here; they
never re-open the source.

The index stores normalized structural metadata (see :mod:`model`).  Message
text is never written.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .model import (
    NormalizedDatabase,
    NormalizedMessage,
    NormalizedProject,
    NormalizedSession,
    NormalizedToolCall,
    TokenUsage,
    as_cost,
    as_int,
    model_key_from,
)
from .timeutil import to_ms

__all__ = [
    "DEFAULT_STORE_PATH",
    "Store",
    "StoreError",
    "StoreNotFound",
    "PathCollisionError",
    "assert_safe_destination",
    "paths_alias",
    "ensure_store",
    "resolve_store_path",
]

STORE_SCHEMA_VERSION = 1

DEFAULT_STORE_PATH = Path.home() / ".local" / "share" / "opencode-observatory" / "observatory.db"


class StoreError(RuntimeError):
    """Base error for index-store problems."""


class StoreNotFound(StoreError):
    """Raised when the index has not been created yet."""


class PathCollisionError(StoreError):
    """Raised when a writable destination aliases a protected database path."""


def _resolved_path(path: os.PathLike) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))


def paths_alias(first: os.PathLike, second: os.PathLike) -> bool:
    """Whether two paths resolve to the same file.

    Symlinks are resolved with ``realpath``.  Existing files are additionally
    compared by device/inode so hard links are detected even though their
    paths differ.
    """
    try:
        resolved_first = _resolved_path(first)
        resolved_second = _resolved_path(second)
    except (OSError, ValueError):
        return False
    if os.path.normcase(resolved_first) == os.path.normcase(resolved_second):
        return True
    try:
        first_stat = os.stat(resolved_first)
        second_stat = os.stat(resolved_second)
    except OSError:
        return False
    return (first_stat.st_dev, first_stat.st_ino) == (second_stat.st_dev, second_stat.st_ino)


def assert_safe_destination(
    destination: os.PathLike,
    protected_paths: Sequence[Optional[os.PathLike]],
    purpose: str = "destination",
) -> None:
    """Refuse a writable destination that aliases a protected database.

    Must be called **before** opening the destination for writing, creating
    parent directories, or truncating a file.
    """
    for protected in protected_paths:
        if protected is None:
            continue
        if paths_alias(destination, protected):
            raise PathCollisionError(
                "%s %r aliases protected database %r; refusing to open it for writing"
                % (purpose, str(destination), str(protected))
            )


def resolve_store_path(path: Optional[os.PathLike] = None) -> Path:
    if path is not None:
        candidate = Path(path).expanduser()
    else:
        override = os.environ.get("OPENCODE_OBSERVATORY_STORE")
        candidate = Path(override).expanduser() if override else DEFAULT_STORE_PATH
    return Path(os.path.abspath(str(candidate)))


SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        name TEXT,
        worktree TEXT,
        vcs TEXT,
        time_created INTEGER,
        time_updated INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        parent_id TEXT,
        workspace_id TEXT,
        title TEXT,
        directory TEXT,
        agent TEXT,
        model_provider TEXT,
        model_id TEXT,
        model_variant TEXT,
        time_created INTEGER,
        time_updated INTEGER,
        time_archived INTEGER,
        recorded_cost REAL,
        recorded_tokens_input INTEGER NOT NULL DEFAULT 0,
        recorded_tokens_output INTEGER NOT NULL DEFAULT 0,
        recorded_tokens_reasoning INTEGER NOT NULL DEFAULT 0,
        recorded_tokens_cache_read INTEGER NOT NULL DEFAULT 0,
        recorded_tokens_cache_write INTEGER NOT NULL DEFAULT 0,
        summary_files INTEGER,
        summary_additions INTEGER,
        summary_deletions INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        seq INTEGER,
        role TEXT NOT NULL,
        agent TEXT,
        model_provider TEXT,
        model_id TEXT,
        model_variant TEXT,
        time_created INTEGER,
        time_streamed INTEGER,
        time_completed INTEGER,
        cost REAL,
        tokens_input INTEGER NOT NULL DEFAULT 0,
        tokens_output INTEGER NOT NULL DEFAULT 0,
        tokens_reasoning INTEGER NOT NULL DEFAULT 0,
        tokens_cache_read INTEGER NOT NULL DEFAULT 0,
        tokens_cache_write INTEGER NOT NULL DEFAULT 0,
        finish TEXT,
        tool_call_count INTEGER NOT NULL DEFAULT 0,
        subagent_call_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        name TEXT NOT NULL,
        status TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at_ms INTEGER,
        finished_at_ms INTEGER,
        source_path TEXT,
        schema_version TEXT,
        status TEXT,
        sessions INTEGER,
        messages INTEGER,
        projects INTEGER,
        tool_calls INTEGER,
        fingerprint_digest TEXT,
        detail TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions(time_created)",
    "CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(time_created)",
    "CREATE INDEX IF NOT EXISTS idx_messages_model ON messages(model_provider, model_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_agent ON messages(agent)",
    "CREATE INDEX IF NOT EXISTS idx_tool_calls_message ON tool_calls(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_tool_calls_session ON tool_calls(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_tool_calls_name ON tool_calls(name)",
)

_META_SOURCE_PATH = "source_path"
_META_SOURCE_SCHEMA = "source_schema"
_META_FINGERPRINT = "source_fingerprint"
_META_FINGERPRINT_DIGEST = "source_fingerprint_digest"
_META_LAST_INGEST_AT = "last_ingest_at_ms"
_META_LAST_INGEST_STATUS = "last_ingest_status"
_META_STORE_SCHEMA = "store_schema_version"
_META_SCHEMA_CREATED = "store_created_at_ms"


class Store:
    """Handle for the Observatory index database."""

    def __init__(
        self,
        path: Optional[os.PathLike] = None,
        create: bool = True,
        protect_paths: Sequence[Optional[os.PathLike]] = (),
    ) -> None:
        self.path = resolve_store_path(path)
        if create:
            # Guard before mkdir/open: a writable index must never alias a
            # protected database (notably the read-only OpenCode source).
            assert_safe_destination(self.path, tuple(protect_paths), purpose="observatory index")
        self._connection: Optional[sqlite3.Connection] = None
        self._create = create
        self._connection = self._connect()
        if create:
            self._ensure_schema()

    # --------------------------------------------------------------- lifecycle
    def _connect(self) -> sqlite3.Connection:
        if not self._create and not self.path.is_file():
            raise StoreNotFound(
                "observatory index not found: %s\nRun: python -m opencode_observatory ingest"
                % (self.path,)
            )
        if self._create:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StoreError("cannot create store directory %s: %s" % (self.path.parent, exc))
            uri = "file:%s" % (_uri_path(str(self.path)),)
        else:
            uri = "file:%s?mode=ro" % (_uri_path(str(self.path)),)
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=10.0)
        except sqlite3.Error as exc:
            raise StoreError("cannot open observatory store %s: %s" % (self.path, exc)) from exc
        connection.row_factory = sqlite3.Row
        if self._create:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            # Zero deleted/updated content so removed titles cannot linger in
            # free pages after a rebuild.
            connection.execute("PRAGMA secure_delete = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @classmethod
    def open_readonly(cls, path: Optional[os.PathLike] = None) -> "Store":
        """Open an existing index read-only for serving queries."""
        return cls(path=path, create=False)

    def _ensure_schema(self) -> None:
        assert self._connection is not None
        existing = None
        if self._table_exists("meta"):
            existing = self.get_meta("store_schema_version")
        if existing is not None and existing != str(STORE_SCHEMA_VERSION):
            # The index is a derived artifact: rebuild it rather than migrate.
            for table in ("tool_calls", "messages", "sessions", "projects", "ingest_runs", "meta"):
                self._connection.execute("DROP TABLE IF EXISTS %s" % (table,))
        with self._connection:
            for statement in SCHEMA_STATEMENTS:
                self._connection.execute(statement)
        if self.get_meta("store_schema_version") is None:
            from .timeutil import now_ms

            self.set_meta("store_schema_version", str(STORE_SCHEMA_VERSION))
            self.set_meta("store_created_at_ms", str(now_ms()))

    def _table_exists(self, name: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise StoreError("store connection is closed")
        return self._connection

    # --------------------------------------------------------------------- meta
    def get_meta(self, key: str) -> Optional[str]:
        row = self.connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row["value"]

    def set_meta(self, key: str, value: Optional[str]) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def meta(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        with self.read_snapshot():
            for row in self.connection.execute("SELECT key, value FROM meta"):
                payload[str(row["key"])] = row["value"]
        return payload

    @property
    def source_fingerprint_digest(self) -> Optional[str]:
        return self.get_meta(_META_FINGERPRINT_DIGEST)

    @property
    def schema_version(self) -> str:
        return self.get_meta(_META_SOURCE_SCHEMA) or "unknown"

    def is_empty(self) -> bool:
        row = self.connection.execute("SELECT COUNT(*) AS n FROM messages").fetchone()
        return int(row["n"]) == 0

    def counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        with self.read_snapshot():
            for table in ("projects", "sessions", "messages", "tool_calls", "ingest_runs"):
                try:
                    row = self.connection.execute(
                        "SELECT COUNT(*) AS n FROM %s" % (table,)
                    ).fetchone()
                except sqlite3.Error:
                    counts[table] = 0
                else:
                    counts[table] = int(row["n"])
        return counts

    # ------------------------------------------------------------------- writes
    def replace_database(
        self, database: NormalizedDatabase, store_titles: bool = False
    ) -> Dict[str, int]:
        """Atomically replace all normalized records with ``database``."""
        connection = self.connection
        sessions = database.sessions
        messages = database.messages
        projects = database.projects
        tool_calls: List[Tuple[str, str, str, Optional[str]]] = []
        for message in messages:
            for call in message.tool_calls:
                tool_calls.append((message.id, message.session_id, call.name, call.status))

        with connection:
            connection.execute("DELETE FROM tool_calls")
            connection.execute("DELETE FROM messages")
            connection.execute("DELETE FROM sessions")
            connection.execute("DELETE FROM projects")

            connection.executemany(
                "INSERT INTO projects(id, name, worktree, vcs, time_created, time_updated) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                [
                    (
                        project.id,
                        project.name,
                        project.worktree,
                        project.vcs,
                        project.time_created,
                        project.time_updated,
                    )
                    for project in projects
                ],
            )
            connection.executemany(
                "INSERT INTO sessions("
                "id, project_id, parent_id, workspace_id, title, directory, agent, "
                "model_provider, model_id, model_variant, time_created, time_updated, time_archived, "
                "recorded_cost, recorded_tokens_input, recorded_tokens_output, "
                "recorded_tokens_reasoning, recorded_tokens_cache_read, recorded_tokens_cache_write, "
                "summary_files, summary_additions, summary_deletions) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        session.id,
                        session.project_id,
                        session.parent_id,
                        session.workspace_id,
                        session.title if store_titles else None,
                        session.directory,
                        session.agent,
                        session.model.provider,
                        session.model.model,
                        session.model.variant,
                        session.time_created,
                        session.time_updated,
                        session.time_archived,
                        session.recorded_cost,
                        session.recorded_tokens.input,
                        session.recorded_tokens.output,
                        session.recorded_tokens.reasoning,
                        session.recorded_tokens.cache_read,
                        session.recorded_tokens.cache_write,
                        session.summary_files,
                        session.summary_additions,
                        session.summary_deletions,
                    )
                    for session in sessions
                ],
            )
            connection.executemany(
                "INSERT INTO messages("
                "id, session_id, seq, role, agent, model_provider, model_id, model_variant, "
                "time_created, time_streamed, time_completed, cost, tokens_input, tokens_output, "
                "tokens_reasoning, tokens_cache_read, tokens_cache_write, finish, "
                "tool_call_count, subagent_call_count) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        message.id,
                        message.session_id,
                        message.seq,
                        message.role,
                        message.agent,
                        message.model.provider,
                        message.model.model,
                        message.model.variant,
                        message.time_created,
                        message.time_streamed,
                        message.time_completed,
                        message.cost,
                        message.tokens.input,
                        message.tokens.output,
                        message.tokens.reasoning,
                        message.tokens.cache_read,
                        message.tokens.cache_write,
                        message.finish,
                        len(message.tool_calls),
                        message.subagent_call_count,
                    )
                    for message in messages
                ],
            )
            connection.executemany(
                "INSERT INTO tool_calls(message_id, session_id, name, status) VALUES(?, ?, ?, ?)",
                tool_calls,
            )
            connection.execute("DELETE FROM meta WHERE key IN (?, ?, ?, ?, ?)", (
                _META_SOURCE_PATH,
                _META_SOURCE_SCHEMA,
                _META_FINGERPRINT,
                _META_FINGERPRINT_DIGEST,
                _META_LAST_INGEST_STATUS,
            ))
            meta_rows = [
                (_META_SOURCE_PATH, database.source_path),
                (_META_SOURCE_SCHEMA, database.schema_version),
                (_META_LAST_INGEST_STATUS, "ok"),
            ]
            fingerprinted = database.stats.get("fingerprint") if database.stats else None
            if isinstance(fingerprinted, Mapping):
                meta_rows.append((_META_FINGERPRINT, json.dumps(fingerprinted, sort_keys=True)))
                digest = fingerprinted.get("digest")
                if digest:
                    meta_rows.append((_META_FINGERPRINT_DIGEST, str(digest)))
            connection.executemany("INSERT INTO meta(key, value) VALUES(?, ?)", meta_rows)
        return {
            "projects": len(projects),
            "sessions": len(sessions),
            "messages": len(messages),
            "tool_calls": len(tool_calls),
        }

    def record_run(
        self,
        started_at_ms: int,
        finished_at_ms: int,
        source_path: str,
        schema_version: str,
        status: str,
        counts: Mapping[str, int],
        fingerprint_digest: Optional[str] = None,
        detail: Optional[str] = None,
        keep: int = 50,
    ) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO ingest_runs("
                "started_at_ms, finished_at_ms, source_path, schema_version, status, "
                "sessions, messages, projects, tool_calls, fingerprint_digest, detail) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    started_at_ms,
                    finished_at_ms,
                    source_path,
                    schema_version,
                    status,
                    int(counts.get("sessions", 0)),
                    int(counts.get("messages", 0)),
                    int(counts.get("projects", 0)),
                    int(counts.get("tool_calls", 0)),
                    fingerprint_digest,
                    detail,
                ),
            )
            self.connection.execute(
                "DELETE FROM ingest_runs WHERE id NOT IN "
                "(SELECT id FROM ingest_runs ORDER BY id DESC LIMIT ?)",
                (int(keep),),
            )

    def checkpoint(self, mode: str = "TRUNCATE") -> None:
        """Checkpoint the WAL after a rebuild (best effort)."""
        try:
            self.connection.execute("PRAGMA wal_checkpoint(%s)" % (mode,))
        except sqlite3.Error:
            pass

    def set_ingest_timestamp(self, ms: int, status: str = "ok") -> None:
        self.set_meta(_META_LAST_INGEST_AT, str(int(ms)))
        self.set_meta(_META_LAST_INGEST_STATUS, status)

    def ingest_runs(self, limit: int = 10) -> List[Dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM ingest_runs ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ readers
    def projects(self) -> List[NormalizedProject]:
        rows = self.connection.execute("SELECT * FROM projects ORDER BY id").fetchall()
        return [
            NormalizedProject(
                id=str(row["id"]),
                name=row["name"],
                worktree=row["worktree"],
                vcs=row["vcs"],
                time_created=to_ms(row["time_created"]),
                time_updated=to_ms(row["time_updated"]),
            )
            for row in rows
        ]

    def sessions(self, project_id: Optional[str] = None) -> List[NormalizedSession]:
        if project_id is None:
            rows = self.connection.execute("SELECT * FROM sessions ORDER BY time_created, id").fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM sessions WHERE project_id = ? ORDER BY time_created, id",
                (project_id,),
            ).fetchall()
        return [_session_from_row(row) for row in rows]

    def session(self, session_id: str) -> Optional[NormalizedSession]:
        row = self.connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return None if row is None else _session_from_row(row)

    def messages(self, session_id: Optional[str] = None) -> List[NormalizedMessage]:
        if session_id is None:
            rows = self.connection.execute(
                "SELECT * FROM messages ORDER BY time_created, seq, id"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY time_created, seq, id",
                (session_id,),
            ).fetchall()
        calls = self._tool_calls_by_message(session_id)
        return [_message_from_row(row, calls.get(str(row["id"]), ())) for row in rows]

    def children_of(self, session_id: str) -> List[NormalizedSession]:
        rows = self.connection.execute(
            "SELECT * FROM sessions WHERE parent_id = ? ORDER BY time_created, id", (session_id,)
        ).fetchall()
        return [_session_from_row(row) for row in rows]

    def tool_calls(self) -> List[Dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT message_id, session_id, name, status FROM tool_calls"
        ).fetchall()
        return [dict(row) for row in rows]

    def _tool_calls_by_message(
        self, session_id: Optional[str] = None
    ) -> Dict[str, Tuple[NormalizedToolCall, ...]]:
        if session_id is None:
            rows = self.connection.execute(
                "SELECT message_id, name, status FROM tool_calls ORDER BY id"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT message_id, name, status FROM tool_calls WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
        grouped: Dict[str, List[NormalizedToolCall]] = {}
        for row in rows:
            grouped.setdefault(str(row["message_id"]), []).append(
                NormalizedToolCall(name=str(row["name"]), status=row["status"])
            )
        return {key: tuple(value) for key, value in grouped.items()}

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Hold one SQLite read transaction for a multi-query snapshot.

        A deferred read transaction pins the WAL snapshot at the first read, so
        a concurrent ingest commit cannot produce a torn (mixed-generation)
        view across projects/sessions/messages.
        """
        connection = self.connection
        if connection.in_transaction:
            yield
            return
        connection.execute("BEGIN")
        try:
            yield
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")

    def load_database(self) -> NormalizedDatabase:
        """Rehydrate the normalized snapshot stored in the index.

        All reads are performed inside one read transaction so the returned
        projects, sessions and messages belong to the same index generation.
        """
        with self.read_snapshot():
            projects = self.projects()
            sessions = self.sessions()
            messages = self.messages()
            meta = self.meta()
        return NormalizedDatabase(
            schema_version=meta.get(_META_SOURCE_SCHEMA) or "unknown",
            source_path=meta.get(_META_SOURCE_PATH),
            projects=tuple(projects),
            sessions=tuple(sessions),
            messages=tuple(messages),
            stats={
                "projects": len(projects),
                "sessions": len(sessions),
                "messages": len(messages),
                "tool_calls": sum(len(message.tool_calls) for message in messages),
            },
        )

    def summary_counts(self) -> Dict[str, int]:
        counts = self.counts()
        tokens = TokenUsage()
        for row in self.connection.execute(
            "SELECT tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
            "tokens_cache_write FROM messages"
        ):
            tokens = tokens + TokenUsage(
                input=int(row["tokens_input"] or 0),
                output=int(row["tokens_output"] or 0),
                reasoning=int(row["tokens_reasoning"] or 0),
                cache_read=int(row["tokens_cache_read"] or 0),
                cache_write=int(row["tokens_cache_write"] or 0),
            )
        counts["tokens_total"] = tokens.total
        return counts


def ensure_store(path: Optional[os.PathLike] = None) -> Path:
    """Return the store path, raising :class:`StoreNotFound` if it is missing."""
    resolved = resolve_store_path(path)
    if not resolved.is_file():
        raise StoreNotFound(
            "observatory index not found: %s\nRun: python -m opencode_observatory ingest"
            % (resolved,)
        )
    return resolved


def _session_from_row(row: sqlite3.Row) -> NormalizedSession:
    return NormalizedSession(
        id=str(row["id"]),
        project_id=row["project_id"],
        parent_id=row["parent_id"],
        workspace_id=row["workspace_id"],
        title=row["title"],
        directory=row["directory"],
        agent=row["agent"],
        model=model_key_from(
            {
                "providerID": row["model_provider"],
                "id": row["model_id"],
                "variant": row["model_variant"],
            }
        ),
        time_created=to_ms(row["time_created"]),
        time_updated=to_ms(row["time_updated"]),
        time_archived=to_ms(row["time_archived"]),
        recorded_cost=as_cost(row["recorded_cost"]),
        recorded_tokens=TokenUsage(
            input=as_int(row["recorded_tokens_input"]),
            output=as_int(row["recorded_tokens_output"]),
            reasoning=as_int(row["recorded_tokens_reasoning"]),
            cache_read=as_int(row["recorded_tokens_cache_read"]),
            cache_write=as_int(row["recorded_tokens_cache_write"]),
        ),
        summary_files=row["summary_files"],
        summary_additions=row["summary_additions"],
        summary_deletions=row["summary_deletions"],
    )


def _message_from_row(
    row: sqlite3.Row, tool_calls: Sequence[NormalizedToolCall]
) -> NormalizedMessage:
    return NormalizedMessage(
        id=str(row["id"]),
        session_id=str(row["session_id"]),
        seq=row["seq"],
        role=str(row["role"]),
        agent=row["agent"],
        model=model_key_from(
            {
                "providerID": row["model_provider"],
                "id": row["model_id"],
                "variant": row["model_variant"],
            }
        ),
        time_created=to_ms(row["time_created"]),
        time_streamed=to_ms(row["time_streamed"]),
        time_completed=to_ms(row["time_completed"]),
        cost=as_cost(row["cost"]),
        tokens=TokenUsage(
            input=as_int(row["tokens_input"]),
            output=as_int(row["tokens_output"]),
            reasoning=as_int(row["tokens_reasoning"]),
            cache_read=as_int(row["tokens_cache_read"]),
            cache_write=as_int(row["tokens_cache_write"]),
        ),
        tool_calls=tuple(tool_calls),
        finish=row["finish"],
    )


def _uri_path(path: str) -> str:
    return path.replace("%", "%25").replace("?", "%3F").replace("#", "%23")
