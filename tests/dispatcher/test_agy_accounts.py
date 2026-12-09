"""Two AGY (Gemini) accounts: per-account choice, per-account pool keys, and the one-account no-change rule.

Defect classes these tests fail on: an account-b run that silently uses account a's login or meter
(cross-account attribution), a single-account fleet whose records, pools or argv change (AC-03), and a
binding that is accepted although it is shared, public, linked or missing its login (fail-open binding).
"""

import dataclasses
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime import agy_accounts, model_pause
from lu_machinery.agent_runtime import usage as usage_mod
from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused
from lu_machinery.api import runtime_router, state_router, subscription_usage, subscriptions
from lu_machinery.dispatcher import admission, agy_sandbox, cli, pool_selector, store, worker, write_boundary
from lu_machinery.dispatcher.environment import child_env
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.orchestration import dispatch_admission
from tests.helpers.product_tree import configured_roots  # noqa: F401

GEMINI = "gemini-4-neon-high"
_AUTH = agy_accounts.AMBIENT_AUTH_ENV


@pytest.fixture
def one_account(monkeypatch):
    """No binding file: the fleet has exactly one AGY account."""
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    for name in _AUTH:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def account_b(tmp_path, monkeypatch):
    """A bound account-b home holding a private login (fixture bytes, never a real credential)."""
    home = tmp_path / "agy-b"
    login_dir = home / ".gemini" / "antigravity-cli"
    login_dir.mkdir(parents=True)
    home.chmod(0o700)
    login = login_dir / "antigravity-oauth-token"
    login.write_bytes(b"fixture-login-b")
    login.chmod(0o600)
    binding = tmp_path / "agy_accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(home)}}}))
    binding.chmod(0o600)
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", str(binding))
    monkeypatch.setenv("HOME", str(tmp_path / "home-a"))
    (tmp_path / "home-a").mkdir()
    for name in _AUTH:
        monkeypatch.delenv(name, raising=False)
    return home


def _spec(tmp_path, **changes):
    spec = TaskSpec("agy-account", "agy", GEMINI, "high", "read-only", tmp_path,
                    tmp_path / "prompt", tmp_path / "result")
    return dataclasses.replace(spec, **changes)


def _login_a(tmp_path, monkeypatch):
    """Account a's login in a fixture HOME (fixture bytes), so the launcher has a login of a's to pass or omit."""
    home = tmp_path / "home-a"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGY_APP_DATA_DIR", raising=False)
    login = home.joinpath(*agy_accounts.LOGIN_PARTS)
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_bytes(b"fixture-login-a")
    return login


def _write_argv(tmp_path, spec):
    """The write boundary's launcher argv for an AGY workspace-write run (nothing is started)."""
    invocation = SimpleNamespace(argv=["sh"], env={"PATH": os.defpath, "HOME": os.environ.get("HOME", "")},
                                 final_file=None)
    return write_boundary.launcher(spec, invocation, tmp_path / "task.json")


def test_one_account_fleet_is_unchanged(one_account, tmp_path, monkeypatch, configured_roots):  # noqa: F811
    """AC-03: without agy_accounts.json no label is recorded and no pool, route, probe or argv changes."""
    assert not agy_accounts.agy_accounts_configured()
    assert admission.agy_account("agy", None, mode="read-only", model=GEMINI) == {}
    assert admission.agy_account("agy", None, mode="workspace-write", model=GEMINI) == {}
    args = cli.build_parser().parse_args(["dispatch", "--agent", "agy", "--model", GEMINI])
    assert args.agy_account is None
    assert cli.choose_account(args, "agy") is None
    spec = _spec(tmp_path)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    spec.prompt_file.write_text("fixture prompt")
    record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "agy/one", "a" * 40,
                              {"research_owned_path": []})
    assert "agy_account" not in record
    assert worker._spec(record, {}).agy_account is None
    assert "--agy-account" not in agy_sandbox.launcher(spec, ["agy"])
    login_a = _login_a(tmp_path, monkeypatch)
    write = _write_argv(tmp_path, dataclasses.replace(spec, mode="workspace-write"))
    assert "--agy-account" not in write and write.count("--credential") == 1
    assert write[write.index("--credential") + 1] == str(login_a)
    assert agy_accounts.bound_login_files() == []
    assert "AGY_APP_DATA_DIR" not in child_env(spec) and agy_accounts.ACCOUNTS_FILE_ENV not in child_env(spec)
    assert dispatch_admission.subscription_meter("agy", model=GEMINI) == "agy:gemini"
    assert dispatch_admission.subscription_meter("agy", model="claude-opus-5-5-high") == "agy:claude_gpt"
    assert state_router._in_flight_pool_key("agy", {"model": GEMINI}, None) == "agy:gemini"
    assert "AGY b Gemini" not in subscriptions.active_pool_ids()
    assert subscriptions.active_pool_ids() == {
        account: pool for account, pool in subscriptions.POOL_IDS.items() if pool != "agy:gemini:b"}
    assert runtime_router.routing_pools() == runtime_router.ROUTING_POOLS
    assert subscription_usage.subscription_refresh_keys() == subscription_usage.SUBSCRIPTION_REFRESH_KEYS
    assert state_router._agy_account_rows(current_time=datetime.now(UTC), usage_dir=None, is_stale=False,
                                          in_flight={}, fresh_probe=None) is None
    # The pace file's AGY routes apply only to a two-account fleet: account a keeps its meter reset.
    statuses = subscriptions.pool_statuses({"providers": []}, plans={}, config=subscriptions.read_pace_config())
    assert set(statuses) == set(subscriptions.active_pool_ids().values())
    assert statuses["agy:gemini"]["route"] is None and statuses["agy:gemini"]["target_model"] is None


