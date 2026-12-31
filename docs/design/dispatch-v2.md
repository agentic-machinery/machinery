# Dispatch v2

## When the caller exits during setup

The `dispatch` command sends its first attempt to a detached process before
admission. That process owns the admission hold, prepares the worktree and
starts the supervisor. The command waits for its exit and shares its output
streams, so the task id and run nonce still reach the caller as soon as the
hold is published. A capacity refusal can put the start in the existing
queue. Its detached waiter already owns retries.

After a client timeout, use `dispatch status TASK_ID` or `dispatch wait TASK_ID`.
A live hold keeps the id reserved. To stop the start, use
`dispatch cancel TASK_ID --run-nonce NONCE`. Before a supervisor has a PID,
the queue marks its ticket or the dispatcher marks the admitted run. The
supervisor checks for cancellation before starting the provider.

## Reusing a task id whose run never started

A task id is used up once a run of it could have spawned a worker. A second
`dispatch --task-id` for that id refuses with `task id already exists`.

There is one exception: a finished run that never handed itself to a worker.
Two kinds of run qualify:

- An admission hold whose dispatcher died before the spawn: `crashed` with
  `dispatch_died_after_admission`. A hold that still says `spawning` is first
  marked crashed, as the next admission sweep would mark it. That happens only
  when its dispatcher is proven gone.
- A setup refusal kept under its own id because the detached command announced
  a run with its own worktree or its reserved tree might still exist. The status
  is `failed` with a `never_started_reason`. A refused `--cwd` attachment keeps
  its separate refusal record.

The run's record must also have no `prompt_file`, which only `store.create`
writes, no launch fields (`pid`, `process_start`, `provider_pgid`, the launch
unit, cgroup and mode), no provider start or output times, and no orchestrator
turn or lease.

A dry run shows such a run as `relaunch_of`. A real dispatch first does
everything else it normally does before admission: eligibility, capacity,
headroom and the origin check. Then it settles the earlier run's tree through
the scheduled cleanup's own retry, which removes a clean tree and its branch.
Under the record lock it checks that the same run is still the id's record and
that its tree is gone. It also checks that no `<agent>/<id>` branch of that
run is left. A tree removed by hand leaves that branch behind. The hold names
the branch before git creates it, so the name proves no ownership: it may
hold someone else's work. The relaunch never deletes it and never advises
deleting it. It refuses until the caller chooses a new id, or until a person
who has checked that the branch holds no work deletes it. Then it moves the
record aside to `<id>.<stamp>.archived.json`, under the archive lock that
strict inventory scans share. Record readers already treat that name as
superseded history that claims no worktree. Admission then publishes the new
run's hold exclusively, exactly as for a new id, so two concurrent relaunches
produce one winner.

Between the move and the new hold, the id has no record. If admission then
refuses the relaunch, the id stays without one. A reader that already saw the
old run reports that run as it ended
(`dispatch_admission.moved_aside_run`). This covers `dispatch wait` with or
without a run nonce, and the observer's reread after it heals a hold. A wait
without a run nonce that finds the new run active waits on that run.

A tree that settlement keeps refuses the relaunch with its disposition. Kept
trees include a dirty, half-created or retained tree. Choose a new id, or have
a person who has checked that the tree holds no work remove it with the guarded
`worktree_claims remove <path> --owner-task-id <id>`. Its branch then refuses
in the same way. The
staged `<id>.inputs` directory stays in place for the new run. The id stays
used up for any run that published its launch record, including
`spawn_setup_failed` and placement refusals, and for a record that has already
moved to the long-term archive.

## Proving a completed batch across orchestrator turns

A consumer that already has the batch reply and its expected bindings can call
`lu_machinery.dispatcher.lineage.prove` or run the CLI. Run it under a caller
authorized to read the dispatcher task store.

```bash
.venv/bin/python -m lu_machinery.dispatcher.lineage \
  --task-id "$BATCH_TASK" --run-nonce "$BATCH_NONCE" \
  --adopting-turn "$CURRENT_TURN" --adopting-run-nonce "$CURRENT_NONCE" \
  --stream "$EXPECTED_STREAM" --repository "$EXPECTED_REPOSITORY" \
  --target-sha "$EXPECTED_TARGET" --prompt-sha256 "$EXPECTED_PROMPT_DIGEST" \
  --result-sha256 "$REPLY_DIGEST"
```

To resume a round, the CTO puts this header on the LF-terminated first line of
the successor turn's launch brief. Copy the predecessor identity and receipt ID
from the dispatcher record for that run.

