"""Process-local resilience helpers for the playground API."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sqlite3
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from lu_machinery.common.repo_root import machinery_root
from lu_machinery.lib.readonly_sqlite import refuse_writable_corpus_database

logger = logging.getLogger(__name__)

DEFAULT_REQUEST_TIMEOUT_S = 10.0
DEFAULT_MAX_CONCURRENCY = 16
SNAPSHOT_DEFAULT_MAX_CONCURRENCY = 64
DEFAULT_SLOW_REQUEST_MS = 500.0
DEFAULT_SLOW_SQL_MS = 500.0
_MAX_EVENTS = 50
# Our own route sweeps (``lu_machinery.ops.verify_run``) send this header with
# this exact value. Their slow requests are still recorded for /api/health, but
# logged at INFO: a sweep calls every route cold, so its slowness is not a
# production warning. Any other value is ordinary traffic.
PROBE_HEADER = "X-LU-Probe"
PROBE_VERIFY = "verify"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def request_timeout_s() -> float:
    return max(0.1, _env_float("API_REQUEST_TIMEOUT_S", DEFAULT_REQUEST_TIMEOUT_S))


def max_concurrency(*, default: int = DEFAULT_MAX_CONCURRENCY) -> int:
    return max(1, _env_int("API_MAX_CONCURRENCY", default))


def slow_request_ms() -> float:
    return max(0.0, _env_float("API_SLOW_REQUEST_MS", DEFAULT_SLOW_REQUEST_MS))


def slow_sql_ms() -> float:
    return max(0.0, _env_float("API_SLOW_SQL_MS", DEFAULT_SLOW_SQL_MS))


class _ConcurrencyLimiter:
    def __init__(self) -> None:
        self._lock = Lock()
        self._in_flight = 0
        self._max_seen = 0
        self._saturated_count = 0

    def try_acquire(self, limit: int) -> bool:
        with self._lock:
            if self._in_flight >= limit:
                self._saturated_count += 1
                return False
            self._in_flight += 1
            self._max_seen = max(self._max_seen, self._in_flight)
            return True

    def release(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "in_flight": self._in_flight,
                "max_seen": self._max_seen,
                "saturated_count": self._saturated_count,
            }

    def reset_for_tests(self) -> None:
        with self._lock:
            self._in_flight = 0
            self._max_seen = 0
            self._saturated_count = 0


_limiter = _ConcurrencyLimiter()
_stats_lock = Lock()
_timeout_count = 0
_slow_requests: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
_slow_sql: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)


def _now_z() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _record_timeout(path: str, method: str, elapsed_ms: float, source: str) -> None:
    global _timeout_count
    with _stats_lock:
        _timeout_count += 1
        _slow_requests.append(
            {
                "ts": _now_z(),
                "method": method,
                "path": path,
                "status": 504,
                "duration_ms": round(elapsed_ms, 2),
                "event": "timeout",
                "source": source,
            }
        )


def _record_slow_request(
    path: str, method: str, status: int, elapsed_ms: float, waited_ms: float, source: str
) -> None:
    event = {
        "ts": _now_z(),
        "method": method,
        "path": path,
        "status": status,
        "duration_ms": round(elapsed_ms, 2),
        "planned_wait_ms": round(waited_ms, 2),
        "event": "slow_request",
        "source": source,
    }
    with _stats_lock:
        _slow_requests.append(event)
    logger.log(
        logging.INFO if source == PROBE_VERIFY else logging.WARNING,
        "slow_api_request method=%s path=%s status=%s duration_ms=%.2f planned_wait_ms=%.2f source=%s",
        method,
        path,
        status,
        elapsed_ms,
        waited_ms,
        source,
    )


def _request_source(request: Request) -> str:
    """``verify`` for our own route sweeps, ``live`` for everything else."""
    return PROBE_VERIFY if request.headers.get(PROBE_HEADER) == PROBE_VERIFY else "live"


# The planned waits of the current request, as (start, end) perf_counter pairs.
# The middleware sets a fresh list per request. asyncio.to_thread and the
# threadpool that runs sync endpoints copy the context, so a wait on a worker
# thread appends to the same list.
_planned_waits: ContextVar[list[tuple[float, float]] | None] = ContextVar("planned_waits", default=None)
_planned_waits_lock = Lock()


@contextmanager
def planned_wait() -> Iterator[None]:
    """Mark a deliberate, bounded freshness wait inside the current request.

    The slow-request threshold measures the request's time outside such waits:
    a read that finds its snapshot dormant waits for the refresh on purpose,
    and that wait is not slowness. Outside a request this does nothing.
    """
    waits = _planned_waits.get()
    started = time.perf_counter()
    try:
        yield
    finally:
        if waits is not None:
            ended = time.perf_counter()
            with _planned_waits_lock:
                waits.append((started, ended))


def _planned_wait_ms(waits: list[tuple[float, float]], start: float, end: float) -> float:
    """Wall time inside ``[start, end]`` covered by at least one planned wait.

    Concurrent waits of one request overlap; their union is counted once, so a
    request can never subtract more than the time it actually spent waiting.
    """
    with _planned_waits_lock:
        spans = sorted((max(a, start), min(b, end)) for a, b in waits)
    covered = 0.0
    cursor = start
    for a, b in spans:
        a = max(a, cursor)
        if b > a:
            covered += b - a
            cursor = b
    return covered * 1000


def _record_slow_sql(query: str, elapsed_ms: float, caller: str) -> None:
    event = {
        "ts": _now_z(),
        "query": " ".join(str(query).split())[:240],
        "caller": caller,
        "duration_ms": round(elapsed_ms, 2),
    }
    with _stats_lock:
        _slow_sql.append(event)
    logger.warning(
        "slow_sql_query caller=%s duration_ms=%.2f query=%s",
        caller,
        elapsed_ms,
        event["query"],
    )


_PACKAGE = machinery_root()
_SELF_SUFFIX = (
    f"{Path(__file__).parents[1].name}/{Path(__file__).parent.name}/{Path(__file__).name}"
)


def _caller() -> str:
    for frame in inspect.stack()[2:8]:
        if not frame.filename.endswith(_SELF_SUFFIX):
            return _sanitize_caller(frame.filename, frame.lineno)
    return "unknown"


def _sanitize_caller(filename: str, lineno: int) -> str:
    """Return a package-relative ``path:line`` caller tag.

    The tag is published on ``/api/health`` (``recent_slow_sql[*].caller``),
    so it must never carry an absolute filesystem root. Frames in this package
    become ``<package>/...:line``; anything outside it collapses to a basename.
    """
    path = Path(filename)
    try:
        relative = Path(_PACKAGE.name, path.resolve().relative_to(_PACKAGE))
    except (OSError, RuntimeError, ValueError):
        relative = Path(path.name)
    return f"{relative.as_posix()}:{lineno}"


def _route_label(path: object) -> str | None:
    """A route template safe to use as one label, or none."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    if '"' in path or "\n" in path or "\r" in path:
        return None
    return path


