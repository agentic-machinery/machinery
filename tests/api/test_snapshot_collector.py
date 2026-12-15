"""Tests for SnapshotCollector parity, privacy guards, hung/crashing jobs, and /metrics merging."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import (
    delegate_router,
    fleet_workers_router,
    git_hygiene_router,
    planning,
    snapshot_collector,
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
    compute_registry_visibility_digest,
    snapshot_db_path,
)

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
        body=json.dumps({"coordinators": [{"name": "CTO", "task": None}]}).encode("utf-8"),
        collected_at=now,
        stale_after_s=60.0,
        visibility_digest=compute_registry_visibility_digest(),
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

        # Caller-scoped routes never serve trusted snapshot to public callers.
        trusted_coord = trusted_client.get("/api/session-streams/v1/coordinators")
        public_coord = public_client.get("/api/session-streams/v1/coordinators")
        assert trusted_coord.status_code == 200
        assert public_coord.status_code == 200
        assert trusted_coord.json()["coordinators"][0]["task"] == "SECRET_LOCAL_TASK"
        assert public_coord.json()["coordinators"][0]["task"] is None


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


def test_metrics_snapshot_mode_merges_live_http_and_process_with_stored_families(tmp_path: Path) -> None:
    """Defect class: snapshot-mode /metrics dropping live HTTP/process metrics or leaking private series publicly."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key=METRICS_PUBLIC_KEY,
        status_code=200,
        content_type="text/plain; version=0.0.4; charset=utf-8",
        body=b"# HELP lu_demo_public_total Demo public counter.\n# TYPE lu_demo_public_total counter\nlu_demo_public_total 42.0\n",
        collected_at=time.time(),
        stale_after_s=60.0,
        visibility_digest=compute_registry_visibility_digest(),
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


def test_hung_prep_step_does_not_block_other_specs_or_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hung collector prep step blocking other specs, waves, and heartbeat emission."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    release_prep = threading.Event()
    prep_entered = threading.Event()

    def blocked_planning(_ctx: Any) -> None:
        prep_entered.set()
        release_prep.wait(timeout=5.0)

    monkeypatch.setattr(planning, "warm_planning", blocked_planning)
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
    """Defect class: non-allowlisted filtered queries hitting disabled PeriodicSnapshots and returning permanent 503."""
    ctx = fixture_context(tmp_path)
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        r_workers = client.get("/api/fleet/workers/v1?host_id=host-teacher")
        assert r_workers.status_code == 200
        r_proc = client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")
        assert r_proc.status_code == 200
        r_active = client.get("/api/delegate/active?view=other")
        assert r_active.status_code == 200
