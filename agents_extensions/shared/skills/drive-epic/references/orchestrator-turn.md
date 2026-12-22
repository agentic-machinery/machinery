# Dispatched orchestrator turns (CTO only)

Read before starting, supervising or recovering a `dispatch --mode orchestrator` turn. A turn is a
CTO-started driver session for one stream that dispatches workers and writes no product change.
Only the CTO seat starts one (`--initiator claude-cto`, from outside any dispatched task), so a turn
never starts another turn.

## Start a turn

```bash
.venv/bin/python -m lu_machinery.dispatch dispatch --agent <driver-agent> --model <driver-model> \
  --mode orchestrator --stream epic:<n> --repo <fleet-key> --initiator claude-cto \
  --hard-timeout 7200 --task-id turn-<slug> --prompt-file <brief.md> --worktree
```

- `--repo` is the brief's repository key (`lu_machinery/config/fleet_repos.yaml`); without it the
  turn's tree is made in the default public repository, whatever the stream.
- The stream is a canonical, uniquely registered `epic:<n>`. Take `<driver-agent>` and
  `<driver-model>` from the stream's assigned driver route (the brief names it); they must map to a
  registered launcher slot of its lane (`orchestrator_stream_unregistered`,
  `orchestrator_slot_unregistered`).
- The task id starts with `turn-` (one is generated when omitted). It is Monitor-safe and names the
  turn's tree. `--worktree` takes no path: the tree is the automatic one.
- `--hard-timeout` is finite, above 0 and at most 85,110 s (`orchestrator_timeout_refused`). Use 7200.
- A turn takes none of: `--owned-path`, `--branch`, `--pinned-head`, `--cwd`, `--pr`, review,
  advisory or `--verify-command` flags (`orchestrator_entry_refused` names each).
- Dispatch first claims the stream (holder harness `dispatch-turn`). `orchestrator_stream_leased`
  means an uncleared lease holds the stream, a turn's or a legacy driver's, expired or not: stop.
  `orchestrator_lease_unknown` means the claim answer was unknown: nothing started, and the stream
  may stay held until the recovery runbook proves otherwise. Neither is retried or forced.
- Settle with `dispatch wait <task-id> --run-nonce <nonce> --timeout 300`, repeated only while it
  returns 124 (the bounded wait expired and the turn still runs). Exit 0 is `done`; exit 1 is any
  other terminal status (`blocked` and `handoff` settle `no_deliverable`). Read the record with
  `dispatch status <task-id> --run-nonce <nonce>`. Any other exit is an error to report, not retry.

## Operating limits

- Live turns fleet-wide: the packaged ceiling is 4 (`DISPATCH_MAX_LIVE_ORCHESTRATORS` can only lower
  it). During the canary the CTO runs **one** live turn fleet-wide and starts the next only after
  the previous settles. That one is an operating rule; the code does not enforce it.
- At most 4 child tasks per turn (`DISPATCH_MAX_CHILDREN_PER_TURN`, ceiling 4).

## Report current work

Publish an ordinary Fleet Comms message to `claude-cto` from your exact dispatch task ID with
`--kind status`. Use one JSON object as the body.

```json
{"schema":"coordinator-report.v1","landed":"The API change merged.","moving":"Waiting on CI.","stuck":"","need":""}
```

Each value is one short plain-English sentence or an empty string. Begin `moving` with `Waiting`
when the turn is waiting. Use at most 320 printable characters per value. Write text safe to
show in Monitor and omit paths, URLs, credentials, private references and control-plane details.
The panel discards reports with a slash, backslash, percent sign, at sign, or a token that
looks like a domain or filename. The latest valid report for the current turn supplies
the work, blocker and report time in Overview. The expected streams and allowed reporting silence
are in `lu_machinery/config/coordinator_reporting.yaml`.

## Hand off at the profile context boundary

