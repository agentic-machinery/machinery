"""Tests for SnapshotCollector parity, privacy guards, hung/crashing jobs, and /metrics merging."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from lu_machinery.api import (
    delegate_router,
    fleet_workers_router,
    git_hygiene_router,
    lesson_acceptance,
    milestones_router,
    planning,
    snapshot_collector,
    state_helpers,
    state_router,
    telemetry_router,
)
from lu_machinery.api import (
    main as api_main,
)
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.snapshot_collector import CollectorSubprocess, SnapshotCollector
from lu_machinery.api.snapshot_store import (
    METRICS_LOCAL_KEY,
    METRICS_PUBLIC_KEY,
    SNAPSHOT_SPECS_BY_KEY,
    SnapshotSpec,
    SnapshotStoreReader,
    SnapshotStoreWriter,
    build_snapshot_response,
    registry_public_pairs,
    snapshot_db_path,
    visibility_is_current,
)
from tests.api.test_snapshot_store import public_registry as public_registry
from tests.api.test_snapshot_store import seed_public_proof

_VOLATILE_KEYS = frozenset({
    "age_s",
    "age_seconds",
    "as_of",
    "checked_at",
    "collected_at",
    "computed_at",
    "data_age_s",
    "generated_at",
    "observed_at",
    "page_until",
    "since",
    "until",
})


def _strip_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_volatile(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip_volatile(item) for item in value]
    return value


def _public_reading(timestamp: str | None = None) -> dict[str, Any]:
    pairs = registry_public_pairs()
    assert pairs is not None
    return {
        "status": "ok", "observed_at": timestamp or datetime.now(UTC).isoformat(),
        "repositories": [
            {"key": key, "repository": slug, "status": "ok", "private": False}
            for key, slug in sorted(pairs)
        ],
    }


@pytest.mark.usefixtures("public_registry")
def test_collector_and_legacy_field_by_field_parity_on_fixtures(tmp_path: Path) -> None:
    """Defect class: snapshot mode diverging in fields, status, or structure from legacy handlers."""
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / "sample-task.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "sample-task",
            "agent": "codex",
            "model": "gpt-6.2-sol",
            "status": "done",
            "started_at": "2026-12-15T10:00:00Z",
            "finished_at": "2026-12-15T10:05:00Z",
            "duration_s": 300.0,
            "run_nonce": "nonce-1",
        }),
        encoding="utf-8",
    )

    parity_specs = (
        SNAPSHOT_SPECS_BY_KEY["worktrees"],
        SNAPSHOT_SPECS_BY_KEY["delegate:active"],
        SNAPSHOT_SPECS_BY_KEY["delegate:active:monitor"],
        SNAPSHOT_SPECS_BY_KEY["delegate:recent"],
        SNAPSHOT_SPECS_BY_KEY["delegate:tasks:all:500"],
        SNAPSHOT_SPECS_BY_KEY["fleet:workers"],
        SNAPSHOT_SPECS_BY_KEY["fleet:seats"],
        SNAPSHOT_SPECS_BY_KEY["comms:metrics"],
        SNAPSHOT_SPECS_BY_KEY["comms:dead-letters"],
        SNAPSHOT_SPECS_BY_KEY["releases:v1:p1"],
        SNAPSHOT_SPECS_BY_KEY["cto:retros"],
        SNAPSHOT_SPECS_BY_KEY["runtime:agents"],
        SNAPSHOT_SPECS_BY_KEY["epics:v1"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:trusted"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:public"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:tasks:trusted"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:tasks:public"],
    )

    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())

    collector = SnapshotCollector(ctx, specs=parity_specs, concurrency=2, include_metrics=False)
    try:
        asyncio.run(collector.run_once())
    finally:
        collector.close()

    # Build a legacy app with refreshed PeriodicSnapshots so both sides read the exact same fixture.
    legacy_ctx = fixture_context(tmp_path)
    delegate_router.active_snapshot(legacy_ctx).refresh()
    delegate_router.recent_snapshot(legacy_ctx).refresh()
    fleet_workers_router.workers_snapshot(legacy_ctx).refresh()
    legacy_app = create_app(legacy_ctx, snapshot_mode="legacy", collector_mode="off", disable_background_loops=True)
    snap_app = create_app(fixture_context(tmp_path), snapshot_mode="snapshot", collector_mode="external")

    checked_urls = [
        "/api/worktrees",
        "/api/delegate/active",
        "/api/delegate/active?view=monitor",
        "/api/delegate/recent",
        "/api/delegate/tasks?status=all&limit=500",
        "/api/fleet/workers/v1",
        "/api/fleet/seats",
        "/api/comms/v1/metrics",
        "/api/comms/v1/dead-letters",
        "/api/releases/v1",
        "/api/cto/retros",
        "/api/runtime/agents",
        "/api/epics/v1",
        "/api/session-streams/v1/coordinators",
        "/api/telemetry/v1/tasks",
    ]
    with (
        TestClient(legacy_app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as legacy_client,
        TestClient(snap_app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as snap_client,
    ):
        for url in checked_urls:
            r_old = legacy_client.get(url)
            r_new = snap_client.get(url)
            assert r_new.status_code == r_old.status_code, url
            assert r_new.headers.get("X-Snapshot-Source") == "store", url
            assert _strip_volatile(r_new.json()) == _strip_volatile(r_old.json()), f"field mismatch on {url}"


@pytest.mark.usefixtures("public_registry")
def test_local_only_and_caller_scoped_privacy_guards_enforced_in_snapshot_mode(tmp_path: Path) -> None:
    """Defect class: snapshot serving bypassing local-only 403 guard or serving trusted snapshot to public callers."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    writer.write_snapshot(
        key="cto:retros",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"status": "ok", "retros": [{"date": "2026-12-01"}]}).encode("utf-8"),
        collected_at=now,
        stale_after_s=300.0,
    )
    writer.write_snapshot(
        key="monitor:brief:v1",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"schema_version": "monitor-brief.v1"}).encode("utf-8"),
        collected_at=now,
        stale_after_s=90.0,
    )
    writer.write_snapshot(
        key="coordinators:trusted",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"coordinators": [{"name": "CTO", "task": "SECRET_LOCAL_TASK"}]}).encode("utf-8"),
        collected_at=now,
        stale_after_s=60.0,
    )
    writer.write_snapshot(
        key="coordinators:public",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"coordinators": [{"name": "CTO", "state": "resting"}]}).encode("utf-8"),
        collected_at=now,
        stale_after_s=60.0,
        visibility_digest=seed_public_proof(writer, now),
        visibility_observed_at=now,
    )
    writer.write_snapshot(
        key="coordinators:details:trusted",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"schema_version": "coordinator-details.v1", "details": {"cto": {"schema_version": "coordinator-detail.v1", "coordinator": {"id": "cto", "name": "CTO"}}}, "aliases": {}}).encode("utf-8"),
        collected_at=now,
        stale_after_s=60.0,
    )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with (
        TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as trusted_client,
        TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public_client,
    ):
        # Local-only routes still refuse non-loopback / forwarded requests with 403.
        assert trusted_client.get("/api/cto/retros").status_code == 200
        assert public_client.get("/api/cto/retros").status_code == 403
        assert trusted_client.get("/api/cto/retros", headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 403
        assert public_client.get("/api/monitor/brief/v1").status_code == 403
        assert trusted_client.get("/api/session-streams/v1/coordinators/cto").status_code == 200
        assert public_client.get("/api/session-streams/v1/coordinators/cto").status_code == 403
        assert public_client.get("/api/session-streams/v1/coordinators?view=details").status_code == 403

        # Caller-scoped routes never serve trusted snapshot to public callers.
        trusted_coord = trusted_client.get("/api/session-streams/v1/coordinators")
        public_coord = public_client.get("/api/session-streams/v1/coordinators")
        assert trusted_coord.status_code == 200
        assert public_coord.status_code == 200
        assert trusted_coord.json()["coordinators"][0]["task"] == "SECRET_LOCAL_TASK"
        assert public_coord.json()["coordinators"][0] == {"name": "CTO", "state": "resting"}


def test_hung_and_crashing_collector_jobs_isolated_and_preserve_last_good(tmp_path: Path) -> None:
    """Defect class: one hung or crashing collector blocking sibling jobs or erasing last-good snapshots."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    good_spec = SnapshotSpec("worktrees", "/api/worktrees", interval_s=10.0, stale_after_s=60.0, timeout_s=2.0, wave=0)
    hung_spec = SnapshotSpec("releases:v1:p1", "/api/releases/v1", interval_s=10.0, stale_after_s=1.0, timeout_s=0.15, wave=0)
    crash_spec = SnapshotSpec("fleet:seats", "/api/fleet/seats", interval_s=10.0, stale_after_s=60.0, timeout_s=2.0, wave=0)

    # Seed previous good snapshots for hung and crashing specs.
    seed_writer = SnapshotStoreWriter(db)
    seed_writer.write_snapshot(
        key="releases:v1:p1",
        status_code=200,
        content_type="application/json",
        body=b'{"availability":"ok","releases":[{"version":"0.1.127"}]}',
        collected_at=time.time() - 5.0,
        stale_after_s=1.0,
    )
    seed_writer.write_snapshot(
        key="fleet:seats",
        status_code=200,
        content_type="application/json",
        body=b'{"availability":"available","seats":[{"seat":"cto"}]}',
        collected_at=time.time() - 5.0,
        stale_after_s=60.0,
    )
    seed_writer.close()

    unblock = asyncio.Event()
    detached_finished = asyncio.Event()

    async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        if spec.key == "releases:v1:p1":
            await unblock.wait()
            detached_finished.set()
        if spec.key == "fleet:seats":
            raise RuntimeError("boom_in_collector")
        return 200, {"content-type": "application/json"}, b'{"count":7,"worktrees":[]}'

    async def _run() -> dict[str, bool]:
        collector = SnapshotCollector(
            ctx, db_path=db, specs=(good_spec, hung_spec, crash_spec),
            concurrency=3, include_metrics=False, job_runner=runner,
        )
        try:
            res = await collector.run_once()
            unblock.set()
            await asyncio.wait_for(detached_finished.wait(), timeout=2.0)
            return res
        finally:
            collector.close()

    results = asyncio.run(_run())
    assert results == {"worktrees": True, "releases:v1:p1": False, "fleet:seats": False}

    reader = SnapshotStoreReader(db)
    try:
        assert json.loads(reader.read_snapshot("worktrees").body) == {"count": 7, "worktrees": []}  # type: ignore[union-attr]
        # Hung and crashed specs preserved their previous good bytes intact!
        hung_rec = reader.read_snapshot("releases:v1:p1")
        assert hung_rec is not None
        assert json.loads(hung_rec.body)["releases"][0]["version"] == "0.1.127"
        crash_rec = reader.read_snapshot("fleet:seats")
        assert crash_rec is not None
        assert json.loads(crash_rec.body)["seats"][0]["seat"] == "cto"
        statuses = {s.key: s for s in reader.read_statuses()}
        assert statuses["worktrees"].state == "ok"
        assert statuses["releases:v1:p1"].state == "timeout"
        assert statuses["fleet:seats"].state == "error"
        assert statuses["fleet:seats"].consecutive_failures == 1
    finally:
        reader.close()

    # Over-age visibility-gated releases fails closed (503, no leaked titles), while non-gated stale rows report stale.
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        resp = client.get("/api/releases/v1")
        assert resp.status_code == 503
        assert resp.headers["X-Snapshot-State"] == "unavailable"


@pytest.mark.usefixtures("public_registry")
def test_metrics_snapshot_mode_merges_live_http_and_process_with_stored_families(tmp_path: Path) -> None:
    """Defect class: snapshot-mode /metrics dropping live HTTP/process metrics or leaking private series publicly."""
    ctx = fixture_context(tmp_path)
    now = time.time()
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key=METRICS_PUBLIC_KEY,
        status_code=200,
        content_type="text/plain; version=0.0.4; charset=utf-8",
        body=b"# HELP lu_demo_public_total Demo public counter.\n# TYPE lu_demo_public_total counter\nlu_demo_public_total 42.0\n",
        collected_at=now,
        stale_after_s=60.0,
        visibility_digest=seed_public_proof(writer, now),
        visibility_observed_at=now,
    )
    writer.write_snapshot(
        key=METRICS_LOCAL_KEY,
        status_code=200,
        content_type="text/plain; version=0.0.4; charset=utf-8",
        body=b"# HELP lu_demo_local_total Demo local counter.\n# TYPE lu_demo_local_total counter\nlu_demo_local_total 99.0\n",
        collected_at=time.time(),
        stale_after_s=60.0,
    )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with (
        TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as local_client,
        TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public_client,
    ):
        assert local_client.get("/api/health").status_code == 200
        local_metrics = local_client.get("/metrics")
        assert local_metrics.status_code == 200
        assert "lu_demo_local_total 99.0" in local_metrics.text
        assert "monitor_http_requests_total" in local_metrics.text
        assert "monitor_process_resident_memory_bytes" in local_metrics.text

        # Public scrape gets public stored families, NEVER local families or process metrics.
        public_metrics = public_client.get("/metrics")
        assert public_metrics.status_code == 200
        assert "lu_demo_public_total 42.0" in public_metrics.text
        assert "lu_demo_local_total" not in public_metrics.text
        assert "monitor_process_resident_memory_bytes" not in public_metrics.text

        # name[] query filter works cleanly across stored + live families.
        filtered = local_client.get("/metrics?name[]=lu_demo_local_total")
        assert filtered.status_code == 200
        assert "lu_demo_local_total 99.0" in filtered.text
        assert "monitor_process_resident_memory_bytes" not in filtered.text


def test_health_reports_snapshot_mode_and_collector_heartbeat(tmp_path: Path) -> None:
    """Defect class: /api/health omitting snapshot mode or collector liveness telemetry."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_heartbeat(
        pid=12345,
        started_at=time.time() - 60.0,
        heartbeat_at=time.time() - 2.0,
        cycle_count=7,
        rss_bytes=200_000_000,
        cpu_seconds=4.5,
        last_write_error=None,
    )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        health = client.get("/api/health").json()
        snaps = health["snapshots"]
        assert snaps["mode"] == "snapshot"
        assert snaps["collector_mode"] == "external"
        assert snaps["store_present"] is True
        hb = snaps["collector_heartbeat"]
        assert hb["pid"] == 12345
        assert hb["cycle_count"] == 7
        assert hb["rss_bytes"] == 200_000_000


@pytest.mark.parametrize("checkpointed", [False, True])
def test_collector_refuses_live_store_and_can_take_over_stale_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, checkpointed: bool,
) -> None:
    """A second CLI collector must leave a live writer's store untouched, even during startup."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(db)
    monkeypatch.setattr(snapshot_collector, "production_context", lambda: ctx)
    for key in (snapshot_collector.SNAPSHOT_MODE_ENV, snapshot_collector.SNAPSHOT_COLLECTOR_ENV, "GIT_OPTIONAL_LOCKS"):
        monkeypatch.delenv(key, raising=False)
    starts = []

    async def collect(self: SnapshotCollector) -> None:
        starts.append(self.db_path)
        self._emit_heartbeat(force=True)

    monkeypatch.setattr(SnapshotCollector, "run_once", collect)
    now = time.time()
    try:
        for age in (0, snapshot_collector._STALE_HEARTBEAT_S + 1):
            writer.write_heartbeat(pid=os.getppid(), started_at=now - 1000, heartbeat_at=now - age,
                                   cycle_count=7, rss_bytes=1, cpu_seconds=0)
            if checkpointed:
                writer.close()
            before = {p: p.read_bytes() for p in db.parent.iterdir() if not p.name.endswith("-shm")}
            result = snapshot_collector.main(["--once", "--db", str(db)])
            if not age:
                assert result != 0 and "collector_already_running" in caplog.text
                assert not starts
                assert before == {p: p.read_bytes() for p in db.parent.iterdir() if not p.name.endswith("-shm")}
            else:
                assert result == 0 and starts == [db]
                reader = SnapshotStoreReader(db)
                try:
                    assert reader.read_heartbeat().pid == os.getpid()
                finally:
                    reader.close()
    finally:
        writer.close()


def test_collector_excludes_concurrent_start_before_first_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(snapshot_collector, "production_context", lambda: ctx)
    for key in (snapshot_collector.SNAPSHOT_MODE_ENV, snapshot_collector.SNAPSHOT_COLLECTOR_ENV, "GIT_OPTIONAL_LOCKS"):
        monkeypatch.delenv(key, raising=False)
    args = SimpleNamespace(once=True, db=None, concurrency=1)
    starts = []

    async def collect(self: SnapshotCollector) -> None:
        starts.append(self.db_path)
        if len(starts) == 1:
            assert await snapshot_collector._run_cli(args) != 0

    monkeypatch.setattr(SnapshotCollector, "run_once", collect)
    assert asyncio.run(snapshot_collector._run_cli(args)) == 0
    assert starts == [snapshot_db_path(ctx)]


def test_embedded_collector_subprocess_restarts_after_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: crashed embedded collector child leaving snapshots permanently stale without respawn."""
    ctx = fixture_context(tmp_path)
    spawns: list[int] = []
    respawned: asyncio.Event | None = None

    def fake_spawn(self: CollectorSubprocess) -> Any:
        import subprocess

        spawns.append(len(spawns) + 1)
        if len(spawns) == 1:
            return subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
        if respawned is not None:
            respawned.set()
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    monkeypatch.setattr(CollectorSubprocess, "_spawn", fake_spawn)
    monkeypatch.setattr("lu_machinery.api.snapshot_collector._EMBEDDED_BACKOFF_S", (0.05,))

    async def _exercise() -> int:
        nonlocal respawned
        respawned = asyncio.Event()
        sup = CollectorSubprocess(ctx)
        await sup.start()
        try:
            await asyncio.wait_for(respawned.wait(), timeout=5.0)
            return sup.restarts
        finally:
            await sup.stop()

    restarts = asyncio.run(_exercise())
    assert len(spawns) >= 2
    assert restarts >= 1
    assert telemetry_router._process_report_snapshot is not None


@pytest.mark.usefixtures("public_registry")
def test_hung_prep_step_does_not_block_other_specs_or_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hung collector prep step blocking other specs, waves, and heartbeat emission."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())
    release_prep = threading.Event()
    prep_entered = threading.Event()

    def blocked_issues() -> Any:
        prep_entered.set()
        release_prep.wait(timeout=5.0)
        return None

    monkeypatch.setattr(planning, "collect_issues", blocked_issues)
    monkeypatch.setattr(api_main, "_sample_host_load", lambda _ctx: None)
    monkeypatch.setattr(snapshot_collector, "load_fleet_repos", lambda: {})

    selected = (
        SNAPSHOT_SPECS_BY_KEY["worktrees"],
        SNAPSHOT_SPECS_BY_KEY["model-stats:planning"],
        SNAPSHOT_SPECS_BY_KEY["releases:v1:p1"],
    )
    collector = SnapshotCollector(
        ctx, db_path=db, specs=selected, concurrency=2,
        include_metrics=False, prep_timeout_override_s=0.1,
    )
    try:
        asyncio.run(collector.run_once())
    finally:
        release_prep.set()
        collector.close()

    assert prep_entered.is_set()
    reader = SnapshotStoreReader(db)
    try:
        assert reader.read_snapshot("worktrees") is not None
        assert reader.read_snapshot("releases:v1:p1") is not None
        assert reader.read_heartbeat() is not None
        statuses = {s.key: s for s in reader.read_statuses()}
        assert statuses["prep:planning"].state == "timeout"
    finally:
        reader.close()


def test_metrics_timeout_keeps_in_flight_guard_without_thread_pileup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: repeated collect_metrics timeouts leaking duplicate worker threads."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    release = threading.Event()
    calls = 0

    def slow_metrics(_ctx: Any) -> tuple[bytes, bytes]:
        nonlocal calls
        calls += 1
        release.wait(timeout=5.0)
        return b"", b""

    monkeypatch.setattr(snapshot_collector, "_collect_prometheus_metrics", slow_metrics)
    collector = SnapshotCollector(
        ctx, db_path=db, specs=(), include_metrics=True, metrics_timeout_s=0.05,
    )

    async def _run() -> list[bool]:
        collector.writer.open()
        outcomes = [await collector.collect_metrics() for _ in range(5)]
        release.set()
        return outcomes

    try:
        outcomes = asyncio.run(_run())
    finally:
        release.set()
        collector.close()

    assert outcomes == [False, False, False, False, False]
    assert calls == 1


def test_collector_runs_host_load_sampling_and_repo_leftovers_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: snapshot mode silently dropping host-load sampling and fleet git leftovers metrics."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    host_load_calls: list[Any] = []
    leftovers_repos: list[str] = []

    monkeypatch.setattr(api_main, "_sample_host_load", lambda c: host_load_calls.append(c))
    monkeypatch.setattr(snapshot_collector, "load_fleet_repos", lambda: {"machinery": object()})

    async def fake_leftovers(*, ctx: Any, repo: str, _swr_response: Any) -> None:
        leftovers_repos.append(repo)

    monkeypatch.setattr(git_hygiene_router, "_repo_leftovers_swr", fake_leftovers)

    collector = SnapshotCollector(
        ctx, db_path=db, specs=(SNAPSHOT_SPECS_BY_KEY["worktrees"],),
        concurrency=1, include_metrics=False,
    )
    try:
        asyncio.run(collector.run_once())
    finally:
        collector.close()

    assert len(host_load_calls) == 1
    assert leftovers_repos == ["machinery"]


def test_filtered_fallthrough_queries_succeed_in_snapshot_mode(tmp_path: Path) -> None:
    """Defect class: filtered fall-through queries returning 503 or staying frozen after the first refresh,
    or failing with 422 from a hardcoded absolute timestamp inside a sliding validation window."""
    ctx = fixture_context(tmp_path)
    counts = {"workers": 0, "active": 0, "process": 0}
    # process-report validates until within [now - 7d, now]; keep 1h margin inside the window.
    process_until = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _wrap_compute(snap: Any, key: str) -> None:
        orig = snap.compute

        def _counted() -> Any:
            counts[key] += 1
            return orig()

        snap.compute = _counted

    w_snap = fleet_workers_router.workers_snapshot(ctx)
    a_snap = delegate_router.active_snapshot(ctx)
    p_snap = telemetry_router._process_report_snapshot(ctx)
    _wrap_compute(w_snap, "workers")
    _wrap_compute(a_snap, "active")
    _wrap_compute(p_snap, "process")

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        # Round 1: cold on-demand refresh succeeds.
        assert client.get("/api/fleet/workers/v1?host_id=host-teacher").status_code == 200
        assert client.get(f"/api/telemetry/v1/process-report?until={process_until}").status_code == 200
        assert client.get("/api/delegate/active?view=other").status_code == 200
        assert counts == {"workers": 1, "active": 1, "process": 1}

        # Round 2 within interval reuses cached snapshot without redundant recomputation.
        assert client.get("/api/fleet/workers/v1?host_id=host-teacher").status_code == 200
        assert client.get("/api/delegate/active?view=other").status_code == 200
        assert counts == {"workers": 1, "active": 1, "process": 1}

        # Age all three snapshots past their configured intervals; next reads MUST recompute.
        for snap in (w_snap, a_snap, p_snap):
            assert snap._entry is not None
            snap._entry = (snap._entry[0] - (snap.interval + 60.0), snap._entry[1])

        # Concurrent readers hitting the stale snapshot coalesce into one refresh under the lock.
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(client.get, "/api/fleet/workers/v1?host_id=host-teacher") for _ in range(6)]
            worker_resps = [f.result(timeout=10.0) for f in futs]
        assert all(r.status_code == 200 for r in worker_resps)
        assert all(float(r.headers["X-Snapshot-Age-S"]) < 30.0 for r in worker_resps)

        r_proc2 = client.get(f"/api/telemetry/v1/process-report?until={process_until}")
        assert r_proc2.status_code == 200
        r_active2 = client.get("/api/delegate/active?view=other")
        assert r_active2.status_code == 200
        assert float(r_active2.headers["X-Snapshot-Age-S"]) < 30.0
        assert counts == {"workers": 2, "active": 2, "process": 2}


@pytest.mark.usefixtures("public_registry")
def test_visibility_gate_enforces_pr_evidence_age_not_snapshot_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: serving public titles/metrics past 210 s of PR evidence age because snapshot collected_at is fresh."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    base_now = time.time()
    evidence_ts = datetime.fromtimestamp(base_now - 200.0, tz=UTC).isoformat().replace("+00:00", "Z")
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading(evidence_ts))
    fresh_ts = datetime.fromtimestamp(base_now, tz=UTC).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        milestones_router,
        "collect_milestones",
        lambda confirmed=frozenset(): {
            "status": "ok",
            "observed_at": fresh_ts,
            "_confirmed_public_pairs": confirmed,
            "repositories": [
                {
                    "key": "kubedojo-labs",
                    "repository": "kube-dojo/kubedojo-labs",
                    "status": "ok",
                    "private": False,
                    "observed_at": fresh_ts,
                    "milestones": [{"title": "MARKER-MILESTONE", "issues": []}],
                }
            ],
        },
    )
    monkeypatch.setattr(
        milestones_router,
        "collect_history",
        lambda confirmed=frozenset(): {
            "status": "ok",
            "reason": None,
            "observed_at": fresh_ts,
            "utc_day": datetime.fromtimestamp(base_now, tz=UTC).date().isoformat(),
            "_confirmed_public_pairs": confirmed,
            "repositories": [],
        },
    )
    monkeypatch.setattr(api_main, "_sample_host_load", lambda _ctx: None)
    monkeypatch.setattr(snapshot_collector, "load_fleet_repos", lambda: {})
    monkeypatch.setattr(
        snapshot_collector,
        "_collect_prometheus_metrics",
        lambda _ctx: (b"lu_public_series 1.0\n", b"lu_local_series 2.0\n"),
    )

    collector = SnapshotCollector(
        ctx, db_path=db, specs=(SNAPSHOT_SPECS_BY_KEY["milestones:default"],),
        concurrency=1, include_metrics=True,
    )
    try:
        asyncio.run(collector.run_once())
    finally:
        collector.close()

    reader = SnapshotStoreReader(db)
    try:
        ms_rec = reader.read_snapshot("milestones:default")
        metrics_rec = reader.read_snapshot(METRICS_PUBLIC_KEY)
        assert ms_rec is not None
        assert metrics_rec is not None
        assert b"MARKER-MILESTONE" in ms_rec.body

        req = Request({"type": "http", "method": "GET", "path": "/api/milestones", "headers": [], "query_string": b""})
        # At +5 s after collection (PR evidence age ~205 s <= 210 s), response is 200 and strips internal headers.
        resp_ok = build_snapshot_response(req, SNAPSHOT_SPECS_BY_KEY["milestones:default"], ms_rec, now=base_now + 5.0)
        assert resp_ok.status_code == 200
        assert b"MARKER-MILESTONE" in resp_ok.body
        assert "x-snapshot-visibility-observed-at" not in {k.lower() for k in resp_ok.headers}
        assert visibility_is_current(metrics_rec, 5.0, now=base_now + 5.0) is True

        # At +15 s after collection (snapshot age only 15 s, but PR evidence age ~215 s > 210 s), MUST fail closed!
        resp_expired = build_snapshot_response(
            req, SNAPSHOT_SPECS_BY_KEY["milestones:default"], ms_rec, now=base_now + 15.0,
        )
        assert resp_expired.status_code == 503
        assert b"MARKER-MILESTONE" not in resp_expired.body
        assert visibility_is_current(metrics_rec, 15.0, now=base_now + 15.0) is False
    finally:
        reader.close()


