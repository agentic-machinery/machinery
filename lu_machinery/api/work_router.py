"""Work control-plane public API — read-only foundation.

Mounted at ``/api/work`` with versioned routes under ``/v1/*``.
Never proxies private adapters or mutates GitHub / dispatch state.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from lu_machinery.api.runtime_router import local_body_read_refusal_response
from lu_machinery.api.state_helpers import (
    Demand,
    cache_get,
    cache_get_with_age,
    cache_set,
    ctx_cache_scope,
)
from lu_machinery.orchestration.fleet_taxonomy import FleetTaxonomyError, UnknownAreaError, resolve_area
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.launcher_aliases import load_launcher_aliases
from lu_machinery.orientation_packet import cap_projection
from lu_machinery.work import SOURCE_PUBLIC
from lu_machinery.work.attention import assign_attention, derive_health, derive_safe_next_action, is_actionable
from lu_machinery.work.normalize import (
    build_public_projection,
    downgrade_expired_projection,
    qualify_issue_snapshot_age,
    qualify_pr_snapshot_age,
)
from lu_machinery.work.schema import (
    SchemaValidationError,
    admit_projection_filters,
    parse_saved_view_params,
    schema_digest_sha256,
    validate_projection,
)
from lu_machinery.work.sources_public import (
    DELEGATE_SNAPSHOT_EXPIRED,
    DELEGATE_SNAPSHOT_MISSING,
    WORK_PROJECTION_FRESHNESS_S,
    delegate_inventory_refreshed,
    fetch_delegate_inventory,
    fetch_open_prs,
    private_capability_seam,
    public_repository_id,
    work_observation_age,
)

from .load_samples import sample as sample_host_load
from .monitor_context import (
    _WORK_IN_FLIGHT_BUILDS,
    MonitorContext,
    get_ctx,
    resolve_context,
)

log = logging.getLogger(__name__)

router = APIRouter(tags=["work"])

CACHE_KEY = "work:v1:projection"
CACHE_TTL_S = WORK_PROJECTION_FRESHNESS_S
WARM_TARGET_S = 2.0
TIMEOUT_S = 5.0

NEXT_DEFAULT_LIMIT = 7
NEXT_MAX_LIMIT = 25
NEXT_RETRY_AFTER_S = 3.0
NEXT_TOP_BLOCKERS = 3
# Bound stale-serve for /next: expired cache may be returned while a
# single-flight refresh runs, but never past this age (residual #3 / #6890).
NEXT_MAX_STALE_S = 300.0
# One projection build per cache key (#6984, revised by #12649).
# NEXT_BUILD_TIMEOUT_S is how long the periodic refresh waits before it stops
# waiting (/next never waits; /projection waits TIMEOUT_S).
# The build thread keeps the single-flight slot until it returns, and a late
# result is still cached. A collector that never returns holds the slot for
# the life of that thread; past NEXT_MAX_STALE_S the lane can sit at 503 stale
# with no second build. Well above the per-section timeouts in sources_public.
NEXT_BUILD_TIMEOUT_S = 20.0
_build_state_lock = threading.Lock()
_active_build_keys: set[str] = set()
_build_ids = 0
STREAM_REGISTRY_CACHE_KEY = "work:v1:stream-registry"
STREAM_REGISTRY_TTL_S = 60.0


def _next_error(
    status_code: int,
    body: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Return a /next error body without FastAPI ``{"detail": ...}`` wrapping.

    Machine consumers parse the documented inner object on the wire (#6890 #6).
    """
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _filters_from_request(request: Request) -> dict[str, Any]:
    raw: dict[str, list[str] | str | None] = {}
    for key in ("health", "kind", "lifecycle", "orphan", "repository_id", "source_id"):
        values = request.query_params.getlist(key)
        if not values:
            continue
        raw[key] = values if len(values) > 1 else values[0]
    # Reject known-private / free-text keys early with a clear 400.
    forbidden = {
        k
        for k in request.query_params
        if k
        not in {
            "health",
            "kind",
            "lifecycle",
            "orphan",
            "repository_id",
            "source_id",
            "fresh",
            "stream",
        }
    }
    if forbidden:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_saved_view",
                "message": f"unsupported filter keys: {sorted(forbidden)}",
            },
        )
    try:
        return parse_saved_view_params(raw)
    except SchemaValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_saved_view", "message": str(exc)},
        ) from exc


def projection_cache_key(
    filters: dict[str, Any],
    ctx: MonitorContext | None = None,
) -> str:
    """Permanent warm-cache key for a validated, canonical filter dict.

    Self-validates via the shared projection filter admission gate so direct
    callers cannot mint keys for unknown filters or foreign ``repository_id``
    values. Reordered/duplicate multivalues within the finite raw bound collapse
    to one permanent key. The key string is built once from the canonical dict
    (no double-encoding). Scoped by app context identity (#7494) so two
    create_app() instances never share projection entries.
    """
    canonical = admit_projection_filters(filters or {})
    scope = ctx_cache_scope(resolve_context(ctx))
    return f"{CACHE_KEY}{scope}:{sorted(canonical.items())!r}"


def _stream_registry_cache_key(ctx: MonitorContext | None = None) -> str:
    return f"{STREAM_REGISTRY_CACHE_KEY}{ctx_cache_scope(resolve_context(ctx))}"


