"""Tests for /api/state/pace/v1, weekly projection arithmetic, snapshot aging, and daily brief pace bars (#2982)."""

from __future__ import annotations

import json
import math
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import lu_machinery.api.main as api_main
from lu_machinery.api import (
    account_logins,
    delegate_router,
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
            "burn_pp_per_h", "affordable_pp_per_h", "headroom_pp_per_h",
            "headroom_workers", "in_flight", "projected_at_reset_pct",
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


def test_pace_headroom_positive_negative_zero_exhausted_and_stale_worker_math(tmp_path, monkeypatch):
    """Defect class: headroom_pp_per_h diverges from affordable minus burn, headroom_workers diverges
    from _extra_workers or mis-rounds negative drop counts, fabricates worker counts when in_flight
    or burn is zero/missing, reports positive headroom on exhausted pools, or leaks headroom/in_flight
    on stale readings."""
    _write_multi_account_fixture(tmp_path, monkeypatch, end_claude_b=True)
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

    pool_flight = {
        "agy:gemini": 3,   # positive headroom
        "codex:a": 3,      # negative headroom (runs_dry)
        "codex:b": 0,      # zero running -> headroom_workers must be None
        "claude:a": 2,     # exhausted -> never positive headroom
        "agy:claude_gpt": 2,  # unknown burn -> headroom None
        "grok": 4,         # stale reading -> headroom & in_flight withdrawn to None
    }
    pace = state_router.build_pace_snapshot(now=_NOW, in_flight_by_pool=pool_flight)
    budget_pools = state_router._pool_view(state_router._pool_pace(_NOW), pool_flight, now=_NOW)
    by_pool = {row["pool"]: row for row in pace["accounts"]}

    # 1. Positive headroom + positive in_flight: exact parity with state_router._extra_workers
    agy_g = by_pool["agy:gemini"]
    rb_g = budget_pools["agy:gemini"]
    assert agy_g["in_flight"] == 3
    assert agy_g["headroom_pp_per_h"] == pytest.approx(agy_g["affordable_pp_per_h"] - agy_g["burn_pp_per_h"])
    assert agy_g["headroom_pp_per_h"] > 0
    assert agy_g["headroom_pp_per_h"] == pytest.approx(rb_g["pace_deficit_pct_per_hour"])
    expected_extra = state_router._extra_workers(rb_g)
    assert expected_extra == math.floor(agy_g["headroom_pp_per_h"] * 3 / agy_g["burn_pp_per_h"])
    assert agy_g["headroom_workers"] == expected_extra
    assert agy_g["headroom_workers"] == 2

    # 2. Negative headroom + positive in_flight: exact -ceil((-headroom) * in_flight / burn)
    codex_a = by_pool["codex:a"]
    assert codex_a["in_flight"] == 3
    assert codex_a["headroom_pp_per_h"] == pytest.approx(codex_a["affordable_pp_per_h"] - codex_a["burn_pp_per_h"])
    assert codex_a["headroom_pp_per_h"] < 0
    expected_drop = -math.ceil((-codex_a["headroom_pp_per_h"]) * 3 / codex_a["burn_pp_per_h"])
    assert codex_a["headroom_workers"] == expected_drop
    assert codex_a["headroom_workers"] == -2
    # Dropping abs(headroom_workers) leaves burn <= affordable
    remaining_burn = codex_a["burn_pp_per_h"] * (3 - abs(codex_a["headroom_workers"])) / 3
    assert remaining_burn <= codex_a["affordable_pp_per_h"] + 1e-9

    # 3. Zero in_flight -> never fabricates worker delta
    codex_b = by_pool["codex:b"]
    assert codex_b["in_flight"] == 0
    assert codex_b["headroom_pp_per_h"] is not None
    assert codex_b["headroom_workers"] is None

    # 4. Missing in_flight (None) -> headroom_pp_per_h still computed, headroom_workers None
    no_flight = {row["pool"]: row for row in state_router.build_pace_snapshot(now=_NOW)["accounts"]}
    assert no_flight["agy:gemini"]["in_flight"] is None
    assert no_flight["agy:gemini"]["headroom_pp_per_h"] == pytest.approx(agy_g["headroom_pp_per_h"])
    assert no_flight["agy:gemini"]["headroom_workers"] is None

    # 5. Exhausted pool (100% used) never reports positive headroom
    claude_a = by_pool["claude:a"]
    assert claude_a["exhausted"] is True
    assert claude_a["headroom_pp_per_h"] is None
    assert claude_a["headroom_workers"] is None

    # Exhausted pool with explicit affordable==0 and known burn reports -burn and clamps drop at in_flight
    fresh_row = {
        "reading": {"status": "fresh", "read_at": _iso(_NOW - timedelta(seconds=30)), "age_s": 30.0},
        "weekly": {"status": "ok", "used_pct": 100.0, "resets_at": _iso(_NOW + timedelta(hours=40)), "window_minutes": 10080},
        "session": {"status": "none"},
        "pace": {"status": "ok", "lasts_to_reset": False},
    }
    ex_zero = state_router.compute_account_pace(
        "Claude a", "claude:a", "claude", fresh_row,
        {"pace_reason": "weekly_used_up", "required_burn_pct_per_hour": 0.0, "burn_pct_per_hour": 0.8},
        login_row=None, logins_state="ok", thresholds=None, now=_NOW, in_flight=2,
    )
    assert ex_zero["exhausted"] is True
    assert ex_zero["headroom_pp_per_h"] == pytest.approx(-0.8)
    assert ex_zero["headroom_workers"] == -2

    # Exhausted pool with bogus positive affordable must NEVER report positive headroom
    ex_bogus = state_router.compute_account_pace(
        "Claude a", "claude:a", "claude", fresh_row,
        {"pace_reason": "weekly_used_up", "required_burn_pct_per_hour": 0.5, "burn_pct_per_hour": 0.1},
        login_row=None, logins_state="ok", thresholds=None, now=_NOW, in_flight=2,
    )
    assert ex_bogus["exhausted"] is True
    assert ex_bogus["headroom_pp_per_h"] is None
    assert ex_bogus["headroom_workers"] is None

    # 6. Zero burn -> headroom_pp_per_h valid, headroom_workers None; exact zero headroom -> headroom_workers == 0
    active_row = {
        "reading": {"status": "fresh", "read_at": _iso(_NOW - timedelta(seconds=30)), "age_s": 30.0},
        "weekly": {"status": "ok", "used_pct": 40.0, "resets_at": _iso(_NOW + timedelta(hours=84)), "window_minutes": 10080},
        "session": {"status": "none"},
        "pace": {"status": "ok", "lasts_to_reset": True},
    }
    zero_burn = state_router.compute_account_pace(
        "AGY Gemini", "agy:gemini", "agy", active_row,
        {"required_burn_pct_per_hour": 0.5, "burn_pct_per_hour": 0.0},
        login_row=None, logins_state="ok", thresholds=None, now=_NOW, in_flight=2,
    )
    assert zero_burn["headroom_pp_per_h"] == pytest.approx(0.5)
    assert zero_burn["headroom_workers"] is None

    exact_flat = state_router.compute_account_pace(
        "AGY Gemini", "agy:gemini", "agy", active_row,
        {"required_burn_pct_per_hour": 0.5, "burn_pct_per_hour": 0.5},
        login_row=None, logins_state="ok", thresholds=None, now=_NOW, in_flight=2,
    )
    assert exact_flat["headroom_pp_per_h"] == 0.0
    assert exact_flat["headroom_workers"] == 0

    # 7. Stale reading withdraws headroom_pp_per_h, headroom_workers, AND in_flight to None
    grok = by_pool["grok"]
    assert grok["reading"]["status"] == "stale"
    assert grok["headroom_pp_per_h"] is None
    assert grok["headroom_workers"] is None
    assert grok["in_flight"] is None


def test_pace_and_brief_wire_cached_in_flight_without_waking_active_snapshot(tmp_path, monkeypatch):
    """Defect class: /api/state/pace/v1 or /api/monitor/brief/v1 omits cached in_flight counts,
    wakes a dormant delegate snapshot on request, or fabricates 0 when active snapshot is stale/incomplete."""
    _write_multi_account_fixture(tmp_path, monkeypatch, now=datetime.now(UTC))
    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx)
    local = _local_client(app)

    wake_calls: list[bool] = []
    cached_active = {
        "live_by_server": {"main": 4},
        "tasks": [
            {"agent": "codex", "codex_account": "sub"},
            {"agent": "codex", "codex_account": "sub"},
            {"agent": "agy", "agy_account": "a", "model": "gemini-4-neon-high"},
            {"agent": "agy", "agy_account": "a", "model": "gemini-4-neon-high"},
        ],
    }

    def _read_stored(*, wake: bool = True) -> tuple[dict[str, Any], float]:
        wake_calls.append(wake)
        return cached_active, 3.0

    monkeypatch.setattr(delegate_router, "active_snapshot", lambda _ctx: SimpleNamespace(read_stored=_read_stored))

    pace_resp = local.get("/api/state/pace/v1")
    brief_resp = local.get("/api/monitor/brief/v1")
    assert pace_resp.status_code == 200
    assert brief_resp.status_code == 200
    assert wake_calls and all(w is False for w in wake_calls)

    for payload in (pace_resp.json(), brief_resp.json()["pace"]):
        by_pool = {a["pool"]: a for a in payload["accounts"]}
        assert by_pool["codex:a"]["in_flight"] == 2
        assert by_pool["codex:a"]["headroom_workers"] == -2
        assert by_pool["agy:gemini"]["in_flight"] == 2
        assert by_pool["agy:gemini"]["headroom_workers"] == 1
        assert by_pool["codex:b"]["in_flight"] == 0
        assert by_pool["codex:b"]["headroom_workers"] is None
        assert by_pool["grok"]["in_flight"] is None

    # Stale (>60s) active snapshot must yield in_flight=None, never fabricated 0
    monkeypatch.setattr(
        delegate_router,
        "active_snapshot",
        lambda _ctx: SimpleNamespace(read_stored=lambda *, wake=True: (cached_active, 90.0)),
    )
    stale_workers_resp = local.get("/api/state/pace/v1")
    assert stale_workers_resp.status_code == 200
    assert all(a["in_flight"] is None and a["headroom_workers"] is None for a in stale_workers_resp.json()["accounts"])


