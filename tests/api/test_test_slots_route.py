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
    base_keys = {"alertname", "title", "meaning", "next_step", "subject", "owner", "severity", "starts_at"}
    mark_keys = {"needs_owner", "down_for_owner", "own_check"}
    assert all(base_keys <= set(row) <= (base_keys | mark_keys) for row in body["alerts"])
    assert all(row[mark] is True for row in body["alerts"] for mark in mark_keys if mark in row)
    by_name = {}
    for row in body["alerts"]:
        by_name.setdefault(row["alertname"], []).append(row)
    unknown = by_name["UnrecognizedAlert"][0]
    assert (unknown["title"], unknown["meaning"], unknown["next_step"], unknown["subject"], unknown["owner"]) == (
        None, None, None, None, None
    )
    assert not (mark_keys & set(unknown))
    # Without PR visibility confirmation, a public-registry repo stays unconfirmed rather than claiming private.
    assert by_name["ApprovedNotLanded30m"][0]["subject"] == "a repository (visibility not confirmed yet)"
    assert by_name["ApprovedNotLanded30m"][0]["owner"] == "CTO"
    # A pool or tool subject is the fixed label; an unlisted string states its kind without echoing, wrong type is dropped.
    assert [row["subject"] for row in by_name["SubscriptionPoolRunsOutBeforeReset"]] == [
        "Claude b",
        "a subscription pool (name not listed)",
    ]
    assert by_name["CliHealthBehind"][0]["subject"] == "AGY"
    assert by_name["UsagePoolRestored"][0]["subject"] is None
    assert by_name["UsagePoolReadingStale"][0]["subject"] == "Codex a"
    assert by_name["PROpenOver60m"][0]["title"] and by_name["PROpenOver60m"][0]["next_step"]
    assert body["stale_after_s"] == 60.0
    assert "leak" not in response.text and "ForeignAlert" not in response.text

    rule_names = (Path(__file__).parent / "fixtures" / "alert_rule_names.txt").read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(rule_names) == len(set(rule_names)) == 167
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


def test_alert_copy_and_owners_map_to_fleet_areas_from_config() -> None:
    """Defect class: alert owners drift from Fleet page area names, stay parsed from prose,
    or fabricate an owner for an unrecognized alert."""
    from lu_machinery.api import ops_router, session_streams_router

    assert not hasattr(ops_router, "alert_owner_role")
    assert not hasattr(ops_router, "_ALERT_OWNERS")

    roster = session_streams_router._coordinator_roster()
    assert roster is not None and session_streams_router._expected_coordinators(roster)
    fleet_areas = {"CTO", *(spec["name"] for spec in roster.values())}

    copy = ops_router.alert_copy("TokenDataStale")
    assert copy is not None
    title, meaning, next_step, _subject, _marks = ops_router._ALERT_TEXT["TokenDataStale"]
    assert (copy["title"], copy["meaning"], copy["next_step"]) == (title, meaning, next_step)
    assert copy["owner"] == "Monitor: API and pages"
    assert not ({"needs_owner", "down_for_owner", "own_check"} & set(copy))
    public_site = ops_router.alert_copy("PublicSiteDown")
    assert public_site is not None and public_site["owner"] == "CTO" and public_site.get("down_for_owner") is True
    assert "needs_owner" not in public_site and "own_check" not in public_site
    for door_name in ("DoorDown", "DoorWrongKey"):
        door = ops_router.alert_copy(door_name)
        assert door is not None and door["owner"] == "CTO"
        assert not ({"needs_owner", "down_for_owner", "own_check"} & set(door))
    signed_out = ops_router.alert_copy("CliHealthSignedOut")
    assert signed_out is not None and signed_out.get("needs_owner") is True
    assert ops_router.alert_owner("PRNeedsOwner") == "CTO"
    assert ops_router.alert_owner("SecretAgeUnknown") == "Servers and security"
    assert ops_router.alert_copy("NotARealAlert") is None
    assert ops_router.alert_owner("UnrecognizedAlert") is None

    for name in ops_router._ALERT_TEXT:
        owner = ops_router.alert_owner(name)
        assert owner in fleet_areas, f"{name} owner {owner!r} is not a Fleet area"


