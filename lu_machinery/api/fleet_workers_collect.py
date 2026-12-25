"""Cache-only adapters that join live AI workers per opaque host."""

from __future__ import annotations

import copy
import errno
import hashlib
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Container, Iterable, Mapping
from contextlib import closing
from contextvars import Context
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from lu_machinery.agent_runtime.adapters.codex_events import classify_provider_message
from lu_machinery.api import config, delegate_router, git_hygiene_router, panel_values
from lu_machinery.api.delegate_router import _derived_task_status
from lu_machinery.api.fleet_workers_models import (
    _AGENT_RE,
    _EPIC_RE,
    _ID_RE,
    MAX_WORKERS_PER_REPORT,
    PeerWork,
    WorkerRow,
    worker_row_dict,
)
from lu_machinery.api.fleet_workers_sanitize import validate_worker_row_dict
from lu_machinery.api.monitor_context import MonitorContext
from lu_machinery.api.occupancy import DEFAULT_HOST_IDS, parse_host_id_map
from lu_machinery.api.occupancy_local import (
    DEFAULT_MARKER_TTL_S,
    OccupancyRead,
    _iter_marker_payloads,
    driver_seat_host_id,
    markers_root,
    read_markers,
    read_session_streams,
    resolve_launcher_host_id,
    self_host_opaque_ids,
    session_streams_db_path,
)
from lu_machinery.api.occupancy_sanitize import opaque_host_id, safe_field
from lu_machinery.api.product_contribution import atlas_provider
from lu_machinery.api.project_state_store import freshness_from_age, get_live_report
from lu_machinery.ci import cloud_agents
from lu_machinery.common.task_store_paths import TASK_RECORD_CACHE_MAX_ENTRIES, collector_task_batch
from lu_machinery.control_plane import storage
from lu_machinery.dispatcher import placement, queue
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.dispatcher.providers.opencode import GEMINI_ENDPOINTS, OPENAI_ENDPOINTS
from lu_machinery.dispatcher.types import ClaudeProviderRefusal, StartRefusal
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.orchestration.dispatch_admission import _ACTIVE_STATUS_MARKERS
from lu_machinery.orchestration.dispatch_admission import (
    ACTIVE_STATUSES as _DELEGATE_ACTIVE_STATUSES,
)
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME, iter_task_record_stats
from lu_machinery.session_streams.model import parse_timestamp
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS
from lu_machinery.telemetry.emit import (
    PUBLIC,
    UNKNOWN_HOST_ID,
    record_server,
    record_visibility,
    refusal_diagnostic,
    run_host_id,
)

WORKERS_SCHEMA = "monitor-fleet-workers.v1"
PLACEMENT_SETTINGS_UNREADABLE = "placement_settings_unreadable"
PLACEMENT_SERVER_NOT_OPAQUE = "placement_server_not_opaque"
PLACEMENT_ATTENTION = frozenset({PLACEMENT_SETTINGS_UNREADABLE, PLACEMENT_SERVER_NOT_OPAQUE})
UNATTRIBUTED_HOST_ID = "unattributed"

# Self-host collection re-reads every delegate task JSON. On the API host that
# directory can be hundreds of MB, so warm GETs reuse a short-lived payload
# snapshot in the same 15–30s family as occupancy / project-state SWR.
WORKERS_PAYLOAD_CACHE_TTL_S = 20.0


@dataclass(frozen=True)
class _WorkersPayloadCacheEntry:
    payload: dict[str, Any]
    stored_at_mono: float


_WORKERS_PAYLOAD_CACHE: dict[str, _WorkersPayloadCacheEntry] = {}
_WORKERS_PAYLOAD_LOCK = threading.Lock()
_SETTLED_TASK_STAMPS: dict[str, dict[str, tuple[int, int, int, int, int]]] = {}
_SETTLED_TASK_STAMPS_LOCK = threading.Lock()


def reset_workers_payload_cache() -> None:
    """Clear the in-process workers payload cache (tests / forced refresh)."""
    with _WORKERS_PAYLOAD_LOCK:
        _WORKERS_PAYLOAD_CACHE.clear()
    with _SETTLED_TASK_STAMPS_LOCK:
        _SETTLED_TASK_STAMPS.clear()


def _workers_payload_cache_key(host_id: str | None) -> str:
    return host_id if host_id is not None else ""


MARKER_KIND_NORMALIZE = {
    "worker": "service",
    "service": "service",
    "job": "job",
    "driver": "driver",
    "foundry": "service",
    "evidence-compiler": "service",
    "other": "service",
}


@dataclass(frozen=True)
class WorkerIdentity:
    source: str
    kind: str
    id: str
    run_id: str | None = None
    marker_written_at: str | None = None


@dataclass
class CollectedWorker:
    source: str
    row: WorkerRow
    host_id: str | None
    identity: WorkerIdentity
    instance_id: str | None = None
    task_id: str | None = None
    dispatch_nonce: str | None = None
    represented_by_dispatch: bool = False
    related: list[dict[str, str]] = field(default_factory=list)


@dataclass
class SkipTally:
    count: int = 0

    def bump(self, amount: int = 1) -> None:
        self.count += amount


def compute_run_id(run_nonce: str | None) -> str | None:
    if not run_nonce or not str(run_nonce).strip():
        return None
    return hashlib.sha256(str(run_nonce).encode("utf-8")).hexdigest()[:8]


def _agent_token(value: Any) -> str | None:
    text = safe_field(value, role="agent")
    if text is None:
        return None
    return text if _AGENT_RE.fullmatch(text) else None


def _harness_token(value: Any) -> str | None:
    return _agent_token(value)


