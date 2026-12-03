"""Route labels on the Monitor HTTP metrics.

Defect class: two routes with the same suffix share a label, or a path
parameter leaks into the label.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from lu_machinery.api import model_stats_router, subscriptions
from lu_machinery.api.main import _route_template, create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import ProductContribution

# A value that must never become a route label. It is a path parameter on
# two mounts of ``/tasks/{task_id}`` and on two mounts of ``/{path:path}``.
_LEAK = "route-label-leak-9f3c"

# Five requests. Two pairs share a suffix; the fifth does not.
_REQUESTS = (
    ("/api/delegate/tasks/" + _LEAK, "/api/delegate/tasks/{task_id}"),
    ("/api/coordination/tasks/" + _LEAK, "/api/coordination/tasks/{task_id}"),
    ("/artifacts/" + _LEAK, "/artifacts/{path:path}"),
    ("/files/" + _LEAK, "/files/{path:path}"),
    ("/api/health", "/api/health"),
)


@asynccontextmanager
async def _no_lifespan(_app: FastAPI) -> Iterator[None]:
    """Skip the production lifespan. It warms live services."""
    yield


def _sample(body: str, name: str, route: str) -> str:
    """The counter or histogram-count line for one GET route label."""
    return f'{name}{{method="GET",route="{route}",status='


def test_route_label_is_full_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: two routes with the same suffix share a label, or a path parameter leaks into the label."""
    read_subscriptions = Mock(return_value={})
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", read_subscriptions)
    monkeypatch.setattr(model_stats_router, "cached_snapshot", lambda _ctx: None)
    app = create_app(fixture_context(tmp_path), lifespan=_no_lifespan, product=ProductContribution())
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 503  # no snapshot until the explicit refresh
        read_subscriptions.assert_not_called()
        for path, _template in _REQUESTS:
            client.get(path)
        # An unknown path matches the catch-all template, not its own text.
        raw_path = "/opsec-raw-path-should-not-be-labelled"
        missing = client.get(raw_path)
        assert missing.status_code == 404
        app.state.metrics_snapshot.refresh()
        reads = read_subscriptions.call_count
        assert reads > 0
        response = client.get("/metrics", headers={"Accept": "application/openmetrics-text"})
        filtered = client.get("/metrics", params={"name[]": "monitor_http_request_duration_seconds_count"})
        assert response.status_code == filtered.status_code == 200
        assert response.headers["Content-Type"] == filtered.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        assert [line for line in filtered.text.splitlines() if not line.startswith("#")] == [
            line for line in response.text.splitlines() if line.startswith("monitor_http_request_duration_seconds_count{")
        ]
        assert read_subscriptions.call_count == reads
        body = response.text

    assert _LEAK not in body
    assert raw_path not in body
    for _path, template in _REQUESTS:
        # One request, one series. A shared suffix would add both into one sample.
        for metric in (
            "monitor_http_requests_total",
            "monitor_http_request_duration_seconds_count",
        ):
            lines = [sample for sample in body.splitlines() if sample.startswith(_sample(body, metric, template))]
            assert len(lines) == 1 and lines[0].endswith(" 1.0"), lines

    # The collapsed suffixes are not labels. ``route="/tasks/{task_id}"`` is not
    # a prefix of the full template's label, because the value is quoted.
    assert 'route="/tasks/{task_id}"' not in body
    assert 'route="/{path:path}"' in body  # the unknown path's catch-all, once
    catch_all = [
        sample
        for sample in body.splitlines()
        if sample.startswith('monitor_http_requests_total{method="GET",route="/{path:path}",status=')
    ]
    assert len(catch_all) == 1 and catch_all[0].endswith(" 1.0"), catch_all

    # No matched template: one fixed label, not the request path.
    assert _route_template({"type": "http", "method": "GET", "path": "/" + _LEAK}) == "unmatched"
    assert _route_template({"type": "http", "method": "GET", "path": "/metrics"}) == "/metrics"


def test_metrics_exports_monitor_process_resident_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the Monitor process has no resident-memory series."""
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", dict)
    monkeypatch.setattr(model_stats_router, "cached_snapshot", lambda _ctx: None)
    app = create_app(fixture_context(tmp_path), lifespan=_no_lifespan, product=ProductContribution())
    rss_name = "monitor_process_resident_memory_bytes"
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        app.state.metrics_snapshot.refresh()
        scrape = client.get("/metrics")
        filtered = client.get("/metrics", params={"name[]": rss_name})
        forwarded = client.get("/metrics", headers={"Forwarded": "for=192.0.2.1"})
        forwarded_filtered = client.get("/metrics", params={"name[]": rss_name}, headers={"X-Forwarded-Proto": "http"})
    assert scrape.status_code == filtered.status_code == 200
    rss = next(family for family in text_string_to_metric_families(scrape.text) if family.name == rss_name)
    assert rss.type == "gauge"
    assert len(rss.samples) == 1
    assert rss.samples[0].labels == {}
    assert rss.samples[0].value > 0
    assert [family.samples for family in text_string_to_metric_families(filtered.text)] == [rss.samples]
    assert forwarded.status_code == forwarded_filtered.status_code == 200
    assert rss_name not in forwarded.text
    assert forwarded_filtered.text == ""


def test_health_answers_under_saturation_and_slow_events_name_route_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: /api/health shares the request slots, and slow-request events publish callers' raw paths.

    The events are served on ``/api/health``; a path parameter there carries a
    caller's identifier, so only the matched template may be recorded.
    """
    from lu_machinery.api import resilience

    monkeypatch.setenv("API_SLOW_REQUEST_MS", "0")
    resilience.reset_resilience_stats_for_tests()
    app = create_app(fixture_context(tmp_path), lifespan=_no_lifespan, product=ProductContribution())
    client = TestClient(app)
    try:
        for path, _template in _REQUESTS[:2]:
            client.get(path)
        recorded = [event["path"] for event in resilience.get_resilience_snapshot()["recent_slow_requests"]]
        assert recorded == [template for _path, template in _REQUESTS[:2]]

        monkeypatch.setenv("API_MAX_CONCURRENCY", "1")
        assert resilience._limiter.try_acquire(1)
        try:
            assert client.get("/api/delegate/tasks/" + _LEAK).status_code == 503
            health = client.get("/api/health")
        finally:
            resilience._limiter.release()
        assert health.status_code == 200
        assert _LEAK not in health.text
    finally:
        resilience.reset_resilience_stats_for_tests()
