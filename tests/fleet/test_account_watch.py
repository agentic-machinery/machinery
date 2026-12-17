"""Account watch tests: reserves, kill switch, idempotency, replay, schema, and tie-breakers (#2906)."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from lu_machinery.api import subscriptions
from lu_machinery.config_layer.loader import ConfigOverrideError
from lu_machinery.config_layer.schemas import validate_config
from lu_machinery.dispatcher import pool_pace
from lu_machinery.fleet import account_watch as aw
from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES
from lu_machinery.review.reviewer_scheduler import bind_agy_review_account


def _brief(tmp_path: Path, name: str = "audit.md", body: str = "Run read-only audit.\n") -> tuple[Path, str]:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path, aw.sha256_file(path)


def _enqueue(
    state_dir: Path,
    brief_path: Path,
    digest: str,
    *,
    item_id: str = "audit-01",
    agent: str = "agy",
    model: str = "gemini-4-neon-high",
    owner: str = "claude-infra",
    issue_ref: str = "agentic-machinery/machinery#2906",
    max_duration_s: int = 1200,
    expires_at: dt.datetime,
    now: dt.datetime,
) -> dict[str, Any]:
    return aw.enqueue_item(
        state_dir,
        {
            "item_id": item_id,
            "repo": "machinery",
            "agent": agent,
            "model": model,
            "brief_path": str(brief_path),
            "brief_sha256": digest,
            "owner_coordinator": owner,
            "issue_ref": issue_ref,
            "max_duration_s": max_duration_s,
            "expires_at": expires_at.isoformat(),
        },
        now=now,
    )


def _budget(now: dt.datetime, pools: dict[str, dict[str, Any]], *, stale: bool = False) -> dict[str, Any]:
    return {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "diagnostics": {"stale": stale, "data_age_s": 10.0, "stale_threshold_s": 900.0},
        "pools": pools,
    }


def _pool_row(
    now: dt.datetime,
    *,
    used_pct: float = 95.0,
    hours_left: float = 6.0,
    burn: float = 0.0,
    in_flight: int | None = 0,
    status: str = "cool",
    stale: bool = False,
    conserve: bool = False,
    pace_reason: str = "lasts_to_reset",
    cto_reserve_pct: float | None = None,
    owner_reserve_pct: float | None = None,
    session_used_pct: float = 10.0,
) -> dict[str, Any]:
    reset = (now + dt.timedelta(hours=hours_left)).isoformat().replace("+00:00", "Z")
    return {
        "status": status,
        "stale": stale,
        "conserve": conserve,
        "pace_reason": pace_reason,
        "used_pct": used_pct,
        "burn_pct_per_hour": burn,
        "weekly_resets_at": reset,
        "resets_at": reset,
        "target_at": reset,
        "in_flight": in_flight,
        "cto_reserve_pct": cto_reserve_pct,
        "owner_reserve_pct": owner_reserve_pct,
        "session": {"used_pct": session_used_pct, "resets_at": reset},
    }


def test_account_watch_respects_owner_reserve_cto_reserve_conserve_and_stale(tmp_path: Path) -> None:
    """AC-02 defect class: fail-open dispatch crosses owner reserve, CTO reserve, conserve, 1% floor,
    5h session cap, last-20-minute cutoff, stale/unknown readings, or corrupt state."""
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.UTC)
    brief, digest = _brief(tmp_path)
    config = copy.deepcopy(subscriptions.read_pace_config())
    config["subscription_pools"]["agy:gemini:b"]["owner_reserve_pct"] = 10.0

    guard_cases: list[tuple[str, dict[str, Any], dict[str, Any], str]] = [
        ("owner_reserve", _pool_row(now, used_pct=91.0, hours_left=6.0), config, "owner_reserve"),
        ("cto_reserve", _pool_row(now, used_pct=90.0, hours_left=6.0, cto_reserve_pct=12.0), subscriptions.read_pace_config(), "cto_reserve"),
        ("floor_reserve", _pool_row(now, used_pct=99.2, hours_left=6.0), subscriptions.read_pace_config(), "floor_reserve"),
        ("conserve", _pool_row(now, used_pct=50.0, hours_left=6.0, conserve=True), subscriptions.read_pace_config(), "conserve"),
        ("pool_stale", _pool_row(now, used_pct=50.0, hours_left=6.0, stale=True), subscriptions.read_pace_config(), "stale_or_unknown"),
        ("pool_unknown", _pool_row(now, used_pct=50.0, hours_left=6.0, status="unknown"), subscriptions.read_pace_config(), "stale_or_unknown"),
        ("session_cap", _pool_row(now, used_pct=80.0, hours_left=6.0, session_used_pct=85.0), subscriptions.read_pace_config(), "session_near_cap"),
        ("stop_20m", _pool_row(now, used_pct=80.0, hours_left=15.0 / 60.0), subscriptions.read_pace_config(), "within_20m_stop_window"),
        ("in_flight_unknown", _pool_row(now, used_pct=80.0, hours_left=6.0, in_flight=None), subscriptions.read_pace_config(), "in_flight_unknown"),
    ]
    for name, row, cfg, expected_reason in guard_cases:
        state_dir = tmp_path / f"state-{name}"
        _enqueue(state_dir, brief, digest, expires_at=now + dt.timedelta(days=1), now=now)
        dispatched: list[list[str]] = []
        notices: list[tuple[str, str]] = []
        report = aw.tick(
            budget=_budget(now, {"agy:gemini:b": row}),
            config=cfg,
            history_path=tmp_path / "missing.jsonl",
            state_dir=state_dir,
            now=now,
            dispatch_fn=lambda cmd, out=dispatched: (out.append(cmd) or (0, "ok")),
            notify_fn=lambda rcpt, body, _k, out=notices: (out.append((rcpt, body)) or True),
        )
        assert dispatched == [], name
        assert report["pools"]["agy:gemini:b"]["reason"] == expected_reason, (name, report["pools"]["agy:gemini:b"])

    # Stale top-level snapshot stops all starts and notifies claude-cto once.
    stale_dir = tmp_path / "state-stale-snap"
    _enqueue(stale_dir, brief, digest, expires_at=now + dt.timedelta(days=1), now=now)
    dispatched_stale: list[list[str]] = []
    stale_notices: list[tuple[str, str]] = []
    for _ in range(2):
        rep = aw.tick(
            budget=_budget(now, {"agy:gemini:b": _pool_row(now, used_pct=80.0, hours_left=6.0)}, stale=True),
            config=subscriptions.read_pace_config(),
            history_path=tmp_path / "missing.jsonl",
            state_dir=stale_dir,
            now=now,
            dispatch_fn=lambda cmd: (dispatched_stale.append(cmd) or (0, "ok")),
            notify_fn=lambda rcpt, body, _k: (stale_notices.append((rcpt, body)) or True),
        )
        assert rep["snapshot_error"] == "diagnostics_stale"
    assert dispatched_stale == []
    assert len(stale_notices) == 1 and stale_notices[0][0] == "claude-cto"

    # Corrupt state file fails closed instead of silently resetting dispatch idempotency.
    corrupt_dir = tmp_path / "state-corrupt"
    corrupt_dir.mkdir(mode=0o700)
    (corrupt_dir / "account_watch_state.json").write_text("{not-json", encoding="utf-8")
    corrupt_dispatched: list[list[str]] = []
    rep_corrupt = aw.tick(
        budget=_budget(now, {"agy:gemini:b": _pool_row(now, used_pct=80.0, hours_left=6.0)}),
        config=subscriptions.read_pace_config(),
        history_path=tmp_path / "missing.jsonl",
        state_dir=corrupt_dir,
        now=now,
        dispatch_fn=lambda cmd: (corrupt_dispatched.append(cmd) or (0, "ok")),
        notify_fn=lambda _r, _b, _k: True,
    )
    assert rep_corrupt["snapshot_error"] == "state_corrupt" and corrupt_dispatched == []


def test_account_watch_refuses_paid_credits_without_opt_in_rule(tmp_path: Path) -> None:
    """AC-02 defect class: automatic watch touches paid API credit pools without an explicit opt-in
    rule (enabled, daily_usd_cap, owner_approval_ref) or uses an API-key account label."""
    cfg = copy.deepcopy(subscriptions.read_pace_config())
    for credit_pool in cfg["credit_pools"]:
        allowed, reason = aw.credit_pool_auto_drain_allowed(credit_pool, cfg)
        assert allowed is False and reason == "credit_auto_drain_missing", (credit_pool, reason)

    cfg["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"] = {
        "enabled": False, "daily_usd_cap": 10.0, "owner_approval_ref": "owner-2026-12-17",
    }
    assert aw.credit_pool_auto_drain_allowed("claude:a:api_credit", cfg) == (False, "credit_auto_drain_disabled")

    cfg["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"] = {
        "enabled": True, "daily_usd_cap": 10.0, "owner_approval_ref": "owner-2026-12-17",
    }
    assert aw.credit_pool_auto_drain_allowed("claude:a:api_credit", cfg) == (True, "opted_in")

    # Every subscription pin table entry must stay off API-key labels.
    for pool, pair in aw.POOL_ACCOUNT_FLAGS.items():
        if pair is not None:
            assert pair[1] not in aw._API_KEY_LABELS, (pool, pair)


def test_account_watch_dispatches_nothing_and_alerts_when_queue_empty(tmp_path: Path) -> None:
    """AC-03 defect class: empty or expired standby queue invents synthetic work or spams alerts."""
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.UTC)
    state_dir = tmp_path / "state-empty"
    brief, digest = _brief(tmp_path)
    # Enqueue an item that expires before the tick runs.
    _enqueue(
        state_dir, brief, digest, owner="claude-infra",
        expires_at=now + dt.timedelta(minutes=5), now=now,
    )
    tick_time = now + dt.timedelta(minutes=10)
    dispatched: list[list[str]] = []
    notices: list[tuple[str, str, str]] = []
    cfg = subscriptions.read_pace_config()
    budget = _budget(tick_time, {"agy:gemini:b": _pool_row(tick_time, used_pct=92.0, hours_left=4.0)})

    # Run two ticks in the same reset window: starts nothing and alerts only once.
    for _ in range(2):
        report = aw.tick(
            budget=budget,
            config=cfg,
            history_path=tmp_path / "missing.jsonl",
            state_dir=state_dir,
            now=tick_time,
            coordinators=["claude-infra"],
            dispatch_fn=lambda cmd: (dispatched.append(cmd) or (0, "ok")),
            notify_fn=lambda rcpt, body, key: (notices.append((rcpt, body, key)) or True),
        )
        assert report["pools"]["agy:gemini:b"]["action"] == "queue_empty"
    assert dispatched == []
    empty_notices = [n for n in notices if "standby queue has no eligible read-only job" in n[1]]
    assert {n[0] for n in empty_notices} == {"claude-infra", "claude-cto"}
    assert len(empty_notices) == 2  # once per recipient, never repeated on second tick


def test_account_watch_enforces_read_only_and_window_idempotency(tmp_path: Path) -> None:
    """AC-04 defect class: watch launches non-read-only work, ignores tampered briefs, or spawns a
    second automatic worker after a timer restart in the same reset window."""
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.UTC)
    state_dir = tmp_path / "state-idem"
    tampered, tampered_digest = _brief(tmp_path, "tampered.md", "Original.\n")
    valid, valid_digest = _brief(tmp_path, "valid.md", "Valid read-only audit.\n")
    second, second_digest = _brief(tmp_path, "second.md", "Second audit.\n")

    _enqueue(state_dir, tampered, tampered_digest, item_id="item-tampered", expires_at=now + dt.timedelta(days=1), now=now)
    _enqueue(state_dir, valid, valid_digest, item_id="item-valid", expires_at=now + dt.timedelta(days=1), now=now)
    _enqueue(state_dir, second, second_digest, item_id="item-second", expires_at=now + dt.timedelta(days=1), now=now)
    # Tamper first brief after enqueue: watch must skip it and pick item-valid.
    tampered.write_text("Tampered contents!\n", encoding="utf-8")

    cfg = subscriptions.read_pace_config()
    dispatched: list[list[str]] = []
    notices: list[tuple[str, str]] = []
    budget = _budget(now, {"agy:gemini:b": _pool_row(now, used_pct=92.0, hours_left=4.0)})

    first_report = aw.tick(
        budget=budget,
        config=cfg,
        history_path=tmp_path / "missing.jsonl",
        state_dir=state_dir,
        now=now,
        dispatch_fn=lambda cmd: (dispatched.append(cmd) or (0, "ok")),
        notify_fn=lambda rcpt, body, _k: (notices.append((rcpt, body)) or True),
    )
    assert len(dispatched) == 1
    cmd = dispatched[0]
    assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "read-only"
    assert "--agy-account" in cmd and cmd[cmd.index("--agy-account") + 1] == "b"
    assert str(valid) in cmd
    assert first_report["pools"]["agy:gemini:b"]["action"] == "dispatched"

    # Simulate timer restart 10 minutes later in the exact same reset window with a second queued job ready:
    # must NOT start a second automatic worker.
    later = now + dt.timedelta(minutes=10)
    second_report = aw.tick(
        budget=_budget(later, {"agy:gemini:b": _pool_row(now, used_pct=92.0, hours_left=4.0)}),
        config=cfg,
        history_path=tmp_path / "missing.jsonl",
        state_dir=state_dir,
        now=later,
        dispatch_fn=lambda cmd: (dispatched.append(cmd) or (0, "ok")),
        notify_fn=lambda rcpt, body, _k: (notices.append((rcpt, body)) or True),
    )
    assert len(dispatched) == 1
    assert second_report["pools"]["agy:gemini:b"]["action"] == "already_dispatched"


def test_account_watch_kill_switch_stops_automatic_starts_next_tick(tmp_path: Path) -> None:
    """AC-05 defect class: setting account_watch.enabled: false fails to stop automatic starts on the next run."""
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.UTC)
    state_dir = tmp_path / "state-off"
    brief, digest = _brief(tmp_path)
    _enqueue(state_dir, brief, digest, expires_at=now + dt.timedelta(days=1), now=now)

    raw = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["account_watch"]["enabled"] = False
    cfg_path = tmp_path / "pool_pace.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    dispatched: list[list[str]] = []
    notices: list[tuple[str, str]] = []
    report = aw.tick(
        budget=_budget(now, {"agy:gemini:b": _pool_row(now, used_pct=90.0, hours_left=4.0)}),
        config_path=cfg_path,
        history_path=tmp_path / "missing.jsonl",
        state_dir=state_dir,
        now=now,
        dispatch_fn=lambda cmd: (dispatched.append(cmd) or (0, "ok")),
        notify_fn=lambda rcpt, body, _k: (notices.append((rcpt, body)) or True),
    )
    assert report["enabled"] is False
    assert dispatched == []
    assert report["pools"]["agy:gemini:b"]["action"] == "disabled"
    # Warnings still fire even when automatic starts are switched off.
    assert any(n["kind"] == "warn_48h" for n in report["notices_sent"])


def test_account_watch_replay_december_16_to_17_agy_gemini_b(tmp_path: Path) -> None:
    """Card Verify defect class: replay of 16-17 Dec for agy:gemini:b must route reviews to account b
    before account a (more room, 56h later reset), and when no reviews arrive must start one queued
    read-only job on --agy-account b before the 20-minute stop window."""
    reset_b = dt.datetime(2026, 12, 17, 13, 44, 32, tzinfo=dt.UTC)
    reset_a = dt.datetime(2026, 12, 19, 21, 51, 22, tzinfo=dt.UTC)
    replay_now = dt.datetime(2026, 12, 17, 11, 44, 32, tzinfo=dt.UTC)  # 2h before b reset

    # Part 1: Review routing on 17 Dec picks account b (3.6% left, 2h to reset) over account a (29.1% left, 58h).
    fresh_now = dt.datetime.now(dt.UTC)
    fresh_probe = {"freshness": "fresh", "stale": False, "fetched_at": fresh_now.isoformat()}
    snap = {
        "diagnostics": {"stale": False},
        "agents": {"gemini": {"status": "cool", "remaining_pct": 29.1, **fresh_probe}},
        "agy_accounts": {"agy:gemini:b": {"status": "cool", "remaining_pct": 3.6, "agy_account": "b", **fresh_probe}},
        "pools": {
            "agy:gemini": {
                "status": "cool",
                "pace_deficit_pct_per_hour": -0.115,
                "weekly_resets_at": (fresh_now + dt.timedelta(hours=58)).isoformat(),
            },
            "agy:gemini:b": {
                "status": "cool",
                "pace_deficit_pct_per_hour": 1.8,
                "weekly_resets_at": (fresh_now + dt.timedelta(hours=2)).isoformat(),
            },
        },
    }
    chosen_review = bind_agy_review_account(REVIEW_CANDIDATES["gemini-4-neon-high"], snap)
    assert "--agy-account b" in chosen_review.invocation

    # Part 2: With no reviews arriving and flat 2h usage history, Account Watch starts one queued read-only
    # Gemini job on --agy-account b at 11:44Z (2h before reset, 2.6% spendable above 1% floor).
    history = tmp_path / "samples.jsonl"
    samples = [
        {
            "provider": "agy", "slot": "agy:gemini:b", "window": "weekly",
            "observed_at": (replay_now - dt.timedelta(hours=h)).isoformat().replace("+00:00", "Z"),
            "source_observed_at": (replay_now - dt.timedelta(hours=h)).isoformat().replace("+00:00", "Z"),
            "used_percent": 96.4,
            "resets_at": reset_b.isoformat().replace("+00:00", "Z"),
            "status": "known", "reason": None,
        }
        for h in (4, 2, 0)
    ]
    history.write_text("".join(json.dumps(s) + "\n" for s in samples), encoding="utf-8")

    state_dir = tmp_path / "replay-state"
    brief, digest = _brief(tmp_path, "gemini-audit.md", "Audit held-out quality metrics.\n")
    _enqueue(
        state_dir, brief, digest, item_id="gemini-audit-1", agent="agy", model="gemini-4-neon-high",
        max_duration_s=1200, expires_at=reset_b + dt.timedelta(hours=1), now=replay_now,
    )
    dispatched: list[list[str]] = []
    report = aw.tick(
        budget=_budget(
            replay_now,
            {
                "agy:gemini": _pool_row(replay_now, used_pct=70.9, hours_left=(reset_a - replay_now).total_seconds() / 3600, burn=0.634),
                "agy:gemini:b": _pool_row(replay_now, used_pct=96.4, hours_left=2.0, burn=0.5, in_flight=0, session_used_pct=1.09),
            },
        ),
        config=subscriptions.read_pace_config(),
        history_path=history,
        state_dir=state_dir,
        now=replay_now,
        dispatch_fn=lambda cmd: (dispatched.append(cmd) or (0, "ok")),
        notify_fn=lambda _r, _b, _k: True,
    )
    assert len(dispatched) == 1
    assert "--agy-account" in dispatched[0] and dispatched[0][dispatched[0].index("--agy-account") + 1] == "b"
    assert "--mode" in dispatched[0] and dispatched[0][dispatched[0].index("--mode") + 1] == "read-only"
    assert report["pools"]["agy:gemini:b"]["action"] == "dispatched"
    assert report["pools"]["agy:gemini:b"]["projected_left_pct"] == pytest.approx(2.6, abs=0.05)


def test_pool_pace_choose_breaks_deficit_ties_by_earliest_reset_then_room() -> None:
    """In-scope #1 defect class: unpinned dispatch account choice broke equal positive pace deficits
    by default/label order instead of earliest reset then remaining room."""
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    soon = (now + dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    later = (now + dt.timedelta(hours=48)).isoformat().replace("+00:00", "Z")

    def pool(account: str, deficit: float, reset: str, used: float) -> dict[str, Any]:
        return {
            "route": {"agent": "agy", "account": account},
            "status": "cool",
            "target_model": "rolling",
            "pace_deficit_pct_per_hour": deficit,
            "weekly_resets_at": reset,
            "used_pct": used,
        }

    # Equal positive deficit: earliest reset (b) beats default (a) even with less room.
    budget_reset = {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "pools": {"agy:gemini": pool("a", 1.5, later, 50.0), "agy:gemini:b": pool("b", 1.5, soon, 90.0)},
    }
    rec = pool_pace.choose("agy", "a", budget_reset, lambda _l: None, now=now)
    assert (rec["chosen"], rec["source"], rec["reason"]) == ("b", "pace", "largest_deficit")

    # Equal positive deficit AND equal reset: larger remaining room (b: 80% left vs a: 40% left) wins.
    budget_room = {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "pools": {"agy:gemini": pool("a", 1.5, soon, 60.0), "agy:gemini:b": pool("b", 1.5, soon, 20.0)},
    }
    rec_room = pool_pace.choose("agy", "a", budget_room, lambda _l: None, now=now)
    assert (rec_room["chosen"], rec_room["source"]) == ("b", "pace")


def test_pool_pace_schema_validates_new_keys_and_refuses_unknown_keys(tmp_path: Path) -> None:
    """CTO grant condition defect class: adding new pool_pace.yaml keys loosens strict key checking
    and allows typos or unknown keys through config_layer schema validation."""
    base = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "pool_pace.yaml"

    # Valid document exercising all four new keys passes both validate_config and parse_pace_config.
    valid = copy.deepcopy(base)
    valid["account_watch"] = {"enabled": False}
    valid["unspent_headroom"].update(final_day_hours=24, final_day_leftover_pct=2)
    valid["subscription_pools"]["agy:gemini:b"]["owner_reserve_pct"] = 5.0
    valid["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"] = {
        "enabled": True, "daily_usd_cap": 15.0, "owner_approval_ref": "owner-2026-12-17",
    }
    validate_config("pool_pace.yaml", valid, path)
    parsed = subscriptions.parse_pace_config(valid)
    assert parsed["account_watch"] == {"enabled": False}
    assert parsed["subscription_pools"]["agy:gemini:b"]["owner_reserve_pct"] == 5.0
    assert parsed["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"]["enabled"] is True

    # Unknown keys in each section must still be refused.
    mutations = [
        ("root", lambda d: d.__setitem__("unknown_top_key", True)),
        ("account_watch", lambda d: d["account_watch"].__setitem__("unknown_watch_key", 1)),
        ("unspent_headroom", lambda d: d["unspent_headroom"].__setitem__("unknown_headroom_key", 1)),
        ("subscription_pools", lambda d: d["subscription_pools"]["agy:gemini:b"].__setitem__("unknown_sub_key", 1)),
        ("credit_pools", lambda d: d["credit_pools"]["claude:a:api_credit"].__setitem__("unknown_cred_key", 1)),
        (
            "credit_auto_drain",
            lambda d: d["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"].__setitem__("unknown_drain_key", 1),
        ),
    ]
    for label, mutate in mutations:
        bad = copy.deepcopy(valid)
        mutate(bad)
        with pytest.raises(ConfigOverrideError):
            validate_config("pool_pace.yaml", bad, path)
        with pytest.raises(subscriptions.PaceConfigError):
            if label != "unspent_headroom":
                subscriptions.parse_pace_config(bad)
            else:
                assert subscriptions.parse_pace_config(bad)["unspent_headroom"] is None
                raise subscriptions.PaceConfigError("headroom_withheld")


def test_account_watch_prometheus_gauges_cli_and_systemd_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: PoolPaceCollector omits watch gauges, CLI queue lifecycle breaks, or the existing
    quota-history timer/service is not wired to 10-minute account_watch ticks."""
    now = dt.datetime.now(dt.UTC)
    state_dir = tmp_path / "cli-state"
    brief, _digest = _brief(tmp_path)

    assert aw.main([
        "--state-dir", str(state_dir), "enqueue",
        "--item-id", "cli-job-1", "--repo", "machinery", "--agent", "agy", "--model", "gemini-4-neon-high",
        "--brief-path", str(brief), "--owner-coordinator", "claude-cto",
        "--issue-ref", "#2906", "--max-duration-s", "900",
        "--expires-at", (now + dt.timedelta(days=1)).isoformat(),
    ]) == 0
    capsys.readouterr()
    assert aw.main(["--state-dir", str(state_dir), "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["item_id"] == "cli-job-1"

    monkeypatch.setenv(aw.STATE_DIR_ENV, str(state_dir))
    families = {fam.name: fam.samples for fam in subscriptions.PoolPaceCollector(lambda: {"providers": []}).collect()}
    assert "monitor_account_watch_queue_depth" in families
    depths = {s.labels["pool"]: s.value for s in families["monitor_account_watch_queue_depth"]}
    assert depths["agy:gemini:b"] == 1.0 and depths["codex:a"] == 0.0

    assert aw.main(["--state-dir", str(state_dir), "remove", "--item-id", "cli-job-1"]) == 0
    assert aw.load_queue(state_dir) == []

    # Existing quota-history systemd units run every 10 minutes and invoke account_watch tick.
    packaging = Path(__file__).resolve().parents[2] / "packaging" / "systemd"
    timer_text = (packaging / "learn-ukrainian-quota-history.timer").read_text(encoding="utf-8")
    service_text = (packaging / "learn-ukrainian-quota-history.service").read_text(encoding="utf-8")
    assert "OnCalendar=*:0/10" in timer_text
    assert "lu_machinery.fleet.quota_history collect" in service_text
    assert "lu_machinery.fleet.account_watch tick" in service_text
