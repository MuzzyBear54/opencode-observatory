"""Accounting invariants: message-based totals, no double counting, category split."""

from __future__ import annotations

import pytest

from fixture_db import BASE_MS, DAY_MS, EXPECTED
from opencode_observatory.analytics import Bucket
from opencode_observatory.costs import Estimation
from opencode_observatory.model import NormalizedMessage, TokenUsage


def test_global_totals_match_expected(analytics):
    overview = analytics.overview("all")
    totals = overview["totals"]
    assert totals["sessions"] == EXPECTED["sessions"]
    assert totals["root_sessions"] == EXPECTED["root_sessions"]
    assert totals["child_sessions"] == EXPECTED["child_sessions"]
    assert totals["projects"] == EXPECTED["projects"]
    assert totals["messages"] == EXPECTED["messages"]
    assert totals["assistant_messages"] == EXPECTED["assistant_messages"]
    assert totals["user_messages"] == EXPECTED["user_messages"]
    assert totals["model_calls"] == EXPECTED["model_calls"]
    assert totals["tool_calls"] == EXPECTED["tool_calls"]
    assert totals["child_session_invocations"] == EXPECTED["child_sessions"]
    assert totals["subagent_tool_calls"] == EXPECTED["subagent_tool_calls"]
    assert "subagent_invocations_union" not in totals
    assert "overlap" in totals["subagent_evidence_note"]
    assert totals["tokens"]["input"] == EXPECTED["tokens"]["input"]
    assert totals["tokens"]["output"] == EXPECTED["tokens"]["output"]
    assert totals["tokens"]["reasoning"] == EXPECTED["tokens"]["reasoning"]
    assert totals["tokens"]["cache_read"] == EXPECTED["tokens"]["cache_read"]
    assert totals["tokens"]["cache_write"] == EXPECTED["tokens"]["cache_write"]
    assert totals["tokens"]["total"] == EXPECTED["tokens"]["total"]


def test_global_totals_equal_sum_over_message_rows(analytics):
    """Global totals must equal an independent SQL sum over message rows."""
    totals = analytics.overview("all")["totals"]
    tokens = TokenUsage()
    for row in analytics.store.connection.execute(
        "SELECT tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
        "tokens_cache_write FROM messages"
    ):
        tokens = tokens + TokenUsage(
            input=row[0], output=row[1], reasoning=row[2], cache_read=row[3], cache_write=row[4]
        )
    row_count = analytics.store.connection.execute(
        "SELECT COUNT(*) FROM messages"
    ).fetchone()[0]
    assistant_count = analytics.store.connection.execute(
        "SELECT COUNT(*) FROM messages WHERE role = 'assistant'"
    ).fetchone()[0]
    assert totals["messages"] == row_count
    assert totals["model_calls"] == assistant_count
    assert totals["tokens"] == tokens.to_dict()


def test_cache_tokens_are_not_folded_into_input_or_output(analytics):
    tokens = analytics.overview("all")["totals"]["tokens"]
    assert tokens["input"] == 3450
    assert tokens["output"] == 775
    assert tokens["reasoning"] == 60
    assert tokens["total"] == 3450 + 775 + 60
    assert tokens["cache_read"] == 1400
    assert tokens["cache_write"] == 100
    assert tokens["total"] != tokens["input"] + tokens["output"] + tokens["reasoning"] + 1500
    assert tokens["cache_total"] == 1500
    assert tokens["prompt_total"] == tokens["input"] + 1500


def test_child_session_tokens_not_added_to_parent(analytics):
    parent = analytics.session_detail("ses_root")["totals"]
    expected = EXPECTED["root_message_tokens"]
    assert parent["messages"] == 4
    assert parent["tokens"]["input"] == expected["input"]
    assert parent["tokens"]["output"] == expected["output"]
    assert parent["tokens"]["reasoning"] == expected["reasoning"]
    assert parent["tokens"]["cache_read"] == expected["cache_read"]
    assert parent["tokens"]["cache_write"] == expected["cache_write"]
    assert parent["tokens"]["total"] == expected["total"]

    child = analytics.session_detail("ses_child")["totals"]
    assert child["tokens"]["total"] == 370
    # Parent + child + grandchild + other == global; nothing is double counted.
    totals = analytics.overview("all")["totals"]["tokens"]
    summed = parent["tokens"]["total"] + child["tokens"]["total"]
    grand = analytics.session_detail("ses_grand")["totals"]["tokens"]["total"]
    other = analytics.session_detail("ses_other")["totals"]["tokens"]["total"]
    assert summed + grand + other == totals["total"]


def test_each_message_belongs_to_exactly_one_session(analytics):
    total = 0
    for session in analytics.sessions:
        detail = analytics.session_detail(session.id)
        total += detail["totals"]["messages"]
    assert total == EXPECTED["messages"]


