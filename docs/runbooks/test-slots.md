# Host test slots

The host defaults to a test pool of half its CPUs, rounded down, with at least 2 slots (#10715).
Worker pytest runs, the launcher and `lu_machinery.common.test_slots run` take slots from one pool before they start their processes.
The pre-push gate takes none: it runs no tests (#11276). A run that cannot get slots
waits in a first-come-first-served queue and prints its position. It never starts and piles up.

Code: `lu_machinery/common/test_slots.py`. Status: `.venv/bin/python -m lu_machinery.common.test_slots status` or
`GET /api/ops/v1/test-slots`. The route also reports `pool_size`, `slots_in_use` and `queue_depth` of each
placement server under `placement_servers`. A `null` value means the counts are unavailable for that server.
`status: incomplete` means a configured server has a name the Monitor may not publish, and `status: unknown`
means the configuration could not be read. Peer reads share a five-second budget and are cached for 30 seconds.

## How a run takes slots

- A run asks for its process count: its xdist worker count, or 1 for a serial run. The pool size caps
  the request, so every request can be met and none deadlocks.
- Only the head of the queue takes slots. A large request is never starved by smaller ones behind it.
  Queue order is priority-tiered FIFO: trusted `release` runs wait ahead of `normal` runs without
  preempting active holders, equal-priority waiters remain strictly FCFS, and a small `normal` request
  cannot jump ahead of a larger waiting `release` request, so a free slot can stay idle while the head
  waits for enough.
- **Release-cut priority (#2915):** Trusted host release runs on a managed host (with a verified
  host context) may request `priority="release"` via
  `test_slots run --priority release` or `LU_TEST_SLOTS_PRIORITY=release` (stripped before execing the
  wrapped command). Priority authorization fails closed: unmanaged hosts (where unscoped fallback
  workers are allowed), dispatched workers (`LEARN_UKRAINIAN_DISPATCH_TASK_ID`), sandboxed
  user-namespace runs, dispatched worker cgroups (`lu-dispatch.slice`, `lu-worker-*`, `lu-hand-*`),
  and `review` holds are refused with `test_slots_priority_refused` (exit 75). Release queue tickets
  and release-holder attestations live exclusively in `queue-release` (projected read-only into
  sandboxes and isolated test runs, with `LU_TEST_SLOTS_PRIORITY` stripped by both `write_boundary`
  and `agy_sandbox`). `test_slots._scan(pool / "queue", ...)` scans both `queue` and `queue-release`
  directly so `host_admission.test_slot_transition()` observes every live release waiter without
  relying on mutable companion files in `queue`. Dead release tickets, abandoned pending files, and
  orphaned `.held` attestations in `queue-release` are reaped by host runs, launcher pool
  preparation, and isolated release runs via their pre-namespace host directory descriptor.
  Tickets in `queue` always stay `normal` regardless of JSON contents, and malformed or unverified
  tickets in `queue-release` are downgraded fail-closed to `normal`: host callers verify the managed
  host binding and holder PID's `/proc/<pid>` cgroup/environment directly, while private-PID-namespace
  sandboxes (including `write_boundary`, local `agy_sandbox`, and placed AGY account launches via a
  minimal slots-verify-only host broker) verify release tickets and holders through the host broker
  (`test-slots-release-verify`). While a live ticket in `queue-release` awaits classification because
  the host broker is unreachable or timed out, normal private-PID waiters defer slot acquisition rather
  than treating an unavailable verdict as negative; an authoritative negative broker verdict downgrades
  forged tickets to `normal` immediately. Under `NO-WORKER-SANDBOX-1115`, native workspace-write
  workers run unsandboxed under the host UID:
  kernel-enforced worker cgroups prevent them from forging release priority, while destructive
  same-UID filesystem tampering shares the host pool's pre-existing cooperative same-UID trust
  boundary with `queue`, `holders`, `pool.lock`, `slot-*.lock`, and `memory.v1` (whereas sandboxed
  read-only and AGY workers are kernel-isolated via `--ro-bind`). `status()` and
  `GET /api/ops/v1/test-slots` report `priority` on each holder and queue entry plus
  `release_queue_depth` under `test-slots.status.v1`.
- A run holds its slots for its whole session and starts no more processes than it holds.
- Each slot is a lock file, and each waiting or holding run keeps its ticket locked (`flock`). The
  kernel drops a lock when its process exits, including on SIGKILL. A crashed run therefore frees its
  slots at once. The next waiter reaps the inert files it leaves behind, however many there are: only
  live tickets count toward the limit of 1024. Until a waiter has reaped them, `status` reports
  `test_slots_pool_unavailable` while more than 1024 ticket files exist.
- Descendants of a holder run inside its slots and never queue themselves. Examples are xdist workers,
  pytest runs started by tests. The holder marks them with
  `LU_TEST_SLOTS_HOLDER`. The marker is checked, never trusted. It counts only when all of these hold:
  - it names a ticket in the `holders` directory of the pool that environment selects;
  - the current user owns that ticket and a live process holds its lock;
  - the ticket's record holds exactly the marked count;
  - every slot the record claims is locked, and that slot's file names this ticket and the marker's nonce
    (`<count>:<nonce>:<ticket>`), which the pool minted when it issued the slots, never the ambient
    `LU_RUNTIME_RUN_NONCE`;
  - the run names no dispatch task other than the hold's.

  A marker that is dead, copied, inflated or carried into another task is ignored, and so is a
  hand-written ticket, whether it claims free slots, another run's slots or sits in a pool the caller
  made without holding its slots. A run that names no
  task stays inside its ancestor's slots, as tests do when the suite strips the agent's identity.
  `dispatch.py` removes any marker from a dispatched worker's environment, so a worker never runs inside
  its dispatcher's slots.
- A pytest run below a live holder, dispatch run or not, starts at most the held count of xdist
  workers. Before the session starts, the `ci.pytest_dispatch_cap` plugin caps `-n` (`auto` included),
  cuts an explicit `--tx` list and lowers `PYTEST_XDIST_AUTO_NUM_WORKERS` for the run and its own
  descendants. The count is per run: it does not add up the runs that share one hold.
- A local pytest with no live hold, and with `CI` unset, is refused before any worker or test starts
  when the worker count xdist would start is above `MAX_PROCESSES` (2) in
  `lu_machinery/ci/pytest_dispatch_cap.py`. The error names
  `.venv/bin/python -m lu_machinery.common.test_slots run -- .venv/bin/python -m pytest ...`.
  Serial runs, `-n 0`, and a count at or under 2 are unchanged. `--collect-only`, `--help`,
  `--version` and `--markers` are unchanged. `--fixtures` and `--fixtures-per-test` are refused
  only when they would start more workers than the cap; a serial fixtures listing does not queue.
  What proves the refusal is in the autopsy
  `docs/bug-autopsies/unleased-pytest-worker-fanout.md` under Verification.
- The governor never raises an existing `PYTEST_XDIST_AUTO_NUM_WORKERS`, such as a driver scope's
  memory cap. A value of `0` keeps `-n auto` serial.
- **Worker-cgroup slot clamping (#2960):** Because governed pytest runs execute inside their
  worker's cgroup, `lu_machinery/common/test_slots.py` checks whether the process's own cgroup has a
  finite `memory.max`. When it does, requested slots (both `-n auto` and explicit `-n`) are clamped
  to `max(1, floor((memory.max - non_cache_use) / slot_charge))` before locking host slots and before
  rewriting `-n` / `PYTEST_XDIST_AUTO_NUM_WORKERS`, where `non_cache_use` is `memory.current` minus
  `active_file + inactive_file` from `memory.stat` and `slot_charge` comes from the published
  `memory.v1` authority (or `DISPATCH_TEST_SLOT_MEM_GIB`, fallback 0.5 GiB). This prevents a
  legitimate multi-slot pytest run from OOM-killing itself inside the worker's own memory cap.
  For read-only workers running inside a cgroup namespace (`write_boundary`'s `bwrap --unshare-all`,
  where `/proc/self/cgroup` reads `0::/`), `prepare_launcher_pool` resolves the worker cgroup
  directory on the host and forwards it via `LU_WORKER_CGROUP_DIR` (validated strictly under
  `/sys/fs/cgroup`).

## Shared memory admission

Before activation, dispatch retains the 0.1.136 reservation. It charges the
whole pool less measured bursts, capped by the reserve warm writers gave up.
Only positive slot peaks enter that price. A new governor permits at most two
resident slots, even if an earlier numeric debit remains. Older governors
can still take the entire pool. Local admission and settlement invalidate
obsolete debits in place after a code, boot or slice change and resume legacy
accounting. A different admission lock or slot count must leave a published
debit untouched and refuse the launch. Standalone pools
without the slice or a reservation file retain their CPU-only behavior.

After activation on the shared memory slice the first two slots are already reserved. A larger
request or another concurrent test may need more memory, even with CPUs free.
Only the FIFO head tries for it. It keeps its position until both resources fit,
it cancels, or the existing wait limit expires. The managed pool accepts at most
eight slots.

A placed worker (`lu-hand-*` unit) runs beside the shared slice under its own finite `memory.max`.
Its test runs need no memory from the slice, so they take any free slot, activated or not. The clamp
to the worker's own cap still applies. A configured `LU_SLICE_CGROUP` keeps the slice accounting.

Dispatch takes the admission lock and then `pool.lock` through publication of
each local worker hold. Under both locks it updates the private `memory.v1`
file **in place** before creating the hold. A crash between those writes can
overcharge until refresh. A test takes only `pool.lock` through slot acquisition
and holder publication. Each locked slot counts even before growth or after
the issuing ticket disappears. The last descriptor releases the reservation.

The file contains only numbers. It binds a monotonic sample to the boot generation, mutex and
slice device and inode numbers, pool size, slot charge, total effective worker
reserves including the incoming worker, memory ceiling and reader headroom.
Sandbox launchers project that inode read-only. They never need the task store.
For growth beyond the resident slots, the governor checks the live slice's
non-cache use plus those full worker reserves, all resulting slots and reader
headroom against both the live and published limits. It takes no attribution
credit in a test process. Missing or malformed data, a different generation,
an incompatible format, a future timestamp or a sample already over 60 seconds
old at publication prevents growth. A valid worker debit persists across idle
periods. The queue head reads current counters under the lock on every attempt.
It can progress without another dispatch. Age alone never frees a live lock.

After local terminal publication the supervisor leaves the task lock, takes
the same admission and pool locks and checks the exact run before recomputing
the remaining worker reserves. An unused prelaunch hold can refresh after
its verified removal. Failed refreshes can leave a conservative overcharge
until the next trusted publication. See [dispatcher accounting](admission-psi-shadow.md#calibrated-luslice-worker-memory-reserves-2121-2219).

### Installed transition

The coordinator and CTO own each host transition. Preserve the active CTO
session. If it can still issue old claims, defer activation. Keep the release
pause and the independent block on test starts through the switch and proof.
The pre-tag canary hold permits old callers to keep running.

1. Drain workers, waiters, direct callers and descendants. Verify their exit
   independently, including processes that have yet to request a slot.
   Inventory dispatch and settlement, direct-by-path governors, pytest plugins,
   review boundaries and account launchers. All must resolve the approved
   accounting code, one pool, one slice and the same count. Record the release
   identity and the inventory privately. Stop on any unknown or mixed caller.
2. From the installed dispatcher in its normal host context, enter
   `with host_admission.test_slot_transition() as challenge`. This holds
   admission then the pool mutex, checks the pause, local tasks, tickets and
   kernel locks, and withdraws any old debit. Keep this context open.
3. Only after positive external drain verification may the operator install
   the exact challenge bytes, including the final newline, at
   `admission_memory.DRAIN_PROOF` as a fresh root-owned, single-link regular
   file of mode `0444` in the protected system directory. Never grant a
   worker write access. Exit the context normally to recheck the drain
   and publish the first debit under both locks. On interruption or error
   keep starts fenced and repeat with a fresh challenge.

The opaque numeric boot field binds this approval to the boot, admission and pool locks, slice, debit inode,
size and SHA-256 digests of the four accounting modules. Byte-identical copies
in other environments on this host share the approval. The twelve numeric
fields and read-only projection stay unchanged for approved callers. A
different checkout running `test_slots run` in isolation sees an empty
read-only file and can still use the two resident slots. Replacing the proof,
rebooting or changing the accounting code requires a new transition. Never
copy approval across hosts.

Before reopening, verify a local admission refreshes the numeric file, both
sandbox views pin it read-only and use the host lock inodes, a normal two-slot
verification runs, and simultaneous extra claims and cold launches cannot
overbook. Check an idle queue head can proceed after a worker settles without
a new launch, a stale generation blocks growth, a surviving holder keeps
its charge, and exhausted memory and CPU still refuse. Compare actual slot
calibration, committed memory, queue waits and refusals with the pre-switch
sample. Use isolated verification while ordinary starts remain fenced.
A source build alone gives no installed evidence.

For rollback, pause and drain again **before** allowing any older caller.
The operator removes the approval. Under admission then the pool mutex
call `admission_memory.withdraw(pool)` and confirm the same projected inode
is empty. Never remove live locks or replace a bound inode. Verify conservative
accounting and blocked extra growth with the gated governor, then restore
the prior runtime consistently and verify the legacy reservation before
reopening. Keep the pause if any check fails.

## Who uses it

| Caller | How |
| --- | --- |
| Dispatch-worker pytest runs | Automatic for write workers on every server: dispatch v2 loads `ci.pytest_dispatch_cap` into each pytest run ([how](#how-the-plugin-reaches-a-worker)). It holds slots when `LEARN_UKRAINIAN_DISPATCH_TASK_ID` is set. This covers every documented command, such as `.venv/bin/python -m pytest -n 2 -q <files>`, the pre-commit pytest hooks and `lu_machinery/ci/components.py`. It skips `--collect-only` and `--help`. A nested run queues for nothing and starts at most the inherited count of workers. A wait timeout is a pytest usage error (exit 4) naming `test_slots_wait_timeout`. |
| Any other test command | `.venv/bin/python -m lu_machinery.common.test_slots run -- <command>` waits for slots, rewrites a visible `-n`/`--numprocesses` (including `auto`) to the slots held, caps a hidden `-n auto` through `PYTEST_XDIST_AUTO_NUM_WORKERS`, and execs the command, so the command itself holds the slots until it exits. A repo pytest the command starts with a hidden explicit `-n` is capped by the plugin above. |
| Shared read-only review boundary | Governed test runs acquire slots from the launcher-bound host pool. See [Sandboxed reviews](#sandboxed-reviews). |
| Dispatch admission | `dispatch.py dispatch` refuses a new write worker while more than `DISPATCH_MAX_TEST_SLOT_QUEUE` runs (default 4) wait for slots. The refusal uses the usual admission message and exit 3. |

The plugin takes slots only for dispatch workers, and it caps workers for runs below a live holder.
A true `CI` variable turns the pool off unless `LU_TEST_SLOTS=on` is set explicitly, and CI is not
subject to the local over-cap refusal, including when slots are turned on. Setting `CI` locally is
an evasion of that refusal, as are `-p no:xdist`, `--noconftest`, and an `addopts` override that
drops `ci.pytest_dispatch_cap`. A same-user copy of a live holder marker is still accepted when the
task ids do not conflict; that is the existing descendant contract, not a second lease.

### How the plugin reaches a worker

`dispatcher/environment.py` `child_env` puts one package directory, `lu_machinery/dispatcher/worker_site`, on a
write worker's `PYTHONPATH`. It holds a pytest entry point and nothing else. Local and placed workers use the same
code. No task supervisor gets it, and no inherited `PYTHONPATH` passes through.

- The entry point replaces the old `PYTEST_PLUGINS` export, which was dropped because pytest aborts when it cannot
  import a plugin named there. A run that does not see the directory (`-I`, its own `PYTHONPATH`) starts without
  the plugin instead.
- The entry point adds the plugin after pytest has loaded the conftest files, so a run in a machinery checkout tests
  that checkout and not the installed copy.
- An environment without `lu_machinery` starts the run, prints that it takes no slots, and is not counted. Use
  `test_slots run` there.
- A pytest that a test starts runs inside its parent's slots. It does not take the full-suite lock.

## Sandboxed reviews

In the [shared read-only review boundary](write-worker-boundary.md), the launcher verifies the host
pool before entering the user namespace. It mounts the pool's ticket directories and existing lock
files at the sandbox's default pool location. The root is read-only and the lock files keep their
host inodes, so governed tests and host tests use the same queue and locks.

A review holds slots only while a governed test runs. Use the worktree's `.venv/bin/python` and name
the test files. When the repository loads `ci.pytest_dispatch_cap`, pytest acquires a hold in the
host pool. Its xdist workers join the hold in the same namespace and keep their locks until they exit.
The shared pool relies on participants using the test governor to manage its tickets and claims.

The sandbox cannot select a different pool with `LU_TEST_SLOTS_DIR`. Its `LU_SCRATCH_ROOT` names
private scratch and leaves pool selection to the verified mount. If the launcher cannot bind the pool,
the review may proceed and governed tests receive a typed refusal. The task record's
`write_boundary.test_slots` reports `bound: true` with `pool_size`, or `bound: false` with a
`reason`. Use PR CI for test evidence when the boundary reports `bound: false`.

## Write workers

Dispatched write workers run directly as the dispatching user in their own worktrees
([read-only review boundary](write-worker-boundary.md)). They take slots for each local test run
through the ordinary host-wide pool. There is no write-worker boundary, pool bind or boundary
`test_slots` receipt. The governor remains active for write workers and their xdist descendants.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `LU_TEST_SLOTS` | on (off when `CI` is true) | `off` disables acquisition: no waits, no `-n` rewrite and no admission check. It does not authorize a local pytest above the worker cap. |
| `LU_TEST_SLOTS_COUNT` | Half the CPU count, rounded down, at least 2 | Pool size. Every participant on the host must use the same value. |
| `LU_TEST_SLOTS_WAIT_S` | 3600 | Longest wait before a typed refusal. |
| `LU_TEST_SLOTS_DIR` | `<fleet scratch root>/test-slots-<uid>` | Absolute pool directory, for tests and experiments. The default root is `LU_SCRATCH_ROOT` or `/var/tmp/lu`; the pool sits in that root as `test-slots-<uid>`. |
| `LU_TEST_SLOTS_PRIORITY` | `normal` | Queue priority tier (`normal` or `release`). `release` is reserved for un-sandboxed host release cuts outside dispatched worker cgroups and is refused (`test_slots_priority_refused`) for dispatched workers and sandboxes. |
| `LU_TEST_THREAD_CAP` | on | `off` preserves the caller's thread environment for a run that needs threads. Slot accounting stays enabled. |

## Threads inside each worker

Governed runs also limit native library threads (#10716). Before xdist starts workers, the plugin sets
`OMP_NUM_THREADS`, `MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `NUMEXPR_NUM_THREADS`,
`ORT_NUM_THREADS` and `RAYON_NUM_THREADS` to `1`, and `TOKENIZERS_PARALLELISM` to `false`.
The launcher applies the same policy. Children inherit the limits.
The policy preserves only positive integers at or below `1` for numeric settings, written as ASCII
decimal digits. It replaces every other value with `1`, including zero, negatives, fractions, padded
or signed values, empty strings, `nan`, infinities, oversized integers and nonnumeric tokens such as
`8,4`, `true` and `0x10`. Those values do not reliably limit native threads.
It disables tokenizer parallelism regardless of its previous setting. The caller's shell stays unchanged.

For a test that needs native parallelism, set `LU_TEST_THREAD_CAP=off` for that command and record
the test and its owner. This preserves the environment rather than removing limits inherited from an
ancestor. `LU_TEST_SLOTS=off` and the governor's CI exemption also disable application of thread caps.
Operator pytest runs outside a live holder still do not get these thread caps. Libraries can ignore these environment
variables, so measure native thread counts before claiming a CPU bound. NumPy's
[threading documentation](https://numpy.org/doc/stable/reference/global_state.html#number-of-threads-used-for-linear-algebra)
describes its BLAS backend controls.

## Pool directory permissions

The pool directory is mode 0700 and owned by the current user. Its path follows the trust model of
the fleet scratch root: only the
current user and root are trusted, and no other user may be able to redirect the path. Before anything
is created, the path is resolved from `/` one component at a time. Every directory on the way must be
owned by the user or root and must not be writable by group or others unless it is sticky, as the
system temp directories are. A link is followed only if the user or root owns it, and its target passes
the same checks. Missing components, the scratch root included, are created with mode 0700 whatever
the umask. A root created under umask 002 would be group-writable, which this check refuses on the next run. `status` runs the same checks and creates nothing.

Each of these is refused with `test_slots_pool_unavailable`:

- a directory or link on the way that another user owns;
- a directory that group or others can write and that is not sticky;
- a link loop;
- a pool directory that is itself a link, or that belongs to someone else;
- a pool inside a Git checkout or Git directory.

The message names the kind of component at fault, never its path. To fix a refusal, set
`LU_SCRATCH_ROOT` to a private directory (owned by the user, mode 0700) whose ancestors only the user or
root can write, or remove group and other write from the directory at fault. The pool never falls back
to a per-process temp directory, because that would split it.

## Refusals

Every refusal is typed and the command does not run:

- `test_slots_wait_timeout`: no slots within the wait limit.
- `test_slots_pool_unavailable`: the pool directory is unusable.
- `test_slots_invalid_configuration`: a setting above is malformed.
- `test_slots_priority_refused`: an untrusted, dispatched, or sandboxed caller claimed `release` priority.

The launcher exits 75 and prints a `{"test_slots": {"outcome": "refused", ...}}` line.

## When the queue is long

1. Run `.venv/bin/python -m lu_machinery.common.test_slots status` to see the holders (task id, kind, slots
   held, how long held, pid) and the waiting runs in queue order.
2. A holder that should have finished is still running a test session. Look at its task, not at the
   pool. Never delete pool files to free slots: a live holder keeps its locks, and a deleted lock file
   lets a second run take the same slot.
3. As an emergency stop for one command, set `LU_TEST_SLOTS=off`. Report it, because that run is
   ungoverned. A local pytest that would start more than two xdist workers is still refused:
   `off` does not raise the cap, and `test_slots run` under `off` does not either.

## High-load attribution

The Monitor's steering refresh loop (`refresh_steering_caches_periodically`) checks load as its
first step on each tick, with a 30-second sleep between ticks. Earlier steering steps in the loop
can delay the next sample. When the 1-minute load is greater than `LU_LOAD_SAMPLE_THRESHOLD`
(default `20`), it records at most one sample per 60 seconds, including across Monitor workers and
restarts. The threshold must be finite and non-negative. Collection failures leave the steering
refresh loop running and log only the exception type.

`GET /api/ops/v1/load-samples?limit=50` reads the latest samples in chronological order, with
`limit` from 1 to 500. The ignored runtime ring at `batch_state/load-samples/samples.jsonl` retains
the last 500 JSON lines. Reading the route never collects processes or creates files. A missing
ring returns an empty list; an unreadable ring returns `load_samples_unavailable`.

Each sample has a UTC timestamp, all three load averages, the top five processes by CPU usage,
their summed CPU percentage, and the governor's holder task IDs and slot counts. CPU usage is
measured over a shared 0.1-second interval; 100% means one CPU, so a multithreaded process can exceed
100%. Command names are the only process text collected. Arguments, executable paths, environments
and PIDs are never recorded; names containing path separators or other non-name characters become
`unknown`. An unavailable governor is recorded as an error, not as proof of an idle pool.

Sampling does not kill, throttle or admit processes and does not change which tests use the governor.
