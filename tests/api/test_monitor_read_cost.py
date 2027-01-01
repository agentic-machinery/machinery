"""Work-counting speed regression guards for Monitor page reads and collector scans.

Counts actual I/O and subprocess work (directory scans, task-record reads,
subprocess spawns) rather than flaky wall-clock milliseconds so any future commit
that makes a page read scan again fails deterministically on every machine.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import pkgutil
import subprocess
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import page_live, state_helpers, state_router, subscriptions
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
    "/api/ops/v1/tool-readiness",
    "/api/session-streams/v1/coordinators",
    "/api/session-streams/v1/coordinators/cto",
    "/api/state/owner-waits/v1?view=monitor",
    "/api/fleet/seats",
    "/api/fleet/deliveries",
    "/api/fleet/deliveries?limit=25",
    "/api/fleet/deliveries?limit=1&state=queued&since=all",
    "/api/fleet/deliveries?limit=1&state=running&since=all",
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
    "/api/provider-limits/v1",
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
        payload: dict[str, Any] = {"status": "ok", "key": spec.key, "total": 0, "tasks": []}
        if spec.key == "coordinators:details:trusted":
            payload = {"schema_version": "coordinator-details.v1", "details": {"cto": {"schema_version": "coordinator-detail.v1", "coordinator": {"id": "cto", "name": "CTO"}}}, "aliases": {}}
        body = json.dumps(payload).encode("utf-8")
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
    first_callers: dict[str, str] = {}

    def record_work(name: str, detail: str = "") -> None:
        if not work_counts[name]:
            thread = threading.current_thread().name
            stack = "".join(traceback.format_stack()[:-2])
            suffix = f" detail={detail}" if detail else ""
            first_callers[name] = f"thread={thread!r}{suffix}\n{stack}"
        work_counts[name] += 1

    orig_scandir = os.scandir
    orig_walk = os.walk
    orig_glob = Path.glob
    orig_rglob = Path.rglob
    orig_popen = subprocess.Popen
    orig_run = subprocess.run
    orig_iter_stats = task_record_store.iter_task_record_stats
    orig_read_task = task_store_paths.read_cached_task_record

    def count_scandir(*args: Any, **kwargs: Any) -> Any:
        record_work("os.scandir")
        return orig_scandir(*args, **kwargs)

    def count_walk(*args: Any, **kwargs: Any) -> Any:
        record_work("os.walk")
        return orig_walk(*args, **kwargs)

    def count_glob(self: Path, *args: Any, **kwargs: Any) -> Any:
        record_work("Path.glob")
        return orig_glob(self, *args, **kwargs)

    def count_rglob(self: Path, *args: Any, **kwargs: Any) -> Any:
        record_work("Path.rglob")
        return orig_rglob(self, *args, **kwargs)

    def count_popen(*args: Any, **kwargs: Any) -> Any:
        record_work("subprocess.Popen", repr(args[0]) if args else repr(kwargs.get("args")))
        return orig_popen(*args, **kwargs)

    def count_run(*args: Any, **kwargs: Any) -> Any:
        record_work("subprocess.run", repr(args[0]) if args else repr(kwargs.get("args")))
        return orig_run(*args, **kwargs)

    def count_iter_stats(*args: Any, **kwargs: Any) -> Any:
        record_work("iter_task_record_stats")
        return orig_iter_stats(*args, **kwargs)

    def count_read_task(*args: Any, **kwargs: Any) -> Any:
        record_work("read_cached_task_record")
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

    caller_details = "\n".join(f"{name}:\n{trace}" for name, trace in first_callers.items())
    assert work_counts == dict.fromkeys(work_counts, 0), (
        f"Page reads performed scanning work: {work_counts}\n{caller_details}"
    )


@pytest.mark.usefixtures("public_registry")
def test_slow_reads_do_not_scan_sources_on_request_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: /api/orient or /api/telemetry/v1/errors regressing to source scans."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    vis_digest = seed_public_proof(writer, now)
    for spec in SNAPSHOT_SPECS:
        payload: dict[str, Any] = {"status": "ok", "key": spec.key}
        if spec.aging_kind == "orient":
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

    async def _forbid_orient_collect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("orient ran section collectors on request path")

    def _forbid_telemetry_read(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("telemetry errors scanned event log on request path")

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
        assert snap["total"] == n
        delegate_router.active_snapshot(ctx).refresh()

        app = create_app(ctx, snapshot_mode="legacy", disable_background_loops=True)
        with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
            for route in ("/api/delegate/recent", "/api/delegate/active"):
                resp = client.get(route)
                assert resp.status_code == 200
                assert "_vis" not in resp.text

    assert counts[0] == counts[1] <= 1, f"expected constant O(1) catalog reads across 10 vs 50 tasks, got {counts}"


def test_snapshot_schema_v2_rejects_pre_upgrade_renders_and_serves_fresh_candidate_responses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: pre-upgrade schema_version=1 snapshots bypass A-02 visibility or A-03 same-repo PR checks after upgrade."""
    import asyncio

    from lu_machinery.api import delegate_router, git_hygiene_router
    from lu_machinery.api.snapshot_collector import SnapshotCollector
    from lu_machinery.api.snapshot_store import (
        _VISIBILITY_KEY,
        SNAPSHOT_SPECS_BY_KEY,
        VisibilityProof,
    )
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    state_helpers.cache_invalidate()
    synth_pub = "synth-org/synth-pub"
    catalog = {"synth": FleetRepo("synth", synth_pub, "synth", "public-synth", visibility="public")}
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})
    monkeypatch.setattr("lu_machinery.api.snapshot_store.load_fleet_repos", lambda: catalog)

    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "pub-task.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "pub-task", "status": "done", "repository": synth_pub,
        "worktree_branch": "agy/pub-task", "started_at": "2026-12-16T00:00:00Z", "finished_at": "2026-12-16T00:01:00Z",
    }))
    (tasks_dir / "priv-task.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "priv-task", "status": "done", "repository": synth_pub,
        "ticket_source_private": True, "started_at": "2026-12-16T00:00:00Z", "finished_at": "2026-12-16T00:02:00Z",
    }))

    # Seed literal pre-upgrade schema_version=1 persisted snapshots (stale unverified PR attribution & leaked private task).
    now = time.time()
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    proof = VisibilityProof(
        registry=frozenset({("synth", synth_pub)}),
        confirmed=frozenset({("synth", synth_pub)}),
        observed_at=now,
    )
    writer.write_snapshot(
        key=_VISIBILITY_KEY, status_code=200, content_type="text/plain",
        body=proof.digest.encode("utf-8"), collected_at=now, observed_at=now,
        stale_after_s=210.0, schema_version=1,
    )
    writer.write_snapshot(
        key="git:pull-requests", status_code=200, content_type="application/json",
        body=json.dumps({"status": "ok", "repositories": [{"key": "synth", "pull_requests": [{"number": 12, "task_reference": "stale-fork-ref"}]}]}).encode("utf-8"),
        collected_at=now, observed_at=now, stale_after_s=210.0,
        headers={"Cache-Control": "no-store"}, visibility_digest=proof.digest, visibility_observed_at=now,
        schema_version=1,
    )
    writer.write_snapshot(
        key="delegate:recent:public", status_code=200, content_type="application/json",
        body=json.dumps({"total": 1, "tasks": [{"task_id": "priv-task"}]}).encode("utf-8"),
        collected_at=now, observed_at=now, stale_after_s=210.0,
        headers={"Cache-Control": "no-store"}, visibility_digest=proof.digest, visibility_observed_at=now,
        schema_version=1,
    )
    writer.close()

    # Pre-upgrade v1 snapshots must be rejected (503 fail-closed), never serving stale unverified/private bodies.
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.10", 50000)) as public_client:
        pr_old = public_client.get("/api/git/pull-requests")
        recent_old = public_client.get("/api/delegate/recent")
        assert pr_old.status_code == 503 and "stale-fork-ref" not in pr_old.text
        assert recent_old.status_code == 503 and "priv-task" not in recent_old.text

    # Run the real collector to generate fresh v2 candidate responses for both routes.
    pr_nodes = [
        {"number": 10, "title": "Same repo PR", "isDraft": False, "createdAt": "2030-01-01T00:00:00Z",
         "headRefName": "agy/pub-task", "isCrossRepository": False, "mergeStateStatus": "CLEAN",
         "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
        {"number": 12, "title": "Fork lookalike PR", "isDraft": False, "createdAt": "2030-01-01T00:00:00Z",
         "headRefName": "agy/pub-task", "isCrossRepository": True, "mergeStateStatus": "CLEAN",
         "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
    ]
    monkeypatch.setattr(
        git_hygiene_router.github_client, "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=json.dumps({"data": {
            "r0": {"nameWithOwner": synth_pub, "isPrivate": False,
                   "pullRequests": {"totalCount": len(pr_nodes), "nodes": pr_nodes}},
        }}), stderr=""),
    )
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    async def _noop() -> None:
        return None

    specs = [SNAPSHOT_SPECS_BY_KEY["git:pull-requests"], SNAPSHOT_SPECS_BY_KEY["delegate:recent:public"]]
    collector = SnapshotCollector(ctx, specs=specs, include_metrics=False)
    monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", _noop)
    monkeypatch.setattr(collector, "_run_host_load_sample", _noop)
    assert asyncio.run(collector.run_once()) == {spec.key: True for spec in specs}
    collector.close()

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.10", 50000)) as public_client:
        pr_new = public_client.get("/api/git/pull-requests")
        recent_new = public_client.get("/api/delegate/recent")
        assert pr_new.status_code == 200 and pr_new.headers.get("X-Snapshot-Source") == "store"
        prs = {row["number"]: row for row in pr_new.json()["repositories"][0]["pull_requests"]}
        assert prs[10]["task_reference"] == "pub-task" and "_head_branch" not in prs[10]
        assert prs[12]["task_reference"] is None and "_head_branch" not in prs[12]
        assert recent_new.status_code == 200 and recent_new.headers.get("X-Snapshot-Source") == "store"
        assert [row["task_id"] for row in recent_new.json()["tasks"]] == ["pub-task"]
        assert "priv-task" not in recent_new.text and "_vis" not in recent_new.text
    state_helpers.cache_invalidate()


