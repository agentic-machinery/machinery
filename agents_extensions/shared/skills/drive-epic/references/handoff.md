# Handoff and fleet-comms state (drive-epic §8)

Read before ending a session or writing a handoff. Drain the inbox first ([SKILL.md](../SKILL.md)), and record any action or
unresolved request in the tracker. A one-shot worker's ack does not complete a handoff.

## §8. Handoff

End on your seat's handoff signal (the canary FAIL-HANDOFF for gemini; the SessionStart and `thread-rollover` chain for
Claude), not on a compact count. The driver-state database is the lane's handoff.

### Record work throughout the cycle

Record every new order, commitment, goal, in-flight task, blocker, decision and next action as an item of the matching kind, with an owner and a
done condition. Goals go under their program's `operator_order` with `--parent <id>`. An `inflight` item carries the task ID
and the FULL run nonce, which `dispatch wait` compares exactly.

```bash
lu-driver-state add --lane <lane> --kind <operator_order|commitment|goal|inflight|blocker|next_action|decision|standing_order|handoff_note> --statement "<work>" --owner <owner> --done-when "<condition>" [--parent <id>] [--task-id <task-id>]
lu-driver-state link <id> <issue|pr|task|branch|deploy|fleet_message|doc> <ref>
lu-driver-state note <id> "<progress>"
lu-driver-state evidence <id> --claim "<claim>" --command "<command>" --excerpt "<excerpt>"
lu-driver-state status <id> <open|in_progress|blocked|done|dropped> --reason "<reason>"
```

Never delete an item or replace unfinished items with a summary. `done` needs evidence for the done condition; `dropped`
needs an operator reference in its reason. Cite item IDs in reports.

### Reconcile and hand off

1. Reconcile `lu-driver-state render --lane <lane>` and `lu-driver-state check --lane <lane>`: everything open has an item.
2. Prepare the rollover with `thread-rollover`. Add one `handoff_note` item with an owner and a done condition: UTC timestamp,
   session identity, lineage and rollover IDs, open PR heads and gates, live task IDs with FULL run nonces, armed waits,
   residual owners and resume conditions, next actions. Cite item IDs instead of repeating their history.
3. Keep `.claude/<lane>-epic/DRIVER-STATE.md` under 4 KB (`wc -c`): pinned provider facts and the render/check
   instructions only.
4. Write the durable brief that rules core P7 requires. Public briefs follow P8; private detail stays in the driver-state
   database or the private repository.
5. Attach the breadth report ([routing-and-dispatch](routing-and-dispatch.md), §3-routing). On a Hramatka drive, first run
   its hygiene check ([epic-specific](epic-specific.md)).
6. Publish the Fleet receipt, with issue and PR numbers only (no residual tables, no secrets):

   ```bash
   .venv/bin/python -I -m lu_machinery.fleet_comms channel publish <stream-channel> \
     "handoff: tracker=SSOT. Next issues #… Merged PRs #…" \
     --sender "$SESSION_HANDOFF_AGENT" --source <harness> --kind state \
     --idempotency-key "handoff-<epic>-<date>"
   ```

Residual and next work goes on GitHub issues, which the CTO or eggbot files.

## Fleet-comms state

Fleet Comms is the durable authority for messages and jobs (plane mode `authority`; query the live mode at orient); legacy
broker and channel stores are read-only. Diagnose with
`.venv/bin/python -m lu_machinery.session_streams handoff-status --stream <stream-id>` (for example `epic:4542`). A live driver
never runs `handoff-claim`: the launcher claimed the lease, and remote recovery uses Monitor TTL/CAS or an attributed operator
release, never local PID observations or `--local`. Never flip the plane, enable retention apply or invent a competing comms
design; those are the infra lane's gated actions.
