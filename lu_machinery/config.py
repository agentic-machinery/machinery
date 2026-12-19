"""
Learn Ukrainian Project - machinery configuration.

Dispatch admission floors (``DISPATCH_*``), backed by packaged defaults in
``lu_machinery/config/admission_limits.json`` (runtime overrides are read per
decision via :mod:`lu_machinery.config_layer`). The pedagogical tables (track
settings, immersion policy, wiki coverage, recycle cadence) are product data
and live in ``scripts/curriculum/pedagogy_config.py`` (#12680).

Stdlib-only at import time: installed guardrails hooks import this module
under the stdlib-only import-time dependency contract. ``DISPATCH_*``
constants are loaded lazily on first access so modules importing only
:data:`CTO_SAFE_MODE_FILE` (such as :mod:`lu_machinery.cto_safe_mode` and
isolated publisher fixtures) do not require ``config/admission_limits.json``
at import time.
"""

from __future__ import annotations

from typing import Any

from lu_machinery.common import json_depth, user_config
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer.loader import MAX_DEPTH
from lu_machinery.config_layer.schemas import validate_config

# Dispatch admission (#8645 part A; lu_machinery/orchestration/dispatch_admission.py).
# These constants are the packaged defaults from lu_machinery/config/admission_limits.json.
# Each admission decision reads effective limits once via dispatch_admission.load_thresholds:
# packaged defaults, then the operator-owned runtime override (lu_machinery.config_layer:
# $LU_CONFIG_DIR, host binding config_dir, or /etc/machinery/config), then the deployment
# env file, then explicit DISPATCH_* environment variables. Invalid or untrusted overrides
# raise so admission fails closed. The packaged defaults are generic and conservative; they
# are not any deployment's values.
# Legacy dispatch admission refuses a new write-capable worker (workspace-write, danger)
# when any check fails; a read-only dispatch gets only the release pause and the shared pool
# check (#2107). `--force-admission "<reason>"` can override host checks for one dispatch
# and records its reason. Disk and subscription meter refusals are mandatory. Task admission
# snapshots carry memory, load, and CPU steal counters for measurement.
# Live write workers (spawning/running, pid alive) at which a new one is refused.
DISPATCH_MAX_LIVE_WRITE_WORKERS: int
# Orchestrator turn caps (DRIVERS-1122): live orchestrator turns fleet-wide and live child
# tasks per orchestrator turn. Runtime overrides (admission_limits.json, including
# LU_CONFIG_DIR) set the effective ceiling; DISPATCH_* environment overrides may lower,
# never raise, that ceiling.
DISPATCH_MAX_LIVE_ORCHESTRATORS: int
DISPATCH_MAX_CHILDREN_PER_TURN: int
DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN: int
# Subscription meter limits (#1129). The interval is measured between reservations on the
# same subscription meter.
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER: int
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN: int
DISPATCH_MIN_METER_LAUNCH_INTERVAL_S: float
# /proc/meminfo MemAvailable floor, in GiB.
DISPATCH_MIN_MEM_AVAILABLE_GIB: float
# 1-minute load average divided by os.cpu_count(); refused above this.
DISPATCH_MAX_LOAD_PER_CPU: float
# Shared lu.slice pool (#9975, #2107, #2121, #2960): a worker of any mode is refused when
# the pool's committed memory plus the incoming worker's p50/matrix reserve, in GiB, would
# exceed lu.slice memory.high. Committed is the pool's measured non-reclaimable use
# (memory.current minus file cache) plus unmeasured/pre-launch holds, plus a bounded burst
# margin (DISPATCH_POOL_BURST_MARGIN_GIB) capping measured workers' unused reserves and the
# idle shared test-burst pool together, plus any actively locked test-slot charges minus
# verified-holder credit. A write-capable dispatch must also leave
# DISPATCH_WRITE_ADMISSION_HEADROOM_GIB free. Unknown providers, unknown modes, malformed
# orchestrator metadata, and unmeasured workers fail closed to
# DISPATCH_WORKER_MEM_RESERVE_GIB. Skipped when the cgroup files are missing.
DISPATCH_WORKER_MEM_RESERVE_GIB: float
# Calibrated per-(provider, mode) initial reserves in GiB (#2121), derived from measured
# scope non-cache peaks with a safety margin (see docs/runbooks/admission-psi-shadow.md for
# sample counts and observations). Keys are "<provider>:<mode>" where mode is one of
# read-only, orchestrator, workspace-write, or danger. Override individual entries or add
# providers via the runtime override or DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB (JSON object)
# in the deployment env file; any missing key fails closed to DISPATCH_WORKER_MEM_RESERVE_GIB.
DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB: dict[str, float]
# Per-worker cgroup v2 memory caps in GiB (#2960), keyed by dispatch mode (read-only,
# workspace-write, danger, orchestrator). Applied with MemoryHigh == MemoryMax (so runaways
# OOM-kill cleanly rather than silently throttling into system-wide PSI stalls),
# MemorySwapMax=0, and OOMPolicy=continue. Never disabled on managed hosts.
DISPATCH_WORKER_MEM_CAP_GIB: dict[str, float]
# Measured class reserves (#2311, #2960): the admission sampler records each worker run's
# highest sampled non-cache memory (memory.current minus file cache, test bursts included) per
# reserve class, in batch_state/tasks/dispatch-admission-class-peaks.state. A worker class with
# at least DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES runs in the last
# DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS days books
# max(ceil(pNN * DISPATCH_WORKER_MEM_DECAY_MARGIN), DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB)
# of those peaks (nearest-rank percentile DISPATCH_WORKER_CLASS_PEAK_PERCENTILE, default p50),
# while test-slot pricing stays at DISPATCH_TEST_SLOT_PEAK_PERCENTILE (default p95).
# Fewer runs, or an absent, unreadable or malformed state file, keep the matrix entry.
DISPATCH_WORKER_MEM_RESERVE_PERCENTILE: float
DISPATCH_WORKER_CLASS_PEAK_PERCENTILE: float
DISPATCH_TEST_SLOT_PEAK_PERCENTILE: float
DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS: int
DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES: int
# Fail-closed kernel memory PSI admission gate (#2960): refuse new starts when memory.some
# avg10 exceeds DISPATCH_MEMORY_PSI_MAX_AVG10 (default 20.0%) or avg60 exceeds
# DISPATCH_MEMORY_PSI_MAX_AVG60 (default 15.0%), or when the reading is missing, malformed,
# non-finite, or older than DISPATCH_MEMORY_PSI_MAX_AGE_S (default 5.0 s).
DISPATCH_MEMORY_PSI_MAX_AVG10: float
DISPATCH_MEMORY_PSI_MAX_AVG60: float
DISPATCH_MEMORY_PSI_MAX_AGE_S: float
# Warm-worker reserve adjustment (#2121, #2219, #2960): once a scoped worker of a known class
# has run at least DISPATCH_WORKER_MEM_WARMUP_S seconds since provider_started_at with
# readable cgroup memory.current and memory.stat, its reserve adjusts from its p50/matrix
# initial class reserve to min(MemoryMax, max(recent_nonreclaimable_peak * margin, floor)).
# Track the current and previous sample windows, so a peak is retained for one to two windows
# and then stops affecting admission. Read-only and orchestrator workers always adjust this
# way. Write-capable workers (workspace-write, danger) adjust only while the host test-slot
# pool is readable: their high-water mark leaves out samples taken while they hold test
# slots, and their burst headroom is accounted under the bounded burst margin and any
# actively locked test slots (below). Raw cgroup memory.peak includes reclaimable file page
# cache and is not used. Missing cgroup data, missing provider_started_at, an unreadable peak
# store or an unreadable test-slot pool never adjusts and fails closed.
DISPATCH_WORKER_MEM_WARMUP_S: float
DISPATCH_WORKER_MEM_PEAK_WINDOW_S: int
DISPATCH_WORKER_MEM_DECAY_MARGIN: float
DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB: float
# Shared test-burst pool (admission-reserve-fix): non-cache memory booked per host test slot
# (scripts/common/test_slots.py) for the test runs of warm write workers. The pool books the
# slot count times this figure, less the burst the decayed write workers already use above
# their decayed reserves (already in the pool's measured use), and never more than the
# pending reserve their decay gave up. Basis (2026-12-06): a governed pytest run of the
# admission and release-cut tests raised its worker scope's non-cache memory by 275 MiB at
# -n 2 and 462 MiB at -n 4 (0.12-0.14 GiB per slot, controller included). The 0.5 GiB
# fallback applies until enough per-slot peaks are available for the same calibration as classes.
DISPATCH_TEST_SLOT_MEM_GIB: float
# Bounded speculative burst margin (#2960): upper bound in GiB on the combined unused
# reserves of already-measured live workers plus the idle shared test-burst pool, so N live
# workers cannot stack unused reserves above real capacity. Unmeasured/pre-launch holds,
# actively locked test-slot charges, measured non-cache memory, the incoming worker's
# reserve, and the fail-closed memory PSI gate still apply in full.
DISPATCH_POOL_BURST_MARGIN_GIB: float
# Read-only headroom (admission-reserve-fix): a write-capable dispatch (write worker or
# orchestrator turn) is refused once committed memory plus its reserve would exceed lu.slice
# memory.high minus this many GiB, so read-only reviews and the release contract canary's
# three read-only routes always fit in the rest.
DISPATCH_WRITE_ADMISSION_HEADROOM_GIB: float
# Host test-slot pool (#10662): refused while more test runs than this wait for slots
# (scripts/common/test_slots.py). Skipped when the pool is disabled.
DISPATCH_MAX_TEST_SLOT_QUEUE: int
# Disk of the filesystem holding .worktrees/ (#10776, #10871), in percent used as df reports
# it. Admission never removes anything. At or above the refuse level a new write dispatch is
# refused. At or above the alert level one alert is posted to the epics channel per
# DISPATCH_DISK_ALERT_INTERVAL_S (a failed post retries after DISPATCH_DISK_ALERT_RETRY_S).
# The scheduled hygiene run posts to the cto channel once each time the disk crosses the
# reap level, which must be below the refuse level.
DISPATCH_DISK_REAP_USED_PERCENT: float
DISPATCH_DISK_REFUSE_USED_PERCENT: float
DISPATCH_DISK_ALERT_USED_PERCENT: float
DISPATCH_DISK_ALERT_INTERVAL_S: float
DISPATCH_DISK_ALERT_RETRY_S: float
# Release hold window in seconds (#2132): how long a release hold may hold every launch
# except the hold's own; capped at one hour.
DISPATCH_RELEASE_HOLD_S: float

