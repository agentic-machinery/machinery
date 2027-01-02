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
- `--mode workspace-write` takes author work. `--mode read-only` takes reading, advisory work and
  reviews of record, and uses the host relay below. Driving is refused in both modes, and advice or a
  review in a write run too (`gemini_api_role_refused`).
- The binding and key files exist only on the main host, so dispatch never places a Gemini run on a
  peer, whether `--provider` names it or the configured default endpoint does.
- The run's OpenCode config enables only the `google` provider and pins every agent (the summary
  and compaction calls included) to Neon. A checkout that carries OpenCode config is refused.
- Saved OpenCode logins do not apply to the run, and it passes a fixed session title, so OpenCode
  makes no automatic title request outside the metered step usage. Subagents (OpenCode's `task`
  tool) are denied, because their usage never reaches the run's step events. The run pins the
  `build` agent, and spawn refuses it (`gemini_api_config_refused`) unless that agent's effective
  permissions (`opencode debug agent build`) still deny every subagent after any operator-level
  agent rule, matched with OpenCode's own wildcard rules. Spawn also refuses when `build` is
  configured as a subagent (`opencode run` would then fall back to the default agent) or renamed
  (the model turn would then resolve another agent by that name).
- Admission resolves OpenCode's effective config (`opencode debug config`) and refuses the run
  (`opencode_endpoint_config_conflict`) when an operator- or account-level setting changes the
  `google` provider block, such as another API key, base URL or header.

## Read-only runs: the host relay

A read-only run holds no key and cannot see the key file or the account binding that names it; it does not start when
either lies where the run could read it. Its OpenCode config names
`http://gemini-api.invalid/v1beta` and a placeholder key. The write boundary's egress proxy, a host
process outside the sandbox that serves this one run, answers that name
(`lu_machinery/dispatcher/gemini_api_relay.py`):

- It admits only streaming Neon requests. Any other model, method or path gets 403 and never leaves the host.
- It adds the selected account's key and sends the request to `generativelanguage.googleapis.com` over
  verified TLS. The run's own headers are dropped.
- It streams Google's answer back, with keep-alives while the model thinks.

The boundary receipt and the record's `write_boundary.gemini_api` hold request counts, HTTP statuses and
the `modelVersion` Google named in its answers, never a request, an answer or the key. The run fails when an
answer names no model (`gemini_api_unattested`) or one that is not Neon or a numbered revision of it
(`gemini_api_model_mismatch`), and when Google gave no complete answer. An answer that broke off reaches the
run without an end and is counted apart (`interrupted`).

## Reviews of record

The reviewer resolver offers `gemini-4-neon-high-api-a`, then `-b`, in its automatic choice only, and only when:

- Monitor's current `pools` row shows every AGY pool the review could use as spent: at least 99% used, or held by
  its plan. A pool that is only ahead of its even line has room and is used first. That covers every account this
  host is signed in to. An unhealthy or rate-limited AGY route, an unknown or old reading, a week that has reset and a
  dollar estimate are not a spent pool, and an old snapshot does not prove a plan's hold;
- the account has enough known credit for a read-only reserve plus the USD 5 floor;
- the change's repository is public, and the change does not touch this route's own code.

Once offered, these seats stand in for the AGY Neon seats. The substitution note names the account that pays,
and the published verdict says `Reviewer route: opencode`. A worker on another server starts such a review
through the review relay, which refuses any account but the one main's resolver chooses at that moment. A review
that has started never changes its route. A caller that names a seat or brings its own ladder, and the council,
never get these seats.

