"""Account watch tests: reserves, kill switch, idempotency, replay, schema, and tie-breakers (#2906)."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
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

_REAL_DISPATCH = aw._default_dispatch


def _brief(tmp_path: Path, name: str = "audit.md", body: str = "Run read-only audit.\n") -> tuple[Path, str]:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path, aw.sha256_file(path)


@pytest.fixture(autouse=True)
def intake_commands(monkeypatch, tmp_path):
    """Keep the timer fixtures offline. Dispatcher admission is covered in test_dispatch_card_gate."""
    from lu_machinery.dispatcher.cli import build_parser

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    commands = []

    def preview(cmd):
        args = build_parser().parse_args(cmd[4:])
        assert args.dry_run and args.worklist_intake and args.no_queue
        assert not (args.codex_account or args.agy_account or args.claude_account)
        commands.append(args)
        return 0, json.dumps({"worklist_brief_sha256": args.brief_sha256})

    monkeypatch.setattr(aw, "_default_dispatch", preview)
    return commands


def _record(cmd, now, **fields):
    task = cmd[cmd.index("--task-id") + 1]
    row = dict(task_id=task, run_nonce="a" * 32, status="running", provider_started_at=now.isoformat(),
               server="main", admission={"load_per_cpu": 0.4, "max_load_per_cpu": 1.0})
    row.update(fields)
    aw.store.record_path(task).write_text(json.dumps(row))
    return 0, f"{task}\n{row['run_nonce']}"


def _capture_dispatch(calls, outcome=None, *, now=None):
    def dispatch(cmd):
        calls.append(cmd)
        return outcome or _record(cmd, now or dt.datetime.now(dt.UTC))
    return dispatch


def _capture_notice(notices, *, with_key=False):
    def notify(recipient, body, key):
        notices.append((recipient, body, key) if with_key else (recipient, body))
        return True
    return notify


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
            "mode": "read-only", "owned_paths": [], "track": "machinery", "job_kind": "fact_gathering",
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
            dispatch_fn=_capture_dispatch(dispatched, now=now),
            notify_fn=_capture_notice(notices),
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
            dispatch_fn=_capture_dispatch(dispatched_stale),
            notify_fn=_capture_notice(stale_notices),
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
        dispatch_fn=_capture_dispatch(corrupt_dispatched),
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
            dispatch_fn=_capture_dispatch(dispatched, now=now),
            notify_fn=_capture_notice(notices, with_key=True),
        )
        assert report["pools"]["agy:gemini:b"]["action"] == "queue_empty"
    assert dispatched == []
    empty_notices = [n for n in notices if "standby queue has no eligible job" in n[1]]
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
        dispatch_fn=_capture_dispatch(dispatched, now=now),
        notify_fn=_capture_notice(notices),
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
        dispatch_fn=_capture_dispatch(dispatched, now=now),
        notify_fn=_capture_notice(notices),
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
        dispatch_fn=_capture_dispatch(dispatched, now=now),
        notify_fn=_capture_notice(notices),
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
        dispatch_fn=_capture_dispatch(dispatched, now=replay_now),
        notify_fn=lambda _r, _b, _k: True,
    )
    assert len(dispatched) == 1
    assert "--agy-account" in dispatched[0] and dispatched[0][dispatched[0].index("--agy-account") + 1] == "b"
    assert "--mode" in dispatched[0] and dispatched[0][dispatched[0].index("--mode") + 1] == "read-only"
    assert report["pools"]["agy:gemini:b"]["action"] == "dispatched"
    assert report["pools"]["agy:gemini:b"]["projected_left_pct"] == pytest.approx(2.6, abs=0.05)


def _tick(tmp_path: Path, pools: dict[str, dict[str, Any]], now: dt.datetime, dispatched: list[list[str]]) -> dict[str, Any]:
    return aw.tick(
        budget=_budget(now, pools), config=subscriptions.read_pace_config(), history_path=tmp_path / "missing.jsonl",
        state_dir=tmp_path / "state", now=now, dispatch_fn=_capture_dispatch(dispatched, now=now),
        notify_fn=lambda _r, _b, _k: True,
    )


@pytest.mark.parametrize(("used", "hours", "duration_s", "action"), [
    pytest.param(90.0, 20.0, 3600, "dispatched", id="last-day"),
    pytest.param(50.0, 25.0, 3600, "dispatched", id="before-last-day"),
    pytest.param(95.0, 20.0, 1200, "observe", id="target-left"),
    pytest.param(96.4, 1.5, 1200, "dispatched", id="last-two-hours-short-job"),
    pytest.param(96.4, 1.5, 1800, "queue_empty", id="last-two-hours-long-job"),
    pytest.param(97.0, 1.5, 1200, "observe", id="stop-line"),
    pytest.param(90.0, 1.5, 1800, "queue_empty", id="last-two-hours-long-job-with-much-left"),
    pytest.param(96.8, 1.5, 1200, "queue_empty", id="short-job-would-cross-stop-line"),
    pytest.param(94.0, 20.0, 3600, "queue_empty", id="long-job-would-cross-target"),
    pytest.param(96.5, 1.5, 1200, "queue_empty", id="short-job-would-land-on-stop-line"),
    pytest.param(94.6, 20.0, 960, "queue_empty", id="job-would-land-on-target"),
])
def test_account_watch_starts_in_last_day_until_target_left(
    tmp_path: Path, used: float, hours: float, duration_s: int, action: str,
) -> None:
    """Defect class (#2906, owner order 2026-12-20): starts begin too late to use the rest, or a job
    starts that is too long or takes the pool below the stop line."""
    now = dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC)
    brief, digest = _brief(tmp_path)
    _enqueue(tmp_path / "state", brief, digest, max_duration_s=duration_s, expires_at=now + dt.timedelta(days=2), now=now)
    dispatched: list[list[str]] = []
    report = _tick(tmp_path, {"agy:gemini:b": _pool_row(now, used_pct=used, hours_left=hours)}, now, dispatched)
    assert report["pools"]["agy:gemini:b"]["action"] == action
    assert len(dispatched) == int(action == "dispatched")


def test_account_watch_does_not_apply_final_window_limits_to_early_plan_target(tmp_path: Path) -> None:
    """Defect class (#2906): a pace target days before the reset counts as the reset, though nothing expires there."""
    now = dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC)
    brief, digest = _brief(tmp_path)
    _enqueue(tmp_path / "state", brief, digest, agent="claude", model="claude-sonnet-5-6",
             expires_at=now + dt.timedelta(days=5), now=now)
    row = _pool_row(now, used_pct=50.0, hours_left=90.0)
    row["target_at"] = (now + dt.timedelta(minutes=10)).isoformat()
    dispatched: list[list[str]] = []
    assert _tick(tmp_path, {"claude:a": row}, now, dispatched)["pools"]["claude:a"]["action"] == "dispatched"
    assert len(dispatched) == 1


@pytest.mark.parametrize(("used", "burn", "hours", "target_hours", "action"), [
    pytest.param(80.0, 0.0, 6.0, 0.25, "dispatched", id="deadline-is-not-the-stop-window"),
    pytest.param(88.0, 0.5, 20.0, 2.0, "observe", id="burn-counts-until-the-reset"),
])
def test_account_watch_times_last_day_starts_to_the_reset_not_a_plan_deadline(
    tmp_path: Path, used: float, burn: float, hours: float, target_hours: float, action: str,
) -> None:
    """Defect class (#2906): an earlier plan deadline closes the last day too soon or hides burn up to the reset."""
    now = dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC)
    brief, digest = _brief(tmp_path)
    _enqueue(tmp_path / "state", brief, digest, expires_at=now + dt.timedelta(days=1), now=now)
    row = _pool_row(now, used_pct=used, hours_left=hours, burn=burn)
    row["target_at"] = (now + dt.timedelta(hours=target_hours)).isoformat()
    assert _tick(tmp_path, {"agy:gemini:b": row}, now, [])["pools"]["agy:gemini:b"]["action"] == action


def test_account_watch_gives_a_shared_job_to_the_account_that_resets_first(tmp_path: Path) -> None:
    """Defect class (#2906): pools are served by name, so the one prepared job goes to the account that ends later."""
    now = dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC)
    brief, digest = _brief(tmp_path)
    _enqueue(tmp_path / "state", brief, digest, expires_at=now + dt.timedelta(days=1), now=now)
    dispatched: list[list[str]] = []
    report = _tick(tmp_path, {
        "agy:gemini": _pool_row(now, used_pct=50.0, hours_left=10.0),
        "agy:gemini:b": _pool_row(now, used_pct=80.0, hours_left=5.0),
    }, now, dispatched)
    assert report["pools"]["agy:gemini:b"]["action"] == "dispatched"
    assert report["pools"]["agy:gemini"]["action"] == "queue_empty"
    assert [cmd[cmd.index("--agy-account") + 1] for cmd in dispatched] == ["b"]


def test_account_watch_starts_the_next_job_only_after_the_last_one_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#2906): one job per week leaves the rest to expire, or a second runs beside the first."""
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=lambda: 0.0))  # the hold also counts real run time
    now = dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC)
    reset = now + dt.timedelta(hours=20)
    for idx in range(3):
        brief, digest = _brief(tmp_path, f"job-{idx}.md", f"Audit {idx}.\n")
        _enqueue(tmp_path / "state", brief, digest, item_id=f"job-{idx}", expires_at=reset, now=now)
    dispatched: list[list[str]] = []

    def action(minutes: int) -> str:
        at = now + dt.timedelta(minutes=minutes)
        row = _pool_row(at, used_pct=80.0, hours_left=(reset - at).total_seconds() / 3600.0)
        return str(_tick(tmp_path, {"agy:gemini:b": row}, at, dispatched)["pools"]["agy:gemini:b"]["action"])

    # A 20-minute job plus the 20-minute margin holds the pool for 40 minutes.
    assert [action(minutes) for minutes in (0, 10, 39, 40)] == [
        "dispatched", "already_dispatched", "already_dispatched", "dispatched"]
    # Explicit timeouts and pre-duration receipts hold the pool. A cut-off start only holds its own work.
    state_path = tmp_path / "state" / "account_watch_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    aw.store.record_path(state["dispatches"]["agy:gemini:b"]["task_id"]).unlink()
    for change in ({"status": "timeout_uncertain"}, {"max_duration_s": None}, {"status": "launching"}):
        held = {**state, "dispatches": {"agy:gemini:b": {**state["dispatches"]["agy:gemini:b"], **change}}}
        state_path.write_text(json.dumps(held), encoding="utf-8")
        expected = "dispatched" if change.get("status") == "launching" else "already_dispatched"
        assert action(300) == expected, change
    assert len(dispatched) == 3


def test_account_watch_holds_the_pool_from_the_launch_not_the_start_of_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#2906): time spent before and during the launch shortens the hold, so the next job starts early."""
    now, clock = dt.datetime(2026, 12, 20, 10, 0, tzinfo=dt.UTC), [0.0]
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def spend(seconds: float, result: Any) -> Any:
        clock[0] += seconds
        return result

    brief, digest = _brief(tmp_path)
    _enqueue(tmp_path / "state", brief, digest, expires_at=now + dt.timedelta(days=1), now=now)
    aw.tick(
        budget=_budget(now, {"agy:gemini:b": _pool_row(now, used_pct=80.0, hours_left=20.0)}),
        config=subscriptions.read_pace_config(), history_path=tmp_path / "missing.jsonl", state_dir=tmp_path / "state",
        now=now, dispatch_fn=lambda cmd: spend(5.0, _record(cmd, now + dt.timedelta(seconds=30))), notify_fn=lambda _r, _b, _k: spend(25.0, True),
    )
    state = json.loads((tmp_path / "state" / "account_watch_state.json").read_text(encoding="utf-8"))
    assert state["dispatches"]["agy:gemini:b"]["dispatched_at"] == "2026-12-20T10:00:30Z"  # one warning, then the launch


