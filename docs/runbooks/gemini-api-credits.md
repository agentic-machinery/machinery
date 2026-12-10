# Neon on Gemini API credits

Owner order (2026-12-10): each Google AI plan account includes a monthly Gemini API credit for
requests made with a paid API key. Gemini 4 Neon can draw on it through OpenCode's built-in
`google` provider. This is the one Gemini route outside AGY (`core.md` P2 `p2-agy`).

## Route

| Endpoint | Account | Model |
| --- | --- | --- |
| `gemini-a` | Google AI plan account a | `google/gemini-4-neon` |
| `gemini-b` | Google AI plan account b | `google/gemini-4-neon` |

```bash
.venv/bin/python -m lu_machinery.dispatch dispatch --agent opencode --provider gemini-a \
  --model gemini-4-neon-high --effort high --mode workspace-write --research-role implementation \
  --owned-path <path> --prompt-file <brief>
```

- Each account is its own credit pool. A run never falls back to the other account, to AGY or to
  another OpenCode endpoint.
- `--model` must name Neon (`gemini-4-neon-high` or another Neon spelling). Any other model is refused.
- `--effort` is `low`, `medium` or `high` (default `high`), the Gemini API thinking level of the same
  name. `xhigh` is refused, because the Google SDK in OpenCode has no such level.
- Author work only. A review, advisory or driving dispatch is refused (`gemini_api_role_refused`).
  The route is not a review-of-record seat until the CTO says so.
- The binding and key files exist only on the main host. Pass `--server main` for a read-only run:
  OpenCode read-only runs can be placed on a peer, and there the endpoint refuses because it has no binding.
- The run's OpenCode config enables only the `google` provider and pins every agent (the summary
  and compaction calls included) to Neon. A checkout that carries OpenCode config is refused.
- Saved OpenCode logins do not apply to the run, and it passes a fixed session title, so OpenCode
  makes no automatic title request outside the metered step usage.

## Private binding

Keys stay in the host's private secret files. The dispatcher reads the selected account's key at
spawn and passes it to OpenCode as the one variable its `google` provider reads. The dispatcher
drops every other Google or DeepSeek key variable from that run. The key never appears on a command
line, in a task record or in a refusal.

The private `gemini_api_accounts.json` sits in the user's learn-ukrainian config directory beside
`codex_accounts.json`, owner-only (mode 600). `LU_GEMINI_API_ACCOUNTS_FILE` overrides its location.

```json
{"schema_version": 1, "accounts": {
  "a": {"key_file": "<absolute path to the account a key file>", "budget_usd": 100,
        "granted_on": "YYYY-MM-DD", "valid_until": "YYYY-MM-DD"},
  "b": {"key_file": "<absolute path to the account b key file>", "budget_usd": 100,
        "granted_on": "YYYY-MM-DD", "valid_until": "YYYY-MM-DD"}
}}
```

- `key_file`: an owner-only file in the private secret folder holding one raw key.
- `budget_usd`: the credit left on `granted_on`, as the account's Billing page in Google AI Studio
  showed it.
- `granted_on`: the UTC day from which dispatch spend counts against `budget_usd`.
- `valid_until`: the last day before the earliest grant included in `budget_usd` expires. Each
  monthly grant is valid for 12 months. After this day the row reads unknown and the endpoint
  refuses, because part of the credit may have lapsed.

Each time a month's credit is claimed, or a grant is near expiry, re-baseline the entry: set
`granted_on` to today, `budget_usd` to the credit left that Billing shows, and `valid_until` to the
new earliest expiry.

An account without an entry, or with an unreadable or loose key file, refuses with
`opencode_endpoint_no_access`.

## Meter

`/api/state/routing-budget` serves `gemini_api_credit.a` and `gemini_api_credit.b`. Each row is an
estimate: `budget_usd` minus the priced token usage of that endpoint's runs since `granted_on`. Prices
are Google's standard paid tier for Gemini 4 Neon (USD 3 per million input tokens, 0.15 cached and 15
output with thinking, price table 2026-12-10). The row reads `unknown` with no remaining credit
when the account is unbound (`binding_unavailable`), when any of its runs has no usage
(`incomplete_estimate`), or after `valid_until` (`credit_validity_ended`). It never reads full.
A run's own just-created record does not count against its spawn check.

Admission and spawn both refuse an endpoint whose estimate is unknown
(`opencode_endpoint_balance_unknown`) or below USD 5 (`opencode_endpoint_below_floor`). When the
credits run out the same key bills the paid balance, so the key alone never shows that credit is
available. The owner's per-project monthly spend cap stays the backstop; Google applies it with
about ten minutes' billing delay.

A crashed run that recorded no usage keeps the estimate `unknown`. Check the spend in Google AI
Studio, then re-baseline the entry as above.

## Spend order

Use Anthropic API credits first, then OpenAI API credits, then these Gemini credits, which last
longest. Choose this route when AGY Neon quota is low or by choice. Nothing selects it automatically.
