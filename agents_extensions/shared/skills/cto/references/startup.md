# Startup

Your harness file ([Claude](claude.md), [Codex](codex.md) or [Grok 5](grok.md)) gives the steps that differ.

## 1. Launcher and rules

Verify your native session and the launcher-owned epics lease; stop and report an unverified claim. The launcher puts
the rules core in your system prompt. Before dispatch, also read the driver rules at
`/api/rules?scope=task:driver&format=markdown` and `model-assignment.md` (offline: `_load-via-api.md`). Use the launcher's
`$LEARN_UKRAINIAN_PYTHON` and session scratch.

Before relying on a provider for a start or handoff, run
`"$LEARN_UKRAINIAN_PYTHON" -IB -m lu_machinery.orchestration.cto_start_probe --provider codex` (`--provider claude` or
`--provider grok`) in the configured host launch environment. Exit 0 is ready, 3 means a check could not establish
readiness, 2 is invalid usage.

## 2. Read the handoff and the mistakes ledger

Run `lu-driver-state render --lane cto`, then `lu-driver-state check --lane cto`. The database holds mutable state;
`.claude/epics-epic/DRIVER-STATE.md` holds only pinned provider facts. The render shows the newest active `handoff_note`,
recent owner answers and open items. Read the full note, and each item you act on, with `show <ID>`.
`render --lane cto --all` gives every open item, `list --lane cto --kind <kind> --json` a complete group.

Read the program's `operator_order` and child `goal` items, standing orders, in-flight work, blockers and the
[mistakes ledger](learning.md#4-read-it). `lu-driver-state show cto-start-here` is an optional guide to the
[top decision](decisions.md#strategic-layer-per-program-and-session).

`check` lists `UNOWNED` and `OVERDUE` rows and counts every flag: treat stale and missing-evidence counts as a worklist
(`check --lane cto --all`). Read the last state and the linked PR or issue before you order work or restart a lane. Honour
shutdown orders, and send stale-open items with merged PRs to the tracker owner.

## 2a. Read the journal, firing alerts and owner promises

Act first on SessionStart's unknown steering snapshot or gate stop. Read the daily brief at `/api/monitor/brief/v1`, then
follow the [journal and owner-promise recipe](recipes.md#journal-and-owner-promises). Before dispatch, reconcile incidents,
each daily error digest, firing alerts and undelivered promises. Search open issues and live work for each uncovered root
cause, then add to a match or make a tracker item with owner and done condition, plus an issue for code. The first cycle
report states the three reads.

## 3. Recover the work even after a crash

`/api/delegate/active`, `/api/delegate/recent`, `/api/fleet/workers/v1` and `/api/session-streams/v1/coordinators` show the
live picture but can leave workers unattributed, and a note may be old or missing. So inventory every live and just-settled
CTO task from the task store. Save the output in private scratch, check that the command succeeded, and reconcile the
ownership of reservations without an initiator before you dispatch.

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

Your consumer identity is `claude-cto-<own native SessionStart ID>` on every harness: use it as `LU_INBOX_WORKER`, as
`--worker-id` and as tracker actor. Reconcile the `cto` and `epics` channels and all provider slots.
[Drain](recipes.md#drain-ordinary-deliveries) `claude-cto` and each slot you own
([ownership and worker questions](recipes.md#inbox-ownership)), and [publish and confirm](recipes.md#publish-orders) each lane
order or relay by message ID.

## 5. Reconcile and start the cycle

Restore the work from its sources before your first dispatch.

1. Read the [status](recipes.md#scoped-dispatch-status) of each task in the inventory and each `Live workers:` line with its
   full run nonce, and reconcile finished work with tracker history, PRs and receipts. Task records outrank the note.
2. Start `seat-wait --recipient claude-cto --watch-cto-tasks` as your harness file says. It watches the inbox and every live
   CTO worker. Record each refused nonce, missing record or unlisted task on its tracker item, and find out why before you
   dispatch that work again.
3. Open the issue behind each next action and each `Parked:` line, and read the latest notes on the top operator order.
4. When you take over the seat, run [catch-up](../../catch-up/SKILL.md) on its open pull requests and tasks before any new
   work.

Then run the first [cycle](cycle.md). Its step 4 covers the PRs the note names.
