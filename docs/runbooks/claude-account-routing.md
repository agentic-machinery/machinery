# Claude account routing: near cap and drain plans

How automatic routing decides which Claude account (a or b) takes work, and how a
bound drain plan says "use this account up" or "this account is closed" (#2216).

## One near-cap value

A Claude plan allowance is `near_cap` at **99% used (1% remaining)**:
`credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT` and its complement
`credit_lane.SUBSCRIPTION_NEAR_CAP_REMAINING_PCT`. Every automatic Claude decision reads it
from there:

| Decision point | Code | Refuses the account when |
| --- | --- | --- |
| Reviewer resolver and review admission | `review/capacity.py` `review_capacity(..., lane="claude")`, `review_capacity_action` | at or below 1% remaining, or the pool is closed |
| Unpinned dispatch account pick | `dispatcher/pool_pace.py` `choose` on routing-budget `pools` | the pool verdict is `near_cap` (used up, closed, or at the CTO reserve) |
| Dispatch admission meter | `orchestration/dispatch_admission.py` `_meter_defer` | below 1% remaining (`near_cap`), at the CTO reserve (`cto_reserve`), or closed (`conserve`) |
| Ordinary new work | `orchestration/dispatch_admission.py` `_meter_line` on `dispatcher/pool_pace.py` `line` | more than one point ahead of its even line: the start [waits in the queue](placement.md#waiting-for-the-accounts-even-line) |
| Routing-budget pool verdict | `api/subscriptions.py` `pool_status` | the weekly window is used up, the plan closes the pool, or the CTO reserve is reached |
| Capacity class (`capacity_pick`, `capacity_verdict`) | `fleet/credit_lane.py` `_capacity_class` | at or below 1% remaining, closed, or at the CTO reserve |

Coding admission refuses strictly below 1% (operator decision 2026-11-23). The other
decision points treat exactly 1% as near cap, the `>= 99%` used rule.

The `near_cap_remaining_pct` value in `lu_machinery/config/credit_lanes.yaml` is the Codex
credit-period trigger. It applies only to the lanes that file configures and never sets a
Claude account's near cap. For a Codex subscription meter (`codex:a`, `codex:b`) whose weekly
plan allowance is at 0% or below 1%, dispatch admission (`dispatch_admission._meter_reading`)
admits the run when `credit_lane` verifies `credit_balance_present` with `allowlist_applies`
for an allowlisted model; any other credit state, an off-allowlist model, a recent rate limit,
or a conserved pool still defers.

When the native plan probe has no weekly reading, the Claude lane's displayed status falls
back to the dollar ledger (`state_router._status_from_burn`). That is a different meter. The
resolver, the account pick and admission do not read it.

## Drain plans

Monitor reads the drain plan file named by `CTO_CODEX_DRAIN_FILE`: one entry per pool id
(`claude:a`, `claude:b`, `codex:a`, ...). Bind each entry to the window it plans with the
Monitor's `weekly_resets_at` for that pool (`window_resets_at`; a difference up to
`CTO_DRAIN_RESET_TOLERANCE_S`, default 300 seconds, still binds).

Use account a up before its reset and close account b:

```json
{
  "claude:a": {"window_resets_at": "<claude:a weekly_resets_at>", "deadline": "<time before that reset>"},
  "claude:b": {"window_resets_at": "<claude:b weekly_resets_at>", "conserve": true}
}
```

- **Burn**. A `deadline` before reset moves the pool's target forward. A positive
  `pace_deficit_pct_per_hour` means the pool is behind that target. The largest
  deficit alone does not determine the next dispatch. Check
  [the routing view](#reading-the-routing-view) for the chosen account and the
  rule that decided it.
- **Early reset**: when the account is reset before its weekly anchor (the used share drops while
  `weekly_resets_at` stays), its `deadline` ends and the pool's own target applies again
  (`target_reason: reset`). To set a deadline for the new allowance, also set `after` to the time of
  that reset or later. `conserve` and `cto_reserve_pct` stay until you remove them or the window ends.
- **Reset by hand**: Monitor finds it in its readings. If it missed one, or saw it late, write the time
  into the account's entry: `"reset_at": "<time of the reset>"`. An entry may hold only that and
  `window_resets_at`. The even line, the target and the forecast then start at that time. Such an entry closes
  nothing: once its week is over it is ignored, and `plan_problem` reads `other_window` until you remove it. A Monitor older
  than this field reads the entry as `plan_invalid`, so write it only after the release.
- **Close**: `conserve: true` makes the pool's verdict `near_cap` with `pace_reason`
  `conserve` until its window resets. No automatic Claude work goes to it: the resolver
  excludes its Claude seats ("pool closed by its bound plan (conserve)"), the pick skips it,
  admission defers new dispatches on it (`subscription_meter_defer=conserve`), and the
  capacity class is `avoid`. Running tasks are not affected. A closure needs no `deadline`.
  Leave the deadline out, because a deadline in the past invalidates the entry and reopens the pool.
- **Reopen**: remove `conserve` from the entry. A closure also ends when the window it is
  bound to resets (the entry reads `plan_stale`).
- **Forecast**: `unspent_headroom` is the only forecast of a pool, and `text` says it in one sentence:
  the use of the last six hours at most, never from before the last reset, continued to the weekly
  reset or the plan's coming deadline. With less than an hour of readings it says so and has no number.
  The pages, the pace route and the limits list show this one.
- **Expired or invalid entry**: a deadline in the past, a malformed entry or a bad tolerance
  setting reads `target_reason: plan_invalid` (`spend_allowed` false). The pool keeps its
  own reset target; an invalid entry closes nothing. Refresh the file before its deadlines pass.
- **Alert**: while an entry reads `plan_stale` or `plan_invalid`, the
  `SubscriptionPoolDrainPlanStale` alert reaches the CTO inbox with the pool, the reason,
  the entry's bound window and the meter's reset. The input is the Monitor gauge
  `monitor_subscription_pool_target_reason`. The two moments come from
  `monitor_subscription_pool_plan_window_resets_timestamp_seconds` (a readable entry only)
  and `monitor_subscription_pool_meter_resets_timestamp_seconds`. For `plan_stale`, rebind
  the entry's `window_resets_at` to the meter's reset or remove the entry. For `plan_invalid`,
  fix or remove the entry, or fix `CTO_DRAIN_RESET_TOLERANCE_S` when every entry reads invalid.

## Reading the routing view

`GET /api/state/routing-budget`:

- `pools.<pool>`: `status`, `pace_reason` (`conserve`, `cto_reserve`, `behind_target`, ...),
  `target_reason` (`plan`, `plan_stale`, `plan_invalid`, `reset`) and `conserve`. `plan_problem`
  says why a plan does not steer the pool: `file_unreadable`, `entry_unreadable`, `deadline_passed`,
  `other_window` or `setting_invalid`.
  `plan_window_resets_at` is the window a readable plan entry is bound to (null without
  one); beside `weekly_resets_at` it shows a stale binding. The Subscriptions page's pool
  verdict names both for a `plan_stale` or `plan_invalid` entry.
- `credit_pools.<pool>`: each prepaid credit pool in `lu_machinery/config/pool_pace.yaml`
  with its `route` (the API-key dispatch label that spends it: `kk` for Claude a, `szb` for
  Claude b, `api` for Codex a; null for Codex b), `usage_usd` (the cycle's spend of that
  route's settled dispatches, priced from their token usage), `spend_lower_bound` (true
  when a run could not be priced, reported no usage, used Haiku, whose long-prompt price
  run totals cannot show, or may have consulted the Opus advisor, whose usage the task
  record does not keep), `balance`, `target_at` (the renewal) and `pace_reason`. The
  route is reported only: an unpinned dispatch never picks an API-key label, so paid runs
  stay pinned. `credit_expiring_unspent` means the measured burn is below the burn that
  spends the balance by the renewal, so credit will be lost at that pace
  (`monitor_credit_pool_pace_deficit_pct_per_hour` above 0). `unmeasured` lists what is
  missing (`balance`, `target`, or `burn` for an hour after a Monitor start or a renewal,
  and for as long as the spend is a lower bound, which holds for the Claude pools while
  advised runs are in the cycle).
- `preferred_claude_account`: the account an unpinned Claude dispatch takes now
  (`dispatcher.pool_pace.choose` on the served pools), or null.
- `preferred_claude_account_reason`: why. The account that resets first is used first. An account that is
  `too_fast` gives up that place to a sibling measured `ok` or `too_slow` that can take the work now.
  The reason names the first rule, in this order, that separates the chosen account from the next best:

  | Reason | The chosen account won because |
  | --- | --- |
  | `sibling_kept_for_reviews` | the other one is kept for reviews |
  | `default_ahead_of_line`, `sibling_ahead_of_line` | the default account, or another one, is ahead of its even line and new work would wait there |
  | `sibling_too_fast` | the other one would run out before its reset |
  | `full_speed_window` | it is in its last 24 hours, or 36 with a sibling to fall back on, with more than 5% left, and resets first among those |
  | `sibling_at_target` | the other one has 5% or less left |
  | `earliest_reset` | it resets first |
  | `largest_deficit` | the resets are equal and it is furthest behind its target |
  | `most_room` | that is equal too and it has more left |
  | `default_account`, `first_label` | everything is equal: the default account, else the first label |
  | `only_eligible` | no other account could take the work |

  `none_behind_pace`, `pace_unknown` and `no_paced_route` mean the
  dispatcher keeps its default account, and no account is named. Resets within one hour
  count as equal so `largest_deficit` breaks ties; when every eligible non-reserved sibling
  is `too_fast`, the least overspent sibling wins. Reviews (`for_review=True`) are never
  held by the even line. Optional per-account overrides (`account_pace_overrides.json` in
  the state root, or `$LU_ACCOUNT_PACE_OVERRIDES`) may specify an announced earlier reset
  (`announced_reset_at`, `announced_target_pct` reached two hours before it) and outside
  work (`outside_points`, `outside_until`, optional `outside_used_at_start` to shrink as usage
  rises); both are merged once into Monitor's served routing budget, expire automatically, and
  never open a paid route. `budget_stale` and
  `budget_malformed` mean the snapshot cannot be routed on; `default_account_refused` means
  the default account could not be resolved.
