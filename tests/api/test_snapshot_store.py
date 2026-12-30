"""Tests for the SQLite WAL Monitor snapshot store, dynamic aging, load, and failure modes."""

from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import snapshot_store
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.project_state_store import StoredReport
from lu_machinery.api.snapshot_store import (
    METRICS_PUBLIC_KEY,
    ROUTING_BUDGET_MAX_AGE_S,
    SNAPSHOT_COLLECTOR_ENV,
    SNAPSHOT_MODE_ENV,
    SNAPSHOT_SCHEMA_VERSION,
    SNAPSHOT_SPECS_BY_KEY,
    VISIBILITY_FRESHNESS_BOUND_S,
    SnapshotStoreReader,
    SnapshotStoreWriteError,
    SnapshotStoreWriter,
    compute_registry_visibility_digest,
    load_pushed_reports,
    mirror_pushed_reports,
    resolve_collector_launch_mode,
    resolve_snapshot_mode,
    snapshot_db_path,
)
from lu_machinery.api.telemetry import response as telemetry_response
from lu_machinery.config_layer import load_config_data


@pytest.fixture
def public_registry() -> Iterator[None]:
    """The host's dual-slug selector is deliberately absent in isolated tests."""
    from lu_machinery.api import git_hygiene_router
    from lu_machinery.orchestration.fleet_repos import FleetRepo

    repos = {
        "machinery": FleetRepo("machinery", "org/machinery", "machinery", "public-labs"),
        "kubedojo-labs": FleetRepo("kubedojo-labs", "kube-dojo/kubedojo-labs", "labs", "public-labs"),
    }
    with pytest.MonkeyPatch.context() as patch:
        for module in (snapshot_store, git_hygiene_router):
            patch.setattr(module, "load_fleet_repos", lambda: repos)
        yield


def seed_public_proof(writer: SnapshotStoreWriter, now: float) -> str:
    """A complete all-public GitHub reading for tests that write view bytes directly."""
    pairs = snapshot_store.registry_public_pairs()
    assert pairs is not None
    proof = snapshot_store.VisibilityProof(pairs, pairs, now)
    writer.publish_visibility(proof)
    return proof.digest


def _snapshot_client(ctx: Any) -> TestClient:
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    return TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def test_stored_milestones_use_the_time_of_each_response(tmp_path: Path, monkeypatch, public_registry) -> None:
    """Defect class: the collection time or a cached Date keeps a past-deadline figure visible."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    digest = seed_public_proof(writer, now)
    writer.write_snapshot(
        key="milestones:monitor", status_code=200, content_type="application/json",
        body=b'{"status":"ok","repositories":[],"stale":false}', collected_at=now,
        stale_after_s=210, visibility_digest=digest, visibility_observed_at=now,
        headers={"X-Snapshot-Served-At": "2000-01-01T00:00:00Z"},
    )
    writer.close()
    with _snapshot_client(ctx) as client:
        for offset in (10, 30):
            monkeypatch.setattr(snapshot_store.time, "time", lambda at=now + offset: at)
            response = client.get("/api/milestones?view=monitor")
            assert response.status_code == 200
            served = datetime.fromisoformat(response.headers["x-snapshot-served-at"])
            assert served == datetime.fromtimestamp(now + offset, UTC)


def test_mode_resolution_fails_closed_on_invalid_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: silent fallback on invalid mode or collector configuration."""
    ctx = fixture_context(tmp_path)
    monkeypatch.delenv(SNAPSHOT_MODE_ENV, raising=False)
    monkeypatch.delenv(SNAPSHOT_COLLECTOR_ENV, raising=False)
    assert resolve_snapshot_mode(ctx) == "legacy"

    monkeypatch.setenv(SNAPSHOT_MODE_ENV, "invalid-mode")
    with pytest.raises(ValueError, match=SNAPSHOT_MODE_ENV):
        resolve_snapshot_mode(ctx)

    monkeypatch.setenv(SNAPSHOT_MODE_ENV, "snapshot")
    assert resolve_snapshot_mode(ctx) == "snapshot"

    monkeypatch.setenv(SNAPSHOT_COLLECTOR_ENV, "off")
    with pytest.raises(ValueError, match=SNAPSHOT_COLLECTOR_ENV):
        resolve_collector_launch_mode("snapshot")

    monkeypatch.setenv(SNAPSHOT_COLLECTOR_ENV, "bogus")
    with pytest.raises(ValueError, match=SNAPSHOT_COLLECTOR_ENV):
        resolve_collector_launch_mode("snapshot")


def test_empty_store_answers_immediately_with_honest_unavailable(tmp_path: Path) -> None:
    """Defect class: empty snapshot store hanging or fabricating fresh/zero readings."""
    ctx = fixture_context(tmp_path)
    with _snapshot_client(ctx) as client:
        for path, expected_detail in (
            ("/api/state/routing-budget", "routing budget warming"),
            ("/api/ai-accounts/v1", "AI account figures warming"),
            ("/api/releases/v1", "snapshot not ready"),
            ("/api/worktrees", "snapshot not ready"),
            ("/api/fleet/seats", "snapshot not ready"),
        ):
            resp = client.get(path)
            assert resp.status_code == 503, path
            assert resp.headers["X-Snapshot-Age-S"] == "unknown"
            assert resp.headers["X-Snapshot-State"] == "unavailable"
            assert resp.headers["Retry-After"] == "2"
            assert resp.headers["Cache-Control"] == "no-store"
            assert resp.json()["detail"] == expected_detail


@pytest.mark.usefixtures("public_registry")
def test_wal_round_trip_etag_304_gzip_and_true_age(tmp_path: Path) -> None:
    """Defect class: losing true observation age, ETag revalidation, or gzip compression."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(db)
    payload = {"availability": "ok", "releases": [{"version": f"0.1.{i}", "pad": "x" * 60} for i in range(40)]}
    raw = json.dumps(payload).encode("utf-8")
    collected_at = time.time() - 42.0
    observed_at = time.time() - 100.0
    etag = writer.write_snapshot(
        key="releases:v1:p1",
        status_code=200,
        content_type="application/json",
        body=raw,
        collected_at=collected_at,
        observed_at=observed_at,
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        headers={"Cache-Control": "no-store"},
        visibility_digest=seed_public_proof(writer, observed_at),
        visibility_observed_at=observed_at,
    )
    writer.close()

    with _snapshot_client(ctx) as client:
        resp = client.get("/api/releases/v1")
        assert resp.status_code == 200
        assert resp.json() == payload
        assert resp.headers["ETag"] == etag
        assert resp.headers["X-Snapshot-State"] == "fresh"
        assert resp.headers["X-Snapshot-Source"] == "store"
        # True age uses the older observed_at (~100s), never hiding upstream age.
        assert float(resp.headers["X-Snapshot-Age-S"]) >= 99.0

        # Conditional GET returns 304 Not Modified with zero body.
        not_mod = client.get("/api/releases/v1", headers={"If-None-Match": etag})
        assert not_mod.status_code == 304
        assert not_mod.content == b""
        assert not_mod.headers["ETag"] == etag

        # Identity encoding stays compatible with route-wide OPSEC sanitization even when client sends Accept-Encoding: gzip.
        gz_resp = client.get("/api/releases/v1", headers={"Accept-Encoding": "gzip"})
        assert gz_resp.status_code == 200
        assert gz_resp.json() == payload


def test_stale_and_unavailable_never_shown_as_fresh(tmp_path: Path) -> None:
    """Defect class: stale or unavailable snapshot misreported as fresh."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key="worktrees",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"count": 1, "worktrees": []}).encode("utf-8"),
        collected_at=time.time() - 500.0,
        stale_after_s=120.0,
    )
    writer.write_snapshot(
        key="fleet:seats",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"availability": "db_unavailable", "seats": []}).encode("utf-8"),
        collected_at=time.time(),
        stale_after_s=90.0,
        unavailable=True,
    )
    writer.close()

    with _snapshot_client(ctx) as client:
        stale_resp = client.get("/api/worktrees")
        assert stale_resp.status_code == 200
        assert stale_resp.headers["X-Snapshot-State"] == "stale"
        assert float(stale_resp.headers["X-Snapshot-Age-S"]) >= 499.0

        unavail_resp = client.get("/api/fleet/seats")
        assert unavail_resp.status_code == 200
        assert unavail_resp.headers["X-Snapshot-State"] == "unavailable"
        assert unavail_resp.headers["X-Snapshot-Age-S"] == "unknown"


