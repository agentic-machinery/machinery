# One CTO cycle in T3 Code

**Future procedure, not tried live.** It needs owner approval, an installed CTO adapter, Fleet and a signed-in provider. The [epic gate](../runbooks/t3-code-seats.md) alone cannot launch the CTO. Keep the existing seat until release pauses, owner records, the status page and rollback work. [Checks and sources](README.md).

**1. Start last.** Only the guard runs the [move](../runbooks/t3-code-seat-move.md) with the registered `epic:<number>` stream and fresh check number. Require `moved`. The controller must persist an order before the [single thread start](coordinator-guide.md). No order number comes from `t3 thread start --help`. A missing reply means inspect the project list and lease, never launch twice.

```bash
move_cto_seat() { "$LU_PYTHON" -I -m lu_machinery.ops.seat_move "$STREAM" "$@"; }
move_cto_seat check
move_cto_seat move go "$NUMBER"
move_cto_seat state
```

**2. On wake or restart**, check the exact holder and session, provider, current turn and pending requests. Reconcile the newest note, owner decisions, release holds, live runs and PR heads. If proof is stale, hold both launchers and alert the guard.

```bash
"$LU_PYTHON" -I -m lu_machinery.session_streams --db "$DB" handoff-status --stream "$STREAM"
t3 thread show "$THREAD" --json
lu-driver-state render --lane cto
lu-driver-state check --lane cto
```

**3. Drain Fleet.** Read stops and questions first. Reconcile by message ID and `effect_sha256` before acting. Key new effects by delivery ID. Record verified outcomes privately. After at least 15 seconds settle only applied mail with its current fence and the outcome record’s SHA-256. Check each receipt, repeat to zero count and errors. Leave uncertain effects open.

```bash
cto_mail() { "$LU_PYTHON" -I -m lu_machinery.fleet_comms deliveries "$@"; }
cto_mail receive-all --recipient claude-cto --worker-id "$LU_INBOX_WORKER" --lease-seconds 900
cto_mail settle "$ID:$FENCE" --worker-id "$LU_INBOX_WORKER" --sha256 "$DIGEST"
```

**4. Decide and yield.** Route work through [dispatch](coordinator-guide.md). Use `AskUserQuestion` for a decision in the conversation (`ClaudeAdapter.ts`). A CLI send can count as the answer. Wait for zero pending requests (`cli/thread.ts`). Preserve the owner’s words privately. Require confirmation in the established channel for unclear origin, money, access or deletion. Drain again, then **end the turn**. The external [waker](../runbooks/t3-code-waker.md) uses the [runbook command](../runbooks/t3-code-waker.md#enable-one-seat) with the CTO recipient. No seat wait.

**5. Hand over.** Give each open item an owner and next step. Save one private note with orders, decisions, holds and full run identities. Read it back by unique alias before retrying.

```bash
lu-driver-state add --lane cto --kind handoff_note --statement "$NOTE" \
  --alias "$KEY" --owner claude-cto --done-when "$DONE"
lu-driver-state show "$KEY"
"$LU_PYTHON" -I -m lu_machinery.session_streams.t3_handover ready "$NOTE_FILE"
```

End the turn after `ready`. The waker then sends the first message with a fresh context, names the note and keeps its binding. Send no first message by hand and clear no binding: that could start a second fresh session. The [seats runbook](../runbooks/t3-code-seats.md#hand-over-and-recovery) says what happens when it is stuck.

**6. Stop or return.** Use Stop in the app. It ends delegated children, so never delegate workers. Require a hold and one alert until explicit release. Settled wakes on mail. Archive blocks it. After reboot reconcile automatic continuation and paused queues first. Only the guard runs `move_cto_seat back` and verifies `returned`. Alert the owner independently on failure (`subagents.md`, `thread-sidebar.md`, `updating.md`, `composer.md`).
