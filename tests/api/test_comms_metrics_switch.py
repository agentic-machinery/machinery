"""#7486: /api/comms/v1 metric-family routes follow the plane/storage switch."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api.monitor_context import fixture_context

_ROUTES = ("/api/comms/v1/metrics", "/api/comms/v1/dead-letters")


def _client(tmp_path: Path) -> TestClient:
    return TestClient(api_main.create_app(fixture_context(tmp_path)))


def test_authority_mode_reads_plane_not_legacy_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class (F12): missing authority store or collector error omits owned coverage metadata on metrics/detail."""
    from lu_machinery.api import comms_router, state_helpers

    initial_plane = tmp_path / "initial-plane"
    initial_plane.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(initial_plane))
    state_helpers.cache_invalidate()
    client = _client(tmp_path)
    for route in _ROUTES:
        payload = client.get(route).json()
        assert payload["source"] == "authority", route
        # Fixture has no plane db — fail-open db_missing with owned coverage, never legacy data.
        assert payload.get("db_missing") is True, route
        assert payload["store"]["kind"] == "comms-plane", route
        assert payload["coverage"]["complete"] is False, route
        assert payload["coverage"]["reason"] in {"db_missing", "plane_root_unavailable"}, route
        assert payload["coverage"]["owner"] == "fleet-comms", route

    # Explicit empty plane root hits db_missing with owned coverage.
    empty_plane = tmp_path / "empty-plane"
    empty_plane.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(empty_plane))
    state_helpers.cache_invalidate()
    missing_metrics = client.get("/api/comms/v1/metrics").json()
    assert missing_metrics.get("db_missing") is True
    assert missing_metrics["coverage"] == {
        "complete": False,
        "reason": "db_missing",
        "owner": "fleet-comms",
        "detail_route": "/api/comms/v1/dead-letters",
    }

    # Collector error branch must also emit typed, owned coverage alongside db_error.
    db_file = tmp_path / "plane" / "comms.sqlite3"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(db_file.parent))
    monkeypatch.setattr(
        comms_router,
        "collect_efficiency_metrics_authority",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("boom")),
    )
    state_helpers.cache_invalidate()
    err_payload = client.get("/api/comms/v1/metrics").json()
    assert err_payload["db_error"] == "collector_unavailable"
    assert err_payload["store"]["reachable"] is False
    assert err_payload["coverage"] == {
        "complete": False,
        "reason": "collector_unavailable",
        "owner": "fleet-comms",
        "detail_route": "/api/comms/v1/dead-letters",
    }


def test_exporter_refresh_never_blocks_scrape_or_exports_expired_counts(monkeypatch, tmp_path):
    """A slow/failed refresh must not pin a scrape or label old counts as healthy."""
    import threading
    from datetime import UTC, datetime

    from prometheus_client import CollectorRegistry, generate_latest

    from lu_machinery.api import comms_router as comms
    from lu_machinery.api import state_helpers as cache
    from lu_machinery.api.comms_prometheus import CommsCollector

    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    now = [0.0]
    monkeypatch.setattr(cache, "_ttl_clock", lambda: now[0])
    ctx = fixture_context(tmp_path)
    key = comms._metrics_cache_key(ctx)
    cache.cache_invalidate(key)
    entered, release = threading.Event(), threading.Event()
    count = [7]
    calls = []

    def compute(context, include_agent_success):
        calls.append(context)
        assert threading.current_thread() is not threading.main_thread()
        entered.set()
        assert release.wait(5)
        return datetime.now(UTC).isoformat(), {
            "source": "authority", "store": {"reachable": True},
            "failure_windows": {
                window: {metric: {"total": count[0], "by_recipient": {"codex": count[0]}}
                         for metric in comms._FAILURE_METRICS}
                for window in ("24h", "7d")
            },
        }

    monkeypatch.setattr(comms, "_collect_panel_metrics", compute)
    registry = CollectorRegistry()
    registry.register(CommsCollector(ctx))

    def scrape():
        return generate_latest(registry).decode()

    def finish():
        release.set()
        # Join the shared flight; this must never initiate another collection.
        return cache.cache_get_or_compute(key, comms.COMMS_METRICS_TTL_S,
                                          lambda: pytest.fail("duplicate collection"))

    try:
        cold = scrape()
        assert entered.wait(5)
        assert "lu_fleet_comms_collection_success 0.0" in cold
        assert "lu_fleet_comms_failed_jobs_recent{" not in cold
        assert "lu_fleet_comms_collection_success 0.0" in scrape()
        assert len(calls) == 1
        finish()
        assert 'lu_fleet_comms_failed_jobs_recent{window="24h"} 7.0' in scrape()

        now[0] = 31
        entered.clear()
        release.clear()
        stale = scrape()
        assert entered.wait(5)
        assert 'lu_fleet_comms_failed_jobs_recent{window="24h"} 7.0' in stale
        assert "lu_fleet_comms_snapshot_age_seconds 31.0" in stale
        count[0] = 9
        finish()
        assert 'lu_fleet_comms_failed_jobs_recent{window="24h"} 9.0' in scrape()

        now[0] = 152
        release.clear()
        expired = scrape()
        assert "lu_fleet_comms_collection_success 0.0" in expired
        assert "lu_fleet_comms_failed_jobs_recent{" not in expired
    finally:
        release.set()
        finish()
        cache.cache_invalidate(key)