@pytest.mark.parametrize(("burn_a", "account"), [
    pytest.param(1.0, "b-sub", id="too-fast-gives-way"), pytest.param(0.5, "sub", id="on-pace-keeps-its-place")])
def test_a_listed_job_starts_on_the_account_that_would_let_allowance_expire(
    tmp_path: Path, burn_a: float, account: str,
) -> None:
    """Defect class (#3584): the watch starts a listed job on the account that resets first although it will run out
    before that, while its sibling lets allowance expire: the dispatcher and the watch follow two rules."""
    now = dt.datetime(2026, 12, 27, 9, 17, tzinfo=dt.UTC)
    brief, digest = _brief(tmp_path)
    _enqueue(tmp_path / "state", brief, digest, agent="codex", model="gpt-6.2-sol",
             expires_at=now + dt.timedelta(hours=12), now=now)
    dispatched: list[list[str]] = []
    aw.tick(
        budget=_budget(now, {"codex:a": _pool_row(now, used_pct=70.0, hours_left=60.0, burn=burn_a),
                             "codex:b": _pool_row(now, used_pct=30.0, hours_left=100.0, burn=0.2)}),
        config=subscriptions.read_pace_config(), history_path=tmp_path / "missing.jsonl", state_dir=tmp_path / "state",
        now=now, dispatch_fn=_capture_dispatch(dispatched, now=now), notify_fn=lambda _r, _b, _k: True,
    )
    assert [cmd[cmd.index("--codex-account") + 1] for cmd in dispatched] == [account]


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
    assert (rec["chosen"], rec["source"], rec["reason"]) == ("b", "pace", "full_speed_window")

    # Equal positive deficit AND equal reset: larger remaining room (b: 80% left vs a: 40% left) wins.
    budget_room = {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "pools": {"agy:gemini": pool("a", 1.5, soon, 60.0), "agy:gemini:b": pool("b", 1.5, soon, 20.0)},
    }
    rec_room = pool_pace.choose("agy", "a", budget_room, lambda _l: None, now=now)
    assert (rec_room["chosen"], rec_room["source"]) == ("b", "pace")


@pytest.mark.parametrize(("a", "b", "default", "chosen", "reason"), [
    pytest.param((-0.55, 48, 50.0), (-0.10, 48, 50.0), "a", "b", "largest_deficit", id="both-ahead-least-ahead-wins"),
    pytest.param((-0.10, 48, 50.0), (-0.55, 30, 10.0), "b", "b", "full_speed_window", id="earliest-reset-beats-deficit"),
    pytest.param((-0.20, 30, 10.0), (0.30, 48, 50.0), "a", "a", "full_speed_window", id="earliest-reset-beats-behind"),
    pytest.param((-0.20, 48, 10.0), (-0.20, 2, 50.0), "a", "b", "full_speed_window", id="tie-earliest-reset"),
    pytest.param((-0.20, 48, 50.0), (-0.20, 48, 10.0), "a", "b", "most_room", id="tie-most-room"),
    pytest.param((-0.20, 48, 50.0), (-0.20, 48, 50.0), "b", "b", "default_account", id="full-tie-keeps-default"),
    pytest.param((0.80, 100, 30.0), (-0.10, 20, 90.0), "a", "b", "full_speed_window", id="last-day-beats-larger-deficit"),
    pytest.param((0.80, 20, 30.0), (0.10, 5, 90.0), "a", "b", "full_speed_window", id="both-in-last-day-earliest-reset"),
    pytest.param((0.80, 100, 30.0), (0.10, 20, 95.0), "b", "a", "sibling_at_target", id="last-day-at-target-left"),
])
def test_pool_pace_choose_is_min_max_when_accounts_are_ahead_of_pace(
    a: tuple[float, int, float], b: tuple[float, int, float], default: str, chosen: str, reason: str,
) -> None:
    """Defect class (#2906): a non-positive pace deficit is dropped, so every unpinned dispatch lands on the
    default account until it runs dry while its sibling still has room, or an account in its last day loses to one
    with a larger deficit and a later reset, so its rest expires. Rows are (deficit, hours to reset, used)."""
    now = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC)
    pools = {
        f"claude:{label}": {
            "route": {"agent": "claude", "account": label}, "status": "cool", "target_model": "fixed_anchor",
            "pace_deficit_pct_per_hour": deficit, "used_pct": used,
            "weekly_resets_at": (now + dt.timedelta(hours=hours)).isoformat(),
        }
        for label, (deficit, hours, used) in (("a", a), ("b", b))
    }
    record = pool_pace.choose(
        "claude", default, {"generated_at": now.isoformat(), "pools": pools}, lambda _label: None, now=now)
    assert (record["chosen"], record["source"], record["reason"]) == (chosen, "pace", reason)
    assert {label: row["deficit_pct_per_hour"] for label, row in record["candidates"].items()} == {"a": a[0], "b": b[0]}
    assert f"a {a[0]:+.3f}%/h; b {b[0]:+.3f}%/h" in pool_pace.summary(record)


@pytest.mark.parametrize(("a", "b", "chosen"), [
    pytest.param({"status": "unknown", "pace_deficit_pct_per_hour": None}, {}, "b", id="unknown-sibling"),
    pytest.param({"pace_deficit_pct_per_hour": None, "weekly_resets_at": "2026-12-20T17:00:00Z"}, {}, "a",
                 id="earliest-reset-without-pace"),
    pytest.param({"pace_deficit_pct_per_hour": 0.8}, {"spend_down": True, "credit_balance": 50.0}, "b",
                 id="spend-down-plan-allowance-left"),
    pytest.param({"pace_deficit_pct_per_hour": 0.8}, {"spend_down": True, "credit_balance": 50.0, "used_pct": 96.0},
                 "a", id="spend-down-only-credits-left"),
])
def test_pool_pace_choose_last_day_plan_allowance_wins(a: dict[str, Any], b: dict[str, Any], chosen: str) -> None:
    """Defect class (#2906): a missing pace, a sibling without a reading, or a pool that may also spend credits makes
    expiring plan allowance lose its turn; or the turn goes on once only credits are left."""
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.UTC)

    def pool(account: str, hours: float, **extra: Any) -> dict[str, Any]:
        return {"route": {"agent": "codex", "account": account}, "status": "cool", "target_model": "rolling",
                "pace_deficit_pct_per_hour": 0.1, "used_pct": 70.0,
                "weekly_resets_at": (now + dt.timedelta(hours=hours)).isoformat(), **extra}

    budget = {"generated_at": now.isoformat(), "pools": {"one": pool("a", 100, **a), "two": pool("b", 8, **b)}}
    assert pool_pace.choose("codex", "a", budget, lambda _label: None, now=now)["chosen"] == chosen