def test_alerts_fifteen_warnings_show_subject_owner_next_step_age_and_dedup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-01): firing warnings omit subjects/owners or double-count one fact from two exporters."""
    from datetime import UTC, datetime

    from lu_machinery.api import git_hygiene_router, ops_router
    from lu_machinery.api.state_helpers import cache_invalidate, cache_set

    ctx = client.app.state.ctx
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    cache_invalidate()
    cache_set(git_hygiene_router._pull_requests_cache_key(ctx), {
        "observed_at": now,
        "repositories": [
            {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "ok", "private": False, "pull_requests": []},
            {"key": "kubedojo-labs", "repository": "kube-dojo/kubedojo-labs", "status": "ok", "private": False, "pull_requests": []},
            {"key": "kube-dojo", "repository": "kube-dojo/kube-dojo.github.io", "status": "ok", "private": False, "pull_requests": []},
            {"key": "infra-private", "repository": "agentic-machinery/machinery-infra", "status": "ok", "private": True, "pull_requests": []},
        ],
    })
    raw_alerts = [
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "kubedojo-labs"}, "annotations": {}, "startsAt": "2030-01-06T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "public"}, "annotations": {}, "startsAt": "2030-01-07T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "infra-private"}, "annotations": {}, "startsAt": "2030-01-08T00:00:00Z", "status": {"state": "active"}},
        # Same TempRootBytesHigh fact measured by two different exporters -> must count once, keeping earliest start & highest severity.
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "critical", "host": "server-1", "job": "exp-a", "instance": "10.0.0.1:9100"}, "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": "server-1", "job": "exp-b", "instance": "10.0.0.1:9101"}, "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": "github"}, "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": "lu-cto-watch.service"}, "annotations": {}, "startsAt": "2030-01-08T04:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryOverLimit", "severity": "warning", "category": "worker_scratch", "host": "server-1"}, "annotations": {}, "startsAt": "2030-01-08T05:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusIncomplete", "severity": "warning", "reason": "unmeasured_over_tolerance", "host": "server-2"}, "annotations": {}, "startsAt": "2030-01-08T06:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "HostCheckFailed", "severity": "warning", "host": "server-2"}, "annotations": {}, "startsAt": "2030-01-08T07:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CleanupJobStale", "severity": "warning", "unit": "learn-ukrainian-git-maintenance.timer", "host": "server-1"}, "annotations": {}, "startsAt": "2030-01-08T08:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning", "unit": "learn-ukrainian-worktree-gc.service", "host": "server-1"}, "annotations": {}, "startsAt": "2030-01-08T09:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "BackupSuccessOverdue", "severity": "warning", "host": "server-1"}, "annotations": {}, "startsAt": "2030-01-08T10:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "PRBacklogRising3Days", "severity": "warning", "repo": "kube-dojo"}, "annotations": {}, "startsAt": "2030-01-08T11:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "TokenDataStale", "severity": "warning"}, "annotations": {}, "startsAt": "2030-01-08T12:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "Watchdog", "severity": "none"}, "annotations": {}, "startsAt": "2030-01-01T00:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)

    resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    rows = resp.json()["alerts"]
    # 15 firing warnings -> 14 unique facts (duplicate TempRootBytesHigh counted once).
    assert len(rows) == 14
    assert all(r["owner"] and r["next_step"] and r["starts_at"] for r in rows)
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        by_name.setdefault(row["alertname"], []).append(row)
    assert [r["subject"] for r in by_name["SecurityAlertsOpen"]] == ["kubedojo-labs", "Learn Ukrainian", "a private repository"]
    assert "infra-private" not in resp.text and "machinery-infra" not in resp.text
    assert len(by_name["TempRootBytesHigh"]) == 1
    assert by_name["TempRootBytesHigh"][0]["subject"] == "server-1"
    assert by_name["TempRootBytesHigh"][0]["severity"] == "critical"
    assert by_name["TempRootBytesHigh"][0]["starts_at"] == "2030-01-08T01:00:00Z"
    assert by_name["ScorecardSourceDown"][0]["subject"] == "GitHub"
    assert by_name["CtoWatchCheckFailing"][0]["subject"] == "lu-cto-watch"
    assert by_name["DiskCensusCategoryOverLimit"][0]["subject"] == "Worker scratch on server-1"
    assert by_name["DiskCensusIncomplete"][0]["subject"] == "unmeasured over tolerance on server-2"
    assert by_name["HostCheckFailed"][0]["subject"] == "server-2"
    assert by_name["CleanupJobStale"][0]["subject"] == "learn-ukrainian-git-maintenance on server-1"
    assert by_name["SystemdUnitFailed"][0]["subject"] == "learn-ukrainian-worktree-gc on server-1"
    assert by_name["BackupSuccessOverdue"][0]["subject"] == "server-1"
    assert by_name["PRBacklogRising3Days"][0]["subject"] == "KubeDojo"
    assert by_name["TokenDataStale"][0]["subject"] is None


def test_alerts_resolve_five_missing_live_subjects_and_unit_suffix_rule(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-01): real live label sets (scorecard source, bare unit, secret age reasons,
    critical incident alertname, disk census categories) yield no subject or raw snake_case."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate

    raw_alerts = [
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": "operator_orders"},
         "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        # Bare unit and .service suffix from two exporters refer to the same unit.
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": "lu-stale-pr-watch",
                    "job": "exp-a", "instance": "10.0.0.1:9100"},
         "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": "lu-stale-pr-watch.service",
                    "job": "exp-b", "instance": "10.0.0.1:9101"},
         "annotations": {}, "startsAt": "2030-01-08T02:05:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretAgeUnknown", "severity": "warning", "reason": "no_ledger",
                    "credential": "private-cred-1"},
         "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretAgeUnknown", "severity": "warning", "reason": "unreadable_meta",
                    "credential": "private-cred-2"},
         "annotations": {}, "startsAt": "2030-01-08T04:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "CliHealthSignedOut"},
         "annotations": {}, "startsAt": "2030-01-08T05:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryGrowth", "severity": "warning",
                    "category": "agent_histories", "host": "server-1"},
         "annotations": {}, "startsAt": "2030-01-08T06:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryOverLimit", "severity": "warning",
                    "category": "logs_telemetry", "host": "server-2"},
         "annotations": {}, "startsAt": "2030-01-08T07:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CleanupJobStale", "severity": "warning",
                    "unit": "learn-ukrainian-git-maintenance.timer", "host": "server-1"},
         "annotations": {}, "startsAt": "2030-01-08T08:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning",
                    "unit": "learn-ukrainian-git-maintenance", "host": "server-1"},
         "annotations": {}, "startsAt": "2030-01-08T09:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)
    cache_invalidate()

    resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    for hidden in ("private-cred-1", "private-cred-2", "operator_orders", "no_ledger", "unreadable_meta",
                   "agent_histories", "logs_telemetry"):
        assert hidden not in resp.text
    rows = resp.json()["alerts"]
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        by_name.setdefault(row["alertname"], []).append(row)
    assert by_name["ScorecardSourceDown"][0]["subject"] == "Operator orders"
    assert [r["subject"] for r in by_name["CtoWatchCheckFailing"]] == ["lu-stale-pr-watch"]
    assert [r["subject"] for r in by_name["SecretAgeUnknown"]] == [
        "no record of its age",
        "its record cannot be read",
    ]
    assert by_name["CtoCriticalIncident"][0]["subject"] == "An account is signed out"
    assert by_name["DiskCensusCategoryGrowth"][0]["subject"] == "Agent histories on server-1"
    assert by_name["DiskCensusCategoryOverLimit"][0]["subject"] == "Logs and telemetry on server-2"
    assert by_name["CleanupJobStale"][0]["subject"] == "learn-ukrainian-git-maintenance on server-1"
    assert by_name["SystemdUnitFailed"][0]["subject"] == "learn-ukrainian-git-maintenance on server-1"


def test_alerts_unknown_values_give_kind_not_listed_and_do_not_repeat_value(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-02): unknown label values (including double suffixes, non-service/timer suffixes,
    unknown incidents, or unknown secret reasons) echo raw values or omit what kind of thing they are."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate

    raw_alerts = [
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": "unknown_source_xyz"},
         "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": "unknown-unit-xyz"},
         "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning",
                    "unit": "lu-stale-pr-watch.service.service"},
         "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": "lu-stale-pr-watch.socket"},
         "annotations": {}, "startsAt": "2030-01-08T04:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretAgeUnknown", "severity": "warning", "reason": "unknown_reason_xyz"},
         "annotations": {}, "startsAt": "2030-01-08T05:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "UnknownAlertXyz"},
         "annotations": {}, "startsAt": "2030-01-08T06:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryGrowth", "severity": "warning", "category": "unknown_cat_xyz"},
         "annotations": {}, "startsAt": "2030-01-08T07:00:00Z", "status": {"state": "active"}},
        # Trimmed guessed values that never occur in real alerts must also stay unlisted.
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": "owner_orders"},
         "annotations": {}, "startsAt": "2030-01-08T08:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryOverLimit", "severity": "warning", "category": "worktrees"},
         "annotations": {}, "startsAt": "2030-01-08T09:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)
    cache_invalidate()

    resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    for forbidden in ("unknown_source_xyz", "unknown-unit-xyz", "lu-stale-pr-watch.service.service",
                      "lu-stale-pr-watch.socket", "unknown_reason_xyz", "UnknownAlertXyz", "unknown_cat_xyz",
                      "owner_orders", "worktrees"):
        assert forbidden not in resp.text
    assert "private" not in resp.text.lower()
    rows = resp.json()["alerts"]
    assert len(rows) == len(raw_alerts)
    assert [row["subject"] for row in rows] == [
        "an alert (name not listed)",
        "a source (name not listed)",
        "a service (name not listed)",
        "a service (name not listed)",
        "a service (name not listed)",
        "a reason (name not listed)",
        "a storage category (name not listed)",
        "a source (name not listed)",
        "a storage category (name not listed)",
    ]


def test_alerts_drop_out_of_set_labels_and_hide_private_repo_from_public_reader(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-02): out-of-set label values echo, or a private repository name leaks to a public reader."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate
    from lu_machinery.telemetry import reader as telemetry_reader

    raw_alerts = [
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "hramatka"}, "annotations": {}, "startsAt": "2030-01-08T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "secret-unknown-repo"}, "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": "prod-01.internal.example"}, "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": "secret-source"}, "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": "secret-unit.service"}, "annotations": {}, "startsAt": "2030-01-08T04:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryOverLimit", "severity": "warning", "category": "/etc/secret", "host": "10.0.0.9"}, "annotations": {}, "startsAt": "2030-01-08T05:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusIncomplete", "severity": "warning", "reason": "secret-reason"}, "annotations": {}, "startsAt": "2030-01-08T06:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretAgeUnknown", "severity": "warning", "credential": "api-secret-key", "host": "server-1"}, "annotations": {}, "startsAt": "2030-01-08T07:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)
    cache_invalidate()

    with telemetry_reader.public_visibility(frozenset({("machinery", "agentic-machinery/machinery")})):
        resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    for forbidden in ("hramatka", "secret-unknown-repo", "prod-01.internal.example", "secret-source",
                      "secret-unit.service", "/etc/secret", "10.0.0.9", "secret-reason", "api-secret-key"):
        assert forbidden not in resp.text
    rows = resp.json()["alerts"]
    sec_subjects = [r["subject"] for r in rows if r["alertname"] == "SecurityAlertsOpen"]
    assert sec_subjects == ["a private repository", "a repository (name not listed)"]
    expected_subjects = {
        "TempRootBytesHigh": "a server (name not listed)",
        "ScorecardSourceDown": "a source (name not listed)",
        "CtoWatchCheckFailing": "a service (name not listed)",
        "DiskCensusCategoryOverLimit": "a storage category (name not listed) on a server (name not listed)",
        "DiskCensusIncomplete": "a reason (name not listed)",
        "SecretAgeUnknown": None,
    }
    for name, expected in expected_subjects.items():
        assert next(r["subject"] for r in rows if r["alertname"] == name) == expected

    # Unreachable Alertmanager still reads as unknown, never as "nothing firing".
    def boom(*_a, **_kw):
        raise OSError("connection refused")

    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", boom)
    cache_invalidate()
    down = client.get("/api/ops/v1/alerts").json()
    assert (down["status"], down["reason_code"], down["alerts"]) == ("unknown", "alertmanager_unreachable", [])

    # Zero-argument _alerts_reading seam used by downstream OPSEC sweep fixtures keeps working.
    monkeypatch.setattr(
        ops_router, "_alerts_reading",
        lambda: {"status": "ok", "reason_code": None, "observed_at": "2030-01-08T00:00:00Z", "heartbeat": True, "alerts": []},
    )
    cache_invalidate()
    seam = client.get("/api/ops/v1/alerts")
    assert seam.status_code == 200 and seam.json()["status"] == "ok"


def test_alerts_preserve_distinct_facts_when_distinguishing_label_is_unlisted_or_unshown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (F2): deduplication collapses distinct alerts whose differentiating label is unlisted or unshown."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate
    from lu_machinery.telemetry import reader as telemetry_reader

    raw_alerts = [
        {"labels": {"alertname": "SecretRotationOverdue", "severity": "warning", "credential": "cred-a"}, "annotations": {}, "startsAt": "2030-01-08T00:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretRotationOverdue", "severity": "warning", "credential": "cred-b"}, "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretRotationOverdue", "severity": "warning", "credential": "cred-c"}, "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "MonitorApiSlowRoute", "severity": "warning", "route": "/api/a"}, "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "MonitorApiSlowRoute", "severity": "warning", "route": "/api/b"}, "annotations": {}, "startsAt": "2030-01-08T04:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning", "host": "server-1", "unit": "unlisted-a.service"}, "annotations": {}, "startsAt": "2030-01-08T05:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning", "host": "server-1", "unit": "unlisted-b.service"}, "annotations": {}, "startsAt": "2030-01-08T06:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "HostCheckFailed", "severity": "warning", "host": "unmapped-a.internal"}, "annotations": {}, "startsAt": "2030-01-08T07:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "HostCheckFailed", "severity": "warning", "host": "unmapped-b.internal"}, "annotations": {}, "startsAt": "2030-01-08T08:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "PRNeedsOwner", "severity": "warning", "repo": "kube-dojo", "pr": "101"}, "annotations": {}, "startsAt": "2030-01-08T09:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "PRNeedsOwner", "severity": "warning", "repo": "kube-dojo", "pr": "102"}, "annotations": {}, "startsAt": "2030-01-08T10:00:00Z", "status": {"state": "active"}},
        # Same fact from two exporters must still collapse to one row.
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "critical", "host": "server-1", "job": "exp-a", "instance": "10.0.0.1:9100"}, "annotations": {}, "startsAt": "2030-01-08T12:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": "server-1", "job": "exp-b", "instance": "10.0.0.1:9101"}, "annotations": {}, "startsAt": "2030-01-08T11:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)
    cache_invalidate()

    with telemetry_reader.public_visibility(frozenset({("kube-dojo", "kube-dojo/kube-dojo.github.io")})):
        resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    for secret in ("cred-a", "cred-b", "cred-c", "/api/a", "/api/b",
                   "unlisted-a.service", "unlisted-b.service", "unmapped-a.internal", "unmapped-b.internal"):
        assert secret not in resp.text
    rows = resp.json()["alerts"]
    assert len(rows) == 12
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["alertname"]] = counts.get(row["alertname"], 0) + 1
    assert counts == {
        "SecretRotationOverdue": 3,
        "MonitorApiSlowRoute": 2,
        "SystemdUnitFailed": 2,
        "HostCheckFailed": 2,
        "PRNeedsOwner": 2,
        "TempRootBytesHigh": 1,
    }
    assert [r["subject"] for r in rows if r["alertname"] == "SystemdUnitFailed"] == [
        "a service (name not listed) on server-1",
        "a service (name not listed) on server-1",
    ]
    assert [r["subject"] for r in rows if r["alertname"] == "SecretRotationOverdue"] == [None, None, None]


def test_stored_alerts_and_overlapping_reads_mask_revoked_repository(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (F1): stored_alerts or an overlapping cached read leaks a repository name after visibility revocation."""
    from datetime import UTC, datetime

    from lu_machinery.api import git_hygiene_router, ops_router, telemetry_router
    from lu_machinery.api.state_helpers import cache_invalidate, cache_set
    from lu_machinery.telemetry import reader as telemetry_reader

    ctx = client.app.state.ctx
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    pr_key = git_hygiene_router._pull_requests_cache_key(ctx)
    raw_alerts = [
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "kube-dojo"}, "annotations": {}, "startsAt": "2030-01-08T00:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)

    def set_repo_public(is_public: bool) -> None:
        cache_set(pr_key, {
            "observed_at": now,
            "repositories": [
                {"key": "kube-dojo", "repository": "kube-dojo/kube-dojo.github.io", "status": "ok",
                 "private": not is_public, "pull_requests": []},
            ],
        })

    cache_invalidate()
    set_repo_public(True)
    # Warm cache while kube-dojo is confirmed public.
    first = client.get("/api/ops/v1/alerts")
    assert first.status_code == 200 and first.json()["alerts"][0]["subject"] == "KubeDojo"

    # Revoke via scoped public_visibility: stored_alerts and telemetry_router.monitor_readings must mask it
    # without falsely calling a public-registry repository "private".
    with telemetry_reader.public_visibility(frozenset()):
        stored = ops_router.stored_alerts(ctx)
        assert stored is not None
        assert stored["alerts"][0]["subject"] == "a repository (visibility not confirmed yet)"
        readings = telemetry_router.monitor_readings(ctx, public=True)
        assert readings.alerts["alerts"][0]["subject"] == "a repository (visibility not confirmed yet)"
        assert "KubeDojo" not in json.dumps(readings.alerts)

    # Revoke in the PR cache: stored_alerts and firing_alerts must mask the still-cached reading.
    set_repo_public(False)
    stored_after = ops_router.stored_alerts(ctx)
    assert stored_after is not None
    assert stored_after["alerts"][0]["subject"] == "a repository (visibility not confirmed yet)"
    second = client.get("/api/ops/v1/alerts")
    assert second.status_code == 200
    assert second.json()["alerts"][0]["subject"] == "a repository (visibility not confirmed yet)"

    # Overlapping in-flight read started before revocation finishes after revocation: must still mask.
    cache_invalidate()
    set_repo_public(True)
    real_read = ops_router._read_alerts_with_visibility

    def slow_read_revoked_midflight(confirmed: frozenset[tuple[str, str]]) -> dict:
        result = real_read(confirmed)
        set_repo_public(False)  # Visibility revoked before the in-flight read returns.
        return result

    monkeypatch.setattr(ops_router, "_read_alerts_with_visibility", slow_read_revoked_midflight)
    raced = client.get("/api/ops/v1/alerts")
    followup = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert raced.status_code == 200
    assert raced.json()["alerts"][0]["subject"] == "a repository (visibility not confirmed yet)"
    assert followup.status_code == 200
    assert followup.json()["alerts"][0]["subject"] == "a repository (visibility not confirmed yet)"