# CTO seat safe mode (lu_machinery/cto_safe_mode.py). The CTO supervisor writes this file after two
# consecutive fast deaths of the CTO seat and clears it only with its own clear command. While it
# exists, new write dispatches and pr-merge from the CTO seat are refused; dispatched workers are not.
CTO_SAFE_MODE_ENTRY = "cto-seat/safe-mode.json"
# Keep the supervisor's published path for this release. The reader resolves the entry separately.
CTO_SAFE_MODE_DEFAULT = f"~/.config/{user_config.LEGACY_CONFIG_DIR_NAME}/{CTO_SAFE_MODE_ENTRY}"
CTO_SAFE_MODE_FILE = CTO_SAFE_MODE_DEFAULT

_DISPATCH_CONSTANT_NAMES = frozenset({
    "DISPATCH_MAX_LIVE_WRITE_WORKERS",
    "DISPATCH_MAX_LIVE_ORCHESTRATORS",
    "DISPATCH_MAX_CHILDREN_PER_TURN",
    "DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN",
    "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER",
    "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN",
    "DISPATCH_MIN_METER_LAUNCH_INTERVAL_S",
    "DISPATCH_MIN_MEM_AVAILABLE_GIB",
    "DISPATCH_MAX_LOAD_PER_CPU",
    "DISPATCH_WORKER_MEM_RESERVE_GIB",
    "DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB",
    "DISPATCH_WORKER_MEM_CAP_GIB",
    "DISPATCH_WORKER_MEM_RESERVE_PERCENTILE",
    "DISPATCH_WORKER_CLASS_PEAK_PERCENTILE",
    "DISPATCH_TEST_SLOT_PEAK_PERCENTILE",
    "DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS",
    "DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES",
    "DISPATCH_MEMORY_PSI_MAX_AVG10",
    "DISPATCH_MEMORY_PSI_MAX_AVG60",
    "DISPATCH_MEMORY_PSI_MAX_AGE_S",
    "DISPATCH_WORKER_MEM_WARMUP_S",
    "DISPATCH_WORKER_MEM_PEAK_WINDOW_S",
    "DISPATCH_WORKER_MEM_DECAY_MARGIN",
    "DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB",
    "DISPATCH_TEST_SLOT_MEM_GIB",
    "DISPATCH_POOL_BURST_MARGIN_GIB",
    "DISPATCH_WRITE_ADMISSION_HEADROOM_GIB",
    "DISPATCH_MAX_TEST_SLOT_QUEUE",
    "DISPATCH_DISK_REAP_USED_PERCENT",
    "DISPATCH_DISK_REFUSE_USED_PERCENT",
    "DISPATCH_DISK_ALERT_USED_PERCENT",
    "DISPATCH_DISK_ALERT_INTERVAL_S",
    "DISPATCH_DISK_ALERT_RETRY_S",
    "DISPATCH_RELEASE_HOLD_S",
})


