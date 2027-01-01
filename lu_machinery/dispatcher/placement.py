"""Placement core for "one brain, many hands" (multi-server design v10, Step 0a).

Main keeps every decision: the dispatcher, the task store, admission, Fleet and GitHub. A remote server only runs
what main starts and returns sealed files. This module is the main-side half of that protocol and an in-process
stand-in for the remote half, so the fault cases can be proven without a second server or SSH:

* ``Hands``: the narrow remote surface (prepare, put, start, check, stop, get, release, list). ``InProcessHands``
  implements it in memory with fault switches (lost replies, missing seal, held cgroup, interrupted transfer).
* ``place``: the balancer. With the setting off (the default) it returns main without reading any snapshot.
* ``ChargeIndex``: one file per placement charge, written before the hold and removed only after a confirmed
  remote release.
* ``PlacementRun``: the main-side placement record. One durable ``starting`` row per launch before ``start``,
  which is sent once; cancellation is a durable mark that needs no PID; ``RemoteChild`` opens the import barrier
  only when the unit is collected, its cgroup is gone and its seal is present; ``prepare`` refuses a checkout the
  boundary would refuse before any start; ``commit`` is the single locked decision, durably claimed before the
  verified result and artifacts become visible, that promotes them and opens the final Fleet publication.
* ``reconcile``: index-first charge recovery, run with no lock held during remote calls.

``PlacementSettings.enabled`` is false by default.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import stat
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from subprocess import SubprocessError, TimeoutExpired
from typing import Any, Literal, Protocol, TypeGuard, cast

from lu_machinery import state_paths
from lu_machinery.agent_runtime import agy_accounts
from lu_machinery.common import json_depth, task_scratch
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.common.nofollow_walk import ComponentOpenError, open_directory_component
from lu_machinery.common.repo_root import MachineryConfigError, configured_state_root
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.dispatcher import agy_sandbox, pool_selector, providers, scratch, write_boundary
from lu_machinery.dispatcher.placement_base import (
    _BLOB,
    _ID,
    _JSON_MAX_DEPTH,
    _NONCE,
    _SHA256,
    MAIN,
    PLACED_MODES,
    PlacementError,
    _check_within,
    _fsync_dir,
    _mkdir_durable,
    _read_json,
    _sha256,
    _unlink_durable,
    _write_json,
    inputs_digest,
    is_push_gate,
    launch_digest,
    run_hash,
    unit_name,
)
from lu_machinery.dispatcher.store import TERMINAL, _record_artifact_directory
from lu_machinery.orchestration import dispatch_isolation, server_full
from lu_machinery.orchestration.task_record_store import task_state_lock

WEIGHTS = {"prefer": 1.5, "normal": 1.0, "less_often": 0.5, "manual_only": 0.0}
# Files a seal may list besides declared result files; the parser reads the first three in full.
PARSER_INPUTS = ("stdout", "stderr", "final")
RECEIPT_BLOB = "receipt"
AUDIT_BLOB = "change-audit"
SOURCES_BLOB = "sources-capture"
DELIVERY_BLOB = "final-delivery"
SESSION_BLOB = "session"
ARTIFACT_MANIFEST = "artifact-manifest"
TEST_ARTIFACTS_BLOB = "test-artifacts"
AUTO_ARTIFACT_FILES = 1200  # not-a-parameter: headroom over the 1,039-file incident
AUTO_ARTIFACT_BYTES = 64 * 1024**2  # not-a-parameter: automatic copies only, below the hard import budget
MAX_ARTIFACT_FILES = 2048  # not-a-parameter: shared wire limit for numbered artifact blobs
_MAX_ARTIFACT_DIRS = 1024  # not-a-parameter: shared tree limit for peer export and main validation
_MAX_ARTIFACT_OMISSIONS = MAX_ARTIFACT_FILES + _MAX_ARTIFACT_DIRS
# A placed write run's deliverable: a Git bundle of the commits it made on its start head, which main lands.
COMMITS_BLOB = "commits"
# On-demand recovery metadata and bundle for a non-done placed write run (#3492).
RECOVERY_META_BLOB = "recovery-manifest"
RECOVERY_BUNDLE_BLOB = "recovery-bundle"
_RECORD_TEXT_MAX = 1024  # at most this much of a remote refusal's text enters the record's error
SETTINGS_ENV = "LU_PLACEMENT_SETTINGS"
CLOSED_SERVER_ENV = "LU_DISPATCH_CLOSED_SERVER_FILE"
_SETTINGS_MAX_BYTES = 64 * 1024
_PRIVATE_V4_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_PRIVATE_V6_NETWORK = ipaddress.IPv6Network("fc00::/7")
RECENT_START_WINDOW_S = 60.0  # not-a-parameter: 1-minute kernel loadavg lag window (#3584)
RECENT_START_LOAD_STEP = 0.30  # not-a-parameter: immediate per-start load credit before loadavg rises (#3584)
SERVER_BALANCE_MARGIN = 0.25  # not-a-parameter: anti-flapping margin preferring peer near equal load (#3584)
PLACED_AGENTS = frozenset({"agy", "claude", "codex", "cursor", "grok", "opencode"})
PLACED_DEADLINES = ("hard_timeout", "silence_timeout", "initial_response_timeout")
# Agents whose workspace-write run may be placed: the peer runs them as main runs a write worker, in a checkout of
# the start head, and main lands their commits (``worker._land_placed_commits``).
PLACED_WRITE_AGENTS = frozenset({"agy", "claude", "codex"})
_SOURCES_OPTIONS = frozenset({"language_lane", "research_task_family", "research_track"})
_SHORT_OPTIONS = frozenset({"rules", "rules_sha256", "research_role"})
PLACED_OPTIONS = _SOURCES_OPTIONS | _SHORT_OPTIONS | frozenset({
    "continuation", "start_page", "start_page_sha256", "start_time", "start_project", "start_sender", "start_head",
    "data_class", "max_budget_usd", "max_tokens", "pr", "require_review_verdict", "review_profile",
    "review_mode", "review_author_model", "risk", "placement_github_networks", "push_gate"})
# Why an uncommitted run's imported delivery was never published, by the status it settled with.
_ABANDONED = {"cancelled": "cancelled", "timeout": "expired", "crashed": "crashed", "failed": "failed",
              "rate_limited": "rate_limited", "no_deliverable": "no_deliverable"}
# Launch states main has proven quiet: fenced and checked, or collected and imported.
_QUIET_LAUNCH = frozenset({"stopped", "imported"})


class PlacementImportRefused(PlacementError):
    def __init__(self, reason: str, detail: str = "", *, stderr_tail: str = "") -> None:
        self.stderr_tail = stderr_tail
        if stderr_tail:
            # As on ordinary nonzero exits, an untrusted diagnostic cannot become a billing signal.
            excerpt = "see stderr log" if pool_selector.pool_exhausted(stderr_tail) else stderr_tail
            reason += f": no receipt; {excerpt}"
        super().__init__(f"placement_import_refused:{reason}", detail)


class CopyPending(Exception):
    """A start must leave this run charged for a later settlement."""


class HandsUnreachable(Exception):
    """No connection: nothing is known about what the server did."""


class HandsReplyLost(Exception):
    """The request was sent; the reply never arrived (the server may have acted)."""


class HandsRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PublishRefused(Exception):
    """Fleet definitively refused the publication; nothing was committed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class PlacementSettings:
    """Placement settings. Every field has a documented default; ``enabled`` is false until the operator GO."""

    enabled: bool = False
    snapshot_max_age_s: float = 30.0
    chunk_bytes: int = 8 * 1024 * 1024
    upload_budget_bytes: int = 64 * 1024 * 1024
    import_budget_bytes: int = 512 * 1024 * 1024
    import_free_floor_bytes: int = 1024 * 1024 * 1024
    parser_input_bytes: int = 64 * 1024 * 1024
    max_result_files: int = MAX_ARTIFACT_FILES + 32  # manifest, parser inputs, receipt and other launch outputs
    import_seconds: float = 600.0
    unreachable_grace_s: float = 120.0
    # Between scheduled checks. A fresh shared cgroup observation can save the round trip.
    retry_interval_s: float = 15.0  # not-a-parameter: a documented default; the placement settings file sets it
    stop_check_interval_s: float = 1.0  # between two checks once a stop or a cancel is under way
    seal_max_bytes: int = 1024 * 1024
    control_doc_bytes: int = 1024 * 1024  # each receipt, audit, recovery manifest or deferred delivery before decode
    # ssh asks a silent server for a sign of life after each interval and ends the call once this many stay unanswered:
    # with these defaults about a minute after the server disappeared. A live server answers however long a call takes.
    ssh_alive_interval_s: int = 15
    ssh_alive_count_max: int = 3
    # Each 3072-byte path can double in JSON (quotes), plus row metadata and up to 3072 omission digests.
    artifact_manifest_bytes: int = 13 * 1024 * 1024

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object] | None) -> PlacementSettings:
        """Validate a settings mapping; an unknown key or a wrong type is refused, never ignored."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise PlacementError("placement_settings_invalid", "settings must be a mapping")
        known = {item.name: item for item in fields(cls)}
        unknown = sorted(set(raw) - set(known))
        if unknown:
            raise PlacementError("placement_settings_invalid", f"unknown keys {unknown}")
        values: dict[str, Any] = {}
        for name, value in raw.items():
            default = getattr(cls(), name)
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise PlacementError("placement_settings_invalid", f"{name} must be true or false")
            elif (isinstance(value, bool) or not isinstance(value, int | float) or value <= 0
                  or (isinstance(value, float) and not math.isfinite(value))):
                raise PlacementError("placement_settings_invalid", f"{name} must be a positive number")
            elif isinstance(default, int) and not isinstance(value, int):
                raise PlacementError("placement_settings_invalid", f"{name} must be an integer")
            values[name] = value
        return cls(**values)


def _check_identity(task_id: str, nonce: str) -> None:
    if not _ID.fullmatch(task_id) or not _NONCE.fullmatch(nonce):
        raise PlacementError("placement_identity_invalid", f"{task_id!r} {nonce!r}")


# ---------------------------------------------------------------------------------------------- hands surface


@dataclass(frozen=True)
class LaunchState:
    """One launch as ``check`` reports it."""

    loaded: bool  # systemd LoadState is not ``not-found``: the unit is not yet collected
    cgroup_present: bool  # the recorded ControlGroup directory still exists
    gate: str | None  # "passed", "refused" or None (never ran)
    seal_present: bool

    @property
    def quiet(self) -> bool:
        return not self.loaded and not self.cgroup_present


@dataclass
class LaunchWatch:
    """Optional exit hint. Only a recent positive observation can defer a running check."""

    fresh_for_s: float = 0.0
    observation: tuple[float, tuple[str, str | None] | None] | None = None
    wake: threading.Event = field(default_factory=threading.Event)
    expired: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class CheckReply:
    fence: bool
    launches: Mapping[int, LaunchState]
    # Advisory only. Older peers and unreadable samples provide no times.
    output: Mapping[int, tuple[str, str | None]] = field(default_factory=dict)


@dataclass(frozen=True)
class Inventory:
    """One ``<h>`` as ``list`` reports it: any of units, a run directory or a fence keeps it non-empty."""

    task_id: str
    nonce: str
    units: tuple[int, ...] = ()
    run_dir: bool = False
    fence: bool = False

    @property
    def empty(self) -> bool:
        return not self.units and not self.run_dir and not self.fence


class Hands(Protocol):
    """The only remote surface. ``start`` registers and materializes its unit as one step against ``stop`` and
    ``release`` of the same run: a start a release overtook is refused ``released``, never half-registered. A
    released (tombstoned) run answers ``check`` as fenced with no launches."""

    server: str

    def prepare(self, h: str, task_id: str, nonce: str, spec: Mapping[str, str]) -> Mapping[str, object]: ...

    def put(self, h: str, name: str, sha256: str, total: int, offset: int, chunk: bytes, *,
            timeout: float) -> int: ...

    def start(self, h: str, n: int, launch_digest: str) -> str: ...

    def check(self, h: str) -> CheckReply: ...

    def stop(self, h: str, *, linger: bool = False) -> None: ...

    def get(self, h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes: ...

    def release(self, h: str, *, keep: bool = False) -> None: ...

    def list(self) -> Mapping[str, Inventory]: ...


# ----------------------------------------------------------------------------------------------- balancer


@dataclass(frozen=True)
class Snapshot:
    """A server's ``hello`` and ``capacity`` as main last read them."""

    server: str
    taken_at: float
    hello_ok: bool
    free_memory: int
    weight: str = "normal"
    classes: frozenset[str] = frozenset()
    sources_available: bool = False
    # What the server says it can run: catalog model IDs and ``<agent>:<account label>``. None: it did not say.
    models: frozenset[str] | None = None
    accounts: frozenset[str] | None = None
    # The registered origin URLs it has a checkout of. None: it did not say.
    repositories: frozenset[str] | None = None
    memory_psi_some_avg10: float | None = None
    memory_psi_some_avg60: float | None = None
    memory_psi_some_avg300: float | None = None
    memory_psi_some_total: int | None = None
    memory_psi_age_s: float | None = None
    load_per_cpu: float | None = None  # None: it did not say
    disk_used_pct: float | None = None  # None: it did not say
    recent_starts: int = 0  # starts placed on this server within RECENT_START_WINDOW_S
    cpu_avg10: float | None = None
    cpu_avg60: float | None = None
    io_full_avg60: float | None = None
    sample_age_s: float | None = None
    received_at: float | None = None

    def readings(self, now: float) -> server_full.Readings:
        # taken_at precedes SSH. Bound transit without counting the peer's collection time twice.
        age = server_full.number(self.sample_age_s)
        memory_age = server_full.number(self.memory_psi_age_s)
        received = self.received_at if self.received_at is not None else self.taken_at
        if age is None or memory_age is None or not self.taken_at <= received <= now:
            age = None
        else:
            age = max(now - self.taken_at, max(age, memory_age) + (now - received))
        return server_full.Readings(self.load_per_cpu, self.cpu_avg10, self.cpu_avg60, self.io_full_avg60,
                                    self.memory_psi_some_avg10, self.memory_psi_some_avg60, age)


def _hello_names(value: object) -> frozenset[str] | None:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        return None
    return frozenset(value)


def _hello_pressure(hello: Mapping[str, object]) -> tuple[float | None, float | None, float | None, int | None, float | None]:
    """Extract validated peer memory PSI fields from ``hello``; any missing or invalid value becomes unknown."""
    raw_avg10 = hello.get("memory_psi_some_avg10")
    raw_avg60 = hello.get("memory_psi_some_avg60")
    raw_avg300 = hello.get("memory_psi_some_avg300")
    raw_total = hello.get("memory_psi_some_total")
    raw_age = hello.get("memory_psi_age_s")
    if (
        isinstance(raw_avg10, bool) or not isinstance(raw_avg10, int | float)
        or isinstance(raw_avg60, bool) or not isinstance(raw_avg60, int | float)
        or isinstance(raw_age, bool) or not isinstance(raw_age, int | float)
    ):
        return None, None, None, None, None
    avg10, avg60, age_s = float(raw_avg10), float(raw_avg60), float(raw_age)
    if (
        not math.isfinite(avg10) or not 0.0 <= avg10 <= 100.0
        or not math.isfinite(avg60) or not 0.0 <= avg60 <= 100.0
        or not math.isfinite(age_s) or age_s < 0.0
    ):
        return None, None, None, None, None
    avg300: float | None = None
    if raw_avg300 is not None:
        if isinstance(raw_avg300, bool) or not isinstance(raw_avg300, int | float):
            return None, None, None, None, None
        avg300_f = float(raw_avg300)
        if not math.isfinite(avg300_f) or not 0.0 <= avg300_f <= 100.0:
            return None, None, None, None, None
        avg300 = avg300_f
    total: int | None = None
    if raw_total is not None:
        if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0:
            return None, None, None, None, None
        total = raw_total
    return avg10, avg60, avg300, total, age_s


def _snapshot_pressure_refusal(
    snap: Snapshot,
    *,
    max_avg10: float,
    max_avg60: float,
    max_age_s: float,
) -> str | None:
    """Fail-closed peer memory PSI check (#2960): ``pressure_unknown`` or ``memory_pressure_high``, else ``None``."""
    avg10, avg60, age_s = snap.memory_psi_some_avg10, snap.memory_psi_some_avg60, snap.memory_psi_age_s
    if (
        isinstance(avg10, bool) or not isinstance(avg10, int | float)
        or isinstance(avg60, bool) or not isinstance(avg60, int | float)
        or isinstance(age_s, bool) or not isinstance(age_s, int | float)
    ):
        return "pressure_unknown"
    avg10_f, avg60_f, age_f = float(avg10), float(avg60), float(age_s)
    if (
        not math.isfinite(avg10_f) or not 0.0 <= avg10_f <= 100.0
        or not math.isfinite(avg60_f) or not 0.0 <= avg60_f <= 100.0
        or not math.isfinite(age_f) or age_f < 0.0 or age_f > max_age_s
    ):
        return "pressure_unknown"
    if avg10_f > max_avg10 or avg60_f > max_avg60:
        return "memory_pressure_high"
    return None


# What a waiting job shows for each reading that closes a server (``server_full.Limits``). Every reader waits on these.
FULL_WORDS = {
    "load_per_cpu": "load_above_aim", "cpu_avg10": "cpu_busy", "cpu_avg60": "cpu_busy", "io_full_avg60": "disk_busy",
    "memory_avg10": "memory_pressure_high", "memory_avg60": "memory_pressure_high",
}


def _against_limit(key: str, value: float | None, limit: float | None) -> str:
    return f"{value:g} of {limit:g} per processor" if key == "load_per_cpu" else f"{value:g} % of {limit:g} %"


class ServerIneligible(PlacementError):
    """An explicit server's refusal. ``reading`` is for people, beside the text whose last word readers parse."""

    def __init__(self, server: str, reason: str, reading: str | None) -> None:
        super().__init__("placement_server_ineligible", f"{server}: {reason}")
        self.reading = reading


def load_refusal(snap: Snapshot, max_load_per_cpu: float | None) -> str | None:
    """Why the peer's load holds a new start back (#2798): ``load_unknown`` or ``load_above_aim``. No aim: no check."""
    if max_load_per_cpu is None:
        return None
    if snap.load_per_cpu is None or not math.isfinite(snap.load_per_cpu):
        return "load_unknown"
    return "load_above_aim" if snap.load_per_cpu > max_load_per_cpu else None


def disk_refusal(snap: Snapshot, max_disk_used_pct: float | None) -> str | None:
    """Why a server's disk holds a new start back: ``disk_unknown`` or ``disk_full`` when reported."""
    if max_disk_used_pct is None or snap.disk_used_pct is None:
        return None
    if not math.isfinite(snap.disk_used_pct):
        return "disk_unknown"
    return "disk_full" if snap.disk_used_pct >= max_disk_used_pct else None


def effective_load(snap: Snapshot) -> float | None:
    """One-minute load per CPU plus immediate credit for starts launched inside ``RECENT_START_WINDOW_S``."""
    if snap.load_per_cpu is None or not math.isfinite(snap.load_per_cpu):
        return None
    return snap.load_per_cpu + max(0, snap.recent_starts) * RECENT_START_LOAD_STEP


@dataclass(frozen=True)
class ClassReserve:
    name: str
    memory: int


def _number(value: object, *, minimum: float = 0, integer: bool = False) -> bool:
    if type(value) is int:
        return minimum <= value <= 2**63 - 1
    return not integer and type(value) is float and math.isfinite(value) and value >= minimum


def _absolute_path(value: object) -> bool:
    return isinstance(value, str) and Path(value).is_absolute() and ".." not in Path(value).parts and all(
        character.isprintable() for character in value
    )


def _fields(document: object, expected: str) -> dict:
    if not isinstance(document, dict) or set(document) != set(expected.split()):
        raise PlacementError("placement_settings_invalid", f"expected fields {expected}")
    return document


@dataclass(frozen=True)
class ServerEntry:
    """One peer in the settings file. ``worker_limit`` stays an accepted key and refuses nothing: measured memory and
    memory pressure decide how much runs there (#2960)."""

    address: str
    host_key_alias: str
    identity_file: str
    known_hosts_file: str
    weight: str
    worker_limit: int
    classes: tuple[str, ...]
    runner_reserve_bytes: int

    @classmethod
    def parse(cls, raw: object, classes: Mapping[str, ClassReserve], network) -> ServerEntry:
        row = _fields(raw, "address host_key_alias identity_file known_hosts_file weight worker_limit classes runner_reserve_bytes")
        if (not isinstance(row["address"], str) or ipaddress.ip_address(row["address"]) not in network
                or not isinstance(row["host_key_alias"], str) or not _ID.fullmatch(row["host_key_alias"])
                or not _absolute_path(row["identity_file"]) or not _absolute_path(row["known_hosts_file"])
                or not isinstance(row["weight"], str) or row["weight"] not in WEIGHTS
                or not _number(row["worker_limit"], integer=True)
                or not _number(row["runner_reserve_bytes"], integer=True)
                or not isinstance(row["classes"], list)
                or any(not isinstance(name, str) or name not in classes for name in row["classes"])):
            raise PlacementError("placement_settings_invalid", "invalid peer server entry")
        return cls(**{**row, "classes": tuple(row["classes"])})