@pytest.mark.usefixtures("public_registry")
def test_pull_requests_prep_waits_synchronously_and_stores_current_cycle_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: async warm_pull_requests storing a previous cycle's PR reading and causing 210 s 503 storms."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    # Seed an 115 s old PR cache entry (under 120 s TTL, which async warm_pull_requests would skip!).
    old_ts = (datetime.now(UTC) - timedelta(seconds=115)).isoformat().replace("+00:00", "Z")
    pr_key = git_hygiene_router._pull_requests_cache_key(ctx)
    state_helpers.cache_set(
        pr_key,
        {"status": "ok", "reason": None, "observed_at": old_ts, "repositories": []},
    )

    events: list[str] = []
    fresh_ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def fake_compute_prs(_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
        events.append("pr_start")
        events.append("pr_end")
        return _public_reading(fresh_ts)

    def fake_collect_milestones(confirmed: Any = frozenset()) -> dict[str, Any]:
        events.append("milestones")
        return {
            "status": "ok",
            "observed_at": fresh_ts,
            "_confirmed_public_pairs": confirmed,
            "repositories": [],
        }

    def fake_collect_history(confirmed: Any = frozenset()) -> dict[str, Any]:
        return {
            "status": "ok",
            "reason": None,
            "observed_at": fresh_ts,
            "utc_day": datetime.now(UTC).date().isoformat(),
            "_confirmed_public_pairs": confirmed,
            "repositories": [],
        }

    monkeypatch.setattr(git_hygiene_router, "compute_pull_requests", fake_compute_prs)
    monkeypatch.setattr(milestones_router, "collect_milestones", fake_collect_milestones)
    monkeypatch.setattr(milestones_router, "collect_history", fake_collect_history)
    monkeypatch.setattr(api_main, "_sample_host_load", lambda _ctx: None)
    monkeypatch.setattr(snapshot_collector, "load_fleet_repos", lambda: {})

    collector = SnapshotCollector(
        ctx,
        db_path=db,
        specs=(SNAPSHOT_SPECS_BY_KEY["git:pull-requests"], SNAPSHOT_SPECS_BY_KEY["milestones:default"]),
        concurrency=2,
        include_metrics=False,
    )
    try:
        asyncio.run(collector.run_once())
    finally:
        collector.close()

    # PR prep ran synchronously to completion strictly BEFORE milestones prep.
    assert events == ["pr_start", "pr_end", "milestones"]
    reader = SnapshotStoreReader(db)
    try:
        pr_rec = reader.read_snapshot("git:pull-requests")
        assert pr_rec is not None
        assert json.loads(pr_rec.body)["observed_at"] == fresh_ts
        assert json.loads(pr_rec.body)["observed_at"] != old_ts
    finally:
        reader.close()


@pytest.mark.usefixtures("public_registry")
def test_milestones_history_and_milestones_respect_configured_cadences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: collector forcing hourly milestone history (or 5 min milestones) on every 120 s cycle."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    calls = {"prs": 0, "milestones": 0, "history": 0}
    milestones_status = "ok"

    def fake_compute_prs(_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
        calls["prs"] += 1
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        return _public_reading(ts)

    def fake_collect_milestones(confirmed: Any = frozenset()) -> dict[str, Any]:
        calls["milestones"] += 1
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        return {"status": milestones_status, "observed_at": ts, "_confirmed_public_pairs": confirmed, "repositories": []}

    def fake_collect_history(confirmed: Any = frozenset()) -> dict[str, Any]:
        calls["history"] += 1
        now_dt = datetime.now(UTC)
        return {
            "status": "ok",
            "reason": None,
            "observed_at": now_dt.isoformat().replace("+00:00", "Z"),
            "utc_day": now_dt.date().isoformat(),
            "_confirmed_public_pairs": confirmed,
            "repositories": [],
        }

    monkeypatch.setattr(git_hygiene_router, "compute_pull_requests", fake_compute_prs)
    monkeypatch.setattr(milestones_router, "collect_milestones", fake_collect_milestones)
    monkeypatch.setattr(milestones_router, "collect_history", fake_collect_history)
    monkeypatch.setattr(api_main, "_sample_host_load", lambda _ctx: None)
    monkeypatch.setattr(snapshot_collector, "load_fleet_repos", lambda: {})
    monkeypatch.setattr(lesson_acceptance, "collect", lambda: {"observed_at": None, "value": None, "reason": "fixture"})

    collector = SnapshotCollector(
        ctx,
        db_path=db,
        specs=(
            SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
            SNAPSHOT_SPECS_BY_KEY["milestones:default"],
            SNAPSHOT_SPECS_BY_KEY["milestones:monitor"],
        ),
        concurrency=2,
        include_metrics=False,
    )
    reader = SnapshotStoreReader(db)
    try:
        for _ in range(3):
            asyncio.run(collector.run_once())
        assert calls == {"prs": 3, "milestones": 1, "history": 1}

        # Aging the history cache entry past HISTORY_REFRESH_SECONDS triggers exactly one new history fetch.
        hist_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones_history")
        with state_helpers._ttl_cache_lock:
            _ts, val = state_helpers._ttl_cache[hist_key]
            state_helpers._ttl_cache[hist_key] = (
                state_helpers._ttl_clock() - (milestones_router.HISTORY_REFRESH_SECONDS + 10.0),
                val,
            )
        asyncio.run(collector.run_once())
        assert calls == {"prs": 4, "milestones": 1, "history": 2}

        # The Monitor record renders more often; its own ticks never start a GitHub collection, however old the caches are.
        with state_helpers._ttl_cache_lock:
            for name in ("milestones", "milestones_history"):
                key = state_helpers.ctx_scoped_ttl_key(ctx, name)
                state_helpers._ttl_cache[key] = (state_helpers._ttl_clock() - 1e6, state_helpers._ttl_cache[key][1])
        scheduled: list[str] = []
        with monkeypatch.context() as patch:
            patch.setattr(milestones_router, "schedule_cache_refresh", lambda key, *_a, **_k: scheduled.append(key))
            asyncio.run(collector._run_prep_wave(3, {"milestones:monitor"}, blocking_history=True))
            assert asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY["milestones:monitor"]))
        assert calls == {"prs": 4, "milestones": 1, "history": 2} and scheduled == []

        # One repository's failed read must not hide what else the Monitor view learned; the default record keeps its last good one.
        milestones_status = "partial"
        asyncio.run(collector._run_prep_wave(3, {"milestones:default"}, blocking_history=True))
        assert calls == {"prs": 4, "milestones": 2, "history": 3}
        for key, status in (("milestones:monitor", "partial"), ("milestones:default", "ok")):
            asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY[key]))
            record = reader.read_snapshot(key)
            assert record is not None and json.loads(record.body)["status"] == status, key
    finally:
        reader.close()
        collector.close()


def test_a_hanging_lesson_report_does_not_hold_back_its_wave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: one slow loopback report delays every other snapshot of the wave, at startup or later."""
    started, release = threading.Event(), threading.Event()

    def hang(_ctx: Any) -> None:
        started.set()
        release.wait(30)

    monkeypatch.setattr(lesson_acceptance, "refresh_if_due", hang)
    ctx = fixture_context(tmp_path)
    collector = SnapshotCollector(ctx, db_path=snapshot_db_path(ctx), specs=(), concurrency=2, include_metrics=False)

    async def prepare() -> None:
        try:
            for blocking in (True, False):
                await asyncio.wait_for(collector._run_prep_wave(3, {"milestones:monitor"}, blocking_history=blocking), 10)
            assert await asyncio.to_thread(started.wait, 10) and not release.is_set()
        finally:
            release.set()

    try:
        asyncio.run(prepare())
    finally:
        collector.close()


def _monitor_record(status: str, rows: list[dict[str, Any]], **extra: Any) -> tuple[int, dict[str, str], bytes]:
    observed = datetime.now(UTC) - timedelta(seconds=30)
    body = {"status": status, "observed_at": observed.isoformat(), "age_seconds": 30.0, "stale": False, "repositories": rows, **extra}
    headers = milestones_router.snapshot_headers(30.0, milestones_router.FRESHNESS_BOUND_SECONDS, unavailable=status != "ok")
    return 200, {"content-type": "application/json", **headers}, json.dumps(body).encode()


@pytest.mark.usefixtures("public_registry")
def test_a_partial_monitor_record_keeps_healthy_rows_current(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: one repository's failed read drops the newer record, or makes the page treat every healthy row as stale."""
    from tests.api.test_milestones_router import _run_projects_node

    ctx, spec = fixture_context(tmp_path), SNAPSHOT_SPECS_BY_KEY["milestones:monitor"]
    db = snapshot_db_path(ctx)
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())
    healthy = {"key": "a", "repository": "fixture/healthy", "private": False, "status": "ok", "age_seconds": 30.0,
               "stale": False, "milestones": [{"number": 1, "issues_status": "ok", "issues": []}]}
    failed = {**healthy, "key": "b", "repository": "fixture/failed", "status": "unknown", "reason": "github_unavailable"}
    renders = [_monitor_record("ok", [healthy, {**failed, "status": "ok"}]), _monitor_record("partial", [healthy, failed])]
    collector = SnapshotCollector(ctx, db_path=db, specs=(spec,), concurrency=1, include_metrics=False)
    monkeypatch.setattr(collector, "_render_cache_only_milestones", lambda _spec: renders.pop(0))
    reader = SnapshotStoreReader(db)
    try:
        collector.writer.open()
        for _ in range(2):
            assert asyncio.run(collector.collect_one(spec))
        record = reader.read_snapshot(spec.key)
        assert record is not None
        request = Request({"type": "http", "method": "GET", "path": spec.path, "headers": []})
        response = build_snapshot_response(request, spec, record)
    finally:
        reader.close()
        collector.close()
    assert response.status_code == 200 and response.headers["X-Snapshot-State"] == "fresh"
    reading = {"state": response.headers["X-Snapshot-State"], "ageHeader": response.headers["X-Snapshot-Age-S"],
               "boundHeader": response.headers["X-Snapshot-Stale-After-S"], "receivedAt": 5e6}
    page = _run_projects_node(
        f"const data = {bytes(response.body).decode()}, reading = {json.dumps(reading)};\n"
        "const fresh = milestoneFreshness(data, reading, 5e6);\n"
        "assert.equal(fresh.partial, true); assert.equal(fresh.stale, false);\n"
        "assert.deepEqual([...completeMilestoneRepos(data, reading, 5e6)], ['fixture/healthy']);\n"
        "console.log('ok');\n")
    assert page.strip() == "ok"


@pytest.mark.usefixtures("public_registry")
def test_one_pass_collection_saves_the_lesson_report_it_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a report that arrives after the only render of a one-pass run is read and then lost."""
    ctx, spec = fixture_context(tmp_path), SNAPSHOT_SPECS_BY_KEY["milestones:monitor"]
    db, rendered, lessons = snapshot_db_path(ctx), threading.Event(), ["unread"]
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())

    def slow_report(_ctx: Any) -> None:
        assert rendered.wait(10)
        lessons[0] = "read"

    def render(_spec: Any) -> tuple[int, dict[str, str], bytes]:
        response = _monitor_record("ok", [], lessons=lessons[0])
        rendered.set()
        return response

    monkeypatch.setattr(lesson_acceptance, "refresh_if_due", slow_report)
    monkeypatch.setattr(api_main, "_sample_host_load", lambda _ctx: None)
    monkeypatch.setattr(snapshot_collector, "load_fleet_repos", lambda: {})
    collector = SnapshotCollector(ctx, db_path=db, specs=(spec,), concurrency=1, include_metrics=False)
    monkeypatch.setattr(collector, "_render_cache_only_milestones", render)
    reader = SnapshotStoreReader(db)
    try:
        assert asyncio.run(collector.run_once())[spec.key]
        record = reader.read_snapshot(spec.key)
        assert record is not None and json.loads(record.body)["lessons"] == "read"
    finally:
        reader.close()
        collector.close()


def test_cold_start_slow_later_wave_counts_early_wave_next_due_from_wave_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: cold-start delays early-wave or metrics refreshes, or a busy sibling blocks its wave."""
    ctx = fixture_context(tmp_path)
    now_mono = 1000.0
    metrics_calls = 0

    def slow_metrics(_ctx: Any) -> tuple[bytes, bytes]:
        nonlocal now_mono, metrics_calls
        metrics_calls += 1
        if metrics_calls == 1:
            from lu_machinery.api import snapshot_store

            for spec in specs:
                snapshot_store._note_read(snapshot_db_path(ctx), spec.key)
            now_mono += 10.0
        return b"", b""

    fake_time = SimpleNamespace(monotonic=lambda: now_mono, time=time.time, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", fake_time)
    monkeypatch.setattr(snapshot_collector, "_collect_prometheus_metrics", slow_metrics)
    specs = (
        SnapshotSpec("early:due", "/api/early-due", interval_s=30.0, stale_after_s=60.0, timeout_s=5.0, wave=0),
        SnapshotSpec("early:later", "/api/early-later", interval_s=120.0, stale_after_s=240.0, timeout_s=5.0, wave=0),
        SnapshotSpec("late:slow", "/api/late-slow", interval_s=120.0, stale_after_s=240.0, timeout_s=5.0, wave=3),
    )
    calls: dict[str, int] = {"early:due": 0, "early:later": 0, "late:slow": 0}

    async def _exercise() -> None:
        nonlocal now_mono
        early_refreshed, release_early, later_refreshed, late_refreshed, stop_event = (asyncio.Event() for _ in range(5))

        async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            nonlocal now_mono
            calls[spec.key] += 1
            if spec.key == "early:due" and calls[spec.key] == 2:
                early_refreshed.set()
                await release_early.wait()
            elif spec.key == "early:later" and calls[spec.key] == 2:
                later_refreshed.set()
            elif spec.key == "late:slow" and calls[spec.key] == 1:
                now_mono += 50.0
            elif spec.key == "late:slow" and calls[spec.key] == 2:
                late_refreshed.set()
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=True, job_runner=runner)
        run_task = asyncio.create_task(collector.run_forever(stop_event=stop_event))
        try:
            await asyncio.wait_for(early_refreshed.wait(), timeout=2.0)
            assert collector._next_due["early:later"] == 1120.0
            assert collector._next_due["late:slow"] == 1120.0
            assert collector._next_metrics_due == 1000.0 + 2 * snapshot_collector._METRICS_INTERVAL_S
            now_mono = 1130.0
            await asyncio.wait_for(asyncio.gather(late_refreshed.wait(), later_refreshed.wait()), timeout=5.0)
            assert calls == {"early:due": 2, "early:later": 2, "late:slow": 2}
        finally:
            release_early.set()
            stop_event.set()
            await asyncio.wait_for(run_task, timeout=5.0)
            collector.close()

    asyncio.run(_exercise())


def test_collector_wave_reuses_telemetry_read_across_error_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: collecting multiple telemetry:errors hour windows re-scanning the event log once per window."""
    from lu_machinery.api import telemetry_router
    from lu_machinery.telemetry import query as telemetry_query

    ctx = fixture_context(tmp_path)
    open_calls = 0
    orig_open = telemetry_query.open_read

    def counting_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal open_calls
        open_calls += 1
        return orig_open(*args, **kwargs)

    monkeypatch.setattr(telemetry_query, "open_read", counting_open)
    specs = (
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:trusted"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:6h:trusted"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:168h:trusted"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:336h:trusted"],
    )
    collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False)
    try:
        results = asyncio.run(collector.run_once())
        assert all(results.values()), f"expected all error snapshots to succeed: {results}"
        assert open_calls == 1, f"expected 1 shared open_read across wave 1, got {open_calls}"
        assert telemetry_router._active_trusted_wave is None, "trusted wave cache must clear on wave exit"
    finally:
        collector.close()


@pytest.mark.usefixtures("public_registry")
def test_public_wave_does_not_rescan_windows_or_reuse_trusted_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: public windows exhausting the query pool or borrowing a trusted read."""
    from lu_machinery.api import telemetry_router
    from lu_machinery.telemetry import query as telemetry_query

    ctx = fixture_context(tmp_path)
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())
    open_calls = 0
    orig_open = telemetry_query.open_read

    def counting_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal open_calls
        open_calls += 1
        return orig_open(*args, **kwargs)

    monkeypatch.setattr(telemetry_query, "open_read", counting_open)
    specs = (
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:public"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:6h:public"],
    )
    collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False)
    try:
        results = asyncio.run(collector.run_once())
        assert all(results.values()), f"expected both public error snapshots to succeed: {results}"
        assert open_calls == 1, f"expected one confirmed public read, got {open_calls}"
    finally:
        collector.close()

    # Even while a trusted wave cache is active, PUBLIC_CALLER still opens a fresh read every call.
    open_calls = 0
    batch = ctx.roots.batch_state_dir
    with telemetry_router.reuse_wave_reads():
        r1 = telemetry_router._open_read_for_query(batch, telemetry_query.PUBLIC_CALLER, None)
        r2 = telemetry_router._open_read_for_query(batch, telemetry_query.PUBLIC_CALLER, None)
        assert r1 is not r2
        assert open_calls == 2


def test_trusted_wave_cache_is_isolated_per_wave_from_late_loads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a late-finishing load from wave N populating the next wave N+1's trusted cache."""
    from lu_machinery.api import telemetry_router
    from lu_machinery.telemetry import query as telemetry_query

    ctx = fixture_context(tmp_path)
    batch = ctx.roots.batch_state_dir
    wave1_started = threading.Event()
    release_wave1 = threading.Event()
    loads: list[str] = []

    class _StubRead:
        def __init__(self, tag: str) -> None:
            self.tag = tag
            self.all_events: tuple[Any, ...] = ()
            self.events: tuple[Any, ...] = ()
            self.stage_events: tuple[Any, ...] = ()

    def fake_open(_batch: Path, _caller: Any, *, host_id: str | None = None) -> Any:
        idx = len(loads) + 1
        tag = f"load-{idx}"
        loads.append(tag)
        if idx == 1:
            wave1_started.set()
            release_wave1.wait(timeout=5.0)
        return _StubRead(tag)

    monkeypatch.setattr(telemetry_query, "open_read", fake_open)

    late_results: list[Any] = []
    with telemetry_router.reuse_wave_reads():
        t = threading.Thread(
            target=lambda: late_results.append(
                telemetry_router._open_read_for_query(batch, telemetry_query.TRUSTED_CALLER, None)
            )
        )
        t.start()
        assert wave1_started.wait(timeout=5.0)
    # Wave 1 has exited while load-1 is still running; start wave 2 and let load-1 finish first.
    with telemetry_router.reuse_wave_reads():
        release_wave1.set()
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert len(late_results) == 1 and late_results[0].tag == "load-1"
        wave2_read = telemetry_router._open_read_for_query(batch, telemetry_query.TRUSTED_CALLER, None)
        assert wave2_read.tag == "load-2", "late load from wave 1 must not populate wave 2's cache"
    assert telemetry_router._active_trusted_wave is None


@pytest.mark.parametrize("public", [False, True], ids=["trusted", "public"])
def test_ending_wave_releases_query_worker_while_loader_is_stalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, public: bool,
) -> None:
    """Defect class: a timed-out telemetry load strands both query workers after wave exit."""
    from contextvars import copy_context

    from lu_machinery.api.snapshot_store import VisibilityProof
    from lu_machinery.telemetry import query

    proof = VisibilityProof(frozenset(), frozenset(), time.time())
    caller = query.PUBLIC_CALLER if public else query.TRUSTED_CALLER
    started = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    loads = 0

    def stalled_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal loads
        loads += 1
        started.set()
        assert release.wait(timeout=10)
        return SimpleNamespace(all_events=(), events=(), stage_events=())

    def request() -> Any:
        return telemetry_router._run_query(tmp_path, caller, lambda _: {}, None, wave)

    monkeypatch.setattr(query, "open_read", stalled_load)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with telemetry_router.reuse_public_wave_reads(proof) if public else telemetry_router.reuse_wave_reads():
                wave = telemetry_router._public_wave.get() if public else telemetry_router._active_trusted_wave
                assert wave is not None
                loader = pool.submit(copy_context().run, request)
                assert started.wait(timeout=3)
                signal = wave.inflight[(tmp_path, proof.digest) if public else tmp_path]
                wait = signal.wait

                def observe_wait() -> bool:
                    waiting.set()
                    return wait(timeout=8)

                monkeypatch.setattr(signal, "wait", observe_wait)
                follower = pool.submit(copy_context().run, request)
                assert waiting.wait(timeout=3)
            response = follower.result(timeout=3)
            assert response.status_code == 503
            assert json.loads(response.body) == {"detail": "telemetry_unavailable"}
            assert not loader.done()
            # A request queued against the old owner cannot claim the new wave either.
            with telemetry_router.reuse_public_wave_reads(proof) if public else telemetry_router.reuse_wave_reads():
                assert pool.submit(copy_context().run, request).result(timeout=3).status_code == 503
                assert telemetry_router.wave_read_loaded_at() is None
            assert loads == 1
        finally:
            release.set()
        assert loader.result(timeout=3).status_code == (503 if public else 200)


def test_trusted_wave_releases_waiting_spec_as_unavailable_without_losing_last_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled shared load must leave one real query worker free and a typed failure on the waiting job."""
    from lu_machinery.telemetry import query

    ctx = fixture_context(tmp_path)
    spec = SNAPSHOT_SPECS_BY_KEY["telemetry:errors:6h:trusted"]
    collector = SnapshotCollector(ctx, specs=[spec], include_metrics=False)
    reader = SnapshotStoreReader(collector.db_path)
    started, waiting, release = threading.Event(), threading.Event(), threading.Event()
    original = query.open_read

    def stall(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    async def exercise() -> None:
        assert await collector.collect_one(spec)
        good = reader.read_snapshot(spec.key)
        assert good is not None
        monkeypatch.setattr(query, "open_read", stall)
        pool = telemetry_router._query_executor
        root = ctx.roots.batch_state_dir
        with telemetry_router.reuse_wave_reads():
            owner = telemetry_router._active_trusted_wave
            assert owner is not None
            loader = pool.submit(telemetry_router._open_read_for_query, root, query.TRUSTED_CALLER, None, owner)
            assert await asyncio.to_thread(started.wait, 3)
            signal = owner.inflight[root]
            wait = signal.wait

            def observe_wait() -> bool:
                waiting.set()
                return wait(8)

            monkeypatch.setattr(signal, "wait", observe_wait)
            follower = asyncio.create_task(collector.collect_one(spec))
            assert await asyncio.to_thread(waiting.wait, 3)
        assert not await asyncio.wait_for(follower, 3)
        assert not loader.done()
        assert reader.read_snapshot(spec.key) == good
        status = next(s for s in reader.read_statuses() if s.key == spec.key)
        assert (status.state, status.last_error, status.consecutive_failures) == ("unavailable", "telemetry_unavailable", 1)
        monkeypatch.setattr(query, "open_read", original)
        with telemetry_router.reuse_wave_reads():
            assert await asyncio.wait_for(collector.collect_one(spec), 3)
        assert not loader.done()
        release.set()
        loader.result(timeout=3)

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        reader.close()
        collector.close()


def test_collector_clamps_telemetry_snapshot_collected_at_to_wave_read_load_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: shared trusted telemetry wave read understating snapshot age."""
    from lu_machinery.api import telemetry_router

    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    now = time.time()
    earlier = now - 12.0

    monkeypatch.setattr(telemetry_router, "wave_read_loaded_at", lambda: earlier)

    async def runner(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        return 200, {"content-type": "application/json"}, b'{"schema":"telemetry-query.v1","query":"errors"}'

    collector = SnapshotCollector(
        ctx,
        db_path=db,
        specs=(SNAPSHOT_SPECS_BY_KEY["telemetry:errors:6h:trusted"],),
        concurrency=1,
        include_metrics=False,
        job_runner=runner,
    )
    try:
        assert asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY["telemetry:errors:6h:trusted"])) is True
        reader = SnapshotStoreReader(db)
        try:
            rec = reader.read_snapshot("telemetry:errors:6h:trusted")
            assert rec is not None
            assert rec.collected_at <= earlier + 0.01
        finally:
            reader.close()
    finally:
        collector.close()


def test_real_jobs_do_not_rescan_or_serve_replaced_task_versions(tmp_path, monkeypatch):
    """Catch private full scans, warm re-parses and stale answers after same-size task replacement."""
    import os
    from collections import Counter

    from lu_machinery.api import fleet_workers_collect, lane_health, project_state_router
    from lu_machinery.common import task_store_paths
    from lu_machinery.fleet import prepaid_status
    from lu_machinery.orchestration import task_record_store

    ctx = fixture_context(tmp_path)
    root = ctx.roots.batch_state_dir / "tasks"
    archive = root / task_record_store.ARCHIVE_DIR_NAME
    archive.mkdir(parents=True)
    now = datetime.now(UTC)
    record = dict(schema_version=2, status="done", agent="codex", mode="read-only", repository="org/repo",
                  model="gpt-6.2-sol", started_at=now.isoformat(), finished_at=now.isoformat())
    changed = root / "changed.json"
    stable = root / "stable.json"
    historical = archive / "historical.json"
    for path in (changed, stable, historical):
        path.write_text(json.dumps({**record, "task_id": path.stem}))
    (root / "stable.write-boundary.json").write_text("{}")
    directories = {p.stat().st_ino: p for p in (root, archive)}
    scans, parses = Counter(), Counter()
    scan_times = []
    scandir, listdir, parse = os.scandir, os.listdir, task_record_store.parse_task_record

    def count_listing(path):
        if isinstance(path, int):
            directory = directories.get(os.fstat(path).st_ino)
        else:
            directory = Path(path) if isinstance(path, (str, Path)) else None
        if directory in (root, archive):
            scans[directory] += 1
            if directory == root:
                scan_times.append(time.time())

    def counted_scandir(path="."):
        count_listing(path)
        return scandir(path)

    def counted_listdir(path="."):
        count_listing(path)
        return listdir(path)

    def counted_parse(path, *args, **kwargs):
        if path.parent in (root, archive):
            parses[path] += 1
        return parse(path, *args, **kwargs)

    def local_document(_host):
        return {"workers": fleet_workers_collect.collect_local_workers_for_reporter(tasks_dir=root)}

    monkeypatch.setattr(project_state_router, "collect_local_document", local_document)
    monkeypatch.setattr(project_state_router, "_LOCAL_DOCUMENT_CACHE", {})

    def git_read():
        runs = git_hygiene_router._task_runs(root, {"changed"})
        assert runs["changed"][0]["repository"] == "org/repo"
        return git_hygiene_router._recorded_task_reference(root, "stable", frozenset({"org/repo"}))

    async def additional_readers():
        # The detached orient and reporter jobs start native threads. A lost
        # context there can silently do thousands of reads outside the pass.
        state = api_main._OrientState()
        for key, read in (
            ("delegate", lambda: api_main._collect_delegate_orient_data(ctx)),
            ("capacity", lambda: lane_health.scan_lane_health(root, now=now)),
        ):
            worker = api_main._schedule_detached_orient_refresh(key, read, state, collect_slot=False)
            worker.join(timeout=5)
            assert not worker.is_alive() and not state.errors
        assert state.values["capacity"][0].observed
        assert len(state.values["delegate"][0]["recent"]) == 3
        project_state_router._schedule_local_document_refresh("fixture")
        with project_state_router._LOCAL_DOCUMENT_LOCK:
            reporter = project_state_router._LOCAL_DOCUMENT_REFRESH_THREADS.get("fixture")
        if reporter:
            reporter.join(timeout=5)
            assert not reporter.is_alive()
        assert project_state_router._LOCAL_DOCUMENT_CACHE.pop("fixture").document == {"workers": []}
        key = f"git-{root}"
        state_helpers.cache_invalidate(key)
        assert state_helpers.cache_get_or_refresh(key, 1, git_read, wait_s=5) == ("stable", 0.0)
        prepaid_status.api_credit_cycle_spends(root, {("codex", "api"): now.date()}, now=now)
        prepaid_status.codex_api_credit_estimate(root, now=now, environ={})

    async def skip_host_sample():
        pass

    keys = ("delegate:active", "fleet:workers", "delegate:recent", "delegate:tasks:all:500", "runtime:routing")
    collector = SnapshotCollector(ctx, specs=[SNAPSHOT_SPECS_BY_KEY[key] for key in keys], include_metrics=False)
    reader = SnapshotStoreReader(collector.db_path)
    monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", additional_readers)
    monkeypatch.setattr(collector, "_run_host_load_sample", skip_host_sample)
    monkeypatch.setattr(os, "scandir", counted_scandir)
    monkeypatch.setattr(os, "listdir", counted_listdir)
    monkeypatch.setattr(task_record_store, "parse_task_record", counted_parse)

    async def collect():
        try:
            for model in ("gpt-6.2-sol", "gpt-6.1-sol"):
                if scans:
                    old = changed.stat()
                    replacement = root / "replacement.tmp"
                    replacement.write_text(json.dumps({**record, "task_id": changed.stem, "model": model}))
                    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
                    assert replacement.stat().st_size == old.st_size
                    replacement.replace(changed)
                    scans.clear()
                    parses.clear()
                result = await collector.run_once()
                assert all(result[key] for key in keys), result
                assert scans == {root: 1, archive: 1}
                cold = model == record["model"]
                assert parses == ({changed: 1, stable: 1, historical: 1} if cold else {changed: 1})
                assert str(root) not in delegate_router._DIRECTORY_TASK_STATE_CACHE
                assert str(root) not in fleet_workers_collect._SETTLED_TASK_STAMPS
                for path in (changed, stable, historical):
                    assert str(path) not in delegate_router._TASK_STATE_CACHE
                    assert str(path) not in task_store_paths._record_cache
                snapshot = reader.read_snapshot("delegate:tasks:all:500")
                assert snapshot is not None
                assert snapshot.collected_at <= scan_times[-1]  # later waves cannot redate old data
                tasks = {item["task_id"]: item["model"] for item in json.loads(snapshot.body)["tasks"]}
                assert tasks == {"changed": model, "stable": record["model"], "historical": record["model"]}
        finally:
            reader.close()
            collector.close()
            await ctx.runtime.close_resources()

    asyncio.run(collect())


