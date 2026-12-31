# Admission PSI gate and shadow observations

Issue #2960 promotes kernel **memory PSI** (`memory.some`) to an active, fail-closed admission gate on both main and peer hosts, while Issue #10802 S2's **CPU PSI** (`cpu.some`) hysteresis in `admission_shadow.py` remains observational (calibration/shadow-only and an input to the opt-in write-worker scaler).
The memory, load, worker-cap, pool, test-slot, disk, orchestrator-cap, release-pause, and meter decisions remain authoritative.

## Compare server capacity for 48 hours (#3993, #2960)

After installing on both servers, check the first real local evaluation and peer placement on main.
The dispatcher writes a separate private journal in `server-full/` below the PSI journal directory.
Both samples travel in the existing paths. A single byte on hello stdin requests the extra pressure
fields. A new peer returns the original reply to a client that sends EOF. An old peer ignores the
byte. Its missing fields close only the proposed gate. The sample age covers collection, travel and
time held on main. The existing peer compatibility, memory and disk checks still apply.

The first timestamp in `attempts` starts the 48 hours. The window ends without changing policy.
Keep both files in place throughout the observation. Each evaluation gets an eight-byte timestamp
and a line in `decisions.jsonl`. A timeout on the dispatch or test-slot capacity lock also gets a
timestamp and an event line. Appends never wait for an observer lock. A file stops growing at 256 MiB.
A missing or invalid line with a timestamp counts as missing. If the timestamp itself could not be
written, the loss cannot be measured. A missing timestamp file makes the report fail.

Use kernel exports from both hosts covering the whole window, including any previous boot.
Use `journalctl --no-pager -o json _TRANSPORT=kernel` with the appropriate `--since` and `--until`
on each host. Keep those exports private. Set `TRIAL` to the journal directory on main and
`MAIN_KERNEL` and `PEER_KERNEL` to the corresponding export files. Run the read-only comparison
after 48 hours or specify `--since` with an ISO timestamp with UTC offset and `--hours` for a shorter check.

```bash
python -m lu_machinery.orchestration.server_full \
  --directory "$TRIAL" --main-kernel "$MAIN_KERNEL" --peer-kernel "$PEER_KERNEL"
```

Check `window_complete`, both `servers` counts, `missing`, `invalid_rows_in_journal`, `unknown` and
`stale` before using the two disagreement counts. A zero-count hour has no evidence. Times are Unix
seconds. For each kernel victim and lock timeout, `events[].prior_hour` gives readings from that
server in the preceding hour, excluding the event itself. An empty list means no readings were
available. Verify kernel log coverage separately as an empty export cannot prove absence of kills.

The unit is a server capacity check, before any force override. A job may reach precheck, placement,
evaluation, queue retry and locked recheck. Dry runs, report-only calls, capability exclusions and
meter-only checks for already placed work contribute no capacity decision. A null answer means open.
Otherwise `current` and `trial` give refusal codes, retaining vetoes such as the memory floor and
reservations. `reading` isolates the proposed rule's reason even alongside another veto. Missing,
invalid and stale readings count as closed. No task, server name, path or prompt enters the journal.

For seat routing, pass `server_full.Readings` to `server_full.closed_by(sample, limits.server_full)`
from `lu_machinery.orchestration`, with `limits = dispatch_admission.load_thresholds()`. Supply one-minute
load per CPU, CPU some avg10 and avg60, I/O full avg60, memory some avg10 and avg60 (percentages),
and age of the oldest reading in seconds. Use `None` for unknown. Only a `None` result means open.
The sole switch is `admission.server_full.enforce` in `admission_limits.json`. Leave it false pending
a separate decision. It does not change the write scaler, account policy or subscription checks.

## Worker starts at the soft limit (#2960)

A new local worker waits at **70% or more** of `lu-dispatch.slice`'s
`memory.high`. Use the same sample as the reservation check. Subtract
`active_file` and `inactive_file` from `memory.current`, flooring at zero.
Compare the bytes before rounding. Pending reservations and the incoming
worker are excluded from this percentage. Both groups must still pass the
existing reservation check. A missing idle group or no positive finite
`memory.high` gives no ratio. Never substitute the outer pool or `memory.max`.
Unreadable counters retain the existing [pool behavior](driver-memory-scope.md).

Set `DISPATCH_WORKER_START_PERCENT` in `dispatch-admission.env` to a whole
percentage from 1 to 100, or `off` to disable this check. A process setting
takes precedence. Each new attempt reloads the setting. Invalid values
warn and use 70. No release or service restart is needed.

