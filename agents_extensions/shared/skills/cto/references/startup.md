# Startup

Confirm the host launcher, approved designation (`cto-designation.v1.json`), selected provider
and account. `lu-start-cto [--here]` resolves the one operator-approved next CTO through the
package resolver with no implicit provider default; passing `--provider claude|codex`, `a|b` or
`--recover` asserts that designation and fails closed on mismatch. No start edits legacy
`cto-provider` or `claude-account` files; changing the next CTO uses the operator-authorized
`cto-designation-set` compare-and-swap writer against the current revision and live stream
generation/lease digest. If launched another way, write the handoff, record a
[ledger](learning.md) item and relaunch or request relaunch through `lu-start-cto`. Refer to the
host launcher in messages and handoffs so the approved designation is preserved. Before
dispatch, load the served core and task:driver rules via `/api/rules?scope=core&format=markdown`
and `/api/rules?scope=task:driver&format=markdown` (offline: `_load-via-api.md`) and
`model-assignment.md` from the installed shared rules. Use the launcher-exported
`$LEARN_UKRAINIAN_PYTHON`, configured absolute `$LU_DRIVER_STATE_CLI` and session scratch.
Before relying on a provider for a start or handoff, run
`"$LEARN_UKRAINIAN_PYTHON" -IB -m lu_machinery.orchestration.cto_start_probe --provider codex`
(default `--mode admission` for a released/claimable start, `--mode exit` to verify live incumbent
exit permission, or `--mode capability --account <label>` to inspect read-only candidate
capability without authorizing launch) in the configured host launch environment. The JSON
verdict distinguishes `capability_ready`, `start_permitted` and `exit_permitted`, binds
interpreter, release, workspace, target tuple and revision, and bounds execution at 15 seconds.
Exit 0 means ready for the requested mode, 3 means a check refused readiness, and 2 means
invalid usage.
For Codex, require the verified SessionStart banner, official native ID, trusted
`native_codex_cto` profile and current stream lease. Stop on gate or hydration refusal.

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

Resume only the lineage and rollover named by SessionStart. For a directed CTO
transfer, use [native CTO resume and confirmation](../../thread-rollover/references/resume.md#native-cto-resume-and-confirmation).
Complete the reconciliation below before confirming. For an existing undirected Claude
packet, use the standard resume procedure in the same skill. Stop on confirmation
failure. After Codex confirmation, mint the [CTO recall canary](../../thread-rollover/references/health.md#codex-cto-recall).

## 4. Identity and inbox

Drain `cto`, `epics` and the durable recipient `claude-cto`. Reconcile both provider
slots during a transfer. For every registered inbox or tracker invocation set
`LU_INBOX_WORKER=claude-cto-<own native SessionStart ID>` and use that identity
as consumer `--worker-id` or tracker actor. Publish lane orders through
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
for every live worker and re-arm the named PR watchers. In Codex, use the
launcher-supervised watchers and keeper wake path. Confirm any directed transfer,
mint the Codex canary when applicable, and run the first [cycle](cycle.md).
