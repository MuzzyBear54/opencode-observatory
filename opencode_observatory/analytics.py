"""Aggregations and JSON-ready views over the Observatory index.

Accounting contract (see ``docs/ACCOUNTING.md``):

* Every global total is summed over **message rows**.  Each message belongs to
  exactly one session, so nothing is counted twice.
* Subagent (child) sessions keep their own messages and tokens; they are never
  added into the parent session's totals.
* ``session_v2`` aggregate columns are exposed only as "recorded per-session
  totals" for cross-checking and are never summed with message-based totals.
* Token categories stay separate.  ``total`` = input + output + reasoning.
* Recorded cost comes from ``session_message.data.cost`` and may be unknown
  (``None``); estimated cost comes from the pricing engine and is labelled as
  an API-equivalent estimate.
"""

from __future__ import annotations

import calendar
import os
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import timedelta as _timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .config import Settings
from .costs import Estimation, PricingTable
from .model import (
    ModelKey,
    NormalizedDatabase,
    NormalizedMessage,
    NormalizedProject,
    NormalizedSession,
    TokenUsage,
    sum_usage,
)
from .store import Store
from .timeutil import (
    TimeRange,
    bucket_key,
    duration_ms,
    iso,
    iter_bucket_keys,
    local_date,
    midnight_ms,
    now_ms,
    parse_range,
)

__all__ = [
    "Analytics",
    "AnalyticsError",
    "UnknownRangeError",
    "ACCOUNTING_RULES",
]

DELEGATION_OVERLAP_NOTE = (
    "child_session_invocations (sessions with parent_id) and subagent_tool_calls are "
    "independent evidence channels that can overlap: most subagent tool calls create a child "
    "session, but tool payloads are not read, so they cannot be matched one-to-one. They are "
    "reported separately and are never summed into a combined invocation count."
)

ACCOUNTING_RULES = (
    "Token and cost totals are summed over message rows only (one row per model call).",
    "Child (subagent) sessions keep their own tokens; they are never added into the parent session.",
    "session_v2 aggregate columns are recorded per-session totals for cross-check only and are never summed with messages.",
    "Token categories are kept separate: input, output, reasoning, cache_read, cache_write. total = input + output + reasoning.",
    "Recorded cost is provider-reported message cost; when absent the message still counts for tokens but its cost is unknown.",
    "Estimated cost is an API-equivalent estimate from the configured pricing table, never money actually paid.",
    "Duration = max(message.completed) - min(message.created) over the scope; null when no message has a completed timestamp. Created is used only for the start of the span; this is not active compute time.",
)

GOOGLE_LEDGER_NOTE = (
    "The premium-gate ledger is not ingested yet. budget_events is empty and ledger_available "
    "is false; Google spend here is derived only from message rows in the Observatory index."
)

GOOGLE_COST_QUALITY = {
    "reported": "Every known Google message has provider-recorded cost; no pricing estimate was needed.",
    "estimated": "Every known Google message spend is an API-equivalent pricing estimate, not money paid.",
    "mixed": "Some known Google message spend is provider-recorded and some is estimated; they answer different questions.",
    "unknown": "No Google message in range has recorded cost or a configured price; spend is unknown, not zero.",
}


class AnalyticsError(RuntimeError):
    """Base class for analytics failures."""


class UnknownRangeError(AnalyticsError, ValueError):
    """Raised for an unsupported or malformed range selector."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _money(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 6)


def _ratio(numerator: float, denominator: float) -> Optional[float]:
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def _mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return round(sum(values) / len(values), 3)


def _percentile(values: Sequence[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return round(ordered[lower] * (1 - weight) + ordered[upper] * weight, 3)


def _agent_name(value: Optional[str]) -> str:
    if value is None:
        return "unknown"
    text = value.strip()
    return text or "unknown"


def _session_agent(session):
    """Agent attributed to a *session* (from the session-level record).

    Session-level identity drives root/child session counts.  A session with
    no recorded agent is ``unknown`` (legacy/default) and is never promoted to
    a configured agent such as ``general``: message-level agent tags describe
    individual model calls and are reported separately, not mixed into root
    attribution.
    """
    return _agent_name(session.agent)


def _message_sort_key(message: NormalizedMessage) -> Tuple[int, int, str]:
    created = message.time_created if message.time_created is not None else 0
    seq = message.seq if message.seq is not None else 0
    return (created, seq, message.id)


def _session_sort_key(session: NormalizedSession) -> Tuple[int, str]:
    created = session.time_created if session.time_created is not None else 0
    return (created, session.id)


def _unique(items: Iterable[str]) -> List[str]:
    seen: List[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


@dataclass
class Bucket:
    """Running aggregate for a set of messages."""

    messages: int = 0
    model_calls: int = 0
    tokens: TokenUsage = field(default_factory=TokenUsage)
    cost_recorded: float = 0.0
    cost_known: int = 0
    cost_unknown: int = 0
    estimated: float = 0.0
    priced: int = 0
    unpriced: int = 0
    tool_calls: int = 0
    subagent_calls: int = 0
    first_ms: Optional[int] = None
    last_ms: Optional[int] = None
    first_completed_ms: Optional[int] = None
    last_completed_ms: Optional[int] = None

    def add(self, message: NormalizedMessage, estimation: Estimation) -> None:
        self.messages += 1
        if message.role == "assistant":
            self.model_calls += 1
        self.tokens = self.tokens + message.tokens
        if message.is_assistant:
            # Cost applies to model calls; user/synthetic rows never carry one.
            if message.cost is None:
                self.cost_unknown += 1
            else:
                self.cost_recorded += message.cost
                self.cost_known += 1
        if message.tokens.has_any:
            if estimation.cost is None:
                self.unpriced += 1
            else:
                self.estimated += estimation.cost
                self.priced += 1
        self.tool_calls += len(message.tool_calls)
        self.subagent_calls += message.subagent_call_count
        created = message.time_created
        completed = message.time_completed
        observed_end = completed if completed is not None else created
        if created is not None:
            self.first_ms = created if self.first_ms is None else min(self.first_ms, created)
        if observed_end is not None:
            self.last_ms = observed_end if self.last_ms is None else max(self.last_ms, observed_end)
        if completed is not None:
            # Duration endpoint is completion-based; created supplies only the start.
            self.first_completed_ms = (
                completed if self.first_completed_ms is None else min(self.first_completed_ms, completed)
            )
            self.last_completed_ms = (
                completed if self.last_completed_ms is None else max(self.last_completed_ms, completed)
            )

    def merge(self, other: "Bucket") -> None:
        self.messages += other.messages
        self.model_calls += other.model_calls
        self.tokens = self.tokens + other.tokens
        self.cost_recorded += other.cost_recorded
        self.cost_known += other.cost_known
        self.cost_unknown += other.cost_unknown
        self.estimated += other.estimated
        self.priced += other.priced
        self.unpriced += other.unpriced
        self.tool_calls += other.tool_calls
        self.subagent_calls += other.subagent_calls
        if other.first_ms is not None:
            self.first_ms = other.first_ms if self.first_ms is None else min(self.first_ms, other.first_ms)
        if other.last_ms is not None:
            self.last_ms = other.last_ms if self.last_ms is None else max(self.last_ms, other.last_ms)
        if other.first_completed_ms is not None:
            self.first_completed_ms = (
                other.first_completed_ms
                if self.first_completed_ms is None
                else min(self.first_completed_ms, other.first_completed_ms)
            )
        if other.last_completed_ms is not None:
            self.last_completed_ms = (
                other.last_completed_ms
                if self.last_completed_ms is None
                else max(self.last_completed_ms, other.last_completed_ms)
            )

    @property
    def recorded_cost(self) -> Optional[float]:
        return _money(self.cost_recorded) if self.cost_known else None

    @property
    def estimated_cost(self) -> Optional[float]:
        return _money(self.estimated) if self.priced else None

    @property
    def duration_ms(self) -> Optional[int]:
        # Spec: max(completed) - min(created) over the scope.  A completed
        # timestamp is required for the endpoint; without one, duration is
        # unknown (created is never used as the endpoint).
        if self.first_ms is None or self.last_completed_ms is None:
            return None
        return duration_ms(self.first_ms, self.last_completed_ms)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "messages": self.messages,
            "model_calls": self.model_calls,
            "tokens": self.tokens.to_dict(),
            "recorded_cost": self.recorded_cost,
            "recorded_cost_messages": self.cost_known,
            "recorded_cost_unknown_messages": self.cost_unknown,
            "estimated_cost": self.estimated_cost,
            "priced_messages": self.priced,
            "unpriced_messages": self.unpriced,
            "tool_calls": self.tool_calls,
            "subagent_tool_calls": self.subagent_calls,
            "first_ms": self.first_ms,
            "last_ms": self.last_ms,
            "first_completed_ms": self.first_completed_ms,
            "last_completed_ms": self.last_completed_ms,
            "duration_ms": self.duration_ms,
        }


@dataclass
class SpendBucket:
    """Spend accounting for a group of messages.

    Known spend is the sum of provider-recorded cost and pricing estimates.
    Unknown messages contribute their tokens to ``unknown_tokens`` but never a
    dollar value, so an all-unknown group reports ``spend_usd = None`` rather
    than zero.
    """

    messages: int = 0
    model_calls: int = 0
    tokens: TokenUsage = field(default_factory=TokenUsage)
    reported_messages: int = 0
    estimated_messages: int = 0
    unknown_messages: int = 0
    unknown_tokens: int = 0
    spend: float = 0.0

    @property
    def known_messages(self) -> int:
        return self.reported_messages + self.estimated_messages

    @property
    def spend_usd(self) -> Optional[float]:
        return _money(self.spend) if self.known_messages else None

    def add(self, message: NormalizedMessage, source: str, amount: Optional[float]) -> None:
        self.messages += 1
        if message.role == "assistant":
            self.model_calls += 1
        self.tokens = self.tokens + message.tokens
        if source == "reported":
            self.reported_messages += 1
            self.spend += float(amount or 0.0)
        elif source == "estimated":
            self.estimated_messages += 1
            self.spend += float(amount or 0.0)
        else:
            self.unknown_messages += 1
            self.unknown_tokens += message.tokens.total

    def merge(self, other: "SpendBucket") -> None:
        self.messages += other.messages
        self.model_calls += other.model_calls
        self.tokens = self.tokens + other.tokens
        self.reported_messages += other.reported_messages
        self.estimated_messages += other.estimated_messages
        self.unknown_messages += other.unknown_messages
        self.unknown_tokens += other.unknown_tokens
        self.spend += other.spend

    def to_dict(self) -> Dict[str, Any]:
        return {
            "messages": self.messages,
            "model_calls": self.model_calls,
            "tokens": self.tokens.to_dict(),
            "spend_usd": self.spend_usd,
            "reported_messages": self.reported_messages,
            "estimated_messages": self.estimated_messages,
            "unknown_messages": self.unknown_messages,
            "unknown_tokens": self.unknown_tokens,
            "priced_share": _ratio(self.known_messages, self.messages),
        }


def _message_spend(message: NormalizedMessage, estimation: Estimation) -> Tuple[str, Optional[float]]:
    """Classify one message's spend: recorded, estimated, or unknown."""
    if message.cost is not None:
        return "reported", message.cost
    if estimation.cost is not None:
        return "estimated", estimation.cost
    return "unknown", None