def test_snapshot_upgrade_rejects_historical_v2_public_coordinators_and_recovers_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: B-03/A-SNAPSHOT-HISTORICAL-SEED — pre-upgrade schema_version=2 public coordinator snapshot leaks legacy fields after upgrade."""
    import asyncio

    from lu_machinery.api import delegate_router, git_hygiene_router, session_streams_router
    from lu_machinery.api.snapshot_collector import SnapshotCollector
    from lu_machinery.api.snapshot_store import _VISIBILITY_KEY, SNAPSHOT_SPECS_BY_KEY, VisibilityProof
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    state_helpers.cache_invalidate()
    synth_pub = "synth-org/synth-pub"
    catalog = {"synth": FleetRepo("synth", synth_pub, "synth", "public-synth", visibility="public")}
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})
    monkeypatch.setattr(session_streams_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr("lu_machinery.api.snapshot_store.load_fleet_repos", lambda: catalog)

    ctx = fixture_context(tmp_path)
    (ctx.roots.batch_state_dir / "tasks").mkdir(parents=True)
    monkeypatch.setattr(session_streams_router, "_coordinator_roster", lambda: {"epic:1": {"name": "Stream", "repository": "synth", "stream_ids": ["epic:1"]}})
    monkeypatch.setattr(session_streams_router, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(session_streams_router, "_store", lambda _c: SimpleNamespace(list_remote_projections=list))
    monkeypatch.setattr(session_streams_router, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(session_streams_router, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    # Seed literal historical schema_version=2 snapshots from merged Foundation A (before two-field public coordinators).
    now = time.time()
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    proof = VisibilityProof(registry=frozenset({("synth", synth_pub)}), confirmed=frozenset({("synth", synth_pub)}), observed_at=now)
    writer.write_snapshot(key=_VISIBILITY_KEY, status_code=200, content_type="text/plain", body=proof.digest.encode("utf-8"), collected_at=now, observed_at=now, stale_after_s=210.0, schema_version=2)
    writer.write_snapshot(
        key="coordinators:public", status_code=200, content_type="application/json",
        body=json.dumps({"schema_version": "coordinator-status.v1", "coordinators": [{"name": "Stream", "state": "running", "last_report_at": "2026-12-16T00:00:00Z", "workers": [{"agent": "codex"}], "attention": True}]}).encode("utf-8"),
        collected_at=now, observed_at=now, stale_after_s=210.0, headers={"Cache-Control": "no-store"},
        visibility_digest=proof.digest, visibility_observed_at=now, schema_version=2,
    )
    writer.write_snapshot(
        key="coordinators:trusted", status_code=200, content_type="application/json",
        body=json.dumps({"schema_version": "coordinator-status.v1", "coordinators": [{"name": "Stream", "state": "missing"}]}).encode("utf-8"),
        collected_at=now, observed_at=now, stale_after_s=150.0, headers={"Cache-Control": "no-store"}, schema_version=2,
    )
    writer.close()

    # Pre-upgrade v2 snapshots must fail closed (503) and never serve legacy public fields.
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.10", 50000)) as pub_client:
        stale_pub = pub_client.get("/api/session-streams/v1/coordinators")
        assert stale_pub.status_code == 503
        assert "last_report_at" not in stale_pub.text and "workers" not in stale_pub.text

    # Normal fresh recovery via real SnapshotCollector.run_once().
    monkeypatch.setattr(git_hygiene_router.github_client, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"r0": {"nameWithOwner": synth_pub, "isPrivate": False, "pullRequests": {"totalCount": 0, "nodes": []}}}}), stderr=""))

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
    assert asyncio.run(collector.run_once()) == {s.key: True for s in specs}
    collector.close()

    with (
        TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.10", 50000)) as pub_client,
        TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as trusted_client,
    ):
        fresh_pub = pub_client.get("/api/session-streams/v1/coordinators")
        assert fresh_pub.status_code == 200 and fresh_pub.headers.get("X-Snapshot-Source") == "store"
        assert fresh_pub.json()["coordinators"] == [{"name": "CTO", "state": "resting"}, {"name": "Stream", "state": "resting"}]
        assert pub_client.get("/api/session-streams/v1/coordinators/epic:1").status_code == 403
        fresh_trusted = trusted_client.get("/api/session-streams/v1/coordinators/epic:1")
        assert fresh_trusted.status_code == 200 and fresh_trusted.headers.get("X-Snapshot-Source") == "store"
        assert fresh_trusted.json()["coordinator"]["roster_state"] == "resting"
    state_helpers.cache_invalidate()


def test_reader_rounds_open_only_new_records_while_an_owner_order_waits(tmp_path, monkeypatch, public_registry) -> None:
    """Defect class (#4249): a round of the Monitor reader opens the whole task store again for a few new records."""
    import asyncio
    import sys
    from dataclasses import replace

    from lu_machinery.api import fleet_workers_router, page_life, snapshot_collector
    from lu_machinery.api.snapshot_store import SNAPSHOT_SPECS_BY_KEY
    from lu_machinery.dispatcher import queue

    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    (tasks / queue.DIRECTORY).mkdir(parents=True)
    settled = task_record_store._TASK_INDEX_MIN_FILES * 2
    earlier = time.time() - 3600

    def record(name: str, **fields: Any) -> None:
        path = tasks / f"{name}.json"
        path.write_text(json.dumps({
            "task_id": name, "schema_version": 2, "run_nonce": name, "agent": "claude", "model": "claude-opus-5-6",
            "status": "done", "started_at": "2026-12-25T00:00:00+00:00", "finished_at": "2026-12-25T00:01:00+00:00",
            **fields,
        }), encoding="utf-8")
        os.utime(path, (earlier, earlier))

    for number in range(settled):
        record(f"old-{number}")
    record("holder", status="running", pid=os.getpid(), priority="owner", mode="workspace-write")
    (tasks / queue.DIRECTORY / "waiter.json").write_text(json.dumps({
        "file": "waiter.json", "task_id": "waiter", "run_nonce": "waiter", "agent": "codex", "model": "gpt-6.2-sol",
        "mode": "workspace-write", "repo": "public", "server": None, "submitter": None, "brief_sha256": "0",
        "queued_at": "2026-12-25T00:02:00+00:00", "limits": ["queue_order"], "waits_for": [], "tries": 1,
        "cancelling": False, "review": False, "write": True, "servers": ["main"], "holds_back": True,
        "priority": "owner", "waiting_owner_cap": True, "pid": os.getpid(), "process_start": "1",
    }), encoding="utf-8")
    monkeypatch.setattr(queue, "_alive", lambda _ticket: True)

    opened: list[str] | None = None

    def watch(event: str, args: tuple[Any, ...]) -> None:
        if event == "open" and opened is not None and isinstance(args[0], (str, os.PathLike)):
            name = os.path.basename(os.fspath(args[0]))
            if name.startswith(("old-", "new-", "holder")) and name.endswith(".json"):
                opened.append(name)

    sys.addaudithook(watch)  # it stays for the process, and is idle once ``opened`` is None again
    specs = [replace(SNAPSHOT_SPECS_BY_KEY[key], timeout_s=60.0)
             for key in ("delegate:active", "fleet:workers", "coordinators:details:trusted")]
    collector = snapshot_collector.SnapshotCollector(ctx, specs=specs, include_metrics=False)

    async def read_all() -> list[bool]:
        with task_store_paths.CollectorTaskBatch(collector._task_index).use():
            await asyncio.to_thread(fleet_workers_router.workers_snapshot(ctx).refresh)
            await asyncio.to_thread(page_life.collect_task_index, ctx, tmp_path, datetime.now(UTC), None)
            return [await collector.collect_one(spec) for spec in specs]

    def round_() -> list[str]:
        nonlocal opened
        opened = []
        try:
            asyncio.run(read_all())
            return opened
        finally:
            opened = None

    try:
        assert len(set(round_())) == settled + 1  # a cold start has to read them all
        for number in range(3):
            record(f"new-{number}")
        again = round_()
        shown = fleet_workers_router.stored_work(ctx, fleet_workers_router.RUNNING_WORK)
    finally:
        collector.close()
    assert {name for name in again if name.startswith("new-")} == {"new-0.json", "new-1.json", "new-2.json"}
    assert not [name for name in again if name.startswith("old-")]
    assert shown is not None
    waiter = next(item for item in shown[0]["items"] if item["task_id"] == "waiter")
    assert waiter["owner_place"]["holders"] == ["holder"]


def test_a_listing_checks_the_model_catalog_once(monkeypatch) -> None:
    """Defect class (#4249): each row of a task list checks again whether the model catalog changed on disk."""
    from lu_machinery.api import delegate_router, panel_values

    checks = 0
    read = panel_values.load_model_catalog

    def counted() -> dict[str, Any]:
        nonlocal checks
        checks += 1
        return read()

    monkeypatch.setattr(panel_values, "load_model_catalog", counted)
    rows = [{"task_id": f"task-{number}", "agent": "claude", "model": "claude-opus-5-6"} for number in range(5)]
    shown = delegate_router._panel_tasks({"total": 5, "tasks": rows})
    assert [row["model"] for row in shown["tasks"]] == ["claude-opus-5-6"] * 5
    assert checks == 1


def test_background_cache_refreshes_drain_before_returning(monkeypatch) -> None:
    """Defect class (#3170): detached status-cache-refresh / SWR threads outlive a test and run subprocesses inside the next test."""

    def _assert_drain_waits_for_worker(
        label: str,
        start_worker: Callable[[Callable[[], str]], None],
        observe_wait: Callable[[Callable[[], bool]], None],
        expected_worker_name: str,
    ) -> None:
        started = threading.Event()
        release = threading.Event()
        waited_again = threading.Event()
        drain_done = threading.Event()
        drain_ok = threading.Event()
        cond = threading.Condition()
        waits: list[str] = []
        finished: list[str] = []

        def _work() -> str:
            started.set()
            assert release.wait(timeout=5.0)
            finished.append(label)
            return label

        def _first_wait_expires() -> bool:
            """True for the first wait, which must return at once as if its time were up; later waits are real."""
            with cond:
                waits.append(label)
                if len(waits) == 1:
                    return True
                waited_again.set()
                cond.notify_all()
                return False

        def _drain() -> None:
            try:
                state_helpers.drain_background_refreshes_for_tests(timeout_s=5.0)
                drain_ok.set()
            finally:
                with cond:
                    drain_done.set()
                    cond.notify_all()

        start_worker(_work)
        drainer: threading.Thread | None = None
        try:
            assert started.wait(timeout=5.0)
            with pytest.raises(RuntimeError, match=expected_worker_name):
                state_helpers.drain_background_refreshes_for_tests(timeout_s=0.0)
            observe_wait(_first_wait_expires)
            drainer = threading.Thread(target=_drain, daemon=True)
            drainer.start()
            with cond:
                assert cond.wait_for(lambda: waited_again.is_set() or drain_done.is_set(), timeout=5.0)
            assert waits, f"drain returned without entering its wait for {label}"
            assert not drain_done.is_set(), f"drain returned after one wait while the {label} worker was still held"
            assert not finished
        finally:
            release.set()
            if drainer is not None:
                drainer.join(timeout=5.0)

        assert drain_ok.is_set()
        assert drain_done.is_set()
        assert finished == [label]

    def _observe_ttl_join(wait_expires: Callable[[], bool]) -> None:
        with state_helpers._refresh_keys_lock:
            ttl_threads = [t for t in state_helpers._refresh_threads if t.is_alive()]
        assert len(ttl_threads) == 1
        worker = ttl_threads[0]
        orig_join = worker.join

        def _observed_join(timeout: float | None = None) -> None:
            if not wait_expires():
                orig_join(timeout=timeout)

        monkeypatch.setattr(worker, "join", _observed_join)

    _assert_drain_waits_for_worker(
        "ttl",
        lambda work: state_helpers.schedule_cache_refresh("drain-test:ttl", 60.0, work),
        _observe_ttl_join,
        "status-cache-refresh",
    )

    orig_wait = state_helpers.concurrent.futures.wait

    def _observe_swr_wait(wait_expires: Callable[[], bool]) -> None:
        def _observed_wait(
            fs: Any,
            timeout: float | None = None,
            return_when: str = concurrent.futures.ALL_COMPLETED,
        ) -> Any:
            if wait_expires():
                return set(), set(fs)
            return orig_wait(fs, timeout=timeout, return_when=return_when)

        monkeypatch.setattr(state_helpers.concurrent.futures, "wait", _observed_wait)

    _assert_drain_waits_for_worker(
        "swr",
        lambda work: state_helpers._queue_swr_refresh("drain-test:swr", 60.0, work),
        _observe_swr_wait,
        "swr-cache-refresh",
    )


def test_api_drain_waits_for_project_state_refresh_workers(
    monkeypatch: pytest.MonkeyPatch,
    drain_api_background_threads: Callable[[], None],
) -> None:
    """Defect class (#3170): stale project-state refreshes started during lifespan outlive API test drain."""
    from lu_machinery.api import project_state_router

    host_id = "host-drain-test"
    started = threading.Event()
    release = threading.Event()
    wait_entered = threading.Event()
    drain_done = threading.Event()
    drain_ok = threading.Event()
    cond = threading.Condition()
    finished: list[str] = []

    def _collect(target_host: str) -> dict[str, Any]:
        started.set()
        assert release.wait(timeout=5.0)
        finished.append(target_host)
        return {"host_id": target_host}

    monkeypatch.setattr(project_state_router, "collect_local_document", _collect)
    with project_state_router._LOCAL_DOCUMENT_LOCK:
        project_state_router._LOCAL_DOCUMENT_CACHE[host_id] = project_state_router._LocalDocumentCacheEntry(
            {"host_id": host_id},
            time.monotonic() - project_state_router.LOCAL_DOCUMENT_FRESH_S - 1.0,
        )

    snapshot = project_state_router.get_cached_local_document(host_id)
    assert snapshot.freshness == "stale"
    assert started.wait(timeout=5.0)
    with project_state_router._LOCAL_DOCUMENT_LOCK:
        worker = project_state_router._LOCAL_DOCUMENT_REFRESH_THREADS[host_id]

    orig_join = worker.join
    drainer: threading.Thread | None = None
    try:
        # Simulate a drain timeout without sleeping: live worker stays tracked and drain fails naming it.
        monkeypatch.setattr(worker, "join", lambda timeout=None: None)
        with pytest.raises(RuntimeError, match=f"project-state-refresh-{host_id}"):
            project_state_router.reset_local_document_cache()
        with project_state_router._LOCAL_DOCUMENT_LOCK:
            assert project_state_router._LOCAL_DOCUMENT_REFRESH_THREADS.get(host_id) is worker

        def _observed_join(timeout: float | None = None) -> None:
            with cond:
                wait_entered.set()
                cond.notify_all()
            orig_join(timeout=timeout)

        monkeypatch.setattr(worker, "join", _observed_join)

        def _drain() -> None:
            try:
                drain_api_background_threads()
                drain_ok.set()
            finally:
                with cond:
                    drain_done.set()
                    cond.notify_all()

        drainer = threading.Thread(target=_drain, daemon=True)
        drainer.start()
        with cond:
            assert cond.wait_for(lambda: wait_entered.is_set() or drain_done.is_set(), timeout=5.0)
        assert wait_entered.is_set(), "API drain returned without waiting on project-state refresh worker"
        assert not drain_done.is_set(), "API drain returned while project-state refresh worker was held"
        assert not finished
    finally:
        monkeypatch.setattr(worker, "join", orig_join)
        release.set()
        if drainer is not None:
            drainer.join(timeout=5.0)
        orig_join(timeout=5.0)

    assert drain_ok.is_set()
    assert drain_done.is_set()
    assert finished == [host_id]
    with project_state_router._LOCAL_DOCUMENT_LOCK:
        assert host_id not in project_state_router._LOCAL_DOCUMENT_REFRESH_THREADS


def _assert_api_drain_reports_then_waits(
    monkeypatch: pytest.MonkeyPatch, drain: Callable[[], None], start: Callable[[], object], name: str,
    started: threading.Event, release: threading.Event,
) -> None:
    """The API drain names the held worker ``start`` leaves behind, and succeeds once that worker ended."""
    before = set(threading.enumerate())
    worker: threading.Thread | None = None
    try:
        start()
        assert started.wait(timeout=5.0)
        (worker,) = [thread for thread in threading.enumerate() if thread not in before and thread.name == name]
        with monkeypatch.context() as patch:
            # The join limit passes without sleeping.
            patch.setattr(worker, "join", lambda timeout=None: None)
            with pytest.raises(RuntimeError, match=name):
                drain()
    finally:
        release.set()
    drain()
    assert not worker.is_alive()


def test_api_drain_waits_for_orient_worker_of_a_fixture_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, drain_api_background_threads: Callable[[], None],
) -> None:
    """Defect class (#3170): a section worker of an app with its own context outlives the API test drain."""
    started, release = threading.Event(), threading.Event()

    def _collect(_ctx: Any) -> dict[str, Any]:
        started.set()
        assert release.wait(timeout=5.0)
        return {}

    monkeypatch.setattr(api_main, "_collect_git_orient_data", _collect)
    monkeypatch.setattr(api_main, "ORIENT_SECTION_HARD_TIMEOUT_S", 0.0)
    client = TestClient(create_app(fixture_context(tmp_path)))
    _assert_api_drain_reports_then_waits(
        monkeypatch, drain_api_background_threads, lambda: client.get("/api/orient?sections=git"),
        "orient-git-refresh", started, release,
    )


