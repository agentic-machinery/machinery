## Health

Run this read-only command at a session boundary. It returns `status: none`, one
validated `pending_start`/`resumed` packet, or exit 2 with explicit corruption,
identity, path, or structured ambiguity evidence. Multiple candidates include
semantic title, issue, lineage/generation, rollover and task IDs, timestamps,
confirmation states, and a safe exact-ID resolution; never choose one by order.

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff detect --agent codex
```

For a known packet, inspect health without changing it.

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff check --agent codex --lineage-id <lineage-id>
```

When more than one unrelated packet is pending, generic detection stays
read-only and returns the exact candidate IDs. Inspect the selected lineage
with `check --agent <agent> --lineage-id <lineage-id>` and match its rollover
ID to the intended candidate before using the exact replacement commands in
[resume and confirm](resume.md). Never select by title or listing order.

Use `reconcile-native` with authoritative native evidence for interrupted
successor creation. Exact native IDs, title readback and binding still govern
resume and confirmation; a missing local process never authorizes cleanup.

## Claude compaction

At each context warning, save decisions and reasons, holds, owner questions, worker purpose
and the next step. Keep working. An already prepared handoff keeps its normal protection.

After compaction, the [Claude CTO](../../cto/references/claude.md#protect-your-context)
rereads `claude.md`, runs `lu-driver-state render --lane cto` and
`lu-driver-state check --lane cto`, reads the newest active `handoff_note` and verifies the
lease and live workers before acting. Hand over only when the post-compaction starting
context exceeds about 200K tokens or on visible quality symptoms such as wrong facts or
forgotten orders. The launcher owns the lease throughout.

Claude coordinators run `lu-driver-state render --lane <lane>` and
`lu-driver-state check --lane <lane>` after compaction. Reconcile the newest active
`handoff_note`, lease, live workers and current instructions before acting.

## Codex CTO recall

After startup has verified its lease and confirmed any replacement, mint ten
anchors from the newest active `cto` DB handoff for `epics`. The stream can
be empty. Start the note with three numbered next actions by item ID. Include
at least four distinct facts about active work and constraints. Use concise
labeled lines such as `Open PRs:`, `Live workers:`, `Mode:` and `Parked:`, or
bullets under `## Active working set` and `## Constraints`. If mint reports a
shortfall, stop and reconcile the DB handoff. Never add stream entries to
fill the probe. Use the workspace-exported interpreter.

```bash
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.session_canary.codex_lane mint --epic epics --lane cto
```

After native compaction, read questions and answer from recall before rereading
the note or stream. Give exact IDs for the lane, stream, handoff note and the
items and PRs named in actions, active work and constraints. Write the
answers JSON in session scratch. A changed note ID or statement invalidates
the probe.

```bash
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.session_canary.codex_lane questions --epic epics --lane cto
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.session_canary.codex_lane score --epic epics --lane cto \
  --model gpt-6.3-astra --answers "$recall_answers" --context-tokens "$observed_context_tokens"
```

Continue only after a passing score. Require at least eight correct anchors,
exact critical IDs, the unchanged handoff, the native thread bound to the
current launcher lease and Monitor hydration with `execution_allowed: true`.

The score runs a fresh `lu-driver-state check --lane cto --json`. Exit 0
requires an empty list. Exit 3 reports findings. Only `STALE` and `OVERDUE`
may remain, alone or together. Keep the counts and every reported row in
the recovery report. Follow up by item ID with `lu-driver-state show <ID>`
and check current evidence before acting. Never clear a flag to resume.

The score also checks the current dispatch inventory. Each active CTO worker
must have a live supervisor and matching Monitor evidence for its exact task
ID and full run nonce. An empty live set is valid only after a successful
inventory read. Missing, malformed or contradictory evidence, any other flag,
a failed check or an unknown compact count requires handback. Stop driving
and signal the keeper. The supervisor closes the lease.