def test_exporter_snapshot_isolates_contexts_and_plane_switch(monkeypatch, tmp_path):
    """A cached authority reading must not bleed into another root or plane."""
    from lu_machinery.api import comms_router as comms
    from lu_machinery.api import state_helpers as cache

    first = fixture_context(tmp_path / "first")
    second = fixture_context(tmp_path / "second")
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "initial-plane"))
    key = comms._metrics_cache_key(first)
    try:
        cache.cache_set(key, ("2026-11-17T00:00:00Z", {"source": "authority"}))
        assert comms.cached_panel_metrics(first)[0] == {"source": "authority"}
        assert comms.cached_panel_metrics(second) is None
        monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "new-plane"))
        assert comms.cached_panel_metrics(first) is None
        monkeypatch.delenv("FLEET_COMMS_ROOT")
        cache.cache_invalidate(key)
        assert comms.cached_panel_metrics(first) is None
    finally:
        cache.cache_invalidate(key)


def test_honest_freshness_bounds_and_safe_comms_actor_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: bounds below the 30s browser poll flash false STALE, or unknown/unsafe actors leak or collapse known streams/tasks."""
    from lu_machinery.api import comms_router, fleet_router, fleet_workers_router

    # Bounds must cover source renewal + 30s browser poll so healthy reads are never red STALE between refreshes.
    assert fleet_workers_router.WORKERS_SNAPSHOT_STALE_AFTER_S >= 90.0
    assert fleet_router.PANEL_FRESHNESS_BOUND_S >= 60.0
    assert comms_router.COMMS_DEAD_LETTERS_STALE_AFTER_S >= 60.0

    # Safe actor resolution maps registered seats, epic stream supervisors, and verified task files, failing closed on anything else.
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "turn-cto-sample-task.json").write_text('{"task_id":"turn-cto-sample-task"}', encoding="utf-8")
    stream_names = {9999: "monitor-stream"}
    task_cache: dict[str, bool] = {}
    seat_ids = {"claude-cto": "cto", "cto": "cto"}

    def resolve(raw: object) -> str:
        return fleet_router.resolve_safe_comms_actor(
            raw, seat_ids=seat_ids, tasks_dir=tasks_dir, stream_names=stream_names, task_cache=task_cache
        )

    assert resolve("claude-cto") == "cto"
    assert resolve("supervisor:epic:9999") == "supervisor:monitor-stream"
    assert resolve("turn-cto-sample-task") == "turn-cto-sample-task"
    # Fail closed on unregistered epic, non-existent task, or unsafe characters.
    assert resolve("supervisor:epic:1234") == "other"
    assert resolve("unverified-task-id") == "other"
    assert resolve("../secret/path") == "other"
    assert resolve("user@example.com") == "other"

    # Standard Fleet Comms kinds stay named instead of collapsing to "other".
    for kind in ("note", "status", "decision", "report", "question", "reply", "handoff", "task"):
        assert kind in fleet_router._DELIVERY_KINDS

    # Dead-letter projection preserves canonical seat while exposing safe recipient.
    item = comms_router._public_dead_letter_item(
        {
            "subject_kind": "delivery",
            "message_id": "msg_1",
            "recipient": "supervisor:epic:9999",
            "cause": "attempts_exhausted",
            "dead_lettered_at": "2026-12-15T10:00:00Z",
        },
        public_recipients=frozenset(seat_ids),
        seat_ids=seat_ids,
        tasks_dir=tasks_dir,
        stream_names=stream_names,
    )
    assert item["seat"] == "other"
    assert item["recipient"] == "supervisor:monitor-stream"