def _cost_quality(reported: int, estimated: int) -> str:
    if reported and estimated:
        return "mixed"
    if reported:
        return "reported"
    if estimated:
        return "estimated"
    return "unknown"


@dataclass
class Scope:
    """A time-filtered view of the index plus per-message price estimates."""

    time_range: TimeRange
    sessions: List[NormalizedSession]
    active_sessions: List[NormalizedSession]
    messages: List[NormalizedMessage]
    messages_by_session: Dict[str, List[NormalizedMessage]]
    sessions_by_id: Dict[str, NormalizedSession]
    estimates: Dict[str, Estimation]
    untimed_sessions: int = 0
    untimed_messages: int = 0

    @property
    def tokens(self) -> TokenUsage:
        return sum_usage([message.tokens for message in self.messages])

    def estimation(self, message: NormalizedMessage) -> Estimation:
        return self.estimates.get(message.id, Estimation())


def _aggregate(scope: Scope, messages: Sequence[NormalizedMessage]) -> Bucket:
    bucket = Bucket()
    for message in messages:
        bucket.add(message, scope.estimation(message))
    return bucket


def _bucket_message_series(
    scope: Scope, messages: Sequence[NormalizedMessage], bucket: str
) -> Dict[str, Bucket]:
    grouped: Dict[str, Bucket] = {}
    for message in messages:
        key = bucket_key(message.time_created, bucket)
        if key is None:
            continue
        grouped.setdefault(key, Bucket()).add(message, scope.estimation(message))
    return grouped


# --------------------------------------------------------------------------- #
# Analytics
# --------------------------------------------------------------------------- #


