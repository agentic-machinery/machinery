"""Defect class: unvetted provider values and metadata escape through UI panel APIs."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import (
    comms_router,
    delegate_router,
    git_hygiene_router,
    ops_router,
    runtime_router,
    state_helpers,
    state_router,
)
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.opsec_sanitize import sanitize_text
from lu_machinery.orchestration.fleet_repos import FleetRepo
from tests.opsec_fixtures import TOKEN

STAMP = "2030-01-01T00:00:00Z"
DIRTY = (TOKEN, "/fixture-private/home/config", "account@example.invalid", "host.fixture.invalid",
         "192.0.2.17", "synthetic-token-123456", "private prompt and brief body", "Exception: synthetic failure",
         "X" * 4096)
ROUTES = (
    "/api/delegate/active", "/api/delegate/recent", "/api/runtime/subscriptions",
    "/api/state/routing-budget", "/api/runtime/logins", "/api/git/pull-requests",
    "/api/ops/v1/alerts", "/api/comms/v1/metrics",
)


@pytest.fixture
def panel_client(tmp_path, monkeypatch, synthetic_opsec):
    """All external inputs are synthetic. No provider, GitHub or host probes run."""
    state_helpers.cache_invalidate()
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    for prefix, module in (("delegate", delegate_router), ("runtime", runtime_router),
                           ("state", state_router), ("git", git_hygiene_router),
                           ("ops", ops_router), ("comms", comms_router)):
        app.include_router(module.router, prefix=f"/api/{prefix}")

    async def accounts():
        return {}

    monkeypatch.setattr(state_router, "revalidated_routing_budget_fields", accounts)
    client = TestClient(app)
    yield client, app.state.ctx
    state_helpers.cache_invalidate()


def _local_delegate_client(client):
    return TestClient(client.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def test_monitor_working_now_keeps_workers_without_repository_or_task_identifiers(panel_client, monkeypatch):
    """A project hidden from Monitor must not leak via the home worker payload."""
    client, _ = panel_client
    active = {"total": 1, "tasks": [{
        "repo": "unlisted-raw-project", "task_id": "unlisted-raw-project-task",
        "agent": "codex", "age_s": 12, "model": "gpt-6.1-sol",
    }]}
    monkeypatch.setattr(delegate_router, "_fleet_catalog", lambda: {
        "unlisted": FleetRepo("unlisted", "example/unlisted", "unlisted-raw-project", "public-labs"),
    })
    monkeypatch.setattr(delegate_router, "active_snapshot", lambda _: SimpleNamespace(read=lambda: (active, 0)))

    client = _local_delegate_client(client)
    url = "/api/delegate/active"
    original = client.get(url)
    monitor = client.get(url + "?view=monitor")
    assert monitor.json()["total"] == 1
    assert monitor.json()["tasks"][0]["agent"] == "codex"
    assert monitor.json()["tasks"][0]["age_s"] == 12
    assert "unlisted-raw-project" not in monitor.text
    assert "task_id" not in monitor.text and '"repo"' not in monitor.text
    assert original.json()["tasks"][0]["repo"] == "unlisted-raw-project"
    assert original.json()["tasks"][0]["task_id"] == "unlisted-raw-project-task"
    assert client.get(url).content == original.content


def _inputs(monkeypatch, ctx, dirty):
    task = {"task_id": "unvetted " + dirty, "agent": "codex", "model": "gpt-6.1-sol", "status": "running",
            "observed_model": dirty, "started_at": STAMP, "finished_at": dirty, "duration_s": 17,
            "age_s": 10, "alive": True, "error": dirty, "cli_version": dirty, "run_nonce": dirty,
            "codex_account": dirty, "claude_account": dirty, "research_role": dirty,
            "push_state": dirty, "delivery_pr": dirty, "prompt": dirty, "brief": dirty,
            "worktree_path": dirty, "unknown_new_field": dirty}
    payload = {"total": 1, "tasks": [task], "needs_attention": {"total": 1, "tasks": [task]}}
    snapshot = SimpleNamespace(read=lambda: (payload, 0))
    monkeypatch.setattr(delegate_router, "active_snapshot", lambda _ctx: snapshot)
    monkeypatch.setattr(delegate_router, "recent_snapshot", lambda _ctx: snapshot)
    window = {"status": "ok", "used_pct": 25, "left_pct": 75, "resets_at": STAMP,
              "label": dirty, "reset_description": dirty, "summary": dirty, "reason": dirty,
              "name": dirty, "kind": dirty, "unit": dirty, "source": dirty, "state": dirty,
              "count": 2, "expires_on": dirty, "items": [{"kind": dirty, "count": 2}]}
    account = {"account": "Codex a", "source": "usage_cache", "note": dirty,
               **dict.fromkeys(("weekly", "session", "pace", "credits", "banked_resets", "plan", "reading"), window),
               "extra_windows": [window], "breakdown": [{"label": dirty, "value": dirty}]}
    monkeypatch.setattr(runtime_router.subscriptions, "subscriptions_snapshot", lambda: {
        "generated_at": STAMP, "stale_after_s": 900,
        "sources": {"usage_cache": {"status": "ok", "reason": dirty}, "plan_facts": window},
        "providers": [{"provider": "codex", "label": dirty, "accounts": [account]}], dirty: dirty})
    monkeypatch.setattr(runtime_router.account_logins, "logins_snapshot", lambda: {
        "state": "ok", "read_at": STAMP,
        "accounts": [
            {"account": "Codex a", "provider": dirty, "logged_in": True, "error": dirty,
             "authMethod": dirty, "subscriptionType": dirty, "expires_at": dirty, "email": dirty, "path": dirty},
            {"account": "AGY", "provider": dirty, "logged_in": None, "error": "agy_cli_not_found", "email": dirty},
            {"account": "Grok", "provider": dirty, "logged_in": False, "account_id": dirty, "path": dirty},
        ]})
    monkeypatch.setattr(runtime_router.account_logins, "subscription_ends", lambda: {
        "ends": {"codex_a": {"ends_on": dirty, "ended": True, "private": dirty},
                 "claude_b": {"ends_on": "2030-02-01", "ended": False}, dirty: dirty}, "reason": dirty})

    def budget(**kwargs):
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {"generated_at": STAMP, "agents": {"codex": {
                    "status": "cool", "weekly_cap_usd": 100, "eligible": True,
                    "routing": {"covered_by": ["free full reset"], "credit_models": None},
                    "credit": {"state": "credit_balance_present", "allowed_models": [dirty, "gpt-6.1-sol"]},
                    "codexbar": {"pace_summary": dirty, "windows": {dirty: window}, "source": dirty},
                    "runtime": {"summary_error": dirty, "headroom_reason": dirty, "models_rate_limited": [dirty]},
                    "health": {"last_error": dirty, "error": dirty}, "model": dirty}},
                "api_accounts": {"deepseek": {"total_balance": 2.5, "currency": "USD", "error": dirty,
                                              "auth_error": dirty, "probe_state": dirty, "freshness": dirty}, dirty: window},
                "recommendation": {"primary_agent_for_code": "codex", "rationale": dirty, "warnings": [dirty]},
                "diagnostics": {"stale": False, "data_age_s": 0, "stale_threshold_s": 900},
                "in_flight": {"codex": 1, dirty: 1},
                "ranked_by_headroom": [{"lane": dirty, "status": dirty, "health": {"error": dirty}}]}

    monkeypatch.setattr(state_router, "compute_routing_budget", budget)
    monkeypatch.setattr(state_router, "scan_lane_health", lambda *_args, **_kwargs: {})
    # The test's own registry: the PR row's link follows its first project, not the bundled catalog.
    catalog = {key: FleetRepo(key, f"example-owner/{key}", key, "public-monorepo") for key in ("first", "second", "third")}
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})
    # A creation time, merge, queue, CI or review state outside GitHub's types makes the repository
    # unknown (tested with the PR route), so the unvetted values ride in the free-text fields of a
    # listed PR row.
    node = {"number": 7, "title": dirty, "headRefName": "codex/unvetted " + dirty, "url": "https://github.com/" + dirty,
            "isDraft": False, "createdAt": STAMP, "mergeStateStatus": "CLEAN", "mergeQueueEntry": {"state": "QUEUED", "position": 1},
            "headRefOid": "abc", "headRef": {"target": {"oid": "abc", "statusCheckRollup": {"state": "SUCCESS"},
                                                        "status": {"context": {"state": "SUCCESS"}}}}}
    monkeypatch.setattr(git_hygiene_router.github_client, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps({"data": {f"r{i}": {"nameWithOwner": f"example-owner/{key}", "isPrivate": False,
                   "pullRequests": {"totalCount": 1, "nodes": [node]}} for i, key in enumerate(catalog)}})))
    raw_alerts = [
        {"labels": {"alertname": dirty, "severity": dirty, "owner_lane": dirty, "repo": dirty,
                    "host": dirty, "server": dirty, "source": dirty, "unit": dirty, "category": dirty,
                    "reason": dirty, "incident": dirty,
                    "instance": dirty, "job": dirty}, "annotations": {"summary": dirty, "action": dirty},
         "startsAt": dirty, "status": {"state": "active"}, "generatorURL": dirty},
        {"labels": {"alertname": "SecurityAlertsOpen", "severity": "warning", "repo": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "TempRootBytesHigh", "severity": "warning", "host": dirty, "server": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "ScorecardSourceDown", "severity": "warning", "source": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "CtoWatchCheckFailing", "severity": "warning", "unit": dirty, "source": dirty, "category": dirty, "reason": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusCategoryOverLimit", "severity": "warning", "category": dirty, "host": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "DiskCensusIncomplete", "severity": "warning", "reason": dirty, "host": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "SecretAgeUnknown", "severity": "warning", "reason": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "CtoCriticalIncident", "severity": "critical", "incident": f"incident-{dirty}"},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
        {"labels": {"alertname": "PublicSiteDown", "severity": "critical", "name": dirty},
         "annotations": {}, "startsAt": STAMP, "status": {"state": "active"}},
    ]
    connection = SimpleNamespace(request=lambda *_args, **_kwargs: None, close=lambda: None,
                                 getresponse=lambda: SimpleNamespace(status=200, read=lambda _limit: json.dumps(raw_alerts).encode()))
    monkeypatch.setattr(ops_router.http.client, "HTTPConnection", lambda *_args, **_kwargs: connection)
    metrics = {"deliveries": {"queued": 2, dirty: 3}, "jobs": {dirty: 1}, "requests": {dirty: 2},
               "dead_letters": 1, "db_error": dirty, "source": dirty,
               "failure_lifetime": {"dead_letters": 1, "dead_letters_excluded_cleanup": 2, dirty: 9},
               "failure_windows": {
                   "24h": {
                       "dead_letters": {
                           "total": 1,
                           "by_recipient": {dirty: 1},
                           "by_cause": {"attempts_exhausted": 1, dirty: 2},
                           "excluded_cleanup": {
                               "total": 2,
                               "by_reason": {"recipient_settled": 2, dirty: 5},
                           },
                           "recent": [{
                               "dead_letter_id": dirty,
                               "dead_lettered_at": dirty,
                               "cause": dirty,
                               "recipient": dirty,
                               "state": dirty,
                               "subject_kind": dirty,
                               dirty: dirty,
                           }],
                           "recent_coverage": {
                               "event_set_version": dirty,
                               "reason": dirty,
                               "owner": dirty,
                           },
                       },
                   },
               },
               "latency_seconds": {dirty: dirty, "delivery_dispatch_to_done": {"n": 2, "avg": 3}},
               "store": {"kind": dirty, "reachable": True, "path": dirty}}
    monkeypatch.setattr(comms_router, "_authority_metrics_payload", lambda *_args, **_kwargs: dict(metrics))
    return metrics


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("dirty", DIRTY, ids=("host-token", "path", "email", "host", "ip", "token", "brief", "exception", "oversized"))
def test_panel_response_never_echoes_unvetted_provider_values(panel_client, monkeypatch, route, dirty):
    """Every panel must reject dirty values while still showing real measured data."""
    client, ctx = panel_client
    _inputs(monkeypatch, ctx, dirty)
    if route.startswith("/api/delegate/"):
        client = _local_delegate_client(client)
    response = client.get(route)
    assert response.status_code == 200, response.text
    data = response.json()
    if route.endswith("pull-requests"):
        # A public repository's PR title is public GitHub text: it crosses with only filesystem paths redacted,
        # and one longer than GitHub allows is withheld.
        titles = [row.pop("title") for repo in data["repositories"] for row in repo["pull_requests"]]
        assert titles == [None if len(dirty) > git_hygiene_router.PR_TITLE_MAX else sanitize_text(dirty)] * 3
        assert dirty not in json.dumps(data)
    else:
        assert dirty not in response.text
    if route.startswith("/api/delegate/"):
        assert data["total"] == 1 and data["tasks"][0]["duration_s"] == 17
        assert data["tasks"][0]["model"] == "gpt-6.1-sol"
        assert data["tasks"][0]["task_id"] is None
    elif route.endswith("subscriptions"):
        assert data["providers"][0]["accounts"][0]["weekly"]["left_pct"] == 75
        assert data["providers"][0]["accounts"][0]["weekly"]["reason_code"] == "provider_error"
    elif route.endswith("routing-budget"):
        assert data["api_accounts"]["deepseek"]["total_balance"] == 2.5
        assert data["agents"]["codex"]["weekly_cap_usd"] == 100
        assert data["in_flight"]["codex"] == 1
        assert data["agents"]["codex"]["routing"]["covered_by"] == ["free full reset"]
        assert data["agents"]["codex"]["routing"]["credit_models"] is None
        assert data["agents"]["codex"]["credit"]["allowed_models"] == ["gpt-6.1-sol"]
    elif route.endswith("logins"):
        assert data["accounts"][0]["logged_in"] is True
        assert data["accounts"][0]["reason_code"] == "provider_error"
        assert data["accounts"][1:] == [
            {"account": "AGY", "provider": "agy", "logged_in": None, "reason_code": "agy_cli_not_found"},
            {"account": "Grok", "provider": "grok", "logged_in": False, "reason_code": None},
        ]
        assert data["subscriptions"]["ends"]["codex_a"] == {"ended": True, "ends_on": None}
        assert data["subscriptions"]["ends"]["claude_b"] == {"ended": False, "ends_on": "2030-02-01"}
    elif route.endswith("pull-requests"):
        assert data["repositories"][0]["pull_requests"][0]["number"] == 7
        assert data["repositories"][0]["pull_requests"][0]["url"] == "https://github.com/example-owner/first/pull/7"
    elif route.endswith("alerts"):
        assert data["status"] == "ok" and len(data["alerts"]) == 10
        assert any(row["alertname"] == "UnrecognizedAlert" for row in data["alerts"])
        for row in data["alerts"]:
            if row["alertname"] == "UnrecognizedAlert":
                assert row["subject"] is None
            else:
                assert isinstance(row["subject"], str)
                assert "(name not listed)" in row["subject"]
                assert "private" not in row["subject"].lower()
    else:
        assert data["deliveries"] == {"queued": 2, "unknown": 3}
        dl_window = data["failure_windows"]["24h"]["dead_letters"]
        assert dl_window["by_recipient"] == {"other": 1}
        assert dl_window["by_seat"] == {"other": 1}
        assert dl_window["by_cause"]["attempts_exhausted"] == 1
        assert dl_window["by_cause"]["other"] == 2
        assert dl_window["excluded_cleanup"] == {
            "total": 2, "by_reason": {"expired_by_cleanup": 0, "recipient_settled": 2},
        }
        assert dl_window["recent"] == [{
            "dead_letter_id": None, "dead_lettered_at": None, "cause": "other",
            "recipient": "other", "seat": "other",
            "state": "unknown", "subject_kind": "unknown",
        }]
        assert dl_window["recent_coverage"]["event_set_version"] is None
        assert dl_window["recent_coverage"]["reason"] == "unrecognized_event_id"
        assert dl_window["recent_coverage"]["owner"] == "fleet-comms"


@pytest.mark.parametrize(
    "dirty",
    (TOKEN, "X" * 4096),
    ids=("short-unvetted-token", "oversized-timestamp-guard"),
)
def test_dead_letters_detail_rejects_short_and_oversized_unvetted_values(panel_client, monkeypatch, dirty):
    """Defect class (F8): unvetted short or oversized DB values escape /api/comms/v1/dead-letters instead of collapsing fail-closed."""
    client, ctx = panel_client
    plane_db = ctx.roots.batch_state_dir / "fleet-comms" / "v1" / "comms.sqlite3"
    plane_db.parent.mkdir(parents=True, exist_ok=True)
    plane_db.touch()
    monkeypatch.setattr(comms_router, "_authority_plane_db", lambda _ctx: plane_db)
    monkeypatch.setattr(
        comms_router,
        "collect_dead_letter_events_authority",
        lambda *_args, **_kwargs: {
            "availability": "available",
            "observed_at": STAMP,
            "window": {"since": STAMP, "until": STAMP, "bounds": "[since,until]"},
            "event_set_version": dirty,
            "total": 1,
            "rows": [{
                "dead_letter_id": dirty,
                "dead_lettered_at": dirty,
                "cause": dirty,
                "is_cleanup": False,
                "recipient": dirty,
                "state": dirty,
                "subject_kind": dirty,
                "delivery_id": dirty,
                "message_id": dirty,
                "job_id": dirty,
                "job_kind": dirty,
                dirty: dirty,
            }],
            "excluded_cleanup": {"total": 0, "by_reason": {"expired_by_cleanup": 0, "recipient_settled": 0}},
            "coverage": {"complete": True, "reason": "complete", "owner": "none", "undated_excluded": 0},
        },
    )
    response = client.get("/api/comms/v1/dead-letters")
    assert response.status_code == 200
    assert dirty not in response.text
    data = response.json()
    assert data["event_set_version"] is None
    assert data["total"] == 1
    assert data["dead_letters"] == [{
        "dead_letter_id": None, "dead_lettered_at": None, "cause": "other",
        "is_cleanup": False, "recipient": "other", "seat": "other",
        "state": "unknown", "subject_kind": "unknown",
        "delivery_id": None, "message_id": None, "job_id": None, "job_kind": None,
    }]
    assert data["coverage"]["reason"] == "unrecognized_event_id"
    assert data["coverage"]["owner"] == "fleet-comms"


def test_metrics_optional_model_groups_cannot_echo_dirty_keys(panel_client, monkeypatch):
    """Legacy status keys and optional task identity groups must not carry diagnostics."""
    client, ctx = panel_client
    metrics = _inputs(monkeypatch, ctx, TOKEN)
    monkeypatch.setattr(comms_router, "_authority_metrics_payload", lambda *_args, **_kwargs: metrics)
    monkeypatch.setattr(comms_router, "collect_agent_success", lambda **_kwargs: {
        "tasks": 2, "by_agent": {TOKEN: {"tasks": 1}, "codex": {"tasks": 1}},
        "by_model": {TOKEN: {"tasks": 1}, "gpt-6.1-sol": {"tasks": 1, "success": {"percent": 100}}},
        "review_scores": {"by_author_model": {TOKEN: {"median": 9}}}, "window": {"since": TOKEN}})
    response = client.get("/api/comms/v1/metrics?include_agent_success=true")
    assert response.status_code == 200
    assert TOKEN not in response.text
    assert response.json()["agent_success"]["by_model"]["gpt-6.1-sol"]["success"]["percent"] == 100


def test_panel_metadata_preserves_internal_worktree_guard_and_account_load(panel_client, monkeypatch, tmp_path):
    """Dispatcher-valid API IDs must protect worktrees; prose IDs must be withheld."""
    from io import BytesIO

    from lu_machinery.fleet import capacity_pick
    from lu_machinery.orchestration import worktree_git

    client, _ctx = panel_client
    client = _local_delegate_client(client)
    task_id = "fixture-review-47-r2"
    payload = {"total": 1, "tasks": [{"task_id": task_id, "agent": "codex", "model": "gpt-6.1-sol",
                                    "status": "spawning", "codex_account": "b"}]}
    monkeypatch.setattr(delegate_router, "active_snapshot", lambda _ctx: SimpleNamespace(read=lambda: (payload, 0)))
    response = client.get("/api/delegate/active")
    assert response.status_code == 200
    task = response.json()["tasks"][0]
    assert task["codex_account"] == "b-sub"
    assert task["task_id"] == task_id
    monkeypatch.setattr(capacity_pick.urllib.request, "urlopen", lambda *_args, **_kwargs: BytesIO(response.content))
    assert capacity_pick.fetch_active_in_flight() == {"codex:b": 1}
    active_ids = worktree_git._active_task_ids()
    monkeypatch.setattr(worktree_git, "primary_checkout_root", lambda _root: tmp_path)
    monkeypatch.setattr(worktree_git.worktree_claims, "control_plane_root", lambda _root: tmp_path)
    monkeypatch.setattr(worktree_git.worktree_claims, "active_worktree_claim_refusal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worktree_git, "_dispatch_task_id", lambda *_args: task_id)
    reason = worktree_git._activity_reason(repo_root=tmp_path, info=SimpleNamespace(path=tmp_path),
                                         active_ids=active_ids, live_cwds=set())
    assert reason == "active dispatch task-id=fixture-review-47-r2"
    payload["tasks"][0].pop("codex_account")
    response = client.get("/api/delegate/active")
    assert response.json()["tasks"][0]["codex_account"] == "sub"
    assert capacity_pick.fetch_active_in_flight() == {"codex": 1}
    payload["tasks"][0]["task_id"] = "private prompt " + TOKEN
    response = client.get("/api/delegate/active")
    assert response.json()["tasks"][0]["task_id"] is None
    assert TOKEN not in response.text


def test_panel_keeps_configured_rows_and_typed_probe_reasons(panel_client, monkeypatch, tmp_path):
    """Defect class: the public response drops configured accounts or masks known probe reasons."""
    client, _ = panel_client
    binding = tmp_path / "agy_accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(tmp_path / "b")}}}))
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", str(binding))
    reset = "2030-01-03T00:00:00Z"
    meter = {
        "freshness": "fresh",
        "fetched_at": STAMP,
        "windows": {"weekly": {"used_pct": 35, "window_minutes": 10080, "resets_at": reset}},
        "claude_gpt_windows": {"weekly": {"used_pct": 80, "window_minutes": 10080, "resets_at": reset}},
    }
    read_snapshot = runtime_router.subscriptions.subscriptions_snapshot

    def snapshot():
        return read_snapshot(now=datetime.fromisoformat(STAMP), monitor_reader={"gemini:b": meter}.get)

    monkeypatch.setattr(runtime_router.subscriptions, "subscriptions_snapshot", snapshot)
    monkeypatch.setattr(runtime_router.account_logins, "logins_snapshot", lambda: {
        "state": "ok", "accounts": [{"account": "Codex a", "logged_in": None, "error": "probe_timeout"}]})

    def agy_rows():
        response = client.get("/api/runtime/subscriptions")
        assert response.status_code == 200
        agy = next(group for group in response.json()["providers"] if group["provider"] == "agy")
        return {row["account"]: row for row in agy["accounts"]}

    rows = agy_rows()
    assert list(rows) == ["AGY Gemini", "AGY Claude/GPT", "AGY b Gemini", "AGY b Claude/GPT"]
    for label, used, pace in (("AGY b Gemini", 35, "reserve"), ("AGY b Claude/GPT", 80, "deficit")):
        assert rows[label]["reading"]["status"] == "fresh"
        assert rows[label]["weekly"]["used_pct"] == used
        assert rows[label]["weekly"]["resets_at"] == reset
        assert rows[label]["pace"]["state"] == pace

    meter["windows"]["weekly"]["resets_at"] = "2030-01-08T00:00:00Z"
    meter["claude_gpt_windows"].clear()
    rows = agy_rows()
    assert rows["AGY b Gemini"]["pace"]["reason_code"] == "too_early_in_window"
    assert rows["AGY b Claude/GPT"]["weekly"]["reason_code"] == "no_reading"
    binding.unlink()
    assert list(agy_rows()) == ["AGY Gemini", "AGY Claude/GPT"]
    assert client.get("/api/runtime/logins").json()["accounts"][0]["reason_code"] == "probe_timeout"


def test_monitor_brief_sanitizes_hostile_strings_and_hides_hidden_projects(panel_client, monkeypatch):
    """Defect class: /api/monitor/brief/v1 leaks filesystem paths, tokens, hidden projects, or non-https links."""
    from fastapi.responses import JSONResponse

    from lu_machinery.api import (
        config as api_config,
    )
    from lu_machinery.api import (
        journal_router,
        milestones_router,
        model_stats_router,
        orient_steering,
        session_streams_router,
        telemetry_router,
    )
    from lu_machinery.orchestration import fleet_repos

    subscriptions = runtime_router.subscriptions

    _, ctx = panel_client
    now = datetime.fromisoformat(STAMP)
    dirty_path = "Fix build /home/synthetic-private/secret"
    monitor = api_config.MonitorProjects(
        named={"pub": fleet_repos.MonitorProject("pu", "Public Demo", "#4198db", ("pull_requests", "milestones"), 10)},
        hidden=frozenset({"hidden"}),
        hidden_slugs=frozenset({"example-owner/hidden"}),
        active_slugs={"pub": "example-owner/pub"},
        aggregate_keys={"pub": "pub", "priv": "infra-private"},
    )
    monkeypatch.setattr(api_config, "monitor_projects", lambda: monitor)
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: frozenset({("pub", "example-owner/pub")}))
    monkeypatch.setattr(git_hygiene_router, "stored_pull_requests", lambda _ctx, **_: ({
        "observed_at": STAMP, "status": "ok", "live_workers_unattributed": 0,
        "repositories": [
            {"key": "pub", "name": "pub", "repository": "example-owner/pub", "private": False, "status": "ok", "open_total": 1,
             "default_branch": {"ci": "success"}, "live_workers": 1,
             "pull_requests": [{"number": 9, "title": dirty_path, "url": "javascript:alert(1)", "ci": "failure", "draft": False, "merge_state": "clean", "queue": None}]},
            {"key": "priv", "name": TOKEN, "repository": f"org/{TOKEN}", "private": True, "status": "ok", "open_total": 1,
             "default_branch": {"ci": "success"}, "live_workers": 1,
             "pull_requests": [{"number": 11, "title": TOKEN, "url": f"https://github.com/org/{TOKEN}/pull/11", "ci": "failure", "draft": False, "merge_state": "clean", "queue": None}]},
            {"key": "hidden", "name": "hidden", "repository": "example-owner/hidden", "private": False, "status": "ok", "open_total": 1,
             "default_branch": {"ci": "failure"}, "live_workers": 2,
             "pull_requests": [{"number": 10, "title": f"Secret hidden PR {TOKEN}", "url": "https://github.com/example-owner/hidden/pull/10", "ci": "failure", "draft": False, "merge_state": "clean", "queue": None}]},
        ],
    }, 0))
    monkeypatch.setattr(milestones_router, "stored_milestones", lambda _ctx, **_: {
        "observed_at": STAMP, "status": "ok",
        "history": {
            "observed_at": STAMP, "status": "ok", "stale": False,
            "repositories": [
                {"key": "pub", "name": "pub", "private": False, "status": "ok", "covered": True, "landed_24h_total": 1,
                 "landed_recently": [{"number": 12, "title": dirty_path, "url": "https://evil.example/phish", "merged_at": STAMP}]},
                {"key": "priv", "name": TOKEN, "private": True, "status": "ok", "covered": True, "landed_24h_total": 1,
                 "landed_recently": [{"number": 14, "title": TOKEN, "url": f"https://github.com/org/{TOKEN}/pull/14", "merged_at": STAMP}]},
                {"key": "hidden", "name": "hidden", "private": False, "status": "ok", "covered": True, "landed_24h_total": 1,
                 "landed_recently": [{"number": 13, "title": f"Hidden delivered PR {TOKEN}", "url": "https://github.com/example-owner/hidden/pull/13", "merged_at": STAMP}]},
            ],
        },
    })
    monkeypatch.setattr(model_stats_router, "stored_planning", lambda *_a, **_k: {"issues": {"status": f"bad {TOKEN}"}})
    monkeypatch.setattr(journal_router, "stored_owner_waits", lambda _ctx: {
        "response_schema_version": "owner_waits.v1", "availability": "available", "observed_at": STAMP, "as_of": STAMP, "total": 0, "items": [],
    })
    monkeypatch.setattr(session_streams_router, "coordinator_status", lambda *_a, **_k: JSONResponse(
        {"registry_available": True, "reporting_policy_available": True, "coordinators": []},
        headers={"X-Snapshot-Age-S": "5", "X-Snapshot-Stale-After-S": "60", "X-Snapshot-State": "fresh"},
    ))
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda **_: {"providers": []})
    monkeypatch.setattr(subscriptions, "pace_config_or_none", lambda: None)
    monkeypatch.setattr(ops_router, "stored_alerts", lambda _ctx: {"observed_at": STAMP, "status": "ok", "heartbeat": True, "alerts": []})
    monkeypatch.setattr(telemetry_router, "stored_public_failures", lambda _ctx: {
        "observed_at": STAMP, "status": "ok", "log_complete": True, "failures_by_stage": {}, "failures_by_code": {},
    })
    brief = orient_steering.build_brief(ctx, now=now)
    dumped = json.dumps(brief)
    assert TOKEN not in dumped
    assert "/home/synthetic-private/secret" not in dumped
    assert "[redacted-path]" in brief["blocked"]["items"][0]["title"]
    assert "[redacted-path]" in brief["delivered"]["items"][0]["title"]
    assert "Secret hidden PR" not in dumped
    assert "Hidden delivered PR" not in dumped
    assert "javascript:" not in dumped
    assert "evil.example" not in dumped
    assert brief["blocked"]["items"][0]["url"] == "/pull-requests"
    assert brief["delivered"]["items"][0]["url"] == "/projects"


def test_panel_runner_preserves_focus_and_open_details_through_refresh():
    """Defect class (#2598 C / F3 / F5): periodic panel refresh drops keyboard focus, expands all disclosures
    sharing a summary label or jumps focus to the first match, or sticks on an externally overwritten view."""
    import subprocess

    from lu_machinery.common.repo_root import machinery_path

    node_code = r"""
const assert = require("node:assert/strict");
const M = require(process.argv[1]);

let focusedNode = null;
function makePanelContainer() {
  const container = {
    _html: "",
    _links: [],
    _summaries: [],
    _details: [],
    set innerHTML(val) {
      this._html = val;
      this._links = [];
      this._summaries = [];
      this._details = [];
      for (const m of val.matchAll(/<a href="([^"]+)">([^<]+)<\/a>/g)) {
        const node = {
          tagName: "A",
          textContent: m[2],
          parentElement: this,
          getAttribute: (k) => (k === "href" ? m[1] : null),
          focus() { focusedNode = this; },
        };
        this._links.push(node);
      }
      for (const m of val.matchAll(/(?:<li data-delivery-key="([^"]+)">)?<details(?: id="([^"]+)")?(?: data-detail-key="([^"]+)")?><summary>([^<]+)<\/summary>/g)) {
        const rowEl = m[1] ? {
          tagName: "LI",
          parentElement: this,
          getAttribute: (k) => (k === "data-delivery-key" ? m[1] : null),
        } : this;
        const d = {
          id: m[2] || "",
          open: false,
          parentElement: rowEl,
          _rowKey: m[1] || m[3] || "",
          getAttribute: (k) => (k === "data-detail-key" && m[3] ? m[3] : null),
        };
        const sum = {
          tagName: "SUMMARY",
          textContent: m[4],
          parentElement: d,
          _rowKey: m[1] || m[3] || "",
          getAttribute: () => null,
          focus() { focusedNode = this; },
        };
        d.querySelector = (sel) => (sel === "summary" ? sum : null);
        this._details.push(d);
        this._summaries.push(sum);
      }
    },
    get innerHTML() { return this._html; },
    contains(el) { return this._links.includes(el) || this._summaries.includes(el); },
    querySelectorAll(sel) {
      if (sel === "a") return this._links;
      if (sel === "summary") return this._summaries;
      if (sel === "details") return this._details;
      return [];
    },
  };
  return container;
}

