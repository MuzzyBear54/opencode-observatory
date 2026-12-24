"""Google expenditure tests.

Synthetic Google messages cover all three spend sources: provider-recorded
cost, pricing-estimate only, and unpriced tokens (unknown, never zero).  The
fixture also gives every synthetic session a large recorded session aggregate so
the tests fail if session aggregates are ever mixed into message spend.
"""

from __future__ import annotations

import calendar
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

import pytest

from fixture_db import BASE_MS, SECRET_PROMPT, build_v2_database
from opencode_observatory.analytics import Analytics
from opencode_observatory.config import Settings
from opencode_observatory.costs import load_pricing
from opencode_observatory.ingest import ingest
from opencode_observatory.server import make_server
from opencode_observatory.store import Store
from opencode_observatory.timeutil import local_date, now_ms

REPO_ROOT = Path(__file__).resolve().parents[1]

GOOGLE_PRICING = {
    "unit": "per_million_tokens",
    "currency": "USD",
    "models": {
        "google/gemini-4-neon": {
            "input": 3.0,
            "output": 15.0,
            "cache_read": 0.15,
            "cache_write": 0.0,
        }
    },
}


def _day_range(offset_days: int = 0) -> str:
    day = local_date(BASE_MS) + timedelta(days=offset_days)
    return "%s..%s" % (day.isoformat(), day.isoformat())


def _model_json(provider: str, model: str, variant: str | None = None) -> str:
    return json.dumps({"id": model, "providerID": provider, "variant": variant})


def _message_data(
    agent: str,
    provider: str,
    model: str,
    variant,
    cost,
    tokens,
    created: int,
) -> str:
    payload = {
        "agent": agent,
        "model": {"id": model, "providerID": provider, "variant": variant},
        "time": {"created": created, "streamed": created + 100, "completed": created + 1000},
        "tokens": {
            "input": tokens.get("input", 0),
            "output": tokens.get("output", 0),
            "reasoning": tokens.get("reasoning", 0),
            "cache": {
                "read": tokens.get("cache_read", 0),
                "write": tokens.get("cache_write", 0),
            },
        },
        "content": [{"type": "text", "text": SECRET_PROMPT}],
        "finish": "stop",
    }
    if cost is not None:
        payload["cost"] = cost
    return json.dumps(payload)


