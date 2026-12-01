"""Monitor API slow-request warnings mean real slowness (#1829).

Each test names the defect class it guards. Every app here is a bare FastAPI
app with the production middleware registration (``create_app`` uses the same
``app.middleware("http")(resilience_middleware)``) and its own routes, so no
test reads a live store or service.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import resilience, state_helpers, work_router
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.ops import verify_run


def _app() -> FastAPI:
    app = FastAPI()
    app.middleware("http")(resilience.resilience_middleware)
    return app


def _slow_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == resilience.__name__ and "slow_api_request" in r.getMessage()]


@pytest.fixture(autouse=True)
def _clean_stats():
    resilience.reset_resilience_stats_for_tests()
    yield
    resilience.reset_resilience_stats_for_tests()


def test_probe_traffic_counted_as_a_production_warning(monkeypatch, caplog):
    """Defect class: probe traffic counted as a production warning.

    A request carrying verify_run's own probe header is still recorded for
    /api/health but logged at INFO with source=verify. The same request without
    the header, or with any other value, stays a WARNING.
    """
    monkeypatch.setenv("API_SLOW_REQUEST_MS", "0")
    app = _app()

    @app.get("/probe-target")
    def target() -> dict[str, bool]:
        return {"ok": True}

    caplog.set_level(logging.INFO, logger=resilience.__name__)
    with TestClient(app) as client:
        assert client.get("/probe-target", headers=verify_run.PROBE_HEADERS).status_code == 200
        probe_lines = _slow_lines(caplog)
        caplog.clear()
        assert client.get("/probe-target").status_code == 200
        assert (
            client.get("/probe-target", headers={name: "other" for name in verify_run.PROBE_HEADERS}).status_code == 200
        )
        live_lines = _slow_lines(caplog)

    assert [r.levelno for r in probe_lines] == [logging.INFO]
    assert "source=verify" in probe_lines[0].getMessage()
    assert [r.levelno for r in live_lines] == [logging.WARNING, logging.WARNING]
    assert all("source=live" in r.getMessage() for r in live_lines)
    events = resilience.get_resilience_snapshot()["recent_slow_requests"]
    assert [(e["path"], e["source"]) for e in events] == [
        ("/probe-target", "verify"),
        ("/probe-target", "live"),
        ("/probe-target", "live"),
    ]


def test_planned_bounded_wait_reported_as_slow(monkeypatch, caplog):
    """Defect class: a planned bounded wait reported as slow.

    A stale-while-revalidate read that finds its value dormant waits, on
    purpose, for the refresh it starts. That wait does not count toward the
    threshold. A handler that is slow for any other reason still does.
    """
    wait_s = 1.0
    monkeypatch.setattr(state_helpers, "SWR_DORMANT_READ_WAIT_S", wait_s)
    monkeypatch.setenv("API_SLOW_REQUEST_MS", "800")
    clock = [1000.0]
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: clock[0])
    key = "test:slow-request-logging:dormant"
    ttl = 5.0
    release = threading.Event()
    computes: list[str] = []

    def compute() -> dict[str, str]:
        computes.append("run")
        if len(computes) > 1:
            assert release.wait(10.0), "test never released the refresh"
        return {"value": "stored"}

    app = _app()

    @app.get("/dormant")
    async def dormant() -> dict[str, object]:
        value, age, _stored = await state_helpers.cache_read_swr(key, ttl, compute)
        return {"value": value, "age": age}

    never = threading.Event()

    @app.get("/really-slow")
    def really_slow() -> dict[str, bool]:
        # Slow for its own reasons: the same wall time, outside any planned wait.
        assert not never.wait(wait_s)
        return {"ok": True}

    state_helpers.cache_invalidate(key)
    caplog.set_level(logging.INFO, logger=resilience.__name__)
    try:
        with TestClient(app) as client:
            client.get("/dormant")  # first read stores the value
            resilience.reset_resilience_stats_for_tests()
            caplog.clear()
            clock[0] += ttl + state_helpers.DEMAND_WINDOW_S + 1.0
            started = time.perf_counter()
            dormant_response = client.get("/dormant")
            waited = time.perf_counter() - started
            assert dormant_response.status_code == 200
            assert computes == ["run", "run"], "the dormant read did not start its refresh"
            assert waited >= wait_s, "the dormant read did not wait for its refresh"
            assert _slow_lines(caplog) == []
            assert resilience.get_resilience_snapshot()["recent_slow_requests"] == []

            assert client.get("/really-slow").status_code == 200
    finally:
        release.set()
        state_helpers.cache_invalidate(key)
    lines = _slow_lines(caplog)
    assert [r.levelno for r in lines] == [logging.WARNING]
    assert "path=/really-slow" in lines[0].getMessage()


def test_false_caller_timeout_warning(monkeypatch, caplog, tmp_path: Path):
    """Defect class: false caller-timeout warning.

    A projection build kicked with no HTTP caller waiting (the startup warmup,
    a /next stale refresh) that runs longer than any caller bound logs no
    "caller bound" warning: nobody stopped waiting for it.
    """
    work_router.shutdown_worker_loop()
    ctx = fixture_context(tmp_path)
    bound_s = 0.05
    monkeypatch.setattr(work_router, "NEXT_BUILD_TIMEOUT_S", bound_s)
    monkeypatch.setattr(work_router, "TIMEOUT_S", bound_s)
    release = threading.Event()

    def slow_build(_filters, *, cache_age_s=0.0):
        assert release.wait(10.0), "test never released the build"
        return {"marker": "built", "cache_age_s": cache_age_s}

    monkeypatch.setattr(work_router, "_build_sync", slow_build)
    key = "test:slow-request-logging:work-warmup"
    caplog.set_level(logging.INFO, logger=work_router.__name__)
    try:
        handle = work_router._ensure_in_flight(key, {}, ctx)
        with pytest.raises(concurrent.futures.TimeoutError):
            handle.result(timeout=bound_s * 4)  # still building well past every bound
        release.set()
        assert handle.result(timeout=10.0)["marker"] == "built"
    finally:
        release.set()
        asyncio.run(work_router.drain_context_background_work(ctx, timeout_s=5.0))
        state_helpers.cache_invalidate(key)
    finished = [r for r in caplog.records if r.name == work_router.__name__ and "build finish" in r.getMessage()]
    assert len(finished) == 1, "the build did not run"
    assert [r.getMessage() for r in caplog.records if "caller bound" in r.getMessage()] == []
