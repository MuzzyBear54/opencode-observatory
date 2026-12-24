# Costs and Pricing

The Observatory reports two independent cost concepts:

| Concept | Source | Meaning |
| --- | --- | --- |
| **Recorded cost** | `session_message.data.cost` | Provider/OpenCode-reported USD for that model call. Optional. |
| **Estimated cost (API-equivalent)** | Local pricing table | What the same tokens would cost at configured public list prices. |

Recorded cost is **not** reconciled against invoices, and estimated cost is
**not** money paid. They answer different questions and should not be expected
to match.

## 1. No invented prices

The application ships with an **empty** pricing table. Consequences:

- Until you configure prices, `estimated_cost` is `null` and the UI shows
  `unknown`.
- Token usage is still fully counted; only the estimate is unavailable.
- The `/api/pricing` endpoint reports coverage so a partial estimate is never
  mistaken for a total.

This is deliberate: hardcoding prices would produce plausible-looking numbers
that could be wrong and would silently change over time.

## 2. Configuration file

Default path: `~/.config/opencode-observatory/pricing.json`
(override with `--pricing PATH` or `$OPENCODE_OBSERVATORY_PRICING`).

Shape:

```json
{
  "unit": "per_million_tokens",
  "currency": "USD",
  "models": {
    "anthropic/claude-sonnet-4-5": {
      "input": 3.0,
      "output": 15.0,
      "reasoning": 15.0,
      "cache_read": 0.3,
      "cache_write": 3.75
    },
    "anthropic/claude-sonnet-4-5#high": {
      "input": 6.0,
      "output": 30.0
    },
    "deepseek/deepseek-chat": {
      "input": 0.27,
      "output": 1.1
    }
  },
  "default": null
}
```

Fields:

| Field | Required | Meaning |
| --- | --- | --- |
| `unit` | no (default `per_million_tokens`) | Only this unit is accepted; anything else is a configuration error. |
| `currency` | no (default `USD`) | Shown in the UI/API. No conversion is performed. |
| `models` | no (default empty object) | Map of model key → per-category USD prices per 1,000,000 tokens. |
| `default` | no | Price object used when no key matches. |
| `*` entry in `models` | no | Wildcard fallback (checked after exact keys, before `default`). |

Per-model price categories: `input`, `output`, `reasoning`, `cache_read`,
`cache_write`. Aliases `cacheRead`/`cacheWrite` are accepted.

All prices must be finite and non-negative; invalid values are ignored (treated
as unset). The whole file is validated: invalid JSON, a non-object `models`
value or an unsupported unit raises an error instead of being silently ignored.

## 3. Lookup precedence

For a message model key `provider/model` with variant `variant`:

1. `provider/model#variant`
2. `provider/model`
3. `model#variant`
4. `model`
5. `*` (wildcard entry)
6. `default`
7. → unpriced (`null` estimate)

This lets you price broadly and override variants cheaply.

## 4. Estimation arithmetic

Prices are **per million tokens**:

```
cost = (input × price.input
      + output × price.output
      + reasoning × price.reasoning
      + cache_read × price.cache_read
      + cache_write × price.cache_write) / 1_000_000
```

Fallbacks when a category price is missing:

| Missing price | Fallback | Reported in `fallbacks` |
| --- | --- | --- |
| `reasoning` | `output` price | `reasoning->output` |
| `cache_read` | `input` price | `cache_read->input` |
| `cache_write` | `input` price | `cache_write->input` |

Fallbacks only apply to categories with a non-zero token count. If a required
category (e.g. `input` tokens > 0 but no `input` price) cannot be priced, the
whole message estimate is `null`. The API never returns a partial estimate as if
it were complete.

Zero-token messages estimate to `0.0` even without a price.

## 5. Coverage reporting

`GET /api/pricing` returns:

```json
{
  "currency": "USD",
  "unit": "per_million_tokens",
  "model_count": 2,
  "coverage": {
    "messages_with_tokens": 6,
    "priced_messages": 4,
    "unpriced_messages": 2,
    "priced_share": 0.6667,
    "unpriced_models": [
      {"key": "openai/gpt-5", "slug": "openai/gpt-5", "messages": 1, "tokens_total": 2500}
    ]
  }
}
```