def _insert_google_rows(path: Path) -> None:
    """Add four Google sessions and five Google messages to a V2 fixture DB."""
    connection = sqlite3.connect(str(path))
    try:
        sessions = [
            # (id, agent, provider, model, variant, created)
            ("ses_g_a", "the_project_advisor", "google", "gemini-4-neon", "medium", BASE_MS),
            ("ses_g_b", "the_project_advisor", "google", "gemini-4-neon", "high", BASE_MS + 1000),
            ("ses_g_c", "the_critical_verifier", "google", "gemini-4-neon", "high", BASE_MS + 2000),
            ("ses_g_d", "the_researcher", "google", "gemini-4-argon", None, BASE_MS + 3000),
        ]
        for session_id, agent, provider, model, variant, created in sessions:
            connection.execute(
                "INSERT INTO session_v2("
                "id, project_id, workspace_id, parent_id, title, agent, model, cost, "
                "tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, "
                "time_created, time_updated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id,
                    "proj_alpha",
                    "ws_1",
                    None,
                    "Google synthetic session",
                    agent,
                    _model_json(provider, model, variant),
                    # Deliberately huge recorded session aggregates: they must
                    # never be added to message spend.
                    99.0,
                    999_999,
                    999_999,
                    999_999,
                    999_999,
                    999_999,
                    created,
                    created + 60_000,
                ),
            )

        messages = [
            # Recorded cost is preferred over the estimate.
            (
                "msg_g_recorded",
                "ses_g_a",
                1,
                BASE_MS + 10_000,
                _message_data(
                    "the_project_advisor", "google", "gemini-4-neon", "medium", 0.50,
                    {"input": 100_000, "output": 20_000, "reasoning": 5_000,
                     "cache_read": 25_000},
                    BASE_MS + 10_000,
                ),
            ),
            # Estimated only: 100k input * $3 + 10k output * $15 = $0.45.
            (
                "msg_g_estimated",
                "ses_g_a",
                2,
                BASE_MS + 20_000,
                _message_data(
                    "the_project_advisor", "google", "gemini-4-neon", "medium", None,
                    {"input": 100_000, "output": 10_000, "cache_write": 5},
                    BASE_MS + 20_000,
                ),
            ),
            # Estimated only: 10k input * $3 + 10k output * $15 = $0.18.
            (
                "msg_g_estimated_high",
                "ses_g_b",
                1,
                BASE_MS + 30_000,
                _message_data(
                    "the_project_advisor", "google", "gemini-4-neon", "high", None,
                    {"input": 10_000, "output": 10_000},
                    BASE_MS + 30_000,
                ),
            ),
            # Recorded cost on a second variant.
            (
                "msg_g_recorded_high",
                "ses_g_c",
                1,
                BASE_MS + 40_000,
                _message_data(
                    "the_critical_verifier", "google", "gemini-4-neon", "high", 0.07,
                    {"input": 5_000, "output": 1_000},
                    BASE_MS + 40_000,
                ),
            ),
            # Unpriced model: 10k + 2k = 12k unknown tokens, never zero dollars.
            (
                "msg_g_unknown",
                "ses_g_d",
                1,
                BASE_MS + 50_000,
                _message_data(
                    "the_researcher", "google", "gemini-4-argon", None, None,
                    {"input": 10_000, "output": 2_000},
                    BASE_MS + 50_000,
                ),
            ),
        ]
        for message_id, session_id, seq, created, data in messages:
            connection.execute(
                "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
                "VALUES(?,?,?,?,?,?,?)",
                (message_id, session_id, "assistant", seq, created, created, data),
            )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def google_env(tmp_path: Path):
    source = build_v2_database(tmp_path / "opencode.db")
    _insert_google_rows(source)
    pricing = tmp_path / "google-pricing.json"
    pricing.write_text(json.dumps(GOOGLE_PRICING), encoding="utf-8")
    store = tmp_path / "google-observatory.db"
    ingest(source_path=source, store_path=store)
    return {"source": source, "pricing": pricing, "store": store}


def _open_analytics(env, allowance: float = 10.0) -> Analytics:
    settings = Settings.from_env(
        source_db=env["source"],
        store_path=env["store"],
        pricing_path=env["pricing"],
        web_dir=REPO_ROOT / "web",
        store_titles=False,
        google_allowance_usd=allowance,
    )
    return Analytics(
        Store.open_readonly(env["store"]),
        pricing=load_pricing(env["pricing"]),
        settings=settings,
    )


