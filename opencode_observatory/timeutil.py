"""Time helpers used across the Observatory.

OpenCode stores timestamps as integer milliseconds since the Unix epoch.  This
module centralises conversion, display and date-range handling so every layer
uses the same conventions.

Conventions
-----------
* Timestamps are stored internally as integer **milliseconds** since epoch.
* Display strings are ISO-8601 in **UTC** (``...Z``).
* Date range boundaries and day/week buckets are computed in the **local**
  timezone, because "today" for the operator means the local calendar day.
* A :class:`TimeRange` is a half-open interval ``[start_ms, end_ms)``.

The module deliberately avoids Python 3.10-only syntax at runtime so that the
package can be executed on older interpreters for local testing; the supported
target remains Python 3.10+.
"""

from __future__ import annotations

import datetime as _dt
import re
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Union

Number = Union[int, float]

#: Values smaller than this are assumed to be seconds, not milliseconds.
#: 1e11 ms ~= 1973, so no plausible millisecond timestamp is below it.
MS_THRESHOLD = 100_000_000_000

_DAY_MS = 86_400_000


def now_ms() -> int:
    """Current wall-clock time in epoch milliseconds."""
    return int(time.time() * 1000)


def to_ms(value: object) -> Optional[int]:
    """Convert assorted timestamp representations to epoch milliseconds.

    Accepts epoch seconds, epoch milliseconds, numeric strings and ISO-8601
    strings.  Returns ``None`` for empty/unparseable values.  Values are only
    rescaled when they are plausible seconds; negative or zero values are
    treated as missing.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        if number <= 0:
            return None
        return number if number >= MS_THRESHOLD else number * 1000
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return to_ms(float(text))
        except ValueError:
            pass
        try:
            parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return int(parsed.timestamp() * 1000)
    return None


def iso(ms: Optional[int]) -> Optional[str]:
    """Render epoch milliseconds as an ISO-8601 UTC string."""
    if ms is None:
        return None
    try:
        stamp = _dt.datetime.fromtimestamp(ms / 1000, tz=_dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def local_date(ms: int) -> _dt.date:
    """Local calendar date for an epoch-millisecond timestamp."""
    return _dt.datetime.fromtimestamp(ms / 1000).date()


def midnight_ms(day: _dt.date) -> int:
    """Epoch milliseconds of local midnight at the start of ``day``."""
    naive = _dt.datetime.combine(day, _dt.time.min)
    return int(naive.astimezone().timestamp() * 1000)


def day_key(ms: int) -> str:
    """Local ``YYYY-MM-DD`` bucket key."""
    return local_date(ms).isoformat()


def week_start_date(day: _dt.date) -> _dt.date:
    """Monday of the ISO week containing ``day``."""
    return day - _dt.timedelta(days=day.weekday())


def week_key(ms: int) -> str:
    """Bucket key for the ISO week: the Monday's ``YYYY-MM-DD``."""
    return week_start_date(local_date(ms)).isoformat()


def bucket_key(ms: Optional[int], bucket: str = "day") -> Optional[str]:
    """Bucket key for ``ms`` using ``day`` or ``week`` buckets."""
    if ms is None:
        return None
    if bucket == "day":
        return day_key(ms)
    if bucket == "week":
        return week_key(ms)
    raise ValueError("unsupported bucket %r (expected 'day' or 'week')" % (bucket,))


def bucket_start_ms(key: str) -> int:
    """Epoch milliseconds for the local midnight of a bucket key date."""
    return midnight_ms(_dt.date.fromisoformat(key))


def iter_bucket_keys(start_ms: int, end_ms: int, bucket: str = "day") -> List[str]:
    """All bucket keys covering ``[start_ms, end_ms)``, in order."""
    if end_ms <= start_ms:
        return []
    if bucket == "day":
        cursor = local_date(start_ms)
        stop = local_date(end_ms - 1)
        keys: List[str] = []
        while cursor <= stop:
            keys.append(cursor.isoformat())
            cursor += _dt.timedelta(days=1)
        return keys
    if bucket == "week":
        cursor = week_start_date(local_date(start_ms))
        stop = week_start_date(local_date(end_ms - 1))
        keys = []
        while cursor <= stop:
            keys.append(cursor.isoformat())
            cursor += _dt.timedelta(days=7)
        return keys
    raise ValueError("unsupported bucket %r (expected 'day' or 'week')" % (bucket,))