@pytest.mark.parametrize(("target", "starter", "name"), [
    ("page_live.Live._refresh", "page_live.Live._wake", "page-live-github"),
    ("page_live.Live._refresh_local", "page_live.Live._wake_local", "page-live-local"),
    ("subscription_usage._refresh_cursor_usage_live", "subscription_usage.trigger_cursor_background_refresh",
     "cursor-usage-refresh"),
    ("subscription_usage._refresh_api_accounts_live", "subscription_usage.trigger_api_account_background_refresh",
     "api-account-refresh"),
])
def test_api_drain_waits_for_route_workers_without_their_own_drain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, drain_api_background_threads: Callable[[], None],
    target: str, starter: str, name: str,
) -> None:
    """Defect class (#3170): a page-live or usage worker started by a route outlives the API test drain."""
    started, release = threading.Event(), threading.Event()

    def _held(*_args: Any) -> None:
        started.set()
        assert release.wait(timeout=5.0)

    monkeypatch.setattr(f"lu_machinery.api.{target}", _held)
    start: Any = pkgutil.resolve_name(f"lu_machinery.api.{starter.replace('.', ':', 1)}")
    args = (page_live.Live(fixture_context(tmp_path)),) if starter.startswith("page_live") else ()
    _assert_api_drain_reports_then_waits(
        monkeypatch, drain_api_background_threads, lambda: start(*args), name, started, release,
    )