def test_inventory_refuses_link_escape_and_mid_read_replacement(tmp_path, monkeypatch):
    """A symlink or a changed inode must never yield a foreign, mixed or previously cached record."""
    import os

    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex, read_monitor_task

    root = tmp_path / "tasks"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"task_id":"outside","status":"running"}')
    link = root / "outside.json"
    link.symlink_to(outside)
    victim = root / "victim.json"
    victim.write_text('{"task_id":"victim","status":"running"}')
    replacement = tmp_path / "replacement"
    replacement.write_text('{"task_id":"victim","status":"done"}')
    original = victim.stat().st_ino
    fstat = os.fstat

    def switch_inode(fd):
        info = fstat(fd)
        if info.st_ino == original and replacement.exists():
            replacement.replace(victim)
        return info

    monkeypatch.setattr(os, "fstat", switch_inode)
    index = CollectorTaskIndex(root, snapshot_collector._project_task)
    for cycle in range(2):
        batch = CollectorTaskBatch(index)
        with batch.use():
            listing = batch.directories()[root]
            assert link in listing.failures
            with pytest.raises(OSError):
                read_monitor_task(link, tasks_dir=root)
            if cycle == 0:
                assert victim in listing.failures
                with pytest.raises(OSError):
                    read_monitor_task(victim, tasks_dir=root)
            else:
                assert read_monitor_task(victim, tasks_dir=root)["status"] == "done"


def test_warm_inventory_does_not_rebuild_paths_of_unchanged_tasks(tmp_path):
    """Catch per-file path rebuilding, which made each warm scan of a large archive cost seconds of processor time."""
    from lu_machinery.common.task_store_paths import CollectorTaskIndex
    from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME

    archive = tmp_path / ARCHIVE_DIR_NAME
    archive.mkdir()
    for path in (tmp_path / "hot.json", tmp_path / "gone.json", archive / "old.json"):
        path.write_text(json.dumps({"task_id": path.stem, "status": "done"}))
    index = CollectorTaskIndex(tmp_path, snapshot_collector._project_task)
    first = index.refresh()
    (tmp_path / "gone.json").unlink()
    (tmp_path / "hot.json").write_text('{"task_id":"hot","status":"running"}')
    second = index.refresh()

    for directory, names in ((tmp_path, ["hot.json"]), (archive, ["old.json"])):
        assert [path.name for path in second[directory].files] == names
        before = {path.name: path for path in first[directory].files}
        assert all(path is before[path.name] for path in second[directory].files)
    assert second[tmp_path].files[tmp_path / "hot.json"].data["status"] == "running"
    assert second[archive].files[archive / "old.json"] is first[archive].files[archive / "old.json"]


def test_inventory_stalled_or_failed_leader_does_not_poison_next_cycle(tmp_path):
    """A stuck leader must not strand followers or pin failed state into the next batch."""
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    index = CollectorTaskIndex(tmp_path, snapshot_collector._project_task)
    batch = CollectorTaskBatch(index)
    entered, release = threading.Event(), threading.Event()

    def stalled():
        entered.set()
        assert release.wait(5)
        raise OSError("listing failed")

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        leader = pool.submit(batch.once, "tasks", stalled)
        try:
            assert entered.wait(3)
            with pytest.raises(TimeoutError):
                batch.once("tasks", index.refresh, timeout=0.01)
        finally:
            release.set()
        with pytest.raises(OSError, match="listing failed"):
            leader.result(timeout=3)
    with pytest.raises(OSError, match="listing failed"):
        batch.directories()
    assert not CollectorTaskBatch(index).directories()[tmp_path].failures


def test_task_inventory_reads_credit_pools_once_and_reprojects_on_membership_change(tmp_path, monkeypatch):
    """Catch a full price-config read per task and stale billing evidence after a pool override."""
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, read_monitor_task
    from lu_machinery.fleet import prepaid_status
    from lu_machinery.orchestration import task_record_store

    ctx = fixture_context(tmp_path)
    root = ctx.roots.batch_state_dir / "tasks"
    archive = root / task_record_store.ARCHIVE_DIR_NAME
    archive.mkdir(parents=True)
    paths = (root / "hot.json", archive / "old.json", archive / "other.json")
    for path in paths:
        path.write_text(json.dumps({
            "schema_version": 2, "task_id": path.stem, "agent": "codex", "status": "done",
            "codex_account": path.stem, "usage": {"input_tokens": 17},
        }))
    loads = parses = 0
    members = frozenset({"hot", "old"})
    parse = task_record_store.parse_task_record

    def counted_parse(path, *args, **kwargs):
        nonlocal parses
        if path in paths:
            parses += 1
        return parse(path, *args, **kwargs)

    def prices():
        nonlocal loads
        loads += 1
        return SimpleNamespace(credit_pool_accounts={"codex": {"api": members}})

    collector = SnapshotCollector(ctx, specs=(), include_metrics=False)
    monkeypatch.setattr(prepaid_status, "load_model_prices", prices)
    monkeypatch.setattr(task_record_store, "parse_task_record", counted_parse)
    try:
        for expected, cold in ((members, True), (members, False), (frozenset({"other"}), True)):
            members = expected
            loads = parses = 0
            with CollectorTaskBatch(collector._task_index).use():
                assert delegate_router.list_delegate_tasks(ctx=ctx)["total"] == len(paths)
                assert delegate_router.recent_finished_tasks(ctx=ctx)["total"] == len(paths)
                metered = {path.stem for path in paths if read_monitor_task(path, tasks_dir=root).get("usage")}
                assert metered == expected
                assert loads == 1
                assert parses == (len(paths) if cold else 0)
    finally:
        collector.close()


def test_task_projection_preserves_privacy_admission_and_billing_evidence(tmp_path):
    """Trimming task payloads must not leak a reason, drop owner priority, alter a refusal or lose a metered run."""
    from lu_machinery.api import runtime_router
    from lu_machinery.fleet import prepaid_status

    now = datetime.now(UTC)
    repos = {"open": SimpleNamespace(slugs=("org/open",), authorized_visibility="public")}
    base = {
        "schema_version": 2, "task_id": "metered", "agent": "codex", "mode": "workspace-write",
        "model": "gpt-6.2-sol", "started_at": now.isoformat(), "finished_at": now.isoformat(),
        "status": "done", "repo": "open", "ticket": "org/open#123", "codex_account": "api",
        "usage": {"input_tokens": 1000, "cached_input_tokens": 100, "output_tokens": 300},
        "prompt": "not for the index", "options": {"command": "not for the index"},
        "admission": {"admitted": True, "meter": "codex:a", "failures": ["not for the index"]},
    }
    source = tmp_path / "metered.json"
    assert prepaid_status._codex_api_run_cost(base) is not None
    for changes in (
        {}, {"options": {"data_class": "private"}}, {"ticket_source_private": True},
        {"priority": "owner", "priority_reason": "not for the index"},
        {"options": {"repository": "org/unknown"}}, {"require_review_verdict": True, "review_risk": "critical"},
        {"status": "failed", "never_started_reason": "admission_capacity", "requested_task_id": "requested",
         "launch_mode": "subprocess", "admission": {"admitted": False, "meter_defer": "cadence"}},
        {"admission": {"admitted": True, "limits_hit": [], "proc_available": True, "load_per_cpu": 0.5}},
        {"status": "failed", "never_started_reason": "admission_capacity", "requested_task_id": "requested",
         "admission": {"admitted": False, "limits_hit": ["host_reading"], "load_defer": "unavailable"}},
    ):
        full = {**base, **changes}
        compact = snapshot_collector._project_task(full)
        assert "not for the index" not in json.dumps(compact)
        assert delegate_router._task_summary(source, compact) == delegate_router._task_summary(source, full)
        assert prepaid_status._credit_run(source, compact) == prepaid_status._credit_run(source, full)
        actual = runtime_router._routing_decision(compact, now=now, repos=repos)
        assert actual == runtime_router._routing_decision(full, now=now, repos=repos)
        if "options" in changes or "ticket_source_private" in changes:
            assert actual["ticket"] is None


def test_task_projection_keeps_what_the_coordinator_shift_report_reads():
    """Catch a shift losing its tokens, CPU time, peak memory or handoff state in the inventory, or every worker
    regaining its usage."""
    from lu_machinery.dispatcher.store import HANDOFF_RECEIPT_KEY

    turn = {
        "task_id": "turn", "run_nonce": "a" * 32, "agent": "claude", "model": "claude-opus-5-5", "status": "no_deliverable",
        "requested_at": "2026-12-17T07:59:00+00:00", "no_deliverable_reason": "orchestrator_handoff:receipt",
        "orchestrator": {"stream": "epic:1", "prompt": "not for the index"},
        "usage": {"input_tokens": 7, "output_tokens": 3},
        "worker_cpu_usage_usec": 5, "worker_memory_peak_bytes": 2**30,
        HANDOFF_RECEIPT_KEY: {"outcome": "handoff", "handoff_ref": "not for the index"},
    }
    compact = snapshot_collector._project_task(turn)
    assert "not for the index" not in json.dumps(compact)
    for field in ("requested_at", "no_deliverable_reason", "usage", "worker_cpu_usage_usec", "worker_memory_peak_bytes"):
        assert compact[field] == turn[field]
    assert compact[HANDOFF_RECEIPT_KEY] == {"outcome": "handoff"} and compact["orchestrator"] == {"stream": "epic:1"}
    worker = {key: value for key, value in turn.items() if key != "orchestrator"}
    assert not {"usage", "worker_cpu_usage_usec", "worker_memory_peak_bytes"} & snapshot_collector._project_task(worker).keys()


def _coordinator_fixture(tasks: Path, day: datetime) -> None:
    """One reporting day with every record shape the coordinator shift report distinguishes."""
    from lu_machinery.dispatcher.store import HANDOFF_RECEIPT_KEY
    from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME

    def at(hour: int, minute: int = 0) -> str:
        return day.replace(hour=hour, minute=minute, second=0, microsecond=0).isoformat()

    def turn(task_id: str, nonce: str, **fields: Any) -> dict[str, Any]:
        return {"schema_version": 2, "task_id": task_id, "run_nonce": nonce * 32, "agent": "codex",
                "model": "gpt-6.2-sol", "resolved_model": "gpt-6.2-sol", "resolved_model_known": True,
                "mode": "workspace-write", "status": "done", "started_at": at(8), "finished_at": at(10),
                "orchestrator": {"stream": "epic:1"}, "prompt": "never needed by a report", **fields}

    records = {
        "turn-done.json": turn("turn-done", "a", usage={"input_tokens": 2000, "cached_input_tokens": 500,
                                                         "output_tokens": 100}),
        # The same receipt archived again collapses; a different one makes the shift ambiguous.
        f"{ARCHIVE_DIR_NAME}/turn-done.20261218T001600Z.archived.json": turn(
            "turn-done", "a", usage={"input_tokens": 2000, "cached_input_tokens": 500, "output_tokens": 100}),
        "turn-conflict.json": turn("turn-conflict", "b", usage={"input_tokens": 100, "output_tokens": 50}),
        f"{ARCHIVE_DIR_NAME}/turn-conflict.20261217T070100Z.archived.json": turn(
            "turn-conflict", "b", usage={"input_tokens": 999, "output_tokens": 50}),
        "turn-handoff.json": turn("turn-handoff", "c", status="no_deliverable", agent="claude",
                                  model="claude-opus-5-5", resolved_model="claude-opus-5-5",
                                  no_deliverable_reason="orchestrator_handoff:receipt",
                                  usage={"input_tokens": 500, "cache_read_input_tokens": 500, "output_tokens": 100}),
        "turn-receipt.json": turn("turn-receipt", "d", status="no_deliverable",
                                  **{HANDOFF_RECEIPT_KEY: {"outcome": "handoff"}}),
        "turn-failed.json": turn("turn-failed", "e", status="no_deliverable",
                                 no_deliverable_reason="orchestrator_handoff_receipt_missing"),
        "turn-requested.json": {**turn("turn-requested", "f", status="running"), "started_at": None,
                                "finished_at": None, "requested_at": at(20)},
        "turn-unknown-model.json": turn("turn-unknown-model", "0", resolved_model_known=False, model="made-up"),
        # A merged delivery reaches its shift through a parent that is itself a worker.
        "lead.json": {"schema_version": 2, "task_id": "lead", "run_nonce": "1" * 32, "agent": "claude",
                      "status": "done", "mode": "workspace-write", "parent_task_id": "turn-done",
                      "parent_run_nonce": "a" * 32, "parent_stream": "epic:1"},
        "worker.json": {"schema_version": 2, "task_id": "worker", "run_nonce": "2" * 32, "agent": "claude",
                        "status": "done", "mode": "workspace-write", "parent_task_id": "lead",
                        "parent_run_nonce": "1" * 32, "delivery_prs": ["org/open#7"], "delivery_pr": 7,
                        "delivery_merge_sha": "c" * 40, "options": {"repository": "org/open", "command": "x"}},
        "reviewer.json": {"schema_version": 2, "task_id": "reviewer", "run_nonce": "3" * 32, "agent": "codex",
                          "status": "done", "mode": "workspace-write", "parent_task_id": "turn-done",
                          "parent_run_nonce": "a" * 32, "review_risk": "critical", "delivery_pr": 8,
                          "delivery_merge_sha": "d" * 40, "repository": "org/open"},
    }
    for name, record in records.items():
        path = tasks / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
    (tasks / "turn-corrupt.json").write_text("{truncated")


def test_coordinator_shift_report_reads_the_cycle_inventory_not_its_own_full_scan(tmp_path, monkeypatch):
    """Catch the report opening and parsing every task file again, and an inventory that changes its answer."""
    import os

    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
    from lu_machinery.orchestration import task_record_store
    from lu_machinery.telemetry import coordinator_shift_report as report

    day = datetime(2026, 12, 17, tzinfo=UTC)
    state = tmp_path / "batch_state"
    tasks = state / "tasks"
    _coordinator_fixture(tasks, day)
    build = {
        "until": day + timedelta(days=1, hours=6), "report_day": "2026-12-17", "repos": {},
        "expected_streams": [report.ExpectedStream("epic:1", "Machinery"), report.ExpectedStream("epic:2", "Folk")],
    }
    alone = report.build_coordinator_shifts(state, **build)
    shifts = {row["task_id"]: row for row in alone["shifts"]}
    assert shifts["turn-done"]["tokens"]["input_tokens"] == 2000 and shifts["turn-done"]["output"]["prs_merged"] == 1
    assert shifts["turn-conflict"]["ambiguity_reason"] == "conflicting_duplicate_receipts"
    assert {state for name in ("turn-handoff", "turn-receipt") for state in [shifts[name]["receipt_state"]]} == {"final"}
    assert shifts["turn-failed"]["receipt_state"] == "failed" and "turn-requested" in shifts
    assert alone["denominator"]["unreadable_task_records"] == 1

    batch = CollectorTaskBatch(CollectorTaskIndex(tasks, snapshot_collector._project_task))
    batch.directories()
    touched: list[Any] = []
    opened, parse = os.open, task_record_store.parse_task_record

    def counted_open(path, *args, **kwargs):
        # The inventory opens a bare name below a directory descriptor; other readers a full path.
        if kwargs.get("dir_fd") is not None or str(path).startswith(str(tasks)):
            touched.append(path)
        return opened(path, *args, **kwargs)

    def counted_parse(path, *args, **kwargs):
        touched.append(path)
        return parse(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", counted_open)
    monkeypatch.setattr(task_record_store, "parse_task_record", counted_parse)
    monkeypatch.setattr(report, "parse_task_record", counted_parse)
    with batch.use():
        shared = report.build_coordinator_shifts(state, **build)
    assert touched == []
    assert shared == alone


def test_analytics_child_reports_its_own_peak_memory_not_its_parents(tmp_path):
    """Catch a small child logged with the high-water mark it inherited from the collector that forked it."""
    import resource

    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmPeak:\t 9000000 kB\nVmHWM:\t   17644 kB\nVmRSS:\t   15000 kB\n")
    assert snapshot_collector._peak_rss_bytes(status) == 17644 * 1024
    inherited = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1024 if sys.platform == "linux" else 1)
    for unusable in (tmp_path / "missing", tmp_path):
        assert snapshot_collector._peak_rss_bytes(unusable) >= inherited
    status.write_text("VmHWM:\tunknown kB\n")
    assert snapshot_collector._peak_rss_bytes(status) >= inherited


def test_detached_cache_refresh_keeps_its_batch_without_leaking_into_regular_reads(tmp_path):
    """Catch dropped, cross-cycle or leaked context when a pool reuses a detached refresh worker."""
    from contextvars import ContextVar

    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex, read_monitor_task

    task = tmp_path / "example.json"
    task.write_text('{"task_id":"example","status":"running","prompt":"original"}')
    request_context = ContextVar("request_context", default="none")
    index = CollectorTaskIndex(tmp_path, snapshot_collector._project_task)
    first, second = CollectorTaskBatch(index), CollectorTaskBatch(index)
    ready, release = threading.Event(), threading.Event()

    def read():
        ready.set()
        assert release.wait(5)
        return read_monitor_task(task, tasks_dir=tmp_path), request_context.get()

    def refresh(key):
        result = concurrent.futures.Future()

        def run():
            try:
                result.set_result(read())
            except BaseException as exc:
                result.set_exception(exc)
            return True

        state_helpers._queue_swr_refresh(f"{tmp_path}/{key}", 0, run)
        return result

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool, pytest.MonkeyPatch.context() as patch:
        patch.setattr(state_helpers, "_swr_refresh_executor", pool)
        try:
            with first.use(), request_context.set("private"):
                first.directories()
                detached = refresh("first")
                assert ready.wait(5)
            task.write_text('{"task_id":"example","status":"done","prompt":"updated"}')
            with second.use():
                assert read_monitor_task(task, tasks_dir=tmp_path)["status"] == "done"
                # A by-id reader still sees the complete document inside the batch.
                assert delegate_router._read_task_state(str(task), tasks_dir=tmp_path)["prompt"] == "updated"
        finally:
            release.set()
        assert detached.result(timeout=5) == ({"task_id": "example", "status": "running"}, "none")
        with request_context.set("unrelated"):
            assert refresh("ordinary").result(timeout=5) == (json.loads(task.read_text()), "none")


def test_acp_health_cannot_mutate_the_shared_dispatch_budget(tmp_path, monkeypatch):
    """A first ACP reader must not leak eligibility mutations to dispatch or trigger a second load."""
    from lu_machinery.api import state_router
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    ctx = fixture_context(tmp_path)
    root = ctx.roots.batch_state_dir / "tasks"
    loads = []

    def compute(**kwargs):
        loads.append(kwargs["transport"])
        kwargs["task_generation"].append("version")
        return {"transport": kwargs["transport"], "agents": {"codex": {"eligible": True}}}

    def health(value, *_args):
        value["agents"]["codex"]["eligible"] = False
        return value

    monkeypatch.setattr(state_router, "compute_routing_budget", compute)
    monkeypatch.setattr(state_router, "_persist_routing_budget", lambda *_: None)
    monkeypatch.setattr(state_router, "_apply_acp_health", health)
    with CollectorTaskBatch(CollectorTaskIndex(root, snapshot_collector._project_task)).use():
        _, acp = state_router._routing_budget_compute(ctx, "acp", False)()
        _, dispatch = state_router._routing_budget_compute(ctx, "dispatch", False)()
    assert loads == ["dispatch"]
    assert acp == {"transport": "acp", "agents": {"codex": {"eligible": False}}}
    assert dispatch == {"transport": "dispatch", "agents": {"codex": {"eligible": True}}}


def test_one_unreadable_task_cannot_hide_healthy_siblings_or_mask_missing_directory(tmp_path):
    """Distinguish a single rejected entry from a failed directory scan in both routing consumers."""
    import os

    from lu_machinery.api import lane_health, state_router
    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex

    root = tmp_path / "tasks"
    index = CollectorTaskIndex(root, snapshot_collector._project_task)
    root.mkdir()
    (root / "live.json").write_text(json.dumps({
        "task_id": "live", "agent": "codex", "status": "running", "pid": os.getpid(),
        "started_at": datetime.now(UTC).isoformat(),
    }))
    (root / "rejected.json").symlink_to(tmp_path / "outside")
    with CollectorTaskBatch(index).use():
        assert lane_health.scan_lane_health(root).observed
        assert state_router._in_flight_by_agent(root)["codex"] == 1

    root.rename(tmp_path / "moved")
    generation = []
    with CollectorTaskBatch(index).use():
        assert not lane_health.scan_lane_health(root).observed
        assert state_router._in_flight_by_agent(root, task_generation=generation) is None
        assert generation == ["missing"]


def _reading(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from lu_machinery.api import snapshot_store
    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from lu_machinery.telemetry import emit

    repos = {key: FleetRepo(key, f"org/{key}", key, "public-labs") for key in ("open", "changed", "machinery")}
    for module in (snapshot_store, git_hygiene_router, emit):
        monkeypatch.setattr(module, "load_fleet_repos", lambda: repos)
    payload = {
        "status": "ok", "observed_at": datetime.now(UTC).isoformat(),
        "repositories": [
            {"key": key, "repository": repo.github, "status": "ok", "private": False}
            for key, repo in repos.items()
        ],
    }
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), payload)
    return payload


