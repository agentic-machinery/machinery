"""Tests for unified subscription account verdicts, the 36-hour fallback rule, and reset-first routing (#3584)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from lu_machinery.api import ai_accounts, state_router, subscriptions
from lu_machinery.dispatcher import pool_pace

_DEC25_1739 = datetime(2026, 12, 25, 17, 39, tzinfo=UTC)

# Exact live readings of 25 December 2026, 17:39 UTC (pool, used %, 3h burn pp/h, reset ISO).
_DEC25_READINGS: dict[str, tuple[float, float, str]] = {
    "claude:a": (30.0, 1.00, "2026-12-28T07:00:00Z"),
    "claude:b": (18.0, 0.67, "2026-12-28T22:00:00Z"),
    "codex:a": (100.0, 0.00, "2026-12-26T22:09:55Z"),
    "codex:b": (82.0, 0.17, "2026-12-26T21:58:28Z"),
    "agy:gemini": (42.1, 1.89, "2026-12-26T21:51:22Z"),
    "agy:claude_gpt": (52.6, 4.24, "2026-12-31T23:21:53Z"),
    "agy:gemini:b": (10.5, 0.69, "2026-12-31T13:44:32Z"),
    "agy:claude_gpt:b": (100.0, 0.00, "2026-12-26T12:41:21Z"),
}

_POOL_TO_ACCOUNT: dict[str, tuple[str, str]] = {
    "claude:a": ("Claude a", "claude"),
    "claude:b": ("Claude b", "claude"),
    "codex:a": ("Codex a", "codex"),
    "codex:b": ("Codex b", "codex"),
    "agy:gemini": ("AGY Gemini", "agy"),
    "agy:claude_gpt": ("AGY Claude/GPT", "agy"),
    "agy:gemini:b": ("AGY b Gemini", "agy"),
    "agy:claude_gpt:b": ("AGY b Claude/GPT", "agy"),
}


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dec25_snapshot_and_readings() -> tuple[dict[str, Any], subscriptions.PaceReadings]:
    """Build a Monitor subscriptions snapshot and 3h PaceReadings history matching 25 Dec 2026 17:39 UTC."""
    by_provider: dict[str, list[dict[str, Any]]] = {}
    history: dict[str, list[tuple[float, datetime, datetime]]] = {}
    for pool_id, (used, burn, reset_iso) in _DEC25_READINGS.items():
        account, provider = _POOL_TO_ACCOUNT[pool_id]
        reset_dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        # 3-hour history ending at _DEC25_1739 reproducing the exact 3h burn rate.
        three_h_ago = _DEC25_1739 - timedelta(hours=3)
        start_used = max(0.0, used - burn * 3.0)
        history[pool_id] = [(start_used, reset_dt, three_h_ago)]
        weekly = {
            "status": "ok",
            "label": "Weekly",
            "window_minutes": 10080,
            "used_pct": round(used, 1),
            "used_pct_exact": used,
            "left_pct": round(100.0 - used, 1),
            "resets_at": reset_iso,
            "resets_in_s": int((reset_dt - _DEC25_1739).total_seconds()),
            "reset_passed": False,
        }
        by_provider.setdefault(provider, []).append({
            "account": account,
            "plan_key": pool_id.replace(":", "_"),
            "source": "monitor",
            "reading": {"status": "fresh", "read_at": _iso(_DEC25_1739), "age_s": 0, "reason": None},
            "weekly": weekly,
            "pace": subscriptions._computed_pace(weekly, _DEC25_1739, _DEC25_1739),
            "session": {"status": "none"},
            "extra_windows": [],
            "breakdown": [],
            "credits": {"status": "none"},
            "banked_resets": {"status": "unknown", "reason": "not_in_plan_facts"},
            "plan": {"status": "ok", "ended": False},
        })
    snapshot = {
        "generated_at": _iso(_DEC25_1739),
        "stale_after_s": subscriptions.STALE_AFTER_S,
        "sources": {"usage_cache": {"status": "ok"}, "plan_facts": {"status": "ok", "reason": None}},
        "providers": [
            {"provider": provider, "label": provider.title(), "accounts": rows}
            for provider, rows in by_provider.items()
        ],
    }
    return snapshot, subscriptions.PaceReadings(lambda pool: history.get(pool, []))


def test_dec25_1739_verdicts_and_36h_rule_agree_across_pool_pace_api_and_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (AC-01, #3584): verdicts diverge between pool_pace, /api/state/pace/v1, routing-budget,
    and /api/ai-accounts/v1, or the 36-hour fallback rule fails to release agy:gemini from the even line."""
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)
    config = subscriptions.read_pace_config()
    snapshot, readings = _dec25_snapshot_and_readings()
    # Build direct pool rows at _DEC25_1739 (ahead of the even line on agy:gemini after an early reset
    # so the 36-hour rule is actively exercised).
    pool_rows: dict[str, dict[str, Any]] = {}
    for pool_id, (used, burn, reset_iso) in _DEC25_READINGS.items():
        reset_dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        # Place agy:gemini window_started_at 10h ago so 42.1% used is far ahead of its even line (~26%).
        started = (_DEC25_1739 - timedelta(hours=10)) if pool_id == "agy:gemini" else (reset_dt - timedelta(days=7))
        pool_rows[pool_id] = {
            "status": "near_cap" if used >= 99.0 else "cool",
            "used_pct": used,
            "used_pct_exact": used,
            "burn_pct_per_hour": burn,
            "weekly_resets_at": reset_iso,
            "window_started_at": _iso(started),
            "meter_read_at": _iso(_DEC25_1739),
            "stale": False,
            "reserved_for_reviews": bool(
                (config["subscription_pools"].get(pool_id) or {}).get("reserved_for_reviews", False)
            ),
        }

    direct = pool_pace.pool_verdicts(pool_rows, _DEC25_1739)

    assert direct["claude:a"]["verdict"] == "too_slow"
    assert round(direct["claude:a"]["projected_expire_pct"]) == 9
    assert direct["claude:b"]["verdict"] == "too_slow"
    assert round(direct["claude:b"]["projected_expire_pct"]) == 31
    assert direct["codex:a"]["verdict"] == "used_up"
    assert direct["codex:b"]["verdict"] == "too_slow"
    assert round(direct["codex:b"]["projected_expire_pct"]) == 13
    assert direct["agy:gemini"]["verdict"] == "ok"
    assert round(direct["agy:gemini"]["projected_expire_pct"]) == 5
    assert direct["agy:gemini"]["has_fallback"] is True
    assert direct["agy:gemini"]["full_speed"] is True
    assert direct["agy:gemini"]["held_by_line"] is False
    assert direct["agy:claude_gpt"]["verdict"] == "too_fast"
    assert direct["agy:claude_gpt"]["runs_out_at"] is not None
    # agy:gemini:b at 10.5% used / 0.69 pp/h empties ~10.4h before its 140.1h reset -> too_fast (>1h early).
    assert direct["agy:gemini:b"]["verdict"] == "too_fast"
    assert direct["agy:gemini:b"]["runs_out_at"] is not None
    assert direct["agy:gemini:b"]["reserved_for_reviews"] is True
    assert direct["agy:claude_gpt:b"]["verdict"] == "used_up"

    # Now verify subscriptions.pool_statuses -> /api/state/pace/v1 -> /api/ai-accounts/v1 produce identical verdicts.
    states = subscriptions.pool_statuses(snapshot, plans={}, now=_DEC25_1739, config=config, readings=readings)
    # Give agy:gemini an early-reset start so its even line is below 42.1%, proving 36h exemption holds end-to-end.
    states["agy:gemini"]["window_started_at"] = _iso(_DEC25_1739 - timedelta(hours=10))
    pace = state_router.build_pace_snapshot(
        now=_DEC25_1739,
        snapshot=snapshot,
        config=config,
        pool_states=states,
        logins={"state": "ok", "accounts": []},
    )
    pace_by_pool = {row["pool"]: row for row in pace["accounts"]}
    account_rows = {
        row["account"]: row
        for provider in snapshot["providers"]
        for row in provider["accounts"]
    }
    limits = ai_accounts.build_limits(
        account_rows=account_rows,
        active_pools=subscriptions.shown_pool_ids(),
        pool_states=states,
        credit_rows=[],
        credit_statuses={},
        credit_models={},
        thresholds=config["unspent_headroom"],
        now=_DEC25_1739,
    )
    limits_by_pool = {
        item["pool_id"]: item
        for bucket in ("runs_out", "unspent", "fine", "unknown")
        for item in limits[bucket]
        if item["window"] == "weekly"
    }

    for pool_id in _DEC25_READINGS:
        assert states[pool_id]["verdict"] == direct[pool_id]["verdict"], pool_id
        assert pace_by_pool[pool_id]["verdict"] == direct[pool_id]["verdict"], pool_id
        assert limits_by_pool[pool_id]["verdict"] == direct[pool_id]["verdict"], pool_id
        assert pace_by_pool[pool_id]["projected_expire_pct"] == pytest.approx(
            direct[pool_id]["projected_expire_pct"], abs=0.1
        ), pool_id

    assert pace_by_pool["agy:gemini"]["held_by_line"] is False
    assert pace_by_pool["agy:gemini"]["full_speed"] is True
    assert round(pace_by_pool["claude:b"]["projected_expire_pct"]) == 31
    assert round(pace_by_pool["codex:b"]["projected_expire_pct"]) == 13


