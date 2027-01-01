# Dispatched orchestrator turns (CTO only)

Read before starting, supervising or recovering a `dispatch --mode orchestrator` turn: a CTO-started driver session for
one stream that dispatches workers and writes no product change. Only the CTO seat starts one, from outside any
dispatched task, so a turn never starts another turn.

## Start a turn

```bash
.venv/bin/python -m lu_machinery.dispatch dispatch --agent <driver-agent> --model <driver-model> \
  --mode orchestrator --stream epic:<n> --repo <fleet-key> --initiator claude-cto \
  --hard-timeout 7200 --task-id turn-<slug> --prompt-file <brief.md> --worktree
```

- `--repo` is the brief's key in `lu_machinery/config/fleet_repos.yaml`; without it the tree is made in the default
  public repository.
- The stream is a uniquely registered `epic:<n>`. The agent and model come from its assigned driver route and map to a
  registered launcher slot (`orchestrator_stream_unregistered`, `orchestrator_slot_unregistered`).
- The task ID starts with `turn-` (generated when omitted), and `--worktree` takes no path.
- `--hard-timeout` is above 0 and at most 85,110 s (`orchestrator_timeout_refused`). Use 7200.
- A turn takes no `--owned-path`, `--branch`, `--pinned-head`, `--cwd`, `--pr`, review, advisory or `--verify-command`
  flag (`orchestrator_entry_refused` names each).
- Dispatch first claims the stream (holder harness `dispatch-turn`). `orchestrator_stream_leased` means a lease, expired
  or not, holds the stream: stop. `orchestrator_lease_unknown` means nothing started and the stream may stay held until
  the recovery runbook proves otherwise. Neither is retried or forced.
- A lead turn waits on mail, its workers (adopted ones included) and their open PRs with
  `"$LU_PYTHON" -I -m lu_machinery.fleet_comms seat-wait` (no flags). The CTO settles the turn itself with
  `dispatch wait <task-id> --run-nonce <nonce> --timeout 540` (exit 0 `done`, exit 1 other terminal, 124 re-arm).

**Limits.** At most 4 live turns fleet-wide (`DISPATCH_MAX_LIVE_ORCHESTRATORS` can only lower it). During the canary the
CTO runs **one** and starts the next only after it settles; the code does not enforce that. At most 4 child tasks per turn
(`DISPATCH_MAX_CHILDREN_PER_TURN`).

## Report current work

Send Fleet Comms messages to `claude-cto` from your exact dispatch task ID. For a start notice use `--kind start_notice`
and plain text beginning with `Start notice:` so it is filed without waking the coordinator. The peer relay refuses
that kind. For current work use `--kind status` and one JSON object as the body:

```json
{"schema":"coordinator-report.v1","landed":"The API change merged.","moving":"Waiting on CI.","stuck":"","need":""}
```

Each value is one short plain-English sentence of at most 320 printable characters, or empty. Begin `moving` with
`Waiting` when the turn waits. The text appears in Monitor: no paths, URLs, credentials, private references or
control-plane details. The panel discards a report with a slash, backslash, percent sign, at sign, or a token that looks
like a domain or filename. `lu_machinery/config/coordinator_reporting.yaml` sets the expected streams and the allowed
silence.

## Hand off at the context boundary

`lu_machinery/config/context_profiles.yaml` sets the boundary per harness: native Claude sets
`modelSettings.<model>.autoCompactWindow=400000` (compacts at about 366,000 tokens), works through its 4th
compaction and hands off at 330,000 tokens in that last stretch (hard ceiling 355,000; a 5th compaction hands off at
once), with a token safety net at 380,000 tokens (hard ceiling 390,000) for a session that does not compact; native
Codex sets `model_auto_compact_token_limit=450000`, works through its 4th compaction and hands off at 425,000 tokens
in that last stretch (hard ceiling 445,000; a 5th compaction hands off at once), with a token safety net at 460,000
tokens (hard ceiling 470,000) for a session that does not compact; and native AGY hands off at 400,000 tokens (hard
ceiling 460,000). Each has 600 s of grace. The supervisor enforces them.

1. **At the boundary** the watchdog publishes one `context-handoff-<nonce>.json` with `active_children` wait handles,
   `settled_children` evidence and `unproven_children`, and sends one urgent message to your task ID
   (`$LEARN_UKRAINIAN_DISPATCH_TASK_ID`) and to your slot (`$SESSION_HANDOFF_AGENT`). Drain **both** inboxes.
