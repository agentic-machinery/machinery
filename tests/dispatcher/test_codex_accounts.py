"""Operator-approved account selection and meter arithmetic checks."""

import dataclasses
import json
from urllib.parse import urlsplit

import pytest

from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
from lu_machinery.dispatcher import admission, cli, store, worker
from lu_machinery.dispatcher.environment import child_env
from lu_machinery.dispatcher.types import TaskSpec
from tests.helpers.product_tree import configured_roots  # noqa: F401


def test_label_selection_and_ambient_conflict(tmp_path, monkeypatch):
    api = tmp_path / "api"
    api.mkdir(mode=0o700)
    binding = tmp_path / "codex_accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {
        "api": {"codex_home": str(api), "budget_usd": 200}}}))
    binding.chmod(0o600)
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(binding))
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    assert admission.codex_account("codex", None) == {"codex_account": "sub"}
    assert admission.codex_account("codex", "sub") == {"codex_account": "sub"}
    assert admission.codex_account("codex", "api") == {"codex_account": "api"}
    args = cli.build_parser().parse_args(["dispatch", "--agent", "codex", "--model", "gpt-6-luna", "--codex-account", "api"])
    assert args.codex_account == "api"
    spec = TaskSpec("account", "codex", "gpt-6-luna", "high", "read-only", tmp_path,
                    tmp_path / "prompt", tmp_path / "result", codex_account="api")
    env = child_env(spec)
    assert env["CODEX_HOME"] == str(api)
    assert not {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"} & env.keys()
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    spec.prompt_file.write_text("fixture prompt")
    record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "codex/account", "a" * 40, {"research_owned_path": []})
    assert record["codex_account"] == "api"
    assert worker._spec(record, {}).codex_account == "api"
    monkeypatch.setenv("CODEX_HOME", str(api))
    assert child_env(spec)["CODEX_HOME"] == str(api)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with pytest.raises(CodexAccountRefused, match="codex_account_ambient_conflict"):
        admission.codex_account("codex", "api")
    monkeypatch.delenv("CODEX_HOME")
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.setenv(name, "fixture-credential")
        with pytest.raises(CodexAccountRefused, match="codex_account_ambient_conflict"):
            admission.codex_account("codex", "api")
        with pytest.raises(CodexAccountRefused, match="codex_account_ambient_conflict"):
            child_env(spec)
        # The subscription default retains today's environment behaviour.
        assert admission.codex_account("codex", None) == {"codex_account": "sub"}
        if name != "CODEX_ACCESS_TOKEN":
            assert child_env(dataclasses.replace(spec, codex_account="sub"))[name] == "fixture-credential"
        monkeypatch.delenv(name)
    with pytest.raises(CodexAccountRefused, match="codex_account_unknown"):
        admission.codex_account("codex", "API")
    with pytest.raises(CodexAccountRefused, match="codex_account_seat_unsupported"):
        admission.codex_account("claude", "api")


def test_dispatched_codex_worker_cannot_spend_the_login_renewal(tmp_path, monkeypatch):
    """Defect class: a worker renews the login where the result is lost, and the account is signed out (#2942).

    The read-only boundary binds the login as one file, which Codex cannot replace, and any run can be killed between
    the provider's answer and the save. The provider ends a renewal key at its first use.
    """
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_REFRESH_TOKEN_URL_OVERRIDE", "https://provider.invalid/oauth/token")
    for mode in ("read-only", "workspace-write"):
        spec = TaskSpec("renewal", "codex", "gpt-6-luna", "high", mode, tmp_path, tmp_path / "prompt", tmp_path / "result")
        address = urlsplit(child_env(spec)["CODEX_REFRESH_TOKEN_URL_OVERRIDE"])
        # Any http address, a closed local port too, would hand the renewal key to a configured HTTP proxy.
        assert address.scheme not in ("", "http", "https") and address.hostname is None
    claude = dataclasses.replace(spec, agent="claude", model="claude-opus-5-6")
    assert "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in child_env(claude)


def test_unknown_or_unbound_codex_account_never_falls_back(tmp_path, monkeypatch):
    """TEST-DEFAULT-1103: a route that is unknown, unbound, shared or logged out refuses, never substitutes."""
    homes = {label: tmp_path / label for label in ("api", "b-sub", "b-api")}
    for home in homes.values():
        home.mkdir(mode=0o700)
    binding = tmp_path / "codex_accounts.json"

    def bind(accounts):
        binding.write_text(json.dumps({"schema_version": 1, "accounts": {
            label: {"codex_home": str(home), "budget_usd": 200} for label, home in accounts.items()}}))
        binding.chmod(0o600)

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "codex").write_text('#!/bin/sh\n[ "$1 $2" = "login status" ] && [ -f "$CODEX_HOME/fixture-login" ]\n')
    (fake / "codex").chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake}:/usr/bin:/bin")
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(binding))
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    spec = TaskSpec("account", "codex", "gpt-6-luna", "high", "read-only", tmp_path,
                    tmp_path / "prompt", tmp_path / "result", codex_account="b-sub")

    def refused(code, label="b-sub"):
        with pytest.raises(CodexAccountRefused, match=code):
            admission.codex_account("codex", label)
        with pytest.raises(CodexAccountRefused, match=code):
            child_env(dataclasses.replace(spec, codex_account=label))

    for label in ("c", "B", "", "default", "a", "b-SUB", "c-sub", "b-api "):
        refused("codex_account_unknown", label)
    assert admission.codex_account("codex", "a-sub") == {"codex_account": "sub"}
    bind({"api": homes["api"]})
    for label in ("b-sub", "b", "b-api"):
        refused("codex_account_unbound", label)
    for label in ("api", "a-api"):
        assert admission.codex_account("codex", label) == {"codex_account": "api"}
        assert child_env(dataclasses.replace(spec, codex_account=label))["CODEX_HOME"] == str(homes["api"])
    bind({"api": homes["api"], "b-sub": homes["api"]})
    refused("codex_account_binding_shared")
    bind(homes)
    for label in ("b-sub", "b-api"):
        refused("codex_account_not_logged_in", label)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    refused("codex_account_login_unverified")
    monkeypatch.setenv("PATH", f"{fake}:/usr/bin:/bin")
    for label in ("b-sub", "b-api"):
        (homes[label] / "fixture-login").touch()
        assert admission.codex_account("codex", label) == {"codex_account": label}
        assert child_env(dataclasses.replace(spec, codex_account=label))["CODEX_HOME"] == str(homes[label])
    assert admission.codex_account("codex", "b") == {"codex_account": "b-sub"}
    homes["b-sub"].chmod(0o755)
    refused("codex_account_home_not_private")
    homes["b-sub"].chmod(0o700)
    bind({**homes, "b-sub": tmp_path / "missing"})
    refused("codex_account_home_unavailable")



