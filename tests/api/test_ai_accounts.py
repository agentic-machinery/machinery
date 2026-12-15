"""Verify the account view through the Monitor's API and page entry points."""

from __future__ import annotations

import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import ai_accounts, resilience, state_helpers, subscriptions
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY
from lu_machinery.fleet import prepaid_status

_ROUTE = "/api/ai-accounts/v1"
_UNKNOWN = {"value": None, "source": "unknown", "age_s": None}
_CLAUDE_POOL = "claude:a:api_credit"
_CODEX_POOL = "codex:a:api_credit"
_GOOGLE_POOL = "gemini:a:api_credit"
_ACCOUNT_IDS = {
    "claude:a", "claude:b", "codex:a", "codex:b", "agy:gemini", "agy:claude_gpt",
    "agy:gemini:b", "agy:claude_gpt:b", "grok",
}


@pytest.fixture
def monitor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = fixture_context(tmp_path).with_roots(dashboards_dir=Path(ai_accounts.__file__).parent / "dashboards")
    now = datetime.now(UTC)
    reset = (now + timedelta(days=2)).isoformat()
    plan_day = (now + timedelta(days=2)).date().isoformat()
    read_at = (now - timedelta(seconds=121)).isoformat()
    plan = {"status": "ok", "renews_on": plan_day, "next_renewal_on": plan_day}

    def account(name: str) -> dict[str, Any]:
        return {
            "account": name, "plan": plan,
            "reading": {"status": "fresh", "read_at": read_at, "age_s": 121},
            "weekly": {"status": "ok", "left_pct": 35.5, "resets_at": reset},
            "pace": {"status": "ok", "lasts_to_reset": True, "expected_used_pct": 75},
        }

    accounts = [account(name) for name in subscriptions.POOL_IDS]
    accounts[1]["reading"] = {"status": "unknown", "read_at": read_at}
    accounts[2]["credits"] = {"status": "ok", "unit": "credits", "balance": 0}
    accounts[3]["weekly"] = {"status": "ok", "left_pct": False, "resets_at": reset}
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda **_: {"providers": [{"accounts": accounts}]})
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)
    monkeypatch.setattr(ai_accounts, "get_api_accounts_snapshot", lambda: {
        "openrouter": {"freshness": "fresh", "fetched_at": read_at, "account_remaining_usd": 3.2, "usage_usd": 4.3},
        "deepseek": {"freshness": "unavailable", "currency": "USD", "total_balance": 0},
    })
    monkeypatch.setattr(ai_accounts, "gemini_api_credit_estimates", lambda *_args, **_kwargs: {
        "a": {
            "valid_until": plan_day, "starts_on": (now - timedelta(days=1)).date().isoformat(),
            "reference_budget_usd": 51.25, "usage_usd": 1.25, "estimated_remaining_usd": 50,
            "fetched_at": read_at,
        },
        "b": {"balance_probe_state": "binding_unavailable"},
    })
    monkeypatch.delenv(ai_accounts._REPORTING_FILE_ENV, raising=False)

    def unexpected_request(*_args, **_kwargs):
        pytest.fail("an unconfigured provider must not receive a request")

    monkeypatch.setattr(ai_accounts, "_get_report", unexpected_request)
    return TestClient(create_app(ctx, product=EMPTY)), ctx.roots.batch_state_dir / "tasks"


def _reporting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]) -> Path:
    path = tmp_path / "reporting.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv(ai_accounts._REPORTING_FILE_ENV, str(path))
    return path


def _accounts_payload(client: TestClient) -> dict[str, Any]:
    # Data assertions start from a ready cache. The cold-request test calls the
    # route directly to exercise its bounded wait before using this helper.
    ctx = client.app.state.ctx
    state_helpers.cache_get_or_compute(
        state_helpers.ctx_scoped_ttl_key(ctx, ai_accounts._SCHEMA),
        ai_accounts._LOCAL_TTL_S,
        lambda: ai_accounts._read_local(ctx),
    )
    response = client.get(_ROUTE)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    return response.json()


def _credit_rows(client: TestClient) -> dict[str, Any]:
    return {row["id"]: row for row in _accounts_payload(client)["credit_pools"]}


def _figure_is(figure: dict[str, Any], value: float, source: str) -> None:
    assert figure["value"] == value
    assert figure["source"] == source
    assert isinstance(figure["age_s"], (int, float)) and figure["age_s"] >= 0