def test_pool_pace_schema_validates_new_keys_and_refuses_unknown_keys(tmp_path: Path) -> None:
    """CTO grant condition defect class: adding new pool_pace.yaml keys loosens strict key checking
    and allows typos or unknown keys through config_layer schema validation."""
    base = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "pool_pace.yaml"

    # Valid document exercising all four new keys passes both validate_config and parse_pace_config.
    valid = copy.deepcopy(base)
    valid["account_watch"] = {"enabled": False, "verdict_hold_seconds": 1800}
    valid["unspent_headroom"].update(final_day_hours=24, final_day_leftover_pct=2)
    valid["subscription_pools"]["agy:gemini:b"]["owner_reserve_pct"] = 5.0
    valid["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"] = {
        "enabled": True, "daily_usd_cap": 15.0, "owner_approval_ref": "owner-2026-12-17",
    }
    validate_config("pool_pace.yaml", valid, path)
    parsed = subscriptions.parse_pace_config(valid)
    assert parsed["account_watch"] == {"enabled": False, "verdict_hold_seconds": 1800.0}
    assert parsed["subscription_pools"]["agy:gemini:b"]["owner_reserve_pct"] == 5.0
    assert parsed["credit_pools"]["claude:a:api_credit"]["credit_auto_drain"]["enabled"] is True

    # Unknown keys or invalid verdict_hold_seconds must be refused.
    mutations = [
        ("root", lambda d: d.__setitem__("unknown_top_key", True)),
        ("account_watch", lambda d: d["account_watch"].__setitem__("unknown_watch_key", 1)),
        ("verdict_hold_zero", lambda d: d["account_watch"].__setitem__("verdict_hold_seconds", 0)),
        ("verdict_hold_bool", lambda d: d["account_watch"].__setitem__("verdict_hold_seconds", True)),
        ("verdict_hold_str", lambda d: d["account_watch"].__setitem__("verdict_hold_seconds", "3600")),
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


def test_account_watch_prometheus_gauges_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: PoolPaceCollector omits watch gauges, or the CLI queue lifecycle breaks."""
    now = dt.datetime.now(dt.UTC)
    state_dir = tmp_path / "cli-state"
    brief, _digest = _brief(tmp_path)

    assert aw.main([
        "--state-dir", str(state_dir), "enqueue",
        "--item-id", "cli-job-1", "--repo", "machinery", "--agent", "agy", "--model", "gemini-4-neon-high",
        "--brief-path", str(brief), "--owner-coordinator", "claude-cto",
        "--issue-ref", "#2906", "--max-duration-s", "900",
        "--mode", "read-only", "--track", "machinery", "--job-kind", "advice",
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


def test_a_timer_runs_the_watch_and_the_sweep_in_a_unit_that_may_start_workers() -> None:
    """Defect class (#3584): no timer runs the watch or the sweep of prepared work, so nothing starts without a
    coordinator; or their unit forbids what the worker sandbox needs, and every start fails."""
    units = Path(__file__).resolve().parents[2] / "packaging" / "systemd"

    def settings(name: str) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for line in (units / name).read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.startswith("#"):
                found.setdefault(key, []).append(value)
        return found

    timer = settings("learn-ukrainian-account-watch.timer")
    assert timer["Unit"] == ["learn-ukrainian-account-watch.service"] and timer["OnCalendar"] == ["*:0/10"]
    service = settings("learn-ukrainian-account-watch.service")
    commands = [line.split(" -m ", 1)[1].split() for line in service["ExecStart"]]
    assert commands == [["lu_machinery.fleet.account_watch", "tick"], ["lu_machinery.dispatcher.prepared_work", "sweep"]]
    assert not {"NoNewPrivileges", "RestrictAddressFamilies"} & service.keys()
    # The watch bounds itself; a shorter limit would stop it between a launch and its receipt.
    assert service["TimeoutStartSec"] == ["8min"] and aw.TICK_BUDGET_S < 8 * 60
    history = settings("learn-ukrainian-quota-history.service")
    assert not any("account_watch" in line for key in history if key.startswith("Exec") for line in history[key])


def test_build_dispatch_command_parses_with_real_dispatcher_cli_for_every_pool(tmp_path: Path) -> None:
    """F1 defect class: _build_dispatch_command emitted an unsupported flag (--ticket) that exited 2
    in the real dispatcher CLI parser, preventing every automatic watch launch."""
    import sys

    from lu_machinery.dispatcher import cli as dispatch_cli

    parser = dispatch_cli.build_parser()
    brief, digest = _brief(tmp_path)
    pool_models = {
        "agy:gemini": ("agy", "gemini-4-neon-high"),
        "agy:gemini:b": ("agy", "gemini-4-neon-high"),
        "agy:claude_gpt": ("agy", "claude-opus-5-5-high"),
        "agy:claude_gpt:b": ("agy", "claude-opus-5-5-high"),
        "claude:a": ("claude", "claude-sonnet-5-5"),
        "claude:b": ("claude", "claude-sonnet-5-5"),
        "codex:a": ("codex", "gpt-6.2-sol"),
        "codex:b": ("codex", "gpt-6.2-sol"),
    }
    assert set(pool_models) == set(aw.POOL_ACCOUNT_FLAGS)
    for pool, (agent, model) in pool_models.items():
        item = {
            "item_id": "cli-check", "repo": "machinery", "agent": agent, "model": model,
            "brief_path": str(brief), "brief_sha256": digest, "owner_coordinator": "claude-cto",
            "issue_ref": "#2906", "max_duration_s": 900,
        }
        cmd = aw._build_dispatch_command(pool, item, f"aw-{pool.replace(':', '-')}", sys.executable)
        assert cmd[:4] == [sys.executable, "-I", "-m", "lu_machinery.dispatch"]
        parsed = parser.parse_args(cmd[4:])
        assert parsed.command == "dispatch" and parsed.mode == "read-only" and parsed.agent == agent
        assert parsed.no_queue  # a start queued past the allowance reset would spend the next window


def test_account_watch_tolerates_reset_jitter_for_idempotency_and_notices(tmp_path: Path) -> None:
    """F2 defect class: a 1-second provider reset timestamp jitter (07:00:00Z <-> 06:59:59Z) defeated
    exact-string window matching, launching multiple automatic workers and repeating notices in one window."""
    t0 = dt.datetime(2026, 12, 17, 1, 0, tzinfo=dt.UTC)
    resets = ("2026-12-17T07:00:00Z", "2026-12-17T06:59:59Z", "2026-12-17T07:00:00Z")
    cfg = subscriptions.read_pace_config()

    # 1. With three queued jobs, 1s reset jitter across 3 ticks launches only ONE worker and sends ONE warn_48h.
    state_dir = tmp_path / "jitter-dispatch"
    for idx in range(3):
        brief, digest = _brief(tmp_path, f"claude-{idx}.md", f"Audit {idx}.\n")
        _enqueue(
            state_dir, brief, digest, item_id=f"job-{idx}", agent="claude", model="claude-sonnet-5-6",
            expires_at=t0 + dt.timedelta(days=1), now=t0,
        )
    dispatched: list[list[str]] = []
    notices: list[tuple[str, str]] = []
    for step, reset_iso in enumerate(resets):
        tick_now = t0 + dt.timedelta(minutes=10 * step)
        row = _pool_row(tick_now, used_pct=56.0, hours_left=6.0, in_flight=0)
        row.update(weekly_resets_at=reset_iso, resets_at=reset_iso, target_at=reset_iso)
        aw.tick(
            budget=_budget(tick_now, {"claude:a": row}),
            config=cfg,
            history_path=tmp_path / "missing.jsonl",
            state_dir=state_dir,
            now=tick_now,
            dispatch_fn=_capture_dispatch(dispatched, now=tick_now),
            notify_fn=_capture_notice(notices),
        )
    assert len(dispatched) == 1
    assert sum(1 for _, body in notices if "projected to leave" in body) == 1

    # 2. With an empty queue, 1s reset jitter sends only ONE empty-queue alert.
    empty_dir = tmp_path / "jitter-empty"
    empty_notices: list[tuple[str, str]] = []
    for step, reset_iso in enumerate(resets):
        tick_now = t0 + dt.timedelta(minutes=10 * step)
        row = _pool_row(tick_now, used_pct=56.0, hours_left=6.0, in_flight=0)
        row.update(weekly_resets_at=reset_iso, resets_at=reset_iso, target_at=reset_iso)
        aw.tick(
            budget=_budget(tick_now, {"claude:a": row}),
            config=cfg,
            history_path=tmp_path / "missing.jsonl",
            state_dir=empty_dir,
            now=tick_now,
            dispatch_fn=lambda _cmd: (0, "ok"),
            notify_fn=_capture_notice(empty_notices),
        )
    assert sum(1 for _, body in empty_notices if "no eligible job" in body) == 1


def test_default_state_dir_matches_between_host_context_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F3 defect class: coordinator sessions with LU_STATE_ROOT and systemd units with only host context
    resolved different state directories, hiding prepared queue entries from the timer."""
    state_root = (tmp_path / "var-machinery").resolve()
    state_root.mkdir(mode=0o700)
    state_root.chmod(0o700)
    host_ctx = tmp_path / "host.v1.json"
    host_ctx.write_text(
        json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state_root)}),
        encoding="utf-8",
    )
    host_ctx.chmod(0o600)
    for var in (
        aw.STATE_DIR_ENV,
        "LU_CODEX_HOOK_CONTEXT",
        "LU_CODEX_HOOK_CONTEXT_SHA256",
        "LU_CONFIG_DIR",
        "LU_STATE_ROOT",
        "LEARN_UKRAINIAN_STATE_ROOT",
        "LU_TASKS_DIR",
        "LEARN_UKRAINIAN_BATCH_STATE_DIR",
        "FLEET_COMMS_ROOT",
        "LEARN_UKRAINIAN_OWNERSHIP_LEDGER",
        "LU_GITHUB_CACHE_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LU_HOST_CONTEXT", str(host_ctx))

    # Timer environment: no LU_STATE_ROOT / LEARN_UKRAINIAN_STATE_ROOT, only host context.
    timer_dir = aw.default_state_dir()

    # Coordinator environment: explicit LU_STATE_ROOT set to the same root.
    monkeypatch.setenv("LU_STATE_ROOT", str(state_root))
    coord_dir = aw.default_state_dir()

    assert timer_dir == coord_dir == state_root / "batch_state" / "account_watch"


def test_account_watch_keeps_reservation_on_dispatch_timeout_and_alerts_on_failure(tmp_path: Path) -> None:
    """F5/F1 defect class: a timed-out dispatch cleared the reservation (risking duplicate launches),
    and failed launches sent no notice."""
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.UTC)
    cfg = subscriptions.read_pace_config()
    brief, digest = _brief(tmp_path)

    # 1. Timeout (124) keeps the reservation so the next tick does not launch a second worker.
    to_dir = tmp_path / "state-timeout"
    _enqueue(to_dir, brief, digest, item_id="job-timeout", expires_at=now + dt.timedelta(days=1), now=now)
    calls: list[list[str]] = []
    notices: list[tuple[str, str]] = []
    budget = _budget(now, {"agy:gemini:b": _pool_row(now, used_pct=92.0, hours_left=4.0)})
    r1 = aw.tick(
        budget=budget, config=cfg, history_path=tmp_path / "missing.jsonl", state_dir=to_dir, now=now,
        dispatch_fn=_capture_dispatch(calls, (124, "dispatch_timeout")),
        notify_fn=_capture_notice(notices),
    )
    assert r1["pools"]["agy:gemini:b"]["action"] == "dispatch_timeout"
    assert any("timed out" in body for _, body in notices)
    r2 = aw.tick(
        budget=_budget(now + dt.timedelta(minutes=10), {"agy:gemini:b": _pool_row(now, used_pct=92.0, hours_left=4.0)}),
        config=cfg, history_path=tmp_path / "missing.jsonl", state_dir=to_dir, now=now + dt.timedelta(minutes=10),
        dispatch_fn=_capture_dispatch(calls),
        notify_fn=_capture_notice(notices),
    )
    assert len(calls) == 1 and r2["pools"]["agy:gemini:b"]["action"] == "already_dispatched"

    # 2. Non-zero refusal alerts claude-cto once.
    fail_dir = tmp_path / "state-fail"
    _enqueue(fail_dir, brief, digest, item_id="job-fail", expires_at=now + dt.timedelta(days=1), now=now)
    fail_notices: list[tuple[str, str]] = []
    r_fail = aw.tick(
        budget=budget, config=cfg, history_path=tmp_path / "missing.jsonl", state_dir=fail_dir, now=now,
        dispatch_fn=lambda _cmd: (2, "refused"),
        notify_fn=_capture_notice(fail_notices),
    )
    assert r_fail["pools"]["agy:gemini:b"]["action"] == "dispatch_failed"
    assert any("failed (exit 2)" in body for _, body in fail_notices)


def _burn_row(now: dt.datetime, *, burn: float | None, left: float = 50.0, hours_left: float = 60.0,
              state: str = "known", consumers: dict[str, Any] | None = None, read_ago_s: float = 60.0) -> dict[str, Any]:
    return {
        "reading_state": state, "remaining_pct": left, "reading_age_s": read_ago_s,
        "read_at": (now - dt.timedelta(seconds=read_ago_s)).isoformat().replace("+00:00", "Z"),
        "resets_at": (now + dt.timedelta(hours=hours_left)).isoformat().replace("+00:00", "Z"),
        "burn": {"15m": {"pp_per_hour": burn, "reason": None}, "1h": {"pp_per_hour": burn, "reason": None}},
        "consumers": consumers,
    }


