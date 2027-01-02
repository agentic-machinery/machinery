"""
FastAPI server for playground dashboards.

Architecture:
  - main.py: shared endpoints (config, static files, health, orient)
  - batch_router.py: batch state, dispatcher, and websocket
"""

import asyncio
import functools
import hashlib
import html
import importlib.metadata
import logging
import mimetypes
import os
import re
import socket
import stat
import subprocess
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from secrets import token_hex
from typing import Any, Literal, NamedTuple
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from prometheus_client import CollectorRegistry, Counter, Histogram, ProcessCollector, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.exposition import CONTENT_TYPE_PLAIN_0_0_4
from prometheus_client.registry import Collector
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import MalformedRangeHeader, PlainTextResponse, RangeNotSatisfiable
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import lu_machinery.github_rest_cache as github_rest
from lu_machinery.agent_runtime.usage import has_headroom
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import physical_lines
from lu_machinery.common.release_layout import is_release_root
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.task_store_paths import bind_collector_batch
from lu_machinery.control_plane.storage import StoreId, assert_component_supported
from lu_machinery.github_check_rollup import group_collapsed_by_name
from lu_machinery.guardrails import worktree_containment
from lu_machinery.orientation_packet import PACKET_MAX_BYTES, json_bytes
from lu_machinery.research import registry as reg
from lu_machinery.telemetry import reader as telemetry_reader

try:
    from lu_machinery.path_safety import _clean_parts  # scripts/ on sys.path (test sys.path-hack)
except ImportError:
    from ..path_safety import _clean_parts  # scripts.api package import (production)

from lu_machinery.orchestration import issue_stream_audit as isa
from lu_machinery.orchestration.fleet_repos import FleetRepoError, learn_ukrainian_slug, resolve_active_fleet_repo

from . import config as config
from . import delegate_router as delegate_api
from . import orient_steering, subscriptions
from . import runtime_router as runtime_api
from . import state_router as state_api
from ._signal_log import install_signal_logging
from .ai_accounts import router as ai_accounts_router
from .ai_accounts import warm_ai_accounts
from .api_index import app_index
from .cluster_router import router as cluster_router
from .codexbar_usage import scheduler_status, start_periodic_refresh, stop_periodic_refresh
from .comms_prometheus import CommsCollector
from .comms_router import refresh_panel_metrics_periodically, warm_panel_metrics
from .comms_router import router as comms_router
from .credits_router import router as credits_router
from .cto_retros_router import router as cto_retros_router
from .delegate_router import router as delegate_router
from .docs_router import router as docs_router
from .epics_router import router as epics_router
from .epics_router import seed_manifest_inventory
from .fleet_router import router as fleet_router
from .fleet_workers_router import router as fleet_workers_router
from .git_hygiene_router import (
    refresh_pull_requests_periodically,
    refresh_repo_leftovers_periodically,
    warm_pull_requests,
)
from .git_hygiene_router import router as git_hygiene_router
from .git_prometheus import FleetGitCollector
from .goatcounter_prometheus import GoatCounterCollector
from .issues_router import router as issues_router
from .journal_router import owner_waits_router, warm_owner_waits
from .journal_router import router as journal_router
from .knowledge_router import router as knowledge_router
from .load_samples import sample as sample_host_load
from .milestones_router import router as milestones_router
from .milestones_router import warm_milestones
from .model_stats_router import ModelStatsCollector
from .model_stats_router import cached_snapshot as model_stats_cached_snapshot
from .model_stats_router import router as model_stats_router
from .monitor_context import MonitorContext, get_ctx, production_context, resolve_context
from .news_router import router as news_router
from .occupancy import router as occupancy_router
from .occupancy_local import resolve_launcher_host_id
from .ops_router import router as ops_router
from .ops_router import warm_alerts
from .opsec_sanitize import opsec_path_sanitizer_middleware
from .owner_orders_router import router as owner_orders_router
from .owner_orders_router import warm_owner_orders
from .page_life_router import router as page_life_router
from .panel_values import isoformat_z as _isoformat_z
from .panel_values import parse_iso_datetime as _parse_iso_datetime
from .planning import warm_planning
from .preload import preload_all
from .product_contribution import (
    OrientSection,
    ProductContribution,
    checked_product,
    has_suffix,
    install_providers,
    kernel_lookup,
    load_product,
    product_file,
)
from .project_state_router import router as project_state_router
from .prompts_router import router as prompts_router
from .provider_limits import router as provider_limits_router
from .releases_router import router as releases_router
from .repository_authority import build_repository_authority, cwd_role
from .resilience import get_resilience_snapshot, resilience_middleware, route_template
from .route_contracts import NAV_GROUPS, PAGE_CONTRACTS
from .rules_router import router as rules_router
from .runtime_router import router as runtime_router
from .seat_view import router as seat_view_router
from .session_router import router as session_router
from .session_streams_router import router as session_streams_router
from .snapshot_collector import CollectorSubprocess
from .snapshot_store import (
    METRICS_LOCAL_KEY,
    METRICS_PUBLIC_KEY,
    CollectorLaunchMode,
    SnapshotMode,
    SnapshotServeMiddleware,
    get_snapshot_reader,
    mark_context_snapshot_mode,
    resolve_collector_launch_mode,
    resolve_snapshot_mode,
    snapshot_db_path,
    visibility_is_current,
)
from .state_helpers import (
    Demand,
    PeriodicSnapshot,
    cache_get,
    cache_invalidate,
    cache_set,
    ctx_cache_scope,
)
from .state_router import router as state_router
from .state_router import schedule_state_scan_warmup, wait_for_routing_budget_startup
from .telemetry.response import add_json_telemetry, session_id_from_request
from .telemetry_router import live_revision as telemetry_live_revision
from .telemetry_router import router as telemetry_router
from .telemetry_router import warm_public_failures
from .worktrees_router import router as worktrees_router

# Read-only Git children (status refreshing the index) must never take
# index.lock: a request killed mid-call would leave it behind (#8874). Every
# child inherits this; an explicit operator value wins.
os.environ.setdefault("GIT_OPTIONAL_LOCKS", "0")

core_router = APIRouter()


def _initialize_epics_store(store: Any) -> None:
    """Create or migrate the epics store once at startup; its health read never does.

    The manifest seed can return before it touches the store (a missing or
    invalid registry), so the schema is opened here first. A store that cannot be
    opened is logged and left to the health route, which then answers 503,
    instead of stopping every other Monitor route.
    """
    if store is None:
        return
    try:
        store.database.connect().close()
    except Exception:
        logger.exception("epics store could not be initialized at startup")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Lifespan hook — wrap uvicorn signal handlers so we record WHO killed us.

    Without this, "Shutting down" lines in logs/api.log have no provenance.
    See scripts/api/_signal_log.py for the wrapper rationale.

    Startup uses the authority-service interlock. An authority that component
    cannot write refuses startup, so plane-status cannot report a store the
    seats do not write. Sqlite and shadow stay allowed.
    """
    ctx = _app.state.ctx
    product: ProductContribution = _app.state.product
    mode: SnapshotMode = getattr(_app.state, "snapshot_mode", "legacy")
    collector_mode: CollectorLaunchMode = getattr(_app.state, "collector_mode", "off")
    disable_loops: bool = bool(getattr(_app.state, "disable_background_loops", False))
    panel_refresh_task = None
    pull_requests_refresh_task = None
    repo_leftovers_refresh_task = None
    orient_refresh_task = None
    steering_refresh_task = None
    collector_proc: CollectorSubprocess | None = None
    try:
        # Reuse assert_component_supported; do not add a second allow-list.
        # ControlPlaneUnsupportedComponentError names the store and authority
        # and carries no connection string.
        assert_component_supported(StoreId.FLEET_COMMS, "authority_service")
        preload_all(product.preload, product.preload_optional)
        install_signal_logging()
        _initialize_epics_store(ctx.stores.epics_store)
        seed_manifest_inventory(
            ctx.roots.project_root,
            store=ctx.stores.epics_store,
            handoff_root=ctx.roots.live_repo_root,
            ctx=ctx,
        )
        if mode == "snapshot":
            if collector_mode == "embedded":
                collector_proc = CollectorSubprocess(ctx)
                _app.state.collector_subprocess = collector_proc
                await collector_proc.start()
        elif not disable_loops:
            # Warm the first routing-budget snapshot before launching background
            # warmers (steering/model-stats, CodexBar) so they
            # cannot hold _TASK_SCAN_LOCK or starve the GIL during startup. A saved
            # snapshot restored at startup is servable at once, so it skips the wait.
            try:
                schedule_state_scan_warmup(ctx, product.warmup)
            except Exception as exc:
                logger.warning("State scan warmup schedule on startup failed: %s", exc)
            await wait_for_routing_budget_startup(ctx)
            warm_ai_accounts(ctx)
            warm_panel_metrics(ctx)
            warm_pull_requests(ctx)
            try:
                isa.schedule_refresh(force=False)
            except Exception as exc:
                logger.warning("Issue stream audit refresh schedule on startup failed: %s", exc)
            panel_refresh_task = asyncio.create_task(refresh_panel_metrics_periodically(ctx), name="comms-metrics-refresh")
            pull_requests_refresh_task = asyncio.create_task(
                refresh_pull_requests_periodically(ctx), name="pull-requests-refresh"
            )
            repo_leftovers_refresh_task = asyncio.create_task(
                refresh_repo_leftovers_periodically(ctx), name="repo-leftovers-refresh"
            )
            orient_refresh_task = asyncio.create_task(refresh_orient_periodically(ctx, product), name="orient-refresh")
            steering_refresh_task = asyncio.create_task(
                refresh_steering_caches_periodically(ctx), name="steering-refresh"
            )
            start_periodic_refresh()
        yield
    finally:
        if collector_proc is not None:
            await collector_proc.stop()
            _app.state.collector_subprocess = None
        if steering_refresh_task is not None:
            steering_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await steering_refresh_task
        if orient_refresh_task is not None:
            orient_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await orient_refresh_task
        if pull_requests_refresh_task is not None:
            pull_requests_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await pull_requests_refresh_task
        if repo_leftovers_refresh_task is not None:
            repo_leftovers_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await repo_leftovers_refresh_task
        if panel_refresh_task is not None:
            panel_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await panel_refresh_task
        try:
            if mode != "snapshot" and not disable_loops:
                stop_periodic_refresh()
        finally:
            await ctx.runtime.close_resources()


def _error_envelope(
    error: str, detail: Any, *, status_code: int, headers: dict[str, str] | None = None
) -> JSONResponse:
    """Build the public error shape without serializing exception text.

    Route-specific ``HTTPException`` details remain available when they are
    already structured or short, stable API messages. Unhandled exceptions
    never pass their ``str(exc)`` representation to a client; the correlation
    id is the only diagnostic handle exposed on the wire.
    """
    content = {"error": error, "error_id": uuid.uuid4().hex, "detail": detail}
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content=content,
    )


def _sanitize_public_detail(detail: Any) -> Any:
    """Retain stable API details while dropping raw exception-shaped values."""
    if isinstance(detail, dict):
        return {str(key): _sanitize_public_detail(value) for key, value in detail.items() if key != "input"}
    if isinstance(detail, list):
        return [_sanitize_public_detail(value) for value in detail]
    if not isinstance(detail, str):
        return detail

    suspicious = (
        "Traceback (most recent call last)",
        "No such file or directory",
        "OperationalError:",
        "FileNotFoundError:",
        "PermissionError:",
        "ValueError:",
        "RuntimeError:",
        "status_failed:",
        "digest_failed:",
        "drift_failed:",
    )
    if any(marker in detail for marker in suspicious):
        return "request rejected"
    if re.search(
        r"(?<![A-Za-z0-9/])/(?:home|Users|Volumes|private|opt|srv|tmp|var)(?:/[^\s\"'<>]*)?",
        detail,
    ):
        return "request rejected"
    return detail


# A 404 at one of these namespaces, its root or anything under it (as a prefix route contract
# matches), keeps the JSON envelope: the API, and /files, the artifact alias the route contracts
# list for agents, without the browser page. Any other 404 is an address a browser followed.
_JSON_404_PREFIXES = ("/api/", "/files/")


def _not_found_page() -> HTMLResponse:
    """A small 404 page with the shared Monitor navigation and a link home. The path is not echoed."""
    return HTMLResponse(
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<title>Not found — Machinery</title>\n<link rel="icon" href="data:,">\n'
        '<link rel="stylesheet" href="/machinery.css">\n</head>\n<body>\n<header>\n'
        f'<div class="header-nav"><nav class="pages" id="machinery-nav" aria-label="Pages">{_machinery_nav_html(None)}</nav></div>\n'
        '</header>\n<main id="main">\n<h1>Not found</h1>\n'
        '<p>No Monitor page is at this address. <a href="/">Go to the Monitor home</a></p>\n</main>\n</body>\n</html>\n',
        status_code=404,
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Normalize handled HTTP errors without changing their status codes.

    The 404 body is chosen by path, never by headers: a small page outside ``_JSON_404_PREFIXES``.
    """
    if exc.status_code == 404 and not f"{request.url.path}/".startswith(_JSON_404_PREFIXES):
        return _not_found_page()
    return _error_envelope(
        "http_error",
        _sanitize_public_detail(exc.detail),
        status_code=exc.status_code,
        headers=exc.headers,
    )


async def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    """Return validation shape without echoing submitted values."""
    sanitized_errors = []
    for error in exc.errors():
        sanitized = {key: _sanitize_public_detail(value) for key, value in error.items() if key not in {"ctx", "input"}}
        sanitized_errors.append(sanitized)
    return _error_envelope("validation_error", sanitized_errors, status_code=422)


# No Monitor response is meant to be framed or type-sniffed. A script-src policy
# is not set: every dashboard page carries one inline script, which would need a nonce.
_DEFAULT_RESPONSE_HEADERS = ((b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"))
_FRAME_ANCESTORS = b"frame-ancestors 'none'"


async def global_exception_handler(request: Request, exc: Exception):
    """Consistent JSON error format for unhandled exceptions.

    Starlette sends this response from its outermost error layer, outside
    ``MonitorResponseHeadersMiddleware``, so it carries the same defaults itself.
    """
    error_id = uuid.uuid4().hex
    logger.error("Unhandled Monitor API exception [%s]", error_id, exc_info=exc)
    del request
    headers = {name.decode(): value.decode() for name, value in _DEFAULT_RESPONSE_HEADERS}
    headers["content-security-policy"] = _FRAME_ANCESTORS.decode()
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "error_id": error_id,
            "detail": "internal server error",
        },
        headers=headers,
    )


# Server start time for uptime calculation
_SERVER_START = datetime.now(UTC)


@functools.cache
def _machinery_version() -> str | None:
    """The installed lu-machinery release this server runs, or None when no distribution is installed."""
    try:
        return importlib.metadata.version("lu-machinery")
    except importlib.metadata.PackageNotFoundError:
        return None