def test_google_spend_totals_quality_and_unknowns(google_env):
    instance = _open_analytics(google_env)
    try:
        data = instance.google(_day_range(0))
    finally:
        instance.close()

    assert data["available"] is True
    assert data["messages"] == 5
    assert data["model_calls"] == 5
    assert data["allowance_usd"] == pytest.approx(10.0)
    assert data["allowance_source"] == "configured"

    # 0.50 recorded + 0.07 recorded + 0.45 estimated + 0.18 estimated.
    assert data["spent_usd"] == pytest.approx(1.20)
    assert data["remaining_usd"] == pytest.approx(8.80)
    assert data["remaining_display_usd"] == pytest.approx(8.80)
    assert data["spend_source"] == {"reported": 2, "estimated": 2, "unknown": 1}
    assert data["cost_quality"] == "mixed"
    assert "provider-recorded" in data["cost_quality_definition"]
    assert data["priced_share"] == pytest.approx(4 / 5)

    # The unpriced model contributes tokens, never a dollar value.
    assert data["unknown_messages"] == 1
    assert data["unknown_tokens"] == 12_000

    # Session aggregates in the source are 4 x $99; they are ignored.
    assert data["spent_usd"] < 2.0
    assert SECRET_PROMPT not in json.dumps(data)
    connection = sqlite3.connect(str(google_env["source"]))
    try:
        recorded_session_total = connection.execute(
            "SELECT SUM(cost) FROM session_v2 WHERE id LIKE 'ses_g_%'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert recorded_session_total == pytest.approx(396.0)


def test_google_session_median_and_p90_exclude_unknown(google_env):
    instance = _open_analytics(google_env)
    try:
        data = instance.google(_day_range(0))
    finally:
        instance.close()

    sessions = data["sessions"]
    assert sessions["count"] == 4
    assert sessions["with_known_spend"] == 3
    assert sessions["unknown_only"] == 1
    # Known session spend: 0.95, 0.18, 0.07 -> median 0.18, p90 0.796.
    assert sessions["median_spend_usd"] == pytest.approx(0.18)
    assert sessions["p90_spend_usd"] == pytest.approx(0.796)


def test_google_agent_model_and_variant_grouping(google_env):
    instance = _open_analytics(google_env)
    try:
        data = instance.google(_day_range(0))
    finally:
        instance.close()

    agents = {item["agent"]: item for item in data["by_agent"]}
    assert agents["the_project_advisor"]["spend_usd"] == pytest.approx(1.13)
    assert agents["the_critical_verifier"]["spend_usd"] == pytest.approx(0.07)
    assert agents["the_researcher"]["spend_usd"] is None
    assert agents["the_researcher"]["unknown_messages"] == 1

    models = {item["slug"]: item for item in data["by_model"]}
    assert models["google/gemini-4-neon#medium"]["spend_usd"] == pytest.approx(0.95)
    assert models["google/gemini-4-neon#high"]["spend_usd"] == pytest.approx(0.25)
    assert models["google/gemini-4-argon"]["spend_usd"] is None
    assert models["google/gemini-4-neon#medium"]["variant"] == "medium"

    variants = {item["variant"]: item for item in data["by_variant"]}
    assert variants["medium"]["spend_usd"] == pytest.approx(0.95)
    assert variants["high"]["spend_usd"] == pytest.approx(0.25)
    assert variants["none"]["spend_usd"] is None

    # Group sums reconcile with the message total, proving no session total was
    # added on top of the message rows.
    for key in ("by_agent", "by_model", "by_variant"):
        known = sum(
            item["spend_usd"] for item in data[key] if item["spend_usd"] is not None
        )
        assert known == pytest.approx(data["spent_usd"])


def test_google_projection_is_labelled_and_not_fabricated(google_env):
    instance = _open_analytics(google_env)
    try:
        data = instance.google(_day_range(0))
    finally:
        instance.close()

    projection = data["projection"]
    assert projection["label"] == "projection (estimated)"
    assert projection["available"] is True
    assert projection["daily_average_usd"] == pytest.approx(1.20)
    assert projection["weekly_usd"] == pytest.approx(8.40)
    assert "selected range" in projection["basis"]

    assert data["budget_events"] == []
    assert data["ledger_available"] is False
    assert "ledger" in data["ledger_note"].lower()
    assert "not ingested" in data["ledger_note"].lower()


def test_google_remaining_keeps_raw_negative_but_floors_display(google_env):
    instance = _open_analytics(google_env, allowance=0.5)
    try:
        data = instance.google(_day_range(0))
    finally:
        instance.close()

    assert data["spent_usd"] == pytest.approx(1.20)
    assert data["remaining_usd"] == pytest.approx(-0.70)
    assert data["remaining_display_usd"] == 0.0


def test_google_month_end_projection_uses_current_month(tmp_path: Path):
    now = now_ms()
    source = build_v2_database(tmp_path / "opencode.db")
    connection = sqlite3.connect(str(source))
    try:
        created = now - 1000
        connection.execute(
            "INSERT INTO session_v2(id, project_id, agent, model, cost, tokens_input, "
            "tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, "
            "time_created, time_updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "ses_g_now",
                "proj_alpha",
                "the_project_advisor",
                _model_json("google", "gemini-4-neon", "medium"),
                99.0,
                999_999,
                0,
                0,
                0,
                0,
                created,
                created,
            ),
        )
        connection.execute(
            "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "msg_g_now",
                "ses_g_now",
                "assistant",
                1,
                created,
                created,
                _message_data(
                    "the_project_advisor", "google", "gemini-4-neon", "medium", 0.10,
                    {"input": 1_000, "output": 100}, created,
                ),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    pricing = tmp_path / "google-pricing.json"
    pricing.write_text(json.dumps(GOOGLE_PRICING), encoding="utf-8")
    store = tmp_path / "google-observatory.db"
    ingest(source_path=source, store_path=store)
    env = {"source": source, "pricing": pricing, "store": store}
    instance = _open_analytics(env)
    try:
        data = instance.google("all")
    finally:
        instance.close()

    today = local_date(now)
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    expected_month_end = 0.10 / today.day * days_in_month
    # API money values are rounded to six decimals.
    assert data["projection"]["month_end_usd"] == pytest.approx(expected_month_end, abs=1e-6)
    assert "month_end" in data["projection"]["basis"]
    assert data["spent_usd"] == pytest.approx(0.10)


def test_google_empty_range_is_unknown_not_zero(analytics):
    data = analytics.google("all")

    assert data["available"] is False
    assert data["messages"] == 0
    assert data["spent_usd"] is None
    assert data["remaining_usd"] is None
    assert data["remaining_display_usd"] is None
    assert data["cost_quality"] == "unknown"
    assert data["priced_share"] is None
    assert data["unknown_messages"] == 0
    assert data["unknown_tokens"] == 0
    assert data["by_agent"] == []
    assert data["by_model"] == []
    assert data["by_variant"] == []
    assert data["sessions"]["count"] == 0
    assert data["sessions"]["median_spend_usd"] is None
    assert data["sessions"]["p90_spend_usd"] is None
    assert data["projection"]["available"] is False
    assert data["projection"]["daily_average_usd"] is None
    assert data["projection"]["weekly_usd"] is None
    assert data["projection"]["month_end_usd"] is None
    assert "no projection is fabricated" in data["projection"]["basis"].lower()
    assert data["budget_events"] == []
    assert data["ledger_available"] is False


def test_google_allowance_config_and_env(monkeypatch, source_db, store_path, pricing_file):
    monkeypatch.setenv("OPENCODE_OBSERVATORY_GOOGLE_ALLOWANCE_USD", "25.5")
    settings = Settings.from_env(
        source_db=source_db, store_path=store_path, pricing_path=pricing_file
    )
    assert settings.google_allowance_usd == pytest.approx(25.5)
    assert settings.to_dict()["google_allowance_usd"] == pytest.approx(25.5)

    explicit = Settings.from_env(
        source_db=source_db,
        store_path=store_path,
        pricing_path=pricing_file,
        google_allowance_usd=3.0,
    )
    assert explicit.google_allowance_usd == pytest.approx(3.0)

    monkeypatch.setenv("OPENCODE_OBSERVATORY_GOOGLE_ALLOWANCE_USD", "not-a-number")
    fallback = Settings.from_env(
        source_db=source_db, store_path=store_path, pricing_path=pricing_file
    )
    assert fallback.google_allowance_usd == 10.0


def test_google_api_route_and_error_convention(google_env):
    settings = Settings.from_env(
        source_db=google_env["source"],
        store_path=google_env["store"],
        pricing_path=google_env["pricing"],
        web_dir=REPO_ROOT / "web",
        google_allowance_usd=10.0,
    )
    server = make_server(
        "127.0.0.1", 0, settings=settings, pricing_path=google_env["pricing"]
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        with urllib.request.urlopen(
            base + "/api/google?range=" + _day_range(0), timeout=15
        ) as response:
            assert response.status == 200
            body = json.loads(response.read().decode("utf-8"))
        assert body["spent_usd"] == pytest.approx(1.20)
        assert body["allowance_usd"] == pytest.approx(10.0)
        assert body["range"]["spec"] == _day_range(0)
        assert SECRET_PROMPT not in json.dumps(body)

        with urllib.request.urlopen(base + "/api", timeout=15) as response:
            endpoints = json.loads(response.read().decode("utf-8"))["endpoints"]
        assert "/api/google" in endpoints

        with urllib.request.urlopen(base + "/api/config", timeout=15) as response:
            config = json.loads(response.read().decode("utf-8"))
        assert config["settings"]["google_allowance_usd"] == pytest.approx(10.0)
        assert config["google"]["allowance_usd"] == pytest.approx(10.0)
        assert config["google"]["ledger_available"] is False

        try:
            urllib.request.urlopen(base + "/api/google?range=yesterday", timeout=15)
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            error = json.loads(exc.read().decode("utf-8"))
            assert error["error"] == "invalid_range"
        else:  # pragma: no cover - defensive
            raise AssertionError("invalid range must return HTTP 400")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