def test_burn_alerts_fire_both_ways_once_and_name_the_consumers(tmp_path: Path) -> None:
    """Defect class: a fast drain or an idle pool goes unreported, repeats on every tick, misses its causes, or an
    unknown reading raises an alert (#2955)."""
    now = dt.datetime(2026, 12, 18, 23, 40, tzinfo=dt.UTC)
    consumers = {"measured_tasks": 2, "unmeasured_tasks": 1, "last_hour_tokens": 100, "top_consumers": [
        {"task": "turn-a", "role": "coordinator", "model": "gpt-6.2-sol", "lane": "epic:2955", "share_pct": 81.0,
         "estimated": False, "token": "sk-planted"},
        {"task": "private task", "role": "worker", "model": "gpt-6.2-sol", "lane": None, "share_pct": 19.0,
         "estimated": True},
    ]}
    sent: list[tuple[str, str, str]] = []

    def notify(recipient: str, body: str, key: str) -> bool:
        sent.append((recipient, body, key))
        return True

    def run(at: dt.datetime, state: str = "state") -> list[tuple[str, str]]:
        gone = (at - now).total_seconds() / 3600.0  # the refill times stand still while the clock moves
        budget = _budget(at, {
            "codex:a": _pool_row(at, used_pct=50.0, hours_left=60.0 - gone, burn=0.5, in_flight=2),
            "codex:b": _pool_row(at, used_pct=10.0, hours_left=80.0 - gone, burn=0.5, in_flight=0),
            "claude:a": _pool_row(at, used_pct=50.0, hours_left=60.0 - gone, burn=0.5, in_flight=0),
            "claude:b": _pool_row(at, used_pct=2.0, hours_left=160.0 - gone, burn=0.1, in_flight=0),
            "grok": _pool_row(at, used_pct=50.0, hours_left=8.0 - gone, burn=5.0, in_flight=1),
        })
        for pool, measured in {
            "codex:a": _burn_row(at, burn=7.0, hours_left=60.0 - gone, consumers=consumers),
            "codex:b": _burn_row(at, burn=0.0, left=90.0, hours_left=80.0 - gone),
            "claude:a": _burn_row(at, burn=None),  # unknown burn is neither overspend nor idleness
            "claude:b": _burn_row(at, burn=0.0, left=98.0, hours_left=160.0 - gone),  # only just refilled
            "grok": _burn_row(at, burn=8.0, left=50.0, hours_left=8.0 - gone),  # fast, but its refill comes first
        }.items():
            budget["pools"][pool]["measured_burn"] = measured
        report = aw.tick(budget=budget, config=subscriptions.read_pace_config(), history_path=tmp_path / "none.jsonl",
                         state_dir=tmp_path / state, now=at, notify_fn=notify, dispatch_fn=lambda _cmd: (1, "unused"))
        return [(notice["kind"], notice["pool"]) for notice in report["notices_sent"]
                if notice["kind"] in {"overspend", "waste"}]

    assert run(now) == [("overspend", "codex:a"), ("waste", "codex:b")]
    (_, overspend, key), (_, waste, _) = [row for row in sent if "pp/h" in row[1]]
    assert {recipient for recipient, _, _ in sent} == {"claude-cto"}
    assert "codex:a burned 7.0 pp/h" in overspend and "can sustain 0.8 pp/h" in overspend
    assert "turn-a (coordinator, gpt-6.2-sol, epic:2955) 81%; private task (worker, gpt-6.2-sol) ~19%" in overspend
    assert "1 more task(s) report no usage yet" in overspend and "sk-planted" not in overspend
    assert "codex:b is idle and will refill in 80.0h" in waste and "Top consumers: unknown." in waste

    assert run(now + dt.timedelta(minutes=10)) == []
    # A lost state file replays the same key, which Fleet Comms refuses.
    sent.clear()
    assert ("overspend", "codex:a") in run(now + dt.timedelta(minutes=10), state="lost")
    assert key in {row[2] for row in sent}
    # Still draining on the next UTC day: one reminder. The waste alert stays one per refill window.
    assert run(now + dt.timedelta(minutes=20)) == [("overspend", "codex:a")]
    assert run(now + dt.timedelta(minutes=30)) == []


@pytest.mark.parametrize(("row", "fc"), [
    ({"state": "stale", "burn": 9.0}, {}),
    ({"burn": 9.0, "read_ago_s": 910.0}, {}),  # still marked known, but read too long ago
    ({"burn": 9.0, "hours_left": -1.0}, {}),
    ({"burn": 1.9, "left": 5.0}, {}),  # one or two whole-percent steps are not evidence of a drain
    ({"burn": 0.0, "left": 90.0}, {"in_flight": 1}),
    ({"burn": 0.0, "left": 90.0}, {"in_flight": None}),
    ({"burn": 0.0, "left": 90.0}, {"guard_reason": "conserve"}),
    ({"burn": 0.0, "left": 90.0}, {"spendable_pct": 4.0}),
])
def test_burn_alert_stays_silent_without_evidence(row: dict[str, Any], fc: dict[str, Any]) -> None:
    """Defect class: stale readings, a passed refill, meter rounding, live work or a held pool raise an alert."""
    now = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC)
    forecast = {"guard_reason": None, "in_flight": 0, "spendable_pct": 89.0, **fc}
    assert aw.burn_alert(_burn_row(now, **row), forecast, now=now) is None


def _writer(tmp_path):
    brief, digest = _brief(tmp_path, "write.md", "Delivery: full-send\nUpdate the guide.\n")
    return dict(item_id="write-1", repo="machinery", agent="codex", model="gpt-6.3-astra",
                brief_path=str(brief), brief_sha256=digest, mode="workspace-write", job_kind="hard_code",
                track="machinery", owned_paths=["docs/guide.md", "docs/index.md"], issue_ref="#3408",
                owner_coordinator="claude-cto", max_duration_s=1800, expires_at="2099-01-01T00:00:00Z")


def test_writer_scope_is_preserved_in_order_and_partial_row_cannot_become_legacy_reader(tmp_path, intake_commands):
    """The timer must not downgrade a writer or a partial row to a legacy reader."""
    state = tmp_path / "state"
    now = dt.datetime.now(dt.UTC)
    writer = _writer(tmp_path)
    assert aw.main(["--state-dir", str(state), "enqueue",
                    *(arg for key, value in writer.items() if key != "owned_paths"
                      for arg in ("--" + key.replace("_", "-"), str(value))),
                    "--owned-path", "docs/guide.md", "--owned-path", "docs/index.md"]) == 0
    [preview] = intake_commands
    assert (preview.mode, preview.job_kind, preview.task_card, preview.owned_path) == (
        "workspace-write", "hard_code", "#3408", writer["owned_paths"])
    assert (preview.agent, preview.model, preview.brief_sha256) == ("codex", writer["model"], writer["brief_sha256"])
    [stored] = aw.load_queue(state)
    assert stored == {**writer, "created_at": stored["created_at"]}

    legacy_brief, digest = _brief(tmp_path)
    legacy = {key: value for key, value in stored.items() if key not in {"mode", "job_kind", "track", "owned_paths"}}
    legacy.update(item_id="old", brief_path=str(legacy_brief), brief_sha256=digest)
    partial = {**stored, "item_id": "partial"}
    del partial["mode"]
    aw._write_json(state, "account_watch_queue.json", {"schema_version": aw.QUEUE_SCHEMA, "items": [stored, partial, legacy]})
    last = aw.enqueue_item(state, {**writer, "item_id": "last", "track": "history"})
    assert aw.load_queue(state) == [stored, partial, legacy, last]
    launched = []
    _tick(tmp_path, {"codex:b": _pool_row(now, used_pct=80, hours_left=6)}, now, launched)
    [write] = launched
    assert write[write.index("--mode") + 1] == "workspace-write"
    assert "--refuse-on-overlap" in write and "--worklist-start" in write and "--no-queue" in write
    assert [a for a in write if a.startswith("--owned-path=")] == ["--owned-path=docs/guide.md", "--owned-path=docs/index.md"]
    assert aw.load_queue(state) == [partial, legacy, last]
    _tick(tmp_path, {"codex:a": _pool_row(now, used_pct=80, hours_left=6)}, now, launched)
    _, cmd = launched
    assert cmd[cmd.index("--mode") + 1] == "read-only" and str(legacy_brief) in cmd
    assert cmd[cmd.index("--brief-sha256") + 1] == digest and "--worklist-intake" not in cmd
    assert "--task-card" not in cmd and aw.load_queue(state) == [partial, last]


@pytest.mark.parametrize("change", [
    {"mode": "write"}, {"track": "a1"}, {"agent": "grok"}, {"codex_account": "b-sub"}, {"provider": "api"},
    {"agent": "claude"}, {"model": "bad-model"}, {"issue_ref": "card.md"}, {"job_kind": "unknown"},
    {"job_kind": "fact_gathering"}, {"job_kind": []}, {"brief_sha256": "0" * 64},
    *({"owned_paths": paths} for paths in ([], "a", [None], [""], ["a", "a"], ["/root"], ["../x"], ["a/../b"],
                                          ["C:/x"], ["a\\b"], ["a//b"], ["."], [".git/config"], ["a\u202eb"],
                                          ["a\nb"], ["*.py"], ["a?"], ["[ab]"])),
])
def test_bad_worklist_inputs_never_reach_dispatch_or_storage(tmp_path, intake_commands, change):
    state = tmp_path / "state"
    with pytest.raises(aw.AccountWatchError):
        aw.enqueue_item(state, {**_writer(tmp_path), **change})
    assert not intake_commands and not aw.load_queue(state)


@pytest.mark.parametrize("result", [(3, "busy"), (124, ""), (0, "not a plan"), (0, "{}"), (0, '{"worklist_brief_sha256":"wrong"}')])
def test_dry_run_failure_or_missing_proof_preserves_queue(tmp_path, monkeypatch, result):
    state = tmp_path / "state"
    writer = _writer(tmp_path)
    stored = aw.enqueue_item(state, writer)
    monkeypatch.setattr(aw, "_default_dispatch", lambda _: result)
    with pytest.raises(aw.AccountWatchError, match="intake_"):
        aw.enqueue_item(state, {**writer, "item_id": "next"})
    assert aw.load_queue(state) == [stored]


def test_changed_brief_after_dry_run_is_not_appended(tmp_path, monkeypatch):
    writer = _writer(tmp_path)

    def replace_brief(cmd):
        Path(writer["brief_path"]).write_bytes(b"other job")
        return 0, json.dumps({"worklist_brief_sha256": writer["brief_sha256"]})

    monkeypatch.setattr(aw, "_default_dispatch", replace_brief)
    with pytest.raises(aw.AccountWatchError, match="brief_sha256_mismatch"):
        aw.enqueue_item(tmp_path / "state", writer)
    assert not aw.load_queue(tmp_path / "state")


def test_new_entries_cannot_use_legacy_shape_or_overwrite_a_damaged_list(tmp_path, intake_commands):
    state = tmp_path / "state"
    job = _writer(tmp_path)
    old = {k: v for k, v in job.items() if k not in {"mode", "job_kind", "track", "owned_paths"}}
    with pytest.raises(aw.AccountWatchError):
        aw.enqueue_item(state, old)
    assert not intake_commands
    stored = aw.enqueue_item(state, job)
    with pytest.raises(aw.AccountWatchError, match="duplicate_item_id"):
        aw.enqueue_item(state, job)
    assert aw.load_queue(state) == [stored]
    queue = state / "account_watch_queue.json"
    queue.write_text('{"items": [', encoding="utf-8")
    with pytest.raises(aw.AccountWatchError, match="corrupt"):
        aw.enqueue_item(state, {**job, "item_id": "next"})
    assert queue.read_text(encoding="utf-8") == '{"items": ['


