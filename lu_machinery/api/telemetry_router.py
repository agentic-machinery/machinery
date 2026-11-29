"""FastAPI router for local telemetry persistence.

This router owns per-tool timing telemetry from local hooks and the caller-scoped ``/api/telemetry/v1`` queries of
the ``telemetry-event.v2`` log (``lu_machinery.telemetry.query``). Module-build token telemetry
(``/api/telemetry/module-builds*``) is a product route in
``scripts.project_api.module_builds`` under the same prefix (Monitor split,
C-4687).
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lu_machinery.lib.readonly_sqlite import SQLiteConnection
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import query as telemetry_query

from .monitor_context import MonitorContext, get_ctx, resolve_context
from .project_state_router import BodyTooLargeError, read_json_body_bounded
from .repository_authority import _release_identity
from .runtime_router import local_body_read_access_refusal, local_body_read_refusal_response

router = APIRouter(prefix="/api/telemetry", tags=["telemetry"])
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
# Each query reads the retained log once (at most both 64 MiB scopes); with every slot taken a query answers 503 at
# once instead of queueing more scans behind it.
QUERY_CONCURRENCY = 2
_query_slots = threading.BoundedSemaphore(QUERY_CONCURRENCY)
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


@contextmanager
def _query_slot() -> Iterator[bool]:
    """One of the scan slots, or False at once when all are taken (no queueing behind running scans)."""
    admitted = _query_slots.acquire(blocking=False)
    try:
        yield admitted
    finally:
        if admitted:
            _query_slots.release()


def _answer(request: Request, ctx: MonitorContext, run: Any) -> JSONResponse:
    """Run one query; its arguments are validated before the log is read or a slot is taken."""
    read = telemetry_query.open_read(ctx.roots.batch_state_dir, _caller(request), gate=_query_slot)
    try:
        body = run(read)
    except telemetry_query.NotFound:
        return JSONResponse(status_code=404, content={"detail": "not_found"}, headers=_NO_STORE)
    except telemetry_query.QueryError as exc:
        return JSONResponse(status_code=422, content={"detail": "invalid_query", "reason": str(exc)},
                            headers=_NO_STORE)
    except telemetry_query.Busy:
        return JSONResponse(status_code=503, content={"detail": "telemetry_busy"},
                            headers={**_NO_STORE, "Retry-After": "1"})
    except telemetry_query.Unavailable:
        return JSONResponse(status_code=503, content={"detail": "telemetry_unavailable"}, headers=_NO_STORE)
    finally:
        read.close()  # the slot is held through the whole query, released only once it has answered
    return JSONResponse(content=body, headers=_NO_STORE)


@router.get("/v1/trace/{task_id}")
def telemetry_v1_trace(task_id: str, request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """One task's timeline from dispatch through review, CI and the merge group, with its failed stage."""
    return _answer(request, ctx, lambda read: telemetry_query.trace(read, task_id))


