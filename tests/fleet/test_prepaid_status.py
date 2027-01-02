"""Tests for live model_prices.yaml pricing, overrides, and unknown-model handling in prepaid_status."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from lu_machinery.config_layer.loader import CONFIG_DIR_ENV, ConfigOverrideError, ConfigTrustError
from lu_machinery.fleet import prepaid_status


def _write_json(path: Path, data: object, *, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    return path


def _make_override_dir(tmp_path: Path, name: str = "cfg") -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o755)
    return directory


def _write_override(directory: Path, content: str) -> Path:
    path = directory / "model_prices.yaml"
    path.write_text(content, encoding="utf-8")
    path.chmod(0o644)
    return path


def _setup_bindings(tmp_path: Path, observed_at: datetime) -> dict[str, str]:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    codex_bindings = _write_json(
        tmp_path / "codex_accounts.json",
        {"schema_version": 1, "accounts": {"api": {"codex_home": str(codex_home), "budget_usd": 500}}},
        mode=0o600,
    )
    key_file = tmp_path / "provider.key"
    key_file.write_text("fixture-key\n", encoding="ascii")
    key_file.chmod(0o600)
    valid_until = (observed_at + timedelta(days=10)).date().isoformat()
    obs_str = observed_at.isoformat().replace("+00:00", "Z")
    gemini_bindings = _write_json(
        tmp_path / "gemini_accounts.json",
        {"schema_version": 1, "accounts": {"a": {"key_file": str(key_file), "budget_usd": 500,
                                                 "observed_at": obs_str, "valid_until": valid_until}}},
        mode=0o600,
    )
    openai_bindings = _write_json(
        tmp_path / "openai_accounts.json",
        {"schema_version": 1, "accounts": {"b": {"key_file": str(key_file), "budget_usd": 500,
                                                 "observed_at": obs_str, "valid_until": valid_until}}},
        mode=0o600,
    )
    return {
        "LU_CODEX_ACCOUNTS_FILE": str(codex_bindings),
        "LU_CODEX_API_CREDIT_GRANTED_ON": observed_at.date().isoformat(),
        "LU_GEMINI_API_ACCOUNTS_FILE": str(gemini_bindings),
        "LU_OPENAI_API_ACCOUNTS_FILE": str(openai_bindings),
    }


def test_price_override_changes_all_prepaid_meters_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hardcoded price tables or uninvalidated scan caches keep old costs after a
    runtime model_prices.yaml override changes prices."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    started = now - timedelta(hours=1)
    env = _setup_bindings(tmp_path, now - timedelta(hours=2))
    tasks = tmp_path / "tasks"
    tasks.mkdir()

    # Invented model across Codex API, OpenCode OpenAI API (with long context), Gemini API, and Claude API.
    _write_json(tasks / "codex-run.json", {
        "task_id": "codex-run", "run_nonce": "r1", "status": "done",
        "agent": "codex", "codex_account": "api", "model": "vendor-model-1",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 100_000},
    })
    _write_json(tasks / "openai-run.json", {
        "task_id": "openai-run", "run_nonce": "r2", "status": "done",
        "agent": "opencode", "provider": "openai-b", "model": "vendor-model-1",
        "provider_terminal_failure": False,
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        "step_usage": [{"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}],
    })
    _write_json(tasks / "gemini-run.json", {
        "task_id": "gemini-run", "run_nonce": "r3", "status": "done",
        "agent": "opencode", "provider": "gemini-a", "model": "vendor-model-1",
        "provider_terminal_failure": False,
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input": 1_000_000, "output": 100_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    })
    _write_json(tasks / "claude-run.json", {
        "task_id": "claude-run", "run_nonce": "r4", "status": "done",
        "agent": "claude", "claude_account": "kk", "model": "vendor-model-1", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
    })
    ts = now.timestamp()
    for p in tasks.glob("*.json"):
        os.utime(p, (ts, ts))

    _write_override(
        override_dir,
        """
models:
  vendor-model-1:
    date: "2026-12-25"
    source: "https://example.invalid/pricing"
    input: 10
    cached_input: 1
    cache_write: 12
    cache_write_5m: 12
    cache_write_1h: 20
    output: 50
    long_context:
      threshold_input_tokens: 50000
      input: 20
      cached_input: 2
      cache_write: 24
      output: 100