The overview, models, usage and settings views surface the same coverage so a
user can see whether an estimate covers all, some or none of the selected
messages.

## 6. Where estimates appear

- Overview: total estimated cost + priced/unpriced message counts.
- Models: per-model recorded vs estimated cost, priced flag, unpriced list.
- Agents: per-agent estimated cost.
- Session list/detail: per-session estimated cost.
- Projects: per-project estimated cost.
- Usage & Costs: estimated cost, unpriced messages, estimates per session.
- Settings & Data: full pricing table, unpriced models, coverage.

Every label says "estimated" or "API-equivalent". The API field is named
`estimated_cost`, never `cost`, to keep the distinction visible to consumers.

## 7. Operational notes

- Pricing is loaded from disk per request in the server, so editing the file
  takes effect without restarting (next request).
- Pricing configuration is local-only. The Observatory performs no network
  lookups and does not fetch vendor price pages.
- Updating prices is your responsibility. Record the source/date of your prices
  in the file name or a comment-free sidecar if you need provenance; JSON itself
  does not support comments.
- If you change currency, no conversion occurs. All recorded costs remain USD
  from the provider; mixing them with a non-USD estimate is misleading, so keep
  `currency` consistent with the recorded values.
- Removing prices is always safe: estimates become `unknown`; no historical data
  is rewritten.

## 8. Worked example (test fixture)

With the documented test table:

| Message | Tokens | Estimate |
| --- | --- | ---: |
| Claude call 1 | 400 in, 100 out, 100 cache read, 20 cache write | 0.002805 |
| Claude call 2 | 600 in, 100 out, 50 reasoning, 300 cache read, 80 cache write | 0.004440 |
| Claude call 3 | 100 in, 10 out | 0.000450 |
| DeepSeek call | 300 in, 60 out, 10 reasoning | 0.000158 |
| GPT-5 / GPT-5-mini calls | 2,500 and 55 tokens | unknown |
| Total | | **0.007853** over 4 priced messages (2 unpriced) |

The corresponding provider-recorded total for the same fixture is `$0.532`,
which is a different quantity: recorded costs are per-call provider values,
estimates use list prices for a subset of models.

## 9. Validation and errors

- Invalid pricing files never take the dashboard down. The server degrades to an
  empty pricing table, reports every estimate as unknown, and surfaces the parse
  error in `/api/pricing` (`error`), `/api/meta` (`pricing.error`) and the
  Settings view.
- CLI analytics (`summary`, `export`) use the same lenient loader: they still
  produce output, and `summary` prints a warning while `export` includes the
  error in the pricing/config sections.
- `doctor` treats an unreadable/malformed pricing file as a **warning** (the
  source database and index are still healthy) and lists the error.
- A missing pricing file is **not** an error: estimates are reported as unknown
  (`source: "missing"`).
- Prices are validated per entry; a non-object entry or an empty price object is
  rejected or skipped according to the rules above.

## 10. Google expenditure and verified Neon prices

`GET /api/google` uses recorded `message.cost` first, then this table for
Google-provider messages, then reports unknown. An example pricing file:

| Model | input | output | cache read | cache write |
| --- | ---: | ---: | ---: | ---: |
| `google/gemini-4-neon` | 3.0 | 15.0 | 0.15 | 0.0 |
| `openai/gpt-6.2-sol` | 2.0 | 10.0 | — | — |
| `openai/gpt-6.2-astra` | 8.0 | 40.0 | — | — |

All prices are USD per 1,000,000 tokens. Neon has no separate cache-write price
(explicit `0.0`), and reasoning/thinking tokens fall back to the output price
(`reasoning->output`), because thinking is billed as output. Other Google models
are deliberately left unpriced: their messages contribute tokens but their
dollar spend is `unknown`, not zero.

The allowance (`$OPENCODE_OBSERVATORY_GOOGLE_ALLOWANCE_USD`, default `10`) is a
local configured ceiling, not an account balance or a billing guarantee.
`remaining_usd` is `allowance − spent`; the UI floors negative remaining at `$0`
for display but the raw field is preserved. The premium-gate ledger is not yet
ingested, so `budget_events` is empty and `ledger_available` is false.
