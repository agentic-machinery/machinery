"""Tests for /api/state/routing-budget."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import claude_account_usage, state_helpers, state_router
from lu_machinery.api import subscription_usage as subscription_usage_mod
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.fleet import prepaid_status, reset_reserve
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.telemetry.cost_report import CostRecord
from tests.wait_helpers import wait_until


@pytest.fixture(autouse=True)
def _isolate_routing_budget_test_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    boundary = tmp_path.resolve()

    def inside_git(path: Path) -> bool:
        resolved = path.resolve()
        if resolved.is_relative_to(boundary):
            return any(
                claude_account_usage._git_tree(directory)
                for directory in (resolved, *resolved.parents)
                if directory.is_relative_to(boundary)
            )
        return any(claude_account_usage._git_tree(directory) for directory in (resolved, *resolved.parents))

    def no_provider(directory: int, account: str) -> None:
        raise claude_account_usage.ClaudeAccountRefused("claude_account_identity_unavailable")

    state_helpers.cache_invalidate()
    claude_account_usage._reset_for_tests()
    monkeypatch.setattr(claude_account_usage, "_private_usage", lambda: SimpleNamespace(prove_claude_owner=no_provider))
    monkeypatch.setattr(claude_account_usage, "_inside_git", inside_git)
    # These tests stand in for the Monitor scheduler, the only prober (#12542).
    monkeypatch.setattr(claude_account_usage, "_is_probe_owner", lambda: True)
    observations = reset_reserve.ResetObservations()
    monkeypatch.setattr(state_router, "RESET_OBSERVATIONS", observations)
    monkeypatch.setattr(reset_reserve, "RESET_OBSERVATIONS", observations)
    yield
    state_helpers.cache_invalidate()
    claude_account_usage._reset_for_tests()


def _write_budget_config(tmp_path: Path) -> Path:
    path = tmp_path / "agent_budgets.yaml"
    path.write_text(
        """
claude:
  interactive:
    weekly_cap_usd: 460
    promo_through: "2026-07-13"
    promo_weekly_cap_usd: 690
  agentic_pool:
    monthly_cap_usd: 200
    starts_on: "2026-06-15"
codex:
  weekly_cap_usd: 1000
gemini:
  weekly_cap_usd: 500