def test_alerts_live_cases_units_exported_host_dedup_and_unconfirmed_public_repos(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-01): owner-orders-digest or packaged unit loses subject, two jobs differing in
    job/exported_host double-count TempRootBytesHigh, or unconfirmed public repos claim to be private."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate
    from lu_machinery.telemetry import reader as telemetry_reader

    raw_alerts = [
        # Case 1: learn-ukrainian-owner-orders-digest and a wheel-packaged unit (not hand-listed in alert_owners.yaml).
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning",
                    "unit": "learn-ukrainian-owner-orders-digest.service"},
         "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning",
                    "unit": "learn-ukrainian-tmp-sweep.service", "host": "server-1"},
         "annotations": {}, "startsAt": "2030-01-08T01:05:00Z", "status": {"state": "active"}},
        # Case 2: same server reported by two jobs differing only in job and exported_host -> join, keeping older start.
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": "server-1",
                    "job": "node-exporter", "exported_host": "raw-box-private-01"},
         "annotations": {}, "startsAt": "2030-01-08T02:30:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": "server-1",
                    "job": "alloy-host"},
         "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        # Two different causes on the same server must remain two rows.
        {"labels": {"alertname": "DiskAlmostFull", "severity": "warning", "host": "server-1", "mountpoint": "/"},
         "annotations": {}, "startsAt": "2030-01-08T02:10:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskAlmostFull", "severity": "warning", "host": "server-1", "mountpoint": "/data"},
         "annotations": {}, "startsAt": "2030-01-08T02:20:00Z", "status": {"state": "active"}},
        # exported_host naming a different known server must not collapse into server-1.
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": "server-1",
                    "job": "relay-job", "exported_host": "server-2"},
         "annotations": {}, "startsAt": "2030-01-08T02:40:00Z", "status": {"state": "active"}},
        # Case 3: two public repositories before restart visibility confirmation, plus one known private repo.
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "machinery"},
         "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "public"},
         "annotations": {}, "startsAt": "2030-01-08T03:10:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": "infra-private"},
         "annotations": {}, "startsAt": "2030-01-08T03:20:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)

    # Before visibility confirmation (cold start after restart): public repos are unconfirmed, never "private".
    cache_invalidate()
    with telemetry_reader.public_visibility(frozenset()):
        cold = client.get("/api/ops/v1/alerts")
    assert cold.status_code == 200
    for hidden in ("raw-box-private-01", "machinery", "Learn Ukrainian", "infra-private", "machinery-infra"):
        assert hidden not in cold.text
    by_name: dict[str, list[dict]] = {}
    for row in cold.json()["alerts"]:
        by_name.setdefault(row["alertname"], []).append(row)
    assert [r["subject"] for r in by_name["SystemdUnitFailed"]] == [
        "learn-ukrainian-owner-orders-digest",
        "learn-ukrainian-tmp-sweep on server-1",
    ]
    # Two jobs on server-1 merged to one (keeping older 02:00:00Z start); distinct exported_host=server-2 stayed separate.
    assert [(r["subject"], r["starts_at"]) for r in by_name["TempRootBytesHigh"]] == [
        ("server-1", "2030-01-08T02:00:00Z"),
        ("server-1", "2030-01-08T02:40:00Z"),
    ]
    assert len(by_name["DiskAlmostFull"]) == 2
    assert [r["subject"] for r in by_name["SecurityAlertsOpen"]] == [
        "a repository (visibility not confirmed yet)",
        "a repository (visibility not confirmed yet)",
        "a private repository",
    ]

    # Once visibility is confirmed, the two public repositories are named while the private one stays masked.
    cache_invalidate()
    with telemetry_reader.public_visibility(frozenset({
        ("machinery", "agentic-machinery/machinery"),
        ("public", "learn-ukrainian/learn-ukrainian.github.io"),
    })):
        warm = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert warm.status_code == 200
    assert "infra-private" not in warm.text
    assert "machinery-infra" not in warm.text
    warm_sec = [r["subject"] for r in warm.json()["alerts"] if r["alertname"] == "SecurityAlertsOpen"]
    assert warm_sec == ["machinery", "Learn Ukrainian", "a private repository"]