def _priced_claude_run(tasks: Path) -> None:
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / "priced-run.json").write_text(json.dumps({
        "task_id": "priced-run", "status": "done", "agent": "claude", "claude_account": "kk",
        "model": "claude-opus-5-5", "started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
    }), encoding="utf-8")


def test_account_route_keeps_unreadable_figures_unknown(monitor):
    """Defect class: an absent store or unverified reading becomes a zero, or a configured pool disappears."""
    client, _ = monitor
    result = _accounts_payload(client)
    assert result["schema_version"] == "ai-accounts.v1"
    rows = {row["id"]: row for row in result["subscriptions"]}
    assert set(rows) == _ACCOUNT_IDS
    first = rows["claude:a"]["windows"][0]
    _figure_is(first["quota_left_pct"], 35.5, "provider")
    assert first["quota_left_pct"]["age_s"] >= 121
    assert first["resets_at"]["source"] == "provider"
    assert rows["claude:b"]["windows"][0]["quota_left_pct"] == _UNKNOWN
    assert rows["claude:b"]["windows"][0]["resets_at"] == _UNKNOWN
    assert rows["codex:b"]["windows"][0]["quota_left_pct"] == _UNKNOWN
    assert rows["claude:a"]["unspent_headroom"]["status"] == "red"
    assert rows["claude:a"]["unspent_headroom"]["projected_left_pct"] == 14
    assert rows["claude:b"]["unspent_headroom"]["status"] == "unknown"

    credits = _credit_rows(client)
    assert set(credits) == {
        _CLAUDE_POOL, "claude:b:api_credit", _CODEX_POOL, "codex:b:api_credit", "codex:a:credits",
        _GOOGLE_POOL, "gemini:b:api_credit", "openrouter:api_credit", "deepseek:api_credit",
    }
    for pool in (_CLAUDE_POOL, _CODEX_POOL, "gemini:b:api_credit", "deepseek:api_credit"):
        assert credits[pool]["spent"] == _UNKNOWN
        assert credits[pool]["left"] == _UNKNOWN
    _figure_is(credits["codex:a:credits"]["left"], 0, "provider")
    _figure_is(credits["openrouter:api_credit"]["left"], 3.2, "provider")
    _figure_is(credits[_GOOGLE_POOL]["left"], 50, "estimate")
    _figure_is(credits[_GOOGLE_POOL]["spent"], 1.25, "estimate")
    assert credits[_GOOGLE_POOL]["granted"] == _UNKNOWN  # A balance baseline is not a grant.
    assert credits[_GOOGLE_POOL]["expires_at"]["source"] == "estimate"


def test_unconfigured_reporting_reads_dispatch_spend_estimate(monitor):
    """Defect class: an optional provider credential becomes required for a known dispatch estimate."""
    client, tasks = monitor
    _priced_claude_run(tasks)
    rows = _credit_rows(client)
    _figure_is(rows[_CLAUDE_POOL]["spent"], 6, "estimate")
    _figure_is(rows[_CLAUDE_POOL]["left"], rows[_CLAUDE_POOL]["granted"]["value"] - 6, "estimate")
    _figure_is(rows[_CODEX_POOL]["spent"], 0, "estimate")


