---
name: drive-epic
description: Drive one explicitly assigned epic or track through Fleet Comms. For the core fresh lesson-based build (#7994) see §0d.
effort: high
---

# Drive an epic lane

You drive **one epic or track lane** (`SESSION_EPIC` is set), not the whole fleet. You judge what is wrong, what is next,
which model and harness should do it, whether the artifact really worked and what remains. The worker you brief owns its
own chain to `MERGED` and closeout (rules core P1). Seat no-solo rules still bind. You are not a designated approver, and
not the reviewer of record for work you drove.

Lanes, caps, models and review seats are live data: `GET http://127.0.0.1:8765/api/rules`,
`lu_machinery/config/model_catalog.yaml` and `docs/best-practices/agent-activity-matrix.md` §2/§2b. Rules
core P0 (tool-backed claims), P1 (briefs) and P4 (who opens issues) bind every turn.

## Delivery and done

Rules core P3 says what is **not** done. Deliver through `full-send` (to MERGED and
closeout), `full-stop` (ready to merge) and `review-loop`, entered through `takeover` or `modernize` for inherited or old
work. You land a PR yourself only when no brief owns it, under `workflow.md` § Merge policy, which defines the gates and
every exception.

At each turn end and at session end:

- [ ] `/api/git/cleanup?repo=<fleet repository key>` read, `.venv/bin/python -m lu_machinery.hygiene.branch_sweep --json`
      reviewed and its proven-safe deletions applied (`--apply`), then `git fetch --prune`. Every `merge_closeout` residual
      and SKIPPED row has a decision: remove it safely, or record a verified reason to keep it. Never force removal.
- [ ] A settled task's worktree is gone (`worktree_disposition`). Remove a `retained` or `error` one only after its content
      is published:
      `.venv/bin/python -m lu_machinery.orchestration.worktree_claims remove <path> --owner-task-id <task> --reason <why>`.
- [ ] No lane issue has a merged PR and no disposition, or stays open as a running log.
- [ ] Every live worker has an armed wait, and no finished worker waits on the operator.

## The loop — run it every cycle

**Wait and inbox drain** (§0a, §4a, §5a, §8a). When waiting for mail or live workers on the main server,
run one `seat-wait` command with `--deliver`: it files and settles routine mail using the same
`fleet_communications.yaml` rules as the CTO seat, watches your workers, and returns real mail with its
body and fence token in the same wake (no second receive turn):

```bash
.venv/bin/python -I -m lu_machinery.fleet_comms seat-wait \
  --recipient "$SESSION_HANDOFF_AGENT" --worker-id "$SESSION_HANDOFF_AGENT" \
  --deliver --watch-initiator "$SESSION_HANDOFF_AGENT" --timeout 2700
```

(In a dispatched orchestrator turn, pass `--watch-parent "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"` instead of
`--watch-initiator`. For a single PR you own directly, wait with
`lu_machinery.orchestration.pr_wait` as [pr-watch](../full-send/references/pr-watch.md#waiting) describes.)

For an explicit step-boundary drain (or on a placed lead with `LU_FLEET_COMMS_RELAY`), the live loop
itself, never a detached worker, reads and applies every message marked `unread` or
`read-but-not-live-consumed`, then acks it:

```bash
.venv/bin/python -I -m lu_machinery.fleet_comms deliveries receive --recipient "$SESSION_HANDOFF_AGENT" --worker-id "$SESSION_HANDOFF_AGENT"
.venv/bin/python -I -m lu_machinery.fleet_comms deliveries ack <delivery-id> --worker-id "$SESSION_HANDOFF_AGENT" --fence-token <n>
```

Record every order, in-flight task (with its full run nonce), blocker, decision and next action as a tracker item
([handoff](references/handoff.md)).

1. **§0 Orient.** Run the commands in [orient](references/orient.md): cold-start board, lean orient, steering snapshot,
   Fleet plane status, stream membership, Monitor projects and milestones, GitHub issues and PRs, and your lane's tracker.
   The launcher holds your lease; never claim it.
2. **§0a Inbox drain.** A CTO demand (an URGENT order or blocker-report request) outranks all lane work. Answer within its
   deadline (default 10 minutes), one blocker line per named deliverable ([lane-report](references/lane-report.md)). Then
   work those deliverables and their blockers until they land or the CTO releases them; name the owner of a blocker you
   cannot fix, let other work fill only the slots they cannot use, and report on every change.
   When you take over a stream, next run [catch-up](../catch-up/SKILL.md) on its open pull requests and tasks, before any new
   work.
3. **§0c / §0d Epic-specific rules** for Hramatka (#4542) and the core fresh build (#7994):
   [epic-specific](references/epic-specific.md).
4. **§1 Topology and metrics** from [orient](references/orient.md); never hold fleet state in context.
5. **§2 Pick the next action and dispose of every open issue**: in flight, dispatched now, or on a named §2c hold
   ([queue-and-capacity](references/queue-and-capacity.md)).
6. **§3 Route** from live capacity, with a ROUTING_CARD_V1 before every implement dispatch and §3a outcome adequacy for
   substantive prompts ([routing-and-dispatch](references/routing-and-dispatch.md)).
7. **§4a Inbox drain**, then **§4 Dispatch** only with a green task card and preflight, explicit model, research metadata
   and `--owned-path`.
8. **§5 Settle.** Arm `seat-wait --deliver` (with `--watch-initiator` or `--watch-parent`) — or
   `.venv/bin/python -m lu_machinery.dispatch wait <task-id> --run-nonce <nonce>` (at least 540 s per window)
   when waiting on a single placed worker — in the dispatch turn. State a worker's status only after
   `.venv/bin/python -m lu_machinery.dispatch status <task-id>` this turn, and record task ID, full nonce,
   status and head in its tracker item. For several tasks, use one `dispatch status alpha:NONCE beta gamma:OTHER_NONCE`
   call. Append `:NONCE` to each ID whose run you want to check. Read every JSON line in order even on exit 2,
   which can mean a task was unanswered. For a worker that did not end `done` or stalled, read
   `/api/telemetry/v1/trace/<task-id>` first (`docs/runbooks/agent-telemetry.md`). An empty, partial or unknown telemetry
   answer never shows that nothing failed: then read the task record, failed-job logs or JUnit.
9. **§5a Inbox drain** after settle.
10. **§6 Review, §7 landing, §7a closeout, §7-rollout** run through the delivery skills; what a driver still needs is in
    [review-merge-cleanup](references/review-merge-cleanup.md).
11. **§8a Inbox drain**, then **§8 Handoff**: reconcile the tracker, add one `handoff_note`, keep `DRIVER-STATE.md` a pointer
    under 4 KB, preserve the Fleet receipt ([handoff](references/handoff.md)).

Brief a new multi-PR outcome as a [decision report](references/decision-report.md). Report to the CTO hourly, and every 30
minutes while an operator-priority outcome is open, in the [lane-report](references/lane-report.md) format. Seat-specific
adjustments are in [model-deltas](references/model-deltas.md). Only the CTO starts, limits and recovers dispatched stream turns
([orchestrator-turn](references/orchestrator-turn.md)).

## Escalate — do NOT decide these solo

Ask Opus 5.6 or GPT-6.3 Astra for critique and design input. Never resolve these from the loop; rules core P6 decides who
approves:

- an architecture, layout or process change, and a fragile fix whose right layer is unclear;
- a contested review verdict (author and reviewer disagree, or two reviewers split);
- a route that would trip `risk_quality_floor` in `model_catalog.yaml`, which binds you too;
- a repo-wide interruption of another lane (generated artifacts, linter or Python-version bumps, a cross-track
  architecture conflict);
- **operator only:** the §7-rollout rows that say so.

Passing gates is necessary, not sufficient: check that the real artifact renders or runs before you say "ready". This skill
gives no authority to flip the fleet-comms plane, self-merge a fleet-wide process change or review work you dispatched.
