"""Host admission for delegate dispatches (#8645 part A).

On 2026-09-24 a global OOM on the dispatch host killed the infra driver
and eight workers; nothing read memory or CPU before admitting a worker
(``docs/bug-autopsies/2026-09-24-dispatch-fanout-oom.md``). ``dispatch.py
dispatch`` and ``scripts.fleet.capacity_pick`` both call :func:`evaluate`, so
the admission line an operator reads is the decision dispatch makes.

A write-capable dispatch (``workspace-write``, ``danger``) is admitted only when
every check passes. Local read-only workers share the CPU limit (#2771) and
memory pool (#2107), along with release and applicable meter holds.

* **Live write workers below the cap.** A worker is live when its record says
  ``spawning``/``running``, its mode is write-capable and its pid is alive. A
  ``spawning`` record without a pid holds a slot while the dispatcher that owns
  it is alive when it names that dispatcher: an admission hold
  (``admission_hold``, published under the lock before any worktree side
  effect) or a worktree reservation (``worktree_prep``, which lives as long as
  a slow ``git worktree add``, up to 900 s). Any other pid-less ``spawning``
  record holds a slot for :data:`PIDLESS_SPAWNING_GRACE_S`: dispatch publishes
  the record, then writes the Popen pid. A ``started_at`` more than
  :data:`PIDLESS_CLOCK_SKEW_S` in the future holds no slot (logged), so a bad
  clock cannot pin one. A dead pid, or a pid-less record whose dispatcher is
  provably gone, never holds a slot; the caller may sweep it to ``crashed``
  through ``on_dead``, which returns ``True`` only when it wrote the record.
* **Subscription meter limits (#1129).** A metered write dispatch needs a free
  slot under ``DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER`` and enough time
  since its meter's last launch reservation. Recent rate limiting and known
  near-cap or exhausted meters defer new writes, as does a pool its bound drain
  plan closes (``conserve``). A closed Grok/Cursor pool also holds read-only
  dispatches (``READ_ONLY_CONSERVE_METERS``).
* **``MemAvailable``** from ``/proc/meminfo`` at or above the floor.
* **CPU:** the 1-minute load average divided by ``os.cpu_count()`` at or below
  the limit.
* **Shared pool headroom (#9975, #2107, #2121, #2960).** ``lu.slice`` is the capped
  pool drivers and workers share; ``lu-dispatch.slice`` inside it holds only the
  workers and has a lower limit. The committed memory of each plus the incoming
  worker's calibrated reserve must stay at or below its ``memory.high``. The group
  with the least room decides and a refusal names it. An inner group without a
  limit or without memory files sets none; one whose files cannot be read refuses. A
  write-capable dispatch (write worker or orchestrator turn) must also leave
  :data:`ENV_WRITE_ADMISSION_HEADROOM_GIB` free for read-only work.
  Committed is the pool's measured non-reclaimable use (``memory.current`` minus
  file cache from ``memory.stat``) plus unmeasured/pre-launch holds and
  cold/fail-closed measured workers (within ``worker_mem_warmup_s``, missing/corrupt
  HWM or timestamp, or write workers without a readable test-slot pool), plus a
  bounded burst margin (:data:`ENV_POOL_BURST_MARGIN_GIB`, default 0.0 GiB)
  capping the combined unused reserves of already-warm workers (``entry.warm``)
  and any idle shared test-burst pool so warm workers and idle burst pools are
  charged strictly at measured use rather than held in advance, plus any actively
  locked lock-census test-slot charges minus verified-holder credit. Initial reserves come from the configurable ``(provider, mode)`` matrix
  (:data:`ENV_WORKER_MEM_RESERVE_MATRIX_GIB`), adjusted to a class's measured
  worker peaks (:func:`measured_class_reserves`: nearest-rank p50
  ``worker_class_peak_percentile`` of the last 7 days' runs times the decay
  margin, once a class has 20 runs; #2311, #2960). Write-capable classes
  (``workspace-write``, ``danger``) adjust only while the host test-slot pool
  attributes their test bursts: samples taken while they hold test slots stay
  out of their recent peak, and burst accounting anchors each calibrated write
  class to its p95/matrix ``burst_baseline`` rather than its p50 cold booking.
  On the shared host two slots are resident and additional locked slots remain
  charged until the last holder exits; only verified holders earn credit for
  growth, and per-slot peaks stay calibrated at p95 (``test_slot_peak_percentile``),
  falling back to :data:`ENV_TEST_SLOT_MEM_GIB` until enough runs have been
  sampled. Once a scoped worker of a known class has run at least
  :data:`ENV_WORKER_MEM_WARMUP_S` seconds since ``provider_started_at`` with
  readable non-cache cgroup memory, its reserve adjusts to
  ``min(MemoryMax, max(recent_nonreclaimable_peak * margin, floor))`` using the
  current and previous sample windows stored atomically in
  :data:`POOL_HWM_STATE_NAME` (bounded by the worker's per-worker ``MemoryMax``
  cap rather than its p50 initial reserve; raw cgroup ``memory.peak`` includes
  reclaimable page cache and is not used). Unknown providers or modes, malformed
  orchestrator metadata, and launched workers whose scope cgroup cannot be read
  fail closed to the full fallback reserve (:data:`ENV_WORKER_MEM_RESERVE_GIB`).
  Missing pool cgroup files (CI, macOS) skip this check; the reason is logged
  and recorded (:mod:`scripts.orchestration.pool_headroom`).
* **Kernel memory PSI gate (#2960).** Every local :func:`evaluate` reads
  ``/proc/pressure/memory`` once at decision time and fails closed when
  ``memory.some`` exceeds ``memory_psi_max_avg10`` / ``memory_psi_max_avg60``
  (``memory_pressure_high``) or when the reading is missing, malformed,
  non-finite, or older than ``memory_psi_max_age_s`` (``memory_pressure_unknown``);
  ``--force-admission`` cannot override it.
* **Host test-slot queue (#10662).** Worker pytest runs and the pre-push gate
  wait in one FIFO queue for host test slots (:mod:`scripts.common.test_slots`).
  More waiting runs than ``DISPATCH_MAX_TEST_SLOT_QUEUE`` means the host's CPUs
  are already spoken for, so no new worker starts. A disabled or unreadable
  pool skips this check; the reason is shown.
* **Disk (#10776).** The filesystem holding the primary checkout's
  ``.worktrees/`` directory, in percent used as ``df`` reports it (used over
  used plus available). Admission only measures, refuses and alerts; it
  never removes anything (each task's worktree is removed by the dispatcher
  at settlement). At or above ``DISPATCH_DISK_REFUSE_USED_PERCENT`` (default
  90) a new write dispatch is refused. A disk refusal is a hard stop:
  ``--force-admission`` overrides the other checks, never this one. A
  dispatch that reuses an existing worktree skips the disk check. Paths in
  probe and alert details are redacted. At or above
  ``DISPATCH_DISK_ALERT_USED_PERCENT`` (default 75) one alert is posted to
  the epics Fleet Comms channel per :data:`DISK_ALERT_INTERVAL_S`; the state
  file lives beside the admission lock. ``DISPATCH_DISK_REAP_USED_PERCENT``
  (default 85) is the watermark at which the scheduled worktree cleanup
  alerts the cto channel (:mod:`scripts.orchestration.disk_watermark_alert`);
  it must be strictly below the refuse watermark, otherwise reading the
  thresholds raises :class:`DiskWatermarkConfigError` (#10871). A disk probe
  that fails, or an alert that fails, never refuses on its own: the reason
  is logged and shown.
* **Product policy (#12680).** The curriculum's seat and receipt decisions
  (which agent types are content seats, which families may work on and
  review Ukrainian content, which changed paths are learner payloads, and
  whose review receipts a Ukrainian head needs) are product data in
  ``scripts/curriculum/admission_policy.v1.json`` (schema v1) or
  ``scripts/curriculum/admission_policy.v2.json`` (schema v2, adding the
  operator-ordered native ``claude-opus-5-6`` Sources-required Ukrainian
  review seat), read only through
  :mod:`lu_machinery.orchestration.product_policy`. Every :func:`evaluate`, of any
  mode, loads it first, and a write-mode :func:`precheck` loads it before it
  admits (a host refusal comes first and needs no policy); a missing,
  ambiguous, renamed, truncated or incompatible policy raises
  :class:`~lu_machinery.orchestration.product_policy.ProductPolicyError`, a
  ``ValueError``, so callers refuse exactly as they do for an invalid
  threshold and ``--force-admission`` cannot override it. The policy is read
  from the checkout this module runs from, so a dispatch that runs the
  primary checkout's code reads the primary checkout's policy. A registered
  non-curriculum repository whose ``fleet_repos.yaml`` row declares no
  ``admission_policy`` gets the machinery default policy (no Ukrainian seats,
  no learner payloads) instead; any checkout the catalog cannot identify
  still needs the file.
* **Raw slice use is reported, not enforced.** When ``lu-dispatch.slice`` is
  active, the admission line adds its current memory, file cache included,
  against ``MemoryMax``. An inactive or missing slice omits that clause. The
  check above enforces the slice's non-cache use against its ``memory.high``.

Without ``/proc`` (macOS) memory and CPU are ``unknown``. Write admission skips
unknown host readings. Local read-only work defers until load can be measured.
Both use ``max_load_per_cpu`` from admission_limits.json, overridable with
:data:`ENV_MAX_LOAD_PER_CPU`.

The check alone is a snapshot, so dispatch runs it again under
:func:`admission_lock` and publishes an admission hold before releasing the
lock: two concurrent dispatches cannot both take the last slot. The hold is
published before the worktree is created, so a refusal leaves no worktree and
no task record (#8717); the dispatch's later records replace it in place and
keep the slot until the worker's pid is written.

Before its costly preflights, a dispatch that would spawn on this host calls
:func:`precheck`: memory and load only, and able only to refuse,
so an overloaded host turns a dispatch away cheaply (#10799). It steps aside
for a full disk, whose hard stop stays with :func:`evaluate`.
Both paths append bounded PSI shadow observations (#10802); candidate CPU PSI
decisions never change any enforcement check (kernel memory PSI is enforced
independently as a fail-closed gate above). See ``admission_shadow``.

Stdlib-only apart from sibling helpers, so capacity_pick and delegate can
import it cheaply.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

if __package__ in (None, ""):  # run as a file: put the repository root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lu_machinery import config, config_layer
from lu_machinery.common import admission_memory, json_depth, test_slots, user_config
from lu_machinery.orchestration import (
    admission_shadow,
    pool_headroom,
    product_policy,
    server_full,
    task_record_store,
    worktree_prep,
)
from lu_machinery.orchestration.dispatch_isolation import SLICE_UNIT, slice_usage_clause

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"

_logger = logging.getLogger(__name__)

WRITE_CAPABLE_MODES = frozenset({"workspace-write", "danger"})
ACTIVE_STATUSES = frozenset({"running", "spawning"})
# An orchestrator turn's task record names its stream here, as {"stream": "epic:<N>"} (DRIVERS-1122).
ORCHESTRATOR_KEY = "orchestrator"


def orchestrator_stream(record: Mapping[str, Any]) -> str | None:
    """The stream an orchestrator turn's record reserves, or None for any other task.

    A record that carries the key with any other shape, or names anything but a canonical
    ``epic:<N>`` stream (the only spelling dispatch admits), raises ``ValueError``: it is an
    orchestrator turn whose stream is unknown, never an ordinary task.
    """
    from lu_machinery.session_streams.model import STREAM_ID_RE

    if ORCHESTRATOR_KEY not in record:
        return None
    value = record[ORCHESTRATOR_KEY]
    stream = value.get("stream") if isinstance(value, dict) else None
    if not isinstance(stream, str) or not STREAM_ID_RE.fullmatch(stream) or not stream.startswith("epic:"):
        raise ValueError("orchestrator record names no canonical stream")
    return stream


def _holds_write_slot(state: Mapping[str, Any], write_capable: bool) -> bool:
    """A write-capable record takes a write slot unless it is a well-formed orchestrator turn.

    An orchestrator turn writes no product tree, so it holds neither the host nor the meter slot;
    a malformed orchestrator record still counts.
    """
    if not write_capable:
        return False
    try:
        return orchestrator_stream(state) is None
    except ValueError:
        return True
PIDLESS_SPAWNING_GRACE_S = 120.0
PIDLESS_CLOCK_SKEW_S = 30.0
LOCK_FILE_NAME = "dispatch-admission.lock"
DEFAULT_LOCK_TIMEOUT_S = 60.0
PROC_ROOT = Path("/proc")

ENV_MAX_LIVE_WRITE_WORKERS = "DISPATCH_MAX_LIVE_WRITE_WORKERS"
ENV_WRITE_SCALER_FLOOR = "DISPATCH_WRITE_SCALER_FLOOR"
ENV_WRITE_SCALER_CEILING = "DISPATCH_WRITE_SCALER_CEILING"
ENV_WRITE_SCALER_CADENCE_S = "DISPATCH_WRITE_SCALER_CADENCE_S"
WRITE_SCALER_STATE_NAME = "dispatch-admission-write-scaler.state"
ENV_MAX_LIVE_ORCHESTRATORS = "DISPATCH_MAX_LIVE_ORCHESTRATORS"
ENV_MAX_CHILDREN_PER_TURN = "DISPATCH_MAX_CHILDREN_PER_TURN"
ENV_MAX_REVIEW_CHILDREN_PER_TURN = "DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN"
MAX_REVIEW_CHILDREN_PER_TURN_MIN = 1
MAX_REVIEW_CHILDREN_PER_TURN_MAX = 6
TURN_CHILD_SLOT_KEY = "turn_child_slot"
TURN_CHILD_SLOT_REVIEW = "review"
ENV_MAX_LIVE_WRITE_WORKERS_PER_METER = "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER"
ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN = "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN"
ENV_MIN_METER_LAUNCH_INTERVAL_S = "DISPATCH_MIN_METER_LAUNCH_INTERVAL_S"
ENV_MIN_MEM_AVAILABLE_GIB = "DISPATCH_MIN_MEM_AVAILABLE_GIB"
ENV_MAX_LOAD_PER_CPU = "DISPATCH_MAX_LOAD_PER_CPU"
ENV_WORKER_MEM_RESERVE_GIB = "DISPATCH_WORKER_MEM_RESERVE_GIB"
ENV_WORKER_MEM_RESERVE_MATRIX_GIB = "DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB"
ENV_WORKER_MEM_WARMUP_S = "DISPATCH_WORKER_MEM_WARMUP_S"
ENV_WORKER_MEM_DECAY_MARGIN = "DISPATCH_WORKER_MEM_DECAY_MARGIN"
ENV_WORKER_MEM_DECAY_FLOOR_GIB = "DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB"
ENV_TEST_SLOT_MEM_GIB = "DISPATCH_TEST_SLOT_MEM_GIB"
ENV_POOL_BURST_MARGIN_GIB = "DISPATCH_POOL_BURST_MARGIN_GIB"
ENV_WRITE_ADMISSION_HEADROOM_GIB = "DISPATCH_WRITE_ADMISSION_HEADROOM_GIB"
ENV_MAX_TEST_SLOT_QUEUE = "DISPATCH_MAX_TEST_SLOT_QUEUE"
ENV_DISK_REAP_USED_PERCENT = "DISPATCH_DISK_REAP_USED_PERCENT"
ENV_DISK_REFUSE_USED_PERCENT = "DISPATCH_DISK_REFUSE_USED_PERCENT"
ENV_DISK_ALERT_USED_PERCENT = "DISPATCH_DISK_ALERT_USED_PERCENT"
ENV_MEMORY_PSI_MAX_AVG10 = "DISPATCH_MEMORY_PSI_MAX_AVG10"
ENV_MEMORY_PSI_MAX_AVG60 = "DISPATCH_MEMORY_PSI_MAX_AVG60"
ENV_MEMORY_PSI_MAX_AGE_S = "DISPATCH_MEMORY_PSI_MAX_AGE_S"
ENV_WORKER_MEM_CAP_GIB = "DISPATCH_WORKER_MEM_CAP_GIB"
ENV_WORKER_MEM_CAP_BY_MODE: dict[str, str] = {
    "read-only": "DISPATCH_WORKER_MEM_CAP_READ_ONLY_GIB",
    "workspace-write": "DISPATCH_WORKER_MEM_CAP_WORKSPACE_WRITE_GIB",
    "danger": "DISPATCH_WORKER_MEM_CAP_DANGER_GIB",
    "orchestrator": "DISPATCH_WORKER_MEM_CAP_ORCHESTRATOR_GIB",
}
_WORKER_MEM_CAP_MAX_GIB = 1024.0
MEMORY_PRESSURE_HIGH = "memory_pressure_high"
MEMORY_PRESSURE_UNKNOWN = "memory_pressure_unknown"
_ORIG_SHADOW_READ_PRESSURE = admission_shadow.read_pressure
# How long a release contract canary may hold new non-release launches (#2132).
ENV_RELEASE_HOLD_S = "DISPATCH_RELEASE_HOLD_S"
# The hold's own launches name its nonce here; every other launch is held while the hold is active.
ENV_RELEASE_HOLD_NONCE = "LU_RELEASE_HOLD_NONCE"
_DEFAULT_WORKER_MEM_RESERVE_GIB = config.DISPATCH_WORKER_MEM_RESERVE_GIB
_RESERVE_MODES = frozenset({"read-only", "orchestrator", "workspace-write", "danger"})
_DECAYABLE_RESERVE_MODES = frozenset({"read-only", "orchestrator"})
# Write-capable classes decay only while the test-slot pool attributes their test bursts (admission-reserve-fix).
_BURST_DECAYABLE_RESERVE_MODES = frozenset({"workspace-write", "danger"})
_RESERVE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}:(?:read-only|orchestrator|workspace-write|danger)$")
_DEFAULT_WORKER_MEM_RESERVE_MATRIX_GIB: tuple[tuple[str, float], ...] = tuple(
    sorted((key, float(value)) for key, value in config.DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB.items())
)
_DEFAULT_WORKER_MEM_CAP_GIB: tuple[tuple[str, float], ...] = tuple(
    sorted((key, float(value)) for key, value in config.DISPATCH_WORKER_MEM_CAP_GIB.items())
)
_DEFAULT_MAX_TEST_SLOT_QUEUE = config.DISPATCH_MAX_TEST_SLOT_QUEUE
_DEFAULT_DISK_REAP_USED_PERCENT = config.DISPATCH_DISK_REAP_USED_PERCENT
_DEFAULT_DISK_REFUSE_USED_PERCENT = config.DISPATCH_DISK_REFUSE_USED_PERCENT
_DEFAULT_DISK_ALERT_USED_PERCENT = config.DISPATCH_DISK_ALERT_USED_PERCENT
_DEFAULT_RELEASE_HOLD_S = config.DISPATCH_RELEASE_HOLD_S
# The setting's ceiling: no value, typo included, holds the fleet for longer than an hour.
_MAX_RELEASE_HOLD_S = 3600.0

# Disk alert (#10776): one post per interval; a failed post is retried after
# the shorter backoff. The state file sits beside the admission lock and has
# no ``.json`` suffix, so task-record scans never read it.
DISK_ALERT_STATE_NAME = "dispatch-admission-disk-alert.state"
# Recent non-cache peaks per live worker (#2219). Keep a separate state file
# so in-flight older runtimes can continue using their lifetime high-water marks.
# Neither file has a .json suffix. Both writers take the same lock.
_LEGACY_POOL_HWM_STATE_NAME = "dispatch-admission-hwm.state"
POOL_HWM_STATE_NAME = "dispatch-admission-recent-peaks.state"
POOL_HWM_LOCK_NAME = "dispatch-admission-hwm.lock"
# Measured class reserves (#2311): each worker run's highest sampled non-cache memory, per reserve class and day,
# written by the same sampler under the same lock. No .json suffix.
CLASS_PEAKS_STATE_NAME = "dispatch-admission-class-peaks.state"
# Older readers reject the entire class history on a zero test-slot peak.
_SLOT_ZEROS = "dispatch-admission-slot-zeros.state"
_TEST_SLOT_PEAK = "test-slot"  # Disjoint from every provider:mode matrix key.
_CLASS_PEAKS_DAY_S = 86400
_CLASS_PEAKS_DIGEST_RE = re.compile(r"[0-9a-f]{16}")
_POOL_HWM_BUCKET = "latest_bucket"
_POOL_HWM_WINDOW_S = "window_s"
_POOL_HWM_MAX_BYTES = 1024 * 1024
_POOL_HWM_LOCK_TIMEOUT_S = 2.0
_POOL_HWM_LOCK_POLL_S = 0.01
DISK_ALERT_INTERVAL_S = config.DISPATCH_DISK_ALERT_INTERVAL_S
DISK_ALERT_RETRY_S = config.DISPATCH_DISK_ALERT_RETRY_S
DISK_ALERT_CHANNEL = "epics"
DISK_ALERT_SENDER = "dispatch-admission"
DISK_ALERT_PUBLISH_TIMEOUT_S = 30.0

# The disk guard protects worktree creation; a dispatch that reuses an
# existing worktree adds no checkout and skips it.
DISK_GUARD_REUSE_SKIP = "dispatch reuses an existing worktree"

# Deployment env file with the same variables (``NAME=value`` or
# ``export NAME=value`` lines). Read only for the live environment, after the
# process environment, so a long-running session started before the host set
# its overrides still sees them. ``DISPATCH_ADMISSION_ENV_FILE`` names another
# file; set it to an empty value to read none.
ENV_ADMISSION_FILE = "DISPATCH_ADMISSION_ENV_FILE"
ADMISSION_ENV_FILE_NAME = "dispatch-admission.env"
_THRESHOLD_ENV_NAMES = (
    ENV_MAX_LIVE_WRITE_WORKERS,
    ENV_WRITE_SCALER_FLOOR,
    ENV_WRITE_SCALER_CEILING,
    ENV_WRITE_SCALER_CADENCE_S,
    ENV_MAX_LIVE_ORCHESTRATORS,
    ENV_MAX_CHILDREN_PER_TURN,
    ENV_MAX_REVIEW_CHILDREN_PER_TURN,
    ENV_MAX_LIVE_WRITE_WORKERS_PER_METER,
    ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN,
    ENV_MIN_METER_LAUNCH_INTERVAL_S,
    ENV_MIN_MEM_AVAILABLE_GIB,
    ENV_MAX_LOAD_PER_CPU,
    ENV_WORKER_MEM_RESERVE_GIB,
    ENV_WORKER_MEM_RESERVE_MATRIX_GIB,
    ENV_WORKER_MEM_WARMUP_S,
    ENV_WORKER_MEM_DECAY_MARGIN,
    ENV_WORKER_MEM_DECAY_FLOOR_GIB,
    ENV_TEST_SLOT_MEM_GIB,
    ENV_POOL_BURST_MARGIN_GIB,
    ENV_WRITE_ADMISSION_HEADROOM_GIB,
    ENV_MAX_TEST_SLOT_QUEUE,
    ENV_DISK_REAP_USED_PERCENT,
    ENV_DISK_REFUSE_USED_PERCENT,
    ENV_DISK_ALERT_USED_PERCENT,
    ENV_MEMORY_PSI_MAX_AVG10,
    ENV_MEMORY_PSI_MAX_AVG60,
    ENV_MEMORY_PSI_MAX_AGE_S,
    ENV_WORKER_MEM_CAP_GIB,
    *ENV_WORKER_MEM_CAP_BY_MODE.values(),
    ENV_RELEASE_HOLD_S,
)

METER_TELEMETRY_NOT_CHECKED = "not checked"
_SAFE_REASON_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# Pid-less ``spawning`` record naming the dispatcher that holds an admitted
# slot until the worker exists (#8717).
ADMISSION_HOLD_KEY = "admission_hold"
ORPHANED_HOLD_REASON = "dispatch_died_after_admission"

_GIB = 1024**3
_ACTIVE_STATUS_MARKERS = tuple(f'"{status}"'.encode() for status in sorted(ACTIVE_STATUSES))
_FAILURE_STATUS_MARKERS = (b'"failed"', b'"rate_limited"')
_TERMINAL_CACHE_HEADER = "# task-scan-v1"
_TERMINAL_CACHE_DIR_NAME = "dispatcher-cache"
_TERMINAL_CACHE_SETTLE_S = 2.0
_TERMINAL_CACHE_MIN_FILES = 64
_TERMINAL_CACHE_BAD_CHARS = ("\t", "\n", "\r", "|")
_TerminalCacheEntry = tuple[int, int, int, int, int, str]
# Process-local memo keyed by cache file path -> (cache_file_stat_key, entries).
_TERMINAL_CACHE_MEMO: dict[Path, tuple[tuple[int, int, int, int], dict[str, _TerminalCacheEntry]]] = {}


class AdmissionLockTimeout(RuntimeError):
    """Another dispatch held the host admission lock for too long."""


class DiskWatermarkConfigError(ValueError):
    """The cto alert watermark is not strictly below the refuse watermark (#10871)."""


def _validate_reserve_matrix(matrix: Iterable[tuple[str, float]]) -> None:
    seen: set[str] = set()
    for entry in matrix:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise ValueError(f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB} entries must be (key, gib) pairs")
        key, value = entry
        if not isinstance(key, str) or not _RESERVE_KEY_RE.fullmatch(key):
            raise ValueError(
                f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB} key {key!r} must match '<provider>:<mode>'"
            )
        if key in seen:
            raise ValueError(f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB} has duplicate key {key!r}")
        seen.add(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB}[{key!r}]={value!r} must be a finite number >= 0")


def _validate_worker_mem_caps(caps: Iterable[tuple[str, float]]) -> None:
    seen: set[str] = set()
    for entry in caps:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} entries must be (mode, gib) pairs")
        mode, value = entry
        if not isinstance(mode, str) or mode not in _RESERVE_MODES:
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} key {mode!r} is not a valid dispatch mode")
        if mode in seen:
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} has duplicate mode {mode!r}")
        seen.add(mode)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0.0
            or value > _WORKER_MEM_CAP_MAX_GIB
        ):
            raise ValueError(
                f"{ENV_WORKER_MEM_CAP_GIB}[{mode!r}]={value!r} must be a finite number > 0 and <= {_WORKER_MEM_CAP_MAX_GIB:g}"
            )
    missing = sorted(_RESERVE_MODES - seen)
    if missing:
        raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} missing required modes: {missing}")


@dataclass(frozen=True)
class WriteScalerConfig:
    floor: int
    ceiling: int
    cadence_s: int


_PACKAGED = config._load_packaged_admission_defaults()


def _full_limits(section: Mapping[str, Any]) -> server_full.Limits:
    memory = section["memory_psi"]
    return server_full.Limits(**section.get("server_full", _PACKAGED["server_full"]), memory_avg10=memory["max_avg10"],
                              memory_avg60=memory["max_avg60"], age_s=memory["max_sample_age_s"])


_DEFAULT_SERVER_FULL = _full_limits(_PACKAGED)


@dataclass(frozen=True)
class Thresholds:
    max_live_write_workers: int
    min_mem_available_gib: float
    max_load_per_cpu: float
    worker_mem_reserve_gib: float = _DEFAULT_WORKER_MEM_RESERVE_GIB
    max_test_slot_queue: int = _DEFAULT_MAX_TEST_SLOT_QUEUE
    disk_reap_used_percent: float = _DEFAULT_DISK_REAP_USED_PERCENT
    disk_refuse_used_percent: float = _DEFAULT_DISK_REFUSE_USED_PERCENT
    disk_alert_used_percent: float = _DEFAULT_DISK_ALERT_USED_PERCENT
    max_live_write_workers_per_meter: int = config.DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER
    max_live_write_workers_per_meter_unknown: int = config.DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN
    min_meter_launch_interval_s: float = config.DISPATCH_MIN_METER_LAUNCH_INTERVAL_S
    max_live_orchestrators: int = config.DISPATCH_MAX_LIVE_ORCHESTRATORS
    max_children_per_turn: int = config.DISPATCH_MAX_CHILDREN_PER_TURN
    max_review_children_per_turn: int = config.DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN
    worker_mem_reserve_matrix_gib: tuple[tuple[str, float], ...] = _DEFAULT_WORKER_MEM_RESERVE_MATRIX_GIB
    worker_mem_cap_gib: tuple[tuple[str, float], ...] = _DEFAULT_WORKER_MEM_CAP_GIB
    worker_mem_warmup_s: float = config.DISPATCH_WORKER_MEM_WARMUP_S
    worker_mem_decay_margin: float = config.DISPATCH_WORKER_MEM_DECAY_MARGIN
    worker_mem_decay_floor_gib: float = config.DISPATCH_WORKER_MEM_DECAY_FLOOR_GIB
    release_hold_s: float = _DEFAULT_RELEASE_HOLD_S
    test_slot_mem_gib: float = config.DISPATCH_TEST_SLOT_MEM_GIB
    pool_burst_margin_gib: float = config.DISPATCH_POOL_BURST_MARGIN_GIB
    write_admission_headroom_gib: float = config.DISPATCH_WRITE_ADMISSION_HEADROOM_GIB
    write_scaler: WriteScalerConfig | None = None
    # Measured class reserves (#2311, #2960), warm-worker peak buckets, memory PSI gate, and disk-alert cadence:
    # read once per decision alongside the limits above.
    worker_mem_peak_window_s: int = config.DISPATCH_WORKER_MEM_PEAK_WINDOW_S
    worker_class_peak_percentile: float = config.DISPATCH_WORKER_CLASS_PEAK_PERCENTILE
    test_slot_peak_percentile: float = config.DISPATCH_TEST_SLOT_PEAK_PERCENTILE
    class_peak_window_days: int = config.DISPATCH_WORKER_MEM_RESERVE_WINDOW_DAYS
    class_peak_min_samples: int = config.DISPATCH_WORKER_MEM_RESERVE_MIN_SAMPLES
    memory_psi_max_avg10: float = config.DISPATCH_MEMORY_PSI_MAX_AVG10
    memory_psi_max_avg60: float = config.DISPATCH_MEMORY_PSI_MAX_AVG60
    memory_psi_max_age_s: float = config.DISPATCH_MEMORY_PSI_MAX_AGE_S
    disk_alert_interval_s: float = DISK_ALERT_INTERVAL_S
    disk_alert_retry_s: float = DISK_ALERT_RETRY_S
    # A measured raise must not make a previously non-decaying writer subtract from the burst pool, and
    # lowering worker cold booking to p50 must keep write burst accounting anchored to the p95 baseline (#2960).
    burst_credit_ceilings: tuple[tuple[str, int], ...] = ()
    worker_burst_baselines: tuple[tuple[str, int], ...] = ()
    server_full: server_full.Limits = _DEFAULT_SERVER_FULL
    _max_live_orchestrators_ceiling: int = field(
        default=config.DISPATCH_MAX_LIVE_ORCHESTRATORS, repr=False, compare=False
    )
    _max_children_per_turn_ceiling: int = field(
        default=config.DISPATCH_MAX_CHILDREN_PER_TURN, repr=False, compare=False
    )
    _max_review_children_per_turn_ceiling: int = field(
        default=config.DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        unknown_cap = self.max_live_write_workers_per_meter_unknown
        if isinstance(unknown_cap, bool) or not isinstance(unknown_cap, int) or unknown_cap <= 0:
            raise ValueError(
                f"{ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN}={unknown_cap!r} must be a positive whole number"
            )
        for env_name, cap, ceiling in (
            (ENV_MAX_LIVE_ORCHESTRATORS, self.max_live_orchestrators, self._max_live_orchestrators_ceiling),
            (ENV_MAX_CHILDREN_PER_TURN, self.max_children_per_turn, self._max_children_per_turn_ceiling),
        ):
            if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0 or cap > ceiling:
                raise ValueError(f"{env_name}={cap!r} must be a whole number between 0 and {ceiling}")
        review_ceiling = self._max_review_children_per_turn_ceiling
        if (
            isinstance(review_ceiling, bool)
            or not isinstance(review_ceiling, int)
            or review_ceiling < MAX_REVIEW_CHILDREN_PER_TURN_MIN
            or review_ceiling > MAX_REVIEW_CHILDREN_PER_TURN_MAX
        ):
            raise ValueError(
                f"{ENV_MAX_REVIEW_CHILDREN_PER_TURN} ceiling={review_ceiling!r} must be a whole number between "
                f"{MAX_REVIEW_CHILDREN_PER_TURN_MIN} and {MAX_REVIEW_CHILDREN_PER_TURN_MAX}"
            )
        review_cap = self.max_review_children_per_turn
        if (
            isinstance(review_cap, bool)
            or not isinstance(review_cap, int)
            or review_cap < MAX_REVIEW_CHILDREN_PER_TURN_MIN
            or review_cap > review_ceiling
        ):
            raise ValueError(
                f"{ENV_MAX_REVIEW_CHILDREN_PER_TURN}={review_cap!r} must be a whole number between "
                f"{MAX_REVIEW_CHILDREN_PER_TURN_MIN} and {review_ceiling}"
            )
        for env_name, val, minimum in (
            (ENV_WORKER_MEM_RESERVE_GIB, self.worker_mem_reserve_gib, 0.0),
            (ENV_WORKER_MEM_WARMUP_S, self.worker_mem_warmup_s, 0.0),
            (ENV_WORKER_MEM_DECAY_MARGIN, self.worker_mem_decay_margin, 1.0),
            (ENV_WORKER_MEM_DECAY_FLOOR_GIB, self.worker_mem_decay_floor_gib, 0.0),
            (ENV_TEST_SLOT_MEM_GIB, self.test_slot_mem_gib, 0.0),
            (ENV_POOL_BURST_MARGIN_GIB, self.pool_burst_margin_gib, 0.0),
            (ENV_WRITE_ADMISSION_HEADROOM_GIB, self.write_admission_headroom_gib, 0.0),
        ):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < minimum:
                raise ValueError(f"{env_name}={val!r} must be a finite number >= {minimum:g}")
        for pct_name, pct_val in (
            ("worker_class_peak_percentile", self.worker_class_peak_percentile),
            ("test_slot_peak_percentile", self.test_slot_peak_percentile),
        ):
            if (
                isinstance(pct_val, bool)
                or not isinstance(pct_val, (int, float))
                or not math.isfinite(pct_val)
                or not 0.0 < pct_val <= 100.0
            ):
                raise ValueError(f"{pct_name}={pct_val!r} must be a finite number in (0, 100]")
        for env_name, psi_val in (
            (ENV_MEMORY_PSI_MAX_AVG10, self.memory_psi_max_avg10),
            (ENV_MEMORY_PSI_MAX_AVG60, self.memory_psi_max_avg60),
        ):
            if (
                isinstance(psi_val, bool)
                or not isinstance(psi_val, (int, float))
                or not math.isfinite(psi_val)
                or not 0.0 <= psi_val <= 100.0
            ):
                raise ValueError(f"{env_name}={psi_val!r} must be a finite percentage in [0, 100]")
        age = self.memory_psi_max_age_s
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age) or not 0.0 < age <= 60.0:
            raise ValueError(f"{ENV_MEMORY_PSI_MAX_AGE_S}={age!r} must be above 0 and at most 60 seconds")
        _validate_reserve_matrix(self.worker_mem_reserve_matrix_gib)
        _validate_worker_mem_caps(self.worker_mem_cap_gib)
        hold = self.release_hold_s
        if (isinstance(hold, bool) or not isinstance(hold, (int, float)) or not math.isfinite(hold)
                or not 0 < hold <= _MAX_RELEASE_HOLD_S):
            raise ValueError(f"{ENV_RELEASE_HOLD_S}={hold!r} must be above 0 and at most {_MAX_RELEASE_HOLD_S:g} seconds")

    def reserve_matrix_map(self) -> dict[str, float]:
        return {key: float(value) for key, value in self.worker_mem_reserve_matrix_gib}

    def worker_mem_cap_map(self) -> dict[str, float]:
        return {key: float(value) for key, value in self.worker_mem_cap_gib}