@dataclass(frozen=True)
class PlacementConfiguration:
    settings: PlacementSettings
    protocol_version: int = 0
    wheel_sha256: str = ""
    bind_address: str = ""
    private_network_subnet_cidr: str = ""
    servers: Mapping[str, ServerEntry] = field(default_factory=dict)
    classes: Mapping[str, ClassReserve] = field(default_factory=dict)
    settings_file: str | None = None
    missing_default: str | None = None
    # Per fleet repository key, the Git hooks a push there must run: hook name -> SHA-256 of its file. Without the
    # setting (``None``) no write task is checked; with it, a repository that has no entry is refused (#2883).
    push_gates: Mapping[str, Mapping[str, str]] | None = None

    @classmethod
    def load(cls, location: str | None = None) -> PlacementConfiguration:
        if location is None:
            location = os.environ.get(SETTINGS_ENV)
        use_default = location is None
        if use_default:
            try:
                root = configured_state_root()
            except MachineryConfigError as exc:
                raise PlacementError("placement_settings_invalid", "cannot resolve the state root") from exc
            if root is not None:
                location = str(root / "placement.json")
        if not location:
            return cls(PlacementSettings())
        try:
            return cls.validated_source(location)[0]
        except FileNotFoundError:
            if use_default:
                return cls(PlacementSettings(), missing_default=location)
            raise PlacementError("placement_settings_invalid", "FileNotFoundError") from None

    @classmethod
    def validated_source(cls, location: str) -> tuple[PlacementConfiguration, bytes]:
        """Return the configuration and the exact bytes checked on the same descriptor."""
        if not _absolute_path(location):
            raise PlacementError("placement_settings_invalid", f"{SETTINGS_ENV} requires an absolute path")
        try:
            fd = os.open(location, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid not in {os.geteuid(), 0}
                        or info.st_mode & 0o022):
                    raise PlacementError("placement_settings_invalid", "settings must be an owner-controlled regular file")
                data = stream.read(_SETTINGS_MAX_BYTES + 1)
            if len(data) > _SETTINGS_MAX_BYTES:
                raise PlacementError("placement_settings_invalid", "settings exceed the size limit")
            return replace(cls.parse(json_depth.loads(data, max_depth=8)), settings_file=location), data
        except (PlacementError, FileNotFoundError):
            raise
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise PlacementError("placement_settings_invalid", type(exc).__name__) from None

    @classmethod
    def parse(cls, raw: object) -> PlacementConfiguration:
        push_gates = None
        if isinstance(raw, dict) and "push_gates" in raw:
            raw = dict(raw)
            push_gates = raw.pop("push_gates")
            if not isinstance(push_gates, dict) or not all(is_push_gate(gate) for gate in push_gates.values()):
                raise PlacementError("placement_settings_invalid", "push_gates maps a repository to hook digests")
        row = _fields(raw, "settings protocol_version wheel_sha256 bind_address private_network_subnet_cidr servers classes")
        settings = PlacementSettings.from_mapping(row["settings"])
        if (not _number(row["protocol_version"], minimum=1, integer=True)
                or not isinstance(row["wheel_sha256"], str) or not _SHA256.fullmatch(row["wheel_sha256"])
                or not isinstance(row["bind_address"], str)
                or not isinstance(row["private_network_subnet_cidr"], str)
                or not isinstance(row["servers"], dict) or not isinstance(row["classes"], dict)):
            raise PlacementError("placement_settings_invalid", "invalid settings metadata")
        network = ipaddress.ip_network(row["private_network_subnet_cidr"])
        address = ipaddress.ip_address(row["bind_address"])
        private_subnet = (
            any(network.subnet_of(space) for space in _PRIVATE_V4_NETWORKS)
            if isinstance(network, ipaddress.IPv4Network) else network.subnet_of(_PRIVATE_V6_NETWORK)
        )
        if address not in network or not private_subnet:
            raise PlacementError("placement_settings_invalid", "bind address needs a private subnet")
        classes = {}
        for name, values in row["classes"].items():
            reserve = _fields(values, "memory_bytes cpu")
            agent, _, mode = name.partition(":")
            if (not re.fullmatch(r"[a-z][a-z0-9_-]*:(?:read-only|workspace-write)", name)
                    or (mode == "workspace-write" and agent not in PLACED_WRITE_AGENTS)
                    or not _number(reserve["memory_bytes"], minimum=1, integer=True)
                    or not _number(reserve["cpu"], minimum=0) or reserve["cpu"] <= 0):
                raise PlacementError("placement_settings_invalid", "invalid worker class reserve")
            # ``cpu`` stays an accepted key; placement reads only the memory reserve (#2960).
            classes[name] = ClassReserve(name, reserve["memory_bytes"])
        servers = {}
        for name, entry in row["servers"].items():
            if name == MAIN or not _ID.fullmatch(name):
                raise PlacementError("placement_settings_invalid", "invalid peer server name")
            servers[name] = ServerEntry.parse(entry, classes, network)
        return cls(**{**row, "settings": settings, "servers": servers, "classes": classes, "push_gates": push_gates})

    def hands(self, server: str) -> HelloHands:
        from lu_machinery.dispatcher.hands_ssh import SshHands

        entry = self.servers.get(server)
        if entry is None:
            raise PlacementError("placement_server_ineligible", f"{server}: unknown")
        return SshHands(
            server, address=entry.address, host_key_alias=entry.host_key_alias, identity_file=entry.identity_file,
            known_hosts_file=entry.known_hosts_file, bind_address=self.bind_address,
            private_network_subnet_cidr=self.private_network_subnet_cidr,
            alive_interval_s=self.settings.ssh_alive_interval_s, alive_count_max=self.settings.ssh_alive_count_max,
        )

    def snapshot(self, hands: HelloHands) -> Snapshot:
        taken_at = time.monotonic()
        entry = self.servers[hands.server]
        try:
            hello = hands.hello()
        except PlacementError as exc:
            if exc.code != "placement_hello_invalid":
                raise
            hello = {}
        available = hello.get("available_memory_bytes") if isinstance(hello, Mapping) else None
        runner_use = hello.get("runner_slice_memory_bytes") if isinstance(hello, Mapping) else None
        compatible = (
            isinstance(hello, Mapping) and type(hello.get("protocol_version")) is int
            and hello["protocol_version"] == self.protocol_version and hello.get("wheel_sha256") == self.wheel_sha256
            and isinstance(hello.get("boot_id"), str) and bool(hello["boot_id"])
            and _number(available, integer=True)
            and _number(hello.get("ops_slice_memory_bytes"), integer=True)
            and _number(runner_use, integer=True)
            and type(hello.get("sources_available", False)) is bool
        )
        if compatible and type(available) is int and type(runner_use) is int:
            memory = max(0, available - max(0, entry.runner_reserve_bytes - runner_use))
            psi_avg10, psi_avg60, psi_avg300, psi_total, psi_age = _hello_pressure(hello)
            return Snapshot(
                hands.server, taken_at, True, memory, entry.weight,
                frozenset(entry.classes), sources_available=hello.get("sources_available") is True,
                models=_hello_names(hello.get("models")), accounts=_hello_names(hello.get("accounts")),
                repositories=_hello_names(hello.get("repositories")),
                memory_psi_some_avg10=psi_avg10,
                memory_psi_some_avg60=psi_avg60,
                memory_psi_some_avg300=psi_avg300,
                memory_psi_some_total=psi_total,
                memory_psi_age_s=psi_age,
                load_per_cpu=cast("float | None", hello.get("load_per_cpu")),
                cpu_avg10=server_full.number(hello.get("cpu_avg10"), percent=True),
                cpu_avg60=server_full.number(hello.get("cpu_avg60"), percent=True),
                io_full_avg60=server_full.number(hello.get("io_full_avg60"), percent=True),
                sample_age_s=server_full.number(hello.get("sample_age_s")), received_at=time.monotonic(),
            )
        return Snapshot(hands.server, taken_at, False, 0, entry.weight, frozenset(entry.classes))


class HelloHands(Hands, Protocol):
    def probe_session(self, continuation: str) -> str | None: ...

    def hello(self) -> Mapping[str, object]: ...

    def stage(self, h: str, source_task_id: str, source_nonce: str, sha256: str,
              data: bytes) -> Literal["staged", "unchanged"]: ...

    def test_slots(self, *, timeout: float) -> Mapping[str, int]: ...

    def import_head(self, repo: Path, origin_url: str, head: str, *, limit: int) -> None: ...

    def can_run(self, origin_url: str, head: str, mode: str,
                push_gate: Mapping[str, str] | None = None, branch: str | None = None) -> str | None: ...


@dataclass(frozen=True)
class Decision:
    server: str
    reason: str
    scores: Mapping[str, float] = field(default_factory=dict)
    refused: Mapping[str, str] = field(default_factory=dict)
    overridden: str | None = None  # the chosen peer's load refusal that --force-admission passed
    load_per_cpu: float | None = None
    max_load_per_cpu: float | None = None

    def to_record(self) -> dict:
        return asdict(self)


# Each file costs a separate Hands put, including zero-byte files. Bound directory-only trees too.
MAX_STAGED_FILES = 128
_MAX_STAGED_DIRS = 256
_MAX_STAGED_DEPTH = 32


def _safe_relative(path: object, *, owned: bool = False) -> TypeGuard[str]:
    if not isinstance(path, str) or not path or path != path.strip() or "\\" in path or ":" in path:
        return False
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in path):
        return False
    # Owned directory selectors conventionally end in one slash. Preserve the exact selector.
    parts = (path.removesuffix("/") if owned else path).split("/")
    return (not any(part in {"", ".", "..", ".git"} for part in parts)
            and (owned or (len(parts) <= _MAX_STAGED_DEPTH and len(path.encode()) <= 3072
                           and all(len(part.encode()) <= 255 for part in parts))))


def _owned_paths(record: Mapping[str, Any]) -> list[str]:
    paths = record.get("owned_paths", [])
    if not isinstance(paths, list) or not all(_safe_relative(path, owned=True) for path in paths):
        raise PlacementError("placement_request_invalid", "invalid owned_paths")
    return paths


_OMISSION_RULES = {"unsafe_name", "depth", "symlink", "hardlink", "special_file", "unreadable_file",
                   "unreadable_directory", "foreign_owner"}


def _artifact_references(output: int, parent: int) -> str:
    """The seal runs before final moves out of .task. Stream-only providers report their answer in stdout."""
    limit = PlacementSettings.parser_input_bytes
    final = scratch.artifact_reference(parent, "final", limit=limit) or scratch.artifact_reference(output, "final", limit=limit)
    task = scratch.artifact_reference(parent, "task.json")
    delivery = scratch.artifact_reference(parent, DELIVERY_BLOB) or scratch.artifact_reference(output, DELIVERY_BLOB)
    if task:
        record = _load_json(task.encode(), "artifacts_invalid")
        if not isinstance(record, dict) or not isinstance(record.get("agent"), str):
            raise ValueError("unknown artifact provider")
        structured = (record.get("options") or {}).get("output_schema_path") is not None
        # A schema-bound final is authoritative. A plain final may be only the last paragraph.
        if not (structured and final) and (raw := scratch.artifact_reference(output, "stdout", limit=limit)):
            schema: dict[str, Any] = {"output_schema": {}} if structured else {}
            parsed = providers.load(record["agent"]).parse(raw, "", 0, final or None, **schema)
            final = parsed.text or final or raw
    return scratch.reference_text(final, task, delivery)


def _staged_files(root: Path, budget: int, *, artifacts: bool = False,
                  omitted: dict[str, list[str]] | None = None,
                  tests: scratch.TestArtifacts | None = None,
                  listed: Callable[[str, int, bytes], bool] | None = None) -> dict[str, bytes]:
    """Anchor every read to open directories. Only quiet artifact collection may omit individual entries.

    A file that ``listed`` takes, and a directory that holds only such files, counts toward no limit."""
    files: dict[str, bytes] = {}
    directories = taken = 0
    largest = budget
    mount: int | None = None
    max_files = MAX_ARTIFACT_FILES if artifacts else MAX_STAGED_FILES
    max_dirs = _MAX_ARTIFACT_DIRS if artifacts else _MAX_STAGED_DIRS

    def refusal(rule: str, detail: str = "cannot verify the .inputs directory on main") -> PlacementError:
        if artifacts:
            return PlacementError(f"placement_artifacts_invalid_{rule}")
        return PlacementError("placement_request_invalid", detail)

    def omit(path: str, rule: str) -> None:
        if omitted is None:
            detail = "invalid .inputs path" if rule in {"unsafe_name", "depth"} else "unsafe or unreadable .inputs file"
            raise refusal(rule, detail)
        if sum(map(len, omitted.values())) >= _MAX_ARTIFACT_OMISSIONS:
            raise refusal("omission_count")
        omitted.setdefault(rule, []).append(_sha256(os.fsencode(path)))

    def count_directory() -> None:
        nonlocal directories
        directories += 1
        if directories > max_dirs:
            raise refusal("directory_count", ".inputs directory count exceeded")

    def visit(fd: int, prefix: str) -> None:
        nonlocal budget, taken
        if not os.fstat(fd).st_mode & stat.S_IRUSR:
            raise refusal("unreadable_directory")
        with os.scandir(fd) as entries:
            for entry in entries:
                path = prefix + entry.name
                if not _safe_relative(path):
                    omit(path, "depth" if path.count("/") >= _MAX_STAGED_DEPTH else "unsafe_name")
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if not info.st_mode & stat.S_IRUSR or (artifacts and not info.st_mode & stat.S_IXUSR):
                        omit(path, "unreadable_directory")
                        continue
                    try:
                        child = open_directory_component(fd, entry.name)
                    except PermissionError:
                        omit(path, "unreadable_directory")
                        continue
                    try:
                        if tests is not None and mount is not None:
                            if task_scratch.fd_mount_id(child) != mount or not os.path.samestat(info, os.fstat(child)):
                                raise refusal("changed")
                            if tests.exclude(path, info, child, mount=mount):
                                continue
                        if listed is None:
                            count_directory()
                        before = len(files), taken
                        visit(child, path + "/")
                        if listed is not None and (len(files) > before[0] or taken == before[1]):
                            count_directory()
                    finally:
                        os.close(child)
                    continue
                if (tests is not None and mount is not None and stat.S_ISLNK(info.st_mode)
                        and tests.exclude(path, info, None, mount=mount)):
                    continue
                if not stat.S_ISREG(info.st_mode):
                    omit(path, "symlink" if stat.S_ISLNK(info.st_mode) else "special_file")
                    continue
                if info.st_nlink != 1:
                    omit(path, "hardlink")
                    continue
                if info.st_uid != os.geteuid():
                    omit(path, "foreign_owner")
                    continue
                if not info.st_mode & stat.S_IRUSR:
                    omit(path, "unreadable_file")
                    continue
                if listed is None and len(files) >= max_files:
                    raise refusal("file_count", ".inputs file count exceeded")
                try:
                    leaf = safe_open_below(fd, entry.name, os.O_RDONLY)
                except PermissionError:
                    omit(path, "unreadable_file")
                    continue
                with os.fdopen(leaf, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                        raise refusal("changed")
                    if opened.st_size > (budget if listed is None else largest):
                        raise refusal("byte_budget", ".inputs upload budget exceeded")
                    data = stream.read(opened.st_size + 1)
                    if len(data) != opened.st_size or os.fstat(stream.fileno()).st_ctime_ns != opened.st_ctime_ns:
                        raise refusal("changed")
                    if listed is not None:
                        if listed(path, info.st_mode, data):
                            taken += 1
                            continue
                        if len(files) >= max_files or len(data) > budget:
                            raise refusal("file_count" if len(files) >= max_files else "byte_budget")
                    files[path] = data
                    budget -= len(data)

    def open_root() -> int:
        if not artifacts:
            return open_directory_component(None, str(root))
        # Pin out and .task independently. Neither may redirect the walk through a link.
        try:
            output = open_directory_component(None, str(root.parent.parent))
        except ComponentOpenError as exc:
            raise refusal("output_symlink" if exc.kind == "symlinked" else "output_invalid") from exc
        try:
            try:
                parent = open_directory_component(output, root.parent.name)
            except ComponentOpenError as exc:
                raise refusal("parent_symlink" if exc.kind == "symlinked" else "parent_invalid") from exc
            try:
                opened = open_directory_component(parent, root.name)
                if tests is not None and root.parent.name == ".task":
                    try:
                        tests.references = _artifact_references(output, parent)
                    except Exception as exc:
                        os.close(opened)
                        raise refusal("references") from exc
                return opened
            finally:
                os.close(parent)
        finally:
            os.close(output)

    try:
        try:
            fd = open_root()
        except FileNotFoundError:
            if artifacts and omitted is None:
                raise refusal("missing") from None
            return {}
        try:
            if tests is not None:
                mount = task_scratch.fd_mount_id(fd)
                if mount is None:
                    raise refusal("mount")
            visit(fd, "")
        finally:
            os.close(fd)
    except ComponentOpenError as exc:
        raise refusal("symlink" if exc.kind == "symlinked" else exc.kind.replace("-", "_")) from exc
    except PermissionError as exc:
        raise refusal("unreadable_directory") from exc
    except (OSError, RecursionError, task_scratch.ContainmentError) as exc:
        raise refusal("read_error") from exc
    return files


def _git_blob(data: bytes) -> str:
    """Git's own name for these bytes, which is SHA-1 in our repositories."""
    return hashlib.sha1(  # nosemgrep: python.lang.security.insecure-hash-algorithm-sha1
        b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _published_commits(clone: Path, wanted: Collection[str]) -> dict[str, list[str]]:
    """The commits of origin's main, as last fetched here, that brought in each wanted blob. No other blob has an entry.

    Every blob in the tree of a main commit is new against the first parent in that commit or an earlier one."""
    log = write_boundary._plain_git(
        clone, "-c", "log.showRoot=true", "-c", "log.showSignature=false", "log", "--raw", "--no-abbrev", "--no-renames",
        "--diff-merges=first-parent", "--format=%H", "refs/remotes/origin/main", "--",
        env=write_boundary._NO_LAZY_FETCH, refusal="published_unproven")
    found: dict[str, list[str]] = {}
    commit = ""
    for line in io.BytesIO(log):
        if not line.startswith(b":"):
            commit = line.decode("ascii").strip() or commit
        elif (blob := line.split(b" ", 4)[3].decode("ascii")) in wanted:
            found.setdefault(blob, []).append(commit)
    return found


def _published_rows(raw: bytes, paths: Collection[str]) -> dict[Path, list[dict[str, Any]]]:
    """The listed files by main's own clone, each proved against it. The peer's word counts for nothing."""
    from lu_machinery.dispatcher import git
    doc = _load_json(raw, "published_invalid")
    rows = doc if isinstance(doc, list) else []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"path", "mode", "blob", "repository", "commit", "size"}
                or not _safe_relative(row["path"]) or row["mode"] not in ("100644", "100755")
                or type(row["size"]) is not int or not isinstance(row["repository"], str)
                or not is_commit_id(row["blob"]) or not is_commit_id(row["commit"])):
            raise PlacementImportRefused("published_invalid")
    names = [*paths, *(row["path"] for row in rows)]
    dirs = {str(parent) for name in names for parent in Path(name).parents}
    if not rows or len(set(names)) != len(names) or dirs & set(names):
        raise PlacementImportRefused("published_invalid")
    found: dict[Path, list[dict[str, Any]]] = {}
    try:
        clones = {name: git.resolve_repo(git.repository_key(name))[0] for name in {row["repository"] for row in rows}}
        for row in rows:
            found.setdefault(clones[row["repository"]], []).append(row)
        for clone, group in found.items():
            blobs = sorted({row["blob"] for row in group})
            commits = _published_commits(clone, set(blobs))
            sizes = dict(zip(blobs, write_boundary._plain_git(
                clone, "cat-file", "--batch-check=%(objecttype) %(objectsize)", data="\n".join(blobs).encode() + b"\n",
                env=write_boundary._NO_LAZY_FETCH).decode().splitlines(), strict=True))
            if any(row["commit"] not in commits.get(row["blob"], ()) or sizes[row["blob"]] != f"blob {row['size']}"
                   for row in group):
                raise PlacementImportRefused("published_unproven")
    except (OSError, ValueError, SubprocessError, write_boundary.Refused) as exc:
        raise exc if isinstance(exc, PlacementError) else PlacementImportRefused("published_unproven") from exc
    return found


def restore_published(listing: Path, dest: Path) -> int:
    """Make a result's whole tree again in the new directory ``dest``: its files, and the listed ones from Git."""
    tree = listing.parent
    found = _published_rows(listing.read_bytes(), [str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file()])
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    partial = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.partial")
    try:
        shutil.copytree(tree, partial, ignore=lambda folder, _: [listing.name] if Path(folder) == tree else [])
        for clone, rows in found.items():
            for start in range(0, len(rows), 256):
                part = rows[start:start + 256]
                for row, data in zip(part, write_boundary._cat_blobs(clone, [row["blob"] for row in part], "published_unproven"),
                                     strict=True):
                    if _git_blob(data) != row["blob"]:
                        raise PlacementError("placement_published_changed")
                    target = partial / row["path"]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    target.chmod(0o755 if row["mode"] == "100755" else 0o644)
        partial.rename(dest)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return sum(map(len, found.values()))


def export_artifacts(root: Path, out: Path, *, collect: bool = False,
                     repositories: Mapping[str, Path] | None = None) -> None:
    """Keep the read-only seal all-or-nothing. Its worker defers a refusal to quiet collection (#3362).

    A quiet tree too large to travel by itself leaves out the files that ``repositories`` (origin URL to clone) hold
    on main. A list of them travels instead (#4015)."""
    def walk(listed: Callable[[str, int, bytes], bool] | None = None) -> tuple[dict[str, bytes], dict[str, list[str]], scratch.TestArtifacts]:
        omitted: dict[str, list[str]] = {}
        tests = scratch.TestArtifacts()
        return _staged_files(root, PlacementSettings.import_budget_bytes, artifacts=True, tests=tests,
                             omitted=omitted if collect else None, listed=listed), omitted, tests

    rows: list[dict[str, Any]] = []
    try:
        files, omitted, tests = walk()
        large = len(files) > AUTO_ARTIFACT_FILES or sum(map(len, files.values())) > AUTO_ARTIFACT_BYTES
    except PlacementError as exc:
        if not collect or not repositories or exc.code.rpartition("invalid_")[2] not in ("file_count", "directory_count", "byte_budget"):
            raise
        large = True
    if collect and repositories and large:
        files, wanted = {}, set()
        held: dict[str, dict[str, str]] = {}
        def note(_path: str, _mode: int, data: bytes) -> bool:
            wanted.add(_git_blob(data))
            return True
        walk(note)
        for origin, clone in repositories.items():
            with suppress(OSError, SubprocessError, write_boundary.Refused):  # its files travel
                slug = "/".join(re.split("[:/]", origin.rstrip("/").removesuffix(".git"))[-2:])  # https or git@host:
                for blob, commits in _published_commits(clone, wanted - held.keys()).items():
                    held[blob] = {"blob": blob, "repository": slug, "commit": commits[0]}

        def listed(path: str, mode: int, data: bytes) -> bool:
            if (row := held.get(_git_blob(data))) is None:
                return False
            rows.append({"path": path, "mode": "100755" if mode & stat.S_IXUSR else "100644", "size": len(data), **row})
            return True

        files, omitted, tests = walk(listed)
    extra: dict[str, Any] = {}
    if rows:
        listing = ("[" + ",\n".join(sorted(json.dumps(row, ensure_ascii=False) for row in rows)) + "]\n").encode()
        extra["published"] = f"published-files-{_sha256(listing)[:16]}.json"
        files[extra["published"]] = listing
        for rule, above in (("file_count", len(files) > MAX_ARTIFACT_FILES),
                            ("byte_budget", sum(map(len, files.values())) > PlacementSettings.import_budget_bytes)):
            if above:
                raise PlacementError(f"placement_artifacts_invalid_{rule}")
    if collect and tests.kinds:
        extra["test_artifacts"] = tests.summary()
    if omitted:
        extra["omitted"] = omitted
    if files or extra:
        manifest = []
        for index, (path, data) in enumerate(sorted(files.items())):
            agy_sandbox._write_private(out / f"artifact-{index}", data)
            manifest.append({"path": path, "size": len(data), "sha256": _sha256(data)})
        doc: Any = {"files": manifest, **extra} if extra else manifest
        agy_sandbox._write_private(out / ARTIFACT_MANIFEST, json.dumps(doc, ensure_ascii=False).encode())
    if not collect and tests.kinds:
        # Keep the strict list seal compatible with old readers, which ignore extra result blobs.
        agy_sandbox._write_private(out / TEST_ARTIFACTS_BLOB, json.dumps(tests.summary()).encode())