def test_account_b_is_chosen_recorded_and_launched_on_its_own_login(account_b, tmp_path, monkeypatch,
                                                                       configured_roots):  # noqa: F811
    """AC-01: a dispatch names either account; the record and the sandbox use that account's login."""
    assert agy_accounts.configured_agy_accounts() == ("a", "b")
    assert admission.agy_account("agy", "b", mode="read-only", model=GEMINI) == {"agy_account": "b"}
    assert admission.agy_account("agy", "b", mode="workspace-write", model=GEMINI) == {"agy_account": "b"}
    # With two accounts every AGY dispatch records its label, a included.
    assert admission.agy_account("agy", None, mode="workspace-write", model=GEMINI) == {"agy_account": "a"}
    args = cli.build_parser().parse_args(["dispatch", "--agent", "agy", "--model", GEMINI, "--agy-account", "b"])
    assert args.agy_account == "b"
    choice = cli.choose_account(args, "agy")
    assert choice["chosen"] == "b" and choice["source"] == "explicit"
    spec = _spec(tmp_path, agy_account="b")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    spec.prompt_file.write_text("fixture prompt")
    record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "agy/b", "a" * 40,
                              {"research_owned_path": []})
    assert record["agy_account"] == "b"
    assert worker._spec(record, {}).agy_account == "b"
    argv = agy_sandbox.launcher(spec, ["agy"])
    assert argv[argv.index("--agy-account") + 1] == "b"
    assert child_env(spec)[agy_accounts.ACCOUNTS_FILE_ENV] == os.environ["LU_AGY_ACCOUNTS_FILE"]
    assert agy_accounts.read_agy_account_login("b") == b"fixture-login-b"
    env = agy_accounts.agy_account_env("b", {**os.environ, "AGY_APP_DATA_DIR": "/elsewhere"})
    assert env["HOME"] == str(account_b) and "AGY_APP_DATA_DIR" not in env
    assert agy_accounts.agy_account_env("a", {"HOME": "/a"}) == {"HOME": "/a"}
    # Workspace-write keeps the worker's HOME and binds b's checked login over the default login path: the
    # boundary is told the account, never handed a's login (--credential) or a path to b's.
    login_a = _login_a(tmp_path, monkeypatch)
    write = _write_argv(tmp_path, dataclasses.replace(spec, mode="workspace-write"))
    assert write[write.index("--agy-account") + 1] == "b" and "--credential" not in write
    assert str(login_a) not in write
    assert "--credential" in _write_argv(tmp_path, dataclasses.replace(spec, mode="workspace-write", agy_account="a"))
    assert not any(str(account_b) in arg for arg in write)
    descriptor = agy_accounts.open_agy_account_login("b")
    try:
        assert os.path.samestat(os.fstat(descriptor), (account_b / ".gemini" / "antigravity-cli"
                                                        / "antigravity-oauth-token").stat())
    finally:
        os.close(descriptor)
    with pytest.raises(AgyAccountRefused, match="agy_account_unbound"):
        agy_accounts.open_agy_account_login("a")
    assert agy_accounts.bound_login_files() == [account_b.joinpath(*agy_accounts.LOGIN_PARTS)]
    # The descriptor bind's target gets its mount point in HOME's read-only lower layer like any other bind.
    home, lower = tmp_path / "home-a", tmp_path / "lower"
    write_boundary._home_lower(lower, home, ["--bind-fd", "9", str(home.joinpath(*agy_accounts.LOGIN_PARTS))])
    assert lower.joinpath(*agy_accounts.LOGIN_PARTS).is_file()