@dataclass(frozen=True)
class TimeRange:
    """A half-open time interval used to scope analytics queries."""

    spec: str
    start_ms: Optional[int]
    end_ms: Optional[int]
    label: str

    @property
    def bounded(self) -> bool:
        return self.start_ms is not None and self.end_ms is not None

    def contains(self, ms: Optional[int]) -> bool:
        """Whether a timestamp falls inside the range.

        Records without a timestamp are only included in an unbounded range;
        this is reported separately as "untimed" data by the analytics layer.
        """
        if ms is None:
            return not self.bounded
        if self.start_ms is not None and ms < self.start_ms:
            return False
        if self.end_ms is not None and ms >= self.end_ms:
            return False
        return True

    def to_dict(self) -> Dict[str, object]:
        return {
            "spec": self.spec,
            "label": self.label,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start": iso(self.start_ms),
            "end": iso(self.end_ms),
            "bounded": self.bounded,
        }


_DAYS_SPEC = re.compile(r"^(\d+)d$")
_EXPLICIT_SPEC = re.compile(r"^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$")
_SINGLE_DAY_SPEC = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SUPPORTED_RANGES = ("today", "7d", "30d", "all", "YYYY-MM-DD..YYYY-MM-DD")


def parse_range(spec: Optional[str], now: Optional[int] = None) -> TimeRange:
    """Parse a range selector into a :class:`TimeRange`.

    Supported selectors: ``today``, ``7d``, ``30d``, ``all``, any ``<N>d``
    (last N local days including today), ``YYYY-MM-DD..YYYY-MM-DD`` (inclusive
    of both end dates) and a single ``YYYY-MM-DD`` day.

    Raises:
        ValueError: if the selector is not understood.
    """
    raw = (spec or "all").strip()
    if not raw:
        raw = "all"
    lowered = raw.lower()
    current = now_ms() if now is None else now
    today = local_date(current)

    if lowered in ("all", "any", "*", "everything"):
        return TimeRange("all", None, None, "All time")
    if lowered == "today":
        start = midnight_ms(today)
        end = midnight_ms(today + _dt.timedelta(days=1))
        return TimeRange("today", start, end, "Today")

    match = _DAYS_SPEC.match(lowered)
    if match:
        days = int(match.group(1))
        if days < 1:
            raise ValueError("range must cover at least one day: %r" % (raw,))
        start = midnight_ms(today - _dt.timedelta(days=days - 1))
        end = midnight_ms(today + _dt.timedelta(days=1))
        label = "Today" if days == 1 else "Last %d days" % (days,)
        return TimeRange("%dd" % days, start, end, label)

    match = _EXPLICIT_SPEC.match(lowered)
    if match:
        try:
            first = _dt.date.fromisoformat(match.group(1))
            last = _dt.date.fromisoformat(match.group(2))
        except ValueError as exc:
            raise ValueError("invalid date in range %r: %s" % (raw, exc)) from exc
        if last < first:
            raise ValueError("range end precedes start: %r" % (raw,))
        start = midnight_ms(first)
        end = midnight_ms(last + _dt.timedelta(days=1))
        label = "%s to %s" % (first.isoformat(), last.isoformat())
        return TimeRange(lowered, start, end, label)

    if _SINGLE_DAY_SPEC.match(lowered):
        try:
            day = _dt.date.fromisoformat(lowered)
        except ValueError as exc:
            raise ValueError("invalid date in range %r: %s" % (raw, exc)) from exc
        start = midnight_ms(day)
        end = midnight_ms(day + _dt.timedelta(days=1))
        return TimeRange(lowered, start, end, day.isoformat())

    raise ValueError(
        "unsupported range %r (expected one of %s)"
        % (raw, ", ".join(SUPPORTED_RANGES))
    )


def duration_ms(first: Optional[int], last: Optional[int]) -> Optional[int]:
    """Non-negative duration between two timestamps."""
    if first is None or last is None:
        return None
    return max(0, int(last - first))


def as_date_key_bounds(keys: Iterable[str]) -> tuple:
    """(min, max) of bucket keys, ignoring empties; ``(None, None)`` if none."""
    ordered = sorted(key for key in keys if key)
    if not ordered:
        return (None, None)
    return (ordered[0], ordered[-1])
