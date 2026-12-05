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
from lu_machinery.api.state_helpers import SWR_DORMANT_READ_WAIT_S, PeriodicSnapshot

# Each refresh stats every hot task record; 2 s made this informational panel
# a standing share of the Monitor's background CPU while it was open (#1965).
WORKERS_SNAPSHOT_REFRESH_S = 5.0
WORKERS_SNAPSHOT_STALE_AFTER_S = 30.0


def _collect_snapshots(ctx: MonitorContext) -> dict[str | None, dict[str, Any]]:
    payloads: dict[str | None, dict[str, Any]] = {}
    workers_collect._build_workers_payload(
        tasks_dir=delegate_router._tasks_dir(ctx),
        session_db=ctx.roots.session_streams_db_path,
        presence_store=ctx.stores.presence_store,
        report_store=ctx.stores.report_store,
        host_payloads=payloads,
    )
    return payloads


def workers_snapshot(ctx: MonitorContext) -> PeriodicSnapshot[dict[str | None, dict[str, Any]]]:
    snapshot: PeriodicSnapshot[dict[str | None, dict[str, Any]]] = ctx.runtime.get_or_create_derived(
        "fleet-workers-snapshot",
        lambda: PeriodicSnapshot(
            lambda: _collect_snapshots(ctx), WORKERS_SNAPSHOT_REFRESH_S,
            # An informational panel: a read stays inside its 1 s budget.
            dormant_wait_s=SWR_DORMANT_READ_WAIT_S,
        ),
    )
    return snapshot


@asynccontextmanager
async def _workers_lifespan(app):
    async with workers_snapshot(app.state.ctx).lifespan():
        yield


router = APIRouter(prefix="/workers/v1", tags=["fleet-workers"], lifespan=_workers_lifespan)


@router.get("")
def get_workers(
    host_id: str | None = Query(default=None),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    snapshots, age = workers_snapshot(ctx).read()
    payload = copy.deepcopy(snapshots.get(host_id, snapshots[""]))
    return JSONResponse(
        content=payload,
        headers={
            **panel_values.snapshot_headers(age, WORKERS_SNAPSHOT_STALE_AFTER_S),
            "X-Workers-Schema": WORKERS_SCHEMA,
        },
    )