def test_orient_reset_keeps_tracking_and_reports_live_idle_pr_worker(monkeypatch) -> None:
    """Defect class (#3170): orient test reset clears the idle-PR registry while a slow worker is still alive."""
    scope = "drain-test-idle-pr-scope"
    started = threading.Event()
    release = threading.Event()

    def _collect() -> dict[str, Any]:
        started.set()
        assert release.wait(timeout=5.0)
        return {"idle_prs": []}

    api_main._idle_pr_next_retry_at.pop(scope, None)
    api_main._schedule_idle_pr_refresh(_collect, scope)
    assert started.wait(timeout=5.0)
    with api_main._idle_pr_refresh_lock:
        worker = api_main._idle_pr_refresh_threads[scope]

    orig_join = worker.join
    try:
        # Simulate a join timeout without sleeping: live worker must remain tracked and reset must fail naming it.
        monkeypatch.setattr(worker, "join", lambda timeout=None: None)
        with pytest.raises(RuntimeError, match="orient-idle-pr-refresh"):
            api_main.reset_detached_orient_state_for_tests()
        with api_main._idle_pr_refresh_lock:
            assert api_main._idle_pr_refresh_threads.get(scope) is worker
    finally:
        monkeypatch.setattr(worker, "join", orig_join)
        release.set()
        orig_join(timeout=5.0)
        api_main._idle_pr_last_good.pop(scope, None)
        api_main._idle_pr_last_error.pop(scope, None)
        api_main._idle_pr_next_retry_at.pop(scope, None)

    api_main.reset_detached_orient_state_for_tests()
    with api_main._idle_pr_refresh_lock:
        assert scope not in api_main._idle_pr_refresh_threads


