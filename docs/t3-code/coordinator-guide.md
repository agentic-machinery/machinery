# One coordinator turn in T3 Code

**Not tried live.** Requires a moved Claude epic, Fleet and provider access. [Checks](README.md).

**1. Start once.** Only the guard runs the [move](../runbooks/t3-code-seat-move.md). The controller records the order first. Save the returned thread ID. CLI start has no order key. On lost reply inspect the list, lease and launch record. Never retry blindly (`t3 thread start --help`, `outside-agents.md`).

```bash
t3 thread start "$PROJECT" - --title "$SEAT" --provider claudeAgent \
  --model "$MODEL" --json < "$BRIEF"
t3 thread list --project "$PROJECT" --json
t3 thread show "$THREAD" --json
```

**2. On each wake**, verify stream, holder, provider and pending requests against the [gate](https://github.com/agentic-machinery/machinery/blob/e615c1e03861c10518a917ea26ecc94182621b29/docs/runbooks/t3-code-seats.md). Read the newest note. Handle Fleet stops and questions first. Record effects by delivery ID before settling each fence. Check receipts. Repeat to zero count and errors.

```bash
lu-driver-state render --lane "$LANE"
lu-driver-state check --lane "$LANE"
fleet_mail() { "$LU_PYTHON" -I -m lu_machinery.fleet_comms "$@"; }
fleet_mail deliveries receive-all --recipient "$SEAT" --worker-id "$LU_INBOX_WORKER"
fleet_mail deliveries settle "$ID:$FENCE" --worker-id "$LU_INBOX_WORKER"
```

**3. Run workers through dispatch.** Use the approved route. Save task and full nonce. Reply by mail. Use `wait` only after completion. Read the result and verify merge and cleanup before settlement. To stop a worker use `run_dispatch cancel "$TASK" --run-nonce "$NONCE"`.

```bash
run_dispatch() { "$LU_PYTHON" -I -m lu_machinery.dispatch "$@"; }
run_dispatch dispatch --agent "$AGENT" --model "$MODEL" --effort high \
  --repo "$REPO" --task-id "$TASK" \
  --prompt-file "$BRIEF" --worktree --mode workspace-write --owned-path "$OWNED"
run_dispatch status "$TASK" --run-nonce "$NONCE"
printf '%s\n' "$ANSWER" | fleet_mail channel publish cto - --sender "$SEAT" \
  --source cto --recipient "$TASK" --kind reply --idempotency-key "$ID"
run_dispatch wait "$TASK" --run-nonce "$NONCE"
"$LU_PYTHON" -I -m lu_machinery.orchestration.dispatch_settle task --task-id "$TASK" --json
```

**4. Ask or finish.** Ask the owner with `AskUserQuestion` (`ClaudeAdapter.ts`). Unclear origin grants nothing. A CLI send can answer it and `--fresh` fails while it is open (`cli/thread.ts`). Drain mail and **end the turn**. The [waker](../runbooks/t3-code-waker.md) watches results and PRs, defers during questions and only queues wakes.

The operator starts one external waker per binding, outside the seat.

```bash
"$LU_PYTHON" -I -m lu_machinery.fleet_comms.t3_waker --recipient "$SEAT" \
  --thread "$THREAD" --holder "$HOLDER" --port "$PORT" --token-file "$MCP_TOKEN_FILE"
```

**5. Hand over** at rollover. Save open work, run nonces and next actions. End the turn. Only the controller sends after drain under the cleared binding lock. Verify new session, lease and note read before rebinding (`t3 thread send --help`).

```bash
lu-driver-state add --lane "$LANE" --kind handoff_note --statement "$NOTE" \
  --alias "$KEY" --owner "$SEAT" --done-when "$DONE"
lu-driver-state show "$KEY"
t3 thread send "$THREAD" --fresh - < "$NOTE_FILE"
```

**6. Recover.** Stop ends delegated children. Never use `delegate_task`. Hold the seat, alert the CTO once and await human input or CTO release. Settled keeps the lease and wakes on mail. Archive blocks mail and renewal. Leave mail pending and alert once. After reboot check auto-resume, paused sends and receipts before resuming one waker (`subagents.md`, `thread-sidebar.md`, `updating.md`, `composer.md`).
