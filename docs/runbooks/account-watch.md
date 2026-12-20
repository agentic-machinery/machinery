# Account Watch Runbook

`lu_machinery.fleet.account_watch` monitors every subscription pool in the routing budget and
starts prepared read-only work before weekly allowance expires. It runs every ten minutes from
`learn-ukrainian-quota-history.timer` right after `quota_history collect`, using cached Monitor
readings and local history only.

## Kill switch

Set `account_watch.enabled: false` in `pool_pace.yaml` (or its runtime override) to stop all
automatic starts on the next timer tick with no restart.

## Standby queue

```bash
.venv/bin/python -m lu_machinery.fleet.account_watch enqueue \
  --item-id audit-docs-01 --repo machinery --agent agy --model gemini-4-neon-high \
  --brief-path /path/to/brief.md --owner-coordinator claude-cto \
  --issue-ref agentic-machinery/machinery#2906 --max-duration-s 1200 \
  --expires-at 2026-12-20T00:00:00Z
.venv/bin/python -m lu_machinery.fleet.account_watch list --json
.venv/bin/python -m lu_machinery.fleet.account_watch remove --item-id audit-docs-01
.venv/bin/python -m lu_machinery.fleet.account_watch status --json
```

## Limits

- Warns `claude-cto` once at 48h (>=5% projected left).
- In the last 24h before a reset, starts pinned read-only jobs while more than 5% of the window would be left.
  In the last 2h only a job of at most 20 minutes may start, while more than 3% would be left. Nothing starts in
  the last 20 minutes. A job is passed over unless its own estimated use (1.5 points per hour, Codex 2) leaves
  more than that 5% or 3%. A reserve larger than 1% raises both limits by the difference.
- The pool that resets first is served first. Each pool has at most one automatic job at a time: the next can
  start once the last one's maximum duration plus 20 minutes has passed. A launch that was never confirmed holds
  the pool until the reset.
- Stops on `owner_reserve_pct`, `cto_reserve_pct`, `conserve: true`, stale/unknown/corrupt state,
  5h session >=85%, and the 1% floor. Paid credits stay refused unless `credit_auto_drain` sets
  `enabled: true`, `daily_usd_cap > 0`, and `owner_approval_ref`.

## Burn alerts

Both go only to `claude-cto` and name up to five tasks with the largest share of the pool's measured tokens in
the last hour. A private task appears as "private task". The numbers come from `measured_burn` in the pool's
routing-budget row, the same ones the Subscriptions page shows. A stale or unknown reading raises no alert.
The routing budget gives task names and lanes only to the trusted loopback; other callers, a phone included, see the
role, model and share.

| Alert | Fires when | Repeats |
| --- | --- | --- |
| Overspend | The last hour burned at least 2 pp/h and at least 1.5 times what the pool can sustain to its refill | Once per pool per UTC day while it lasts |
| Waste | The last hour burned nothing, no task is running on the pool, no limit above holds it, and using the rest before the refill needs at least 1 pp/h | Once per pool per refill; the 48h warning replaces it when both apply |

pp/h is percentage points of the weekly allowance per hour. The thresholds are constants in
`lu_machinery/fleet/account_watch.py`.
