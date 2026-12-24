"""Read-only routing/context visibility from the premium-gate JSONL ledger.

The ``premium-gate`` OpenCode plugin appends one JSON object per line to a
JSONL ledger (default ``~/.local/share/opencode/premium-gate/events.jsonl``).
This module is a read-only view of that ledger:

* It never modifies the ledger or the Observatory index/ingest schema.
* Every event is reduced to a strict whitelist of routing / context / budget /
  compaction fields.  Prompts, message text, tool input/output and provider
  error bodies are never surfaced (the plugin guarantees they are not written,
  and the whitelist additionally enforces it here).
* Summary payloads are returned in the same JSON-friendly shape used by the
  rest of the Observatory API.

Event shapes (as documented by the premium-gate plugin):

* ``routing``: ts, sessionID, agent, kind, reason, requested, selected, degraded
* ``context``:  ts, sessionID, agent, model, phase, estimated_tokens, messages, action
* ``budget``:   ts, provider, spent_usd, remaining_usd, allowance_usd, source, exhausted
* ``compaction``: ts, sessionID, model, before_tokens, after_tokens, duration_ms, ok

Compaction records are part of the context lifecycle (they carry the
before/after token snapshots used for estimated-savings), so they are read with
the context grouping.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from .timeutil import day_key, parse_range, to_ms

__all__ = [
    "LedgerError",
    "read_events",
    "routing_summary",
    "context_summary",
    "EVENT_TYPES",
]

#: Event types this view understands.  Anything else in the ledger (usage,
#: provider/cooldown, …) is dropped entirely.
EVENT_TYPES = ("routing", "context", "budget", "compaction")

ROUTING_FIELDS = frozenset(
    {"ts", "type", "sessionID", "agent", "kind", "reason", "requested", "selected", "degraded"}
)
CONTEXT_FIELDS = frozenset(
    {"ts", "type", "sessionID", "agent", "model", "phase", "estimated_tokens", "messages", "action"}
)
BUDGET_FIELDS = frozenset(
    {"ts", "type", "provider", "spent_usd", "remaining_usd", "allowance_usd", "source", "exhausted"}
)
COMPACTION_FIELDS = frozenset(
    {"ts", "type", "sessionID", "model", "before_tokens", "after_tokens", "duration_ms", "ok"}
)

_FIELD_BY_TYPE: Dict[str, frozenset] = {
    "routing": ROUTING_FIELDS,
    "context": CONTEXT_FIELDS,
    "budget": BUDGET_FIELDS,
    "compaction": COMPACTION_FIELDS,
}


class LedgerError(Exception):
    """Raised when the ledger cannot be read or is unusably malformed."""


def _whitelist_event(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Reduce a parsed ledger record to its whitelisted fields.

    Returns ``None`` for event types outside the routing/context/budget/compaction
    view, so non-observable records never reach a summary.
    """
    etype = raw.get("type")
    allowed = _FIELD_BY_TYPE.get(etype)
    if allowed is None:
        return None
    return {key: raw[key] for key in allowed if key in raw}