def test_githubs_limit_on_merge_states_withholds_no_public_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: one costly PR field exceeds GitHub's query limit, voids the visibility proof and 503s every view."""
    ctx = fixture_context(tmp_path)
    keys = [row["key"] for row in _reading(ctx, monkeypatch)["repositories"]]

    def pull(number: int) -> dict[str, Any]:
        return {"number": number, "title": "t", "isDraft": False, "createdAt": "2030-01-01T00:00:00Z", "headRefName": "b",
                "isCrossRepository": True, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None}

    def github_run(args: list[str], **_kwargs: Any) -> Any:
        data = {f"r{index}": {"nameWithOwner": f"org/{key}", "isPrivate": False,
                              "pullRequests": {"totalCount": 2, "nodes": [pull(1), pull(2)]}}
                for index, key in enumerate(keys)}
        if "mergeStateStatus" not in args[-1]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}))
        errors = []
        for alias, repo in data.items():  # as GitHub answers past the limit: the later nodes come back empty
            data[alias] = {"p1": repo["pullRequests"]["nodes"][0], "p2": None}
            errors.append({"type": "RESOURCE_LIMITS_EXCEEDED", "message": "Resource limits for this query exceeded.",
                           "path": [alias, "p2"]})
        return SimpleNamespace(returncode=1, stdout=json.dumps({"data": data, "errors": errors}))

    async def render(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        return 200, {"content-type": "application/json"}, b"{}"

    monkeypatch.setattr(git_hygiene_router.github_client, "run", github_run)
    specs = tuple(s for s in SNAPSHOT_SPECS_BY_KEY.values() if s.visibility_gated)
    collector = SnapshotCollector(ctx, specs=specs, job_runner=render, include_metrics=False)
    app = create_app(fixture_context(tmp_path), snapshot_mode="snapshot", collector_mode="external")
    try:
        collector._prep_pull_requests()
        asyncio.run(collector.run_once())
        with TestClient(app, client=("198.51.100.1", 50000)) as client:
            assert {spec.key: client.get(spec.request_target).status_code for spec in specs} == {s.key: 200 for s in specs}
        payload: Any = state_helpers.cache_get_stored(git_hygiene_router._pull_requests_cache_key(ctx))
        assert [[pr["merge_state"] for pr in repo["pull_requests"]] for repo in payload[0]["repositories"]] == [
            ["clean", "unknown"]] * len(keys)
    finally:
        collector.close()


def test_new_private_reading_revokes_every_stored_public_view_before_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-01/02. A fresh registry-only digest kept serving pre-transition bytes in the separate server."""
    ctx = fixture_context(tmp_path)
    payload = _reading(ctx, monkeypatch)
    specs = tuple(s for s in SNAPSHOT_SPECS_BY_KEY.values() if s.visibility_gated)

    async def render(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        return 200, {"content-type": "application/json"}, b'{"work":"old-public-marker"}'

    monkeypatch.setattr(snapshot_collector, "_collect_prometheus_metrics",
                        lambda _: (b"old_public_marker 1\n", b"local_marker 1\n"))
    collector = SnapshotCollector(ctx, specs=specs, job_runner=render)
    app = create_app(fixture_context(tmp_path), snapshot_mode="snapshot", collector_mode="external")
    try:
        assert all(asyncio.run(collector.run_once()).values())
        with TestClient(app, client=("198.51.100.1", 50000)) as client:
            for spec in specs:
                assert "old-public-marker" in client.get(spec.request_target).text, spec.key
            assert "old_public_marker" in client.get("/metrics").text
            payload["repositories"][1]["private"] = True
            monkeypatch.setattr(git_hygiene_router, "compute_pull_requests", lambda *a, **kw: payload)
            collector._prep_pull_requests()
            for spec in specs:
                response = client.get(spec.request_target)
                assert response.status_code == 503, spec.key
                assert response.json()["reason"] == "visibility_unconfirmed"
                assert "old-public-marker" not in response.text
            assert "old_public_marker" not in client.get("/metrics").text
            # Registry-only aggregates cannot be filtered after the fact. The
            # local scrape still gets its own fresh body on this cycle.
            monkeypatch.setattr(snapshot_collector, "_collect_prometheus_metrics",
                                lambda _: (b"mixed_marker 1\n", b"new_local_marker 1\n"))
            assert not asyncio.run(collector.collect_metrics())
            assert "mixed_marker" not in client.get("/metrics").text
            with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as local:
                assert "new_local_marker" in local.get("/metrics").text
            # Release versions and commit IDs come from machinery itself.
            payload["repositories"][2]["private"] = True
            assert not asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY["releases:v1:p1"]))
            assert client.get("/api/releases/v1").status_code == 503
    finally:
        collector.close()


@pytest.mark.parametrize(("status", "body", "reason"), [
    (502, b'{"detail":"response exceeds sanitization limit"}', "response exceeds sanitization limit"),
    (200, b'{"availability":"unavailable","reason":"workflow_dir_missing"}', "workflow_dir_missing"),
])
def test_a_collection_thrown_away_names_its_job_and_reason_in_the_journal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, status: int, body: bytes, reason: str,
) -> None:
    """The page list stood still for an hour while the journal showed no fault (#3731)."""
    spec = SNAPSHOT_SPECS_BY_KEY["state:pages:v1"]
    answers = [(200, b'{"availability":"ok"}'), (status, body)]

    async def render(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        code, content = answers.pop(0)
        return code, {"content-type": "application/json"}, content

    collector = SnapshotCollector(fixture_context(tmp_path), specs=(spec,), job_runner=render, include_metrics=False)
    try:
        assert asyncio.run(collector.collect_one(spec))
        assert not caplog.records
        assert not asyncio.run(collector.collect_one(spec))
    finally:
        collector.close()
    [line] = [record.getMessage() for record in caplog.records if record.name == snapshot_collector.__name__]
    assert spec.key in line and reason in line


@pytest.mark.parametrize("failure", ["missing", "unreadable", "missing_row", "wrong_slug", "changed_during_render"])
def test_failed_or_changed_reading_cannot_replace_the_last_good_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """AC-02. A failed or changing reading overwrote the last good payload and renewed its stamp."""
    ctx = fixture_context(tmp_path)
    payload = _reading(ctx, monkeypatch)
    key = git_hygiene_router._pull_requests_cache_key(ctx)
    spec = SNAPSHOT_SPECS_BY_KEY["milestones:default"]
    first = True

    async def render(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        if not first and failure == "changed_during_render":
            state_helpers.cache_set(key, {**payload, "repositories": [
                payload["repositories"][0], {**payload["repositories"][1], "private": True},
                payload["repositories"][2],
            ]})
        return 200, {"content-type": "application/json"}, b'{"last":true}' if first else b'{"unsafe":true}'

    collector = SnapshotCollector(ctx, specs=(spec,), job_runner=render, include_metrics=False)
    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    try:
        assert asyncio.run(collector.collect_one(spec))
        first = False
        if failure == "missing":
            state_helpers.cache_invalidate(key)
        elif failure == "unreadable":
            payload["repositories"][1]["status"] = "unknown"
        elif failure == "missing_row":
            payload["repositories"].pop()
        elif failure == "wrong_slug":
            payload["repositories"][1]["repository"] = "other/changed"
        assert not asyncio.run(collector.collect_one(spec))
        record = reader.read_snapshot(spec.key)
        assert record is not None and record.body == b'{"last":true}'
        assert not visibility_is_current(record, 0)
    finally:
        reader.close()
        collector.close()


def test_public_telemetry_reclassifies_cached_events_on_github_only_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-01. The query executor used the registry alone, even for an already-decoded public event."""
    from lu_machinery.telemetry import emit

    ctx = fixture_context(tmp_path)
    payload = _reading(ctx, monkeypatch)
    ctx.roots.batch_state_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    for repo in ("open", "changed"):
        event = emit.settlement_event(
            {"task_id": f"work-{repo}", "run_nonce": "nonce", "repo": repo, "status": "done"}, now=now,
        )
        assert emit.append_event(ctx.roots.batch_state_dir, event, now=now) == "written"
    public = SNAPSHOT_SPECS_BY_KEY["telemetry:tasks:public"]
    trusted = SNAPSHOT_SPECS_BY_KEY["telemetry:tasks:trusted"]
    collector = SnapshotCollector(ctx, specs=(public, trusted), include_metrics=False)
    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    try:
        assert asyncio.run(collector.collect_one(public))
        before = reader.read_snapshot(public.key)
        assert before is not None and b"work-changed" in before.body
        payload["repositories"][1]["private"] = True
        assert asyncio.run(collector.collect_one(public))
        after = reader.read_snapshot(public.key)
        assert after is not None and b"work-open" in after.body
        assert b"work-changed" not in after.body
        assert after.headers["x-snapshot-visibility-digest"] != before.headers["x-snapshot-visibility-digest"]
        assert asyncio.run(collector.collect_one(trusted))
        local = reader.read_snapshot(trusted.key)
        assert local is not None and b"work-changed" in local.body
    finally:
        reader.close()
        collector.close()


def test_unconfirmed_public_delegate_and_statistics_never_reuse_local_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing, expired or registry-mismatched proof must close all 19 views without breaking local polls."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    _reading(ctx, monkeypatch)
    keys = ["delegate:active", "delegate:active:monitor", "delegate:recent", "delegate:tasks:all:500"]
    keys.extend(f"model-stats:{window}:{view}" for window in ("24h", "7d", "30d", "90d", "all")
                for view in ("page", "full", "samples"))
    targets = [SNAPSHOT_SPECS_BY_KEY[key].request_target for key in keys]
    specs = tuple(s for s in SNAPSHOT_SPECS_BY_KEY.values() if s.request_target in targets)

    async def render(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        body = {"audience": "public" if spec.visibility_gated else "local", "tasks": []}
        return 200, {"content-type": "application/json"}, json.dumps(body).encode()

    collector = SnapshotCollector(ctx, specs=specs, job_runner=render, include_metrics=False)
    app = create_app(fixture_context(tmp_path), snapshot_mode="snapshot", collector_mode="external")
    try:
        assert all(asyncio.run(collector.run_once()).values())
        pairs = registry_public_pairs()
        assert pairs
        now = time.time()
        with (
            TestClient(app, client=("198.51.100.1", 50000)) as public,
            TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as local,
        ):
            current = snapshot_store.VisibilityProof(pairs, pairs, now)
            collector.writer.publish_visibility(None)
            for url in ("/api/delegate/active?view=other", "/api/delegate/recent?extra=1",
                        "/api/delegate/tasks?status=done", "/api/fleet/model-stats?view=tokens"):
                assert public.get(url).status_code == 503
            for case, proof in (("missing", None), ("expired", snapshot_store.VisibilityProof(pairs, pairs, now - 211)),
                                ("registry changed", current)):
                collector.writer.publish_visibility(proof)
                with monkeypatch.context() as patch:
                    if case == "registry changed":
                        patch.setattr(snapshot_store, "compute_registry_visibility_digest", lambda: "changed")
                    for target in targets:
                        denied = public.get(target)
                        assert denied.status_code == 503 and denied.json()["reason"] == "visibility_unconfirmed", target
                        assert local.get(target).json()["audience"] == "local"
            for target in targets:
                response = public.get(target)
                assert response.status_code == 200 and response.json()["audience"] == "public", target
    finally:
        collector.close()


def test_public_renders_drop_revoked_tasks_links_and_model_samples_before_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh proof must never be attached to a trusted or previously public cached projection."""
    from lu_machinery.api import model_stats_router as stats
    from lu_machinery.api import model_stats_rows as rows
    from lu_machinery.telemetry import emit

    ctx = fixture_context(tmp_path)
    reading = _reading(ctx, monkeypatch)
    for module in (delegate_router, rows, stats):
        monkeypatch.setattr(module, "load_fleet_repos", emit.load_fleet_repos)
    monkeypatch.setattr(delegate_router, "public_repository_id", lambda: "org/open")
    scanned = set()

    def no_checkout(key: str, **_kwargs: Any) -> None:
        scanned.add(key)
        raise stats.FleetRepoError("no checkout")

    monkeypatch.setattr(stats, "resolve_fleet_repo", no_checkout)
    state = ctx.roots.batch_state_dir
    tasks = state / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    for repo, model in (("open", "gpt-6.2-sol"), ("changed", "gpt-6.3-astra")):
        for status in ("spawning", "done"):
            task_id = f"{repo}-{status}"
            record = {
                "task_id": task_id, "schema_version": 2, "agent": "codex", "model": model, "effort": "high",
                "status": status, "repo": repo, "repository": f"org/{repo}", "started_at": datetime.now(UTC).isoformat(),
                "dor_preflight": {"issue_repositories": [{"issue": 3, "repo": "org/changed"}]},
            }
            path = tasks / f"{task_id}.json"
            path.write_text(json.dumps(record))
            if status == "done":
                row = rows.summary_row(path, {**record, "finished_at": datetime.now(UTC).isoformat()})
                assert row
                rows.append_row(state, {**row, "visibility": "public", "role": "review", "review": {
                    "verdict": "unparsed", "priorities": None, "unparsed_reason": "bad_format",
                    "unparsed_sample": f"{repo} sample",
                }})
    keys = ("delegate:active", "delegate:active:monitor", "delegate:recent", "delegate:tasks:all:500",
            "model-stats:7d:page", "model-stats:7d:full", "model-stats:7d:samples")
    specs = tuple(SNAPSHOT_SPECS_BY_KEY[f"{key}:public"] for key in keys)
    # Exercise the actual handlers against the patched in-memory checkout catalog.
    # A separate spawn test below uses a real profile visible in the new interpreter.
    app = create_app(ctx, snapshot_mode="legacy", collector_mode="off", disable_background_loops=True)

    async def fixture_job(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        return await snapshot_collector.invoke_asgi_get(app, spec.request_target, trusted=not spec.visibility_gated)

    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False, job_runner=fixture_job)
    reader = SnapshotStoreReader(snapshot_db_path(ctx))

    async def render() -> dict[str, bytes]:
        bodies = {}
        for spec in specs:
            assert await collector.collect_one(spec), spec.key
            stored = reader.read_snapshot(spec.key)
            assert stored and visibility_is_current(stored, 0)
            bodies[spec.key.removesuffix(":public")] = stored.body
        return bodies

    try:
        before = asyncio.run(render())
        assert b"changed sample" in before["model-stats:7d:samples"]
        assert b"org/changed" in before["delegate:tasks:all:500"]
        assert "changed" in scanned
        scanned.clear()
        reading["repositories"][1]["private"] = True
        after = asyncio.run(render())
        assert scanned == {"open", "machinery"}
        for key in keys:
            for marker in (b"org/changed", b"changed-done", b"changed-spawning", b"changed sample"):
                assert marker not in after[key], key
            if key.startswith("delegate:"):
                expected = 2 if key == "delegate:tasks:all:500" else 1
                assert json.loads(before[key])["total"] == 2 * expected
                assert json.loads(after[key])["total"] == expected
            else:
                # Idle catalog entries are intentional. Check models with measured work.
                assert {row["model"] for row in json.loads(before[key])["models"]} == {"gpt-6.2-sol", "gpt-6.3-astra"}
                assert {row["model"] for row in json.loads(after[key])["models"]} == {"gpt-6.2-sol"}
        assert b"open sample" in after["model-stats:7d:samples"]
    finally:
        reader.close()
        collector.close()
        rows.refresh_fleet_readings()


def test_analytics_child_isolates_public_and_trusted_reports_and_honors_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Catch in-process heaps, fallback roots, public 504s, and private or unconfirmed events in public reports."""
    import logging
    import os

    from lu_machinery.telemetry import emit

    ctx = fixture_context(tmp_path).with_roots(batch_state_dir=tmp_path / "custom-batch")
    from lu_machinery import host_context

    # A spawned interpreter has no pytest monkeypatches. Bind it to scratch
    # state, deliberately different from the explicit batch root above.
    isolated = tmp_path / "state"
    isolated.mkdir(mode=0o700)
    binding = tmp_path / "fixture.json"
    binding.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(isolated)}))
    monkeypatch.setenv("LU_HOST_CONTEXT", str(binding))
    for name in host_context._state_assertions(isolated):
        monkeypatch.delenv(name, raising=False)
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({
        "schema": "lu-machinery.profile", "version": 1, "profile_id": "test", "github_slug": "org/open",
        "config": {"fleet_repos": "repos.yaml"},
    }))
    (tmp_path / "repos.yaml").write_text(json.dumps({"repos": {
        key: {"github": f"org/{key}", "local_name": key, "role": f"{scope}-labs", "default": key == "open"}
        for key, scope in (("open", "public"), ("changed", "public"), ("closed", "private"))
    }}))
    monkeypatch.setenv("LU_PROFILE_PATH", str(profile))
    reading = _public_reading()
    for repo in reading["repositories"]:
        repo["private"] = repo["key"] == "changed"
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), reading)
    state = ctx.roots.batch_state_dir
    state.mkdir()
    now = datetime.now(UTC)
    for repo in ("open", "changed", "closed"):
        event = emit.settlement_event(
            {"task_id": f"work-{repo}", "run_nonce": "nonce", "repo": repo, "status": "done"}, now=now,
        )
        assert emit.append_event(state, event, now=now) == "written"
    paths = {f"/api/telemetry/v1/{name}" for name in ("tasks", "errors", "capacity", "process-report")}
    specs = [s for s in SNAPSHOT_SPECS_BY_KEY.values() if s.path in paths | {"/api/fleet/model-stats"}]
    assert sum(s.path == "/api/fleet/model-stats" for s in specs) == 30
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False)
    reader = SnapshotStoreReader(collector.db_path)
    caplog.set_level(logging.INFO, logger=snapshot_collector.__name__)
    try:
        results = asyncio.run(collector.run_once())
        assert results == {s.key: True for s in specs}
        children = [r.args[0] for r in caplog.records if r.msg.startswith("analytics child pid=")]
        assert len(children) == 2 and os.getpid() not in children
        for spec in specs:
            stored = reader.read_snapshot(spec.key)
            assert stored and stored.status_code == 200 and not stored.unavailable, spec.key
            if spec.visibility_gated:
                assert visibility_is_current(stored, 0)
                assert b"work-changed" not in stored.body and b"work-closed" not in stored.body
            if spec.key.startswith("telemetry:process-report:"):
                body = json.loads(stored.body)
                assert body["scopes"] == (["public"] if spec.visibility_gated else ["public", "private"])
                assert body["denominators"]["events_considered"] == (1 if spec.visibility_gated else 3)
                assert ("model_stats_read_at" in body["freshness"]) != spec.visibility_gated
        assert telemetry_router.stored_public_failures(ctx)["events_considered"] == 1
        from lu_machinery.api import model_stats_router
        from lu_machinery.telemetry import reader as event_reader

        with snapshot_collector.CollectorTaskBatch(collector._task_index).use():
            assert set(model_stats_router.cached_snapshot(ctx)[0]) == {"worker_allowance"}
            proof = reader.current_visibility()
            assert proof is not None
            with event_reader.public_visibility(proof.confirmed):
                assert set(model_stats_router.cached_snapshot(ctx, public_only=True)[0]) == {"metrics"}
            with event_reader.public_visibility(frozenset()):
                assert model_stats_router.cached_snapshot(ctx, public_only=True) is None
        with TestClient(create_app(ctx, snapshot_mode="snapshot", collector_mode="external"),
                        client=("198.51.100.1", 50000)) as client:
            response = client.get("/api/telemetry/v1/process-report")
            assert response.status_code == 200
            assert response.headers["X-Snapshot-Source"] == "store"
            assert response.json()["scopes"] == ["public"]
        reading["status"] = "unknown"
        assert collector._visibility() is None
        assert telemetry_router.stored_public_failures(ctx) is None
    finally:
        reader.close()
        collector.close()


@pytest.mark.usefixtures("public_registry")
def test_analytics_child_rejects_missing_changed_or_expired_proof_before_reading(tmp_path: Path) -> None:
    """A missing or withdrawn proof must never downgrade an analytics job to a trusted or registry-only read."""
    from dataclasses import replace

    from lu_machinery.api.snapshot_store import VisibilityProof

    registry = registry_public_pairs()
    assert registry
    ctx = fixture_context(tmp_path)
    database = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(database)
    reader = SnapshotStoreReader(database)
    proof = VisibilityProof(registry, registry, time.time())
    writer.publish_visibility(proof)
    try:
        for key in ("telemetry:process-report:public", "model-stats:7d:page:public"):
            batch = snapshot_collector._AnalyticsBatch({}, tmp_path, database, (key,), proof, None)
            batch.check(reader)
            for refused in (None, replace(proof, confirmed=frozenset()), replace(proof, observed_at=1.0)):
                with pytest.raises(snapshot_collector.VisibilityUnconfirmed):
                    replace(batch, proof=refused).check(reader)
        writer.publish_visibility(None)
        with pytest.raises(snapshot_collector.VisibilityUnconfirmed):
            batch.check(reader)
    finally:
        reader.close()
        writer.close()


def test_collector_bounds_arenas_and_trims_even_when_libc_has_no_trim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch inherited unbounded arenas, skipped checkpoints and libc lookup failures aborting a pass."""
    import os
    from unittest.mock import patch

    ctx = fixture_context(tmp_path)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "64")
    with patch.object(snapshot_collector.subprocess, "Popen") as popen:
        CollectorSubprocess(ctx)._spawn()
        assert popen.call_args.kwargs["env"]["MALLOC_ARENA_MAX"] == "2"
        assert os.environ["MALLOC_ARENA_MAX"] == "64"
    monkeypatch.setattr(snapshot_collector.sys, "platform", "linux")
    async def unused_runner(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        raise AssertionError("no jobs in a checkpoint-only pass")

    collector = SnapshotCollector(ctx, specs=(), job_runner=unused_runner, include_metrics=False)
    try:
        with patch.object(snapshot_collector.ctypes, "CDLL") as libc:
            asyncio.run(collector.run_once())
            libc.return_value.malloc_trim.assert_called_once_with(0)
            libc.return_value = object()
            snapshot_collector._trim_heap()
            libc.side_effect = OSError("no libc.so.6")
            snapshot_collector._trim_heap()
            monkeypatch.setattr(snapshot_collector.sys, "platform", "darwin")
            libc.reset_mock()
            snapshot_collector._trim_heap()
            libc.assert_not_called()
    finally:
        collector.close()


def test_collector_full_detail_read_does_not_retain_raw_records(tmp_path: Path) -> None:
    """A full-detail lookup inside a batch must not populate a second raw JSON LRU, even for damaged rows."""
    from lu_machinery.common import task_store_paths as paths

    path = tmp_path / "detail.json"
    path.write_text('{"task_id":"detail","status":"done","prompt":"full detail"}')
    index = paths.CollectorTaskIndex(tmp_path, snapshot_collector._project_task)
    with paths.CollectorTaskBatch(index).use():
        full = paths.read_cached_task_record(path, tasks_dir=tmp_path)
        assert full and full["prompt"] == "full detail"
        assert str(path) not in paths._record_cache
        path.write_text("{")
        with pytest.raises(ValueError):
            paths.read_cached_task_record(path, tasks_dir=tmp_path)
        assert str(path) not in paths._record_cache


def test_public_wave_classifies_once_including_tasks_report_and_failures_and_rejects_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detect hidden as-of re-reads, executor contention, cross-audience hits and digest reuse on revocation."""
    from collections import Counter

    from lu_machinery.telemetry import emit, query, reader

    ctx = fixture_context(tmp_path)
    reading = _reading(ctx, monkeypatch)
    batch = ctx.roots.batch_state_dir
    batch.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    for repo in ("open", "changed"):
        event = emit.settlement_event({"task_id": f"job-{repo}", "run_nonce": "a", "repo": repo,
                                       "status": "done"}, now=now)
        assert emit.append_event(batch, event, now=now) == "written"
    opened: Counter[str] = Counter()
    scopes: Counter[str] = Counter()
    original_open = query.open_read
    original_events = reader.events

    def counted_open(path: Path, caller: query.Caller, **kwargs: Any) -> Any:
        opened[caller.name] += 1
        return original_open(path, caller, **kwargs)

    def counted_events(path: Path, scope: str, **kwargs: Any) -> Any:
        scopes[scope] += 1
        return original_events(path, scope, **kwargs)

    monkeypatch.setattr(query, "open_read", counted_open)
    monkeypatch.setattr(reader, "events", counted_events)
    proof = snapshot_collector._capture_visibility(ctx)
    assert proof
    app = create_app(ctx, snapshot_mode="legacy", collector_mode="off", disable_background_loops=True)
    with telemetry_router.reuse_wave_reads(), telemetry_router.reuse_public_wave_reads(proof):
        telemetry_router.prepare_public_report(ctx)
        for spec in SNAPSHOT_SPECS_BY_KEY.values():
            if spec.visibility_gated and snapshot_collector._event_window(spec.key):
                status, _, body = asyncio.run(snapshot_collector.invoke_asgi_get(app, spec.request_target, trusted=False))
                assert status == 200 and json.loads(body)["scopes"] == ["public"], spec.key
        assert telemetry_router._public_failures(ctx)["events_considered"] == 2
        public = telemetry_router._open_read_for_query(batch, query.PUBLIC_CALLER, None)
        assert scopes == {"public": 1}
        owner = telemetry_router._public_wave.get()
        from dataclasses import replace

        registry_change = replace(proof, registry=proof.registry | {("extra", "org/extra")})
        with telemetry_router.reuse_public_wave_reads(registry_change), pytest.raises(query.Unavailable):
            telemetry_router._open_read_for_query(batch, query.PUBLIC_CALLER, None, owner)
        trusted = telemetry_router._open_read_for_query(batch, query.TRUSTED_CALLER, None)
        assert public is not trusted and opened == {query.PUBLIC_CALLER.name: 1, query.TRUSTED_CALLER.name: 1}
        reading["repositories"][1]["private"] = True
        changed = snapshot_collector._capture_visibility(ctx)
        assert changed and changed.digest != proof.digest
        with reader.public_visibility(changed.confirmed), pytest.raises(query.Unavailable):
            telemetry_router._open_read_for_query(batch, query.PUBLIC_CALLER, None)
    with telemetry_router.reuse_public_wave_reads(changed):
        fresh = telemetry_router._open_read_for_query(batch, query.PUBLIC_CALLER, None)
        assert fresh is not public and [e["repo"] for e in fresh.events] == ["open"]
    assert telemetry_router._public_wave.get() is None
    assert opened[query.PUBLIC_CALLER.name] == 2


def test_landed_sizes_reach_the_next_child_of_the_same_scope_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch each child measuring every merged commit again, or a public child receiving private commits."""
    from contextlib import asynccontextmanager

    ctx = fixture_context(tmp_path)
    _reading(ctx, monkeypatch)
    specs = {scope: SNAPSHOT_SPECS_BY_KEY[key] for scope, key in (
        ("trusted", "model-stats:7d:page"), ("public", "model-stats:7d:page:public"))}
    collector = SnapshotCollector(ctx, specs=list(specs.values()), include_metrics=False)
    given: list[dict[str, str]] = []

    @asynccontextmanager
    async def pipe(batch: Any, _holders: Any) -> Any:
        given.append(batch.landed_sizes)
        messages = iter([("landed-sizes", 0.0, {f"commit-{len(given)}": "small"}), ("finished", 0, (0.0, 0))])
        yield SimpleNamespace(recv=lambda: next(messages))

    monkeypatch.setattr(snapshot_collector, "_analytics_pipe", pipe)
    collector.writer.open()
    try:
        for scope in ("trusted", "public", "trusted", "public"):
            asyncio.run(collector._run_analytics([specs[scope]]))
    finally:
        collector.close()
    assert given == [{}, {}, {"commit-1": "small"}, {"commit-2": "small"}]


def _blocked_child(pipe: Any) -> None:
    with pipe:
        pipe.recv()
        pipe.recv()  # No second message. Only termination can unblock this job.


def test_hung_analytics_child_is_reaped_without_erasing_last_good_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch a wedged worker surviving its deadline or replacing a previously healthy report."""
    import multiprocessing

    spec = SNAPSHOT_SPECS_BY_KEY["telemetry:process-report:trusted"]
    collector = SnapshotCollector(fixture_context(tmp_path), specs=[spec], include_metrics=False)
    reader = SnapshotStoreReader(collector.db_path)
    collector.writer.write_snapshot(
        key=spec.key, status_code=200, content_type="application/json", body=b'{"previous":true}',
        collected_at=time.time(), stale_after_s=spec.stale_after_s,
    )
    monkeypatch.setattr(snapshot_collector, "_serve_batches", _blocked_child)
    monkeypatch.setattr(snapshot_collector, "_EVENT_BATCH_SECONDS", 0.3)
    try:
        assert not asyncio.run(collector.collect_one(spec))
        assert not any(child.name == "monitor-analytics" for child in multiprocessing.active_children())
        assert not collector._in_flight
        assert reader.read_snapshot(spec.key).body == b'{"previous":true}'
        assert {s.key: s.state for s in reader.read_statuses()}[spec.key] == "timeout"
    finally:
        reader.close()
        collector.close()


_REPORT_NOW = datetime(2026, 12, 18, 6, tzinfo=UTC)


def _child_whose_report_cannot_read_task_files(pipe: Any) -> None:
    """The real analytics child on a fixed report clock, in which the shift report's own file read fails."""
    from lu_machinery.telemetry import coordinator_shift_report, query

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the coordinator shift report read a task file itself")

    coordinator_shift_report.read_task_record_bytes = refuse
    coordinator_shift_report.parse_task_record = refuse
    query._now = lambda: _REPORT_NOW
    snapshot_collector._serve_batches(pipe)


def _spawnable_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A context whose state and one-repository registry a spawned interpreter, without pytest's patches, also uses."""
    from lu_machinery import host_context

    ctx = fixture_context(tmp_path).with_roots(batch_state_dir=tmp_path / "custom-batch")
    # A spawned interpreter has no pytest monkeypatches: bind it to scratch state.
    isolated = tmp_path / "state"
    isolated.mkdir(mode=0o700)
    binding = tmp_path / "fixture.json"
    binding.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(isolated)}))
    monkeypatch.setenv("LU_HOST_CONTEXT", str(binding))
    for name in host_context._state_assertions(isolated):
        monkeypatch.delenv(name, raising=False)
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({
        "schema": "lu-machinery.profile", "version": 1, "profile_id": "test", "github_slug": "org/open",
        "config": {"fleet_repos": "repos.yaml"},
    }))
    (tmp_path / "repos.yaml").write_text(json.dumps({"repos": {
        "open": {"github": "org/open", "local_name": "open", "role": "public-labs", "default": True},
    }}))
    monkeypatch.setenv("LU_PROFILE_PATH", str(profile))
    return ctx


@pytest.fixture
def lesson_product(tmp_path, monkeypatch):
    """Give the Monitor and spawned analytics processes the same changing product."""
    from lu_machinery.api.product_contribution import PRODUCT_DATA, PRODUCT_DATA_SCHEMA

    root = tmp_path / "product"
    data = root / PRODUCT_DATA
    data.parent.mkdir(parents=True)
    data.write_text(json.dumps({
        "schema": PRODUCT_DATA_SCHEMA, "schema_version": 1, "product_api": "scripts.lessons",
    }))
    (root / "scripts" / "__init__.py").touch()
    (root / "scripts" / "lessons.py").write_text("""
from pathlib import Path
from lu_machinery.api.product_contribution import ProductContribution

root = Path(__file__).parents[1]
def build_api(context):
    return ProductContribution(static_files={"lesson.html": root / "lesson.html", "other.js": root / "other.js"})
""")
    (root / "other.js").write_text("other")
    page = root / "lesson.html"
    page.write_text("lesson")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    return page


def test_analytics_child_survives_deleted_product_page(tmp_path, monkeypatch, lesson_product):
    """A stale product in a warm holder or a fresh import in a replacement must not stop statistics."""
    ctx = _spawnable_context(tmp_path, monkeypatch)
    app = create_app(ctx, disable_background_loops=True)
    spec = SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page"]
    collector = SnapshotCollector(ctx, specs=[spec], include_metrics=False)
    collector.writer.open()

    def refresh():
        assert asyncio.run(collector._run_analytics([spec])) == {spec.key: True}

    try:
        with TestClient(app) as client:
            assert client.get("/lesson").text == "lesson"
            refresh()
            lesson_product.unlink()
            assert client.get("/lesson").status_code == 404
            assert client.get("/other.js").text == "other"
            refresh()
            collector._holders.pop(False).stop()
            refresh()
    finally:
        collector.close()


