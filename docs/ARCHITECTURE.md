# Architecture

## Goals and constraints

The Observatory is a **local, offline, read-only** analytics application for
OpenCode usage. The hard constraints shape most design decisions:

1. The OpenCode SQLite database is opened read-only and never modified.
2. No third-party runtime dependencies (Python standard library only).
3. No network access; the dashboard is static and same-origin.
4. Only structural metadata is extracted — never prompts, message text, tool
   payloads or credentials.
5. Accounting must be exact and explainable: message-based totals, no double
   counting, token categories kept separate.

## Layer diagram

```
┌──────────────────────────────┐
│ OpenCode source DB (read-only)│  ~/.local/share/opencode/opencode.db
│  session_v2, session_message, │
│  project                       │
└───────────────┬───────────────┘
                │  adapters/sqlite_storage.py   (SELECT only, mode=ro)
                ▼
┌──────────────────────────────┐
│ model.py                      │  NormalizedDatabase / Session / Message /
│ normalized dataclasses        │  ToolCall / Project / ModelKey / TokenUsage
└───────────────┬───────────────┘
                │  ingest.py (fingerprint → skip or full transactional rebuild)
                ▼
┌──────────────────────────────┐
│ store.py                      │  ~/.local/share/opencode-observatory/observatory.db
│ Observatory index (separate)  │  projects, sessions, messages, tool_calls,
└───────────────┬───────────────┘  ingest_runs, meta
                │  analytics.py (all aggregations; costs.py for estimates)
                ▼
┌──────────────────────────────┐        ┌──────────────────────┐
│ server.py  JSON API + static  │◀──────▶│ web/ vanilla JS SPA  │
│ cli.py     ingest/serve/...   │        │ inline SVG charts    │
└──────────────────────────────┘        └──────────────────────┘
```

The source database is **never** read at request time. `analytics.py` reads only
the Observatory index. This keeps serving fast and decouples the dashboard from
an actively-written OpenCode database.

## Module responsibilities

### `adapters/sqlite_storage.py`

- Opens the source with `sqlite3.connect("file:<path>?mode=ro", uri=True)` and
  sets `PRAGMA query_only = 1`.
- `inspect()` detects the schema by table presence (`session_v2` → V2,
  `session` → V1) and reports row counts.
- `load()` returns a `NormalizedDatabase`:
  - V2: reads `project`, `session_v2` and `session_message` with explicit column
    whitelists (sensitive columns are never selected).
  - V1: a tolerant legacy reader (`session`, `message`, optional `part`) that
    degrades to empty results with warnings. V1 tables are empty in current
    installs; this path exists for compatibility.
- `fingerprint()` returns a JSON-serialisable change detector: file stat (main
  DB plus `-wal`/`-shm` sizes and mtimes), schema, row counts, newest
  `time_updated` values, and a SHA-256 `digest` over the whole payload.
- `session_message.data` is parsed as JSON only to extract `agent`, `model`,
  `cost`, `time`, `tokens`, `finish` and content item `type`/tool `name`/`state.status`.
  Text, reasoning bodies and tool input payloads are discarded immediately.
- Timestamps are normalised to epoch **milliseconds** by `timeutil.to_ms`
  (values below 1e11 are treated as seconds, ISO strings are accepted).

### `model.py`

Frozen dataclasses with no storage knowledge:

| Type | Purpose |
| --- | --- |
| `ModelKey(provider, model, variant)` | Identity; `display` = `provider/model`, `slug` adds `#variant`. |
| `TokenUsage` | `input`, `output`, `reasoning`, `cache_read`, `cache_write`; `total = input+output+reasoning`; `prompt_total = input+cache_read+cache_write`. |
| `NormalizedToolCall` | Tool name and status only. |
| `NormalizedMessage` | One `session_message` row (one model call for `assistant`). |
| `NormalizedSession` | One `session_v2` row incl. recorded aggregate columns. |
| `NormalizedProject` | Project id/name/worktree/vcs. |
| `NormalizedDatabase` | Snapshot plus warnings and stats. |

`as_cost()` is intentionally strict: only finite, non-negative numbers are
"recorded"; everything else is `None` (unknown), never `0`.

### `store.py`

The Observatory index is a separate SQLite database created with WAL mode. It
is a **derived artifact**: safe to delete and rebuild.

Schema:

| Table | Contents |
| --- | --- |
| `meta` | source path, schema version, fingerprint JSON + digest, last ingest timestamp/status, store schema version. |
| `projects` | Project metadata. |
| `sessions` | Session metadata plus recorded aggregate columns (`recorded_cost`, `recorded_tokens_*`). |
| `messages` | One row per source message with token counters, optional `cost`, agent/model, timestamps and tool-call counts. |
| `tool_calls` | Tool name/status per message (for usage analytics). |
| `ingest_runs` | Recent ingest history (pruned to 50 rows). |

`messages.cost` is nullable: `NULL` means "the provider did not report a cost".
Session titles are opt-in: `store_titles` defaults to **false**, so the adapter
does not SELECT the `title` column, `sessions.title` is written as `NULL`, and
every API/export surface withholds titles. Set
`OPENCODE_OBSERVATORY_STORE_TITLES=1`, `--store-titles`, or `store_titles=True`
to persist and display them.

Writes happen only in `ingest`. Readers can open the store with
`Store.open_readonly(path)`, which uses `mode=ro`.