def _artifact_paths(files: Mapping[str, Any], staged: Path, *, bounded: bool) -> list[str]:
    """Accept exactly the sealed, numbered files of a read-only launch, with distinct relative names."""
    names = {name for name in files if name.startswith("artifact-")}
    if not names:
        return []
    if not bounded or ARTIFACT_MANIFEST not in names:
        raise PlacementImportRefused("artifacts_invalid")
    manifest = _load_json(_verify_file(staged / ARTIFACT_MANIFEST, files[ARTIFACT_MANIFEST]), "artifacts_invalid")
    if not isinstance(manifest, list) or not manifest or len(names) != len(manifest) + 1:
        raise PlacementImportRefused("artifacts_invalid")
    return _validate_artifact_rows(files, manifest)


def _validate_artifact_rows(files: Mapping[str, Any], manifest: list[Any]) -> list[str]:
    if len(manifest) > MAX_ARTIFACT_FILES:
        raise PlacementImportRefused("artifacts_invalid")
    paths = []
    for index, row in enumerate(manifest):
        blob = files.get(f"artifact-{index}")
        if (not blob or not isinstance(row, dict) or not _safe_relative(path := row.get("path"))
                or type(row.get("size")) is not int or row["size"] < 0
                or not isinstance(row.get("sha256"), str) or not _SHA256.fullmatch(row["sha256"])
                or row != {"path": path, "size": blob["size"], "sha256": blob["sha256"]}):
            raise PlacementImportRefused("artifacts_invalid")
        paths.append(path)
    dirs = {str(parent) for path in paths for parent in Path(path).parents if parent != Path(".")}
    if len(set(paths)) != len(paths) or set(paths) & dirs or len(dirs) > _MAX_ARTIFACT_DIRS:
        raise PlacementImportRefused("artifacts_invalid")
    return paths


def _test_counts(doc: object) -> dict[str, int]:
    if (not isinstance(doc, dict) or set(doc) != {"folders", "bytes"}
            or any(type(n) is not int or not 0 <= n <= scratch.MAX_ARTIFACT_COUNT for n in doc.values()) or not doc["folders"]):
        raise PlacementImportRefused("artifacts_invalid")
    return doc


def _collection_manifest(raw: bytes, tests: dict[str, int] | None = None,
                         published: list[Any] | None = None) -> tuple[list[Any], dict[str, list[str]]]:
    """Only unsealed collection accepts omissions. Older collectors reject the object and retain the run."""
    doc = _load_json(raw, "artifacts_invalid")
    size = len(doc) if isinstance(doc, dict) else 0
    if isinstance(doc, dict) and "published" in doc and published is not None:
        published.append(doc.pop("published"))
    if isinstance(doc, dict) and "test_artifacts" in doc and tests is not None:
        tests.update(_test_counts(doc.pop("test_artifacts")))
    if (isinstance(doc, dict) and len(doc) < size and set(doc) == {"files"} and isinstance(doc["files"], list)
            and len(doc["files"]) <= MAX_ARTIFACT_FILES):
        return doc["files"], {}
    if isinstance(doc, list) and 0 < len(doc) <= MAX_ARTIFACT_FILES:
        return doc, {}
    if (not isinstance(doc, dict) or set(doc) != {"files", "omitted"}
            or not isinstance(doc["files"], list) or len(doc["files"]) > MAX_ARTIFACT_FILES):
        raise PlacementImportRefused("artifacts_invalid")
    omitted = doc["omitted"]
    if (not isinstance(omitted, dict) or not omitted or not omitted.keys() <= _OMISSION_RULES
            or any(not isinstance(ids, list) or not ids or
                   any(not isinstance(key, str) or not _SHA256.fullmatch(key) for key in ids)
                   for ids in omitted.values())
            or sum(map(len, omitted.values())) > _MAX_ARTIFACT_OMISSIONS):
        raise PlacementImportRefused("artifact_omissions_invalid")
    return doc["files"], omitted


def _check_artifact_space(root: Path, incoming: int, floor: int) -> None:
    """Respect dispatch admission's 90% disk limit as well as the import reserve."""
    usage = shutil.disk_usage(root)
    if usage.free - incoming < floor or (usage.used + incoming) / usage.total >= 0.9:
        raise PlacementImportRefused("import_disk_floor")


class GitHubNetworksPending(PlacementError):
    """A temporary refusal while pricing an upload must reach admission with its reset intact."""

    def __init__(self, reset_at: int | None = None) -> None:
        super().__init__("placement_github_networks_unavailable",
                         "GitHub could not supply its address ranges in time to start this task.")
        self.reset_at = reset_at


def main_only_reason(record_path: Path, *, takeover: bool, budget: int = PlacementSettings.upload_budget_bytes,
                     check_upload: Callable[[dict[str, bytes]], None] | None = None) -> str | None:
    """Dependencies that launch_blobs and the live task's relay cannot provide on a peer."""
    if takeover:
        return "PR ownership on a peer requires explicit --server and --branch without --pinned-head (use --expected-head)"
    try:
        staged = _staged_files(record_path.with_suffix(".inputs"), budget)
        if check_upload is not None:
            check_upload(staged)
    except GitHubNetworksPending:
        raise  # This is an outage, not a dependency that requires main.
    except PlacementError as exc:
        return str(exc)
    return None


def is_local_task(record: Mapping[str, object]) -> bool:
    """Only a consistent main decision or a local run without placement may use the local broker."""
    if "placement" not in record:
        # Placement off records main. Older local records have neither field.
        return record.get("server", MAIN) == MAIN
    decision = record["placement"]
    return isinstance(decision, dict) and decision.get("server") == MAIN and record.get("server") == MAIN


def memory_fit(snap: Snapshot, task_class: ClassReserve, floor_bytes: int) -> float:
    """How many more workers of this class the server's measured memory holds above the floor."""
    return max(0, snap.free_memory - floor_bytes) / task_class.memory


def _missing_capability(snap: Snapshot, origin: str | None, model: str | None, account: str | None) -> str | None:
    """The checkout, model or account binding this task needs and the server lacks, or never reported. A missing
    repository is not named: the task's own record names it, and a refusal can be shown where a private name may not."""
    if origin is not None and (snap.repositories is None or origin not in snap.repositories):
        return "repositories_unreported" if snap.repositories is None else "repository_missing"
    if model is not None and (snap.models is None or model not in snap.models):
        return "models_unreported" if snap.models is None else f"model_missing:{model}"
    if account is not None and (snap.accounts is None or account not in snap.accounts):
        return "accounts_unreported" if snap.accounts is None else f"account_binding_missing:{account}"
    return None


def closed_server_path() -> Path:
    """The coordinator router and dispatcher normally share this one entry."""
    override = os.environ.get(CLOSED_SERVER_ENV)
    return Path(override) if override else state_paths.batch_state_path("cto", "closed-server.json")


def closed_servers() -> dict[str, str]:
    """Read the current operator closure afresh. Never put free text in a ticket or warning."""
    try:
        path = closed_server_path()
        if not path.is_absolute():
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError
            data = stream.read(_SETTINGS_MAX_BYTES + 1)
        if len(data) > _SETTINGS_MAX_BYTES:
            raise ValueError
        row = _fields(json_depth.loads(data, max_depth=_JSON_MAX_DEPTH), "server until reason")
        server, reason = row["server"], row["reason"]
        if not isinstance(server, str) or not _ID.fullmatch(server) or not isinstance(reason, str) or not reason.strip():
            raise ValueError
        until = datetime.fromisoformat(row["until"])
        if until.tzinfo != UTC:
            raise ValueError
        return {server: row["until"]} if until > datetime.now(UTC) else {}
    except FileNotFoundError:
        return {}
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        logging.getLogger(__name__).warning("Cannot read closed-server.json (%s), closing no servers", type(exc).__name__)
        return {}


def require_open(server: str, closed: Collection[str]) -> None:
    if server in closed:
        raise PlacementError("server_closed", server)


class MainClosed(PlacementError):
    """A closed fallback must still tell the queue which peers could run this job."""

    def __init__(self, decision: Decision, head: str | None = None) -> None:
        super().__init__("server_closed", MAIN)
        self.decision = decision
        self.head = head


def place(
    settings: PlacementSettings,
    *,
    task_class: ClassReserve,
    snapshots: Callable[[], Mapping[str, Snapshot | None]],
    quarantined: Callable[[str], bool],
    now: float,
    canary: bool = False,
    canary_override: bool = False,
    requires_sources: bool = False,
    origin: str | None = None,
    model: str | None = None,
    account: str | None = None,
    server: str | None = None,
    memory_psi_max_avg10: float | None = None,
    memory_psi_max_avg60: float | None = None,
    memory_psi_max_age_s: float | None = None,
    min_mem_available_bytes: int = 0,
    max_load_per_cpu: float | None = None,
    max_disk_used_pct: float | None = None,
    main_refusal: str | None = None,
    force_load: bool = False,
    server_full_limits: server_full.Limits | None = None,
    record_trial: bool = True,
    trial_phase: str = "placement",
    trial_now: float | None = None,
    awaited: frozenset[str] = frozenset(),
    closed: frozenset[str] = frozenset(),
) -> Decision:
    """Choose where one task runs. Off by default: no snapshot (no SSH) is read and main is returned.

    A missing, stale or unhealthy snapshot makes that server ineligible with its reason; unknown state is never
    read as spare capacity. Capacity is measured memory: the headroom above the floor must hold the class's memory
    reserve, and memory pressure must be healthy. A peer whose one-minute load per processor is above
    ``max_load_per_cpu`` gets no new start (#2798); ``None`` checks no load. The number of workers refuses and ranks
    nothing, since agent workers mostly wait on model APIs (#2960). Weights order eligible servers and never change what a
    task needs. A server that lacks a checkout of ``origin``, the task's ``model`` or its ``account``
    (``<agent>:<label>``) is refused with what is missing. An explicit ``server`` (main included) is honoured or
    refused, never replaced. When no explicit ``server`` is requested, main and eligible peers are compared on
    effective load (one-minute load per processor plus recent burst starts), with ``SERVER_BALANCE_MARGIN``
    favouring the peer so main wins only when it has clearly more room; main is skipped when it is refused or in
    ``awaited``, and falls back to main when every peer is full, ineligible, unreachable, or in ``awaited`` (an
    earlier queued start waits for it).
    """
    if not settings.enabled:
        if canary or server not in (None, MAIN):
            raise PlacementError("placement_disabled", "placement is off; a canary or --server needs it on")
        require_open(MAIN, closed)
        return Decision(MAIN, "placement: off")
    if canary and not canary_override:
        raise PlacementError("placement_canary_refused", "the canary needs the operator-local override")
    if server is not None:
        require_open(server, closed)
    if server == MAIN:
        # Explicit main never depends on another server's state: no snapshot, charge or quarantine is read.
        return Decision(MAIN, "--server")
    from lu_machinery import config as _config

    psi_max_avg10 = (
        _config.DISPATCH_MEMORY_PSI_MAX_AVG10 if memory_psi_max_avg10 is None else float(memory_psi_max_avg10)
    )
    psi_max_avg60 = (
        _config.DISPATCH_MEMORY_PSI_MAX_AVG60 if memory_psi_max_avg60 is None else float(memory_psi_max_avg60)
    )
    psi_max_age_s = (
        _config.DISPATCH_MEMORY_PSI_MAX_AGE_S if memory_psi_max_age_s is None else float(memory_psi_max_age_s)
    )
    floor_bytes = max(0, int(min_mem_available_bytes))
    taken = snapshots()
    scores: dict[str, float] = {}
    refused: dict[str, str] = {}
    measured: dict[str, str] = {}  # by server: the reading that closed it and its limit, for people only

    def fit(snap: Snapshot) -> float:
        return memory_fit(snap, task_class, floor_bytes)

    def weight(snap: Snapshot) -> float:
        value = WEIGHTS.get(snap.weight)
        if value is None:
            raise PlacementError("placement_weight_invalid", f"{snap.server}: {snap.weight!r}")
        return value

    def unavailable(reason: str, snap: Snapshot | None) -> str:
        if server_full_limits is not None:
            sample = (snap.readings(now if trial_now is None else trial_now) if snap is not None
                      else server_full.Readings(None, None, None, None, None, None, None))
            server_full.compare(sample, server_full_limits, current=reason, shared=reason, server="peer",
                                phase=trial_phase, kind=task_class.name.rsplit(":", 1)[-1], record=record_trial)
        return reason

    def capacity(snap: Snapshot) -> str | None:
        shared = _snapshot_pressure_refusal(
            snap, max_avg10=psi_max_avg10, max_avg60=psi_max_avg60, max_age_s=psi_max_age_s,
        )
        if shared is None:
            if floor_bytes > 0 and snap.free_memory < floor_bytes:
                shared = "below_memory_floor"
            elif fit(snap) < 1.0:
                shared = "does_not_fit"
            else:
                shared = disk_refusal(snap, max_disk_used_pct)
        local = snap.server == MAIN
        current = shared or (None if local and snap.load_per_cpu is None else load_refusal(snap, max_load_per_cpu))
        if current == "load_above_aim":
            measured[snap.server] = _against_limit("load_per_cpu", snap.load_per_cpu, max_load_per_cpu)
        if server_full_limits is None:
            return shared if force_load else current
        sample = snap.readings(now if trial_now is None else trial_now)
        cause = server_full.compare(
            sample, server_full_limits, current=current, shared=shared, server="main" if local else "peer",
            phase=trial_phase, kind=task_class.name.rsplit(":", 1)[-1], record=record_trial,
        )
        if force_load:  # Both answers above precede the override. Only the live gate honors it.
            return shared
        if not server_full_limits.enforce or shared or max_load_per_cpu is None:
            return current
        if not cause:
            return None
        if cause.startswith("unknown:") or cause == "age_s":
            measured.pop(snap.server, None)
            return "pressure_unknown"
        measured[snap.server] = _against_limit(cause, getattr(sample, cause), getattr(server_full_limits, cause))
        return FULL_WORDS.get(cause, "load_above_aim")

    main_snap = taken.get(MAIN)
    scores[MAIN] = weight(main_snap) * fit(main_snap) if main_snap is not None else 0.0
    for name, snap in sorted(taken.items()):
        if name == MAIN:
            continue
        if name in closed:
            refused[name] = "server_closed"
        elif snap is None:
            refused[name] = unavailable("snapshot_missing", snap)
        elif snap.weight == "manual_only" and server != name:
            refused[name] = "manual_only"
        elif now - snap.taken_at > settings.snapshot_max_age_s or snap.taken_at > now:
            refused[name] = unavailable("snapshot_stale", snap)
        elif not snap.hello_ok:
            refused[name] = unavailable("hello_mismatch", snap)
        elif quarantined(name):
            refused[name] = "quarantined"
        elif task_class.name not in snap.classes:
            refused[name] = "class_not_placeable"
        elif requires_sources and snap.sources_available is not True:
            refused[name] = "sources_unavailable"
        elif (missing := _missing_capability(snap, origin, model, account)) is not None:
            refused[name] = missing
        elif name in awaited:
            refused[name] = "queue_order"
        elif (why := capacity(snap)) is not None:
            refused[name] = why
        elif snap.weight == "manual_only":
            scores[name] = fit(snap)
        else:
            scores[name] = weight(snap) * fit(snap)
    if server is not None:
        if refused.get(server) == "sources_unavailable":
            raise PlacementError("placement_sources_unavailable", server)
        if server not in scores:
            raise ServerIneligible(server, refused.get(server, "unknown"), measured.get(server))
        return Decision(server, "--server", scores, refused)
    eligible_peers = [(name, score) for name, score in scores.items() if name != MAIN]
    if eligible_peers:
        main_why: str | None = None
        if MAIN in closed:
            main_why = "server_closed"
        elif MAIN in awaited:
            main_why = "queue_order"
        elif main_refusal is not None:
            main_why = main_refusal
        elif main_snap is not None and (main_snap.load_per_cpu is not None or main_snap.disk_used_pct is not None):
            main_why = capacity(main_snap)
        if main_why is not None:
            refused[MAIN] = main_why
        peer_loads = {name: effective_load(cast("Snapshot", taken[name])) for name, _ in eligible_peers}
        if all(val is not None for val in peer_loads.values()):
            best_peer = min(eligible_peers, key=lambda item: (cast("float", peer_loads[item[0]]), -item[1], item[0]))[0]
        else:
            best_peer = max(eligible_peers, key=lambda item: item[1])[0]
        main_eff = effective_load(main_snap) if main_snap is not None and main_why is None else None
        peer_eff = peer_loads[best_peer]
        if main_eff is not None and peer_eff is not None and peer_eff > main_eff + SERVER_BALANCE_MARGIN:
            return Decision(MAIN, "main has more room", scores, refused)
        return Decision(best_peer, "peer preferred", scores, refused)
    fallback = Decision(MAIN, "main fallback" if refused else "no peers configured", scores, refused)
    if MAIN in closed:
        raise MainClosed(fallback)
    return fallback


# ------------------------------------------------------------------------------------------------ charges

# A reachability quarantine clears after a clean reconciliation; these need an operator.
_STICKY_QUARANTINE = frozenset({"stray", "inventory_invalid", "check_invalid", "remote_refused", "stop_unconfirmed"})


@dataclass(frozen=True)
class Charge:
    server: str
    task_id: str
    nonce: str
    h: str
    creator_pid: int
    creator_start: str


