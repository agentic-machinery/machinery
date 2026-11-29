"""``/api/telemetry/v1`` caller scoping on the real Monitor app (TRACETEL-1128 plan Slice 4).

Trusted caller authorization is the connection itself (the shared local body-read guard); nothing a caller writes
(headers, parameters, credentials of its own) widens a public request.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import telemetry_router
from lu_machinery.api.main import PublicTelemetryCollector, create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import ProductContribution
from lu_machinery.telemetry import emit as emit_mod
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
PRIVATE_PATHS = (
    "/api/telemetry/v1/trace/heldout-capacity-1",
    "/api/telemetry/v1/capacity?task_id=heldout-capacity-1",
    "/api/telemetry/v1/tests?repo=priv&run_id=9001",
    "/api/telemetry/v1/triggers?repo=priv&pr=103",
)
UNKNOWN_PATHS = (
    "/api/telemetry/v1/trace/never-dispatched",
    "/api/telemetry/v1/capacity?task_id=never-dispatched",
    "/api/telemetry/v1/tests?repo=priv&run_id=424242",
    "/api/telemetry/v1/triggers?repo=priv&pr=999",
)


@asynccontextmanager
async def _no_lifespan(_app: FastAPI) -> Iterator[None]:
    yield


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: fixtures.REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    context = fixture_context(tmp_path)
    fixtures.build(context.roots.batch_state_dir.parent, NOW)
    assert (context.roots.batch_state_dir / "telemetry").is_dir()
    return create_app(context, lifespan=_no_lifespan, product=ProductContribution())


def _client(app: FastAPI, *, peer: str = "127.0.0.1", base_url: str = "http://127.0.0.1:8765") -> TestClient:
    return TestClient(app, base_url=base_url, client=(peer, 50000))


SELF_ASSERTED = [
    {"X-Forwarded-For": "127.0.0.1"},
    {"Forwarded": "for=127.0.0.1"},
    {"Authorization": "Bearer operator"},
    {"X-Telemetry-Caller": "trusted", "X-Caller-Scope": "all"},
    {"X-Real-IP": "127.0.0.1"},
]


@pytest.mark.parametrize("headers", SELF_ASSERTED)
def test_self_asserted_headers_and_params_never_widen_a_public_caller(app: FastAPI, headers: dict) -> None:
    """Defect class: a remote caller unlocks private telemetry with a header, parameter or bearer it writes."""
    with _client(app, peer="203.0.113.9") as client:
        for path in PRIVATE_PATHS:
            for suffix in ("", "&scope=all&trusted=1" if "?" in path else "?scope=all&trusted=1"):
                response = client.get(path + suffix, headers=headers)
                assert response.status_code == 404 and response.json() == {"detail": "not_found"}


def test_loopback_peer_with_a_forwarding_header_is_public(app: FastAPI) -> None:
    """Defect class: a local proxy relaying a remote caller is treated as the trusted local caller."""
    with _client(app) as client:
        response = client.get(PRIVATE_PATHS[0], headers={"X-Forwarded-For": "203.0.113.9"})
    assert response.status_code == 404 and response.json() == {"detail": "not_found"}


def test_private_and_unknown_ids_answer_byte_identically(app: FastAPI) -> None:
    """Defect class: status, body or cache headers of a public miss reveal that a private id exists."""
    with _client(app, peer="203.0.113.9") as client:
        for private, unknown in zip(PRIVATE_PATHS, UNKNOWN_PATHS, strict=True):
            hidden, absent = client.get(private), client.get(unknown)
            assert (hidden.status_code, hidden.content) == (absent.status_code, absent.content) == (
                404, b'{"detail":"not_found"}')
            assert hidden.headers["cache-control"] == absent.headers["cache-control"] == "no-store"


def test_trusted_local_caller_reads_the_private_scope(app: FastAPI) -> None:
    """Defect class: the trusted local caller is refused its own private telemetry."""
    with _client(app) as client:
        trace = client.get(PRIVATE_PATHS[0])
        tests = client.get(PRIVATE_PATHS[2])
    assert trace.status_code == 200 and trace.json()["caller_scope"] == "trusted"
    assert tests.json()["result"]["failing_tests"] == ["tests/test_widget.py::test_widget_saves"]


def test_public_caller_gets_public_data(app: FastAPI) -> None:
    """Defect class: confirmed-public telemetry is hidden from public callers."""
    with _client(app, peer="203.0.113.9") as client:
        response = client.get("/api/telemetry/v1/trace/heldout-fix-1")
    body = response.json()
    assert response.status_code == 200 and body["caller_scope"] == "public" and body["scopes"] == ["public"]
    assert body["result"]["failed_stage"] == "ci"


def test_deploy_check_serves_the_live_revision(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: deploy-check answers without the live service revision, or invents one."""
    monkeypatch.setattr(telemetry_router, "live_revision", lambda _ctx: fixtures.LIVE_REVISION)
    with _client(app) as client:
        known = client.get("/api/telemetry/v1/deploy-check", params={"deployed_at": "2026-11-28T10:00:00+00:00"})
    assert known.json()["result"]["live_revision"] == fixtures.LIVE_REVISION
    monkeypatch.setattr(telemetry_router, "live_revision", lambda _ctx: None)
    with _client(app) as client:
        unknown = client.get("/api/telemetry/v1/deploy-check", params={"deployed_at": "2026-11-28T10:00:00+00:00"})
    assert unknown.json()["result"]["verdict"] == "unknown"


def test_build_info_series_names_the_live_revision_or_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: /metrics hides the serving revision, or emits a placeholder label when it is unknown."""
    collector = PublicTelemetryCollector(fixture_context(tmp_path))
    monkeypatch.setattr("lu_machinery.api.main.telemetry_live_revision", lambda _ctx: fixtures.LIVE_REVISION)
    names = {(family.name, tuple(sample.labels.items())) for family in collector.collect() for sample in family.samples}
    assert ("lu_build_info", (("revision", fixtures.LIVE_REVISION),)) in names
    monkeypatch.setattr("lu_machinery.api.main.telemetry_live_revision", lambda _ctx: None)
    assert all(family.name != "lu_build_info" for family in collector.collect())


def test_full_slots_answer_busy_and_malformed_requests_take_none(app: FastAPI) -> None:
    """Defect class: scans beyond the bound queue up, a malformed request needs a slot, or a slot leaks."""
    taken = [telemetry_router._query_slots.acquire(blocking=False) for _ in range(telemetry_router.QUERY_CONCURRENCY)]
    assert all(taken)
    try:
        with _client(app) as client:
            busy = client.get("/api/telemetry/v1/errors?hours=1")
            malformed = client.get("/api/telemetry/v1/errors?hours=1&since=2026-11-28T00:00:00%2B00:00")
    finally:
        for _ in taken:
            telemetry_router._query_slots.release()
    assert busy.status_code == 503 and busy.json() == {"detail": "telemetry_busy"}
    assert busy.headers["retry-after"] == "1"
    assert malformed.status_code == 422
    with _client(app) as client:
        for _ in range(telemetry_router.QUERY_CONCURRENCY + 1):  # every slot came back
            assert client.get("/api/telemetry/v1/errors?hours=1").status_code == 200
