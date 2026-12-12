# Startup

Confirm the host launcher `lu-start-cto [a|b] [--here]` and its account. If launched another
way, write the handoff, record a [ledger](learning.md) item and relaunch or request relaunch
through that launcher. Refer to the host launcher in messages and handoffs so account choice
is preserved. Before dispatch, load the served core and task:driver rules via
`/api/rules?scope=core&format=markdown` and `/api/rules?scope=task:driver&format=markdown`
(offline: `_load-via-api.md`) and `model-assignment.md` from the installed shared rules.
Use the launcher-exported `$LEARN_UKRAINIAN_PYTHON` and session scratch.

## 2. Read the handoff and the mistakes ledger

First run `lu-driver-state render --lane cto`, then `lu-driver-state check --lane cto`.
The database holds mutable state. Read the pinned provider facts in
`.claude/epics-epic/DRIVER-STATE.md` (under 4 KB). The render shows the newest active
`handoff_note`, recent owner answers and open items. Read the full handoff with `show <ID>`.
Use `show <ID>` for links or events on any item. Use `render --lane cto --verbose`
for statement previews, `render --lane cto --all` for the general open-item view, and
`list --lane cto --kind <kind> --json` for a complete group. Select fields in scratch first.

Read the program's `operator_order` and child `goal` items, standing orders, handoff,
in-flight work, blockers and the [mistakes ledger](learning.md#4-read-it).
Check lists `UNOWNED` and `OVERDUE` rows and counts every flag. Treat stale and missing-evidence
counts as a worklist. Use `check --lane cto --all` or filter `check --lane cto --json` when
reconciling them. Read the last state and linked PR or issue before ordering work or restarting
a lane. Honor shutdown orders and send stale-open items with merged PRs to the tracker owner.

## 2a. Read the journal, firing alerts and owner promises

Act first on SessionStart's unknown steering snapshot or gate stop. Use the
[journal and owner-promise recipe](recipes.md#journal-and-owner-promises) for all-project
activity over 24 hours, firing alerts, owner waits and seven days of decisions and notes.
Before dispatch, reconcile incidents, each daily error digest (one per day), firing alerts
and undelivered promises. Search open issues and live work for each uncovered root cause.
Add to a match or make a tracker item with owner and done condition, plus an issue for code.
The first cycle report states the three reads.

## 3. Resume exactly the named rollover

Resume only the lineage and rollover named by the launch prompt or newest handoff via
`thread-rollover` (`references/resume.md`). Stop and reread the handoff if confirmation fails.
Use that skill for archival and leave other candidates alone.

## 4. Identity and inbox

Drain `cto`, `epics` and the durable recipient `claude-cto`. Pass
`claude-cto-<session id>` as your consumer `--worker-id`. Publish lane orders through
Fleet Comms to their registered slot. Claim, read, reconcile, apply or refuse, record and
ack each delivery with its fence, even if no work launches. Use
`docs/runbooks/driver-seat-cli-move.md` § 5. The launcher's watcher owns supervisory
requests (`docs/runbooks/session-supervisor.md`).

Use the [inbox recipe](recipes.md#inbox-scope-and-worker-questions) for the epics slot,
legacy recipients, owner replies and worker questions.

## 5. Re-arm and cycle

Before re-arming and before your first dispatch, enumerate the predecessor's task IDs by
exact session prefix in `LU_TASKS_DIR`, else `<state root>/batch_state/tasks`. The state
root is `LU_STATE_ROOT`, else `LEARN_UKRAINIAN_PRIMARY_REPO_ROOT`. Reconcile every task
against the handoff using the [compact status read](recipes.md#keep-tool-results-small).
Read the latest notes on the top operator order. Task records outrank the handoff snapshot.
Re-arm `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.dispatch wait <task-id> --run-nonce <nonce>`
in the background for every live worker, re-arm the named PR watchers and run the first
[cycle](cycle.md).
