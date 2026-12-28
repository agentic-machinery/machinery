"""Monitor API routes for content page workflow life and missing steps (#2805).

Serves ``GET /api/state/pages/v1`` and ``GET /api/state/page/v1/{kind}/{slug}``
from a stored snapshot collected out of band (no git or GitHub reads on the HTTP
request path). The live routes serve the last observation from a background collection.
The routes are guarded by the shared local Monitor access guard so
prompts remain readable only inside the Monitor.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.api import page_life, page_live, panel_values, snapshot_store
from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.api.state_helpers import (
    cache_get_or_compute,
    cache_get_stored,
    ctx_scoped_ttl_key,
    schedule_cache_refresh,
)
from lu_machinery.ops import page_runner

router = APIRouter(tags=["state"])

REFRESH_SECONDS = page_life.REFRESH_SECONDS
STALE_AFTER_SECONDS = page_life.DEFAULT_STALE_AFTER_S
_RETRY_AFTER_HEADER = str(page_life._RETRY_AFTER_S)
_NO_STORE = {"Cache-Control": "no-store"}


def snapshot_cache_key(ctx: MonitorContext) -> str:
    return ctx_scoped_ttl_key(ctx, "page-life", "snapshot", ctx.roots)


class _SnapshotUnavailable(RuntimeError):
    def __init__(self, snapshot: dict[str, Any]) -> None:
        super().__init__(str(snapshot.get("reason", "snapshot_unavailable")))
        self.snapshot = snapshot


def _collect_for_cache(ctx: MonitorContext) -> dict[str, Any]:
    snapshot = page_life.collect_page_life_snapshot(ctx)
    if snapshot.get("availability") != "ok":
        raise _SnapshotUnavailable(snapshot)
    return snapshot


def stored_snapshot(
    ctx: MonitorContext,
    *,
    schedule_refresh: bool = True,
) -> tuple[dict[str, Any], float] | None:
    """Return ``(snapshot, age_s)`` from the context TTL cache, scheduling refresh when stale."""
    key = snapshot_cache_key(ctx)
    entry = cache_get_stored(key)
    if schedule_refresh and (entry is None or entry[1] >= REFRESH_SECONDS):
        schedule_cache_refresh(key, REFRESH_SECONDS, lambda: _collect_for_cache(ctx))
    if entry is None:
        return None
    payload, age_s = entry
    return (payload, age_s) if isinstance(payload, dict) else None


def warm_page_life(ctx: MonitorContext, *, force: bool = False) -> dict[str, Any]:
    """Collect and store the page-life snapshot for ``ctx`` (used by the collector and tests)."""
    key = snapshot_cache_key(ctx)
    try:
        return cache_get_or_compute(key, REFRESH_SECONDS, lambda: _collect_for_cache(ctx), force=force)
    except _SnapshotUnavailable as exc:
        return exc.snapshot


@router.get("/pages/v1")
async def get_pages_v1(
    request: Request,
    kind: str | None = Query(None, description="Filter by workflow kind slug, e.g. bio, hist, a1."),
    missing: str | None = Query(None, description="Filter to pages missing a step id, or 'any'."),
    view: str | None = Query(None, description="Internal collector view ('snapshot')."),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """List content pages across workflow kinds, with missing steps first, from the stored snapshot."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal

    if view == "snapshot":
        if kind is not None or missing is not None:
            return JSONResponse(status_code=400, content={"detail": "view=snapshot takes no filters"}, headers=_NO_STORE)
        snapshot = await asyncio.to_thread(warm_page_life, ctx, force=True)
        unavailable = snapshot.get("availability") != "ok"
        headers = {
            **_NO_STORE,
            **panel_values.snapshot_headers(None if unavailable else 0.0, STALE_AFTER_SECONDS, unavailable=unavailable),
        }
        packed = await asyncio.to_thread(page_life.packed_snapshot, snapshot)
        return JSONResponse(content=packed, headers=headers)

    if view is not None:
        return JSONResponse(status_code=400, content={"detail": f"unknown view: {view!r}"}, headers=_NO_STORE)

    if kind is not None and page_life.valid_kind(kind) is None:
        return JSONResponse(status_code=400, content={"detail": "invalid kind"}, headers=_NO_STORE)
    if missing is not None and missing not in {"any", "true", "1"} and page_life.valid_step_id(missing) is None:
        return JSONResponse(status_code=400, content={"detail": "invalid missing step filter"}, headers=_NO_STORE)

    stored = stored_snapshot(ctx, schedule_refresh=True)
    if stored is None:
        headers = {**_NO_STORE, **panel_values.snapshot_headers(None, STALE_AFTER_SECONDS, unavailable=True)}
        return JSONResponse(content=page_life.warming_list_response(kind=kind, missing=missing), headers=headers)

    snapshot, age_s = stored
    unavailable = snapshot.get("availability") != "ok"
    stale = not unavailable and age_s > STALE_AFTER_SECONDS
    payload = page_life.project_dashboard_list(
        snapshot,
        kind=kind,
        missing=missing,
        age_s=None if unavailable else age_s,
        stale=stale,
        stale_after_s=STALE_AFTER_SECONDS,
    )
    headers = {
        **_NO_STORE,
        **panel_values.snapshot_headers(
            None if unavailable else age_s, STALE_AFTER_SECONDS, unavailable=unavailable, stale=stale,
        ),
    }
    return JSONResponse(content=payload, headers=headers)