class Analytics:
    """Query interface used by the JSON API, CLI and exports."""

    def __init__(
        self,
        store: Store,
        pricing: Optional[PricingTable] = None,
        settings: Optional[Settings] = None,
        database: Optional[NormalizedDatabase] = None,
    ) -> None:
        self.store = store
        self.pricing = pricing or PricingTable.empty()
        self.settings = settings or Settings.from_env()
        self.database = database or store.load_database()
        self.sessions: List[NormalizedSession] = list(self.database.sessions)
        self.messages: List[NormalizedMessage] = list(self.database.messages)
        self.project_records: List[NormalizedProject] = list(self.database.projects)
        self.sessions_by_id: Dict[str, NormalizedSession] = {s.id: s for s in self.sessions}
        self.messages_by_session: Dict[str, List[NormalizedMessage]] = {}
        for message in self.messages:
            self.messages_by_session.setdefault(message.session_id, []).append(message)
        for items in self.messages_by_session.values():
            items.sort(key=_message_sort_key)
        self.children_by_parent: Dict[str, List[NormalizedSession]] = {}
        for session in self.sessions:
            if session.parent_id:
                self.children_by_parent.setdefault(session.parent_id, []).append(session)
        self.project_names: Dict[str, str] = {
            project.id: project.display_name for project in self.project_records
        }
        self._scopes: Dict[Tuple[str, int, int], Scope] = {}
        self._depths: Dict[str, int] = {}

    # ------------------------------------------------------------------ setup
    @classmethod
    def from_path(
        cls,
        store_path: os.PathLike,
        pricing_path: Optional[os.PathLike] = None,
        settings: Optional[Settings] = None,
    ) -> "Analytics":
        """Open an existing index read-only and return an analytics handle."""
        from .costs import load_pricing

        store = Store.open_readonly(store_path)
        try:
            settings = settings or Settings.from_env(store_path=store_path)
            pricing = load_pricing(pricing_path or settings.pricing_path)
            return cls(store, pricing=pricing, settings=settings)
        except Exception:
            store.close()
            raise

    def close(self) -> None:
        self.store.close()

    def project_name(self, project_id: Optional[str]) -> str:
        if not project_id:
            return "unknown"
        return self.project_names.get(project_id, project_id)

    def title_of(self, session: Optional[NormalizedSession]) -> Optional[str]:
        """Return a session title only when title storage is opted in.

        Titles are free text and may contain prompt-derived content, so they
        are withheld from every API/export surface unless the operator enabled
        ``store_titles``.
        """
        if session is None or not self.settings.store_titles:
            return None
        return session.title

    # ------------------------------------------------------------------ ranges
    def parse_range(self, range_spec: Optional[str]) -> TimeRange:
        try:
            return parse_range(range_spec)
        except ValueError as exc:
            raise UnknownRangeError(str(exc)) from exc

    def _scope(self, time_range: TimeRange) -> Scope:
        cache_key = (time_range.spec, time_range.start_ms or 0, time_range.end_ms or 0)
        cached = self._scopes.get(cache_key)
        if cached is not None:
            return cached

        sessions: List[NormalizedSession] = []
        untimed_sessions = 0
        for session in self.sessions:
            if session.time_created is None:
                if time_range.bounded:
                    untimed_sessions += 1
                    continue
            elif not time_range.contains(session.time_created):
                continue
            sessions.append(session)

        messages: List[NormalizedMessage] = []
        untimed_messages = 0
        for message in self.messages:
            if message.time_created is None:
                if time_range.bounded:
                    untimed_messages += 1
                    continue
            elif not time_range.contains(message.time_created):
                continue
            messages.append(message)

        messages_by_session: Dict[str, List[NormalizedMessage]] = {}
        for message in messages:
            messages_by_session.setdefault(message.session_id, []).append(message)

        active_ids = {session.id for session in sessions}
        active_ids.update(messages_by_session)
        active_sessions = [
            self.sessions_by_id[session_id]
            for session_id in sorted(
                (item for item in active_ids if item in self.sessions_by_id),
                key=lambda item: _session_sort_key(self.sessions_by_id[item]),
            )
        ]
        estimates = {
            message.id: self.pricing.estimate(message.model, message.tokens) for message in messages
        }
        scope = Scope(
            time_range=time_range,
            sessions=sessions,
            active_sessions=active_sessions,
            messages=messages,
            messages_by_session=messages_by_session,
            sessions_by_id=self.sessions_by_id,
            estimates=estimates,
            untimed_sessions=untimed_sessions,
            untimed_messages=untimed_messages,
        )
        self._scopes[cache_key] = scope
        return scope

    # ----------------------------------------------------------------- helpers
    def _depth(self, session_id: str, seen: Optional[set] = None) -> int:
        if session_id in self._depths:
            return self._depths[session_id]
        session = self.sessions_by_id.get(session_id)
        if session is None or not session.parent_id:
            self._depths[session_id] = 0
            return 0
        trail = set(seen or ())
        if session_id in trail:
            return 0
        trail.add(session_id)
        if session.parent_id not in self.sessions_by_id:
            depth = 1
        else:
            depth = self._depth(session.parent_id, trail) + 1
        self._depths[session_id] = depth
        return depth

    def _ancestors(self, session_id: str) -> List[NormalizedSession]:
        chain: List[NormalizedSession] = []
        seen = set()
        current = self.sessions_by_id.get(session_id)
        while current is not None and current.parent_id and current.parent_id not in seen:
            seen.add(current.parent_id)
            parent = self.sessions_by_id.get(current.parent_id)
            if parent is None:
                break
            chain.append(parent)
            current = parent
        chain.reverse()
        return chain

    def _descendants(self, session_id: str, max_depth: int = 12) -> List[Tuple[NormalizedSession, int]]:
        found: List[Tuple[NormalizedSession, int]] = []
        seen = {session_id}

        def walk(parent_id: str, depth: int) -> None:
            if depth > max_depth:
                return
            for child in sorted(self.children_by_parent.get(parent_id, []), key=_session_sort_key):
                if child.id in seen:
                    continue
                seen.add(child.id)
                found.append((child, depth))
                walk(child.id, depth + 1)

        walk(session_id, 1)
        return found

    def _session_model(self, session: NormalizedSession) -> ModelKey:
        if session.model.is_known:
            return session.model
        messages = self.messages_by_session.get(session.id, [])
        counts: Dict[ModelKey, int] = {}
        for message in messages:
            if message.model.is_known:
                counts[message.model] = counts.get(message.model, 0) + 1
        if not counts:
            return session.model
        return max(counts.items(), key=lambda item: (item[1], item[0].slug))[0]

    def _session_item(
        self,
        session: NormalizedSession,
        messages: Sequence[NormalizedMessage],
        scope: Scope,
    ) -> Dict[str, Any]:
        bucket = _aggregate(scope, messages)
        model = self._session_model(session)
        return {
            "id": session.id,
            "title": self.title_of(session),
            "project_id": session.project_id,
            "project_name": self.project_name(session.project_id),
            "agent": _agent_name(session.agent),
            "model": model.to_dict(),
            "parent_id": session.parent_id,
            "is_child": session.is_child,
            "depth": self._depth(session.id),
            "workspace_id": session.workspace_id,
            "time_created": session.time_created,
            "time_updated": session.time_updated,
            "created": iso(session.time_created),
            "updated": iso(session.time_updated),
            "message_count": bucket.messages,
            "model_calls": bucket.model_calls,
            "tool_calls": bucket.tool_calls,
            "subagent_tool_calls": bucket.subagent_calls,
            "tokens": bucket.tokens.to_dict(),
            "recorded_cost": bucket.recorded_cost,
            "estimated_cost": bucket.estimated_cost,
            "priced_messages": bucket.priced,
            "unpriced_messages": bucket.unpriced,
            "duration_ms": bucket.duration_ms,
            "first_message_ms": bucket.first_ms,
            "last_message_ms": bucket.last_ms,
            "child_count": len(self.children_by_parent.get(session.id, [])),
            "recorded_session": {
                "cost": session.recorded_cost,
                "tokens": session.recorded_tokens.to_dict(),
                "note": "recorded per-session aggregate from session_v2 (cross-check only)",
            },
        }

    def _fill_bucket_keys(self, scope: Scope, bucket: str, keys: Sequence[str]) -> List[str]:
        time_range = scope.time_range
        if time_range.bounded:
            assert time_range.start_ms is not None and time_range.end_ms is not None
            return iter_bucket_keys(time_range.start_ms, time_range.end_ms, bucket)
        observed = sorted(key for key in set(keys) if key)
        if not observed:
            return []
        step = 7 if bucket == "week" else 1
        start = _date.fromisoformat(observed[0])
        stop = _date.fromisoformat(observed[-1])
        return iter_bucket_keys(
            midnight_ms(start), midnight_ms(stop + _timedelta(days=step)), bucket
        )

    def _series(
        self,
        scope: Scope,
        bucket: str = "day",
        include_sessions: bool = True,
    ) -> List[Dict[str, Any]]:
        message_buckets = _bucket_message_series(scope, scope.messages, bucket)
        session_counts: Dict[str, int] = {}
        if include_sessions:
            for session in scope.sessions:
                key = bucket_key(session.time_created, bucket)
                if key is None:
                    continue
                session_counts[key] = session_counts.get(key, 0) + 1
        all_keys = list(message_buckets.keys()) + list(session_counts.keys())
        keys = self._fill_bucket_keys(scope, bucket, all_keys)
        series: List[Dict[str, Any]] = []
        for key in keys:
            entry = message_buckets.get(key, Bucket()).to_dict()
            payload: Dict[str, Any] = {
                "date": key,
                "bucket": bucket,
                "sessions": session_counts.get(key, 0),
            }
            payload.update(entry)
            series.append(payload)
        return series

    def _model_items(
        self, scope: Scope, messages: Sequence[NormalizedMessage], limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        grouped: Dict[ModelKey, List[NormalizedMessage]] = {}
        for message in messages:
            grouped.setdefault(message.model, []).append(message)
        total_tokens = sum(message.tokens.total for message in messages)
        total_calls = sum(1 for message in messages if message.role == "assistant")
        items: List[Dict[str, Any]] = []
        for key, group in grouped.items():
            bucket = _aggregate(scope, group)
            if bucket.model_calls == 0:
                # Model views describe model calls; user/synthetic rows carry no model.
                continue
            session_ids = _unique(message.session_id for message in group)
            items.append(
                {
                    "key": key.display,
                    "slug": key.slug,
                    "provider": key.provider,
                    "model": key.model,
                    "variant": key.variant,
                    "known": key.is_known,
                    "calls": bucket.model_calls,
                    "messages": bucket.messages,
                    "sessions": len(session_ids),
                    "session_ids": session_ids,
                    "tokens": bucket.tokens.to_dict(),
                    "recorded_cost": bucket.recorded_cost,
                    "estimated_cost": bucket.estimated_cost,
                    "priced_messages": bucket.priced,
                    "unpriced_messages": bucket.unpriced,
                    "priced": bucket.unpriced == 0 and bucket.priced > 0,
                    "share_of_tokens": _ratio(bucket.tokens.total, total_tokens),
                    "share_of_calls": _ratio(bucket.model_calls, total_calls),
                    "first_ms": bucket.first_ms,
                    "last_ms": bucket.last_ms,
                    "first_seen": iso(bucket.first_ms),
                    "last_seen": iso(bucket.last_ms),
                    "duration_ms": bucket.duration_ms,
                    "tool_calls": bucket.tool_calls,
                }
            )
        items.sort(
            key=lambda item: (
                item["tokens"]["total"],
                item["calls"],
                item["key"],
            ),
            reverse=True,
        )
        if limit is not None:
            items = items[:limit]
        for item in items:
            item.pop("session_ids", None)
        return items

    # ------------------------------------------------------------------- meta
    def meta(self) -> Dict[str, Any]:
        with self.store.read_snapshot():
            meta = self.store.meta()
            counts = self.store.counts()
            ingest_runs = self.store.ingest_runs(limit=5)
        source = Path(meta.get("source_path") or str(self.settings.source_db))
        fingerprint: Optional[Mapping[str, Any]] = None
        raw_fingerprint = meta.get("source_fingerprint")
        if raw_fingerprint:
            import json

            try:
                parsed = json.loads(raw_fingerprint)
            except ValueError:
                parsed = None
            if isinstance(parsed, Mapping):
                fingerprint = parsed
        source_stat: Dict[str, Any] = {"path": str(source), "exists": source.is_file()}
        if source.is_file():
            try:
                stat = source.stat()
            except OSError:
                pass
            else:
                source_stat.update(
                    {
                        "size": int(stat.st_size),
                        "mtime_ms": int(stat.st_mtime * 1000),
                        "mtime": iso(int(stat.st_mtime * 1000)),
                    }
                )
        last_ingest = meta.get("last_ingest_at_ms")
        last_ingest_ms = int(last_ingest) if last_ingest and last_ingest.isdigit() else None
        age_seconds = None
        if last_ingest_ms is not None:
            from .timeutil import now_ms

            age_seconds = max(0, int((now_ms() - last_ingest_ms) / 1000))
        return {
            "application": "opencode-observatory",
            "version": _version(),
            "source_path": meta.get("source_path") or str(source),
            "source": source_stat,
            "schema_version": meta.get("source_schema") or "unknown",
            "store_path": str(self.store.path),
            "counts": {
                "projects": counts.get("projects", 0),
                "sessions": counts.get("sessions", 0),
                "messages": counts.get("messages", 0),
                "tool_calls": counts.get("tool_calls", 0),
            },
            "fingerprint": {
                "digest": meta.get("source_fingerprint_digest"),
                "sessions": (fingerprint or {}).get("sessions"),
                "messages": (fingerprint or {}).get("messages"),
            },
            "freshness": {
                "last_ingest_at_ms": last_ingest_ms,
                "last_ingest_at": iso(last_ingest_ms),
                "last_ingest_status": meta.get("last_ingest_status"),
                "age_seconds": age_seconds,
            },
            "ingest_runs": ingest_runs,
            "pricing": {
                "configured_models": len(self.pricing.models),
                "source": self.pricing.source,
                "path": self.pricing.path,
                "currency": self.pricing.currency,
                "unit": self.pricing.unit,
                "error": self.pricing.error,
            },
            "titles_enabled": self.settings.store_titles,
            "accounting": list(ACCOUNTING_RULES),
            "read_only_source": True,
        }

    # --------------------------------------------------------------- overview
    def overview(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        total = _aggregate(scope, scope.messages)
        root_sessions = [session for session in scope.sessions if not session.is_child]
        child_sessions = [session for session in scope.sessions if session.is_child]
        models = self._model_items(scope, scope.messages)
        all_agent_names = _unique(
            [_agent_name(session.agent) for session in scope.sessions]
            + [_agent_name(message.agent) for message in scope.messages]
        )
        agents_in_use = [name for name in all_agent_names if name != "unknown"]
        projects_in_scope = _unique(
            session.project_id for session in scope.sessions if session.project_id
        )
        subagent_tool_calls = total.subagent_calls
        recorded_session_cost = None
        recorded_session_cost_known = 0
        recorded_session_tokens = TokenUsage()
        for session in scope.active_sessions:
            recorded_session_tokens = recorded_session_tokens + session.recorded_tokens
            if session.recorded_cost is not None:
                recorded_session_cost = (recorded_session_cost or 0.0) + session.recorded_cost
                recorded_session_cost_known += 1
        unknown_agent_roots = sum(1 for s in root_sessions if _session_agent(s) == "unknown")

        return {
            "range": time_range.to_dict(),
            "totals": {
                "sessions": len(scope.sessions),
                "active_sessions": len(scope.active_sessions),
                "root_sessions": len(root_sessions),
                "child_sessions": len(child_sessions),
                "child_session_invocations": len(child_sessions),
                "subagent_tool_calls": subagent_tool_calls,
                "subagent_evidence_note": DELEGATION_OVERLAP_NOTE,
                "messages": total.messages,
                "user_messages": sum(1 for m in scope.messages if m.role == "user"),
                "assistant_messages": total.model_calls,
                "model_calls": total.model_calls,
                "projects": len(projects_in_scope),
                "agents": len(agents_in_use),
                "unknown_agent_messages": sum(
                    1 for message in scope.messages if _agent_name(message.agent) == "unknown"
                ),
                "unknown_agent_roots": unknown_agent_roots,
                "tokens": total.tokens.to_dict(),
                "recorded_cost": total.recorded_cost,
                "recorded_cost_messages": total.cost_known,
                "recorded_cost_unknown_messages": total.cost_unknown,
                "estimated_cost": total.estimated_cost,
                "priced_messages": total.priced,
                "unpriced_messages": total.unpriced,
                "tool_calls": total.tool_calls,
                "duration_ms": total.duration_ms,
                "first_message_ms": total.first_ms,
                "last_message_ms": total.last_ms,
                "first_completed_ms": total.first_completed_ms,
                "last_completed_ms": total.last_completed_ms,
            },
            "untimed": {
                "sessions_excluded": scope.untimed_sessions,
                "messages_excluded": scope.untimed_messages,
                "note": "records without timestamps are only included in the all-time range",
            },
            "accounting": {
                "tokens_total": "input + output + reasoning (non-cache)",
                "tokens_cache_total": "cache_read + cache_write",
                "tokens_prompt_total": "input + cache_read + cache_write",
                "recorded_cost": "provider-reported per-message USD; absent = unknown (never zero)",
                "estimated_cost": "API-equivalent estimate from the configured pricing table; unpriced = null",
                "duration": "wall-clock span max(completed)-min(created) over messages in scope; includes idle; not compute time",
            },
            "top_models": models[:5],
            "top_agents": self._agent_items(scope)[:5],
            "top_projects": self._project_items(scope)[:5],
            "series": self._series(scope, "day"),
            "cross_check": {
                "recorded_session_cost": _money(recorded_session_cost),
                "recorded_session_cost_sessions": recorded_session_cost_known,
                "recorded_session_tokens": recorded_session_tokens.to_dict(),
                "message_recorded_cost": total.recorded_cost,
                "message_tokens": total.tokens.to_dict(),
                "note": (
                    "session_v2 aggregates are recorded per-session totals shown for cross-check only; "
                    "they are never summed with message totals."
                ),
            },
            "coverage": {
                "range_days": self._range_days(time_range),
                "pricing_configured": bool(self.pricing.models or self.pricing.default),
            },
        }

    def _range_days(self, time_range: TimeRange) -> Optional[int]:
        if not time_range.bounded:
            return None
        assert time_range.start_ms is not None and time_range.end_ms is not None
        # Local calendar days (DST-safe), counting both endpoints.
        return max(
            1,
            (local_date(time_range.end_ms - 1) - local_date(time_range.start_ms)).days + 1,
        )

    # ----------------------------------------------------------------- models
    def models(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        items = self._model_items(scope, scope.messages)
        total = _aggregate(scope, scope.messages)
        unpriced = [item for item in items if item["unpriced_messages"] > 0]
        series_by_model: List[Dict[str, Any]] = []
        for item in items:
            key_messages = [
                message for message in scope.messages if message.model.slug == item["slug"]
            ]
            series_buckets: Dict[str, Bucket] = {}
            for message in key_messages:
                key = bucket_key(message.time_created, "day")
                if key is None:
                    continue
                series_buckets.setdefault(key, Bucket()).add(
                    message, scope.estimation(message)
                )
            keys = self._fill_bucket_keys(scope, "day", list(series_buckets))
            series_by_model.append(
                {
                    "slug": item["slug"],
                    "key": item["key"],
                    "series": [
                        {"date": key, **series_buckets.get(key, Bucket()).to_dict()}
                        for key in keys
                    ],
                }
            )
        return {
            "range": time_range.to_dict(),
            "models": items,
            "model_count": len(items),
            "totals": {
                "calls": total.model_calls,
                "tokens": total.tokens.to_dict(),
                "recorded_cost": total.recorded_cost,
                "estimated_cost": total.estimated_cost,
                "priced_messages": total.priced,
                "unpriced_messages": total.unpriced,
            },
            "unpriced_models": [
                {
                    "key": item["key"],
                    "calls": item["calls"],
                    "tokens_total": item["tokens"]["total"],
                }
                for item in unpriced
            ],
            "series": series_by_model,
            "note": "Estimated cost is an API-equivalent estimate and is null when no price is configured.",
        }

    # ----------------------------------------------------------------- agents
    def _agent_items(self, scope: Scope) -> List[Dict[str, Any]]:
        message_groups: Dict[str, List[NormalizedMessage]] = {}
        for message in scope.messages:
            message_groups.setdefault(_agent_name(message.agent), []).append(message)
        session_groups: Dict[str, List[NormalizedSession]] = {}
        for session in scope.sessions:
            session_groups.setdefault(_agent_name(session.agent), []).append(session)

        names = _unique(list(session_groups.keys()) + list(message_groups.keys()))
        items: List[Dict[str, Any]] = []
        for name in names:
            messages = message_groups.get(name, [])
            sessions = session_groups.get(name, [])
            bucket = _aggregate(scope, messages)
            if name == "unknown" and bucket.model_calls == 0:
                # Unattributed rows/sessions are reported as counts, not invented agents.
                continue
            models: Dict[ModelKey, int] = {}
            for message in messages:
                models[message.model] = models.get(message.model, 0) + 1
            tool_counts: Dict[str, int] = {}
            for message in messages:
                for call in message.tool_calls:
                    tool_counts[call.name] = tool_counts.get(call.name, 0) + 1
            child_sessions = [session for session in sessions if session.is_child]
            series: Dict[str, int] = {}
            for message in messages:
                key = bucket_key(message.time_created, "day")
                if key:
                    series[key] = series.get(key, 0) + 1
            keys = self._fill_bucket_keys(scope, "day", list(series.keys()))
            items.append(
                {
                    "agent": name,
                    "sessions": len(sessions),
                    "root_sessions": len([s for s in sessions if not s.is_child]),
                    "child_sessions": len(child_sessions),
                    "child_session_invocations": len(child_sessions),
                    "messages": bucket.messages,
                    "model_calls": bucket.model_calls,
                    "tokens": bucket.tokens.to_dict(),
                    "recorded_cost": bucket.recorded_cost,
                    "estimated_cost": bucket.estimated_cost,
                    "priced_messages": bucket.priced,
                    "unpriced_messages": bucket.unpriced,
                    "tool_calls": [{"name": k, "count": v} for k, v in sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
                    "tool_call_count": bucket.tool_calls,
                    "subagent_tool_calls": bucket.subagent_calls,
                    "models": [
                        {"key": key.display, "slug": key.slug, "calls": count}
                        for key, count in sorted(models.items(), key=lambda kv: (-kv[1], kv[0].slug))
                    ],
                    "duration_ms": bucket.duration_ms,
                    "first_seen": iso(bucket.first_ms),
                    "last_seen": iso(bucket.last_ms),
                    "series": [
                        {"date": key, "model_calls": series.get(key, 0)} for key in keys
                    ],
                }
            )
        items.sort(key=lambda item: (-item["tokens"]["total"], -item["model_calls"], item["agent"]))
        return items

    def agents(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        items = self._agent_items(scope)
        observed = {_agent_name(session.agent) for session in scope.sessions}
        observed.update(_agent_name(message.agent) for message in scope.messages)
        configured = list(self.settings.known_agents)
        unused = [name for name in configured if name not in observed]
        child_sessions = [session for session in scope.sessions if session.is_child]
        total = _aggregate(scope, scope.messages)
        empty_agent_sessions = sum(1 for s in scope.sessions if _session_agent(s) == "unknown")
        empty_agent_roots = sum(
            1 for s in scope.sessions if (not s.is_child) and _session_agent(s) == "unknown"
        )
        return {
            "range": time_range.to_dict(),
            "agents": items,
            "agent_count": len(items),
            "delegation_health": {
                "child_session_invocations": len(child_sessions),
                "subagent_tool_calls": total.subagent_calls,
                "root_agents": _unique(_agent_name(s.agent) for s in scope.sessions if not s.is_child),
                "delegating_agents": _unique(
                    _agent_name(message.agent)
                    for message in scope.messages
                    if message.subagent_call_count
                ),
                "note": DELEGATION_OVERLAP_NOTE,
            },
            "configured_agents": configured,
            "configured_inventory_available": bool(configured),
            "configured_but_unused": unused,
            "configured_but_unused_note": (
                "No expected-agent inventory is configured."
                if not configured
                else "Agent names expected by the operator but absent from the selected range."
            ),
            "unknown_agent_messages": sum(
                1 for message in scope.messages if _agent_name(message.agent) == "unknown"
            ),
            "unknown_agent_sessions": sum(
                1 for session in scope.sessions if _agent_name(session.agent) == "unknown"
            ),
            "empty_agent_sessions": empty_agent_sessions,
            "empty_agent_roots": empty_agent_roots,
            "agent_identity_note": (
                "Session/root counts use the session-level agent. A session with no recorded "
                "agent (legacy/default) is labelled 'unknown' and is never attributed to a "
                "configured agent such as 'general'. Message-level agents describe individual "
                "model calls and are reported separately."
            ),
        }

    # --------------------------------------------------------------- projects
    def _project_items(self, scope: Scope) -> List[Dict[str, Any]]:
        session_groups: Dict[str, List[NormalizedSession]] = {}
        for session in scope.sessions:
            session_groups.setdefault(session.project_id or "unknown", []).append(session)
        message_groups: Dict[str, List[NormalizedMessage]] = {}
        for message in scope.messages:
            session = self.sessions_by_id.get(message.session_id)
            key = (session.project_id if session else None) or "unknown"
            message_groups.setdefault(key, []).append(message)
        projects_by_id = {project.id: project for project in self.project_records}
        keys = _unique(list(session_groups.keys()) + list(message_groups.keys()))
        items: List[Dict[str, Any]] = []
        for key in keys:
            sessions = session_groups.get(key, [])
            messages = message_groups.get(key, [])
            bucket = _aggregate(scope, messages)
            project = projects_by_id.get(key)
            models: Dict[ModelKey, int] = {}
            for message in messages:
                if message.is_assistant:
                    models[message.model] = models.get(message.model, 0) + 1
            agents = _unique(
                name
                for name in (
                    [_agent_name(session.agent) for session in sessions]
                    + [_agent_name(message.agent) for message in messages if message.is_assistant]
                )
                if name != "unknown"
            )
            last_activity = None
            for session in sessions:
                if session.time_updated and (last_activity is None or session.time_updated > last_activity):
                    last_activity = session.time_updated
            for message in messages:
                if message.time_created and (last_activity is None or message.time_created > last_activity):
                    last_activity = message.time_created
            items.append(
                {
                    "id": key,
                    "name": project.display_name if project else ("unknown" if key == "unknown" else key),
                    "worktree": project.worktree if project else None,
                    "vcs": project.vcs if project else None,
                    "sessions": len(sessions),
                    "root_sessions": len([s for s in sessions if not s.is_child]),
                    "child_sessions": len([s for s in sessions if s.is_child]),
                    "messages": bucket.messages,
                    "model_calls": bucket.model_calls,
                    "tokens": bucket.tokens.to_dict(),
                    "recorded_cost": bucket.recorded_cost,
                    "estimated_cost": bucket.estimated_cost,
                    "tool_calls": bucket.tool_calls,
                    "models": [
                        {"key": model.display, "slug": model.slug, "calls": count}
                        for model, count in sorted(models.items(), key=lambda kv: (-kv[1], kv[0].slug))
                    ],
                    "agents": agents,
                    "last_activity_ms": last_activity,
                    "last_activity": iso(last_activity),
                    "duration_ms": bucket.duration_ms,
                }
            )
        items.sort(key=lambda item: (-item["tokens"]["total"], item["name"]))
        return items

    def projects(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        items = self._project_items(scope)
        return {
            "range": time_range.to_dict(),
            "projects": items,
            "project_count": len(items),
            "all_projects": [project.to_dict() for project in self.project_records],
        }

    # --------------------------------------------------------------- sessions
    def sessions_list(
        self,
        range_spec: Optional[str] = "all",
        project: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        sort: str = "recent",
    ) -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        items = [
            self._session_item(session, scope.messages_by_session.get(session.id, []), scope)
            for session in scope.active_sessions
        ]
        items = self._filter_sessions(items, project=project, agent=agent, model=model, q=q)
        reverse = True
        sort_key = {
            "recent": lambda item: (item["time_created"] or 0),
            "tokens": lambda item: item["tokens"]["total"],
            "messages": lambda item: item["message_count"],
            "duration": lambda item: item["duration_ms"] or 0,
            "cost": lambda item: item["estimated_cost"] or item["recorded_cost"] or 0,
            "title": lambda item: (item["title"] or "").lower(),
        }.get(sort)
        if sort_key is None:
            raise AnalyticsError(
                "unsupported sort %r (expected recent, tokens, messages, duration, cost, title)"
                % (sort,)
            )
        if sort == "title":
            reverse = False
        items.sort(key=sort_key, reverse=reverse)

        safe_limit = max(1, min(int(limit or 50), 500))
        safe_offset = max(0, int(offset or 0))
        total = len(items)
        page = items[safe_offset : safe_offset + safe_limit]
        return {
            "range": time_range.to_dict(),
            "sessions": page,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "has_more": safe_offset + len(page) < total,
            "titles_enabled": self.settings.store_titles,
            "filters": {
                "project": project,
                "agent": agent,
                "model": model,
                "q": q,
                "sort": sort,
            },
        }

    def _filter_sessions(
        self,
        items: Sequence[Dict[str, Any]],
        project: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[str] = None,
        q: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        filtered = list(items)
        if project:
            needle = project.strip().lower()
            filtered = [
                item
                for item in filtered
                if needle
                in (
                    "%s %s"
                    % (item["project_id"] or "", item["project_name"] or "")
                ).lower()
            ]
        if agent:
            needle = agent.strip().lower()
            filtered = [
                item for item in filtered if needle == str(item["agent"]).lower()
            ]
        if model:
            needle = model.strip().lower()
            filtered = [
                item
                for item in filtered
                if needle in str(item["model"].get("slug") or "").lower()
                or needle in str(item["model"].get("key") or "").lower()
            ]
        if q:
            needle = q.strip().lower()
            filtered = [
                item
                for item in filtered
                if needle
                in " ".join(
                    str(part or "")
                    for part in (
                        item["id"],
                        item["title"],
                        item["agent"],
                        item["project_name"],
                        item["model"].get("slug"),
                    )
                ).lower()
            ]
        return filtered

    def session_detail(self, session_id: str, range_spec: Optional[str] = "all") -> Optional[Dict[str, Any]]:
        session = self.sessions_by_id.get(session_id)
        if session is None:
            return None
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        scoped_messages = scope.messages_by_session.get(session.id, [])
        bucket = _aggregate(scope, scoped_messages)
        ancestors = self._ancestors(session.id)
        descendants = self._descendants(session.id)

        timeline: List[Dict[str, Any]] = []
        previous_assistant: Optional[NormalizedMessage] = None
        for index, message in enumerate(scoped_messages, start=1):
            estimate = scope.estimation(message)
            item: Dict[str, Any] = {
                "index": index,
                "id": message.id,
                "seq": message.seq,
                "role": message.role,
                "agent": _agent_name(message.agent),
                "model": message.model.to_dict(),
                "time_created": message.time_created,
                "time_completed": message.time_completed,
                "created": iso(message.time_created),
                "completed": iso(message.time_completed),
                "duration_ms": message.duration_ms,
                "tokens": message.tokens.to_dict(),
                "cost_recorded": message.cost,
                "cost_known": message.cost is not None,
                "cost_estimated": None if estimate.cost is None else _money(estimate.cost),
                "tools": [call.to_dict() for call in message.tool_calls],
                "tool_call_count": len(message.tool_calls),
                "subagent_calls": message.subagent_call_count,
                "finish": message.finish,
            }
            if message.is_assistant:
                if previous_assistant is not None:
                    item["agent_changed"] = _agent_name(previous_assistant.agent) != _agent_name(
                        message.agent
                    )
                    item["model_changed"] = (
                        previous_assistant.model.display != message.model.display
                    )
                    item["variant_changed"] = (
                        previous_assistant.model.variant != message.model.variant
                    )
                else:
                    item["agent_changed"] = False
                    item["model_changed"] = False
                    item["variant_changed"] = False
                previous_assistant = message
            else:
                item["agent_changed"] = False
                item["model_changed"] = False
                item["variant_changed"] = False
            timeline.append(item)

        tool_summary: Dict[str, int] = {}
        for message in scoped_messages:
            for call in message.tool_calls:
                tool_summary[call.name] = tool_summary.get(call.name, 0) + 1

        model_history: List[Dict[str, Any]] = []
        for message in scoped_messages:
            if not message.is_assistant:
                continue
            entry = {"model": message.model.to_dict(), "agent": _agent_name(message.agent)}
            if not model_history or (
                model_history[-1]["model"]["slug"] != entry["model"]["slug"]
                or model_history[-1]["agent"] != entry["agent"]
            ):
                entry["at"] = iso(message.time_created)
                entry["time_created"] = message.time_created
                model_history.append(entry)

        counting_note = (
            "'Messages' is the number of message rows in range; 'Model calls' is the "
            "number of assistant rows. The model/agent history count can differ from "
            "both because consecutive runs of the same model/agent collapse into one "
            "segment (and retried/switched calls may be omitted)."
        )

        children = []
        for child, depth in descendants:
            child_item = self._session_item(
                child, scope.messages_by_session.get(child.id, []), scope
            )
            child_item["relative_depth"] = depth
            children.append(child_item)

        return {
            "range": time_range.to_dict(),
            "titles_enabled": self.settings.store_titles,
            "session": self._session_item(session, scoped_messages, scope),
            "ancestors": [
                {
                    "id": ancestor.id,
                    "title": self.title_of(ancestor),
                    "agent": _agent_name(ancestor.agent),
                    "model": ancestor.model.to_dict(),
                    "time_created": ancestor.time_created,
                }
                for ancestor in ancestors
            ],
            "children": children,
            "timeline": timeline,
            "totals": bucket.to_dict(),
            "tool_summary": [
                {"name": name, "count": count}
                for name, count in sorted(tool_summary.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
            "model_history": model_history,
            "counting": {
                "messages": bucket.messages,
                "model_calls": bucket.model_calls,
                "model_history_segments": len(model_history),
                "note": counting_note,
            },
            "recorded_session": {
                "cost": session.recorded_cost,
                "tokens": session.recorded_tokens.to_dict(),
                "summary_files": session.summary_files,
                "summary_additions": session.summary_additions,
                "summary_deletions": session.summary_deletions,
                "note": "recorded per-session aggregates from session_v2 (cross-check only, never added to message totals)",
            },
            "notes": [
                "Child sessions are listed for structure; their tokens are not included in this session's totals.",
                "Timeline and child totals cover messages inside the selected range only.",
                "Duration shown is a wall-clock span (earliest created -> last completed) and includes idle time; it is not active compute time.",
            ],
        }

    # ------------------------------------------------------------------ usage
    def usage(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        session_buckets: Dict[str, Bucket] = {}
        for message in scope.messages:
            session_buckets.setdefault(message.session_id, Bucket()).add(
                message, scope.estimation(message)
            )
        per_session_tokens = [bucket.tokens.total for bucket in session_buckets.values()]
        message_tokens = [message.tokens.total for message in scope.messages]
        total = _aggregate(scope, scope.messages)

        cache = {
            "cache_read": total.tokens.cache_read,
            "cache_write": total.tokens.cache_write,
            "input": total.tokens.input,
            "prompt_tokens": total.tokens.prompt_total,
            "hit_rate": _ratio(total.tokens.cache_read, total.tokens.input + total.tokens.cache_read),
        }

        switches = 0
        variant_switches = 0
        sessions_with_switch = 0
        sessions_with_multiple_calls = 0
        for session_id, messages in scope.messages_by_session.items():
            assistant_messages = [m for m in messages if m.is_assistant]
            if len(assistant_messages) >= 2:
                sessions_with_multiple_calls += 1
            local_switches = 0
            for previous, current in zip(assistant_messages, assistant_messages[1:]):
                if previous.model.display != current.model.display:
                    local_switches += 1
                if previous.model.variant != current.model.variant:
                    variant_switches += 1
            switches += local_switches
            if local_switches:
                sessions_with_switch += 1

        tool_counts: Dict[str, Dict[str, set]] = {}
        for message in scope.messages:
            for call in message.tool_calls:
                entry = tool_counts.setdefault(call.name, {"count": 0, "sessions": set()})
                entry["count"] += 1
                entry["sessions"].add(message.session_id)

        heavy = sorted(
            (
                {
                    "id": session_id,
                    "title": self.title_of(self.sessions_by_id.get(session_id)),
                    "agent": _agent_name(
                        self.sessions_by_id.get(session_id).agent
                        if self.sessions_by_id.get(session_id)
                        else None
                    ),
                    "tokens_total": bucket.tokens.total,
                    "tokens": bucket.tokens.to_dict(),
                    "recorded_cost": bucket.recorded_cost,
                    "estimated_cost": bucket.estimated_cost,
                    "model_calls": bucket.model_calls,
                }
                for session_id, bucket in session_buckets.items()
            ),
            key=lambda item: item["tokens_total"],
            reverse=True,
        )[:10]

        def _buckets(values: Sequence[int]) -> List[Dict[str, Any]]:
            edges = [
                (0, 0, "0"),
                (1, 1_000, "1-1k"),
                (1_001, 10_000, "1k-10k"),
                (10_001, 100_000, "10k-100k"),
                (100_001, 1_000_000, "100k-1M"),
                (1_000_001, None, ">1M"),
            ]
            output = []
            for low, high, label in edges:
                if high is None:
                    count = sum(1 for value in values if value >= low)
                else:
                    count = sum(1 for value in values if low <= value <= high)
                output.append({"bucket": label, "count": count})
            return output

        cost_per_session = [
            bucket.estimated_cost
            for bucket in session_buckets.values()
            if bucket.estimated_cost is not None
        ]

        return {
            "range": time_range.to_dict(),
            "sessions": len(session_buckets),
            "messages": len(scope.messages),
            "tokens_per_session": {
                "count": len(per_session_tokens),
                "mean": _mean(per_session_tokens),
                "median": _percentile(per_session_tokens, 0.5),
                "p90": _percentile(per_session_tokens, 0.9),
                "max": max(per_session_tokens) if per_session_tokens else None,
                "min": min(per_session_tokens) if per_session_tokens else None,
            },
            "tokens_per_message": {
                "count": len(message_tokens),
                "mean": _mean(message_tokens),
                "median": _percentile(message_tokens, 0.5),
                "p90": _percentile(message_tokens, 0.9),
            },
            "input_output_ratio": _ratio(total.tokens.input, total.tokens.output),
            "cache": cache,
            "model_switching": {
                "total_switches": switches,
                "variant_switches": variant_switches,
                "sessions_with_switch": sessions_with_switch,
                "sessions_with_multiple_calls": sessions_with_multiple_calls,
                "switches_per_session": _ratio(switches, len(session_buckets)),
                "switch_rate": _ratio(sessions_with_switch, sessions_with_multiple_calls),
                "definition": (
                    "A model switch is a change of provider/model between consecutive assistant "
                    "messages in one session. Variant-only changes are reported separately."
                ),
            },
            "tool_usage": [
                {"name": name, "count": entry["count"], "sessions": len(entry["sessions"])}
                for name, entry in sorted(
                    tool_counts.items(), key=lambda kv: (-kv[1]["count"], kv[0])
                )
            ],
            "distributions": {
                "session_tokens": _buckets(per_session_tokens),
                "message_tokens": _buckets(message_tokens),
            },
            "heavy_sessions": heavy,
            "cost": {
                "recorded_cost": total.recorded_cost,
                "recorded_cost_messages": total.cost_known,
                "recorded_cost_unknown_messages": total.cost_unknown,
                "estimated_cost": total.estimated_cost,
                "priced_messages": total.priced,
                "unpriced_messages": total.unpriced,
                "estimated_cost_per_session_mean": _mean(cost_per_session),
                "sessions_with_estimate": len(cost_per_session),
                "note": (
                    "Recorded cost is provider-reported; unknown costs stay unknown (never zero). "
                    "Estimated cost is an API-equivalent figure from the configured pricing table "
                    "and is null for unpriced models. They answer different questions."
                ),
                "unknown_pricing_messages": total.unpriced,
            },
            "notes": [
                "Token categories are never folded together; cache_read/cache_write are reported separately.",
                "Duration-based statistics are wall-clock, not active compute time.",
            ],
        }

    # ----------------------------------------------------------------- google
    def google(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        """Google-provider expenditure derived from message rows.

        The selected range scopes messages.  Spend per message is the
        provider-recorded ``cost`` when present, otherwise the configured
        pricing estimate, otherwise unknown (never zero).  Session spend is
        computed only to describe the per-session distribution; it is never
        added to message totals, and ``session_v2`` aggregates are ignored.
        """
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        google_messages = [
            message
            for message in scope.messages
            if (message.model.provider or "").strip().lower() == "google"
        ]
        priced = [
            (message,) + _message_spend(message, scope.estimation(message))
            for message in google_messages
        ]

        total = SpendBucket()
        by_agent: Dict[str, SpendBucket] = {}
        by_model: Dict[ModelKey, SpendBucket] = {}
        by_variant: Dict[str, SpendBucket] = {}
        by_session: Dict[str, SpendBucket] = {}

        for message, source, amount in priced:
            total.add(message, source, amount)
            by_agent.setdefault(_agent_name(message.agent), SpendBucket()).add(
                message, source, amount
            )
            by_model.setdefault(message.model, SpendBucket()).add(message, source, amount)
            variant = message.model.variant or "none"
            by_variant.setdefault(variant, SpendBucket()).add(message, source, amount)
            by_session.setdefault(message.session_id, SpendBucket()).add(
                message, source, amount
            )

        def _spend_sort(pair: Tuple[Any, SpendBucket]) -> Tuple[Any, ...]:
            key, bucket = pair
            if isinstance(key, ModelKey):
                label = key.slug
            else:
                label = str(key)
            return (
                bucket.spend_usd is not None,
                bucket.spend_usd or 0.0,
                bucket.known_messages,
                bucket.messages,
                label,
            )

        agent_items: List[Dict[str, Any]] = []
        for agent, bucket in sorted(by_agent.items(), key=_spend_sort, reverse=True):
            item: Dict[str, Any] = {"agent": agent}
            item.update(bucket.to_dict())
            agent_items.append(item)

        model_items: List[Dict[str, Any]] = []
        for key, bucket in sorted(by_model.items(), key=_spend_sort, reverse=True):
            item = {
                "key": key.display,
                "slug": key.slug,
                "provider": key.provider,
                "model": key.model,
                "variant": key.variant,
                "known": key.is_known,
            }
            item.update(bucket.to_dict())
            model_items.append(item)

        variant_items: List[Dict[str, Any]] = []
        for variant, bucket in sorted(by_variant.items(), key=_spend_sort, reverse=True):
            item = {"variant": variant}
            item.update(bucket.to_dict())
            variant_items.append(item)

        session_values = [
            bucket.spend for bucket in by_session.values() if bucket.known_messages
        ]
        sessions = {
            "count": len(by_session),
            "with_known_spend": len(session_values),
            "unknown_only": sum(
                1 for bucket in by_session.values() if not bucket.known_messages
            ),
            "median_spend_usd": _percentile(session_values, 0.5),
            "p90_spend_usd": _percentile(session_values, 0.9),
            "definition": (
                "Per-session spend groups Google message rows. Sessions with only unknown "
                "spend are counted but excluded from median/p90; unknown dollars are never "
                "treated as zero."
            ),
        }

        spent = total.spend_usd
        allowance = round(float(self.settings.google_allowance_usd), 6)
        remaining = None if spent is None else round(allowance - spent, 6)
        remaining_display = (
            None if remaining is None else round(max(0.0, remaining), 6)
        )

        range_days = self._range_days(time_range)
        projection: Dict[str, Any] = {
            "label": "projection (estimated)",
            "available": False,
            "daily_average_usd": None,
            "weekly_usd": None,
            "month_end_usd": None,
            "range_days": range_days,
            "basis": "",
            "note": (
                "Linear extrapolation from observed spend; it is not a bill and is not a "
                "guarantee. Unknown spend is excluded from the extrapolation."
            ),
        }
        basis_parts: List[str] = []

        if time_range.bounded:
            days = range_days
            scope_basis = "the selected range"
        else:
            timestamps = [
                message.time_created
                for message in google_messages
                if message.time_created is not None
            ]
            days = (
                (local_date(max(timestamps)) - local_date(min(timestamps))).days + 1
                if timestamps
                else None
            )
            scope_basis = "the observed Google history"
        if google_messages and spent is not None and days:
            daily = total.spend / days
            projection["daily_average_usd"] = _money(daily)
            projection["weekly_usd"] = _money(daily * 7)
            basis_parts.append(
                "daily/weekly = known Google spend / %d day(s) in %s" % (days, scope_basis)
            )

        # Month-end projection is independent of the selected range: it uses the
        # current local calendar month across all indexed messages so that a
        # narrow range does not hide month-to-date spend.
        now = now_ms()
        today = local_date(now)
        month_start = _date(today.year, today.month, 1)
        if today.month == 12:
            month_next = _date(today.year + 1, 1, 1)
        else:
            month_next = _date(today.year, today.month + 1, 1)
        month_start_ms = midnight_ms(month_start)
        month_next_ms = midnight_ms(month_next)
        month_bucket = SpendBucket()
        for message in self.messages:
            if (message.model.provider or "").strip().lower() != "google":
                continue
            if message.time_created is None:
                continue
            if not (month_start_ms <= message.time_created < month_next_ms):
                continue
            estimation = self.pricing.estimate(message.model, message.tokens)
            source, amount = _message_spend(message, estimation)
            month_bucket.add(message, source, amount)
        if month_bucket.known_messages and month_bucket.spend_usd is not None:
            elapsed_days = today.day
            days_in_month = calendar.monthrange(today.year, today.month)[1]
            month_end = month_bucket.spend_usd / elapsed_days * days_in_month
            projection["month_end_usd"] = _money(month_end)
            basis_parts.append(
                "month_end = current-month known spend / %d elapsed day(s) x %d days in month"
                % (elapsed_days, days_in_month)
            )

        projection["available"] = bool(basis_parts)
        projection["basis"] = (
            "; ".join(basis_parts)
            if basis_parts
            else "No Google messages with known spend; no projection is fabricated."
        )

        quality = _cost_quality(total.reported_messages, total.estimated_messages)
        return {
            "range": time_range.to_dict(),
            "available": bool(google_messages),
            "provider": "google",
            "messages": total.messages,
            "model_calls": total.model_calls,
            "tokens": total.tokens.to_dict(),
            "allowance_usd": allowance,
            "allowance_source": "configured",
            "spent_usd": spent,
            "remaining_usd": remaining,
            "remaining_display_usd": remaining_display,
            "spend_source": {
                "reported": total.reported_messages,
                "estimated": total.estimated_messages,
                "unknown": total.unknown_messages,
            },
            "cost_quality": quality,
            "cost_quality_definition": GOOGLE_COST_QUALITY[quality],
            "priced_share": _ratio(total.known_messages, total.messages),
            "unknown_messages": total.unknown_messages,
            "unknown_tokens": total.unknown_tokens,
            "by_agent": agent_items,
            "by_model": model_items,
            "by_variant": variant_items,
            "sessions": sessions,
            "projection": projection,
            "budget_events": [],
            "ledger_available": False,
            "ledger_note": GOOGLE_LEDGER_NOTE,
            "notes": [
                "Spend is summed over message rows only; session_v2 aggregates are ignored.",
                "Recorded cost is provider-reported; estimates are API-equivalent list prices, not money paid.",
                "Unknown spend is reported as null, never zero.",
            ],
        }

    # ----------------------------------------------------------------- trends
    def trends(self, range_spec: Optional[str] = "all", bucket: str = "day") -> Dict[str, Any]:
        if bucket not in ("day", "week"):
            raise AnalyticsError("unsupported bucket %r (expected 'day' or 'week')" % (bucket,))
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        series = self._series(scope, bucket)
        totals = _aggregate(scope, scope.messages)
        return {
            "range": time_range.to_dict(),
            "bucket": bucket,
            "series": series,
            "bucket_count": len(series),
            "totals": totals.to_dict(),
            "note": "Buckets are local calendar days/weeks; empty buckets are included for continuity.",
        }

    # ------------------------------------------------------------- delegation
    def delegation(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        node_ids: List[str] = [session.id for session in scope.active_sessions]
        for session in scope.active_sessions:
            for ancestor in self._ancestors(session.id):
                if ancestor.id not in node_ids:
                    node_ids.append(ancestor.id)

        nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []
        active_ids = {session.id for session in scope.active_sessions}
        node_id_set = set(node_ids)
        for session_id in node_ids:
            session = self.sessions_by_id.get(session_id)
            if session is None:
                continue
            messages = scope.messages_by_session.get(session_id, [])
            bucket = _aggregate(scope, messages)
            in_range = session_id in active_ids
            node = {
                "id": session.id,
                "short_id": session.id[-8:] if len(session.id) > 8 else session.id,
                "title": self.title_of(session),
                "agent": _agent_name(session.agent),
                "model": self._session_model(session).to_dict(),
                "project_id": session.project_id,
                "project_name": self.project_name(session.project_id),
                "parent_id": session.parent_id,
                "depth": self._depth(session.id),
                "is_child": session.is_child,
                "in_range": in_range,
                "tokens": bucket.tokens.to_dict(),
                "tokens_total": bucket.tokens.total,
                "messages": bucket.messages,
                "model_calls": bucket.model_calls,
                "recorded_cost": bucket.recorded_cost,
                "estimated_cost": bucket.estimated_cost,
                "time_created": session.time_created,
                "created": iso(session.time_created),
                "child_count": len(self.children_by_parent.get(session.id, [])),
            }
            nodes.append(node)
            if session.parent_id and session.parent_id in node_id_set:
                edges.append(
                    {
                        "parent": session.parent_id,
                        "child": session.id,
                        "child_agent": _agent_name(session.agent),
                        "child_model": self._session_model(session).to_dict(),
                        "child_tokens_total": bucket.tokens.total,
                        "child_model_calls": bucket.model_calls,
                    }
                )

        depth_histogram: Dict[str, int] = {}
        for node in nodes:
            key = str(node["depth"])
            depth_histogram[key] = depth_histogram.get(key, 0) + 1

        total = _aggregate(scope, scope.messages)
        child_sessions = [session for session in scope.sessions if session.is_child]
        roots = [session for session in scope.sessions if not session.is_child]
        child_counts: Dict[str, int] = {}
        for session in scope.sessions:
            if session.parent_id:
                child_counts[session.parent_id] = child_counts.get(session.parent_id, 0) + 1
        parents = set(child_counts)
        fanouts = list(child_counts.values())
        return {
            "range": time_range.to_dict(),
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "nodes": len(nodes),
                "in_range_nodes": len(scope.active_sessions),
                "roots": len(roots),
                "child_sessions": len(child_sessions),
                "child_session_invocations": len(child_sessions),
                "subagent_tool_calls": total.subagent_calls,
                "max_depth": max((node["depth"] for node in nodes), default=0),
                "depth_histogram": depth_histogram,
                "average_fanout": _mean(fanouts),
                "parents": len(parents),
                "agents": _unique(node["agent"] for node in nodes if node["is_child"]),
            },
            "note": (
                "Edges come from session_v2.parent_id (child_session_invocations). 'subagent' tool "
                "calls are an independent confirmation channel and are not added to the edge count. "
                + DELEGATION_OVERLAP_NOTE
                + " Node token totals are scoped to the selected range; ancestors outside the range "
                "appear as context (in_range=false) with zero in-range totals."
            ),
        }

    # ---------------------------------------------------------------- pricing
    def pricing_report(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        time_range = self.parse_range(range_spec)
        scope = self._scope(time_range)
        priced = 0
        unpriced = 0
        with_tokens = 0
        unpriced_models: Dict[str, Dict[str, Any]] = {}
        for message in scope.messages:
            if not message.tokens.has_any:
                continue
            with_tokens += 1
            estimate = scope.estimation(message)
            if estimate.cost is None:
                unpriced += 1
                key = message.model.slug
                entry = unpriced_models.setdefault(
                    key,
                    {"key": message.model.display, "slug": key, "messages": 0, "tokens_total": 0},
                )
                entry["messages"] += 1
                entry["tokens_total"] += message.tokens.total
            else:
                priced += 1
        payload = self.pricing.to_dict(include_models=True)
        payload.update(
            {
                "range": time_range.to_dict(),
                "coverage": {
                    "messages_with_tokens": with_tokens,
                    "priced_messages": priced,
                    "unpriced_messages": unpriced,
                    "priced_share": _ratio(priced, with_tokens),
                    "unpriced_models": sorted(
                        unpriced_models.values(),
                        key=lambda item: (-item["tokens_total"], item["slug"]),
                    ),
                },
                "note": (
                    "No pricing is configured, so every API-equivalent estimate is unknown (null). "
                    "Recorded provider cost is reported separately."
                    if not (self.pricing.models or self.pricing.default)
                    else "Estimated cost is API-equivalent, not money paid."
                ),
            }
        )
        return payload

    # ----------------------------------------------------------------- config
    def config(self) -> Dict[str, Any]:
        database = self.database
        return {
            "application": "opencode-observatory",
            "version": _version(),
            "settings": self.settings.to_dict(),
            "store": {
                "path": str(self.store.path),
                "schema_version": self.store.schema_version,
                "store_schema_version": self.store.get_meta("store_schema_version"),
                "source_path": database.source_path,
                "counts": self.store.counts(),
            },
            "pricing": {
                "source": self.pricing.source,
                "path": self.pricing.path,
                "currency": self.pricing.currency,
                "unit": self.pricing.unit,
                "model_count": len(self.pricing.models),
                "error": self.pricing.error,
            },
            "google": {
                "allowance_usd": self.settings.google_allowance_usd,
                "allowance_source": "configured",
                "ledger_available": False,
                "ledger_note": GOOGLE_LEDGER_NOTE,
            },
            "privacy": {
                "read_only_source": True,
                "stores_message_text": False,
                "stores_tool_payloads": False,
                "stores_session_titles": self.settings.store_titles,
                "network_access": False,
            },
            "accounting_rules": list(ACCOUNTING_RULES),
        }

    # ------------------------------------------------------------------ export
    def bundle(self, range_spec: Optional[str] = "all") -> Dict[str, Any]:
        """Full analytics export used by the CLI ``export`` command."""
        from .timeutil import iso as _iso
        from .timeutil import now_ms

        return {
            "generated_at": _iso(now_ms()),
            "meta": self.meta(),
            "config": self.config(),
            "overview": self.overview(range_spec),
            "models": self.models(range_spec),
            "agents": self.agents(range_spec),
            "projects": self.projects(range_spec),
            "usage": self.usage(range_spec),
            "google": self.google(range_spec),
            "trends": self.trends(range_spec, "day"),
            "delegation": self.delegation(range_spec),
            "pricing": self.pricing_report(range_spec),
            "sessions": self.sessions_list(range_spec, limit=500)["sessions"],
        }


def _version() -> str:
    from . import __version__

    return __version__
