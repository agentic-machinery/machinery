# T3 Code v0.1.18

Start with the [rollout plan](plan.md) for the order, approval decisions and conditions for moving a seat.

- The [owner](owner-guide.md) connects and answers questions. The [guard](../runbooks/t3-code-seat-move.md) handles returns through `lu_machinery/ops/seat_move.py`.
- The [CTO](cto-guide.md) and [coordinators](coordinator-guide.md) follow the move above, [seat gate](../runbooks/t3-code-seats.md) and [waker](../runbooks/t3-code-waker.md). All module paths below start in `lu_machinery/`.
- Both seats depend on `session_streams/t3_code.py`, `hooks/t3_seat_gate.py`, `config/t3_seats.yaml`, `fleet_comms/t3_waker.py`, `fleet_comms/seat_wait.py` and `config/fleet_communications.yaml`.
- [Workers and reviewers](worker-guide.md) follow `dispatch.py` and `orchestration/dispatch_settle.py`. A placed worker can have its own conversation through the [worker layer](worker-layer.md) in `dispatcher/t3_backend.py`. [Build decisions](build-on-it.md) depend on all these paths.
- Source names resolve under [user docs](https://github.com/pingdotgg/t3code/tree/v0.1.18/docs/user), [numbered internals](https://github.com/pingdotgg/t3code/tree/v0.1.18/docs/internals) or [server source](https://github.com/pingdotgg/t3code/tree/v0.1.18/apps/server/src). At each upgrade compare [releases](https://github.com/pingdotgg/t3code/releases) since the previous pin and retest the checksum-verified Linux archive in an empty home.
- Tried offline. Repeat `t3 --version`, `t3 --help`, `t3 status --json`, `t3 connect status`, `t3 policy show` and `t3 policy check policy.json` with the candidate policy.
- Repeat `t3 thread --help` and each subcommand’s `--help`. Tried `start`, `list`, `show`, `configure`, `send` with and without `--fresh`, `settle`, `unsettle` and `t3 usage limits`. Help passed. Actual requests correctly refused without a server.
- **Not tried** with live accounts, devices, seats or services. On an isolated trial repeat the guides, including alert, question, wake, Stop, drain, reboot, restore and rollback before promotion.
- Machinery commands are **not tried** against live state because they require an assigned seat and can change it. Help was checked in scratch, including the move and waker from the checkout. The seat move needs a runtime that includes it.