def test_only_fresh_product_load_refuses_missing_page(tmp_path, lesson_product):
    """Reusing a checked contribution must not reopen files, but a new Monitor must check them."""
    from dataclasses import replace

    from lu_machinery.api.product_contribution import ProductEntryError, load_product

    ctx = fixture_context(tmp_path)
    product = load_product(ctx)
    lesson_product.unlink()
    with pytest.raises(ProductEntryError):
        create_app(ctx)
    with pytest.raises(ProductEntryError):
        create_app(ctx, product=replace(product, static_files={"new.js": lesson_product}))
    with TestClient(create_app(ctx, product=product, disable_background_loops=True)) as client:
        assert client.get("/lesson").status_code == 404


def _holder_with_bad_entry(pipe):
    async def render(batch, output):
        from lu_machinery.api.product_contribution import ProductEntryError

        raise ProductEntryError(f"static_files['index.html']: cannot open {batch.database.parent / 'index.html'}")

    snapshot_collector._render_analytics = render
    snapshot_collector._serve_batches(pipe)


def test_failed_analytics_child_logs_product_entry_without_path(tmp_path, monkeypatch, caplog):
    """Keep the useful declaration in the parent warning without disclosing any filesystem path."""
    ctx = _spawnable_context(tmp_path, monkeypatch)
    monkeypatch.setattr(snapshot_collector, "_serve_batches", _holder_with_bad_entry)
    spec = SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page"]
    collector = SnapshotCollector(ctx, specs=[spec], include_metrics=False)
    collector.writer.open()
    try:
        assert asyncio.run(collector._run_analytics([spec])) == {spec.key: False}
    finally:
        collector.close()
    assert any("ProductEntryError" in line and "static_files['index.html']" in line for line in caplog.messages)
    assert str(tmp_path) not in caplog.text


def test_process_report_child_builds_its_shifts_from_the_inventory_it_already_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch the spawned report job opening every task file a second time, or losing a shift by not doing so."""
    ctx = _spawnable_context(tmp_path, monkeypatch)
    # The report covers the last complete UTC day before its own clock, which the child pins.
    tasks = ctx.roots.batch_state_dir / "tasks"
    _coordinator_fixture(tasks, _REPORT_NOW.replace(hour=0) - timedelta(days=1))

    async def skip() -> None:
        pass

    monkeypatch.setattr(snapshot_collector, "_serve_batches", _child_whose_report_cannot_read_task_files)
    specs = [SNAPSHOT_SPECS_BY_KEY["telemetry:process-report:trusted"]]
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False)
    monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", skip)
    monkeypatch.setattr(collector, "_run_host_load_sample", skip)
    reader = SnapshotStoreReader(collector.db_path)
    try:
        assert asyncio.run(collector.run_once()) == {spec.key: True for spec in specs}
        stored = reader.read_snapshot("telemetry:process-report:trusted")
        assert stored is not None
        section = json.loads(stored.body)["result"]["coordinator_shifts"]
        assert section["denominator"]["unreadable_task_records"] == 1  # only the truncated file
        shifts = {row["task_id"]: row for row in section["shifts"]}
        assert shifts["turn-done"]["tokens"]["input_tokens"] == 2000
        assert shifts["turn-done"]["output"]["prs_merged"] == 1
        assert shifts["turn-conflict"]["ambiguity_reason"] == "conflicting_duplicate_receipts"
    finally:
        reader.close()
        collector.close()


def test_analytics_holder_shows_a_changed_record_and_a_new_event_in_the_next_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch a kept inventory or event log answering a later round, or a private event reaching the public holder."""
    from lu_machinery.telemetry import emit

    ctx = _spawnable_context(tmp_path, monkeypatch)
    state = ctx.roots.batch_state_dir
    _coordinator_fixture(state / "tasks", _REPORT_NOW.replace(hour=0) - timedelta(days=1))
    record = state / "tasks" / "turn-failed.json"
    reading = _public_reading()
    reading["repositories"] = [{**repo, "private": False} for repo in reading["repositories"] if repo["key"] == "open"]
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), reading)
    seen = _REPORT_NOW - timedelta(hours=1)

    def settle(task_id: str, repo: str) -> None:
        event = emit.settlement_event({"task_id": task_id, "run_nonce": "n", "repo": repo, "status": "done"}, now=seen)
        assert emit.append_event(state, event, now=seen) == "written"

    monkeypatch.setattr(snapshot_collector, "_serve_batches", _child_whose_report_cannot_read_task_files)
    specs = [SNAPSHOT_SPECS_BY_KEY[f"telemetry:process-report:{scope}"] for scope in ("trusted", "public")]
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False)
    reader = SnapshotStoreReader(collector.db_path)

    def answers() -> tuple[int, int, int]:
        assert asyncio.run(collector.run_once()) == {spec.key: True for spec in specs}
        trusted, public = (json.loads(reader.read_snapshot(spec.key).body) for spec in specs)
        shifts = {row["task_id"]: row for row in trusted["result"]["coordinator_shifts"]["shifts"]}
        return (shifts["turn-failed"]["tokens"]["input_tokens"], trusted["denominators"]["events_considered"],
                public["denominators"]["events_considered"])

    def rewrite(tokens: int) -> None:
        value = json.loads(record.read_text())
        value["usage"] = {"input_tokens": tokens, "output_tokens": 1}
        record.write_text(json.dumps(value))

    try:
        rewrite(700)
        settle("work-first", "open")
        assert answers() == (700, 1, 1)
        holders = {public: holder.child.pid for public, holder in collector._holders.items()}
        assert set(holders) == {True, False}
        rewrite(98765)
        settle("work-second", "open")
        settle("work-hidden", "elsewhere")
        assert answers() == (98765, 3, 2)
        assert {public: holder.child.pid for public, holder in collector._holders.items()} == holders
    finally:
        reader.close()
        collector.close()


def test_public_analytics_holder_reads_no_task_and_no_private_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch private records kept in the memory of the process that every public answer is forked from."""
    scopes: list[str] = []
    monkeypatch.setattr(snapshot_collector.telemetry_reader, "events",
                        lambda _state, scope, **_kwargs: scopes.append(scope) or ())
    index = snapshot_collector._SnapshotTaskIndex(tmp_path / "tasks")
    refreshed: list[bool] = []
    monkeypatch.setattr(index, "refresh", lambda: refreshed.append(True))

    def batch(proof: Any) -> Any:
        return snapshot_collector._AnalyticsBatch(
            {"batch_state_dir": tmp_path}, tmp_path, tmp_path / "s.sqlite3", (), proof, None)

    snapshot_collector._read_ahead(batch(snapshot_collector.VisibilityProof(frozenset(), frozenset(), 0.0)), index)
    assert (scopes, refreshed) == (["public"], [])
    snapshot_collector._read_ahead(batch(None), index)
    assert (sorted(scopes[1:]), refreshed) == (["private", "public"], [True])


def _child_with_a_hung_round(pipe: Any) -> None:
    import os
    import signal

    def hang(_batch: Any, _index: Any, output: Any, _spent: float) -> None:
        output.send(os.getpid())
        signal.pause()

    snapshot_collector._analytics_child = hang
    snapshot_collector._serve_batches(pipe)


def test_stopping_an_analytics_holder_also_ends_its_hung_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch a forked round that outlives the deadline because only the process holding the readings was stopped."""
    import psutil

    ctx = _spawnable_context(tmp_path, monkeypatch)
    monkeypatch.setattr(snapshot_collector, "_serve_batches", _child_with_a_hung_round)
    holder = snapshot_collector._AnalyticsHolder.start()
    try:
        holder.pipe.send(snapshot_collector._AnalyticsBatch(
            {"batch_state_dir": ctx.roots.batch_state_dir}, ctx.root, tmp_path / "s.sqlite3", (), None, None))
        assert holder.pipe.poll(60)
        hung = psutil.Process(holder.pipe.recv())
        assert hung.pid != holder.child.pid
    finally:
        holder.stop()
    hung.wait(timeout=10)


def _collector_with_a_hung_round(output: Any, batch: Any) -> None:
    import signal

    snapshot_collector._serve_batches = _child_with_a_hung_round
    holder = snapshot_collector._AnalyticsHolder.start()
    holder.pipe.send(batch)
    output.send((holder.child.pid, holder.pipe.recv()))
    signal.pause()


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux ends a process with its parent")
def test_a_killed_collector_leaves_no_analytics_holder_and_no_hung_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch kept readings that stay in memory after a hard kill, held by a process that waits for its hung round."""
    import multiprocessing

    import psutil

    ctx = _spawnable_context(tmp_path, monkeypatch)
    spawn = multiprocessing.get_context("spawn")
    near, far = spawn.Pipe()
    batch = snapshot_collector._AnalyticsBatch(
        {"batch_state_dir": ctx.roots.batch_state_dir}, ctx.root, tmp_path / "s.sqlite3", (), None, None)
    killed = spawn.Process(target=_collector_with_a_hung_round, args=(far, batch))
    killed.start()
    try:
        assert near.poll(90)
        left = [psutil.Process(pid) for pid in near.recv()]
    finally:
        killed.kill()
        killed.join()
    try:
        assert not psutil.wait_procs(left, timeout=10)[1]
    finally:
        for process in left:
            if process.is_running():
                process.kill()


def test_a_killed_analytics_round_closes_the_pipe_that_the_collector_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch a collector that waits for its whole time limit because only the forked round was killed."""
    import os
    import signal

    ctx = _spawnable_context(tmp_path, monkeypatch)
    monkeypatch.setattr(snapshot_collector, "_serve_batches", _child_with_a_hung_round)
    holder = snapshot_collector._AnalyticsHolder.start()
    try:
        holder.pipe.send(snapshot_collector._AnalyticsBatch(
            {"batch_state_dir": ctx.roots.batch_state_dir}, ctx.root, tmp_path / "s.sqlite3", (), None, None))
        assert holder.pipe.poll(60)
        os.kill(holder.pipe.recv(), signal.SIGKILL)
        assert holder.pipe.poll(60)
        with pytest.raises(EOFError):
            holder.pipe.recv()
    finally:
        holder.stop()


def test_public_wave_pagination_preserves_superseded_settlement_before_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later settlement must neither hide the original on an earlier page nor trigger a second log scan."""
    from lu_machinery.telemetry import emit, query, reader

    ctx = fixture_context(tmp_path)
    _reading(ctx, monkeypatch)
    proof = snapshot_collector._capture_visibility(ctx)
    assert proof
    batch = ctx.roots.batch_state_dir
    batch.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).replace(microsecond=0)
    before = now - timedelta(seconds=5)
    for status, at in (("failed", before), ("done", now)):
        event = emit.settlement_event({"task_id": "job", "run_nonce": "a", "repo": "open", "status": status}, now=at)
        assert emit.append_event(batch, event, now=at) == "written"
    with telemetry_router.reuse_public_wave_reads(proof):
        read = telemetry_router._open_read_for_query(batch, query.PUBLIC_CALLER, None)
        assert [e["status"] for e in read.events] == ["done"]
        monkeypatch.setattr(reader, "events", lambda *_a, **_kw: pytest.fail("as-of page re-opened the log"))
        assert [e["status"] for e in read.as_of(before).events] == ["failed"]
        assert [e["status"] for e in read.as_of(now).events] == ["done"]


def test_collector_end_to_end_serves_coordinator_delivery_projection_writer_attribution_and_two_field_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: B-02/B-03/A-COLLECTOR-DELIVERY-PROJECTION — collector drops delivery_pr_merged_at or malformed status breaks snapshot serving."""
    import os

    from lu_machinery.api import session_streams_router
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    state_helpers.cache_invalidate()
    pub_repo = "synth-org/synth-pub"
    catalog = {"pub": FleetRepo("pub", pub_repo, "pub", "public-pub", visibility="public")}
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})
    monkeypatch.setattr(session_streams_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr("lu_machinery.api.snapshot_store.load_fleet_repos", lambda: catalog)

    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    archive_dir = tasks_dir / "archive"
    archive_dir.mkdir(parents=True)
    now = datetime.now(UTC).replace(microsecond=0)
    in_win = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    out_win = (now - timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sha1, sha2, sha3 = "1" * 40, "2" * 40, "3" * 40

    (tasks_dir / "turn-a.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "turn-a", "run_nonce": "na", "status": "running", "pid": os.getpid(),
        "agent": "codex", "model": "gpt-6.2-sol", "orchestrator": {"stream": "epic:1"},
        "started_at": in_win, "repository": pub_repo,
    }))
    (tasks_dir / "writer-open.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "writer-open", "run_nonce": "wo", "status": "done", "mode": "workspace-write",
        "agent": "agy", "model": "gemini-4-neon-high", "worktree_branch": "agy/writer-open",
        "started_at": in_win, "finished_at": in_win, "parent_task_id": "turn-a", "parent_run_nonce": "na",
        "parent_stream": "epic:1", "repository": pub_repo,
    }))
    (tasks_dir / "writer-split.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "writer-split", "run_nonce": "ws", "status": "done", "mode": "workspace-write",
        "agent": "codex", "model": "gpt-6.2-sol", "head_sha": sha1, "delivery_pr": f"{pub_repo}#20",
        "delivery_prs": [f"{pub_repo}#20", f"{pub_repo}#21"], "delivery_merge_sha": sha2,
        "delivery_merged_at": in_win, "delivery_pr_merged_at": {f"{pub_repo}#20": in_win, f"{pub_repo}#21": out_win},
        "started_at": in_win, "finished_at": in_win, "parent_task_id": "turn-a", "parent_run_nonce": "na",
        "parent_stream": "epic:1", "repository": pub_repo,
    }))
    # Aged 60h delivered writer with in-window Forge merge timestamp (retained beyond 48h task mtime cutoff).
    aged_path = archive_dir / "writer-delayed.json"
    aged_ts = (now - timedelta(hours=60)).timestamp()
    aged_path.write_text(json.dumps({
        "schema_version": 2, "task_id": "writer-delayed", "run_nonce": "wd", "status": "done", "mode": "workspace-write",
        "agent": "codex", "model": "gpt-6.2-sol", "delivery_pr": f"{pub_repo}#23", "delivery_prs": [f"{pub_repo}#23"],
        "delivery_merge_sha": sha3, "delivery_pr_merged_at": {f"{pub_repo}#23": in_win},
        "started_at": out_win, "finished_at": out_win, "parent_task_id": "turn-a", "parent_run_nonce": "na",
        "parent_stream": "epic:1", "repository": pub_repo,
    }))
    os.utime(aged_path, (aged_ts, aged_ts))
    (tasks_dir / "reviewer-lookalike.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "reviewer-lookalike", "run_nonce": "rl", "status": "done", "mode": "read-only",
        "pr": 22, "delivery_pr": f"{pub_repo}#22", "delivery_merge_sha": sha1, "delivery_pr_merged_at": {f"{pub_repo}#22": in_win},
        "review_profile": "infra", "started_at": in_win, "finished_at": in_win,
        "parent_task_id": "turn-a", "parent_run_nonce": "na", "parent_stream": "epic:1", "repository": pub_repo,
    }))
    # Malformed status in archive exercises CollectorTaskBatch without crashing.
    (archive_dir / "malformed.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "malformed", "run_nonce": "mf", "status": ["done"], "repository": pub_repo,
    }))

    specs_map = {"epic:1": {"name": "StreamOne", "milestone": "Ship", "repository": "pub", "stream_ids": ["epic:1"]}}
    leases = [{"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-a", "holder_instance_id": "na", "expires_at": expires, "state": "active"}]
    monkeypatch.setattr(session_streams_router, "_coordinator_roster", lambda: specs_map)
    monkeypatch.setattr(session_streams_router, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(session_streams_router, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(session_streams_router, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(session_streams_router, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})
    monkeypatch.setattr(delegate_router, "_coordinator_task_liveness", lambda _t, now: "alive")

    pr_nodes = [
        {"number": 30, "title": "Same repo PR", "isDraft": False, "createdAt": in_win, "headRefName": "agy/writer-open", "isCrossRepository": False, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
        {"number": 31, "title": "Fork spoof PR", "isDraft": False, "createdAt": in_win, "headRefName": "agy/writer-open", "isCrossRepository": True, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
    ]
    monkeypatch.setattr(git_hygiene_router.github_client, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"r0": {"nameWithOwner": pub_repo, "isPrivate": False, "pullRequests": {"totalCount": 2, "nodes": pr_nodes}}}}), stderr=""))

    async def _noop() -> None:
        return None

    specs = [
        SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:trusted"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:details:trusted"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:public"],
    ]
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False)
    monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", _noop)
    monkeypatch.setattr(collector, "_run_host_load_sample", _noop)
    try:
        assert asyncio.run(collector.run_once()) == {s.key: True for s in specs}

        app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
        with (
            TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as trusted,
            TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public,
        ):
            r_roster = trusted.get("/api/session-streams/v1/coordinators")
            r_detail = trusted.get("/api/session-streams/v1/coordinators/epic:1")
            r_pub = public.get("/api/session-streams/v1/coordinators")
            assert r_roster.status_code == 200 and r_roster.headers.get("X-Snapshot-Source") == "store"
            assert r_detail.status_code == 200 and r_detail.headers.get("X-Snapshot-Source") == "store"
            assert r_pub.status_code == 200 and r_pub.headers.get("X-Snapshot-Source") == "store"
            assert public.get("/api/session-streams/v1/coordinators/epic:1").status_code == 403

            # Public roster strictly has name + live/resting.
            assert r_pub.json()["coordinators"] == [{"name": "CTO", "state": "resting"}, {"name": "StreamOne", "state": "live"}]
            # Trusted detail reflects per-PR Forge timestamps (#20 in-window, #21 >24h excluded), read-only reviewer lookalike
            # (#22) ignored, aged 60h delivered writer credited for in-window PR #23, only same-repo PR #30 (fork #31 excluded).
            s1 = r_detail.json()["coordinator"]
            assert s1["pull_requests"] == [{"name": "PR #30", "url": f"https://github.com/{pub_repo}/pull/30"}]
            assert s1["results_24h"]["merged_prs_count"] == 2
            assert {p["name"] for p in s1["results_24h"]["merged_prs"]} == {"PR #20", "PR #23"}
            assert s1["results_24h"]["unverifiable_merged_prs"] == 0
            assert r_detail.json()["attribution_summary"]["unreadable_tasks"] == 1
            assert s1["workers_complete"] is True

            # B02-HOT-STATUS-STALE: introducing a malformed hot task must publish updated partial snapshots, not freeze stale good ones.
            (tasks_dir / "hot-malformed.json").write_text(json.dumps({
                "schema_version": 2, "task_id": "hot-malformed", "run_nonce": "hm", "status": ["running"], "repository": pub_repo,
            }))
            delegate_router.active_snapshot(ctx).refresh()
            delegate_router.recent_snapshot(ctx).refresh()
            assert asyncio.run(collector.run_once()) == {s.key: True for s in specs}

            r_roster2 = trusted.get("/api/session-streams/v1/coordinators")
            r_detail2 = trusted.get("/api/session-streams/v1/coordinators/epic:1")
            assert r_roster2.status_code == 200 and r_detail2.status_code == 200
            assert r_roster2.json()["attribution_summary"]["complete"] is False
            assert r_roster2.json()["attribution_summary"]["unreadable_tasks"] >= 2
            assert r_detail2.json()["attribution_summary"]["complete"] is False
            assert r_detail2.json()["coordinator"]["workers_complete"] is False

            # B03-PUBLIC-OUTAGE-REPLAY: a lease-store failure must overwrite the prior good public snapshot
            # with an unavailable fail-closed snapshot instead of replaying stale fresh "live" rows.
            def _lease_outage(_c: object) -> object:
                raise FileNotFoundError("lease db unavailable")

            monkeypatch.setattr(session_streams_router, "_store", _lease_outage)
            outage_results = asyncio.run(collector.run_once())
            assert outage_results["coordinators:public"] is False
            r_pub_outage = public.get("/api/session-streams/v1/coordinators")
            assert r_pub_outage.status_code == 200
            assert r_pub_outage.headers.get("X-Snapshot-Source") == "store"
            assert r_pub_outage.headers.get("X-Snapshot-State") == "unavailable"
            assert r_pub_outage.headers.get("X-Snapshot-Age-S") == "unknown"
            assert r_pub_outage.json()["coordinators"] == []

            # Recovery restores fresh public liveness on the next collection pass.
            monkeypatch.setattr(session_streams_router, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
            assert asyncio.run(collector.run_once()) == {s.key: True for s in specs}
            r_pub_recovered = public.get("/api/session-streams/v1/coordinators")
            assert r_pub_recovered.status_code == 200
            assert r_pub_recovered.headers.get("X-Snapshot-State") == "fresh"
            assert r_pub_recovered.json()["coordinators"] == [{"name": "CTO", "state": "resting"}, {"name": "StreamOne", "state": "live"}]
    finally:
        collector.close()
    state_helpers.cache_invalidate()


@pytest.mark.parametrize(("stored_ago_s", "read_ago_s", "state", "burn", "consumers"), [
    (50, 100, "known", 7.0, True),
    (420, 100, "known", 7.0, True),  # 520 s old: the time before collection counts once, not twice
    (50, 860, "stale", None, True),  # the copy is fresh; the reading inside it passed its bound while stored
    (960, 5, "stale", None, False),
])
@pytest.mark.parametrize("mode", ["snapshot", "legacy"])
def test_served_burn_ages_and_names_tasks_only_to_the_loopback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, stored_ago_s: int, read_ago_s: int,
    state: str, burn: float | None, consumers: bool,
) -> None:
    """Defect class: a stored budget repeats an old burn as current, or a remote caller keeps reading the name of a
    task whose repository has since become private."""
    ctx = fixture_context(tmp_path)
    (ctx.roots.batch_state_dir / "tasks").mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    value = {
        "generated_at": (now - timedelta(seconds=stored_ago_s)).isoformat(), "diagnostics": {"stale": False, "data_age_s": 0, "stale_threshold_s": 900},
        "pools": {"codex:a": {}}, "pool_burn": {"tasks": [], "pools": {"codex:a": {
            "reading_state": "known", "remaining_pct": 60.0, "reading_age_s": read_ago_s,
            "read_at": (now - timedelta(seconds=stored_ago_s + read_ago_s)).isoformat(), "resets_at": None,
            "burn": {name: {"pp_per_hour": 7.0, "reason": None} for name in ("15m", "1h")},
            "consumers": {"measured_tasks": 1, "unmeasured_tasks": 0, "last_hour_tokens": 9, "top_consumers": [{
                "task_id": "once-public-run", "public": True, "lane": "epic:2955", "model": "gpt-6.2-sol",
                "role": "worker", "harness": "codex", "share_pct": 100.0, "last_hour_tokens": 9}]},
        }}},
    }
    observed = state_router._RoutingBudgetGeneration(None, "", state_helpers._ttl_clock() - stored_ago_s)
    monkeypatch.setattr(state_router, "cache_get_stored", lambda _key: ((observed, value), float(stored_ago_s)))
    monkeypatch.setattr(state_router, "schedule_cache_refresh", lambda *_args, **_kwargs: None)
    if mode == "snapshot":
        legacy = create_app(ctx, snapshot_mode="legacy", collector_mode="off", disable_background_loops=True)
        collector = SnapshotCollector(ctx, app=legacy)
        assert asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY["routing-budget:dispatch"]))
        collector.close()
    app = create_app(ctx, snapshot_mode=mode, collector_mode="external" if mode == "snapshot" else "off",
                     disable_background_loops=True)
    # No lifespan: startup would warm a budget of its own.
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    remote = TestClient(app, client=("198.51.100.1", 50000))
    for client, named in ((local, True), (remote, False)):
        response = client.get("/api/state/routing-budget")
        assert response.status_code == 200, response.text
        row = response.json()["pools"]["codex:a"]["measured_burn"]
        assert (row["reading_state"], row["burn"]["1h"]["pp_per_hour"]) == (state, burn)
        assert row["reading_age_s"] == pytest.approx(stored_ago_s + read_ago_s, abs=5)
        assert (row["remaining_pct"] is None) is (burn is None)
        assert (row["consumers"] is not None) is consumers
        shown = named and consumers
        assert ("once-public-run" in response.text, "epic:2955" in response.text) == (shown, shown)
        if consumers:
            assert row["consumers"]["top_consumers"][0]["share_pct"] == 100.0


