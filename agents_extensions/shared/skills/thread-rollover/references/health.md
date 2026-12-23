## Health

Read-only, at a session boundary:

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff detect --agent codex
.venv/bin/python -m lu_machinery.orchestration.thread_handoff check --agent codex --lineage-id <lineage-id>
```

`detect` returns `status: none`, one validated `pending_start` or `resumed` packet, or exit 2 with the corruption, identity, path or ambiguity evidence. Several
candidates come with their exact IDs: `check` the intended lineage, match its rollover ID, then use the exact commands in [resume and confirm](resume.md). Never
choose by title or order.

For an interrupted successor creation, use `reconcile-native` with authoritative native evidence. Exact native IDs, title readback and
binding still govern resume and confirmation. A missing local process never authorizes cleanup.

## Claude compaction

At each context warning, save decisions and reasons, holds, owner questions, worker purpose and the next step, and keep working. An already prepared
handoff keeps its normal protection.

After compaction, a Claude coordinator runs `lu-driver-state render --lane <lane>` and `lu-driver-state check --lane <lane>`, reads the newest active `handoff_note`,
and reconciles it with the lease, live workers and current instructions before acting. The CTO follows
[its own page](../../cto/references/claude.md#protect-your-context) with lane `cto`. Hand over only when the context after compaction exceeds about 200K tokens
or on visible quality symptoms such as wrong facts or forgotten orders. The launcher owns the lease throughout.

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