# --- /api/orient caching + failure isolation (GH #1309) ----------------
#
# Per-section TTLs (seconds). Tuned for each collector's cost + change
# frequency. A section's stored value is ``hit`` (current) while younger
# than its TTL; an older one is served labelled ``stale`` with its own
# ``generated_at`` while it refreshes (``_cached_detached_orient_section``).
#
# A TTL of ``0`` means "no freshness window at the orient layer": a stored
# value is never labelled current, so every read refreshes it. Use it for
# sections that already carry their own downstream cache (e.g. a product
# collector with its own 60 s TTL — an orient-layer window on top would stack
# the two and label up-to-119 s old data as fresh, reviewer BLOCKER #1309).
#
# The section deadlines bound what the request waits for. A collector runs
# on its own thread, including async collectors with their own event loops.
# If it outlives a request, it keeps its context's permit until it finishes.
ORIENT_SECTION_TTLS: dict[str, float] = {
    "git": 30.0,
    "issues": 120.0,
    "idle_prs": 60.0,
    "runtime": 60.0,
    "delegate": 30.0,
    "capacity": 15.0,
    "health": 15.0,
    "session_hints": 60.0,
}

ORIENT_SECTION_SOURCES: dict[str, str] = {
    "git": "git",
    "issues": "gh",
    "idle_prs": "gh",
    "runtime": "fs",
    "delegate": "fs",
    "capacity": "fs",
    "health": "probe",
    "session_hints": "fs",
}

ORIENT_SECTION_HARD_TIMEOUT_S = 5.0

IDLE_PR_THRESHOLD_S = 60 * 60
# Only the detached worker waits on this read, never a request. One conditional
# read per open PR takes several seconds (7-8 s for 11 PRs), so a 4 s bound
# failed every attempt and retried the whole fan-out every 30 s.
IDLE_PR_FETCH_TIMEOUT_S = 60.0
IDLE_PR_CACHE_KEY = "orient_idle_prs"
IDLE_PR_SUCCESSFUL_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
IDLE_PR_ADVISORY_MARKER = "advisory"
_CROSS_FAMILY_REVIEW_RE = re.compile(r"\bcross[- ]family\b", re.IGNORECASE)
_REVIEW_PASS_RE = re.compile(r"\b(?:approve(?:d)?|pass(?:ed)?)\b", re.IGNORECASE)
_REVIEW_BLOCK_RE = re.compile(
    r"\b(?:changes?[- ]requested|needs?[- ]work|blocked|fail(?:ed|ure)?)\b",
    re.IGNORECASE,
)
_REVIEW_HEAD_RE = re.compile(
    r"\b(?:at\s+)?head\b\s*(?:[:=]\s*)?`?([0-9a-f]{40})`?",
    re.IGNORECASE,
)

# Machinery sections only. The product contribution adds pipeline, wiki and
# governance (``ProductContribution.orient_sections``); ``_orient_layout``
# composes both in the response order the endpoint always had. Pipeline has
# TTL 0 on purpose: its collector carries its own 60 s cache, and stacking
# both labelled up-to-119 s old data as fresh (reviewer BLOCKER #1309 / B2).
ORIENT_SECTION_KEYS: tuple[str, ...] = tuple(ORIENT_SECTION_TTLS.keys())

# Lean cold-start preset (``?lean=true``): the small, lane-agnostic sections an agent needs to
# orient BEFORE it has selected work — tree state (git), active dispatches (delegate),
# blocking decisions (governance), health, and the handoff pointers / current goal
# (session_hints). Excludes the three heavy sections — ``pipeline`` (~2k module stats),
# ``issues`` (full gh list), ``wiki`` (per-track coverage) — which are fetched on demand via
# ``?sections=...``. ``capacity``, ``health``, and ``delegate`` stay in the
# preset but are cache-first / detached so a hung collector cannot pin the gather at 5 s
# (#6983, #10866).
LEAN_ORIENT_SECTIONS: tuple[str, ...] = (
    "git",
    "runtime",
    "delegate",
    "capacity",
    "health",
    "session_hints",
)

# Lean ``capacity``, ``health``, ``delegate`` and the full orient's ``issues``
# are cache-first and detached: CodexBar, integrity canaries, GitHub, and hung
# delegate collectors must not pin ``asyncio.gather`` at the 5 s section wall
# (#6983, #10866). A short join lets cheap collectors populate the same
# request. A collector still running after the wait can only contribute a
# previously measured value.
DETACHED_ORIENT_SECTION_KEYS: frozenset[str] = frozenset({"capacity", "health", "delegate", "issues"})
DETACHED_ORIENT_INLINE_WAIT_S = 0.4
# Each context limits concurrent slow scans to protect request threads from
# GIL contention. Collectors can outlive a request or app shutdown, so the
# permits belong to the context that owns the work.
DETACHED_ORIENT_COLLECT_LIMIT = 2
ORIENT_REFRESH_INTERVAL_S = 10.0
_orient_clock: Callable[[], float] = time.monotonic


