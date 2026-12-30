# Trial of one coordinator in T3 Code v0.1.18

Only the guard runs these commands, on a provisioned server. Merging enables nothing.
Keep the old launcher available. Start with a test seat and move the CTO last.

**Not usable yet.** The adapter `/usr/libexec/lu-seat-control` does not exist, and this program
stops a system service `lu-t3-seat@.service`. A seat really runs as the user service
`lu-t3-seat-<epic number>.service` of the [seat launcher](t3-code-seats.md). Both must match first.

## Before the trial

The server role must give only the guard and timer access to the private, durable
`seat-move/$seat` directory under the configured state root. Put the new, nonempty `handover.md` there.
Use synchronized UTC. Require all of the following before granting access.

- A boot-enabled `lu-seat-move@.timer` per seat, with a persistent calendar tick
  every second, accuracy at most one second and no jitter. Its matching oneshot
  `lu-seat-move@.service` runs the **state --tick** command below, including after boot.
- An isolated `lu-t3-seat@.service` per seat with control-group shutdown.
  No other work may share that service.
- A trusted local `/usr/libexec/lu-seat-control` adapter for gate, keeper and mail.
  It must fence both launchers across reboot, check the exact stream lease,
  and deduplicate actions and local deliveries by seat, check number and operation.
  For `cto` it controls `lu-cto.service` and its scopes. For `turn` it drains the
  dispatch turn and can resume the saved orchestrator route. Never force a lease.
  Recovery must work with T3 Code and provider access disabled.

## Commands

Set the registered stream and use the check number printed by the first command.
A note older than ten minutes, unfinished mail, an open owner question or a failed
return rehearsal means stop. Fix the cause and run a new check.

```bash
seat=epic:999999
run_seat_move() { "$LU_PYTHON" -I -m lu_machinery.ops.seat_move "$seat" "$@"; }
run_seat_move check
read -r number
run_seat_move move go "$number"
run_seat_move state
run_seat_move back
```

Run **back** only to cancel or restore. The timer alone runs
`"$LU_PYTHON" -I -m lu_machinery.ops.seat_move "$seat" state --tick`.

Only `moved` confirms the note, lease, unpredictable reply and mail.
The deadline is Unix time in seconds. A missing start reply means wait for lookup.
Never start a second thread. At expiry the timer restores the old seat.
On alarm keep both launchers fenced and inspect the service and lease records.
The timer retries until `returned` confirms the old holder and delivery to claude-cto.
