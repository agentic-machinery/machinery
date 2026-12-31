"""Synthetic GoatCounter responses exercised through the Monitor scrape."""

import json
from email.message import Message
from io import BytesIO
from queue import Queue
from threading import Event, Thread, current_thread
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
from lu_machinery.api.snapshot_collector import _collect_prometheus_metrics


def _samples(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    return _goatcounter_samples(response.text)


def _goatcounter_samples(text):
    return {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for family in text_string_to_metric_families(text)
        for sample in family.samples
        if sample.name.startswith("lu_goatcounter_")
    }


def _expected(errors=None, counts=None, *, age=None, last_error=None):
    samples = {("lu_goatcounter_collection_success", ()): float(counts is not None)}
    for reason in ("rate_limited", "upstream", "missing_data"):
        samples["lu_goatcounter_collection_errors_total", (("reason", reason),)] = (errors or {}).get(reason, 0)
    if counts is not None:
        samples["lu_goatcounter_visitors", ()], samples["lu_goatcounter_event_visitors", ()] = counts
    if age is not None:
        samples["lu_goatcounter_snapshot_age_seconds", ()] = age
    if last_error is not None:
        samples["lu_goatcounter_last_error", (("reason", last_error),)] = 1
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
    workers = Queue()

    def open_response(self, request):
        workers.put(current_thread())
        return https_open(request)

    monkeypatch.setattr(HTTPSHandler, "https_open", open_response)
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(goatcounter_prometheus, "monotonic", clock)
    middleware = PrometheusMetricsMiddleware(fixture_context(tmp_path))

    def join_refresh():
        worker = workers.get(timeout=5)
        worker.join(timeout=5)
        assert not worker.is_alive()
        middleware.snapshot.refresh()

    def refresh():
        middleware.snapshot.refresh()
        join_refresh()

    app = FastAPI()
    app.get("/probe")(lambda: {"ok": True})
    return TestClient(middleware.wrap(app)), middleware, https_open, clock, refresh, join_refresh


def test_aggregate_counts_misreported(exporter, monkeypatch, tmp_path):
    client, _, https_open, _, refresh, _ = exporter
    https_open.return_value = _response(
        200,
        b'{"total":42,"total_events":7,"total_utc":99,"stats":[{"day":"2026-01-01","daily":18}]}',
    )
    refresh()
    assert _samples(client) == _expected(counts=(42, 7), age=0)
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
    client, middleware, https_open, clock, refresh, join_refresh = exporter
    entered = Event()
    release = Event()
    responses = iter((
        _response(200, b'{"total":12,"total_events":2}'),
        _response(429, X_Rate_Limit_Reset="120"),
        _response(429, X_Rate_Limit_Reset="999999999"),
        _response(200, b'{"total":0,"total_events":0}'),
    ))

    def respond(_request):
        if https_open.call_count == 2:
            entered.set()
            assert release.wait(5)
        return next(responses)

    https_open.side_effect = respond
    assert client.get("/probe").status_code == 200
    refresh()
    assert _samples(client) == _expected(counts=(12, 2), age=0)
    assert client.get("/probe").status_code == 200
    clock.return_value = 60
    published = Event()

    def write_snapshot():
        middleware.snapshot.refresh()
        published.set()

    writer = Thread(target=write_snapshot, daemon=True)
    writer.start()
    try:
        assert entered.wait(5)
        assert published.wait(1)
        assert _samples(client) == _expected(age=60)
        scrape = client.get("/metrics", params={"name[]": "monitor_http_requests_total"})
        assert 'monitor_http_requests_total{method="GET",route="/probe",status="2xx"} 2.0' in scrape.text
        middleware.snapshot.refresh()
        assert https_open.call_count == 2
    finally:
        release.set()
        writer.join(timeout=5)
        assert not writer.is_alive()
        join_refresh()

    assert _samples(client) == _expected({"rate_limited": 1}, age=60, last_error="rate_limited")
    clock.return_value = 179
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 1}, age=179, last_error="rate_limited")
    assert https_open.call_count == 2
    clock.return_value = 180
    refresh()
    assert _samples(client) == _expected({"rate_limited": 2}, age=180, last_error="rate_limited")
    clock.return_value = 3779
    middleware.snapshot.refresh()
    assert _samples(client) == _expected({"rate_limited": 2}, age=3779, last_error="rate_limited")
    assert https_open.call_count == 3
    clock.return_value = 3780
    refresh()
    assert _samples(client) == _expected({"rate_limited": 2}, counts=(0, 0), age=0)