@pytest.mark.parametrize(("change", "code"), [
    ("orchestrator", "agy_account_mode_unsupported"),
    ("claude_model", "agy_account_model_unsupported"),
    ("other_seat", "agy_account_seat_unsupported"),
    ("ambient_key", "agy_account_ambient_conflict"),
    ("no_login", "agy_account_not_logged_in"),
    ("linked_login", "agy_account_login_not_private"),
    ("public_login", "agy_account_login_not_private"),
    ("public_home", "agy_account_home_not_private"),
    ("home_is_default", "agy_account_binding_is_default"),
    ("unknown_label", "agy_account_unknown"),
    ("extra_key", "agy_account_binding_invalid"),
])
def test_account_b_refuses_fail_closed(account_b, tmp_path, monkeypatch, change, code):
    """Every unusable binding or request refuses typed before any task exists; nothing falls back to a."""
    login = account_b / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    agent, label, mode, model = "agy", "b", "read-only", GEMINI
    if change == "orchestrator":
        mode = "orchestrator"
    elif change == "claude_model":
        model = "claude-opus-5-5-high"
    elif change == "other_seat":
        agent = "codex"
    elif change == "ambient_key":
        monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    elif change == "no_login":
        login.unlink()
    elif change == "linked_login":
        real = tmp_path / "real-login"
        real.write_bytes(b"x")
        login.unlink()
        login.symlink_to(real)
    elif change == "public_login":
        login.chmod(0o644)
    elif change == "public_home":
        account_b.chmod(0o755)
    elif change == "home_is_default":
        monkeypatch.setenv("HOME", str(account_b))
    elif change == "unknown_label":
        label = "c"
    elif change == "extra_key":
        Path(os.environ["LU_AGY_ACCOUNTS_FILE"]).write_text(json.dumps(
            {"schema_version": 1, "accounts": {"b": {"agy_home": str(account_b), "token": "x"}}}))
    with pytest.raises(AgyAccountRefused, match=code):
        admission.agy_account(agent, label, mode=mode, model=model)


