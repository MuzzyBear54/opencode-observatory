# Accounting

This document defines every number the Observatory reports. If a figure is not
derived here, it is not presented as a fact in the UI or API.

## 1. Golden rule

> **All token and cost totals are summed over message rows.** Each message row
> belongs to exactly one session, so summing messages cannot double count.
> Session-level aggregate columns are shown only as recorded cross-check values
> and are never added to message totals.

This is enforced structurally: `analytics.py` computes totals from
`messages` rows only. `NormalizedSession.recorded_tokens` / `recorded_cost` are
exposed under `recorded_session*` fields, clearly labelled cross-check.

## 2. Definitions

| Term | Definition |
| --- | --- |
| **Message row** | One `session_message` record. |
| **Model call** | A message row whose `type` is `assistant`. It is the unit of per-call cost, model identity and tool calls. |
| **Session** | One `session_v2` row. Roots have no `parent_id`; child (subagent) sessions do. |
| **Active session** | A session created inside the range **or** with at least one message inside the range. Used by the session explorer; overview counts sessions by creation time and reports active sessions separately. |
| **Token categories** | `input`, `output`, `reasoning`, `cache_read`, `cache_write`. Never folded. |
| **`total` tokens** | `input + output + reasoning` (exactly; cache is excluded). |
| **Recorded cost** | `message.data.cost` — provider-reported USD for that model call. Optional. |
| **Estimated cost** | API-equivalent USD from the configured pricing table. Optional, never "money paid". |
| **Duration** | Wall-clock `max(completed) − min(created)` over messages in scope. `completed` is required for the endpoint: if no message in scope has a completion timestamp, duration is `null` (unknown). `created` is used only for the start of the span. Not active compute time. |

### 2.1 Token aggregates

```
tokens.input        = Σ message.tokens.input
tokens.output       = Σ message.tokens.output
tokens.reasoning    = Σ message.tokens.reasoning
tokens.cache_read   = Σ message.tokens.cache_read
tokens.cache_write  = Σ message.tokens.cache_write
tokens.total        = tokens.input + tokens.output + tokens.reasoning
tokens.cache_total  = tokens.cache_read + tokens.cache_write
tokens.prompt_total = tokens.input + tokens.cache_read + tokens.cache_write
```

`total` intentionally excludes cache tokens. If you want a "billed prompt
volume" style number, use `prompt_total`; the two are never conflated in the UI.

### 2.2 Cost aggregates

```
recorded_cost   = Σ message.cost          over assistant messages where cost is not NULL
estimated_cost  = Σ pricing.estimate(...)  over messages with tokens and a known price
```

Cost statistics apply to assistant messages only: user/synthetic rows never
carry a price and would otherwise inflate "unknown" counts.

- A message with no `cost` counts for **tokens** but contributes **nothing** to
  `recorded_cost`; it increments `recorded_cost_unknown_messages`.
- `recorded_cost` is `null` (not zero) when no assistant message in scope has a
  recorded cost.
- An unpriced message increments `unpriced_messages`; `estimated_cost` is
  `null` when no message in scope could be priced. It is never silently treated
  as zero.
- Cost statistics count assistant rows only. User/synthetic rows never carry a
  price and would otherwise inflate "unknown" counts.

### 2.3 Pricing coverage

```
messages_with_tokens = assistant messages with any non-zero token category
priced_messages      = messages_with_tokens with a known price for all required categories
unpriced_messages    = messages_with_tokens - priced_messages
priced_share         = priced_messages / messages_with_tokens
```

Zero-token assistant messages are model calls but are excluded from the pricing
coverage denominator (they cost nothing to estimate).

### 2.4 Ratios and distributions

```
input_output_ratio = Σ input / Σ output
cache_hit_rate     = Σ cache_read / (Σ input + Σ cache_read)
share_of_tokens    = group total tokens / scope total tokens
```

Medians and p90 values are computed over per-session or per-message total token
counts with linear interpolation between order statistics.

### 2.5 Google expenditure (`/api/google`)

