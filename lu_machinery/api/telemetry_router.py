"""FastAPI router for local telemetry persistence.

This router owns per-tool timing telemetry from local hooks and the caller-scoped ``/api/telemetry/v1`` queries of
the ``telemetry-event.v2`` log (``lu_machinery.telemetry.query``). Module-build token telemetry
(``/api/telemetry/module-builds*``) is a product route in
``scripts.project_api.module_builds`` under the same prefix (Monitor split,
C-4687).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import os
import re
import sqlite3
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.lib.readonly_sqlite import SQLiteConnection
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import process_report
from lu_machinery.telemetry import query as telemetry_query
from lu_machinery.telemetry import reader as telemetry_reader

from . import config as api_config
from . import model_stats_router, ops_router, panel_values
from .fleet_workers_collect import _placement_servers, _publishable_placement_id
from .monitor_context import MonitorContext, get_ctx, resolve_context
from .ops_router import _prometheus_vector as _default_prometheus_vector
from .project_state_router import BodyTooLargeError, read_json_body_bounded
from .repository_authority import _release_identity
from .runtime_router import local_body_read_access_refusal, local_body_read_refusal_response
from .state_helpers import (
    SWR_DORMANT_READ_WAIT_S,
    PeriodicSnapshot,
    cache_get_or_compute,
    cache_get_stored,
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
        read = telemetry_query.open_read(batch_state, telemetry_query.TRUSTED_CALLER)
        return _ProcessReportSnapshot(process_report.build(read, model_stats=lambda: inputs), inputs)

    snapshot: PeriodicSnapshot[_ProcessReportSnapshot] = ctx.runtime.get_or_create_derived(
        "process-report",
        lambda: PeriodicSnapshot(build_snapshot, _PROCESS_REPORT_REFRESH_S, dormant_wait_s=SWR_DORMANT_READ_WAIT_S),
    )
    return snapshot


@asynccontextmanager
async def _telemetry_lifespan(app):
    ctx = getattr(app.state, "ctx", None)
    if ctx is None:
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
    return await asyncio.get_running_loop().run_in_executor(
        _query_executor, _run_query, ctx.roots.batch_state_dir, _caller(request), run, host_id)


def _run_query(batch_state: Path, caller: telemetry_query.Caller, run: Any, host_id: str | None) -> JSONResponse:
    try:
        body = run(telemetry_query.open_read(batch_state, caller, host_id=host_id))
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
        read = telemetry_query.open_read(ctx.roots.batch_state_dir, telemetry_query.PUBLIC_CALLER)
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


def warm_public_failures(ctx: MonitorContext) -> None:
    """Keep the public failure groups current without a page open: one scan per TTL at most."""
    cache_get_or_compute(ctx_scoped_ttl_key(ctx, "telemetry", "public-failures"), FAILURES_TTL_S,
                         lambda: _public_failures(ctx))


def stored_public_failures(ctx: MonitorContext) -> dict[str, Any] | None:
    """The last public failure reading, never a new one; None before the first."""
    stored = cache_get_stored(ctx_scoped_ttl_key(ctx, "telemetry", "public-failures"))
    return stored[0] if stored is not None and isinstance(stored[0], dict) else None


# --- Monitor health projection on /api/telemetry/v1/errors?view=monitor (#2594) --------------------------------------

_TASK_META_MAX_BYTES = 256 * 1024

_STAGE_PLAIN: dict[str, str] = {
    "admission": "Start check",
    "run": "Run",
    "review": "Review",
    "ci": "Automated checks (CI)",
    "merge_group": "Merge queue",
    "landing": "Merge",
}

_REFUSAL_PLAIN: dict[str, str] = {
    "admission_capacity": "No free worker slot on the host",
    "route_eligibility": "Selected model route was not eligible",
    "review_setup_refusal": "Review prerequisites were not met",
    "account_check": "Account quota or sign-in check refused start",
    "headroom": "Not enough account headroom left",
    "boundary_refusal": "Workspace or path safety check refused start",
    "reason_unknown": "Refusal reason unknown (unreadable)",
}

_UNKNOWN_REASON_PLAIN: dict[str, str] = {
    "settlement_cause_not_recorded": "Run finished without a recorded cause",
    "ci_attempt_not_bound": "CI result could not be bound to an exact attempt",
    "ci_conclusion_unavailable": "CI result had no readable conclusion",
    "ci_binding_reason_not_recorded": "CI result could not be bound to this change",
    "legacy_ci_binding_stale_head": "CI ran on a different revision than the recorded head",
    "legacy_ci_binding_ambiguous": "CI run matched more than one change",
    "legacy_ci_binding_missing": "CI run was missing its change link",
    "merge_group_failure_not_attributed_to_selected_pr": "Merge queue failed without attributing a single change",
}

_RECOVERY_PLAIN: dict[str, str] = {
    "later_attempt_succeeded": "A later attempt of this task succeeded",
    "later_review_recorded": "A later review verdict was recorded on this revision",
    "later_ci_passed_same_head": "A later automated check passed on the same revision",
    "pr_merged": "The change merged later",
}

_STREAM_LABELS: dict[str, str] = {
    "epics": "CTO",
    "infra-harness": "Infrastructure lane",
    "devops": "DevOps lane",
    "monitor": "Monitor lane",
    "curriculum-upgrade": "Curriculum lane",
    "core-quality": "Core quality lane",
    "kube-dojo": "KubeDojo lane",
    "docs-knowledge": "Docs lane",
    "atlas-practice": "Atlas & Practice lane",
    "practice": "Practice lane",
    "corpus-channels": "Corpus lane",
    "open-model-data": "Open-model data lane",
    "seminars-folk": "Folk seminars lane",
    "seminars-bio": "Bio seminars lane",
    "seminars-cross": "Cross-seminar lane",
    "hramatka": "Hramatka lane",
    "ukrainian-llm-eval": "Evaluation lane",
}

_WORK_KIND_BY_FAMILY: dict[str, str] = {
    "monitor": "Monitor update",
    "infrastructure": "Infrastructure change",
    "cto-handoff": "Coordinator handoff change",
    "curriculum": "Course content work",
    "fresh-build-lesson-review": "Course lesson review",
    "fresh-build-plan-review": "Course plan review",
    "folk-seminar-research": "Seminar research",
    "readonly_recon": "Read-only investigation",
    "design": "Design review",
}

_WORK_KIND_BY_ROLE: dict[str, str] = {
    "reviewer": "Independent review",
    "review": "Independent review",
    "curriculum-build": "Course content build",
    "writer": "Content writing",
    "seminar-research": "Seminar research",
    "plan-audit": "Plan audit",
    "researcher": "Read-only investigation",
    "driver": "Stream coordination turn",
    "test": "Test verification",
    "author": "Code or content change",
    "developer": "Code change",
    "implementation": "Code change",
}

_MONITOR_PROJECTS = api_config.monitor_projects
_CACHED_TOKEN_SNAPSHOT = model_stats_router.cached_snapshot
_STORED_ALERTS = ops_router.stored_alerts


@cache
def _stream_epic_owners() -> dict[int, str]:
    """Map registered epic numbers in ``issue_streams.yaml`` to safe lane owner labels."""
    try:
        raw = yaml.safe_load(machinery_path("config/issue_streams.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, RuntimeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    mapping: dict[int, str] = {}

    def _collect(streams_obj: object) -> None:
        if not isinstance(streams_obj, dict):
            return
        for stream_key, cfg in streams_obj.items():
            if not isinstance(stream_key, str) or not isinstance(cfg, dict):
                continue
            label = _STREAM_LABELS.get(stream_key, f"{stream_key.replace('-', ' ').capitalize()} lane")
            for epic in cfg.get("epics") or ():
                if type(epic) is int:
                    mapping[epic] = label

    _collect(raw.get("streams"))
    repos_obj = raw.get("repos")
    if isinstance(repos_obj, dict):
        for repo_cfg in repos_obj.values():
            if isinstance(repo_cfg, dict):
                _collect(repo_cfg.get("streams"))
    return mapping


def _read_task_owner_meta(batch_state: Path, task_id: str | None, caller: telemetry_query.Caller) -> dict[str, str | None]:
    """Read bounded, safe ownership metadata from ``batch_state/tasks/<task_id>.json`` for trusted callers only."""
    if caller is not telemetry_query.TRUSTED_CALLER or not task_id or not telemetry_emit._TASK_ID.match(task_id):
        return {}
    tasks_dir = batch_state / "tasks"
    try:
        dir_fd = os.open(tasks_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return {}
    try:
        try:
            fd = safe_open_below(dir_fd, f"{task_id}.json", os.O_RDONLY)
        except OSError:
            return {}
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(_TASK_META_MAX_BYTES + 1)
    finally:
        os.close(dir_fd)
    if len(raw) > _TASK_META_MAX_BYTES:
        return {}
    try:
        record = json_depth.loads(raw, max_depth=32)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(record, dict):
        return {}
    out: dict[str, str | None] = {}
    for key in ("initiator", "parent_stream", "parent_task_id", "research_role", "research_task_family", "mode", "repo"):
        val = record.get(key)
        out[key] = val.strip() if isinstance(val, str) and val.strip() and len(val.strip()) <= 128 else None
    return out


def _owner_from_task_meta(meta: dict[str, str | None]) -> tuple[str | None, str]:
    """Resolve who looks at a task strictly from recorded coordinator or lane fields."""
    parent_stream = meta.get("parent_stream")
    if parent_stream and parent_stream.startswith("epic:"):
        num_str = parent_stream[5:]
        if num_str.isdigit():
            lane = _stream_epic_owners().get(int(num_str))
            if lane:
                return lane, "task_record_stream"
            return f"Stream coordinator ({parent_stream})", "task_record_stream"
    initiator = meta.get("initiator")
    if initiator:
        low = initiator.lower()
        if low in {"claude-cto", "cto", "codex-cto"}:
            return "CTO", "task_record_initiator"
        if low in {"claude-core", "core"} or low.startswith("core-"):
            return "Core lane", "task_record_initiator"
        if low in {"infra", "claude-infra"} or low.startswith("infra-"):
            return "Infrastructure lane", "task_record_initiator"
        if low.startswith("turn-cto-"):
            if "-mon" in low:
                return "Monitor coordinator", "task_record_initiator"
            if "-mach" in low:
                return "Machinery coordinator", "task_record_initiator"
            if "-core" in low:
                return "Core coordinator", "task_record_initiator"
            if "-kd" in low:
                return "KubeDojo coordinator", "task_record_initiator"
            return "Dispatched coordinator", "task_record_initiator"
        return "Recorded dispatcher", "task_record_initiator"
    if meta.get("parent_task_id"):
        return "Dispatching coordinator", "task_record_parent"
    return None, "not_recorded"


def _project_attribution(
    repo: str | None,
    visibility: str,
    ticket: object,
    mp: api_config.MonitorProjects,
) -> dict[str, Any]:
    """Attribute a work item to a configured project only on exact verified match; never guess."""
    if mp.reason is not None:
        return {
            "name": "Project unknown",
            "key": None,
            "accent": None,
            "status": "configuration_error",
            "note": "Project configuration error",
        }
    if repo is None:
        return {
            "name": "Project unknown",
            "key": None,
            "accent": None,
            "status": "unknown",
            "note": "No repository recorded",
        }
    if repo in mp.hidden:
        return {
            "name": "Details withheld",
            "key": None,
            "accent": None,
            "status": "withheld",
            "note": None,
        }
    if visibility == telemetry_emit.PRIVATE:
        priv_key = mp.aggregate_keys.get(repo)
        label = "Private infrastructure" if priv_key == "infra-private" else "Private project"
        return {"name": label, "key": None, "accent": None, "status": "private", "note": None}

    active_slug = mp.active_slugs.get(repo)
    if isinstance(ticket, str) and "#" in ticket and active_slug is not None:
        ticket_slug = ticket.partition("#")[0].strip().lower()
        if ticket_slug and ticket_slug != active_slug:
            return {
                "name": "Project mismatch",
                "key": None,
                "accent": None,
                "status": "mismatch",
                "note": "Recorded repository and issue link disagree",
            }
    named = mp.named.get(repo)
    if named is not None and active_slug is not None:
        return {
            "name": named.name,
            "key": named.key,
            "accent": named.accent,
            "status": "named",
            "note": None,
        }
    if repo == "machinery" and active_slug is not None:
        return {
            "name": "Machinery",
            "key": "machinery",
            "accent": None,
            "status": "public_other",
            "note": None,
        }
    if active_slug is not None:
        return {
            "name": "Other public project",
            "key": None,
            "accent": None,
            "status": "public_other",
            "note": None,
        }
    return {
        "name": "Project unknown",
        "key": None,
        "accent": None,
        "status": "unknown",
        "note": "Repository is not in the active public catalog",
    }


def _safe_work_summary(
    item: dict[str, Any],
    project: dict[str, Any],
    meta: dict[str, str | None],
) -> str:
    """Plain-English summary of what was being done, without private details or raw identifiers."""
    stage = item.get("stage")
    mode = item.get("mode") or meta.get("mode")
    if project["status"] in {"private", "withheld"}:
        if stage == "ci":
            return "Private automated checks (details withheld)"
        if stage == "merge_group":
            return "Private merge-queue check (details withheld)"
        if mode == "read-only":
            return "Private review or read-only check (details withheld)"
        return "Private work item (details withheld)"
    if project["status"] == "mismatch":
        return "Work item with mismatched repository and issue metadata"

    family = meta.get("research_task_family")
    role = meta.get("research_role")
    if stage == "ci":
        base = "Automated checks"
    elif stage == "merge_group":
        base = "Merge queue check"
    elif mode == "read-only" and role not in _WORK_KIND_BY_ROLE:
        base = "Independent review or read-only check"
    elif family and family in _WORK_KIND_BY_FAMILY:
        base = _WORK_KIND_BY_FAMILY[family]
    elif role and role in _WORK_KIND_BY_ROLE:
        base = _WORK_KIND_BY_ROLE[role]
    elif mode == "workspace-write":
        base = "Code or content change"
    else:
        base = "Recorded task"

    refs: list[str] = []
    pr = item.get("pr")
    if type(pr) is int:
        refs.append(f"PR #{pr}")
    ticket = item.get("ticket")
    if isinstance(ticket, str) and "#" in ticket:
        issue_num = ticket.rsplit("#", 1)[1]
        if issue_num.isdigit():
            refs.append(f"issue #{issue_num}")
    return f"{base} ({', '.join(refs)})" if refs else base


def _ci_exact_attempt_cause(batch_state: Path, item: dict[str, Any]) -> tuple[str, bool]:
    """Read exact-attempt CI failure receipt or staged JUnit presence without guessing across attempts."""
    drill = item.get("drill") or {}
    repo, run_id, run_attempt = drill.get("repo"), drill.get("run_id"), drill.get("run_attempt")
    if not isinstance(repo, str) or type(run_id) is not int or type(run_attempt) is not int or run_attempt < 1:
        return "Cause unknown (CI attempt not bound)", False
    junit = telemetry_query.junit_root(batch_state)
    parts = (repo, str(run_id), str(run_attempt))
    try:
        attempt_dir = telemetry_query._attempt_directory(junit, parts)
    except telemetry_query.Unavailable:
        return "Cause unknown (test evidence unreadable)", False
    if attempt_dir is not None:
        receipt = telemetry_query._ci_failure_receipt(attempt_dir)
        if receipt is not None:
            kind = receipt["kind"]
            if kind == "infrastructure":
                return "Confirmed CI infrastructure failure", True
            if kind.startswith("check: "):
                return f"Named check failed: {kind[7:]}", True
        try:
            files = telemetry_query._junit_files(junit, parts, telemetry_query.DEFAULT_SETTINGS)
        except telemetry_query.Unavailable:
            files = None
        if files:
            return "Failing test recorded for this exact attempt", True
    return "Cause unknown (no test report staged for this attempt)", False


def _symptom_cause_next(
    batch_state: Path,
    item: dict[str, Any],
    *,
    is_refused: bool = False,
    is_cancelled: bool = False,
    is_unknown: bool = False,
) -> tuple[str, str, bool, str]:
    """Return ``(symptom, cause_plain, cause_known, next_check)`` in plain words."""
    stage = item.get("stage")
    if is_refused:
        reason = str(item.get("latest_reason") or "reason_unknown")
        cause = _REFUSAL_PLAIN.get(reason, "Start check refused the task")
        cause_known = reason in _REFUSAL_PLAIN and reason != "reason_unknown"
        if item.get("started_later"):
            return (
                "Not started when requested; started on a later try",
                cause,
                cause_known,
                "No action needed; the task started later.",
            )
        return (
            "Not started when requested",
            cause,
            cause_known,
            "Check host slot room or route eligibility before retrying.",
        )

    if is_cancelled:
        if stage == "ci":
            return (
                "Automated checks were cancelled",
                "Cancelled on purpose",
                True,
                "Not counted as a failure; verify a newer revision ran if needed.",
            )
        return (
            "Task was cancelled before finishing",
            "Cancelled on purpose",
            True,
            "Not counted as a failure.",
        )

    if is_unknown:
        reason_key = str(item.get("unknown_reason") or "")
        symptom = _UNKNOWN_REASON_PLAIN.get(reason_key, "Outcome could not be classified from telemetry")
        return (
            symptom,
            "Measuring or reporting fault (outcome unknown)",
            False,
            "Open the timeline to inspect missing telemetry fields.",
        )

    if stage == "ci":
        conclusion = item.get("conclusion")
        failed_jobs = item.get("failed_jobs")
        jobs_note = (
            f" ({failed_jobs} failing job{'s' if failed_jobs != 1 else ''})"
            if type(failed_jobs) is int and failed_jobs > 0
            else ""
        )
        if conclusion == "timed_out":
            return (
                f"Automated checks timed out{jobs_note}",
                "Checks exceeded their time limit",
                True,
                "Open the drill-down to inspect the timed-out attempt.",
            )
        if conclusion == "startup_failure":
            return (
                "Automated checks failed to start",
                "Workflow startup failed before tests ran",
                True,
                "Open the drill-down to check workflow setup.",
            )
        if conclusion == "action_required":
            return (
                "Automated checks paused for approval",
                "Workflow run requires approval before running",
                True,
                "Check workflow approval state for this change.",
            )
        if conclusion == "stale":
            return (
                "Automated checks went stale",
                "Check run expired before completing",
                True,
                "Check whether a newer revision superseded this attempt.",
            )
        cause, known = _ci_exact_attempt_cause(batch_state, item)
        return (
            f"Automated checks failed{jobs_note}",
            cause,
            known,
            "Inspect failing tests for this exact attempt in the drill-down.",
        )

    if stage == "merge_group":
        if item.get("blamed_pr") is None:
            return (
                "Merge queue checks failed",
                "Cause unknown (no single change attributed)",
                False,
                "Inspect the merge-queue attempt in the drill-down.",
            )
        return (
            "Merge queue checks failed for this change",
            "Attributed to this change in the merge queue",
            True,
            "Inspect the failing tests for this merge-queue attempt.",
        )

    # stage == "run"
    status = item.get("status")
    settle_cause = item.get("settle_cause")
    timeout_code = item.get("timeout_code")
    if status == "no_deliverable":
        if settle_cause == "no_commits_or_unknown":
            return (
                "Finished without producing a change",
                "Cause unknown (no commits recorded)",
                False,
                "Open the attempt timeline to see where work stopped before committing.",
            )
        if settle_cause == "worktree_dirty_or_unknown":
            return (
                "Finished without delivering; uncommitted files left in workspace",
                "Cause unknown (uncommitted workspace files left behind)",
                False,
                "Open the attempt timeline to check what was left uncommitted.",
            )
        if settle_cause == "orchestrator_handoff":
            return (
                "Coordinator ended its turn before delivering",
                "Coordinator handed off before delivering",
                True,
                "Check whether the successor coordinator continued this work.",
            )
        return (
            "Finished without producing a change",
            "Cause unknown",
            False,
            "Open the attempt timeline to inspect why no change was delivered.",
        )
    if status == "timeout":
        if timeout_code == "stdout_silence_timeout":
            return (
                "Timed out with no output",
                "No output from the agent before the silence limit",
                True,
                "Open the attempt timeline to see which stage stalled.",
            )
        if timeout_code == "process_deadline_timeout":
            return (
                "Timed out before finishing",
                "Exceeded the hard time limit",
                True,
                "Open the attempt timeline and consider splitting the task if it ran long.",
            )
        if timeout_code == "initial_response_timeout":
            return (
                "Timed out waiting for first response",
                "No initial response from the agent",
                True,
                "Check provider health and open the attempt timeline.",
            )
        return (
            "Timed out before finishing",
            "Cause unknown (timeout type not recorded)",
            False,
            "Open the attempt timeline to see which stage stalled.",
        )
    if status == "rate_limited":
        return (
            "Stopped by provider rate limit",
            "Provider rate limit reached",
            True,
            "Wait for account headroom to reset, then check whether a follow-up started.",
        )
    if status == "crashed":
        return (
            "Stopped unexpectedly",
            "Cause unknown",
            False,
            "Open the attempt timeline to check exit details and logs.",
        )
    return (
        "Run ended with an error",
        "Cause unknown",
        False,
        "Open the attempt timeline to check exit details and logs.",
    )


def _reporting_alerts_reading(ctx: MonitorContext) -> dict[str, Any]:
    """Read cached firing alerts without starting a new network fetch; never guess 'no alerts' when stale/missing."""
    stored = _STORED_ALERTS(ctx)
    if stored is None:
        return {
            "status": "unknown",
            "reason": "alerts_unavailable",
            "observed_at": None,
            "stale_after_s": ops_router.ALERTS_STALE_AFTER_S,
            "heartbeat": None,
            "alerts": [],
            "source": "alertmanager:v2",
            "causal_link_to_work_failures": False,
        }
    observed_at = stored.get("observed_at")
    if stored.get("status") != "ok":
        return {
            "status": "unknown",
            "reason": stored.get("reason_code") or "alerts_unavailable",
            "observed_at": observed_at,
            "stale_after_s": ops_router.ALERTS_STALE_AFTER_S,
            "heartbeat": stored.get("heartbeat"),
            "alerts": [],
            "source": "alertmanager:v2",
            "causal_link_to_work_failures": False,
        }
    age_s = panel_values.observation_age_s(observed_at)
    is_stale = age_s is None or age_s > ops_router.ALERTS_STALE_AFTER_S
    rows = []
    for alert in stored.get("alerts") or ():
        if not isinstance(alert, dict):
            continue
        name = str(alert.get("alertname") or "UnrecognizedAlert")
        rows.append({
            **alert,
            "owner": ops_router.alert_owner_role(name),
        })
    return {
        "status": "stale" if is_stale else "ok",
        "reason": "alerts_stale" if is_stale else None,
        "observed_at": observed_at,
        "stale_after_s": ops_router.ALERTS_STALE_AFTER_S,
        "heartbeat": stored.get("heartbeat"),
        "alerts": rows,
        "source": "alertmanager:v2",
        "causal_link_to_work_failures": False,
    }


def _token_freshness_reading(
    ctx: MonitorContext,
    caller: telemetry_query.Caller,
    alerts_reading: dict[str, Any],
) -> dict[str, Any]:
    """Check cached token snapshot age and ``TokenDataStale`` alert; absence of an alert never proves freshness."""
    token_copy = ops_router.alert_copy("TokenDataStale") or {
        "alertname": "TokenDataStale",
        "title": "Token usage readings are stale",
        "meaning": "Token usage data has not been updated in time.",
        "next_step": "The infrastructure lane checks the usage collector and restores reporting.",
        "owner": "Infrastructure lane",
    }
    bound_s = model_stats_router.FRESHNESS_BOUND_SECONDS
    alerts_ok = alerts_reading.get("status") == "ok"
    alert_firing: bool | None = (
        any(row.get("alertname") == "TokenDataStale" for row in alerts_reading.get("alerts") or ())
        if alerts_ok
        else None
    )
    stored = _CACHED_TOKEN_SNAPSHOT(ctx, public_only=(caller is telemetry_query.PUBLIC_CALLER), schedule_refresh=False)
    if stored is None:
        state = "stale" if alert_firing is True else "unknown"
        reason = "token_data_stale_alert" if alert_firing is True else "snapshot_not_recorded"
        return {
            "state": state,
            "reason": reason,
            "cost_state": "unknown",
            "observed_at": None,
            "age_s": None,
            "stale_after_s": bound_s,
            "source": "model_stats:token_snapshot",
            "alert_firing": alert_firing,
            "absence_is_not_fresh": True,
            "alert_copy": token_copy,
        }
    _snapshot, age_s = stored
    observed_at = _isoformat_z(datetime.now(UTC) - timedelta(seconds=max(0.0, float(age_s))))
    fresh_reason: str | None
    if age_s > bound_s or alert_firing is True:
        state = "stale"
        fresh_reason = "snapshot_stale" if age_s > bound_s else "token_data_stale_alert"
        cost_state = "unknown"
    else:
        state = "fresh"
        fresh_reason = None
        cost_state = "available"
    return {
        "state": state,
        "reason": fresh_reason,
        "cost_state": cost_state,
        "observed_at": observed_at,
        "age_s": round(float(age_s), 1),
        "stale_after_s": bound_s,
        "source": "model_stats:token_snapshot",
        "alert_firing": alert_firing,
        "absence_is_not_fresh": True,
        "alert_copy": token_copy,
    }


def _enrich_monitor_errors(
    read: telemetry_query._Read,
    ctx: MonitorContext,
    body: dict[str, Any],
    *,
    since: str | None,
    hours: int | None,
) -> dict[str, Any]:
    """Attach the plain-English Monitor health projection to ``errors`` without altering existing keys."""
    result = body["result"]
    wh = result["work_health"]
    mp = _MONITOR_PROJECTS()
    batch_state = ctx.roots.batch_state_dir
    task_meta_cache: dict[str, dict[str, str | None]] = {}

    def _meta_for(task_id: str | None) -> dict[str, str | None]:
        if not task_id:
            return {}
        if task_id not in task_meta_cache:
            task_meta_cache[task_id] = _read_task_owner_meta(batch_state, task_id, read.caller)
        return task_meta_cache[task_id]

    def _shape_row(
        item: dict[str, Any],
        *,
        is_refused: bool = False,
        is_cancelled: bool = False,
        is_unknown: bool = False,
    ) -> dict[str, Any]:
        drill = item.get("drill") or {}
        meta = dict(_meta_for(drill.get("task_id")))
        req_id = drill.get("requested_task_id") or item.get("logical_task_id")
        if req_id and req_id != drill.get("task_id"):
            fallback_meta = _meta_for(req_id)
            if not fallback_meta.get("repo") or not item.get("repo") or fallback_meta["repo"] == item["repo"]:
                for key, value in fallback_meta.items():
                    if key != "repo" and not meta.get(key) and value:
                        meta[key] = value
        project = _project_attribution(item.get("repo"), item.get("visibility", "public"), item.get("ticket"), mp)
        owner, owner_source = _owner_from_task_meta(meta)
        symptom, cause_plain, cause_known, next_check = _symptom_cause_next(
            batch_state,
            item,
            is_refused=is_refused,
            is_cancelled=is_cancelled,
            is_unknown=is_unknown,
        )
        shaped: dict[str, Any] = {
            "ts": item["ts"],
            "first_ts": item.get("first_ts", item["ts"]),
            "project": project,
            "work_summary": _safe_work_summary(item, project, meta),
            "stage": item.get("stage", "admission" if is_refused else "run"),
            "stage_label": _STAGE_PLAIN.get(item.get("stage", "admission" if is_refused else "run"), "Run"),
            "symptom": symptom,
            "cause_plain": cause_plain,
            "cause_known": cause_known,
            "owner": owner,
            "owner_source": owner_source,
            "next_check": next_check,
            "visibility": item.get("visibility", "public"),
            "host_id": item.get("host_id"),
            "drill": drill,
        }
        if is_refused:
            shaped["tries"] = item["tries"]
            shaped["started_later"] = item["started_later"]
            shaped["started_later_at"] = item.get("started_later_at")
            shaped["reasons_plain"] = [
                {"label": _REFUSAL_PLAIN.get(code, "Start check refused the task"), "count": count}
                for code, count in sorted((item.get("reasons") or {}).items(), key=lambda kv: (-kv[1], kv[0]))
            ]
        else:
            shaped["attempts"] = item.get("attempts", 1)
            shaped["recovered"] = bool(item.get("recovered"))
            if shaped["recovered"]:
                rec_kind = str(item.get("recovery_kind") or "")
                shaped["recovery_plain"] = _RECOVERY_PLAIN.get(rec_kind, "A later attempt succeeded")
                shaped["recovered_at"] = item.get("recovered_at")
                shaped["next_check"] = "No action needed; a later attempt succeeded."
        return shaped

    stage_doc = telemetry_query.stage_aggregate(read, since=since, hours=hours)
    stage_res = stage_doc["result"]
    stage_timing = {
        "delivered_tasks": stage_res["delivered_tasks"],
        "complete_splits": stage_res["complete_splits"],
        "unknown_splits": stage_res["unknown_splits"],
        "stages": stage_res["stages"],
        "overlap": stage_res["overlap"],
        "outside_execution": stage_res["outside_execution"],
        "slowest_stage_counts": stage_res["slowest_stage_counts"],
        "legacy_unclassified_runs": stage_res["legacy_unclassified_runs"],
        "denominator_complete": stage_res["denominator_complete"],
        "landed_prs": stage_res["landed_prs"],
        "unmatched_landed_prs": stage_res["unmatched_landed_prs"],
        "freshness": stage_doc["freshness"],
        "window": stage_doc["window"],
        "provenance": stage_doc["provenance"],
        "considered": stage_doc["denominators"]["events_considered"],
    }

    alerts_reading = _reporting_alerts_reading(ctx)
    token_freshness = _token_freshness_reading(ctx, read.caller, alerts_reading)

    result["monitor"] = {
        "projects": mp.catalog(),
        "accounting": result["accounting"],
        "failed_work_total": wh["failed_work_total"],
        "failed_work": [_shape_row(item) for item in wh["failed_work"]],
        "recovered_work_total": wh["recovered_work_total"],
        "recovered_work": [_shape_row(item) for item in wh["recovered_work"]],
        "refused_tasks_total": wh["refused_tasks_total"],
        "refused_tries_total": wh["refused_tries_total"],
        "refused_started_later_total": wh["refused_started_later_total"],
        "refused_starts": [_shape_row(item, is_refused=True) for item in wh["refused_starts"]],
        "cancelled_work_total": wh["cancelled_work_total"],
        "cancelled_work": [_shape_row(item, is_cancelled=True) for item in wh["cancelled_work"]],
        "unknown_outcomes_total": wh["unknown_outcomes_total"],
        "unknown_outcomes": [_shape_row(item, is_unknown=True) for item in wh["unknown_outcomes"]],
        "missing_traces": wh["missing_traces"],
        "token_freshness": token_freshness,
        "reporting_alerts": alerts_reading,
        "stage_timing": stage_timing,
    }
    return body


@router.get("/v1/errors")
async def telemetry_v1_errors(request: Request, hours: int | None = Query(None), since: str | None = Query(None),
                              host_id: str | None = Query(None), stage: str | None = Query(None),
                              failure_code: str | None = Query(None), view: str | None = Query(None),
                              ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Failures in a window by stage and typed code, with optional pre-truncation stage/code filtering."""
    if view is not None and view != "monitor":
        return JSONResponse(
            status_code=422,
            content={"detail": "invalid_query", "message": "Invalid telemetry view parameter"},
            headers=_NO_STORE,
        )

    def _run(read: telemetry_query._Read) -> dict[str, Any]:
        body = telemetry_query.errors(
            read, since=since, hours=hours, stage=stage, failure_code=failure_code,
        )
        if view == "monitor":
            return _enrich_monitor_errors(read, ctx, body, since=since, hours=hours)
        return body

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