def test_per_account_pool_keys_meters_and_headroom(account_b, tmp_path, monkeypatch):
    """AC-02: account b's pool, meter row, plan headroom and runtime headroom are its own, never a's."""
    assert dispatch_admission.subscription_meter("agy", model=GEMINI, agy_account="b") == "agy:gemini:b"
    assert dispatch_admission.subscription_meter("agy", model=GEMINI, agy_account="a") == "agy:gemini"
    assert dispatch_admission.subscription_meter("agy", model="claude-opus-5-5-high", agy_account="b") is None
    assert dispatch_admission._meter_record({"agent": "agy", "model": GEMINI, "agy_account": "b"}) == "agy:gemini:b"
    b_row = {"agy_account": "b", "status": "cool", "codexbar": {
        "weekly_used_pct": 12.0, "freshness": "fresh", "weekly_resets_at": "2099-01-01T00:00:00Z"}}
    budget = {"agents": {"gemini": {"codexbar": {"weekly_used_pct": 90.0}}}, "agy_accounts": {"agy:gemini:b": b_row}}
    assert dispatch_admission._meter_observation("agy:gemini:b", budget)[0] == b_row
    assert dispatch_admission._meter_observation("agy:gemini:b", {"agents": budget["agents"]})[0] == {}
    assert state_router._in_flight_pool_key("agy", {"model": GEMINI, "agy_account": "b"}, None) == "agy:gemini:b"
    assert state_router._in_flight_pool_key("agy", {"model": GEMINI, "agy_account": "a"}, None) == "agy:gemini"
    assert worker._allowance_pool({"agent": "agy", "model": GEMINI, "agy_account": "b"})[:2] == ("gemini:b", "gemini:b")
    assert worker._allowance_pool({"agent": "agy", "model": GEMINI})[:2] == ("gemini", "gemini")
    assert "agy:gemini:b" in pool_selector.budget_sources(
        {"agents": {}, "agy_accounts": {"agy:gemini:b": b_row}}, datetime.now(UTC))
    policy = tmp_path / "model_pause.json"
    policy.write_text(json.dumps({"headroom": [{"lane": "gemini", "pattern": "gemini-*", "max_weekly_used_pct": 80}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy))
    lanes = [entry["lane"] for entry in model_pause.policy_for_seat("agy", agy_account="b")["headroom"]]
    assert "gemini:b" in lanes and "gemini" not in lanes
    assert "gemini" in [entry["lane"] for entry in model_pause.policy_for_seat("agy")["headroom"]]
    view = {"agents": {"gemini": {"codexbar": {"weekly_used_pct": 90.0}}}, "agy_accounts": {"agy:gemini:b": {
        "freshness": "fresh", "codexbar": {"weekly_used_pct": 12.0, "freshness": "fresh", "stale": False}}}}
    now = datetime.now(UTC)
    b_used = model_pause._used_pct_from_view(view, "gemini:b", None, now)
    assert b_used == 12.0
    # Runtime: account a's recent rate limits (every runner record is a's) never stop account b.
    usage_mod._reset_rate_limit_cache_for_tests()
    monkeypatch.delenv("LU_BYPASS_RATE_LIMIT", raising=False)
    monkeypatch.setattr(usage_mod, "_usage_dir", lambda: tmp_path)
    stamp = time.time()
    day = datetime.fromtimestamp(stamp, tz=UTC).strftime("%Y-%m-%d")
    rows = [{"ts": datetime.fromtimestamp(stamp - age, tz=UTC).isoformat(), "agent": "agy", "entrypoint": "delegate",
             "model": GEMINI, "outcome": "rate_limited"} for age in (30, 20)]
    (tmp_path / f"usage_agy-delegate_{day}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    try:
        assert usage_mod.has_headroom("agy", GEMINI)[0] is False
        assert usage_mod.has_headroom("agy", GEMINI, agy_account="a")[0] is False
        assert usage_mod.has_headroom("agy", GEMINI, agy_account="b")[0] is True
    finally:
        usage_mod._reset_rate_limit_cache_for_tests()


def test_account_b_meter_probe_routing_row_and_pace_pool(account_b, monkeypatch):
    """AC-02: account b's /usage runs on its own home, feeds only its own row, and is its own paced pool."""
    seen = {}
    payload = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.75, "reset_time": "2099-01-08T00:00:00Z"},
        {"window": "5h", "remaining_fraction": 1.0, "reset_time": "2099-01-01T05:00:00Z"}]}]}}}

    class Done:
        returncode = 0
        stdout = json.dumps(payload)
        stderr = ""

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return Done()

    monkeypatch.setattr(subscription_usage.subprocess, "run", fake_run)
    monkeypatch.setattr(subscription_usage, "_agy_cli_bin", lambda: "/fixture/agy")
    subscription_usage._reset_agy_quota_observation_for_tests()
    result = subscription_usage.fetch_provider_usage("gemini:b", timeout_s=1)
    assert seen["env"]["HOME"] == str(account_b)
    assert result["agy_account"] == "b"
    # The public AGY quota view is account a's and stays untouched by b's reading.
    assert subscription_usage.get_agy_quota_observation().get("quota_groups") in (None, [])
    assert "gemini:b" in subscription_usage.subscription_refresh_keys()
    rows = state_router._agy_account_rows(current_time=datetime.now(UTC), usage_dir=None, is_stale=False,
                                          in_flight={"agy:gemini:b": 2}, fresh_probe=result)
    row = rows["agy:gemini:b"]
    assert row["agy_account"] == "b" and row["in_flight"] == 2
    assert row["codexbar"]["weekly_used_pct"] == result["weekly_used_pct"] == 25.0
    # The same row is what the plan headroom of an account-b dispatch reads (model_pause lane gemini:b).
    fresh = state_router._agy_account_rows(current_time=datetime.now(UTC), usage_dir=None, is_stale=False,
                                           in_flight=None, fresh_probe={**result, "freshness": "fresh", "stale": False})
    view = {"agents": {"gemini": {"codexbar": {"weekly_used_pct": 90.0}}}, "agy_accounts": fresh}
    assert model_pause._used_pct_from_view(view, "gemini:b", None, datetime.now(UTC)) == 25.0
    # An unbound or logged-out account b is its own unavailable row, never account a's numbers.
    (account_b / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").unlink()
    missing = subscription_usage.fetch_provider_usage("gemini:b", timeout_s=1)
    assert missing["agy_account"] == "b" and missing.get("weekly_used_pct") is None
    assert subscriptions.active_pool_ids()["AGY b Gemini"] == "agy:gemini:b"
    assert ("agy:gemini:b", "AGY b Gemini") in runtime_router.routing_pools()
    statuses = subscriptions.pool_statuses({"providers": []}, plans={}, config=subscriptions.read_pace_config())
    assert statuses["agy:gemini:b"]["route"] == {"agent": "agy", "account": "b"}
    assert statuses["agy:gemini"]["route"] == {"agent": "agy", "account": "a"}