def test_missing_data_read_as_zero_traffic(exporter):
    client, _, https_open, clock, refresh, _ = exporter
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
        refresh()
        assert _samples(client) == _expected({"missing_data": attempt}, last_error="missing_data")

    for failures, response in enumerate(
        (
            _response(503, b'{"total":0,"total_events":0}'),
            _response(302, Location="https://other.example.invalid/"),
        ),
        start=1,
    ):
        clock.return_value += 60
        https_open.return_value = response
        refresh()
        assert _samples(client) == _expected({"missing_data": len(missing), "upstream": failures}, last_error="upstream")
    assert https_open.call_count == len(missing) + 2


def test_snapshot_tick_loses_completed_observation(exporter, tmp_path):
    client, _, https_open, clock, refresh, _ = exporter
    https_open.return_value = _response(
        200,
        b'{"total":42,"total_events":7,"stats":[{"day":"2026-01-01","daily":18},{"day":"2026-01-03","daily":0}]}',
    )
    refresh()
    assert _samples(client) == _expected(counts=(42, 7), age=0)
    clock.return_value = 45
    for body in _collect_prometheus_metrics(fixture_context(tmp_path)):
        assert _goatcounter_samples(body.decode()) == _expected(counts=(42, 7), age=45)
    https_open.assert_called_once()


def test_cached_counts_survive_expiry_or_cross_configurations(exporter, monkeypatch):
    client, _, https_open, clock, refresh, _ = exporter
    collector = goatcounter_prometheus.GoatCounterCollector.from_env()
    https_open.side_effect = (
        _response(200, b'{"total":42,"total_events":7,"stats":[{"day":"2026-01-01","daily":18}]}'),
        _response(429, X_Rate_Limit_Reset="120"),
        _response(200, b'{"total":2,"total_events":0,"stats":[{"day":"2026-01-04","daily":2}]}'),
    )
    refresh()
    assert _samples(client) == _expected(counts=(42, 7), age=0)
    for key, value in (("LU_GOATCOUNTER_SITE_URL", "https://different.example.invalid"),
                       ("LU_GOATCOUNTER_API_TOKEN", "another-unit-test-value")):
        with monkeypatch.context() as changed:
            changed.setenv(key, value)
            other = goatcounter_prometheus.GoatCounterCollector.from_env()
            assert other._observation().current_counts(clock()) is None
    clock.return_value = 60
    assert collector._observation().current_counts(clock()) is None
    https_open.assert_called_once()
    refresh()
    assert collector._observation().current_counts(clock()) is None
    assert _samples(client) == _expected({"rate_limited": 1}, age=60, last_error="rate_limited")
    clock.return_value = 180
    refresh()
    assert _samples(client) == _expected({"rate_limited": 1}, counts=(2, 0), age=0)
    assert https_open.call_count == 3


def test_bad_or_missing_stats_do_not_suppress_valid_aggregates(exporter):
    client, _, https_open, clock, refresh, _ = exporter
    day = {"day": "2026-01-01", "daily": 1}
    bad = [
        None, {}, {"day": "2026-02-29", "daily": 1}, {"day": "20260102", "daily": 1},
        {**day, "daily": 2}, *({"day": "2026-01-02", "daily": n} for n in (True, -1, 2**63, 1.5, "1")),
    ]
    https_open.return_value = _response(200, b'{"total":1,"total_events":0,"stats":[{"day":"2026-01-01","daily":1}]}')
    refresh()
    assert _samples(client) == _expected(counts=(1, 0), age=0)
    for i, stats in enumerate((None, [], {}, *([day, row] for row in bad)), start=1):
        clock.return_value = i * 60
        payload = {"total": 42, "total_events": 7}
        if stats is not None:
            payload["stats"] = stats
        https_open.return_value = _response(200, json.dumps(payload).encode())
        refresh()
        assert _samples(client) == _expected(counts=(42, 7), age=0)
        assert https_open.call_count == i + 1


