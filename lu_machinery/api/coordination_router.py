"""Read-only Monitor API surface for the parallel-agent ledger."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from lu_machinery.orchestration import agent_ledger

from .monitor_context import MonitorContext, get_ctx, resolve_context
from .runtime_router import local_body_read_refusal_response

router = APIRouter(tags=["coordination"])


def _state_root(ctx: MonitorContext | None = None) -> Path:
    return resolve_context(ctx).roots.state_root


@router.get("/tasks/{task_id}")
async def coordination_task(
    task_id: str,
    request: Request,
    ctx: MonitorContext = Depends(get_ctx),
):
    """One coordination ledger task, for local callers only.

    Ledger tasks have no visibility proof. Check the caller before looking up the task.
    """
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal

    try:
        task = await asyncio.to_thread(agent_ledger.get_task, _state_root(ctx), task_id)
    except agent_ledger.LedgerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
    return task