@pytest.mark.parametrize(("key", "path", "written"), [
    ("worktrees", "/api/worktrees", SNAPSHOT_SCHEMA_VERSION + 99),
    ("fleet:workers", "/api/fleet/workers/v1", 3),  # the last version whose workers listed observers
])
def test_schema_version_mismatch_treated_as_miss(tmp_path: Path, key: str, path: str, written: int) -> None:
    """Defect class: serving an incompatible snapshot schema after a release upgrade."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key=key,
        status_code=200,
        content_type="application/json",
        body=b'{"legacy":true}',
        collected_at=time.time(),
        stale_after_s=120.0,
        schema_version=written,
    )
    writer.close()

    with _snapshot_client(ctx) as client:
        resp = client.get(path)
        assert resp.status_code == 503
        assert resp.headers["X-Snapshot-State"] == "unavailable"


@pytest.mark.parametrize(("elapsed", "record_ttl"), [(100, 900), (150, 120), (901, 900)])
def test_stored_claude_copies_cannot_outlive_their_own_sample_or_the_route(tmp_path, monkeypatch, elapsed, record_ttl):
    from types import SimpleNamespace

    from tests.helpers.claude_account_fixtures import account_row

    # Isolate the per-sample TTL from both snapshot expiry bounds.
    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "120" if elapsed == 100 else "1200")
    collected = datetime.now(UTC).replace(microsecond=0)

    def stamp(age):
        return (collected - timedelta(seconds=age)).isoformat()

    probe = {"freshness": "fresh", "stale": False, "age_s": 30, "fetched_at": stamp(30), "weekly_used_pct": 45}
    copies = [
        {"account": name, "reading": {"status": "fresh", "read_at": stamp(age), "age_s": age}}
        for name, age in (("Claude a", 5), ("Claude b", 20))
    ]
    budget = {
        "agents": {"claude": {"freshness": "fresh", "age_s": 30, "codexbar": probe}},
        "diagnostics": {"codexbar_freshness": {"claude": "fresh"}},
        "subscriptions": {"providers": [{"provider": "claude", "accounts": copies}]},
    }
    if elapsed == 100:
        # Both explicit rows are newer than their siblings. At global expiry even a
        # legacy payload with no account table must retire all projected readings.
        budget["claude_accounts"] = {f"claude:{k}": {**account_row(55), "updated": stamp(1), "age_s": 1} for k in "ab"}
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(
        key="routing-budget:dispatch:subs", status_code=200, content_type="application/json",
        body=json.dumps(budget).encode(), collected_at=collected.timestamp(), stale_after_s=record_ttl,
    )
    writer.close()
    monkeypatch.setattr(snapshot_store, "time", SimpleNamespace(time=lambda: collected.timestamp() + elapsed))
    with _snapshot_client(ctx) as client:
        response = client.get("/api/state/routing-budget?include_subscriptions=true")
    assert response.status_code == 200
    data = response.json()
    lane = data["agents"]["claude"]
    assert lane["codexbar"] == {**probe, "age_s": 30 + elapsed, "stale": True, "freshness": "stale_last_good"}
    assert (lane["freshness"], lane["age_s"]) == ("stale_last_good", 30 + elapsed)
    assert data["diagnostics"]["codexbar_freshness"]["claude"] == "stale_last_good"
    assert data["diagnostics"]["codexbar_stale_sources"]["claude"] == 30 + elapsed
    a, b = data["subscriptions"]["providers"][0]["accounts"]
    assert b["reading"] == {"status": "stale", "read_at": stamp(20), "age_s": 20 + elapsed}
    assert a["reading"] == {"status": "fresh" if elapsed == 100 else "stale", "read_at": stamp(5), "age_s": 5 + elapsed}
    if elapsed == 100:
        assert all(row["status"] == "ok" for row in data["claude_accounts"].values())


def test_dynamic_aging_withdraws_stale_routing_budget_authorization(tmp_path: Path) -> None:
    """Defect class: stale routing-budget snapshot continuing to authorize dispatch lanes."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    budget = {
        "diagnostics": {"data_age_s": 5.0, "stale": False, "stale_threshold_s": ROUTING_BUDGET_MAX_AGE_S},
        "recommendation": {"primary_agent_for_code": "codex", "warnings": []},
        "agents": {"codex": {"eligible": True, "status": "cool", "health": {"eligible": True}}},
        "ranked_by_headroom": ["codex"],
        "pools": {"codex:a": {"status": "cool", "stale": False, "spend_allowed": True}},
        "preferred_claude_account": "a",
        "preferred_claude_account_reason": "balance",
    }
    writer.write_snapshot(
        key="routing-budget:dispatch",
        status_code=200,
        content_type="application/json",
        body=json.dumps(budget).encode("utf-8"),
        collected_at=time.time() - (ROUTING_BUDGET_MAX_AGE_S + 60.0),
        stale_after_s=ROUTING_BUDGET_MAX_AGE_S,
    )
    writer.close()

    with _snapshot_client(ctx) as client:
        resp = client.get("/api/state/routing-budget")
        assert resp.status_code == 200
        assert resp.headers["X-Snapshot-State"] == "stale"
        data = resp.json()
        assert data["diagnostics"]["stale"] is True
        assert data["diagnostics"]["data_age_s"] >= ROUTING_BUDGET_MAX_AGE_S
        assert data["recommendation"]["primary_agent_for_code"] is None
        assert data["agents"]["codex"]["eligible"] is False
        assert data["agents"]["codex"]["status"] == "unknown"
        assert data["ranked_by_headroom"] == []
        assert data["pools"]["codex:a"]["spend_allowed"] is False
        assert data["pools"]["codex:a"]["stale"] is True
        assert data["preferred_claude_account"] is None
        assert data["preferred_claude_account_reason"] == "budget_stale"


def test_a_stored_forecast_is_served_only_while_it_is_measured_and_fresh(tmp_path: Path) -> None:
    """Defect class: a forecast from before the upgrade, or from a reading that aged since, is served as current."""
    from lu_machinery.api import subscriptions

    now = time.time()

    def at(seconds: float) -> str:
        return datetime.fromtimestamp(now + seconds, tz=UTC).isoformat().replace("+00:00", "Z")

    def pool(read_ago: float, resets_in: float = 9e4, **forecast: Any) -> dict[str, Any]:
        return {"status": "cool", "pace_reason": "runs_out_before_reset", "meter_read_at": at(-read_ago), "spend_allowed": True,
                "weekly_resets_at": at(resets_in), "drain_deadline_at": at(-15),
                "burn_pct_per_hour": 4.5, "projected_left_at_target_pct": 0.0, "runs_out_at": "2030-01-02T00:00:00Z",
                "runs_out_in_s": 3600, "unspent_headroom": forecast}

    measured = subscriptions._headroom("runs_out", "runs_out_before_reset", 0, 9e4, used_pct=20.0, burn_pct_per_hour=4.5,
                                       runs_out_at="2030-01-02T00:00:00Z", short_s=7200.0, ends_with="reset")
    budget = {"pools": {
        "claude:a": pool(10, **measured), "claude:b": pool(subscriptions.STALE_AFTER_S + 60, **measured),
        "agy:gemini": pool(10, -15, **measured), "agy:gemini:b": pool(10, **{**measured, "ends_with": "plan"}),
        "codex:b": pool(10, status="red", reason="unspent_urgent", projected_left_pct=81, resets_in_s=9e4),
    }}
    # The chips above the table count this second copy of the same forecasts.
    budget["subscriptions"] = {"providers": [{"provider": "any", "accounts": [
        {"account": name, "unspent_headroom": budget["pools"][pool_id]["unspent_headroom"]}
        for name, pool_id in subscriptions.POOL_IDS.items() if pool_id in budget["pools"]]}]}
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    writer.write_snapshot(key="routing-budget:dispatch:subs", status_code=200, content_type="application/json",
                          body=json.dumps(budget).encode("utf-8"), collected_at=now, stale_after_s=ROUTING_BUDGET_MAX_AGE_S)
    writer.close()
    with _snapshot_client(ctx) as client:
        served = client.get("/api/state/routing-budget?include_subscriptions=true").json()
    pools = served["pools"]
    accounts = {row["account"]: row["unspent_headroom"] for row in served["subscriptions"]["providers"][0]["accounts"]}
    assert accounts == {name: pools[pool_id]["unspent_headroom"] for name, pool_id in subscriptions.POOL_IDS.items()
                        if pool_id in pools}
    assert pools["claude:a"]["unspent_headroom"] == measured
    assert (pools["claude:a"]["runs_out_at"], pools["claude:a"]["pace_reason"]) == (
        "2030-01-02T00:00:00Z", "runs_out_before_reset")
    for name, reason in (("claude:b", "stale"), ("codex:b", "recent_use_unknown"), ("agy:gemini", "reset_passed"),
                         ("agy:gemini:b", "stale")):
        forecast = pools[name]["unspent_headroom"]
        assert (forecast["status"], forecast["reason"], forecast["projected_left_pct"]) == ("unknown", reason, None)
        assert pools[name]["runs_out_at"] is None and pools[name]["pace_reason"] == (
            "too_early_in_window" if reason == "recent_use_unknown" else "stale_reading")


def test_the_subscriptions_route_gives_the_answer_that_the_pages_show(tmp_path: Path, monkeypatch) -> None:
    """Defect class: the web process builds its own answer without the collector's readings, and tells ``no_monitor_reading``
    for accounts whose numbers the page shows; or one account without a reading is hidden behind a fresh heading."""
    from types import SimpleNamespace

    ctx, url = fixture_context(tmp_path), "/api/runtime/subscriptions"
    now = time.time()
    stamp = datetime.fromtimestamp(now - 5, tz=UTC).isoformat()
    accounts = [{"account": "Claude a", "reading": {"status": "fresh", "read_at": stamp, "age_s": 5}, "weekly": {"used_pct": 20.0}},
                {"account": "Claude b", "reading": {"status": "unknown"}, "plan": {"ended": True}}]
    budget = {"subscriptions": {"catalog_models": None, "providers": [{"provider": "claude", "accounts": accounts}]}}
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    monkeypatch.setattr(snapshot_store, "time", SimpleNamespace(time=lambda: now))
    with _snapshot_client(ctx) as client:
        assert (client.get(url).status_code, client.get(url).json()) == (503, {"detail": "routing budget warming"})
        states = []
        for ended in (True, False):
            accounts[1]["plan"]["ended"] = ended
            writer.write_snapshot(key="routing-budget:dispatch:subs", status_code=200, content_type="application/json",
                                  body=json.dumps(budget).encode(), collected_at=now, stale_after_s=ROUTING_BUDGET_MAX_AGE_S)
            alone = client.get(url)
            assert alone.json() == client.get("/api/state/routing-budget?include_subscriptions=true").json()["subscriptions"]
            assert alone.json()["providers"][0]["accounts"][0]["weekly"] == {"used_pct": 20.0}
            states.append((alone.headers["X-Snapshot-State"], alone.headers["X-Snapshot-Source"]))
    writer.close()
    assert states == [("fresh", "store"), ("stale", "store")]


