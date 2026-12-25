# Quota history

An every-ten-minute, privacy-safe record of the weekly allowance for the ten quota slots (and the AGY Claude/GPT
five-hour windows for both AGY accounts), and a reader that reports where the observed used-percentage dropped or the reported reset timestamp moved, with the weekday. [Account Watch](account-watch.md) reads the samples; it has a timer of its own, because it starts workers and this unit may not.

Tracking: #11144 (stream #10844).

## What is recorded

One JSON line per series (slot and window) per run, always twelve lines per run: each slot's weekly window,
and the five-hour windows of `agy:claude_gpt` and `agy:claude_gpt:b`:

| Field | Meaning |
| --- | --- |
| `provider` | `codex`, `claude`, `grok`, `antigravity` or `agy` |
| `slot` | `codex`, `codex:a`, `codex:b`, `claude:a`, `claude:b`, `grok`, `antigravity`, `agy:gemini:b`, `agy:claude_gpt` or `agy:claude_gpt:b` (configured slot label, not an identity) |
| `window` | `weekly`; `agy:claude_gpt` and `agy:claude_gpt:b` also write `five_hour` |
| `observed_at` | UTC time the collector ran |
| `source_observed_at` | UTC time the provider data was fetched, or null |
| `used_percent` | 0–100 when `status` is `known`, otherwise null |
| `resets_at` | UTC reported reset timestamp, or null |
| `status` | `known`, `stale` or `unknown` |
| `reason` | fixed code when not `known`: `source_unavailable`, `row_missing`, `value_invalid`, `source_stale`, `not_fresh`, `source_time_invalid` |

Only these fields are written. Account identifiers, email addresses, tokens, credit balances and any other
nested field of the Monitor projection are dropped before writing and are never printed.

`claude:a` and `claude:b` store `used_percent` as `100 - left_pct`. A value is only `known` when all of
these hold; otherwise the row is an explicit `unknown` or `stale` and nothing is inferred or carried forward:

- The Monitor labels it fresh and reports `stale: false`. A missing or non-boolean flag is `not_fresh`.
- Its source time (`fetched_at` for agent rows and for `codex:a` / `codex:b`, `updated` for Claude account rows) is a valid
  timezone-aware timestamp that is not after the collector's observation (`source_time_invalid`), and no
  older than the snapshot's `diagnostics.stale_threshold_s` (`stale`, `source_stale`). When that
  threshold is missing or unusable, the Monitor's own 900-second bound applies, as it does in the Monitor.
- For agent rows (`codex`, `grok`, `antigravity`), the snapshot's own `diagnostics.data_age_s` is not past
  the threshold; past it the Monitor withdraws the snapshot's lane authority, and these rows are `stale`.
  Claude account rows and the Codex account rows (`codex:a`, `codex:b`) keep their own evidence, so a stored snapshot's age does not apply to them. The legacy `codex` slot is account a and still reads `agents.codex`.
  Because `data_age_s` is the oldest agent sample, one long-stale agent lane marks every agent row stale
  until that lane refreshes.
