# Allowance pacing v2

The [decision on #3103](https://github.com/agentic-machinery/machinery/issues/3103#issuecomment-7904077626)
supersedes #1936 and the former coding floor. Each pool should reach its protected balance at reset.
Keep running work safe from quota failures, preserve the CTO seat and give curriculum work priority.
Do not drain a second pool silently when one runs short.

## Reading a decision

The dispatcher records `admission.pacing` beside the task's `status`, `usage` and `finished_at`.
For a retryable refusal, the refusal record names the requested task in `requested_task_id`.
A dry run returns `pacing` without creating a reservation. The existing `pool_shadow` concerns
funding selection. Use the pacing decision to evaluate the rollout.

```sh
jq '{status, usage, pacing: .admission.pacing, pacing_retries}' "$TASK_RECORD"
```

`mode` is the effective pool switch. `admit` says whether the request fit. A shadow hold may run,
so compare its reason with actual usage and termination. `tracked` means the ledger accounted for
a launch. Each window reports its meter time, target and reset (Unix seconds), protected balance,
outstanding work, free units, refill per hour, available tokens, cost bound, sample count, net debit
and projected seconds to exhaustion. A null projection means there was no measured positive burn.
A hold before a usable observation has a reason and no projections. Provider continuations and
format corrections have separate decisions in `pacing_retries`.

## Policy and accounting

The dispatcher uses the selected route after eligibility, review independence, account health,
placement and host checks. Fixed concurrency caps stay in force. A pin and a host override still
require headroom. An enforced hold returns the existing retryable subscription-capacity refusal.
Only an eligible job-kind row can select a different model. A single-model job waits for that seat.
The caller retains queued work. Standby work remains optional.

Monitor resolves `pool_pace.yaml` and the reset-bound DrainPlan once for the routing budget.
The default target is the meter reset. The existing `deplete_within_hours` target expires at the
configured point in the window. A bound plan can temporarily replace it. A stale or invalid plan
withholds admission. The dispatcher and account watch share the owner and CTO floor. The last day
protects the existing target balance. The public curriculum has access to a further share held back
from other dispatches. None of these shares authorizes spending the CTO reserve.

A subscription pays in percentage points on **both** its weekly and five-hour windows. With
`spend_down`, a measured plan-credit balance backs the final weekly dispatches once the generic
floor and uncertainty leave at most one maximum job bound. Explicit owner and CTO reserves
still apply while weekly allowance remains. Once it runs out, credits cover the job until renewal.
The five-hour gate stays active. Pinned API credits use their own cycle, amount and unit. Batch-only
credits do not fund dispatches. Unmetered routes have no inferred headroom or automatic paid fallback.

For each window, subtract protected balance, uncertainty and outstanding commitments from measured
remaining allowance. Divide the nonnegative remainder by time to target. Accrue at the lesser of the
previous and new rates, up to free balance and the burst cap. Start empty after startup, a reset,
an expired observation or an invalid reading. A near projected exhaustion holds new work. The
account-watch timer warns live jobs once per run on enforced pools. Distant exhaustion keeps the
bounded refill rate. No pacing action kills a job or changes the host limit.

The task store's private `allowance-pacing.v1` ledger holds the buckets, observations and reservations.
A single file lock covers reconciliation, checking all required windows, debiting and atomic replacement.
Provider and Monitor calls stay outside the lock. A coordinator prepays the configured number of
expected same-pool children at its estimate. A linked child transfers one share and pays the difference.
A cross-pool child reserves independently. A retry charges the existing run again. A five-minute TTL
triggers an identity and liveness check. Unknown liveness retains the reservation. Terminal publication
releases each claim once, including unused child shares. A settled charge stays outstanding until the
meter catches up. Proven pre-launch aborts return the debit.

The ledger samples quota history at dispatch and on existing account-watch ticks. It partitions
successive readings into disjoint intervals and allocates each change once by measured task tokens.
For a run crossing a sample boundary the estimate spreads its total over its duration. Reset crossings,
partial observations and overlapping jobs without final totals do not train the estimate. The model
uses nearest-rank p75 by pool, window, model and job kind with a configured floor, ceiling and cold
estimate. Completed attribution reconciles excess once. Named live token counts can grow the bound.
Unattributed work, including interactive use, motivates the uncertainty reserve. Token weighting is
an estimate of provider accounting. Never sum per-task start-to-finish pool deltas.

## Rollout and stop conditions

All entries in `pacing.modes` ship as `shadow`. Use the existing validated pool pace overlay to
set an individual pool to `enforce`. Reverting that entry to `shadow` disables the new gate on the
next dispatch. An enforced subscription still protects its credit extension. The numeric cold estimates,
burst sizes and uncertainty in this first slice are provisional. Validate them against real overlap,
resets, sparse workloads, credit renewal and missing readings before switching any pool.

1. Observe all pools for 48 hours. Compare holds with actual outcomes and projected exhaustion
   with meter history and limit failures.
2. With rollout authorization and no wrong hold or missed exhaustion, enforce `claude:a` and
   `claude:b` first. Reassess the other pools after another 24 hours.
3. On a wrong hold or a missed exhaustion, restore shadow for the affected pool and investigate
   before widening enforcement. Release and cutover are separate decisions.

The situation table in `pool_pace.yaml` assigns a detector, response, owner and test to each
case, including near and distant exhaustion. Only faults belong in the signal registry, such as a
limit kill, stale telemetry, single-model starvation, ledger failure or cost drift.