def _build_sync(filters: dict[str, Any], *, cache_age_s: float = 0.0) -> dict[str, Any]:
    payload = build_public_projection(filters=filters or None, cache_age_s=cache_age_s)
    return validate_projection(payload)


# Single-flight handles live on a dedicated worker loop so sync Starlette
# TestClient cannot abandon them. TestClient without a context manager
# starts a fresh blocking portal per GET and cancels leftover
# ``asyncio.create_task`` work when that portal exits — so ``cache_set``
# never runs and every /next retry stays 503 stale (CI #7015). Production
# uvicorn keeps the server loop; we still do not await the refresh on /next.
# The production slot map is the MonitorContext singleton; fixture contexts
# get an isolated dict so the OPSEC sweep no longer monkeypatches this name.
_IN_FLIGHT_BUILDS: dict[str, concurrent.futures.Future[dict[str, Any]]] = _WORK_IN_FLIGHT_BUILDS
_IN_FLIGHT_LOCK = threading.Lock()
_WORKER_LOOP: asyncio.AbstractEventLoop | None = None
_WORKER_THREAD: threading.Thread | None = None
_WORKER_LOOP_LOCK = threading.Lock()
_WORKER_FUTURES: set[concurrent.futures.Future[Any]] = set()


def _in_flight_builds(
    ctx: MonitorContext | None = None,
) -> dict[str, concurrent.futures.Future[dict[str, Any]]]:
    store = resolve_context(ctx).stores.work_in_flight
    if store is None:
        raise RuntimeError("work in-flight map is unavailable")
    return store


def _ensure_worker_loop() -> asyncio.AbstractEventLoop:
    """Return the process-wide loop that owns background projection builds."""
    global _WORKER_LOOP, _WORKER_THREAD
    with _WORKER_LOOP_LOCK:
        if (
            _WORKER_LOOP is not None
            and _WORKER_LOOP.is_running()
            and _WORKER_THREAD is not None
            and _WORKER_THREAD.is_alive()
        ):
            return _WORKER_LOOP
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        thread = threading.Thread(target=_run, name="work-proj-loop", daemon=True)
        thread.start()
        if not ready.wait(timeout=5.0):
            raise RuntimeError("work projection worker loop failed to start")
        _WORKER_LOOP = loop
        _WORKER_THREAD = thread
        return loop


def shutdown_worker_loop(*, join_timeout_s: float = 1.0) -> bool:
    """Stop the shared projection loop once all context work has settled."""
    global _WORKER_LOOP, _WORKER_THREAD
    with _WORKER_LOOP_LOCK:
        loop = _WORKER_LOOP
        thread = _WORKER_THREAD
        active = {future for future in _WORKER_FUTURES if not future.done()}
        _WORKER_FUTURES.intersection_update(active)
    if loop is None or thread is None:
        return True
    if active:
        return False

    if loop.is_running():

        async def stop_loop() -> None:
            await loop.shutdown_default_executor()
            loop.stop()

        # CF finding (PR #7571): never wait on the stop future — loop.stop()
        # halts the loop before the future's done-callback dispatches, so a
        # result(timeout=...) ALWAYS burned the full timeout (~21s app
        # shutdown stall). Dispatch the stop and join the thread instead.
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(stop_loop(), loop)
    if thread is not threading.current_thread() and thread.is_alive():
        thread.join(timeout=join_timeout_s)
    if thread.is_alive():
        return False

    with _WORKER_LOOP_LOCK:
        if _WORKER_LOOP is loop:
            _WORKER_LOOP = None
            _WORKER_THREAD = None
    with contextlib.suppress(RuntimeError):
        loop.close()
    return True


def _store_build(key: str, filters: dict[str, Any]) -> dict[str, Any]:
    """Build one projection and publish it before this thread returns.

    Caching on the thread, not after the await, keeps the result when every
    caller has already stopped waiting (#12649). The key stays in
    ``_active_build_keys`` for the whole call so a second entry is visible.
    """
    global _build_ids
    with _build_state_lock:
        _build_ids += 1
        build_id = _build_ids
        overlap = key in _active_build_keys
        _active_build_keys.add(key)
    if overlap:
        log.warning("work projection build overlapped an in-flight build id=%s", build_id)
    else:
        log.info("work projection build start id=%s", build_id)
    started = time.monotonic()
    try:
        payload = _build_sync(filters, cache_age_s=0.0)
        payload["cache_age_s"] = 0.0
        cache_set(key, payload)
        return payload
    finally:
        elapsed = time.monotonic() - started
        with _build_state_lock:
            _active_build_keys.discard(key)
        log.info("work projection build finish id=%s elapsed=%.1f", build_id, elapsed)


async def _run_build_job(key: str, filters: dict[str, Any]) -> dict[str, Any]:
    """Run one build to completion; nothing cancels it.

    The single-flight slot stays until this coroutine returns, which is when
    the thread returns. The build has no caller of its own: a startup warmup,
    a timer tick or a request may have kicked it, and any of them may join it.
    Only a waiting caller can say it stopped waiting, so the warning for that
    lives with the caller (:func:`work_projection`, the periodic refresh).
    """
    return await asyncio.to_thread(_store_build, key, filters)


def _consume_build_failure(fut: concurrent.futures.Future[dict[str, Any]]) -> None:
    """Log (and thereby retrieve) fire-and-forget build failures.

    Without this, a refresh kicked by /next that raises is dropped silently
    and the cache just keeps aging toward the 503 stale cliff (#6984).
    """
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        log.warning("work projection background build failed: %s: %s", type(exc).__name__, exc)


