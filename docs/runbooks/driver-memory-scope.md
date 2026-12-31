# Driver and interactive session memory scopes

Every real launcher session enters a unique scope in the user manager's
`lu-driver.slice` before rules loading, provider preparation, deploy, rollover
import or lease acquisition (#9624). That covers every driver route (normal,
untrusted and governor), every interactive and compatibility wrapper
(`start-claude.sh`, `start-codex.sh`, `start-gemini.sh`) and
`lu_machinery/start-bio-driver.sh`. Driver units are
`lu-driver-<provider>-<lane>-<uuid>.scope`. Interactive units are
`lu-interactive-<provider>-<label>-<uuid>.scope`, where the label names the
invoked wrapper (`claude`, `codex`, `gemini` or `bio`), so a journal OOM record names the session's route.
Interactive sessions get the same limits in the same slice as drivers; there is
no separate sub-slice. Lease claim and renewal, rollover import, adapter
prelease, provider canary and supervisory start-failure publication stay
driver-only, whatever an interactive session inherits. Help and dry-run do not
contact the manager.

`lu_machinery/lib/driver_scope.sh` is the single per-session configuration point. It
sets `MemoryHigh=`, `MemoryMax=` and `MemorySwapMax=` from the deployment's
configuration (see [Limits are set per deployment](#limits-are-set-per-deployment)),
with explicit `OOMPolicy=continue`. Limits are read back from the actual cgroup; unit ID,
ControlGroup, Slice, ActiveState and OOMPolicy must agree. Re-entry requires the
same launcher PID and verified unit. A nested launch gets a new UUID and scope.

Interactive and bio launchers replace themselves with `exec systemd-run
--scope ...`. Systemd executes the entry helper in the same process; the helper
replays the wrapper, which replaces itself with the provider. There is no
additional launcher waiter, relay or status collector. Providers may create
children. Drivers retain the outside waiter and the inner launcher that
supervises the provider, renewal and lease cleanup. Both paths preserve the
terminal, stdin, process group and replay arguments.

After collecting the driver's child status, the outside waiter synchronously
cleans its own UUID scope. If it is still active, the waiter uses bounded
`systemctl --user kill --kill-whom=all` calls to send TERM to that scope's
remaining processes, then KILL after a two-second grace, and stops the scope.
The short grace applies only after the child exits. Unit stop properties stay
unchanged, so external stops of a live agent retain the manager's existing
grace for the launcher's fenced lease close. Background tool
shells cannot keep the old scope active and hold a context_guard relaunch
(#12845). Children that change process groups remain covered. Jobs launched
in separate `systemd-run --user` units belong to those units and keep running.
Interactive scopes retain their direct-execution lifetime.

The waiter's existing INT, TERM and HUP traps collect and forward signals, so
those exits reach the same cleanup after the child is reaped. Cleanup preserves
the collected status and the existing forwarded-signal status rules. The stop
clients and the initial/final state queries each have a one-second hard timeout.
An already collected, inactive scope needs no further cleanup. A final state
other than inactive emits `DRIVER_SCOPE_CLEANUP_FAILED` without changing the
child's status. Such a failure does not prove the scope empty; context_guard
continues to hold a relaunch while the predecessor scope is active or unreadable.

Preflight and containment verification refusals return 6 with typed
`DRIVER_SCOPE_REFUSED reason=...`. An interactive `systemd-run` failure before
helper entry instead returns systemd's diagnostic and status, without
normalizing it to `scope-start-failed`/6. Verification inside the entry helper
still refuses with a typed reason and exit 6 before any provider execution.
There is no unbounded override. Restore the user manager/bus and install the
unit; do not bypass this boundary. The helper derives a missing runtime directory only from the current
user's owned logind directory and bus socket. Headless tool shells, cron and
service callers must have access to that user's manager; an inaccessible manager
is a refusal. Before starting a scope, `lu-driver.slice` must report both
`LoadState=loaded` and a non-empty `FragmentPath`. A loaded implicit slice with
no unit file is refused as `slice-not-installed` before preparation or lease
acquisition.

Admission refusals keep their own codes and come before any manager contact:
usage errors (2), certification and Muse refusals (4), uncertified Gemini driver
models (4) and the Claude weekly cap (7). Refusals after entry,
such as an adapter preflight, keep their codes too, but run inside the scope.

## Entry, replay and identity

Entry starts `systemd-run --scope`, which runs the entry helper and then
replays the wrapper the caller invoked, with the caller's arguments byte for
byte. The wrapper is the invoked script itself, resolved inside the checkout and
checked against the tracked allowlist in `driver_scope.sh`, never a name derived
from the provider: `start-claude-cto.sh` must not become `start-claude-driver.sh`, which selects
another route. Arguments a wrapper adds itself (the CTO lane,
the bio agent) are kept out of the replayed arguments, so the replayed wrapper
adds them exactly once.

For the epics seat, only the CTO service can start the wrapper. The wrapper
checks the current service invocation and the parent pane. The service
starts tmux under a separate scope so the shared terminal server can outlive
the CTO. At shutdown it collects the exact CTO session and both providers'
epics driver scopes, including tools. Dispatched workers have separate scopes
under `lu-dispatch.slice`. A surviving driver scope prevents a new start.

The entry helper verifies the unit against the launcher's validated mode; the
replayed wrapper verifies it again against its own mode, provider and label.
Typed refusals: `entrypoint-not-allowlisted` (a copy, alias or other script
calling the shared core, which cannot be replayed; this includes an interactive
Cursor session, which has no tracked wrapper), `entrypoint-mismatch` (a
tracked name running another provider or mode), `mode-mismatch` and
`identity-mismatch`.

## Signals and the terminal

Drivers: INT, TERM and HUP traps only record the signal. The wait loop forwards
recorded signals in order, outside the timed read, checking whether the child
is still running at forwarding time, up to about 0.1 s later. A forwarded
signal selects the conventional status (130, 143 or 129). If the child exits
zero by itself before forwarding, its status stays zero rather than becoming
130 for a recorded INT. The driver waiter ignores
SIGQUIT and neither relays it nor synthesizes status 131. An inner command may
restore or trap SIGQUIT; the waiter preserves that command's own status.

Interactive sessions preserve direct-execution signal delivery and the
provider's own exit status. Signals sent to the launcher PID reach the provider
at that same PID. Group signals reach the provider once, without a second
launcher relay. Keyboard INT/QUIT, window resize and terminal suspend/resume
reach the foreground job. Signals inherited as ignored remain ignored, as with
direct execution; direct exec does not reset inherited dispositions.

Interactive sessions no longer emit `DRIVER_SCOPE_EXIT mode=interactive` on
stderr or to the journal. Its timestamp, recorded signal and provider status
are no longer recorded there. Systemd's unit records remain available for OOM
attribution but are not an equivalent provider-status record. Driver exit
logging on stderr and in the journal is unchanged.

The driver waiter never blocks in `wait` while its child runs: a trapped signal
that interrupts `wait` as the child exits makes Bash drop the child's status
(a later `wait` reports 127). It polls the child's process state with a timed
read and collects the status only after the child has exited. The INT, TERM
and HUP relay traps remain installed until the waiter exits. A late trap still
records the signal, but forwarding skips an exited child. Recording alone
does not change the collected status or the last forwarded signal, including
during exit logging. Interactive sessions have no
collector whose completed status can be overwritten.

A terminal Ctrl-C reaches a driver's provider once. The provider shares the
terminal's foreground process group, so the kernel delivers that INT; the
supervisor shell records it and closes the lease but does not send it again.
It relays INT only to a provider outside the terminal's foreground group (for
example with no controlling terminal). An INT recorded before the provider
subshell forks stops that subshell before it starts the provider.

Driver residuals remain owned by DevOps. An INT sent to the supervisor alone
(`kill -INT <pid>`) while its provider is in the terminal's foreground group
is treated as a Ctrl-C and not relayed: the supervisor waits for the provider
to exit, as Bash does for its own foreground command. A Ctrl-C in the moment
between the provider subshell's fork and its signal reset is not relayed and
reaches no provider; the supervisor then waits for the provider to exit.
Driver group HUP/TERM can also be duplicated by the relay. A driver
started with INT ignored cannot trap and relay that INT. A provider that
suspends only itself can leave the driver waiter running until a second Ctrl-Z;
this remains untested with a real TUI. Real interactive provider TUIs also
remain untested; synthetic terminal tests cover the direct exec mechanism.

## Nesting

A launch from inside a driver or interactive scope gets a new sibling scope in
`lu-driver.slice`; its memory then counts against its own scope, not the
parent's. A launch from inside `lu-dispatch.slice` is refused as
`inside-dispatch-slice` before any manager contact, so a worker cannot leave its
slice's cap; an unreadable caller cgroup is refused as
`caller-cgroup-unavailable`. Dispatch from an interactive session behaves as from
a driver: bounded worker scopes start, and the unbounded fallback is refused.

## Driver entry marker ownership

Interactive sessions enter without a marker and cannot encounter a marker-allocation
refusal. The following marker and failure-publication path is driver-only.

The waiting driver launcher opens separate read and write descriptors for the entry
marker and immediately unlinks its temporary name. The entry helper inherits
the write descriptor, writes `verified` after successful verification, closes
it, then replaces itself with the launcher. The waiting owner reads that exact
marker through its retained descriptor when the child exits. It preserves the
child's status even if a sibling removed or hid the former pathname.

Configuration or containment verification failures write a refusal marker and
exit 6; the waiting launcher preserves that refusal without publishing a
successor-start failure. An absent verified/refusal marker is
`scope-start-failed`. Only a supervisory driver successor with a captured
predecessor generation publishes that status, after refusal and before exit 6.
Interactive sessions never publish, even with inherited supervisor variables.
This path never prepares a provider, claims a lease, closes a lease, or retries entry.
See [supervisory wake status](session-supervisor.md#supervisory-wake-ownership-and-failure-status).

## Limits are set per deployment

The public tree carries no host sizing. Each deployment sets its own limits,
sized from measurements on that host, and keeps the numbers and the sizing
evidence in its private operations docs.

Per-session driver limits come from, in order:

1. the environment: `LU_DRIVER_MEMORY_HIGH`, `LU_DRIVER_MEMORY_MAX`,
   `LU_DRIVER_MEMORY_SWAP_MAX` (decimal bytes) and `LU_DRIVER_PYTEST_MAX_WORKERS`;
2. the deployment config file, `LU_DRIVER_SCOPE_CONFIG` or by default
   `driver-scope.env` in the machinery [user config directory](user-config-directory.md)
   (`$XDG_CONFIG_HOME/machinery`, else `$HOME/.config/machinery`, falling back
   to `learn-ukrainian` for one release while the new entry is absent). It holds
   `KEY=VALUE` lines with the same four keys and is parsed, never sourced. Other
   keys and malformed lines are ignored. Only an absent file ("no such file")
   means none; a present file that cannot be looked up, opened, or read
   completely refuses with `config-unreadable` rather than applying partial or
   built-in limits. Sandbox masking of the `machinery` user config directory
   (`$XDG_CONFIG_HOME/machinery` or `$HOME/.config/machinery`) in the AGY and
   native worker boundaries lands separately; wait for that release before
   moving host files into it;
3. built-in generic fallbacks. They are deliberately conservative and are not
   sized for any host, so a deployment that relies on them gets tight limits,
   not loose ones.

High must be positive and strictly below Max. Max cannot exceed the host's
physical memory (`MemTotal`) and swap cannot exceed Max, so there is no
unbounded override. Effective values are logged at scope entry. Use values
aligned to the host's memory page size: the kernel rounds unaligned values, and
exact read-back verification then refuses them as `limits-mismatch`.

Sizing rule for deployments: take the session upper bound plus the measured
child-workload cgroup peak (`memory.peak`) as the envelope, set `MemoryHigh` to
the envelope rounded up and `MemoryMax` to about one and a half times the
envelope, and keep swap small. Do not use swap to make the resident-memory
budget look sufficient. Re-measure `memory.peak`, `memory.swap.peak` and
`memory.events` for each new workload. Raising a per-driver ceiling does not
establish safe concurrency or a shared-pool cap.

## Install after review

From the reviewed checkout, in the operator's user session:

```bash
install -d -m 0700 "$HOME/.config/systemd/user"
install -m 0644 packaging/systemd/lu-driver.slice "$HOME/.config/systemd/user/lu-driver.slice"
systemctl --user daemon-reload
systemctl --user show lu-driver.slice -p LoadState -p FragmentPath
```

No enable step is needed: transient scopes activate the slice. No system unit,
linger setting, service unit or dispatch limit is changed. The accountable
driver installs after independent review.
The read-back must show `LoadState=loaded` and a non-empty `FragmentPath`;
`LoadState=loaded` alone does not prove that the unit file is installed.

`lu.slice` is the shared pool (#9624) and `lu-dispatch.slice` has its own cap.
The unit files in `packaging/systemd/` carry no memory or swap values: each
deployment installs a limits drop-in (`<unit>.d/10-limits.conf` next to the
installed unit) with its own `MemoryHigh=`, `MemoryMax=` and `MemorySwapMax=`.
Install the drop-ins and verify them with `systemctl --user show` **before**
installing a unit file without values, so the live limits never lapse. Install,
check and undo `lu.slice` only through the helper, from the reviewed checkout:

```bash
lu_machinery/ops/lu_slice_apply.sh check     # needs the limits drop-in; refuses (exit 4) if memory.current is above its MemoryMax, warns at or above MemoryHigh
lu_machinery/ops/lu_slice_apply.sh apply     # check, install the unit, daemon-reload, verify the cgroup files equal the drop-in values
lu_machinery/ops/lu_slice_apply.sh rollback  # lift the cap at once, remove the unit and control drop-ins, verify max
systemctl --user show lu.slice -p LoadState -p FragmentPath -p MemoryHigh -p MemoryMax -p MemorySwapMax
```

`check` and `apply` read the expected values from `systemctl --user show
lu.slice`, and refuse (exit 7, `limits-dropin-missing`) unless a
`lu.slice.d/*.conf` drop-in next to the installed unit is loaded and all three
values are finite. `apply` runs `check` first. A slice limit change via
`daemon-reload` updates the cgroup in place and does not restart or stop running
scopes. If the reload does not reach the live cgroup, `apply` falls back to
`systemctl --user set-property --runtime` with the same values.

`rollback` runs `systemctl --user set-property --runtime lu.slice
MemoryHigh=infinity MemoryMax=infinity MemorySwapMax=infinity` first, so the cap
lifts immediately, then removes the installed `lu.slice` unit, its limits
drop-ins and the `lu.slice.d` control drop-ins under both `systemd/user.control` locations (the
persistent one in the user config directory and the runtime one under
`$XDG_RUNTIME_DIR`), runs `daemon-reload`, and verifies that `memory.high`,
`memory.max` and `memory.swap.max` read `max`. Without removing the control
drop-ins, a runtime override would keep the cap in force until reboot. The
deployment tooling reinstalls the limits drop-in on its next run, so disable
that first if the rollback must stick.

Inside a driver or interactive scope, `lu_machinery/lib/driver_scope.sh` exports
`PYTEST_XDIST_AUTO_NUM_WORKERS` capped at `LU_DRIVER_PYTEST_MAX_WORKERS` (set per
deployment, conservative generic fallback; an inherited value from zero up to the
cap is kept), so `pytest -n auto` and `-n logical` stay within the cap. An explicit
`-n <number>` is not rewritten. CI does not enter a driver scope and keeps its
own worker count.

## CPU-time containment

**Status: APPLIED (#10735), 2026-11-02.** The CTO brief for #10735 approved the
ceiling after orphaned busy loops from one worker starved dispatch admission.
`packaging/systemd/dropins/lu.slice.d/20-cpu.conf` carries the keys. No script
installs it; installation is the manual step below.
Such loops, like every worker, run in the user manager's
`lu.slice/lu-dispatch.slice/lu-worker-<task>-<nonce>.scope`. Reparenting to PID 1
does not change a process's cgroup, so the quota on `lu.slice` holds them. (The
system manager's `lu.slice` and `lu-dispatch.slice` are empty placeholders: always
use `systemctl --user`.)

| Key | Value |
| --- | --- |
| `CPUAccounting` | `yes` |
| `CPUQuota` | `1200%` |
| `CPUQuotaPeriodSec` | `100ms` |
| `CPUWeight` | `50` |

Rationale: these are the reference values for the current host class. The host
sizing and the measured evidence behind them live in the private operations
notes (see "Limits are set per deployment"), not in this public tree.
`CPUQuota=1200%` with `CPUQuotaPeriodSec=100ms` is an average cap per period: the
slice and every descendant together may use up to 1.2 CPU-seconds in each 100 ms
window, a long-run average of twelve CPUs. It does not reserve any CPUs for
interactive services. On a host with more than twelve CPUs the slice can still
run on all of them at once until its quota for the window is spent, and is then
throttled until the next window. That quota (1.2 CPU-seconds per 100 ms, then
throttle) is the real cap. `CPUWeight=50` (default 100) is not a cap: it only
makes the slice yield CPU to its siblings while the parent cgroup is contended,
and does nothing when the parent has idle CPU. Re-measure before approval and
after any workload change.

Semantics: systemd percentages are per CPU, so `100%` is one CPU and `1200%` is
twelve. `CPUQuota` caps CPU time per `CPUQuotaPeriodSec` for the whole slice and
every descendant; it is not a load-average bound and not a thread-count bound
(many threads share the same quota). `CPUWeight` only matters under contention.
The memory limits are separate and unchanged.

**Do not touch the existing memory limits drop-in** (`lu.slice.d/10-limits.conf`).
Add only the new file beside it, and re-verify the memory properties after every
change, as below.

### Apply

First record the memory properties, so the verification can compare against them:

```bash
systemctl --user show lu.slice -p MemoryHigh -p MemoryMax -p MemorySwapMax
```

Then install the persistent drop-in. It is the only apply path; there is no
`set-property` trial, because a runtime control drop-in outranks the unit
directory and can mask a later `20-cpu.conf`.

```bash
install -m 0644 packaging/systemd/dropins/lu.slice.d/20-cpu.conf \
  "$HOME/.config/systemd/user/lu.slice.d/20-cpu.conf"
systemctl --user daemon-reload
```

`daemon-reload` updates the live cgroup without restarting or stopping scopes.

### Verify (effective values only)

Never judge from the drop-in text. Read what the manager and the kernel report:

```bash
systemctl --user show lu.slice -p CPUAccounting -p CPUQuotaPerSecUSec -p CPUQuotaPeriodUSec -p CPUWeight -p MemoryMax -p MemoryHigh -p MemorySwapMax
```

Expect `CPUQuotaPerSecUSec=12s`, `CPUQuotaPeriodUSec=100ms`,
`CPUWeight=50`, and `MemoryHigh`, `MemoryMax`, `MemorySwapMax` equal to the
snapshot recorded before the change. Then read the slice's cgroup: `cpu.max` is
`<quota> <period>`, and the apply-time expected line is `1200000 100000`;
`cpu.weight` must read `50`. On this host's systemd, `show` prints no `CPUAccounting`
line; a readable `cpu.stat` in the slice cgroup is the accounting check.

Containment proof, 2026-11-02: a bounded set of busy loops, more than the quota allows,
ran in a transient unit under `lu-dispatch.slice`. `lu.slice` stayed below its ceiling in
`cpu.stat`, `nr_throttled` grew, and Monitor `/api/health` stayed responsive. The unit was
inactive and no loop survived. Measurements stay in the private operations notes.

### Observe

Sample every 60 s for at least 24 hours of normal fleet operation and across a
controlled 10-worker pytest burst:

- `cpu.stat`: `nr_throttled` and `throttled_usec` (growth shows the ceiling bites);
- `cpu.pressure` (PSI) on the slice;
- test-slot waits (`TEST SLOTS: waiting`) and their duration;
- Monitor `/api/health` latency, which must stay responsive during the burst.

If a ceiling that contains the burst also starves interactive services, stop,
report the measurements and propose weights only.

### Rollback

```bash
rm "$HOME/.config/systemd/user/lu.slice.d/20-cpu.conf"
systemctl --user daemon-reload
systemctl --user show lu.slice -p CPUAccounting -p CPUQuotaPerSecUSec -p CPUQuotaPeriodUSec -p CPUWeight -p MemoryMax -p MemoryHigh -p MemorySwapMax
```

Remove only `20-cpu.conf`; the `10-limits.conf` memory drop-in is never touched.
Re-read the manager values and the slice's `cpu.max` and `cpu.weight`. They are
expected to return to the unlimited defaults: `CPUQuotaPerSecUSec=infinity`,
`cpu.weight` back to the default `100`, and `cpu.max` unlimited. On cgroup v2
`cpu.max` is `<quota> <period>`, so an unlimited slice reads `max 100000` (the
period is kept); compare the first field with `max` and treat `max <period>` as
cleared. The memory properties must equal the snapshot recorded before the change.

If the first field of `cpu.max` is not `max`, or if `MemoryHigh`, `MemoryMax` or
`MemorySwapMax` differ from that snapshot, stop and report to the driver; do not
add a runtime override.

## Death and admission behavior

`OOMPolicy=continue` prevents systemd from terminating every survivor after a
kernel OOM victim, but does not guarantee which process survives. If the
provider dies, the existing launcher closes its lease and preserves its exit
status. If the launcher dies, renewal stops when its owner is gone and the
existing TTL/expiry path recovers the lease; no early reclaim is introduced.
An interactive session has no lease; its exit status is the provider's.

### Per-worker cgroup memory caps (#2960)

For new workers on either server, the effective limit is the smaller of the
mode limit below and the server's configured ceiling. Main launches a scope in
`lu-dispatch.slice` and the peer launches a service. Both use
`dispatcher.admission.worker_scope_memory_limits`. A peer that cannot read
the mode applies the reader limit. Running workers, the shared pool and
admission reserves stay unchanged. Coordinator turns keep their configured
limit (8 GiB by default).

| Dispatch mode | Default `MemoryHigh` / `MemoryMax` | `MemorySwapMax` | `OOMPolicy` |
| --- | --- | --- | --- |
| `read-only` | 4 GiB / 4 GiB | 0 | `continue` |
| `workspace-write`, `danger` | 6 GiB / 6 GiB | 0 | `continue` |
| `orchestrator` | 8 GiB / 8 GiB | 0 | `continue` |

- There is no separate soft limit. With swap disabled, a lower `MemoryHigh`
  stalled a worker reclaiming anonymous memory for over a minute in the trial below.
- The deployment ceiling comes from `admission.worker_mem_cap_gib` in
  `admission_limits.json`, with overrides from the deployment env file and
  process environment (`DISPATCH_WORKER_MEM_CAP_GIB` and per-mode
  `DISPATCH_WORKER_MEM_CAP_<MODE>_GIB`). A malformed limits file keeps the
  last good settings or blocks launch if none exist. An invalid env cap
  blocks launch. Limits are aligned to the host page size.
- On managed hosts (where the host binding exists), uncapped plain `Popen`
  fallback is refused for every dispatch mode with `worker_memory_cap_unverified`
  (standalone checkouts and CI retain plain fallback when no user manager is
  available).
- Before starting any provider process, the supervisor reads back its own
  cgroup `memory.max` and `memory.swap.max`; any mismatch or unreadable cgroup
  refuses the launch with typed `worker_memory_cap_unverified` before provider
  execution.
- Immediately after spawning the provider child, the supervisor raises the
  child's `oom_score_adj` (+300, clamped to 1000, best-effort non-fatal) so
  the kernel selects the provider or runaway test child rather than the
  supervisor when the worker cap is hit. A supervisor that a worker's command
  dispatched first drops the higher score it inherited from that command.
- At settlement, the supervisor (and peer `ExecStopPost` seal) reads cgroup
  `memory.events` (`oom_kill`) and `memory.peak`:
  - If `oom_kill` increased and the provider failed (`failed`, `crashed`, or
    `no_deliverable`), the task settles `failed` with `kill_reason:
    worker_memory_cap_oom`, structured `worker_memory_oom` (`oom_kill_count`,
    `cap_bytes`, `peak_bytes`), and error `worker_memory_cap_oom: ...`.
  - If `oom_kill` increased while the provider succeeded (for example, a test
    child hit the cap and the provider recovered), the task preserves `status:
    done` and records `worker_memory_warning` alongside `worker_memory_oom`.
  - Peer settlement seals carry `"memory": {"oom_kill", "memory_peak_bytes",
    "memory_max_bytes"}`; older peer seals without `"memory"` remain backward
    compatible and import with `"unknown"` memory evidence.

### Worker memory trial on 29 December 2026 (#3993)

In three consecutive temporary scopes on the second server, one process tried to fill
6,000,000,000 bytes of anonymous memory in 32 MiB blocks. Each run checked the two
kernel limits and zero swap before allocating. On success it kept touching every
page until 65 seconds from start. The observer sampled the host and scope memory
PSI about four times a second and stopped an unfinished run at 100 seconds.

| High / max (GiB) | Time to fill 6 GB | Host `some avg60` before / peak / after | Scope peak `some avg60` |
| --- | --- | --- | --- |
| 8 / 8 | 2.57 s | 0.12% / 1.38% / 1.37% | 0% |
| 4 / 8 | Unfinished at 100 s | 1.28% / 5.96% / 5.96% | 53.32% |
| 6 / 6 | 2.60 s | 5.58% / 5.58% / 1.95% | 0% |

With the throttle set at 4 GiB, the process filled 4 GiB in 1.81 s. By the cutoff the
scope held only 4.43 GB of anonymous memory and had reported 34,555 high
events and no OOM kills. A long stall gives a worker little chance to recover.
A surviving worker can retry a smaller command after a hard limit. The 6 GiB limit fits this trial,
but the 7.34 GiB site build below needs more.

The host stayed under 20% in all three trials. The 60-second average carries
over between trials and includes unrelated work. These measurements cannot
guarantee the same result under concurrent load. In particular, 6 GiB is
6.44 decimal GB, so a 6.2 GB job can still fit under it.

Across the preceding seven days, 227 of 2,047 writers (11.09%) exceeded 4 GiB
and 72 (3.52%) exceeded 6 GiB. The latter counts were 35 of 1,225 on the main
server and 37 of 822 on the second. Of 6,857 readers, 30 (0.44%) exceeded
4 GiB, split 9 of 2,992 and 21 of 3,865. These are upper bounds on affected
runs. Peaks include reclaimable file cache and a killed command can leave its
worker running.

### Count workers stopped by the cap

Seven days after release, run this once on main with the installed interpreter.
Main stores settlements for both servers. Count each failed worker once by
finish time, including archived runs. A recovered command, a high peak or a
warning alone does not count. Coordinator turns have a separate limit.

```bash
"$LU_PYTHON" -I - <<'PYTHON'
from datetime import UTC, datetime, timedelta
from lu_machinery.dispatcher import store

end = datetime.now(UTC)
start = end - timedelta(days=7)
if not store.tasks_dir().is_dir():
    raise SystemExit("Task store unavailable")
runs = store.iter_tasks(status="failed", include_archive=True, strict=True)
print(sum(1 for run in runs
          if run.get("kill_reason") == "worker_memory_cap_oom"
          and run.get("orchestrator") is None
          and start <= datetime.fromisoformat(run["finished_at"]) <= end))
PYTHON
```

If the count exceeds three, request the larger plan for explicit memory
requests backed by admission reservations. A failed scan leaves the count unknown.

### One growing process of a write worker (#3162)

On 2026-12-24 one pytest process of one worker held 5.5 GB and a later one 8.1 GB. Both fitted under the
worker's cap of then 10 GiB, and the server swapped. Two limits now apply, on both servers, because both are
part of the release:

| What grows | Limit | What the worker sees |
| --- | --- | --- |
| A pytest process, or a process it starts | half of the worker's cap each, normally 3 GiB of its own memory (`RLIMIT_DATA`, set by `dispatcher/worker_site`). A run has at most two such processes | That test or fixture fails with `MemoryError` and a `memory limit` section. What it held is freed and the other tests go on. |
| Anything else: a script, a build, many processes together | the worker's cap, normally 6 GiB | If the kernel stops a command, every later Bash command of that worker starts with `MEMORY LIMIT: ...`. |

Both messages name the limit and say to run one test process at a time, by name.

- A test file that reaches the limit while it is imported gets the same section. As for every import error, pytest
  then runs no test unless it has `--continue-on-collection-errors`. A process that a test starts fails by itself, a
  Python one with its own `MemoryError`; the report of that test has no section.
- `dispatcher/worker_shell.bash` prints the second message. Bash reads it before each command of a write
  worker (`BASH_ENV`). It also sets the command's `oom_score_adj` to 1000, 500 above the provider's, so the
  kernel favors stopping a command. The score difference corresponds to half the worker's limit. The largest
  provider seen on 2026-12-24 had 0.24 GiB. The message comes with the next
  command, not with the stopped one: a trap or a waiting shell around a command changed how it started, ended or
  was cancelled. Shells below the outermost one are unchanged. A command under `sh`, or a script file started
  without `bash -c`, gets the limit but neither message nor higher score: such a script can be what starts the
  provider, as `cursor-agent` is.
- The worker's environment sets `SHLVL=1`. Without it bash takes a command whose input is a socket, as Claude Code's
  is, for a remote login and reads `.bashrc` instead of `BASH_ENV`. `worker_shell.bash` reads `.bashrc` for such a
  command itself, because a host can set variables there before the line that returns for a command.
- Coordinator turns get the same messages under their own limit. Read-only workers have only the
  4 GiB worker cap.
- A pytest started with `-I` or its own `PYTHONPATH` has only the worker's cap.

These historical measurements used the previous limits. They exclude file cache unless noted.

| Measured | Largest | Hit by the previous limit |
| --- | --- | --- |
| Test slots, main server, 7 days, 73 runs | 3.28 GiB | none at 4 GiB |
| Write workers, main server, 7 days, 718 runs | 9.60 GiB, then 8.88 and 7.17 | 2 at 8 GiB; whether they were honest is not recorded |
| kube-dojo site build (2302 pages), second server | 7.34 GiB: node 3.9 and pagefind 3.5 | none: it finished in 7.4 GiB |
| Learner site unit tests with Chrome, second server, stopped after 100 s | 1.35 GiB with file cache | none |
| Sources server | 0.12 GiB | none |

Two tighter choices failed in that trial. In 6 GiB the kernel stopped the honest kube-dojo build. A limit of 5 GiB per process
on every command stopped the same build while it used 2.5 GiB, because `RLIMIT_DATA` counts reserved memory and
Node reserves far more than it uses. Python does not, so only pytest has it.

The site build above can now hit the writer limit. Repeat the
kernel proof with `LU_RUN_WORKER_MEMORY_PROOF=1 .venv/bin/python -m pytest -q tests/dispatcher/test_worker_site.py`;
it needs a systemd user manager and uses scopes of 320 MiB.

Plain dispatch fallback inside a driver or interactive scope is refused with
`fallback-refused: inside-driver-scope`. No harness has a validated bounded
fallback exemption. Missing caller cgroup evidence also refuses fallback.
This caller check precedes `allow_fallback`, so missing or unverifiable cgroup
evidence can refuse fallback even outside a driver scope or hide an earlier
startup reason. Dispatch records these refusals as `dispatch_fallback_refused`
with `worker process was not started`, retaining the detail in `stderr_excerpt`.
Successful dispatch scopes continue under `lu-dispatch.slice`.

The launcher reports live parent `memory.current` and `memory.swap.current`.
Dispatch admission reads `memory.current`, `memory.max`, `memory.swap.current`
and `memory.swap.max` from the manager's actual slice cgroup on every sample.
It also checks the shared `lu.slice` pool (#9975): a new write worker is
refused when the pool's non-cache use (`memory.current` minus `active_file` and
`inactive_file` from `memory.stat`) plus the configured per-worker reserve
(`DISPATCH_WORKER_MEM_RESERVE_GIB`) would exceed `memory.high` (`memory.max`
only when `memory.high` is the literal `max`). The same rule holds for
`lu-dispatch.slice` inside the pool, which has a lower limit of its own (#2960). The
group with the least room decides, and the refusal names it with its limit. The
nightly data tier requires a fixed headroom: it subtracts non-cache use from the
systemd `MemoryMax` of `lu-dispatch.slice`, and then uses the same check of both
groups as admission, against `memory.high`. Without the cgroup files of `lu.slice`, or
with a `memory.high`/`memory.max` there that is neither a number nor `max`, the
check of both groups is skipped and the reason appears in the admitted line and in a
warning (admission) or on stderr (data tier). When `lu-dispatch.slice` has no limit
or no memory files, because no worker runs, `lu.slice` alone decides. When its files
exist but cannot be read, the start is refused as an unknown host reading.
New local workers also [wait at the worker start threshold](admission-psi-shadow.md#worker-starts-at-the-soft-limit-2960)
based on observed non-cache use of the inner group alone. That check changes
neither group limit and does not apply to test-slot claims or the nightly data tier.
Persistent charges therefore remain visible after a writer exits. Samples are
observations, not reservations or guarantees against concurrent growth.

## Containment proof and residuals

The live soak is an opt-in test, never part of CI:
`LU_RUN_DRIVER_SCOPE_SOAK=1 .venv/bin/python -m pytest -q
tests/test_launcher_driver_scope.py::test_bounded_live_scope_soak
tests/test_launcher_interactive_scope.py::test_bounded_live_interactive_scope_soak`.
It uses a throwaway scope with `MemoryHigh` 128M, `MemoryMax` 192M and swap 0,
refuses to start while the one-minute load is above 18, while another soak holds
its lock (one run at a time) or without twice the scope's maximum free in the
`lu.slice` pool, so it never fills the live pool. The synthetic allocator reads
its scope's three limits back and checks them before it allocates anything.
Use the real launcher with a synthetic provider; raise only the hog's OOM
score so the cleanup shell is likely to survive. Require SIGKILL, an OOM record
for the exact unit, normal driver cleanup and the provider's exit status. The
interactive launcher has no cleanup waiter; its Python subprocess return code is `-SIGKILL` (shell
status 137), while the driver waiter returns 137.
Compare all four shared services' MainPID, memory, invocation ID, restart count
and OOM counters before/after. A memory sample can vary during normal service
activity; identity/restart/OOM evidence must remain unchanged. Never run the
allocator outside its verified finite scope.

The four services are siblings in `app.slice`, outside driver and worker
scopes. Without the separately approved shared parent cap, aggregate session
and worker growth can still cause global pressure. A future parent OOM can
choose another driver, interactive session or worker before the growing
session's own maximum is reached; per-session maxima do not prevent sibling
victims at a parent limit. Interactive sessions now share the `lu.slice` pool
with drivers and workers, so this pool-level failure mode applies to them as
well: an interactive session can be the victim of another session's growth.
Test parent saturation separately after its cap is approved.

Escape classes remain uncontained: login shells, terminal-multiplexer panes
started outside a launcher (including new panes created through an existing
multiplexer server) and ad hoc commands run from them. The operator owns that
residual.

The detached lexicon enrich, reduce and class-B re-enrich launchers and the
retrieval bake-off enter `lu.slice` with their existing memory maxima and
`MemorySwapMax=0`. `lu_machinery/lib/job_memory_scope.sh` checks the actual kernel
placement, job limits and finite parent-pool limits before executing the
workload. Missing containment refuses the launch; the plain detached and RSS
watchdog fallbacks have been removed. The optional pre-push validation scope
checks the same pool and swap limits in its existing readiness handshake.
The retired detached pytest precheck is no longer an entry point.

These controls cover the enumerated repository launch paths. Login shells,
existing multiplexer servers, ad hoc operator work and deployment-only helper
or service limits remain outside this implementation. The full #9624
denominator and per-class live-soak certification remain open with DevOps;
operator boundary decisions remain with the operator.

References: [systemd-run](https://raw.githubusercontent.com/systemd/systemd/v259/man/systemd-run.xml),
[memory controls](https://raw.githubusercontent.com/systemd/systemd/v259/man/systemd.resource-control.xml),
[scope OOM policy](https://raw.githubusercontent.com/systemd/systemd/v259/man/systemd.scope.xml),
[kernel memory accounting](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory-interface-files).

<!-- CodeQL retrigger after 2026-10-07 GitHub outage; no content change. -->
