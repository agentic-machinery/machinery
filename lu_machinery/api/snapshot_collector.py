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
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

import psutil
from fastapi import Response
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_PLAIN_0_0_4
from starlette.types import ASGIApp, Message

from lu_machinery.api import (
    ai_accounts,
    codexbar_usage,
    comms_router,
    delegate_router,
    fleet_workers_router,
    git_hygiene_router,
    journal_router,
    milestones_router,
    model_stats_router,
    ops_router,
    planning,
    runtime_router,
    state_router,
    subscriptions,
    telemetry_router,
)
from lu_machinery.api.comms_prometheus import CommsCollector
from lu_machinery.api.git_prometheus import FleetGitCollector
from lu_machinery.api.goatcounter_prometheus import GoatCounterCollector
from lu_machinery.api.monitor_context import MonitorContext, production_context
from lu_machinery.api.observer_presence import ObserverPresence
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
    SnapshotSpec,
    SnapshotStoreReader,
    SnapshotStoreWriteError,
    SnapshotStoreWriter,
    compute_registry_visibility_digest,
    load_pushed_presence,
    load_pushed_reports,
    parse_observed_at_epoch,
    snapshot_db_path,
)
from lu_machinery.api.state_helpers import (
    cache_get_or_compute,
    ctx_cache_scope,
    ctx_scoped_ttl_key,
    reports_failure,
)
from lu_machinery.common import json_depth
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

logger = logging.getLogger(__name__)

_DEFAULT_CONCURRENCY = 2
_HEARTBEAT_INTERVAL_S = 10.0
_METRICS_INTERVAL_S = 60.0
_METRICS_TIMEOUT_S = 45.0
_HOST_LOAD_INTERVAL_S = 30.0
_HOST_LOAD_TIMEOUT_S = 10.0
_REPO_LEFTOVERS_INTERVAL_S = git_hygiene_router.LEFTOVERS_TTL_S / 2.0
_REPO_LEFTOVERS_TIMEOUT_S = 45.0
_STALE_HEARTBEAT_S = 180.0
_CHECKPOINT_EVERY_CYCLES = 10
_EMBEDDED_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0)