def test_36h_full_speed_rule_requires_usable_fallback_sibling() -> None:
    """Defect class (#3584): an account 25-36h from reset is held back despite a usable sibling, OR
    released at full speed when its only sibling is used up."""
    now = _DEC25_1739
    reset = now + timedelta(hours=30)
    # 20 hours into an early-reset window -> even line is ~40%, used is 60% -> ahead of line.
    start = now - timedelta(hours=20)
    row = {
        "status": "cool",
        "used_pct": 60.0,
        "window_started_at": _iso(start),
        "weekly_resets_at": _iso(reset),
    }

    # Without fallback (single account): 30h > 24h FINAL_DAY_HOURS -> held by the even line.
    assert pool_pace.line(row, now, has_fallback=False)["starts_at"] is not None
    # With fallback sibling: 30h <= 36h FALLBACK_FULL_SPEED_HOURS -> full speed, not held back.
    assert pool_pace.line(row, now, has_fallback=True)["starts_at"] is None

    # fallback_siblings distinguishes a usable sibling from a used-up sibling.
    usable_pools = {
        "agy:gemini": row,
        "agy:gemini:b": {"status": "cool", "used_pct": 10.5, "weekly_resets_at": _iso(now + timedelta(days=5))},
    }
    exhausted_pools = {
        "agy:gemini": row,
        "agy:gemini:b": {"status": "near_cap", "used_pct": 100.0, "weekly_resets_at": _iso(now + timedelta(days=5))},
    }
    assert pool_pace.fallback_siblings(usable_pools, now)["agy:gemini"] is True
    assert pool_pace.fallback_siblings(exhausted_pools, now)["agy:gemini"] is False