The queue reports `worker_memory_pool`, the group, observed percentage
and threshold. Retries resample and check again under the admission lock.
Only explicit owner priority validated by dispatch exempts a direct order.
Inherited priority and `--force-admission` give no exemption. Commands that
cannot queue receive the refusal immediately. Peer selection, test slots
and the kernel PSI gate are independent.

### Seven days of waits

Use an authorized snapshot of the task directory including its archive.
Set `TASK_SNAPSHOT` to that directory. This read-only command counts starts
admitted in the last seven days with recorded pressure waits. It excludes
cancellations, pending requests and older records without the field.
`duration_s` sums intervals from a pressure refusal until the next decision
that drops that reason or admits the worker. Other limits may overlap.
`peak_pct` is the largest share sampled on those refusals.

```bash
"$LU_PYTHON" -I -B - "$TASK_SNAPSHOT" <<'PY'
import json, statistics, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from lu_machinery.orchestration.task_record_store import iter_task_records, parse_utc_timestamp, read_regular_bytes

def unreadable(*args):
    raise SystemExit("Incomplete snapshot")

end = datetime.now(UTC)
waits = {}
for path in iter_task_records(Path(sys.argv[1]), include_archive=True, on_error=unreadable):
    try:
        row = json.loads(read_regular_bytes(path))
    except (OSError, ValueError):
        unreadable()
    if not isinstance(row, dict) or not row.get("pid"):
        continue
    admitted = parse_utc_timestamp(row.get("admitted_at") or row.get("started_at"))
    wait = (row.get("admission") or {}).get("start_pressure_wait")
    if wait and admitted and end - timedelta(days=7) <= admitted <= end:
        waits[row["run_nonce"]] = wait["duration_s"]
seconds = list(waits.values())
print(dict(count=len(seconds), median_s=statistics.median(seconds) if seconds else None,
           longest_s=max(seconds, default=None)))
PY
```

These counts describe observed waits. Replaying a different threshold
requires complete start and retry samples, including starts that did not
wait. A peak observed in a replay cannot establish that a kill was prevented.

## Active memory PSI gate (#2960)

- **Main host (`dispatch_admission.py`):** Every local `evaluate()` reads `/proc/pressure/memory` once under the admission lock at decision time with no latch and no journal continuity. The legacy CPU-based `admission_shadow.transition()` never authorizes or refuses memory PSI.
- **Thresholds (equality admits):**
  - `memory.some` `avg10 > 20.0` (`admission.memory_psi.max_avg10`, env `DISPATCH_MEMORY_PSI_MAX_AVG10`)
  - `memory.some` `avg60 > 15.0` (`admission.memory_psi.max_avg60`, env `DISPATCH_MEMORY_PSI_MAX_AVG60`)
  - Exceeding either threshold refuses the start with retryable `memory_pressure_high` (exit 3), printing observed values and configured limits.