def test_session_v2_aggregates_are_not_summed_with_messages(analytics):
    overview = analytics.overview("all")
    cross = overview["cross_check"]
    assert overview["totals"]["recorded_cost"] == pytest.approx(EXPECTED["recorded_cost"])
    assert cross["recorded_session_cost"] == pytest.approx(EXPECTED["recorded_session_cost"])
    assert cross["recorded_session_cost"] != overview["totals"]["recorded_cost"]
    assert cross["recorded_session_tokens"]["total"] == EXPECTED["recorded_session_tokens"]["total"]
    assert cross["recorded_session_tokens"]["total"] != overview["totals"]["tokens"]["total"]
    assert "never summed" in cross["note"]


def test_recorded_cost_unknown_is_not_zero(analytics):
    totals = analytics.overview("all")["totals"]
    assert totals["recorded_cost"] == pytest.approx(EXPECTED["recorded_cost"])
    assert totals["recorded_cost_messages"] == EXPECTED["recorded_cost_known_messages"]
    assert totals["recorded_cost_unknown_messages"] == EXPECTED["recorded_cost_unknown_messages"]

    detail = analytics.session_detail("ses_root")
    assert detail["session"]["recorded_cost"] == pytest.approx(0.030)  # 0.010 + 0.020; a3 unknown
    assert detail["recorded_session"]["cost"] == pytest.approx(0.025)  # session_v2 aggregate
    timeline = {item["id"]: item for item in detail["timeline"]}
    assert timeline["msg_a3"]["cost_known"] is False
    assert timeline["msg_a3"]["cost_recorded"] is None
    assert timeline["msg_a3"]["tokens"]["total"] == 110


def test_estimated_cost_math(analytics):
    totals = analytics.overview("all")["totals"]
    assert totals["priced_messages"] == EXPECTED["priced_messages_with_test_pricing"]
    assert totals["unpriced_messages"] == EXPECTED["unpriced_messages_with_test_pricing"]

    expected = (
        (400 * 3.0 + 100 * 15.0 + 100 * 0.3 + 20 * 3.75)
        + (600 * 3.0 + 100 * 15.0 + 50 * 15.0 + 300 * 0.3 + 80 * 3.75)
        + (100 * 3.0 + 10 * 15.0)
        + (300 * 0.27 + 60 * 1.1 + 10 * 1.1)
    ) / 1_000_000.0
    assert totals["estimated_cost"] == pytest.approx(expected)
    assert totals["estimated_cost"] == pytest.approx(EXPECTED["estimated_cost_with_test_pricing"])


def test_duration_uses_min_created_and_max_completed(analytics):
    totals = analytics.overview("all")["totals"]
    assert totals["first_message_ms"] == BASE_MS + 1000  # user msg_u1
    assert totals["last_completed_ms"] == BASE_MS + DAY_MS + 500_000
    assert totals["duration_ms"] == DAY_MS + 499_000  # max completed - min created


def test_unfinished_scope_has_unknown_duration_and_created_start():
    """Completed is required; created supplies only the start of the span."""
    bucket = Bucket()
    bucket.add(
        NormalizedMessage(
            id="msg_unfinished",
            session_id="ses",
            role="assistant",
            time_created=BASE_MS,
            time_completed=None,
        ),
        Estimation(cost=None),
    )
    assert bucket.duration_ms is None
    assert bucket.to_dict()["duration_ms"] is None

    bucket.add(
        NormalizedMessage(
            id="msg_finished",
            session_id="ses",
            role="assistant",
            time_created=BASE_MS + 5_000,
            time_completed=BASE_MS + 8_000,
        ),
        Estimation(cost=None),
    )
    # Start is the earliest created (BASE_MS), endpoint is the completed
    # timestamp (BASE_MS + 8_000): 8_000, not 3_000.
    assert bucket.duration_ms == 8_000
    assert bucket.duration_ms != 3_000

    bucket.add(
        NormalizedMessage(
            id="msg_later",
            session_id="ses",
            role="assistant",
            time_created=BASE_MS + 10_000,
            time_completed=BASE_MS + 20_000,
        ),
        Estimation(cost=None),
    )
    assert bucket.duration_ms == 20_000  # max completed - min created


def test_duration_start_is_created_and_end_is_completed():
    bucket = Bucket()
    bucket.add(
        NormalizedMessage(
            id="first",
            session_id="ses",
            role="assistant",
            time_created=BASE_MS + 100,
            time_completed=BASE_MS + 1_000,
        ),
        Estimation(cost=None),
    )
    bucket.add(
        NormalizedMessage(
            id="second",
            session_id="ses",
            role="assistant",
            time_created=BASE_MS + 5_000,
            time_completed=BASE_MS + 6_100,
        ),
        Estimation(cost=None),
    )
    # min created = +100, max completed = +6,100 => 6,000.  A completion-only
    # span would incorrectly report 5,100.
    assert bucket.duration_ms == 6_000
    assert bucket.duration_ms != 5_100