@dataclass(eq=False)
class _OrientState:
    """Collection and snapshot state for one Monitor context."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    slots: threading.BoundedSemaphore = field(
        default_factory=functools.partial(threading.BoundedSemaphore, DETACHED_ORIENT_COLLECT_LIMIT),
    )
    refresh_threads: dict[str, threading.Thread] = field(default_factory=dict)
    fresh_threads: dict[str, threading.Thread] = field(default_factory=dict)
    # Collection start time orders concurrent publishes.
    values: dict[str, tuple[Any, str, float]] = field(default_factory=dict)
    errors: dict[str, tuple[str, float]] = field(default_factory=dict)
    pending: set[str] = field(default_factory=set)
    demand: dict[str, Demand] = field(default_factory=dict)


# Every live context's state, so a test drain also finds the workers of an app it did not build.
_orient_states: weakref.WeakSet[_OrientState] = weakref.WeakSet()
_orient_states_lock = threading.Lock()


def _new_orient_state() -> _OrientState:
    state = _OrientState()
    with _orient_states_lock:
        _orient_states.add(state)
    return state


def _orient_state(ctx: MonitorContext) -> _OrientState:
    state: _OrientState = ctx.runtime.get_or_create_derived("orient-state", _new_orient_state)
    return state

# The idle-PR feed is deliberately cache-first. A live GitHub request is run by
# one detached daemon worker, never by the ASGI request path. The last successful
# result remains available as a stale fallback when GitHub is slow or unavailable.
_idle_pr_refresh_lock = threading.Lock()
_idle_pr_refresh_threads: dict[str, threading.Thread] = {}
_idle_pr_last_good: dict[str, tuple[dict[str, Any], str]] = {}
_idle_pr_last_error: dict[str, str] = {}
_idle_pr_next_retry_at: dict[str, float] = {}


def _run_command(
    args: list[str], *, timeout: float = 2.0, ctx: MonitorContext | None = None
) -> subprocess.CompletedProcess[str]:
    resolved_ctx = resolve_context(ctx)
    cwd = resolved_ctx.roots.live_repo_root if args and args[0] == "git" else resolved_ctx.roots.project_root
    if not Path(cwd).exists():
        return subprocess.CompletedProcess(args=args, returncode=127, stdout="", stderr="cwd does not exist")
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, OSError, AssertionError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args=args, returncode=127, stdout="", stderr=str(exc))


# The git section's five cheap reads are independent subprocesses that spend
# their time waiting, not computing. Run together they cost the slowest one
# instead of the sum, which matters most while detached collectors hold the GIL.
_GIT_PROBE_EXECUTOR = ThreadPoolExecutor(max_workers=5, thread_name_prefix="orient-git")


def _collect_git_orient_data(ctx: MonitorContext | None = None) -> dict:
    resolved_ctx = resolve_context(ctx)
    git = ["git", "--no-optional-locks"]
    probes = [
        _GIT_PROBE_EXECUTOR.submit(_run_command, [*git, *args], ctx=ctx)
        for args in (
            ("branch", "--show-current"),
            ("rev-parse", "--short=9", "HEAD"),
            ("rev-parse", "HEAD"),
            ("rev-list", "--count", "origin/main..HEAD"),
            ("log", "--oneline", "-5"),
        )
    ]
    branch_proc, head_proc, full_head_proc, ahead_proc, log_proc = (probe.result() for probe in probes)

    if branch_proc.returncode != 0:
        raise RuntimeError(branch_proc.stderr.strip() or "git branch failed")
    if head_proc.returncode != 0:
        raise RuntimeError(head_proc.stderr.strip() or "git rev-parse failed")
    if log_proc.returncode != 0:
        raise RuntimeError(log_proc.stderr.strip() or "git log failed")

    recent_commits = []
    # One ``--oneline`` record per physical line; a subject may contain NEL/LS/PS.
    for line in physical_lines(log_proc.stdout):
        line = line.strip()
        if not line:
            continue
        sha, _, subject = line.partition(" ")
        recent_commits.append({"sha": sha, "subject": subject})

    ahead_value = 0
    if ahead_proc.returncode == 0:
        try:
            ahead_value = int(ahead_proc.stdout.strip() or "0")
        except ValueError:
            ahead_value = 0
    # The two slow reads stay serial, status first. The status read never heals
    # a bare-drifted primary: a read of orientation must not write Git
    # configuration, so a bare primary reports its dirty state as unknown and
    # the health section's core.bare canary reports the drift.
    try:
        primary_status = worktree_containment.primary_checkout_dirty_status(
            resolved_ctx.roots.live_repo_root, heal=False
        )
    except Exception:
        branch = branch_proc.stdout.strip()
        primary_status = {
            "role": "primary",
            "head_sha": (full_head_proc.stdout.strip() if full_head_proc.returncode == 0 else None),
            "branch": branch,
            "protected_branch": branch in worktree_containment.PROTECTED_BRANCHES,
            # Unknown, not clean: the status read failed, so nothing is proven.
            "dirty": None,
            "dirty_count": None,
        }

    branch = branch_proc.stdout.strip()
    authority = build_repository_authority(
        project_root=resolved_ctx.roots.project_root,
        live_repo_root=resolved_ctx.roots.live_repo_root,
    )
    return {
        "branch": branch,
        "head": head_proc.stdout.strip(),
        "ahead_of_origin": ahead_value,
        "recent_commits": recent_commits,
        "primary_checkout_dirty": primary_status["dirty"],
        "primary_checkout": {
            "role": primary_status.get("role", "primary"),
            "head_sha": primary_status.get("head_sha")
            or (full_head_proc.stdout.strip() if full_head_proc.returncode == 0 else None),
            "dirty_count": dirty_count if isinstance(dirty_count := primary_status.get("dirty_count"), int) else None,
        },
        "cwd_role": cwd_role(Path(resolved_ctx.roots.live_repo_root)),
        "authority": authority,
    }


def _collect_issues_orient_data(ctx: MonitorContext | None = None) -> dict:
    """Fetch open GitHub issues via conditional REST.

    Raises ``RuntimeError`` on any failure. Raising is important —
    ``_cached_orient_section`` only caches successful returns, so a
    transient GitHub blip must not poison the issues cache for the full
    TTL window (reviewer BLOCKER, GH #1309). Timeouts surface as
    ``RuntimeError`` the same way a failed ``gh`` subprocess did.
    """
    issue_limit = 10
    try:
        payload = github_rest.list_open_issues(learn_ukrainian_slug(), limit=issue_limit, timeout=5.0)
    except github_rest.GitHubRestTimeout as exc:
        raise RuntimeError(str(exc)) from exc
    except github_rest.GitHubRestError as exc:
        raise RuntimeError(str(exc)) from exc
    if getattr(payload, "truncated", False) and len(payload) < issue_limit:
        raise RuntimeError("GitHub issue list truncated")

    now = datetime.now(UTC)
    issues = []
    for item in payload:
        created = _parse_iso_datetime(item.get("createdAt"))
        labels = item.get("labels") or []
        issues.append(
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "labels": [label.get("name") for label in labels if isinstance(label, dict) and label.get("name")],
                "age_days": max(0, (now.date() - created.date()).days) if created else None,
            }
        )
    return {"issues": issues}


def _idle_check_row_green(check: dict[str, Any]) -> bool:
    status = str(check.get("status") or "").upper()
    if status and status not in {"COMPLETED", "SUCCESS"}:
        return False
    outcome = str(check.get("conclusion") or check.get("state") or "").upper()
    return outcome in IDLE_PR_SUCCESSFUL_CONCLUSIONS


def _idle_pr_checks_green(pr: dict[str, Any]) -> bool:
    """Return whether every surviving non-advisory check for a PR is green.

    Historical runs collapse through :func:`group_collapsed_by_name`. A name
    stays red or pending when any surviving row is: a later success in another
    workflow does not hide an earlier failure, and a timestamp tie keeps both.
    Missing or malformed status data fails closed. Explicitly advisory checks
    follow the repository merge-hook convention and do not block eligibility.
    """
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup:
        return False

    named, other = group_collapsed_by_name(rollup)
    if other or not named:
        return False

    blocking_count = 0
    for name, rows in named.items():
        if IDLE_PR_ADVISORY_MARKER in name.casefold():
            continue
        blocking_count += 1
        if any(not _idle_check_row_green(row) for row in rows):
            return False

    return blocking_count > 0


def _idle_pr_has_review_gate(pr: dict[str, Any]) -> bool:
    """Return whether a proven review decision or a review comment clears the gate.

    One GitHub ``APPROVED`` review is not enough. REST cannot see how many
    approvals branch protection requires, so eligibility needs ``reviewDecision``
    ``APPROVED`` (only when that state is known) or an explicit cross-family
    comment. A missing decision fails closed.
    """
    if str(pr.get("reviewDecision") or "").upper() == "APPROVED":
        return True

    head_sha = pr.get("headRefOid")
    comments = pr.get("comments")
    if not isinstance(comments, list):
        return False
    ordered_comments = sorted(
        (comment for comment in comments if isinstance(comment, dict)),
        key=lambda comment: _parse_iso_datetime(comment.get("createdAt")) or datetime.min.replace(tzinfo=UTC),
    )
    for comment in reversed(ordered_comments):
        body = comment.get("body")
        if not isinstance(body, str) or not _CROSS_FAMILY_REVIEW_RE.search(body):
            continue
        head_match = _REVIEW_HEAD_RE.search(body)
        # A verdict counts only for the head it names: a comment without a head,
        # or a PR without a known head, cannot clear the gate.
        if (
            head_match is None
            or not isinstance(head_sha, str)
            or head_match.group(1).casefold() != head_sha.casefold()
        ):
            continue
        if _REVIEW_BLOCK_RE.search(body):
            return False
        return _REVIEW_PASS_RE.search(body) is not None
    return False


def _eligible_idle_pr(pr: dict[str, Any], *, now: datetime) -> dict[str, Any] | None:
    if pr.get("state") is not None and str(pr.get("state")).upper() != "OPEN":
        return None
    merge_state = pr.get("mergeStateStatus")
    if merge_state is not None and str(merge_state).upper() == "DIRTY":
        return None
    if pr.get("isDraft") is True or not _idle_pr_checks_green(pr):
        return None
    if not _idle_pr_has_review_gate(pr):
        return None

    number = pr.get("number")
    branch = pr.get("headRefName")
    updated_at = _parse_iso_datetime(pr.get("updatedAt"))
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or number <= 0
        or not isinstance(branch, str)
        or not branch
        or updated_at is None
    ):
        return None

    idle_seconds = (now - updated_at).total_seconds()
    if idle_seconds <= IDLE_PR_THRESHOLD_S:
        return None
    return {
        "number": number,
        "branch": branch,
        "minutes_idle": max(0, int(idle_seconds // 60)),
    }


def _collect_idle_prs_orient_data(ctx: MonitorContext | None = None) -> dict[str, Any]:
    """Fetch and filter the compact green+reviewed+idle PR projection.

    This function is only called by the detached refresh worker. The endpoint
    itself uses ``_cached_idle_pr_section`` and never waits for GitHub.
    The fresh list validates cached comments and reviews. Checks and commit
    statuses are polled independently for every PR that clears the comment gate.
    A timeout raises ``subprocess.TimeoutExpired`` so the
    worker reports ``gh_timeout``. Other failures raise ``RuntimeError`` and
    are not cached.
    """
    try:
        payload = github_rest.list_open_prs(
            learn_ukrainian_slug(),
            limit=1000,
            timeout=IDLE_PR_FETCH_TIMEOUT_S,
            include_comments=True,
            reuse_unchanged=True,
            detail_if=_idle_pr_has_review_gate,  # REST never reports APPROVED, so the comments alone decide this gate
        )
    except github_rest.GitHubRestTimeout as exc:
        raise subprocess.TimeoutExpired(cmd=["gh", "api"], timeout=exc.timeout) from exc
    except github_rest.GitHubRestError as exc:
        raise RuntimeError(str(exc)) from exc
    if not isinstance(payload, list):
        raise RuntimeError("gh pr list returned a non-list payload")
    if getattr(payload, "truncated", False):
        raise RuntimeError("GitHub pull list truncated")
    if getattr(payload, "stale", False) or any(
        item.get("detailReadComplete") is False
        and (item.get("comments") is None or _idle_pr_has_review_gate(item))
        for item in payload if isinstance(item, dict)
    ):
        raise RuntimeError("GitHub idle PR details unavailable")

    now = datetime.now(UTC)
    rows = [row for item in payload if isinstance(item, dict) if (row := _eligible_idle_pr(item, now=now)) is not None]
    rows.sort(key=lambda row: (-row["minutes_idle"], row["number"]))
    return {"idle_prs": rows}


def _run_idle_pr_refresh(collector: Callable[[], Any], scope: str) -> None:
    try:
        value = collector()
        if not isinstance(value, dict) or not isinstance(value.get("idle_prs"), list):
            raise RuntimeError("idle PR collector returned an invalid payload")
    except subprocess.TimeoutExpired:
        _idle_pr_last_error[scope] = "gh_timeout"
        _idle_pr_next_retry_at[scope] = time.monotonic() + 30.0
        return
    except Exception:
        _idle_pr_last_error[scope] = "gh_unavailable"
        _idle_pr_next_retry_at[scope] = time.monotonic() + 30.0
        return

    generated_at = _isoformat_z(datetime.now(UTC))
    cache_set(f"{IDLE_PR_CACHE_KEY}{scope}", (value, generated_at))
    _idle_pr_last_good[scope] = (value, generated_at)
    _idle_pr_last_error.pop(scope, None)
    _idle_pr_next_retry_at[scope] = 0.0


def _schedule_idle_pr_refresh(collector: Callable[[], Any], scope: str) -> None:
    if time.monotonic() < _idle_pr_next_retry_at.get(scope, 0.0):
        return
    with _idle_pr_refresh_lock:
        thread = _idle_pr_refresh_threads.get(scope)
        if thread is not None and thread.is_alive():
            return
        worker = threading.Thread(
            target=bind_collector_batch(_run_idle_pr_refresh),
            args=(collector, scope),
            daemon=True,
            name="orient-idle-pr-refresh",
        )
        _idle_pr_refresh_threads[scope] = worker
        worker.start()


def _cached_idle_pr_section(
    collector: Callable[..., Any],
    *,
    ctx: MonitorContext | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    ttl = ORIENT_SECTION_TTLS["idle_prs"]
    scope = _ctx_cache_scope(ctx)
    collector = functools.partial(collector, ctx)
    cached = cache_get(f"{IDLE_PR_CACHE_KEY}{scope}", ttl=ttl)
    if isinstance(cached, tuple) and len(cached) == 2:
        value, generated_at = cached
        if isinstance(value, dict) and isinstance(generated_at, str):
            return value, {
                "generated_at": generated_at,
                "stale_after_s": ttl,
                "source": "gh",
                "cache": "hit",
            }

    _schedule_idle_pr_refresh(collector, scope)
    scoped_last_good = _idle_pr_last_good.get(scope)
    if scoped_last_good is not None:
        value, generated_at = scoped_last_good
        meta: dict[str, Any] = {
            "generated_at": generated_at,
            "stale_after_s": ttl,
            "source": "gh",
            "cache": "miss",
            "stale": True,
            "refreshing": (_t := _idle_pr_refresh_threads.get(scope)) is not None and _t.is_alive(),
        }
        if (_err := _idle_pr_last_error.get(scope)) is not None:
            meta["error"] = _err
        return value, meta

    meta = {
        "generated_at": _isoformat_z(datetime.now(UTC)),
        "stale_after_s": ttl,
        "source": "gh",
        "cache": "miss",
        "refreshing": (_t := _idle_pr_refresh_threads.get(scope)) is not None and _t.is_alive(),
        "error": _idle_pr_last_error.get(scope, "refreshing"),
    }
    return None, meta


def reset_detached_orient_state_for_tests(
    ctx: MonitorContext | None = None,
    *,
    timeout_s: float = 10.0,  # not-a-parameter: test-only thread join bound
) -> None:
    """Drain and clear the orient state of ``ctx``, or of every live context when it is not given."""
    deadline = time.monotonic() + timeout_s
    current = threading.current_thread()
    alive: list[str] = []

    with _idle_pr_refresh_lock:
        idle_threads = [thread for thread in _idle_pr_refresh_threads.values() if thread is not current]
    for thread in idle_threads:
        remaining = max(0.0, deadline - time.monotonic())
        if thread.is_alive():
            thread.join(timeout=remaining)
    with _idle_pr_refresh_lock:
        for scope, thread in list(_idle_pr_refresh_threads.items()):
            if thread is not current and thread.is_alive():
                alive.append(thread.name)
            else:
                _idle_pr_refresh_threads.pop(scope, None)

    if ctx is None:
        with _orient_states_lock:
            states = list(_orient_states)
    else:
        states = [_orient_state(ctx)]
    for state in states:
        with state.lock:
            threads = [
                thread
                for thread in (*state.refresh_threads.values(), *state.fresh_threads.values())
                if thread is not current
            ]
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread.is_alive():
                thread.join(timeout=remaining)
        with state.lock:
            for key, thread in list(state.refresh_threads.items()):
                if thread is not current and thread.is_alive():
                    alive.append(thread.name)
                else:
                    state.refresh_threads.pop(key, None)
            for key, thread in list(state.fresh_threads.items()):
                if thread is not current and thread.is_alive():
                    alive.append(thread.name)
                else:
                    state.fresh_threads.pop(key, None)
            state.values.clear()
            state.errors.clear()
            state.pending.clear()
            state.demand.clear()
    _integrity_verdicts.clear()

    if alive:
        raise RuntimeError(f"detached orient worker(s) still alive after drain: {', '.join(alive)}")


def _collect_orient_section(
    collector: Callable[[], Any],
    key: str,
    state: _OrientState,
    *,
    collect_slot: bool,
    background: bool = False,
) -> None:
    """Collect one section and publish it by compare-and-set on when the collection began.

    A value replaces the stored value only if its stamp is newer, so the stored
    value never goes backwards; it clears an older error. An error is recorded
    only if it is newer than both the stored value and the last error. It never
    raises: a collector that raises anything, ``SystemExit`` included, records
    that error. A cheap section takes no permit, so it cannot queue behind
    a hung slow collector.
    """
    stamp, generated_at, value, error = _orient_clock(), _isoformat_z(datetime.now(UTC)), None, None
    try:
        with state.slots if collect_slot else nullcontext():
            stamp, generated_at = _orient_clock(), _isoformat_z(datetime.now(UTC))
            value = collector()
    except BaseException as exc:  # a worker thread would otherwise end without recording an error
        try:
            error = str(exc) or type(exc).__name__
        except BaseException:  # an exception whose text itself raises
            error = type(exc).__name__
    with state.lock:
        stored = state.values.get(key)
        last_error = state.errors.get(key)
        newer_than_value = stored is None or stamp > stored[2]
        newer_than_error = last_error is None or stamp > last_error[1]
        if error is None and newer_than_value:
            state.values[key] = (value, generated_at, stamp)
            if newer_than_error:
                state.errors.pop(key, None)
        elif error is not None and newer_than_value and newer_than_error:
            state.errors[key] = (error, stamp)
        if background:
            state.pending.discard(key)
        elif state.fresh_threads.get(key) is threading.current_thread():
            # A later fresh request must start a new scan once this one publishes.
            state.fresh_threads.pop(key)


def _schedule_detached_orient_refresh(
    key: str,
    collector: Callable[[], Any],
    state: _OrientState,
    *,
    collect_slot: bool,
    fresh: bool = False,
) -> threading.Thread:
    """Start the section's background (or ``fresh``) collection unless one is running; return the running one.

    Each kind is single-flight per section, so a section has at most one of each.
    """
    threads = state.fresh_threads if fresh else state.refresh_threads
    with state.lock:
        thread = threads.get(key)
        if thread is not None and thread.is_alive():
            return thread
        worker = threading.Thread(
            target=bind_collector_batch(_collect_orient_section),
            args=(collector, key, state),
            kwargs={"collect_slot": collect_slot, "background": not fresh},
            daemon=True,
            name=f"orient-{key}-{'fresh' if fresh else 'refresh'}",
        )
        threads[key] = worker
        if not fresh:
            state.pending.add(key)
        worker.start()
        return worker


_THREAD_WAIT_POLL_S = 0.005


async def _await_thread(thread: threading.Thread, timeout: float) -> None:
    """Wait up to ``timeout`` for ``thread`` without holding a pool thread.

    A full orient waits on up to a dozen detached sections at once. Joining each
    on a pool thread filled the pool with waiters, so a cold read took twice
    the wait.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while thread.is_alive() and (remaining := deadline - loop.time()) > 0:
        await asyncio.sleep(min(_THREAD_WAIT_POLL_S, remaining))


async def _cached_detached_orient_section(
    key: str,
    collector: Callable[..., Any],
    *,
    ctx: MonitorContext | None = None,
    ttl: float | None = None,
    source: str | None = None,
    is_async: bool = False,
    fresh: bool = False,
    collect_slot: bool,
    wait_s: float | None = None,
) -> tuple[Any, dict]:
    """Serve one orient section from its stored value.

    A stored value younger than the TTL is a ``hit``. An older one, whatever
    its age and TTL (zero included), is served at once, labelled ``stale`` with
    its own ``generated_at``, while one background refresh runs. With no stored
    value the read waits up to ``wait_s`` for that refresh. ``fresh`` starts
    (or joins) the section's one fresh collection and waits up to ``wait_s``.
    Every collection publishes the same way (``_collect_orient_section``), and
    nothing cancels another. A value is current when it is younger than the TTL
    or its collection began during this read. A hung collector never pins the
    gather. A read without a stored value, or a failed fresh read, returns
    null with ``meta.error``.
    """
    ttl = ORIENT_SECTION_TTLS.get(key, 60.0) if ttl is None else ttl
    source = ORIENT_SECTION_SOURCES.get(key, "fs") if source is None else source
    wait_s = DETACHED_ORIENT_INLINE_WAIT_S if wait_s is None else wait_s

    def compute() -> Any:
        return asyncio.run(collector(ctx)) if is_async else collector(ctx)

    state = _orient_state(resolve_context(ctx))
    meta: dict[str, Any] = {"stale_after_s": ttl, "source": source, "cache": "miss"}
    read_started = _orient_clock()
    with state.lock:
        before = state.values.get(key)
    if not fresh and before is not None and read_started - before[2] < ttl:
        return before[0], {**meta, "generated_at": before[1], "cache": "hit"}

    worker = _schedule_detached_orient_refresh(key, compute, state, collect_slot=collect_slot, fresh=fresh)
    if fresh or before is None:
        await _await_thread(worker, wait_s)
    timeout = f"section_timeout_{wait_s}s" if fresh and worker.is_alive() else None

    with state.lock:
        stored = state.values.get(key)
        last_error = state.errors.get(key)
        error = timeout or (last_error[0] if last_error is not None else None)
        refreshing = key in state.pending
    # A concurrent background failure can coexist with a newly published
    # measurement, including one awaited by several fresh requests.
    fresh_unavailable = fresh and (timeout is not None or (error is not None and stored is before))
    if stored is not None and not fresh_unavailable:
        value, generated_at, stamp = stored
        current = stamp >= read_started or _orient_clock() - stamp < ttl
        meta.update(generated_at=generated_at, stale=not current, refreshing=refreshing)
        if error is not None:
            meta["error"] = error
        return value, meta

    meta.update(generated_at=_isoformat_z(datetime.now(UTC)), refreshing=refreshing, error=error or "refreshing")
    return None, meta


def _collect_runtime_orient_data(ctx: MonitorContext | None = None) -> dict:
    resolved = resolve_context(ctx)
    # One shared counter across every usage read this section makes — agent
    # inventory (last-used models), the day usage summary, today's outcome
    # counts, and the per-agent headroom scan — so corrupt usage evidence is
    # surfaced on the runtime section instead of discarded (#9924).
    unreadable: dict[str, int] = {"files": 0, "lines": 0, "records": 0}
    agents = runtime_api.list_runtime_agents(ctx=resolved, unreadable=unreadable)
    usage = runtime_api.summarize_runtime_usage(days=1, ctx=resolved, unreadable=unreadable)
    recent = runtime_api.runtime_recent_outcomes_today(ctx=resolved, unreadable=unreadable)
    headroom = {}
    for agent_info in agents:
        name = agent_info.get("name")
        model = agent_info.get("default_model")
        if not name or not model:
            continue
        try:
            ok, _ = has_headroom(str(name), str(model), unreadable=unreadable)
        except Exception:
            ok = False
        headroom[str(name)] = ok

    by_agent = usage.get("by_agent", {})

    return {
        "agents": [agent["name"] for agent in agents if agent.get("name")],
        "recent_outcomes": recent,
        "by_agent": by_agent,
        "headroom": headroom,
        "unreadable": runtime_api._unreadable_summary(unreadable),
    }


def _collect_delegate_orient_data(ctx: MonitorContext | None = None) -> dict:
    resolved_ctx = resolve_context(ctx)
    recent = delegate_api.list_delegate_tasks(status="all", limit=5, ctx=resolved_ctx)
    active = delegate_api.active_delegate_count(ctx=resolved_ctx)
    return {
        "active_count": active,
        "recent": recent["tasks"],
    }


def _collect_capacity_orient_data(ctx: MonitorContext | None = None) -> dict:
    resolved_ctx = resolve_context(ctx)
    budget = state_api.compute_routing_budget(
        budget_config_path=machinery_path("config/agent_budgets.yaml"),
        tasks_dir=resolved_ctx.roots.batch_state_dir / "tasks",
        project_root=resolved_ctx.roots.project_root,
        curriculum_root=resolved_ctx.roots.curriculum_root,
        batch_state_dir=resolved_ctx.roots.batch_state_dir,
    )
    lanes_summary = {}
    agents = budget.get("agents", {})
    in_flight = budget.get("in_flight", {})
    for lane in state_api.SUBSCRIPTION_LANES:
        data = agents.get(lane, {})
        health = data.get("health", {})
        healthy = health.get("healthy", True) if isinstance(health, dict) else True
        lanes_summary[lane] = {
            "in_flight": in_flight.get(lane, 0),
            "healthy": healthy,
            "burn_pct_7d": data.get("burn_pct_7d"),
            "remaining_pct": data.get("remaining_pct"),
            "status": data.get("status", "unknown"),
        }
    rec = budget.get("recommendation", {}).get("primary_agent_for_code")
    return {
        "lanes": lanes_summary,
        "primary_recommendation": rec,
    }


logger = logging.getLogger(__name__)


def _port_open(host: str, port: int, timeout_s: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _core_bare_canary(ctx: MonitorContext | None = None) -> bool | None:
    """Detection canary for issue #2842: ``core.bare`` must stay false.

    ``core.bare`` lives in the SHARED ``.git/config``; if any subprocess flips it
    to ``true`` it silently breaks ``git`` work-tree ops for the main checkout AND
    every linked worktree at once. Reading git config does not need a work tree,
    so this check still functions while the footgun is active — which is when
    it's needed. On drift it reports ``False`` and logs an alert; it never writes
    the configuration, because a read of Monitor health must not change the host
    (repair is the explicit ``check_core_bare --fix`` action). Returns ``None``
    (unknown) when the check cannot run. Never raises: the canary must not break
    health collection.
    """
    resolved_ctx = resolve_context(ctx)
    from lu_machinery.hygiene.check_core_bare import check_core_bare  # noqa: PLC0415 — script-path fallback
    try:
        ok, message = check_core_bare(resolved_ctx.roots.project_root, fix=False)
    except Exception:
        logger.exception("core.bare canary (#2842) failed to run")
        return None  # unknown: a canary that cannot run proves nothing either way
    if not ok:
        logger.warning("core.bare canary (#2842): %s", message)
    return ok


def _self_symlink_canary(ctx: MonitorContext | None = None) -> bool | None:
    """Detection canary for the node_modules ELOOP footgun.

    A self-referential ``node_modules`` symlink (``X -> X``) is an infinite
    loop. ``npm run <script>`` builds its child PATH by walking the directory
    tree upward and prepending every ancestor ``node_modules/.bin``; resolving
    the looping ancestor makes ``spawn`` return ``ELOOP``, so every npm build
    dies instantly with exit 194 and no output — looking like "Astro is broken"
    when it is not. The loop is gitignored so CI cannot catch it; only a local
    canary can. On detection it reports the link without removing it; repair is
    an explicit doctor action. Never raises: the canary must not break health
    collection. See the autopsy
    ``docs/bug-autopsies/node-modules-eloop-symlink.md``.
    """
    resolved_ctx = resolve_context(ctx)
    from lu_machinery.hygiene.check_self_symlinks import check_self_symlinks  # noqa: PLC0415 — script-path fallback
    try:
        ok, message = check_self_symlinks(resolved_ctx.roots.project_root, fix=False)
    except Exception:
        logger.exception("node_modules ELOOP canary failed to run")
        return None  # unknown: a canary that cannot run proves nothing either way
    if not ok:
        logger.warning("node_modules ELOOP canary: %s", message)
    return ok


def _primary_integrity_canary(ctx: MonitorContext | None = None) -> bool | None:
    """Read-only checkout diagnostic for primary-checkout drift.

    #5803 follow-up: a worker detached the primary checkout (`checkout: moving
    from main to FETCH_HEAD`). Git-layer prevention was proven impossible
    against a same-UID process (design panel: gpt-5.6-sol + agy), so this
    canary detects drift and records diagnostic evidence without switching,
    fetching, or pulling the human's checkout.
    Never raises: the canary must not break health collection.
    """
    resolved_ctx = resolve_context(ctx)
    from lu_machinery.hygiene.check_primary_integrity import (  # noqa: PLC0415 — script-path fallback
        check_primary_integrity,
    )
    try:
        ok, message = check_primary_integrity(
            resolved_ctx.roots.project_root,
            fix=False,
            tasks_dir=resolved_ctx.roots.batch_state_dir / "tasks",
            state_dir=resolved_ctx.roots.batch_state_dir / "telemetry" / "primary-integrity",
        )
    except Exception:
        logger.exception("primary-integrity canary failed to run")
        return None  # unknown: a canary that cannot run proves nothing either way
    if not ok:
        logger.warning("primary-integrity canary: %s", message)
    return ok


def _node_modules_integrity_canary(ctx: MonitorContext | None = None) -> bool | None:
    """Read-only diagnostic for symlink corruption of the primary's node_modules.

    #6818 follow-up: sharing the primary's `node_modules`/`site/node_modules`
    with dispatch worktrees lets worktree writes reach the primary's real
    files (#6805 incident). ALERT-only, same posture as
    `_primary_integrity_canary` — detects and records, never repairs. Never
    raises: the canary must not break health collection.
    """
    resolved_ctx = resolve_context(ctx)
    from lu_machinery.hygiene.check_node_modules_integrity import (  # noqa: PLC0415 — script-path fallback
        check_node_modules_integrity,
    )
    try:
        ok, message = check_node_modules_integrity(
            resolved_ctx.roots.project_root,
            tasks_dir=resolved_ctx.roots.batch_state_dir / "tasks",
            state_dir=resolved_ctx.roots.batch_state_dir / "telemetry" / "node-modules-integrity",
        )
    except Exception:
        logger.exception("node_modules-integrity canary failed to run")
        return None  # unknown: a canary that cannot run proves nothing either way
    if not ok:
        logger.warning("node_modules-integrity canary: %s", message)
    return ok


def _venv_integrity_canary(ctx: MonitorContext | None = None) -> bool | None:
    """Read-only diagnostic for an empty/broken primary venv.

    #6830 follow-up: a mid-session venv rebuild left `.venv` with no
    site-packages, and separately, console-script launchers
    (`pytest`/`py.test`/`cbor2`) were found pointing at a deleted worktree
    venv. ALERT-only, same posture as `_node_modules_integrity_canary` —
    detects and records, never repairs. Never raises: the canary must not
    break health collection.
    """
    resolved_ctx = resolve_context(ctx)
    from lu_machinery.hygiene.check_venv_integrity import (  # noqa: PLC0415 — script-path fallback
        check_venv_integrity,
    )
    try:
        ok, message = check_venv_integrity(
            resolved_ctx.roots.project_root,
            tasks_dir=resolved_ctx.roots.batch_state_dir / "tasks",
            state_dir=resolved_ctx.roots.batch_state_dir / "telemetry" / "venv-integrity",
        )
    except Exception:
        logger.exception("venv-integrity canary failed to run")
        return None  # unknown: a canary that cannot run proves nothing either way
    if not ok:
        logger.warning("venv-integrity canary: %s", message)
    return ok


def _worktree_cleanup_integrity_canary(ctx: MonitorContext | None = None) -> bool | None:
    """Read-only diagnostic for a dark/red worktree-cleanup LaunchAgent.

    #6937 follow-up: launchd stopped starting the job after a venv rewrite
    (LWCR init failure, exit 78) and no receipt landed for two days.
    ALERT-only, same posture as `_venv_integrity_canary` — detects and
    records, never reloads launchd. Never raises: the canary must not break
    health collection.
    """
    resolved_ctx = resolve_context(ctx)
    from lu_machinery.hygiene.check_worktree_cleanup_integrity import (  # noqa: PLC0415 — script-path fallback
        check_worktree_cleanup_integrity,
    )
    try:
        ok, message = check_worktree_cleanup_integrity(
            resolved_ctx.roots.project_root,
            tasks_dir=resolved_ctx.roots.batch_state_dir / "tasks",
            state_dir=resolved_ctx.roots.batch_state_dir / "telemetry" / "worktree-cleanup-integrity",
        )
    except Exception:
        logger.exception("worktree-cleanup-integrity canary failed to run")
        return None  # unknown: a canary that cannot run proves nothing either way
    if not ok:
        logger.warning("worktree-cleanup-integrity canary: %s", message)
    return ok


def _tmp_usability_canary() -> dict:
    """Detection probe for issue #7164: /tmp usage plus a small write probe.

    A quota-exhausted tmpfs fails every write with EDQUOT while ``df`` still
    looks healthy; the probe classifies EDQUOT distinctly so the state is
    visible on the health glance instead of masquerading as random crashes.
    Never raises: the canary must not break health collection.
    """
    from lu_machinery.hygiene.check_tmp_usability import probe_tmp_usability  # noqa: PLC0415 — script-path fallback
    try:
        return probe_tmp_usability()
    except Exception:
        logger.exception("tmp-usability canary (#7164) failed to run")
        # Unknown, not healthy: a probe that cannot run proves nothing either way.
        return {"ok": None, "writable": None, "error": None, "probe_error": True}


def _backup_last_run_health(batch_state_dir: Path, *, now: datetime | None = None) -> dict[str, Any]:
    receipt = batch_state_dir / "backups" / "last-run.json"
    try:
        data = json_depth.loads(receipt.read_text(encoding="utf-8"), max_depth=512)
    except FileNotFoundError:
        return {"status": "unknown", "reason": "no_receipt"}
    except (OSError, ValueError):
        return {"status": "unknown", "reason": "unreadable_receipt"}
    if not isinstance(data, dict) or type(data.get("exit_status")) is not int:
        return {"status": "unknown", "reason": "invalid_receipt"}
    finished = data.get("finished_at_utc")
    if not isinstance(finished, str):
        return {"status": "unknown", "reason": "invalid_receipt"}
    try:
        finished_at = datetime.fromisoformat(finished.replace("Z", "+00:00"))
    except ValueError:
        return {"status": "unknown", "reason": "invalid_receipt"}
    if finished_at.tzinfo is None:
        return {"status": "unknown", "reason": "invalid_receipt"}
    current = now or datetime.now(UTC)
    status = "failed" if data["exit_status"] != 0 else "ok"
    if status == "ok" and current - finished_at > timedelta(hours=26):
        status = "stale"
    return {
        "status": status,
        "exit_status": data["exit_status"],
        "finished_at_utc": finished,
    }


# The filesystem integrity canaries detect slow-changing host damage (a broken
# venv, a looping symlink). One pass of them costs seconds of CPU: while it
# alerts, the venv canary parses every task record (about 14 s for 15,000) and
# starts a cold import probe. Each health refresh reuses a verdict this young.
INTEGRITY_CANARY_TTL_S = 300.0
_integrity_verdicts: dict[str, tuple[bool, float]] = {}


def _integrity_verdict(name: str, canary: Callable[..., bool | None], ctx: MonitorContext) -> bool | None:
    """Reuse a young verdict; an unknown one (``None``) is not stored, so the next refresh retries."""
    key = f"{name}{_ctx_cache_scope(ctx)}"
    cached = _integrity_verdicts.get(key)
    now = _orient_clock()
    if cached is not None and now - cached[1] < INTEGRITY_CANARY_TTL_S:
        return cached[0]
    ok = canary(ctx=ctx)
    if ok is not None:
        _integrity_verdicts[key] = (ok, now)
    return ok


def _collect_health_orient_data(
    ctx: MonitorContext | None = None,
    product_health: Callable[[MonitorContext], Mapping[str, Any]] | None = None,
) -> dict:
    resolved_ctx = resolve_context(ctx)
    mcp_sources_ok = _port_open("127.0.0.1", 8766, 0.2)
    tmp_usability = _tmp_usability_canary()
    core_bare_ok = _core_bare_canary(ctx=resolved_ctx)
    self_symlink_ok = _integrity_verdict("self_symlink", _self_symlink_canary, resolved_ctx)
    primary_integrity_ok = _integrity_verdict("primary", _primary_integrity_canary, resolved_ctx)
    node_modules_integrity_ok = _integrity_verdict("node_modules", _node_modules_integrity_canary, resolved_ctx)
    venv_integrity_ok = _integrity_verdict("venv", _venv_integrity_canary, resolved_ctx)
    worktree_cleanup_integrity_ok = _integrity_verdict("worktree_cleanup", _worktree_cleanup_integrity_canary, resolved_ctx)
    fields: dict[str, Any] = {
        "api": True,
        "mcp_sources": mcp_sources_ok,
        "mcp_rag": mcp_sources_ok,
    }
    if product_health is not None:
        fields.update(product_health(resolved_ctx))
    return {
        **fields,
        "git_core_bare_ok": core_bare_ok,
        "node_modules_symlinks_ok": self_symlink_ok,
        "primary_integrity_ok": primary_integrity_ok,
        "node_modules_integrity_ok": node_modules_integrity_ok,
        "venv_integrity_ok": venv_integrity_ok,
        "worktree_cleanup_integrity_ok": worktree_cleanup_integrity_ok,
        "tmp_usability_ok": tmp_ok if isinstance(tmp_ok := tmp_usability.get("ok"), bool) else None,
        "tmp_usability": tmp_usability,
        "backup_last_run": _backup_last_run_health(resolved_ctx.roots.batch_state_dir),
    }


def _first_non_empty_line(path: Path) -> str:
    fragments: list[str] = []
    try:
        with path.open(encoding="utf-8") as note:
            # Bound read-ahead even when a Unicode line break precedes a long
            # body with no newlines. Keep fragments until a splitlines boundary.
            while chunk := note.read(8192):
                for line in chunk.splitlines(keepends=True):
                    fragments.append(line)
                    if line[-1] in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
                        stripped = "".join(fragments).strip()
                        if stripped:
                            return stripped
                        fragments.clear()
    except OSError:
        return ""
    return "".join(fragments).strip()


def _collect_session_hints_orient_data(ctx: MonitorContext | None = None) -> list[dict]:
    resolved_ctx = resolve_context(ctx)
    session_state_dir = resolved_ctx.roots.project_root / "docs" / "session-state"
    if not session_state_dir.exists():
        return []
    hints = []
    for path in sorted(session_state_dir.glob("*.md"), reverse=True)[:10]:
        hints.append(
            {
                "file": str(path.relative_to(resolved_ctx.roots.project_root)),
                "first_line": _first_non_empty_line(path),
            }
        )
    return hints


# ==================== SHARED ENDPOINTS ====================


_ORIG_RUN_COMMAND = _run_command
_HEALTH_GIT_SHA_CACHE_MAX = 16
_HEALTH_GIT_SHA_CACHE: OrderedDict[str, tuple[tuple[object, ...], str | None]] = OrderedDict()
_HEALTH_GIT_SHA_CACHE_LOCK = threading.Lock()


def _stat_token(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size, st.st_ino


def _git_head_stamp(repo_root: Path) -> tuple[object, ...] | None:
    """Stat stamp for HEAD + its target ref + packed-refs; None when layout cannot be checked."""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            raw_gitdir = dot_git.read_text(encoding="utf-8", errors="strict").strip()
            if not raw_gitdir.startswith("gitdir:"):
                return None
            target = raw_gitdir[7:].strip()
            git_dir = Path(target) if os.path.isabs(target) else (repo_root / target)
        else:
            return None
        common_dir = git_dir
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            rel_common = commondir_file.read_text(encoding="utf-8", errors="strict").strip()
            if rel_common:
                common_dir = Path(rel_common) if os.path.isabs(rel_common) else (git_dir / rel_common)
        head_file = git_dir / "HEAD"
        head_token = _stat_token(head_file)
        if head_token is None:
            return None
        head_text = head_file.read_text(encoding="utf-8", errors="strict").strip()
        ref_token: tuple[int, int, int] | None = None
        packed_token: tuple[int, int, int] | None = None
        if head_text.startswith("ref:"):
            ref_name = head_text[4:].strip()
            if not ref_name or ref_name.startswith("/") or ".." in Path(ref_name).parts:
                return None
            ref_token = _stat_token(git_dir / ref_name) or _stat_token(common_dir / ref_name)
            packed_token = _stat_token(common_dir / "packed-refs")
        return head_text, head_token, ref_token, packed_token
    except (OSError, UnicodeError):
        return None


def _cached_checkout_sha(ctx: MonitorContext | None) -> str | None:
    resolved_ctx = resolve_context(ctx)
    repo_root = resolved_ctx.roots.live_repo_root
    use_cache = _run_command is _ORIG_RUN_COMMAND
    stamp = _git_head_stamp(repo_root) if use_cache else None
    key = os.fspath(repo_root)
    if use_cache and stamp is not None:
        with _HEALTH_GIT_SHA_CACHE_LOCK:
            cached = _HEALTH_GIT_SHA_CACHE.get(key)
            if cached is not None and cached[0] == stamp:
                _HEALTH_GIT_SHA_CACHE.move_to_end(key)
                return cached[1]
    head_proc = _run_command(["git", "--no-optional-locks", "rev-parse", "HEAD"], ctx=ctx)
    checkout_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
    if use_cache and stamp is not None and checkout_sha is not None:
        with _HEALTH_GIT_SHA_CACHE_LOCK:
            _HEALTH_GIT_SHA_CACHE[key] = (stamp, checkout_sha)
            _HEALTH_GIT_SHA_CACHE.move_to_end(key)
            while len(_HEALTH_GIT_SHA_CACHE) > _HEALTH_GIT_SHA_CACHE_MAX:
                _HEALTH_GIT_SHA_CACHE.popitem(last=False)
    return checkout_sha


def _health_instance_identity(ctx: MonitorContext | None = None) -> dict[str, str | None]:
    """Return loopback-safe opaque host id and serving vs checkout SHAs for /api/health."""
    resolved_ctx = resolve_context(ctx)
    host_label = resolve_launcher_host_id()
    checkout_sha = _cached_checkout_sha(ctx)
    project_root = resolved_ctx.roots.project_root.resolve()
    if is_release_root(project_root):
        serving_sha = project_root.name
        serving_mode = "release"
    else:
        serving_sha = None
        serving_mode = "checkout"
    return {
        "host": host_label,
        "git_sha": checkout_sha,
        "checkout_sha": checkout_sha,
        "serving_sha": serving_sha,
        "serving_mode": serving_mode,
    }


@core_router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """Pages declare an inline icon; a browser's own /favicon.ico probe gets a quiet 204, never an error."""
    return Response(status_code=204)


@core_router.get("/api")
async def api_index(request: Request) -> dict[str, Any]:
    """Index of every active Monitor API route, grouped by purpose, from the live OpenAPI schema."""
    return app_index(request.app)


def _snapshot_health_summary(request: Request, ctx: MonitorContext) -> dict[str, Any]:
    mode: SnapshotMode = getattr(request.app.state, "snapshot_mode", "legacy")
    collector_mode: CollectorLaunchMode = getattr(request.app.state, "collector_mode", "off")
    db_file = snapshot_db_path(ctx)
    summary: dict[str, Any] = {
        "mode": mode,
        "collector_mode": collector_mode,
        "store_present": db_file.is_file(),
    }
    if mode != "snapshot":
        return summary
    reader = get_snapshot_reader(ctx)
    hb = reader.read_heartbeat()
    proc: CollectorSubprocess | None = getattr(request.app.state, "collector_subprocess", None)
    summary["embedded_pid"] = proc.pid if proc is not None else None
    summary["embedded_restarts"] = proc.restarts if proc is not None else 0
    if hb is not None:
        summary["collector_heartbeat"] = {
            "pid": hb.pid,
            "age_s": round(max(0.0, time.time() - hb.heartbeat_at), 2),
            "cycle_count": hb.cycle_count,
            "rss_bytes": hb.rss_bytes,
            "cpu_seconds": round(hb.cpu_seconds, 2),
            "last_write_error": hb.last_write_error,
        }
    else:
        summary["collector_heartbeat"] = None
    return summary


@core_router.get("/api/health")
def health_check(request: Request, ctx: MonitorContext = Depends(get_ctx)):
    """Root health check — returns server status, API and lu-machinery versions, uptime."""
    now = datetime.now(UTC)
    uptime = now - _SERVER_START
    return {
        "status": "ok",
        "version": request.app.version,
        "machinery_version": _machinery_version(),
        "uptime_seconds": int(uptime.total_seconds()),
        "started_at": _SERVER_START.isoformat(),
        "checked_at": now.isoformat(),
        "instance": _health_instance_identity(ctx),
        "resilience": get_resilience_snapshot(),
        "codexbar": scheduler_status(),
        "snapshots": _snapshot_health_summary(request, ctx),
    }


def _ctx_cache_scope(ctx: MonitorContext | None) -> str:
    """Project-root scope for the idle PR feed and integrity probe caches."""
    return ctx_cache_scope(ctx)


async def _cached_orient_section(
    key: str,
    collector: Callable[..., Any] | Callable[..., Awaitable[Any]],
    *,
    is_async: bool = False,
    ctx: MonitorContext | None = None,
    ttl: float | None = None,
    source: str | None = None,
    background: bool = False,
    fresh: bool = False,
) -> tuple[Any, dict]:
    """Run one orient collector through the section cache (``_cached_detached_orient_section``).

    Returns (value, meta). Meta always includes ``generated_at``,
    ``stale_after_s``, ``source``, and ``cache`` ("hit" / "miss"); it
    adds ``error`` when a collector fails. Unavailable values use null.

    Detached sections (``DETACHED_ORIENT_SECTION_KEYS`` and product sections)
    wait at most ``DETACHED_ORIENT_INLINE_WAIT_S`` and share the collect slots.
    The others (git, runtime, session_hints) wait up to
    ``ORIENT_SECTION_HARD_TIMEOUT_S`` for their first or ``fresh`` value, as
    their inline collection did, and keep off the slots.

    ``ttl`` and ``source`` come from a product section; a machinery section
    takes them from ``ORIENT_SECTION_TTLS`` and ``ORIENT_SECTION_SOURCES``.
    """
    if key == "idle_prs":
        return _cached_idle_pr_section(collector, ctx=ctx)
    detached = background or key in DETACHED_ORIENT_SECTION_KEYS
    return await _cached_detached_orient_section(
        key, collector, ctx=ctx, ttl=ttl, source=source, is_async=is_async, fresh=fresh,
        collect_slot=detached, wait_s=DETACHED_ORIENT_INLINE_WAIT_S if detached else ORIENT_SECTION_HARD_TIMEOUT_S,
    )


@dataclass(frozen=True)
class OrientLayout:
    """The orient sections of one app: machinery sections plus the product's, in response order."""

    keys: tuple[str, ...]
    lean: tuple[str, ...]
    specs: Mapping[str, tuple[Callable[..., Any], bool]]
    product: Mapping[str, OrientSection]


# Retired machinery sections mapped to the preceding section so product
# contributions anchored after them still compose without exposing the section.
_RETIRED_ORIENT_ANCHORS: Mapping[str, str] = {"rollovers": "capacity"}


def _orient_layout(product: ProductContribution) -> OrientLayout:
    """Compose the machinery sections with the product's at their ``after`` anchors."""
    specs = _orient_section_specs(product)
    sections = dict(product.orient_sections())
    keys = list(ORIENT_SECTION_KEYS)
    pending = dict(sections)
    while pending:
        placed = [
            (key, anchor)
            for key, section in pending.items()
            if (anchor := section.after if section.after in keys else _RETIRED_ORIENT_ANCHORS.get(section.after))
            in keys
        ]
        if not placed:
            raise RuntimeError(f"orient sections with unknown anchors: {sorted(pending)}")
        for key, anchor in placed:
            section = pending.pop(key)
            keys.insert(keys.index(anchor) + 1, key)
            specs[key] = (section.collector, section.is_async)
    lean_keys = set(LEAN_ORIENT_SECTIONS) | {key for key, section in sections.items() if section.lean}
    lean = tuple(key for key in keys if key in lean_keys)
    return OrientLayout(tuple(keys), lean, specs, sections)


def _parse_orient_sections(sections_param: str | None, *, lean: bool = False, layout: OrientLayout) -> list[str]:
    """Validate and expand the optional ``sections`` query param.

    An explicit ``sections`` list always wins. When it is absent, ``lean`` selects the
    lightweight cold-start preset (``layout.lean``); otherwise the full payload.
    """
    default = list(layout.lean if lean else layout.keys)
    if sections_param is None:
        return default
    keys = [part.strip() for part in sections_param.split(",") if part.strip()]
    if not keys:
        return default
    unknown = [key for key in keys if key not in layout.specs]
    if unknown:
        valid = ", ".join(layout.keys)
        raise HTTPException(
            status_code=400,
            detail=f"Unknown orient section(s): {', '.join(unknown)}. Valid keys: {valid}",
        )
    return keys


def _orient_section_specs(product: ProductContribution) -> dict[str, tuple[Callable[..., Any], bool]]:
    """Return machinery orient collector specs using live module attributes (test-friendly)."""
    health = (
        _collect_health_orient_data
        if product.health is None
        else functools.partial(_collect_health_orient_data, product_health=product.health)
    )
    return {
        "git": (_collect_git_orient_data, False),
        "issues": (_collect_issues_orient_data, False),
        "idle_prs": (_collect_idle_prs_orient_data, False),
        "runtime": (_collect_runtime_orient_data, False),
        "delegate": (_collect_delegate_orient_data, False),
        "capacity": (_collect_capacity_orient_data, False),
        "health": (health, False),
        "session_hints": (_collect_session_hints_orient_data, False),
    }


async def _collect_orient_sections(
    ctx: MonitorContext, layout: OrientLayout, selected: Sequence[str], *, fresh: bool = False,
) -> list[tuple[Any, dict]]:
    """Requests and the lifespan warmer share the same section collectors."""
    return await asyncio.gather(*(
        _cached_orient_section(
            key, layout.specs[key][0], is_async=layout.specs[key][1], ctx=ctx,
            ttl=layout.product[key].ttl_s if key in layout.product else None,
            source=layout.product[key].source if key in layout.product else None,
            background=key in layout.product, fresh=fresh,
        )
        for key in selected
    ))


def warm_orient_for_collector(ctx: MonitorContext, product: ProductContribution) -> None:
    """Populate cold or expired orient sections so snapshot collection never persists placeholders."""
    layout = _orient_layout(product)
    state = _orient_state(ctx)
    now = _orient_clock()
    threads: list[threading.Thread] = []
    for key in layout.keys:
        if key == "idle_prs":
            ttl = ORIENT_SECTION_TTLS["idle_prs"]
            scope = _ctx_cache_scope(ctx)
            if cache_get(f"{IDLE_PR_CACHE_KEY}{scope}", ttl=ttl) is None:
                collector = functools.partial(layout.specs[key][0], ctx)
                _schedule_idle_pr_refresh(collector, scope)
                with _idle_pr_refresh_lock:
                    idle_thread = _idle_pr_refresh_threads.get(scope)
                if idle_thread is not None and idle_thread.is_alive():
                    threads.append(idle_thread)
            continue
        product_sec = layout.product.get(key)
        ttl = product_sec.ttl_s if product_sec is not None else ORIENT_SECTION_TTLS.get(key, 60.0)
        with state.lock:
            stored = state.values.get(key)
        if stored is not None and now - stored[2] < ttl:
            continue
        collector_fn, is_async = layout.specs[key]

        def _compute(fn: Callable[..., Any] = collector_fn, flag: bool = is_async) -> Any:
            return asyncio.run(fn(ctx)) if flag else fn(ctx)

        detached = key in DETACHED_ORIENT_SECTION_KEYS or key in layout.product
        worker = _schedule_detached_orient_refresh(key, _compute, state, collect_slot=detached, fresh=False)
        threads.append(worker)
    deadline = time.monotonic() + ORIENT_SECTION_HARD_TIMEOUT_S
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)


async def refresh_orient_periodically(ctx: MonitorContext, product: ProductContribution) -> None:
    """Keep the sections agents are reading warm between their polls, without stacking TTLs."""
    startup = True
    state = _orient_state(ctx)
    while True:
        try:
            layout = _orient_layout(product)
            # Warm expensive product scans once at startup. Afterwards a section
            # is refreshed only while requests read it: an app nobody orients
            # against runs no task-store scans, GitHub reads or host probes.
            selected = [
                key for key in layout.keys
                if (startup and key in layout.product) or ((demand := state.demand.get(key)) and demand.active())
            ]
            await _collect_orient_sections(ctx, layout, selected)
        except Exception:
            logger.warning("Orient refresh failed", exc_info=True)
        startup = False
        await asyncio.sleep(ORIENT_REFRESH_INTERVAL_S)


# The steering snapshot reads only stored values, so this loop keeps them current with no page
# open. Each step refreshes only what its own TTL has expired: GitHub-backed collections every
# 300 s within their hourly ceilings, local readings (alerts, owner waits, failures, workers) each
# tick, so a session start after a long idle reads a current picture rather than a woken one.
STEERING_REFRESH_INTERVAL_S = 30.0


def _wake_worker_snapshot(ctx: MonitorContext) -> None:
    """Count the steering view as a reader of the live-worker snapshot, so its writer stays awake."""
    delegate_api.active_snapshot(ctx).read_stored(wake=True)


def _sample_host_load(ctx: MonitorContext) -> None:
    """Record a bounded host-load sample off the event loop without leaking paths on error."""
    try:
        sample_host_load(ctx.roots.batch_state_dir)
    except Exception as exc:
        logger.warning("Load sampling failed: %s", type(exc).__name__)


_STEERING_WARM_STEPS: tuple[Callable[[MonitorContext], Any], ...] = (
    _sample_host_load,
    warm_alerts,
    warm_owner_waits,
    warm_owner_orders,
    warm_public_failures,
    _wake_worker_snapshot,
    warm_planning,
    warm_milestones,
    model_stats_cached_snapshot,
)


async def refresh_steering_caches_periodically(ctx: MonitorContext) -> None:
    """Keep every steering source current between session starts and CTO cycles."""
    while True:
        for step in _STEERING_WARM_STEPS:
            try:
                await asyncio.to_thread(step, ctx)
            except Exception:
                logger.warning("Steering refresh step failed", exc_info=True)
        await asyncio.sleep(STEERING_REFRESH_INTERVAL_S)


def _cap_lean_orient(response: dict[str, Any]) -> dict[str, Any]:
    """Keep the lean preset inside the orientation byte bound.

    Sections and section metadata that do not fit become locators.
    ``generated_at`` stays. The full ``/api/orient`` payload is unchanged.
    """
    protected = {"generated_at", "meta", "_telemetry", "orientation_bound"}

    def size(body: dict[str, Any]) -> int:
        return len(json_bytes(body))

    if size(response) <= PACKET_MAX_BYTES:
        return response
    omitted: list[str] = []
    existing_bound = response.get("orientation_bound")
    if isinstance(existing_bound, dict):
        existing_omitted = existing_bound.get("omitted")
        if isinstance(existing_omitted, dict) and isinstance(existing_omitted.get("locators"), list):
            for locator in existing_omitted["locators"]:
                if isinstance(locator, str) and locator not in omitted:
                    omitted.append(locator)
    bound: dict[str, Any] = {
        "max_bytes": PACKET_MAX_BYTES,
        "complete": False,
        "omitted": {"count": len(omitted), "locators": omitted},
    }
    response["orientation_bound"] = bound
    candidates = [
        (response, key)
        for key in response
        if key not in protected and not (isinstance(response[key], dict) and response[key].get("omitted") is True)
    ]
    meta = response.get("meta", {})
    candidates.extend(
        (meta, key)
        for key in meta
        if not (isinstance(meta[key], dict) and meta[key].get("omitted") is True)
    )
    while size(response) > PACKET_MAX_BYTES:
        if not candidates:
            break
        candidate = max(
            candidates,
            key=lambda item: len(json_bytes({item[1]: item[0][item[1]]})),
        )
        candidates.remove(candidate)
        container, key = candidate
        locator = f"GET /api/orient?sections={key}"
        section = container[key]
        stub: dict[str, Any] = {
            "omitted": True,
            "locator": locator,
            "bytes": len(json_bytes({key: section})),
        }
        if isinstance(section, dict):
            if isinstance(section.get("generated_at"), str):
                stub["generated_at"] = section["generated_at"]
            counts = section.get("counts")
            if isinstance(counts, dict) and len(json_bytes(counts)) <= 400:
                stub["counts"] = counts
        container[key] = stub
        if locator not in omitted:
            omitted.append(locator)
        bound["omitted"]["count"] = len(omitted)
    if size(response) > PACKET_MAX_BYTES:
        response.pop("orientation_bound", None)
        for key, value in list(response.items()):
            if key in {"generated_at", "meta", "_telemetry"} or not isinstance(value, dict):
                continue
            value.pop("counts", None)
    return response


@core_router.get("/api/orient")
async def orient(
    request: Request,
    fresh: bool = False,
    lean: bool = Query(
        False,
        description="Lean cold-start preset: return only the lightweight sections "
        "(git, runtime, delegate, capacity, governance, health, session_hints), "
        "skipping the heavy pipeline/issues/wiki and idle_prs. Ignored when 'sections' is given.",
    ),
    sections: str | None = Query(
        None,
        description="Comma-separated subset of orient sections to collect.",
    ),
    role: str | None = Query(
        None,
        max_length=reg.MAX_QUERY_VALUE_LEN,
        description="Opt-in ADR-011 P3 cold-start research role. Adds pointer-only research.",
    ),
    view: Literal["default", "steering"] = Query(
        "default",
        description="'steering': the bounded public-safe Monitor steering snapshot (lu_machinery.api.orient_steering). "
        "Local callers only; needs lean=true and cache_only=true and takes no sections or role.",
    ),
    cache_only: bool = Query(
        False,
        description="Serve stored readings only: start no collection and wait on nothing. Only with view=steering.",
    ),
):
    """One-shot agent orientation.

    A requested section can be null when collection is pending, fails, or
    times out. See ``meta[section]["error"]`` for the reason.

    Query params:
        fresh: if true, invalidate every ``orient_*`` cache entry before
            gathering. Use it when an agent just committed, renamed a
            file, or otherwise needs to see a change it made moments
            ago without waiting for the longest section TTL (up to
            120 s for ``issues``/``wiki``). The idle-PR refresh remains
            cache-first and detached. Reviewer BLOCKER B3 / #1309.
        sections: comma-separated list of section keys to collect. Unknown
            keys return 400. Omitted = full payload (back-compat).
        role: ADR-011 P3 opt-in. Absent → the response is byte-identical to
            the pre-P3 orient (no research key, no shared-cache contamination).
            Present + registry enabled → a pointer-only ``research`` section of
            the role's ``cold_start_roles`` announcements (≤5 / ≤1.5 KB, bodies
            fetched on demand). Computed fresh per request and never stored in
            the shared ``orient_*`` cache, so two roles can never contaminate
            each other's pointers.
    """
    if cache_only and fresh:
        raise HTTPException(status_code=400, detail="cache_only_and_fresh_mutually_exclusive")
    if view == "steering" or cache_only:
        # Owner waits and live workers are local operating state: the shared local guard decides.
        if (refusal := runtime_api.local_body_read_refusal_response(request)) is not None:
            return refusal
        if view != "steering" or not lean or not cache_only or sections is not None or role is not None:
            raise HTTPException(status_code=400, detail="steering_view_needs_lean_and_cache_only_alone")
        packet = await asyncio.to_thread(orient_steering.build_packet, get_ctx(request))
        return JSONResponse(packet, headers={"Cache-Control": "no-store"})
    if fresh:
        # A fresh read reruns every collector (Git, GitHub, the product's), so
        # only a caller the shared local guard accepts may ask for it.
        if (refusal := runtime_api.local_body_read_refusal_response(request)) is not None:
            return refusal
        cache_invalidate("orient_")

    layout = _orient_layout(request.app.state.product)
    selected = _parse_orient_sections(sections, lean=lean, layout=layout)
    # #7494: thread THIS app's context into every collector — the zero-arg
    # invocation made all 14 collectors fall back to production_context(),
    # defeating create_app() isolation (and rebuilding contexts per call).
    request_ctx = get_ctx(request)
    state = _orient_state(request_ctx)
    for key in selected:
        state.demand.setdefault(key, Demand()).touch()
    gather_results = await _collect_orient_sections(request_ctx, layout, selected, fresh=fresh)

    section_data: dict[str, Any] = {}
    section_metas: dict[str, dict[str, Any]] = {}
    for key, (value, meta) in zip(selected, gather_results, strict=True):
        section_data[key] = value
        section_metas[key] = meta

    generated_candidates: list[str] = [
        ts for m in section_metas.values() if isinstance(ts := m.get("generated_at"), str)
    ]
    top_generated_at = min(generated_candidates) if generated_candidates else _isoformat_z(datetime.now(UTC))

    response: dict[str, Any] = {
        "generated_at": top_generated_at,
        "meta": section_metas,
    }

    for key in layout.keys:
        if key not in section_data:
            continue
        value = section_data[key]
        response[key] = value
        if key in ("issues", "idle_prs"):
            response[key] = value.get(key) if isinstance(value, dict) else None
            if error := section_metas[key].get("error"):
                response[f"{key}_error"] = error
        product_section = layout.product.get(key)
        if product_section is not None and product_section.merge_meta and isinstance(value, Mapping):
            section_metas[key] = {**section_metas[key], **value}

    await asyncio.to_thread(_attach_cold_start_research, response, role)
    body = await asyncio.to_thread(add_json_telemetry, response, session_id=session_id_from_request(request))
    if lean and not (sections and sections.strip()):
        body = _cap_lean_orient(body)
    return body


def _attach_cold_start_research(response: dict[str, Any], role: str | None) -> None:
    """Add the ADR-011 P3 pointer-only research section for an opt-in role.

    No-op (leaving the response byte-identical to the pre-P3 orient) when no role
    is given, the kill switch is off, the registry cannot be exposed, or anything
    in the selector/loader path raises unexpectedly — fail-open, never a 500 for
    orient as a whole. POINTERS ONLY: it calls the role-only cold-start selector
    (``cold_start_roles``, never the AND matcher), never ``select_bodies``; record
    bodies are fetched on demand from the documented, well-known
    ``GET /api/knowledge/record/{id}`` (listed by ``GET /api``) — omitted here
    rather than repeated per response so the envelope stays inside the same
    ``MAX_FILTERED_BYTES`` (1536 B) budget the selector already caps pointers to.
    Computed inline, never cached at the orient layer, so role-specific pointers
    never share a cache key.
    """
    if not role or not role.strip():
        return
    try:
        if not reg.is_enabled():
            return
        runtime = reg.load_runtime_safe()
        if runtime is None:
            return
        pointers, _dropped = reg.select_cold_start_pointers(runtime, role)
        response["research"] = {"enabled": True, "records": pointers}
    except Exception:
        # Do not interpolate the role string — it is request-derived and would
        # reintroduce py/log-injection even after control-char scrubbing.
        logger.warning(
            "orient: cold-start research selector failed unexpectedly; omitting research section",
            exc_info=True,
        )
        response.pop("research", None)


@core_router.get("/api/monitor/brief/v1")
async def monitor_brief(request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """Daily Monitor brief from stored readings only; local-only, no-store, no collection."""
    if (refusal := runtime_api.local_body_read_refusal_response(request)) is not None:
        return refusal
    payload = await asyncio.to_thread(orient_steering.build_brief, ctx, request=request)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


# ==================== STATIC FILES (MUST BE LAST) ====================


MACHINERY_HOME_PATHS = frozenset({"machinery"})
_VERSION_PLACEHOLDER = "__MACHINERY_VERSION__"
_MACHINERY_REPOSITORY_PLACEHOLDER = "__MACHINERY_REPOSITORY__"
_CONTENT_REPOSITORY_PLACEHOLDER = "__CONTENT_REPOSITORY__"
_NAV_PLACEHOLDER = "__MACHINERY_NAV__"
_PAGE_FILES = frozenset(page.file for page in PAGE_CONTRACTS)


class _DashboardFile(NamedTuple):
    """A machinery dashboard file the static route serves."""

    path: Path  # the resolved file, inside the dashboards
    name: str  # the name it was found under (the path, its index.html or its .html alias): sets the media type
    page: str | None  # the page-contract file it is, by its resolved place in the dashboards: rendered, marked current
    shared_asset: bool


def _dashboard_file(dashboards_dir: Path, path: str, product: ProductContribution | None) -> _DashboardFile | None:
    """The machinery dashboard file the static route serves at ``path``, or ``None`` when it serves none.

    ``None`` leaves the path to the product's declared files. This is the one lookup: the
    route serves what it returns. Each candidate is looked up kernel first, so the answer is
    the same on every supported interpreter:

    1. its components are checked lexically (path_safety's rules); a refusal raises 403;
    2. the kernel looks it up (``kernel_lookup``): absent leaves it to the next candidate
       or the product, and any other failure (a loop, a denied directory, an overlong
       name) raises 404;
    3. only a path the kernel resolved is resolved by Python, and it must lie inside the
       dashboards, else 403 (an outside ``.html`` alias is skipped, as before);
    4. a regular file is served; a directory serves its ``index.html`` through the same steps.
    """
    if path in MACHINERY_HOME_PATHS:
        # The machinery home has its own address, so a product that owns ``/`` never hides it.
        path = "index.html"
    elif not path or path in {"/", "index.html"}:
        if product_file(product, "index.html") is not None:
            return None
        path = "index.html"
    root: Path | None = None

    def lookup(name: str, *, outside_is_absent: bool = False) -> tuple[int, _DashboardFile] | None:
        nonlocal root
        try:
            parts = _clean_parts((name,))
            candidate = dashboards_dir.joinpath(*parts)
        except ValueError:
            raise HTTPException(status_code=403, detail="Path traversal not allowed") from None
        try:
            found = kernel_lookup(candidate)
            # The kernel resolved a path under the dashboards, so they resolve too (unless the tree changed).
            dashboards = kernel_lookup(dashboards_dir) if found is not None and root is None else None
        except OSError:
            raise HTTPException(status_code=404) from None
        if found is None:
            return None
        if dashboards is not None:
            root = dashboards[1]
        if root is None:
            raise HTTPException(status_code=404)
        if not found[1].is_relative_to(root):
            if outside_is_absent:
                return None
            raise HTTPException(status_code=403, detail="Path traversal not allowed")
        page = found[1].relative_to(root).as_posix()
        shared_asset = path == page and page in {"machinery.js", "machinery.css"}
        return found[0], _DashboardFile(found[1], "/".join(parts), page if page in _PAGE_FILES else None, shared_asset)

    found = lookup(path)
    if found is not None:
        if stat.S_ISREG(found[0]):
            return found[1]
        if stat.S_ISDIR(found[0]):
            index = lookup(f"{path}/index.html")
            if index is not None and stat.S_ISREG(index[0]):
                return index[1]
    if not has_suffix(path):
        alias = lookup(f"{path}.html", outside_is_absent=True)
        if alias is not None and stat.S_ISREG(alias[0]):
            return alias[1]
    return None


def _machinery_nav_html(current_file: str | None) -> str:
    """The shared Monitor navigation: four group leads on the first row, the current group's other pages on the second.

    No script is required. The current page carries both ``aria-current="page"`` and visually
    hidden text (" (current page)") so every screen reader announces it in text. Pages a product
    declares stay served by the static route and are not entries here.
    """
    by_file = {page.file: page for page in PAGE_CONTRACTS}
    current_page = by_file.get(current_file) if current_file is not None else None
    active_group = current_page.nav_group if current_page is not None else None

    def link(url: str, label: str, *, is_current: bool, in_group: bool = False) -> str:
        attrs = []
        if in_group and not is_current:
            attrs.append('class="in-group"')
        if is_current:
            attrs.append('aria-current="page"')
        attr_str = f" {' '.join(attrs)}" if attrs else ""
        sr = '<span class="visually-hidden"> (current page)</span>' if is_current else ""
        return f'<a href="{html.escape(url, quote=True)}"{attr_str}>{html.escape(label)}{sr}</a>'

    primary = "".join(
        link(by_file[lead_file].url, group_label, is_current=(lead_file == current_file), in_group=(active_group == group_key))
        for group_key, group_label, lead_file in NAV_GROUPS
    )
    out = f'<span class="nav-row nav-primary">{primary}</span>'
    if active_group is not None:
        lead_file = {g: f for g, _, f in NAV_GROUPS}[active_group]
        sub_pages = [p for p in PAGE_CONTRACTS if p.nav_group == active_group and p.file != lead_file]
        if sub_pages:
            sub = "".join(link(p.url, p.nav_label, is_current=(p.file == current_file)) for p in sub_pages)
            out += f'<span class="nav-row nav-group">{sub}</span>'
    return out


def _machinery_page_response(page: Path, current_file: str) -> HTMLResponse:
    """A machinery page (the page-contract file ``current_file``) with the release, repository and navigation filled in.

    The page reads the version from the document, not from ``/api/health``, so a
    viewer behind the UI gateway (which does not admit that route) still sees it.
    With no distribution installed the value is empty and the header says unknown.
    """
    text = page.read_text(encoding="utf-8")
    if _VERSION_PLACEHOLDER in text or _MACHINERY_REPOSITORY_PLACEHOLDER in text:
        version = html.escape(_machinery_version() or "", quote=True)
        try:
            repository = resolve_active_fleet_repo("machinery").active_github
        except FleetRepoError:
            repository = ""
        text = text.replace(_VERSION_PLACEHOLDER, version)
        text = text.replace(_MACHINERY_REPOSITORY_PLACEHOLDER, html.escape(repository, quote=True))
    if _CONTENT_REPOSITORY_PLACEHOLDER in text:
        try:
            content = resolve_active_fleet_repo("public").active_github
        except FleetRepoError:
            content = ""  # the page then shows its proofs without links
        text = text.replace(_CONTENT_REPOSITORY_PLACEHOLDER, html.escape(content, quote=True))
    if _NAV_PLACEHOLDER in text:
        text = text.replace(_NAV_PLACEHOLDER, _machinery_nav_html(current_file))
    return HTMLResponse(text)


# RFC 9110 §§5.6.1, 8.8.3. Commas can occur inside an opaque tag. Empty list
# elements are allowed, but a wildcard must occupy the entire field.
_TAG_MEMBER = re.compile(r'[ \t]*(?:(W/)?("[!\x23-\x7e\x80-\xff]*")[ \t]*)?,')


def _asset_tag_matches(values: list[str], tag: str, *, weak: bool) -> bool:
    field = ",".join(values).strip(" \t")
    if field == "*":
        return True
    field += ","
    matched = False
    pos = 0
    while pos < len(field):
        member = _TAG_MEMBER.match(field, pos)
        if member is None:
            return False
        if member[2] == tag and (weak or not member[1]):
            matched = True
        pos = member.end()
    return matched


def _asset_modified_since(values: list[str], mtime: float) -> bool:
    if len(values) != 1:
        return False
    # The mail parser also accepts arbitrary zones and trailing fields.
    value = values[0].strip(" \t")
    if not re.fullmatch(
        r"(?:[A-Z][a-z]{2}, [0-9]{2} [A-Z][a-z]{2} [0-9]{4} [0-9:]{8} GMT"
        r"|[A-Z][a-z]+, [0-9]{2}-[A-Z][a-z]{2}-[0-9]{2} [0-9:]{8} GMT"
        r"|[A-Z][a-z]{2} [A-Z][a-z]{2} [ 0-9][0-9] [0-9:]{8} [0-9]{4})", value
    ):
        return False
    try:
        date = parsedate_to_datetime(value)
        return int(mtime) > date.replace(tzinfo=UTC).timestamp()
    except (ValueError, OverflowError):
        return False


class _AssetResponse(Response):
    """Keep the resolved path for static route callers and send exactly the bytes hashed."""

    def __init__(self, path: Path, content: bytes, headers: dict[str, str], status: int = 200):
        self.path = path
        super().__init__(content, status_code=status, headers=headers)


def _shared_asset(path: Path, media_type: str, request: Request) -> Response:
    # Read once in the sync route's worker. Reopening by name after hashing can
    # send the next release under the previous release's strong validator.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise HTTPException(status_code=404)
        data = source.read()
    tag = f'"{hashlib.sha256(data).hexdigest()}"'
    headers = {"etag": tag, "cache-control": "no-cache", "last-modified": formatdate(info.st_mtime, usegmt=True)}
    fields = Headers(raw=request.scope.get("headers", []))
    # RFC 9110 §13.2.2. A release can preserve the modification time, so
    # If-Modified-Since alone is never sufficient evidence for a 304.
    if "if-match" in fields:
        failed = not _asset_tag_matches(fields.getlist("if-match"), tag, weak=False)
    else:
        failed = _asset_modified_since(fields.getlist("if-unmodified-since"), info.st_mtime)
    if failed:
        return Response(status_code=412, headers={"cache-control": "no-store"})
    if "if-none-match" in fields and _asset_tag_matches(fields.getlist("if-none-match"), tag, weak=True):
        return Response(status_code=304, headers=headers)

    # Keep Starlette's MIME, If-Range, range coalescing and multipart framing.
    file = FileResponse(path, media_type=media_type, headers=headers)
    headers.update(file.headers)
    if "range" not in fields or ("if-range" in fields and not file._should_use_range(fields["if-range"])):
        return _AssetResponse(path, data, headers)
    size = len(data)
    try:
        ranges = file._parse_range_header(fields["range"], size)
    except MalformedRangeHeader as exc:
        return PlainTextResponse(exc.content, status_code=400)
    except RangeNotSatisfiable:
        return PlainTextResponse(status_code=416, headers={"content-range": f"bytes */{size}"})
    if not ranges:
        return _AssetResponse(path, data, headers)
    if len(ranges) == 1:
        start, end = ranges[0]
        headers["content-range"] = f"bytes {start}-{end - 1}/{size}"
        return _AssetResponse(path, data[start:end], headers, 206)
    boundary = token_hex(13)
    _, part = file.generate_multipart(ranges, boundary, size, headers["content-type"])
    headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
    body = b"".join(part(start, end) + data[start:end] + b"\r\n" for start, end in ranges)
    return _AssetResponse(path, body + f"--{boundary}--".encode(), headers, 206)


@core_router.get("/{path:path}")
def serve_static(path: str, request: Request, ctx: MonitorContext = Depends(get_ctx)):
    """Serve a machinery dashboard file, else a file the product declares (C-4687).

    Machinery files come from ``ctx.roots.dashboards_dir`` with traversal and
    symlink confinement (``_dashboard_file``). Page-contract files are rendered
    with the shared navigation; every other file is served as it is. A product
    page or asset is served only when the product contribution declares its URL
    path; ``/`` is the product home when the product declares one, else the
    machinery home, which is always at ``/machinery``. A page with a trailing slash
    is not that page (the lookup drops the slash), so it is a 404, never a redirect
    built from the request path; ``//`` stays the home.
    """
    dashboards_dir = ctx.roots.dashboards_dir
    if path in {"milestones", "milestones.html"}:
        query = request.url.query
        target = f"/projects?{query}" if query else "/projects"
        return RedirectResponse(url=target, status_code=308)
    product = getattr(request.app.state, "product", None)
    dashboard = _dashboard_file(dashboards_dir, path, product)
    if dashboard is not None:
        if dashboard.page is not None:
            if path.endswith("/") and path != "/":
                raise HTTPException(status_code=404)
            return _machinery_page_response(dashboard.path, dashboard.page)
        # Starlette's own rule, applied to the name the file was found under rather than to the link target.
        media_type = mimetypes.guess_type(dashboard.name)[0] or "application/octet-stream"
        if dashboard.shared_asset:
            return _shared_asset(dashboard.path, media_type, request)
        return FileResponse(dashboard.path, media_type=media_type)
    declared = product_file(product, "index.html" if path in {"", "/"} else path)
    if declared is not None:
        return FileResponse(declared)
    raise HTTPException(status_code=404)


_HTTP_METHODS = frozenset({"DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"})


def _route_template(scope: Scope) -> str:
    """Return the matched route template (``resilience.route_template``), with ``/metrics`` for its own path.

    The metrics endpoint answers outside the routers, so it has no match of its
    own; every other request is labelled by the shared matcher.
    """
    metrics_path = PrometheusMetricsMiddleware.METRICS_PATH
    if scope.get("method") == "GET" and scope.get("path") == metrics_path:
        return metrics_path
    return route_template(scope)


def _status_class(status_code: int) -> str:
    hundred = status_code // 100
    if 1 <= hundred <= 5:
        return f"{hundred}xx"
    return "5xx"


_METRICS_REFRESH_S = 5.0
_PROCESS_COLLECTOR = ProcessCollector(namespace="monitor", registry=None)
_PROCESS_METRICS = frozenset({"monitor_process_resident_memory_bytes", "monitor_process_cpu_seconds"})


class PublicTelemetryCollector:
    """Public-scope ``lu_telemetry_public_*`` series for the shared, unauthenticated scrape.

    Reads only ``events/public/`` and confirmed-public model-stats rows (``telemetry.reader.public_snapshot``),
    so no private, unclassified or legacy record moves a series. An unknown value is an absent series, never 0;
    an unreadable log yields no series at all. Private numbers never reach this scrape: trusted local callers read
    them through ``/api/telemetry/v1`` (plan Slice 4). ``lu_build_info{revision}`` names the serving commit.
    """

    def __init__(self, context: MonitorContext) -> None:
        self.context = context

    def collect(self) -> Iterator[Metric]:
        revision = telemetry_live_revision(self.context)
        if revision is not None:  # unknown is an absent series, never a placeholder label
            build = GaugeMetricFamily("lu_build_info", "The serving code's commit (service_code.commit_sha).",
                                      labels=["revision"])
            build.add_metric([revision], 1)
            yield build
        try:
            snapshot = telemetry_reader.public_snapshot(self.context.roots.batch_state_dir)
        except Exception as exc:  # an unreadable log never breaks the scrape
            logging.getLogger(__name__).warning("public telemetry not collected: %s", type(exc).__name__)
            return
        for name, value, help_text in (
            ("events_last_ts", snapshot.events_last_ts, "Unix time of the newest public telemetry event."),
            ("independent_settlement_last_ts", snapshot.independent_settlement_last_ts,
             "Unix time of the newest public settlement in the model-stats rows (independent of the event log)."),
        ):
            if value is not None:
                gauge = GaugeMetricFamily(f"lu_telemetry_public_{name}", help_text)
                gauge.add_metric([], value)
                yield gauge
        footprint = GaugeMetricFamily("lu_telemetry_public_footprint_bytes", "Bytes of the public event log.")
        footprint.add_metric([], snapshot.footprint_bytes)
        yield footprint
        if snapshot.emit_errors_total is not None:
            errors = CounterMetricFamily("lu_telemetry_public_emit_errors", "Public events lost to emitter errors.")
            errors.add_metric([], snapshot.emit_errors_total)
            yield errors
        if snapshot.dropped_events_total is not None:
            dropped = CounterMetricFamily("lu_telemetry_public_dropped_events", "Public events dropped, by reason.",
                                          labels=["reason"])
            for reason, count in snapshot.dropped_events_total.items():
                dropped.add_metric([reason], count)
            yield dropped


@dataclass(frozen=True, eq=False)
class _CollectedMetrics:
    families: tuple[Metric, ...]
    indexed: bool

    def collect(self) -> tuple[Metric, ...]:
        return self.families

    def describe(self) -> tuple[Metric, ...]:
        return self.families if self.indexed else ()


class _MetricsSnapshot(NamedTuple):
    public_body: bytes
    public_registry: CollectorRegistry
    local_body: bytes
    local_registry: CollectorRegistry


def _filter_prometheus_text(payload: bytes, names: Sequence[str]) -> bytes:
    """Keep only Prometheus exposition lines whose metric family matches ``names``."""
    allowed = set(names)
    kept: list[bytes] = []
    for line in payload.splitlines(keepends=True):
        if line.startswith((b"# HELP ", b"# TYPE ")):
            parts = line.split(b" ", 3)
            if len(parts) >= 3 and parts[2].decode("ascii", errors="ignore") in allowed:
                kept.append(line)
            continue
        if not line or line.startswith(b"#"):
            continue
        metric_token = line.split(b"{", 1)[0].split(b" ", 1)[0].decode("ascii", errors="ignore")
        if metric_token in allowed or any(
            metric_token.startswith(f"{name}_")
            and metric_token[len(name) + 1 :] in {"total", "bucket", "count", "sum", "created"}
            for name in allowed
        ):
            kept.append(line)
    return b"".join(kept)


class PrometheusMetricsMiddleware:
    """Record request totals, latency, and 5xx responses, and serve GET /metrics.

    The lifespan refreshes the Prometheus text 0.0.4 exposition off-loop in
    legacy mode. In snapshot mode, heavy collector families come from the
    read-only SQLite WAL snapshot store and are combined with live in-process
    HTTP and process metrics without running heavy collectors on the server.

    ``METRICS_PATH`` is the path the route inventory records with FastAPI's
    framework routes. Those paths are served and are outside the OpenAPI
    operation count.
    """

    METRICS_PATH = "/metrics"

    def __init__(self, context: MonitorContext, *, snapshot_mode: SnapshotMode = "legacy") -> None:
        self._context = context
        self._snapshot_mode = snapshot_mode
        self._requests = Counter(
            "monitor_http_requests_total",
            "HTTP requests handled by the Monitor API.",
            labelnames=("method", "route", "status"),
            registry=None,
        )
        self._errors = Counter(
            "monitor_http_responses_5xx_total",
            "HTTP responses whose status class is 5xx.",
            labelnames=("method", "route", "status"),
            registry=None,
        )
        self._latency = Histogram(
            "monitor_http_request_duration_seconds",
            "HTTP request latency in seconds.",
            labelnames=("method", "route", "status"),
            registry=None,
        )
        # Fleet hygiene rows of repositories not confirmed public go only to the direct loopback scrape.
        self._fleet_git = FleetGitCollector(context)
        self._local_fleet_git = FleetGitCollector(context, scope="all")
        # Preserve exposition order and which collectors the registry indexes for name[].
        self._collectors: tuple[tuple[Collector, bool], ...] = (
            (CommsCollector(context), False),
            (ModelStatsCollector(context), False),
            (PublicTelemetryCollector(context), False),
            (self._requests, True),
            (self._errors, True),
            (self._latency, True),
            (subscriptions.PoolPaceCollector(tasks=context.roots.batch_state_dir / "tasks"), False),
            (self._fleet_git, True),
        )
        if (goatcounter := GoatCounterCollector.from_env()) is not None:
            self._collectors += ((goatcounter, True),)
        self.snapshot = PeriodicSnapshot(self._collect_snapshot, _METRICS_REFRESH_S, dormant_wait_s=0)

    def _scrape_snapshot_mode(self, scope: Scope) -> Response:
        local = runtime_api.local_body_read_access_refusal(Request(scope)) is None
        live_reg = CollectorRegistry()
        for collector in (self._requests, self._errors, self._latency):
            live_reg.register(_CollectedMetrics(tuple(collector.collect()), True))
        if local:
            process_metrics = tuple(metric for metric in _PROCESS_COLLECTOR.collect() if metric.name in _PROCESS_METRICS)
            live_reg.register(_CollectedMetrics(process_metrics, True))
        query = scope.get("query_string", b"")
        names = parse_qs(query.decode("utf-8")).get("name[]") if query else None
        live_body = generate_latest(live_reg.restricted_registry(names) if names else live_reg)
        stored = get_snapshot_reader(self._context).read_snapshot(METRICS_LOCAL_KEY if local else METRICS_PUBLIC_KEY)
        now = time.time()
        if stored is not None and not local:
            stored_age = max(0.0, now - stored.collected_at)
            if not visibility_is_current(stored, stored_age, now=now):
                stored = None
        if stored is not None:
            stored_body = _filter_prometheus_text(stored.body, names) if names else stored.body
            # A stopped collector must not freeze the two age alerts at their last healthy values.
            elapsed = max(0.0, now - (stored.observed_at or stored.collected_at))
            stored_body = re.sub(
                rb"^(lu_(?:model_stats_snapshot|token_data)_age_seconds )([0-9]+(?:\.[0-9]+)?)$",
                lambda match: match[1] + f"{float(match[2]) + elapsed:.3f}".encode(),
                stored_body, flags=re.MULTILINE,
            )
            body = stored_body + live_body
            age_header = f"{max(0.0, now - stored.collected_at):.3f}"
        else:
            body = live_body
            age_header = "unknown"
        return Response(body, headers={
            "Content-Type": CONTENT_TYPE_PLAIN_0_0_4,
            "X-Snapshot-Age-S": age_header,
            "Cache-Control": "no-store",
        })

    def _collect_snapshot(self) -> _MetricsSnapshot:
        registry = CollectorRegistry()
        local_registry = CollectorRegistry()
        for collector, indexed in self._collectors:
            collected = _CollectedMetrics(tuple(collector.collect()), indexed)
            registry.register(collected)
            if collector is self._fleet_git:
                # The direct loopback scrape has every fleet repository, in the same families.
                collected = _CollectedMetrics(tuple(self._local_fleet_git.collect()), indexed)
            local_registry.register(collected)
        # Process totals can reflect work on private stores. Add them only to
        # the direct loopback scrape, using the same snapshot timestamp.
        process_metrics = tuple(metric for metric in _PROCESS_COLLECTOR.collect() if metric.name in _PROCESS_METRICS)
        local_registry.register(_CollectedMetrics(process_metrics, True))
        return _MetricsSnapshot(generate_latest(registry), registry, generate_latest(local_registry), local_registry)

    def _scrape(self, scope: Scope) -> Response:
        if self._snapshot_mode == "snapshot":
            return self._scrape_snapshot_mode(scope)
        try:
            snapshot, age = self.snapshot.read()
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        query = scope.get("query_string", b"")
        local = runtime_api.local_body_read_access_refusal(Request(scope)) is None
        registry, body = (snapshot.local_registry, snapshot.local_body) if local else (
            snapshot.public_registry, snapshot.public_body)
        if query and (names := parse_qs(query.decode("utf-8")).get("name[]")):
            body = generate_latest(registry.restricted_registry(names))
        return Response(body, headers={
            "Content-Type": CONTENT_TYPE_PLAIN_0_0_4,
            "X-Snapshot-Age-S": f"{age:.3f}",
            "Cache-Control": "no-store",
        })

    def wrap(self, app: ASGIApp) -> ASGIApp:
        return functools.partial(self._instrument, app)

    async def _instrument(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            if scope.get("method") == "GET" and scope.get("path") == self.METRICS_PATH:
                await self._scrape(scope)(scope, receive, send_wrapper)
            else:
                await app(scope, receive, send_wrapper)
        finally:
            self._record(scope, status_code, time.perf_counter() - started)

    def _record(self, scope: Scope, status_code: int, elapsed: float) -> None:
        method = scope.get("method")
        if method not in _HTTP_METHODS:
            method = "OTHER"
        status = _status_class(status_code)
        labels = {"method": method, "route": _route_template(scope), "status": status}
        self._requests.labels(**labels).inc()
        self._latency.labels(**labels).observe(max(elapsed, 0.0))
        if status == "5xx":
            self._errors.labels(**labels).inc()


class MonitorBrowserRequestMiddleware:
    """Check the listener, authority and browser headers before any Monitor HTTP route runs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            refusal = runtime_api.browser_request_access_refusal(Request(scope))
            if refusal is not None:
                await runtime_api.monitor_access_refusal_response(refusal)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# The largest body any Monitor route accepts is the project-state report, which
# has the same limit; every other body-bearing route takes a few KiB at most.
MAX_REQUEST_BODY_BYTES = 256 * 1024
_BODY_TOO_LARGE_DETAIL = "request body too large"


def _declared_body_length(scope: Scope) -> int | None:
    """The largest decimal ``Content-Length`` the request declares, or ``None``."""
    declared: int | None = None
    for name, value in scope.get("headers") or ():
        if name.lower() != b"content-length":
            continue
        text = value.decode("latin-1").strip()
        if text.isascii() and text.isdecimal():
            declared = max(declared or 0, int(text))
    return declared


class MonitorRequestBodyLimitMiddleware:
    """Refuse a request body over ``MAX_REQUEST_BODY_BYTES`` before any route parses it.

    A declared ``Content-Length`` over the limit is answered with 413 before the
    app runs, so no route sees the request. A body without a usable length (or
    one that runs past it) is counted as it streams, and the read that crosses
    the limit raises a 413 ``HTTPException`` instead of handing the bytes on.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.max_body_bytes
        declared = _declared_body_length(scope)
        if declared is not None and declared > limit:
            refusal = _error_envelope(
                "http_error", _BODY_TOO_LARGE_DETAIL, status_code=413, headers={"Cache-Control": "no-store"}
            )
            await refusal(scope, receive, send)
            return
        received = 0

        async def bounded_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(
                        status_code=413, detail=_BODY_TOO_LARGE_DETAIL, headers={"Cache-Control": "no-store"}
                    )
            return message

        await self.app(scope, bounded_receive, send)


class MonitorResponseHeadersMiddleware:
    """Refuse framing and type sniffing on every Monitor response, keeping any value a route set.

    A header the route already sent is left as it is; a route's own
    ``Content-Security-Policy`` (the artifacts sandbox) gets ``frame-ancestors``
    appended when it has none.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or ())
                present = {name.lower() for name, _value in headers}
                headers.extend(item for item in _DEFAULT_RESPONSE_HEADERS if item[0] not in present)
                if b"content-security-policy" in present:
                    headers = [
                        (name, value + b"; " + _FRAME_ANCESTORS)
                        if name.lower() == b"content-security-policy" and b"frame-ancestors" not in value.lower()
                        else (name, value)
                        for name, value in headers
                    ]
                else:
                    headers.append((b"content-security-policy", _FRAME_ANCESTORS))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(
    context: MonitorContext,
    *,
    lifespan: Any = None,
    product: ProductContribution | None = None,
    snapshot_mode: SnapshotMode | None = None,
    collector_mode: CollectorLaunchMode | None = None,
    disable_background_loops: bool = False,
) -> FastAPI:
    """Build a fresh Ops API app bound to one context.

    ``product`` is the product contribution; when omitted it is loaded through
    the configured product entry (``load_product``). Its routers are included
    ahead of the machinery routers and the core catch-all stays last.

    A supplied ``lifespan`` replaces the default, including metrics collection.
    """
    resolved_mode = resolve_snapshot_mode(context, explicit=snapshot_mode)
    resolved_collector = resolve_collector_launch_mode(resolved_mode, explicit=collector_mode)
    mark_context_snapshot_mode(context, resolved_mode)
    metrics = PrometheusMetricsMiddleware(context, snapshot_mode=resolved_mode)

    @asynccontextmanager
    async def lifespan_with_metrics(app: FastAPI):
        if resolved_mode == "snapshot" or disable_background_loops:
            async with _lifespan(app) as state:
                yield state
        else:
            async with _lifespan(app) as state, app.state.metrics_snapshot.lifespan():
                yield state

    product = load_product(context) if product is None else checked_product(product)
    app_version = _machinery_version() or "unversioned"
    factory_app = FastAPI(
        title="Ops API",
        version=app_version,
        description=(
            "Operator API (Ops API) for the Ukrainian curriculum pipeline. "
            f"Application version {app_version} (the installed lu-machinery release, also on GET /api/health and /api/config). "
            "Stream key remains `monitor`; historic Monitor docs paths are progressive rename. "
            f"Versioning layers: app {app_version} · URL namespaces `/api/*/v1/*` · "
            "payload `response_schema_version` / `schema_version` on contracts. "
            "Agent onboard: GET /api/rules, GET /api/orient?lean=true; every route by purpose: GET /api. "
            "Developer tools, not linked from Monitor pages: /docs (Swagger) and /redoc. "
            "Powers ops dashboards (root /), cold-start, state, comms, delegate, "
            "build events, and operational tooling."
        ),
        lifespan=lifespan_with_metrics if lifespan is None else lifespan,
    )
    factory_app.state.ctx = context
    factory_app.state.product = product
    factory_app.state.metrics_snapshot = metrics.snapshot
    factory_app.state.snapshot_mode = resolved_mode
    factory_app.state.collector_mode = resolved_collector
    factory_app.state.disable_background_loops = disable_background_loops
    factory_app.state.collector_subprocess = None
    install_providers(product)
    # Added first, so it runs innermost: in snapshot mode, read-only SQLite WAL
    # serving sits directly ahead of the router, inside every security/OPSEC/metrics layer.
    if resolved_mode == "snapshot":
        factory_app.add_middleware(
            SnapshotServeMiddleware,
            ctx=context,
            local_access_refusal=runtime_api.local_body_read_access_refusal,
            local_refusal_response=runtime_api.local_body_read_refusal_response,
            cap_lean_orient=_cap_lean_orient,
        )
    factory_app.add_middleware(MonitorRequestBodyLimitMiddleware)
    factory_app.middleware("http")(resilience_middleware)
    factory_app.middleware("http")(opsec_path_sanitizer_middleware)
    factory_app.add_middleware(metrics.wrap)
    # Metrics can answer directly, so the authority check must wrap it too.
    factory_app.add_middleware(MonitorBrowserRequestMiddleware)
    # Outermost, so refusals from the inner layers (body bound, browser guard,
    # saturation) carry the headers too.
    factory_app.add_middleware(MonitorResponseHeadersMiddleware)
    factory_app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    factory_app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    factory_app.add_exception_handler(Exception, global_exception_handler)

    # Product routers first, then the machinery routers in their established
    # order. The core router must remain last so its catch-all route keeps
    # today's matching precedence.
    for mount in product.routers:
        factory_app.include_router(mount.router, prefix=mount.prefix, tags=list(mount.tags) or None)
    factory_app.include_router(occupancy_router, prefix="/api/occupancy", tags=["occupancy"])
    factory_app.include_router(epics_router, prefix="/api/epics", tags=["epics"])
    factory_app.include_router(comms_router, prefix="/api/comms")
    factory_app.include_router(fleet_router, prefix="/api/fleet", tags=["fleet"])
    factory_app.include_router(project_state_router, prefix="/api/fleet", tags=["fleet"])
    factory_app.include_router(fleet_workers_router, prefix="/api/fleet", tags=["fleet"])
    factory_app.include_router(model_stats_router, prefix="/api/fleet/model-stats", tags=["fleet"])
    factory_app.include_router(session_streams_router, prefix="/api/session-streams", tags=["session-streams"])
    factory_app.include_router(credits_router, prefix="/api/credits", tags=["credits"])
    factory_app.include_router(cto_retros_router, prefix="/api/cto/retros", tags=["cto"])
    factory_app.include_router(ai_accounts_router, tags=["ai-accounts"])
    factory_app.include_router(provider_limits_router, tags=["provider-limits"])
    factory_app.include_router(cluster_router, prefix="/api/cluster", tags=["cluster"])
    factory_app.include_router(delegate_router, prefix="/api/delegate")
    factory_app.include_router(docs_router, prefix="/artifacts")
    factory_app.include_router(docs_router, prefix="/files")
    factory_app.include_router(milestones_router, prefix="/api/milestones", tags=["milestones"])
    factory_app.include_router(git_hygiene_router, prefix="/api/git", tags=["git"])
    factory_app.include_router(ops_router, prefix="/api/ops", tags=["ops"])
    factory_app.include_router(issues_router, prefix="/api/issues", tags=["issues"])
    factory_app.include_router(journal_router, prefix="/api/journal", tags=["journal"])
    factory_app.include_router(news_router, prefix="/api/news", tags=["news"])
    factory_app.include_router(releases_router)
    factory_app.include_router(owner_waits_router, prefix="/api/state/owner-waits/v1", tags=["state"])
    factory_app.include_router(owner_orders_router, prefix="/api/state/owner-orders/v1", tags=["state"])
    factory_app.include_router(page_life_router, prefix="/api/state", tags=["state"])
    factory_app.include_router(prompts_router, prefix="/api/state", tags=["state"])
    factory_app.include_router(seat_view_router, prefix="/api/state", tags=["state"])
    factory_app.include_router(knowledge_router, prefix="/api/knowledge", tags=["knowledge"])
    factory_app.include_router(rules_router, prefix="/api/rules", tags=["rules"])
    factory_app.include_router(runtime_router, prefix="/api/runtime")
    factory_app.include_router(session_router, prefix="/api/session", tags=["session"])
    factory_app.include_router(state_router, prefix="/api/state")
    factory_app.include_router(telemetry_router)
    factory_app.include_router(worktrees_router, prefix="/api/worktrees", tags=["worktrees"])
    factory_app.include_router(core_router)
    return factory_app


# Importing the factory (including in analytics holders) must not load a
# product. The ASGI server requests main:app at startup, before serving.
app: FastAPI


def __getattr__(name: str) -> Any:
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    application = create_app(production_context())
    globals()["app"] = application
    return application