- **Fail-closed unknown/stale readings:** Missing, unreadable, malformed, non-finite, out-of-range, or stale readings older than `5.0` s (`admission.memory_psi.max_sample_age_s`, env `DISPATCH_MEMORY_PSI_MAX_AGE_S`) refuse with retryable `memory_pressure_unknown` (exit 3).
- **Modes and override ban:** Applies to every local dispatch mode (`read-only`, `workspace-write`, `danger`, `orchestrator`). `--force-admission` never overrides the memory PSI gate.
- **Peer placement (`hands_serve.py`, `hands_ssh.py`, `placement.py`):** Peer `hello()` includes `memory_psi_some_avg10`, `memory_psi_some_avg60`, `memory_psi_some_avg300`, `memory_psi_some_total`, and `memory_psi_age_s`. Older peers omitting pressure fields or peers reporting unknown/stale (`> max_sample_age_s`) pressure are marked ineligible (`pressure_unknown`) while main remains usable; the 30-second snapshot age limit (`snapshot_max_age_s`) is preserved. Peers whose `memory.some` exceeds the same thresholds (`20.0` / `15.0` or active override) are refused with `memory_pressure_high`. Default placement prefers eligible peers with admission headroom over main (fill-peer-first), reserving main for main-only work (automatic takeovers, writes with `--pr` alone, private repositories, Ukrainian work without Sources) or fallback when every peer is full, ineligible, or unreachable. A takeover with an explicit `--server <peer>` and `--branch` can use the [ownership relay](placement.md).
- **Fixed real-free-memory floor (`admission.min_mem_available_gib`, default `4.0` GiB, env `DISPATCH_MIN_MEM_AVAILABLE_GIB`):**
  - Derived budget for keeping the host kernel, control-plane services (Monitor, Fleet Comms, SSH/systemd), and scheduled backups responsive while per-worker `MemoryMax` caps (#2960) and the fail-closed memory PSI gate contain outliers:
    - `1.5 GiB` kernel direct-reclaim and page-cache/slab cushion (prevents `kswapd` stalls and filesystem/SQLite metadata thrash);
    - `1.5 GiB` transient burst headroom for out-of-slice control-plane services (Monitor, backups, SSH sessions);
    - `1.0 GiB` cold-start allocation ramp cushion for a newly admitted worker before the 10-second PSI window reacts.
  - Enforced on **main** for every local dispatch mode (`read-only`, `workspace-write`, `danger`, `orchestrator`) in `dispatch_admission.evaluate` and on **peer** placement (`placement.place` refuses peers below `min_mem_available_bytes` with `below_memory_floor` and requires `free_memory - min_mem_available_bytes >= task_class.memory`, otherwise `does_not_fit`).
- **Journal coverage:** `observe_pressure()` journals `mode`, `placed`, `refusal_reason`, `memory_psi_total`, and the non-negative `memory_psi_total_delta` (microseconds since the previous journal row) across writers, readers, orchestrators, and placed runs.
- **Rollback via config:** Raise `admission.memory_psi.max_avg10` and `admission.memory_psi.max_avg60` in the runtime `admission_limits.json` override (or `DISPATCH_MEMORY_PSI_MAX_AVG10=100` / `DISPATCH_MEMORY_PSI_MAX_AVG60=100` in `dispatch-admission.env`) to relax threshold refusals without a release rollback; unreadable/corrupt `/proc/pressure/memory` remains fail-closed.

### Post-install verification recipe (#2960 AC-03 & AC-05)

After installing a release containing these changes on main and peer hosts:

1. **AC-03 live worker kernel cap readback:** While any dispatched worker (main transient scope or peer `lu-hand-*` service) is running, inspect its cgroup `memory.max`, `memory.high`, and `memory.swap.max` (`systemctl --user show <unit> -p MemoryHigh -p MemoryMax -p MemorySwapMax -p OOMPolicy` and the cgroup's `memory.max` / `memory.swap.max`) and confirm finite mode-matching caps (8 GiB in every mode, swap 0) and that child `pytest` processes share that cgroup.
2. **AC-05 before/after concurrency & stability:** Compare concurrent live workers and admission refusal counts from the admission shadow journal (`batch_state/admission-shadow/YYYY-MM-DD.jsonl`) and Monitor `/api/telemetry/v1/servers` before and after install; verify zero OOM kills outside a worker's own cgroup (`journalctl` / `dmesg` and service restart counters) and no sustained `memory.some` PSI stall above `avg60 > 15%`.
3. **AC-05 peer floor load test:** On the peer host, admit concurrent workers until peer placement refuses with `below_memory_floor` or `does_not_fit` at the configured `min_mem_available_gib` floor (`4.0 GiB` default), confirm new work stops at the floor (falling back to main or refusing explicit `--server`), and confirm SSH, systemd user manager, Monitor telemetry, and active workers remain responsive with no host OOM kill.

## Candidate CPU shadow signal (observational only)

The CPU `some` candidate refuses above 40% `avg10` or above 30% `avg60`.
Recovery requires both values below 25% and 20%, respectively, for 60 seconds of observations.
Equality remains in the hysteresis band. The previous decision persists within that band.
The first decision is unknown unless a stop threshold is exceeded or recovery is observed.
Missing or malformed CPU PSI resets the candidate to unknown.
A sample gap above 60 seconds or a backward clock resets continuity to unknown.
The shadow decision is diagnostic. The opt-in write-worker scaler uses the
same numeric bands to adjust the cap.

Memory and I/O `some` and `full` are diagnostic measurements.
System CPU `full` is excluded because the [kernel PSI interface](https://docs.kernel.org/accounting/psi.html) leaves it undefined.

## Journal and attribution

The default journal is `batch_state/admission-shadow/` in the shared checkout.
`DISPATCH_PSI_SHADOW_DIR` overrides that directory, including for isolated tests.
Each UTC day has a JSONL file capped at 16 MiB. Each row is capped at 8 KiB.
The observer reads at most the final row of today's and yesterday's files for hysteresis state.
A non-waiting lock serializes observations across dispatch processes.
Contention, write failures, and limits produce explicit unknown persistence diagnostics.
The observer does not prune journals or start a background sampler.

The write-capable `precheck` and `evaluate` sample the current load decision,
candidate PSI decision, PSI windows, phase, and current admission-check decision.
With scaling enabled, local write workers go directly to the full admission
check for these measurements.
An early pass has no admission decision, because the remaining protections have not run.
Force overrides occur later and their outcome is explicitly unknown to this observer.
Read-only dispatches remain exempt.
Report-only callers `capacity_pick.admission_status` and
`retrieval_bakeoff_9233._admission_probe` pass `record_shadow=False` to `evaluate`.
They run the same admission checks and retain PSI diagnostics without reading
or writing journal state. Their candidate uses only the current sample and
starts with unknown continuity; persistence is explicitly unknown for a report-only evaluation.
An unexpected observer exception returns an unknown PSI decision with
`observer_error` containing only the exception type and unknown persistence.
Exception messages are excluded because they can contain private locations.
Observer failures never change the admission result.

Full evaluations reuse their existing live task IDs, pool counters, and test-slot snapshots.
Task, holder, and waiter lists each contain at most ten entries.
The cheap path performs no additional attribution scan and marks unavailable attribution unknown.
Task identifiers are bounded and exclude paths and free text.
These snapshots identify participants, not CPU ownership.
Unattributed load remains explicitly unknown rather than being assigned to a lane.
Admission summaries and task records include the shadow diagnostic.

## Compare a calendar day

After collecting a UTC calendar day, run the comparison from the project environment:

```bash
.venv/bin/python -m lu_machinery.orchestration.admission_shadow \
  --directory batch_state/admission-shadow --day YYYY-MM-DD
```

The JSON report counts load-versus-PSI decisions, unknown signals, phases,
current admission-check decisions, peak `avg60` pressure, and invalid rows.
Its denominator is recorded samples from actual dispatch admission checks,
not unique dispatch attempts or admitted workers. Report-only calls add no rows.
A passing early check records an unknown admission decision; it has not admitted a worker.
Observer failures that cannot write a row are absent from the day's denominator;
the caller's shadow diagnostic reports unknown instead.
A dispatch can produce an early sample, a full evaluation, and a locked recheck.
The observed span and unknown counts expose incomplete measurements.
Unobserved intervals cannot establish continuous host health.
Journals collected before the report-only exclusion may include status-query rows
labelled `evaluate`. Those rows have no source marker, so the comparison cannot
separate them retrospectively. Use a complete UTC day collected after the fix
for a dispatch-only comparison, and retain that limitation when reading older days.

The Infra driver owns the live one-day comparison and subsequent calibration judgment.
Injected calendar-day tests verify the reporter but do not replace that measured trace.
## Scale the local write-worker limit

Set all three values in `dispatch-admission.env` or in the dispatch environment
to enable the scaler.

| Setting | Meaning |
| --- | --- |
| `DISPATCH_WRITE_SCALER_FLOOR` | Positive initial and minimum write-worker cap |
| `DISPATCH_WRITE_SCALER_CEILING` | Maximum write-worker cap, at least the floor |
| `DISPATCH_WRITE_SCALER_CADENCE_S` | Observation cadence in whole seconds, from 1 through 3600 |

An explicit `DISPATCH_MAX_LIVE_WRITE_WORKERS` in either source selects the fixed
cap, including `0`. Remove that setting from both sources to enable scaling.
Leaving all three scaler settings unset selects the existing fixed default.

Real local write dispatches gather a sample in the full admission check under
the host admission lock. This includes requests refused at the cap and requests
refused under host pressure. The slot reservation reads the current cap again
under the same lock. Placed workers and orchestrator turns keep their existing
capacity checks. Release pauses and release holds suspend scaler updates.

The scaler halves the cap on pressure, down to the floor, up to once per cadence.
Pressure means load exceeds 85% of its hard admission threshold, available
memory falls below its floor, shared pool room falls below the largest
write-worker reserve, disk reaches its refuse watermark, or CPU PSI crosses
a stop threshold above.

The cap rises by one, up to the ceiling, when a sample shows headroom while the
live worker count reaches the cap, and at least two cadence intervals have passed
since the cap last changed. Headroom requires the 1-minute and 5-minute load
averages at or below 70% of the hard load threshold, available memory at least
one reserve above its floor, shared pool room for two reserves, CPU PSI avg10
below its recovery threshold, and CPU PSI avg60 and avg300 below the avg60
recovery threshold. Disk between the alert and refuse watermarks does not
prevent a rise: the alert watermark warns operators and is not a capacity limit.

Samples are taken only on dispatch attempts, however far apart they are. The
scaler carries no headroom evidence from one sample to the next. The 5-minute
load average and PSI avg300 are kept by the kernel whatever the sampling rate,
so one sample shows whether the last few minutes were calm. Both are
exponentially decaying averages, not strict windows: an old peak fades rather
than dropping out. The cadence does not schedule sampling.

These conditions hold the cap without changing it: a missing or non-finite
measurement, a sample that took longer than the cadence to collect, a clock that
moved backwards since the last sample, a headroom sample while live workers are
below the cap, and values between the two bands. A floor or ceiling change
clamps the cap at the next read (`bounds_changed`), and pressure halves it
whatever the live worker count. The two-cadence spacing between changes is
measured on the kernel's monotonic clock, so a wall-clock step cannot shorten
it and time spent suspended does not count towards it. That clock restarts at
boot: after a reboot the spacing counts at most the uptime, which never exceeds
the real time since the last change. A stored stamp above the clock predates the
boot and is replaced by the boot itself, so the uptime keeps counting after it
passes the old stamp. A change recorded before that stamp existed waits two cadences from
the next sample. These are cap adjustments only. Existing memory, disk, meter and other admission
protections still decide whether a dispatch can start. Active workers finish
normally if their count exceeds the new cap.

The rate limit between increases and the separate thresholds follow the
stabilization and tolerance mechanisms in [Kubernetes Horizontal Pod Autoscaling](https://kubernetes.io/docs/reference/kubernetes-api/autoscaling/horizontal-pod-autoscaler-v2/).
The kernel averages are documented in [PSI](https://docs.kernel.org/accounting/psi.html)
and in `proc_loadavg(5)` for `/proc/loadavg`.
The one-slot increase and halving use the control rule described for congestion
in [RFC 5681](https://www.rfc-editor.org/rfc/rfc5681.html).
Requiring occupied slots before increasing the cap adapts the experimental TCP
guidance on growth when the sender uses the current window. [RFC 7661, §4.4](https://www.rfc-editor.org/rfc/rfc7661.html#section-4.4)

For rollout, watch the Routing view for cap refusals. In the admission journal,
inspect `write_scaler` changes for the previous limit, new limit, reason, bounds
and measured inputs.

```bash
jq -c 'select(.write_scaler.changed == true) | .write_scaler' \
  batch_state/admission-shadow/YYYY-MM-DD.jsonl
```

The task store's `dispatch-admission-write-scaler.state` records the current
limit and the inputs for the last change. Admission receipts carry the live
count and the effective `max_live_write_workers`. A dry run reads the cap
without advancing it.
If the state is unreadable, admission uses the floor and reports
`state_unreadable` until the state is readable again. If a state update cannot
be saved, the current cap holds and admission reports `state_unwritable`.
If the journal reports missing samples, account for them when evaluating the
day's decisions. The deployment owner verifies the one-day trace for #2355.

## Calibrated `lu.slice` worker memory reserves (#2121, #2219)

The shared `lu.slice` pool check (#9975, #2107) prevents bursts of any mode (read-only,
orchestrator, or write-capable) from over-committing `lu.slice` `memory.high` (`memory.max`
when `high` is unset). The workers' own group inside it, `lu-dispatch.slice`, is held to the
same rule against its own lower limit (#2960). Reserves and headroom below apply to both, so the
group with the least room decides and the refusal names it. Instead of charging one flat reserve to every live worker forever,
`dispatch_admission` books each worker from a configurable `(provider, mode)` reserve matrix
and adjusts warm, measured scopes using their recent non-cache memory:

- **Fallback reserve (`DISPATCH_WORKER_MEM_RESERVE_GIB`, default `2.5` GiB):** Fail-closed
  reserve used for unknown providers, unknown modes, malformed `orchestrator` metadata, and
  any launched or running worker whose scope cgroup cannot be read (including `popen-fallback`
  and missing or unreadable `memory.current`/`memory.stat`).
- **Per-`(provider, mode)` reserve matrix (`DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB`):** JSON
  object overriding or extending `lu_machinery.config.DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB`
  in the deployment env file (`dispatch-admission.env`) or environment. Keys must match
  `<provider>:<mode>` where `<mode>` is `read-only`, `orchestrator`, `workspace-write`, or
  `danger`. Malformed JSON, duplicate keys, non-finite numbers, negative values, or invalid
  key formats raise `ValueError` (fail closed, exit 2).
- **Measured class reserves (#2311, #2960):** every admission that records peaks (dry runs and
  other report-only callers do not) also keeps each worker run's highest sampled non-cache
  memory (`memory.current - active_file - inactive_file`, test bursts included) in
  `dispatch-admission-class-peaks.state` beside the task records. Each run has one entry,
  keyed by the day it was first sampled, its reserve class and a digest of its run
  identity. Entries outside the window are dropped on the next write; the window accepts
  entries up to one day ahead of the writer's or reader's clock, so evaluations on either
  side of midnight neither discard nor refuse each other's samples. Writers hold the same `dispatch-admission-hwm.lock` and replace the file
  atomically. Percentiles are split in `admission_limits.json` under `admission.class_peaks`:
  worker classes use `worker_class_peak_percentile` (`50`, p50) while test-slot pricing stays at
  `test_slot_peak_percentile` (`95`, p95). A worker class with at least
  `DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES` (20) runs in the last
  `DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS` (7) days books
  `max(ceil(p50 x DISPATCH_WORKER_MEM_DECAY_MARGIN), DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB)`
  of those peaks as its initial reserve. Fewer runs (e.g., 19), and an absent, unreadable,
  symlinked, malformed or more-than-a-day-ahead state file, keep the configured matrix entry
  (fail closed); unmeasured workers keep the `2.5` GiB fallback reserve. Each admission
  decision reads the state once and uses that snapshot for every reserve it books. The admission
  record names the incoming reserve's basis in `worker_mem_reserve_basis` (`configured`, or
  `measured p50 of N runs in 7 d`), and a memory refusal names it after the reserve class.
  Admission samples a run only when a dispatch is checked, so a peak between checks is missed;
  the margin covers that. A run that was never sampled is not counted.
- **Warm-worker reserve adjustment (`DISPATCH_WORKER_MEM_WARMUP_S` default `60`,
  `DISPATCH_WORKER_MEM_DECAY_MARGIN` default `1.25`,
  `DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB` default `0.25`):**
  - All known provider classes use the same formula once their scopes warm. Write-capable
    classes (`workspace-write`, `danger`) also require the test-slot pool to report its size
    and holders. Samples taken during a slot hold contribute to measured pool use but stay
    out of the worker's steady peak. A slot holder uses its last steady estimate
    until sampling resumes, even for a test longer than the peak window. Workers
    without a steady estimate or a readable slot pool keep their full class reserve.
  - Warm-up age is measured strictly from `provider_started_at` (written when the provider
    process starts), never from `started_at` (admission time, which includes worktree/setup
    delay). Missing, unparsable, or future `provider_started_at` never decays.
  - Admission keeps each live worker's peak from the current and previous 60-second
    windows (`DISPATCH_WORKER_MEM_PEAK_WINDOW_S` in `lu_machinery/config.py`). Once
    warm, the worker books
    `min(worker_memory_cap, max(ceil(recent_peak * margin), floor))`, bounded by its
    per-worker `MemoryMax` cap (instead of being capped at its initial p50 reserve), so a
    worker that grows above p50 reserves its actual headroom up to its kernel cap while a
    quiet worker still decays below its initial reserve. A sampled
    peak affects checks for 60 to 120 seconds, depending on when the sample falls in
    its window. The peak comes from non-cache scope observations
    (`memory.current - active_file - inactive_file`). Linux cgroup v2 `memory.peak`
    includes file cache. The margin, floor and shared burst budget continue to cover
    expected growth. Admission samples can miss a burst between checks.
  - The state is keyed by sample window and worker run in
    `dispatch-admission-recent-peaks.state`. On first use the previous lifetime peaks
    use the old state's last write time and expire on the same schedule. Writers keep the existing
    bounded lock and atomic replacement. Report-only callers read the state without
    writing. Corrupt state uses full class reserves for that decision and is rebuilt
    from current samples by the next writer. An unsafe or unreadable file and a state
    timestamp ahead of the clock also use full class reserves.
- **Shared test memory and real-use burst margin** (`DISPATCH_TEST_SLOT_MEM_GIB`, fallback `0.5`; `DISPATCH_POOL_BURST_MARGIN_GIB`, default `0.0`).
  - Already-warm measured live workers (`entry.warm == True`, past `worker_mem_warmup_s` with readable non-cache cgroup memory and HWM) already have their real non-cache RSS counted in `lu.slice`'s `memory.nonreclaimable`. Their combined unused warm reserves (`warm_pending`) plus any idle shared test-burst pool (`idle_burst`) are capped by `admission.pool_burst_margin_gib` (`DISPATCH_POOL_BURST_MARGIN_GIB`, default `0.0` GiB):
    - `bounded_warm_pending = min(warm_pending, pool_burst_margin_gib)`
    - `bounded_idle_burst = min(idle_burst, pool_burst_margin_gib - bounded_warm_pending)`
  - At the default `0.0` GiB margin, both warm-worker unused reserves and the idle shared test-burst pool contribute `0.0` GiB of advance reservation — they are charged strictly at measured non-cache use in `lu.slice`, while the fixed real-free-memory floor (`min_mem_available_gib`, default `4.0` GiB), per-worker `MemoryMax` caps, and the fail-closed memory PSI gate bound growth. Raising `DISPATCH_POOL_BURST_MARGIN_GIB` above `0.0` restores a bounded advance cushion up to that margin without a code change.
  - Unmeasured workers (pid-less `spawning` pre-launch admission holds and unreadable scopes) and cold/fail-closed measured workers (within `worker_mem_warmup_s`, missing/corrupt HWM or timestamp, or write workers without a readable test-slot pool) keep their full cold reserve (`cold_pending`) so rapid cold starts and unreadable telemetry fail closed.
  - Under an active lock census (`admission_memory` enabled), actively locked test slots (`slots.locked > 0`) still charge `max(slots.locked * charge - applied_credit, 0)` in `locked_burst` so dispatch admission stays consistent with [the slot governor](test-slots.md#shared-memory-admission); idle resident slots (`slots.locked == 0`) and legacy no-census burst budgets fall under `bounded_idle_burst` (`0.0` GiB at the default margin).
- **Measured credit.** Only a decayed writer below both its configured and its initial
  reserve earns credit. Subtract at most its own slots times the charge, and only from
  its non-cache use above its effective reserve. Require a unique worker and scope,
  matching live ticket, slot locks and holder PID in that scope. An ambiguous,
  unmeasured or draining claim stays charged. A running holder keeps at least its
  original price across recalibration until the pool drains.
- **Calibration.** Divide nonnegative growth above the last steady peak by the
  verified slot count, rounding up to bytes. A missing baseline or an idle ticket
  alone is no measurement. The positive per-run maximum stays in `test-slot`.
  Older readers reject zero-valued slot entries, so `dispatch-admission-slot-zeros.state`
  separately tracks runs sampled without growth under the same lock, digest and
  window. A pending observation (1) counts only once settled (0). A positive peak
  supersedes the zero. At 20 runs in seven days apply the class p95, 1.25 margin
  and 0.25 GiB floor, rounding up to hundredths of a GiB.
- **Synthetic replay.** For five warm writers using 0.375 GiB each with 3 GiB cold
  reserves, raw steady pending is 5 × (0.46875 − 0.375) = 0.46875 GiB. With a 3.13 GiB
  slot charge, the legacy unbounded 25.04 GiB budget restored all 12.65625 GiB released
  by decay, so at 7 GiB non-cache use committed plus a 3 GiB incoming writer was
  7 + 0.46875 + 12.65625 + 3 = 23.125 GiB (refused against the 24 − 3.5 = 20.5 GiB write
  ceiling). With `DISPATCH_POOL_BURST_MARGIN_GIB=0.0` (the real-use default), idle
  speculative pending is `0.0` GiB on both the legacy and idle lock-census paths, so
  committed plus the 3 GiB incoming writer is `7 + 0 + 3 = 10.0 GiB <= 20.5 GiB`
  (admitted); raising measured non-cache use to `18.0 GiB` yields `18.0 + 0 + 3.0 = 21.0 GiB`
  and refuses while leaving read-only headroom below `24.0 GiB`. With an explicit
  `DISPATCH_POOL_BURST_MARGIN_GIB=2.5` override, idle speculative pending is capped at
  `2.5 GiB` (`0.46875 GiB` measured pending + `2.03125 GiB` idle burst), giving
  `7 + 2.5 + 3 = 12.5 GiB` (refused at `16.0 GiB` non-cache use: `16.0 + 2.5 + 3.0 = 21.5 GiB`).
  Once 2 lock-census test slots are actively locked (`slots.locked == 2`), both locked slots
  incur `2 × ceil(3.13 GiB) ≈ 6.26 GiB` minus verified-holder credit. See
  `test_measured_warm_wave_recovers_writer_without_spending_reader_room` and
  `test_1918_utc_over_reservation_regression_admits_under_bounded_burst_and_fails_closed_at_ceiling_or_psi`.
- **Read-only headroom (`DISPATCH_WRITE_ADMISSION_HEADROOM_GIB`, default `3.5`):** A
  write-capable dispatch (a write worker or an orchestrator turn) is refused once committed
  memory plus its reserve would exceed `memory.high` minus this headroom. Read-only workers
  are checked against the full `memory.high`, so reviews and the release contract canary's
  three read-only routes (`0.6 + 0.6 + 1.5 = 2.7` GiB by default) still fit when write
  workers fill the pool. The refusal names the headroom.
- **Write-cap feasibility warning:** When `DISPATCH_MAX_LIVE_WRITE_WORKERS` times the largest
  cold write reserve (any write class, or the fallback) exceeds `memory.high` minus the
  headroom, a write admission logs a `config warning` line, adds it to the admitted or refused
  line and records it as `pool_feasibility_warning`. It warns only: pool memory, not the
  cap, then bounds cold write workers until earlier ones warm.
- **Release-cut preflight:** `release_cut` checks before any build that dispatch admission
  can start the candidate canary's read-only routes together now (release pause, release
  hold, and the shared pool with every route's read-only reserve at once), and refuses the
  cut with the committed figure and each route's reserve when it cannot. An unreadable plan,
  task store, setting or pool refuses nothing; the canary still decides.
- **Pre-launch admission holds:** A pid-less `spawning` hold with no launch fields reserves
  its full un-decayed `(provider, mode)` class reserve (or the fallback reserve when its
  provider or mode is unknown) until its scope exists, so a rapid fan-out burst is counted
  immediately and refused before `memory.high` is exceeded.
- **Admission snapshot telemetry:** `AdmissionDecision.to_record()` records
  `worker_mem_reserve_class`, `worker_mem_reserve_gib` (the incoming worker's reserve),
  `pool_committed_gib`, `pool_pending_gib`, `pool_measured_worker_bytes`,
  `pool_unmeasured_workers`, `pool_decayed_workers`, `pool_burst_gib`,
  `pool_decayed_write_workers`, `pool_admission_limit_gib`, `write_admission_headroom_gib`
  and `pool_feasibility_warning`. `pool_binding_group` names the group that `pool_committed_gib` and
  `pool_admission_limit_gib` describe. `pool_nonreclaimable_gib` and `pool_limit_gib` are always
  those of `lu.slice`, `dispatch_nonreclaimable_gib` and `dispatch_limit_gib` those of
  `lu-dispatch.slice`. The journal's `attribution` holds the last four in bytes. A memory refusal also lists the measured
  memory, unused reserve and any unmeasured workers for each worker class.
  Disk, subscription meter,
  `MemAvailable`, load, test-slot queue, `memory.high`, and release-pause hard stops are
  unchanged.

### Calibration basis for default matrix entries

The matrix entries below are the fallback for a class without enough measured runs (see
**Measured class reserves** above). Task records do not persist settled cgroup memory peaks,
and the journal's per-scope `memory peak` includes file cache, so neither is the source.
Built-in defaults were calibrated
from live cgroup v2 non-cache (`memory.current - active_file - inactive_file`) snapshots
across 20 running scoped workers on 2026-12-05 (`dispatch list --status running` joined
with scope `memory.current`/`memory.stat`), with conservative headroom for classes absent
from that snapshot and write-mode burst budgets:

| Reserve class | Snapshot `n` | Non-cache min / med / max (GiB) | Anon max (GiB) | Default reserve (GiB) | Basis |
| --- | ---: | --- | ---: | ---: | --- |
| `agy:read-only`, `gemini:read-only` | 5 | 0.36 / 0.39 / 0.42 | 0.42 | 0.60 | 1.43× observed non-cache max |
| `codex:read-only` | 0 | — (bounded by `codex:workspace-write` steady 0.12–0.17) | — | 0.60 | Conservative bound; tune via env |
| `claude:read-only` | 1 | 1.38 / 1.38 / 1.38 | 0.57 | 1.50 | Above observed 1.38 GiB non-cache (anon + slab) |
| `cursor:read-only`, `grok:read-only`, `opencode:read-only` | 0 | — | — | 1.00 | Conservative estimate for unmeasured snapshot classes |
| `claude:orchestrator` | 1 | 0.30 / 0.30 / 0.30 | 0.24 | 0.85 | 2.8× observed non-cache max |
| `agy:orchestrator`, `gemini:orchestrator`, `codex:orchestrator` | 0 | — | — | 0.75 | Conservative bound for API-only orchestrator |
| `cursor:orchestrator`, `grok:orchestrator`, `opencode:orchestrator` | 0 | — | — | 0.85 | Matches `claude:orchestrator` |
| `agy:workspace-write`, `gemini:workspace-write`, `cursor:workspace-write`, `grok:workspace-write`, `opencode:workspace-write` (and `:danger`) | 2 (`agy`) | 0.28 / 0.47 / 0.47 (steady) | 0.46 | 2.00 | Covers local lint/test bursts |
| `claude:workspace-write`, `codex:workspace-write` (and `:danger`) | 6 (`claude`), 5 (`codex`) | `claude` 0.20–0.50; `codex` 0.12–0.17 (steady) | 0.43 / 0.13 | 2.50 | Matches fallback reserve for pytest/build bursts |

An operator override through `DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB` sets the class
fallback and the threshold for deducting measured bursts.