def test_per_task_burn_series_reach_only_the_loopback_scrape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Defect class: the shared scrape names a task, or the exporter shows a pool before any budget exists as zero."""
    ctx = fixture_context(tmp_path)
    key = state_router._ctx_cache_key(ctx, "routing-budget", "dispatch", 0)

    class Silent:
        def __init__(self, *_args: object, **_kwargs: object) -> None: ...

        def collect(self) -> tuple[()]:
            return ()

    for owner, name in ((snapshot_collector, "CommsCollector"), (snapshot_collector, "FleetGitCollector"),
                        (snapshot_collector.subscriptions, "PoolPaceCollector")):
        monkeypatch.setattr(owner, name, Silent)

    public, _local = snapshot_collector._collect_prometheus_metrics(ctx)
    assert b'monitor_pool_burn_reading_state{pool="codex:a",state="unknown"} 1.0' in public
    assert b"monitor_pool_burn_pp_per_hour{" not in public

    task = {"task_id": "turn-private", "run_nonce": "nonce-1234", "pool": "codex:a", "account": "a",
            "model": "gpt-6.2-sol", "role": "coordinator", "lane": None, "harness": "codex",
            "usage_state": "incremental", "usage_reason": None, "input_tokens": 9, "uncached_input_tokens": 1,
            "output_tokens": None, "reasoning_tokens": None, "last_hour_tokens": 9, "estimated": False}
    burn = {"pools": {"codex:a": {
        "reading_state": "known", "reading_age_s": 5.0, "remaining_pct": 60.0, "consumers": None,
        "burn": {"15m": {"pp_per_hour": 4.0, "reason": None}, "1h": {"pp_per_hour": None, "reason": "no_baseline"}},
    }}, "tasks": [task]}
    observed = state_router._RoutingBudgetGeneration(None, "", state_router.state_helpers._ttl_clock())
    state_router.cache_set(key, (observed, {"pool_burn": burn}))
    public, local = snapshot_collector._collect_prometheus_metrics(ctx)
    assert b'monitor_pool_burn_pp_per_hour{pool="codex:a",window="15m"} 4.0' in public
    assert b'monitor_pool_burn_known{pool="codex:a",window="1h"} 0.0' in public
    assert b"turn-private" not in public and b"monitor_task_" not in public
    assert b'task="turn-private"' in local and b'kind="uncached_input"' in local and b'kind="output"' not in local


def test_seat_keeps_every_outcome_when_the_brief_omits_its_rows(tmp_path, monkeypatch):
    """The serving process must see the same seat history, including reasons and withheld titles."""
    ctx = fixture_context(tmp_path)
    now = datetime.now(UTC)
    items = [
        {"task_id": f"{seat}-{i}", "result": result, "code": code, "ended_at": (now - timedelta(minutes=i)).isoformat(),
         "agent": "codex", "model": "gpt-6.2-sol", "title": "Check the queue", "repository": "pub",
         "project": "Public", "title_withheld": False, "private": False}
        for i, (seat, result, code) in enumerate([
            ("codex-infra", "not_started", "route_eligibility"), ("codex-infra", "deferred", "admission_capacity"),
            ("codex-infra", "failed", "timeout"), ("codex-other", "not_started", "headroom"),
            *[("codex-other", "finished", None)] * 20, ("codex-infra", "stopped", None),
        ])
    ]
    work = {"readable": True, "complete": True, "read_at": now.isoformat(), "window_hours": 12,
            "other_servers": [], "total": 21, "failed": 1, "deferred": 1, "not_started": 2, "items": items}
    monkeypatch.setattr(fleet_workers_router, "stored_work", lambda _ctx, which: (
        (work, 0.0) if which == fleet_workers_router.ENDED_WORK else None
    ))
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: frozenset({("pub", "own/pub")}))
    spec = SNAPSHOT_SPECS_BY_KEY["monitor:brief:v1"]
    collector = SnapshotCollector(ctx, specs=(spec,), include_metrics=False)
    try:
        def write_old(ended):
            collector.writer.write_snapshot(key=spec.key, status_code=200, content_type="application/json",
                                            body=json.dumps({"ended": ended}).encode(), collected_at=now.timestamp(),
                                            stale_after_s=spec.stale_after_s)

        write_old({"state": "fresh", "age_s": 0, "window_hours": 12, "items": items})
        app = create_app(fixture_context(tmp_path), snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
        local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))

        def tasks():
            return local.get("/api/state/seat/v1?seat=codex-infra").json()["tasks"]

        before = tasks()
        assert [row["code"] for row in before["just_ended"]] == ["route_eligibility", "admission_capacity", "timeout", None]
        assert all(row["title"] is None for row in before["just_ended"])
        assert asyncio.run(collector.collect_one(spec))
        ended = local.get(spec.request_target).json()["ended"]
        assert [row["result"] for row in ended["items"]] == ["failed"] + ["finished"] * 20
        after = tasks()
        assert after["just_ended"] == before["just_ended"]
        assert after["counts"] == before["counts"]

        # A compact brief without its matching seat rows has an unknown history.
        write_old(ended)
        assert tasks()["counts"]["just_ended"] is None
    finally:
        collector.close()


def test_snapshot_collector_preserves_owner_wait_links_across_feed_and_brief(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class: snapshot-served /api/state/owner-waits/v1 or /api/monitor/brief/v1 drops validated owner-wait links."""
    from lu_machinery.api import config as api_config
    from lu_machinery.api import git_hygiene_router, journal_router
    from lu_machinery.api.config import MonitorProjects
    from lu_machinery.orchestration.fleet_repos import FleetRepo, MonitorProject

    ctx = fixture_context(tmp_path)
    now_iso = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    cli_payload = {
        "schema": "owner_wait.v1",
        "as_of": now_iso,
        "items": [
            {
                "id": "C-2939",
                "lane": "machinery",
                "what": "Review PR #2939",
                "since": now_iso,
                "blocks": ["machinery#2939"],
                "links": [
                    {"label": "PR #2939", "url": "https://github.com/fixture/machinery/pull/2939"},
                    {"label": "Projects", "url": "/projects"},
                ],
                "resolved_at": None,
            }
        ],
    }
    cli_path = tmp_path / "fake-driver-state"
    cli_path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"print(json.dumps({cli_payload!r}))\n",
        encoding="utf-8",
    )
    cli_path.chmod(0o755)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli_path))
    monkeypatch.setattr(
        journal_router,
        "load_fleet_repos",
        lambda: {
            "machinery": FleetRepo(
                key="machinery",
                local_name="machinery",
                github="fixture/machinery",
                role="public-tooling",
                visibility="public",
            )
        },
    )
    monitor = MonitorProjects(
        {"machinery": MonitorProject("mc", "Machinery", "#316abc", ("owner_waits",), 0)},
        frozenset(),
        frozenset(),
        {"machinery": "fixture/machinery"},
        {},
    )
    monkeypatch.setattr(journal_router, "monitor_projects", lambda: monitor)
    monkeypatch.setattr(api_config, "monitor_projects", lambda: monitor)
    monkeypatch.setattr(
        journal_router,
        "confirmed_public_by_key",
        lambda _ctx: frozenset({("machinery", "fixture/machinery")}),
    )
    monkeypatch.setattr(
        git_hygiene_router,
        "confirmed_public_by_key",
        lambda _ctx: frozenset({("machinery", "fixture/machinery")}),
    )

    state_helpers.cache_invalidate()
    specs = (
        SNAPSHOT_SPECS_BY_KEY["owner-waits:default"],
        SNAPSHOT_SPECS_BY_KEY["owner-waits:monitor"],
        SNAPSHOT_SPECS_BY_KEY["monitor:brief:v1"],
    )
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False)
    try:
        results = asyncio.run(collector.run_once())
        assert results == {s.key: True for s in specs}

        app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
        local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
        expected_links = [
            {"label": "PR #2939", "url": "https://github.com/fixture/machinery/pull/2939"},
            {"label": "Projects", "url": "/projects"},
        ]

        default_resp = local.get("/api/state/owner-waits/v1")
        assert default_resp.status_code == 200
        assert default_resp.headers.get("X-Snapshot-Source") == "store"
        assert default_resp.json()["items"][0]["links"] == expected_links

        monitor_resp = local.get("/api/state/owner-waits/v1?view=monitor")
        assert monitor_resp.status_code == 200
        assert monitor_resp.headers.get("X-Snapshot-Source") == "store"
        assert monitor_resp.json()["items"][0]["links"] == expected_links

        brief_resp = local.get("/api/monitor/brief/v1")
        assert brief_resp.status_code == 200
        assert brief_resp.headers.get("X-Snapshot-Source") == "store"
        assert brief_resp.json()["needs_answer"]["items"][0]["links"] == expected_links
        assert brief_resp.json()["needs_answer"]["owner_waits"]["items"][0]["links"] == expected_links
    finally:
        collector.close()
    state_helpers.cache_invalidate()


@pytest.mark.usefixtures("public_registry")
def test_release_page_refreshes_after_background_exhaustion_and_fails_closed_on_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: unrelated core sends starve page one, or a failed refresh renews stale release evidence."""
    from lu_machinery.api import releases_router
    from lu_machinery.common import github_client

    ctx = fixture_context(tmp_path)
    spec = SNAPSHOT_SPECS_BY_KEY["releases:v1:p1"]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(releases_router, "_release_repository", lambda ctx: "org/machinery")
    monkeypatch.setattr(releases_router, "_repo", lambda key: None)
    monkeypatch.setattr(releases_router, "_rehearsals", lambda: {})
    sends = []

    def transport(method, endpoint, headers, body, timeout):
        if endpoint.startswith("search/issues?"):
            return github_client.Response(200, {}, b'{"incomplete_results":false,"items":[]}')
        assert endpoint.startswith("repos/org/machinery/releases?")
        sends.append(endpoint)
        releases = [{"tag_name": f"v0.1.{len(sends)}", "draft": False}]
        return github_client.Response(200, {}, json.dumps(releases).encode())

    real_client = github_client.GitHubClient

    def make_client(**kwargs):
        return real_client(cache_dir=tmp_path / "github", transport=transport,
                           env={"GH_HOST": "github.com", "GH_TOKEN": "fixture-token"}, **kwargs)

    monkeypatch.setattr(github_client, "GitHubClient", make_client)
    collector = SnapshotCollector(ctx, specs=(spec,), core_budget_per_hour=600, include_metrics=False)

    def confirm_visibility():
        reading = _public_reading(datetime.fromtimestamp(now, UTC).isoformat())
        state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), reading)

    with TestClient(create_app(ctx, snapshot_mode="snapshot", collector_mode="external"),
                    client=("127.0.0.1", 50000)) as client:
        try:
            confirm_visibility()
            assert asyncio.run(collector.collect_one(spec))
            background = collector.github_caller_budget
            for _ in range(600):
                if not background.reserve(now)[0]:
                    break
                background.release(now, charged=True)
            assert background.peek_refusal(now) is not None
            now += 120
            confirm_visibility()
            assert asyncio.run(collector.collect_one(spec))
            assert len(sends) == 2
            assert background.charged_count(now) == 560
            now += 120
            confirm_visibility()
            github = make_client()
            with github._db() as db:
                github_client._store_budget(db, github.scope, "core", 1500, int(now) + 3600, now=now)
            assert not asyncio.run(collector.collect_one(spec))
            response = client.get(spec.path)
            assert response.status_code == 200
            assert response.json()["releases"][0]["version"] == "0.1.2"
            assert float(response.headers["X-Snapshot-Age-S"]) == 120
            assert len(sends) == 2
            now += 91
            assert client.get(spec.path).status_code == 503
        finally:
            collector.close()
            state_helpers.cache_invalidate()


def test_release_reserve_shares_the_inflight_headroom_and_returns_uncharged_slots(tmp_path: Path) -> None:
    """Defect class: a second budget double-spends the final shared slot or loses it after a 304."""
    from lu_machinery.common import github_client

    now = time.time()
    total = github_client.CallerBudget(max_core_calls=42, core_headroom_floor=1500)
    spec = SNAPSHOT_SPECS_BY_KEY["releases:v1:p1"]
    collector = SnapshotCollector(fixture_context(tmp_path), specs=(spec,), github_caller_budget=total)
    try:
        background = collector.github_caller_budget
        last_slot = (1501, int(now) + 3600)
        assert total.reserve(now, observed_core=last_slot)[0]
        refusal = background.peek_refusal(now, observed_core=last_slot)
        assert refusal is not None and refusal[0] == "core_below_landing_reserve"
        assert not background.reserve(now, observed_core=last_slot)[0]
        total.release(now, charged=False)
        assert background.reserve(now, observed_core=last_slot)[0]
        assert not total.reserve(now, observed_core=last_slot)[0]
        background.release(now, charged=False)
        assert total.charged_count(now) == background.charged_count(now) == 0
        assert background.snapshot(now)["in_flight"] == total.snapshot(now)["in_flight"] == 0
        for _ in range(2):
            assert background.reserve(now)[0]
            background.release(now, charged=True)
        assert not background.reserve(now)[0]
        assert total.reserve(now)[0]
        total.release(now, charged=True)
        assert total.charged_count(now) == 3
    finally:
        collector.close()


@pytest.mark.parametrize("group", ["milestones", "planning"])
def test_interrupted_refresh_waits_for_enough_sends_to_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group: str,
) -> None:
    """Defect class: a rolling window reopens one slot and every retry spends it on the same first page."""
    from lu_machinery.common import github_client

    ctx = fixture_context(tmp_path)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    budget = github_client.CallerBudget(max_core_calls=2)
    budget.release(now - 120, charged=True)
    collector = SnapshotCollector(ctx, specs=(), github_caller_budget=budget, include_metrics=False)
    monkeypatch.setattr(collector, "_github_core_refusal", lambda: budget.peek_refusal(now))
    monkeypatch.setattr(milestones_router, "_confirmed", lambda ctx: frozenset())
    monkeypatch.setattr(planning, "collect_meters", lambda: None)
    sends = []

    def collect(**kwargs):
        for page in (1, 2):
            if not budget.reserve(now)[0]:
                break
            sends.append(page)
            budget.release(now, charged=True)
        if group == "planning":
            return planning.IssueSnapshot(frozenset(), {}, {}, {}, frozenset(), 0, forge_reads={"core": page})
        return {"repositories": [{"rest_reads": page}]}

    if group == "planning":
        monkeypatch.setattr(planning, "collect_issues", collect)
        key = state_helpers.ctx_scoped_ttl_key(ctx, "planning", "issues", ctx.roots)
        refresh = collector._prep_planning
    else:
        monkeypatch.setattr(milestones_router, "collect_milestones", collect)
        key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones")
        refresh = collector._prep_milestones
    previous: object = {"repositories": [{"rest_reads": 2}]}
    if group == "planning":
        previous = planning.IssueSnapshot(frozenset(), {}, {}, {}, frozenset(), 0, forge_reads={"core": 2})
    state_helpers.cache_set(key, previous)
    with state_helpers._ttl_cache_lock:
        stamp, value = state_helpers._ttl_cache[key]
        state_helpers._ttl_cache[key] = (stamp - 301, value)
    try:
        refresh()
        assert sends == [1]
        now += 3480
        refresh()
        assert sends == [1]
        retained = state_helpers.cache_get_stored(key)
        assert retained is not None and retained[0] is previous
        now += 120
        refresh()
        assert sends == [1, 1, 2]
        updated = state_helpers.cache_get_stored(key)
        assert updated is not None and updated[0] is not previous
    finally:
        collector.close()
        state_helpers.cache_invalidate()


def test_planning_recovers_when_its_own_rolling_budget_reopens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: planning retries too early with a single slot or waits an extra hour after both slots reopen."""
    ctx = fixture_context(tmp_path)
    now = 100.0  # whole seconds add up exactly; a real reading can miss the reopening by its last decimal
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now)
    budget = planning._HourlyBudget(2)
    monkeypatch.setattr(planning, "_CORE_BUDGET", budget)
    monkeypatch.setattr(planning, "collect_meters", lambda: None)
    collector = SnapshotCollector(ctx, specs=(), include_metrics=False)
    monkeypatch.setattr(collector, "_github_core_refusal", lambda: None)
    key = state_helpers.ctx_scoped_ttl_key(ctx, "planning", "issues", ctx.roots)
    previous = planning.IssueSnapshot(frozenset(), {}, {}, {}, frozenset(), 0, forge_reads={"core": 2})
    state_helpers.cache_set(key, previous)
    now += 360
    assert budget.admit()
    now += 120
    assert budget.admit()
    now += 120
    attempts = []

    def collect():
        attempts.append(now)
        reads = sum(budget.admit() for _ in range(2))
        return planning.IssueSnapshot(frozenset(), {}, {}, {}, frozenset(), 0,
                                      forge_reads={"core": reads, "core_refused": 2 - reads})

    monkeypatch.setattr(planning, "collect_issues", collect)
    try:
        collector._prep_planning()
        now += 3360
        collector._prep_planning()
        assert len(attempts) == 1
        now += 120
        collector._prep_planning()
        assert len(attempts) == 2
        updated = state_helpers.cache_get_stored(key)
        assert updated is not None and isinstance(updated[0], planning.IssueSnapshot)
        assert updated[0].forge_reads["core"] == 2
    finally:
        collector.close()
        state_helpers.cache_invalidate()


@pytest.mark.usefixtures("public_registry")
def test_snapshot_collector_conditional_etag_revalidation_does_not_charge_core_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class (AC-01): snapshot_collector drops If-None-Match headers, errors on 304, or charges 304 against core budget."""
    from lu_machinery import github_rest_cache
    from lu_machinery.common import github_client
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    ctx = fixture_context(tmp_path)
    cache_dir = tmp_path / "gh-cache"
    now = [10_000.0]
    sent: list[tuple[str, str | None]] = []
    fixture_repo = FleetRepo(
        key="public",
        local_name="public",
        github="fixture/public",
        role="public-monorepo",
        visibility="public",
    )
    monkeypatch.setattr(milestones_router, "load_fleet_repos", lambda: {"public": fixture_repo})
    monkeypatch.setattr(
        milestones_router,
        "_confirmed",
        lambda _ctx: frozenset({("public", "fixture/public")}),
    )

    def transport(method: str, endpoint: str, headers: dict[str, str], body: bytes | None, timeout: float) -> github_client.Response:
        assert method == "GET"
        inm = headers.get("If-None-Match")
        sent.append((endpoint, inm))
        if "milestones?" in endpoint:
            if inm == '"ms-v1"':
                return github_client.Response(
                    304,
                    {"etag": '"ms-v1"', "X-RateLimit-Remaining": "4500", "X-RateLimit-Reset": "13600"},
                    b"",
                )
            return github_client.Response(
                200,
                {"etag": '"ms-v1"', "X-RateLimit-Remaining": "4499", "X-RateLimit-Reset": "13600"},
                json.dumps([
                    {"number": 1, "title": "M1", "state": "open", "open_issues": 1, "closed_issues": 2, "description": "d"}
                ]).encode(),
            )
        if "issues?milestone=*" in endpoint:
            if inm == '"ms-issues-v1"':
                return github_client.Response(
                    304,
                    {"etag": '"ms-issues-v1"', "X-RateLimit-Remaining": "4500", "X-RateLimit-Reset": "13600"},
                    b"",
                )
            return github_client.Response(
                200,
                {"etag": '"ms-issues-v1"', "X-RateLimit-Remaining": "4498", "X-RateLimit-Reset": "13600"},
                json.dumps([
                    {"number": 10, "title": "Issue 10", "state": "open", "milestone": {"number": 1}, "labels": []}
                ]).encode(),
            )
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    real_client = github_client.GitHubClient

    def make_client(**kwargs: Any) -> github_client.GitHubClient:
        return real_client(
            cache_dir=cache_dir,
            transport=transport,
            clock=lambda: now[0],
            env={"GH_HOST": "github.com", "GH_TOKEN": "fixture-token"},
            **kwargs,
        )

    monkeypatch.setattr(github_client, "GitHubClient", make_client)
    monkeypatch.setattr(milestones_router, "shared_cache", lambda: github_rest_cache.GitHubRestCache())
    state_helpers.cache_invalidate()
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())

    budget = github_client.CallerBudget(max_core_calls=10, window_seconds=3600.0, core_headroom_floor=1500, name="snapshot_collector")
    collector = SnapshotCollector(
        ctx,
        specs=(SNAPSHOT_SPECS_BY_KEY["milestones:default"],),
        include_metrics=False,
        github_caller_budget=budget,
        github_client_factory=make_client,
    )
    try:
        # First pass: uncached 200s populate ETags and charge the per-caller core budget.
        collector._prep_milestones()
        first_charged = budget.charged_count(now[0])
        assert first_charged > 0
        ms_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones")
        first_stored = state_helpers.cache_get_stored(ms_key)
        assert first_stored is not None and first_stored[0]["status"] == "ok"
        assert all(inm is None for _, inm in sent)

        # Force TTL expiry so _prep_milestones refreshes again against the same resources.
        sent.clear()
        state_helpers.cache_invalidate(ms_key)
        now[0] += 360.0
        collector._prep_milestones()

        # Second pass: every request carried If-None-Match, received 304 Not Modified, reused cached payloads,
        # and charged ZERO additional fresh core budget.
        assert sent and all(inm in {'"ms-v1"', '"ms-issues-v1"'} for _, inm in sent)
        assert budget.charged_count(now[0]) == first_charged
        second_stored = state_helpers.cache_get_stored(ms_key)
        assert second_stored is not None and second_stored[0]["status"] == "ok"
        assert second_stored[0]["repositories"][0]["milestones"][0]["title"] == "M1"
    finally:
        collector.close()
        state_helpers.cache_invalidate()


@pytest.mark.usefixtures("public_registry")
def test_snapshot_collector_enforces_per_caller_budget_and_headroom_floor_yielding_gracefully(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class (AC-02): snapshot_collector ignores per-caller REST budget or headroom floor and drains shared core to zero."""
    from lu_machinery import github_rest_cache
    from lu_machinery.common import github_client

    ctx = fixture_context(tmp_path)
    cache_dir = tmp_path / "gh-cache"
    now = [20_000.0]
    transport_calls: list[str] = []

    def transport(method: str, endpoint: str, headers: dict[str, str], body: bytes | None, timeout: float) -> github_client.Response:
        transport_calls.append(endpoint)
        return github_client.Response(
            200,
            {"etag": '"v1"', "X-RateLimit-Remaining": "4500", "X-RateLimit-Reset": "23600"},
            b"[]",
        )

    real_client = github_client.GitHubClient

    def make_client(**kwargs: Any) -> github_client.GitHubClient:
        return real_client(
            cache_dir=cache_dir,
            transport=transport,
            clock=lambda: now[0],
            env={"GH_HOST": "github.com", "GH_TOKEN": "fixture-token"},
            **kwargs,
        )

    monkeypatch.setattr(github_client, "GitHubClient", make_client)
    monkeypatch.setattr(milestones_router, "shared_cache", lambda: github_rest_cache.GitHubRestCache())
    state_helpers.cache_invalidate()
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())

    # Part A: per-caller budget exhausted (2/2 spent) -> collector yields gracefully and preserves last-good cache.
    budget = github_client.CallerBudget(max_core_calls=2, window_seconds=3600.0, core_headroom_floor=1500, name="snapshot_collector")
    budget.release(now[0], charged=True)
    budget.release(now[0], charged=True)
    assert budget.charged_count(now[0]) == 2

    ms_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones")
    last_good = {"status": "ok", "observed_at": "2026-12-18T00:00:00Z", "repositories": [{"key": "public", "milestones": []}]}
    state_helpers.cache_set(ms_key, last_good)
    planning_calls: list[str] = []
    meter_calls: list[str] = []
    monkeypatch.setattr(planning, "collect_issues", lambda: planning_calls.append("issues") or {})
    monkeypatch.setattr(planning, "collect_meters", lambda: meter_calls.append("meters") or {})

    collector = SnapshotCollector(
        ctx,
        specs=(SNAPSHOT_SPECS_BY_KEY["milestones:default"],),
        include_metrics=False,
        github_caller_budget=budget,
        github_client_factory=make_client,
    )
    try:
        # Force expiry on milestones cache check by bypassing age with a fresh empty key for planning.
        collector._prep_milestones()
        collector._prep_planning()
        assert transport_calls == []
        assert planning_calls == []
        # Non-GitHub Prometheus meters still refresh even while GitHub core budget is yielded.
        assert meter_calls == ["meters"]
        assert state_helpers.cache_get_stored(ms_key)[0] == last_good
    finally:
        collector.close()

    # Part B: shared core pool drops below collector headroom floor (1200 < 1500, still > 500 LANDING_RESERVE)
    # -> background collector yields with zero transport calls, preserving headroom for interactive callers.
    seed_client = make_client()
    with seed_client._db() as db:
        github_client._store_budget(db, seed_client.scope, "core", 1200, int(now[0]) + 3600, now=now[0])

    fresh_budget = github_client.CallerBudget(max_core_calls=50, window_seconds=3600.0, core_headroom_floor=1500, name="snapshot_collector")
    collector2 = SnapshotCollector(
        ctx,
        specs=(SNAPSHOT_SPECS_BY_KEY["milestones:default"],),
        include_metrics=False,
        github_caller_budget=fresh_budget,
        github_client_factory=make_client,
    )
    try:
        state_helpers.cache_invalidate(ms_key)
        collector2._prep_milestones()
        collector2._prep_planning()
        assert transport_calls == []
        assert planning_calls == []
        # Interactive caller (no background headroom floor) is still admitted at remaining=1200.
        interactive_res = make_client().request("GET", "repos/o/r/actions/workflows")
        assert interactive_res.status == 200
        assert transport_calls == ["repos/o/r/actions/workflows"]
    finally:
        collector2.close()
        state_helpers.cache_invalidate()


@pytest.mark.usefixtures("public_registry")
def test_snapshot_collector_preserves_last_good_cache_on_mid_refresh_budget_refusal_and_renders_cache_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class (F3): a mid-refresh budget refusal overwrites a complete TTL entry or lets ASGI schedule a background refresh."""
    from lu_machinery import github_rest_cache
    from lu_machinery.common import github_client
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    ctx = fixture_context(tmp_path)
    cache_dir = tmp_path / "gh-cache"
    now = [30_000.0]
    fixture_repo = FleetRepo(
        key="public",
        local_name="public",
        github="fixture/public",
        role="public-monorepo",
        visibility="public",
    )
    monkeypatch.setattr(milestones_router, "load_fleet_repos", lambda: {"public": fixture_repo})
    monkeypatch.setattr(
        milestones_router,
        "_confirmed",
        lambda _ctx: frozenset({("public", "fixture/public")}),
    )

    transport_calls: list[str] = []

    def transport(method: str, endpoint: str, headers: dict[str, str], body: bytes | None, timeout: float) -> github_client.Response:
        transport_calls.append(endpoint)
        if "milestones?" in endpoint:
            return github_client.Response(
                200,
                {"etag": '"ms-v1"', "X-RateLimit-Remaining": "4500", "X-RateLimit-Reset": "33600"},
                json.dumps([
                    {"number": 1, "title": "M1", "state": "open", "open_issues": 1, "closed_issues": 2, "description": "d"}
                ]).encode(),
            )
        raise AssertionError(f"second call should have been refused by caller budget: {endpoint}")

    real_client = github_client.GitHubClient

    def make_client(**kwargs: Any) -> github_client.GitHubClient:
        return real_client(
            cache_dir=cache_dir,
            transport=transport,
            clock=lambda: now[0],
            env={"GH_HOST": "github.com", "GH_TOKEN": "fixture-token"},
            **kwargs,
        )

    monkeypatch.setattr(github_client, "GitHubClient", make_client)
    monkeypatch.setattr(milestones_router, "shared_cache", lambda: github_rest_cache.GitHubRestCache())
    scheduled: list[str] = []
    monkeypatch.setattr(
        milestones_router,
        "schedule_cache_refresh",
        lambda key, *_a, **_kw: scheduled.append(key),
    )

    state_helpers.cache_invalidate()
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())
    ms_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones")
    complete_entry = {
        "status": "ok",
        "observed_at": datetime.now(UTC).isoformat(),
        "_confirmed_public_pairs": frozenset({("public", "fixture/public")}),
        "repositories": [
            {
                "key": "public",
                "name": "public",
                "repository": "fixture/public",
                "private": False,
                "status": "ok",
                "reason": None,
                "observed_at": datetime.now(UTC).isoformat(),
                "rest_reads": 2,
                "milestones": [{"number": 1, "title": "Complete M1", "open_issues": 1, "closed_issues": 2, "issues": []}],
            }
        ],
    }
    # Seed a complete TTL entry that is already expired (age > REFRESH_SECONDS) so prep attempts a refresh.
    state_helpers.cache_set(ms_key, complete_entry)
    orig_get_stored = snapshot_collector.cache_get_stored
    monkeypatch.setattr(
        snapshot_collector,
        "cache_get_stored",
        lambda key: (complete_entry, milestones_router.REFRESH_SECONDS + 10.0) if key == ms_key else orig_get_stored(key),
    )

    # Budget has only 1 call left: milestones list uses it, milestone issues hits CallerBudget refusal mid-refresh.
    budget = github_client.CallerBudget(max_core_calls=1, window_seconds=3600.0, core_headroom_floor=1500, name="snapshot_collector")
    collector = SnapshotCollector(
        ctx,
        specs=(SNAPSHOT_SPECS_BY_KEY["milestones:default"],),
        include_metrics=False,
        github_caller_budget=budget,
        github_client_factory=make_client,
    )
    try:
        collector._prep_milestones()
        assert len(transport_calls) == 1
        assert budget.refusal_count() >= 1
        # The complete TTL entry must remain intact (NOT overwritten with partial/github_unavailable).
        kept = orig_get_stored(ms_key)
        assert kept is not None and kept[0] == complete_entry

        # Executing the milestone spec after prep yielded must render cache-only and schedule ZERO background refreshes.
        status_code, _headers, body = asyncio.run(collector._execute_spec(SNAPSHOT_SPECS_BY_KEY["milestones:default"]))
        assert status_code == 200
        rendered = json.loads(body)
        assert rendered["status"] == "ok"
        assert rendered["repositories"][0]["milestones"][0]["title"] == "Complete M1"
        assert scheduled == []
    finally:
        collector.close()
        state_helpers.cache_invalidate()


@pytest.mark.usefixtures("public_registry")
def test_snapshot_collector_preserves_complete_milestone_history_on_upstream_429(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class (F3): an upstream HTTP 429 on milestone history after local admission replaces complete history."""
    from lu_machinery import github_rest_cache
    from lu_machinery.common import github_client
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    ctx = fixture_context(tmp_path)
    cache_dir = tmp_path / "gh-cache"
    now = [40_000.0]
    fixture_repo = FleetRepo(
        key="public",
        local_name="public",
        github="fixture/public",
        role="public-monorepo",
        visibility="public",
    )
    monkeypatch.setattr(milestones_router, "load_fleet_repos", lambda: {"public": fixture_repo})
    monkeypatch.setattr(
        milestones_router,
        "_confirmed",
        lambda _ctx: frozenset({("public", "fixture/public")}),
    )

    transport_calls: list[str] = []

    def transport(method: str, endpoint: str, headers: dict[str, str], body: bytes | None, timeout: float) -> github_client.Response:
        transport_calls.append(endpoint)
        return github_client.Response(429, {"Retry-After": "120"}, b'{"message": "rate limit"}')

    real_client = github_client.GitHubClient

    def make_client(**kwargs: Any) -> github_client.GitHubClient:
        return real_client(
            cache_dir=cache_dir,
            transport=transport,
            clock=lambda: now[0],
            env={"GH_HOST": "github.com", "GH_TOKEN": "fixture-token"},
            **kwargs,
        )

    monkeypatch.setattr(github_client, "GitHubClient", make_client)
    monkeypatch.setattr(milestones_router, "shared_cache", lambda: github_rest_cache.GitHubRestCache())
    state_helpers.cache_invalidate()
    hist_key = state_helpers.ctx_scoped_ttl_key(ctx, "milestones_history")
    complete_history = {
        "status": "ok",
        "observed_at": datetime.now(UTC).isoformat(),
        "window_days": 14,
        "today_utc": "2026-12-17",
        "_confirmed_public_pairs": frozenset({("public", "fixture/public")}),
        "repositories": [{"key": "public", "covered": True, "status": "ok", "days": []}],
    }
    state_helpers.cache_set(hist_key, complete_history)
    orig_get_stored = snapshot_collector.cache_get_stored
    monkeypatch.setattr(
        snapshot_collector,
        "cache_get_stored",
        lambda key: (complete_history, milestones_router.HISTORY_REFRESH_SECONDS + 10.0) if key == hist_key else orig_get_stored(key),
    )

    # Plenty of local caller budget so local admission succeeds and upstream HTTP 429 triggers the refusal.
    budget = github_client.CallerBudget(max_core_calls=50, window_seconds=3600.0, core_headroom_floor=1500, name="snapshot_collector")
    collector = SnapshotCollector(
        ctx,
        specs=(SNAPSHOT_SPECS_BY_KEY["milestones:default"],),
        include_metrics=False,
        github_caller_budget=budget,
        github_client_factory=make_client,
    )
    try:
        collector._prep_milestones_history()
        assert len(transport_calls) == 1
        assert budget.refusal_count() >= 1
        kept = orig_get_stored(hist_key)
        assert kept is not None and kept[0] == complete_history
    finally:
        collector.close()
        state_helpers.cache_invalidate()