def test_cold_accounts_request_does_not_wait_for_task_inventory(monitor, monkeypatch, caplog):
    """Defect classes: cache waits block or look slow, or genuinely slow work is hidden."""
    client, tasks = monitor
    monkeypatch.setenv("API_SLOW_REQUEST_MS", "500")
    previous_slow = client.get("/api/health").json()["resilience"]["recent_slow_requests"]
    _priced_claude_run(tasks)
    advised = json.loads((tasks / "priced-run.json").read_text())
    advised.update(task_id="advised-run", claude_account="szb", model="claude-sonnet-5-5", mode="workspace-write",
                   usage={"total_cost_usd": 9, "modelUsage": {
                       "claude-sonnet-5-5": {"costUSD": 3}, "claude-opus-5-5": {"costUSD": 6},
                   }})
    (tasks / "advised-run.json").write_text(json.dumps(advised), encoding="utf-8")
    entered, release = Event(), Event()
    original = prepaid_status.iter_task_record_stats

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        yield from original(*args, **kwargs)

    def read_during_blocked_inventory():
        entered.clear()
        release.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(client.get, _ROUTE)
            try:
                assert entered.wait(5)
                response = future.result(timeout=0.9)
                assert float(response.headers["X-Request-Duration-Ms"]) >= 500
                return response
            finally:
                release.set()

    def slow_warnings() -> list[logging.LogRecord]:
        return [
            record for record in caplog.records
            if record.name == resilience.__name__ and record.levelno == logging.WARNING
            and "slow_api_request" in record.getMessage() and f"path={_ROUTE} " in record.getMessage()
        ]

    monkeypatch.setattr(prepaid_status, "iter_task_record_stats", blocked)
    cold = read_during_blocked_inventory()
    assert cold.status_code == 503
    assert cold.headers["Retry-After"] == "2"
    assert slow_warnings() == []
    assert client.get("/api/health").json()["resilience"]["recent_slow_requests"] == previous_slow

    credits = _credit_rows(client)
    for pool_id, spend in ((_CLAUDE_POOL, 6), ("claude:b:api_credit", 9)):
        row = credits[pool_id]
        _figure_is(row["spent"], spend, "estimate")
        assert row["spend_lower_bound"] is False
        assert row["pace_reason"] == "credit_expiring_unspent"
        assert row["pace_deficit_pct_per_hour"] > 0

    with monkeypatch.context() as stale:
        stale.setattr(ai_accounts, "_LOCAL_TTL_S", 0.0)
        refreshing = read_during_blocked_inventory()
    assert refreshing.status_code == 200
    stale_credits = {row["id"]: row for row in refreshing.json()["credit_pools"]}
    _figure_is(stale_credits[_CLAUDE_POOL]["spent"], 6, "estimate")
    assert slow_warnings() == []
    assert client.get("/api/health").json()["resilience"]["recent_slow_requests"] == previous_slow

    read_reporting = ai_accounts._read_reporting
    never = Event()

    def unplanned_reporting_delay(ctx):
        assert not never.wait(0.55)
        return read_reporting(ctx)

    monkeypatch.setattr(ai_accounts, "_read_reporting", unplanned_reporting_delay)
    assert client.get(_ROUTE).status_code == 200
    assert len(slow_warnings()) == 1
    newest = client.get("/api/health").json()["resilience"]["recent_slow_requests"][-1]
    assert (newest["path"], newest["status"], newest["event"]) == (_ROUTE, 200, "slow_request")


def test_unpriced_run_cannot_turn_into_zero_spend_or_full_balance(monitor):
    """Defect class: a missing task cost yields an apparent zero and full balance."""
    client, tasks = monitor
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / "unpriced-run.json").write_text(json.dumps({
        "task_id": "unpriced-run", "status": "done", "agent": "claude", "claude_account": "kk",
        "model": "claude-opus-5-5", "started_at": datetime.now(UTC).isoformat(),
    }), encoding="utf-8")
    row = _credit_rows(client)[_CLAUDE_POOL]
    assert row["spent"] == _UNKNOWN
    assert row["left"] == _UNKNOWN