def test_pace_route_contract_and_snapshot_store_aging(tmp_path, monkeypatch):
    """Defect class: /api/state/pace/v1 lacks an exact route contract, serves stale cached pace figures
    as fresh in snapshot mode, or leaks to public callers in snapshot mode."""
    contract = contract_for_route("/api/state/pace/v1")
    assert contract is not None
    assert contract.pattern == "/api/state/pace/v1"
    assert contract.match == "exact"
    assert contract.mutates is False
    assert contract.response_schema_version == "state-pace.v1"
    assert "headroom_pp_per_h" in contract.purpose
    assert "headroom_workers" in contract.purpose
    assert "in_flight" in contract.purpose

    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY["state:pace:v1"]
    assert spec.path == "/api/state/pace/v1"
    assert spec.scope == "local_only"
    assert spec.aging_kind == "pace"

    _write_multi_account_fixture(tmp_path, monkeypatch, now=_NOW)
    sample = state_router.build_pace_snapshot(
        now=_NOW,
        in_flight_by_pool={"codex:a": 3, "agy:gemini": 2, "codex:b": 1},
    )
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
    assert all(
        a["headroom_pp_per_h"] is None and a["headroom_workers"] is None and a["in_flight"] is None
        for a in aged["accounts"]
    )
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
  body + "\nreturn {renderBriefPace, formatPaceProjection, formatPaceRates, formatPaceHeadroom};"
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
  active_count: 6,
  accounts: [
    {
      pool: "codex:a", account: "Codex a", provider: "codex", status: "runs_dry", exhausted: false,
      used_pct: 68.0, target_used_pct: 42.5, burn_pp_per_h: 0.95, affordable_pp_per_h: 0.43,
      headroom_pp_per_h: -0.52, headroom_workers: -2, in_flight: 3,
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
      headroom_pp_per_h: 0.33, headroom_workers: 2, in_flight: 3,
      projected_at_reset_pct: 72.0, projected_unused_pct: 28.0,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "ok", used_pct: 15.0, resets_at: "2026-12-18T23:00:00Z", reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "codex:b", account: "Codex b", provider: "codex", status: "on_pace", exhausted: false,
      used_pct: 50.0, target_used_pct: 50.0, burn_pp_per_h: 0.60, affordable_pp_per_h: 0.70,
      headroom_pp_per_h: 0.10, headroom_workers: 0, in_flight: 1,
      projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "none", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "signed_out", logged_in: false, expires_at: null, problem: true, reason: "signed_out"},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "claude:b", account: "Claude b", provider: "claude", status: "leaves_unused", exhausted: false,
      used_pct: 30.0, target_used_pct: 50.0, burn_pp_per_h: 0.35, affordable_pp_per_h: 0.65,
      headroom_pp_per_h: 0.30, headroom_workers: null, in_flight: 0,
      projected_at_reset_pct: 60.0, projected_unused_pct: 40.0,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "ok", used_pct: 12.0, resets_at: "2026-12-18T23:00:00Z", reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "agy:claude_gpt", account: "AGY Claude/GPT", provider: "agy", status: "unknown",
      status_reason: "too_early_in_window", exhausted: false,
      used_pct: 2.0, target_used_pct: null, burn_pp_per_h: null, affordable_pp_per_h: 0.59,
      headroom_pp_per_h: null, headroom_workers: null, in_flight: 1,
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
      headroom_pp_per_h: null, headroom_workers: null, in_flight: null,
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
// Per-pool headroom next to projection
assert.match(out, /pace-headroom is-neg">headroom -0\.52 pp\/h \(drop 2 workers\)<\/span>/);
assert.match(out, /pace-headroom is-pos">headroom \+0\.33 pp\/h \(\+2 workers\)<\/span>/);
assert.match(out, /pace-headroom is-pos">headroom \+0\.10 pp\/h \(\+0 extra, 1 running\)<\/span>/);
assert.match(out, /pace-headroom is-pos">headroom \+0\.30 pp\/h \(0 running\)<\/span>/);
assert.match(out, /pace-headroom is-unknown">headroom unknown<\/span>/);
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

// Stale aging hides all live usage/burn/headroom/worker numbers
const staleOut = api.renderBriefPace(section, {receivedAt: nowMs}, nowMs + 1000 * 1000);
assert.match(staleOut, /Stale reading/);
assert.doesNotMatch(staleOut, /0\.95 pp\/h|68% used|ends near 72%|runs dry Sat 13:33|-0\.52 pp\/h|\+0\.33 pp\/h|drop 2 workers|\+2 workers|0 running/);
assert.match(staleOut, /pace-headroom is-unknown">headroom unknown<\/span>/);
assert.doesNotMatch(staleOut, /pace-5h-fill/);
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(js_path), str(index_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