def test_delegate_tasks_slices_from_persisted_500_page(tmp_path: Path) -> None:
    """Defect class: custom limit on /api/delegate/tasks bypassing snapshot store or returning wrong count."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    tasks = [{"task_id": f"task-{i}", "status": "done"} for i in range(10)]
    writer.write_snapshot(
        key="delegate:tasks:all:500",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"total": 10, "tasks": tasks}).encode("utf-8"),
        collected_at=time.time(),
        stale_after_s=120.0,
    )
    writer.close()

    with _snapshot_client(ctx) as client:
        resp = client.get("/api/delegate/tasks?status=all&limit=3")
        assert resp.status_code == 200
        assert resp.headers["X-Snapshot-Source"] == "store"
        body = resp.json()
        assert body["total"] == 10
        assert len(body["tasks"]) == 3
        assert [t["task_id"] for t in body["tasks"]] == ["task-0", "task-1", "task-2"]


@pytest.mark.usefixtures("public_registry")
def test_restart_serves_persisted_snapshot_immediately(tmp_path: Path) -> None:
    """Defect class: restart losing snapshots and blocking or returning 503 on first read."""
    ctx1 = fixture_context(tmp_path)
    now = time.time()
    writer = SnapshotStoreWriter(snapshot_db_path(ctx1))
    writer.write_snapshot(
        key="releases:v1:p1",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"availability": "ok", "releases": [{"version": "0.1.128"}]}).encode("utf-8"),
        collected_at=now - 35.0,
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        visibility_digest=seed_public_proof(writer, now),
        visibility_observed_at=now - 35.0,
    )
    writer.close()

    with _snapshot_client(ctx1) as client1:
        assert client1.get("/api/releases/v1").status_code == 200

    # Simulate a full process restart with a brand-new context and app, no collector running.
    ctx2 = fixture_context(tmp_path)
    with _snapshot_client(ctx2) as client2:
        resp = client2.get("/api/releases/v1")
        assert resp.status_code == 200
        assert resp.headers["X-Snapshot-Source"] == "store"
        assert resp.json()["releases"][0]["version"] == "0.1.128"
        assert float(resp.headers["X-Snapshot-Age-S"]) >= 34.0


def test_fifty_concurrent_readers_while_writer_updates(tmp_path: Path) -> None:
    """Defect class: SQLite WAL contention or lock errors under 50 concurrent readers + active writer."""
    db = tmp_path / "monitor-snapshots" / "snapshots.sqlite3"
    writer = SnapshotStoreWriter(db)
    writer.write_snapshot(
        key="worktrees",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"count": 0, "worktrees": []}).encode("utf-8"),
        collected_at=time.time(),
        stale_after_s=120.0,
    )

    stop = threading.Event()
    write_errors: list[Exception] = []

    def writer_loop() -> None:
        seq = 1
        while not stop.is_set() and seq <= 40:
            try:
                writer.write_snapshot(
                    key="worktrees",
                    status_code=200,
                    content_type="application/json",
                    body=json.dumps({"count": seq, "worktrees": []}).encode("utf-8"),
                    collected_at=time.time(),
                    stale_after_s=120.0,
                )
                seq += 1
            except Exception as exc:
                write_errors.append(exc)
                break

    reader = SnapshotStoreReader(db)
    writer_thread = threading.Thread(target=writer_loop, daemon=True)
    writer_thread.start()

    def one_reader(_idx: int) -> int:
        assert reader.read_snapshot("worktrees") is not None
        rec = reader.read_snapshot("worktrees")
        assert rec is not None
        parsed = json.loads(rec.body)
        assert isinstance(parsed["count"], int)
        return parsed["count"]

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
            futs = [pool.submit(one_reader, i) for i in range(250)]
            results = [f.result(timeout=10.0) for f in futs]
    finally:
        stop.set()
        writer_thread.join(timeout=5.0)
        reader.close()
        writer.close()

    assert not write_errors
    assert len(results) == 250
    assert all(count >= 0 for count in results)


def test_full_disk_preserves_existing_snapshot_and_raises_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: full disk (ENOSPC / sqlite3.OperationalError) corrupting committed snapshots."""
    db = tmp_path / "monitor-snapshots" / "snapshots.sqlite3"
    writer = SnapshotStoreWriter(db)
    writer.write_snapshot(
        key="worktrees",
        status_code=200,
        content_type="application/json",
        body=b'{"count":2,"worktrees":[]}',
        collected_at=time.time(),
        stale_after_s=120.0,
    )

    class _FullDiskConn:
        def execute(self, sql: str, params: Any = ()) -> Any:
            if sql.strip().upper().startswith("INSERT"):
                raise sqlite3.OperationalError("database or disk is full")
            return None

        def close(self) -> None:
            pass

    real_conn = writer._conn
    monkeypatch.setattr(writer, "_conn", _FullDiskConn())
    with pytest.raises(SnapshotStoreWriteError, match="snapshot_write_failed"):
        writer.write_snapshot(
            key="worktrees",
            status_code=200,
            content_type="application/json",
            body=b'{"count":99,"worktrees":[]}',
            collected_at=time.time(),
            stale_after_s=120.0,
        )
    monkeypatch.setattr(writer, "_conn", real_conn)
    writer.close()

    # The previously committed snapshot remains intact and readable.
    reader = SnapshotStoreReader(db)
    try:
        rec = reader.read_snapshot("worktrees")
        assert rec is not None
        assert json.loads(rec.body) == {"count": 2, "worktrees": []}
    finally:
        reader.close()


def test_pushed_reports_sidecar_round_trip(tmp_path: Path) -> None:
    """Defect class: remote host reports lost across server/collector process split."""
    ctx = fixture_context(tmp_path)
    snapshot_store.mark_context_snapshot_mode(ctx, "snapshot")
    now_mono = time.monotonic()
    now_utc = datetime.now(UTC)
    reports: dict[str, StoredReport] = {
        "host-b": StoredReport(
            host_id="host-b",
            document={"host_id": "host-b", "workers": []},
            received_at_mono=now_mono - 5.0,
            expires_at_mono=now_mono + 600.0,
            collected_at=now_utc,
            workers_status="reported",
        ),
        "expired-host": StoredReport(
            host_id="expired-host",
            document={"host_id": "expired-host"},
            received_at_mono=now_mono - 900.0,
            expires_at_mono=now_mono - 10.0,
            collected_at=now_utc - timedelta(minutes=20),
            workers_status="unreported",
        ),
    }
    mirror_pushed_reports(ctx, reports)
    loaded_reports: dict[str, StoredReport] = {}
    load_pushed_reports(ctx, loaded_reports, report_cls=StoredReport)
    assert list(loaded_reports) == ["host-b"]
    assert loaded_reports["host-b"].workers_status == "reported"

    assert len(SNAPSHOT_SPECS_BY_KEY) > 30


def test_snapshot_writer_rejects_malformed_json_payloads(tmp_path: Path) -> None:
    """Defect class: corrupt or non-JSON bytes persisted as application/json into snapshot store."""
    db = tmp_path / "monitor-snapshots" / "snapshots.sqlite3"
    writer = SnapshotStoreWriter(db)
    try:
        with pytest.raises(SnapshotStoreWriteError, match="invalid_snapshot_json"):
            writer.write_snapshot(
                key="worktrees",
                status_code=200,
                content_type="application/json",
                body=b"{not valid json",
                collected_at=time.time(),
                stale_after_s=120.0,
            )
    finally:
        writer.close()