def test_directory_and_symlink_are_not_brief_files(tmp_path):
    brief, _ = _brief(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(brief)
    for path in (tmp_path, link):
        with pytest.raises(aw.AccountWatchError):
            aw.sha256_file(path)


def _cycle(tmp_path, pools, dispatch, now, **options):
    options.setdefault("notify_fn", lambda *_: True)
    return aw.tick(budget=_budget(now, pools), config={"account_watch": {"enabled": True}},
                   history_path=tmp_path / "empty", state_dir=tmp_path / "state", now=now,
                   dispatch_fn=dispatch, **options)


def _state(tmp_path):
    return json.loads((tmp_path / "state/account_watch_state.json").read_text())


@pytest.mark.parametrize("hours, expected", [(100, "dispatched"), (20, "covered")])
def test_one_active_worker_cannot_cover_an_entire_week_of_ordinary_work(tmp_path, hours, expected):
    """The final-day burn projection must not exclude an ordinary account with room."""
    now = dt.datetime.now(dt.UTC)
    aw.enqueue_item(tmp_path / "state", _writer(tmp_path))
    pools = {"codex:a": _pool_row(now, hours_left=hours, used_pct=65, in_flight=1)}
    calls = []
    assert _cycle(tmp_path, pools, _capture_dispatch(calls, now=now), now)["pools"]["codex:a"]["action"] == expected
    assert len(calls) == int(expected == "dispatched")


@pytest.mark.parametrize("replacement", [False, True])
def test_legacy_timeout_reconciles_once_without_consuming_a_replacement(tmp_path, replacement):
    """Pre-upgrade pending readers lack a row fingerprint and must not permanently occupy the pool."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    item = _enqueue(state, *_brief(tmp_path), now=now, expires_at=now + dt.timedelta(days=2))
    at = now + dt.timedelta(minutes=-1 if replacement else 1)
    attempt = dict(status="timeout_uncertain", task_id="aw-old", item_id=item["item_id"], issue_ref=item["issue_ref"],
                   dispatched_at=at.isoformat(), max_duration_s=1200)
    aw._write_json(state, "account_watch_state.json", {"dispatches": {"agy:gemini": attempt}})
    _record(["--task-id", "aw-old"], at, prompt_sha256=item["brief_sha256"], repo=item["repo"])
    for _ in range(2):
        _cycle(tmp_path, {}, pytest.fail, now)
        assert _state(tmp_path)["totals"] == {"agy:gemini": 1}
        assert aw.load_queue(state) == ([item] if replacement else [])


def test_weekly_order_comes_before_pool_order_and_two_start_cap(tmp_path):
    """Sorting by reset first used to skip the coordinator's first job. A preview must reserve its choices too."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, _writer(tmp_path))
    second = _enqueue(state, *_brief(tmp_path), expires_at=now + dt.timedelta(days=2), now=now)
    last = aw.enqueue_item(state, {**first, "item_id": "last", "owned_paths": ["other"]})
    pools = {p: _pool_row(now, hours_left=h, used_pct=30)
             for p, h in [("agy:gemini", 5), ("codex:a", 60), ("codex:b", 80)]}
    pools["codex:b"]["pace_deficit_pct_per_hour"] = 0.6
    preview = _cycle(tmp_path, pools, pytest.fail, now, dry_run=True)
    assert [r["pool"] for r in preview["dispatches"]] == ["codex:a", "agy:gemini"]
    assert aw.load_queue(state) == [first, second, last] and not (state / "account_watch_state.json").exists()
    calls = []
    actual = _cycle(tmp_path, pools, _capture_dispatch(calls, now=now), now)
    assert [r["item_id"] for r in actual["dispatches"]] == [first["item_id"], second["item_id"]]
    assert len(calls) == 2 and aw.load_queue(state) == [last]
    assert _state(tmp_path)["dispatches"]["codex:a"]["load_per_cpu"] == 0.4


@pytest.mark.parametrize("other", ["site/src/components/button", "site/src/components", "site/src",
                                    "docs/lesson-schema.yaml", "docs"])
def test_crash_before_reply_keeps_effective_writer_scope_across_reset(tmp_path, other):
    """Neither an ancestor, a descendant, an equal path nor a generated output can race a lost launch."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, {**_writer(tmp_path), "repo": "public", "owned_paths": ["site/src/components"]})
    overlap = aw.enqueue_item(state, {**first, "item_id": "overlap", "owned_paths": [other]})
    aw.enqueue_item(state, {**overlap, "item_id": "other-repo", "repo": "machinery"})
    pools = {p: _pool_row(now, hours_left=48, used_pct=30) for p in ("codex:a", "codex:b")}

    def die(cmd):
        assert "--owned-path=docs/lesson-schema.yaml" in cmd
        assert _state(tmp_path)["dispatches"]["codex:a"]["task_id"] == cmd[cmd.index("--task-id") + 1]
        raise InterruptedError

    with pytest.raises(InterruptedError):
        _cycle(tmp_path, pools, die, now)
    later = now + dt.timedelta(days=3)
    calls = []
    pools = {p: _pool_row(later, hours_left=48, used_pct=30) for p in pools}
    result = _cycle(tmp_path, pools, _capture_dispatch(calls, now=later), later)
    assert [d["item_id"] for d in result["dispatches"]] == ["other-repo"]
    assert len(calls) == 1 and aw.load_queue(state) == [first, overlap]


def test_cut_before_record_frees_account_but_never_replays_writer_or_overlapping_paths(tmp_path):
    """Reusing the pool must not overwrite an uncertain reservation, even across a reset and queue removal."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, {**_writer(tmp_path), "owner_coordinator": "claude-infra"})
    overlap = aw.enqueue_item(state, {**first, "item_id": "overlap", "owned_paths": ["docs"]})
    for name in ("next", "other"):
        aw.enqueue_item(state, {**first, "item_id": name, "owned_paths": [name]})
    pool = "codex:a"
    pools = {pool: _pool_row(now, hours_left=72, used_pct=30)}

    def interrupted(cmd):
        raise InterruptedError

    with pytest.raises(InterruptedError):
        _cycle(tmp_path, pools, interrupted, now)
    task = _state(tmp_path)["dispatches"][pool]["task_id"]
    later = now + dt.timedelta(seconds=aw.DISPATCH_TIMEOUT_S + 1)
    pools["codex:b"] = pools[pool]
    sent = []
    preview = _cycle(tmp_path, pools, pytest.fail, later, dry_run=True, notify_fn=pytest.fail)
    assert [row["item_id"] for row in preview["dispatches"]] == ["next", "other"]
    report = _cycle(tmp_path, pools, _capture_dispatch([], now=later), later, notify_fn=_capture_notice(sent))
    assert [row["item_id"] for row in report["dispatches"]] == ["next", "other"]
    assert aw.load_queue(state) == [first, overlap]
    after_reset = later + dt.timedelta(days=4)
    _cycle(tmp_path, {pool: _pool_row(after_reset, hours_left=72, used_pct=30)}, pytest.fail, after_reset,
           notify_fn=_capture_notice(sent))
    alerts = [(who, body) for who, body in sent if task in body]
    assert sorted(who for who, _ in alerts) == ["claude-cto", "claude-infra"]
    assert all(pool in body and first["item_id"] in body and "dispatch" in body for _, body in alerts)
    assert aw.remove_item(state, first["item_id"])
    with pytest.raises(aw.AccountWatchError, match="duplicate_item_id"):
        aw.enqueue_item(state, first)


def test_legacy_cut_off_reader_warns_original_owner_once_even_without_saved_coordinator(tmp_path):
    """Pre-intake state has no owner field. A replacement must not receive the original reader's notice."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    item = _enqueue(state, *_brief(tmp_path), now=now, expires_at=now + dt.timedelta(days=1))
    created = dt.datetime.fromisoformat(item["created_at"])
    attempts = {
        pool: dict(status="launching", task_id=task, item_id=item["item_id"], issue_ref=item["issue_ref"],
                   dispatched_at=(created + dt.timedelta(minutes=delta)).isoformat())
        for pool, task, delta in [("agy:gemini", "aw-old", 1), ("agy:gemini:b", "aw-replaced", -1)]
    }
    aw._write_json(state, "account_watch_state.json", {"dispatches": attempts})
    later = created + dt.timedelta(minutes=10)
    report = _cycle(tmp_path, {}, pytest.fail, later)
    assert {row["pool"]: row["recipients"] for row in report["notices_sent"]} == {
        "agy:gemini": ["claude-cto", "claude-infra"], "agy:gemini:b": ["claude-cto"],
    }
    _cycle(tmp_path, {}, pytest.fail, later, notify_fn=pytest.fail)


@pytest.mark.parametrize("started", [False, True])
def test_cut_after_admission_reconciles_only_exact_late_receipt_without_losing_new_job(tmp_path, started):
    """A late refusal releases the item. A late start counts once on the original pool and still holds it."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, _writer(tmp_path))
    aw.enqueue_item(state, {**first, "item_id": "next", "owned_paths": ["other"], "max_duration_s": 60})
    pools = {"codex:a": _pool_row(now, hours_left=72, used_pct=30)}
    calls = []

    def lost(cmd):
        calls.append(cmd)
        _record(cmd, now, status="spawning", provider_started_at=None)
        raise InterruptedError

    with pytest.raises(InterruptedError):
        _cycle(tmp_path, pools, lost, now)
    late = now + dt.timedelta(minutes=3)
    report = _cycle(tmp_path, pools, _capture_dispatch(calls, now=late), late)
    assert [row["item_id"] for row in report["dispatches"]] == ["next"]
    _record(calls[0], late, status="cancelled", provider_pgid=None, provider_started_at=None, run_nonce="b" * 32)
    _cycle(tmp_path, {"codex:b": pools["codex:a"]}, pytest.fail, late)
    assert aw.load_queue(state) == [first]
    proof = {} if started else dict(status="cancelled", provider_pgid=None, provider_started_at=None)
    _record(calls[0], late, **proof)
    _cycle(tmp_path, pools, pytest.fail, late)
    assert aw.load_queue(state) == ([] if started else [first])
    assert _state(tmp_path)["dispatches"]["codex:a"]["item_id"] == "next"
    aw.enqueue_item(state, {**first, "item_id": "last", "owned_paths": ["last"]})
    later = late + dt.timedelta(minutes=22)
    report = _cycle(tmp_path, pools, _capture_dispatch(calls, now=later), later)
    assert [row["item_id"] for row in report["dispatches"]] == ([] if started else [first["item_id"]])
    assert _state(tmp_path)["totals"] == {"codex:a": 2}


def test_slow_launch_keeps_pool_and_only_overdue_notice_retries_missing_recipient(tmp_path, monkeypatch):
    """No early release or warning. A partial delivery must not silence the owner or repeat the CTO notice."""
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=lambda: 0.0))
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, {**_writer(tmp_path), "owner_coordinator": "claude-infra"})
    aw.enqueue_item(state, {**first, "item_id": "other", "owned_paths": ["other"]})
    pools = {"codex:a": _pool_row(now, hours_left=72, used_pct=30)}
    _cycle(tmp_path, pools, _capture_dispatch([], (0, "")), now)
    deadline = now + dt.timedelta(seconds=aw.DISPATCH_TIMEOUT_S)
    _cycle(tmp_path, pools, pytest.fail, deadline - dt.timedelta(seconds=1), notify_fn=pytest.fail)
    attempts = []

    def notify(recipient, body, key):
        attempts.append((recipient, key))
        return recipient == "claude-cto" or len(attempts) > 2

    for offset in (1, 2, 3):
        _cycle(tmp_path, {}, pytest.fail, deadline + dt.timedelta(seconds=offset), notify_fn=notify)
    assert [r for r, _ in attempts] == ["claude-cto", "claude-infra", "claude-infra"]
    assert attempts[0][1] != attempts[1][1] == attempts[2][1]


