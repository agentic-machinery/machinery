"""Cursor subscription / routing-budget acceptance tests."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from lu_machinery.api import pool_burn_attribution, state_router, subscriptions
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer.loader import ConfigOverrideError
from lu_machinery.config_layer.schemas import validate_config
from lu_machinery.dispatcher import pool_pace
from lu_machinery.fleet import capacity_pick, credit_lane
from lu_machinery.telemetry import cost_report
from tests.helpers import current_sol

CURRENT_SOL = current_sol()

# Captured at import, before the conftest autouse fixture stubs the reader.
REAL_RATE_LIMIT_READER = credit_lane.read_recent_rate_limits


def _write_budget_config(tmp_path: Path) -> Path:
    path = tmp_path / "agent_budgets.yaml"
    path.write_text(
        """
claude:
  interactive:
    weekly_cap_usd: 460
  agentic_pool:
    monthly_cap_usd: 200
    starts_on: "2026-06-15"
codex:
  weekly_cap_usd: 1000
""".lstrip(),
        encoding="utf-8",
    )
    return path


def _configure_base(monkeypatch, tmp_path: Path) -> Path:
    budget_path = _write_budget_config(tmp_path)
    (tmp_path / "tasks").mkdir(exist_ok=True)
    (tmp_path / "api_usage").mkdir(exist_ok=True)
    monkeypatch.setattr(state_router, "load_cost_records", lambda **_kwargs: [])
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda provider: {
            "lane": provider,
            "weekly_used_pct": None,
            "status": "unknown",
            "source": "codexbar",
        },
    )
    monkeypatch.setattr(
        state_router,
        "persist_provider_snapshot",
        lambda lane, snapshot: {"trend": "flat", "samples": 1},
    )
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
    monkeypatch.setattr(
        state_router.delegate_api,
        "list_delegate_tasks",
        lambda **_kwargs: {"tasks": []},
    )
    monkeypatch.setattr(
        state_router,
        "summarize_lane_runtime",
        lambda agent, **_kwargs: {
            "source": "agent_runtime_jsonl",
            "window_s": 300,
            "ok": 0,
            "error": 0,
            "rate_limited": 0,
            "timeout": 0,
            "other": 0,
            "total": 0,
            "headroom_blocked": False,
            "headroom_reason": "",
        },
    )
    return budget_path


def test_cursor_logout_surfaces_need_login_without_substitution(monkeypatch, tmp_path):
    _budget_path = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(
        state_router,
        "get_cursor_lane_usage",
        lambda **kwargs: {
            "lane": "cursor",
            "login_state": "NEED_LOGIN",
            "probe_state": "NEED_LOGIN",
            "is_authenticated": False,
            "status": "need_login",
            "provider_windows": {
                "auto": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
                "api": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
            },
        },
    )
    monkeypatch.setattr(
        state_router,
        "summarize_fleet_burn",
        lambda agent, **kwargs: {
            "source": "agent_runtime_jsonl",
            "agent": agent,
            "windows": {"7d": {"counts": {"total": 0}, "hours": 0.0}},
        },
    )

    data = state_router.compute_routing_budget(
        datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        budget_config_path=_budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    cursor = data["agents"]["cursor"]
    assert cursor["status"] == "need_login"
    assert cursor["login_state"] == "NEED_LOGIN"
    assert any("NEED_LOGIN" in w for w in data["recommendation"]["warnings"])
    assert data["recommendation"]["primary_agent_for_code"] != "cursor"


def test_authenticated_cursor_with_fleet_burn_and_empty_codexbar(monkeypatch, tmp_path):
    _budget_path = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(
        state_router,
        "get_cursor_lane_usage",
        lambda **kwargs: {
            "lane": "cursor",
            "login_state": "authenticated",
            "probe_state": "healthy",
            "status": "cool",
            "primary_used_pct": 8.0,
            "provider_windows": {
                "auto": {
                    "window": "monthly",
                    "used_pct": 8.0,
                    "remaining_pct": 92.0,
                    "resets_at": "2026-09-01T00:00:00Z",
                },
                "api": {
                    "window": "monthly",
                    "used_pct": 12.0,
                    "remaining_pct": 88.0,
                    "resets_at": "2026-09-01T00:00:00Z",
                },
            },
            "weekly_resets_at": "2026-09-01T00:00:00Z",
            "source": "cursor_native",
        },
    )

    def _fleet(agent: str, **kwargs) -> dict:
        total = 3 if agent == "cursor" else 0
        return {
            "source": "agent_runtime_jsonl",
            "agent": agent,
            "windows": {
                "5h": {"counts": {"total": total}, "hours": 0.5},
                "7d": {"counts": {"total": total}, "hours": 1.0},
                "30d": {"counts": {"total": total}, "hours": 2.0},
            },
        }

    monkeypatch.setattr(state_router, "summarize_fleet_burn", _fleet)

    data = state_router.compute_routing_budget(
        datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        budget_config_path=_budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    cursor = data["agents"]["cursor"]
    assert cursor["fleet_burn"]["windows"]["7d"]["counts"]["total"] == 3
    assert cursor["provider_windows"]["auto"]["window"] == "monthly"
    assert cursor["provider_windows"]["api"]["window"] == "monthly"
    assert "5h" not in cursor["provider_windows"]
    assert data["recommendation"]["primary_agent_for_code"] == "cursor"


def test_cursor_grok_bot_window_survives_public_projection(monkeypatch, tmp_path):
    """Defect class: a provider usage window dropped by the public routing projection."""
    _budget_path = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(
        state_router,
        "get_cursor_lane_usage",
        lambda **kwargs: {
            "lane": "cursor",
            "login_state": "authenticated",
            "probe_state": "healthy",
            "status": "cool",
            "primary_used_pct": 8.0,
            "provider_windows": {
                "auto": {"window": "monthly", "used_pct": 8.0, "remaining_pct": 92.0, "resets_at": "2026-09-01T00:00:00Z"},
                "grok_bot": {
                    "window": "weekly",
                    "used_pct": 30.0,
                    "remaining_pct": 70.0,
                    "resets_at": "2026-08-31T00:00:00Z",
                },
            },
            "source": "cursor_native",
        },
    )
    monkeypatch.setattr(state_router, "summarize_fleet_burn", lambda agent, **kwargs: {"source": "agent_runtime_jsonl", "agent": agent, "windows": {}})

    data = state_router.compute_routing_budget(
        datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        budget_config_path=_budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    public = state_router._public_routing_budget(data)
    grok = public["agents"]["cursor"]["provider_windows"]["grok_bot"]
    assert grok["used_pct"] == 30.0
    assert grok["remaining_pct"] == 70.0
    assert grok["resets_at"] == "2026-08-31T00:00:00Z"


def test_need_probe_with_fleet_burn_still_picks_cursor(monkeypatch, tmp_path):
    """NEED_PROBE + JSONL activity must not leave cursor unknown / unpicked."""
    _budget_path = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(
        state_router,
        "get_cursor_lane_usage",
        lambda **kwargs: {
            "lane": "cursor",
            "login_state": "authenticated",
            "probe_state": "NEED_PROBE",
            "status": "unknown",
            "provider_windows": {
                "auto": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
                "api": {"window": "monthly", "used_pct": None, "remaining_pct": None, "resets_at": None},
            },
            "source": "cursor_native",
        },
    )

    def _fleet(agent: str, **kwargs) -> dict:
        total = 4 if agent == "cursor" else 0
        return {
            "source": "agent_runtime_jsonl",
            "agent": agent,
            "windows": {"7d": {"counts": {"total": total}, "hours": 1.0}},
        }

    monkeypatch.setattr(state_router, "summarize_fleet_burn", _fleet)
    data = state_router.compute_routing_budget(
        datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        budget_config_path=_budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    cursor = data["agents"]["cursor"]
    assert cursor["status"] == "cool"
    assert cursor["probe_state"] == "NEED_PROBE"
    assert cursor["fleet_burn"]["windows"]["7d"]["counts"]["total"] == 4
    assert data["recommendation"]["primary_agent_for_code"] == "cursor"


def test_capacity_pick_orders_cursor_before_agy_when_cool(monkeypatch):
    budget = {
        "generated_at": "2026-08-26T12:00:00Z",
        "agents": {
            "cursor": {
                "status": "cool",
                "login_state": "authenticated",
                "remaining_pct": 92.0,
                "burn_pct_7d": 8.0,
                "provider_windows": {
                    "auto": {"remaining_pct": 92.0, "used_pct": 8.0},
                },
                "fleet_burn": {"windows": {"7d": {"counts": {"total": 2}}}},
            },
            "agy": {"status": "cool", "remaining_pct": 85.0, "burn_pct_7d": 15.0},
            "codex": {"status": "hot", "remaining_pct": 20.0, "burn_pct_7d": 80.0},
        },
        "in_flight": {},
        "recommendation": {"primary_agent_for_code": "cursor", "rationale": "", "warnings": []},
        "diagnostics": {},
    }
    report = capacity_pick.build_report(budget)
    ranked = [p for p in report["pick_order"] if p["pick"] != "AVOID"]
    assert ranked[0]["lane"] == "cursor"
    assert ranked[1]["lane"] == "agy"


def test_capacity_pick_marks_logout_cursor_avoid(monkeypatch):
    budget = {
        "generated_at": "2026-08-26T12:00:00Z",
        "agents": {
            "cursor": {
                "status": "need_login",
                "login_state": "NEED_LOGIN",
                "probe_state": "NEED_LOGIN",
            },
            "agy": {"status": "cool", "remaining_pct": 85.0},
        },
        "in_flight": {},
        "recommendation": {"primary_agent_for_code": "agy", "rationale": "", "warnings": []},
        "diagnostics": {},
    }
    rows = {r["lane"]: r for r in capacity_pick.build_lane_rows(budget)}
    assert rows["cursor"]["avoid"] is True
    assert "NEED_LOGIN" in rows["cursor"]["notes"]


def test_b_sub_spend_and_in_flight_stay_off_account_a(monkeypatch, tmp_path: Path) -> None:
    """Spend, in-flight counts and probe failures stay on their own Codex account."""
    budget_path = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(state_router, "load_cost_records", cost_report.load_cost_records)
    now = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    failure_at = "2026-08-26T11:59:59Z"
    probes = {
        "codex": {"failure_kind": None},
        "codex:b": {"failure_kind": "token_rejected", "last_failure_at": failure_at},
    }
    monkeypatch.setattr(state_router, "get_provider_usage_data", probes.get)
    dispatch = tmp_path / "a1" / "orchestration" / "probe" / "dispatch"
    dispatch.mkdir(parents=True)
    for name, account, tokens in (("a-meta.json", "sub", 10_000), ("b-meta.json", "b-sub", 40_000)):
        (dispatch / name).write_text(
            json.dumps(
                {
                    "agent": "codex",
                    "model": CURRENT_SOL,
                    "ok": True,
                    "prompt_tokens_est": tokens,
                    "codex_account": account,
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.setattr(state_router.delegate_api, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        state_router,
        "summarize_fleet_burn",
        lambda agent, **kwargs: {
            "source": "agent_runtime_jsonl",
            "agent": agent,
            "windows": {"7d": {"counts": {"total": 0}, "hours": 0.0}},
        },
    )
    tasks = tmp_path / "tasks"
    (tasks / "a-task.json").write_text(
        json.dumps({"task_id": "a-task", "agent": "codex", "status": "running", "pid": 111, "codex_account": "sub"}),
        encoding="utf-8",
    )
    (tasks / "b-task.json").write_text(
        json.dumps({"task_id": "b-task", "agent": "codex", "status": "running", "pid": 222, "codex_account": "b-sub"}),
        encoding="utf-8",
    )
    data = state_router.compute_routing_budget(
        now,
        budget_config_path=budget_path,
        tasks_dir=tasks,
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    loaded = {
        record.codex_account: state_router._round_money(record.cost_usd_est)
        for record in cost_report.load_cost_records(root=tmp_path)
    }
    assert loaded["sub"] > 0 and loaded["b-sub"] > loaded["sub"]
    assert data["agents"]["codex"]["spent_7d_usd"] == loaded["sub"]
    assert "codex_account" not in data["agents"]["codex"]
    assert data["codex_accounts"]["codex:a"]["spent_7d_usd"] == loaded["sub"]
    assert data["codex_accounts"]["codex:b"]["spent_7d_usd"] == loaded["b-sub"]
    assert data["codex_accounts"]["codex:b"]["codex_account"] == "b-sub"
    assert data["in_flight"]["codex"] == 1
    assert data["in_flight"]["codex:b"] == 1
    public_accounts = state_router._public_routing_budget(data)["codex_accounts"]
    assert public_accounts["codex:a"]["codexbar"]["last_failure_at"] is None
    assert public_accounts["codex:a"]["codexbar"]["failure_kind"] is None
    assert public_accounts["codex:b"]["codexbar"]["last_failure_at"] == failure_at
    assert public_accounts["codex:b"]["codexbar"]["failure_kind"] == "token_rejected"


def test_unpriced_model_marks_ledger_burn_unknown_and_counts_missing(monkeypatch, tmp_path: Path) -> None:
    """Defect class: unpriced CostRecord.cost_usd_est=None counted as $0.00 / cool instead of unknown and missing_cost_records."""
    budget_path = _configure_base(monkeypatch, tmp_path)
    budget_path.write_text(
        budget_path.read_text(encoding="utf-8") + "gemini:\n  weekly_cap_usd: 500\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(state_router, "load_cost_records", cost_report.load_cost_records)
    monkeypatch.setattr(
        state_router,
        "summarize_fleet_burn",
        lambda agent, **kwargs: {
            "source": "agent_runtime_jsonl",
            "agent": agent,
            "windows": {"7d": {"counts": {"total": 0}, "hours": 0.0}},
        },
    )
    now = datetime.now(UTC)
    dispatch = tmp_path / "a1" / "orchestration" / "probe" / "dispatch"
    dispatch.mkdir(parents=True)
    fixtures = (
        ("claude-unpriced-meta.json", {"agent": "claude", "model": "unlisted-claude-x", "ok": True, "prompt_tokens_est": 50_000, "response_tokens_est": 10_000}),
        ("codex-a-priced-meta.json", {"agent": "codex", "model": CURRENT_SOL, "ok": True, "prompt_tokens_est": 50_000, "response_tokens_est": 10_000, "codex_account": "sub"}),
        ("codex-a-unpriced-meta.json", {"agent": "codex", "model": "unlisted-codex-a", "ok": True, "prompt_tokens_est": 50_000, "response_tokens_est": 10_000, "codex_account": "sub"}),
        ("codex-b-unpriced-meta.json", {"agent": "codex", "model": "unlisted-codex-b", "ok": True, "prompt_tokens_est": 50_000, "response_tokens_est": 10_000, "codex_account": "b-sub"}),
        ("gemini-priced-meta.json", {"agent": "gemini", "model": "gemini-4-neon-high", "ok": True, "prompt_tokens_est": 50_000, "response_tokens_est": 10_000}),
    )
    for name, payload in fixtures:
        (dispatch / name).write_text(json.dumps(payload), encoding="utf-8")

    data = state_router.compute_routing_budget(
        now,
        budget_config_path=budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )

    assert data["diagnostics"]["missing_cost_records"] == 4
    claude = data["agents"]["claude"]
    assert claude["spent_7d_usd"] is None
    assert claude["burn_pct_7d"] is None
    assert claude["remaining_pct"] is None
    assert claude["status"] == "unknown"
    assert claude["interactive"]["spent_7d_usd"] is None
    assert claude["interactive"]["burn_pct_7d"] is None
    assert claude["interactive"]["status"] == "unknown"
    assert claude["agentic_pool"]["spent_cycle_usd"] is None
    assert claude["agentic_pool"]["burn_pct_cycle"] is None
    assert claude["agentic_pool"]["status"] == "unknown"

    # Mixed priced + unpriced records for codex:a must still withhold total spend as unknown.
    codex = data["agents"]["codex"]
    assert codex["spent_7d_usd"] is None
    assert codex["burn_pct_7d"] is None
    assert codex["remaining_pct"] is None
    assert codex["status"] == "unknown"

    codex_b = data["codex_accounts"]["codex:b"]
    assert codex_b["spent_7d_usd"] is None
    assert codex_b["burn_pct_7d"] is None
    assert codex_b["remaining_pct"] is None
    assert codex_b["status"] == "unknown"

    # Control: fully priced lane still computes numeric spend and cool status.
    gemini = data["agents"]["gemini"]
    assert gemini["spent_7d_usd"] is not None and gemini["spent_7d_usd"] > 0
    assert gemini["status"] == "cool"


def test_in_flight_excludes_zombie_running_tasks(tmp_path: Path, monkeypatch) -> None:
    """Context-scoped in-flight counts must match active_delegate_tasks liveness."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    dead_pid = 2_147_000_001
    monkeypatch.setattr(
        state_router.delegate_api,
        "_pid_alive",
        lambda pid: int(pid) != dead_pid,
    )
    (tasks / "live.json").write_text(
        '{"task_id":"live","agent":"codex","status":"running","pid":12345}',
        encoding="utf-8",
    )
    (tasks / "zombie.json").write_text(
        f'{{"task_id":"zombie","agent":"codex","status":"running","pid":{dead_pid}}}',
        encoding="utf-8",
    )
    counts = state_router._in_flight_by_agent(tasks)
    assert counts["codex"] == 1


