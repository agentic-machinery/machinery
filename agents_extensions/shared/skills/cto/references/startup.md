# Startup

Your harness file ([Claude](claude.md) or [Codex](codex.md)) gives the steps that differ.

## 1. Launcher and rules

`lu-start-cto [a|b] [--here]` selects Claude by default. `lu-start-cto --provider codex` selects
native Codex once this host authorizes it. If you were started another way, write the handoff, record
a [ledger](learning.md) item and ask for a restart through that launcher. Name the launcher in
messages and handoffs, so that the account choice is kept.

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
the newest active `handoff_note`, recent owner answers and open items. Read the full note, and any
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

Act first on SessionStart's unknown steering snapshot or gate stop. Use the
[journal and owner-promise recipe](recipes.md#journal-and-owner-promises) for all-project
activity over 24 hours, firing alerts, owner waits and seven days of decisions and notes.
Before dispatch, reconcile incidents, each daily error digest (one per day), firing alerts
and undelivered promises. Search open issues and live work for each uncovered root cause.
Add to a match or make a tracker item with owner and done condition, plus an issue for code.
The first cycle report states the three reads.

## 3. Resume exactly the named rollover

Resume only the lineage and rollover named by SessionStart. For a directed CTO transfer, use
[native CTO resume and confirmation](../../thread-rollover/references/resume.md#native-cto-resume-and-confirmation):
run the card's `advance-cto` command, do section 5's reconciliation, then repeat the command with
`--confirm` and require `status: started`. A cancelled transfer has its own commands on the card. For
an undirected Claude packet, use the standard resume procedure in the same skill. Never select a
packet yourself, and stop on a confirmation failure.

## 4. Identity and inbox

Your consumer identity is `claude-cto-<own native SessionStart ID>` on both harnesses. Use it as
`LU_INBOX_WORKER`, as consumer `--worker-id` and as tracker actor. During a transfer, reconcile the
`cto` and `epics` channels and both provider slots. [Drain](recipes.md#drain-ordinary-deliveries)
`claude-cto` and each slot you own, and [publish and confirm](recipes.md#publish-orders) each lane
order or relay by message ID. The launcher's watcher owns supervisory requests
(`docs/runbooks/session-supervisor.md`). The
[inbox recipe](recipes.md#inbox-scope-and-worker-questions) covers the epics slot and worker questions.

## 5. Reconcile and start the cycle

The note is an index, so restore the work from its sources before your first dispatch:

1. For each `Live workers:` line, read the task's
   [compact status](recipes.md#keep-tool-results-small) with the full run nonce from the note.
2. List the predecessor's tasks in `LU_TASKS_DIR` by the exact task prefix under the note's `Mode:`.
   If the variable is unset, use `<state root>/batch_state/tasks`, where the state root is
   `LU_STATE_ROOT`, else `LEARN_UKRAINIAN_PRIMARY_REPO_ROOT`. For a task the note lacks, or whose
   nonce is refused, [read its status without a nonce](recipes.md#scoped-dispatch-status) to get the
   full one. Task records outrank the note.
3. Start a wait for every live worker with its full run nonce, the way your harness file says. That
   includes a live task the note lacks. Handle a task that has already settled as a finished worker.
   Record each refused nonce, missing record or unlisted task on its tracker item, adding one if it has
   none, and find out why before you dispatch that work again.
4. Open the issue behind each next action and each `Parked:` line, and read the latest notes on the top
   operator order.

Then run the first [cycle](cycle.md). Its step 4 covers the PRs the note names.
