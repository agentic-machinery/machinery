"""Tests for /api/state/pace/v1, weekly projection arithmetic, snapshot aging, and daily brief pace bars (#2982)."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import lu_machinery.api.main as api_main
from lu_machinery.api import (
    account_logins,
    snapshot_store,
    state_router,
    subscription_usage,
    subscriptions,
)
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.route_contracts import contract_for_route
from lu_machinery.common.repo_root import machinery_path

_NOW = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def _write_multi_account_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime = _NOW,
    end_claude_b: bool = False,
) -> Path:
    """Seed realistic cache, monitor, plan-facts, and sign-in state covering all pace status classes."""
    read_fresh = _iso(now - timedelta(seconds=60))
    read_stale = _iso(now - timedelta(minutes=25))
    mid_reset = _iso(now + timedelta(hours=84))  # 84h elapsed of 168h -> expected 50%
    early_reset = _iso(now + timedelta(hours=167, minutes=15))  # <1% elapsed -> too early in window
    session_reset = _iso(now + timedelta(hours=2, minutes=30))

    cache_file = tmp_path / "codexbar.json"
    cache_payload = {
        "written_at": read_fresh,
        "pools": {
            # runs_dry: 70% used at 84h -> burn 0.833 pp/h, affordable 0.357 pp/h, runs out in 36h (48h before reset)
            "Codex a": {
                "read_at": read_fresh,
                "usage": {
                    "usage": {
                        "secondary": {"usedPercent": 70.0, "resetsAt": mid_reset, "windowMinutes": 10080},
                    },
                },
            },
            # on_pace: 50% used at 84h -> burn 0.595 pp/h == affordable 0.595 pp/h, ends near 100%
            "Codex b": {
                "read_at": read_fresh,
                "usage": {
                    "usage": {
                        "secondary": {"usedPercent": 50.0, "resetsAt": mid_reset, "windowMinutes": 10080},
                    },
                },
            },
            # AGY has two quota groups:
            # - AGY Gemini -> leaves_unused: 36% used at 84h -> ends near 72%, 28% unused, plus 5h session at 35%
            # - AGY Claude/GPT -> unknown burn (too early in window), plus 5h session at 90%
            "AGY": {
                "read_at": read_fresh,
                "usage": {
                    "usage": {
                        "extraRateWindows": [
                            {
                                "title": "Gemini weekly",
                                "window": {"usedPercent": 36.0, "resetsAt": mid_reset, "windowMinutes": 10080},
                            },
                            {
                                "title": "Gemini 5-hour",
                                "window": {"usedPercent": 35.0, "resetsAt": session_reset, "windowMinutes": 300},
                            },
                            {
                                "title": "Claude/GPT weekly",
                                "window": {"usedPercent": 2.0, "resetsAt": early_reset, "windowMinutes": 10080},
                            },
                            {
                                "title": "Claude/GPT 5-hour",
                                "window": {"usedPercent": 90.0, "resetsAt": session_reset, "windowMinutes": 300},
                            },
                        ],
                    },
                },
            },
            # stale reading -> unknown with all usage/burn withheld
            "Grok+Cursor": {
                "read_at": read_stale,
                "usage": {
                    "usage": {
                        "secondary": {"usedPercent": 44.0, "resetsAt": mid_reset, "windowMinutes": 10080},
                        "primary": {"usedPercent": 22.0, "resetsAt": session_reset, "windowMinutes": 300},
                    },
                },
            },
        },
    }
    cache_file.write_text(json.dumps(cache_payload), encoding="utf-8")
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache_file))
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: False)

    ends_file = tmp_path / "subscription_ends.json"
    ends_data: dict[str, Any] = {}
    if end_claude_b:
        ends_data["claude_b"] = {"ends_on": (now.date() - timedelta(days=2)).isoformat()}
    ends_file.write_text(json.dumps(ends_data), encoding="utf-8")
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(ends_file))

    monitor_records = {
        # exhausted weekly -> runs_dry (exhausted=True)
        "claude:a": {
            "freshness": "fresh",
            "fetched_at": read_fresh,
            "windows": {
                "weekly": {"used_pct": 100.0, "resets_at": mid_reset, "window_minutes": 10080},
                "session": {"used_pct": 62.0, "resets_at": session_reset, "window_minutes": 300},
            },
        },
        # on_pace near 98% (49% at 84h -> ends near 98%, 2% unused < 5% material threshold)
        "claude:b": {
            "freshness": "fresh",
            "fetched_at": read_fresh,
            "windows": {
                "weekly": {"used_pct": 49.0, "resets_at": mid_reset, "window_minutes": 10080},
                "session": {"used_pct": 18.0, "resets_at": session_reset, "window_minutes": 300},
            },
        },
        "grok": None,
    }
    monkeypatch.setattr(
        subscriptions,
        "get_provider_usage_data",
        lambda provider, *, kick_refresh=False: monitor_records.get(provider),
    )

    monkeypatch.setattr(
        account_logins,
        "_snapshot",
        {
            "read_at": read_fresh,
            "accounts": [
                {"account": "Claude a", "logged_in": True, "expires_at": _iso(now + timedelta(days=25))},
                {"account": "Claude b", "logged_in": True, "expires_at": _iso(now + timedelta(days=2))},
                {"account": "Codex a", "logged_in": True, "expires_at": None},
                {"account": "Codex b", "logged_in": False},
                {"account": "AGY", "logged_in": True, "expires_at": None},
                {"account": "Grok", "logged_in": None, "error": "probe_failed"},
            ],
        },
    )
    return cache_file


def test_pace_projection_matches_routing_budget_and_classifies_all_statuses(tmp_path, monkeypatch):
    """Defect class: pace endpoint diverges from /api/state/routing-budget arithmetic, misclassifies
    on_pace/runs_dry/leaves_unused, fabricates zero for unknown/stale burn, or includes ended accounts."""
    _write_multi_account_fixture(tmp_path, monkeypatch, end_claude_b=True)
    # Use reset-only pace config so claude/codex/agy target == weekly reset and parity is exact.
    monkeypatch.setattr(
        subscriptions,
        "pace_config_or_none",
        lambda: {
            "subscription_pools": {},
            "credit_pools": {},
            "unspent_headroom": {
                "material_leftover_pct": 5.0,
                "urgent_reset_hours": 72.0,
                "final_day_hours": 24.0,
                "final_day_leftover_pct": 2.0,
            },
            "account_watch": {"enabled": True},
        },
    )

    pace = state_router.build_pace_snapshot(now=_NOW)
    budget_pools = state_router._pool_view(state_router._pool_pace(_NOW), None, now=_NOW)
    by_pool = {row["pool"]: row for row in pace["accounts"]}

    assert pace["schema_version"] == "state-pace.v1"
    # Ended Claude b is filtered out to match /subscriptions active accounts.
    assert "claude:b" not in by_pool
    assert set(by_pool) == {"claude:a", "codex:a", "codex:b", "agy:gemini", "agy:claude_gpt", "grok"}
    assert pace["active_count"] == 6

    # 1. runs_dry (Codex a: 70% at 84h -> burn 0.833 pp/h, runs out 48h before reset)
    codex_a = by_pool["codex:a"]
    rb_a = budget_pools["codex:a"]
    assert codex_a["status"] == "runs_dry"
    assert codex_a["exhausted"] is False
    assert codex_a["used_pct"] == rb_a["used_pct"] == 70.0
    assert codex_a["target_used_pct"] == rb_a["target_used_pct"]
    assert codex_a["burn_pp_per_h"] == pytest.approx(rb_a["burn_pct_per_hour"])
    assert codex_a["affordable_pp_per_h"] == pytest.approx(rb_a["required_burn_pct_per_hour"])
    assert codex_a["projected_at_reset_pct"] == pytest.approx(round(100.0 - rb_a["projected_left_at_target_pct"], 1))
    assert codex_a["projected_at_reset_pct"] == 100.0
    assert codex_a["runs_out_at"] == rb_a["runs_out_at"]
    assert codex_a["runs_out_before_reset_s"] == pytest.approx(48 * 3600, abs=120)
    assert codex_a["resets_at"] == rb_a["weekly_resets_at"]
    assert codex_a["sign_in"]["status"] == "signed_in" and codex_a["sign_in"]["problem"] is False

    # 2. on_pace (Codex b: 50% at 84h -> ends at 100%, 0% unused) + signed_out flag
    codex_b = by_pool["codex:b"]
    rb_b = budget_pools["codex:b"]
    assert codex_b["status"] == "on_pace"
    assert codex_b["used_pct"] == rb_b["used_pct"] == 50.0
    assert codex_b["burn_pp_per_h"] == pytest.approx(rb_b["burn_pct_per_hour"])
    assert codex_b["affordable_pp_per_h"] == pytest.approx(rb_b["required_burn_pct_per_hour"])
    assert codex_b["projected_at_reset_pct"] == pytest.approx(round(100.0 - rb_b["projected_left_at_target_pct"], 1))
    assert codex_b["runs_out_at"] is None
    assert codex_b["sign_in"] == {
        "status": "signed_out",
        "logged_in": False,
        "expires_at": None,
        "problem": True,
        "reason": "signed_out",
    }

    # 3. leaves_unused (AGY Gemini: 36% at 84h -> ends near 72%, 28% unused) + 5h session window
    agy_g = by_pool["agy:gemini"]
    rb_g = budget_pools["agy:gemini"]
    assert agy_g["status"] == "leaves_unused"
    assert agy_g["used_pct"] == rb_g["used_pct"] == 36.0
    assert agy_g["burn_pp_per_h"] == pytest.approx(rb_g["burn_pct_per_hour"])
    assert agy_g["affordable_pp_per_h"] == pytest.approx(rb_g["required_burn_pct_per_hour"])
    assert agy_g["projected_at_reset_pct"] == pytest.approx(round(100.0 - rb_g["projected_left_at_target_pct"], 1))
    assert agy_g["projected_at_reset_pct"] == 72.0
    assert agy_g["projected_unused_pct"] == 28.0
    assert agy_g["runs_out_at"] is None
    assert agy_g["five_hour"]["status"] == "ok"
    assert agy_g["five_hour"]["used_pct"] == rb_g["session"]["used_pct"] == 35.0
    assert agy_g["five_hour"]["resets_at"] == rb_g["session"]["resets_at"]

    # 4. unknown burn (AGY Claude/GPT: too early in window -> burn/projection are None, never 0)
    agy_cg = by_pool["agy:claude_gpt"]
    assert agy_cg["status"] == "unknown"
    assert agy_cg["used_pct"] == 2.0
    assert agy_cg["burn_pp_per_h"] is None
    assert agy_cg["projected_at_reset_pct"] is None
    assert agy_cg["runs_out_at"] is None
    assert agy_cg["five_hour"]["status"] == "ok" and agy_cg["five_hour"]["used_pct"] == 90.0

    # 5. stale reading (Grok+Cursor: 25 min old -> all usage/burn/5h withheld as None, status unknown)
    grok = by_pool["grok"]
    assert grok["status"] == "unknown"
    assert grok["reading"]["status"] == "stale"
    assert grok["used_pct"] is None
    assert grok["burn_pp_per_h"] is None
    assert grok["affordable_pp_per_h"] is None
    assert grok["projected_at_reset_pct"] is None
    assert grok["five_hour"]["used_pct"] is None
    assert grok["sign_in"]["problem"] is True and grok["sign_in"]["status"] == "unknown"

    # 6. exhausted weekly (Claude a: 100% used -> runs_dry + exhausted=True)
    claude_a = by_pool["claude:a"]
    assert claude_a["status"] == "runs_dry"
    assert claude_a["exhausted"] is True
    assert claude_a["used_pct"] == 100.0
    assert claude_a["projected_at_reset_pct"] == 100.0
    assert claude_a["five_hour"]["used_pct"] == 62.0


def test_pace_endpoint_local_guard_no_probes_and_fast_warm_latency(tmp_path, monkeypatch):
    """Defect class: /api/state/pace/v1 bypasses local guard, triggers live CLI/network probes,
    omits no-store/snapshot headers, or exceeds the 300 ms warm latency target."""
    _write_multi_account_fixture(tmp_path, monkeypatch, now=datetime.now(UTC))
    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx)

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live probe or refresh triggered on /api/state/pace/v1 request")

    monkeypatch.setattr(account_logins, "logins_snapshot", _forbid)
    monkeypatch.setattr(subscription_usage, "trigger_api_account_background_refresh", _forbid)
    monkeypatch.setattr(subscription_usage, "get_api_accounts_snapshot", _forbid)

    # Non-loopback caller is refused (same local guard as /api/monitor/brief/v1).
    remote = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.55", 50000))
    refused = remote.get("/api/state/pace/v1")
    assert refused.status_code == 403
    assert refused.headers.get("cache-control") == "no-store"

    # Cross-origin / proxy-forwarded caller is refused.
    local = _local_client(app)
    assert local.get("/api/state/pace/v1", headers={"X-Forwarded-For": "198.51.100.4"}).status_code == 403

    # Warm request answers 200 under 300 ms with required schema and snapshot headers.
    first = local.get("/api/state/pace/v1")
    assert first.status_code == 200
    t0 = time.perf_counter()
    warm = local.get("/api/state/pace/v1")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert warm.status_code == 200
    assert warm.headers.get("cache-control") == "no-store"
    assert "x-snapshot-age-s" in warm.headers
    assert "x-snapshot-stale-after-s" in warm.headers
    assert "x-snapshot-state" in warm.headers
    assert elapsed_ms < 300.0, f"warm /api/state/pace/v1 took {elapsed_ms:.1f} ms (>= 300 ms)"

    body = warm.json()
    assert body["schema_version"] == "state-pace.v1"
    assert body["active_count"] == 7
    by_pool = {a["pool"]: a for a in body["accounts"]}
    assert by_pool["claude:b"]["sign_in"]["status"] == "expiring_soon"
    assert by_pool["claude:b"]["sign_in"]["problem"] is True
    for acct in body["accounts"]:
        assert {
            "pool", "account", "provider", "status", "used_pct", "target_used_pct",
            "burn_pp_per_h", "affordable_pp_per_h", "projected_at_reset_pct",
            "runs_out_at", "resets_at", "five_hour", "sign_in", "reading",
        } <= set(acct)
        assert {"used_pct", "resets_at"} <= set(acct["five_hour"])
        assert acct["status"] in state_router.PACE_STATUSES

    # /api/monitor/brief/v1 embeds the exact same pace structure.
    brief_resp = local.get("/api/monitor/brief/v1")
    assert brief_resp.status_code == 200
    brief_pace = brief_resp.json()["pace"]
    assert brief_pace["schema_version"] == "state-pace.v1"
    assert [a["pool"] for a in brief_pace["accounts"]] == [a["pool"] for a in body["accounts"]]


def test_pace_route_contract_and_snapshot_store_aging(tmp_path, monkeypatch):
    """Defect class: /api/state/pace/v1 lacks an exact route contract, serves stale cached pace figures
    as fresh in snapshot mode, or leaks to public callers in snapshot mode."""
    contract = contract_for_route("/api/state/pace/v1")
    assert contract is not None
    assert contract.pattern == "/api/state/pace/v1"
    assert contract.match == "exact"
    assert contract.mutates is False
    assert contract.response_schema_version == "state-pace.v1"

    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY["state:pace:v1"]
    assert spec.path == "/api/state/pace/v1"
    assert spec.scope == "local_only"
    assert spec.aging_kind == "pace"

    _write_multi_account_fixture(tmp_path, monkeypatch, now=_NOW)
    sample = state_router.build_pace_snapshot(now=_NOW)
    payload_bytes = json.dumps(sample, separators=(",", ":")).encode("utf-8")

    ctx = fixture_context(tmp_path)
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    now_ts = time.time()
    # Store a snapshot that is older than 900s -> dynamic aging must withdraw usage/burn figures.
    writer.write_snapshot(
        key="state:pace:v1",
        status_code=200,
        content_type="application/json",
        body=payload_bytes,
        collected_at=now_ts - 1200.0,
        observed_at=now_ts - 1260.0,
        stale_after_s=900.0,
        unavailable=False,
        headers={},
    )
    writer.close()

    monkeypatch.setenv(snapshot_store.SNAPSHOT_MODE_ENV, "snapshot")
    monkeypatch.setenv(snapshot_store.SNAPSHOT_COLLECTOR_ENV, "external")
    app = api_main.create_app(ctx)
    # Public caller refused in snapshot mode.
    remote = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.0.2.9", 50000))
    assert remote.get("/api/state/pace/v1").status_code == 403

    # Local caller receives stale-withdrawn response (no live numbers leaked).
    resp = _local_client(app).get("/api/state/pace/v1")
    assert resp.status_code == 200
    assert resp.headers.get("x-snapshot-state") == "stale"
    aged = resp.json()
    assert aged["state"] == "stale"
    assert aged["reason"] == "stale_reading"
    assert all(a["status"] == "unknown" for a in aged["accounts"])
    assert all(a["used_pct"] is None and a["burn_pp_per_h"] is None for a in aged["accounts"])
    assert all(a["five_hour"]["used_pct"] is None for a in aged["accounts"])


def test_daily_brief_pace_bars_render_all_statuses_accessibility_and_staleness():
    """Defect class: daily brief pace bars drop active accounts, fail to cap runs_dry visually at 100%,
    omit non-colour status labels or sign-in flags, fabricate zero for unknown burn, or display stale figures."""
    js_path = machinery_path("api/dashboards/machinery.js")
    index_path = machinery_path("api/dashboards/index.html")
    node_code = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const Machinery = require(process.argv[1]);
const html = fs.readFileSync(process.argv[2], "utf8");
assert.match(html, /id="brief-pace"/);
assert.match(html, /id="brief-pace-content"/);

const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf("<script>") + "<script>".length, after.indexOf("</script>"));
const body = inline.slice(0, inline.indexOf("\nconst FOLD_PANELS = {"));
const api = new Function(
  "Machinery",
  body + "\nreturn {renderBriefPace, formatPaceProjection, formatPaceRates};"
)(Machinery);

const nowMs = Date.parse("2026-12-18T20:00:00Z");
const section = {
  schema_version: "state-pace.v1",
  source: "subscriptions,account_logins",
  observed_at: "2026-12-18T19:59:00Z",
  age_s: 60,
  bound_s: 900,
  state: "partial",
  reason: "some_accounts_unknown",
  active_count: 5,
  accounts: [
    {
      pool: "codex:a", account: "Codex a", provider: "codex", status: "runs_dry", exhausted: false,
      used_pct: 68.0, target_used_pct: 42.5, burn_pp_per_h: 0.95, affordable_pp_per_h: 0.43,
      projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
      runs_out_at: "2026-12-19T13:33:00Z", runs_out_before_reset_s: 41 * 3600,
      resets_at: "2026-12-21T06:33:00Z", resets_in_s: 210000,
      five_hour: {status: "ok", used_pct: 34.0, resets_at: "2026-12-18T22:30:00Z", reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "agy:gemini", account: "AGY Gemini", provider: "agy", status: "leaves_unused", exhausted: false,
      used_pct: 36.0, target_used_pct: 50.0, burn_pp_per_h: 0.43, affordable_pp_per_h: 0.76,
      projected_at_reset_pct: 72.0, projected_unused_pct: 28.0,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "ok", used_pct: 15.0, resets_at: "2026-12-18T23:00:00Z", reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "codex:b", account: "Codex b", provider: "codex", status: "on_pace", exhausted: false,
      used_pct: 50.0, target_used_pct: 50.0, burn_pp_per_h: 0.60, affordable_pp_per_h: 0.60,
      projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "none", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "signed_out", logged_in: false, expires_at: null, problem: true, reason: "signed_out"},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "agy:claude_gpt", account: "AGY Claude/GPT", provider: "agy", status: "unknown",
      status_reason: "too_early_in_window", exhausted: false,
      used_pct: 2.0, target_used_pct: null, burn_pp_per_h: null, affordable_pp_per_h: 0.59,
      projected_at_reset_pct: null, projected_unused_pct: null,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-25T19:00:00Z", resets_in_s: 601200,
      five_hour: {status: "unknown", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "claude:a", account: "Claude a", provider: "claude", status: "unknown",
      status_reason: "no_reading", exhausted: false,
      used_pct: null, target_used_pct: null, burn_pp_per_h: null, affordable_pp_per_h: null,
      projected_at_reset_pct: null, projected_unused_pct: null,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: null, resets_in_s: null,
      five_hour: {status: "unknown", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "expiring_soon", logged_in: true, expires_at: "2026-12-20T12:00:00Z", problem: true, reason: "sign_in_expiring_soon"},
      reading: {status: "unknown", read_at: null, age_s: null, reason: "no_reading"},
    },
  ],
};

const out = api.renderBriefPace(section, {receivedAt: nowMs}, nowMs);
// Plain-English projections & pp/h rates
assert.match(out, /runs dry Sat 13:33 UTC, 41 h before reset/);
assert.match(out, /ends near 72%, 28% unused/);
assert.match(out, /on pace · ends near 100%/);
assert.match(out, /unknown \(too early in window\)/);
assert.match(out, /burn 0\.95 pp\/h · affordable 0\.43 pp\/h/);
assert.match(out, /burn unknown · affordable 0\.59 pp\/h/);
assert.match(out, /burn unknown · affordable unknown/);
// Non-colour badges + display labels
assert.match(out, /Runs dry/);
assert.match(out, /Leaves unused/);
assert.match(out, /On pace/);
assert.match(out, /Unknown/);
assert.match(out, /Gemini account a \(Gemini\)/);
assert.match(out, /Gemini account a \(Claude\/GPT\)/);
// Weekly bar segments, even-pace marker, run-dry cap, and 5-hour mini bar
assert.match(out, /pace-bar-used is-runs-dry" style="width:68%"/);
assert.match(out, /pace-bar-projected is-runs-dry" style="left:68%;width:32%"/);
assert.match(out, /pace-bar-rundry-cap/);
assert.match(out, /pace-bar-target" style="left:42\.5%"/);
assert.match(out, /pace-bar-projected is-leaves-unused" style="left:36%;width:36%"/);
assert.match(out, /pace-5h-fill" style="width:34%"/);
// Sign-in problem flags
assert.match(out, /Signed out/);
assert.match(out, /Sign-in ends/);
// Unknown usage never renders "0% used"
assert.match(out, /used unknown/);
assert.doesNotMatch(out, /\b0% used/);

// Stale aging hides all live usage/burn numbers
const staleOut = api.renderBriefPace(section, {receivedAt: nowMs}, nowMs + 1000 * 1000);
assert.match(staleOut, /Stale reading/);
assert.doesNotMatch(staleOut, /0\.95 pp\/h|68% used|ends near 72%|runs dry Sat 13:33/);
assert.doesNotMatch(staleOut, /pace-5h-fill/);
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(js_path), str(index_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
