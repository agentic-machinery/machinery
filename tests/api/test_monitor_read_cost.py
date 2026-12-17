"""Work-counting speed regression guards for Monitor page reads and collector scans.

Counts actual I/O and subprocess work (directory scans, task-record reads,
subprocess spawns) rather than flaky wall-clock milliseconds so any future commit
that makes a page read scan again fails deterministically on every machine.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import fleet_router, state_helpers, state_router, subscriptions
from lu_machinery.api import main as api_main
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.snapshot_store import (
    SNAPSHOT_SPECS,
    SnapshotStoreWriter,
    snapshot_db_path,
)
from lu_machinery.api.telemetry import response as telemetry_response
from lu_machinery.common import task_store_paths
from lu_machinery.fleet import prepaid_status
from lu_machinery.orchestration import task_record_store
from lu_machinery.telemetry import query as telemetry_query
from tests.api.test_snapshot_store import public_registry as public_registry
from tests.api.test_snapshot_store import seed_public_proof

_PAGE_READ_URLS: tuple[str, ...] = (
    "/api/monitor/brief/v1",
    "/api/journal?since=24h&limit=100&view=monitor",
    "/api/journal?view=monitor",
    "/api/journal",
    "/api/ops/v1/alerts",
    "/api/ops/v1/disk",
    "/api/session-streams/v1/coordinators",
    "/api/state/owner-waits/v1?view=monitor",
    "/api/fleet/seats",
    "/api/fleet/deliveries",
    "/api/fleet/deliveries?limit=25",
    "/api/fleet/deliveries?limit=1&state=queued&since=all",
    "/api/fleet/deliveries?limit=1&state=running&since=all",
    "/api/fleet/requests",
    "/api/fleet/requests?limit=25",
    "/api/fleet/workers/v1",
    "/api/fleet/acp/conversations",
    "/api/delegate/active",
    "/api/delegate/recent",
    "/api/delegate/tasks",
    "/api/comms/v1/metrics",
    "/api/comms/v1/dead-letters",
    "/api/comms/v1/dead-letters?since=7d&subject_kind=delivery&limit=25",
    "/api/comms/v1/dead-letters?since=7d&subject_kind=job&limit=25",
    "/api/git/pull-requests?view=monitor",
    "/api/milestones?view=monitor",
    "/api/fleet/model-stats/planning?view=monitor",
    "/api/fleet/model-stats?window=7d&view=page",
    "/api/releases/v1",
    "/api/cto/retros",
    "/api/runtime/routing",
    "/api/runtime/agents",
    "/api/runtime/logins",
    "/api/state/routing-budget",
    "/api/state/routing-budget?include_subscriptions=true",
    "/api/ai-accounts/v1",
    "/api/telemetry/v1/tasks",
    "/api/telemetry/v1/tasks?hours=24",
    "/api/telemetry/v1/errors",
    "/api/telemetry/v1/errors?hours=6",
    "/api/telemetry/v1/errors?hours=6&view=monitor",
    "/api/telemetry/v1/errors?hours=24&view=monitor",
    "/api/telemetry/v1/errors?hours=168",
    "/api/telemetry/v1/errors?hours=168&view=monitor",
    "/api/telemetry/v1/errors?hours=336",
    "/api/telemetry/v1/errors?hours=336&view=monitor",
    "/api/telemetry/v1/capacity",
    "/api/telemetry/v1/capacity?hours=24",
    "/api/telemetry/v1/servers",
    "/api/telemetry/v1/process-report",
    "/api/worktrees",
    "/api/epics/v1",
    "/api/orient",
    "/api/orient?lean=true",
    "/api/orient?lean=true&session=11111111-1111-1111-1111-111111111111",
    "/api/orient?lean=true&view=steering&cache_only=true",
)


@pytest.mark.usefixtures("public_registry")
def test_page_reads_perform_zero_scans_or_subprocesses_in_snapshot_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a Monitor page read regressing into directory scans, task reads, or subprocess spawns."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    vis_digest = seed_public_proof(writer, now)
    for spec in SNAPSHOT_SPECS:
        body = json.dumps({"status": "ok", "key": spec.key, "total": 0, "tasks": []}).encode("utf-8")
        writer.write_snapshot(
            key=spec.key,
            status_code=200,
            content_type="application/json",
            body=body,
            collected_at=now,
            stale_after_s=spec.stale_after_s,
            headers={"Cache-Control": "no-store"},
            visibility_digest=vis_digest if spec.visibility_gated else None,
            visibility_observed_at=now if spec.visibility_gated else None,
        )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")

    work_counts: dict[str, int] = {
        "os.scandir": 0,
        "os.walk": 0,
        "Path.glob": 0,
        "Path.rglob": 0,
        "subprocess.Popen": 0,
        "subprocess.run": 0,
        "iter_task_record_stats": 0,
        "read_cached_task_record": 0,
    }

    orig_scandir = os.scandir
    orig_walk = os.walk
    orig_glob = Path.glob
    orig_rglob = Path.rglob
    orig_popen = subprocess.Popen
    orig_run = subprocess.run
    orig_iter_stats = task_record_store.iter_task_record_stats
    orig_read_task = task_store_paths.read_cached_task_record

    def count_scandir(*args: Any, **kwargs: Any) -> Any:
        work_counts["os.scandir"] += 1
        return orig_scandir(*args, **kwargs)

    def count_walk(*args: Any, **kwargs: Any) -> Any:
        work_counts["os.walk"] += 1
        return orig_walk(*args, **kwargs)

    def count_glob(self: Path, *args: Any, **kwargs: Any) -> Any:
        work_counts["Path.glob"] += 1
        return orig_glob(self, *args, **kwargs)

    def count_rglob(self: Path, *args: Any, **kwargs: Any) -> Any:
        work_counts["Path.rglob"] += 1
        return orig_rglob(self, *args, **kwargs)

    def count_popen(*args: Any, **kwargs: Any) -> Any:
        work_counts["subprocess.Popen"] += 1
        return orig_popen(*args, **kwargs)

    def count_run(*args: Any, **kwargs: Any) -> Any:
        work_counts["subprocess.run"] += 1
        return orig_run(*args, **kwargs)

    def count_iter_stats(*args: Any, **kwargs: Any) -> Any:
        work_counts["iter_task_record_stats"] += 1
        return orig_iter_stats(*args, **kwargs)

    def count_read_task(*args: Any, **kwargs: Any) -> Any:
        work_counts["read_cached_task_record"] += 1
        return orig_read_task(*args, **kwargs)

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        # Warm the read-only SQLite connection once before counting page reads.
        assert client.get("/api/worktrees").status_code == 200

        monkeypatch.setattr(os, "scandir", count_scandir)
        monkeypatch.setattr(os, "walk", count_walk)
        monkeypatch.setattr(Path, "glob", count_glob)
        monkeypatch.setattr(Path, "rglob", count_rglob)
        monkeypatch.setattr(subprocess, "Popen", count_popen)
        monkeypatch.setattr(subprocess, "run", count_run)
        monkeypatch.setattr(task_record_store, "iter_task_record_stats", count_iter_stats)
        monkeypatch.setattr(task_store_paths, "read_cached_task_record", count_read_task)

        for url in _PAGE_READ_URLS:
            resp = client.get(url)
            assert resp.status_code == 200, f"{url} returned {resp.status_code}"
            assert resp.headers.get("X-Snapshot-Source") == "store", f"{url} missed snapshot store"

    assert work_counts == dict.fromkeys(work_counts, 0), f"Page reads performed scanning work: {work_counts}"


@pytest.mark.usefixtures("public_registry")
def test_slow_reads_do_not_scan_sources_on_request_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: /api/fleet/requests, /api/orient, or /api/telemetry/v1/errors regressing to source scans."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    vis_digest = seed_public_proof(writer, now)
    for spec in SNAPSHOT_SPECS:
        payload: dict[str, Any] = {"status": "ok", "key": spec.key}
        if spec.key == "fleet:requests":
            payload = {
                "read_only": True,
                "availability": "available",
                "db_exists": True,
                "requests": [{"request_id": "req-1"}],
                "total": 1,
                "limit": 100,
                "offset": 0,
                "next_offset": None,
                "filters": {},
            }
        elif spec.aging_kind == "orient":
            payload = {
                "generated_at": "2026-12-16T04:00:00Z",
                "meta": {"git": {"generated_at": "2026-12-16T04:00:00Z", "stale_after_s": 30.0, "source": "git", "cache": "hit"}},
                "git": {"branch": "main", "head": "abcdef123"},
            }
        writer.write_snapshot(
            key=spec.key,
            status_code=200,
            content_type="application/json",
            body=json.dumps(payload).encode("utf-8"),
            collected_at=now,
            stale_after_s=spec.stale_after_s,
            headers={"Cache-Control": "no-store"},
            visibility_digest=vis_digest if spec.visibility_gated else None,
            visibility_observed_at=now if spec.visibility_gated else None,
        )
    writer.close()

    def _forbid_fleet_db(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fleet_requests scanned comms DB on request path")

    async def _forbid_orient_collect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("orient ran section collectors on request path")

    def _forbid_telemetry_read(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("telemetry errors scanned event log on request path")

    monkeypatch.setattr(fleet_router, "_read_connection", _forbid_fleet_db)
    monkeypatch.setattr(api_main, "_collect_orient_sections", _forbid_orient_collect)
    monkeypatch.setattr(telemetry_query, "open_read", _forbid_telemetry_read)
    telemetry_calls: list[str | None] = []
    monkeypatch.setattr(
        telemetry_response,
        "build_telemetry_payload",
        lambda session_id=None, **_kw: (telemetry_calls.append(session_id) or {"ctx": 1234, "caller_match": True}),
    )

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        for url in (
            "/api/fleet/requests",
            "/api/fleet/requests?limit=25",
            "/api/orient",
            "/api/orient?lean=true",
            "/api/telemetry/v1/errors?hours=6",
            "/api/telemetry/v1/errors?hours=6&view=monitor",
            "/api/telemetry/v1/errors?hours=24",
            "/api/telemetry/v1/errors?hours=168",
            "/api/telemetry/v1/errors?hours=168&view=monitor",
            "/api/telemetry/v1/errors?hours=336",
            "/api/telemetry/v1/errors?hours=336&view=monitor",
        ):
            resp = client.get(url)
            assert resp.status_code == 200, f"{url} returned {resp.status_code}"
            assert resp.headers.get("X-Snapshot-Source") == "store", f"{url} bypassed snapshot store"

        # With telemetry footer enabled, ONLY session telemetry runs on the request path.
        monkeypatch.setenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", "1")
        monkeypatch.delenv("AGENT_NO_TELEMETRY_FOOTER", raising=False)
        session_resp = client.get("/api/orient?lean=true&session=11111111-1111-1111-1111-111111111111")
        assert session_resp.status_code == 200
        assert session_resp.headers.get("X-Snapshot-Source") == "store"
        assert session_resp.json()["_telemetry"] == {"ctx": 1234, "caller_match": True}
        assert telemetry_calls == ["11111111-1111-1111-1111-111111111111"]


def test_credit_spend_cache_avoids_repeated_full_archive_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: repeated PoolPaceCollector / routing-budget calls re-scanning batch_state/tasks every tick."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    now = datetime.now(UTC)

    scans = 0
    orig_scandir = os.scandir

    def counting_scandir(*args: Any, **kwargs: Any) -> Any:
        nonlocal scans
        scans += 1
        return orig_scandir(*args, **kwargs)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    monkeypatch.setattr(
        prepaid_status,
        "load_codex_account_binding",
        lambda *, environ=None: SimpleNamespace(budget_usd=Decimal("10")),
    )
    state_helpers.cache_invalidate()

    starts = {("claude", "api"): date(2026, 12, 1)}
    for _ in range(3):
        subscriptions._cached_api_credit_cycle_spends(tasks_dir, starts, now=now)
    first_scans = scans
    assert first_scans >= 1, "first call must scan tasks_dir"
    # A 4th call with unchanged tasks_dir must perform zero additional directory scans.
    subscriptions._cached_api_credit_cycle_spends(tasks_dir, starts, now=now)
    assert scans == first_scans, f"expected cached archive scan across repeat calls, got {scans} vs {first_scans}"

    scans = 0
    state_router._cached_credit_estimate(
        "codex", tasks_dir, now,
        state_router._ORIG_CODEX_API_CREDIT_ESTIMATE,
        state_router._ORIG_CODEX_API_CREDIT_ESTIMATE,
    )
    codex_first_scans = scans
    assert codex_first_scans >= 1, "first codex estimate call must scan tasks_dir"
    for _ in range(2):
        state_router._cached_credit_estimate(
            "codex", tasks_dir, now,
            state_router._ORIG_CODEX_API_CREDIT_ESTIMATE,
            state_router._ORIG_CODEX_API_CREDIT_ESTIMATE,
        )
    assert scans == codex_first_scans, f"expected cached codex scan across repeat calls, got {scans} vs {codex_first_scans}"


def test_recent_history_refresh_keeps_catalog_reads_constant_and_strips_internal_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: Monitor history refresh scales catalog reads with task count or exposes internal cache/inventory keys on HTTP routes."""
    from lu_machinery.api import delegate_router
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    repo_slug = "synth-org/synth-pub"
    catalog = {"synth": FleetRepo("synth", repo_slug, "synth", "public-synth", visibility="public")}
    counts: list[int] = []
    for n in (10, 50):
        batch = tmp_path / f"batch-{n}"
        tasks_dir = batch / "tasks"
        tasks_dir.mkdir(parents=True)
        for idx in range(n):
            (tasks_dir / f"t-{idx}.json").write_text(json.dumps({
                "schema_version": 2, "task_id": f"t-{idx}", "status": "done",
                "repository": repo_slug, "started_at": "2026-12-16T00:00:00Z", "finished_at": "2026-12-16T00:01:00Z",
            }))
        ctx = fixture_context(tmp_path).with_roots(batch_state_dir=batch)
        calls = 0

        def spy_catalog():
            nonlocal calls
            calls += 1
            return catalog

        monkeypatch.setattr(delegate_router, "_fleet_catalog", spy_catalog)
        delegate_router._TASK_STATE_CACHE.clear()
        monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
        recent_snap = delegate_router.recent_snapshot(ctx)
        recent_snap.refresh()
        snap, _ = recent_snap.read()
        counts.append(calls)
        assert "coordinator_inventory" in snap
        delegate_router.active_snapshot(ctx).refresh()

        app = create_app(ctx, snapshot_mode="legacy", disable_background_loops=True)
        with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
            for route in ("/api/delegate/recent", "/api/delegate/active"):
                resp = client.get(route)
                assert resp.status_code == 200
                body = resp.json()
                for internal in ("coordinator_inventory", "coordinator_active", "coordinator_incomplete", "coordinator_unreadable"):
                    assert internal not in body
                assert "_vis" not in resp.text

    assert counts[0] == counts[1] <= 1, f"expected constant O(1) catalog reads across 10 vs 50 tasks, got {counts}"