async def invoke_asgi_get(
    app: ASGIApp,
    target: str,
    *,
    trusted: bool = True,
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


def _collect_prometheus_metrics(ctx: MonitorContext) -> tuple[bytes, bytes]:
    """Run the heavy Prometheus collectors once and return ``(public_body, local_body)``."""
    from lu_machinery.api.main import (  # noqa: PLC0415  # break main <-> collector cycle
        PublicTelemetryCollector,
        _CollectedMetrics,
    )

    fleet_git = FleetGitCollector(ctx)
    local_fleet_git = FleetGitCollector(ctx, scope="all")
    collectors: list[tuple[Any, bool]] = [
        (CommsCollector(ctx), False),
        (model_stats_router.ModelStatsCollector(ctx), False),
        (PublicTelemetryCollector(ctx), False),
        (subscriptions.PoolPaceCollector(tasks=ctx.roots.batch_state_dir / "tasks"), False),
        (fleet_git, True),
    ]
    if (goatcounter := GoatCounterCollector.from_env()) is not None:
        collectors.append((goatcounter, True))

    public_reg = CollectorRegistry()
    local_reg = CollectorRegistry()
    for collector, indexed in collectors:
        collected = _CollectedMetrics(tuple(collector.collect()), indexed)
        public_reg.register(collected)
        if collector is fleet_git:
            collected = _CollectedMetrics(tuple(local_fleet_git.collect()), indexed)
        local_reg.register(collected)
    return generate_latest(public_reg), generate_latest(local_reg)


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
    ) -> None:
        self.ctx = ctx
        self.db_path = db_path if db_path is not None else snapshot_db_path(ctx)
        self.writer = SnapshotStoreWriter(self.db_path)
        self.specs = tuple(specs)
        self.concurrency = max(1, concurrency)
        self.include_metrics = include_metrics
        self._app = app
        self._job_runner = job_runner
        self._prep_timeout_override_s = prep_timeout_override_s
        self._metrics_timeout_s = metrics_timeout_s
        self._heartbeat_interval_s = heartbeat_interval_s
        self._next_due: dict[str, float] = {spec.key: 0.0 for spec in self.specs}
        self._next_metrics_due: float = 0.0
        self._next_host_load_due: float = 0.0
        self._next_repo_leftovers_due: float = 0.0
        self._in_flight: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._started_at = time.time()
        self._cycle_count = 0
        self._last_write_error: str | None = None
        self._last_heartbeat_at = 0.0
        self._proc = psutil.Process()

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

    def _prep_jobs_for_wave(self, wave: int, keys: set[str]) -> list[tuple[str, Callable[[], Any], float]]:
        """Return bounded ``(job_key, sync_callable, timeout_s)`` prep steps for ``wave``."""
        if self._job_runner is not None:
            return []
        jobs: list[tuple[str, Callable[[], Any], float]] = []
        if wave == 0:
            self._ensure_app()
            load_pushed_reports(self.ctx, self.ctx.stores.report_store, report_cls=StoredReport)
            load_pushed_presence(self.ctx, self.ctx.stores.presence_store, presence_cls=ObserverPresence)
            if any(k.startswith("delegate:active") for k in keys):
                jobs.append(("prep:delegate:active", lambda: delegate_router.active_snapshot(self.ctx).refresh(), 20.0))
            if "fleet:workers" in keys:
                jobs.append(("prep:fleet:workers", lambda: fleet_workers_router.workers_snapshot(self.ctx).refresh(), 20.0))
        elif wave == 1:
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
        elif wave == 2:
            if any(k.startswith("telemetry:process-report") for k in keys):
                jobs.append((
                    "prep:process-report",
                    lambda: telemetry_router._process_report_snapshot(self.ctx).refresh(),
                    45.0,
                ))
            if any(k.startswith("model-stats:") and not k.startswith("model-stats:planning") for k in keys):
                jobs.append((
                    "prep:model-stats",
                    lambda: cache_get_or_compute(
                        model_stats_router._cache_key(self.ctx),
                        model_stats_router.REFRESH_SECONDS,
                        model_stats_router._compute(self.ctx),
                        force=True,
                    ),
                    90.0,
                ))
            if any(k.startswith("model-stats:planning") for k in keys):
                jobs.append(("prep:planning", lambda: planning.warm_planning(self.ctx), 30.0))
            if any(k.startswith("milestones:") for k in keys):
                jobs.append((
                    "prep:milestones",
                    lambda: cache_get_or_compute(
                        ctx_scoped_ttl_key(self.ctx, "milestones"),
                        milestones_router.REFRESH_SECONDS,
                        lambda: milestones_router.collect_milestones(
                            confirmed=milestones_router._confirmed(self.ctx),
                        ),
                        force=True,
                    ),
                    30.0,
                ))
                jobs.append((
                    "prep:milestones-history",
                    lambda: cache_get_or_compute(
                        ctx_scoped_ttl_key(self.ctx, "milestones_history"),
                        milestones_router.HISTORY_REFRESH_SECONDS,
                        lambda: milestones_router.collect_history(
                            confirmed=milestones_router._confirmed(self.ctx),
                        ),
                        force=True,
                    ),
                    30.0,
                ))
            if any(k.startswith("git:pull-requests") for k in keys):
                jobs.append(("prep:pull-requests", lambda: git_hygiene_router.warm_pull_requests(self.ctx), 30.0))
        elif wave == 3:
            jobs.extend([
                ("prep:alerts", lambda: ops_router.warm_alerts(self.ctx), 20.0),
                ("prep:owner-waits", lambda: journal_router.warm_owner_waits(self.ctx), 20.0),
                ("prep:public-failures", lambda: telemetry_router.warm_public_failures(self.ctx), 30.0),
                ("prep:comms-metrics", lambda: comms_router.warm_panel_metrics(self.ctx), 20.0),
            ])
        return jobs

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

    async def _run_prep_wave(self, wave: int, keys: set[str]) -> None:
        jobs = self._prep_jobs_for_wave(wave, keys)
        if not jobs:
            return
        await asyncio.gather(*(self._run_bounded_sync_job(k, fn, t) for k, fn, t in jobs))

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

    async def _execute_spec(self, spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        if self._job_runner is not None:
            return await self._job_runner(spec)
        app = self._ensure_app()
        trusted = not spec.key.endswith(":public")
        return await invoke_asgi_get(app, spec.request_target, trusted=trusted)

    async def collect_one(self, spec: SnapshotSpec) -> bool:
        """Collect and persist a single ``SnapshotSpec``. Returns True on a good write."""
        if spec.key in self._in_flight:
            return False
        self._in_flight.add(spec.key)
        started_epoch = time.time()
        started_mono = time.perf_counter()
        try:
            task = asyncio.create_task(self._execute_spec(spec))
            try:
                status_code, headers, body = await asyncio.wait_for(asyncio.shield(task), timeout=spec.timeout_s)
            except TimeoutError:
                duration_ms = (time.perf_counter() - started_mono) * 1000.0
                logger.warning("snapshot collector job timed out: key=%s timeout_s=%.1f", spec.key, spec.timeout_s)
                # Keep the key marked in-flight until the detached task settles so we never pile up duplicates.
                def _on_detached_done(done: asyncio.Task[Any], _key: str = spec.key) -> None:
                    self._finish_detached(_key, done)

                task.add_done_callback(_on_detached_done)
                self._record_status_safe(
                    key=spec.key, attempt_at=started_epoch, state="timeout",
                    duration_ms=duration_ms, error=f"timeout_after_{spec.timeout_s:.1f}s", succeeded=False,
                )
                return False
            duration_ms = (time.perf_counter() - started_mono) * 1000.0
            unavailable, parsed = _is_response_unavailable(status_code, headers, body)
            if status_code >= 500:
                self._record_status_safe(
                    key=spec.key, attempt_at=started_epoch, state="error",
                    duration_ms=duration_ms, error=f"http_{status_code}", succeeded=False,
                )
                self._in_flight.discard(spec.key)
                return False

            if unavailable and self.writer.has_good_snapshot(spec.key):
                # Never overwrite a good snapshot with a transient failure; let it age honestly.
                self._record_status_safe(
                    key=spec.key, attempt_at=started_epoch, state="error",
                    duration_ms=duration_ms, error="source_unavailable", succeeded=False,
                )
                self._in_flight.discard(spec.key)
                return False

            observed_at = parse_observed_at_epoch(parsed)
            content_type = _header_ci(headers, "content-type") or "application/json"
            vis_digest = compute_registry_visibility_digest() if spec.visibility_gated else None
            self.writer.write_snapshot(
                key=spec.key,
                status_code=status_code,
                content_type=content_type.split(";", 1)[0].strip(),
                body=body,
                collected_at=started_epoch,
                observed_at=observed_at,
                stale_after_s=spec.stale_after_s,
                unavailable=unavailable,
                headers=headers,
                collect_ms=duration_ms,
                schema_version=SNAPSHOT_SCHEMA_VERSION,
                visibility_digest=vis_digest,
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
        task = asyncio.create_task(asyncio.to_thread(_collect_prometheus_metrics, self.ctx))
        try:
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
            vis_digest = compute_registry_visibility_digest()
            for key, body in ((METRICS_PUBLIC_KEY, public_body), (METRICS_LOCAL_KEY, local_body)):
                self.writer.write_snapshot(
                    key=key,
                    status_code=200,
                    content_type=CONTENT_TYPE_PLAIN_0_0_4,
                    body=body,
                    collected_at=started_epoch,
                    stale_after_s=METRICS_SNAPSHOT_STALE_AFTER_S,
                    unavailable=False,
                    headers={"Cache-Control": "no-store"},
                    collect_ms=duration_ms,
                    visibility_digest=vis_digest if key == METRICS_PUBLIC_KEY else None,
                )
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

    def _spawn_bg(self, coro: Awaitable[Any]) -> None:
        task: asyncio.Task[Any] = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def run_once(self) -> dict[str, bool]:
        """Run one full ordered pass across waves 0 -> 1 -> 2 -> 3, maintenance, and metrics."""
        self.writer.open()
        self._emit_heartbeat(force=True)
        results: dict[str, bool] = {}
        sem = asyncio.Semaphore(self.concurrency)

        async def _guarded(spec: SnapshotSpec) -> None:
            async with sem:
                results[spec.key] = await self.collect_one(spec)

        for wave in (0, 1, 2, 3):
            wave_specs = [s for s in self.specs if s.wave == wave]
            if not wave_specs:
                continue
            await self._run_prep_wave(wave, {s.key for s in wave_specs})
            await asyncio.gather(*(_guarded(spec) for spec in wave_specs))
        if self._job_runner is None:
            await asyncio.gather(
                self._run_host_load_sample(),
                self._run_repo_leftovers_refresh(),
            )
        if self.include_metrics:
            results[METRICS_PUBLIC_KEY] = await self.collect_metrics()
        self._cycle_count += 1
        self._emit_heartbeat(force=True)
        self.writer.checkpoint()
        return results

    async def run_forever(self, *, stop_event: asyncio.Event | None = None) -> None:
        """Run the collector loop continuously until ``stop_event`` is set."""
        self.writer.open()
        self._emit_heartbeat(force=True)
        hb_task = asyncio.create_task(self._heartbeat_loop(stop_event), name="snapshot-collector-heartbeat")
        started_periodic = False
        if self._job_runner is None:
            with suppress(Exception):
                codexbar_usage.start_periodic_refresh(run_immediately=True)
                started_periodic = True
        try:
            # First pass runs waves in order so composite views see warm prerequisites.
            await self.run_once()
            now = time.monotonic()
            for spec in self.specs:
                self._next_due[spec.key] = now + spec.interval_s
            self._next_metrics_due = now + _METRICS_INTERVAL_S
            self._next_host_load_due = now + _HOST_LOAD_INTERVAL_S
            self._next_repo_leftovers_due = now + _REPO_LEFTOVERS_INTERVAL_S

            sem = asyncio.Semaphore(self.concurrency)
            wave_in_flight: set[int] = set()

            async def _run_wave_batch(wave: int, batch: list[SnapshotSpec]) -> None:
                try:
                    await self._run_prep_wave(wave, {s.key for s in batch})

                    async def _run_due(spec: SnapshotSpec) -> None:
                        async with sem:
                            await self.collect_one(spec)
                            self._next_due[spec.key] = time.monotonic() + spec.interval_s

                    await asyncio.gather(*(_run_due(spec) for spec in batch))
                    self._cycle_count += 1
                    if self._cycle_count % _CHECKPOINT_EVERY_CYCLES == 0:
                        self.writer.checkpoint()
                finally:
                    wave_in_flight.discard(wave)

            while stop_event is None or not stop_event.is_set():
                now = time.monotonic()
                due_specs = [
                    spec for spec in self.specs
                    if self._next_due.get(spec.key, 0.0) <= now
                    and spec.key not in self._in_flight
                    and spec.wave not in wave_in_flight
                ]
                if due_specs:
                    for wave in sorted({spec.wave for spec in due_specs}):
                        batch = [spec for spec in due_specs if spec.wave == wave]
                        for spec in batch:
                            self._next_due[spec.key] = now + spec.interval_s
                        wave_in_flight.add(wave)
                        self._spawn_bg(_run_wave_batch(wave, batch))
                if self._job_runner is None and self._next_host_load_due <= now:
                    self._next_host_load_due = now + _HOST_LOAD_INTERVAL_S
                    self._spawn_bg(self._run_host_load_sample())
                if self._job_runner is None and self._next_repo_leftovers_due <= now:
                    self._next_repo_leftovers_due = now + _REPO_LEFTOVERS_INTERVAL_S
                    self._spawn_bg(self._run_repo_leftovers_refresh())
                if self.include_metrics and self._next_metrics_due <= now and METRICS_PUBLIC_KEY not in self._in_flight:
                    self._next_metrics_due = now + _METRICS_INTERVAL_S
                    self._spawn_bg(self.collect_metrics())

                # Sleep until the earliest due job (bounded to 1 s so shutdown stays snappy).
                next_times = [t for k, t in self._next_due.items() if k not in self._in_flight]
                if self.include_metrics:
                    next_times.append(self._next_metrics_due)
                if self._job_runner is None:
                    next_times.extend((self._next_host_load_due, self._next_repo_leftovers_due))
                wait_s = min(1.0, max(0.05, min(next_times) - time.monotonic())) if next_times else 1.0
                if stop_event is not None:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                else:
                    await asyncio.sleep(wait_s)
        finally:
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task
            for bg in list(self._bg_tasks):
                bg.cancel()
            if self._bg_tasks:
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            if started_periodic:
                with suppress(Exception):
                    codexbar_usage.stop_periodic_refresh()

    def close(self) -> None:
        self.writer.close()


class CollectorSubprocess:
    """Supervises one out-of-process collector child owned by the Monitor lifespan."""

    def __init__(
        self,
        ctx: MonitorContext,
        *,
        db_path: Path | None = None,
        stale_heartbeat_s: float = _STALE_HEARTBEAT_S,
        poll_interval_s: float = 2.0,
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
        env[SNAPSHOT_MODE_ENV] = "legacy"
        env[SNAPSHOT_COLLECTOR_ENV] = "off"
        env[SNAPSHOT_DB_ENV] = str(self.db_path)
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
    collector = SnapshotCollector(ctx, db_path=db_path, concurrency=args.concurrency)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_event.set)

    if not args.once:
        codexbar_usage.start_periodic_refresh(run_immediately=True)
    try:
        if args.once:
            await collector.run_once()
        else:
            await collector.run_forever(stop_event=stop_event)
        return 0
    finally:
        if not args.once:
            codexbar_usage.stop_periodic_refresh()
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