def _follow_cfuture(
    cfut: concurrent.futures.Future[dict[str, Any]],
) -> asyncio.Future[dict[str, Any]]:
    """Await ``cfut`` on the running loop without cancelling the worker job."""
    loop = asyncio.get_running_loop()
    aio: asyncio.Future[dict[str, Any]] = loop.create_future()

    def apply() -> None:
        if aio.done():
            return
        if cfut.cancelled():
            aio.cancel()
            return
        exc = cfut.exception()
        if exc is not None:
            aio.set_exception(exc)
        else:
            aio.set_result(cfut.result())

    def _on_done(_f: concurrent.futures.Future[dict[str, Any]]) -> None:
        # Request loop already closed (sync TestClient portal teardown).
        # The worker future still finishes and cache_set still happens.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(apply)

    if cfut.done():
        loop.call_soon(apply)
    else:
        cfut.add_done_callback(_on_done)
    return aio


def _ensure_in_flight(
    key: str,
    filters: dict[str, Any],
    ctx: MonitorContext | None = None,
) -> concurrent.futures.Future[dict[str, Any]]:
    """Start or join the single-flight build; never tied to the request loop."""
    resolved_ctx = resolve_context(ctx)
    slots = _in_flight_builds(resolved_ctx)
    with _IN_FLIGHT_LOCK:
        existing = slots.get(key)
        if existing is not None and not existing.done():
            return existing
        handle: concurrent.futures.Future[dict[str, Any]] = concurrent.futures.Future()
        slots[key] = handle

    def _finish_handle(src: concurrent.futures.Future[dict[str, Any]]) -> None:
        if handle.done():
            return
        if src.cancelled():
            handle.cancel()
            return
        exc = src.exception()
        if exc is not None:
            handle.set_exception(exc)
        else:
            handle.set_result(src.result())

    def _clear(_src: concurrent.futures.Future[dict[str, Any]]) -> None:
        with _IN_FLIGHT_LOCK:
            if slots.get(key) is handle:
                slots.pop(key, None)

    try:
        worker_loop = _ensure_worker_loop()
        cfut = asyncio.run_coroutine_threadsafe(
            _run_build_job(key, filters),
            worker_loop,
        )
    except Exception as exc:
        handle.set_exception(exc)
        _clear(handle)
        raise

    with _WORKER_LOOP_LOCK:
        _WORKER_FUTURES.add(cfut)

    def _forget_worker_future(future: concurrent.futures.Future[Any]) -> None:
        with _WORKER_LOOP_LOCK:
            _WORKER_FUTURES.discard(future)

    cfut.add_done_callback(_forget_worker_future)
    resolved_ctx.runtime.register_background_work(cfut)
    cfut.add_done_callback(_clear)
    cfut.add_done_callback(_consume_build_failure)
    cfut.add_done_callback(_finish_handle)
    return handle


async def drain_context_background_work(
    ctx: MonitorContext,
    *,
    timeout_s: float = NEXT_BUILD_TIMEOUT_S + 1.0,
) -> None:
    """Await this context's projection work and retire its worker loop."""
    futures: list[concurrent.futures.Future[Any]] = []
    seen: set[int] = set()
    for future in (*ctx.runtime.background_work(), *(ctx.stores.work_in_flight or {}).values()):
        if not isinstance(future, concurrent.futures.Future) or id(future) in seen:
            continue
        seen.add(id(future))
        futures.append(future)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    for future in futures:
        remaining = deadline - loop.time()
        if remaining <= 0:
            log.warning("context background work did not drain before shutdown deadline")
            break
        try:
            # Shield the worker future: a drain deadline must not cancel the
            # build and free the slot while its thread is still running.
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), timeout=remaining)
        except TimeoutError:
            log.warning("context background work timed out during shutdown")
            break
        except Exception as exc:
            log.warning("context background work failed during shutdown: %s", type(exc).__name__)

    shutdown_worker_loop(join_timeout_s=max(0.0, deadline - loop.time()))


def _get_or_create_build_task(
    key: str,
    filters: dict[str, Any],
    ctx: MonitorContext | None = None,
) -> concurrent.futures.Future[dict[str, Any]]:
    """Kick (or join) the single-flight refresh. /next does not await this."""
    return _ensure_in_flight(key, filters, ctx)


def wait_for_in_flight_build(key: str, timeout: float = 10.0, ctx: MonitorContext | None = None) -> None:
    """Block until the single-flight build for ``key`` settles.

    Sync TestClient does not pump request-loop ``create_task`` work between
    GETs; this helper waits on the worker-loop future instead of sleeping
    and re-polling. No-op when nothing is in flight. A finished job's
    failure is swallowed — callers assert on cache/slot. ``timeout`` is this
    helper's own wait. It does not cancel the build.
    """
    slots = _in_flight_builds(ctx)
    with _IN_FLIGHT_LOCK:
        fut = slots.get(key)
    if fut is None:
        return
    try:
        fut.result(timeout=timeout)
    except Exception:
        if not fut.done():
            raise TimeoutError(f"in-flight work projection build for {key!r} did not settle in {timeout}s") from None
        return