""".lstrip(),
    )

    starts = {("codex", "api"): date(2026, 12, 20), ("opencode", "b"): date(2026, 12, 20), ("claude", "kk"): date(2026, 12, 20)}
    # Codex: 1M * $10 + 0.1M * $50 = $15.0
    assert prepaid_status.codex_api_credit_estimate(tasks, now=now, environ=env)["usage_usd"] == 15.0
    # OpenAI (step 100k > 50k threshold): 0.1M * $20 + 0.01M * $100 = $3.0
    assert prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)["usage_usd"] == 3.0
    # Gemini: 1M * $10 + 0.1M * $50 = $15.0
    assert prepaid_status.gemini_api_credit_estimate(tasks, now=now, account="a", environ=env)["usage_usd"] == 15.0
    # Cycle spends (Codex + OpenAI b + Claude kk)
    first_spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
    assert first_spends == {("codex", "api"): (15.0, False), ("opencode", "b"): (3.0, False), ("claude", "kk"): (15.0, False)}

    # Double the made-up prices in-place in the same process without touching task files.
    _write_override(
        override_dir,
        """
models:
  vendor-model-1:
    date: "2026-12-25"
    source: "https://example.invalid/pricing-v2"
    input: 20
    cached_input: 2
    cache_write: 24
    cache_write_5m: 24
    cache_write_1h: 40
    output: 100
    long_context:
      threshold_input_tokens: 50000
      input: 40
      cached_input: 4
      cache_write: 48
      output: 200
""".lstrip(),
    )

    assert prepaid_status.codex_api_credit_estimate(tasks, now=now, environ=env)["usage_usd"] == 30.0
    assert prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)["usage_usd"] == 6.0
    assert prepaid_status.gemini_api_credit_estimate(tasks, now=now, account="a", environ=env)["usage_usd"] == 30.0
    second_spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
    assert second_spends == {("codex", "api"): (30.0, False), ("opencode", "b"): (6.0, False), ("claude", "kk"): (30.0, False)}


def test_unknown_model_is_never_priced_as_zero_in_prepaid_meters(tmp_path: Path) -> None:
    """Defect class: an unlisted model falls back to zero cost instead of marking the estimate unknown."""
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    started = now - timedelta(hours=1)
    env = _setup_bindings(tmp_path, now - timedelta(hours=2))
    tasks = tmp_path / "tasks"
    tasks.mkdir()

    unknown_model = "unlisted-vendor-model-99"
    _write_json(tasks / "codex-unknown.json", {
        "task_id": "codex-unknown", "run_nonce": "u1", "status": "done",
        "agent": "codex", "codex_account": "api", "model": unknown_model,
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input_tokens": 100_000, "cached_input_tokens": 0, "output_tokens": 10_000},
    })
    _write_json(tasks / "openai-unknown.json", {
        "task_id": "openai-unknown", "run_nonce": "u2", "status": "done",
        "agent": "opencode", "provider": "openai-b", "model": unknown_model,
        "provider_terminal_failure": False,
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    })
    _write_json(tasks / "gemini-unknown.json", {
        "task_id": "gemini-unknown", "run_nonce": "u3", "status": "done",
        "agent": "opencode", "provider": "gemini-a", "model": unknown_model,
        "provider_terminal_failure": False,
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    })
    _write_json(tasks / "claude-unknown.json", {
        "task_id": "claude-unknown", "run_nonce": "u4", "status": "done",
        "agent": "claude", "claude_account": "kk", "model": unknown_model, "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": {"input_tokens": 100_000, "output_tokens": 10_000},
    })
    ts = now.timestamp()
    for p in tasks.glob("*.json"):
        os.utime(p, (ts, ts))

    for row in (
        prepaid_status.codex_api_credit_estimate(tasks, now=now, environ=env),
        prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env),
        prepaid_status.gemini_api_credit_estimate(tasks, now=now, account="a", environ=env),
    ):
        assert row["status"] == "unknown"
        assert row["balance_probe_state"] == "incomplete_estimate"
        assert row["usage_usd"] is None
        assert row["estimated_remaining_usd"] is None
        assert row["unpriced_runs"] == 1

    starts = {("claude", "kk"): date(2026, 12, 20), ("codex", "api"): date(2026, 12, 20), ("opencode", "b"): date(2026, 12, 20)}
    spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
    for route in starts:
        assert spends[route][1] is True  # lower_bound=True because the unlisted run could not be priced


def test_api_lane_status_raises_on_missing_budget_keys_without_literal_fallback() -> None:
    """Defect class: missing near_cap_usd or warm_usd falls back to hardcoded literals instead of raising."""
    account = {
        "probe_state": "ok",
        "freshness": "fresh",
        "age_s": 1,
        "currency": "USD",
        "total_balance": 12.0,
        "is_available": True,
    }
    with pytest.raises(KeyError, match=r"agent_budgets\.yaml.*deepseek"):
        prepaid_status.api_lane_status_from_account("deepseek", account, budgets={})
    with pytest.raises(KeyError, match=r"agent_budgets\.yaml.*deepseek\.warm_usd"):
        prepaid_status.api_lane_status_from_account("deepseek", account, budgets={"deepseek": {"near_cap_usd": 5}})
    assert prepaid_status.api_lane_status_from_account(
        "deepseek", account, budgets={"deepseek": {"near_cap_usd": 5, "warm_usd": 15}}
    ) == "warm"


def test_damaged_or_untrusted_price_override_refuses_cold_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a corrupt or world-writable model_prices.yaml override silently falls back instead of failing."""
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    bad = _write_override(override_dir, "models: {'gpt-6.2-sol': {input: -5}}\n")
    with pytest.raises(ConfigOverrideError, match=r"models\.gpt-6\.2-sol\.input"):
        prepaid_status.load_model_prices()
    bad.write_text("models: {'gpt-6.2-sol': {input: 3}}\n", encoding="utf-8")
    assert prepaid_status.load_model_prices().lookup("gpt-6.2-sol").input == Decimal("3")  # type: ignore[union-attr]
    bad.chmod(0o666)
    with pytest.raises(ConfigTrustError):
        prepaid_status.load_model_prices()