def test_in_flight_uses_index_without_rereading_terminal_records(tmp_path: Path, monkeypatch) -> None:
    """Repeated full JSON scans must not replace indexed counts or revive zombies."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    records = {
        "live": {"agent": "codex", "status": "running", "pid": 12345},
        "dead": {"agent": "codex", "status": "running", "pid": 12346},
        "spawn": {"agent": "grok-build", "status": "spawning"},
        "terminal": {"agent": "codex", "status": "done"},
    }
    for name, record in records.items():
        (tasks / f"{name}.json").write_text(json.dumps({"task_id": name, **record}), encoding="utf-8")
    monkeypatch.setattr(state_router.delegate_api, "_pid_alive", lambda pid: pid == 12345)
    ctx = state_router.delegate_api.production_context().with_roots(batch_state_dir=tmp_path)
    assert state_router.delegate_api.active_delegate_tasks(ctx=ctx)["total"] == 2

    read_text = Path.read_text
    read_task = state_router.delegate_api._read_task_state

    def guarded_read_text(path, *args, **kwargs):
        assert path != tasks / "terminal.json", "terminal JSON was reparsed"
        return read_text(path, *args, **kwargs)

    def guarded_read_task(path, *args, **kwargs):
        assert Path(path) != tasks / "terminal.json", "terminal JSON was reparsed"
        return read_task(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    monkeypatch.setattr(state_router.delegate_api, "_read_task_state", guarded_read_task)
    counts = state_router._in_flight_by_agent(tasks)
    assert counts is not None
    assert {agent: count for agent, count in counts.items() if count} == {"codex": 1, "grok": 1}
    assert state_router._in_flight_by_agent(tmp_path / "missing") is None


def test_per_account_in_flight_is_never_reported_as_the_lane_aggregate(tmp_path: Path) -> None:
    """Defect class: per-account in-flight reported as an aggregate.

    The lane map sums both Claude accounts under ``claude`` (the lane routing reads as
    pool claude:a) and keeps AGY's two quotas under one seat. The pool view must count
    each task on the account and quota it draws, and never put an unrecorded account
    on the default one.
    """
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    records = [
        {"agent": "claude", "claude_account": "b"},
        {"agent": "claude", "claude_account": "b"},
        {"agent": "claude", "claude_account": "a"},
        {"agent": "claude"},
        {"agent": "codex", "codex_account": "b-sub"},
        {"agent": "codex", "codex_account": "sub"},
        {"agent": "codex", "codex_account": "api"},
        {"agent": "agy", "model": "claude-sonnet-5-5"},
        {"agent": "agy", "model": "gemini-4-neon-high"},
    ]
    for index, record in enumerate(records):
        (tasks / f"t{index}.json").write_text(
            json.dumps({"task_id": f"t{index}", "status": "spawning", **record}), encoding="utf-8"
        )
    by_pool: dict[str, int] = {}
    lanes = state_router._in_flight_by_agent(tasks, by_pool=by_pool)
    assert lanes is not None and lanes["claude"] == 4 and lanes["codex"] == 2 and lanes["codex:b"] == 1
    assert by_pool == {
        "claude:a": 1, "claude:b": 2, "unattributed": 1, "codex:a": 1, "codex:b": 1,
        "agy:claude_gpt": 1, "agy:gemini": 1,
    }
    pools = state_router._public_routing_budget({"pools": state_router._pool_view({"pools": {}}, by_pool)})["pools"]
    assert {pool: row["in_flight"] for pool, row in pools.items()} == {
        "claude:a": 1, "claude:b": 2, "codex:a": 1, "codex:b": 1, "agy:gemini": 1, "agy:claude_gpt": 1, "grok": 0,
    }


def test_used_up_agy_claude_gpt_session_window_shows_the_sub_pool_exhausted(monkeypatch, tmp_path, even_use) -> None:
    """Defect class: one meter masks an independent pool's pace or exhaustion.

    AGY answers 429 for Claude/GPT models while that quota's five-hour window is used
    up, even when its weekly pace lasts. A stale Grok reading must leave that exhaustion
    and the other fresh pool verdicts visible.
    """
    now = datetime(2026, 12, 8, 7, 9, 56, tzinfo=UTC)
    budget_path = _configure_base(monkeypatch, tmp_path)
    probes = {
        lane: {
            "weekly_used_pct": 20.0,
            "freshness": "stale_last_good" if lane == "grok" else "fresh",
            "stale": lane == "grok",
            "age_s": {"grok": 1628.5, "codex": 895.0}.get(lane, 30.0),
        }
        for lane in ("claude", "codex", "gemini", "grok", "cursor")
    }
    monkeypatch.setattr(state_router, "get_provider_usage_data", probes.get)
    monkeypatch.setattr(state_router, "get_cursor_lane_usage", lambda: probes["cursor"])

    def window(used: float, resets_at: str) -> dict[str, object]:
        return {"status": "ok", "used_pct": used, "used_pct_exact": used, "left_pct": 100 - used,
                "resets_at": resets_at, "reset_passed": False, "window_minutes": 300}

    pace = {"status": "ok", "headroom_pct": 5.0, "expected_used_pct": 25.0, "lasts_to_reset": True,
            "state": "on_pace", "runs_out_at": None, "runs_out_in_s": None}
    providers = []
    for provider, label, accounts in subscriptions.PROVIDERS:
        rows = []
        for account, *_ in accounts:
            age_s = {"Grok bot": 1628.5, "Codex a": 895.0, "Codex b": 10.0}.get(account, 30.0)
            rows.append({
                "account": account,
                "reading": {
                    "status": "stale" if account == "Grok bot" else "fresh",
                    "age_s": age_s,
                    "read_at": (now - timedelta(seconds=age_s)).isoformat(),
                },
                "pace": pace,
                "weekly": window(20.0, "2026-12-11T02:09:56Z"),
                "session": window(100.0 if account == "AGY Claude/GPT" else 10.0, "2026-12-08T11:39:56Z"),
                **({"credits": {"status": "ok", "balance": 100.0, "unit": "credits"}} if account == "Codex a" else {}),
            })
        providers.append({"provider": provider, "label": label, "accounts": rows})
    snapshot = {
        "generated_at": now.isoformat(),
        "stale_after_s": 900,
        "sources": {"usage_cache": {"status": "ok"}},
        "providers": providers,
    }
    monkeypatch.setattr(state_router.subscriptions, "subscriptions_snapshot", lambda now=None: snapshot)

    clock = 0.0
    compute = state_router.compute_routing_budget

    def replay(**kwargs):
        nonlocal clock
        kwargs["budget_config_path"] = budget_path
        budget = compute(now, **kwargs)
        clock = 4.7
        return budget

    monkeypatch.setattr(state_router.state_helpers, "_ttl_clock", lambda: clock)
    monkeypatch.setattr(state_router, "schedule_cache_refresh", lambda *args, **kwargs: None)
    monkeypatch.setattr(state_router, "compute_routing_budget", replay)
    monkeypatch.setattr(state_router, "claude_account_routing_fields", dict)
    monkeypatch.setattr(state_router, "revalidated_routing_budget_fields", AsyncMock(return_value={}))
    app = FastAPI()
    app.state.ctx = fixture_context(tmp_path)
    (app.state.ctx.roots.batch_state_dir / "tasks").mkdir(parents=True, exist_ok=True)
    app.include_router(state_router.router, prefix="/api/state")
    client = TestClient(app)
    response = client.get("/api/state/routing-budget?include_subscriptions=true")
    assert response.status_code == 200
    assert response.headers["X-Snapshot-State"] == "fresh"
    served = response.json()
    cursor = served["agents"]["cursor"]
    assert cursor["age_s"] == cursor["codexbar"]["age_s"] == 34.7
    pools = served["pools"]
    assert {pool: row["status"] for pool, row in pools.items()} == {
        "grok": "unknown", "claude:a": "cool", "claude:b": "cool", "codex:a": "cool",
        "codex:b": "cool", "agy:gemini": "cool", "agy:claude_gpt": "near_cap",
    }
    assert pools["grok"]["stale"] is True and pools["grok"]["used_pct"] is None
    diagnostics = served["diagnostics"]
    assert diagnostics["stale"] is False
    assert diagnostics["codexbar_freshness"] == {
        "claude": "fresh", "codex": "fresh", "gemini": "fresh", "grok": "stale_last_good", "cursor": "fresh",
    }
    assert diagnostics["codexbar_stale_sources"] == {"grok": 1633.2}
    assert pools["agy:claude_gpt"]["pace_reason"] == "session_used_up"
    assert pools["agy:claude_gpt"]["resets_at"] == "2026-12-08T11:39:56Z"
    assert pools["agy:claude_gpt"]["used_pct"] == 20.0
    assert pools["agy:claude_gpt"]["target_used_pct"] is not None
    assert pools["agy:claude_gpt"]["session"]["used_pct"] == 100.0
    assert (pools["agy:gemini"]["status"], pools["agy:gemini"]["pace_reason"]) == ("cool", "lasts_to_reset")

    # A provider crossing 900 s during a warm hit must leave its peers usable.
    clock = 5.1
    later = client.get("/api/state/routing-budget?include_subscriptions=true").json()
    assert later["diagnostics"]["stale"] is False
    assert later["diagnostics"]["codexbar_stale_sources"] == {"grok": 1633.6, "codex": 900.1}
    assert {pool: row["status"] for pool, row in later["pools"].items()} == {
        "codex:a": "unknown", **{pool: row["status"] for pool, row in pools.items() if pool != "codex:a"},
    }

    # Account b has a more recent, independent meter than any generic lane.
    clock = 875.0
    independent = client.get("/api/state/routing-budget?include_subscriptions=true").json()
    assert independent["diagnostics"]["stale"] is False
    assert independent["diagnostics"]["data_age_s"] == 885.0
    assert independent["recommendation"]["primary_agent_for_code"] is None
    assert {pool for pool, row in independent["pools"].items() if row["status"] != "unknown"} == {"codex:b"}

    clock = 901.0
    expired = client.get("/api/state/routing-budget?include_subscriptions=true").json()
    assert expired["diagnostics"]["stale"] is True
    assert all(row["status"] == "unknown" for row in expired["pools"].values())


@pytest.mark.parametrize(
    ("case", "target_reason", "status", "target_verdict", "spend_allowed"),
    [
        ("no_plan", "reset", "cool", "on_target", True),
        ("future", "reset", "cool", "on_target", True),
        ("overdue", "plan_invalid", "cool", "on_target", False),
        ("malformed", "plan_invalid", "cool", "on_target", False),
        ("conflict", "plan_invalid", "cool", "on_target", False),
        ("legacy_unbound", "plan_invalid", "cool", "on_target", False),
        ("bad_file", "plan_invalid", "cool", "on_target", False),
        ("rollover", "plan_stale", "cool", "behind", False),
        ("stale", "plan", "unknown", "unknown", False),
        ("missing", "plan_stale", "unknown", "unknown", False),
        # A bound plan's conserve closes the pool (#2216): near_cap, the status every automatic route refuses.
        ("conserve", "plan", "near_cap", "unknown", False),
        ("close_eta", "plan", "cool", "on_target", True),
        ("burning_early", "plan", "cool", "on_target", True),
        ("weekly_used_up", "plan", "near_cap", "exhausted", False),
        ("session_used_up", "plan", "near_cap", "exhausted", False),
        ("ran_out_before_reset", "plan", "cool", "behind", True),
    ],
)
def test_plan_keeps_early_exhaustion_and_unknown_meters_visible(
    monkeypatch, tmp_path, case, target_reason, status, target_verdict, spend_allowed, even_use,
):
    """Defect class: an invalid or active drain hides early exhaustion or near-cap evidence.

    A pool that burns faster than its reset or plan target keeps spend (owner order, #1936):
    only a used-up window, conserve, or an invalid or stale plan entry withholds it.
    """
    now = datetime(2026, 12, 1, 21, 21, tzinfo=UTC)
    reset = now + timedelta(hours=100)
    observed_reset = reset + timedelta(hours=10) if case == "rollover" else reset
    deadline_hours = {"overdue": 0, "burning_early": 84, "close_eta": 69}.get(case, 40)
    deadline = now + timedelta(hours=deadline_hours)
    used = {"weekly_used_up": 100.0, "rollover": 20.0}.get(case, 50.0)
    reading = {
        "freshness": "stale_last_good" if case == "stale" else "fresh",
        "fetched_at": now.isoformat(),
        "windows": {"weekly": {"used_pct": used, "resets_at": observed_reset.isoformat(), "window_minutes": 10080}},
    }
    if case == "session_used_up":
        reading["windows"]["session"] = {
            "used_pct": 100.0, "resets_at": (now + timedelta(hours=2)).isoformat(), "window_minutes": 300,
        }
    row = subscriptions._monitor_account(None if case == "missing" else reading, now, provider="agy")
    if case == "ran_out_before_reset":
        row["pace"].update(runs_out_in_s=0, runs_out_at=now.isoformat())
    if case == "weekly_used_up":
        row["pace"]["lasts_to_reset"] = True
    pool, account = ("codex:b", "Codex b") if case in {"conflict", "legacy_unbound"} else ("agy:claude_gpt", "AGY Claude/GPT")
    # A sub-second binding offset stays bound, and the row and gauge must keep it unrounded (#2393).
    plan_window = reset + timedelta(milliseconds=400)
    entry = {"deadline": deadline.isoformat(), "window_resets_at": plan_window.isoformat()}
    if case == "future":
        entry["after"] = (now + timedelta(hours=1)).isoformat()
    if case == "conserve":
        entry["conserve"] = True
    if case == "malformed":
        entry["deadline"] = "2026-12-03T00:00:00"
    document = {pool: entry}
    if case == "conflict":
        document["Codex b"] = dict(entry)
    if case == "legacy_unbound":
        document = {"Codex b": {"deadline": deadline.isoformat()}}
    if case != "no_plan":
        path = tmp_path / "drain.json"
        path.write_text('{"codex:b": {}, "codex:b": {}}' if case == "bad_file" else json.dumps(document))
        monkeypatch.setenv(subscriptions.DRAIN_PLAN_ENV, str(path))

    snapshot = {"generated_at": now.isoformat(), "providers": [{"accounts": [{"account": account, **row}]}]}
    verdict = subscriptions.pool_statuses(snapshot)[pool]
    assert (verdict["target_reason"], verdict["status"], verdict["target_verdict"], verdict["spend_allowed"]) == (
        target_reason, status, target_verdict, spend_allowed,
    )
    if case in {"burning_early", "weekly_used_up", "session_used_up", "ran_out_before_reset"}:
        # An elapsed provider run-out is a projection: the measured 50% decides, not "ran out".
        expected = {"burning_early": "runs_out_before_target", "ran_out_before_reset": "behind_target"}.get(case, case)
        assert verdict["pace_reason"] == expected
    if case in {"stale", "missing"}:
        assert verdict["required_burn_pct_per_hour"] is None
        assert verdict["projected_left_at_target_pct"] is None
    if case == "conserve":
        assert (verdict["conserve"], verdict["pace_reason"]) == (True, "conserve")
    families = {family.name: family.samples for family in subscriptions.PoolPaceCollector(lambda: snapshot).collect()}
    runout = {s.labels["pool"]: s.value for s in families["monitor_subscription_pool_runs_out_seconds"]}
    if case in {"close_eta", "conserve", "stale", "missing", "ran_out_before_reset"}:
        assert pool not in runout
    if case in {"burning_early", "weekly_used_up"}:
        assert runout[pool] == {"burning_early": 68 * 3600, "weekly_used_up": 0}[case]
    # A stale binding names both moments, in the row and on the alert's gauges (#2393).
    plan_reset = {s.labels["pool"]: s.value
                  for s in families["monitor_subscription_pool_plan_window_resets_timestamp_seconds"]}
    meter_reset = {s.labels["pool"]: s.value for s in families["monitor_subscription_pool_meter_resets_timestamp_seconds"]}
    reason = {s.labels["reason"]: s.value for s in families["monitor_subscription_pool_target_reason"]
              if s.labels["pool"] == pool}
    assert reason == {name: float(name == target_reason) for name in subscriptions.POOL_TARGET_REASONS}
    if case in {"no_plan", "malformed", "conflict", "legacy_unbound", "bad_file"}:
        assert verdict["plan_window_resets_at"] is None and pool not in plan_reset
    else:
        assert verdict["plan_window_resets_at"] == plan_window.isoformat().replace("+00:00", "Z")
        assert plan_reset[pool] == plan_window.timestamp()
    if case == "rollover":
        assert meter_reset[pool] == observed_reset.timestamp() != plan_reset[pool]
    if case == "missing":
        assert pool not in meter_reset


def _deficit_row(now: datetime, used: float, *, reset_hours: float = 72.0) -> dict[str, object]:
    """A fresh account row whose pace empties the window 24 hours from now, well before its reset."""
    reset = (now + timedelta(hours=reset_hours)).isoformat().replace("+00:00", "Z")
    runout = now + timedelta(hours=24)
    return {
        "reading": {"status": "fresh", "read_at": now.isoformat().replace("+00:00", "Z")},
        "weekly": {"status": "ok", "used_pct": used, "used_pct_exact": used, "left_pct": 100 - used,
                   "resets_at": reset, "reset_passed": False, "window_minutes": 10080},
        "pace": {"status": "ok", "state": "deficit", "headroom_pct": -20.0, "expected_used_pct": used - 20.0,
                 "lasts_to_reset": False, "runs_out_at": runout.isoformat().replace("+00:00", "Z"),
                 "runs_out_in_s": 24 * 3600},
    }


def _claude_a(
    now: datetime, used: float, anchor: datetime, plan: dict[str, object], readings, status: str = "fresh",
) -> dict[str, object]:
    """Monitor's verdict on Claude account a, whose weekly anchor stays put, under one drain plan entry."""
    row = {"account": "Claude a", **_deficit_row(now, used, reset_hours=(anchor - now).total_seconds() / 3600)}
    row["pace"] = {**row["pace"], "expected_used_pct": 50.0}  # a real meter never expects less than nothing used
    row["reading"] = {**row["reading"], "status": status}
    entry = subscriptions._parse_drain_plan({"window_resets_at": anchor.isoformat(), **plan}, "claude:a")
    assert entry is not None
    return subscriptions.pool_statuses(
        {"providers": [{"accounts": [row]}]}, plans={"claude:a": entry}, now=now,
        config=subscriptions.read_pace_config(), readings=readings)["claude:a"]


def test_an_early_reset_ends_the_drain_deadline() -> None:
    """Defect class: a deadline set to spend the old allowance also paces the allowance an early reset gave.

    Nine hours before the deadline the account is reset by hand. The full allowance until that deadline
    would be 10.8 points an hour; its own weekly target, 100 hours after the reset, allows 1.0.
    """
    start = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
    anchor, deadline = start + timedelta(hours=100), start + timedelta(hours=9.25)
    plan = {"deadline": deadline.isoformat()}
    readings = subscriptions.PaceReadings()
    before = _claude_a(start - timedelta(minutes=10), 92.0, anchor, plan, readings)
    assert (before["target_reason"], before["target_source"]) == ("plan", "plan")

    after = _claude_a(start, 0.0, anchor, plan, readings)
    assert (after["target_reason"], after["target_source"], after["spend_allowed"]) == ("reset", "model", True)
    assert (before["drain_deadline_at"], after["drain_deadline_at"]) == ("2026-12-24T17:15:00Z", None)
    assert after["required_burn_pct_per_hour"] == pytest.approx(100 / 100)
    # It stays ended while the new allowance is used, and past the old deadline.
    for hours, used in ((2, 12.0), (12, 20.0)):
        later = _claude_a(start + timedelta(hours=hours), used, anchor, plan, readings)
        assert (later["target_reason"], later["spend_allowed"]) == ("reset", True)
        assert later["required_burn_pct_per_hour"] == pytest.approx((100 - used) / (100 - hours))

    # A deadline set for the new allowance says so with ``after``; one that began before the reset does not.
    now, new = start + timedelta(hours=2), {"deadline": (start + timedelta(hours=40)).isoformat()}
    fresh = _claude_a(now, 12.0, anchor, {**new, "after": start.isoformat()}, readings)
    assert (fresh["target_source"], fresh["required_burn_pct_per_hour"]) == ("plan", pytest.approx(88 / 38))
    old = _claude_a(now, 12.0, anchor, {**new, "after": (start - timedelta(hours=1)).isoformat()}, readings)
    assert old["target_source"] == "model"
    # The reset ends the deadline only: a closed pool stays closed and the CTO's share stays kept.
    closed = _claude_a(now, 12.0, anchor, {**plan, "conserve": True}, readings)
    assert (closed["status"], closed["pace_reason"]) == ("near_cap", "conserve")
    reserved = _claude_a(now, 90.0, anchor, {**plan, "cto_reserve_pct": 15}, readings)
    assert (reserved["status"], reserved["pace_reason"]) == ("near_cap", "cto_reserve")


def _served_pools(monkeypatch, tmp_path, now: datetime, accounts: dict[str, dict[str, object]], plan=None) -> dict[str, dict]:
    """The pool rows that Monitor serves the dispatcher for Claude accounts ``a`` and ``b``; ``plan`` drains account a."""
    rows = [{"account": f"Claude {label}", **row} for label, row in accounts.items()]
    snapshot = {"sources": {"usage_cache": {"status": "ok"}}, "providers": [{"provider": "x", "accounts": rows}]}
    monkeypatch.setattr(state_router.subscriptions, "subscriptions_snapshot", lambda now=None: snapshot)
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings())
    monkeypatch.delenv(subscriptions.DRAIN_PLAN_ENV, raising=False)
    if plan is not None:
        path = tmp_path / "drain.json"
        path.write_text(json.dumps({"claude:a": {"window_resets_at": accounts["a"]["weekly"]["resets_at"], **plan}}))
        monkeypatch.setenv(subscriptions.DRAIN_PLAN_ENV, str(path))
    pools = state_router._pool_view(state_router._pool_pace(now, tmp_path / "tasks"), None, now=now)
    return state_router._public_routing_budget({"pools": pools})["pools"]