def test_alerts_unlisted_private_names_never_appear_anywhere_in_answer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-02): an unlisted private name leaks into the alerts response or is falsely called private."""
    from lu_machinery.api import ops_router
    from lu_machinery.api.state_helpers import cache_invalidate

    secrets = {
        "unit": "priv-unit-sentinel-99.service",
        "repo": "priv-repo-sentinel-99",
        "host": "priv-host-sentinel-99.internal",
        "exported_host": "priv-exported-sentinel-99.internal",
        "source": "priv-source-sentinel-99",
        "category": "priv-category-sentinel-99",
        "reason": "priv-reason-sentinel-99",
        "pool": "priv-pool-sentinel-99",
        "cli": "priv-cli-sentinel-99",
        "incident": "PrivIncidentSentinel99",
    }
    raw_alerts = [
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning", "unit": secrets["unit"]},
         "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": secrets["repo"]},
         "annotations": {}, "startsAt": "2030-01-08T02:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": secrets["host"],
                    "exported_host": secrets["exported_host"]},
         "annotations": {}, "startsAt": "2030-01-08T03:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": secrets["source"]},
         "annotations": {}, "startsAt": "2030-01-08T04:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryOverLimit", "severity": "warning", "category": secrets["category"]},
         "annotations": {}, "startsAt": "2030-01-08T05:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SecretAgeUnknown", "severity": "warning", "reason": secrets["reason"]},
         "annotations": {}, "startsAt": "2030-01-08T06:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "SubscriptionPoolRunsOutBeforeReset", "severity": "warning", "pool": secrets["pool"]},
         "annotations": {}, "startsAt": "2030-01-08T07:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CliHealthBehind", "severity": "warning", "cli": secrets["cli"]},
         "annotations": {}, "startsAt": "2030-01-08T08:00:00Z", "status": {"state": "active"}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": secrets["incident"]},
         "annotations": {}, "startsAt": "2030-01-08T09:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)
    cache_invalidate()

    resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    for token in secrets.values():
        assert token not in resp.text
        assert token.removesuffix(".service") not in resp.text
    assert "private" not in resp.text.lower()
    rows = resp.json()["alerts"]
    assert [row["subject"] for row in rows] == [
        "an alert (name not listed)",
        "a service (name not listed)",
        "a repository (name not listed)",
        "a server (name not listed)",
        "a source (name not listed)",
        "a storage category (name not listed)",
        "a reason (name not listed)",
        "a subscription pool (name not listed)",
        "a tool (name not listed)",
    ]


def test_packaged_systemd_units_and_alert_rule_unit_check_prevent_drift(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a packaged systemd unit (including targets) or a unit named in an alert rule escapes
    ops_router or signals validate --private-rule, or malformed rule entries pass silently."""
    from lu_machinery.api.state_helpers import cache_invalidate
    from lu_machinery.signals import cli as signals_cli

    repo_root = Path(__file__).resolve().parents[2]

    # Packaged loopback target resolves in ops_router as well as being covered by the directory scan (F4).
    raw_target = [
        {"labels": {"alertname": "SystemdUnitFailed", "severity": "warning",
                    "unit": "learn-ukrainian-loopback.target"},
         "annotations": {}, "startsAt": "2030-01-08T01:00:00Z", "status": {"state": "active"}},
    ]
    conn = SimpleNamespace(request=lambda *_a, **_kw: None, close=lambda: None,
                           getresponse=lambda: SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_target).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_a, **_kw: conn)
    cache_invalidate()
    resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    assert resp.json()["alerts"][0]["subject"] == "learn-ukrainian-loopback.target"

    # Supported production audit entry point (`lu_machinery.signals validate --private-rule`) enforces unit coverage
    # across packaged systemd directories and private Prometheus alert rule files (F1, F2).
    clean_rules = tmp_path / "clean-rules.yml"
    clean_rules.write_text(
        "groups:\n"
        "  - name: units\n"
        "    rules:\n"
        "      - record: job:systemd:failed\n"
        '        expr: node_systemd_unit_state{name="recording-only-unit.service",state="failed"} == 1\n'
        "      - alert: SystemdUnitFailed\n"
        '        expr: node_systemd_unit_state{name=~"(learn-ukrainian-owner-orders-digest|learn-ukrainian-tmp-sweep)\\\\.(service|timer)",state="failed"} == 1\n'
        "        labels:\n"
        '          unit: "{{ $labels.name }}"\n'
        "      - alert: SystemdUnitCrashLooping\n"
        '        expr: node_systemd_unit_state{name=~"learn-ukrainian-.*\\\\.service"} == 1\n',
        encoding="utf-8",
    )
    rc_clean = signals_cli.main(["validate", "--repo-root", str(repo_root), "--private-rule", str(clean_rules), "--json"])
    clean_payload = json.loads(capsys.readouterr().out)
    assert rc_clean == 0
    assert clean_payload["coverage"]["ok"] is True
    assert clean_payload["coverage"]["errors"] == []

    # Unlisted units (regex alternation, dotted literal label, dotted exact matcher, single-quoted, backtick) fail validate.
    missing_rules = tmp_path / "missing-units.yml"
    missing_rules.write_text(
        "groups:\n"
        "  - name: units\n"
        "    rules:\n"
        "      - alert: SystemdUnitFailed\n"
        '        expr: node_systemd_unit_state{name=~"(learn-ukrainian-owner-orders-digest|brand-new-missing-unit)\\\\.(service|timer)",state="failed"} == 1\n'
        "      - alert: SystemdUnitFailed\n"
        "        expr: up == 0\n"
        "        labels:\n"
        "          unit: example.agent.service\n"
        "      - alert: SystemdUnitFailed\n"
        '        expr: node_systemd_unit_state{name="exact.dotted.service"} == 1\n'
        "      - alert: SystemdUnitFailed\n"
        "        expr: node_systemd_unit_state{name='single-quoted-job.service'} == 1\n"
        "      - alert: CleanupJobStale\n"
        "        expr: lu_cleanup_age{unit=`backtick-job.timer`} > 1\n",
        encoding="utf-8",
    )
    rc_missing = signals_cli.main(["validate", "--repo-root", str(repo_root), "--private-rule", str(missing_rules), "--json"])
    missing_payload = json.loads(capsys.readouterr().out)
    assert rc_missing == 1
    assert missing_payload["coverage"]["errors"] == [
        "unlisted_alert_unit:backtick-job",
        "unlisted_alert_unit:brand-new-missing-unit",
        "unlisted_alert_unit:exact.dotted",
        "unlisted_alert_unit:example.agent",
        "unlisted_alert_unit:single-quoted-job",
    ]

    # Malformed rule entries, invalid UTF-8, and invalid YAML dates fail closed into unreadable_inputs (F3).
    null_rule = tmp_path / "null-rule.yml"
    null_rule.write_text("groups:\n  - name: g\n    rules: [null]\n", encoding="utf-8")
    list_unit = tmp_path / "list-unit.yml"
    list_unit.write_text(
        "groups:\n  - name: g\n    rules:\n      - alert: SystemdUnitFailed\n        expr: up == 0\n        labels:\n          unit: [a, b]\n",
        encoding="utf-8",
    )
    rc_bad = signals_cli.main([
        "validate", "--repo-root", str(repo_root),
        "--private-rule", str(null_rule), "--private-rule", str(list_unit), "--json",
    ])
    bad_payload = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert any("null-rule.yml: groups[0].rules[0]" in msg for msg in bad_payload["coverage"]["unreadable_inputs"])
    assert any("list-unit.yml: groups[0].rules[0]: 'labels.unit'" in msg for msg in bad_payload["coverage"]["unreadable_inputs"])

    bad_utf8 = tmp_path / "bad-utf8.yml"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    bad_date = tmp_path / "bad-date.yml"
    bad_date.write_text("groups: [2026-02-31]\n", encoding="utf-8")
    _, unreadable_boundary = ops_router.missing_alert_units(rule_files=[bad_utf8, bad_date, tmp_path / "absent.yml"])
    assert len(unreadable_boundary) == 3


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


