# Data Sources

This document states exactly what the Observatory reads, what it derives, what
it estimates, and what it cannot know. It is deliberately conservative: if the
records do not support a claim, the dashboard reports "unknown" rather than
inventing a number.

## 1. Source of truth

| Item | Value |
| --- | --- |
| Primary database | `~/.local/share/opencode/opencode.db` (override: `--db` / `$OPENCODE_DB`) |
| Access | `sqlite3.connect("file:<path>?mode=ro", uri=True)` plus `PRAGMA query_only=1` |
| Writes | None. Ever. The Observatory writes only its own index database. |
| Schema versions | V2 is primary (`session_v2`, `session_message`); V1 (`session`, `message`, `part`) has a tolerant compatibility reader. |
| Refresh | Explicit `ingest` (or `serve --refresh`); the dashboard never re-reads the source. |

If the file is missing or unreadable, the CLI exits with an explanatory error
and the HTTP API returns `503 index_not_found` (for a missing index) or an
actionable source error. Nothing is guessed.

## 2. What is directly observed

### 2.1 `session_v2` (V2 sessions)

Read columns:

```
id, project_id, workspace_id, parent_id, title, directory, agent, model,
cost, tokens_input, tokens_output, tokens_reasoning,
tokens_cache_read, tokens_cache_write,
summary_files, summary_additions, summary_deletions,
time_created, time_updated, time_archived
```

Notes:

- `model` may be a JSON object (`{"id","providerID","variant"}`) **or** a plain
  string. Both are supported; a plain string yields `provider=None`.
- The token columns and `cost` are recorded **per-session aggregates**. They are
  stored in the index and shown as "recorded per-session totals" **for
  cross-check only**. They are never added to message totals (see
  `docs/ACCOUNTING.md`).
- `title` is free-text metadata and is **not stored by default**. Title storage
  is opt-in (`OPENCODE_OBSERVATORY_STORE_TITLES=1`, `--store-titles`, or
  `store_titles=True`). When disabled, the adapter does not even SELECT the
  `title` column: titles are not read, persisted, returned by the API/export,
  or searched by `q`.

### 2.2 `session_message` (V2 messages)

Read columns: `id, session_id, type, seq, time_created, time_updated, data`.

`data` is JSON. Only these structural keys are extracted from assistant rows:

| Key | Use |
| --- | --- |
| `agent` | Agent identity for the model call. |
| `model.id`, `model.providerID`, `model.variant` | Model key. |
| `cost` | Provider-reported cost in USD, optional. |
| `time.created`, `time.streamed`, `time.completed` | Message timestamps (ms). |
| `tokens.input/output/reasoning`, `tokens.cache.read/write` | Token counters. |
| `content[].type` | Item type; only `tool` items are inspected. |
| `content[].name` (tool items) | Tool name. |
| `content[].state.status` (tool items) | Tool status. |
| `finish` | Stop reason (structural string). |

**Never read or retained:** message text, reasoning text, tool input/output
payloads, image/file attachments, prompts, system prompts. The raw blob is
parsed in memory and discarded; only the fields above reach the index.

### 2.3 `project`

Read columns: `id, worktree, vcs, name, time_created, time_updated`.

## 3. What is deliberately not read

These columns/tables are excluded by explicit column whitelists because they can
contain prompts, diffs, sharing tokens or credentials:

- `session_v2`: `metadata`, `share_url`, `permission`, `revert`,
  `summary_diffs`, `fork_boundary`, `fork_session_id`, `slug`, `path`,
  `version`, `time_compacting`, `time_suspended`, `resume_attempts`,
  `time_idle`, `time_viewed`, `idle_outcome`, `time_busy`.
- `session_message.data`: any key not listed in §2.2.
- `project`: `icon_url`, `icon_color`, `sandboxes`, `commands`,
  `time_initialized`.
- Legacy V1 `part.data`: only `type`, tool name and status are extracted.
- OpenCode configuration files, logs, credential stores, shell history, and
  anything outside the single source database file (plus its `-wal`/`-shm`
  sidecars for fingerprinting only).

## 4. What is derived

| Derived quantity | Definition |
| --- | --- |
| `tokens.total` | `input + output + reasoning` (cache excluded). |
| `tokens.cache_total` | `cache_read + cache_write`. |
| `tokens.prompt_total` | `input + cache_read + cache_write`. |
| Message duration | `time.completed − time.created` for that message (unknown when either is absent). |
| Scope duration | `max(completed) − min(created)` across messages in scope. A completion timestamp is required; `null` when no message is completed. `created` is used only for the start of the span. Wall-clock span, **not active compute time**. |
| Model key | `provider/model` and, separately, `variant`; `slug` includes the variant. |
| Model share | Category total ÷ scope total. |
| Cache hit rate | `cache_read ÷ (input + cache_read)`. |
| Input/output ratio | `input ÷ output`. |
| Model switches | Changes of `provider/model` between consecutive assistant messages in one session; variant-only changes are counted separately. |
| Session depth | Number of `parent_id` hops to a root session. |
| Fan-out | Number of child sessions per parent session. |
| Delegation edges | `session_v2.parent_id` parent → child. |
| Daily/weekly buckets | Local calendar day / ISO week (Monday-keyed). |
| Percentiles | Linear interpolation over sorted per-session/per-message token totals. |

