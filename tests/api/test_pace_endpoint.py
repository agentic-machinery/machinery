"""Tests for /api/state/pace/v1, weekly projection arithmetic, snapshot aging, and daily brief pace bars (#2982)."""

from __future__ import annotations

import asyncio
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
    ai_accounts,
    delegate_router,
    pool_burn_attribution,
    runtime_router,
    snapshot_collector,
    snapshot_store,
    state_helpers,
    state_router,
    subscription_usage,
    subscriptions,
)
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.route_contracts import contract_for_route
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import pool_pace

_NOW = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
_PROCESS_READINGS = subscriptions.READINGS


@pytest.fixture(autouse=True)
def _shown_accounts(monkeypatch: pytest.MonkeyPatch, even_use: type) -> None:
    """Every account in these fixtures was used evenly, and no test sees another one's readings."""
    monkeypatch.setattr(subscriptions, "closed_pools", frozenset)  # the Grok row is these fixtures' stale account


def _judged(used: float, hours: float, burn: float, required: float, **verdict: Any) -> dict[str, Any]:
    """Monitor's verdict for a pool that is read now, with the forecast that belongs to its measured burn."""
    forecast = subscriptions._forecast(
        {"status": "fresh", "read_at": _iso(_NOW), "age_s": 0},
        {"status": "ok", "used_pct": used, "resets_at": _iso(_NOW + timedelta(hours=hours))}, burn, None,
        {"material_leftover_pct": 5.0, "urgent_reset_hours": 72.0}, _NOW)
    return {"required_burn_pct_per_hour": required, "burn_pct_per_hour": burn, "unspent_headroom": forecast, **verdict}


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
            "headroom_workers", "recent_burn_pp_per_h", "recent_avg_workers",
            "in_flight", "projected_at_reset_pct",
            "runs_out_at", "resets_at", "target_at", "deadline_at", "five_hour", "sign_in", "reading",
        } <= set(acct)
        assert {"used_pct", "resets_at"} <= set(acct["five_hour"])
        assert acct["status"] in state_router.PACE_STATUSES

    # /api/monitor/brief/v1 embeds the exact same pace structure.
    brief_resp = local.get("/api/monitor/brief/v1")
    assert brief_resp.status_code == 200
    brief_pace = brief_resp.json()["pace"]
    assert brief_pace["schema_version"] == "state-pace.v1"
    assert [a["pool"] for a in brief_pace["accounts"]] == [a["pool"] for a in body["accounts"]]


def _pool_burn_fixture(entries: dict[str, tuple[float | None, float | None]], *, age_s: float = 60.0) -> dict[str, Any]:
    """Build a fresh pool_burn_attribution-shaped snapshot for headroom_workers tests."""
    pools: dict[str, Any] = {}
    for pool, (burn_1h, avg_workers) in entries.items():
        pools[pool] = {
            "reading_state": "known",
            "reading_age_s": age_s,
            "burn": {
                "1h": {"pp_per_hour": burn_1h, "reason": None if burn_1h is not None else "no_baseline"},
                "15m": {"pp_per_hour": burn_1h, "reason": None if burn_1h is not None else "no_baseline"},
            },
            "avg_workers_1h": avg_workers,
        }
    return {"pools": pools, "tasks": []}


def test_pace_headroom_positive_negative_zero_exhausted_and_stale_worker_math(tmp_path, monkeypatch):
    """Defect class: headroom_pp_per_h diverges from affordable minus burn, headroom_workers falls
    back to whole-window burn / in_flight instead of recent per-worker burn, mis-rounds drop counts,
    fabricates worker counts when recent burn/workers or in_flight is zero/missing, reports positive
    headroom on exhausted/runs_dry pools, or leaks headroom/recent-burn/in_flight on stale readings."""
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
        "agy:gemini": 3,      # positive headroom
        "codex:a": 3,         # negative headroom (runs_dry)
        "codex:b": 0,         # zero running
        "claude:a": 2,        # exhausted -> never positive headroom
        "agy:claude_gpt": 2,  # unknown burn -> headroom None
        "grok": 4,            # stale reading -> headroom, recent burn & in_flight withdrawn to None
    }
    pool_burn = _pool_burn_fixture({
        # per_worker_burn = 0.45 / 3.0 = 0.15 pp/h/worker -> floor(0.333 / 0.15) = 2
        "agy:gemini": (0.45, 3.0),
        # per_worker_burn = 0.75 / 2.5 = 0.30 pp/h/worker -> -min(3, ceil(0.476 / 0.30)) = -2
        "codex:a": (0.75, 2.5),
        # per_worker_burn = 0.60 / 1.0 = 0.60 pp/h/worker; headroom ~= 0.0 -> 0
        "codex:b": (0.60, 1.0),
        "claude:a": (0.80, 2.0),
        "agy:claude_gpt": (0.50, 2.0),
        "grok": (0.90, 4.0),
    })
    pace = state_router.build_pace_snapshot(now=_NOW, in_flight_by_pool=pool_flight, pool_burn=pool_burn)
    by_pool = {row["pool"]: row for row in pace["accounts"]}

    # 1. Positive headroom: uses recent per-worker burn (recent_burn / recent_avg_workers)
    agy_g = by_pool["agy:gemini"]
    assert agy_g["in_flight"] == 3
    assert agy_g["headroom_pp_per_h"] == pytest.approx(agy_g["affordable_pp_per_h"] - agy_g["burn_pp_per_h"])
    assert agy_g["headroom_pp_per_h"] > 0
    assert agy_g["recent_burn_pp_per_h"] == pytest.approx(0.45)
    assert agy_g["recent_avg_workers"] == pytest.approx(3.0)
    assert agy_g["headroom_workers"] == math.floor(agy_g["headroom_pp_per_h"] / (0.45 / 3.0))
    assert agy_g["headroom_workers"] == 2

    # Positive headroom works even when in_flight == 0 or None, provided recent 1h burn & workers exist.
    zero_flight_pos = {
        row["pool"]: row
        for row in state_router.build_pace_snapshot(
            now=_NOW, in_flight_by_pool={"agy:gemini": 0}, pool_burn=pool_burn
        )["accounts"]
    }["agy:gemini"]
    assert zero_flight_pos["in_flight"] == 0
    assert zero_flight_pos["headroom_workers"] == 2

    # 2. Negative headroom + positive in_flight: -min(in_flight, ceil((-headroom) / per_worker_burn))
    codex_a = by_pool["codex:a"]
    assert codex_a["in_flight"] == 3
    assert codex_a["headroom_pp_per_h"] == pytest.approx(codex_a["affordable_pp_per_h"] - codex_a["burn_pp_per_h"])
    assert codex_a["headroom_pp_per_h"] < 0
    assert codex_a["headroom_workers"] == -math.ceil((-codex_a["headroom_pp_per_h"]) / (0.75 / 2.5))
    assert codex_a["headroom_workers"] == -2

    # Negative headroom with in_flight == 0 or None never says "drop N" -> headroom_workers is None
    zero_flight_neg = {
        row["pool"]: row
        for row in state_router.build_pace_snapshot(
            now=_NOW, in_flight_by_pool={"codex:a": 0}, pool_burn=pool_burn
        )["accounts"]
    }["codex:a"]
    assert zero_flight_neg["headroom_pp_per_h"] < 0
    assert zero_flight_neg["in_flight"] == 0
    assert zero_flight_neg["headroom_workers"] is None

    # 3. Missing pool_burn NEVER falls back to whole-window burn / in_flight
    no_burn = {
        row["pool"]: row
        for row in state_router.build_pace_snapshot(now=_NOW, in_flight_by_pool=pool_flight)["accounts"]
    }
    assert no_burn["agy:gemini"]["in_flight"] == 3
    assert no_burn["agy:gemini"]["headroom_pp_per_h"] == pytest.approx(agy_g["headroom_pp_per_h"])
    assert no_burn["agy:gemini"]["headroom_workers"] is None
    assert no_burn["codex:a"]["headroom_pp_per_h"] == pytest.approx(codex_a["headroom_pp_per_h"])
    assert no_burn["codex:a"]["headroom_workers"] is None

    # 4. Exhausted pool (100% used) never reports positive headroom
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
        _judged(100.0, 40, 0.8, 0.0, pace_reason="weekly_used_up"),
        login_row=None, logins_state="ok", now=_NOW, in_flight=2,
        recent_burn_pp_per_h=0.6, recent_avg_workers=2.0,
    )
    assert ex_zero["exhausted"] is True
    assert ex_zero["headroom_pp_per_h"] == pytest.approx(-0.8)
    # ceil(0.8 / 0.3) = 3, clamped to in_flight=2 -> -2
    assert ex_zero["headroom_workers"] == -2

    # Exhausted pool with bogus positive affordable must NEVER report positive headroom
    ex_bogus = state_router.compute_account_pace(
        "Claude a", "claude:a", "claude", fresh_row,
        _judged(100.0, 40, 0.1, 0.5, pace_reason="weekly_used_up"),
        login_row=None, logins_state="ok", now=_NOW, in_flight=2,
        recent_burn_pp_per_h=0.6, recent_avg_workers=2.0,
    )
    assert ex_bogus["exhausted"] is True
    assert ex_bogus["headroom_pp_per_h"] is None
    assert ex_bogus["headroom_workers"] is None

    # 5. Zero recent burn or zero recent workers -> headroom_pp_per_h valid, headroom_workers None
    active_row = {
        "reading": {"status": "fresh", "read_at": _iso(_NOW - timedelta(seconds=30)), "age_s": 30.0},
        "weekly": {"status": "ok", "used_pct": 40.0, "resets_at": _iso(_NOW + timedelta(hours=84)), "window_minutes": 10080},
        "session": {"status": "none"},
        "pace": {"status": "ok", "lasts_to_reset": True},
    }
    zero_recent_burn = state_router.compute_account_pace(
        "AGY Gemini", "agy:gemini", "agy", active_row,
        _judged(40.0, 84, 0.2, 0.5),
        login_row=None, logins_state="ok", now=_NOW, in_flight=2,
        recent_burn_pp_per_h=0.0, recent_avg_workers=2.0,
    )
    assert zero_recent_burn["headroom_pp_per_h"] == pytest.approx(0.3)
    assert zero_recent_burn["headroom_workers"] is None

    zero_recent_workers = state_router.compute_account_pace(
        "AGY Gemini", "agy:gemini", "agy", active_row,
        _judged(40.0, 84, 0.2, 0.5),
        login_row=None, logins_state="ok", now=_NOW, in_flight=2,
        recent_burn_pp_per_h=0.4, recent_avg_workers=0.0,
    )
    assert zero_recent_workers["headroom_pp_per_h"] == pytest.approx(0.3)
    assert zero_recent_workers["headroom_workers"] is None

    # Exact zero headroom with valid recent per-worker burn -> headroom_workers == 0
    exact_flat = state_router.compute_account_pace(
        "AGY Gemini", "agy:gemini", "agy", active_row,
        _judged(40.0, 84, 0.5, 0.5),
        login_row=None, logins_state="ok", now=_NOW, in_flight=2,
        recent_burn_pp_per_h=0.6, recent_avg_workers=2.0,
    )
    assert exact_flat["headroom_pp_per_h"] == 0.0
    assert exact_flat["headroom_workers"] == 0

    # 6. Stale reading withdraws headroom_pp_per_h, headroom_workers, recent burn/workers, AND in_flight
    grok = by_pool["grok"]
    assert grok["reading"]["status"] == "stale"
    assert grok["headroom_pp_per_h"] is None
    assert grok["headroom_workers"] is None
    assert grok["recent_burn_pp_per_h"] is None
    assert grok["recent_avg_workers"] is None
    assert grok["in_flight"] is None