def _read_placement_record(path: Path) -> dict[str, Any]:
    """A dangling link is not a missing record, and a pipe must not stall the pass."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise PlacementError("placement_record_invalid")
    return _read_json(path)


class ChargeIndex:
    """``<root>/placement_charges/<server>/<task>.<nonce>.json``: the only record of an open placement charge."""

    def __init__(self, root: Path) -> None:
        self.durable_root = root
        self.root = root / "placement_charges"

    def _path(self, server: str, task_id: str, nonce: str) -> Path:
        if not _ID.fullmatch(server) or server == MAIN:
            raise PlacementError("placement_server_invalid", repr(server))
        _check_identity(task_id, nonce)
        return self.root / server / f"{task_id}.{nonce}.json"

    def open(self, charge: Charge) -> Path:
        path = self._path(charge.server, charge.task_id, charge.nonce)
        _write_json(path, {
            "h": charge.h, "task_id": charge.task_id, "nonce": charge.nonce, "opened_at": time.time(),
            "creator": {"pid": charge.creator_pid, "start": charge.creator_start},
        }, root=self.durable_root, exclusive=True)
        return path

    def lookup(self, server: str, task_id: str, nonce: str) -> Charge | None:
        """A fresh read of one exact entry (never a cached scan)."""
        path = self._path(server, task_id, nonce)
        try:
            doc = _read_placement_record(path)
        except FileNotFoundError:
            return None
        return self._charge(server, doc, path)

    def names(self, server: str) -> frozenset[str]:
        """The file name of every open charge, unread."""
        try:
            return frozenset(path.name for path in (self.root / server).iterdir()
                             if path.suffix == ".json" and not path.name.startswith("."))
        except FileNotFoundError:
            return frozenset()

    def entries(self, server: str, *, damaged: list[str] | None = None) -> list[Charge]:
        """Read open charges strictly unless the caller accounts for unreadable files separately."""
        charges = []
        for name in sorted(self.names(server)):
            path = self.root / server / name
            try:
                charges.append(self._charge(server, _read_placement_record(path), path))
            except FileNotFoundError:
                continue  # released since the listing
            except (OSError, ValueError):
                if damaged is None:
                    raise
                damaged.append(path.stem)
        return charges

    def servers(self) -> list[str]:
        try:
            return sorted(path.name for path in self.root.iterdir() if path.is_dir())
        except FileNotFoundError:
            return []

    def count(self, server: str) -> int:
        return len(self.names(server))

    def remove(self, server: str, task_id: str, nonce: str) -> None:
        _unlink_durable(self._path(server, task_id, nonce))

    def _marker(self, server: str) -> Path:
        if not _ID.fullmatch(server) or server == MAIN:
            raise PlacementError("placement_server_invalid", repr(server))
        return self.root / server / ".quarantine"

    def quarantine(self, server: str, reason: str) -> None:
        """Quarantine a server; nothing replaces a reason that needs an operator, so the first one stands.

        The check and the write are one step under the marker's lock, so no writer acts on a stale reason.
        """
        marker = self._marker(server)
        _mkdir_durable(marker.parent, self.durable_root)
        with task_state_lock(marker):
            if self.quarantine_reason(server) in _STICKY_QUARANTINE:
                return
            _write_json(marker, {"reason": reason, "at": time.time(), "id": uuid.uuid4().hex},
                        root=self.durable_root)

    def quarantine_marker(self, server: str) -> dict[str, Any] | None:
        try:
            return _read_json(self._marker(server))
        except FileNotFoundError:
            return None

    def quarantine_reason(self, server: str) -> str | None:
        doc = self.quarantine_marker(server)
        return None if doc is None else str(doc.get("reason"))

    def quarantined(self, server: str) -> bool:
        return self.quarantine_reason(server) is not None

    def clear_quarantine_if(self, server: str, observed: Mapping[str, Any]) -> bool:
        """Remove the marker only if it is still exactly ``observed``; a newer marker stays. True when removed."""
        marker = self._marker(server)
        with task_state_lock(marker):
            if self.quarantine_marker(server) != observed:
                return False
            _unlink_durable(marker)
            return True

    @staticmethod
    def _charge(server: str, doc: Mapping[str, Any], path: Path) -> Charge:
        creator = doc.get("creator")
        task, _, nonce = path.stem.rpartition(".")
        _check_identity(task, nonce)
        if ((doc.get("task_id"), doc.get("nonce"), doc.get("h")) != (task, nonce, run_hash(task, nonce))
                or not isinstance(creator, dict) or type(creator.get("pid")) is not int
                or not isinstance(creator.get("start"), str) or not creator["start"]):
            raise PlacementError("placement_charge_invalid", str(path))
        return Charge(server, task, nonce, doc["h"], creator["pid"], creator["start"])


def reserve_charge(index: ChargeIndex, charge: Charge, hold: Callable[[], None]) -> None:
    """Write the charge, then the admission hold; a failed hold removes the charge again."""
    index.open(charge)
    try:
        hold()
    except Exception:
        index.remove(charge.server, charge.task_id, charge.nonce)
        raise


class PeerSlotLost(PlacementError):
    """The locked capacity check failed before a charge, hold or launch could exist."""


def reserve_slot(tasks: Path, server: str, room: int, task_id: str, nonce: str, hold: Callable[[], None],
                 covered: frozenset[str] = frozenset()) -> None:
    """Called under the main admission lock, with no network calls.

    ``room`` and ``covered`` are ``host_admission.plan_placement``'s: the workers its memory reading had room for and
    the charges open before that reading. Only charges opened since then take the room, so dispatches that planned on
    one reading cannot together exceed it, also when a covered charge closes in between.
    """
    from lu_machinery.dispatcher.worker import _identity

    index = ChargeIndex(state_directory(tasks))
    if index.quarantined(server):
        raise PlacementError("placement_server_ineligible", f"{server}: quarantined")
    if len(index.names(server) - covered) >= room:
        raise PeerSlotLost("placement_server_ineligible", f"{server}: does_not_fit")
    pid = os.getpid()
    start = _identity(pid)
    if not start:
        raise PlacementError("placement_creator_identity_unavailable")
    _mkdir_durable(index.durable_root, tasks)
    reserve_charge(index, Charge(server, task_id, nonce, run_hash(task_id, nonce), pid, start), hold)


def quarantine(tasks: Path, server: str) -> None:
    state = state_directory(tasks)
    tasks.mkdir(mode=0o700, parents=True, exist_ok=True)
    _mkdir_durable(state, tasks)
    ChargeIndex(state).quarantine(server, "placement_unreachable")


# ------------------------------------------------------------------------------------------- run record


def launch_blobs(spec, record: Mapping[str, Any], *,
                 budget: int = PlacementSettings.upload_budget_bytes) -> dict[str, bytes]:
    staged = _staged_files(spec.prompt_file.with_name(f"{spec.task_id}.inputs"), budget)
    if "placement_staged_digest" in record and record["placement_staged_digest"] != inputs_digest(staged):
        raise PlacementError("placement_request_invalid", ".inputs changed after admission")
    return pack_launch(spec, record, staged, budget)


def _check_deadlines(record: Mapping[str, Any]) -> None:
    for name in PLACED_DEADLINES:
        if not _number(record.get(name)):
            raise PlacementError(f"placement_invalid_{name}")


def pack_launch(spec, record: Mapping[str, Any], staged: dict[str, bytes], budget: int) -> dict[str, bytes]:
    """Use the same wire representation to price the upload at admission and to launch it."""
    target = write_boundary._final_delivery(dict(record), spec.task_id, record["run_nonce"])
    request = {name: getattr(spec, name) for name in (
        "task_id", "mode", "agent", "model", "effort", "provider", "claude_account", "codex_account",
    )}
    _check_deadlines(record)
    request.update({name: record[name] for name in ("run_nonce", *PLACED_DEADLINES)})
    # Older peers reject unknown top-level fields. Never send a protected order they could run.
    if dispatch_isolation.no_admin_required(record):
        request["no_admin"] = True
    options = {name: value for name, value in spec.options.items() if name in PLACED_OPTIONS}
    # Legacy peers enforce an exact option allowlist. Keep their wire format for ordinary work.
    if "rules" in options or "rules_sha256" in options:
        if spec.options.get("owned_path") != json.dumps(_owned_paths(record)):
            raise PlacementError("short_rules_scope")
    else:
        options.pop("research_role", None)
    if "rules" not in options and not providers.is_ukrainian_content_task(options):
        for key in _SOURCES_OPTIONS:
            options.pop(key, None)
    # The boundary deliberately discards command details. Observe only this lookup's
    # typed failure so a damaged success can never inherit a previous rate limit.
    from lu_machinery.common import github_client

    try:
        with github_client.observe_command_failure() as failure:
            options["placement_github_networks"] = " ".join(map(str, write_boundary.github_networks()))
    except write_boundary.Refused:
        status = failure.status
        if status is not None and (status in (408, 429) or 500 <= status <= 599):
            raise GitHubNetworksPending(failure.reset_at) from None
        raise PlacementError("placement_github_networks_unavailable") from None
    request.update(version=1, recipient=target[0] if target else None, options=options)
    blobs = {"prompt": spec.prompt_file.read_bytes()}
    if spec.agent == "agy":
        from lu_machinery.dispatcher import git

        # Pin main's choice even for a single-account dispatch. Never transmit a binding, login or source path.
        request["agy_account"] = agy_accounts.resolve_agy_account_label(spec.agy_account)
        items = []
        if "inputs" in spec.options:
            try:
                bound = agy_sandbox._inputs_from_spec(spec)
                if not bound or spec.mode != "read-only":
                    raise ValueError("invalid input binding")
                items = agy_sandbox.confirm_inputs(bound, repo_root=git.resolve_repo(record["repo"])[0])
            except (agy_sandbox.Refused, ValueError) as exc:
                raise PlacementError("placement_agy_inputs_invalid") from exc
        request["agy_inputs"] = agy_sandbox._input_proof(items)
        blobs.update({f"agy-input-{item['index']}": item["data"] for item in items})
    if "orchestrator" in record:
        # hands_serve prices the scope from this top-level marker before starting the provider.
        from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

        request["orchestrator"] = {"stream": orchestrator_stream(record)}
    if paths := _owned_paths(record):
        request["owned_paths"] = paths
    if staged:
        manifest = []
        for index, (path, data) in enumerate(sorted(staged.items())):
            manifest.append(dict(index=index, path=path, bytes=len(data), sha256=_sha256(data)))
            blobs[f"staged-input-{index}"] = data
        request["staged_inputs"] = manifest
    blobs["spec"] = json.dumps(request, allow_nan=False).encode()
    if schema := spec.options.get("output_schema_path"):
        data = Path(schema).read_bytes()
        if _sha256(data) != spec.options.get("output_schema_sha256"):
            raise PlacementError("placement_output_schema_changed")
        blobs["output-schema"] = data
    if sum(map(len, blobs.values())) > budget:
        raise PlacementError("placement_request_invalid", ".inputs and launch data exceed upload budget")
    return blobs


def _validate_staged(request: dict, blobs: Mapping[str, bytes], extra: set[str]) -> None:
    manifest = request.get("staged_inputs", [])
    if not isinstance(manifest, list) or len(manifest) > MAX_STAGED_FILES:
        raise PlacementError("placement_request_invalid", "invalid staged_inputs")
    paths: set[str] = set()
    dirs: set[str] = set()
    for index, item in enumerate(manifest):
        name = f"staged-input-{index}"
        data = blobs.get(name)
        if (not isinstance(item, dict) or not isinstance(data, bytes)
                or type(item.get("index")) is not int or type(item.get("bytes")) is not int
                or not _safe_relative(path := item.get("path"))
                or item != {"index": index, "path": path, "bytes": len(data), "sha256": _sha256(data)}):
            raise PlacementError("placement_request_invalid", "invalid staged input")
        paths.add(path)
        dirs.update(str(parent) for parent in Path(path).parents if parent != Path("."))
        extra.remove(name)
    if len(paths) != len(manifest) or paths & dirs or len(dirs) > _MAX_STAGED_DIRS:
        raise PlacementError("placement_request_invalid", "conflicting or excessive staged paths")


def validate_request(blobs: Mapping[str, bytes], task_id: str, nonce: str, *,
                     put_quota_bytes: int = PlacementSettings.upload_budget_bytes) -> dict:
    _check_identity(task_id, nonce)
    if not {"spec", "prompt"} <= blobs.keys():
        raise PlacementError("placement_request_invalid", "missing input blobs")
    if any(not isinstance(data, bytes) for data in blobs.values()) or sum(map(len, blobs.values())) > put_quota_bytes:
        raise PlacementError("placement_request_invalid", "invalid input data or quota exceeded")
    try:
        request = json_depth.loads(blobs["spec"].decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError) as exc:
        raise PlacementError("placement_request_invalid", "invalid input document") from exc
    if not isinstance(request, dict):
        raise PlacementError("placement_request_invalid")
    _check_deadlines(request)
    required = {"version", "task_id", "run_nonce", "mode", "agent", "model", "effort", "provider", "claude_account",
                "codex_account", "recipient", "options", *PLACED_DEADLINES}
    extra = set(blobs) - {"spec", "prompt", "output-schema"}
    required.update(request.keys() & {"owned_paths", "staged_inputs", "orchestrator"})
    if request.get("no_admin") is True and "orchestrator" not in request:
        required.add("no_admin")
    _owned_paths(request)
    _validate_staged(request, blobs, extra)
    if request.get("agent") == "agy":
        required.update(("agy_account", "agy_inputs"))
        proof = request.get("agy_inputs")
        if (request.get("agy_account") not in agy_accounts.AGY_ACCOUNT_LABELS
                or not isinstance(proof, list) or len(proof) > agy_sandbox.MAX_INPUTS
                or (proof and request.get("mode") != "read-only")):
            raise PlacementError("placement_request_invalid", "invalid AGY account or inputs")
        for index, item in enumerate(proof):
            name = f"agy-input-{index}"
            data = blobs.get(name)
            if (data is None or len(data) > agy_sandbox.MAX_INPUT_BYTES or not isinstance(item, dict)
                    or type(item.get("bytes")) is not int
                    or item != {"bytes": len(data), "mount": f"{agy_sandbox.INPUT_MOUNT}/{index}", "sha256": _sha256(data)}):
                raise PlacementError("placement_request_invalid", "invalid AGY input")
            extra.remove(name)
    if extra:
        raise PlacementError("placement_request_invalid", "unexpected input blobs")
    if (set(request) != required
            or type(request["version"]) is not int or request["version"] != 1
            or request["task_id"] != task_id or request["run_nonce"] != nonce or request["mode"] not in PLACED_MODES
            or not isinstance(request["agent"], str) or request["agent"] not in PLACED_AGENTS
            or (request["mode"] == "workspace-write" and request["agent"] not in PLACED_WRITE_AGENTS)
            or not isinstance(request["model"], str) or not request["model"]
            or any(request[name] is not None and not isinstance(request[name], str)
                   for name in ("effort", "provider", "claude_account", "codex_account", "recipient"))
            or not isinstance(request["options"], dict) or not set(request["options"]) <= PLACED_OPTIONS
            or any(not isinstance(value, str) for value in request["options"].values())
            or not request["options"].get("placement_github_networks")):
        raise PlacementError("placement_request_invalid")
    if request["recipient"] is not None and (not _ID.fullmatch(request["recipient"]) or request["recipient"] == task_id):
        raise PlacementError("placement_request_invalid", "invalid recipient")
    if "continuation" in request["options"]:
        from lu_machinery.dispatcher.session_continue import check_binding

        agent = request["agent"]
        try:
            check_binding(request["options"]["continuation"], agent, request["mode"], request.get(f"{agent}_account"))
        except ValueError:
            raise PlacementError("placement_request_invalid", "invalid continuation") from None
    if (request["options"].get("data_class", "").startswith("private-")
            or request["provider"] == write_boundary.SAVANT_PROVIDER):
        raise PlacementError("placement_request_invalid", "provider input needs local handling")
    if "orchestrator" in request:
        from lu_machinery.dispatcher.host_admission import TURN_TASK_PREFIX
        from lu_machinery.orchestration.dispatch_admission import orchestrator_stream
        from lu_machinery.review.model_catalog import routing_model

        if (request["agent"] != "agy" or request.get("agy_account") != "b"
                or request["model"] != routing_model("execution_routing", "agy_turn") or request["provider"] is not None
                or request["mode"] != "workspace-write" or not task_id.startswith(TURN_TASK_PREFIX)
                or not re.fullmatch(r"[a-f0-9]{32}", nonce) or request["hard_timeout"] <= 0
                or request.get("owned_paths") or "output-schema" in blobs
                or {"pr", "require_review_verdict", "review_profile", "review_mode", "review_author_model", "risk"}
                & request["options"].keys()):
            raise PlacementError("placement_request_invalid", "invalid orchestrator binding")
        try:
            if request["orchestrator"] != {"stream": orchestrator_stream(request)}:
                raise ValueError("unexpected orchestrator fields")
        except ValueError as exc:
            raise PlacementError("placement_request_invalid", "invalid orchestrator stream") from exc
    if _SHORT_OPTIONS.intersection(request["options"]):
        from lu_machinery.dispatcher import runtime_context
        from lu_machinery.dispatcher.store import RefusalError

        options = request["options"]
        paths = _owned_paths(request)
        try:
            runtime_context.short_rules_block(request["agent"], request["model"], request["mode"],
                                              request["provider"], options, paths)
        except RefusalError as exc:
            raise PlacementError(exc.refusal_reason.value) from exc
        options["owned_path"] = json.dumps(paths)
    return request


def state_directory(tasks: Path) -> Path:
    # Keep sidecars out of the flat active task inventory.
    return tasks / "placement"


def refused_before_launch(tasks: Path, task_id: str, nonce: str, server: str) -> bool:
    """A terminal run cannot send a first start after this check. Lost replies never prove refusal."""
    try:
        run = _read_json(PlacementRun.record_path(state_directory(tasks), task_id, nonce))
    except (OSError, ValueError):
        return False
    if (run.get("task_id") != task_id or run.get("nonce") != nonce or run.get("server") != server
            or run.get("h") != run_hash(task_id, nonce) or run.get("committed") is not False
            or run.get("status") not in ("failed", "cancelled", "timeout", "crashed")):
        return False
    launches = run.get("launches")
    if launches == {}:
        return "current_launch" not in run  # start() persists both fields before calling the peer
    # _start_failed preserves the explicit refusal only after a fenced, quiet check.
    # A quiet stop after a lost reply can also mean the provider ran to completion.
    if not isinstance(launches, dict) or len(launches) != 1:
        return False
    first = launches.get("1")
    return (isinstance(first, dict) and run.get("current_launch") == 1
            and str(run.get("error")).startswith("placement_start_refused:")
            and first.get("state") == "stopped" and first.get("invocation_id") is None)


def check_prepare(report: object, expected: Mapping[str, str]) -> None:
    """Refuse a checkout the read-only boundary would refuse (linked worktree, branch, registered origin, pins)."""
    if not isinstance(report, Mapping):
        raise PlacementError("placement_prepare_mismatch:report")
    if report.get("linked_worktree") is not True:
        raise PlacementError("placement_prepare_mismatch:linked_worktree")
    for key in ("branch", "origin_url", "head", "base"):
        value = report.get(key)
        if not isinstance(value, str) or not value or value != expected.get(key):
            raise PlacementError(f"placement_prepare_mismatch:{key}")


@dataclass
class Clock:
    """Main's clock and its sleep; tests pass a fake that advances on sleep."""

    now: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


def upload(hands: Hands, h: str, blobs: Mapping[str, bytes], settings: PlacementSettings,
           clock: Clock | None = None, *, cancelled: Callable[[], bool]) -> None:
    """Send input blobs; the run's aggregate is checked before the first byte, and a cut transfer resumes.

    ``cancelled`` (the run's durable mark, e.g. ``PlacementRun.cancel_marked``) is read before every request, so
    a cancelled run stops sending.

    The whole upload has the transfer budget (``import_seconds``); each request carries what is left of it, and a
    reply that arrives after it is not accepted. The server's committed offset must lie within the blob.
    """
    clock = clock or Clock()
    for name in blobs:
        if not _BLOB.fullmatch(name):
            raise PlacementError("placement_upload_refused:name", repr(name))
    total = sum(len(data) for data in blobs.values())
    if total > settings.upload_budget_bytes:
        raise PlacementError("placement_upload_refused:budget", f"{total} > {settings.upload_budget_bytes}")
    deadline = clock.now() + settings.import_seconds
    for name, data in blobs.items():
        digest = _sha256(data)
        offset = 0
        attempts = 0
        while True:
            if cancelled():
                raise PlacementError("placement_upload_cancelled", name)
            remaining = deadline - clock.now()
            if remaining <= 0:
                raise PlacementError("placement_upload_refused:deadline", name)
            chunk = data[offset:offset + settings.chunk_bytes]
            try:
                committed = hands.put(h, name, digest, len(data), offset, chunk, timeout=remaining)
            except HandsReplyLost:
                # A resend at the same offset is idempotent: the server answers with the length it committed.
                attempts += 1
                if attempts > 3:
                    raise PlacementError("placement_upload_refused:interrupted", name) from None
                continue
            except HandsRefused as exc:
                raise PlacementError(f"placement_upload_refused:{exc.code}", name) from None
            if clock.now() > deadline:
                raise PlacementError("placement_upload_refused:deadline", name)
            if isinstance(committed, bool) or not isinstance(committed, int) or not offset <= committed <= len(data):
                raise PlacementError("placement_upload_refused:offset_invalid", name)
            if chunk and committed == offset:
                # A reply that accepts bytes must commit some; one that never advances would resend forever.
                raise PlacementError("placement_upload_refused:no_progress", name)
            offset = committed
            if offset == len(data):
                break


class Publisher(Protocol):
    def publish(self, key: str, channel: str, sender: str, recipient: str, body: str) -> str: ...


