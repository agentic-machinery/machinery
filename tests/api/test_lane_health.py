"""Tests for lane health tracking and the routing-budget overlay."""

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.api import codexbar_usage as codexbar_usage_mod
from lu_machinery.api import state_helpers, state_router
from lu_machinery.api.lane_health import (
    BASIS_RECENT_TASKS,
    BASIS_SCAN_OBSERVED_IDLE,
    BASIS_SCAN_UNAVAILABLE,
    compute_lane_health,
    is_spawn_phase_failure,
    sanitize_error_excerpt,
    scan_lane_health,
)
from lu_machinery.dispatcher import pool_selector
from lu_machinery.fleet.claude_account_lane import (
    CLAUDE_FORMAL_REVIEW_HEALTH,
    AccountRequired,
    account_from_record,
    bind_snapshot,
)
from lu_machinery.review.reviewer_resolver import ResolverInputs, evaluate_candidate, review_candidates
from lu_machinery.telemetry.cost_report import CostRecord


def test_is_spawn_phase_failure():
    # Spawn failure: status failed, non-zero returncode, short duration
    assert is_spawn_phase_failure({"status": "failed", "returncode": 1, "duration_s": 10}) is True
    assert is_spawn_phase_failure({"status": "error", "returncode": 2, "duration_s": 119}) is True
    assert is_spawn_phase_failure({"schema_version": 2, "status": "crashed", "returncode": -9, "duration_s": 10}) is True

    # Long duration -> not a spawn failure
    assert is_spawn_phase_failure({"status": "failed", "returncode": 1, "duration_s": 120}) is False
    assert is_spawn_phase_failure({"status": "failed", "returncode": 1, "duration_s": 300}) is False

    # Clean exit (returncode == 0) -> not a spawn failure
    assert is_spawn_phase_failure({"status": "failed", "returncode": 0, "duration_s": 10}) is False

    # Status needs_finalize -> not a spawn failure
    assert is_spawn_phase_failure({"status": "needs_finalize", "returncode": 1, "duration_s": 10}) is False

    # no_deliverable is a completion-contract failure, not a provider spawn failure.
    assert is_spawn_phase_failure({"status": "no_deliverable", "returncode": 1, "duration_s": 10}) is False

    # Active/running task (no returncode) -> not a spawn failure
    assert is_spawn_phase_failure({"status": "running", "returncode": None, "duration_s": None}) is False


@pytest.mark.parametrize("overrides", [
    {"status": "future"}, {"duration_s": "unknown"}, {"duration_s": None}, {"returncode": "unknown"},
])
def test_unknown_v2_outcome_cannot_reset_legacy_failure_streak(tmp_path, overrides):
    """Unrecognized outcomes must not mask known failures or crash lane health."""
    now = datetime.now(UTC)
    for i in range(2):
        _write_task(tmp_path, f"legacy-{i}", "codex", "failed", 1, 10, now - timedelta(minutes=i + 2))
    recent = {"task_id": "v2", "schema_version": 2, "agent": "codex", "status": "done",
              "returncode": 0, "duration_s": 10, "started_at": now.isoformat(), **overrides}
    (tmp_path / "v2.json").write_text(json.dumps(recent))
    assert compute_lane_health(tmp_path, now=now)["codex"]["consecutive_failures"] == 2


def _write_task(
    tmp_path: Path,
    task_id: str,
    agent: str,
    status: str,
    returncode: int | None,
    duration_s: float | None,
    started_at: datetime,
    stderr_excerpt: str | None = None,
) -> None:
    task_file = tmp_path / f"{task_id}.json"
    data = {
        "task_id": task_id,
        "agent": agent,
        "status": status,
        "returncode": returncode,
        "duration_s": duration_s,
        "started_at": started_at.isoformat().replace("+00:00", "Z"),
    }
    if stderr_excerpt is not None:
        data["stderr_excerpt"] = stderr_excerpt
    task_file.write_text(json.dumps(data), encoding="utf-8")


def test_sanitize_error_excerpt():
    assert sanitize_error_excerpt(None) is None
    assert sanitize_error_excerpt(42) is None
    assert sanitize_error_excerpt("   \n  ") is None
    # ANSI color escapes (opencode's red Error banner) are stripped and
    # whitespace collapsed to a single line (#8514).
    raw = '\x1b[91m\x1b[1mError: \x1b[0m{\n  "name": "UnknownError",\n  "data": {"message": "Unexpected server error."}\n}'
    assert (
        sanitize_error_excerpt(raw)
        == 'Error: { "name": "UnknownError", "data": {"message": "Unexpected server error."} }'
    )
    # Excerpts are capped so routing-budget payloads stay small.
    long_raw = "x" * 500
    assert len(sanitize_error_excerpt(long_raw)) == 200


