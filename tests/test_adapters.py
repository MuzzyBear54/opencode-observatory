"""Adapter tests: V2 reading, schema detection, V1 fallback, read-only safety."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from fixture_db import (
    BASE_MS,
    SECRET_METADATA,
    SECRET_PROMPT,
    SECRET_SHARE_URL,
    SECRET_TOOL_INPUT,
    build_v1_database,
)
from opencode_observatory.adapters.sqlite_storage import (
    SqliteStorage,
    SourceDatabaseError,
    open_readonly,
)
from opencode_observatory.model import ModelKey, TokenUsage, model_key_from


def test_schema_detection_v2(source_db: Path):
    storage = SqliteStorage(source_db)
    info = storage.inspect()
    assert info.schema_version == "v2"
    assert info.is_supported
    assert info.session_table == "session_v2"
    assert info.message_table == "session_message"
    assert info.project_table == "project"
    assert info.counts == {"sessions": 4, "messages": 8, "projects": 2}
    assert info.warnings == ()


def test_load_v2_sessions(source_db: Path):
    database = SqliteStorage(source_db, read_titles=True).load()
    assert database.schema_version == "v2"
    sessions = {session.id: session for session in database.sessions}
    assert set(sessions) == {"ses_root", "ses_child", "ses_grand", "ses_other"}

    root = sessions["ses_root"]
    assert root.parent_id is None
    assert root.project_id == "proj_alpha"
    assert root.agent == "build"
    assert root.model == ModelKey("anthropic", "claude-sonnet-4-5", "high")
    assert root.title == "Refactor parser"
    assert root.recorded_cost == pytest.approx(0.025)
    assert root.recorded_tokens == TokenUsage(1000, 200, 50, 400, 100)
    assert root.time_created == BASE_MS

    child = sessions["ses_child"]
    assert child.parent_id == "ses_root"
    assert child.is_child

    grand = sessions["ses_grand"]
    assert grand.parent_id == "ses_child"

    other = sessions["ses_other"]
    assert other.model == ModelKey(None, "gpt-5", None), "plain-string model column is tolerated"
    assert other.recorded_cost == 0.4
    assert other.model.is_known


def test_titles_are_not_read_by_default(source_db: Path):
    database = SqliteStorage(source_db).load()
    assert all(session.title is None for session in database.sessions)
    with_titles = SqliteStorage(source_db, read_titles=True).load()
    titles = {session.id: session.title for session in with_titles.sessions}
    assert titles["ses_root"] == "Refactor parser"


def test_load_v2_projects(source_db: Path):
    database = SqliteStorage(source_db).load()
    projects = {project.id: project for project in database.projects}
    assert set(projects) == {"proj_alpha", "proj_beta"}
    assert projects["proj_alpha"].name == "alpha"
    assert projects["proj_alpha"].worktree == "/work/alpha"
    assert projects["proj_alpha"].display_name == "alpha"


def test_load_v2_messages(source_db: Path):
    database = SqliteStorage(source_db).load()
    messages = {message.id: message for message in database.messages}
    assert len(messages) == 8

    assistant = messages["msg_a2"]
    assert assistant.role == "assistant"
    assert assistant.session_id == "ses_root"
    assert assistant.agent == "build"
    assert assistant.model == ModelKey("anthropic", "claude-sonnet-4-5", "high")
    assert assistant.cost == pytest.approx(0.020)
    assert assistant.tokens == TokenUsage(600, 100, 50, 300, 80)
    assert assistant.time_created == BASE_MS + 30_000
    assert assistant.time_completed == BASE_MS + 60_000
    assert assistant.duration_ms == 30_000
    assert [call.name for call in assistant.tool_calls] == ["subagent"]
    assert assistant.subagent_call_count == 1
    assert assistant.finish == "stop"

    # Content text and tool payloads are structural-only: nothing is retained.
    serialized = json.dumps(assistant.to_dict())
    assert SECRET_PROMPT not in serialized
    assert SECRET_TOOL_INPUT not in serialized

    user = messages["msg_u1"]
    assert user.role == "user"
    assert user.cost is None
    assert not user.tokens.has_any
    assert user.tool_calls == ()


def test_missing_cost_is_unknown_not_zero(source_db: Path):
    database = SqliteStorage(source_db).load()
    messages = {message.id: message for message in database.messages}
    assert messages["msg_a3"].cost is None
    assert messages["msg_a3"].has_recorded_cost is False
    assert messages["msg_g1"].cost is None
    assert messages["msg_a1"].cost == pytest.approx(0.01)


def test_tool_calls_extracted_across_sessions(source_db: Path):
    database = SqliteStorage(source_db).load()
    names = []
    for message in database.messages:
        names.extend(call.name for call in message.tool_calls)
    assert sorted(names) == ["bash", "grep", "read", "subagent", "write"]
    statuses = {
        call.name: call.status
        for message in database.messages
        for call in message.tool_calls
    }
    assert statuses["write"] == "error"
    assert statuses["read"] == "completed"


def test_snapshot_contains_no_sensitive_columns(source_db: Path):
    database = SqliteStorage(source_db).load()
    serialized = json.dumps(database.to_dict())
    for secret in (SECRET_METADATA, SECRET_SHARE_URL, SECRET_PROMPT, SECRET_TOOL_INPUT):
        assert secret not in serialized
    for key in ("metadata", "share_url", "permission", "revert", "summary_diffs", "content"):
        assert key not in serialized


def test_source_connection_is_read_only(source_db: Path):
    connection = open_readonly(source_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE should_not_exist (id TEXT)")
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM session_v2")
        rows = connection.execute("SELECT COUNT(*) FROM session_v2").fetchone()
        assert rows[0] == 4
    finally:
        connection.close()


def test_open_missing_database_raises(tmp_path: Path):
    storage = SqliteStorage(tmp_path / "absent.db")
    assert storage.exists() is False
    with pytest.raises(SourceDatabaseError):
        storage.inspect()
    with pytest.raises(SourceDatabaseError):
        storage.load()


def test_fingerprint_stable_and_change_detecting(source_db: Path):
    storage = SqliteStorage(source_db)
    first = storage.fingerprint()
    second = storage.fingerprint()
    assert first["digest"] == second["digest"]
    assert first["sessions"] == 4
    assert first["messages"] == 8
    assert len(first["digest"]) == 64

    connection = sqlite3.connect(str(source_db))
    try:
        connection.execute(
            "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "msg_new",
                "ses_root",
                "assistant",
                9,
                BASE_MS + 90_000,
                BASE_MS + 90_000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"id": "claude-sonnet-4-5", "providerID": "anthropic"},
                        "cost": 0.001,
                        "time": {"created": BASE_MS + 90_000, "completed": BASE_MS + 95_000},
                        "tokens": {"input": 10, "output": 2, "reasoning": 0,
                                   "cache": {"read": 0, "write": 0}},
                        "content": [],
                    }
                ),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    third = storage.fingerprint()
    assert third["digest"] != first["digest"]
    assert third["messages"] == 9


def test_v1_fallback(tmp_path: Path):
    path = build_v1_database(tmp_path / "v1.db")
    storage = SqliteStorage(path)
    info = storage.inspect()
    assert info.schema_version == "v1"
    assert info.session_table == "session"
    assert info.message_table == "message"
    assert info.is_supported

    database = storage.load()
    assert database.schema_version == "v1"
    assert any("legacy v1" in warning for warning in database.warnings)
    assert len(database.sessions) == 1
    session = database.sessions[0]
    assert session.id == "ses_legacy"
    assert session.project_id == "proj_legacy"
    assert len(database.messages) == 1
    message = database.messages[0]
    assert message.role == "assistant"
    assert message.model == ModelKey("anthropic", "claude-3-5-sonnet", None)
    assert message.cost == pytest.approx(0.001)
    assert message.tokens == TokenUsage(120, 30, 0, 40, 10)
    assert [call.name for call in message.tool_calls] == ["read"]
    assert message.tool_calls[0].status == "completed"


def test_unsupported_database(tmp_path: Path):
    path = tmp_path / "empty.db"
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE unrelated (id TEXT)")
        connection.commit()
    finally:
        connection.close()
    storage = SqliteStorage(path)
    assert storage.inspect().schema_version == "unknown"
    with pytest.raises(SourceDatabaseError):
        storage.load()


def test_model_key_parsing():
    assert model_key_from({"providerID": "anthropic", "id": "x", "variant": "high"}) == ModelKey(
        "anthropic", "x", "high"
    )
    assert model_key_from({"providerID": "openai", "modelID": "gpt"}) == ModelKey("openai", "gpt")
    assert model_key_from("deepseek/deepseek-chat#v2") == ModelKey("deepseek", "deepseek-chat", "v2")
    assert model_key_from(None) == ModelKey()
    assert model_key_from({"id": "bare"}) == ModelKey(None, "bare")
    assert ModelKey("p", "m", "v").slug == "p/m#v"
    assert ModelKey().display == "unknown"
    assert ModelKey("p", None).display == "p/unknown"


def test_corrupt_database_raises_source_error(tmp_path: Path):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"this is definitely not a sqlite database")
    storage = SqliteStorage(path)
    with pytest.raises(SourceDatabaseError):
        storage.inspect()
    with pytest.raises(SourceDatabaseError):
        storage.load()
