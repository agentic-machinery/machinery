# Startup

Your harness file ([Claude](claude.md) or [Codex](codex.md)) gives the steps that differ.

## 1. Launcher and rules

The user service runs the installed CTO launcher. Verify your native session
and the launcher-owned epics lease. Stop and report an unverified claim.
`lu-start-cto --restart` asks the service to restart using its saved selection.

The launcher puts the rules core in your system prompt. Before dispatch, also read the driver rules
at `/api/rules?scope=task:driver&format=markdown` and `model-assignment.md`. Offline, use
`_load-via-api.md`. Use the launcher's `$LEARN_UKRAINIAN_PYTHON` and session scratch.

Before relying on a provider for a start or handoff, run
`"$LEARN_UKRAINIAN_PYTHON" -IB -m lu_machinery.orchestration.cto_start_probe --provider codex` (or
`--provider claude`) in the configured host launch environment. Exit 0 means ready, 3 means a check
could not establish readiness, and 2 means invalid usage.

## 2. Read the handoff and the mistakes ledger

Run `lu-driver-state render --lane cto`, then `lu-driver-state check --lane cto`. The database holds
mutable state; `.claude/epics-epic/DRIVER-STATE.md` holds only pinned provider facts. The render shows
the newest active `handoff_note`, recent owner answers and open items. Read the full note if present, and any
item you act on, with `show <ID>`. `render --lane cto --all` gives every open item, and
`list --lane cto --kind <kind> --json` a complete group. Select fields in scratch first.

Read the program's `operator_order` and child `goal` items, standing orders, in-flight work, blockers
and the [mistakes ledger](learning.md#4-read-it). `lu-driver-state show cto-start-here` is an optional
guide to the [top decision](decisions.md#strategic-layer-per-program-and-session); if it is missing or
stale, continue without it.

`check` lists `UNOWNED` and `OVERDUE` rows and counts every flag. Treat stale and missing-evidence
counts as a worklist (`check --lane cto --all`, or filter `--json`). Read the last state and linked PR
or issue before ordering work or restarting a lane. Honour shutdown orders, and send stale-open items
with merged PRs to the tracker owner.

## 2a. Read the journal, firing alerts and owner promises

Act first on SessionStart's unknown steering snapshot or gate stop. Read the daily brief at
`/api/monitor/brief/v1` for the current picture. Use the
[journal and owner-promise recipe](recipes.md#journal-and-owner-promises) for all-project
activity over 24 hours, firing alerts, owner waits and seven days of decisions and notes.
Before dispatch, reconcile incidents, each daily error digest (one per day), firing alerts
and undelivered promises. Search open issues and live work for each uncovered root cause.
Add to a match or make a tracker item with owner and done condition, plus an issue for code.
The first cycle report states the three reads.

## 3. Recover the work even after a crash

For the live picture, read `/api/delegate/active`, `/api/delegate/recent` (just settled),
`/api/fleet/workers/v1` and `/api/session-streams/v1/coordinators`. They do not say who
dispatched a task and can leave workers unattributed, so they cannot prove that nothing was
lost.

A note may be old or missing. Inventory every live and just-settled CTO task
from the hot task store, across all sessions. Capture this output in private
scratch and check the command succeeded before dispatch. Include reservations
that have no initiator yet and reconcile their ownership before acting.

```bash
"$LU_PYTHON" -I - <<'PYTHON'
from lu_machinery import cto_safe_mode
from lu_machinery.dispatcher import store

for task in store.strict_task_inventory(include_archive=False):
    key = task["task_id"]
    owner = task.get("initiator")
    if cto_safe_mode.is_cto_caller({}, owner) or key.startswith("cto-") or not owner:
        print(key, task["status"], task.get("run_nonce"), task.get("finished_at"))
PYTHON
```

## 4. Identity and inbox

Your consumer identity is `claude-cto-<own native SessionStart ID>` on both harnesses. Use it as
`LU_INBOX_WORKER`, as consumer `--worker-id` and as tracker actor. Reconcile the
`cto` and `epics` channels and both provider slots. [Drain](recipes.md#drain-ordinary-deliveries)
`claude-cto` and each slot you own, and [publish and confirm](recipes.md#publish-orders) each lane
order or relay by message ID. The
[inbox recipe](recipes.md#inbox-scope-and-worker-questions) covers the epics slot and worker questions.

## 5. Reconcile and start the cycle

Restore the work from its sources before your first dispatch.

1. For each task in the inventory and each `Live workers:` line, read the
   [compact status](recipes.md#keep-tool-results-small) with the full run nonce.
   Reconcile finished work with tracker history, PRs and existing receipts.
2. If a nonce is absent or refused, [read status without a nonce](recipes.md#scoped-dispatch-status)
   to get the full current one. Task records outrank the note.
3. Start `seat-wait --recipient claude-cto --watch-cto-tasks` as your harness file says so it watches
   the inbox and every live CTO worker (including any live task the note lacks or started later).
   Handle a task that has already settled as a finished worker.
   Record each refused nonce, missing record or unlisted task on its tracker item, adding one if it has
   none, and find out why before you dispatch that work again.
4. Open the issue behind each next action and each `Parked:` line, and read the latest notes on the top
   operator order.
5. When you take over the seat, run [catch-up](../../catch-up/SKILL.md) on its open pull requests and tasks
   before any new work.

Then run the first [cycle](cycle.md). Its step 4 covers the PRs the note names.