def warm_projection_cache(
    filters: dict[str, Any] | None = None,
    ctx: MonitorContext | None = None,
) -> asyncio.Future[dict[str, Any]] | None:
    """Schedule asynchronous background warm-up of the public projection cache."""
    canonical = admit_projection_filters(filters or {})
    key = projection_cache_key(canonical, ctx)
    cached = cache_get_with_age(key, CACHE_TTL_S)
    if cached is not None:
        return None
    try:
        _ = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return _follow_cfuture(_get_or_create_build_task(key, canonical, ctx))


def _work_demand(ctx: MonitorContext) -> Demand:
    demand: Demand = ctx.runtime.get_or_create_derived("work-projection-demand", Demand)
    return demand


def _delegate_observation(payload: dict[str, Any]) -> tuple[dict[str, Any], float | None]:
    for source in payload.get("sources", []):
        if source.get("source_id") == SOURCE_PUBLIC:
            active = (source.get("sections") or {}).get("delegate_active") or {}
            observed_at = active.get("observed_at")
            return active, work_observation_age(observed_at) if observed_at else None
    return {}, None


def _delegate_observation_expired(active: dict[str, Any], age: float | None) -> bool:
    return age is not None and age > WORK_PROJECTION_FRESHNESS_S and active.get("status") == "ok"


def _delegate_needs_refresh(payload: dict[str, Any]) -> bool:
    active, age = _delegate_observation(payload)
    if _delegate_observation_expired(active, age):
        return True
    return active.get("reason") in {DELEGATE_SNAPSHOT_MISSING, DELEGATE_SNAPSHOT_EXPIRED} and (
        delegate_inventory_refreshed(active.get("observed_at"))
    )


def _issues_need_refresh(payload: dict[str, Any], age: float) -> bool:
    for source in payload.get("sources", []):
        if source.get("source_id") == SOURCE_PUBLIC:
            issues = (source.get("sections") or {}).get("issues") or {}
            if issues.get("status") in {"ok", "truncated"}:
                observed_at = issues.get("observed_at")
                if observed_at:
                    return work_observation_age(observed_at) >= WORK_PROJECTION_FRESHNESS_S
            # Retry a failed enumeration at the existing half-TTL refresh
            # interval. Frequent readers share the projection's single flight.
            return age >= CACHE_TTL_S / 2
    return False


def _qualify_projection_age(
    payload: dict[str, Any], *,
    cache_age: float, timed_out: bool = False, fresh: bool = False, stream: str | None = None,
) -> dict[str, Any]:
    active, delegate_age = _delegate_observation(payload)
    expired = _delegate_observation_expired(active, delegate_age)
    if timed_out:
        payload = downgrade_expired_projection(payload, age_s=cache_age, freshness_s=CACHE_TTL_S)
    # Age qualification deep-copies rows. Only delegate expiry can re-rank
    # the whole board, so otherwise copy just this reader's lane. /next needs
    # the full board for its cross-stream counts.
    if stream is not None and not expired:
        payload = _lane_rows(payload, stream)
    out = qualify_pr_snapshot_age(payload)
    qualify_issue_snapshot_age(out, cache_age=cache_age, refresh_timed_out=fresh and timed_out)
    out["cache_age_s"] = cache_age
    if delegate_age is None:
        return out
    denominator = out.get("denominator", {})
    for source in out.get("sources", []):
        if source.get("source_id") != SOURCE_PUBLIC:
            continue
        for name in ("delegate_active", "delegate_tasks"):
            section = (source.get("sections") or {}).get(name)
            if section is not None:
                section["age_s"] = delegate_age
                if expired:
                    section.update(status="stale", reason=DELEGATE_SNAPSHOT_EXPIRED)
                    omissions = denominator.setdefault("omissions", [])
                    if not any(o.get("class") == name and o.get("reason") == DELEGATE_SNAPSHOT_EXPIRED for o in omissions):
                        omissions.append(
                            {"class": name, "reason": DELEGATE_SNAPSHOT_EXPIRED, "count": section.get("count", 0)}
                        )
        if expired and source.get("status") in {"ok", "truncated"}:
            source["status"] = "stale"
        freshness = source.get("freshness")
        if freshness is not None:
            freshness["age_s"] = max(freshness.get("age_s") or 0.0, delegate_age)
    for item in out.get("items", []):
        for authority in item.get("authority", []):
            if authority.get("domain") == "delegate" and authority.get("observed_at") == active.get("observed_at"):
                authority["age_s"] = delegate_age
                if expired:
                    authority["stale"] = True
        if not expired or (timed_out and cache_age > CACHE_TTL_S):
            continue
        projections = item.get("projections") or {}
        dispatch = projections.get("dispatch") or {}
        if isinstance(dispatch.get("alive"), list):
            dispatch["alive"] = [None] * len(dispatch["alive"])
        flags = item.setdefault("flags", {})
        if item.get("resource_kind") == "task":
            flags["source_ok"] = False
        elif item.get("resource_kind") != "issue" or not dispatch.get("statuses"):
            continue
        # Derive the action from the remaining current authorities. Keep the
        # delegate statuses available as history alongside their stale stamp.
        current = {**item, "projections": {**projections, "dispatch": {}}}
        item["health"] = current["health"] = derive_health(current, source_ok=bool(flags.get("source_ok")))
        item["safe_next_action"] = derive_safe_next_action(current)
        flags["attention"] = is_actionable(item)
    if expired:
        denominator.get("class4", {}).update(delegate_active=False, delegate_tasks=False)
        if not (timed_out and cache_age > CACHE_TTL_S):
            out["attention"] = assign_attention(out.get("items") or [])
        if stream is not None:
            return _lane_rows(out, stream)
    return out


