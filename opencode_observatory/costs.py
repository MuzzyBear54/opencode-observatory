"""API-equivalent pricing engine.

Important honesty rules:

* The Observatory does **not** invent prices.  The bundled table is empty; a
  price exists only if the operator supplies a pricing JSON file (or overrides
  in code/tests).
* An estimate is an *API-equivalent* number (what the same tokens would cost at
  the configured public list price).  It is never "money paid".  Provider
  reported cost (``message.data.cost``) is a separate field.
* If any token category with a non-zero count has no configured price, the
  estimate for that message is ``None`` (unknown), not zero.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .model import ModelKey, TokenUsage

__all__ = [
    "ModelPrice",
    "Estimation",
    "PricingTable",
    "load_pricing",
    "load_pricing_lenient",
]

UNIT = "per_million_tokens"
DEFAULT_CURRENCY = "USD"
_TOKEN_DIVISOR = 1_000_000.0


@dataclass(frozen=True)
class ModelPrice:
    """USD prices per one million tokens, by category."""

    input: Optional[float] = None
    output: Optional[float] = None
    reasoning: Optional[float] = None
    cache_read: Optional[float] = None
    cache_write: Optional[float] = None

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "ModelPrice":
        return cls(
            input=_price(payload.get("input")),
            output=_price(payload.get("output")),
            reasoning=_price(
                payload.get("reasoning", payload.get("reasoning_output", payload.get("thinking")))
            ),
            cache_read=_price(
                payload.get("cache_read", payload.get("cacheRead", payload.get("cache_hit")))
            ),
            cache_write=_price(
                payload.get("cache_write", payload.get("cacheWrite", payload.get("cache_set")))
            ),
        )

    @property
    def is_empty(self) -> bool:
        return all(
            value is None
            for value in (self.input, self.output, self.reasoning, self.cache_read, self.cache_write)
        )

    def to_dict(self) -> Dict[str, Optional[float]]:
        return {
            "input": self.input,
            "output": self.output,
            "reasoning": self.reasoning,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
        }


def _price(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number != number or number < 0 or number == float("inf"):
            return None
        return number
    if isinstance(value, str):
        try:
            return _price(float(value.strip()))
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class Estimation:
    """Result of pricing one model call."""

    cost: Optional[float] = None
    matched: Optional[str] = None
    fallbacks: Tuple[str, ...] = ()

    @property
    def known(self) -> bool:
        return self.cost is not None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cost": None if self.cost is None else round(self.cost, 8),
            "matched": self.matched,
            "fallbacks": list(self.fallbacks),
            "known": self.known,
        }


@dataclass
class PricingTable:
    """Configured prices plus lookup/estimation logic."""

    models: Dict[str, ModelPrice] = field(default_factory=dict)
    default: Optional[ModelPrice] = None
    currency: str = DEFAULT_CURRENCY
    unit: str = UNIT
    source: str = "none"
    path: Optional[str] = None
    error: Optional[str] = None

    # ------------------------------------------------------------------ lookup
    def lookup(self, key: ModelKey) -> Tuple[Optional[ModelPrice], Optional[str]]:
        """Find the price for a model key.

        Precedence: ``provider/model#variant``, ``provider/model``,
        ``model#variant``, ``model``, then the configured default.
        """
        for candidate in key.pricing_keys:
            price = self.models.get(candidate)
            if price is not None and not price.is_empty:
                return price, candidate
        fallback = self.models.get("*")
        if fallback is not None and not fallback.is_empty:
            return fallback, "*"
        if self.default is not None and not self.default.is_empty:
            return self.default, "default"
        return None, None

    def covers(self, key: ModelKey) -> bool:
        price, _ = self.lookup(key)
        return price is not None

    # -------------------------------------------------------------- estimation
    def estimate(self, key: ModelKey, usage: TokenUsage) -> Estimation:
        """Estimate the API-equivalent cost of one model call."""
        if not usage.has_any:
            return Estimation(cost=0.0, matched=None, fallbacks=())
        price, matched = self.lookup(key)
        if price is None:
            return Estimation(cost=None, matched=None, fallbacks=())
        fallbacks: List[str] = []
        input_price = price.input
        output_price = price.output
        reasoning_price = price.reasoning
        cache_read_price = price.cache_read
        cache_write_price = price.cache_write

        if reasoning_price is None:
            if usage.reasoning:
                fallbacks.append("reasoning->output")
            reasoning_price = output_price
        if cache_read_price is None:
            if usage.cache_read:
                fallbacks.append("cache_read->input")
            cache_read_price = input_price
        if cache_write_price is None:
            if usage.cache_write:
                fallbacks.append("cache_write->input")
            cache_write_price = input_price

        components = (
            (usage.input, input_price, "input"),
            (usage.output, output_price, "output"),
            (usage.reasoning, reasoning_price, "reasoning"),
            (usage.cache_read, cache_read_price, "cache_read"),
            (usage.cache_write, cache_write_price, "cache_write"),
        )
        total = 0.0
        for count, unit_price, name in components:
            if not count:
                continue
            if unit_price is None:
                # A required category is unpriced: the whole estimate is unknown.
                return Estimation(cost=None, matched=matched, fallbacks=tuple(fallbacks))
            total += count * unit_price
        return Estimation(cost=total / _TOKEN_DIVISOR, matched=matched, fallbacks=tuple(fallbacks))

    # -------------------------------------------------------------- serialization
    def to_dict(self, include_models: bool = True) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "currency": self.currency,
            "unit": self.unit,
            "source": self.source,
            "path": self.path,
            "model_count": len(self.models),
            "has_default": self.default is not None,
            "default": self.default.to_dict() if self.default else None,
            "error": self.error,
        }
        if include_models:
            payload["models"] = [
                {"key": key, **self.models[key].to_dict()} for key in sorted(self.models)
            ]
        return payload

    @classmethod
    def empty(
        cls,
        source: str = "none",
        path: Optional[str] = None,
        error: Optional[str] = None,
    ) -> "PricingTable":
        return cls(models={}, default=None, source=source, path=path, error=error)

    @classmethod
    def from_dict(
        cls,
        payload: Mapping[str, Any],
        source: str = "inline",
        path: Optional[str] = None,
    ) -> "PricingTable":
        """Build a table from the JSON configuration shape."""
        if not isinstance(payload, Mapping):
            raise ValueError("pricing config must be a JSON object")
        raw_models = payload.get("models")
        if raw_models is None:
            raw_models = {}
        if not isinstance(raw_models, Mapping):
            raise ValueError("pricing config 'models' must be an object")
        models: Dict[str, ModelPrice] = {}
        for key, value in raw_models.items():
            if not isinstance(value, Mapping):
                raise ValueError("price entry for %r must be an object" % (key,))
            price = ModelPrice.from_mapping(value)
            if price.is_empty:
                continue
            models[str(key)] = price
        default_value = payload.get("default")
        default = None
        if isinstance(default_value, Mapping):
            default = ModelPrice.from_mapping(default_value)
        currency = str(payload.get("currency") or DEFAULT_CURRENCY)
        unit = str(payload.get("unit") or UNIT)
        if unit != UNIT:
            raise ValueError(
                "unsupported pricing unit %r (only %r is supported)" % (unit, UNIT)
            )
        return cls(
            models=models,
            default=default,
            currency=currency,
            unit=unit,
            source=source,
            path=path,
        )

    @classmethod
    def from_file(cls, path: Path, source: Optional[str] = None) -> "PricingTable":
        location = Path(path).expanduser()
        try:
            text = location.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError("cannot read pricing file %s: %s" % (location, exc)) from exc
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise ValueError("invalid JSON in pricing file %s: %s" % (location, exc)) from exc
        return cls.from_dict(payload, source=source or "file", path=str(location))

    def with_overrides(self, overrides: Mapping[str, Mapping[str, Any]]) -> "PricingTable":
        """Return a new table with extra/overridden model prices."""
        merged = dict(self.models)
        for key, value in overrides.items():
            price = ModelPrice.from_mapping(value)
            if price.is_empty:
                continue
            merged[str(key)] = price
        return PricingTable(
            models=merged,
            default=self.default,
            currency=self.currency,
            unit=self.unit,
            source="%s+overrides" % (self.source,),
            path=self.path,
            error=self.error,
        )


def load_pricing(path: Optional[Path] = None, required: bool = False) -> PricingTable:
    """Load pricing from ``path`` if it exists.

    A missing file yields an empty table (estimates are reported as unknown)
    unless ``required`` is true, in which case it raises ``ValueError``.
    """
    if path is None:
        return PricingTable.empty(source="none")
    location = Path(path).expanduser()
    if not location.exists():
        if required:
            raise ValueError("pricing file not found: %s" % (location,))
        return PricingTable.empty(source="missing", path=str(location))
    return PricingTable.from_file(location)


def load_pricing_lenient(path: Optional[Path] = None) -> PricingTable:
    """Load pricing, degrading to an empty table (with ``error``) on bad config.

    Used by the server and dashboard paths so a malformed pricing file cannot
    make usage/session data unavailable. The error is surfaced in
    ``/api/pricing``, ``/api/meta`` and the settings view; ``doctor`` flags it.
    """
    try:
        return load_pricing(path)
    except ValueError as exc:
        location = str(Path(path).expanduser()) if path is not None else None
        return PricingTable.empty(source="invalid", path=location, error=str(exc))
