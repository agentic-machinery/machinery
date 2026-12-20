# Dispatch placement settings

With `LU_PLACEMENT_SETTINGS` unset, the dispatcher reads `placement.json` from the state
root in the host binding. Without a host binding, it uses the state root configured by
`LU_STATE_ROOT`. Set `LU_PLACEMENT_SETTINGS` to an absolute path to select another file.
An explicitly empty variable keeps placement off.
Coordinator turns and local write workers inherit this override, including an empty
value, so their child dispatches and reviews use the same setting. Set the override
in the environment of each top-level dispatcher, including the ready queue.

The settings file must be a regular file owned by the dispatcher user or root, with
group and world write permissions disabled. When the default file is absent, ordinary
dispatch stays on main and an explicit peer request fails with `placement_disabled`
and the path checked. An invalid settings file or an override pointing to a missing
file fails with `placement_settings_invalid`.

With `settings.enabled` set to `true`, add `--server <peer> --dry-run` to a dispatch command
to verify that the peer is eligible.
A successful plan shows the peer in `placement.server`. The dry run creates no task or
worker reservation.

Automatic placement keeps workspace writes with `--branch` or `--pr` on main.
Taking over a branch needs ownership and earlier task records. A read-only review
can still name its branch and PR.

For eligible public work, stage files before dispatch in the task store under
`<task-id>.inputs/`. Refer to them in the brief as
`$LU_TASKS_DIR/<task-id>.inputs/path`. On the peer, this variable and the dispatch
context point to this launch's private directory. A write worker can read its
original owned paths in `$LU_TASKS_DIR/task.json`. The relay still supplies the
authoritative scope and later grants for the commit and push checks.

Placement accepts up to 128 readable, single-link regular files and 256 directories.
Use normalized relative paths up to 32 components and 3072 UTF-8 bytes. Links,
special files, unsafe names and unreadable entries keep the task on main. The
upload budget covers all files, the prompt, specification, manifest, output schema
and bound AGY inputs together. An unsafe or oversized tree makes an explicit peer
request fail with `placement_requires_main`. An empty directory leaves placement
unchanged. A change to staged files after admission stops the launch. The peer
checks each file's size and digest before exposing read-only copies.

The peer reports CPU available after one-minute load and available memory. Placement
checks these against the configured class reserves, accounting for the runner memory
reserve. A busy main does not apply its local worker load or memory checks to a
peer run. Main still enforces the release controls, account and meter checks and
the peer's worker limit.

Each placed task records the absolute settings path selected during admission. The
supervisor and recovery commands use the recorded path even if the override is unset
in the shell running them. Keep that file available while any task that uses it can
still need recovery.

## Fleet Comms from a peer

The Fleet Comms authority store and the task store live on main. A write worker placed on a
peer reaches them through `lu_machinery.fleet_comms.peer_relay`, an SSH forced command on main.
The peer's key is authorized on main with one `authorized_keys` line:

```text
restrict,from="<peer address>",command="<main python> -I -m lu_machinery.fleet_comms.peer_relay --server <peer name>" <peer public key>
```

`<peer name>` is the peer's name in `placement.json`. On the peer, set `LU_FLEET_COMMS_RELAY`
to the ssh host alias that reaches main with that key, in the environment the peer's units start
with. The alias's per-user ssh configuration holds the key, `IdentitiesOnly` and main's pinned
host key. When that file exists (`LU_FLEET_COMMS_SSH_CONFIG` if set, otherwise `<pw_dir>/.ssh/config`
from the user's passwd entry so a sandbox changing `HOME` still finds it), `peer_relay` verifies
OpenSSH's owner and mode rules (regular file, owned by the caller or root, not group- or
world-writable, because `ssh -F` skips that check on the top-level file) and passes `-F <config>`
so `ssh` ignores `/etc/ssh/ssh_config` (which fails owner checks inside unprivileged user
namespaces where root-owned files appear as `nobody`). When the default file is absent, `ssh`
runs without `-F`; a config file with bad owner/permissions or an invalid/missing explicit
`LU_FLEET_COMMS_SSH_CONFIG` override fails closed with `relay_ssh_config_invalid` or
`relay_ssh_config_missing`.
A placed write launch refuses to start its provider with `placement_write_relay_missing` when the
variable is unset, and with `placement_write_push_guard_missing` when the first `git` on the
provider's `PATH` is not the agent git shim (`lu_machinery/agent_runtime/shims/git`), which runs
the pre-push privacy scan. The launch passes the alias to the worker, so these Fleet Comms
commands on the peer go to main instead of the peer's own store:

- `channel publish`, as a plain message (no `--kind` other than `message`, no `--deadline-at`)
  to `claude-cto` or the task's own dispatcher;
- `deliveries receive`, with `--recipient` and `--worker-id` both the task id and the default
  lease and attempts;
- `deliveries ack`, of a delivery addressed to the task, without `--acknowledgment-artifact-id`.