def test_compute_lane_health_carries_newest_error_text(tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    _write_task(
        tmp_path,
        "ds-1",
        "deepseek",
        "failed",
        1,
        16.0,
        now - timedelta(minutes=30),
        stderr_excerpt='\x1b[91mError:\x1b[0m {"name": "UnknownError", "ref": "err_old"}',
    )
    _write_task(
        tmp_path,
        "ds-2",
        "deepseek",
        "failed",
        1,
        11.0,
        now - timedelta(minutes=5),
        stderr_excerpt='\x1b[91mError:\x1b[0m {"name": "UnknownError", "ref": "err_new"}',
    )
    newest_path = tmp_path / "ds-2.json"
    newest = json.loads(newest_path.read_text())
    newest.update(schema_version=2, error=newest.pop("stderr_excerpt"))
    newest_path.write_text(json.dumps(newest))
    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "ds-1.json").rename(archive / "ds-1.json")

    health = compute_lane_health(tmp_path, now=now)
    record = health["deepseek"]
    assert record["healthy"] is False
    assert record["consecutive_failures"] == 2
    # Newest streak failure wins; ANSI stripped; single line.
    assert record["last_error"] == 'Error: {"name": "UnknownError", "ref": "err_new"}'


def test_routing_budget_attaches_health_to_api_accounts(monkeypatch, tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(state_router, "_load_agent_budgets", lambda budget_config_path=None, **_: ({}, []))
    monkeypatch.setattr(
        state_router, "scan_lane_health", lambda _tasks_dir, now=None: scan_lane_health(tmp_path, now=now)
    )
    monkeypatch.setattr(state_router, "load_cost_records", lambda **_kwargs: [])
    monkeypatch.setattr(
        state_router.delegate_api,
        "list_delegate_tasks",
        lambda **_kwargs: {"tasks": []},
    )

    _write_task(
        tmp_path,
        "ds-1",
        "deepseek",
        "failed",
        1,
        16.0,
        now - timedelta(minutes=45),
        stderr_excerpt="UnknownError Unexpected server error",
    )
    _write_task(
        tmp_path,
        "ds-2",
        "deepseek",
        "failed",
        1,
        11.0,
        now - timedelta(minutes=15),
        stderr_excerpt="UnknownError Unexpected server error",
    )

    budget = state_router.compute_routing_budget(
        now,
        tasks_dir=tmp_path,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )

    # API lanes are not in the subscription ``agents`` dict — their health must
    # ride the api_accounts payload so capacity_pick can demote them (#8514).
    account = budget["api_accounts"]["deepseek"]
    assert account["health"]["healthy"] is False
    assert account["health"]["consecutive_failures"] == 2
    assert account["health"]["last_error"] == "UnknownError Unexpected server error"


def test_compute_lane_health_consecutive_failures(tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    # Write 2 spawn failures for Claude in window
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 15.0, now - timedelta(minutes=45))
    _write_task(tmp_path, "task-2", "claude", "failed", 2, 20.0, now - timedelta(minutes=15))
    # An active v2 record with partial exit telemetry cannot reset the streak.
    _write_task(tmp_path, "active", "claude", "running", 0, 10.0, now - timedelta(minutes=1))
    active = tmp_path / "active.json"
    active.write_text(json.dumps({**json.loads(active.read_text()), "schema_version": 2}))

    health = compute_lane_health(tmp_path, now=now)
    assert health["claude"]["healthy"] is False
    assert health["claude"]["consecutive_failures"] == 2
    assert health["claude"]["span_minutes"] == 45


def test_compute_lane_health_outside_window(tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    # Write 1 spawn failure outside window (130m ago) and 1 inside (15m ago)
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 15.0, now - timedelta(minutes=130))
    _write_task(tmp_path, "task-2", "claude", "failed", 2, 20.0, now - timedelta(minutes=15))

    health = compute_lane_health(tmp_path, now=now)
    # Should only count the inside failure, so consecutive_failures = 1
    assert health.get("claude", {}).get("healthy", True) is True
    assert health.get("claude", {}).get("consecutive_failures", 0) == 1


def test_compute_lane_health_success_breaks_streak(tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    # failure -> success -> failure
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 10.0, now - timedelta(minutes=50))
    _write_task(tmp_path, "task-2", "claude", "complete", 0, 120.0, now - timedelta(minutes=30))
    _write_task(tmp_path, "task-3", "claude", "failed", 1, 10.0, now - timedelta(minutes=10))

    health = compute_lane_health(tmp_path, now=now)
    # Streak broken by the success (task-2), so only 1 consecutive failure at the end
    assert health.get("claude", {}).get("healthy", True) is True
    assert health.get("claude", {}).get("consecutive_failures", 0) == 1


def test_compute_lane_health_corrupted_json(tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    # One valid task failure
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 10.0, now - timedelta(minutes=10))
    # One corrupted file
    (tmp_path / "corrupted.json").write_text("{invalid json", encoding="utf-8")

    # Fail-open: should still run and return the stats of the valid one without crashing
    health = compute_lane_health(tmp_path, now=now)
    assert health.get("claude", {}).get("consecutive_failures", 0) == 1


def test_routing_budget_demotes_unhealthy(monkeypatch, tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)

    # Configure mock budgets (empty budget or mock loaded)
    monkeypatch.setattr(state_router, "_load_agent_budgets", lambda budget_config_path=None, **_: ({}, []))
    monkeypatch.setattr(
        state_router, "scan_lane_health", lambda _tasks_dir, now=None: scan_lane_health(tmp_path, now=now)
    )
    monkeypatch.setattr(state_router, "load_cost_records", lambda **_kwargs: [])
    monkeypatch.setattr(
        state_router.delegate_api,
        "list_delegate_tasks",
        lambda **_kwargs: {"tasks": []},
    )

    # Claude unhealthy (2 failures)
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 10.0, now - timedelta(minutes=45))
    _write_task(tmp_path, "task-2", "claude", "failed", 1, 10.0, now - timedelta(minutes=15))

    budget = state_router.compute_routing_budget(
        now,
        tasks_dir=tmp_path,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )

    assert budget["agents"]["claude"]["health"]["healthy"] is False
    assert budget["agents"]["claude"]["health"]["consecutive_failures"] == 2

    # Verify demotion: claude must be at the bottom of ranked_by_headroom
    ranked = budget["ranked_by_headroom"]
    assert ranked[-1]["lane"] == "claude"
    assert ranked[-1]["health"]["healthy"] is False


