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

- Warns `claude-cto` once at 48h (>=5% projected left); starts at most one pinned read-only job per
  pool from 12h (>=2%, or >=1.5% for <=20m jobs in the final 2h); no starts in the last 20 minutes.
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
