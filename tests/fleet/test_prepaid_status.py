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


def test_failed_opencode_run_with_step_usage_counts_with_upper_bound_and_respects_live_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#4308 AC-06): a provider-failed OpenCode run with recorded step_usage and proven
    unmeasured_requests <= 1 marks the whole credit estimate incomplete instead of counting finished
    steps plus one worst-case unfinished request."""
    from lu_machinery.api.snapshot_collector import _SnapshotTaskIndex
    from lu_machinery.common.task_store_paths import CollectorTaskBatch

    now = datetime(2027, 1, 2, 6, 0, tzinfo=UTC)
    started = now - timedelta(minutes=10)
    env = _setup_bindings(tmp_path, now - timedelta(hours=2))
    tasks = tmp_path / "tasks"
    tasks.mkdir(parents=True)

    # OpenAI gpt-6.2-sol: 1 short step ($0.30) + 1 long step ($1.65) = $1.95 finished;
    # worst-case unfinished request: 1,050,000 * $5/M (long-context cache_write) + 128,000 * $15/M = $7.17.
    # Total upper bound = $9.12.
    sol_steps = [
        {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        {"input": 300_000, "output": 30_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    ]
    sol_usage = {"input": 400_000, "output": 40_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    _write_json(tasks / "sol-429.json", {
        "task_id": "sol-429", "run_nonce": "s1", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "openai-b", "model": "gpt-6.2-sol", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": sol_usage, "step_usage": [*sol_steps, {"unmeasured_requests": 1}],
    })
    # Rescued workspace-write provider failure (status promoted to done, flags kept) with recorded
    # unmeasured_requests=1 must also include the unfinished-request upper bound, never finished steps alone.
    _write_json(tasks / "sol-rescued.json", {
        "task_id": "sol-rescued", "run_nonce": "s2", "status": "done",
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "openai-a", "model": "gpt-6.2-sol", "mode": "workspace-write",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": sol_steps[0], "step_usage": [sol_steps[0], {"unmeasured_requests": 1}],
    })
    # Gemini gemini-4-neon: 1 finished step (100k input = $0.30, 10k output = $0.15 => $0.45);
    # worst-case unfinished request: 1,048,576 * $3/M + 65,536 * $15/M = $4.128768.
    # Total upper bound = $4.578768.
    gem_step = {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    _write_json(tasks / "gem-429.json", {
        "task_id": "gem-429", "run_nonce": "g1", "status": "failed",
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "gemini-a", "model": "gemini-4-neon-high", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": gem_step, "step_usage": [gem_step, {"unmeasured_requests": 1}],
    })
    ts = now.timestamp()
    for p in tasks.glob("*.json"):
        os.utime(p, (ts, ts))

    oai_row = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
    assert oai_row["balance_probe_state"] == "ok"
    assert oai_row["unpriced_runs"] == 0
    assert oai_row["usage_usd"] == pytest.approx(9.12)
    assert oai_row["estimated_remaining_usd"] == pytest.approx(490.88)

    # Projected Monitor records agree identically with raw disk records.
    index = _SnapshotTaskIndex(tasks)
    starts = {("opencode", "b"): date(2027, 1, 1), ("codex", "api"): date(2027, 1, 1)}
    with CollectorTaskBatch(index).use():
        mon_oai = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
        assert mon_oai["usage_usd"] == pytest.approx(9.12)
        mon_spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
        assert mon_spends[("opencode", "b")] == (pytest.approx(9.12), False)
        assert mon_spends[("codex", "api")] == (pytest.approx(7.47), False)

    codex_row = prepaid_status.codex_api_credit_estimate(tasks, now=now, environ=env)
    assert codex_row["balance_probe_state"] == "ok"
    assert codex_row["usage_usd"] == pytest.approx(7.47)
    assert codex_row["estimated_remaining_usd"] == pytest.approx(492.53)

    gem_row = prepaid_status.gemini_api_credit_estimate(tasks, now=now, account="a", environ=env)
    assert gem_row["balance_probe_state"] == "ok"
    assert gem_row["unpriced_runs"] == 0
    assert gem_row["usage_usd"] == pytest.approx(4.578768)
    assert gem_row["estimated_remaining_usd"] == pytest.approx(500.0 - 4.578768)

    # Monitor pace (api_credit_cycle_spends) counts the upper bound without marking spend_lower_bound.
    spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
    assert spends[("opencode", "b")] == (pytest.approx(9.12), False)
    assert spends[("codex", "api")] == (pytest.approx(7.47), False)

    # OpenAI gpt-6.2-sol with 3 unmeasured attempts (e.g. 2 pre-header resets + 400): charges 3 * $7.17 = $21.51
    # on top of finished steps ($0.30 + $21.51 = $21.81) — multiple requests can never pass as one.
    _write_json(tasks / "sol-multi-unmeasured.json", {
        "task_id": "sol-multi-unmeasured", "run_nonce": "s3", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "openai-b", "model": "gpt-6.2-sol", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": sol_steps[0], "step_usage": [sol_steps[0], {"unmeasured_requests": 3}],
    })
    ts_multi = now.timestamp()
    os.utime(tasks / "sol-multi-unmeasured.json", (ts_multi, ts_multi))
    multi_oai = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
    assert multi_oai["balance_probe_state"] == "ok"
    assert multi_oai["usage_usd"] == pytest.approx(9.12 + 21.81)
    assert multi_oai["estimated_remaining_usd"] == pytest.approx(500.0 - 9.12 - 21.81)
    (tasks / "sol-multi-unmeasured.json").unlink()

    # Live catalog limit override immediately updates the upper bound and invalidates scan caches.
    override_dir = _make_override_dir(tmp_path)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override_dir))
    catalog_override = override_dir / "model_catalog.yaml"
    catalog_override.write_text(
        "models:\n  gpt-6.2-sol:\n    opencode_api:\n      limit: {context: 200000, output: 50000}\n",
        encoding="utf-8",
    )
    catalog_override.chmod(0o644)
    # New limit (200k <= 272k threshold): standard tier only -> 200k * $2.50/M + 50k * $10/M = $0.50 + $0.50 = $1.00.
    # Total for sol-429: $1.95 + $1.00 = $2.95.
    updated_oai = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
    assert updated_oai["usage_usd"] == pytest.approx(2.95)
    updated_spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
    assert updated_spends[("opencode", "b")] == (pytest.approx(2.95), False)


def _legacy_429_stdout(
    steps: list[dict[str, object]],
    *,
    session_id: str = "ses_legacy",
    status_code: int = 429,
    error_name: str = "APIError",
) -> str:
    events: list[dict[str, object]] = []
    for step in steps:
        events.append({"type": "step_start", "sessionID": session_id, "part": {"type": "step-start"}})
        events.append({"type": "step_finish", "sessionID": session_id, "part": {"reason": "tool-calls", "tokens": step}})
    events.append({
        "type": "error",
        "sessionID": session_id,
        "error": {"name": error_name, "data": {"message": "Rate limit reached", "statusCode": status_code}},
    })
    return "\n".join(json.dumps(event) for event in events) + "\n"


def test_legacy_pre_cutoff_429_uses_stdout_audit_with_two_request_ceiling(tmp_path: Path) -> None:
    """Defect class (#4308 AC-06): settled pre-2027-01-02T12:00Z 429 runs lacking --print-logs
    stderr proof must unblock the credit with a 2-request ceiling when their retained stdout log
    proves equal started/finished steps and a terminal 429, while staying consistent across
    compressed logs, Monitor projections, and log mutations."""
    import gzip

    from lu_machinery.api.snapshot_collector import _SnapshotTaskIndex
    from lu_machinery.common.task_store_paths import CollectorTaskBatch

    now = datetime(2027, 1, 2, 6, 0, tzinfo=UTC)
    started = datetime(2027, 1, 2, 5, 0, tzinfo=UTC)
    finished = datetime(2027, 1, 2, 5, 13, tzinfo=UTC)
    env = _setup_bindings(tmp_path, datetime(2027, 1, 2, 0, 0, tzinfo=UTC))
    tasks = tmp_path / "tasks"
    logs = tasks / "logs"
    logs.mkdir(parents=True)

    # OpenAI gpt-6.2-sol: 2 finished steps ($1.95) + 2 * $7.17 worst-case unfinished requests = $16.29.
    sol_steps = [
        {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        {"input": 300_000, "output": 30_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    ]
    sol_usage = {"input": 400_000, "output": 40_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    sol_log = logs / "legacy-sol-429.stdout.log"
    sol_log.write_text(_legacy_429_stdout(sol_steps), encoding="utf-8")
    _write_json(tasks / "legacy-sol-429.json", {
        "task_id": "legacy-sol-429", "run_nonce": "ls1", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "openai-b", "model": "gpt-6.2-sol", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": finished.isoformat(),
        "log_paths": {"stdout": str(sol_log)},
        "usage": sol_usage, "step_usage": sol_steps,
    })

    # Gemini gemini-4-neon (compressed .gz stdout log): 1 finished step ($0.45) + 2 * $4.128768 = $8.707536.
    gem_step = {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    gem_gz = logs / "legacy-gem-429.stdout.log.gz"
    gem_gz.write_bytes(gzip.compress(_legacy_429_stdout([gem_step]).encode("utf-8")))
    _write_json(tasks / "legacy-gem-429.json", {
        "task_id": "legacy-gem-429", "run_nonce": "lg1", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "gemini-a", "model": "gemini-4-neon-high", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": finished.isoformat(),
        "usage": gem_step, "step_usage": [gem_step],
    })
    ts = finished.timestamp()
    for p in (*tasks.glob("*.json"), sol_log, gem_gz):
        os.utime(p, (ts, ts))

    oai_row = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
    assert oai_row["balance_probe_state"] == "ok"
    assert oai_row["unpriced_runs"] == 0
    assert oai_row["usage_usd"] == pytest.approx(16.29)
    assert oai_row["estimated_remaining_usd"] == pytest.approx(500.0 - 16.29)

    gem_row = prepaid_status.gemini_api_credit_estimate(tasks, now=now, account="a", environ=env)
    assert gem_row["balance_probe_state"] == "ok"
    assert gem_row["usage_usd"] == pytest.approx(8.707536)

    # Projected Monitor records (which omit log_paths) still resolve tasks/logs/<task_id>.stdout.log.
    index = _SnapshotTaskIndex(tasks)
    starts = {("opencode", "b"): date(2027, 1, 1)}
    with CollectorTaskBatch(index).use():
        mon_oai = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
        assert mon_oai["usage_usd"] == pytest.approx(16.29)
        mon_spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
        assert mon_spends[("opencode", "b")] == (pytest.approx(16.29), False)

    # Pre-cutoff record that already carries explicit unmeasured_requests=3 must charge 3 ceilings
    # ($1.95 + 3 * $7.17 = $23.46), never falling back to the 2-request legacy stdout exception.
    _write_json(tasks / "explicit-pre-cutoff.json", {
        "task_id": "explicit-pre-cutoff", "run_nonce": "epc1", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": "openai-b", "model": "gpt-6.2-sol", "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": finished.isoformat(),
        "log_paths": {"stdout": str(sol_log)},
        "usage": sol_usage, "step_usage": [*sol_steps, {"unmeasured_requests": 3}],
    })
    os.utime(tasks / "explicit-pre-cutoff.json", (ts, ts))
    explicit_oai = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
    assert explicit_oai["balance_probe_state"] == "ok"
    assert explicit_oai["usage_usd"] == pytest.approx(16.29 + 23.46)
    (tasks / "explicit-pre-cutoff.json").unlink()

    # Removing the stdout log without touching the .json file must immediately fail closed (no stale cache).
    sol_log.unlink()
    missing_oai = prepaid_status.openai_api_credit_estimate(tasks, now=now, account="b", environ=env)
    assert missing_oai["balance_probe_state"] == "incomplete_estimate"
    assert missing_oai["unpriced_runs"] == 1
    missing_spends = prepaid_status.api_credit_cycle_spends(tasks, starts, now=now)
    assert missing_spends[("opencode", "b")] == (0.0, True)


@pytest.mark.parametrize(("provider", "model", "estimate", "account"), [
    ("openai-b", "gpt-6.2-sol", prepaid_status.openai_api_credit_estimate, "b"),
    ("gemini-a", "gemini-4-neon-high", prepaid_status.gemini_api_credit_estimate, "a"),
])
@pytest.mark.parametrize("legacy_bad_case", [
    "at_cutoff",
    "after_cutoff",
    "missing_finished_at",
    "inverted_timestamps",
    "missing_log",
    "non_429_http_error",
    "network_error_not_429",
    "trailing_event_after_429",
    "two_error_events",
    "unmatched_step_start",
    "all_zero_unknown_step_in_log",
    "truncated_json_line",
    "mixed_sessions",
    "mismatched_usage",
])
def test_legacy_429_exception_refuses_post_cutoff_and_invalid_stdout_logs(
    tmp_path: Path, provider: str, model: str, estimate, account: str, legacy_bad_case: str,
) -> None:
    """Defect class (#4308 AC-06): the pre-repair stdout-only exception must strictly end at
    2027-01-02T12:00Z and refuse missing/corrupt logs, non-429 errors, unequal step counts, or
    post-repair records with unmeasured_requests > 1."""
    now = datetime(2027, 1, 2, 14, 0, tzinfo=UTC)
    started = datetime(2027, 1, 2, 5, 0, tzinfo=UTC)
    finished = datetime(2027, 1, 2, 5, 13, tzinfo=UTC)
    env = _setup_bindings(tmp_path, datetime(2027, 1, 2, 0, 0, tzinfo=UTC))
    tasks = tmp_path / "tasks"
    logs = tasks / "logs"
    logs.mkdir(parents=True)

    step = {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    zero = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    log_path = logs / "legacy-bad.stdout.log"
    log_text = _legacy_429_stdout([step])
    record: dict[str, object] = {
        "task_id": "legacy-bad", "run_nonce": "lb1", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": provider, "model": model, "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": finished.isoformat(),
        "log_paths": {"stdout": str(log_path)},
        "usage": step, "step_usage": [step],
    }

    if legacy_bad_case == "at_cutoff":
        record["finished_at"] = "2027-01-02T12:00:00Z"
    elif legacy_bad_case == "after_cutoff":
        record["finished_at"] = "2027-01-02T12:00:01Z"
    elif legacy_bad_case == "missing_finished_at":
        record.pop("finished_at")
    elif legacy_bad_case == "inverted_timestamps":
        record["started_at"] = "2027-01-02T05:20:00Z"
    elif legacy_bad_case == "missing_log":
        log_text = ""
    elif legacy_bad_case == "non_429_http_error":
        log_text = _legacy_429_stdout([step], status_code=500)
    elif legacy_bad_case == "network_error_not_429":
        log_text = _legacy_429_stdout([step], error_name="UnknownError", status_code=429)
    elif legacy_bad_case == "trailing_event_after_429":
        log_text = _legacy_429_stdout([step]) + json.dumps({"type": "text", "sessionID": "ses_legacy", "part": {"text": "late"}}) + "\n"
    elif legacy_bad_case == "two_error_events":
        err_429 = {"type": "error", "sessionID": "ses_legacy", "error": {"name": "APIError", "data": {"statusCode": 429}}}
        log_text = _legacy_429_stdout([step]) + json.dumps(err_429) + "\n"
    elif legacy_bad_case == "unmatched_step_start":
        log_text = "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "ses_legacy", "part": {"type": "step-start"}},
            {"type": "step_finish", "sessionID": "ses_legacy", "part": {"reason": "tool-calls", "tokens": step}},
            {"type": "step_start", "sessionID": "ses_legacy", "part": {"type": "step-start"}},
            {"type": "error", "sessionID": "ses_legacy", "error": {"name": "APIError", "data": {"statusCode": 429}}},
        )) + "\n"
    elif legacy_bad_case == "all_zero_unknown_step_in_log":
        log_text = "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "ses_legacy", "part": {"type": "step-start"}},
            {"type": "step_finish", "sessionID": "ses_legacy", "part": {"reason": "tool-calls", "tokens": step}},
            {"type": "step_start", "sessionID": "ses_legacy", "part": {"type": "step-start"}},
            {"type": "step_finish", "sessionID": "ses_legacy", "part": {"reason": "unknown", "tokens": zero}},
            {"type": "error", "sessionID": "ses_legacy", "error": {"name": "APIError", "data": {"statusCode": 429}}},
        )) + "\n"
    elif legacy_bad_case == "truncated_json_line":
        log_text = '{"type":"step_start"\n' + _legacy_429_stdout([step])
    elif legacy_bad_case == "mixed_sessions":
        log_text = "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "ses_a", "part": {"type": "step-start"}},
            {"type": "step_finish", "sessionID": "ses_a", "part": {"reason": "tool-calls", "tokens": step}},
            {"type": "error", "sessionID": "ses_b", "error": {"name": "APIError", "data": {"statusCode": 429}}},
        )) + "\n"
    elif legacy_bad_case == "mismatched_usage":
        other = {"input": 200_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        log_text = _legacy_429_stdout([other])

    if legacy_bad_case != "missing_log":
        log_path.write_text(log_text, encoding="utf-8")
        os.utime(log_path, (finished.timestamp(), finished.timestamp()))
    path = _write_json(tasks / "legacy-bad.json", record)
    os.utime(path, (now.timestamp(), now.timestamp()))

    row = estimate(tasks, now=now, account=account, environ=env)
    assert row["balance_probe_state"] == "incomplete_estimate"
    assert row["unpriced_runs"] == 1
    assert row["estimated_remaining_usd"] is None
    assert row["usage_usd"] is None


@pytest.mark.parametrize(("provider", "model", "estimate", "account"), [
    ("openai-b", "gpt-6.2-sol", prepaid_status.openai_api_credit_estimate, "b"),
    ("gemini-a", "gemini-4-neon-high", prepaid_status.gemini_api_credit_estimate, "a"),
])
@pytest.mark.parametrize("bad_case", [
    "missing_steps",
    "empty_steps",
    "only_unmeasured_marker",
    "duplicate_unmeasured_marker",
    "bool_unmeasured_marker",
    "missing_unmeasured_marker",
    "all_zero_step",
    "unpriceable_step",
    "bool_token",
    "oom_killed",
    "not_provider_failure",
    "missing_terminal_status",
    "crashed",
    "timeout",
    "cancelled",
    "rate_limited",
    "no_deliverable",
    "model_without_catalog_limit",
])
def test_failed_opencode_run_without_valid_steps_or_killed_keeps_refusing(
    tmp_path: Path, provider: str, model: str, estimate, account: str, bad_case: str,
) -> None:
    """Defect class (#4308 AC-02/AC-06, review F1): a failed run without recorded steps, without a
    proven unmeasured_requests count (including legacy records), with >1 unmeasured request, with
    unpriceable or all-zero steps, killed mid-stream, or without catalog limits must stay incomplete."""
    now = datetime(2027, 1, 2, 6, 0, tzinfo=UTC)
    started = now - timedelta(minutes=10)
    env = _setup_bindings(tmp_path, now - timedelta(hours=2))
    tasks = tmp_path / "tasks"
    tasks.mkdir(parents=True)

    step = {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    record: dict[str, object] = {
        "task_id": "bad-fail", "run_nonce": "b1", "status": "failed", "returncode": 1,
        "provider_terminal_failure": True, "provider_terminal_status": "failed",
        "agent": "opencode", "provider": provider, "model": model, "mode": "read-only",
        "started_at": started.isoformat(), "finished_at": now.isoformat(),
        "usage": step, "step_usage": [step, {"unmeasured_requests": 1}],
    }
    if bad_case == "missing_steps":
        record.pop("step_usage")
    elif bad_case == "empty_steps":
        record["step_usage"] = []
    elif bad_case == "only_unmeasured_marker":
        record["step_usage"] = [{"unmeasured_requests": 1}]
    elif bad_case == "duplicate_unmeasured_marker":
        record["step_usage"] = [step, {"unmeasured_requests": 1}, {"unmeasured_requests": 0}]
    elif bad_case == "bool_unmeasured_marker":
        record["step_usage"] = [step, {"unmeasured_requests": True}]
    elif bad_case == "missing_unmeasured_marker":
        # Strict proof everywhere: a record lacking unmeasured_requests (e.g. settled without --print-logs) refuses.
        record["step_usage"] = [step]
    elif bad_case == "all_zero_step":
        record["step_usage"] = [step, {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                                {"unmeasured_requests": 1}]
    elif bad_case == "unpriceable_step":
        record["step_usage"] = [step, {"input": -1, "output": 10}, {"unmeasured_requests": 1}]
    elif bad_case == "bool_token":
        record["step_usage"] = [{"input": True, "output": 10, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                                {"unmeasured_requests": 1}]
    elif bad_case == "oom_killed":
        record["kill_reason"] = "worker_memory_cap_oom"
    elif bad_case == "not_provider_failure":
        record["provider_terminal_failure"] = False
    elif bad_case == "missing_terminal_status":
        record.pop("provider_terminal_status")
    elif bad_case in ("crashed", "timeout", "cancelled", "rate_limited", "no_deliverable"):
        record["status"] = bad_case
    elif bad_case == "model_without_catalog_limit":
        # Priced in model_prices.yaml (with cache_write for OpenAI), but has no opencode_api.limit in model_catalog.yaml.
        record["model"] = "gpt-6.3-astra"

    path = _write_json(tasks / "bad-fail.json", record)
    ts = now.timestamp()
    os.utime(path, (ts, ts))

    row = estimate(tasks, now=now, account=account, environ=env)
    assert row["balance_probe_state"] == "incomplete_estimate"
    assert row["unpriced_runs"] == 1
    assert row["estimated_remaining_usd"] is None
    assert row["usage_usd"] is None