2. **From then on** a new `dispatch dispatch` is refused with `coordinator_handoff_required`. `wait`, `status`,
   `stage-result`, `grant-paths` and `handoff-receipt` still work.
3. **Finish the decision in hand and dispatch nothing new.** Write your one handoff note with the `active_children` and
   `settled_children` from the request, record `dispatch handoff-receipt --outcome handoff`, and end.
4. **Past the grace time or the hard ceiling, without a recorded handoff receipt,** the watchdog ends only the coordinator process
   (`coordinator_handoff_grace_timeout`, `coordinator_handoff_hard_ceiling`). Children keep running, with their handles in
   the request.

An unverified token or compaction reading (`unknown`, `stale_sample`, `ambiguous_sample`, `transcript_unavailable`,
`unreadable_record`) refuses and ends nothing; after five unknown minutes `claude-cto` gets one alert, except for a
turn placed on a peer. To check for yourself (the nonce is `run_nonce` in your record; `action` is `continue` or
`handoff`):

```bash
.venv/bin/python -m lu_machinery.orchestration.orchestrator_control coordinator-context \
  --task-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --run-nonce <nonce>
```

Enforcement starts no successor and changes no lease. The CTO dispatches the successor. If live children hold
the claim, copy the exact `Successor-of` line from the refusal to the first line of the new brief. This also
works after a missing receipt, a changed tree, orphaned children, an allowance limit or a timeout. Dispatch
must prove the previous turn's processes are gone and win the next claim on that stream. The successor then
adopts the live children. The previous turn keeps its recorded outcome. If the last child finishes and the
claim is released as `settled` before launch, remove the failed turn's line and start normally.

## What a turn may do

It dispatches workers, each of which owns its chain (rules core P1); stages sealed results of its own finished children
into its own or its children's `.inputs`; and writes one `lu-driver-state` handoff note for its lane. It never changes the
product: `done` needs the turn's tree clean and still at its start commit, and a merged PR never stands in.

## Hand sealed task results by name

Never copy files between task folders:

```bash
.venv/bin/python -m lu_machinery.dispatch stage-result <child-task-id> --run-nonce <nonce> \
  --to "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"
.venv/bin/python -m lu_machinery.dispatch dispatch --agent <agent> --model <model> \
  --input-from-task <child-task-id>:<nonce> --prompt-file <brief.md> --worktree
```

- `stage-result` checks the source's `done` status, nonce and `result_sha256`, and writes a read-only copy at
  `$LU_TASKS_DIR/<target-task-id>.inputs/<source-task-id>.<nonce>.result`. A coordinator may do this for its own children,
  into itself or another live child it started; the CTO seat for any finished task. Repeating a call is safe.
- `--input-from-task <task-id>:<run-nonce>` (repeatable) stages the same checked result into a new task before launch and lists its path in the
  prompt, except for isolated review attempts, Muse and Savant.

## Handoff receipt and outcomes

A turn ends with one receipt (`dispatch handoff-receipt --help`) that names its handoff note and an outcome: `done`,
`blocked` or `handoff`. The receipt is not the result: read the settled status and reason.

- An outcome counts only when the provider ended `done` and the earlier checks pass. A timeout or cancel keeps its own
  status, and a changed product tree or a live, unknown or unreadable child settles `no_deliverable` first. The receipt and
  note must verify, else settlement gives an `orchestrator_handoff_*` reason.
- `done` then settles `done` once the turn's processes are proven gone. `blocked` and `handoff` settle `no_deliverable`
  (`orchestrator_blocked`, `orchestrator_handoff`), never `done`.

## Claim release and recovery

A turn claim closes only three ways:

1. **The dispatcher closes its own exact claim on proof**: when its launch provably never started, or after settlement when
   the scope's processes are gone, no task service remains and no child is live, unknown or unreadable. Any doubt leaves it
   held. Children that a verified successor adopts do not hold it (`docs/design/dispatch-v2.md`, "Adopting a predecessor's
   live children").
2. **The CTO closes a stranded claim**, once it expired and is proven quiescent, by the three-step proof and fenced close in
   `docs/runbooks/session-supervisor.md` ("Dispatch-turn lease recovery"). Never improvise.
3. **Force release** is operator-only and attributed.

Expiry, a missing process or an unknown response never authorizes takeover, and TTL/CAS or a local PID never supersedes a
turn claim. `stalled_work` sends `claude-cto` a `held_turn_lease` row for a held claim whose turn record is terminal,
overdue or missing.
