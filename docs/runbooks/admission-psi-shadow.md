# Admission PSI shadow observations

Issue #10802 S2 adds local calibration observations to `dispatch_admission`.
The memory, load, worker-cap, pool, test-slot, and disk decisions remain authoritative.
The observer never authorizes workers, calls a provider, starts a service, or terminates processes.

## Candidate signal

The CPU `some` candidate refuses above 40% `avg10` or above 30% `avg60`.
Recovery requires both values below 25% and 20%, respectively, for 60 seconds of observations.
Equality remains in the hysteresis band. The previous decision persists within that band.
The first decision is unknown unless a stop threshold is exceeded or recovery is observed.
Missing or malformed CPU PSI resets the candidate to unknown.
A sample gap above 60 seconds or a backward clock resets continuity to unknown.
These values are calibration candidates, not enforcement thresholds.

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

Each write-capable `precheck` and `evaluate` samples the current load decision,
candidate PSI decision, PSI windows, phase, and current admission-check decision.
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
An enforcement change requires a separate approved delivery.

## Calibrated `lu.slice` worker memory reserves (#2121)

The shared `lu.slice` pool check (#9975, #2107) prevents bursts of any mode (read-only,
orchestrator, or write-capable) from over-committing `lu.slice` `memory.high` (`memory.max`
when `high` is unset). Instead of charging one flat reserve to every live worker forever,
`dispatch_admission` books each worker from a configurable `(provider, mode)` reserve matrix
and decays warm, measured scopes toward their observed non-reclaimable use:

- **Fallback reserve (`DISPATCH_WORKER_MEM_RESERVE_GIB`, default `2.5` GiB):** Fail-closed
  reserve used for unknown providers, unknown modes, malformed `orchestrator` metadata, and
  any launched or running worker whose scope cgroup cannot be read (including `popen-fallback`
  and missing or unreadable `memory.current`/`memory.stat`).
- **Per-`(provider, mode)` reserve matrix (`DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB`):** JSON
  object overriding or extending `lu_machinery.config.DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB`
  in the deployment env file (`dispatch-admission.env`) or environment. Keys must match
  `<provider>:<mode>` where `<mode>` is `read-only`, `orchestrator`, `workspace-write`, or
  `danger`. Built-in defaults reflect measured scope non-cache peaks plus safety margin:
  `read-only` cloud workers `0.6–0.75` GiB (`agy`/`gemini`/`codex` `0.6`, `claude`/`cursor`/`grok`/`opencode` `0.75`),
  `orchestrator` turns `0.75–0.85` GiB, and `workspace-write`/`danger` workers `2.0–2.5` GiB.
  Malformed JSON, duplicate keys, non-finite numbers, negative values, or invalid key formats
  raise `ValueError` (fail closed, exit 2).
- **Warm-worker decay (`DISPATCH_WORKER_MEM_WARMUP_S` default `60`,
  `DISPATCH_WORKER_MEM_DECAY_MARGIN` default `1.25`,
  `DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB` default `0.25`):** Once a scoped worker of a known
  `(provider, mode)` class has been running for at least `warmup_s` seconds and exposes
  readable `memory.current` and `memory.stat`, its effective reserve decays to
  `min(initial_class_reserve, max(ceil(nonreclaimable * margin), floor))`. Linux cgroup v2
  `memory.peak` is intentionally not used because it latches reclaimable file page cache
  (`active_file + inactive_file`) across the scope's lifetime, inflating apparent peaks by
  5–24× over actual non-reclaimable memory and reproducing flat-reserve starvation. Young
  scopes (`< warmup_s`), unknown classes, or missing/future `started_at` never decay.
- **Pre-launch admission holds:** A pid-less `spawning` hold with no launch fields reserves
  its full un-decayed `(provider, mode)` class reserve (or the fallback reserve when its
  provider or mode is unknown) until its scope exists, so a rapid fan-out burst is counted
  immediately and refused before `memory.high` is exceeded.
- **Admission snapshot telemetry:** `AdmissionDecision.to_record()` records
  `worker_mem_reserve_class`, `worker_mem_reserve_gib` (the incoming worker's reserve),
  `pool_committed_gib`, `pool_pending_gib`, `pool_measured_worker_bytes`,
  `pool_unmeasured_workers`, and `pool_decayed_workers`. Disk, subscription meter,
  `MemAvailable`, load, test-slot queue, `memory.high`, and release-pause hard stops are
  unchanged.