`google(range)` scopes message rows whose model provider is `google`. Each
message contributes spend in this order:

1. provider-recorded `message.cost` when present (`reported`);
2. otherwise the configured pricing estimate (`estimated`);
3. otherwise **unknown** — tokens are counted, dollars are not (`spent_usd`
   excludes them and they are never treated as zero).

```
spent_usd      = Σ reported cost + Σ estimated cost
remaining_usd  = allowance_usd - spent_usd          (raw; may be negative)
remaining_display_usd = max(0, remaining_usd)       (UI floor only)
allowance_usd  = $OPENCODE_OBSERVATORY_GOOGLE_ALLOWANCE_USD (default 10.0, configured locally)
spend_source   = counts of reported / estimated / unknown messages
priced_share   = known-spend messages / Google messages
cost_quality   = reported | estimated | mixed | unknown
```

`cost_quality` is `reported` when all known spend is provider-recorded,
`estimated` when all known spend comes from the price table, `mixed` when both
occur, and `unknown` when no message has a usable dollar value. Recorded cost is
not called an invoice: the Observatory cannot reconcile it against billing.

`by_agent`, `by_model` (including variant) and `by_variant` group the same
message-level spend. `sessions` groups message spend by session and reports
`count`, `median_spend_usd` and `p90_spend_usd`; sessions with only unknown spend
are counted but excluded from the percentile. The `session_v2` aggregates are
never used.

`projection` is labelled `projection (estimated)` and reports a linear daily
average over the range, weekly = daily × 7, and a month-end figure from
current-month spend ÷ elapsed days × days in the month. The basis is included.
When the range has no Google messages, no daily/weekly projection is fabricated.

The premium-gate ledger is not ingested in this slice. `budget_events` is `[]`
and `ledger_available` is `false`; this endpoint must not be described as
integrated with the plugin ledger.

## 3. Subagent sessions: never double counted

- A child session owns its messages. Its tokens are counted **once**, inside the
  child session's scope and in global totals over all messages.
- A parent session's totals are computed only from messages whose `session_id`
  is the parent. Child messages are not included.
- The parent/child relation is used **only** for the delegation graph and depth.

Consequences:

- Σ over sessions of message totals = global message total (verified by tests).
- Global totals include child-session work, because child messages are part of
  the global message set. "Global = all messages" and "parent excludes child"
  are consistent, not contradictory.
- The overview reports two independently-derived channels:
  `child_session_invocations` (sessions with `parent_id`) and
  `subagent_tool_calls` (assistant `subagent` tool-call entries). Neither is
  labelled as the spec's OR-based count.
- The channels overlap (most tool calls create a child), and exact matching is
  impossible without reading tool payloads, which the Observatory does not do.
  No numeric union is produced and the two counts are never summed as if
  disjoint.

### 3.1 Two evidence channels

| Channel | Source | Meaning |
| --- | --- | --- |
| Child session | `session_v2.parent_id` | A real child session exists. |
| Subagent tool call | assistant `content[]` item named `subagent` | The parent explicitly invoked a subagent. |

These can differ. The UI shows both and never invents a one-to-one mapping
(tool input payloads are intentionally not read).

## 4. Recorded per-session aggregates (cross-check only)

`session_v2` records `cost` and token counters per session. These are:

- stored in the index (`sessions.recorded_*`),
- displayed in session detail and the accounting cross-check,
- **never summed with message totals.**

Why they are not used for totals:

1. They are recorded by a different code path and can be stale or updated after
   messages change.
2. Summing them with messages would double count.
3. They are not broken down per model call, so they cannot support model,
   agent, cache or estimate analytics.

On real datasets the recorded session aggregates and message sums are close but
not identical (small differences are normal); the fixture deliberately makes
them differ (session tokens 4,120 vs message tokens 4,285; session cost 0.427 vs
message recorded cost 0.532) so tests fail if they are ever mixed.

## 5. Worked example (test fixture)

Four sessions: root `build`, child `explore`, grandchild `general`, unrelated
`plan` in a second project. Eight message rows, six assistant/model calls.