@pytest.mark.parametrize(("deadline_h", "plan", "line_pct"), [
    (84, {}, 50.0), (60, {}, 70.0), (30, {}, 100.0), (None, {"cto_reserve_pct": 15}, 25.0), (None, None, 25.0),
], ids=["deadline at the pool's own target", "other deadline", "deadline has passed", "only a reserve", "no plan"])
def test_only_a_drain_deadline_ends_the_even_line_before_the_reset(monkeypatch, tmp_path, deadline_h, plan, line_pct) -> None:
    """Defect class: a deadline that equals the pool's own target or has passed reads as none, or a reserve reads as one.

    Then ordinary work waits against the operator's order to drain, or runs ahead without one.
    """
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)  # 42 hours into the week
    if deadline_h is not None:
        plan = {"deadline": (now + timedelta(hours=deadline_h - 42)).isoformat()}
    pools = _served_pools(monkeypatch, tmp_path, now, {"a": _deficit_row(now, 40.0, reset_hours=126)}, plan)
    even = pool_pace.line(pools["claude:a"], now)
    assert (even["line_pct"], even["starts_at"] is None) == (line_pct, deadline_h is not None)


@pytest.mark.parametrize(("used", "held"), [(94.96, False), (95.04, True)])
def test_the_last_day_is_judged_by_the_unrounded_reading(monkeypatch, tmp_path, used, held) -> None:
    """Defect class: 5.04% left is shown as 5%, and the account is held through its last day although that share is lost."""
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    row = _deficit_row(now, used, reset_hours=23)
    row["weekly"].update(used_pct=95.0, left_pct=5.0)
    pools = _served_pools(monkeypatch, tmp_path, now, {"a": row})
    assert pools["claude:a"]["used_pct"] == 95.0
    assert (pool_pace.line(pools["claude:a"], now)["starts_at"] is not None) == held


@pytest.mark.parametrize("reset_known", [True, False])  # some meters name the next reset only after the first use
def test_new_work_moves_to_an_account_that_was_just_reset(monkeypatch, tmp_path, reset_known) -> None:
    """Defect class: a just reset account has no measured burn, so new work waits on its twin, which is ahead of its line."""
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)

    def choose(used_a: float, reading_b: str = "fresh") -> dict[str, object]:
        twin = _deficit_row(now, 0.0, reset_hours=168)
        twin.update(pace=subscriptions._unknown("too_early_in_window"), reading={**twin["reading"], "status": reading_b})
        if not reset_known:
            twin["weekly"]["resets_at"] = None
        pools = _served_pools(monkeypatch, tmp_path, now, {"a": _deficit_row(now, used_a, reset_hours=126), "b": twin})
        assert pools["claude:b"]["pace_deficit_pct_per_hour"] is None
        return pool_pace.choose("claude", "a", {"generated_at": now.isoformat(), "pools": pools}, lambda _label: None, now=now)

    record = choose(40.0)  # account a is at 40%, its line at 25%
    assert (record["chosen"], record["source"], record["reason"]) == ("b", "pace", "default_ahead_of_line")
    # Unknown pace stays no preference while the default takes work itself, and an old reading proves no room.
    for kept in (choose(24.0), choose(40.0, "stale")):
        assert (kept["chosen"], kept["reason"]) == ("a", "pace_unknown:b")


@pytest.mark.parametrize("hours", [2, 12])  # before and after the old deadline
def test_a_stale_reading_does_not_bring_the_ended_drain_deadline_back(hours: int) -> None:
    """Defect class: while the meter cannot be read, the old deadline paces again, or, once it passed, opens a closed pool."""
    start = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
    anchor, now = start + timedelta(hours=100), start + timedelta(hours=hours)
    plan = {"deadline": (start + timedelta(hours=9.25)).isoformat()}
    readings = subscriptions.PaceReadings()
    _claude_a(start - timedelta(minutes=10), 92.0, anchor, plan, readings)
    _claude_a(start, 0.0, anchor, plan, readings)

    stale = _claude_a(now, 12.0, anchor, plan, readings, "stale")
    assert (stale["target_reason"], stale["target_source"]) == ("reset", "model")
    closed = _claude_a(now, 12.0, anchor, {**plan, "conserve": True}, readings, "stale")
    assert (closed["target_reason"], closed["conserve"], closed["spend_allowed"]) == ("plan", True, False)


def test_an_early_reset_before_a_monitor_restart_still_ends_the_drain_deadline(monkeypatch, tmp_path) -> None:
    """Defect class: a restarted Monitor forgets the early reset and paces by the old deadline again."""
    from lu_machinery.fleet import quota_history

    start = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
    anchor, now = start + timedelta(hours=100), start + timedelta(hours=2)
    plan = {"deadline": (start + timedelta(hours=9.25)).isoformat()}
    path = tmp_path / "history" / "samples.jsonl"
    monkeypatch.setenv(quota_history.FILE_ENV, str(path))

    def restarted() -> dict[str, object]:
        return _claude_a(now, 12.0, anchor, plan, subscriptions.PaceReadings(subscriptions._quota_history))

    def sample(slot: str, minutes: int, used: float) -> dict[str, object]:
        at = (start + timedelta(minutes=minutes)).isoformat()
        return {"provider": "claude", "slot": slot, "window": "weekly", "observed_at": at,
                **quota_history._fields("known", None, at, used, anchor.isoformat())}

    assert restarted()["target_source"] == "plan"  # no history: nothing says that the account was reset
    quota_history.append(path, [sample("claude:b", -10, 92.0), sample("claude:b", 0, 0.0),
                                sample("claude:a", -10, 5.0), sample("claude:a", 60, 9.0)])
    assert restarted()["target_source"] == "plan"  # the other account's reset is not this one's
    with path.open("ab") as handle:
        handle.write(b'{"slot": "claude:a", damaged\n')
    quota_history.append(path, [sample("claude:a", 70, 92.0), sample("claude:a", 80, 0.0)])
    verdict = restarted()
    assert (verdict["target_source"], verdict["window_start_source"]) == ("model", "early_reset")
    assert verdict["window_started_at"] == "2026-12-24T09:20:00Z"
    assert subscriptions.READINGS._history is subscriptions._quota_history


def test_hot_pool_with_headroom_is_never_refused_spend(monkeypatch, tmp_path) -> None:
    """Defect class: a hot pool with headroom is refused spend.

    Grok and AGY Gemini burn fast enough to run out a day into a three-day window. With 50
    percent left, the pool verdict, the lane status that routing and admission read, review
    health and review pressure must all keep the pool spendable (owner order, #1936).
    """
    from lu_machinery.review import capacity, reviewer_resolver

    now = datetime(2026, 12, 2, 13, 21, tzinfo=UTC)
    rows = [{"account": "Grok bot", **_deficit_row(now, 50.0)}, {"account": "AGY Gemini", **_deficit_row(now, 50.0)}]
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings(
        lambda _pool: [(40.0, now + timedelta(hours=72), now - timedelta(hours=4.8))]))
    snapshot = {"sources": {"usage_cache": {"status": "ok"}}, "providers": [{"provider": "x", "accounts": rows}]}
    monkeypatch.setattr(state_router.subscriptions, "subscriptions_snapshot", lambda now=None: snapshot)
    monkeypatch.delenv(subscriptions.DRAIN_PLAN_ENV, raising=False)

    pool_pace = state_router._pool_pace(now, tmp_path / "tasks")
    for pool in ("grok", "agy:gemini"):
        verdict = pool_pace["pools"][pool]
        assert (verdict["status"], verdict["pace_reason"], verdict["target_verdict"], verdict["spend_allowed"]) == (
            "cool", "runs_out_before_reset", "on_target", True,
        )
        assert verdict["runs_out_at"] == "2026-12-03T13:21:00Z"  # still shown, as a fact

    warnings: list[str] = []
    agents = {lane: {"status": "hot", "status_source": "weekly_pace", "interactive": {"status": "hot"}}
              for lane in ("grok", "gemini")}
    state_router._apply_pool_pace(agents, pool_pace, warnings)
    assert {lane: record["status"] for lane, record in agents.items()} == {"grok": "cool", "gemini": "cool"}
    assert not warnings
    assert reviewer_resolver.normalize_routing_snapshot({"agents": agents}) == {"grok": "healthy", "gemini": "healthy"}
    seat = capacity.review_capacity(agents["grok"], lane="grok")
    assert seat.pressure == 0 and seat.hard_reason is None
    assert credit_lane.pace_deficit_state("grok", agents["grok"])["uncovered"] is False