@router.get("/v1/errors")
def telemetry_v1_errors(request: Request, hours: int | None = Query(None), since: str | None = Query(None),
                        ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Failures in a window by stage and typed code."""
    return _answer(request, ctx, lambda read: telemetry_query.errors(read, since=since, hours=hours))


@router.get("/v1/triggers")
def telemetry_v1_triggers(request: Request, repo: str = Query(...), pr: int = Query(...),
                          ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Per reviewed head of one PR: observed CI trigger, exact pass, or missing coverage."""
    return _answer(request, ctx, lambda read: telemetry_query.triggers(read, repo, pr))


@router.get("/v1/tests")
def telemetry_v1_tests(request: Request, repo: str = Query(...), run_id: int = Query(...),
                       run_attempt: int | None = Query(None), ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """The exact failing tests of one CI run attempt, from that attempt's staged JUnit."""
    junit = telemetry_query.junit_root(ctx.roots.batch_state_dir)
    return _answer(request, ctx, lambda read: telemetry_query.tests(read, repo, run_id, run_attempt=run_attempt,
                                                                    junit=junit))


@router.get("/v1/deploy-check")
def telemetry_v1_deploy_check(request: Request, deployed_at: str = Query(...), expected_sha: str | None = Query(None),
                              ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """The live service revision and the failure rate after a deploy against the equal-length baseline before it."""
    return _answer(request, ctx, lambda read: telemetry_query.deploy_check(
        read, deployed_at=deployed_at, live_revision=lambda: live_revision(ctx), expected_sha=expected_sha))


@router.get("/v1/capacity")
def telemetry_v1_capacity(request: Request, task_id: str | None = Query(None), hours: int | None = Query(None),
                          since: str | None = Query(None), ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Recorded admission constraints versus unknown, for one task or a window."""
    return _answer(request, ctx, lambda read: telemetry_query.capacity(read, task_id=task_id, since=since,
                                                                       hours=hours))


# --- /api/telemetry/v1/tasks & host-configured observability links (TEL-UI-1128) ------------------------------------

GRAFANA_URL_ENV = "LU_GRAFANA_URL"
GRAFANA_TELEMETRY_DASHBOARD_ENV = "LU_GRAFANA_TELEMETRY_DASHBOARD"
GRAFANA_MODEL_STATS_DASHBOARD_ENV = "LU_GRAFANA_MODEL_STATS_DASHBOARD"
GRAFANA_LOKI_DATASOURCE_ENV = "LU_GRAFANA_LOKI_DATASOURCE"
GRAFANA_LOKI_SELECTOR_ENV = "LU_GRAFANA_LOKI_SELECTOR"

DEFAULT_TELEMETRY_DASHBOARD = "lu-telemetry"
DEFAULT_MODEL_STATS_DASHBOARD = "lu-model-stats"
DEFAULT_LOKI_DATASOURCE = "loki"
DEFAULT_LOKI_SELECTOR = '{job=~".+"}'

_GRAFANA_UID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_LOKI_SELECTOR_RE = re.compile(
    r'\{[A-Za-z_][A-Za-z0-9_]*\s*(?:=|!=|=~|!~)\s*"[^"\\\x00-\x1f\x7f]{1,64}"'
    r'(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*\s*(?:=|!=|=~|!~)\s*"[^"\\\x00-\x1f\x7f]{1,64}")*\}\Z'
)
_PORT_TOKEN_RE = re.compile(r"[1-9][0-9]{0,4}\Z")


def _has_unsafe_url_chars(value: str) -> bool:
    return (
        not value.isascii()
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value)
        or "\\" in value
    )


def _validate_grafana_url(raw: str | None) -> tuple[str, str | None]:
    """Validate host-configured ``LU_GRAFANA_URL``; fail closed on missing or malformed values.

    Accepts either a root-relative path prefix (for example ``/grafana``) or an ``http``/``https``
    base URL with no userinfo, query, fragment, dot segments or control characters. Never defaults
    to a hardcoded ``localhost:PORT`` literal.
    """
    if raw is None or raw == "":
        return "not_configured", None
    if _has_unsafe_url_chars(raw) or len(raw) > 512:
        return "invalid_config", None
    if raw.startswith("/"):
        if raw.startswith("//") or "?" in raw or "#" in raw:
            return "invalid_config", None
        segments = raw.split("/")
        if any(seg in {".", ".."} for seg in segments):
            return "invalid_config", None
        cleaned = raw.rstrip("/")
        return ("configured", cleaned) if cleaned else ("invalid_config", None)
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "invalid_config", None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return "invalid_config", None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return "invalid_config", None
    if parsed.query or parsed.fragment:
        return "invalid_config", None
    hostname = parsed.hostname
    if not hostname or "%" in hostname or parsed.netloc.endswith(":"):
        return "invalid_config", None
    if parsed.path and any(seg in {".", ".."} for seg in parsed.path.split("/")):
        return "invalid_config", None
    try:
        port = parsed.port
    except ValueError:
        return "invalid_config", None
    if port is not None:
        if not 1 <= port <= 65535:
            return "invalid_config", None
        port_token = parsed.netloc.rsplit(":", 1)[-1]
        if not _PORT_TOKEN_RE.fullmatch(port_token):
            return "invalid_config", None
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    port_part = f":{port}" if port is not None else ""
    path_part = parsed.path.rstrip("/")
    return "configured", f"{scheme}://{host_part}{port_part}{path_part}"


def _validate_grafana_uid(raw: str | None, default: str) -> str | None:
    if raw is None or raw == "":
        return default
    return raw if _GRAFANA_UID_RE.fullmatch(raw) else None


def _validate_loki_selector(raw: str | None) -> str | None:
    if raw is None or raw == "":
        return DEFAULT_LOKI_SELECTOR
    return raw if len(raw) <= 128 and _LOKI_SELECTOR_RE.fullmatch(raw) else None


def observability_links_config(caller: telemetry_query.Caller) -> dict[str, Any]:
    """Host-configured Grafana and Loki link settings, surfaced only to trusted local callers."""
    if caller is not telemetry_query.TRUSTED_CALLER:
        return {
            "grafana_state": "trusted_caller_required",
            "grafana_url": None,
            "dashboards": {"telemetry": None, "model_stats": None},
            "loki": {"datasource_uid": None, "selector": DEFAULT_LOKI_SELECTOR},
        }
    grafana_state, grafana_url = _validate_grafana_url(os.environ.get(GRAFANA_URL_ENV))
    return {
        "grafana_state": grafana_state,
        "grafana_url": grafana_url,
        "dashboards": {
            "telemetry": _validate_grafana_uid(os.environ.get(GRAFANA_TELEMETRY_DASHBOARD_ENV), DEFAULT_TELEMETRY_DASHBOARD),
            "model_stats": _validate_grafana_uid(os.environ.get(GRAFANA_MODEL_STATS_DASHBOARD_ENV), DEFAULT_MODEL_STATS_DASHBOARD),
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
    settings: telemetry_query.QuerySettings = telemetry_query.DEFAULT_SETTINGS,
) -> dict[str, Any]:
    """Caller-scoped list of tasks active in a window, joined with the same exact keys as ``trace``."""
    window = telemetry_query._window(since, hours, settings)
    all_events = read.events
    since_dt, until_dt = window

    # Index all retained caller-visible events once (O(N)) so every task's stage summary matches ``trace()``.
    own_indices: dict[str, list[int]] = defaultdict(list)
    reviews_by_parent_span: dict[tuple[str, str], list[int]] = defaultdict(list)
    reviews_by_head: dict[tuple[str | None, int, str], list[int]] = defaultdict(list)
    ci_by_span: dict[tuple[str, str], list[int]] = defaultdict(list)
    ci_by_head: dict[tuple[str | None, int, str], list[int]] = defaultdict(list)
    mg_by_head: dict[tuple[str | None, int, str], list[int]] = defaultdict(list)
    by_span_link: dict[tuple[str, str], list[int]] = defaultdict(list)

    in_window_mask: list[bool] = []
    for idx, event in enumerate(all_events):
        ts = telemetry_query._parse_ts(event["ts"])
        in_window_mask.append(since_dt <= ts <= until_dt)
        tid = event.get("task_id")
        if isinstance(tid, str):
            own_indices[tid].append(idx)
        ptid = event.get("parent_task_id")
        if isinstance(ptid, str) and ptid != tid:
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
            reviews_by_head[(event.get("repo"), event["pr"], event["reviewed_sha"])].append(idx)
        elif kind == telemetry_emit.CI_EVENT:
            trace_id, span_id = event.get("trace_id"), event.get("span_id")
            if isinstance(trace_id, str) and isinstance(span_id, str):
                ci_by_span[(trace_id, span_id)].append(idx)
            ci_by_head[(event.get("repo"), event["pr"], event["pr_head_sha"])].append(idx)
        elif kind == telemetry_emit.MERGE_GROUP_EVENT:
            for item in event.get("receipts") or ():
                mg_by_head[(event.get("repo"), item["pr"], item["head_sha"])].append(idx)

    rows: list[dict[str, Any]] = []
    for tid, own in own_indices.items():
        spans: set[tuple[str, str]] = set()
        heads: set[tuple[str | None, int, str]] = set()
        for idx in own:
            event = all_events[idx]
            if (event["event_type"] == telemetry_emit.SETTLEMENT_EVENT
                    and event.get("task_id") == tid
                    and isinstance(event.get("trace_id"), str)
                    and isinstance(event.get("span_id"), str)):
                spans.add((event["trace_id"], event["span_id"]))
            if event.get("pr"):
                for field in ("pinned_head", "reviewed_sha"):
                    if event.get(field):
                        heads.add((event.get("repo"), event["pr"], event[field]))
        linked: set[int] = set(own)
        for span in spans:
            linked.update(by_span_link.get(span, ()))
            linked.update(reviews_by_parent_span.get(span, ()))
            linked.update(ci_by_span.get(span, ()))
        for head in heads:
            linked.update(reviews_by_head.get(head, ()))
            linked.update(ci_by_head.get(head, ()))
            linked.update(mg_by_head.get(head, ()))
        if not any(in_window_mask[idx] for idx in linked):
            continue
        ordered = [all_events[idx] for idx in sorted(linked)]
        entries = [telemetry_query._entry(event) for event in ordered]
        stages, failed, unknown = telemetry_query._stage_summary(entries)
        own_settlements = [
            event for event in ordered
            if event["event_type"] == telemetry_emit.SETTLEMENT_EVENT and event.get("task_id") == tid
        ]
        latest_settlement = own_settlements[-1] if own_settlements else None
        repo = next((event["repo"] for event in reversed(ordered) if event.get("repo")), None)
        pr = next((event["pr"] for event in reversed(ordered) if event.get("pr") is not None), None)
        trace_id = next(
            (event["trace_id"] for event in reversed(own_settlements) if event.get("trace_id")),
            next((event["trace_id"] for event in reversed(ordered) if event.get("trace_id")), None),
        )
        rows.append({
            "task_id": tid,
            "first_ts": ordered[0]["ts"],
            "last_ts": ordered[-1]["ts"],
            "visibility": "private" if any(event["visibility"] == telemetry_emit.PRIVATE for event in ordered) else "public",
            "repo": repo,
            "pr": pr,
            "agent": latest_settlement.get("agent") if latest_settlement else None,
            "model": latest_settlement.get("model") if latest_settlement else None,
            "status": latest_settlement.get("status") if latest_settlement else None,
            "never_started_reason": latest_settlement.get("never_started_reason") if latest_settlement else None,
            "stages": stages,
            "failed_stage": failed,
            "unknown_stages": unknown,
            "review_rounds": sum(1 for event in ordered if event["event_type"] == telemetry_emit.REVIEW_EVENT),
            "event_count": len(ordered),
            "trace_id": trace_id,
        })

    rows.sort(key=lambda item: (-telemetry_query._parse_ts(item["last_ts"]).timestamp(), item["task_id"]))
    result = {
        "tasks": rows[: settings.max_items],
        "total_tasks": len(rows),
        "tasks_truncated": len(rows) > settings.max_items,
        "observability": observability_links_config(read.caller),
    }
    considered = sum(1 for flag in in_window_mask if flag)
    return read.envelope("tasks", result, window=window, considered=considered)


@router.get("/v1/tasks")
def telemetry_v1_tasks(request: Request, hours: int | None = Query(None), since: str | None = Query(None),
                       ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Caller-scoped tasks active in a window plus host-configured Grafana/Loki link settings."""
    return _answer(request, ctx, lambda read: _tasks_summary(read, since=since, hours=hours))