def test_scheduled_jobs_are_not_cut_short_by_browser_deadline_or_extended_by_http_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI

    from lu_machinery.api import resilience

    app = FastAPI()
    app.middleware("http")(resilience.resilience_middleware)

    @app.get("/{path:path}")
    async def probe() -> dict[str, bool]:
        return {"ok": True}

    # Observe the deadline the real middleware arms without waiting out a timeout.
    timeout = asyncio.timeout
    deadlines = []

    def observe(delay: float | None) -> asyncio.Timeout:
        deadlines.append(delay)
        return timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", observe)
    collector = SnapshotCollector(fixture_context(tmp_path), app=app, include_metrics=False)
    try:
        for key in ("state:pages:v1", "telemetry:process-report:trusted", "telemetry:process-report:public"):
            spec = SNAPSHOT_SPECS_BY_KEY[key]
            status, _, _ = asyncio.run(collector._execute_spec(spec))
            assert status == 200 and deadlines[-1] == spec.timeout_s
            response = TestClient(app).get(spec.request_target, headers={"x-lu-probe": "verify", "x-timeout": "90"})
            assert response.status_code == 200 and deadlines[-1] == resilience.request_timeout_s()
    finally:
        collector.close()


def test_analytics_children_skip_only_superseded_rows_in_their_own_scope(tmp_path, monkeypatch):
    """Catch a repeated full decode, a public child inheriting a trusted index, or a stale result after an append."""
    from contextlib import asynccontextmanager

    from lu_machinery.api import model_stats_rows as rows

    ctx = fixture_context(tmp_path)
    _reading(ctx, monkeypatch)
    state = ctx.roots.batch_state_dir
    ledger = rows.rows_path(state)
    ledger.parent.mkdir(parents=True, exist_ok=True)

    def line(task, duration):
        return json.dumps({"schema": rows.ROW_SCHEMA, "task_id": task, "duration_s": duration,
                           "tokens": {"fresh_input": 0, "cached_input": 0, "output": 0}}).encode() + b"\n"

    old, other, current = line("first", 1), line("second", 2), line("first", 3)
    ledger.write_bytes(old + other + current + b"bad\n")
    decoded = []
    load = rows._load_line

    def track(raw):
        decoded.append(raw)
        return load(raw)

    monkeypatch.setattr(rows, "_load_line", track)
    readings = []

    async def render(batch, output):
        readings.append(await asyncio.to_thread(rows.read_rows, state, independent=batch.proof is not None))

    @asynccontextmanager
    async def pipe(batch, _holders):
        # Exercise both ends of the child protocol without starting a second event loop on this thread.
        parent, child = snapshot_collector.multiprocessing.Pipe()
        with parent, child:
            index = snapshot_collector._SnapshotTaskIndex(state / "tasks")
            await asyncio.to_thread(snapshot_collector._analytics_child, batch, index, child)
            yield parent

    monkeypatch.setattr(snapshot_collector, "_render_analytics", render)
    monkeypatch.setattr(snapshot_collector, "_analytics_pipe", pipe)
    collector = SnapshotCollector(ctx, include_metrics=False)
    collector.writer.open()
    try:
        for scope in ("", ":public", "", ":public"):
            expected = rows.read_rows(state)
            decoded.clear()
            spec = SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page" + scope]
            asyncio.run(collector._run_analytics([spec]))
            assert readings[-1] == expected
            if len(readings) <= 2:
                assert old in decoded
            else:
                assert old not in decoded
                assert current in decoded and other in decoded
            if len(readings) == 2:
                rows.append_row(state, json.loads(line("third", 4)))
    finally:
        collector.close()


def test_idle_views_wake_once_and_regular_reads_keep_their_interval(tmp_path, monkeypatch):
    """Unopened views sleep, but the first dispatch after a quiet day must still have a usable budget."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    specs = [SNAPSHOT_SPECS_BY_KEY[f"telemetry:{name}:trusted"] for name in ("tasks", "capacity")]
    opened, idle = specs
    warm = SNAPSHOT_SPECS_BY_KEY["fleet:seats"]
    budgets = [SNAPSHOT_SPECS_BY_KEY[f"routing-budget:{kind}"] for kind in ("dispatch", "acp")]
    specs.extend([warm, *budgets])
    calls = []

    async def render(spec):
        calls.append((spec.key, now))
        if spec in budgets:
            return 200, {"content-type": "application/json"}, b'{"agents":{"example":{"eligible":true}}}'
        return 200, {"content-type": "application/json"}, b'{"ok":true}'

    async def exercise():
        nonlocal now
        collector = SnapshotCollector(ctx, specs=specs, include_metrics=False, job_runner=render)
        stop = asyncio.Event()
        client = TestClient(create_app(ctx, snapshot_mode="snapshot", collector_mode="external"),
                            base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
        ticks = iter([(86400, False), (1, True), (60, True), (60, True), (120, True), (600, False), (600, False)])

        async def tick():
            nonlocal now
            if collector._bg_tasks:
                await asyncio.gather(*collector._bg_tasks)
            step = next(ticks, None)
            if step is None:
                stop.set()
                return
            delta, read = step
            if now == 87400:
                for spec in budgets:
                    response = client.get(spec.request_target)
                    assert response.headers["X-Snapshot-State"] == "fresh"
                    assert response.json()["agents"]["example"]["eligible"] is True
            now += delta
            if read:
                assert client.get(opened.path).status_code == 200

        monkeypatch.setattr(stop, "wait", tick)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        try:
            with client:
                await collector.run_forever(stop_event=stop)
        finally:
            collector.close()

    asyncio.run(exercise())
    assert [t for key, t in calls if key == idle.key] == [1000]
    assert (warm.key, 87400) in calls
    assert [t for key, t in calls if key == opened.key] == [1000, 87401, 87521, 87641]


async def _drain_bg(
    collector: SnapshotCollector,
    *,
    keep: set[asyncio.Task[Any]] | None = None,
    per_round_s: float = 2.0,
    max_rounds: int = 32,
) -> None:
    """Wait for pending background tasks except ``keep`` without spinning on done tasks."""
    kept = keep or set()
    for _ in range(max_rounds):
        pending = [t for t in list(collector._bg_tasks) if t not in kept and not t.done()]
        if not pending:
            return
        await asyncio.wait_for(asyncio.gather(*pending), timeout=per_round_s)
    raise AssertionError("background tasks did not settle within max_rounds")


def _bg_spec_task(collector: SnapshotCollector, spec_key: str) -> asyncio.Task[Any]:
    """Return the pending ``_run_local_spec`` task for ``spec_key``."""
    for task in list(collector._bg_tasks):
        if task.done():
            continue
        frame = getattr(task.get_coro(), "cr_frame", None)
        spec = frame.f_locals.get("spec") if frame is not None else None
        if getattr(spec, "key", None) == spec_key:
            return task
    raise AssertionError(f"no pending background task for {spec_key!r}")


@pytest.mark.timeout(20)
def test_quick_views_refresh_on_interval_while_slow_statistics_job_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (AC-01): blocking startup pass, missing wave-4 startup wait, or shared slots starve quick/composite views."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    specs = (
        SNAPSHOT_SPECS_BY_KEY["ops:alerts"],
        SNAPSHOT_SPECS_BY_KEY["fleet:workers"],
        SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page"],
        SNAPSHOT_SPECS_BY_KEY["monitor:brief:v1"],
    )
    calls: list[tuple[str, float]] = []

    async def exercise() -> None:
        nonlocal now
        stats_started = asyncio.Event()
        release_stats = asyncio.Event()
        stats_done = asyncio.Event()
        workers_started = asyncio.Event()
        release_workers = asyncio.Event()
        alerts_done = asyncio.Event()
        brief_started = asyncio.Event()
        stats_bg: asyncio.Task[Any] | None = None

        async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            if spec.key == "model-stats:7d:page":
                stats_started.set()
                await release_stats.wait()
                calls.append((spec.key, now))
                stats_done.set()
                return 200, {"content-type": "application/json"}, b'{"status":"ok","age_seconds":0}'
            if spec.key == "fleet:workers" and now == 1000.0:
                workers_started.set()
                await release_workers.wait()
            elif spec.key == "monitor:brief:v1":
                brief_started.set()
            calls.append((spec.key, now))
            if spec.key == "ops:alerts" and now == 1000.0:
                alerts_done.set()
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        collector = SnapshotCollector(ctx, specs=specs, concurrency=3, include_metrics=False, job_runner=runner)
        stop = asyncio.Event()
        steps = iter([1030.0, 1060.0])

        async def tick() -> None:
            nonlocal now, stats_bg
            await asyncio.wait_for(stats_started.wait(), timeout=2.0)
            if stats_bg is None:
                stats_bg = next(t for t in collector._bg_tasks if "analytics" in str(t.get_coro()))
            if not release_workers.is_set():
                await asyncio.wait_for(asyncio.gather(alerts_done.wait(), workers_started.wait()), timeout=2.0)
                # Wave-4 composite view must wait for its wave-0 prerequisite even with a free slot.
                assert not brief_started.is_set()
                release_workers.set()
            await _drain_bg(collector, keep={stats_bg})
            next_now = next(steps, None)
            if next_now is None:
                assert not release_stats.is_set()
                assert not stats_done.is_set()
                release_stats.set()
                await asyncio.wait_for(stats_done.wait(), timeout=2.0)
                await stats_bg
                stop.set()
                return
            now = next_now

        monkeypatch.setattr(stop, "wait", tick)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
        finally:
            release_workers.set()
            release_stats.set()
            stop.set()
            collector.close()

    asyncio.run(exercise())
    assert [t for k, t in calls if k == "ops:alerts"] == [1000.0, 1030.0, 1060.0]
    assert [t for k, t in calls if k == "fleet:workers"] == [1000.0, 1030.0, 1060.0]
    assert [t for k, t in calls if k == "monitor:brief:v1"] == [1000.0, 1060.0]
    assert [t for k, t in calls if k == "model-stats:7d:page"] == [1060.0]
    # Composite wave 4 ran after its wave 0 prerequisites on the first pass.
    first_order = [k for k, t in calls if t == 1000.0]
    assert first_order.index("monitor:brief:v1") > first_order.index("ops:alerts")
    assert first_order.index("monitor:brief:v1") > first_order.index("fleet:workers")


@pytest.mark.timeout(20)
def test_first_pass_failure_retries_with_growing_backoff_before_slow_job_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (AC-02): a first-pass failure waits for the slowest job or spins without growing backoff."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    specs = (
        SNAPSHOT_SPECS_BY_KEY["runtime:logins"],
        SNAPSHOT_SPECS_BY_KEY["ops:alerts"],
        SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page"],
    )
    login_attempts: list[float] = []

    async def exercise() -> None:
        nonlocal now
        stats_started = asyncio.Event()
        release_stats = asyncio.Event()
        stats_done = asyncio.Event()
        logins_recovered = asyncio.Event()
        stats_bg: asyncio.Task[Any] | None = None

        async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            if spec.key == "model-stats:7d:page":
                stats_started.set()
                await release_stats.wait()
                stats_done.set()
                return 200, {"content-type": "application/json"}, b'{"status":"ok","age_seconds":0}'
            if spec.key == "runtime:logins":
                login_attempts.append(now)
                if len(login_attempts) <= 2:
                    return 503, {"content-type": "application/json"}, b'{"detail":"login probe failed"}'
                logins_recovered.set()
                return 200, {"content-type": "application/json"}, b'{"state":"ok","accounts":[],"servers":[]}'
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False, job_runner=runner)
        stop = asyncio.Event()

        async def tick() -> None:
            nonlocal now, stats_bg
            await asyncio.wait_for(stats_started.wait(), timeout=2.0)
            if stats_bg is None:
                stats_bg = next(t for t in collector._bg_tasks if "analytics" in str(t.get_coro()))
            await _drain_bg(collector, keep={stats_bg})
            if logins_recovered.is_set():
                assert not stats_done.is_set()
                # Recovery snaps back onto the common 90 s grid anchored at 1000.0 instead of drifting.
                assert collector._next_due["runtime:logins"] == 1000.0 + specs[0].interval_s
                release_stats.set()
                await asyncio.wait_for(stats_done.wait(), timeout=2.0)
                await stats_bg
                stop.set()
                return
            if now >= 1020.0:
                release_stats.set()
                stop.set()
                return
            now += 1.0

        monkeypatch.setattr(stop, "wait", tick)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
        finally:
            release_stats.set()
            stop.set()
            collector.close()

    asyncio.run(exercise())
    assert len(login_attempts) == 3
    gaps = [login_attempts[i + 1] - login_attempts[i] for i in range(len(login_attempts) - 1)]
    assert gaps[0] >= 1.0 and gaps[1] > gaps[0]
    assert login_attempts[-1] - login_attempts[0] < specs[0].interval_s
    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    try:
        rec = reader.read_snapshot("runtime:logins")
        assert rec is not None and rec.status_code == 200 and not rec.unavailable
    finally:
        reader.close()


@pytest.mark.timeout(20)
def test_slow_job_in_same_wave_does_not_block_quick_neighbour_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: wave_in_flight lets a slow wave-0 sibling hold back ops:alerts on its 30 s interval."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    specs = (
        SNAPSHOT_SPECS_BY_KEY["ops:alerts"],
        SNAPSHOT_SPECS_BY_KEY["runtime:logins"],
    )
    calls: list[tuple[str, float]] = []

    async def exercise() -> None:
        nonlocal now
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()
        slow_done = asyncio.Event()
        slow_bg: asyncio.Task[Any] | None = None

        async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            calls.append((spec.key, now))
            if spec.key == "runtime:logins":
                slow_started.set()
                await release_slow.wait()
                slow_done.set()
                return 200, {"content-type": "application/json"}, b'{"state":"ok","accounts":[],"servers":[]}'
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False, job_runner=runner)
        stop = asyncio.Event()
        steps = iter([1030.0, 1060.0])

        async def tick() -> None:
            nonlocal now, slow_bg
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
            if slow_bg is None:
                slow_bg = _bg_spec_task(collector, "runtime:logins")
            await _drain_bg(collector, keep={slow_bg})
            next_now = next(steps, None)
            if next_now is None:
                assert not slow_done.is_set()
                release_slow.set()
                await asyncio.wait_for(slow_done.wait(), timeout=2.0)
                await slow_bg
                stop.set()
                return
            now = next_now

        monkeypatch.setattr(stop, "wait", tick)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
        finally:
            release_slow.set()
            stop.set()
            collector.close()

    asyncio.run(exercise())
    assert [t for k, t in calls if k == "ops:alerts"] == [1000.0, 1030.0, 1060.0]
    assert [t for k, t in calls if k == "runtime:logins"] == [1000.0]


@pytest.mark.timeout(20)
def test_restart_keeps_stored_quiet_statistics_asleep_until_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: restarting the collector rebuilds quiet statistics views that already have a stored snapshot."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 2000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)

    # Seed persisted snapshots from before the restart, including a stale quiet statistics view.
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key="model-stats:7d:page",
        status_code=200,
        content_type="application/json",
        body=b'{"status":"ok","age_seconds":0}',
        collected_at=now - 1000.0,
        stale_after_s=SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page"].stale_after_s,
    )
    writer.write_snapshot(
        key="ops:alerts",
        status_code=200,
        content_type="application/json",
        body=b'{"status":"ok"}',
        collected_at=now - 60.0,
        stale_after_s=SNAPSHOT_SPECS_BY_KEY["ops:alerts"].stale_after_s,
    )
    writer.close()

    specs = (
        SNAPSHOT_SPECS_BY_KEY["ops:alerts"],
        SNAPSHOT_SPECS_BY_KEY["model-stats:7d:page"],
    )
    calls: list[tuple[str, float]] = []

    async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
        calls.append((spec.key, now))
        return 200, {"content-type": "application/json"}, b'{"status":"ok","age_seconds":0}'

    async def exercise() -> None:
        nonlocal now
        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False, job_runner=runner)
        stop = asyncio.Event()
        client = TestClient(
            create_app(ctx, snapshot_mode="snapshot", collector_mode="external"),
            base_url="http://127.0.0.1:8765",
            client=("127.0.0.1", 50000),
        )
        steps = iter([(1.0, True), (400.0, False)])

        async def tick() -> None:
            nonlocal now
            await _drain_bg(collector)
            step = next(steps, None)
            if step is None:
                stop.set()
                return
            delta, trigger_read = step
            if trigger_read:
                resp = client.get("/api/fleet/model-stats?window=7d&view=page")
                assert resp.status_code == 200
                assert resp.headers["X-Snapshot-State"] == "stale"
                assert float(resp.headers["X-Snapshot-Age-S"]) >= 1000.0
            now += delta

        monkeypatch.setattr(stop, "wait", tick)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        try:
            with client:
                await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
        finally:
            collector.close()

    asyncio.run(exercise())
    assert [t for k, t in calls if k == "ops:alerts"] == [2000.0, 2401.0]
    assert [t for k, t in calls if k == "model-stats:7d:page"] == [2001.0]


@pytest.mark.timeout(20)
def test_slow_run_realigns_onto_common_grid_sharing_one_task_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a slow run drifts a view off its interval grid so neighbours stop sharing CollectorTaskBatch."""
    from lu_machinery.api import snapshot_store
    from lu_machinery.common.task_store_paths import collector_task_batch

    ctx = fixture_context(tmp_path)
    (ctx.roots.batch_state_dir / "tasks").mkdir(parents=True, exist_ok=True)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)

    specs = (
        SNAPSHOT_SPECS_BY_KEY["delegate:active"],
        SNAPSHOT_SPECS_BY_KEY["fleet:workers"],
    )
    batches_seen: list[tuple[str, float, object]] = []
    refresh_calls = 0

    async def exercise() -> None:
        nonlocal now, refresh_calls
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()
        slow_done = asyncio.Event()
        slow_bg: asyncio.Task[Any] | None = None
        workers_count = 0

        async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            nonlocal workers_count
            batch = collector_task_batch(collector._task_index.root)
            assert batch is not None
            batch.directories()
            batches_seen.append((spec.key, now, batch))
            if spec.key == "fleet:workers":
                workers_count += 1
                if workers_count == 2:
                    slow_started.set()
                    await release_slow.wait()
                    slow_done.set()
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False, job_runner=runner)
        orig_refresh = collector._task_index.refresh

        def counted_refresh() -> Any:
            nonlocal refresh_calls
            refresh_calls += 1
            return orig_refresh()

        monkeypatch.setattr(collector._task_index, "refresh", counted_refresh)
        stop = asyncio.Event()
        steps = iter([1030.0, 1060.0, 1065.0, 1090.0])

        async def tick() -> None:
            nonlocal now, slow_bg
            if now == 1030.0:
                await asyncio.wait_for(slow_started.wait(), timeout=2.0)
                slow_bg = _bg_spec_task(collector, "fleet:workers")
            await _drain_bg(collector, keep={slow_bg} if slow_bg is not None else None)
            next_now = next(steps, None)
            if next_now is None:
                stop.set()
                return
            now = next_now
            if now == 1065.0:
                release_slow.set()
                await asyncio.wait_for(slow_done.wait(), timeout=2.0)
                assert slow_bg is not None
                await slow_bg
                slow_bg = None
                # Overrun at 1065.0 snaps onto the 1090.0 grid tick, not 1066.0.
                assert collector._next_due["fleet:workers"] == 1090.0

        monkeypatch.setattr(stop, "wait", tick)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
        finally:
            release_slow.set()
            stop.set()
            collector.close()

    asyncio.run(exercise())
    # At 1090.0 both views fired together again in the exact same CollectorTaskBatch.
    at_1090 = {k: batch for k, t, batch in batches_seen if t == 1090.0}
    assert set(at_1090) == {"delegate:active", "fleet:workers"}
    assert at_1090["delegate:active"] is at_1090["fleet:workers"]
    # Four ticks dispatched work (1000, 1030, 1060, 1090) -> 4 refreshes, not 5+.
    assert refresh_calls == 4


def test_pending_meter_cannot_erase_stored_daily_counts(tmp_path):
    """The provider probe runs in the background. Until it answers, stored numbers keep their age."""
    ctx = fixture_context(tmp_path)
    spec = SNAPSHOT_SPECS_BY_KEY["provider-limits:v1"]
    old = time.time() - 10
    previous = b'{"limits":[{"used_today":12,"left":88}]}'
    collector = SnapshotCollector(ctx, specs=[spec], include_metrics=False)
    reader = SnapshotStoreReader(collector.db_path)
    try:
        collector.writer.write_snapshot(key=spec.key, status_code=200, content_type="application/json",
                                        body=previous, collected_at=old, stale_after_s=spec.stale_after_s)
        # Exercise the actual cold route without starting the provider probe.
        asyncio.run(collector.collect_one(spec))
        row = reader.read_snapshot(spec.key)
        assert row and (row.body, row.collected_at) == (previous, old)
    finally:
        reader.close()
        collector.close()


@pytest.mark.timeout(20)
@pytest.mark.usefixtures("public_registry")
@pytest.mark.parametrize("fifo", [False, True])
def test_first_pass_never_replaces_complete_views_with_cold_cache_gaps(tmp_path, monkeypatch, fifo):
    """Exercise the full registry with spare slots so incidental queue order cannot warm a reader's inputs."""
    ctx = fixture_context(tmp_path)
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), _public_reading())
    specs = snapshot_collector.SNAPSHOT_SPECS
    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    old = time.time() - 10
    started = set()
    release = asyncio.Event()

    async def render(spec):
        started.add(spec.key)
        if fifo and spec.key in {"model-stats:planning:monitor", "telemetry:tasks:public"}:
            await release.wait()
        # Model the cache-only parts of the HTTP projections, independently of collector waves.
        inputs = set()
        if spec.path in {"/api/state/pace/v1", "/api/git/pull-requests", "/api/fleet/model-stats/planning"}:
            inputs.add("delegate:active")
        if spec.path == "/api/state/pace/v1":
            inputs.add("routing-budget:dispatch:subs")
        if spec.path == "/api/state/owner-orders/v1" or spec.request_target == "/api/milestones?view=monitor":
            inputs.add("model-stats:planning:monitor")
        if spec.request_target == "/api/milestones?view=monitor":
            inputs.update({"delegate:active", "milestones:default"})
        if spec.path in {"/api/monitor/brief/v1", "/api/orient"}:
            inputs.update({"delegate:active", "ops:alerts", "model-stats:planning:monitor", "milestones:default"})
        if spec.path == "/api/monitor/brief/v1":
            inputs.update({"fleet:workers", "ai-accounts:v1", "routing-budget:dispatch:subs"})
        if spec.key == "orient:steering":
            inputs.add("telemetry:errors:6h:public")
        if spec.path == "/api/telemetry/v1/errors" and "view=monitor" in spec.query:
            inputs.update({"ops:alerts", "milestones:default", "model-stats:planning:monitor"})
        missing = [k for k in sorted(inputs) if reader.read_snapshot(k).collected_at == old]
        return 200, {"content-type": "application/json"}, json.dumps({"missing": missing}).encode()

    collector = SnapshotCollector(ctx, concurrency=len(specs), include_metrics=False, job_runner=render)
    stop = asyncio.Event()
    first_jobs = None

    async def tick():
        nonlocal first_jobs
        if fifo and first_jobs is None:
            first_jobs = list(collector._bg_tasks)
            # Wake quiet views while planning and the first public batch are busy.
            # Steering itself requests public errors, which must wait for the next batch.
            for spec in specs:
                if spec.key != "telemetry:errors:6h:public":
                    reader.read_snapshot(spec.key)
            return
        if fifo and not release.is_set():
            release.set()
            await asyncio.gather(*first_jobs)
            return
        await _drain_bg(collector, per_round_s=5)
        stop.set()

    monkeypatch.setattr(stop, "wait", tick)
    monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
    try:
        for spec in specs:
            collector.writer.write_snapshot(key=spec.key, status_code=200, content_type="application/json",
                                            body=b'{"missing":[]}', collected_at=old, stale_after_s=spec.stale_after_s)
        reads = collector._open_reads() if fifo else None
        monkeypatch.setattr(collector, "_open_reads", lambda: reads)
        if fifo:
            assert reads is not None
            reader.read_snapshot("telemetry:tasks:public")
        asyncio.run(asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=10))
        assert started == set(SNAPSHOT_SPECS_BY_KEY)
        gaps = {}
        for key in started:
            row = reader.read_snapshot(key)
            assert row and row.collected_at > old and not row.unavailable, key
            if missing := json.loads(row.body)["missing"]:
                gaps[key] = missing
        assert gaps == {}
    finally:
        reader.close()
        collector.close()