def test_claude_pool_below_the_cto_reserve_refuses_worker_spend(monkeypatch, tmp_path) -> None:
    """Defect class: a Claude pool below the CTO reserve admits worker spend.

    ``cto_reserve_pct`` in the plan file keeps that share of a Claude account for the CTO seat
    until the reset. At or below it, the pool verdict, the lane status, review capacity and
    dispatch admission refuse workers; above it the same entry leaves spend allowed, and the
    reserve is refused on a non-Claude pool. Members of the class: a consumer reading newer than
    Monitor's pool sample, an exact decimal floor, an explicit null or out-of-range reserve, and a
    reserve verdict served without the shared usage cache. The consumer's own weekly reading
    decides over the pool sample's label, and a low five-hour window is not the weekly floor.
    """
    from lu_machinery.orchestration import dispatch_admission as adm
    from lu_machinery.review import capacity

    now = datetime(2026, 12, 2, 13, 34, tzinfo=UTC)
    accounts = {"claude:a": ("Claude a", 88.0), "claude:b": ("Claude b", 60.0), "codex:a": ("Codex a", 60.0)}
    rows = [{"account": account, **_deficit_row(now, used)} for account, used in accounts.values()]
    plans = {pool: {"window_resets_at": row["weekly"]["resets_at"], "cto_reserve_pct": 15}
             for pool, row in zip(accounts, rows, strict=True)}
    path = tmp_path / "drain.json"
    path.write_text(json.dumps(plans))
    monkeypatch.setenv(subscriptions.DRAIN_PLAN_ENV, str(path))
    snapshot = {"sources": {"usage_cache": {"status": "ok"}}, "providers": [{"provider": "x", "accounts": rows}]}
    monkeypatch.setattr(state_router.subscriptions, "subscriptions_snapshot", lambda now=None: snapshot)

    pool_pace = state_router._pool_pace(now, tmp_path / "tasks")
    held, free, codex = (pool_pace["pools"][pool] for pool in accounts)
    assert (held["status"], held["pace_reason"], held["target_verdict"], held["spend_allowed"]) == (
        "near_cap", "cto_reserve", "exhausted", False,
    )
    assert (held["target_reason"], held["cto_reserve_pct"]) == ("plan", 15.0)
    assert (free["status"], free["target_verdict"], free["spend_allowed"], free["cto_reserve_pct"]) == (
        "cool", "on_target", True, 15.0,
    )
    assert codex["target_reason"] == "plan_invalid" and codex["spend_allowed"] is False
    reset = rows[0]["weekly"]["resets_at"]
    for bad in (None, True, 0, 100, -1, "15", float("nan"), float("inf")):
        assert subscriptions._parse_drain_plan({"window_resets_at": reset, "cto_reserve_pct": bad}, "claude:a") is None
    assert credit_lane.reserve_held(100.0 - 84.8, 15.2)  # 15.200000000000003 left is at the floor
    monkeypatch.delenv("CTO_DRAIN_RESET_TOLERANCE_S", raising=False)
    # Provider jitter keeps the plan bound. The reserve still holds outside the tolerance.
    for offset, reason in ((1, "plan"), (-299, "plan"), (301, "plan_stale")):
        shifted_reset = datetime.fromisoformat(reset) + timedelta(seconds=offset)
        drift = subscriptions._parse_drain_plan(
            {"window_resets_at": shifted_reset.isoformat(), "cto_reserve_pct": 15}, "claude:a",
        )
        drifted = subscriptions.pool_statuses(snapshot, plans={"claude:a": drift}, now=now)["claude:a"]
        assert (drifted["target_reason"], drifted["pace_reason"], drifted["spend_allowed"]) == (
            reason, "cto_reserve", False,
        )

    warnings: list[str] = []
    agents = {"claude": {"status": "cool", "interactive": {"status": "cool"}}}
    state_router._apply_pool_pace(agents, pool_pace, warnings)
    assert agents["claude"]["status"] == "near_cap"
    assert any("CTO seat reserve" in warning for warning in warnings)
    seat = capacity.review_capacity(agents["claude"], lane="claude")
    assert seat.hard_reason is not None and "CTO seat reserve" in seat.hard_reason
    assert capacity.review_capacity_action("claude", agents["claude"], None, "claude-opus-5-5")[0] is True
    # A reading newer than Monitor's sample (claude:b now 14% left) holds before Monitor re-samples,
    # and a newer 40% reading on the held claude:a is spendable again. The five-hour window is not
    # the weekly floor.
    newer = {"status": "cool", "codexbar": {"weekly_remaining_pct": 14.0}, "pool_pace": {"pool": "claude:b", **free}}
    assert "CTO seat reserve" in (capacity.review_capacity(newer, lane="claude").hard_reason or "")
    refilled = {"status": "cool", "codexbar": {"weekly_remaining_pct": 40.0, "primary_remaining_pct": 10.0},
                "pool_pace": {"pool": "claude:a", **held}}
    assert not credit_lane.cto_reserve_held(refilled) and capacity.review_capacity(refilled, lane="claude").hard_reason is None
    state_router._apply_pool_pace({"claude": refilled}, {"source": "ok", "pools": pool_pace["pools"]}, [])
    assert refilled["status"] == "cool"
    # Without the shared usage cache, a Claude reserve verdict still reaches the lane.
    bare: dict[str, object] = {"status": "cool"}
    state_router._attach_pool_pace("claude", bare, {"source": "unreadable", "pools": {
        "claude:a": {**held, "target_reason": "reset"}}})
    assert credit_lane.cto_reserve_held(bare)
    # A project-state report's weekly window (the native probe had none) is a weekly reading too:
    # it holds the pool without Monitor's verdict and survives the public routing-budget projection.
    notebook = {"status": "cool", "remaining_pct": 14.0, "codexbar": {"weekly_used_pct": None},
                "notebook_report": {"source": "notebook-report", "weekly_remaining_pct": 14.0, "freshness": "fresh"}}
    state_router._apply_pool_pace({"claude": notebook}, {"source": "ok", "pools": {"claude:a": free}}, [])
    assert notebook["status"] == "near_cap"
    public = state_router._public_routing_budget({"agents": {"claude": notebook}})["agents"]["claude"]
    assert "CTO seat reserve" in (capacity.review_capacity(public, lane="claude").hard_reason or "")

    view = state_router._public_routing_budget({"pools": state_router._pool_view(pool_pace, {})})["pools"]
    assert view["claude:a"]["cto_reserve_pct"] == 15.0
    for meter, left, session, defer in (
        ("claude:a", 12.0, 80.0, adm.MeterDefer.CTO_RESERVE), ("claude:a", 40.0, 80.0, None),
        ("claude:b", 40.0, 10.0, None), ("claude:b", 15.0, 80.0, adm.MeterDefer.CTO_RESERVE),
    ):
        budget = {
            "generated_at": now.isoformat(), "pools": view,
            "claude_accounts": {meter: {
                "status": "ok", "stale": False, "age_s": 30.0, "updated": (now - timedelta(seconds=30)).isoformat(),
                "weekly": {"left_pct": left}, "session5h": {"left_pct": session},
            }},
        }
        assert adm._meter_defer(meter, budget, now) == ("fresh", defer)


def test_prepaid_thresholds_currency_and_account_cap(monkeypatch, tmp_path):
    path = tmp_path / "budgets.yaml"
    path.write_text("deepseek:\n  near_cap_usd: 10\n  warm_usd: 40\nopenrouter:\n  near_cap_usd: 10\n  warm_usd: 40\n")
    budgets, _ = state_router._load_agent_budgets(path)
    account = {"probe_state": "ok", "freshness": "fresh", "age_s": 0, "currency": "USD", "total_balance": 8}
    assert state_router._api_lane_status_from_account("deepseek", account, budgets) == "near_cap"
    assert state_router._api_lane_status_from_account("deepseek", {**account, "total_balance": 30}, budgets) == "warm"
    assert state_router._api_lane_status_from_account("deepseek", {**account, "total_balance": 40}, budgets) == "cool"
    assert state_router._api_lane_status_from_account("deepseek", {**account, "currency": "CNY"}, budgets) == "unknown"
    router = {**account, "limit_remaining_usd": 80, "account_remaining_usd": 0}
    assert state_router._api_lane_status_from_account("openrouter", router, budgets) == "near_cap"
    router.update(limit_remaining_usd=0, account_remaining_usd=80)
    assert state_router._api_lane_status_from_account("openrouter", router, budgets) == "near_cap"