class FleetPublisher:
    def publish(self, key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        from lu_machinery.dispatcher import store
        from lu_machinery.fleet_comms.authority import AuthorityRecipientRefused, open_authority_service

        page = store.task_page(sender)
        try:
            with open_authority_service() as service:
                message = service.publish_message(
                    sender=sender, body=body, channel=channel, recipients=[recipient], idempotency_key=key,
                    provenance={"Source": "read-only-worker", "Agent": sender, "Via": "fleet-comms",
                                **({"Page": page} if page else {})},
                )
        except AuthorityRecipientRefused as exc:
            raise PublishRefused(exc.cause) from exc
        return message.message_id


_DELIVERY_FIELDS = frozenset({"key", "channel", "sender", "recipient", "body"})


def validate_final_delivery(doc: object, *, key: str, sender: str, recipient: str | None) -> dict[str, str]:
    """Re-check the deferred Fleet request on main with the launcher broker's own rules.

    ``recipient`` is main's binding from the task record (``write_boundary._final_delivery``); the remote host
    never chooses it. A run without a binding (``None``) matches no request, so any request is refused.
    """
    if not isinstance(doc, dict) or set(doc) != _DELIVERY_FIELDS or not all(
            isinstance(value, str) for value in doc.values()):
        raise PlacementImportRefused("delivery_invalid", "takes key, channel, sender, recipient and body strings")
    if doc["key"] != key:
        raise PlacementImportRefused("delivery_invalid", "another run's key")
    if doc["sender"] != sender or doc["recipient"] != recipient:
        raise PlacementImportRefused("delivery_invalid", "the sender must be this task and the recipient its dispatcher")
    if not write_boundary._FLEET_CHANNEL.fullmatch(doc["channel"]):
        raise PlacementImportRefused("delivery_invalid", "channel is malformed")
    try:
        encoded = doc["body"].encode("utf-8") if doc["body"].strip() else b""
    except UnicodeEncodeError:
        encoded = b""
    if not 0 < len(encoded) <= write_boundary._MAX_FINAL_BODY:
        raise PlacementImportRefused("delivery_invalid", "body must be non-empty UTF-8 text within the limit")
    return {name: str(value) for name, value in doc.items()}


def _record_text(text: str) -> str:
    """Remote-derived text for a record's error: printable characters only, at most ``_RECORD_TEXT_MAX``."""
    printable = "".join(character if character.isprintable() else "?" for character in text)
    return printable if len(printable) <= _RECORD_TEXT_MAX else printable[:_RECORD_TEXT_MAX - 1] + "…"


def stderr_tail(text: str, *, last_line: bool = False) -> str:
    """Redact the verified stream before cutting it: a secret may straddle the tail or a line break."""
    from lu_machinery.agent_runtime.watchdog import _strip_ansi
    from lu_machinery.orchestration.dispatch_admission import redact_paths
    from lu_machinery.secret_redactor import redact_text

    clean = _strip_ansi(text).strip().replace("\r\n", "\n")
    if any(c != "\n" and unicodedata.category(c) in {"Cc", "Cf"} for c in clean):
        return "[stderr excerpt withheld: control or format characters]"
    safe = (redact_text(clean) or "").rstrip()
    if last_line and safe:
        safe = safe.splitlines()[-1]
    # Keep path matching bounded. A word cut at the left edge could be the suffix of a private path.
    if len(safe) > _RECORD_TEXT_MAX:
        cut = len(safe) - _RECORD_TEXT_MAX
        if not safe[cut - 1].isspace():
            while cut < len(safe) and not safe[cut].isspace():
                cut += 1
        safe = safe[cut:] or "[overlong stderr word withheld]"
    return _record_text(redact_paths(safe.strip()))


def _load_json(data: bytes, code: str) -> object:
    """Remote bytes to JSON; every decode failure (encoding, syntax, depth) is the typed refusal ``code``."""
    try:
        return json_depth.loads(data.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise PlacementImportRefused(code) from None


class PlacementRun:
    """The main-side placement record of one run and every transition on it.

    Every transition reads and writes the record under ``task_state_lock``; no ``Hands`` call is made with that
    lock held. The durable cancel mark governs every transition that can end the run.
    """

    def __init__(self, path: Path, hands: Hands, settings: PlacementSettings, *, clock: Clock | None = None,
                 publisher: Publisher | None = None, result_root: Path | None = None) -> None:
        self.path = path
        self.hands = hands
        self.settings = settings
        self.clock = clock or Clock()
        self.publisher = publisher
        self.result_root = result_root if result_root is not None else path.parent
        self.copy_connections = 0
        self.wait_for_copy = True

    @staticmethod
    def record_path(state_dir: Path, task_id: str, nonce: str) -> Path:
        _check_identity(task_id, nonce)
        return state_dir / f"{task_id}.{nonce}.placement.json"

    # -- record

    @classmethod
    def create(cls, state_dir: Path, *, task_record: Mapping[str, object], task_id: str, nonce: str, server: str,
               mode: str, hard_deadline: float | None, hands: Hands, settings: PlacementSettings,
               clock: Clock | None = None, publisher: Publisher | None = None,
               result_root: Path | None = None) -> PlacementRun:
        """``task_record`` is the dispatcher's record; its final-delivery recipient is bound here, once."""
        path = cls.record_path(state_dir, task_id, nonce)
        if not settings.enabled:
            raise PlacementError("placement_disabled")
        if server == MAIN or hands.server != server:
            raise PlacementError("placement_server_invalid", repr(server))
        target = write_boundary._final_delivery(dict(task_record), task_id, nonce)
        agy = {}
        if task_record.get("agent") == "agy" and mode == "read-only":
            options = task_record.get("options")
            raw = options.get("inputs", "[]") if isinstance(options, dict) else "[]"
            try:
                agy = {"agy_account": agy_accounts.resolve_agy_account_label(task_record.get("agy_account")),
                       "inputs": agy_sandbox._input_proof(json_depth.loads(raw, max_depth=64))}
            except (KeyError, TypeError, ValueError) as exc:
                raise PlacementError("placement_agy_binding_invalid") from exc
        _write_json(path, {
            **agy,
            "task_id": task_id, "nonce": nonce, "server": server, "h": run_hash(task_id, nonce), "mode": mode,
            "sender": task_id, "recipient": target[0] if target else None, "status": "running", "error": None,
            "prepared": None, "launches": {}, "client_cancel_nonce": None, "committed": False, "commit": None,
            "final_delivery": None, "result": None, "hard_deadline": hard_deadline,
        }, root=state_dir, exclusive=True)
        return cls(path, hands, settings, clock=clock, publisher=publisher, result_root=result_root)

    def read(self) -> dict[str, Any]:
        return _read_json(self.path)

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        with task_state_lock(self.path):
            record = self.read()
            yield record
            _write_json(self.path, record, root=self.path.parent)

    @property
    def import_root(self) -> Path:
        return self.path.with_name(self.path.name.removesuffix(".placement.json") + ".import")

    def _close(self, record: dict[str, Any], status: str, error: str | None, *, commit_owner: bool = False) -> str:
        """The one terminal step of a run; every exit calls it inside ``_locked``. Returns the record's status.

        1. A terminal record keeps its outcome: a settled run never reopens.
        2. A committed run is settled only by its commit owner (``commit``, ``_publish``, and recovery after the
           supervisor's proven death), after it recorded the promotion and publication outcome; any other exit
           leaves it to them.
        3. An uncommitted run with the durable cancel mark settles ``cancelled`` whatever was asked: the mark wins.
        4. An uncommitted run never publishes: a deferred delivery its current launch imported is ``abandoned``.
           (A run that imported none keeps ``final_delivery`` empty: there was nothing to abandon.)
        5. An unsuccessful write run keeps its verified bundle on main for recovery. The terminal record is
           written durably before staging is removed. If the artifact store refuses the bundle, keep the staged
           copy and record its location instead. Local disk only; no remote call.

        Re-entry keeps the terminal record and finishes any staging cleanup interrupted after that write.
        """
        if record["status"] not in TERMINAL:
            if record["committed"] and not commit_owner:
                return str(record["status"])
            if not record["committed"]:
                if record["client_cancel_nonce"] is not None:
                    status, error = "cancelled", None
                launch = record["launches"].get(str(record.get("current_launch"))) or {}
                if launch.get("state") == "imported" and DELIVERY_BLOB in launch.get("files", {}):
                    record["final_delivery"] = {"state": "abandoned", "reason": _ABANDONED[status]}
            record["status"] = status
            record["error"] = error
            if status != "done" and record["mode"] == "workspace-write":
                self._retain_recovery_bundle(record)
            _write_json(self.path, record, root=self.path.parent)
        if record.get("recovery_bundle", {}).get("error"):
            return str(record["status"])  # staging still holds the only confirmed copy
        try:
            shutil.rmtree(self.import_root)
        except FileNotFoundError:
            pass
        else:
            _fsync_dir(self.import_root.parent)
        return str(record["status"])

    def _retain_recovery_bundle(self, record: dict[str, Any]) -> None:
        """Link the verified bundle into this run's private task artifacts."""
        n = str(record.get("current_launch"))
        launch = record["launches"].get(n, {})
        entry = launch.get("files", {}).get(COMMITS_BLOB)
        if launch.get("state") != "imported" or entry is None:
            return
        source = self.import_root / n / COMMITS_BLOB
        task = self.result_root / f"{record['task_id']}.json"
        name = f"placed-{record['nonce']}.bundle"
        try:
            with _record_artifact_directory(task, create=True) as target:
                try:
                    os.link(source, name, dst_dir_fd=target, follow_symlinks=False)
                except FileExistsError:
                    # A previous close may have linked the file before writing the terminal record.
                    if not os.path.samestat(source.lstat(), os.stat(name, dir_fd=target, follow_symlinks=False)):
                        raise
                os.fsync(target)
        except OSError:
            record["recovery_bundle"] = {**entry, "state": "kept", "path": str(source),
                                         "error": "placement_artifact_store_unavailable",
                                         "server": record["server"], "run": record["h"]}
        else:
            record["recovery_bundle"] = {**entry, "state": "promoted",
                                         "path": f"{task.with_suffix('.artifacts').name}/{name}"}

    def fail(self, error: str) -> str:
        """Settle a typed failure through ``_close`` (``cancelled`` when the mark is set)."""
        return self.abandon("failed", error)

    def abandon(self, status: str, error: str | None) -> str:
        if status not in _ABANDONED:
            raise ValueError(f"placement cannot abandon a run as {status!r}")
        with self._locked() as record:
            return self._close(record, status, error)

    def _quarantine(self, reason: str = "placement_unreachable") -> None:
        """No reply clears on a clean reconcile; an answer that refuses or proves nothing needs an operator."""
        ChargeIndex(self.path.parent).quarantine(self.hands.server, reason)

    # -- prepare and start

    def _wait_until_open(self) -> None:
        """A supervisor admitted just before closure already owns its run. Wait outside all locks."""
        began = None
        while self.hands.server in closed_servers():
            if began is None:
                began = self.clock.now()
            if _over(self.read()):
                return  # the normal locked check below handles cancellation and settlement
            self.clock.sleep(self.settings.retry_interval_s)
        if began is not None:
            # The provider still gets its full timeout. Keep the publication window in step.
            waited = self.clock.now() - began
            with self._locked() as record:
                if not _over(record) and record["hard_deadline"] is not None:
                    record["hard_deadline"] += waited

    def prepare(self, spec: Mapping[str, str]) -> bool:
        """Ask the server for the run's checkout and refuse it before any start unless the boundary would accept it.

        ``spec`` names the branch, registered origin, head and base the run is pinned to.
        """
        self._wait_until_open()
        with self._locked() as record:
            if record["status"] in TERMINAL or record["client_cancel_nonce"] is not None:
                self._close(record, "failed", "placement_settled")
                return False
        try:
            report = self.hands.prepare(record["h"], record["task_id"], record["nonce"], spec)
        except HandsRefused as exc:
            self.fail(f"placement_prepare_refused:{exc.code}")
            return False
        except (HandsUnreachable, HandsReplyLost):
            self._quarantine()
            self.fail("placement_unreachable")
            return False
        try:
            check_prepare(report, spec)
        except PlacementError as exc:
            self.fail(exc.code)
            return False
        with self._locked() as record:
            if record["status"] in TERMINAL or record["client_cancel_nonce"] is not None:
                self._close(record, "failed", "placement_settled")
                return False
            record["prepared"] = {"head": spec["head"], "base": spec["base"]}
        return True

    def start(self, n: int, inputs_sha256: str) -> RemoteChild | None:
        """Start launch ``n`` once. ``None`` means the run settled without a provider run on this server.

        Nothing returned here authorizes a run elsewhere: a refusal, a lost reply and an unreachable server all
        settle ``failed`` (``cancelled`` when the mark is set) and the CTO re-dispatches as a new task.
        """
        if n == 1:  # correction launches belong to a run already in progress
            self._wait_until_open()
        with self._locked() as record:
            if record["status"] in TERMINAL or record["committed"] or record["client_cancel_nonce"] is not None:
                # Settled, deciding its publication, or cancelled: never a new launch.
                self._close(record, "failed", "placement_settled")
                return None
            if not record["prepared"]:
                raise PlacementError("placement_not_prepared")
            if str(n) in record["launches"]:
                # A launch number is used once; a restart that finds it never sends a second start.
                raise PlacementError("placement_launch_exists", str(n))
            h = record["h"]
            digest = launch_digest(record["task_id"], record["nonce"], record["server"], n, inputs_sha256)
            record["launches"][str(n)] = {
                "unit": unit_name(h, n), "launch_digest": digest,
                "launch_id": f"{record['task_id']}:{record['nonce']}:{n}", "state": "starting",
                "invocation_id": None,
            }
            record["current_launch"] = n
        try:
            invocation = self.hands.start(h, n, digest)
        except HandsRefused as exc:
            self._start_failed(n, f"placement_start_refused:{exc.code}")
            return None
        except (HandsReplyLost, HandsUnreachable, TimeoutError, ValueError):
            self._start_failed(n, "placement_start_unknown")
            return None
        if not isinstance(invocation, str) or not _ID.fullmatch(invocation):
            self._start_failed(n, "placement_start_unknown")
            return None
        with self._locked() as record:
            launch = record["launches"][str(n)]
            launch["invocation_id"] = invocation
            if launch["state"] == "starting":  # a cleanup that already proved it stopped is never overwritten
                launch["state"] = "started"
        # A run that settled while the reply was in flight (a cancel whose stop was unproven) still gets its child:
        # the unit is recorded truthfully and the child's first poll ends the wait through its one exit.
        return RemoteChild(self, n)

    def _start_failed(self, n: int, error: str) -> None:
        """Fenced stop, then check: a quiet server settles ``error`` (``cancelled`` when marked); no proof of
        quiet settles a typed failure (``placement_unreachable``, ``placement_stop_refused`` or
        ``placement_check_invalid``) and quarantines the server."""
        h = self.read()["h"]
        unproven, reason = "placement_unreachable", "placement_unreachable"
        try:
            self.hands.stop(h)
            reply = self.hands.check(h)
            if _check_reply_valid(reply):
                quiet = reply.fence and all(state.quiet for state in reply.launches.values())
            else:
                # Invalid evidence about a launch that may have run: the same sticky reason poll and reconcile use.
                quiet, unproven, reason = False, "placement_check_invalid", "check_invalid"
        except (HandsUnreachable, HandsReplyLost):
            quiet = False
        except HandsRefused:
            # A refusal proves nothing about the start that may have run, and it is an answer: an operator decides.
            quiet, unproven, reason = False, "placement_stop_refused", "remote_refused"
        if not quiet:
            self._quarantine(reason)
        with self._locked() as record:
            record["launches"][str(n)]["state"] = "stopped" if quiet else "unknown"
            self._close(record, "failed", error if quiet else unproven)

    def recover_starting(self) -> None:
        """After a supervisor restart: a launch left at ``starting`` is never re-sent; it is fenced and settled.

        A run that settled meanwhile (an early cancel) still has its launch fenced and recorded, never left
        ``starting``.
        """
        for key, launch in self.read()["launches"].items():
            if launch["state"] == "starting":
                self._start_failed(int(key), "placement_start_unknown")

    # -- cancel

    def cancel(self, client_nonce: str) -> str:
        """Mark first (durable, no PID needed), then stop every launch by name outside the lock.

        With nothing launched the run settles ``cancelled`` at once. A stop that is not proven settles it too (the
        mark wins in ``_close``), so no wait polls a unit that may keep running; the charge stays for reconciliation.
        A proven stop leaves the settlement to the wait, which confirms quiet within ``unreachable_grace_s``.
        """
        with self._locked() as record:
            if record["committed"]:
                return "cancel_too_late"
            if record["status"] in TERMINAL:
                self._close(record, "failed", "placement_settled")
                return "already_terminal"
            record["client_cancel_nonce"] = client_nonce
            h = record["h"]
            if all(launch["state"] in _QUIET_LAUNCH for launch in record["launches"].values()):
                # Nothing launched, or every launch is proven quiet (fenced, or collected and imported): no stop
                # is needed and no waiter may remain to read the mark, so the cancel settles here.
                self._close(record, "cancelled", None)
                return "cancel_marked"
        try:
            self.hands.stop(h)
        except (HandsUnreachable, HandsReplyLost):
            self._quarantine()
            self.fail("placement_stop_unproven")
        except HandsRefused:
            self._quarantine("remote_refused")
            self.fail("placement_stop_refused")
        return "cancel_marked"

    def cancel_marked(self) -> bool:
        return self.read()["client_cancel_nonce"] is not None

    # -- commit and publish

    def commit(self, final_dest: Path | None, *, response: bytes | None = None,
               land: Callable[[], str | None] | None = None, no_changes: bool = False) -> str:
        """The single locked decision for the run's current launch.

        Cancellation and the publish deadline are read here. A run that passes them records its commit claim
        durably, then promotes the verified bytes of exactly that launch and opens its one Fleet publication.
        Re-entry observes the claim and never promotes or publishes again. Returns the record status.

        ``land`` (a placed write run's landing of its commits) runs after the claim is durable and outside the lock,
        so a cancel then answers ``cancel_too_late`` rather than waiting on it; a refusal it returns settles the run
        ``failed`` with that code, before anything is promoted or published.

        A clean writer without commits keeps its verified answer under the same claim. It never publishes
        a deferred message or counts as a successful delivery.
        """
        with self._locked() as record:
            if record["status"] in TERMINAL:
                return self._close(record, "failed", "placement_settled")  # keeps the outcome; drops the staging
            if record["committed"]:
                return str(record["status"])  # re-entry: the open publication decides this run
            if record["client_cancel_nonce"] is not None:
                return self._close(record, "cancelled", None)
            n = record.get("current_launch")
            found = record["launches"].get(str(n)) if n is not None else None
            launch: dict[str, Any] = found if isinstance(found, dict) else {}
            if launch.get("state") != "imported":
                return self._close(record, "failed", "placement_not_imported")
            staged = self.import_root / str(n)
            result = None
            try:
                delivery = self._verified_delivery(record, launch, staged)
                if no_changes:
                    delivery = None
                if delivery is not None and self.publisher is None:
                    raise PlacementError("placement_publisher_missing")
                if final_dest is not None and (response is not None or "final" in launch["files"]):
                    _check_within(final_dest.parent, self.result_root)
                    if final_dest.is_relative_to(self.import_root):
                        # The one exit removes the staging root once the run settles; a result there would go too.
                        raise PlacementError("placement_path_invalid", "the result path is inside the staging")
                    if response is None:
                        source = "final"
                        entry = launch["files"][source]
                        _verify_file(staged / source, entry)
                    else:
                        # The dispatcher parsed and validated the sealed provider output before committing it.
                        # This file is main-owned and cannot collide with a name the hands can supply.
                        source = ".response"
                        entry = {"size": len(response), "sha256": _sha256(response)}
                        with (staged / source).open("wb") as stream:
                            stream.write(response)
                            stream.flush()
                            os.fsync(stream.fileno())
                        _fsync_dir(staged)
                    result = {"state": "promoting", "launch": n, "path": str(final_dest), "source": source, **entry}
            except PlacementError as exc:
                return self._close(record, "failed", exc.code)
            # The cutoff is read after verification, immediately before the claim: verifying takes time.
            if record["hard_deadline"] is not None and self.clock.wall() > record["hard_deadline"] + self.settings.import_seconds:
                return self._close(record, "timeout", "placement_publish_expired")
            record["committed"] = True
            record["commit"] = {"launch": n}
            record["result"] = result
            record["final_delivery"] = (
                {"state": "publishing", "key": delivery["key"], "channel": delivery["channel"],
                 "body_sha256": _sha256(delivery["body"].encode())}
                if delivery else {"state": "none"})
            if no_changes:
                record["commit"]["no_changes"] = True
                if DELIVERY_BLOB in launch["files"]:
                    record["final_delivery"] = {"state": "abandoned", "reason": "no_deliverable"}
            if land is not None:
                record["landing"] = {"state": "landing"}
            _write_json(self.path, record, root=self.path.parent)  # durable before anything is visible
            if land is None and (status := self._promote(record, staged, delivery)) is not None:
                return status
        if land is not None:
            try:
                refusal = land()
            except Exception:  # the landing's outcome is unknown: the run is failed and its result never promoted
                refusal = "placement_landing_unknown"
            with self._locked() as record:
                record["landing"] = {"state": "landed"} if refusal is None else {"state": "refused", "code": refusal}
                if refusal is not None:
                    if delivery is not None:
                        record["final_delivery"] = {**record["final_delivery"], "state": "abandoned", "reason": "failed"}
                    return self._close(record, "failed", refusal, commit_owner=True)
                # Durable before the result is visible: recovery promotes only a landing recorded as landed.
                _write_json(self.path, record, root=self.path.parent)
                if (status := self._promote(record, staged, delivery)) is not None:
                    return status
        assert delivery is not None  # ``_promote`` settles a run that publishes nothing
        return self._publish(delivery)

    @contextmanager
    def _copy_lock(self, suffix: str) -> Iterator[None]:
        """Probe the collector's task_state_lock, including its check for a retired inode."""
        lock = self.path.with_name(self.path.name.removesuffix(".placement.json") + suffix + ".lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)) as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CopyPending from exc
            if not os.path.samestat(os.fstat(stream.fileno()), lock.stat()):
                raise CopyPending
            yield

    def copied(self) -> bool:
        """A start can release only a run that needs neither transfer nor retention."""
        with self._copy_lock(".collect"), self._copy_lock(".recover"):
            record = self.read()
            if record.get("current_launch") is None:
                return isinstance(record["launches"], dict) and not record["launches"]
            if record.get("artifacts", {}).get("state") not in ("promoted", "none"):
                return False
            if record["mode"] == "read-only" or record["status"] == "done":
                return True
            bundle = record.get("recovery_bundle", {})
            return record.get("recovery_checked") is True and bundle.get("state", "none") in ("promoted", "none")

    def _retained(self, record: Mapping[str, Any]) -> bool:
        charge = ChargeIndex(self.path.parent)._path(record["server"], record["task_id"], record["nonce"])
        return charge.with_suffix(".kept").is_file() and not charge.exists()

    def collect_artifacts(self, *, on_demand: bool = False) -> dict[str, Any]:
        """Copy the worker's artifact files off the quiet server before its run directory goes, however the run
        ended (#3362). Only an uncharged, journalled retention retries a failed copy.

        ``promoted``: every file is on main under the digest the server listed. ``none``: there was no file.
        ``kept``: the copy failed, so the server must keep the run directory. An unanswered call, or a launch that
        still runs, raises ``HandsReplyLost`` or ``HandsUnreachable`` and records nothing: the caller asks again.
        """
        staged = self.path.with_name(self.path.name.removesuffix(".placement.json") + ".collect")
        with task_state_lock(staged) if self.wait_for_copy else self._copy_lock(".collect"):
            record = self.read()
            outcome: dict[str, Any] | None = record.get("artifacts")
            # An omission receipt (including one written before streams) proves every safe
            # file was installed. Always decide *after* taking the per-run lock.
            if outcome is None or (outcome["state"] == "kept" and
                                   (on_demand if outcome.get("deferred") else
                                    not outcome.get("omitted") and self._retained(record))):
                from lu_machinery.telemetry.emit import emit_event

                started = self.clock.now()
                self.copy_connections = 0
                n = record.get("current_launch")
                try:
                    outcome = {"state": "none"} if n is None else self._collect(record, n, staged, on_demand)
                except (PlacementError, OSError) as exc:
                    code = exc.code if isinstance(exc, PlacementError) else "placement_artifact_store_unavailable"
                    outcome = {**(outcome or {}), "state": "kept", "error": code, "server": record["server"], "run": record["h"]}
                if outcome["state"] != "kept" or outcome.get("omitted") or not any(staged.glob("artifact-[0-9]*")):
                    shutil.rmtree(staged, ignore_errors=True)
                with self._locked() as record:
                    record["artifacts"] = outcome
                emit_event("placement_copy", {"seconds": self.clock.now() - started, "connections": self.copy_connections,
                                              "bytes": outcome.get("bytes"), "count": outcome.get("count"),
                                              "state": outcome["state"]})
            return outcome

    def collect_recovery(self) -> dict[str, Any]:
        """Recover unsuccessful writes and check any checkout before trimming a retained run.

        Always checks the peer's ``recovery-manifest`` once per non-done write run (even if ``_retain_recovery_bundle``
        already linked a commits-only bundle from ``out/commits``), upgrading the bundle when unfinished files exist.
        Returns ``{"state": "promoted", ...}`` when every changed non-ignored file is safely on main,
        ``{"state": "none"}`` when nothing needed recovery, or
        ``{"state": "kept", "error": ..., "server": ..., "run": ...}`` when recovery failed, exceeded bounds,
        or had unbundled files (private/secret/nested/hidden) so the peer keeps ``trash/<h>``.
        """
        staged = self.path.with_name(self.path.name.removesuffix(".placement.json") + ".recover")
        with task_state_lock(staged) if self.wait_for_copy else self._copy_lock(".recover"):
            record = self.read()
            retrying = self._retained(record)
            if not retrying and (record.get("mode") != "workspace-write" or (
                    record.get("status") == "done" and record.get("artifacts", {}).get("state") != "kept")):
                return {"state": "none"}
            existing = record.get("recovery_bundle")
            retained = existing if isinstance(existing, dict) and existing.get("path") else {}
            if isinstance(existing, dict) and existing.get("error") and not retrying:
                return {**retained, "state": "kept", "error": existing["error"],
                        "server": record["server"], "run": record["h"]}
            if record.get("recovery_checked") and not (retrying and existing and existing.get("error")):
                if isinstance(existing, dict) and existing.get("state") in ("promoted", "kept", "none"):
                    return existing
                return {"state": "none"}
            n = record.get("current_launch")
            tree_state: dict[str, bool] | None = None
            try:
                if n is None:
                    outcome: dict[str, Any] = {"state": "none"}
                else:
                    outcome, tree_state = self._collect_recovery(record, n, staged, existing=existing)
            except (PlacementError, OSError) as exc:
                code = exc.code if isinstance(exc, PlacementError) else "placement_artifact_store_unavailable"
                outcome = {**retained, "state": "kept", "error": code,
                           "server": record["server"], "run": record["h"]}
            finally:
                shutil.rmtree(staged, ignore_errors=True)
            with self._locked() as record:
                record["recovery_checked"] = True
                if tree_state is not None:
                    record["recovery_tree"] = tree_state
                if outcome.get("state") in ("promoted", "kept") or retrying:
                    record["recovery_bundle"] = outcome
            return outcome

    def _collect_recovery(
        self,
        record: Mapping[str, Any],
        n: int,
        staged: Path,
        *,
        existing: object = None,
    ) -> tuple[dict[str, Any], dict[str, bool] | None]:
        h, deadline = record["h"], self.clock.now() + self.settings.import_seconds
        shutil.rmtree(staged, ignore_errors=True)
        _mkdir_durable(staged, self.path.parent)
        try:
            raw = self._get_all(h, n, RECOVERY_META_BLOB, None, self.settings.control_doc_bytes, deadline,
                                staged=staged, settled=True)
        except PlacementImportRefused as exc:
            reason = exc.code.rpartition(":")[2]
            if self._retained(record) or record.get("artifacts", {}).get("state") == "kept":
                raise
            if reason == "get_released":
                return {"state": "none"}, None
            if reason == "get_not_listed":
                # Older peer without recovery-manifest: only safe to drop if imported audit proved clean.
                launch = record.get("launches", {}).get(str(n), {})
                audit = launch.get("change_capture") if isinstance(launch, Mapping) else None
                gaps = set(audit.get("gaps") or ()) if isinstance(audit, Mapping) else set()
                if (isinstance(audit, Mapping) and isinstance(audit.get("dirty"), list)
                        and not audit["dirty"]
                        and not (gaps & {"checkout_status", "checkout_inventory_incomplete", "peer_capture_too_large"})):
                    if isinstance(existing, dict) and existing.get("path"):
                        return {**existing, "state": "promoted"}, {"dirty": False, "untracked_only": False}
                    return {"state": "none"}, {"dirty": False, "untracked_only": False}
                raise
            if reason == "get_not_collected":
                raise HandsReplyLost("get") from None
            raise
        meta = _load_json(raw, "recovery_invalid")
        if not isinstance(meta, dict) or not isinstance(meta.get("dirty"), bool):
            raise PlacementImportRefused("recovery_invalid")
        raw_unbundled = meta.get("unbundled_count", 0)
        if type(raw_unbundled) is not int or raw_unbundled < 0:
            raise PlacementImportRefused("recovery_invalid")
        tree_state = {
            "dirty": meta["dirty"],
            "untracked_only": bool(meta.get("untracked_only", False)),
        }
        bundle_info = meta.get("bundle")
        has_commits = bool(meta.get("has_commits", False))
        has_unfinished = bool(meta.get("has_unfinished", False))
        promoted: dict[str, Any] | None = None
        if bundle_info is not None:
            if (not isinstance(bundle_info, dict) or type(bundle_info.get("size")) is not int
                    or bundle_info["size"] <= 0
                    or not isinstance(bundle_info.get("sha256"), str)
                    or not _SHA256.fullmatch(bundle_info["sha256"])):
                raise PlacementImportRefused("recovery_invalid")
            # Reuse the already-retained commits bundle when no unfinished commit needs adding.
            if (isinstance(existing, dict) and existing.get("path") and not existing.get("error")
                    and not has_unfinished and existing.get("sha256") == bundle_info["sha256"]):
                promoted = {
                    **existing,
                    "state": "promoted",
                    "has_commits": has_commits,
                    "has_unfinished": False,
                }
            else:
                size = bundle_info["size"]
                if size > self.settings.import_budget_bytes:
                    raise PlacementImportRefused("import_budget")
                _check_artifact_space(self.result_root, size, self.settings.import_free_floor_bytes)
                self._get_all(h, n, RECOVERY_BUNDLE_BLOB, bundle_info, size, deadline, staged=staged, settled=True)
                source = staged / RECOVERY_BUNDLE_BLOB
                task = self.result_root / f"{record['task_id']}.json"
                name = f"placed-{record['nonce']}.bundle"
                tmp_name = f".{name}.{uuid.uuid4().hex}.tmp"
                with _record_artifact_directory(task, create=True) as target:
                    os.link(source, tmp_name, dst_dir_fd=target, follow_symlinks=False)
                    try:
                        os.replace(tmp_name, name, src_dir_fd=target, dst_dir_fd=target)
                    except BaseException:
                        with suppress(OSError):
                            os.unlink(tmp_name, dir_fd=target)
                        raise
                    os.fsync(target)
                promoted = {
                    "state": "promoted",
                    "size": size,
                    "sha256": bundle_info["sha256"],
                    "path": f"{task.with_suffix('.artifacts').name}/{name}",
                    "has_commits": has_commits,
                    "has_unfinished": has_unfinished,
                }
        retained = existing if isinstance(existing, dict) and existing.get("path") else {}
        if raw_unbundled > 0:
            kept: dict[str, Any] = {
                **(promoted or retained),
                "state": "kept",
                "error": "placement_recovery_unbundled_files",
                "unbundled_count": raw_unbundled,
                "server": record["server"],
                "run": record["h"],
            }
            return kept, tree_state
        if promoted is not None:
            return promoted, tree_state
        if meta["dirty"]:
            return {
                **retained,
                "state": "kept",
                "error": "placement_recovery_unbundled_files",
                "server": record["server"],
                "run": record["h"],
            }, tree_state
        return {"state": "none"}, tree_state

    def _fetch_artifacts(self, h: str, n: int, staged: Path, entries: list[dict[str, Any]], deadline: float) -> None:
        """Only complete verified files survive a disconnect. The peer never supplies a local name."""
        shutil.rmtree(staged / "tree", ignore_errors=True)
        missing = []
        for index, entry in enumerate(entries):
            blob = staged / f"artifact-{index}"
            if os.path.lexists(blob):
                info = blob.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == entry["size"]:
                    with suppress(PlacementError):
                        _verify_file(blob, entry)
                        continue
                blob.unlink()
            missing.append(index)
        _check_artifact_space(self.result_root, sum(entries[i]["size"] for i in missing),
                              self.settings.import_free_floor_bytes)
        if not missing:
            return

        pending = bytearray()
        position = 0

        def receive(block: bytes) -> None:
            nonlocal position
            pending.extend(block)
            while pending:
                if position == len(missing):
                    raise PlacementImportRefused("oversize")
                index = missing[position]
                entry = entries[index]
                if len(pending) < 8:
                    break
                if int.from_bytes(pending[:8]) != entry["size"]:
                    raise PlacementImportRefused("size_mismatch")
                end = 8 + entry["size"]
                if len(pending) < end:
                    break
                data = bytes(memoryview(pending)[8:end])
                if _sha256(data) != entry["sha256"]:
                    raise PlacementImportRefused("digest_mismatch")
                agy_sandbox._write_private(staged / f"artifact-{index}", data)
                del pending[:end]
                position += 1

        stream = getattr(self.hands, "stream_artifacts", None)
        if stream is not None:
            selected = ["0"] * len(entries)
            for i in missing:
                selected[i] = "1"
            try:
                self.copy_connections += 1
                stream(h, n, "".join(selected), receive, timeout=max(0, deadline - self.clock.now()))
                if position != len(missing):
                    raise HandsReplyLost("artifacts")
                if self.clock.now() > deadline:
                    raise PlacementImportRefused("import_deadline")
                return
            except HandsRefused as exc:
                if exc.code != "verb_unknown" or position or pending:
                    raise PlacementImportRefused(f"get_{exc.code}") from None
        for index in missing:
            entry = entries[index]
            name = f"artifact-{index}"
            (staged / f"{name}.part").unlink(missing_ok=True)
            self._get_all(h, n, name, entry, entry["size"], deadline, staged=staged, settled=True)

    def _collect(self, record: Mapping[str, Any], n: int, staged: Path, on_demand: bool) -> dict[str, Any]:
        """Preserve the sealed reader's original destination. Other copies share the root with the relay."""
        h, deadline = record["h"], self.clock.now() + self.settings.import_seconds
        launch = record["launches"].get(str(n), {})
        sealed = launch.get("files", {}).get(ARTIFACT_MANIFEST)
        # Sealed exports report the counts at import. Quiet collection carries them on the manifest.
        tests: dict[str, int] = dict(launch.get("test_artifacts", {}))
        try:
            raw = self._get_all(h, n, ARTIFACT_MANIFEST, sealed, self.settings.artifact_manifest_bytes, deadline,
                                settled=True)
        except PlacementImportRefused as exc:
            reason = exc.code.rpartition(":")[2]
            if sealed or staged.exists() or record.get("artifacts", {}).get("state") == "kept":
                raise  # a missing retained manifest never proves an empty run
            if reason in {"get_not_listed", "get_released"}:  # the launch left no file, or never existed there
                return {"state": "none", "test_artifacts": tests} if tests else {"state": "none"}
            if reason == "get_not_collected":
                raise HandsReplyLost("get") from None
            raise
        published: list[Any] = []
        manifest, omitted = _collection_manifest(raw, tests, published)
        files: dict[str, dict[str, Any]] = {}
        try:
            for index, row in enumerate(manifest):
                files[f"artifact-{index}"] = {"size": row["size"], "sha256": row["sha256"]}
        except (KeyError, TypeError):
            raise PlacementImportRefused("artifacts_invalid") from None
        paths = _validate_artifact_rows(files, manifest)
        if published and (published[0] not in paths or "/" in published[0]):  # the list names the root of the tree
            raise PlacementImportRefused("published_invalid")
        entries = [files[f"artifact-{index}"] for index in range(len(paths))]
        total = sum(entry["size"] for entry in entries)
        if total > self.settings.import_budget_bytes:
            raise PlacementImportRefused("import_budget")
        outcome: dict[str, Any] = {"state": "promoted", "count": len(paths), "bytes": total, "manifest_sha256": _sha256(raw)}
        if os.path.lexists(staged) and not stat.S_ISDIR(staged.lstat().st_mode):
            raise PlacementError("placement_import_changed")
        marker = staged / ("manifest-" + outcome["manifest_sha256"])
        previous = record.get("artifacts", {}).get("manifest_sha256")
        if (previous and previous != outcome["manifest_sha256"]) or (any(staged.glob("manifest-*")) and not marker.exists()):
            raise PlacementImportRefused("digest_mismatch")
        if published:
            outcome["published"] = published[0]
        if tests:
            outcome["test_artifacts"] = tests
            if not paths and not omitted:
                return {"state": "none", "test_artifacts": tests}
        if omitted:
            outcome.update(state="kept", omitted=omitted, server=record["server"], run=h,
                           error="placement_import_refused:get_placement_artifacts_invalid_" + ",".join(sorted(omitted)))
            if not paths:
                return outcome
        if not on_demand and (len(paths) > AUTO_ARTIFACT_FILES or total > AUTO_ARTIFACT_BYTES):
            return {**outcome, "state": "kept", "deferred": True, "server": record["server"], "run": h,
                    "error": "placement_artifacts_on_demand"}
        task = self.result_root / f"{record['task_id']}.json"
        direct = sealed and record["committed"]
        dest = task.with_suffix(".artifacts")
        if not direct:
            dest /= f"placed-{record['nonce']}"
        tree = staged / "tree"
        installed_before = os.path.lexists(dest)
        if not installed_before:
            _mkdir_durable(staged, self.path.parent)
            if not marker.exists():
                agy_sandbox._write_private(marker, b"")
            self._fetch_artifacts(h, n, staged, entries, deadline)
            if published:
                _published_rows((staged / f"artifact-{paths.index(published[0])}").read_bytes(), paths)
            self._link_artifacts(tree, staged, paths, files)
            _check_artifact_space(self.result_root, 0, self.settings.import_free_floor_bytes)
        with nullcontext(None) if direct else _record_artifact_directory(task, create=True) as target:
            if not installed_before:
                os.rename(tree, dest if direct else dest.name, dst_dir_fd=target)
            if installed_before or self._retained(record):
                # A collector may have died after rename. Recheck the installed bytes without refetching.
                shutil.rmtree(staged, ignore_errors=True)  # drop staging links before the single-link check
                installed = _staged_files(dest, total, artifacts=True)
                if installed.keys() != set(paths) or any(
                    len(installed[path]) != entry["size"] or _sha256(installed[path]) != entry["sha256"]
                    for path, entry in zip(paths, entries, strict=True)
                ):
                    raise PlacementError("placement_artifact_tree_changed")
            if target is None:
                _fsync_dir(self.result_root)
            else:
                os.fsync(target)
        outcome["path"] = str(dest.relative_to(self.result_root))
        return outcome

    @staticmethod
    def _link_artifacts(tree: Path, staged: Path, paths: list[str], files: Mapping[str, Any]) -> None:
        """Rebuild the worker's tree from its verified blobs."""
        tree.mkdir(mode=0o700)
        directories = {tree}
        for index, path in enumerate(paths):
            name = f"artifact-{index}"
            source = staged / name
            if not stat.S_ISREG(source.lstat().st_mode):
                raise PlacementError("placement_import_changed")
            _verify_file(source, files[name])
            target = tree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            directories.update(parent for parent in target.parents if parent.is_relative_to(tree))
            os.link(source, target, follow_symlinks=False)
        # Batch creation before syncing, so a thousand files can share a journal commit.
        for index in range(len(paths)):
            with (staged / f"artifact-{index}").open("rb") as stream:
                os.fsync(stream.fileno())
        for directory in directories:
            _fsync_dir(directory)
        _fsync_dir(staged)

    def _promote_artifacts(self, record: dict[str, Any]) -> None:
        """One atomic rename after the durable claim. Recovery may find that same tree already installed."""
        if not (tree := record.get("artifact_tree")):
            return
        staged = self.import_root / str(record["commit"]["launch"]) / tree["name"]
        dest = self.result_root / f"{record['task_id']}.artifacts"
        installed = os.path.lexists(dest)
        info = (dest if installed else staged).lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_ino != tree["inode"]:
            raise PlacementError("placement_artifact_tree_changed")
        if not installed:
            staged.rename(dest)
        _fsync_dir(self.result_root)
        _fsync_dir(staged.parent)
        record["artifacts"] = {"state": "promoted", "count": tree["count"], "bytes": tree["bytes"],
                               "manifest_sha256": tree["manifest_sha256"]}

    def _promote(self, record: dict[str, Any], staged: Path, delivery: Mapping[str, str] | None) -> str | None:
        """Install the claimed result and settle locally unless a publication is outstanding."""
        self._promote_artifacts(record)
        result = record["result"]
        if result is not None:
            _install(staged / result["source"], Path(result["path"]), self.result_root)
            result["state"] = "promoted"
        if record["commit"].get("no_changes"):
            return self._close(record, "no_deliverable", "placement_commits_missing", commit_owner=True)
        if delivery is None:
            return self._close(record, "done", None, commit_owner=True)
        return None  # ``_locked`` writes the promotion before ``_publish``

    def _verified_delivery(self, record: Mapping[str, Any], launch: Mapping[str, Any],
                           staged: Path) -> dict[str, str] | None:
        if DELIVERY_BLOB not in launch["files"]:
            return None
        data = _verify_file(staged / DELIVERY_BLOB, launch["files"][DELIVERY_BLOB])
        return validate_final_delivery(_load_json(data, "delivery_invalid"), key=self.delivery_key(record),
                                       sender=record["sender"], recipient=record["recipient"])

    def _publish(self, delivery: Mapping[str, str]) -> str:
        """The run's one publication. Its outcome is recorded first, then ``_close`` settles the run; an error
        that proves nothing about Fleet leaves the publication ``unknown`` and is never re-sent."""
        assert self.publisher is not None  # commit refuses a delivery without a publisher before the claim
        try:
            message_id = self.publisher.publish(delivery["key"], delivery["channel"], delivery["sender"],
                                                delivery["recipient"], delivery["body"])
        except PublishRefused as exc:
            with self._locked() as record:
                record["final_delivery"] = {**record["final_delivery"], "state": "refused", "code": exc.code}
                return self._close(record, "failed", f"placement_publish_refused:{exc.code}", commit_owner=True)
        except Exception:
            with self._locked() as record:
                record["final_delivery"] = {**record["final_delivery"], "state": "unknown", "reason": "publish_error"}
                self._close(record, "failed", "placement_publish_unknown", commit_owner=True)
            raise
        with self._locked() as record:
            record["final_delivery"] = {**record["final_delivery"], "state": "published", "message_id": message_id}
            return self._close(record, "done", None, commit_owner=True)

    def recover_after_supervisor_death(self) -> str:
        """Called only once the supervisor's death is proven. Never re-sends: an open publication is ``unknown``.

        A committed run finishes promoting its verified result (the claim already made it final); an uncommitted
        one is ``cancelled`` when marked, else ``crashed`` with its delivery abandoned. A launch the dead supervisor
        left at ``starting`` is fenced and recorded first (``recover_starting``), outside the lock.
        """
        self.recover_starting()
        with self._locked() as record:
            landing = record.get("landing")
            if (record["committed"] and record["status"] not in TERMINAL and isinstance(landing, dict)
                    and landing.get("state") != "landed"):
                # The supervisor died while landing a write run's commits: whether they reached the remote is unknown.
                # Nothing is promoted or published and the remote is left as it is.
                record["landing"] = {**landing, "state": "unknown"}
                delivery = record["final_delivery"]
                if isinstance(delivery, dict) and delivery.get("state") == "publishing":
                    record["final_delivery"] = {**delivery, "state": "abandoned", "reason": "crashed"}
                return self._close(record, "crashed", "placement_landing_unknown", commit_owner=True)
            if record["committed"] and record["status"] not in TERMINAL:
                self._promote_artifacts(record)
                result = record["result"]
                if isinstance(result, dict) and result.get("state") == "promoting":
                    entry = result if "source" in result else record["launches"][str(result["launch"])]["files"]["final"]
                    dest = Path(result["path"])
                    try:
                        _verify_file(dest, entry)  # the crash came after the rename: the bytes are visible
                        _mkdir_durable(dest.parent, self.result_root)  # its directories survive a power loss,
                        _fsync_dir(dest.parent)  # and so does the renamed entry itself
                    except PlacementError:
                        source = self.import_root / str(result["launch"]) / result.get("source", "final")
                        _verify_file(source, entry)
                        _install(source, dest, self.result_root)
                    result["state"] = "promoted"
                delivery = record["final_delivery"]
                if isinstance(delivery, dict) and delivery.get("state") == "publishing":
                    record["final_delivery"] = {**delivery, "state": "unknown", "reason": "crashed"}
            return self._close(record, "crashed", None, commit_owner=True)

    @staticmethod
    def delivery_key(record: Mapping[str, Any]) -> str:
        return f"dispatch-final:{record['task_id']}:{record['nonce']}"

    # -- import

    def import_launch(self, n: int) -> int:
        """Fetch, verify and stage launch ``n``'s sealed files privately; returns the sealed exit status.

        The durable cancel mark is read before every chunk request and retry, and again under the lock at the end;
        reading it raises ``placement_cancelled``, which the child's one exit settles through ``_close`` (the staging
        goes there). A concurrent ``_close`` may remove the staging under a running transfer: that filesystem error
        is the typed ``placement_import_io``, settled the same way.

        Runs as its own phase with its own budget (``import_seconds``): a slow transfer never counts against the
        provider's deadline. Files land in ``<n>.partial`` and become the immutable ``<n>`` only after the receipt
        and the deferred delivery pass; the result is not installed until ``commit``.
        """
        verified = self.import_root / str(n)
        staged = self.import_root / f"{n}.partial"
        try:
            with self._locked() as record:
                # Staging is created under the lock ``_close`` removes it under, so it never outlives a settle.
                if _over(record):
                    raise _RunOver
                launch = record["launches"][str(n)]
                if launch["state"] == "imported":
                    return int(launch["exit_status"])
                shutil.rmtree(verified, ignore_errors=True)  # never marked imported, so never verified
                _mkdir_durable(staged, self.path.parent)
            return self._import(record, launch, n, staged, verified, self.clock.now() + self.settings.import_seconds)
        except OSError as exc:
            raise PlacementError("placement_import_io", type(exc).__name__) from exc

    def imported_output(self, n: int, name: str) -> bytes | None:
        if name not in (*PARSER_INPUTS, COMMITS_BLOB, SOURCES_BLOB):
            raise ValueError(f"not a provider output: {name}")
        launch = self.read()["launches"][str(n)]
        if launch["state"] != "imported":
            raise PlacementError("placement_not_imported")
        entry = launch["files"].get(name)
        return _verify_file(self.import_root / str(n) / name, entry) if entry is not None else None

    def _import(self, record: Mapping[str, Any], launch: Mapping[str, Any], n: int, staged: Path, verified: Path,
                deadline: float) -> int:
        h = record["h"]
        self._first_import_loss = True
        seal_bytes = self._get_all(h, n, "seal", None, self.settings.seal_max_bytes, deadline)
        seal = _load_json(seal_bytes, "seal_invalid")
        if not isinstance(seal, dict):
            raise PlacementImportRefused("seal_invalid")
        if seal.get("launch_digest") != launch["launch_digest"]:
            raise PlacementImportRefused("seal_launch_mismatch")
        if seal.get("invocation_id") != launch["invocation_id"]:
            raise PlacementImportRefused("seal_invocation_mismatch")
        files = seal.get("files")
        if not isinstance(files, dict):
            raise PlacementImportRefused("seal_invalid", "no file list")
        # A read-only run is trusted through its write-boundary receipt. A write run has no boundary (it runs as
        # main runs a write worker), so it lists no receipt; main checks its commits itself before landing them.
        bounded = record["mode"] == "read-only"
        if bounded and RECEIPT_BLOB not in files:
            # No boundary ran: the peer's exec ended first and wrote why to its sealed stderr (#2325).
            tail = self._no_receipt_stderr(h, n, files.get("stderr"), deadline, staged)
            raise PlacementImportRefused("seal_invalid", stderr_tail=tail)
        if not bounded and RECEIPT_BLOB in files:
            raise PlacementImportRefused("seal_invalid", "a write run lists a receipt")
        if len(files) > self.settings.max_result_files:
            raise PlacementImportRefused("too_many_files")
        total = 0
        for name, entry in files.items():
            if (not isinstance(name, str) or not _BLOB.fullmatch(name) or name.endswith(".part")
                    or name == "task.json" or not isinstance(entry, dict)
                    or isinstance(entry.get("size"), bool) or not isinstance(entry.get("size"), int)
                    or entry["size"] < 0
                    or not isinstance(entry.get("sha256"), str) or not _SHA256.fullmatch(entry["sha256"])):
                raise PlacementImportRefused("seal_invalid", repr(name))
            if name in (*PARSER_INPUTS, SOURCES_BLOB) and entry["size"] > self.settings.parser_input_bytes:
                raise PlacementImportRefused("parser_input_too_large", name)
            if name == ARTIFACT_MANIFEST and entry["size"] > self.settings.artifact_manifest_bytes:
                raise PlacementImportRefused("control_doc_too_large", name)
            if (name in (RECEIPT_BLOB, DELIVERY_BLOB, AUDIT_BLOB, SESSION_BLOB, TEST_ARTIFACTS_BLOB)
                    and entry["size"] > self.settings.control_doc_bytes):
                raise PlacementImportRefused("control_doc_too_large", name)
            if not name.startswith("artifact-") or name == ARTIFACT_MANIFEST:
                total += entry["size"]
        # Main's own budget, checked before the first blob byte is written.
        if total > self.settings.import_budget_bytes:
            raise PlacementImportRefused("import_budget", f"{total} > {self.settings.import_budget_bytes}")
        if shutil.disk_usage(staged).free - total < self.settings.import_free_floor_bytes:
            raise PlacementImportRefused("import_disk_floor")
        exit_status = seal.get("exit_status")
        if isinstance(exit_status, bool) or not isinstance(exit_status, int):
            raise PlacementImportRefused("seal_invalid", "exit_status")
        memory = _parse_seal_memory(seal)
        tasks = seal.get("tasks")  # absent or null: an older peer, or a cgroup that could not be read
        if tasks is not None and not (isinstance(tasks, dict) and set(tasks) == {"limit", "peak", "refused"} and all(
                value is None or _number(value, integer=True) for value in tasks.values())):
            raise PlacementImportRefused("seal_invalid", "tasks")
        for name, entry in sorted(files.items()):
            if name.startswith("artifact-") and name != ARTIFACT_MANIFEST:
                continue  # the verified manifest binds them, settlement fetches them after the verdict
            self._get_all(h, n, name, entry, entry["size"], deadline, staged=staged)
        capture = (_load_json((staged / AUDIT_BLOB).read_bytes(), "change_audit_invalid")
                   if AUDIT_BLOB in files else None)
        session_doc = None
        if SESSION_BLOB in files:
            from lu_machinery.dispatcher import session_retention

            raw_session = _load_json((staged / SESSION_BLOB).read_bytes(), "session_invalid")
            session_doc = session_retention.validate_session_record(raw_session)
        tests = (_test_counts(_load_json((staged / TEST_ARTIFACTS_BLOB).read_bytes(), "artifacts_invalid"))
                 if TEST_ARTIFACTS_BLOB in files else None)
        boundary = self._verify_receipt(record, launch, staged) if bounded else None
        _artifact_paths(files, staged, bounded=bounded)
        if DELIVERY_BLOB in files:
            validate_final_delivery(_load_json((staged / DELIVERY_BLOB).read_bytes(), "delivery_invalid"),
                                    key=self.delivery_key(record), sender=record["sender"],
                                    recipient=record["recipient"])
        with self._locked() as current:
            if _over(current):
                raise _RunOver  # never verified or marked imported; the child's exit settles and discards
            os.replace(staged, verified)
            _fsync_dir(self.import_root)
            current["launches"][str(n)].update(
                state="imported", exit_status=exit_status, boundary=boundary, memory=memory, tasks=tasks,
                change_capture=capture,
                **({"test_artifacts": tests} if tests else {}),
                **({"session": session_doc} if session_doc is not None else {}),
                files={name: {"size": entry["size"], "sha256": entry["sha256"]}
                       for name, entry in files.items()
                       if name in (*PARSER_INPUTS, DELIVERY_BLOB, COMMITS_BLOB, SOURCES_BLOB)
                       or name.startswith("artifact-")})
        return exit_status

    def _verify_receipt(self, record: Mapping[str, Any], launch: Mapping[str, Any], staged: Path) -> object:
        """The fetched read-only receipt, checked before anything is parsed, corrected or continued; its identity
        is read here, before the broker's verifier compacts anything it lists. Returns the verified boundary."""
        bound = _load_json((staged / RECEIPT_BLOB).read_bytes(), "receipt")
        if (not isinstance(bound, dict) or bound.get("schema") != write_boundary.SCHEMA
                or bound.get("task_id") != record["task_id"] or bound.get("mode") != record["mode"]):
            raise PlacementImportRefused("receipt", "the receipt names another run or mode")
        if bound.get("launch_id") != launch["launch_id"]:
            raise PlacementImportRefused("receipt", "the receipt names another launch")
        imported = bound.get("import")
        if isinstance(imported, dict) and "paths" in imported:
            # Only a write run drafts files; the verifier would write this list to disk before refusing it.
            raise PlacementImportRefused("receipt", "a read-only receipt lists draft paths")
        task_file = staged / "task.json"
        receipt_path = write_boundary.receipt_file(task_file)
        os.replace(staged / RECEIPT_BLOB, receipt_path)
        # The pre-check above already bounded the receipt's depth, so the verifier never meets a deep document.
        boundary, refusal = write_boundary.verify(task_file, record["task_id"], record["mode"])
        if refusal is not None:
            # The boundary's refusal goes into the record, as a local run records it (worker's verify step), so a
            # placed failure says why. The staging that holds the receipt is removed when the run settles (#2325).
            raise PlacementImportRefused(f"receipt: {_record_text(refusal)}")
        if "agy_account" in record:
            for key in ("agy_account", "inputs"):
                if bound.get(key) != record[key]:
                    raise PlacementImportRefused("receipt", f"AGY {key} mismatch")
                boundary[key] = record[key]
        os.replace(receipt_path, staged / RECEIPT_BLOB)
        return boundary

    def _no_receipt_stderr(self, h: str, n: int, entry: object, deadline: float, staged: Path) -> str:
        """The last line of a sealed ``stderr`` when the seal lists one within the control-document
        limit, the import budget and the disk reserve. The bytes are checked against the seal's digest; a fetch that
        fails keeps the bare code."""
        if (not isinstance(entry, dict) or type(entry.get("size")) is not int
                or not 0 < entry["size"] <= min(self.settings.control_doc_bytes, self.settings.import_budget_bytes)
                or not isinstance(entry.get("sha256"), str) or not _SHA256.fullmatch(entry["sha256"])
                # Main's own budget and disk reserve hold for this file as for any import (PR 2370 F1).
                or shutil.disk_usage(staged).free - entry["size"] < self.settings.import_free_floor_bytes):
            return ""
        try:
            data = self._get_all(h, n, "stderr", entry, entry["size"], deadline, staged=staged)
        except PlacementImportRefused:
            return ""
        return stderr_tail(data.decode("utf-8", "replace"), last_line=True)

    def _get_all(self, h: str, n: int, name: str, entry: Mapping[str, Any] | None, limit: int, deadline: float,
                 *, staged: Path | None = None, settled: bool = False) -> bytes:
        """Fetch one blob in chunks; ``.part`` keeps progress so a cut transfer resumes where it stopped.
        ``settled``: the run may be over (``collect_artifacts``), and a lost reply is the caller's to repeat.

        Each request carries what is left of the transfer budget, and a reply that arrives after it is refused
        rather than accepted.
        """
        part = staged / f"{name}.part" if staged is not None else None
        if part is not None:
            os.close(os.open(part, os.O_CREAT | os.O_WRONLY, 0o600))
        data = bytearray(part.read_bytes() if part is not None else b"")
        while True:
            if not settled and _over(self.read()):
                raise _RunOver
            remaining = deadline - self.clock.now()
            if remaining <= 0:
                raise PlacementImportRefused("import_deadline", name)
            try:
                if settled and name.startswith("artifact-"):
                    self.copy_connections += 1
                chunk = self.hands.get(h, n, name, len(data), self.settings.chunk_bytes, timeout=remaining)
            except HandsRefused as exc:
                if name == "seal" and exc.code == "absent":
                    raise PlacementImportRefused("seal_missing") from None
                raise PlacementImportRefused(f"get_{exc.code}", name) from None
            except (HandsReplyLost, HandsUnreachable):
                if settled:
                    raise
                delay = self.settings.retry_interval_s
                if self._first_import_loss:
                    self._first_import_loss = False
                    delay = min(delay, 1.0)
                self.clock.sleep(min(delay, max(0.0, deadline - self.clock.now())))
                continue
            if self.clock.now() > deadline:
                raise PlacementImportRefused("import_deadline", name)
            if not isinstance(chunk, bytes) or len(chunk) > self.settings.chunk_bytes:
                raise PlacementImportRefused("get_invalid", name)
            if len(data) + len(chunk) > limit:
                raise PlacementImportRefused("oversize", name)
            data += chunk
            if part is not None and chunk:
                with open(part, "ab", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
                    stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
            if not chunk or (entry is not None and len(data) >= entry["size"]):
                break
        if entry is not None:
            if len(data) != entry["size"] or _sha256(bytes(data)) != entry["sha256"]:
                if part is not None:
                    part.unlink(missing_ok=True)
                raise PlacementImportRefused("digest_mismatch", name)
            if staged is None:  # verify a sealed manifest in memory
                return bytes(data)
            assert part is not None and staged is not None
            os.replace(part, staged / name)
            _fsync_dir(staged)
        return bytes(data)


_SEAL_MEMORY_KEYS = frozenset({"oom_kill", "memory_peak_bytes", "memory_max_bytes"})


def _parse_seal_memory(seal: Mapping[str, Any]) -> dict[str, int | None] | str:
    """Parse optional cgroup memory evidence from a peer settlement seal (#2960).

    An older peer seal without a ``memory`` field remains valid and imports as ``"unknown"``.
    """
    if "memory" not in seal:
        return "unknown"
    raw = seal["memory"]
    if not isinstance(raw, dict) or not (set(raw) <= _SEAL_MEMORY_KEYS):
        raise PlacementImportRefused("seal_invalid", "memory")
    parsed: dict[str, int | None] = {}
    for key in ("oom_kill", "memory_peak_bytes", "memory_max_bytes"):
        val = raw.get(key)
        if val is None:
            parsed[key] = None
        elif _number(val, integer=True):
            parsed[key] = int(val)
        else:
            raise PlacementImportRefused("seal_invalid", f"memory.{key}")
    return parsed


class _RunOver(PlacementError):
    """The transfer read a cancel mark or a settled record: it stops, and the child's exit settles the run."""

    def __init__(self) -> None:
        super().__init__("placement_run_over")


def _over(record: Mapping[str, Any]) -> bool:
    """No import may start, continue or finish: the run is settled, committed or carries an accepted cancel."""
    return record["status"] in TERMINAL or record["committed"] or record["client_cancel_nonce"] is not None


def _verify_file(path: Path, entry: Mapping[str, Any]) -> bytes:
    """The verified import's bytes, re-checked against the sealed digest the record holds."""
    try:
        data = path.read_bytes()
    except OSError:
        raise PlacementError("placement_import_changed", path.name) from None
    if len(data) != entry["size"] or _sha256(data) != entry["sha256"]:
        raise PlacementError("placement_import_changed", path.name)
    return data


def _install(source: Path, dest: Path, root: Path) -> None:
    _mkdir_durable(dest.parent, root)
    staged = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    shutil.copyfile(source, staged)
    with open(staged, "rb+") as stream:
        os.fsync(stream.fileno())
    os.replace(staged, dest)
    _fsync_dir(dest.parent)


def _check_reply_valid(reply: object) -> bool:
    """A ``check`` reply main can act on: the right types all the way down."""
    if not isinstance(reply, CheckReply) or not isinstance(reply.fence, bool) or not isinstance(
            reply.launches, Mapping):
        return False
    return all(isinstance(n, int) and not isinstance(n, bool) and _launch_state_valid(state)
               for n, state in reply.launches.items())


def _launch_state_valid(state: object) -> bool:
    return (isinstance(state, LaunchState) and isinstance(state.loaded, bool)
            and isinstance(state.cgroup_present, bool) and state.gate in (None, "passed", "refused")
            and isinstance(state.seal_present, bool))


class RemoteChild:
    """The supervisor's child handle for a placed launch (``subprocess.Popen``'s wait/poll/terminate shape).

    ``wait`` raises ``TimeoutExpired`` until the unit is collected, its cgroup is gone and its seal is present,
    then runs the import before returning, so no exit status exists before the verified files do. Every way the wait
    ends other than an import or an unmarked fenced stop is one ``PlacementError`` handled in ``_exit``, which settles
    the record through ``_close``: a cancelled run ends ``-15``, any other run raises the typed failure.
    """

    pid: int | None = None

    def __init__(self, run: PlacementRun, n: int) -> None:
        self.run = run
        self.n = n
        self.returncode: int | None = None
        self.stopped = False
        self._stop_unproven: str | None = None
        self._unreachable_since: float | None = None
        self._stop_since: float | None = None  # when this child stopped the unit or first read the cancel mark
        self._next_wait_check = run.clock.now()
        self._watch: LaunchWatch | None = None
        self.on_output_sample: Callable[[int, str, str | None], None] | None = None

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        try:
            return self._poll()
        except PlacementError as exc:
            self._cancel_watch()
            return self._exit(exc)

    def _exit(self, exc: PlacementError) -> int:
        """The child's one terminal exit: the locked ``_close`` decides (an accepted cancel wins)."""
        if self.run.fail(exc.code) == "cancelled":
            self.returncode = -15
            return self.returncode
        raise exc

    def _poll(self) -> int | None:
        if self._stop_unproven is not None:
            # A stop this child sent was refused or unanswered: no later reply can prove the unit ended on our word.
            raise PlacementError(self._stop_unproven)
        record = self.run.read()
        if record["status"] in TERMINAL:
            # Settled elsewhere (an accepted cancel whose stop is unproven): no later reply changes the outcome.
            raise PlacementError("placement_settled")
        watch = self._watch
        if (watch is not None and self._stop_since is None and self._unreachable_since is None
                and record["client_cancel_nonce"] is None and not watch.cancel.is_set() and not watch.wake.is_set()):
            observed = watch.observation
            age_limit = min(watch.fresh_for_s, self.run.settings.retry_interval_s)
            if observed is not None and 0 <= self.run.clock.now() - observed[0] < age_limit:
                watch.observation = None  # one observation can defer at most one check
                if self.on_output_sample and observed[1] is not None:
                    self.on_output_sample(self.n, *observed[1])
                return None
        try:
            reply = self.run.hands.check(record["h"])
        except HandsRefused as exc:
            # The server answered without proving the launch's state: end typed and keep new work off it.
            self.run._quarantine("remote_refused")
            raise PlacementError(f"placement_check_refused:{exc.code}") from None
        except (HandsUnreachable, HandsReplyLost):
            now = self.run.clock.now()
            self._unreachable_since = self._unreachable_since if self._unreachable_since is not None else now
            if now - self._unreachable_since > self.run.settings.unreachable_grace_s or self._stop_overdue():
                self.run._quarantine()
                raise PlacementError("placement_unreachable") from None
            return None
        self._unreachable_since = None
        if not _check_reply_valid(reply):
            self.run._quarantine("check_invalid")  # the same evidence reconciliation treats as invalid
            raise PlacementImportRefused("check_invalid")
        state = reply.launches.get(self.n)
        if state is None:
            # The server no longer knows a started launch: no evidence can ever arrive, so end typed.
            raise PlacementImportRefused("launch_missing")
        marked = self.run.cancel_marked()  # read after the reply: a cancel that landed meanwhile counts
        if self.on_output_sample and (sample := reply.output.get(self.n)):
            live = (state.loaded and state.cgroup_present and state.gate == "passed" and not state.seal_present
                    and not marked and not reply.fence and self._stop_since is None)
            self.on_output_sample(self.n, sample[0], sample[1] if live else None)
        if not state.quiet:
            if marked:
                self._stopping()
            if self._stop_overdue():
                # A stop was answered but the unit stays loaded (a held cgroup): end the wait typed, keep the charge
                # for reconciliation, and keep new work off a server whose unit outlived its stop.
                self.run._quarantine("stop_unconfirmed")
                raise PlacementError("placement_stop_unconfirmed")
            if (self._stop_since is None and state.cgroup_present
                    and (self._watch is None or self._watch.expired.is_set())):
                shared = getattr(self.run.hands, "watch_shared", None)
                legacy = getattr(self.run.hands, "watch", None)
                if shared is not None:
                    self._watch = shared(record["h"], self.n, self.run.path.parent)
                elif legacy is not None:
                    self._watch = legacy(record["h"], self.n)
            elif self._watch is not None and self._watch.cancel.is_set():
                # An in-flight frame can predate start. Retry on the next scheduled check.
                self._watch = None
            return None
        self._cancel_watch()
        # A quiet launch of a cancelled or settled run ends through ``_close`` below: the fenced-stop exit and the
        # import both read ``_over`` under the lock before they record anything.
        if self.stopped:
            # A fenced stop ends this launch, not the run: commit settles it (nothing was imported). The proven quiet
            # is recorded under the lock, so a later cancel finds every launch quiet and settles at once; a cancel
            # or settle that landed first ends this exit through ``_close`` instead.
            with self.run._locked() as current:
                if _over(current):
                    raise _RunOver
                current["launches"][str(self.n)]["state"] = "stopped"
            self.returncode = -15
            return self.returncode
        if state.gate != "passed":
            # The gate is the launch's authorization; a quiet launch without a passed gate never ran on our word.
            raise PlacementImportRefused("gate_not_passed")
        if not state.seal_present:
            raise PlacementImportRefused("seal_missing")
        self.returncode = self.run.import_launch(self.n)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        clock = self.run.clock
        end = None if timeout is None else clock.now() + timeout
        while True:
            if self.returncode is not None:
                return self.returncode
            if self._stop_since is None and self.run.cancel_marked():
                self._stopping()
            now = clock.now()
            due = self._next_wait_check
            until = due if end is None else min(due, end)
            if due > now:
                delay = max(0.0, until - now)
                if self._watch is not None and self._stop_since is None:
                    if self._watch.wake.wait(delay):
                        # Even a stale hint gets at most one extra check. Never trust it as an exit.
                        self._watch.observation = None
                        self._watch.wake.clear()
                        self._next_wait_check = clock.now()
                        continue
                elif delay:
                    clock.sleep(delay)
            if end is not None and due > end:
                # Only the exception is built (the watchdog's wait contract); no process is spawned.
                unit = unit_name(self.run.read()["h"], self.n)
                raise TimeoutExpired(unit, timeout or 0.0)  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            code = self.poll()
            if code is not None:
                return code
            interval = self.run.settings.retry_interval_s
            if self._stop_since is not None:
                interval = min(interval, self.run.settings.stop_check_interval_s)
            self._next_wait_check = clock.now() + interval

    def _cancel_watch(self) -> None:
        if self._watch is not None:
            self._watch.cancel.set()

    def _stopping(self) -> None:
        """Start the stop deadline once: at this child's own stop, or the first time it reads the cancel mark.
        The next check is then due at once, not one ``retry_interval_s`` after the last."""
        if self._stop_since is None:
            self._stop_since = self._next_wait_check = self.run.clock.now()
            self._cancel_watch()

    def _stop_overdue(self) -> bool:
        """Quiet must follow a stop within ``unreachable_grace_s``; the deadline spans every ``wait`` call."""
        return (self._stop_since is not None
                and self.run.clock.now() - self._stop_since > self.run.settings.unreachable_grace_s)

    def terminate(self) -> None:
        """Fenced stop by unit name; never a local PID. An unproven stop quarantines the server; ``wait`` decides."""
        self.stopped = True
        self._stopping()
        self._stop(linger=False)

    kill = terminate

    def end_lingering(self) -> None:
        """The provider delivered and lingers: stop without a fence, then import through ``wait`` as usual."""
        self._stopping()
        self._stop(linger=True)

    def _stop(self, *, linger: bool) -> None:
        try:
            self.run.hands.stop(self.run.read()["h"], linger=linger)
        except (HandsUnreachable, HandsReplyLost):
            self.run._quarantine()
            self._stop_unproven = "placement_stop_unproven"
        except HandsRefused:
            self.run._quarantine("remote_refused")
            self._stop_unproven = "placement_stop_refused"
        finally:
            # A concurrent wait can be blocked on the watch. Waking it before stop would race the
            # request and could schedule a whole extra stop interval against a still-live unit.
            if self._watch is not None:
                self._watch.wake.set()


# ---------------------------------------------------------------------------------------------- reconciler


@dataclass
class ReconcileReport:
    released: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    strays: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    quarantined: list[str] = field(default_factory=list)


class _ReplyInvalid(Exception):
    """A ``list`` or ``check`` reply main cannot act on: never read as absence, quiet or a clean pass."""

    def __init__(self, verb: str) -> None:
        super().__init__(verb)
        self.verb = verb


_H = re.compile(r"[0-9a-f]{24}")


def _inventory(hands: Hands) -> Mapping[str, Inventory]:
    """``hands.list()`` with every row's shape and identity checked before any lookup, absence test or cleanup
    reads it: each row's task and nonce must hash to its key, or the whole reply is unusable."""
    reply = hands.list()
    if not isinstance(reply, Mapping):
        raise _ReplyInvalid("list")
    for h, row in reply.items():
        if (not isinstance(h, str) or not _H.fullmatch(h) or not isinstance(row, Inventory)
                or not isinstance(row.units, tuple)
                or not all(isinstance(n, int) and not isinstance(n, bool) for n in row.units)
                or not isinstance(row.run_dir, bool) or not isinstance(row.fence, bool)
                or _inventory_identity(h, row) is None):
            raise _ReplyInvalid("list")
    return reply


def _quiesce(hands: Hands, h: str) -> bool:
    """Fenced stop (so a delayed start or prepare meets the fence), then check. True only when proven quiet."""
    hands.stop(h)
    reply = hands.check(h)
    if not _check_reply_valid(reply):
        raise _ReplyInvalid("check")
    return all(state.quiet for state in reply.launches.values())


def _journal_kept(index: ChargeIndex, path: Path, charge: Charge, record: dict[str, Any],
                  config: PlacementConfiguration, *, restored: bool = False) -> None:
    reason = record["artifacts"].get("error") or record.get("recovery_bundle", {}).get("error")
    delay = config.settings.retry_interval_s
    now = time.time()
    _write_json(path, dict(task=charge.task_id, nonce=charge.nonce, h=charge.h, reason=reason, since=now,
                           launch=record["current_launch"], artifacts=record["artifacts"]["state"],
                           due=now if restored else now + delay, delay=delay, budget=config.settings.import_seconds,
                           release=config.wheel_sha256), root=index.durable_root, exclusive=True)


def _retain(index: ChargeIndex, hands: Hands, charge: Charge) -> None:
    """Journal before the rename. A lost reply leaves the charge, so only retain can repeat."""
    server, task, nonce = charge.server, charge.task_id, charge.nonce
    path = index._path(server, task, nonce).with_suffix(".kept")
    with task_state_lock(path):
        if not index.lookup(server, task, nonce):
            return
        if not path.exists():
            record = _read_json(PlacementRun.record_path(index.durable_root, task, nonce))
            _journal_kept(index, path, charge, record, PlacementConfiguration.load())
    hands.release(charge.h, keep=True)
    _measure_kept(index, hands, path, charge.h)


def _measure_kept(index: ChargeIndex, hands: Hands, path: Path, h: str) -> None:
    with suppress(HandsRefused, HandsReplyLost, HandsUnreachable, FileNotFoundError):
        size = hands.get(h, 1, "kept-size", 0, 32, timeout=_read_json(path)["budget"])
        if size.isdigit() and len(size) < 32:
            with task_state_lock(path):
                _write_json(path, {**_read_json(path), "bytes": int(size)}, root=index.durable_root)


def _recovery_saved(tasks: Path, task: str, nonce: str, bundle: dict[str, Any] | None) -> bool:
    if bundle is None or bundle.get("state") == "none":
        return True
    if bundle.get("state") != "promoted":
        return False
    with _record_artifact_directory(tasks / f"{task}.json", create=False) as target:
        fd = safe_open_below(target, f"placed-{nonce}.bundle", os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            return bool(os.fstat(fd).st_size == bundle["size"]
                        and hashlib.file_digest(stream, "sha256").hexdigest() == bundle["sha256"])


def _kept_record(index: ChargeIndex, charge: Charge, launch: int) -> dict[str, Any]:
    path = PlacementRun.record_path(index.durable_root, charge.task_id, charge.nonce)
    try:
        record = _read_placement_record(path)
    except FileNotFoundError:
        raise PlacementError("placement_record_missing") from None
    except ValueError:
        raise PlacementError("placement_record_invalid") from None
    if ((record.get("server"), record.get("task_id"), record.get("nonce"), record.get("h"))
            != (charge.server, charge.task_id, charge.nonce, charge.h)
            or type(launch) is not int or launch <= 0 or type(record.get("current_launch")) is not int
            or record["current_launch"] != launch
            or not isinstance(record.get("artifacts"), dict)
            or record["artifacts"].get("state") not in ("kept", "none", "promoted")
            or not isinstance(record.get("recovery_bundle", {}), dict)):
        raise PlacementError("placement_record_invalid")
    return record


_RELEASE_LIMITS = {"placement_import_refused:get_placement_" + rule for rule in (
    "artifacts_invalid_file_count", "artifacts_invalid_directory_count", "artifacts_invalid_byte_budget", "recovery_too_large")}


def _retry_copy(index: ChargeIndex, hands: Hands, charge: Charge, row: dict[str, Any],
                collect: Callable[[Charge], bool]) -> tuple[str, bool] | None:
    """Return the latest refusal and whether it ends automatic attempts. Only a confirmed release returns None."""
    record = _kept_record(index, charge, row["launch"])
    artifacts = record["artifacts"]
    recovery = record.get("recovery_bundle", {})
    if (artifacts.get("omitted") or artifacts.get("deferred")) and not recovery.get("error"):
        # An explicit fetch can replace a deferred receipt. Never re-fetch omissions.
        return artifacts["error"], bool(artifacts.get("omitted") and not artifacts.get("deferred"))
    copied = collect(charge)
    # A missing sidecar can mean "never launched" to normal settlement. Require positive proof here,
    # including after a crash between promotion and release.
    proof = _kept_record(index, charge, row["launch"])
    result = proof["artifacts"]
    bundle = proof.get("recovery_bundle")
    if not copied:
        final = {
            "placement_recovery_unbundled_files", "placement_artifact_tree_changed",
            "placement_import_refused:get_not_listed", "placement_import_refused:get_identity_mismatch",
            "placement_import_refused:get_sealed_file_missing", "placement_import_refused:get_released",
        }
        if result.get("omitted") and not result.get("deferred"):
            final.add(result["error"])
        # The attempts end only when both parts have ended, so the error most likely to pass comes first.
        pausing = _RELEASE_LIMITS | {"placement_import_refused:digest_mismatch"}
        error = min((error for error in (result.get("error"), (bundle or {}).get("error")) if error),
                    key=lambda error: (error in final, error in pausing), default="placement_copy_incomplete")
        return error, error in final
    expected = "none" if row["artifacts"] == "none" else "promoted"
    if row["artifacts"] == "kept" and result.get("state") == "none" and "test_artifacts" in result:
        # A newer exporter can prove that the *entire* previously refused tree was disposable test folders.
        _test_counts(result["test_artifacts"])
        expected = "none"
    if (result["state"] != expected or result.get("omitted") or result.get("deferred")
            or proof.get("recovery_checked") is not True
            or not _recovery_saved(index.durable_root.parent, charge.task_id, charge.nonce, bundle)):
        return "placement_copy_unverified", True
    hands.release(charge.h)
    return None


def _retry_kept(index: ChargeIndex, hands: Hands, collect: Callable[[Charge], bool]) -> None:
    config = None
    for path in (index.root / hands.server).glob("*.kept"):
        try:
            if config is None:
                config = PlacementConfiguration.load()
            with task_state_lock(path):
                row = _read_placement_record(path)
                task, nonce, h = row["task"], row["nonce"], row["h"]
                now = time.time()
                upgraded = config.wheel_sha256 and config.wheel_sha256 != row.get("release")
                if (row.get("stopped") or (not upgraded and (row.get("waiting_for_release") or now < row["due"]))
                        or row["artifacts"] not in ("none", "promoted", "kept")
                        or index.lookup(hands.server, task, nonce)
                        or path != index._path(hands.server, task, nonce).with_suffix(".kept")
                        or h != run_hash(task, nonce)):
                    continue
                delay = min(config.settings.retry_interval_s if upgraded else row["delay"] * 2, row["budget"])
                claimed = dict(row, due=now + delay, delay=delay, release=config.wheel_sha256, attempted=now,
                               waiting_for_release=False)
                _write_json(path, claimed, root=index.durable_root)
            charge = Charge(hands.server, task, nonce, h, 0, "")
            try:
                if "bytes" not in row:
                    _measure_kept(index, hands, path, h)
                failure = _retry_copy(index, hands, charge, row, collect)
            except CopyPending:
                failure = ("", False)  # a busy lock consumes no attempt
            except PlacementError as exc:
                failure = (exc.code, True)
            except HandsRefused as exc:
                failure = (f"placement_refused:{exc.code}", False)
            except HandsUnreachable:
                failure = ("placement_unreachable", False)
            except HandsReplyLost:
                failure = ("placement_reply_lost", False)
            except OSError:
                failure = ("placement_store_unavailable", False)
            with task_state_lock(path):
                current = _read_placement_record(path)
                if (current["due"], current.get("release")) != (claimed["due"], claimed["release"]):
                    continue  # another settlement owns the next attempt
                if failure is None:
                    _unlink_durable(path)
                elif not failure[0]:
                    for field_name in ("bytes", "sent"):
                        if field_name in current:
                            row[field_name] = current[field_name]
                    _write_json(path, row, root=index.durable_root)
                else:
                    reason, stopped = failure
                    # A hard limit cannot change on the same wheel. Keep backing off for
                    # transient failures, even when they happen to have the same reason.
                    repeated = reason == row.get("reason") and delay == row["budget"] and not upgraded
                    if repeated and reason == "placement_import_refused:digest_mismatch":
                        stopped = True
                    if repeated and config.wheel_sha256 and reason in _RELEASE_LIMITS:
                        current["waiting_for_release"] = True
                    current.update(reason=reason, stopped=stopped)
                    if stopped or current["waiting_for_release"]:
                        current["due"] = None
                    _write_json(path, current, root=index.durable_root)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # never let a damaged journal block ordinary charge reconciliation


def _reconcile_charge(
    index: ChargeIndex,
    hands: Hands,
    charge: Charge,
    read_record: Callable[[str, str], Mapping[str, Any] | None],
    creator_alive: Callable[[Charge], bool],
    supervisor_alive: Callable[[Mapping[str, Any]], bool],
    collect: Callable[[Charge], bool],
    start: bool,
) -> str:
    """One index entry: ``released`` once the server confirmed the run's objects gone and the entry is deleted,
    ``kept`` on an answered pass that must keep it, ``incomplete`` when a remote call went unanswered.

    A live creator (still handing a spawning hold to its supervisor) or a live supervisor keeps the charge. The
    creator is asked first and the record read only after its death: a handoff completed before that death is
    then visible. ``collect`` copies the quiet run's artifact files to main; when it answers False, the server
    keeps the run's files outside its inventory instead of deleting them.
    On a start, collect only checks for completed copies. False leaves the charge untouched.
    """
    if creator_alive(charge):
        return "kept"
    record = read_record(charge.task_id, charge.nonce)
    if record is not None and record.get("status") not in TERMINAL and supervisor_alive(record):
        return "kept"
    # Check before fencing or retaining. A missing sidecar can mean the creator died before prepare.
    sidecar = PlacementRun.record_path(index.durable_root, charge.task_id, charge.nonce)
    with suppress(FileNotFoundError):
        placed = _read_placement_record(sidecar)
        if ((placed.get("server"), placed.get("task_id"), placed.get("nonce"), placed.get("h"))
                != (charge.server, charge.task_id, charge.nonce, charge.h)
                or not isinstance(placed.get("launches"), dict)
                or (placed.get("current_launch") is None and placed["launches"])):
            raise PlacementError("placement_record_invalid")
    pending = index._path(charge.server, charge.task_id, charge.nonce).with_suffix(".kept")
    try:
        if start and (not collect(charge) or pending.exists()):
            return "kept"
        inventory = _inventory(hands).get(charge.h)
        if inventory is not None and not inventory.empty and not _quiesce(hands, charge.h):
            return "kept"
        if start or (not pending.exists() and collect(charge)):
            hands.release(charge.h)
        else:
            _retain(index, hands, charge)
        released = charge.h not in _inventory(hands)
    except HandsReplyLost:
        return "incomplete"  # the next cycle asks again; "gone" counts as released
    except HandsRefused:
        index.quarantine(charge.server, "remote_refused")  # an answer that refuses cleanup: an operator decides
        return "incomplete"
    if released:
        index.remove(charge.server, charge.task_id, charge.nonce)
    return "released" if released else "kept"


def _inventory_identity(h: str, inventory: Inventory) -> tuple[str, str] | None:
    """The ``(task, nonce)`` a remote inventory row proves, or None when it cannot prove one."""
    task_id, nonce = inventory.task_id, inventory.nonce
    if not isinstance(task_id, str) or not isinstance(nonce, str):
        return None
    if not _ID.fullmatch(task_id) or not _NONCE.fullmatch(nonce) or run_hash(task_id, nonce) != h:
        return None
    return task_id, nonce


def reconcile(
    index: ChargeIndex,
    hands_by_server: Mapping[str, Hands],
    *,
    read_record: Callable[[str, str], Mapping[str, Any] | None],
    creator_alive: Callable[[Charge], bool],
    supervisor_alive: Callable[[Mapping[str, Any]], bool],
    collect: Callable[[Charge], bool],
    start: bool = False,
    on_damage: Callable[[str, str, str], None] | None = None,
) -> ReconcileReport:
    """Index first, then remote inventory. Records are read without locks; no lock is held during a remote call.

    A charge is deleted only after the server confirms the run's objects are gone. A remote run is a stray only
    when its inventory proves its ``(task, nonce)`` and a fresh exact lookup still finds no charge; inventory that
    proves no identity, or a ``list`` reply of the wrong shape, is reported and quarantines the server, and nothing
    is stopped or released on its word. Only a pass in which the server answered every call clears a reachability
    quarantine, and only the exact marker read before that pass began.
    """
    report = ReconcileReport()
    for server in sorted(set(index.servers()) | set(hands_by_server)):
        hands = hands_by_server.get(server)
        damaged: list[str] = []
        scanned = index.entries(server, damaged=damaged)
        for stem in damaged:
            report.kept.append(f"{server}/{stem}")
            task, _, nonce = stem.rpartition(".")
            if hands is not None and on_damage and _ID.fullmatch(task) and _NONCE.fullmatch(nonce):
                on_damage(task, nonce, "placement_charge_invalid")
        if hands is None:
            report.kept.extend(f"{server}/{charge.task_id}" for charge in scanned)
            continue
        observed = index.quarantine_marker(server)
        complete = not damaged
        pending = [f"{server}/{charge.task_id}.{charge.nonce}" for charge in scanned]
        try:
            if not start:
                _retry_kept(index, hands, collect)
            for charge in scanned:
                try:
                    outcome = _reconcile_charge(index, hands, charge, read_record, creator_alive, supervisor_alive,
                                                collect, start)
                except CopyPending:
                    outcome = "kept"
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    if on_damage:
                        reason = exc.code if isinstance(exc, PlacementError) else "placement_record_invalid"
                        on_damage(charge.task_id, charge.nonce, reason)
                    outcome = "incomplete"
                label = pending.pop(0)
                complete = complete and outcome != "incomplete"
                (report.released if outcome == "released" else report.kept).append(label)
            known = set(damaged) | {f"{charge.task_id}.{charge.nonce}" for charge in scanned}
            for h, inventory in sorted(_inventory(hands).items()):
                if f"{inventory.task_id}.{inventory.nonce}" in known:
                    continue
                try:
                    if index.lookup(server, inventory.task_id, inventory.nonce) is not None:
                        continue  # admitted after the scan
                except (OSError, ValueError):
                    complete = False  # an unreadable new charge rules out a stray too
                    continue
                # The stray is established here; its record and quarantine never wait on the stop's reply.
                report.strays.append(f"{server}/{h}")
                index.quarantine(server, "stray")
                try:
                    hands.stop(h)
                except (HandsReplyLost, HandsRefused):
                    complete = False  # recorded and quarantined already; the next pass stops it again
        except HandsUnreachable:
            index.quarantine(server, "placement_unreachable")
            report.kept.extend(pending)
            report.quarantined.append(server)
            continue
        except _ReplyInvalid as exc:
            index.quarantine(server, "inventory_invalid" if exc.verb == "list" else "check_invalid")
            report.kept.extend(pending)
            report.unknown.append(f"{server}/{exc.verb}")
            report.quarantined.append(server)
            continue
        except (HandsReplyLost, HandsRefused) as exc:
            complete = False  # an unanswered or refused inventory: the next pass asks again
            if isinstance(exc, HandsRefused):
                index.quarantine(server, "remote_refused")
            report.kept.extend(pending)
        if complete and observed is not None and observed.get("reason") == "placement_unreachable":
            index.clear_quarantine_if(server, observed)
        if index.quarantined(server):
            report.quarantined.append(server)
    return report


# ------------------------------------------------------------------------------------- in-process hands


@dataclass
class FakeProvider:
    """What the fake provider leaves when it runs: file contents by blob name, and its exit status."""

    files: dict[str, bytes] = field(default_factory=dict)
    exit_status: int = 0
    linger: bool = False  # delivered, then keeps running until stopped
    hold_cgroup: bool = False  # a double-forked child keeps the cgroup until ``release_cgroup``
    memory: Mapping[str, Any] | None = None  # optional seal memory evidence; None simulates an older peer seal
    tasks: Mapping[str, Any] | None = None  # the same for the seal's task counts


@dataclass
class _Unit:
    digest: str
    invocation_id: str
    provider: FakeProvider
    state: str = "pending"  # pending → running → collected
    gate: str | None = None
    cgroup: bool = True
    seal: bytes | None = None


@dataclass
class _Run:
    task_id: str
    nonce: str
    fence: bool = False
    run_dir: bool = True
    units: dict[int, _Unit] = field(default_factory=dict)
    puts: dict[str, tuple[str, int, bytearray]] = field(default_factory=dict)


def _default_provider(h: str, n: int) -> FakeProvider:
    return FakeProvider()


class InProcessHands:
    """An in-memory remote host implementing ``Hands`` with the server-side rules of design v10 §2.

    Fault switches: ``reachable``, ``lose_start_reply``, ``refuse_start``, ``fail_seal``, ``interrupt_get_after``,
    ``interrupt_put_after``, ``lose_release_reply``, ``get_delay_s``, ``honor_timeout``, ``prepare_report``.
    Every verb is appended to ``audit``; ``provider_execs`` counts provider runs past the gate; ``get_timeouts``
    records the budget each ``get`` carried. ``forbidden_locks`` are lock files that must be free during every
    call; a held one is recorded in ``lock_violations``.
    """

    def __init__(self, server: str = "server2", *, provider: Callable[[str, int], FakeProvider] | None = None,
                 clock: Clock | None = None, put_quota_bytes: int = 64 * 1024 * 1024,
                 forbidden_locks: Iterable[Path] = ()) -> None:
        self.server = server
        self.provider = provider or _default_provider
        self.clock = clock
        self.put_quota_bytes = put_quota_bytes
        self.forbidden_locks = list(forbidden_locks)
        self.runs: dict[str, _Run] = {}
        self.tombstones: set[str] = set()
        self.audit: list[tuple[str, str, int | None]] = []
        self.provider_execs = 0
        self.lock_violations: list[str] = []
        self.get_timeouts: list[float] = []
        self.reachable = True
        self.lose_start_reply = False
        self.refuse_start: str | None = None
        self.fail_seal = False
        self.interrupt_get_after: int | None = None
        self.interrupt_put_after: int | None = None
        self.lose_release_reply = False
        self.get_delay_s = 0.0
        self.honor_timeout = True
        self.prepare_report: dict[str, object] = {}
        self._lock = threading.RLock()  # start, stop, check, release and list are one step each per host

    # -- helpers

    def _enter(self, verb: str, h: str, n: int | None = None) -> None:
        for lock in self.forbidden_locks:
            if lock.exists():
                fd = os.open(lock, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError as exc:
                    if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                        self.lock_violations.append(f"{verb}: {lock.name}")
                finally:
                    os.close(fd)
        if not self.reachable:
            raise HandsUnreachable(verb)
        self.audit.append((verb, h, n))

    def count(self, verb: str) -> int:
        return sum(1 for entry in self.audit if entry[0] == verb)

    def add_run(self, task_id: str, nonce: str) -> str:
        h = run_hash(task_id, nonce)
        self.runs.setdefault(h, _Run(task_id, nonce))
        return h

    def _seal(self, unit: _Unit, service_result: str) -> None:
        if self.fail_seal:
            return
        files = {name: {"size": len(data), "sha256": _sha256(data)} for name, data in unit.provider.files.items()}
        payload: dict[str, Any] = {
            "launch_digest": unit.digest, "invocation_id": unit.invocation_id, "service_result": service_result,
            "exit_status": unit.provider.exit_status, "files": files,
        }
        if unit.provider.memory is not None:
            payload["memory"] = dict(unit.provider.memory)
        if unit.provider.tasks is not None:
            payload["tasks"] = dict(unit.provider.tasks)
        unit.seal = json.dumps(payload).encode()

    def _finish(self, unit: _Unit, service_result: str) -> None:
        unit.state = "collected"
        if not unit.provider.hold_cgroup:
            unit.cgroup = False
        self._seal(unit, service_result)

    # -- remote side events (what systemd and the provider do)

    def materialize(self, h: str, n: int) -> None:
        """The unit's ``ExecStart`` runs the gate: a fence or a digest mismatch refuses before any provider exec."""
        run = self.runs[h]
        unit = run.units[n]
        if unit.state != "pending":
            return
        if run.fence:
            unit.gate = "refused"
            unit.state = "collected"
            unit.cgroup = False
            return
        unit.gate = "passed"
        self.provider_execs += 1
        unit.state = "running"
        if not unit.provider.linger:
            self._finish(unit, "success" if unit.provider.exit_status == 0 else "exit-code")

    def release_cgroup(self, h: str, n: int) -> None:
        self.runs[h].units[n].cgroup = False

    # -- verbs

    def prepare(self, h: str, task_id: str, nonce: str, spec: Mapping[str, str]) -> Mapping[str, object]:
        self._enter("prepare", h)
        with self._lock:
            if h in self.tombstones:
                raise HandsRefused("released")
            run = self.runs.setdefault(h, _Run(task_id, nonce))
            if run.fence:
                raise HandsRefused("fenced")
            return {"linked_worktree": True, **spec, **self.prepare_report}

    def put(self, h: str, name: str, sha256: str, total: int, offset: int, chunk: bytes, *,
            timeout: float) -> int:
        self._enter("put", h)
        run = self.runs.get(h)
        if run is None or h in self.tombstones:
            raise HandsRefused("released")
        if run.fence:
            raise HandsRefused("fenced")
        if name not in run.puts:
            reserved = sum(entry[1] for entry in run.puts.values())
            if reserved + total > self.put_quota_bytes:
                raise HandsRefused("quota")
            run.puts[name] = (sha256, total, bytearray())
        _digest, _total, data = run.puts[name]
        if offset != len(data):
            return len(data)
        data += chunk
        if self.interrupt_put_after is not None and len(data) >= self.interrupt_put_after and len(data) < total:
            self.interrupt_put_after = None
            raise HandsReplyLost("put")
        if len(data) > total or (len(data) == total and _sha256(bytes(data)) != sha256):
            del run.puts[name]
            raise HandsRefused("digest")
        return len(data)

    def start(self, h: str, n: int, launch_digest: str) -> str:
        self._enter("start", h, n)
        provider = self.provider(h, n)  # the request is on its way; another verb may land before it registers
        with self._lock:
            run = self.runs.get(h)
            if run is None or h in self.tombstones:
                raise HandsRefused("released")
            if run.fence:
                raise HandsRefused("fenced")
            if n in run.units:
                raise HandsRefused("launch_exists")
            if self.refuse_start is not None:
                raise HandsRefused(self.refuse_start)
            unit = _Unit(launch_digest, uuid.uuid4().hex, provider)
            run.units[n] = unit
            if self.lose_start_reply:
                raise HandsReplyLost("start")  # systemd accepted the unit; main never hears it
            self.materialize(h, n)
            return unit.invocation_id

    def check(self, h: str) -> CheckReply:
        self._enter("check", h)
        with self._lock:
            run = self.runs.get(h)
            if run is None:
                return CheckReply(h in self.tombstones, {})  # a tombstone is a permanent fence
            return CheckReply(run.fence, {
                n: LaunchState(unit.state != "collected", unit.cgroup, unit.gate, unit.seal is not None)
                for n, unit in run.units.items()})

    def stop(self, h: str, *, linger: bool = False) -> None:
        self._enter("stop", h)
        with self._lock:
            run = self.runs.get(h)
            if run is None:
                return
            if not linger:
                run.fence = True
            for n, unit in run.units.items():
                if unit.state == "pending":
                    self.materialize(h, n)  # a pending start meets the fence
                elif unit.state == "running":
                    if not linger:
                        unit.provider = FakeProvider({}, -15, hold_cgroup=unit.provider.hold_cgroup)
                    self._finish(unit, "success" if linger else "signal")

    def get(self, h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        self._enter("get", h, n)
        self.get_timeouts.append(timeout)
        if self.clock is not None and self.get_delay_s:
            if self.honor_timeout and self.get_delay_s > timeout:
                self.clock.sleep(timeout)
                raise HandsReplyLost("get")  # the request's own timeout ended it
            self.clock.sleep(self.get_delay_s)
        with self._lock:
            run = self.runs.get(h)
            if run is None:
                raise HandsRefused("released")  # a release overtook this request
            unit = run.units.get(n)
            if unit is None:
                raise HandsRefused("not_listed")
            if unit.state != "collected" or unit.cgroup:
                raise HandsRefused("not_collected")
            if name == "seal":
                if unit.seal is None:
                    raise HandsRefused("absent")
                data = unit.seal
            elif unit.seal is not None and name in unit.provider.files:
                data = unit.provider.files[name]
            else:
                raise HandsRefused("not_listed")
        chunk = data[offset:offset + limit]
        if self.interrupt_get_after is not None and name != "seal" and offset + len(chunk) > self.interrupt_get_after:
            self.interrupt_get_after = None
            raise HandsReplyLost("get")
        return chunk

    def release(self, h: str, *, keep: bool = False) -> None:
        self._enter("retain" if keep else "release", h)
        with self._lock:
            run = self.runs.get(h)
            if run is not None:
                if any(unit.state != "collected" or unit.cgroup for unit in run.units.values()):
                    raise HandsRefused("not_collected")
                del self.runs[h]
            self.tombstones.add(h)
        if self.lose_release_reply:
            self.lose_release_reply = False
            raise HandsReplyLost("release")

    def list(self) -> Mapping[str, Inventory]:
        self._enter("list", "*")
        with self._lock:
            return {h: Inventory(run.task_id, run.nonce, tuple(sorted(run.units)), run.run_dir, run.fence)
                    for h, run in self.runs.items()}