def test_alert_table_uses_owner_words_within_length_limits() -> None:
    """Defect class (AC-02): an alert title exceeds 45 chars, meaning exceeds 90 chars, uses internal
    jargon, carries an unknown mark, or keeps a retired T3 Code row in _ALERT_TEXT."""
    import re

    banned = (
        "lane", "operator", "timer", "unit", "collector", "telemetry", "probe", "scrape",
        "WAL", "replica", "census", "textfile", "listener", "runner", "merge queue", "pool",
    )
    banned_re = re.compile(r"\b(?:" + "|".join(re.escape(w) + r"s?" for w in banned) + r")\b", re.IGNORECASE)
    valid_marks = {"needs_owner", "down_for_owner", "own_check"}
    retired_t3 = {
        "T3CentreAlarmsProbeFailed", "T3CentreBindingMismatch", "T3CentreConnectDown",
        "T3CentreFrequentRestarts", "T3CentreMemoryHigh", "T3CentreUnresponsive",
        "T3CentreWorktreesOverBudget",
    }

    assert not (retired_t3 & set(ops_router._ALERT_TEXT))
    for name, (title, meaning, next_step, _subject, marks) in ops_router._ALERT_TEXT.items():
        assert 1 <= len(title) <= 45, f"{name} title too long ({len(title)}): {title!r}"
        assert 1 <= len(meaning) <= 90, f"{name} meaning too long ({len(meaning)}): {meaning!r}"
        assert next_step, f"{name} missing next_step"
        assert not banned_re.search(title), f"{name} title uses banned word: {title!r}"
        assert not banned_re.search(meaning), f"{name} meaning uses banned word: {meaning!r}"
        assert set(marks) <= valid_marks and len(marks) == len(set(marks)), f"{name} invalid marks: {marks!r}"


