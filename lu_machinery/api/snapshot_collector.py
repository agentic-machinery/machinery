"""Out-of-process Monitor snapshot collector and embedded child supervisor.

Runs the real Monitor route handlers inside an isolated collector process (with
its own GIL and heap), writing pre-rendered response bytes, ETags and true
observation timestamps to the single SQLite WAL snapshot store
(:mod:`lu_machinery.api.snapshot_store`).

Run standalone (for an external systemd service or one-shot verification)::

    .venv/bin/python -m lu_machinery.api.snapshot_collector
    .venv/bin/python -m lu_machinery.api.snapshot_collector --once

Or launched automatically by ``lu_machinery.api.main`` when
``LU_MONITOR_SNAPSHOT_MODE=snapshot`` and
``LU_MONITOR_SNAPSHOT_COLLECTOR=embedded``.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import fcntl
import gc
import logging
import math
import multiprocessing
import os
import resource
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager, closing, nullcontext, suppress
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from dataclasses import fields as dataclass_fields
from datetime import UTC
from functools import partial
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, cast

import psutil
from fastapi import Response
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_PLAIN_0_0_4
from starlette.types import ASGIApp, Message

from lu_machinery.agent_identity import normalize_seat
from lu_machinery.api import (
    ai_accounts,
    codexbar_usage,
    comms_router,
    delegate_router,
    fleet_workers_router,
    git_hygiene_router,
    journal_router,
    lesson_acceptance,
    milestones_router,
    model_stats_router,
    model_stats_rows,
    ops_router,
    owner_orders_router,
    planning,
    pool_burn_attribution,
    project_status,
    provider_limits,
    runtime_router,
    state_router,
    subscriptions,
    telemetry_router,
)
from lu_machinery.api.comms_prometheus import CommsCollector
from lu_machinery.api.git_prometheus import FleetGitCollector
from lu_machinery.api.goatcounter_prometheus import GoatCounterCollector
from lu_machinery.api.monitor_context import MonitorContext, MonitorRoots, MonitorStores, production_context
from lu_machinery.api.product_contribution import EMPTY, ProductEntryError
from lu_machinery.api.project_state_store import StoredReport
from lu_machinery.api.snapshot_store import (
    METRICS_LOCAL_KEY,
    METRICS_PUBLIC_KEY,
    METRICS_SNAPSHOT_STALE_AFTER_S,
    SNAPSHOT_COLLECTOR_ENV,
    SNAPSHOT_DB_ENV,
    SNAPSHOT_MODE_ENV,
    SNAPSHOT_SCHEMA_VERSION,
    SNAPSHOT_SPECS,
    SNAPSHOT_SPECS_BY_KEY,
    PageBatch,
    SnapshotSpec,
    SnapshotStoreReader,
    SnapshotStoreWriteError,
    SnapshotStoreWriter,
    VisibilityProof,
    _ensure_real_dir,
    collect_page_batch,
    demand_path,
    load_pushed_reports,
    parse_observed_at_epoch,
    registry_public_pairs,
    snapshot_db_path,
    visibility_epoch_is_current,
)
from lu_machinery.api.state_helpers import (
    cache_get_or_compute,
    cache_get_stored,
    cache_set,
    ctx_cache_scope,
    ctx_scoped_ttl_key,
    reports_failure,
)
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.task_store_paths import (
    CollectorTaskBatch,
    CollectorTaskIndex,
    _Directory,
    collector_task_batch,
)
from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher.queue import OWNER_PRIORITY
from lu_machinery.dispatcher.store import HANDOFF_RECEIPT_KEY
from lu_machinery.fleet import prepaid_status
from lu_machinery.orchestration import dispatch_admission
from lu_machinery.orchestration.dispatch_admission import NEVER_STARTED_LAUNCH_FIELDS, ORCHESTRATOR_KEY
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos
from lu_machinery.orchestration.task_record_store import REVIEW_TASK_FLAG_FIELDS
from lu_machinery.telemetry import emit as telemetry_emit
from lu_machinery.telemetry import reader as telemetry_reader

logger = logging.getLogger(__name__)

_SCHEDULE: Mapping[str, Any] = load_config_data("monitor_schedule.yaml")
_COLLECTOR: Mapping[str, Any] = _SCHEDULE["collector"]
_DEFAULT_CONCURRENCY: int = _COLLECTOR["concurrency"]
_HEARTBEAT_INTERVAL_S = float(_COLLECTOR["heartbeat_interval_s"])
_METRICS_INTERVAL_S = float(_SCHEDULE["metrics"]["interval_s"])
_METRICS_TIMEOUT_S = float(_SCHEDULE["metrics"]["timeout_s"])
_HOST_LOAD_INTERVAL_S = float(_SCHEDULE["host_load"]["interval_s"])
_HOST_LOAD_TIMEOUT_S = float(_SCHEDULE["host_load"]["timeout_s"])
_REPO_LEFTOVERS_INTERVAL_S = git_hygiene_router.LEFTOVERS_TTL_S / 2.0
_REPO_LEFTOVERS_TIMEOUT_S = float(_SCHEDULE["repo_leftovers"]["timeout_s"])
_MILESTONES_HISTORY_TIMEOUT_S = milestones_router.HISTORY_REPOSITORY_TIMEOUT_SECONDS * 2.0
_STALE_HEARTBEAT_S = float(_COLLECTOR["heartbeat_stale_after_s"])
_CHILD_POLL_S = float(_COLLECTOR["child_poll_s"])
_CHECKPOINT_EVERY_CYCLES = 10

# Trusted reads of the four owner pages and their shared navigation. The route-contract
# test derives this set from their URLs so the collector need not parse JavaScript at startup.
OWNER_PAGE_READS = frozenset({
    "monitor:brief:v1", "journal:monitor:24h:100", "ops:alerts", "ops:disk", "ops:tool-readiness",
    "state:pace:v1", "ai-accounts:v1", "owner-waits:monitor",
    "fleet:seats", "fleet:workers", "fleet:acp:conversations", "comms:metrics", "delegate:active", "delegate:recent",
    "coordinators:trusted", "coordinators:details:trusted", "git:pull-requests",
    "milestones:monitor", "git:pull-requests:monitor", "model-stats:planning:monitor",
    "routing-budget:dispatch:subs", "runtime:logins", "provider-limits:v1",
})

# These projections can return HTTP 200 with gaps if their process-local caches
# are still empty. Wait only for producers whose first attempt is pending.
_STARTUP_INPUTS = {
    "state:pace:v1": ("delegate:active", "routing-budget:dispatch:subs"),
    "git:pull-requests": ("delegate:active",),
    "git:pull-requests:monitor": ("delegate:active",),
    "model-stats:planning": ("delegate:active",),
    "model-stats:planning:monitor": ("delegate:active",),
    "milestones:monitor": ("milestones:default", "model-stats:planning:monitor", "delegate:active"),
    "owner-orders:default": ("model-stats:planning:monitor",),
    "owner-orders:monitor": ("model-stats:planning:monitor",),
    "orient:steering": ("telemetry:errors:6h:public",),
}

_EMBEDDED_BACKOFF_S: tuple[float, ...] = tuple(map(float, _COLLECTOR["restart_backoff_s"]))
_RETRY_BACKOFF_S: tuple[float, ...] = _EMBEDDED_BACKOFF_S

SNAPSHOT_COLLECTOR_CORE_BUDGET_ENV = "LU_SNAPSHOT_COLLECTOR_CORE_BUDGET_PER_HOUR"
SNAPSHOT_COLLECTOR_CORE_FLOOR_ENV = "LU_SNAPSHOT_COLLECTOR_CORE_HEADROOM_FLOOR"
DEFAULT_SNAPSHOT_COLLECTOR_CORE_BUDGET_PER_HOUR: int = _COLLECTOR["core_sends_per_hour"]
DEFAULT_SNAPSHOT_COLLECTOR_CORE_HEADROOM_FLOOR = github_client.DEFAULT_BACKGROUND_CORE_FLOOR
SNAPSHOT_COLLECTOR_CORE_WINDOW_S = github_client.DEFAULT_CALLER_WINDOW_SECONDS


class _BackgroundBudget(github_client.CallerBudget):
    """Limit ordinary sends within the collector's total, including concurrent sends.

    Page one uses the total directly. Both paths must reserve against the same
    headroom and in-flight count, even when the background ceiling is full.
    """

    def __init__(self, total: github_client.CallerBudget, limit: int) -> None:
        super().__init__(max_core_calls=limit, window_seconds=total.window_seconds,
                         core_headroom_floor=total.core_headroom_floor, name=total.name)
        self.total = total

    def peek_refusal(self, now: float, *, observed_core: tuple[int, int] | None = None) -> tuple[str, int] | None:
        return self.total.peek_refusal(now, observed_core=observed_core) or super().peek_refusal(now)

    def reserve(
        self, now: float, *, observed_core: tuple[int, int] | None = None,
    ) -> tuple[bool, tuple[str, int] | None]:
        admitted, refusal = super().reserve(now)
        if not admitted:
            return admitted, refusal
        admitted, refusal = self.total.reserve(now, observed_core=observed_core)
        if not admitted:
            super().release(now, charged=False)
            self.note_refusal()
        return admitted, refusal

    def release(
        self, now: float, *, charged: bool, observed_core: tuple[int, int] | None = None,
        prior_core: tuple[int, int] | None = None,
    ) -> None:
        self.total.release(now, charged=charged, observed_core=observed_core, prior_core=prior_core)
        super().release(now, charged=charged)


def _parse_non_negative_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"invalid {name}: {raw!r}; expected non-negative integer") from exc
    if value < 0:
        raise ValueError(f"invalid {name}: {raw!r}; expected non-negative integer")
    return value


def build_snapshot_collector_budget(
    *,
    core_budget_per_hour: int | None = None,
    core_headroom_floor: int | None = None,
    window_seconds: float = SNAPSHOT_COLLECTOR_CORE_WINDOW_S,
) -> github_client.CallerBudget:
    """Build the per-caller REST ``core`` budget and headroom floor for :class:`SnapshotCollector`."""
    budget_cap = (
        _parse_non_negative_int_env(SNAPSHOT_COLLECTOR_CORE_BUDGET_ENV, DEFAULT_SNAPSHOT_COLLECTOR_CORE_BUDGET_PER_HOUR)
        if core_budget_per_hour is None
        else core_budget_per_hour
    )
    floor = (
        _parse_non_negative_int_env(SNAPSHOT_COLLECTOR_CORE_FLOOR_ENV, DEFAULT_SNAPSHOT_COLLECTOR_CORE_HEADROOM_FLOOR)
        if core_headroom_floor is None
        else core_headroom_floor
    )
    return github_client.CallerBudget(
        max_core_calls=budget_cap,
        window_seconds=window_seconds,
        core_headroom_floor=floor,
        name="snapshot_collector",
    )

# Only fields used by worker and Git summaries, lane health, routing, prepaid
# meters and the coordinator shift report survive the parse. In particular
# options can contain a whole command, and neither its text nor its other
# arguments belong in the index.
_TASK_FIELDS = (
    "schema_version", "task_id", "agent", "model", "effort", "status", "pid", "requested_at", "started_at",
    "finished_at", "no_deliverable_reason", "kill_reason", "timeout_code",
    "duration_s", "returncode", "run_nonce", "cli_version", "substitution", "requested_selector",
    "observed_model", "observed_model_source", "observed_model_provenance", "identity_state", "model_identity",
    "head_sha", "remote_head_sha", "push_state", "commits_ahead", "worktree_dirty_on_exit", "delivery_pr", "change_audit_alert",
    "delivery_prs", "delivery_merge_sha", "delivery_merged_at", "delivery_pr_merged_at",
    "worktree_branch", "publish_branch", "worktree_path",
    "repo", "repository", "repository_id", "ticket", "ticket_source_private", "data_class", "mode", "provider",
    "claude_account", "codex_account", "agy_account", "claude_account_source", "parent_task_id", "prompt_sha256",
    "parent_run_nonce", "parent_stream", "initiator", "owner", "deputy", "provider_session_id",
    "research_role", "requested_task_id", "never_started_reason", "admission_class", "refusal_reason", "provider_terminal_failure",
    "provider_terminal_status", "provider_terminal_error_code", "provider_terminal_error", "error", "stderr_excerpt",
    "resolved_model", "resolved_model_known", "review_language_lane", "language_lane", "research_task_family",
    "task_family", *REVIEW_TASK_FLAG_FIELDS,
    "page", "running_at", "admitted_at", "result_sha256", "review_profile", "pr", "prs", "opened_prs",
)
_LIVE_FIELDS = (
    "owned_paths", "owned_path_grants", "server", "placement", "harness", "epic", "admission_hold",
    "worktree_prep", "process_start", "worker_identity", "hard_timeout",
)
_NESTED_FIELDS = {
    "options": ("repo", "repository", "repository_id", "data_class", "review_profile"),
    "pr_scope": ("paths", "number"),
    "dor_preflight": ("issues", "issue_repositories"),
    "account_choice": ("source", "default_source"),
    "admission": (
        "admitted", "forced", "meter", "meter_defer", "limits_hit", "load_defer", "load_per_cpu", "proc_available",
    ),
    HANDOFF_RECEIPT_KEY: ("outcome",),
}


type _CreditPools = Mapping[str, Mapping[str, frozenset[str]]]


def _project_task(
    record: dict[str, Any], *, accounts: _CreditPools = prepaid_status.CREDIT_POOL_ACCOUNTS,
) -> dict[str, Any]:
    result = {key: record[key] for key in _TASK_FIELDS if key in record}
    if record.get("priority") == OWNER_PRIORITY:
        result["priority"] = OWNER_PRIORITY
    if record.get("never_started_reason") is not None:
        # Refusal classification distinguishes a supervisor launch from a
        # pre-launch refusal even when no worker PID was ever recorded.
        result.update((key, record[key]) for key in NEVER_STARTED_LAUNCH_FIELDS if key in record)
    if record.get("status") in ("running", "spawning"):
        result.update((key, record[key]) for key in _LIVE_FIELDS if key in record)
    for key, fields in _NESTED_FIELDS.items():
        value = record.get(key)
        if isinstance(value, dict):
            result[key] = {field: value[field] for field in fields if field in value}
    # Page history also links settled tasks by path. Retain the paths, never
    # the grant deliberation or the location of a prompt on the host.
    if "owned_paths" in record:
        result["owned_paths"] = record["owned_paths"]
    grants = record.get("owned_path_grants")
    if isinstance(grants, list) and "owned_path_grants" not in result:
        result["owned_path_grants"] = [{"owned_paths": g.get("owned_paths")} for g in grants if isinstance(g, dict)]
    options = record.get("options")
    if isinstance(options, dict) and isinstance(prompt := options.get("prompt_file"), str):
        result["options"]["prompt_file"] = Path(prompt).name
    if ORCHESTRATOR_KEY in record:
        orch = record[ORCHESTRATOR_KEY]
        result[ORCHESTRATOR_KEY] = {"stream": orch.get("stream")} if isinstance(orch, dict) else None
        # The coordinator shift report reads these from the inventory; no reader needs them for a worker.
        for key in ("worker_cpu_usage_usec", "worker_memory_peak_bytes"):
            if key in record:
                result[key] = record[key]
    agent = record.get("agent")
    if agent == "opencode" and record.get("status") == "crashed" and dispatch_admission.is_unspawned_terminal_record(record):
        result["returncode_reason"] = record["returncode_reason"]
    pools = accounts.get(agent, {}) if isinstance(agent, str) else {}
    account = record.get(f"{agent}_account") if pools else None
    # A coordinator shift reports its own tokens, so an orchestrator turn keeps its usage. So do the runs that share
    # the Grok account with its bot (``subscriptions.grok_shared_use``).
    if (normalize_seat(str(agent)) in ("opencode", "grok", "cursor") or record.get("provider_terminal_error_code") or ORCHESTRATOR_KEY in record
            or (isinstance(account, str) and any(account in labels for labels in pools.values()))):
        for key in ("usage", "step_usage"):
            if key in record:
                result[key] = record[key]
    return result


class _SnapshotTaskIndex(CollectorTaskIndex):
    """Pin one credit-pool reading for the hot and archived records of each inventory."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, _project_task)
        self._accounts: _CreditPools | None = None

    def _scan(self, directory: Path, fd: int, names: list[tuple[str, int]]) -> _Directory:
        # refresh holds the inventory lock and scans the hot root first, even when empty.
        # Only a membership change affects which usage fields survive projection.
        if directory == self.root:
            accounts = prepaid_status.load_model_prices().credit_pool_accounts
            if accounts != self._accounts:
                self._previous = {}
                self._accounts = accounts
                self._project = partial(_project_task, accounts=accounts)
        return super()._scan(directory, fd, names)


