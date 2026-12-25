"""Read-only fleet worker map route."""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from lu_machinery.api import delegate_router, panel_values
from lu_machinery.api import fleet_workers_collect as workers_collect
from lu_machinery.api.fleet_workers_collect import WORKERS_SCHEMA
from lu_machinery.api.fleet_workers_collect import workers_payload as workers_payload
from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.api.project_state_router import get_cached_local_document
from lu_machinery.api.snapshot_store import read_periodic_snapshot_in_snapshot_mode
from lu_machinery.api.state_helpers import PeriodicSnapshot

# Each refresh stats every hot task record; 2 s made this informational panel
# a standing share of the Monitor's background CPU while it was open (#1965).
# Local project-state cache holds up to ~20-45 s and the browser polls every 30 s,
# so 90 s prevents false STALE between refreshes while flagging a stopped source in 1.5 min.
WORKERS_SNAPSHOT_REFRESH_S = 5.0
WORKERS_SNAPSHOT_STALE_AFTER_S = 90.0
# Where the snapshot keeps ``running_work``, ``ended_work`` and ``cloud_work``, whose titles are for the local-only brief. Not strings,
# so no ``host_id`` query of the public route can name them.
RUNNING_WORK = ("running_work",)
ENDED_WORK = ("ended_work",)
CLOUD_WORK = ("cloud_work",)


def _collect_snapshots(ctx: MonitorContext) -> dict[Any, dict[str, Any]]:
    payloads: dict[Any, dict[str, Any]] = {}
    workers_collect._build_workers_payload(
        tasks_dir=delegate_router._tasks_dir(ctx),
        session_db=ctx.roots.session_streams_db_path,
        report_store=ctx.stores.report_store,
        host_payloads=payloads,
    )
    local_ids = workers_collect._self_host_ids() - {workers_collect.UNATTRIBUTED_HOST_ID}
    local_reports = {host_id: get_cached_local_document(host_id) for host_id in local_ids}
    for payload in payloads.values():
        for host in payload["hosts"]:
            # The worker scan has its own freshness. Preserve the v1 project
            # freshness fields and counts for existing consumers.
            host["worker_freshness"] = host["freshness"]
            snapshot = local_reports.get(host["host_id"])
            if snapshot is not None:
                host["freshness"] = snapshot.freshness
                host["age_s"] = snapshot.age_s
        workers_collect.reconcile_worker_counts(payload)
    payloads[RUNNING_WORK] = workers_collect.running_work(ctx)
    payloads[CLOUD_WORK] = workers_collect.cloud_work(ctx)
    try:
        payloads[ENDED_WORK] = workers_collect.ended_work(ctx)
    except BlockingIOError:  # keep the last one, which has its own time
        if (last := stored_work(ctx, ENDED_WORK)) is not None:
            payloads[ENDED_WORK] = last[0]
    return payloads


def workers_snapshot(ctx: MonitorContext) -> PeriodicSnapshot[dict[Any, dict[str, Any]]]:
    snapshot: PeriodicSnapshot[dict[Any, dict[str, Any]]] = ctx.runtime.get_or_create_derived(
        "fleet-workers-snapshot",
        lambda: PeriodicSnapshot(lambda: _collect_snapshots(ctx), WORKERS_SNAPSHOT_REFRESH_S),
    )
    return snapshot


def stored_work(ctx: MonitorContext, which: tuple[str]) -> tuple[dict[str, Any], float] | None:
    """The last reading under one of these three keys and its age, for the local-only brief; starts nothing."""
    stored = workers_snapshot(ctx).read_stored(wake=False)
    return None if stored is None or which not in stored[0] else (stored[0][which], stored[1])


@asynccontextmanager
async def _workers_lifespan(app):
    if getattr(app.state, "disable_background_loops", False) or getattr(app.state, "snapshot_mode", "legacy") == "snapshot":
        yield
        return
    async with workers_snapshot(app.state.ctx).lifespan():
        yield


router = APIRouter(prefix="/workers/v1", tags=["fleet-workers"], lifespan=_workers_lifespan)


@router.get("")
def get_workers(
    host_id: str | None = Query(default=None),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    snapshots, age = read_periodic_snapshot_in_snapshot_mode(ctx, workers_snapshot(ctx))
    payload = copy.deepcopy(snapshots.get(host_id, snapshots[""]))
    return JSONResponse(
        content=payload,
        headers={
            **panel_values.snapshot_headers(age, WORKERS_SNAPSHOT_STALE_AFTER_S),
            "X-Workers-Schema": WORKERS_SCHEMA,
        },
    )