@pytest.mark.parametrize("reply", [(124, ""), (0, ""), (1, "private failure detail")])
def test_unconfirmed_reply_holds_item_and_counts_against_limit_until_exact_record(tmp_path, reply):
    """A missing record, even on exit zero, cannot justify counting, retrying or dropping the entry."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    job = aw.enqueue_item(state, _writer(tmp_path))
    _enqueue(state, *_brief(tmp_path), now=now, expires_at=now + dt.timedelta(days=1))
    other = _enqueue(state, *_brief(tmp_path, "second"), item_id="second", now=now, expires_at=now + dt.timedelta(days=1))
    pools = {p: _pool_row(now, used_pct=25) for p in ("codex:a", "codex:b", "agy:gemini", "agy:gemini:b")}
    calls = []
    result = _cycle(tmp_path, pools, _capture_dispatch(calls, reply), now)
    assert len(calls) == 2 and result["dispatches"] == [] and _state(tmp_path)["totals"] == {}
    assert "private failure detail" not in json.dumps([result, _state(tmp_path)])
    assert calls[0][calls[0].index("--agent") + 1] == "codex" and "--agy-account" in calls[1]
    _record(calls[0], now, server="peer", placement={"load_per_cpu": 0.2, "max_load_per_cpu": 0.8})
    recovered = _cycle(tmp_path, {}, pytest.fail, now)
    assert recovered["dispatches"] == [] and [d["item_id"] for d in recovered["reconciled"]] == [job["item_id"]]
    assert not _cycle(tmp_path, {}, pytest.fail, now).get("reconciled")
    saved = _state(tmp_path)
    assert saved["totals"] == {"codex:a": 1}
    receipt = saved["dispatches"]["codex:a"]
    assert (receipt["server"], receipt["load_per_cpu"], receipt["max_load_per_cpu"]) == ("peer", 0.2, 0.8)
    assert job not in aw.load_queue(state) and aw.load_queue(state)[-1] == other


@pytest.mark.parametrize("cut", ["count", "queue", "clear"])
def test_crash_between_count_and_queue_writes_cannot_lose_or_double_charge(tmp_path, monkeypatch, cut):
    """Every interrupted write following proof must recover the same one removal and one count."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    aw.enqueue_item(state, _writer(tmp_path))
    calls = []
    write = aw._write_json

    def stop(directory, filename, data):
        if data.get("totals"):
            point = "count" if data["dispatches"]["codex:a"].get("queue_pending") else "clear"
        elif "items" in data:
            point = "queue"
        else:
            point = None
        if point == cut:
            raise OSError("interrupted")
        write(directory, filename, data)

    pools = {"codex:a": _pool_row(now, used_pct=35)}
    with monkeypatch.context() as patch:
        patch.setattr(aw, "_write_json", stop)
        with pytest.raises(OSError, match="interrupted"):
            _cycle(tmp_path, pools, _capture_dispatch(calls, now=now), now)
    for _ in range(2):
        _cycle(tmp_path, pools, pytest.fail, now)
        assert _state(tmp_path)["totals"] == {"codex:a": 1} and aw.load_queue(state) == []
    assert len(calls) == 1


def test_nonce_mismatch_does_not_consume_or_free_the_writer(tmp_path):
    """A different run under the same ID cannot confirm or refuse this one, even after restart."""
    now = dt.datetime.now(dt.UTC)
    job = aw.enqueue_item(tmp_path / "state", _writer(tmp_path))
    pools = {p: _pool_row(now, used_pct=20) for p in ("codex:a", "codex:b")}
    calls = []

    def mismatch(cmd):
        calls.append(cmd)
        _, output = _record(cmd, now)
        return 124, output.replace("a" * 32, "b" * 32)

    _cycle(tmp_path, pools, mismatch, now)
    _cycle(tmp_path, pools, pytest.fail, now)
    assert len(calls) == 1 and _state(tmp_path)["totals"] == {}
    assert aw.load_queue(tmp_path / "state") == [job]


def test_proven_refusals_leave_room_for_later_work_and_retry_with_unique_identity(tmp_path):
    """A refusal is not a potential start. A retry in the same minute cannot adopt the earlier refusal."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, _writer(tmp_path))
    second = aw.enqueue_item(state, {**first, "item_id": "second"})
    aw.enqueue_item(state, {**first, "item_id": "last"})
    calls = []

    def submit(cmd):
        calls.append(cmd)
        if len(calls) == 1:
            return 3, "worklist_refused " + cmd[cmd.index("--task-id") + 1]
        if len(calls) == 2:
            return _record(cmd, now, status="failed", provider_started_at=None, never_started_reason="capacity")
        return _record(cmd, now)

    result = _cycle(tmp_path, {"codex:a": _pool_row(now, used_pct=20)}, submit, now)
    assert len({cmd[cmd.index("--task-id") + 1] for cmd in calls}) == 3
    assert [d["item_id"] for d in result["dispatches"]] == ["last"]
    assert aw.load_queue(state) == [first, second] and _state(tmp_path)["totals"] == {"codex:a": 1}


def test_attempt_budget_leaves_time_for_receipt_even_on_a_long_list_of_refusals(tmp_path, monkeypatch):
    """Repeated refusals must not run the packaged timer into its service timeout."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    job = aw.enqueue_item(state, _writer(tmp_path))
    for idx in range(4):
        aw.enqueue_item(state, {**job, "item_id": f"more-{idx}"})
    spent = [0]
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=lambda: spent[0]))

    def slow(cmd):
        spent[0] += aw.DISPATCH_TIMEOUT_S
        return 3, "worklist_refused " + cmd[cmd.index("--task-id") + 1]

    _cycle(tmp_path, {"codex:a": _pool_row(now, used_pct=20)}, slow, now)
    assert spent[0] == 2 * aw.DISPATCH_TIMEOUT_S <= aw.TICK_BUDGET_S
    assert len(aw.load_queue(state)) == 5 and _state(tmp_path)["dispatches"] == {}


def test_lost_pre_admission_refusal_does_not_wedge_the_next_tick(tmp_path):
    """The pre-hold refusal record has its own ID and points back to the request that was refused."""
    now = dt.datetime.now(dt.UTC)
    aw.enqueue_item(tmp_path / "state", _writer(tmp_path))
    pools = {"codex:a": _pool_row(now, used_pct=30)}

    def lost(cmd):
        task = cmd[cmd.index("--task-id") + 1]
        aw.store.record_path("refusal").write_text(json.dumps(dict(
            task_id="refusal", run_nonce="a" * 32, schema_version=2, status="failed", requested_task_id=task,
            never_started_reason="capacity", finished_at=now.isoformat(), pid=None)))
        raise InterruptedError

    with pytest.raises(InterruptedError):
        _cycle(tmp_path, pools, lost, now)
    calls = []
    _cycle(tmp_path, pools, _capture_dispatch(calls, now=now), now)
    assert len(calls) == 1 and _state(tmp_path)["totals"] == {"codex:a": 1}


def _refuse(cmd, now, bucket=None, error=None):
    """What the dispatcher leaves: its marker, then a refusal record or, for a brief or option, its last stderr line."""
    task = cmd[cmd.index("--task-id") + 1]
    if bucket is None:
        return 2, f"worklist_refused {task}\ndispatcher: {error}"
    aw.store.record_path(f"refusal-{task}").write_text(json.dumps(dict(
        task_id=f"refusal-{task}", run_nonce="a" * 32, schema_version=2, status="failed", requested_task_id=task,
        never_started_reason=bucket, error=f"{bucket}: {error}", finished_at=now.isoformat(), pid=None)))
    return 2, f"worklist_refused {task}"


def _refusal_cycles(tmp_path, bucket, error, *, ticks=2):
    """Queue a refused job before valid ones; return the item tried first to last in each tick, and the notices."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    bad = aw.enqueue_item(state, _writer(tmp_path))
    for idx in range(ticks):
        aw.enqueue_item(state, {**bad, "item_id": f"good-{idx}", "max_duration_s": 60})
    tried, notices = [], []
    for idx in range(ticks):
        at = now + dt.timedelta(hours=idx)
        tried.append([])

        def dispatch(cmd, at=at):
            item = json.loads((state / "account_watch_state.json").read_text())["dispatches"]["codex:a"]["item_id"]
            tried[-1].append(item)
            return _refuse(cmd, at, bucket, error) if item == bad["item_id"] else _record(cmd, at)

        pools = {"codex:a": _pool_row(at, used_pct=20, hours_left=100 - idx)}
        _cycle(tmp_path, pools, dispatch, at, notify_fn=_capture_notice(notices))
    return bad, tried, [body for _, body in notices if "refused" in body or "failed" in body]


@pytest.mark.parametrize("bucket, error", [
    (None, "brief_path_missing: docs/gone.md absent at start, so it cannot be deleted"),
    (None, "invalid_agent_model"),
    ("route_eligibility", "task_card_unreadable: o/r#1: worklist requires an open issue"),
    ("route_eligibility", "model 'old' is retired in the model catalog (old); use new"),
    ("boundary_refusal", "push_gate_undeclared"),
])
def test_permanent_refusal_is_passed_over_for_the_week_while_later_jobs_start(tmp_path, capsys, bucket, error):
    """#2914 F7: the watch forgot a permanent refusal after each tick and tried the broken job first again."""
    bad, tried, notices = _refusal_cycles(tmp_path, bucket, error)
    assert tried == [[bad["item_id"], "good-0"], ["good-1"]]
    assert len(notices) == 1 and error in notices[0]
    assert aw.main(["--state-dir", str(tmp_path / "state"), "status"]) == 0
    [shown] = json.loads(capsys.readouterr().out)["permanent_refusals"]
    assert (shown["item_id"], shown["pool"]) == (bad["item_id"], "codex:a") and error in shown["reason"]


@pytest.mark.parametrize("bucket, error", [
    ("admission_capacity", "host is busy"),
    ("headroom", "model paused"),
    ("route_eligibility", "owned_path_overlap_refused: owned paths overlap live write tasks brief_fix"),
    ("route_eligibility", "task_card_dependency_refused: o/r#1 depends on o/r#2 (open); dispatch once they close"),
    ("route_eligibility", "task_card_unreadable: o/r#1: GitHub read failed"),
    ("route_eligibility", "placement_server_ineligible: peer: quarantined"),
    ("route_eligibility", "cannot read model catalog model_catalog.yaml: busy"),
    (None, "git fetch failed"),
    (None, "brief_base_unreadable: cannot inspect the planned Git tree"),
])
def test_transient_refusal_is_tried_again_on_the_next_tick(tmp_path, bucket, error):
    """A temporary cause recorded as permanent would lose the job for a whole week. Exit 2 is the same for both."""
    bad, tried, _ = _refusal_cycles(tmp_path, bucket, error)
    assert tried == [[bad["item_id"], "good-0"], [bad["item_id"], "good-1"]]
    assert not _state(tmp_path)["permanent_refusals"]


