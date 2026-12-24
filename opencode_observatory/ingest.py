"""Ingest: source adapter -> Observatory index store.

Ingest is idempotent.  A fingerprint of the source database (file stat + row
counts + newest update timestamps) is stored in the index; an unchanged source
is skipped unless ``force=True``.

The store is always rebuilt transactionally from a complete snapshot, so a
partially-written index is never observed by readers.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

from .adapters.sqlite_storage import SourceDatabaseError, SqliteStorage
from .model import NormalizedDatabase, TokenUsage
from .store import Store, StoreError, assert_safe_destination, resolve_store_path
from .timeutil import now_ms

__all__ = ["IngestResult", "ingest", "refresh_if_stale"]


class IngestResult(dict):
    """Dictionary result with attribute access for convenience."""

    @property
    def status(self) -> str:
        return str(self.get("status"))


def _tokens_of(database: NormalizedDatabase) -> TokenUsage:
    return database.tokens()


def ingest(
    source_path: Optional[os.PathLike] = None,
    store_path: Optional[os.PathLike] = None,
    force: bool = False,
    store_titles: bool = False,
) -> IngestResult:
    """Read the source database and rebuild the Observatory index.

    Args:
        source_path: OpenCode SQLite path (defaults to the standard location).
        store_path: Observatory index path (defaults to the standard location).
        force: rebuild even when the source fingerprint is unchanged.
        store_titles: opt-in; when true, persist ``session_v2.title``.  Titles
            are free text and may contain prompt-derived content, so they are
            not stored by default.

    Returns:
        A result dict with ``status`` (``ok`` or ``skipped``), record counts,
        timing and the fingerprint digest.
    """
    started = now_ms()
    storage = SqliteStorage(source_path, read_titles=store_titles)
    store_location = resolve_store_path(store_path)

    if not storage.exists():
        raise SourceDatabaseError(
            "source database not found: %s (pass --db or set OPENCODE_DB)" % (storage.path,)
        )

    # Never allow the writable index to alias the read-only source.  This runs
    # before any writable open (and before Store creates parent directories).
    assert_safe_destination(store_location, (storage.path,), purpose="--store")

    fingerprint = storage.fingerprint()
    info = storage.inspect()
    digest = str(fingerprint.get("digest") or "")

    store = Store(store_location, create=True, protect_paths=(storage.path,))
    try:
        previous = store.source_fingerprint_digest
        titles_mode = "1" if store_titles else "0"
        if (
            not force
            and previous
            and previous == digest
            and not store.is_empty()
            and store.get_meta("store_titles") == titles_mode
        ):
            finished = now_ms()
            counts = store.counts()
            status_detail = "source fingerprint unchanged"
            store.set_ingest_timestamp(finished, status="skipped")
            store.record_run(
                started_at_ms=started,
                finished_at_ms=finished,
                source_path=str(storage.path),
                schema_version=info.schema_version,
                status="skipped",
                counts=counts,
                fingerprint_digest=digest,
                detail=status_detail,
            )
            result = IngestResult(
                status="skipped",
                detail=status_detail,
                source_path=str(storage.path),
                store_path=str(store_location),
                schema_version=info.schema_version,
                projects=counts.get("projects", 0),
                sessions=counts.get("sessions", 0),
                messages=counts.get("messages", 0),
                tool_calls=counts.get("tool_calls", 0),
                fingerprint_digest=digest,
                started_at_ms=started,
                finished_at_ms=finished,
                duration_ms=finished - started,
                warnings=list(info.warnings),
            )
            return result

        database = storage.load()
        database.stats["fingerprint"] = fingerprint
        written = store.replace_database(database, store_titles=store_titles)
        store.set_meta("store_titles", titles_mode)
        finished = now_ms()
        store.set_ingest_timestamp(finished, status="ok")
        store.record_run(
            started_at_ms=started,
            finished_at_ms=finished,
            source_path=str(storage.path),
            schema_version=database.schema_version,
            status="ok",
            counts=written,
            fingerprint_digest=digest,
            detail="full rebuild",
        )
        # Consolidate the WAL so a title-disabling rebuild cannot leave old
        # title bytes in a sidecar file.
        store.checkpoint()
        tokens = _tokens_of(database)
        return IngestResult(
            status="ok",
            detail="full rebuild",
            source_path=str(storage.path),
            store_path=str(store_location),
            schema_version=database.schema_version,
            projects=written["projects"],
            sessions=written["sessions"],
            messages=written["messages"],
            tool_calls=written["tool_calls"],
            tokens=tokens.to_dict(),
            fingerprint_digest=digest,
            started_at_ms=started,
            finished_at_ms=finished,
            duration_ms=finished - started,
            warnings=list(database.warnings) + list(info.warnings),
        )
    finally:
        store.close()


def refresh_if_stale(
    source_path: Optional[os.PathLike] = None,
    store_path: Optional[os.PathLike] = None,
    store_titles: bool = False,
) -> Optional[IngestResult]:
    """Ingest only when the index is missing or the source changed.

    Returns ``None`` when the source cannot be reached (e.g. OpenCode has never
    run on this machine) so callers can decide how to degrade.
    """
    try:
        return ingest(
            source_path=source_path,
            store_path=store_path,
            force=False,
            store_titles=store_titles,
        )
    except SourceDatabaseError:
        return None


def ingest_stats(store_path: Optional[os.PathLike] = None) -> Dict[str, Any]:
    """Read ingest metadata without modifying the store."""
    location = resolve_store_path(store_path)
    if not Path(location).is_file():
        return {"store_path": str(location), "exists": False}
    try:
        with Store.open_readonly(location) as store:
            meta = store.meta()
            counts = store.counts()
            runs = store.ingest_runs(limit=5)
    except StoreError as exc:
        return {"store_path": str(location), "exists": True, "error": str(exc)}
    return {
        "store_path": str(location),
        "exists": True,
        "meta": meta,
        "counts": counts,
        "runs": runs,
    }