- `agy:claude_gpt` (AGY's Claude/GPT quota) reads the `AGY Claude/GPT` account row of the subscriptions snapshot
  the routing-budget `pools` view is built from (the collector asks for `?include_subscriptions=true`): its
  reading's `read_at` is the source time, a `fresh` reading is fresh and a `stale` one is `stale`. The `weekly`
  series reads the `weekly` window and the `five_hour` series the `session` window, each with its own reset; a
  window that is not `ok` is `value_invalid`. Like the account rows, it keeps its own evidence.
- The value is a finite number between 0 and 100. Booleans and numbers too large for a float are
  `value_invalid`.

A timestamp whose UTC value falls outside the years 1 to 9999 is invalid, never a crash. One hostile value
affects only its own slot; an unparseable Monitor document gives twelve `source_unavailable` rows.

## Where it is stored

`$LU_QUOTA_HISTORY_FILE` if set, otherwise `$XDG_STATE_HOME/learn-ukrainian/quota-history/samples.jsonl`
(default `~/.local/state/...`). Missing directories are created with mode 0700 and the file with mode 0600.
Writes are append-only, under an exclusive lock, in one write per run. Nothing truncates, rewrites or
prunes the file. Retention is an operator decision, not something the collector does.

Before writing, the collector walks from the home directory (or `/` for a path outside it) to the history
directory one component at a time and refuses any symlink. The history directory must be owned by the
user with no group or other permission bits; the file must be the user's own regular file with no group or
other bits. A symlink, FIFO, directory or other entry at the file name, or an existing path with wider
permissions, is refused (`collect` exits 1 with `unsafe history path refused; no rows written`) and
nothing is written or re-permissioned. Fix such a path by hand; the collector never runs `chmod`.

The collector reads the Monitor at `DELEGATE_MONITOR_API` (default: the loopback Monitor). It performs
one bounded HTTP GET of the existing `/api/state/routing-budget` projection (10-second timeout). It makes
no provider call, refreshes no quota and starts no service.

## Commands

```bash
.venv/bin/python -m lu_machinery.fleet.quota_history collect        # append one run (what the timer does)
.venv/bin/python -m lu_machinery.fleet.quota_history resets          # text report
.venv/bin/python -m lu_machinery.fleet.quota_history resets --json   # same report as JSON
```

Both commands accept `--file PATH`. `collect` prints only counts and fixed reason codes.

## Reading the report

`resets` reports two kinds of observed change between consecutive `known` samples of one slot:

- `used_drop`: the used percentage went down. The reset happened at some point between the two
  observations; its exact time is not known.
- `reset_timestamp_jump`: the reported reset timestamp changed. This is a change in what the provider
  reported, not a confirmed reset.

Each event carries the weekday of the observation (and, for jumps, of both reset timestamps). Duplicate
samples (same slot, source time and values) count once. Out-of-order lines are sorted into place. Malformed
lines are counted and skipped. Unknown and stale samples are never compared.

The report does not state a reset schedule. A history with no `known` samples says so explicitly and
certifies nothing. Do not read a weekday in the report as a guaranteed reset day; it is the weekday of an
observation that a change was seen.

## Install (after merge; idempotent)

The units are templates. Render `@REPO_ROOT@` to the deployed checkout path, install, reload and enable the
timer. Re-running these commands is safe.

Install the companion data-volume drop-in using the installer retained in the
learn-ukrainian product checkout before enabling the timer. Product deployment
templates and their installer are maintained there.

```bash
mkdir -p ~/.config/systemd/user
sed "s#@REPO_ROOT@#<deployed-checkout>#g" packaging/systemd/learn-ukrainian-quota-history.service > ~/.config/systemd/user/learn-ukrainian-quota-history.service
sed "s#@REPO_ROOT@#<deployed-checkout>#g" packaging/systemd/learn-ukrainian-quota-history.timer > ~/.config/systemd/user/learn-ukrainian-quota-history.timer
systemctl --user daemon-reload
systemctl --user enable --now learn-ukrainian-quota-history.timer
systemctl --user start learn-ukrainian-quota-history.service   # one immediate sample, optional
systemctl --user list-timers learn-ukrainian-quota-history.timer
```

Verify the rendered units without installing: `systemd-analyze verify <rendered-unit-paths>`.

## Limits

- A run during a Monitor outage writes twelve explicit `unknown` rows with `source_unavailable`. This is
  intentional: an outage is visible history, not a gap to fill.
- The first `known` sample of a slot is only a baseline. It never produces an event.
- The history is only as long as the timer has run. An empty or all-unknown history cannot establish
  calendar behaviour.
- Provider timestamps come from the Monitor. The collector checks that they are valid, not in the future
  and within the published threshold, but cannot prove the Monitor's clock is right.
- The reader counts a stored `known` record as malformed unless its value is valid and its source time is
  present and not after its observation.

## Claude usage probe ownership

The Monitor's account scheduler is the sole machinery reader for Claude
subscription usage. It probes each bound account once per scheduler interval
by running CodexBar with explicit OAuth source selection. The default interval
is 720 seconds, or five probes per account per hour. A failed probe does not
extend the last successful measurement's timestamp or its freshness bound.
The existing cooldown suppresses further probes of a rate-limited account for
one scheduler interval. No `Retry-After` propagation is implemented.

The general subscription scheduler and explicit fresh-refresh callers read the
same account-a sample for the legacy Claude lane. They do not issue another
Claude usage request. HTTP refresh requests cannot start another account pass
beside the running account scheduler. A fresh CLI read, or a local fallback
when the Monitor is unavailable, has no account sample and reports Claude
as unknown; retrying `--fresh` cannot start a Claude probe. Optional provider windows from a live
measurement stay in that existing sample; a restored sample has only its
validated session and weekly windows until the next measurement.

An external usage timer must consume the Monitor's readings or omit Claude
from its provider polling list. A five-minute independent timer adds twelve
probes per account per hour, making seventeen combined with the default
Monitor cadence, before manual refreshes or source fallback. The external
reader's removal is a separate operator action after the release is installed.

CodexBar's [Claude source documentation](https://github.com/steipete/CodexBar/blob/v0.84.0/docs/claude.md)
and its OAuth fetcher identify these usage routes:

| Source | Usage request |
| --- | --- |
| OAuth | `GET https://api.anthropic.com/api/oauth/usage?cedar_ember=1`; an inventory rejection can fall back to the same path without the query |
| Web | `GET https://claude.ai/api/organizations/{orgId}/usage?cedar_ember=1`, with the analogous inventory fallback |
| CLI | Claude Code's `/usage` command; its internal request count is not established by CodexBar's source |
| Linux Auto | Web, then OAuth, then CLI when the preceding source is unavailable or fails |

CodexBar's JSON error contains a code, message and kind, but does not expose
`Retry-After`. The machinery cooldown is not a claim that the provider accepts
five probes per hour. The provider's [general API rate-limit documentation](https://platform.claude.com/docs/en/api/rate-limits)
describes HTTP 429 and `retry-after`; it does not establish a numeric allowance
for the subscription OAuth usage endpoint. A stale sample after a 429 remains
unknown to admission, regardless of the last reported allowance.