@router.get("/page/v1/{kind}/{slug}")
async def get_page_v1(
    kind: str,
    slug: str,
    request: Request,
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Return one content page's ordered workflow steps, proofs, points, tasks, and Monitor-only prompts."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal

    if page_life.valid_kind(kind) is None or page_life.valid_slug(slug) is None:
        return JSONResponse(status_code=400, content={"detail": "invalid kind or slug"}, headers=_NO_STORE)

    stored = stored_snapshot(ctx, schedule_refresh=True)
    if stored is None:
        headers = {
            **_NO_STORE,
            "Retry-After": _RETRY_AFTER_HEADER,
            **panel_values.snapshot_headers(None, STALE_AFTER_SECONDS, unavailable=True),
        }
        return JSONResponse(
            status_code=503,
            content={"detail": "page life snapshot warming", "availability": "warming", "reason": "snapshot_not_ready"},
            headers=headers,
        )

    snapshot, age_s = stored
    unavailable = snapshot.get("availability") != "ok"
    stale = not unavailable and age_s > STALE_AFTER_SECONDS
    payload = page_life.project_detail_response(
        snapshot,
        kind=kind,
        slug=slug,
        age_s=None if unavailable else age_s,
        stale=stale,
        stale_after_s=STALE_AFTER_SECONDS,
        include_prompts=True,
    )
    if payload is None:
        headers = {
            **_NO_STORE,
            **panel_values.snapshot_headers(
                None if unavailable else age_s, STALE_AFTER_SECONDS, unavailable=unavailable, stale=stale,
            ),
        }
        return JSONResponse(status_code=404, content={"detail": f"page not found: {kind}/{slug}"}, headers=headers)

    headers = {
        **_NO_STORE,
        **panel_values.snapshot_headers(
            None if unavailable else age_s, STALE_AFTER_SECONDS, unavailable=unavailable, stale=stale,
        ),
    }
    return JSONResponse(content=payload, headers=headers)


@router.get("/page-live/v1")
async def get_page_activity(request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Activity since the stored list, with the time and health of the shared observation."""
    if refusal := local_body_read_refusal_response(request):
        return refusal
    data = page_live.live(ctx).overview()
    return JSONResponse(data, headers=_NO_STORE)


@router.get("/page-live/v1/{kind}/{slug}")
async def get_page_live(
    kind: str,
    slug: str,
    request: Request,
    known: str | None = Query(None, description="The revision the caller shows already."),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Return one page as it is now, with its versions in open pull requests and the state of each source."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal
    if page_life.valid_kind(kind) is None or page_life.valid_slug(slug) is None:
        return JSONResponse(status_code=400, content={"detail": "invalid kind or slug"}, headers=_NO_STORE)
    try:
        payload = page_live.live(ctx).look(f"{kind}/{slug}", known)
    except page_live.PageNotFound:
        return JSONResponse(status_code=404, content={"detail": f"page not found: {kind}/{slug}"}, headers=_NO_STORE)
    except page_live.PageWarming:
        return JSONResponse(status_code=503, content={"detail": "live page warming", "reason": "snapshot_not_ready"},
                            headers={"Retry-After": _RETRY_AFTER_HEADER,
                                     **panel_values.snapshot_headers(None, page_live.STALE_AFTER_S, unavailable=True)})
    except OSError:
        return JSONResponse(status_code=503, content={"detail": "page records unreadable"}, headers=_NO_STORE)
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        payload["age_s"], page_live.STALE_AFTER_S, stale=payload["stale"]))


def _request_page(ctx: MonitorContext, page: str) -> dict[str, Any]:
    """Validate against the answer that the view shows. A POST never starts a collection."""
    held = page_live.live(ctx).held(page)
    if held is not None:
        return held
    if snapshot_store.is_snapshot_serve_mode(ctx):
        record = snapshot_store.get_snapshot_reader(ctx).read_page_view(page)
        if record is None or record.status_code != 200 or record.unavailable:
            raise page_life.RequestRefused(503, "records_unavailable")
        age = snapshot_store._true_age_s(record, time.time())
        snapshot = snapshot_store._load_json_dict(record.body)
        if snapshot is None:
            raise page_life.RequestRefused(503, "records_unavailable")
    else:
        stored = stored_snapshot(ctx, schedule_refresh=False)
        if stored is None:
            raise page_life.RequestRefused(503, "records_unavailable")
        snapshot, age = stored
    if age > STALE_AFTER_SECONDS or snapshot.get("availability") != "ok":
        raise page_life.RequestRefused(503, "records_unavailable")
    if page in snapshot.get("page_index", {}):
        raise page_life.RequestRefused(503, "records_unavailable")
    data = snapshot.get("page") or snapshot.get("pages", {}).get(page)
    if not isinstance(data, dict):
        raise page_life.RequestRefused(404, "page_not_found")
    whole: dict[str, Any] = page_life._unpacked(data, snapshot.get("shared", []))  # The stored copy keeps what many pages share once.
    return whole


def _told(ctx: MonitorContext, page: str) -> dict[str, Any] | None:
    """What the buttons of this page start and what it took before, or None when that cannot be told now."""
    try:
        return page_runner.preview(
            _request_page(ctx, page), page_life._resolve_content_root(ctx), page_runner.page_runs(ctx.roots.batch_state_dir, page))
    except (page_life.RequestRefused, OSError, RuntimeError, ValueError, KeyError, TypeError):
        return None  # The window still opens and says that it is unknown.


async def _requests(
    request: Request, ctx: MonitorContext, kind: str, slug: str, command: page_life.PageRequest | None, *, preview: bool = False,
) -> JSONResponse:
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal
    if not page_life.valid_kind(kind) or not page_life.valid_slug(slug):
        return JSONResponse({"detail": "invalid_page"}, 400, headers=_NO_STORE)
    page = f"{kind}/{slug}"
    try:
        if command is None:
            orders = await asyncio.to_thread(page_life.page_orders, ctx, page)
        else:
            if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
                return JSONResponse({"detail": "json_required"}, 415, headers=_NO_STORE)
            orders = await asyncio.to_thread(
                page_life.send_page_request, ctx, page, command, lambda: _request_page(ctx, page),
            )
    except page_life.RequestRefused as exc:
        return JSONResponse({"detail": exc.reason_code}, exc.status, headers=_NO_STORE)
    except (OSError, RuntimeError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        return JSONResponse({"detail": "requests_unavailable"}, 503, headers=_NO_STORE)
    told = {"preview": await asyncio.to_thread(_told, ctx, page)} if preview else {}
    return JSONResponse({"schema_version": "page-requests.v1", "orders": orders, **told}, headers=_NO_STORE)


@router.get("/page-requests/v1/{kind}/{slug}")
async def get_page_requests(
    kind: str, slug: str, request: Request, preview: bool = False, ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Read live Fleet receipts for one page, without message bodies, and on request what its buttons start."""
    return await _requests(request, ctx, kind, slug, None, preview=preview)


@router.post("/page-requests/v1/{kind}/{slug}")
async def post_page_request(
    kind: str, slug: str, request: Request, command: page_life.PageRequest, ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Ask the coordinator for permitted page work or withdraw a request."""
    return await _requests(request, ctx, kind, slug, command)
