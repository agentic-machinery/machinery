"""FastAPI router for local telemetry persistence.

This router owns per-tool timing telemetry from local hooks and the caller-scoped ``/api/telemetry/v1`` queries of
the ``telemetry-event.v2`` log (``lu_machinery.telemetry.query``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.config_layer import load_config_data
from lu_machinery.lib.readonly_sqlite import SQLiteConnection
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.task_record_store import display_status
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import process_report
from lu_machinery.telemetry import query as telemetry_query
from lu_machinery.telemetry import reader as telemetry_reader

from . import config as api_config
from . import git_hygiene_router, milestones_router, model_stats_router, ops_router, panel_values, planning
from .fleet_workers_collect import _placement_servers, _publishable_placement_id
from .monitor_context import MonitorContext, get_ctx, resolve_context
from .ops_router import _prometheus_vector as _default_prometheus_vector
from .opsec_sanitize import sanitize_text
from .project_state_router import BodyTooLargeError, read_json_body_bounded
from .repository_authority import _release_identity
from .runtime_router import local_body_read_access_refusal, local_body_read_refusal_response
from .snapshot_store import (
    SnapshotStoreReader,
    VisibilityProof,
    get_snapshot_reader,
    is_snapshot_serve_mode,
    read_periodic_snapshot_in_snapshot_mode,
    visibility_epoch_is_current,
)
from .state_helpers import (
    SWR_DORMANT_READ_WAIT_S,
    PeriodicSnapshot,
    cache_get_or_compute,
    cache_get_stored,
    cache_set,
    ctx_scoped_ttl_key,
)

if TYPE_CHECKING:
    from lu_machinery.review.first_pass_report import FirstPassInputs


_PROCESS_REPORT_REFRESH_S = 300.0


@dataclass(frozen=True)
class _ProcessReportSnapshot:
    report: dict[str, Any]
    model_stats: FirstPassInputs


def _process_report_snapshot(ctx: MonitorContext) -> PeriodicSnapshot[_ProcessReportSnapshot]:
    def build_snapshot() -> _ProcessReportSnapshot:
        batch_state = ctx.roots.batch_state_dir
        inputs = process_report.read_model_stats(batch_state)
        read = _open_read_for_query(batch_state, telemetry_query.TRUSTED_CALLER, None)
        return _ProcessReportSnapshot(process_report.build(read, model_stats=lambda: inputs), inputs)

    snapshot: PeriodicSnapshot[_ProcessReportSnapshot] = ctx.runtime.get_or_create_derived(
        "process-report",
        lambda: PeriodicSnapshot(build_snapshot, _PROCESS_REPORT_REFRESH_S, dormant_wait_s=SWR_DORMANT_READ_WAIT_S),
    )
    return snapshot


@asynccontextmanager
async def _telemetry_lifespan(app):
    ctx = getattr(app.state, "ctx", None)
    if ctx is None or getattr(app.state, "disable_background_loops", False) or getattr(app.state, "snapshot_mode", "legacy") == "snapshot":
        yield
        return
    async with _process_report_snapshot(ctx).lifespan():
        yield


router = APIRouter(prefix="/api/telemetry", tags=["telemetry"], lifespan=_telemetry_lifespan)
logger = logging.getLogger(__name__)
_WINDOWS = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}
# Rows older than the widest read window serve no query, so every write prunes them.
RETENTION = max(_WINDOWS.values())
# The table never holds more rows than this; a write drops the oldest beyond it.
MAX_STORED_ROWS = 200_000
# One hook payload is a few hundred bytes; anything far larger is refused unread.
MAX_BODY_BYTES = 4096
MAX_TEXT_LENGTH = 256
# A week, in milliseconds: far above any real tool call and well inside SQLite INTEGER.
MAX_DURATION_MS = 7 * 86_400_000


class ToolTimingIngest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ts: datetime
    tool_name: str = Field(..., min_length=1, max_length=MAX_TEXT_LENGTH)
    duration_ms: int = Field(..., ge=0, le=MAX_DURATION_MS)
    tool_use_id: str | None = Field(None, max_length=MAX_TEXT_LENGTH)
    session_id: str | None = Field(None, max_length=MAX_TEXT_LENGTH)
    failed: bool = False


def _tool_timings_path(ctx: MonitorContext | None = None) -> Path:
    return resolve_context(ctx).roots.state_root / "data" / "telemetry" / "tool_timings.db"



def _open_telemetry_db(ctx: MonitorContext, path: Path) -> SQLiteConnection:
    path.parent.mkdir(parents=True, exist_ok=True)
    return ctx._open_db(path)


def _isoformat_z(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _now_z() -> str:
    return _isoformat_z(datetime.now(UTC))


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _required_text(value: str | None, field: str) -> str:
    cleaned = _clean_text(value)
    if cleaned is None:
        raise HTTPException(status_code=422, detail=f"{field} must not be blank")
    return cleaned


def _init_db(ctx: MonitorContext | None = None, db_path: Path | None = None) -> None:
    resolved = resolve_context(ctx)
    path = db_path or _tool_timings_path(resolved)
    with closing(_open_telemetry_db(resolved, path)) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tool_timings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                tool_name   TEXT NOT NULL,
                duration_ms INTEGER NOT NULL,
                tool_use_id TEXT,
                session_id  TEXT,
                failed      INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_tt_ts ON tool_timings(ts);
            CREATE INDEX IF NOT EXISTS idx_tt_name_ts ON tool_timings(tool_name, ts);
        """)
        conn.commit()


def _percentile_ms(values: list[int], percentile: float) -> int:
    if not values:
        return 0
    if len(values) == 1:
        return values[0]

    rank = (len(values) - 1) * percentile
    lower = int(rank)
    upper = min(lower + 1, len(values) - 1)
    fraction = rank - lower
    return round(values[lower] + (values[upper] - values[lower]) * fraction)


def _window_start(window: str) -> str:
    delta = _WINDOWS.get(window)
    if delta is None:
        allowed = ", ".join(_WINDOWS)
        raise HTTPException(status_code=422, detail=f"window must be one of: {allowed}")
    return _isoformat_z(datetime.now(UTC) - delta)


@router.post("/tool-timings")
async def ingest_tool_timing(
    request: Request,
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Store one hook timing from a local caller; the body is read only after the local guard passes."""
    refusal = local_body_read_refusal_response(request)
    if refusal is not None:
        return refusal
    no_store = {"Cache-Control": "no-store"}
    try:
        payload = ToolTimingIngest.model_validate(await read_json_body_bounded(request, max_bytes=MAX_BODY_BYTES))
    except BodyTooLargeError:
        return JSONResponse(status_code=413, content={"detail": "request body too large"}, headers=no_store)
    except (ValueError, ValidationError):
        return JSONResponse(status_code=422, content={"detail": "invalid tool timing"}, headers=no_store)
    _store_tool_timing(ctx, payload)
    return JSONResponse(content={"ok": True}, headers=no_store)


def _store_tool_timing(ctx: MonitorContext, payload: ToolTimingIngest) -> None:
    _init_db(ctx)
    with closing(_open_telemetry_db(ctx, _tool_timings_path(ctx))) as conn:
        conn.execute(
            """
            INSERT INTO tool_timings (ts, tool_name, duration_ms, tool_use_id, session_id, failed)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                _isoformat_z(payload.ts),
                payload.tool_name,
                int(payload.duration_ms),
                payload.tool_use_id,
                payload.session_id,
                1 if payload.failed else 0,
            ),
        )
        conn.execute("DELETE FROM tool_timings WHERE ts < ?", (_isoformat_z(datetime.now(UTC) - RETENTION),))
        conn.execute(
            """
            DELETE FROM tool_timings WHERE id <= (
                SELECT id FROM tool_timings ORDER BY id DESC LIMIT 1 OFFSET ?
            )
            """,
            (MAX_STORED_ROWS,),
        )
        conn.commit()