def test_pace_shipped_pool_pace_yaml_runs_dry_never_shows_positive_headroom(tmp_path, monkeypatch, even_use):
    """Defect class (F2): an earlier deplete_within_hours target causes a runs_dry Claude row to emit
    positive headroom_pp_per_h and +N workers alongside 'Runs dry before reset'; shipped Claude pools
    target their full weekly reset (#3584)."""
    import copy

    shipped_cfg = subscriptions.read_pace_config()
    assert shipped_cfg["subscription_pools"]["claude:a"]["deplete_within_hours"] is None
    assert shipped_cfg["subscription_pools"]["claude:b"]["deplete_within_hours"] is None
    cfg_84 = copy.deepcopy(shipped_cfg)
    cfg_84["subscription_pools"]["claude:a"]["deplete_within_hours"] = 84
    cfg_84["subscription_pools"]["claude:b"]["deplete_within_hours"] = 84

    # Probe cases from rev-2999-r2:
    # - claude:a: 45% used 60h into 168h window (108h to reset, 24h to 84h target), 3 workers
    # - claude:b: 50% used 70h into 168h window (98h to reset, 14h to 84h target), 3 workers
    read_fresh = _iso(_NOW - timedelta(seconds=30))
    reset_60h = _iso(_NOW + timedelta(hours=108))
    reset_70h = _iso(_NOW + timedelta(hours=98))
    expected_target_a = _iso(_NOW + timedelta(hours=24))
    expected_target_b = _iso(_NOW + timedelta(hours=14))

    cache_file = tmp_path / "codexbar.json"
    cache_file.write_text(json.dumps({"written_at": read_fresh, "pools": {}}), encoding="utf-8")
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache_file))
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: False)
    ends_file = tmp_path / "subscription_ends.json"
    ends_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(ends_file))

    monitor_records = {
        "claude:a": {
            "freshness": "fresh",
            "fetched_at": read_fresh,
            "windows": {
                "weekly": {"used_pct": 45.0, "resets_at": reset_60h, "window_minutes": 10080},
            },
        },
        "claude:b": {
            "freshness": "fresh",
            "fetched_at": read_fresh,
            "windows": {
                "weekly": {"used_pct": 50.0, "resets_at": reset_70h, "window_minutes": 10080},
            },
        },
        "grok": None,
    }
    monkeypatch.setattr(
        subscriptions,
        "get_provider_usage_data",
        lambda provider, *, kick_refresh=False: monitor_records.get(provider),
    )

    pool_burn = _pool_burn_fixture({
        "claude:a": (0.75, 3.0),  # 0.25 pp/h/worker
        "claude:b": (0.75, 3.0),  # 0.25 pp/h/worker
    })
    snap = subscriptions.subscriptions_snapshot(now=_NOW)
    states = subscriptions.pool_statuses(snap, config=cfg_84, now=_NOW, readings=even_use())
    pace = state_router.build_pace_snapshot(
        now=_NOW,
        in_flight_by_pool={"claude:a": 3, "claude:b": 3},
        pool_burn=pool_burn,
        snapshot=snap,
        config=cfg_84,
        pool_states=states,
    )
    by_pool = {row["pool"]: row for row in pace["accounts"]}

    for pool_id, used_pct, hours_to_reset, exp_target in (
        ("claude:a", 45.0, 108.0, expected_target_a),
        ("claude:b", 50.0, 98.0, expected_target_b),
    ):
        row = by_pool[pool_id]
        # Confirm the underlying verdict DOES have the earlier 84h target (higher required rate).
        assert states[pool_id]["required_burn_pct_per_hour"] > row["burn_pp_per_h"]
        # Weekly pace row is runs_dry AND aligns affordable/headroom with weekly reset horizon.
        assert row["status"] == "runs_dry"
        assert row["target_at"] == exp_target
        assert row["affordable_pp_per_h"] == pytest.approx((100.0 - used_pct) / hours_to_reset, rel=1e-4)
        assert row["headroom_pp_per_h"] is not None and row["headroom_pp_per_h"] < 0
        assert row["headroom_workers"] is not None and row["headroom_workers"] < 0
        # Weekly even pace marker is below actual used_pct (no visual contradiction).
        assert row["target_used_pct"] is not None and row["target_used_pct"] < used_pct

    # After 84h elapsed (e.g. 96h elapsed, 72h to reset), target == reset so target_at is None.
    reset_96h = _iso(_NOW + timedelta(hours=72))
    monitor_records["claude:a"]["windows"]["weekly"] = {
        "used_pct": 70.0, "resets_at": reset_96h, "window_minutes": 10080,
    }
    snap_late = subscriptions.subscriptions_snapshot(now=_NOW)
    states_late = subscriptions.pool_statuses(snap_late, config=cfg_84, now=_NOW, readings=even_use())
    pace_late = state_router.build_pace_snapshot(
        now=_NOW,
        in_flight_by_pool={"claude:a": 3},
        pool_burn=pool_burn,
        snapshot=snap_late,
        config=cfg_84,
        pool_states=states_late,
    )
    claude_late = {r["pool"]: r for r in pace_late["accounts"]}["claude:a"]
    assert claude_late["status"] == "runs_dry"
    assert claude_late["target_at"] is None
    assert claude_late["headroom_pp_per_h"] < 0
    assert claude_late["headroom_workers"] < 0

    # Defense-in-depth invariant: even synthetic contradictory inputs with status==runs_dry
    # must never emit headroom_pp_per_h > 0 or headroom_workers > 0.
    synthetic_row = {
        "reading": {"status": "fresh", "read_at": read_fresh, "age_s": 30.0},
        "weekly": {"status": "ok", "used_pct": 45.0, "resets_at": reset_60h, "window_minutes": 10080},
        "session": {"status": "none"},
        "pace": {"status": "ok", "lasts_to_reset": False},
    }
    guarded = state_router.compute_account_pace(
        "Claude a", "claude:a", "claude", synthetic_row,
        _judged(45.0, 108, 0.6, 2.0, pace_reason="runs_out_before_reset"),
        login_row=None, logins_state="ok", now=_NOW, in_flight=3,
        recent_burn_pp_per_h=0.75, recent_avg_workers=3.0,
    )
    assert guarded["status"] == "runs_dry"
    assert guarded["headroom_pp_per_h"] is None
    assert guarded["headroom_workers"] is None


@pytest.mark.parametrize(
    ("plan", "used_pct", "deadline_h", "expected_status"),
    [
        # The plan's deadline (a limit reset that expires before the weekly reset) is the deadline.
        ({"deadline": 67.0}, 24.0, 67.0, "leaves_unused"),
        # A bound deadline still governs when it coincides with the 84-hour routing target.
        ({"deadline": 54.0}, 24.0, 54.0, "leaves_unused"),
        ({"deadline": 67.0, "cto_reserve_pct": 1.0}, 24.0, 67.0, "leaves_unused"),
        ({"deadline": 67.0}, 80.0, 67.0, "runs_dry"),
        # No usable deadline: the weekly reset stays the deadline.
        (None, 24.0, 138.0, "runs_dry"),
        ({"cto_reserve_pct": 1.0}, 24.0, 138.0, "runs_dry"),
        ({"deadline": -1.0}, 24.0, 138.0, "runs_dry"),
        ({"deadline": 67.0, "after": 5.0}, 24.0, 138.0, "runs_dry"),
        ({"deadline": 67.0, "window_resets_at": 100.0}, 24.0, 138.0, "runs_dry"),
    ],
    ids=["deadline", "matches-model-target", "deadline-and-reserve", "dry-before-deadline", "no-plan", "reserve-only", "expired", "not-started", "other-window"],
)
def test_pace_view_and_routing_budget_use_the_same_configured_deadline(
    tmp_path, monkeypatch, plan, used_pct, deadline_h, expected_status, even_use,
):
    """Defect class: two views of one account count to different deadlines. The pace view counted to the
    weekly reset ("runs dry, drop workers") while the routing budget paced to the earlier deadline in the
    drain plan file ("behind target")."""
    read_at = _iso(_NOW)
    reset = _iso(_NOW + timedelta(hours=138))  # 30h into the 168h window
    cache_file = tmp_path / "codexbar.json"
    cache_file.write_text(json.dumps({"written_at": read_at, "pools": {}}), encoding="utf-8")
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache_file))
    ends_file = tmp_path / "subscription_ends.json"
    ends_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(ends_file))
    reading = {
        "freshness": "fresh",
        "fetched_at": read_at,
        "windows": {"weekly": {"used_pct": used_pct, "resets_at": reset, "window_minutes": 10080}},
    }
    monkeypatch.setattr(
        subscriptions, "get_provider_usage_data",
        lambda provider, *, kick_refresh=False: reading if provider == "claude:a" else None,
    )
    if plan is not None:
        entry = {
            key: value if key == "cto_reserve_pct" else _iso(_NOW + timedelta(hours=value))
            for key, value in {"window_resets_at": 138.0, **plan}.items()
        }
        plan_file = tmp_path / "drain.json"
        plan_file.write_text(json.dumps({"claude:a": entry}), encoding="utf-8")
        monkeypatch.setenv(subscriptions.DRAIN_PLAN_ENV, str(plan_file))

    config = subscriptions.read_pace_config()
    config["subscription_pools"]["claude:a"]["deplete_within_hours"] = 84
    snap = subscriptions.subscriptions_snapshot(now=_NOW)
    budget = subscriptions.pool_statuses(snap, config=config, now=_NOW, readings=even_use())["claude:a"]
    pace = state_router.build_pace_snapshot(now=_NOW, snapshot=snap, config=config, pool_states={"claude:a": budget})
    row = next(item for item in pace["accounts"] if item["pool"] == "claude:a")

    assert row["resets_at"] == reset
    assert row["deadline_at"] == _iso(_NOW + timedelta(hours=deadline_h))
    assert row["affordable_pp_per_h"] == pytest.approx((100.0 - used_pct) / deadline_h)
    assert row["status"] == expected_status
    if deadline_h < 138.0:
        assert budget["target_at"] == row["deadline_at"]
        assert row["affordable_pp_per_h"] == pytest.approx(budget["required_burn_pct_per_hour"])
        assert row["headroom_pp_per_h"] == pytest.approx(budget["pace_deficit_pct_per_hour"])
        assert row["projected_unused_pct"] == pytest.approx(budget["projected_left_at_target_pct"], abs=0.5)
        assert row["target_used_pct"] == budget["target_used_pct"]
        assert row["runs_out_at"] == budget["runs_out_at"]
        if budget["runs_out_at"] is not None:
            left = subscriptions._moment(row["deadline_at"]) - subscriptions._moment(budget["runs_out_at"])
            assert row["runs_out_before_reset_s"] == pytest.approx(left.total_seconds(), abs=1)