def _load_packaged_admission_defaults() -> dict[str, Any]:
    """Load the packaged ``admission`` section; runtime overrides are read per decision, never at import."""
    path = machinery_path("config/admission_limits.json")
    data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=MAX_DEPTH)
    validate_config("admission_limits.json", data, path)
    admission: dict[str, Any] = data["admission"]
    return admission


def _populate_admission_defaults() -> dict[str, Any]:
    admission = _load_packaged_admission_defaults()
    class_peaks: dict[str, Any] = admission["class_peaks"]
    memory_psi: dict[str, Any] = admission["memory_psi"]
    decay: dict[str, Any] = admission["decay"]
    disk: dict[str, Any] = admission["disk"]
    disk_alert: dict[str, Any] = admission["disk_alert"]
    values: dict[str, Any] = {
        "DISPATCH_MAX_LIVE_WRITE_WORKERS": int(admission["max_live_write_workers"]),
        "DISPATCH_MAX_LIVE_ORCHESTRATORS": int(admission["max_live_orchestrators"]),
        "DISPATCH_MAX_CHILDREN_PER_TURN": int(admission["max_children_per_turn"]),
        "DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN": int(admission["max_review_children_per_turn"]),
        "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER": int(admission["max_live_write_workers_per_meter"]),
        "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN": int(
            admission["max_live_write_workers_per_meter_unknown"]
        ),
        "DISPATCH_MIN_METER_LAUNCH_INTERVAL_S": float(admission["min_meter_launch_interval_s"]),
        "DISPATCH_MIN_MEM_AVAILABLE_GIB": float(admission["min_mem_available_gib"]),
        "DISPATCH_MAX_LOAD_PER_CPU": float(admission["max_load_per_cpu"]),
        "DISPATCH_WORKER_MEM_RESERVE_GIB": float(admission["worker_mem_reserve_gib"]),
        "DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB": {
            str(key): float(value) for key, value in admission["worker_mem_reserve_matrix_gib"].items()
        },
        "DISPATCH_WORKER_MEM_CAP_GIB": {
            str(key): float(value) for key, value in admission["worker_mem_cap_gib"].items()
        },
        "DISPATCH_WORKER_MEM_RESERVE_PERCENTILE": float(class_peaks["worker_class_peak_percentile"]),
        "DISPATCH_WORKER_CLASS_PEAK_PERCENTILE": float(class_peaks["worker_class_peak_percentile"]),
        "DISPATCH_TEST_SLOT_PEAK_PERCENTILE": float(class_peaks["test_slot_peak_percentile"]),
        "DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS": int(class_peaks["window_days"]),
        "DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES": int(class_peaks["min_samples"]),
        "DISPATCH_MEMORY_PSI_MAX_AVG10": float(memory_psi["max_avg10"]),
        "DISPATCH_MEMORY_PSI_MAX_AVG60": float(memory_psi["max_avg60"]),
        "DISPATCH_MEMORY_PSI_MAX_AGE_S": float(memory_psi["max_sample_age_s"]),
        "DISPATCH_WORKER_MEM_WARMUP_S": float(decay["warmup_s"]),
        "DISPATCH_WORKER_MEM_PEAK_WINDOW_S": int(decay["peak_window_s"]),
        "DISPATCH_WORKER_MEM_DECAY_MARGIN": float(decay["margin"]),
        "DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB": float(decay["floor_gib"]),
        "DISPATCH_TEST_SLOT_MEM_GIB": float(admission["test_slot_mem_gib"]),
        "DISPATCH_POOL_BURST_MARGIN_GIB": float(admission["pool_burst_margin_gib"]),
        "DISPATCH_WRITE_ADMISSION_HEADROOM_GIB": float(admission["write_admission_headroom_gib"]),
        "DISPATCH_MAX_TEST_SLOT_QUEUE": int(admission["max_test_slot_queue"]),
        "DISPATCH_DISK_REAP_USED_PERCENT": float(disk["reap_pct"]),
        "DISPATCH_DISK_REFUSE_USED_PERCENT": float(disk["refuse_pct"]),
        "DISPATCH_DISK_ALERT_USED_PERCENT": float(disk["alert_pct"]),
        "DISPATCH_DISK_ALERT_INTERVAL_S": float(disk_alert["interval_s"]),
        "DISPATCH_DISK_ALERT_RETRY_S": float(disk_alert["retry_s"]),
        "DISPATCH_RELEASE_HOLD_S": float(admission["release_hold_s"]),
    }
    globals().update(values)
    return values


def __getattr__(name: str) -> Any:
    if name in _DISPATCH_CONSTANT_NAMES:
        return _populate_admission_defaults()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _DISPATCH_CONSTANT_NAMES)