def test_choose_prefers_earliest_reset_unless_reserved_for_reviews() -> None:
    """Defect class (#3584): account choice ignores earliest reset in favor of a later-resetting sibling,
    or consumes a review-reserved account (agy:gemini:b) for ordinary work ahead of agy:gemini."""
    now = _DEC25_1739
    soon = _iso(now + timedelta(hours=40))
    later = _iso(now + timedelta(hours=90))

    # Non-reserved Claude accounts: earliest reset (b at 40h) wins over later reset (a at 90h) even with lower deficit.
    claude_budget = {
        "generated_at": _iso(now),
        "pools": {
            "claude:a": {
                "route": {"agent": "claude", "account": "a"},
                "status": "cool",
                "target_model": "fixed_anchor",
                "used_pct": 30.0,
                "weekly_resets_at": later,
                "pace_deficit_pct_per_hour": 0.9,
            },
            "claude:b": {
                "route": {"agent": "claude", "account": "b"},
                "status": "cool",
                "target_model": "fixed_anchor",
                "used_pct": 40.0,
                "weekly_resets_at": soon,
                "pace_deficit_pct_per_hour": 0.1,
            },
        },
    }
    claude_choice = pool_pace.choose("claude", "a", claude_budget, lambda _label: None, now=now)
    assert (claude_choice["chosen"], claude_choice["source"]) == ("b", "pace")

    # Gemini accounts: agy:gemini:b is reserved_for_reviews, so ordinary work still picks agy:gemini even when b resets sooner.
    agy_budget = {
        "generated_at": _iso(now),
        "pools": {
            "agy:gemini": {
                "route": {"agent": "agy", "account": "a"},
                "status": "cool",
                "target_model": "rolling",
                "used_pct": 30.0,
                "weekly_resets_at": later,
                "pace_deficit_pct_per_hour": 0.1,
                "reserved_for_reviews": False,
            },
            "agy:gemini:b": {
                "route": {"agent": "agy", "account": "b"},
                "status": "cool",
                "target_model": "rolling",
                "used_pct": 10.0,
                "weekly_resets_at": soon,
                "pace_deficit_pct_per_hour": 0.9,
                "reserved_for_reviews": True,
            },
        },
    }

    def chosen_gemini(*, for_review: bool) -> dict[str, Any]:
        served = state_router._public_routing_budget(agy_budget)  # the dispatcher sees only what Monitor serves
        return pool_pace.choose("agy", "a", served, lambda _label: None, now=now, for_review=for_review)

    ordinary = chosen_gemini(for_review=False)
    assert ordinary["chosen"] == "a"
    # Reviews may use agy:gemini:b directly when it resets first.
    review = chosen_gemini(for_review=True)
    assert review["chosen"] == "b"
    # If agy:gemini is exhausted, ordinary work can still fall back to agy:gemini:b.
    agy_budget["pools"]["agy:gemini"]["status"] = "near_cap"
    fallback = chosen_gemini(for_review=False)
    assert fallback["chosen"] == "b"


_DEC27 = datetime(2026, 12, 27, 9, 17, tzinfo=UTC)


def _dec27_row(account: str, used: float, burn: float | None, hours: float, **fields: Any) -> dict[str, Any]:
    """An open account that resets in ``hours``; its deficit follows from what is left and the measured burn."""
    required = (100.0 - used) / hours
    return {
        "route": {"agent": "claude", "account": account}, "status": "cool", "target_model": "fixed_anchor",
        "used_pct": used, "weekly_resets_at": _iso(_DEC27 + timedelta(hours=hours)),
        "required_burn_pct_per_hour": required, "burn_pct_per_hour": burn, "burn_3h_pct_per_hour": burn,
        "pace_deficit_pct_per_hour": 0.1 if burn is None else required - burn, **fields,
    }


# From the record of 27 December 2026: both deficits, both verdicts, the 18 % and which one resets first. The use and
# the hours are chosen to give exactly those.
_TOO_FAST = _dec27_row("a", 70.0, 30.0 / 15.0 + 0.236, 15.0)  # deficit -0.236, resets first
_WOULD_EXPIRE = _dec27_row("b", 60.0, 40.0 / 20.7 - 0.869, 20.7)  # deficit +0.869, 18 % would expire


@pytest.mark.parametrize(("a", "b", "verdicts", "chosen", "reason"), [
    pytest.param(_TOO_FAST, _WOULD_EXPIRE, ("too_fast", "too_slow"), "b", "sibling_too_fast", id="recorded-27-december"),
    pytest.param(_TOO_FAST, _dec27_row("b", 60.0, 40.0 / 80.0, 80.0), ("too_fast", "ok"), "b", "sibling_too_fast",
                 id="sibling-on-pace-outside-its-window"),
    pytest.param(_TOO_FAST, _dec27_row("b", 60.0, 3.0, 20.7), ("too_fast", "too_fast"), "a", "largest_deficit",
                 id="all-too-fast"),
    pytest.param(_dec27_row("a", 70.0, 1.0, 15.0), _WOULD_EXPIRE, ("too_slow", "too_slow"), "a", "full_speed_window",
                 id="none-too-fast"),
    pytest.param(_TOO_FAST, _dec27_row("b", 60.0, None, 20.7), ("too_fast", "unknown"), "a", "full_speed_window",
                 id="sibling-unknown"),
    pytest.param(_TOO_FAST, _dec27_row("b", 96.0, 0.2, 20.7), ("too_fast", "ok"), "a", "full_speed_window",
                 id="sibling-at-its-last-share"),
    pytest.param(_TOO_FAST, {**_WOULD_EXPIRE, "reserved_for_reviews": True}, ("too_fast", "too_slow"), "a",
                 "sibling_kept_for_reviews", id="sibling-kept-for-reviews"),
])
def test_an_account_that_is_too_fast_gives_way_to_a_sibling_that_can_relieve_it(
    a: dict[str, Any], b: dict[str, Any], verdicts: tuple[str, str], chosen: str, reason: str,
) -> None:
    """Defect class (#3584): new work goes to the account that resets first although it will run out before that,
    while its sibling lets allowance expire; or the record names a rule that did not decide."""
    budget = state_router._public_routing_budget({"generated_at": _iso(_DEC27), "pools": {"claude:a": a, "claude:b": b}})
    record = pool_pace.choose("claude", "a", budget, lambda _label: None, now=_DEC27)
    assert tuple(record["candidates"][label]["verdict"] for label in ("a", "b")) == verdicts
    assert (record["chosen"], record["source"], record["reason"]) == (chosen, "pace", reason)
    served = state_router._public_routing_budget({**budget, "preferred_claude_account_reason": record["reason"]})
    assert served["preferred_claude_account_reason"] == reason  # Monitor withholds a reason it does not know


