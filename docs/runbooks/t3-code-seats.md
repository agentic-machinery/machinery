# T3 Code seats

Use this opt-in launcher for a Claude coordinator in T3 Code v0.1.18 on Linux. Assign one epic stream to one trusted T3 project and use the same local SQLite store as Monitor and the tmux launcher. The store must already exist and have current migrations. Use a dedicated Claude provider for that seat with an installed machinery runtime and Claude Code 2.1.358. The launcher assumes a trusted local provider, runtime, settings and store. Keep them outside the agent's writable project.

## Enable a seat

Point the dedicated T3 Claude provider's executable at an operator-owned executable wrapper. Replace the example absolute paths and epic with the seat's values. Keep the final separator so all SDK flags reach Claude. Use the same T3 data directory as the running server.

```sh
#!/bin/sh
exec /opt/machinery/bin/python -I -m lu_machinery.session_streams.t3_code \
  --stream epic:491 --database /srv/machinery/streams.sqlite3 \
  --project /srv/seat/project --t3 /opt/t3/t3 \
  --claude /opt/claude/claude -- "$@"
```

Start the conversation with `t3 thread start` using the Claude provider. Use the default `claudeAgent` instance and a thread created through the CLI. Keep hooks enabled in Claude's effective settings. The wrapper adds the same blocking command to UserPromptSubmit and PreToolUse with a three-second timeout. Claude's [hook failure policy](https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails) covers missing commands, crashes and timeouts. A store read failure or a mismatched holder exits 2. Leave ordinary providers and tmux launchers on their existing paths.

The seat provider loads Claude user settings and the launch settings supplied by T3. Project and local settings are excluded because a writable project could disable every hook. Place required host policy in trusted user or managed settings before opting in.

## What holds the seat

The wrapper checks the exact `mcp:<uuid>` in both `t3 thread show` and the project's `t3 thread list`. It binds the UUID to the store's app-thread task and the Claude session ID to its instance. It checks the turn, provider and timestamps. Each read pair must finish within ten seconds. An idle conversation may have an old last activity time. A new launch needs a recent running turn.

After the first launch, run the keeper in a separate operator process outside T3's provider tree. Set `T3CODE_THREAD_ID` in that process to the thread ID printed by `t3 thread start`.

```sh
/opt/machinery/bin/python -I -m lu_machinery.session_streams.t3_code \
  --stream epic:491 --database /srv/machinery/streams.sqlite3 \
  --project /srv/seat/project --t3 /opt/t3/t3 \
  --keep "$T3CODE_THREAD_ID"
```

The keeper reads T3 every minute and renews the exact 900-second lease. The timing settings live in `lu_machinery/config/t3_seats.yaml`. The keeper follows fresh provider sessions in that conversation and stops on replacement by another conversation or expiry. A missing or contradictory answer cannot renew the lease. Settled conversations and turns stopped by the owner keep their seat. A new message can wake a settled conversation. An archived conversation stops renewal and closes after drain. T3 omits archived conversations from the project list, so the keeper requires the matching archived thread in `show` and its absence from `list`.

An unanswered question can leave the turn running with a pending request. The keeper renews that turn and a failed turn with no active run. A transient preparing, queued or starting state can miss a renewal. The keeper retries with a fresh pair of readings before expiry. Unknown states supply no proof.

The gate blocks `delegate_task` because stopping a coordinator would also stop its delegated tasks. It also blocks `t3_thread_organize` with `archive` for any conversation holding a seat in the store. Settling stays available.

The store records `open` before Claude starts. A Linux subreaper waits for Claude and every descendant, including a detached command, before marking the session `rolling`. A resume returns the same holder to `open`. A fresh turn with a new Claude session ID needs an advanced T3 run and a drained predecessor. The store checks the predecessor again inside the recovery transaction and advances the generation and fence together. Each hook checks the current store row, the full launch identity and the remaining TTL.

## Hand-over and recovery

Use `t3 thread send <thread> --fresh <message>` after the previous turn has ended. If the launcher cannot establish drain during recovery, it refuses the successor and reports the seat to claude-cto through Fleet. The old command can finish. A later prompt or tool needs a valid lease.

Inspect the stream with `python -I -m lu_machinery.session_streams --db /srv/machinery/streams.sqlite3 handoff-status --stream epic:491`. A killed keeper lets the lease expire. A drained holder can then give way to a fresh session or an ordinary remote claim. A crashed supervisor can leave `open` behind. Expiry alone supplies no evidence that the commands ended. Escalate that seat to claude-cto with the stream and the supervisor evidence. The operator's force-release is available after a recorded drain. To disable the integration, have the operator release a drained seat, confirm release and restore the provider executable before the next start.
