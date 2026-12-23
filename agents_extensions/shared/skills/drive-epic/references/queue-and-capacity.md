# Queue, issue ownership, no idle lanes (drive-epic §2, §2-epic, §2a, §2b, §2c)

Read when picking the next action, disposing of the epic's open issues, or deciding whether a free lane may stay idle.

## §2. Pick the next unblocked action

Before you choose work, reconcile the latest operator directive with the issue, the frozen packet and the handoff, and apply
it over older conflicting stop text. A pause needs an explicit operator release; a newer
unrelated directive is not one. Record superseded instructions and unresolved conflicts.

Check the stream tail and handoff, the epic's open issues, the build and review queue, and Monitor's project, milestone
and PR views ([orient](orient.md)). Before any dispatch run `gh pr list --state all --search "<issue-nr>"`: an open issue is
not an unfixed one, and a PR missing from the cached `/api/git/pull-requests` proves nothing. `/api/issues/upkeep` adds leads on issues already fixed or duplicated (check `generated_at`).

**Friction report.** Each cycle, after checking the lane's work, send the CTO one Fleet Comms report that supersedes the
earlier one: the affected outcome, sanitized evidence, cause (known or unknown), waste only when measured, the working
path, the smallest correction, its owner and a falsifiable DoD. Never send one just to say NONE. Sensitive evidence stays in
private operational evidence.

## §2-epic. Epic issue ownership cycle

1. **Inventory** the epic's open issues by native stream membership, with their linked PRs. Quote the count; stale or
   incomplete coverage is unknown.
2. **Dispose of each one**: **in_flight** (task ID and head), **dispatch now** (routing card, capacity pick, explicit
   model) or a **named hold** with one §2c code. An open issue without a disposition is a driver failure.
3. While review or CI runs on unit N, dispatch the next ready child or record a §2c code in the same turn.
4. Re-read checks, and finish merge hygiene for any clean approved PR on the next live turn.

## §2a. No fabricated done

Never invent acceptance thresholds. A measured residual in the same mandate means not done, unless tools prove it
impossible or the operator accepted it on the issue. Quote the tool's residual count before "done" or handback; above
zero, dispatch the next work in this session. Never end on "when you want" or an "optional next" for it.

## §2b. Eggbot QA seat

UI QA, design review, UX review and retests go through the CTO's bot-gateway role, not the dispatcher: ask the CTO. Eggbot
is no review of record and never merges, and same-family Grok must not review an eggbot-authored PR
(`docs/runbooks/grok-bot-qa-observer.md`).

## §2c. No idle lanes

Idle paid lanes are a direct loss. A *free lane* is a healthy, budget-eligible seat with no live work; a *ready item* is
valuable, unblocked and has an integration path. **Precedence:** correctness and quality, safety and resource bounds,
dependency and critical path, then utilization, and a later one never overrides an earlier one.

1. **Waits are dispatch windows.** After any dispatch or review request, fill every free lane with a compatible ready item
   before holding. While review or CI runs on unit N, author N+1 only up to the WIP and resource cap; N regains priority
   when feedback returns.
2. **Authorized idle names one code:** `dependency_blocked | authoring_wip_cap | review_wip_cap | ci_capacity |
   worktree_wip_cap | disk_capacity | integration_wip_cap | human_decision | no_ready_work`. `dependency_blocked` names a real
   blocker. Silence is not a disposition.
3. **Keep a forecast of ready work.** An empty queue is a driver defect unless the epic is done or a code applies. Report
   banked follow-ups to the CTO.
4. **No busywork:** no placeholder agents, artificial splitting, premature PRs or work without an integration path.
5. **Disk wins every conflict.** Before fan-out read `/api/telemetry/v1/servers` and `/api/ops/v1/disk` for every server, and
   `df -h <primary checkout>/.worktrees` (the checkout itself before its first worktree), and first clear retained worktrees
   whose content is published.

At every settle, evaluate the ready items against the WIP limits, then dispatch or pass a code (unknown codes are
rejected). `driver_breadth_report --enforce` fails a missing or dishonest one.

```bash
.venv/bin/python -m lu_machinery.orchestration.dispatch_settle task --task-id <id> \
  --idle-snapshot-json <snap.json> [--dispatched | --disposition <code>]
.venv/bin/python -m lu_machinery.fleet.idle_settle evaluate \
  --snapshot-json <snap.json> --kind dispatch --task-id <id> [--dispatched | --disposition <code>]
.venv/bin/python -m lu_machinery.fleet.idle_settle report
.venv/bin/python -m lu_machinery.fleet.idle_settle admission --snapshot-json <snap.json>
```
