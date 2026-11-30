"""Synthetic GoatCounter responses exercised through the Monitor scrape."""

from email.message import Message
from io import BytesIO
from unittest.mock import Mock
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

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


def _response(status, body=b"", **headers):
    message = Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    response = addinfourl(BytesIO(body), message, "https://analytics.example.invalid", status)
    response.msg = "synthetic response"
    return response


@pytest.fixture
def exporter(monkeypatch, tmp_path):
    monkeypatch.setenv("LU_GOATCOUNTER_SITE_URL", "https://analytics.example.invalid")
    monkeypatch.setenv("LU_GOATCOUNTER_API_TOKEN", "unit-test-value")
    https_open = Mock()
    monkeypatch.setattr(HTTPSHandler, "https_open", https_open)
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(goatcounter_prometheus, "monotonic", clock)
    middleware = PrometheusMetricsMiddleware(fixture_context(tmp_path))
    return TestClient(middleware.wrap(FastAPI())), middleware, https_open, clock


def test_aggregate_counts_misreported(exporter, monkeypatch, tmp_path):
    client, middleware, https_open, _ = exporter
    https_open.return_value = _response(
        200,
        b'{"total":42,"total_events":7,"total_utc":99,"stats":[{"day":"2026-01-01","daily":18}]}',
    )
    middleware.snapshot.refresh()
    assert _samples(client) == _expected(counts=(42, 7))
    https_open.assert_called_once()
    request = https_open.call_args.args[0]
    assert request.get_method() == "GET"
    assert request.full_url == "https://analytics.example.invalid/api/v0/stats/total"
    assert request.get_header("Authorization") == "Bearer unit-test-value"
    assert request.get_header("Content-type") == "application/json"

    monkeypatch.delenv("LU_GOATCOUNTER_API_TOKEN")
    monkeypatch.delenv("LU_GOATCOUNTER_SITE_URL")
    disabled = PrometheusMetricsMiddleware(fixture_context(tmp_path))
    disabled.snapshot.refresh()
    assert _samples(TestClient(disabled.wrap(FastAPI()))) == {}
    assert https_open.call_count == 1


def test_rate_limiting_read_as_zero_traffic(exporter):
    client, middleware, https_open, clock = exporter
    https_open.side_effect = [
        _response(200, b'{"total":12,"total_events":2}'),
        _response(429, X_Rate_Limit_Reset="120"),
        _response(429, X_Rate_Limit_Reset="999999999"),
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
    assert https_open.call_count == 2
    clock.return_value = 180
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 2})
    clock.return_value = 3779
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 2})
    assert https_open.call_count == 3
    clock.return_value = 3780
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 2}, counts=(0, 0))


def test_missing_data_read_as_zero_traffic(exporter):
    client, middleware, https_open, clock = exporter
    missing = (
        b"{}",
        b'{"total":4}',
        b'{"total":true,"total_events":0}',
        b"[",
        b'{"total":4,"total_events":0,"stats":' + b"[" * 50_000 + b"]" * 50_000 + b"}",
    )
    for attempt, body in enumerate(missing, start=1):
        clock.return_value = attempt * 60
        https_open.return_value = _response(200, body)
        middleware.snapshot.refresh()
        assert _samples(client) == _expected({"missing_data": attempt})

    for failures, response in enumerate(
        (
            _response(503, b'{"total":0,"total_events":0}'),
            _response(302, Location="https://other.example.invalid/"),
        ),
        start=1,
    ):
        clock.return_value += 60
        https_open.return_value = response
        middleware.snapshot.refresh()
        assert _samples(client) == _expected({"missing_data": len(missing), "upstream": failures})
    assert https_open.call_count == len(missing) + 2