def test_cost_reports_replace_estimate_and_follow_cursor(monitor, tmp_path, monkeypatch):
    """Defect classes: dispatch subtotal wins over provider costs, a page is omitted, or key data is returned."""
    client, tasks = monitor
    _priced_claude_run(tasks)
    _reporting(tmp_path, monkeypatch, {
        _CLAUDE_POOL: {"token": "anthropic-fixture-token", "api_key_id": "claude-test-id"},
        _CODEX_POOL: {"token": "openai-fixture-token", "api_key_id": "codex-test-id"},
    })
    calls = []

    def report(host, path, params, headers, _deadline):
        calls.append((host, params.get("page")))
        if host == "api.anthropic.com":
            assert path == "/v1/organizations/analytics/cost"
            assert params["api_key_ids[]"] == "claude-test-id"
            assert headers["Authorization"] == "Bearer anthropic-fixture-token"
            assert headers["anthropic-beta"] == "analytics-usage-cost-2026-08-24"
            second = "page" in params
            return {
                "data": [{"group": {"api_key_id": "claude-test-id", "actor": {"name": "Private test name"}},
                          "cost": {"amount": "125.500000" if second else "200.000000", "currency": "USD"}}],
                "data_refreshed_at": (datetime.now(UTC) - timedelta(hours=2)).replace(
                    minute=0, second=0, microsecond=0,
                ).isoformat(),
                "has_more": not second, "next_page": None if second else "fixture-cursor",
            }
        assert host == "api.openai.com" and path == "/v1/organization/costs"
        assert params["api_key_ids"] == "codex-test-id"
        assert headers["Authorization"] == "Bearer openai-fixture-token"
        assert int(params["start_time"]) < int(params["end_time"])
        return {
            "object": "page", "data": [{"object": "bucket", "results": [
                {"amount": {"value": 12.5, "currency": "usd"}, "api_key_id": "codex-test-id"},
                {"amount": {"value": 0.4, "currency": "usd"}, "api_key_id": "codex-test-id"},
            ]}], "has_more": False, "next_page": None,
        }

    monkeypatch.setattr(ai_accounts, "_get_report", report)
    rows = _credit_rows(client)
    _figure_is(rows[_CLAUDE_POOL]["spent"], 3.255, "provider")
    assert rows[_CLAUDE_POOL]["spent"]["age_s"] >= 7200
    _figure_is(rows[_CLAUDE_POOL]["left"], rows[_CLAUDE_POOL]["granted"]["value"] - 3.255, "estimate")
    assert rows[_CLAUDE_POOL]["spend_lower_bound"] is False
    assert rows[_CLAUDE_POOL]["pace_reason"] == "credit_expiring_unspent"
    assert rows[_CLAUDE_POOL]["pace_deficit_pct_per_hour"] > 0
    _figure_is(rows[_CODEX_POOL]["spent"], 12.9, "provider")
    assert sorted(cursor or "" for host, cursor in calls if host == "api.anthropic.com") == ["", "fixture-cursor"]
    assert calls.count(("api.openai.com", None)) == 1
    assert _credit_rows(client)[_CODEX_POOL]["spent"]["value"] == 12.9
    assert len(calls) == 3  # Refreshing the page should reuse already-read provider reports.
    for private in ("fixture-token", "test-id", "Private test name", "fixture-cursor"):
        assert private not in json.dumps(rows)