Two safety mechanisms matter here:

- **Path-collision guard:** `Store(create=True)` and `ingest` call
  `assert_safe_destination` before any mkdir/open. Resolved paths are compared
  with `realpath` plus device/inode (`os.path.stat`) so symlinks and hard links
  to the source database or the index are rejected. `export --out` applies the
  same guard against the source and index paths.
- **Read snapshots:** `Store.load_database()` runs all of its queries inside one
  `BEGIN`/`COMMIT` read transaction. A concurrent ingest commit therefore cannot
  yield a torn mix of projects/sessions/messages from different generations.

### `ingest.py`

`ingest(source, store, force=False)`:

1. Compute the source fingerprint.
2. If the stored digest matches and the index is non-empty and `force` is false,
   return `status="skipped"` (and record the run).
3. Otherwise load the full snapshot and replace all records inside one
   transaction. A partially written index is never visible.
4. Store the new fingerprint, ingest timestamp and an ingest-history row.

Full rebuild was chosen over incremental diffing: the dataset is small (typically
hundreds of sessions and thousands of messages), the source schema
is not ours to rely on for change tracking, and a rebuild guarantees that
deletions propagate. Ingest of a database of that size takes about one second.

### `analytics.py`

All aggregations are computed in Python over the index snapshot. Each request
opens the store read-only, loads normalized rows once, and builds views. On a
database of that size, endpoint latency is roughly 20–200 ms including the per-request
index load; most views are under 100 ms.

Key internal types:

- `Scope` — a time-filtered view containing sessions, messages, per-session
  message groups and a per-message pricing estimate cache.
- `Bucket` — a running aggregate over messages (counts, token categories,
  recorded/estimated cost, tool calls, first/last timestamps).

Range semantics:

- `today` / `7d` / `30d` / `<N>d` are local-calendar windows; explicit ranges
  `YYYY-MM-DD..YYYY-MM-DD` are inclusive of both dates.
- Internally a range is half-open `[start, end)` in epoch milliseconds.
- `day` buckets are local calendar days; `week` buckets are ISO weeks keyed by
  the Monday date. Timestamps are displayed as UTC ISO strings.
- Sessions are counted by `session.time_created`; message/token aggregates are
  filtered by `message.time_created`. The session list uses "active sessions"
  (created in range or with messages in range), which is explicitly reported.
- Untimed records are included only in the unbounded `all` range and are
  reported as `untimed.*_excluded` for bounded ranges.
- Duration is `max(completed) − min(created)` over scope messages. A completion
  timestamp is required; `null` when no message has one. `created` is used only
  for the start of the span.

### `costs.py`

A pricing table maps model keys to USD prices per million tokens. Estimates are
API-equivalent and always labelled as such. Unknown prices produce `None`.
See `docs/COSTS.md`.

### `server.py`

- `ThreadingHTTPServer` with one read-only store connection per request. SQLite
  connections are not shared between threads; opening per request is cheap at
  this scale and avoids locking/threading hazards.
- `/api/*` routes return JSON; unknown routes and unknown session ids return
  JSON 404. Invalid ranges return 400; a missing index returns 503 with a hint.
- Static files are resolved against `web/` with `..` rejection and a realpath
  containment check. SPA fallback serves `index.html` for extension-less paths.
- Security headers: `X-Content-Type-Options`, `Referrer-Policy` and a CSP that
  allows only same-origin scripts/styles (inline styles are permitted because
  chart bars set widths).
- Error responses never include tracebacks; verbose request logging is opt-in.

### `web/`

A single-page vanilla-JS dashboard (`index.html`, `app.js`, `styles.css`).
Hash routing (`#/overview?range=7d`) keeps the range and session id in the URL.
All dynamic strings pass through an `esc()` helper before HTML insertion.
Charts are hand-built inline SVG (line and bar), with explicit empty states.

### `cli.py` / `__main__.py`

`argparse` with the five subcommands. Errors map to exit code 2; `doctor`
returns 1 when the source database fails a hard check. `summary` supports table
and JSON output; `export` writes the full bundle produced by
`Analytics.bundle()`.

## Deliberate design decisions

| Decision | Rationale |
| --- | --- |
| Separate index DB | Enables fast, stable serving without touching an actively written source; supports offline inspection. |
| Full rebuild ingest | Correct by construction (deletions, schema drift), simple, fast enough. |
| Per-message accounting only | Prevents double counting between session aggregates and message rows. |
| Child sessions are independent | Subagent tokens stay with the child; parent-child links are used only for the delegation graph. |
| Delegation evidence is reported, not invented | Child sessions and `subagent` tool calls are separate, overlapping channels; no numeric union is produced and they are never summed. |
| No built-in prices | Avoids fabricated cost numbers; pricing is explicit and auditable. |
| Read-only source, no config reading | Keeps the data boundary minimal and auditable. |
| No JS framework | No CDN, no build step, no third-party code in the dashboard. |
| Dynamic agent discovery | Agents come from records; only the optional "expected inventory" comes from config. |

## Extension points

- New source adapters: return a `NormalizedDatabase`; ingest and analytics are
  adapter-agnostic.
- New analytics views: add a method on `Analytics`, a route in `server.py`, and
  a renderer in `web/app.js`.
- New pricing sources: implement a loader returning `PricingTable`; the CLI and
  server accept any JSON file with the documented shape.
