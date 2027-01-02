# OpenAI models on OpenAI API credits through OpenCode

Owner order (2026-12-11, #2549): a subscription API-credit benefit on an OpenAI account can be
refused by the Codex CLI (`codex_byok_restricted_by_api_credit_promo`), even when the API key is
valid for the standard OpenAI API. OpenAI models (`gpt-6.2-sol` first; `gpt-6.3-astra` once in the
catalog) can spend those credits through OpenCode's built-in `openai` provider (`@ai-sdk/openai`).

## Route

| Endpoint | Account | Credit pool | Model |
| --- | --- | --- | --- |
| `openai-a` | Account a | `codex:a:api_credit` | `openai/gpt-6.2-sol` |
| `openai-b` | Account b | `codex:b:api_credit` | `openai/gpt-6.2-sol` |

```bash
# Read-only probe or worker:
.venv/bin/python -m lu_machinery.dispatch dispatch --agent opencode --provider openai-b \
  --model gpt-6.2-sol --effort high --mode read-only --prompt-file <brief>

# Workspace-write worker (with owned paths):
.venv/bin/python -m lu_machinery.dispatch dispatch --agent opencode --provider openai-b \
  --model gpt-6.2-sol --effort high --mode workspace-write --research-role implementation \
  --owned-path <path> --prompt-file <brief>
```

- Each account is its own credit pool (`openai-a` -> `codex:a:api_credit`, `openai-b` ->
  `codex:b:api_credit`). A run never falls back to the other account, to Codex CLI or to another
  OpenCode endpoint.
- `--model` must name an admitted OpenAI route model (`gpt-6.2-sol`; `gpt-6.3-astra` once in the
  catalog). Any other model is refused (`openai_api_model_refused`).
- `--effort` is `medium` or `high` (default `high`), mapped to OpenCode's `reasoningEffort` variant
  of the same name. Any other effort (`low`, `xhigh`, `max`, etc.) is refused
  (`opencode_effort_refused`).
- Supports `--mode read-only` and `--mode workspace-write` (with owned paths enforced as for other
  OpenCode routes). Any other mode is refused (`openai_api_mode_refused`).
- On `--mode read-only`, OpenCode tool permissions deny `bash`, `external_directory`, `edit`, and
  `task` (verified against `opencode debug agent build`, checking `external_directory` against every
  ancestor directory glob OpenCode evaluates and refusing with `openai_api_config_refused` if any
  unexpected rule allows access). Because the mounted key file must lie outside the workspace
  (`openai_api_key_in_workspace` refusal otherwise) and both `opencode.py` and `write_boundary.py`
  refuse any symlink inside the read-only checkout that resolves outside the worktree or loops
  (`openai_api_workspace_symlink_escape`), model tools (`read`, `grep`, `glob`) cannot reach the
  mounted key file while OpenCode's config loader resolves `{file:...}` at startup.
- Sol can review and advise in `--mode read-only`. A write run takes author work only. Both modes
  refuse driving (`openai_api_role_refused`). The resolver and verdict recorder still require independent
  evidence of the served model before this route can supply a review of record.
- The binding and key files exist only on the main host, so dispatch never places an OpenAI API
  run on a peer, whether `--provider` names it or the configured default endpoint does.
- The run's OpenCode config enables only the `openai` provider, declares the pinned model entry on
  `@ai-sdk/openai` (required on OpenCode 1.19.6 where `gpt-6.2-sol` is not in the bundled cache),
  and pins every agent (`build`, `title`, `summary`, `compaction`) to that model. A checkout that
  carries OpenCode config is refused (`opencode_endpoint_config_conflict`).
- Saved OpenCode logins do not apply (`OPENCODE_AUTH_CONTENT="{}"`), and a fixed session title
  skips unmetered title requests. Subagents (OpenCode's `task` tool) are denied and verified via
  `opencode debug agent build` (`openai_api_config_refused` if an inherited rule allows them).
- Admission resolves OpenCode's effective config (`opencode debug config`, without the key
  reference) and refuses (`opencode_endpoint_config_conflict`) if an inherited `openai` provider
  option could alter the key, base URL, headers or model options.

## Private binding

Keys stay in owner-only (mode 600) private secret files outside the repository and worktree. The
dispatcher validates the selected account's key file at admission and launch, and passes OpenCode
only a `{file:...}` reference in `OPENCODE_CONFIG_CONTENT`. No key value is placed in `argv`, task
records, logs, or any environment variable (`OPENAI_API_KEY`, `CODEX_API_KEY`, `DEEPSEEK_API_KEY`
and `OPENROUTER_API_KEY` are dropped from the child environment). In `--mode read-only`, the write
boundary mounts only the selected account's validated key file read-only (`--ro-bind`), never
OpenCode's saved `auth.json` or the other account's key file, while OpenCode tool permissions deny
`bash` and `external_directory`. In `--mode workspace-write`, the threat model matches the Gemini
API route (`docs/runbooks/gemini-api-credits.md`): the agent can still read the key file on
purpose, as it can any file of the same user. A prompt containing the configured key is refused at
admission before any worktree or `.prompt` file is written (`openai_api_prompt_refused`), and
re-checked at launch.

The private `openai_api_accounts.json` sits in the user's learn-ukrainian config directory beside
`codex_accounts.json` and `gemini_api_accounts.json`, owner-only (mode 600).
`LU_OPENAI_API_ACCOUNTS_FILE` overrides its location.

```json
{
  "schema_version": 1,
  "accounts": {
    "a": {
      "key_file": "<absolute path to the account a key file>",
      "budget_usd": 200,
      "observed_at": "YYYY-MM-DDTHH:MM:SSZ",
      "valid_until": "YYYY-MM-DD"
    },
    "b": {
      "key_file": "<absolute path to the account b key file>",
      "budget_usd": 200,
      "observed_at": "YYYY-MM-DDTHH:MM:SSZ",
      "valid_until": "YYYY-MM-DD"
    }
  }
}
```

- Either account may be omitted if unbound; omitting an account refuses only that endpoint
  (`opencode_endpoint_no_access: openai-<a>: openai_api_refused: account <a> is not bound`).
- `key_file`: absolute path to an owner-only (mode 600) regular file holding one raw ASCII API key.
  The path may not contain control characters, quotes, backslashes or braces.
- `budget_usd`: credit remaining as OpenAI's billing page showed it at `observed_at` (positive
  finite number, at most `1e9`).