Per-profile coordinator handoff boundaries (`lu_machinery/config/context_profiles.yaml`) are
**actively enforced** across all three coordinator harnesses (`codex`, `claude`, `agy`):

- `native_claude` and `native_agy` (1,000,000-token context window): `400,000`-token handoff
  boundary, `460,000`-token hard ceiling, `600` s grace window.
- `native_codex` (272,000-token context window): `200,000`-token handoff boundary, `260,000`-token
  hard ceiling, `600` s grace window (Codex bills 2x above 272K).

- **Proactive watchdog check & dual-recipient urgent alert:** While the turn runs, the supervisor
  watchdog periodically evaluates `coordinator_handoff.enforce_running_turn(task_id, run_nonce)`
  (and `coordinator_watch` checks live turns on its cycle). On the first verified crossing
  (`>= coordinator_handoff_tokens` for the turn's bound profile), it publishes one durable
  `context-handoff-<nonce>.json` request (holding `active_children` wait handles, `settled_children`
  evidence, and any `unproven_children` metadata) and delivers one urgent Fleet Comms notification
  to **both** `<task_id>` (`$LEARN_UKRAINIAN_DISPATCH_TASK_ID`) and the turn's bound slot
  (`$SESSION_HANDOFF_AGENT`, deduplicated when equal) with deterministic per-recipient idempotency
  keys (`coordinator-handoff:<task_id>:<run_nonce>` and
  `coordinator-handoff:<task_id>:<run_nonce>:<slot>`). Drain **both** `$SESSION_HANDOFF_AGENT` and
  `$LEARN_UKRAINIAN_DISPATCH_TASK_ID` (`<task_id>`) during inbox drains so urgent handoff notices
  are always seen immediately.
- **Enforced child-dispatch gate (`coordinator_handoff_required`):** Once the turn is at or above
  its bound profile's `coordinator_handoff_tokens` boundary or has a published
  `context-handoff-<nonce>.json` request, any new `dispatch dispatch` attempt from that turn is
  refused with `coordinator_handoff_required` naming the request path and boundary — even if an
  existing child is still `spawning`, unreadable, or has unproven liveness. `dispatch wait`,
  `status`, `stage-result`, `grant-paths`, and `handoff-receipt` remain fully usable so active child
  handles, settled evidence, and unproven child records are preserved cleanly.
- **Bounded grace & hard ceiling backstop:** After `context-handoff-<nonce>.json` is published, the
  turn has a bounded grace window (`coordinator_handoff_grace_seconds`, `600` s) and its bound
  profile's hard ceiling (`coordinator_handoff_hard_tokens`: `460,000` for `native_claude` and
  `native_agy`, `260,000` for `native_codex`) to finish its active decision, write its handoff note,
  and record `dispatch handoff-receipt --outcome handoff`. If the turn ignores the request and
  exceeds either limit without recording a handoff receipt, the watchdog terminates only the
  coordinator process cleanly (`coordinator_handoff_grace_timeout` or
  `coordinator_handoff_hard_ceiling`), leaving all running and unproven children untouched with
  their wait handles and status metadata recorded in `context-handoff-<nonce>.json`.
- **Fail-closed telemetry:** Below-threshold and unverified (`unknown`, `stale_sample`,
  `ambiguous_sample`, `transcript_unavailable`) readings never refuse child dispatches, publish a
  handoff request, or trigger termination. A reading that stays unknown for five minutes sends
  `claude-cto` one urgent alert that names the reason; the delay is `context_unknown_alert_seconds` in
  `lu_machinery/config/coordinator_reporting.yaml`. A turn placed on a peer raises no such alert: main cannot
  read its session. Ordinary workers and CTO seats are unaffected.

You may also check occupancy directly at any point (the nonce is `run_nonce` in your record):

```bash
.venv/bin/python -m lu_machinery.orchestration.orchestrator_control coordinator-context \
  --task-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --run-nonce <nonce>
```

