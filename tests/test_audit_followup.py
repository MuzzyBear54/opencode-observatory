"""Regression tests for the workflow-audit reporting follow-ups.

These cover attribution of sessions without a session-level agent, the token
category breakdown, cost reporting distinctions, wall-clock duration
definitions, and the message/model-call/history counting semantics.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from fixture_db import BASE_MS, DAY_MS, EXPECTED
from opencode_observatory.analytics import Analytics
from opencode_observatory.config import Settings
from opencode_observatory.costs import load_pricing
from opencode_observatory.ingest import ingest
from opencode_observatory.store import Store


def _insert_legacy_root_without_agent(source_db: Path) -> str:
    """Add a root session with no session-level agent and one model call.

    Mirrors legacy/default records where the session row carries no agent.
    The assistant message also has no agent tag, so it is unattributed at both
    levels and must be reported as ``unknown`` rather than as a named agent.
    """
    session_id = "ses_legacy_no_agent"
    created = BASE_MS + 2 * DAY_MS
    completed = created + 5_000
    data = {
        "model": {"id": "gpt-5", "providerID": "openai"},
        "time": {"created": created, "completed": completed},
        "tokens": {
            "input": 10,
            "output": 5,
            "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        },
    }
    connection = sqlite3.connect(str(source_db))
    try:
        connection.execute(
            "INSERT INTO session_v2("
            "id, project_id, workspace_id, parent_id, agent, model, cost, "
            "tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
            "tokens_cache_write, time_created, time_updated) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                "proj_alpha",
                "ws_1",
                None,
                None,
                json.dumps({"id": "gpt-5", "providerID": "openai"}),
                0.0,
                0,
                0,
                0,
                0,
                0,
                created,
                completed,
            ),
        )
        connection.execute(
            "INSERT INTO session_message(id, session_id, type, seq, time_created, "
            "time_updated, data) VALUES(?,?,?,?,?,?,?)",
            (
                "msg_legacy_a1",
                session_id,
                "assistant",
                1,
                created,
                completed,
                json.dumps(data),
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return session_id


def _analytics_after_ingest(
    source_db: Path, store_path: Path, pricing_file: Path
) -> Analytics:
    ingest(source_path=source_db, store_path=store_path)
    settings = Settings.from_env(
        source_db=source_db,
        store_path=store_path,
        pricing_path=pricing_file,
        web_dir=Path(__file__).resolve().parents[1] / "web",
        store_titles=False,
    )
    store = Store.open_readonly(store_path)
    instance = Analytics(store, pricing=load_pricing(pricing_file), settings=settings)
    return instance


def test_empty_agent_root_is_not_attributed_to_a_named_agent(
    source_db, pricing_file, tmp_path
):
    session_id = _insert_legacy_root_without_agent(source_db)
    analytics = _analytics_after_ingest(
        source_db, tmp_path / "observatory-empty-agent.db", pricing_file
    )
    try:
        data = analytics.agents("all")
        agents = {item["agent"]: item for item in data["agents"]}

        # The unattributed root exists and is reported under "unknown".
        assert "unknown" in agents
        assert agents["unknown"]["root_sessions"] == 1
        assert agents["unknown"]["sessions"] == 1

        # It is not folded into any configured/named agent's root count.
        assert agents["build"]["root_sessions"] == 1
        assert agents["plan"]["root_sessions"] == 1
        assert agents["explore"]["root_sessions"] == 0
        assert agents["general"]["root_sessions"] == 0
        assert sum(
            agents[name]["root_sessions"]
            for name in ("build", "explore", "general", "plan")
            if name in agents
        ) == EXPECTED["root_sessions"]
        assert session_id in analytics.sessions_by_id

        # Explicit legacy/default counters.
        assert data["empty_agent_roots"] == 1
        assert data["empty_agent_sessions"] == 1
        assert "never attributed" in data["agent_identity_note"]
    finally:
        analytics.close()


def test_overview_token_categories_stay_separate(analytics):
    tokens = analytics.overview("all")["totals"]["tokens"]
    for key in (
        "input",
        "output",
        "reasoning",
        "cache_read",
        "cache_write",
        "total",
        "cache_total",
        "prompt_total",
    ):
        assert key in tokens
    assert tokens["total"] == tokens["input"] + tokens["output"] + tokens["reasoning"]
    assert tokens["cache_total"] == tokens["cache_read"] + tokens["cache_write"]
    assert tokens["prompt_total"] == (
        tokens["input"] + tokens["cache_read"] + tokens["cache_write"]
    )
    assert tokens["total"] == EXPECTED["tokens"]["total"]
    assert tokens["prompt_total"] == (
        EXPECTED["tokens"]["input"]
        + EXPECTED["tokens"]["cache_read"]
        + EXPECTED["tokens"]["cache_write"]
    )


def test_cost_reporting_distinguishes_recorded_and_estimated(analytics):
    totals = analytics.overview("all")["totals"]
    assert totals["recorded_cost"] == pytest.approx(EXPECTED["recorded_cost"])
    assert totals["estimated_cost"] == pytest.approx(
        EXPECTED["estimated_cost_with_test_pricing"]
    )
    assert totals["recorded_cost"] != totals["estimated_cost"]
    assert totals["unpriced_messages"] == EXPECTED["unpriced_messages_with_test_pricing"]
    assert (
        totals["recorded_cost_unknown_messages"]
        == EXPECTED["recorded_cost_unknown_messages"]
    )

    cost = analytics.usage("all")["cost"]
    assert cost["recorded_cost"] == pytest.approx(EXPECTED["recorded_cost"])
    assert cost["estimated_cost"] == pytest.approx(
        EXPECTED["estimated_cost_with_test_pricing"]
    )
    assert cost["unknown_pricing_messages"] == totals["unpriced_messages"]
    assert "provider-reported" in cost["note"]
    assert "API-equivalent" in cost["note"]


def test_duration_is_documented_wall_clock_span(analytics):
    overview = analytics.overview("all")
    totals = overview["totals"]
    assert totals["duration_ms"] == totals["last_completed_ms"] - totals["first_message_ms"]
    assert totals["duration_ms"] == DAY_MS + 499_000
    definition = overview["accounting"]["duration"]
    assert "wall-clock" in definition
    assert "includes idle" in definition
    assert "not compute time" in definition


def test_session_counting_messages_calls_and_history(analytics):
    detail = analytics.session_detail("ses_root")
    counting = detail["counting"]
    assert counting["messages"] == 4
    assert counting["model_calls"] == 3
    assert counting["model_history_segments"] == len(detail["model_history"])
    assert counting["model_history_segments"] <= counting["model_calls"]
    assert counting["note"]
    assert any("wall-clock span" in note for note in detail["notes"])


def test_overview_surfaces_accounting_definitions(analytics):
    overview = analytics.overview("all")
    assert "accounting" in overview
    accounting = overview["accounting"]
    assert "tokens_total" in accounting
    assert "estimated_cost" in accounting
    assert accounting["tokens_total"] == "input + output + reasoning (non-cache)"
    assert accounting["recorded_cost"].startswith("provider-reported")