def test_account_verdict_handles_unknown_stale_and_missing_burn() -> None:
    """Defect class (#3584): stale or missing readings fabricate a concrete verdict instead of unknown."""
    now = _DEC25_1739
    reset = _iso(now + timedelta(hours=40))

    stale = pool_pace.account_verdict(
        {"used_pct": 40.0, "weekly_resets_at": reset, "burn_pct_per_hour": 0.5, "stale": True},
        now,
    )
    assert stale["verdict"] == "unknown" and stale["reason"] == "stale_reading"

    no_burn = pool_pace.account_verdict(
        {"used_pct": 40.0, "weekly_resets_at": reset, "meter_read_at": _iso(now)},
        now,
    )
    assert no_burn["verdict"] == "unknown" and no_burn["reason"] == "recent_use_unknown"
    assert no_burn["required_burn_pct_per_hour"] == pytest.approx(60.0 / 40.0)


def test_account_verdict_flags_early_runout_beyond_one_hour_as_too_fast() -> None:
    """Defect class (F2, #3584): an account emptying hours before its reset is misreported as ok with no run-out time."""
    now = _DEC25_1739
    for remaining_h, early_h in ((160.0, 12.0), (100.0, 7.0), (50.0, 3.0)):
        reset = _iso(now + timedelta(hours=remaining_h))
        used = 50.0
        burn = (100.0 - used) / (remaining_h - early_h)
        verdict = pool_pace.account_verdict(
            {"used_pct": used, "weekly_resets_at": reset, "burn_3h_pct_per_hour": burn, "meter_read_at": _iso(now)},
            now,
        )
        assert verdict["verdict"] == "too_fast", (remaining_h, early_h)
        assert verdict["runs_out_at"] is not None
        assert verdict["runs_out_before_reset_s"] == pytest.approx(early_h * 3600, abs=5)

    # Emptying 30 minutes before reset is within the 1-hour tolerance -> ok.
    within = pool_pace.account_verdict(
        {
            "used_pct": 50.0,
            "weekly_resets_at": _iso(now + timedelta(hours=50.0)),
            "burn_3h_pct_per_hour": 50.0 / 49.5,
            "meter_read_at": _iso(now),
        },
        now,
    )
    assert within["verdict"] == "ok"