The worker's pre-push owned-path check reads the task's owned paths and grants from main through
the same relay (`LU_PLACED_WORKTREE` binds it to the worker's checkout on the peer). Its review
tooling (`resolve-reviewer`, the verdict recorder) resolves the worker's own commits the same way.
Main serves no other task's record, so on the peer a commit by any other task stays unresolved
and review refuses with `AUTHOR_UNRESOLVED`. Dispatch a worker that continues a pull request
with other tasks' commits (`--branch`) on main.

For review, the relay verifies the live task, repository and PR on main before
loading the checkout settings from main's host binding. This covers the default
product and registered sibling checkouts even when the command starts without
shell settings. A binding that fails validation returns
`relay_review_host_context_unavailable`. Resolve the reviewer before checking
the round budget so the pinned PR commits are available to the read-only budget
check on main.

`--root` keeps a command on the store it names. A publish body is at most 64 KiB and must arrive
within 60 seconds. Main then takes the task's state lock, the lock settlement takes, and accepts
the request only for a task that is live (`spawning` or `running`), not yet settling, and placed
on that peer. The request runs while the lock is held, so nothing relayed lands after settlement
begins; its reply is sent after the lock is released. The task id is the sender of a publish and the recipient and worker id of a receive or
ack. A refusal prints `{"error": <code>, "content_included": false}` and exits 3:
`relay_task_not_placed_here`, `relay_task_unreadable`, `relay_request_invalid`,
`relay_recipient_refused`, `relay_delivery_not_owned`, `relay_body_too_large`,
`relay_body_timeout` or `relay_body_invalid`. An invalid or missing explicit `LU_FLEET_COMMS_SSH_CONFIG`
override fails closed with `relay_ssh_config_invalid` or `relay_ssh_config_missing`. A failed ssh
connection is `relay_unreachable` (or `relay_review_unreachable` for review verbs), keeping ssh's
own message. When main refuses a relayed review dispatch, the reply carries the dispatcher's
registered reason (and `defer` / `retry_after_s` in whole seconds for deferrals such as meter
cadence or release holds) without unchecked text, host paths or account labels. Every other answer
is the ordinary command's output and exit status.

## Placement by measured load (proposal for #2960)

An eligible peer currently wins even when the local host has more room.
A comparison needs a live sample from each candidate, including the local host.
Use the existing placement planner, admission reservation and Monitor capacity
view. Keep the existing worker memory accounting, limits and coordinator scope.

### Selection

1. Preserve private input and repository restrictions, coordinator and class
   eligibility, explicit pins, manual-only peers, quarantine, staged input,
   protocol, Sources health and resource checks. Apply these before ranking.
   A pin restricts the candidate set. Local-only work still observes the band
   when placement is enabled. Disabling placement keeps local admission intact.
2. Sample CPU count, one- and five-minute load, available memory, active worker
   count and current CI CPU use. Derive CI cores from the change in the runner
   slice's cgroup v2 `cpu.stat` usage over a measured interval. An absent slice
   on a working hierarchy is idle. Reject unusable or stale samples. Host load
   already includes running CI jobs. Use
   `max(load1, load5, runner_cores) / cpu_count` so a new CI spike counts
   immediately without adding it twice.
3. Validate configurable lower and upper edges (defaults 0.6 and 0.9 per CPU).
   Select the greatest positive difference between the upper edge and load.
   This prefers any host below the lower edge over one inside the band.
   Break ties by fewer active tasks, more available memory and stable identifier.
   Keep CPU fit, memory floor, PSI and all other hard admission gates.
   Record the measured inputs and any explicit force decision. Force can skip
   the band wait but grants no new exemption from existing protections.

### Waiting and recovery

When load leaves no room on otherwise eligible hosts, wait before creating
a worker or holding resources. Use a short locked section for ordered waiter
tickets in placement state. Prioritize coordinator turns and formal reviews
that unblock active work, then ordinary requests. Within each tier use FIFO
among waiters that can use the available host. New arrivals respect the queue.
Re-evaluate fresh measurements on a bounded cadence outside admission locks,
then recheck under serialization before reserving. Stop on cancellation or
a hard failure. Dry runs only report the decision.

A relayed dispatch must not sleep through the transport deadline or hold
a parent lock while waiting. Return a specific pre-launch waiting signal
to the caller, which continues the same ticket after a bounded delay.
Expire abandoned tickets. Never retry a lost response or a possible launch.
Keep task bodies out of the queue. Expose measured load, band, sample age,
queue depth and forced starts through the existing capacity view with
caller visibility controls. Mark missing or stale observations explicitly.

### Rationale and proof

[Kubernetes scheduling](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduling-framework/)
separates filtering, scoring and reservation. [Nomad scheduling](https://developer.hashicorp.com/nomad/docs/job-scheduling)
shows the tradeoff between packing work for density and spreading it.
Here the objective is spare capacity across eligible hosts.
[Kueue's BestEffortFIFO](https://kueue.sigs.k8s.io/docs/concepts/cluster_queue/#queueing-strategy)
orders by priority and age while allowing work that fits past a blocked request.
The [kernel cgroup interface](https://docs.kernel.org/admin-guide/cgroup-v2.html)
defines the cumulative CPU counter.

Test both directions of overload, recovery from saturation, simultaneous
waiters, interrupted calls, runner spikes, private work and unhealthy Sources.
Verify Monitor output and forced starts. Keep live calibration and post-install
measurements separate from simulated placement results.