@router.get("/tool-timings")
def read_tool_timings(
    window: str = Query("1h"),
    tool: str | None = Query(None, max_length=MAX_TEXT_LENGTH),
    ctx: MonitorContext = Depends(get_ctx),
) -> list[dict[str, Any]]:
    """Summarize stored timings per tool. A read never creates the database."""
    path = _tool_timings_path(ctx)
    start = _window_start(window)
    if not path.is_file():
        return []
    conditions = ["ts >= ?"]
    params: list[Any] = [start]
    if tool:
        conditions.append("tool_name = ?")
        params.append(tool)

    where = " AND ".join(conditions)
    # A table written before retention existed can exceed the cap: read at most the newest rows.
    params.append(MAX_STORED_ROWS)
    with closing(ctx._open_db(path, read_only=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT tool_name, duration_ms, failed FROM (
                SELECT tool_name, duration_ms, failed
                FROM tool_timings
                WHERE {where}
                ORDER BY id DESC
                LIMIT ?
            )
            ORDER BY tool_name, duration_ms
            """,
            params,
        ).fetchall()

    durations: dict[str, list[int]] = defaultdict(list)
    failures: dict[str, int] = defaultdict(int)
    for row in rows:
        tool_name = str(row["tool_name"])
        durations[tool_name].append(int(row["duration_ms"]))
        failures[tool_name] += int(row["failed"])

    results = []
    for tool_name, values in durations.items():
        count = len(values)
        results.append({
            "tool_name": tool_name,
            "count": count,
            "p50_ms": _percentile_ms(values, 0.50),
            "p95_ms": _percentile_ms(values, 0.95),
            "p99_ms": _percentile_ms(values, 0.99),
            "mean_ms": round(sum(values) / count),
            "failure_count": failures[tool_name],
        })

    return sorted(results, key=lambda item: (-item["count"], item["tool_name"]))




# --- /api/telemetry/v1: caller-scoped telemetry queries (TRACETEL-1128 plan Slice 4) ----------------------------------
#
# Caller scope comes from the connection, never from a header or parameter the caller writes: a request that passes
# the shared local body-read guard (bound loopback listener, direct loopback peer, exact Host, no Forwarded or
# X-Forwarded-* header, same-origin browser headers) is the trusted local caller and also reads the private scope;
# every other request is public and reads confirmed-public events only. Any identifier the caller may not see answers
# exactly like an unknown one (404 ``not_found``), so a public answer never depends on private data.

_NO_STORE = {"Cache-Control": "no-store"}
# Queue scans off the event loop and the shared request pool. Each scan can read both retained scopes.
_query_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="telemetry-query")
_REVISION_TTL_S = 60.0
_revision_cache: dict[str, tuple[float, str | None]] = {}


@dataclass
class _WaveCache:
    """One audience and one wave. Public owners travel with the render context."""

    proof: VisibilityProof | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    reads: dict[Path | tuple[Path, str], tuple[telemetry_query._Read, float]] = field(default_factory=dict)
    inflight: dict[Path | tuple[Path, str], threading.Event] = field(default_factory=dict)
    active: bool = True
    reports: dict[Path, dict[str, Any]] = field(default_factory=dict)
    failed: set[Path | tuple[Path, str]] = field(default_factory=set)

    def close(self) -> None:
        with self.lock:
            self.active = False
            self.reads.clear()
            self.reports.clear()
            self.failed.clear()
            for waiter in self.inflight.values():
                waiter.set()
            self.inflight.clear()

    def check_public(self) -> VisibilityProof:
        if (not self.active or self is not _public_wave.get() or self.proof is None
                or self.proof.confirmed != telemetry_reader.confirmed_public_pairs()
                or not visibility_epoch_is_current(self.proof.observed_at, time.time())):
            raise telemetry_query.Unavailable("public telemetry wave unconfirmed")
        return self.proof


_public_wave: ContextVar[_WaveCache | None] = ContextVar("public_telemetry_wave", default=None)


@contextmanager
def reuse_public_wave_reads(proof: VisibilityProof) -> Iterator[None]:
    """Wave 3 only. A late executor job keeps its closed owner, never the next wave."""
    if not proof.confirmed <= proof.registry or not visibility_epoch_is_current(proof.observed_at, time.time()):
        raise telemetry_query.Unavailable("public telemetry wave unconfirmed")
    wave = _WaveCache(proof)
    token = _public_wave.set(wave)
    try:
        with telemetry_reader.public_visibility(proof.confirmed):
            yield
    finally:
        wave.close()
        _public_wave.reset(token)


_wave_cache_lock = threading.Lock()
_active_trusted_wave: _WaveCache | None = None
_active_trusted_wave_depth: int = 0


@contextmanager
def reuse_wave_reads() -> Iterator[None]:
    """Share materialized trusted ``_Read`` instances across one trusted pass, then discard that wave's cache."""
    global _active_trusted_wave, _active_trusted_wave_depth
    with _wave_cache_lock:
        if _active_trusted_wave is None:
            _active_trusted_wave = _WaveCache()
        wave = _active_trusted_wave
        _active_trusted_wave_depth += 1
    try:
        yield
    finally:
        with _wave_cache_lock:
            _active_trusted_wave_depth = max(0, _active_trusted_wave_depth - 1)
            if _active_trusted_wave_depth == 0 and _active_trusted_wave is wave:
                _active_trusted_wave = None
                wave.close()


def wave_read_loaded_at() -> float | None:
    """Charge every window for time since its audience's initial scan."""
    wave = _public_wave.get()
    if wave is None:
        with _wave_cache_lock:
            wave = _active_trusted_wave
    if wave is None:
        return None
    with wave.lock:
        return min((loaded_at for _, loaded_at in wave.reads.values()), default=None)


def _open_read_for_query(
    batch_state: Path,
    caller: telemetry_query.Caller,
    host_id: str | None,
    wave: _WaveCache | None = None,
) -> telemetry_query._Read:
    if host_id is not None:
        return telemetry_query.open_read(batch_state, caller, host_id=host_id)
    key: Path | tuple[Path, str] = batch_state
    if caller is telemetry_query.PUBLIC_CALLER:
        wave = wave or _public_wave.get()
        if wave is not None:
            key = (batch_state, wave.check_public().digest)
    elif caller is telemetry_query.TRUSTED_CALLER:
        if wave is None:
            with _wave_cache_lock:
                wave = _active_trusted_wave
        if wave is not None and wave.proof is not None:
            raise telemetry_query.Unavailable("wrong telemetry audience")
    else:
        raise telemetry_query.QueryError("unknown caller scope")
    if wave is None:
        return telemetry_query.open_read(batch_state, caller, host_id=None)
    while True:
        with wave.lock:
            if not wave.active:
                raise telemetry_query.Unavailable("telemetry wave ended")
            if wave.proof is not None:
                wave.check_public()
            if key in wave.failed:
                raise telemetry_query.Unavailable("wave read failed")
            cached = wave.reads.get(key)
            if cached is not None:
                return cached[0]
            waiter = wave.inflight.get(key)
            if waiter is None:
                event = threading.Event()
                wave.inflight[key] = event
                break
        # Wait outside the wave lock; another wave has its own _WaveCache instance.
        waiter.wait()
    try:
        loaded_at = time.time()
        read = telemetry_query.open_read(batch_state, caller, host_id=None)
        read._wave_events = []  # Preserve as-of pagination without reclassifying the log.
        _ = read.all_events
        _ = read.events
        _ = read.stage_events
        with wave.lock:
            if wave.proof is not None:
                wave.check_public()
            if wave.active:
                wave.reads[key] = (read, loaded_at)
        return read
    except Exception:
        with wave.lock:
            if wave.active:
                wave.failed.add(key)
        raise
    finally:
        with wave.lock:
            wave.inflight.pop(key, None)
        event.set()


def _caller(request: Request) -> telemetry_query.Caller:
    if local_body_read_access_refusal(request) is None:
        return telemetry_query.TRUSTED_CALLER
    return telemetry_query.PUBLIC_CALLER


def live_revision(ctx: MonitorContext) -> str | None:
    """The serving code's ``service_code.commit_sha`` (release manifest or checkout HEAD); None when unknown.

    Cached for a minute per project root: a deploy replaces the release directory and restarts the service.
    """
    root = ctx.roots.project_root
    key = str(root)
    now = time.monotonic()
    cached = _revision_cache.get(key)
    if cached is not None and now - cached[0] < _REVISION_TTL_S:
        return cached[1]
    try:
        sha = _release_identity(root.resolve(strict=True)).get("commit_sha")
    except (OSError, RuntimeError):  # RepositoryAuthorityError, and a 3.12 symlink loop, are RuntimeErrors
        sha = None
    _revision_cache[key] = (now, sha if isinstance(sha, str) else None)
    return _revision_cache[key][1]


async def _answer(request: Request, ctx: MonitorContext, run: Any, *, host_id: str | None = None) -> JSONResponse:
    # A queued spec may first reach a worker *after* its wave has ended.
    # Capture the owner before submission so it cannot load into a later wave.
    caller = _caller(request)
    with _wave_cache_lock:
        wave = _active_trusted_wave if caller is telemetry_query.TRUSTED_CALLER else _public_wave.get()

    async def execute() -> JSONResponse:
        return await asyncio.get_running_loop().run_in_executor(
            _query_executor, copy_context().run, _run_query, ctx.roots.batch_state_dir, caller, run, host_id, wave)

    return await _with_visibility(ctx, caller, execute)


async def _with_visibility(
    ctx: MonitorContext, caller: telemetry_query.Caller, execute: Callable[[], Awaitable[JSONResponse]],
) -> JSONResponse:
    # Collector renders already have a scoped proof and a post-render check.
    if caller is telemetry_query.TRUSTED_CALLER or telemetry_reader.confirmed_public_pairs() is not None:
        return await execute()
    reader = get_snapshot_reader(ctx)
    proof = await asyncio.to_thread(reader.current_visibility)
    if proof is not None:
        with telemetry_reader.public_visibility(proof.confirmed):
            response = await execute()
        if proof.matches(await asyncio.to_thread(reader.current_visibility)):
            return response
    elif not is_snapshot_serve_mode(ctx):
        # Legacy Monitor has no collector. Its local PR reading confirms zero
        # repositories during an outage, so public queries can still answer.
        confirmed = await asyncio.to_thread(git_hygiene_router.confirmed_public_by_key, ctx)
        with telemetry_reader.public_visibility(confirmed):
            response = await execute()
        if not confirmed or confirmed == await asyncio.to_thread(git_hygiene_router.confirmed_public_by_key, ctx):
            return response
    return JSONResponse(status_code=503, content={"detail": "telemetry_unavailable"}, headers=_NO_STORE)


def _run_query(
    batch_state: Path, caller: telemetry_query.Caller, run: Any, host_id: str | None, wave: _WaveCache | None,
) -> JSONResponse:
    try:
        read = (telemetry_query.open_read(batch_state, caller, host_id=host_id) if wave is None
                else _open_read_for_query(batch_state, caller, host_id, wave))
        body = run(read)
    except telemetry_query.NotFound:
        return JSONResponse(status_code=404, content={"detail": "not_found"}, headers=_NO_STORE)
    except telemetry_query.QueryError as exc:
        logger.warning("telemetry query rejected: %s", str(exc).replace("\r", " ").replace("\n", " "))
        return JSONResponse(
            status_code=422,
            content={"detail": "invalid_query", "message": "Invalid telemetry query parameters"},
            headers=_NO_STORE,
        )
    except telemetry_query.Unavailable:
        return JSONResponse(status_code=503, content={"detail": "telemetry_unavailable"}, headers=_NO_STORE)
    return JSONResponse(content=body, headers=_NO_STORE)


@router.get("/v1/trace/{task_id}")
async def telemetry_v1_trace(task_id: str, request: Request, offset: int = Query(0),
                             host_id: str | None = Query(None),
                             ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """One task's ticket, acceptance criteria and timeline through review, CI and the merge group."""
    return await _answer(request, ctx, lambda read: telemetry_query.trace(
        read, task_id, state_root=ctx.roots.state_root, offset=offset), host_id=host_id)


@router.get("/v1/work-item")
async def telemetry_v1_work_item(request: Request, ticket: str | None = Query(None),
                                 repo: str | None = Query(None), pr: int | None = Query(None),
                                 offset: int = Query(0), host_id: str | None = Query(None),
                                 ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """One work item's timeline by ticket or by repository and PR."""
    return await _answer(request, ctx, lambda read: telemetry_query.work_item(
        read, ticket=ticket, repo=repo, pr=pr, state_root=ctx.roots.state_root, offset=offset), host_id=host_id)


# The steering view's failure groups: the public scope only, the last six hours.
FAILURES_TTL_S = 120.0
FAILURES_WINDOW_HOURS = 6


def _public_failures(ctx: MonitorContext) -> dict[str, Any]:
    observed_at = _now_z()
    try:
        read = _open_read_for_query(ctx.roots.batch_state_dir, telemetry_query.PUBLIC_CALLER, None)
        if _public_wave.get() is not None and (loaded := wave_read_loaded_at()) is not None:
            observed_at = _isoformat_z(datetime.fromtimestamp(loaded, UTC))
        body = telemetry_query.errors(read, hours=FAILURES_WINDOW_HOURS)
    except (telemetry_query.QueryError, telemetry_query.Unavailable, OSError, sqlite3.Error):
        return {"status": "unknown", "reason": "telemetry_unavailable", "observed_at": observed_at}
    result, denominators = body.get("result") or {}, body.get("denominators") or {}
    # Counts only: the failure rows carry event text, which never leaves this reading.
    return {"status": "ok", "observed_at": observed_at,
            "failures_by_stage": result.get("failures_by_stage") or {},
            "failures_by_code": result.get("failures_by_code") or {},
            "events_considered": denominators.get("events_considered"),
            "log_complete": denominators.get("log_complete") is True}


def store_wave_failures(ctx: MonitorContext, database: Path, proof: VisibilityProof, payload: dict[str, Any]) -> None:
    cache_set(ctx_scoped_ttl_key(ctx, "telemetry", "public-failures"), (database, proof, payload))


def warm_public_failures(ctx: MonitorContext) -> None:
    """Keep the public failure groups current without a page open: one scan per TTL at most."""
    cache_get_or_compute(ctx_scoped_ttl_key(ctx, "telemetry", "public-failures"), FAILURES_TTL_S,
                         lambda: _public_failures(ctx))


def stored_public_failures(ctx: MonitorContext) -> dict[str, Any] | None:
    """The last public failure reading, never a new one; None before the first."""
    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "telemetry", "public-failures"))
    if stored is not None and isinstance(stored[0], tuple):
        database, proof, payload = stored[0]
        reader: SnapshotStoreReader = ctx.runtime.get_or_create_resource(
            f"telemetry-wave-reader:{database}", lambda: SnapshotStoreReader(database),
        )
        if (isinstance(payload, dict) and visibility_epoch_is_current(proof.observed_at, time.time())
                and proof.matches(reader.current_visibility())):
            return payload
        return None
    return stored[0] if stored is not None and isinstance(stored[0], dict) else None


# --- Monitor health projection on /api/telemetry/v1/errors?view=monitor (#2594) --------------------------------------

_TASK_META_MAX_BYTES = 256 * 1024
_STAGE_PLAIN = {"admission": "Start check", "run": "Run", "review": "Review", "ci": "Automated checks (CI)",
                "merge_group": "Merge queue", "landing": "Merge"}
_RECOVERY_PLAIN = {
    "later_attempt_succeeded": "A later attempt succeeded",
    "later_review_recorded": "A later review verdict was recorded on this revision",
    "later_ci_passed_same_head": "A later check passed on the same revision",
    "pr_merged": "The change merged later",
}
_COMPARISON_UNKNOWN = "Could not tell whether there was a change: "
_COMPARISON_DETAILS = {
    "git_timeout": "the Git comparison timed out",
    "git_failed": "Git could not compare the starting and final commits",
    "count_missing": "the commit count was missing",
}
# Single table from typed code to (symptom, cause_plain, next_check); None next_check omits boilerplate repeating the button.
_CODE_COPY: dict[str, tuple[str, str, str | None]] = {
    "admission_capacity": ("Not started when requested", "No free worker slot on the host", "Check host slot room before retrying."),
    "route_eligibility": ("Not started when requested", "Selected model route was not eligible", "Check route eligibility before retrying."),
    "review_setup_refusal": ("Not started when requested", "Review prerequisites were not met", "Check review prerequisites before retrying."),
    "account_check": ("Not started when requested", "Account quota or sign-in check refused start", "Check account status before retrying."),
    "headroom": ("Not started when requested", "Not enough account headroom left", "Wait for headroom to recover before retrying."),
    "boundary_refusal": ("Not started when requested", "Workspace or path safety check refused start", "Check owned paths before retrying."),
    "worker_placement": ("Not started when requested", "No eligible host available for worker placement", "Check host placement availability before retrying."),
    "setup_refusal": ("Not started when requested", "Dispatch setup prerequisites failed", "Check dispatch setup prerequisites before retrying."),
    "model_unavailable": ("Not started when requested", "Selected model or provider route is unavailable", "Check provider health or route availability."),
    "stdout_silence_timeout": ("Timed out with no output", "No output before the silence limit", None),
    "process_deadline_timeout": ("Timed out before finishing", "Exceeded the hard time limit", None),
    "placed_provider_deadline_timeout": ("Timed out before finishing", "Exceeded the placed provider time limit", None),
    "scope_runtime_max_timeout": ("Timed out before finishing", "Exceeded the maximum run time", None),
    "initial_response_timeout": ("Timed out waiting for first response", "No initial response from the agent", "Check provider health."),
    "startup_gate_timeout": ("Timed out during startup", "Startup gate did not complete in time", "Check startup hook health."),
    "admission_lock_timeout": ("Timed out waiting for admission lock", "Another dispatch held the admission lock", "Check for wedged admission locks."),
    "worktree_lock_timeout": ("Timed out waiting for worktree lock", "Another process held the worktree lock", "Check for wedged worktree locks."),
    "provider_retry_deadline_timeout": ("Timed out retrying provider", "Provider retries exceeded the retry deadline", "Check provider health."),
    "outside_owned_paths": ("Finished without a valid deliverable", "Edited files outside owned paths", "Keep changes inside owned paths or request a path grant."),
    "no_commits_no_changes": ("Finished without a deliverable", "The worker made no change", None),
    "commit_count_unknown": ("Change could not be verified", _COMPARISON_UNKNOWN + "Git returned no commit count", None),
    "no_commits_or_unknown": ("Finished without a deliverable", _COMPARISON_UNKNOWN + "the older record did not distinguish an empty comparison from a failed one", None),
    "owned_paths_verification_failed": ("Change could not be verified", "Could not verify which files the worker changed", None),
    "changes_report_missing_or_invalid": ("Change report failed validation", "The worker's change report was missing or invalid", None),
    "worker_memory_cap_oom": ("Worker stopped", "The worker reached its memory limit", None),
    "publication_unverifiable": ("Change could not be verified", "Could not verify that the change was published", None),
    "placement_landing_refused": ("Change could not be accepted", "The receiving server refused the change", None),
    "paths_unverifiable": ("Change could not be verified", "Could not verify the changed files", None),
    "not_descendant": ("Change could not be accepted", "The change did not build on the starting commit", None),
    "commit_missing": ("Change could not be verified", "The expected commit was missing", None),
    "exec_failed": ("Worker stopped", "The command could not run", None),
    "orphaned_child_tasks": ("Worker stopped", "The worker left child tasks running", None),
    "placed_site_deps_invalid": ("Worker setup failed", "The worker's site dependencies were invalid", None),
    "placement_start_unknown": ("Worker setup failed", "Could not verify that the remote worker started", None),
    "placement_sources_binding_invalid": ("Source check failed", "The worker could not connect to the assigned source service", None),
    "placement_sources_protocol_unproven": ("Source check failed", "Could not verify the source service protocol", None),
    "placement_sources_read_transport": ("Source check failed", "The connection failed while reading sources", None),
    "placement_sources_read_unproven": ("Source check failed", "Could not verify the source lookup", None),
    "review_test_environment_stale": ("Review could not run", "The review test environment was out of date", None),
    "review_test_environment_unavailable": ("Review could not run", "The review test environment was unavailable", None),
    "worktree_dirty_or_unknown": ("Finished without a valid deliverable", "Worktree left uncommitted changes", "Commit or clean worktree residue before settling."),
    "work_not_pushed_or_unknown": ("Finished without a valid deliverable", "Commits were not pushed to the remote branch", "Check push logs and push the branch."),
    "placement_commits_missing": ("Finished without a valid deliverable", "Placed write run produced no commit bundle", None),
    "placement_no_deliverable": ("Finished without a valid deliverable", "Placed run finished without a deliverable", None),
    "missing_final_message": ("Finished without a valid deliverable", "Worker exited without a final report", None),
    "orchestrator_blocked": ("Coordinator stopped blocked", "Coordinator reported a blocker", None),
    "orchestrator_handoff": ("Coordinator ended its turn before delivering", "Coordinator handed off before delivering", "Check whether the successor continued this work."),
    "orchestrator_orphaned_children": ("Coordinator settled with live children", "Child tasks were still running at settlement", "Check active child tasks."),
    "rate_limited": ("Stopped by provider rate limit", "Provider rate limit reached", "Wait for account headroom to reset."),
    "cancelled": ("Cancelled before finishing", "Cancelled on purpose", "Not counted as a failure."),
    "settlement_cause_not_recorded": ("Run finished without a recorded cause", "Measuring or reporting fault", "Inspect missing telemetry fields."),
    "ci_attempt_not_bound": ("CI result could not be bound to an exact attempt", "Measuring or reporting fault", "Inspect CI binding fields."),
    "ci_conclusion_unavailable": ("CI result had no readable conclusion", "Measuring or reporting fault", "Inspect CI binding fields."),
    "ci_binding_reason_not_recorded": ("CI result could not be bound to this change", "Measuring or reporting fault", "Inspect CI binding fields."),
}
_MONITOR_PROJECTS = api_config.monitor_projects
_CACHED_TOKEN_SNAPSHOT = model_stats_router.cached_snapshot
_STORED_ALERTS = ops_router.stored_alerts
_STORED_MILESTONES = milestones_router.stored_milestones
_STORED_PULL_REQUESTS = git_hygiene_router.stored_pull_requests


def _stream_names() -> dict[str, str]:
    """Read stream display names from the stream registry and coordinator_reporting.yaml (no hardcoded names)."""
    names: dict[str, str] = {}
    try:
        for repo in ("public", "machinery"):
            for name, epics in load_registry(repo=repo).items():
                label = ("Machinery epics" if repo == "machinery" else "Curriculum epics") if name == "epics" else f"{name.replace('-', ' ').capitalize()} coordinator"
                for epic in epics:
                    names[f"epic:{epic}"] = label
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        pass
    try:
        for row in load_config_data("coordinator_reporting.yaml").get("streams") or ():
            area = row.get("area_name") or row.get("name") if isinstance(row, dict) else None
            if isinstance(row, dict) and type(row.get("epic")) is int and isinstance(area, str) and area.strip():
                names[f"epic:{row['epic']}"] = area.strip()
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        pass
    return names


def _format_owner(raw: str | None, stream_names: dict[str, str]) -> str | None:
    if not raw:
        return None
    if raw == "claude-cto":
        return "CTO"
    if raw in stream_names:
        return stream_names[raw]
    if raw.startswith("epic:") and raw[5:].isdigit():
        return f"stream {raw[5:]}"
    return None


def _stored_titles(ctx: MonitorContext, mp: api_config.MonitorProjects) -> tuple[dict[tuple[str, int], str], dict[tuple[str, int], tuple[str, str | None]]]:
    """Read public issue and PR titles from already-stored Monitor caches; never makes a GitHub call."""
    issues: dict[tuple[str, int], str] = {}
    prs: dict[tuple[str, int], tuple[str, str | None]] = {}

    def _public_slug(row: object) -> str | None:
        if not isinstance(row, dict) or row.get("private") is not False or row.get("key") in mp.hidden:
            return None
        slug = row.get("repository")
        return slug.lower() if isinstance(slug, str) and slug and slug.lower() not in mp.hidden_slugs else None

    def _add_prs(rows: object, field: str, *, overwrite: bool) -> None:
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or row.get("private") is not False or row.get("key") in mp.hidden:
                continue
            rslug = row.get("repository")
            if isinstance(rslug, str) and rslug.lower() in mp.hidden_slugs:
                continue
            keys = [*(k for k in (row.get("key"),) if isinstance(k, str) and k), *([rslug.lower()] if isinstance(rslug, str) and rslug else [])]
            for pr in row.get(field) or ():
                if isinstance(pr, dict) and type(num := pr.get("number")) is int and num > 0 and isinstance(t := pr.get("title"), str) and (clean := sanitize_text(t).strip()):
                    val = (clean, pr.get("url") if isinstance(pr.get("url"), str) and pr["url"].startswith("https://github.com/") else None)
                    for k in keys:
                        prs[(k, num)] = val if overwrite else prs.get((k, num), val)

    try:
        confirmed = git_hygiene_router.confirmed_public_by_key(ctx)
        stored_iss = planning._cached(ctx, "issues", planning.ISSUE_REFRESH_S, planning.collect_issues, schedule=False)
        if stored_iss is not None and isinstance(snap := stored_iss[0], planning.IssueSnapshot):
            snap = planning._served_public(snap, confirmed)
            for (slug, num), card in snap.issues.items():
                if slug in snap.public and slug.lower() not in mp.hidden_slugs and isinstance(card.title, str) and (clean := sanitize_text(card.title).strip()):
                    issues[(slug.lower(), num)] = clean
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        pass
    try:
        ms = _STORED_MILESTONES(ctx, schedule_refresh=False)
        if isinstance(ms, dict):
            for row in ms.get("repositories") or ():
                if ms_slug := _public_slug(row):
                    for m in row.get("milestones") or ():
                        for iss in (m.get("issues") or ()) if isinstance(m, dict) else ():
                            if isinstance(iss, dict) and type(iss_num := iss.get("number")) is int and iss_num > 0 and isinstance(t := iss.get("title"), str) and (clean := sanitize_text(t).strip()):
                                issues.setdefault((ms_slug, iss_num), clean)
            if isinstance(hist := ms.get("history"), dict):
                _add_prs(hist.get("repositories"), "landed_recently", overwrite=False)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        pass
    try:
        stored_pr = _STORED_PULL_REQUESTS(ctx, schedule_refresh=False)
        if stored_pr is not None and isinstance(stored_pr[0], dict):
            _add_prs(stored_pr[0].get("repositories"), "pull_requests", overwrite=True)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        pass
    return issues, prs


def _read_task_metadata(batch_state: Path, task_id: str | None, expected_repo: str | None,
                        caller: telemetry_query.Caller) -> dict[str, Any] | None:
    """Only trusted callers can enrich a telemetry event from a bounded task record."""
    if caller is not telemetry_query.TRUSTED_CALLER or not task_id or not telemetry_emit._TASK_ID.match(task_id):
        return None
    try:
        dir_fd = os.open(batch_state / "tasks", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(safe_open_below(dir_fd, f"{task_id}.json", os.O_RDONLY), "rb") as stream:
            raw = stream.read(_TASK_META_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        rec = json_depth.loads(raw, max_depth=32) if len(raw) <= _TASK_META_MAX_BYTES else None
    except (ValueError, RecursionError):
        return None
    if not isinstance(rec, dict) or (expected_repo and isinstance(rec.get("repo"), str) and rec["repo"] and rec["repo"] != expected_repo):
        return None
    return {key: rec.get(key) for key in (
        "parent_stream", "initiator", "run_nonce", "no_deliverable_reason", "commits_ahead", "worktree_dirty_on_exit",
    )}


def _task_owner(rec: dict[str, Any], stream_names: dict[str, str]) -> str | None:
    for key in ("parent_stream", "initiator"):
        if (
            isinstance(val := rec.get(key), str) and (cleaned := val.strip()) and len(cleaned) <= 128
            and not any(ord(c) < 32 for c in cleaned) and (formatted := _format_owner(cleaned, stream_names))
        ):
            return formatted
    return None


def _proj(name: str, status: str, *, key: str | None = None, accent: str | None = None, note: str | None = None) -> dict[str, Any]:
    return {"name": name, "key": key, "accent": accent, "status": status, "note": note}


def _project_attribution(repo: str | None, visibility: str, ticket: object, mp: api_config.MonitorProjects) -> dict[str, Any]:
    if mp.reason is not None:
        return _proj("Project unknown", "configuration_error", note="Project configuration error")
    if repo is None:
        return _proj("Project unknown", "unknown", note="No repository recorded")
    if repo in mp.hidden:
        return _proj("Details withheld", "withheld")
    if visibility == telemetry_emit.PRIVATE:
        return _proj("Private infrastructure" if mp.aggregate_keys.get(repo) == "infra-private" else "Private project", "private")
    active_slug = mp.active_slugs.get(repo)
    if isinstance(ticket, str) and "#" in ticket and active_slug is not None and ticket.partition("#")[0].strip().lower() != active_slug:
        return _proj("Project mismatch", "mismatch", note="Repository and issue link disagree")
    if (named := mp.named.get(repo)) is not None and active_slug is not None:
        return _proj(named.name, "named", key=named.key, accent=named.accent)
    if repo == "machinery" and active_slug is not None:
        return _proj("Machinery", "public_other", key="machinery")
    if active_slug is not None:
        return _proj("Other public project", "public_other")
    return _proj("Project unknown", "unknown", note="Repository not in active catalog")


_HEX_TASK_ID_RE = re.compile(r"^[0-9a-fA-F]{8,}$")


def _work_label(item: dict[str, Any], project: dict[str, Any], drill: dict[str, Any], mp: api_config.MonitorProjects,
                issue_titles: dict[tuple[str, int], str], pr_titles: dict[tuple[str, int], tuple[str, str | None]],
                ) -> tuple[str, dict[str, str] | None]:
    if item.get("visibility") == telemetry_emit.PRIVATE or project["status"] in {"private", "withheld"}:
        return "Private work item (details withheld)", None
    if project["status"] == "mismatch":
        return "Attribution mismatch", None
    repo = item.get("repo") if isinstance(item.get("repo"), str) else None
    slug = mp.active_slugs.get(repo) if repo else None
    if type(pr := item.get("pr")) is int and pr > 0 and repo and slug:
        title, url = pr_titles.get((repo, pr)) or pr_titles.get((slug.lower(), pr)) or (None, None)
        safe_url = url if isinstance(url, str) and url.lower().startswith(f"https://github.com/{slug.lower()}/pull/") else f"https://github.com/{slug}/pull/{pr}"
        return title or f"PR #{pr}", {"label": f"PR #{pr}", "url": safe_url}
    if isinstance(ticket := item.get("ticket"), str) and "#" in ticket and (raw_num := ticket.rsplit("#", 1)[1]).isascii() and raw_num.isdigit() and (num := int(raw_num)) > 0 and slug:
        title = issue_titles.get((slug.lower(), num))
        return title or f"issue #{num}", {"label": f"#{num}", "url": f"https://github.com/{slug}/issues/{num}"}
    if repo == "machinery" and slug:
        for candidate in (item.get("logical_task_id"), drill.get("requested_task_id"), drill.get("task_id")):
            if isinstance(candidate, str) and candidate and not _HEX_TASK_ID_RE.match(candidate):
                return candidate, None
    return "Recorded task", None


def _describe_item(item: dict[str, Any], *, is_refused: bool, is_cancelled: bool,
                   is_unknown: bool) -> tuple[str, str, bool, str | None]:
    if is_cancelled:
        return "Cancelled before finishing", "Cancelled on purpose", True, "Not counted as a failure."
    code = (
        str(item.get("latest_reason") or "") if is_refused
        else str(item.get("unknown_reason") or "") if is_unknown
        else str(item.get("timeout_code") or item.get("settle_cause") or item.get("status") or item.get("conclusion") or "")
    )
    if code in _CODE_COPY:
        symptom, cause, next_check = _CODE_COPY[code]
        if is_refused and item.get("started_later"):
            return "Not started when requested; started later", cause, True, "No action needed; the task started later."
        return symptom, cause, not is_unknown and code != "no_commits_or_unknown", next_check
    if is_refused:
        known = bool(code and code != "reason_unknown")
        return ("Not started when requested; started later" if item.get("started_later") else "Not started when requested",
                "Recorded start refusal (see timeline)" if known else "Cause unknown", known,
                None if known else "Check host capacity or route eligibility before retrying.")
    if is_unknown:
        return "Outcome could not be classified", "Cause unknown (measuring fault)", False, "Inspect missing telemetry fields."
    if item.get("stage") == "ci":
        jobs = item.get("failed_jobs")
        suffix = f" ({jobs} failing job{'s' if jobs != 1 else ''})" if type(jobs) is int and jobs > 0 else ""
        return f"Automated checks failed{suffix}", "Cause unknown", False, "Inspect failing tests for this exact attempt."
    if item.get("stage") == "merge_group":
        return "Merge queue checks failed", "Cause unknown", False, "Inspect merge-queue checks for this attempt."
    symptom = {"no_deliverable": "Finished without producing a change", "timeout": "Timed out before finishing",
               "crashed": "Stopped unexpectedly"}.get(str(item.get("status") or ""), "Run ended with an error")
    recorded = bool(item.get("timeout_code") or item.get("settle_cause"))
    return symptom, ("Recorded cause (see timeline)" if recorded else "Cause unknown"), recorded, None


def _reporting_alerts_reading(ctx: MonitorContext) -> dict[str, Any]:
    stored = _STORED_ALERTS(ctx)
    base = {"observed_at": stored.get("observed_at") if isinstance(stored, dict) else None,
            "stale_after_s": ops_router.ALERTS_STALE_AFTER_S, "source": "alertmanager:v2",
            "causal_link_to_work_failures": False}
    if not isinstance(stored, dict) or stored.get("status") != "ok":
        reason = stored.get("reason_code") if isinstance(stored, dict) else None
        return {**base, "status": "unknown", "reason": reason or "alerts_unavailable", "heartbeat": None, "alerts": []}
    age_s = panel_values.observation_age_s(stored.get("observed_at"))
    stale = age_s is None or age_s > ops_router.ALERTS_STALE_AFTER_S
    rows = [{**row, "owner": row.get("owner") or ops_router.alert_owner(str(row.get("alertname") or ""))}
            for row in stored.get("alerts") or () if isinstance(row, dict)]
    return {**base, "status": "stale" if stale else "ok", "reason": "alerts_stale" if stale else None,
            "heartbeat": stored.get("heartbeat"), "alerts": rows}


def _token_freshness_reading(ctx: MonitorContext, caller: telemetry_query.Caller,
                             alerts: dict[str, Any]) -> dict[str, Any]:
    copy = ops_router.alert_copy("TokenDataStale") or {
        "alertname": "TokenDataStale", "title": "Token usage readings are stale",
        "meaning": "Token usage data has not been updated in time.",
        "next_step": "Monitor: API and pages checks the usage collector and restores reporting.", "owner": "Monitor: API and pages",
    }
    bound_s = model_stats_router.FRESHNESS_BOUND_SECONDS
    alert_firing = (any(r.get("alertname") == "TokenDataStale" for r in alerts.get("alerts") or ())
                    if alerts.get("status") == "ok" else None)
    base = {"stale_after_s": bound_s, "source": "model_stats:token_snapshot", "alert_firing": alert_firing,
            "absence_is_not_fresh": True, "alert_copy": copy}
    stored = _CACHED_TOKEN_SNAPSHOT(ctx, public_only=(caller is telemetry_query.PUBLIC_CALLER), schedule_refresh=False)
    if stored is None:
        return {**base, "state": "stale" if alert_firing is True else "unknown", "cost_state": "unknown",
                "reason": "token_data_stale_alert" if alert_firing is True else "snapshot_not_recorded",
                "observed_at": None, "age_s": None}
    _, age_s = stored
    is_stale = age_s > bound_s or alert_firing is True
    reason: str | None = ("snapshot_stale" if age_s > bound_s else "token_data_stale_alert") if is_stale else None
    return {**base, "state": "stale" if is_stale else "fresh", "reason": reason,
            "cost_state": "unknown" if is_stale else "available",
            "observed_at": _isoformat_z(datetime.now(UTC) - timedelta(seconds=max(0.0, float(age_s)))),
            "age_s": round(float(age_s), 1)}


@dataclass(frozen=True)
class MonitorReadings:
    """The parent's cache-only inputs to the monitor projection, without its stores or raw task rows."""

    issues: dict[tuple[str, int], str]
    prs: dict[tuple[str, int], tuple[str, str | None]]
    alerts: dict[str, Any]
    tokens: dict[str, Any]


def monitor_readings(ctx: MonitorContext, public: bool) -> MonitorReadings:
    confirmed = telemetry_reader.confirmed_public_pairs()
    if public and confirmed is None:
        raise telemetry_query.Unavailable("missing title visibility proof")
    issues, prs = _stored_titles(ctx, _MONITOR_PROJECTS())
    if public and confirmed is not None:
        slugs = {slug for _, slug in confirmed}
        allowed = slugs | {key for key, _ in confirmed}
        issues = {k: v for k, v in issues.items() if k[0] in slugs}
        prs = {k: v for k, v in prs.items() if k[0] in allowed}
    alerts = _reporting_alerts_reading(ctx)
    caller = telemetry_query.PUBLIC_CALLER if public else telemetry_query.TRUSTED_CALLER
    return MonitorReadings(issues, prs, alerts, _token_freshness_reading(ctx, caller, alerts))


def _enrich_monitor_errors(read: telemetry_query._Read, ctx: MonitorContext, body: dict[str, Any],
                           *, since: str | None, hours: int | None) -> dict[str, Any]:
    result, wh, mp = body["result"], body["result"]["work_health"], _MONITOR_PROJECTS()
    if (confirmed := telemetry_reader.confirmed_public_pairs()) is not None:
        active = {key: slug for key, slug in mp.active_slugs.items() if (key, slug) in confirmed}
        mp = replace(mp, active_slugs=active, named={k: v for k, v in mp.named.items() if k in active})
    stream_names = _stream_names()
    readings = ctx.runtime.get_or_create_derived("telemetry-wave-inputs", lambda: None)
    if readings is None:
        issue_titles, pr_titles = _stored_titles(ctx, mp)
    else:
        issue_titles, pr_titles = readings.issues, readings.prs
    metadata: dict[tuple[str, str | None], dict[str, Any]] = {}

    def _metadata(tid: str | None, repo: str | None) -> dict[str, Any]:
        if not tid:
            return {}
        if (tid, repo) not in metadata:
            metadata[tid, repo] = _read_task_metadata(ctx.roots.batch_state_dir, tid, repo, read.caller) or {}
        return metadata[tid, repo]

    def _shape(item: dict[str, Any], *, is_refused: bool = False, is_cancelled: bool = False,
               is_unknown: bool = False) -> dict[str, Any]:
        project = _project_attribution(item.get("repo"), item.get("visibility", "public"), item.get("ticket"), mp)
        drill = {} if project["status"] == "withheld" else (item.get("drill") or {})
        rec = _metadata(drill.get("task_id"), item.get("repo"))
        owner = None if project["status"] == "withheld" else (
            _task_owner(rec, stream_names)
            or _task_owner(_metadata(drill.get("requested_task_id") or item.get("logical_task_id"), item.get("repo")), stream_names))
        work_summary, work_link = _work_label(item, project, drill, mp, issue_titles, pr_titles)
        symptom, cause_plain, cause_known, next_check = _describe_item(
            item, is_refused=is_refused, is_cancelled=is_cancelled, is_unknown=is_unknown)
        # Events retain only the code before the colon. Never use free text or another attempt's detail.
        if (item.get("status") == "no_deliverable" and not item.get("timeout_code")
                and drill.get("run_nonce") and rec.get("run_nonce") == drill["run_nonce"]):
            code, _, detail = str(rec.get("no_deliverable_reason")).partition(": ")
            if (code == item.get("settle_cause") == "no_commits_or_unknown"
                    and type(rec.get("commits_ahead")) is int and rec["commits_ahead"] == 0
                    and rec.get("worktree_dirty_on_exit") is False):
                symptom, cause_plain, next_check = _CODE_COPY["no_commits_no_changes"]
                cause_known = True
            elif code == item.get("settle_cause") == "commit_count_unknown" and detail in _COMPARISON_DETAILS:
                cause_plain = _COMPARISON_UNKNOWN + _COMPARISON_DETAILS[detail]
        stage = item.get("stage", "admission" if is_refused else "run")
        row: dict[str, Any] = {
            "ts": item["ts"], "project": project, "work_summary": work_summary, "work_link": work_link,
            "stage": stage, "stage_label": _STAGE_PLAIN.get(stage, "Run"), "symptom": symptom,
            "cause_plain": cause_plain, "cause_known": cause_known, "owner": owner, "next_check": next_check,
            "visibility": item.get("visibility", "public"), "host_id": item.get("host_id"), "drill": drill,
        }
        if is_refused:
            row.update(tries=item["tries"], started_later=item["started_later"], started_later_at=item.get("started_later_at"),
                       reasons_plain=[{"label": _CODE_COPY[c][1] if c in _CODE_COPY else ("Cause unknown" if c == "reason_unknown" else "Recorded start refusal (see timeline)"), "count": n}
                                      for c, n in sorted((item.get("reasons") or {}).items(), key=lambda kv: (-kv[1], kv[0]))])
        else:
            row.update(attempts=item.get("attempts", 1), recovered=bool(item.get("recovered")))
            if row["recovered"]:
                row.update(recovery_plain=_RECOVERY_PLAIN.get(str(item.get("recovery_kind") or ""), "A later attempt succeeded"),
                           recovered_at=item.get("recovered_at"), next_check="No action needed; a later attempt succeeded.")
        return row

    stage_doc = telemetry_query.stage_aggregate(read, since=since, hours=hours)
    alerts = readings.alerts if readings else _reporting_alerts_reading(ctx)
    result["monitor"] = {
        "failure_labels": {key: _CODE_COPY[code][1] for key in result["failures_by_code"]
                           if (code := key.partition(":")[2]) in _CODE_COPY},
        "projects": mp.catalog(), "accounting": result["accounting"],
        "failed_work_total": wh["failed_work_total"], "failed_work": [_shape(i) for i in wh["failed_work"]],
        "recovered_work_total": wh["recovered_work_total"], "recovered_work": [_shape(i) for i in wh["recovered_work"]],
        "refused_tasks_total": wh["refused_tasks_total"], "refused_tries_total": wh["refused_tries_total"],
        "refused_started_later_total": wh["refused_started_later_total"],
        "refused_starts": [_shape(i, is_refused=True) for i in wh["refused_starts"]],
        "cancelled_work_total": wh["cancelled_work_total"],
        "cancelled_work": [_shape(i, is_cancelled=True) for i in wh["cancelled_work"]],
        "unknown_outcomes_total": wh["unknown_outcomes_total"],
        "unknown_outcomes": [_shape(i, is_unknown=True) for i in wh["unknown_outcomes"]],
        "missing_traces": wh["missing_traces"], "token_freshness": readings.tokens if readings else _token_freshness_reading(ctx, read.caller, alerts),
        "reporting_alerts": alerts,
        "stage_timing": {**stage_doc["result"], "freshness": stage_doc["freshness"],
                         "provenance": stage_doc["provenance"], "considered": stage_doc["denominators"]["events_considered"]},
    }
    return body


@router.get("/v1/errors")
async def telemetry_v1_errors(request: Request, hours: int | None = Query(None), since: str | None = Query(None),
                              host_id: str | None = Query(None), stage: str | None = Query(None),
                              failure_code: str | None = Query(None), view: str | None = Query(None),
                              ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Failures in a window by stage and typed code, with optional pre-truncation stage/code filtering."""
    if view is not None and view != "monitor":
        return JSONResponse(status_code=422, content={"detail": "invalid_query",
                            "message": "Invalid telemetry view parameter"}, headers=_NO_STORE)

    def _run(read: telemetry_query._Read) -> dict[str, Any]:
        body = telemetry_query.errors(read, since=since, hours=hours, stage=stage, failure_code=failure_code)
        return _enrich_monitor_errors(read, ctx, body, since=since, hours=hours) if view == "monitor" else body

    return await _answer(request, ctx, _run, host_id=host_id)


@router.get("/v1/triggers")
async def telemetry_v1_triggers(request: Request, repo: str = Query(...), pr: int = Query(...),
                          ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Per reviewed head of one PR: observed CI trigger, exact pass, or missing coverage."""
    return await _answer(request, ctx, lambda read: telemetry_query.triggers(read, repo, pr))


@router.get("/v1/tests")
async def telemetry_v1_tests(request: Request, repo: str = Query(...), run_id: int = Query(...),
                       run_attempt: int | None = Query(None), ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """The exact failing tests of one CI run attempt, from that attempt's staged JUnit."""
    junit = telemetry_query.junit_root(ctx.roots.batch_state_dir)
    return await _answer(request, ctx, lambda read: telemetry_query.tests(read, repo, run_id, run_attempt=run_attempt,
                                                                    junit=junit))


@router.get("/v1/deploy-check")
async def telemetry_v1_deploy_check(request: Request, deployed_at: str = Query(...), expected_sha: str | None = Query(None),
                              ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """The live service revision and the failure rate after a deploy against the equal-length baseline before it."""
    return await _answer(request, ctx, lambda read: telemetry_query.deploy_check(
        read, deployed_at=deployed_at, live_revision=lambda: live_revision(ctx), expected_sha=expected_sha))


@router.get("/v1/capacity")
async def telemetry_v1_capacity(request: Request, task_id: str | None = Query(None), hours: int | None = Query(None),
                                since: str | None = Query(None), host_id: str | None = Query(None),
                                ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Recorded admission constraints versus unknown, for one task or a window."""
    return await _answer(request, ctx, lambda read: telemetry_query.capacity(read, task_id=task_id, since=since,
                                                                       hours=hours), host_id=host_id)


def prepare_public_report(ctx: MonitorContext) -> None:
    """Build before entering the HTTP timeout or occupying a query worker."""
    wave = _public_wave.get()
    if wave is None:
        raise telemetry_query.Unavailable("missing public wave")
    batch = ctx.roots.batch_state_dir
    report = process_report.build(_open_read_for_query(batch, telemetry_query.PUBLIC_CALLER, None))
    with wave.lock:
        wave.check_public()
        wave.reports[batch] = report


def _read_process_report_snapshot(ctx: MonitorContext) -> tuple[_ProcessReportSnapshot, float]:
    return read_periodic_snapshot_in_snapshot_mode(ctx, _process_report_snapshot(ctx))


@router.get("/v1/process-report")
async def telemetry_v1_process_report(request: Request, until: str | None = Query(None),
                                      host_id: str | None = Query(None),
                                      ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """The weekly process report (#1880): flow metrics this week against last week, with denominators, unknown
    shares and the top bottleneck. Trusted default reads use the last complete report."""
    wave = _public_wave.get()
    if until is None and host_id is None and _caller(request) is telemetry_query.PUBLIC_CALLER and wave is not None:
        wave.check_public()
        if (report := wave.reports.get(ctx.roots.batch_state_dir)) is not None:
            return JSONResponse(content=report, headers=_NO_STORE)
    if until is None and host_id is None and _caller(request) is telemetry_query.TRUSTED_CALLER:
        if is_snapshot_serve_mode(ctx):
            snapshot, age = await asyncio.to_thread(_read_process_report_snapshot, ctx)
        else:
            # On the event loop, read() wakes a dormant refresh without waiting for it.
            snapshot, age = _process_report_snapshot(ctx).read()
        document = snapshot.report
        freshness = {**document["freshness"], "report_stale": age >= _PROCESS_REPORT_REFRESH_S}
        return JSONResponse(content={**document, "freshness": freshness}, headers=_NO_STORE)
    return await _answer(request, ctx, lambda read: process_report.build(
        read, until=until, model_stats=lambda: _read_process_report_snapshot(ctx)[0].model_stats), host_id=host_id)


# --- /api/telemetry/v1/tasks & host-configured observability links (TEL-UI-1128) ------------------------------------

GRAFANA_URL_ENV = "LU_GRAFANA_URL"
GRAFANA_TELEMETRY_DASHBOARD_ENV = "LU_GRAFANA_TELEMETRY_DASHBOARD"
GRAFANA_MODEL_STATS_DASHBOARD_ENV = "LU_GRAFANA_MODEL_STATS_DASHBOARD"
GRAFANA_PROCESS_DASHBOARD_ENV = "LU_GRAFANA_PROCESS_DASHBOARD"
GRAFANA_LOKI_DATASOURCE_ENV = "LU_GRAFANA_LOKI_DATASOURCE"
GRAFANA_LOKI_SELECTOR_ENV = "LU_GRAFANA_LOKI_SELECTOR"

DEFAULT_TELEMETRY_DASHBOARD = "lu-telemetry"
DEFAULT_MODEL_STATS_DASHBOARD = "lu-model-stats"
DEFAULT_PROCESS_DASHBOARD = "lu-process"
DEFAULT_LOKI_DATASOURCE = "loki"
DEFAULT_LOKI_SELECTOR = '{job=~".+"}'

_GRAFANA_UID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_GRAFANA_PATH_SEG_RE = re.compile(r"[A-Za-z0-9._~-]{1,128}\Z")
_DNS_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_LOKI_MATCHER_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63} *(?:=|!=|=~|!~) *"[^"\\\x00-\x1f\x7f]{1,64}"\Z')
_PORT_TOKEN_RE = re.compile(r"[1-9][0-9]{0,4}\Z")


def _has_unsafe_url_chars(value: str) -> bool:
    return (
        not value.isascii()
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value)
        or "\\" in value
    )


def _valid_grafana_path(path: str, *, require_nonempty: bool) -> str | None:
    """Validate a Grafana base path with one rule for both relative and absolute URLs.

    Rejects percent-encoding (preventing browser dot-segment or slash normalization),
    empty ``//`` segments, dot segments, and non-unreserved path characters.
    """
    if path == "":
        return None if require_nonempty else ""
    if not path.startswith("/") or "//" in path:
        return None
    trimmed = path.rstrip("/")
    if not trimmed:
        return None if require_nonempty else ""
    for seg in trimmed[1:].split("/"):
        if seg in {".", ".."} or not _GRAFANA_PATH_SEG_RE.fullmatch(seg):
            return None
    return trimmed


def _valid_grafana_authority(netloc: str) -> tuple[str, int | None] | None:
    """Validate a Grafana ``host[:port]`` authority so Python and browser ``URL`` agree."""
    if not netloc or "@" in netloc or netloc.endswith(":"):
        return None
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 2:
            return None
        raw_host = netloc[1:end]
        rest = netloc[end + 1 :]
        if "%" in raw_host:
            return None
        try:
            addr6 = ipaddress.IPv6Address(raw_host)
        except ValueError:
            return None
        if addr6.scope_id is not None:
            return None
        port: int | None = None
        if rest:
            if not rest.startswith(":"):
                return None
            port_token = rest[1:]
            if not _PORT_TOKEN_RE.fullmatch(port_token):
                return None
            port = int(port_token)
            if not 1 <= port <= 65535:
                return None
        return f"[{addr6.compressed}]", port

    if "[" in netloc or "]" in netloc:
        return None
    port = None
    if ":" in netloc:
        raw_host, port_token = netloc.split(":", 1)
        if ":" in port_token or not _PORT_TOKEN_RE.fullmatch(port_token):
            return None
        port = int(port_token)
        if not 1 <= port <= 65535:
            return None
    else:
        raw_host = netloc
    if not raw_host or len(raw_host) > 253 or "%" in raw_host:
        return None
    try:
        addr4 = ipaddress.IPv4Address(raw_host)
    except ValueError:
        if raw_host.isdigit():
            return None
        labels = raw_host.split(".")
        if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
            return None
        if len(labels) > 1 and labels[-1].isdigit():
            return None
        return raw_host.lower(), port
    if raw_host != addr4.compressed:
        return None
    return addr4.compressed, port


def _validate_grafana_url(raw: str | None) -> tuple[str, str | None]:
    """Validate host-configured ``LU_GRAFANA_URL``; fail closed on missing or malformed values.

    Accepts either a root-relative path prefix (for example ``/grafana``) or an ``http``/``https``
    base URL with no userinfo, query or fragment delimiters (even empty), dot segments, percent-encoding,
    or control characters. Never defaults to a hardcoded loopback port literal.
    """
    if raw is None or raw == "":
        return "not_configured", None
    if _has_unsafe_url_chars(raw) or len(raw) > 512 or "?" in raw or "#" in raw:
        return "invalid_config", None
    if raw.startswith("/"):
        cleaned = _valid_grafana_path(raw, require_nonempty=True)
        return ("configured", cleaned) if cleaned is not None else ("invalid_config", None)
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "invalid_config", None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return "invalid_config", None
    authority = _valid_grafana_authority(parsed.netloc)
    if authority is None:
        return "invalid_config", None
    path_part = _valid_grafana_path(parsed.path, require_nonempty=False)
    if path_part is None:
        return "invalid_config", None
    host_part, port = authority
    port_part = f":{port}" if port is not None else ""
    return "configured", f"{scheme}://{host_part}{port_part}{path_part}"


def _validate_grafana_uid(raw: str | None, default: str) -> str | None:
    if raw is None or raw == "":
        return default
    return raw if _GRAFANA_UID_RE.fullmatch(raw) else None


def _split_loki_matchers(inner: str) -> list[str] | None:
    """Split comma-separated LogQL matchers in linear time without nested regex quantifiers."""
    parts: list[str] = []
    start = 0
    in_quotes = False
    for idx, ch in enumerate(inner):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            parts.append(inner[start:idx].strip())
            start = idx + 1
    if in_quotes:
        return None
    parts.append(inner[start:].strip())
    return parts


def _validate_loki_selector(raw: str | None) -> str | None:
    if raw is None or raw == "":
        return DEFAULT_LOKI_SELECTOR
    if len(raw) > 128 or not (raw.startswith("{") and raw.endswith("}")):
        return None
    matchers = _split_loki_matchers(raw[1:-1])
    if not matchers or any(not _LOKI_MATCHER_RE.fullmatch(matcher) for matcher in matchers):
        return None
    return raw


@dataclass
class _BucketSummary:
    """O(1)-mergeable summary of a shared head or span event bucket (avoids per-task timeline expansion)."""

    first_idx: int
    last_idx: int
    any_in_window: bool
    any_private: bool
    count: int = 0
    review_count: int = 0
    stage_last: dict[str, int] = field(default_factory=dict)

    def add(self, idx: int, *, stage: str, in_window: bool, is_private: bool, is_review: bool) -> None:
        if idx < self.first_idx:
            self.first_idx = idx
        if idx > self.last_idx:
            self.last_idx = idx
        if in_window:
            self.any_in_window = True
        if is_private:
            self.any_private = True
        self.count += 1
        if is_review:
            self.review_count += 1
        prev = self.stage_last.get(stage)
        if prev is None or idx > prev:
            self.stage_last[stage] = idx


    def merge(self, other: _BucketSummary) -> None:
        if other.first_idx < self.first_idx:
            self.first_idx = other.first_idx
        if other.last_idx > self.last_idx:
            self.last_idx = other.last_idx
        if other.any_in_window:
            self.any_in_window = True
        if other.any_private:
            self.any_private = True
        for stg, sidx in other.stage_last.items():
            prev = self.stage_last.get(stg)
            if prev is None or sidx > prev:
                self.stage_last[stg] = sidx


def _add_to_bucket(
    buckets: dict[Any, _BucketSummary],
    key: Any,
    idx: int,
    *,
    stage: str,
    in_window: bool,
    is_private: bool,
    is_review: bool,
) -> None:
    bucket = buckets.get(key)
    if bucket is None:
        buckets[key] = _BucketSummary(
            first_idx=idx,
            last_idx=idx,
            any_in_window=in_window,
            any_private=is_private,
            count=1,
            review_count=1 if is_review else 0,
            stage_last={stage: idx},
        )
    else:
        bucket.add(idx, stage=stage, in_window=in_window, is_private=is_private, is_review=is_review)


def observability_links_config(caller: telemetry_query.Caller) -> dict[str, Any]:
    """Host-configured Grafana and Loki link settings, surfaced only to trusted local callers."""
    if caller is not telemetry_query.TRUSTED_CALLER:
        return {
            "grafana_state": "trusted_caller_required",
            "grafana_url": None,
            "dashboards": {"telemetry": None, "model_stats": None, "process": None},
            "loki": {"datasource_uid": None, "selector": DEFAULT_LOKI_SELECTOR},
        }
    grafana_state, grafana_url = _validate_grafana_url(os.environ.get(GRAFANA_URL_ENV))
    return {
        "grafana_state": grafana_state,
        "grafana_url": grafana_url,
        "dashboards": {
            "telemetry": _validate_grafana_uid(os.environ.get(GRAFANA_TELEMETRY_DASHBOARD_ENV), DEFAULT_TELEMETRY_DASHBOARD),
            "model_stats": _validate_grafana_uid(os.environ.get(GRAFANA_MODEL_STATS_DASHBOARD_ENV), DEFAULT_MODEL_STATS_DASHBOARD),
            "process": _validate_grafana_uid(os.environ.get(GRAFANA_PROCESS_DASHBOARD_ENV), DEFAULT_PROCESS_DASHBOARD),
        },
        "loki": {
            "datasource_uid": _validate_grafana_uid(os.environ.get(GRAFANA_LOKI_DATASOURCE_ENV), DEFAULT_LOKI_DATASOURCE),
            "selector": _validate_loki_selector(os.environ.get(GRAFANA_LOKI_SELECTOR_ENV)),
        },
    }


def _tasks_summary(
    read: telemetry_query._Read,
    *,
    since: str | None = None,
    hours: int | None = None,
    until: str | None = None,
    offset: int = 0,
    limit: int | None = None,
    settings: telemetry_query.QuerySettings = telemetry_query.DEFAULT_SETTINGS,
) -> dict[str, Any]:
    """Caller-scoped list of tasks active in a window, using O(1)-mergeable bucket summaries."""
    page_size = settings.max_items if limit is None else limit
    telemetry_query._validate_offset(offset)
    if type(page_size) is not int or not 1 <= page_size <= settings.max_items:
        raise telemetry_query.QueryError(f"limit must be 1..{settings.max_items}")
    window = telemetry_query._window(since, hours, settings, until=until)
    read = read.as_of(window[1])
    all_events = read.events
    since_dt, until_dt = window

    # Precompute per-event scalars and O(1)-mergeable head/span buckets once (O(N), zero per-task _entry builds).
    stages_arr: list[str] = []
    outcomes_arr: list[str] = []
    in_window_mask: list[bool] = []
    private_mask: list[bool] = []
    ts_floats: list[float] = []

    own_indices: dict[str, list[int]] = defaultdict(list)
    reviews_by_head: dict[tuple[str | None, int, str], _BucketSummary] = {}
    ci_by_head: dict[tuple[str | None, int, str], _BucketSummary] = {}
    mg_by_head: dict[tuple[str | None, int, str], _BucketSummary] = {}
    head_event_indices: dict[tuple[str | None, int, str], list[int]] = defaultdict(list)
    multi_head_groups: dict[tuple[str | None, int, str], list[int]] = defaultdict(list)
    reviews_by_parent_span: dict[tuple[str, str], list[int]] = defaultdict(list)
    ci_by_span: dict[tuple[str, str], list[int]] = defaultdict(list)
    by_span_link: dict[tuple[str, str], list[int]] = defaultdict(list)

    for idx, event in enumerate(all_events):
        ts = telemetry_query._parse_ts(event["ts"])
        in_win = since_dt <= ts <= until_dt
        is_priv = event["visibility"] == telemetry_emit.PRIVATE
        stage = telemetry_query._stage(event)
        outcome = telemetry_query._outcome(event)
        stages_arr.append(stage)
        outcomes_arr.append(outcome)
        in_window_mask.append(in_win)
        private_mask.append(is_priv)
        ts_floats.append(ts.timestamp())

        tid = event.get("task_id")
        if isinstance(tid, str):
            own_indices[tid].append(idx)
        ptid = event.get("parent_task_id")
        # A child's own settlement names its parent too (#1752); it is the child's run, never the parent's.
        if isinstance(ptid, str) and ptid != tid and event["event_type"] != telemetry_emit.SETTLEMENT_EVENT:
            own_indices[ptid].append(idx)
        for link in event.get("span_links") or ():
            ltid, lsid = link.get("trace_id"), link.get("span_id")
            if isinstance(ltid, str) and isinstance(lsid, str):
                by_span_link[(ltid, lsid)].append(idx)
        kind = event["event_type"]
        if kind == telemetry_emit.REVIEW_EVENT:
            trace_id, parent_span = event.get("trace_id"), event.get("parent_span_id")
            if isinstance(trace_id, str) and isinstance(parent_span, str):
                reviews_by_parent_span[(trace_id, parent_span)].append(idx)
            review_head = (event.get("repo"), event["pr"], event["reviewed_sha"])
            head_event_indices[review_head].append(idx)
            _add_to_bucket(
                reviews_by_head,
                review_head,
                idx,
                stage=stage,
                in_window=in_win,
                is_private=is_priv,
                is_review=True,
            )
        elif kind == telemetry_emit.CI_EVENT:
            trace_id, span_id = event.get("trace_id"), event.get("span_id")
            if isinstance(trace_id, str) and isinstance(span_id, str):
                ci_by_span[(trace_id, span_id)].append(idx)
            if (ci_head := telemetry_query._ci_head(event)) is not None:
                for ci_repo, ci_pr in telemetry_query._pr_keys(event):
                    ci_key = (ci_repo, ci_pr, ci_head)
                    head_event_indices[ci_key].append(idx)
                    _add_to_bucket(ci_by_head, ci_key, idx, stage=stage,
                                   in_window=in_win, is_private=is_priv, is_review=False)
        elif kind == telemetry_emit.MERGE_GROUP_EVENT:
            receipts: list[dict[str, Any]] = event.get("receipts") or []
            for item in receipts:
                head = (event.get("repo"), item["pr"], item["head_sha"])
                if len(receipts) > 1:
                    multi_head_groups[head].append(idx)
                    continue
                head_event_indices[head].append(idx)
                _add_to_bucket(
                    mg_by_head,
                    head,
                    idx,
                    stage=stage,
                    in_window=in_win,
                    is_private=is_priv,
                    is_review=False,
                )

    candidates: list[tuple[float, str, dict[str, Any]]] = []
    candidate_last_events: list[dict[str, Any]] = []
    candidate_event_indices: set[int] = set()
    counted_heads: set[tuple[str | None, int, str]] = set()
    for tid, own in own_indices.items():
        spans: set[tuple[str, str]] = set()
        heads: set[tuple[str | None, int, str]] = set()
        owned_prs: set[tuple[str, int]] = set()
        acc = _BucketSummary(
            first_idx=own[0],
            last_idx=own[0],
            any_in_window=False,
            any_private=False,
        )
        own_set = set(own)
        own_reviews_in_heads = 0

        for idx in own:
            event = all_events[idx]
            acc.add(
                idx,
                stage=stages_arr[idx],
                in_window=in_window_mask[idx],
                is_private=private_mask[idx],
                is_review=event["event_type"] == telemetry_emit.REVIEW_EVENT,
            )
            if (
                event["event_type"] == telemetry_emit.SETTLEMENT_EVENT
                and event.get("task_id") == tid
                and isinstance(event.get("trace_id"), str)
                and isinstance(event.get("span_id"), str)
            ):
                spans.add((event["trace_id"], event["span_id"]))
            event_prs = telemetry_query._pr_keys(event)
            owned_prs.update(event_prs)
            for owned_repo, owned_pr in event_prs:
                for field_name in ("pinned_head", "reviewed_sha"):
                    if event.get(field_name):
                        heads.add((owned_repo, owned_pr, event[field_name]))

        review_rounds = 0
        event_count = len(own)
        for idx in own:
            event = all_events[idx]
            if (
                event["event_type"] == telemetry_emit.REVIEW_EVENT
                and (event.get("repo"), event["pr"], event["reviewed_sha"]) in heads
            ):
                own_reviews_in_heads += 1

        # Multi-head merge groups can also match a span. Count their union by event index.
        extra_indices: set[int] = set()
        for head in heads:
            rb = reviews_by_head.get(head)
            if rb is not None:
                acc.merge(rb)
                review_rounds += rb.review_count
                event_count += rb.count
            cb = ci_by_head.get(head)
            if cb is not None:
                acc.merge(cb)
                event_count += cb.count
            mb = mg_by_head.get(head)
            if mb is not None:
                acc.merge(mb)
                event_count += mb.count
            extra_indices.update(multi_head_groups.get(head, ()))
        event_count -= own_reviews_in_heads

        # Spans belong to one task only, so inspecting span lists stays O(N) globally.
        for span in spans:
            extra_indices.update(by_span_link.get(span, ()))
            extra_indices.update(reviews_by_parent_span.get(span, ()))
            extra_indices.update(ci_by_span.get(span, ()))
        added_extra: list[int] = []
        for idx in extra_indices:
            if idx in own_set:
                continue
            ev = all_events[idx]
            kind = ev["event_type"]
            if kind == telemetry_emit.REVIEW_EVENT and (ev.get("repo"), ev["pr"], ev["reviewed_sha"]) in heads:
                continue
            if kind == telemetry_emit.CI_EVENT and any(
                (repo, pr, telemetry_query._ci_head(ev)) in heads for repo, pr in telemetry_query._pr_keys(ev)
            ):
                continue
            if kind == telemetry_emit.MERGE_GROUP_EVENT:
                receipts = ev.get("receipts") or []
                if len(receipts) == 1 and (ev.get("repo"), receipts[0]["pr"], receipts[0]["head_sha"]) in heads:
                    continue
            acc.add(
                idx,
                stage=stages_arr[idx],
                in_window=in_window_mask[idx],
                is_private=private_mask[idx],
                is_review=kind == telemetry_emit.REVIEW_EVENT,
            )
            added_extra.append(idx)
            event_count += 1
            if kind == telemetry_emit.REVIEW_EVENT:
                review_rounds += 1

        if not acc.any_in_window:
            continue

        candidate_event_indices.update(own)
        candidate_event_indices.update(added_extra)
        for head in heads:
            if head not in counted_heads:
                counted_heads.add(head)
                candidate_event_indices.update(head_event_indices.get(head, ()))

        stages = {stg: outcomes_arr[acc.stage_last[stg]] for stg in telemetry_query._PIPELINE if stg in acc.stage_last}
        unknown_reasons = {}
        group_idx = acc.stage_last.get("merge_group")
        if group_idx is not None and telemetry_query._unattributed_merge_group_failure(
            all_events[group_idx], outcomes_arr[group_idx], owned_prs
        ):
            stages["merge_group"] = "unknown"
            unknown_reasons["merge_group"] = telemetry_query._MERGE_GROUP_UNATTRIBUTED
        failed = next((stg for stg in telemetry_query._PIPELINE if stages.get(stg) == "failed"), None)
        unknown = [stg for stg in telemetry_query._PIPELINE if stages.get(stg) == "unknown"]

        own_events = [all_events[idx] for idx in own]
        own_settlements = [
            ev for ev in own_events if ev["event_type"] == telemetry_emit.SETTLEMENT_EVENT and ev.get("task_id") == tid
        ]
        own_owned = [ev for ev in own_events if ev.get("task_id") == tid]
        latest_settlement = own_settlements[-1] if own_settlements else None
        repo = next((ev["repo"] for ev in reversed(own_events) if ev.get("repo")), None)
        newest_pr = next((keys for ev in reversed(own_events) if (keys := telemetry_query._pr_keys(ev))), set())
        pr: int | None = None
        if len(newest_pr) == 1:
            repo, pr = next(iter(newest_pr))
        # Bind trace_id strictly to events owned by this task (never joined reviews/CI of another task).
        trace_id = next(
            (ev["trace_id"] for ev in reversed(own_settlements) if ev.get("trace_id")),
            next((ev["trace_id"] for ev in reversed(own_owned) if ev.get("trace_id")), None),
        )
        candidate_last_events.append(all_events[acc.last_idx])
        candidates.append((
            -ts_floats[acc.last_idx],
            tid,
            {
                "task_id": tid,
                "requested_task_id": latest_settlement.get("requested_task_id") if latest_settlement else None,
                "first_ts": all_events[acc.first_idx]["ts"],
                "last_ts": all_events[acc.last_idx]["ts"],
                "visibility": "private" if acc.any_private else "public",
                "repo": repo,
                "pr": pr,
                "agent": latest_settlement.get("agent") if latest_settlement else None,
                "model": latest_settlement.get("model") if latest_settlement else None,
                "host_id": telemetry_reader.event_host_id(own_owned[-1] if own_owned else own_events[-1]),
                "status": display_status(latest_settlement) if latest_settlement else None,
                "outcome": telemetry_query._outcome(latest_settlement) if latest_settlement else None,
                "never_started_reason": latest_settlement.get("never_started_reason") if latest_settlement else None,
                "stages": stages,
                "failed_stage": failed,
                "unknown_stages": unknown,
                "unknown_reasons": unknown_reasons,
                "review_rounds": review_rounds,
                "event_count": event_count,
                "trace_id": trace_id,
            },
        ))

    candidates.sort(key=lambda item: (item[0], item[1]))
    rows = [item[2] for item in candidates[offset:offset + page_size]]
    page_end = offset + len(rows)
    result = {
        "tasks": rows,
        "host_ids": sorted({telemetry_reader.event_host_id(event) for event in read.all_events}),
        "total_tasks": len(candidates),
        "tasks_truncated": len(rows) < len(candidates),
        "offset": offset,
        "limit": page_size,
        "next_offset": page_end if page_end < len(candidates) else None,
        "page_until": window[1].isoformat(),
        "observability": observability_links_config(read.caller),
    }
    return read.envelope(
        "tasks",
        result,
        window=window,
        considered=len(candidate_event_indices),
        dataset_events=candidate_last_events,
    )


@router.get("/v1/tasks")
async def telemetry_v1_tasks(request: Request, hours: int | None = Query(None), since: str | None = Query(None),
                             until: str | None = Query(None), offset: int = Query(0), limit: int | None = Query(None),
                             host_id: str | None = Query(None),
                             ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Caller-scoped tasks active in a window plus host-configured Grafana/Loki link settings."""
    return await _answer(request, ctx, lambda read: _tasks_summary(
        read, since=since, hours=hours, until=until, offset=offset, limit=limit), host_id=host_id)


_prometheus_vector = _default_prometheus_vector
_SERVER_JOBS = ("node", "node_remote")
_SERVER_METRICS_QUERY = (
    '{__name__=~"up|node_load1|node_load5|node_memory_MemTotal_bytes|node_memory_MemAvailable_bytes",'
    'job=~"node|node_remote"}'
)
_SERVER_FS_QUERY = (
    '{__name__=~"node_filesystem_size_bytes|node_filesystem_free_bytes|node_filesystem_avail_bytes",'
    'job=~"node|node_remote",mountpoint="/"}'
)
_SERVER_CPUS_QUERY = 'count by (job, instance) (node_cpu_seconds_total{job=~"node|node_remote",mode="idle"})'
_SERVER_TS_QUERY = 'timestamp(up{job=~"node|node_remote"})'
_MAX_PROM_EPOCH_S = 253402300799.0


def _default_server_host_ids() -> tuple[str | None, tuple[str, ...]]:
    """Resolve opaque telemetry host IDs for the main server and configured placement servers."""
    main_raw = telemetry_emit._emitter_host_id()
    main_id = (
        main_raw
        if main_raw != telemetry_emit.UNKNOWN_HOST_ID and telemetry_emit.valid_event_host_id(main_raw)
        else None
    )
    configured = _placement_servers()
    remote_ids = tuple(
        name for name in (configured or ()) if _publishable_placement_id(name)
    )
    return main_id, remote_ids


_server_host_ids = _default_server_host_ids


def _unknown_server_slot(
    server_key: str, label: str, source_job: str, *, host_id: str | None = None,
) -> dict[str, Any]:
    return {
        "server_key": server_key,
        "label": label,
        "source_job": source_job,
        "host_id": host_id,
        "scrape_state": "unknown",
        "observed_at": None,
        "load_1m": None,
        "load_5m": None,
        "cpus": None,
        "memory": None,
        "disk_root": None,
    }


def _parse_prom_sample(row: object) -> tuple[str, str, str, float, float] | None:
    """Extract (metric_name, job, instance, eval_ts, value) from one Prometheus instant vector item."""
    if not isinstance(row, dict):
        return None
    metric = row.get("metric")
    value = row.get("value")
    if not isinstance(metric, dict) or not isinstance(value, list) or len(value) != 2:
        return None
    job = metric.get("job")
    instance = metric.get("instance")
    if job not in _SERVER_JOBS or not isinstance(instance, str) or not instance:
        return None
    raw_ts, raw_val = value[0], value[1]
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, int | float) or not isinstance(raw_val, str):
        return None
    try:
        num = float(raw_val)
    except ValueError:
        return None
    ts = float(raw_ts)
    if not (math.isfinite(ts) and 0 < ts <= _MAX_PROM_EPOCH_S and math.isfinite(num)):
        return None
    name = str(metric.get("__name__", ""))
    return name, job, instance, ts, num


def _capacity_pair(total: float | None, avail: float | None, free: float | None) -> dict[str, Any] | None:
    if (total is None or avail is None or free is None
            or not (math.isfinite(total) and 0 <= avail <= free <= total and total > 0)):
        return None
    total_i, avail_i, used_i = round(total), round(avail), round(total) - round(free)
    denom = used_i + avail_i
    return None if denom <= 0 else {
        "total_bytes": total_i, "available_bytes": avail_i,
        "used_bytes": used_i, "used_pct": round((used_i / denom) * 100.0, 1),
    }


def _server_health_reading(ctx: MonitorContext) -> dict[str, Any]:
    """Read main and second server load, memory, and root disk from loopback Prometheus.

    Scrape labels such as ``instance``, ``host``, ``device``, and ``fstype`` are used only for internal
    grouping and are never returned to callers (OPSEC). Observation timestamps come strictly from PromQL
    ``timestamp()`` sample values (never query evaluation time); missing metrics or timestamps stay ``None``.
    """
    generated_at = _now_z()
    isolated = ctx.root is not None
    if isolated and _server_host_ids is _default_server_host_ids:
        main_host_id: str | None = None
        remote_host_ids: tuple[str, ...] = ()
    else:
        main_host_id, remote_host_ids = _server_host_ids()
    second_default_host_id = remote_host_ids[0] if len(remote_host_ids) == 1 else None
    default_slots = [
        _unknown_server_slot("main", "Main server", "node", host_id=main_host_id),
        _unknown_server_slot("second", "Second server", "node_remote", host_id=second_default_host_id),
    ]
    base: dict[str, Any] = {
        "schema": "telemetry-query.v1",
        "query": "servers",
        "generated_at": generated_at,
        "provenance": {"source": ["prometheus:node", "prometheus:node_remote"]},
    }
    if isolated and _prometheus_vector is _default_prometheus_vector:
        return {
            **base,
            "availability": "unknown",
            "reason": "isolated_context",
            "result": {"servers": default_slots},
        }
    try:
        metrics_vec = _prometheus_vector(_SERVER_METRICS_QUERY)
        fs_vec = _prometheus_vector(_SERVER_FS_QUERY)
        cpus_vec = _prometheus_vector(_SERVER_CPUS_QUERY)
        ts_vec = _prometheus_vector(_SERVER_TS_QUERY)
    except Exception as exc:
        logger.warning("telemetry server metrics read failed: %s", type(exc).__name__)
        return {
            **base,
            "availability": "unknown",
            "reason": "prometheus_unreachable",
            "result": {"servers": default_slots},
        }

    by_target: dict[tuple[str, str], dict[str, float]] = {}
    fs_by_target: dict[tuple[str, str], dict[tuple[str, str], dict[str, float]]] = {}
    ts_by_target: dict[tuple[str, str], float] = {}
    opaque_label_by_target: dict[tuple[str, str], str] = {}
    remote_id_set = set(remote_host_ids)

    def _record_opaque_host_match(row: object, key: tuple[str, str]) -> None:
        if key[0] != "node_remote" or key in opaque_label_by_target or not remote_id_set:
            return
        metric = row.get("metric") if isinstance(row, dict) else None
        raw_host = metric.get("host") if isinstance(metric, dict) else None
        if isinstance(raw_host, str) and raw_host in remote_id_set:
            opaque_label_by_target[key] = raw_host

    for row in metrics_vec:
        parsed = _parse_prom_sample(row)
        if parsed is None:
            continue
        name, job, instance, _eval_ts, num = parsed
        key = (job, instance)
        by_target.setdefault(key, {})[name] = num
        _record_opaque_host_match(row, key)

    for row in fs_vec:
        parsed = _parse_prom_sample(row)
        if parsed is None:
            continue
        name, job, instance, _eval_ts, num = parsed
        metric = row.get("metric") if isinstance(row, dict) else None
        device = str(metric.get("device", "")) if isinstance(metric, dict) else ""
        fstype = str(metric.get("fstype", "")) if isinstance(metric, dict) else ""
        key = (job, instance)
        by_target.setdefault(key, {})
        fs_by_target.setdefault(key, {}).setdefault((device, fstype), {})[name] = num
        _record_opaque_host_match(row, key)

    for row in cpus_vec:
        parsed = _parse_prom_sample(row)
        if parsed is None:
            continue
        _, job, instance, _eval_ts, num = parsed
        if num > 0 and num.is_integer():
            key = (job, instance)
            by_target.setdefault(key, {})["_cpus"] = num

    for row in ts_vec:
        parsed = _parse_prom_sample(row)
        if parsed is None:
            continue
        _, job, instance, _eval_ts, sample_ts = parsed
        if math.isfinite(sample_ts) and 0 < sample_ts <= _MAX_PROM_EPOCH_S:
            key = (job, instance)
            by_target.setdefault(key, {})
            if key not in ts_by_target or sample_ts > ts_by_target[key]:
                ts_by_target[key] = sample_ts
            _record_opaque_host_match(row, key)

    def _select_root_disk(key: tuple[str, str]) -> dict[str, Any] | None:
        best: dict[str, Any] | None = None
        for mount in fs_by_target.get(key, {}).values():
            pair = _capacity_pair(mount.get("node_filesystem_size_bytes"), mount.get("node_filesystem_avail_bytes"),
                                  mount.get("node_filesystem_free_bytes"))
            if pair is not None and (best is None or pair["total_bytes"] > best["total_bytes"]):
                best = pair
        return best

    def _bound_remote_host_id(key: tuple[str, str] | None, total_remotes: int) -> str | None:
        if key is not None and key in opaque_label_by_target:
            return opaque_label_by_target[key]
        if len(remote_host_ids) == 1 and total_remotes <= 1:
            return remote_host_ids[0]
        return None

    def build_slot(
        server_key: str,
        label: str,
        source_job: str,
        key: tuple[str, str] | None,
        *,
        host_id: str | None,
    ) -> dict[str, Any]:
        if key is None or key not in by_target:
            return _unknown_server_slot(server_key, label, source_job, host_id=host_id)
        m = by_target[key]
        up_val = m.get("up")
        scrape_state = "up" if up_val == 1.0 else "down" if up_val == 0.0 else "unknown"
        sample_ts = ts_by_target.get(key)
        observed_at = _isoformat_z(datetime.fromtimestamp(sample_ts, UTC)) if sample_ts is not None else None
        load1 = m.get("node_load1")
        load5 = m.get("node_load5")
        cpus_val = m.get("_cpus")
        mem_avail = m.get("node_memory_MemAvailable_bytes")
        return {
            "server_key": server_key,
            "label": label,
            "source_job": source_job,
            "host_id": host_id,
            "scrape_state": scrape_state,
            "observed_at": observed_at,
            "load_1m": round(load1, 2) if load1 is not None and load1 >= 0 else None,
            "load_5m": round(load5, 2) if load5 is not None and load5 >= 0 else None,
            "cpus": int(cpus_val) if cpus_val is not None and cpus_val > 0 else None,
            "memory": _capacity_pair(m.get("node_memory_MemTotal_bytes"), mem_avail, mem_avail),
            "disk_root": _select_root_disk(key),
        }

    main_keys = sorted(k for k in by_target if k[0] == "node")
    remote_keys = sorted(k for k in by_target if k[0] == "node_remote")
    second_key = remote_keys[0] if remote_keys else None
    servers: list[dict[str, Any]] = [
        build_slot("main", "Main server", "node", main_keys[0] if main_keys else None, host_id=main_host_id),
        build_slot(
            "second",
            "Second server",
            "node_remote",
            second_key,
            host_id=_bound_remote_host_id(second_key, len(remote_keys)),
        ),
    ]
    _remote_ordinals = ("Third", "Fourth", "Fifth", "Sixth")
    for idx, key in enumerate(remote_keys[1:], start=2):
        ordinal = _remote_ordinals[idx - 2] if idx - 2 < len(_remote_ordinals) else None
        servers.append(
            build_slot(
                f"remote-{idx}",
                f"{ordinal} server" if ordinal else f"Server {idx + 1}",
                "node_remote",
                key,
                host_id=_bound_remote_host_id(key, len(remote_keys)),
            )
        )

    return {
        **base,
        "availability": "ok",
        "reason": None,
        "result": {"servers": servers},
    }


@router.get("/v1/servers")
async def telemetry_v1_servers(request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Main and second server load, memory, and root disk from Prometheus node/node_remote jobs."""
    async def execute() -> JSONResponse:
        payload = await asyncio.to_thread(_server_health_reading, ctx)
        return JSONResponse(content=payload, headers=_NO_STORE)

    if not is_snapshot_serve_mode(ctx):
        # Server health contains no repository data and has no legacy visibility dependency.
        return await execute()
    return await _with_visibility(ctx, _caller(request), execute)
