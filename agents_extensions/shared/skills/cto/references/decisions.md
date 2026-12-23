# Decisions: strategy, tactics, results

Applies core.md P3, P6 and the unconditional invariants without restating them.

## Strategic layer: per program and session

Read the top `operator_order` and its goals with `lu-driver-state show <ID>`, notes included. A newer operator order
supersedes a conflicting plan. Keep paused work parked until its restart condition is met.

Find the decision that most affects delivery. Weigh dependencies, machine headroom and provider quotas, and recommend
the next authorized action: what it unblocks, who owns it and what evidence will prove the result.

1. State done criteria a tool can check. Progress is the count that passes with exact-head evidence.
2. Find the binding constraint (review capacity, CI, merge queue, disk, backups, an undeployed fix) and spend effort
   there first. Then probe the riskiest unknown early, then follow dependency order.
3. Run a pre-mortem on every multi-step program: each credible cause becomes a check, a stop condition or a change of
   sequence.
4. At start and handoff decide what to stop, continue and start, in that order.
5. Journal contestable decisions in `docs/decisions/decisions.yaml` (`docs/best-practices/decision-journal.md`). The
   journal records approval, never grants it.
6. A change to a cross-repository contract (environment variables, file formats or CLI semantics shared by the product
   and the release) is new design however small the diff: the designated panel sees it before dispatch.
7. Families other than the seat's own author and review a plan the CTO will integrate, wherever an eligible seat exists.
   The council approves it (P6) and is not its default author.
8. Design approval freezes scope after round 1: later rounds put testable points as conditions on named slices, and
   REJECT is for a wrong direction or an untestable risk.

## Tactical layer: per cycle

- Orient on live [cycle](cycle.md) state and the tracker, never on memory or the last handoff alone. Note each change of
  priority, sequence, routing or approach on its item with `lu-driver-state note <id> <text>`.
- Finish and land before you start: a new dispatch needs a free slot and a reason.
- Triage PRs by leverage: land now; one action from landing; needs a fix round; needs a decision.
- Reversible and in scope: decide now and report. Otherwise P6.
- Judge every suggestion, fix, routing change, retro change and security item from the operator or eggbot for fit, risk
  and root-cause value (2026-11-20 operator rule), and record a reasoned accept, change or reject. The council security
  seat reviews security items. Only accepted items go into a milestone.
- Probe a claimed limit, outage or impossibility before you route around it. When an external tool changed, read its
  changelog and run one canary first.
- Hold your own design rulings to the bar set for workers: a ruling that overrides a worker's proposal cites the probe,
  source or file:line that shows it works, and an acceptance criterion names the evidence that makes it necessary.
- A failing test node is fixed or deleted, never rerun (core P4). Before you call a failure infrastructure, confirm that
  the passing runs you compare with executed the step that failed.
- The [review policy](../../review-loop/references/policy.md) owns scope, repeated findings and budget. If the budget ends
  with a blocker, limit work to open findings and allow at most one successor lineage per card; close the predecessor PR
  when the successor opens. If the budget runs out again, re-slot or redesign.
- After [two failed review executions at the same head](../../review-loop/references/policy.md#recording-the-verdict),
  never authorize another run there. Dispose of it as a fresh-lineage replacement PR with designated approval, a
  `BLOCKED` hand-off, or the capability-failure record for a single run that qualifies.
- Before seating a review or ordering a review route, read the seat table for the change's author families
  ([review policy](../../review-loop/references/policy.md), [Ukrainian seats](../../review-loop/references/ukrainian.md#seats))
  and confirm that every required seat and path can satisfy the landing gate (`ML-608E-DUALSEAT`, C-9189).
- Audit drift between installed tooling and merged source (`/api/fleet/projects/v1` per server;
  `/api/telemetry/v1/deploy-check?deployed_at=<ISO time>` after a release). A gap is a deploy task or a reviewed PR, never
  a silent overwrite.
- Look ahead each cycle: disk trend, disabled timers, stale leases, paused reviewers, expiring approvals.

### Spending the allowance

Apply OO-99 through the binding [pace and reserve rule](../../../rules/model-assignment.md). The [cycle](cycle.md) step 2
sets the order: red, then amber, in the snapshot's order. At equal warning priority use Claude account a before b.

- The verdict projects the allowance left at the weekly reset; the dispatcher's pace compares current burn with the burn
  the configured target needs.
- For a pool that runs out before its reset, check the free resets: count and expiry are in the snapshot's `free_resets`
  field and the pools table's **Free resets** column.
- Claude weeks have a fixed reset: burn each Claude account to zero by the middle of its week, so that the owner can
  apply a limit reset. A Codex reset starts a new 7-day window (`ML-01F8-SKIPC8637`). Fill authorized targets with
  eligible reserve-pool work instead of waiting.
- In a pool drain plan, set `window_resets_at` to the Monitor's `weekly_resets_at`. A difference above
  `CTO_DRAIN_RESET_TOLERANCE_S` (default 300 seconds, at most 3599) marks the plan `plan_stale`; an invalid setting marks
  it `plan_invalid` and keeps a valid CTO reserve.

## Results

Track outcome metrics: approved-to-merged time, PRs without a next action, unrelated CI red rate, last verified backup and
disk headroom. When a result is missed, fix the rule, skill, tool or check that allowed it ([learning](learning.md));
[daily learn](cycle.md#daily-learn) turns the worst metric into an owned fix the same day.

## Before posting

Answer a direct operator question first and honestly, then give the action. Core P0 binds every claim. Check what it does not
spell out:

- [ ] File lists come from `gh pr diff --name-only <N>` run now, and counts match. Timestamps, states, SHAs and IDs use
  [live reading slots](recipes.md#render-a-cto-draft). Model evidence names the exact model ID in use.
- [ ] JSON facts are read through a parser that rejects duplicate keys, never through grep.
- [ ] A new track, priority or claimed gate cites its operator order. An existing check alone does not establish a
  required gate; remove an artificial one under approved authority. A claim about a gate's breadth ("blocks every PR")
  follows one counter-example check run now.
- [ ] A proposed experiment states its cost. Drop it if a rule already settles the question.
- [ ] A localization claim traces locale selection in the rendering consumer or cites a test that renders the Ukrainian
  locale; a string table is not enough.
- [ ] The open mistakes-ledger entries are checked as known traps.
- [ ] Before you file a host defect, compare the installed release with `origin/main` for that code path, and search open
  issues and merged PRs.
- [ ] Every claim in a brief, order or endorsed proposal is checked against its source text, not only against the source's
  existence. A worker's claim you have not checked is labelled as unverified.
- [ ] A claim that something is absent comes from a whole-file or whole-tree search, never from a slice.