def test_pool_verdicts_matches_served_pool_view_for_session_near_cap_and_missing_3h_burn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F1, #3584): pool_verdicts() reads routing burn_pct_per_hour instead of measured 3h burn,
    disagreeing with routing-budget/_pool_view on session_used_up near_cap rows and rows without recent 3h burn."""
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)
    config = subscriptions.read_pace_config()
    snapshot, readings = _dec25_snapshot_and_readings()
    # Mark Claude b as hitting its 5-hour session cap (routing status=near_cap, routing burn_pct_per_hour=None)
    # while keeping its 3h weekly burn intact.
    for provider in snapshot["providers"]:
        for acct in provider["accounts"]:
            if acct["account"] == "Claude b":
                acct["session"] = {
                    "status": "ok",
                    "used_pct": 100.0,
                    "left_pct": 0.0,
                    "resets_at": _iso(_DEC25_1739 + timedelta(hours=2)),
                    "reset_passed": False,
                }

    states = subscriptions.pool_statuses(snapshot, plans={}, now=_DEC25_1739, config=config, readings=readings)
    served = state_router._pool_view({"subscriptions": snapshot, "pools": states}, {}, now=_DEC25_1739)
    assert served["claude:b"]["status"] == "near_cap"
    assert served["claude:b"]["pace_reason"] == "session_used_up"
    assert served["claude:b"]["burn_pct_per_hour"] is None
    assert served["claude:b"]["verdict"] == "too_slow"
    assert served["claude:b"]["burn_3h_pct_per_hour"] == pytest.approx(0.67, abs=0.01)

    # pool_verdicts() on the served routing-budget rows MUST agree with served["verdict"] (not unknown!).
    watched = pool_pace.pool_verdicts(served, _DEC25_1739)
    assert watched["claude:b"]["verdict"] == served["claude:b"]["verdict"] == "too_slow"
    assert watched["claude:b"]["projected_expire_pct"] == pytest.approx(
        served["claude:b"]["projected_expire_pct"], abs=0.1
    )

    # Now run with NO recent 3h burn readings: routing burn_pct_per_hour falls back to whole-window average,
    # while burn_3h_pct_per_hour is None. Both _pool_view and pool_verdicts MUST report unknown (recent_use_unknown).
    empty_readings = subscriptions.PaceReadings(lambda _pool: [])
    no_recent_states = subscriptions.pool_statuses(
        snapshot, plans={}, now=_DEC25_1739, config=config, readings=empty_readings
    )
    no_recent_served = state_router._pool_view(
        {"subscriptions": snapshot, "pools": no_recent_states}, {}, now=_DEC25_1739
    )
    no_recent_watched = pool_pace.pool_verdicts(no_recent_served, _DEC25_1739)
    for pool_id in ("claude:a", "claude:b", "codex:b", "agy:gemini", "agy:gemini:b", "agy:claude_gpt"):
        assert no_recent_served[pool_id]["verdict"] == "unknown", pool_id
        assert no_recent_watched[pool_id]["verdict"] == "unknown", pool_id
        assert no_recent_watched[pool_id]["reason"] == "recent_use_unknown", pool_id


def test_cli_choose_account_offers_review_reserved_agy_b_only_to_reviews(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (F3, #3584): cli.choose_account() omits for_review, so unpinned read-only reviews
    are treated as ordinary work and cannot pick review-reserved agy:gemini:b."""
    import argparse

    from lu_machinery.agent_runtime import agy_accounts
    from lu_machinery.dispatcher import admission, cli, pool_selector

    now = datetime.now(UTC)
    soon = _iso(now + timedelta(hours=40))
    later = _iso(now + timedelta(hours=90))
    budget = {
        "generated_at": _iso(now),
        "pools": {
            "agy:gemini": {
                "route": {"agent": "agy", "account": "a"},
                "status": "cool",
                "target_model": "rolling",
                "used_pct": 30.0,
                "weekly_resets_at": later,
                "pace_deficit_pct_per_hour": 0.163,
                "reserved_for_reviews": False,
            },
            "agy:gemini:b": {
                "route": {"agent": "agy", "account": "b"},
                "status": "cool",
                "target_model": "rolling",
                "used_pct": 10.0,
                "weekly_resets_at": soon,
                "pace_deficit_pct_per_hour": 5.405,
                "reserved_for_reviews": True,
            },
        },
    }
    monkeypatch.setattr(agy_accounts, "agy_accounts_configured", lambda: True)
    monkeypatch.setattr(admission, "default_account", lambda _agent: ("a", "builtin"))
    monkeypatch.setattr(admission, "account_refusal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pool_selector, "shared_budget", lambda: budget)

    ordinary_args = argparse.Namespace(
        agy_account=None, claude_account=None, codex_account=None,
        account_reason=None, model="gemini-4-neon-high", mode="workspace-write",
        pr=None, review_profile=None, require_review_verdict=False, advisory_role=None,
    )
    ordinary = cli.choose_account(ordinary_args, "agy")
    assert ordinary is not None and ordinary["chosen"] == "a"
    assert ordinary_args.agy_account == "a"

    review_args = argparse.Namespace(
        agy_account=None, claude_account=None, codex_account=None,
        account_reason=None, model="gemini-4-neon-high", mode="read-only",
        pr=3590, review_profile="infra", require_review_verdict=True, advisory_role=None,
    )
    review = cli.choose_account(review_args, "agy")
    assert review is not None and review["chosen"] == "b"
    assert review_args.agy_account == "b"


def _claude_a_dec25(*, burn: float | None, **fields: Any) -> dict[str, Any]:
    """Claude a on the evening of 25 December: 31 % used 22 hours after an early reset, so its even line is at 27 %."""
    return {
        "route": {"agent": "claude", "account": "a"}, "status": "cool", "stale": False, "target_model": "fixed_anchor",
        "used_pct": 31.0, "used_pct_exact": 31.0, "unspent_headroom": {"status": "ok", "burn_pct_per_hour": burn}, "pace_deficit_pct_per_hour": 0.5,
        "window_started_at": "2026-12-24T21:48:00Z", "weekly_resets_at": "2026-12-28T07:00:00Z",
        "meter_read_at": "2026-12-25T20:00:00Z", **fields,
    }


def test_an_account_that_would_expire_is_not_held_by_its_even_line() -> None:
    """Defect class (#3584): the dispatcher holds every start for an account ahead of its line although a large share
    would expire: on 25 December Claude a waited until 22:09 UTC while 29 % would have been lost at the reset."""
    from lu_machinery.orchestration import dispatch_admission

    now = datetime(2026, 12, 25, 20, 0, tzinfo=UTC)

    def held(row: dict[str, Any]) -> tuple[str | None, bool, str | None]:
        """What admission, the verdict that pages show, and the account choice each say about the line."""
        budget = state_router._public_routing_budget({"generated_at": _iso(now), "pools": {"claude:a": row}})
        verdict = pool_pace.pool_verdicts(budget["pools"], now)["claude:a"]
        chosen = pool_pace.choose("claude", "a", budget, lambda _label: None, now=now)["candidates"]["a"]
        assert verdict["line_starts_at"] == chosen["starts_at"]
        return (dispatch_admission._meter_line("claude:a", budget, now)["starts_at"], verdict["held_by_line"],
                chosen["starts_at"])

    slow = _claude_a_dec25(burn=40.0 / 59.0)  # 69 % is left for 59 hours
    assert pool_pace.account_verdict(slow, now)["projected_expire_pct"] == 29.0
    assert held(slow) == (None, False, None)
    # The line still holds an account that uses its share, and one whose recent use nobody measured or read lately.
    until = "2026-12-25T22:09:36Z"
    assert held(_claude_a_dec25(burn=69.0 / 59.0)) == (until, True, until)
    assert held(_claude_a_dec25(burn=None)) == (until, True, until)
    old = _claude_a_dec25(burn=40.0 / 59.0, meter_read_at="2026-12-25T19:00:00Z")
    assert pool_pace.line(old, now)["starts_at"] == until
    # 30 hours before its reset an account runs at full speed if another of its kind can take over, and only then.
    starts = {}
    for fallback in (False, True):
        row = _claude_a_dec25(burn=None, weekly_resets_at="2026-12-27T02:00:00Z", used_pct=60.0, used_pct_exact=60.0,
                              has_fallback=fallback)
        served = state_router._public_routing_budget({"generated_at": _iso(now), "pools": {"claude:a": row}})
        starts[fallback] = dispatch_admission._meter_line("claude:a", served, now)["starts_at"]
    assert starts == {False: "2026-12-26T02:00:00Z", True: None}


def _row(agent: str, acct: str, used: float, burn: float | None, hours: float, *, elapsed_h: float | None = None, **extra: Any) -> dict[str, Any]:
    reset = _DEC27 + timedelta(hours=hours)
    start = (_DEC27 - timedelta(hours=elapsed_h)) if elapsed_h is not None else (reset - timedelta(hours=168.0))
    req = (100.0 - used) / hours
    return {
        "route": {"agent": agent, "account": acct}, "status": "cool", "target_model": "rolling",
        "used_pct": used, "window_started_at": _iso(start), "weekly_resets_at": _iso(reset),
        "required_burn_pct_per_hour": req, "burn_pct_per_hour": burn, "burn_3h_pct_per_hour": burn,
        "pace_deficit_pct_per_hour": None if burn is None else req - burn, **extra,
    }


@pytest.mark.parametrize(("agent", "default", "pools", "for_review", "expected"), [
    pytest.param("claude", "a", {"claude:a": _row("claude", "a", 78, 1.25, 21.6), "claude:b": _row("claude", "b", 67, 0.42, 36.6)},
                 False, ("b", "pace", "sibling_too_fast"), id="dec27-claude-too-fast-vs-too-slow"),
    pytest.param("codex", "sub", {"codex:a": _row("codex", "sub", 52, 6.60, 157.25), "codex:b": _row("codex", "b-sub", 49, 5.66, 157.25 + 21 / 3600)},
                 False, ("b-sub", "pace", "largest_deficit"), id="dec27-codex-21s-apart-both-too-fast"),
    pytest.param("claude", "a", {"claude:a": _row("claude", "a", 85, 2.50, 15.0), "claude:b": _row("claude", "b", 60, 2.15, 21.0)},
                 False, ("b", "pace", "largest_deficit"), id="both-too-fast-6h-apart-least-overspent"),
    pytest.param("claude", "a", {"claude:a": _row("claude", "a", 40, 0.50, 100.0), "claude:b": _row("claude", "b", 20, 0.20, 100.5)},
                 False, ("b", "pace", "largest_deficit"), id="resets-30m-apart-equal-deadline"),
    pytest.param("agy", "a", {"agy:gemini": _row("agy", "a", 55, 0.37, 120.0), "agy:gemini:b": _row("agy", "b", 35, 1.50, 90.0)},
                 True, ("a", "pace", "sibling_too_fast"), id="review-ignores-even-line-relieves-too-fast"),
    pytest.param("agy", "a", {"agy:gemini": _row("agy", "a", 55, 0.37, 120.0), "agy:gemini:b": _row("agy", "b", 35, 1.50, 90.0)},
                 False, ("b", "pace", "default_ahead_of_line"), id="ordinary-respects-even-line"),
    pytest.param("agy", "a", {"agy:gemini": _row("agy", "a", 30, 0.50, 120.0), "agy:gemini:b": _row("agy", "b", 20, 0.50, 80.0, reserved_for_reviews=True)},
                 True, ("b", "pace", "earliest_reset"), id="review-uses-reserved-account"),
    pytest.param("agy", "a", {"agy:gemini": _row("agy", "a", 30, 0.50, 120.0), "agy:gemini:b": _row("agy", "b", 20, 0.50, 80.0, reserved_for_reviews=True)},
                 False, ("a", "pace", "sibling_kept_for_reviews"), id="ordinary-skips-reserved-account"),
    pytest.param("claude", "a", {"claude:a": _row("claude", "a", 75, 0.50, 40.0, outside_points=30.0, outside_until=_iso(_DEC27 + timedelta(hours=8))), "claude:b": _row("claude", "b", 40, 0.50, 60.0)},
                 False, ("b", "pace", "default_ahead_of_line"), id="outside-project-shifts-work-to-sibling"),
    pytest.param("claude", "a", {"claude:a": _row("claude", "a", 40, 0.50, 40.0, outside_points=30.0, outside_until=_iso(_DEC27 - timedelta(minutes=1))), "claude:b": _row("claude", "b", 40, 0.50, 60.0)},
                 False, ("a", "pace", "earliest_reset"), id="outside-project-auto-expires"),
    pytest.param("codex", "sub", {"codex:a": _row("codex", "sub", 40, 5.0, 157.0, elapsed_h=10.0, announced_reset_at=_iso(_DEC27 + timedelta(hours=12)), announced_target_pct=95.0), "codex:b": _row("codex", "b-sub", 5, 0.58, 157.0, elapsed_h=10.0)},
                 False, ("sub", "pace", "earliest_reset"), id="announced-earlier-reset-wins-deadline"),
    pytest.param("claude", "a", {"claude:a": _row("claude", "a", 40, None, 80.0), "claude:b": _row("claude", "b", 40, 0.5, 90.0)},
                 False, ("a", "default", "pace_unknown:a"), id="missing-reading-fails-closed-to-default"),
])
def test_account_choice_recorded_scenarios_table(
    agent: str, default: str, pools: dict[str, dict[str, Any]], for_review: bool, expected: tuple[str, str, str],
) -> None:
    """Defect class (#3584): account choice regresses on recorded multi-account scenarios."""
    budget = {
        "generated_at": _iso(_DEC27), "pools": pools,
        "credit_pools": {f"{agent}:a:api_credit": {"route": {"agent": agent, "account": "api"}, "use": "dispatch", "status": "cool", "pace_deficit_pct_per_hour": 5.0}},
    }
    choice = pool_pace.choose(agent, default, budget, lambda lbl: "api_key_label" if lbl == "api" else None,
                              now=_DEC27, for_review=for_review)
    assert (choice["chosen"], choice["source"], choice["reason"]) == expected
    assert choice["chosen"] != "api"


def test_local_overrides_flow_through_served_budget_to_admission_verdicts_and_choice(tmp_path, monkeypatch) -> None:
    """Defect class (#3584): overrides only reach choose() while Monitor verdicts and admission hold work."""
    from lu_machinery.orchestration import dispatch_admission

    now = datetime(2026, 12, 27, 9, 17, tzinfo=UTC)
    ann, weekly_reset = now + timedelta(hours=12, minutes=43), now + timedelta(hours=157)
    cfg, override_file = subscriptions.read_pace_config(), tmp_path / "account_pace_overrides.json"
    monkeypatch.setenv(pool_pace.LOCAL_OVERRIDES_ENV, str(override_file))

    def served(at: datetime) -> tuple[str | None, bool, dict[str, Any]]:
        acct = subscriptions._monitor_account({"freshness": "fresh", "fetched_at": _iso(at),
            "windows": {"weekly": {"used_pct": 40.0, "resets_at": _iso(weekly_reset), "window_minutes": 10080}}}, at, provider="codex")
        snap = {"generated_at": _iso(at), "stale_after_s": subscriptions.STALE_AFTER_S,
                "providers": [{"provider": "codex", "label": "Codex", "accounts": [{"account": "Codex b", **acct}]}]}
        st = subscriptions.pool_statuses(snap, plans={}, now=at, config=cfg)
        pv = state_router._pool_view({"subscriptions": snap, "pools": st}, {}, now=at)
        pub = state_router._public_routing_budget({"generated_at": _iso(at), "pools": pv})
        return dispatch_admission._meter_line("codex:b", pub, at)["starts_at"], pv["codex:b"]["held_by_line"], pub["pools"]["codex:b"]

    assert served(now)[0] is not None  # without file: 40% at 11h into 168h week is held
    override_file.write_text(
        f'{{"codex:b": {{"announced_reset_at": "{_iso(ann)}", "announced_target_pct": 95.0, '
        f'"outside_points": 20.0, "outside_used_at_start": 25.0, "outside_until": "{_iso(now + timedelta(hours=4))}"}}}}',
        encoding="utf-8",
    )
    starts, held, row = served(now)
    assert starts is None and held is False and row["announced_reset_at"] == _iso(ann)
    # 15 of 20 outside points already spent (40 - 25) -> only 5 remain reserved on the served row.
    assert row["outside_points"] == pytest.approx(5.0)
    assert pool_pace._active_outside_points(row, weekly_reset, now, raw_used=40.0) == pytest.approx(5.0)
    # After the announced reset time, the override expires and admission holds again.
    after_starts, after_held, after_row = served(ann + timedelta(minutes=1))
    assert after_starts is not None and after_held is True and "announced_reset_at" not in after_row
    override_file.write_text("{corrupt", encoding="utf-8")
    assert pool_pace.load_local_overrides(override_file) == {}


def test_override_faults_and_edge_cases_fail_closed(tmp_path, monkeypatch) -> None:
    """Defect classes (rev-3852-r1): scalar overflow, naive window_resets_at fail-open, 99% partial-outside
    false used_up, fully reserved sibling false fallback, and watch/choose ranking divergence."""
    now = datetime(2026, 12, 27, 9, 17, tzinfo=UTC)
    reset_a, reset_b = now + timedelta(hours=30), now + timedelta(hours=60)
    cfg, ov = subscriptions.read_pace_config(), tmp_path / "ov.json"
    monkeypatch.setenv(pool_pace.LOCAL_OVERRIDES_ENV, str(ov))
    a_acct = subscriptions._monitor_account({"freshness": "fresh", "fetched_at": _iso(now),
        "windows": {"weekly": {"used_pct": 85.0, "resets_at": _iso(reset_a), "window_minutes": 10080}}}, now, provider="claude")
    b_acct = subscriptions._monitor_account({"freshness": "fresh", "fetched_at": _iso(now),
        "windows": {"weekly": {"used_pct": 40.0, "resets_at": _iso(reset_b), "window_minutes": 10080}}}, now, provider="claude")
    snap = {"generated_at": _iso(now), "stale_after_s": subscriptions.STALE_AFTER_S,
            "providers": [{"provider": "claude", "label": "Claude", "accounts": [
                {"account": "Claude a", **a_acct}, {"account": "Claude b", **b_acct}]}]}

    # 1. Overflowing scalars, overflowing timezone conversion, tiny target_pct, and naive window_resets_at must never crash or apply.
    ov.write_text(
        f'{{"claude:a": {{"outside_points": {"1" + "0" * 310}, "outside_until": "{_iso(now + timedelta(hours=4))}", '
        f'"announced_reset_at": "9999-12-31T23:59:59-01:00"}}, '
        f'"claude:b": {{"outside_points": 20.0, "outside_until": "{_iso(now + timedelta(hours=4))}", "window_resets_at": "2026-12-29T21:17:00"}}}}',
        encoding="utf-8",
    )
    st = subscriptions.pool_statuses(snap, plans={}, now=now, config=cfg)
    assert "outside_points" not in st["claude:a"] and "announced_reset_at" not in st["claude:a"]
    assert "outside_points" not in st["claude:b"]  # naive window_resets_at fails closed
    # Tiny announced_target_pct bounds ramp ratio instead of raising OverflowError in _even_line.
    ov.write_text(f'{{"claude:a": {{"announced_reset_at": "{_iso(now + timedelta(hours=10))}", "announced_target_pct": 1e-8}}}}', encoding="utf-8")
    assert subscriptions.pool_statuses(snap, plans={}, now=now, config=cfg)["claude:a"]["held_by_line"] is True

    # 2. Fully reserved sibling (60 left, 60 reserved) must NOT grant 36h full-speed fallback to claude:a at T-30h.
    ov.write_text(f'{{"claude:b": {{"outside_points": 60.0, "outside_until": "{_iso(now + timedelta(hours=8))}"}}}}', encoding="utf-8")
    st_res = subscriptions.pool_statuses(snap, plans={}, now=now, config=cfg)
    assert st_res["claude:a"]["has_fallback"] is False and st_res["claude:a"]["full_speed"] is False

    # 3. Partial outside reservation at 99% used with ok burn must report too_fast, never used_up.
    row99 = _row("claude", "a", 99.0, 0.1, 10.0, outside_points=0.5, outside_until=_iso(now + timedelta(hours=6)))
    assert pool_pace.account_verdict(row99, _DEC27)["verdict"] == "too_fast"

    # 4. Announced-reset opening time above target_pct stays identical before and after ramp_end.
    ann_reset = now + timedelta(hours=10)
    r98 = _row("claude", "a", 98.0, 0.0, 60.0, announced_reset_at=_iso(ann_reset), announced_target_pct=95.0)
    assert pool_pace.line(r98, now)["starts_at"] == pool_pace.line(r98, ann_reset - timedelta(hours=2))["starts_at"] == "2026-12-27T18:10:20Z"

    # 5. account_watch.tick(dry_run=True) and pool_pace.choose() agree on served budgets with active overrides.
    from lu_machinery.fleet import account_watch as aw

    brief = tmp_path / "standby.md"
    brief.write_text("# Standby\n", encoding="utf-8")
    digest = aw.sha256_file(brief)
    monkeypatch.setattr(aw, "_default_dispatch", lambda _cmd: (0, f'{{"worklist_brief_sha256": "{digest}"}}'))
    for case, h_a, h_b, ov_json, want in (
        ("outside", 18, 20, f'{{"claude:a": {{"outside_points": 56.0, "outside_until": "{_iso(now + timedelta(hours=8))}"}}}}', "b"),
        ("announced", 30, 40, f'{{"claude:b": {{"announced_reset_at": "{_iso(now + timedelta(hours=12))}"}}}}', "a"),
    ):
        ov.write_text(ov_json, encoding="utf-8")
        ra = subscriptions._monitor_account({"freshness": "fresh", "fetched_at": _iso(now),
            "windows": {"weekly": {"used_pct": 40.0, "resets_at": _iso(now + timedelta(hours=h_a)), "window_minutes": 10080}}}, now, provider="claude")
        rb = subscriptions._monitor_account({"freshness": "fresh", "fetched_at": _iso(now),
            "windows": {"weekly": {"used_pct": 40.0, "resets_at": _iso(now + timedelta(hours=h_b)), "window_minutes": 10080}}}, now, provider="claude")
        sn = {"generated_at": _iso(now), "stale_after_s": subscriptions.STALE_AFTER_S,
              "providers": [{"provider": "claude", "label": "Claude", "accounts": [{"account": "Claude a", **ra}, {"account": "Claude b", **rb}]}]}
        rds = subscriptions.PaceReadings(lambda p, r1=now + timedelta(hours=h_a), r2=now + timedelta(hours=h_b): [
            (39.0, r1 if p == "claude:a" else r2, now - timedelta(hours=2)), (40.0, r1 if p == "claude:a" else r2, now)])
        st_c = subscriptions.pool_statuses(sn, plans={}, now=now, config=cfg, readings=rds)
        pub = state_router._public_routing_budget({"generated_at": _iso(now), "pools": state_router._pool_view({"subscriptions": sn, "pools": st_c}, {}, now=now)})
        assert pool_pace.choose("claude", "a", pub, lambda _: None, now=now)["chosen"] == want, case
        sd = tmp_path / f"aw-{case}"
        aw.enqueue_item(sd, {"item_id": f"it-{case}", "repo": "machinery", "agent": "claude", "model": "claude-opus-5-6",
            "mode": "read-only", "brief_path": str(brief), "brief_sha256": digest, "max_duration_s": 600,
            "owner_coordinator": "claude-infra", "issue_ref": "agentic-machinery/machinery#3584", "track": "machinery",
            "job_kind": "advice", "expires_at": _iso(now + timedelta(hours=50)), "owned_paths": []}, now=now)
        rep = aw.tick(budget=pub, config=cfg, history_path=tmp_path / "none.jsonl", state_dir=sd, now=now, dry_run=True, notify_fn=lambda *_: True)
        assert rep["pools"][f"claude:{want}"]["action"] == "would_dispatch", (case, rep["pools"])