def test_pace_headroom_workers_quiet_window_with_new_workers_uses_recent_burn(tmp_path, monkeypatch):
    """Defect class (F3): whole-window burn divided by instantaneous in_flight produces absurd
    +121 workers after a quiet 96h period when 5 workers just started 1 minute ago."""
    read_now = _iso(_NOW)
    reset_96h = _iso(_NOW + timedelta(hours=72))  # 96h elapsed, 72h left
    cache_file = tmp_path / "codexbar.json"
    cache_file.write_text(
        json.dumps({
            "written_at": read_now,
            "pools": {
                "Codex a": {
                    "read_at": read_now,
                    "usage": {
                        "usage": {
                            "secondary": {"usedPercent": 5.0, "resetsAt": reset_96h, "windowMinutes": 10080},
                        },
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache_file))
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: False)
    monkeypatch.setattr(subscriptions, "get_provider_usage_data", lambda *_a, **_k: None)
    ends_file = tmp_path / "subscription_ends.json"
    ends_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(ends_file))

    # Real pool_burn_attribution pipeline: 5 workers started 1 minute ago burned 0.5 pp in that minute
    # (4.5% -> 5.0% over 60m => recent 1h burn = 0.5 pp/h; avg_workers_1h = 5 * 60 / 3600 = 1/12;
    # per_worker_burn = 0.5 / (1/12) = 6.0 pp/h/worker).
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    for i in range(5):
        (tasks_dir / f"new-w{i}.json").write_text(
            json.dumps({
                "schema_version": 2,
                "task_id": f"new-w{i}",
                "run_nonce": f"nonce-{i}",
                "agent": "codex",
                "codex_account": "sub",
                "model": "gpt-6.2-sol",
                "mode": "workspace-write",
                "repo": "machinery",
                "hard_timeout": 28800,
                "status": "running",
                "started_at": _iso(_NOW - timedelta(minutes=1)),
                "finished_at": None,
            }),
            encoding="utf-8",
        )
    history = tmp_path / "quota_history.jsonl"
    history.write_text(
        json.dumps({
            "provider": "codex",
            "slot": "codex:a",
            "window": "weekly",
            "observed_at": _iso(_NOW - timedelta(minutes=60)),
            "source_observed_at": _iso(_NOW - timedelta(minutes=60)),
            "used_percent": 4.5,
            "resets_at": reset_96h,
            "status": "known",
            "reason": None,
        }) + "\n",
        encoding="utf-8",
    )
    budget = {
        "pools": {"codex:a": {}},
        "codex_accounts": {
            "codex:a": {
                "codexbar": {
                    "fetched_at": read_now,
                    "weekly_used_pct": 5.0,
                    "weekly_resets_at": reset_96h,
                    "freshness": "fresh",
                    "stale": False,
                },
            },
        },
    }
    collected_burn = pool_burn_attribution.collect(
        budget,
        tasks_dir,
        lambda agent, record: state_router._in_flight_pool_key(agent, record, None),
        now=_NOW,
        history_path=history,
        sessions=pool_burn_attribution.SessionReader(),
    )
    assert collected_burn["pools"]["codex:a"]["burn"]["1h"]["pp_per_hour"] == pytest.approx(0.5)
    assert collected_burn["pools"]["codex:a"]["avg_workers_1h"] == pytest.approx(5.0 / 60.0)

    pace = state_router.build_pace_snapshot(
        now=_NOW,
        in_flight_by_pool={"codex:a": 5},
        pool_burn=collected_burn,
    )
    codex_a = {r["pool"]: r for r in pace["accounts"]}["codex:a"]
    # Whole-window burn is ~0.052 pp/h, affordable is 95/72 = 1.3194 pp/h, headroom = +1.2674 pp/h.
    # Old buggy formula gave floor(1.2674 * 5 / 0.052) = +121 workers!
    # With true per_worker_burn = 6.0 pp/h/worker -> floor(1.2674 / 6.0) = 0 extra workers.
    assert codex_a["headroom_pp_per_h"] == pytest.approx(95.0 / 72.0 - 5.0 / 96.0, rel=1e-3)
    assert codex_a["recent_burn_pp_per_h"] == pytest.approx(0.5)
    assert codex_a["recent_avg_workers"] == pytest.approx(5.0 / 60.0)
    assert codex_a["headroom_workers"] == 0

    # When no 1h baseline exists (brand-new window / empty history), headroom_workers MUST be None.
    empty_history = tmp_path / "empty_history.jsonl"
    empty_history.write_text("", encoding="utf-8")
    no_baseline_burn = pool_burn_attribution.collect(
        budget,
        tasks_dir,
        lambda agent, record: state_router._in_flight_pool_key(agent, record, None),
        now=_NOW,
        history_path=empty_history,
        sessions=pool_burn_attribution.SessionReader(),
    )
    assert no_baseline_burn["pools"]["codex:a"]["burn"]["1h"]["reason"] == "no_baseline"
    pace_no_base = state_router.build_pace_snapshot(
        now=_NOW,
        in_flight_by_pool={"codex:a": 5},
        pool_burn=no_baseline_burn,
    )
    codex_no_base = {r["pool"]: r for r in pace_no_base["accounts"]}["codex:a"]
    assert codex_no_base["headroom_pp_per_h"] == pytest.approx(codex_a["headroom_pp_per_h"])
    assert codex_no_base["recent_burn_pp_per_h"] is None
    assert codex_no_base["headroom_workers"] is None


def test_pace_headroom_workers_heavy_history_tracks_1h_workers_not_instantaneous_in_flight(tmp_path, monkeypatch):
    """Defect class (F3): dividing whole-window burn by instantaneous in_flight changes the required
    worker drop from 1 to 7 for the same -0.556 pp/h deficit when in_flight varies from 1 to 10."""
    read_now = _iso(_NOW)
    reset_96h = _iso(_NOW + timedelta(hours=72))  # 80% used after 96h -> burn 0.8333, affordable 0.2778, headroom -0.5556
    cache_file = tmp_path / "codexbar.json"
    cache_file.write_text(
        json.dumps({
            "written_at": read_now,
            "pools": {
                "Codex a": {
                    "read_at": read_now,
                    "usage": {
                        "usage": {
                            "secondary": {"usedPercent": 80.0, "resetsAt": reset_96h, "windowMinutes": 10080},
                        },
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv(subscriptions.CACHE_ENV, str(cache_file))
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: False)
    monkeypatch.setattr(subscriptions, "get_provider_usage_data", lambda *_a, **_k: None)
    ends_file = tmp_path / "subscription_ends.json"
    ends_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LU_SUBSCRIPTION_ENDS_FILE", str(ends_file))

    # 2 workers ran across the full last hour and burned 0.60 pp/h -> per_worker_burn = 0.30 pp/h/worker.
    # Deficit is -0.5556 pp/h -> ceil(0.5556 / 0.30) = 2 workers to drop regardless of whether 10 or 3 are live.
    burn_2w = _pool_burn_fixture({"codex:a": (0.60, 2.0)})
    results = {}
    for live in (10, 3, 1, 0):
        pace = state_router.build_pace_snapshot(
            now=_NOW,
            in_flight_by_pool={"codex:a": live},
            pool_burn=burn_2w,
        )
        results[live] = {r["pool"]: r for r in pace["accounts"]}["codex:a"]

    assert results[10]["headroom_pp_per_h"] == pytest.approx(20.0 / 72.0 - 80.0 / 96.0, rel=1e-3)
    # Consistent -2 drop for 10 and 3 live workers (NOT -7 for 10!); clamped to -1 when only 1 runs; None at 0.
    assert results[10]["headroom_workers"] == -2
    assert results[3]["headroom_workers"] == -2
    assert results[1]["headroom_workers"] == -1
    assert results[0]["headroom_workers"] is None


def test_pace_headroom_workers_withdrawn_on_stale_or_missing_pool_burn(tmp_path, monkeypatch):
    """Defect class (F3): stale, reset-in-window, or missing pool_burn leaks stale headroom_workers
    instead of withdrawing headroom_workers to None while keeping fresh headroom_pp_per_h."""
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
    fresh_burn = _pool_burn_fixture({"agy:gemini": (0.45, 3.0), "codex:a": (0.75, 2.5)}, age_s=60.0)
    # Aging pool_burn past ROUTING_BUDGET_MAX_AGE_S (900s) must withdraw burn and avg_workers_1h.
    stale_burn = pool_burn_attribution.aged(fresh_burn, 850.0)  # 60 + 850 = 910s > 900s
    assert stale_burn["pools"]["agy:gemini"]["reading_state"] == "stale"
    assert stale_burn["pools"]["agy:gemini"]["avg_workers_1h"] is None

    reset_burn = {
        "pools": {
            "agy:gemini": {
                "reading_state": "known",
                "reading_age_s": 60.0,
                "burn": {"1h": {"pp_per_hour": None, "reason": "reset_in_window"}},
                "avg_workers_1h": 2.0,
            },
        },
    }
    for bad_burn in (stale_burn, reset_burn, {}):
        pace = state_router.build_pace_snapshot(
            now=_NOW,
            in_flight_by_pool={"agy:gemini": 3, "codex:a": 3},
            pool_burn=bad_burn,
        )
        by_pool = {r["pool"]: r for r in pace["accounts"]}
        assert by_pool["agy:gemini"]["headroom_pp_per_h"] is not None and by_pool["agy:gemini"]["headroom_pp_per_h"] > 0
        assert by_pool["agy:gemini"]["headroom_workers"] is None
        assert by_pool["codex:a"]["headroom_pp_per_h"] is not None and by_pool["codex:a"]["headroom_pp_per_h"] < 0
        assert by_pool["codex:a"]["headroom_workers"] is None


@pytest.mark.timeout(20)
@pytest.mark.parametrize("last", ["delegate:active", "routing-budget:dispatch:subs"])
@pytest.mark.parametrize("fails", [False, True])
def test_restart_keeps_pace_until_both_cache_attempts_end(tmp_path, monkeypatch, last, fails):
    """A fast pace request must not replace real numbers while either source is still cold."""
    _write_multi_account_fixture(tmp_path, monkeypatch, now=datetime.now(UTC))
    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx, snapshot_mode="legacy", collector_mode="off", disable_background_loops=True)
    pace = snapshot_store.SNAPSHOT_SPECS_BY_KEY["state:pace:v1"]
    sources = {"delegate:active", "routing-budget:dispatch:subs"}
    (first,) = sources - {last}
    release = asyncio.Event()
    finished = {key: asyncio.Event() for key in (*sources, pace.key)}
    pending_at_render = set()
    old = time.time() - 10
    previous = b'{"accounts":[{"pool":"codex:a","in_flight":4,"recent_burn_pp_per_h":1.5}]}'

    async def render(spec):
        if spec == pace:
            pending_at_render.update(k for k in sources if not finished[k].is_set())
            return await snapshot_collector.invoke_asgi_get(app, pace.path)
        if spec.key == last:
            await release.wait()
            if fails:
                return 503, {}, b""
        if spec.key == "delegate:active":
            active = delegate_router.active_snapshot(ctx)
            monkeypatch.setattr(active, "compute", lambda: {
                "live_by_server": {"main": 1}, "tasks": [{"agent": "codex", "codex_account": "sub"}],
            })
            active.refresh()
        else:
            state_helpers.cache_set(
                state_router._ctx_cache_key(ctx, "routing-budget", "dispatch", 0),
                (SimpleNamespace(started_at=state_helpers._ttl_clock()),
                 {"pool_burn": _pool_burn_fixture({"codex:a": (0.6, 2.0)})}),
            )
        return 200, {}, b"{}"

    collector = snapshot_collector.SnapshotCollector(
        ctx, specs=[pace, *(snapshot_store.SNAPSHOT_SPECS_BY_KEY[k] for k in (last, first))],
        concurrency=3, job_runner=render, include_metrics=False,
    )
    collector.writer.write_snapshot(key=pace.key, status_code=200, content_type="application/json",
                                    body=previous, collected_at=old, stale_after_s=pace.stale_after_s)
    reader = snapshot_store.SnapshotStoreReader(collector.db_path)
    collect = collector.collect_one

    async def observe(spec):
        ok = await collect(spec)
        finished[spec.key].set()
        return ok

    monkeypatch.setattr(collector, "collect_one", observe)

    async def restart():
        stop = asyncio.Event()
        loop = asyncio.create_task(collector.run_forever(stop_event=stop))
        try:
            await finished[first].wait()
            stored = reader.read_snapshot(pace.key)
            assert stored and (stored.collected_at, stored.body) == (old, previous)
            release.set()
            await finished[pace.key].wait()
            assert not pending_at_render
            stored = reader.read_snapshot(pace.key)
            assert stored and stored.collected_at > old and not stored.unavailable
            row = next(a for a in json.loads(stored.body)["accounts"] if a["pool"] == "codex:a")
            assert row["in_flight"] == (None if fails and last == "delegate:active" else 1)
            missing_burn = fails and last == "routing-budget:dispatch:subs"
            assert row["recent_burn_pp_per_h"] == (None if missing_burn else 0.6)
            assert row["recent_avg_workers"] == (None if missing_burn else 2.0)
        finally:
            stop.set()
            await loop

    try:
        asyncio.run(asyncio.wait_for(restart(), timeout=10))
    finally:
        reader.close()
        collector.close()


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
    monkeypatch.setattr(
        state_router,
        "stored_pool_burn",
        lambda _ctx: _pool_burn_fixture({
            "codex:a": (0.60, 2.0),     # 0.30 pp/h/worker -> -min(2, ceil(0.476/0.30)) = -2
            "agy:gemini": (0.40, 2.0),  # 0.20 pp/h/worker -> floor(0.333/0.20) = 1
        }),
    )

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

    # Stale (>60s) active snapshot must yield in_flight=None and suppress negative drop count
    # (never fabricating 0 or guessing drop count), while positive headroom_workers still uses recent burn.
    monkeypatch.setattr(
        delegate_router,
        "active_snapshot",
        lambda _ctx: SimpleNamespace(read_stored=lambda *, wake=True: (cached_active, 90.0)),
    )
    stale_workers_resp = local.get("/api/state/pace/v1")
    assert stale_workers_resp.status_code == 200
    stale_by_pool = {a["pool"]: a for a in stale_workers_resp.json()["accounts"]}
    assert all(a["in_flight"] is None for a in stale_by_pool.values())
    assert stale_by_pool["codex:a"]["headroom_workers"] is None
    assert stale_by_pool["agy:gemini"]["headroom_workers"] == 1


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
        pool_burn=_pool_burn_fixture({"codex:a": (0.75, 2.5), "agy:gemini": (0.45, 2.0), "codex:b": (0.60, 1.0)}),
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
        a["headroom_pp_per_h"] is None
        and a["headroom_workers"] is None
        and a["recent_burn_pp_per_h"] is None
        and a["recent_avg_workers"] is None
        and a["target_at"] is None
        and a["deadline_at"] is None
        and a["in_flight"] is None
        for a in aged["accounts"]
    )
    assert all(a["five_hour"]["used_pct"] is None for a in aged["accounts"])


def test_daily_brief_pace_bars_render_all_statuses_accessibility_and_staleness():
    """Defect class: daily brief pace bars misorder or drop active accounts, fail to cap runs_dry visually at 100%,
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
  body + "\nreturn {renderBriefPace};"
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
  credit_pools: [
    {
      id: "gemini:a:api_credit", account: "Google AI plan a", unit: "USD",
      left: {value: 63.72, source: "estimate", age_s: 30},
      expires_at: {value: "2027-01-01T00:00:00Z", source: "estimate", age_s: 30},
    },
    {
      id: "gemini:b:api_credit", account: "Google AI plan b", unit: "USD",
      left: {value: null, source: "unknown", age_s: null},
      expires_at: {value: "2027-01-01T00:00:00Z", source: "estimate", age_s: 30},
    },
  ],
  accounts: [
    {
      pool: "codex:a", account: "Codex a", provider: "codex", status: "runs_dry", verdict: "too_fast", exhausted: false,
      word: "empty 2 days too early", word_kind: "too_fast",
      used_pct: 68.0, target_used_pct: 42.5, burn_pp_per_h: 0.95, affordable_pp_per_h: 0.43,
      required_burn_pp_per_h: 0.43, in_flight: 3,
      projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
      runs_out_at: "2026-12-19T13:33:00Z", runs_out_before_reset_s: 41 * 3600,
      forecast: "used 68 %, at this speed used up on 19 Dec 13:33 UTC, 2 days too early",
      resets_at: "2026-12-21T06:33:00Z", resets_in_s: 210000,
      five_hour: {status: "ok", used_pct: 34.0, resets_at: "2026-12-18T22:30:00Z", reset_passed: false},
      plan: {status: "ok", cancelled: false, ended: false, next_renewal_on: "2027-01-03", days_to_renewal: 16},
      sign_in: {status: "signed_in", logged_in: true, expires_at: "2027-01-02T12:00:00Z", problem: false, reason: null,
        servers: [{server: "host-peer", logged_in: true, expires_at: "2027-01-04T12:00:00Z", reason_code: null}]},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "agy:gemini", account: "AGY Gemini", provider: "agy", status: "leaves_unused", verdict: "too_slow", exhausted: false,
      word: "about 28 % will be left", word_kind: "too_slow",
      used_pct: 36.0, target_used_pct: 50.0, burn_pp_per_h: 0.43, affordable_pp_per_h: 0.76,
      required_burn_pp_per_h: 0.76, in_flight: 3,
      forecast: "used 36 %, at this speed 28 % is left over at the reset",
      projected_at_reset_pct: 72.0, projected_unused_pct: 28.0, projected_expire_pct: 28,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "ok", used_pct: 15.0, resets_at: "2026-12-18T23:00:00Z", reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "codex:b", account: "Codex b", provider: "codex", status: "on_pace", verdict: "ok", exhausted: false,
      word: "on plan", word_kind: "ok",
      used_pct: 50.0, target_used_pct: 50.0, burn_pp_per_h: 0.60, affordable_pp_per_h: 0.70,
      required_burn_pp_per_h: 0.70, in_flight: 1,
      forecast: "used 50 %, at this speed 0 % is left over at the reset",
      projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "none", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "signed_out", logged_in: false, expires_at: null, problem: true, reason: "signed_out"},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "claude:b", account: "Claude b", provider: "claude", status: "leaves_unused", verdict: "too_slow", exhausted: false,
      word: "about 40 % will be left", word_kind: "too_slow",
      used_pct: 30.0, target_used_pct: 50.0, burn_pp_per_h: 0.35, affordable_pp_per_h: 0.65,
      required_burn_pp_per_h: 0.65, in_flight: 0,
      projected_at_reset_pct: 60.0, projected_unused_pct: 40.0, projected_expire_pct: 40,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-22T08:00:00Z", resets_in_s: 302400,
      five_hour: {status: "ok", used_pct: 100.0, resets_at: "2026-12-18T20:40:00Z", reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
      plan_problem: "deadline_passed",
    },
    {
      pool: "agy:claude_gpt", account: "AGY Claude/GPT", provider: "agy", status: "unknown", verdict: "unknown",
      status_reason: "too_early_in_window", exhausted: false,
      used_pct: 2.0, target_used_pct: null, burn_pp_per_h: null, affordable_pp_per_h: 0.59,
      required_burn_pp_per_h: 0.59, in_flight: 1,
      projected_at_reset_pct: null, projected_unused_pct: null,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: "2026-12-25T19:00:00Z", resets_in_s: 601200,
      five_hour: {status: "unknown", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
      reading: {status: "fresh", read_at: "2026-12-18T19:59:00Z", age_s: 60, reason: null},
    },
    {
      pool: "claude:a", account: "Claude a", provider: "claude", status: "unknown", verdict: "unknown",
      status_reason: "no_reading", exhausted: false,
      used_pct: null, target_used_pct: null, burn_pp_per_h: null, affordable_pp_per_h: null,
      required_burn_pp_per_h: null, in_flight: null,
      projected_at_reset_pct: null, projected_unused_pct: null,
      runs_out_at: null, runs_out_before_reset_s: null,
      resets_at: null, resets_in_s: null,
      five_hour: {status: "unknown", used_pct: null, resets_at: null, reset_passed: false},
      sign_in: {status: "expiring_soon", logged_in: true, expires_at: "2026-12-20T12:00:00Z", problem: true, reason: "sign_in_expiring_soon"},
      reading: {status: "unknown", read_at: null, age_s: null, reason: "no_reading"},
    },
  ],
};

const out = api.renderBriefPace(section, {receivedAt: nowMs, ageHeader: "0"}, nowMs, section, {receivedAt: nowMs, ageHeader: "0"});
// AC-01: all 11 columns present on /machinery, including share left + should be left, reset, verdict, speed, agents, 5h, prepaid credits (Google AI a & b), plan end, per-server sign-in, reading age.
assert.match(out, /32% left[\s\S]*should be 58%/);
assert.match(out, /too early in window/);
assert.match(out, /0\.95 pp\/h[\s\S]*need 0\.43 pp\/h/);
assert.match(out, /now unknown[\s\S]*need 0\.59 pp\/h/);
assert.match(out, /main · signed in[\s\S]*host-peer · signed in/);
assert.match(out, /renews 2027-01-03/);
assert.match(out, /Google AI plan a[\s\S]*\$63\.72 USD[\s\S]*our own end date: 2027-01-01/);
assert.match(out, /Google AI plan b[\s\S]*not measured[\s\S]*our own end date: 2027-01-01/);
assert.equal(out.match(/plan not used: the plan&#39;s deadline has passed/g)?.length, 1);
// Non-colour central #3590 verdict badges + display labels + 5-hour column
assert.match(out, /▲<\/span> Empty 2 days too early/);
assert.match(out, /▽<\/span> About 28 % will be left/);
assert.match(out, /●<\/span> On plan/);
assert.match(out, /\?<\/span> Unknown/);
assert.match(out, /Gemini account a \(Gemini\)/);
assert.match(out, /Gemini account a \(Claude\/GPT\)/);
assert.match(out, /Mon 21 Dec, 06:33 UTC[\s\S]*in 2 d 11 h/);
assert.match(out, /66% left[\s\S]*resets in 2 h 30 m/);
assert.match(out, /⚠ 0% left[\s\S]*free in 40 m/);
// Sign-in problem flags (with non-colour ⚠ marker)
assert.match(out, /⚠ SIGNED OUT/);
assert.match(out, /⚠ signed in/);
// AC-04: all account types sort by their displayed name, including renamed AGY pools.
const names = [...out.matchAll(/class="acct-name"><strong>([^<]+)<\/strong>/g)].map(match => match[1]);
assert.deepEqual(names, ["Claude a", "Claude b", "Codex a", "Codex b",
  "Gemini account a (Claude/GPT)", "Gemini account a (Gemini)", "Google AI plan a", "Google AI plan b"]);
// AC-05: missing reading renders NO READING and never looks like 0% or Ok
const missing = out.split("</tr>").find(row => row.includes('data-pool="claude:a"'));
assert.match(missing, /⚠ NO READING/);
assert.doesNotMatch(missing, /0% left|On plan/);

// Stale aging hides all live usage/burn/in-flight numbers, weekly resets, and 5-hour figures
const staleOut = api.renderBriefPace(section, {receivedAt: nowMs, ageHeader: "0"}, nowMs + 1000 * 1000);
assert.match(staleOut, /Stale reading/);
assert.match(staleOut, /⚠ STALE/);
assert.doesNotMatch(staleOut, /0\.95 pp\/h|32% left|About 28 %|Empty 2 days|Mon 21 Dec|66% left|free in 40 m|\$63\.72 USD/);
// A plan that cannot be used is no meter figure: it stays named while the reading is old.
assert.match(staleOut, /plan not used: the plan&#39;s deadline has passed/);

// Unified #3584/#3590 verdicts render identically on the start page
const verdictOut = api.renderBriefPace({
  ...section,
  accounts: [
    // Rows stored by an older Monitor have no words: the plain label of the verdict stands in.
    {...section.accounts[0], verdict: "too_fast", word: undefined},
    {...section.accounts[1], verdict: "too_slow", word: undefined},
    {...section.accounts[2], verdict: "ok", word: undefined},
    {...section.accounts[3], verdict: "used_up", word: undefined, exhausted: true},
    {...section.accounts[5], verdict: "unknown", verdict_label: "unknown"},
  ],
}, {receivedAt: nowMs, ageHeader: "0"}, nowMs);
assert.match(verdictOut, /Too fast/);
assert.match(verdictOut, /Too slow/);
assert.match(verdictOut, /On plan/);
assert.match(verdictOut, /Used up/);
assert.match(verdictOut, /Unknown/);
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(js_path), str(index_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(("balance", "used"), [(0, 0), (-1, 25)])
def test_depleted_credit_does_not_replace_the_weekly_verdict(tmp_path, monkeypatch, balance, used):
    """Spent credits must not hide an unused week or keep the dispatcher on the credit route."""
    from lu_machinery.orchestration import dispatch_admission

    cache = _write_multi_account_fixture(tmp_path, monkeypatch)
    payload = json.loads(cache.read_text())
    report = payload["pools"]["Codex a"]["usage"]
    report["credits"] = {"remaining": balance, "balanceReadSucceeded": True}
    report["usage"]["secondary"]["usedPercent"] = used
    cache.write_text(json.dumps(payload))
    snapshot = subscriptions.subscriptions_snapshot(now=_NOW)
    config = subscriptions.read_pace_config()
    pool = "codex:a"
    marked = subscriptions.pool_statuses(snapshot, plans={}, config=config, now=_NOW)[pool]
    config["subscription_pools"][pool]["spend_down"] = False
    weekly = subscriptions.pool_statuses(snapshot, plans={}, config=config, now=_NOW)[pool]
    assert weekly["spend_allowed"] is True
    assert marked == {**weekly, "credit_used_up": True}

    pools = state_router._pool_view({"pools": {pool: marked}, "subscriptions": snapshot}, {}, now=_NOW)
    probe = state_router._codex_account_probe_row(
        {"freshness": "fresh", "age_s": 60, "weekly_used_pct": used, "credit_balance": balance},
        label="sub", spent=None, cap=0, resets_at=marked["weekly_resets_at"], current_time=_NOW,
        usage_dir=tmp_path, is_stale=False, in_flight=0,
    )
    budget = state_router._public_routing_budget(
        {"generated_at": _iso(_NOW), "pools": pools, "codex_accounts": {pool: probe}})
    assert dispatch_admission._meter_defer(pool, budget, _NOW) == ("fresh", None)
    assert budget["pools"][pool]["credit_used_up"] is True
    assert budget["pools"][pool]["route"] == {"agent": "codex", "account": "sub"}


@pytest.mark.parametrize(("setting", "reason"), [({"cto_reserve_pct": 10}, "cto_reserve"), ({"conserve": True}, "conserve")])
def test_spent_credit_cannot_mask_a_weekly_hold(setting, reason):
    """Falling back from credits must enforce the bound weekly reserve and conservation rules."""
    reset = _iso(_NOW + timedelta(hours=60))
    row = subscriptions._cache_account({
        "read_at": _iso(_NOW),
        "usage": {"credits": {"remaining": 0}, "usage": {
            "secondary": {"usedPercent": 90, "resetsAt": reset, "windowMinutes": 10080}}},
    }, _NOW, provider="claude")
    pool = "claude:a"
    model = subscriptions.read_pace_config()["subscription_pools"][pool]
    plan = subscriptions._parse_drain_plan({"window_resets_at": reset, **setting}, pool)
    result = subscriptions.pool_status(row, pool=pool, model={**model, "spend_down": True},
                                       plans={pool: plan}, now=_NOW)
    assert (result["status"], result["pace_reason"], result["spend_allowed"]) == ("near_cap", reason, False)


def test_pace_endpoint_exposes_codex_a_credits_left_and_unknown_when_unreadable_or_stale(tmp_path, monkeypatch):
    """Defect class (#3009): /api/state/pace/v1 and /api/monitor/brief/v1 omit Codex a credits_left,
    guess or fabricate a balance when unreadable/missing, or leak stale balances across snapshot aging."""
    now = datetime.now(UTC).replace(microsecond=0)
    cache_file = _write_multi_account_fixture(tmp_path, monkeypatch, now=now)
    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx)
    local = _local_client(app)

    def _set_codex_a_credits(credits_block: Any, *, read_at: str | None = None) -> None:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        if read_at is not None:
            payload["pools"]["Codex a"]["read_at"] = read_at
        if credits_block is None:
            payload["pools"]["Codex a"]["usage"].pop("credits", None)
        else:
            payload["pools"]["Codex a"]["usage"]["credits"] = credits_block
        cache_file.write_text(json.dumps(payload), encoding="utf-8")

    # 1. Readable fresh balance -> exposed on both /api/state/pace/v1 and /api/monitor/brief/v1.
    _set_codex_a_credits({"remaining": 1250.5, "balanceReadSucceeded": True})
    pace_resp = local.get("/api/state/pace/v1")
    brief_resp = local.get("/api/monitor/brief/v1")
    assert pace_resp.status_code == 200 and brief_resp.status_code == 200
    for payload in (pace_resp.json(), brief_resp.json()["pace"]):
        by_pool = {a["pool"]: a for a in payload["accounts"]}
        assert by_pool["codex:a"]["spend_down"] is True
        assert by_pool["codex:a"]["credits_left"] == {
            "status": "ok", "balance": 1250.5, "unit": "credits", "reason": None,
        }
        assert by_pool["codex:b"]["spend_down"] is False
        assert by_pool["codex:b"]["credits_left"]["status"] == "none"
        assert by_pool["agy:gemini"]["credits_left"]["status"] == "none"

    # 2. Zero balance is readable (0.0), distinct from unknown.
    _set_codex_a_credits({"remaining": 0.0, "balanceReadSucceeded": True})
    zero_by_pool = {a["pool"]: a for a in local.get("/api/state/pace/v1").json()["accounts"]}
    assert zero_by_pool["codex:a"]["credits_left"] == {
        "status": "ok", "balance": 0.0, "unit": "credits", "reason": None,
    }

    # 3. Unreadable (balanceReadSucceeded=False), missing credits block, or stale reading -> unknown (never guessed).
    for credits_block, read_override in (
        ({"remaining": 1250.5, "balanceReadSucceeded": False}, None),
        (None, None),
        ({"remaining": 1250.5, "balanceReadSucceeded": True}, _iso(now - timedelta(minutes=25))),
    ):
        _set_codex_a_credits(credits_block, read_at=read_override)
        by_pool = {a["pool"]: a for a in local.get("/api/state/pace/v1").json()["accounts"]}
        cl = by_pool["codex:a"]["credits_left"]
        assert cl["status"] == "unknown", (credits_block, read_override, cl)
        assert cl["balance"] is None
        assert cl["unit"] == "credits"

    # 4. Snapshot-store dynamic aging withdraws credits_left.balance to None and status to unknown.
    _set_codex_a_credits({"remaining": 1250.5, "balanceReadSucceeded": True}, read_at=_iso(now - timedelta(seconds=30)))
    fresh_sample = state_router.build_pace_snapshot(now=now)
    assert {a["pool"]: a for a in fresh_sample["accounts"]}["codex:a"]["credits_left"]["balance"] == 1250.5
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    now_ts = time.time()
    writer.write_snapshot(
        key="state:pace:v1",
        status_code=200,
        content_type="application/json",
        body=json.dumps(fresh_sample, separators=(",", ":")).encode("utf-8"),
        collected_at=now_ts - 1200.0,
        observed_at=now_ts - 1260.0,
        stale_after_s=900.0,
        unavailable=False,
        headers={},
    )
    writer.close()
    monkeypatch.setenv(snapshot_store.SNAPSHOT_MODE_ENV, "snapshot")
    monkeypatch.setenv(snapshot_store.SNAPSHOT_COLLECTOR_ENV, "external")
    aged_app = api_main.create_app(ctx)
    aged_resp = _local_client(aged_app).get("/api/state/pace/v1")
    assert aged_resp.status_code == 200
    aged_a = {a["pool"]: a for a in aged_resp.json()["accounts"]}["codex:a"]
    assert aged_a["credits_left"] == {
        "status": "unknown", "balance": None, "unit": "credits", "reason": "stale_reading",
    }


def test_daily_brief_pace_bars_render_codex_a_credits_left_and_unknown_never_guessed():
    """Defect class (#3009): daily brief pace UI omits Codex a 'credits left', guesses a balance
    when unreadable/missing, or fails to withhold credits left when the section ages stale."""
    js_path = machinery_path("api/dashboards/machinery.js")
    index_path = machinery_path("api/dashboards/index.html")
    node_code = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const Machinery = require(process.argv[1]);
const html = fs.readFileSync(process.argv[2], "utf8");
const marker = '<script src="/machinery.js"></script>';
const after = html.slice(html.indexOf(marker) + marker.length);
const inline = after.slice(after.indexOf("<script>") + "<script>".length, after.indexOf("</script>"));
const body = inline.slice(0, inline.indexOf("\nconst FOLD_PANELS = {"));
const api = new Function(
  "Machinery",
  body + "\nreturn {renderBriefPace};"
)(Machinery);

const nowMs = Date.parse("2026-12-19T07:20:00Z");
function mkSection(creditsLeft) {
  return {
    schema_version: "state-pace.v1",
    source: "subscriptions,account_logins",
    observed_at: "2026-12-19T07:19:00Z",
    age_s: 60,
    bound_s: 900,
    state: "fresh",
    reason: null,
    active_count: 2,
    accounts: [
      {
        pool: "codex:a", account: "Codex a", provider: "codex", status: "runs_dry", verdict: "too_fast", exhausted: false,
        spend_down: true,
        used_pct: 70.0, target_used_pct: 50.0, burn_pp_per_h: 0.83, affordable_pp_per_h: 0.36,
        required_burn_pp_per_h: 0.36, in_flight: 3,
        projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
        runs_out_at: "2026-12-20T19:20:00Z", runs_out_before_reset_s: 48 * 3600,
        resets_at: "2026-12-22T19:20:00Z", resets_in_s: 302400,
        five_hour: {status: "unknown", used_pct: null, resets_at: null, reset_passed: false},
        credits_left: creditsLeft,
        sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
        reading: {status: "fresh", read_at: "2026-12-19T07:19:00Z", age_s: 60, reason: null},
      },
      {
        pool: "codex:b", account: "Codex b", provider: "codex", status: "on_pace", verdict: "ok", exhausted: false,
        spend_down: false,
        used_pct: 50.0, target_used_pct: 50.0, burn_pp_per_h: 0.60, affordable_pp_per_h: 0.60,
        required_burn_pp_per_h: 0.60, in_flight: 1,
        projected_at_reset_pct: 100.0, projected_unused_pct: 0.0,
        runs_out_at: null, runs_out_before_reset_s: null,
        resets_at: "2026-12-22T19:20:00Z", resets_in_s: 302400,
        five_hour: {status: "none", used_pct: null, resets_at: null, reset_passed: false},
        credits_left: {status: "none", balance: null, unit: null, reason: null},
        sign_in: {status: "signed_in", logged_in: true, expires_at: null, problem: false, reason: null},
        reading: {status: "fresh", read_at: "2026-12-19T07:19:00Z", age_s: 60, reason: null},
      },
    ],
  };
}

// Readable balance renders formatted "<balance> credits" in the Prepaid credit cell.
const okHtml = api.renderBriefPace(mkSection({status: "ok", balance: 1250.5, unit: "credits", reason: null}), {receivedAt: nowMs, ageHeader: "0"}, nowMs);
assert.match(okHtml, /1,250\.5 credits/);

// Zero balance renders "0 credits" with bad class and non-colour ⚠ mark.
const zeroHtml = api.renderBriefPace(mkSection({status: "ok", balance: 0, unit: "credits", reason: null}), {receivedAt: nowMs, ageHeader: "0"}, nowMs);
assert.match(zeroHtml, /⚠ 0 credits/);

// Unreadable / missing balance renders "not measured", never a guessed number or 0.
const unkHtml = api.renderBriefPace(mkSection({status: "unknown", balance: null, unit: "credits", reason: "balance_not_read"}), {receivedAt: nowMs, ageHeader: "0"}, nowMs);
assert.match(unkHtml, /not measured/);
assert.doesNotMatch(unkHtml, /\b0 credits/);

// Client-side stale aging withholds the numeric credit balance and marks it stale.
const staleHtml = api.renderBriefPace(mkSection({status: "ok", balance: 1250.5, unit: "credits", reason: null}), {receivedAt: nowMs, ageHeader: "0"}, nowMs + 1000 * 1000);
assert.match(staleHtml, /⚠ stale/);
assert.doesNotMatch(staleHtml, /1,250\.5 credits/);
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(js_path), str(index_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr


def _reset_by_hand(now: datetime, used: float, anchor: datetime, readings: Any, *, age_s: float = 0.0,
                   plans: Any = None, deplete_within_hours: int | None = None) -> tuple[Any, Any]:
    """Monitor's verdict and pace row for Claude account a, read ``age_s`` ago, whose weekly anchor stays put."""
    read_at = now - timedelta(seconds=age_s)
    row = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(read_at),
        "windows": {"weekly": {"used_pct": used, "resets_at": _iso(anchor), "window_minutes": 10080}},
    }, now, provider="claude")
    snapshot = {"generated_at": _iso(now), "sources": {"usage_cache": {"status": "ok"}},
                "providers": [{"provider": "claude", "accounts": [{"account": "Claude a", **row}]}]}
    config = subscriptions.read_pace_config()
    if deplete_within_hours is not None:
        config["subscription_pools"]["claude:a"]["deplete_within_hours"] = deplete_within_hours
    states = subscriptions.pool_statuses(snapshot, plans=plans or {}, config=config, now=now, readings=readings)
    rows = state_router.build_pace_snapshot(now=now, snapshot=snapshot, config=config, pool_states=states, logins={})
    return states["claude:a"], next(item for item in rows["accounts"] if item["pool"] == "claude:a")


def _stored(slot: str, at: datetime, used: float, anchor: datetime) -> dict[str, Any]:
    from lu_machinery.fleet import quota_history

    return {"provider": quota_history.SLOT_PROVIDER[slot], "slot": slot, "window": "weekly", "observed_at": quota_history._utc(at.isoformat()),
            **quota_history._fields("known", None, at.isoformat(), used, anchor.isoformat())}


def test_an_unknown_weekly_marker_never_falls_back_to_the_shorter_model_schedule():
    reset = _iso(_NOW + timedelta(hours=88))
    row = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(_NOW),
        "windows": {"weekly": {"used_pct": 40, "resets_at": reset, "window_minutes": 10080}},
    }, _NOW, provider="claude")
    row["pace"] = {"status": "unknown"}
    verdict = _judged(40, 88, 1, 1.5, target_at=_iso(_NOW + timedelta(hours=4)), target_source="model",
                      target_used_pct=95.2)
    pace = state_router.compute_account_pace("Claude a", "claude:a", "claude", row, verdict,
                                              login_row=None, logins_state="unknown", now=_NOW)
    assert pace["used_pct"] == 40
    assert pace["target_used_pct"] is None


@pytest.mark.parametrize("baseline", [0.0, 8.0])
def test_even_pace_after_early_reset_tracks_the_remaining_week_not_the_routing_target(baseline):
    readings = subscriptions.PaceReadings()
    start = _NOW - timedelta(hours=40)
    anchor = _NOW + timedelta(hours=88)
    for at, used in ((start - timedelta(minutes=10), 92.0), (start, baseline), (_NOW - timedelta(hours=1), 39.0)):
        _reset_by_hand(at, used, anchor, readings, deplete_within_hours=84)
    verdict, row = _reset_by_hand(_NOW, 40.0, anchor, readings, deplete_within_hours=84)

    assert verdict["window_start_source"] == "early_reset"
    assert verdict["target_used_pct"] == round(baseline + (100 - baseline) * 40 / 84, 1)
    assert row["deadline_at"] == _iso(anchor)
    assert (row["status"], row["used_pct"]) == ("runs_dry", 40.0)
    assert row["affordable_pp_per_h"] == pytest.approx(60 / 88)
    assert row["target_used_pct"] == round(baseline + (100 - baseline) * 40 / 128, 1)


def test_a_restarted_monitor_shows_the_same_row_after_an_early_reset(tmp_path, monkeypatch):
    """Defect class: a restart forgets an early reset, and the account is judged by the calendar window again.

    Account a is reset by hand at 21:48, Monitor restarts, and two hours after the reset 5 percent are
    used. By the calendar window that reads as an almost unused week.
    """
    from lu_machinery.fleet import quota_history

    reset, anchor = datetime(2026, 12, 24, 21, 48, tzinfo=UTC), datetime(2026, 12, 28, 23, 0, tzinfo=UTC)
    before, now = reset - timedelta(minutes=10), reset + timedelta(hours=2)
    path = tmp_path / "history" / "samples.jsonl"
    monkeypatch.setenv(quota_history.FILE_ENV, str(path))

    def restarted() -> tuple[Any, Any]:
        return _reset_by_hand(now, 5.0, anchor, subscriptions.PaceReadings(subscriptions._quota_history))

    assert restarted()[0]["window_start_source"] == "anchor_fallback"  # no history: the reset cannot be known
    # The other account's reset, and a damaged line, say nothing about this account.
    quota_history.append(path, [_stored("claude:b", before, 92.0, anchor), _stored("claude:b", reset, 0.0, anchor)])
    with path.open("ab") as handle:
        handle.write(b'{"slot": "claude:a", damaged\n')
    assert restarted()[0]["window_start_source"] == "anchor_fallback"

    quota_history.append(path, [_stored("claude:a", before, 92.0, anchor), _stored("claude:a", reset, 0.0, anchor)])
    running = subscriptions.PaceReadings()
    for at, used in ((before, 92.0), (reset, 0.0)):
        _reset_by_hand(at, used, anchor, running)
    verdict, row = _reset_by_hand(now, 5.0, anchor, running)
    assert verdict["window_start_source"] == "early_reset"
    assert row["burn_pp_per_h"] == pytest.approx(2.5)
    expected_even = round(100 * (now - reset) / (anchor - reset), 1)
    assert verdict["target_used_pct"] == expected_even
    assert row["target_used_pct"] == expected_even
    assert restarted() == (verdict, row)
    assert _PROCESS_READINGS._history is subscriptions._quota_history  # the process's own readings use it


def test_a_stale_reading_does_not_forget_an_early_reset():
    """Defect class: once the reading ages, the calendar window and its target come back until the next reading."""
    reset, anchor = datetime(2026, 12, 24, 21, 48, tzinfo=UTC), datetime(2026, 12, 28, 23, 0, tzinfo=UTC)
    readings = subscriptions.PaceReadings()
    for minutes, used in ((-10, 92.0), (0, 0.0), (120, 5.0)):
        fresh, _row = _reset_by_hand(reset + timedelta(minutes=minutes), used, anchor, readings)
    stale, _row = _reset_by_hand(reset + timedelta(hours=4), 5.0, anchor, readings, age_s=7200)
    assert (stale["status"], stale["stale"]) == ("unknown", True)
    assert stale["window_started_at"] == fresh["window_started_at"] == _iso(reset)
    assert stale["target_at"] == fresh["target_at"] == _iso(anchor)


@pytest.mark.parametrize(("minutes", "status", "reason"), [
    (30, "unknown", "recent_use_unknown"), (59, "unknown", "recent_use_unknown"), (60, "runs_dry", "runs_out_before_reset"),
])
def test_burn_in_the_first_hour_after_an_early_reset_raises_no_alarm(minutes, status, reason):
    """Defect class: minutes after a reset one meter step reads as a burn that empties the account early."""
    reset, anchor = datetime(2026, 12, 24, 21, 48, tzinfo=UTC), datetime(2026, 12, 28, 23, 0, tzinfo=UTC)
    readings = subscriptions.PaceReadings()
    for at, used in ((reset - timedelta(minutes=10), 92.0), (reset, 0.0)):
        _reset_by_hand(at, used, anchor, readings)
    verdict, row = _reset_by_hand(reset + timedelta(minutes=minutes), 4.0, anchor, readings)
    assert (row["status"], row["status_reason"]) == (status, reason)
    early = status == "unknown"
    assert (row["burn_pp_per_h"] is None, row["runs_out_at"] is None, verdict["runs_out_at"] is None) == (early,) * 3
    # The account stays open and ranked for dispatch: a missing pace would send all work to the default account.
    assert verdict["status"] == "cool" and verdict["pace_deficit_pct_per_hour"] is not None
    assert verdict["target_verdict"] in {"behind", "on_target"}  # readers trust no other verdict (active_pool_pace)


# Claude account a on the night of 2026-12-24: reset by hand at 21:48 while its weekly date stayed the same.
_TONIGHT = [("24T17", 95), ("24T18", 97), ("24T19", 99), ("24T20", 99), ("24T21", 100), ("24T22", 2), ("24T23", 6),
            ("25T00", 8), ("25T01", 11)]
_TONIGHT_ANCHOR = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)


def _tonight(tmp_path, monkeypatch, *, upto: int = 9, plan: dict[str, Any] | None = None) -> tuple[Any, Any]:
    """The verdict and pace row of a Monitor that starts after the first ``upto`` of that night's stored readings."""
    from lu_machinery.fleet import quota_history

    path = tmp_path / "history" / "samples.jsonl"
    monkeypatch.setenv(quota_history.FILE_ENV, str(path))
    taken = [(datetime.fromisoformat(f"2026-12-{hour}:48:06+00:00"), float(used)) for hour, used in _TONIGHT[:upto]]
    quota_history.append(path, [_stored("claude:a", at, used, _TONIGHT_ANCHOR) for at, used in taken])
    monkeypatch.setattr(subscriptions, "read_drain_plans", lambda: {} if plan is None else {
        "claude:a": subscriptions._parse_drain_plan({"window_resets_at": _TONIGHT_ANCHOR.isoformat(), **plan}, "claude:a")})
    at, used = taken[-1]
    return _reset_by_hand(at, used, _TONIGHT_ANCHOR, subscriptions.PaceReadings(subscriptions._quota_history),
                          plans=subscriptions.read_drain_plans())


def test_an_account_reset_by_hand_is_forecast_from_that_reset(tmp_path, monkeypatch):
    """Defect class: the page promises "80 % unspent" for an account that runs dry two days before its weekly date.

    The whole seven-day window spreads the 11 percent over four days instead of the four hours since the reset.
    """
    verdict, row = _tonight(tmp_path, monkeypatch)
    assert verdict["window_start_source"] == "early_reset"
    forecast = verdict["unspent_headroom"]
    assert (forecast["status"], forecast["burn_pct_per_hour"]) == ("runs_out", pytest.approx(3.0))
    assert forecast["text"] == "used 11 %, at this speed used up on 26 Dec 07:28 UTC, 2 days too early"
    # Every reader says the same: the pace route, the dispatcher's verdict and the limits list.
    assert (row["status"], row["forecast"], row["runs_out_at"]) == ("runs_dry", forecast["text"], forecast["runs_out_at"])
    assert (verdict["burn_pct_per_hour"], verdict["runs_out_at"]) == (forecast["burn_pct_per_hour"], forecast["runs_out_at"])
    limit = ai_accounts._weekly_limit("Claude a", "claude:a", {
        "reading": {"status": "fresh", "read_at": "2026-12-25T01:48:06Z"},
        "weekly": {"status": "ok", "used_pct": 11.0, "resets_at": _iso(_TONIGHT_ANCHOR)}},
        verdict, datetime(2026, 12, 25, 1, 48, 6, tzinfo=UTC))
    assert (limit["category"], limit["forecast"]) == ("runs_out", forecast["text"])


def test_no_number_is_forecast_before_an_hour_is_measured(tmp_path, monkeypatch):
    """Defect class: right after a reset the week before it, or one meter step, is served as this week's speed."""
    verdict, row = _tonight(tmp_path, monkeypatch, upto=6)
    forecast = verdict["unspent_headroom"]
    assert forecast["text"] == "used 2 %, no forecast: there is not yet an hour of readings since the last reset"
    assert (forecast["projected_left_pct"], forecast["runs_out_at"], row["projected_unused_pct"]) == (None, None, None)
    assert verdict["status"] == "cool" and verdict["runs_out_at"] is None


@pytest.mark.parametrize(("stored", "used", "burn"), [
    ((64.9, 64.9, 64.9), 64.8595, 0.0),  # stored rounded, read exact
    ((0.78, 0.57, 0.58), 0.6, 0.0),  # the meter itself goes back a little
    ((14.0, 16.0, 19.0), 20.0, 2.0),
    ((14.0, 0.0, 3.0), 5.0, 2.5),  # a reset by hand still starts the measure
])
def test_a_small_step_back_of_the_meter_is_no_reset(tmp_path, monkeypatch, stored, used, burn):
    """Defect class: an account read all night has "not yet an hour of readings", because a rounded stored reading is
    above the exact live one, or because its readings are stored under another name than the account's."""
    from lu_machinery.fleet import quota_history

    now, reset = datetime(2026, 12, 25, 7, 0, tzinfo=UTC), datetime(2026, 12, 26, 12, 41, tzinfo=UTC)
    path = tmp_path / "history" / "samples.jsonl"
    monkeypatch.setenv(quota_history.FILE_ENV, str(path))
    quota_history.append(path, [_stored("antigravity", now - timedelta(hours=hours), level, reset)
                                for hours, level in zip((3, 2, 1), stored, strict=True)])
    row = {"account": "AGY Gemini", "reading": {"status": "fresh", "read_at": _iso(now), "age_s": 0},
           "weekly": {"status": "ok", "used_pct": round(used, 1), "used_pct_exact": used, "resets_at": _iso(reset)}}
    pool = subscriptions.pool_statuses(
        {"generated_at": _iso(now), "providers": [{"accounts": [row]}]}, plans={}, config=subscriptions.read_pace_config(), now=now,
        readings=subscriptions.PaceReadings(subscriptions._quota_history))["agy:gemini"]
    assert pool["unspent_headroom"]["burn_pct_per_hour"] == pytest.approx(burn)


def test_a_recorded_reset_starts_the_measure_when_little_was_used_before_it():
    """Defect class: a reset by hand soon after the weekly one falls by less than a point, and its record is ignored."""
    now, anchor = _NOW, _NOW + timedelta(days=6)
    readings = subscriptions.PaceReadings(lambda _pool: [
        (used, anchor, now - timedelta(hours=hours)) for hours, used in ((5, 0.4), (4, 0.8), (2, 0.0), (1, 2.0))])
    plan = subscriptions._parse_drain_plan({"window_resets_at": _iso(anchor), "reset_at": _iso(now - timedelta(hours=2))}, "claude:a")
    verdict, _row = _reset_by_hand(now, 4.0, anchor, readings, plans={"claude:a": plan})
    assert (verdict["window_start_source"], verdict["unspent_headroom"]["burn_pct_per_hour"]) == ("early_reset", pytest.approx(2.0))


def test_a_first_reading_forecasts_nothing_from_the_whole_week():
    """Defect class: with no measured hour the verdict still shows the week's average as a run-out time."""
    row = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(_NOW),
        "windows": {"weekly": {"used_pct": 90.0, "resets_at": _iso(_NOW + timedelta(hours=84)), "window_minutes": 10080}},
    }, _NOW, provider="agy")
    assert row["pace"]["lasts_to_reset"] is False
    snapshot = {"providers": [{"accounts": [{"account": "AGY Gemini", **row}]}]}
    pool = subscriptions.pool_statuses(snapshot, plans={}, config=subscriptions.read_pace_config(), now=_NOW,
                                       readings=subscriptions.PaceReadings())["agy:gemini"]
    assert (pool["pace_reason"], pool["runs_out_at"], pool["unspent_headroom"]["reason"]) == (
        "too_early_in_window", None, "recent_use_unknown")


