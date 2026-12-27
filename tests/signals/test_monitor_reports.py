"""One healthy process report must not conceal a failed publication of the other."""

from __future__ import annotations

import io
import json
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request

from lu_machinery.api.telemetry_router import _caller
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.signals.detectors import monitor_reports
from lu_machinery.signals.loop import TickSummary, run_tick
from lu_machinery.signals.notify import FleetCommsNotifier
from lu_machinery.telemetry.query import PUBLIC_CALLER, TRUSTED_CALLER
from tests.signals.test_ledger_postgres import signals_pg  # noqa: F401
from tests.signals.test_loop_integration import _conn_factory, _FakeOwnerNotifier, _slice1_registry


@pytest.mark.parametrize("failed", ["trusted", "public"])
def test_other_report_cannot_mask_a_stopped_job_or_clear_it_with_an_empty_or_wrong_view(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
    failed: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _slice1_registry("monitor-api-unhealthy", "monitor-reports-stale")
    plane = tmp_path / "plane"
    fleet, owner = FleetCommsNotifier(plane_root=plane), _FakeOwnerNotifier()
    now = datetime.now(UTC)
    fault = "publishing"
    elapsed = 0.0
    monkeypatch.setattr(monitor_reports, "monotonic", lambda: elapsed, raising=False)

    def respond(_opener: Any, req: urllib.request.Request, **_kwargs: Any) -> io.BytesIO:
        nonlocal elapsed
        if req.selector == "/api/health":
            health = {"status": "ok", "checked_at": now.isoformat(), "snapshots": {"collector_heartbeat": {"age_s": 0}}}
            return io.BytesIO(json.dumps(health).encode())
        assert req.selector == "/api/telemetry/v1/process-report"
        headers = [(key.lower().encode(), value.encode()) for key, value in req.header_items()]
        headers.append((b"host", req.host.encode()))
        caller = _caller(Request({
            "type": "http", "scheme": "http", "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 11111), "headers": headers,
        }))
        broken = caller.name == failed
        if broken and fault == "stopped" and caller is PUBLIC_CALLER:
            raise urllib.error.HTTPError(req.full_url, 503, "visibility_unconfirmed", None, None)
        age = 1318 if broken and fault == "stopped" else 14
        if fault == "publishing":
            # A new public report appears one second into a two-second trusted read.
            if caller is TRUSTED_CALLER:
                elapsed = 2.0
            else:
                age = -1
        scopes = caller.scopes
        if broken and fault == "wrong-scope":
            scopes = PUBLIC_CALLER.scopes if caller is TRUSTED_CALLER else TRUSTED_CALLER.scopes
        body = {
            "scopes": list(scopes),
            "generated_at": (now - timedelta(seconds=age)).isoformat(),
            "freshness": {"report_stale": age >= 120},
            "result": {"metrics": [] if broken and fault == "empty" else [
                {"id": "worker_done_rate", "this_week": {"denominator": 0}},
            ]},
        }
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", respond)

    def tick() -> TickSummary:
        return run_tick(
            registry, conn_factory=_conn_factory(signals_pg["service_dsn"]), state_dir=tmp_path,
            fleet_notifier=fleet, owner_notifier=owner, now_fn=lambda: now, heartbeat_fn=lambda: (True, "ok"),
        )

    # A publication between reads must not open a stale case for one tick.
    fresh = tick()
    assert fresh.status == "ok" and fresh.cases_opened == fresh.escalations_sent == 0
    fault = "stopped"
    assert tick().escalations_sent == 1
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("codex-monitor", "test-reader")
        assert lease is not None
        body = service.read_delivery_body(
            lease.delivery.delivery_id, worker_id="test-reader", fence_token=lease.fence_token,
        )
        assert "monitor-reports-stale" in body and f"subject={failed}" in body
        assert service.acknowledge_delivery(
            lease.delivery.delivery_id, worker_id="test-reader", fence_token=lease.fence_token,
        ).state == "acknowledged"
    fault = "empty"
    assert tick().cases_resolved == 0
    fault = "wrong-scope"
    assert tick().cases_resolved == 0
    fault = "restored"
    assert tick().cases_resolved == 1
    with AuthorityService(root=plane) as service:
        assert service.claim_next_delivery("codex-monitor", "test-reader") is None
    assert not owner.sent
