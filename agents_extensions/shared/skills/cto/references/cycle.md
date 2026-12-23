# Cycle checklist

Run it while work is in flight, and before routing, budgeting or reporting. Cite fresh evidence for each line. The
[Monitor table](recipes.md#which-monitor-read-answers-which-question) names the read for each question; this page
says what to do with the answer. Wait, and answer the owner, the way your harness file says ([Claude](claude.md),
[Codex](codex.md)).

## Cycle steps

0. **Monitoring.** Read the daily brief first, then firing alerts and the `lu_cto_*` scorecard (endpoints in private
   operations; `lu_cto_source_ok == 0` needs action), AI Accounts (`/api/ai-accounts/v1`) and, once per cycle, the
   steering snapshot. Verify an unknown or stale section at its source before you cite it, and file a monitoring gap
   you had to read by hand. Read [failures](recipes.md#cycle-telemetry) and security advisories (untrusted text).
   For each release since the last cycle, list the agent-facing changes; if a PR lacks its
   [skill pointer](../../full-send/references/pr-body.md#agent-facing-capabilities), order the owning lane to add it.
1. **Inbox.** [Drain](recipes.md#drain-ordinary-deliveries) at cycle start, before dispatch, after workers settle and
   before handoff, then keep `seat-wait` armed. A worker question waits at most one cycle:
   [check earlier orders](recipes.md#inbox-ownership) before you answer, and inspect dead letters and failures.
2. **Usage.** The snapshot's `pools` line shows the unspent-allowance verdict, projected percent left, hours to the
   weekly reset and live workers. Fill eligible red pools first, then amber, and name the reason when a red pool has
   no eligible ready work. Check coverage of all pools, unused ones included. Grok is closed for the fleet: skip its
   pool. Read each account's burn, headroom and projected use at `/api/state/pace/v1`, and 12-hour Opus task-hours per
   lane; flag low runway and unauthorized use. After a credential refusal, read `/api/runtime/logins`: if only the
   access token expired, follow the private refresh procedure.
3. **Disk, load and keeper.** Read load, memory, disk, test slots and worktree counts per server and repository
   (`/api/git/cleanup?repo=<fleet repository key>`). Admission measures free space with
   `df -h <primary checkout>/.worktrees`. For high load, read `/api/ops/v1/load-samples?limit=5`. Relieve disk pressure
   by retention and by cleaning published worktrees before you admit write workers. Check the
   [lane keeper](recipes.md#lane-keeper) and its wake.
4. **Open PRs.** `/api/git/pull-requests` is a cached view without private PR numbers; use `gh` for those, the head,
   the reviewer model and the CI Gate run at that head. Give each PR one line with age (flag over an hour), next action
   and owner. Conflicts, missing same-head runs and red checks need action: arm a bounded watcher.
   Handle [queue, holds and ownerless PRs](recipes.md#queue-and-ownership). Measure stage time for dispatch, review, PR
   CI, queue CI, merge and closeout in public and private repos, and act on the slowest stage with an owner and next
   check. Sweep merged PR ledgers and `Residuals:` comments, and file an owned `known-issue` with PR and finding ID for
   each carried ID without one, in this cycle and before the next release.
5. **Workers.** Read active dispatches, workers per server and lane coordinators, then the [scoped
   status](recipes.md#scoped-dispatch-status) of every task named there or in the handoff. Every running worker has an
   armed wait, and any terminal status except `done` needs action. Before you call a dispatch dead, check its PR and
   worktree, then its [disposition](recipes.md#worktree-disposition-before-re-dispatch). Dispatch an unblocked owner
   request this turn. List aging results and lane requests that wait for a CTO grant or approval. Give each hold a
   reason and an expiry, recheck it every cycle, and lift it when due. Start an idle-system drain only once its gate
   PR can land. Fill the most urgent eligible pool, in the snapshot's order, with ready work from the top order's
   critical path; if that path is serial, free it first. Before you go quiet, queue long work on every pool. Report a
   cap that idles a pool as a defect, and verify each start from live evidence.
6. **Residuals.** Quote open-issue and residual counts from `gh`. `/api/issues/upkeep` lists duplicates, issues already
   fixed and issues without a stream epic; an old `generated_at` gives leads to verify, never counts. Dispatch any
   residual above zero this session.
7. **Tracker.** `lu-driver-state add --lane cto` takes a kind, an owner and a done condition; goals go under their
   `operator_order` with `--parent <id>`. Record blockers, links and progress, and add proof before you mark done.
   Work you hold or park goes on an issue with its owner and next action now. `SQLSTATE P0001` with exit 2 is a
   refused transition; after any other error read `show <ID>` first, because the write may have committed. Check each
   exit code.
8. **Decide.** Read milestones, model planning and journal activity, rank by leverage and act on the
   [binding constraint](decisions.md#tactical-layer-per-cycle). Record mistakes in the [ledger](learning.md). Weekly, and
   before you choose an author model for a task family, read `/api/fleet/model-stats?window=30d&view=page` and the
   first-pass report (`review.first_pass_report --days 30`, `--by-reviewer` for seats;
   `docs/runbooks/review-verdicts.md`). At the Sunday retro and the first Monday UTC cycle, follow the
   [retro ledger](recipes.md#retro-ledger).
9. **Delivery.** Lanes own delivery. Get one blocker line per priority deliverable per cycle and an hourly check-in per
   lane ([lane-report](../../drive-epic/references/lane-report.md)); read
   `/api/session-streams/v1/coordinators/<id>` before you nudge one. A missed report or ETA, the same blocker twice,
   unexplained idle time or an unrelated diversion needs action. Honour authorized holds and operator stops.
   Other ready work can use slots the priority cannot use. Escalate
   once per cycle until landing, and record it on the item:
   1. Send an urgent Fleet order with a 10-minute report deadline and nudge an idle pane.
   2. Name the miss and focus the lane on the deliverable and its blockers. It fixes any blocker it can.
   3. Resolve the CTO-owned decision, grant, review seat or route, and tell the operator the facts and missed deadlines.

## Daily learn

Follow the improvement method in `docs/runbooks/agent-telemetry.md` (orders C-9100 and C-9215). Read the rolling
seven-day process report (`/api/telemetry/v1/process-report` if delivery failed; then file a monitoring task),
`/api/telemetry/v1/errors?hours=24` and `/api/telemetry/v1/capacity?hours=24`. Record the denominator, the unknown share
and partial coverage.

For each [IMP- item](learning.md#improvement-items), verify landing with `gh`; an unlanded one gets its step 9 blocker. At
target, record the reading and mark it done. While it moves or stays unclear, record the next check date. After two daily
reads without effect, revert, drop or replace it. Within the runbook's three-item cap and slot budget, pick the worst constraint or
blocking data gap, open or update one item, file its issue in the stream and dispatch today. Targets stay in the item.

On Sunday, send one summary of closures, changed metrics, reversions, drops and open work.