async def refresh_projection_cache_periodically(ctx: MonitorContext) -> None:
    """Keep the default public queue warm between the polls of its readers.

    Startup warmup handles the first build. While Work is read
    (``DEMAND_WINDOW_S``), half-TTL ticks also keep the PR snapshot
    refreshing, so a polled board does not rebuild from the previous expired
    PR observation. Unread, the tick only samples host load: no GitHub reads
    and no projection builds. The next read is served from the cache with its
    true age (or /next's 503 ``stale``) and starts the refresh itself.
    Each expired projection joins the same
    bounded single-flight job as HTTP callers; failures retry on the next
    tick and never relax /next's maximum stale age.
    """
    key = projection_cache_key({}, ctx)
    while True:
        await asyncio.sleep(CACHE_TTL_S / 2)
        try:
            await asyncio.to_thread(sample_host_load, ctx.roots.batch_state_dir)
        except Exception as exc:
            log.warning("Load sampling failed: %s", type(exc).__name__)
        if not _work_demand(ctx).active():
            continue
        fetch_open_prs()  # nonblocking single-flight snapshot refresh
        try:
            await asyncio.to_thread(fetch_delegate_inventory, public_repository_id(), wait=False)
            cached = cache_get_with_age(key, CACHE_TTL_S)
            if (
                cached is not None and isinstance(payload := cached[0], dict)
                and not (_delegate_needs_refresh(payload) or _issues_need_refresh(payload, cached[1]))
            ):
                continue
            # Stop waiting at the caller bound. The shield leaves the build
            # running, and the next tick joins that same handle.
            await asyncio.wait_for(
                asyncio.shield(_follow_cfuture(_get_or_create_build_task(key, {}, ctx))),
                timeout=NEXT_BUILD_TIMEOUT_S,
            )
        except TimeoutError:
            log.warning(
                "work projection build still in flight past %.1fs; not starting another",
                NEXT_BUILD_TIMEOUT_S,
            )
        except Exception as exc:
            log.warning("Work projection periodic refresh failed: %s", type(exc).__name__)


def _require_projection_stream(request: Request, ctx: MonitorContext) -> str:
    """One registry lane. The warm cache stays unscoped; the HTTP body does not."""
    values = request.query_params.getlist("stream")
    if not values:
        known = _known_streams(ctx) or []
        raise HTTPException(
            status_code=400,
            detail={
                "error": "lane_required",
                "message": "GET /api/work/v1/projection requires one stream lane filter",
                "locator": "/api/work/v1/projection?stream=<lane>",
                "valid_streams": known,
            },
        )
    if len(values) != 1 or not values[0].strip():
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_saved_view", "message": "stream must be one lane"},
        )
    known = _known_streams(ctx)
    if known is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "registry_unavailable",
                "message": "issue stream registry is unreadable; refusing to serve the projection",
            },
        )
    requested = values[0].strip()
    stream = requested
    if stream not in known:
        aliased, alias_failure = _resolve_stream_alias(requested, known)
        if alias_failure is not None:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "registry_unavailable",
                    "message": "stream alias registry is unreadable; refusing to serve the projection",
                    "diagnostic": alias_failure,
                },
            )
        stream = aliased or requested
    if stream not in known:
        raise HTTPException(
            status_code=400,
            detail={"error": "unknown_stream", "message": f"unknown stream {requested!r}", "valid_streams": known},
        )
    return stream


def _projection_lane_names(item: dict[str, Any]) -> list[str]:
    """Current lane names, plus names retained when a stale row is downgraded.

    ``/next`` keeps using ``_item_streams`` so a freshness downgrade cannot
    widen the pick list. The HTTP projection still has to show the row whose
    decision fields just became unknown.
    """
    stream = (item.get("projections") or {}).get("stream") or {}
    if not isinstance(stream, dict):
        return []
    found: list[str] = []
    for key in ("streams", "historical_streams"):
        values = stream.get(key)
        if not isinstance(values, list):
            continue
        for name in values:
            if isinstance(name, str) and name and name not in found:
                found.append(name)
    return found


def _lane_rows(payload: dict[str, Any], stream: str) -> dict[str, Any]:
    """Select lane rows without changing the shared projection or its ranks."""
    items = [
        item for item in payload.get("items") or [] if isinstance(item, dict) and stream in _projection_lane_names(item)
    ]
    ids = {item.get("work_id") for item in items}
    attention = [row for row in payload.get("attention") or [] if isinstance(row, dict) and row.get("work_id") in ids]
    return {**payload, "items": items, "attention": attention}