@pytest.mark.parametrize(("upto", "burn"), [(6, 2.0), (9, 3.0)])
def test_a_reset_by_hand_can_be_written_into_the_plan_file(tmp_path, monkeypatch, upto, burn):
    """Defect class: a reset the readings show late, or miss, cannot be recorded, or the record ends what it should not.

    The entry holds nothing but the time, so it sets no deadline and the pool's own target stays.
    """
    verdict, _row = _tonight(tmp_path, monkeypatch, upto=upto, plan={"reset_at": "2026-12-24T21:48:00Z"})
    assert (verdict["window_started_at"], verdict["window_start_source"]) == ("2026-12-24T21:48:00Z", "early_reset")
    assert verdict["unspent_headroom"]["burn_pct_per_hour"] == pytest.approx(burn, abs=0.01)
    assert (verdict["target_reason"], verdict["plan_problem"], verdict["spend_allowed"]) == ("reset", None, True)


@pytest.mark.parametrize("entry", [{"reset_at": "yesterday"}, {"reset_at": "2026-12-28T07:00:00Z"}, {"reset_at": None}, {}])
def test_an_entry_with_an_impossible_reset_time_is_refused(entry):
    """Defect class: a mistyped reset time is silently ignored, and the operator believes it is recorded."""
    assert subscriptions._parse_drain_plan({"window_resets_at": _iso(_TONIGHT_ANCHOR), **entry}, "claude:a") is None