@pytest.mark.parametrize("defect", ["wrong_key", "failed_page", "no_rows", "invalid_amount", "missing_watermark"])
def test_unreadable_or_unattributed_report_cannot_publish_spend(monitor, tmp_path, monkeypatch, defect):
    """Defect class: a partial, malformed or misattributed provider read falls back to a spend or balance."""
    client, tasks = monitor
    _priced_claude_run(tasks)
    _reporting(tmp_path, monkeypatch, {_CLAUDE_POOL: {"token": "fixture", "api_key_id": "expected"}})

    def report(_host, _path, params, _headers, _deadline):
        if params.get("page"):
            raise OSError("private provider failure")
        return {
            "data": [] if defect == "no_rows" else [{
                "group": {"api_key_id": "different" if defect == "wrong_key" else "expected"},
                "cost": {"amount": "NaN" if defect == "invalid_amount" else "75.00", "currency": "USD"},
            }],
            "data_refreshed_at": None if defect == "missing_watermark" else
            (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
            "has_more": defect == "failed_page", "next_page": "next" if defect == "failed_page" else None,
        }

    monkeypatch.setattr(ai_accounts, "_get_report", report)
    rows = _credit_rows(client)
    assert rows[_CLAUDE_POOL]["spent"] == _UNKNOWN and rows[_CLAUDE_POOL]["left"] == _UNKNOWN
    assert "private provider failure" not in json.dumps(rows)
    _figure_is(rows[_CODEX_POOL]["spent"], 0, "estimate")


def test_configured_credential_file_with_unsafe_mode_stays_unknown(monitor, tmp_path, monkeypatch):
    """Defect class: misconfigured reporting credentials are sent or silently skipped for estimates."""
    client, tasks = monitor
    _priced_claude_run(tasks)
    path = _reporting(tmp_path, monkeypatch, {_CLAUDE_POOL: {"token": "fixture", "api_key_id": "expected"}})
    path.chmod(0o644)
    row = _credit_rows(client)[_CLAUDE_POOL]
    assert row["spent"] == _UNKNOWN and row["left"] == _UNKNOWN


@pytest.mark.parametrize("loop_error", ["oserror", "runtime_error"])
def test_reporting_path_symlink_loop_stays_unknown(monitor, tmp_path, monkeypatch, loop_error):
    """Defect class: a symlink-loop error during fixture reporting resolution escapes or falls back to estimates."""
    client, tasks = monitor
    _priced_claude_run(tasks)
    hits = 0
    if loop_error == "oserror":
        loop_a = tmp_path / "reporting-a.json"
        loop_b = tmp_path / "reporting-b.json"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        monkeypatch.setenv(ai_accounts._REPORTING_FILE_ENV, str(loop_a))
    else:
        target = _reporting(tmp_path, monkeypatch, {_CLAUDE_POOL: {"token": "fixture", "api_key_id": "expected"}})
        real_resolve = Path.resolve

        def raise_loop(self: Path, strict: bool = False):
            nonlocal hits
            if self == target:
                hits += 1
                raise RuntimeError(f"Symlink loop from {self}")
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", raise_loop)

    rows = _credit_rows(client)
    for pool in (_CLAUDE_POOL, _CODEX_POOL):
        assert rows[pool]["spent"] == _UNKNOWN and rows[pool]["left"] == _UNKNOWN
    if loop_error == "runtime_error":
        assert hits == 1


@pytest.mark.parametrize("status", [200, 302, 500])
def test_report_transport_does_not_follow_redirects_or_use_env_proxy(monkeypatch, status):
    """Defect class: a redirect or environment proxy sends a reporting token to another host."""
    calls = []

    def open_https(_handler, request):
        calls.append((request.host, request.get_header("Authorization")))
        headers = Message()
        if status == 302:
            headers["Location"] = "https://redirect.invalid/"
        return addinfourl(io.BytesIO(b'{"data": []}'), headers, request.full_url, status)

    monkeypatch.setenv("https_proxy", "http://proxy.invalid")
    monkeypatch.setattr(HTTPSHandler, "https_open", open_https)
    if status == 200:
        assert ai_accounts._get_report(
            "provider.invalid", "/report", {}, {"Authorization": "Bearer fixture"}, monotonic() + 1,
        ) == {"data": []}
    else:
        with pytest.raises(ai_accounts.UnreadableReport):
            ai_accounts._get_report(
                "provider.invalid", "/report", {}, {"Authorization": "Bearer fixture"}, monotonic() + 1,
            )
    assert calls == [("provider.invalid", "Bearer fixture")]


def test_google_monitoring_counts_do_not_replace_credit_spend(monitor, tmp_path, monkeypatch):
    """Defect classes: project counts replace dollar spend or a missing metric becomes zero."""
    client, _ = monitor
    _reporting(tmp_path, monkeypatch, {_GOOGLE_POOL: {"token": "google-fixture", "project": "test-project", "tier": 2}})

    def report(host, path, params, headers, _deadline):
        assert host == "monitoring.googleapis.com" and path == "/v3/projects/test-project/timeSeries"
        assert headers["Authorization"] == "Bearer google-fixture"
        if "input_token_count" in params["filter"]:
            assert "paid_tier_2_input_token_count/usage" in params["filter"]
            return {}
        assert "api/request_count" in params["filter"]
        end = params["interval.endTime"]
        return {"timeSeries": [{"points": [{"interval": {"endTime": end}, "value": {"int64Value": "7"}}]}]}

    monkeypatch.setattr(ai_accounts, "_get_report", report)
    row = _credit_rows(client)[_GOOGLE_POOL]
    _figure_is(row["project_usage_24h"]["requests"], 7, "provider")
    assert row["project_usage_24h"]["input_tokens"] == _UNKNOWN
    _figure_is(row["spent"], 1.25, "estimate")
    assert "test-project" not in json.dumps(row)


def test_shipped_page_links_quota_detail_and_registered_api(monitor):
    """Defect class: the dashboard file is inaccessible, omitted from nav or wired to a missing route."""
    client, _ = monitor
    response = client.get("/ai-accounts")
    assert response.status_code == 200
    assert '<a href="/ai-accounts" aria-current="page">AI Accounts</a>' in response.text
    assert 'href="/subscriptions"' in response.text
    assert 'fetchJson("/api/ai-accounts/v1")' in response.text
    assert _ROUTE in client.get("/openapi.json").json()["paths"]
