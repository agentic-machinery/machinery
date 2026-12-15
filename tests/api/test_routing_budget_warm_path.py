"""Regression coverage for routing-budget event-loop scans and compute age."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx2 as httpx
from fastapi import FastAPI

from lu_machinery.api import state_helpers, state_router, subscription_usage
from lu_machinery.api.lane_health import LaneHealthScan
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.orchestration.dispatch_admission import _meter_reading
from lu_machinery.review.reviewer_resolver import normalize_routing_snapshot


def _app(monkeypatch, tmp_path, compute):
    monkeypatch.setattr(state_router, "compute_routing_budget", compute)
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")
    return app


@asynccontextmanager
async def _saturated_executor():
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    entered = asyncio.Event()
    release = threading.Event()

    def blocker():
        loop.call_soon_threadsafe(entered.set)
        release.wait()

    blocked = loop.run_in_executor(None, blocker)
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        yield blocked
    finally:
        release.set()
        await blocked


def test_warm_lane_error_never_scans_tasks_on_event_loop(monkeypatch, tmp_path):
    """Warm scans cannot wait on the pool or overwrite a newer snapshot's errors."""
    scan_threads = []
    scan_workers = []
    refreshed = {"value": False}
    now = [1000.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: now[0])

    def agents():
        if refreshed["value"]:
            return {
                "codex": {"health": {"healthy": True}},
                "claude": {"health": {"healthy": False, "last_error": "new failure"}},
            }
        return {
            "codex": {"health": {"healthy": False, "last_error": "previous failure"}},
            "claude": {"health": {"healthy": True}},
        }

    def compute(**kwargs):
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {
            "agents": agents(),
            "diagnostics": {"data_age_s": 0, "stale": False, "stale_threshold_s": 900},
        }

    app = _app(monkeypatch, tmp_path, compute)

    async def scenario():
        loop_thread = threading.get_ident()
        loop = asyncio.get_running_loop()
        scan_started = asyncio.Event()
        scan_done = asyncio.Event()
        release_scan = threading.Event()

        def scan(_tasks_dir):
            scan_threads.append(threading.get_ident())
            scan_workers.append(threading.current_thread())
            records = {lane: info["health"] for lane, info in agents().items()}
            loop.call_soon_threadsafe(scan_started.set)
            try:
                release_scan.wait()
                return LaneHealthScan(observed=True, records=records)
            finally:
                loop.call_soon_threadsafe(scan_done.set)

        monkeypatch.setattr(state_router, "scan_lane_health", scan)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            cold = await client.get("/api/state/routing-budget")
            assert cold.status_code == 200
            try:
                async with _saturated_executor() as blocked:
                    for _ in range(2):
                        warm = await asyncio.wait_for(client.get("/api/state/routing-budget"), timeout=5)
                        assert warm.status_code == 200
                        assert warm.json()["agents"]["codex"]["health"]["reason_code"] == "provider_error"
                        assert not blocked.done()
                    await asyncio.wait_for(scan_started.wait(), timeout=5)
                    assert not scan_done.is_set()
                    assert len(scan_threads) == 1, "concurrent warm reads must coalesce the scan"
            finally:
                release_scan.set()
                await asyncio.wait_for(scan_done.wait(), timeout=5)
                await asyncio.to_thread(scan_workers[-1].join, 5)
                assert not scan_workers[-1].is_alive()

            # Read the completed scan on the same snapshot before replacing it.
            scan_started.clear()
            completed = await client.get("/api/state/routing-budget")
            assert completed.json()["agents"]["codex"]["health"] == {
                "healthy": False, "reason_code": "provider_error",
            }
            assert completed.json()["agents"]["claude"]["health"] == {"healthy": True}
            assert len(scan_threads) == 1

            # Publish a newer routing snapshot with reversed lane health. The
            # previous completed error scan remains in the shared TTL cache.
            # The clock stays fixed, so timestamps cannot stand in for identity.
            refreshed["value"] = True
            ctx = app.state.ctx
            newer_snapshot = await asyncio.to_thread(state_router._routing_budget_compute(ctx, "dispatch", False))
            key = state_router._ctx_cache_key(ctx, "routing-budget", "dispatch", 0)
            state_helpers.cache_set(key, newer_snapshot)
            scan_started.clear()
            scan_done.clear()
            release_scan.clear()
            try:
                async with _saturated_executor() as blocked:
                    newer = await asyncio.wait_for(client.get("/api/state/routing-budget"), timeout=5)
                    assert newer.status_code == 200
                    assert newer.json()["agents"]["codex"]["health"] == {"healthy": True}
                    assert newer.json()["agents"]["claude"]["health"] == {
                        "healthy": False, "reason_code": "provider_error",
                    }
                    assert not blocked.done()
                    await asyncio.wait_for(scan_started.wait(), timeout=5)
            finally:
                release_scan.set()
                await asyncio.wait_for(scan_done.wait(), timeout=5)
                await asyncio.to_thread(scan_workers[-1].join, 5)
                assert not scan_workers[-1].is_alive()
            scan_started.clear()
            completed = await client.get("/api/state/routing-budget")
            assert completed.json()["agents"]["codex"]["health"] == {"healthy": True}
            assert completed.json()["agents"]["claude"]["health"] == {
                "healthy": False, "reason_code": "provider_error",
            }
            assert len(scan_threads) == 2
            now[0] += state_router.ROUTING_BUDGET_TASK_CHECK_INTERVAL_S
            await client.get("/api/state/routing-budget")
            await asyncio.wait_for(scan_started.wait(), timeout=5)
            await asyncio.to_thread(scan_workers[-1].join, 5)
            assert not scan_workers[-1].is_alive()
        assert scan_threads, "live lane errors were never refreshed"
        assert loop_thread not in scan_threads, "warm lane-error scan blocked the event loop"

    asyncio.run(scenario())