def test_a_recorded_reset_of_another_week_holds_nobody():
    """Defect class: an old note of a reset by hand, left in the plan file, closes the account in the next week."""
    plan = subscriptions._parse_drain_plan(
        {"window_resets_at": _iso(_TONIGHT_ANCHOR), "reset_at": "2026-12-24T21:48:00Z"}, "claude:a")
    now = _TONIGHT_ANCHOR + timedelta(hours=20)
    verdict, _row = _reset_by_hand(now, 5.0, _TONIGHT_ANCHOR + timedelta(days=7), subscriptions.PaceReadings(),
                                   plans={"claude:a": plan})
    assert (verdict["target_reason"], verdict["spend_allowed"], verdict["plan_problem"]) == ("reset", True, "other_window")


@pytest.mark.parametrize(("tolerance", "burn"), [("60", None), ("300", 10.0)])
def test_a_recorded_reset_counts_only_when_its_entry_belongs_to_the_week(monkeypatch, tolerance, burn):
    """Defect class: an entry the page calls "for another week" still sets the start of the forecast."""
    monkeypatch.setenv(subscriptions.DRAIN_RESET_TOLERANCE_ENV, tolerance)
    now, anchor = _NOW, _NOW + timedelta(days=3)
    plan = subscriptions._parse_drain_plan({"window_resets_at": _iso(anchor + timedelta(minutes=2)),
                                            "reset_at": _iso(now - timedelta(hours=2))}, "claude:a")
    verdict, _row = _reset_by_hand(now, 20.0, anchor, subscriptions.PaceReadings(), plans={"claude:a": plan})
    assert verdict["plan_problem"] == ("other_window" if burn is None else None)
    assert verdict["unspent_headroom"]["burn_pct_per_hour"] == burn