def test_live_reserves_reduce_available_credit_without_inflating_settled_pace(tmp_path, monkeypatch):
    """A live hold is neither unknown nor spend. Repricing and settlement replace it exactly once."""
    now = datetime.now(UTC)
    env = _setup_bindings(tmp_path, now - timedelta(hours=2))
    tasks = tmp_path / "tasks"
    started = (now - timedelta(minutes=1)).isoformat()
    base = dict(schema_version=2, agent="opencode", provider="openai-b", started_at=started, model="gpt-6.2-sol")
    reader = dict(base, task_id="reader", mode="read-only", status="spawning")
    _write_json(tasks / "reader.json", reader)
    _write_json(tasks / "writer.json", dict(base, task_id="writer", mode="workspace-write", status="running"))

    def estimate():
        return prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)

    route = ("opencode", "b")
    starts = {route: now.date() - timedelta(days=1)}
    row = estimate()
    assert (row["estimated_remaining_usd"], row["usage_usd"], row["usage_daily_usd"]) == (462, 0, 0)
    assert prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)[route] == (0, False)
    overrides = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(overrides))
    _write_override(overrides, "credit_estimates: {reserve_usd: {read-only: 9, workspace-write: 32}}")
    assert estimate()["estimated_remaining_usd"] == 459
    _write_json(tasks / "reader.json", dict(reader, status="done", provider_terminal_failure=False,
                                           usage={"input": 0, "output": 100_000}))
    row = estimate()
    assert (row["estimated_remaining_usd"], row["usage_usd"]) == (467, 1)
    assert prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)[route] == (1, False)
    (tasks / "writer.json").write_text("{", encoding="utf-8")
    assert estimate()["estimated_remaining_usd"] is None
    _write_json(tasks / "writer.json", dict(base, task_id="writer", mode="workspace-write", status=[]))
    assert estimate()["estimated_remaining_usd"] is None


@pytest.mark.parametrize("monitor", [False, True])
@pytest.mark.parametrize(("provider", "estimate", "account"), [
    ("openai-b", prepaid_status.openai_api_credit_estimate, "b"),
    ("gemini-a", prepaid_status.gemini_api_credit_estimate, "a"),
])
def test_healed_orphan_hold_releases_credit_only_without_launch_evidence(tmp_path, provider, estimate, account, monitor):
    """A dispatcher crash before worker creation must not block the account after same-id archival."""
    from contextlib import nullcontext

    from lu_machinery.api.snapshot_collector import _SnapshotTaskIndex
    from lu_machinery.common.task_store_paths import CollectorTaskBatch
    from lu_machinery.orchestration.dispatch_admission import ORPHANED_HOLD_REASON

    now = datetime.now(UTC)
    env = _setup_bindings(tmp_path, now - timedelta(hours=2))
    tasks = tmp_path / "tasks"
    healed = dict(schema_version=2, task_id="job", run_nonce="original", agent="opencode", provider=provider,
                  status="crashed", pid=None, started_at=(now - timedelta(minutes=1)).isoformat(),
                  finished_at=now.isoformat(), returncode_reason=ORPHANED_HOLD_REASON)
    path = _write_json(tasks / "job.20260101T000000Z.archived.json", healed)
    index = _SnapshotTaskIndex(tasks)
    with CollectorTaskBatch(index).use() if monitor else nullcontext():
        assert estimate(tasks, now=now, account=account, environ=env)["estimated_remaining_usd"] == 500
        if provider == "openai-b":
            route = ("opencode", "b")
            starts = {route: now.date() - timedelta(days=1)}
            assert prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)[route] == (0, False)
    _write_json(path, dict(healed, provider_started_at=healed["started_at"]))
    with CollectorTaskBatch(index).use() if monitor else nullcontext():
        assert estimate(tasks, now=now, account=account, environ=env)["estimated_remaining_usd"] is None