## 5. What is estimated

Only one category is estimated: **API-equivalent cost**.

- Input: configured price table (`docs/COSTS.md`).
- Label: always "estimated (API)" / "API-equivalent". Never "money paid".
- Unknown price → `null` ("unknown"), never `0`.
- Coverage is reported as priced vs unpriced messages so a partial estimate is
  never mistaken for a total.

Recorded cost (provider-reported `message.data.cost`) is a separate field and is
marked unknown where absent.

## 6. Subagent / delegation evidence

The spec defines subagent invocation evidence as an OR of two channels. They are
exposed **separately**; the app never labels either channel alone as the OR count
and never adds them as if they were disjoint:

1. **`child_session_invocations`** — sessions with `parent_id` set (confirmed
   real child sessions).
2. **`subagent_tool_calls`** — assistant `content[]` items with
   `name == "subagent"` (confirmed calls made by a parent).

The channels overlap (most subagent tool calls create a child session), but tool
payloads are not read, so they cannot be matched one-to-one. No numeric union
field is produced; the two counts are never summed.

Caveats:

- Parent and child counts can differ (failed/resumed/retried calls, children
  created by other means). This is shown, not smoothed.
- A child session's tokens belong to the child. They are never added to the
  parent session's totals; the relation is used only for the delegation graph.

## 7. Agent identity

Agent names are discovered dynamically from `session_v2.agent` and
`session_message.data.agent`. Nothing is hardcoded. A message or session without
an agent is labelled `unknown`; the count is reported rather than guessed.

The optional "configured but unused" report needs an expected inventory, which
the Observatory cannot read from OpenCode config (outside the data boundary).
Provide it explicitly:

```bash
export OPENCODE_OBSERVATORY_KNOWN_AGENTS=build,plan,explore,general
```

When unset, the UI/API says the inventory is not configured and lists no
"unused" agents.

The adapter reads all source tables inside one explicit read transaction, so a
live OpenCode database cannot produce a mixed-generation index snapshot.

## 8. Freshness and change detection

- `ingest` computes a fingerprint: file size/mtime, WAL sidecar size/mtime,
  schema version, row counts, newest `time_updated` values, SHA-256 digest.
- Identical fingerprints skip the rebuild (recorded as `skipped`). An in-place
  edit that leaves size, row counts and the newest `time_updated` unchanged
  would not be detected; `ingest --force` rebuilds unconditionally.
- The index records the active title-storage mode. Toggling it rebuilds even
  when the source fingerprint is unchanged, so enabling titles adds them and
  disabling titles clears previously stored titles.
- Any difference triggers a full transactional rebuild (recorded as `ok`).
- `doctor` compares the stored digest with the current source and warns when it
  changed. A warning is normal while OpenCode is actively writing.
- The dashboard shows the last ingest time and status; it does not silently
  serve stale data as current.

## 9. What is not supported / not claimed

| Not supported | Why |
| --- | --- |
| Real money paid / billing reconciliation | Provider invoices are not in the database; recorded cost is per-message metadata only. |
| Active compute time / wall-clock attribution | Only message timestamps exist; long gaps and idle periods are indistinguishable. |
| Provider-side retries, throttling, queueing | Not recorded. |
| True per-tool duration or tool success semantics | Only tool name/status are kept; statuses are provider-defined strings. |
| Prompts, model reasoning content, code diffs | Excluded on purpose (privacy). |
| Agent roles, quality, or performance judgments | Records show identity and counters, not intent or outcome. |
| Plan limits, quotas, credits, subscription state | Not in the source database. |
| Models without configured prices | Estimates are `null`; usage is still counted. |
| Legacy V1 completeness | V1 tables are empty in current installs; the reader is best-effort. |
| Multi-machine aggregation | This tool reads one local database. |

## 10. Time and timezone caveats

- OpenCode timestamps are epoch milliseconds. They are converted defensively
  (s, ms and ISO strings are accepted).
- Display strings are UTC ISO-8601 (`...Z`).
- "Today", "7d", "30d" and day/week buckets use the **local** timezone of the
  machine running the Observatory.
- A timestamp recorded while the machine/timezone changed may land in an
  unexpected local bucket; no attempt is made to reconstruct historical zones.
- Records with no timestamp are included only in the `all` range and are counted
  as excluded in bounded ranges.

## 11. Empty and partial data

- An empty index (no sessions/messages) renders empty states; totals show `0`
  tokens and `unknown` cost, not fabricated values.
- A range with no activity returns empty series/tables with an explanation.
- Unknown costs and unpriced models are displayed as `unknown` and flagged.
- Missing source or index produces an actionable error/hint, not a blank page.