def _trim_heap() -> None:
    """Return idle arenas after a wave where glibc supports it."""
    if sys.platform == "linux":
        with suppress(OSError, AttributeError):
            ctypes.CDLL("libc.so.6").malloc_trim(0)


def _peak_rss_bytes(status: Path = Path("/proc/self/status")) -> int:
    """This process's own peak resident set.

    A spawned child inherits ``ru_maxrss`` from the process that forked it, so a child
    smaller than its parent would report the parent's peak. ``VmHWM`` restarts at exec.
    """
    try:
        for line in status.read_text(encoding="ascii", errors="replace").splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1024 if sys.platform == "linux" else 1)


class VisibilityUnconfirmed(RuntimeError):
    """No complete, stable visibility decision for this build."""


class _BudgetYielded(RuntimeError):
    """A mid-refresh GitHub caller budget refusal aborted cache replacement to preserve last-good data."""


def _capture_visibility(ctx: MonitorContext) -> VisibilityProof | None:
    """Bind the active registry to one complete GitHub reading, never just its timestamp."""
    registry = registry_public_pairs()
    stored = cache_get_stored(git_hygiene_router._pull_requests_cache_key(ctx))
    if registry is None or stored is None:
        return None
    payload, cache_age = stored
    if not isinstance(payload, dict):
        return None
    now = time.time()
    observed = parse_observed_at_epoch({"observed_at": payload.get("observed_at")})
    if (observed is None or not visibility_epoch_is_current(observed, now)
            or not visibility_epoch_is_current(now - cache_age, now)):
        return None
    rows = payload.get("repositories")
    if payload.get("status") != "ok" or not isinstance(rows, list):
        return None
    expected = dict(registry)
    confirmed = set()
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(key := row.get("key"), str) or key in seen:
            return None
        seen.add(key)
        if key not in expected:
            continue
        slug = row.get("repository")
        if (row.get("status") != "ok" or not isinstance(row.get("private"), bool)
                or not isinstance(slug, str) or not slug.isascii() or slug.lower() != expected[key]):
            return None
        if row["private"] is False:
            confirmed.add((key, expected[key]))
    if not seen.issuperset(expected):
        return None
    return VisibilityProof(registry, frozenset(confirmed), min(now - cache_age, observed))