def test_the_last_percent_is_used_up_everywhere_or_nowhere():
    """Defect class: the first page says "used up now" while the limits list has one percent left over."""
    now, anchor = _NOW, _NOW + timedelta(days=2)
    readings = subscriptions.PaceReadings(lambda _pool: [(99.0, anchor, now - timedelta(hours=2))])
    verdict, row = _reset_by_hand(now, 99.0, anchor, readings)
    assert verdict["unspent_headroom"]["projected_left_pct"] == 1
    assert (row["exhausted"], row["runs_out_at"], row["projected_unused_pct"]) == (False, None, 1)
    assert (verdict["status"], row["headroom_pp_per_h"]) == ("near_cap", None)  # nothing more is started on it


def test_a_kept_reading_is_judged_by_its_own_hours():
    """Defect class: another reader sees a reset, and the older reading in the cache loses its measured speed."""
    readings = subscriptions.PaceReadings()
    anchor, read_at = _NOW + timedelta(days=2), _NOW - timedelta(minutes=5)
    readings.observe("claude:a", 89.0, anchor, read_at - timedelta(hours=2))
    before, _row = _reset_by_hand(_NOW, 95.0, anchor, readings, age_s=300)
    readings.observe("claude:a", 2.0, anchor, _NOW)
    after, _row = _reset_by_hand(_NOW, 95.0, anchor, readings, age_s=300)
    assert before["burn_pct_per_hour"] == pytest.approx(3.0)
    assert after == before


def test_a_kept_reading_keeps_the_reset_before_it_when_a_second_one_follows():
    """Defect class: a second reset hides the first, and a drain deadline that the first one ended holds again.

    The even line then runs to that deadline, and the dispatcher starts work that should wait.
    """
    anchor, first = _NOW + timedelta(days=3), _NOW - timedelta(hours=2)
    plan = subscriptions._parse_drain_plan({"window_resets_at": _iso(anchor), "deadline": _iso(_NOW + timedelta(hours=6)),
                                            "after": _iso(_NOW - timedelta(days=3))}, "claude:a")
    readings = subscriptions.PaceReadings(lambda _pool: [(90.0, anchor, first - timedelta(hours=1)), (1.0, anchor, first)])

    def judged():
        verdict, _row = _reset_by_hand(_NOW, 15.0, anchor, readings, age_s=300, plans={"claude:a": plan})
        return verdict, pool_pace.line(verdict, _NOW)

    before = judged()
    readings.observe("claude:a", 0.0, anchor, _NOW)
    assert before[0]["window_started_at"] == _iso(first) and before[0]["drain_deadline_at"] is None
    assert judged() == before


def test_an_account_at_its_cap_is_used_up_without_a_reset_time():
    """Defect class: the first page pairs "used up" with an unknown status when the provider omits the reset."""
    row = {"account": "Claude a", "reading": {"status": "fresh", "read_at": _iso(_NOW), "age_s": 0},
           "weekly": {"status": "ok", "used_pct": 100.0, "resets_at": None, "reset_passed": False}}
    snapshot = {"generated_at": _iso(_NOW), "providers": [{"provider": "claude", "accounts": [row]}]}
    pace = state_router.build_pace_snapshot(now=_NOW, snapshot=snapshot, config=subscriptions.read_pace_config(), logins={})
    shown = next(item for item in pace["accounts"] if item["pool"] == "claude:a")
    assert (shown["exhausted"], shown["status"], shown["forecast"]) == (True, "runs_dry", "used up")
    assert (shown["resets_at"], shown["runs_out_before_reset_s"]) == (None, None)


@pytest.mark.parametrize(("read_ago", "reset_in", "deadline_in", "older", "reason"), [
    (60, 600, 600, False, None), (60, -15, -15, False, "reset_passed"), (60, 9000, -15, False, "stale_reading"),
    (960, 9000, 9000, False, "stale_reading"), (60, 9000, 9000, True, "recent_use_unknown"),
])
def test_a_stored_pace_row_loses_its_forecast_when_the_forecast_is_over(read_ago, reset_in, deadline_in, older, reason):
    """Defect class: a copy stored just before the reset promises "85 % is left over at the reset" after it.

    A copy that an ``older`` Monitor stored before the upgrade shows the average of the week as a forecast.
    """
    now = _NOW.timestamp()

    def at(seconds):
        return _iso(_NOW + timedelta(seconds=seconds))

    row = {"pool": "claude:a", "status": "leaves_unused", "status_reason": "unspent_headroom", "projected_unused_pct": 85,
           "burn_pp_per_h": 0.1, "affordable_pp_per_h": 0.9,
           "forecast": "used 14 %, at this speed 85 % is left over at the reset", "used_pct": 14.0,
           "reading": {"status": "fresh", "read_at": at(-read_ago)}, "resets_at": at(reset_in), "deadline_at": at(deadline_in)}
    if older:
        del row["forecast"]
    spec = snapshot_store.SNAPSHOT_SPECS_BY_KEY["state:pace:v1"]
    record = SimpleNamespace(body=json.dumps({"accounts": [row]}).encode(), etag="stored", collected_at=now - 30)
    body, _etag, stale = snapshot_store._apply_dynamic_aging(spec, record, 30.0, {}, now)
    served = json.loads(body)["accounts"][0]
    assert stale is False
    if reason is None:
        assert served == row
    else:
        assert (served["status"], served["status_reason"], served["projected_unused_pct"]) == ("unknown", reason, None)
        assert (served["burn_pp_per_h"], served["affordable_pp_per_h"]) == (None, None)
        assert served["forecast"].startswith("no forecast: ")


def test_the_speed_is_that_of_the_last_hours_not_of_the_week():
    """Defect class: quiet days before hide today's speed, and the page promises 91 percent unspent."""
    now = datetime(2026, 12, 25, 2, 0, tzinfo=UTC)
    reset = datetime(2026, 12, 26, 21, 51, tzinfo=UTC)
    readings = subscriptions.PaceReadings(
        lambda _pool: [(used, reset, now - timedelta(hours=hours)) for hours, used in ((90, 0.0), (8, 1.0), (4, 2.0), (2, 11.0))])
    at = _iso(now)
    snapshot = {"generated_at": at, "providers": [{"accounts": [{
        "account": "AGY Gemini", "reading": {"status": "fresh", "read_at": at, "age_s": 0},
        "weekly": {"status": "ok", "used_pct": 20.0, "resets_at": _iso(reset)}}]}]}
    pool = subscriptions.pool_statuses(snapshot, plans={}, config=subscriptions.read_pace_config(), now=now, readings=readings)["agy:gemini"]
    assert pool["unspent_headroom"]["burn_pct_per_hour"] == pytest.approx(4.5)
    assert pool["unspent_headroom"]["text"] == "used 20 %, at this speed used up on 25 Dec 19:46 UTC, 26 hours too early"