kimi:
""".lstrip(),
        encoding="utf-8",
    )
    return path


def _record(agent: str, cost_usd: float, mtime: datetime) -> CostRecord:
    return CostRecord(
        path=Path("fixture-meta.json"),
        level="a1",
        slug="fixture",
        phase="write",
        agent=agent,
        model="fixture-model",
        model_source="stored",
        ok=True,
        timestamp=mtime.isoformat(),
        mtime=mtime,
        prompt_chars=1,
        response_chars=1,
        prompt_tokens_est=1,
        response_tokens_est=1,
        prompt_tokens_source="stored",
        response_tokens_source="stored",
        rate_model="fixture-model",
        used_default_rate=False,
        cost_usd_est=cost_usd,
    )


def _empty_runtime(agent: str, **_kwargs) -> dict:
    return {
        "source": "agent_runtime_jsonl",
        "window_s": 300,
        "ok": 0,
        "error": 0,
        "rate_limited": 0,
        "timeout": 0,
        "other": 0,
        "total": 0,
        "last_outcome_at": None,
        "last_rate_limited_at": None,
        "models_rate_limited": [],
        "headroom_blocked": False,
        "headroom_reason": "",
    }


def _empty_fleet_burn(agent: str, **_kwargs) -> dict:
    empty_counts = {"ok": 0, "error": 0, "rate_limited": 0, "timeout": 0, "other": 0, "total": 0}
    return {
        "source": "agent_runtime_jsonl",
        "agent": agent,
        "windows": {
            "5h": {"window_s": 18000, "counts": dict(empty_counts), "hours": 0.0},
            "7d": {"window_s": 604800, "counts": dict(empty_counts), "hours": 0.0},
            "30d": {"window_s": 2592000, "counts": dict(empty_counts), "hours": 0.0},
        },
    }


def _mock_cursor_lane(*, auto_pct: float | None = None, api_pct: float = 20.0, login: str = "authenticated") -> dict:
    if login == "NEED_LOGIN":
        return {
            "lane": "cursor",
            "login_state": "NEED_LOGIN",
            "probe_state": "NEED_LOGIN",
            "is_authenticated": False,
            "status": "need_login",
            "provider_windows": {
                "auto": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
                "api": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
            },
            "fetched_at": "2026-05-13T20:30:00Z",
        }
    if auto_pct is None:
        return {
            "lane": "cursor",
            "login_state": "authenticated",
            "probe_state": "NEED_PROBE",
            "is_authenticated": True,
            "status": "unknown",
            "provider_windows": {
                "auto": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
                "api": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
            },
            "fetched_at": "2026-05-13T20:30:00Z",
        }
    return {
        "lane": "cursor",
        "login_state": "authenticated",
        "probe_state": "healthy",
        "is_authenticated": True,
        "status": "cool",
        "primary_used_pct": auto_pct,
        "tertiary_used_pct": api_pct,
        "provider_windows": {
            "auto": {
                "window": "monthly",
                "label": "Auto",
                "used_pct": auto_pct,
                "remaining_pct": 100.0 - auto_pct,
                "resets_at": "2026-08-01T09:58:38Z",
            },
            "api": {
                "window": "monthly",
                "label": "API",
                "used_pct": api_pct,
                "remaining_pct": 100.0 - api_pct,
                "resets_at": "2026-08-01T09:58:38Z",
            },
        },
        "weekly_resets_at": "2026-08-01T09:58:38Z",
        "fetched_at": "2026-05-13T20:30:00Z",
        "source": "cursor_native",
    }


def _configure(monkeypatch, tmp_path: Path, records: list[CostRecord]) -> None:
    budget_path = _write_budget_config(tmp_path)
    # The producer's runtime plane defaults to the shared checkout's ``batch_state``. Pin it to a
    # fixture checkout whose lane-health scan runs over an empty tasks directory (observed idle,
    # so healthy): never the host's live tasks and rate limits, and never an unscannable plane
    # whose unknown health would fail the reserve's health precondition (#9740 A1).
    shared_checkout = tmp_path / "shared-checkout"
    (shared_checkout / "batch_state" / "tasks").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_router, "state_root", lambda *_args, **_kwargs: shared_checkout)
    monkeypatch.setattr(
        state_router,
        "_load_agent_budgets",
        lambda budget_config_path=None: state_router._read_agent_budgets_file(budget_path),
    )
    monkeypatch.setattr(state_router, "load_cost_records", lambda **_kwargs: records)

    def _mock_cb(provider: str) -> dict | None:
        spent = sum(r.cost_usd_est for r in records if r.agent.startswith(provider))
        is_promo = provider == "claude" and any(r.mtime and r.mtime.date() <= date(2026, 7, 13) for r in records)
        caps = {"claude": 690.0 if is_promo else 460.0, "codex": 1000.0, "gemini": 500.0}
        cap = caps.get(provider)
        if cap and spent > 0:
            pct = round((spent / cap) * 100, 1)
            is_def = pct >= 75.0
            return {
                "lane": provider,
                "primary_used_pct": pct,
                "weekly_used_pct": pct,
                "monthly_cap_usd": None,
                "monthly_used_usd": None,
                "weekly_resets_at": "2026-05-18T00:00:00Z",
                "weekly_pace_delta_pct": 10.0 if is_def else -10.0,
                "will_last_to_reset": not is_def,
                "pace_summary": f"{pct}% used",
                "source": "codexbar",
                "fetched_at": "2026-05-13T20:30:00Z",
                "stale": False,
                "age_s": 0.0,
            }
        return None

    monkeypatch.setattr(state_router, "get_provider_usage_data", _mock_cb)
    monkeypatch.setattr(state_router, "get_cursor_lane_usage", lambda **kwargs: _mock_cursor_lane())
    monkeypatch.setattr(
        state_router,
        "get_api_account_data",
        lambda provider: {
            "kind": "prepaid_credits",
            "probe_state": "NEED_PROBE",
            "fetched_at": None,
            **({"local_only": True} if provider == "deepseek" else {}),
        },
    )
    monkeypatch.setattr(state_router, "summarize_fleet_burn", _empty_fleet_burn)
    monkeypatch.setattr(state_router, "summarize_lane_runtime", _empty_runtime)
    monkeypatch.setattr(
        state_router,
        "persist_provider_snapshot",
        lambda lane, snapshot: {"trend": "flat", "samples": 1},
    )
    monkeypatch.setattr(
        state_router.delegate_api,
        "list_delegate_tasks",
        lambda **_kwargs: {"tasks": []},
    )


# Frozen key sets for the dispatch payload the routing page renders.
# A new or removed key is a shape change and must fail here.
_ROUTING_BUDGET_TOP_LEVEL_KEYS = frozenset(
    {
        "generated_at",
        "agents",
        "reset_reserve",
        "api_accounts",
        "codex_api_credit",
        # Neon Gemini API credit per Google AI plan account (owner order 2026-12-10).
        "gemini_api_credit",
        "in_flight",
        "recommendation",
        "diagnostics",
        "ranked_by_headroom",
        "transport",
        # Per-account Claude view (#10630); additive, display only.
        "claude_accounts",
        "preferred_claude_account",
        # The unpinned dispatch pick's reason (#2216): why the preferred account is named, or none.
        "preferred_claude_account_reason",
        # Per-account Codex view (#12696). ``agents.codex`` stays account a.
        "codex_accounts",
        # One pool view (#1754): per-pool verdict, pace, resets and per-account in-flight.
        "pools",
        "unattributed_in_flight",
        # Prepaid credit pools of the pace file: reported and alerted, routed only by a dispatch-use route.
        "credit_pools",
    }
)
_ROUTING_BUDGET_RECOMMENDATION_KEYS = frozenset(
    {
        "primary_agent_for_code",
        "reason_code",
    }
)
_ROUTING_BUDGET_DIAGNOSTIC_KEYS = frozenset(
    {
        "records_loaded",
        "missing_cost_records",
        "window_start",
        "stale",
        "data_age_s",
        "stale_threshold_s",
        "reset_imminent_hours",
        "codexbar_data_available",
        "codexbar_freshness",
        "codexbar_max_age_s",
        "fresh_codexbar_requested",
        "fresh_codexbar_blocking",
        "runtime_data_available",
        "runtime_usage_records_7d",
        "budget_ledger_empty",
        "usage_sources",
        "fleet_burn_available",
        "notebook_report_available",
        "notebook_report_max_age_s",
    }
)
_ROUTING_BUDGET_USAGE_SOURCE_KEYS = frozenset(
    {
        "allotment",
        "burn_rate_limit",
        "fleet_burn",
    }
)


def test_routing_budget_shape_lock(monkeypatch, tmp_path):
    """The routing page depends on this key set. Do not add or drop keys."""
    _configure(monkeypatch, tmp_path, [])
    monkeypatch.setattr(subscription_usage_mod, "_last_good_data", {})
    monkeypatch.setattr(subscription_usage_mod, "_last_failure_data", {})
    assert subscription_usage_mod._record_probe_result("codex:b", {"weekly_used_pct": 21.0})
    # A partial failure beside retained capacity cannot be treated as a successful read.
    monkeypatch.setitem(subscription_usage_mod._last_failure_data, "codex:b", {"failure_code": 401})
    ctx = fixture_context(tmp_path)
    # An observable tasks directory publishes measured counts. A missing
    # directory stays null (unknown load), which the page treats as empty.
    (ctx.roots.batch_state_dir / "tasks").mkdir(parents=True, exist_ok=True)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(state_router.router, prefix="/api/state")

    response = TestClient(app).get("/api/state/routing-budget")

    assert response.status_code == 200
    data = response.json()
    assert set(data) == _ROUTING_BUDGET_TOP_LEVEL_KEYS
    assert set(data["recommendation"]) == _ROUTING_BUDGET_RECOMMENDATION_KEYS
    assert set(data["diagnostics"]) == _ROUTING_BUDGET_DIAGNOSTIC_KEYS
    assert set(data["diagnostics"]["usage_sources"]) == _ROUTING_BUDGET_USAGE_SOURCE_KEYS
    assert data["transport"] == "dispatch"
    assert isinstance(data["agents"], dict)
    assert isinstance(data["api_accounts"], dict)
    assert isinstance(data["ranked_by_headroom"], list)
    assert isinstance(data["in_flight"], dict)
    assert all(isinstance(count, int) for count in data["in_flight"].values())
    assert set(data["codex_accounts"]) == {"codex:a", "codex:b"}
    for row in data["codex_accounts"].values():
        assert row["eligible"] is False
        assert row["codexbar"]["last_failure_at"] is None
        assert row["codexbar"]["failure_kind"] == "unavailable"


def test_exposing_pool_does_not_show_null_reset_inventory(monkeypatch, tmp_path):
    """Both real account slots carry their own inventory through the HTTP projection."""
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    fetched = now.isoformat().replace("+00:00", "Z")
    expiry = (now + timedelta(days=14)).isoformat().replace("+00:00", "Z")
    _configure(monkeypatch, tmp_path, [])

    def probe(expiries):
        return {
            "freshness": "fresh", "age_s": 0.0, "weekly_used_pct": 24.0, "fetched_at": fetched,
            "weekly_resets_at": (now + timedelta(days=2)).isoformat(),
            "reset_credits": {"available_count": len(expiries), "expires_at": expiries, "fetched_at": fetched},
        }

    samples = {"codex": probe([expiry]), "codex:b": probe([expiry, None])}
    monkeypatch.setattr(state_router, "get_provider_usage_data", samples.get)
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")
    client = _local_client(app)
    response = client.get("/api/state/routing-budget")
    assert response.status_code == 200
    data = response.json()
    for pool, expiries in (("codex:a", [expiry]), ("codex:b", [expiry, None])):
        expected = {
            "status": "ok", "source": "codex_native",
            "available_count": len(expiries), "expires_at": expiries, "fetched_at": fetched,
        }
        assert data["pools"][pool]["reset_credits"] == expected
        assert data["codex_accounts"][pool]["reset_credits"] == expected

    next_read = (now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    samples["codex"] = {
        **samples["codex"], "weekly_used_pct": 1.0, "fetched_at": next_read,
        "reset_credits": {**samples["codex"]["reset_credits"], "fetched_at": next_read},
    }
    monkeypatch.setattr(subscription_usage_mod, "_last_good_data", {})
    monkeypatch.setattr(subscription_usage_mod, "_last_failure_data", {})
    snapshot = subscription_usage_mod._record_probe_result("codex", samples["codex"])
    assert snapshot is not None
    samples["codex"] = snapshot

    response = client.get("/api/state/routing-budget")
    assert response.status_code == 200
    data = response.json()
    stale = {
        "status": "stale", "reason_code": "reset_observed", "source": "codex_native", "last_used_at": next_read,
    }
    assert data["pools"]["codex:a"]["reset_credits"] == stale
    assert data["agents"]["codex"]["codexbar"]["reset_credits"] == stale
    assert data["codex_accounts"]["codex:a"]["reset_credits"] == stale
    assert data["pools"]["codex:b"]["reset_credits"]["available_count"] == 2


def test_unavailable_reset_source_does_not_read_as_empty(monkeypatch, tmp_path):
    """Missing inventory and a measured zero are distinct API values."""
    _configure(monkeypatch, tmp_path, [])
    monkeypatch.setattr(state_router.subscriptions, "subscriptions_snapshot", lambda **_kwargs: {
        "providers": [{"accounts": [
            {"account": name, "reading": {"status": "fresh", "age_s": 0}, "weekly": {}, "session": {}}
            for name in ("Claude a", "Claude b", "AGY Gemini", "AGY Claude/GPT", "Grok bot")
        ]}], "sources": {"usage_cache": {"status": "ok"}}, "stale_after_s": 900,
    })
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")
    response = _local_client(app).get("/api/state/routing-budget")
    assert response.status_code == 200
    data = response.json()
    for pool, source in (
        ("claude:a", "codexbar_oauth"), ("claude:b", "codexbar_oauth"),
        ("agy:gemini", "agy_cli_usage"), ("agy:claude_gpt", "agy_cli_usage"), ("grok", "grok_native"),
    ):
        assert data["pools"][pool]["reset_credits"] == {
            "status": "unavailable", "reason_code": "inventory_not_reported", "source": source,
        }
    assert data["agents"]["cursor"]["reset_credits"] == {
        "status": "unavailable", "reason_code": "source_unavailable", "source": "cursor_native",
    }


@pytest.mark.parametrize(("tolerance", "reason"), [(None, "plan"), ("3600", "plan_invalid")])
def test_routing_budget_reports_drain_plan_reset_jitter(monkeypatch, tmp_path, tolerance, reason, even_use):
    """Defect class: one-second provider jitter silently unbinds a drain plan."""
    _configure(monkeypatch, tmp_path, [])
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=3)
    deadline = now + timedelta(days=1)
    accounts = [
        {"account": account, "reading": {"status": "fresh", "read_at": now.isoformat(), "age_s": 0},
         "weekly": {"status": "ok", "used_pct": 40.0, "resets_at": reset.isoformat(), "window_minutes": 10080},
         "pace": {"status": "ok", "lasts_to_reset": True, "expected_used_pct": 57.1, "headroom_pct": 17.1}}
        for account in ("Claude a", "Claude b")
    ]
    snapshot = {
        "generated_at": now.isoformat(),
        "stale_after_s": 900,
        "sources": {"usage_cache": {"status": "ok"}},
        "providers": [{"provider": "claude", "accounts": accounts}],
    }
    monkeypatch.setattr(state_router.subscriptions, "subscriptions_snapshot", lambda **_kwargs: snapshot)
    path = tmp_path / "drain.json"
    path.write_text(json.dumps({
        pool: {"window_resets_at": (reset + timedelta(seconds=offset)).isoformat(),
               "deadline": deadline.isoformat(), "conserve": True, "cto_reserve_pct": 15}
        for pool, offset in (("claude:a", 1), ("claude:b", -1))
    }), encoding="utf-8")
    monkeypatch.setenv(state_router.subscriptions.DRAIN_PLAN_ENV, str(path))
    if tolerance is None:
        monkeypatch.delenv("CTO_DRAIN_RESET_TOLERANCE_S", raising=False)
    else:
        monkeypatch.setenv("CTO_DRAIN_RESET_TOLERANCE_S", tolerance)

    response = _routing_client(tmp_path).get("/api/state/routing-budget?include_subscriptions=true")

    assert response.status_code == 200
    payload = response.json()
    pools = payload["pools"]
    expected_target = (deadline if reason == "plan" else reset).isoformat().replace("+00:00", "Z")
    for pool, offset in (("claude:a", 1), ("claude:b", -1)):
        row = pools[pool]
        assert row["target_reason"] == reason
        # The served row names the bound window beside the meter's reset (#2393).
        assert row["plan_window_resets_at"] == (reset + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert row["target_at"] == expected_target
        assert row["conserve"] is (reason == "plan")
        assert row["spend_allowed"] is False
        assert row["cto_reserve_pct"] == 15
        assert row["unspent_headroom"]["status"] == "red"
        # The forecast ends at the plan's deadline while the plan is bound, else at the reset.
        assert row["unspent_headroom"]["projected_left_pct"] == (50 if reason == "plan" else 30)
    served_accounts = payload["subscriptions"]["providers"][0]["accounts"]
    assert [row["unspent_headroom"] for row in served_accounts] == [
        pools["claude:a"]["unspent_headroom"], pools["claude:b"]["unspent_headroom"],
    ]


def test_refresh_due_snapshot_within_source_age_threshold_stays_fresh():
    """The refresh TTL must not mark a 127-second-old routing source stale."""
    snapshot = {
        "diagnostics": {"data_age_s": 100, "stale": False, "stale_threshold_s": 900},
        "recommendation": {"primary_agent_for_code": "codex", "warnings": []},
        "agents": {"codex": {"eligible": True, "status": "cool"}},
    }
    served = state_router._aged_routing_budget(snapshot, 27, claude_fields={})
    assert served["diagnostics"] == {"data_age_s": 127.0, "stale": False, "stale_threshold_s": 900}
    assert served["recommendation"] == snapshot["recommendation"]
    assert served["agents"] == snapshot["agents"]
    assert snapshot["diagnostics"]["data_age_s"] == 100


def test_token_matched_warm_hit_withdraws_when_cumulative_age_exceeds_bound(monkeypatch, tmp_path):
    """A within-TTL cache hit must not authorize a source older than 900 seconds."""
    _configure(monkeypatch, tmp_path, [])
    ctx = fixture_context(tmp_path)
    clock = {"t": 1000.0}
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: clock["t"])
    calls = []

    def compute(**kwargs):
        calls.append(1)
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        return {
            "agents": {"codex": {"eligible": True, "status": "cool"}},
            "recommendation": {"primary_agent_for_code": "codex", "warnings": []},
            "diagnostics": {"data_age_s": 890, "stale": False, "stale_threshold_s": 900},
            "ranked_by_headroom": [{"lane": "codex"}],
        }

    monkeypatch.setattr(state_router, "compute_routing_budget", compute)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(state_router.router, prefix="/api/state")
    with TestClient(app) as client:
        first = client.get("/api/state/routing-budget").json()
        assert first["diagnostics"]["stale"] is False
        assert first["recommendation"]["primary_agent_for_code"] == "codex"
        clock["t"] += 14
        body = client.get("/api/state/routing-budget").json()
    assert body["diagnostics"] == {"data_age_s": 904.0, "stale": True, "stale_threshold_s": 900}
    assert body["recommendation"]["primary_agent_for_code"] is None
    assert body["agents"]["codex"]["eligible"] is False
    assert body["ranked_by_headroom"] == []
    assert first["diagnostics"]["data_age_s"] == 890
    assert len(calls) == 1


def test_task_rewrite_serves_warm_snapshot_while_recompute_is_blocked(monkeypatch, tmp_path):
    """Task generation churn must not force a cold blocking routing request."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    task = tasks / "worker.json"
    task.write_text('{"status":"spawning"}', encoding="utf-8")
    directory_mtime = tasks.stat().st_mtime_ns
    clock = {"t": 1000.0}
    calls = []
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: clock["t"])

    def compute(**kwargs):
        kwargs["task_generation"].append(state_router._tasks_content_token(kwargs["tasks_dir"]))
        calls.append(1)
        if len(calls) > 1:
            entered.set()
            assert release.wait(timeout=5), "refresh was not released"
        return {
            "generated_at": "fixture-snapshot",
            "in_flight": {"codex": len(calls)},
            "diagnostics": {"data_age_s": 10, "stale": False, "stale_threshold_s": 900},
        }

    monkeypatch.setattr(state_router, "compute_routing_budget", compute)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(state_router.router, prefix="/api/state")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = await client.get("/api/state/routing-budget")
            assert first.status_code == 200
            clock["t"] += 2
            old_mtime = task.stat().st_mtime_ns
            task.write_text('{"status":"running"}', encoding="utf-8")
            os.utime(task, ns=(old_mtime + 1_000_000, old_mtime + 1_000_000))
            assert tasks.stat().st_mtime_ns == directory_mtime
            try:
                warm = await asyncio.wait_for(client.get("/api/state/routing-budget"), timeout=3)
                assert warm.status_code == 200
                assert warm.json()["generated_at"] == first.json()["generated_at"]
                assert warm.json()["in_flight"] == {"codex": 1}
                assert await asyncio.to_thread(entered.wait, 3), "no refresh scheduled"
                again = await asyncio.wait_for(client.get("/api/state/routing-budget"), timeout=3)
                assert again.json()["in_flight"] == {"codex": 1}
                assert again.json()["diagnostics"] == {
                    "data_age_s": 12.0,
                    "stale": False,
                    "stale_threshold_s": 900,
                }
                assert len(calls) == 2
            finally:
                release.set()

                def _refresh_settled() -> bool:
                    with state_helpers._refresh_keys_lock:
                        return not state_helpers._refresh_keys

                await asyncio.to_thread(
                    wait_until, _refresh_settled, timeout=5.0, interval=0.01, message="background refresh settled"
                )

    asyncio.run(scenario())


