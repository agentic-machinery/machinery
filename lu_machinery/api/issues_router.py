"""Issues API router: stream hygiene and the daily upkeep report.

Mounted at /api/issues in main.py.

Endpoints:
    GET /api/issues/streams     Issue-stream hygiene report
    GET /api/issues/upkeep      Newest daily issue-upkeep report (#2205), local callers only

Read-only. No request waits on GitHub: both serve files that other processes write.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.hygiene import issue_upkeep
from lu_machinery.orchestration import issue_stream_audit as audit

from .monitor_context import MonitorContext, get_ctx, resolve_context
from .runtime_router import local_body_read_refusal_response

logger = logging.getLogger(__name__)

router = APIRouter(tags=["issues"])


@router.get("/streams")
async def issues_streams(
    request: Request,
    fresh: bool = Query(False, description="Schedule a refresh instead of only serving the cache."),
):
    """Issue-stream hygiene report (#4708) — orphans, multi-homed, pending links.

    Serves ``batch_state/issue_stream_audit.json`` written by
    ``scripts/orchestration/issue_stream_audit.py``. ``?fresh=true`` is an
    idempotent scheduling hint: the request returns immediately while one
    detached, single-flight worker performs the network audit. Registry:
    ``scripts/config/issue_streams.yaml``. Because it starts that audit, only a
    caller the shared local guard accepts may ask for it; any other caller gets
    that guard's 403.
    """
    if fresh and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal

    def _load() -> dict[str, Any]:
        try:
            report = audit.read_cache(max_age_s=3600)
            stale = None if report is not None else audit.read_cache(max_age_s=7 * 24 * 3600)

            # A default fresh-cache read is strictly cache-only. Explicit
            # ``fresh=true``, stale fallback, and no-cache all use the same
            # detached scheduler; no live GitHub work is request-bound.
            state = (
                audit.schedule_refresh(force=fresh)
                if fresh or report is None
                else audit.read_refresh_state()
            )

            if report is not None:
                payload = _strip_private_index(report)
            elif stale is not None:
                payload = {**_strip_private_index(stale), "stale": True}
            else:
                payload = {"status": "no-cache", "ok": None}
            return _with_refresh(payload, state)
        except Exception:  # degrade without exposing raw exception text
            return _with_refresh(
                {"error": "issue_stream_state_unavailable", "ok": False},
                audit.read_refresh_state(),
            )

    # Cache/state reads, atomic fsync, flock, and Popen are bounded but still
    # synchronous OS operations. Keep them off the shared ASGI event loop;
    # the live GitHub audit itself remains detached in the worker process.
    return await asyncio.to_thread(_load)


def _with_refresh(payload: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Attach the stable privacy-safe refresh projection to one response."""
    refresh = audit.public_refresh_view(state)
    return {
        **_strip_private_index(payload),
        "refreshing": refresh["phase"] in {"scheduled", "running"},
        "refresh": refresh,
    }


def _strip_private_index(report: dict[str, Any]) -> dict[str, Any]:
    """Drop the ADR-011 P4 private membership index from a public response.

    The effective issue→epic index (and the raw open-issue set) exist for the
    strict adoption gate/observability; they are never part of the public
    issue-stream hygiene report. Returns a shallow copy so the cached dict is
    untouched.
    """
    return {k: v for k, v in report.items() if k not in audit.PRIVATE_CACHE_KEYS}


@router.get("/upkeep")
async def issues_upkeep(request: Request, ctx: MonitorContext = Depends(get_ctx)):
    """Newest daily issue-upkeep report (#2205): duplicates, already-fixed, no-stream-epic and stale issues.

    Serves ``batch_state/reports/issue-upkeep-<UTC date>.json`` written by
    ``lu_machinery.hygiene.issue_upkeep`` (daily, from the issue-quality-report unit), with ``age_s`` and
    ``report_outdated`` (older than 26 hours). The report carries private-repository issue text, so only a caller
    the shared local guard accepts may read it; any other caller gets that guard's 403. Never calls GitHub.
    """
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    reports = resolve_context(ctx).roots.batch_state_dir / "reports"
    report = await asyncio.to_thread(issue_upkeep.read_latest, reports)
    # Private issue text: no browser or proxy keeps a copy, as for the other guarded body reads.
    return JSONResponse(content=report, headers={"Cache-Control": "no-store"})