The recorder accepts the verdict only with what the write boundary recorded: a passed canary and the relay's
proof that Google served Neon for every answer. Without it the verdict is refused as unattested. For a Ukrainian
review the boundary also keeps each Sources call and its answer, as it does for Claude. The
[review contract canary](write-worker-boundary.md#review-contract-canary) does not run this route.

## Private binding

Keys stay in the host's private secret files. The dispatcher checks the selected account's key file
at admission and spawn, and hands a write run's OpenCode only a `{file:...}` reference to it in the run's
config, which OpenCode substitutes when it loads the config. No key is in the run's environment, which
OpenCode's shell tool and every command it runs inherit; the dispatcher also drops every Google or
DeepSeek key variable from that run. The key never appears on a command line, in a task record or in
a refusal. A write run's agent can still read the key file on purpose, as it can any file of the same user;
a read-only run's cannot.

The private `gemini_api_accounts.json` sits in the user's learn-ukrainian config directory beside
`codex_accounts.json`, owner-only (mode 600). `LU_GEMINI_API_ACCOUNTS_FILE` overrides its location.

```json
{"schema_version": 1, "accounts": {
  "a": {"key_file": "<absolute path to the account a key file>", "budget_usd": 100,
        "observed_at": "YYYY-MM-DDTHH:MM:SSZ", "valid_until": "YYYY-MM-DD"},
  "b": {"key_file": "<absolute path to the account b key file>", "budget_usd": 100,
        "observed_at": "YYYY-MM-DDTHH:MM:SSZ", "valid_until": "YYYY-MM-DD"}
}}
```

- `key_file`: an owner-only file in the private secret folder holding one raw key. Its path may not
  contain a quote, backslash or brace.
- `budget_usd`: the credit left as the account's Billing page in Google AI Studio showed it at
  `observed_at`.
- `observed_at`: the exact UTC instant of that Billing reading, with a `Z` or offset. Dispatch spend
  counts against `budget_usd` from this instant.
- `valid_until`: the last day before the earliest grant included in `budget_usd` expires. Each
  monthly grant is valid for 12 months. After this day the row reads unknown and the endpoint
  refuses, because part of the credit may have lapsed.

Each time a month's credit is claimed, or a grant is near expiry, re-baseline the entry: wait until
no run on that endpoint is live, read Billing, then set `observed_at` to the time of the reading,
`budget_usd` to the credit left that Billing shows, and `valid_until` to the new earliest expiry.
A run that started before `observed_at` and settled after it (or is still live, however long
ago its record was written) straddles the reading and keeps the estimate unknown. Google applies spend to Billing with some delay, so read it
some minutes after the last run settled.

An account without an entry, or with an unreadable or loose key file, refuses with
`opencode_endpoint_no_access`.

## Meter

`/api/state/routing-budget` serves `gemini_api_credit.a` and `gemini_api_credit.b`. Each row is an
estimate: `budget_usd` minus the priced token usage of that endpoint's runs started since `observed_at`. Prices
are Google's standard paid tier for Gemini 4 Neon (USD 3 per million input tokens, 0.15 cached and 15
output with thinking, price table 2026-12-10). The row reads `unknown` with no remaining credit
when the account is unbound (`binding_unavailable`), when any settled run lacks complete usage
(`incomplete_estimate`; Gemini API runs launch with `--print-logs --log-level INFO` so
`opencode.parse` counts every `message=stream` attempt on stderr alongside stdout JSONL, treating
every attempt without non-zero `step_finish` tokens as unmeasured regardless of error label —
including HTTP 429/502, pre-header or mid-stream resets, in-stream 200 SSE error events, all-zero
`step_finish` maps, and unmatched `step_start` retries; only a clean `done` run with zero
unmeasured attempts and consistent stderr is complete, while a provider terminal failure with
`provider_terminal_failure: true`, `provider_terminal_status: failed`, no `kill_reason`, non-zero
`step_usage`, and a proven `{"unmeasured_requests": N}` count counts at its finished steps plus
`max(1, N)` worst-case unfinished requests from `model_catalog.yaml` and `model_prices.yaml` —
USD 4.128768 per unmeasured request for `gemini-4-neon`, 1,048,576 input at USD 3/M plus 65,536
output at USD 15/M; as an explicit time-bounded exception for records finished strictly before
`2027-01-02T12:00Z` without `unmeasured_requests`, a retained stdout log with equal started and
finished non-zero steps and a single terminal HTTP 429 `APIError` counts with the ceiling of two
unfinished requests — USD 8.257536 for `gemini-4-neon` — because a request lost before its first
output leaves no trace in an old stdout log and the second ceiling, the USD 5 floor, and each new
run's reserve stand above what such a loss can cost; nothing finished at or after
`2027-01-02T12:00Z` may use that exception, and post-cutoff runs lacking `--print-logs` stderr
proof, `done` runs with any unmeasured attempt or inconsistent stderr, and any failed, rescued, or
killed run without priceable non-zero `step_usage` stay unpriced), or after `valid_until` (`credit_validity_ended`, rechecked when a cached snapshot is
served). A snapshot past the stale threshold serves no remaining credit. It never reads full.
Each live run without usage holds USD 8 for reading or USD 30 for writing, as configured by
`credit_estimates.reserve_usd` in `model_prices.yaml`. The hold reduces available credit until
settlement replaces it with priced usage. It adds nothing to reported spend.

