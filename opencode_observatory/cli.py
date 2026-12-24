"""Command line interface for the OpenCode Observatory.

Subcommands: ``ingest``, ``serve``, ``summary``, ``export``, ``doctor``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from . import __version__
from .adapters.sqlite_storage import SourceDatabaseError, SqliteStorage
from .analytics import Analytics, AnalyticsError
from .config import Settings
from .costs import load_pricing, load_pricing_lenient
from .ingest import ingest
from .store import (
    PathCollisionError,
    Store,
    StoreError,
    StoreNotFound,
    assert_safe_destination,
    ensure_store,
)
from .timeutil import iso

__all__ = ["main", "build_parser"]


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #


def _fmt_int(value: Optional[int]) -> str:
    if value is None:
        return "unknown"
    return "{:,}".format(int(value))


def _fmt_money(value: Optional[float]) -> str:
    if value is None:
        return "unknown"
    return "$%.4f" % (value,)


def _fmt_ratio(value: Optional[float]) -> str:
    if value is None:
        return "unknown"
    return "%.2f" % (value,)


def _fmt_duration(ms: Optional[int]) -> str:
    if ms is None:
        return "unknown"
    seconds = ms / 1000.0
    if seconds < 60:
        return "%.1fs" % (seconds,)
    minutes = seconds / 60.0
    if minutes < 60:
        return "%.1fm" % (minutes,)
    hours = minutes / 60.0
    if hours < 24:
        return "%.1fh" % (hours,)
    return "%.1fd" % (hours / 24.0,)


def _print_rule(title: str) -> None:
    print("")
    print(title)
    print("-" * len(title))


# --------------------------------------------------------------------------- #
# Shared setup
# --------------------------------------------------------------------------- #


def _settings_from_args(args: argparse.Namespace) -> Settings:
    return Settings.from_env(
        source_db=getattr(args, "db", None),
        store_path=getattr(args, "store", None),
        pricing_path=getattr(args, "pricing", None),
        web_dir=getattr(args, "web_dir", None),
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
    )


def _open_analytics(settings: Settings) -> Analytics:
    ensure_store(settings.store_path)
    store = Store.open_readonly(settings.store_path)
    try:
        pricing = load_pricing_lenient(settings.pricing_path)
        return Analytics(store, pricing=pricing, settings=settings)
    except Exception:
        store.close()
        raise


# --------------------------------------------------------------------------- #
# ingest
# --------------------------------------------------------------------------- #


def cmd_ingest(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    # Guard the writable destination at the CLI boundary as well as in ingest.
    assert_safe_destination(settings.store_path, (settings.source_db,), purpose="--store")
    store_titles = bool(getattr(args, "store_titles", False)) or settings.store_titles
    result = ingest(
        source_path=settings.source_db,
        store_path=settings.store_path,
        force=bool(args.force),
        store_titles=store_titles,
    )
    print("OpenCode Observatory ingest")
    print("  status         : %s" % (result.get("status"),))
    print("  detail         : %s" % (result.get("detail"),))
    print("  source         : %s" % (result.get("source_path"),))
    print("  store          : %s" % (result.get("store_path"),))
    print("  schema         : %s" % (result.get("schema_version"),))
    print("  projects       : %s" % (_fmt_int(result.get("projects")),))
    print("  sessions       : %s" % (_fmt_int(result.get("sessions")),))
    print("  messages       : %s" % (_fmt_int(result.get("messages")),))
    print("  tool calls     : %s" % (_fmt_int(result.get("tool_calls")),))
    print("  duration       : %s" % (_fmt_duration(result.get("duration_ms")),))
    print("  fingerprint    : %s" % (str(result.get("fingerprint_digest") or "")[:16],))
    warnings = result.get("warnings") or []
    for warning in warnings:
        print("  warning        : %s" % (warning,))
    return 0


# --------------------------------------------------------------------------- #
# serve
# --------------------------------------------------------------------------- #


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import make_server, run_server

    settings = _settings_from_args(args)
    if args.refresh:
        result = ingest(
            source_path=settings.source_db,
            store_path=settings.store_path,
            force=False,
            store_titles=settings.store_titles,
        )
        print("Ingest: %s (%s)" % (result.get("status"), result.get("detail")))
    if not Path(settings.store_path).is_file():
        raise StoreNotFound(
            "observatory index not found: %s\nRun: python -m opencode_observatory ingest"
            % (settings.store_path,)
        )
    server = make_server(
        host=settings.host,
        port=settings.port,
        settings=settings,
        pricing_path=settings.pricing_path,
        web_dir=settings.web_dir,
        verbose=bool(args.verbose),
    )
    run_server(server)
    return 0


# --------------------------------------------------------------------------- #
# summary
# --------------------------------------------------------------------------- #


def _summary_payload(analytics: Analytics, range_spec: str) -> Dict[str, Any]:
    return {
        "meta": analytics.meta(),
        "overview": analytics.overview(range_spec),
        "delegation": {
            "stats": analytics.delegation(range_spec)["stats"],
        },
        "pricing": {
            "configured_models": len(analytics.pricing.models),
            "source": analytics.pricing.source,
            "error": analytics.pricing.error,
            "coverage": analytics.pricing_report(range_spec)["coverage"],
        },
    }


def cmd_summary(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    analytics = _open_analytics(settings)
    try:
        payload = _summary_payload(analytics, args.range)
    finally:
        analytics.close()

    if args.format == "json":
        print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
        return 0

    overview = payload["overview"]
    meta = payload["meta"]
    totals = overview["totals"]
    tokens = totals["tokens"]
    pricing = payload["pricing"]

    print("OpenCode Observatory — summary")
    print("Range: %s (%s)" % (overview["range"]["label"], overview["range"]["spec"]))
    print("Index: %s" % (meta["store_path"],))
    print("Source: %s (schema %s)" % (meta["source_path"], meta["schema_version"]))
    freshness = meta["freshness"]
    print(
        "Last ingest: %s (%s)"
        % (freshness.get("last_ingest_at") or "never", freshness.get("last_ingest_status") or "n/a")
    )

    _print_rule("Activity")
    print("  sessions          : %s (roots %s, subagents %s)" % (
        _fmt_int(totals["sessions"]),
        _fmt_int(totals["root_sessions"]),
        _fmt_int(totals["child_sessions"]),
    ))
    print("  messages          : %s (assistant/model calls %s)" % (
        _fmt_int(totals["messages"]),
        _fmt_int(totals["model_calls"]),
    ))
    print("  projects          : %s" % (_fmt_int(totals["projects"]),))
    print("  agents            : %s" % (_fmt_int(totals["agents"]),))
    print("  tool calls        : %s" % (_fmt_int(totals["tool_calls"]),))
    print("  completion span   : %s" % (_fmt_duration(totals["duration_ms"]),))

    _print_rule("Tokens (categories kept separate)")
    print("  input             : %s" % (_fmt_int(tokens["input"]),))
    print("  output            : %s" % (_fmt_int(tokens["output"]),))
    print("  reasoning         : %s" % (_fmt_int(tokens["reasoning"]),))
    print("  total             : %s  (input + output + reasoning)" % (_fmt_int(tokens["total"]),))
    print("  cache read        : %s" % (_fmt_int(tokens["cache_read"]),))
    print("  cache write       : %s" % (_fmt_int(tokens["cache_write"]),))

    _print_rule("Cost")
    print(
        "  recorded          : %s over %s messages (%s without cost)"
        % (
            _fmt_money(totals["recorded_cost"]),
            _fmt_int(totals["recorded_cost_messages"]),
            _fmt_int(totals["recorded_cost_unknown_messages"]),
        )
    )
    print("  estimated (API)   : %s" % (_fmt_money(totals["estimated_cost"]),))
    print(
        "  pricing coverage  : %s priced / %s unpriced messages (%s configured model prices)"
        % (
            _fmt_int(pricing["coverage"]["priced_messages"]),
            _fmt_int(pricing["coverage"]["unpriced_messages"]),
            _fmt_int(pricing["configured_models"]),
        )
    )

    _print_rule("Delegation evidence (two independent channels)")
    print("  child sessions    : %s" % (_fmt_int(totals["child_session_invocations"]),))
    print("  subagent calls    : %s" % (_fmt_int(totals["subagent_tool_calls"]),))
    print("  note              : channels overlap; reported separately, never summed")

    if overview["top_models"]:
        _print_rule("Top models")
        for item in overview["top_models"]:
            print(
                "  %-44s %6s calls  %12s tokens  est %s"
                % (
                    item["slug"][:44],
                    _fmt_int(item["calls"]),
                    _fmt_int(item["tokens"]["total"]),
                    _fmt_money(item["estimated_cost"]),
                )
            )

    if overview["top_agents"]:
        _print_rule("Top agents")
        for item in overview["top_agents"]:
            print(
                "  %-24s %6s calls  %6s sessions (%s child)  %12s tokens"
                % (
                    item["agent"][:24],
                    _fmt_int(item["model_calls"]),
                    _fmt_int(item["sessions"]),
                    _fmt_int(item["child_session_invocations"]),
                    _fmt_int(item["tokens"]["total"]),
                )
            )

    if overview["top_projects"]:
        _print_rule("Top projects")
        for item in overview["top_projects"]:
            print(
                "  %-32s %6s sessions  %12s tokens  est %s"
                % (
                    item["name"][:32],
                    _fmt_int(item["sessions"]),
                    _fmt_int(item["tokens"]["total"]),
                    _fmt_money(item["estimated_cost"]),
                )
            )

    if pricing.get("error"):
        print("")
        print("warning: pricing config could not be loaded; estimates are unknown")
        print("         %s" % (pricing["error"],))
    print("")
    print("Recorded cost is provider-reported; estimated cost is API-equivalent, not money paid.")
    print("Child-session tokens stay in their own session and are never added to the parent.")
    return 0


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #


def cmd_export(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    destination = Path(args.out).expanduser()
    # A store that aliases the source is a misconfiguration; reject it even
    # though export itself only reads the index.
    assert_safe_destination(settings.store_path, (settings.source_db,), purpose="--store")
    # Never let export overwrite the source database or the index.
    protected = [settings.source_db, settings.store_path]
    try:
        with Store.open_readonly(settings.store_path) as readable:
            recorded_source = readable.get_meta("source_path")
            if recorded_source:
                protected.append(Path(recorded_source))
    except StoreError:
        pass  # _open_analytics reports a missing/invalid index with proper guidance
    assert_safe_destination(destination, tuple(protected), purpose="--out")
    analytics = _open_analytics(settings)
    try:
        bundle = analytics.bundle(args.range)
    finally:
        analytics.close()
    if destination.parent and not destination.parent.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(bundle, indent=2, allow_nan=False)
    destination.write_text(text, encoding="utf-8")
    print("Wrote %s" % (destination,))
    print("  range    : %s" % (bundle["overview"]["range"]["label"],))
    print("  sessions : %s" % (_fmt_int(bundle["overview"]["totals"]["sessions"]),))
    print("  messages : %s" % (_fmt_int(bundle["overview"]["totals"]["messages"]),))
    print("  bytes    : %s" % (_fmt_int(len(text.encode("utf-8"))),))
    return 0


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #


def cmd_doctor(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    failures = 0
    warnings = 0

    def check(label: str, ok: bool, detail: str = "", hard: bool = True) -> None:
        nonlocal failures, warnings
        if ok:
            status = "OK  "
        elif hard:
            status = "FAIL"
            failures += 1
        else:
            status = "WARN"
            warnings += 1
        print("  [%s] %-26s %s" % (status, label, detail))

    print("OpenCode Observatory doctor")
    print("  version: %s" % (__version__,))
    print("  python : %s" % (sys.version.split()[0],))

    _print_rule("Source database (read-only)")
    source = Path(settings.source_db)
    print("  path: %s" % (source,))
    exists = source.is_file()
    check("exists", exists, "" if exists else "file not found")
    storage = SqliteStorage(source)
    info = None
    if exists:
        readable = os.access(str(source), os.R_OK)
        check("readable", readable, "" if readable else "permission denied")
        if readable:
            try:
                connection = storage.connect()
                try:
                    connection.execute("SELECT 1").fetchone()
                finally:
                    connection.close()
                check("read-only open", True, "mode=ro accepted")
            except Exception as exc:  # noqa: BLE001
                check("read-only open", False, str(exc))
            try:
                info = storage.inspect()
            except SourceDatabaseError as exc:
                check("schema inspection", False, str(exc))
            else:
                check(
                    "schema detected",
                    info.is_supported,
                    info.schema_version,
                )
                check(
                    "row counts",
                    True,
                    "sessions=%d messages=%d projects=%d"
                    % (
                        info.counts.get("sessions", 0),
                        info.counts.get("messages", 0),
                        info.counts.get("projects", 0),
                    ),
                )
                for warning in info.warnings:
                    print("         warning: %s" % (warning,))
            try:
                fingerprint = storage.fingerprint()
            except SourceDatabaseError as exc:
                check("fingerprint", False, str(exc))
            else:
                check(
                    "fingerprint",
                    True,
                    "digest=%s size=%s"
                    % (str(fingerprint.get("digest"))[:16], _fmt_int(fingerprint.get("size"))),
                )
            if os.access(str(source), os.W_OK):
                print("         note: file is writable by this user; the Observatory never writes to it")
            wal = Path(str(source) + "-wal")
            if wal.exists():
                print("         note: WAL sidecar present (%s bytes); read-only opening is safe"
                      % (_fmt_int(wal.stat().st_size),))

    _print_rule("Observatory index")
    store_path = Path(settings.store_path)
    print("  path: %s" % (store_path,))
    store_ok = store_path.is_file()
    check("exists", store_ok, "" if store_ok else "run: python -m opencode_observatory ingest", hard=False)
    stored_digest = None
    if store_ok:
        try:
            with Store.open_readonly(store_path) as store:
                counts = store.counts()
                meta = store.meta()
                stored_digest = meta.get("source_fingerprint_digest")
                check(
                    "readable",
                    True,
                    "projects=%d sessions=%d messages=%d tool_calls=%d"
                    % (
                        counts.get("projects", 0),
                        counts.get("sessions", 0),
                        counts.get("messages", 0),
                        counts.get("tool_calls", 0),
                    ),
                )
                last = meta.get("last_ingest_at_ms")
                check(
                    "last ingest",
                    True,
                    "%s (%s)"
                    % (
                        iso(int(last)) if last and last.isdigit() else "never",
                        meta.get("last_ingest_status") or "n/a",
                    ),
                )
        except StoreError as exc:
            check("readable", False, str(exc))
    if store_ok and stored_digest and info is not None:
        try:
            current = storage.fingerprint().get("digest")
        except SourceDatabaseError:
            current = None
        if current and current != stored_digest:
            check(
                "freshness",
                False,
                "source changed since last ingest (OpenCode may be active; re-run ingest)",
                hard=False,
            )
        else:
            check("freshness", True, "index matches source fingerprint")

    _print_rule("Pricing (optional)")
    pricing_path = Path(settings.pricing_path) if settings.pricing_path else None
    if pricing_path is None:
        check("pricing config", True, "no path configured; estimates unavailable", hard=False)
    else:
        print("  path: %s" % (pricing_path,))
        try:
            table = load_pricing(pricing_path)
        except ValueError as exc:
            check("pricing config", False, str(exc), hard=False)
        else:
            if pricing_path.exists():
                check(
                    "pricing config",
                    bool(table.models or table.default),
                    "%d model prices" % (len(table.models),) if table.models else "no prices defined; estimates unknown",
                    hard=False,
                )
            else:
                check("pricing config", False, "file missing; estimates unknown", hard=False)

    _print_rule("Web assets")
    web_dir = Path(settings.web_dir)
    check("web dir", web_dir.is_dir(), str(web_dir), hard=False)
    for name in ("index.html", "app.js", "styles.css"):
        check("  " + name, (web_dir / name).is_file(), "", hard=False)

    print("")
    if failures:
        print("Result: %d failure(s), %d warning(s)" % (failures, warnings))
        return 1
    print("Result: OK (%d warning(s))" % (warnings,))
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #


def _add_common(parser: argparse.ArgumentParser, with_db: bool = True) -> None:
    parser.add_argument("--store", metavar="PATH", help="observatory index database path")
    parser.add_argument("--pricing", metavar="PATH", help="pricing JSON file")
    if with_db:
        parser.add_argument("--db", metavar="PATH", help="OpenCode source database path")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m opencode_observatory",
        description="Local, read-only analytics for OpenCode usage (sessions, models, subagents, tokens, costs).",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    subparsers = parser.add_subparsers(dest="command")

    ingest_parser = subparsers.add_parser(
        "ingest", help="read the OpenCode DB and rebuild the observatory index"
    )
    _add_common(ingest_parser)
    ingest_parser.add_argument("--force", action="store_true", help="rebuild even if the source is unchanged")
    ingest_parser.add_argument(
        "--store-titles",
        action="store_true",
        help="opt in to storing free-text session titles (off by default)",
    )
    ingest_parser.set_defaults(func=cmd_ingest)

    serve_parser = subparsers.add_parser("serve", help="serve the dashboard and JSON API")
    _add_common(serve_parser)
    serve_parser.add_argument("--host", default=None, help="bind host (default 127.0.0.1)")
    serve_parser.add_argument("--port", type=int, default=None, help="bind port (default 8000)")
    serve_parser.add_argument("--web-dir", default=None, help="static asset directory")
    serve_parser.add_argument("--refresh", action="store_true", help="ingest before serving")
    serve_parser.add_argument("--verbose", action="store_true", help="log HTTP requests to stderr")
    serve_parser.set_defaults(func=cmd_serve)

    summary_parser = subparsers.add_parser("summary", help="print a terminal summary")
    _add_common(summary_parser)
    summary_parser.add_argument("--range", default="all", help="today | 7d | 30d | all | YYYY-MM-DD..YYYY-MM-DD")
    summary_parser.add_argument("--format", choices=("table", "json"), default="table")
    summary_parser.set_defaults(func=cmd_summary)

    export_parser = subparsers.add_parser("export", help="export a full analytics bundle as JSON")
    _add_common(export_parser)
    export_parser.add_argument("--out", required=True, metavar="PATH.json", help="destination file")
    export_parser.add_argument("--range", default="all", help="range selector")
    export_parser.set_defaults(func=cmd_export)

    doctor_parser = subparsers.add_parser("doctor", help="validate read-only reachability and index health")
    _add_common(doctor_parser)
    doctor_parser.set_defaults(func=cmd_doctor)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except (SourceDatabaseError, StoreNotFound, PathCollisionError) as exc:
        print("error: %s" % (exc,), file=sys.stderr)
        return 2
    except (StoreError, AnalyticsError, ValueError) as exc:
        print("error: %s" % (exc,), file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