def test_prepaid_in_flight_and_ranked_entries(monkeypatch, tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for index, agent in enumerate(("deepseek", "deepseek", "pool", "grok-build")):
        (tasks / f"task{index}.json").write_text(json.dumps({"agent": agent, "status": "spawning"}))
    counts = state_router._in_flight_by_agent(tasks)
    assert counts["deepseek"] == 2
    assert counts["pool"] == 1
    assert counts["grok"] == 1
    ranked = state_router._ranked_api_entries(
        {
            "deepseek": {
                "probe_state": "ok",
                "freshness": "fresh",
                "age_s": 0,
                "currency": "USD",
                "total_balance": 30,
            }
        },
        {},
        counts,
    )
    row = next(row for row in ranked if row["lane"] == "deepseek")
    assert row["in_flight"] == 2
    assert row["remaining_pct"] is None and row["burn_pct_7d"] is None


def test_subscription_need_login_reaches_capacity_pick(monkeypatch, tmp_path):
    config = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(
        state_router,
        "get_provider_usage_data",
        lambda lane: {
            "freshness": "unavailable",
            "error_kind": "need_login",
            "status": "unavailable",
        },
    )
    budget = state_router.compute_routing_budget(
        budget_config_path=config,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    rows = {row["lane"]: row for row in capacity_pick.build_lane_rows(budget)}
    for lane in ("claude", "codex", "grok"):
        assert budget["agents"][lane]["probe_state"] == "NEED_LOGIN"
        assert rows[lane]["avoid"] is True


# --- #9517: near-cap lanes with a credit balance ----------------------------

_CREDIT_NOW = datetime(2026, 10, 2, 17, 0, tzinfo=UTC)


def _credit_budget(
    monkeypatch, tmp_path, *, codex_balance=62500.0, claude_used=99.0, default_batch_state=False
) -> dict:
    """routing-budget with Codex 99% used plus ``codex_balance`` credits and Claude at ``claude_used``%.

    ``default_batch_state`` omits ``batch_state_dir`` so the producer resolves its own default.
    """
    budget_path = _write_budget_config(tmp_path)
    _configure_base(monkeypatch, tmp_path)
    fetched_at = "2026-10-02T16:59:00Z"

    def usage(provider):
        if provider == "codex":
            return {
                "lane": "codex",
                "weekly_used_pct": 99.0,
                "weekly_remaining_pct": 1.0,
                "credit_balance": codex_balance,
                "freshness": "fresh",
                "age_s": 60.0,
                "stale": False,
                "fetched_at": fetched_at,
                "source": "codexbar",
            }
        if provider == "claude":
            return {
                "lane": "claude",
                "weekly_used_pct": claude_used,
                "weekly_remaining_pct": 100.0 - claude_used,
                "freshness": "fresh",
                "age_s": 60.0,
                "stale": False,
                "fetched_at": fetched_at,
                "source": "codexbar",
            }
        return {"lane": provider, "weekly_used_pct": None, "status": "unknown", "source": "codexbar"}

    monkeypatch.setattr(state_router, "get_provider_usage_data", usage)
    monkeypatch.setattr(
        state_router, "get_cursor_lane_usage", lambda **_kwargs: {"lane": "cursor", "status": "unknown"}
    )
    monkeypatch.setattr(
        state_router,
        "summarize_fleet_burn",
        lambda agent, **_kwargs: {"source": "agent_runtime_jsonl", "agent": agent, "windows": {}},
    )
    return state_router.compute_routing_budget(
        _CREDIT_NOW,
        budget_config_path=budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        **({} if default_batch_state else {"batch_state_dir": tmp_path}),
    )


def test_near_cap_codex_with_credits_is_recommended_when_no_plan_backed_seat_remains(monkeypatch, tmp_path):
    data = _credit_budget(monkeypatch, tmp_path)
    codex = data["agents"]["codex"]
    assert codex["status"] == "near_cap"  # raw quota vocabulary unchanged
    assert codex["credit"]["state"] == "credit_balance_present"
    assert codex["credit"]["evidence"]["credit_balance"] == 62500.0
    assert data["agents"]["claude"]["credit"] == {"state": "not_configured"}
    rec = data["recommendation"]
    assert rec["primary_agent_for_code"] == "codex"
    assert "draw not verified by the router" in rec["rationale"]
    assert f"{CURRENT_SOL}, gpt-6-luna, gpt-6.3-astra" in rec["rationale"]
    assert any(
        w.startswith("recommendation 'codex' is past its plan cap") and "credit-period allowlist" in w
        for w in rec["warnings"]
    )

    # capacity_pick keeps that recommendation instead of suppressing it as AVOID.
    report = capacity_pick.build_report(
        data, active_in_flight={}, admission={"line": "admission: test"}, now=_CREDIT_NOW
    )
    assert report["recommendation"]["primary_agent_for_code"] == "codex"


def test_plan_backed_warm_seat_still_precedes_credit_lane(monkeypatch, tmp_path):
    data = _credit_budget(monkeypatch, tmp_path, claude_used=60.0)
    assert data["agents"]["codex"]["credit"]["state"] == "credit_balance_present"
    assert data["recommendation"]["primary_agent_for_code"] == "claude"


@pytest.mark.parametrize(
    ("balance", "state"),
    [(0.0, "credits_exhausted"), (None, "credits_unverified")],
    ids=["exhausted", "missing"],
)
def test_near_cap_codex_without_usable_credits_is_unchanged(monkeypatch, tmp_path, balance, state):
    data = _credit_budget(monkeypatch, tmp_path, codex_balance=balance)
    assert data["agents"]["codex"]["status"] == "near_cap"
    assert data["agents"]["codex"]["credit"]["state"] == state
    assert data["recommendation"]["primary_agent_for_code"] == "inline_orchestrator"


def test_recent_rate_limit_keeps_the_credit_lane_out(monkeypatch, tmp_path):
    from lu_machinery.fleet import credit_lane

    monkeypatch.setattr(
        credit_lane,
        "read_recent_rate_limits",
        lambda *_a, **_k: {"count": 1, "last_rate_limited_at": "2026-10-02T16:40:00Z"},
    )
    data = _credit_budget(monkeypatch, tmp_path)
    assert data["agents"]["codex"]["credit"]["state"] == "credit_use_unconfirmed"
    assert data["recommendation"]["primary_agent_for_code"] == "inline_orchestrator"


def test_worktree_caller_reads_rate_limits_from_the_shared_runtime_log(monkeypatch, tmp_path):
    """A linked-worktree caller without ``batch_state_dir`` sees the shared checkout's rate limits."""
    from lu_machinery.agent_runtime import usage

    usage._reset_rate_limit_cache_for_tests()
    monkeypatch.setattr(credit_lane, "read_recent_rate_limits", REAL_RATE_LIMIT_READER)
    shared_root = tmp_path / "primary"
    shared_usage = shared_root / "batch_state" / "api_usage"
    shared_usage.mkdir(parents=True)
    (shared_usage / "usage_codex-delegate_2026-10-02.jsonl").write_text(
        json.dumps({"ts": "2026-10-02T16:50:00Z", "outcome": "rate_limited"}) + "\n", encoding="utf-8"
    )
    # The default runtime plane is the configured shared-state root (state_root(), #93), never a
    # root derived from the caller's checkout; the call takes no start path.
    resolved: list[tuple] = []

    def shared_checkout(*args, **kwargs) -> Path:
        resolved.append(args)
        return shared_root

    monkeypatch.setattr(state_router, "state_root", shared_checkout)
    monkeypatch.setattr(usage, "_usage_dir", lambda: shared_usage)

    data = _credit_budget(monkeypatch, tmp_path, default_batch_state=True)
    codex = data["agents"]["codex"]
    assert codex["credit"]["state"] == "credit_use_unconfirmed"
    assert codex["credit"]["evidence"]["rate_limited_count"] == 1
    # First call: the batch_state default (no start path). The reset-reserve read that follows
    # anchors through state_root(project_root) as well (#93).
    assert resolved[0] == ()
    assert data["recommendation"]["primary_agent_for_code"] == "inline_orchestrator"

    # An explicit batch_state_dir still overrides the shared default.
    explicit = _credit_budget(monkeypatch, tmp_path)
    assert explicit["agents"]["codex"]["credit"]["state"] == "credit_balance_present"


def test_unreadable_credit_policy_publishes_policy_error_and_keeps_near_cap(monkeypatch, tmp_path):
    from lu_machinery.fleet import credit_lane

    def broken(path=None):
        raise ValueError("unreadable")

    monkeypatch.setattr(credit_lane, "load_policy", broken)
    data = _credit_budget(monkeypatch, tmp_path)
    assert data["agents"]["codex"]["credit"]["state"] == "policy_error"
    assert data["agents"]["claude"]["credit"] == {"state": "not_configured"}
    assert data["recommendation"]["primary_agent_for_code"] == "inline_orchestrator"


def test_credit_relief_is_the_owner_decision_over_the_full_record(monkeypatch, tmp_path):
    """#9740: the recommendation's credit relief is the owner's, never the published ``credit`` leaf."""
    data = _credit_budget(monkeypatch, tmp_path)
    codex = data["agents"]["codex"]
    assert codex["credit"]["state"] == "credit_balance_present"

    def relief(record):
        return state_router._credit_relief_models("codex", record, current_time=_CREDIT_NOW)

    assert relief(codex) == (CURRENT_SOL, "gpt-6-luna", "gpt-6.3-astra")
    assert relief({**codex, "probe_state": "NEED_LOGIN"}) is None
    # The leaf alone, or a leaf contradicted by its own record, grants nothing.
    assert relief({"credit": codex["credit"]}) is None
    assert relief(None) is None
    zero = copy.deepcopy(codex)
    zero["codexbar"]["credit_balance"] = 0.0
    zero["credit_balance"] = 0.0
    assert relief(zero) is None
    blocked = copy.deepcopy(codex)
    blocked["runtime"] = {**(blocked.get("runtime") or {}), "headroom_blocked": True, "rate_limited": 2}
    assert relief(blocked) is None


# --- #9740: shared routing facts in the producer and recommendation ------------

FACTS_NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)


def _codex_payload(**overrides) -> dict:
    payload = {
        "lane": "codex",
        "source": "codex_oauth",
        "weekly_used_pct": 40.0,
        "weekly_remaining_pct": 60.0,
        "primary_used_pct": 10.0,
        "primary_remaining_pct": 90.0,
        "weekly_expected_pct": 25.0,
        "weekly_pace_delta_pct": 15.0,
        "will_last_to_reset": False,
        "weekly_resets_at": "2026-10-09T12:00:00Z",
        "age_s": 30.0,
        "fetched_at": "2026-10-05T11:59:30Z",
    }
    payload.update(overrides)
    return payload


def _produce(monkeypatch, tmp_path, payload: dict) -> dict:
    budget_path = _configure_base(monkeypatch, tmp_path)
    monkeypatch.setattr(state_router, "get_provider_usage_data", lambda lane: payload if lane == "codex" else None)
    monkeypatch.setattr(state_router, "get_cursor_lane_usage", lambda: None)
    monkeypatch.setattr(state_router, "summarize_fleet_burn", lambda *_a, **_k: {"windows": {}})
    return state_router.compute_routing_budget(
        FACTS_NOW,
        budget_config_path=budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [({}, "unavailable"), ({"stale": True}, "stale_last_good"), ({"freshness": "fresh"}, "fresh")],
    ids=["missing", "stale-flag", "explicit"],
)
def test_producer_never_publishes_fresh_for_missing_freshness(monkeypatch, tmp_path, overrides, expected):
    """A6: nested ``codexbar.freshness`` and ``diagnostics.codexbar_freshness`` keep the probe's own label."""
    budget = _produce(monkeypatch, tmp_path, _codex_payload(**overrides))
    assert budget["agents"]["codex"]["codexbar"]["freshness"] == expected
    assert budget["diagnostics"]["codexbar_freshness"]["codex"] == expected


def test_stale_pace_deficit_is_unknown_stale_advisory_in_the_recommendation(monkeypatch, tmp_path):
    """F2/A2: the raw deficit stays published; the recommendation label is UNKNOWN — stale/advisory."""
    budget = _produce(monkeypatch, tmp_path, _codex_payload(stale=True, freshness="stale_last_good"))
    codex = budget["agents"]["codex"]
    assert budget["diagnostics"]["stale"] is True
    assert codex["pace_deficit"]["raw_deficit"] is True and codex["pace_deficit"]["uncovered"] is True
    assert codex["routing_facts"]["capacity"] == credit_lane.CAPACITY_UNKNOWN_STALE
    warnings = budget["recommendation"]["warnings"]
    assert any(f"lane codex: {credit_lane.STALE_ADVISORY_LABEL}" in warning for warning in warnings)
    assert budget["recommendation"]["primary_agent_for_code"] != "inline_orchestrator"


def test_fresh_pace_deficit_stays_hot_in_the_recommendation(monkeypatch, tmp_path):
    budget = _produce(monkeypatch, tmp_path, _codex_payload(freshness="fresh"))
    codex = budget["agents"]["codex"]
    assert codex["status"] == "hot"
    assert codex["routing_facts"]["capacity"] == credit_lane.CAPACITY_AVOID
    assert not any(credit_lane.STALE_ADVISORY_LABEL in warning for warning in budget["recommendation"]["warnings"])
    assert budget["recommendation"]["primary_agent_for_code"] != "codex"


def test_published_routing_facts_match_a_recomputation(monkeypatch, tmp_path):
    budget = _produce(monkeypatch, tmp_path, _codex_payload(freshness="fresh"))
    record = budget["agents"]["codex"]
    facts = credit_lane.routing_facts(
        "codex",
        record,
        model=None,
        snapshot_metadata=budget["diagnostics"],
        now=FACTS_NOW,
        usage_dir=tmp_path / "api_usage",
    )
    published = dict(record["routing_facts"])
    assert published.pop("credit_state") == facts.credit["state"]
    assert published == {key: value for key, value in facts.to_dict().items() if key != "credit"}


# --- #2471: prepaid API credit pools ----------------------------------------
# Opus 5.5 at $4/$5/$8/$0.20/$20 per million tokens: 1k input, 100k 5-minute writes, 1M reads, 10k output.
_OPUS_USAGE = {"input_tokens": 1_000, "cache_creation_input_tokens": 100_000, "cache_read_input_tokens": 1_000_000,
               "output_tokens": 10_000, "cache_creation": {"ephemeral_5m_input_tokens": 100_000,
                                                           "ephemeral_1h_input_tokens": 0},
               "speed": "standard", "inference_geo": "global"}
_OPUS_USD = 0.904
_CODEX_USD = 2.62  # gpt-6.2-sol: 1M input of which 200k cached, 100k output


def _api_credit_snapshot(now: datetime, renews_in_days: int = 10) -> dict:
    renews = (now + timedelta(days=renews_in_days)).date()
    plan = {"status": "ok", "renews_on": renews.isoformat(), "next_renewal_on": renews.isoformat()}
    accounts = [{"account": account, "plan": plan} for account in ("Claude a", "Claude b", "Codex a", "Codex b")]
    return {"generated_at": now.isoformat(), "providers": [{"accounts": accounts}]}


def _api_credit_tasks(monkeypatch, tmp_path: Path) -> Path:
    tasks = tmp_path / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    # Another store holding priced runs of every route: a pool view bound to ``tasks`` must never read it.
    elsewhere = tmp_path / "other" / "tasks"
    elsewhere.mkdir(parents=True)
    for index, (agent, account) in enumerate((("codex", "api"), ("claude", "kk"), ("claude", "szb")) * 3):
        _api_credit_run(elsewhere, f"elsewhere-{index}", datetime.now(UTC) - timedelta(hours=1), agent=agent,
                        account=account)
    monkeypatch.setattr(subscriptions, "default_tasks_dir", lambda: elsewhere)
    return tasks


def _api_credit_run(tasks: Path, name: str, started: datetime, *, agent: str = "codex", account: str = "api",
                    **overrides) -> None:
    """A settled API-key run: Codex gpt-6.2-sol (2.62 USD) or Claude Opus 5.5 (0.904 USD)."""
    record = {"schema_version": 2, "task_id": name, "run_nonce": f"fixture-{name}", "agent": agent,
              f"{agent}_account": account, "status": "done", "started_at": started.isoformat()}
    if agent == "claude":
        record.update(model="claude-opus-5-5", resolved_model="claude-opus-5-5", resolved_model_known=True,
                      usage=copy.deepcopy(_OPUS_USAGE))
    else:
        record.update(model="gpt-6.2-sol", usage={"input_tokens": 1_000_000, "cached_input_tokens": 200_000,
                                                  "output_tokens": 100_000})
    record.update(overrides)
    (tasks / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_api_credit_pools_report_route_and_cycle_spend_from_dispatch_tokens(monkeypatch, tmp_path):
    """Defect class: a credit pool with recorded API-key dispatches still reads route null or spend unknown.

    Also catches: another route's runs, the previous cycle's runs or runs still in flight counted
    against the pool; a mispriced Claude token class (cache writes, reads, fast mode, US inference);
    an unpriced settled run or a base-tier Haiku price shown as an exact spend; and spend read from
    another task store than the one the pool view is bound to.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _api_credit_tasks(monkeypatch, tmp_path)
    hour_ago = now - timedelta(hours=1)
    _api_credit_run(tasks, "codex-api", hour_ago)
    _api_credit_run(tasks, "codex-a-api", hour_ago, account="a-api")  # account a's key, recorded as a-api
    _api_credit_run(tasks, "codex-sub", hour_ago, account="sub")
    _api_credit_run(tasks, "codex-running", hour_ago, status="running", usage=None)
    # OpenCode openai-a shares account a's pool; openai-b spends codex:b:api_credit (#2549).
    # 5 short-context steps (240k total input each <= 272k): 1M uncached ($2) + 200k cached ($0.02) + 100k output ($1) = $3.02.
    opencode_step = {"input": 200_000, "output": 10_000, "reasoning": 10_000,
                     "cache": {"read": 40_000, "write": 0}}
    opencode_usage = {"input": 1_000_000, "output": 50_000, "reasoning": 50_000,
                      "cache": {"read": 200_000, "write": 0}}
    opencode_usd = 3.02
    for name, provider in (("opencode-openai-a", "openai-a"), ("opencode-openai-b", "openai-b")):
        (tasks / f"{name}.json").write_text(json.dumps({
            "schema_version": 2, "task_id": name, "run_nonce": f"fixture-{name}", "status": "done",
            "agent": "opencode", "provider": provider, "model": "gpt-6.2-sol", "started_at": hour_ago.isoformat(),
            "usage": opencode_usage, "step_usage": [dict(opencode_step) for _ in range(5)],
            "provider_terminal_failure": False,
        }), encoding="utf-8")
    # Renewal is in 10 days, so this cycle began about 20 days ago; this run belongs to the last cycle.
    _api_credit_run(tasks, "codex-last-cycle", now - timedelta(days=25))
    _api_credit_run(tasks, "kk-opus", hour_ago, agent="claude", account="kk")
    fast_us = {**copy.deepcopy(_OPUS_USAGE), "speed": "fast", "inference_geo": "us"}
    _api_credit_run(tasks, "kk-fast-us", hour_ago, agent="claude", account="kk", usage=fast_us)
    one_hour_writes = {**copy.deepcopy(_OPUS_USAGE), "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                                        "ephemeral_1h_input_tokens": 100_000}}
    _api_credit_run(tasks, "szb-sonnet", hour_ago, agent="claude", account="szb", model="claude-sonnet-5-5",
                    resolved_model="claude-sonnet-5-5", usage=one_hour_writes)
    _api_credit_run(tasks, "szb-cancelled", hour_ago, agent="claude", account="szb", status="cancelled", usage=None)
    config = subscriptions.read_pace_config()  # the shipped pace file binds the routes and the reading
    pools = subscriptions.credit_pool_statuses(
        _api_credit_snapshot(now), config, now=now, readings=subscriptions.PaceReadings(), tasks=tasks)

    expected = {
        "codex:a:api_credit": ({"agent": "codex", "account": "api"}, 2 * _CODEX_USD + opencode_usd, False),
        "codex:b:api_credit": ({"agent": "opencode", "account": "b"}, opencode_usd, False),
        # 0.904 standard plus 0.904 x 2 (fast) x 1.1 (US inference).
        "claude:a:api_credit": ({"agent": "claude", "account": "kk"}, _OPUS_USD * (1 + 2 * 1.1), False),
        # Sonnet 5.5 at $2/$4 (1-hour write)/$0.10/$10; the cancelled run reported no usage: a lower bound.
        "claude:b:api_credit": ({"agent": "claude", "account": "szb"}, 0.602, True),
    }
    for pool, (route, spent, lower_bound) in expected.items():
        row = pools[pool]
        assert (row["route"], row["use"], row["spend_lower_bound"]) == (route, "dispatch", lower_bound), pool
        assert row["usage_usd"] == pytest.approx(spent) and row["balance"] == pytest.approx(200 - spent), pool
        if pool == "claude:a:api_credit":
            assert row["unmeasured"] == [] and row["burn_pct_per_hour"] > 0
        else:
            assert row["unmeasured"] == ["burn"], pool
        public = state_router._public_credit_pool(row)
        assert (public["route"], public["usage_usd"], public["spend_lower_bound"]) == (
            route, pytest.approx(spent), lower_bound), pool

    # Haiku's long-prompt price is per request, which run totals cannot show: its base price is a lower bound.
    _api_credit_run(tasks, "kk-haiku", hour_ago, agent="claude", account="kk", model="claude-haiku-5-5",
                    resolved_model="claude-haiku-5-5")
    haiku = subscriptions.credit_pool_statuses(_api_credit_snapshot(now), config, now=now, tasks=tasks)
    assert haiku["claude:a:api_credit"]["spend_lower_bound"] is True
    assert haiku["claude:a:api_credit"]["usage_usd"] == pytest.approx(_OPUS_USD * (1 + 2 * 1.1) + 0.0276)


def test_claude_run_that_may_consult_the_advisor_marks_the_spend_a_lower_bound(monkeypatch, tmp_path):
    """Defect class: an advised Claude run's Opus advisor usage, which the record does not keep, is
    missing from a spend shown as exact.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _api_credit_tasks(monkeypatch, tmp_path)
    sonnet = {"model": "claude-sonnet-5-5", "resolved_model": "claude-sonnet-5-5"}
    _api_credit_run(tasks, "kk-read-only", now - timedelta(hours=1), agent="claude", account="kk", mode="read-only",
                    **sonnet)
    config = subscriptions.read_pace_config()
    pool = subscriptions.credit_pool_statuses(_api_credit_snapshot(now), config, now=now, tasks=tasks)
    assert pool["claude:a:api_credit"]["spend_lower_bound"] is False  # read-only runs never get the advisor
    _api_credit_run(tasks, "kk-write", now - timedelta(hours=1), agent="claude", account="kk",
                    mode="workspace-write", **sonnet)
    pool = subscriptions.credit_pool_statuses(_api_credit_snapshot(now), config, now=now, tasks=tasks)
    assert pool["claude:a:api_credit"]["spend_lower_bound"] is True


def test_claude_dispatch_refused_before_launch_keeps_the_expiry_signal(monkeypatch, tmp_path):
    """Defect class: a workspace-write Sonnet dispatch refused before Claude Code started, which spent
    exactly nothing, marks the spend a lower bound and silences the pool's expiry signal for the cycle.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _api_credit_tasks(monkeypatch, tmp_path)
    config = subscriptions.read_pace_config()
    readings = subscriptions.PaceReadings()
    snapshot = _api_credit_snapshot(now)
    subscriptions.credit_pool_statuses(snapshot, config, now=now - timedelta(hours=2), readings=readings, tasks=tasks)
    _api_credit_run(tasks, "kk-refused", now - timedelta(hours=1), agent="claude", account="kk", status="failed",
                    mode="workspace-write", model="claude-sonnet-5-5", resolved_model=None, resolved_model_known=False,
                    usage=None, never_started_reason="worktree setup failed")
    pool = subscriptions.credit_pool_statuses(snapshot, config, now=now, readings=readings,
                                              tasks=tasks)["claude:a:api_credit"]
    assert (pool["usage_usd"], pool["spend_lower_bound"], pool["pace_reason"]) == (0, False, "credit_expiring_unspent")
    assert pool["pace_deficit_pct_per_hour"] > 0


def test_pool_pace_and_metrics_read_credit_spend_from_the_monitor_task_store(monkeypatch, tmp_path):
    """Defect class: the routing budget or the metrics collector reads credit spend from another task store."""
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _api_credit_tasks(monkeypatch, tmp_path)
    _api_credit_run(tasks, "codex-api", now - timedelta(hours=1))
    snapshot = {**_api_credit_snapshot(now), "sources": {"usage_cache": {"status": "ok"}}}
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda now=None: snapshot)
    monkeypatch.setattr(subscriptions, "read_drain_plans", lambda: {})
    pace = state_router._pool_pace(now, tasks)
    assert pace["credit_pools"]["codex:a:api_credit"]["usage_usd"] == pytest.approx(_CODEX_USD)

    from lu_machinery.api.main import PrometheusMetricsMiddleware

    ctx = fixture_context(tmp_path)
    collectors = [collector for collector, _ in PrometheusMetricsMiddleware(ctx)._collectors
                  if isinstance(collector, subscriptions.PoolPaceCollector)]
    assert [collector._tasks for collector in collectors] == [ctx.roots.batch_state_dir / "tasks"]


@pytest.mark.parametrize(("extra_runs", "reason"), [(0, "credit_expiring_unspent"), (8, "on_target")])
def test_api_credit_pool_signals_credit_expiring_unspent_only_when_burn_trails_target(
    monkeypatch, tmp_path, extra_runs, reason,
):
    """Defect class: credit that will expire unspent at renewal shows no typed signal, or a pool on pace raises it.

    Renewal is 10 days out, so spending the balance needs about 0.42 percent of it per hour. Two
    hours of one cheap run is far below that; eight more Codex runs (about 21 USD) is above it.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _api_credit_tasks(monkeypatch, tmp_path)
    _api_credit_run(tasks, "first", now - timedelta(hours=3))
    config = subscriptions.read_pace_config()
    readings = subscriptions.PaceReadings()
    snapshot = _api_credit_snapshot(now)
    first = subscriptions.credit_pool_statuses(snapshot, config, now=now - timedelta(hours=2), readings=readings,
                                               tasks=tasks)
    assert first["codex:a:api_credit"]["unmeasured"] == ["burn"]
    _api_credit_run(tasks, "small", now - timedelta(hours=1),
                    usage={"input_tokens": 10_000, "cached_input_tokens": 0, "output_tokens": 0})
    for index in range(extra_runs):
        _api_credit_run(tasks, f"busy-{index}", now - timedelta(hours=1))
    pool = subscriptions.credit_pool_statuses(snapshot, config, now=now, readings=readings,
                                              tasks=tasks)["codex:a:api_credit"]
    assert (pool["status"], pool["pace_reason"], pool["unmeasured"]) == ("cool", reason, [])
    assert (pool["pace_deficit_pct_per_hour"] > 0) is (reason == "credit_expiring_unspent")
    assert state_router._public_credit_pool(pool)["pace_reason"] == reason

    families = {family.name: family.samples for family in subscriptions.PoolPaceCollector(
        lambda: snapshot, lambda: config, readings, tasks=tasks).collect()}
    deficit = {s.labels["pool"]: s.value for s in families["monitor_credit_pool_pace_deficit_pct_per_hour"]}
    assert (deficit["codex:a:api_credit"] > 0) is (reason == "credit_expiring_unspent")


def test_lower_bound_or_unreadable_spend_never_raises_credit_expiring_unspent(monkeypatch, tmp_path):
    """Defect class: an incomplete spend subtotal, or a store that cannot be listed, reads as a measured
    burn and raises a false credit_expiring_unspent signal or Prometheus deficit.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    tasks = _api_credit_tasks(monkeypatch, tmp_path)
    config = subscriptions.read_pace_config()
    readings = subscriptions.PaceReadings()
    snapshot = _api_credit_snapshot(now)
    first = subscriptions.credit_pool_statuses(snapshot, config, now=now - timedelta(hours=2), readings=readings,
                                               tasks=tasks)["claude:b:api_credit"]
    assert (first["usage_usd"], first["spend_lower_bound"], first["unmeasured"]) == (0, False, [])
    assert first["burn_pct_per_hour"] == 0
    # A run cancelled before it reported usage settles between the two readings: its spend is unknown.
    _api_credit_run(tasks, "szb-cancelled", now - timedelta(hours=1), agent="claude", account="szb",
                    status="cancelled", usage=None)
    pool = subscriptions.credit_pool_statuses(snapshot, config, now=now, readings=readings,
                                              tasks=tasks)["claude:b:api_credit"]
    assert (pool["spend_lower_bound"], pool["status"], pool["pace_reason"], pool["unmeasured"]) == (
        True, "unknown", "unmeasured", ["burn"])
    assert pool["pace_deficit_pct_per_hour"] is None

    # A missing store, read twice two hours apart, measures no spend at all: never a zero burn.
    missing = tmp_path / "missing" / "tasks"
    for moment in (now - timedelta(hours=2), now):
        pools = subscriptions.credit_pool_statuses(snapshot, config, now=moment, readings=readings, tasks=missing)
        for name in ("claude:a:api_credit", "claude:b:api_credit", "codex:a:api_credit"):
            assert (pools[name]["usage_usd"], pools[name]["unmeasured"], pools[name]["pace_reason"]) == (
                None, ["balance"], "unmeasured"), name


def test_pool_pace_metrics_keep_their_task_store_when_the_snapshot_fails(monkeypatch, tmp_path):
    """Defect class: the metrics fallback for a failed snapshot reads credit spend from the process's task store."""
    _api_credit_tasks(monkeypatch, tmp_path)  # the process store holds priced runs on every route
    config = copy.deepcopy(subscriptions.read_pace_config())
    # Without a snapshot only an anchor gives a cycle, so the fallback can still read spend.
    anchor = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y-%m-%dT00:00:00Z")
    config["credit_pools"]["codex:a:api_credit"]["renewal_anchor"] = anchor

    def no_snapshot():
        raise OSError("snapshot unavailable")

    collector = subscriptions.PoolPaceCollector(no_snapshot, lambda: config, subscriptions.PaceReadings(),
                                                tasks=tmp_path / "missing" / "tasks")
    families = {family.name: family.samples for family in collector.collect()}
    unmeasured = {(s.labels["pool"], s.labels["what"]): s.value for s in families["monitor_credit_pool_unmeasured"]}
    assert unmeasured[("codex:a:api_credit", "balance")] == 1.0


def test_credit_burn_never_measures_across_a_renewal():
    """Defect class: a burn measured against the last cycle's baseline raises an expiry signal just after renewal."""
    readings = subscriptions.PaceReadings()
    start = datetime(2027, 3, 31, 12, tzinfo=UTC)
    old_cycle, new_cycle = datetime(2027, 4, 1, tzinfo=UTC), datetime(2027, 5, 1, tzinfo=UTC)
    assert readings.credit_burn("pool", 100.0, start, cycle=old_cycle) is None
    # The balance fell across the renewal (a run in the new cycle), so only the cycle shows the change.
    assert readings.credit_burn("pool", 99.0, start + timedelta(hours=2), cycle=new_cycle) is None
    assert readings.credit_burn("pool", 97.0, start + timedelta(hours=4), cycle=new_cycle) == pytest.approx(1.0)


@pytest.mark.parametrize(("plan", "anchor", "now", "cycle"), [
    # Billing on the 30th: February renews on the 28th, so the March cycle starts on March 1.
    ({"renews_on": "2027-01-30", "next_renewal_on": "2027-03-30"}, None, "2027-03-10T00:00:00Z",
     ("2027-03-01T00:00:00Z", "2027-03-31T00:00:00Z")),
    ({"renews_on": "2027-01-30", "next_renewal_on": "2027-02-28"}, None, "2027-02-10T00:00:00Z",
     ("2027-01-31T00:00:00Z", "2027-03-01T00:00:00Z")),
    # An anchor on the 31st renews on February 28 at midnight, then on March 31.
    (None, "2026-01-31T00:00:00Z", "2027-03-10T00:00:00Z", ("2027-02-28T00:00:00Z", "2027-03-31T00:00:00Z")),
])
def test_credit_cycle_follows_the_billing_day_not_the_clamped_renewal(plan, anchor, now, cycle):
    """Defect class: a cycle derived from a clamped renewal date counts the last cycle's spend or drops this one's."""
    plan = {"status": "ok", **plan} if plan else {}
    start, end = subscriptions._credit_cycle(plan, anchor, datetime.fromisoformat(now))
    assert (start, end) == tuple(datetime.fromisoformat(value) for value in cycle)


def test_token_estimate_reading_requires_a_usd_amount_a_known_route_and_a_midnight_anchor():
    """Defect class: a token-estimate pool would serve a balance in the wrong unit, for no route, or off by hours."""
    good = {"account": "Codex a", "use": "dispatch", "route": {"agent": "codex", "account": "api"}, "enabled": True,
            "amount": 200, "unit": "USD", "reading": "dispatch_token_estimate", "renewal_anchor": None}
    assert subscriptions._credit_model("codex:a:api_credit", good)["reading"] == "dispatch_token_estimate"
    assert subscriptions._credit_model("codex:a:api_credit", {**good, "renewal_anchor": "2027-01-03T00:00:00Z"})
    for bad in ({"amount": None}, {"unit": "credits"}, {"route": {"agent": "codex", "account": "b-api"}},
                {"renewal_anchor": "2027-01-03T15:00:00Z"}):
        with pytest.raises(subscriptions.PaceConfigError):
            subscriptions._credit_model("codex:a:api_credit", {**good, **bad})


@pytest.mark.parametrize(("used", "hours", "burn", "elapsed_s", "expected"), [
    # Unified #3584 verdict threshold: >8% projected unused is too_slow (red <=72h, amber >72h); <=8% is ok (green).
    (40.0, 72, 51 / 72, 0, ("red", 9, "unspent_urgent")),
    (40.0, 73, 51 / 73, 0, ("amber", 9, "unspent_headroom")),
    (40.0, 72.1, 51 / 72.1, 600, ("red", 9, "unspent_urgent")),
    (40.0, 72, 52 / 72, 0, ("green", 8, "on_pace")),
    (72.0, 24, 1.0, 0, ("green", 4, "on_pace")),
    (98.0, 2, 0.5, 0, ("green", 1, "on_pace")),
    # An account that runs out within an hour of its reset is on pace; earlier is too early.
    (50.0, 50, 50 / 49.5, 0, ("green", 0, "on_pace")),
    (50.0, 50, 50 / 48.5, 0, ("runs_out", 0, "runs_out_before_reset")),
    (45.0, 0.1, 1.0, 600, ("unknown", None, "reset_passed")),
    (45.0, None, 1.0, 0, ("unknown", None, "reset_unknown")),
    (45.0, 60, None, 0, ("unknown", None, "recent_use_unknown")),
    (None, 60, 1.0, 0, ("unknown", None, "no_weekly")),
    (100.0, 60, None, 0, ("runs_out", 0, "weekly_used_up")),
])
def test_the_forecast_changes_colour_at_its_limits(used, hours, burn, elapsed_s, expected):
    """Defect class: the forecast drifts at a rounding or urgency limit, or invents a number it cannot know."""
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    weekly = {"status": "ok", "used_pct": used, "resets_at": None if hours is None else (now + timedelta(hours=hours)).isoformat()}
    forecast = subscriptions._forecast(
        {"status": "fresh", "age_s": 0, "read_at": now.isoformat()}, weekly, burn, None,
        subscriptions.read_pace_config()["unspent_headroom"], now + timedelta(seconds=elapsed_s))
    assert (forecast["status"], forecast["projected_left_pct"], forecast["reason"]) == expected


def test_a_forecast_is_withdrawn_without_a_current_reading_or_limits(tmp_path):
    """Defect class: a stale allowance or invalid warning limits still publish a colour, or alter dispatch targets."""
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    reading = {"status": "fresh", "age_s": 900, "read_at": (now - timedelta(seconds=900)).isoformat()}
    weekly = {"status": "ok", "used_pct": 40.0, "resets_at": (now + timedelta(hours=60)).isoformat()}
    config = subscriptions.read_pace_config()
    limits = config["unspent_headroom"]

    def judged(reading=reading, weekly=weekly, limits=limits, now=now):
        return subscriptions._forecast(reading, weekly, 1.0, None, limits, now)

    assert judged()["status"] == "green"
    assert judged(now=now + timedelta(seconds=1))["reason"] == "stale"
    assert judged(reading={"status": "stale", "age_s": 10, "read_at": now.isoformat()})["reason"] == "stale"
    assert judged(reading={})["reason"] == "no_reading"
    assert judged(weekly={})["reason"] == "no_weekly"
    path = tmp_path / "pool_pace.yaml"
    path.write_text(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8").replace(
        "material_leftover_pct: 5", "material_leftover_pct: false"), encoding="utf-8")
    invalid_warning = subscriptions.read_pace_config(path)
    assert invalid_warning == {**config, "unspent_headroom": None}
    assert judged(limits=None)["reason"] == "headroom_config_unavailable"
    with pytest.raises(ConfigOverrideError, match=r"unspent_headroom\.material_leftover_pct"):
        validate_config(path.name, yaml.safe_load(path.read_text(encoding="utf-8")), path)
    # Unknown keys in unspent_headroom are still refused by schema validation.
    bad_key_data = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
    bad_key_data["unspent_headroom"]["unknown_threshold_key"] = 1
    with pytest.raises(ConfigOverrideError, match=r"unspent_headroom"):
        validate_config(path.name, bad_key_data, path)


def test_projected_leftover_three_point_six_percent_marks_pool_behind():
    """Defect class: _MIN_PROJECTED_UNSPENT_PCT = 5.0 classified a 3.6% expiring leftover as on_target."""
    now = datetime(2026, 12, 17, 13, 0, tzinfo=UTC)
    reset = now + timedelta(hours=1)
    reading = {
        "freshness": "fresh",
        "fetched_at": now.isoformat(),
        "windows": {"weekly": {"used_pct": 96.4, "resets_at": reset.isoformat(), "window_minutes": 10080}},
    }
    row = subscriptions._monitor_account(reading, now, provider="agy")
    verdict = subscriptions.pool_status(row, pool="agy:gemini:b", now=now)
    assert verdict["projected_left_at_target_pct"] is not None
    assert 2.0 < verdict["projected_left_at_target_pct"] < 5.0
    assert verdict["target_verdict"] == "behind"


def test_two_token_estimate_pools_on_one_route_are_refused(tmp_path):
    """Defect class: two pools reading the same route's runs would each count the same spend."""
    data = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
    data["credit_pools"]["codex:b:api_credit"].update(
        use="dispatch", route={"agent": "codex", "account": "api"}, reading="dispatch_token_estimate")
    path = tmp_path / "pool_pace.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(subscriptions.PaceConfigError):
        subscriptions.read_pace_config(path)


def test_post_entry_provider_probe_timestamp_not_rejected_by_stale_clock(monkeypatch, tmp_path):
    """Defect class (#2552): stale clock captured before the provider probe rejects a fresh reading.

    When ``compute_routing_budget`` runs with ``now=None`` and a provider probe (via ``fresh_codexbar=True``
    or a concurrent background refresh) finishes after compute entry, ``fetched_at`` is later than the
    pre-probe ``current_time``; ``_fresh_at`` then rejects both ``codex:a`` and ``codex:b`` credit balances
    as ``credits_unverified`` and stamps ``generated_at`` earlier than ``fetched_at``.
    """
    budget_path = _configure_base(monkeypatch, tmp_path)
    t0 = datetime(2026, 12, 11, 22, 54, 32, 323000, tzinfo=UTC)
    clock = [t0]

    class _AdvancingDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock[0]
            return current if tz is None else current.astimezone(tz)

    def _probe(lane: str) -> dict | None:
        if lane not in {"codex", "codex:b"}:
            return None
        # Probe completes ~1.1s after compute entry (same race as ?fresh_codexbar=true).
        clock[0] = clock[0] + timedelta(seconds=1.14)
        return {
            "lane": lane,
            "source": "codex_oauth",
            "freshness": "fresh",
            "stale": False,
            "age_s": 0.1,
            "weekly_used_pct": 100.0,
            "weekly_remaining_pct": 0.0,
            "secondary_used_pct": 100.0,
            "secondary_remaining_pct": 0.0,
            "credit_balance": 48252.98,
            "fetched_at": clock[0].isoformat().replace("+00:00", "Z"),
            "weekly_resets_at": "2026-12-14T09:36:31Z",
        }

    monkeypatch.setattr(state_router, "datetime", _AdvancingDatetime)
    monkeypatch.setattr(state_router, "get_provider_usage_data", _probe)
    monkeypatch.setattr(state_router, "get_cursor_lane_usage", lambda: None)
    monkeypatch.setattr(state_router, "summarize_fleet_burn", lambda *_a, **_k: {"windows": {}})
    monkeypatch.setattr(
        credit_lane,
        "read_recent_rate_limits",
        lambda *_a, **_k: {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}},
    )
    data = state_router.compute_routing_budget(
        None,
        budget_config_path=budget_path,
        tasks_dir=tmp_path / "tasks",
        project_root=tmp_path,
        curriculum_root=tmp_path,
        batch_state_dir=tmp_path,
    )
    generated_at = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
    for key in ("codex:a", "codex:b"):
        row = data["codex_accounts"][key]
        fetched_at = datetime.fromisoformat(row["codexbar"]["fetched_at"].replace("Z", "+00:00"))
        assert generated_at >= fetched_at, (key, data["generated_at"], row["codexbar"]["fetched_at"])
        assert row["credit"]["state"] == credit_lane.CREDIT_BALANCE_PRESENT, (key, row["credit"])
        assert row["credit"]["allowlist_applies"] is True, (key, row["credit"])
        assert row["credit"]["credit_balance"] == pytest.approx(48252.98)