Admission and spawn both refuse an endpoint whose estimate is unknown
(`opencode_endpoint_balance_unknown`) or would fall below USD 5 after reserving for the new run
(`opencode_endpoint_below_floor`). The spawn check counts its own reserve once. When the
credits run out the same key bills the paid balance, so the key alone never shows that credit is
available. The owner's per-project monthly spend cap stays the backstop; Google applies it with
about ten minutes' billing delay.

A crashed run that recorded no usage keeps the estimate `unknown`. Check the spend in Google AI
Studio, then re-baseline the entry as above.

## Spend order

Use Anthropic API credits first, then OpenAI API credits, then these Gemini credits, which last
longest. Choose this route when AGY Neon quota is low or by choice. Only the reviewer resolver selects it
automatically, as [above](#reviews-of-record).

## Daily limits of the voice models

`GET /api/provider-limits/v1` and the last section of `/subscriptions` show, for each account and watched voice
model, today's requests, the limit, what is left and when the day ends. The day is Google's: midnight to midnight in
America/Los_Angeles. Room that is left then is lost.

The snapshot collector reads Google Cloud Monitoring every 10 minutes and once at the start of a day. Google's meter
runs up to 150 seconds behind. A row is `unknown`, never zero, when its account could not be read, the reading is
older than 25 minutes or it belongs to yesterday. The stored answer is judged again each time it is served. A model without use has no series in the meter, so zero is shown
only after a complete answer. One request can count against several limits, each with its own series; the highest
series is the number shown.

The access lies outside the repository. Set both variables for the Monitor service, with absolute paths:

| Variable | File |
| --- | --- |
| `LU_PROVIDER_LIMITS_KEY_FILE` | The JSON key of a service account with the role Monitoring Viewer on every project |
| `LU_PROVIDER_LIMITS_PROJECTS_FILE` | `{"a": "<project of account a>", "b": "<project of account b>"}` |

Both files belong to the user of the service and are owner-only (mode 600). The service signs its own requests with
the key; it needs no other Google package. Without the variables every row says `not_configured`. A file that is
missing, loose or not in this form gives `access_unreadable`, and a refused or incomplete answer gives `provider_error`.

`lu_machinery/config/provider_limits.yaml` holds the watched models, their limits and the date a person read each limit
on Google's page. Google may change a limit without notice: read the page again and change both values. A model needs
its name in the meter as well, which is shorter for preview models. No two models may share a name. After a change of a
meter name the row is `unknown` until the next reading, within about a minute. A wrong meter name shows zero use, so
compare a new row with Google's page after the first recording.

Three hours before the day ends, `claude-cto` gets one notice when more than 20 percent of a model is left. The program
cannot see whether recordings wait. While none do, set `notice: {enabled: false}` in the
[runtime override](runtime-config-layer.md); it applies at the next reading.
