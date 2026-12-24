"""Canonical, storage-agnostic data model for the Observatory.

The model contains **structural metadata only**: identifiers, agents, model
keys, token counters, costs, timestamps and tool *names*.  Message text, tool
input payloads, credentials and prompts are never represented here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .timeutil import to_ms

__all__ = [
    "ModelKey",
    "TokenUsage",
    "NormalizedToolCall",
    "NormalizedMessage",
    "NormalizedSession",
    "NormalizedProject",
    "NormalizedDatabase",
    "SCHEMA_V1",
    "SCHEMA_V2",
    "as_int",
    "as_cost",
    "model_key_from",
    "model_key_from_column",
]

SCHEMA_V1 = "v1"
SCHEMA_V2 = "v2"


def as_int(value: Any) -> int:
    """Best-effort non-negative integer conversion (never raises)."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return 0
        return int(value) if value > 0 else 0
    if isinstance(value, str):
        try:
            return as_int(float(value.strip()))
        except (TypeError, ValueError):
            return 0
    return 0


def as_cost(value: Any) -> Optional[float]:
    """Best-effort cost conversion returning ``None`` when unknown/invalid.

    A cost is only "recorded" when the source provides a finite, non-negative
    number.  Everything else is treated as unknown rather than zero.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")) or number < 0:
            return None
        return number
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return as_cost(float(text))
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class ModelKey:
    """Provider / model / variant identity of a model call."""

    provider: Optional[str] = None
    model: Optional[str] = None
    variant: Optional[str] = None

    @property
    def is_known(self) -> bool:
        return bool(self.model)

    @property
    def display(self) -> str:
        """``provider/model`` or bare model id, or ``unknown``."""
        if self.provider and self.model:
            return "%s/%s" % (self.provider, self.model)
        if self.model:
            return self.model
        if self.provider:
            return "%s/unknown" % (self.provider,)
        return "unknown"

    @property
    def slug(self) -> str:
        """Display name with the variant appended (``provider/model#variant``)."""
        base = self.display
        return "%s#%s" % (base, self.variant) if self.variant else base

    @property
    def pricing_keys(self) -> Tuple[str, ...]:
        """Lookup keys in precedence order for the pricing engine."""
        keys: List[str] = []
        if self.provider and self.model:
            if self.variant:
                keys.append("%s/%s#%s" % (self.provider, self.model, self.variant))
            keys.append("%s/%s" % (self.provider, self.model))
        if self.model:
            if self.variant:
                keys.append("%s#%s" % (self.model, self.variant))
            keys.append(self.model)
        return tuple(keys)

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {
            "key": self.display,
            "provider": self.provider,
            "model": self.model,
            "variant": self.variant,
            "slug": self.slug,
            "known": self.is_known,
        }


def model_key_from(value: Any) -> ModelKey:
    """Build a :class:`ModelKey` from a JSON dict, string or ``None``.

    Tolerates the field-name variants found across OpenCode schema versions
    (``providerID`` / ``provider_id``; ``id`` / ``modelID`` / ``model``).
    """
    if isinstance(value, ModelKey):
        return value
    if isinstance(value, Mapping):
        provider = (
            value.get("providerID")
            or value.get("provider_id")
            or value.get("provider")
            or value.get("providerId")
        )
        model = (
            value.get("id")
            or value.get("modelID")
            or value.get("model_id")
            or value.get("model")
            or value.get("name")
        )
        variant = value.get("variant") or value.get("variantID")
        return ModelKey(
            provider=_clean(provider) or None,
            model=_clean(model) or None,
            variant=_clean(variant) or None,
        )
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ModelKey()
        variant: Optional[str] = None
        if "#" in text:
            text, _, variant = text.partition("#")
        if "/" in text:
            provider, _, model = text.partition("/")
            return ModelKey(
                provider=_clean(provider) or None,
                model=_clean(model) or None,
                variant=_clean(variant) or None,
            )
        return ModelKey(model=_clean(text), variant=_clean(variant) or None)
    return ModelKey()


def model_key_from_column(value: Any) -> ModelKey:
    """Parse a model column that may hold JSON text, a mapping or a plain id."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            parsed = parse_json_object(text)
            if parsed is not None:
                return model_key_from(parsed)
    return model_key_from(value)


def _clean(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return ""


@dataclass(frozen=True)
class TokenUsage:
    """Token counters.  Categories are always kept separate.

    ``total`` is ``input + output + reasoning`` exactly as specified; cache
    read/write are reported separately and are never folded into input/output.
    """

    input: int = 0
    output: int = 0
    reasoning: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output + self.reasoning

    @property
    def cache_total(self) -> int:
        return self.cache_read + self.cache_write

    @property
    def prompt_total(self) -> int:
        """All prompt-side tokens, cached or not (input + cache read/write)."""
        return self.input + self.cache_read + self.cache_write

    @property
    def has_any(self) -> bool:
        return bool(
            self.input or self.output or self.reasoning or self.cache_read or self.cache_write
        )

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        if not isinstance(other, TokenUsage):
            return NotImplemented
        return TokenUsage(
            input=self.input + other.input,
            output=self.output + other.output,
            reasoning=self.reasoning + other.reasoning,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
        )

    def to_dict(self) -> Dict[str, int]:
        return {
            "input": self.input,
            "output": self.output,
            "reasoning": self.reasoning,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "total": self.total,
            "cache_total": self.cache_total,
            "prompt_total": self.prompt_total,
        }

    @classmethod
    def zero(cls) -> "TokenUsage":
        return cls()

    @classmethod
    def from_message_data(cls, value: Any) -> "TokenUsage":
        """Extract counters from an assistant message ``data.tokens`` object."""
        if not isinstance(value, Mapping):
            return cls()
        cache = value.get("cache")
        cache_read = value.get("cache_read")
        cache_write = value.get("cache_write")
        if isinstance(cache, Mapping):
            cache_read = cache.get("read", cache_read)
            cache_write = cache.get("write", cache_write)
        return cls(
            input=as_int(value.get("input")),
            output=as_int(value.get("output")),
            reasoning=as_int(value.get("reasoning")),
            cache_read=as_int(cache_read),
            cache_write=as_int(cache_write),
        )


def sum_usage(items: Sequence[TokenUsage]) -> TokenUsage:
    total = TokenUsage()
    for item in items:
        total = total + item
    return total


@dataclass(frozen=True)
class NormalizedToolCall:
    """A tool invocation reduced to its structural identity."""

    name: str
    status: Optional[str] = None

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {"name": self.name, "status": self.status}


@dataclass(frozen=True)
class NormalizedMessage:
    """One row of ``session_message`` (one model call for ``assistant`` rows)."""

    id: str
    session_id: str
    role: str = "assistant"
    seq: Optional[int] = None
    agent: Optional[str] = None
    model: ModelKey = field(default_factory=ModelKey)
    time_created: Optional[int] = None
    time_streamed: Optional[int] = None
    time_completed: Optional[int] = None
    cost: Optional[float] = None
    tokens: TokenUsage = field(default_factory=TokenUsage)
    tool_calls: Tuple[NormalizedToolCall, ...] = ()
    finish: Optional[str] = None

    @property
    def is_assistant(self) -> bool:
        return self.role == "assistant"

    @property
    def has_recorded_cost(self) -> bool:
        return self.cost is not None

    @property
    def duration_ms(self) -> Optional[int]:
        if self.time_created is None or self.time_completed is None:
            return None
        return max(0, self.time_completed - self.time_created)

    @property
    def subagent_call_count(self) -> int:
        return sum(1 for call in self.tool_calls if call.name == "subagent")

    @property
    def tool_names(self) -> Tuple[str, ...]:
        return tuple(call.name for call in self.tool_calls)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "role": self.role,
            "seq": self.seq,
            "agent": self.agent,
            "model": self.model.to_dict(),
            "time_created": self.time_created,
            "time_streamed": self.time_streamed,
            "time_completed": self.time_completed,
            "cost": self.cost,
            "tokens": self.tokens.to_dict(),
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "finish": self.finish,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "NormalizedMessage":
        tokens = payload.get("tokens") or {}
        return cls(
            id=str(payload.get("id") or ""),
            session_id=str(payload.get("session_id") or ""),
            role=str(payload.get("role") or "assistant"),
            seq=payload.get("seq"),
            agent=payload.get("agent"),
            model=model_key_from(payload.get("model")),
            time_created=to_ms(payload.get("time_created")),
            time_streamed=to_ms(payload.get("time_streamed")),
            time_completed=to_ms(payload.get("time_completed")),
            cost=as_cost(payload.get("cost")),
            tokens=TokenUsage(
                input=as_int(tokens.get("input")),
                output=as_int(tokens.get("output")),
                reasoning=as_int(tokens.get("reasoning")),
                cache_read=as_int(tokens.get("cache_read")),
                cache_write=as_int(tokens.get("cache_write")),
            ),
            tool_calls=tuple(
                NormalizedToolCall(name=str(call.get("name") or ""), status=call.get("status"))
                for call in (payload.get("tool_calls") or [])
                if isinstance(call, Mapping) and call.get("name")
            ),
            finish=payload.get("finish"),
        )


@dataclass(frozen=True)
class NormalizedSession:
    """One row of ``session_v2`` reduced to analytics-relevant metadata."""

    id: str
    project_id: Optional[str] = None
    parent_id: Optional[str] = None
    workspace_id: Optional[str] = None
    title: Optional[str] = None
    directory: Optional[str] = None
    agent: Optional[str] = None
    model: ModelKey = field(default_factory=ModelKey)
    time_created: Optional[int] = None
    time_updated: Optional[int] = None
    time_archived: Optional[int] = None
    recorded_cost: Optional[float] = None
    recorded_tokens: TokenUsage = field(default_factory=TokenUsage)
    summary_files: Optional[int] = None
    summary_additions: Optional[int] = None
    summary_deletions: Optional[int] = None

    @property
    def is_child(self) -> bool:
        """True when a parent session is recorded (subagent evidence)."""
        return bool(self.parent_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "parent_id": self.parent_id,
            "workspace_id": self.workspace_id,
            "title": self.title,
            "directory": self.directory,
            "agent": self.agent,
            "model": self.model.to_dict(),
            "time_created": self.time_created,
            "time_updated": self.time_updated,
            "time_archived": self.time_archived,
            "recorded_cost": self.recorded_cost,
            "recorded_tokens": self.recorded_tokens.to_dict(),
            "is_child": self.is_child,
        }


@dataclass(frozen=True)
class NormalizedProject:
    id: str
    name: Optional[str] = None
    worktree: Optional[str] = None
    vcs: Optional[str] = None
    time_created: Optional[int] = None
    time_updated: Optional[int] = None

    @property
    def display_name(self) -> str:
        if self.name and self.name.strip():
            return self.name
        if self.worktree:
            return self.worktree.rstrip("/").split("/")[-1] or self.worktree
        return self.id

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "display_name": self.display_name,
            "worktree": self.worktree,
            "vcs": self.vcs,
            "time_created": self.time_created,
            "time_updated": self.time_updated,
        }


@dataclass
class NormalizedDatabase:
    """A fully normalized snapshot of the OpenCode source database."""

    schema_version: str = "unknown"
    source_path: Optional[str] = None
    projects: Tuple[NormalizedProject, ...] = ()
    sessions: Tuple[NormalizedSession, ...] = ()
    messages: Tuple[NormalizedMessage, ...] = ()
    warnings: Tuple[str, ...] = ()
    stats: Dict[str, Any] = field(default_factory=dict)

    @property
    def message_count(self) -> int:
        return len(self.messages)

    def tool_call_count(self) -> int:
        return sum(len(message.tool_calls) for message in self.messages)

    def tokens(self) -> TokenUsage:
        return sum_usage([message.tokens for message in self.messages])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_path": self.source_path,
            "stats": dict(self.stats),
            "warnings": list(self.warnings),
            "projects": [project.to_dict() for project in self.projects],
            "sessions": [session.to_dict() for session in self.sessions],
            "messages": [message.to_dict() for message in self.messages],
        }


def parse_json_object(text: Any) -> Optional[Mapping[str, Any]]:
    """Parse a JSON object from text, returning ``None`` on any failure."""
    if isinstance(text, Mapping):
        return text
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, Mapping) else None