class LimitFailure(str):
    """A failed check's text that also names the limit it hit (#2996).

    ``host_reading`` stands for every host state that could not be read: that is not a full host, and no other job's
    end repairs it.
    """

    limit: str

    def __new__(cls, limit: str, text: str) -> LimitFailure:
        failure = super().__new__(cls, text)
        failure.limit = limit
        return failure


_NO_MEMORY_AUTHORITY = LimitFailure("host_reading", "test memory authority unavailable")


class LoadDefer(StrEnum):
    ABOVE_LIMIT = "above_limit"
    UNAVAILABLE = "unavailable"


class MeterDefer(StrEnum):
    CAP = "cap"
    CADENCE = "cadence"
    RATE_LIMITED = "rate_limited"
    NEAR_CAP = "near_cap"
    EXHAUSTED = "exhausted"
    CREDITS_UNREADABLE = "credits_unreadable"
    CTO_RESERVE = "cto_reserve"
    CONSERVE = "conserve"
    OWNER_RESERVE = "owner_reserve"
    AHEAD_OF_LINE = "ahead_of_line"


@dataclass(frozen=True)
class MeterCheck:
    meter: str
    live: int
    cap: int
    interval_s: float
    defer: MeterDefer | None
    retry_in_s: float = 0.0
    telemetry: str = "unavailable:no_budget"
    line: Mapping[str, Any] | None = None  # the account beside its even line; None for a start the line does not hold

    def clause(self) -> str:
        clause = (
            f"meter {self.meter}: live write workers {self.live}/{self.cap} "
            f"(effective cap {self.cap}, telemetry={self.telemetry}), launch interval {self.interval_s:g}s"
        )
        if self.defer is not None:
            clause += f", subscription_meter_defer={self.defer}"
        if self.defer == MeterDefer.CADENCE:
            clause += f" (retry in {self.retry_in_s:.2f}s)"
        if self.defer == MeterDefer.CONSERVE:
            clause += (
                f" (pool {meter_pool(self.meter)} is closed by its bound drain plan until its window resets; to reopen it,"
                " remove conserve from its entry in the drain plan file)"
            )
        if self.defer == MeterDefer.OWNER_RESERVE:
            clause += (
                f" (what is left of pool {meter_pool(self.meter)} is kept for the bot until the weekly reset:"
                " owner_reserve_pct in config/pool_pace.yaml)"
            )
        if self.defer == MeterDefer.AHEAD_OF_LINE and self.line is not None:
            clause += (
                f" ({self.line['used_pct']:g}% used, even line at {self.line['line_pct']:g}%; ordinary work starts again"
                f" at {self.line['starts_at']} if nothing more is spent; --pace-override REASON starts now)"
            )
        return clause


@dataclass(frozen=True)
class DiskProbe:
    """Usage of the filesystem holding ``.worktrees/``, or why it is unknown (``skipped``)."""

    used_bytes: int | None = None
    free_bytes: int | None = None
    skipped: str | None = None

    @property
    def used_percent(self) -> float | None:
        """Percent used as ``df`` reports it: used over used plus available."""
        if self.used_bytes is None or self.free_bytes is None:
            return None
        usable = self.used_bytes + self.free_bytes
        return 100.0 * self.used_bytes / usable if usable > 0 else None

    @property
    def free_gib(self) -> float | None:
        return None if self.free_bytes is None else self.free_bytes / _GIB

    def text(self) -> str:
        used = self.used_percent
        free = self.free_gib
        if used is None or free is None:
            return f"disk check skipped ({self.skipped or 'no usage reported'})"
        return f"disk {used:.1f}% used, {free:.1f} GiB free"


@dataclass(frozen=True)
class DiskCheck:
    """The disk measurement admission decided on, and what it did about it."""

    probe: DiskProbe
    alert: str | None = None
    # A full-disk refusal is a hard stop: --force-admission never overrides it.
    refused: bool = False

    def clause(self, limits: Thresholds) -> str:
        if self.probe.used_percent is None:
            text = self.probe.text()
        else:
            text = (
                f"{self.probe.text()} (refuse at {limits.disk_refuse_used_percent:g}%, "
                f"alert at {limits.disk_alert_used_percent:g}%)"
            )
        if self.alert is not None:
            text += f" [{self.alert}]"
        return text


@dataclass(frozen=True)
class SlotQueueProbe:
    """Runs waiting for host test slots, or why the count is unknown (``skipped``)."""

    depth: int | None = None
    pool_size: int | None = None
    skipped: str | None = None
    holders: tuple[dict[str, Any], ...] = ()
    queued: tuple[dict[str, Any], ...] = ()
    # Pool accounting (admission-reserve-fix): every holder's task id, or None when unknown.
    holder_task_ids: frozenset[str] | None = None
    # None denotes an older or standalone pool without serialized memory claims.
    locked: int | None = None
    held_charge: int = 0
    claims: dict[str, tuple[int, int]] = field(default_factory=dict)
    memory_error: bool = False

    @property
    def burst_accounting(self) -> bool:
        """The pool's size and holders are known: write workers may decay and share one burst pool."""
        return (
            self.skipped is None
            and isinstance(self.pool_size, int) and not isinstance(self.pool_size, bool) and self.pool_size >= 0
            and self.holder_task_ids is not None
        )


@dataclass(frozen=True)
class HostProbe:
    mem_available_bytes: int | None
    load1: float | None
    cpu_count: int | None
    proc_available: bool
    cpu_steal_ticks: int | None = None
    cpu_total_ticks: int | None = None
    load5: float | None = None

    @property
    def mem_available_gib(self) -> float | None:
        return None if self.mem_available_bytes is None else self.mem_available_bytes / _GIB

    @property
    def load_per_cpu(self) -> float | None:
        if self.load1 is None or not self.cpu_count:
            return None
        return self.load1 / self.cpu_count

    @property
    def load5_per_cpu(self) -> float | None:
        if self.load5 is None or not self.cpu_count:
            return None
        return self.load5 / self.cpu_count


@dataclass(frozen=True)
class MemoryPressureSample:
    """One reading of ``/proc/pressure/memory`` taken at decision time (#2960)."""

    avg10: float | None = None
    avg60: float | None = None
    avg300: float | None = None
    total: int | None = None
    sampled_at: float | None = field(default=None, compare=False)
    error: str | None = None
    full_avg10: float | None = None
    full_avg60: float | None = None
    full_avg300: float | None = None
    full_total: int | None = None


@dataclass(frozen=True)
class AdmissionDecision:
    mode: str
    admitted: bool
    thresholds: Thresholds | None = None
    probe: HostProbe | None = None
    live_task_ids: tuple[str, ...] = ()
    dead_task_ids: tuple[str, ...] = ()
    # The dead records ``on_dead`` confirmed it wrote ``crashed``; a declined or refused heal is not here.
    swept_task_ids: tuple[str, ...] = ()
    failures: tuple[str, ...] = field(default_factory=tuple)
    pool: pool_headroom.PoolCheck | None = None
    slots: SlotQueueProbe | None = None
    disk: DiskCheck | None = None
    psi_shadow: dict[str, Any] | None = None
    memory_psi: MemoryPressureSample | None = None
    memory_pressure_refused: bool = False
    memory_pressure_reason: str | None = None
    meter: MeterCheck | None = None
    live_orchestrator_ids: tuple[str, ...] = ()
    orchestrator_cap_refused: bool = False
    release_pause_refused: bool = False
    # Every local live worker of any mode (#2107), and the part of their reserves they do not use yet (#2121).
    live_worker_ids: tuple[str, ...] = ()
    pool_pending_bytes: int | None = None
    pool_reserve_class: str | None = None
    pool_incoming_reserve_gib: float | None = None
    pool_measured_worker_bytes: int | None = None
    pool_unmeasured_workers: int | None = None
    pool_decayed_workers: int | None = None
    # The shared test-burst pool, warm write workers, the limit checked and a config warning (admission-reserve-fix).
    pool_burst_bytes: int | None = None
    slot_charge: int = 0
    worker_budget: int = 0
    pool_decayed_write_workers: int | None = None
    pool_admission_limit_bytes: int | None = None
    pool_feasibility_warning: str | None = None
    # The incoming worker's reserve basis: measured class peaks (#2311); ``None`` means the configured matrix.
    pool_reserve_basis: str | None = None
    write_scaler: dict[str, Any] | None = None
    load_defer: LoadDefer | None = None
    placed_write_workers: int | None = None  # Prechecks do not scan task records.
    # Resolved per-slot reserve before any higher charge retained by existing locks.
    test_slot_mem_gib: float | None = None
    test_slot_mem_basis: str | None = None

    @property
    def live_write_workers(self) -> int:
        return len(self.live_task_ids)

    @property
    def limits_hit(self) -> tuple[str, ...]:
        """The name of every limit this decision failed, in the order it was checked."""
        return tuple(dict.fromkeys(getattr(failure, "limit", "other") for failure in self.failures))

    @property
    def pool_committed_bytes(self) -> int | None:
        """Non-cache use of the group with the least room plus every live worker's unused reserve; ``None`` if unmeasured."""
        binding = self.pool.binding if self.pool is not None else None
        if binding is None or self.pool_pending_bytes is None:
            return None
        return binding[1].nonreclaimable + self.pool_pending_bytes

    def pool_commitment_clause(self) -> str | None:
        committed = self.pool_committed_bytes
        binding = self.pool.binding if self.pool is not None else None
        if committed is None or self.pool_pending_bytes is None or binding is None:
            return None
        burst = (
            f", {self.pool_burst_bytes / _GIB:.1f} GiB of it a shared test-burst pool for "
            f"{self.pool_decayed_write_workers} warm write worker(s)"
            if self.pool_burst_bytes else ""
        )
        limit = (
            f", admission limit {self.pool_admission_limit_bytes / _GIB:.1f} GiB"
            if self.pool_admission_limit_bytes is not None else ""
        )
        return (
            f"{binding[0]} committed {committed / _GIB:.1f} GiB "
            f"({len(self.live_worker_ids)} live worker(s) of every mode, "
            f"{self.pool_pending_bytes / _GIB:.1f} GiB of their reserves not yet used{burst}{limit})"
        )

    def _dead_records_text(self) -> str:
        text = ""
        unswept = list(self.dead_task_ids)
        for task_id in self.swept_task_ids:
            unswept.remove(task_id)
        for ids, verb in ((self.swept_task_ids, "marked crashed"), (unswept, "dead pid, not counted")):
            if ids:
                text += f"; {len(ids)} record(s) {verb}: {', '.join(ids[:5])}" + (" …" if len(ids) > 5 else "")
        return text

    @property
    def meter_telemetry(self) -> str:
        return self.meter.telemetry if self.meter is not None else METER_TELEMETRY_NOT_CHECKED

    @property
    def meter_effective_cap(self) -> int | None:
        return self.meter.cap if self.meter is not None else None

    def meter_status_clause(self) -> str:
        if self.meter is not None:
            return self.meter.clause()
        return f"meter telemetry={METER_TELEMETRY_NOT_CHECKED}, effective cap=none"

    def summary(self) -> str:
        """Measured value against threshold for every check, in one clause list."""
        if self.release_pause_refused and (self.thresholds is None or self.probe is None):
            return "; ".join(self.failures) or "release pause active"
        if self.thresholds is None or self.probe is None or self.mode not in WRITE_CAPABLE_MODES:
            parts = [f"mode {self.mode}: live workers {len(self.live_worker_ids)} of every mode"]
            if self.probe is not None and self.thresholds is not None:
                mem = self.probe.mem_available_gib
                parts.append(
                    f"MemAvailable {mem:.1f} GiB (floor {self.thresholds.min_mem_available_gib:g} GiB)"
                    if mem is not None
                    else "MemAvailable unknown"
                )
                load = self.probe.load_per_cpu
                parts.append(
                    f"load {load:.2f} per CPU (limit {self.thresholds.max_load_per_cpu:g})"
                    if load is not None else "load per CPU unavailable"
                )
            if self.pool is not None:
                parts.append(self.pool.clause())
            if (commitment := self.pool_commitment_clause()) is not None:
                parts.append(commitment)
            return ", ".join(parts) + self._dead_records_text()
        limits = self.thresholds
        probe = self.probe
        parts = [f"live write workers {self.live_write_workers}/{limits.max_live_write_workers}"]
        if self.release_pause_refused:
            parts.append("release pause active")
        if self.meter is not None:
            parts.append(self.meter.clause())
        mem = probe.mem_available_gib
        parts.append(
            f"MemAvailable {mem:.1f} GiB (floor {limits.min_mem_available_gib:g} GiB)"
            if mem is not None
            else "MemAvailable unknown"
        )
        load = probe.load_per_cpu
        parts.append(
            f"load {load:.2f} per CPU (limit {limits.max_load_per_cpu:.2f})" if load is not None else "load unknown"
        )
        # Slice use is informational. A missing or inactive slice adds nothing,
        # and it never changes the floor or the caps above.
        slice_use = slice_usage_clause()
        if slice_use:
            parts.append(slice_use)
        # A skipped pool check is shown with its reason: dispatch.py configures
        # no logging, so this line is the operator's only visible trace (#9975).
        if self.pool is not None:
            parts.append(self.pool.clause())
        if (commitment := self.pool_commitment_clause()) is not None:
            parts.append(commitment)
        if self.pool_feasibility_warning is not None:
            parts.append(self.pool_feasibility_warning)
        if self.slots is not None:
            parts.append(
                f"test-slot queue check skipped ({self.slots.skipped})"
                if self.slots.depth is None
                else f"test-slot queue {self.slots.depth} (limit {limits.max_test_slot_queue}, "
                f"pool {self.slots.pool_size})"
            )
        if self.disk is not None:
            parts.append(self.disk.clause(limits))
        if self.psi_shadow is not None:
            shadow = self.psi_shadow
            parts.append(
                f"PSI shadow {shadow['psi']['decision']} (calibration only; "
                f"{shadow['persistence']}; CPU ownership unknown, unattributed load unknown)"
            )
        text = ", ".join(parts)
        if not probe.proc_available:
            text += (
                " — /proc is not available on this platform, so only the worker cap is enforced"
                if self.meter is None else " — /proc is not available on this platform"
            )
        return text + self._dead_records_text()

    def refusal_line(self) -> str:
        """One line: the failed checks with value and threshold, and how to override."""
        details = "; ".join(self.failures)
        if self.mode in WRITE_CAPABLE_MODES and self.placed_write_workers is not None:
            details += f"; {self.live_write_workers} writers here, {self.placed_write_workers} placed elsewhere"
        if not self.meter_refused:
            details = f"{details}; {self.meter_status_clause()}"
        if self.release_pause_refused:
            return (
                f"dispatch admission refused for a {self.mode} worker: {details}. "
                "Close the active release pause once the install finishes; "
                "--force-admission cannot override a release pause."
            )
        if self.disk_refused:
            return (
                f"dispatch admission refused for a {self.mode} worker: {details}. "
                "Free space on the .worktrees filesystem (remove settled dispatch worktrees "
                f"with `python -m {_PACKAGE}.worktree_claims remove`) and retry; --force-admission cannot override a full disk."
            )
        if self.meter_refused:
            return (
                f"dispatch admission deferred for a {self.mode} worker: {details}. "
                "Retry when the subscription meter has room. --force-admission cannot override meter limits."
            )
        if self.orchestrator_cap_refused:
            return (
                f"dispatch admission refused for a {self.mode} worker: {details}. "
                "Wait for a live orchestrator turn to finish; --force-admission cannot override the orchestrator cap."
            )
        if self.memory_pressure_refused:
            return (
                f"dispatch admission deferred for a {self.mode} worker: {details}. "
                "Retry when kernel memory pressure recovers; --force-admission cannot override the memory PSI gate."
            )
        if self.load_defer is not None:
            return f"dispatch admission deferred for a {self.mode} worker: {details}."
        return (
            f"dispatch admission refused for a {self.mode} worker: {details}. "
            "Wait for a worker to finish or for the host to recover, raise the threshold through the named "
            'environment variable, or pass --force-admission "<reason>" to override.'
        )

    @property
    def disk_refused(self) -> bool:
        """The disk check refused: a hard stop no force flag or hold condition can turn into an admit."""
        return self.disk is not None and self.disk.refused

    @property
    def meter_refused(self) -> bool:
        return self.meter is not None and self.meter.defer is not None

    def to_record(self, *, force_reason: str | None = None) -> dict[str, Any]:
        """Task-record snapshot: what admission saw, and any override."""
        limits = self.thresholds
        probe = self.probe
        mem = probe.mem_available_gib if probe else None
        load = probe.load_per_cpu if probe else None
        pool = self.pool
        pool_memory = pool.memory if pool else None
        pool_limit = pool_memory.limit if pool_memory else None
        inner = pool.dispatch if pool else None
        inner_limit = inner.limit if inner else None
        binding = pool.binding if pool else None
        disk = self.disk
        disk_used = disk.probe.used_percent if disk else None
        disk_free = disk.probe.free_gib if disk else None
        committed = self.pool_committed_bytes
        return {
            "checked_at": datetime.now(UTC).isoformat(),
            "admitted": self.admitted,
            "forced": (
                force_reason is not None
                and not self.admitted
                and not (
                    self.disk_refused
                    or self.meter_refused
                    or self.orchestrator_cap_refused
                    or self.release_pause_refused
                    or self.memory_pressure_refused
                )
            ),
            "force_reason": force_reason,
            "failures": list(self.failures),
            "limits_hit": list(self.limits_hit),
            "live_write_workers": self.live_write_workers,
            "placed_write_workers": self.placed_write_workers,
            "live_workers": len(self.live_worker_ids),
            # A non-write mode is not held to the write-worker cap (#2107).
            "max_live_write_workers": (
                limits.max_live_write_workers if limits and self.mode in WRITE_CAPABLE_MODES else None
            ),
            "live_orchestrators": len(self.live_orchestrator_ids),
            "max_live_orchestrators": limits.max_live_orchestrators if limits else None,
            "orchestrator_cap_refused": self.orchestrator_cap_refused,
            "release_pause_refused": self.release_pause_refused,
            "mem_available_gib": round(mem, 2) if mem is not None else None,
            "min_mem_available_gib": limits.min_mem_available_gib if limits and probe is not None else None,
            "load1": probe.load1 if probe else None,
            "cpu_count": probe.cpu_count if probe else None,
            "load_per_cpu": round(load, 3) if load is not None else None,
            "max_load_per_cpu": limits.max_load_per_cpu if limits else None,
            "load_defer": str(self.load_defer) if self.load_defer is not None else None,
            # /proc/stat counters are cumulative; compare two records' deltas
            # to calculate steal share over their interval.
            "cpu_steal_ticks": probe.cpu_steal_ticks if probe else None,
            "cpu_total_ticks": probe.cpu_total_ticks if probe else None,
            "proc_available": probe.proc_available if probe else None,
            "pool_nonreclaimable_gib": round(pool_memory.nonreclaimable / _GIB, 2) if pool_memory else None,
            "pool_file_cache_gib": round(pool_memory.file_cache / _GIB, 2) if pool_memory else None,
            "pool_limit_gib": round(pool_limit / _GIB, 2) if pool_limit is not None else None,
            "dispatch_nonreclaimable_gib": round(inner.nonreclaimable / _GIB, 2) if inner else None,
            "dispatch_limit_gib": round(inner_limit / _GIB, 2) if inner_limit is not None else None,
            # The group that ``pool_committed_gib`` and ``pool_admission_limit_gib`` describe.
            "pool_binding_group": binding[0] if binding else None,
            "worker_mem_reserve_gib": (
                self.pool_incoming_reserve_gib
                if self.pool_incoming_reserve_gib is not None
                else (limits.worker_mem_reserve_gib if limits else None)
            ),
            "worker_mem_reserve_class": self.pool_reserve_class,
            "worker_mem_reserve_basis": self.pool_reserve_basis or "configured",
            "test_slot_mem_gib": self.test_slot_mem_gib,
            "test_slot_mem_basis": self.test_slot_mem_basis,
            "test_slot_mem_charge_bytes": self.slot_charge or None,
            "pool_committed_gib": round(committed / _GIB, 2) if committed is not None else None,
            "pool_pending_gib": round(self.pool_pending_bytes / _GIB, 2) if self.pool_pending_bytes is not None else None,
            "pool_measured_worker_bytes": self.pool_measured_worker_bytes,
            "pool_unmeasured_workers": self.pool_unmeasured_workers,
            "pool_decayed_workers": self.pool_decayed_workers,
            "pool_burst_gib": round(self.pool_burst_bytes / _GIB, 2) if self.pool_burst_bytes is not None else None,
            "pool_burst_margin_gib": limits.pool_burst_margin_gib if limits else None,
            "pool_decayed_write_workers": self.pool_decayed_write_workers,
            "pool_admission_limit_gib": (
                round(self.pool_admission_limit_bytes / _GIB, 2) if self.pool_admission_limit_bytes is not None else None
            ),
            "write_admission_headroom_gib": (
                limits.write_admission_headroom_gib if limits and self.mode in WRITE_CAPABLE_MODES else None
            ),
            "pool_feasibility_warning": self.pool_feasibility_warning,
            "pool_check_skipped": pool.skipped if pool else None,
            "test_slot_queue_depth": self.slots.depth if self.slots else None,
            "max_test_slot_queue": limits.max_test_slot_queue if limits else None,
            "test_slot_queue_skipped": self.slots.skipped if self.slots else None,
            "disk_used_percent": round(disk_used, 2) if disk_used is not None else None,
            "disk_free_gib": round(disk_free, 2) if disk_free is not None else None,
            "disk_reap_used_percent": limits.disk_reap_used_percent if limits else None,
            "disk_refuse_used_percent": limits.disk_refuse_used_percent if limits else None,
            "disk_alert_used_percent": limits.disk_alert_used_percent if limits else None,
            "disk_check_skipped": disk.probe.skipped if disk else None,
            "disk_alert": disk.alert if disk else None,
            "disk_refused": self.disk_refused,
            "meter": self.meter.meter if self.meter else None,
            "meter_live_write_workers": self.meter.live if self.meter else None,
            "meter_effective_cap": self.meter_effective_cap,
            "meter_normal_cap": limits.max_live_write_workers_per_meter if limits else None,
            "meter_unknown_cap": limits.max_live_write_workers_per_meter_unknown if limits else None,
            "meter_telemetry": self.meter_telemetry,
            "meter_defer": str(self.meter.defer) if self.meter and self.meter.defer is not None else None,
            "meter_line": dict(self.meter.line) if self.meter is not None and self.meter.line is not None else None,
            "meter_refused": self.meter_refused,
            "swept_crashed": list(self.swept_task_ids),
            "memory_pressure_refused": self.memory_pressure_refused,
            "memory_pressure_reason": self.memory_pressure_reason,
            "memory_psi_avg10": self.memory_psi.avg10 if self.memory_psi else None,
            "memory_psi_avg60": self.memory_psi.avg60 if self.memory_psi else None,
            "memory_psi_total": self.memory_psi.total if self.memory_psi else None,
            "memory_psi_max_avg10": limits.memory_psi_max_avg10 if limits else None,
            "memory_psi_max_avg60": limits.memory_psi_max_avg60 if limits else None,
            "psi_shadow": self.psi_shadow,
            **({"write_scaler": self.write_scaler} if self.write_scaler is not None else {}),
        }


def load_product_policy(path: Path | None = None) -> product_policy.ProductPolicy:
    """The product's seat and receipt policy; raises ``ProductPolicyError`` (a ``ValueError``) fail closed."""
    return product_policy.load_policy(path)


def is_content_seat(agent_type: str) -> bool:
    """Seat decision: this agent type is a curriculum (content) seat."""
    return load_product_policy().is_content_seat(agent_type)


def ukrainian_content_family_allowed(family: str) -> bool:
    """Seat decision: a model of this family may work on Ukrainian content."""
    return load_product_policy().ukrainian_content_family_allowed(family)


def is_ukrainian_review_seat(
    route: str,
    family: str,
    *,
    model: str | None = None,
    transport: str | None = None,
    sources_available: bool | None = None,
) -> bool:
    """Seat decision: this seat is an admitted Ukrainian review seat."""
    return load_product_policy().is_ukrainian_review_seat(
        route,
        family,
        model=model,
        transport=transport,
        sources_available=sources_available,
    )


def requires_ukrainian_review(changes: Iterable[str | tuple[str, str]]) -> bool:
    """Receipt decision: a changed path, or either side of an ``(origin, destination)`` rename, is a learner payload."""
    return load_product_policy().requires_ukrainian_review(changes)


def required_review_receipts(author_families: Iterable[str]) -> frozenset[str]:
    """Receipt decision: the reviewer families whose receipts a Ukrainian head needs for these authors."""
    return load_product_policy().required_review_receipts(author_families)


def alert_rejected_settings(marker: Path, raw: bytes, message: str) -> None:
    """One Fleet Comms alert per rejected version of a settings file; never raises.

    ``marker`` is locked without waiting: a concurrent reader that holds it is already alerting. The outcome is
    recorded after the post, so a killed reader loses no alert, and a failed post is retried after
    ``DISK_ALERT_RETRY_S``. A sandboxed reader cannot write it and leaves the alert to the next dispatch.
    """
    digest = hashlib.sha256(raw).hexdigest()
    try:
        descriptor = os.open(marker, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    except OSError:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state, now = _read_alert_state(descriptor), time.time()
        failed = state.get("failed_at")
        if state.get("digest") == digest and (
            "posted_at" in state or (isinstance(failed, float) and 0 <= now - failed < DISK_ALERT_RETRY_S)
        ):
            return
        key = state.get("key") if state.get("digest") == digest else None
        key = str(key or f"settings-rejected:{digest[:16]}:{time.time_ns()}")
        _write_alert_state(descriptor, {"digest": digest, "key": key})  # a repeated post is the same message
        outcome = "posted_at"
        try:
            post_disk_alert(f"[settings] {message}\n", key)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:  # never blocks admission
            outcome = "failed_at"
            _logger.warning("settings alert failed: %s", type(exc).__name__)
        _write_alert_state(descriptor, {"digest": digest, "key": key, outcome: time.time()})
    except OSError:
        return
    finally:
        os.close(descriptor)


def report_rejected_settings(last_good: Path, raw: bytes, message: str) -> None:
    """Alert beside the decision, which must not wait for Fleet Comms. The process still finishes the post at exit."""
    marker = last_good.with_suffix(".rejected")
    threading.Thread(target=alert_rejected_settings, args=(marker, raw, message), name="settings-alert").start()


def keep_last_good(last_good: Path, raw: bytes | None, still_current: Callable[[], bool]) -> None:
    """Keep the validated bytes for the next malformed edit; None forgets them, because the settings are gone.

    Readers finish in any order, so the copy changes only under a lock and only while the source still holds
    what this reader read. Best effort: a sandboxed reader cannot write it.
    """
    marker = last_good.with_suffix(".rejected")
    with contextlib.suppress(OSError, ValueError, AdmissionLockTimeout):
        if not last_good.parent.is_dir():  # reading settings never creates the state directory
            return
        if (last_good.read_bytes() if last_good.is_file() else None) == raw and not marker.exists():
            return
        with admission_lock(last_good.parent, name=last_good.with_suffix(".lock").name):
            if not still_current():
                return
            if raw is None:
                last_good.unlink(missing_ok=True)
            else:
                staged = last_good.with_name(f".{last_good.name}.{os.getpid()}")
                staged.write_bytes(raw)
                staged.replace(last_good)
            marker.unlink(missing_ok=True)


def last_good_path(name: str, source: Path | None, environ: Mapping[str, str] | None) -> Path | None:
    """Where the last good version of the settings read from ``source`` is kept, or None without a state root."""
    from lu_machinery import state_paths
    from lu_machinery.common.repo_root import MachineryConfigError, configured_state_root

    binding = hashlib.sha256(str(source).encode()).hexdigest()[:12]  # another source has its own last good
    try:
        root = configured_state_root(environ)
    except MachineryConfigError:  # valid settings need no state directory
        return None
    return root and state_paths.batch_state_path(f"{name}-{binding}.last-good.json", root=root)


def limits_section(environ: Mapping[str, str] | None) -> Mapping[str, Any]:
    """The limits in force. They are kept on disk after each good read: a dispatcher lives for one decision."""
    from lu_machinery.config_layer.schemas import validate_config

    last_good = last_good_path("admission-limits", config_layer.resolve_override_dir(env=environ)[0], environ)
    try:
        data = config_layer.load_config("admission_limits.json", env=environ).data
    except config_layer.ConfigOverrideError as exc:
        if last_good is None:
            raise
        report_rejected_settings(last_good, str(exc).encode(),
                                 f"admission_limits.json was rejected at {exc.key_path}. The last good limits stay in "
                                 "force; without them every dispatch refuses. Fix the file.")
        try:
            data = json_depth.loads(last_good.read_bytes(), max_depth=32)  # not-a-parameter: JSON parser bound
            validate_config("admission_limits.json", data, last_good)
        except (OSError, ValueError, RecursionError):
            raise exc from None
        _logger.warning("admission_limits.json rejected at %s; the last good limits stay in force", exc.key_path)
        return cast("Mapping[str, Any]", data["admission"])
    if last_good is not None:
        keep_last_good(last_good, json.dumps(data, sort_keys=True).encode(),
                       lambda: bool(config_layer.load_config("admission_limits.json", env=environ).data == data))
    return cast("Mapping[str, Any]", data["admission"])


def config_defaults(environ: Mapping[str, str] | None = None) -> Thresholds:
    """Return effective ``admission_limits.json`` thresholds (packaged defaults plus runtime override).

    Loaded once per admission decision; every consumer in that decision takes its values from the
    returned :class:`Thresholds`. A malformed override keeps the last good limits (:func:`limits_section`).
    An untrusted one, or a malformed one with no last good limits, raises :class:`ValueError` so admission
    fails closed.
    """
    section = limits_section(environ)
    disk = section["disk"]
    decay = section["decay"]
    class_peaks = section["class_peaks"]
    memory_psi = section["memory_psi"]
    disk_alert = section["disk_alert"]
    raw_scaler = section["write_scaler"]
    scaler = (
        WriteScalerConfig(
            floor=int(raw_scaler["floor"]),
            ceiling=int(raw_scaler["ceiling"]),
            cadence_s=int(raw_scaler["cadence_s"]),
        )
        if raw_scaler is not None
        else None
    )
    max_orch = int(section["max_live_orchestrators"])
    max_children = int(section["max_children_per_turn"])
    max_review_children = int(section["max_review_children_per_turn"])
    return Thresholds(
        max_live_write_workers=int(section["max_live_write_workers"]),
        min_mem_available_gib=float(section["min_mem_available_gib"]),
        max_load_per_cpu=float(section["max_load_per_cpu"]),
        server_full=_full_limits(section),
        worker_mem_reserve_gib=float(section["worker_mem_reserve_gib"]),
        max_test_slot_queue=int(section["max_test_slot_queue"]),
        disk_reap_used_percent=float(disk["reap_pct"]),
        disk_refuse_used_percent=float(disk["refuse_pct"]),
        disk_alert_used_percent=float(disk["alert_pct"]),
        max_live_write_workers_per_meter=int(section["max_live_write_workers_per_meter"]),
        max_live_write_workers_per_meter_unknown=int(section["max_live_write_workers_per_meter_unknown"]),
        min_meter_launch_interval_s=float(section["min_meter_launch_interval_s"]),
        max_live_orchestrators=max_orch,
        max_children_per_turn=max_children,
        max_review_children_per_turn=max_review_children,
        worker_mem_reserve_matrix_gib=tuple(
            sorted((str(key), float(value)) for key, value in section["worker_mem_reserve_matrix_gib"].items())
        ),
        worker_mem_cap_gib=tuple(
            sorted((str(key), float(value)) for key, value in section["worker_mem_cap_gib"].items())
        ),
        worker_mem_warmup_s=float(decay["warmup_s"]),
        worker_mem_decay_margin=float(decay["margin"]),
        worker_mem_decay_floor_gib=float(decay["floor_gib"]),
        release_hold_s=float(section["release_hold_s"]),
        test_slot_mem_gib=float(section["test_slot_mem_gib"]),
        pool_burst_margin_gib=float(section["pool_burst_margin_gib"]),
        write_admission_headroom_gib=float(section["write_admission_headroom_gib"]),
        write_scaler=scaler,
        worker_mem_peak_window_s=int(decay["peak_window_s"]),
        worker_class_peak_percentile=float(class_peaks["worker_class_peak_percentile"]),
        test_slot_peak_percentile=float(class_peaks["test_slot_peak_percentile"]),
        class_peak_window_days=int(class_peaks["window_days"]),
        class_peak_min_samples=int(class_peaks["min_samples"]),
        memory_psi_max_avg10=float(memory_psi["max_avg10"]),
        memory_psi_max_avg60=float(memory_psi["max_avg60"]),
        memory_psi_max_age_s=float(memory_psi["max_sample_age_s"]),
        disk_alert_interval_s=float(disk_alert["interval_s"]),
        disk_alert_retry_s=float(disk_alert["retry_s"]),
        _max_live_orchestrators_ceiling=max_orch,
        _max_children_per_turn_ceiling=max_children,
        _max_review_children_per_turn_ceiling=max_review_children,
    )


def _env_number(env: Mapping[str, str], name: str, default: float, *, integer: bool) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        kind = "a whole number" if integer else "a number"
        raise ValueError(f"{name}={raw!r} is not {kind}") from None
    if not math.isfinite(value):
        raise ValueError(f"{name}={raw!r} must be a finite number")
    if value < 0:
        raise ValueError(f"{name}={raw!r} must be zero or more")
    return value


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r} is not allowed")


