"""Synthetic GoatCounter responses exercised through the Monitor scrape."""

from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from lu_machinery.api import goatcounter_prometheus
from lu_machinery.api.main import PrometheusMetricsMiddleware
from lu_machinery.api.monitor_context import fixture_context


def _samples(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    return {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for family in text_string_to_metric_families(response.text)
        for sample in family.samples
        if sample.name.startswith("lu_goatcounter_")
    }


def _expected(errors=None, counts=None):
    samples = {("lu_goatcounter_collection_success", ()): float(counts is not None)}
    for reason in ("rate_limited", "upstream", "missing_data"):
        samples["lu_goatcounter_collection_errors_total", (("reason", reason),)] = (errors or {}).get(reason, 0)
    if counts is not None:
        samples["lu_goatcounter_visitors", ()], samples["lu_goatcounter_event_visitors", ()] = counts
    return samples


def _response(status, body=b"", reset=""):
    response = Mock(status=status)
    response.read.return_value = body
    response.getheader.return_value = reset
    return response


@pytest.fixture
def exporter(monkeypatch, tmp_path):
    monkeypatch.setenv("LU_GOATCOUNTER_SITE_URL", "https://analytics.example.invalid")
    monkeypatch.setenv("LU_GOATCOUNTER_API_TOKEN", "unit-test-value")
    connection = Mock()
    connect = Mock(return_value=connection)
    monkeypatch.setattr(goatcounter_prometheus, "HTTPSConnection", connect)
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(goatcounter_prometheus, "monotonic", clock)
    middleware = PrometheusMetricsMiddleware(fixture_context(tmp_path))
    return TestClient(middleware.wrap(FastAPI())), middleware, connection, clock


def test_aggregate_counts_misreported(exporter, monkeypatch, tmp_path):
    client, middleware, connection, _ = exporter
    connection.getresponse.return_value = _response(
        200, b'{"total":42,"total_events":7,"total_utc":99,"stats":[{"day":"2026-01-01","daily":18}]}',
    )
    middleware.snapshot.refresh()
    assert _samples(client) == _expected(counts=(42, 7))
    connection.request.assert_called_once_with(
        "GET", "/api/v0/stats/total",
        headers={"Authorization": "Bearer unit-test-value", "Content-Type": "application/json"},
    )

    monkeypatch.delenv("LU_GOATCOUNTER_API_TOKEN")
    monkeypatch.delenv("LU_GOATCOUNTER_SITE_URL")
    disabled = PrometheusMetricsMiddleware(fixture_context(tmp_path))
    disabled.snapshot.refresh()
    assert _samples(TestClient(disabled.wrap(FastAPI()))) == {}
    assert connection.request.call_count == 1


def test_rate_limiting_read_as_zero_traffic(exporter):
    client, middleware, connection, clock = exporter
    connection.getresponse.side_effect = [
        _response(200, b'{"total":12,"total_events":2}'), _response(429, reset="120"),
        _response(200, b'{"total":0,"total_events":0}'),
    ]
    middleware.snapshot.refresh()
    assert _samples(client) == _expected(counts=(12, 2))
    clock.return_value = 60
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 1})
    clock.return_value = 179
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 1})
    assert connection.request.call_count == 2
    clock.return_value = 180
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 1}, counts=(0, 0))


def test_missing_data_read_as_zero_traffic(exporter):
    client, middleware, connection, clock = exporter
    for attempt, body in enumerate((b'{}', b'{"total":4}', b'{"total":true,"total_events":0}', b'['), start=1):
        clock.return_value = attempt * 60
        connection.getresponse.return_value = _response(200, body)
        middleware.snapshot.refresh()
        assert _samples(client) == _expected({"missing_data": attempt})

    clock.return_value += 60
    connection.getresponse.return_value = _response(503, b'{"total":0,"total_events":0}')
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"missing_data": attempt, "upstream": 1})
