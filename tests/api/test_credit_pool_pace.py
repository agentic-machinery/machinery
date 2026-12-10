"""Prepaid API credit pools read their spend from dispatch task records (#2471)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.api import subscriptions
from lu_machinery.dispatcher import pool_pace

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
# The plan renews on 2026-12-20: the cycle runs 2026-11-21T00:00Z to 2026-12-21T00:00Z.
SNAPSHOT = {"generated_at": "2026-12-10T12:00:00Z", "providers": [{"accounts": [
    {"account": account, "plan": {"status": "ok", "next_renewal_on": "2026-12-20"}}
    for account in ("Codex a", "Claude b")]}]}
CYCLE_END = datetime(2026, 12, 21, tzinfo=UTC)
CODEX_USAGE = {"input_tokens": 1_000_000, "cached_input_tokens": 200_000, "output_tokens": 100_000}  # $2.62 on Sol
# Opus 5.5: $0.40 input, $0.50 5-minute and $0.80 1-hour cache writes, $0.20 cache reads, $1.00 output.
CLAUDE_USAGE = {"input_tokens": 100_000, "cache_creation_input_tokens": 200_000, "cache_read_input_tokens": 1_000_000,
                "output_tokens": 50_000, "cache_creation": {"ephemeral_1h_input_tokens": 100_000}}


def _config(tmp_path: Path, **pools: dict) -> dict:
    path = tmp_path / "pool_pace.yaml"
    path.write_text(json.dumps({"schema_version": "pool-pace.v1", "credit_pools": pools}), encoding="utf-8")
    return subscriptions.read_pace_config(path)


def _pool(account: str, route: dict | None, reading: str | None = "dispatch_estimate", **overrides) -> dict:
    return {"account": account, "use": "api_batch", "route": route, "enabled": True, "amount": 200, "unit": "USD",
            "reading": reading, "renewal_anchor": None, **overrides}


def _run(tasks: Path, name: str, started: datetime, **fields) -> None:
    record = {"schema_version": 2, "task_id": name, "run_nonce": f"nonce-{name}", "status": "done",
              "agent": "codex", "codex_account": "api", "model": "gpt-6.2-sol", "usage": CODEX_USAGE,
              "started_at": started.isoformat(), **fields}
    (tasks / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.fixture
def tasks(tmp_path: Path) -> Path:
    directory = tmp_path / "tasks"
    (directory / "archive").mkdir(parents=True)
    return directory


def test_pool_with_api_key_dispatches_reports_route_and_spend(tmp_path, tasks):
    """Defect class: a credit pool spent by API-key dispatches still reads route null or spend unknown."""
    config = _config(tmp_path, **{
        "codex:a:api_credit": _pool("Codex a", {"agent": "codex", "account": "api"}),
        "claude:b:api_credit": _pool("Claude b", {"agent": "claude", "account": "szb"}),
    })
    _run(tasks, "sol", NOW - timedelta(hours=2), codex_account="a-api")  # the alias of api
    _run(tasks / "archive", "sol", NOW - timedelta(hours=2), codex_account="a-api")  # the same run, archived
    _run(tasks, "subscription", NOW - timedelta(hours=1), codex_account="sub")  # another route
    _run(tasks, "opus", NOW - timedelta(hours=3), agent="claude", claude_account="szb", codex_account=None,
         model="claude-opus-5-5", usage=CLAUDE_USAGE)

    pools = subscriptions.credit_pool_statuses(SNAPSHOT, config, now=NOW, tasks=tasks)

    codex, claude = pools["codex:a:api_credit"], pools["claude:b:api_credit"]
    assert codex["route"] == {"agent": "codex", "account": "api"}
    assert claude["route"] == {"agent": "claude", "account": "szb"}
    assert codex["usage_usd"] == pytest.approx(2.62) and codex["balance"] == pytest.approx(197.38)
    assert claude["usage_usd"] == pytest.approx(2.90) and claude["balance"] == pytest.approx(197.10)
    assert codex["unpriced_runs"] == claude["unpriced_runs"] == 0
    assert codex["unmeasured"] == [] and codex["status"] == "cool"
    assert codex["target_at"] == "2026-12-21T00:00:00Z"


def test_spend_counts_only_this_cycle_and_names_unpriced_runs(tmp_path, tasks):
    """Defect class: last cycle's spend lowers this cycle's balance, or an unpriced run silently reads as free."""
    config = _config(tmp_path, **{"codex:a:api_credit": _pool("Codex a", {"agent": "codex", "account": "api"})})
    _run(tasks, "last-cycle", datetime(2026, 11, 20, 23, 0, tzinfo=UTC))
    _run(tasks, "this-cycle", datetime(2026, 11, 21, 1, 0, tzinfo=UTC))
    _run(tasks, "running", NOW - timedelta(minutes=5), status="running", usage=None)
    _run(tasks, "refused", NOW - timedelta(minutes=5), status="failed", usage=None, never_started_reason="fixture")

    pool = subscriptions.credit_pool_statuses(SNAPSHOT, config, now=NOW, tasks=tasks)["codex:a:api_credit"]

    assert pool["usage_usd"] == pytest.approx(2.62)
    assert pool["unpriced_runs"] == 1


@pytest.mark.parametrize(("runs_last_day", "reason"), [(0, "expiring_unspent"), (60, "on_target")])
def test_pool_behind_its_renewal_raises_expiring_unspent(tmp_path, tasks, runs_last_day, reason):
    """Defect class: a pool whose recent burn cannot spend it before renewal raises no signal (or one on pace does)."""
    config = _config(tmp_path, **{"codex:a:api_credit": _pool("Codex a", {"agent": "codex", "account": "api"})})
    _run(tasks, "early", datetime(2026, 11, 22, tzinfo=UTC))
    for index in range(runs_last_day):
        _run(tasks, f"recent-{index}", NOW - timedelta(minutes=10 + index))

    pool = subscriptions.credit_pool_statuses(SNAPSHOT, config, now=NOW, tasks=tasks)["codex:a:api_credit"]

    required = 100.0 / ((CYCLE_END - NOW).total_seconds() / 3600.0)
    assert pool["status"] == "cool" and pool["pace_reason"] == reason
    assert pool["required_burn_pct_per_hour"] == pytest.approx(required)
    assert (pool["pace_deficit_pct_per_hour"] > 0) is (reason == "expiring_unspent")


def test_expiring_unspent_gauge_follows_the_verdict(monkeypatch, tmp_path):
    """Defect class: the alert gauge stays 0 for a pool the routing budget reports as expiring unspent."""
    verdicts = {"x:api_credit": {"status": "cool", "pace_reason": "expiring_unspent", "unmeasured": []},
                "y:api_credit": {"status": "cool", "pace_reason": "on_target", "unmeasured": []},
                "z:api_credit": {"status": "unknown", "pace_reason": "unmeasured", "unmeasured": ["balance"]}}
    monkeypatch.setattr(subscriptions, "credit_pool_statuses", lambda *args, **kwargs: verdicts)
    collector = subscriptions.PoolPaceCollector(snapshot=lambda: {}, config=lambda: None)
    family = next(f for f in collector.collect() if f.name == "monitor_credit_pool_expiring_unspent")

    assert {sample.labels["pool"]: sample.value for sample in family.samples} == {"x:api_credit": 1.0,
                                                                                 "y:api_credit": 0.0}


def test_unreadable_task_store_leaves_balance_unmeasured(tmp_path):
    """Defect class: a task store that cannot be read reports the whole grant as unspent balance."""
    config = _config(tmp_path, **{"codex:a:api_credit": _pool("Codex a", {"agent": "codex", "account": "api"})})

    pool = subscriptions.credit_pool_statuses(SNAPSHOT, config, now=NOW, tasks=tmp_path / "missing")["codex:a:api_credit"]

    assert pool["balance"] is None and "balance" in pool["unmeasured"] and pool["status"] == "unknown"


@pytest.mark.parametrize("pool", [
    _pool("Codex a", {"agent": "codex", "account": "api"}, reading=None),  # a route without a spend source
    _pool("Codex a", None),  # an estimate without a route
    _pool("Codex a", {"agent": "codex", "account": "api"}, amount=None),  # nothing to subtract the spend from
    _pool("Codex a", {"agent": "codex", "account": "sub"}, unit="credits"),  # USD prices against credits
])
def test_pace_file_refuses_an_inconsistent_estimate_pool(tmp_path, pool):
    """Defect class: an api_batch pool gains a route with no estimate, or an estimate that cannot be computed."""
    with pytest.raises(subscriptions.PaceConfigError):
        _config(tmp_path, **{"codex:a:api_credit": pool})


def test_dispatcher_never_routes_to_an_api_batch_pool_with_a_route(tmp_path, tasks):
    """Defect class: naming an estimate route on an API credit pool makes unpinned dispatches spend it."""
    config = _config(tmp_path, **{"codex:a:api_credit": _pool("Codex a", {"agent": "codex", "account": "api"})})
    _run(tasks, "early", datetime(2026, 11, 22, tzinfo=UTC))
    credit_pools = subscriptions.credit_pool_statuses(SNAPSHOT, config, now=NOW, tasks=tasks)
    assert credit_pools["codex:a:api_credit"]["pace_deficit_pct_per_hour"] > 0
    budget = {"generated_at": "2026-12-10T12:00:00Z", "pools": {}, "credit_pools": credit_pools}

    record = pool_pace.choose("codex", "sub", budget, lambda label: None, now=NOW)

    assert record["chosen"] == "sub" and "api" not in record["candidates"]


def test_shipped_pace_file_estimates_both_codex_api_pools():
    """Defect class: the shipped pace file leaves the Codex API credit pools with no route or spend source."""
    pools = subscriptions.read_pace_config()["credit_pools"]

    assert pools["codex:a:api_credit"]["route"] == {"agent": "codex", "account": "api"}
    assert pools["codex:b:api_credit"]["route"] == {"agent": "codex", "account": "b-api"}
    assert {pools[pool]["reading"] for pool in ("codex:a:api_credit", "codex:b:api_credit")} == {"dispatch_estimate"}