def test_cto_critical_incident_suppression_marks_and_public_site_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (AC-03): CtoCriticalIncident duplicates an active or silenced alert instead of being
    omitted, hides an undeterminable subject, drops owner marks, or mishandles PublicSiteDown sites."""
    from datetime import UTC, datetime

    from lu_machinery.api import orient_steering
    from lu_machinery.api.state_helpers import cache_invalidate

    now_dt = datetime(2030, 1, 8, 12, 0, tzinfo=UTC)
    now_iso = "2030-01-08T11:59:50Z"
    seen_paths: list[str] = []
    raw_alerts = [
        # Subject is active in the same list -> CtoCriticalIncident must be left out.
        {"labels": {"alertname": "CliHealthSignedOut", "severity": "critical", "cli": "codex"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "CliHealthSignedOut"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        # Subject is silenced -> silenced alert not emitted AND its CtoCriticalIncident must be left out.
        {"labels": {"alertname": "TeacherApiProbeDown", "severity": "critical"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "suppressed", "silencedBy": ["silence-1"]}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "TeacherApiProbeDown"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        # Suppressed without silence (inhibited only) does NOT count as silenced -> stays visible.
        {"labels": {"alertname": "LuApiProbeDown", "severity": "critical"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "suppressed", "silencedBy": []}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "LuApiProbeDown"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        # Subject cannot be determined (missing incident label) -> stays visible.
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        # PublicSiteDown: two sites are two entries; unlisted name never leaks.
        {"labels": {"alertname": "PublicSiteDown", "severity": "critical", "name": "learn-ukrainian"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        {"labels": {"alertname": "PublicSiteDown", "severity": "critical", "name": "kube-dojo"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        {"labels": {"alertname": "PublicSiteDown", "severity": "critical", "name": "secret-site.example"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        # own_check, unmarked, and retired T3 Code alert (falls back to UnrecognizedAlert with no marks).
        {"labels": {"alertname": "AlloyScrapeDown", "severity": "warning"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        {"labels": {"alertname": "DiskAlmostFull", "severity": "warning", "host": "server-1"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        {"labels": {"alertname": "T3CentreUnresponsive", "severity": "warning"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
    ]

    class Conn:
        def __init__(self, *_a, **_kw):
            pass

        def request(self, _method, path, **_kw):
            seen_paths.append(path)

        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda _n: json.dumps(raw_alerts).encode())

        def close(self):
            pass

    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", Conn)
    cache_invalidate()
    resp = client.get("/api/ops/v1/alerts")
    assert resp.status_code == 200
    assert seen_paths and "silenced=true" in seen_paths[0] and "inhibited=true" in seen_paths[0]
    assert "secret-site.example" not in resp.text and "T3CentreUnresponsive" not in resp.text

    rows = resp.json()["alerts"]
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        by_name.setdefault(row["alertname"], []).append(row)

    # Silenced TeacherApiProbeDown is not emitted; its and active CliHealthSignedOut's CtoCriticalIncident are omitted.
    assert "TeacherApiProbeDown" not in by_name
    assert [r["subject"] for r in by_name["CtoCriticalIncident"]] == ["The Monitor is not answering", None]

    # PublicSiteDown: two known sites + one unlisted fallback, owner CTO, down_for_owner only.
    assert [r["subject"] for r in by_name["PublicSiteDown"]] == [
        "Learn Ukrainian", "KubeDojo", "a site (name not listed)",
    ]
    for row in by_name["PublicSiteDown"]:
        assert row["owner"] == "CTO" and row["down_for_owner"] is True
        assert "needs_owner" not in row and "own_check" not in row

    # Marks: true or absent; unknown / retired alert has none.
    assert by_name["CliHealthSignedOut"][0]["needs_owner"] is True
    assert "down_for_owner" not in by_name["CliHealthSignedOut"][0]
    assert "own_check" not in by_name["CliHealthSignedOut"][0]
    assert by_name["AlloyScrapeDown"][0]["own_check"] is True
    assert "needs_owner" not in by_name["AlloyScrapeDown"][0]
    assert "down_for_owner" not in by_name["AlloyScrapeDown"][0]
    for mark in ("needs_owner", "down_for_owner", "own_check"):
        assert mark not in by_name["DiskAlmostFull"][0]
        assert mark not in by_name["UnrecognizedAlert"][0]
    assert by_name["UnrecognizedAlert"][0]["title"] is None

    # Brief projection reads the cached reading and keeps the same marks and CtoCriticalIncident suppression.
    brief = orient_steering.build_brief(client.app.state.ctx, now=now_dt)
    brief_by_name = {item["alertname"]: item for item in brief["machinery"]["alerts"]["items"]}
    assert brief_by_name["CliHealthSignedOut"]["needs_owner"] is True
    assert "down_for_owner" not in brief_by_name["CliHealthSignedOut"]
    assert brief_by_name["PublicSiteDown"]["down_for_owner"] is True
    assert brief_by_name["PublicSiteDown"]["subjects"] == ["Learn Ukrainian", "KubeDojo", "a site (name not listed)"]
    assert brief_by_name["AlloyScrapeDown"]["own_check"] is True
    assert "needs_owner" not in brief_by_name["DiskAlmostFull"]
    assert "own_check" not in brief_by_name["UnrecognizedAlert"]
    assert brief_by_name["CtoCriticalIncident"]["count"] == 2
    assert brief_by_name["CtoCriticalIncident"]["subjects"] == ["The Monitor is not answering"]
    cache_invalidate()


def test_silenced_and_inhibited_target_keeps_cto_critical_incident_suppressed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (PR #4180 F3): querying Alertmanager with inhibited=false hides a target alert that is both
    silenced and inhibited, leaving its CtoCriticalIncident visible, or drops the silencedBy check so an
    inhibited-only target wrongly suppresses CtoCriticalIncident."""
    from urllib.parse import parse_qs, urlsplit

    from lu_machinery.api.state_helpers import cache_invalidate

    now_iso = "2030-01-08T11:59:50Z"
    all_alerts = [
        # Both silenced and inhibited: must be returned by the query and suppress its CtoCriticalIncident.
        {"labels": {"alertname": "TeacherApiProbeDown", "severity": "critical"},
         "annotations": {}, "startsAt": now_iso,
         "status": {"state": "suppressed", "silencedBy": ["silence-1"], "inhibitedBy": ["inhibit-1"]}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "TeacherApiProbeDown"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
        # Inhibited only (not silenced): must NOT be emitted and must NOT suppress its CtoCriticalIncident.
        {"labels": {"alertname": "LuApiProbeDown", "severity": "critical"},
         "annotations": {}, "startsAt": now_iso,
         "status": {"state": "suppressed", "silencedBy": [], "inhibitedBy": ["inhibit-2"]}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": "LuApiProbeDown"},
         "annotations": {}, "startsAt": now_iso, "status": {"state": "active"}},
    ]

    class FilteringAlertmanager:
        def __init__(self, *_a, **_kw):
            self._filtered: list[dict] = []

        def request(self, _method, path, **_kw):
            qs = parse_qs(urlsplit(path).query)
            want_active = qs.get("active", ["true"])[0].lower() == "true"
            want_silenced = qs.get("silenced", ["true"])[0].lower() == "true"
            want_inhibited = qs.get("inhibited", ["true"])[0].lower() == "true"
            self._filtered = [
                alert for alert in all_alerts
                if not (
                    (not want_active and alert["status"].get("state") == "active")
                    or (not want_silenced and bool(alert["status"].get("silencedBy")))
                    or (not want_inhibited and bool(alert["status"].get("inhibitedBy")))
                )
            ]

        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda _n: json.dumps(self._filtered).encode())

        def close(self):
            pass

    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", FilteringAlertmanager)
    cache_invalidate()
    resp = client.get("/api/ops/v1/alerts")
    cache_invalidate()
    assert resp.status_code == 200
    rows = resp.json()["alerts"]
    assert [row["alertname"] for row in rows] == ["CtoCriticalIncident"]
    assert [row["subject"] for row in rows] == ["The Monitor is not answering"]
