"""Pricing engine tests: math, fallbacks, precedence, unknown models, config errors."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fixture_db import EXPECTED, TEST_PRICING
from opencode_observatory.adapters.sqlite_storage import SqliteStorage
from opencode_observatory.costs import ModelPrice, PricingTable, load_pricing
from opencode_observatory.model import ModelKey, TokenUsage


def table(models=None, default=None):
    payload = {"unit": "per_million_tokens", "currency": "USD", "models": models or {}}
    if default is not None:
        payload["default"] = default
    return PricingTable.from_dict(payload, source="test")


def test_estimation_math_per_million_tokens():
    pricing = table(
        {
            "anthropic/claude-sonnet-4-5": {
                "input": 3.0,
                "output": 15.0,
                "cache_read": 0.3,
                "cache_write": 3.75,
            }
        }
    )
    usage = TokenUsage(input=1_000_000, output=1_000_000, reasoning=0,
                       cache_read=1_000_000, cache_write=1_000_000)
    estimation = pricing.estimate(ModelKey("anthropic", "claude-sonnet-4-5"), usage)
    assert estimation.cost == pytest.approx(3.0 + 15.0 + 0.3 + 3.75)
    assert estimation.matched == "anthropic/claude-sonnet-4-5"
    assert estimation.known


def test_estimation_category_split_is_additive():
    pricing = table({"p/m": {"input": 1.0, "output": 2.0, "reasoning": 3.0,
                             "cache_read": 4.0, "cache_write": 5.0}})
    usage = TokenUsage(input=1000, output=2000, reasoning=3000, cache_read=4000, cache_write=5000)
    estimation = pricing.estimate(ModelKey("p", "m"), usage)
    expected = (1000 * 1.0 + 2000 * 2.0 + 3000 * 3.0 + 4000 * 4.0 + 5000 * 5.0) / 1e6
    assert estimation.cost == pytest.approx(expected)
    assert estimation.fallbacks == ()


def test_reasoning_falls_back_to_output():
    pricing = table({"p/m": {"input": 1.0, "output": 10.0}})
    usage = TokenUsage(input=0, output=0, reasoning=1_000_000)
    estimation = pricing.estimate(ModelKey("p", "m"), usage)
    assert estimation.cost == pytest.approx(10.0)
    assert "reasoning->output" in estimation.fallbacks


def test_cache_falls_back_to_input():
    pricing = table({"p/m": {"input": 2.0, "output": 20.0}})
    usage = TokenUsage(input=0, output=0, reasoning=0, cache_read=1_000_000, cache_write=1_000_000)
    estimation = pricing.estimate(ModelKey("p", "m"), usage)
    assert estimation.cost == pytest.approx(4.0)
    assert "cache_read->input" in estimation.fallbacks
    assert "cache_write->input" in estimation.fallbacks


def test_unpriced_required_category_makes_estimate_unknown():
    pricing = table({"p/m": {"output": 10.0}})
    usage = TokenUsage(input=100, output=10)
    estimation = pricing.estimate(ModelKey("p", "m"), usage)
    assert estimation.cost is None
    assert estimation.known is False


def test_unknown_model_is_unknown_not_zero():
    pricing = table({"p/m": {"input": 1.0, "output": 2.0}})
    estimation = pricing.estimate(ModelKey("other", "model"), TokenUsage(input=100))
    assert estimation.cost is None
    assert estimation.matched is None


def test_zero_usage_is_zero_cost_even_without_price():
    pricing = PricingTable.empty()
    estimation = pricing.estimate(ModelKey("unknown", "thing"), TokenUsage())
    assert estimation.cost == 0.0
    assert estimation.known is True


def test_variant_precedence():
    pricing = table(
        {
            "p/m": {"input": 1.0, "output": 1.0},
            "p/m#high": {"input": 9.0, "output": 9.0},
        }
    )
    key = ModelKey("p", "m", "high")
    estimation = pricing.estimate(key, TokenUsage(input=1_000_000))
    assert estimation.matched == "p/m#high"
    assert estimation.cost == pytest.approx(9.0)

    plain = pricing.estimate(ModelKey("p", "m"), TokenUsage(input=1_000_000))
    assert plain.matched == "p/m"
    assert plain.cost == pytest.approx(1.0)


def test_model_only_key_fallback():
    pricing = table({"m": {"input": 2.0, "output": 2.0}})
    estimation = pricing.estimate(ModelKey("some-provider", "m"), TokenUsage(input=1_000_000))
    assert estimation.matched == "m"
    assert estimation.cost == pytest.approx(2.0)


def test_default_and_wildcard_prices():
    with_default = PricingTable.from_dict(
        {"models": {}, "default": {"input": 5.0, "output": 5.0}}, source="test"
    )
    estimation = with_default.estimate(ModelKey("p", "m"), TokenUsage(input=1_000_000))
    assert estimation.matched == "default"
    assert estimation.cost == pytest.approx(5.0)

    wildcard = table({"*": {"input": 7.0, "output": 7.0}})
    estimation = wildcard.estimate(ModelKey("p", "m"), TokenUsage(input=1_000_000))
    assert estimation.matched == "*"
    assert estimation.cost == pytest.approx(7.0)


def test_overrides():
    pricing = table({"p/m": {"input": 1.0, "output": 1.0}})
    overridden = pricing.with_overrides({"p/m": {"input": 4.0, "output": 4.0}})
    assert overridden.estimate(ModelKey("p", "m"), TokenUsage(input=1_000_000)).cost == pytest.approx(4.0)
    assert overridden.source == "test+overrides"
    # The original table is unchanged.
    assert pricing.estimate(ModelKey("p", "m"), TokenUsage(input=1_000_000)).cost == pytest.approx(1.0)


def test_fixture_totals_with_test_pricing(tmp_path: Path):
    from fixture_db import build_v2_database

    path = build_v2_database(tmp_path / "opencode.db")
    database = SqliteStorage(path).load()
    pricing = PricingTable.from_dict(TEST_PRICING, source="test")
    total = 0.0
    priced = 0
    unpriced = 0
    for message in database.messages:
        estimation = pricing.estimate(message.model, message.tokens)
        if not message.tokens.has_any:
            continue
        if estimation.cost is None:
            unpriced += 1
        else:
            priced += 1
            total += estimation.cost
    assert priced == EXPECTED["priced_messages_with_test_pricing"]
    assert unpriced == EXPECTED["unpriced_messages_with_test_pricing"]
    assert total == pytest.approx(EXPECTED["estimated_cost_with_test_pricing"])


def test_load_from_file_and_missing(tmp_path: Path):
    path = tmp_path / "pricing.json"
    path.write_text(json.dumps(TEST_PRICING), encoding="utf-8")
    table_from_file = load_pricing(path)
    assert len(table_from_file.models) == 2
    assert table_from_file.source == "file"
    assert table_from_file.path == str(path)

    missing = load_pricing(tmp_path / "absent.json")
    assert missing.models == {}
    assert missing.source == "missing"
    with pytest.raises(ValueError):
        load_pricing(tmp_path / "absent.json", required=True)


def test_invalid_configuration(tmp_path: Path):
    with pytest.raises(ValueError):
        PricingTable.from_dict({"models": {}, "unit": "per_token"})
    with pytest.raises(ValueError):
        PricingTable.from_dict({"models": []})
    with pytest.raises(ValueError):
        PricingTable.from_dict({"models": {"p/m": 3.0}})
    with pytest.raises(ValueError):
        PricingTable.from_dict([])  # type: ignore[arg-type]

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        PricingTable.from_file(bad)


def test_pricing_serialization():
    pricing = table({"p/m": {"input": 1.0, "output": 2.0}})
    payload = pricing.to_dict()
    assert payload["currency"] == "USD"
    assert payload["unit"] == "per_million_tokens"
    assert payload["model_count"] == 1
    assert payload["models"][0]["key"] == "p/m"
    assert payload["models"][0]["reasoning"] is None


def test_model_price_rejects_negative_and_nan():
    price = ModelPrice.from_mapping({"input": -1, "output": float("nan"), "reasoning": "3.5"})
    assert price.input is None
    assert price.output is None
    assert price.reasoning == pytest.approx(3.5)
    assert price.is_empty is False


def test_lenient_loader_surfaces_error(tmp_path: Path):
    from opencode_observatory.costs import load_pricing_lenient

    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps(TEST_PRICING), encoding="utf-8")
    table = load_pricing_lenient(valid)
    assert len(table.models) == 2
    assert table.error is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    degraded = load_pricing_lenient(broken)
    assert degraded.models == {}
    assert degraded.error is not None
    assert degraded.source == "invalid"
    assert degraded.estimate(ModelKey("p", "m"), TokenUsage(input=1)).cost is None
