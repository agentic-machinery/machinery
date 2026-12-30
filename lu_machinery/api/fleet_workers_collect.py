"""Cache-only adapters that join live AI workers per opaque host."""

from __future__ import annotations

import copy
import errno
import hashlib
import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from lu_machinery.api import config, delegate_router, git_hygiene_router, opsec_sanitize, panel_values, snapshot_store
from lu_machinery.api.delegate_router import _derived_task_status
from lu_machinery.api.fleet_workers_models import (
    _AGENT_RE,
    _EPIC_RE,
    _ID_CHARS,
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
from lu_machinery.dispatcher.types import NEVER_STARTED
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.orchestration.dispatch_admission import (
    _ACTIVE_STATUS_MARKERS,
    NEVER_STARTED_LAUNCH_FIELDS,
    orchestrator_stream,
)
from lu_machinery.orchestration.dispatch_admission import (
    ACTIVE_STATUSES as _DELEGATE_ACTIVE_STATUSES,
)
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.orchestration.task_record_store import (
    ARCHIVE_DIR_NAME,
    TaskInventory,
    display_status,
    iter_indexed_task_records,
    iter_task_record_stats,
)
from lu_machinery.secret_redactor import redact_text
from lu_machinery.session_streams.model import parse_timestamp
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry.emit import (
    PUBLIC,
    UNKNOWN_HOST_ID,
    record_server,
    record_visibility,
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
    with _AREA_NAMES_LOCK:
        _AREA_NAMES_CACHE.clear()
    _read_brief_title.cache_clear()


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


def _short_id(task_id: str) -> str:
    """A task id as a worker row can hold it: one that is too long keeps its start and gets a digest."""
    if len(task_id) <= _ID_CHARS or not _ID_RE.fullmatch(task_id[:_ID_CHARS]):
        return task_id
    digest = hashlib.sha256(task_id.encode()).hexdigest()[:12]
    return f"{task_id[:_ID_CHARS - len(digest) - 1]}-{digest}"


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
    shorten_ids: bool = False,
) -> list[CollectedWorker]:
    """The live workers of one task store. An id too long for a row is skipped and counted, or shortened."""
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
        worker = _delegate_row(entry, task, stored, clock, tally, shorten_ids)
        if worker is not None:
            rows.append(worker)
    if tasks_root is not None:
        with _SETTLED_TASK_STAMPS_LOCK:
            for stale_dir in [key for key in _SETTLED_TASK_STAMPS if key != tasks_root and not os.path.isdir(key)]:
                _SETTLED_TASK_STAMPS.pop(stale_dir, None)
            _SETTLED_TASK_STAMPS[tasks_root] = settled
    return rows


def _delegate_row(
    entry: Path, task: dict[str, Any], stored: str, clock: datetime, tally: SkipTally | None, shorten_ids: bool,
) -> CollectedWorker | None:
    alive = _derived_task_status(task)[1]
    mapped = _delegate_state(stored, alive=alive, pid=task.get("pid"))
    if mapped is None:
        return None
    name = str(task.get("task_id") or entry.stem)
    task_id = _worker_id_token(_short_id(name) if shorten_ids else name, tally=tally)
    agent = _agent_token(task.get("agent"))
    if task_id is None or agent is None:
        return None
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
        return None
    return CollectedWorker(
        source="delegate",
        row=row,
        # A placed run's server; None for a run on this host (the server reading the dispatch store).
        host_id=run_host_id(task),
        identity=WorkerIdentity("delegate", "delegate", task_id, run_id),
        task_id=task_id,
        dispatch_nonce=nonce,
    )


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
    # A standalone reporter starts with cold in-memory caches. Reuse the same
    # stat-checked index as own_work, keeping pinned Monitor batches on their
    # own inventory and the original error handling on an incomplete scan.
    if collector_task_batch(store) is None and not store.is_symlink():
        try:
            active, complete = _own_active_records(store)
        except OSError:
            return None
        if complete:
            workers = [
                worker for entry, task in active
                if (worker := _delegate_row(entry, task, task["status"], clock, None, True)) is not None
            ]
            return [worker_row_dict(item.row) for item in workers[:200]]
    failures: list[OSError] = []
    workers = collect_delegate_workers(store, now=clock, on_error=lambda _path, error: failures.append(error), shorten_ids=True)
    if not os.access(store, os.R_OK | os.X_OK) or any(not isinstance(error, FileNotFoundError) for error in failures):
        return None  # reported as unknown: no rows would read as an idle server
    return [worker_row_dict(item.row) for item in workers[:200]]


def reconcile_worker_counts(payload: dict[str, Any]) -> None:
    """Before project reports are overlaid, freshness is the worker scan's own age classification."""
    hosts = payload["hosts"]
    known = [
        host for host in hosts
        if host["host_id"] != UNATTRIBUTED_HOST_ID
        and host.get("worker_freshness", host["freshness"]) == "fresh"
        and host["workers_status"] == "reported"
    ]
    payload["counts"].update(
        live=sum(
            row["state"] == "live" and not row.get("represented_by_dispatch")
            for host in known
            for row in host["workers"]
        ),
        hosts_unknown=len(hosts) - len(known),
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


_CLOCK_SLACK_S = 1.0  # not-a-parameter: a file system stamps a change a little before the clock says so
_WORK_STATES = {"starting": "starting", "live": "working"}
_QUEUED = ("waiting", "waiting_gone")
_BRIEF_HEAD_BYTES = 32 * 1024  # not-a-parameter: bounded prefix read, clears shared rules without reading whole large briefs
_BRIEF_TITLE_MAX_LEN = 160  # not-a-parameter: matches orient_steering._clean_text
_AREA_NAMES_TTL_S = 60.0  # not-a-parameter: matches coordinator roster staleness
_AREA_NAMES_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_AREA_NAMES_LOCK = threading.Lock()
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
_PR_REF_RE = re.compile(r"^(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#([1-9][0-9]{0,8})$", re.ASCII)
_GITHUB_PR_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]{1,39}/[A-Za-z0-9_.-]{1,100}/pull/[1-9][0-9]{0,8}$", re.ASCII)
_SAFE_TASK_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_H1_RE = re.compile(r"^#[ \t]+(.+)$")
_TRAILING_HASH_RE = re.compile(r"[ \t]+#+[ \t]*$")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
_RULES_TAG_OPEN_RE = re.compile(r"^<(rules(?:-[a-z0-9_-]+)?|shared-rules|system-rules|critical)\b[^>]*>", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_TRAILING_PAREN_RE = re.compile(r"\s*\([^)]{1,80}\)\s*$")
_REDACTION_ONLY_RE = re.compile(r"^(?:\[?(?:redacted(?:-path)?|removed)\]?[\s:;.,/-]*)+$", re.IGNORECASE)

_SHARED_RULE_HEADINGS = frozenset({
    "welcome",
    "rules core",
    "how you work",
    "how we work",
    "what we protect",
    "ten rules",
    "critical rules",
    "shared rules",
    "you lead a project",
    "you review a change",
    "operator expectations",
    "unconditional invariants",
    "delegated work must use git worktree",
    "per-task model assignment",
    "fleet shared doctrine",
    "fleet driver routing",
    "fleet role scorecard",
    "fleet-comms coordination",
    "task-scoped instruction reading",
    "storage topology",
    "storage topology v1",
    "where the start rules went",
    "rules — loaded via api",
    "rules - loaded via api",
    "design charter",
    "catalog routing tables",
})

_SECTION_HEADINGS = frozenset({
    "outcome", "problem", "context", "background", "scope", "in scope", "out of scope",
    "non-goals", "non goals", "goal", "goals", "objective", "objectives", "limits",
    "constraints", "rules", "dependencies", "acceptance criteria", "verification",
    "verify", "proof", "work", "your work", "plan", "steps", "tasks", "deliverables",
    "deliverable", "inputs", "input", "input contract", "notes", "references",
    "summary", "status", "overview", "how", "report", "at the end of your report",
    "before the first review", "order of the work", "merge gate", "conditions",
    "handoff", "stop", "escalation", "questions", "load when", "what is known",
    "where it stands", "what the page gets", "next steps", "checklist", "requirements",
    "details", "instructions", "setup", "testing", "tests", "security", "privacy",
    "budget", "timeout", "deadline", "timeline", "warnings", "caveats", "appendix",
    "dispositions", "evidence at this head", "rules for every page", "the numbers",
})

_INTERNAL_ROW_KEYS = frozenset({
    "card", "order_title", "stream", "_branches", "_prs", "_merged", "_page", "_title_repo",
})


def _area_names() -> dict[str, str]:
    """Map each registered ``epic:<N>`` stream to its plain area name from the registry of area owners."""
    now = time.monotonic()
    with _AREA_NAMES_LOCK:
        cached = _AREA_NAMES_CACHE.get("names")
        if cached is not None and now - cached[0] < _AREA_NAMES_TTL_S:
            return cached[1]
    from lu_machinery.config_layer import load_config_data  # noqa: PLC0415  # lazy-ok: lightweight config reader
    from lu_machinery.orchestration.issue_stream_audit import load_registry  # noqa: PLC0415

    try:
        roster: dict[str, tuple[str, list[str]]] = {}
        anchors: dict[str, str] = {}
        for repository in ("public", "machinery"):
            for name, epics in load_registry(repo=repository).items():
                if not epics:
                    continue
                display = (
                    "Machinery epics" if name == "epics" and repository == "machinery"
                    else "Curriculum epics" if name == "epics"
                    else name.replace("-", " ").capitalize()
                )
                anchor = f"epic:{epics[0]}"
                streams = [f"epic:{epic}" for epic in epics]
                roster[anchor] = (display, streams)
                for stream in streams:
                    anchors[stream] = anchor
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return {}
    try:
        policy = load_config_data("coordinator_reporting.yaml")
        for row in policy.get("streams") or ():
            found_anchor = anchors.get(f"epic:{row['epic']}")
            area = row.get("area_name", row.get("name"))
            if found_anchor is not None and isinstance(area, str) and area.strip():
                roster[found_anchor] = (area.strip(), roster[found_anchor][1])
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        pass
    names = {stream: display for display, streams in roster.values() for stream in streams}
    with _AREA_NAMES_LOCK:
        _AREA_NAMES_CACHE["names"] = (now, names)
    return names


def _clean_brief_title(value: object, *, max_len: int = _BRIEF_TITLE_MAX_LEN) -> str | None:
    """Clean a single title line with the same sanitization and truncation as Monitor titles."""
    if not isinstance(value, str):
        return None
    stripped = "".join(
        " " if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else ch
        for ch in value
    )
    stripped = _MD_LINK_RE.sub(r"\1", stripped).strip()
    for wrapper in ("**", "__", "`"):
        if len(stripped) > 2 * len(wrapper) and stripped.startswith(wrapper) and stripped.endswith(wrapper):
            stripped = stripped[len(wrapper) : -len(wrapper)].strip()
    sanitized = opsec_sanitize.sanitize_text(redact_text(stripped) or "")
    cleaned = "".join(ch for ch in " ".join(sanitized.split()) if ch.isprintable()).strip()
    if not cleaned or not any(ch.isalnum() for ch in cleaned) or _REDACTION_ONLY_RE.fullmatch(cleaned):
        return None
    if len(cleaned) <= max_len:
        return cleaned
    window = cleaned[:max_len]
    min_sentence = max(20, int(max_len * 0.45))  # not-a-parameter: matches orient_steering._clean_text sentence boundary
    for match in reversed(list(re.finditer(r"[.!?](?:\s|$)", window))):
        end = match.start() + 1
        if end >= min_sentence:
            return window[:end].strip()
    cut = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut or cleaned[: max_len - 1]}…"


def _is_non_title_heading(raw: str) -> bool:
    """True when an H1 heading is a shared-rule header or generic section label rather than an order's title."""
    norm = " ".join(raw.strip().lower().split()).strip(" :;—–-")
    if not norm:
        return True
    candidates = {norm, _TRAILING_PAREN_RE.sub("", norm).strip(" :;—–-")}
    for dash in (" — ", " – ", " - "):
        if dash in norm:
            candidates.add(norm.split(dash, 1)[0].strip(" :;—–-"))
    return any(c in _SHARED_RULE_HEADINGS or c in _SECTION_HEADINGS for c in candidates if c)


def _extract_order_title(text: str) -> str | None:
    """The order's own H1 title line from the beginning of a brief, skipping shared rules, fences and section headings.

    Only an H1 (``# ...``) outside ``<rules-core>``/rules blocks, HTML comments and code fences qualifies; ``##`` and
    deeper headings are sections, and non-heading lines are never read out.
    """
    fence_char: str | None = None
    fence_len = 0
    skip_tag: str | None = None
    in_comment = False
    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        while True:
            if skip_tag is not None:
                close_token = f"</{skip_tag}>"
                idx = line.lower().find(close_token)
                if idx == -1:
                    line = ""
                    break
                line = line[idx + len(close_token) :].strip()
                skip_tag = None
                continue
            if in_comment:
                idx = line.find("-->")
                if idx == -1:
                    line = ""
                    break
                line = line[idx + 3 :].strip()
                in_comment = False
                continue
            if fence_char is not None:
                if line and set(line) == {fence_char} and len(line) >= fence_len:
                    fence_char = None
                    fence_len = 0
                line = ""
                break
            if line.startswith("<!--"):
                in_comment = True
                line = line[4:].strip()
                continue
            if (tag := _RULES_TAG_OPEN_RE.match(line)) is not None:
                skip_tag = tag.group(1).lower()
                line = line[tag.end() :].strip()
                continue
            if (fence := _FENCE_RE.match(line)) is not None:
                fence_char = fence.group(1)[0]
                fence_len = len(fence.group(1))
                line = ""
                break
            break
        if not line:
            continue
        if (match := _H1_RE.match(line)) is None:
            continue
        heading = _TRAILING_HASH_RE.sub("", match.group(1)).strip()
        if _is_non_title_heading(heading):
            continue
        cleaned = _clean_brief_title(heading)
        if cleaned is not None:
            return cleaned
    return None


@lru_cache(maxsize=2048)
def _read_brief_title(
    path: Path, _stamp: tuple[int, int, int], expected_sha256: str | None,
) -> str | None:
    """Read at most ``_BRIEF_HEAD_BYTES`` from ``path`` once per file version and return only its cleaned H1 title."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            head = handle.read(_BRIEF_HEAD_BYTES)
    except OSError:
        return None
    if (
        expected_sha256 is not None
        and info.st_size <= _BRIEF_HEAD_BYTES
        and hashlib.sha256(head).hexdigest() != expected_sha256
    ):
        return None
    return _extract_order_title(head.decode("utf-8", errors="replace"))


def _order_title(
    path: Path | None, record: Mapping[str, Any], *, tasks_dir: Path | None = None,
) -> str | None:
    """The cleaned title line of a task's stored ``.prompt`` file, read at most once per task version."""
    task_id = record.get("task_id")
    if not isinstance(task_id, str) or not _SAFE_TASK_STEM_RE.fullmatch(task_id):
        return None
    root = tasks_dir if tasks_dir is not None else (
        path.parent.parent if path is not None and path.parent.name == ARCHIVE_DIR_NAME else (path.parent if path is not None else None)
    )
    if root is None:
        return None
    brief = root / f"{task_id}.prompt"
    try:
        info = brief.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    raw_sha = record.get("prompt_sha256")
    expected_sha = raw_sha if isinstance(raw_sha, str) and _SHA64_RE.fullmatch(raw_sha) else None
    archived = path is not None and path.parent.name == ARCHIVE_DIR_NAME
    if archived and info.st_size > _BRIEF_HEAD_BYTES and (root / f"{task_id}.json").exists():
        # A newer hot run of the same task_id may have replaced the sidecar prompt.
        return None
    return _read_brief_title(brief, (info.st_mtime_ns, info.st_size, info.st_ino), expected_sha)


def _record_stream(record: Mapping[str, Any]) -> str | None:
    try:
        return orchestrator_stream(record)
    except ValueError:
        return None


def _local_brief_title_repo(record: Mapping[str, Any], catalog: Mapping[str, Any]) -> str | None:
    """Registry key of an opted-in private repository allowed to show its title line in the local brief alone."""
    allowed = snapshot_store.LOCAL_BRIEF_TITLE_REPOS
    if not allowed:
        return None
    raw_options = record.get("options")
    options: Mapping[str, Any] = raw_options if isinstance(raw_options, Mapping) else {}
    sources: tuple[Mapping[str, Any], ...] = (record, options)
    if record.get("ticket_source_private") is True or any(source.get("data_class") is not None for source in sources):
        return None
    by_slug = {slug.lower(): key for key, repo in catalog.items() for slug in repo.slugs if slug.isascii()}
    keys: set[str] = set()
    for source in sources:
        value = source.get("repo")
        if value is not None:
            if not isinstance(value, str) or value not in catalog:
                return None
            keys.add(value)
        for field_name in ("repository", "repository_id"):
            slug = source.get(field_name)
            if slug is None:
                continue
            if not isinstance(slug, str) or not slug.isascii() or slug.strip().lower() not in by_slug:
                return None
            keys.add(by_slug[slug.strip().lower()])
    if len(keys) != 1:
        return None
    (key,) = keys
    if key not in allowed:
        return None
    if (ticket := telemetry_emit.ticket_reference(record.get("ticket"))) not in (None, "none"):
        ticket_repo = by_slug.get(ticket.partition("#")[0].lower())
        if ticket_repo not in {key} and (ticket_repo is None or catalog[ticket_repo].authorized_visibility != PUBLIC):
            return None
    return key


def _task_pr_numbers(record: Mapping[str, Any], repo_slugs: frozenset[str]) -> list[int]:
    """Pull request numbers recorded on a public task for its own repository, in order without duplicates."""
    found: list[int] = []

    def add(raw: object) -> None:
        if type(raw) is int and 0 < raw < 1_000_000_000:
            if raw not in found:
                found.append(raw)
        elif isinstance(raw, str) and (match := _PR_REF_RE.fullmatch(raw.strip())) is not None:
            slug, num_text = match.group(1), match.group(2)
            if slug is not None and slug.lower() not in repo_slugs:
                return
            num = int(num_text)
            if num not in found:
                found.append(num)

    for field_name in ("delivery_prs", "opened_prs", "prs"):
        values = record.get(field_name)
        if isinstance(values, list):
            for entry in values:
                add(entry)
    add(record.get("delivery_pr"))
    return found


def _record_is_merged(record: Mapping[str, Any], pr_numbers: list[int]) -> bool:
    if not pr_numbers:
        return False
    msha = record.get("delivery_merge_sha")
    if isinstance(msha, str) and _SHA40_RE.fullmatch(msha):
        return True
    if panel_values.timestamp(record.get("delivery_merged_at")) is not None:
        return True
    per_pr = record.get("delivery_pr_merged_at")
    return isinstance(per_pr, Mapping) and any(panel_values.timestamp(v) is not None for v in per_pr.values())


def _review_title(record: Mapping[str, Any]) -> str:
    number = str(record.get("pr") or "").rpartition("#")[2].rpartition("/")[2]
    return f"Review of pull request #{number}" if number.isdecimal() else "Review"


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
    owner_waits = queue.owner_place_waits((ticket for ticket in waiting if ticket["waiter_alive"]), tasks_dir)
    for ticket in waiting:
        if (wait := owner_waits.get(ticket["run_nonce"])) is not None:
            ticket["owner_place"] = wait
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
        report = stored.document.get("running_work") if stored is not None else None  # an older release sends no such list
        if stored is None or not isinstance(report, dict) or freshness_from_age(now - stored.received_at_mono) != "fresh":
            unseen.append(name)
        else:
            reports.append((name, now - stored.received_at_mono, report))
    return reports, unseen


def _other_servers() -> list[str]:
    return [name if _publishable_placement_id(name) else "another server" for name in _placement_servers() or ()]


def _work_rows(*, tasks_dir: Path | None = None, for_peer: bool = False) -> Callable[..., dict[str, Any]]:
    """What a page may show of one task record: valid identifiers and its accounts, with the public card for :func:`_titled`."""
    catalog = cache(delegate_router._fleet_catalog)
    projects = config.monitor_projects()

    def row(
        record: Mapping[str, Any], *, review: bool, ended: bool = False, path: Path | None = None,
    ) -> dict[str, Any]:
        claimed = delegate_router._authoritative_task_repository(dict(record)) or record.get("repo")
        repos = catalog()
        if claimed in repos:  # a queue ticket holds the registry key alone
            claimed = repos[claimed].local_name
        shown = delegate_router._panel_task({**record, "repo": claimed}, catalog, projects)
        private = record_visibility(record, repos=repos) != PUBLIC
        card = record.get("ticket")
        repo_key = next(
            (key for key, repo in repos.items() if repo.local_name == shown["repo"] and repo.authorized_visibility == "public"),
            None,
        )
        title_repo = None if (for_peer or not private) else _local_brief_title_repo(record, repos)
        stream = None if (private or review) else _record_stream(record)
        may_read_order = (not private and not review and stream is None) or (title_repo is not None and not review)
        order_title = _order_title(path, record, tasks_dir=tasks_dir) if may_read_order else None
        base: dict[str, Any] = {
            **{name: shown[name] for name in ("task_id", "agent", "model", "observed_model", "project",
                                             "claude_account", "agy_account", "research_role")},
            "mode": panel_values.choice(record.get("mode"), {"read-only", "workspace-write", "orchestrator"}),
            **({name: shown.get(name) for name in ("change_audit_alert", "duration_s", "delivery_pr")}
               if ended and not private else {}),
            # The panel names the default account where the record names none.
            "codex_account": shown["codex_account"] if record.get("codex_account") is not None else None,
            "endpoint": panel_values.choice(record.get("provider"), {*OPENAI_ENDPOINTS, *GEMINI_ENDPOINTS}),
            # Only a public repository has a key here and its own name as the project; any other has a general label.
            "repository": repo_key,
            "title": _review_title(record) if review and not private else None,
            "card": card if isinstance(card, str) and not private else None, "private": private,
            "started_at": panel_values.timestamp(record.get("started_at")),
            "order_title": order_title if not private else (None if for_peer else order_title),
            "stream": stream,
        }
        if for_peer:
            return base
        repo_slugs = (
            frozenset(slug.lower() for slug in repos[repo_key].slugs if slug.isascii())
            if repo_key is not None and repo_key in repos
            else frozenset()
        )
        branches = (
            [b for b in dict.fromkeys((record.get("publish_branch"), record.get("worktree_branch")))
             if isinstance(b, str) and b and len(b) <= 512]
            if not private else []
        )
        pr_numbers = [] if (private or review or not repo_slugs) else _task_pr_numbers(record, repo_slugs)
        page = None if (private or review) else telemetry_emit.page_reference(record.get("page"))
        base.update({
            "_branches": branches,
            "_prs": pr_numbers,
            "_merged": False if (private or review) else _record_is_merged(record, pr_numbers),
            "_page": page,
            "_title_repo": title_repo,
        })
        return base

    return row


def _merged_pr_from_index(
    slug: str, task_id: str | None, branches: list[str], started_at: str | None,
) -> int | None:
    """Newest merged PR number from the branch report's PR index matching this task's branch after start."""
    with git_hygiene_router._pr_indexes_lock:
        index = git_hygiene_router._pr_indexes.get(slug.lower())
    if index is None:
        return None
    started = panel_values.parse_iso_datetime(started_at) if isinstance(started_at, str) else None
    branch_set = set(branches)
    with index.state:
        if not (index.ready and index.complete) or index.failure is not None:
            return None
        matches: list[int] = []
        for row in index.rows.values():
            if row.get("state") != "merged":
                continue
            head_ref = row.get("head_ref")
            if not isinstance(head_ref, str) or not head_ref:
                continue
            if branch_set:
                if head_ref not in branch_set:
                    continue
            elif not task_id or head_ref.rsplit("/", 1)[-1] != task_id:
                continue
            updated = panel_values.parse_iso_datetime(row.get("updated_at"))
            if started is not None and (updated is None or updated < started):
                continue
            num = row.get("number")
            if type(num) is int and 0 < num < 1_000_000_000:
                matches.append(num)
    return max(matches, default=None)


def _titled(ctx: MonitorContext) -> Callable[..., dict[str, Any]]:
    """Gives a row its plain title, progress and results, gated by GitHub's latest public confirmation.

    Title precedence: review (as today) -> area name from registry of area owners -> order's own H1 title ->
    open issue on the task's card -> None. Progress and results are filled only from stored readings and only
    while the task's repository is confirmed public.
    """
    from . import planning  # noqa: PLC0415  # lazy-ok: import cycle

    confirmed_pairs = git_hygiene_router.confirmed_public_by_key(ctx)
    confirmed = {key for key, _slug in confirmed_pairs}
    slug_by_key = {key: slug for key, slug in confirmed_pairs}
    stored = planning.stored_issues(ctx)
    areas = _area_names()

    open_by_branch: dict[tuple[str, str], list[dict[str, Any]]] = {}
    open_by_task: dict[tuple[str, str], list[dict[str, Any]]] = {}
    open_by_number: dict[tuple[str, int], dict[str, Any]] = {}
    display_slug_by_key: dict[str, str] = dict(slug_by_key)
    stored_prs = git_hygiene_router.stored_pull_requests(ctx, schedule_refresh=False)
    if stored_prs is not None and isinstance(stored_prs[0], dict):
        for repo_row in stored_prs[0].get("repositories") or ():
            if not isinstance(repo_row, Mapping) or repo_row.get("status") != "ok" or repo_row.get("private") is not False:
                continue
            rkey = repo_row.get("key")
            if not isinstance(rkey, str) or rkey not in confirmed:
                continue
            if isinstance(repo_slug := repo_row.get("repository"), str) and repo_slug:
                display_slug_by_key[rkey] = repo_slug
            for pr in repo_row.get("pull_requests") or ():
                if not isinstance(pr, Mapping):
                    continue
                pr_dict = dict(pr)
                num = pr_dict.get("number")
                if type(num) is int and 0 < num < 1_000_000_000:
                    open_by_number[(rkey, num)] = pr_dict
                head_branch = pr_dict.get("_head_branch")
                if isinstance(head_branch, str) and head_branch:
                    open_by_branch.setdefault((rkey, head_branch), []).append(pr_dict)
                task_ref = pr_dict.get("task_reference")
                if isinstance(task_ref, str) and task_ref:
                    open_by_task.setdefault((rkey, task_ref), []).append(pr_dict)

    def issue_title(card: str | None, repository: str | None) -> str | None:
        slug, _, number = (card or "").lower().partition("#")
        if stored is None or not number.isdecimal():
            return None
        open_issues = stored[0]
        slug = open_issues.aliases.get(slug, slug)
        if slug not in open_issues.public or open_issues.key_by_slug.get(slug) != repository:
            return None
        issue = open_issues.issues.get((slug, int(number)))
        return None if issue is None else issue.title

    def matched_open_pr(
        repo_key: str, task_id: str | None, branches: list[str], pr_numbers: list[int],
    ) -> dict[str, Any] | None:
        candidates: list[dict[str, Any]] = []
        for branch in branches:
            candidates.extend(open_by_branch.get((repo_key, branch), ()))
        if task_id:
            candidates.extend(open_by_task.get((repo_key, task_id), ()))
        for num in pr_numbers:
            if (pr := open_by_number.get((repo_key, num))) is not None:
                candidates.append(pr)
        valid = [pr for pr in candidates if type(pr.get("number")) is int]
        return max(valid, key=lambda pr: pr["number"], default=None)

    def pr_result(url: str, number: int) -> dict[str, str] | None:
        return {"kind": "pull_request", "url": url, "label": f"PR #{number}"} if _GITHUB_PR_URL_RE.fullmatch(url) else None

    def titled(row: dict[str, Any], *, mode: str = "cloud", result: str | None = None) -> dict[str, Any]:
        private = row["private"]
        repo_key = row["repository"]
        title_repo = row.get("_title_repo") if private else repo_key
        stream = row.get("stream")
        area_title = areas.get(stream) if isinstance(stream, str) else None
        order_title = row.get("order_title")
        if private:
            raw_title = order_title if isinstance(title_repo, str) else None
        else:
            raw_title = row["title"] or area_title or order_title or issue_title(row.get("card"), repo_key)
        title = _clean_brief_title(raw_title) if isinstance(raw_title, str) else None
        # The registry calls the repository public; its title waits until GitHub's last reading does too.
        title_allowed = snapshot_store.may_show_brief_title(title_repo, confirmed)
        withheld = title is not None and not title_allowed
        out: dict[str, Any] = {
            **{name: value for name, value in row.items() if name not in _INTERNAL_ROW_KEYS},
            "repository": title_repo if (private and title_allowed) else repo_key,
            "title": None if withheld else title,
            "title_withheld": withheld,
        }
        if mode not in ("running", "ended"):
            return out
        public_confirmed = not private and isinstance(repo_key, str) and repo_key in confirmed
        if not public_confirmed or (mode == "ended" and result in ("deferred", "not_started")):
            out["progress"] = None
            out["results"] = []
            return out
        is_review = bool(row.get("review"))
        state = row.get("state")
        if is_review:
            if mode == "running":
                out["progress"] = (
                    "waiting" if state == "waiting"
                    else "working" if state in ("starting", "working")
                    else None
                )
            else:
                out["progress"] = None
            out["results"] = []
            return out

        if not isinstance(repo_key, str):
            out["progress"] = None
            out["results"] = []
            return out
        task_id = row.get("task_id") if isinstance(row.get("task_id"), str) else None
        raw_branches = row.get("_branches")
        branches: list[str] = raw_branches if isinstance(raw_branches, list) else []
        raw_prs = row.get("_prs")
        pr_numbers: list[int] = raw_prs if isinstance(raw_prs, list) else []
        record_merged = bool(row.get("_merged"))
        display_slug = display_slug_by_key.get(repo_key, slug_by_key[repo_key])
        open_pr = matched_open_pr(repo_key, task_id, branches, pr_numbers)
        index_merged_num = (
            None if (record_merged or open_pr is not None)
            else _merged_pr_from_index(slug_by_key[repo_key], task_id, branches, row.get("started_at"))
        )

        # Build results from stored readings (deduplicated by URL).
        results: list[dict[str, str]] = []
        seen_urls: set[str] = set()

        def add_result(entry: dict[str, str] | None) -> None:
            if entry is not None and entry["url"] not in seen_urls:
                seen_urls.add(entry["url"])
                results.append(entry)

        if open_pr is not None:
            num = open_pr["number"]
            raw_url = open_pr.get("url")
            url = raw_url if isinstance(raw_url, str) else f"https://github.com/{display_slug}/pull/{num}"
            add_result(pr_result(url, num))
        for num in pr_numbers:
            add_result(pr_result(f"https://github.com/{display_slug}/pull/{num}", num))
        if index_merged_num is not None:
            add_result(pr_result(f"https://github.com/{display_slug}/pull/{index_merged_num}", index_merged_num))
        if isinstance(page_ref := row.get("_page"), str) and page_ref:
            add_result({"kind": "page", "url": f"/pages?page={page_ref}", "label": page_ref})

        # Derive progress strictly from verified state and stored PR readings.
        progress: str | None
        if record_merged:
            progress = "merged"
        elif open_pr is not None:
            ci = open_pr.get("ci")
            review_state = open_pr.get("review")
            if ci in ("failure", "error"):
                progress = "checks_failed"
            elif (mode == "running" and state == "in_review") or review_state in ("pending", "expected"):
                progress = "in_review"
            elif review_state == "success":
                progress = "approved"
            else:
                progress = "pull_request_open"
        elif index_merged_num is not None:
            progress = "merged"
        elif mode == "running":
            progress = (
                "waiting" if state == "waiting"
                else "in_review" if state == "in_review"
                else "working" if state in ("starting", "working")
                else None
            )
        else:
            progress = None

        out["progress"] = progress
        out["results"] = results
        return out

    return titled


def _store_work(
    active: Iterable[tuple[Path, dict[str, Any]]],
    queued: Iterable[dict[str, Any]],
    *,
    tasks_dir: Path | None = None,
    for_peer: bool = False,
) -> tuple[dict[str, dict[str, Any]], bool, bool]:
    """The rows of one task store by task, each with its ``parent``; whether all its records and all its tickets fit."""
    shown = _work_rows(tasks_dir=tasks_dir, for_peer=for_peer)

    def row(
        record: Mapping[str, Any], *, state: str, review: bool, parent: object, path: Path | None = None,
    ) -> dict[str, Any]:
        return {**shown(record, review=review, path=path), "state": state, "review": review,
                "parent": parent if isinstance(parent, str) else None, "limits": [], "server": _work_server(record)}

    items: dict[str, dict[str, Any]] = {}
    complete = queue_readable = True
    for path, record in active:
        try:
            state = _WORK_STATES.get(_delegate_state(record["status"], alive=_derived_task_status(record)[1], pid=record.get("pid")) or "", "gone")
            items[str(record.get("task_id") or path.stem)] = row(
                record, state=state, review=review_typed(record), parent=record.get("parent_task_id"), path=path)
        except (TypeError, ValueError, AttributeError):  # a field of the wrong type costs this row, not the others
            complete = False
    for start in queued:
        if start["task_id"] in items:
            continue
        try:
            item = row({**start, "started_at": start["queued_at"]}, state="waiting" if start["waiter_alive"] else "waiting_gone",
                       review=start["review"] is True, parent=start.get("submitter"))
            if not isinstance(start["limits"], list):
                raise TypeError("limits")
            item["limits"] = [limit for limit in start["limits"] if re.fullmatch(r"[a-z_]{1,64}", limit)]
            item.update(delegate_router._panel_owner_place(start.get("owner_place")))
            item["server"] = item["server"] if start["server"] else None
        except (TypeError, ValueError, AttributeError, KeyError):
            queue_readable = False
            continue
        items[start["task_id"]] = item
    return items, complete, queue_readable


def _own_active_records(tasks_dir: Path) -> tuple[list[tuple[Path, dict[str, Any]]], bool]:
    """Keep the reporter's contained reads on misses. The index filters hits only."""
    failures: set[Path] = set()

    def failed(path: Path, _error: OSError | ValueError) -> None:
        failures.add(path)

    def read(path: Path) -> dict[str, Any] | None:
        return delegate_router._read_task_state(str(path), tasks_dir=tasks_dir, raise_read_errors=True, retain=False)

    statuses = frozenset(delegate_router.ACTIVE_TASK_STATUSES)
    active = []
    for path, record in iter_indexed_task_records(
        tasks_dir, include_archive=False, strict=False, statuses=statuses, on_error=failed,
        inventory=TaskInventory(failed, read_hot_record=read),
    ):
        status = record.get("status")
        if not isinstance(status, str):
            failures.add(path)
        elif status in statuses:
            active.append((path, record))
    if tasks_dir in failures or not os.access(tasks_dir, os.R_OK | os.X_OK):
        raise OSError("unreadable task store")
    return active, not failures


def own_work() -> dict[str, Any] | None:
    """The running, starting and queued tasks of this server's own store for its report, or None when it is unreadable.

    The report goes to the main server alone, which looks up the titles. Private work has no card in it.
    """
    tasks_dir = delegate_router._tasks_dir()
    try:
        queued, _answered, tickets_readable = _queued_starts(tasks_dir)  # the queue first, as in running_work
        if collector_task_batch(tasks_dir) is not None:  # Never index a pinned projection against today's stat.
            records, records_readable = delegate_router.records_since(tasks_dir, 0.0)
            if records is None:
                return None
            active = [(path, rec) for path, rec, _ in records if rec["status"] in delegate_router.ACTIVE_TASK_STATUSES]
        else:
            if tasks_dir.is_symlink():
                return None
            active, records_readable = _own_active_records(tasks_dir)
        items, complete, queue_readable = _store_work(active, queued, tasks_dir=tasks_dir, for_peer=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return {
        "complete": records_readable and complete and len(items) <= MAX_WORKERS_PER_REPORT,
        "queue_readable": tickets_readable and queue_readable,
        "items": [{**item, "id": task_id} for task_id, item in list(items.items())[:MAX_WORKERS_PER_REPORT]],
    }


def running_work(ctx: MonitorContext) -> dict[str, Any]:
    """What every running, starting and queued task does on every server, each one below the task that started it.

    ``private`` marks work that no registered public repository covers and
    ``repository`` is the registry key, so this view is for the local-only brief: the workers route is open to public
    readers and never serves it. ``total`` counts running and starting tasks, ``waiting`` the starts that still wait;
    a row whose process is gone is in neither. ``complete`` and ``queue_readable`` speak of this server's own store;
    each entry of ``server_reports`` says whether that server's list is ``complete``.
    """
    tasks_dir = delegate_router._tasks_dir(ctx)
    # The queue first, then the records: a start that leaves the queue in between is then in the records, never in
    # neither. The collector's inventory is older than this read when another job pinned it, so a queue that changed
    # since then, or a start whose record it lacks, needs the records as they are now, read outside that inventory.
    queued, answered, tickets_readable = _queued_starts(tasks_dir)
    batch = collector_task_batch(tasks_dir)
    pinned_at = batch.started_at if batch is not None else None
    scan = delegate_router._active_snapshot_tasks(ctx)
    if batch is not None and pinned_at is not None and (
        _changed_at(tasks_dir / queue.DIRECTORY) >= pinned_at - _CLOCK_SLACK_S
        or answered - {str(record.get("task_id")) for _path, record in scan["active_records"] or ()}
    ):
        with batch.recheck_hot():
            scan = delegate_router._active_snapshot_tasks(ctx)
    active: list[tuple[Path, dict[str, Any]]] | None = scan["active_records"]
    items, complete, queue_readable = _store_work(active or (), queued, tasks_dir=tasks_dir)
    reports, unseen = _peer_reports(ctx)
    server_reports = []
    for server, age_s, report in reports:
        whole = report.get("complete") is True and report.get("queue_readable") is True
        rows = report.get("items")
        for given in rows if isinstance(rows, list) else (None,):
            try:
                peer = PeerWork.model_validate(given)
            except ValidationError:
                whole = False
                continue
            # A placed run is in both stores; one that this server has settled may still be in the last report.
            if peer.id not in items and not (tasks_dir / f"{peer.id}.json").exists():
                owner_place = (delegate_router._panel_owner_place(given.get("owner_place"))
                               if peer.state == "waiting" and peer.limits == ["queue_order"] and isinstance(given, dict) else {})
                items[peer.id] = {**peer.model_dump(exclude={"id"}), **owner_place,
                                  "server": None if peer.state in _QUEUED and peer.server is None else server}
        server_reports.append({"server": server, "age_s": age_s, "complete": whole})
    in_review = {item["parent"] for item in items.values() if item["review"] and item["state"] in _WORK_STATES.values()}
    for task_id in in_review & items.keys():
        if items[task_id]["state"] == "working":
            items[task_id]["state"] = "in_review"
    states, titled = [item["state"] for item in items.values()], _titled(ctx)
    return {
        "readable": active is not None, "complete": complete and not scan["coordinator_incomplete"],
        "queue_readable": tickets_readable and queue_readable, "unseen_servers": unseen,
        "server_reports": server_reports,
        "total": sum(state != "gone" and state not in _QUEUED for state in states), "waiting": states.count("waiting"),
        "items": _below_their_starter({task_id: titled(item, mode="running") for task_id, item in items.items()}),
    }


def _pull_request_of(slug: object, branch: str, started: datetime) -> tuple[bool, dict[str, Any] | None]:
    """Whether the pull requests of a repository were read in full, and the newest of one branch, open ones first.

    One that was closed before the agent started belongs to earlier work on a branch of that name. They come from the index that the branch report keeps, which also knows a branch that a merge deleted.
    """
    with git_hygiene_router._pr_indexes_lock:
        index = git_hygiene_router._pr_indexes.get(str(slug).lower())
    if index is None:
        return False, None
    with index.state:
        if not (index.ready and index.complete) or index.failure is not None:
            return False, None  # a part of the list, or an old one, tells neither that a branch has one nor that it has none
        rows = [
            row for row in index.rows.values() if row["head_ref"] == branch
            and (row["state"] == "open" or datetime.fromisoformat(row["updated_at"]) >= started)
        ]
    return True, max(rows, key=lambda row: (row["state"] == "open", row["number"]), default=None)


def cloud_work(ctx: MonitorContext) -> dict[str, Any]:
    """The cloud agents that were recorded at their start and have no merged or closed pull request yet.

    No server of ours sees such an agent run, so ``state`` tells only its last sign: ``started`` (its branch has no
    commit since), ``pushed`` (``seen_at`` is its last commit), ``in_review``, ``unread`` (its branch was not read) or
    ``overdue`` (past its time limit). ``branches_age_s`` is the greatest age of a branch reading. Titles are for the
    local-only brief, like those of :func:`running_work`.
    """
    now = datetime.now(UTC)
    try:
        records, unreadable = cloud_agents.recorded(now)
    except OSError:
        return {"readable": False, "unreadable": 0, "branches_age_s": None, "items": []}
    shown, titled = _work_rows(), _titled(ctx)
    items: list[dict[str, Any]] = []
    oldest: float | None = None
    for record in records:
        stored = git_hygiene_router.stored_repo_leftovers(ctx, record["repository"])
        report: dict[str, Any] = stored[0] if stored is not None and isinstance(stored[0], dict) else {}
        pulls_read, pull = _pull_request_of(report.get("repository"), record["branch"], record["started_at"])
        branches = report.get("remote_branches") if pulls_read else None
        if pull is not None and pull["state"] != "open":
            continue
        started, seen = record["started_at"], None
        if isinstance(branches, list):
            oldest = max(oldest or 0.0, (stored[1] if stored is not None else 0.0) + git_hygiene_router.LEFTOVERS_GITHUB_REFRESH_S)
            pushed = next((row["last_commit_at"] for row in branches if row["name"] == record["branch"]), None)
            commit = panel_values.parse_iso_datetime(pushed)
            seen = commit if commit is not None and commit > started else None  # an older one is where the branch began
        state = "in_review" if pull is not None else "unread" if not isinstance(branches, list) else (
            "overdue" if now > record["until"] else "pushed" if seen is not None else "started")
        row = shown({"task_id": record["task_id"], "agent": "claude", "model": record["model"], "claude_account": record["account"],
                     "repo": record["repository"], "started_at": started.isoformat()}, review=False)
        # Its record alone says in plain words what it works on; it goes only to public repositories.
        items.append({**titled({**row, "title": record["title"]}), "state": state, "seen_at": seen.isoformat() if seen is not None else None,
                      "pr": pull["number"] if pull is not None else None})
    return {"readable": True, "unreadable": unreadable, "branches_age_s": oldest, "items": items}


_ENDED_WINDOW = timedelta(hours=12)  # not-a-parameter: what the page calls the past hours
_ENDED_STATUSES = {"done", "cancelled", "failed", "timeout", "blocked", "crashed", "no_deliverable", "needs_finalize", "rate_limited"}
_FAILURE_CODES = ("refusal_reason", "never_started_reason", "timeout_code", "settle_cause")  # the most exact one first


def _failure_code(event: Mapping[str, Any]) -> str:
    """The code that the dispatcher recorded for a failure, as its event log publishes it, else the status it settled
    with. A task that says no more than that it failed is ``other``. The text of an error is never shown."""
    return next((str(event[name]) for name in _FAILURE_CODES if event.get(name)), "other" if event["status"] == "failed" else event["status"])


def ended_work(ctx: MonitorContext) -> dict[str, Any]:
    """What ended in the past hours, the latest first: one row per run, including deferred and refused starts.

    Like :func:`running_work` this is for the local-only brief. A stop on request is no failure, and neither is a
    coordinator's turn that handed over, which settles without a deliverable.
    While a record is on its way into the archive this raises ``BlockingIOError``: the last reading stays the best one.
    """
    tasks_dir, read_at = delegate_router._tasks_dir(ctx), datetime.now(UTC)
    since = (read_at - _ENDED_WINDOW).timestamp()
    found, complete = delegate_router.records_since(tasks_dir, since, archive=True)
    items: list[dict[str, Any]] = []
    shown, titled = _work_rows(tasks_dir=tasks_dir), _titled(ctx)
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
            if status not in _ENDED_STATUSES:
                raise ValueError(status)
            # The fleet breakdown also distinguishes a supervisor that actually launched.
            refused = display_status(record) == NEVER_STARTED
            if record.get("never_started_reason") is not None and not refused:
                raise ValueError("never_started_reason")
            pre_launch = refused and all(record.get(key) is None for key in NEVER_STARTED_LAUNCH_FIELDS)
            event = telemetry_emit.settlement_event(record) if pre_launch or status not in {"done", "cancelled"} else {}
            if "never_started_reason" in event.get("invalid_fields", ()):
                raise ValueError("never_started_reason")
            if pre_launch:
                result = "deferred" if event.get("admission_class") == "deferred" else "not_started"
                code = _failure_code(event)
            elif status == "cancelled":
                result, code = "stopped", None
            elif counts_as_lost_work(record, record_path=path):
                result, code = "failed", _failure_code(event)
            else:
                result, code = "finished", None
            row = titled(
                shown(record, review=review_typed(record), ended=True, path=path),
                mode="ended",
                result=result,
            )
            items.append({**row, "result": result, "code": code,
                          "ended_at": datetime.fromtimestamp(ended, UTC).isoformat()})
        except (TypeError, ValueError, AttributeError, OverflowError):  # a damaged field costs this task, not the others
            complete = False
    counts = Counter(item["result"] for item in items)
    return {
        "readable": found is not None, "complete": complete, "read_at": read_at.isoformat(), "window_hours": round(_ENDED_WINDOW.total_seconds() / 3600),
        "other_servers": _other_servers(), "total": counts["finished"] + counts["stopped"],
        "failed": counts["failed"], "deferred": counts["deferred"], "not_started": counts["not_started"],
        "items": sorted(items, key=lambda item: (item["ended_at"], item["task_id"] or ""), reverse=True),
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