def route_template(scope: Mapping[str, Any]) -> str:
    """Return the matched route template, never the request path or query.

    ``scope["route"]`` is the route as declared on its own router. For an
    included router that path is only the suffix: ``/api/delegate/tasks/{task_id}``
    would read ``/tasks/{task_id}``.
    FastAPI stores this match's prefixed template on
    ``scope["fastapi"]["effective_route_context"]``. That object is the match,
    not the first mount of the route: ``/artifacts`` and ``/files`` include the
    same router. The request path is never used: a path parameter would carry a
    caller's identifiers. A match with no usable template is ``unmatched``.
    """
    fastapi_scope = scope.get("fastapi")
    if isinstance(fastapi_scope, dict):
        effective = fastapi_scope.get("effective_route_context")
        labeled = _route_label(getattr(effective, "path", None))
        if labeled is not None:
            return labeled
    labeled = _route_label(getattr(scope.get("route"), "path", None))
    if labeled is not None:
        return labeled
    return "unmatched"


# Liveness must answer while the API is saturated, so it never takes a slot.
_LIMITER_EXEMPT_PATHS = frozenset({"/api/health"})


async def resilience_middleware(request: Request, call_next):
    """Bound request concurrency and convert wedged handlers into 504s."""
    if request.method == "GET" and request.url.path in _LIMITER_EXEMPT_PATHS:
        return await call_next(request)
    default_limit = (
        SNAPSHOT_DEFAULT_MAX_CONCURRENCY
        if getattr(request.app.state, "snapshot_mode", "legacy") == "snapshot"
        else DEFAULT_MAX_CONCURRENCY
    )
    limit = max_concurrency(default=default_limit)
    if not _limiter.try_acquire(limit):
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "1"},
            content={
                "error": "server_saturated",
                "detail": f"Too many in-flight requests for this worker (limit={limit})",
            },
        )

    source = _request_source(request)
    waits: list[tuple[float, float]] = []
    token = _planned_waits.set(waits)
    start = time.perf_counter()
    # Only the in-process snapshot collector sets this ASGI scope value.
    # Neither a probe header nor a loopback caller can extend an HTTP request.
    timeout_s = request.scope.get("snapshot_timeout_s", request_timeout_s())
    deadline = asyncio.timeout(timeout_s)
    try:
        async with deadline:
            response = await call_next(request)
    except TimeoutError:
        if not deadline.expired():
            raise  # the handler's own TimeoutError (socket.timeout too) is a 500, not a 504
        elapsed_ms = (time.perf_counter() - start) * 1000
        _record_timeout(route_template(request.scope), request.method, elapsed_ms, source)
        return JSONResponse(
            status_code=504,
            content={
                "error": "request_timeout",
                "detail": f"Request exceeded {timeout_s:.1f}s",
            },
        )
    finally:
        _planned_waits.reset(token)
        _limiter.release()

    end = time.perf_counter()
    elapsed_ms = (end - start) * 1000
    response.headers["X-Request-Duration-Ms"] = f"{elapsed_ms:.2f}"
    waited_ms = _planned_wait_ms(waits, start, end)
    if elapsed_ms - waited_ms >= slow_request_ms():
        _record_slow_request(
            route_template(request.scope),
            request.method,
            response.status_code,
            elapsed_ms,
            waited_ms,
            source,
        )
    return response