def _mock_cost_record(agent: str, cost_usd: float, mtime: datetime) -> CostRecord:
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


def _configure_test_budgets(monkeypatch, tmp_path: Path, records: list[CostRecord]) -> Path:
    budget_path = tmp_path / "agent_budgets.yaml"
    budget_path.write_text(
        """
claude:
  interactive:
    weekly_cap_usd: 100
codex:
  weekly_cap_usd: 100
gemini:
  weekly_cap_usd: 100
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        state_router,
        "_load_agent_budgets",
        lambda budget_config_path=None, **_: state_router._read_agent_budgets_file(budget_path),
    )
    monkeypatch.setattr(
        state_router,
        "scan_lane_health",
        lambda _tasks_dir, now=None: scan_lane_health(tmp_path, now=now),
    )
    monkeypatch.setattr(state_router, "load_cost_records", lambda **_kwargs: records)
    # These tests exercise ledger burn plus task-file health. Keep process-global
    # CodexBar cache entries and host agent-runtime JSONL from changing that
    # deliberately narrow fixture when the module runs inside a full CI shard.
    monkeypatch.setattr(state_router, "get_provider_usage_data", lambda _provider: None)
    monkeypatch.setattr(state_router, "get_cursor_lane_usage", lambda: None)
    monkeypatch.setattr(
        state_router,
        "summarize_lane_runtime",
        lambda _provider, **_kwargs: {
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
        },
    )
    monkeypatch.setattr(
        state_router.delegate_api,
        "list_delegate_tasks",
        lambda **_kwargs: {"tasks": []},
    )
    return budget_path


def test_recommendation_skips_unhealthy_lane(monkeypatch, tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    records = [
        _mock_cost_record("claude (interactive)", 10.0, now - timedelta(hours=1)),
        _mock_cost_record("codex (gpt-5.5)", 20.0, now - timedelta(hours=1)),
        _mock_cost_record("gemini (pro)", 30.0, now - timedelta(hours=1)),
    ]
    _budget_path = _configure_test_budgets(monkeypatch, tmp_path, records)

    # Claude unhealthy (2 failures)
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 10.0, now - timedelta(minutes=45))
    _write_task(tmp_path, "task-2", "claude", "failed", 1, 10.0, now - timedelta(minutes=15))

    budget = state_router.compute_routing_budget(
        now,
        budget_config_path=_budget_path,
        tasks_dir=tmp_path,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    rec = budget["recommendation"]

    # Claude has lowest burn (10% vs Codex 20%), but since Claude is unhealthy,
    # recommendation should skip to Codex.
    assert rec["primary_agent_for_code"] == "codex"
    assert any("lane claude skipped for recommendation: 2 spawn failures in 45m" in w for w in rec["warnings"])


def test_recommendation_ignores_seeded_external_telemetry_cache(monkeypatch, tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    records = [
        _mock_cost_record("claude (interactive)", 10.0, now - timedelta(hours=1)),
        _mock_cost_record("codex (gpt-5.5)", 20.0, now - timedelta(hours=1)),
        _mock_cost_record("gemini (pro)", 30.0, now - timedelta(hours=1)),
    ]
    poisoned_codex_usage = {
        "status": "healthy",
        "lane": "codex",
        "weekly_used_pct": 95.0,
    }
    observed_at = time.monotonic()
    monkeypatch.setitem(
        state_helpers._ttl_cache,
        "codexbar_usage:codex",
        (observed_at, poisoned_codex_usage),
    )
    monkeypatch.setitem(
        codexbar_usage_mod._last_good_data,
        "codex",
        (observed_at, poisoned_codex_usage),
    )
    assert codexbar_usage_mod.get_provider_usage_data("codex")["weekly_used_pct"] == 95.0

    _budget_path = _configure_test_budgets(monkeypatch, tmp_path, records)
    _write_task(tmp_path, "task-1", "claude", "failed", 1, 10.0, now - timedelta(minutes=45))
    _write_task(tmp_path, "task-2", "claude", "failed", 1, 10.0, now - timedelta(minutes=15))

    budget = state_router.compute_routing_budget(
        now,
        budget_config_path=_budget_path,
        tasks_dir=tmp_path,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )

    assert budget["agents"]["codex"]["burn_pct_7d"] == 20.0
    assert budget["recommendation"]["primary_agent_for_code"] == "codex"


def test_recommendation_all_unhealthy_fallback(monkeypatch, tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    records = [
        _mock_cost_record("claude (interactive)", 10.0, now - timedelta(hours=1)),
        _mock_cost_record("codex (gpt-5.5)", 20.0, now - timedelta(hours=1)),
        _mock_cost_record("gemini (pro)", 30.0, now - timedelta(hours=1)),
    ]
    _budget_path = _configure_test_budgets(monkeypatch, tmp_path, records)

    # Every subscription lane is unhealthy (2 failures each).
    for agent in state_router.SUBSCRIPTION_LANES:
        _write_task(tmp_path, f"task-{agent}-1", agent, "failed", 1, 10.0, now - timedelta(minutes=45))
        _write_task(tmp_path, f"task-{agent}-2", agent, "failed", 1, 10.0, now - timedelta(minutes=15))

    budget = state_router.compute_routing_budget(
        now,
        budget_config_path=_budget_path,
        tasks_dir=tmp_path,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    rec = budget["recommendation"]

    # The picker marks every unhealthy candidate AVOID; none may be recommended.
    assert rec["primary_agent_for_code"] is None
    assert any("all lanes unhealthy — no usable recommendation" in w for w in rec["warnings"])


def test_recommendation_no_health_fields_anywhere(monkeypatch, tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    records = [
        _mock_cost_record("claude (interactive)", 10.0, now - timedelta(hours=1)),
        _mock_cost_record("codex (gpt-5.5)", 20.0, now - timedelta(hours=1)),
        _mock_cost_record("gemini (pro)", 30.0, now - timedelta(hours=1)),
    ]
    _budget_path = _configure_test_budgets(monkeypatch, tmp_path, records)

    # No task failures written -> no health fields present on agents (mock health absent scenario)
    # We can also call _recommend_agent directly with health removed to verify fail-open
    agents = {
        "claude": {
            "spent_7d_usd": 10.0,
            "weekly_cap_usd": 100.0,
            "burn_pct_7d": 10.0,
            "status": "cool",
            "interactive": {"status": "cool", "burn_pct_7d": 10.0},
        },
        "codex": {
            "spent_7d_usd": 20.0,
            "weekly_cap_usd": 100.0,
            "burn_pct_7d": 20.0,
            "status": "cool",
        },
    }
    warnings = []
    rec = state_router._recommend_agent(
        agents,
        warnings,
        current_time=now,
        records_loaded=len(records),
        authoritative_data_available=False,
    )
    # Absent health and headroom are unknown: the shared lane tie-break chooses
    # Codex, without presenting its health as verified (#9740 F4, #10279).
    assert rec["primary_agent_for_code"] == "codex"
    assert not any("skipped" in w for w in rec["warnings"])
    assert not any("unhealthy" in w for w in rec["warnings"])
    assert any("recommendation is not health-verified" in w for w in rec["warnings"])


# --- #9740 A1: typed scan outcome --------------------------------------------


def test_scan_outcome_distinguishes_idle_observed_from_scan_unavailable(tmp_path):
    now = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
    _write_task(tmp_path, "c-1", "claude", "failed", 1, 10.0, now - timedelta(minutes=30))
    _write_task(tmp_path, "c-2", "claude", "failed", 1, 10.0, now - timedelta(minutes=10))
    _write_task(tmp_path, "pending", "cursor", "spawning", None, None, now - timedelta(minutes=1))
    _write_task(tmp_path, "incomplete", "gemini", "crashed", None, None, now - timedelta(minutes=1))
    scan = scan_lane_health(tmp_path, now=now)
    assert scan.observed is True
    assert scan.records == compute_lane_health(tmp_path, now=now)
    assert scan.health_for("claude")["healthy"] is False
    assert scan.health_for("claude")["basis"] == BASIS_RECENT_TASKS
    assert scan.health_for("cursor")["healthy"] is None
    assert scan.health_for("gemini")["healthy"] is None
    idle = scan.health_for("codex")
    assert idle["healthy"] is True and idle["basis"] == BASIS_SCAN_OBSERVED_IDLE

    missing = scan_lane_health(tmp_path / "absent", now=now)
    assert missing.observed is False and missing.records == {}
    unknown = missing.health_for("codex")
    assert unknown["healthy"] is None and unknown["consecutive_failures"] is None
    assert unknown["basis"] == BASIS_SCAN_UNAVAILABLE
    assert str(tmp_path) not in json.dumps(unknown)


def _budget_with_tasks_dir(monkeypatch, tmp_path, tasks_dir):
    monkeypatch.setattr(state_router, "_load_agent_budgets", lambda budget_config_path=None, **_: ({}, []))
    monkeypatch.setattr(state_router, "load_cost_records", lambda **_kwargs: [])
    monkeypatch.setattr(state_router.delegate_api, "list_delegate_tasks", lambda **_kwargs: {"tasks": []})
    return state_router.compute_routing_budget(
        datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC),
        tasks_dir=tasks_dir,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )


def test_producer_publishes_idle_scan_observed_lanes_as_healthy(monkeypatch, tmp_path):
    """A1: a successful scan with no recent tasks is observed healthy, everywhere it is published."""
    (tmp_path / "tasks").mkdir()
    budget = _budget_with_tasks_dir(monkeypatch, tmp_path, tmp_path / "tasks")
    for lane in state_router.SUBSCRIPTION_LANES:
        health = budget["agents"][lane]["health"]
        assert health["healthy"] is True and health["basis"] == BASIS_SCAN_OBSERVED_IDLE, lane
    assert budget["api_accounts"]["deepseek"]["health"]["basis"] == BASIS_SCAN_OBSERVED_IDLE


def test_producer_never_fills_in_healthy_for_a_scan_error(monkeypatch, tmp_path):
    """A1/F4: the scan-unknown case drops the ``healthy: True`` fill-in in agents, API accounts and ranking."""
    budget = _budget_with_tasks_dir(monkeypatch, tmp_path, tmp_path / "missing-tasks")
    for lane in state_router.SUBSCRIPTION_LANES:
        health = budget["agents"][lane]["health"]
        assert health["healthy"] is None and health["basis"] == BASIS_SCAN_UNAVAILABLE, lane
        assert budget["agents"][lane]["routing_facts"]["health"] == "unknown"
    assert budget["api_accounts"]["deepseek"]["health"]["healthy"] is None
    assert all(item["health"]["healthy"] is not True for item in budget["ranked_by_headroom"])


def test_ranked_view_orders_healthy_then_unknown_then_unhealthy():
    items = [
        {"lane": "a", "health": {"healthy": False}},
        {"lane": "b", "health": {"healthy": None}},
        {"lane": "c", "health": {"healthy": True}},
        {"lane": "d"},
    ]
    assert [item["lane"] for item in sorted(items, key=state_router._health_rank)] == ["c", "b", "d", "a"]


def test_recommendation_prefers_established_health_over_unknown():
    agents = {
        "claude": {"status": "cool", "burn_pct_7d": 5.0, "interactive": {"status": "cool", "burn_pct_7d": 5.0}},
        "codex": {
            "status": "cool",
            "burn_pct_7d": 30.0,
            "health": {"healthy": True, "basis": BASIS_SCAN_OBSERVED_IDLE},
        },
    }
    rec = state_router._recommend_agent(agents, [], records_loaded=1, authoritative_data_available=True)
    assert rec["primary_agent_for_code"] == "codex"
    assert any("lane health unknown for claude" in warning for warning in rec["warnings"])


@pytest.mark.parametrize("agent, model, lane", [
    ("cursor", "grok-4.7-high", "cursor"),
    ("agy", "gemini-4-neon-high", "gemini"),
])
def test_formal_review_failure_streak_trips_after_two_failures_and_done_review_clears(
    monkeypatch, tmp_path, agent, model, lane,
):
    """Slow formal-review failures must affect review eligibility independently of coding health."""
    now = datetime.now(UTC)

    def settle(task_id, minutes_ago, status, *, formal_review=True, **overrides):
        record = {
            "task_id": task_id,
            "schema_version": 2,
            "agent": agent,
            "model": model,
            "started_at": (now - timedelta(minutes=minutes_ago)).isoformat(),
            "status": status,
            "returncode": 0 if status == "done" else 1,
            "duration_s": 900,
            "require_review_verdict": formal_review,
            "review_profile": "code",
            **overrides,
        }
        (tmp_path / f"{task_id}.json").write_text(json.dumps(record), encoding="utf-8")

    budget_path = _configure_test_budgets(monkeypatch, tmp_path, [])

    def published_health():
        budget = state_router.compute_routing_budget(
            now, budget_config_path=budget_path, tasks_dir=tmp_path,
            project_root=tmp_path, curriculum_root=tmp_path, batch_state_dir=tmp_path,
        )
        return state_router._public_routing_budget(budget)["agents"][lane]["health"]

    if lane == "gemini":
        settle("unknown-model", 110, "failed", model="unknown")
        settle("missing-model", 105, "failed", model=None)
        assert "formal_review_healthy" not in published_health()

    settle("review-failed", 100, "failed")
    settle("coding-failed", 95, "failed", formal_review=False)
    settle("review-refused", 94, "failed", returncode=None, never_started_reason="settlement_registry_unavailable")
    settle("language-review-failed", 93, "failed", review_profile="ukrainian")
    health = published_health()
    assert health.get("formal_review_healthy") is True
    assert health["formal_review_consecutive_failures"] == 1

    settle("review-timeout", 90, "timeout")
    settle("language-review-done", 85, "done", review_language_lane=True)
    settle("review-crashed", 80, "crashed")
    settle("review-cancelled", 70, "cancelled")
    settle("coding-done", 60, "done", formal_review=False)
    settle("other-lane-done", 50, "done", agent="claude")
    if lane == "gemini":
        settle("agy-claude-done", 49, "done", model="claude-opus-5-5")
        settle("agy-gpt-failed", 48, "failed", model="gpt-6.2-sol")
        settle("unclassified-done", 47, "done", model="gemini-unknown")
    health = published_health()
    assert health["healthy"] is True
    assert health["formal_review_healthy"] is False
    assert health["formal_review_consecutive_failures"] == 2
    settle("review-done", 30, "done")
    health = published_health()
    assert health["formal_review_healthy"] is True
    assert health["formal_review_consecutive_failures"] == 0

    if lane == "gemini":
        settle("review-failed-again", 25, "failed")
        settle("review-crashed-again", 20, "crashed")
        assert published_health()["formal_review_consecutive_failures"] == 2
        settle("review-contract-canary", 10, "done", pinned_head="a" * 40)
        health = published_health()
        assert health["formal_review_healthy"] is True
        assert health["formal_review_consecutive_failures"] == 0


def test_agy_gemini_formal_review_streak_is_kept_per_agy_account(monkeypatch, tmp_path):
    """Defect class (#2356 AC-04): one AGY account's formal Gemini review outcomes deciding the other account's
    seat, so account a failures exclude a healthy account b reviewer, or an account a success clears a real account
    b failure streak. An unlabelled record ran on account a; an unknown label counts for neither account."""
    now = datetime.now(UTC)
    monkeypatch.setattr(state_router, "agy_accounts_configured", lambda: True)
    monkeypatch.setattr(state_router, "get_provider_usage_data", lambda key: None)
    budget_path = _configure_test_budgets(monkeypatch, tmp_path, [])

    def settle(task_id, minutes_ago, status, account):
        record = {
            "task_id": task_id, "schema_version": 2, "agent": "agy", "model": "gemini-4-neon-high",
            "started_at": (now - timedelta(minutes=minutes_ago)).isoformat(), "status": status,
            "returncode": 0 if status == "done" else 1, "duration_s": 900,
            "require_review_verdict": True, "review_profile": "code",
            **({} if account is None else {"agy_account": account}),
        }
        (tmp_path / f"{task_id}.json").write_text(json.dumps(record), encoding="utf-8")

    def published():
        budget = state_router._public_routing_budget(state_router.compute_routing_budget(
            now, budget_config_path=budget_path, tasks_dir=tmp_path,
            project_root=tmp_path, curriculum_root=tmp_path, batch_state_dir=tmp_path,
        ))
        return budget["agents"]["gemini"]["health"], budget["agy_accounts"]["agy:gemini:b"].get("health", {})

    settle("b-done", 100, "done", "b")
    settle("a-failed", 90, "failed", None)
    settle("a-crashed", 85, "crashed", "a")
    settle("unknown-label-failed", 84, "failed", "c")
    a_health, b_health = published()
    assert a_health["formal_review_healthy"] is False and a_health["formal_review_consecutive_failures"] == 2
    assert b_health == {"formal_review_healthy": True, "formal_review_consecutive_failures": 0}

    settle("b-failed", 80, "failed", "b")
    settle("b-crashed", 75, "crashed", "b")
    settle("a-done", 70, "done", None)
    a_health, b_health = published()
    assert a_health["formal_review_healthy"] is True and a_health["formal_review_consecutive_failures"] == 0
    assert b_health == {"formal_review_healthy": False, "formal_review_consecutive_failures": 2}


_ZERO_CLAUDE_TOKENS = dict.fromkeys(
    ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"), 0,
)


def _settle_claude_review(tmp_path, ago, **overrides):
    task = {
        "task_id": f"review-{ago}", "schema_version": 2, "agent": "claude", "model": "claude-opus-5-6",
        "started_at": (datetime.now(UTC) - timedelta(minutes=ago)).isoformat(),
        "status": "failed", "returncode": 1, "duration_s": 12,
        "require_review_verdict": True, "review_profile": "infra",
        "claude_account": "szb", "usage": _ZERO_CLAUDE_TOKENS,
        "resolved_model_known": False, "resolved_model": "unknown",
        **overrides,
    }
    (tmp_path / f"review-{ago}.json").write_text(json.dumps(task), encoding="utf-8")


def _claude_budget(monkeypatch, tmp_path):
    budget_path = _configure_test_budgets(monkeypatch, tmp_path, [])
    monkeypatch.setattr(state_router, "claude_account_routing_fields", dict)
    budget = state_router.compute_routing_budget(
        datetime.now(UTC), budget_config_path=budget_path, tasks_dir=tmp_path,
        project_root=tmp_path, curriculum_root=tmp_path, batch_state_dir=tmp_path,
    )
    return state_router._public_routing_budget(budget)


def _claude_review_result(monkeypatch, tmp_path, account):
    return evaluate_candidate(
        review_candidates()["claude-opus-5-6"],
        ResolverInputs(
            author_model="gpt-6.2-sol", risk="critical", review_profile="infra",
            routing_snapshot=_claude_budget(monkeypatch, tmp_path),
            claude_account=account_from_record({"claude_account": account}, agent="claude"),
            structural=True,
        ),
    )


def test_exhausted_key_cannot_poison_shared_spawn_health_or_other_reviewers(monkeypatch, tmp_path):
    """Credit failure is local to the API account, even after the coding window rolls over."""
    monkeypatch.setattr(pool_selector, "config_path", lambda: tmp_path / "no-policy")
    for ago in (3, 2):
        _settle_claude_review(tmp_path, ago, require_review_verdict=False, error="Credit balance is too low")
    _settle_claude_review(tmp_path, 1, claude_account="kk", status="done", returncode=0)
    budget = _claude_budget(monkeypatch, tmp_path)
    assert budget["agents"]["claude"]["health"]["healthy"] is True
    own = bind_snapshot(budget, account=account_from_record({"claude_account": "szb"}, agent="claude"))
    assert own["agents"]["claude"]["health"]["reason"] == "credit_exhausted"
    assert _claude_review_result(monkeypatch, tmp_path, "kk").status == "eligible"
    assert _claude_review_result(monkeypatch, tmp_path, "szb").status == "excluded"
    later = datetime.now(UTC) + timedelta(days=1)
    assert scan_lane_health(tmp_path, now=later).health_for("claude:szb")["healthy"] is False
    _settle_claude_review(tmp_path, 0, status="done", returncode=0)
    assert scan_lane_health(tmp_path, now=later).health_for("claude:szb")["healthy"] is True


@pytest.mark.parametrize(("label", "balance", "ago", "healthy"), [
    ("szb", 1, 1, True), ("kk", 1, 1, False), ("szb", 0, 1, False), ("szb", 1, 4, False),
])
def test_only_newer_positive_account_credit_reading_restores_health(monkeypatch, tmp_path, label, balance, ago, healthy):
    """A stale, empty or foreign reading must never clear a refusal."""
    now = datetime.now(UTC)
    _settle_claude_review(tmp_path, 3, require_review_verdict=False, error="Credit balance is too low")
    pool = pool_selector.Pool("test", "claude", "api", "test", ("balance",), account=label,
                              last_operator_reading=balance, operator_reading_confirmed=True,
                              last_operator_reading_at=(now - timedelta(minutes=ago)).isoformat())
    monkeypatch.setattr(pool_selector, "read_policy", lambda: pool_selector.Policy("test", (pool,)))
    assert scan_lane_health(tmp_path, now=now).health_for("claude:szb")["healthy"] is healthy


def test_credit_refusals_cannot_reset_an_unrelated_spawn_streak(monkeypatch, tmp_path):
    """An account-local refusal neither adds to nor masks shared failures."""
    monkeypatch.setattr(pool_selector, "config_path", lambda: tmp_path / "no-policy")
    for ago in (3, 1):
        _settle_claude_review(tmp_path, ago, require_review_verdict=False, error="ordinary startup failure")
    _settle_claude_review(tmp_path, 2, require_review_verdict=False, error="Credit balance is too low")
    assert scan_lane_health(tmp_path).health_for("claude")["consecutive_failures"] == 2


def test_generic_terminal_error_uses_only_own_provider_events(monkeypatch, tmp_path):
    """A generic failure can hide an exhausted key, but normal conversation cannot exhaust it."""
    monkeypatch.setattr(pool_selector, "config_path", lambda: tmp_path / "no-policy")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    _settle_claude_review(tmp_path, 2, require_review_verdict=False, error="claude: terminal result unsuccessful")
    logs = tmp_path / "logs"
    logs.mkdir()
    stream = logs / "review-2.stdout.log"
    event = {"type": "result", "result": "Credit balance is too low", "is_error": False}
    stream.write_text(json.dumps(event))
    assert scan_lane_health(tmp_path).health_for("claude:szb")["healthy"] is True
    stream.write_text(json.dumps({**event, "is_error": True}))
    assert scan_lane_health(tmp_path).health_for("claude:szb")["reason"] == "credit_exhausted"

    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "review-2.json").rename(archive / "review-2.json")
    assert scan_lane_health(tmp_path).health_for("claude:szb")["reason"] == "credit_exhausted"

    # A new run under that ID takes ownership of the provider log.
    _settle_claude_review(tmp_path, 2, claude_account="kk", require_review_verdict=False, error="claude: exited with status 1")
    health = scan_lane_health(tmp_path)
    assert health.health_for("claude:kk")["reason"] == "credit_exhausted"
    assert health.health_for("claude:szb")["healthy"] is True


@pytest.mark.parametrize("code", ["billing_error", "rate_limit_error", "overloaded_error"])
def test_pre_model_provider_refusal_is_invisible_to_review_streak(monkeypatch, tmp_path, code):
    """Two typed refusals with zero usage and no attested model cannot exclude the same reviewer."""
    for ago in (2, 1):
        _settle_claude_review(tmp_path, ago, provider_terminal_error_code=code)
    assert _claude_review_result(monkeypatch, tmp_path, "szb").status == "eligible"


def test_short_formal_review_failures_cannot_exclude_another_claude_account(monkeypatch, tmp_path):
    """Historical untyped failures still trip their own circuit, even when both were short."""
    for ago in (2, 1):
        _settle_claude_review(tmp_path, ago)
    assert _claude_review_result(monkeypatch, tmp_path, "kk").status == "eligible"
    assert _claude_review_result(monkeypatch, tmp_path, "szb").reason == "formal_review_failure_streak"


@pytest.mark.parametrize("evidence", [
    {"usage": {**_ZERO_CLAUDE_TOKENS, "cache_read_input_tokens": 1}},
    {"usage": {**_ZERO_CLAUDE_TOKENS, "modelUsage": {"claude-opus-5-6": {"inputTokens": 1}}}},
    {"usage": {**_ZERO_CLAUDE_TOKENS, "modelUsage": []}},
    {"usage": {**_ZERO_CLAUDE_TOKENS, "total_cost_usd": 0.001}},
    {"usage": {**_ZERO_CLAUDE_TOKENS, "total_cost_usd": False}},
    {"resolved_model_known": True, "resolved_model": "claude-opus-5-6"},
    {"usage": {}},
    {"usage": {**_ZERO_CLAUDE_TOKENS, "output_tokens": False}},
])
def test_provider_refusal_code_requires_proof_no_model_ran(monkeypatch, tmp_path, evidence):
    """A refusal code alone must not hide an executed review or a failure with missing evidence."""
    for ago in (3, 2):
        _settle_claude_review(tmp_path, ago, provider_terminal_error_code="billing_error", **evidence)
    _settle_claude_review(tmp_path, 1, status="done", returncode=0, claude_account="kk")
    assert _claude_review_result(monkeypatch, tmp_path, "szb").reason == "formal_review_failure_streak"


@pytest.mark.parametrize("active_coding_task", [False, True])
def test_review_only_window_keeps_observed_idle_coding_health(tmp_path, active_coding_task):
    """Defect: a review-only window is mistaken for coding activity without a settled outcome."""
    _settle_claude_review(tmp_path, 2, status="done", returncode=0)
    if active_coding_task:
        _settle_claude_review(tmp_path, 1, status="running", returncode=None, require_review_verdict=False)
    health = scan_lane_health(tmp_path).health_for("claude")
    assert health["healthy"] is (None if active_coding_task else True)


def test_claude_formal_review_health_cannot_be_replaced_after_binding():
    """Defect: a derived account view allows adding foreign formal-review health after sealing."""
    account = account_from_record({"claude_account": "kk"}, agent="claude")
    bound = bind_snapshot({"agents": {"claude": {"status": "unknown"}}}, account=account)
    with pytest.raises(AccountRequired):
        bound.evolve(**{CLAUDE_FORMAL_REVIEW_HEALTH: {"claude:szb": {"formal_review_healthy": False}}})