@router.get("/v1/process-report")
async def telemetry_v1_process_report(request: Request, until: str | None = Query(None),
                                      host_id: str | None = Query(None),
                                      ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """The weekly process report (#1880): flow metrics this week against last week, with denominators, unknown
    shares and the top bottleneck. Trusted default reads use the last complete report."""
    if until is None and host_id is None and _caller(request) is telemetry_query.TRUSTED_CALLER:
        # On the event loop, read() wakes a dormant refresh without waiting for it.
        snapshot, age = _process_report_snapshot(ctx).read()
        document = snapshot.report
        freshness = {**document["freshness"], "report_stale": age >= _PROCESS_REPORT_REFRESH_S}
        return JSONResponse(content={**document, "freshness": freshness}, headers=_NO_STORE)
    return await _answer(request, ctx, lambda read: process_report.build(
        read, until=until, model_stats=lambda: _process_report_snapshot(ctx).read()[0].model_stats), host_id=host_id)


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
                "status": latest_settlement.get("status") if latest_settlement else None,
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
    '{__name__=~"node_filesystem_size_bytes|node_filesystem_avail_bytes",'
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


def _capacity_pair(total: float | None, avail: float | None) -> dict[str, Any] | None:
    if total is None or avail is None or total <= 0 or avail < 0 or avail > total:
        return None
    total_i = round(total)
    avail_i = round(avail)
    used_i = max(0, total_i - avail_i)
    return {
        "total_bytes": total_i,
        "available_bytes": avail_i,
        "used_bytes": used_i,
        "used_pct": round((used_i / total_i) * 100.0, 1),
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
            pair = _capacity_pair(mount.get("node_filesystem_size_bytes"), mount.get("node_filesystem_avail_bytes"))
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
            "memory": _capacity_pair(m.get("node_memory_MemTotal_bytes"), m.get("node_memory_MemAvailable_bytes")),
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
    for idx, key in enumerate(remote_keys[1:], start=2):
        servers.append(
            build_slot(
                f"remote-{idx}",
                f"Remote server {idx}",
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
async def telemetry_v1_servers(ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Main and second server load, memory, and root disk from Prometheus node/node_remote jobs."""
    payload = await asyncio.to_thread(_server_health_reading, ctx)
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