def test_cache_get_or_refresh_recovers_after_thread_start_error(monkeypatch) -> None:
    """Defect class (#3170): a failed refresh thread start wedges cache_get_or_refresh on an unsettled flight future."""
    orig_start = state_helpers._start_refresh_thread

    # Cold cache path: start failure propagates, settles & removes the flight, and the next call retries.
    cold_key = "start-error-test:cold"
    cold_calls = 0
    cold_claimed: list[concurrent.futures.Future[Any] | None] = []
    fail_once = True

    def _fail_first_cold(target: Callable[[], None]) -> threading.Thread:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            with state_helpers._inflight_lock:
                cold_claimed.append(state_helpers._inflight_futures.get(cold_key))
            raise RuntimeError("can't start new thread")
        return orig_start(target)

    def _compute_cold() -> str:
        nonlocal cold_calls
        cold_calls += 1
        return "fresh-cold"

    monkeypatch.setattr(state_helpers, "_start_refresh_thread", _fail_first_cold)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        state_helpers.cache_get_or_refresh(cold_key, 60.0, _compute_cold, wait_s=1.0)
    assert len(cold_claimed) == 1 and cold_claimed[0] is not None
    assert cold_claimed[0].done()
    assert isinstance(cold_claimed[0].exception(), RuntimeError)
    with state_helpers._inflight_lock:
        assert cold_key not in state_helpers._inflight_futures

    assert state_helpers.cache_get_or_refresh(cold_key, 60.0, _compute_cold, wait_s=5.0) == ("fresh-cold", 0.0)
    assert cold_calls == 1

    # Stale cache path: start failure settles & removes the flight, serves stale, and the next call retries.
    stale_key = "start-error-test:stale"
    state_helpers.cache_set(stale_key, "stale-value")
    stale_calls = 0
    stale_claimed: list[concurrent.futures.Future[Any] | None] = []
    fail_stale_once = True

    def _fail_first_stale(target: Callable[[], None]) -> threading.Thread:
        nonlocal fail_stale_once
        if fail_stale_once:
            fail_stale_once = False
            with state_helpers._inflight_lock:
                stale_claimed.append(state_helpers._inflight_futures.get(stale_key))
            raise RuntimeError("can't start new thread")
        return orig_start(target)

    def _compute_stale() -> str:
        nonlocal stale_calls
        stale_calls += 1
        return "fresh-stale"

    monkeypatch.setattr(state_helpers, "_start_refresh_thread", _fail_first_stale)
    stale_result = state_helpers.cache_get_or_refresh(stale_key, 0.0, _compute_stale, wait_s=1.0)
    assert stale_result is not None and stale_result[0] == "stale-value"
    assert len(stale_claimed) == 1 and stale_claimed[0] is not None
    assert stale_claimed[0].done()
    assert isinstance(stale_claimed[0].exception(), RuntimeError)
    with state_helpers._inflight_lock:
        assert stale_key not in state_helpers._inflight_futures

    assert state_helpers.cache_get_or_refresh(stale_key, 0.0, _compute_stale, wait_s=5.0) == ("fresh-stale", 0.0)
    assert stale_calls == 1