def test_opsec_sanitizer_still_redacts_tampered_snapshot_store_rows(tmp_path: Path) -> None:
    """Defect class: pre-validated snapshot fast path bypassing OPSEC redaction on leaked host paths."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(db)
    for key, payload in (
        ("worktrees", b'{"leaked":"/home/ops/secret/key"}'),
        ("epics:v1", b'{"escaped":"\\u002fhome/ops/secret"}'),
        ("ops:alerts", b'{"encoded":"/api/fixture?path=%2F%68ome%2Ffixture%2Fx&view=1"}'),
    ):
        writer.write_snapshot(
            key=key,
            status_code=200,
            content_type="application/json",
            body=payload,
            collected_at=time.time(),
            stale_after_s=120.0,
        )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        for url in ("/api/worktrees", "/api/epics/v1", "/api/ops/v1/alerts"):
            r = client.get(url)
            assert r.status_code == 200, url
            assert "/home/ops" not in r.text, url
            assert "[redacted-path]" in r.text, url


@pytest.mark.usefixtures("public_registry")
def test_visibility_gated_public_snapshots_and_metrics_fail_closed_on_expiry_and_registry_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: stale or re-privatized public snapshots leaking repository titles or public metrics."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    now = time.time()
    writer = SnapshotStoreWriter(db)
    digest = seed_public_proof(writer, now)
    writer.write_snapshot(
        key="git:pull-requests",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"repositories": [{"key": "machinery", "title": "MARKER-TITLE", "private": False}]}).encode("utf-8"),
        collected_at=now,
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        visibility_digest=digest,
        visibility_observed_at=now,
    )
    writer.write_snapshot(
        key=METRICS_PUBLIC_KEY,
        status_code=200,
        content_type="text/plain; version=0.0.4; charset=utf-8",
        body=b"# HELP lu_fleet_git_test Test.\n# TYPE lu_fleet_git_test gauge\nlu_fleet_git_test 1.0\n",
        collected_at=now,
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        visibility_digest=digest,
        visibility_observed_at=now,
    )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public_client:
        fresh_pr = public_client.get("/api/git/pull-requests")
        assert fresh_pr.status_code == 200
        assert "MARKER-TITLE" in fresh_pr.text
        lower_headers = {k.lower() for k in fresh_pr.headers}
        assert "x-snapshot-visibility-digest" not in lower_headers
        assert "x-snapshot-visibility-observed-at" not in lower_headers
        fresh_metrics = public_client.get("/metrics")
        assert fresh_metrics.status_code == 200
        assert "lu_fleet_git_test 1.0" in fresh_metrics.text

        monkeypatch.setattr(snapshot_store, "compute_registry_visibility_digest", lambda: "different-digest")
        changed_pr = public_client.get("/api/git/pull-requests")
        assert changed_pr.status_code == 503
        assert "MARKER-TITLE" not in changed_pr.text
        assert changed_pr.json()["reason"] == "visibility_unconfirmed"
        changed_metrics = public_client.get("/metrics")
        assert changed_metrics.status_code == 200
        assert "lu_fleet_git_test" not in changed_metrics.text

    monkeypatch.undo()
    # Evidence older than 210 s fails closed even when collected_at itself is brand-new.
    stale_now = time.time()
    writer2 = SnapshotStoreWriter(db)
    writer2.write_snapshot(
        key="git:pull-requests",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"repositories": [{"key": "machinery", "title": "MARKER-TITLE", "private": False}]}).encode("utf-8"),
        collected_at=stale_now,
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        visibility_digest=digest,
        visibility_observed_at=stale_now - (VISIBILITY_FRESHNESS_BOUND_S + 15.0),
    )
    writer2.write_snapshot(
        key=METRICS_PUBLIC_KEY,
        status_code=200,
        content_type="text/plain; version=0.0.4; charset=utf-8",
        body=b"# HELP lu_fleet_git_test Test.\n# TYPE lu_fleet_git_test gauge\nlu_fleet_git_test 1.0\n",
        collected_at=stale_now,
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        visibility_digest=digest,
        visibility_observed_at=stale_now - (VISIBILITY_FRESHNESS_BOUND_S + 15.0),
    )
    writer2.close()

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public_client:
        stale_pr = public_client.get("/api/git/pull-requests")
        assert stale_pr.status_code == 503
        assert "MARKER-TITLE" not in stale_pr.text
        stale_metrics = public_client.get("/metrics")
        assert stale_metrics.status_code == 200
        assert "lu_fleet_git_test" not in stale_metrics.text

    # Missing visibility_observed_at also fails closed.
    writer3 = SnapshotStoreWriter(db)
    writer3.write_snapshot(
        key="git:pull-requests",
        status_code=200,
        content_type="application/json",
        body=json.dumps({"repositories": [{"key": "machinery", "title": "MARKER-TITLE", "private": False}]}).encode("utf-8"),
        collected_at=time.time(),
        stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
        visibility_digest=digest,
    )
    writer3.close()

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public_client:
        missing_ev = public_client.get("/api/git/pull-requests")
        assert missing_ev.status_code == 503
        assert "MARKER-TITLE" not in missing_ev.text


def test_orient_snapshot_session_telemetry_and_stale_aging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: /api/orient snapshot leaking cross-session _telemetry, hiding staleness, or blocking fresh bypass."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")

    # Missing orient snapshot fails closed (503 unavailable), never fresh or empty.
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        missing = client.get("/api/orient?lean=true&session=11111111-1111-1111-1111-111111111111")
        assert missing.status_code == 503
        assert missing.headers.get("X-Snapshot-State") == "unavailable"

    now = time.time()
    orient_doc = {
        "generated_at": datetime.fromtimestamp(now - 10.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "meta": {"git": {"generated_at": "2026-12-16T04:00:00Z", "stale_after_s": 30.0, "source": "git", "cache": "hit"}},
        "git": {"branch": "main", "head": "abcdef123"},
        "_telemetry": {"ctx": 999999, "caller_match": False, "reason": "stale-collector-leak"},
    }
    writer = SnapshotStoreWriter(db)
    for key in ("orient:full", "orient:lean"):
        writer.write_snapshot(
            key=key,
            status_code=200,
            content_type="application/json",
            body=json.dumps(orient_doc).encode("utf-8"),
            collected_at=now - 10.0,
            stale_after_s=SNAPSHOT_SPECS_BY_KEY[key].stale_after_s,
        )
    writer.close()

    monkeypatch.delenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", raising=False)
    monkeypatch.delenv("AGENT_NO_TELEMETRY_FOOTER", raising=False)

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        # Footer disabled: stray collector _telemetry is stripped and age header is fresh.
        plain = client.get("/api/orient?lean=true")
        assert plain.status_code == 200
        assert plain.headers.get("X-Snapshot-Source") == "store"
        assert plain.headers.get("X-Snapshot-State") == "fresh"
        assert "_telemetry" not in plain.json()

        # Footer enabled: session-specific _telemetry is computed per caller without reusing another session's value.
        monkeypatch.setenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", "1")
        monkeypatch.setattr(
            telemetry_response,
            "build_telemetry_payload",
            lambda session_id=None, **_kw: {"session_seen": session_id, "caller_match": session_id is not None},
        )
        r_a = client.get("/api/orient?lean=true&session=aaaa1111-1111-1111-1111-111111111111")
        r_b = client.get("/api/orient", headers={"X-Session-Id": "bbbb2222-2222-2222-2222-222222222222"})
        assert r_a.status_code == 200
        assert r_b.status_code == 200
        assert r_a.json()["_telemetry"] == {"session_seen": "aaaa1111-1111-1111-1111-111111111111", "caller_match": True}
        assert r_b.json()["_telemetry"] == {"session_seen": "bbbb2222-2222-2222-2222-222222222222", "caller_match": True}
        assert r_a.headers.get("ETag") != r_b.headers.get("ETag")

    # Stale orient snapshot marks both headers and per-section meta stale.
    writer2 = SnapshotStoreWriter(db)
    writer2.write_snapshot(
        key="orient:full",
        status_code=200,
        content_type="application/json",
        body=json.dumps(orient_doc).encode("utf-8"),
        collected_at=now - 400.0,
        stale_after_s=SNAPSHOT_SPECS_BY_KEY["orient:full"].stale_after_s,
    )
    writer2.close()
    monkeypatch.delenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", raising=False)
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        stale = client.get("/api/orient")
        assert stale.status_code == 200
        assert stale.headers.get("X-Snapshot-State") == "stale"
        assert stale.json()["meta"]["git"]["stale"] is True

    # Cyrillic lean orient whose UTF-8 wire size fits PACKET_MAX_BYTES (~9.7 KB) but whose ASCII-escaped
    # json.dumps form exceeds PACKET_MAX_BYTES (~25 KB): fails if orient re-serialization uses ensure_ascii=True.
    from lu_machinery.orientation_packet import PACKET_MAX_BYTES, json_bytes

    cyrillic_lean = {
        "generated_at": "2026-12-16T04:00:00Z",
        "git": {"branch": "main", "note": "Україна — " * 500},
        "meta": {"git": {"ok": True, "stale": False}},
    }
    assert len(json_bytes(cyrillic_lean)) <= PACKET_MAX_BYTES
    assert len(json.dumps(cyrillic_lean, separators=(",", ":")).encode("utf-8")) > PACKET_MAX_BYTES
    writer_cyr = SnapshotStoreWriter(db)
    writer_cyr.write_snapshot(
        key="orient:lean",
        status_code=200,
        content_type="application/json",
        body=json_bytes(cyrillic_lean),
        collected_at=now - 5.0,
        stale_after_s=SNAPSHOT_SPECS_BY_KEY["orient:lean"].stale_after_s,
    )
    writer_cyr.close()
    monkeypatch.setenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", "1")
    monkeypatch.setattr(
        telemetry_response,
        "build_telemetry_payload",
        lambda session_id=None, **_kw: {"session_seen": session_id},
    )
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        cyr_resp = client.get("/api/orient?lean=true&session=dddd4444-4444-4444-4444-444444444444")
        assert cyr_resp.status_code == 200
        assert len(cyr_resp.content) <= PACKET_MAX_BYTES
        assert b"\\u04" not in cyr_resp.content
        assert "Україна —".encode() in cyr_resp.content

    # Second-pass capping after _telemetry injection stays within PACKET_MAX_BYTES and preserves prior omitted locators.
    heavy_lean = {
        "generated_at": "2026-12-16T04:00:00Z",
        "git": {"branch": "main", "note": "Україна — " * 800},
        "issues": {"omitted": True, "locator": "GET /api/orient?sections=issues", "bytes": 4096},
        "orientation_bound": {
            "max_bytes": PACKET_MAX_BYTES,
            "complete": False,
            "omitted": {"count": 1, "locators": ["GET /api/orient?sections=issues"]},
        },
        "meta": {"git": {"ok": True, "stale": False}},
    }
    assert len(json_bytes(heavy_lean)) <= PACKET_MAX_BYTES
    writer3 = SnapshotStoreWriter(db)
    writer3.write_snapshot(
        key="orient:lean",
        status_code=200,
        content_type="application/json",
        body=json_bytes(heavy_lean),
        collected_at=now - 5.0,
        stale_after_s=SNAPSHOT_SPECS_BY_KEY["orient:lean"].stale_after_s,
    )
    writer3.close()
    monkeypatch.setattr(
        telemetry_response,
        "build_telemetry_payload",
        lambda session_id=None, **_kw: {"session_seen": session_id, "pad": "x" * 1600},
    )
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        capped = client.get("/api/orient?lean=true&session=cccc3333-3333-3333-3333-333333333333")
        assert capped.status_code == 200
        assert len(capped.content) <= PACKET_MAX_BYTES
        payload = capped.json()
        assert "GET /api/orient?sections=issues" in payload["orientation_bound"]["omitted"]["locators"]
        assert "GET /api/orient?sections=git" in payload["orientation_bound"]["omitted"]["locators"]


@pytest.mark.usefixtures("public_registry")
def test_telemetry_errors_hours_steps_and_outside_fallthrough(tmp_path: Path) -> None:
    """Defect class: /api/telemetry/v1/errors missing page hour steps or mishandling values outside those steps."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    now = time.time()
    writer = SnapshotStoreWriter(db)
    vis_digest = seed_public_proof(writer, now)
    for hours in snapshot_store.TELEMETRY_ERRORS_HOURS:
        suffix = "" if hours == 24 else f":{hours}h"
        for view_suffix in ("", ":monitor"):
            for scope in ("trusted", "public"):
                key = f"telemetry:errors{suffix}{view_suffix}:{scope}"
                spec = SNAPSHOT_SPECS_BY_KEY[key]
                writer.write_snapshot(
                    key=key,
                    status_code=200,
                    content_type="application/json",
                    body=json.dumps({"schema": "telemetry-query.v1", "hours_tag": hours, "view": view_suffix or "raw", "scope": scope}).encode("utf-8"),
                    collected_at=now,
                    stale_after_s=spec.stale_after_s,
                    visibility_digest=vis_digest if spec.visibility_gated else None,
                    visibility_observed_at=now if spec.visibility_gated else None,
                )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        for hours in snapshot_store.TELEMETRY_ERRORS_HOURS:
            for query, expected_view in ((f"hours={hours}", "raw"), (f"hours={hours}&view=monitor", ":monitor")):
                resp = client.get(f"/api/telemetry/v1/errors?{query}")
                assert resp.status_code == 200
                assert resp.headers.get("X-Snapshot-Source") == "store"
                assert resp.headers.get("X-Snapshot-State") == "fresh"
                body = resp.json()
                assert body["hours_tag"] == hours
                assert body["view"] == expected_view
                assert body["scope"] == "trusted"

        # Hours outside the page steps fall through to the live query handler and still return the right answer.
        outside = client.get("/api/telemetry/v1/errors?hours=12")
        assert outside.status_code == 200
        assert outside.headers.get("X-Snapshot-Source") is None
        assert outside.json()["query"] == "errors"

        invalid = client.get("/api/telemetry/v1/errors?hours=0")
        assert invalid.status_code == 422
        assert invalid.headers.get("X-Snapshot-Source") is None

    # Public caller gets the visibility-gated public snapshot for non-24h windows too.
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as pub_client:
        pub6 = pub_client.get("/api/telemetry/v1/errors?hours=6&view=monitor")
        assert pub6.status_code == 200
        assert pub6.headers.get("X-Snapshot-Source") == "store"
        assert pub6.json()["scope"] == "public"
        assert pub6.json()["hours_tag"] == 6