def _cap_lane(viewed: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Report unassigned PRs at their original offsets before capping the lane."""
    unassigned = [
        {
            "class": "orientation_lane",
            "reason": "pr_stream_unassigned",
            "count": 1,
            "work_id": item.get("work_id"),
            "locator": f"/api/work/v1/projection#/items/{index}",
        }
        for index, item in enumerate(payload.get("items") or [])
        if isinstance(item, dict) and item.get("resource_kind") == "pr" and not _projection_lane_names(item)
    ]
    if unassigned:
        denominator = dict(viewed.get("denominator") or {})
        denominator["streams_complete"] = False
        denominator["omissions"] = [*(denominator.get("omissions") or []), *unassigned]
        viewed["denominator"] = denominator
    return cap_projection(viewed)


@router.get("/v1/projection", response_class=JSONResponse)
async def work_projection(
    request: Request,
    fresh: bool = Query(False, description="Bypass warm projection cache."),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Normalized public attention list for one lane, inside the orientation byte bound.

    ``?fresh=true`` bypasses the warm cache and rebuilds the projection, so only a
    caller the shared local guard accepts may ask for it; any other caller gets
    that guard's 403.
    """
    if fresh and (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    # Forbidden keys fail before the lane check, so a private query is still
    # invalid_saved_view even when stream is absent.
    filters = _filters_from_request(request)
    stream = await asyncio.to_thread(_require_projection_stream, request, ctx)
    _work_demand(ctx).touch()
    key = await asyncio.to_thread(projection_cache_key, filters, ctx)

    if not fresh:
        cached = cache_get_with_age(key, CACHE_TTL_S)
        if cached is not None:
            payload, age = cached
            if isinstance(payload, dict) and not _delegate_needs_refresh(payload):
                out = _qualify_projection_age(payload, cache_age=float(age), stream=stream)
                # Refresh GitHub observations independently of projection TTL.
                if _issues_need_refresh(payload, age) or any(
                    (s.get("sections", {}).get("prs") or {}).get("status") == "stale" for s in out.get("sources", [])
                ):
                    await asyncio.to_thread(_get_or_create_build_task, key, filters, ctx)
                return JSONResponse(content=_cap_lane(out, payload))

    handle = await asyncio.to_thread(_get_or_create_build_task, key, filters, ctx)
    try:
        built_payload = await asyncio.wait_for(asyncio.shield(_follow_cfuture(handle)), timeout=TIMEOUT_S)
    except TimeoutError as exc:
        log.warning(
            "work projection request stopped waiting at the %.1fs caller bound; build continues and caches its result",
            TIMEOUT_S,
        )
        stale = cache_get_with_age(key, float("inf"))
        if stale is not None and isinstance(stale_payload := stale[0], dict):
            out = _qualify_projection_age(
                stale_payload, cache_age=float(stale[1]), timed_out=True, fresh=fresh, stream=stream,
            )
            return JSONResponse(content=_cap_lane(out, stale_payload))
        # Typed degradation envelope — never a bare 500 hide of healthy sources.
        raise HTTPException(
            status_code=504,
            detail={
                "error": "work_projection_timeout",
                "message": f"projection exceeded {TIMEOUT_S}s budget",
                "budget": {"warm_target_s": WARM_TARGET_S, "timeout_s": TIMEOUT_S},
                "capabilities": {
                    "mutation": False,
                    "private_source": private_capability_seam(),
                },
                "foundation_status": "FOUNDATION_COMPLETE",
            },
        ) from exc
    except SchemaValidationError as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": "work_projection_invalid", "message": str(exc)},
        ) from exc

    # The builder already validates JSON-native data. Avoid FastAPI walking
    # every nested value again through jsonable_encoder on this large response.
    out = _qualify_projection_age(built_payload, cache_age=0.0, stream=stream)
    return JSONResponse(content=_cap_lane(out, built_payload))


def _known_streams(ctx: MonitorContext | None = None) -> list[str] | None:
    """Registry stream keys with a small TTL cache; None when unreadable (fail closed)."""
    key = _stream_registry_cache_key(ctx)
    cached = cache_get(key, STREAM_REGISTRY_TTL_S)
    if isinstance(cached, list):
        return cached
    try:
        names = sorted(load_registry().keys())
    except Exception:
        return None
    cache_set(key, names)
    return names


def _unscoped_unknown_digest(items: list[dict[str, Any]], stream: str) -> dict[str, Any]:
    """Unknown rows that are not already on this lane's pick list.

    An empty stream queue must not read as "no remaining work". A row that
    still names the requested stream is counted here when it is not actionable,
    so ``source_ok: false`` cannot drop it. Rows already on the pick list stay
    there and are not counted twice.
    An unavailable enumeration has no row count here. See the issue section
    in ``sources`` and ``denominator.omissions`` for its coverage.
    """
    reason_counts: dict[str, int] = {}
    count = 0
    for item in items:
        action = item.get("safe_next_action") if isinstance(item.get("safe_next_action"), dict) else {}
        stream_status = ((item.get("projections") or {}).get("stream") or {}).get("status")
        unknown = (
            item.get("health") == "UNKNOWN"
            or action.get("state") == "unknown"
            or action.get("code") == "INSPECT_UNKNOWN"
            or stream_status == "unknown"
        )
        if not unknown or (stream in _item_streams(item) and is_actionable(item)):
            continue
        count += 1
        reasons = action.get("reason_codes") if isinstance(action.get("reason_codes"), list) else []
        if not reasons:
            reasons = ["authority_unknown"]
        for reason in reasons:
            if isinstance(reason, str) and reason:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
    return {"count": count, "reason_counts": reason_counts}


def _item_streams(item: dict[str, Any]) -> list[str]:
    streams = ((item.get("projections") or {}).get("stream") or {}).get("streams")
    if not isinstance(streams, list):
        return []
    return [s for s in streams if isinstance(s, str) and s]


def _resolve_stream_alias(stream: str, known: list[str]) -> tuple[str | None, str | None]:
    """Resolve launcher selectors first, then unambiguous taxonomy aliases.

    The launcher compatibility map takes precedence because taxonomy areas
    may group different streams (``harness`` groups corpus, while the launcher
    assigns that selector to infra). Unknown or ambiguous names fail closed.
    The second value names an alias registry that could not be read, so the
    caller refuses with 503 rather than calling the stream unknown.
    """
    try:
        launcher_alias = load_launcher_aliases().get(stream)
    except (OSError, ValueError) as exc:
        log.warning("Could not load launcher_stream_aliases.tsv: %s", exc)
        # Keep the public parse-error category independent of row diagnostics.
        category = "ValueError" if isinstance(exc, ValueError) else type(exc).__name__
        return None, f"launcher_stream_aliases.tsv load failed ({category})"
    if launcher_alias is not None:
        return (launcher_alias if launcher_alias in known else None), None
    if stream.startswith("infra."):
        # The launcher's generic infra.* arm resolves registry keys directly.
        key = stream.removeprefix("infra.")
        return (key if key in known else None), None
    try:
        area = resolve_area(stream)
    except UnknownAreaError:
        return None, None
    except FleetTaxonomyError as exc:
        log.warning("Could not load fleet_taxonomy.yaml: %s", exc)
        return None, f"fleet_taxonomy.yaml load failed ({type(exc).__name__})"
    candidates = [name for name in (area.id, *area.aliases) if name in known]
    return (candidates[0] if len(candidates) == 1 else None), None


def _next_rank_key(item: dict[str, Any]) -> tuple[int, str]:
    return (int(item.get("attention_rank") or 0), str(item.get("work_id") or ""))


@router.get("/v1/next", response_model=None)
def work_next(
    stream: str = Query(
        ...,
        min_length=1,
        max_length=64,
        description=(
            "Stream key from "
            f"{Path(__file__).parents[1].name}/config/issue_streams.yaml (the caller's lane epic)."
        ),
    ),
    limit: int = Query(NEXT_DEFAULT_LIMIT, ge=1, le=NEXT_MAX_LIMIT),
    ctx: MonitorContext = Depends(get_ctx),
) -> dict[str, Any] | JSONResponse:
    """Stream-scoped actionable pick list served strictly from the warm cache (#6880).

    Never builds a cold projection: absent cache → 503 ``building`` with
    ``retry_after_s``. A present-but-expired cache is served as-is (honest
    ``cache_age_s``) while the shared single-flight refresh runs in the
    background so /next-only pollers converge without ever blocking — until
    age exceeds ``NEXT_MAX_STALE_S``, which fails closed with 503 ``stale``.
    The background build is one at a time. ``NEXT_BUILD_TIMEOUT_S`` is how
    long a caller waits; it does not cancel the build or free the slot. A
    build that finishes later still caches. A collector that never returns
    holds the slot until its thread exits (#6984, revised by #12649).
    ``stream`` also accepts unambiguous
    fleet-taxonomy area aliases (``infra`` → ``infra-harness``); an
    unreadable stream registry, or an alias registry needed to resolve the
    requested name, fails closed with 503 ``registry_unavailable`` rather than
    treating typos as an empty queue (#6890) or the name as unknown.
    """
    known = _known_streams(ctx)
    if known is None:
        return _next_error(
            503,
            {
                "error": "registry_unavailable",
                "message": "issue stream registry is unreadable; refusing to serve /next",
                "retry_after_s": NEXT_RETRY_AFTER_S,
            },
            headers={"Retry-After": str(int(NEXT_RETRY_AFTER_S))},
        )
    requested_stream = stream
    if stream not in known:
        aliased, alias_failure = _resolve_stream_alias(stream, known)
        if alias_failure is not None:
            return _next_error(
                503,
                {
                    "error": "registry_unavailable",
                    "message": "stream alias registry is unreadable; refusing to serve /next",
                    "diagnostic": alias_failure,
                    "retry_after_s": NEXT_RETRY_AFTER_S,
                },
                headers={"Retry-After": str(int(NEXT_RETRY_AFTER_S))},
            )
        if aliased is not None:
            stream = aliased
    if stream not in known:
        return _next_error(
            400,
            {
                "error": "unknown_stream",
                "message": f"unknown stream {requested_stream!r}",
                "valid_streams": known,
            },
        )

    _work_demand(ctx).touch()
    key = projection_cache_key({}, ctx)
    cached = cache_get_with_age(key, float("inf"))
    if cached is None or not isinstance(payload := cached[0], dict):
        return _next_error(
            503,
            {
                "error": "building",
                "message": "work projection cache is cold; retry shortly",
                "retry_after_s": NEXT_RETRY_AFTER_S,
            },
            headers={"Retry-After": str(int(NEXT_RETRY_AFTER_S))},
        )
    age = cached[1]
    if age >= NEXT_MAX_STALE_S:
        _get_or_create_build_task(key, {}, ctx)
        return _next_error(
            503,
            {
                "error": "stale",
                "message": (f"work projection cache age {age:.0f}s exceeds max stale {NEXT_MAX_STALE_S:.0f}s"),
                "cache_age_s": float(age),
                "max_stale_s": NEXT_MAX_STALE_S,
                "retry_after_s": NEXT_RETRY_AFTER_S,
            },
            headers={"Retry-After": str(int(NEXT_RETRY_AFTER_S))},
        )
    needs_refresh = age >= CACHE_TTL_S or _delegate_needs_refresh(payload) or _issues_need_refresh(payload, age)
    payload = _qualify_projection_age(payload, cache_age=float(age))
    if needs_refresh or any(
        (s.get("sections", {}).get("prs") or {}).get("status") == "stale" for s in payload.get("sources", [])
    ):
        _get_or_create_build_task(key, {}, ctx)
    items = [i for i in payload.get("items") or [] if isinstance(i, dict)]
    actionable = [i for i in items if is_actionable(i)]

    scoped = sorted((i for i in actionable if stream in _item_streams(i)), key=_next_rank_key)
    queue = [
        {
            "work_id": i.get("work_id"),
            "resource_kind": i.get("resource_kind"),
            "remote_id": i.get("remote_id"),
            "title": i.get("title") or "",
            "health": i.get("health"),
            "safe_next_action": i.get("safe_next_action") or {},
            "attention_rank": i.get("attention_rank"),
            "url": (i.get("urls") or {}).get("html"),
        }
        for i in scoped[:limit]
    ]

    counts: dict[str, int] = {name: 0 for name in known if name != stream}
    unscoped = 0
    for i in actionable:
        streams_of = _item_streams(i)
        if not streams_of:
            unscoped += 1
            continue
        for name in streams_of:
            if name != stream:
                counts[name] = counts.get(name, 0) + 1

    top_blockers = [
        {
            "work_id": i.get("work_id"),
            "resource_kind": i.get("resource_kind"),
            "title": i.get("title") or "",
            "health": i.get("health"),
            "action_code": str(((i.get("safe_next_action") or {}).get("code")) or ""),
            "streams": _item_streams(i),
        }
        for i in sorted(
            (i for i in actionable if i.get("health") == "OFF_TRACK"),
            key=_next_rank_key,
        )[:NEXT_TOP_BLOCKERS]
    ]

    # Honesty for the migration-pending lane (#6984): body-homed tickets whose
    # native sub-issue link is still pending are AT_RISK work the caller must
    # see either in the queue (when their body-derived membership includes
    # this stream) or named here with a reason — never only a silent bump of
    # unscoped_actionable_count.
    excluded_pending = [
        {
            "work_id": i.get("work_id"),
            "remote_id": i.get("remote_id"),
            "title": i.get("title") or "",
            "streams": _item_streams(i),
            "reason": ("no_stream_membership" if not _item_streams(i) else "scoped_to_other_stream"),
        }
        for i in sorted(
            (
                i
                for i in actionable
                if ((i.get("projections") or {}).get("stream") or {}).get("status") == "pending_native"
                and stream not in _item_streams(i)
            ),
            key=_next_rank_key,
        )
    ]

    body: dict[str, Any] = {
        "schema_version": "work-next.v1",
        "stream": stream,
        "generated_at": payload.get("generated_at"),
        "cache_age_s": float(age),
        "limit": limit,
        "queue": queue,
        "sources": [source for source in payload.get("sources", []) if source.get("source_id") == "public-monitor"],
        "denominator": payload.get("denominator", {}),
        "digest": {
            "other_streams": {
                "actionable_counts_by_stream": {k: counts[k] for k in sorted(counts)},
                "top_blockers": top_blockers,
            },
            "unscoped_actionable_count": unscoped,
            "unscoped_unknown": _unscoped_unknown_digest(items, stream),
            "excluded_pending_native": {
                "count": len(excluded_pending),
                "items": excluded_pending[:NEXT_MAX_LIMIT],
            },
        },
        "capabilities": {"mutation": False},
    }
    if requested_stream != stream:
        body["requested_stream"] = requested_stream
    return body


@router.get("/v1/capabilities")
def work_capabilities() -> dict[str, Any]:
    """Public-safe capability + optional private-source seam metadata."""
    return {
        "schema_version": "work-projection.v1",
        "schema_digest_sha256": schema_digest_sha256(),
        "public_repository_id": public_repository_id(),
        "mutation": False,
        "foundation_status": "FOUNDATION_COMPLETE",
        "budget": {"warm_target_s": WARM_TARGET_S, "timeout_s": TIMEOUT_S},
        "class4_endpoints": [
            "GET /api/delegate/active",
            "GET /api/delegate/tasks?status=all&limit<=500",
            "in-process formal-review summaries",
        ],
        "github_enumerations_per_refresh": 2,
        "private_source": private_capability_seam(),
        "saved_view_keys": sorted({"health", "kind", "lifecycle", "orphan", "repository_id", "source_id"}),
        "next_queue": {
            "route": "GET /api/work/v1/next",
            "params": {
                "stream": (
                    "required — stream key from "
                    f"{Path(__file__).parents[1].name}/config/issue_streams.yaml; the pick list is scoped to it. "
                    "Unambiguous fleet-taxonomy area aliases (e.g. infra → infra-harness) are accepted (#6984)"
                ),
                "limit": f"optional int, default {NEXT_DEFAULT_LIMIT}, max {NEXT_MAX_LIMIT}",
            },
            "served_from": (
                "warm projection cache only; 503 building + retry_after_s when cold; "
                f"503 stale when cache_age_s ≥ {int(NEXT_MAX_STALE_S)}s; "
                "never waits for a build; one background build at a time, "
                "and that build still caches when it finishes; "
                "503 registry_unavailable when the stream registry is unreadable"
            ),
        },
    }


@router.get("/v1/health")
async def work_health() -> dict[str, Any]:
    """Cheap liveness for the Work surface itself (not curriculum health)."""
    return {
        "ok": True,
        "surface": "work",
        "schema_version": "work-projection.v1",
        "foundation_status": "FOUNDATION_COMPLETE",
        "mutation": False,
    }