@pytest.mark.parametrize("change", ["reset", "requeued"])
def test_permanent_refusal_ends_with_the_window_or_the_queue_entry(tmp_path, change):
    """A skip that outlives its allowance window, or follows a repaired entry with the same ID, blocks good work."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    job = aw.enqueue_item(state, _writer(tmp_path))
    pools = {"codex:a": _pool_row(now, used_pct=20, hours_left=30)}
    _cycle(tmp_path, pools, lambda cmd: _refuse(cmd, now, "boundary_refusal", "push_gate_undeclared"), now)
    assert len(_state(tmp_path)["permanent_refusals"]) == 1
    if change == "reset":
        pools = {"codex:a": _pool_row(now, used_pct=20, hours_left=30 + 168)}
    else:
        aw.remove_item(state, job["item_id"])
        aw.enqueue_item(state, {**job, "created_at": (now + dt.timedelta(minutes=1)).isoformat()})
    calls = []
    _cycle(tmp_path, pools, _capture_dispatch(calls, now=now), now)
    assert len(calls) == 1 and _state(tmp_path)["permanent_refusals"] == {}


def test_late_permanent_refusal_is_kept_and_an_unsent_notice_is_tried_again(tmp_path):
    """A supervisor can refuse after the tick ended. Its reason, or a notice that failed once, must not be lost."""
    now = dt.datetime.now(dt.UTC)
    aw.enqueue_item(tmp_path / "state", _writer(tmp_path))
    pools = {"codex:a": _pool_row(now, used_pct=30, hours_left=100)}
    calls, notices = [], []

    def spawning(cmd):
        calls.append(cmd)
        return _record(cmd, now, status="spawning", provider_started_at=None)

    _cycle(tmp_path, pools, spawning, now)
    _record(calls[0], now, provider_started_at=None, provider_pgid=None, status="failed",
            never_started_reason="boundary_refusal", error="worker_filesystem_boundary: no bubblewrap")
    for notify in (lambda *_: False, _capture_notice(notices), _capture_notice(notices)):
        _cycle(tmp_path, pools, spawning, now, notify_fn=notify)
    assert len(calls) == 1
    assert len(notices) == 1 and "no bubblewrap" in notices[0][1]


def test_state_written_before_permanent_refusals_still_loads(tmp_path, capsys):
    """A state file of the previous release has no such field. The tick and ``status`` must not fail on it."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    aw.enqueue_item(state, _writer(tmp_path))
    aw._write_json(state, "account_watch_state.json", {"schema_version": aw.STATE_SCHEMA, "totals": {"codex:a": 4}})
    assert aw.main(["--state-dir", str(state), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["permanent_refusals"] == []
    calls = []
    _cycle(tmp_path, {"codex:a": _pool_row(now, used_pct=30)}, _capture_dispatch(calls, now=now), now)
    assert len(calls) == 1 and _state(tmp_path)["totals"] == {"codex:a": 5}


@pytest.mark.parametrize("stderr, kept", [
    ("dispatcher: brief header: note\ndispatcher: brief_sha256_mismatch\n", True),
    ("dispatcher: brief header: note\nprivate detail\n", False),
])
def test_refused_dispatch_keeps_only_the_dispatchers_last_line(monkeypatch, stderr, kept):
    """A refused brief leaves no record, so losing the cause makes it transient. Other stderr must stay out."""
    monkeypatch.setattr(aw.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        returncode=2, stdout="worklist_refused aw-1\n", stderr=stderr))
    assert _REAL_DISPATCH(["x"]) == (2, "worklist_refused aw-1" + ("\ndispatcher: brief_sha256_mismatch" if kept else ""))


@pytest.mark.parametrize("evidence, expected", [
    ({"provider_pgid": None}, "later"),
    ({"provider_pgid": None, "status": "cancelled"}, "later"),
    ({"provider_pgid": None, "status": "crashed"}, "later"),
    ({"provider_pgid": None, "status": "crashed", "server": "peer"}, None),
    ({"status": "cancelled"}, None),
    ({"status": "crashed", "returncode_reason": "spawn_process_missing", "pid": None}, "later"),
    ({"status": "crashed", "returncode_reason": "spawn_process_missing"}, None),
    ({}, None),
    ({"provider_pgid": 42}, None),
    ({"provider_pgid": None, "first_output_at": "seen"}, None),
])
def test_late_supervisor_refusal_needs_positive_proof_before_releasing_scope(tmp_path, evidence, expected):
    """A supervisor PID alone cannot tell a pre-provider refusal from a lost start."""
    now = dt.datetime.now(dt.UTC)
    state = tmp_path / "state"
    first = aw.enqueue_item(state, _writer(tmp_path))
    later = aw.enqueue_item(state, {**first, "item_id": "later"})
    pools = {"codex:a": _pool_row(now, used_pct=30)}
    calls = []

    def spawning(cmd):
        calls.append(cmd)
        return _record(cmd, now, status="spawning", provider_started_at=None)

    _cycle(tmp_path, pools, spawning, now)
    refusal = {} if "status" in evidence else {"status": "failed", "never_started_reason": "headroom"}
    _record(calls[0], now, provider_started_at=None, **{"pid": 11, **refusal, **evidence})
    report = _cycle(tmp_path, pools, _capture_dispatch(calls, now=now), now)
    assert [row["item_id"] for row in report["dispatches"]] == ([expected] if expected else [])
    assert aw.load_queue(state) == ([first] if expected else [first, later])
    assert len(calls) == (2 if expected else 1)


def test_timeout_stdout_keeps_nonce_but_never_copies_stderr(tmp_path, monkeypatch):
    """After an announced hold, communicate() may time out with byte output even in text mode."""
    import subprocess

    now = dt.datetime.now(dt.UTC)
    aw.enqueue_item(tmp_path / "state", _writer(tmp_path))

    def timed_out(cmd, **kwargs):
        task = cmd[cmd.index("--task-id") + 1]
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], output=f"{task}\n{'d' * 32}\n".encode(), stderr=b"private-error")

    monkeypatch.setattr(aw.subprocess, "run", timed_out)
    result = _cycle(tmp_path, {"codex:a": _pool_row(now, used_pct=20)}, _REAL_DISPATCH, now)
    state = _state(tmp_path)
    assert state["dispatches"]["codex:a"]["run_nonce"] == "d" * 32
    assert "private-error" not in json.dumps([result, state])