def test_task_directory_aba_during_compute_refreshes_without_marking_source_stale(monkeypatch, tmp_path):
    """Task invalidation schedules refresh without conflating it with source age."""
    _configure(monkeypatch, tmp_path, [])
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    stable = tasks / "stable.json"
    stable.write_text('{"task_id":"stable","agent":"codex","status":"done"}', encoding="utf-8")
    # A surviving newest file masks the directory mtime change after add/remove.
    newest = time.time_ns() + 60_000_000_000
    os.utime(stable, ns=(newest, newest))
    before = state_router._tasks_content_token(tasks)
    compute = state_router.compute_routing_budget

    def compute_with_transient_task(**kwargs):
        transient = tasks / "transient.json"
        transient.write_text(
            '{"task_id":"transient","agent":"codex","status":"spawning"}',
            encoding="utf-8",
        )
        os.utime(transient, ns=(newest + 1, newest + 1))
        try:
            value = compute(**kwargs)
            assert value["in_flight"]["codex"] == 1
            assert value["diagnostics"]["stale"] is False
            return value
        finally:
            transient.unlink()
            assert state_router._tasks_content_token(tasks) == before

    monkeypatch.setattr(state_router, "compute_routing_budget", compute_with_transient_task)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(state_router.router, prefix="/api/state")

    async def settle_refresh():
        def _refresh_settled() -> bool:
            with state_helpers._refresh_keys_lock:
                return not state_helpers._refresh_keys

        await asyncio.to_thread(
            wait_until, _refresh_settled, timeout=5.0, interval=0.01, message="background refresh settled"
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            cold = await client.get("/api/state/routing-budget")
            assert cold.status_code == 200
            try:
                # Check the cold flight and then the completed background refresh.
                for _ in range(2):
                    response = await client.get("/api/state/routing-budget")
                    assert response.status_code == 200
                    body = response.json()
                    assert body["in_flight"]["codex"] == 1
                    assert body["diagnostics"]["stale"] is False
                    await settle_refresh()
                assert cold.json()["diagnostics"]["stale"] is False
            finally:
                await settle_refresh()

    asyncio.run(scenario())


def test_runtime_headroom_blocked_demotes_lane(monkeypatch, tmp_path):
    """Agent JSONL rate-limit cluster demotes a CodexBar-cool lane."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("codex (gpt-5.5)", 10.0, now)])

    def _runtime(agent: str, **_kwargs) -> dict:
        base = _empty_runtime(agent)
        if agent == "codex":
            base.update(
                {
                    "ok": 1,
                    "rate_limited": 2,
                    "total": 3,
                    "headroom_blocked": True,
                    "headroom_reason": "rate_limited 5s ago (2 events in last 5min)",
                    "models_rate_limited": ["gpt-5.5"],
                }
            )
        return base

    monkeypatch.setattr(state_router, "summarize_lane_runtime", _runtime)
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda provider: (
            {
                "lane": provider,
                "primary_used_pct": 5.0,
                "weekly_used_pct": 10.0,
                "weekly_pace_delta_pct": -20.0,
                "will_last_to_reset": True,
                "pace_summary": "ok",
                "stale": False,
                "age_s": 1.0,
            }
            if provider == "codex"
            else None
        ),
    )
    data = state_router.compute_routing_budget(now)

    assert data["agents"]["codex"]["status"] == "hot"
    assert data["agents"]["codex"]["runtime"]["headroom_blocked"] is True
    assert any("runtime headroom blocked" in w for w in data["recommendation"]["warnings"])
    ranked = data["ranked_by_headroom"]
    # blocked codex should not lead healthy free seats when others exist
    first_sub = next(r for r in ranked if r["type"] == "subscription")
    # at least diagnostics declare hybrid sources
    assert data["diagnostics"]["usage_sources"]["burn_rate_limit"] == "agent_runtime_jsonl"
    assert first_sub["lane"]  # smoke


def test_failed_runtime_summary_is_named_in_the_budget_and_traced_in_the_log(monkeypatch, tmp_path, caplog):
    """Defect class: the text of a caught exception, such as a host path, becomes part of an answer (code scanning alert 108)."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("claude", 650.0, now)])
    fault = OSError("cannot read /fixture-private/usage.jsonl")

    def _unreadable(agent: str, **_kwargs) -> dict:
        if agent == "codex":
            raise fault
        return _empty_runtime(agent)

    monkeypatch.setattr(state_router, "summarize_lane_runtime", _unreadable)
    with caplog.at_level("WARNING", logger="state_router"):
        data = state_router.compute_routing_budget(now)

    assert data["agents"]["codex"]["runtime"]["summary_error"] == "runtime_summary_failed"
    assert "fixture-private" not in json.dumps(data, default=str)
    assert [record.exc_info[1] for record in caplog.records if record.exc_info] == [fault]


def test_api_projects_sanitized_reserve_and_can_recommend_codex(monkeypatch, tmp_path):
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(
        monkeypatch,
        tmp_path,
        [
            _record("codex (gpt-5.5)", 800.0, now),
            _record("claude", 650.0, now),
            _record("gemini", 480.0, now),
        ],
    )
    monkeypatch.setattr(state_router, "get_freshest_lane_usage", lambda: None)
    monkeypatch.setattr(
        state_router,
        "load_reset_reserve",
        lambda *_args, **_kwargs: {
            "available": True,
            "provider": "codex",
            "remaining_resets": 2,
            "confirmed_at": "2026-05-13T20:00:00Z",
            "expires_at": "2026-05-14T20:00:00Z",
        },
    )
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda provider: (
            {
                "lane": "codex",
                "primary_used_pct": 70.0,
                "weekly_used_pct": 80.0,
                "weekly_pace_delta_pct": 10.0,
                "weekly_expected_pct": 70.0,
                "will_last_to_reset": False,
                "windows": {"primary": {"remaining_pct": 20.0, "window_minutes": 300}},
                "stale": False,
                "freshness": "fresh",
                "age_s": 1.0,
                "reset_credits": {
                    "available_count": 2,
                    "expires_at": ["2026-05-20T00:00:00Z", "2026-05-21T00:00:00Z"],
                    "fetched_at": now.isoformat(),
                },
            }
            if provider == "codex"
            else None
        ),
    )

    monkeypatch.setattr(
        state_router,
        "_recommend_agent",
        lambda *_args, **_kwargs: {"primary_agent_for_code": "cursor", "rationale": "cooler seat", "warnings": []},
    )
    data = state_router.compute_routing_budget(now)

    assert data["reset_reserve"] == {
        "available": True,
        "provider": "codex",
        "remaining_resets": 2,
        "confirmed_at": "2026-05-13T20:00:00Z",
        "expires_at": "2026-05-14T20:00:00Z",
    }
    assert data["agents"]["codex"]["status"] == "cool"
    assert data["agents"]["codex"]["pace_deficit"]["covered_by"] == ["free full reset"]
    assert data["recommendation"]["primary_agent_for_code"] == "codex"


@pytest.mark.parametrize(
    ("inventory_overrides", "provider_overrides", "available"),
    [
        ({}, {}, True),
        ({"available_count": 0, "expires_at": []}, {}, False),
        ({}, {"stale": True, "freshness": "stale_last_good"}, False),
        ({"fetched_at": "2026-05-13T20:00:00Z"}, {}, False),
    ],
)
def test_fresh_refresh_evaluates_reserve_from_response_inventory(
    monkeypatch, tmp_path, inventory_overrides, provider_overrides, available
):
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("codex (gpt-5.5)", 800.0, now)])
    monkeypatch.setattr(state_router, "get_freshest_lane_usage", lambda: None)
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("LEARN_UKRAINIAN_BATCH_STATE_DIR", raising=False)
    assertion_path = tmp_path / reset_reserve.RESERVE_RELATIVE_PATH
    assertion_path.parent.mkdir(parents=True)
    assertion_path.write_text(
        json.dumps(
            {
                "schema_version": reset_reserve.SCHEMA_VERSION,
                "provider": "codex",
                "remaining_resets": 5,
                "confirmed_at": "2026-05-13T20:00:00Z",
                "expires_at": "2026-05-14T20:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    cached = {
        "lane": "codex",
        "primary_used_pct": 70.0,
        "weekly_used_pct": 80.0,
        "weekly_pace_delta_pct": 10.0,
        "weekly_expected_pct": 70.0,
        "will_last_to_reset": False,
        "windows": {"primary": {"remaining_pct": 20.0, "window_minutes": 300}},
        "stale": False,
        "freshness": "fresh",
        "age_s": 0,
    }
    refreshed = {
        **cached,
        "reset_credits": {
            "available_count": 2,
            "expires_at": [None, None],
            "fetched_at": now.isoformat(),
            **inventory_overrides,
        },
        **provider_overrides,
    }
    monkeypatch.setattr(
        state_router, "get_provider_usage_data", lambda provider: cached if provider == "codex" else None
    )
    monkeypatch.setattr(state_router, "refresh_provider_usage_data", lambda _providers: {"codex": refreshed})
    # The refresh result need not update the process cache for this response.
    monkeypatch.setattr(reset_reserve, "get_provider_usage_data", lambda _provider: cached)

    before = state_router.compute_routing_budget(now)
    data = state_router.compute_routing_budget(now, fresh_codexbar=True)

    assert before["reset_reserve"] == reset_reserve.unavailable_reserve()
    credits = data["agents"]["codex"]["reset_credits"]
    if provider_overrides or "fetched_at" in inventory_overrides:
        assert credits == {"status": "stale", "reason_code": "meter_stale", "source": "codex_native"}
    else:
        assert credits == {
            **refreshed["reset_credits"], "fetched_at": "2026-05-13T20:30:00Z",
            "status": "ok", "source": "codex_native",
        }
    assert data["agents"]["codex"]["status"] == ("cool" if available else "hot")
    assert data["agents"]["codex"]["pace_deficit"]["uncovered"] is (not available)
    if available:
        assert data["reset_reserve"] == {
            "available": True,
            "provider": "codex",
            "remaining_resets": 2,
            "confirmed_at": "2026-05-13T20:00:00Z",
            "expires_at": "2026-05-14T20:00:00Z",
        }
        assert data["recommendation"]["primary_agent_for_code"] == "codex"
        assert any(
            "Codex reset reserve active (2 confirmed reset(s) remaining)" in w
            for w in data["recommendation"]["warnings"]
        )
    else:
        assert data["reset_reserve"] == reset_reserve.unavailable_reserve()
        assert not any("Codex reset reserve active" in w for w in data["recommendation"]["warnings"])


def test_status_cool_when_burn_under_50(monkeypatch, tmp_path):
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("codex (gpt-5.5)", 100.0, now)])

    data = state_router.compute_routing_budget(now)

    assert data["agents"]["claude"]["burn_pct_7d"] == data["agents"]["claude"]["interactive"]["burn_pct_7d"]
    assert data["agents"]["codex"]["burn_pct_7d"] == 10.0
    assert data["agents"]["codex"]["status"] == "cool"


def test_pre_launch_agentic_pool_before_2026_06_15(monkeypatch, tmp_path):
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("claude (sonnet)", 100.0, now)])

    data = state_router.compute_routing_budget(now)

    pool = data["agents"]["claude"]["agentic_pool"]
    assert pool["status"] == "pre_launch"
    assert pool["active"] is False
    assert pool["spent_cycle_usd"] is None


def test_recommendation_picks_coolest_when_one_near_cap(monkeypatch, tmp_path):
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(
        monkeypatch,
        tmp_path,
        [
            _record("claude (sonnet)", 683.1, now),
            _record("codex (gpt-5.5)", 300.0, now),
            _record("gemini (pro)", 300.0, now),
        ],
    )

    data = state_router.compute_routing_budget(now)

    assert data["agents"]["claude"]["interactive"]["status"] == "near_cap"
    assert data["recommendation"]["primary_agent_for_code"] == "codex"


def test_recommendation_inline_when_all_hot(monkeypatch, tmp_path):
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(
        monkeypatch,
        tmp_path,
        [
            _record("claude (sonnet)", 586.5, now),
            _record("codex (gpt-5.5)", 850.0, now),
            _record("gemini (pro)", 425.0, now),
        ],
    )

    data = state_router.compute_routing_budget(now)

    assert data["recommendation"]["primary_agent_for_code"] == "inline_orchestrator"
    assert "all agents near cap" in data["recommendation"]["warnings"][-1]


