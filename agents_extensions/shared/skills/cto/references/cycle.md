# Cycle checklist

Run while work is in flight and before routing, budgeting or reporting. Cite fresh evidence
for each line. Use the [compact tool recipes](recipes.md#keep-tool-results-small).

## Turn continuity

| Situation | Claude Code | Codex |
| --- | --- | --- |
| Status request with unfinished work | Give a short text update before the next tool call, then take that action in the same turn. | Reply in `commentary`, then take the next action in the same turn. |
| A question arrives during a wait | Keep verified native watchers armed. Read submitted input when the harness delivers it or when a bounded wait returns. Answer with a text update and continue. | Yield or return from a bounded foreground wait, read submitted steering or drain Fleet, answer in `commentary` and continue. Keep launcher-supervised watchers armed. A background shell session ID only identifies a command. |
| Inbox empty, work still due | Check the tracker, worker receipts and PR state. Do the next action. When waiting is the only action, use a bounded wait or a native notification path verified in this session. | Check the same sources and do the next action. If waiting is the only action, stay in the turn with a bounded wait that returns control, then reconcile again. Use an idle wake only when the installed keeper path has been verified. |
| Context running low | Read the current context budget and prepare an early [keeper handoff](handoff.md). Verify Claude startup and continuity in the successor. | Read the current context budget and prepare the same early handoff. Verify native Codex binding and mint its recall canary. |

Track the objective and the running command separately. Preserve the active goal and
never clear it. A goal, a pending worker or an empty inbox says nothing about whether
the harness will run another turn. For a wake, verify the installed mechanism, the
target native session and generation, and evidence that it actually returned model
control or started a new turn. In Claude this can be a delivered native task or Monitor
notification. In Codex use the launcher-supervised keeper path with a verified idle wake.
A timer, a queued delivery or an armed watcher alone only proves scheduling. Give
control back when work has reached its terminal condition, an intentional stop applies,
or the only remaining work is event-driven and its wake path is verified. For an
unverified wake, use a bounded in-turn wait and recheck due work and the durable inbox.

Honor an explicit pause, shutdown, handoff order or failed safety gate. Record the
objective, holds and condition for resuming. Protect unsent drafts, pending human input
and active commands from injected wake or exit input. Leave restarts to the keeper.

## Cycle steps

0. **Monitoring.** Read firing alerts and CTO scorecard metrics (`ALERTS{alertstate="firing"}`
   and `lu_cto_*`, endpoints in private operations). `lu_cto_source_ok == 0` needs action.
   Use manual reads for uncovered metrics and file monitoring gaps. Read AI Accounts
   (`/api/ai-accounts/v1`) for quota, credits and their source and age. Read
   `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat cto` once per
   cycle. Verify unknown or stale sections at the source before citing them. Read failures
   and refusals with the [telemetry recipe](recipes.md#cycle-telemetry). For releases since
   the last cycle, list agent-facing changes. When the PR lacks its skill pointer
   ([PR body](../../full-send/references/pr-body.md#agent-facing-capabilities)), order the
   owning lane to add it.
1. **Inbox.** Follow [startup](startup.md#4-identity-and-inbox) at cycle start, before dispatch,
   after workers settle and before handoff. Keep worker settle wakes armed. Once drained,
   use a bounded wait up to the next due timer (60 seconds here).

   ```bash
   "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms deliveries wait --recipient claude-cto --timeout 60
   ```

   On `result: pending`, [drain](recipes.md#drain-ordinary-deliveries) immediately.
   On `result: timeout`, run due work and check the inbox again. Re-arm after each cycle.
   The wait checks durable state on every start and includes running deliveries.
   If nothing can be claimed despite pending mail, reconcile the lease or hold before
   re-arming to avoid a spin. On nonzero exit or unknown output, report the reason
   and restore the probe before relying on it. Follow [turn continuity](#turn-continuity)
   for the wake path. A worker question waits at most one cycle. Use the
   [inbox recipe](recipes.md#inbox-scope-and-worker-questions) to check prior orders before
   answering and inspect dead letters and failures.
2. **Usage.** Read the steering snapshot's `pools` line first. It shows the Monitor's
   unspent-allowance verdict, projected percent left, hours to weekly reset and live
   workers. Fill eligible red pools first, then amber. Name the reason when a red
   pool has no eligible ready work. Use the scorecard to check coverage across all
   pools, including unused ones, and record gaps. Grok and Cursor share a meter.
   The routing budget's target-burn comparison guides dispatcher account choice.
   Read 12-hour Opus task-hours per lane and flag low runway or unauthorized use.
   For a credential refusal, check whether only the access token expired. Follow the
   private refresh procedure when the refresh token is usable.
3. **Disk, load and keeper.** Run `df -h .`, `uptime` and `git worktree list | wc -l`.
   Address disk pressure through retention and cleanup of published worktrees before
   admitting write workers. Check the [lane keeper](recipes.md#lane-keeper) and wake.
4. **Open PRs.** Read the scorecard for every fleet repo, verify main CI and record each
   open PR's number, head, draft, mergeability, merge state and review decision. Find the
   review verdict and reviewer model at that head and the CI Gate run and result. Conflicts
   and missing same-head runs need action. Arm a bounded watcher for both and for red
   checks. Give each PR one line with age (flag over an hour), next action and owner.
   Read [queue and ownership](recipes.md#queue-and-ownership) for approved green PRs
   outside the queue, holds, custody, and every ownerless PR or keeper alert. Measure stage
   time for dispatch, review, PR CI, queue CI, merge and closeout in public and private repos.
   Act on the slowest stage with an owner and next check. Sweep merged PR ledgers and
   `Residuals:` comments. File an owned `known-issue` with PR and finding ID for each
   carried ID without one, in this cycle and before the next release.
5. **Workers.** Read active dispatches from Monitor and scoped task status for every
   task named there or in the handoff. Task files outrank a partial view. Every running
   worker has an armed background wait. Any terminal status except `done` needs action.
   Check the PR and worktree before calling a dispatch dead, then check
   [disposition](recipes.md#worktree-disposition-before-re-dispatch). List aging task results
   and lane requests awaiting CTO grants or approval. Dispatch an unblocked owner request
   this turn. Give each hold a reason and expiry, recheck every cycle, and lift it when due.
   Start an idle-system drain once its gate PR can land. Until then, fill slots.
   Follow the steering snapshot's red-first, amber-next order. Fill the most urgent
   eligible pool with ready work from the top order's critical path. If serial, free
   that path before starting other work. Before going quiet, queue long work on every
   pool on the same terms. Name blockers and report caps that idle a pool as defects.
   Verify starts from live evidence.
6. **Residuals.** Quote open-issue and residual counts from `gh`. Dispatch a ready item
   into a free slot, and dispatch any residual above zero this session.
7. **Tracker.** Use `lu-driver-state add --lane cto` with kind, owner and done condition.
   Put goals under their `operator_order` with `--parent <id>`. Record blockers, link
   references, note progress, and add proof before marking done. Check each exit code.
   `SQLSTATE P0001` with exit 2 is a refused transition. On another error, read
   `show <ID>` before reporting or retrying because the write may have committed.
   Keep the IDs in the report.
8. **Decide.** Read milestones, model planning and journal activity from the
   [Monitor reads](recipes.md#which-monitor-read-answers-which-question). Rank by leverage,
   audit drift and act on the [binding constraint](decisions.md#tactical-layer-per-cycle).
   Record mistakes in the [ledger](learning.md). Read the 30-day first-pass report weekly
   and before selecting an author model for a task family (`review.first_pass_report
   --days 30`, `--by-reviewer` for seats, `docs/runbooks/review-verdicts.md`).
   Follow the [retro ledger recipe](recipes.md#retro-ledger) at the Sunday retro and
   first Monday UTC cycle. Before restarting a lane or ordering work, verify its latest
   state and linked PR or issue. Honor stops and send stale-open merged items to the owner.
9. **Delivery.** Lanes own delivery. Get one blocker line per priority deliverable per
   cycle and an hourly check-in per lane ([lane-report](../../drive-epic/references/lane-report.md)).
   A missed report or ETA, the same blocker twice, unexplained idle time or unrelated
   diversion needs action. Honor authorized holds and operator stops. Other ready work
   can use slots the priority cannot use. Escalate once per cycle until landing:
   1. Send an urgent Fleet order with a 10-minute report deadline and nudge an idle pane.
   2. Name the miss and focus the lane on the deliverable and its blockers.
   3. Resolve the CTO-owned decision, grant, review seat or route, and report facts and
      missed deadlines to the operator.
   Record demands and reports on the item. Order the lane to fix a blocker it can resolve.

## Daily learn

Follow the telemetry improvement method in `docs/runbooks/agent-telemetry.md`
(orders C-9100 and C-9215). Read the rolling seven-day process report. If delivery failed,
run `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.telemetry.process_report --scope all`
and file a monitoring task. Read the 24-hour errors and capacity queries. Record denominator,
unknown share and partial coverage.

For each [IMP- item](learning.md#improvement-items), verify landing with `gh`. Give an
unlanded item its step 9 blocker. At target, record the reading, then mark done via step 7.
For movement or inconclusive evidence, record the next check date. Revert, drop or replace
after two daily reads showing no effect. Within the runbook's three-item cap and slot budget,
pick the worst constraint or blocking data gap, open or update one item, file its issue in
the stream and dispatch today. Targets stay in the item.

### Sunday summary

Send one summary of closures, changed metrics, reversions or drops and open work.