def test_unresolved_public_selector_cannot_sign_a_partial_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-03. Skipping a failed selector minted a usable digest for the remaining repositories."""
    from lu_machinery.orchestration.fleet_repos import FleetRepo, FleetRepoError

    repos = {key: FleetRepo(key, f"org/{key}", key, "public-labs") for key in ("first", "second")}
    monkeypatch.setattr(snapshot_store, "load_fleet_repos", lambda: repos)
    resolve = snapshot_store.resolve_active_fleet_repo

    def broken(key: str, **kwargs: Any) -> Any:
        if key == "second":
            raise FleetRepoError("missing selector")
        return resolve(key, **kwargs)

    monkeypatch.setattr(snapshot_store, "resolve_active_fleet_repo", broken)
    assert compute_registry_visibility_digest() is None


@pytest.mark.parametrize("case", ["old_data", "expired_proof", "expired_view", "changed_digest"])
@pytest.mark.usefixtures("public_registry")
def test_data_age_cannot_expire_visibility_or_renew_a_view(tmp_path: Path, case: str) -> None:
    """Defect class: old data hides milestones or an expired release page outlives its source limit."""
    from fastapi import Request

    now = 1_800_000_000.0
    db = snapshot_db_path(fixture_context(tmp_path))
    writer = SnapshotStoreWriter(db)
    reader = SnapshotStoreReader(db)
    digest = seed_public_proof(writer, now)
    if case == "changed_digest":
        pairs = snapshot_store.registry_public_pairs()
        assert pairs
        writer.publish_visibility(snapshot_store.VisibilityProof(pairs, frozenset(), now))
    try:
        for spec in SNAPSHOT_SPECS_BY_KEY.values():
            if not spec.visibility_gated:
                continue
            writer.write_snapshot(
                key=spec.key, status_code=200, content_type="application/json", body=b'{"marker":"visible"}',
                collected_at=now - (211 if case == "expired_view" else 45),
                observed_at=now - (421 if case == "old_data" else 10), stale_after_s=spec.stale_after_s,
                visibility_digest=digest,
                visibility_observed_at=now - (211 if case == "expired_proof" else 62),
            )
            record = reader.read_snapshot(spec.key)
            assert record is not None
            request = Request({"type": "http", "method": "GET", "path": spec.path, "headers": []})
            response = snapshot_store.build_snapshot_response(request, spec, record, now=now)
            if case == "old_data" and spec.key != "releases:v1:p1":
                assert response.status_code == 200, spec.key
                assert float(response.headers["X-Snapshot-Age-S"]) == 421
                assert response.headers["X-Snapshot-State"] == "stale"
                if spec.aging_kind == "milestones":
                    assert json.loads(bytes(response.body))["stale"] is True
            else:
                assert response.status_code == 503, spec.key
                assert b"visible" not in response.body
                assert json.loads(bytes(response.body))["reason"] == "visibility_unconfirmed"
    finally:
        writer.close()
        reader.close()


@pytest.mark.usefixtures("public_registry")
@pytest.mark.parametrize("pairs", [None, "not-json", "[[1,2]]", "[]"])
def test_digest_only_or_corrupt_pair_set_cannot_authorize_on_demand_reads(tmp_path: Path, pairs: str | None) -> None:
    """An old writer, malformed pairs or a set inconsistent with the digest must never authorize the registry."""
    db = snapshot_db_path(fixture_context(tmp_path))
    writer, reader = SnapshotStoreWriter(db), SnapshotStoreReader(db)
    now = time.time()
    try:
        digest = seed_public_proof(writer, now)
        writer.write_snapshot(
            key="visibility:current", status_code=200, content_type="application/octet-stream",
            body=digest.encode(), collected_at=now, observed_at=now, stale_after_s=VISIBILITY_FRESHNESS_BOUND_S,
            headers={} if pairs is None else {"confirmed-public-pairs": pairs},
        )
        assert reader.current_visibility() is None
    finally:
        reader.close()
        writer.close()


@pytest.mark.usefixtures("public_registry")
def test_revoked_filtered_delegate_result_cannot_escape_after_a_long_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A filtered request must discard both headers and body when the proof changes during the scan."""
    from lu_machinery.api import delegate_router

    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    seed_public_proof(writer, time.time())

    def scan(**_kwargs: Any) -> dict[str, Any]:
        writer.publish_visibility(None)
        return {"total": 1, "tasks": [{"task_id": "revoked-marker"}]}

    monkeypatch.setattr(delegate_router, "list_delegate_tasks", scan)
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    try:
        with TestClient(app, client=("198.51.100.1", 50000)) as public:
            response = public.get("/api/delegate/tasks?status=done")
            assert response.status_code == 503 and response.json()["reason"] == "visibility_unconfirmed"
            assert "revoked-marker" not in response.text
    finally:
        writer.close()


def test_coordinator_detail_snapshot_serves_canonical_aliases_etag_404_and_refuses_public(tmp_path: Path) -> None:
    """Defect class: B-03/B-04 — coordinator detail bypasses snapshot store, drops canonical precedence, or leaks to public."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    details_doc = {
        "schema_version": "coordinator-details.v1",
        "details": {
            "cto": {"schema_version": "coordinator-detail.v1", "coordinator": {"id": "cto", "name": "CTO"}},
            "epic:1": {"schema_version": "coordinator-detail.v1", "coordinator": {"id": "epic:1", "name": "Primary"}},
            "epic:2": {"schema_version": "coordinator-detail.v1", "coordinator": {"id": "epic:2", "name": "CanonicalTwo"}},
            "area:routing": {"schema_version": "coordinator-detail.v1", "coordinator": {"id": "area:routing", "name": "Model, account and server routing"}},
        },
        "aliases": {"epic:10": "epic:1", "epic:2": "epic:1"},
    }
    writer.write_snapshot(
        key="coordinators:details:trusted",
        status_code=200,
        content_type="application/json",
        body=json.dumps(details_doc).encode("utf-8"),
        collected_at=now,
        stale_after_s=150.0,
        headers={"Cache-Control": "no-store"},
    )
    writer.close()

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    with (
        TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as trusted,
        TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public,
    ):
        r1 = trusted.get("/api/session-streams/v1/coordinators/epic:1")
        r_alias = trusted.get("/api/session-streams/v1/coordinators/epic:10")
        r_canon = trusted.get("/api/session-streams/v1/coordinators/epic:2")
        assert r1.status_code == 200 and r1.headers.get("X-Snapshot-Source") == "store"
        assert r_alias.status_code == 200 and r_alias.json() == r1.json()
        assert r_canon.status_code == 200 and r_canon.json()["coordinator"]["name"] == "CanonicalTwo"
        r_area = trusted.get("/api/session-streams/v1/coordinators/area:routing")
        assert r_area.status_code == 200 and r_area.headers.get("X-Snapshot-Source") == "store"
        assert r_area.json()["coordinator"]["id"] == "area:routing"
        assert trusted.get("/api/session-streams/v1/coordinators/area:Bad_Slug").status_code == 400
        assert public.get("/api/session-streams/v1/coordinators/area:routing").status_code == 403
        assert trusted.get("/api/session-streams/v1/coordinators/epic:1", headers={"If-None-Match": r1.headers["ETag"]}).status_code == 304
        assert trusted.get("/api/session-streams/v1/coordinators/epic:9999").status_code == 404
        assert trusted.get("/api/session-streams/v1/coordinators/not-valid").status_code == 400
        assert public.get("/api/session-streams/v1/coordinators/epic:1").status_code == 403
        assert public.get("/api/session-streams/v1/coordinators/not-valid").status_code == 403
        assert public.get("/api/session-streams/v1/coordinators?view=details").status_code == 403


@pytest.mark.usefixtures("public_registry")
@pytest.mark.parametrize(("confirmed", "decision_age", "withdrawn", "shown"), [
    ({"machinery", "kubedojo-labs"}, 5, False, True),
    ({"kubedojo-labs"}, 5, False, False),  # GitHub's latest reading no longer calls it public
    ({"machinery", "kubedojo-labs"}, VISIBILITY_FRESHNESS_BOUND_S + 1, False, False),  # nobody confirmed it since
    ({"machinery", "kubedojo-labs"}, 5, True, False),  # the next reading failed, so the collector took the decision back
    (None, 0, False, False),  # no decision yet
])
def test_a_stored_brief_names_a_task_and_its_project_only_while_the_repository_is_confirmed_public(
    tmp_path: Path, confirmed: set[str] | None, decision_age: float, withdrawn: bool, shown: bool,
) -> None:
    """Defect class: a stored brief shows the title or the project of a task after GitHub's confirmation expired or was
    withdrawn."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    registry = snapshot_store.registry_public_pairs()
    assert registry is not None
    if confirmed is not None:
        pairs = frozenset(pair for pair in registry if pair[0] in confirmed)
        writer.publish_visibility(snapshot_store.VisibilityProof(registry, pairs, now - decision_age))
    if withdrawn:
        writer.publish_visibility(None)
    item = {
        "task_id": "job", "title": "Repair the queue", "title_withheld": False,
        "repository": "machinery", "project": "Machinery",
        "progress": "approved",
        "results": [{"kind": "pull_request", "url": "https://github.com/agentic-machinery/machinery/pull/42", "label": "PR #42"}],
    }
    older_item = {"task_id": "legacy", "title": "Older row", "title_withheld": False, "repository": "machinery", "project": "Machinery"}
    brief = {
        "running": {"total": 1, "items": [item, {"task_id": "untitled", "title": None, "title_withheld": False, "repository": None, "progress": None, "results": []}]},
        "ended": {"items": [item, {**item, "title": None, "progress": None, "results": []}, older_item]},
        "cloud": {"items": [older_item]},
    }
    writer.write_snapshot(
        key="monitor:brief:v1", status_code=200, content_type="application/json", body=json.dumps(brief).encode(),
        collected_at=now, stale_after_s=180.0,
    )
    writer.close()
    with _snapshot_client(ctx) as client:
        response = client.get("/api/monitor/brief/v1")
    assert response.status_code == 200 and response.json()["running"]["total"] == 1
    first, second = response.json()["running"]["items"]
    ended = response.json()["ended"]
    [cloud] = response.json()["cloud"]["items"]
    for row in (first, ended["items"][0]):
        assert (row["title"], row["title_withheld"]) == (("Repair the queue", False) if shown else (None, True))
        assert row["progress"] == ("approved" if shown else None)
        assert row["results"] == (item["results"] if shown else [])
    assert (cloud["title"], cloud["title_withheld"]) == (("Older row", False) if shown else (None, True))
    assert "progress" not in cloud and "results" not in cloud
    for row in (first, *ended["items"], cloud):
        assert (row["repository"], row["project"]) == (("machinery", "Machinery") if shown else (None, None))
    assert ended["items"][1]["title_withheld"] is False
    assert second["title_withheld"] is False