def test_promo_through_uses_promo_cap_until_expiry(monkeypatch, tmp_path):
    before = datetime(2026, 7, 12, 20, 30, tzinfo=UTC)
    after = datetime(2026, 7, 14, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("claude (sonnet)", 345.0, before)])

    before_data = state_router.compute_routing_budget(before)

    _configure(monkeypatch, tmp_path, [_record("claude (sonnet)", 345.0, after)])
    after_data = state_router.compute_routing_budget(after)

    assert before_data["agents"]["claude"]["interactive"]["weekly_cap_usd"] == 690.0
    assert before_data["agents"]["claude"]["interactive"]["burn_pct_7d"] == 50.0
    assert after_data["agents"]["claude"]["interactive"]["weekly_cap_usd"] == 460.0
    assert after_data["agents"]["claude"]["interactive"]["burn_pct_7d"] == 75.0


def test_empty_snapshot_marks_unknown_and_suppresses_rec(monkeypatch, tmp_path):
    """AC: empty/absent snapshot → status unknown (not cool), primary=None, no confident rec."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [])  # empty records

    def _no_codexbar(provider: str) -> dict:
        return {
            "lane": provider,
            "primary_used_pct": None,
            "weekly_used_pct": None,
            "monthly_cap_usd": None,
            "monthly_used_usd": None,
            "weekly_resets_at": None,
            "weekly_pace_delta_pct": None,
            "will_last_to_reset": None,
            "pace_summary": None,
            "source": "codexbar",
            "fetched_at": None,
            "stale": False,
            "age_s": None,
            "status": "unknown",
        }

    monkeypatch.setattr(state_router, "get_provider_usage_data", _no_codexbar)

    data = state_router.compute_routing_budget(now)

    assert data["diagnostics"]["records_loaded"] == 0
    assert data["recommendation"]["primary_agent_for_code"] is None
    assert "empty" in (data["recommendation"].get("rationale") or "").lower() or any(
        "empty" in w for w in data["recommendation"].get("warnings", [])
    )
    for lane in ("claude", "codex", "gemini"):
        st = data["agents"][lane].get("status") or data["agents"][lane].get("interactive", {}).get("status")
        assert st in ("unknown", "unavailable"), f"{lane} should be unknown/unavailable on empty"
    # ranked includes subs + api unknown
    ranked = data.get("ranked_by_headroom", [])
    assert any(r["lane"] == "deepseek" and r["status"] == "unknown" and r["type"] == "api" for r in ranked)
    assert any(r["lane"] == "codex" and r["type"] == "subscription" for r in ranked)


def test_empty_ledger_uses_fresh_codexbar_for_deficit_verdict(monkeypatch, tmp_path):
    """A guard refresh must retain authoritative deficit data without ledger records."""
    now = datetime(2026, 7, 9, 16, 13, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [])
    refreshed = {
        "claude": {
            "lane": "claude",
            "primary_used_pct": 10.0,
            "weekly_used_pct": 74.0,
            "monthly_cap_usd": None,
            "monthly_used_usd": None,
            "weekly_resets_at": "2026-07-13T06:59:59Z",
            "weekly_pace_delta_pct": 27.0,
            "will_last_to_reset": False,
            "pace_summary": "27% in deficit",
            "source": "codexbar",
            "fetched_at": "2026-07-09T16:13:00Z",
            "stale": False,
            "age_s": 0.0,
        },
        "codex": {
            "lane": "codex",
            "primary_used_pct": 5.0,
            "weekly_used_pct": 20.0,
            "monthly_cap_usd": None,
            "monthly_used_usd": None,
            "weekly_resets_at": "2026-07-12T19:26:49Z",
            "weekly_pace_delta_pct": -30.0,
            "will_last_to_reset": True,
            "pace_summary": "30% in reserve",
            "source": "codexbar",
            "fetched_at": "2026-07-09T16:13:00Z",
            "stale": False,
            "age_s": 0.0,
        },
    }
    monkeypatch.setattr(
        state_router,
        "refresh_provider_usage_data",
        lambda providers: refreshed,
    )
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda provider: {"lane": provider, "weekly_used_pct": None},
    )

    data = state_router.compute_routing_budget(now, fresh_codexbar=True)

    assert data["diagnostics"]["records_loaded"] == 0
    assert data["diagnostics"]["codexbar_data_available"] is True
    assert data["agents"]["claude"]["status"] == "hot"
    assert data["recommendation"]["primary_agent_for_code"] is not None
    assert any("lane claude is in deficit" in warning for warning in data["recommendation"]["warnings"])


def test_stale_snapshot_downgrades_to_advisory_no_hard(monkeypatch, tmp_path):
    """AC: generated/data >15min → stale=true, advisory in warnings; never hard block."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    old = now - timedelta(minutes=20)
    recs = [_record("codex (gpt-5.5)", 100.0, old)]
    _configure(monkeypatch, tmp_path, recs)

    def _no_codexbar(provider: str) -> dict:
        return {
            "lane": provider,
            "primary_used_pct": None,
            "weekly_used_pct": None,
            "monthly_cap_usd": None,
            "monthly_used_usd": None,
            "weekly_resets_at": None,
            "weekly_pace_delta_pct": None,
            "will_last_to_reset": None,
            "pace_summary": None,
            "source": "codexbar",
            "fetched_at": None,
            "stale": False,
            "age_s": None,
            "status": "unknown",
        }

    monkeypatch.setattr(state_router, "get_provider_usage_data", _no_codexbar)

    data = state_router.compute_routing_budget(now)

    assert data["diagnostics"]["stale"] is True
    assert data["diagnostics"]["data_age_s"] and data["diagnostics"]["data_age_s"] > 900
    assert any("stale" in w.lower() for w in data.get("recommendation", {}).get("warnings", []))
    # still computes status from old data, but marked
    assert "codex" in data["agents"]


def test_ranked_by_headroom_orders_by_remaining_and_includes_api_unknown(monkeypatch, tmp_path):
    """AC: load-spread ranked view; subs by headroom (low burn first), api=unknown."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(
        monkeypatch,
        tmp_path,
        [
            _record("claude (sonnet)", 100.0, now),
            _record("codex (gpt-5.5)", 50.0, now),
            _record("gemini (pro)", 400.0, now),
        ],
    )
    data = state_router.compute_routing_budget(now)
    ranked = data.get("ranked_by_headroom", [])
    # codex lowest burn should sort before higher
    codex_idx = next(i for i, r in enumerate(ranked) if r["lane"] == "codex")
    gemini_idx = next(i for i, r in enumerate(ranked) if r["lane"] == "gemini")
    assert codex_idx < gemini_idx
    api_entry = next((r for r in ranked if r["type"] == "api"), None)
    assert api_entry and api_entry["status"] == "unknown"
    assert "resets_at" in ranked[0]


def test_fresh_codexbar_overlay_omits_ledger_stale_warning(monkeypatch, tmp_path):
    """Fresh codexbar overlay must not leave ledger-stale warnings when diagnostics.stale=false."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    old = now - timedelta(minutes=20)
    recs = [_record("codex (gpt-5.5)", 100.0, old)]
    _configure(monkeypatch, tmp_path, recs)

    def _fresh_codexbar(provider: str) -> dict:
        if provider == "codex":
            return {
                "lane": "codex",
                "primary_used_pct": 5.0,
                "weekly_used_pct": 20.0,
                "monthly_cap_usd": None,
                "monthly_used_usd": None,
                "weekly_resets_at": "2026-07-12T19:26:49Z",
                "weekly_pace_delta_pct": -30.0,
                "will_last_to_reset": True,
                "pace_summary": "30% in reserve",
                "source": "codexbar",
                "fetched_at": "2026-07-09T14:13:52Z",
                "stale": False,
                "age_s": 10.0,
            }
        return {
            "lane": provider,
            "primary_used_pct": None,
            "weekly_used_pct": None,
            "monthly_cap_usd": None,
            "monthly_used_usd": None,
            "weekly_resets_at": None,
            "weekly_pace_delta_pct": None,
            "will_last_to_reset": None,
            "pace_summary": None,
            "source": "codexbar",
            "fetched_at": None,
            "stale": False,
            "age_s": None,
            "status": "unknown",
        }

    monkeypatch.setattr(state_router, "get_provider_usage_data", _fresh_codexbar)

    data = state_router.compute_routing_budget(now)

    assert data["diagnostics"]["stale"] is False
    assert not any(">15min" in w or "stale" in w.lower() for w in data["recommendation"]["warnings"])