| Scope | input | output | reasoning | total | cache read | cache write | recorded cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Root session messages | 1,100 | 210 | 50 | 1,360 | 400 | 100 | 0.030 (1 unknown) |
| Child session messages | 300 | 60 | 10 | 370 | 0 | 0 | 0.002 |
| Grandchild messages | 50 | 5 | 0 | 55 | 0 | 0 | unknown |
| Unrelated session messages | 2,000 | 500 | 0 | 2,500 | 1,000 | 0 | 0.500 |
| **All messages (global)** | **3,450** | **775** | **60** | **4,285** | **1,400** | **100** | **0.532** (4 known, 2 unknown) |

Recorded session aggregates in the same fixture: tokens 4,120, cost 0.427 —
shown for cross-check and never added.

With the documented test pricing table (Claude Sonnet 4.5: input 3, output 15,
cache read 0.3, cache write 3.75; DeepSeek Chat: input 0.27, output 1.1, with
reasoning falling back to output):

| Message | Tokens | Estimate |
| --- | --- | ---: |
| Claude call 1 | 400 in / 100 out / 100 cache r / 20 cache w | 0.002805 |
| Claude call 2 | 600 in / 100 out / 50 reasoning / 300 cache r / 80 cache w | 0.004440 |
| Claude call 3 (no recorded cost) | 100 in / 10 out | 0.000450 |
| DeepSeek call | 300 in / 60 out / 10 reasoning | 0.000158 |
| GPT calls (2) | 2,500 and 55 tokens | unknown (no price) |
| **Total** | | **0.007853** (4 priced, 2 unpriced) |

Note that recorded and estimated cost answer different questions and are not
expected to match.

## 6. Time scoping

- A range is a half-open interval `[start, end)` in epoch milliseconds.
- `today`, `7d`, `<N>d` use local calendar days; `YYYY-MM-DD..YYYY-MM-DD` is
  inclusive of both dates.
- Session counts use `session.time_created`.
- Message/token/cost aggregates use `message.time_created`.
- Daily series fill empty days inside the range for chart continuity; weekly
  series use ISO weeks keyed by the Monday date.
- Untimed records are included only in `all` and reported as
  `untimed.sessions_excluded` / `untimed.messages_excluded` otherwise.
- Duration is `max(completed) − min(created)` over messages in scope. It is
  `null` when no message in scope has a completion timestamp; `created` is used
  only for the start of the span, never as the endpoint. It includes idle time
  and must not be read as compute time.

## 7. Invariants (enforced by tests)

1. Global totals equal an independent SQL sum over `messages`.
2. Parent session totals exclude child-session messages.
3. The sum of per-session message totals equals the global message count.
4. Cache tokens never appear inside `input`, `output`, `reasoning` or `total`.
5. `recorded_cost_known + recorded_cost_unknown == number of assistant messages`
   (user rows never carry cost and are not counted).
6. Recorded session aggregates are never added to message totals.
7. Unknown cost/pricing yields `null`, not `0`.
8. Estimated cost equals the documented arithmetic (per million tokens, with
   explicit fallbacks).
9. Duration is `max(completed) − min(created)` and `null` when no message in
   scope has a completion timestamp.
10. Google spend is summed over Google message rows only; recorded cost is
    preferred, unknown dollars are `null` (never zero), and session aggregates
    are never added.

## 8. Known limitations

- Provider-reported cost is authoritative when present, but the Observatory
  cannot verify it against invoices.
- Token counters are whatever the provider/OpenCode recorded; retries, hidden
  system prompts or provider-side cache accounting differences are not visible.
- A session's `agent` column and its messages' `agent` fields can differ; both
  are reported under their respective identities, and missing values are shown
  as `unknown`.
- Model identity includes the variant. A change of variant is reported
  separately from a change of provider/model.
- Subagent cost/tokens are attributed to the child session's agent, not to the
  parent that spawned it. That is a deliberate accounting choice (the work
  happened in the child), not a claim about who "caused" the spend.