- `observed_at`: exact UTC instant of that billing reading (with `Z` or UTC offset).
- `valid_until`: last UTC calendar day (`YYYY-MM-DD`, on or after `observed_at`'s UTC date) before
  the current monthly credit grant expires. After this day the estimate reads unknown and dispatch
  refuses until the binding is refreshed.

## Spend attribution and meter

- Every admitted task record carries `provider` (`openai-a` or `openai-b`), `openai_account` (`a`
  or `b`) and `credit_pool` (`codex:a:api_credit` or `codex:b:api_credit`). `dispatch --dry-run`
  prints the same fields without printing the key or key path.
- `lu_machinery.fleet.prepaid_status.openai_api_credit_estimate` estimates remaining credit from
  `budget_usd` minus per-request (per-step) priced OpenCode tokens since `observed_at` (using the
  OpenAI API price table for `gpt-6.2-sol`: USD 2 input / 0.10 cached read / 2.50 cache write / 10
  output per million tokens for steps up to 272K total input, and USD 4 input / 0.20 cached read /
  5 cache write / 15 output per million tokens for steps above 272K). Historical flat-total records
  above 272K without `step_usage` read incomplete rather than undercounting spend. Account `a` also
  includes `codex --codex-account api` runs since `observed_at` because both routes draw
  `codex:a:api_credit`.
- Monitor's `credit_pools` (`pool_pace.yaml` + `api_credit_cycle_spends`) attributes settled
  `openai-a` spend to `codex:a:api_credit` and settled `openai-b` spend to `codex:b:api_credit`.
- Each live job without usage reserves USD 8 for reading or USD 30 for writing. The settings are
  `credit_estimates.reserve_usd` in `model_prices.yaml`. The largest observed Sol runs over five days
  cost USD 5.30 and USD 21 respectively. Each reserve leaves over 40% headroom even if all jobs reach
  those highs together. These estimates cannot cap the cost of an individual provider request.
- Admission and launch require at least USD 5 left after settled spend and all reserves, including the
  new job's own reserve. For example, one writer and two readers need USD 51 before any of them starts.
  Settlement replaces the reserve with priced usage. Only settled spend counts toward Monitor pace.
- Unknown credit (`opencode_endpoint_balance_unknown`) and insufficient credit
  (`opencode_endpoint_below_floor`) both stop dispatch. OpenAI API credit runs launch with
  `--print-logs --log-level INFO` so `opencode.parse` counts every `message=stream` attempt and
  `message="stream error"` cause on stderr alongside stdout JSONL. A provider terminal failure
  (`status: failed`, or merged-delivery `done`, with `provider_terminal_failure: true`,
  `provider_terminal_status: failed`, and no `kill_reason`) that recorded non-zero `step_usage`
  counts at the list price of its finished steps plus an upper bound for one unfinished request
  derived from `model_catalog.yaml` (`opencode_api.limit`) and `model_prices.yaml` (USD 7.17 for
  `gpt-6.2-sol`: 1,050,000 input tokens at the USD 5/M long-context cache-write rate plus 128,000
  output tokens at USD 15/M) when `opencode.parse` proved `unmeasured_requests <= 1` from
  consistent `--print-logs` stderr and stdout evidence (`{"unmeasured_requests": N}` in
  `step_usage`). HTTP error responses (`AI_APICallError:`, e.g. HTTP 429) count as unbilled; every
  other failed or incomplete stream attempt (pre-output or mid-stream `ECONNRESET` resets,
  unmatched `step_start` events, all-zero `step_finish` maps, or in-stream errors) counts as
  unmeasured.
- Explicit time-bounded exception for pre-repair records: a settled provider terminal failure that
  finished strictly before `2027-01-02T12:00Z` without a recorded `unmeasured_requests` marker may
  be proven from its retained stdout log alone when the log is intact, belongs to one session, has
  equal started and finished non-zero steps matching `step_usage` and `usage`, and ends with a
  single terminal HTTP 429 `APIError`. Such records count with the ceiling of two unfinished
  requests instead of one (USD 14.34 for `gpt-6.2-sol`): a request lost before its first output
  leaves no trace in an old stdout log, and the second ceiling together with the USD 5 floor and
  each new run's reserve stand above what such a loss can cost. Nothing finished at or after
  `2027-01-02T12:00Z` may use this exception.
- Runs with more than one unmeasured request, `done` runs with any unmeasured request, post-cutoff
  runs lacking proven `--print-logs` stderr evidence, pre-cutoff runs lacking an intact terminal-429
  stdout log, failed runs without `step_usage`, with unpriceable steps, without catalog limits, or
  ended by a crash/timeout/kill, unreadable records, and runs spanning the billing observation all
  keep the balance unknown. Refresh the binding only once all jobs on the account have settled and
  Billing has caught up.
