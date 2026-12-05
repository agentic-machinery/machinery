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
and decays warm, measured scopes toward a per-worker monotone non-cache high-water mark:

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
- **Warm-worker decay (`DISPATCH_WORKER_MEM_WARMUP_S` default `60`,
  `DISPATCH_WORKER_MEM_DECAY_MARGIN` default `1.25`,
  `DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB` default `0.25`):**
  - Applies **only** to steady API-bound classes (`read-only` and `orchestrator`).
    Write-capable classes (`workspace-write`, `danger`) **never decay** and always retain
    their full configured class reserve so local `pytest`/`mypy`/build bursts between
    admission samples cannot over-commit `lu.slice`.
  - Warm-up age is measured strictly from `provider_started_at` (written when the provider
    process starts), never from `started_at` (admission time, which includes worktree/setup
    delay). Missing, unparsable, or future `provider_started_at` never decays.
  - Every admission evaluation records a monotone per-worker non-cache high-water mark
    (`max(prior_hwm, memory.current - active_file - inactive_file)`) for live `read-only`
    and `orchestrator` workers keyed by `task_id:run_nonce` in
    `dispatch-admission-hwm.state` beside the admission lock (no `.json` suffix; writers
    serialize on `dispatch-admission-hwm.lock` with a 2 s bounded timeout and write
    atomically via temp file + `fsync` + `os.replace`, pruned to currently live workers;
    `record_shadow=False` callers read lock-free via `O_NOFOLLOW`).
  - Once `provider_started_at` age reaches `warmup_s`, a scoped `read-only` or
    `orchestrator` worker of a known class decays to
    `min(initial_class_reserve, max(ceil(hwm * margin), floor))`. Malformed JSON logs a
    warning, self-heals to the current live samples for subsequent calls, and fails closed
    (no decay) for the corrupted evaluation. Symlinks, non-regular files, missing run
    identity, or lock/I/O failures log a warning and fail closed (no decay) without
    modifying the path.
  - Linux cgroup v2 `memory.peak` is intentionally not used because it latches reclaimable
    file page cache (`active_file + inactive_file`) across the scope's lifetime, inflating
    apparent peaks by 5–24× over non-reclaimable memory and reproducing flat-reserve
    starvation.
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

### Calibration basis for default matrix entries

Task records on `main` do not persist settled cgroup memory peaks yet, so a 7-day
historical peak ledger does not exist in stored records. Built-in defaults were calibrated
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

Operators override any class via `DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB` as measured HWM
and `pool_measured_worker_bytes` history accumulates.