@pytest.mark.timeout(20)
@pytest.mark.usefixtures("public_registry")
def test_restart_keeps_stored_metrics_until_first_public_statistics_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F1): first metrics scrape after restart overwrites complete stored metrics before public statistics end."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 2000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now)
    monkeypatch.setattr(snapshot_collector.codexbar_usage, "start_periodic_refresh", lambda **_kw: None)
    monkeypatch.setattr(snapshot_collector.codexbar_usage, "stop_periodic_refresh", lambda: None)
    monkeypatch.setattr(snapshot_collector, "load_pushed_reports", lambda *_a, **_kw: None)

    db = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(db)
    for key in (METRICS_PUBLIC_KEY, METRICS_LOCAL_KEY):
        writer.write_snapshot(
            key=key,
            status_code=200,
            content_type="text/plain; version=0.0.4; charset=utf-8",
            body=b"lu_model_stats_collection_success 1.0\n# pre-restart\n",
            collected_at=now - 60.0,
            observed_at=now - 60.0,
            stale_after_s=180.0,
        )
    writer.close()

    def fake_prs(_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
        ts = datetime.fromtimestamp(now, tz=UTC).isoformat().replace("+00:00", "Z")
        return _public_reading(ts)

    monkeypatch.setattr(git_hygiene_router, "compute_pull_requests", fake_prs)

    specs = (
        SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
        SNAPSHOT_SPECS_BY_KEY["routing-budget:dispatch"],
        SNAPSHOT_SPECS_BY_KEY["ops:alerts"],
    )
    metrics_calls: list[tuple[float, bool, bool, bool]] = []

    async def exercise() -> None:
        stats_started = asyncio.Event()
        release_stats = asyncio.Event()
        leftovers_started = asyncio.Event()
        release_leftovers = asyncio.Event()
        alerts_done = asyncio.Event()
        rb_done = asyncio.Event()
        metrics_done = asyncio.Event()
        summary_ready = False
        leftovers_ready = False

        collector = SnapshotCollector(ctx, db_path=db, specs=specs, concurrency=2, include_metrics=True, app=object())
        monkeypatch.setattr(collector, "_prep_jobs_for_wave", lambda *_a, **_kw: [])

        async def fake_execute(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            if spec.key == "ops:alerts":
                alerts_done.set()
            elif spec.key == "routing-budget:dispatch":
                rb_done.set()
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        async def fake_analytics(batch_specs: list[SnapshotSpec]) -> dict[str, bool]:
            nonlocal summary_ready
            if any(s.key == "model-stats:metrics:public" for s in batch_specs):
                stats_started.set()
                await release_stats.wait()
                summary_ready = True
            return {s.key: True for s in batch_specs}

        async def fake_leftovers() -> bool:
            nonlocal leftovers_ready
            leftovers_started.set()
            await release_leftovers.wait()
            leftovers_ready = True
            return True

        async def fake_host_load() -> bool:
            return True

        def fake_prom(_ctx: Any) -> tuple[bytes, bytes]:
            metrics_calls.append((now, summary_ready, leftovers_ready, rb_done.is_set()))
            body = f"lu_model_stats_collection_success {1.0 if summary_ready else 0.0}\n".encode()
            metrics_done.set()
            return body, body

        monkeypatch.setattr(collector, "_execute_spec", fake_execute)
        monkeypatch.setattr(collector, "_collect_analytics", fake_analytics)
        monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", fake_leftovers)
        monkeypatch.setattr(collector, "_run_host_load_sample", fake_host_load)
        monkeypatch.setattr(snapshot_collector, "_collect_prometheus_metrics", fake_prom)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())

        stop = asyncio.Event()
        reader = SnapshotStoreReader(db)

        async def tick() -> None:
            nonlocal now
            await asyncio.wait_for(
                asyncio.gather(alerts_done.wait(), rb_done.wait(), stats_started.wait(), leftovers_started.wait()),
                timeout=2.0,
            )
            keep = {
                t for t in list(collector._bg_tasks)
                if any(name in str(t.get_coro()) for name in ("analytics", "leftovers", "metrics"))
            }
            await _drain_bg(collector, keep=keep)
            # Owner view already refreshed; metrics must not even enter collect_metrics while prereqs run.
            alerts_rec = reader.read_snapshot("ops:alerts")
            assert alerts_rec is not None and alerts_rec.collected_at == now
            assert METRICS_PUBLIC_KEY not in collector._in_flight
            before = reader.read_snapshot(METRICS_PUBLIC_KEY)
            assert before is not None
            assert before.collected_at == now - 60.0
            assert b"# pre-restart" in before.body
            assert metrics_calls == []

            release_leftovers.set()
            leftovers_tasks = [t for t in keep if "leftovers" in str(t.get_coro()) and not t.done()]
            if leftovers_tasks:
                await asyncio.wait_for(asyncio.gather(*leftovers_tasks), timeout=2.0)
            # Still waiting for public statistics after leftovers finished.
            assert METRICS_PUBLIC_KEY not in collector._in_flight
            assert metrics_calls == []

            release_stats.set()
            await asyncio.wait_for(metrics_done.wait(), timeout=2.0)
            await _drain_bg(collector)
            stop.set()

        monkeypatch.setattr(stop, "wait", tick)
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
            after = reader.read_snapshot(METRICS_PUBLIC_KEY)
            assert after is not None
            assert after.collected_at == now
            assert b"lu_model_stats_collection_success 1.0" in after.body
        finally:
            release_leftovers.set()
            release_stats.set()
            stop.set()
            reader.close()
            collector.close()

    asyncio.run(exercise())
    assert metrics_calls == [(2000.0, True, True, True)]


@pytest.mark.timeout(20)
@pytest.mark.usefixtures("public_registry")
def test_unconfirmed_visibility_does_not_multiply_pull_request_refreshes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F2): gated views and metrics force extra prep:pull-requests calls while visibility is unconfirmed."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now)
    monkeypatch.setattr(snapshot_collector.codexbar_usage, "start_periodic_refresh", lambda **_kw: None)
    monkeypatch.setattr(snapshot_collector.codexbar_usage, "stop_periodic_refresh", lambda: None)
    monkeypatch.setattr(snapshot_collector, "load_pushed_reports", lambda *_a, **_kw: None)
    monkeypatch.setattr(lesson_acceptance, "refresh_if_due", lambda _ctx: None)

    pr_calls: list[float] = []

    def unreadable_prs(_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
        pr_calls.append(now)
        ts = datetime.fromtimestamp(now, tz=UTC).isoformat().replace("+00:00", "Z")
        reading = _public_reading(ts)
        reading["repositories"][0]["status"] = "error"
        return reading

    monkeypatch.setattr(git_hygiene_router, "compute_pull_requests", unreadable_prs)

    specs = (
        SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
        SNAPSHOT_SPECS_BY_KEY["git:pull-requests:monitor"],
        SNAPSHOT_SPECS_BY_KEY["milestones:monitor"],
        SNAPSHOT_SPECS_BY_KEY["delegate:active:public"],
    )

    async def exercise() -> None:
        nonlocal now
        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=True, app=object())
        monkeypatch.setattr(collector, "_prep_jobs_for_wave", lambda *_a, **_kw: [])

        async def fake_execute(_spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        async def fake_analytics(batch_specs: list[SnapshotSpec]) -> dict[str, bool]:
            return {s.key: False for s in batch_specs}

        async def fake_ok() -> bool:
            return True

        monkeypatch.setattr(collector, "_execute_spec", fake_execute)
        monkeypatch.setattr(collector, "_collect_analytics", fake_analytics)
        monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", fake_ok)
        monkeypatch.setattr(collector, "_run_host_load_sample", fake_ok)
        monkeypatch.setattr(snapshot_collector, "_collect_prometheus_metrics", lambda _ctx: (b"", b""))
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())

        stop = asyncio.Event()
        ticks = 0

        async def tick() -> None:
            nonlocal now, ticks
            await _drain_bg(collector)
            ticks += 1
            if ticks > 400:
                stop.set()
                raise AssertionError("exceeded simulated hour tick cap")
            candidates = [
                t for t in (
                    *collector._next_due.values(),
                    collector._next_metrics_due,
                    collector._next_host_load_due,
                    collector._next_repo_leftovers_due,
                )
                if t > now
            ]
            if not candidates:
                stop.set()
                return
            next_t = min(candidates)
            if next_t > 4600.0:
                stop.set()
                return
            now = next_t

        monkeypatch.setattr(stop, "wait", tick)
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=10.0)
        finally:
            stop.set()
            collector.close()

    asyncio.run(exercise())
    second_half = [t for t in pr_calls if t >= 2800.0]
    assert len(second_half) <= 16, f"expected <=16 PR refreshes in second half-hour, got {len(second_half)}"
    assert len(pr_calls) <= 40, f"expected <=40 PR refreshes in first hour, got {len(pr_calls)}"
    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    try:
        assert reader.read_snapshot("milestones:monitor") is None
        assert reader.read_snapshot("delegate:active:public") is None
    finally:
        reader.close()


@pytest.mark.timeout(20)
@pytest.mark.usefixtures("public_registry")
def test_views_wait_for_inflight_pull_request_prep_on_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: cold visibility drops projects from local views or makes gated views fail closed."""
    from lu_machinery.api import snapshot_store

    ctx = fixture_context(tmp_path)
    now = 2000.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now, perf_counter=time.perf_counter)
    monkeypatch.setattr(snapshot_collector, "time", clock)
    monkeypatch.setattr(snapshot_store, "time", clock)
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now)
    monkeypatch.setattr(snapshot_collector.codexbar_usage, "start_periodic_refresh", lambda **_kw: None)
    monkeypatch.setattr(snapshot_collector.codexbar_usage, "stop_periodic_refresh", lambda: None)
    monkeypatch.setattr(snapshot_collector, "load_pushed_reports", lambda *_a, **_kw: None)
    monkeypatch.setattr(lesson_acceptance, "refresh_if_due", lambda _ctx: None)

    pr_started = threading.Event()
    release_pr = threading.Event()

    def slow_prs(_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
        pr_started.set()
        release_pr.wait(timeout=5.0)
        ts = datetime.fromtimestamp(now, tz=UTC).isoformat().replace("+00:00", "Z")
        return _public_reading(ts)

    monkeypatch.setattr(git_hygiene_router, "compute_pull_requests", slow_prs)
    specs = (
        SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
        SNAPSHOT_SPECS_BY_KEY["milestones:monitor"],
        SNAPSHOT_SPECS_BY_KEY["journal:monitor:24h:100"],
    )
    executed: list[tuple[str, bool]] = []

    async def exercise() -> None:
        collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False, app=object())
        monkeypatch.setattr(collector, "_prep_jobs_for_wave", lambda *_a, **_kw: [])

        async def fake_execute(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            executed.append((spec.key, collector._visibility() is not None))
            return 200, {"content-type": "application/json"}, b'{"status":"ok"}'

        async def fake_ok() -> bool:
            return True

        monkeypatch.setattr(collector, "_execute_spec", fake_execute)
        monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", fake_ok)
        monkeypatch.setattr(collector, "_run_host_load_sample", fake_ok)
        monkeypatch.setattr(collector, "_heartbeat_loop", lambda _: asyncio.Event().wait())
        stop = asyncio.Event()

        async def tick() -> None:
            assert await asyncio.to_thread(pr_started.wait, 2.0)
            # While prep:pull-requests is still in flight, gated milestones:monitor has not failed or run early.
            assert executed == []
            reader_now = SnapshotStoreReader(snapshot_db_path(ctx))
            try:
                assert all(s.key != "milestones:monitor" for s in reader_now.read_statuses())
            finally:
                reader_now.close()
            release_pr.set()
            await _drain_bg(collector)
            stop.set()

        monkeypatch.setattr(stop, "wait", tick)
        try:
            await asyncio.wait_for(collector.run_forever(stop_event=stop), timeout=5.0)
        finally:
            release_pr.set()
            stop.set()
            collector.close()

    asyncio.run(exercise())
    assert ("milestones:monitor", True) in executed
    assert ("journal:monitor:24h:100", True) in executed
    reader = SnapshotStoreReader(snapshot_db_path(ctx))
    try:
        rec = reader.read_snapshot("milestones:monitor")
        assert rec is not None and rec.status_code == 200 and not rec.unavailable
    finally:
        reader.close()


def test_trusted_coordinator_views_share_one_read_and_only_details_read_ledgers(tmp_path, monkeypatch):
    """The pair must see one roster per round. A roster alone must not wait on ledger history."""
    from contextlib import nullcontext

    from lu_machinery.api import session_streams_router as streams

    ctx = fixture_context(tmp_path)
    _coordinator_fixture(ctx.roots.resolved_tasks_dir, datetime.now(UTC) - timedelta(days=1))
    reads = []
    connections = []

    def roster():
        reads.append(len(reads) + 1)
        return {"epic:1": {"name": f"Team {reads[-1]}", "stream_ids": ["epic:1"]}}

    def connect(_ctx):
        connections.append(1)
        return nullcontext((None, "db_missing"))

    async def skip():
        pass

    monkeypatch.setattr(streams, "_coordinator_roster", roster)
    monkeypatch.setattr(streams, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(streams, "_seat_streams", lambda *_: {"cto": "epic:99"})
    monkeypatch.setattr(streams, "_store", lambda _: SimpleNamespace(list_remote_projections=list))
    monkeypatch.setattr(streams, "_read_connection", connect)
    specs = [SNAPSHOT_SPECS_BY_KEY[key] for key in ("coordinators:trusted", "coordinators:details:trusted")]
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False, concurrency=1)
    monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", skip)
    monkeypatch.setattr(collector, "_run_host_load_sample", skip)
    reader = SnapshotStoreReader(collector.db_path)
    try:
        for iteration in (1, 2):
            assert all(asyncio.run(collector.run_once()).values())
            roster_record, detail_record = (reader.read_snapshot(spec.key) for spec in specs)
            assert roster_record and detail_record
            assert roster_record.collected_at == detail_record.collected_at
            rows = json.loads(roster_record.body)["coordinators"]
            detail = json.loads(detail_record.body)["details"]["epic:1"]
            assert detail["coordinator"] == next(r for r in rows if r["id"] == "epic:1")
            assert detail["coordinator"]["name"] == f"Team {iteration}"
            assert detail["ledger"]["entries"]
            assert len(connections) == iteration
        collector.specs = (specs[0],)
        assert asyncio.run(collector.run_once()) == {specs[0].key: True}
        assert len(reads) == 3 and len(connections) == 2
    finally:
        reader.close()
        collector.close()


def test_coordinator_turn_with_explicit_root_never_reads_default_store(tmp_path, monkeypatch):
    """Resolving the host binding for every ledger entry can also hide a readable fixture turn."""
    from lu_machinery.api import session_streams_router as streams
    from lu_machinery.dispatcher import store

    ctx = fixture_context(tmp_path)
    _coordinator_fixture(ctx.roots.resolved_tasks_dir, datetime.now(UTC))
    monkeypatch.setattr(store, "tasks_dir", lambda: pytest.fail("unused default task root"))
    turn = {"task_id": "turn-done", "run_nonce": "a" * 32}
    assert streams._read_full_turn(ctx, turn)["usage"]["input_tokens"] == 2000
    with pytest.raises(ValueError, match="task id"):
        store.read("../turn-done", tasks_root=ctx.roots.resolved_tasks_dir, missing_ok=True)


def test_equal_page_reading_refreshes_time_without_building_or_writing_views(tmp_path, monkeypatch):
    """The compact list can stay identical while a detail's prompt changes."""
    import sqlite3

    from lu_machinery.api import page_life

    ctx = fixture_context(tmp_path)
    spec = SNAPSHOT_SPECS_BY_KEY["state:pages:v1"]
    collector = SnapshotCollector(ctx, specs=[spec], include_metrics=False)
    prompt = {"sha256": "p", "readable": True}
    snapshot: dict[str, Any] = {
        "availability": "ok", "collected_at": "2026-12-29T10:00:00Z", "prompts": {"p": "First"},
        "pages": {"bio/story": {"kind": "bio", "slug": "story", "steps": [{"id": "proof", "prompt": prompt}]}},
    }
    builds = []
    project = page_life.project_detail_response

    def counted(*args, **kwargs):
        builds.append(kwargs["slug"])
        return project(*args, **kwargs)

    monkeypatch.setattr(page_life, "collect_page_life_snapshot", lambda _: snapshot)
    monkeypatch.setattr(page_life, "project_detail_response", counted)
    try:
        collector.writer.open()
        with sqlite3.connect(collector.db_path) as db:
            db.executescript("""
                CREATE TABLE writes (name TEXT);
                CREATE TRIGGER inserted AFTER INSERT ON page_views BEGIN INSERT INTO writes VALUES (new.name); END;
                CREATE TRIGGER updated AFTER UPDATE ON page_views BEGIN INSERT INTO writes VALUES (new.name); END;
            """)
            assert asyncio.run(collector.collect_one(spec))
            writes = db.execute("SELECT count(*) FROM writes").fetchone()
            snapshot["collected_at"] = "2026-12-29T10:03:00Z"
            assert asyncio.run(collector.collect_one(spec))
            assert builds == ["story"]
            assert db.execute("SELECT count(*) FROM writes").fetchone() == writes

        app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
        with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
            path = "/api/state/page/v1/bio/story"
            for target in (path, "/api/state/pages/v1", "/api/state/pages/v1?kind=bio"):
                response = client.get(target)
                assert response.json()["collected_at"] == snapshot["collected_at"]
                assert not response.json()["stale"]
            snapshot["prompts"]["p"] = "Second"
            assert asyncio.run(collector.collect_one(spec))
            assert client.get(path).json()["page"]["steps"][0]["prompt"]["text"] == "Second"
            with sqlite3.connect(collector.db_path) as db:
                db.execute("DELETE FROM page_views WHERE name='bio/story'")
            assert asyncio.run(collector.collect_one(spec))
            assert client.get(path).json()["page"]["steps"][0]["prompt"]["text"] == "Second"
    finally:
        collector.close()


@pytest.fixture(autouse=True)
def visitor_reads(monkeypatch):
    from lu_machinery.api import goatcounter_prometheus

    calls = []

    def fixture_history(now):
        calls.append(now)
        return {}

    monkeypatch.setattr(goatcounter_prometheus, "visitor_history", fixture_history)
    return calls


def test_only_monitor_prep_reads_visitor_history(tmp_path, visitor_reads, monkeypatch):
    """Monitor prep must warm visitor history, while default and cache-only renders must not read it."""
    ctx = fixture_context(tmp_path)
    collector = SnapshotCollector(ctx, specs=(), include_metrics=False)
    monkeypatch.setattr(lesson_acceptance, "refresh_if_due", lambda _ctx: None)
    monkeypatch.setattr(collector, "_prep_milestones", lambda: None)
    monkeypatch.setattr(collector, "_milestones_history_due", lambda: False)

    async def prepare():
        await collector._run_prep_wave(3, {"milestones:default"})
        assert not visitor_reads
        await collector._run_prep_wave(3, {"milestones:monitor"})
        await asyncio.gather(*collector._bg_tasks)
        assert len(visitor_reads) == 1
        collector._render_cache_only_milestones(SNAPSHOT_SPECS_BY_KEY["milestones:monitor"])
        assert len(visitor_reads) == 1

    try:
        asyncio.run(prepare())
    finally:
        collector.close()


def test_a_late_page_list_is_stored_with_the_time_it_began(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#4249): the finished list of a job past its limit is thrown away, so the page list never renews."""
    import dataclasses

    spec = dataclasses.replace(SNAPSHOT_SPECS_BY_KEY["state:pages:v1"], timeout_s=0.05)
    collector = SnapshotCollector(fixture_context(tmp_path), specs=[spec], include_metrics=False)
    release = threading.Event()

    def slow(*_args: Any) -> Any:
        assert release.wait(timeout=10)
        return snapshot_collector.PageBatch(b'{"availability":"ok","page_index":{}}', [("list", "e", b"{}", "e")])

    monkeypatch.setattr(snapshot_collector, "collect_page_batch", slow)
    stored = asyncio.Event()
    write = collector.writer.write_snapshot

    def written(**fields: Any) -> str:
        etag = write(**fields)
        stored.set()
        return etag

    monkeypatch.setattr(collector.writer, "write_snapshot", written)

    async def run() -> tuple[float, float]:
        before = time.time()
        assert not await collector.collect_one(spec)
        assert not await collector.collect_one(spec)  # the first one still runs
        cut_off = time.time()
        release.set()
        await asyncio.wait_for(stored.wait(), timeout=10)
        await asyncio.gather(*collector._bg_tasks)
        assert not collector._in_flight
        return before, cut_off

    try:
        before, cut_off = asyncio.run(run())
        reader = SnapshotStoreReader(collector.db_path)
        try:
            row = reader.read_snapshot(spec.key)
        finally:
            reader.close()
        assert row is not None and row.body == b'{"availability":"ok","page_index":{}}'
        assert before <= row.collected_at <= cut_off
    finally:
        release.set()
        collector.close()


def _page_process_that_never_answers(pipe: Any) -> None:
    with pipe:
        pipe.recv()
        pipe.send("ready")
        pipe.recv()
        pipe.recv()  # no second request comes: only termination ends this process


def test_a_late_answer_does_not_open_a_closed_store_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#4249): a late answer that waits for its turn while the collector closes is written afterwards."""
    import dataclasses

    spec = dataclasses.replace(SNAPSHOT_SPECS_BY_KEY["state:pages:v1"], timeout_s=0.05)
    collector = SnapshotCollector(fixture_context(tmp_path), specs=[spec], include_metrics=False)
    release = threading.Event()

    def slow(*_args: Any) -> Any:
        assert release.wait(timeout=10)
        return snapshot_collector.PageBatch(b"{}", [])

    monkeypatch.setattr(snapshot_collector, "collect_page_batch", slow)
    spawn = collector._spawn_bg

    async def run() -> None:
        queued = asyncio.Event()

        def close_first(late: Any) -> Any:
            collector.close()
            queued.set()
            return spawn(late)

        monkeypatch.setattr(collector, "_spawn_bg", close_first)
        assert not await collector.collect_one(spec)
        release.set()
        await asyncio.wait_for(queued.wait(), timeout=10)
        await asyncio.gather(*collector._bg_tasks)

    try:
        asyncio.run(run())
        assert collector.writer._conn is None
        assert not collector._in_flight
    finally:
        release.set()
        collector.close()


def test_a_hung_page_process_is_ended_and_the_next_round_starts_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#4249): one wedged git command keeps the page job in flight for ever, and its process alive."""
    import psutil

    spec = SNAPSHOT_SPECS_BY_KEY["state:pages:v1"]
    collector = SnapshotCollector(_spawnable_context(tmp_path, monkeypatch), specs=[spec], include_metrics=False, page_process=True)
    monkeypatch.setattr(snapshot_collector, "_serve_pages", _page_process_that_never_answers)
    monkeypatch.setattr(snapshot_collector, "_PAGE_ANSWER_SECONDS", 60)
    seen: list[psutil.Process] = []
    ready = collector._ready_page_process

    async def started() -> bool:
        assert await ready()
        assert collector._page_holder is not None
        seen.append(psutil.Process(collector._page_holder.child.pid))
        monkeypatch.setattr(snapshot_collector, "_PAGE_ANSWER_SECONDS", 0.1)
        return True

    monkeypatch.setattr(collector, "_ready_page_process", started)
    collector.writer.open()
    try:
        for _ in range(2):
            monkeypatch.setattr(snapshot_collector, "_PAGE_ANSWER_SECONDS", 60)
            assert not asyncio.run(collector.collect_one(spec))
            assert not seen[-1].is_running()
            assert not collector._in_flight
        assert len({process.pid for process in seen}) == 2
    finally:
        collector.close()


def _page_process_that_still_reads(pipe: Any) -> None:
    with pipe:
        pipe.recv()
        pipe.recv()  # it never says that it is ready


def test_a_slow_start_of_the_page_process_has_its_own_status_and_starts_no_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#4249): the time to read the whole task store at a start is counted nowhere, or it blocks a slot."""
    spec = SNAPSHOT_SPECS_BY_KEY["state:pages:v1"]
    collector = SnapshotCollector(
        _spawnable_context(tmp_path, monkeypatch), specs=[spec], include_metrics=False, page_process=True,
        prep_timeout_override_s=0.1,
    )
    monkeypatch.setattr(snapshot_collector, "_serve_pages", _page_process_that_still_reads)
    monkeypatch.setattr(snapshot_collector, "_PAGE_ANSWER_SECONDS", 5)
    collector.writer.open()
    reader = SnapshotStoreReader(collector.db_path)

    async def two_rounds() -> None:
        assert not await collector.collect_one(spec)
        holder = collector._page_holder
        assert holder is not None
        assert not await collector.collect_one(spec)
        assert collector._page_holder is holder  # it still reads: no second process
        collector.close()  # before the loop waits for the thread that listens to it

    try:
        asyncio.run(two_rounds())
        assert {row.key: row.state for row in reader.read_statuses()} == {"prep:state:pages": "timeout"}
    finally:
        reader.close()
        collector.close()


def test_only_the_named_jobs_keep_a_late_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catch a late answer of a job that this repair (#4249) does not cover replacing its stored view."""
    import dataclasses

    specs = [dataclasses.replace(SNAPSHOT_SPECS_BY_KEY[key], timeout_s=0.05) for key in ("fleet:workers", "fleet:seats")]
    collector = SnapshotCollector(fixture_context(tmp_path), specs=specs, include_metrics=False)

    async def run() -> None:
        release = asyncio.Event()

        async def slow(*_args: Any) -> tuple[int, dict[str, str], bytes]:
            await release.wait()
            return 200, {"content-type": "application/json"}, b"{}"

        monkeypatch.setattr(collector, "_execute_spec", slow)
        for spec in specs:
            assert not await collector.collect_one(spec)
        release.set()
        await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()})
        await asyncio.gather(*collector._bg_tasks)
        assert not collector._in_flight

    try:
        asyncio.run(run())
        assert [collector.writer.has_good_snapshot(spec.key) for spec in specs] == [True, False]
    finally:
        collector.close()


def test_the_page_process_keeps_running_and_reports_an_unchanged_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#4249): each page round starts from nothing, or a list that did not change is stored again whole."""
    import psutil

    from tests.api.test_page_life import _git_commit_all, _init_git_repo, _sample_bio_workflow

    repo = tmp_path / "content"
    _init_git_repo(repo)
    workflow = _sample_bio_workflow()
    page = repo / workflow["pages"]["page_file"].format(slug="first")
    for path, data in ((repo / "plans/workflow/bio.json", workflow), (page, {"published": True})):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(data))
    _git_commit_all(repo, "One page")
    spec = SNAPSHOT_SPECS_BY_KEY["state:pages:v1"]
    ctx = _spawnable_context(tmp_path, monkeypatch).with_roots(project_root=repo)
    (tmp_path / "repos.yaml").write_text(json.dumps({"repos": {
        "public": {"github": "org/open", "local_name": "content", "role": "public-labs", "default": True},
    }}))
    collector = SnapshotCollector(ctx, specs=[spec], include_metrics=False, page_process=True)
    collector.writer.open()
    batches: list[Any] = []
    write = collector.writer.write_snapshot
    monkeypatch.setattr(collector.writer, "write_snapshot", lambda **fields: batches.append(fields["page_batch"]) or write(**fields))
    reader = SnapshotStoreReader(collector.db_path)
    try:
        assert asyncio.run(collector.collect_one(spec))
        first = reader.read_snapshot(spec.key)
        assert collector._page_holder is not None
        process = psutil.Process(collector._page_holder.child.pid)
        assert asyncio.run(collector.collect_one(spec))
        again = reader.read_snapshot(spec.key)
        assert collector._page_holder.child.pid == process.pid
        assert batches[0].rechecked_at is None and batches[0].views
        assert {row.key: row.state for row in reader.read_statuses()}["prep:state:pages"] == "ok"
        assert batches[1].rechecked_at is not None and not batches[1].views
        assert again.body == first.body and again.collected_at > first.collected_at

        # Another writer changed the store: the process must send the whole list again.
        collector.writer._page_source = None
        assert asyncio.run(collector.collect_one(spec))
        assert batches[2].rechecked_at is None and batches[2].views

        collector._page_holder.child.kill()
        collector._page_holder.child.join()
        assert asyncio.run(collector.collect_one(spec))
        assert collector._page_holder.child.pid != process.pid
        process = psutil.Process(collector._page_holder.child.pid)
    finally:
        reader.close()
        collector.close()
    assert not process.is_running()
