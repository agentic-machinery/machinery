"""Monitor occupancy: opaque host_id plus occupants, reusing atlas load cache.

Sibling of ``GET /api/atlas-jobs/load`` — one occupancy board, no second probe
path. Canonical SSH aliases never appear as JSON keys. Map them with
``MONITOR_OCCUPANCY_HOST_IDS`` (``alias=opaque-id,...``). Occupants come from
the atlas-job registry, the cached job unit, local session-stream driver
leases, and optional occupancy markers.
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import config
from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.api.occupancy_local import OccupancyRead, read_markers, read_session_streams
from lu_machinery.api.occupancy_sanitize import RETIRED_HOST_IDS
from lu_machinery.api.occupancy_sanitize import occupant as _occupant
from lu_machinery.api.occupancy_sanitize import opaque_host_id as _opaque_host_id
from lu_machinery.api.product_contribution import atlas_provider
from lu_machinery.api.project_state_store import (
    REPORT_TTL_SECONDS,
    ReportStore,
    all_weekly_lanes_at_or_over_pace,
    any_lane_under_weekly_pace,
    get_freshest_lane_usage,
)
from lu_machinery.api.runtime_router import local_body_read_refusal_response

router = APIRouter(tags=["occupancy"])

OCCUPANCY_SCHEMA = "monitor-occupancy.v1"
_LOAD_METRIC_KEYS = ("cpu_count", "loadavg", "mem", "disk")
_FOUNDRY_AGENTS = frozenset({"foundry", "evidence-compiler"})
_FOUNDRY_TASK_IDS = frozenset({"ukrainian-data-foundry", "phase3-cycle007-evidence-compiler"})


# Default glance: one production Linux host + Mac observer. ``host-job`` is a
# retired batch-host role (see occupancy_sanitize.RETIRED_HOST_IDS): it is
# never a glance row, and a MONITOR_OCCUPANCY_HOST_IDS mapping that still
# points a canonical alias at it cannot resurrect it — parse_host_id_map
# drops the entry outright.
DEFAULT_GLANCE_HOST_IDS = ("host-teacher",)
# Back-compat alias: callers that enumerate the default glance use this name.
DEFAULT_HOST_IDS = DEFAULT_GLANCE_HOST_IDS
# Production Linux opaque id (empty-map API host fills this row in-process).
PRODUCTION_LINUX_HOST_ID = DEFAULT_GLANCE_HOST_IDS[0]
# Queryable defaults besides whatever the env map contributes.
QUERYABLE_DEFAULT_HOST_IDS = frozenset({PRODUCTION_LINUX_HOST_ID})
MAC_OPERATOR_HOST_ID = "mac-operator"
_BURN_SOURCE_NAMES = ("atlas_job", "driver", "foundry", "service")
_BURN_SOURCE_STATES = frozenset({"active", "clear", "unknown"})
EMPTY_HOST_IDLE_THRESHOLD_S = 15 * 60
_BOOT_MONO = time.monotonic()
_IDLE_LOCK = threading.Lock()
_idle_since_mono: dict[str, float] = {}
_ever_had_activity: dict[str, bool] = {}


@dataclass(frozen=True)
class OccupancySnapshot:
    """Immutable per-request inputs shared across every host shape."""

    host_id_map: dict[str, str]
    now_mono: float
    now: datetime


def reset_empty_host_tracking() -> None:
    """Test helper: clear idle-since memo state."""
    with _IDLE_LOCK:
        _idle_since_mono.clear()
        _ever_had_activity.clear()


def _idle_duration_s(host_id: str, idle_or_empty: bool, *, now_mono: float) -> float:
    with _IDLE_LOCK:
        if not idle_or_empty:
            _idle_since_mono.pop(host_id, None)
            _ever_had_activity[host_id] = True
            return 0.0
        if host_id not in _idle_since_mono:
            _idle_since_mono[host_id] = now_mono if _ever_had_activity.get(host_id) else _BOOT_MONO
        return max(0.0, now_mono - _idle_since_mono[host_id])


def _empty_host_attention_item(
    host_id: str,
    *,
    now_mono: float,
    now: datetime | None = None,
    report_store: ReportStore | None = None,
) -> str | None:
    freshest = get_freshest_lane_usage(now_mono=now_mono, store=report_store)
    if freshest is None or freshest.age_s > REPORT_TTL_SECONDS:
        return f"empty_host_unknown_capacity:{host_id}"
    if any_lane_under_weekly_pace(freshest.lanes, now=now):
        return f"empty_host_underused:{host_id}"
    if all_weekly_lanes_at_or_over_pace(freshest.lanes, now=now):
        return None
    return f"empty_host_unknown_capacity:{host_id}"


def _evaluate_attention(
    hosts: dict[str, Any],
    *,
    now_mono: float | None = None,
    now: datetime | None = None,
    report_store: ReportStore | None = None,
) -> list[str]:
    stamp = time.monotonic() if now_mono is None else now_mono
    clock = now or datetime.now(UTC)
    attention: list[str] = []
    for host_id, host in hosts.items():
        if host.get("status") == "unavailable":
            continue
        if not host.get("idle_or_empty"):
            _idle_duration_s(host_id, False, now_mono=stamp)
            continue
        idle_s = _idle_duration_s(host_id, True, now_mono=stamp)
        if idle_s < EMPTY_HOST_IDLE_THRESHOLD_S:
            continue
        item = _empty_host_attention_item(
            host_id, now_mono=stamp, now=clock, report_store=report_store
        )
        if item is not None:
            attention.append(item)
    return attention


def _unavailable_load_entry(*, now: datetime | None = None) -> dict[str, Any]:
    clock = now or datetime.now(UTC)
    return {
        "status": "unavailable",
        "error": "unreachable",
        "observed_at": clock.isoformat().replace("+00:00", "Z"),
        "age_seconds": 0.0,
    }


def fills_in_process_api_host(opaque: str, mapping: dict[str, str]) -> bool:
    """True when empty-map Linux API should collect this glance row locally."""
    if mapping:
        return False
    if opaque != PRODUCTION_LINUX_HOST_ID:
        return False
    return sys.platform != "darwin"


def _in_process_load_run_root() -> Path:
    """Disk root for in-process load. Prefer ATLAS_RUN_ROOT; else checkout.

    The API systemd unit does not set ``ATLAS_RUN_ROOT``. ``collect_host_load``
    only uses the path for local disk_usage, so the Monitor checkout is a safe
    checkout-mode default — never call the Atlas job runner's ``_run_root()`` here.
    """
    override = os.environ.get("ATLAS_RUN_ROOT", "").strip()
    if override:
        return Path(override)
    return Path(config.PROJECT_ROOT)


def _in_process_api_host_load(*, now: datetime | None = None) -> dict[str, Any]:
    """Collect load for the empty-map production Linux glance row (no SSH)."""
    clock = now or datetime.now(UTC)
    atlas = atlas_provider()
    if atlas is None:
        return _unavailable_load_entry(now=clock)
    try:
        metrics = atlas.collect_host_load(run_root=_in_process_load_run_root())
    except Exception:
        return _unavailable_load_entry(now=clock)
    if not isinstance(metrics, dict):
        return _unavailable_load_entry(now=clock)
    shaped: dict[str, Any] = {
        "status": "fresh",
        "observed_at": clock.isoformat().replace("+00:00", "Z"),
        "age_seconds": 0.0,
    }
    shaped.update(metrics)
    return shaped


def _load_entry_for_selected(
    opaque: str,
    canonical: str | None,
    *,
    mapping: dict[str, str],
    fresh: bool,
    now: datetime,
) -> dict[str, Any]:
    atlas = atlas_provider()
    if canonical is not None and atlas is not None:
        try:
            return atlas.host_load_entry(canonical, fresh=fresh)
        except LookupError:
            # The registry-only provider raises this: the host-load cache
            # belongs to the product routes, which this app did not mount.
            return _unavailable_load_entry(now=now)
    if canonical is not None:
        return _unavailable_load_entry(now=now)
    if fills_in_process_api_host(opaque, mapping):
        return _in_process_api_host_load(now=now)
    return _unavailable_load_entry(now=now)


async def _load_entry_for_selected_async(
    opaque: str,
    canonical: str | None,
    *,
    mapping: dict[str, str],
    fresh: bool,
    now: datetime,
) -> dict[str, Any]:
    atlas = atlas_provider()
    if canonical is not None and atlas is not None:
        try:
            return await atlas.host_load_entry_async(canonical, fresh=fresh)
        except LookupError:
            # See _load_entry_for_selected: no product routes, no host-load cache.
            return _unavailable_load_entry(now=now)
    if canonical is not None:
        return _unavailable_load_entry(now=now)
    if await asyncio.to_thread(fills_in_process_api_host, opaque, mapping):
        return await asyncio.to_thread(_in_process_api_host_load, now=now)
    return _unavailable_load_entry(now=now)


def parse_host_id_map(raw: str | None = None) -> dict[str, str]:
    """Parse ``canonical=opaque`` pairs. Drop anything that is not opaque.

    ``_opaque_host_id`` also rejects retired ids (``RETIRED_HOST_IDS``, e.g.
    ``host-job``), so a mapping like ``atlas-runner=host-job`` is dropped
    outright — a retired role can never be resurrected via env mapping.
    """
    text = (raw if raw is not None else os.environ.get("MONITOR_OCCUPANCY_HOST_IDS", "")).strip()
    mapping: dict[str, str] = {}
    if not text:
        return mapping
    atlas = atlas_provider()
    for part in text.split(","):
        item = part.strip()
        if not item or "=" not in item:
            continue
        canonical_raw, opaque_raw = item.split("=", 1)
        canonical = atlas.canonical_host(canonical_raw.strip()) if atlas is not None else canonical_raw.strip()
        opaque = opaque_raw.strip().lower()
        if not _opaque_host_id(opaque):
            continue
        mapping[canonical] = opaque
    return mapping


def _build_snapshot(
    *,
    host_id_map: dict[str, str] | None = None,
    now_mono: float | None = None,
    now: datetime | None = None,
) -> OccupancySnapshot:
    stamp = time.monotonic() if now_mono is None else now_mono
    return OccupancySnapshot(
        host_id_map=dict(host_id_map if host_id_map is not None else parse_host_id_map()),
        now_mono=stamp,
        now=now or datetime.now(UTC),
    )


def _read_occupants_from_registry(
    canonical: str,
) -> tuple[list[dict[str, str | None]], bool]:
    occupants: list[dict[str, str | None]] = []
    seen: set[tuple[str, str, str]] = set()
    atlas = atlas_provider()
    if atlas is None:
        return [], False
    try:
        rows = atlas.list_registry()
    except Exception:
        return [], False
    for row in rows:
        if not isinstance(row, dict):
            continue
        if atlas.canonical_host(row.get("host")) != canonical:
            continue
        state = str(row.get("state") or "")
        if state not in {"running", "queued", "submitted", "needs_finalize"}:
            continue
        raw_plan = row.get("plan")
        plan = raw_plan if isinstance(raw_plan, dict) else {}
        occupant = _occupant(
            kind="job",
            agent=row.get("agent") or plan.get("agent"),
            task_id=row.get("id"),
            epic=row.get("epic") or plan.get("epic"),
        )
        if occupant is None:
            continue
        key = (occupant["kind"] or "", occupant["task_id"] or "", occupant.get("instance_id") or "")
        if key in seen:
            continue
        seen.add(key)
        occupants.append(occupant)
    return occupants, True


def _occupants_from_job_unit(canonical: str, load_entry: dict[str, Any]) -> list[dict[str, str | None]]:
    del canonical
    job_unit = load_entry.get("job_unit")
    if not isinstance(job_unit, dict):
        return []
    job_id = job_unit.get("job_id")
    occupant = _occupant(kind="job", task_id=job_id)
    return [occupant] if occupant is not None else []


def _merge_occupants(*groups: list[dict[str, str | None]]) -> list[dict[str, str | None]]:
    merged: list[dict[str, str | None]] = []
    seen: set[tuple[str, ...]] = set()
    for group in groups:
        for occupant in group:
            kind = occupant["kind"] or ""
            key = (
                kind,
                occupant["task_id"] or "",
                "" if kind == "job" else (occupant.get("epic") or ""),
                occupant.get("instance_id") or "",
                occupant.get("session_id") or "",
                occupant.get("agent") or "",
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(occupant)
    return merged


def _safe_age(value: Any) -> float:
    try:
        age = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(age):
        return 0.0
    return round(max(0.0, age), 2)


def _source_state(*, readable: bool, occupants: list[dict[str, str | None]], active: bool = False) -> str:
    if not readable:
        return "unknown"
    state = "active" if active or occupants else "clear"
    return state if state in _BURN_SOURCE_STATES else "unknown"


def _atlas_load_is_active(load_entry: dict[str, Any]) -> bool:
    job_unit = load_entry.get("job_unit")
    if isinstance(job_unit, dict):
        try:
            if int(job_unit.get("active_count") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    loadavg = load_entry.get("loadavg")
    if isinstance(loadavg, list) and loadavg:
        try:
            return float(loadavg[0]) >= 1.0
        except (TypeError, ValueError, IndexError):
            return False
    return False


def _atlas_job_read(
    canonical: str | None,
    load_entry: dict[str, Any],
) -> tuple[list[dict[str, str | None]], dict[str, Any]]:
    if canonical is None:
        registry_occupants: list[dict[str, str | None]] = []
        registry_readable = False
    else:
        registry_occupants, registry_readable = _read_occupants_from_registry(canonical)
    job_unit_occupants = _occupants_from_job_unit(canonical or "", load_entry)
    occupants = _merge_occupants(registry_occupants, job_unit_occupants)
    load_readable = str(load_entry.get("status") or "") in {"fresh", "stale"}
    readable = registry_readable and load_readable
    source = {
        "state": _source_state(
            readable=readable,
            occupants=occupants,
            active=_atlas_load_is_active(load_entry),
        ),
        "observation_age_s": _safe_age(load_entry.get("age_seconds")),
    }
    return occupants, source


def _local_source_payload(
    read: OccupancyRead,
    *,
    occupants: list[dict[str, str | None]] | None = None,
) -> dict[str, Any]:
    source_occupants = read.occupants if occupants is None else occupants
    return {
        "state": _source_state(readable=read.readable, occupants=source_occupants),
        "observation_age_s": _safe_age(read.observation_age_s),
    }


def _is_foundry_occupant(occupant: dict[str, str | None]) -> bool:
    return occupant.get("agent") in _FOUNDRY_AGENTS or occupant.get("task_id") in _FOUNDRY_TASK_IDS


def _burn_state(burn_sources: dict[str, dict[str, Any]]) -> str:
    states = {str(source.get("state")) for source in burn_sources.values()}
    if "active" in states:
        return "active"
    if "unknown" in states:
        return "unknown"
    return "idle"


def _shape_host(
    host_id: str,
    load_entry: dict[str, Any],
    occupants: list[dict[str, str | None]],
    burn_state: str,
    burn_sources: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    status = str(load_entry.get("status") or "unavailable")
    valid_status = status if status in {"fresh", "stale", "unavailable"} else "unavailable"
    ai_seats: list[str] = []
    for o in occupants:
        agent = o.get("agent")
        if agent and agent not in ai_seats:
            ai_seats.append(str(agent))
    shaped: dict[str, Any] = {
        "host_id": host_id,
        "status": valid_status,
        "observed_at": load_entry.get("observed_at"),
        "age_seconds": load_entry.get("age_seconds", 0.0),
        "occupants": occupants,
        "occupant_count": len(occupants),
        "ai_seats": ai_seats,
        "burn_state": burn_state,
        "burn_sources": burn_sources,
        "idle_or_empty": burn_state == "idle",
    }
    if shaped["status"] == "unavailable":
        shaped["error"] = "unreachable"
        return shaped
    for key in _LOAD_METRIC_KEYS:
        if key in load_entry:
            shaped[key] = load_entry[key]
    return shaped


def _selected_hosts(
    host_id: str | None,
    *,
    snapshot: OccupancySnapshot,
) -> dict[str, str | None]:
    if host_id in RETIRED_HOST_IDS:
        # Belt-and-suspenders: parse_host_id_map already drops a mapping onto
        # a retired id, so `reverse` never has one. Reject the query directly
        # too, in case a caller ever builds a snapshot without going through
        # parse_host_id_map.
        raise HTTPException(status_code=400, detail="unknown host_id")

    mapping = snapshot.host_id_map
    reverse = {
        opaque: canonical for canonical, opaque in mapping.items() if opaque not in RETIRED_HOST_IDS
    }
    if host_id is not None:
        if host_id == MAC_OPERATOR_HOST_ID:
            return {host_id: None}
        if host_id in reverse:
            return {host_id: reverse[host_id]}
        if host_id in QUERYABLE_DEFAULT_HOST_IDS:
            return {host_id: reverse.get(host_id)}
        raise HTTPException(status_code=400, detail="unknown host_id")

    selected: dict[str, str | None] = {}
    for default_id in DEFAULT_GLANCE_HOST_IDS:
        selected[default_id] = reverse.get(default_id)
    for opaque, canonical in reverse.items():
        if opaque not in selected:
            selected[opaque] = canonical
    # Always keep the Mac glance row. Its load stays unknown unless a later
    # occupant/load source exists.
    selected[MAC_OPERATOR_HOST_ID] = None
    return selected


def _burn_sources_for_host(
    *,
    atlas_source: dict[str, Any],
    driver_read: OccupancyRead,
    marker_read: OccupancyRead,
    foundry_occupants: list[dict[str, str | None]],
    service_occupants: list[dict[str, str | None]],
) -> dict[str, dict[str, Any]]:
    return dict(
        zip(
            _BURN_SOURCE_NAMES,
            (
                atlas_source,
                _local_source_payload(driver_read),
                _local_source_payload(marker_read, occupants=foundry_occupants),
                _local_source_payload(marker_read, occupants=service_occupants),
            ),
            strict=True,
        )
    )


def _payload_from_entries(
    selected: dict[str, str | None],
    load_entries: dict[str, dict[str, Any]],
    *,
    snapshot: OccupancySnapshot,
) -> dict[str, Any]:
    hosts: dict[str, Any] = {}
    mapping = snapshot.host_id_map
    for opaque, canonical in selected.items():
        load_entry = load_entries.get(opaque) or _unavailable_load_entry(now=snapshot.now)
        if canonical is None and fills_in_process_api_host(opaque, mapping):
            # Empty-map API host: no remote registry key; load is local.
            # Do not treat whole-machine loadavg as atlas_job burn — that signal
            # is for remote atlas runners with SSH load samples.
            # Match remote atlas_job honesty: unavailable/failed load => unknown,
            # never clear (which would imply a readable idle glance).
            atlas_occupants: list[dict[str, str | None]] = []
            load_readable = str(load_entry.get("status") or "") in {"fresh", "stale"}
            job_unit = load_entry.get("job_unit")
            job_active = False
            if isinstance(job_unit, dict):
                try:
                    job_active = int(job_unit.get("active_count") or 0) > 0
                except (TypeError, ValueError):
                    job_active = False
            atlas_source = {
                "state": _source_state(
                    readable=load_readable,
                    occupants=atlas_occupants,
                    active=job_active,
                ),
                "observation_age_s": _safe_age(load_entry.get("age_seconds")),
            }
        else:
            atlas_occupants, atlas_source = _atlas_job_read(canonical, load_entry)
        driver_read = read_session_streams(
            host_id=opaque,
            mapping=mapping,
            selected=selected,
            now=snapshot.now,
        )
        marker_read = read_markers(host_id=opaque, now=snapshot.now)
        groups = [atlas_occupants, driver_read.occupants, marker_read.occupants]
        occupants = _merge_occupants(*groups)
        foundry_occupants = [
            occupant for occupant in marker_read.occupants if _is_foundry_occupant(occupant)
        ]
        service_occupants = [
            occupant for occupant in marker_read.occupants if not _is_foundry_occupant(occupant)
        ]
        burn_sources = _burn_sources_for_host(
            atlas_source=atlas_source,
            driver_read=driver_read,
            marker_read=marker_read,
            foundry_occupants=foundry_occupants,
            service_occupants=service_occupants,
        )
        hosts[opaque] = _shape_host(
            opaque,
            load_entry,
            occupants,
            _burn_state(burn_sources),
            burn_sources,
        )

    return {
        "schema": OCCUPANCY_SCHEMA,
        "observed_at": snapshot.now.isoformat().replace("+00:00", "Z"),
        "hosts": hosts,
    }


def _finalize_payload(
    payload: dict[str, Any],
    *,
    snapshot: OccupancySnapshot,
    report_store: ReportStore | None = None,
) -> dict[str, Any]:
    payload["attention"] = _evaluate_attention(
        payload.get("hosts", {}),
        now_mono=snapshot.now_mono,
        now=snapshot.now,
        report_store=report_store,
    )
    return payload


def occupancy_payload(
    *,
    host_id: str | None = None,
    fresh: bool = False,
    ctx: MonitorContext | None = None,
) -> dict[str, Any]:
    """Build the synchronous cache-only payload for non-HTTP callers."""
    report_store = None if ctx is None else ctx.stores.report_store
    snapshot = _build_snapshot()
    selected = _selected_hosts(host_id, snapshot=snapshot)
    load_entries: dict[str, dict[str, Any]] = {}
    for opaque, canonical in selected.items():
        load_entries[opaque] = _load_entry_for_selected(
            opaque,
            canonical,
            mapping=snapshot.host_id_map,
            fresh=fresh,
            now=snapshot.now,
        )
    return _finalize_payload(
        _payload_from_entries(selected, load_entries, snapshot=snapshot),
        snapshot=snapshot,
        report_store=report_store,
    )


async def _occupancy_payload_async(
    *,
    host_id: str | None = None,
    fresh: bool = False,
    ctx: MonitorContext | None = None,
) -> dict[str, Any]:
    report_store = None if ctx is None else ctx.stores.report_store
    snapshot = await asyncio.to_thread(_build_snapshot)
    selected = _selected_hosts(host_id, snapshot=snapshot)
    tasks = []
    keys = []
    for opaque, canonical in selected.items():
        keys.append(opaque)
        tasks.append(
            _load_entry_for_selected_async(
                opaque,
                canonical,
                mapping=snapshot.host_id_map,
                fresh=fresh,
                now=snapshot.now,
            )
        )

    entries = await asyncio.gather(*tasks)
    load_entries = dict(zip(keys, entries, strict=True))
    return await asyncio.to_thread(lambda: _finalize_payload(
        _payload_from_entries(selected, load_entries, snapshot=snapshot),
        snapshot=snapshot,
        report_store=report_store,
    ))


@router.get("")
async def occupancy(
    request: Request,
    host_id: str | None = Query(default=None),
    fresh: bool = False,
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    # ``fresh`` reruns the host-load probe, so only a caller the shared local
    # guard accepts may ask for it; any other caller gets that guard's 403.
    if fresh and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    payload = await _occupancy_payload_async(host_id=host_id, fresh=fresh, ctx=ctx)
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