def _epic_token(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.isdigit():
        text = f"epic:{text}"
    return text if _EPIC_RE.fullmatch(text) else None


def _worker_id_token(value: Any, *, tally: SkipTally | None = None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    text = safe_field(value, role="task_id")
    if text is None:
        if tally is not None:
            tally.bump()
        return None
    if _ID_RE.fullmatch(text):
        return text
    if tally is not None:
        tally.bump()
    return None


def _make_worker_row(tally: SkipTally | None, **kwargs: Any) -> WorkerRow | None:
    try:
        return WorkerRow(**kwargs)
    except Exception:
        if tally is not None:
            tally.bump()
        return None


def _age_seconds(started_at: str | None, *, now: datetime, fallback: float = 0.0) -> int:
    if not started_at:
        return int(max(0.0, fallback))
    try:
        stamp = parse_timestamp(str(started_at))
    except ValueError:
        return int(max(0.0, fallback))
    return int(min(604_800, max(0.0, (now - stamp).total_seconds())))


def _delegate_state(status: str, *, alive: bool, pid: Any) -> str | None:
    if status == "spawning":
        return "starting"
    if status == "running":
        if pid and alive:
            return "live"
        return "zombie"
    return None


def _job_state(state: str) -> str | None:
    if state == "running":
        return "live"
    if state in {"queued", "submitted"}:
        return "starting"
    if state == "needs_finalize":
        return "needs_attention"
    return None


def _prefilter_bytes(raw: bytes) -> bool:
    """True when the bytes can spell a stored running or spawning status.

    The quoted markers are the ones ``dispatch_admission`` already uses.
    ``json.loads`` also accepts ``\\u0072unning`` as ``running``, which those
    markers miss, so a JSON ``\\u`` escape stays a candidate.
    """
    return any(marker in raw for marker in _ACTIVE_STATUS_MARKERS) or b"\\u" in raw


@lru_cache(maxsize=TASK_RECORD_CACHE_MAX_ENTRIES)
def _record_may_name_active_status(
    path: Path, tasks_root: str, _stamp: tuple[int, int, int, int, int],
) -> bool:
    """Whether one file version can name a stored running or spawning status.

    Memoizing the byte filter avoids both repeated full-file reads and decoding
    large terminal records merely to discover that no worker can be active.

    A symlink is resolved and rejected before its target is read when the
    real path is outside ``tasks_root``, the same containment as
    ``delegate_router._read_task_state``. A regular file is opened with
    ``O_NOFOLLOW``, so a directory entry cannot follow a link out of the
    directory. A read error stays a candidate so ``_read_task_state`` still
    retries it.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            return True
        try:
            fullpath = os.path.realpath(path)
        except OSError:
            return True
        if not fullpath.startswith(tasks_root + os.sep):
            return False
        try:
            raw = Path(fullpath).read_bytes()
        except OSError:
            return True
        return _prefilter_bytes(raw)
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read()
    except OSError:
        return True
    return _prefilter_bytes(raw)


def _stored_delegate_status(status: Any) -> str | None:
    """Return a stored status that can map to a delegate row.

    ``ACTIVE_STATUSES`` is a set, so membership hashes the value. A list or
    dict status must be rejected before that test: hashing it raises
    ``TypeError`` and would abort the scan. Only these two strings map.
    """
    if not isinstance(status, str) or status not in _DELEGATE_ACTIVE_STATUSES:
        return None
    return status


def collect_delegate_workers(
    tasks_dir: Path,
    *,
    now: datetime | None = None,
    tally: SkipTally | None = None,
    on_error: Callable[[Path, OSError], None] | None = None,
) -> list[CollectedWorker]:
    clock = now or datetime.now(UTC)
    rows: list[CollectedWorker] = []
    batch = collector_task_batch(tasks_dir)
    inventory = batch.directories()[tasks_dir].files if batch is not None else None
    try:
        tasks_root = None if batch is not None else os.path.realpath(tasks_dir)
    except OSError:
        tasks_root = None
    prior_settled: dict[str, tuple[int, int, int, int, int]] = {}
    if tasks_root is not None:
        with _SETTLED_TASK_STAMPS_LOCK:
            prior_settled = dict(_SETTLED_TASK_STAMPS.get(tasks_root, ()))
    settled: dict[str, tuple[int, int, int, int, int]] = {}
    for entry, listed in iter_task_record_stats(tasks_dir, include_archive=False, on_error=on_error):
        if inventory is not None:
            # Keep scan-error reporting, but skip settled rows without copying the projection.
            data = inventory[entry].data
            if not isinstance(data, dict) or _stored_delegate_status(data.get("status")) is None:
                continue
        path_str = str(entry)
        stamp: tuple[int, int, int, int, int] | None = None
        if tasks_root is not None:
            try:
                info = listed or entry.stat()
                stamp = (info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_dev, info.st_ino)
            except OSError:
                info = None
                stamp = None
            if stamp is not None:
                if prior_settled.get(path_str) == stamp:
                    settled[path_str] = stamp
                    continue
                cached = delegate_router._TASK_STATE_CACHE.get(path_str)
                if (
                    info is not None
                    and cached is not None
                    and cached[1] is not None
                    and cached[1].get("status") not in _DELEGATE_ACTIVE_STATUSES
                    and cached[0] == delegate_router._task_file_fingerprint(entry.name, info)
                ):
                    settled[path_str] = stamp
                    continue
                if not _record_may_name_active_status(entry, tasks_root, stamp):
                    settled[path_str] = stamp
                    continue
        try:
            task = delegate_router._read_task_state(
                path_str, tasks_dir=tasks_dir, raise_read_errors=True, retain=False,
            )
        except OSError:
            continue
        except ValueError:
            if stamp is not None:
                settled[path_str] = stamp
            continue
        if task is None:
            if stamp is not None:
                settled[path_str] = stamp
            continue
        stored = _stored_delegate_status(task.get("status"))
        if stored is None:
            if stamp is not None:
                settled[path_str] = stamp
            continue
        alive = _derived_task_status(task)[1]
        mapped = _delegate_state(stored, alive=alive, pid=task.get("pid"))
        if mapped is None:
            continue
        task_id = _worker_id_token(str(task.get("task_id") or entry.stem), tally=tally)
        agent = _agent_token(task.get("agent"))
        if task_id is None or agent is None:
            continue
        nonce = task.get("run_nonce")
        nonce = nonce if isinstance(nonce, str) else None
        run_id = compute_run_id(nonce)
        row = _make_worker_row(
            tally,
            kind="delegate",
            agent=agent,
            harness=_harness_token(task.get("harness")),
            id=task_id,
            run_id=run_id,
            epic=_epic_token(task.get("epic")),
            state=mapped,
            age_s=_age_seconds(task.get("started_at"), now=clock),
        )
        if row is None:
            continue
        rows.append(
            CollectedWorker(
                source="delegate",
                row=row,
                # A placed run's server; None for a run on this host (the server reading the dispatch store).
                host_id=run_host_id(task),
                identity=WorkerIdentity("delegate", "delegate", task_id, run_id),
                task_id=task_id,
                dispatch_nonce=nonce,
            )
        )
    if tasks_root is not None:
        with _SETTLED_TASK_STAMPS_LOCK:
            for stale_dir in [key for key in _SETTLED_TASK_STAMPS if key != tasks_root and not os.path.isdir(key)]:
                _SETTLED_TASK_STAMPS.pop(stale_dir, None)
            _SETTLED_TASK_STAMPS[tasks_root] = settled
    return rows


def _driver_holder_host_id(raw: Any) -> str | None:
    """Opaque host id from a lease, or None when the lease has no host claim."""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text or text == "local":
        return None
    return text


def _read_driver_leases(
    *,
    db_path: Path | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], str]:
    clock = now or datetime.now(UTC)
    try:
        storage.assert_component_supported(storage.StoreId.SESSION_STREAMS, "session_streams")
        path = session_streams_db_path() if db_path is None else db_path
        if not path.is_file():
            return [], "db_missing"
        with closing(open_readonly(path, timeout=0.25)) as conn:
            conn.row_factory = sqlite3.Row
            raw_rows = conn.execute(
                """
                SELECT l.stream_id, l.holder_agent, l.holder_harness, l.holder_instance_id,
                       l.holder_task_id, l.holder_host_id, l.heartbeat_at, l.expires_at, l.state
                FROM stream_leases AS l
                JOIN sessions AS s ON s.stream_id = l.stream_id AND s.session_id = l.session_id
                WHERE l.state = 'active' AND s.state IN ('open', 'rolling')
                """
            ).fetchall()
    except storage.ControlPlaneUnsupportedComponentError:
        return [], "authority_unsupported_component"
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return [], "db_unavailable"
    leases: list[dict[str, Any]] = []
    availability = "available"
    for row in raw_rows:
        try:
            expires_at = parse_timestamp(row["expires_at"])
        except ValueError:
            availability = "db_unavailable"
            continue
        if expires_at <= clock:
            continue
        leases.append(dict(row))
    return leases, availability


def collect_driver_workers(
    *,
    db_path: Path | None = None,
    now: datetime | None = None,
    tally: SkipTally | None = None,
) -> tuple[list[CollectedWorker], list[CollectedWorker]]:
    clock = now or datetime.now(UTC)
    attributed: list[CollectedWorker] = []
    unattributed: list[CollectedWorker] = []
    leases, _availability = _read_driver_leases(db_path=db_path, now=clock)
    for lease in leases:
        harness = _harness_token(lease.get("holder_harness"))
        raw_instance = lease.get("holder_instance_id")
        dispatch_nonce = raw_instance if harness == TURN_HOLDER_HARNESS and isinstance(raw_instance, str) else None
        run_id = compute_run_id(dispatch_nonce)
        instance_id = f"turn-{run_id}" if run_id else _worker_id_token(raw_instance, tally=tally)
        agent = _agent_token(lease.get("holder_agent"))
        if instance_id is None or agent is None:
            continue
        stream_id = str(lease.get("stream_id") or "")
        epic = None
        if stream_id.startswith("epic:"):
            epic = _epic_token(stream_id.removeprefix("epic:"))
        task_id = _worker_id_token(lease.get("holder_task_id"), tally=tally)
        row = _make_worker_row(
            tally,
            kind="driver",
            agent=agent,
            harness=harness,
            id=instance_id,
            run_id=run_id,
            epic=epic,
            state="live",
            age_s=_age_seconds(str(lease.get("heartbeat_at")), now=clock),
        )
        if row is None:
            continue
        collected = CollectedWorker(
            source="driver",
            row=row,
            host_id=_driver_holder_host_id(lease.get("holder_host_id")),
            identity=WorkerIdentity("driver", "driver", instance_id),
            instance_id=instance_id,
            task_id=task_id,
            dispatch_nonce=dispatch_nonce,
        )
        if collected.host_id:
            attributed.append(collected)
        else:
            unattributed.append(collected)
    return attributed, unattributed


def collect_job_workers(
    *,
    canonical_host: str | None,
    local_only: bool = False,
    now: datetime | None = None,
    tally: SkipTally | None = None,
) -> tuple[list[CollectedWorker], dict[str, Any] | None]:
    clock = now or datetime.now(UTC)
    rows: list[CollectedWorker] = []
    atlas = atlas_provider()
    try:
        if atlas is None:
            raise LookupError("no Atlas provider")
        registry = atlas.list_registry()
    except Exception:
        return rows, {"source": "job", "state": "unknown", "count": 0, "reason": "registry unreadable"}
    for item in registry:
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "")
        mapped = _job_state(state)
        if mapped is None:
            continue
        raw_host = item.get("host")
        if not isinstance(raw_host, str) or not raw_host:
            continue
        canonical = atlas.canonical_host(raw_host)
        if canonical_host is not None and canonical != canonical_host:
            continue
        if local_only and not atlas.is_self_host(canonical):
            continue
        job_id = _worker_id_token(item.get("id"), tally=tally)
        plan = item.get("plan") if isinstance(item.get("plan"), dict) else {}
        agent = _agent_token(item.get("agent") or plan.get("agent"))
        if job_id is None or agent is None:
            continue
        row = _make_worker_row(
            tally,
            kind="job",
            agent=agent,
            harness=_harness_token(plan.get("harness")),
            id=job_id,
            run_id=None,
            epic=_epic_token(item.get("epic") or plan.get("epic")),
            state=mapped,
            age_s=_age_seconds(item.get("updated_at") or item.get("submitted_at"), now=clock),
        )
        if row is None:
            continue
        rows.append(
            CollectedWorker(
                source="job",
                row=row,
                host_id=None,
                identity=WorkerIdentity("job", "job", job_id),
                task_id=job_id,
            )
        )
    return rows, None


def collect_marker_workers(
    *,
    host_id: str,
    root: Path | None = None,
    now: datetime | None = None,
    tally: SkipTally | None = None,
) -> list[CollectedWorker]:
    clock = now or datetime.now(UTC)
    read = read_markers(host_id=host_id, root=root, now=clock)
    rows: list[CollectedWorker] = []
    if not read.readable:
        return rows
    path = root
    if path is None:
        path = markers_root()
    payloads: list[dict[str, Any]] = []
    if path and path.exists():
        try:
            for payload in _iter_marker_payloads(path):
                payloads.append(payload)
        except OSError:
            return rows
    for occupant in read.occupants:
        raw_kind = str(occupant.get("kind") or "service")
        kind = MARKER_KIND_NORMALIZE.get(raw_kind, "service")
        task_id = _worker_id_token(occupant.get("task_id"), tally=tally)
        agent = _agent_token(occupant.get("agent"))
        if task_id is None or agent is None:
            continue
        written_at = ""
        for payload in payloads:
            if str(payload.get("task_id")) == task_id and str(payload.get("kind")) == raw_kind:
                written_at = str(payload.get("updated_at") or payload.get("expires_at") or "")
                break
        row = _make_worker_row(
            tally,
            kind=kind,
            agent=agent,
            harness=None,
            id=task_id,
            run_id=None,
            epic=_epic_token(occupant.get("epic")),
            state="live",
            age_s=min(DEFAULT_MARKER_TTL_S, int(read.observation_age_s)),
        )
        if row is None:
            continue
        rows.append(
            CollectedWorker(
                source="marker",
                row=row,
                host_id=host_id,
                identity=WorkerIdentity("marker", kind, task_id, marker_written_at=written_at or "0"),
                task_id=task_id,
            )
        )
    return rows


def _worker_from_report_row(row: dict[str, Any], *, tally: SkipTally | None = None) -> CollectedWorker | None:
    try:
        validated = validate_worker_row_dict(row)
    except Exception:
        if tally is not None:
            tally.bump()
        return None
    return CollectedWorker(
        source="project_state",
        row=validated,
        host_id=None,
        identity=WorkerIdentity("project_state", validated.kind, validated.id, validated.run_id),
        instance_id=validated.id if validated.kind == "driver" else None,
        task_id=validated.id if validated.kind in {"delegate", "job", "service"} else None,
    )


def _related_links(workers: list[CollectedWorker], *, host_id: str) -> None:
    by_instance: dict[str, list[CollectedWorker]] = {}
    by_task_host: dict[tuple[str, str], list[CollectedWorker]] = {}
    for worker in workers:
        if worker.instance_id:
            by_instance.setdefault(worker.instance_id, []).append(worker)
        if worker.task_id:
            by_task_host.setdefault((worker.task_id, host_id), []).append(worker)
    for group in by_instance.values():
        if len(group) < 2:
            continue
        for worker in group:
            for other in group:
                if other is worker:
                    continue
                link = {"source": other.source, "id": other.row.id}
                if link not in worker.related:
                    worker.related.append(link)
    for group in by_task_host.values():
        if len(group) < 2:
            continue
        for worker in group:
            for other in group:
                if other is worker:
                    continue
                link = {"source": other.source, "id": other.row.id}
                if link not in worker.related:
                    worker.related.append(link)


def _shape_worker(worker: CollectedWorker) -> dict[str, Any]:
    payload = worker_row_dict(worker.row)
    payload["source"] = worker.source
    payload["task_id"] = worker.task_id
    payload["related"] = list(worker.related)
    if worker.represented_by_dispatch:
        payload["represented_by_dispatch"] = True
    return payload


def _self_host_ids() -> set[str]:
    self_id = resolve_launcher_host_id()
    ids: set[str] = set()
    if self_id and self_id != "local" and opaque_host_id(self_id):
        ids.add(self_id)
    ids.update(self_host_opaque_ids(parse_host_id_map()))
    return ids


def _reported_workers(
    host_id: str,
    *,
    now_mono: float,
    tally: SkipTally | None = None,
    report_store: Any = None,
) -> tuple[float | None, str, list[CollectedWorker]]:
    stored = get_live_report(host_id, now_mono=now_mono, store=report_store)
    if stored is None:
        return None, "unreported", []
    age_s = round(max(0.0, now_mono - stored.received_at_mono), 3)
    if stored.workers_status != "reported":
        return age_s, "unreported", []
    rows: list[CollectedWorker] = []
    workers = stored.document.get("workers")
    if isinstance(workers, list):
        for item in workers:
            if not isinstance(item, dict):
                continue
            collected = _worker_from_report_row(item, tally=tally)
            if collected is not None:
                collected.host_id = host_id
                rows.append(collected)
    return age_s, "reported", rows


def collect_local_workers_for_reporter(
    *,
    tasks_dir: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]] | None:
    clock = now or datetime.now(UTC)
    store = tasks_dir or delegate_router._tasks_dir()
    failures: list[OSError] = []
    workers = collect_delegate_workers(store, now=clock, on_error=lambda _path, error: failures.append(error))
    if not os.access(store, os.R_OK | os.X_OK) or any(not isinstance(error, FileNotFoundError) for error in failures):
        return None  # reported as unknown: no rows would read as an idle server
    return [worker_row_dict(item.row) for item in workers[:200]]


def reconcile_worker_counts(payload: dict[str, Any]) -> None:
    """Count retained rows using the payload's final host coverage and freshness."""
    hosts = payload["hosts"]
    payload["counts"].update(
        live=sum(
            row["state"] == "live" and not row.get("represented_by_dispatch")
            for host in hosts
            if host["host_id"] != UNATTRIBUTED_HOST_ID
            and host["freshness"] == "fresh"
            and host["workers_status"] == "reported"
            for row in host["workers"]
        ),
        hosts_unknown=sum(host["freshness"] == "unknown" for host in hosts),
        workers_total=sum(len(host["workers"]) for host in hosts),
    )


def _publishable_placement_id(name: str) -> bool:
    """A placement server name the view may publish as a host: an opaque ID that no view reserves."""
    return opaque_host_id(name) and name not in {"local", UNKNOWN_HOST_ID, UNATTRIBUTED_HOST_ID, placement.MAIN}


def _placement_servers() -> tuple[str, ...] | None:
    """The configured placement server names, or None when their settings cannot be read (never an empty guess)."""
    try:
        config = placement.PlacementConfiguration.load()
    except placement.PlacementError:
        return None
    return tuple(sorted(config.servers))


_BRIEF_READ_BYTES = 4 * 1024 * 1024  # not-a-parameter: read bound, far above any brief
_BRIEF_HEADER = re.compile(r"(?:[A-Z][\w -]{0,30}:(?:\s|$)|[#<>|`$-])")
_CLOCK_SLACK_S = 1.0  # not-a-parameter: a file system stamps a change a little before the clock says so
_WORK_STATES = {"starting": "starting", "live": "working"}
_QUEUED = ("waiting", "waiting_gone")


@lru_cache(maxsize=512)
def _brief_title(path: Path, _stamp: tuple[int, int], sha256: str) -> str | None:
    """What the stored brief with this SHA-256 calls its work: its first heading, else its first line that is no header.

    Another run of the same task id can already have its own brief there, which its own record alone may show.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            brief = handle.read(_BRIEF_READ_BYTES)
    except OSError:
        return None
    if hashlib.sha256(brief).hexdigest() != sha256:
        return None
    text = brief.decode("utf-8", errors="replace")
    lines = (line for line in map(str.strip, text.splitlines()) if line and not _BRIEF_HEADER.match(line))
    return queue.brief_heading(text) or next(lines, "")[:queue._TITLE_CHARS] or None


def _work_title(path: Path, record: Mapping[str, Any]) -> str | None:
    if review_typed(dict(record)):
        number = str(record.get("pr") or "").rpartition("#")[2].rpartition("/")[2]
        return f"Review of pull request #{number}" if number.isdecimal() else "Review"
    sha256 = record.get("prompt_sha256")
    # The archive takes the record alone; its brief stays where it was.
    brief = (path.parent.parent / path.name if path.parent.name == ARCHIVE_DIR_NAME else path).with_suffix(".prompt")
    try:
        info = brief.stat(follow_symlinks=False)
    except OSError:
        return None
    return _brief_title(brief, (info.st_mtime_ns, info.st_size), sha256) if isinstance(sha256, str) else None


def _work_server(record: Mapping[str, Any]) -> str | None:
    """The server a task runs on by its publishable name, or None when its record does not say."""
    server = record_server(record)
    return server if server == placement.MAIN or (server is not None and _publishable_placement_id(server)) else None


def _changed_at(directory: Path) -> float:
    try:
        return directory.stat().st_mtime
    except OSError:
        return 0.0


def _queued_starts(tasks_dir: Path) -> tuple[list[dict[str, Any]], set[str], bool]:
    """The starts that wait, those whose task record already speaks for them, and whether every ticket could be read.

    Each ticket is read by itself, so a damaged one, or one with a damaged task record, costs no other its row.
    """
    waiting: list[dict[str, Any]] = []
    answered: set[str] = set()
    readable = True
    try:
        paths = [tasks_dir / queue.DIRECTORY / name for name in os.listdir(tasks_dir / queue.DIRECTORY) if name.endswith(".json")]
    except OSError as error:  # without the directory nothing ever waited here
        return [], set(), isinstance(error, FileNotFoundError)
    for path in paths:
        try:
            ticket = queue._load(path)
            if ticket is None:
                readable = readable and not path.exists()  # one that is gone started or ended meanwhile
            elif queue._answered(queue._own_record(ticket, tasks_dir)):
                answered.add(ticket["task_id"])
            else:
                waiting.append({**ticket, "waiter_alive": queue._alive(ticket)})
        except (OSError, ValueError, KeyError, TypeError):
            readable = False
    return waiting, answered, readable


def _peer_reports(ctx: MonitorContext) -> tuple[list[tuple[str, float, dict[str, Any]]], list[str]]:
    """What each placement server says of its own store (:func:`own_work`) and how long ago; those that said nothing lately."""
    servers = _placement_servers()
    reports: list[tuple[str, float, dict[str, Any]]] = []
    unseen: list[str] = [] if servers is not None else ["the other servers"]
    for server in servers or ():
        name = server if _publishable_placement_id(server) else "another server"
        now = time.monotonic()
        stored = get_live_report(server, now_mono=now, store=ctx.stores.report_store)
        age_s = now - stored.received_at_mono if stored is not None else -1.0
        report = stored.document.get("running_work") if stored is not None else None
        if not isinstance(report, dict) or freshness_from_age(age_s) != "fresh":
            unseen.append(name)  # an older release sends no such list
        else:
            reports.append((name, age_s, report))
    return reports, unseen


def _other_servers() -> list[str]:
    return [name if _publishable_placement_id(name) else "another server" for name in _placement_servers() or ()]


def _confirmed_repositories(ctx: MonitorContext) -> frozenset[str]:
    return frozenset(key for key, _slug in git_hygiene_router.confirmed_public_by_key(ctx))


def _work_rows(confirmed: Container[str] | None) -> Callable[[Mapping[str, Any], str | None], dict[str, Any]]:
    """What a page may show of one task record: valid identifiers, its accounts, and its title when that is public.

    Without ``confirmed`` the registry alone decides, and the reader of the row must ask for GitHub's confirmation.
    """
    catalog = cache(delegate_router._fleet_catalog)
    projects = config.monitor_projects()

    def row(record: Mapping[str, Any], title: str | None) -> dict[str, Any]:
        claimed = delegate_router._authoritative_task_repository(dict(record)) or record.get("repo")
        if claimed in catalog():  # a queue ticket holds the registry key alone
            claimed = catalog()[claimed].local_name
        shown = delegate_router._panel_task({**record, "repo": claimed}, catalog, projects)
        private = record_visibility(record, repos=catalog()) != PUBLIC
        repository = next((key for key, repo in catalog().items() if repo.local_name == shown["repo"]), None)
        # The registry calls the repository public; its title waits until GitHub's last reading does too.
        withheld = title is not None and not private and confirmed is not None and repository not in confirmed
        return {
            **{name: shown[name] for name in ("task_id", "agent", "model", "observed_model", "project",
                                             "claude_account", "agy_account")},
            # The panel names the default account where the record names none.
            "codex_account": shown["codex_account"] if record.get("codex_account") is not None else None,
            "endpoint": panel_values.choice(record.get("provider"), {*OPENAI_ENDPOINTS, *GEMINI_ENDPOINTS}),
            "repository": repository, "title": None if private or withheld else title, "title_withheld": withheld,
            "private": private,
            "started_at": panel_values.timestamp(record.get("started_at")),
        }

    return row


def _store_work(
    active: Iterable[tuple[Path, dict[str, Any]]], queued: Iterable[dict[str, Any]], confirmed: Container[str] | None,
) -> tuple[dict[str, dict[str, Any]], bool, bool]:
    """The rows of one task store by task, each with its ``parent``; whether all its records and all its tickets fit."""
    shown = _work_rows(confirmed)

    def row(record: Mapping[str, Any], *, title: str | None, state: str, review: bool, parent: Any) -> dict[str, Any]:
        return {**shown(record, title), "state": state, "review": review, "parent": parent if isinstance(parent, str) else None,
                "limits": [], "server": _work_server(record)}

    items: dict[str, dict[str, Any]] = {}
    complete = queue_readable = True
    for path, record in active:
        try:
            state = _WORK_STATES.get(_delegate_state(record["status"], alive=_derived_task_status(record)[1], pid=record.get("pid")) or "", "gone")
            items[str(record.get("task_id") or path.stem)] = row(
                record, title=_work_title(path, record), state=state, review=review_typed(record), parent=record.get("parent_task_id"))
        except (TypeError, ValueError, AttributeError):  # a field of the wrong type costs this row, not the others
            complete = False
    for start in queued:
        if start["task_id"] in items:
            continue
        title = start.get("title")  # an older release wrote none
        try:
            item = row({**start, "started_at": start["queued_at"]}, state="waiting" if start["waiter_alive"] else "waiting_gone",
                       title="Review" if start["review"] else title if isinstance(title, str) else None,
                       review=False, parent=start.get("submitter"))
            if not isinstance(start["limits"], list):
                raise TypeError("limits")
            item["limits"] = [limit for limit in start["limits"] if re.fullmatch(r"[a-z_]{1,64}", limit)]
            item["server"] = item["server"] if start["server"] else None
        except (TypeError, ValueError, AttributeError, KeyError):
            queue_readable = False
            continue
        items[start["task_id"]] = item
    return items, complete, queue_readable


def own_work() -> dict[str, Any] | None:
    """The running, starting and queued tasks of this server's own store for its report, or None when it is unreadable.

    The report goes to the main server alone. Work that the registry does not call public has no title in it.
    """
    tasks_dir = delegate_router._tasks_dir()
    try:
        queued, _answered, tickets_readable = _queued_starts(tasks_dir)  # the queue first, as in running_work
        records, records_readable = delegate_router.records_since(tasks_dir, 0.0)
        if records is None:
            return None
        active = [(path, record) for path, record, _changed in records if record["status"] in delegate_router.ACTIVE_TASK_STATUSES]
        items, complete, queue_readable = _store_work(active, queued, None)
    except (OSError, RuntimeError, ValueError):
        return None
    return {
        "complete": records_readable and complete and len(items) <= MAX_WORKERS_PER_REPORT,
        "queue_readable": tickets_readable and queue_readable,
        "items": [{**item, "id": task_id} for task_id, item in list(items.items())[:MAX_WORKERS_PER_REPORT]],
    }


def running_work(ctx: MonitorContext) -> dict[str, Any]:
    """What every running, starting and queued task does on every server, each one below the task that started it.

    Titles are the briefs' own words, ``private`` marks work that no registered public repository covers and
    ``repository`` is the registry key, so this view is for the local-only brief: the workers route is open to public
    readers and never serves it. ``total`` counts running and starting tasks, ``waiting`` the starts that still wait;
    a row whose process is gone is in neither.
    """
    tasks_dir = delegate_router._tasks_dir(ctx)
    # The queue first, then the records: a start that leaves the queue in between is then in the records, never in
    # neither. The collector's inventory is older than this read when another job pinned it, so a queue that changed
    # since then, or a start whose record it lacks, needs the records as they are now, read outside that inventory.
    queued, answered, tickets_readable = _queued_starts(tasks_dir)
    batch = collector_task_batch(tasks_dir)
    pinned_at = batch.started_at if batch is not None else None
    scan = delegate_router._active_snapshot_tasks(ctx)
    if pinned_at is not None and (
        _changed_at(tasks_dir / queue.DIRECTORY) >= pinned_at - _CLOCK_SLACK_S
        or answered - {str(record.get("task_id")) for _path, record in scan["active_records"] or ()}
    ):
        scan = Context().run(delegate_router._active_snapshot_tasks, ctx)
    active: list[tuple[Path, dict[str, Any]]] | None = scan["active_records"]
    confirmed = _confirmed_repositories(ctx)
    items, complete, queue_readable = _store_work(active or (), queued, confirmed)
    reports, unseen = _peer_reports(ctx)
    for server, _age_s, report in reports:
        complete = complete and report.get("complete") is True
        queue_readable = queue_readable and report.get("queue_readable") is True
        rows = report.get("items")
        for given in rows if isinstance(rows, list) else (None,):
            try:
                peer = PeerWork.model_validate(given)
            except ValidationError:
                complete = False
                continue
            # A placed run is in both stores; one that this server has settled may still be in the last report.
            if peer.id in items or (tasks_dir / f"{peer.id}.json").exists():
                continue
            withheld = peer.title is not None and not peer.private and peer.repository not in confirmed
            items[peer.id] = {
                **peer.model_dump(exclude={"id"}), "title": None if peer.private or withheld else peer.title,
                "title_withheld": withheld, "started_at": panel_values.timestamp(peer.started_at),
                "server": None if peer.state in _QUEUED and peer.server is None else server,
            }
    in_review = {item["parent"] for item in items.values() if item["review"] and item["state"] in _WORK_STATES.values()}
    for task_id in in_review & items.keys():
        if items[task_id]["state"] == "working":
            items[task_id]["state"] = "in_review"
    states = [item["state"] for item in items.values()]
    return {
        "readable": active is not None, "complete": complete and not scan["coordinator_incomplete"],
        "queue_readable": tickets_readable and queue_readable, "unseen_servers": unseen,
        "server_reports": [{"server": server, "age_s": age_s} for server, age_s, _report in reports],
        "total": sum(state != "gone" and state not in _QUEUED for state in states), "waiting": states.count("waiting"),
        "items": _below_their_starter(items),
    }


def _pull_request_of(slug: object, branch: str) -> tuple[bool, dict[str, Any] | None]:
    """Whether the pull requests of a repository were read, and the newest of one branch, open ones first.

    They come from the index that the branch report keeps, which also knows a branch that a merge deleted.
    """
    with git_hygiene_router._pr_indexes_lock:
        index = git_hygiene_router._pr_indexes.get(str(slug).lower())
    if index is None:
        return False, None
    with index.state:
        ready, rows = index.ready, [row for row in index.rows.values() if row["head_ref"] == branch]
    return ready, max(rows, key=lambda row: (row["state"] == "open", row["number"]), default=None)


def cloud_work(ctx: MonitorContext) -> dict[str, Any]:
    """The cloud agents that were recorded at their start and have no merged or closed pull request yet.

    No server of ours sees such an agent run, so ``state`` tells only its last sign: ``started`` (its branch has no
    commit since), ``pushed`` (``seen_at`` is its last commit), ``in_review``, ``unread`` (its branch was not read) or
    ``silent`` (past its time limit). ``branches_age_s`` is the greatest age of a branch reading. Titles are for the
    local-only brief, like those of :func:`running_work`.
    """
    now = datetime.now(UTC)
    try:
        records, unreadable = cloud_agents.recorded(now)
    except OSError:
        return {"readable": False, "unreadable": 0, "branches_age_s": None, "items": []}
    shown = _work_rows(_confirmed_repositories(ctx))
    items: list[dict[str, Any]] = []
    oldest: float | None = None
    for record in records:
        stored = git_hygiene_router.stored_repo_leftovers(ctx, record["repository"])
        report, age_s = stored if stored is not None and isinstance(stored[0], dict) else ({}, 0.0)
        pulls_read, pull = _pull_request_of(report.get("repository"), record["branch"])
        branches = report.get("remote_branches") if pulls_read else None
        if pull is not None and pull["state"] != "open":
            continue
        started, seen = record["started_at"], None
        if isinstance(branches, list):
            oldest = max(oldest or 0.0, age_s + git_hygiene_router.LEFTOVERS_GITHUB_REFRESH_S)
            pushed = next((row["last_commit_at"] for row in branches if row["name"] == record["branch"]), None)
            commit = panel_values.parse_iso_datetime(pushed)
            seen = commit if commit is not None and commit > started else None  # an older one is where the branch began
        state = "in_review" if pull is not None else "silent" if now > record["until"] else (
            "unread" if not isinstance(branches, list) else "pushed" if seen is not None else "started")
        row = shown({"task_id": record["task_id"], "agent": "claude", "model": record["model"], "claude_account": record["account"],
                     "repo": record["repository"], "started_at": started.isoformat()}, record["title"])
        items.append({**row, "state": state, "seen_at": seen.isoformat() if seen is not None else None,
                      "pr": pull["number"] if pull is not None else None})
    return {"readable": True, "unreadable": unreadable, "branches_age_s": oldest, "items": items}


_ENDED_WINDOW = timedelta(hours=12)  # not-a-parameter: what the page calls the past hours
# Each phrase is true for everything that its class or code covers: a class says which check refused, not why.
_NOT_STARTED = {
    StartRefusal.ACCOUNT: "its account could not be used", StartRefusal.BOUNDARY: "a safety check refused it",
    StartRefusal.CAPACITY: "the server could not take it then", StartRefusal.ELIGIBILITY: "a check before the start refused it",
    StartRefusal.HEADROOM: "the allowance of its account did not permit it",
    StartRefusal.PLACEMENT: "it could not be started on a server", StartRefusal.SETUP: "its setup failed",
    StartRefusal.REVIEW_SETUP: "the review could not be set up", StartRefusal.MODEL_UNAVAILABLE: "the model was not available",
}
_CODEX_CAUSE = r"^codex: exited with status -?\d+: (?:\[stderr excerpt withheld[^\]]*\] )?\[stderr_cause="
_CODE = r"^(?:[a-z_]+: )?"  # a refusal puts its class before the code
# The dispatcher's and its providers' own codes, only where they stand in an error. Behind them can come the output of
# a program, whose words name no cause. The first match counts.
_FAILED_BECAUSE = tuple((re.compile(pattern), words) for pattern, words in (
    (_CODEX_CAUSE + r"auth\]", "The account is not signed in"),
    (_CODEX_CAUSE + r"rate_limit\]", "The account reached its limit"),
    (_CODEX_CAUSE + r"network\]", "The network failed"),
    (_CODEX_CAUSE + r"permission\]", "It was not allowed to do something it needed"),
    (_CODEX_CAUSE + r"process_terminated\]", "Its process was killed"),
    (r'^codex: (?:\{"type":"error","error":\{"message":")?This organization cannot be used for Codex usage\b', "This account may not be used for Codex"),
    (r"^codex: To use Codex with your ChatGPT plan, upgrade\b", "This account may not be used for Codex"),
    (r"^claude: .*(?:\b529\b|[Oo]verloaded)", "The provider was overloaded"),
    (r"^agy: NOT_FOUND \(HTTP 404\)", "The provider did not find what was asked for"),
    (_CODE + r"placement_agy_login_unavailable\b", "The account is not signed in"),
    (_CODE + r"opencode_endpoint_balance_unknown\b", "The balance of the paid account could not be read"),
    (_CODE + r"opencode_endpoint_below_floor\b", "The paid account has too little money left"),
    (_CODE + r"opencode_endpoint_no_access\b", "The paid account gave no access"),
    (r"^opencode tool permission rejected", "It was not allowed to do something it needed"),
    (_CODE + r"provider_policy_refusal\b", "The provider refused the request under its policy"),
    (_CODE + r"review_structured_reply_invalid\b", "The reviewer's answer was not in the required form"),
    (_CODE + r"placement_(?:landing|import)_refused\b", "Its result could not be brought back from its server"),
    (_CODE + r"placement_\w+", "Running it on its server failed"),
    (r"^spawn never produced a supervisor|^supervisor launch failed", "Its process could not be started"),
    (_CODE + r"worker_(?:spawn_failed|memory_cap_unverified)\b", "Its process could not be started"),
))
_FAILED_WITH_STATUS = {
    "timeout": "It hit a time limit", "crashed": "It crashed",
    "blocked": "It reported that it was blocked",
}
_FAILED_UNEXPLAINED = {
    "no_deliverable": "It ended without delivering its work", "needs_finalize": "It ended, but its result was never settled",
    # The dispatcher settles a spent account and a full provider with this one status.
    "rate_limited": "The provider turned it away: the account's limit or its own load, the record does not say which",
}
_NOT_DELIVERED = {
    "outside_owned_paths": "It changed files that were not part of its task",
    "owned_paths_verification_failed": "Its changes could not be checked",
    "worktree_dirty_or_unknown": "It left work that was not committed, or its files could not be read",
    "no_commits_or_unknown": "It committed nothing, or its commits could not be read",
    "work_not_pushed_or_unknown": "It did not push its work, or the push could not be confirmed",
    "missing_final_message": "It ended without a final answer",
    "orchestrator_blocked": "It reported that it was blocked",
}
_CODEX_MESSAGES = {
    "rate_limited": "The account reached its limit or has no credit", "provider_overloaded": "The provider was overloaded",
    "provider_auth": "The account is not signed in",
}
_PROVIDER_CODES: dict[str, str] = {
    ClaudeProviderRefusal.BILLING: "The account cannot pay for the work",
    ClaudeProviderRefusal.RATE_LIMIT: "The account reached its limit",
    ClaudeProviderRefusal.OVERLOADED: "The provider was overloaded",
}


def _failure_reason(record: Mapping[str, Any]) -> tuple[str, bool]:
    """Why a task failed, in words, and whether they name a cause. One that its record does not name is never guessed."""
    error, undelivered = str(record.get("error") or ""), _delivery_code(record)
    named = (
        _PROVIDER_CODES.get(record.get("provider_terminal_error_code") or "")
        or _NOT_DELIVERED.get(undelivered or "")
        or next((words for pattern, words in _FAILED_BECAUSE if pattern.search(error)), None)
        or (_CODEX_MESSAGES.get(classify_provider_message(error.removeprefix("codex: "))) if error.startswith("codex: ") else None)
    )
    refused = record.get("never_started_reason")
    if refused is not None:
        code = refusal_diagnostic(record)
        detail = f" ({code.value.replace('_', ' ')})" if code is not None else ""
        words = named[0].lower() + named[1:] if named else _NOT_STARTED.get(refused, "the cause is not known")
        return f"Did not start: {words}{detail}", bool(named or detail)
    if named := named or _FAILED_WITH_STATUS.get(record["status"]):
        return named, True
    words = _FAILED_UNEXPLAINED.get(record["status"], "It stopped with an error; the cause is not known")
    return (f"{words} ({undelivered.replace('_', ' ')})", True) if undelivered else (words, False)


def _delivery_code(record: Mapping[str, Any]) -> str | None:
    """The dispatcher's code for work that was not delivered: what its reason has before the first colon."""
    code = str(record.get("no_deliverable_reason") or "").partition(":")[0]
    return code if record["status"] == "no_deliverable" and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) else None


def ended_work(ctx: MonitorContext) -> dict[str, Any]:
    """What ended in the past hours: the finished tasks, and the failures, those with one cause as one entry.

    Like :func:`running_work` this is for the local-only brief. ``count`` says how many failures an entry stands for;
    it names the latest of them. ``total`` and ``failed`` count tasks. A stop on request is no failure.
    While a record is on its way into the archive this raises ``BlockingIOError``: the last reading stays the best one.
    """
    tasks_dir, read_at = delegate_router._tasks_dir(ctx), datetime.now(UTC)
    since = (read_at - _ENDED_WINDOW).timestamp()
    found, complete = delegate_router.records_since(tasks_dir, since, archive=True)
    finished: list[dict[str, Any]] = []
    causes: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    shown = _work_rows(_confirmed_repositories(ctx))
    seen: set[tuple[str, str]] = set()
    for path, record, changed in found or ():
        status, run = record["status"], (str(record.get("task_id")), str(record.get("run_nonce")))
        if run in seen or status in {*delegate_router.ACTIVE_TASK_STATUSES, "dry_run"}:
            continue
        seen.add(run)  # a record on its way into the archive is in both directories
        try:
            ended = changed  # some supported records have no finish time
            if (stamp := record.get("finished_at")) is not None:
                at = panel_values.parse_iso_datetime(stamp) if isinstance(stamp, str) and "T" in stamp else None
                if at is None:  # a date alone would make a finish at midnight
                    raise ValueError("finished_at")
                ended = at.timestamp()
            if ended < since:
                continue
            row = {**shown(record, _work_title(path, record)), "ended_at": datetime.fromtimestamp(ended, UTC).isoformat()}
            # A coordinator's turn that handed over is settled without a deliverable, and is no failure.
            if status in {"done", "cancelled"} or _delivery_code(record) == "orchestrator_handoff":
                finished.append({**row, "stopped": status == "cancelled"})
            elif status in {"failed", *_FAILED_WITH_STATUS, *_FAILED_UNEXPLAINED}:
                accounts = [str(record.get(name) or "") for name in ("claude_account", "codex_account", "agy_account", "provider")]
                reason, explained = _failure_reason(record)
                if not explained or (not any(accounts) and "account" in reason):  # it may be another cause, or another account
                    accounts.append(path.name)
                causes.setdefault((reason, str(record.get("agent") or ""), *accounts), []).append({**row, "reason": reason})
            else:
                complete = False
        except (TypeError, ValueError, AttributeError, OverflowError):  # a damaged field costs this task, not the others
            complete = False

    def newest(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(rows, key=lambda row: (row["ended_at"], row["task_id"] or ""), reverse=True)

    return {
        "readable": found is not None, "complete": complete, "read_at": read_at.isoformat(), "window_hours": round(_ENDED_WINDOW.total_seconds() / 3600),
        "other_servers": _other_servers(),
        "total": len(finished), "failed": sum(len(rows) for rows in causes.values()),
        "failures": newest({**newest(rows)[0], "count": len(rows)} for rows in causes.values()),
        "items": newest(finished),
    }


def _below_their_starter(items: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows longest-running first, helpers right after the task that started them; ``depth`` counts the steps down."""
    children: dict[str | None, list[str]] = {}
    for task_id in sorted(items, key=lambda name: (items[name]["started_at"] or "", name)):
        parent = items[task_id]["parent"]
        children.setdefault(parent if parent in items and parent != task_id else None, []).append(task_id)
    ordered: dict[str, dict[str, Any]] = {}

    def place(task_id: str, depth: int) -> None:
        if task_id in ordered:
            return
        ordered[task_id] = {**{name: value for name, value in items[task_id].items() if name not in {"parent", "review"}}, "depth": depth}
        for child in children.get(task_id, ()):
            place(child, depth + 1)

    for task_id in children.get(None, ()):
        place(task_id, 0)
    for task_id in items:  # records that name each other as parents hang below no first task
        place(task_id, 0)
    return list(ordered.values())


def _build_workers_payload(
    *,
    host_id: str | None = None,
    tasks_dir: Path | None = None,
    session_db: Path | None = None,
    markers_root: Path | None = None,
    now_mono: float | None = None,
    report_store: Any = None,
    host_payloads: dict[str | None, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    stamp = time.monotonic() if now_mono is None else now_mono
    clock = datetime.now(UTC)
    mapping = parse_host_id_map()
    reverse = {opaque: canonical for canonical, opaque in mapping.items()}
    local_hosts = _self_host_ids() - {UNATTRIBUTED_HOST_ID}
    attention: list[str] = []
    task_scan_failed = False

    def mark_task_scan_failed(_path: Path, _error: OSError) -> None:
        nonlocal task_scan_failed
        task_scan_failed = True

    dispatch_tally = SkipTally()
    # The dispatch store holds this host's runs and the runs it placed on placement servers; placed runs are listed
    # under their server even when this Monitor claims no local host.
    delegates = collect_delegate_workers(
        tasks_dir or delegate_router._tasks_dir(), now=clock, tally=dispatch_tally, on_error=mark_task_scan_failed,
    )
    placed = [worker for worker in delegates if worker.host_id is not None]
    delegates = [worker for worker in delegates if worker.host_id is None] if local_hosts else []
    # Placement servers: the configured ones and any a live placed run recorded (a run placed through a
    # dispatch-time settings override), by publishable ID only; never a non-opaque or reserved name.
    configured = _placement_servers()
    if configured is None:
        attention.append(PLACEMENT_SETTINGS_UNREADABLE)
    recorded = {worker.host_id for worker in placed if worker.host_id is not None}
    if not all(_publishable_placement_id(name) for name in (*(configured or ()), *recorded)):
        attention.append(PLACEMENT_SERVER_NOT_OPAQUE)  # its runs stay in unmapped_workers
    placement_hosts = {name for name in (*(configured or ()), *recorded) if _publishable_placement_id(name)}
    known_hosts = list(dict.fromkeys((*DEFAULT_HOST_IDS, *sorted(reverse.keys() | local_hosts),
                                      *sorted(placement_hosts))))
    selected = known_hosts if host_id is None else [host_id] if host_id in known_hosts else []
    hosts: list[dict[str, Any]] = []
    tally = SkipTally()

    all_unattributed: list[CollectedWorker] = []
    driver_attributed, driver_unattributed = collect_driver_workers(
        db_path=session_db,
        now=clock,
        tally=tally,
    )
    driver_skipped = tally.count
    if len(local_hosts) == 1:
        local_turns = {
            (worker.task_id, worker.dispatch_nonce, worker.row.agent)
            for worker in delegates
            if worker.dispatch_nonce and worker.row.state in {"live", "starting"}
        }
        for driver in driver_unattributed:
            if (driver.task_id, driver.dispatch_nonce, driver.row.agent) in local_turns:
                driver.host_id = next(iter(local_hosts))
                driver.represented_by_dispatch = True
                driver_attributed.append(driver)
    all_unattributed.extend(worker for worker in driver_unattributed if worker.host_id is None)
    unmapped = [worker for worker in driver_attributed if worker.host_id not in known_hosts]
    unmapped += [worker for worker in placed if worker.host_id not in placement_hosts]
    host_skipped: dict[str, int] = {}
    filtered_driver_readable: dict[str, bool] = {}
    unknown_driver = {"state": "unknown", "count": 0, "reason": "session stream store unreadable"}

    for opaque in selected:
        if opaque == UNATTRIBUTED_HOST_ID:
            continue
        skipped_before = tally.count
        canonical = reverse.get(opaque)
        host_workers = [worker for worker in driver_attributed if worker.host_id == opaque]
        if canonical is not None or (opaque in local_hosts and len(local_hosts) == 1):
            job_workers, _ = collect_job_workers(
                canonical_host=canonical, local_only=canonical is None, now=clock, tally=tally,
            )
            host_workers.extend(job_workers)
        age_s: float | None = None
        unattributed_burn: dict[str, Any] = {}
        reason: str | None = None

        if opaque in local_hosts:
            # Each selected host gets its own relationship links.
            host_workers.extend(copy.deepcopy(delegates) if len(local_hosts) > 1 else delegates)
            tally.bump(dispatch_tally.count)
            workers_status = "unreported" if task_scan_failed else "reported"
            if task_scan_failed:
                reason = "dispatch store unreadable"
            else:
                age_s = 0.0
            host_workers.extend(collect_marker_workers(host_id=opaque, root=markers_root, now=clock, tally=tally))
            selected_map = {item: reverse.get(item) for item in selected}
            driver_read: OccupancyRead = read_session_streams(
                host_id=opaque,
                mapping=mapping,
                selected=selected_map,
                db_path=session_db,
                now=clock,
            )
            if not driver_read.readable:
                unattributed_burn["driver"] = dict(unknown_driver)
            if host_payloads is not None:
                single_host = {opaque: canonical}
                if driver_seat_host_id(mapping, selected_map) == driver_seat_host_id(mapping, single_host):
                    filtered_driver_readable[opaque] = driver_read.readable
                else:
                    # Driver affinity depends on the selected hosts. Preserve a
                    # cold single-host query's health, even with ambiguous aliases.
                    filtered_driver_readable[opaque] = read_session_streams(
                        host_id=opaque, mapping=mapping, selected=single_host, db_path=session_db, now=clock,
                    ).readable
        elif opaque in placement_hosts:
            # A placement server keeps any live report of its own (its age and coverage); with none at all, this
            # host's dispatch store (which supervises its placed runs) is its source.
            age_s, workers_status, reported = _reported_workers(
                opaque, now_mono=stamp, tally=tally, report_store=report_store,
            )
            host_workers.extend(reported)
            if age_s is None:
                workers_status = "unreported" if task_scan_failed else "reported"
                age_s = None if task_scan_failed else 0.0
                reason = "dispatch store unreadable" if task_scan_failed else None
        else:
            age_s, workers_status, reported = _reported_workers(
                opaque, now_mono=stamp, tally=tally, report_store=report_store,
            )
            host_workers.extend(reported)
            if age_s is None:
                reason = "worker_report_missing"
        if opaque in placement_hosts:
            # Placed runs are added to whatever else the server reports (a local or reporting host keeps its rows).
            host_workers.extend(worker for worker in placed if worker.host_id == opaque)
            if task_scan_failed and workers_status == "reported":
                workers_status, reason = "unreported", reason or "dispatch store unreadable"

        if workers_status == "unreported":
            attention.append(f"unreported:{opaque}")
            reason = reason or "workers block unreported"
        _related_links(host_workers, host_id=opaque)
        shaped = [_shape_worker(item) for item in host_workers]
        hosts.append(
            {
                "host_id": opaque,
                "freshness": "unknown" if age_s is None else freshness_from_age(age_s),
                "age_s": age_s,
                "workers_status": workers_status,
                "workers": shaped,
                "unattributed_burn": unattributed_burn,
                "reason": reason,
            }
        )
        host_skipped[opaque] = tally.count - skipped_before

    if all_unattributed and (host_id is None or host_id == UNATTRIBUTED_HOST_ID):
        _related_links(all_unattributed, host_id=UNATTRIBUTED_HOST_ID)
        shaped = [_shape_worker(item) for item in all_unattributed]
        hosts.append(
            {
                "host_id": UNATTRIBUTED_HOST_ID,
                "freshness": "unknown",
                "age_s": None,
                "workers_status": "reported",
                "workers": shaped,
                "unattributed_burn": {},
                "reason": "lease has no host claim",
            }
        )

    payload: dict[str, Any] = {
        "schema": WORKERS_SCHEMA,
        "observed_at": clock.isoformat().replace("+00:00", "Z"),
        "counts": {
            "attention": len(attention),
            "skipped": tally.count,
        },
        "attention": attention,
        "hosts": hosts,
        "unmapped_workers": [_shape_worker(worker) for worker in unmapped] if host_id is None else [],
    }
    reconcile_worker_counts(payload)
    if host_payloads is not None:
        # Project every supported filter from this one collection. The driver
        # tally applies to all queries; each host contributes only its own skips.
        host_payloads[None] = payload
        for selected_id in [*selected, UNATTRIBUTED_HOST_ID, ""]:
            filtered = copy.deepcopy(payload)
            filtered["hosts"] = [host for host in filtered["hosts"] if host["host_id"] == selected_id]
            filtered["unmapped_workers"] = []
            if selected_id in filtered_driver_readable:
                burn = filtered["hosts"][0]["unattributed_burn"]
                burn.pop("driver", None)
                if not filtered_driver_readable[selected_id]:
                    burn["driver"] = dict(unknown_driver)
            # A placement inventory problem concerns every projection, including an unknown host's empty one.
            filtered["attention"] = [item for item in attention
                                     if item == f"unreported:{selected_id}" or item in PLACEMENT_ATTENTION]
            filtered["counts"]["attention"] = len(filtered["attention"])
            filtered["counts"]["skipped"] = driver_skipped + host_skipped.get(selected_id, 0)
            reconcile_worker_counts(filtered)
            host_payloads[selected_id] = filtered
    return payload


def workers_payload(
    *,
    host_id: str | None = None,
    tasks_dir: Path | None = None,
    session_db: Path | None = None,
    markers_root: Path | None = None,
    now_mono: float | None = None,
    report_store: Any = None,
) -> dict[str, Any]:
    """Join workers for Python callers using a short in-process cache.

    HTTP GETs use the router's context-owned lifespan snapshot instead.
    Explicit fixture paths / ``now_mono`` bypass the cache so tests stay hermetic.
    """
    use_cache = tasks_dir is None and session_db is None and markers_root is None and now_mono is None
    key = _workers_payload_cache_key(host_id)
    if use_cache:
        now = time.monotonic()
        with _WORKERS_PAYLOAD_LOCK:
            entry = _WORKERS_PAYLOAD_CACHE.get(key)
            if entry is not None and (now - entry.stored_at_mono) < WORKERS_PAYLOAD_CACHE_TTL_S:
                return copy.deepcopy(entry.payload)

    payload = _build_workers_payload(
        host_id=host_id,
        tasks_dir=tasks_dir,
        session_db=session_db,
        markers_root=markers_root,
        now_mono=now_mono,
        report_store=report_store,
    )
    if use_cache:
        with _WORKERS_PAYLOAD_LOCK:
            _WORKERS_PAYLOAD_CACHE[key] = _WorkersPayloadCacheEntry(
                copy.deepcopy(payload),
                time.monotonic(),
            )
    return payload