@pytest.mark.parametrize(("document", "problem"), [
    ("{broken", "file_unreadable"), ({"deadline": "soon"}, "entry_unreadable"), ({"deadline": -1}, "deadline_passed"),
    ({"deadline": 5, "window": 100}, "other_window"), ({"deadline": 5}, None),
])
def test_the_pool_says_why_the_plan_does_not_steer_it(tmp_path, monkeypatch, document, problem, even_use):
    """Defect class: a passed deadline and a file that cannot be read look alike, so nobody knows what to repair."""
    def when(hours):
        return _iso(_NOW + timedelta(hours=hours))

    if isinstance(document, dict):
        deadline = document["deadline"]
        document = json.dumps({"claude:a": {"window_resets_at": when(document.get("window", 60)),
                                            "deadline": when(deadline) if isinstance(deadline, int) else deadline}})
    path = tmp_path / "plan.json"
    path.write_text(document, encoding="utf-8")
    monkeypatch.setenv(subscriptions.DRAIN_PLAN_ENV, str(path))
    verdict, row = _reset_by_hand(_NOW, 40.0, _NOW + timedelta(hours=60), even_use(), plans=subscriptions.read_drain_plans())
    assert row["plan_problem"] == problem
    assert state_router._public_routing_budget({"pools": {"claude:a": verdict}})["pools"]["claude:a"]["plan_problem"] == problem


def test_a_closed_account_is_shown_nowhere(monkeypatch):
    """Defect class: an account whose plan has ended still counts as a limit that is running out or left over."""
    monkeypatch.undo()
    monkeypatch.setattr(subscriptions, "closed_pools", lambda: frozenset({"codex:b"}))
    assert "codex:b" in subscriptions.active_pool_ids().values()
    assert "codex:b" not in subscriptions.shown_pool_ids().values()
    at = _iso(_NOW)
    snapshot = {"generated_at": at, "providers": [{"provider": provider, "accounts": [
        {"account": name, "reading": {"status": "fresh", "read_at": at, "age_s": 0}}]}
        for provider, name in (("claude", "Claude a"), ("codex", "Codex b"))]}
    assert [row["provider"] for row in runtime_router._public_subscriptions(snapshot)["providers"]] == ["claude"]
    pace = state_router.build_pace_snapshot(now=_NOW, snapshot=snapshot, config=subscriptions.read_pace_config(), logins={})
    assert [row["pool"] for row in pace["accounts"]] == ["claude:a"]


def test_rolling_early_reset_even_pace_matches_across_apis_and_pages(tmp_path, monkeypatch):
    """Defect class (#3573): rolling pools (Gemini a and b on 25 Dec) ignore an early reset when computing even pace,
    or Overview, Subscriptions page, routing-budget, and pace/v1 disagree on the even-pace percentage or reset wording."""
    from lu_machinery.fleet import quota_history

    now = datetime(2026, 12, 25, 16, 51, 0, tzinfo=UTC)
    rst_a = datetime(2026, 12, 26, 21, 51, 22, tzinfo=UTC)
    rst_b = datetime(2026, 12, 31, 13, 44, 32, tzinfo=UTC)
    path = tmp_path / "history" / "samples.jsonl"
    monkeypatch.setenv(quota_history.FILE_ENV, str(path))
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)
    quota_history.append(path, [
        _stored("antigravity", datetime(2026, 12, 24, 22, 53, 45, tzinfo=UTC), 92.13, rst_a),
        _stored("antigravity", datetime(2026, 12, 25, 0, 54, 49, tzinfo=UTC), 2.54, rst_a),
        _stored("antigravity", datetime(2026, 12, 25, 15, 52, 30, tzinfo=UTC), 34.0, rst_a),
        _stored("agy:gemini:b", datetime(2026, 12, 24, 12, 55, 53, tzinfo=UTC), 98.81, datetime(2026, 12, 24, 13, 44, 32, tzinfo=UTC)),
        _stored("agy:gemini:b", datetime(2026, 12, 24, 13, 58, 41, tzinfo=UTC), 0.0, rst_b),
        _stored("agy:gemini:b", datetime(2026, 12, 24, 22, 53, 45, tzinfo=UTC), 14.81, rst_b),
        _stored("agy:gemini:b", datetime(2026, 12, 24, 23, 54, 19, tzinfo=UTC), 0.18, rst_b),
        _stored("agy:gemini:b", datetime(2026, 12, 25, 15, 52, 30, tzinfo=UTC), 8.98, rst_b),
    ])

    row_a = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(now),
        "windows": {
            "weekly": {"used_pct": 37.4, "resets_at": _iso(rst_a), "window_minutes": 10080},
            "five_hour": {"used_pct": 18.2, "resets_at": _iso(now + timedelta(hours=1, minutes=41)), "window_minutes": 300},
        },
    }, now, provider="agy")
    row_b = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(now),
        "windows": {
            "weekly": {"used_pct": 9.1, "resets_at": _iso(rst_b), "window_minutes": 10080},
            "five_hour": {"used_pct": 5.7, "resets_at": _iso(now + timedelta(minutes=57)), "window_minutes": 300},
        },
    }, now, provider="agy")
    snap = {
        "generated_at": _iso(now), "stale_after_s": 900,
        "sources": {"usage_cache": {"status": "ok"}, "plan_facts": {"status": "ok", "reason": None}},
        "providers": [{"provider": "agy", "label": "AGY", "accounts": [
            {"account": "AGY Gemini", "plan": {"status": "ok"}, **row_a},
            {"account": "AGY b Gemini", "plan": {"status": "ok"}, **row_b},
        ]}],
    }
    config = subscriptions.read_pace_config()

    # With early-reset history: both routing-budget pools and pace/v1 report 37.1% (37%) and 10.9% (11%).
    states = subscriptions.pool_statuses(
        snap, plans={}, config=config, now=now, readings=subscriptions.PaceReadings(subscriptions._quota_history),
    )
    budget = state_router._public_routing_budget({"diagnostics": {"stale": False}, "pools": states})
    pace = state_router.build_pace_snapshot(now=now, snapshot=snap, config=config, pool_states=states, logins={})
    pace_by_pool = {a["pool"]: a for a in pace["accounts"]}
    assert states["agy:gemini"]["window_start_source"] == "early_reset"
    assert states["agy:gemini:b"]["window_start_source"] == "early_reset"
    assert budget["pools"]["agy:gemini"]["target_used_pct"] == pace_by_pool["agy:gemini"]["target_used_pct"] == 37.1
    assert budget["pools"]["agy:gemini:b"]["target_used_pct"] == pace_by_pool["agy:gemini:b"]["target_used_pct"] == 10.9

    # AC-04: without early-reset history, both fall back to the week before the reset date (82.7% and 16.1%).
    plain_states = subscriptions.pool_statuses(
        snap, plans={}, config=config, now=now, readings=subscriptions.PaceReadings(lambda _pool: []),
    )
    plain_pace = state_router.build_pace_snapshot(now=now, snapshot=snap, config=config, pool_states=plain_states, logins={})
    plain_by_pool = {a["pool"]: a for a in plain_pace["accounts"]}
    assert plain_states["agy:gemini"]["window_start_source"] == "meter"
    assert plain_states["agy:gemini:b"]["window_start_source"] == "meter"
    assert plain_states["agy:gemini"]["target_used_pct"] == plain_by_pool["agy:gemini"]["target_used_pct"] == 82.7
    assert plain_states["agy:gemini:b"]["target_used_pct"] == plain_by_pool["agy:gemini:b"]["target_used_pct"] == 16.1

    # Both pages render the exact same reset wording and even-pace numbers, and Overview omits the non-blocking 5h window.
    dashboards = machinery_path("api/dashboards")
    node_code = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]);
const idxHtml = fs.readFileSync(process.argv[2], "utf8");
const subsHtml = fs.readFileSync(process.argv[3], "utf8");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const nowMs = Date.parse(input.now);
Date.now = () => nowMs;
const stripTags = s => String(s).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();

const idxAfter = idxHtml.slice(idxHtml.indexOf('<script src="/machinery.js"></script>'));
const idxInline = idxAfter.slice(idxAfter.indexOf("<script>") + 8);
const {renderBriefPace} = new Function("Machinery", idxInline.slice(0, idxInline.indexOf("\nconst FOLD_PANELS = {")) + "\nreturn {renderBriefPace};")(Machinery);

const subsAfter = subsHtml.slice(subsHtml.indexOf('<script src="/machinery.js"></script>'));
const subsInline = subsAfter.slice(subsAfter.indexOf("<script>") + 8);
const {accounts} = new Function("Machinery", subsInline.slice(0, subsInline.indexOf("\nconst PANELS = [")) + "\nreturn {accounts};")(Machinery);
const reading = {receivedAt: nowMs, ageHeader: "0"};

const overviewOut = renderBriefPace(input.pace, reading, nowMs, input.pace, reading);
const overviewText = stripTags(overviewOut);
const subsOut = accounts.render(input.pace, input.pace, [reading, reading], nowMs);
const subsText = stripTags(subsOut);

const expectedResetA = "Sat 26 Dec, 21:51 UTC in 1 d 5 h";
const expectedResetB = "Thu 31 Dec, 13:44 UTC in 5 d 21 h";
assert.ok(overviewText.includes(expectedResetA), overviewText);
assert.ok(subsText.includes("Sat 26 Dec, 21:51 UTC (in 1 d 5 h)"), subsText);
assert.ok(overviewText.includes(expectedResetB), overviewText);
assert.ok(subsText.includes("Thu 31 Dec, 13:44 UTC (in 5 d 21 h)"), subsText);
// Both pages render the exact same share-left and should-be-left numbers from the same pace projection.
assert.ok(overviewText.includes("63% left should be 63%"), overviewText);
assert.ok(subsText.includes("63% left · should be 63%"), subsText);
assert.ok(overviewText.includes("91% left should be 89%"), overviewText);
assert.ok(subsText.includes("91% left · should be 89%"), subsText);
assert.equal(Machinery.formatAccountTimeLeft(30), "in 1 m");
assert.equal(Machinery.formatAccountTimeLeft(2400), "in 40 m");
assert.equal(Machinery.formatAccountTimeLeft(3600), "in 1 h");
assert.equal(Machinery.formatAccountTimeLeft(6060), "in 1 h 41 m");
assert.equal(Machinery.formatAccountTimeLeft(86400), "in 1 d");
assert.equal(Machinery.formatAccountTimeLeft(104400), "in 1 d 5 h");
assert.equal(Machinery.formatAccountTimeLeft(172800), "in 2 d");
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(dashboards / "machinery.js"), str(dashboards / "index.html"), str(dashboards / "subscriptions.html")],
        input=json.dumps({"now": _iso(now), "pace": pace}),
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert res.returncode == 0, res.stderr


def test_early_reset_with_moved_reset_date_or_five_hour_block_keeps_even_pace(monkeypatch):
    """Defect class (#3573): even pace drops back to the full week when the reset date shifts partially on an early
    reset, or disappears when the 5-hour window is currently blocking work."""
    now = datetime(2026, 12, 25, 16, 0, tzinfo=UTC)
    old_reset = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
    moved_reset = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)  # shifted by 2 days (< 7d), not a full rollover
    reset_at = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
    readings = subscriptions.PaceReadings(lambda _pool: [
        (85.0, old_reset, datetime(2026, 12, 24, 23, 0, tzinfo=UTC)),
        (1.0, moved_reset, reset_at),
        (15.0, moved_reset, datetime(2026, 12, 25, 14, 0, tzinfo=UTC)),
    ])
    row = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(now),
        "windows": {
            "weekly": {"used_pct": 18.0, "resets_at": _iso(moved_reset), "window_minutes": 10080},
            "five_hour": {"used_pct": 100.0, "resets_at": _iso(now + timedelta(minutes=40)), "window_minutes": 300},
        },
    }, now, provider="agy")
    snap = {"generated_at": _iso(now), "providers": [{"provider": "agy", "accounts": [{"account": "AGY Gemini", **row}]}]}
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)
    config = subscriptions.read_pace_config()
    states = subscriptions.pool_statuses(snap, plans={}, config=config, now=now, readings=readings)
    pace = state_router.build_pace_snapshot(now=now, snapshot=snap, config=config, pool_states=states, logins={})
    pace_row = next(a for a in pace["accounts"] if a["pool"] == "agy:gemini")
    # 16h elapsed out of 92h remaining from reset_at (with 1.0% baseline) => 1 + 99 * 16/92 = 18.2%
    expected = round(1.0 + 99.0 * 16.0 / 92.0, 1)
    assert states["agy:gemini"]["status"] == "near_cap" and states["agy:gemini"]["pace_reason"] == "session_used_up"
    assert states["agy:gemini"]["window_start_source"] == "early_reset"
    assert states["agy:gemini"]["target_used_pct"] == pace_row["target_used_pct"] == expected