def test_verdict_change_sends_one_message_per_transition(tmp_path: Path) -> None:
    """AC-01/AC-02 defect class: a transient verdict change notifies before holding a full hour,
    a look in between fails to restart the hour, or returning to the last told verdict still alerts."""
    t0 = dt.datetime(2026, 12, 25, 17, 0, tzinfo=dt.UTC)
    sent: list[tuple[str, str, str]] = []

    def capture(recipient: str, body: str, key: str) -> bool:
        sent.append((recipient, body, key))
        return True

    def row_at(at: dt.datetime, *, burn: float, **extra: Any) -> dict[str, Any]:
        return {**_pool_row(at, hours_left=76.35, used_pct=18.0, burn=burn), **extra}

    def run(at: dt.datetime, row: dict[str, Any], *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        return aw.tick(
            budget=_budget(at, {"claude:b": row}),
            config=cfg or subscriptions.read_pace_config(),
            history_path=tmp_path / "absent.jsonl",
            state_dir=tmp_path / "state",
            now=at,
            dispatch_fn=pytest.fail,
            notify_fn=capture,
            coordinators=["claude-cto"],
        )

    def verdict_msgs() -> list[tuple[str, str, str]]:
        return [n for n in sent if "verdict changed" in n[1]]

    # First look seeds last_verdicts=ok without notifying.
    run(t0, row_at(t0, burn=1.05))
    assert not verdict_msgs()

    # AC-01: ok -> too_slow stays quiet for 50m, then notifies once at the full hour (60m).
    for step in range(1, 7):
        at = t0 + dt.timedelta(minutes=10 * step)
        run(at, row_at(at, burn=0.67))
        assert len(verdict_msgs()) == 0, step
    at_hour = t0 + dt.timedelta(minutes=70)
    r_confirm = run(at_hour, row_at(at_hour, burn=0.67))
    assert len(verdict_msgs()) == 1
    assert "claude:b verdict changed to too slow (31% would expire" in verdict_msgs()[0][1]
    assert any(n["kind"] == "waste" for n in r_confirm["notices_sent"])

    # Unchanged too_slow on next tick sends no duplicate.
    at_next = t0 + dt.timedelta(minutes=80)
    r_dup = run(at_next, row_at(at_next, burn=0.67))
    assert len(verdict_msgs()) == 1
    assert not any(n["kind"] == "waste" for n in r_dup["notices_sent"])

    # F1 regression: hitting 5-hour session cap keeps verdict too_slow with zero false transitions.
    at_cap = t0 + dt.timedelta(minutes=90)
    run(at_cap, row_at(at_cap, burn=0.67, status="near_cap", pace_reason="session_used_up",
                       burn_pct_per_hour=None, burn_3h_pct_per_hour=0.67))
    assert len(verdict_msgs()) == 1

    # AC-02: brief return to ok (<1h) then back to last told too_slow sends nothing, even an hour later.
    for step in range(10, 15):  # 40m of ok
        at = t0 + dt.timedelta(minutes=10 * step)
        run(at, row_at(at, burn=1.05))
    for step in range(15, 23):  # 70m back at too_slow
        at = t0 + dt.timedelta(minutes=10 * step)
        run(at, row_at(at, burn=0.67))
    assert len(verdict_msgs()) == 1

    # AC-01: a look in between with another verdict (or the old one) restarts the hour anew.
    for step in range(23, 28):  # 40m of too_fast
        at = t0 + dt.timedelta(minutes=10 * step)
        run(at, row_at(at, burn=4.0))
    at_break = t0 + dt.timedelta(minutes=280)
    run(at_break, row_at(at_break, burn=1.05))  # intervening ok resets too_fast timer
    for step in range(29, 35):  # 50m of too_fast from step 29 -> still under 1h
        at = t0 + dt.timedelta(minutes=10 * step)
        run(at, row_at(at, burn=4.0))
        assert len(verdict_msgs()) == 1, step
    at_fast = t0 + dt.timedelta(minutes=350)  # 60m uninterrupted too_fast
    run(at_fast, row_at(at_fast, burn=4.0))
    assert len(verdict_msgs()) == 2
    assert "claude:b verdict changed to too fast" in verdict_msgs()[1][1]

    # Setting override: pool_pace account_watch.verdict_hold_seconds controls the hold duration.
    short_cfg = copy.deepcopy(subscriptions.read_pace_config())
    short_cfg["account_watch"]["verdict_hold_seconds"] = 1200  # 20m
    for step in (36, 37):
        at = t0 + dt.timedelta(minutes=10 * step)
        run(at, row_at(at, burn=0.67), cfg=short_cfg)
        assert len(verdict_msgs()) == 2
    at_short = t0 + dt.timedelta(minutes=380)  # 20m elapsed
    run(at_short, row_at(at_short, burn=0.67), cfg=short_cfg)
    assert len(verdict_msgs()) == 3


def test_verdict_unknown_and_stale_readings_follow_gap_rule_without_sending_unknown(tmp_path: Path) -> None:
    """AC-03/AC-06 defect class: missing/stale/unknown readings confirm or reset a pending verdict,
    ignore a >30m gap, or send a separate verdict-changed-to-unknown letter."""
    t0 = dt.datetime(2026, 12, 26, 10, 0, tzinfo=dt.UTC)
    cfg = subscriptions.read_pace_config()

    def run_case(name: str, steps: list[tuple[int, str]]) -> tuple[list[tuple[str, str, str]], list[dict[str, Any]]]:
        sent: list[tuple[str, str, str]] = []
        reports: list[dict[str, Any]] = []
        state_dir = tmp_path / name
        for mins, kind in steps:
            at = t0 + dt.timedelta(minutes=mins)
            if kind == "snap_stale":
                budget = _budget(at, {"claude:b": _pool_row(at, hours_left=76.35, used_pct=18.0, burn=0.67)}, stale=True)
            elif kind == "missing_pool":
                budget = _budget(at, {})
            elif kind == "unknown":
                budget = _budget(at, {"claude:b": {**_pool_row(at, hours_left=76.35, used_pct=18.0, burn=1.05),
                                                   "stale": True, "status": "unknown"}})
            else:
                burn = 1.05 if kind == "ok" else 0.67
                budget = _budget(at, {"claude:b": _pool_row(at, hours_left=76.35, used_pct=18.0, burn=burn)})
            reports.append(aw.tick(
                budget=budget, config=cfg, history_path=tmp_path / "absent.jsonl", state_dir=state_dir,
                now=at, dispatch_fn=pytest.fail, notify_fn=_capture_notice(sent, with_key=True),
                coordinators=["claude-cto"],
            ))
        return sent, reports

    # Gap of exactly 30m (unknown at +20, snap_stale at +30, good at +40): hour continues and sends at +60.
    sent_30, _ = run_case("gap30", [
        (-10, "ok"), (0, "slow"), (10, "slow"), (20, "unknown"), (30, "snap_stale"),
        (40, "slow"), (50, "slow"), (60, "slow"),
    ])
    assert len([n for n in sent_30 if "verdict changed to too slow" in n[1]]) == 1

    # Stale reading right at the 60m mark neither confirms nor resets; next good reading at +70 confirms.
    sent_at_60, _ = run_case("stale-at-60", [
        (-10, "ok"), (0, "slow"), (10, "slow"), (20, "slow"), (30, "slow"), (40, "slow"), (50, "slow"),
        (60, "unknown"),
    ])
    assert not [n for n in sent_at_60 if "verdict changed" in n[1]]
    sent_after_60, _ = run_case("stale-at-60", [(70, "slow")])
    assert len([n for n in sent_after_60 if "verdict changed to too slow" in n[1]]) == 1

    # Gap of 40m (>30m) starts the hour anew at +50: silent through +100, sends at +110.
    sent_40, _ = run_case("gap40", [
        (-10, "ok"), (0, "slow"), (10, "slow"), (20, "unknown"), (30, "missing_pool"), (40, "unknown"),
        (50, "slow"), (60, "slow"), (70, "slow"), (80, "slow"), (90, "slow"), (100, "slow"),
    ])
    assert not [n for n in sent_40 if "verdict changed" in n[1]]
    sent_40_done, _ = run_case("gap40", [(110, "slow")])
    assert len([n for n in sent_40_done if "verdict changed to too slow" in n[1]]) == 1

    # Sustained unknown for 90m never sends a verdict-changed letter; existing stale_reading letter is unchanged (AC-06).
    sent_unk, _ = run_case("sustained-unknown", [(-10, "ok"), *((10 * i, "unknown") for i in range(10))])
    assert not [n for n in sent_unk if "verdict changed" in n[1]]
    assert len([n for n in sent_unk if "reading is stale or unknown" in n[1]]) == 1


def test_verdict_gap_is_measured_between_watch_looks_not_reading_timestamps(tmp_path: Path) -> None:
    """AC-03 defect class: measuring the 30m gap from meter_read_at instead of watch look times
    resets a slowly refreshed account that never missed >30m of watch looks, or fails to reset
    when the watch itself skipped >30m of looks."""
    t0 = dt.datetime(2026, 12, 27, 10, 0, tzinfo=dt.UTC)
    cfg = subscriptions.read_pace_config()

    def run_looks(name: str, looks: list[tuple[int, int, float]]) -> list[tuple[str, str, str]]:
        """Each tuple is (look_minute, meter_read_minute, burn)."""
        sent: list[tuple[str, str, str]] = []
        state_dir = tmp_path / name
        for look_m, read_m, burn in looks:
            at = t0 + dt.timedelta(minutes=look_m)
            row = {
                **_pool_row(at, hours_left=76.35, used_pct=18.0, burn=burn),
                "meter_read_at": aw._utc(t0 + dt.timedelta(minutes=read_m)),
            }
            aw.tick(
                budget=_budget(at, {"claude:b": row}), config=cfg, history_path=tmp_path / "absent.jsonl",
                state_dir=state_dir, now=at, dispatch_fn=pytest.fail,
                notify_fn=_capture_notice(sent, with_key=True), coordinators=["claude-cto"],
            )
        return [n for n in sent if "verdict changed to too slow" in n[1]]

    # Look gap is 25m (<=30m) from +10 to +35 even though meter_read_at jumps 35m (0 -> +35):
    # hold continues from 0 and confirms at +60.
    assert len(run_looks("slow-reading-refresh", [
        (-10, -10, 1.05),
        (0, 0, 0.67),
        (10, 0, 0.67),    # same reading, 10m old (<15m stale bound)
        (35, 35, 0.67),   # reading jumped 35m (>30m), but watch look gap is 25m (<=30m)
        (45, 35, 0.67),
        (60, 50, 0.67),
    ])) == 1

    # Opposite: watch look gap is 40m (>30m) from +10 to +50 even though meter_read_at only moved 30m (+10 -> +40):
    # hold restarts at +50, so +60..+100 stay silent and +110 confirms.
    assert run_looks("watch-look-gap", [
        (-10, -10, 1.05),
        (0, 0, 0.67),
        (10, 10, 0.67),
        (50, 40, 0.67),   # look gap 40m (>30m) restarts hold despite 30m reading delta
        (60, 50, 0.67),
        (80, 70, 0.67),
        (100, 90, 0.67),
    ]) == []
    assert len(run_looks("watch-look-gap", [(110, 100, 0.67)])) == 1


def test_verdict_delivery_retry_preserves_key_and_pre_change_state_is_silent(tmp_path: Path) -> None:
    """AC-04/AC-05 defect class: pre-change state alerts on the first look, failed delivery changes
    key or loses a recipient on retry, midnight crossing breaks elapsed time, or corrupt state/config fails open."""
    state_dir = tmp_path / "state"
    cfg = subscriptions.read_pace_config()
    # AC-05: pre-change state file (no verdict_pending, including a legacy "unknown" last_verdict).
    aw._write_json(state_dir, "account_watch_state.json", {
        "schema_version": aw.STATE_SCHEMA,
        "notices": {},
        "last_verdicts": {"claude:b": "ok", "codex:b": "unknown"},
        "verdict_seq": {"claude:b": 2},
    })
    start = dt.datetime(2026, 12, 30, 23, 20, tzinfo=dt.UTC)

    def tick_at(at: dt.datetime, notify: aw.NotifyFn, *, config: Any = cfg, pools: dict[str, Any] | None = None) -> dict[str, Any]:
        rows = pools if pools is not None else {
            "claude:b": _pool_row(at, hours_left=76.35, used_pct=18.0, burn=0.67),
            "codex:b": _pool_row(at, hours_left=76.35, used_pct=18.0, burn=0.67),
        }
        return aw.tick(
            budget=_budget(at, rows), config=config, history_path=tmp_path / "absent.jsonl",
            state_dir=state_dir, now=at, dispatch_fn=pytest.fail, notify_fn=notify,
            coordinators=["claude-cto", "claude-infra"],
        )

    # First look after loading pre-change state sends nothing, and ticks cross UTC midnight cleanly.
    attempts: list[tuple[str, str, str]] = []
    for step in range(6):  # 23:20..00:10Z (0..50m)
        tick_at(start + dt.timedelta(minutes=10 * step), _capture_notice(attempts, with_key=True))
    assert not [a for a in attempts if "verdict changed" in a[1]]

    # AC-04 at 00:20Z (60m past midnight): both recipients fail -> retried at 00:30Z with exact same keys;
    # partial delivery (cto succeeds, infra fails) -> 00:40Z retries only infra with the same key.
    verdict_calls: list[tuple[str, str]] = []

    def fail_all(recipient: str, body: str, key: str) -> bool:
        if "verdict changed" in body and "claude:b" in body:
            verdict_calls.append((recipient, key))
            return False
        return True

    def cto_only(recipient: str, body: str, key: str) -> bool:
        if "verdict changed" in body and "claude:b" in body:
            verdict_calls.append((recipient, key))
            return recipient == "claude-cto"
        return True

    def succeed_all(recipient: str, body: str, key: str) -> bool:
        if "verdict changed" in body and "claude:b" in body:
            verdict_calls.append((recipient, key))
        return True

    tick_at(start + dt.timedelta(minutes=60), fail_all)
    tick_at(start + dt.timedelta(minutes=70), cto_only)
    tick_at(start + dt.timedelta(minutes=80), succeed_all)
    tick_at(start + dt.timedelta(minutes=90), succeed_all)

    cto_keys = [k for r, k in verdict_calls if r == "claude-cto"]
    infra_keys = [k for r, k in verdict_calls if r == "claude-infra"]
    assert len(cto_keys) == 2 and cto_keys[0] == cto_keys[1]
    assert len(infra_keys) == 3 and len(set(infra_keys)) == 1
    assert _state(tmp_path)["verdict_seq"]["claude:b"] == 3
    assert _state(tmp_path)["last_verdicts"]["claude:b"] == "too_slow"
    assert "claude:b" not in _state(tmp_path).get("verdict_pending", {})

    # Corrupt pending entry (future seen_at / bad shape) and refused/invalid config fail safe (no false alert).
    bad_dir = tmp_path / "bad-state"
    aw._write_json(bad_dir, "account_watch_state.json", {
        "schema_version": aw.STATE_SCHEMA,
        "last_verdicts": {"claude:b": "ok"},
        "verdict_pending": {"claude:b": {"verdict": "too_slow", "since": "2026-12-30T20:00:00Z", "seen_at": "2026-12-31T05:00:00Z"}},
    })
    bad_sent: list[tuple[str, str]] = []
    for bad_cfg in (None, {**cfg, "account_watch": {"enabled": True, "verdict_hold_seconds": 0}}, cfg):
        aw.tick(
            budget=_budget(start, {"claude:b": _pool_row(start, hours_left=76.35, used_pct=18.0, burn=0.67)}),
            config=bad_cfg, history_path=tmp_path / "absent.jsonl", state_dir=bad_dir,
            now=start, dispatch_fn=pytest.fail, notify_fn=_capture_notice(bad_sent), coordinators=["claude-cto"],
        )
    assert not [m for m in bad_sent if "verdict changed" in m[1]]



def test_tick_reads_the_six_hours_of_the_forecast_and_not_the_whole_history(tmp_path: Path, monkeypatch) -> None:
    """Faults: each run parses a history that nobody prunes, or its tail ends before the oldest reading of the burn."""
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.UTC)
    reset = now + dt.timedelta(hours=60)
    lines = []
    for minute in range(3 * 24 * 60, -1, -1):  # one sample a minute; used rises in the first of the last six hours only
        at = aw._utc(now - dt.timedelta(minutes=minute))
        used = 40.0 if minute > 360 else 40.0 + min(360 - minute, 60) / 10
        lines.append(json.dumps({
            "provider": "claude", "slot": "claude:a", "window": "weekly", "observed_at": at, "source_observed_at": at,
            "used_percent": used, "resets_at": aw._utc(reset), "status": "known", "reason": None,
        }) + "\n")
    history = tmp_path / "samples.jsonl"
    history.write_text("".join(lines), encoding="utf-8")
    parsed: list[object] = []
    validate = aw.quota_history._validate
    monkeypatch.setattr(aw.quota_history, "_validate", lambda row: parsed.append(row) or validate(row))
    monkeypatch.setattr(aw.quota_history, "_TAIL_BYTES", 16 * 1024, raising=False)  # about an hour of these samples
    report = aw.tick(
        budget=_budget(now, {"claude:a": _pool_row(now, used_pct=46.0, hours_left=60.0, burn=9.0, in_flight=1)}),
        config=subscriptions.read_pace_config(), history_path=history, state_dir=tmp_path / "state", now=now,
        dry_run=True, notify_fn=lambda _r, _b, _k: True,
    )
    assert report["pools"]["claude:a"]["effective_burn_pct_per_hour"] == 1.0
    assert len(parsed) < len(lines) / 2