class TimedSQLiteCursor(sqlite3.Cursor):
    """sqlite3 cursor that records slow execute calls."""

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        start = time.perf_counter()
        try:
            return super().execute(sql, parameters)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            if elapsed_ms >= slow_sql_ms():
                _record_slow_sql(sql, elapsed_ms, _caller())

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        start = time.perf_counter()
        try:
            return super().executemany(sql, seq_of_parameters)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            if elapsed_ms >= slow_sql_ms():
                _record_slow_sql(sql, elapsed_ms, _caller())


class TimedSQLiteConnection(sqlite3.Connection):
    """sqlite3 connection that records slow direct execute calls."""

    def cursor(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        kwargs.setdefault("factory", TimedSQLiteCursor)
        return super().cursor(*args, **kwargs)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        start = time.perf_counter()
        try:
            return super().execute(sql, parameters)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            if elapsed_ms >= slow_sql_ms():
                _record_slow_sql(sql, elapsed_ms, _caller())

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        start = time.perf_counter()
        try:
            return super().executemany(sql, seq_of_parameters)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            if elapsed_ms >= slow_sql_ms():
                _record_slow_sql(sql, elapsed_ms, _caller())

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        start = time.perf_counter()
        try:
            return super().executescript(sql_script)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            if elapsed_ms >= slow_sql_ms():
                _record_slow_sql(sql_script, elapsed_ms, _caller())


def connect_sqlite(database: str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
    """Create a sqlite connection whose execute calls are slow-query logged."""
    refuse_writable_corpus_database(database, uri=bool(kwargs.get("uri")))
    kwargs.setdefault("factory", TimedSQLiteConnection)
    return sqlite3.connect(database, *args, **kwargs)


def get_resilience_snapshot() -> dict[str, Any]:
    with _stats_lock:
        timeout_count = _timeout_count
        slow_requests = list(_slow_requests)[-10:]
        slow_sql = list(_slow_sql)[-10:]
    return {
        "request_timeout_s": request_timeout_s(),
        "max_concurrency": max_concurrency(),
        **_limiter.snapshot(),
        "timeout_count": timeout_count,
        "slow_request_threshold_ms": slow_request_ms(),
        "slow_sql_threshold_ms": slow_sql_ms(),
        "recent_slow_requests": slow_requests,
        "recent_slow_sql": slow_sql,
    }


def reset_resilience_stats_for_tests() -> None:
    global _timeout_count
    _limiter.reset_for_tests()
    with _stats_lock:
        _timeout_count = 0
        _slow_requests.clear()
        _slow_sql.clear()