def test_brief_pace_carries_plan_server_logins_and_google_ai_credits_and_matches_subscriptions_table(
    tmp_path, monkeypatch,
):
    """Defect class (#3608): /api/monitor/brief/v1 omits plan end, peer-server sign-ins, or Google AI plan a/b
    prepaid credits, leaks stale credit balances across snapshot aging, or renders different numbers between
    /machinery and /subscriptions."""
    from lu_machinery.api import ai_accounts, state_helpers

    now = datetime.now(UTC).replace(microsecond=0)
    _write_multi_account_fixture(tmp_path, monkeypatch, now=now)
    # Attach a peer server sign-in on Codex a alongside main.
    with account_logins._lock:
        snap = dict(account_logins._snapshot or {})
        snap["servers"] = [
            {
                "server": "host-peer",
                "account": "Codex a",
                "logged_in": True,
                "expires_at": _iso(now + timedelta(days=9)),
                "reason_code": None,
            },
            {
                "server": "host-peer",
                "account": "AGY b",
                "logged_in": False,
                "expires_at": None,
                "reason_code": None,
            },
        ]
        account_logins._snapshot = snap

    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx)
    local = _local_client(app)
    # Cold ai_accounts cache (F3): brief.pace still emits unmeasured Google AI plan a/b rows (never 'none' or omitted).
    cold_pace = local.get("/api/monitor/brief/v1").json()["pace"]
    cold_credits = {c["id"]: c for c in cold_pace.get("credit_pools") or []}
    assert "gemini:a:api_credit" in cold_credits and cold_credits["gemini:a:api_credit"]["left"]["value"] is None
    assert "gemini:b:api_credit" in cold_credits and cold_credits["gemini:b:api_credit"]["left"]["value"] is None

    # Seed cached ai_accounts local state (with Google AI plan a measured and b unmeasured) — zero live probes.
    valid_day = (now + timedelta(days=6)).strftime("%Y-%m-%d")
    expected_end = (now + timedelta(days=7)).strftime("%Y-%m-%d")
    state_helpers.cache_set(
        state_helpers.ctx_scoped_ttl_key(ctx, ai_accounts._SCHEMA),
        {
            "observed_at": _iso(now - timedelta(seconds=30)),
            "credit_models": {},
            "credits": {},
            "gemini": {
                "a": {
                    "usage_usd": 36.28,
                    "estimated_remaining_usd": 63.72,
                    "valid_until": valid_day,
                    "fetched_at": _iso(now - timedelta(seconds=30)),
                    "starts_on": "2026-12-11",
                },
                "b": {
                    "usage_usd": None,
                    "estimated_remaining_usd": None,
                    "valid_until": valid_day,
                    "fetched_at": _iso(now - timedelta(seconds=30)),
                },
            },
        },
    )

    brief = local.get("/api/monitor/brief/v1")
    assert brief.status_code == 200
    pace = brief.json()["pace"]

    by_pool = {a["pool"]: a for a in pace["accounts"]}
    assert "plan" in by_pool["codex:a"]
    assert by_pool["codex:a"]["sign_in"]["servers"] == [
        {
            "server": "host-peer",
            "logged_in": True,
            "expires_at": _iso(now + timedelta(days=9)),
            "reason_code": None,
        },
    ]
    credits_by_id = {c["id"]: c for c in pace.get("credit_pools") or []}
    assert credits_by_id["gemini:a:api_credit"]["left"]["value"] == 63.72
    assert credits_by_id["gemini:a:api_credit"]["expires_at"]["value"].startswith(expected_end)
    assert credits_by_id["gemini:b:api_credit"]["left"]["value"] is None
    assert credits_by_id["gemini:b:api_credit"]["expires_at"]["value"].startswith(expected_end)

    # Stale snapshot aging withdraws verdict and credit_pools balances (AC-05).
    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    now_ts = time.time()
    writer.write_snapshot(
        key="state:pace:v1",
        status_code=200,
        content_type="application/json",
        body=json.dumps(pace, separators=(",", ":")).encode("utf-8"),
        collected_at=now_ts - 1200.0,
        observed_at=now_ts - 1260.0,
        stale_after_s=900.0,
        unavailable=False,
        headers={},
    )
    writer.close()
    monkeypatch.setenv(snapshot_store.SNAPSHOT_MODE_ENV, "snapshot")
    monkeypatch.setenv(snapshot_store.SNAPSHOT_COLLECTOR_ENV, "external")
    aged = _local_client(api_main.create_app(ctx)).get("/api/state/pace/v1").json()
    assert all(a["verdict"] == "unknown" for a in aged["accounts"])
    aged_credits = {c["id"]: c for c in aged.get("credit_pools") or []}
    assert aged_credits["gemini:a:api_credit"]["left"]["value"] is None
    assert all(
        item["sign_in"]["status"] == "unknown" and item["sign_in"]["logged_in"] is None
        for item in aged.get("other_server_sign_ins") or []
    )

    # Cross-page parity (AC-03): /machinery and /subscriptions render the exact same table rows and numbers
    # through the shared pace projection.
    monkeypatch.delenv(snapshot_store.SNAPSHOT_MODE_ENV, raising=False)
    monkeypatch.delenv(snapshot_store.SNAPSHOT_COLLECTOR_ENV, raising=False)
    dashboards = machinery_path("api/dashboards")
    node_code = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]);
const idxHtml = fs.readFileSync(process.argv[2], "utf8");
const subsHtml = fs.readFileSync(process.argv[3], "utf8");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const nowMs = Date.parse(input.now);
Date.now = () => nowMs;
const stripTags = s => String(s).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
const extractTableRows = html => {
  const tableMatch = html.match(/<table class="acct-table">[\s\S]*?<\/table>/);
  assert.ok(tableMatch, "expected shared acct-table");
  return [...tableMatch[0].matchAll(/<tr class="acct-row[^"]*" data-pool="([^"]*)">([\s\S]*?)<\/tr>/g)].map(m => ({
    pool: m[1],
    cells: [...m[2].matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/g)].map(c => stripTags(c[1])),
  }));
};
const idxInline = idxHtml.slice(idxHtml.indexOf('<script src="/machinery.js"></script>')).split("<script>")[1].split("\nconst FOLD_PANELS = {")[0];
const subsInline = subsHtml.slice(subsHtml.indexOf('<script src="/machinery.js"></script>')).split("<script>")[1].split("\nconst PANELS = [")[0];
const {renderBriefPace} = new Function("Machinery", idxInline + "\nreturn {renderBriefPace};")(Machinery);
const {accounts, renderPrepaidCredits} = new Function("Machinery", subsInline + "\nreturn {accounts, renderPrepaidCredits};")(Machinery);
const reading = {receivedAt: nowMs, ageHeader: "0"};

const briefOut = renderBriefPace(input.pace, reading, nowMs, input.pace, reading);
const subsOut = accounts.render(input.pace, input.pace, [reading, reading], nowMs);
const prepaidOut = renderPrepaidCredits(input.pace, nowMs);
const briefRows = extractTableRows(briefOut);
const codexA = briefRows.find(r => r.pool === "codex:a");
assert.ok(codexA.cells[9].includes("main · ") && codexA.cells[9].includes("host-peer · "), codexA.cells[9]);
const peerOnly = briefRows.find(r => r.cells[0] === "AGY b");
assert.ok(peerOnly && peerOnly.cells[9].includes("host-peer · SIGNED OUT"), JSON.stringify(peerOnly));
const gemA = briefRows.find(r => r.pool === "gemini:a:api_credit");
const gemB = briefRows.find(r => r.pool === "gemini:b:api_credit");
assert.ok(gemA.cells[7].includes("$63.72 USD"), gemA.cells[7]);
assert.ok(gemB.cells[7].includes("not measured"), gemB.cells[7]);
// Budget shows the same peer sign-ins (signed-out first) and places Google AI plan credits in the closed prepaid list.
const subsCards = [...subsOut.matchAll(/<details class="acct-card[^"]*" data-pool="([^"]*)"[^>]*>([\s\S]*?)<\/details>/g)]
  .map(m => ({pool: m[1], text: stripTags(m[2])}));
assert.ok(subsCards[0].text.includes("AGY b") && subsCards[0].text.includes("signed out"), JSON.stringify(subsCards[0]));
const subsCodexA = subsCards.find(c => c.pool === "codex:a");
assert.ok(subsCodexA && subsCodexA.text.includes("main · ") && subsCodexA.text.includes("host-peer · "), JSON.stringify(subsCodexA));
assert.ok(stripTags(prepaidOut).includes("63.72 USD"), prepaidOut);
assert.ok(stripTags(prepaidOut).includes("Google AI plan b") && stripTags(prepaidOut).includes("Unknown"), prepaidOut);
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(dashboards / "machinery.js"), str(dashboards / "index.html"), str(dashboards / "subscriptions.html")],
        input=json.dumps({
            "now": _iso(now),
            "pace": pace,
        }),
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert res.returncode == 0, res.stderr


def test_cross_page_parity_under_84h_claude_target_held_5h_and_free_resets(monkeypatch):
    """Defect class (PR #3612 F1/F4): _public_routing_budget strips central verdict/weekly target fields,
    causing /machinery and /subscriptions to disagree during Claude's first 84h, drop the held line on /machinery,
    or hide available free limit resets."""
    now = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    claude_reset = now + timedelta(hours=126)  # 42h into a 168h week => weekly even-pace = 25% used (75% left)
    codex_reset = now + timedelta(hours=96)
    readings = subscriptions.PaceReadings(lambda pool: [
        (16.0 if pool.startswith("claude:") else 30.0, claude_reset if pool.startswith("claude:") else codex_reset, now - timedelta(hours=2)),
        (20.0 if pool.startswith("claude:") else 34.0, claude_reset if pool.startswith("claude:") else codex_reset, now),
    ])
    claude_a = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(now),
        "windows": {
            "weekly": {"used_pct": 20.0, "resets_at": _iso(claude_reset), "window_minutes": 10080},
            "five_hour": {"used_pct": 15.0, "resets_at": _iso(now + timedelta(hours=3)), "window_minutes": 300},
        },
    }, now, provider="claude")
    claude_b = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(now),
        "windows": {
            "weekly": {"used_pct": 20.0, "resets_at": _iso(claude_reset), "window_minutes": 10080},
            "five_hour": {"used_pct": 100.0, "resets_at": _iso(now + timedelta(hours=2)), "window_minutes": 300},
        },
    }, now, provider="claude")
    codex_a = subscriptions._monitor_account({
        "freshness": "fresh", "fetched_at": _iso(now),
        "windows": {
            "weekly": {"used_pct": 34.0, "resets_at": _iso(codex_reset), "window_minutes": 10080},
            "five_hour": {"used_pct": 20.0, "resets_at": _iso(now + timedelta(hours=4)), "window_minutes": 300},
        },
    }, now, provider="codex")
    codex_a["banked_resets"] = {
        "status": "ok",
        "source": "provider",
        "count": 2,
        "items": [{"kind": "reset", "count": 2, "expires_on": "2027-01-14"}],
    }
    subs_snap = {
        "generated_at": _iso(now),
        "stale_after_s": 900,
        "providers": [
            {"provider": "claude", "label": "Claude", "accounts": [
                {"account": "Claude a", **claude_a},
                {"account": "Claude b", **claude_b},
            ]},
            {"provider": "codex", "label": "Codex", "accounts": [
                {"account": "Codex a", **codex_a},
            ]},
        ],
    }
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: False)
    config = subscriptions.read_pace_config()
    config["subscription_pools"]["claude:a"]["deplete_within_hours"] = 84
    config["subscription_pools"]["claude:b"]["deplete_within_hours"] = 84
    states = subscriptions.pool_statuses(subs_snap, plans={}, config=config, now=now, readings=readings)
    in_flight = {"claude:a": 1, "claude:b": 0, "codex:a": 2}
    pace = state_router.build_pace_snapshot(
        now=now, snapshot=subs_snap, config=config, pool_states=states,
        logins={"state": "ok", "accounts": [], "servers": []}, in_flight_by_pool=in_flight,
    )
    dashboards = machinery_path("api/dashboards")
    node_code = r"""
const assert = require("node:assert/strict"), fs = require("node:fs");
const Machinery = require(process.argv[1]);
const idxHtml = fs.readFileSync(process.argv[2], "utf8");
const subsHtml = fs.readFileSync(process.argv[3], "utf8");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const nowMs = Date.parse(input.now);
Date.now = () => nowMs;
const stripTags = s => String(s).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
const extractTableRows = html => {
  const m = html.match(/<table class="acct-table">[\s\S]*?<\/table>/);
  assert.ok(m, "expected shared acct-table");
  return [...m[0].matchAll(/<tr class="acct-row[^"]*" data-pool="([^"]*)">([\s\S]*?)<\/tr>/g)].map(r => ({
    pool: r[1],
    cells: [...r[2].matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/g)].map(c => stripTags(c[1])),
  }));
};
const idxInline = idxHtml.slice(idxHtml.indexOf('<script src="/machinery.js"></script>')).split("<script>")[1].split("\nconst FOLD_PANELS = {")[0];
const subsInline = subsHtml.slice(subsHtml.indexOf('<script src="/machinery.js"></script>')).split("<script>")[1].split("\nconst PANELS = [")[0];
const {renderBriefPace} = new Function("Machinery", idxInline + "\nreturn {renderBriefPace};")(Machinery);
const {accounts} = new Function("Machinery", subsInline + "\nreturn {accounts};")(Machinery);
const reading = {receivedAt: nowMs, ageHeader: "0"};

const briefRows = extractTableRows(renderBriefPace(input.pace, reading, nowMs, input.pace, reading));
const subsOut = accounts.render(input.pace, input.pace, [reading, reading], nowMs);
const subsCard = pool => stripTags(subsOut.match(new RegExp(`<details[^>]*data-pool="${pool}"[^>]*>[\\s\\S]*?</details>`))?.[0] || "");
const claudeA = briefRows.find(r => r.pool === "claude:a");
const claudeB = briefRows.find(r => r.pool === "claude:b");
const codexA = briefRows.find(r => r.pool === "codex:a");
assert.ok(claudeA.cells[2].includes("80% left should be 75%"), claudeA.cells[2]);
assert.ok(claudeB.cells[1].includes("held: 5-hour window used up"), claudeB.cells[1]);
assert.ok(codexA.cells[3].includes("+2 free resets (ends 2027-01-14)"), codexA.cells[3]);
assert.ok(subsCard("claude:a").includes("80% left · should be 75%"), subsCard("claude:a"));
assert.ok(subsCard("claude:b").includes("Routing held: 5-hour window used up"), subsCard("claude:b"));
assert.ok(subsCard("codex:a").includes("+2 free resets (ends 2027-01-14)"), subsCard("codex:a"));
"""
    res = subprocess.run(
        ["node", "-e", node_code, str(dashboards / "machinery.js"), str(dashboards / "index.html"), str(dashboards / "subscriptions.html")],
        input=json.dumps({"now": _iso(now), "pace": pace}),
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert res.returncode == 0, res.stderr
