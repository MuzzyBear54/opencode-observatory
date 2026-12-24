"""Analytics endpoint tests: overview, models, agents, sessions, projects, usage, trends, delegation."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from pathlib import Path

import pytest

from fixture_db import BASE_MS, EXPECTED, SECRET_TITLE
from opencode_observatory.analytics import Analytics, UnknownRangeError
from opencode_observatory.costs import PricingTable
from opencode_observatory.store import Store
from opencode_observatory.timeutil import local_date


def _day_range(offset_days: int = 0) -> str:
    day = local_date(BASE_MS) + timedelta(days=offset_days)
    return "%s..%s" % (day.isoformat(), day.isoformat())


def test_overview_shape(analytics):
    data = analytics.overview("all")
    assert set(data) >= {
        "range",
        "totals",
        "top_models",
        "top_agents",
        "top_projects",
        "series",
        "cross_check",
        "untimed",
    }
    assert data["range"]["spec"] == "all"
    assert data["top_models"][0]["slug"] == "openai/gpt-5"
    assert data["top_models"][0]["tokens"]["total"] == 2500
    assert data["top_agents"][0]["agent"] == "plan"
    assert data["top_projects"][0]["id"] == "proj_beta"
    assert data["totals"]["child_session_invocations"] == 2
    assert data["totals"]["subagent_tool_calls"] == 1
    assert "subagent_invocations_union" not in data["totals"]
    assert "overlap" in data["totals"]["subagent_evidence_note"]


def test_overview_daily_series(analytics):
    series = analytics.overview("all")["series"]
    assert len(series) == 2
    assert series[0]["sessions"] == 3
    assert series[0]["messages"] == 6
    assert series[0]["tokens"]["total"] == 1785
    assert series[1]["sessions"] == 1
    assert series[1]["messages"] == 2
    assert series[1]["tokens"]["total"] == 2500


def test_scopes_with_same_start_different_end_are_not_confused(analytics):
    first = analytics.overview(_day_range(0))["totals"]
    start = local_date(BASE_MS).isoformat()
    end = (local_date(BASE_MS) + timedelta(days=1)).isoformat()
    second = analytics.overview("%s..%s" % (start, end))["totals"]
    assert first["messages"] == 6
    assert second["messages"] == 8
    assert second["tokens"]["total"] == 4285


def test_explicit_day_range_filters(analytics):
    spec = _day_range(0)
    data = analytics.overview(spec)
    totals = data["totals"]
    assert totals["sessions"] == 3
    assert totals["messages"] == 6
    assert totals["tokens"]["input"] == 1450
    assert totals["tokens"]["output"] == 275
    assert totals["tokens"]["cache_read"] == 400
    assert totals["tokens"]["total"] == 1785
    assert totals["recorded_cost"] == pytest.approx(0.032)

    # The next day only contains ses_other.
    next_day = analytics.overview(_day_range(1))["totals"]
    assert next_day["sessions"] == 1
    assert next_day["messages"] == 2
    assert next_day["tokens"]["total"] == 2500


def test_sessions_started_before_range_are_counted_as_active(analytics):
    spec = _day_range(0)
    data = analytics.sessions_list(spec, limit=100)
    # ses_other is not created in this range, so it must not appear in the list.
    assert {item["id"] for item in data["sessions"]} == {"ses_root", "ses_child", "ses_grand"}
    assert data["total"] == 3


def test_models_endpoint(analytics):
    data = analytics.models("all")
    slugs = {item["slug"] for item in data["models"]}
    assert slugs == {
        "openai/gpt-5",
        "anthropic/claude-sonnet-4-5#high",
        "deepseek/deepseek-chat",
        "anthropic/claude-sonnet-4-5",
        "openai/gpt-5-mini#low",
    }
    assert sum(item["calls"] for item in data["models"]) == EXPECTED["model_calls"]
    assert data["model_count"] == 5
    shares = sum(item["share_of_tokens"] for item in data["models"])
    assert shares == pytest.approx(1.0, abs=1e-3)
    assert {item["key"] for item in data["unpriced_models"]} == {"openai/gpt-5", "openai/gpt-5-mini"}
    assert data["totals"]["priced_messages"] == EXPECTED["priced_messages_with_test_pricing"]
    assert len(data["series"]) == 5
    assert len(analytics.models(_day_range(0))["models"]) == 4


def test_models_excludes_user_rows_without_model(analytics):
    for item in analytics.models("all")["models"]:
        assert item["calls"] > 0


def test_agents_endpoint(analytics):
    data = analytics.agents("all")
    agents = {item["agent"]: item for item in data["agents"]}
    assert set(agents) == {"build", "explore", "general", "plan"}
    assert agents["build"]["model_calls"] == 3
    assert agents["build"]["sessions"] == 1
    assert agents["build"]["child_session_invocations"] == 0
    assert agents["build"]["subagent_tool_calls"] == 1
    assert "subagent_invocations_union" not in agents["build"]
    assert agents["build"]["tokens"]["total"] == 1360
    assert agents["explore"]["child_session_invocations"] == 1
    assert agents["explore"]["subagent_tool_calls"] == 0
    assert agents["explore"]["tokens"]["total"] == 370
    assert agents["general"]["child_session_invocations"] == 1
    tools = {tool["name"]: tool["count"] for tool in agents["explore"]["tool_calls"]}
    assert tools == {"grep": 1}

    health = data["delegation_health"]
    assert health["child_session_invocations"] == 2
    assert health["subagent_tool_calls"] == 1
    assert "subagent_invocations_union" not in health
    assert "overlap" in health["note"]
    assert health["delegating_agents"] == ["build"]
    assert data["configured_inventory_available"] is False
    assert data["configured_but_unused"] == []
    assert data["unknown_agent_messages"] == 2


def test_agents_configured_but_unused(analytics):
    settings = dataclasses.replace(
        analytics.settings, known_agents=("build", "explore", "oracle")
    )
    instance = Analytics(analytics.store, analytics.pricing, settings)
    data = instance.agents("all")
    assert data["configured_inventory_available"] is True
    assert data["configured_but_unused"] == ["oracle"]
    assert data["configured_agents"] == ["build", "explore", "oracle"]


def test_projects_endpoint(analytics):
    data = analytics.projects("all")
    projects = {item["id"]: item for item in data["projects"]}
    assert projects["proj_alpha"]["sessions"] == 3
    assert projects["proj_alpha"]["child_sessions"] == 2
    assert projects["proj_alpha"]["tokens"]["total"] == 1785
    assert projects["proj_beta"]["sessions"] == 1
    assert projects["proj_beta"]["tokens"]["total"] == 2500
    assert projects["proj_alpha"]["models"]
    assert set(projects["proj_alpha"]["agents"]) == {"build", "explore", "general"}
    assert data["all_projects"]


def test_sessions_filters_and_pagination(analytics):
    all_sessions = analytics.sessions_list("all", limit=100)
    assert all_sessions["total"] == 4
    assert [item["id"] for item in all_sessions["sessions"]] == [
        "ses_other",
        "ses_grand",
        "ses_child",
        "ses_root",
    ]

    by_project = analytics.sessions_list("all", project="beta")
    assert [item["id"] for item in by_project["sessions"]] == ["ses_other"]

    by_agent = analytics.sessions_list("all", agent="explore")
    assert [item["id"] for item in by_agent["sessions"]] == ["ses_child"]

    by_model = analytics.sessions_list("all", model="deepseek")
    assert [item["id"] for item in by_model["sessions"]] == ["ses_child"]

    # Titles are off by default, so free-text search covers ids/agents/models/projects.
    search = analytics.sessions_list("all", q="ses_other")
    assert [item["id"] for item in search["sessions"]] == ["ses_other"]
    assert analytics.sessions_list("all")["titles_enabled"] is False
    assert all(item["title"] is None for item in all_sessions["sessions"])

    page = analytics.sessions_list("all", limit=2, offset=1)
    assert page["total"] == 4
    assert len(page["sessions"]) == 2
    assert page["has_more"] is True
    assert page["offset"] == 1

    last_page = analytics.sessions_list("all", limit=2, offset=2)
    assert last_page["has_more"] is False

    by_tokens = analytics.sessions_list("all", sort="tokens")
    assert by_tokens["sessions"][0]["id"] == "ses_other"
    assert by_tokens["sessions"][-1]["id"] == "ses_grand"


def test_sessions_limit_is_capped(analytics):
    data = analytics.sessions_list("all", limit=100000)
    assert data["limit"] == 500


def test_session_detail(analytics):
    detail = analytics.session_detail("ses_root")
    assert detail is not None
    session = detail["session"]
    assert session["id"] == "ses_root"
    assert session["agent"] == "build"
    assert session["model"]["key"] == "anthropic/claude-sonnet-4-5"
    assert session["model"]["variant"] == "high"
    assert session["child_count"] == 1
    assert session["depth"] == 0

    assert [item["id"] for item in detail["timeline"]] == [
        "msg_u1",
        "msg_a1",
        "msg_a2",
        "msg_a3",
    ]
    timeline = {item["id"]: item for item in detail["timeline"]}
    assert timeline["msg_a1"]["model_changed"] is False
    assert timeline["msg_a2"]["agent_changed"] is False
    assert timeline["msg_a3"]["model_changed"] is False
    assert timeline["msg_a3"]["variant_changed"] is True  # variant high -> none
    assert timeline["msg_a2"]["subagent_calls"] == 1
    assert [tool["name"] for tool in timeline["msg_a2"]["tools"]] == ["subagent"]

    assert [child["id"] for child in detail["children"]] == ["ses_child", "ses_grand"]
    assert [child["relative_depth"] for child in detail["children"]] == [1, 2]
    assert detail["tool_summary"] == [
        {"name": "read", "count": 1},
        {"name": "subagent", "count": 1},
    ]
    assert detail["recorded_session"]["cost"] == pytest.approx(0.025)

    child_detail = analytics.session_detail("ses_child")
    assert child_detail["ancestors"][0]["id"] == "ses_root"
    assert [child["id"] for child in child_detail["children"]] == ["ses_grand"]
    assert child_detail["session"]["is_child"] is True
    assert child_detail["session"]["depth"] == 1


def test_session_detail_unknown(analytics):
    assert analytics.session_detail("does-not-exist") is None


def test_usage_endpoint(analytics):
    data = analytics.usage("all")
    assert data["sessions"] == 4
    assert data["tokens_per_session"]["count"] == 4
    assert data["tokens_per_session"]["median"] == pytest.approx(865.0)
    assert data["tokens_per_session"]["max"] == 2500
    assert data["tokens_per_session"]["min"] == 55
    assert data["input_output_ratio"] == pytest.approx(3450 / 775, abs=1e-3)
    assert data["cache"]["hit_rate"] == pytest.approx(1400 / 4850, abs=1e-3)
    assert data["cache"]["prompt_tokens"] == 4950
    assert data["model_switching"]["total_switches"] == 0
    assert data["model_switching"]["variant_switches"] == 1
    assert data["model_switching"]["sessions_with_multiple_calls"] == 1

    tools = {item["name"]: item for item in data["tool_usage"]}
    assert tools["read"]["count"] == 1
    assert tools["subagent"]["count"] == 1

    assert data["heavy_sessions"][0]["id"] == "ses_other"
    assert data["heavy_sessions"][0]["tokens_total"] == 2500
    session_buckets = {item["bucket"]: item["count"] for item in data["distributions"]["session_tokens"]}
    assert session_buckets["0"] == 0
    assert session_buckets["1-1k"] == 2  # 370, 55
    assert session_buckets["1k-10k"] == 2  # 1360, 2500


def test_trends_day_and_week(analytics):
    daily = analytics.trends("all", "day")
    assert daily["bucket"] == "day"
    assert [item["date"] for item in daily["series"]] == [
        local_date(BASE_MS).isoformat(),
        (local_date(BASE_MS) + timedelta(days=1)).isoformat(),
    ]
    assert daily["series"][0]["messages"] == 6
    assert daily["series"][0]["model_calls"] == 5
    assert daily["totals"]["messages"] == 8

    weekly = analytics.trends("all", "week")
    assert len(weekly["series"]) == 1
    assert weekly["series"][0]["messages"] == 8
    assert weekly["series"][0]["tokens"]["total"] == EXPECTED["tokens"]["total"]

    with pytest.raises(Exception):
        analytics.trends("all", "month")


def test_delegation_graph(analytics):
    data = analytics.delegation("all")
    nodes = {node["id"]: node for node in data["nodes"]}
    assert set(nodes) == {"ses_root", "ses_child", "ses_grand", "ses_other"}
    assert nodes["ses_grand"]["depth"] == 2
    assert nodes["ses_child"]["parent_id"] == "ses_root"
    assert edges_are(data["edges"]) == {("ses_root", "ses_child"), ("ses_child", "ses_grand")}
    stats = data["stats"]
    assert stats["child_session_invocations"] == 2
    assert stats["subagent_tool_calls"] == 1
    assert "subagent_invocations_union" not in stats
    assert stats["max_depth"] == 2
    assert stats["roots"] == 2
    assert stats["depth_histogram"] == {"0": 2, "1": 1, "2": 1}
    assert stats["average_fanout"] == pytest.approx(1.0)


def edges_are(edges):
    return {(edge["parent"], edge["child"]) for edge in edges}


def test_delegation_range_keeps_ancestors(analytics):
    spec = _day_range(1)
    data = analytics.delegation(spec)
    # Only ses_other is in range; no ancestors exist for it.
    assert [node["id"] for node in data["nodes"]] == ["ses_other"]
    assert data["edges"] == []


def test_pricing_report(analytics):
    data = analytics.pricing_report("all")
    assert data["model_count"] == 2
    assert data["currency"] == "USD"
    assert data["unit"] == "per_million_tokens"
    assert data["coverage"]["messages_with_tokens"] == 6
    assert data["coverage"]["priced_messages"] == 4
    assert data["coverage"]["unpriced_messages"] == 2
    assert data["coverage"]["priced_share"] == pytest.approx(4 / 6, abs=1e-4)
    unpriced = {item["key"] for item in data["coverage"]["unpriced_models"]}
    assert unpriced == {"openai/gpt-5", "openai/gpt-5-mini"}


def test_meta_and_config(analytics):
    meta = analytics.meta()
    assert meta["schema_version"] == "v2"
    assert meta["counts"]["sessions"] == 4
    assert meta["counts"]["messages"] == 8
    assert meta["freshness"]["last_ingest_status"] == "ok"
    assert meta["read_only_source"] is True
    assert meta["source"]["exists"] is True
    assert meta["pricing"]["configured_models"] == 2
    assert meta["accounting"]

    config = analytics.config()
    assert config["privacy"]["stores_message_text"] is False
    assert config["privacy"]["stores_tool_payloads"] is False
    assert config["privacy"]["network_access"] is False
    assert config["settings"]["store_path"] == str(analytics.store.path)
    assert config["accounting_rules"]


def test_titles_are_withheld_by_default(analytics):
    import json

    assert analytics.settings.store_titles is False
    session = analytics.session_detail("ses_grand")
    assert session["session"]["title"] is None
    assert session["titles_enabled"] is False
    payload = json.dumps(analytics.bundle("all"))
    assert SECRET_TITLE not in payload
    assert all(node["title"] is None for node in analytics.delegation("all")["nodes"])


def test_stored_titles_are_withheld_when_the_flag_is_off(
    titles_store_path, settings, pricing_file
):
    """An index that contains titles must still hide them if the flag is off."""
    from opencode_observatory.costs import load_pricing

    instance = Analytics(
        Store.open_readonly(titles_store_path),
        pricing=load_pricing(pricing_file),
        settings=settings,
    )
    try:
        assert settings.store_titles is False
        assert instance.session_detail("ses_grand")["session"]["title"] is None
        assert instance.sessions_list("all")["titles_enabled"] is False
        import json

        assert SECRET_TITLE not in json.dumps(instance.bundle("all"))
    finally:
        instance.close()


def test_titles_are_visible_when_opted_in(titles_store_path, titles_settings, pricing_file):
    from opencode_observatory.costs import load_pricing

    instance = Analytics(
        Store.open_readonly(titles_store_path),
        pricing=load_pricing(pricing_file),
        settings=titles_settings,
    )
    try:
        assert instance.settings.store_titles is True
        detail = instance.session_detail("ses_grand")
        assert detail["session"]["title"] == SECRET_TITLE
        assert detail["titles_enabled"] is True
        sessions = instance.sessions_list("all")["sessions"]
        assert any(item["title"] == SECRET_TITLE for item in sessions)
        assert instance.sessions_list("all", q="SECRET-SESSION-TITLE")["total"] == 1
        import json

        assert SECRET_TITLE in json.dumps(instance.bundle("all"))
    finally:
        instance.close()


def test_invalid_range(analytics):
    with pytest.raises(UnknownRangeError):
        analytics.overview("yesterday")
    with pytest.raises(ValueError):
        analytics.overview("2026-02-02..2026-01-01")


def test_empty_index_endpoints_do_not_crash(tmp_path: Path, empty_store: Path, settings):
    store = Store.open_readonly(empty_store)
    instance = Analytics(store, PricingTable.empty(), settings)
    try:
        overview = instance.overview("all")
        assert overview["totals"]["sessions"] == 0
        assert overview["totals"]["tokens"]["total"] == 0
        assert overview["totals"]["recorded_cost"] is None
        assert overview["totals"]["estimated_cost"] is None
        assert instance.models("all")["models"] == []
        assert instance.agents("all")["agents"] == []
        assert instance.projects("all")["projects"] == []
        assert instance.usage("all")["heavy_sessions"] == []
        assert instance.trends("all")["series"] == []
        assert instance.delegation("all")["nodes"] == []
        assert instance.sessions_list("all")["total"] == 0
    finally:
        instance.close()


def test_untimed_records_only_in_all_range(tmp_path: Path, source_db: Path, settings):
    import sqlite3

    connection = sqlite3.connect(str(source_db))
    try:
        connection.execute(
            "INSERT INTO session_v2(id, project_id, title, agent, model, cost, time_created, time_updated)"
            " VALUES('ses_untimed', 'proj_alpha', 'Untimed', 'build', '{}', 0, NULL, NULL)"
        )
        connection.execute(
            "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data)"
            " VALUES('msg_untimed', 'ses_untimed', 'assistant', 1, NULL, NULL, ?)",
            (
                '{"agent":"build","model":{"id":"m","providerID":"p"},'
                '"tokens":{"input":7,"output":3,"reasoning":0,"cache":{"read":0,"write":0}},'
                '"content":[]}',
            ),
        )
        connection.commit()
    finally:
        connection.close()

    from opencode_observatory.ingest import ingest
    from opencode_observatory.costs import load_pricing

    store_path = tmp_path / "untimed-store.db"
    ingest(source_db, store_path)
    store = Store.open_readonly(store_path)
    instance = Analytics(store, load_pricing(settings.pricing_path), settings)
    try:
        all_range = instance.overview("all")
        assert all_range["totals"]["sessions"] == 5
        assert all_range["totals"]["tokens"]["input"] == 3457
        bounded = instance.overview(_day_range(0))
        assert bounded["totals"]["sessions"] == 3
        assert bounded["untimed"]["sessions_excluded"] == 1
        assert bounded["untimed"]["messages_excluded"] == 1
    finally:
        instance.close()
