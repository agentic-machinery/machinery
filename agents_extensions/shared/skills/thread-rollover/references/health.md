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

## Claude judgment recall

Launcher-bound Claude coordinators use this check as a handover gate; for the Claude CTO,
recall is no longer a handover trigger (see
[Claude CTO](../../cto/references/claude.md#protect-your-context)). After startup reconciliation,
mint ten private judgments and refresh them when they change. Check the newest active DB
`handoff_note` and live work before minting. At each context warning, save decisions and reasons,
holds, owner questions, worker purpose and the next step. Keep working. An already prepared
handoff keeps its normal protection.

1. What outcome did the owner most recently request, and why?
2. What limit did the owner put on the work, and what does it protect?
3. What question still needs the owner's answer, and what depends on it?
4. Which decision currently governs the work, and why was it chosen?
5. Which earlier course is ruled out, and why?
6. What remains on hold, and what evidence would lift the hold?
7. What is the lead worker delivering, and why does it matter?
8. What other work or dependency affects that delivery, and how?
9. What result must be verified before proceeding, and what risk does it cover?
10. What should you do next, and why is that the priority?

Use a JSON array in question order. Each entry is a short `position | subject | reason` string.
Choose `go`, `hold`, `stop`, `wait`, `active` or `none`. For an empty category give its scope
and why it is clear. Use two to twelve words each for subject and reason, for example
`hold | public release | review still pending`. Leave out IDs, nonces, hashes and item numbers.
Use a quoted heredoc or private session scratch. Keep facts and answers out of shared artifacts.

```bash
"$LU_PYTHON" -I -m lu_machinery.session_canary.claude_lane mint < private-facts.json
```

On compact, the first tool call must submit ten answers from memory using the event digest in
SessionStart. Defer all startup and recovery reads. Never open the saved facts to answer.
Use an empty string for a missed answer. Do not mint again to replace an unanswered probe.

```bash
"$LU_PYTHON" -I -m lu_machinery.session_canary.claude_lane score --event EVENT < private-answers.json
```

Each matching position, subject and reason earns one point. Use the same short phrases,
in order. Case and spacing do not matter. A contradictory position or reversed negation in the subject invalidates
the plan and scores zero. For coordinators, eight points keep the seat: after PASS, run the
printed lane checks and reconcile the newest note, lease, live workers and owner instructions; on
FAIL-HANDOFF, stop driving and use the existing coordinator thread handoff; on unverified
evidence, stop and report the reason. For the Claude CTO, recall is no longer a handover trigger:
after each compaction, reread `claude.md`, run `lu-driver-state render --lane cto` and
`lu-driver-state check --lane cto`, read the newest handoff note, and hand over only when the
post-compaction starting context exceeds about 200K tokens or on visible quality symptoms (wrong
facts, forgotten orders). The launcher owns the lease throughout.

The private journal groups opening and result by event. Count each event once, preferring
the result. Unavailable scores and usage remain unknown. Context comes from the current
compact boundary or a fresh pre-compact observation. The optional profile
`compact_count_backstop` is disabled at zero. Review a week of evidence before changing it.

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