def test_codexbar_probe_failure_does_not_wipe_ledger_status_and_burn(monkeypatch, tmp_path):
    """When CodexBar lacks weekly_used_pct, retain ledger-derived burn and status instead of 'unavailable'."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("codex (gpt-5.5)", 100.0, now)])

    def _failing_codexbar(provider: str) -> dict:
        return {
            "lane": provider,
            "primary_used_pct": None,
            "weekly_used_pct": None,
            "status": "unavailable",
            "auth_error": "CodexBar usage data unavailable",
            "error_kind": "unavailable",
            "source": "codexbar",
            "fetched_at": None,
            "stale": False,
            "age_s": None,
        }

    monkeypatch.setattr(state_router, "get_provider_usage_data", _failing_codexbar)

    data = state_router.compute_routing_budget(now)

    codex = data["agents"]["codex"]
    assert codex["status"] == "cool"
    assert codex["burn_pct_7d"] == 10.0
    assert codex["remaining_pct"] == 90.0
    assert codex["codexbar"]["status"] == "unavailable"


def test_http_fresh_codexbar_kicks_background_and_does_not_block(monkeypatch, tmp_path):
    """The HTTP query flag must not wait for the CodexBar CLI.

    Dispatch used to call /api/state/routing-budget?fresh_codexbar=true and
    stall the Monitor worker for ~17–25s (then 504 at the 10s request
    timeout while the thread kept running). HTTP now serves cache/LKG and
    kicks one background refresh.
    """
    _configure(monkeypatch, tmp_path, [])
    blocking_calls = []
    kicked = []

    def _block(*_args, **_kwargs):
        blocking_calls.append("refresh_provider_usage_data")
        raise AssertionError("HTTP must not block on CodexBar CLI")

    monkeypatch.setattr(state_router, "refresh_provider_usage_data", _block)
    monkeypatch.setattr(state_router, "trigger_background_refresh", lambda: kicked.append("kick"))
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda provider: {
            "lane": provider,
            "weekly_used_pct": 10.0,
            "will_last_to_reset": True,
            "weekly_pace_delta_pct": -20.0,
            "stale": False,
            "age_s": 12.0,
            "freshness": "fresh",
        },
    )

    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")
    response = _local_client(app).get("/api/state/routing-budget?fresh_codexbar=true")

    assert response.status_code == 200
    data = response.json()
    assert blocking_calls == []
    assert kicked == ["kick"]
    assert data["diagnostics"]["fresh_codexbar_requested"] is True
    assert data["diagnostics"]["fresh_codexbar_blocking"] is False


def _local_client(app: FastAPI) -> TestClient:
    """A client the shared local guard accepts: direct loopback peer, loopback Host, no Origin."""
    return TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def test_http_fresh_codexbar_from_a_non_local_caller_is_refused(monkeypatch, tmp_path):
    """Defect class: any HTTP caller able to start provider probes with ``?fresh_codexbar=true``."""
    _configure(monkeypatch, tmp_path, [])
    kicked = []
    monkeypatch.setattr(state_router, "trigger_background_refresh", lambda: kicked.append("kick"))
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")

    for remote in (
        TestClient(app),
        TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000), headers={"Origin": "https://evil.example"}),
        TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000), headers={"X-Forwarded-For": "203.0.113.9"}),
    ):
        refused = remote.get("/api/state/routing-budget?fresh_codexbar=true")
        assert refused.status_code == 403
        assert refused.headers["Cache-Control"] == "no-store"
    assert kicked == []


def test_repeated_fresh_requests_within_interval_start_one_claude_probe(monkeypatch, tmp_path):
    """On-demand fresh reads share one Claude account probe until the interval elapses.

    The endpoint still returns the cached snapshot. A second fresh request,
    after the first probe has finished and while every reading is inside TTL,
    must not start another probe.
    """
    _configure(monkeypatch, tmp_path, [])
    probes: list[str] = []
    started = threading.Event()

    def _probe() -> None:
        probes.append("probe")
        started.set()

    monkeypatch.setattr(subscription_usage_mod, "_refresh_claude_accounts_live", _probe)
    monkeypatch.setattr(subscription_usage_mod, "_run_all_refreshes", lambda: None)
    subscription_usage_mod._claude_account_probe_started_at = None

    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")
    client = _local_client(app)
    try:
        first = client.get("/api/state/routing-budget?fresh_codexbar=true")
        assert first.status_code == 200
        assert first.json()["diagnostics"]["fresh_codexbar_requested"] is True
        assert first.json()["diagnostics"]["fresh_codexbar_blocking"] is False
        assert started.wait(timeout=2)
        thread = subscription_usage_mod._claude_account_oneshot_thread
        assert thread is not None
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert probes == ["probe"]

        second = client.get("/api/state/routing-budget?fresh_codexbar=true")
        assert second.status_code == 200
        assert second.json()["diagnostics"]["fresh_codexbar_requested"] is True
        assert second.json()["diagnostics"]["fresh_codexbar_blocking"] is False
        follow_up = subscription_usage_mod._claude_account_oneshot_thread
        if follow_up is not None:
            follow_up.join(timeout=2)
        assert probes == ["probe"]
    finally:
        thread = subscription_usage_mod._claude_account_oneshot_thread
        if thread is not None:
            thread.join(timeout=2)
        subscription_usage_mod._claude_account_probe_started_at = None


def _persist_account_readings(monkeypatch, tmp_path: Path, *, age_s: float, generation: bytes = b"g" * 32) -> None:
    """Record a good reading for every account, as a probe would, so it reaches the persisted file."""
    monkeypatch.setenv("CODEXBAR_PERIODIC_REFRESH", "1")
    monkeypatch.setattr(claude_account_usage, "_samples_path", lambda: tmp_path / "claude_account_samples.json")
    measured = datetime.fromtimestamp(time.time() - age_s, UTC).isoformat().replace("+00:00", "Z")
    window = {"left_pct": 80.0, "resets_at": None, "pace": None, "pace_delta_pct": None, "leftover_pct": None}
    row = {"updated": measured, "session5h": dict(window), "weekly": dict(window)}
    watch = claude_account_usage._Watch(roots=(), entries=(), generation=generation, credentials=(1, 2))
    # Every sample's attribution holds its bound account; the fake bindings below bind "acct".
    bound = frozenset({claude_account_usage._fingerprint("account_id", "acct")})
    accounts = claude_account_usage._Accounts(watch=watch, fingerprints=bound)
    for label in claude_account_usage.CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
        claude_account_usage._record(label, row, None, accounts=accounts)


def _restart_scheduler(monkeypatch, *, bound_generation: bytes) -> tuple[list[str], threading.Event]:
    """Forget every in-memory reading and probe clock, as a service restart does, then start the scheduler."""
    probes: list[str] = []
    probed = threading.Event()

    def _probe() -> None:
        probes.append("probe")
        probed.set()

    @contextlib.contextmanager
    def _binding(_label, *, verified=None):
        yield claude_account_usage._Binding(
            Path("/nonexistent"),
            "acct",
            claude_account_usage._Watch(roots=(), entries=(), generation=bound_generation, credentials=None),
        )

    claude_account_usage._reset_for_tests()
    subscription_usage_mod._claude_account_probe_started_at = None
    monkeypatch.setenv("CODEXBAR_REFRESH_INTERVAL_S", "720")
    monkeypatch.setattr(subscription_usage_mod, "_refresh_claude_accounts_live", _probe)
    monkeypatch.setattr(subscription_usage_mod, "_run_all_refreshes", lambda: None)
    monkeypatch.setattr(subscription_usage_mod, "_scheduler_thread", None)
    monkeypatch.setattr(subscription_usage_mod, "_claude_account_scheduler_thread", None)
    monkeypatch.setattr(claude_account_usage, "account_binding", _binding)
    subscription_usage_mod.start_periodic_refresh(run_immediately=True)
    return probes, probed


def test_restart_with_reading_younger_than_interval_starts_no_probe(monkeypatch, tmp_path):
    """A restart with a persisted reading younger than the interval starts no account probe (#12483)."""
    _persist_account_readings(monkeypatch, tmp_path, age_s=60.0)
    probes, probed = _restart_scheduler(monkeypatch, bound_generation=b"g" * 32)
    try:
        assert not probed.wait(timeout=1.0)
        assert not subscription_usage_mod._claude_account_startup_pending
        # An on-demand kick right after the restart honours the same clock.
        subscription_usage_mod.trigger_claude_account_refresh()
        thread = subscription_usage_mod._claude_account_oneshot_thread
        assert thread is None or not thread.is_alive()
        assert not probed.wait(timeout=0.5)
        assert probes == []
        # Both accounts are restored under the same scheduler ownership.
        assert set(claude_account_usage._last_good) == set(claude_account_usage.CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS)
    finally:
        subscription_usage_mod.stop_periodic_refresh(join_timeout_s=2.0)
        subscription_usage_mod._claude_account_probe_started_at = None


@pytest.mark.parametrize(
    ("age_s", "bound_generation"),
    [(5000.0, b"g" * 32), (60.0, b"x" * 32)],
    ids=["older-than-interval", "binding-changed"],
)
def test_restart_probes_when_persisted_reading_is_old_or_its_binding_changed(
    monkeypatch, tmp_path, age_s, bound_generation
):
    _persist_account_readings(monkeypatch, tmp_path, age_s=age_s)
    probes, probed = _restart_scheduler(monkeypatch, bound_generation=bound_generation)
    try:
        assert probed.wait(timeout=5.0)
        assert probes
    finally:
        subscription_usage_mod.stop_periodic_refresh(join_timeout_s=2.0)
        subscription_usage_mod._claude_account_probe_started_at = None


def test_restart_startup_wait_ends_at_the_cache_ttl_and_counts_validation_time(monkeypatch, tmp_path):
    """The first probe is never held past the TTL, and time spent validating bindings is not lost."""
    _persist_account_readings(monkeypatch, tmp_path, age_s=30.0)
    monkeypatch.setenv("CODEXBAR_REFRESH_INTERVAL_S", "720")
    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "60")
    # Seconds each binding validation takes on a fake clock.
    real_time, offset, validation_s = time.time, [0.0], [0.0]
    monkeypatch.setattr(claude_account_usage.time, "time", lambda: real_time() + offset[0])

    @contextlib.contextmanager
    def _binding(_label, *, verified=None):
        offset[0] += validation_s[0]
        yield claude_account_usage._Binding(Path("/nonexistent"), "acct", verified)

    monkeypatch.setattr(claude_account_usage, "account_binding", _binding)
    wait_s = subscription_usage_mod._claude_account_startup_wait_s(720.0)
    assert wait_s is not None
    assert 25.0 < wait_s <= 30.0  # TTL 60 minus an age of about 30, not the interval's 690

    # The readings are inside the TTL when the check starts; validating the bindings
    # takes them past it, so nothing is restored and the probe runs now.
    claude_account_usage._reset_for_tests()
    offset[0], validation_s[0] = 0.0, 16.0
    assert subscription_usage_mod._claude_account_startup_wait_s(720.0) is None
    assert claude_account_usage._last_good == {}
    subscription_usage_mod._claude_account_probe_started_at = None


def test_restart_probes_when_no_reading_was_persisted(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEXBAR_PERIODIC_REFRESH", "1")
    monkeypatch.setattr(claude_account_usage, "_samples_path", lambda: tmp_path / "claude_account_samples.json")
    probes, probed = _restart_scheduler(monkeypatch, bound_generation=b"g" * 32)
    try:
        assert probed.wait(timeout=5.0)
        assert probes
    finally:
        subscription_usage_mod.stop_periodic_refresh(join_timeout_s=2.0)
        subscription_usage_mod._claude_account_probe_started_at = None


def test_compute_routing_budget_computes_in_flight_once(monkeypatch, tmp_path):
    """compute_routing_budget must scan in-flight tasks once, not per subscription lane (#7596)."""
    now = datetime(2026, 5, 13, 20, 30, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("codex (gpt-5.5)", 100.0, now)])

    calls = 0
    orig_in_flight = state_router._in_flight_by_agent

    def _counted_in_flight(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_in_flight(*args, **kwargs)

    monkeypatch.setattr(state_router, "_in_flight_by_agent", _counted_in_flight)

    data = state_router.compute_routing_budget(now)

    assert calls == 1
    assert "in_flight" in data
    ranked = data.get("ranked_by_headroom", [])
    sub_lanes = [r for r in ranked if r.get("type") == "subscription"]
    assert len(sub_lanes) == len(state_router.SUBSCRIPTION_LANES)
    for row in sub_lanes:
        assert "in_flight" in row


def test_empty_ledger_reports_agentic_pool_unknown(monkeypatch, tmp_path):
    """#9172: zero USD ledger records must not read as a cool agentic pool."""
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [])

    data = state_router.compute_routing_budget(now)

    pool = data["agents"]["claude"]["agentic_pool"]
    assert pool["spent_cycle_usd"] is None
    assert pool["burn_pct_cycle"] is None
    assert pool["status"] == "unknown"
    assert pool["active"] is True
    assert pool["monthly_cap_usd"] == 200.0
    assert pool["starts_on"] == "2026-06-15"
    recommendation = data["recommendation"]
    assert recommendation["primary_agent_for_code"] != "claude"
    assert "agentic pool" not in recommendation["rationale"]


def test_records_present_do_not_override_capacity_order_with_agentic_pool(monkeypatch, tmp_path):
    """#10279: pool telemetry remains visible without overriding code capacity order."""
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [_record("claude (sonnet)", 10.0, now)])

    data = state_router.compute_routing_budget(now)

    pool = data["agents"]["claude"]["agentic_pool"]
    assert pool["spent_cycle_usd"] == 10.0
    assert pool["burn_pct_cycle"] == 5.0
    assert pool["status"] == "cool"
    recommendation = data["recommendation"]
    assert recommendation["primary_agent_for_code"] == "codex"
    assert "capacity picker order" in recommendation["rationale"]
    assert "agentic pool" not in recommendation["rationale"]


@pytest.mark.parametrize("used", [90.0, 98.99, 99.0, 100.0])
def test_claude_weekly_near_cap_status_and_warning_boundary(monkeypatch, tmp_path, used):
    now = datetime(2026, 7, 9, 16, 13, tzinfo=UTC)
    _configure(monkeypatch, tmp_path, [])
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda provider: {
            "lane": provider,
            "weekly_used_pct": used if provider == "claude" else None,
            "weekly_remaining_pct": 100.0 - used if provider == "claude" else None,
            "weekly_expected_pct": 99.5,
            "weekly_pace_delta_pct": used - 99.5,
            "will_last_to_reset": True,
            "freshness": "fresh",
            "age_s": 0.0,
            "fetched_at": now.isoformat(),
            "stale": False,
        },
    )
    data = state_router.compute_routing_budget(now)
    near_cap = used >= 99.0
    assert data["agents"]["claude"]["status"] == ("near_cap" if near_cap else "cool")
    warnings = data["recommendation"]["warnings"]
    assert any("lane claude is in deficit" in warning for warning in warnings) is near_cap


# ---- per-account Claude rows (#10630) ------------------------------------------

# ``agents.claude`` stays the default-account lane. Its field set is pinned as it
# was before the per-account view existed; the new rows must not change it.
_LEGACY_CLAUDE_LANE_KEYS = frozenset(
    {
        "agentic_pool",
        "burn_pct_7d",
        "codexbar",
        "credit",
        "fleet_burn",
        "health",
        "interactive",
        "pace_deficit",
        "remaining_pct",
        "reset_credits",
        "resets_at",
        "routing_facts",
        "runtime",
        "spent_7d_usd",
        "status",
        "status_source",
        "weekly_cap_usd",
    }
)
_ACCOUNT_EMAIL = "owner-do-not-leak@example.invalid"
_ACCOUNT_UUIDS = {"a": "0a0a0a0a-0a0a-4a0a-8a0a-0a0a0a0a0a0a", "b": "0b0b0b0b-0b0b-4b0b-8b0b-0b0b0b0b0b0b"}


