"""Tests for SnapshotCollector parity, privacy guards, hung/crashing jobs, and /metrics merging."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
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
    milestones_router,
    planning,
    snapshot_collector,
    state_helpers,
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
    compute_registry_visibility_digest,
    snapshot_db_path,
    visibility_is_current,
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

    # Seed a current GitHub visibility reading (empty confirmed set) so visibility-gated
    # fixtures record a valid visibility_observed_at while still withholding unconfirmed repos.
    state_helpers.cache_set(
        git_hygiene_router._pull_requests_cache_key(ctx),
        {"status": "ok", "observed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"), "repositories": []},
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
        visibility_observed_at=now,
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
    now = time.time()
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key=METRICS_PUBLIC_KEY,
        status_code=200,
        content_type="text/plain; version=0.0.4; charset=utf-8",
        body=b"# HELP lu_demo_public_total Demo public counter.\n# TYPE lu_demo_public_total counter\nlu_demo_public_total 42.0\n",
        collected_at=now,
        stale_after_s=60.0,
        visibility_digest=compute_registry_visibility_digest(),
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
    """Defect class: filtered fall-through queries returning 503 or staying frozen after the first refresh."""
    ctx = fixture_context(tmp_path)
    counts = {"workers": 0, "active": 0, "process": 0}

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
        assert client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z").status_code == 200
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

        r_proc2 = client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")
        assert r_proc2.status_code == 200
        r_active2 = client.get("/api/delegate/active?view=other")
        assert r_active2.status_code == 200
        assert float(r_active2.headers["X-Snapshot-Age-S"]) < 30.0
        assert counts == {"workers": 2, "active": 2, "process": 2}


def test_visibility_gate_enforces_pr_evidence_age_not_snapshot_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: serving public titles/metrics past 210 s of PR evidence age because snapshot collected_at is fresh."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    base_now = time.time()
    evidence_ts = datetime.fromtimestamp(base_now - 200.0, tz=UTC).isoformat().replace("+00:00", "Z")
    # Seed a 200 s old GitHub PR visibility reading confirming kubedojo-labs as public.
    state_helpers.cache_set(
        git_hygiene_router._pull_requests_cache_key(ctx),
        {
            "status": "ok",
            "observed_at": evidence_ts,
            "repositories": [
                {"key": "kubedojo-labs", "repository": "kube-dojo/kubedojo-labs", "status": "ok", "private": False},
            ],
        },
    )
    fresh_ts = datetime.fromtimestamp(base_now, tz=UTC).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        milestones_router,
        "collect_milestones",
        lambda confirmed=frozenset(): {
            "status": "ok",
            "observed_at": fresh_ts,
            "_confirmed_public_pairs": list(confirmed),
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
            "_confirmed_public_pairs": list(confirmed),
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
        return {"status": "ok", "reason": None, "observed_at": fresh_ts, "repositories": []}

    def fake_collect_milestones(confirmed: Any = frozenset()) -> dict[str, Any]:
        events.append("milestones")
        return {
            "status": "ok",
            "observed_at": fresh_ts,
            "_confirmed_public_pairs": list(confirmed),
            "repositories": [],
        }

    def fake_collect_history(confirmed: Any = frozenset()) -> dict[str, Any]:
        return {
            "status": "ok",
            "reason": None,
            "observed_at": fresh_ts,
            "utc_day": datetime.now(UTC).date().isoformat(),
            "_confirmed_public_pairs": list(confirmed),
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


def test_milestones_history_and_milestones_respect_configured_cadences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: collector forcing hourly milestone history (or 5 min milestones) on every 120 s cycle."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    calls = {"prs": 0, "milestones": 0, "history": 0}

    def fake_compute_prs(_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
        calls["prs"] += 1
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        return {"status": "ok", "reason": None, "observed_at": ts, "repositories": []}

    def fake_collect_milestones(confirmed: Any = frozenset()) -> dict[str, Any]:
        calls["milestones"] += 1
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        return {"status": "ok", "observed_at": ts, "_confirmed_public_pairs": list(confirmed), "repositories": []}

    def fake_collect_history(confirmed: Any = frozenset()) -> dict[str, Any]:
        calls["history"] += 1
        now_dt = datetime.now(UTC)
        return {
            "status": "ok",
            "reason": None,
            "observed_at": now_dt.isoformat().replace("+00:00", "Z"),
            "utc_day": now_dt.date().isoformat(),
            "_confirmed_public_pairs": list(confirmed),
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
        specs=(
            SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
            SNAPSHOT_SPECS_BY_KEY["milestones:default"],
            SNAPSHOT_SPECS_BY_KEY["milestones:monitor"],
        ),
        concurrency=2,
        include_metrics=False,
    )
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
    finally:
        collector.close()


def test_cold_start_slow_later_wave_counts_early_wave_next_due_from_wave_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: cold-start run_once seeding _next_due from pass end delays early-wave refreshes."""
    ctx = fixture_context(tmp_path)
    now_mono = 1000.0
    metrics_calls = 0

    def slow_metrics(_ctx: Any) -> tuple[bytes, bytes]:
        nonlocal now_mono, metrics_calls
        metrics_calls += 1
        if metrics_calls == 1:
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
        early_refreshed, release_early, late_refreshed, stop_event = (asyncio.Event() for _ in range(4))

        async def runner(spec: SnapshotSpec) -> tuple[int, dict[str, str], bytes]:
            nonlocal now_mono
            calls[spec.key] += 1
            if spec.key == "early:due" and calls[spec.key] == 2:
                early_refreshed.set()
                await release_early.wait()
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
            assert collector._next_metrics_due == 1050.0 + snapshot_collector._METRICS_INTERVAL_S
            now_mono = 1130.0
            await asyncio.wait_for(late_refreshed.wait(), timeout=5.0)
            assert calls == {"early:due": 2, "early:later": 1, "late:slow": 2}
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


def test_public_wave_never_shares_telemetry_read_across_specs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: public visibility-gated telemetry specs sharing a wave read instead of opening fresh per spec."""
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
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:public"],
        SNAPSHOT_SPECS_BY_KEY["telemetry:errors:6h:public"],
    )
    collector = SnapshotCollector(ctx, specs=specs, concurrency=2, include_metrics=False)
    try:
        results = asyncio.run(collector.run_once())
        assert all(results.values()), f"expected both public error snapshots to succeed: {results}"
        assert open_calls == 2, f"public specs must never share reads, expected 2 opens, got {open_calls}"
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