const content = makePanelContainer();
const ageEl = { textContent: "", className: "" };
const statusEl = { textContent: "" };
globalThis.document = {
  get activeElement() { return focusedNode; },
  getElementById(id) {
    if (id === "demo-content") return content;
    if (id === "demo-age") return ageEl;
    if (id === "demo-status") return statusEl;
    return null;
  },
};

let renderHtml = (d) => `<details id="d1"><summary>More</summary><a href="/target">${d.label}</a></details>`;
let tick = 1;
const runner = M.createPanelRunner({
  panels: [{
    id: "demo",
    label: "Demo",
    urls: ["/api/demo"],
    render: (d) => renderHtml(d),
  }],
  fetchJson: async () => ({
    data: { label: `Row v${tick}` },
    ageHeader: "1",
    boundHeader: "60",
    state: "fresh",
    receivedAt: Date.now(),
    url: "/api/demo",
  }),
});

(async () => {
  await runner.refreshAll();
  const initialLink = content._links[0];
  initialLink.focus();
  content._details[0].open = true;

  // Same-HTML refresh skips DOM replacement entirely, keeping the exact node focused.
  await runner.refreshAll();
  assert.equal(focusedNode, initialLink);
  assert.equal(content._details[0].open, true);

  // Changed-HTML refresh replaces DOM, restores open <details>, and re-focuses the matching link.
  tick = 2;
  await runner.refreshAll();
  assert.notEqual(focusedNode, initialLink);
  assert.equal(focusedNode, content._links[0]);
  assert.equal(focusedNode.textContent, "Row v2");
  assert.equal(content._details[0].open, true);

  // F5 defect class: external direct innerHTML overwrite (e.g. expired onTick) invalidates the skip marker
  // so a subsequent refresh producing the earlier fresh HTML still repaints instead of leaving Expired on screen.
  content.innerHTML = `<a href="/expired">Expired</a>`;
  content._links[0].focus();
  await runner.refreshAll(); // tick is still 2 -> same nextHtml as before external overwrite
  assert.match(content.innerHTML, /Row v2/);
  assert.doesNotMatch(content.innerHTML, /Expired/);

  // F3a defect class (Comms pattern): repeated "Delivery details" rows with data-delivery-key and no id;
  // opening row c and focusing its summary must NOT open rows a/b or move focus to row d when row d is prepended.
  let rows = ["a", "b", "c"];
  renderHtml = (d) => rows.map((k) => `<li data-delivery-key="${k}"><details><summary>Delivery details</summary>${d.label}:${k}</details></li>`).join("");
  tick = 3;
  await runner.refreshAll();
  content._details[2].open = true;
  content._summaries[2].focus();
  assert.equal(focusedNode._rowKey, "c");

  rows = ["d", "a", "b", "c"];
  tick = 4;
  await runner.refreshAll();
  assert.deepEqual(content._details.map((d) => [d._rowKey, d.open]), [
    ["d", false], ["a", false], ["b", false], ["c", true],
  ]);
  assert.equal(focusedNode, content._summaries[3]);
  assert.equal(focusedNode._rowKey, "c");

  // Projects pattern (F1): keyed <details data-detail-key> keeps both open state and <summary> focus even when
  // rows reorder AND the count inside <summary> changes (e.g. "Open issues (3)" -> "Open issues (4)").
  let detailKeys = ["goal-1", "goal-2"];
  let issueCount = 3;
  renderHtml = (d) => detailKeys.map((k) => `<details data-detail-key="${k}"><summary>Open issues (${issueCount})</summary>${d.label}:${k}</details>`).join("");
  tick = 5;
  await runner.refreshAll();
  content._details[1].open = true;
  content._summaries[1].focus();
  detailKeys = ["goal-0", "goal-1", "goal-2"];
  issueCount = 4;
  tick = 6;
  await runner.refreshAll();
  assert.deepEqual(content._details.map((d) => [d._rowKey, d.open]), [
    ["goal-0", false], ["goal-1", false], ["goal-2", true],
  ]);
  assert.equal(focusedNode._rowKey, "goal-2");
  assert.equal(focusedNode.textContent, "Open issues (4)");

  // F3b defect class: repeated identical <summary> without ids or row keys disambiguates by occurrence index.
  renderHtml = (d) => [0, 1, 2].map((i) => `<details><summary>Delivery details</summary>${d.label}:${i}</details>`).join("");
  tick = 7;
  await runner.refreshAll();
  content._details[2].open = true;
  content._summaries[2].focus();

  tick = 8;
  await runner.refreshAll();
  assert.deepEqual(content._details.map((d) => d.open), [false, false, true]);
  assert.equal(focusedNode, content._summaries[2]);
})().catch((e) => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", node_code, str(machinery_path("api/dashboards/machinery.js"))], check=True, timeout=15)
