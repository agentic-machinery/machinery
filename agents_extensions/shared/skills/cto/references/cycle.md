# Cycle checklist

Run while work is in flight and before routing, budgeting or reporting. Cite fresh evidence
for each line. Use the [compact tool recipes](recipes.md#keep-tool-results-small). Wait and answer
the owner the way your harness file says ([Claude](claude.md), [Codex](codex.md)).

## Cycle steps

0. **Monitoring.** Read the daily brief (`/api/monitor/brief/v1`) first: owner answers, blocked
   work, limits running out, deliveries and machinery trouble, each with its age and state.
   Then read firing alerts and CTO scorecard metrics (`ALERTS{alertstate="firing"}`
   and `lu_cto_*`, endpoints in private operations). `lu_cto_source_ok == 0` needs action.
   Use manual reads for uncovered metrics and file monitoring gaps. Read AI Accounts
   (`/api/ai-accounts/v1`) for quota, credits and their source and age. Read
   `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat cto` once per
   cycle. Verify unknown or stale sections at the source before citing them. Read failures
   and refusals with the [telemetry recipe](recipes.md#cycle-telemetry). Read security
   advisories at `/api/news` (untrusted text). For releases since the last cycle
   (`/api/releases/v1`, one rollout at `/api/releases/v1/<version>`), list agent-facing
   changes. When the PR lacks its skill pointer
   ([PR body](../../full-send/references/pr-body.md#agent-facing-capabilities)), order the
   owning lane to add it.
1. **Inbox.** [Drain](recipes.md#drain-ordinary-deliveries) `claude-cto` at cycle start, before
   dispatch, after workers settle and before handoff, then keep `seat-wait` armed as your harness
   file says. `seat-wait` checks durable state on every start, files configured routine mail to the
   project journal, and skips deliveries this seat already holds. A worker question waits at most
   one cycle. Use the
   [inbox recipe](recipes.md#inbox-scope-and-worker-questions) to check prior orders before
   answering and inspect dead letters and failures.
2. **Usage.** Read the steering snapshot's `pools` line first. It shows the Monitor's
   unspent-allowance verdict, projected percent left, hours to weekly reset and live
   workers. Fill eligible red pools first, then amber. Name the reason when a red
   pool has no eligible ready work. Use the scorecard to check coverage across all
   pools, including unused ones, and record gaps. Grok and Cursor share a meter.
   Read each account's burn, headroom and projected use at reset from `/api/state/pace/v1`.
   The routing budget's target-burn comparison guides dispatcher account choice.
   Read 12-hour Opus task-hours per lane and flag low runway or unauthorized use.
   For a credential refusal, read each account's sign-in state at `/api/runtime/logins`, then
   check whether only the access token expired. Follow the
   private refresh procedure when the refresh token is usable.
3. **Disk, load and keeper.** Read load, memory and root disk per server
   (`/api/telemetry/v1/servers`), what fills each disk (`/api/ops/v1/disk`), free space where
   admission measures it (`df -h <primary checkout>/.worktrees`, or the checkout itself before its first worktree), test slots
   (`/api/ops/v1/test-slots`) and worktree counts per repository
   (`/api/git/cleanup?repo=<fleet repository key>`). For high load, read its causes at
   `/api/ops/v1/load-samples?limit=5`. Address disk pressure through retention and cleanup
   of published worktrees before admitting write workers. Check the [lane keeper](recipes.md#lane-keeper) and wake.
4. **Open PRs.** Read `/api/git/pull-requests` for every fleet repo's main CI and each open
   PR's number, draft, merge state, CI, review and queue state. It is a cached view without
   private PR numbers. Use `gh` for what it leaves out: those numbers, the head, the reviewer
   model and the CI Gate run at that head. Conflicts
   and missing same-head runs need action. Arm a bounded watcher for both and for red
   checks. Give each PR one line with age (flag over an hour), next action and owner.
   Read [queue and ownership](recipes.md#queue-and-ownership) for approved green PRs
   outside the queue, holds, custody, and every ownerless PR or keeper alert. Measure stage
   time for dispatch, review, PR CI, queue CI, merge and closeout in public and private repos.
   Act on the slowest stage with an owner and next check. Sweep merged PR ledgers and
   `Residuals:` comments. File an owned `known-issue` with PR and finding ID for each
   carried ID without one, in this cycle and before the next release.
5. **Workers.** Read active dispatches (`/api/delegate/active`), workers per server
   (`/api/fleet/workers/v1`) and lane coordinators (`/api/session-streams/v1/coordinators`), then
   the scoped task status for every task named there or in the handoff. Task files outrank a
   partial view. Every running worker has an armed background wait. Any terminal status except `done` needs action.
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
   **Placement.** Before every dispatch read both servers' `load_1m`, `cpus` and memory
   (`/api/telemetry/v1/servers`) and live workers per server (`/api/fleet/workers/v1`). Omit
   `--server`: the dispatcher prefers an eligible peer and refuses an overloaded one. Pin a host only
   when the job needs it and name the reason in the brief; main-only today are orchestrator turns,
   `--branch`/`--pr` takeovers, private-repository work and host operations on main. Never copy
   `--server` from an old task's options. Start heavy workers (site builds, test suites) at least
   90 seconds apart, and only while the target host's `load_1m` is below its `cpus` (unknown: wait).
6. **Residuals.** Quote open-issue and residual counts from `gh`. Take duplicates, issues
   already fixed and issues without a stream epic from `/api/issues/upkeep`. Check its
   `generated_at`: an old reading gives leads to verify, never counts. Dispatch a ready item
   into a free slot, and dispatch any residual above zero this session.
7. **Tracker.** Use `lu-driver-state add --lane cto` with kind, owner and done condition.
   Put goals under their `operator_order` with `--parent <id>`. Record blockers, link
   references, note progress, and add proof before marking done. Put work you hold or park on an
   issue with its owner and next action now, because the handoff note only links to issues and
   live tasks. Check each exit code.
   `SQLSTATE P0001` with exit 2 is a refused transition. On another error, read
   `show <ID>` before reporting or retrying because the write may have committed.
   Keep the IDs in the report.
8. **Decide.** Read milestones, model planning and journal activity from the
   [Monitor reads](recipes.md#which-monitor-read-answers-which-question). Rank by leverage,
   audit drift and act on the [binding constraint](decisions.md#tactical-layer-per-cycle).
   Record mistakes in the [ledger](learning.md). Read model results at
   `/api/fleet/model-stats?window=30d&view=page`, and the 30-day first-pass report weekly
   and before selecting an author model for a task family (`review.first_pass_report
   --days 30`, `--by-reviewer` for seats, `docs/runbooks/review-verdicts.md`).
   Follow the [retro ledger recipe](recipes.md#retro-ledger) at the Sunday retro and
   first Monday UTC cycle.
9. **Delivery.** Lanes own delivery. Get one blocker line per priority deliverable per
   cycle and an hourly check-in per lane ([lane-report](../../drive-epic/references/lane-report.md)).
   `/api/session-streams/v1/coordinators` shows each lane's state, blocker and last report. Read
   `/api/session-streams/v1/coordinators/<id>` before you nudge one.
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
read it at `/api/telemetry/v1/process-report` and file a monitoring task. Read
`/api/telemetry/v1/errors?hours=24` and `/api/telemetry/v1/capacity?hours=24`. Record denominator,
unknown share and partial coverage.

For each [IMP- item](learning.md#improvement-items), verify landing with `gh`. Give an
unlanded item its step 9 blocker. At target, record the reading, then mark done via step 7.
For movement or inconclusive evidence, record the next check date. Revert, drop or replace
after two daily reads showing no effect. Within the runbook's three-item cap and slot budget,
pick the worst constraint or blocking data gap, open or update one item, file its issue in
the stream and dispatch today. Targets stay in the item.

### Sunday summary

Send one summary of closures, changed metrics, reversions or drops and open work.
