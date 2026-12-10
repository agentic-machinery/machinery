"""
Learn Ukrainian Project - machinery configuration.

Dispatch admission floors (``DISPATCH_*``). The pedagogical tables (track
settings, immersion policy, wiki coverage, recycle cadence) are product data
and live in ``scripts/curriculum/pedagogy_config.py`` (#12680).
"""

# Dispatch admission (#8645 part A; scripts/orchestration/dispatch_admission.py).
# Legacy dispatch admission refuses a new write-capable worker (workspace-write,
# danger) when any check fails; a read-only dispatch gets only the release pause
# and the shared pool check (#2107). An environment
# variable with the same name overrides each default; `--force-admission
# "<reason>"` can override host checks for one dispatch and records its reason.
# Disk and subscription meter refusals are mandatory.
# The defaults below are generic and deliberately conservative; they are not
# any deployment's values. Each host sets its real values through the
# environment overrides or the deployment env file read by
# dispatch_admission.load_thresholds (see the private operations docs). Task
# admission snapshots carry memory, load, and CPU steal counters for measurement.
# Live write workers (spawning/running, pid alive) at which a new one is refused.
DISPATCH_MAX_LIVE_WRITE_WORKERS = 2
# Orchestrator turn caps (DRIVERS-1122): live orchestrator turns fleet-wide and
# child tasks dispatched by a single orchestrator turn.
DISPATCH_MAX_LIVE_ORCHESTRATORS = 2
DISPATCH_MAX_CHILDREN_PER_TURN = 4
# Subscription meter limits (#1129). The interval is measured between reservations
# on the same subscription meter.
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER = 8
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN = 2
DISPATCH_MIN_METER_LAUNCH_INTERVAL_S = 30.0
# /proc/meminfo MemAvailable floor, in GiB.
DISPATCH_MIN_MEM_AVAILABLE_GIB = 8.5
# 1-minute load average divided by os.cpu_count(); refused above this.
DISPATCH_MAX_LOAD_PER_CPU = 1.0
# Shared lu.slice pool (#9975, #2107, #2121): a worker of any mode is refused
# when the pool's committed memory plus the incoming worker's reserve, in GiB,
# would exceed lu.slice memory.high. Committed is the pool's non-reclaimable
# use (memory.current minus file cache) plus, for each live worker of any mode,
# the part of its effective reserve it does not use yet, plus the shared
# test-burst pool. A write-capable dispatch must also leave
# DISPATCH_WRITE_ADMISSION_HEADROOM_GIB free. Unknown providers,
# unknown modes, malformed orchestrator metadata, and unmeasured workers fail
# closed to DISPATCH_WORKER_MEM_RESERVE_GIB. Skipped when the cgroup files are
# missing.
DISPATCH_WORKER_MEM_RESERVE_GIB = 2.5
# Calibrated per-(provider, mode) initial reserves in GiB (#2121), derived from
# measured scope non-cache peaks with a safety margin (see
# docs/runbooks/admission-psi-shadow.md for sample counts and observations).
# Keys are "<provider>:<mode>" where mode is one of read-only, orchestrator,
# workspace-write, or danger. Override individual entries or add providers via
# DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB (JSON object) in the deployment env
# file; any missing key fails closed to DISPATCH_WORKER_MEM_RESERVE_GIB.
DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB: dict[str, float] = {
    "agy:read-only": 0.6,
    "gemini:read-only": 0.6,
    "codex:read-only": 0.6,
    "claude:read-only": 1.5,
    "cursor:read-only": 1.0,
    "grok:read-only": 1.0,
    "opencode:read-only": 1.0,
    "agy:orchestrator": 0.75,
    "gemini:orchestrator": 0.75,
    "codex:orchestrator": 0.75,
    "claude:orchestrator": 0.85,
    "cursor:orchestrator": 0.85,
    "grok:orchestrator": 0.85,
    "opencode:orchestrator": 0.85,
    "agy:workspace-write": 2.0,
    "gemini:workspace-write": 2.0,
    "codex:workspace-write": 2.5,
    "claude:workspace-write": 2.5,
    "cursor:workspace-write": 2.0,
    "grok:workspace-write": 2.0,
    "opencode:workspace-write": 2.0,
    "agy:danger": 2.0,
    "gemini:danger": 2.0,
    "codex:danger": 2.5,
    "claude:danger": 2.5,
    "cursor:danger": 2.0,
    "grok:danger": 2.0,
    "opencode:danger": 2.0,
}
# Measured class reserves (#2311): the admission sampler records each worker
# run's highest sampled non-cache memory (memory.current minus file cache,
# test bursts included) per reserve class, in
# batch_state/tasks/dispatch-admission-class-peaks.state. A class with at least
# DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES runs in the last
# DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS days books
# max(ceil(pNN * DISPATCH_WORKER_MEM_DECAY_MARGIN), DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB)
# of those peaks (nearest-rank percentile DISPATCH_WORKER_MEM_RESERVE_PERCENTILE)
# when that is below its matrix entry above; a measured reserve never raises a
# booking. Fewer runs, or an absent, unreadable or malformed state file, keep
# the matrix entry.
DISPATCH_WORKER_MEM_RESERVE_PERCENTILE = 95.0
DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS = 7
DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES = 20
# Warm-worker reserve decay (#2121, #2219): once a scoped worker
# of a known class has run at least DISPATCH_WORKER_MEM_WARMUP_S seconds since
# provider_started_at with readable cgroup memory.current and memory.stat, its
# reserve decays from its initial class reserve to
# min(initial, max(recent_nonreclaimable_peak * margin, floor)). Track the
# current and previous sample windows, so a peak is retained for one to two
# windows and then stops affecting admission.
# Read-only and orchestrator workers always decay this way. Write-capable
# workers (workspace-write, danger) decay only while the host test-slot pool is
# readable: their high-water mark leaves out samples taken while they hold test
# slots, and the test bursts they gave up are booked once, in a shared burst pool
# (below). Raw cgroup memory.peak includes reclaimable file page cache and is not
# used. Missing cgroup data, missing provider_started_at, an unreadable peak store
# or an unreadable test-slot pool never decays and fails closed.
DISPATCH_WORKER_MEM_WARMUP_S = 60.0
DISPATCH_WORKER_MEM_PEAK_WINDOW_S = 60
DISPATCH_WORKER_MEM_DECAY_MARGIN = 1.25
DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB = 0.25
# Shared test-burst pool (admission-reserve-fix): non-cache memory booked per
# host test slot (scripts/common/test_slots.py) for the test runs of warm write
# workers. The pool books the slot count times this figure, less the burst the
# decayed write workers already use above their decayed reserves (already in the
# pool's measured use), and never more than the pending reserve their decay gave
# up. Basis (2026-12-06): a governed pytest run of the
# admission and release-cut tests raised its worker scope's non-cache memory by
# 275 MiB at -n 2 and 462 MiB at -n 4 (0.12-0.14 GiB per slot, controller
# included); 0.5 GiB leaves about 3.6x for heavier suites.
DISPATCH_TEST_SLOT_MEM_GIB = 0.5
# Read-only headroom (admission-reserve-fix): a write-capable dispatch (write
# worker or orchestrator turn) is refused once committed memory plus its reserve
# would exceed lu.slice memory.high minus this many GiB, so read-only reviews and
# the release contract canary's three read-only routes always fit in the rest.
DISPATCH_WRITE_ADMISSION_HEADROOM_GIB = 3.5
# Host test-slot pool (#10662): refused while more test runs than this wait for
# slots (scripts/common/test_slots.py). Skipped when the pool is disabled.
DISPATCH_MAX_TEST_SLOT_QUEUE = 4
# Disk of the filesystem holding .worktrees/ (#10776, #10871), in percent used
# as df reports it. Admission never removes anything. At or above the refuse
# level a new write dispatch is refused. At or above the alert level (75% used)
# one alert is posted to the epics channel per 6 hours. The scheduled hygiene
# run posts to the cto channel once each time the disk crosses the reap level,
# which must be below the refuse level.
DISPATCH_DISK_REAP_USED_PERCENT = 85.0
DISPATCH_DISK_REFUSE_USED_PERCENT = 90.0
DISPATCH_DISK_ALERT_USED_PERCENT = 75.0

# CTO seat safe mode (lu_machinery/cto_safe_mode.py). The CTO supervisor writes this file after two
# consecutive fast deaths of the CTO seat and clears it only with its own clear command. While it
# exists, new write dispatches and pr-merge from the CTO seat are refused; dispatched workers are not.
# A relative value names the file in the home directory's machinery user config directory
# (lu_machinery.common.user_config, with its one-release learn-ukrainian fallback); an absolute one is used as is.
CTO_SAFE_MODE_FILE = "cto-seat/safe-mode.json"