def _no_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _parse_reserve_matrix_env(
    env: Mapping[str, str], default: tuple[tuple[str, float], ...],
) -> tuple[tuple[str, float], ...]:
    """Parse ``DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB`` JSON overrides on top of ``default``; fail closed."""
    raw = env.get(ENV_WORKER_MEM_RESERVE_MATRIX_GIB)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = json_depth.loads(
            raw,
            max_depth=4,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_no_duplicate_object_pairs,
        )
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB} is not a valid JSON object: {exc}") from None
    if not isinstance(parsed, dict):
        raise ValueError(f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB} must be a JSON object mapping '<provider>:<mode>' to GiB")
    overrides: list[tuple[str, float]] = []
    for key, value in parsed.items():
        if not isinstance(key, str) or not _RESERVE_KEY_RE.fullmatch(key):
            raise ValueError(
                f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB} key {key!r} must match '<provider>:<mode>'"
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(
                f"{ENV_WORKER_MEM_RESERVE_MATRIX_GIB}[{key!r}]={value!r} must be a finite number >= 0"
            )
        overrides.append((key, float(value)))
    merged = {key: float(value) for key, value in default}
    for key, value in overrides:
        merged[key] = value
    return tuple(sorted(merged.items()))


def _parse_worker_mem_caps_env(
    env: Mapping[str, str], default: tuple[tuple[str, float], ...],
) -> tuple[tuple[str, float], ...]:
    """Parse ``DISPATCH_WORKER_MEM_CAP_GIB`` and per-mode env overrides on top of ``default``; fail closed."""
    merged = {key: float(value) for key, value in default}
    raw = env.get(ENV_WORKER_MEM_CAP_GIB)
    if raw is not None and raw.strip():
        try:
            parsed = json_depth.loads(
                raw,
                max_depth=4,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_no_duplicate_object_pairs,
            )
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} is not a valid JSON object: {exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} must be a JSON object mapping dispatch mode to GiB")
        for key, value in parsed.items():
            if not isinstance(key, str) or key not in _RESERVE_MODES:
                raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} key {key!r} is not a valid dispatch mode")
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0.0
                or value > _WORKER_MEM_CAP_MAX_GIB
            ):
                raise ValueError(
                    f"{ENV_WORKER_MEM_CAP_GIB}[{key!r}]={value!r} must be a finite number > 0 and <= {_WORKER_MEM_CAP_MAX_GIB:g}"
                )
            merged[key] = float(value)
    for mode, env_var in ENV_WORKER_MEM_CAP_BY_MODE.items():
        raw_mode = env.get(env_var)
        if raw_mode is not None and raw_mode.strip():
            val = _env_number(env, env_var, merged[mode], integer=False)
            if val <= 0.0 or val > _WORKER_MEM_CAP_MAX_GIB:
                raise ValueError(f"{env_var}={raw_mode!r} must be > 0 and <= {_WORKER_MEM_CAP_MAX_GIB:g} GiB")
            merged[mode] = float(val)
    return tuple(sorted(merged.items()))


def admission_env_file(environ: Mapping[str, str], *, live: bool) -> Path | None:
    """The deployment env file to read, or ``None``.

    ``DISPATCH_ADMISSION_ENV_FILE`` wins (empty means none). Otherwise the live
    environment uses ``dispatch-admission.env`` in the machinery user config
    directory (``lu_machinery.common.user_config``); an explicit mapping without
    the variable reads none.
    """
    if ENV_ADMISSION_FILE in environ:
        raw = environ[ENV_ADMISSION_FILE].strip()
        return Path(raw).expanduser() if raw else None
    if not live:
        return None
    return user_config.config_path(ADMISSION_ENV_FILE_NAME, environ)


def read_admission_env_file(path: Path | None) -> dict[str, str]:
    """Threshold variables from a deployment env file; an absent file reads as empty.

    Only "no such file" is absent (``user_config.absent``). A present file that cannot be read raises
    ``ValueError``, so admission refuses instead of applying the built-in limits.
    """
    if path is None:
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if user_config.absent(path):
            return {}
        raise ValueError("the deployment env file cannot be read (FileNotFoundError)") from None
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"the deployment env file cannot be read ({type(exc).__name__})") from None
    return parse_admission_env(text, _THRESHOLD_ENV_NAMES)


def _write_scaler_config(
    env: Mapping[str, str],
    default: WriteScalerConfig | None = None,
) -> WriteScalerConfig | None:
    settings = (ENV_WRITE_SCALER_FLOOR, ENV_WRITE_SCALER_CEILING, ENV_WRITE_SCALER_CADENCE_S)
    if env.get(ENV_MAX_LIVE_WRITE_WORKERS, "").strip():
        return None
    if not any(env.get(key, "").strip() for key in settings):
        return default
    try:
        floor, ceiling, cadence_s = (int(env[key]) for key in settings)
    except (KeyError, ValueError):
        raise ValueError(f"{', '.join(settings)} must all be whole numbers to enable scaling") from None
    if not 1 <= floor <= ceiling or not 1 <= cadence_s <= 3600:
        raise ValueError(
            f"require 1 <= {ENV_WRITE_SCALER_FLOOR} <= {ENV_WRITE_SCALER_CEILING} "
            f"and 1 <= {ENV_WRITE_SCALER_CADENCE_S} <= 3600"
        )
    return WriteScalerConfig(floor, ceiling, cadence_s)


def parse_admission_env(text: str, names: Iterable[str]) -> dict[str, str]:
    """``names`` from the ``NAME=value`` / ``export NAME=value`` lines of a deployment env file."""
    wanted = frozenset(names)
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or name not in wanted:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    return values


def load_thresholds(
    environ: Mapping[str, str] | None = None,
    *,
    include_env_file: bool | None = None,
) -> Thresholds:
    """Config defaults, overridden by the deployment env file, then by the environment.

    By default the deployment env file is read only when ``environ`` is ``None`` (live
    process environment); pass ``include_env_file=True`` when evaluating a projected child
    environment that should resolve ``dispatch-admission.env`` the same way the child will.
    Invalid values raise ``ValueError``.
    """
    live = (environ is None) if include_env_file is None else include_env_file
    process_env = os.environ if environ is None else environ
    file_env = read_admission_env_file(admission_env_file(process_env, live=live))
    env = {
        **file_env,
        **{k: v for k, v in process_env.items() if k in _THRESHOLD_ENV_NAMES and v.strip()},
    }
    defaults = config_defaults(process_env)
    interval = _env_number(env, ENV_MIN_METER_LAUNCH_INTERVAL_S, defaults.min_meter_launch_interval_s, integer=False)
    if not math.isfinite(interval):
        raise ValueError(f"{ENV_MIN_METER_LAUNCH_INTERVAL_S} must be finite")
    for name in (
        ENV_DISK_REAP_USED_PERCENT,
        ENV_DISK_REFUSE_USED_PERCENT,
        ENV_DISK_ALERT_USED_PERCENT,
        ENV_MEMORY_PSI_MAX_AVG10,
        ENV_MEMORY_PSI_MAX_AVG60,
    ):
        if _env_number(env, name, 0.0, integer=False) > 100:
            raise ValueError(f"{name}={env[name]!r} must be a percentage of at most 100")
    unknown_meter_cap = int(
        _env_number(
            env,
            ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN,
            defaults.max_live_write_workers_per_meter_unknown,
            integer=True,
        )
    )
    if unknown_meter_cap <= 0:
        raw_unknown = env.get(ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN, unknown_meter_cap)
        raise ValueError(
            f"{ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN}={raw_unknown!r} must be a positive whole number"
        )
    limits = Thresholds(
        max_live_write_workers=int(
            _env_number(env, ENV_MAX_LIVE_WRITE_WORKERS, defaults.max_live_write_workers, integer=True)
        ),
        min_mem_available_gib=_env_number(
            env, ENV_MIN_MEM_AVAILABLE_GIB, defaults.min_mem_available_gib, integer=False
        ),
        max_load_per_cpu=_env_number(env, ENV_MAX_LOAD_PER_CPU, defaults.max_load_per_cpu, integer=False),
        server_full=defaults.server_full,
        worker_mem_reserve_gib=_env_number(
            env, ENV_WORKER_MEM_RESERVE_GIB, defaults.worker_mem_reserve_gib, integer=False
        ),
        max_test_slot_queue=int(_env_number(env, ENV_MAX_TEST_SLOT_QUEUE, defaults.max_test_slot_queue, integer=True)),
        disk_reap_used_percent=_env_number(
            env, ENV_DISK_REAP_USED_PERCENT, defaults.disk_reap_used_percent, integer=False
        ),
        disk_refuse_used_percent=_env_number(
            env, ENV_DISK_REFUSE_USED_PERCENT, defaults.disk_refuse_used_percent, integer=False
        ),
        disk_alert_used_percent=_env_number(
            env, ENV_DISK_ALERT_USED_PERCENT, defaults.disk_alert_used_percent, integer=False
        ),
        max_live_write_workers_per_meter=int(
            _env_number(env, ENV_MAX_LIVE_WRITE_WORKERS_PER_METER, defaults.max_live_write_workers_per_meter, integer=True)
        ),
        max_live_write_workers_per_meter_unknown=unknown_meter_cap,
        min_meter_launch_interval_s=interval,
        max_live_orchestrators=int(
            _env_number(env, ENV_MAX_LIVE_ORCHESTRATORS, defaults.max_live_orchestrators, integer=True)
        ),
        max_children_per_turn=int(
            _env_number(env, ENV_MAX_CHILDREN_PER_TURN, defaults.max_children_per_turn, integer=True)
        ),
        max_review_children_per_turn=int(
            _env_number(
                env,
                ENV_MAX_REVIEW_CHILDREN_PER_TURN,
                defaults.max_review_children_per_turn,
                integer=True,
            )
        ),
        worker_mem_reserve_matrix_gib=_parse_reserve_matrix_env(env, defaults.worker_mem_reserve_matrix_gib),
        worker_mem_cap_gib=_parse_worker_mem_caps_env(env, defaults.worker_mem_cap_gib),
        worker_mem_warmup_s=_env_number(
            env, ENV_WORKER_MEM_WARMUP_S, defaults.worker_mem_warmup_s, integer=False
        ),
        worker_mem_decay_margin=_env_number(
            env, ENV_WORKER_MEM_DECAY_MARGIN, defaults.worker_mem_decay_margin, integer=False
        ),
        worker_mem_decay_floor_gib=_env_number(
            env, ENV_WORKER_MEM_DECAY_FLOOR_GIB, defaults.worker_mem_decay_floor_gib, integer=False
        ),
        release_hold_s=_env_number(env, ENV_RELEASE_HOLD_S, defaults.release_hold_s, integer=False),
        test_slot_mem_gib=_env_number(env, ENV_TEST_SLOT_MEM_GIB, defaults.test_slot_mem_gib, integer=False),
        pool_burst_margin_gib=_env_number(
            env, ENV_POOL_BURST_MARGIN_GIB, defaults.pool_burst_margin_gib, integer=False
        ),
        write_admission_headroom_gib=_env_number(
            env, ENV_WRITE_ADMISSION_HEADROOM_GIB, defaults.write_admission_headroom_gib, integer=False
        ),
        write_scaler=_write_scaler_config(env, default=defaults.write_scaler),
        worker_mem_peak_window_s=defaults.worker_mem_peak_window_s,
        worker_class_peak_percentile=defaults.worker_class_peak_percentile,
        test_slot_peak_percentile=defaults.test_slot_peak_percentile,
        class_peak_window_days=defaults.class_peak_window_days,
        class_peak_min_samples=defaults.class_peak_min_samples,
        memory_psi_max_avg10=_env_number(
            env, ENV_MEMORY_PSI_MAX_AVG10, defaults.memory_psi_max_avg10, integer=False
        ),
        memory_psi_max_avg60=_env_number(
            env, ENV_MEMORY_PSI_MAX_AVG60, defaults.memory_psi_max_avg60, integer=False
        ),
        memory_psi_max_age_s=_env_number(
            env, ENV_MEMORY_PSI_MAX_AGE_S, defaults.memory_psi_max_age_s, integer=False
        ),
        disk_alert_interval_s=defaults.disk_alert_interval_s,
        disk_alert_retry_s=defaults.disk_alert_retry_s,
        _max_live_orchestrators_ceiling=defaults._max_live_orchestrators_ceiling,
        _max_children_per_turn_ceiling=defaults._max_children_per_turn_ceiling,
        _max_review_children_per_turn_ceiling=defaults._max_review_children_per_turn_ceiling,
    )
    validate_disk_watermarks(limits)
    return limits


def validate_disk_watermarks(limits: Thresholds) -> None:
    """Raise :class:`DiskWatermarkConfigError` unless the cto alert is strictly below refuse (#10871).

    Equal or inverted values would refuse dispatches before the scheduled
    cleanup warned the cto channel, so the settings are rejected when read.
    """
    if limits.disk_reap_used_percent >= limits.disk_refuse_used_percent:
        raise DiskWatermarkConfigError(
            f"{ENV_DISK_REAP_USED_PERCENT}={limits.disk_reap_used_percent:g} must be below "
            f"{ENV_DISK_REFUSE_USED_PERCENT}={limits.disk_refuse_used_percent:g}"
        )


def _read_mem_available_bytes(meminfo: Path) -> int | None:
    try:
        text = meminfo.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            fields = line.split()
            try:
                return int(fields[1]) * 1024  # /proc/meminfo reports kB (KiB)
            except (IndexError, ValueError):
                return None
    return None


def _read_loadavg(loadavg: Path) -> tuple[float | None, float | None]:
    """The 1- and 5-minute load averages; ``None`` for each value that is unreadable."""
    try:
        fields = loadavg.read_text(encoding="ascii").split()
    except (OSError, UnicodeError):
        return None, None

    def field(index: int) -> float | None:
        try:
            return float(fields[index])
        except (IndexError, ValueError):
            return None

    return field(0), field(1)


def _read_cpu_ticks(stat: Path) -> tuple[int | None, int | None]:
    """Read aggregate /proc/stat steal and total ticks for interval deltas."""
    try:
        with stat.open(encoding="ascii") as handle:
            first_line = handle.readline()
    except (OSError, UnicodeError):
        return None, None
    fields = first_line.split()
    if not fields or fields[0] != "cpu" or len(fields) < 9:
        return None, None
    try:
        ticks = [int(value) for value in fields[1:]]
    except ValueError:
        return None, None
    if any(value < 0 for value in ticks):
        return None, None
    # guest and guest_nice are already included in user and nice by Linux.
    return ticks[7], sum(ticks[:8])


def read_host(proc_root: Path) -> HostProbe:
    """Read memory, load, and aggregate CPU counters; ``None`` where unknown."""
    if not proc_root.is_dir():
        return HostProbe(mem_available_bytes=None, load1=None, cpu_count=os.cpu_count(), proc_available=False)
    steal_ticks, total_ticks = _read_cpu_ticks(proc_root / "stat")
    load1, load5 = _read_loadavg(proc_root / "loadavg")
    return HostProbe(
        mem_available_bytes=_read_mem_available_bytes(proc_root / "meminfo"),
        load1=load1,
        cpu_count=os.cpu_count(),
        proc_available=True,
        cpu_steal_ticks=steal_ticks,
        cpu_total_ticks=total_ticks,
        load5=load5,
    )


def probe_host() -> HostProbe:
    """This host's probe, read from ``/proc``. The one seam tests replace."""
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("LU_TEST_DISPATCH_HEALTHY_HOST") == "1"
        and Path("/proc") == PROC_ROOT
    ):
        return HostProbe(mem_available_bytes=64 * _GIB, load1=0.0, cpu_count=64, proc_available=True, load5=0.0)
    return read_host(PROC_ROOT)


def _parse_psi_line(fields: Mapping[str, str]) -> tuple[float, float, float, int] | str:
    """Parse one PSI row's ``avg10/avg60/avg300/total``; return an error token on invalid values."""
    try:
        avg10 = float(fields["avg10"])
        avg60 = float(fields["avg60"])
        avg300 = float(fields["avg300"])
        raw_total = fields["total"]
    except (KeyError, ValueError):
        return "malformed"
    if not all(math.isfinite(val) for val in (avg10, avg60, avg300)):
        return "non_finite"
    if not all(0.0 <= val <= 100.0 for val in (avg10, avg60, avg300)):
        return "out_of_range"
    if not raw_total.isdigit():
        return "malformed"
    total = int(raw_total)
    return avg10, avg60, avg300, total


def read_memory_pressure(proc_root: Path, *, now_mono: float | None = None) -> MemoryPressureSample:
    """Read ``/proc/pressure/memory`` once; any missing, malformed, or non-finite value fails closed (#2960)."""
    clock = time.monotonic() if now_mono is None else now_mono
    path = proc_root / "pressure" / "memory"
    try:
        with path.open(encoding="ascii") as handle:
            text = handle.read(4097)
    except FileNotFoundError:
        return MemoryPressureSample(sampled_at=clock, error="missing")
    except (OSError, UnicodeError):
        return MemoryPressureSample(sampled_at=clock, error="unreadable")
    if len(text) > 4096 or not text.strip():
        return MemoryPressureSample(sampled_at=clock, error="malformed")
    rows: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] in rows:
            return MemoryPressureSample(sampled_at=clock, error="malformed")
        kv: dict[str, str] = {}
        for part in parts[1:]:
            key, sep, val = part.partition("=")
            if not sep or not key or key in kv:
                return MemoryPressureSample(sampled_at=clock, error="malformed")
            kv[key] = val
        rows[parts[0]] = kv
    if "some" not in rows:
        return MemoryPressureSample(sampled_at=clock, error="malformed")
    some = _parse_psi_line(rows["some"])
    if isinstance(some, str):
        return MemoryPressureSample(sampled_at=clock, error=some)
    full_avg10: float | None = None
    full_avg60: float | None = None
    full_avg300: float | None = None
    full_total: int | None = None
    if "full" in rows:
        full = _parse_psi_line(rows["full"])
        if isinstance(full, str):
            return MemoryPressureSample(sampled_at=clock, error=full)
        full_avg10, full_avg60, full_avg300, full_total = full
    return MemoryPressureSample(
        avg10=some[0],
        avg60=some[1],
        avg300=some[2],
        total=some[3],
        sampled_at=clock,
        error=None,
        full_avg10=full_avg10,
        full_avg60=full_avg60,
        full_avg300=full_avg300,
        full_total=full_total,
    )


def probe_memory_pressure() -> MemoryPressureSample:
    """This host's memory PSI sample, read from ``/proc/pressure/memory``. The one seam tests replace."""
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("LU_TEST_DISPATCH_HEALTHY_HOST") == "1"
        and Path("/proc") == PROC_ROOT
    ):
        return MemoryPressureSample(
            avg10=0.0,
            avg60=0.0,
            avg300=0.0,
            total=0,
            sampled_at=time.monotonic(),
            error=None,
            full_avg10=0.0,
            full_avg60=0.0,
            full_avg300=0.0,
            full_total=0,
        )
    return read_memory_pressure(PROC_ROOT)


def check_memory_pressure(
    sample: MemoryPressureSample,
    limits: Thresholds,
    *,
    now_mono: float | None = None,
) -> tuple[str | None, str | None]:
    """Fail-closed memory PSI gate (#2960): ``(reason_code, failure_text)`` or ``(None, None)``.

    Equality at ``memory_psi_max_avg10`` / ``memory_psi_max_avg60`` admits; strictly greater refuses
    with retryable ``memory_pressure_high``. Any missing, malformed, non-finite, out-of-range, or
    stale (``> memory_psi_max_age_s``) reading refuses with retryable ``memory_pressure_unknown``.
    """
    if sample.error is not None:
        return (
            MEMORY_PRESSURE_UNKNOWN,
            f"{MEMORY_PRESSURE_UNKNOWN}: /proc/pressure/memory reading is {sample.error} "
            "(fail closed; retry when kernel memory PSI is readable)",
        )
    for field_name, val in (("avg10", sample.avg10), ("avg60", sample.avg60), ("avg300", sample.avg300)):
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or not 0.0 <= val <= 100.0
        ):
            return (
                MEMORY_PRESSURE_UNKNOWN,
                f"{MEMORY_PRESSURE_UNKNOWN}: memory.some {field_name} is missing, non-finite, or out of range",
            )
    if type(sample.total) is not int or sample.total < 0:
        return (
            MEMORY_PRESSURE_UNKNOWN,
            f"{MEMORY_PRESSURE_UNKNOWN}: memory.some total counter is missing or invalid",
        )
    clock = time.monotonic() if now_mono is None else now_mono
    if (
        sample.sampled_at is None
        or isinstance(sample.sampled_at, bool)
        or not isinstance(sample.sampled_at, (int, float))
        or not math.isfinite(sample.sampled_at)
    ):
        return (
            MEMORY_PRESSURE_UNKNOWN,
            f"{MEMORY_PRESSURE_UNKNOWN}: memory PSI sample timestamp is missing or invalid",
        )
    age_s = clock - sample.sampled_at
    if age_s < 0.0 or age_s > limits.memory_psi_max_age_s:
        return (
            MEMORY_PRESSURE_UNKNOWN,
            f"{MEMORY_PRESSURE_UNKNOWN}: memory PSI sample is stale "
            f"(age {age_s:.2f}s, limit {limits.memory_psi_max_age_s:g}s; "
            f"{ENV_MEMORY_PSI_MAX_AGE_S}={limits.memory_psi_max_age_s:g})",
        )
    assert sample.avg10 is not None and sample.avg60 is not None
    if sample.avg10 > limits.memory_psi_max_avg10 or sample.avg60 > limits.memory_psi_max_avg60:
        return (
            MEMORY_PRESSURE_HIGH,
            f"{MEMORY_PRESSURE_HIGH}: memory.some avg10={sample.avg10:.2f}% "
            f"(limit {limits.memory_psi_max_avg10:g}%), avg60={sample.avg60:.2f}% "
            f"(limit {limits.memory_psi_max_avg60:g}%) "
            f"({ENV_MEMORY_PSI_MAX_AVG10}={limits.memory_psi_max_avg10:g}, "
            f"{ENV_MEMORY_PSI_MAX_AVG60}={limits.memory_psi_max_avg60:g})",
        )
    return None, None


TEST_HOST_POOL_SKIP = "test host"


def probe_pool(reserve_gib: float) -> pool_headroom.PoolCheck:
    """Headroom for one more worker in ``lu.slice`` and its ``lu-dispatch.slice``. The seam pool tests replace.

    Under pytest with the healthy-host fixture, the host's real pool is not
    read unless ``LU_SLICE_CGROUP`` points the test at a fake cgroup.
    """
    reserve = int(reserve_gib * _GIB)
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("LU_TEST_DISPATCH_HEALTHY_HOST") == "1"
        and not os.environ.get(pool_headroom.ENV_LU_SLICE_CGROUP)
    ):
        return pool_headroom.PoolCheck(reserve_bytes=reserve, skipped=TEST_HOST_POOL_SKIP)
    return pool_headroom.check_pool(reserve)


# A systemd unit name as dispatch_isolation.scope_unit_name builds it: no path separator, no leading dot.
_SCOPE_UNIT_RE = re.compile(r"[A-Za-z0-9:_-][A-Za-z0-9:_.-]{0,248}")


@dataclass(frozen=True)
class WorkerReserveAccounting:
    """Calibrated reserve accounting for one live worker (#2121)."""

    reserve_class: str
    initial_reserve_bytes: int
    effective_reserve_bytes: int
    measured_nonreclaimable_bytes: int | None
    measured_hwm_bytes: int | None
    pending_bytes: int
    decayed: bool
    unmeasured: bool
    # A decayed write-capable worker: the pending reserve its decay gave up (un-decayed minus decayed pending),
    # which the shared burst pool may book instead (admission-reserve-fix).
    burst_released_bytes: int = 0
    # Warm write worker below its p95/matrix burst baseline: eligible for shared test-burst accounting even
    # when its warm steady reserve exceeds its p50 initial cold booking (#2960).
    burst_decayed: bool = False
    # True once a measured decayable worker has passed warmup_s with a readable HWM sample (#2960).
    warm: bool = False


@dataclass(frozen=True)
class PoolPendingSummary:
    """Aggregate reserve accounting across every live worker in ``lu.slice`` (#2121, #2960).

    ``pending_bytes`` sums unmeasured/pre-launch holds and cold/fail-closed measured
    workers, the bounded speculative margin (``min(warm_worker_pending + idle_burst_pool,
    pool_burst_margin_gib)``, default ``0.0`` GiB), and any actively locked lock-census
    test-slot charges minus verified-holder credit. ``burst_pool_bytes`` holds the
    burst-pool component (actively locked slots plus the bounded idle burst share).
    """

    pending_bytes: int
    measured_nonreclaimable_bytes: int
    unmeasured_workers: int
    decayed_workers: int
    workers: tuple[WorkerReserveAccounting, ...] = ()
    burst_pool_bytes: int = 0
    decayed_write_workers: int = 0
    slot_charge: int = 0


def _worker_hwm_key(state: Mapping[str, Any]) -> str | None:
    task_id = state.get("task_id")
    run_nonce = state.get("run_nonce")
    if not (_is_valid_run_identity(task_id) and _is_valid_run_identity(run_nonce)):
        return None
    return f"{task_id}:{run_nonce}"