def test_withhold_unconfirmed_titles_always_strips_private_rows_even_if_repo_later_confirms() -> None:
    """Defect class (F4): a stored brief row collected with private=True leaks its title, progress, or results if
    public confirmation later arrives for that repository key."""
    brief = {
        "running": {
            "items": [
                {
                    "task_id": "infra-job", "title": "Rotate infra keys", "title_withheld": False,
                    "repository": "infra-private", "project": "Private infrastructure", "private": True,
                    "progress": "working", "results": [{"kind": "page", "url": "/pages?page=a1/lesson-01", "label": "a1/lesson-01"}],
                },
                {
                    "task_id": "other-private", "title": "Other secret work", "title_withheld": False,
                    "repository": "other-private", "project": "Private repository", "private": True,
                    "progress": "working", "results": [],
                },
            ],
        },
    }
    assert snapshot_store._withhold_unconfirmed_titles(brief, frozenset({("infra-private", "org/infra")})) is True
    infra, other = brief["running"]["items"]
    assert (infra["title"], infra["progress"], infra["results"]) == (None, None, [])
    assert (other["title"], other["progress"], other["results"], other["repository"]) == (None, None, [], None)


@pytest.mark.usefixtures("public_registry")
def test_withhold_unconfirmed_titles_strips_private_rows_and_redacts_alert_repos_together() -> None:
    """Defect class (#3973): merging #4176 and #4180 in _withhold_unconfirmed_titles drops either private-row
    title/progress/results stripping or alert-repository redaction (or short-circuits one when the other changes)."""
    registry = snapshot_store.registry_public_pairs()
    assert registry is not None
    confirmed = frozenset(pair for pair in registry if pair[0] == "kubedojo-labs") | {("infra-private", "org/infra")}

    combined = {
        "running": {
            "items": [{
                "task_id": "infra-job", "title": "Rotate infra keys", "title_withheld": False,
                "repository": "infra-private", "project": "Private infrastructure", "private": True,
                "progress": "working", "results": [{"kind": "page", "url": "/pages?page=a1/lesson-01", "label": "a1/lesson-01"}],
            }],
        },
        "machinery": {
            "alerts": {
                "items": [{
                    "alertname": "SecurityAlertsOpen", "severity": "warning",
                    "subjects": ["machinery", "labs"],
                }],
            },
        },
    }
    assert snapshot_store._withhold_unconfirmed_titles(combined, confirmed) is True
    row = combined["running"]["items"][0]
    assert (row["title"], row["progress"], row["results"]) == (None, None, [])
    assert combined["machinery"]["alerts"]["items"][0]["subjects"] == [
        "a repository (visibility not confirmed yet)", "labs",
    ]

    alerts_only = {
        "running": {
            "items": [{
                "task_id": "pub-job", "title": "Public work", "title_withheld": False,
                "repository": "kubedojo-labs", "project": "Labs", "private": False,
            }],
        },
        "machinery": {
            "alerts": {
                "items": [{
                    "alertname": "SecurityAlertsOpen", "severity": "warning",
                    "subjects": ["machinery"],
                }],
            },
        },
    }
    assert snapshot_store._withhold_unconfirmed_titles(alerts_only, confirmed) is True
    assert alerts_only["running"]["items"][0]["title"] == "Public work"
    assert alerts_only["machinery"]["alerts"]["items"][0]["subjects"] == [
        "a repository (visibility not confirmed yet)",
    ]


@pytest.mark.usefixtures("public_registry")
def test_withhold_unconfirmed_titles_drops_unconfirmed_new_since_yesterday_journal_rows() -> None:
    """Defect class (#3973 journal-visibility-recheck): serving a stored monitor:brief:v1 snapshot keeps
    new_since_yesterday journal rows after their repository or linked GitHub repo loses public confirmation."""
    confirmed = frozenset({("public", "learn-ukrainian/learn-ukrainian.github.io")})
    brief = {
        "new_since_yesterday": {
            "total": 4, "pages_total": 1, "journal_total": 3,
            "items": [
                {"kind": "page", "title": "Lesson 1", "url": "https://learn-ukrainian.github.io/a1/lesson-01/"},
                {"kind": "journal", "repository": "public", "project": "Learn Ukrainian", "title": "Confirmed PR",
                 "url": "https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/10"},
                {"kind": "journal", "repository": "machinery", "project": "Machinery", "title": "No longer confirmed",
                 "url": "https://github.com/agentic-machinery/machinery/pull/4185"},
                {"kind": "journal", "repository": None, "project": "Fleet", "title": "Fleet link to unconfirmed repo",
                 "url": "https://github.com/org/now-private/pull/7"},
            ],
        },
    }
    assert snapshot_store._withhold_unconfirmed_titles(brief, confirmed) is True
    nsy = brief["new_since_yesterday"]
    assert [row["title"] for row in nsy["items"]] == ["Lesson 1", "Confirmed PR"]
    assert nsy["journal_total"] == 1
    assert nsy["total"] == 2
    # Empty confirmation (e.g. expired visibility) removes even the previously confirmed journal row.
    assert snapshot_store._withhold_unconfirmed_titles(brief, frozenset()) is True
    assert [row["title"] for row in nsy["items"]] == ["Lesson 1"]
    assert nsy["journal_total"] == 0
    assert nsy["total"] == 1
    # Truncated total (> visible items) becomes None rather than overcounting hidden items.
    truncated = {
        "new_since_yesterday": {
            "total": 28, "pages_total": 20, "journal_total": 8,
            "items": [{"kind": "journal", "repository": "machinery", "title": "Lost", "url": "https://github.com/agentic-machinery/machinery/pull/1"}],
        },
    }
    assert snapshot_store._withhold_unconfirmed_titles(truncated, confirmed) is True
    assert truncated["new_since_yesterday"]["items"] == []
    assert truncated["new_since_yesterday"]["total"] is None
    assert truncated["new_since_yesterday"]["journal_total"] is None


@pytest.mark.usefixtures("public_registry")
def test_withhold_unconfirmed_titles_drops_unconfirmed_blocked_prs_and_non_public_private_areas() -> None:
    """Defect class (#3973 stored-home-repairs-visibility + private-work areas): serving a stored
    monitor:brief:v1 snapshot leaks PR details from blocked.items / legacy blocked.home_repairs after
    repository confirmation lapses, or preserves non-allowlisted area text on a private running row."""
    confirmed = frozenset({("public", "learn-ukrainian/learn-ukrainian.github.io")})
    brief = {
        "running": {
            "items": [
                {"task_id": "p1", "private": True, "title": "Secret order", "area": "Servers and security", "repository": None, "project": None},
                {"task_id": "p2", "private": True, "title": None, "area": "Leaked Private Project", "repository": None, "project": None},
            ],
        },
        "blocked": {
            "items": [
                {"kind": "pull_request", "repository": "public", "title": "Public PR", "url": "https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/1"},
                {"kind": "pull_request", "repository": "machinery", "title": "Unconfirmed PR", "url": "https://github.com/agentic-machinery/machinery/pull/4185"},
            ],
            "home_repairs": [
                {"kind": "pull_request", "repository": "machinery", "title": "Legacy home_repairs leak", "url": "https://github.com/agentic-machinery/machinery/pull/999"},
            ],
        },
    }
    assert snapshot_store._withhold_unconfirmed_titles(brief, confirmed) is True
    assert brief["running"]["items"][0]["title"] is None
    assert brief["running"]["items"][0]["area"] == "Servers and security"
    assert brief["running"]["items"][1]["area"] is None
    assert [r["title"] for r in brief["blocked"]["items"]] == ["Public PR"]
    assert brief["blocked"]["home_repairs"] == []


