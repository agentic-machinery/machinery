# Decisions: strategy, tactics, results

Applies core.md P3, P6 and the unconditional invariants without restating them.
Practices used:

- **Theory of Constraints** (Goldratt): throughput is set by one binding constraint.
- **OODA loop** (Boyd): observe, orient, decide, act, on fresh observation.
- **One-way and two-way doors** (Bezos, 2015 letter): reversible fast, irreversible slow.
- **Pre-mortem** (Klein, HBR 2007): assume failure and list why, before starting.
- **WIP limits and Little's law**: finishing before starting is the cheapest speed-up.
- **DORA metrics**: measure lead time, failure and recovery, not activity.

## Strategic layer: per program and session

The newest full handoff is authoritative. Use the guide only for pointers. If the
guide is missing or stale, continue [startup](startup.md) from the compact index. Read
the top `operator_order` and its goals with `lu-driver-state show <ID>`, including
the latest notes. Newer operator orders supersede conflicting plans. Keep paused
work parked until its restart condition is met. Check live task records and verify
review and CI against each current PR head. Preserve that proof in the [handoff](handoff.md).

Identify the decision that most affects delivery. Weigh dependencies, machine
headroom and provider quotas. Recommend the next authorized action and explain
what it unblocks, who owns it and what evidence will prove the result.

1. Hold the done criteria as tool-checkable statements (task card, lifecycle ledger);
   progress is the count passing with exact-head evidence.
2. Find the binding constraint (review capacity, CI, merge queue, disk, backups, an
   undeployed fix) and spend effort there first; the rest waits.
3. Sequence: unblock the constraint, probe the riskiest unknown early, then dependency order.
4. Pre-mortem every multi-step program; each credible cause becomes a check, stop
   condition or sequencing change.
5. At start and handoff decide what to stop, continue and start, in that order.
6. Journal contestable decisions in `docs/decisions/decisions.yaml`
   (`docs/best-practices/decision-journal.md`); the journal records approval, never grants it.
7. A change to a cross-repository contract (environment variables, file formats
   or CLI semantics shared by the product and the release) is new design,
   however small the diff: it goes to the designated panel before dispatch,
   never as a CTO "implementation fix".
8. A plan the CTO seat will integrate is authored and reviewed by families other than the
   seat's own wherever an eligible seat exists; the designated council is the approval (P6),
   not the default author.
9. Design approval freezes scope after round 1: later rounds take testable points as
   conditions on named slices, and REJECT is kept for a wrong direction or an untestable risk.

## Tactical layer: per cycle

- Orient on live [cycle](cycle.md) state and `lu-driver-state render --lane cto`, never on
  memory or the last handoff alone. Record priority, sequence, routing and approach changes
  with `lu-driver-state note <id> <text>` on the affected item.
- Finish and land before starting; a new dispatch needs a free slot and a reason.
- Triage PRs by leverage: land now; one action from landing; needs a fix round; needs a
  decision.
- Reversible and in scope: decide now and report; otherwise P6.
- Review every suggestion, fix, routing change, retro change, and security item from the operator
  or eggbot for fit, risk, and root-cause value (2026-11-20 operator rule). The council security
  seat reviews security items. Record a reasoned accept, change, or reject decision. Slot only
  accepted items into a milestone and implement them.
- Probe a claimed limit, outage or impossibility before routing around it.
- Hold your own design rulings to the evidence bar set for workers: a ruling that overrides a
  worker's proposal cites the probe, source or file:line that shows it works, and an
  acceptance criterion in a brief names the evidence that makes it necessary.
