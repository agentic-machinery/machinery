"""``GET /api/ops/v1/test-slots``: the host test-slot pool, read-only and path-free (#10662)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import ops_router
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.ops_router import router
from lu_machinery.common import test_slots
from lu_machinery.dispatcher import placement

ROUTE = "/api/ops/v1/test-slots"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.DIR_ENV, str(tmp_path / "pool"))
    monkeypatch.setenv(test_slots.COUNT_ENV, "3")
    monkeypatch.delenv(test_slots.HOLDER_ENV, raising=False)
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: SimpleNamespace(servers={}))
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(router, prefix="/api/ops")
    return TestClient(app)


def test_route_reports_holders_by_task_without_paths(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(test_slots.TASK_ENV, "impl-7")
    with test_slots.acquire(2, kind="gate"):
        response = client.get(ROUTE)
    assert response.status_code == 200
    payload = response.json()
    assert payload["schema"] == "test-slots.status.v1" and payload["enabled"] is True
    assert payload["observed_at"].endswith("Z")
    assert payload["age_s"] == 0.0
    assert payload["requested_at"].endswith("Z")
    assert (payload["pool_size"], payload["slots_in_use"], payload["slots_free"]) == (3, 2, 1)
    assert payload["queue_depth"] == 0
    assert payload["release_queue_depth"] == 0
    [holder] = payload["holders"]
    assert (holder["task_id"], holder["kind"], holder["priority"], holder["slots"], holder["pid"]) == (
        "impl-7", "gate", "normal", 2, os.getpid()
    )
    assert str(tmp_path) not in json.dumps(payload) and "/" not in json.dumps(payload)
    assert client.get(ROUTE).json()["slots_in_use"] == 0


def test_route_reports_a_missing_or_disabled_pool_without_creating_it(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    payload = client.get(ROUTE).json()
    assert (payload["enabled"], payload["pool_exists"], payload["queue_depth"]) == (True, False, 0)
    monkeypatch.setenv(test_slots.ENABLE_ENV, "off")
    assert client.get(ROUTE).json()["enabled"] is False
    monkeypatch.setenv(test_slots.ENABLE_ENV, "maybe")
    broken = client.get(ROUTE)
    assert broken.status_code == 200
    failed = broken.json()
    assert failed["error"]["reason"] == "invalid_configuration"
    # A failed observation has no source freshness; the request time is separate.
    assert failed["observed_at"] is None
    assert failed["age_s"] is None
    assert failed["requested_at"].endswith("Z")
    assert not (tmp_path / "pool").exists()


def test_alerts_route_emits_only_allowlisted_fields(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: host or scrape labels leak, or an authored rule name collapses to UnrecognizedAlert."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate

    alerts = [
        {"labels": {"alertname": "ApprovedNotLanded30m", "severity": "warning", "owner_lane": "cto",
                    "instance": "leak-instance:9100", "job": "leak-job", "repo": "public"},
         "annotations": {"summary": "An approved PR has not merged", "action": "Land it", "runbook": "leak-runbook"},
         "startsAt": "2030-01-02T00:00:00Z", "status": {"state": "active"},
         "generatorURL": "http://leak-host:9090/graph", "fingerprint": "leak-fingerprint",
         "receivers": [{"name": "leak-receiver"}]},
        {"labels": {"alertname": "PROpenOver60m", "severity": "warning"}, "annotations": {},
         "startsAt": "2030-01-03T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SubscriptionPoolRunsOutBeforeReset", "severity": "warning", "pool": "claude:b"}, "annotations": {},
         "startsAt": "2030-01-04T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SubscriptionPoolRunsOutBeforeReset", "severity": "warning", "pool": "leak-pool"}, "annotations": {},
         "startsAt": "2030-01-04T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CliHealthBehind", "severity": "warning", "cli": "agy", "name": "leak-name"}, "annotations": {},
         "startsAt": "2030-01-04T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "UsagePoolRestored", "severity": "info", "pool": ["leak-pool"]}, "annotations": {},
         "startsAt": "2030-01-04T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "UsagePoolReadingStale", "severity": "warning", "pool": "codex-a"}, "annotations": {},
         "startsAt": "2030-01-06T00:00:00Z", "status": {"state": "active"}},
        # Whole-second start times drop the fraction, so a string sort puts .5 before the whole second.
        {"labels": {"alertname": "CertExpirySoon", "severity": "warning"}, "annotations": {},
         "startsAt": "2030-01-06T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskAlmostFull", "severity": "warning"}, "annotations": {},
         "startsAt": "2030-01-06T00:00:00.5Z", "status": {"state": "active"}},
        # A date-only or absent start must sort beside real timestamps, never fail the route.
        {"labels": {"alertname": "DiskCritical", "severity": "warning"}, "annotations": {},
         "startsAt": "2030-01-06", "status": {"state": "active"}},
        {"labels": {"alertname": "LuPaceStale", "severity": "warning"}, "annotations": {},
         "status": {"state": "active"}},
        {"labels": {"alertname": "MonitorApiSlowRoute", "severity": "warning", "route": "/api/orient"}, "annotations": {},
         "startsAt": "2030-01-05T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "ForeignAlert", "severity": "warning"}, "annotations": {},
         "startsAt": "2030-01-01T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "Watchdog", "severity": "none"}, "annotations": {},
         "startsAt": "2030-01-01T00:00:00Z", "status": {"state": "active"}},
    ]

    class Response:
        status = 200

        def read(self, _limit):
            return json.dumps(alerts).encode()

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", Connection)
    cache_invalidate()
    response = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["heartbeat"] is True
    # Problems oldest first, then information; the unlisted name is never echoed.
    assert [row["alertname"] for row in body["alerts"]] == [
        "UnrecognizedAlert", "ApprovedNotLanded30m", "PROpenOver60m",
        "SubscriptionPoolRunsOutBeforeReset", "SubscriptionPoolRunsOutBeforeReset", "CliHealthBehind",
        "MonitorApiSlowRoute", "UsagePoolReadingStale", "CertExpirySoon", "DiskCritical", "DiskAlmostFull", "LuPaceStale",
        "UsagePoolRestored",
    ]
    assert all(set(row) == {"alertname", "title", "meaning", "next_step", "subject", "severity", "starts_at"}
               for row in body["alerts"])
    by_name = {}
    for row in body["alerts"]:
        by_name.setdefault(row["alertname"], []).append(row)
    unknown = by_name["UnrecognizedAlert"][0]
    assert (unknown["title"], unknown["meaning"], unknown["next_step"], unknown["subject"]) == (None, None, None, None)
    # A pool or tool subject is the fixed label; a value outside its set or of the wrong type is dropped.
    assert [row["subject"] for row in by_name["SubscriptionPoolRunsOutBeforeReset"]] == ["Claude b", None]
    assert by_name["CliHealthBehind"][0]["subject"] == "AGY"
    assert by_name["UsagePoolRestored"][0]["subject"] is None
    assert by_name["UsagePoolReadingStale"][0]["subject"] == "Codex a"
    assert by_name["PROpenOver60m"][0]["title"] and by_name["PROpenOver60m"][0]["next_step"]
    assert body["stale_after_s"] == 60.0
    assert "leak" not in response.text and "ForeignAlert" not in response.text

    rule_names = (Path(__file__).parent / "fixtures" / "alert_rule_names.txt").read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(rule_names) == len(set(rule_names)) == 132
    names = [name.replace("*", "Example") for name in rule_names]
    names.append("StateRootDiskGrowthPrivateSuffix")
    alerts[:] = [
        {"labels": {"alertname": name, "severity": "warning"}, "status": {"state": "active"},
         "annotations": {}}
        for name in names
    ]
    response = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["heartbeat"] is True
    expected_names = (set(rule_names) - {"Watchdog", "StateRootDiskGrowth*"}) | {"StateRootDiskGrowth"}
    by_name = {}
    for row in body["alerts"]:
        by_name.setdefault(row["alertname"], []).append(row)
    assert set(by_name) == expected_names
    assert len(body["alerts"]) == len(names) - 1
    assert all(row[field] for row in body["alerts"] for field in ("title", "meaning", "next_step"))
    [secret_age] = by_name["SecretAgeUnknown"]
    assert secret_age["subject"] is None
    first_root, second_root = by_name["StateRootDiskGrowth"]
    assert first_root == second_root
    assert first_root["subject"] is None
    assert "StateRootDiskGrowthExample" not in response.text
    assert "StateRootDiskGrowthPrivateSuffix" not in response.text

    # One malformed item makes the whole reading unknown, never a healthy "nothing firing".
    for bad in ({}, None, {"labels": {"alertname": "X"}}, {"labels": {"alertname": "X"}, "status": {}},
                {"labels": {"alertname": "X"}, "status": {"state": None}},
                {"labels": {"alertname": "X"}, "status": {"state": []}},
                {"labels": {"alertname": "X"}, "status": {"state": {}}},
                {"labels": {"alertname": "X"}, "status": {"state": "active"}, "annotations": None}):
        alerts[:] = [bad]
        cache_invalidate()
        body = client.get("/api/ops/v1/alerts").json()
        assert (body["status"], body["reason_code"], body["alerts"]) == ("unknown", "alertmanager_invalid_response", [])
    cache_invalidate()


def test_alert_copy_and_owner_role_reuse_token_data_stale_text() -> None:
    """Defect class: TokenDataStale copy or responsible role drifts from ops_router._ALERT_TEXT
    or fabricates an owner role for an unrecognized alert."""
    from lu_machinery.api import ops_router

    copy = ops_router.alert_copy("TokenDataStale")
    assert copy is not None
    title, meaning, next_step, _subject = ops_router._ALERT_TEXT["TokenDataStale"]
    assert copy["title"] == title
    assert copy["meaning"] == meaning
    assert copy["next_step"] == next_step
    assert copy["owner"] == "Infrastructure lane"
    assert ops_router.alert_owner_role("PRNeedsOwner") == "CTO"
    assert ops_router.alert_owner_role("SecretAgeUnknown") == "Operator"
    assert ops_router.alert_copy("NotARealAlert") is None
    assert ops_router.alert_owner_role("UnrecognizedAlert") is None


@pytest.mark.parametrize(("unpublishable", "status"), [(None, "ok"), ("Peer_1", "incomplete")])
def test_route_reports_every_placement_server(client: TestClient, monkeypatch, unpublishable, status) -> None:
    """Defect class (#3227): the second server's pool is full or bypassed and the Monitor shows only this host's."""
    counts = {"pool_size": 8, "slots_in_use": 5, "queue_depth": 1}

    def answers(*, timeout: float) -> dict:
        return counts

    def older_release(*, timeout: float) -> dict:
        raise placement.HandsRefused("verb_unknown")

    hands = {"peer-1": SimpleNamespace(test_slots=answers), "peer-2": SimpleNamespace(test_slots=older_release)}
    if unpublishable:
        hands[unpublishable] = SimpleNamespace(test_slots=answers)
    monkeypatch.setattr(placement.PlacementConfiguration, "load",
                        lambda: SimpleNamespace(servers=hands, hands=hands.__getitem__))
    assert client.get(ROUTE).json()["placement_servers"] == {
        "status": status, "servers": {"peer-1": counts, "peer-2": None}}


def test_slow_peer_leaves_time_for_the_next_peer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: one timed-out peer exhausts the route budget before a healthy peer can answer."""
    budget = ops_router.SERVER_SLOTS_TIMEOUT_S
    clock = 0.0
    counts = {"pool_size": 8, "slots_in_use": 0, "queue_depth": 0}
    monkeypatch.setattr(ops_router, "time", SimpleNamespace(monotonic=lambda: clock))

    def times_out(*, timeout: float) -> None:
        nonlocal clock
        assert timeout == budget / 2
        clock += timeout
        raise placement.HandsReplyLost("test_slots")

    def answers(*, timeout: float) -> dict:
        assert timeout == budget / 2
        return counts

    hands = {"peer-1": SimpleNamespace(test_slots=times_out), "peer-2": SimpleNamespace(test_slots=answers)}
    monkeypatch.setattr(placement.PlacementConfiguration, "load",
                        lambda: SimpleNamespace(servers=hands, hands=hands.__getitem__))
    assert client.get(ROUTE).json()["placement_servers"] == {
        "status": "ok", "servers": {"peer-1": None, "peer-2": counts}}
