"""Reproduce prepaid Claude spend and restart behavior from settled task records."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.api import subscriptions
from lu_machinery.fleet import prepaid_status

_POOL = "claude:b:api_credit"
_ROUTE = ("claude", "szb")


@pytest.fixture
def credit_store(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    renewal = (now + timedelta(days=10)).date().isoformat()
    snapshot = {"providers": [{"accounts": [{"account": "Claude b", "plan": {
        "status": "ok", "renews_on": renewal, "next_renewal_on": renewal,
    }}]}]}
    config = subscriptions.read_pace_config()
    return tasks, now, snapshot, config


def _write_run(tasks, now, *, model="claude-opus-5-5", mode="read-only", usage):
    (tasks / "run.json").write_text(json.dumps({
        "task_id": "run", "status": "done", "agent": "claude", "claude_account": "szb",
        "model": model, "mode": mode, "started_at": (now - timedelta(hours=2)).isoformat(),
        "finished_at": (now - timedelta(hours=1)).isoformat(), "usage": usage,
    }), encoding="utf-8")


@pytest.mark.parametrize("reported_cost", [True, False], ids=["provider-total", "per-model-cost"])
def test_fully_covered_advised_run_is_priced_for_both_models(credit_store, reported_cost):
    """Defect class: complete auxiliary costs are dropped or make an exact total look partial."""
    tasks, now, _, _ = credit_store
    usage = {
        "input_tokens": 1_000_000, "output_tokens": 100_000,
        "modelUsage": {"claude-sonnet-5-5": {"costUSD": 3.0}, "claude-opus-5-5": {"costUSD": 6.0}},
    }
    if reported_cost:
        usage["total_cost_usd"] = 9.0
    _write_run(tasks, now, model="claude-sonnet-5-5", mode="workspace-write", usage=usage)
    starts = {_ROUTE: (now - timedelta(days=1)).date()}
    assert prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)[_ROUTE] == (9, False)


def test_one_exact_credit_read_measures_burn_after_restart(credit_store, monkeypatch):
    """Defect class: an exact pool loses its expiry signal whenever the process forgets its readings."""
    tasks, now, snapshot, config = credit_store
    _write_run(tasks, now, usage={"input_tokens": 1_000_000, "output_tokens": 100_000})
    readings = subscriptions.PaceReadings()
    subscriptions.credit_pool_statuses(snapshot, config, now=now - timedelta(hours=2), readings=readings, tasks=tasks)
    existing = subscriptions.credit_pool_statuses(snapshot, config, now=now, readings=readings, tasks=tasks)[_POOL]
    monkeypatch.setattr(prepaid_status, "_last_credit_runs", ("", {}))
    restarted = subscriptions.credit_pool_statuses(snapshot, config, now=now, readings=subscriptions.PaceReadings(),
                                                   tasks=tasks)[_POOL]
    assert restarted["burn_pct_per_hour"] == existing["burn_pct_per_hour"]
    start, _ = subscriptions._credit_cycle(snapshot["providers"][0]["accounts"][0]["plan"], None, now)
    elapsed_hours = (now - start).total_seconds() / 3600
    assert restarted["burn_pct_per_hour"] == pytest.approx(100 * 6 / (elapsed_hours * 194))
    assert restarted["pace_reason"] == "credit_expiring_unspent"
    assert restarted["pace_deficit_pct_per_hour"] > 0