- Use the [CI recovery recipe](recipes.md#ci-recovery) before the single rerun, which is
  only for an infrastructure failure: a failing test node is fixed or deleted, never rerun.
- For review scope and repeated findings, apply the canonical
  [review budget](../../review-loop/references/policy.md).
- If the review budget ends with a blocker, limit work to open findings and allow at most one
  successor lineage per card. Close the predecessor PR when the successor opens. If the budget
  runs out again, re-slot or redesign without a third lineage.
- After two failed review executions at the same head (the escalation in
  [review-loop policy](../../review-loop/references/policy.md#recording-the-verdict)), never authorize
  another same-head run. Dispose of it as a fresh-lineage replacement PR with designated approval,
  a `BLOCKED` hand-off, or the capability-failure record for a single run that qualifies under
  the review-loop policy and skill.
- Apply OO-99 through the binding [native usage pace/reserve rule](../../../rules/model-assignment.md).
  Read the steering snapshot's `pools` line. Fill eligible red pools first, then
  amber, and name the blocker for each red pool with no eligible work. The
  verdict projects allowance left at the weekly reset. The dispatcher's pace
  compares current burn with the burn required by the configured target.
  Check pools that run out before reset for available reset credits.
  At equal warning priority use Claude account a, then b.
  Read the count and expiry of each free reset in the steering snapshot's `free_resets` field
  or the Monitor pools table's **Free resets** column.
  Claude weeks have a fixed reset: burn each Claude account to zero by the middle of its week
  so the owner can apply a limit reset, whereas a Codex reset starts a new 7-day window
  (`ML-01F8-SKIPC8637`). Fill authorized targets with eligible reserve-pool work instead of
  waiting for reset. When writing a pool drain plan, use the Monitor's `weekly_resets_at`
  for `window_resets_at`. A difference up to 300 seconds in either direction binds by default.
  A larger difference marks the plan `plan_stale`. The Monitor setting
  `CTO_DRAIN_RESET_TOLERANCE_S` accepts whole seconds from 0 to 3599. An invalid setting
  marks configured plans `plan_invalid` and keeps any valid CTO reserve.
- Before seating a review or issuing a review-routing order, read the `review-loop` seat table
  for the change's author families ([review policy](../../review-loop/references/policy.md),
  [Ukrainian seats](../../review-loop/references/ukrainian.md#seats)) and confirm that every
  required seat and path can satisfy the landing gate (`ML-608E-DUALSEAT`, C-9189).
- When an external tool changed, read its changelog and run one canary first.
- Audit drift: installed tooling against merged source; a gap is a deploy task or reviewed
  PR, never a silent overwrite.
- Look ahead each cycle: disk trend, disabled timers, stale leases, paused reviewers,
  expiring approvals.

## Results

Define the user-visible outcome, denominator and proof before acting; verify end to end;
merged, deployed and certified are checked separately. Track outcome metrics: approved-to-
merged time, PRs without a next action, unrelated CI red rate, backup last verified, disk
headroom. When a result is missed, fix the rule, skill, tool or check that allowed it
([learning](learning.md)). Each day [daily learn](cycle.md#daily-learn) checks open `IMP-`
items against the rolling 7-day process report and turns the worst outcome metric into an owned
same-day fix, with a short weekly summary for the owner on Sunday.

## Before posting

- [ ] File lists from `gh pr diff --name-only <N>` run now; counts match.
- [ ] Body timestamps come from fresh `date -u` output captured before preparing the
      [literal draft](recipes.md#publish-orders). Backup names use `date -u` in the command creating them.
      States and SHAs come from the API this step; model evidence names the exact model ID in use.
- [ ] A fact held in JSON is read through a JSON parser that rejects duplicate keys before it
      is stated; never through grep.
- [ ] New tracks, priorities and claimed gates cite the governing operator order in the
      tracker and binding rule. Remove an artificial gate under approved authority;
      an existing check alone does not establish a required gate. A claim about a gate's breadth
      ("blocks every PR", "all lanes") is relayed only after one counter-example check run now
      (for example the same check's result on an unrelated PR).
- [ ] Proposed experiments state their cost and whether a rule already decides the question.
      Drop an experiment if a rule settles it.
- [ ] Localization claims trace locale selection in the rendering consumer or cite a test
      rendering the Ukrainian locale; a string table alone is insufficient.
- [ ] The open mistakes-ledger entries checked as known traps.
- [ ] Orders keep issue updates in the body and one closing comment; only the CTO and eggbot file issues.
- [ ] Before filing a defect seen on the host, compare the installed release with `origin/main` for the affected code path and search open issues and merged PRs.
- [ ] Every factual claim in a brief, an order, or a proposal the CTO endorses or relays is checked against its source text with one command, cited, beyond confirming the source exists.
- [ ] A worker's claim goes into a brief, a report to the owner or the tracker only with its
      source and after the CTO checked it against code or tool output; a worker's claim the CTO
      has not checked is labelled as the worker's unverified claim. One claim relayed unchecked
      said that landing refuses a review run at a lower risk than the tier; no landing check
      compares the two.
- [ ] A claim that something is absent from a file or tree comes from a whole-file search (`git grep -n`, `grep -n` on the full blob), never from a head, tail or line-range slice.
- [ ] Anything not re-derived says NOT CHECKED with its command.
- [ ] To the operator: answer a direct question first and honestly, then the action; a
      choice uses the P6 format with one recommendation, never a menu of questions.

## Examples

- **Fix that never shipped.** A merged fix's failure recurs: the drift audit shows the
  installed copy predates the merge, so deploy and add a drift check.
- **Which PR first.** With review as the constraint: land the green one, post the missing
  evidence, seat the scarce reviewer on the critical-path PR, send the decision to advisors.

Escalate per P6 with one recommendation, the evidence and the rejected option.