def _account_payload(label: str, weekly_used: float, weekly_expected: float, *, updated: datetime) -> bytes:
    email = f"{label}-{_ACCOUNT_EMAIL}"
    return json.dumps(
        [
            {
                "provider": "claude",
                "source": "oauth",
                "accountId": "0f0e0d0c-0b0a-4908-8706-050403020100",
                "pace": {
                    "primary": {"expectedUsedPercent": 50, "deltaPercent": -10, "summary": "10% in reserve"},
                    "secondary": {
                        "expectedUsedPercent": weekly_expected,
                        "deltaPercent": 5,
                        "summary": "5% in deficit",
                    },
                },
                "usage": {
                    "updatedAt": updated.isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "primary": {"usedPercent": 30, "resetsAt": "2026-10-14T18:00:00Z"},
                    "secondary": {"usedPercent": weekly_used, "resetsAt": "2026-10-18T07:00:00Z"},
                    "accountEmail": email,
                    "identity": {"accountEmail": email},
                },
            }
        ]
    ).encode()


@contextlib.contextmanager
def _open_fixture_directory(path):
    """The production opener's leaf rule (a link is never followed), without its
    walk from root, which refuses the shared temporary directory fixtures live under."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise claude_account_usage.ClaudeAccountRefused("claude_account_config_dir_not_private") from None
    try:
        yield fd
    finally:
        os.close(fd)


def _write_private_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value))
    path.chmod(0o600)


_SYNTHETIC_TOKEN_PREFIX = "synthetic-access-token:"


_SYNTHETIC_DIRECTORY_ACCOUNTS = {}


def _synthetic_token_owner(directory: int, account: str) -> None:
    """Fake private proof for fixture directories, without reading a credential."""
    info = os.fstat(directory)
    if _SYNTHETIC_DIRECTORY_ACCOUNTS.get((info.st_dev, info.st_ino)) != account:
        raise claude_account_usage.ClaudeAccountRefused("claude_account_unverified")


def _account_dirs(monkeypatch, tmp_path: Path) -> dict[str, Path]:
    """A fixture home (label ``a``) and a second Claude directory bound to label ``b``,
    each recording its own account and holding its credentials; probes run the
    real binding checks, and the fixture provider names each token's owner."""
    home = tmp_path / "account-home"
    dirs = {"a": home / ".claude", "b": tmp_path / "account-b"}
    expires_at = int((time.time() + 3600) * 1000)
    _SYNTHETIC_DIRECTORY_ACCOUNTS.clear()
    for label, directory in dirs.items():
        directory.mkdir(parents=True, exist_ok=True)
        info = directory.stat()
        _SYNTHETIC_DIRECTORY_ACCOUNTS[(info.st_dev, info.st_ino)] = _ACCOUNT_UUIDS[label]
        record = home / ".claude.json" if label == "a" else directory / ".claude.json"
        _write_private_json(record, {"oauthAccount": {"accountUuid": _ACCOUNT_UUIDS[label]}})
        token = _SYNTHETIC_TOKEN_PREFIX + _ACCOUNT_UUIDS[label]
        _write_private_json(
            directory / ".credentials.json", {"claudeAiOauth": {"accessToken": token, "expiresAt": expires_at}}
        )
    monkeypatch.setattr(
        claude_account_usage, "_private_usage", lambda: SimpleNamespace(prove_claude_owner=_synthetic_token_owner)
    )
    binding = tmp_path / "claude-accounts.json"
    entry = {"config_dir": str(dirs["b"]), "account_uuid": _ACCOUNT_UUIDS["b"]}
    _write_private_json(binding, {"schema_version": 1, "accounts": {"b": entry}})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(binding))
    monkeypatch.setattr(claude_account_usage, "_open_claude_directory", _open_fixture_directory)
    return dirs


def _populate_accounts(monkeypatch, tmp_path: Path, *, b_fails: bool = False, age_s: float = 0.0) -> None:
    """Fill the per-account cache from fixtures, as the background refresh would."""
    dirs = _account_dirs(monkeypatch, tmp_path)
    updated = datetime.now(UTC) - timedelta(seconds=age_s)

    def run(codexbar, env, *, timeout_s, max_bytes):
        if env["CLAUDE_CONFIG_DIR"] == str(dirs["b"]):
            if b_fails:
                raise claude_account_usage._ProbeFailed("timeout")
            return _account_payload("b", 20, 47, updated=updated)
        return _account_payload("a", 74, 47, updated=updated)

    monkeypatch.setattr(claude_account_usage, "_codexbar_bin", lambda: "/fixture/bin/codexbar")
    monkeypatch.setattr(claude_account_usage, "_run_codexbar", run)
    claude_account_usage.refresh_claude_account_usage()


def _routing_client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    app.include_router(state_router.router, prefix="/api/state")
    return TestClient(app)


def _codex_api_credit_fixture(monkeypatch, tmp_path: Path, grant: date) -> Path:
    binding = tmp_path / "codex-accounts.json"
    binding.write_text(json.dumps({
        "schema_version": 1,
        "accounts": {"api": {"codex_home": str(tmp_path / "codex"), "budget_usd": 10}},
    }), encoding="utf-8")
    binding.chmod(0o600)
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(binding))
    monkeypatch.setenv("LU_CODEX_API_CREDIT_GRANTED_ON", grant.isoformat())
    tasks = fixture_context(tmp_path).roots.batch_state_dir / "tasks"
    tasks.mkdir(parents=True)
    return tasks


def _write_codex_api_run(tasks: Path, name: str, started: datetime, **overrides) -> None:
    record = {
        "schema_version": 2, "task_id": name, "run_nonce": f"fixture-{name}",
        "agent": "codex", "codex_account": "api", "status": "done",
        "model": "gpt-6.2-sol", "started_at": started.isoformat(),
        "usage": {"input_tokens": 1_000_000, "cached_input_tokens": 200_000, "output_tokens": 100_000},
        **overrides,
    }
    (tasks / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_codex_api_credit_withholds_remaining_for_unpriced_runs(monkeypatch, tmp_path):
    """Omitted, misattributed or invalid task usage can falsely inflate the remaining credit."""
    _configure(monkeypatch, tmp_path, [])
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    grant = today - timedelta(days=1)
    tasks = _codex_api_credit_fixture(monkeypatch, tmp_path, grant.date())
    monkeypatch.setenv("LU_CODEX_API_CREDIT_ALERT_FRACTION", "0.8")
    archive = tasks / "archive"
    archive.mkdir()
    _write_codex_api_run(tasks, "subscription", today, codex_account="sub")
    _write_codex_api_run(tasks, "other-api", today, codex_account="b-api")
    _write_codex_api_run(archive, "before-grant", grant - timedelta(seconds=1))
    _write_codex_api_run(archive, "previous-day", grant,
                         usage={"input_tokens": 50_000, "cached_input_tokens": 0, "output_tokens": 0})
    _write_codex_api_run(tasks, "preflight-refusal", today, status="failed", usage=None,
                         never_started_reason="fixture_refusal")

    with _routing_client(tmp_path) as client:
        def reading() -> dict:
            state_helpers.cache_invalidate()
            response = client.get("/api/state/routing-budget")
            assert response.status_code == 200
            result = response.json()
            assert "codex:api" not in result["api_accounts"]
            assert "codex:api" not in {row["lane"] for row in result["ranked_by_headroom"]}
            return result["codex_api_credit"]

        before = reading()
        assert (before["usage_daily_usd"], before["usage_usd"], before["estimated_remaining_usd"]) == (0, 0.1, 9.9)
        _write_codex_api_run(tasks, "priced", today)
        _write_codex_api_run(archive, "priced", today)
        priced = reading()
        assert priced["source"] == "dispatch_token_estimate"
        assert priced["price_table_date"] == "2026-12-02"
        assert priced["reference_budget_usd"] == 10
        assert (priced["usage_daily_usd"], priced["usage_usd"], priced["estimated_remaining_usd"]) == (2.62, 2.72, 7.28)

        _write_codex_api_run(tasks, "unknown-model", grant, model="unlisted-fixture-model")
        _write_codex_api_run(tasks, "invalid-tokens", today,
                             usage={"input_tokens": 1, "cached_input_tokens": 2, "output_tokens": 3})
        _write_codex_api_run(tasks, "missing-usage", today, status="running", usage=None)
        incomplete = reading()
        assert incomplete["unpriced_runs"] == 3
        assert incomplete["balance_probe_state"] == "incomplete_estimate"
        assert incomplete["usage_daily_usd"] is incomplete["usage_usd"] is incomplete["estimated_remaining_usd"] is None


def test_codex_api_credit_rereads_a_run_rewritten_in_place(monkeypatch, tmp_path):
    """A cached per-file run projection served after its record was rewritten in place with the same size
    and its mtime restored would keep pricing a run whose record no longer prices it."""
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _codex_api_credit_fixture(monkeypatch, tmp_path, now.date())
    _write_codex_api_run(tasks, "rewritten", now)
    record = tasks / "rewritten.json"
    priced = prepaid_status.codex_api_credit_estimate(tasks, now=now)
    assert (priced["unpriced_runs"], priced["usage_usd"]) == (0, 2.62)
    assert prepaid_status.codex_api_credit_estimate(tasks, now=now) == priced  # now served from the cache
    seen = record.stat()
    # The record reader sees the new bytes, which replace the file atomically. The estimate observes the
    # file as an in-place rewrite with its mtime restored would leave it: only the ctime differs.
    replacement = tasks / "rewritten.next"
    replacement.write_bytes(record.read_bytes().replace(b'"gpt-6.2-sol"', b'"gpt-6.2-zzz"'))
    os.replace(replacement, record)
    rewritten = SimpleNamespace(
        st_mtime=seen.st_mtime, st_mtime_ns=seen.st_mtime_ns, st_size=seen.st_size,
        st_ctime_ns=seen.st_ctime_ns + 1, st_dev=seen.st_dev, st_ino=seen.st_ino,
    )
    listed = prepaid_status.iter_task_record_stats

    def observed(*args, **kwargs):
        for path, info in listed(*args, **kwargs):
            yield path, (rewritten if path == record else info)

    monkeypatch.setattr(prepaid_status, "iter_task_record_stats", observed)
    unpriced = prepaid_status.codex_api_credit_estimate(tasks, now=now)
    assert (unpriced["unpriced_runs"], unpriced["usage_usd"]) == (1, None)


def test_codex_api_credit_threshold_delivers_one_cto_warning(monkeypatch, tmp_path):
    """A missing or repeatable threshold warning would leave the CTO unaware or wake the CTO repeatedly."""
    now = datetime.now(UTC)
    tasks = _codex_api_credit_fixture(monkeypatch, tmp_path, now.date())
    monkeypatch.setenv("LU_CODEX_API_CREDIT_ALERT_FRACTION", "0.262")
    monkeypatch.setattr(subscription_usage_mod, "tasks_dir", lambda: tasks, raising=False)
    monkeypatch.setattr(subscription_usage_mod, "primary_root", lambda: tmp_path)
    monkeypatch.setattr(subscription_usage_mod, "_run_all_refreshes", lambda: None)
    monkeypatch.setattr(subscription_usage_mod._scheduler_stop, "wait", lambda *, timeout: True)

    with AuthorityService(root=tmp_path / "fleet-comms") as service:
        service.create_channel("cto")

        def publish(body: str, key: str) -> None:
            service.publish_message(sender="sre-timers", channel="cto", recipients=["claude-cto"],
                                    body=body, idempotency_key=key)

        monkeypatch.setattr(subscription_usage_mod, "fleet_comms_publisher", lambda _root: publish, raising=False)
        subscription_usage_mod._periodic_loop(60, run_immediately=True)
        assert service._conn.execute("SELECT recipient FROM authority_deliveries").fetchall() == []

        _write_codex_api_run(tasks, "threshold", now)
        subscription_usage_mod._periodic_loop(60, run_immediately=True)
        _write_codex_api_run(tasks, "over-threshold", now)
        subscription_usage_mod._periodic_loop(60, run_immediately=True)

        deliveries = service._conn.execute("SELECT recipient FROM authority_deliveries").fetchall()
        assert [row["recipient"] for row in deliveries] == ["claude-cto"]


# Fails on origin/main: the payload has no ``claude_accounts`` key.
def test_endpoint_publishes_one_row_per_claude_account(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path)

    response = _routing_client(tmp_path).get("/api/state/routing-budget")

    assert response.status_code == 200
    data = response.json()
    assert set(data["claude_accounts"]) == {"claude:a", "claude:b"}
    row_a, row_b = data["claude_accounts"]["claude:a"], data["claude_accounts"]["claude:b"]
    assert row_a["status"] == row_b["status"] == "ok"
    assert row_a["weekly"]["left_pct"] == 26.0
    assert row_a["weekly"]["leftover_pct"] == 0
    assert row_b["weekly"]["left_pct"] == 80.0
    assert row_b["weekly"]["leftover_pct"] == 57
    assert row_b["session5h"]["left_pct"] == 70.0
    assert row_b["session5h"]["leftover_pct"] == 40
    # The preferred account is the unpinned dispatch pick (#2216), not the larger leftover:
    # the served pools keep their dispatch routes, but these rows carry no pace, so no account
    # is preferred and the reason says why.
    assert (data["preferred_claude_account"], data["preferred_claude_account_reason"]) == (None, "pace_unknown")


def test_endpoint_stays_200_when_one_account_probe_fails(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path, b_fails=True)

    response = _routing_client(tmp_path).get("/api/state/routing-budget")

    assert response.status_code == 200
    rows = response.json()["claude_accounts"]
    assert rows["claude:a"]["status"] == "ok"
    assert rows["claude:a"]["weekly"]["leftover_pct"] == 0
    assert rows["claude:b"]["status"] == "unknown"
    assert rows["claude:b"]["reason_code"] == "timeout"
    assert rows["claude:b"]["weekly"]["left_pct"] is None
    assert response.json()["preferred_claude_account"] is None


def test_endpoint_payload_carries_no_account_identity_or_path(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path)

    response = _routing_client(tmp_path).get("/api/state/routing-budget")
    body = response.text

    # The rows are present, so the absence checks below are not vacuous.
    rows = response.json()["claude_accounts"]
    assert {row["status"] for row in rows.values()} == {"ok"}
    for forbidden in (
        _ACCOUNT_EMAIL,
        "example.invalid",
        "0f0e0d0c-0b0a-4908-8706-050403020100",
        *_ACCOUNT_UUIDS.values(),
        str(tmp_path),
        "account-b",
        "accountEmail",
        "accountId",
        "accountUuid",
        "CLAUDE_CONFIG_DIR",
        "config_dir",
    ):
        assert forbidden not in body, forbidden


def test_request_path_never_spawns_the_account_probe(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path, [])
    spawned: list[str] = []

    def forbidden(*_args, **_kwargs):
        spawned.append("probe")
        raise AssertionError("request path must not probe")

    monkeypatch.setattr(claude_account_usage, "probe_account", forbidden)
    monkeypatch.setattr(claude_account_usage, "_run_codexbar", forbidden)
    monkeypatch.setattr(claude_account_usage, "refresh_claude_account_usage", forbidden)
    client = _routing_client(tmp_path)

    cold = client.get("/api/state/routing-budget")
    warm = client.get("/api/state/routing-budget")
    in_process = state_router.compute_routing_budget(tasks_dir=tmp_path / "tasks")

    assert cold.status_code == warm.status_code == 200
    assert spawned == []
    assert {row["status"] for row in cold.json()["claude_accounts"].values()} == {"unknown"}
    assert set(in_process["claude_accounts"]) == {"claude:a", "claude:b"}


def test_legacy_claude_lane_is_unchanged_by_account_rows(monkeypatch, tmp_path):
    """Legacy readers see the same default-account lane with or without the new rows."""
    _configure(monkeypatch, tmp_path, [])
    _account_dirs(monkeypatch, tmp_path)  # same fixture home for both computations
    now = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)

    without_rows = state_router.compute_routing_budget(now=now, tasks_dir=tmp_path / "tasks")
    _populate_accounts(monkeypatch, tmp_path)
    with_rows = state_router.compute_routing_budget(now=now, tasks_dir=tmp_path / "tasks")

    assert set(without_rows["agents"]["claude"]) == _LEGACY_CLAUDE_LANE_KEYS
    assert json.dumps(with_rows["agents"]["claude"], sort_keys=True, default=str) == json.dumps(
        without_rows["agents"]["claude"], sort_keys=True, default=str
    )
    assert [row["lane"] for row in with_rows["ranked_by_headroom"]].count("claude") == 1
    assert not any(str(lane).startswith("claude:") for lane in with_rows["agents"])
    assert with_rows["recommendation"] == without_rows["recommendation"]