@pytest.mark.usefixtures("public_registry")
@pytest.mark.parametrize(("confirmed", "decision_age", "withdrawn", "shown"), [
    ({"machinery", "kubedojo-labs"}, 5, False, True),
    ({"kubedojo-labs"}, 5, False, False),  # GitHub's latest reading no longer calls it public
    ({"machinery", "kubedojo-labs"}, VISIBILITY_FRESHNESS_BOUND_S + 1, False, False),  # confirmation expired
    ({"machinery", "kubedojo-labs"}, 5, True, False),  # collector withdrew the decision
    (None, 0, False, False),  # no decision yet
])
def test_a_stored_alerts_snapshot_names_a_repository_only_while_confirmed_public(
    tmp_path: Path, confirmed: set[str] | None, decision_age: float, withdrawn: bool, shown: bool,
) -> None:
    """Defect class (F1): a stored ops:alerts snapshot keeps naming a repository after visibility is revoked or expired."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    registry = snapshot_store.registry_public_pairs()
    assert registry is not None
    full_pairs = frozenset(pair for pair in registry if pair[0] in {"machinery", "kubedojo-labs"})
    alerts_payload = {
        "status": "ok",
        "reason_code": None,
        "observed_at": "2030-01-08T00:00:00Z",
        "heartbeat": True,
        "stale_after_s": 60,
        "alerts": [
            {
                "alertname": "SecurityAlertsOpen", "severity": "warning", "title": "Security alerts are open",
                "meaning": "GitHub reported an open security alert.", "next_step": "Open the security tab.",
                "subject": "machinery", "owner": "Servers and security", "starts_at": "2030-01-08T00:00:00Z",
            },
            {
                "alertname": "TempRootBytesHigh", "severity": "warning", "title": "Temporary storage use is high",
                "meaning": "Temporary storage is above the warning threshold.", "next_step": "Inspect temporary storage.",
                "subject": "server-1", "owner": "Technical debt and hygiene", "starts_at": "2030-01-08T00:00:00Z",
            },
        ],
    }
    writer.write_snapshot(
        key="ops:alerts", status_code=200, content_type="application/json", body=json.dumps(alerts_payload).encode(),
        collected_at=now, stale_after_s=60.0,
    )
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    try:
        with TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public:
            before_etag = ""
            if confirmed is not None:
                writer.publish_visibility(snapshot_store.VisibilityProof(registry, full_pairs, now - 2))
                before = public.get("/api/ops/v1/alerts")
                assert before.status_code == 200 and before.json()["alerts"][0]["subject"] == "machinery"
                before_etag = before.headers["ETag"]
                pairs = frozenset(pair for pair in registry if pair[0] in confirmed)
                writer.publish_visibility(snapshot_store.VisibilityProof(registry, pairs, now - decision_age))
            if withdrawn:
                writer.publish_visibility(None)

            headers = {"If-None-Match": before_etag} if before_etag else {}
            after = public.get("/api/ops/v1/alerts", headers=headers)
            if shown:
                assert after.status_code == 304
                fresh = public.get("/api/ops/v1/alerts")
                assert fresh.status_code == 200 and fresh.json()["alerts"][0]["subject"] == "machinery"
            else:
                assert after.status_code == 200
                rows = after.json()["alerts"]
                assert rows[0]["subject"] == "a repository (visibility not confirmed yet)"
                assert rows[1]["subject"] == "server-1"
                assert "machinery" not in after.text
                assert "private" not in after.text.lower()
                if before_etag:
                    assert after.headers["ETag"] != before_etag
    finally:
        writer.close()


@pytest.mark.usefixtures("public_registry")
@pytest.mark.parametrize(("confirmed", "decision_age", "withdrawn", "shown"), [
    ({"machinery", "kubedojo-labs"}, 5, False, True),
    ({"kubedojo-labs"}, 5, False, False),  # GitHub's latest reading no longer calls it public
    ({"machinery", "kubedojo-labs"}, VISIBILITY_FRESHNESS_BOUND_S + 1, False, False),  # confirmation expired
    ({"machinery", "kubedojo-labs"}, 5, True, False),  # collector withdrew the decision
    (None, 0, False, False),  # no decision yet
])
def test_a_stored_brief_names_alert_repositories_only_while_confirmed_public(
    tmp_path: Path, confirmed: set[str] | None, decision_age: float, withdrawn: bool, shown: bool,
) -> None:
    """Defect class (PR #4180 F1): a stored monitor:brief:v1 snapshot keeps naming a repository in
    machinery.alerts.items[].subjects after GitHub visibility confirmation is revoked, expired, or withdrawn."""
    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    now = time.time()
    registry = snapshot_store.registry_public_pairs()
    assert registry is not None
    full_pairs = frozenset(pair for pair in registry if pair[0] in {"machinery", "kubedojo-labs"})
    brief = {
        "running": {"total": 1, "items": [
            {"task_id": "job", "title": "Repair the queue", "title_withheld": False,
             "repository": "machinery", "project": "Machinery"},
        ]},
        "machinery": {
            "alerts": {
                "state": "fresh",
                "firing": 2,
                "critical": 0,
                "heartbeat": True,
                "items": [
                    {
                        "alertname": "SecurityAlertsOpen", "severity": "warning",
                        "title": "Known weak points in parts we use",
                        "subjects": ["machinery", "labs"], "count": 2, "since": "2030-01-08T00:00:00Z",
                    },
                    {
                        "alertname": "TempRootBytesHigh", "severity": "warning",
                        "title": "Temporary server files use too much space",
                        "subjects": ["server-1"], "count": 1, "since": "2030-01-08T00:00:00Z",
                    },
                ],
            },
        },
    }
    writer.write_snapshot(
        key="monitor:brief:v1", status_code=200, content_type="application/json", body=json.dumps(brief).encode(),
        collected_at=now, stale_after_s=180.0,
    )
    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
    try:
        with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as local:
            before_etag = ""
            if confirmed is not None:
                writer.publish_visibility(snapshot_store.VisibilityProof(registry, full_pairs, now - 2))
                before = local.get("/api/monitor/brief/v1")
                assert before.status_code == 200
                assert before.json()["machinery"]["alerts"]["items"][0]["subjects"] == ["machinery", "labs"]
                before_etag = before.headers["ETag"]
                pairs = frozenset(pair for pair in registry if pair[0] in confirmed)
                writer.publish_visibility(snapshot_store.VisibilityProof(registry, pairs, now - decision_age))
            if withdrawn:
                writer.publish_visibility(None)

            headers = {"If-None-Match": before_etag} if before_etag else {}
            after = local.get("/api/monitor/brief/v1", headers=headers)
            if shown:
                assert after.status_code == 304
                fresh = local.get("/api/monitor/brief/v1")
                assert fresh.json()["machinery"]["alerts"]["items"][0]["subjects"] == ["machinery", "labs"]
            else:
                assert after.status_code == 200
                body = after.json()
                items = body["machinery"]["alerts"]["items"]
                expected_sec = (
                    ["a repository (visibility not confirmed yet)", "labs"]
                    if confirmed == {"kubedojo-labs"} and not withdrawn and decision_age < VISIBILITY_FRESHNESS_BOUND_S
                    else ["a repository (visibility not confirmed yet)"]
                )
                assert items[0]["subjects"] == expected_sec
                assert items[1]["subjects"] == ["server-1"]
                assert "machinery" not in json.dumps(items)
                assert "machinery" not in json.dumps(body["running"])
                assert "private" not in after.text.lower()
                if before_etag:
                    assert after.headers["ETag"] != before_etag
    finally:
        writer.close()


# Invented values: every setting of monitor_schedule.yaml outside the snapshot rows and lesson_report.
_INVENTED_SCHEDULE: dict[str, dict[str, Any]] = {
    "visibility": {"stale_after_s": 201, "future_skew_s": 3},
    "routing_budget": {"stale_after_s": 911},
    "milestones": {"stale_after_s": 433, "pending_retry_after_s": 17},
    "issues": {
        "refresh_s": 311, "stale_after_s": 443, "timeout_s": 23, "max_open": 1777, "parallel_reads": 5,
        "core_sends_per_hour": 477, "search_sends_per_hour": 113, "title_searches_per_run": 9,
        "title_memo_s": 1801, "title_memo_max": 499,
    },
    "meters": {"refresh_s": 37, "stale_after_s": 1753, "timeout_s": 7, "max_bytes": 99991, "history_hours": 3},
    "workers": {"stale_after_s": 13},
    "metrics": {"interval_s": 47, "stale_after_s": 191, "timeout_s": 43},
    "host_load": {"interval_s": 31, "timeout_s": 11},
    "repo_leftovers": {"timeout_s": 41},
    "store": {"read_busy_timeout_ms": 53, "write_busy_timeout_ms": 1999, "empty_retry_after_s": 19},
    "collector": {
        "concurrency": 4, "heartbeat_interval_s": 12, "heartbeat_stale_after_s": 173, "child_poll_s": 6,
        "restart_backoff_s": [3, 8], "malloc_arena_max": 5, "core_sends_per_hour": 587,
        "event_batch_timeout_s": 61, "model_batch_timeout_s": 103,
    },
}
_OBSERVE_SCHEDULE = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from lu_machinery.api import planning, snapshot_collector as collector, snapshot_store as store
from lu_machinery.api.monitor_context import fixture_context

seen = {}
class Stop(Exception): pass
def pool(max_workers):
    seen["parallel_reads"] = max_workers
    raise Stop
planning.ThreadPoolExecutor, planning.load_fleet_repos = pool, dict
try:
    planning.collect_issues()
except Stop:
    pass
def connection(host, port, timeout):
    seen["meter_timeout_s"] = timeout
    def read(size):
        seen["meter_max_bytes"] = size - 1
        return b""
    return SimpleNamespace(request=lambda *a: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=read))
planning.http.client.HTTPConnection = connection
planning._prometheus()
collector.subprocess.Popen = lambda cmd, stdin, env: seen.update(arenas=int(env["MALLOC_ARENA_MAX"]))

ctx = fixture_context(Path(sys.argv[1]))
job = collector.SnapshotCollector(ctx)
child = collector.CollectorSubprocess(ctx)
child._spawn()
writing, reading = (conn.execute("PRAGMA busy_timeout").fetchone()[0]
                    for conn in (job.writer._ensure_open(), child._reader._connection()))
specs = store.SNAPSHOT_SPECS_BY_KEY
pending = job._render_cache_only_milestones(specs["milestones:default"])[1]
retry = {key.lower(): value for key, value in pending.items()}["retry-after"]
alerts = specs["ops:alerts"]
print(json.dumps({
    "visibility": {"stale_after_s": specs["git:pull-requests"].stale_after_s,
                   "future_skew_s": next(n for n in range(9) if not store.visibility_epoch_is_current(1001.0 + n, 1000.0))},
    "routing_budget": {"stale_after_s": specs["state:pace:v1"].stale_after_s},
    "milestones": {"stale_after_s": specs["milestones:monitor"].stale_after_s, "pending_retry_after_s": int(retry)},
    "issues": {
        "refresh_s": planning.ISSUE_REFRESH_S, "stale_after_s": planning.ISSUE_STALE_S,
        "timeout_s": planning.FORGE_TIMEOUT_S, "max_open": planning.ISSUE_LIMIT,
        "parallel_reads": seen["parallel_reads"], "core_sends_per_hour": planning._CORE_BUDGET.per_hour,
        "search_sends_per_hour": planning._SEARCH_BUDGET.per_hour,
        "title_searches_per_run": planning.MAX_TITLE_SEARCHES_PER_RUN,
        "title_memo_s": planning.TITLE_MEMO_S, "title_memo_max": planning.TITLE_MEMO_MAX,
    },
    "meters": {
        "refresh_s": planning.METER_REFRESH_S, "stale_after_s": planning.METER_STALE_S,
        "timeout_s": seen["meter_timeout_s"], "max_bytes": seen["meter_max_bytes"],
        "history_hours": int(planning._meter_query().split(" offset ")[1].split("h")[0]),
    },
    "workers": {"stale_after_s": planning.WORKER_STALE_S},
    "metrics": {"interval_s": collector._METRICS_INTERVAL_S, "stale_after_s": collector.METRICS_SNAPSHOT_STALE_AFTER_S,
                "timeout_s": job._metrics_timeout_s},
    "host_load": {"interval_s": collector._HOST_LOAD_INTERVAL_S, "timeout_s": collector._HOST_LOAD_TIMEOUT_S},
    "repo_leftovers": {"timeout_s": collector._REPO_LEFTOVERS_TIMEOUT_S},
    "store": {"read_busy_timeout_ms": reading, "write_busy_timeout_ms": writing,
              "empty_retry_after_s": int(store.build_warming_response(alerts).headers["Retry-After"])},
    "collector": {
        "concurrency": job.concurrency, "heartbeat_interval_s": job._heartbeat_interval_s,
        "heartbeat_stale_after_s": child._stale_heartbeat_s, "child_poll_s": child._poll_interval_s,
        "restart_backoff_s": list(collector._EMBEDDED_BACKOFF_S), "malloc_arena_max": seen["arenas"],
        "core_sends_per_hour": collector.DEFAULT_SNAPSHOT_COLLECTOR_CORE_BUDGET_PER_HOUR,
        "event_batch_timeout_s": collector._EVENT_BATCH_SECONDS, "model_batch_timeout_s": collector._MODEL_BATCH_SECONDS,
    },
    "ops:alerts": [alerts.interval_s, alerts.stale_after_s, alerts.timeout_s],
}))
"""


def test_schedule_override_reaches_collector_store_and_planning(tmp_path: Path) -> None:
    """Defect class: a Monitor timing or limit stays in code, so changing monitor_schedule.yaml has no effect.

    The Monitor reads the schedule at import, so a new process observes the override.
    """
    override = tmp_path / "overrides"
    override.mkdir(mode=0o755)
    path = override / "monitor_schedule.yaml"
    row = {"interval_s": 71, "stale_after_s": 157, "timeout_s": 29}
    path.write_text(json.dumps({**_INVENTED_SCHEDULE, "snapshots": {"ops:alerts": row}}), encoding="utf-8")
    path.chmod(0o644)
    packaged = {name: section for name, section in load_config_data("monitor_schedule.yaml").items() if name in _INVENTED_SCHEDULE}
    assert {name: section.keys() for name, section in packaged.items()} == {
        name: section.keys() for name, section in _INVENTED_SCHEDULE.items()}
    env = {name: value for name, value in os.environ.items() if not name.startswith("LU_SNAPSHOT_COLLECTOR_")}
    result = subprocess.run(
        [sys.executable, "-c", _OBSERVE_SCHEDULE, str(tmp_path / "ctx")], env={**env, "LU_CONFIG_DIR": str(override)},
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == {**_INVENTED_SCHEDULE, "ops:alerts": list(row.values())}


def test_every_schedule_row_belongs_to_a_snapshot() -> None:
    """Defect class: a removed snapshot leaves its row behind, and an operator then edits a value nothing reads."""
    assert load_config_data("monitor_schedule.yaml")["snapshots"].keys() == SNAPSHOT_SPECS_BY_KEY.keys()


def _write_pages(writer: SnapshotStoreWriter, *slugs: str) -> bytes:
    body = json.dumps({
        "availability": "ok",
        "prompts": {"p": "local text"},
        "pages": {
            f"bio/{slug}": {
                "kind": "bio", "slug": slug, "title": slug, "missing_steps": ["proof"],
                "steps": [{"id": "proof", "prompt": {"sha256": "p", "readable": True}}],
            }
            for slug in slugs
        },
    }).encode()
    writer.write_snapshot(
        key="state:pages:v1", status_code=200, content_type="application/json",
        body=body, collected_at=100, stale_after_s=30,
    )
    return body


def test_page_click_list_and_attention_never_read_full_body_or_expose_local_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lu_machinery.api import seat_view

    ctx = fixture_context(tmp_path)
    writer = SnapshotStoreWriter(snapshot_db_path(ctx))
    _write_pages(writer, "first", "second")
    writer.close()
    reader = snapshot_store.get_snapshot_reader(ctx)
    reads: list[str] = []
    original = reader._connection

    def track_body(action: int, table: str, column: str, *_: Any) -> int:
        if action == sqlite3.SQLITE_READ and column == "body":
            reads.append(table)
        return sqlite3.SQLITE_OK

    def counted() -> sqlite3.Connection | None:
        conn = original()
        if conn:
            conn.set_authorizer(track_body)
        return conn

    monkeypatch.setattr(reader, "_connection", counted)
    with _snapshot_client(ctx) as client:
        detail = "/api/state/page/v1/bio/first"
        listing = "/api/state/pages/v1"
        for path in (detail, listing):
            assert client.get(path, headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 403
        assert not reads
        response = client.get(detail)
        assert response.json()["page"]["steps"][0]["prompt"]["text"] == "local text"
        assert response.json()["stale"]
        assert response.headers["etag"] == snapshot_store.compute_etag(response.content)
        assert client.get(listing).json()["total_pages"] == 2
        section = seat_view._pages_section(ctx, datetime.fromtimestamp(101, UTC))
        assert section["by_kind"] == {"bio": 2}
        assert set(reads) == {"page_views"}


def test_page_replacement_does_not_leave_removed_details_or_commit_partial_views(tmp_path: Path) -> None:
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(db)
    original = _write_pages(writer, "first", "removed")
    with sqlite3.connect(db) as sql:
        sql.execute("""
            CREATE TRIGGER interrupt_views BEFORE INSERT ON page_views
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END
        """)
        with pytest.raises(SnapshotStoreWriteError):
            _write_pages(writer, "new")
        assert sql.execute("SELECT body FROM snapshots WHERE key='state:pages:v1'").fetchone()[0] == original
        assert sql.execute("SELECT count(*) FROM page_views WHERE name='bio/removed'").fetchone()[0]
        sql.execute("DROP TRIGGER interrupt_views")
        _write_pages(writer, "new")
        assert not sql.execute("SELECT name FROM page_views WHERE name='bio/removed'").fetchone()
    writer.close()


def test_page_reader_falls_back_on_wrong_generation_missing_view_and_pre_upgrade_store(tmp_path: Path) -> None:
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    writer = SnapshotStoreWriter(db)
    body = _write_pages(writer, "current")
    writer.close()
    with _snapshot_client(ctx) as client, sqlite3.connect(db) as sql:
        path = "/api/state/page/v1/bio/current"
        # A previous generation can be intact and self-consistent after an older writer takes over.
        replacement = body.replace(b"local text", b"new text")
        sql.execute("UPDATE snapshots SET body=?, etag=?", (replacement, snapshot_store.compute_etag(replacement)))
        sql.commit()
        assert client.get(path).json()["page"]["steps"][0]["prompt"]["text"] == "new text"
        for statement in ("DELETE FROM page_views", "DROP TABLE page_views"):
            sql.execute(statement)
            sql.commit()
            assert client.get(path).json()["page"]["slug"] == "current"
            assert client.get("/api/state/pages/v1").json()["total_pages"] == 1


def test_stored_statistics_age_between_collections_even_with_no_hint_reader(tmp_path):
    """Elapsed store time must reach the JSON age and both age alerts, even if nobody drains the FIFO."""
    ctx = fixture_context(tmp_path)
    db = snapshot_db_path(ctx)
    old = time.time() - 150
    writer = SnapshotStoreWriter(db)
    writer.write_snapshot(key="model-stats:7d:page", status_code=200, content_type="application/json",
                          body=b'{"age_seconds":0,"status":"ok"}', collected_at=old, stale_after_s=900)
    gauges = ("lu_token_data_age_seconds", "lu_model_stats_snapshot_age_seconds")
    writer.write_snapshot(key=snapshot_store.METRICS_LOCAL_KEY, status_code=200, content_type="text/plain",
                          body="".join(f"{name} 300.0\n" for name in gauges).encode(),
                          collected_at=old, stale_after_s=180)
    writer.close()
    os.mkfifo(snapshot_store.demand_path(db))
    with _snapshot_client(ctx) as client:
        response = client.get("/api/fleet/model-stats?view=page")
        assert response.status_code == 200 and response.json()["age_seconds"] >= 150
        for gauge in gauges:
            text = client.get("/metrics", params={"name[]": gauge}).text
            assert float(text.split(f"{gauge} ")[1].splitlines()[0]) >= 450
