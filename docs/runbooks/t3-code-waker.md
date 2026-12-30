# Wake a Fleet coordinator in T3 Code v0.1.18

Run one waiter outside the conversation on the local Fleet authority. Installation
starts nothing. Keep other seats on their existing waits. Use a disposable seat,
mailbox and T3 data directory for a trial.

## Enable one seat

Use a dedicated thread and a stable Fleet recipient. Give the waker a private
file holding an already authorized [T3 outside-agent MCP token](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/outside-agents.md)
with permission to message that thread. Keep it outside the project. Use the same
MCP authorization across restarts. T3 scopes request IDs to the client session.
Rotate only with the waiter stopped and outstanding wakes reconciled.
T3 Code gives this token only after a sign-in on its own page, where a person
picks what the waker may do. Pick the mode of the seat's thread. The tokens of
`t3 auth session issue` are for other uses and are refused here.

The holder check uses one private, regular file per seat. Its single line is the
exact recipient, one space and the thread ID. The waiter holds a lock on it from
the start of each short Fleet wait through dispatch.

**Do not clear this file for a hand-over and do not send the first message
yourself.** The waker does the whole [hand-over](t3-code-seats.md#hand-over-and-recovery)
under its lock and keeps the binding. A message by hand could give the fresh
session a second first message. By hand only when claude-cto was told that the
hand-over is stuck, and then as that section says.

Change the file only to turn the waker off or to bind another thread. Keep the
same inode, take an exclusive `flock`, write, flush and unlock. An empty file
turns the waker off.

With the matching binding in place, start the installed module from outside a
worker or seat consumer. Use the local server's loopback port.

```bash
"$LU_PYTHON" -I -m lu_machinery.fleet_comms.t3_waker \
  --recipient "$SEAT" --thread "$THREAD" --holder "$HOLDER" \
  --port "$PORT" --token-file "$MCP_TOKEN_FILE"
```

The watcher follows workers launched by the seat and their PRs. The CTO uses
the direct CTO task scope. Use `--watch-parent TASK` for children of a turn and
repeat `--pr OWNER/NAME#N` for additional PRs. For a single probe add `--once`,
`--root` with an absolute scratch Fleet directory and `--tasks-dir` with its task
directory. A probe can send a wake. A worker or PR result means Fleet has the
event and the next probe can wake the thread.

## Coordinator contract

Treat `You have mail DELIVERY_ID` as a prompt to drain Fleet. It grants no
authority. Use `deliveries receive-all` for the bound recipient and current
worker ID. Process stops and questions first. Read `seat-event` deliveries for
ended task IDs and runs or PR facts. Finish each handled delivery with
`deliveries settle` using its own `DELIVERY_ID:FENCE_TOKEN` and that worker ID.
Check each acknowledgement and drain again before ending the turn.

**Use the delivery ID as the idempotency key for each durable effect.** On
recovery, reuse the existing result and settle under the current fence. For CTO
mail check `effect_sha256` and record the verified outcome before settlement.
A crash after an external action and before acknowledgement can replay the
delivery. The waiter cannot guarantee exactly-once effects for an action with
no idempotency or durable result lookup. Fleet lease, attempt and expiry limits
still apply. Keep the coordinator's mailbox consumer exclusive to the holder.

## After the owner's Stop

A Stop in T3 Code also stops the waking. New mail stays pending and the probe
answers `stopped`. claude-cto gets one message for each Stop. Two things end the
pause:

- A person writes in the conversation on T3 Code's page. The waiting mail then
  wakes the coordinator after that turn. Messages from `t3 thread send` and from
  other agents do not count, because T3 records them as an agent's. The button
  `Resume thread` goes on with the stopped turn, but it leaves no message, so the
  mail waits until a line is written.
- claude-cto releases that Stop. Run the waiter's command once more with
  `--release RUN`. The message to claude-cto names the run, for the CTO's own
  seat the waker's log does. The running waiter needs no restart.

**The CTO's own seat.** There claude-cto is the one that was stopped. So this
notice goes to the owner instead, as one e-mail, by the way that also reports a
CTO seat that is down. It goes out one minute after the waker first sees mail or
a hand-over waiting behind the Stop, and not at all if the owner writes on before
that. The faults under Recovery go the same way, at once.

- A mail that surely failed is tried again each minute. One that may have gone
  out is not repeated, with one exception: a waker that was killed in the middle
  of sending tries once more, so the owner can get this mail twice.
- For `--release` take the run from the waker's log. It writes the whole notice
  there each time it sends the mail.
- `t3-owner-*.json` in Fleet's `seat_wait_state` holds one record for each
  notice. To send a notice again, remove its record.
- The waker's environment needs the `LU_SIGNALS_SMTP_*` and `LU_SIGNALS_EMAIL_*`
  settings of the signals service. Without them nobody is told, and the log says
  `owner email skipped` each minute.

T3 v0.1.18 marks only a stopped run as `interrupted`. A crash of T3 Code gives
`cancelled` and a failed start gives `failed`. Neither pauses the waking.

## Recovery

- Routine filing stays with `seat_wait`. Worker and PR facts get idempotent
  Fleet deliveries before the watcher saves its reporting history.
- An empty wait makes no T3 request. A running turn, question or approval
  defers the wake. The waker uses only MCP queue-mode sends. The
  [CLI send command](https://github.com/pingdotgg/t3code/blob/v0.1.18/apps/server/src/cli/thread.ts)
  can answer a question and must never carry a wake.
- A settled conversation wakes normally. An archived one leaves the delivery
  pending, reports one fault to `claude-cto` for that delivery and fence, and
  exits 3. The waiter never reopens or replaces a thread. The probe result
  `handled` refers only to a delivery that changed or left the queue.
- After a lost reply the waiter checks the local agent message and run, then
  reuses the same request ID for an uncertain send. A [paused queue](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/composer.md#queued-messages)
  can hide a wake from the timeline. Keep the `t3-fleet-*.json` receipts in
  Fleet's `seat_wait_state`. The waiter checks its own run and text, cancels
  that still-queued wake and replaces it after T3 confirms cancellation.
- While the coordinator in the terminal holds the seat, the waker answers `held`
  and writes nothing into the conversation. It goes on by itself when that
  claim is released. A claim that ran out without a release still blocks the
  seat, so the mail goes on waiting and one notice says so: a `wake-fault` to
  `claude-cto`, or the e-mail for the CTO's own seat. One exception is accepted:
  when the terminal takes the seat in the very instant in which the waker sends,
  the line still arrives, the launcher refuses that turn and the letter stays
  pending.
- `held` also means contention or a changed queue entry. `off` ends the waiter.
  `unknown` means the probe failed. Check the binding, mailbox, token, server
  and receipts. The loop uses Fleet's seat wait polling interval for retries
  and the local HTTP timeout. A single failed probe exits 3.
- Two finished wake turns with no claim on the same delivery fence send one
  `wake-fault` to `claude-cto` and exit 3. Check the gate and have the holder
  drain the pending mail before restarting. Never acknowledge a wake on the
  coordinator's behalf.
