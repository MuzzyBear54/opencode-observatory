"""Read-only adapter for the OpenCode SQLite database.

Design rules enforced here:

* The source database is opened with ``mode=ro`` URI flags.  We never issue a
  write statement, never enable WAL checkpoints and never copy the file.
* Only whitelisted columns are selected.  Sensitive columns (``metadata``,
  ``share_url``, ``permission``, ``revert``, ``summary_diffs``) are not read.
* ``session_message.data`` is a JSON blob; it is parsed only to extract the
  structural keys required for accounting (agent, model, cost, time, tokens,
  content item types/tool names).  Text, reasoning bodies and tool payloads are
  discarded immediately and never stored or logged.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..model import (
    SCHEMA_V1,
    SCHEMA_V2,
    NormalizedDatabase,
    NormalizedMessage,
    NormalizedProject,
    NormalizedSession,
    NormalizedToolCall,
    TokenUsage,
    as_cost,
    as_int,
    model_key_from,
    model_key_from_column,
    parse_json_object,
)
from ..timeutil import to_ms

__all__ = [
    "DEFAULT_SOURCE_DB",
    "SourceDatabaseError",
    "SchemaInfo",
    "SqliteStorage",
    "open_readonly",
    "resolve_source_path",
]


def _default_source_path() -> Path:
    override = os.environ.get("OPENCODE_DB") or os.environ.get("OPENCODE_OBSERVATORY_DB")
    if override:
        return Path(override).expanduser()
    return Path("~/.local/share/opencode/opencode.db").expanduser()


DEFAULT_SOURCE_DB = _default_source_path()


class SourceDatabaseError(RuntimeError):
    """Raised when the OpenCode source database cannot be read."""


@dataclass(frozen=True)
class SchemaInfo:
    """Result of introspecting the source database."""

    schema_version: str  # "v1", "v2" or "unknown"
    tables: Tuple[str, ...]
    session_table: Optional[str] = None
    message_table: Optional[str] = None
    project_table: Optional[str] = None
    counts: Dict[str, int] = field(default_factory=dict)
    warnings: Tuple[str, ...] = ()

    @property
    def is_supported(self) -> bool:
        return self.schema_version in (SCHEMA_V1, SCHEMA_V2)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tables": list(self.tables),
            "session_table": self.session_table,
            "message_table": self.message_table,
            "project_table": self.project_table,
            "counts": dict(self.counts),
            "warnings": list(self.warnings),
            "supported": self.is_supported,
        }


def resolve_source_path(path: Optional[os.PathLike] = None) -> Path:
    """Return the absolute source database path (without touching the file)."""
    candidate = Path(path).expanduser() if path is not None else DEFAULT_SOURCE_DB
    return Path(os.path.abspath(str(candidate)))


def open_readonly(path: os.PathLike) -> sqlite3.Connection:
    """Open a SQLite database strictly read-only.

    Raises:
        SourceDatabaseError: if the file does not exist or cannot be opened.
    """
    source = Path(path)
    if not source.exists():
        raise SourceDatabaseError(
            "source database not found: %s (expected the OpenCode SQLite file)" % (source,)
        )
    if not source.is_file():
        raise SourceDatabaseError("source path is not a file: %s" % (source,))
    uri = "file:%s?mode=ro" % (_uri_path(str(source)),)
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:  # pragma: no cover - environment dependent
        raise SourceDatabaseError("cannot open source database read-only: %s" % (exc,)) from exc
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = 1")
    except sqlite3.Error as exc:  # pragma: no cover
        connection.close()
        raise SourceDatabaseError("source database rejected read-only setup: %s" % (exc,)) from exc
    return connection


def _uri_path(path: str) -> str:
    """Percent-encode the characters that are special in SQLite URIs."""
    escaped = path.replace("%", "%25").replace("?", "%3F").replace("#", "%23")
    return escaped


class SqliteStorage:
    """Load a normalized snapshot from the OpenCode SQLite database."""

    def __init__(self, path: Optional[os.PathLike] = None, read_titles: bool = False) -> None:
        self.path = resolve_source_path(path)
        # Titles are free text and may contain prompt-derived content.  The
        # column is not even SELECTed unless title storage is opted in.
        self.read_titles = bool(read_titles)

    # ------------------------------------------------------------------ basics
    def exists(self) -> bool:
        return self.path.is_file()

    def connect(self) -> sqlite3.Connection:
        return open_readonly(self.path)

    def table_names(self, connection: sqlite3.Connection) -> Tuple[str, ...]:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') ORDER BY name"
        ).fetchall()
        return tuple(str(row["name"]) for row in rows)

    def columns(self, connection: sqlite3.Connection, table: str) -> Tuple[str, ...]:
        try:
            rows = connection.execute('PRAGMA table_info("%s")' % (table.replace('"', '""'),)).fetchall()
        except sqlite3.Error:
            return ()
        return tuple(str(row["name"]) for row in rows)

    # -------------------------------------------------------------- inspection
    def inspect(self) -> SchemaInfo:
        """Detect the schema version and report row counts."""
        try:
            connection = self.connect()
        except SourceDatabaseError:
            raise
        except sqlite3.Error as exc:  # pragma: no cover
            raise SourceDatabaseError("cannot inspect source database: %s" % (exc,)) from exc
        try:
            tables = self.table_names(connection)
            warnings: List[str] = []
            session_table: Optional[str] = None
            message_table: Optional[str] = None
            project_table: Optional[str] = None

            if "session_v2" in tables:
                schema_version = SCHEMA_V2
                session_table = "session_v2"
            elif "session" in tables:
                schema_version = SCHEMA_V1
                session_table = "session"
            else:
                schema_version = "unknown"
                warnings.append("no session table found (looked for session_v2 and session)")

            if session_table is not None:
                if "session_message" in tables:
                    message_table = "session_message"
                elif "message" in tables:
                    message_table = "message"
                if message_table is None:
                    warnings.append("no message table found (looked for session_message and message)")
            if "project" in tables:
                project_table = "project"

            counts: Dict[str, int] = {}
            for label, table in (
                ("sessions", session_table),
                ("messages", message_table),
                ("projects", project_table),
            ):
                if table is None:
                    counts[label] = 0
                    continue
                try:
                    counts[label] = int(
                        connection.execute('SELECT COUNT(*) FROM "%s"' % (table,)).fetchone()[0]
                    )
                except sqlite3.Error as exc:
                    warnings.append("count failed for %s: %s" % (table, exc))
                    counts[label] = 0

            return SchemaInfo(
                schema_version=schema_version,
                tables=tables,
                session_table=session_table,
                message_table=message_table,
                project_table=project_table,
                counts=counts,
                warnings=tuple(warnings),
            )
        except sqlite3.Error as exc:
            raise SourceDatabaseError(
                "cannot inspect source database %s: %s" % (self.path, exc)
            ) from exc
        finally:
            connection.close()

    def fingerprint(self) -> Dict[str, Any]:
        """Cheap change-detection fingerprint of the source database.

        Combines file stat data (main DB plus WAL sidecars) with row counts and
        the newest ``time_updated`` values.  The returned dict contains both a
        human-readable summary and a ``digest`` suitable for equality checks.
        """
        if not self.path.exists():
            raise SourceDatabaseError("source database not found: %s" % (self.path,))
        stat = self.path.stat()
        payload: Dict[str, Any] = {
            "path": str(self.path),
            "size": int(stat.st_size),
            "mtime_ns": int(stat.st_mtime_ns),
        }
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            try:
                side = sidecar.stat()
            except OSError:
                payload["%s_size" % suffix.strip("-")] = 0
                payload["%s_mtime_ns" % suffix.strip("-")] = 0
            else:
                payload["%s_size" % suffix.strip("-")] = int(side.st_size)
                payload["%s_mtime_ns" % suffix.strip("-")] = int(side.st_mtime_ns)

        info = self.inspect()
        payload["schema"] = info.schema_version
        payload["sessions"] = info.counts.get("sessions", 0)
        payload["messages"] = info.counts.get("messages", 0)
        payload["projects"] = info.counts.get("projects", 0)

        try:
            connection = self.connect()
        except SourceDatabaseError:
            connection = None
        if connection is not None:
            try:
                payload["max_session_updated"] = _max_column(
                    connection, info.session_table, ("time_updated", "timeUpdated")
                )
                payload["max_message_updated"] = _max_column(
                    connection, info.message_table, ("time_updated", "timeUpdated")
                )
            finally:
                connection.close()

        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        payload["digest"] = digest
        return payload

    # ----------------------------------------------------------------- loading
    def load(self) -> NormalizedDatabase:
        """Read the whole source database into normalized records.

        All table reads run inside one explicit read transaction so a live
        source cannot yield a mixed-generation snapshot.
        """
        connection = self.connect()
        try:
            with _source_read_transaction(connection):
                tables = self.table_names(connection)
                if "session_v2" in tables:
                    return self._load_v2(connection, tables)
                if "session" in tables:
                    return self._load_v1(connection, tables)
                raise SourceDatabaseError(
                    "unsupported database: no session_v2 or session table in %s" % (self.path,)
                )
        except sqlite3.Error as exc:
            raise SourceDatabaseError("failed reading source database: %s" % (exc,)) from exc
        finally:
            connection.close()

    # --------------------------------------------------------------------- V2
    def _load_v2(self, connection: sqlite3.Connection, tables: Sequence[str]) -> NormalizedDatabase:
        warnings: List[str] = []
        projects = self._load_projects(connection, tables, warnings)
        sessions = self._load_sessions_v2(connection, warnings)
        messages = self._load_messages_v2(connection, warnings)
        return NormalizedDatabase(
            schema_version=SCHEMA_V2,
            source_path=str(self.path),
            projects=tuple(projects),
            sessions=tuple(sessions),
            messages=tuple(messages),
            warnings=tuple(warnings),
            stats={
                "projects": len(projects),
                "sessions": len(sessions),
                "messages": len(messages),
                "tool_calls": sum(len(message.tool_calls) for message in messages),
            },
        )

    def _load_projects(
        self,
        connection: sqlite3.Connection,
        tables: Sequence[str],
        warnings: List[str],
    ) -> List[NormalizedProject]:
        if "project" not in tables:
            warnings.append("project table missing; project metadata unavailable")
            return []
        columns = set(self.columns(connection, "project"))
        wanted = ["id", "name", "worktree", "vcs", "time_created", "time_updated"]
        selected = [column for column in wanted if column in columns]
        if "id" not in selected:
            warnings.append("project table has no id column; skipping projects")
            return []
        rows = connection.execute(
            'SELECT %s FROM "project"' % (", ".join('"%s"' % (c,) for c in selected),)
        ).fetchall()
        projects: List[NormalizedProject] = []
        for row in rows:
            record = dict(row)
            projects.append(
                NormalizedProject(
                    id=str(record.get("id")),
                    name=_text(record.get("name")),
                    worktree=_text(record.get("worktree")),
                    vcs=_text(record.get("vcs")),
                    time_created=to_ms(record.get("time_created")),
                    time_updated=to_ms(record.get("time_updated")),
                )
            )
        return projects

    def _load_sessions_v2(
        self, connection: sqlite3.Connection, warnings: List[str]
    ) -> List[NormalizedSession]:
        columns = set(self.columns(connection, "session_v2"))
        if "id" not in columns:
            warnings.append("session_v2 has no id column; no sessions loaded")
            return []
        wanted = [
            "id",
            "project_id",
            "workspace_id",
            "parent_id",
            "directory",
            "agent",
            "model",
            "cost",
            "tokens_input",
            "tokens_output",
            "tokens_reasoning",
            "tokens_cache_read",
            "tokens_cache_write",
            "summary_files",
            "summary_additions",
            "summary_deletions",
            "time_created",
            "time_updated",
            "time_archived",
        ]
        if self.read_titles:
            wanted.append("title")
        selected = [column for column in wanted if column in columns]
        rows = connection.execute(
            'SELECT %s FROM "session_v2"' % (", ".join('"%s"' % (c,) for c in selected),)
        ).fetchall()
        sessions: List[NormalizedSession] = []
        for row in rows:
            record = dict(row)
            sessions.append(
                NormalizedSession(
                    id=str(record.get("id")),
                    project_id=_text(record.get("project_id")),
                    parent_id=_text(record.get("parent_id")) or None,
                    workspace_id=_text(record.get("workspace_id")),
                    title=(_text(record.get("title")) or None) if self.read_titles else None,
                    directory=_text(record.get("directory")),
                    agent=_text(record.get("agent")),
                    model=model_key_from_column(record.get("model")),
                    time_created=to_ms(record.get("time_created")),
                    time_updated=to_ms(record.get("time_updated")),
                    time_archived=to_ms(record.get("time_archived")),
                    recorded_cost=as_cost(record.get("cost")),
                    recorded_tokens=TokenUsage(
                        input=as_int(record.get("tokens_input")),
                        output=as_int(record.get("tokens_output")),
                        reasoning=as_int(record.get("tokens_reasoning")),
                        cache_read=as_int(record.get("tokens_cache_read")),
                        cache_write=as_int(record.get("tokens_cache_write")),
                    ),
                    summary_files=_opt_int(record.get("summary_files")),
                    summary_additions=_opt_int(record.get("summary_additions")),
                    summary_deletions=_opt_int(record.get("summary_deletions")),
                )
            )
        return sessions

    def _load_messages_v2(
        self, connection: sqlite3.Connection, warnings: List[str]
    ) -> List[NormalizedMessage]:
        columns = set(self.columns(connection, "session_message"))
        if "id" not in columns or "data" not in columns:
            warnings.append("session_message is missing id/data columns; no messages loaded")
            return []
        wanted = ["id", "session_id", "type", "seq", "time_created", "time_updated", "data"]
        selected = [column for column in wanted if column in columns]
        rows = connection.execute(
            'SELECT %s FROM "session_message" ORDER BY session_id, seq, time_created'
            % (", ".join('"%s"' % (c,) for c in selected),)
        ).fetchall()
        messages: List[NormalizedMessage] = []
        skipped = 0
        for row in rows:
            record = dict(row)
            data = parse_json_object(record.get("data"))
            if data is None:
                skipped += 1
                continue
            message = _message_from_json(
                message_id=str(record.get("id")),
                session_id=str(record.get("session_id") or ""),
                role=_text(record.get("type")) or "assistant",
                seq=_opt_int(record.get("seq")),
                fallback_created=to_ms(record.get("time_created")),
                data=data,
            )
            if message is None:
                skipped += 1
                continue
            messages.append(message)
        if skipped:
            warnings.append("%d message rows had no parsable JSON data" % (skipped,))
        return messages

    # --------------------------------------------------------------------- V1
    def _load_v1(self, connection: sqlite3.Connection, tables: Sequence[str]) -> NormalizedDatabase:
        """Minimal legacy (V1) reader kept for compatibility.

        V1 tables are empty in current installations, so this path is tolerant:
        missing tables/columns degrade to empty results with warnings instead of
        failing the whole ingest.
        """
        warnings: List[str] = ["legacy v1 schema detected; v2 is the primary path"]
        projects = self._load_projects(connection, tables, warnings)

        session_columns = set(self.columns(connection, "session"))
        wanted = [
            "id",
            "projectID",
            "parentID",
            "directory",
            "agent",
            "model",
            "cost",
            "time_created",
            "time_updated",
        ]
        if self.read_titles:
            wanted.append("title")
        selected = [column for column in wanted if column in session_columns]
        sessions: List[NormalizedSession] = []
        if "id" in selected:
            rows = connection.execute(
                'SELECT %s FROM "session"' % (", ".join('"%s"' % (c,) for c in selected),)
            ).fetchall()
            for row in rows:
                record = dict(row)
                sessions.append(
                    NormalizedSession(
                        id=str(record.get("id")),
                        project_id=_text(record.get("projectID")) or None,
                        parent_id=_text(record.get("parentID")) or None,
                        title=(_text(record.get("title")) or None) if self.read_titles else None,
                        directory=_text(record.get("directory")),
                        agent=_text(record.get("agent")),
                        model=model_key_from_column(record.get("model")),
                        time_created=to_ms(record.get("time_created")),
                        time_updated=to_ms(record.get("time_updated")),
                        recorded_cost=as_cost(record.get("cost")),
                    )
                )
        else:
            warnings.append("v1 session table has no id column; no sessions loaded")

        messages: List[NormalizedMessage] = []
        message_columns = set(self.columns(connection, "message"))
        if "id" in message_columns and "data" in message_columns:
            wanted_messages = ["id", "sessionID", "time_created", "data"]
            selected_messages = [c for c in wanted_messages if c in message_columns]
            rows = connection.execute(
                'SELECT %s FROM "message"' % (", ".join('"%s"' % (c,) for c in selected_messages),)
            ).fetchall()
            for row in rows:
                record = dict(row)
                data = parse_json_object(record.get("data"))
                if data is None:
                    continue
                message = _message_from_json(
                    message_id=str(record.get("id")),
                    session_id=str(record.get("sessionID") or ""),
                    role=_text(data.get("role")) or "assistant",
                    seq=None,
                    fallback_created=to_ms(record.get("time_created")),
                    data=data,
                )
                if message is not None:
                    messages.append(message)
        else:
            warnings.append("v1 message table unavailable; no messages loaded")

        if "part" in tables and messages:
            tool_map = _load_v1_tool_calls(connection, warnings)
            if tool_map:
                merged: List[NormalizedMessage] = []
                for message in messages:
                    extra = tool_map.get(message.id, ())
                    if extra:
                        message = NormalizedMessage(
                            id=message.id,
                            session_id=message.session_id,
                            role=message.role,
                            seq=message.seq,
                            agent=message.agent,
                            model=message.model,
                            time_created=message.time_created,
                            time_streamed=message.time_streamed,
                            time_completed=message.time_completed,
                            cost=message.cost,
                            tokens=message.tokens,
                            tool_calls=message.tool_calls + tuple(extra),
                            finish=message.finish,
                        )
                    merged.append(message)
                messages = merged

        return NormalizedDatabase(
            schema_version=SCHEMA_V1,
            source_path=str(self.path),
            projects=tuple(projects),
            sessions=tuple(sessions),
            messages=tuple(messages),
            warnings=tuple(warnings),
            stats={
                "projects": len(projects),
                "sessions": len(sessions),
                "messages": len(messages),
                "tool_calls": sum(len(message.tool_calls) for message in messages),
            },
        )


def _load_v1_tool_calls(
    connection: sqlite3.Connection, warnings: List[str]
) -> Dict[str, Tuple[NormalizedToolCall, ...]]:
    """Extract tool names/statuses from the legacy ``part`` table."""
    columns = set(_safe_columns(connection, "part"))
    if "messageID" not in columns or "data" not in columns:
        return {}
    try:
        rows = connection.execute('SELECT "messageID", "data" FROM "part"').fetchall()
    except sqlite3.Error as exc:  # pragma: no cover
        warnings.append("failed reading v1 parts: %s" % (exc,))
        return {}
    grouped: Dict[str, List[NormalizedToolCall]] = {}
    for row in rows:
        record = dict(row)
        data = parse_json_object(record.get("data"))
        if not data or data.get("type") != "tool":
            continue
        name = _text(data.get("tool") or data.get("name"))
        if not name:
            continue
        state = data.get("state")
        status = _text(state.get("status")) if isinstance(state, Mapping) else None
        grouped.setdefault(str(record.get("messageID")), []).append(
            NormalizedToolCall(name=name, status=status or None)
        )
    return {key: tuple(value) for key, value in grouped.items()}


@contextmanager
def _source_read_transaction(connection: sqlite3.Connection):
    """Hold one read transaction across all source table reads."""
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


def _safe_columns(connection: sqlite3.Connection, table: str) -> Tuple[str, ...]:
    try:
        rows = connection.execute('PRAGMA table_info("%s")' % (table.replace('"', '""'),)).fetchall()
    except sqlite3.Error:
        return ()
    return tuple(str(row["name"]) for row in rows)


def _max_column(
    connection: sqlite3.Connection, table: Optional[str], candidates: Sequence[str]
) -> int:
    if table is None:
        return 0
    columns = set(_safe_columns(connection, table))
    column = next((c for c in candidates if c in columns), None)
    if column is None:
        return 0
    try:
        value = connection.execute(
            'SELECT MAX("%s") FROM "%s"' % (column, table)
        ).fetchone()[0]
    except sqlite3.Error:
        return 0
    return to_ms(value) or 0


def _message_from_json(
    message_id: str,
    session_id: str,
    role: str,
    seq: Optional[int],
    fallback_created: Optional[int],
    data: Mapping[str, Any],
) -> Optional[NormalizedMessage]:
    """Build a normalized message from a JSON blob, extracting metadata only."""
    if not message_id:
        return None
    model = model_key_from(data.get("model"))
    agent = _text(data.get("agent")) or None

    time_block = data.get("time")
    created = streamed = completed = None
    if isinstance(time_block, Mapping):
        created = to_ms(time_block.get("created"))
        streamed = to_ms(time_block.get("streamed"))
        completed = to_ms(time_block.get("completed"))
    if created is None:
        created = fallback_created
    if completed is None:
        # Some rows only record creation; do not invent a completion time.
        completed = to_ms(data.get("completed")) if "completed" in data else None

    tokens_value = data.get("tokens")
    tokens = TokenUsage.from_message_data(tokens_value)
    if not tokens.has_any and isinstance(data.get("usage"), Mapping):
        tokens = TokenUsage.from_message_data(data.get("usage"))

    tool_calls = _tool_calls_from_content(data.get("content"))

    return NormalizedMessage(
        id=message_id,
        session_id=session_id,
        role=role,
        seq=seq,
        agent=agent,
        model=model,
        time_created=created,
        time_streamed=streamed,
        time_completed=completed,
        cost=as_cost(data.get("cost")),
        tokens=tokens,
        tool_calls=tool_calls,
        finish=_text(data.get("finish")) or None,
    )


def _tool_calls_from_content(content: Any) -> Tuple[NormalizedToolCall, ...]:
    """Extract ``(tool name, status)`` pairs from message content items.

    Text and reasoning items are ignored entirely; tool input payloads are
    never read.
    """
    if not isinstance(content, (list, tuple)):
        return ()
    calls: List[NormalizedToolCall] = []
    for item in content:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") != "tool":
            continue
        name = _text(item.get("name") or item.get("tool"))
        if not name:
            continue
        state = item.get("state")
        status = _text(state.get("status")) if isinstance(state, Mapping) else None
        calls.append(NormalizedToolCall(name=name, status=status or None))
    return tuple(calls)


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _opt_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
