"""Page-list publication failures while the collector heartbeat stays healthy (#3663)."""

from __future__ import annotations

import io
import json
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api import page_life
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.signals.loop import TickSummary, run_tick
from lu_machinery.signals.notify import FleetCommsNotifier
from tests.signals.test_ledger_postgres import signals_pg  # noqa: F401
from tests.signals.test_loop_integration import _conn_factory, _FakeOwnerNotifier, _slice1_registry


@pytest.mark.parametrize("configured_channel", [True, False], ids=["configured", "direct"])
def test_frozen_list_notifies_monitor_once_despite_live_heartbeat_and_requires_new_pages_to_clear(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
    configured_channel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _slice1_registry("monitor-api-unhealthy", "monitor-pages-stale")
    plane = tmp_path / "plane"
    channel_id = None
    if configured_channel:
        with AuthorityService(root=plane) as service:
            channel_id = service.create_channel("fleet-comms").channel_id
    fleet, owner = FleetCommsNotifier(plane_root=plane), _FakeOwnerNotifier()
    published = datetime.now(UTC).replace(microsecond=0)
    now = published + timedelta(seconds=page_life.DEFAULT_STALE_AFTER_S)
    snapshot: dict[str, Any] = {
        "availability": "ok",
        "collected_at": published.isoformat(),
        "pages": {"bio/example": {"kind": "bio", "slug": "example"}},
    }

    def respond(_opener: Any, req: urllib.request.Request, **_kwargs: Any) -> io.BytesIO:
        if req.selector == "/api/health":
            body = {"status": "ok", "checked_at": now.isoformat(), "snapshots": {"collector_heartbeat": {"age_s": 0}}}
        else:
            assert req.selector == "/api/state/pages/v1"
            age = (now - published).total_seconds()
            body = page_life.project_dashboard_list(snapshot, age_s=age, stale=age > page_life.DEFAULT_STALE_AFTER_S)
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", respond)

    def tick() -> TickSummary:
        return run_tick(
            registry, conn_factory=_conn_factory(signals_pg["service_dsn"]), state_dir=tmp_path,
            fleet_notifier=fleet, owner_notifier=owner, now_fn=lambda: now, heartbeat_fn=lambda: (True, "ok"),
        )

    assert tick().cases_opened == 0

    # Worst alignment: the last tick landed exactly at the freshness boundary.
    now += timedelta(minutes=5)
    assert tick().escalations_sent == 1
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("codex-monitor", "test-reader")
        assert lease is not None
        assert service.get_message(lease.delivery.message_id).channel_id == channel_id
        body = service.read_delivery_body(
            lease.delivery.delivery_id, worker_id="test-reader", fence_token=lease.fence_token,
        )
        assert "monitor-pages-stale" in body
        assert service.acknowledge_delivery(
            lease.delivery.delivery_id, worker_id="test-reader", fence_token=lease.fence_token,
        ).state == "acknowledged"
    published = now
    # Rewriting a cached response with age zero must not make an old collection fresh.
    assert tick().cases_resolved == 0
    snapshot["collected_at"] = published.isoformat()
    pages = snapshot["pages"]
    snapshot["pages"] = {}
    assert tick().cases_resolved == 0
    snapshot["pages"] = pages
    assert tick().cases_resolved == 1
    with AuthorityService(root=plane) as service:
        assert service.claim_next_delivery("codex-monitor", "test-reader") is None
    assert not owner.sent