def test_ineligible_pool_is_never_chosen_for_its_deficit():
    """Defect class: ineligible pool chosen for its deficit.

    Codex b is furthest behind pace, but its route is refused at admission (no login); an API
    credit pool is further behind still but can never pay for agent CLI work; and Codex a's
    weekly window is used up. Only Codex a's plan credits are eligible, so the unpinned dispatch
    runs on sub. With those credits used up too, no route is eligible and the default stays.
    """
    from datetime import UTC, datetime

    from lu_machinery.dispatcher import pool_pace

    now = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
    pace = {"status": "cool", "target_model": "rolling", "required_burn_pct_per_hour": 4.0, "burn_pct_per_hour": 1.0}
    budget = {
        "generated_at": now.isoformat(),
        "pools": {
            "codex:a": {"route": {"agent": "codex", "account": "sub"}, "status": "near_cap", "target_model": "rolling",
                        "pace_deficit_pct_per_hour": None},
            "codex:b": {"route": {"agent": "codex", "account": "b-sub"}, **pace, "pace_deficit_pct_per_hour": 3.0},
        },
        "credit_pools": {
            "codex:b:api_credit": {"use": "api_batch", "route": None, **pace, "pace_deficit_pct_per_hour": 9.0},
            "codex:a:credits": {"use": "dispatch", "route": {"agent": "codex", "account": "sub"}, **pace,
                                "pace_deficit_pct_per_hour": 0.5},
        },
    }
    refusals = {"b-sub": "CodexAccountRefused: CODEX_ACCOUNT_REFUSED: codex_account_not_logged_in"}

    record = pool_pace.choose("codex", "sub", budget, refusals.get, now=now)
    assert (record["chosen"], record["source"]) == ("sub", "pace")
    assert record["candidates"]["b-sub"]["excluded"] == "refused: " + refusals["b-sub"]
    assert record["candidates"]["sub"]["deficit_pct_per_hour"] == 0.5
    assert all("api_credit" not in pool for candidate in record["candidates"].values() for pool in candidate["pools"])

    budget["credit_pools"]["codex:a:credits"].update(status="near_cap", pace_deficit_pct_per_hour=None)
    record = pool_pace.choose("codex", "sub", budget, refusals.get, now=now)
    assert (record["chosen"], record["source"], record["reason"]) == ("sub", "default", "none_behind_pace")
    assert record["candidates"]["sub"]["excluded"] == "no_capacity"


@pytest.mark.parametrize(("b_row", "refused", "age_s", "expected"), [
    pytest.param({}, False, 0, ("b-sub", "pace", "largest_deficit"), id="eligible"),
    pytest.param({"status": "near_cap"}, False, 0, ("sub", "pace", "largest_deficit"), id="near-cap"),
    pytest.param({}, True, 0, ("sub", "pace", "largest_deficit"), id="refused"),
    pytest.param({"status": "unknown", "pace_deficit_pct_per_hour": None}, False, 0,
                 ("sub", "default", "pace_unknown:b-sub"), id="unknown-pace"),
    pytest.param({}, False, 901, ("sub", "default", "budget_stale"), id="stale-snapshot"),
])
def test_least_ahead_codex_account_is_chosen_only_while_eligible(b_row, refused, age_s, expected):
    """Defect class (#2906): ranking accounts that are ahead of pace lets an ineligible one win.

    Both Codex accounts are ahead of pace and b-sub is the least ahead. It takes the dispatch only
    while it is open, admitted, measured and current; an API credit pool nearer its pace never does.
    """
    from datetime import UTC, datetime, timedelta

    from lu_machinery.dispatcher import pool_pace

    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    def pool(label, deficit, **row):
        return {"route": {"agent": "codex", "account": label}, "status": "cool", "target_model": "rolling",
                "pace_deficit_pct_per_hour": deficit, **row}

    budget = {
        "generated_at": (now - timedelta(seconds=age_s)).isoformat(),
        "pools": {"codex:a": pool("sub", -0.55), "codex:b": {**pool("b-sub", -0.10), **b_row}},
        "credit_pools": {"codex:a:api_credit": pool("api", -0.01, use="api_batch")},
    }
    record = pool_pace.choose(
        "codex", "sub", budget, lambda label: "paused" if refused and label == "b-sub" else None, now=now)
    assert (record["chosen"], record["source"], record["reason"]) == expected
    assert "api" not in record["candidates"]


pytestmark = pytest.mark.usefixtures("configured_roots")