- `action: continue`: go on. An `unknown` context names its reason and never asks for a handoff.
- `action: handoff`: finish the decision in hand and dispatch nothing new. Write your one handoff note with
  the `active_children` wait handles and `settled_children` evidence from `request`, then record the receipt
  with `--outcome handoff` and end. Repeating the check returns the same request.
- Enforcement starts no successor turn and changes no lease. The CTO dispatches the successor, which must
  win the stream claim first. A child that still runs keeps your claim held, except from a successor whose
  brief carries your verified `Successor-of` line: it starts at once and adopts your live children
  ([Claim release and recovery](#claim-release-and-recovery)).

## What a turn may and may not do

- May: dispatch workers (each owns its chain, rules core P1), stage sealed results of its own
  finished children into its own or its children's `.inputs` folders, and write one
  `lu-driver-state` handoff note for its lane.
- May not: change the product. `done` requires the turn's tree clean and still at its start commit.
  A merged PR never stands in.

## Hand sealed task results by name

Use the dispatcher's own staging commands instead of copying files between task folders:

```bash
.venv/bin/python -m lu_machinery.dispatch stage-result <child-task-id> --run-nonce <nonce> \
  --to "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"
.venv/bin/python -m lu_machinery.dispatch dispatch --agent <agent> --model <model> \
  --input-from-task <child-task-id>:<nonce> --prompt-file <brief.md> --worktree
```

- `stage-result` checks the source task record's `done` status, run nonce and `result_sha256`,
  and writes a read-only (`0400`) copy at
  `$LU_TASKS_DIR/<target-task-id>.inputs/<source-task-id>.<nonce>.result`. A coordinator may do
  this for its own children (into itself or another live child it started); the CTO seat for any
  finished task. Repeating the same call leaves the file unchanged and succeeds.
- `--input-from-task <task-id>:<run-nonce>` (repeatable) stages the same digest-checked result
  into the new task's `.inputs` folder before launch and lists the path in the prompt. It applies
  to new orchestrator turns and read-only or write dispatches alike (except isolated review
  attempts, Muse and Savant).

## Handoff receipt and outcomes

A turn ends by recording its one handoff receipt (`dispatch handoff-receipt --help`) naming its
handoff note and an outcome: `done`, `blocked` or `handoff`. Every outcome applies only when the
provider ended `done` and settlement passes its earlier checks: a timeout or cancel keeps its own
status, a changed product tree or a live, unknown or unreadable child settles `no_deliverable`
first, and the receipt and its note must verify, else settlement gives a typed
`orchestrator_handoff_*` reason. Past those checks `done` settles `done` once the turn's processes
are proven gone, and `blocked` and `handoff` settle `no_deliverable` (`orchestrator_blocked`,
`orchestrator_handoff`), never `done`. A recorded receipt is not the result: read the settled
status and reason (`dispatch status <task-id> --run-nonce <nonce>`). The turn's own steps come
from its brief.

## Claim release and recovery

A turn claim closes only three ways. (1) The dispatcher closes its own exact claim automatically, only
on proof: a dispatch releases it when it proves its launch never started, and any other doubt leaves
it held; otherwise the supervisor releases it after settlement, when the launch was a scope whose
processes are gone, no task service remains and no child is live, unknown or unreadable, else the
stream stays held. A successor whose brief starts with this turn's verified `Successor-of` line adopts
its live children, so those alone do not hold the claim: `docs/design/dispatch-v2.md` ("Adopting a
predecessor's live children"). (2) The CTO closes a stranded claim, once it has expired and quiescence is proven,
through the three-step proof and fenced exact-envelope close in `docs/runbooks/session-supervisor.md`
("Dispatch-turn lease recovery"); never improvise. (3) Force release is operator-only and attributed.
Expiry, a missing process or an unknown response never authorizes takeover: a dispatch-turn claim is
never superseded by TTL/CAS or a local PID. `stalled_work` raises a `held_turn_lease` row to
`claude-cto` for a held claim whose turn record is terminal, overdue or missing.
