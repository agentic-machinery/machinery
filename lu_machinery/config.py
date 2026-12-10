"""
Learn Ukrainian Project - machinery configuration.

Dispatch admission floors (``DISPATCH_*``), backed by packaged defaults in
``lu_machinery/config/admission_limits.json`` (runtime overrides are read per
decision via :mod:`lu_machinery.config_layer`). The pedagogical tables (track
settings, immersion policy, wiki coverage, recycle cadence) are product data
and live in ``scripts/curriculum/pedagogy_config.py`` (#12680).

Stdlib-only at import time: installed guardrails hooks import this module
under the stdlib-only import-time dependency contract.
"""

from __future__ import annotations

from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer.loader import MAX_DEPTH
from lu_machinery.config_layer.schemas import validate_config


def _load_packaged_admission_defaults() -> dict[str, Any]:
    """Load the packaged ``admission`` section; runtime overrides are read per decision, never at import."""
    path = machinery_path("config/admission_limits.json")
    data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=MAX_DEPTH)
    validate_config("admission_limits.json", data, path)
    admission: dict[str, Any] = data["admission"]
    return admission


_ADMISSION = _load_packaged_admission_defaults()
_CLASS_PEAKS: dict[str, Any] = _ADMISSION["class_peaks"]
_DECAY: dict[str, Any] = _ADMISSION["decay"]
_DISK: dict[str, Any] = _ADMISSION["disk"]
_DISK_ALERT: dict[str, Any] = _ADMISSION["disk_alert"]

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
DISPATCH_MAX_LIVE_WRITE_WORKERS: int = int(_ADMISSION["max_live_write_workers"])
# Orchestrator turn caps (DRIVERS-1122): live orchestrator turns fleet-wide and live child
# tasks per orchestrator turn. Runtime overrides (admission_limits.json, including
# LU_CONFIG_DIR) set the effective ceiling; DISPATCH_* environment overrides may lower,
# never raise, that ceiling.
DISPATCH_MAX_LIVE_ORCHESTRATORS: int = int(_ADMISSION["max_live_orchestrators"])
DISPATCH_MAX_CHILDREN_PER_TURN: int = int(_ADMISSION["max_children_per_turn"])
# Subscription meter limits (#1129). The interval is measured between reservations on the
# same subscription meter.
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER: int = int(_ADMISSION["max_live_write_workers_per_meter"])
DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN: int = int(
    _ADMISSION["max_live_write_workers_per_meter_unknown"]
)
DISPATCH_MIN_METER_LAUNCH_INTERVAL_S: float = float(_ADMISSION["min_meter_launch_interval_s"])
# /proc/meminfo MemAvailable floor, in GiB.
DISPATCH_MIN_MEM_AVAILABLE_GIB: float = float(_ADMISSION["min_mem_available_gib"])
# 1-minute load average divided by os.cpu_count(); refused above this.
DISPATCH_MAX_LOAD_PER_CPU: float = float(_ADMISSION["max_load_per_cpu"])
# Shared lu.slice pool (#9975, #2107, #2121): a worker of any mode is refused when the
# pool's committed memory plus the incoming worker's reserve, in GiB, would exceed lu.slice
# memory.high. Committed is the pool's non-reclaimable use (memory.current minus file cache)
# plus, for each live worker of any mode, the part of its effective reserve it does not use
# yet, plus the shared test-burst pool. A write-capable dispatch must also leave
# DISPATCH_WRITE_ADMISSION_HEADROOM_GIB free. Unknown providers, unknown modes, malformed
# orchestrator metadata, and unmeasured workers fail closed to
# DISPATCH_WORKER_MEM_RESERVE_GIB. Skipped when the cgroup files are missing.
DISPATCH_WORKER_MEM_RESERVE_GIB: float = float(_ADMISSION["worker_mem_reserve_gib"])
# Calibrated per-(provider, mode) initial reserves in GiB (#2121), derived from measured
# scope non-cache peaks with a safety margin (see docs/runbooks/admission-psi-shadow.md for
# sample counts and observations). Keys are "<provider>:<mode>" where mode is one of
# read-only, orchestrator, workspace-write, or danger. Override individual entries or add
# providers via the runtime override or DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB (JSON object)
# in the deployment env file; any missing key fails closed to DISPATCH_WORKER_MEM_RESERVE_GIB.
DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB: dict[str, float] = {
    str(key): float(value) for key, value in _ADMISSION["worker_mem_reserve_matrix_gib"].items()
}
# Measured class reserves (#2311): the admission sampler records each worker run's highest
# sampled non-cache memory (memory.current minus file cache, test bursts included) per
# reserve class, in batch_state/tasks/dispatch-admission-class-peaks.state. A class with at
# least DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES runs in the last
# DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS days books
# max(ceil(pNN * DISPATCH_WORKER_MEM_DECAY_MARGIN), DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB)
# of those peaks (nearest-rank percentile DISPATCH_WORKER_MEM_RESERVE_PERCENTILE) when that
# is below its matrix entry above; a measured reserve never raises a booking. Fewer runs, or
# an absent, unreadable or malformed state file, keep the matrix entry.
DISPATCH_WORKER_MEM_RESERVE_PERCENTILE: float = float(_CLASS_PEAKS["percentile"])
DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS: int = int(_CLASS_PEAKS["window_days"])
DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES: int = int(_CLASS_PEAKS["min_samples"])
# Warm-worker reserve decay (#2121, #2219): once a scoped worker of a known class has run at
# least DISPATCH_WORKER_MEM_WARMUP_S seconds since provider_started_at with readable cgroup
# memory.current and memory.stat, its reserve decays from its initial class reserve to
# min(initial, max(recent_nonreclaimable_peak * margin, floor)). Track the current and
# previous sample windows, so a peak is retained for one to two windows and then stops
# affecting admission. Read-only and orchestrator workers always decay this way.
# Write-capable workers (workspace-write, danger) decay only while the host test-slot pool
# is readable: their high-water mark leaves out samples taken while they hold test slots,
# and the test bursts they gave up are booked once, in a shared burst pool (below). Raw
# cgroup memory.peak includes reclaimable file page cache and is not used. Missing cgroup
# data, missing provider_started_at, an unreadable peak store or an unreadable test-slot
# pool never decays and fails closed.
DISPATCH_WORKER_MEM_WARMUP_S: float = float(_DECAY["warmup_s"])
DISPATCH_WORKER_MEM_PEAK_WINDOW_S: int = int(_DECAY["peak_window_s"])
DISPATCH_WORKER_MEM_DECAY_MARGIN: float = float(_DECAY["margin"])
DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB: float = float(_DECAY["floor_gib"])
# Shared test-burst pool (admission-reserve-fix): non-cache memory booked per host test slot
# (scripts/common/test_slots.py) for the test runs of warm write workers. The pool books the
# slot count times this figure, less the burst the decayed write workers already use above
# their decayed reserves (already in the pool's measured use), and never more than the
# pending reserve their decay gave up. Basis (2026-12-06): a governed pytest run of the
# admission and release-cut tests raised its worker scope's non-cache memory by 275 MiB at
# -n 2 and 462 MiB at -n 4 (0.12-0.14 GiB per slot, controller included); 0.5 GiB leaves
# about 3.6x for heavier suites.
DISPATCH_TEST_SLOT_MEM_GIB: float = float(_ADMISSION["test_slot_mem_gib"])
# Read-only headroom (admission-reserve-fix): a write-capable dispatch (write worker or
# orchestrator turn) is refused once committed memory plus its reserve would exceed lu.slice
# memory.high minus this many GiB, so read-only reviews and the release contract canary's
# three read-only routes always fit in the rest.
DISPATCH_WRITE_ADMISSION_HEADROOM_GIB: float = float(_ADMISSION["write_admission_headroom_gib"])
# Host test-slot pool (#10662): refused while more test runs than this wait for slots
# (scripts/common/test_slots.py). Skipped when the pool is disabled.
DISPATCH_MAX_TEST_SLOT_QUEUE: int = int(_ADMISSION["max_test_slot_queue"])
# Disk of the filesystem holding .worktrees/ (#10776, #10871), in percent used as df reports
# it. Admission never removes anything. At or above the refuse level a new write dispatch is
# refused. At or above the alert level one alert is posted to the epics channel per
# DISPATCH_DISK_ALERT_INTERVAL_S (a failed post retries after DISPATCH_DISK_ALERT_RETRY_S).
# The scheduled hygiene run posts to the cto channel once each time the disk crosses the
# reap level, which must be below the refuse level.
DISPATCH_DISK_REAP_USED_PERCENT: float = float(_DISK["reap_pct"])
DISPATCH_DISK_REFUSE_USED_PERCENT: float = float(_DISK["refuse_pct"])
DISPATCH_DISK_ALERT_USED_PERCENT: float = float(_DISK["alert_pct"])
DISPATCH_DISK_ALERT_INTERVAL_S: float = float(_DISK_ALERT["interval_s"])
DISPATCH_DISK_ALERT_RETRY_S: float = float(_DISK_ALERT["retry_s"])
# Release hold window in seconds (#2132): how long a release hold may hold every launch
# except the hold's own; capped at one hour.
DISPATCH_RELEASE_HOLD_S: float = float(_ADMISSION["release_hold_s"])

# CTO seat safe mode (lu_machinery/cto_safe_mode.py). The CTO supervisor writes this file after two
# consecutive fast deaths of the CTO seat and clears it only with its own clear command. While it
# exists, new write dispatches and pr-merge from the CTO seat are refused; dispatched workers are not.
CTO_SAFE_MODE_FILE = "~/.config/learn-ukrainian/cto-seat/safe-mode.json"
