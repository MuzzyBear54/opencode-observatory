# OpenCode Observatory

Local, offline, **read-only** analytics for [OpenCode](https://opencode.ai) usage.

![Overview with invented data](docs/images/overview.png)

*The screenshot shows invented data from `examples/demo.py`.*

The Observatory reads your OpenCode SQLite database read-only, builds its own
normalized index, and serves a dark-mode dashboard plus a JSON API. It answers
questions like:

- How many sessions, model calls and tokens did I use this week?
- Which models and agents do I actually use, and how much do they cost?
- How much work is delegated to subagents, and which configured agents never run?
- Which projects and sessions are the heaviest?

Everything runs on your machine. There are no network calls, no CDN assets and
no third-party runtime dependencies.

---

## Requirements

- Python 3.10 or newer (standard library only for the application).
- `pytest` is needed **only** to run the test suite.
- An OpenCode installation with a V2 database at
  `~/.local/share/opencode/opencode.db`.

The code avoids 3.10-only syntax, and the test suite also passes on Python 3.9.

## Try it without OpenCode

```bash
python examples/demo.py      # invented data, http://127.0.0.1:8000
```

## Quick start

```bash
cd opencode-observatory

# 1. Build the local index (read-only on the OpenCode DB, writes only the index)
python -m opencode_observatory ingest

# 2. Serve the dashboard and JSON API
python -m opencode_observatory serve
#    → http://127.0.0.1:8000

# 3. Or print a terminal summary
python -m opencode_observatory summary --range 7d

# 4. Validate data-source reachability and index health
python -m opencode_observatory doctor
```

`serve` does not build the index automatically. Run `ingest` first, or pass
`serve --refresh` to ingest before serving.

## Commands

```
python -m opencode_observatory ingest  [--db PATH] [--store PATH] [--force] [--store-titles]
python -m opencode_observatory serve   [--host 127.0.0.1] [--port 8000]
                                       [--store PATH] [--pricing PATH] [--refresh] [--verbose]
python -m opencode_observatory summary [--range today|7d|30d|all|YYYY-MM-DD..YYYY-MM-DD]
                                       [--format table|json] [--store PATH] [--pricing PATH]
python -m opencode_observatory export  --out PATH.json [--range ...]
python -m opencode_observatory doctor  [--db PATH] [--store PATH] [--pricing PATH]
```

| Command | Purpose |
| --- | --- |
| `ingest` | Read the source DB and atomically rebuild the index. Idempotent: an unchanged source is skipped unless `--force`. |
| `serve` | Serve `web/` and the JSON API. Binds to localhost by default. |
| `summary` | Human-readable or JSON summary for a range. |
| `export` | Write a full analytics bundle (all endpoints) to one JSON file. |
| `doctor` | Check source reachability, schema, read-only access, index freshness, pricing config and web assets. Exit code 1 if the source fails. |

## Default paths

| What | Default | Override |
| --- | --- | --- |
| OpenCode source DB | `~/.local/share/opencode/opencode.db` | `--db`, `$OPENCODE_DB` |
| Observatory index | `~/.local/share/opencode-observatory/observatory.db` | `--store`, `$OPENCODE_OBSERVATORY_STORE` |
| Pricing config (optional) | `~/.config/opencode-observatory/pricing.json` | `--pricing`, `$OPENCODE_OBSERVATORY_PRICING` |
| Web assets | `<repo>/web` | `--web-dir`, `$OPENCODE_OBSERVATORY_WEB_DIR` |
| Expected agent inventory (optional) | empty | `$OPENCODE_OBSERVATORY_KNOWN_AGENTS=build,plan,...` |
| Session titles | **not stored** (opt-in) | `--store-titles` on `ingest`, or `$OPENCODE_OBSERVATORY_STORE_TITLES=1` |

Optional: `$OPENCODE_OBSERVATORY_HOST`, `$OPENCODE_OBSERVATORY_PORT`,
`$OPENCODE_OBSERVATORY_CURRENCY`, `$OPENCODE_OBSERVATORY_STORE_TITLES=1` (opt-in titles),
and `$OPENCODE_OBSERVATORY_GOOGLE_ALLOWANCE_USD` (default `10`).

## Dashboard

Views: **Overview**, **Models**, **Agents**, **Sessions** (explorer + detail),
**Projects**, **Usage & Costs**, **Settings & Data**.

- Dark mode by default (light mode toggle, remembered locally).
- Date-range selector: today / 7 days / 30 days / all / custom.
- Inline SVG charts, tables, filters, pagination and session drill-down.
- Empty or incomplete data is shown honestly: unknown costs display as
  `unknown`, unpriced models are labelled, and missing data shows an empty state
  instead of a fabricated zero.
- Static assets only: no CDN, no external fonts, no telemetry.

### JSON API

`GET /api` lists endpoints. All data endpoints accept `?range=...`:

| Endpoint | Description |
| --- | --- |
| `/api/meta` | Source path, schema version, ingest statistics, freshness. |
| `/api/overview` | Totals, top projects/models/agents, daily series, cross-check. |
| `/api/models` | Per provider/model/variant calls, tokens, costs, share, series. |
| `/api/agents` | Per agent sessions, child-session invocations, subagent tool calls (separate, overlapping channels), models, tools, trends. |
| `/api/sessions` | Filterable, paginated session list. Filters: `project`, `agent`, `model`, `q`, `sort`, `limit`, `offset`. |
| `/api/sessions/<id>` | Session detail, hierarchy, timeline, tool and model history. |
| `/api/projects` | Per-project statistics. |
| `/api/usage` | Distributions, tokens/session, in/out ratio, cache hit rate, model switching, heavy sessions. |
| `/api/google` | Google-provider spend from message rows, allowance/remaining, quality label, per-agent/model/variant split, session median/p90, projection. Ledger events are not ingested yet. |
| `/api/routing` | Read-only view of the premium-gate routing ledger: counts by agent/kind/reason, requested→selected transitions, degraded selections, day timeline. Returns `available:false` when the ledger/range has no routing events. |
| `/api/context` | Read-only view of the premium-gate context ledger: before/after token distributions (median/p90), action counts, compaction count/model list, estimated token savings (only when before/after are both known). Returns `available:false` when the ledger/range has no context/compaction events. |
| `/api/trends` | Daily or weekly series (`bucket=day|week`). |
| `/api/delegation` | Parent→child graph with agents, models and depth statistics. |
| `/api/pricing` | Pricing configuration and estimate coverage. |
| `/api/config` | Effective settings, privacy guarantees, accounting rules. |

Range values: `today`, `7d`, `30d`, `all`, `YYYY-MM-DD..YYYY-MM-DD` (inclusive)
or a single `YYYY-MM-DD`.

The `/api/routing` and `/api/context` endpoints read the premium-gate JSONL
ledger at `OPENCODE_OBSERVATORY_EVENTS` (default
`~/.local/share/opencode/premium-gate/events.jsonl`). This is a **read-only,
ledger-only view**: only routing/context/budget/compaction fields are surfaced
(never prompts, message text, tool output, or provider error bodies), and the
Observatory store/ingest schema is unchanged. The view starts at the first
ledger record — there is no historical backfill for events that occurred before
the premium-gate plugin was installed.

## Pricing (optional)

The app ships with **no invented prices**. Without a pricing file every
API-equivalent estimate is `unknown` (never zero). To enable estimates, create a
JSON file:

```json
{
  "unit": "per_million_tokens",
  "currency": "USD",
  "models": {
    "anthropic/claude-sonnet-4-5": {
      "input": 3.0,
      "output": 15.0,
      "cache_read": 0.3,
      "cache_write": 3.75
    },
    "deepseek/deepseek-chat": {"input": 0.27, "output": 1.1}
  }
}
```

When a model has no reasoning price, reasoning tokens use its output price.

See [docs/COSTS.md](docs/COSTS.md) for lookup precedence, fallbacks and
coverage reporting.

## Google expenditure

The Usage & Costs view includes a Google expenditure card and `GET /api/google`
returns the same data. Spend is derived from Google message rows only: a
message's provider-recorded cost is used when present, otherwise the configured
price estimate, otherwise the message is **unknown** (never zero). The session
median/p90 exclude unknown spend but still count the session; `session_v2`
aggregates are never added. The allowance is a local configured ceiling
(default `$10`), not a billing guarantee. The premium-gate ledger is not ingested
yet, so `budget_events` is empty and `ledger_available` is false.

## Privacy and safety

- The source database is opened with `sqlite3.connect("file:...?mode=ro", uri=True)`
  and `PRAGMA query_only=1`. Nothing is ever written to it.
- Only structural metadata is read: ids, project/agent/model identifiers, token
  counters, costs, timestamps and tool **names**/statuses.
- Session titles are **not stored, returned or searchable by default**. They are
  free text and may contain prompt-derived content, so title storage is opt-in
  (`OPENCODE_OBSERVATORY_STORE_TITLES=1`); when disabled, all title fields are
  `null` in the API and export.
- Prompts, assistant text, reasoning text, tool inputs/outputs, `metadata`,
  `share_url`, `permission`, `revert` and `summary_diffs` are never selected,
  stored or served.
- The Observatory's index is a separate SQLite file. It can be deleted and
  rebuilt at any time.
- `ingest`/`export` refuse writable destinations that resolve to (or hard-link
  to) the source database or the index, so a mistyped `--store`/`--out` cannot
  overwrite either database.
- No network access, no telemetry, no remote assets.
- The server answers only requests that name this machine (an IP address, `localhost` or
  the configured host), so a website cannot read the API by pointing its domain here.

## Tests

```bash
python -m pytest
```

The suite builds synthetic V2 (and V1) OpenCode databases in temporary
directories and checks adapters, accounting invariants, ingest idempotency,
analytics, pricing, HTTP endpoints and the CLI. It never touches real user data.

## Project layout

```
opencode_observatory/
  adapters/sqlite_storage.py   read-only OpenCode DB adapter (V2 + V1 fallback)
  model.py                     normalized dataclasses
  store.py                     Observatory index (separate SQLite DB)
  ingest.py                    adapter → store, fingerprints, idempotency
  analytics.py                 aggregations and JSON views
  costs.py                     API-equivalent pricing engine
  server.py                    stdlib HTTP server (API + static web)
  cli.py / __main__.py         command line interface
web/                           dependency-free static dashboard
examples/demo.py               the dashboard on invented data
tests/                         pytest suite + synthetic DB fixtures
docs/                          architecture, data sources, accounting, costs
```

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — layers, data flow, index schema, API design.
- [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md) — observed vs derived vs estimated vs unsupported data.
- [docs/ACCOUNTING.md](docs/ACCOUNTING.md) — token/cost accounting rules and invariants.
- [docs/COSTS.md](docs/COSTS.md) — pricing configuration and estimation semantics.

## How it was built

With AI coding agents, to measure how I use them.

## License

MIT, see [LICENSE](LICENSE).