def test_visitor_history_uses_dashboard_days_and_keeps_real_zero(monkeypatch):
    """A retained sample stays eligible until the dashboard cutoff, even after a source failure."""
    from datetime import UTC, datetime
    from urllib.parse import parse_qs

    now = datetime(2026, 3, 3, 13, 30, tzinfo=UTC)
    first, last = 1771286400, 1772409600  # Feb 17 through Mar 2 UTC
    series = [
        {"metric": {"site": "kube_dojo"}, "values": [[first, "32"], [last, "0"]]},
        {"metric": {"site": "learn_ukrainian"}, "values": [[last, "17"]]},
        {"metric": {"site": "other"}, "values": [[last, "98"]]},
    ]
    reply = {"status": "success", "data": {"resultType": "matrix", "result": series}}
    connect = Mock()
    monkeypatch.setattr(goatcounter_prometheus, "HTTPConnection", connect)
    connection = connect.return_value
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(reply).encode()
    assert goatcounter_prometheus.visitor_history(now) == {
        "kd": {"2026-02-17": 32, "2026-03-02": 0}, "lu": {"2026-03-02": 17},
    }
    assert connect.call_args.args == ("127.0.0.1", 9092) and 0 < connect.call_args.kwargs["timeout"] <= 2
    method, url = connection.request.call_args.args
    path, query = url.split("?")
    assert (method, path) == ("GET", "/api/v1/query_range")
    assert parse_qs(query) == {
        "start": [str(first)], "end": [str(last)], "step": ["86400"],
        "query": ['last_over_time((goatcounter_visitors_daily{site=~"kube_dojo|learn_ukrainian"} unless on() '
                  '(goatcounter_textfile_scraped_unixtime < time() - 1 - (time() - 1) % 86400))[23h:15m] offset -2d)'],
    }
    assert 0 < response.read.call_args.args[0] <= 262145
    connection.close.assert_called_once()


def test_visitor_history_never_fills_stale_invalid_or_ambiguous_points(monkeypatch):
    """Absent samples, malformed counts, non-day timestamps and duplicate series must supply no number."""
    from datetime import UTC, datetime

    now = datetime(2026, 3, 3, tzinfo=UTC)
    last = 1772409600
    series = {"metric": {"site": "kube_dojo"}, "values": [[last, "9"]]}
    connection = Mock()
    monkeypatch.setattr(goatcounter_prometheus, "HTTPConnection", lambda *_a, **_kw: connection)
    response = connection.getresponse.return_value
    response.status = 200
    for result in ([], [series, series], [{**series, "values": [[last, "9"], [last, "0"]]}],
                   *([{**series, "values": [point]}] for point in (
                       [last + 1, "2"], [last + 86400, "2"], [last, "-1"], [last, "1.5"], [last, "NaN"],
                       [last, True], [last, "9007199254740993"], [last], None))):
        response.read.return_value = json.dumps({"status": "success", "data": {"resultType": "matrix", "result": result}}).encode()
        assert not goatcounter_prometheus.visitor_history(now), result
    for bad in (b"{", b'{"status":"error"}', b"[" * 5000):
        response.read.return_value = bad
        assert not goatcounter_prometheus.visitor_history(now)
    valid = json.dumps({"status": "success", "data": {"resultType": "matrix", "result": [series]}}).encode()
    response.read.return_value = valid + b" " * 262145
    assert not goatcounter_prometheus.visitor_history(now)
    response.read.return_value = valid
    response.status = 302
    assert not goatcounter_prometheus.visitor_history(now)
    connection.request.side_effect = TimeoutError
    assert not goatcounter_prometheus.visitor_history(now)
