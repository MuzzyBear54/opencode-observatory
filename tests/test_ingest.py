"""Ingest tests: idempotency, fingerprints, rebuild semantics, titles."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from fixture_db import BASE_MS, SECRET_TITLE
from opencode_observatory.adapters.sqlite_storage import SqliteStorage
from opencode_observatory.ingest import ingest, refresh_if_stale
from opencode_observatory.store import PathCollisionError, Store, StoreNotFound


def test_ingest_builds_index(source_db: Path, store_path: Path):
    assert store_path.is_file()
    with Store.open_readonly(store_path) as store:
        counts = store.counts()
        assert counts["sessions"] == 4
        assert counts["messages"] == 8
        assert counts["projects"] == 2
        assert counts["tool_calls"] == 5
        assert store.get_meta("source_schema") == "v2"
        assert store.get_meta("source_path") == str(source_db)
        assert store.get_meta("last_ingest_status") == "ok"
        assert store.get_meta("store_schema_version") == "1"


def test_ingest_is_idempotent(source_db: Path, store_path: Path):
    first = ingest(source_db, store_path)
    assert first["status"] == "skipped"
    second = ingest(source_db, store_path)
    assert second["status"] == "skipped"
    with Store.open_readonly(store_path) as store:
        assert store.counts()["messages"] == 8
        runs = store.ingest_runs()
        assert runs[0]["status"] == "skipped"
        assert len(runs) >= 3


def test_force_rebuild(source_db: Path, store_path: Path):
    result = ingest(source_db, store_path, force=True)
    assert result["status"] == "ok"
    assert result["detail"] == "full rebuild"
    assert result["messages"] == 8


def test_source_change_triggers_rebuild(source_db: Path, store_path: Path):
    storage = SqliteStorage(source_db)
    before = storage.fingerprint()["digest"]

    connection = sqlite3.connect(str(source_db))
    try:
        connection.execute(
            "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "msg_extra",
                "ses_child",
                "assistant",
                2,
                BASE_MS + 900_000,
                BASE_MS + 900_000,
                '{"agent":"explore","model":{"id":"deepseek-chat","providerID":"deepseek"},'
                '"cost":0.0005,"time":{"created":%d,"completed":%d},'
                '"tokens":{"input":5,"output":1,"reasoning":0,"cache":{"read":0,"write":0}},'
                '"content":[]}' % (BASE_MS + 900_000, BASE_MS + 950_000),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    after = storage.fingerprint()["digest"]
    assert after != before
    result = ingest(source_db, store_path)
    assert result["status"] == "ok"
    assert result["messages"] == 9
    with Store.open_readonly(store_path) as store:
        assert store.counts()["messages"] == 9


def test_rebuild_removes_deleted_rows(source_db: Path, store_path: Path):
    connection = sqlite3.connect(str(source_db))
    try:
        connection.execute("DELETE FROM session_message WHERE id = 'msg_o1'")
        connection.commit()
    finally:
        connection.close()
    result = ingest(source_db, store_path)
    assert result["status"] == "ok"
    assert result["messages"] == 7
    with Store.open_readonly(store_path) as store:
        assert store.counts()["messages"] == 7


def test_fingerprint_metadata_recorded(source_db: Path, store_path: Path):
    fingerprint = SqliteStorage(source_db).fingerprint()
    with Store.open_readonly(store_path) as store:
        assert store.get_meta("source_fingerprint_digest") == fingerprint["digest"]
        import json

        stored = json.loads(store.get_meta("source_fingerprint"))
        assert stored["sessions"] == 4
        assert stored["messages"] == 8


def test_titles_are_opt_in_and_not_persisted_by_default(tmp_path: Path, source_db: Path):
    path = tmp_path / "no-titles.db"
    ingest(source_db, path)  # default: store_titles=False
    with Store.open_readonly(path) as store:
        titles = [row[0] for row in store.connection.execute("SELECT title FROM sessions")]
        assert titles and all(title is None for title in titles)


def test_switching_titles_off_rebuilds_and_clears_stored_titles(tmp_path: Path, source_db: Path):
    path = tmp_path / "toggle-titles.db"
    ingest(source_db, path, store_titles=True)
    with Store.open_readonly(path) as store:
        assert any(row[0] for row in store.connection.execute("SELECT title FROM sessions"))
    ingest(source_db, path)  # default off; fingerprint unchanged but mode changed
    with Store.open_readonly(path) as store:
        assert all(row[0] is None for row in store.connection.execute("SELECT title FROM sessions"))
        assert store.get_meta("store_titles") == "0"


def test_titles_are_stored_only_when_opted_in(tmp_path: Path, source_db: Path):
    default_path = tmp_path / "default-titles.db"
    opt_in_path = tmp_path / "opt-in-titles.db"
    ingest(source_db, default_path)
    ingest(source_db, opt_in_path, store_titles=True)

    with Store.open_readonly(default_path) as store:
        values = [row[0] for row in store.connection.execute("SELECT title FROM sessions")]
        assert values and all(value is None for value in values)
        assert SECRET_TITLE not in [str(v) for v in values]

    with Store.open_readonly(opt_in_path) as store:
        values = [row[0] for row in store.connection.execute("SELECT title FROM sessions")]
        assert SECRET_TITLE in [value for value in values if value]


def _source_signature(path: Path):
    data = path.read_bytes()
    info = SqliteStorage(path).inspect()
    return data, info.schema_version, dict(info.counts)


def test_ingest_refuses_store_aliasing_source(tmp_path: Path, source_db: Path):
    before = _source_signature(source_db)
    with pytest.raises(PathCollisionError):
        ingest(source_db, source_db)
    after = _source_signature(source_db)
    assert after == before
    assert after[1] == "v2"
    assert after[2] == {"sessions": 4, "messages": 8, "projects": 2}


def test_ingest_refuses_symlink_alias_of_source(tmp_path: Path, source_db: Path):
    alias = tmp_path / "source-alias.db"
    os.symlink(source_db, alias)
    before = _source_signature(source_db)
    with pytest.raises(PathCollisionError):
        ingest(source_db, alias)
    assert _source_signature(source_db) == before


def test_ingest_refuses_hardlink_alias_of_source(tmp_path: Path, source_db: Path):
    alias = tmp_path / "source-hardlink.db"
    os.link(source_db, alias)
    before = _source_signature(source_db)
    with pytest.raises(PathCollisionError):
        ingest(source_db, alias)
    assert _source_signature(source_db) == before


def test_store_construction_refuses_protected_path(source_db: Path):
    before = _source_signature(source_db)
    with pytest.raises(PathCollisionError):
        Store(source_db, create=True, protect_paths=(source_db,))
    assert _source_signature(source_db) == before


def _append_generation_b_connection(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO project(id, worktree, vcs, name, time_created, time_updated) "
        "VALUES('proj_gamma', '/work/gamma', 'git', 'gamma', ?, ?)",
        (BASE_MS, BASE_MS),
    )
    connection.execute(
        "INSERT INTO session_v2(id, project_id, title, agent, model, cost, time_created, time_updated) "
        "VALUES('ses_new', 'proj_gamma', 'New generation', 'build', ?, 0.0, ?, ?)",
        ('{"id":"claude-sonnet-4-5","providerID":"anthropic"}', BASE_MS + 2_000_000, BASE_MS + 2_000_000),
    )
    connection.execute(
        "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
        "VALUES('msg_new', 'ses_new', 'assistant', 1, ?, ?, ?)",
        (
            BASE_MS + 2_000_000,
            BASE_MS + 2_000_000,
            '{"agent":"build","model":{"id":"claude-sonnet-4-5","providerID":"anthropic"},'
            '"cost":0.001,"time":{"created":%d,"completed":%d},'
            '"tokens":{"input":10,"output":2,"reasoning":0,"cache":{"read":0,"write":0}},'
            '"content":[]}' % (BASE_MS + 2_000_000, BASE_MS + 2_000_100),
        ),
    )
    connection.commit()


def _append_generation_b(source_db: Path) -> None:
    connection = sqlite3.connect(str(source_db))
    try:
        _append_generation_b_connection(connection)
    finally:
        connection.close()


def test_load_database_returns_one_consistent_generation(source_db: Path, store_path: Path):
    """A concurrent ingest must not tear the projects/sessions/messages snapshot."""
    store = Store.open_readonly(store_path)
    original_sessions = store.sessions
    triggered = {"value": False}

    def sessions_with_concurrent_ingest():
        if not triggered["value"]:
            triggered["value"] = True
            _append_generation_b(source_db)
            ingest(source_db, store_path)  # generation B commits while serving
        return original_sessions()

    store.sessions = sessions_with_concurrent_ingest  # type: ignore[method-assign]
    try:
        database = store.load_database()
    finally:
        store.close()

    assert triggered["value"] is True
    assert (len(database.projects), len(database.sessions), len(database.messages)) == (2, 4, 8)
    assert {project.id for project in database.projects} == {"proj_alpha", "proj_beta"}

    with Store.open_readonly(store_path) as fresh:
        counts = fresh.counts()
    assert counts["projects"] == 3
    assert counts["sessions"] == 5
    assert counts["messages"] == 9


def test_refresh_if_stale_degrades_without_source(tmp_path: Path):
    assert refresh_if_stale(source_path=tmp_path / "absent.db", store_path=tmp_path / "s.db") is None


def test_missing_source_raises(tmp_path: Path):
    from opencode_observatory.adapters.sqlite_storage import SourceDatabaseError

    with pytest.raises(SourceDatabaseError):
        ingest(tmp_path / "absent.db", tmp_path / "store.db")


def test_empty_v2_database_ingests(tmp_path: Path):
    path = tmp_path / "empty-v2.db"
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            "CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, vcs TEXT, name TEXT,"
            "time_created INTEGER, time_updated INTEGER);"
            "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,"
            "title TEXT, agent TEXT, model TEXT, cost REAL, tokens_input INTEGER,"
            "tokens_output INTEGER, tokens_reasoning INTEGER, tokens_cache_read INTEGER,"
            "tokens_cache_write INTEGER, time_created INTEGER, time_updated INTEGER);"
            "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT,"
            "seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);"
        )
        connection.commit()
    finally:
        connection.close()
    store = tmp_path / "empty-store.db"
    result = ingest(path, store)
    assert result["status"] == "ok"
    assert result["messages"] == 0
    assert result["sessions"] == 0


def test_readonly_store_requires_existing_file(tmp_path: Path):
    with pytest.raises(StoreNotFound):
        Store.open_readonly(tmp_path / "absent.db")


def _all_database_bytes(path: Path) -> bytes:
    chunks = []
    for suffix in ("", "-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            chunks.append(sidecar.read_bytes())
    return b"".join(chunks)


def test_source_reads_use_one_transaction(source_db: Path, tmp_path: Path):
    """A commit between source table reads must not tear the ingested snapshot."""
    # Keep a writer connection open so the source stays in WAL mode with live
    # sidecars; the reader uses a snapshot while generation B commits.
    writer = sqlite3.connect(str(source_db))
    original = SqliteStorage._load_sessions_v2
    triggered = {"value": False}
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE project SET name = name WHERE id = 'proj_alpha'")
        writer.commit()  # create -wal/-shm without changing logical data

        def sessions_with_source_change(self, connection, warnings):
            if not triggered["value"]:
                triggered["value"] = True
                _append_generation_b_connection(writer)  # generation B commits mid-read
            return original(self, connection, warnings)

        SqliteStorage._load_sessions_v2 = sessions_with_source_change
        destination = tmp_path / "source-snapshot.db"
        result = ingest(source_db, destination)
    finally:
        SqliteStorage._load_sessions_v2 = original
        writer.close()

    assert triggered["value"] is True
    assert result["projects"] == 2
    assert result["sessions"] == 4
    assert result["messages"] == 8
    with Store.open_readonly(destination) as store:
        counts = store.counts()
        assert counts["projects"] == 2
        assert counts["sessions"] == 4
        assert counts["messages"] == 8


def test_no_title_sentinel_in_index_or_wal_when_disabled(tmp_path: Path, source_db: Path):
    path = tmp_path / "sentinel-index.db"
    ingest(source_db, path)
    raw = _all_database_bytes(path)
    assert SECRET_TITLE.encode("utf-8") not in raw


def test_toggling_titles_off_removes_sentinel_from_index_and_wal(
    tmp_path: Path, source_db: Path
):
    path = tmp_path / "sentinel-toggle.db"
    ingest(source_db, path, store_titles=True)
    assert SECRET_TITLE.encode("utf-8") in _all_database_bytes(path)

    ingest(source_db, path)  # disabled; unchanged source still rebuilds on mode change
    with Store.open_readonly(path) as store:
        titles = [row[0] for row in store.connection.execute("SELECT title FROM sessions")]
        assert all(title is None for title in titles)
    assert SECRET_TITLE.encode("utf-8") not in _all_database_bytes(path)