```text
Successor-of: <predecessor-task-id> <predecessor-run-nonce> <handoff-receipt-id>
```

The verifier hashes the stored launch prompt before reading each link and
matches the linked receipt against the predecessor's identity. It checks every
turn's stream and repository and requires a verified settlement before each
successor. The predecessor must have settled `done` with its matching receipt
or reached the dispatcher's verified `orchestrator_handoff` or
`orchestrator_blocked` disposition. A timeout cannot prove that settlement
verified the receipt. For a batch dispatched by the adopting turn, the proof
has an empty list of handoffs.

Pass the target and prompt digests from the expected batch and compute the
result digest from the reply the consumer will actually use. The CLI confirms
that the dispatcher settled the batch as `done`, checks its original parent
and target bindings, and hashes the stored prompt and result. It emits
`lu.dispatch.lineage-proof.v1` with the original parent, adopting turn, child,
handoffs and checked digests. The handoffs are ordered from the original
parent toward the adopting turn. Keep the existing reply schema, coverage,
verifier identity and round checks in the consumer.

## Adopting a predecessor's live children

The CTO can start the next turn while the previous turn's workers still run.
Copy the exact `Successor-of:` line from the dispatch refusal to the first line
of the new brief. A verified handoff uses the receipt ID shown above.

If the turn ended without a receipt, changed its tree, settled with orphaned
children, ran out of allowance or timed out, the last field is the digest of
the held lease. The dispatcher matches the terminal run and stream to Monitor's
conflict, repeats the process, service, placement and child checks, then releases
that exact lease. Only the next lease generation can use that digest.
If dispatch proves the new supervisor never started, it records the aborted
generation in the old lease disposition before releasing the unused claim.
The CTO can retry the same line in the immediately following generation.
An intervening holder invalidates the retry. The fault stays on the old
record. A lease digest cannot prove a finished batch's lineage.

The successor takes over the live children in both cases.

- Its record lists the exact runs in `adopted_children`. They count as its own
  children when it settles.
- Messages addressed to the predecessor go to the adopting turn while it runs. After
  several handoffs they go to the newest one.
- It can read an adopted ordinary read-only child's reply with `dispatch wait --reply`.
  A turn placed on a peer cannot do that yet.

An unknown or unreadable child still holds the claim. The dispatcher refuses
an invalid `Successor-of:` first line and prints the reason. A dry run does
not read the line, so it still reports the stream as
leased. The turn's limit on concurrent children counts only the ones it
dispatched itself, and `stage-result` still accepts only those.

See the [orchestrator turn runbook](../../agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md)
for how the dispatcher writes and verifies a turn's handoff receipt.

## Owner-priority fast lane and coordinator turns

The four-place limit on `--priority owner` (`queue.MAX_OWNER_TASKS = 4`) covers
top-level non-orchestrator orders that are live or holding a queued place, and
never counts inherited children (`priority_inherited=true`) or verified
coordinator turns (`--mode orchestrator`, stored with a canonical
`orchestrator: {"stream": "epic:<N>"}` record field). A coordinator turn starts
with owner priority even when all four order places are full; a second turn on
the same stream is still refused by its stream lease. Any active owner record
with a missing, non-string, or unreadable `mode` (or a malformed `orchestrator`
field) fails closed and counts as an order.

Only the CTO seat can give an order `--priority owner` with a reason. The
order's reviews and helpers inherit its place in the priority class. A
coordinator turn keeps its own priority. Its children enter as ordinary
work and follow the account's even line. Reviews keep their review rank
and their usual exemption from the line.

The queue applies this rule when reading older inherited tickets, before
ordering or retrying them. A turn's ticket identifies the ordering run.
For a review of a child started under the old rule, the writer's record
identifies the inherited label and parent stream. A settled direct order
can still prove an existing ticket's priority. Missing or unreadable proof
gives no inherited priority. The job key, run nonce and queue time stay
the same.

When four counting orders are active, a fifth owner order hits a waitable
capacity refusal (`priority_cap_reached`, naming the four orders that count,
exit code 3, `never_started_reason: "admission_capacity"`,
`refusal_reason: "host_capacity"`). With queuing enabled it joins the admission
queue once with `waiting_owner_cap: true` and `holds_back: false` so repeated
submissions join the same ticket without blocking ordinary starts on free host
capacity; when unqueued (for example `--no-queue`), its refusal record carries
`admission_class: "deferred"` like other transient waits (#3940).