def _read_hwm_map(descriptor: int) -> dict[str, int] | None:
    """Parse ``{key: non_negative_int_bytes}`` from an open regular file; ``None`` on malformed data."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    raw = b""
    while chunk := os.read(descriptor, 65536):
        raw += chunk
        if len(raw) > _POOL_HWM_MAX_BYTES:
            return None
    if not raw.strip():
        return {}
    try:
        parsed = json_depth.loads(
            raw.decode("utf-8"),
            max_depth=4,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_no_duplicate_object_pairs,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    out: dict[str, int] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        out[key] = value
    return out


def _reserve_class_decayable(reserve_class: str, *, burst_accounting: bool = False) -> bool:
    """Steady API-bound classes (``read-only``, ``orchestrator``) always decay (#2121).

    Write-capable classes (``workspace-write``, ``danger``) decay only with ``burst_accounting``: the host test-slot
    pool attributes their test bursts, which the shared burst pool books instead (admission-reserve-fix).
    """
    _, sep, mode = reserve_class.partition(":")
    if not sep:
        return False
    return mode in _DECAYABLE_RESERVE_MODES or (burst_accounting and mode in _BURST_DECAYABLE_RESERVE_MODES)


def _reserve_class_write(reserve_class: str) -> bool:
    _, sep, mode = reserve_class.partition(":")
    return bool(sep) and mode in _BURST_DECAYABLE_RESERVE_MODES


def _read_hwm_state_file(state_path: Path) -> tuple[dict[str, int] | None, str | None, float | None]:
    """Return the samples, error kind and file modification time.

    ``error_kind`` is ``None`` on success or absent file (returns ``{}``), ``"malformed"`` on corrupt
    content (safe for a writer to self-heal after failing closed on this cycle), or ``"unsafe"`` on
    symlinks, non-regular files, or OS errors (never overwritten).
    """
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(state_path, flags)
    except FileNotFoundError:
        return {}, None, None
    except OSError:
        return None, "unsafe", None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "unsafe", None
        parsed = _read_hwm_map(fd)
    except OSError:
        return None, "unsafe", None
    finally:
        os.close(fd)
    if parsed is None:
        return None, "malformed", None
    return parsed, None, info.st_mtime


def _write_admission_state_atomic(state_path: Path, data: Mapping[str, Any]) -> bool:
    """Atomically write ``data`` to ``state_path`` via temp file + ``fsync`` + ``os.replace``."""
    payload = (json.dumps(dict(data), sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd: int | None = None
    try:
        fd = os.open(tmp_path, flags, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp_path, state_path)
        return True
    except OSError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        return False


def _acquire_hwm_lock(lock_path: Path, *, timeout_s: float = _POOL_HWM_LOCK_TIMEOUT_S) -> int | None:
    """Acquire an exclusive flock on ``lock_path`` with a short bounded timeout; ``None`` on failure."""
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return None
                time.sleep(_POOL_HWM_LOCK_POLL_S)  # nosemgrep: python.lang.best-practice.arbitrary-sleep
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return None


def _load_and_update_pool_hwm(
    tasks_dir: Path | None,
    workers: tuple[Mapping[str, Any], ...],
    measured_by_index: Mapping[int, int],
    *,
    now: datetime,
    write: bool,
    peak_window_s: int,
) -> dict[str, int] | None:
    """Keep live workers' non-cache peaks from the current and previous time buckets.

    Readers open the atomically replaced file lock-free via ``O_NOFOLLOW`` + ``S_ISREG``.
    Writers serialize on :data:`POOL_HWM_LOCK_NAME` with a bounded timeout and write via
    temp file + ``fsync`` + ``os.replace``. Malformed JSON logs a warning, self-heals to the
    current live samples for subsequent calls, and returns ``None`` for this cycle so the
    corrupted evaluation fails closed. Symlinks, non-regular files, and OS/lock errors log a
    warning and return ``None`` without touching the target.
    """
    live_keys = {idx: key for idx, state in enumerate(workers) if (key := _worker_hwm_key(state)) is not None}
    current_samples: dict[str, int] = {}
    for idx, measured in measured_by_index.items():
        if idx in live_keys:
            key = live_keys[idx]
            current_samples[key] = max(current_samples.get(key, 0), measured)
    if tasks_dir is None:
        return current_samples
    bucket = math.floor(now.timestamp() / peak_window_s)
    state_path = tasks_dir / POOL_HWM_STATE_NAME
    lock_fd = None
    if write:
        if not tasks_dir.is_dir():
            return current_samples
        if not live_keys and not state_path.exists():
            return {}
        lock_fd = _acquire_hwm_lock(tasks_dir / POOL_HWM_LOCK_NAME)
        if lock_fd is None:
            _logger.warning("dispatch admission: %s busy or unavailable; skipping warm decay", POOL_HWM_LOCK_NAME)
            return None
    try:
        existing, err, _ = _read_hwm_state_file(state_path)
        if existing and (
            _POOL_HWM_BUCKET not in existing
            or (_POOL_HWM_WINDOW_S in existing and existing[_POOL_HWM_WINDOW_S] <= 0)
        ):
            existing, err = None, "malformed"
        elif existing == {}:
            # The legacy file's last write bounds the age of its newest sample.
            legacy, err, written_at = _read_hwm_state_file(tasks_dir / _LEGACY_POOL_HWM_STATE_NAME)
            if legacy is None:
                existing = None
            elif written_at is not None:
                legacy_bucket = math.floor(written_at / peak_window_s)
                existing = {_POOL_HWM_BUCKET: legacy_bucket, _POOL_HWM_WINDOW_S: peak_window_s}
                for key in live_keys.values():
                    if key in legacy:
                        existing[f"{legacy_bucket}/{key}"] = existing[f"steady/{key}"] = legacy[key]
        rebuild = existing is None and write and err == "malformed"
        if existing is None:
            _logger.warning("dispatch admission: peak state %s; skipping warm decay", err)
            if not rebuild:
                return None
            existing = {}
        stored_window_s = existing.get(_POOL_HWM_WINDOW_S, config.DISPATCH_WORKER_MEM_PEAK_WINDOW_S)
        stored_bucket = existing.get(_POOL_HWM_BUCKET)
        if stored_bucket is not None and stored_bucket * stored_window_s > now.timestamp():
            _logger.warning("dispatch admission: peak state is ahead of the clock; skipping warm decay")
            return None
        window_changed = stored_bucket is not None and stored_window_s != peak_window_s
        window_fresh = (
            stored_bucket is not None
            and (now.timestamp() - stored_bucket * stored_window_s) < 2 * stored_window_s
        )
        if window_changed:
            _logger.info(
                "dispatch admission: peak window changed (%s s -> %s s); resetting peak buckets",
                stored_window_s,
                peak_window_s,
            )
        updated = {_POOL_HWM_BUCKET: bucket, _POOL_HWM_WINDOW_S: peak_window_s}
        peaks: dict[str, int] = {}
        for key in set(live_keys.values()):
            previous_key = f"{bucket - 1}/{key}"
            current_key = f"{bucket}/{key}"
            steady_key = f"steady/{key}"
            if window_changed:
                # Re-key buckets on a runtime window change while preserving fresh steady peaks
                # (and test-slot steady estimates) so decay neither stalls nor under-books.
                if key in current_samples:
                    carried = existing.get(steady_key, 0) if window_fresh else 0
                    updated[current_key] = max(carried, current_samples[key])
                    peaks[key] = updated[current_key]
                elif steady_key in existing:
                    peaks[key] = existing[steady_key]
            else:
                if previous_key in existing:
                    updated[previous_key] = existing[previous_key]
                if current_key in existing or key in current_samples:
                    updated[current_key] = max(existing.get(current_key, 0), current_samples.get(key, 0))
                if previous_key in updated or current_key in updated:
                    peaks[key] = max(updated.get(previous_key, 0), updated.get(current_key, 0))
                # Test-slot holders cannot refresh their steady estimate. Retain the
                # last estimate for missed samples without renewing an old window.
                if key not in current_samples and steady_key in existing:
                    peaks[key] = max(peaks.get(key, 0), existing[steady_key])
            if key in peaks:
                updated[steady_key] = peaks[key]
        if write and not _write_admission_state_atomic(state_path, updated):
            _logger.warning("dispatch admission: could not update %s; skipping warm decay", POOL_HWM_STATE_NAME)
            return None
        return None if rebuild else peaks
    finally:
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(lock_fd)


def _class_peak_day(now: datetime) -> int:
    return math.floor(now.timestamp() / _CLASS_PEAKS_DAY_S)


def _parse_class_peak_key(key: str) -> tuple[int, str, str] | None:
    """Day, worker class or test slot, and run digest of one peak entry, or ``None``."""
    parts = key.split("/")
    if (len(parts) != 3 or not parts[0].isdigit()
            or (parts[1] != _TEST_SLOT_PEAK and not _RESERVE_KEY_RE.fullmatch(parts[1]))
            or not _CLASS_PEAKS_DIGEST_RE.fullmatch(parts[2])):
        return None
    return int(parts[0]), parts[1], parts[2]


def _class_peak_days(now: datetime, *, window_days: int) -> tuple[int, int]:
    """The ``(oldest, newest)`` sample days an entry may carry at ``now``.

    The newest is one day ahead: an evaluation that read its clock just before midnight may reach the state after
    another has written the next day's entries, and must neither discard nor refuse them.
    """
    day = _class_peak_day(now)
    return day - window_days + 1, day + 1


def _peak_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _record_class_peaks(
    tasks_dir: Path, samples: Mapping[str, tuple[str, int]], *, now: datetime, window_days: int,
    active_slots: set[str] | None = None,
) -> None:
    """Keep each worker run's highest sampled non-cache memory per reserve class for the measured window (#2311).

    One entry per run, ``<day first sampled>/<reserve class>/<run digest>``, raised to every later sample (test
    bursts included) while that entry is in the window; entries outside the window (:func:`_class_peak_days`)
    are dropped. Writers hold :data:`POOL_HWM_LOCK_NAME` and replace the file atomically. An unsafe file or a busy lock skips this sample; a malformed file is rebuilt.
    Entries are idempotent per run, so a run that settles keeps the last peak recorded for it, and a run never
    sampled is absent: the derived reserve counts measured runs only.
    """
    if not tasks_dir.is_dir() or (not samples and not (tasks_dir / _SLOT_ZEROS).exists()):
        return
    state_path = tasks_dir / CLASS_PEAKS_STATE_NAME
    lock_fd = _acquire_hwm_lock(tasks_dir / POOL_HWM_LOCK_NAME)
    if lock_fd is None:
        _logger.warning("dispatch admission: %s busy or unavailable; class peaks not recorded", POOL_HWM_LOCK_NAME)
        return
    try:
        existing, err, _ = _read_hwm_state_file(state_path)
        if existing is None and err != "malformed":
            _logger.warning("dispatch admission: class peak state %s; class peaks not recorded", err)
            return
        oldest, newest = _class_peak_days(now, window_days=window_days)
        kept = sorted(
            (parsed, key, value) for key, value in (existing or {}).items()
            if (parsed := _parse_class_peak_key(key)) is not None and oldest <= parsed[0] <= newest
            and (parsed[1] != _TEST_SLOT_PEAK or value > 0)
        )
        # One run, one entry anywhere in the window: its earliest day and its highest peak.
        updated: dict[str, int] = {}
        entry_for_run: dict[tuple[str, str], str] = {}
        for (_day, reserve_class, digest), key, value in kept:
            first = entry_for_run.setdefault((reserve_class, digest), key)
            updated[first] = max(updated.get(first, 0), value)
        # Keep zeros apart so a mixed installation retains all positive history. A 1
        # means the hold is still sampling, a 0 means settled without observed growth.
        zeros_path = tasks_dir / _SLOT_ZEROS
        previous, _, _ = _read_hwm_state_file(zeros_path)
        zeros = {}
        for key, pending in (previous or {}).items():
            parsed = _parse_class_peak_key(key)
            if (parsed and parsed[1] == _TEST_SLOT_PEAK and oldest <= parsed[0] <= newest
                    and pending in (0, 1) and parsed[1:] not in entry_for_run):
                entry_for_run[parsed[1:]] = key
                zeros[key] = pending if active_slots is None else int(parsed[2] in active_slots)
        day = _class_peak_day(now)
        for run_key, (reserve_class, sample) in samples.items():
            digest = _peak_digest(run_key)
            entry = entry_for_run.setdefault((reserve_class, digest), f"{day}/{reserve_class}/{digest}")
            if reserve_class == _TEST_SLOT_PEAK and sample == 0 and entry not in updated:
                zeros[entry] = int(active_slots is not None and digest in active_slots)
                continue
            zeros.pop(entry, None)
            updated[entry] = max(updated.get(entry, 0), sample)
        if not _write_admission_state_atomic(state_path, updated):
            _logger.warning("dispatch admission: could not update %s; class peaks not recorded", CLASS_PEAKS_STATE_NAME)
        elif previous is not None and zeros != previous and not _write_admission_state_atomic(zeros_path, zeros):
            _logger.warning("dispatch admission: zero-growth peaks not recorded")
    finally:
        with contextlib.suppress(OSError):
            os.close(lock_fd)


def measured_class_reserves(
    limits: Thresholds, tasks_dir: Path | None, *, now: datetime, transition: bool = False,
) -> tuple[Thresholds, dict[str, str]]:
    """``limits`` with each class reserve derived from its measured worker peaks, and the basis per class (#2311).

    A class with at least ``limits.class_peak_min_samples`` recorded runs in the last
    ``limits.class_peak_window_days`` days books
    ``max(ceil(pNN * worker_mem_decay_margin), worker_mem_decay_floor_gib)`` of their peaks (nearest-rank
    percentile ``limits.worker_class_peak_percentile`` for worker classes, and
    ``limits.test_slot_peak_percentile`` for per-slot peaks, including settled zeros).
    Every other class, and every class when the state is absent,
    unreadable, malformed or more than a day ahead of the clock, keeps its configured matrix reserve (fail closed).
    Resolve it once per admission decision and pass the result to every reserve consumer of that decision.
    """
    matrix = limits.reserve_matrix_map()
    if tasks_dir is None:
        return limits, {}
    existing, err, _ = _read_hwm_state_file(tasks_dir / CLASS_PEAKS_STATE_NAME)
    if existing is None:
        _logger.warning("dispatch admission: class peak state %s; using configured class reserves", err)
        return limits, {}
    worker_percentile = limits.worker_class_peak_percentile
    slot_percentile = limits.test_slot_peak_percentile
    window = limits.class_peak_window_days
    min_samples = limits.class_peak_min_samples
    oldest, newest = _class_peak_days(now, window_days=window)
    peaks: dict[str, list[int]] = {}
    for key, value in existing.items():
        parsed = _parse_class_peak_key(key)
        if parsed is None or (parsed[1] == _TEST_SLOT_PEAK and value == 0):
            _logger.warning("dispatch admission: class peak state malformed; using configured class reserves")
            return limits, {}
        if parsed[0] > newest:
            _logger.warning("dispatch admission: class peak state is ahead of the clock; using configured reserves")
            return limits, {}
        if parsed[0] >= oldest and (parsed[1] in matrix or parsed[1] == _TEST_SLOT_PEAK):
            peaks.setdefault(parsed[1], []).append(value)
    # A positive sample wins even across a crash between the two file replacements.
    zeros, _, _ = _read_hwm_state_file(tasks_dir / _SLOT_ZEROS)
    if zeros and not transition and probe_test_slots().locked is None:
        zeros = None  # The legacy price uses only the positive history.
    seen = {key.rsplit("/", 1)[1] for key in existing if f"/{_TEST_SLOT_PEAK}/" in key}
    for key, pending in (zeros or {}).items():
        parsed = _parse_class_peak_key(key)
        if (pending == 0 and parsed and parsed[1] == _TEST_SLOT_PEAK and oldest <= parsed[0] <= newest
                and parsed[2] not in seen):
            peaks.setdefault(_TEST_SLOT_PEAK, []).append(0)
            seen.add(parsed[2])
    derived = dict(matrix)
    slot_gib = limits.test_slot_mem_gib
    ceilings: dict[str, int] = {}
    burst_baselines: dict[str, int] = {}
    basis: dict[str, str] = {}
    for reserve_class, values in peaks.items():
        if len(values) < min_samples:
            continue
        percentile = slot_percentile if reserve_class == _TEST_SLOT_PEAK else worker_percentile
        ordered = sorted(values)
        peak = ordered[max(math.ceil(percentile / 100 * len(ordered)), 1) - 1]
        reserve = max(math.ceil(peak * limits.worker_mem_decay_margin), int(limits.worker_mem_decay_floor_gib * _GIB))
        measured = math.ceil(reserve * 100 / _GIB) / 100
        basis[reserve_class] = f"measured p{percentile:g} of {len(ordered)} runs in {window} d"
        if reserve_class == _TEST_SLOT_PEAK:
            slot_gib = measured
            continue
        if _reserve_class_write(reserve_class):
            baseline_percentile = max(worker_percentile, slot_percentile)
            baseline_peak = ordered[max(math.ceil(baseline_percentile / 100 * len(ordered)), 1) - 1]
            baseline_reserve = max(
                math.ceil(baseline_peak * limits.worker_mem_decay_margin),
                int(limits.worker_mem_decay_floor_gib * _GIB),
            )
            measured_baseline = math.ceil(baseline_reserve * 100 / _GIB) / 100
            burst_baselines[reserve_class] = int(measured_baseline * _GIB)
            if measured_baseline > matrix[reserve_class]:
                ceilings[reserve_class] = int(matrix[reserve_class] * _GIB)
        derived[reserve_class] = measured
    if basis.keys() <= {_TEST_SLOT_PEAK} and slot_gib == limits.test_slot_mem_gib:
        return limits, basis
    return replace(
        limits, worker_mem_reserve_matrix_gib=tuple(sorted(derived.items())),
        test_slot_mem_gib=slot_gib, burst_credit_ceilings=tuple(sorted(ceilings.items())),
        worker_burst_baselines=tuple(sorted(burst_baselines.items())),
    ), basis


def worker_nonreclaimable_bytes(state: Mapping[str, Any], pool_dir: Path) -> int | None:
    """A live worker's measured non-cache memory, or ``None`` when it cannot be measured (#2107).

    Only a scope launch names its own cgroup: ``launch_unit`` under ``lu-dispatch.slice`` in the pool. A pid-less
    hold, a plain-process fallback, a malformed unit name or an unreadable cgroup is unmeasured.
    """
    unit = state.get("launch_unit")
    if state.get("launch_mode") != "scope" or not isinstance(unit, str) or not _SCOPE_UNIT_RE.fullmatch(unit):
        return None
    sample = pool_headroom.read_slice_memory(pool_dir / SLICE_UNIT / f"{unit}.scope")
    return None if isinstance(sample, str) else sample.nonreclaimable


def worker_reserve_for(
    mode: str | None,
    agent: object,
    limits: Thresholds,
    *,
    orchestrator: bool = False,
) -> tuple[str, float]:
    """Calibrated initial reserve ``(reserve_class, reserve_gib)`` for one ``(provider, mode)`` (#2121).

    Unknown providers, unknown modes, or missing matrix entries fail closed to ``("default", worker_mem_reserve_gib)``.
    """
    effective_mode = "orchestrator" if orchestrator else mode
    if not isinstance(effective_mode, str) or effective_mode not in _RESERVE_MODES:
        return "default", limits.worker_mem_reserve_gib
    if not isinstance(agent, str):
        return "default", limits.worker_mem_reserve_gib
    provider = agent.strip().lower()
    if not provider:
        return "default", limits.worker_mem_reserve_gib
    key = f"{provider}:{effective_mode}"
    matrix = limits.reserve_matrix_map()
    if key in matrix:
        return key, matrix[key]
    return "default", limits.worker_mem_reserve_gib


def worker_state_reserve_class(state: Mapping[str, Any], limits: Thresholds) -> tuple[str, float]:
    """Calibrated initial reserve ``(reserve_class, reserve_gib)`` for a live task record; fails closed."""
    try:
        is_orchestrator = orchestrator_stream(state) is not None
    except ValueError:
        return "default", limits.worker_mem_reserve_gib
    raw_mode = state.get("mode")
    if not is_orchestrator and (not isinstance(raw_mode, str) or raw_mode == "orchestrator"):
        return "default", limits.worker_mem_reserve_gib
    return worker_reserve_for(raw_mode if isinstance(raw_mode, str) else None, state.get("agent"), limits, orchestrator=is_orchestrator)


def _worker_memory_cap_bytes(
    state: Mapping[str, Any],
    reserve_class: str,
    limits: Thresholds,
    pool_dir: Path,
) -> int | None:
    """Resolve the live worker's ``MemoryMax`` ceiling in bytes for warm-reserve growth (#2960)."""
    recorded = state.get("worker_memory_cap_bytes")
    if type(recorded) is int and recorded > 0:
        return recorded
    _, sep, mode = reserve_class.partition(":")
    cap_map = limits.worker_mem_cap_map()
    configured = int(cap_map[mode] * _GIB) if sep and mode in cap_map else None
    unit = state.get("launch_unit")
    scope_max: int | None = None
    if state.get("launch_mode") == "scope" and isinstance(unit, str) and _SCOPE_UNIT_RE.fullmatch(unit):
        try:
            raw_max = (pool_dir / SLICE_UNIT / f"{unit}.scope" / "memory.max").read_text(encoding="ascii").strip()
            if raw_max.isdigit() and int(raw_max) > 0:
                scope_max = int(raw_max)
        except (OSError, UnicodeError):
            scope_max = None
    if configured is not None and scope_max is not None:
        return min(configured, scope_max)
    return configured if configured is not None else scope_max


def account_live_worker(
    state: Mapping[str, Any],
    limits: Thresholds,
    pool_dir: Path,
    *,
    now: datetime,
    measured: int | None = None,
    measured_provided: bool = False,
    hwm_by_key: Mapping[str, int] | None = None,
    burst_accounting: bool = False,
    in_test_burst: bool = False,
) -> WorkerReserveAccounting:
    """Compute effective reserve and pending bytes for one live worker (#2121, #2960).

    - A pre-launch pid-less hold (``spawning`` with no pid or launch fields) books its un-decayed class reserve
      (or the full fallback reserve when its provider/mode is unknown).
    - A launched/running worker whose scope cgroup cannot be read (e.g. ``popen-fallback`` or missing cgroup files)
      is unmeasured and fails closed to ``max(worker_mem_reserve_gib, class_reserve)``.
    - Write-capable classes (``workspace-write``, ``danger``) keep their full class reserve without
      ``burst_accounting``.
    - A scoped ``read-only`` or ``orchestrator`` worker of a known class with readable ``memory.current``/``memory.stat``
      starts at its class reserve and once it has run at least ``warmup_s`` seconds since ``provider_started_at``
      (never ``started_at``, which is admission time), adjusts its effective reserve to
      ``min(cap_bytes, max(ceil(hwm * margin), floor))`` using its recent non-cache peak from ``hwm_by_key``,
      bounded by the worker's ``MemoryMax`` cap so a worker that grows above its p50 initial reserve books its
      actual headroom without exceeding its kernel cap. Missing/future ``provider_started_at``,
      missing run identity, or an unavailable HWM store (``hwm_by_key is None``) keeps its initial class reserve.
    - With ``burst_accounting`` a scoped write-capable worker adjusts the same way. While it
      holds test slots (``in_test_burst``) its current sample stays out of its recent peak, so a test burst
      does not become its standing reserve. The last steady estimate stays available until sampling resumes.
      A worker never sampled outside a test burst keeps its class reserve. Write burst accounting compares the
      warm worker's ``effective`` reserve against ``burst_baseline = max(worker_burst_baselines[reserve_class],
      initial)`` (anchoring calibrated write classes at their p95/matrix baseline even when cold worker booking
      uses p50): when warm and ``effective < burst_baseline``, ``burst_decayed`` is ``True`` and
      ``burst_released_bytes = max(burst_baseline - measured, 0) - max(effective - measured, 0)`` feeds
      :func:`summarize_pool_pending`'s bounded burst accounting.
    """
    reserve_class, initial_gib = worker_state_reserve_class(state, limits)
    initial_bytes = int(initial_gib * _GIB)
    fallback_bytes = max(int(limits.worker_mem_reserve_gib * _GIB), initial_bytes)
    is_prelaunch_hold = (
        state.get("status") == "spawning"
        and all(state.get(field) is None for field in NEVER_STARTED_LAUNCH_FIELDS)
    )
    current_measured = measured if measured_provided else worker_nonreclaimable_bytes(state, pool_dir)
    if current_measured is None:
        effective = initial_bytes if is_prelaunch_hold else fallback_bytes
        return WorkerReserveAccounting(
            reserve_class=reserve_class,
            initial_reserve_bytes=initial_bytes,
            effective_reserve_bytes=effective,
            measured_nonreclaimable_bytes=None,
            measured_hwm_bytes=None,
            pending_bytes=effective,
            decayed=False,
            unmeasured=True,
        )
    hwm_key = _worker_hwm_key(state)
    hwm_bytes: int | None = None
    if hwm_by_key is not None and hwm_key is not None:
        prior = hwm_by_key.get(hwm_key, None if in_test_burst else 0)
        if prior is not None and not isinstance(prior, bool) and isinstance(prior, int) and prior >= 0:
            hwm_bytes = prior if in_test_burst else max(prior, current_measured)
    effective = initial_bytes
    warm = False
    decayed = False
    if _reserve_class_decayable(reserve_class, burst_accounting=burst_accounting) and hwm_bytes is not None:
        age_s = _age_s(state.get("provider_started_at"), now)
        if age_s is not None and age_s >= limits.worker_mem_warmup_s:
            floor_bytes = int(limits.worker_mem_decay_floor_gib * _GIB)
            warm_bytes = max(math.ceil(hwm_bytes * limits.worker_mem_decay_margin), floor_bytes)
            cap_bytes = _worker_memory_cap_bytes(state, reserve_class, limits, pool_dir)
            if cap_bytes is not None:
                warm_bytes = min(warm_bytes, cap_bytes)
            effective = warm_bytes
            warm = True
            decayed = warm_bytes < initial_bytes
    burst_baseline = max(dict(limits.worker_burst_baselines).get(reserve_class, initial_bytes), initial_bytes)
    burst_decayed = warm and _reserve_class_write(reserve_class) and effective < burst_baseline
    return WorkerReserveAccounting(
        reserve_class=reserve_class,
        initial_reserve_bytes=initial_bytes,
        effective_reserve_bytes=effective,
        measured_nonreclaimable_bytes=current_measured,
        measured_hwm_bytes=hwm_bytes,
        pending_bytes=max(effective - current_measured, 0),
        decayed=decayed,
        unmeasured=False,
        burst_released_bytes=(
            max(burst_baseline - current_measured, 0) - max(effective - current_measured, 0)
            if burst_decayed else 0
        ),
        burst_decayed=burst_decayed,
        warm=warm,
    )


def _attributed_slots(
    state: Mapping[str, Any], workers: tuple[Mapping[str, Any], ...], slots: SlotQueueProbe, pool_dir: Path,
) -> int:
    """A ticket label alone cannot prove that the claimed slots grew this scope."""
    task = state.get("task_id")
    unit = state.get("launch_unit")
    if (not isinstance(task, str) or task == "unknown" or not _worker_hwm_key(state)
            or sum(w.get("task_id") == task for w in workers) != 1):
        return 0
    if slots.locked is None:
        counts = [h.get("slots") for h in slots.holders if h.get("task_id") == task]
        if len(counts) == 1 and type(count := counts[0]) is int and 0 < count <= (slots.pool_size or 0):
            return count
        return 0
    claim = slots.claims.get(task)
    if (not claim or not isinstance(unit, str) or not _SCOPE_UNIT_RE.fullmatch(unit)
            or sum(w.get("launch_unit") == unit for w in workers) != 1):
        return 0
    try:
        pids = (pool_dir / SLICE_UNIT / f"{unit}.scope" / "cgroup.procs").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return 0
    return claim[1] if str(claim[0]) in pids.splitlines() else 0


def summarize_pool_pending(
    workers: Iterable[Mapping[str, Any]],
    limits: Thresholds,
    pool_dir: Path,
    *,
    now: datetime | None = None,
    tasks_dir: Path | None = None,
    record_hwm: bool = False,
    slots: SlotQueueProbe | None = None,
) -> PoolPendingSummary:
    """Summarize calibrated reserves and real-use burst pending bytes across all live workers (#2121, #2960).

    Unmeasured workers (pre-launch admission holds and unreadable scopes) and cold/fail-closed
    measured workers (still within ``worker_mem_warmup_s``, missing/corrupt HWM or timestamp, or
    write workers without a readable test-slot pool) keep their full cold pending reserve so
    rapid cold starts and unreadable telemetry still fail closed. For already-warm measured
    workers (``entry.warm``) whose real non-cache RSS is already in ``lu.slice``, their combined
    unused warm reserves plus any idle shared test-burst pool are bounded by
    ``limits.pool_burst_margin_gib`` (default ``0.0`` GiB, so warm-worker reserves and the idle
    shared test-burst pool are charged at measured use rather than held in advance; a positive
    operator override caps speculative padding at that margin). Actively locked lock-census test
    slots (``slots.locked > 0``) remain charged in full minus verified-holder credit so dispatch
    admission stays consistent with ``admission_memory``.
    """
    clock = now or datetime.now(UTC)
    worker_list = tuple(workers)
    burst_accounting = slots is not None and slots.burst_accounting
    holders = slots.holder_task_ids if burst_accounting and slots is not None else frozenset()
    measured_by_index: dict[int, int] = {}
    for idx, state in enumerate(worker_list):
        sample = worker_nonreclaimable_bytes(state, pool_dir)
        if sample is not None:
            measured_by_index[idx] = sample
    classes = [worker_state_reserve_class(state, limits)[0] for state in worker_list]
    in_burst = [
        _reserve_class_write(reserve_class) and str(state.get("task_id")) in (holders or frozenset())
        for state, reserve_class in zip(worker_list, classes, strict=True)
    ]
    attributed = [
        _attributed_slots(state, worker_list, slots, pool_dir) if slots and in_burst[idx] else 0
        for idx, state in enumerate(worker_list)
    ]
    # Keep recent write samples while burst accounting is unknown, but do not add new samples.
    tracked_index = [
        idx for idx, reserve_class in enumerate(classes)
        if _reserve_class_decayable(reserve_class, burst_accounting=True)
    ]
    decayable_workers = tuple(worker_list[idx] for idx in tracked_index)
    # A write worker's sample during its test burst, or with bursts unattributed, never enters its recent peak.
    decayable_measured = {
        new_idx: measured_by_index[orig_idx]
        for new_idx, orig_idx in enumerate(tracked_index)
        if orig_idx in measured_by_index
        and not in_burst[orig_idx]
        and (burst_accounting or not _reserve_class_write(classes[orig_idx]))
    }
    hwm_by_key = _load_and_update_pool_hwm(
        tasks_dir, decayable_workers, decayable_measured, now=clock, write=record_hwm,
        peak_window_s=limits.worker_mem_peak_window_s,
    )
    if record_hwm and tasks_dir is not None:
        samples = {}
        for idx, sample in measured_by_index.items():
            state = worker_list[idx]
            key = _worker_hwm_key(state)
            if classes[idx] == "default" or key is None:
                continue
            samples[key] = (classes[idx], sample)
            steady = (hwm_by_key or {}).get(key)
            count = attributed[idx]
            if count and steady is not None and (sample > steady or (slots and slots.locked is not None)):
                samples[f"slot/{key}"] = (_TEST_SLOT_PEAK, (max(0, sample - steady) + count - 1) // count)
        active_slots = None
        if burst_accounting and slots and (slots.locked == 0 or slots.claims):
            active_slots = {
                _peak_digest(f"slot/{key}") for idx, state in enumerate(worker_list)
                if in_burst[idx] and (key := _worker_hwm_key(state)) is not None
            }
        _record_class_peaks(tasks_dir, samples, now=clock, window_days=limits.class_peak_window_days,
                            active_slots=active_slots)
    entries = tuple(
        account_live_worker(
            state,
            limits,
            pool_dir,
            now=clock,
            measured=measured_by_index.get(idx),
            measured_provided=True,
            hwm_by_key=hwm_by_key,
            burst_accounting=burst_accounting,
            in_test_burst=in_burst[idx],
        )
        for idx, state in enumerate(worker_list)
    )
    burst_writes = [entry for entry in entries if entry.burst_decayed and _reserve_class_write(entry.reserve_class)]
    baselines = dict(limits.worker_burst_baselines)
    ceilings = dict(limits.burst_credit_ceilings)
    cold_pending = sum(entry.pending_bytes for entry in entries if entry.unmeasured or not entry.warm)
    warm_pending = sum(entry.pending_bytes for entry in entries if not entry.unmeasured and entry.warm)
    max_burst_margin = int(limits.pool_burst_margin_gib * _GIB)
    locked_burst = 0
    idle_burst = 0
    charge = 0
    if slots is not None and slots.locked is not None and slots.pool_size is not None:
        # Never lower the price while locks survive, even if the calibration changes or a ticket vanishes.
        charge = max(math.ceil(limits.test_slot_mem_gib * _GIB), slots.held_charge)
        resident = min(slots.pool_size, admission_memory.RESIDENT)
        gross = max(resident, slots.locked) * charge
        credit = sum(
            min(count * charge, max((entry.measured_nonreclaimable_bytes or 0) - entry.effective_reserve_bytes, 0))
            for count, entry in zip(attributed, entries, strict=True)
            if count and entry.burst_decayed
            and entry.effective_reserve_bytes < ceilings.get(
                entry.reserve_class,
                max(baselines.get(entry.reserve_class, entry.initial_reserve_bytes), entry.initial_reserve_bytes),
            )
        )
        applied_credit = min(credit, slots.locked * charge)
        locked_burst = max(slots.locked * charge - applied_credit, 0)
        idle_burst = max((gross - applied_credit) - locked_burst, 0)
    elif burst_accounting and slots is not None and slots.pool_size is not None:
        released = sum(entry.burst_released_bytes for entry in burst_writes)
        bursting = sum(
            max((entry.measured_nonreclaimable_bytes or 0) - entry.effective_reserve_bytes, 0)
            for entry in burst_writes
            if entry.effective_reserve_bytes < ceilings.get(
                entry.reserve_class,
                max(baselines.get(entry.reserve_class, entry.initial_reserve_bytes), entry.initial_reserve_bytes),
            )
        )
        budget = int(slots.pool_size * limits.test_slot_mem_gib * _GIB)
        idle_burst = min(max(budget - bursting, 0), released)
    bounded_warm_pending = min(warm_pending, max_burst_margin)
    bounded_idle_burst = min(idle_burst, max_burst_margin - bounded_warm_pending)
    burst_pool = locked_burst + bounded_idle_burst
    return PoolPendingSummary(
        pending_bytes=cold_pending + bounded_warm_pending + burst_pool,
        measured_nonreclaimable_bytes=sum(
            entry.measured_nonreclaimable_bytes for entry in entries if entry.measured_nonreclaimable_bytes is not None
        ),
        unmeasured_workers=sum(1 for entry in entries if entry.unmeasured),
        decayed_workers=sum(1 for entry in entries if entry.decayed),
        workers=entries,
        burst_pool_bytes=burst_pool,
        decayed_write_workers=len(burst_writes),
        slot_charge=charge,
    )


def pool_pending_bytes(
    workers: Iterable[Mapping[str, Any]],
    reserve_bytes: int | Thresholds,
    pool_dir: Path,
    *,
    now: datetime | None = None,
) -> int:
    """The reserve each live worker has not used yet: unmeasured workers count a full reserve."""
    if isinstance(reserve_bytes, Thresholds):
        return summarize_pool_pending(workers, reserve_bytes, pool_dir, now=now).pending_bytes
    return sum(
        max(reserve_bytes - (worker_nonreclaimable_bytes(state, pool_dir) or 0), 0) for state in workers
    )


def skip_host_slots() -> bool:
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("LU_TEST_DISPATCH_HEALTHY_HOST") == "1"
        and not os.environ.get(test_slots.DIR_ENV)
    )


def probe_test_slots() -> SlotQueueProbe:
    """Runs waiting in the host test-slot queue (#10662). The seam slot-queue tests replace.

    Under pytest with the healthy-host fixture, the host's pool is not read unless
    ``LU_TEST_SLOTS_DIR`` points the test at a private pool.
    """
    if skip_host_slots():
        return SlotQueueProbe(skipped=TEST_HOST_POOL_SKIP)
    report = test_slots.status()
    error = report["error"]
    if error:
        return SlotQueueProbe(skipped=f"{error['reason']}: {error['detail']}")  # type: ignore[index]
    holders = report["holders"]
    size = int(report["pool_size"])  # type: ignore[call-overload]
    locked = None
    claims = {}
    held_charge = 0
    try:
        pool = test_slots.pool_dir()
        if not report["enabled"] and not admission_memory.published(pool):
            return SlotQueueProbe(skipped="pool disabled")
        if admission_memory.managed(pool, os.environ):
            indices = test_slots.locked_slots(pool, size)
            # A census alone says nothing about an old caller's *next* claim.
            # None preserves the shipped full-pool formula, including its credit cap.
            value = admission_memory.current(pool, pool_headroom.default_pool_cgroup(), size)
            if value is not None:
                locked = len(indices)
                if locked:
                    claims = test_slots.verified_claims(pool, indices)
                    held_charge = value.charge
    except (OSError, test_slots.SlotError, ValueError):
        return SlotQueueProbe(skipped="test memory authority unavailable", memory_error=True)
    return SlotQueueProbe(
        depth=int(report["queue_depth"]), pool_size=int(report["pool_size"]),  # type: ignore[call-overload]
        holders=tuple(holders[:admission_shadow.MAX_ATTRIBUTED]),  # type: ignore[index, arg-type]
        queued=tuple(report["queue"][:admission_shadow.MAX_ATTRIBUTED]),  # type: ignore[index, arg-type]
        holder_task_ids=_holder_task_ids(holders),
        locked=locked, held_charge=held_charge, claims=claims,
    )


def _holder_task_ids(holders: object) -> frozenset[str] | None:
    """Every slot holder's task id; ``None`` when the list is malformed. ``unknown`` labels attribute no worker."""
    if not isinstance(holders, list):
        return None
    ids: set[str] = set()
    for holder in holders:
        if not isinstance(holder, Mapping) or not isinstance(task_id := holder.get("task_id"), str):
            return None
        ids.add(task_id)
    return frozenset(ids)


def primary_checkout() -> Path:
    """The primary checkout that owns ``.worktrees/``, also from a linked worktree."""
    from lu_machinery.common.repo_root import main_checkout_root, product_root

    return main_checkout_root(product_root())


def worktrees_disk_path() -> Path:
    """``.worktrees/`` of the primary checkout, or the checkout when it does not exist yet."""
    root = primary_checkout()
    worktrees = root / ".worktrees"
    return worktrees if worktrees.is_dir() else root


# An absolute or home-relative path inside free text: ``/a/b``, ``~/a``,
# ``~user/a``. A slash after a word character (``origin/main``, ``3/4``) is
# not a path start.
_PATH_IN_TEXT = re.compile(r"(?<![\w.\-/~])(?:~[\w.\-]*)?/[^\s'\"(),;\[\]<>]+")
# A word holding percent escapes (``%2Fhome%2Fx``, ``file%3A%2F%2F%2Fx``).
_PERCENT_ENCODED_WORD = re.compile(r"[^\s'\"(),;\[\]<>]*%[0-9A-Fa-f]{2}[^\s'\"(),;\[\]<>]*")
# Decoding rounds for nested escapes (``%252F`` is ``%2F`` is ``/``).
_PERCENT_DECODE_ROUNDS = 3
REDACTED_PATH = "<path>"


def _redact_encoded_word(match: re.Match[str]) -> str:
    word = decoded = match.group(0)
    for _ in range(_PERCENT_DECODE_ROUNDS):
        decoded, previous = urllib.parse.unquote(decoded), decoded
        if decoded == previous:
            break
    return REDACTED_PATH if _PATH_IN_TEXT.search(decoded) else word


def redact_paths(text: str) -> str:
    """``text`` with absolute and home paths replaced by :data:`REDACTED_PATH`.

    Probe and alert details are printed, kept in task records and
    published to Fleet Comms; host paths must not reach any of them. A word
    whose percent-decoded form holds a path is replaced whole, so an
    URL-encoded path is redacted too.
    """
    return _PATH_IN_TEXT.sub(REDACTED_PATH, _PERCENT_ENCODED_WORD.sub(_redact_encoded_word, text))


def read_disk(path: Path, usage: Callable[[Path], Any] = shutil.disk_usage) -> DiskProbe:
    """``usage(path)`` as a :class:`DiskProbe`; a failure is ``skipped`` with its reason."""
    try:
        result = usage(path)
        used, free = int(result.used), int(result.free)
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        return DiskProbe(skipped=redact_paths(f"disk usage unreadable: {type(exc).__name__}: {exc}"))
    if used < 0 or free < 0 or used + free <= 0:
        return DiskProbe(skipped=f"disk usage invalid: used={used} free={free}")
    return DiskProbe(used_bytes=used, free_bytes=free)


def probe_disk() -> DiskProbe:
    """Usage of the filesystem holding ``.worktrees/``. The seam disk tests replace.

    Under pytest with the healthy-host fixture, the host's disk is not read.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("LU_TEST_DISPATCH_HEALTHY_HOST") == "1":
        return DiskProbe(skipped=TEST_HOST_POOL_SKIP)
    try:
        path = worktrees_disk_path()
    except OSError as exc:
        return DiskProbe(skipped=redact_paths(f"worktrees path unresolved: {exc}"))
    return read_disk(path)


def _finite_time(state: Mapping[str, Any], key: str) -> float | None:
    """``state[key]`` as epoch seconds; ``None`` when absent. Raises ``ValueError`` when malformed."""
    if key not in state:
        return None
    value = state[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{key} is not a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{key} is out of range") from None
    if not math.isfinite(number):
        raise ValueError(f"{key} is not finite")
    return number


def post_disk_alert(body: str, idempotency_key: str) -> None:
    """Publish one alert to the epics Fleet Comms channel. The seam alert tests replace.

    Raises ``RuntimeError`` naming the cause when the publish fails. Under
    pytest with the healthy-host fixture nothing is published.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("LU_TEST_DISPATCH_HEALTHY_HOST") == "1":
        raise RuntimeError("test host: alerts are not published")

    from lu_machinery.common.repo_root import state_root

    root = state_root()
    # -I: the state-root cwd must not shadow the installed release. Output is captured after exit.
    command = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.fleet_comms",
        "channel",
        "publish",
        DISK_ALERT_CHANNEL,
        "-",
        "--sender",
        DISK_ALERT_SENDER,
        "--source",
        DISK_ALERT_SENDER,
        "--kind",
        "report",
        "--idempotency-key",
        idempotency_key,
    ]
    try:
        result = subprocess.run(
            command,
            input=body,
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=DISK_ALERT_PUBLISH_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"fleet_comms publish could not run: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(f"fleet_comms publish exited {result.returncode}: {detail[-1] if detail else 'no output'}")


def _read_alert_state(descriptor: int) -> dict[str, Any]:
    os.lseek(descriptor, 0, os.SEEK_SET)
    raw = b""
    while chunk := os.read(descriptor, 65536):
        raw += chunk
    try:
        state = json_depth.loads(raw, max_depth=512) if raw.strip() else {}
    except ValueError:
        # An unreadable record must not silence alerts: treat it as none.
        return {}
    return state if isinstance(state, dict) else {}


def _write_alert_state(descriptor: int, state: Mapping[str, Any]) -> None:
    data = (json.dumps(dict(state), sort_keys=True) + "\n").encode()
    os.ftruncate(descriptor, 0)
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.write(descriptor, data)


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def maybe_alert_disk(
    tasks_dir: Path,
    check: DiskCheck,
    limits: Thresholds,
    *,
    refused: bool,
    now: float | None = None,
    publish: Callable[[str, str], None] | None = None,
) -> str:
    """Post one epics alert per ``limits.disk_alert_interval_s``; return what happened.

    The state file is locked without waiting: a concurrent admission that holds
    it is already alerting. A failed post is logged and retried after
    ``limits.disk_alert_retry_s``. A malformed ``posted_at`` or ``failed_at``
    counts as a failed post. A time dated in the future (the clock stepped
    back) counts as now and is stored so, so the window cannot reopen early.
    Nothing here raises.
    """
    clock = time.time() if now is None else now
    send = publish or post_disk_alert
    used = check.probe.used_percent
    free = check.probe.free_gib
    alert_interval_s = limits.disk_alert_interval_s
    alert_retry_s = limits.disk_alert_retry_s
    try:
        tasks_dir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(tasks_dir / DISK_ALERT_STATE_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        _logger.warning("dispatch admission: disk alert state unavailable: %s", exc)
        return redact_paths(f"epics alert not sent: state unavailable ({exc})")
    locked = False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "epics alert in progress in another admission"
        locked = True
        state = _read_alert_state(descriptor)
        try:
            posted = _finite_time(state, "posted_at")
            failed = _finite_time(state, "failed_at")
        except ValueError as exc:
            _logger.warning("dispatch admission: disk alert state malformed: %s", exc)
            _write_alert_state(descriptor, {"failed_at": clock, "last_error": f"alert state malformed: {exc}"})
            return f"epics alert failed: alert state malformed ({exc}); retry after {alert_retry_s / 60:g} min"
        if posted is not None and posted > clock:
            state, posted = {**state, "posted_at": clock}, clock
            _write_alert_state(descriptor, state)
        if posted is not None and clock - posted < alert_interval_s:
            return f"epics alert already posted at {_iso_utc(posted)}"
        if failed is not None and failed > clock:
            state, failed = {**state, "failed_at": clock}, clock
            _write_alert_state(descriptor, state)
        if failed is not None and clock - failed < alert_retry_s:
            return f"epics alert failed at {_iso_utc(failed)}; retry after {alert_retry_s / 60:g} min"
        verdict = "new write dispatches are REFUSED" if refused else "new write dispatches are still admitted"
        lines = [
            f"[dispatch-admission] disk {used:.1f}% used, {free:.1f} GiB free on the .worktrees filesystem "
            f"at {_iso_utc(clock)} (alert at {limits.disk_alert_used_percent:g}%, "
            f"refuse at {limits.disk_refuse_used_percent:g}%); {verdict}.",
        ]
        lines.append(
            "Act: remove settled dispatch worktrees with "
            f"`python -m {_PACKAGE}.worktree_claims remove` and clear other disk use. "
            f"Next alert no sooner than {alert_interval_s / 3600:g} h from now."
        )
        try:
            send("\n".join(lines) + "\n", f"dispatch-admission-disk:{_iso_utc(clock)}")
        except Exception as exc:  # an alert failure never blocks admission
            error = redact_paths(str(exc))
            _logger.warning("dispatch admission: disk alert to %s failed: %s", DISK_ALERT_CHANNEL, error)
            _write_alert_state(descriptor, {**state, "failed_at": clock, "last_error": error[:300]})
            return f"epics alert failed: {error}"
        _write_alert_state(descriptor, {"posted_at": clock, "used_percent": round(used or 0.0, 2)})
        return "epics alert posted"
    except (OSError, ValueError, OverflowError) as exc:
        _logger.warning("dispatch admission: disk alert state unavailable: %s", exc)
        return redact_paths(f"epics alert not sent: state unavailable ({exc})")
    finally:
        # A duplicated or fork-inherited descriptor can keep the flock alive after close().
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def check_disk(limits: Thresholds) -> tuple[DiskCheck, str | None]:
    """Measure the disk; return the check and any failure.

    Only a disk at or above ``disk_refuse_used_percent`` fails: the check is
    then ``refused``, a hard stop. An unreadable disk passes; the reason is
    logged and shown.
    """
    probe = probe_disk()
    used = probe.used_percent
    if used is None:
        log = _logger.debug if probe.skipped == TEST_HOST_POOL_SKIP else _logger.warning
        log("dispatch admission: disk check skipped: %s", probe.skipped)
        return DiskCheck(probe=probe), None
    check = DiskCheck(probe=probe)
    if used < limits.disk_refuse_used_percent:
        return check, None
    return replace(check, refused=True), (
        f"{probe.text()} on the .worktrees filesystem is at or above the refuse threshold of "
        f"{limits.disk_refuse_used_percent:g}% ({ENV_DISK_REFUSE_USED_PERCENT}={limits.disk_refuse_used_percent:g})"
    )


def process_alive(pid: int) -> bool:
    """Signal-0 probe; a pid owned by another user still counts as alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _parse_pid(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
        return value if value > 0 else None
    return None


def _age_s(started_at: Any, now: datetime) -> float | None:
    if not isinstance(started_at, str) or not started_at:
        return None
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (now - started).total_seconds()


def subscription_meter(
    agent: object, *, model: object = None, claude_account: object = None, codex_account: object = None,
    agy_account: object = None,
) -> str | None:
    """The subscription that pays for this route, including pre-account task records.

    An AGY record without ``agy_account`` (every record of a single-account fleet) is account a's.
    """
    if agent == "claude":
        from lu_machinery.agent_runtime.attempt_boundary import (
            CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
            ClaudeAccountRefused,
            resolve_claude_account_label,
        )

        try:
            label = resolve_claude_account_label(claude_account)
        except ClaudeAccountRefused:
            return None
        return f"claude:{label}" if label in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS else None
    if agent == "codex":
        from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, resolve_codex_account_label

        try:
            label = resolve_codex_account_label(codex_account)
        except CodexAccountRefused:
            return None
        return {"sub": "codex:a", "b-sub": "codex:b"}.get(label)
    if agent in ("agy", "gemini"):
        if agy_account == "b":
            # Account b's own pools (agy_accounts.agy_pool): Claude/GPT models on its Claude/GPT group.
            return "agy:claude_gpt:b" if isinstance(model, str) and model.startswith(("claude-", "gpt-")) else "agy:gemini:b"
        if agy_account not in (None, "a"):
            return None
        return "agy:claude_gpt" if isinstance(model, str) and model.startswith(("claude-", "gpt-")) else "agy:gemini"
    if agent in ("grok", "cursor"):
        return "grok+cursor"
    return None


# Meters whose drain-plan closure also holds read-only dispatches (#2439): while their pool is conserved,
# Grok and Cursor take no fleet work at all. Every other pool's closure holds write-capable dispatches only.
# The bot draws on the same pool, so its reserve (``owner_reserve_pct``) holds the same dispatches (#3980).
READ_ONLY_CONSERVE_METERS = frozenset({"grok+cursor"})


def meter_pool(meter: str) -> str:
    """The Monitor pool (routing-budget ``pools`` key) a subscription meter draws.

    Grok and Cursor share one subscription: its meter is ``grok+cursor`` and its pool ``grok``
    (``subscriptions.POOL_IDS``). Every other meter is named as its pool.
    """
    return "grok" if meter == "grok+cursor" else meter


def _pool_verdict(meter: str, budget: Mapping[str, Any]) -> Mapping[str, Any]:
    return _mapping(_mapping(budget.get("pools")).get(meter_pool(meter)))


def _owner_reserve_reached(meter: str, budget: Mapping[str, Any] | None, now: datetime) -> bool:
    """Whether the shared Grok pool has only the bot's reserve left. No other meter is ever held here (#3980).

    The last reading counts until its own weekly reset, also when it is old: use only grows within a week. No
    reading at all holds nothing. The bot itself never asks.
    """
    from lu_machinery.api import subscriptions
    from lu_machinery.fleet import credit_lane

    if meter not in READ_ONLY_CONSERVE_METERS or not isinstance(budget, Mapping):
        return False
    row = _pool_verdict(meter, budget)
    used, reset = row.get("used_pct_exact"), _age_s(row.get("weekly_resets_at"), now)
    if isinstance(used, bool) or not isinstance(used, (int, float)) or reset is None or reset >= 0:
        return False
    try:
        config: Mapping[str, Any] | None = subscriptions.read_pace_config()
    except subscriptions.PaceConfigError:
        config = _packaged_pace_config()
    model = _mapping(_mapping((config or {}).get("subscription_pools")).get(meter_pool(meter)))
    return credit_lane.reserve_held(100.0 - used, model.get("owner_reserve_pct"))


def _packaged_pace_config() -> Mapping[str, Any] | None:
    import yaml

    from lu_machinery.api import subscriptions

    try:
        raw = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
        return subscriptions.parse_pace_config(raw)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, subscriptions.PaceConfigError):
        return None


def _configured_spend_down(meter: str) -> bool:
    """Whether ``meter``'s pool has ``spend_down: true`` in the validated local pace config (#3009).

    Reads :func:`subscriptions.read_pace_config` so an unavailable, malformed, or partial
    routing-budget snapshot still fails closed for ``spend_down`` pools. If a runtime override
    is unreadable or invalid, falls back to the packaged pace file so configured ``spend_down``
    pools stay fail-closed without affecting non-``spend_down`` pools.
    """
    from lu_machinery.api import subscriptions

    pool_id = meter_pool(meter)
    try:
        config: Mapping[str, Any] | None = subscriptions.read_pace_config()
    except subscriptions.PaceConfigError:
        config = _packaged_pace_config()
    if not isinstance(config, Mapping):
        return False
    models = config.get("subscription_pools")
    if not isinstance(models, Mapping):
        return False
    model = models.get(pool_id)
    return isinstance(model, Mapping) and model.get("spend_down") is True


def _meter_record(state: Mapping[str, Any]) -> str | None:
    return subscription_meter(
        state.get("agent"), model=state.get("model"),
        claude_account=state.get("claude_account"), codex_account=state.get("codex_account"),
        agy_account=state.get("agy_account"),
    )


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _left_percent(window: Mapping[str, Any]) -> float | int | None:
    value: object = window.get("left_pct")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value <= 100 else None


def _safe_reason_token(raw: object, default: str) -> str:
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if _SAFE_REASON_TOKEN_RE.fullmatch(candidate):
            return candidate
    return default


def _usable_remaining_pct(record: Mapping[str, Any]) -> float | None:
    from lu_machinery.fleet import credit_lane

    remaining = credit_lane.plan_remaining_pct(record)
    if remaining is None or not 0 <= remaining <= 100:
        return None
    return remaining


def _probe_telemetry(
    record: Mapping[str, Any],
    max_age_s: float,
    *,
    stale_reason: str = "probe_stale",
    missing_reason: str = "probe_unavailable",
) -> str:
    from lu_machinery.fleet import credit_lane

    state, _ = credit_lane.probe_freshness(record, max_age_s)
    if state == credit_lane.FRESH:
        return "fresh"
    native = _mapping(record.get("codexbar"))
    freshness = record.get("freshness", native.get("freshness"))
    flagged = native.get("stale") is True or record.get("stale") is True
    if state == credit_lane.STALE:
        if flagged or (isinstance(freshness, str) and freshness.startswith("stale")):
            return f"stale:{stale_reason}"
        return "stale:probe_age_exceeded"
    if freshness != "fresh":
        if freshness is None and missing_reason == "probe_unavailable":
            return "unavailable:freshness_missing"
        return f"unavailable:{missing_reason}"
    raw_age = record.get("age_s", native.get("age_s"))
    return "unavailable:age_missing" if raw_age is None else "unavailable:age_invalid"


def _scalar_str(mapping: Mapping[str, Any], key: str) -> tuple[str | None, bool]:
    if key not in mapping or mapping[key] is None:
        return None, True
    value = mapping[key]
    return (value, True) if isinstance(value, str) else (None, False)


def _scalar_bool(mapping: Mapping[str, Any], key: str) -> tuple[bool | None, bool]:
    if key not in mapping or mapping[key] is None:
        return None, True
    value = mapping[key]
    return (value, True) if isinstance(value, bool) else (None, False)


def _project_route_record(raw: object) -> tuple[dict[str, Any] | None, bool]:
    """Validate and project only bounded fields admission reads, without deep-copying untrusted subtrees."""
    if raw is None:
        return {}, True
    if not isinstance(raw, Mapping):
        return None, False
    out: dict[str, Any] = {}
    for key in ("status", "status_source", "freshness", "login_state", "probe_state"):
        val, ok = _scalar_str(raw, key)
        if not ok:
            return None, False
        if key in raw:
            out[key] = val
    for key in ("stale", "eligible"):
        bval, ok = _scalar_bool(raw, key)
        if not ok:
            return None, False
        if key in raw:
            out[key] = bval
    for key in ("age_s", "remaining_pct"):
        if key in raw:
            out[key] = raw[key]
    if "health" in raw and raw["health"] is not None:
        health = raw["health"]
        if not isinstance(health, Mapping):
            return None, False
        healthy, ok = _scalar_bool(health, "healthy")
        if not ok:
            return None, False
        if "healthy" in health:
            out["health"] = {"healthy": healthy}
    if "codexbar" in raw and raw["codexbar"] is not None:
        cb = raw["codexbar"]
        if not isinstance(cb, Mapping):
            return None, False
        cb_out: dict[str, Any] = {}
        for key in ("freshness", "login_state", "probe_state"):
            val, ok = _scalar_str(cb, key)
            if not ok:
                return None, False
            if key in cb:
                cb_out[key] = val
        cb_stale, ok = _scalar_bool(cb, "stale")
        if not ok:
            return None, False
        if "stale" in cb:
            cb_out["stale"] = cb_stale
        for key in ("age_s", "weekly_remaining_pct", "primary_remaining_pct", "secondary_remaining_pct"):
            if key in cb:
                cb_out[key] = cb[key]
        if isinstance(cb.get("provider_windows"), Mapping) and isinstance(cb["provider_windows"].get("auto"), Mapping):
            cb_out["provider_windows"] = {"auto": {"remaining_pct": cb["provider_windows"]["auto"].get("remaining_pct")}}
        if isinstance(cb.get("claude_gpt_windows"), Mapping):
            cg = cb["claude_gpt_windows"]
            cb_out["claude_gpt_windows"] = {
                win: {"remaining_pct": _mapping(cg.get(win)).get("remaining_pct")}
                for win in ("five_hour", "weekly")
                if isinstance(cg.get(win), Mapping)
            }
        out["codexbar"] = cb_out
    if isinstance(raw.get("provider_windows"), Mapping) and isinstance(raw["provider_windows"].get("auto"), Mapping):
        out["provider_windows"] = {"auto": {"remaining_pct": raw["provider_windows"]["auto"].get("remaining_pct")}}
    if isinstance(raw.get("claude_gpt_windows"), Mapping):
        cg = raw["claude_gpt_windows"]
        out["claude_gpt_windows"] = {
            win: {"remaining_pct": _mapping(cg.get(win)).get("remaining_pct")}
            for win in ("five_hour", "weekly")
            if isinstance(cg.get(win), Mapping)
        }
    if "runtime" in raw and raw["runtime"] is not None:
        rt = raw["runtime"]
        if not isinstance(rt, Mapping):
            return None, False
        rt_out: dict[str, Any] = {}
        for key in ("headroom_blocked", "rate_limited", "last_rate_limited_at"):
            if key in rt:
                rt_out[key] = rt[key]
        if "models_rate_limited" in rt:
            models = rt["models_rate_limited"]
            rt_out["models_rate_limited"] = list(models) if isinstance(models, list) else models
        out["runtime"] = rt_out
    return out, True


def _snapshot_authorization_withdrawn(budget: Mapping[str, Any]) -> bool:
    """True when Monitor's serve-time aggregate staleness withdrawal rewrote lane eligible/status fields."""
    diagnostics = _mapping(budget.get("diagnostics"))
    if diagnostics.get("stale") is not True:
        return False
    data_age = diagnostics.get("data_age_s")
    if isinstance(data_age, bool) or not isinstance(data_age, (int, float)) or not math.isfinite(data_age):
        return False
    threshold = diagnostics.get("stale_threshold_s", 900.0)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
        threshold = 900.0
    if data_age <= threshold:
        return False
    rec = _mapping(budget.get("recommendation"))
    if rec.get("primary_agent_for_code") is not None:
        return False
    ranked = budget.get("ranked_by_headroom")
    return not (isinstance(ranked, list) and ranked)


def _strip_withdrawn_eligible(record: Mapping[str, Any], *, withdrawn: bool) -> Mapping[str, Any]:
    """Ignore an aggregate-withdrawn ``eligible=False`` only when the route's own health proves it was healthy."""
    if not withdrawn or record.get("eligible") is not False:
        return record
    if _mapping(record.get("health")).get("healthy") is not True:
        return record
    return {k: v for k, v in record.items() if k != "eligible"}


def _meter_observation(
    meter: str, budget: Mapping[str, Any], *, grok_fallback_max_age: float | None = None,
) -> tuple[Mapping[str, Any], tuple[Mapping[str, Any], ...]]:
    """Use account or group quota data. Runtime blocks remain attributed to their route."""
    agents = _mapping(budget.get("agents"))
    if meter.startswith("claude:"):
        row = _mapping(_mapping(budget.get("claude_accounts")).get(meter))
        weekly_left = _left_percent(_mapping(row.get("weekly")))
        record: Mapping[str, Any] = {
            "remaining_pct": weekly_left,
            "freshness": "fresh" if row.get("status") == "ok" and row.get("stale") is False else "unavailable",
            "stale": row.get("stale") is True or row.get("status") == "stale",
            "age_s": row.get("age_s"),
            # The CTO reserve is judged on the weekly reading alone (credit_lane.weekly_remaining_pct).
            "codexbar": {
                "weekly_remaining_pct": weekly_left,
                "primary_remaining_pct": _left_percent(_mapping(row.get("session5h"))),
            },
        }
        # The aggregate Claude runtime row has no account attribution.
        return record, (row,)
    if meter.startswith("codex:"):
        record = _mapping(_mapping(budget.get("codex_accounts")).get(meter))
        # The legacy top-level Codex row represents only account a.
        if not record and meter == "codex:a":
            record = _mapping(agents.get("codex"))
        return record, (record,)
    if meter == "grok+cursor":
        from lu_machinery.fleet import credit_lane

        grok_proj, grok_ok = _project_route_record(agents.get("grok"))
        cursor_proj, cursor_ok = _project_route_record(agents.get("cursor"))
        withdrawn = _snapshot_authorization_withdrawn(budget)
        grok_check = _strip_withdrawn_eligible(grok_proj or {}, withdrawn=withdrawn)
        cursor_check = _strip_withdrawn_eligible(cursor_proj or {}, withdrawn=withdrawn)
        verified = credit_lane.grok_cursor_bindings_verified(grok_check, cursor_check)
        # A Grok launch can use its own verified reading when Cursor's row cannot attest the shared allowance.
        if (
            grok_fallback_max_age is not None
            and (
                not verified
                or _probe_telemetry(cursor_check, grok_fallback_max_age) != "fresh"
                or _usable_remaining_pct(cursor_check) is None
            )
            and credit_lane.health_fact(grok_check)[0] == credit_lane.HEALTHY
            and credit_lane.shared_meter_binding_verified(grok_check)
            and _probe_telemetry(grok_check, grok_fallback_max_age) == "fresh"
            and _usable_remaining_pct(grok_check) is not None
        ):
            return grok_check, (grok_check,)
        if not grok_ok or not cursor_ok or grok_proj is None or cursor_proj is None:
            return {"_malformed": True}, (_mapping(agents.get("grok")), _mapping(agents.get("cursor")))
        record = credit_lane.merge_grok_cursor_record(grok_check, cursor_check) if verified else {}
        return record, (grok_proj, cursor_proj)
    if meter in ("agy:gemini:b", "agy:claude_gpt:b"):
        # Account b's own rows; while the fleet has one AGY account they are absent and the meter is missing.
        record = _mapping(_mapping(budget.get("agy_accounts")).get(meter))
        return record, (record,)
    gemini = _mapping(agents.get("gemini"))
    if meter == "agy:claude_gpt":
        groups = _mapping(gemini.get("claude_gpt_windows")) or _mapping(
            _mapping(gemini.get("codexbar")).get("claude_gpt_windows")
        )
        primary, secondary = _mapping(groups.get("five_hour")), _mapping(groups.get("weekly"))
        native = _mapping(gemini.get("codexbar"))
        freshness = gemini.get("freshness") if gemini.get("freshness") is not None else native.get("freshness")
        age_s = gemini.get("age_s") if gemini.get("age_s") is not None else native.get("age_s")
        return {
            "freshness": freshness,
            "age_s": age_s,
            "stale": gemini.get("stale") is True or native.get("stale") is True,
            "codexbar": {
                "primary_remaining_pct": primary.get("remaining_pct"),
                "secondary_remaining_pct": secondary.get("remaining_pct"),
            },
        }, (gemini,)
    return gemini, (gemini,)


def _meter_rate_limited(record: Mapping[str, Any], meter: str, now: datetime) -> bool:
    from lu_machinery.agent_runtime.usage import LANE_RUNTIME_WINDOW_S

    runtime = _mapping(record.get("runtime"))
    count = runtime.get("rate_limited")
    flagged = (
        record.get("status") == "rate_limited"
        or runtime.get("headroom_blocked") is True
        or (type(count) is int and count > 0)
    )
    if not flagged:
        return False
    event_age = _age_s(runtime.get("last_rate_limited_at"), now)
    if event_age is None or not 0 <= event_age < LANE_RUNTIME_WINDOW_S:
        return False
    if not meter.startswith("agy:"):
        return True
    # Monitor publishes one latest timestamp and one model set for the whole AGY window;
    # veto an AGY group only when every rate-limited model in that summary belongs to it.
    models = runtime.get("models_rate_limited")
    if not isinstance(models, list) or not models or not all(isinstance(model, str) for model in models):
        return False
    return {subscription_meter("agy", model=model) for model in models} == {meter}


def _meter_defer(
    meter: str,
    budget: Mapping[str, Any] | None,
    now: datetime,
    *,
    budget_error: str | None = None,
    agent: str | None = None,
    model: str | None = None,
) -> tuple[str, MeterDefer | None]:
    """The meter's telemetry and why a new dispatch on it waits, or None.

    A pool its bound drain plan closes (``conserve``, #2216) waits whatever its reading
    says, readable or not: the closure is a plan setting. Running tasks are not affected.
    """
    from lu_machinery.fleet import credit_lane

    telemetry, defer = _meter_reading(meter, budget, now, budget_error=budget_error, agent=agent, model=model)
    pool = _pool_verdict(meter, budget) if isinstance(budget, Mapping) else {}
    if credit_lane.plan_closed({"pool_pace": pool}):
        return telemetry, MeterDefer.CONSERVE
    if _owner_reserve_reached(meter, budget, now):
        return telemetry, MeterDefer.OWNER_RESERVE
    return telemetry, defer


def _meter_reading(
    meter: str,
    budget: Mapping[str, Any] | None,
    now: datetime,
    *,
    budget_error: str | None = None,
    agent: str | None = None,
    model: str | None = None,
) -> tuple[str, MeterDefer | None]:
    from lu_machinery.fleet import credit_lane

    if budget is None:
        defer = MeterDefer.CREDITS_UNREADABLE if _configured_spend_down(meter) else None
        return f"unavailable:{_safe_reason_token(budget_error, 'no_budget')}", defer
    if not isinstance(budget, Mapping):
        defer = MeterDefer.CREDITS_UNREADABLE if _configured_spend_down(meter) else None
        return "unavailable:invalid_budget", defer
    max_age = credit_lane.probe_max_age_s()
    raw_generated_at = budget.get("generated_at")
    snapshot_age = _age_s(raw_generated_at, now)
    grok_fallback_max_age = None
    if meter == "grok+cursor" and agent == "grok" and snapshot_age is not None and 0 <= snapshot_age < max_age:
        grok_fallback_max_age = max_age - snapshot_age
    record, routes = _meter_observation(meter, budget, grok_fallback_max_age=grok_fallback_max_age)
    runtime_routes = routes
    if meter == "grok+cursor" and len(routes) == 1:
        # A recent Cursor rate limit still applies to the shared meter when Grok supplies its allowance.
        cursor = _mapping(_mapping(budget.get("agents")).get("cursor"))
        runtime_routes = (*routes, cursor)
    pool = _pool_verdict(meter, budget)
    pool_missing = not pool
    raw_spend_down = pool.get("spend_down")
    spend_down = raw_spend_down if isinstance(raw_spend_down, bool) else _configured_spend_down(meter)
    runtime_defer = (
        MeterDefer.RATE_LIMITED if any(_meter_rate_limited(route, meter, now) for route in runtime_routes) else None
    )
    if record.get("_malformed"):
        return "unavailable:invalid_budget", runtime_defer or (MeterDefer.CREDITS_UNREADABLE if spend_down else None)

    def _non_fresh(telemetry_code: str) -> tuple[str, MeterDefer | None]:
        return telemetry_code, runtime_defer or (MeterDefer.CREDITS_UNREADABLE if spend_down else None)

    if meter.startswith("claude:"):
        row = routes[0]
        if not row:
            return _non_fresh("unavailable:meter_missing")
        row_reason = _safe_reason_token(row.get("reason"), "")
        telemetry = _probe_telemetry(
            record,
            max_age,
            stale_reason=row_reason or "probe_stale",
            missing_reason=row_reason or "probe_unavailable",
        )
        if telemetry == "fresh" and row.get("updated") is not None:
            updated_age = _age_s(row.get("updated"), now)
            if updated_age is None or not math.isfinite(updated_age) or updated_age < 0:
                telemetry = "unavailable:updated_invalid"
            elif updated_age >= max_age:
                telemetry = "stale:probe_age_exceeded"
        if telemetry != "fresh":
            return _non_fresh(telemetry)
        remaining = _usable_remaining_pct(record)
        if remaining is None:
            return _non_fresh("unavailable:allowance_missing")
    else:
        if raw_generated_at is None or raw_generated_at == "":
            return _non_fresh("unavailable:snapshot_timestamp_missing")
        if snapshot_age is None or not math.isfinite(snapshot_age) or snapshot_age < 0:
            return _non_fresh("unavailable:snapshot_timestamp_invalid")
        if snapshot_age >= max_age:
            return _non_fresh("stale:snapshot_expired")
        remaining_max_age = max_age - snapshot_age
        if meter == "grok+cursor" and len(routes) == 2:
            grok, cursor = routes
            if not grok and not cursor:
                return _non_fresh("unavailable:meter_missing")
            if not record:
                return _non_fresh("unavailable:binding_unverified")
            comp_states = [_probe_telemetry(component, remaining_max_age) for component in (grok, cursor)]
            for comp_telemetry in comp_states:
                if comp_telemetry.startswith("stale:"):
                    return _non_fresh(comp_telemetry)
            for comp_telemetry in comp_states:
                if comp_telemetry != "fresh":
                    return _non_fresh(comp_telemetry)
            if any(_usable_remaining_pct(component) is None for component in (grok, cursor)):
                return _non_fresh("unavailable:allowance_missing")
        elif meter == "agy:claude_gpt":
            if not routes[0]:
                return _non_fresh("unavailable:meter_missing")
        elif not record:
            return _non_fresh("unavailable:meter_missing")
        telemetry = _probe_telemetry(record, remaining_max_age)
        if telemetry != "fresh":
            return _non_fresh(telemetry)
        remaining = _usable_remaining_pct(record)
        if remaining is None:
            return _non_fresh("unavailable:allowance_missing")

    if runtime_defer is not None:
        return "fresh", runtime_defer
    if spend_down:
        if pool_missing:
            return "fresh", MeterDefer.CREDITS_UNREADABLE
        sd_defer = credit_lane.spend_down_admission_defer(
            meter, record, pool, _mapping(budget.get("diagnostics")), model=model, now=now,
        )
        if sd_defer == "rate_limited":
            return "fresh", MeterDefer.RATE_LIMITED
        if sd_defer == "exhausted":
            return "fresh", MeterDefer.EXHAUSTED
        if sd_defer is not None:
            return "fresh", MeterDefer.CREDITS_UNREADABLE
        return "fresh", None
    status = record.get("status")
    if status in ("exhausted", "pool_exhausted") or remaining == 0:
        if credit_lane.codex_credit_relief(meter, record, _mapping(budget.get("diagnostics")), model=model, now=now):
            return "fresh", None
        return "fresh", MeterDefer.EXHAUSTED
    if meter.startswith("claude:") and credit_lane.cto_reserve_held({**record, "pool_pace": pool}):
        # What is left of this Claude account is the CTO seat's until its reset. This meter's own
        # weekly reading decides, whichever of it and Monitor's pool sample is newer.
        return "fresh", MeterDefer.CTO_RESERVE
    # The producer's near_cap label is advisory. Admission uses the measured allowance.
    if remaining < credit_lane.CODING_ADMISSION_MIN_REMAINING_PCT:
        if credit_lane.codex_credit_relief(meter, record, _mapping(budget.get("diagnostics")), model=model, now=now):
            return "fresh", None
        return "fresh", MeterDefer.NEAR_CAP
    return "fresh", None


def new_admission_hold(run_nonce: str) -> dict[str, Any]:
    """This dispatcher's claim on an admitted slot: run, pid and ``/proc`` start time."""
    from lu_machinery.orchestration.dead_worker_state import capture_worker_identity

    owner = capture_worker_identity(os.getpid(), self_process=True)
    return {
        "run_nonce": run_nonce,
        "owner_pid": owner["pid"],
        "owner_start": owner["start_time"],
        "owner_identity": owner,
        "admitted_at": datetime.now(UTC).isoformat(),
    }


def is_admission_hold_record(record: Mapping[str, Any]) -> bool:
    """True for a pid-less record carrying this run's :data:`ADMISSION_HOLD_KEY`."""
    hold = record.get(ADMISSION_HOLD_KEY)
    return (
        "pid" in record
        and record["pid"] is None
        and isinstance(hold, dict)
        and isinstance(record.get("run_nonce"), str)
        and hold.get("run_nonce") == record.get("run_nonce")
    )


def is_orphaned_admission_hold(record: dict[str, Any]) -> bool:
    """True for an active admission hold whose dispatcher is provably gone.

    Dispatch replaces the hold with its full record before the worker starts;
    a dispatcher that dies first leaves a hold nothing else will finish. A
    record that also carries ``worktree_prep`` is judged by
    :func:`worktree_prep.is_orphaned_prep_record` instead.
    """
    hold = record.get(ADMISSION_HOLD_KEY)
    return (
        record.get("status") in ACTIVE_STATUSES
        and "worktree_prep" not in record
        and is_admission_hold_record(record)
        and worktree_prep.owner_gone(hold)  # type: ignore[arg-type]
    )


def _dispatcher_owner(record: dict[str, Any]) -> dict[str, Any] | None:
    """The dispatcher block a pid-less record names as its owner, if any."""
    prep = record.get("worktree_prep")
    if isinstance(prep, dict):
        return prep
    hold = record.get(ADMISSION_HOLD_KEY)
    return hold if isinstance(hold, dict) else None


def is_unspawned_terminal_record(record: Mapping[str, Any]) -> bool:
    """True for a finished run of a task id that never handed itself to a worker, so the id may be dispatched again.

    That run is an admission hold whose dispatcher died (``crashed``, :data:`ORPHANED_HOLD_REASON`) or a setup
    refusal kept under its own id because its reserved tree may exist (``failed`` with a ``never_started_reason``).
    ``store.create`` is the only writer of ``prompt_file`` and a supervisor starts only after it, so a record
    without one, with no launch evidence or provider time and no orchestrator lease, never ran a worker.
    """
    status = record.get("status")
    if status == "crashed":
        reason_ok = record.get("returncode_reason") == ORPHANED_HOLD_REASON
    elif status == "failed":
        reason_ok = (_is_valid_run_identity(record.get("never_started_reason"))
                     and record.get("requested_task_id") == record.get("task_id"))
    else:
        reason_ok = False
    return (
        reason_ok
        and record.get("schema_version") == 2
        and isinstance(record.get("run_nonce"), str)
        and "pid" in record
        and "prompt_file" not in record
        and ADMISSION_HOLD_KEY not in record
        and "worktree_prep" not in record
        and ORCHESTRATOR_KEY not in record
        and "turn_lease" not in record
        and all(record.get(name) is None for name in (
            *NEVER_STARTED_LAUNCH_FIELDS, "provider_started_at", "first_output_at", "last_output_at"))
    )


def moved_aside_run(seen: Mapping[str, Any]) -> dict[str, Any] | None:
    """How a run a reader saw ended once a same-id relaunch moved its record aside (#2252); None if it cannot have.

    Only a finished run that never spawned (:func:`is_unspawned_terminal_record`) is moved aside, and only once
    an active admission hold is marked crashed with :data:`ORPHANED_HOLD_REASON`, the hold released by that
    terminal write. A finished run seen is that run; a hold seen ended so. A dry run judges a hold the same way.
    """
    if is_unspawned_terminal_record(seen):
        return dict(seen)
    if seen.get("status") not in ACTIVE_STATUSES or not is_admission_hold_record(seen):
        return None
    ended = {key: value for key, value in seen.items() if key != ADMISSION_HOLD_KEY}
    ended.update(status="crashed", returncode_reason=ORPHANED_HOLD_REASON)
    return ended if is_unspawned_terminal_record(ended) else None


def is_orphaned_pidless_record(record: dict[str, Any]) -> bool:
    """True when a pid-less worktree reservation or admission hold has lost its dispatcher."""
    return worktree_prep.is_orphaned_prep_record(record) or is_orphaned_admission_hold(record)


def pidless_spawning_holds_slot(
    state: dict[str, Any], *, now: datetime, task_id: str, pid_alive: Callable[[int], bool] | None = None,
) -> bool:
    """Whether a record without a worker pid holds its slot now: admission's reservation rule.

    The caller has already found the record not orphaned
    (:func:`is_orphaned_pidless_record`; a scan files an orphan as dead), and
    passes that one decision on: the rule never probes the owner a second time.
    Only a ``spawning`` record holds a slot. When it names its dispatcher's pid
    it holds the slot while that dispatcher lives (its recorded identity when
    there is one); otherwise from :data:`PIDLESS_CLOCK_SKEW_S` before its
    ``started_at`` to :data:`PIDLESS_SPAWNING_GRACE_S` after. An unreadable
    ``started_at`` holds none. ``task_id`` names the record in the skew warning.
    """
    if state.get("status") != "spawning":
        return False
    owner = _dispatcher_owner(state)
    owner_pid = _parse_pid(owner.get("owner_pid")) if owner is not None else None
    if owner is not None and owner_pid is not None:
        # Held while the dispatcher lives, however long its worktree add runs. A missing
        # pid is proof it is gone even on a host without /proc, where only the pid can be checked.
        if "owner_identity" in owner:
            from lu_machinery.orchestration.dead_worker_state import worker_liveness

            return worker_liveness({"pid": owner_pid, "worker_identity": owner["owner_identity"]}) is not False
        return (pid_alive or process_alive)(owner_pid)
    age = _age_s(state.get("started_at"), now)
    if age is not None and age < -PIDLESS_CLOCK_SKEW_S:
        _logger.warning(
            "dispatch admission: pidless spawning record %s has started_at %.0f s in the future; not counted",
            task_id,
            -age,
        )
        return False
    return age is not None and age <= PIDLESS_SPAWNING_GRACE_S


@dataclass(frozen=True)
class WorkerScan:
    live_task_ids: tuple[str, ...]
    dead: tuple[tuple[Path, dict[str, Any]], ...]
    live_on_meter: int = 0
    last_meter_launch_age_s: float | None = None
    meter_recently_rate_limited: bool = False
    live_orchestrator_ids: tuple[str, ...] = ()
    # Every local live record of any mode, write workers and orchestrator turns included (#2107).
    live_workers: tuple[Mapping[str, Any], ...] = ()
    placed_write_workers: int = 0


def _is_orchestrator_turn(state: Mapping[str, Any]) -> bool:
    try:
        return orchestrator_stream(state) is not None
    except ValueError:
        return False


def read_regular_task_record_bytes(path: Path) -> bytes:
    """Read ``path`` only after proving it is a regular file without blocking on FIFOs or devices."""
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"non-regular task record {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError(f"non-regular task record {path.name}")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def is_safe_identical_copy(exc: task_record_store.TaskIdentityMismatch) -> bool:
    """Whether ``exc`` is an exact copy of its named regular-file sibling, read without blocking."""
    named = task_record_store.task_record_path(exc.path.parent, exc.record["task_id"])
    if named == exc.path:
        return False
    try:
        raw = read_regular_task_record_bytes(named)
        other = task_record_store.parse_task_record(named, raw)
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(other, dict) and json.dumps(other, sort_keys=True) == json.dumps(exc.record, sort_keys=True)


def scan_record_candidates(directory: Path) -> list[Path]:
    """Enumerate every non-sidecar ``.json`` entry in ``directory`` without filtering out dangling or non-regular files."""
    with os.scandir(directory) as entries:
        names = [
            entry.name
            for entry in entries
            if entry.name.endswith(".json") and not entry.name.endswith(task_record_store._DISPATCHER_SIDECAR_SUFFIXES)
        ]
    names.sort()
    return [directory / name for name in names]


def strict_task_inventory_in(tasks_dir: Path, *, include_archive: bool = True) -> list[dict[str, Any]]:
    """Return every verified task record at once (:func:`iter_strict_task_inventory`)."""
    return list(iter_strict_task_inventory(tasks_dir, include_archive=include_archive))


def iter_strict_task_inventory(
    tasks_dir: Path, *, include_archive: bool = True, not_before: float | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield every verified task record under ``tasks_dir`` (and archive) while holding ``task_archive_lock``.

    With ``not_before``, a file last written before it (``task_record_store.written_before``) is not opened.

    A file ``parse_task_record`` calls foreign (it returns ``None``: a strict JSON object that
    makes no record claim, such as a policy, build or receipt file, or exactly ``[]``) is skipped.
    The parser refuses every other input (text that is not strict JSON, such as bare record
    members or ``NaN``, and any other array or scalar, such as an array holding a record).
    Fails closed on any directory traversal error, unreachable existing archive entry, dangling
    symlink, non-regular ``.json`` candidate (FIFO, socket, device, directory), damaged record claim
    the parser refuses (a broken JSON object, a blank or zero-filled file, an
    invalid schema or identity), record without a valid ``task_id``, or misnamed record that is not
    an exact copy of its named sibling.
    """
    with task_record_store.task_archive_lock(tasks_dir):
        candidates = scan_record_candidates(tasks_dir)
        if include_archive:
            archive_dir = tasks_dir / task_record_store.ARCHIVE_DIR_NAME
            try:
                archive_dir.lstat()
            except FileNotFoundError:
                archive_present = False
            else:
                archive_present = True
            if archive_present:
                candidates.extend(scan_record_candidates(archive_dir))
        for listed in candidates:
            if task_record_store.written_before(listed, not_before):
                continue
            try:
                raw = read_regular_task_record_bytes(listed)
                parsed = task_record_store.parse_task_record(listed, raw)
            except task_record_store.TaskIdentityMismatch as exc:
                if is_safe_identical_copy(exc):
                    continue
                raise ValueError(f"unreadable task record {listed.name}") from None
            except (OSError, ValueError, RecursionError):
                raise ValueError(f"unreadable task record {listed.name}") from None
            if parsed is None:
                continue
            if not _is_valid_run_identity(parsed.get("task_id")):
                raise ValueError(f"unreadable task record {listed.name}")
            yield parsed


def _is_valid_run_identity(value: object) -> bool:
    return isinstance(value, str) and bool(value) and all(ch.isprintable() and not ch.isspace() for ch in value)


NEVER_STARTED_REFUSAL_STATUSES = frozenset({"failed", "rate_limited"})
NEVER_STARTED_LAUNCH_FIELDS = (
    "pid",
    "process_start",
    "provider_pgid",
    "launch_unit",
    "launch_cgroup",
    "launch_mode",
)


def classify_never_started_refusal(record: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Classify whether ``record`` is a verified pre-launch refusal with no launch evidence.

    Returns ``(is_pre_launch_refusal, contradiction_reason)``:
    - ``(False, None)`` when ``never_started_reason`` is absent, or when ``status`` is a refusal
      status (``failed``/``rate_limited``) with a valid ``never_started_reason`` and launch
      evidence present (the supervisor launched before refusing, so it counts toward the cap and
      must still pass process/service/worktree settlement checks).
    - ``(True, None)`` only when ``status`` is in :data:`NEVER_STARTED_REFUSAL_STATUSES`,
      ``never_started_reason`` is a valid run identity, and every field in
      :data:`NEVER_STARTED_LAUNCH_FIELDS` is ``None``.
    - ``(False, reason)`` when ``never_started_reason`` is malformed, or ``status`` is not a
      refusal status (``spawning``, ``running``, non-refusal terminal, or invalid/unknown).
    """
    never_started = record.get("never_started_reason")
    if never_started is None:
        return False, None
    task_id = record.get("task_id")
    if not _is_valid_run_identity(never_started):
        return False, f"malformed never_started_reason on {task_id}"
    status = record.get("status")
    if not isinstance(status, str) or status not in NEVER_STARTED_REFUSAL_STATUSES:
        return False, f"contradictory never_started_reason on {task_id} with status={status!r}"
    if any(record.get(k) is not None for k in NEVER_STARTED_LAUNCH_FIELDS):
        return False, None
    return True, None


ADMISSION_CLASS_KEY = "admission_class"
ADMISSION_CLASS_DEFERRED = "deferred"
ADMISSION_CLASSES = frozenset({ADMISSION_CLASS_DEFERRED})
_TRANSIENT_HOST_LIMITS = frozenset({
    "load",
    "host_memory",
    "memory_pressure",
    "worker_memory_pool",
    "write_workers",
    "test_slots",
    "queue_order",
})
_NON_DEFERRED_ADMISSION_LIMITS = frozenset({"disk", "release_pause", "release_hold", "host_reading"})
_TRANSIENT_PEER_CODES = frozenset({
    "does_not_fit",
    "below_memory_floor",
    "memory_pressure_high",
    "load_above_aim",
    "disk_busy",
    "cpu_busy",
})


def is_transient_admission_deferral(
    *,
    never_started_reason: object,
    refusal_reason: object = None,
    admission: Mapping[str, Any] | None = None,
    detail: str | None = None,
) -> bool:
    """Whether an unqueued pre-launch admission stop is a transient deferral rather than a hard failure (#3325).

    Transient deferrals clear on their own or as live work finishes (subscription cadence, per-meter cap > 0,
    ahead-of-line pacing, allowance pacing, transient host capacity limits without hard/hold limits, transient
    peer-full placement limits, or a busy admission lock). Hard refusals (closed/rate-limited account, cap of zero,
    full disk, release pause or release hold, unreadable host state, quarantined peer, bad config) return False.
    """
    if str(never_started_reason or "") != "admission_capacity":
        return False
    reason_code = str(refusal_reason) if refusal_reason is not None else None
    if reason_code in {
        "disk_pressure",
        "release_paused",
        "admission_config",
        "slot_reservation",
        "turn_child_cap_unknown",
        "turn_lease_unknown",
    }:
        return False
    if reason_code == "admission_lock":
        return True
    if isinstance(admission, Mapping):
        if admission.get("disk_refused") is True or admission.get("release_pause_refused") is True:
            return False
        raw_limits = admission.get("limits_hit")
        limits = [item for item in raw_limits if isinstance(item, str)] if isinstance(raw_limits, list) else []
        if _NON_DEFERRED_ADMISSION_LIMITS.intersection(limits):
            return False
        meter_defer = admission.get("meter_defer")
        meter_paced = meter_defer == MeterDefer.AHEAD_OF_LINE.value or (
            meter_defer in (MeterDefer.CAP.value, MeterDefer.CADENCE.value)
            and admission.get("meter_effective_cap") != 0
        )
        effective_limits = [
            "subscription_pace" if meter_paced and name == "subscription" else name for name in limits
        ]
        if effective_limits == ["subscription_pace"]:
            return True
        if _TRANSIENT_HOST_LIMITS.intersection(effective_limits):
            return True
        pacing = admission.get("pacing")
        if isinstance(pacing, Mapping) and pacing.get("mode") == "enforce" and pacing.get("admit") is False:
            return True
        if limits:
            return False
    if isinstance(detail, str) and "placement_server_ineligible" in detail:
        tail = detail.rpartition(": ")[2].strip()
        return tail in _TRANSIENT_PEER_CODES
    return False


def is_admission_deferred(record: Mapping[str, Any]) -> bool:
    """Whether ``record`` is a verified pre-launch admission deferral (never counted as a failed task)."""
    if record.get(ADMISSION_CLASS_KEY) != ADMISSION_CLASS_DEFERRED:
        return False
    pre_launch, contradiction = classify_never_started_refusal(record)
    return pre_launch and contradiction is None


_KNOWN_TERMINAL_STATUSES = frozenset({
    "done",
    "failed",
    "timeout",
    "timed_out",
    "timed-out",
    "rate_limited",
    "cancelled",
    "crashed",
    "no_deliverable",
    "terminal_abandon",
    "needs_finalize",
})


_PLACEMENT_CHARGES_REL = Path("placement") / "placement_charges"
_TURN_TASK_PREFIX = "turn-"


def _open_placement_charges(tasks_dir: Path) -> tuple[tuple[str, str, dict[str, Any]], ...]:
    """Read every open placement charge under ``tasks_dir/placement/placement_charges``; fail closed if corrupt."""
    charges_root = tasks_dir / _PLACEMENT_CHARGES_REL
    try:
        info = charges_root.lstat()
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise ValueError(f"unreadable placement charges directory: {type(exc).__name__}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("placement charges path is not a directory")
    entries: list[tuple[str, str, dict[str, Any]]] = []
    try:
        server_dirs = sorted(charges_root.iterdir())
    except OSError as exc:
        raise ValueError(f"unreadable placement charges directory: {type(exc).__name__}") from None
    for server_dir in server_dirs:
        if server_dir.name.startswith("."):
            continue
        try:
            s_info = server_dir.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"unreadable placement server charges: {type(exc).__name__}") from None
        if not stat.S_ISDIR(s_info.st_mode):
            raise ValueError(f"unexpected non-directory in placement charges: {server_dir.name}")
        try:
            charge_files = sorted(server_dir.iterdir())
        except OSError as exc:
            raise ValueError(f"unreadable placement server charges: {type(exc).__name__}") from None
        for charge_path in charge_files:
            if charge_path.name.startswith(".") or charge_path.suffix != ".json":
                continue
            try:
                raw = read_regular_task_record_bytes(charge_path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                raise ValueError(f"unreadable placement charge {charge_path.name}") from None
            try:
                doc = json_depth.loads(
                    raw.decode("utf-8"),
                    max_depth=16,
                    parse_constant=_reject_json_constant,
                    object_pairs_hook=_no_duplicate_object_pairs,
                )
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise ValueError(f"malformed placement charge {charge_path.name}") from None
            if not isinstance(doc, dict):
                raise ValueError(f"malformed placement charge {charge_path.name}")
            task_id = doc.get("task_id")
            nonce = doc.get("nonce")
            if not (_is_valid_run_identity(task_id) and _is_valid_run_identity(nonce)):
                raise ValueError(f"malformed placement charge identity in {charge_path.name}")
            assert isinstance(task_id, str) and isinstance(nonce, str)
            entries.append((task_id, nonce, doc))
    return tuple(entries)


def _charge_belongs_to_orchestrator(
    tasks_dir: Path,
    task_id: str,
    charge_doc: Mapping[str, Any],
    hot_turns: Mapping[str, bool],
) -> bool:
    """Whether an open placement charge occupies a fleet-wide orchestrator slot (#2960)."""
    if task_id in hot_turns:
        return hot_turns[task_id]
    archived_path = task_record_store.archived_task_record_path(tasks_dir, task_id)
    try:
        archived_raw = read_regular_task_record_bytes(archived_path)
    except FileNotFoundError:
        archived_raw = None
    except (OSError, ValueError):
        raise ValueError(f"unreadable archived task record for open charge {task_id}") from None
    if archived_raw is not None:
        try:
            archived = task_record_store.parse_task_record(archived_path, archived_raw)
        except (ValueError, RecursionError):
            raise ValueError(f"malformed archived task record for open charge {task_id}") from None
        if not isinstance(archived, dict):
            raise ValueError(f"malformed archived task record for open charge {task_id}")
        return orchestrator_stream(archived) is not None
    if ORCHESTRATOR_KEY in charge_doc:
        return orchestrator_stream(charge_doc) is not None
    return task_id.startswith(_TURN_TASK_PREFIX)


def _verified_live_orchestrators(
    tasks_dir: Path,
    *,
    pid_alive: Callable[[int], bool] | None,
    record_liveness: Callable[[dict[str, Any]], bool | None] | None,
    now: datetime,
) -> tuple[str, ...]:
    """Count live orchestrator turns fleet-wide from strict hot-store inventory and open placement charges.

    Placed orchestrator turns count by active task record or open placement charge (not main PID alone),
    and unreadable/malformed task records or placement charges fail closed (#2960).
    """
    try:
        tasks_dir.lstat()
    except FileNotFoundError:
        return ()
    alive = pid_alive or process_alive
    # Every record is checked, but only the active turns are kept: a store holds tens of thousands of others.
    hot_turns: dict[str, bool] = {}
    active_turns: list[dict[str, Any]] = []
    for state in iter_strict_task_inventory(tasks_dir, include_archive=False):
        task_id = state["task_id"]
        status = state.get("status")
        if not isinstance(status, str) or status not in (ACTIVE_STATUSES | _KNOWN_TERMINAL_STATUSES):
            raise ValueError(f"malformed status on {task_id}")
        # Validate orchestrator metadata without swallowing ValueError so a damaged field cannot conceal a live turn.
        hot_turns[task_id] = orchestrator_stream(state) is not None
        if hot_turns[task_id] and status in ACTIVE_STATUSES:
            active_turns.append(state)
    open_charges = _open_placement_charges(tasks_dir)
    live_ids: list[str] = []
    seen_live: set[str] = set()
    for state in active_turns:
        task_id, status = state["task_id"], state["status"]
        if is_placed(state):
            live_ids.append(task_id)
            seen_live.add(task_id)
            continue
        raw_pid = state.get("pid")
        pid = _parse_pid(raw_pid)
        if raw_pid is not None and pid is None:
            raise ValueError(f"malformed pid on {task_id}")
        if pid is None:
            if status != "spawning":
                raise ValueError(f"missing pid on running orchestrator turn {task_id}")
            if is_orphaned_pidless_record(state):
                continue
            owner = _dispatcher_owner(state)
            if owner is not None:
                raw_owner_pid = owner.get("owner_pid")
                owner_pid = _parse_pid(raw_owner_pid)
                if raw_owner_pid is not None and owner_pid is None:
                    raise ValueError(f"malformed owner_pid on spawning orchestrator turn {task_id}")
                if owner_pid is not None:
                    if "owner_identity" in owner:
                        from lu_machinery.orchestration.dead_worker_state import worker_liveness

                        owner_live = worker_liveness({"pid": owner_pid, "worker_identity": owner["owner_identity"]}) is not False
                    else:
                        owner_live = alive(owner_pid)
                    if owner_live:
                        live_ids.append(task_id)
                        seen_live.add(task_id)
                    continue
            age = _age_s(state.get("started_at"), now)
            if age is None:
                raise ValueError(f"unverifiable spawning orchestrator turn {task_id}")
            if -PIDLESS_CLOCK_SKEW_S <= age <= PIDLESS_SPAWNING_GRACE_S:
                live_ids.append(task_id)
                seen_live.add(task_id)
            continue
        worker_live = record_liveness(state) is not False if record_liveness is not None else alive(pid)
        if worker_live:
            live_ids.append(task_id)
            seen_live.add(task_id)
    for charge_task_id, _charge_nonce, charge_doc in open_charges:
        if charge_task_id in seen_live:
            continue
        if _charge_belongs_to_orchestrator(tasks_dir, charge_task_id, charge_doc, hot_turns):
            live_ids.append(charge_task_id)
            seen_live.add(charge_task_id)
    return tuple(live_ids)


def is_read_only_review(record: Mapping[str, Any]) -> bool:
    """True only for a verified read-only review task or dispatch request; fail-closed otherwise.

    Ordinary read-only recon/scouting workers, advisory consultations, orchestrator turns,
    write-capable tasks, and records with missing or unrecognized mode/metadata return ``False``
    and therefore count against the general per-turn child cap (``max_children_per_turn``).
    """
    if record.get("mode") != "read-only":
        return False
    if ORCHESTRATOR_KEY in record:
        return False
    advisory_role = record.get("advisory_role")
    if advisory_role not in (None, False, ""):
        return False
    pr = record.get("pr")
    if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0:
        return True
    if record.get("require_review_verdict") is True:
        return True
    review_attempt = record.get("review_attempt")
    if (isinstance(review_attempt, Mapping) and bool(review_attempt)) or (
        isinstance(review_attempt, str) and bool(review_attempt.strip())
    ):
        return True
    for field_name in ("review_profile", "review_author_model", "review_risk", "risk", "review_mode"):
        val = record.get(field_name)
        if isinstance(val, str) and bool(val.strip()):
            return True
    return is_admission_hold_record(record) and record.get(TURN_CHILD_SLOT_KEY) == TURN_CHILD_SLOT_REVIEW


def count_turn_children_by_slot(
    tasks_dir: Path,
    parent_task_id: str,
    parent_run_nonce: str | None = None,
    *,
    stream: str | None = None,
) -> tuple[int, int]:
    """Count non-terminal ``(general, review)`` child runs for one orchestrator turn; fail closed.

    With ``stream``, count every run that a holder of that stream ordered, whichever turn or T3 Code seat it was.

    A file last written before the turn started (``store.run_cutoff``) cannot be its child and is not read. A turn
    without a nonce, or whose own record cannot be read, has no known start: every record is read.
    """
    from lu_machinery.dispatcher import store

    not_before = None
    if parent_run_nonce is not None:
        with contextlib.suppress(OSError, ValueError):
            not_before = store.run_cutoff(store.read(parent_task_id, parent_run_nonce, tasks_root=tasks_dir) or {})
    run_slots: dict[tuple[str, str], bool] = {}
    try:
        for record in iter_strict_task_inventory(tasks_dir, not_before=not_before):
            if (record.get("parent_task_id") != parent_task_id if stream is None else record.get("parent_stream") != stream):
                continue
            rec_parent_nonce = record.get("parent_run_nonce")
            if rec_parent_nonce is not None and not _is_valid_run_identity(rec_parent_nonce):
                raise ValueError(f"malformed parent_run_nonce on {record['task_id']}")
            if parent_run_nonce is not None and rec_parent_nonce not in (None, parent_run_nonce):
                continue
            rec_run_nonce = record.get("run_nonce")
            if not isinstance(rec_run_nonce, str) or not _is_valid_run_identity(rec_run_nonce):
                raise ValueError(f"malformed run_nonce on {record['task_id']}")
            status = record.get("status")
            if not isinstance(status, str) or status not in (ACTIVE_STATUSES | _KNOWN_TERMINAL_STATUSES):
                raise ValueError(f"malformed status on {record['task_id']}")
            _, contradiction = classify_never_started_refusal(record)
            if contradiction is not None:
                raise ValueError(contradiction)
            # Legacy runs awaiting finalization still have unfinished work.
            if status in ACTIVE_STATUSES or status == "needs_finalize":
                key = (record["task_id"], rec_run_nonce)
                slot_is_review = is_read_only_review(record)
                run_slots[key] = run_slots[key] and slot_is_review if key in run_slots else slot_is_review
    except ValueError as exc:
        raise ValueError(f"{exc}: cannot verify turn child count") from None
    review_count = sum(1 for is_review in run_slots.values() if is_review)
    return len(run_slots) - review_count, review_count


def count_turn_children(
    tasks_dir: Path,
    parent_task_id: str,
    parent_run_nonce: str | None = None,
    *,
    review: bool | None = None,
    stream: str | None = None,
) -> int:
    """Count non-terminal child runs for one orchestrator turn; fail closed on unreadable records.

    When ``review`` is ``True`` returns only verified read-only review children; when ``False``
    returns general/non-review children; when ``None`` returns the combined total.
    """
    general_count, review_count = count_turn_children_by_slot(tasks_dir, parent_task_id, parent_run_nonce, stream=stream)
    if review is True:
        return review_count
    if review is False:
        return general_count
    return general_count + review_count


def _terminal_cache_path(tasks_dir: Path) -> Path:
    """Stat-validated terminal-record index outside ``tasks_dir`` (never a ``*.json`` record)."""
    digest = hashlib.sha256(str(tasks_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    return tasks_dir.parent / _TERMINAL_CACHE_DIR_NAME / f"task-scan-v1-{digest}.tsv"


def _encode_terminal_tag(state: Mapping[str, Any]) -> str:
    """Encode a verified non-active record's status and pool-matching fields for the terminal cache."""
    status = state.get("status")
    if not isinstance(status, str) or status not in {"failed", "rate_limited"}:
        return "N"

    raw_finished_at = state.get("finished_at")
    if raw_finished_at is not None and not isinstance(raw_finished_at, str):
        # Numeric timestamps are accepted by pool_selector.apply_exhaustion; fall back to disk parse.
        return "M"

    def _str_field(key: str) -> str:
        val = state.get(key)
        return val if isinstance(val, str) else ""

    fields: tuple[str, ...] = (
        status,
        _str_field("agent"),
        _str_field("provider"),
        _str_field("claude_account"),
        _str_field("codex_account"),
        raw_finished_at or "",
    )
    if any(bad in value for value in fields for bad in _TERMINAL_CACHE_BAD_CHARS):
        return "M"
    return "F|" + "|".join(fields)


def _decode_failure_tag(tag: str) -> tuple[str, str, str, str, str, str] | None:
    if not tag.startswith("F|"):
        return None
    parts = tag.split("|")
    if len(parts) != 7:
        return None
    return parts[1], parts[2], parts[3], parts[4], parts[5], parts[6]


def _load_terminal_cache(path: Path) -> dict[str, _TerminalCacheEntry]:
    """Load the stat-validated terminal cache; any missing or malformed file falls back to empty."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return {}
        file_key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        memo = _TERMINAL_CACHE_MEMO.get(path)
        if memo is not None and memo[0] == file_key:
            return dict(memo[1])
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    lines = text.splitlines()
    if not lines or lines[0] != _TERMINAL_CACHE_HEADER:
        return {}
    entries: dict[str, _TerminalCacheEntry] = {}
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) != 7:
            return {}
        name, dev_s, ino_s, ctime_s, mtime_s, size_s, tag = parts
        try:
            entries[name] = (int(dev_s), int(ino_s), int(ctime_s), int(mtime_s), int(size_s), tag)
        except ValueError:
            return {}
    _TERMINAL_CACHE_MEMO[path] = (file_key, dict(entries))
    return entries


def _save_terminal_cache(path: Path, entries: Mapping[str, _TerminalCacheEntry]) -> None:
    """Atomically publish the stat-validated terminal cache; best-effort, never blocks admission."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lines = [_TERMINAL_CACHE_HEADER]
        lines.extend(
            f"{name}\t{dev}\t{ino}\t{ctime_ns}\t{mtime_ns}\t{size}\t{tag}"
            for name, (dev, ino, ctime_ns, mtime_ns, size, tag) in entries.items()
            if not any(bad in name for bad in _TERMINAL_CACHE_BAD_CHARS[:3])
        )
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        os.replace(tmp, path)
        st = os.stat(path)
        _TERMINAL_CACHE_MEMO[path] = ((st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size), dict(entries))
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _scan_dir_json_entries(directory: Path) -> list[tuple[str, bool, os.stat_result | None]]:
    """List candidate task JSON entries in sorted order with non-following stat for regular files."""
    sidecar_suffixes = task_record_store._DISPATCHER_SIDECAR_SUFFIXES
    found: list[tuple[str, bool, os.stat_result | None]] = []
    is_reg = stat.S_ISREG
    is_lnk = stat.S_ISLNK
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if name[-5:] != ".json" or name.endswith(sidecar_suffixes):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    mode = st.st_mode
                    if is_reg(mode):
                        found.append((name, False, st))
                    elif is_lnk(mode) and entry.is_file(follow_symlinks=True):
                        found.append((name, True, None))
                except OSError:
                    continue
    except OSError:
        return []
    found.sort(key=lambda item: item[0])
    return found


def iter_active_records(
    tasks_dir: Path, *, recent_since: float | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Active task records, and recently written terminal records for cadence when requested.

    Each record file is read once and parsed only when its bytes name an
    active status or it can hold a recent launch. Use the opened file's mtime
    so an atomic replacement cannot pair one record with another's timestamp.
    Unchanged terminal regular files older than the settle guard are skipped
    through a stat-validated cache (keyed on ``dev, ino, ctime_ns, mtime_ns,
    size``); active records, symlinks, recent files and any changed stat tuple
    are always read fresh from disk. Snapshot sidecars are never loaded.
    Unreadable or malformed records are skipped.
    """
    candidates = _scan_dir_json_entries(tasks_dir)
    use_cache = len(candidates) >= _TERMINAL_CACHE_MIN_FILES
    cache_path = _terminal_cache_path(tasks_dir) if use_cache else None
    cache = _load_terminal_cache(cache_path) if cache_path is not None else {}
    settle_cutoff = time.time() - _TERMINAL_CACHE_SETTLE_S
    dirty = False
    seen_hot: set[str] = set()
    completed = False
    try:
        for name, is_symlink, st in candidates:
            seen_hot.add(name)
            if use_cache and not is_symlink and st is not None:
                stat_key = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
                cached = cache.get(name)
                if (
                    cached is not None
                    and cached[:5] == stat_key
                    and st.st_mtime < settle_cutoff
                    and (recent_since is None or st.st_mtime < recent_since)
                ):
                    continue
            path = tasks_dir / name
            try:
                with path.open("rb") as stream:
                    raw = stream.read()
                    fst = os.fstat(stream.fileno())
            except OSError:
                continue
            recent = recent_since is not None and fst.st_mtime >= recent_since
            has_active_marker = any(marker in raw for marker in _ACTIVE_STATUS_MARKERS)
            if not has_active_marker:
                if use_cache and not is_symlink and stat.S_ISREG(fst.st_mode) and fst.st_mtime < settle_cutoff:
                    f_key = (fst.st_dev, fst.st_ino, fst.st_ctime_ns, fst.st_mtime_ns, fst.st_size)
                    prev = cache.get(name)
                    if prev is None or prev[:5] != f_key:
                        tag = "M" if any(m in raw for m in _FAILURE_STATUS_MARKERS) else "T"
                        cache[name] = (*f_key, tag)
                        dirty = True
                if not recent:
                    continue
            try:
                state = task_record_store.parse_task_record(path, raw)
            except ValueError:
                continue
            if isinstance(state, dict) and isinstance(status := state.get("status"), str):
                if (
                    use_cache
                    and status not in ACTIVE_STATUSES
                    and not is_symlink
                    and stat.S_ISREG(fst.st_mode)
                    and fst.st_mtime < settle_cutoff
                ):
                    f_key = (fst.st_dev, fst.st_ino, fst.st_ctime_ns, fst.st_mtime_ns, fst.st_size)
                    new_entry = (*f_key, _encode_terminal_tag(state))
                    if cache.get(name) != new_entry:
                        cache[name] = new_entry
                        dirty = True
                if recent or status in ACTIVE_STATUSES:
                    yield path, state
        completed = True
    finally:
        if completed and cache_path is not None:
            # Prune removed hot entries while keeping archived entries intact.
            stale = [key for key in cache if "/" not in key and key not in seen_hot]
            if stale:
                for key in stale:
                    del cache[key]
                dirty = True
            if dirty:
                _save_terminal_cache(cache_path, cache)


def iter_terminal_status_records(
    tasks_dir: Path,
    *,
    statuses: frozenset[str],
    include_archive: bool = False,
    match_metadata: Callable[[str, str, str, str, str, str], bool] | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield task records matching ``statuses`` (subset of ``failed``, ``rate_limited``) using the stat cache.

    Non-matching unchanged terminal records are skipped without opening or parsing them.
    Every yielded record is parsed fresh from disk so callers receive the full record body.
    """
    hot_entries = _scan_dir_json_entries(tasks_dir)
    archive_dir = tasks_dir / task_record_store.ARCHIVE_DIR_NAME
    archive_entries = _scan_dir_json_entries(archive_dir) if include_archive else []
    total_files = len(hot_entries) + len(archive_entries)
    use_cache = total_files >= _TERMINAL_CACHE_MIN_FILES
    cache_path = _terminal_cache_path(tasks_dir) if use_cache else None
    cache = _load_terminal_cache(cache_path) if cache_path is not None else {}
    settle_cutoff = time.time() - _TERMINAL_CACHE_SETTLE_S
    dirty = False
    seen_hot: set[str] = set()
    seen_archive: set[str] = set()
    relocated: set[Path] = set()
    completed = False
    try:
        groups: list[tuple[Path, str, list[tuple[str, bool, os.stat_result | None]], set[str]]] = [
            (tasks_dir, "", hot_entries, seen_hot),
        ]
        if include_archive:
            groups.append((archive_dir, f"{task_record_store.ARCHIVE_DIR_NAME}/", archive_entries, seen_archive))
        for directory, prefix, entries, seen in groups:
            for name, is_symlink, st in entries:
                cache_key = prefix + name
                seen.add(cache_key)
                if use_cache and not is_symlink and st is not None and st.st_mtime < settle_cutoff:
                    stat_key = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
                    cached = cache.get(cache_key)
                    if cached is not None and cached[:5] == stat_key:
                        tag = cached[5]
                        if tag in ("T", "N"):
                            continue
                        decoded = _decode_failure_tag(tag)
                        if decoded is not None:
                            if decoded[0] not in statuses:
                                continue
                            if match_metadata is not None and not match_metadata(*decoded):
                                continue
                listed = directory / name
                if listed in relocated:
                    continue
                pre_key = (
                    (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
                    if (not is_symlink and st is not None)
                    else None
                )
                try:
                    path, raw = task_record_store.read_task_record_bytes(listed, tasks_dir=tasks_dir)
                    if path != listed:
                        relocated.add(path)
                        if not include_archive:
                            continue
                    fst = os.lstat(path) if (not is_symlink and path == listed) else None
                except OSError:
                    continue
                f_key = (
                    (fst.st_dev, fst.st_ino, fst.st_ctime_ns, fst.st_mtime_ns, fst.st_size)
                    if (fst is not None and stat.S_ISREG(fst.st_mode))
                    else None
                )
                cacheable = (
                    use_cache
                    and pre_key is not None
                    and f_key == pre_key
                    and fst is not None
                    and fst.st_mtime < settle_cutoff
                )
                if not any(marker in raw for marker in _FAILURE_STATUS_MARKERS):
                    if cacheable and f_key is not None and not any(marker in raw for marker in _ACTIVE_STATUS_MARKERS):
                        new_entry = (*f_key, "T")
                        if cache.get(cache_key) != new_entry:
                            cache[cache_key] = new_entry
                            dirty = True
                    continue
                try:
                    state = task_record_store.parse_task_record(path, raw)
                except ValueError:
                    continue
                if not isinstance(state, dict) or "task_id" not in state:
                    continue
                status = state.get("status")
                if cacheable and f_key is not None and isinstance(status, str) and status not in ACTIVE_STATUSES:
                    new_entry = (*f_key, _encode_terminal_tag(state))
                    if cache.get(cache_key) != new_entry:
                        cache[cache_key] = new_entry
                        dirty = True
                if isinstance(status, str) and status in statuses:
                    yield path, state
        completed = True
    finally:
        if completed and cache_path is not None:
            stale = [
                key for key in cache
                if ("/" not in key and key not in seen_hot)
                or (include_archive and "/" in key and key not in seen_archive)
            ]
            if stale:
                for key in stale:
                    del cache[key]
                dirty = True
            if dirty:
                _save_terminal_cache(cache_path, cache)


def is_placed(state: Mapping[str, Any]) -> bool:
    placement = state.get("placement")
    return isinstance(placement, Mapping) and isinstance(placement.get("server"), str) and placement["server"] != "main"


def scan_task_records(
    tasks_dir: Path,
    *,
    pid_alive: Callable[[int], bool] | None = None,
    record_liveness: Callable[[dict[str, Any]], bool | None] | None = None,
    now: datetime | None = None,
    meter: str | None = None,
    min_interval_s: float = 0.0,
) -> WorkerScan:
    """Local workers and writers, writers placed elsewhere, and active records whose owner is gone.

    The owner is the worker pid, or for a pid-less worktree reservation or
    admission hold the dispatcher that wrote it (proof per
    :func:`is_orphaned_pidless_record`). A pid-less record of any mode is live
    while it holds its slot (:func:`pidless_spawning_holds_slot`).
    """
    alive = pid_alive or process_alive
    clock = now or datetime.now(UTC)
    live: list[str] = []
    placed_write_workers = 0
    live_workers: list[Mapping[str, Any]] = []
    live_orchestrators: list[str] = []
    dead: list[tuple[Path, dict[str, Any]]] = []
    live_on_meter = 0
    last_meter_launch_age_s: float | None = None
    meter_recently_rate_limited = False
    rate_limit_window_s = 0.0
    recent_since = None
    if meter is not None:
        from lu_machinery.agent_runtime.usage import LANE_RUNTIME_WINDOW_S

        rate_limit_window_s = LANE_RUNTIME_WINDOW_S
        recent_since = clock.timestamp() - max(min_interval_s, rate_limit_window_s)
    for path, state in iter_active_records(tasks_dir, recent_since=recent_since):
        task_id = str(state.get("task_id") or path.stem)
        mode = state.get("mode")
        launches_writer = isinstance(mode, str) and mode in WRITE_CAPABLE_MODES
        placed = is_placed(state)
        is_orchestrator = _is_orchestrator_turn(state)
        write_capable = _holds_write_slot(state, launches_writer)
        matches_meter = meter is not None and _meter_record(state) == meter
        on_meter = matches_meter and (write_capable or placed)
        # Cadence paces provider launches, so an orchestrator turn's launch counts here though it holds no slot.
        if matches_meter and (launches_writer or placed) and min_interval_s > 0 and not state.get("never_started_reason"):
            launch_age = _age_s(state.get("started_at"), clock)
            if launch_age is not None and -PIDLESS_CLOCK_SKEW_S <= launch_age < min_interval_s:
                launch_age = max(0.0, launch_age)
                if last_meter_launch_age_s is None or launch_age < last_meter_launch_age_s:
                    last_meter_launch_age_s = launch_age
        if matches_meter and state.get("status") == "rate_limited":
            finished_age = _age_s(state.get("finished_at"), clock)
            if finished_age is not None and 0 <= finished_age < rate_limit_window_s:
                meter_recently_rate_limited = True
        if state.get("status") not in ACTIVE_STATUSES:
            continue
        if placed and is_orchestrator:
            # Placed orchestrator liveness follows its active record / open peer charge, not main PID alone (#2960).
            live_on_meter += on_meter
            live_orchestrators.append(task_id)
            continue
        pid = _parse_pid(state.get("pid"))
        if pid is None:
            if is_orphaned_pidless_record(state):
                dead.append((path, state))
                continue
            if not pidless_spawning_holds_slot(state, now=clock, task_id=task_id, pid_alive=alive):
                continue
        else:
            worker_live = record_liveness(state) is not False if record_liveness is not None else alive(pid)
            if not worker_live:
                dead.append((path, state))
                continue
        # Provider meters span servers. Only local workers consume this host's memory and write slots.
        live_on_meter += on_meter
        if is_orchestrator:
            live_orchestrators.append(task_id)
        if placed:
            placed_write_workers += write_capable
        else:
            live_workers.append(state)
            if write_capable:
                live.append(task_id)
    return WorkerScan(
        tuple(live),
        tuple(dead),
        live_on_meter,
        last_meter_launch_age_s,
        meter_recently_rate_limited,
        tuple(live_orchestrators),
        tuple(live_workers),
        placed_write_workers,
    )


def _read_only_load(limits: Thresholds) -> tuple[HostProbe, LoadDefer | None, str]:
    """Check the host load limit for local non-write starts."""
    probe = probe_host()
    load = probe.load_per_cpu
    if load is None or not math.isfinite(load) or load < 0 or (probe.cpu_count or 0) <= 0:
        # A non-finite sample would also prevent persisting the refusal as JSON.
        probe = replace(probe, load1=None)
        reason = LoadDefer.UNAVAILABLE
        detail = "load per CPU unavailable (need a valid 1-minute load and CPU count)"
    elif load > limits.max_load_per_cpu:
        reason = LoadDefer.ABOVE_LIMIT
        detail = f"load {load:g} per CPU exceeds the limit of {limits.max_load_per_cpu:g}"
    else:
        return probe, None, ""
    return probe, reason, (
        f"load_defer={reason}: {detail}. Retry when 1-minute load per CPU is at or below "
        f"{limits.max_load_per_cpu:g} ({ENV_MAX_LOAD_PER_CPU})"
    )


def _memory_floor_failure(probe: HostProbe, limits: Thresholds) -> str | None:
    """Refusal text when ``MemAvailable`` is below the fixed floor; ``None`` when above or unknown."""
    mem = probe.mem_available_gib
    if mem is not None and mem < limits.min_mem_available_gib:
        return LimitFailure(
            "host_memory",
            f"MemAvailable {mem:.1f} GiB is below the floor of {limits.min_mem_available_gib:g} GiB "
            f"({ENV_MIN_MEM_AVAILABLE_GIB}={limits.min_mem_available_gib:g})",
        )
    return None


def host_failures(probe: HostProbe, limits: Thresholds) -> list[str]:
    """The memory-floor and load-limit failures for ``probe``; an unknown value never fails."""
    failures: list[str] = []
    if (mem_failure := _memory_floor_failure(probe, limits)) is not None:
        failures.append(mem_failure)
    load = probe.load_per_cpu
    if load is not None and load > limits.max_load_per_cpu:
        failures.append(LimitFailure(
            "load",
            f"load {load:.2f} per CPU (1-minute load {probe.load1:.2f} on {probe.cpu_count} CPU{'' if probe.cpu_count == 1 else 's'}) is above the "
            f"limit of {limits.max_load_per_cpu:.2f} ({ENV_MAX_LOAD_PER_CPU}={limits.max_load_per_cpu:g})",
        ))
    return failures


def _pressure_with_memory_sample(memory_psi: MemoryPressureSample | None) -> dict[str, Any]:
    """Read pressure once without re-opening ``/proc/pressure/memory`` when already sampled (#2960)."""
    if memory_psi is None or admission_shadow.read_pressure is not _ORIG_SHADOW_READ_PRESSURE:
        return admission_shadow.read_pressure(PROC_ROOT)
    pressure = admission_shadow._read_pressure_resources(PROC_ROOT, ("cpu", "io"))
    if (
        memory_psi.error is None
        and memory_psi.avg10 is not None
        and memory_psi.avg60 is not None
        and memory_psi.avg300 is not None
    ):
        pressure["memory.some"] = {
            "avg10": memory_psi.avg10,
            "avg60": memory_psi.avg60,
            "avg300": memory_psi.avg300,
            "unknown": None,
        }
    else:
        pressure["memory.some"] = {
            "avg10": None,
            "avg60": None,
            "avg300": None,
            "unknown": memory_psi.error or "unavailable_or_malformed",
        }
    if (
        memory_psi.error is None
        and memory_psi.full_avg10 is not None
        and memory_psi.full_avg60 is not None
        and memory_psi.full_avg300 is not None
    ):
        pressure["memory.full"] = {
            "avg10": memory_psi.full_avg10,
            "avg60": memory_psi.full_avg60,
            "avg300": memory_psi.full_avg300,
            "unknown": None,
        }
    else:
        pressure["memory.full"] = {
            "avg10": None,
            "avg60": None,
            "avg300": None,
            "unknown": memory_psi.error or "unavailable_or_malformed",
        }
    return pressure


def _journal_refusal_reason(decision: AdmissionDecision | None) -> str | None:
    """Bounded refusal reason token for the admission journal, never paths or free text (#2960)."""
    if decision is None or decision.admitted:
        return None
    if decision.memory_pressure_reason is not None:
        return decision.memory_pressure_reason
    if decision.release_pause_refused:
        return "release_pause"
    if decision.orchestrator_cap_refused:
        return "orchestrator_cap"
    if decision.disk_refused:
        return "disk_refused"
    if decision.meter_refused and decision.meter is not None and decision.meter.defer is not None:
        return f"meter_{decision.meter.defer}"
    if decision.load_defer is not None:
        return f"load_{decision.load_defer}"
    joined = " ".join(decision.failures)
    if RELEASE_HOLD_ACTIVE in joined or RELEASE_HOLD_UNREADABLE in joined:
        return "release_hold"
    if "committed memory" in joined or "test memory authority" in joined:
        return "pool_memory"
    if "MemAvailable" in joined:
        return "mem_available"
    if "test-slot queue" in joined:
        return "test_slot_queue"
    if "reached the cap" in joined:
        return "worker_cap"
    if "load " in joined:
        return "load_limit"
    return "refused"


def _sampled_limits(sample: pool_headroom.SliceMemory | None) -> tuple[int | str | None, int | str | None]:
    """Raw memory.high and memory.max in bytes. Only a successful sample can mean literal 'max'."""
    if sample is None:
        return None, None
    return ("max" if sample.high is None else sample.high, "max" if sample.max is None else sample.max)


def _test_without_journal() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ and admission_shadow.DIRECTORY_ENV not in os.environ


def _record_pressure(
    pressure: dict[str, Any], context: dict[str, Any], pool: pool_headroom.PoolCheck | None,
    stage: str, run_hash: str | None,
) -> dict[str, Any]:
    from lu_machinery import state_paths
    from lu_machinery.common.repo_root import state_root

    directory = os.environ.get(admission_shadow.DIRECTORY_ENV)
    root = Path(directory) if directory else state_paths.admission_shadow_dir(state_root())
    if context["placed"]:
        return admission_shadow.observe(root, pressure, context)
    pool_high, pool_max = _sampled_limits(pool.memory if pool else None)
    dispatch_high, dispatch_max = _sampled_limits(pool.dispatch if pool else None)
    return admission_shadow.observe(root, pressure, context, memory_admission={
        "stage": stage if stage in server_full._PHASES else None,
        # #4149: both slices must fit, falling back to memory.max only on a literal max.
        "rule_version": "pool-headroom.v1",
        "run_hash": run_hash if isinstance(run_hash, str) and re.fullmatch(r"[a-f0-9]{24}", run_hash) else None,
        "pool_high": pool_high, "pool_max": pool_max,
        "dispatch_high": dispatch_high, "dispatch_max": dispatch_max,
    })


def observe_pressure(
    probe: HostProbe | None,
    limits: Thresholds,
    *,
    phase: str,
    stage: str | None = None,
    run_hash: str | None = None,
    decision: AdmissionDecision | None = None,
    record: bool = True,
    pressure: dict[str, Any] | None = None,
    mode: str | None = None,
    orchestrator: bool = False,
    placed: bool = False,
    memory_psi: MemoryPressureSample | None = None,
) -> dict[str, Any]:
    """Shadow the CPU gate and journal mode, refusal reason, and memory PSI total delta (#10802, #2960).

    No task/pool/slot scan is added to the cheap path. These snapshots identify
    participants, not measured CPU owners; unattributed load is always unknown.
    """
    try:
        load = probe.load_per_cpu if probe is not None else None
        slots = decision.slots if decision else None
        pool = decision.pool if decision else None
        memory = pool.memory if pool else None
        inner = pool.dispatch if pool else None
        live = decision.live_task_ids if decision and phase == "evaluate" else None
        effective_mode = "orchestrator" if orchestrator else (decision.mode if decision is not None else mode)
        mem_sample = memory_psi if memory_psi is not None else (decision.memory_psi if decision is not None else None)
        memory_psi_total = mem_sample.total if mem_sample is not None and type(mem_sample.total) is int else None
        context: dict[str, Any] = {
            "phase": phase,
            "mode": effective_mode,
            "placed": placed,
            "refusal_reason": _journal_refusal_reason(decision),
            "memory_psi_total": memory_psi_total,
            "current_admission_decision": "unknown" if decision is None else "admit" if decision.admitted else "refuse",
            "override_outcome": "unknown: shadow observes checks before force overrides",
            "load_per_cpu": load,
            "load_limit": limits.max_load_per_cpu,
            "load_decision": "unknown" if load is None else "refuse" if load > limits.max_load_per_cpu else "admit",
            "attribution": {
                "live_task_ids": (
                    [admission_shadow.label(t) for t in live[:admission_shadow.MAX_ATTRIBUTED]]
                    if live is not None else None
                ),
                "live_task_count": len(live) if live is not None else None,
                "pool_nonreclaimable_bytes": memory.nonreclaimable if memory else None,
                "pool_limit_bytes": memory.limit if memory else None,
                "dispatch_nonreclaimable_bytes": inner.nonreclaimable if inner else None,
                "dispatch_limit_bytes": inner.limit if inner else None,
                "test_slot_queue_depth": slots.depth if slots else None,
                "test_slot_pool_size": slots.pool_size if slots else None,
                "test_slot_holders": [
                    {"task_id": admission_shadow.label(h.get("task_id")), "slots": h.get("slots")}
                    for h in slots.holders[:admission_shadow.MAX_ATTRIBUTED]
                ] if slots and slots.depth is not None else None,
                "test_slot_waiters": [
                    {"task_id": admission_shadow.label(h.get("task_id"))}
                    for h in slots.queued[:admission_shadow.MAX_ATTRIBUTED]
                ] if slots and slots.depth is not None else None,
                "cpu_ownership": "unknown: existing snapshots do not measure CPU shares",
                "unattributed_load": "unknown: no per-actor CPU measurement",
                "missing_attribution": "unknown: not collected on cheap path or unavailable",
                "limit": admission_shadow.MAX_ATTRIBUTED,
            },
        }
        if decision is not None and decision.write_scaler is not None:
            context["write_scaler"] = decision.write_scaler
        if pressure is None:
            pressure = _pressure_with_memory_sample(mem_sample)
        # Match the existing host-probe seam: tests opt into a private store.
        persistence = (
            "unknown: test journal not configured"
            if _test_without_journal()
            else "unknown: report-only evaluation" if not record else None
        )
        if persistence is not None:
            return {
                **context,
                "memory_psi_total_delta": None,
                "pressure": pressure,
                "psi": admission_shadow.transition(pressure, {}, time.time()),
                "persistence": persistence,
            }
        return _record_pressure(pressure, context, pool, stage or phase, run_hash)
    except Exception as exc:  # optional diagnostics must never abort admission
        return {
            "phase": phase,
            "psi": {"decision": "unknown", "low_since": None, "reason": "observer_error"},
            "persistence": "unknown: observer_error",
            "observer_error": type(exc).__name__,
        }


def server_check(
    decision: AdmissionDecision, limits: Thresholds, pressure: Mapping[str, Any], started: float, *,
    phase: str, record: bool, orchestrator: bool = False,
) -> AdmissionDecision:
    """Replace only load failures when enforcement is selected. Never mutate the legacy receipt."""
    probe, memory = decision.probe, decision.memory_psi
    now = time.monotonic()
    age: float | None = now - started
    if memory is not None:
        sampled = server_full.number(memory.sampled_at)
        age = None if sampled is None or sampled > now else max(now - started, now - sampled)
    cpu = pressure.get("cpu.some", {})
    mem = pressure.get("memory.some", {})
    if memory is not None:
        mem = {} if memory.error else {"avg10": memory.avg10, "avg60": memory.avg60}
    sample = server_full.Readings(
        probe.load_per_cpu if probe else None, cpu.get("avg10"), cpu.get("avg60"),
        pressure.get("io.full", {}).get("avg60"), mem.get("avg10"), mem.get("avg60"), age,
    )
    shared = tuple(f for f in decision.failures if getattr(f, "limit", None) != "load")
    cause = server_full.compare(
        sample, limits.server_full, current=next(iter(decision.limits_hit), None),
        shared=getattr(shared[0], "limit", "other") if shared else None, server="main",
        phase=phase, kind="orchestrator" if orchestrator else decision.mode, record=record,
    )
    if not limits.server_full.enforce:
        return decision
    defer = decision.load_defer
    if defer == LoadDefer.ABOVE_LIMIT:
        defer = None
    if cause and not decision.memory_pressure_refused and defer != LoadDefer.UNAVAILABLE:
        unknown = cause.startswith("unknown:") or cause == "age_s"
        shared += (LimitFailure("host_reading" if unknown else "load", f"server full: {cause}"),)
        if decision.mode not in WRITE_CAPABLE_MODES:
            defer = LoadDefer.UNAVAILABLE if unknown else LoadDefer.ABOVE_LIMIT
    return replace(decision, admitted=not shared, failures=shared, load_defer=defer)


def _observe_local(
    decision: AdmissionDecision, limits: Thresholds, started: float, *, record: bool, orchestrator: bool,
    trial_phase: str | None, run_hash: str | None, pressure: dict[str, Any] | None = None,
) -> AdmissionDecision:
    shadow = observe_pressure(
        decision.probe, limits, phase="evaluate", stage=trial_phase, run_hash=run_hash, decision=decision, record=record,
        pressure=pressure, mode=decision.mode, orchestrator=orchestrator, memory_psi=decision.memory_psi,
    )
    checked = server_check(
        replace(decision, psi_shadow=shadow), limits, shadow.get("pressure", {}), started,
        phase=trial_phase or "evaluate", record=record or trial_phase is not None, orchestrator=orchestrator,
    )
    # Live probes skip peak/scaler writes. Append only after the age-sensitive gate, leaving
    # their report-only receipt intact. Dry runs, settlement and capacity hints have no trial phase.
    if not record and trial_phase in {"placement", "retry", "queue"} and not _test_without_journal():
        try:
            context = {key: shadow[key] for key in (
                "phase", "mode", "placed", "refusal_reason", "memory_psi_total", "current_admission_decision",
                "override_outcome", "load_per_cpu", "load_limit", "load_decision",
            )}
            context["attribution"] = {k: v for k, v in shadow["attribution"].items() if k.endswith("_bytes")}
            _record_pressure(shadow["pressure"], context, decision.pool, trial_phase, run_hash)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RuntimeError) as exc:
            _logger.debug("Could not record local pressure observation (%s)", type(exc).__name__)
    return checked


def precheck(mode: str, *, thresholds: Thresholds | None = None, record_trial: bool = True,
             orchestrator: bool = False, run_hash: str | None = None) -> AdmissionDecision | None:
    """A refusal when this host's memory or load already fails, else ``None`` (#10799).

    Refusal-only: it reads the thresholds, ``/proc`` and the disk usage,
    plus bounded PSI shadow journal state (no task record, sweep, pool or slot probe),
    so dispatch can refuse an overloaded host before its costly preflights.
    The refusal carries the failure text :func:`evaluate` gives. A disk at or
    above its refuse threshold steps aside: :func:`evaluate` keeps its hard
    stop (#10776). ``None`` (a non-write mode,
    memory and load pass or are unknown, or a full disk) admits nothing:
    :func:`evaluate` under :func:`admission_lock` stays the decision. Invalid
    threshold environment variables raise ``ValueError``. A missing or
    incompatible product policy (``ProductPolicyError``, #12680) raises only on
    the paths that return ``None``: a refusal is decided first, because locating
    the policy can identify the checkout with Git subprocesses and a refused
    dispatch is already blocked (PR1305-F4).
    """
    if mode not in WRITE_CAPABLE_MODES:
        return None
    limits = thresholds or load_thresholds()
    started = time.monotonic()
    probe = probe_host()
    failures = host_failures(probe, limits)
    disk_used = probe_disk().used_percent if failures else None
    disk_stop = disk_used is not None and disk_used >= limits.disk_refuse_used_percent
    if not failures or disk_stop:
        load_product_policy()
    if disk_stop:
        failures.insert(0, LimitFailure("disk", "disk refusal deferred to full evaluation"))
    decision = AdmissionDecision(
        mode=mode, admitted=not failures, thresholds=limits, probe=probe, failures=tuple(failures)
    )
    shadow = observe_pressure(probe, limits, phase="precheck", run_hash=run_hash,
                              decision=decision if failures and not disk_stop else None, mode=mode)
    checked = server_check(decision, limits, shadow.get("pressure", {}), started, phase="precheck",
                           record=record_trial, orchestrator=orchestrator)
    if disk_stop or checked.admitted:
        if failures and not disk_stop:
            load_product_policy()
        return None
    return replace(checked, psi_shadow=shadow)


_ACTIVE_TAKEOVER_GRANT: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "dispatch_admission_release_pause_takeover_grant",
    default=None,
)


@contextlib.contextmanager
def allow_release_pause_takeover(grant: Any) -> Iterator[None]:
    """Scope a verified release-pause takeover grant across host admission checks."""
    from lu_machinery.orchestration.release_pause import TakeoverAdmissionGrant

    if not isinstance(grant, TakeoverAdmissionGrant):
        raise TypeError("grant must be a verified TakeoverAdmissionGrant")
    token = _ACTIVE_TAKEOVER_GRANT.set(grant)
    try:
        yield
    finally:
        _ACTIVE_TAKEOVER_GRANT.reset(token)


def release_pause_refusal(tasks_dir: Path, *, takeover_grant: Any = None) -> str | None:
    """Return a typed refusal when an active or unreadable release pause blocks admission, else ``None``."""
    from lu_machinery.orchestration.release_pause import active_pause_refusal

    grant = _ACTIVE_TAKEOVER_GRANT.get() if takeover_grant is None else takeover_grant
    return active_pause_refusal(tasks_dir, takeover_grant=grant)


# --- Release hold (#2132) ---------------------------------------------------------------------------------------------
# A release cut's contract canary holds new non-release launches while its routes are admitted, so a busy fleet
# cannot take the capacity running workers free. One record in the task store, written and removed under the
# admission lock by the hold's owner: a nonce, the candidate head and an expiry the owner set from its
# DISPATCH_RELEASE_HOLD_S. Every admission process honours that recorded expiry, never more than the setting's
# ceiling after created_at, whatever its own setting, so a stale record is ignored. The hold ends earlier when its
# recorded owner is proven dead; an owner that cannot be judged keeps it until the expiry. Running workers are never
# touched. Not ``*.json``: task-record scans read every ``*.json`` here.
RELEASE_HOLD_STATE_NAME = "release-hold.state"
RELEASE_HOLD_SCHEMA = "release-hold.v1"
RELEASE_HOLD_ACTIVE = "release_hold_active"
RELEASE_HOLD_UNREADABLE = "release_hold_unreadable"
_RELEASE_HOLD_MAX_BYTES = 4096
_RELEASE_HOLD_CLOCK_SKEW_S = 60.0
_RELEASE_HOLD_NONCE_RE = re.compile(r"[0-9a-f]{32}\Z")
_RELEASE_HOLD_HEAD_RE = re.compile(r"[0-9a-f]{40}\Z")


class ReleaseHoldBusy(RuntimeError):
    """Another run's release hold is active; a second hold never replaces it."""


def release_hold_path(tasks_dir: Path) -> Path:
    return tasks_dir / RELEASE_HOLD_STATE_NAME


def _read_release_hold(path: Path, now: float) -> dict[str, Any] | None:
    """The hold record, or ``None`` when there is none; ``ValueError`` saying why an existing one is unusable."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"unreadable ({exc.strerror or type(exc).__name__})") from None
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("not a regular file")
        data = handle.read(_RELEASE_HOLD_MAX_BYTES + 1)
    if len(data) > _RELEASE_HOLD_MAX_BYTES:
        raise ValueError(f"larger than {_RELEASE_HOLD_MAX_BYTES} bytes")
    try:
        record = json_depth.loads(data.decode("utf-8"), max_depth=4, parse_constant=_reject_json_constant,
                                  object_pairs_hook=_no_duplicate_object_pairs)
    except (ValueError, RecursionError):
        raise ValueError("not a JSON object") from None
    if not isinstance(record, dict) or record.get("schema") != RELEASE_HOLD_SCHEMA:
        raise ValueError(f"not a {RELEASE_HOLD_SCHEMA} record")
    if not isinstance(record.get("nonce"), str) or not _RELEASE_HOLD_NONCE_RE.match(record["nonce"]):
        raise ValueError("missing its 32-hex nonce")
    if not isinstance(record.get("head"), str) or not _RELEASE_HOLD_HEAD_RE.match(record["head"]):
        raise ValueError("missing its 40-hex head")
    for key in ("created_at", "expires_at"):
        value = record.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise ValueError(f"missing a finite {key}")
    if record["expires_at"] <= record["created_at"]:
        raise ValueError("expiring before it was created")
    if record["created_at"] > now + _RELEASE_HOLD_CLOCK_SKEW_S:
        raise ValueError("dated in the future")
    return record


def _release_hold_end(record: Mapping[str, Any], window_s: float) -> float:
    return min(float(record["expires_at"]), float(record["created_at"]) + window_s)


def _release_hold_owner_dead(record: Mapping[str, Any]) -> bool:
    """True only on proof that the process that wrote the hold has ended.

    A record without ``owner_identity`` (an older release wrote it), another PID namespace and unreadable process
    data prove nothing.
    """
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    identity = record.get("owner_identity")
    if not isinstance(identity, dict):
        return False
    try:
        return worker_liveness({"pid": identity.get("pid"), "worker_identity": identity}) is False
    except OverflowError:  # a number no process can have
        return False


def release_hold_refusal(
    tasks_dir: Path, limits: Thresholds, *, now: float, holder_nonce: str | None,
) -> str | None:
    """A typed refusal while another run's release hold is active, else ``None``.

    A launch naming the hold's own nonce is the release's and is not held. A hold ends at its recorded
    ``expires_at``, clamped to the setting's ceiling after ``created_at``: the record, not this process's setting,
    decides, so every launch agrees with the owner. It ends at once when its owner is proven dead
    (:func:`_release_hold_owner_dead`). An unusable record has no expiry to trust; it refuses (fail
    closed) only until it is ``DISPATCH_RELEASE_HOLD_S`` old by its modification time, so even a damaged hold ends
    on its own.
    """
    path = release_hold_path(tasks_dir)
    try:
        hold = _read_release_hold(path, now)
    except ValueError as exc:
        try:
            age = now - os.lstat(path).st_mtime
        except FileNotFoundError:
            return None
        except OSError:
            age = 0.0
        if age >= limits.release_hold_s:
            return None
        return (
            f"{RELEASE_HOLD_UNREADABLE}: the release hold {RELEASE_HOLD_STATE_NAME} in the task store is {exc}; "
            f"new launches wait until it is removed or for {limits.release_hold_s - age:.0f}s more "
            f"({ENV_RELEASE_HOLD_S}={limits.release_hold_s:g})"
        )
    if hold is None:
        return None
    end = _release_hold_end(hold, _MAX_RELEASE_HOLD_S)
    if now >= end:
        return None
    if holder_nonce and hmac.compare_digest(holder_nonce.encode(), hold["nonce"].encode()):
        return None
    if _release_hold_owner_dead(hold):
        return None
    return (
        f"{RELEASE_HOLD_ACTIVE}: a release contract canary at {hold['head'][:12]} holds new non-release launches "
        f"for {end - now:.0f}s more; running workers are not affected"
    )


def write_release_hold(
    tasks_dir: Path, *, nonce: str, head: str, expires_at: float, window_s: float, now: float | None = None,
) -> None:
    """Publish this run's release hold under the admission lock.

    Another run's hold stays fenced through its recorded expiry while its owner process (the record's pid) is
    alive, whatever this process's setting, so a contender never displaces a canary whose routes still rely on it.
    A hold whose owner is proven dead is replaced at once, as admission ignores it (:func:`release_hold_refusal`).
    Without that proof, a hold whose pid is not visible here is judged with ``window_s``, the resolved
    ``DISPATCH_RELEASE_HOLD_S``. Raises ``ReleaseHoldBusy`` while another run's hold is active, and ``ValueError``
    for an invalid nonce, head, window, or an expiry outside (now, now + window]. An expired or unusable record is
    replaced.
    """
    from lu_machinery.orchestration.dead_worker_state import capture_worker_identity

    clock = time.time() if now is None else now
    if not _RELEASE_HOLD_NONCE_RE.match(nonce) or not _RELEASE_HOLD_HEAD_RE.match(head):
        raise ValueError("a release hold needs a 32-hex nonce and a 40-hex head")
    if (isinstance(window_s, bool) or not isinstance(window_s, int | float) or not math.isfinite(window_s)
            or not 0 < window_s <= _MAX_RELEASE_HOLD_S):
        raise ValueError(f"{ENV_RELEASE_HOLD_S}={window_s!r} must be above 0 and at most {_MAX_RELEASE_HOLD_S:g} seconds")
    if (isinstance(expires_at, bool) or not isinstance(expires_at, int | float) or not math.isfinite(expires_at)
            or not clock < expires_at <= clock + window_s):
        raise ValueError(f"a release hold must expire within its {window_s:g}s window")
    path = release_hold_path(tasks_dir)
    with admission_lock(tasks_dir):
        try:
            current = _read_release_hold(path, clock)
        except ValueError:
            current = None
        if current is not None and current["nonce"] != nonce and not _release_hold_owner_dead(current):
            pid = current.get("pid")
            owner_alive = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and process_alive(pid)
            end = _release_hold_end(current, _MAX_RELEASE_HOLD_S if owner_alive else window_s)
            if clock < end:
                raise ReleaseHoldBusy(
                    f"{RELEASE_HOLD_ACTIVE}: another release hold for {current['head'][:12]} is active for "
                    f"{end - clock:.0f}s more; one release canary runs at a time"
                )
        record = {"schema": RELEASE_HOLD_SCHEMA, "nonce": nonce, "head": head, "pid": os.getpid(),
                  "owner_identity": capture_worker_identity(os.getpid(), self_process=True),
                  "created_at": clock, "expires_at": float(expires_at)}
        temporary = tasks_dir / f".{RELEASE_HOLD_STATE_NAME}.{uuid.uuid4().hex}.tmp"
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(json.dumps(record, sort_keys=True).encode())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)


def remove_release_hold(tasks_dir: Path, nonce: str) -> bool:
    """Remove the release hold only when it is this run's (same nonce); return whether it was removed."""
    path = release_hold_path(tasks_dir)
    with admission_lock(tasks_dir):
        try:
            current = _read_release_hold(path, time.time())
        except ValueError:
            return False
        if current is None or not hmac.compare_digest(current["nonce"].encode(), nonce.encode()):
            return False
        path.unlink()
        return True


def _read_write_scaler_state(path: Path) -> dict[str, Any]:
    """Read only a bounded regular file. A missing file starts at the configured floor."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return {}
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("non-regular write scaler state")
        raw = handle.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversized write scaler state")
    state = json_depth.loads(raw, max_depth=4, parse_constant=_reject_json_constant,
                            object_pairs_hook=_no_duplicate_object_pairs)
    if not isinstance(state, dict) or type(state.get("limit")) is not int or state["limit"] < 1:
        raise ValueError("invalid write scaler limit")
    sampled_at = _finite_time(state, "sampled_at")
    stamp = _finite_time(state, "decreased_at")
    if stamp is not None and (sampled_at is None or stamp > sampled_at):
        raise ValueError("invalid write scaler observation time")
    changed_mono = _finite_time(state, "changed_mono")
    if changed_mono is not None and changed_mono < 0:
        raise ValueError("invalid write scaler change time")
    return state


def _write_scaler_signals(
    decision: AdmissionDecision, pressure: dict[str, Any], reserve_gib: float,
) -> tuple[dict[str, float | None], str]:
    """Classify a complete sample with distinct pressure and recovery bands.

    Pressure reads the current values. Headroom also needs the kernel's own five-minute
    averages (load and CPU PSI) in band: the kernel keeps them whatever the sampling rate,
    so sparse dispatch attempts never have to prove recovery across a gap between samples.
    Disk enters only as pressure, at the refuse watermark. The alert watermark warns
    operators; it is not a capacity limit, so disk between the two does not hold the cap.
    """
    probe, limits, disk = decision.probe, decision.thresholds, decision.disk
    assert probe is not None and limits is not None and disk is not None
    committed, pool_limit = decision.pool_committed_bytes, decision.pool_admission_limit_bytes
    disk_used = probe_disk().used_percent if disk.probe.skipped == DISK_GUARD_REUSE_SKIP else disk.probe.used_percent
    cpu = pressure.get("cpu.some", {})
    readings: dict[str, float | None] = {
        "load_per_cpu": probe.load_per_cpu,
        "load5_per_cpu": probe.load5_per_cpu,
        "mem_available_gib": probe.mem_available_gib,
        "pool_committed_gib": committed / _GIB if committed is not None else None,
        "pool_admission_limit_gib": pool_limit / _GIB if pool_limit is not None else None,
        "disk_used_percent": disk_used,
        "cpu_psi_avg10": cpu.get("avg10"),
        "cpu_psi_avg60": cpu.get("avg60"),
        "cpu_psi_avg300": cpu.get("avg300"),
    }
    known = {
        key: value for key, value in readings.items()
        if value is not None and math.isfinite(value) and (value >= 0 or key == "pool_admission_limit_gib")
    }
    inputs = dict.fromkeys(readings) | known
    if len(known) < len(readings):
        return inputs, "signal_missing"
    load, mem = known["load_per_cpu"], known["mem_available_gib"]
    pool_free = known["pool_admission_limit_gib"] - known["pool_committed_gib"]
    disk_used = known["disk_used_percent"]
    avg10, avg60, avg300 = known["cpu_psi_avg10"], known["cpu_psi_avg60"], known["cpu_psi_avg300"]
    psi = admission_shadow.CANDIDATE
    if (load > 0.85 * limits.max_load_per_cpu or mem < limits.min_mem_available_gib or pool_free < reserve_gib
            or disk_used >= limits.disk_refuse_used_percent
            or avg10 > psi["stop_avg10_above"] or avg60 > psi["stop_avg60_above"]):
        return inputs, "pressure"
    if (max(load, known["load5_per_cpu"]) <= 0.70 * limits.max_load_per_cpu
            and mem >= limits.min_mem_available_gib + reserve_gib
            and pool_free >= 2 * reserve_gib
            and avg10 < psi["resume_avg10_below"] and max(avg60, avg300) < psi["resume_avg60_below"]):
        return inputs, "headroom"
    return inputs, "hysteresis"


def _effective_write_limit(
    path: Path, decision: AdmissionDecision, *, pressure: dict[str, Any] | None,
    sampled_at: float, started_at: float,
) -> tuple[int, dict[str, Any]]:
    """Read the cap, or advance it when supplied a sample under the host admission lock."""
    limits = decision.thresholds
    assert limits is not None and limits.write_scaler is not None
    scaler = limits.write_scaler
    settings = {"floor": scaler.floor, "ceiling": scaler.ceiling, "cadence_s": scaler.cadence_s}
    try:
        state = _read_write_scaler_state(path)
    except (OSError, ValueError):
        return scaler.floor, {**settings, "limit": scaler.floor, "reason": "state_unreadable"}
    previous = state.get("limit", scaler.floor)
    current = min(scaler.ceiling, max(scaler.floor, previous))
    limit = current
    receipt: dict[str, Any] = {**settings, "previous_limit": previous, "limit": limit, "changed": False}
    if pressure is None:
        return limit, {**receipt, "reason": "current_limit"}

    reserve = max_write_class_reserve_gib(limits)
    inputs, condition = _write_scaler_signals(decision, pressure, reserve)
    last_sample = state.get("sampled_at")
    if time.monotonic() - started_at > scaler.cadence_s or (last_sample is not None and sampled_at < last_sample):
        condition = "signal_stale"
    elif condition == "headroom" and decision.live_write_workers < limit:
        condition = "capacity_available"
    ordered = last_sample is not None and last_sample <= sampled_at
    decreased_at = state.get("decreased_at") if ordered else None
    # Rises are spaced on the system-wide monotonic clock: wall-clock steps cannot move it and
    # suspended time does not count. It restarts at boot. A stamp above the clock predates this
    # boot, so it is stored as the boot itself (zero) and the spacing counts the uptime, also
    # once the uptime passes the old stamp. A stamp below the clock gives the uptime less that
    # stamp. Both are lower bounds on the time since the change. A change recorded before this
    # stamp existed waits from this sample.
    now_mono = time.monotonic()
    changed_mono = state.get("changed_mono", now_mono if "last_change" in state else None)
    if changed_mono is not None and changed_mono > now_mono:
        changed_mono = 0.0
    since_change = None if changed_mono is None else now_mono - changed_mono
    reason = condition
    if limit != previous:
        reason = "bounds_changed"
    elif (condition == "pressure" and limit > scaler.floor
          and (decreased_at is None or sampled_at - decreased_at >= scaler.cadence_s)):
        limit = max(scaler.floor, limit // 2)
        decreased_at = sampled_at
    elif (condition == "headroom" and limit < scaler.ceiling
          and (since_change is None or since_change >= 2 * scaler.cadence_s)):
        limit += 1
    receipt.update(
        limit=limit, reason=reason, sampled_at=sampled_at,
        inputs={**inputs, "reserve_gib": reserve, "live_write_workers": decision.live_write_workers},
    )
    updated = {"limit": limit, "sampled_at": sampled_at}
    if "last_change" in state:
        updated["last_change"] = state["last_change"]
    if decreased_at is not None:
        updated["decreased_at"] = decreased_at
    if limit != previous:
        changed_mono = now_mono
        receipt["changed"] = True
        updated["last_change"] = receipt
    if changed_mono is not None:
        updated["changed_mono"] = changed_mono
    if not _write_admission_state_atomic(path, updated):
        return current, {**receipt, "limit": current, "changed": False, "reason": "state_unwritable"}
    return limit, receipt


def evaluate(
    mode: str,
    tasks_dir: Path,
    *,
    pid_alive: Callable[[int], bool] | None = None,
    record_liveness: Callable[[dict[str, Any]], bool | None] | None = None,
    on_dead: Callable[[Path, dict[str, Any]], bool] | None = None,
    thresholds: Thresholds | None = None,
    disk_guard: bool = True,
    record_shadow: bool = True,
    meter: str | None = None,
    meter_budget: Mapping[str, Any] | None = None,
    meter_budget_error: str | None = None,
    now: datetime | None = None,
    orchestrator: bool = False,
    agent: str | None = None,
    model: str | None = None,
    placed: bool = False,
    keeps_line: bool = False,
    update_write_limit: bool = False,
    trial_phase: str | None = None,
    run_hash: str | None = None,
) -> AdmissionDecision:
    """Decide whether a ``mode`` dispatch may start a worker on this host now.

    ``on_dead`` receives every active record whose pid is dead or whose
    dispatcher is provably gone (the caller marks it ``crashed``) and returns
    ``True`` only when it wrote the record; ``swept_task_ids`` and the receipt's
    ``swept_crashed`` list only those. Without it the records are only reported. The disk is only measured; only the
    refuse watermark refuses. Report-only callers pass ``record_shadow=False`` without a trial phase
    to keep PSI diagnostics without reading or writing journal state. Live trial phases also journal
    the existing sample when peak and scaler updates are disabled.
    ``disk_guard=False``
    (a dispatch that reuses an existing worktree) skips the disk check and
    the alert. Invalid threshold environment variables raise
    ``ValueError``. A missing or incompatible product policy raises
    ``ProductPolicyError`` (a ``ValueError``) for every mode, read-only
    included, before anything is read or swept (#12680). ``orchestrator=True``
    admits an orchestrator turn, which takes no write slot: the host and per-meter
    write-worker caps do not apply to it, while every host, pool, test-slot, disk
    and meter budget, rate-limit and cadence check still does (DRIVERS-1122).
    A local non-write mode (read-only) also needs a measurable load within the CPU
    limit (#2771), shared pool headroom (#2107) and, on a ``READ_ONLY_CONSERVE_METERS``
    meter, an open drain plan (#2439). ``keeps_line=True`` marks ordinary new work: in any mode it waits while
    its account is ahead of its even line (``pool_pace.line``). Every mode is held by an
    active release hold (:func:`release_hold_refusal`, #2132) unless its process names the
    hold's nonce in ``LU_RELEASE_HOLD_NONCE``.
    ``update_write_limit=True`` samples the configured scaler for local write workers.
    Its caller holds :func:`admission_lock`. Other callers only read the current cap.
    """
    load_product_policy()
    pause_failure = release_pause_refusal(tasks_dir)
    if mode not in WRITE_CAPABLE_MODES and pause_failure is not None:
        return AdmissionDecision(
            mode=mode,
            admitted=False,
            failures=(LimitFailure("release_pause", pause_failure),),
            release_pause_refused=True,
        )
    writer = mode in WRITE_CAPABLE_MODES
    limits = thresholds or load_thresholds()
    clock = now or datetime.now(UTC)
    scan = scan_task_records(
        tasks_dir, pid_alive=pid_alive, record_liveness=record_liveness, now=clock,
        meter=meter, min_interval_s=limits.min_meter_launch_interval_s,
    )
    dead_ids = [(str(state.get("task_id") or path.stem), path, state) for path, state in scan.dead]
    # Only a confirmed write is reported as swept: on_dead may decline (the record changed, or death is
    # no longer proved) or be refused by the writer (#1440).
    swept_ids: list[str] = []
    if on_dead is not None:
        for task_id, path, state in dead_ids:
            if on_dead(path, state) is True:
                swept_ids.append(task_id)
    failures: list[str] = []
    release_pause_refused = pause_failure is not None
    if pause_failure is not None:
        failures.append(LimitFailure("release_pause", pause_failure))
    hold_failure = release_hold_refusal(
        tasks_dir, limits, now=clock.timestamp(), holder_nonce=os.environ.get(ENV_RELEASE_HOLD_NONCE) or None,
    )
    if hold_failure is not None:
        failures.append(LimitFailure("release_hold", hold_failure))
    orchestrator_cap_refused = False
    live_orchestrator_ids = scan.live_orchestrator_ids
    if orchestrator:
        try:
            verified_orchestrators = _verified_live_orchestrators(
                tasks_dir, pid_alive=pid_alive, record_liveness=record_liveness, now=clock,
            )
        except (OSError, ValueError) as exc:
            orchestrator_cap_refused = True
            failures.append(LimitFailure(
                "orchestrator_turns", f"orchestrator_cap_unknown: {exc}: cannot verify live orchestrator turn count",
            ))
        else:
            combined_orchestrators = tuple(sorted(set(scan.live_orchestrator_ids) | set(verified_orchestrators)))
            live_orchestrator_ids = combined_orchestrators
            live_orch_count = len(combined_orchestrators)
            if live_orch_count >= limits.max_live_orchestrators:
                orchestrator_cap_refused = True
                failures.append(LimitFailure(
                    "orchestrator_turns",
                    f"live orchestrator turns {live_orch_count}/{limits.max_live_orchestrators} reached the cap "
                    f"({ENV_MAX_LIVE_ORCHESTRATORS}={limits.max_live_orchestrators})",
                ))
    if placed:
        meter_check = _worker_meter_check(
            meter, meter_budget, meter_budget_error, clock, limits, scan, orchestrator, agent=agent, model=model,
            keeps_line=keeps_line,
        )
        if meter_check is not None and meter_check.defer is not None:
            failures.append(LimitFailure("subscription", meter_check.clause()))
        placed_decision = AdmissionDecision(
            mode=mode,
            admitted=not failures,
            thresholds=limits,
            failures=tuple(failures),
            meter=meter_check,
            live_task_ids=scan.live_task_ids,
            placed_write_workers=scan.placed_write_workers,
            dead_task_ids=tuple(task_id for task_id, _path, _state in dead_ids),
            swept_task_ids=tuple(swept_ids),
            live_worker_ids=_worker_ids(scan.live_workers),
            live_orchestrator_ids=live_orchestrator_ids,
            orchestrator_cap_refused=orchestrator_cap_refused,
            release_pause_refused=release_pause_refused,
        )
        placed_mem_psi = probe_memory_pressure()
        return replace(
            placed_decision,
            psi_shadow=observe_pressure(
                None,
                limits,
                phase="evaluate",
                decision=placed_decision,
                record=record_shadow,
                mode=mode,
                orchestrator=orchestrator,
                placed=True,
                memory_psi=placed_mem_psi,
            ),
        )
    # One reserve snapshot per decision (#2311): every pool consumer below reads the same measured reserves.
    pool_limits, reserve_basis = measured_class_reserves(limits, tasks_dir, now=clock)
    if not writer:
        started = time.monotonic()
        probe, load_defer, load_failure = _read_only_load(limits)
        if load_defer is not None:
            failures.append(LimitFailure("load" if load_defer is LoadDefer.ABOVE_LIMIT else "host_reading", load_failure))
        if (mem_failure := _memory_floor_failure(probe, limits)) is not None:
            failures.append(mem_failure)
        memory_psi = probe_memory_pressure()
        memory_pressure_reason, memory_pressure_failure = check_memory_pressure(memory_psi, limits)
        memory_pressure_refused = memory_pressure_failure is not None
        if memory_pressure_failure is not None:
            failures.append(LimitFailure("host_reading" if memory_pressure_reason == MEMORY_PRESSURE_UNKNOWN else "memory_pressure",
                                         memory_pressure_failure))
        meter_check = _read_only_meter_check(
            meter, meter_budget, meter_budget_error, clock, limits, scan, agent=agent, keeps_line=keeps_line,
        )
        if meter_check is not None and meter_check.defer is not None:
            failures.append(LimitFailure("subscription", meter_check.clause()))
        outcome = _pool_check(
            pool_limits,
            scan.live_workers,
            mode=mode,
            agent=agent,
            orchestrator=orchestrator,
            now=clock,
            tasks_dir=tasks_dir,
            record_hwm=record_shadow,
            slots=probe_test_slots,
            reserve_basis=reserve_basis,
        )
        if outcome.failure is not None:
            failures.append(outcome.failure)
        ro_decision = AdmissionDecision(
            mode=mode,
            admitted=not failures,
            thresholds=limits,
            probe=probe,
            load_defer=load_defer,
            memory_psi=memory_psi,
            memory_pressure_refused=memory_pressure_refused,
            memory_pressure_reason=memory_pressure_reason,
            live_task_ids=scan.live_task_ids,
            placed_write_workers=scan.placed_write_workers,
            dead_task_ids=tuple(task_id for task_id, _path, _state in dead_ids),
            swept_task_ids=tuple(swept_ids),
            failures=tuple(failures),
            meter=meter_check,
            live_orchestrator_ids=live_orchestrator_ids,
            orchestrator_cap_refused=orchestrator_cap_refused,
            release_pause_refused=release_pause_refused,
            live_worker_ids=_worker_ids(scan.live_workers),
            **_pool_fields(outcome, pool_limits, reserve_basis),
        )
        return _observe_local(ro_decision, limits, started, record=record_shadow, orchestrator=orchestrator,
                              trial_phase=trial_phase, run_hash=run_hash)
    sampling_started = time.monotonic()
    sample_clock = now or datetime.now(UTC)
    probe = probe_host()
    memory_psi = probe_memory_pressure()
    memory_pressure_reason, memory_pressure_failure = check_memory_pressure(memory_psi, limits)
    memory_pressure_refused = memory_pressure_failure is not None
    live = len(scan.live_task_ids)
    cap_failure_index = len(failures)
    if memory_pressure_failure is not None:
        failures.append(LimitFailure("host_reading" if memory_pressure_reason == MEMORY_PRESSURE_UNKNOWN else "memory_pressure",
                                         memory_pressure_failure))
    meter_check = _worker_meter_check(
        meter, meter_budget, meter_budget_error, clock, limits, scan, orchestrator, agent=agent, model=model,
        keeps_line=keeps_line,
    )
    if meter_check is not None and meter_check.defer is not None:
        failures.append(LimitFailure("subscription", meter_check.clause()))
    failures.extend(host_failures(probe, limits))
    slots = probe_test_slots()
    outcome = _pool_check(
        pool_limits,
        scan.live_workers,
        mode=mode,
        agent=agent,
        orchestrator=orchestrator,
        now=clock,
        tasks_dir=tasks_dir,
        record_hwm=record_shadow,
        slots=lambda: slots,
        reserve_basis=reserve_basis,
    )
    if outcome.failure is not None:
        failures.append(outcome.failure)
    if slots.depth is not None and slots.depth > limits.max_test_slot_queue:
        failures.append(LimitFailure(
            "test_slots",
            f"test-slot queue {slots.depth} is longer than {limits.max_test_slot_queue} waiting runs "
            f"({ENV_MAX_TEST_SLOT_QUEUE}={limits.max_test_slot_queue})",
        ))
    if not disk_guard:
        disk, disk_failure = DiskCheck(probe=DiskProbe(skipped=DISK_GUARD_REUSE_SKIP)), None
    else:
        disk, disk_failure = check_disk(limits)
    if disk_failure is not None:
        failures.append(LimitFailure("disk", disk_failure))
    disk_used = disk.probe.used_percent
    if disk_used is not None and disk_used >= limits.disk_alert_used_percent:
        alert = maybe_alert_disk(tasks_dir, disk, limits, refused=disk_failure is not None)
        disk = replace(disk, alert=alert)
    decision = AdmissionDecision(
        mode=mode,
        admitted=not failures,
        thresholds=limits,
        probe=probe,
        live_task_ids=scan.live_task_ids,
        placed_write_workers=scan.placed_write_workers,
        dead_task_ids=tuple(task_id for task_id, _path, _state in dead_ids),
        swept_task_ids=tuple(swept_ids),
        failures=tuple(failures),
        slots=slots,
        disk=disk,
        memory_psi=memory_psi,
        memory_pressure_refused=memory_pressure_refused,
        memory_pressure_reason=memory_pressure_reason,
        meter=meter_check,
        live_orchestrator_ids=live_orchestrator_ids,
        orchestrator_cap_refused=orchestrator_cap_refused,
        release_pause_refused=release_pause_refused,
        live_worker_ids=_worker_ids(scan.live_workers),
        **_pool_fields(outcome, pool_limits, reserve_basis),
    )
    pressure = None
    if not orchestrator and limits.write_scaler is not None:
        if update_write_limit and record_shadow and not (pause_failure or hold_failure):
            pressure = _pressure_with_memory_sample(memory_psi)
        # Preserve the scaler's configured headroom and account for larger measured cold starts.
        scaler_limits = max((limits, pool_limits), key=max_write_class_reserve_gib)
        cap, receipt = _effective_write_limit(
            tasks_dir / WRITE_SCALER_STATE_NAME, replace(decision, thresholds=scaler_limits),
            pressure=pressure, sampled_at=sample_clock.timestamp(),
            started_at=sampling_started,
        )
        limits = replace(limits, max_live_write_workers=cap)
        binding = outcome.pool.binding
        warning = (
            write_cap_feasibility_warning(replace(scaler_limits, max_live_write_workers=cap), *binding)
            if outcome.admission_limit_bytes is not None and binding is not None else None
        )
        if warning is not None:
            _logger.warning("dispatch admission: %s", warning)
        decision = replace(decision, thresholds=limits, write_scaler=receipt, pool_feasibility_warning=warning)
    if not orchestrator and live >= limits.max_live_write_workers:
        setting = ENV_MAX_LIVE_WRITE_WORKERS if limits.write_scaler is None else "write scaler"
        failures.insert(
            cap_failure_index,
            LimitFailure("write_workers", f"live write workers {live}/{limits.max_live_write_workers} reached the cap "
                         f"({setting}={limits.max_live_write_workers})"),
        )
        decision = replace(decision, admitted=False, failures=tuple(failures))
    return _observe_local(decision, limits, sampling_started, record=record_shadow, orchestrator=orchestrator,
                          trial_phase=trial_phase, run_hash=run_hash, pressure=pressure)


def _meter_line(meter: str, budget: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """``pool_pace.line`` of the meter's pool. Without a current budget it names that and holds nothing."""
    from lu_machinery.dispatcher import pool_pace

    if not isinstance(budget, Mapping):
        return {"unknown": "budget_unreadable", "starts_at": None}
    if not pool_pace.is_current(budget, now):
        return {"unknown": "budget_stale", "starts_at": None}
    return pool_pace.line(_pool_verdict(meter, budget), now)


def _worker_meter_check(
    meter: str | None, budget: Mapping[str, Any] | None, budget_error: str | None, clock: datetime,
    limits: Thresholds, scan: WorkerScan, orchestrator: bool,
    *, agent: str | None = None, model: str | None = None, keeps_line: bool = False,
) -> MeterCheck | None:
    if meter is None:
        return None
    line = _meter_line(meter, budget, clock) if keeps_line else None
    telemetry, monitor_defer = _meter_defer(
        meter, budget, clock, budget_error=budget_error, agent=agent, model=model,
    )
    cap = limits.max_live_write_workers_per_meter
    if telemetry != "fresh":
        cap = min(cap, limits.max_live_write_workers_per_meter_unknown)
    # A plan closure outlasts any rate-limit cooldown, so its reason is the one reported.
    if monitor_defer in (MeterDefer.CONSERVE, MeterDefer.OWNER_RESERVE):
        defer: MeterDefer | None = monitor_defer
    else:
        defer = MeterDefer.RATE_LIMITED if scan.meter_recently_rate_limited else monitor_defer
    interval = limits.min_meter_launch_interval_s
    retry_in = 0.0
    # With a cap of zero no wait helps a writer: the cap refuses it, whatever the line says.
    if defer is None and cap > 0 and line is not None and line["starts_at"] is not None:
        defer = MeterDefer.AHEAD_OF_LINE
    if defer is None and not orchestrator and scan.live_on_meter >= cap:
        defer = MeterDefer.CAP
    if defer is None and scan.last_meter_launch_age_s is not None:
        defer = MeterDefer.CADENCE
        retry_in = interval - scan.last_meter_launch_age_s
    return MeterCheck(meter, scan.live_on_meter, cap, interval, defer, retry_in, telemetry, line)


def _read_only_meter_check(
    meter: str | None, budget: Mapping[str, Any] | None, budget_error: str | None, clock: datetime,
    limits: Thresholds, scan: WorkerScan, *, agent: str | None = None, keeps_line: bool = False,
) -> MeterCheck | None:
    """The meter check of a read-only dispatch, or None.

    A read-only dispatch takes no write slot, so only two things hold it: a plan closure or the bot's reserve of
    a ``READ_ONLY_CONSERVE_METERS`` meter, and for ordinary work an account ahead of its even line.
    """
    if meter is None or not (keeps_line or meter in READ_ONLY_CONSERVE_METERS):
        return None
    telemetry, defer = _meter_defer(meter, budget, clock, budget_error=budget_error, agent=agent)
    line = _meter_line(meter, budget, clock) if keeps_line else None
    if defer not in (MeterDefer.CONSERVE, MeterDefer.OWNER_RESERVE) or meter not in READ_ONLY_CONSERVE_METERS:
        if line is None:
            return None
        defer = MeterDefer.AHEAD_OF_LINE if line["starts_at"] is not None else None
    cap = limits.max_live_write_workers_per_meter
    if telemetry != "fresh":
        cap = min(cap, limits.max_live_write_workers_per_meter_unknown)
    return MeterCheck(meter, scan.live_on_meter, cap, limits.min_meter_launch_interval_s, defer,
                      telemetry=telemetry, line=line)


def read_only_routes_admission(
    tasks_dir: Path,
    agents: Iterable[str],
    *,
    thresholds: Thresholds | None = None,
    now: datetime | None = None,
) -> tuple[str | None, str]:
    """``(refusal, status)``: whether read-only workers of ``agents`` can all be admitted together now.

    A refusal names its limit (:class:`LimitFailure`), as the routes' own admission does.

    Report-only (admission-reserve-fix, release-cut preflight): it neither sweeps, records HWM state nor writes
    anything. A release pause, active release hold or load deferral refuses, as the routes' own admission would.
    So does a shared pool that cannot fit every route's read-only reserve at once. A skipped or unmeasured pool refuses
    nothing (``status`` says why) and the routes' own admission still decides.
    """
    limits = thresholds or load_thresholds()
    clock = now or datetime.now(UTC)
    agent_list = sorted(agents)
    if (pause := release_pause_refusal(tasks_dir)) is not None:
        return LimitFailure("release_pause", pause), "release pause active"
    if (hold := release_hold_refusal(tasks_dir, limits, now=clock.timestamp(), holder_nonce=None)) is not None:
        unreadable = hold.startswith(RELEASE_HOLD_UNREADABLE)
        return LimitFailure("host_reading" if unreadable else "release_hold", hold), "release hold active"
    started = time.monotonic()
    probe, load_defer, load_failure = _read_only_load(limits)
    if load_defer is not None and (not limits.server_full.enforce or load_defer == LoadDefer.UNAVAILABLE):
        return LimitFailure("load" if load_defer is LoadDefer.ABOVE_LIMIT else "host_reading", load_failure), load_failure
    memory_psi = probe_memory_pressure()
    psi_reason, psi_failure = check_memory_pressure(memory_psi, limits)
    if psi_failure is not None:
        return LimitFailure("host_reading" if psi_reason == MEMORY_PRESSURE_UNKNOWN else "memory_pressure",
                            psi_failure), psi_failure
    if limits.server_full.enforce:
        gate = AdmissionDecision("read-only", True, probe=probe, memory_psi=memory_psi)
        check = server_check(gate, limits, _pressure_with_memory_sample(memory_psi), started,
                             phase="evaluate", record=False)
        if check.failures:
            return check.failures[0], check.failures[0]
    limits, _basis = measured_class_reserves(limits, tasks_dir, now=clock)
    reserves = [worker_reserve_for("read-only", agent, limits) for agent in agent_list]
    total = sum(gib for _class, gib in reserves)
    scan = scan_task_records(tasks_dir, now=clock)
    outcome = _pool_check(
        limits, scan.live_workers, mode="read-only", now=clock, tasks_dir=tasks_dir, record_hwm=False,
        slots=probe_test_slots, incoming_reserve_gib=total, reserve_basis=_basis,
    )
    group, memory = outcome.pool.binding or (pool_headroom.POOL_SLICE, None)
    if outcome.summary is None or memory is None or memory.limit is None:
        if outcome.failure:
            return outcome.failure, outcome.failure
        return None, f"shared pool not measured ({outcome.pool.skipped or 'no memory.high'})"
    committed = memory.nonreclaimable + outcome.summary.pending_bytes
    need = ", ".join(f"{reserve_class} {gib:g}" for reserve_class, gib in reserves)
    status = (
        f"{group} committed {committed / _GIB:.1f} GiB of {memory.limit_name} "
        f"{memory.limit / _GIB:.1f} GiB ({len(scan.live_workers)} live worker(s)); "
        f"the routes need {total:g} GiB ({need})"
    )
    if outcome.failure is None:
        return None, status
    # A reserve above the whole limit is a wrong setting: no worker's end makes room for it.
    limit = "worker_memory_pool" if outcome.pool.reserve_bytes <= memory.limit else "worker_memory_reserve"
    return LimitFailure(limit, f"read-only routes cannot be admitted together now: {status}"), status


def _worker_ids(workers: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(str(state.get("task_id")) for state in workers)


def _pool_fields(outcome: PoolOutcome, limits: Thresholds, basis: Mapping[str, str]) -> dict[str, Any]:
    """The :class:`AdmissionDecision` fields one pool check fills."""
    summary = outcome.summary
    return {
        "pool": outcome.pool,
        "pool_pending_bytes": summary.pending_bytes if summary is not None else None,
        "pool_reserve_class": outcome.reserve_class,
        "pool_incoming_reserve_gib": outcome.incoming_reserve_gib,
        "pool_measured_worker_bytes": summary.measured_nonreclaimable_bytes if summary is not None else None,
        "pool_unmeasured_workers": summary.unmeasured_workers if summary is not None else None,
        "pool_decayed_workers": summary.decayed_workers if summary is not None else None,
        "pool_burst_bytes": summary.burst_pool_bytes if summary is not None else None,
        "slot_charge": summary.slot_charge if summary else 0,
        "worker_budget": sum(w.effective_reserve_bytes for w in summary.workers) if summary else 0,
        "pool_decayed_write_workers": summary.decayed_write_workers if summary is not None else None,
        "pool_admission_limit_bytes": outcome.admission_limit_bytes,
        "pool_feasibility_warning": outcome.feasibility_warning,
        "pool_reserve_basis": outcome.reserve_basis,
        "test_slot_mem_gib": limits.test_slot_mem_gib,
        "test_slot_mem_basis": basis.get(_TEST_SLOT_PEAK, "configured"),
    }


@dataclass(frozen=True)
class PoolOutcome:
    """One shared-pool check: the sample, the accounting, the incoming reserve and any refusal or warning."""

    pool: pool_headroom.PoolCheck
    summary: PoolPendingSummary | None
    reserve_class: str
    incoming_reserve_gib: float
    failure: str | None = None
    # The limit this dispatch was checked against: memory.high of the group with the least room, less the
    # read-only headroom for a writer.
    admission_limit_bytes: int | None = None
    feasibility_warning: str | None = None
    # How the incoming class reserve was set: measured peaks (#2311), or ``None`` for the configured matrix.
    reserve_basis: str | None = None


def max_write_class_reserve_gib(limits: Thresholds) -> float:
    """The largest cold reserve a new write-capable worker can book: any write class, or the fallback."""
    return max(
        [limits.worker_mem_reserve_gib]
        + [gib for key, gib in limits.worker_mem_reserve_matrix_gib if _reserve_class_write(key)]
    )


def write_cap_feasibility_warning(limits: Thresholds, group: str, memory: pool_headroom.SliceMemory) -> str | None:
    """Why the effective write cap cannot all start cold under this group's limit, or ``None``.

    Warn-only (admission-reserve-fix): the pool check still decides. A cap this pool cannot hold means new
    write workers are bounded by pool memory, not by the cap, until earlier workers warm and decay.
    """
    if memory.limit is None:
        return None
    ceiling = memory.limit - int(limits.write_admission_headroom_gib * _GIB)
    reserve = max_write_class_reserve_gib(limits)
    booked = limits.max_live_write_workers * reserve
    if booked * _GIB <= ceiling:
        return None
    cap_setting = ENV_MAX_LIVE_WRITE_WORKERS if limits.write_scaler is None else "write scaler"
    return (
        f"config warning: {cap_setting}={limits.max_live_write_workers} write workers x "
        f"{reserve:g} GiB cold write reserve = {booked:g} GiB exceeds the {max(ceiling, 0) / _GIB:.1f} GiB "
        f"write ceiling ({group} memory.high {memory.limit / _GIB:.1f} GiB less "
        f"{ENV_WRITE_ADMISSION_HEADROOM_GIB}={limits.write_admission_headroom_gib:g}); "
        "pool memory, not the cap, bounds cold write workers"
    )


def _pool_check(
    limits: Thresholds,
    workers: tuple[Mapping[str, Any], ...],
    *,
    mode: str | None = None,
    agent: str | None = None,
    orchestrator: bool = False,
    now: datetime | None = None,
    tasks_dir: Path | None = None,
    record_hwm: bool = False,
    slots: Callable[[], SlotQueueProbe] | None = None,
    incoming_reserve_gib: float | None = None,
    reserve_basis: Mapping[str, str] | None = None,
) -> PoolOutcome:
    """The pool sample, calibrated pending reserve summary, reserve class, incoming reserve, and refusal if over limit.

    The pending summary is ``None`` when the pool check is skipped. An uncapped pool always fits. ``slots`` is
    read only when the pool is measured. A write-capable dispatch (write worker or orchestrator turn) must also
    leave ``write_admission_headroom_gib`` of ``memory.high`` free for read-only work (admission-reserve-fix).
    Pending reserves, incoming reserve and headroom are the same for the pool and the workers' slice inside it, so
    the group with the least room decides for both (:attr:`~pool_headroom.PoolCheck.binding`).
    ``incoming_reserve_gib`` replaces the incoming worker's class reserve (several routes checked together).
    ``limits`` carries the decision's resolved class reserves (:func:`measured_class_reserves`) and
    ``reserve_basis`` their basis per class.
    """
    reserve_class, class_reserve_gib = worker_reserve_for(mode, agent, limits, orchestrator=orchestrator)
    basis = (reserve_basis or {}).get(reserve_class) if incoming_reserve_gib is None else None
    if incoming_reserve_gib is None:
        incoming_reserve_gib = class_reserve_gib
    pool = probe_pool(incoming_reserve_gib)
    binding = pool.binding
    if pool.skipped is not None or binding is None:
        # WARNING, not INFO: callers such as dispatch.py configure no logging,
        # so only WARNING and above reach stderr. The admitted line also
        # carries the reason through summary().
        log = _logger.debug if pool.skipped == TEST_HOST_POOL_SKIP else _logger.warning
        log("dispatch admission: shared pool check skipped: %s", pool.skipped)
        if pool.skipped != TEST_HOST_POOL_SKIP and not skip_host_slots():
            try:
                active = admission_memory.published(test_slots.pool_dir())
            except (OSError, test_slots.SlotError):
                active = True
            if active:
                return PoolOutcome(pool, None, reserve_class, incoming_reserve_gib, _NO_MEMORY_AUTHORITY)
        return PoolOutcome(pool, None, reserve_class, incoming_reserve_gib, reserve_basis=basis)
    if pool.dispatch_error is not None:
        return PoolOutcome(pool, None, reserve_class, incoming_reserve_gib, LimitFailure("host_reading", pool.failure()))
    group, memory = binding
    snapshot = slots() if slots is not None else None
    if snapshot and (snapshot.memory_error or (snapshot.skipped and snapshot.skipped != TEST_HOST_POOL_SKIP
                                                and snapshot.skipped != "pool disabled")):
        return PoolOutcome(pool, None, reserve_class, incoming_reserve_gib, _NO_MEMORY_AUTHORITY)
    summary = summarize_pool_pending(
        workers,
        limits,
        pool_headroom.default_pool_cgroup(),
        now=now,
        tasks_dir=tasks_dir,
        record_hwm=record_hwm,
        slots=snapshot,
    )
    pending = summary.pending_bytes
    if memory.limit is None:
        return PoolOutcome(pool, summary, reserve_class, incoming_reserve_gib, reserve_basis=basis)
    writer = orchestrator or mode in WRITE_CAPABLE_MODES
    headroom = int(limits.write_admission_headroom_gib * _GIB) if writer else 0
    limit = memory.limit - headroom
    warning = (
        write_cap_feasibility_warning(limits, group, memory)
        if writer and not orchestrator and limits.write_scaler is None else None
    )
    if warning is not None:
        _logger.warning("dispatch admission: %s", warning)
    outcome = PoolOutcome(
        pool, summary, reserve_class, incoming_reserve_gib, admission_limit_bytes=limit, feasibility_warning=warning,
        reserve_basis=basis,
    )
    if memory.nonreclaimable + pending + pool.reserve_bytes <= limit:
        return outcome
    burst = (
        f"; {summary.burst_pool_bytes / _GIB:.1f} GiB of it a shared test-burst pool for "
        f"{summary.decayed_write_workers} warm write worker(s)"
        if summary.burst_pool_bytes else ""
    )
    ceiling = f"{memory.limit_name} {memory.limit / _GIB:.1f} GiB"
    settings = f"{ENV_WORKER_MEM_RESERVE_GIB}={limits.worker_mem_reserve_gib:g}"
    if headroom:
        ceiling += f" less {limits.write_admission_headroom_gib:g} GiB read-only headroom"
        settings = f"{ENV_WRITE_ADMISSION_HEADROOM_GIB}={limits.write_admission_headroom_gib:g}, {settings}"
    by_class: dict[str, tuple[int, int, int]] = {}
    for entry in summary.workers:
        used, unused, unmeasured = by_class.get(entry.reserve_class, (0, 0, 0))
        by_class[entry.reserve_class] = (
            used + (entry.measured_nonreclaimable_bytes or 0), unused + entry.pending_bytes,
            unmeasured + entry.unmeasured,
        )
    classes = ", ".join(
        f"{worker_class} [{used / _GIB:.2f} GiB measured, {unused / _GIB:.2f} GiB unused reserve"
        + (f", {unmeasured} unmeasured]" if unmeasured else "]")
        for worker_class, (used, unused, unmeasured) in sorted(by_class.items())
    )
    return replace(outcome, failure=LimitFailure(
        "worker_memory_pool",
        f"{group} committed memory {(memory.nonreclaimable + pending) / _GIB:.1f} GiB "
        f"(non-cache use {memory.nonreclaimable / _GIB:.1f} GiB plus {pending / _GIB:.1f} GiB of reserves "
        f"not yet used by {len(workers)} live worker(s) of every mode; "
        f"{summary.unmeasured_workers} unmeasured, {summary.decayed_workers} decayed{burst}) "
        f"plus a {incoming_reserve_gib:g} GiB worker reserve ({reserve_class}"
        + (f", {basis}" if basis else "") + f") exceeds {ceiling} ({settings})"
        + (f". By worker class: {classes}" if classes else ""),
    ))


@contextlib.contextmanager
def admission_lock(
    tasks_dir: Path, *, timeout_s: float = DEFAULT_LOCK_TIMEOUT_S, name: str = LOCK_FILE_NAME,
) -> Iterator[None]:
    """Host-wide exclusive lock around count → check → record publication."""
    tasks_dir.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(tasks_dir / name, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    if name == LOCK_FILE_NAME:
                        server_full.lock_timeout()
                    raise AdmissionLockTimeout(
                        f"another dispatch held {tasks_dir / name} for more than {timeout_s:g}s"
                    ) from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