async def invoke_asgi_get(
    app: ASGIApp,
    target: str,
    *,
    trusted: bool = True,
    timeout_s: float | None = None,
    seat_ended: list[dict[str, Any]] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Execute one GET request directly against an ASGI app without network I/O."""
    path, _, query = target.partition("?")
    client = ("127.0.0.1", 50000) if trusted else ("198.51.100.1", 50000)
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:8765"),
            (b"accept", b"application/json"),
            (b"x-lu-probe", b"verify"),
        ],
        "client": client,
        "server": ("127.0.0.1", 8765),
    }
    if timeout_s is not None:
        scope["snapshot_timeout_s"] = timeout_s
    if seat_ended is not None:
        scope["seat_ended"] = seat_ended
    status_code = 500
    raw_headers: list[tuple[bytes, bytes]] = []
    chunks: list[bytes] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        nonlocal status_code, raw_headers
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            raw_headers = list(message.get("headers") or ())
        elif message["type"] == "http.response.body":
            body = message.get("body")
            if body:
                chunks.append(bytes(body))

    await app(scope, receive, send)
    headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in raw_headers}
    return status_code, headers, b"".join(chunks)


def _header_ci(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _is_response_unavailable(status_code: int, headers: dict[str, str], body: bytes) -> tuple[bool, Any]:
    """Return ``(unavailable, parsed_json_or_none)``."""
    parsed: Any = None
    content_type = (_header_ci(headers, "content-type") or "").lower()
    if "json" in content_type and body:
        try:
            parsed = json_depth.loads(body, max_depth=512)
        except (ValueError, RecursionError):
            return True, None
    if status_code >= 500 or status_code == 403:
        return True, parsed
    state = (_header_ci(headers, "x-snapshot-state") or "").lower()
    if state == "unavailable":
        return True, parsed
    if isinstance(parsed, dict) and reports_failure(parsed):
        return True, parsed
    if isinstance(parsed, dict) and parsed.get("status") in {"unavailable", "pending"}:
        return True, parsed
    if isinstance(parsed, dict) and parsed.get("availability") in {"unknown", "unavailable"}:
        return True, parsed
    return False, parsed


class PoolBurnCollector:
    """Each pool's burn from the routing budget this process last built (#2955).

    The per-task series name private tasks, so only the direct loopback scrape gets them (``scope="all"``).
    """

    def __init__(self, ctx: MonitorContext, *, scope: str = "public") -> None:
        self._ctx, self._tasks = ctx, scope == "all"

    def collect(self) -> Any:
        yield from pool_burn_attribution.metric_families(state_router.stored_pool_burn(self._ctx), tasks=self._tasks)


def _collect_prometheus_metrics(ctx: MonitorContext) -> tuple[bytes, bytes]:
    """Run the heavy Prometheus collectors once and return ``(public_body, local_body)``."""
    from lu_machinery.api.main import (  # noqa: PLC0415  # break main <-> collector cycle
        PublicTelemetryCollector,
        _CollectedMetrics,
    )

    fleet_git = FleetGitCollector(ctx)
    pool_burn = PoolBurnCollector(ctx)
    # Collectors with a second, unredacted view for the direct loopback scrape.
    local_views: dict[Any, Any] = {
        fleet_git: FleetGitCollector(ctx, scope="all"), pool_burn: PoolBurnCollector(ctx, scope="all"),
    }
    collectors: list[tuple[Any, bool]] = [
        (model_stats_router.ModelStatsCollector(ctx), False),
        (CommsCollector(ctx), False),
        (PublicTelemetryCollector(ctx), False),
        (subscriptions.PoolPaceCollector(tasks=ctx.roots.batch_state_dir / "tasks"), False),
        (pool_burn, False),
        (fleet_git, True),
    ]
    if (goatcounter := GoatCounterCollector.from_env()) is not None:
        collectors.append((goatcounter, True))

    public_reg = CollectorRegistry()
    local_reg = CollectorRegistry()
    for collector, indexed in collectors:
        collected = _CollectedMetrics(tuple(collector.collect()), indexed)
        public_reg.register(collected)
        if collector in local_views:
            collected = _CollectedMetrics(tuple(local_views[collector].collect()), indexed)
        local_reg.register(collected)
    return generate_latest(public_reg), generate_latest(local_reg)


def _event_window(key: str) -> bool:
    return key.startswith(("telemetry:errors:", "telemetry:tasks:", "telemetry:capacity:", "telemetry:process-report:"))


def _model_window(key: str) -> bool:
    return key.startswith("model-stats:") and not key.startswith("model-stats:planning")


def _is_analytics(key: str) -> bool:
    return _event_window(key) or _model_window(key)


# The metrics and planning collectors read summaries even when nobody reads a dashboard.
# Put those reads on the same clock, without manufacturing an HTTP request for a page.
_SUMMARIES = {
    key: SnapshotSpec(key, "", model_stats_router.REFRESH_SECONDS, model_stats_router.FRESHNESS_BOUND_SECONDS,
                      90.0, wave=wave, visibility_gated=wave == 3)
    for key, wave in (("model-stats:metrics:public", 3), ("model-stats:allowance", 2))
}


@dataclass(frozen=True)
class _AnalyticsBatch:
    roots: dict[str, Any]
    fixture_root: Path | None
    database: Path
    keys: tuple[str, ...]
    proof: VisibilityProof | None
    readings: telemetry_router.MonitorReadings | None
    landed_sizes: dict[str, str] = dataclass_field(default_factory=dict)  # what earlier children of this scope measured
    row_index: model_stats_rows.CollectorRowIndex = dataclass_field(default_factory=model_stats_rows.CollectorRowIndex)

    def check(self, reader: SnapshotStoreReader) -> None:
        for key in self.keys:
            spec = _SUMMARIES.get(key) or SNAPSHOT_SPECS_BY_KEY[key]
            if not (_event_window(key) or _model_window(key)) or spec.visibility_gated != (self.proof is not None):
                raise VisibilityUnconfirmed
        if self.proof is not None and (not visibility_epoch_is_current(self.proof.observed_at, time.time())
                                       or not self.proof.matches(reader.current_visibility())):
            raise VisibilityUnconfirmed


async def _render_analytics(batch: _AnalyticsBatch, output: Connection) -> None:
    """In its own process, without a writer. Stream one response at a time."""
    from lu_machinery.api.main import create_app  # noqa: PLC0415  # break main <-> collector cycle

    reader = SnapshotStoreReader(batch.database)
    ctx = MonitorContext(MonitorRoots(**batch.roots), MonitorStores(), root=batch.fixture_root).with_roots()
    proof = batch.proof
    try:
        batch.check(reader)
        ctx.runtime.get_or_create_derived("telemetry-wave-inputs", lambda: batch.readings)
        # Only machinery routes answer analytics. A checkout update cannot invalidate this batch.
        app = create_app(ctx, product=EMPTY, snapshot_mode="legacy", collector_mode="off", disable_background_loops=True)

        async def render(key: str, observed: float) -> None:
            spec = SNAPSHOT_SPECS_BY_KEY[key]
            try:
                batch.check(reader)
                response = await asyncio.wait_for(
                    invoke_asgi_get(app, spec.request_target, trusted=proof is None, timeout_s=spec.timeout_s),
                    spec.timeout_s,
                )
                output.send((key, observed, response))
            except Exception as exc:
                output.send((key, observed, type(exc).__name__))

        events = [key for key in batch.keys if _event_window(key)]
        models = [key for key in batch.keys if _model_window(key)]
        if events:
            wave = telemetry_router.reuse_public_wave_reads(proof) if proof else telemetry_router.reuse_wave_reads()
            with wave:
                started = time.time()
                prep = "prep:process-report:public" if proof else "prep:process-report"
                report = "telemetry:process-report:public" if proof else "telemetry:process-report:trusted"
                try:
                    prepare = (partial(telemetry_router.prepare_public_report, ctx) if proof
                               else telemetry_router._process_report_snapshot(ctx).refresh)
                    if report in events:
                        await asyncio.wait_for(asyncio.to_thread(prepare), SNAPSHOT_SPECS_BY_KEY[report].timeout_s)
                        output.send((prep, started, None))
                except Exception as exc:
                    output.send((prep, started, type(exc).__name__))
                    for key in events:
                        if key.startswith("telemetry:process-report:"):
                            output.send((key, started, type(exc).__name__))
                    events = [key for key in events if not key.startswith("telemetry:process-report:")]
                if proof:
                    batch.check(reader)
                    output.send(("prep:public-failures", started, telemetry_router._public_failures(ctx)))
                for key in sorted(events, key=lambda k: not k.startswith("telemetry:process-report:")):
                    await render(key, started)

        if models:
            batch.check(reader)
            started = time.time()
            prep = "prep:model-stats:public" if proof else "prep:model-stats"
            model_stats_router.landed_size_by_sha.update(batch.landed_sizes)
            with telemetry_reader.public_visibility(proof.confirmed) if proof else nullcontext():
                try:
                    compute = partial(model_stats_router.collect, ctx.roots.batch_state_dir, ctx.roots.live_repo_root,
                                      public_only=proof is not None, summary_only=all(k in _SUMMARIES for k in models))
                    stats = await asyncio.wait_for(asyncio.to_thread(compute), 90.0)
                    cache_key = (model_stats_router.confirmed_cache_key(ctx, proof.confirmed) if proof
                                 else model_stats_router._cache_key(ctx))
                    if any(k not in _SUMMARIES for k in models):
                        cache_set(cache_key, stats)
                    field = "metrics" if proof else "worker_allowance"
                    output.send((prep, started, {field: stats[field]}))
                    output.send(("landed-sizes", started, model_stats_router.landed_size_by_sha))
                except Exception as exc:
                    output.send((prep, started, type(exc).__name__))
                    for key in models:
                        output.send((key, started, type(exc).__name__))
                    return
                for key in models:
                    if key not in _SUMMARIES:
                        await render(key, started)
    finally:
        reader.close()
        await ctx.runtime.close_resources()


def _analytics_child(batch: _AnalyticsBatch, index: _SnapshotTaskIndex, output: Connection, spent: float = 0.0) -> None:
    """Answer one batch. ``spent`` is the processor time its holder used for it."""
    try:
        previous = batch.row_index.prefix
        with CollectorTaskBatch(index).use(), batch.row_index.use():
            asyncio.run(_render_analytics(batch, output))
        if batch.row_index.prefix is not previous:
            output.send(("row-index", 0.0, batch.row_index))
    except Exception as exc:
        last = traceback.extract_tb(exc.__traceback__)[-1]
        where = last.name
        if isinstance(exc, ProductEntryError) and (entry := exc.log_entry):
            where = f"{where} {entry}"
        output.send(("failed", where, type(exc).__name__))
        return
    usage = resource.getrusage(resource.RUSAGE_SELF)
    jobs = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = spent + usage.ru_utime + usage.ru_stime + jobs.ru_utime + jobs.ru_stime
    output.send(("finished", os.getpid(), (cpu, _peak_rss_bytes())))


def _read_ahead(batch: _AnalyticsBatch, index: _SnapshotTaskIndex) -> None:
    """Bring the readings that every round needs up to date. A public holder never reads a task or a private event."""
    if batch.keys and all(key in _SUMMARIES for key in batch.keys):
        return
    state = batch.roots["batch_state_dir"]
    if batch.proof is None:
        index.refresh()
    for scope in telemetry_emit.SCOPES if batch.proof is None else (telemetry_emit.PUBLIC,):
        deque(telemetry_reader.events(state, scope, trusted=True), maxlen=0)


def _end_with_parent(parent: int | None) -> None:
    """Let Linux kill this process when its parent dies, even while it hangs in native code."""
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    if os.getppid() != parent:  # it died before the request
        os._exit(1)


def _serve_batches(output: Connection) -> None:
    """Hold one audience's task inventory and decoded events, and fork a short-lived process for each batch.

    The fork starts with these readings and checks every file again itself, so an answer is as fresh as one from a
    cold start. All other memory and every other cache ends with the fork. This process runs no threads.
    """
    os.setpgid(0, 0)  # the collector stops a hung round together with its holder
    collector = multiprocessing.parent_process()
    _end_with_parent(collector.pid if collector else None)
    holder = os.getpid()
    from lu_machinery.api import main  # noqa: F401, PLC0415  # break main <-> collector cycle; forks inherit it

    accounted = 0.0
    with output:
        index: _SnapshotTaskIndex | None = None
        while True:
            try:
                batch: _AnalyticsBatch = output.recv()
            except EOFError:
                return
            index = index or _SnapshotTaskIndex(batch.roots["batch_state_dir"] / "tasks")
            with suppress(Exception):  # the round reads the same files and reports what is wrong
                _read_ahead(batch, index)
            _trim_heap()
            used = time.process_time()
            gc.freeze()  # a collection in the fork would otherwise copy every page of the readings
            pid = os.fork()
            if pid == 0:
                status = 1
                try:
                    _end_with_parent(holder)
                    _analytics_child(batch, index, output, used - accounted)
                    status = 0
                finally:
                    os._exit(status)
            accounted = used
            gc.unfreeze()
            if os.waitpid(pid, 0)[1] != 0:
                return  # it died without a word: the closed pipe tells the collector


@dataclass(frozen=True)
class _StoredPages:
    """What the store holds now, for the process that has no store: the source of its page list."""

    source: bytes | None

    def unchanged_pages(self, source: bytes) -> bytes | None:
        return b"" if source == self.source else None  # the collector has the index itself


_ROUND_FAULTS = (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError,
                 sqlite3.Error, subprocess.SubprocessError)


def _serve_pages(output: Connection) -> None:
    """Collect the page list whenever the collector asks, and keep everything that did not change since the last time.

    A round is several seconds of pure Python. In the collector it shares one interpreter with every other job, so
    each of them takes twice as long.
    """
    os.setpgid(0, 0)  # the collector stops a hung git command together with this process
    collector = multiprocessing.parent_process()
    _end_with_parent(collector.pid if collector else None)
    with output, suppress(EOFError):
        roots, fixture_root = output.recv()
        ctx = MonitorContext(MonitorRoots(**roots), MonitorStores(), root=fixture_root).with_roots()
        index = _SnapshotTaskIndex(ctx.roots.batch_state_dir / "tasks")
        with suppress(Exception):  # the round reads the same files and reports what is wrong
            index.refresh()
        output.send("ready")
        while True:
            stored: bytes | None = output.recv()
            answer: PageBatch | str
            try:
                with CollectorTaskBatch(index).use():
                    answer = collect_page_batch(ctx, _StoredPages(stored))
            except _ROUND_FAULTS as exc:  # any other error ends this process, and the next round starts another
                answer = f"{type(exc).__name__} in {traceback.extract_tb(exc.__traceback__)[-1].name}"
            output.send(answer)
            del answer
            # What a round leaves is what the next one uses again. The garbage collector need not walk it each time.
            gc.unfreeze()
            gc.collect()
            gc.freeze()
            _trim_heap()


_EVENT_BATCH_SECONDS = float(_COLLECTOR["event_batch_timeout_s"])
_MODEL_BATCH_SECONDS = float(_COLLECTOR["model_batch_timeout_s"])
_PAGE_START = "prep:state:pages"
# The jobs whose finished answer is stored even after their limit: thrown away, a job that is always a little late
# would never refresh its page.
_KEPT_WHEN_LATE = ("state:pages:v1", "delegate:active", "fleet:workers", "coordinators:")
_PAGE_ANSWER_SECONDS = 10 * SNAPSHOT_SPECS_BY_KEY["state:pages:v1"].timeout_s  # not-a-parameter: ends only a hung process


@dataclass(frozen=True)
class _AnalyticsHolder:
    child: multiprocessing.process.BaseProcess
    pipe: Connection

    @classmethod
    def start(cls, serve: Callable[[Connection], None] | None = None, name: str = "monitor-analytics") -> _AnalyticsHolder:
        spawn = multiprocessing.get_context("spawn")
        pipe, far = spawn.Pipe()
        with far:
            child = spawn.Process(target=serve or _serve_batches, args=(far,), name=name, daemon=True)
            child.start()
        return cls(child, pipe)

    def stop(self) -> None:
        if self.child.exitcode is None:  # reaped otherwise, and its number may belong to another process
            with suppress(ProcessLookupError):
                os.killpg(cast(int, self.child.pid), signal.SIGKILL)
        self.child.kill()
        self.child.join()
        self.child.close()
        self.pipe.close()


@asynccontextmanager
async def _analytics_pipe(batch: _AnalyticsBatch, holders: dict[bool, _AnalyticsHolder]) -> AsyncIterator[Connection]:
    """Bound even a wedged native call. Only a holder whose round ended cleanly serves its audience again."""
    budget = (_EVENT_BATCH_SECONDS if any(map(_event_window, batch.keys)) else 0.0) + (
        _MODEL_BATCH_SECONDS if any(map(_model_window, batch.keys)) else 0.0)
    public = batch.proof is not None
    holder = holders.pop(public, None)
    if holder is not None and not holder.child.is_alive():
        holder.stop()
        holder = None
    holder = holder or _AnalyticsHolder.start()
    try:
        async with asyncio.timeout(budget):
            # Transfer large inputs off the event loop so heartbeats continue.
            await asyncio.to_thread(holder.pipe.send, batch)
            yield holder.pipe
    except BaseException:
        await asyncio.to_thread(holder.stop)
        raise
    if public in holders:  # a second round of this audience ran at the same time
        await asyncio.to_thread(holder.stop)
    else:
        holders[public] = holder


class SnapshotCollector:
    """Schedules and executes all snapshot jobs into one SQLite WAL store.

    A hung or failing job is isolated by per-job timeouts and error handling:
    other jobs keep refreshing, and an existing good snapshot is never replaced
    with an error or empty payload.
    """

    def __init__(
        self,
        ctx: MonitorContext,
        *,
        db_path: Path | None = None,
        specs: Sequence[SnapshotSpec] = SNAPSHOT_SPECS,
        concurrency: int = _DEFAULT_CONCURRENCY,
        app: ASGIApp | None = None,
        include_metrics: bool = True,
        job_runner: Callable[[SnapshotSpec], Awaitable[tuple[int, dict[str, str], bytes]]] | None = None,
        prep_timeout_override_s: float | None = None,
        metrics_timeout_s: float = _METRICS_TIMEOUT_S,
        heartbeat_interval_s: float = _HEARTBEAT_INTERVAL_S,
        github_caller_budget: github_client.CallerBudget | None = None,
        core_budget_per_hour: int | None = None,
        core_headroom_floor: int | None = None,
        github_client_factory: Callable[[], github_client.GitHubClient] | None = None,
        page_process: bool = False,
    ) -> None:
        self.ctx = ctx
        self.db_path = db_path if db_path is not None else snapshot_db_path(ctx)
        self.writer = SnapshotStoreWriter(self.db_path)
        self._visibility_lock = threading.Lock()
        self._published_visibility: object = object()
        self.specs = tuple(specs)
        self.concurrency = max(1, concurrency)
        self.include_metrics = include_metrics
        self._app = app
        self._job_runner = job_runner
        self._prep_timeout_override_s = prep_timeout_override_s
        self._metrics_timeout_s = metrics_timeout_s
        self._heartbeat_interval_s = heartbeat_interval_s
        self._release_budget = (
            github_caller_budget
            if github_caller_budget is not None
            else build_snapshot_collector_budget(
                core_budget_per_hour=core_budget_per_hour,
                core_headroom_floor=core_headroom_floor,
            )
        )
        self.github_caller_budget = self._release_budget
        cap = self._release_budget.max_core_calls
        releases = next((spec for spec in self.specs if spec.key == "releases:v1:p1"), None)
        if cap is not None and releases is not None:
            # One core GET per refresh. Allow a late send followed by an early one.
            spacing = releases.interval_s - releases.timeout_s
            reserve = math.ceil(self._release_budget.window_seconds / (spacing if spacing > 0 else releases.interval_s))
            self.github_caller_budget = _BackgroundBudget(self._release_budget, max(0, cap - reserve))
        self._github_client_factory = github_client_factory
        self._retry_cost: dict[str, int] = {}
        self._planning_retry_at = 0.0
        self._yielded_prep_groups: set[str] = set()
        self._next_due: dict[str, float] = {spec.key: 0.0 for spec in self.specs}
        self._next_metrics_due: float = 0.0
        self._next_host_load_due: float = 0.0
        self._next_repo_leftovers_due: float = 0.0
        self._in_flight: set[str] = set()
        self._stopping = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._project_reads: tuple[asyncio.Task[Any], ...] = ()
        self._started_at = time.time()
        self._cycle_count = 0
        self._last_write_error: str | None = None
        self._last_heartbeat_at = 0.0
        self._proc = psutil.Process()
        self._landed_sizes: dict[bool, dict[str, str]] = {True: {}, False: {}}  # by public scope, never mixed
        self._row_indexes = {public: model_stats_rows.CollectorRowIndex() for public in (True, False)}
        self._task_index = _SnapshotTaskIndex(ctx.roots.batch_state_dir / "tasks")
        self._holders: dict[bool, _AnalyticsHolder] = {}  # by public scope, never mixed
        self._page_process = page_process
        self._page_holder: _AnalyticsHolder | None = None

    def _ensure_app(self) -> ASGIApp:
        if self._app is None:
            from lu_machinery.api.main import (  # noqa: PLC0415  # break main <-> collector cycle
                _initialize_epics_store,
                create_app,
                seed_manifest_inventory,
            )

            _initialize_epics_store(self.ctx.stores.epics_store)
            try:
                seed_manifest_inventory(
                    self.ctx.roots.project_root,
                    store=self.ctx.stores.epics_store,
                    handoff_root=self.ctx.roots.live_repo_root,
                    ctx=self.ctx,
                )
            except Exception:
                logger.debug("snapshot collector could not seed manifest inventory", exc_info=True)
            self._app = create_app(
                self.ctx,
                snapshot_mode="legacy",
                collector_mode="off",
                disable_background_loops=True,
            )
        return self._app

    def _prep_jobs_for_wave(self, wave: int, keys: set[str], *, load_reports: bool = True) -> list[tuple[str, Callable[[], Any], float]]:
        """Return bounded ``(job_key, sync_callable, timeout_s)`` prep steps for ``wave``."""
        if self._job_runner is not None:
            return []
        jobs: list[tuple[str, Callable[[], Any], float]] = []
        if wave == 0:
            self._ensure_app()
            if load_reports:
                load_pushed_reports(self.ctx, self.ctx.stores.report_store, report_cls=StoredReport)
            if any(k.startswith("delegate:active") for k in keys):
                jobs.append(("prep:delegate:active", lambda: delegate_router.active_snapshot(self.ctx).refresh(), 20.0))
            if "fleet:workers" in keys:
                jobs.append(("prep:fleet:workers", lambda: fleet_workers_router.workers_snapshot(self.ctx).refresh(), 20.0))
        elif wave == 1:
            if load_reports:
                load_pushed_reports(self.ctx, self.ctx.stores.report_store, report_cls=StoredReport)
            if "delegate:recent" in keys:
                jobs.append(("prep:delegate:recent", lambda: delegate_router.recent_snapshot(self.ctx).refresh(), 30.0))
            if "ai-accounts:v1" in keys:
                jobs.append((
                    "prep:ai-accounts",
                    lambda: cache_get_or_compute(
                        ctx_scoped_ttl_key(self.ctx, ai_accounts._SCHEMA),
                        ai_accounts._LOCAL_TTL_S,
                        partial(ai_accounts._read_local, self.ctx),
                        force=True,
                    ),
                    30.0,
                ))
            if "runtime:routing" in keys:
                jobs.append((
                    "prep:runtime:routing",
                    lambda: cache_get_or_compute(
                        f"runtime-routing-decisions{ctx_cache_scope(self.ctx)}",
                        runtime_router.ROUTING_TTL_S,
                        partial(runtime_router.routing_decisions, self.ctx),
                        force=True,
                    ),
                    30.0,
                ))
            if any(k in {"routing-budget:dispatch", "routing-budget:dispatch:subs"} for k in keys):
                def _warm_rb_dispatch() -> None:
                    with state_router.suppress_on_demand_refresh():
                        cache_get_or_compute(
                            state_router._ctx_cache_key(self.ctx, "routing-budget", "dispatch", 0),
                            state_router.ROUTING_BUDGET_TTL_S,
                            state_router._routing_budget_compute(self.ctx, "dispatch", False),
                            force=True,
                        )

                jobs.append(("prep:routing-budget:dispatch", _warm_rb_dispatch, 45.0))
            if "routing-budget:acp" in keys:
                def _warm_rb_acp() -> None:
                    with state_router.suppress_on_demand_refresh():
                        cache_get_or_compute(
                            state_router._ctx_cache_key(self.ctx, "routing-budget", "acp", 0),
                            state_router.ROUTING_BUDGET_TTL_S,
                            state_router._routing_budget_compute(self.ctx, "acp", False),
                            force=True,
                        )

                jobs.append(("prep:routing-budget:acp", _warm_rb_acp, 45.0))
        elif wave == 3:
            if any(k.startswith("coordinators:") for k in keys):
                for name, snap, timeout in (("prep:delegate:active", delegate_router.active_snapshot(self.ctx), 20.0), ("prep:delegate:recent", delegate_router.recent_snapshot(self.ctx), 30.0)):
                    if snap.read_stored(wake=False) is None:
                        jobs.append((name, snap.refresh, timeout))
                if any(k in {"coordinators:trusted", "coordinators:details:trusted"} for k in keys):
                    jobs.append(("prep:owner-waits", lambda: journal_router.warm_owner_waits(self.ctx), 20.0))
            if any(k.startswith("model-stats:planning") for k in keys):
                jobs.append(("prep:planning", self._prep_planning, 30.0))
            # milestones:monitor only renders what is stored, and more often: GitHub keeps the default record's pace.
            if "milestones:default" in keys:
                jobs.append(("prep:milestones", self._prep_milestones, 30.0))
        elif wave == 4:
            jobs.extend([
                ("prep:alerts", lambda: ops_router.warm_alerts(self.ctx), 20.0),
                ("prep:owner-waits", lambda: journal_router.warm_owner_waits(self.ctx), 20.0),
                ("prep:owner-orders", lambda: owner_orders_router.warm_owner_orders(self.ctx), 20.0),
                (
                    "prep:comms-metrics",
                    lambda: cache_get_or_compute(
                        comms_router._metrics_cache_key(self.ctx),
                        comms_router.COMMS_METRICS_TTL_S,
                        lambda: comms_router._collect_panel_metrics(self.ctx, False),
                    ),
                    20.0,
                ),
            ])
            if "orient:full" in keys or "orient:lean" in keys:
                jobs.append(("prep:orient", self._prep_orient, 20.0))
        return jobs

    def _github_core_refusal(self, budget: github_client.CallerBudget | None = None) -> tuple[str, int] | None:
        """Return ``(reason, reset_at)`` if collector REST ``core`` budget or shared headroom floor is exhausted."""
        budget = budget or self.github_caller_budget
        try:
            client = (
                self._github_client_factory()
                if self._github_client_factory is not None
                else github_client.GitHubClient(caller_budget=budget)
            )
            if hasattr(client, "core_budget_status"):
                return client.core_budget_status(caller_budget=budget)
        except Exception:
            logger.debug("snapshot collector could not inspect shared GitHub core budget", exc_info=True)
        return budget.peek_refusal(time.time())

    def _prep_orient(self) -> None:
        """Warm cold or expired orient sections before snapshotting orient:full / orient:lean."""
        from lu_machinery.api.main import (  # noqa: PLC0415  # break main <-> collector cycle
            warm_orient_for_collector,
        )

        app = self._ensure_app()
        product = getattr(getattr(app, "state", None), "product", None)
        if product is not None:
            with github_client.caller_budget_scope(self.github_caller_budget, process_wide=True):
                warm_orient_for_collector(self.ctx, product)

    def _visibility(self) -> VisibilityProof | None:
        # The prep thread and concurrent jobs must publish in capture order. The
        # HTTP server runs in another process and cannot see this process's TTL cache.
        with self._visibility_lock:
            proof = _capture_visibility(self.ctx)
            if proof != self._published_visibility:
                self.writer.publish_visibility(proof)
                self._published_visibility = proof
            return proof

    def _prep_pull_requests(self) -> None:
        """Synchronously refresh the shared GitHub PR visibility reading for the current wave."""
        cache_get_or_compute(
            git_hygiene_router._pull_requests_cache_key(self.ctx),
            git_hygiene_router.PULL_REQUESTS_TTL_S,
            lambda: git_hygiene_router.compute_pull_requests(
                self.ctx.roots.project_root,
                tasks_dir=self.ctx.roots.resolved_tasks_dir,
            ),
            force=True,
        )
        self._visibility()

    @staticmethod
    def _core_reads(payload: object) -> int:
        if isinstance(payload, planning.IssueSnapshot):
            return payload.forge_reads.get("core", 0)
        if isinstance(payload, dict):
            return sum(row.get("rest_reads", 0) for row in payload.get("repositories", ()))
        return 0

    def _refresh_github_cache(
        self, group: str, key: str, ttl: float, stored: tuple[object, float] | None, collect: Callable[[], object],
    ) -> None:
        """After a refusal, wait for the whole known read, not just the first free slot."""
        budget = self.github_caller_budget
        required = self._retry_cost.get(key, 0)
        if required:
            usage = budget.snapshot()
            if usage["charged"] + usage["in_flight"] + required > usage["max_core_calls"]:
                return
        if group == "planning" and time.monotonic() < self._planning_retry_at:
            return
        if (refusal := self._github_core_refusal()) is not None:
            self._yielded_prep_groups.add(group)
            logger.info("snapshot collector yielding %s refresh: reason=%s reset_at=%s", group, *refusal)
            return

        def refresh() -> object:
            before = budget.refusal_count()
            fresh = collect()
            planning_refused = isinstance(fresh, planning.IssueSnapshot) and fresh.forge_reads.get("core_refused")
            if planning_refused or budget.refusal_count() > before:
                cost = max(required, self._core_reads(fresh), self._core_reads(stored[0]) if stored else 0)
                if planning_refused:
                    # Planning counts even conditional 304s against its own rolling hour.
                    self._planning_retry_at = planning._CORE_BUDGET.retry_at(max(1, cost))
                if budget.max_core_calls is not None:
                    self._retry_cost[key] = min(cost, budget.max_core_calls)
                raise _BudgetYielded
            return fresh

        try:
            with github_client.caller_budget_scope(budget, process_wide=True):
                cache_get_or_compute(key, ttl, refresh, force=True)
        except _BudgetYielded:
            self._yielded_prep_groups.add(group)
            logger.info("snapshot collector yielded mid-refresh on %s; preserving cached data", group)
        else:
            self._retry_cost.pop(key, None)
            self._yielded_prep_groups.discard(group)

    def _prep_planning(self) -> None:
        """Synchronously refresh planning caches only when missing or past their configured TTLs."""
        issues_key = ctx_scoped_ttl_key(self.ctx, "planning", "issues", self.ctx.roots)
        stored_issues = cache_get_stored(issues_key)
        if stored_issues is None or stored_issues[1] >= planning.ISSUE_REFRESH_S:
            self._refresh_github_cache("planning", issues_key, planning.ISSUE_REFRESH_S, stored_issues,
                                       planning.collect_issues)
        meters_key = ctx_scoped_ttl_key(self.ctx, "planning", "meters", self.ctx.roots)
        stored_meters = cache_get_stored(meters_key)
        if stored_meters is None or stored_meters[1] >= planning.METER_REFRESH_S:
            cache_get_or_compute(meters_key, planning.METER_REFRESH_S, planning.collect_meters, force=True)

    def _prep_milestones(self) -> None:
        """Synchronously refresh milestones only when missing, expired, or new public pairs appeared."""
        ms_key = ctx_scoped_ttl_key(self.ctx, "milestones")
        confirmed = milestones_router._confirmed(self.ctx)
        stored = cache_get_stored(ms_key)
        if (
            stored is None
            or stored[1] >= milestones_router.REFRESH_SECONDS
            or milestones_router._has_uncollected_public_pairs(stored[0], confirmed)
        ):
            self._refresh_github_cache("milestones", ms_key, milestones_router.REFRESH_SECONDS, stored,
                                       partial(milestones_router.collect_milestones, confirmed=confirmed))

    def _milestones_history_due(self) -> bool:
        hist_key = ctx_scoped_ttl_key(self.ctx, "milestones_history")
        today_utc = milestones_router._utc_now().astimezone(UTC).date().isoformat()
        confirmed = milestones_router._confirmed(self.ctx)
        return milestones_router._history_needs_refresh(
            cache_get_stored(hist_key),
            today_utc=today_utc,
            confirmed=confirmed,
        )

    def _prep_milestones_history(self) -> None:
        """Synchronously refresh 14-day milestone history only when hourly/day-rollover rules require it."""
        hist_key = ctx_scoped_ttl_key(self.ctx, "milestones_history")
        today_utc = milestones_router._utc_now().astimezone(UTC).date().isoformat()
        confirmed = milestones_router._confirmed(self.ctx)
        stored_hist = cache_get_stored(hist_key)
        if milestones_router._history_needs_refresh(
            stored_hist,
            today_utc=today_utc,
            confirmed=confirmed,
        ):
            self._refresh_github_cache("milestones-history", hist_key, milestones_router.HISTORY_REFRESH_SECONDS,
                                       stored_hist, partial(milestones_router.collect_history, confirmed=confirmed))

    async def _run_bounded_sync_job(self, job_key: str, fn: Callable[[], Any], timeout_s: float) -> bool:
        """Run one blocking prep/maintenance callable with its own timeout and in-flight guard."""
        if job_key in self._in_flight:
            return False
        effective_timeout = (
            self._prep_timeout_override_s if self._prep_timeout_override_s is not None else timeout_s
        )
        self._in_flight.add(job_key)
        started_epoch = time.time()
        started_mono = time.perf_counter()
        task = asyncio.create_task(asyncio.to_thread(fn))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=effective_timeout)
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            self._record_status_safe(
                key=job_key, attempt_at=started_epoch, state="ok",
                duration_ms=duration_ms, succeeded=True,
            )
            self._in_flight.discard(job_key)
            return True
        except TimeoutError:
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            logger.warning("snapshot collector prep timed out: key=%s timeout_s=%.1f", job_key, effective_timeout)

            def _on_detached_done(done: asyncio.Task[Any], _key: str = job_key) -> None:
                self._finish_detached(_key, done)

            task.add_done_callback(_on_detached_done)
            self._record_status_safe(
                key=job_key, attempt_at=started_epoch, state="timeout",
                duration_ms=duration_ms, error=f"timeout_after_{effective_timeout:.1f}s", succeeded=False,
            )
            return False
        except Exception as exc:
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            logger.warning("snapshot collector prep failed: key=%s error=%s", job_key, type(exc).__name__)
            self._record_status_safe(
                key=job_key, attempt_at=started_epoch, state="error",
                duration_ms=duration_ms, error=type(exc).__name__, succeeded=False,
            )
            self._in_flight.discard(job_key)
            return False

    async def _run_prep_wave(
        self, wave: int, keys: set[str], *, blocking_history: bool = False,
        run_job: Callable[[str, Callable[[], Any], float], Awaitable[bool]] | None = None, load_reports: bool = True,
    ) -> None:
        if self._job_runner is not None:
            return
        execute = run_job or self._run_bounded_sync_job
        # Wave 3 refreshes GitHub PR visibility FIRST synchronously so milestones, planning,
        # and every visibility-gated handler in the wave read the current cycle's confirmation.
        if wave == 3 and any(k.startswith("git:pull-requests") for k in keys):
            await execute("prep:pull-requests", self._prep_pull_requests, 30.0)
        jobs = self._prep_jobs_for_wave(wave, keys, load_reports=load_reports)
        if wave == 3 and "milestones:default" in keys and self._milestones_history_due():
            if blocking_history:
                jobs.append((
                    "prep:milestones-history",
                    self._prep_milestones_history,
                    _MILESTONES_HISTORY_TIMEOUT_S,
                ))
            else:
                self._spawn_bg(
                    self._run_bounded_sync_job(
                        "prep:milestones-history",
                        self._prep_milestones_history,
                        _MILESTONES_HISTORY_TIMEOUT_S,
                    )
                )
        if wave == 3 and "milestones:monitor" in keys:
            # In the background, at startup too: a slow report must not hold back the wave. The next render shows it.
            self._project_reads = (
                self._spawn_bg(self._run_bounded_sync_job(
                    "prep:lesson-acceptance", partial(lesson_acceptance.refresh_if_due, self.ctx), 20.0)),
                self._spawn_bg(self._run_bounded_sync_job(
                    "prep:visitor-history", partial(project_status.refresh_visitors, self.ctx), 3.0)),
            )
        if wave == 1 and "provider-limits:v1" in keys:
            # In the background as well, for the same reason. The bound is fixed: reading the settings here would let a
            # refused override stop the whole wave. The schema keeps read_timeout_s below it.
            self._spawn_bg(self._run_bounded_sync_job(
                "prep:provider-limits", partial(provider_limits.refresh_if_due, self.ctx), 120.0))
        if not jobs:
            return
        await asyncio.gather(*(execute(k, fn, t) for k, fn, t in jobs))

    async def _run_host_load_sample(self) -> bool:
        """Record one host-load sample on behalf of the snapshot-mode serving process."""
        if self._job_runner is not None:
            return False
        from lu_machinery.api.main import _sample_host_load  # noqa: PLC0415  # break main <-> collector cycle

        return await self._run_bounded_sync_job(
            "maint:host-load", lambda: _sample_host_load(self.ctx), _HOST_LOAD_TIMEOUT_S,
        )

    async def _run_repo_leftovers_refresh(self) -> bool:
        """Populate per-repo leftovers reports read by ``FleetGitCollector`` for ``/metrics``."""
        if self._job_runner is not None:
            return False
        job_key = "maint:repo-leftovers"
        if job_key in self._in_flight:
            return False
        effective_timeout = (
            self._prep_timeout_override_s
            if self._prep_timeout_override_s is not None
            else _REPO_LEFTOVERS_TIMEOUT_S
        )
        self._in_flight.add(job_key)
        started_epoch = time.time()
        started_mono = time.perf_counter()

        async def _refresh_all() -> None:
            try:
                registry = await asyncio.to_thread(load_fleet_repos)
            except FleetRepoError:
                registry = {}
            for key in registry:
                await git_hygiene_router._repo_leftovers_swr(ctx=self.ctx, repo=key, _swr_response=Response())

        task = asyncio.create_task(_refresh_all())
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=effective_timeout)
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            self._record_status_safe(
                key=job_key, attempt_at=started_epoch, state="ok",
                duration_ms=duration_ms, succeeded=True,
            )
            self._in_flight.discard(job_key)
            return True
        except TimeoutError:
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            logger.warning("snapshot collector repo-leftovers timed out: timeout_s=%.1f", effective_timeout)

            def _on_detached_done(done: asyncio.Task[Any], _key: str = job_key) -> None:
                self._finish_detached(_key, done)

            task.add_done_callback(_on_detached_done)
            self._record_status_safe(
                key=job_key, attempt_at=started_epoch, state="timeout",
                duration_ms=duration_ms, error=f"timeout_after_{effective_timeout:.1f}s", succeeded=False,
            )
            return False
        except Exception as exc:
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            self._record_status_safe(
                key=job_key, attempt_at=started_epoch, state="error",
                duration_ms=duration_ms, error=type(exc).__name__, succeeded=False,
            )
            self._in_flight.discard(job_key)
            return False

    def _render_cache_only_milestones(self, spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        """Render ``milestones:*`` strictly from stored caches without scheduling a GitHub refresh."""
        payload = milestones_router.stored_milestones(self.ctx, schedule_refresh=False)
        if spec.query == "view=monitor":
            payload = milestones_router.monitor_view(self.ctx, payload)
        if payload["status"] == "pending":
            headers = {
                **milestones_router.snapshot_headers(
                    None, milestones_router.FRESHNESS_BOUND_SECONDS, unavailable=True,
                ),
                "Retry-After": str(_SCHEDULE["milestones"]["pending_retry_after_s"]),
            }
        else:
            headers = milestones_router.snapshot_headers(
                payload["age_seconds"],
                milestones_router.FRESHNESS_BOUND_SECONDS,
                stale=payload["stale"],
                unavailable=payload["status"] != "ok",
            )
        resp = milestones_router.JSONResponse(payload, headers=headers)
        out_headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in resp.raw_headers}
        return resp.status_code, out_headers, bytes(resp.body)

    def _render_cache_only_planning(self, spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        """Render ``model-stats:planning*`` strictly from stored caches without scheduling a GitHub refresh."""
        payload = model_stats_router.stored_planning(
            self.ctx,
            cache_only=True,
            monitor=(spec.query == "view=monitor"),
        )
        resp = milestones_router.JSONResponse(payload, headers={"Cache-Control": "no-store"})
        out_headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in resp.raw_headers}
        return resp.status_code, out_headers, bytes(resp.body)

    def _spec_github_yielded(self, spec: SnapshotSpec) -> bool:
        if spec.key.startswith("milestones:") and self._yielded_prep_groups & {"milestones", "milestones-history"}:
            return True
        if spec.key.startswith("model-stats:planning") and "planning" in self._yielded_prep_groups:
            return True
        return self._github_core_refusal() is not None

    async def _execute_spec(
        self, spec: SnapshotSpec, seat_ended: list[dict[str, Any]] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        if self._job_runner is not None:
            return await self._job_runner(spec)
        if spec.key == "milestones:monitor" or (spec.key.startswith("milestones:") and self._spec_github_yielded(spec)):
            return await asyncio.to_thread(self._render_cache_only_milestones, spec)
        if spec.key.startswith("model-stats:planning") and self._spec_github_yielded(spec):
            return await asyncio.to_thread(self._render_cache_only_planning, spec)
        app = self._ensure_app()
        trusted = not spec.key.endswith(":public")
        budget = self._release_budget if spec.key == "releases:v1:p1" else self.github_caller_budget
        with github_client.caller_budget_scope(budget):
            return await invoke_asgi_get(app, spec.request_target, trusted=trusted, timeout_s=spec.timeout_s, seat_ended=seat_ended)

    def _task_observed_at(self, started_epoch: float) -> float:
        """Charge task-backed views for time since the shared scan, even across startup waves."""
        batch = collector_task_batch(self._task_index.root)
        if batch is None or batch.started_at is None:
            return started_epoch
        return min(started_epoch, batch.started_at)

    async def collect_one(self, spec: SnapshotSpec) -> bool:
        """A manually requested heavy job gets the same isolation as a scheduled wave."""
        if self._job_runner is None and (_model_window(spec.key) or spec.key.startswith("telemetry:process-report:")):
            return (await self._collect_analytics([spec]))[spec.key]
        if (spec.key == "state:pages:v1" and self._page_process and spec.key not in self._in_flight
                and not await self._ready_page_process()):
            return False
        return await self._collect_response(spec)

    async def _collect_response(
        self, spec: SnapshotSpec, *, rendered: tuple[int, dict[str, str], bytes] | PageBatch | None = None,
        rendered_proof: VisibilityProof | None = None, loaded_at: float | None = None,
    ) -> bool:
        """Collect and persist a single ``SnapshotSpec``. Returns True on a good write."""
        if rendered is None:
            if spec.key in self._in_flight:
                return False
            self._in_flight.add(spec.key)
        started_epoch = time.time()
        started_mono = time.perf_counter()
        try:
            proof = rendered_proof if rendered is not None else (self._visibility() if spec.visibility_gated else None)
            if spec.visibility_gated and proof is None:
                raise VisibilityUnconfirmed
            if proof is not None and spec.key == "releases:v1:p1" and "machinery" not in dict(proof.confirmed):
                raise VisibilityUnconfirmed
            if (
                rendered is None
                and self._job_runner is None
                and spec.key == "releases:v1:p1"
                and self.writer.has_good_snapshot(spec.key)
                and (refusal := self._github_core_refusal(self._release_budget)) is not None
            ):
                logger.info(
                    "snapshot collector yielding %s refresh: reason=%s reset_at=%s",
                    spec.key,
                    refusal[0],
                    refusal[1],
                )
                self._in_flight.discard(spec.key)
                return False
            # A queued sibling can start after the shared roster was observed.
            if (self._job_runner is None and spec.key in {"coordinators:trusted", "coordinators:details:trusted"}
                    and (batch := collector_task_batch(self._task_index.root)) is not None):
                loaded_at = batch.once("trusted-coordinators-start", lambda: started_epoch)
            page_batch = None
            seat_ended: list[dict[str, Any]] | None = [] if spec.key == "monitor:brief:v1" else None
            if rendered is not None:
                result = rendered
            else:
                with telemetry_reader.public_visibility(proof.confirmed) if proof else nullcontext():
                    if spec.key == "state:pages:v1" and self._job_runner is None:
                        task: asyncio.Task[Any] = asyncio.create_task(asyncio.to_thread(self._collect_pages))
                    elif seat_ended is not None:
                        task = asyncio.create_task(self._execute_spec(spec, seat_ended))
                    else:
                        task = asyncio.create_task(self._execute_spec(spec))
                try:
                    result = await asyncio.wait_for(asyncio.shield(task), timeout=spec.timeout_s)
                except TimeoutError:
                    duration_ms = (time.perf_counter() - started_mono) * 1000.0
                    logger.warning("snapshot collector job timed out: key=%s timeout_s=%.1f", spec.key, spec.timeout_s)
                    # Keep the key marked in-flight until the detached task settles so we never pile up duplicates.
                    began = started_epoch if loaded_at is None else min(started_epoch, loaded_at)

                    def _on_detached_done(done: asyncio.Task[Any]) -> None:
                        if (self._stopping or done.cancelled() or done.exception() is not None
                                or not spec.key.startswith(_KEPT_WHEN_LATE)):
                            self._finish_detached(spec.key, done)
                        else:
                            self._spawn_bg(self._store_late(
                                spec, rendered=done.result(), rendered_proof=proof, loaded_at=began))

                    task.add_done_callback(_on_detached_done)
                    self._record_status_safe(
                        key=spec.key, attempt_at=started_epoch, state="timeout",
                        duration_ms=duration_ms, error=f"timeout_after_{spec.timeout_s:.1f}s", succeeded=False,
                    )
                    return False
            if isinstance(result, PageBatch):
                page_batch = result
                status_code, headers, body = 200, {"content-type": "application/json", "cache-control": "no-store"}, result.index
            else:
                status_code, headers, body = result
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            if proof is not None and (not visibility_epoch_is_current(proof.observed_at, time.time())
                                      or not proof.matches(self._visibility())):
                raise VisibilityUnconfirmed
            unavailable, parsed = _is_response_unavailable(status_code, headers, body)
            # The meter runs in the background. Retry a cold placeholder like a pending login.
            if spec.key == "provider-limits:v1" and isinstance(parsed, dict) and (limits := parsed.get("limits")):
                unavailable = (
                    unavailable or not isinstance(limits, list) or not all(isinstance(row, dict) for row in limits)
                    or all(row.get("reason") == "not_read_yet" for row in limits)
                )
            if spec.key == "milestones:monitor" and isinstance(parsed, dict) and parsed.get("status") == "partial":
                # One repository's failed read: every row states its own gap, so the view is stored with its real age.
                unavailable = False
            if status_code >= 500 or (
                unavailable and spec.key != "coordinators:public" and self.writer.has_good_snapshot(spec.key)
            ):
                stated = parsed if isinstance(parsed, dict) else {}
                logger.warning(
                    "snapshot collector threw a collection away: key=%s status=%s reason=%.240r",
                    spec.key, status_code, stated.get("detail") or stated.get("reason"),
                )
            if status_code >= 500:
                telemetry_unavailable = (
                    status_code == 503 and _event_window(spec.key) and parsed == {"detail": "telemetry_unavailable"}
                )
                self._record_status_safe(
                    key=spec.key, attempt_at=started_epoch, state="unavailable" if telemetry_unavailable else "error",
                    duration_ms=duration_ms, error="telemetry_unavailable" if telemetry_unavailable else f"http_{status_code}",
                    succeeded=False,
                )
                self._in_flight.discard(spec.key)
                return False

            if unavailable and spec.key != "coordinators:public" and self.writer.has_good_snapshot(spec.key):
                # Never overwrite a good snapshot with a transient failure; let it age honestly.
                self._record_status_safe(
                    key=spec.key, attempt_at=started_epoch, state="error",
                    duration_ms=duration_ms, error="source_unavailable", succeeded=False,
                )
                self._in_flight.discard(spec.key)
                return False

            observed_at = parse_observed_at_epoch(parsed)
            content_type = _header_ci(headers, "content-type") or "application/json"
            collected_at = started_epoch
            if spec.key.startswith((
                "delegate:", "fleet:workers", "runtime:routing", "routing-budget:", "ai-accounts:",
                "worktrees", "git:pull-requests", "orient:", "monitor:brief:", "coordinators:",
            )):
                collected_at = self._task_observed_at(started_epoch)
            if loaded_at is None and _event_window(spec.key):
                loaded_at = telemetry_router.wave_read_loaded_at()
            if loaded_at is not None:
                collected_at = min(collected_at, loaded_at)
                duration_ms += max(0.0, started_epoch - loaded_at) * 1000.0
            if proof is not None and collected_at < started_epoch:
                observed_at = min(collected_at, observed_at) if observed_at is not None else collected_at
                collected_at = started_epoch
            self.writer.write_snapshot(
                key=spec.key,
                status_code=status_code,
                content_type=content_type.split(";", 1)[0].strip(),
                body=body,
                collected_at=collected_at,
                observed_at=observed_at,
                stale_after_s=spec.stale_after_s,
                unavailable=unavailable,
                headers=headers,
                collect_ms=duration_ms,
                schema_version=SNAPSHOT_SCHEMA_VERSION,
                visibility_digest=proof.digest if proof else None,
                visibility_observed_at=proof.observed_at if proof else None,
                page_batch=page_batch,
                seat_ended=seat_ended,
            )
            self._last_write_error = None
            self._record_status_safe(
                key=spec.key, attempt_at=started_epoch, state="ok" if not unavailable else "unavailable",
                duration_ms=duration_ms, error=None if not unavailable else "source_unavailable",
                succeeded=not unavailable,
            )
            self._in_flight.discard(spec.key)
            return not unavailable
        except SnapshotStoreWriteError as exc:
            self._last_write_error = str(exc)
            logger.warning("snapshot store write failed for %s: %s", spec.key, exc)
            self._in_flight.discard(spec.key)
            return False
        except Exception as exc:
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            logger.warning("snapshot collector job failed: key=%s error=%s", spec.key, type(exc).__name__)
            self._record_status_safe(
                key=spec.key, attempt_at=started_epoch, state="error",
                duration_ms=duration_ms, error=type(exc).__name__, succeeded=False,
            )
            self._in_flight.discard(spec.key)
            return False

    async def _store_late(self, spec: SnapshotSpec, **late: Any) -> None:
        if self._stopping:  # closed since the answer came: a write would open the store again
            self._in_flight.discard(spec.key)
        else:
            await self._collect_response(spec, **late)

    def _finish_detached(self, key: str, done_task: asyncio.Task[Any]) -> None:
        self._in_flight.discard(key)
        with suppress(BaseException):
            done_task.exception()

    def _record_status_safe(self, **kwargs: Any) -> None:
        try:
            self.writer.record_job_status(**kwargs)
        except SnapshotStoreWriteError as exc:
            self._last_write_error = str(exc)

    async def collect_metrics(self) -> bool:
        """Collect heavy Prometheus families into ``metrics:public`` and ``metrics:local``."""
        if not self.include_metrics or METRICS_PUBLIC_KEY in self._in_flight:
            return False
        self._in_flight.add(METRICS_PUBLIC_KEY)
        started_epoch = time.time()
        started_mono = time.perf_counter()
        try:
            proof = self._visibility()
            with telemetry_reader.public_visibility(proof.confirmed if proof else frozenset()):
                task = asyncio.create_task(asyncio.to_thread(_collect_prometheus_metrics, self.ctx))
            try:
                public_body, local_body = await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=self._metrics_timeout_s,
                )
            except TimeoutError:
                duration_ms = (time.perf_counter() - started_mono) * 1000.0
                # Keep METRICS_PUBLIC_KEY in-flight until the worker thread finishes so timed-out cycles never pile up.
                def _on_detached_metrics(done: asyncio.Task[Any]) -> None:
                    self._finish_detached(METRICS_PUBLIC_KEY, done)

                task.add_done_callback(_on_detached_metrics)
                self._record_status_safe(
                    key=METRICS_PUBLIC_KEY, attempt_at=started_epoch, state="timeout",
                    duration_ms=duration_ms, error="metrics_timeout", succeeded=False,
                )
                return False
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            current = self._visibility()
            # Model-stats families aggregate the registry-public scope before this
            # scrape. They cannot be separated by repository after a privacy change.
            public_ok = proof is not None and proof.matches(current) and proof.confirmed == proof.registry
            for key, body in ((METRICS_PUBLIC_KEY, public_body), (METRICS_LOCAL_KEY, local_body)):
                if key == METRICS_PUBLIC_KEY and not public_ok:
                    continue
                self.writer.write_snapshot(
                    key=key,
                    status_code=200,
                    content_type=CONTENT_TYPE_PLAIN_0_0_4,
                    body=body,
                    collected_at=self._task_observed_at(started_epoch),
                    observed_at=started_epoch,  # age gauges were sampled now, after any shared task scan
                    stale_after_s=METRICS_SNAPSHOT_STALE_AFTER_S,
                    unavailable=False,
                    headers={"Cache-Control": "no-store"},
                    collect_ms=duration_ms,
                    visibility_digest=proof.digest if proof and key == METRICS_PUBLIC_KEY else None,
                    visibility_observed_at=proof.observed_at if proof and key == METRICS_PUBLIC_KEY else None,
                )
            if not public_ok:
                raise VisibilityUnconfirmed
            self._last_write_error = None
            self._record_status_safe(
                key=METRICS_PUBLIC_KEY, attempt_at=started_epoch, state="ok",
                duration_ms=duration_ms, succeeded=True,
            )
            self._in_flight.discard(METRICS_PUBLIC_KEY)
            return True
        except SnapshotStoreWriteError as exc:
            self._last_write_error = str(exc)
            self._in_flight.discard(METRICS_PUBLIC_KEY)
            return False
        except Exception as exc:
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            self._record_status_safe(
                key=METRICS_PUBLIC_KEY, attempt_at=started_epoch, state="error",
                duration_ms=duration_ms, error=type(exc).__name__, succeeded=False,
            )
            self._in_flight.discard(METRICS_PUBLIC_KEY)
            return False

    def _emit_heartbeat(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_heartbeat_at < _HEARTBEAT_INTERVAL_S:
            return
        self._last_heartbeat_at = now
        try:
            mem = self._proc.memory_info().rss
            cpu_times = self._proc.cpu_times()
            cpu_s = float(cpu_times.user + cpu_times.system)
            self.writer.write_heartbeat(
                pid=os.getpid(),
                started_at=self._started_at,
                heartbeat_at=now,
                cycle_count=self._cycle_count,
                rss_bytes=mem,
                cpu_seconds=cpu_s,
                last_write_error=self._last_write_error,
            )
        except (OSError, SnapshotStoreWriteError) as exc:
            self._last_write_error = str(exc)

    async def _heartbeat_loop(self, stop_event: asyncio.Event | None) -> None:
        """Write periodic heartbeats independently of any running prep/collect task."""
        while stop_event is None or not stop_event.is_set():
            self._emit_heartbeat(force=True)
            if stop_event is not None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=self._heartbeat_interval_s)
            else:
                await asyncio.sleep(self._heartbeat_interval_s)

    def _spawn_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _collect_analytics(self, specs: list[SnapshotSpec]) -> dict[str, bool]:
        """Only the parent writes. Never relabel a response after a visibility change."""
        keys = {s.key for s in specs}
        if keys & self._in_flight:
            return dict.fromkeys(keys, False)
        self._in_flight.update(keys)
        try:
            return await self._run_analytics(specs)
        finally:
            self._in_flight.difference_update(keys)
            _trim_heap()

    def _sendable_roots(self) -> dict[str, Any]:
        roots = {f.name: getattr(self.ctx.roots, f.name) for f in dataclass_fields(MonitorRoots) if f.init}
        roots["effective_roots"] = dict(self.ctx.roots.effective_roots)
        return roots

    def _ask_page_process(self, request: Any) -> Any:
        """One answer of the page process. It ends when it does not answer, and the next round starts another."""
        holder = self._page_holder
        if holder is None:
            raise EOFError("no page process")
        try:
            holder.pipe.send(request)
            if not holder.pipe.poll(_PAGE_ANSWER_SECONDS):
                raise TimeoutError("page process")
            return holder.pipe.recv()
        except BaseException:
            self._stop_page_process()
            raise

    def _stop_page_process(self) -> None:
        holder, self._page_holder = self._page_holder, None
        if holder is not None:
            holder.stop()

    async def _ready_page_process(self) -> bool:
        """Start the page process when there is none. The start has its own status row: it reads the whole task store."""
        if _PAGE_START in self._in_flight:
            return False  # an earlier start is past its limit and still reads
        if self._page_holder is not None and not self._page_holder.child.is_alive():
            self._stop_page_process()
        if self._page_holder is not None or self._stopping:
            return not self._stopping
        # On this thread: Linux ends the process together with the thread that started it.
        self._page_holder = _AnalyticsHolder.start(_serve_pages, "monitor-pages")
        greeting = (self._sendable_roots(), self.ctx.root)
        return await self._run_bounded_sync_job(_PAGE_START, partial(self._ask_page_process, greeting), 45.0)

    def _collect_pages(self) -> PageBatch:
        if not self._page_process:
            return collect_page_batch(self.ctx, self.writer)
        for stored in (self.writer.page_source(), None):
            answer = self._ask_page_process(stored)
            if not isinstance(answer, PageBatch):
                logger.warning("snapshot collector page process failed: error=%s", answer)
                raise RuntimeError("page process")
            if answer.rechecked_at is None or answer.source is None:
                return answer
            if (index := self.writer.unchanged_pages(answer.source)) is not None:
                return replace(answer, index=index)
        raise RuntimeError("page process")  # it never reuses a list that it was not told about

    async def _run_analytics(self, specs: list[SnapshotSpec]) -> dict[str, bool]:
        started = time.time()
        pending = {spec.key: spec for spec in specs}
        results: dict[str, bool] = {}
        failure = "analytics_incomplete"
        public = specs[0].visibility_gated
        try:
            proof = self._visibility() if public else None
            if public and proof is None:
                raise VisibilityUnconfirmed
            roots = self._sendable_roots()
            readings = None
            if any(":monitor:" in key for key in pending):
                with telemetry_reader.public_visibility(proof.confirmed) if proof else nullcontext():
                    readings = await asyncio.wait_for(
                        asyncio.to_thread(telemetry_router.monitor_readings, self.ctx, public), 15.0,
                    )
            batch = _AnalyticsBatch(roots, self.ctx.root, self.db_path, tuple(pending), proof, readings,
                                    self._landed_sizes[public], self._row_indexes[public])
            async with _analytics_pipe(batch, self._holders) as incoming:
                while True:
                    key, observed, value = await asyncio.to_thread(incoming.recv)
                    if key == "failed":
                        logger.warning("analytics child failed in %s: %s", observed, value)
                        failure = value
                        break
                    if key == "finished":
                        logger.info("analytics child pid=%s cpu_seconds=%.3f peak_rss_bytes=%d",
                                    observed, value[0], value[1])
                        break
                    if proof is not None and (not proof.matches(self._visibility())
                                              or not visibility_epoch_is_current(proof.observed_at, time.time())):
                        raise VisibilityUnconfirmed
                    if key == "row-index":
                        self._row_indexes[public] = value
                        continue
                    if key == "landed-sizes":
                        self._landed_sizes[public] = value
                        continue
                    failed = isinstance(value, str)
                    if key.startswith("prep:") or failed:
                        self._record_status_safe(
                            key=key, attempt_at=observed, state="error" if failed else "ok",
                            duration_ms=(time.time() - observed) * 1000,
                            error=value if failed else None, succeeded=not failed,
                        )
                        if key in pending:
                            results[key] = False
                            del pending[key]
                        elif not failed and key == "prep:public-failures" and proof:
                            telemetry_router.store_wave_failures(self.ctx, self.db_path, proof, value)
                        elif not failed and key.startswith("prep:model-stats"):
                            with telemetry_reader.public_visibility(proof.confirmed) if proof else nullcontext():
                                model_stats_router.store_collector_summary(self.ctx, public, value, observed)
                            for summary in pending.keys() & _SUMMARIES.keys():
                                results[summary] = True
                                del pending[summary]
                    else:
                        results[key] = await self._collect_response(
                            pending.pop(key), rendered=value, rendered_proof=proof, loaded_at=observed,
                        )
        except Exception as exc:
            failure = type(exc).__name__
            logger.warning("analytics batch failed: %s", failure)
        for key in pending:
            results[key] = False
            self._record_status_safe(
                key=key, attempt_at=started, state="timeout" if failure == "TimeoutError" else "error",
                duration_ms=(time.time() - started) * 1000, error=failure, succeeded=False,
            )
        return results

    async def _collect_wave(self, wave: int, specs: list[SnapshotSpec], sem: asyncio.Semaphore) -> dict[str, bool]:
        """Same grouping for startup and subsequent refreshes, including partial waves."""
        results: dict[str, bool] = {}
        heavy = self._job_runner is None and any(
            _model_window(s.key) or s.key.startswith("telemetry:process-report:") for s in self.specs
        )
        analytics = [s for s in specs if heavy and (_event_window(s.key) or _model_window(s.key))]
        local = [s for s in specs if s not in analytics]

        async def collect(spec: SnapshotSpec) -> None:
            async with sem:
                results[spec.key] = await self.collect_one(spec)

        async def isolated() -> None:
            if analytics:
                async with sem:
                    results.update(await self._collect_analytics(analytics))

        with ExitStack() as stack:
            if self._job_runner is None and any(_event_window(s.key) for s in local):
                if wave == 3:
                    if proof := self._visibility():
                        stack.enter_context(telemetry_router.reuse_public_wave_reads(proof))
                else:
                    stack.enter_context(telemetry_router.reuse_wave_reads())
            await asyncio.gather(isolated(), *(collect(s) for s in local))
        return results

    async def run_once(self) -> dict[str, bool]:
        """Run one full ordered pass across configured waves, maintenance, and metrics."""
        with (
            github_client.caller_budget_scope(self.github_caller_budget, process_wide=True),
            CollectorTaskBatch(self._task_index).use(),
        ):
            results = await self._run_pass(self.specs)
            if self._project_reads:
                # A one-shot pass has no later tick to show reports that arrived after rendering.
                await asyncio.gather(*self._project_reads)
                results["milestones:monitor"] = await self.collect_one(SNAPSHOT_SPECS_BY_KEY["milestones:monitor"])
            return results

    async def _run_pass(self, specs: Sequence[SnapshotSpec]) -> dict[str, bool]:
        self.writer.open()
        self._emit_heartbeat(force=True)
        results: dict[str, bool] = {}
        sem = asyncio.Semaphore(self.concurrency)

        for wave in sorted({s.wave for s in specs}):
            wave_specs = [s for s in specs if s.wave == wave]
            wave_started = time.monotonic()
            for spec in wave_specs:
                self._next_due[spec.key] = wave_started + spec.interval_s
            await self._run_prep_wave(wave, {s.key for s in wave_specs}, blocking_history=True)
            results.update(await self._collect_wave(wave, wave_specs, sem))
        if self._job_runner is None:
            maint_started = time.monotonic()
            self._next_host_load_due = maint_started + _HOST_LOAD_INTERVAL_S
            self._next_repo_leftovers_due = maint_started + _REPO_LEFTOVERS_INTERVAL_S
            await asyncio.gather(
                self._run_host_load_sample(),
                self._run_repo_leftovers_refresh(),
            )
        if self.include_metrics:
            metrics_started = time.monotonic()
            self._next_metrics_due = metrics_started + _METRICS_INTERVAL_S
            results[METRICS_PUBLIC_KEY] = await self.collect_metrics()
        self._cycle_count += 1
        self._emit_heartbeat(force=True)
        self.writer.checkpoint()
        _trim_heap()
        return results

    def _open_reads(self) -> int | None:
        path = demand_path(self.db_path)
        try:
            with suppress(FileExistsError):
                os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                return fd
            os.close(fd)
        except OSError:
            logger.warning("Cannot receive snapshot reads", exc_info=True)
        return None  # Keep the original schedule if the store cannot support hints.

    async def run_forever(self, *, stop_event: asyncio.Event | None = None) -> None:
        """Run the collector loop continuously until ``stop_event`` is set."""
        with github_client.caller_budget_scope(self.github_caller_budget, process_wide=True):
            await self._run_forever_loop(stop_event=stop_event)

    @staticmethod
    def _retry_delay(spec: SnapshotSpec, failures: int) -> float:
        """Growing retry pause after a failed collection; statistics keep their normal interval."""
        if _is_analytics(spec.key) or not _RETRY_BACKOFF_S or failures > len(_RETRY_BACKOFF_S):
            return spec.interval_s
        return min(_RETRY_BACKOFF_S[failures - 1], spec.interval_s)

    @staticmethod
    def _next_grid_due(epoch: float, now: float, interval: float) -> float:
        """Next multiple of ``interval`` since ``epoch`` strictly after ``now``."""
        if interval <= 0.0:
            return now + 1.0
        due = epoch + max(1, math.floor((now - epoch) / interval) + 1) * interval
        return due if due > now else due + interval

    async def _run_forever_loop(self, *, stop_event: asyncio.Event | None = None) -> None:
        self.writer.open()
        self._emit_heartbeat(force=True)
        if self._job_runner is None:
            self._ensure_app()
        reads = self._open_reads()
        pending = b""
        # Shared visibility-gated URLs have no ungated loopback copy. Their proof must
        # stay current even for the first local GET. Metrics also read the PR proof.
        # Admission and capacity-pick must decide on the first read, even after a quiet night.
        consumers = OWNER_PAGE_READS | {"routing-budget:dispatch", "routing-budget:acp"}
        required = {s.key for s in self.specs
                    if s.key in consumers or (s.visibility_gated and s.scope == "public" and not s.query)}
        schedule = list(self.specs)
        if self._job_runner is None:
            for summary in _SUMMARIES.values():
                if (self.include_metrics if summary.visibility_gated else "model-stats:planning" in required):
                    required.add(summary.key)
                    schedule.append(summary)
        for spec in schedule:
            self._next_due.setdefault(spec.key, 0.0)
        # Quiet views with a good stored snapshot stay asleep on restart until a reader asks.
        wanted: set[str] = {s.key for s in self.specs if s.key not in required and not self.writer.has_good_snapshot(s.key)}
        hb_task = asyncio.create_task(self._heartbeat_loop(stop_event), name="snapshot-collector-heartbeat")
        started_periodic = False
        initial: CollectorTaskBatch | None = CollectorTaskBatch(self._task_index)
        if self._job_runner is None:
            with suppress(Exception):
                codexbar_usage.start_periodic_refresh(run_immediately=True, task_batch=initial)
                started_periodic = True

        epoch = time.monotonic()
        sem, prep_sem, analytics_sem = asyncio.Semaphore(self.concurrency), asyncio.Semaphore(1), asyncio.Semaphore(1)
        scheduled: set[str] = set()
        analytics_in_flight: set[bool] = set()
        active_prep: dict[str, asyncio.Task[bool]] = {}
        failures: dict[str, int] = {}
        schedule_keys = {s.key for s in schedule}
        pr_owner = next((k for k in ("git:pull-requests", "git:pull-requests:monitor") if k in schedule_keys), None)
        heavy = self._job_runner is None and any(
            _model_window(s.key) or s.key.startswith("telemetry:process-report:") for s in self.specs
        )

        # Absent until first due, then pending until success or failure, then None.
        first_attempt: dict[str, asyncio.Event | None] = {}
        wave4_prereqs: set[str] = set()
        metrics_scheduled = False

        async def _wait_first(keys: Iterable[str]) -> None:
            # Never hold a slot while waiting, including for a queued analytics batch.
            for key in keys:
                if (event := first_attempt.get(key)) is not None:
                    await event.wait()

        def _finished(key: str) -> None:
            if (event := first_attempt.get(key)) is not None:
                first_attempt[key] = None
                event.set()
            scheduled.discard(key)

        def _ensure_prep(job_key: str, fn: Callable[[], Any], timeout_s: float, tick_prep: dict[str, asyncio.Task[bool]]) -> asyncio.Task[bool]:
            if (existing := tick_prep.get(job_key) or active_prep.get(job_key)) is not None:
                return existing

            async def _run() -> bool:
                if job_key in {"prep:pull-requests", "prep:milestones", "prep:planning", "prep:orient"}:
                    return await self._run_bounded_sync_job(job_key, fn, timeout_s)
                async with prep_sem:
                    return await self._run_bounded_sync_job(job_key, fn, timeout_s)

            task = asyncio.create_task(_run())
            tick_prep[job_key] = active_prep[job_key] = task

            def _clear(done: asyncio.Task[bool], key: str = job_key) -> None:
                if active_prep.get(key) is done:
                    active_prep.pop(key, None)

            task.add_done_callback(_clear)
            return task

        def _record_outcome(spec: SnapshotSpec, ok: bool, finished: float) -> None:
            if ok:
                failures[spec.key] = 0
                if self._next_due.get(spec.key, 0.0) <= finished:
                    self._next_due[spec.key] = finished + 1.0 if _is_analytics(spec.key) else self._next_grid_due(epoch, finished, spec.interval_s)
                return
            count = failures[spec.key] = failures.get(spec.key, 0) + 1
            if not self.writer.has_good_snapshot(spec.key):
                wanted.add(spec.key)
            if _is_analytics(spec.key):
                if self._next_due.get(spec.key, 0.0) <= finished:
                    self._next_due[spec.key] = finished + 1.0
            else:
                delay = self._retry_delay(spec, count)
                self._next_due[spec.key] = self._next_grid_due(epoch, finished, spec.interval_s) if delay >= spec.interval_s else finished + delay

        async def _wait_pr_if_needed(tick_prep: dict[str, asyncio.Task[bool]]) -> None:
            if (pr_task := active_prep.get("prep:pull-requests") or tick_prep.get("prep:pull-requests")) is not None:
                await pr_task

        async def _run_local_spec(spec: SnapshotSpec, tick_prep: dict[str, asyncio.Task[bool]]) -> None:
            try:
                if spec.wave == 4:
                    await _wait_first(wave4_prereqs)
                if spec.visibility_gated and spec.key != pr_owner:
                    await _wait_pr_if_needed(tick_prep)
                if spec.key == pr_owner or not spec.key.startswith("git:pull-requests"):
                    await self._run_prep_wave(
                        spec.wave, {spec.key}, blocking_history=False,
                        run_job=lambda k, fn, t: _ensure_prep(k, fn, t, tick_prep), load_reports=False,
                    )
                # Local projections also use the PR cache to filter projects and links.
                if pr_owner and first_attempt.get(pr_owner) and spec.key in {
                    "journal:monitor", "journal:monitor:24h:100", "owner-waits:monitor",
                    "coordinators:trusted", "coordinators:details:trusted", "ops:alerts",
                }:
                    await _wait_pr_if_needed(tick_prep)
                await _wait_first(_STARTUP_INPUTS.get(spec.key, ()))
                async with sem:
                    ok = await self.collect_one(spec)
                _record_outcome(spec, ok, time.monotonic())
            finally:
                _finished(spec.key)

        async def _run_analytics_batch(public: bool, batch: list[SnapshotSpec], tick_prep: dict[str, asyncio.Task[bool]]) -> None:
            try:
                if public:
                    await _wait_pr_if_needed(tick_prep)
                if any(":monitor:" in s.key for s in batch):
                    # The error projection captures the parent's titles and alerts before the batch.
                    await _wait_first(("ops:alerts", "milestones:default", "model-stats:planning:monitor"))
                async with analytics_sem:
                    results = (
                        await self._collect_analytics(batch) if heavy
                        else await self._collect_wave(batch[0].wave, batch, asyncio.Semaphore(max(1, len(batch))))
                    )
                finished = time.monotonic()
                for spec in batch:
                    _record_outcome(spec, bool(results.get(spec.key)), finished)
            finally:
                analytics_in_flight.discard(public)
                for spec in batch:
                    _finished(spec.key)

        async def _run_repo_leftovers() -> None:
            try:
                await self._run_repo_leftovers_refresh()
            finally:
                _finished("maint:repo-leftovers")

        async def _run_metrics(tick_prep: dict[str, asyncio.Task[bool]]) -> None:
            nonlocal metrics_scheduled
            try:
                await _wait_first(("model-stats:metrics:public", "routing-budget:dispatch",
                                   "routing-budget:dispatch:subs", "maint:repo-leftovers"))
                await _wait_pr_if_needed(tick_prep)
                async with prep_sem:
                    await self.collect_metrics()
                finished = time.monotonic()
                if self._next_metrics_due <= finished:
                    self._next_metrics_due = self._next_grid_due(epoch, finished, _METRICS_INTERVAL_S)
            finally:
                metrics_scheduled = False

        try:
            # One clock from the first second: quick views, retries, composite views and
            # background statistics all schedule on the same grid without a blocking pass.
            while stop_event is None or not stop_event.is_set():
                now = time.monotonic()
                if reads is not None:
                    with suppress(BlockingIOError):
                        lines = (pending + os.read(reads, 65536)).split(b"\n")
                        pending = lines.pop()
                        wanted.update(key for line in lines if (key := line.decode(errors="replace")) in self._next_due)
                # Steering reads the six-hour public failure cache. The home brief has
                # its own 24-hour query and does not need a public analytics wave.
                if "orient:steering" in wanted:
                    wanted.add("telemetry:errors:6h:public")
                # A read buys one refresh at the next eligible tick. Coalesce bursts,
                # and never let a poll pull the normal interval forward.
                awake = required | wanted if reads is not None else set(self._next_due)
                due = [s for s in schedule if s.key in awake and self._next_due[s.key] <= now and s.key not in self._in_flight and s.key not in scheduled]
                due_local = sorted((s for s in due if not _is_analytics(s.key)), key=lambda s: (s.key not in required, s.wave, s.key != pr_owner, s.interval_s))
                due_analytics = [s for s in due if _is_analytics(s.key) and s.visibility_gated not in analytics_in_flight]
                # Demand can first wake a producer on any tick. Include analytics still
                # wanted behind a busy batch, so steering waits even across that tick.
                for spec in due:
                    if spec.key not in first_attempt:
                        first_attempt[spec.key] = asyncio.Event()
                if initial is not None:
                    earlier = {s.key for s in due_local if s.wave < 4}
                    wave4_prereqs = earlier & (OWNER_PAGE_READS | {"milestones:default"}) or earlier
                    if self._job_runner is None and self._next_repo_leftovers_due <= now:
                        first_attempt["maint:repo-leftovers"] = asyncio.Event()
                tick_prep: dict[str, asyncio.Task[bool]] = {}
                batch_ctx, initial = initial or CollectorTaskBatch(self._task_index), None
                dispatched = False
                with batch_ctx.use():
                    if self._job_runner is None and any(s.wave in (0, 1) for s in due_local):
                        load_pushed_reports(self.ctx, self.ctx.stores.report_store, report_cls=StoredReport)
                    if self._job_runner is None and pr_owner is not None and any(s.key == pr_owner for s in due_local):
                        _ensure_prep("prep:pull-requests", self._prep_pull_requests, 30.0, tick_prep)
                    for spec in due_local:
                        wanted.discard(spec.key)
                        self._next_due[spec.key] = self._next_grid_due(epoch, now, spec.interval_s)
                        scheduled.add(spec.key)
                        self._spawn_bg(_run_local_spec(spec, tick_prep))
                        dispatched = True
                    for public in (False, True):
                        if not (batch := [s for s in due_analytics if s.visibility_gated == public]):
                            continue
                        for spec in batch:
                            wanted.discard(spec.key)
                            self._next_due[spec.key] = now + spec.interval_s
                            scheduled.add(spec.key)
                        analytics_in_flight.add(public)
                        self._spawn_bg(_run_analytics_batch(public, batch, tick_prep))
                        dispatched = True
                    if self._job_runner is None and self._next_host_load_due <= now:
                        self._next_host_load_due = self._next_grid_due(epoch, now, _HOST_LOAD_INTERVAL_S)
                        self._spawn_bg(self._run_host_load_sample())
                        dispatched = True
                    if self._job_runner is None and self._next_repo_leftovers_due <= now:
                        self._next_repo_leftovers_due = self._next_grid_due(epoch, now, _REPO_LEFTOVERS_INTERVAL_S)
                        self._spawn_bg(_run_repo_leftovers())
                        dispatched = True
                    if self.include_metrics and self._next_metrics_due <= now and not metrics_scheduled and METRICS_PUBLIC_KEY not in self._in_flight:
                        self._next_metrics_due = self._next_grid_due(epoch, now, _METRICS_INTERVAL_S)
                        metrics_scheduled = True
                        self._spawn_bg(_run_metrics(tick_prep))
                        dispatched = True
                if dispatched:
                    self._cycle_count += 1
                    if self._cycle_count % _CHECKPOINT_EVERY_CYCLES == 0:
                        self.writer.checkpoint()
                        _trim_heap()

                # Sleep until the earliest due job (bounded to 1 s so shutdown stays snappy).
                next_times = [
                    self._next_due[s.key] for s in schedule
                    if s.key in awake and s.key not in self._in_flight and s.key not in scheduled
                    and not (_is_analytics(s.key) and s.visibility_gated in analytics_in_flight)
                ]
                if self.include_metrics and not metrics_scheduled:
                    next_times.append(self._next_metrics_due)
                if self._job_runner is None:
                    next_times.extend((self._next_host_load_due, self._next_repo_leftovers_due))
                wait_s = 1.0
                if next_times:
                    until_due = min(next_times) - time.monotonic()
                    wait_s = min(wait_s, max(0.05, until_due))  # not-a-parameter: keeps an overdue job from spinning the loop
                if stop_event is not None:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                else:
                    await asyncio.sleep(wait_s)
        finally:
            self._stopping = True
            if reads is not None:
                os.close(reads)
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task
            pending_tasks = [*active_prep.values(), *self._bg_tasks]
            for task in pending_tasks:
                task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            if started_periodic:
                with suppress(Exception):
                    codexbar_usage.stop_periodic_refresh()

    def close(self) -> None:
        self._stopping = True
        while self._holders:
            self._holders.popitem()[1].stop()
        self._stop_page_process()
        self.writer.close()


class CollectorSubprocess:
    """Supervises one out-of-process collector child owned by the Monitor lifespan."""

    def __init__(
        self,
        ctx: MonitorContext,
        *,
        db_path: Path | None = None,
        stale_heartbeat_s: float = _STALE_HEARTBEAT_S,
        poll_interval_s: float = _CHILD_POLL_S,
    ) -> None:
        self.ctx = ctx
        self.db_path = db_path if db_path is not None else snapshot_db_path(ctx)
        self._stale_heartbeat_s = stale_heartbeat_s
        self._poll_interval_s = poll_interval_s
        self._reader = SnapshotStoreReader(self.db_path)
        self._proc: subprocess.Popen[bytes] | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._restarts = 0

    @property
    def pid(self) -> int | None:
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    @property
    def restarts(self) -> int:
        return self._restarts

    def _spawn(self) -> subprocess.Popen[bytes]:
        env = dict(os.environ)
        env["MALLOC_ARENA_MAX"] = str(_COLLECTOR["malloc_arena_max"])
        env[SNAPSHOT_MODE_ENV] = "legacy"
        env[SNAPSHOT_COLLECTOR_ENV] = "off"
        env[SNAPSHOT_DB_ENV] = str(self.db_path)
        env["AGENT_NO_TELEMETRY_FOOTER"] = "1"
        env.setdefault("GIT_OPTIONAL_LOCKS", "0")
        cmd = [sys.executable, "-m", "lu_machinery.api.snapshot_collector", "--db", str(self.db_path)]
        # Fixed argv targeting this package's own module with the active interpreter.
        return subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd,
            stdin=subprocess.DEVNULL,
            env=env,
        )

    async def _supervise(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                proc = self._spawn()
                self._proc = proc
                started = time.monotonic()
            except OSError as exc:
                logger.warning("failed to spawn snapshot collector: %s", type(exc).__name__)
                backoff = _EMBEDDED_BACKOFF_S[min(attempt, len(_EMBEDDED_BACKOFF_S) - 1)]
                attempt += 1
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                continue

            while not self._stop.is_set():
                code = proc.poll()
                if code is not None:
                    uptime = time.monotonic() - started
                    logger.warning("snapshot collector exited unexpectedly: code=%s uptime_s=%.1f", code, uptime)
                    if uptime > 60.0:
                        attempt = 0
                    self._restarts += 1
                    break
                uptime = time.monotonic() - started
                if uptime > self._stale_heartbeat_s:
                    hb = self._reader.read_heartbeat()
                    hb_age = (time.time() - hb.heartbeat_at) if (hb is not None and hb.pid == proc.pid) else uptime
                    if hb_age > self._stale_heartbeat_s:
                        logger.warning(
                            "snapshot collector heartbeat stale (age_s=%.1f > %.1f); restarting child",
                            hb_age,
                            self._stale_heartbeat_s,
                        )
                        with suppress(OSError):
                            proc.terminate()
                        try:
                            await asyncio.to_thread(proc.wait, 5.0)
                        except subprocess.TimeoutExpired:
                            with suppress(OSError):
                                proc.kill()
                            with suppress(OSError, subprocess.TimeoutExpired):
                                await asyncio.to_thread(proc.wait, 2.0)
                        self._restarts += 1
                        break
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval_s)

            if self._stop.is_set():
                break
            backoff = _EMBEDDED_BACKOFF_S[min(attempt, len(_EMBEDDED_BACKOFF_S) - 1)]
            attempt += 1
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(self._supervise(), name="monitor-snapshot-collector-supervisor")

    async def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            with suppress(OSError):
                proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 5.0)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError, subprocess.TimeoutExpired):
                    await asyncio.to_thread(proc.wait, 2.0)
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._proc = None
        self._reader.close()


async def _run_cli(args: argparse.Namespace) -> int:
    os.environ[SNAPSHOT_MODE_ENV] = "legacy"
    os.environ[SNAPSHOT_COLLECTOR_ENV] = "off"
    os.environ.setdefault("GIT_OPTIONAL_LOCKS", "0")

    ctx = production_context()
    db_path = Path(args.db).expanduser() if args.db else snapshot_db_path(ctx)
    # Lock the store inode before either contender can publish its first heartbeat.
    # Older collectors do not hold this lock, so also check their heartbeat read-only.
    _ensure_real_dir(db_path.parent)
    with os.fdopen(os.open(db_path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "rb") as store:
        if not stat.S_ISREG(os.fstat(store.fileno()).st_mode):
            raise SnapshotStoreWriteError("snapshot_db_not_regular")
        try:
            fcntl.flock(store, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.error("collector_already_running: snapshot store locked")
            return 1
        # mode=ro still creates -wal and -shm on a checkpointed database.
        uri = db_path.resolve().as_uri() + "?mode=ro"
        if not db_path.with_name(db_path.name + "-wal").exists():
            uri += "&immutable=1"
        try:
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                exists = reader.execute("SELECT 1 FROM sqlite_schema WHERE name='collector_heartbeat'").fetchone()
                hb = exists and reader.execute("SELECT pid, heartbeat_at FROM collector_heartbeat WHERE id=1").fetchone()
        except sqlite3.Error:
            logger.error("collector_heartbeat_unreadable: cannot check snapshot store ownership")
            return 1
        if hb and hb[0] != os.getpid() and time.time() - hb[1] < _STALE_HEARTBEAT_S:
            logger.error("collector_already_running: fresh snapshot heartbeat from pid %d", hb[0])
            return 1
        return await _collect(args, ctx, db_path)


async def _collect(args: argparse.Namespace, ctx: MonitorContext, db_path: Path) -> int:
    collector = SnapshotCollector(ctx, db_path=db_path, concurrency=args.concurrency, page_process=True)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        if args.once:
            await collector.run_once()
        else:
            await collector.run_forever(stop_event=stop_event)
        return 0
    finally:
        collector.close()
        await ctx.runtime.close_resources()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.api.snapshot_collector",
        description="Collect Monitor API snapshots into the SQLite WAL snapshot store.",
    )
    parser.add_argument("--db", default=None, help="Explicit path to snapshots.sqlite3")
    parser.add_argument("--once", action="store_true", help="Run one full collection pass and exit")
    parser.add_argument("--concurrency", type=int, default=_DEFAULT_CONCURRENCY, help="Concurrent collector slots")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