def test_withdrawn_snapshot_clears_the_account_preference():
    payload = {
        "recommendation": {"primary_agent_for_code": "claude", "warnings": []},
        "agents": {},
        "claude_accounts": {"claude:a": {"status": "ok"}},
        "preferred_claude_account": "a",
    }
    withdrawn = state_router._withdraw_routing_authorization(payload)
    assert withdrawn["preferred_claude_account"] is None
    assert withdrawn["claude_accounts"] == {"claude:a": {"status": "ok"}}


# Fails on b62a4a3243: a warm routing snapshot served the account rows frozen at compute time.
def test_warm_snapshot_serves_live_account_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: 1000.0)
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path)
    client = _routing_client(tmp_path)

    first = client.get("/api/state/routing-budget").json()
    assert first["claude_accounts"]["claude:b"]["status"] == "ok"
    assert first["preferred_claude_account"] is None

    claude_account_usage._record("b", None, "timeout")  # the next background probe of b fails
    warm = client.get("/api/state/routing-budget").json()

    assert warm["diagnostics"] == first["diagnostics"]  # served from the routing cache
    row_b = warm["claude_accounts"]["claude:b"]
    assert row_b["status"] == "ok"
    assert row_b["stale"] is False
    assert row_b["reason_code"] == "timeout"
    assert warm["preferred_claude_account"] is None


# Fails on e75cb7e113: a warm routing snapshot kept serving b's row ``ok`` and
# preferred after b's binding was removed.
def test_warm_snapshot_withholds_a_row_whose_binding_was_removed(monkeypatch, tmp_path):
    monkeypatch.setattr(state_helpers, "_ttl_clock", lambda: 1000.0)
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path)
    client = _routing_client(tmp_path)
    first = client.get("/api/state/routing-budget").json()
    assert first["claude_accounts"]["claude:b"]["status"] == "ok"

    _write_private_json(tmp_path / "claude-accounts.json", {"schema_version": 1, "accounts": {}})
    warm = client.get("/api/state/routing-budget").json()

    assert warm["diagnostics"] == first["diagnostics"]  # served from the routing cache
    row_b = warm["claude_accounts"]["claude:b"]
    # The stat-only warm read withholds the row before background validation
    # resolves the reason; it never waits for that validation to finish.
    assert (row_b["status"], row_b["reason_code"]) == ("unknown", "not_probed")
    assert row_b["weekly"]["left_pct"] is None
    assert warm["claude_accounts"]["claude:a"]["status"] == "ok"
    assert warm["preferred_claude_account"] is None

    revalidation = claude_account_usage._revalidation
    assert revalidation is not None
    revalidation.join(timeout=30)  # the background revalidation read the binding
    later = client.get("/api/state/routing-budget").json()
    row_b = later["claude_accounts"]["claude:b"]
    assert (row_b["status"], row_b["reason_code"]) == ("unknown", "claude_account_binding_missing")
    assert later["preferred_claude_account"] is None


# Fails on b62a4a3243: a 710 s old sample served 60 s later still reported ``ok``,
# its frozen age, and the account preference, past the 720 s account TTL.
def test_aged_snapshot_reads_account_freshness_at_serve_time(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "720")
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path, age_s=710)
    fields = claude_account_usage.routing_budget_fields()
    assert {row["status"] for row in fields["claude_accounts"].values()} == {"ok"}
    assert fields["preferred_claude_account"] == "b"
    snapshot = {**fields, "diagnostics": {"data_age_s": 0, "stale_threshold_s": 900}}

    served_at = time.time() + 60
    monkeypatch.setattr(time, "time", lambda: served_at)
    served = state_router._aged_routing_budget(snapshot, 60)

    row_b = served["claude_accounts"]["claude:b"]
    assert row_b["status"] == "stale"
    assert row_b["reason"] == "expired"
    assert row_b["age_s"] >= 770
    assert served["preferred_claude_account"] is None
    assert snapshot["claude_accounts"] is fields["claude_accounts"]  # the stored snapshot is not mutated


# Fails on 7f1bcc27f0 (#10646): the pre-push gate's base temp is inside the Git
# common directory, so every probe sandbox was refused and every row read unknown.
def test_account_rows_do_not_depend_on_a_base_temp_inside_git(monkeypatch, tmp_path):
    real_git_tree = claude_account_usage._git_tree
    above = tmp_path.resolve().parent  # reads as Git, as the gate's base temp does

    def git_tree(directory: Path) -> bool:
        return directory == above or real_git_tree(directory)

    monkeypatch.setattr(claude_account_usage, "_git_tree", git_tree)
    _configure(monkeypatch, tmp_path, [])
    _populate_accounts(monkeypatch, tmp_path)

    rows = _routing_client(tmp_path).get("/api/state/routing-budget").json()["claude_accounts"]

    assert {row["status"] for row in rows.values()} == {"ok"}


