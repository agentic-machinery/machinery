"""Tests for offline dispatch routing replay and baseline reporting (#3584)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.ops import routing_replay as replay

NOW = datetime(2026, 12, 27, 9, 20, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pool_row(
    agent: str,
    account: str,
    *,
    used: float,
    burn: float,
    reset_hours: float,
    reserved: bool = False,
) -> dict[str, Any]:
    required = (100.0 - used) / reset_hours
    return {
        "kind": "subscription",
        "status": "cool",
        "target_model": "fixed_anchor",
        "weekly_resets_at": _iso(NOW + timedelta(hours=reset_hours)),
        "resets_at": _iso(NOW + timedelta(hours=reset_hours)),
        "used_pct": used,
        "required_burn_pct_per_hour": required,
        "burn_pct_per_hour": burn,
        "burn_3h_pct_per_hour": burn,
        "pace_deficit_pct_per_hour": required - burn,
        "reserved_for_reviews": reserved,
        "has_fallback": True,
    }


def _write_jsonl(path: Path, rows: list[Any]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_replay_detects_too_fast_account_choice_while_sibling_has_room(tmp_path: Path) -> None:
    """Defect class (#3584): replay fails to count unpinned choices sent to a too_fast account when a sibling is too_slow."""
    choices = tmp_path / "choices.jsonl"
    row = {
        "task_id": "t-claude-1",
        "status": "done",
        "agent": "claude",
        "model": "claude-opus-5-6",
        "mode": "workspace-write",
        "started_at": _iso(NOW),
        "account_choice": {
            "agent": "claude",
            "default": "a",
            "chosen": "a",
            "source": "pace",
            "reason": "largest_deficit",
            "budget_generated_at": _iso(NOW),
            "candidates": {
                "a": {
                    "pools": {"claude:a": _pool_row("claude", "a", used=78.0, burn=1.4, reset_hours=20.0)},
                    "excluded": None,
                    "starts_at": None,
                    "verdict": "too_fast",
                    "deficit_pct_per_hour": -0.3,
                },
                "b": {
                    "pools": {"claude:b": _pool_row("claude", "b", used=65.0, burn=0.3, reset_hours=36.0)},
                    "excluded": None,
                    "starts_at": None,
                    "verdict": "too_slow",
                    "deficit_pct_per_hour": 0.67,
                },
            },
        },
    }
    _write_jsonl(choices, [row])

    report = replay.evaluate(choices, rule="recorded")
    assert report["accounts"]["unpinned_total"] == 1
    assert report["accounts"]["unpinned_too_fast_while_sibling_has_room"] == 1
    assert report["accounts"]["unpinned_too_fast_by_agent"] == {"claude": 1}

    # Custom account chooser that relieves too_fast drops the count to 0 and records a flip.
    loaded, _, _, _ = replay.load_choices(choices)
    relieved = replay.replay_accounts(
        loaded,
        rule="live",
        account_chooser=lambda _ag, _d, _b, _r, _n, _rev: {"chosen": "b", "source": "pace", "reason": "sibling_too_fast"},
    )
    assert relieved["unpinned_too_fast_while_sibling_has_room"] == 0
    assert relieved["flips_count"] == 1
    assert relieved["flips"][0]["from_pool"] == "claude:a"
    assert relieved["flips"][0]["to_pool"] == "claude:b"


def test_measure_allowances_separates_completed_expiry_early_runout_and_mid_window_reset(tmp_path: Path) -> None:
    """Defect class (#3584): mid-window meter drop with unchanged future reset is misreported as 90%+ expired allowance."""
    usage = tmp_path / "usage.jsonl"
    reset_a = _iso(datetime(2026, 12, 26, 22, 0, tzinfo=UTC))
    reset_a_next = _iso(datetime(2027, 1, 2, 22, 0, tzinfo=UTC))
    reset_b = _iso(datetime(2026, 12, 31, 14, 0, tzinfo=UTC))
    _write_jsonl(usage, [
        # Pool a hits 99.5% 6 hours before reset, then rolls over to next week.
        ["2026-12-26T16:00:00Z", "agy:gemini", 99.5, reset_a],
        ["2026-12-26T22:30:00Z", "agy:gemini", 4.0, reset_a_next],
        # Pool b drops from 10% to 1% while reset stays 5 days away (mid-window refill, NOT 90% expired).
        ["2026-12-25T10:00:00Z", "agy:gemini:b", 10.0, reset_b],
        ["2026-12-25T14:00:00Z", "agy:gemini:b", 1.0, reset_b],
        ["2026-12-26T14:00:00Z", "agy:gemini:b", 30.0, reset_b],
    ])

    usage_rows = replay.load_usage_history(usage)
    result = replay.measure_allowances([], usage_rows)
    a_wins = result["accounts"]["agy:gemini"]
    assert len(a_wins) == 2
    assert a_wins[0]["status"] == "completed"
    assert a_wins[0]["expired_pct"] == 0.0
    assert a_wins[0]["ran_out_early_hours"] == 6.0

    b_wins = result["accounts"]["agy:gemini:b"]
    assert len(b_wins) == 2
    assert b_wins[0]["status"] == "mid_window_reset"
    assert b_wins[0]["expired_pct"] is None
    assert b_wins[1]["status"] == "open"


def test_replay_servers_counts_wait_minutes_when_other_server_had_room_and_separates_main_only(tmp_path: Path) -> None:
    """Defect class (#3584): server replay fails to distinguish avoidable main waits from main-only repo holds."""
    log = tmp_path / "start-queue.log"
    log.write_text(
        "\n".join([
            # Placeable task waited 4 min on main disk while second server had room.
            "27 09:00 task-placeable 3 HOLD: - | it reads records that only the main server has: main disk at 90.5% family: gpt load per CPU / free GB: main 0.80/18, second 1.10/14",
            "27 09:04 task-placeable 0 admitted",
            # Main-only repo waited 3 min on main load while second server had room.
            "27 09:10 task-infra 3 HOLD: - | the infrastructure repository exists only on the main server: main load 2.10 per CPU exceeds 1.5 family: gpt load per CPU / free GB: main 2.10/14, second 0.90/16",
            "27 09:13 task-infra 0 admitted",
        ]) + "\n",
        encoding="utf-8",
    )
    events = replay.load_start_queue_log(log, reference=NOW)
    rec = replay.replay_servers([], events, rule="recorded")
    assert rec["waited_while_other_server_had_room_minutes"] == 7.0
    assert rec["avoidable_wait_minutes"] == 4.0
    assert rec["main_only_repo_wait_minutes"] == 3.0

    live = replay.replay_servers([], events, rule="live")
    # Live placement routes the placeable task to host-peer, leaving only the main-only repo wait.
    assert live["avoidable_wait_minutes"] == 0.0
    assert live["main_only_repo_wait_minutes"] == 3.0


def test_replay_models_overrides_and_cli_json_output(tmp_path: Path, capsys) -> None:
    """Defect class (#3584): model/job mismatch breakdown, override counts, or CLI JSON serialization breaks."""
    choices = tmp_path / "choices.jsonl"
    _write_jsonl(choices, [
        {
            "task_id": "t-1",
            "status": "done",
            "agent": "codex",
            "model": "gpt-6.2-sol",
            "mode": "read-only",
            "started_at": _iso(NOW),
            "pace_override": "manual-override",
            "account_choice": {"agent": "codex", "chosen": "sub", "source": "explicit", "reason": "route.py: test"},
            "placement": {"server": "main", "reason": "--server", "scores": {}, "refused": {}, "overridden": "load_above_aim"},
            "job_shadow": {
                "job_kind": "advice",
                "actual_model": "gpt-6.2-sol",
                "actual_pool": "codex:a",
                "model": "claude-opus-5-6",
                "pool": "claude:a",
                "match": False,
                "reason": "furthest_behind_pace",
                "candidates": {
                    "claude-opus-5-6": {"pools": {"claude:a": {"excluded": None, "deficit_pct_per_hour": 0.5}}},
                },
            },
        },
        {
            "task_id": "t-2",
            "status": "done",
            "agent": "claude",
            "model": "claude-opus-5-6",
            "mode": "read-only",
            "started_at": _iso(NOW + timedelta(minutes=1)),
            "job_shadow": {
                "job_kind": "code_review",
                "actual_model": "claude-opus-5-6",
                "actual_pool": "claude:a",
                "model": None,
                "pool": None,
                "match": None,
                "reason": "reviewer_resolver",
            },
        },
    ])

    exit_code = replay.main(["--choices", str(choices), "--rule", "both", "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    rec = payload["recorded"]
    assert rec["models_and_jobs"]["reviewer_resolver"] == 1
    assert rec["models_and_jobs"]["judged"] == 1
    assert rec["models_and_jobs"]["match_false"] == 1
    assert rec["models_and_jobs"]["model_not_in_job_tiers"] == 1
    assert rec["overrides"]["any_override_tasks"] == 1
    assert rec["overrides"]["explicit_account_pins"] == 1
    assert rec["overrides"]["explicit_account_from_route_py"] == 1
    assert rec["overrides"]["explicit_server_pins"] == 1
    assert rec["overrides"]["pace_overrides"] == 1
    assert rec["overrides"]["force_admission_overrides"] == 1

    # Missing file exits 1 cleanly.
    assert replay.main(["--choices", str(tmp_path / "missing.jsonl")]) == 1
