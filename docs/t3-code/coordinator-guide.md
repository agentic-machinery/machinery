# One coordinator turn in T3 Code

**Not tried live.** Use the [rollout plan](plan.md) before moving a Claude coordinator. The turn requires Fleet and provider access. [Checks](README.md).

## Before the first move

The [gate](../runbooks/t3-code-seats.md) checks the holder on prompts and tool calls. It excludes Claude project and local settings. The hooks registered there in [Learn Ukrainian][lu] and [KubeDojo][kd] therefore need the replacements below. Git hooks are separate. Test every applicable check in the disposable seat. A missing or unproven replacement blocks the first real move.

| Where it must run | What the repository hooks supplied |
| --- | --- |
| Managed policy | Validate the project environment and interpreter. Check Git’s bare setting, guard the primary checkout against branch changes and writes, and block secret output. Route public writes through the publisher. |
| Managed policy for KubeDojo | Guard direct commits to main, coordinator edits to lesson content and agent-created worktrees. Retain the large-log warning. |
| Publisher | Scan public text. Refuse direct and administrative merges. Check release holds, draft status, approved head, CI and queue mode. For KubeDojo, verify the learner quotation against changed content and the issue-linked regression test against changed tests. |
| Dispatcher | Assign worktrees, audit checkout changes before and after commands, record tool timing and test results even on failure, check extension deployment and curriculum audits, and run KubeDojo’s Python formatter. |
| Dispatcher and seat controller | Check the lease at start, renewal and release. Restore driver state and inbox on wake. Monitor context, enforce rollover, guard handoff before compaction and restore context after it. Track active work and driver stop conditions, report failed stops and respect an explicit Stop. |

[lu]: https://github.com/learn-ukrainian/learn-ukrainian.github.io/blob/5dd87c442a2ba5f33d4abb0e6740e0b87aa292e7/agents_extensions/shared/settings.json
[kd]: https://github.com/kube-dojo/kube-dojo.github.io/blob/701516302f47cdb9a7f12ae269e27b3e26704ea9/agents_extensions/shared/settings.json

## Run a turn

**1. Start once.** Only the guard runs the [move](../runbooks/t3-code-seat-move.md). The controller records the order first. Save the returned thread ID. CLI start has no order key. On lost reply inspect the list, lease and launch record. Never retry blindly (`t3 thread start --help`, `outside-agents.md`).

```bash
t3 thread start "$PROJECT" - --title "$SEAT" --provider claudeAgent \
  --model "$MODEL" --json < "$BRIEF"
t3 thread list --project "$PROJECT" --json
t3 thread show "$THREAD" --json
```

**2. On each wake**, verify stream, holder, provider and pending requests against the gate. Read the newest note. Handle Fleet stops and questions first. Record effects by delivery ID before settling each fence. Check receipts. Repeat to zero count and errors.

```bash
lu-driver-state render --lane "$LANE"
lu-driver-state check --lane "$LANE"
fleet_mail() { "$LU_PYTHON" -I -m lu_machinery.fleet_comms "$@"; }
fleet_mail deliveries receive-all --recipient "$SEAT" --worker-id "$LU_INBOX_WORKER"
fleet_mail deliveries settle "$ID:$FENCE" --worker-id "$LU_INBOX_WORKER"
```

**3. Run workers through dispatch.** Use the approved route. Save task and full nonce. Reply by mail. Use `wait` only after completion. Read the result and verify merge and cleanup before settlement. `wait --reply` gives a seat the text of any of its finished workers, and `stage-result` hands it to one that still runs and may write. The dispatcher knows the seat by itself, so no option names it. [What a seat may do](../runbooks/t3-code-seats.md#the-coordinator-and-its-workers). To stop a worker use `run_dispatch cancel "$TASK" --run-nonce "$NONCE"`.

```bash
run_dispatch() { "$LU_PYTHON" -I -m lu_machinery.dispatch "$@"; }
run_dispatch dispatch --agent "$AGENT" --model "$MODEL" --effort high \
  --repo "$REPO" --task-id "$TASK" \
  --prompt-file "$BRIEF" --worktree --mode workspace-write --owned-path "$OWNED"
run_dispatch status "$TASK" --run-nonce "$NONCE"
printf '%s\n' "$ANSWER" | fleet_mail channel publish cto - --sender "$SEAT" \
  --source cto --recipient "$TASK" --kind reply --idempotency-key "$ID"
run_dispatch wait "$TASK" --run-nonce "$NONCE" --reply
run_dispatch stage-result "$TASK" --run-nonce "$NONCE" --to "$RUNNING_TASK"
"$LU_PYTHON" -I -m lu_machinery.orchestration.dispatch_settle task --task-id "$TASK" --json
```

**4. Ask or finish.** Ask the owner with `AskUserQuestion` (`ClaudeAdapter.ts`). Unclear origin grants nothing. A CLI send can answer it and `--fresh` fails while it is open (`cli/thread.ts`). Drain mail and **end the turn**. The [waker](../runbooks/t3-code-waker.md) watches results and PRs, defers during questions and only queues wakes.

The operator follows the [waker runbook](../runbooks/t3-code-waker.md#enable-one-seat) to start one external waker per binding.

**5. Hand over** at rollover. The [waker](../runbooks/t3-code-seats.md#hand-over-and-recovery) asks for it by mail. Save open work, run nonces and next actions, also as a file. Run `ready` and end the turn. The waker then sends the first message with a fresh context and names the note. Send none by hand and clear no binding: that could start a second fresh session.

```bash
lu-driver-state add --lane "$LANE" --kind handoff_note --statement "$NOTE" \
  --alias "$KEY" --owner "$SEAT" --done-when "$DONE"
lu-driver-state show "$KEY"
"$LU_PYTHON" -I -m lu_machinery.session_streams.t3_handover ready "$NOTE_FILE"
```

**6. Recover.** Stop ends delegated children. Never use `delegate_task`. Hold the seat, alert the CTO once and await human input or CTO release. Settled keeps the lease and wakes on mail. Archive blocks mail and renewal. Leave mail pending and alert once. After reboot check auto-resume, paused sends and receipts before resuming one waker (`subagents.md`, `thread-sidebar.md`, `updating.md`, `composer.md`).

If the supervisor dies during a command, the seat can stay blocked. The gate’s `handoff-status` reports recorded state. No command yet proves the remaining processes ended or records a missing drain for the dead supervisor. Neither lease expiry nor force-release supplies that proof. Keep both launchers blocked and alert the CTO. In D record who establishes that every command ended and how long recovery takes, even past the ten-minute target.
