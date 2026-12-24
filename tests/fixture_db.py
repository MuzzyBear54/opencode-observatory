"""Synthetic OpenCode databases for tests.

The fixture mirrors the real V2 schema closely enough that the adapter exercises
the same code paths: JSON ``model`` columns, JSON message blobs, cache tokens,
messages with and without ``cost``, a parent/subagent hierarchy and two
projects.

Sensitive-looking values are embedded on purpose (metadata, share_url and
message text) so tests can assert that nothing from those columns reaches the
Observatory index.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

#: Fixed anchor so tests can use explicit date ranges.  2026-01-05T10:00:00Z
BASE_MS = 1767607200000
DAY_MS = 86_400_000

SECRET_METADATA = "sk-live-SECRET-METADATA-0001"
SECRET_SHARE_URL = "https://example.invalid/share/SECRET-SHARE-TOKEN"
SECRET_PROMPT = "TOP-SECRET-PROMPT-TEXT-DO-NOT-STORE"
SECRET_TOOL_INPUT = "TOP-SECRET-TOOL-INPUT-DO-NOT-STORE"
SECRET_TITLE = "TOP-SECRET-SESSION-TITLE-DO-NOT-STORE"

V2_SCHEMA = """
CREATE TABLE project (
    id TEXT PRIMARY KEY,
    worktree TEXT,
    vcs TEXT,
    name TEXT,
    icon_url TEXT,
    icon_color TEXT,
    time_created INTEGER,
    time_updated INTEGER,
    time_initialized INTEGER,
    sandboxes TEXT,
    commands TEXT
);
CREATE TABLE session_v2 (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    workspace_id TEXT,
    parent_id TEXT,
    fork_session_id TEXT,
    fork_boundary INTEGER,
    slug TEXT,
    directory TEXT,
    path TEXT,
    title TEXT,
    version TEXT,
    share_url TEXT,
    summary_additions INTEGER,
    summary_deletions INTEGER,
    summary_files INTEGER,
    summary_diffs TEXT,
    metadata TEXT,
    cost REAL DEFAULT 0,
    tokens_input INTEGER DEFAULT 0,
    tokens_output INTEGER DEFAULT 0,
    tokens_reasoning INTEGER DEFAULT 0,
    tokens_cache_read INTEGER DEFAULT 0,
    tokens_cache_write INTEGER DEFAULT 0,
    revert TEXT,
    permission TEXT,
    agent TEXT,
    model TEXT,
    time_created INTEGER,
    time_updated INTEGER,
    time_compacting INTEGER,
    time_archived INTEGER,
    time_suspended INTEGER,
    resume_attempts INTEGER,
    time_idle INTEGER,
    time_viewed INTEGER,
    idle_outcome TEXT,
    time_busy INTEGER
);
CREATE INDEX idx_session_project ON session_v2(project_id);
CREATE INDEX idx_session_parent ON session_v2(parent_id);
CREATE TABLE session_message (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    type TEXT,
    seq INTEGER,
    time_created INTEGER,
    time_updated INTEGER,
    data TEXT
);
CREATE INDEX idx_message_session ON session_message(session_id);
"""

V1_SCHEMA = """
CREATE TABLE project (
    id TEXT PRIMARY KEY,
    worktree TEXT,
    vcs TEXT,
    name TEXT,
    time_created INTEGER,
    time_updated INTEGER
);
CREATE TABLE session (
    id TEXT PRIMARY KEY,
    projectID TEXT,
    directory TEXT,
    parentID TEXT,
    title TEXT,
    version TEXT,
    time_created INTEGER,
    time_updated INTEGER
);
CREATE TABLE message (
    id TEXT PRIMARY KEY,
    sessionID TEXT,
    time_created INTEGER,
    time_updated INTEGER,
    data TEXT
);
CREATE TABLE part (
    id TEXT PRIMARY KEY,
    messageID TEXT,
    sessionID TEXT,
    type TEXT,
    data TEXT,
    time_created INTEGER
);
"""


def _assistant_data(
    agent: str,
    provider: Optional[str],
    model: Optional[str],
    variant: Optional[str],
    cost: Optional[float],
    tokens: Dict[str, Any],
    created: int,
    completed: int,
    content: Optional[List[Dict[str, Any]]] = None,
) -> str:
    payload: Dict[str, Any] = {
        "agent": agent,
        "model": {
            "id": model,
            "providerID": provider,
            "variant": variant,
        },
        "time": {"created": created, "streamed": created + 1000, "completed": completed},
        "tokens": {
            "input": tokens.get("input", 0),
            "output": tokens.get("output", 0),
            "reasoning": tokens.get("reasoning", 0),
            "cache": {
                "read": tokens.get("cache_read", 0),
                "write": tokens.get("cache_write", 0),
            },
        },
        "content": content or [{"type": "text", "text": SECRET_PROMPT}],
        "finish": "stop",
        "rawFinish": "stop",
    }
    if cost is not None:
        payload["cost"] = cost
    return json.dumps(payload)


def _tool(name: str, status: str = "completed") -> Dict[str, Any]:
    return {
        "type": "tool",
        "id": "tool_%s" % (name,),
        "name": name,
        "state": {"status": status, "input": {"payload": SECRET_TOOL_INPUT}},
    }


def build_v2_database(path: Path, base_ms: int = BASE_MS) -> Path:
    """Create a synthetic V2 ``opencode.db`` and return its path."""
    path = Path(path)
    if path.exists():
        path.unlink()
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(V2_SCHEMA)
        connection.execute(
            "INSERT INTO project(id, worktree, vcs, name, time_created, time_updated) VALUES(?,?,?,?,?,?)",
            ("proj_alpha", "/work/alpha", "git", "alpha", base_ms - DAY_MS, base_ms),
        )
        connection.execute(
            "INSERT INTO project(id, worktree, vcs, name, time_created, time_updated) VALUES(?,?,?,?,?,?)",
            ("proj_beta", "/work/beta", "git", "beta", base_ms - DAY_MS, base_ms),
        )

        sessions = [
            {
                "id": "ses_root",
                "project_id": "proj_alpha",
                "parent_id": None,
                "title": "Refactor parser",
                "agent": "build",
                "model": json.dumps(
                    {"id": "claude-sonnet-4-5", "providerID": "anthropic", "variant": "high"}
                ),
                "cost": 0.025,
                "tokens": (1000, 200, 50, 400, 100),
                "created": base_ms,
                "updated": base_ms + 3_600_000,
            },
            {
                "id": "ses_child",
                "project_id": "proj_alpha",
                "parent_id": "ses_root",
                "title": "Search codebase",
                "agent": "explore",
                "model": json.dumps({"id": "deepseek-chat", "providerID": "deepseek"}),
                "cost": 0.002,
                "tokens": (300, 60, 10, 0, 0),
                "created": base_ms + 600_000,
                "updated": base_ms + 1_000_000,
            },
            {
                "id": "ses_grand",
                "project_id": "proj_alpha",
                "parent_id": "ses_child",
                "title": SECRET_TITLE,
                "agent": "general",
                "model": json.dumps(
                    {"id": "gpt-5-mini", "providerID": "openai", "variant": "low"}
                ),
                "cost": 0.0,
                "tokens": (0, 0, 0, 0, 0),
                "created": base_ms + 1_200_000,
                "updated": base_ms + 1_400_000,
            },
            {
                "id": "ses_other",
                "project_id": "proj_beta",
                "parent_id": None,
                "title": "Write docs",
                "agent": "plan",
                "model": "gpt-5",
                "cost": 0.4,
                "tokens": (2000, 500, 0, 1000, 0),
                "created": base_ms + DAY_MS,
                "updated": base_ms + DAY_MS + 900_000,
            },
        ]
        for session in sessions:
            connection.execute(
                "INSERT INTO session_v2("
                "id, project_id, workspace_id, parent_id, title, agent, model, cost, "
                "tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, "
                "time_created, time_updated, metadata, share_url) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session["id"],
                    session["project_id"],
                    "ws_1",
                    session["parent_id"],
                    session["title"],
                    session["agent"],
                    session["model"],
                    session["cost"],
                    session["tokens"][0],
                    session["tokens"][1],
                    session["tokens"][2],
                    session["tokens"][3],
                    session["tokens"][4],
                    session["created"],
                    session["updated"],
                    json.dumps({"apiKey": SECRET_METADATA}),
                    SECRET_SHARE_URL,
                ),
            )

        messages = [
            (
                "msg_u1",
                "ses_root",
                "user",
                1,
                base_ms + 1000,
                json.dumps(
                    {
                        "time": {"created": base_ms + 1000},
                        "content": [{"type": "text", "text": SECRET_PROMPT}],
                    }
                ),
            ),
            (
                "msg_a1",
                "ses_root",
                "assistant",
                2,
                base_ms + 2000,
                _assistant_data(
                    "build",
                    "anthropic",
                    "claude-sonnet-4-5",
                    "high",
                    0.010,
                    {"input": 400, "output": 100, "cache_read": 100, "cache_write": 20},
                    base_ms + 2000,
                    base_ms + 20_000,
                    content=[{"type": "text", "text": SECRET_PROMPT}, _tool("read")],
                ),
            ),
            (
                "msg_a2",
                "ses_root",
                "assistant",
                3,
                base_ms + 30_000,
                _assistant_data(
                    "build",
                    "anthropic",
                    "claude-sonnet-4-5",
                    "high",
                    0.020,
                    {
                        "input": 600,
                        "output": 100,
                        "reasoning": 50,
                        "cache_read": 300,
                        "cache_write": 80,
                    },
                    base_ms + 30_000,
                    base_ms + 60_000,
                    content=[{"type": "reasoning", "text": SECRET_PROMPT}, _tool("subagent")],
                ),
            ),
            (
                "msg_a3",
                "ses_root",
                "assistant",
                4,
                base_ms + 70_000,
                _assistant_data(
                    "build",
                    "anthropic",
                    "claude-sonnet-4-5",
                    None,
                    None,
                    {"input": 100, "output": 10},
                    base_ms + 70_000,
                    base_ms + 80_000,
                ),
            ),
            (
                "msg_c1",
                "ses_child",
                "assistant",
                1,
                base_ms + 610_000,
                _assistant_data(
                    "explore",
                    "deepseek",
                    "deepseek-chat",
                    None,
                    0.002,
                    {"input": 300, "output": 60, "reasoning": 10},
                    base_ms + 610_000,
                    base_ms + 640_000,
                    content=[_tool("grep")],
                ),
            ),
            (
                "msg_g1",
                "ses_grand",
                "assistant",
                1,
                base_ms + 1_210_000,
                _assistant_data(
                    "general",
                    "openai",
                    "gpt-5-mini",
                    "low",
                    None,
                    {"input": 50, "output": 5},
                    base_ms + 1_210_000,
                    base_ms + 1_220_000,
                ),
            ),
            (
                "msg_ou",
                "ses_other",
                "user",
                1,
                base_ms + DAY_MS + 1000,
                json.dumps({"time": {"created": base_ms + DAY_MS + 1000}}),
            ),
            (
                "msg_o1",
                "ses_other",
                "assistant",
                2,
                base_ms + DAY_MS + 2000,
                _assistant_data(
                    "plan",
                    "openai",
                    "gpt-5",
                    None,
                    0.5,
                    {"input": 2000, "output": 500, "cache_read": 1000},
                    base_ms + DAY_MS + 2000,
                    base_ms + DAY_MS + 500_000,
                    content=[_tool("bash"), _tool("write", status="error")],
                ),
            ),
        ]
        for message_id, session_id, role, seq, created, data in messages:
            connection.execute(
                "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
                "VALUES(?,?,?,?,?,?,?)",
                (message_id, session_id, role, seq, created, created, data),
            )
        connection.commit()
    finally:
        connection.close()
    return path


def build_v1_database(path: Path, base_ms: int = BASE_MS) -> Path:
    """Create a minimal synthetic V1 ``opencode.db`` and return its path."""
    path = Path(path)
    if path.exists():
        path.unlink()
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(V1_SCHEMA)
        connection.execute(
            "INSERT INTO project(id, worktree, vcs, name, time_created, time_updated) VALUES(?,?,?,?,?,?)",
            ("proj_legacy", "/work/legacy", "git", "legacy", base_ms, base_ms),
        )
        connection.execute(
            "INSERT INTO session(id, projectID, directory, parentID, title, version, time_created, time_updated) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("ses_legacy", "proj_legacy", "/work/legacy", None, "Legacy session", "0.9", base_ms, base_ms + 1000),
        )
        data = {
            "role": "assistant",
            "agent": "build",
            "model": {"providerID": "anthropic", "modelID": "claude-3-5-sonnet"},
            "time": {"created": base_ms + 100, "completed": base_ms + 900},
            "tokens": {
                "input": 120,
                "output": 30,
                "reasoning": 0,
                "cache": {"read": 40, "write": 10},
            },
            "cost": 0.001,
        }
        connection.execute(
            "INSERT INTO message(id, sessionID, time_created, time_updated, data) VALUES(?,?,?,?,?)",
            ("msg_legacy", "ses_legacy", base_ms + 100, base_ms + 900, json.dumps(data)),
        )
        connection.execute(
            "INSERT INTO part(id, messageID, sessionID, type, data, time_created) VALUES(?,?,?,?,?,?)",
            (
                "part_legacy",
                "msg_legacy",
                "ses_legacy",
                "tool",
                json.dumps({"type": "tool", "tool": "read", "state": {"status": "completed"}}),
                base_ms + 200,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return path


#: Expected values for the fixture above, computed by hand from the data.
EXPECTED = {
    "sessions": 4,
    "root_sessions": 2,
    "child_sessions": 2,
    "projects": 2,
    "messages": 8,
    "assistant_messages": 6,
    "user_messages": 2,
    "model_calls": 6,
    "tool_calls": 5,
    "subagent_tool_calls": 1,
    "tokens": {
        "input": 3450,
        "output": 775,
        "reasoning": 60,
        "cache_read": 1400,
        "cache_write": 100,
        "total": 4285,
    },
    "recorded_cost": 0.532,
    "recorded_cost_known_messages": 4,
    "recorded_cost_unknown_messages": 2,
    "recorded_session_cost": 0.427,
    "recorded_session_tokens": {
        "input": 3300,
        "output": 760,
        "reasoning": 60,
        "cache_read": 1400,
        "cache_write": 100,
        "total": 4120,
    },
    "root_message_tokens": {
        "input": 400 + 600 + 100,
        "output": 100 + 100 + 10,
        "reasoning": 50,
        "cache_read": 400,
        "cache_write": 100,
        "total": 1100 + 210 + 50,
    },
    "estimated_cost_with_test_pricing": 0.007853,
    "priced_messages_with_test_pricing": 4,
    "unpriced_messages_with_test_pricing": 2,
}

#: Pricing table used by cost tests.
TEST_PRICING = {
    "unit": "per_million_tokens",
    "currency": "USD",
    "models": {
        "anthropic/claude-sonnet-4-5": {
            "input": 3.0,
            "output": 15.0,
            "cache_read": 0.3,
            "cache_write": 3.75,
        },
        "deepseek/deepseek-chat": {
            "input": 0.27,
            "output": 1.1,
        },
    },
}


def write_test_pricing(path: Path) -> Path:
    path = Path(path)
    path.write_text(json.dumps(TEST_PRICING, indent=2), encoding="utf-8")
    return path