# --- pool burn and its consumers (#2955) --------------------------------------------------------------

_BURN_NOW = datetime(2026, 12, 18, 0, 20, tzinfo=UTC)  # twenty minutes past a UTC midnight
_THREAD = "019b2f00-1111-7222-8333-444455556666"
_SECRETS = ("sk-ant-planted-0001", "owner.private@example.com", "planted-lease-id", "kk")


def _z(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _meter(used: float, *, minutes: float = 0, reset: datetime | None = None, slot: str = "codex:a") -> dict:
    at = _z(_BURN_NOW - timedelta(minutes=minutes))
    return {"provider": slot.split(":")[0], "slot": slot, "window": "weekly", "observed_at": at,
            "source_observed_at": at, "used_percent": used,
            "resets_at": _z(reset or _BURN_NOW + timedelta(days=3)), "status": "known", "reason": None}


def _burn_budget(used: float | None, *, minutes: float = 1, reset: datetime | None = None) -> dict:
    """The routing budget's own Codex account rows, as ``quota_history`` reads them."""
    meter = {"weekly_used_pct": used, "fetched_at": _z(_BURN_NOW - timedelta(minutes=minutes)), "freshness": "fresh",
             "stale": False, "weekly_resets_at": _z(reset or _BURN_NOW + timedelta(days=3))}
    return {"pools": {"codex:a": {}, "codex:b": {}, "claude:a": {}, "agy:gemini": {}, "grok": {}},
            "codex_accounts": {"codex:a": {"codexbar": meter}}}


def _burn_run(tasks: Path, name: str, *, started: float, finished: float | None = None, archived: bool = False,
              **fields) -> Path:
    """One task record; ``started`` and ``finished`` are minutes before ``_BURN_NOW``."""
    record = {"schema_version": 2, "task_id": name, "run_nonce": f"n-{name}", "agent": "codex", "model": CURRENT_SOL,
              "codex_account": "sub", "mode": "workspace-write", "repo": "machinery", "hard_timeout": 28800,
              "status": "running" if finished is None else "done",
              "started_at": _z(_BURN_NOW - timedelta(minutes=started)),
              "finished_at": None if finished is None else _z(_BURN_NOW - timedelta(minutes=finished)), **fields}
    path = (tasks / "archive" if archived else tasks) / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _collect_burn(tmp_path: Path, budget: dict | None = None, samples=(), **kwargs) -> dict:
    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    history = tmp_path / "samples.jsonl"
    history.write_text("".join(json.dumps(sample) + "\n" for sample in samples), encoding="utf-8")
    return pool_burn_attribution.collect(
        budget or _burn_budget(40), tasks, lambda agent, record: state_router._in_flight_pool_key(agent, record, None),
        now=_BURN_NOW, history_path=history, sessions=kwargs.pop("sessions", pool_burn_attribution.SessionReader()))


def _codex_usage(total_in: int, cached: int, out: int, reasoning: int = 0) -> dict:
    return {"input_tokens": total_in, "cached_input_tokens": cached, "output_tokens": out,
            "reasoning_output_tokens": reasoning}


def _log(tasks: Path, name: str, events: list[dict], *, written: float = 0) -> dict:
    path = tasks / "logs" / f"{name}.stdout.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    stamp = (_BURN_NOW - timedelta(minutes=written)).timestamp()
    os.utime(path, (stamp, stamp))
    return {"log_paths": {"stdout": str(path), "stderr": str(path), "provider": None}}


@pytest.mark.parametrize(("budget", "samples", "quarter", "hour"), [
    # 7 pp/h for an hour; the ten-minute samples never land exactly on either window's edge.
    (_burn_budget(40, minutes=0), [_meter(33, minutes=60), _meter(38, minutes=20), _meter(39, minutes=10)],
     (6.0, None), (7.0, None)),
    (_burn_budget(40, minutes=0), [_meter(40, minutes=62), _meter(40, minutes=12)], (0.0, None), (0.0, None)),
    # Nothing earlier, or only a reading far outside the window, is not a burn of zero.
    (_burn_budget(40), [], (None, "no_baseline"), (None, "no_baseline")),
    (_burn_budget(40), [_meter(10, minutes=600)], (None, "no_baseline"), (None, "no_baseline")),
    # The pool refilled twelve minutes ago: the fall from 90 to 2 is neither negative burn nor zero.
    (_burn_budget(4, minutes=0, reset=_BURN_NOW + timedelta(days=7)),
     [_meter(90, minutes=60), _meter(91, minutes=22), _meter(2, minutes=12, reset=_BURN_NOW + timedelta(days=7))],
     (10.0, None), (None, "reset_in_window")),
])
def test_pool_burn_measures_both_windows_or_says_why_not(tmp_path, budget, samples, quarter, hour) -> None:
    """Defect class: a missing baseline or a refill inside the window is published as zero or negative burn."""
    row = _collect_burn(tmp_path, budget, samples)["pools"]["codex:a"]
    assert (row["burn"]["15m"]["pp_per_hour"], row["burn"]["15m"]["reason"]) == quarter
    assert (row["burn"]["1h"]["pp_per_hour"], row["burn"]["1h"]["reason"]) == hour


@pytest.mark.parametrize(("minutes", "later_reset_shift_h", "quarter", "hour"), [
    (3 * 24 * 60, None, "no_baseline", "no_baseline"),
    (30, None, "no_baseline", "reset_in_window"),
    (10, None, "reset_in_window", "reset_in_window"),
    (30, 2, "no_baseline", "reset_in_window"),
])
def test_missing_burn_baseline_only_reports_refills_inside_each_window(
    tmp_path, minutes, later_reset_shift_h, quarter, hour,
) -> None:
    """A gap after a refill must not make an older refill look recent, and a later reset-time shift must not clear an in-window refill."""
    reset = _BURN_NOW - timedelta(minutes=minutes)
    next_reset = reset + timedelta(days=7)
    final_reset = next_reset if later_reset_shift_h is None else next_reset + timedelta(hours=later_reset_shift_h)
    samples = [
        _meter(90, minutes=minutes + 5, reset=reset),
        _meter(2, minutes=minutes - 5, reset=next_reset),
    ]
    burn = _collect_burn(tmp_path, _burn_budget(4, minutes=0, reset=final_reset), samples)["pools"]["codex:a"]["burn"]
    assert (burn["15m"]["reason"], burn["1h"]["reason"]) == (quarter, hour)


def test_stale_or_missing_readings_are_exported_as_unknown_never_zero(tmp_path) -> None:
    """Defect class: a stale meter, a pool without a reading, or a stored result served late still shows numbers."""
    def exported(result: dict) -> dict[tuple[str, ...], float]:
        return {(family.name, *sample.labels.values()): sample.value
                for family in pool_burn_attribution.metric_families(result, tasks=True) for sample in family.samples}

    samples = [_meter(33, minutes=61), _meter(38, minutes=16)]
    fresh = _collect_burn(tmp_path, _burn_budget(40), samples)
    metrics = exported(fresh)
    assert metrics["monitor_pool_burn_remaining_pct", "codex:a"] == 60
    assert metrics["monitor_pool_burn_reading_age_seconds", "codex:a"] == 60
    assert metrics["monitor_pool_burn_pp_per_hour", "codex:a", "1h"] == 7.0
    for result, pool, state in (
        (fresh, "codex:b", "unknown"),
        ({}, "codex:a", "unknown"),
        (_collect_burn(tmp_path, _burn_budget(40, minutes=20), samples), "codex:a", "stale"),
        (pool_burn_attribution.aged(fresh, 841), "codex:a", "stale"),
    ):
        metrics = exported(result)
        assert metrics["monitor_pool_burn_reading_state", pool, state] == 1
        assert metrics["monitor_pool_burn_reading_state", pool, "known"] == 0
        assert [metrics["monitor_pool_burn_known", pool, window] for window in ("15m", "1h")] == [0, 0]
        assert ("monitor_pool_burn_remaining_pct", pool) not in metrics
        assert not any(key[:2] == ("monitor_pool_burn_pp_per_hour", pool) for key in metrics)
    assert pool_burn_attribution.aged(fresh, 839)["pools"]["codex:a"]["reading_state"] == "known"
    assert pool_burn_attribution.aged(fresh, 901)["pools"]["codex:a"]["consumers"] is None
    assert pool_burn_attribution.aged(fresh, 901)["pools"]["codex:a"]["avg_workers_1h"] is None


def test_pool_burn_avg_workers_1h_matches_burn_window_and_excludes_unrelated_runs(tmp_path) -> None:
    """Defect class (F3): avg_workers_1h miscounts task overlap against the measured 1h burn span,
    includes tasks started after the meter reading or API-key/dead runs, or fails to withdraw on expiry."""
    tasks = tmp_path / "tasks"
    # Burn reading at _BURN_NOW - 1m (40%), baseline at _BURN_NOW - 61m (34%) -> span = 3600s = [now-61m, now-1m].
    samples = [_meter(34, minutes=61)]
    # 1) Active run spanning the entire burn window -> 1.0 worker
    _burn_run(tasks, "full-span", started=120)
    # 2) Settled run overlapping half of [now-61m, now-1m]: [now-41m, now-11m] = 30m -> 0.5 worker
    _burn_run(tasks, "half-span", started=41, finished=11)
    # 3) Active run started 30s ago (AFTER read_at at now-1m) -> 0.0 overlap with burn window!
    _burn_run(tasks, "after-read", started=0.5)
    # 4) API-key run -> excluded from subscription pool
    _burn_run(tasks, "api-only", started=90, codex_account="api")
    # 5) Dead run past deadline -> excluded
    _burn_run(tasks, "dead-run", started=2000)

    result = _collect_burn(tmp_path, _burn_budget(40, minutes=1), samples)
    row = result["pools"]["codex:a"]
    assert row["burn"]["1h"]["pp_per_hour"] == pytest.approx(6.0)
    assert row["avg_workers_1h"] == pytest.approx(1.5)
    # Other pool with known reading but no tasks has 0.0 avg workers (never None when tasks are readable).
    assert result["pools"]["codex:b"]["avg_workers_1h"] is None  # codex:b reading_state is unknown
    # Stale aging past 900s withdraws avg_workers_1h.
    assert pool_burn_attribution.aged(result, 850)["pools"]["codex:a"]["avg_workers_1h"] is None


@pytest.mark.parametrize(("late_s", "expired"), [(901, False), (0, True)])
def test_a_public_burn_row_served_late_gains_no_internal_key(tmp_path, late_s: float, expired: bool) -> None:
    """Defect class (F5): a stale or expired public row grows ``avg_workers_1h``, a key ``public_view`` withholds."""
    collected = _collect_burn(tmp_path, _burn_budget(40), [_meter(33, minutes=61)])
    internal = collected["pools"]["codex:a"]
    public = pool_burn_attribution.public_view(collected)["codex:a"]
    assert internal["avg_workers_1h"] is not None and public["reading_state"] == "known"

    def served(row: dict) -> dict:
        budget = {"pools": {"codex:a": {"measured_burn": row}}}
        pool_burn_attribution.serve_rows(budget, named=False, now=_BURN_NOW.timestamp() + late_s, expired=expired)
        return budget["pools"]["codex:a"]["measured_burn"]

    late = served(public)
    assert late["reading_state"] == "stale" and late.keys() == public.keys()
    assert served(internal)["avg_workers_1h"] is None  # a row that carries the number still withdraws it


def test_settled_usage_is_normalized_per_harness_across_midnight(tmp_path) -> None:
    """Defect class: inclusive cache or reasoning counters counted twice, cache-only use dropped, missing counters
    read as zero, or a run that began before 00:00 UTC lost from the hour."""
    tasks = tmp_path / "tasks"
    _burn_run(tasks, "cached", started=45, finished=5, usage=_codex_usage(1000, 1000, 0))
    _burn_run(tasks, "codex", started=45, finished=5, usage=_codex_usage(1000, 600, 200, 150))
    _burn_run(tasks, "absent", started=45, finished=5, usage=None)
    _burn_run(tasks, "long", started=110, finished=10, usage=_codex_usage(900, 0, 100))
    _burn_run(tasks, "earlier", started=200, finished=61, usage=_codex_usage(9000, 0, 0))
    _burn_run(tasks, "claude", agent="claude", claude_account="a", model="claude-opus-5-5", started=30, finished=1,
              usage={"input_tokens": 10, "cache_creation_input_tokens": 90, "cache_read_input_tokens": 900,
                     "output_tokens": 50})
    _burn_run(tasks, "agy", agent="agy", model="gemini-4-neon-high", started=30, finished=1,
              usage={"input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 30, "thinking_tokens": 20})
    result = _collect_burn(tmp_path)
    rows = {row["task_id"]: row for row in result["tasks"]}
    fields = pool_burn_attribution.TOKEN_FIELDS
    assert {name: tuple(row[key] for key in fields) for name, row in rows.items()} == {
        "cached": (1000, 0, 0, 0), "codex": (1000, 400, 200, 150), "absent": (None,) * 4, "long": (900, 900, 100, 0),
        "claude": (1000, 100, 50, None), "agy": (1000, 100, 50, 20),
    }
    assert {name: row["last_hour_tokens"] for name, row in rows.items()} == {
        "cached": 1000, "codex": 1200, "absent": None, "long": 500, "claude": 1050, "agy": 1050}
    assert {name for name, row in rows.items() if row["estimated"]} == {"long"}
    assert (rows["absent"]["usage_state"], rows["absent"]["usage_reason"]) == ("unavailable", "usage_missing")
    consumers = result["pools"]["codex:a"]["consumers"]
    assert [(item["task_id"], item["share_pct"]) for item in consumers["top_consumers"]] == [
        ("codex", 44.4), ("cached", 37.0), ("long", 18.5)]
    assert (consumers["measured_tasks"], consumers["unmeasured_tasks"]) == (3, 1)


def test_an_account_switch_inside_the_hour_charges_each_run_to_its_own_pool(tmp_path) -> None:
    """Defect class: a task id dispatched again on the other account moves its first run's tokens there."""
    tasks = tmp_path / "tasks"
    _burn_run(tasks, "switched", started=50, finished=30, archived=True, run_nonce="first",
              usage=_codex_usage(700, 0, 0))
    _burn_run(tasks, "switched", started=25, finished=5, run_nonce="second", codex_account="b-sub",
              usage=_codex_usage(300, 0, 0))
    _burn_run(tasks, "api-key", started=25, finished=5, codex_account="api", usage=_codex_usage(5, 0, 0))
    result = _collect_burn(tmp_path)
    assert {(row["pool"], row["account"], row["run_nonce"], row["last_hour_tokens"]) for row in result["tasks"]} == {
        ("codex:a", "a", "first", 700), ("codex:b", "b", "second", 300)}


def test_running_tasks_report_incremental_usage_or_say_why_not(monkeypatch, tmp_path) -> None:
    """Defect class: a long coordinator's whole-run total blamed on the last hour, one Claude message counted once
    per event, and a harness without live counters shown as using nothing."""
    tasks, home = tmp_path / "tasks", tmp_path / "codex-home"
    monkeypatch.setattr(pool_burn_attribution, "codex_account_home", lambda _label: home)
    rollout = home / "sessions" / "2026" / "12" / "17" / f"rollout-x-{_THREAD}.jsonl"
    rollout.parent.mkdir(parents=True)

    def counted(minutes: float, usage: dict) -> str:
        return json.dumps({"type": "event_msg", "timestamp": _z(_BURN_NOW - timedelta(minutes=minutes)),
                           "payload": {"type": "token_count", "info": {"total_token_usage": usage}}}) + "\n"

    rollout.write_text(counted(300, _codex_usage(1_000_000, 900_000, 5000)) + counted(70, _codex_usage(
        400_000_000, 390_000_000, 1_000_000)) + counted(2, _codex_usage(460_000_000, 449_000_000, 1_100_000, 40)),
        encoding="utf-8")
    _burn_run(tasks, "turn", started=480, orchestrator={"stream": "epic:2955"},
              **_log(tasks, "turn", [{"type": "thread.started", "thread_id": _THREAD}]))

    def said(identity: str, minutes: float, cached: int) -> dict:
        return {"type": "assistant", "timestamp": _z(_BURN_NOW - timedelta(minutes=minutes)), "message": {
            "id": identity, "usage": {"input_tokens": 1, "cache_read_input_tokens": cached, "output_tokens": 3}}}

    _burn_run(tasks, "claude-run", agent="claude", claude_account="a", model="claude-opus-5-5", started=90,
              parent_stream="epic:2955", review_risk="high", **_log(tasks, "claude-run", [
                  said("m1", 80, 99), said("m2", 10, 199), said("m2", 10, 199), said("m3", 5, 299)]))
    step = {"event": "step_update", "step_update": {"conversation_id": "c", "step_index": 1, "usage": {
        "input_tokens": 100, "cache_read_tokens": 1100, "output_tokens": 0, "thinking_tokens": 0}}}
    _burn_run(tasks, "agy-run", agent="agy", model="gemini-4-neon-high", started=120, mode="read-only",
              **_log(tasks, "agy-run", [step, step]))
    _burn_run(tasks, "grok-run", agent="grok", model="grok-4.7", started=20)
    _burn_run(tasks, "remote", started=20, log_paths={"stdout": str(tmp_path / "absent.log")})
    _burn_run(tasks, "dead", started=2000)  # far past its deadline: it died without settling
    sessions = pool_burn_attribution.SessionReader()
    result = _collect_burn(tmp_path, sessions=sessions)
    rows = {row["task_id"]: row for row in result["tasks"]}
    assert {name: (row["usage_state"], row["usage_reason"], row["last_hour_tokens"], row["estimated"])
            for name, row in rows.items()} == {
        "turn": ("incremental", None, 60_100_000, False),
        "claude-run": ("incremental", None, 500, False),
        "agy-run": ("incremental", None, 600, True),  # AGY dates nothing, so its total is spread over the run
        "grok-run": ("unavailable", "reported_only_at_settlement", None, False),
        "remote": ("unavailable", "session_log_unavailable", None, False),
    }
    assert {name: (row["role"], row["lane"]) for name, row in rows.items()} == {
        "turn": ("coordinator", "epic:2955"), "claude-run": ("reviewer", "epic:2955"), "agy-run": ("reader", None),
        "grok-run": ("worker", None), "remote": ("worker", None)}
    assert rows["claude-run"]["lower_bound"] and rows["claude-run"]["output_tokens"] is None
    assert result["pools"]["grok"]["consumers"]["unmeasured_tasks"] == 1

    # The next pass reads only what was appended; a half-written line waits for the one after.
    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(counted(0, _codex_usage(461_000_000, 450_000_000, 1_100_000)) + '{"type": "event_msg", "pa')
    rows = {row["task_id"]: row for row in _collect_burn(tmp_path, sessions=sessions)["tasks"]}
    assert rows["turn"]["last_hour_tokens"] == 61_100_000 and rows["claude-run"]["last_hour_tokens"] == 500


def _render_pool_burn(budget: dict) -> str:
    script = r"""
    const fs = require('fs');
    globalThis.Machinery = require(process.argv[1]);
    const html = fs.readFileSync(process.argv[2], 'utf8');
    const tag = '<script src="/machinery.js"></script>';
    const after = html.slice(html.indexOf(tag) + tag.length);
    const body = after.slice(after.indexOf('<script>') + '<script>'.length, after.indexOf('const PANELS = ['));
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    Date.now = () => Date.parse(input.now);
    console.log(new Function('Machinery', body + '\nreturn renderUsage;')(globalThis.Machinery)(null, input.budget));
    """
    dashboards = machinery_path("api/dashboards")
    result = subprocess.run(
        ["node", "-e", script, str(dashboards / "machinery.js"), str(dashboards / "subscriptions.html")],
        input=json.dumps({"now": _z(_BURN_NOW), "budget": budget}), capture_output=True, text=True, check=True,
        timeout=30)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", result.stdout))


def test_pool_burn_names_consumers_on_the_page_without_private_detail(tmp_path) -> None:
    """Defect class: a private task's name, a credential, an API-key label or an address reaches the response, the
    shared metrics or the page; or the page shows a stale burn as current."""
    tasks = tmp_path / "tasks"
    planted = {"options": {"command": _SECRETS[0]}, "initiator": _SECRETS[1], "error": _SECRETS[0],
               "turn_lease": {"lease_id": _SECRETS[2]}, "provider_session_id": _SECRETS[2]}
    _burn_run(tasks, "public-run", started=30, finished=1, usage=_codex_usage(900, 800, 100),
              parent_stream="epic:2955", **planted)
    _burn_run(tasks, "secret-project-run", started=30, finished=1, usage=_codex_usage(1000, 0, 0),
              parent_stream="epic:77", data_class="private", **planted)
    _burn_run(tasks, "unbound-run", started=30, finished=1, usage=_codex_usage(500, 0, 0), repo=None)
    _burn_run(tasks, "key-run", agent="claude", claude_account="kk", started=30, finished=1, usage={})
    result = _collect_burn(tmp_path, _burn_budget(40), [_meter(33, minutes=61), _meter(38, minutes=16)])
    result["pools"]["codex:a"]["note"] = result["pools"][_SECRETS[1]] = {"token": _SECRETS[0]}
    budget = state_router._public_routing_budget({
        "diagnostics": {"stale": False, "stale_threshold_s": 900}, "pools": {"codex:a": {}, "codex:b": {}},
        "pool_burn": result})
    assert "pool_burn" not in budget  # the internal result names private tasks
    served = budget["pools"]
    assert [(item["task"], item["lane"], item["share_pct"]) for item in
            served["codex:a"]["measured_burn"]["consumers"]["top_consumers"]] == [
        ("public-run", "epic:2955", 40.0), ("private task", None, 40.0), ("private task", None, 20.0)]
    page = _render_pool_burn(budget)
    for shown in ("Codex a 60% left", "15 minutes: 8.0 % an hour", "1 hour: 7.0 % an hour", "full in", "40% public-run worker",
                  "Codex b left unknown", "1 hour: unknown"):
        assert shown in page, (shown, page)
    served["codex:a"]["measured_burn"]["read_at"] = _z(_BURN_NOW - timedelta(minutes=16))
    served["codex:b"]["measured_burn"].update(reading_state="unknown", burn={
        "15m": {"pp_per_hour": None, "reason": "reading_unknown"}, "1h": {"pp_per_hour": None, "reason": "reading_unknown"}})
    budget["diagnostics"]["stale"] = True
    stale = _render_pool_burn(budget)
    assert "15 minutes: unknown (too old to show)" in stale and "15 minutes: unknown (no reading)" in stale
    assert "public-run" not in stale and "full in" not in stale
    assert "Codex a left unknown" in stale and "7.0 % an hour" not in stale

    shared = generate_latest(_Families(pool_burn_attribution.metric_families(result, tasks=False))).decode()
    local = generate_latest(_Families(pool_burn_attribution.metric_families(result, tasks=True))).decode()
    assert "public-run" not in shared and 'task="secret-project-run"' in local
    for text in (json.dumps(served), page, shared, local):
        assert not any(re.search(rf"(?<![A-Za-z]){re.escape(secret)}(?![A-Za-z])", text) for secret in _SECRETS)
    for text in (json.dumps(served), page, shared):
        assert "secret-project" not in text and "unbound-run" not in text and "epic:77" not in text


class _Families:
    def __init__(self, families) -> None:
        self._families = list(families)

    def collect(self):
        return self._families


def test_spend_down_config_validation_and_default_false(tmp_path) -> None:
    """Defect class (#3009): spend_down accepts non-boolean values or defaults to True on unconfigured pools."""
    shipped = subscriptions.read_pace_config()
    sub_pools = shipped["subscription_pools"]
    assert sub_pools["codex:a"]["spend_down"] is True
    for other in ("claude:a", "claude:b", "codex:b", "agy:gemini", "agy:gemini:b"):
        assert sub_pools[other]["spend_down"] is False, other

    raw_base = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text(encoding="utf-8"))
    for bad in ("true", 1, 0, None, ["true"]):
        bad_doc = copy.deepcopy(raw_base)
        bad_doc["subscription_pools"]["codex:a"]["spend_down"] = bad
        path = tmp_path / "pool_pace.yaml"
        path.write_text(yaml.safe_dump(bad_doc), encoding="utf-8")
        with pytest.raises(subscriptions.PaceConfigError):
            subscriptions.read_pace_config(path)
        with pytest.raises(ConfigOverrideError, match=r"subscription_pools\.codex:a\.spend_down"):
            validate_config("pool_pace.yaml", bad_doc, path)


def test_spend_down_pool_uses_credit_headroom_skips_pace_cap_and_conserve_while_non_spend_down_keeps_caps() -> None:
    """Defect class (#3009): a spend_down pool stays weekly-pace-capped (extra_workers=0, runs_out_before_reset,
    weekly_used_up) or closed by conserve, or depleted credits block the remaining week or bypass its caps.
    """
    from lu_machinery.dispatcher import allowance_pacing, pool_pace

    now = datetime(2026, 12, 19, 7, 15, tzinfo=UTC)
    read_at = (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    reset_at = (now + timedelta(hours=84)).isoformat().replace("+00:00", "Z")
    runout_at = (now + timedelta(hours=36)).isoformat().replace("+00:00", "Z")
    shipped = subscriptions.read_pace_config()

    def _row(account: str, *, used: float = 70.0, credits: dict[str, object] | None = None,
             reading_status: str = "fresh") -> dict[str, object]:
        return {
            "account": account,
            "reading": {"status": reading_status, "read_at": read_at, "age_s": 30 if reading_status == "fresh" else 1200},
            "weekly": {
                "status": "ok", "used_pct": used, "used_pct_exact": used, "left_pct": round(100.0 - used, 1),
                "resets_at": reset_at, "resets_in_s": 84 * 3600, "reset_passed": False, "window_minutes": 10080,
            },
            "session": {"status": "unknown", "reason": "not_reported"},
            "pace": {
                "status": "ok", "state": "deficit", "headroom_pct": round(50.0 - used, 1),
                "expected_used_pct": 50.0, "lasts_to_reset": False,
                "runs_out_at": runout_at, "runs_out_in_s": 36 * 3600, "source": "provider",
            },
            "credits": credits if credits is not None else {"status": "none"},
        }

    # 1. Fast-burning codex:a (spend_down=True) with positive credits vs codex:b (spend_down=False)
    snap = {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "stale_after_s": 900,
        "sources": {"usage_cache": {"status": "ok"}},
        "providers": [{"provider": "codex", "label": "Codex", "accounts": [
            _row("Codex a", used=70.0, credits={"status": "ok", "balance": 1250.5, "unit": "credits"}),
            _row("Codex b", used=70.0, credits={"status": "none"}),
        ]}],
    }
    verdicts = subscriptions.pool_statuses(snap, plans={}, now=now, config=shipped)
    view = state_router._pool_view(
        {"pools": verdicts, "subscriptions": {**snap, "_pace_config": shipped}},
        {"codex:a": 3, "codex:b": 3},
        now=now,
    )
    pub = state_router._public_routing_budget({"generated_at": now.isoformat().replace("+00:00", "Z"), "pools": view})

    a = pub["pools"]["codex:a"]
    b = pub["pools"]["codex:b"]
    assert a["spend_down"] is True
    assert a["status"] == "cool"
    assert a["pace_reason"] == "spend_down"
    assert a["headroom_source"] == "credits"
    assert a["credit_balance"] == 1250.5
    assert a["spend_allowed"] is True
    assert a["conserve"] is False
    assert a["extra_workers"] is None  # not capped to 0 by weekly plan pace
    assert a["runs_out_at"] is None
    assert credit_lane.active_pool_pace({"pool_pace": a})

    # Non-spend_down codex:b retains weekly plan pace cap (runs_out_before_reset + extra_workers == 0).
    assert b["spend_down"] is False
    assert b["headroom_source"] == "plan"
    assert b["pace_reason"] == "runs_out_before_reset"
    assert b["pace_deficit_pct_per_hour"] is not None and b["pace_deficit_pct_per_hour"] < 0
    assert b["extra_workers"] == 0

    # Dispatcher pool_pace.choose uses codex:a credit headroom without penalizing it for negative weekly deficit.
    choice = pool_pace.choose("codex", "sub", pub, lambda _label: None, now=now)
    assert (choice["chosen"], choice["source"], choice["reason"]) == ("sub", "pace", "sibling_ahead_of_line")

    # 2. Weekly plan 100% used on codex:a with positive credits stays cool/spend_down (not near_cap).
    weekly_full = subscriptions.pool_status(
        _row("Codex a", used=100.0, credits={"status": "ok", "balance": 800.0, "unit": "credits"}),
        pool="codex:a", plans={}, now=now, model=shipped["subscription_pools"]["codex:a"],
    )
    assert (weekly_full["status"], weekly_full["pace_reason"], weekly_full["spend_allowed"]) == (
        "cool", "spend_down", True,
    )
    assert state_router._extra_workers(weekly_full) is None

    # 3. Drain plan conserve=True is skipped for spend_down=True (codex:a), but closes non-spend_down (codex:b).
    conserve_plans = {
        "codex:a": subscriptions.DrainPlan(window_resets_at=reset_at, deadline=None, after=None, conserve=True, cto_reserve_pct=None),
        "codex:b": subscriptions.DrainPlan(window_resets_at=reset_at, deadline=None, after=None, conserve=True, cto_reserve_pct=None),
    }
    conserved = subscriptions.pool_statuses(snap, plans=conserve_plans, now=now, config=shipped)
    assert (conserved["codex:a"]["conserve"], conserved["codex:a"]["status"], conserved["codex:a"]["pace_reason"]) == (
        False, "cool", "spend_down",
    )
    assert credit_lane.plan_closed({"pool_pace": {**conserved["codex:a"], "conserve": True}}) is False
    assert (conserved["codex:b"]["conserve"], conserved["codex:b"]["status"], conserved["codex:b"]["pace_reason"]) == (
        True, "near_cap", "conserve",
    )
    assert credit_lane.plan_closed({"pool_pace": conserved["codex:b"]}) is True

    # 4. Empty credits must not block a measured week or bypass either window.
    pool = "codex:a"
    week = {"usedPercent": 70, "resetsAt": reset_at, "windowMinutes": 10080}
    entry = {"read_at": read_at, "usage": {"usage": {"secondary": week}, "credits": {"remaining": 0}}}
    account = subscriptions._cache_account(entry, now, provider="codex")
    account["account"] = "Codex a"
    account["session"] = subscriptions._window("Session", 10, (now + timedelta(hours=2)).isoformat(), 300, now)
    snap["providers"][0]["accounts"] = [account]
    states = subscriptions.pool_statuses(snap, plans={}, now=now, config=shipped)
    pools = state_router._pool_view({"pools": states, "subscriptions": snap}, {}, now=now)
    budget = state_router._public_routing_budget({"generated_at": now.isoformat(), "pools": pools})
    windows = allowance_pacing.windows(pool, budget, now.timestamp(), shipped, priority=True)
    assert [(w.name, w.remaining) for w in windows] == [("weekly", 30), ("five_hour", 90)]
    assert budget["pools"][pool]["extra_workers"] == 0  # ahead of weekly pace
    # A missing marker (old snapshot) cannot authorize a mode mismatch.
    del budget["pools"][pool]["credit_used_up"]
    with pytest.raises(ValueError, match="policy_mismatch"):
        allowance_pacing.windows(pool, budget, now.timestamp(), shipped, priority=True)

    week["usedPercent"] = 100
    exhausted = subscriptions.pool_status(subscriptions._cache_account(entry, now, provider="codex"),
                                          pool=pool, plans={}, now=now, model=shipped["subscription_pools"][pool])
    assert (exhausted["status"], exhausted["pace_reason"], exhausted["spend_allowed"]) == ("near_cap", "credit_used_up", False)
    assert state_router._extra_workers(exhausted) == 0

    entry["usage"]["credits"]["remaining"] = 0.01
    funded = subscriptions.pool_status(subscriptions._cache_account(entry, now, provider="codex"),
                                       pool=pool, plans={}, now=now, model=shipped["subscription_pools"][pool])
    assert (funded["spend_down"], funded["credit_balance"], funded["spend_allowed"]) == (True, 0.01, True)

    for bad_credits, r_status in (
        ({"status": "unknown", "reason": "balance_not_read"}, "fresh"),
        ({"status": "none"}, "fresh"),
        ({"status": "ok", "balance": 500.0, "unit": "credits"}, "stale"),
    ):
        bad_verdict = subscriptions.pool_status(
            _row("Codex a", used=70.0, credits=bad_credits, reading_status=r_status),
            pool="codex:a", plans={}, now=now, model=shipped["subscription_pools"]["codex:a"],
        )
        assert bad_verdict["status"] == "unknown"
        assert bad_verdict["spend_allowed"] is False
        assert bad_verdict["credit_balance"] is None

    # Withdrawn stale pools clear credit_balance and extra_workers while retaining spend_down=True.
    withdrawn = state_router._withdrawn_pools(pub["pools"])
    assert withdrawn["codex:a"]["spend_down"] is True
    assert withdrawn["codex:a"]["credit_balance"] is None
    assert withdrawn["codex:a"]["extra_workers"] is None