def read_events(
    path: Any,
    malformed_limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Parse the JSONL ledger and return whitelisted events.

    Args:
        path: ledger file path (``~`` is expanded).
        malformed_limit: optional cap on tolerated malformed lines.  When set
            and the number of malformed lines exceeds it, a
            :class:`LedgerError` is raised.  ``None`` (default) tolerates and
            counts all malformed lines.

    Returns:
        A dict with keys:
        * ``path`` — resolved path.
        * ``existed`` — whether the file existed.
        * ``events`` — list of whitelisted event dicts (never includes text).
        * ``malformed`` — number of ignored malformed/non-object lines.
        * ``total_lines`` — number of non-blank lines examined.
    """
    resolved = Path(path).expanduser()
    existed = resolved.is_file()
    events: List[Dict[str, Any]] = []
    malformed = 0
    total = 0
    if existed:
        try:
            with resolved.open("r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    total += 1
                    try:
                        raw = json.loads(stripped)
                    except (ValueError, TypeError):
                        malformed += 1
                        if malformed_limit is not None and malformed > malformed_limit:
                            raise LedgerError(
                                "premium ledger has more than %d malformed line(s): %s"
                                % (malformed_limit, resolved)
                            ) from None
                        continue
                    if not isinstance(raw, dict):
                        malformed += 1
                        if malformed_limit is not None and malformed > malformed_limit:
                            raise LedgerError(
                                "premium ledger has more than %d malformed line(s): %s"
                                % (malformed_limit, resolved)
                            ) from None
                        continue
                    event = _whitelist_event(raw)
                    if event is not None:
                        events.append(event)
        except OSError as exc:
            raise LedgerError("cannot read premium ledger %s: %s" % (resolved, exc)) from exc
    return {
        "path": str(resolved),
        "existed": existed,
        "events": events,
        "malformed": malformed,
        "total_lines": total,
    }


def _event_ms(event: Dict[str, Any]) -> Optional[int]:
    return to_ms(event.get("ts"))


def _dist(sorted_values: List[float], count: int) -> Dict[str, object]:
    """Median/p90 for a sorted list; ``None`` values when empty."""
    result: Dict[str, object] = {"count": count, "median": None, "p90": None}
    if not sorted_values:
        return result
    result["median"] = _percentile(sorted_values, 0.5)
    result["p90"] = _percentile(sorted_values, 0.9)
    return result


def _percentile(sorted_values: List[float], p: float) -> float:
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    rank = p * (n - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return float(sorted_values[lo])
    weight = rank - lo
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * weight)


def _default_payload() -> Dict[str, Any]:
    return {"count": 0, "by_agent": {}, "by_kind": {}, "by_reason": {}, "by_model": {}}


def routing_summary(events: List[Dict[str, Any]], range_spec: str = "all") -> Dict[str, Any]:
    """Summarize routing decisions in ``range_spec``.

    Counts the selected events by agent/kind/reason, counts requested→selected
    transitions (where the requested model differs from the selected one), the
    number of degraded selections, and a day-bucket timeline.

    Returns ``available: false`` when there are no routing events in the range
    (or the ledger held none).
    """
    tr = parse_range(range_spec)
    selected = [
        ev for ev in events
        if ev.get("type") == "routing" and tr.contains(_event_ms(ev))
    ]
    payload = {"range": tr.to_dict(), "available": bool(selected)}
    payload.update(_default_payload())
    payload["requested_to_selected"] = 0
    payload["degraded"] = 0
    payload["timeline"] = {}
    if not selected:
        return payload

    payload["count"] = len(selected)
    payload["by_agent"] = dict(Counter(ev.get("agent") for ev in selected))
    payload["by_kind"] = dict(Counter(ev.get("kind") for ev in selected))
    payload["by_reason"] = dict(Counter(ev.get("reason") for ev in selected))
    payload["by_model"] = dict(Counter(ev.get("selected") for ev in selected))
    payload["requested_to_selected"] = sum(
        1 for ev in selected if ev.get("requested") != ev.get("selected")
    )
    payload["degraded"] = sum(1 for ev in selected if bool(ev.get("degraded")))
    payload["timeline"] = dict(
        Counter(day_key(t) for t in (_event_ms(ev) for ev in selected) if t is not None)
    )
    return payload


def context_summary(events: List[Dict[str, Any]], range_spec: str = "all") -> Dict[str, Any]:
    """Summarize context lifecycle in ``range_spec``.

    Includes:
    * ``actions`` — count of context events by action (``none``/``warn``/…).
    * ``before`` / ``after`` — ``estimated_tokens`` distributions (median/p90).
    * ``compactions`` — compaction count and the list of models that ran it.
    * ``estimated_savings_tokens`` — sum of (before − after) over compaction
      records where both snapshots are known; ``None`` when no such pair exists.

    Returns ``available: false`` when there are no context/compaction events in
    the range (or the ledger held none).
    """
    tr = parse_range(range_spec)
    ctx = [
        ev for ev in events
        if ev.get("type") == "context" and tr.contains(_event_ms(ev))
    ]
    comp = [
        ev for ev in events
        if ev.get("type") == "compaction" and tr.contains(_event_ms(ev))
    ]
    payload = {"range": tr.to_dict(), "available": bool(ctx or comp)}
    payload["actions"] = {}
    payload["before"] = _dist([], 0)
    payload["after"] = _dist([], 0)
    payload["compactions"] = {"count": 0, "models": []}
    payload["estimated_savings_tokens"] = None
    if not ctx and not comp:
        return payload

    _is_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
    before = sorted(
        float(ev["estimated_tokens"]) for ev in ctx
        if ev.get("phase") == "before" and _is_num(ev.get("estimated_tokens"))
    )
    after = sorted(
        float(ev["estimated_tokens"]) for ev in ctx
        if ev.get("phase") == "after" and _is_num(ev.get("estimated_tokens"))
    )
    payload["actions"] = dict(
        Counter(ev.get("action", "unknown") for ev in ctx)
    )
    payload["before"] = _dist(before, len(before))
    payload["after"] = _dist(after, len(after))

    payload["compactions"]["count"] = len(comp)
    payload["compactions"]["models"] = sorted(
        {ev.get("model") for ev in comp if ev.get("model")}
    )

    pairs = [
        (float(ev["before_tokens"]), float(ev["after_tokens"]))
        for ev in comp
        if _is_num(ev.get("before_tokens")) and _is_num(ev.get("after_tokens"))
    ]
    if pairs:
        payload["estimated_savings_tokens"] = int(sum(b - a for b, a in pairs))
    return payload