def test_account_rows_refuse_a_scratch_root_inside_a_git_checkout(monkeypatch, tmp_path):
    """Git a test builds below ``tmp_path`` is still judged, so the rows are refused."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    _configure(monkeypatch, tmp_path, [])
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(checkout / "scratch"))
    _populate_accounts(monkeypatch, tmp_path)

    rows = _routing_client(tmp_path).get("/api/state/routing-budget").json()["claude_accounts"]

    assert {(row["status"], row["reason_code"]) for row in rows.values()} == {("unknown", "sandbox_unavailable")}


def test_startup_warmup_fills_dispatch_routing_budget_key_cold_start_timeout(monkeypatch, tmp_path):
    """#12512 (cold-start read timeout): the startup warmup must leave the dispatch key warm.

    A dispatch launch right after a Monitor restart read a cold routing-budget
    and timed out; the warmup now fills the exact key that read uses.
    """
    ctx = fixture_context(tmp_path)
    (ctx.roots.batch_state_dir / "tasks").mkdir(parents=True)
    monkeypatch.setattr(state_router, "compute_routing_budget", lambda **_kw: {"agents": {}})

    key = state_router._ctx_cache_key(ctx, "routing-budget", "dispatch", 0)
    assert state_helpers.cache_get(key, state_router.ROUTING_BUDGET_TTL_S) is None

    state_router._run_state_scan_warmup(ctx)

    assert state_helpers.cache_get(key, state_router.ROUTING_BUDGET_TTL_S) is not None


def _write_gemini_api_run(tasks: Path, name: str, started: datetime, provider: str = "gemini-a", **overrides) -> None:
    record = {
        "schema_version": 2, "task_id": name, "run_nonce": f"fixture-{name}", "agent": "opencode",
        "provider": provider, "model": "gemini-4-neon-high", "status": "done", "started_at": started.isoformat(),
        "usage": {"input": 1_000_000, "output": 100_000, "reasoning": 100_000, "cache": {"read": 1_000_000, "write": 0}},
        "provider_terminal_failure": False,
        **overrides,
    }
    (tasks / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_gemini_api_credit_is_metered_per_account_and_unknown_never_reads_full(monkeypatch, tmp_path):
    """Defect classes: the two Google accounts' credit pooled or crossed, other routes' runs priced as Gemini
    spend, an unbound account or an unpriced run shown as credit left, and the Codex estimate changed by the
    shared scan."""
    _configure(monkeypatch, tmp_path, [])
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    tasks = _codex_api_credit_fixture(monkeypatch, tmp_path, (today - timedelta(days=1)).date())
    key_file = tmp_path / "fixture-a.key"
    key_file.write_text("fixture-gemini-credential\n", encoding="ascii")
    key_file.chmod(0o600)
    binding = tmp_path / "gemini_api_accounts.json"
    def bind(observed_on, valid_until):
        binding.write_text(json.dumps({"schema_version": 1, "accounts": {"a": {
            "key_file": str(key_file), "budget_usd": 100, "observed_at": f"{observed_on.isoformat()}T00:00:00Z",
            "valid_until": valid_until.isoformat()}}}), encoding="utf-8")

    bind(today.date(), today.date() + timedelta(days=30))
    binding.chmod(0o600)
    monkeypatch.setenv("LU_GEMINI_API_ACCOUNTS_FILE", str(binding))
    _write_gemini_api_run(tasks, "neon-a", today)
    _write_gemini_api_run(tasks, "neon-b", today, provider="gemini-b")
    _write_gemini_api_run(tasks, "deepseek", today, provider="deepseek")
    _write_gemini_api_run(tasks, "before-grant", today - timedelta(seconds=2),
                          finished_at=(today - timedelta(seconds=1)).isoformat())
    _write_gemini_api_run(tasks, "refused", today, status="failed", usage=None, never_started_reason="fixture")
    _write_codex_api_run(tasks, "codex-priced", today)

    with _routing_client(tmp_path) as client:
        def reading() -> dict:
            state_helpers.cache_invalidate()
            response = client.get("/api/state/routing-budget")
            assert response.status_code == 200
            result = response.json()
            assert "gemini-a" not in result["api_accounts"]
            return result

        served = reading()
        neon = served["gemini_api_credit"]
        # 1M uncached input x $3 + 1M cached x $0.15 + (100k output + 100k thinking) x $15 per million.
        assert (neon["a"]["usage_usd"], neon["a"]["estimated_remaining_usd"]) == (6.15, 93.85)
        assert (neon["a"]["status"], neon["a"]["reference_budget_usd"], neon["a"]["starts_on"]) == (
            "cool", 100, today.date().isoformat())
        assert neon["a"]["valid_until"] == (today.date() + timedelta(days=30)).isoformat()
        assert neon["b"]["balance_probe_state"] == "binding_unavailable"
        assert neon["b"]["status"] == "unknown" and neon["b"]["estimated_remaining_usd"] is None
        assert served["codex_api_credit"]["usage_usd"] == 2.62  # the shared scan leaves the Codex estimate as is
        assert "fixture-gemini-credential" not in json.dumps(served) and str(key_file) not in json.dumps(served)

        _write_gemini_api_run(tasks, "crashed", today, status="failed", usage=None)
        incomplete = reading()["gemini_api_credit"]["a"]
        assert (incomplete["balance_probe_state"], incomplete["status"]) == ("incomplete_estimate", "unknown")
        assert incomplete["estimated_remaining_usd"] is None and incomplete["unpriced_runs"] == 1

        # Past the binding's validity the oldest included grant may have expired: unknown, never credit left.
        (tasks / "crashed.json").unlink()
        bind(today.date() - timedelta(days=40), today.date() - timedelta(days=1))
        expired = reading()["gemini_api_credit"]["a"]
        assert (expired["balance_probe_state"], expired["status"]) == ("credit_validity_ended", "unknown")
        assert expired["estimated_remaining_usd"] is None


def test_served_gemini_api_row_withdraws_credit_after_validity_or_when_stale():
    """Defect class (review F4): a snapshot computed before the validity ended, or one past the stale threshold,
    is served from cache with credit left after the account's grant may have lapsed."""
    today = datetime.now(UTC).date()

    def row(valid_until):
        return {"status": "cool", "freshness": "fresh", "age_s": 0.0, "balance_probe_state": "ok",
                "estimated_remaining_usd": 50.0, "valid_until": valid_until.isoformat()}

    snapshot = {"gemini_api_credit": {"a": row(today - timedelta(days=1)), "b": row(today),
                                      "c": {"balance_probe_state": "binding_unavailable", "status": "unknown",
                                            "age_s": None}},
                "diagnostics": {"data_age_s": 0, "stale_threshold_s": 900}}
    served = state_router._aged_routing_budget(snapshot, 30, claude_fields={})["gemini_api_credit"]
    assert (served["a"]["balance_probe_state"], served["a"]["status"], served["a"]["estimated_remaining_usd"]) == (
        "credit_validity_ended", "unknown", None)
    assert (served["b"]["status"], served["b"]["estimated_remaining_usd"], served["b"]["age_s"]) == ("cool", 50.0, 30)
    assert served["c"] == snapshot["gemini_api_credit"]["c"]
    stale = state_router._aged_routing_budget(snapshot, 1800, claude_fields={})["gemini_api_credit"]["b"]
    assert (stale["freshness"], stale["status"], stale["estimated_remaining_usd"]) == ("stale", "unknown", None)
    assert snapshot["gemini_api_credit"]["b"]["estimated_remaining_usd"] == 50.0  # the stored snapshot is unchanged


def _collect_bound_budget(root: Path) -> None:
    """Collect through the production router and SQLite writer in a separate interpreter."""
    from lu_machinery import host_context
    from lu_machinery.api.snapshot_collector import SnapshotCollector
    from lu_machinery.api.snapshot_store import SNAPSHOT_SPECS_BY_KEY

    with pytest.MonkeyPatch.context() as patch:
        # Spawn inherits the fixture state root but not conftest's in-memory host isolation.
        patch.setattr(host_context, "DEFAULT_PATH", root / "absent-host-binding" / "host.v1.json")
        _configure(patch, root, [])
        patch.setattr(claude_account_usage, "_is_probe_owner", lambda: True)
        _populate_accounts(patch, root, age_s=30)
        collector = SnapshotCollector(fixture_context(root), app=_routing_client(root).app)
        try:
            assert asyncio.run(collector.collect_one(SNAPSHOT_SPECS_BY_KEY["routing-budget:dispatch"]))
        finally:
            collector.writer.close()


def test_refresh_cannot_lose_or_renew_a_separate_collectors_bound_account(tmp_path, monkeypatch):
    import multiprocessing

    from lu_machinery.api import snapshot_store
    from lu_machinery.api.main import create_app
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount, account_weekly_used_pct

    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "120")
    process = multiprocessing.get_context("spawn").Process(target=_collect_bound_budget, args=(tmp_path,))
    process.start()
    process.join(45)
    assert process.exitcode == 0
    app = create_app(fixture_context(tmp_path), snapshot_mode="snapshot", collector_mode="external")
    kicks = []
    monkeypatch.setattr(state_router, "trigger_background_refresh", lambda: kicks.append(True))
    path = "/api/state/routing-budget"
    refresh = path + "?fresh_codexbar=true"
    account = ClaudeAccount("b", "record")
    with _local_client(app) as client:
        assert client.get(refresh, headers={"Origin": "https://example.invalid"}).status_code == 403
        observed = client.get(path).json()["claude_accounts"]["claude:b"]["updated"]
        assert observed
        for elapsed, expected in ((0, 20.0), (100, None)):
            now = time.time() + elapsed
            monkeypatch.setattr(snapshot_store, "time", SimpleNamespace(time=lambda now=now: now))
            for url in (path, refresh):
                response = client.get(url)
                assert not kicks
                assert response.headers["X-Snapshot-Source"] == "store"
                data = response.json()
                row = data["claude_accounts"]["claude:b"]
                assert row["updated"] == observed and row["age_s"] >= 30 + elapsed
                assert row["stale"] is (expected is None)
                assert account_weekly_used_pct(data, account=account) == expected


@pytest.mark.parametrize("updated", [None, "invalid", "2099-01-01T00:00:00Z"])
def test_stored_invalid_source_time_cannot_authorize_an_account(updated):
    from lu_machinery.api import snapshot_store
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount, account_weekly_used_pct
    from tests.helpers.claude_account_fixtures import account_row

    row = {**account_row(66), "status": "ok", "stale": False, "age_s": 1.0, "updated": updated}
    budget = {"claude_accounts": {"claude:b": row}, "preferred_claude_account": "b"}
    snapshot_store._age_stored_accounts(budget, now=time.time(), expired=False)
    assert row["status"] == "unknown" and row["reason_code"] == "bad_timestamp"
    assert budget["preferred_claude_account"] is None
    assert account_weekly_used_pct(budget, account=ClaudeAccount("b", "record")) is None


def test_expired_sample_cannot_return_through_host_fallback_or_subscription_copy(monkeypatch):
    from lu_machinery.api import snapshot_store
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount, account_weekly_used_pct
    from tests.helpers.claude_account_fixtures import account_row

    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "120")
    observed = datetime.now(UTC).replace(microsecond=0)
    stamp = observed.isoformat().replace("+00:00", "Z")
    host = {"freshness": "fresh", "stale": False, "weekly_used_pct": 45, "fetched_at": stamp}
    copies = [{"account": name, "reading": {"status": "fresh", "read_at": stamp}} for name in ("Claude a", "Claude b")]
    copies[1]["reading"]["read_at"] = (observed + timedelta(seconds=30)).isoformat()
    data = {
        "agents": {"claude": {"codexbar": host}},
        "claude_accounts": {"claude:a": {**account_row(55), "updated": stamp}},
        "subscriptions": {"providers": [{"provider": "claude", "accounts": copies}]},
    }
    snapshot_store._age_stored_accounts(data, now=observed.timestamp() + 120, expired=False)
    assert account_weekly_used_pct(data, account=ClaudeAccount("a", "record")) is None
    assert copies[0]["reading"]["status"] == "stale"
    assert copies[1]["reading"]["status"] == "fresh"


def test_stored_lane_without_account_row_supplies_headroom_only_until_its_own_ttl(monkeypatch):
    from lu_machinery.api import snapshot_store
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount, account_weekly_used_pct

    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "120")
    observed = datetime.now(UTC).replace(microsecond=0)
    probe = {"freshness": "fresh", "stale": False, "weekly_used_pct": 45, "fetched_at": observed.isoformat()}
    data = {"agents": {"claude": {"codexbar": probe}}}
    for elapsed, expected in ((119, 45), (120, None)):
        snapshot_store._age_stored_accounts(data, now=observed.timestamp() + elapsed, expired=False)
        assert probe["age_s"] == elapsed
        assert account_weekly_used_pct(data, account=ClaudeAccount("a", "record")) == expected
        assert account_weekly_used_pct(data, account=ClaudeAccount("b", "record")) is None


@pytest.mark.parametrize("stamp", [None, "bad", "2026-01-01", "2099-01-01T00:00:00Z"])
def test_stored_claude_copy_with_unusable_time_cannot_borrow_the_accounts_age(stamp):
    from lu_machinery.api import snapshot_store
    from tests.helpers.claude_account_fixtures import account_row

    probe = {"freshness": "fresh", "stale": False, "age_s": 1, "weekly_used_pct": 45, "fetched_at": stamp}
    reading = {"status": "fresh", "age_s": 1, "read_at": stamp}
    data = {
        "agents": {"claude": {"codexbar": probe}},
        "claude_accounts": {"claude:a": account_row(55)},
        "subscriptions": {"providers": [{"provider": "claude", "accounts": [{"account": "Claude a", "reading": reading}]}]},
    }
    snapshot_store._age_stored_accounts(data, now=time.time(), expired=False)
    assert (probe["freshness"], probe["stale"], probe["age_s"]) == ("stale_last_good", True, None)
    assert (reading["status"], reading["age_s"]) == ("stale", None)
    assert probe["weekly_used_pct"] == 45 and probe["fetched_at"] == reading["read_at"] == stamp


@pytest.mark.parametrize("conflict", ["account", "lane", "probe", "age"])
def test_stored_fresh_label_cannot_override_contradictory_evidence(monkeypatch, conflict):
    from lu_machinery.api import snapshot_store
    from tests.helpers.claude_account_fixtures import account_row

    monkeypatch.setenv("CODEXBAR_CACHE_TTL_S", "120")
    observed = datetime.now(UTC).replace(microsecond=0)
    stamp = observed.isoformat()
    row = {**account_row(55), "updated": stamp.replace("+00:00", "Z"), "age_s": 0, "stale": conflict == "account"}
    probe = {"freshness": "fresh", "stale": conflict == "probe", "fetched_at": stamp}
    lane = {"codexbar": probe, "age_s": 120 if conflict == "age" else 0, "stale": conflict == "lane"}
    copies = [{"account": name, "reading": {"status": "fresh", "read_at": stamp}} for name in ("Claude a", "Claude b")]
    data = {
        "claude_accounts": {"claude:a": row}, "agents": {"claude": lane},
        "subscriptions": {"providers": [{"provider": "claude", "accounts": copies}]},
    }
    snapshot_store._age_stored_accounts(data, now=observed.timestamp() + 10, expired=False)
    assert probe["freshness"] == lane["freshness"] == "stale_last_good"
    assert probe["stale"] is lane["stale"] is True
    assert copies[0]["reading"]["status"] == ("stale" if conflict == "account" else "fresh")
    assert copies[1]["reading"]["status"] == "fresh"