def test_slow_compute_duration_counts_toward_served_age(monkeypatch, tmp_path):
    """Compute time must not permit a source older than 900 seconds to authorize."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: clock["t"])

    def compute(**kwargs):
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        clock["t"] += 20
        return {
            "agents": {"codex": {"eligible": True, "status": "cool"}},
            "recommendation": {"primary_agent_for_code": "codex", "warnings": []},
            "diagnostics": {"data_age_s": 895, "stale": False, "stale_threshold_s": 900},
            "ranked_by_headroom": [{"lane": "codex"}],
        }

    app = _app(monkeypatch, tmp_path, compute)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            cold = await client.get("/api/state/routing-budget")
            assert cold.status_code == 200
            clock["t"] += 3
            async with _saturated_executor() as blocked:
                warm = await asyncio.wait_for(client.get("/api/state/routing-budget"), timeout=5)
                assert warm.status_code == 200
                assert not blocked.done()
        for response, expected_age in ((cold, 915.0), (warm, 918.0)):
            body = response.json()
            assert body["diagnostics"] == {
                "data_age_s": expected_age, "stale": True, "stale_threshold_s": 900,
            }
            assert body["recommendation"]["primary_agent_for_code"] is None
            assert body["agents"]["codex"]["eligible"] is False
            assert body["ranked_by_headroom"] == []

    asyncio.run(scenario())


def test_warm_codex_accounts_show_probe_failure_recorded_after_compute(monkeypatch, tmp_path):
    """Defect class: cached routing rows hide a newer account-local probe failure."""
    monkeypatch.setattr(subscription_usage, "_last_good_data", {})
    monkeypatch.setattr(subscription_usage, "_last_failure_data", {})
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: 1000.0)
    healthy = {"weekly_used_pct": 21.0}
    failure_at = "2026-11-24T06:00:00Z"
    for key in ("codex:a", "codex:b"):
        assert subscription_usage._record_probe_result(key, healthy)

    builds = []

    def compute(**kwargs):
        builds.append(True)
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        rows = {
            key: {"eligible": True, "codexbar": {"weekly_used_pct": 21.0}}
            for key in ("codex:a", "codex:b")
        }
        return {"agents": {"codex": rows["codex:a"]}, "codex_accounts": rows}

    app = _app(monkeypatch, tmp_path, compute)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            cold = await client.get("/api/state/routing-budget")
            assert cold.status_code == 200, cold.text
            assert cold.json()["codex_accounts"]["codex:b"]["codexbar"].get("last_failure_at") is None

            assert not subscription_usage._record_probe_result("codex:b", {
                "error_kind": "need_login", "fetched_at": failure_at,
            })
            warm = await client.get("/api/state/routing-budget")
            assert warm.status_code == 200, warm.text
            failed = warm.json()["codex_accounts"]["codex:b"]
            assert failed["codexbar"] == {
                "weekly_used_pct": 21.0, "last_failure_at": failure_at, "failure_kind": "need_login",
            }
            assert failed["eligible"] is False
            assert warm.json()["codex_accounts"]["codex:a"] == cold.json()["codex_accounts"]["codex:a"]

            assert subscription_usage._record_probe_result("codex:b", healthy)
            assert not subscription_usage._record_probe_result("codex:a", {
                "error_kind": "timeout", "fetched_at": failure_at,
            })
            recovered = (await client.get("/api/state/routing-budget")).json()
            assert recovered["codex_accounts"]["codex:b"] == cold.json()["codex_accounts"]["codex:b"]
            assert recovered["codex_accounts"]["codex:a"]["eligible"] is False
            assert recovered["codex_accounts"]["codex:a"]["codexbar"] == recovered["agents"]["codex"]["codexbar"]
            assert recovered["agents"]["codex"]["codexbar"]["failure_kind"] == "timeout"
            assert len(builds) == 1

    asyncio.run(scenario())


def test_startup_cold_read_answers_typed_503_within_the_request_timeout(monkeypatch, tmp_path):
    """Defect class: right after a restart the cold routing-budget read awaited the startup
    warmup's computation with no bound, so the request middleware cut it off with a 504.
    If the first attempt still runs when the API starts serving, the read answers a typed
    warming 503 with Retry-After inside the 2 s client bound, even with a saturated executor.
    It answers 200 once the first snapshot lands. An unrelated context waits longer."""
    from lu_machinery.api import main, resilience
    from lu_machinery.api.product_contribution import EMPTY

    monkeypatch.delenv("API_REQUEST_TIMEOUT_S", raising=False)  # the default 10 s limit
    release = threading.Event()

    def compute(**kwargs):
        assert release.wait(30), "the test did not release the startup computation"
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {"agents": {}, "diagnostics": {"data_age_s": 0, "stale": False, "stale_threshold_s": 900}}

    monkeypatch.setattr(state_router, "compute_routing_budget", compute)
    ctx = fixture_context(tmp_path)
    app = main.create_app(ctx, product=EMPTY)
    warmup = state_router.schedule_state_scan_warmup(ctx)
    running_wait = resilience.request_timeout_s() - state_router.ROUTING_BUDGET_RESPONSE_RESERVE_S
    # Another context on the same root that would reuse this thread is not starting.
    assert state_router._routing_budget_cold_wait_s(fixture_context(tmp_path)) == running_wait

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            try:
                async with _saturated_executor():
                    started = asyncio.get_running_loop().time()
                    cold = await client.get("/api/state/routing-budget")
                    elapsed = asyncio.get_running_loop().time() - started
            finally:
                release.set()
            assert cold.status_code == 503, cold.text
            assert cold.json() == {"detail": "routing budget warming"}
            assert cold.headers["Retry-After"] == "2"
            assert cold.headers["X-Snapshot-Age-S"] == "unknown"
            assert elapsed < 2.0
            await asyncio.to_thread(warmup.join, 30)
            assert not warmup.is_alive()
            assert state_router._routing_budget_cold_wait_s(ctx) == running_wait
            assert (await client.get("/api/state/routing-budget")).status_code == 200

    asyncio.run(scenario())


def test_restart_serves_persisted_budget_with_original_age_until_refresh(monkeypatch, tmp_path):
    """Defect class: restart loses the last budget, restores it with a new observation time, or holds
    startup (and so every request) on the rebuild although the restored budget is servable."""
    start = datetime.now(UTC)
    generated_at = start - timedelta(seconds=state_router.ROUTING_BUDGET_MAX_AGE_S + 30)
    release = threading.Event()
    refreshing = threading.Event()

    def compute(**kwargs):
        if refreshing.is_set():
            assert release.wait(5), "the test did not release the startup refresh"
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {
            "transport": kwargs["transport"],
            "generated_at": state_router._isoformat_z(start if refreshing.is_set() else generated_at),
            "agents": {"codex": {"status": "cool", "eligible": True}},
            "recommendation": {"primary_agent_for_code": "codex"},
            "diagnostics": {"data_age_s": 0, "stale": False, "stale_threshold_s": 900},
        }

    async def scenario():
        url = "/api/state/routing-budget"
        initial_app = _app(monkeypatch, tmp_path, compute)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=initial_app), base_url="http://test") as client:
            assert (await client.get(url)).status_code == 200

        # A new app and an empty process cache share just the persisted state.
        state_helpers.cache_invalidate()
        refreshing.set()
        app = _app(monkeypatch, tmp_path, compute)
        warmup = state_router.schedule_state_scan_warmup(app.state.ctx)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            try:
                # The Monitor lifespan runs this before it serves; the rebuild is still held.
                await asyncio.wait_for(state_router.wait_for_routing_budget_startup(app.state.ctx), timeout=2)
                response = await asyncio.wait_for(client.get(url), timeout=2)
                assert response.status_code == 200, response.text
                assert warmup.is_alive()
                restored = response.json()
                assert restored["generated_at"] == state_router._isoformat_z(generated_at)
                assert response.headers["X-Snapshot-Restored"] == "true"
                assert restored["diagnostics"]["data_age_s"] >= (start - generated_at).total_seconds()
                assert restored["diagnostics"]["stale"] is True
                assert response.headers["X-Snapshot-State"] == "stale"
                assert float(response.headers["X-Snapshot-Age-S"]) == restored["diagnostics"]["data_age_s"]
                assert _meter_reading("codex:a", restored, start)[0] == "stale:snapshot_expired"
                assert "codex" not in normalize_routing_snapshot(restored)
            finally:
                release.set()
                await asyncio.to_thread(warmup.join, 5)
            assert not warmup.is_alive()
            response = await client.get(url)
            assert response.status_code == 200, response.text
            assert response.headers["X-Snapshot-State"] == "fresh"
            assert "X-Snapshot-Restored" not in response.headers
            fresh = response.json()
            assert fresh["diagnostics"]["data_age_s"] < restored["diagnostics"]["data_age_s"]
            assert "codex" in normalize_routing_snapshot(fresh)

    asyncio.run(scenario())


def test_monitor_startup_serves_measured_routing_budget_on_first_read(monkeypatch, tmp_path):
    """Defect class: routing-budget serves a 503 fallback while the initial task scan runs."""
    from lu_machinery.api import main
    from lu_machinery.api.product_contribution import EMPTY

    def noop(*_args, **_kwargs):
        pass

    async def idle(*_args, **_kwargs):
        pass

    for name in (
        "preload_all", "install_signal_logging", "seed_manifest_inventory", "warm_projection_cache",
        "warm_panel_metrics", "warm_pull_requests", "start_periodic_refresh", "stop_periodic_refresh",
    ):
        monkeypatch.setattr(main, name, noop)
    for name in (
        "refresh_projection_cache_periodically", "refresh_panel_metrics_periodically",
        "refresh_pull_requests_periodically", "refresh_orient_periodically",
    ):
        monkeypatch.setattr(main, name, idle)
    monkeypatch.setattr(main.isa, "schedule_refresh", noop)
    # Make the old fallback immediate. The lifespan still has its normal
    # startup budget to wait for the real snapshot.
    monkeypatch.setattr(state_router, "ROUTING_BUDGET_STARTUP_COLD_WAIT_S", 0.0)
    monkeypatch.delenv("API_REQUEST_TIMEOUT_S", raising=False)
    release_scan = threading.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        scan_started = asyncio.Event()

        def compute(**kwargs):
            loop.call_soon_threadsafe(scan_started.set)
            assert release_scan.wait(5), "the test did not release the startup scan"
            kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
            return {
                "agents": {"codex": {"in_flight": 3}},
                "diagnostics": {"data_age_s": 0, "stale": False, "stale_threshold_s": 900},
            }

        monkeypatch.setattr(state_router, "compute_routing_budget", compute)
        app = main.create_app(fixture_context(tmp_path), product=EMPTY)

        async def first_read():
            async with main._lifespan(app):
                transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    return await client.get("/api/state/routing-budget")

        read = asyncio.create_task(first_read())
        try:
            await asyncio.wait_for(scan_started.wait(), timeout=5)
            # The old lifespan lets the first read settle before the scan
            # returns. The new lifespan waits at readiness for the snapshot.
            await asyncio.wait({read}, timeout=0.5)
        finally:
            release_scan.set()
        response = await asyncio.wait_for(read, timeout=5)
        assert response.status_code == 200, response.text
        assert response.json()["agents"]["codex"]["in_flight"] == 3

    asyncio.run(scenario())


def test_monitor_startup_warms_routing_budget_before_contending_background_warmers(monkeypatch, tmp_path):
    """Defect class: a Monitor route breaks under the installed release layout when startup warmers
    (work projection holding _TASK_SCAN_LOCK and steering/model-stats refresh saturating the GIL)
    launch before the first routing-budget snapshot finishes warming, leaving
    GET /api/state/routing-budget in 503 past the install smoke readiness deadline."""
    from lu_machinery.api import delegate_router, main
    from lu_machinery.api.product_contribution import EMPTY

    events: list[str] = []
    lock_acquired_by_projection = threading.Event()
    release_projection = threading.Event()
    projection_thread: list[threading.Thread] = []

    def noop(*_args, **_kwargs):
        pass

    async def idle(*_args, **_kwargs):
        pass

    def contending_projection(*_args, **_kwargs):
        events.append("warm_projection_cache")

        def hold_scan_lock():
            with delegate_router._TASK_SCAN_LOCK:
                lock_acquired_by_projection.set()
                release_projection.wait(5)

        t = threading.Thread(target=hold_scan_lock, daemon=True)
        projection_thread.append(t)
        t.start()
        assert lock_acquired_by_projection.wait(5)

    async def contending_steering(*_args, **_kwargs):
        events.append("steering_refresh")

    def contending_codexbar():
        events.append("start_periodic_refresh")

    for name in ("preload_all", "install_signal_logging", "seed_manifest_inventory",
                 "warm_panel_metrics", "warm_pull_requests", "stop_periodic_refresh"):
        monkeypatch.setattr(main, name, noop)
    for name in ("refresh_projection_cache_periodically", "refresh_panel_metrics_periodically",
                 "refresh_pull_requests_periodically", "refresh_orient_periodically"):
        monkeypatch.setattr(main, name, idle)
    monkeypatch.setattr(main.isa, "schedule_refresh", noop)
    monkeypatch.setattr(main, "warm_projection_cache", contending_projection)
    monkeypatch.setattr(main, "refresh_steering_caches_periodically", contending_steering)
    monkeypatch.setattr(main, "start_periodic_refresh", contending_codexbar)
    # Keep the startup wait short so a lock convoy surfaces immediately as 503.
    monkeypatch.setattr(state_router, "_routing_budget_running_cold_wait_s", lambda: 0.25)
    monkeypatch.setattr(state_router, "ROUTING_BUDGET_STARTUP_COLD_WAIT_S", 0.05)
    # Exercise cold-boot Cursor cache miss with on-demand refreshes enabled:
    # startup warmup must not kick a second Cursor probe before start_periodic_refresh().
    monkeypatch.setenv("CODEXBAR_ON_DEMAND_REFRESH", "1")
    subscription_usage._reset_cursor_usage_state_for_tests()
    cursor_kicks: list[str] = []
    monkeypatch.setattr(subscription_usage, "trigger_cursor_background_refresh", lambda: cursor_kicks.append("cursor"))

    def compute(**kwargs):
        with delegate_router._TASK_SCAN_LOCK:
            events.append("routing_budget_computed")
        subscription_usage.get_cursor_lane_usage()
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {
            "agents": {"codex": {"in_flight": 1}},
            "pools": {},
            "diagnostics": {"data_age_s": 0, "stale": False, "stale_threshold_s": 900},
        }

    monkeypatch.setattr(state_router, "compute_routing_budget", compute)
    app = main.create_app(fixture_context(tmp_path), product=EMPTY)

    async def scenario():
        try:
            async with main._lifespan(app):
                transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                    response = await client.get("/api/state/routing-budget")
        finally:
            release_projection.set()
            for t in projection_thread:
                t.join(5)
        assert response.status_code == 200, response.text
        assert isinstance(response.json().get("pools"), dict)
        assert events[0] == "routing_budget_computed", f"background warmers raced routing-budget: {events}"
        assert set(events[1:]) >= {"warm_projection_cache", "steering_refresh", "start_periodic_refresh"}
        assert cursor_kicks == [], f"startup warmup launched duplicate on-demand Cursor refresh: {cursor_kicks}"
        assert subscription_usage._on_demand_refresh_enabled() is True

    asyncio.run(scenario())


def test_handler_timeout_error_before_the_deadline_is_a_500_not_a_504(monkeypatch, tmp_path):
    """Defect class: the request middleware mapped ANY TimeoutError from the handler to the
    504 "Request exceeded 10.0s", so a computation's own TimeoutError (socket.timeout is
    TimeoutError) was reported as a request timeout long before the deadline. It is a 500."""
    from lu_machinery.api import resilience

    monkeypatch.delenv("API_REQUEST_TIMEOUT_S", raising=False)  # the default 10 s limit

    def compute(**_kwargs):
        raise TimeoutError("upstream socket timed out")

    app = _app(monkeypatch, tmp_path, compute)
    app.middleware("http")(resilience.resilience_middleware)
    timeouts_before = resilience.get_resilience_snapshot()["timeout_count"]

    async def scenario():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            started = asyncio.get_running_loop().time()
            response = await client.get("/api/state/routing-budget")
            elapsed = asyncio.get_running_loop().time() - started
        assert response.status_code == 500, response.text
        assert elapsed < resilience.request_timeout_s()
        assert resilience.get_resilience_snapshot()["timeout_count"] == timeouts_before

    asyncio.run(scenario())


def test_restored_routing_budget_first_read_does_not_reparse_catalog_after_stats_collection(monkeypatch, tmp_path):
    """Defect class: per-collection catalog cache reset in model_stats_rows clearing load_model_catalog()
    during startup so the first restored GET /api/state/routing-budget request re-parses model_catalog.yaml
    on the request path."""
    from lu_machinery.api import model_stats_rows
    from lu_machinery.config_layer import loader as config_loader
    from lu_machinery.review import model_catalog

    override_dir = tmp_path / "config_overrides"
    override_dir.mkdir(mode=0o700)
    monkeypatch.setenv("LU_CONFIG_DIR", str(override_dir))

    # Prime the catalog cache as Monitor import does before startup warmers run.
    assert model_catalog.load_model_catalog() is not None

    start = datetime.now(UTC)
    generated_at = start - timedelta(seconds=60)
    release = threading.Event()
    refreshing = threading.Event()

    def compute(**kwargs):
        if refreshing.is_set():
            assert release.wait(5), "the test did not release the startup refresh"
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {
            "transport": kwargs["transport"],
            "generated_at": state_router._isoformat_z(start if refreshing.is_set() else generated_at),
            "agents": {
                "codex": {
                    "status": "cool",
                    "eligible": True,
                    "allowed_models": ["gpt-6.2-sol", "kimi-code/k3"],
                },
                "claude": {
                    "status": "cool",
                    "eligible": True,
                    "allowed_models": ["claude-opus-5-5", "claude-sonnet-5-5"],
                },
            },
            "recommendation": {"primary_agent_for_code": "codex"},
            "diagnostics": {"data_age_s": 0, "stale": False, "stale_threshold_s": 900},
        }

    async def scenario():
        url = "/api/state/routing-budget"
        initial_app = _app(monkeypatch, tmp_path, compute)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=initial_app), base_url="http://test") as client:
            assert (await client.get(url)).status_code == 200

        state_helpers.cache_invalidate()
        refreshing.set()
        app = _app(monkeypatch, tmp_path, compute)
        warmup = state_router.schedule_state_scan_warmup(app.state.ctx)

        catalog_parses = 0
        orig_load_config = config_loader.load_config

        def counted_load_config(name: str, *args, **kwargs):
            nonlocal catalog_parses
            if name == "model_catalog.yaml":
                catalog_parses += 1
            return orig_load_config(name, *args, **kwargs)

        monkeypatch.setattr(config_loader, "load_config", counted_load_config)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            try:
                await asyncio.wait_for(state_router.wait_for_routing_budget_startup(app.state.ctx), timeout=2)
                # Simulate both startup statistics collectors running before the first routing-budget request.
                with model_stats_rows.pinned_catalog_reading(fresh=True):
                    assert model_stats_rows.model_catalog_reading() is not None
                model_stats_rows.refresh_readings()

                response = await asyncio.wait_for(client.get(url), timeout=2)
                assert response.status_code == 200, response.text
                assert response.headers["X-Snapshot-Restored"] == "true"
                assert response.headers["X-Snapshot-State"] == "fresh"
                body = response.json()
                assert body["generated_at"] == state_router._isoformat_z(generated_at)
                assert body["agents"]["codex"]["allowed_models"] == ["gpt-6.2-sol"]
                assert body["agents"]["claude"]["allowed_models"] == ["claude-opus-5-5", "claude-sonnet-5-5"]
                assert catalog_parses == 0, f"first restored request re-parsed model_catalog.yaml {catalog_parses} times"
            finally:
                release.set()
                await asyncio.to_thread(warmup.join, 5)
                model_stats_rows.refresh_readings()

    asyncio.run(scenario())
