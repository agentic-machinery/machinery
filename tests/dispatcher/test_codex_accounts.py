"""Operator-approved account selection and meter arithmetic checks."""

import base64
import dataclasses
import errno
import json
import math
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
from lu_machinery.api import account_logins
from lu_machinery.dispatcher import admission, cli, hands_serve, placement, store, worker, write_boundary
from lu_machinery.dispatcher.environment import child_env
from lu_machinery.dispatcher.types import TaskSpec
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.wait_helpers import wait_until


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


def test_configured_codex_alias_requires_its_own_bound_and_verified_home(tmp_path, monkeypatch):
    """An added subscription must never borrow another login or bypass the login probe."""
    override = tmp_path / "agent_defaults.yaml"
    override.write_text("""accounts:
  codex:
    bound_accounts: [api, b-sub, b-api, account-x]
    subscription_accounts: [sub, b-sub, account-x]
    aliases: {extra: account-x}
    default: extra
""")
    binding = tmp_path / "bindings.json"
    for key in (*codex_accounts._AUTH_ENV, "CODEX_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(binding))
    with pytest.raises(CodexAccountRefused, match="codex_account_binding_missing"):
        admission.codex_account("codex", "account-x")
    binding.write_text("{}")
    binding.chmod(0o600)
    with pytest.raises(CodexAccountRefused, match="codex_account_binding_invalid"):
        admission.codex_account("codex", "extra")
    home = tmp_path / "extra"
    home.mkdir(mode=0o700)
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {
        "account-x": {"codex_home": str(home), "budget_usd": 1}}}))
    (tmp_path / "codex").write_text('#!/bin/sh\n[ "$1 $2" = "login status" ] && [ -f "$CODEX_HOME/fixture-login" ]\n')
    (tmp_path / "codex").chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(CodexAccountRefused, match="codex_account_not_logged_in"):
        admission.codex_account("codex", None)
    (home / "fixture-login").touch()
    assert admission.codex_account("codex", None) == {"codex_account": "account-x"}
    assert admission.codex_account("codex", "extra") == {"codex_account": "account-x"}
    env = {key: os.environ[key] for key in ("LU_CONFIG_DIR", "LU_CODEX_ACCOUNTS_FILE", "PATH")}
    monkeypatch.delenv("LU_CONFIG_DIR")
    assert codex_accounts.load_codex_account_binding(env, "extra").codex_home == home
    assert codex_accounts.codex_account_of_environment(codex_accounts.codex_account_env("extra", env)) == "account-x"
    override.unlink()
    with pytest.raises(CodexAccountRefused, match="codex_account_unknown"):
        codex_accounts.codex_account_home("account-x", env)


def test_extra_subscription_does_not_break_import_or_reassign_stored_usage(tmp_path):
    """The two historical Monitor keys must still pair with the same accounts at cold start."""
    (tmp_path / "agent_defaults.yaml").write_text("""accounts:
  codex:
    bound_accounts: [api, b-sub, b-api, account-x]
    subscription_accounts: [account-x, b-sub, sub]
""")
    subprocess.run([sys.executable, "-c", """
from lu_machinery.api.subscription_usage import CODEX_ACCOUNT_USAGE_KEYS
from lu_machinery.agent_runtime.codex_accounts import resolve_codex_account_label
assert CODEX_ACCOUNT_USAGE_KEYS == {"sub": "codex:a", "b-sub": "codex:b"}
assert resolve_codex_account_label("account-x") == "account-x"
"""], env={**os.environ, "LU_CONFIG_DIR": str(tmp_path)}, check=True, timeout=60)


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
    pytest.param({"status": "near_cap"}, False, 0, ("sub", "pace", "only_eligible"), id="near-cap"),
    pytest.param({}, True, 0, ("sub", "pace", "only_eligible"), id="refused"),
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


DAY = 86400.0
# A stand-in for ``codex app-server``: it renews the login of its CODEX_HOME with a single-use key, saves before it
# answers, and answers a usage request with the status the provider has. ``provider`` holds that state.
FAKE_CODEX = '''#!{python} -I
import json, os, sys, time
from pathlib import Path
provider = Path({provider!r}); own = Path(os.environ["CODEX_HOME"]); auth = own / "auth.json"
for line in sys.stdin:
    request = json.loads(line)
    if request.get("id") != 2:
        continue
    state = json.loads(provider.read_text())
    key = json.loads(auth.read_text())["tokens"]["refresh_token"]
    can_renew = "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in os.environ
    answer = {{"error": {{"code": -32603, "message": "routing discovery failed"}}}}
    if request["method"] == "account/read" and request["params"]["refreshToken"]:
        if can_renew and key not in state["used"]:
            state["used"].append(key)
            provider.write_text(json.dumps(state))
            if "pause" in state:  # tell the test that the key is spent, then wait for it, but not for ever
                Path(state["pause"] + ".spent").touch()
                limit = time.monotonic() + 60
                while not Path(state["pause"] + ".go").exists() and time.monotonic() < limit:
                    time.sleep(0.01)
            if state["next"] is not None:
                auth.write_text(json.dumps(state["next"]))
                auth.chmod(0o640)
    elif request["method"] == "account/rateLimits/read":
        state["asked"] += 1
        state["used"] += ["by a check"] if can_renew else []
        state["found"] = [oct(own.stat().st_mode & 0o777), os.listdir(own)]
        (own / "logs.sqlite").write_text("acct-fixture")
        usage = state.get("answers", {{}}).get(key) or [state["usage"]]
        usage = usage.pop(0)
        provider.write_text(json.dumps(state))
        text = "failed to fetch codex rate limits: GET usage failed: %s ; body=" % usage
        answer = {{"result": {{"rateLimits": {{}}}}}} if usage == "200" else {{"error": {{"message": text}}}}
    print(json.dumps({{"id": 2, **answer}}), flush=True)
'''


def _login(key, days, account="acct-fixture"):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time() + days * DAY)}).encode()).decode().rstrip("=")
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "2026-12-14T00:00:00Z", "tokens": {
        "id_token": f"h.{claims}.s", "access_token": f"h.{claims}.s", "refresh_token": key, "account_id": account}}


@pytest.fixture
def codex_provider(tmp_path, monkeypatch):
    """Account a's home and the stand-in provider: ``write(login)`` signs in, ``state(**change)`` reads or sets it."""
    home = tmp_path / "home"
    auth = home / ".codex" / "auth.json"
    auth.parent.mkdir(parents=True)
    provider = tmp_path / "provider.json"
    provider.write_text(json.dumps({"usage": "200", "used": [], "asked": 0, "next": None}))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text(FAKE_CODEX.format(python=sys.executable, provider=str(provider)))
    (bin_dir / "codex").chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    binding = tmp_path / "codex_accounts.json"  # this server has account a only
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {
        "api": {"codex_home": str(tmp_path / "api"), "budget_usd": 200}}}))
    binding.chmod(0o600)
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(binding))

    def write(login):
        fresh = auth.with_name("fresh")
        fresh.write_text(json.dumps(login))
        fresh.chmod(0o600)
        fresh.replace(auth)

    def state(**change):
        current = json.loads(provider.read_text())
        if change:
            provider.write_text(json.dumps({**current, **change}))
        return {**current, **change}

    return SimpleNamespace(auth=auth, write=write, state=state, saved=lambda: json.loads(auth.read_text())["tokens"]["refresh_token"],
                           made=lambda: sorted(auth.parent.glob(codex_accounts._RENEWAL_DIR + "*")))


def _report():
    """What the page is told about account a: its first problem, or ``None``, and its end."""
    row = codex_accounts.login_report("sub")[0]
    return row["code"], row["ends_at"] and datetime.fromisoformat(row["ends_at"]).timestamp()


def _code():
    return _report()[0]


@pytest.fixture
def always_ask(monkeypatch):
    """No kept answer is young enough to count, so every report asks the provider."""
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)


def _renew():
    """``True`` for a saved renewal, ``False`` for none due, or the refusal's code."""
    try:
        return codex_accounts.renew_codex_login("sub")
    except CodexAccountRefused as exc:
        return exc.code


def _last_answer(codex_provider):
    proof = codex_accounts._kept_proof(codex_provider.auth.parent, codex_accounts._login_version(codex_provider.auth.parent))
    return proof and proof["accepted"]


def test_login_is_renewed_days_ahead_and_saved_once(codex_provider):
    """Defect class: nobody renews in time, or the renewed login is not the one the next worker reads."""
    codex_provider.write(_login("key-1", days=8))
    assert _renew() is False
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    assert _renew() is True
    assert codex_provider.saved() == "key-2" and codex_provider.auth.stat().st_mode & 0o777 == 0o600
    assert _renew() is False
    assert codex_provider.state()["used"] == ["key-1"] and codex_provider.made() == []


def test_a_run_that_starts_as_another_ends_does_not_use_the_spent_key(codex_provider, monkeypatch):
    """Defect class: the login is read before the lock, so a second run sends the key that the first one spent."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    lock = codex_accounts.fcntl.flock

    def another_run_ends_first(descriptor, how):
        monkeypatch.setattr(codex_accounts.fcntl, "flock", lock)
        assert _renew() is True
        lock(descriptor, how)

    monkeypatch.setattr(codex_accounts.fcntl, "flock", another_run_ends_first)
    assert _renew() is False
    assert codex_provider.state()["used"] == ["key-1"] and codex_provider.saved() == "key-2"


def _runs(group):
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_run_killed_after_the_key_was_sent_does_not_let_the_next_send_it_again(codex_provider, tmp_path):
    """Defect class: the run dies while Codex renews; the next one takes the lock and sends the spent key again."""
    pause = str(tmp_path / "pause")
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10), pause=pause)
    code = "from lu_machinery.agent_runtime import codex_accounts as c; c.renew_codex_login('sub')"
    run = subprocess.Popen([sys.executable, "-c", code])
    wait_until(Path(pause + ".spent").exists, message="the provider takes the key")
    run.kill()
    run.wait(timeout=30)
    group = json.loads(codex_provider.auth.with_name(codex_accounts._ATTEMPT_FILE).read_text())["group"]
    assert _renew() == "codex_account_renewal_busy"
    Path(pause + ".go").touch()
    wait_until(lambda: not _runs(group), message="Codex ends")
    assert _renew() is True
    assert codex_provider.saved() == "key-2" and codex_provider.state()["used"] == ["key-1"] and codex_provider.made() == []


def test_an_interrupted_run_keeps_what_codex_saved(codex_provider, monkeypatch):
    """Defect class: a run is interrupted after the renewal, and its cleanup deletes the only valid login."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    ask = codex_accounts._codex_answer

    def interrupted(home, method, params, **options):
        answer = ask(home, method, params, **options)
        if options:
            raise KeyboardInterrupt
        return answer

    monkeypatch.setattr(codex_accounts, "_codex_answer", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _renew()
    monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
    assert _renew() is True and codex_provider.saved() == "key-2" and codex_provider.state()["used"] == ["key-1"]


def test_a_key_with_an_unknown_outcome_waits_for_the_last_day(codex_provider):
    """Defect class: a renewal that was sent and never came back is repeated while the login still works."""
    codex_provider.write(_login("key-1", days=6.5))  # the provider takes the key, and no new login arrives
    for _ in range(2):
        assert _renew() == "codex_account_renewal_unknown" and codex_provider.saved() == "key-1"
        codex_provider.state(used=[], next=_login("key-2", days=10))  # a second use would be seen, and would work
    codex_provider.write(_login("key-1", days=0.5))
    codex_provider.state(next=None)
    assert _renew() == "codex_account_renewal_unknown" and codex_provider.state()["used"] == ["key-1"]
    assert codex_provider.made() == []
    codex_provider.state(used=[], next=_login("key-2", days=10))
    assert _renew() is True


@pytest.mark.parametrize("days", [6, 0.5])
def test_an_outage_does_not_put_the_key_at_risk(codex_provider, days):
    """Defect class: the key is sent while the provider cannot be reached, so its fate is unknown."""
    codex_provider.write(_login("key-1", days=days))
    codex_provider.state(usage="503 Service Unavailable", next=_login("key-2", days=10))
    assert _renew() == "codex_account_login_unverified" and codex_provider.state()["used"] == []
    codex_provider.state(usage="200")
    assert _renew() is True


def test_an_ended_login_is_still_renewed(codex_provider):
    """Defect class: a server that was off for days needs a person, although the key would still work."""
    codex_provider.write(_login("key-1", days=-1))
    codex_provider.state(usage="no status: Codex cannot ask with an ended login", next=_login("key-2", days=10))
    assert _renew() is True and codex_provider.saved() == "key-2"


@pytest.fixture
def killed_renewal(codex_provider):
    """What a run leaves that was killed after Codex saved the renewal of key-1 and ended."""
    done = subprocess.Popen([sys.executable, "-c", ""], start_new_session=True)
    done.wait(timeout=30)
    codex_provider.write(_login("key-1", days=6.5))
    codex_provider.state(used=["key-1"])
    left = codex_provider.auth.with_name(codex_accounts._RENEWAL_DIR + "fixture")
    left.mkdir(mode=0o700)
    (left / "auth.json").write_text(json.dumps(_login("key-2", days=10)))
    record = codex_provider.auth.with_name(codex_accounts._ATTEMPT_FILE)
    record.write_text(json.dumps(codex_accounts._attempt(
        codex_accounts._key_digest(codex_provider.auth.read_bytes()), done.pid, left.name)))
    record.chmod(0o600)
    return SimpleNamespace(login=left / "auth.json", record=record)


@pytest.mark.parametrize(("account", "outcome"), [("acct-fixture", True), ("acct-damaged", "codex_account_renewal_refused")])
def test_a_saved_renewal_survives_a_change_beside_its_key(codex_provider, killed_renewal, account, outcome):
    """Defect class: another field of the login changes after the key was sent, so the renewal counts as foreign: it
    is removed and the spent key is sent again."""
    codex_provider.write({**_login("key-1", days=6, account=account), "last_refresh": "2026-12-20T00:00:00Z"})
    assert _renew() == outcome
    assert codex_provider.saved() == ("key-2" if outcome is True else "key-1") and codex_provider.state()["used"] == ["key-1"]
    assert killed_renewal.login.exists() == (outcome is not True)


@pytest.mark.parametrize(("days", "name"), [(6, "record"), (0.5, "record"), (0.5, "login")])
def test_a_saved_renewal_survives_a_read_error(codex_provider, killed_renewal, days, name):
    """Defect class: a file that cannot be read counts as absent, so the only valid login is deleted."""
    codex_provider.write(_login("key-1", days=days))
    getattr(killed_renewal, name).chmod(0)
    assert _renew() == "codex_account_renewal_failed"
    getattr(killed_renewal, name).chmod(0o600)
    assert _renew() is True and codex_provider.saved() == "key-2" and codex_provider.state()["used"] == ["key-1"]


def _changed(**fields):
    return lambda text: json.dumps({**json.loads(text), **fields})


@pytest.mark.parametrize("damage", [
    lambda text: "", lambda text: text[:-1], lambda text: "null", lambda text: "[]", lambda text: "{}", lambda text: "[" * 900,
    lambda text: text.replace('"key": "', '"key": "0', 1), _changed(group=2 ** 22 + 1), _changed(directory=".codex"),
    lambda text: json.dumps(codex_accounts._attempt(json.loads(text)["key"], 1, json.loads(text)["directory"])),
    lambda text: json.dumps(codex_accounts._attempt("0", json.loads(text)["group"], "../elsewhere"))])
def test_a_damaged_record_stops_the_renewal_and_keeps_what_was_saved(codex_provider, killed_renewal, damage):
    """Defect class: a damaged record counts as one for another login, process or directory, so the saved renewal is
    removed or a foreign directory is."""
    killed_renewal.record.write_text(damage(killed_renewal.record.read_text()))
    codex_provider.state(used=[])
    assert _renew() == "codex_account_renewal_failed"
    assert killed_renewal.login.exists() and codex_provider.state()["used"] == []


def test_a_key_that_was_not_sent_is_not_recorded_as_sent(codex_provider, monkeypatch):
    """Defect class: the disk fails after the record is written, so a login that can be renewed counts as spent."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    replace = write_boundary._replace_below

    def fail_after(parent, name, data):
        replace(parent, name, data)
        if name == codex_accounts._ATTEMPT_FILE:
            raise OSError(errno.EIO, "failed")

    with monkeypatch.context() as broken:
        broken.setattr(write_boundary, "_replace_below", fail_after)
        assert _renew() == "codex_account_renewal_failed"
    assert codex_provider.state()["used"] == [] and codex_provider.made() == [] and _renew() is True


def test_a_sign_in_during_a_renewal_wins(codex_provider, monkeypatch):
    """Defect class: the renewal of the old login replaces the one a person has just made, at once or at the next run."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    ask = codex_accounts._codex_answer

    def sign_in_meanwhile(home, method, params, **options):
        answer = ask(home, method, params, **options)
        if options:
            codex_provider.write(_login("key-person", days=5))
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(codex_accounts, "_codex_answer", sign_in_meanwhile)
        assert _renew() == "codex_account_login_changed" and codex_provider.saved() == "key-person"
    codex_provider.state(next=_login("key-3", days=10))
    assert _renew() is True  # renews the person's login, not the one left before, and clears that away
    assert codex_provider.state()["used"] == ["key-1", "key-person"] and codex_provider.saved() == "key-3"
    assert codex_provider.made() == []


@pytest.mark.parametrize("change", [{"account": "acct-other"}, {"drop": "id_token"}, {"empty": "refresh_token"}, {"days": 5}])
def test_a_renewal_of_another_shape_is_refused_and_kept(codex_provider, change):
    """Defect class: another account's, a stripped or an older login replaces the good one, or the only new login is
    deleted."""
    other = _login("key-2", days=change.get("days", 10), account=change.get("account", "acct-fixture"))
    other["tokens"].pop(change.get("drop"), None)
    if "empty" in change:
        other["tokens"][change["empty"]] = ""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=other)
    for _ in range(2):  # the second run must neither overwrite nor adopt it
        assert _renew() == "codex_account_renewal_refused" and codex_provider.saved() == "key-1"
        [kept] = codex_provider.made()
        assert json.loads((kept / "auth.json").read_text()) == other


def test_the_renewals_own_check_counts(codex_provider):
    """Defect class: the provider rejects a login in the renewal's own check, and that answer is thrown away."""
    codex_provider.write(_login("key-1", days=6.5))
    assert _code() is None
    codex_provider.state(usage="401 Unauthorized")
    assert _renew() == "codex_account_renewal_unknown"
    assert _last_answer(codex_provider) is False and _code() == "codex_account_login_rejected"


def test_only_the_renewed_login_counts_as_accepted_after_a_renewal(codex_provider, monkeypatch):
    """Defect class: an outage right after a renewal forgets that the provider just issued the login, or a person's
    login that nobody has checked yet is taken for it."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    assert _renew() is True and _last_answer(codex_provider) is True
    codex_provider.write(_login("key-3", days=6))
    codex_provider.state(next=_login("key-4", days=10))
    rename = os.rename

    def signed_in_after(*args, **options):
        rename(*args, **options)
        if options and args[0] == "auth.json":
            codex_provider.write(_login("key-person", days=9))

    with monkeypatch.context() as patch:
        patch.setattr(codex_accounts.os, "rename", signed_in_after)
        assert _renew() is True and codex_provider.saved() == "key-person"
    assert _last_answer(codex_provider) is None


def test_a_renewal_removes_nothing_that_it_did_not_make(codex_provider):
    """Defect class: a renewal clears a directory by its name, which the binding file gives to another account's login."""
    kept = [codex_provider.auth.with_name(name) for name in (".login-renewal", codex_accounts._RENEWAL_DIR + "b")]
    for home in kept:
        home.mkdir(mode=0o700)
        (home / "auth.json").write_text("another account's login")
    for upcoming, outcome in ((None, "codex_account_renewal_unknown"), (_login("key-9", days=10), True)):
        codex_provider.write(_login(f"key-{outcome}", days=6))
        codex_provider.state(next=upcoming)
        assert _renew() == outcome
    assert [(home / "auth.json").read_text() for home in kept] == ["another account's login"] * 2
    assert codex_provider.made() == [kept[1]]


def test_the_timer_command_fails_only_for_what_the_monitor_cannot_see(codex_provider, monkeypatch, capsys):
    """Defect class: a renewal that cannot start ends the timer's run without an error, so nobody hears of it; one fault
    rings twice, as a failed unit and as the Monitor's alarm; or the output holds a secret."""
    for days, usage, renewed, code, renewal in (
            (9, "200", None, None, None), (9, "401 x", None, "codex_account_login_rejected", None),
            (6.5, "503 x", None, "codex_account_login_unverified", "codex_account_login_unverified"),
            (6.5, "200", None, "codex_account_renewal_unknown", "codex_account_renewal_unknown"),
            (6, "200", _login("key-next", days=10), None, None)):
        codex_provider.write(_login(f"key-{days}-{usage}", days=days))
        codex_provider.state(usage=usage, next=renewed)
        assert codex_accounts.main(["renew"]) == 0, (days, usage)
        row = json.loads(capsys.readouterr().out)["accounts"][0]
        assert (row["code"], row["renewal"], row["renewed"]) == (code, renewal, renewed is not None)
        assert "key-" not in str(row) and "acct-" not in str(row) and str(codex_provider.auth.parent) not in str(row)
    codex_provider.write(_login("key-1", days=6.5))
    replace = write_boundary._replace_below
    monkeypatch.setattr(write_boundary, "_replace_below", lambda lock, name, data: (
        os.open("/nonexistent/record", os.O_RDONLY) if name == codex_accounts._ATTEMPT_FILE else replace(lock, name, data)))
    assert codex_accounts.main(["renew"]) == 1


def test_every_problem_of_a_renewal_is_in_the_report(codex_provider, killed_renewal):
    """Defect class: a renewal that needs a person, or that is a day late, looks like a healthy login; or one that is
    under way or waits to be saved is an alarm."""
    codes = lambda: [row["code"] for row in codex_accounts.login_report("sub")]  # noqa: E731
    record, left = killed_renewal.record, killed_renewal.login
    assert codes() == [None]  # the next run saves what the killed one left
    left.write_text(json.dumps({**_login("key-2", days=10), "new_field": 1}))
    assert codes() == ["codex_account_renewal_refused"]
    left.unlink()
    [row] = codex_accounts.login_report("sub")
    assert row["code"] == "codex_account_renewal_unknown" and abs(row["since"] - time.time() + DAY / 2) < 60  # when it was due
    kept, busy = record.read_text(), subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        attempt = codex_accounts._attempt(json.loads(kept)["key"], busy.pid, json.loads(kept)["directory"])
        record.write_text(json.dumps(attempt))
        assert codes() == [None] and codex_accounts.main(["renew"]) == 0
        left.parent.rename(left.parent.with_name("gone"))
        assert codes() == ["codex_account_renewal_unknown"]  # its number names another process by now
    finally:
        busy.kill()
        busy.wait()
    record.write_text(kept[:-9])
    [row] = codex_accounts.login_report("sub")
    assert (row["code"], row["since"]) == ("codex_account_renewal_failed", int(record.lstat().st_ctime))
    codex_provider.write(_login("key-3", days=9))  # a new sign-in ends all of that
    assert codes() == [None]
    record.unlink()
    codex_provider.write(_login("key-4", days=5.5))
    [row] = codex_accounts.login_report("sub")
    assert row["code"] == "codex_account_renewal_late" and abs(row["since"] - time.time() + DAY / 2) < 60
    codex_provider.write(_login("key-5", days=5.5))
    codex_provider.state(usage="401 x")
    assert codes() == ["codex_account_login_rejected"]  # one sign-in repairs both


def _offered():
    return "codex:sub" in hands_serve.runnable_accounts()


def test_server_offers_a_codex_account_only_with_a_proven_login(codex_provider, always_ask, monkeypatch):
    """Defect class: a server keeps offering an account whose login broke, and every placed run fails there; an outage of
    the check takes a good one out; or the answer to main waits for a silent provider, and main drops the server."""
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    codex_accounts._load_bindings(None)["api"].codex_home.mkdir(mode=0o700)  # an API key has no login that could end
    assert not _offered() and "codex:api" in hands_serve.runnable_accounts()
    codex_provider.write(_login("key-1", days=9))
    assert not _offered()  # nobody has asked yet
    for usage, offered in (("503 x", False), ("200", True), ("503 x", True), ("401 x", False), ("503 x", False), ("200", True)):
        codex_provider.state(usage=usage)
        _report()
        asked = codex_provider.state()["asked"]
        assert _offered() is offered and codex_provider.state()["asked"] == asked, usage
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + 9 * DAY))  # it ends unseen
    offered = hands_serve.runnable_accounts()
    assert "codex:sub" not in offered and {"agy:a", "claude:a"} <= set(offered)


def test_a_login_that_is_not_offered_never_looks_healthy(codex_provider, always_ask, monkeypatch):
    """Defect class: the disk is full, the server stops offering a good login, and its report says all is well; or an
    answer that could not be kept is a new incident at every check."""
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    rows = lambda: [(row["code"], row["since"]) for row in codex_accounts.login_report("sub")]  # noqa: E731
    codex_provider.write(_login("key-1", days=9))
    with monkeypatch.context() as disk:
        disk.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
        for usage, code in (("200", "codex_account_login_unverified"), ("503 x", "codex_account_login_unverified"),
                            ("401 x", "codex_account_login_rejected")):
            codex_provider.state(usage=usage)
            assert rows() == [(code, None)] and not _offered()
    codex_provider.state(usage="200")
    assert rows() == [(None, None)] and _offered()
    monkeypatch.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    assert rows() == [(None, None)] and _offered()  # the acceptance on disk still counts


def test_each_break_of_a_login_has_its_own_time(codex_provider, always_ask, monkeypatch):
    """Defect class: a login that broke, worked and broke again between two rounds of main looks like one break."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    seen = []
    for usage in ("401 x", "401 x", "200", "401 x"):
        codex_provider.state(usage=usage)
        seen.append(codex_accounts.login_report("sub")[0]["since"])
        ahead[0] += 600.0
    assert seen[0] == seen[1] and seen[2] is None and seen[3] - seen[0] in (1799, 1800, 1801)
    codex_provider.auth.chmod(0o644)
    assert codex_accounts.login_report("sub")[0]["since"] == int(codex_provider.auth.lstat().st_ctime)


@pytest.mark.parametrize(("days", "usage", "codes"), [
    (0.5, "200", ["codex_account_renewal_unknown"]), (6.5, "200", ["codex_account_renewal_unknown"]),
    (0.5, "401 x", ["codex_account_login_rejected"]), (-1, "200", ["codex_account_login_expired"]),
    (5.5, "503 x", ["codex_account_login_unverified", "codex_account_renewal_late"])])
def test_a_problem_that_lasts_has_one_beginning(codex_provider, monkeypatch, days, usage, codes):
    """Defect class: each run of the timer tries again and moves the time of the problem, so every round of main tells the
    same problem as a new one."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    # In milliseconds, because these rounds follow each other within a second.
    monkeypatch.setattr(codex_accounts, "_changed_at", lambda path: float(path.lstat().st_ctime_ns // 10**6))
    codex_provider.write(_login("key-1", days=days))
    codex_provider.state(usage=usage)
    seen = []
    for _ in range(3):
        codex_accounts.main(["renew"])
        seen.append([(row["code"], row["since"]) for row in codex_accounts.login_report("sub")])
        ahead[0] += 600.0
    assert seen[0] == seen[1] == seen[2] and [code for code, _ in seen[0]] == codes


def test_a_server_without_codex_misses_no_login(codex_provider, monkeypatch):
    """Defect class: a server that has no Codex at all raises an alarm for a missing login."""
    codex_provider.auth.parent.rmdir()
    assert _code() == "codex_account_not_logged_in"
    monkeypatch.setenv("PATH", "/nonexistent")
    assert _code() == "codex_account_unbound"


def test_one_refresh_asks_the_provider_once_and_everyone_hears_the_same(codex_provider, always_ask, monkeypatch):
    """Defect class: page and alarm each ask, so one refresh shows a refused login on the page and raises no alarm."""
    codex_provider.write(_login("key-1", days=9))
    codex_provider.state(usage="401 x")
    sent = []
    monkeypatch.setattr(account_logins, "claude_login_report", lambda label: [
        {"account": label, "code": None, "ends_at": None, "since": None}])
    monkeypatch.setattr(account_logins, "_claude_row", lambda label: {"account": label, "logged_in": True})
    monkeypatch.setattr(account_logins, "_native_row", lambda name, *_: {"account": name})
    monkeypatch.setattr(account_logins, "_publish", lambda message: sent.append(message) or True)
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: SimpleNamespace(servers={}))
    for name, empty in (("_snapshot", None), ("_snapshot_at", 0.0), ("_problems", {}), ("_had", set()), ("_unsent", [])):
        monkeypatch.setattr(account_logins, name, empty)
    account_logins._refresh()
    assert codex_provider.state()["asked"] == 1
    [message], (_, needed) = sent, account_logins.needed_sign_ins()
    [shown] = [row for row in account_logins._snapshot["accounts"] if row["account"] == "Codex a"]
    assert "Codex a on server main" in message and "codex_account_login_rejected" in message
    assert shown["logged_in"] is False and [row["account"] for row in needed] == ["Codex a"]


def test_only_a_login_the_provider_accepts_is_proven(codex_provider, monkeypatch):
    """Defect class: a login file is taken for a login (``codex login status``), a check spends the renewal key, or the
    end of a login that has ended is lost."""
    assert _report() == ("codex_account_not_logged_in", None)
    codex_provider.write(_login("key-1", days=-1))
    code, end = _report()
    assert code == "codex_account_login_expired" and abs(end - time.time() + DAY) < 60
    codex_provider.write(_login("key-2", days=5))
    codex_provider.state(usage="503 Service Unavailable")
    assert _code() == "codex_account_login_unverified"
    codex_provider.state(usage="401 Unauthorized")
    assert _code() == "codex_account_login_unverified"  # the kept answer
    with monkeypatch.context() as patch:
        patch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
        assert _code() == "codex_account_login_rejected"
    codex_provider.state(usage="200")
    codex_provider.write(_login("key-3", days=9))  # a new sign-in is checked at once
    code, end = _report()
    assert code is None and abs(end - time.time() - 9 * DAY) < 60
    assert codex_provider.state()["asked"] == 3 and codex_provider.state()["used"] == []


@pytest.mark.parametrize("change", [
    lambda auth: auth.chmod(0o640), lambda auth: auth.chmod(0o602), lambda auth: auth.write_text("[]"),
    lambda auth: auth.write_text("x" * 70000), lambda auth: (auth.rename(auth.with_name("o")), auth.symlink_to("o"))])
def test_a_login_that_is_not_private_or_not_a_login_is_refused_unasked(codex_provider, change):
    """Defect class: a login that others can read or change, or a broken file, is used and shown as a good one."""
    codex_provider.write(_login("key-1", days=9))
    assert _code() is None
    change(codex_provider.auth)
    assert _code() == "codex_account_login_unreadable" and codex_provider.state()["asked"] == 1


def test_an_unanswered_check_keeps_the_last_answer(codex_provider, always_ask):
    """Defect class: an outage of the check forgets that the provider refused the login, or reads as an acceptance."""
    codex_provider.write(_login("key-1", days=9))
    for usage, codes in (("503 x", ["codex_account_login_unverified"]), ("200", [None]),
                         ("503 x", ["codex_account_login_unverified"]), ("401 x", ["codex_account_login_rejected"]),
                         ("503 x", ["codex_account_login_rejected", "codex_account_login_unverified"]), ("200", [None])):
        codex_provider.state(usage=usage)
        for _ in range(2):
            assert [row["code"] for row in codex_accounts.login_report("sub")] == codes


@pytest.mark.parametrize("full_disk", [False, True])
def test_checks_of_one_login_never_overlap(codex_provider, always_ask, monkeypatch, full_disk):
    """Defect class: a check that was accepted before a rejection ends after it and hides the rejection."""
    codex_provider.write(_login("key-1", days=9))
    ask, replace, asked, go = codex_accounts._codex_answer, write_boundary._replace_below, threading.Event(), threading.Event()

    def accepted_and_slow(*args, **options):
        answer = ask(*args, **options)
        asked.set()
        assert go.wait(20)
        return answer

    def refused_later(*args, **options):
        codex_provider.state(usage="401 Unauthorized")
        if full_disk:
            monkeypatch.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
        return ask(*args, **options)

    with ThreadPoolExecutor(2) as pool:
        monkeypatch.setattr(codex_accounts, "_codex_answer", accepted_and_slow)
        first = pool.submit(_code)
        assert asked.wait(20)
        monkeypatch.setattr(codex_accounts, "_codex_answer", refused_later)
        second = pool.submit(_code)
        assert not wait([second], timeout=0.3).done  # it waits for the first
        go.set()
        assert first.result(20) is None
        assert second.result(20) == "codex_account_login_rejected"
    monkeypatch.setattr(write_boundary, "_replace_below", replace)
    monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
    codex_provider.state(usage="503 Service Unavailable")
    assert _code() == ("codex_account_login_unverified" if full_disk else "codex_account_login_rejected")


def test_who_waited_for_a_check_takes_its_answer(codex_provider):
    """Defect class: several readers each start a Codex of their own for the same question."""
    codex_provider.write(_login("key-1", days=9))
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda _: _code(), range(4))) == [None] * 4
    assert codex_provider.state()["asked"] == 1


def test_a_report_is_about_one_login_only(codex_provider, monkeypatch):
    """Defect class: a person signs in during a report, which then gives the end of one login with the fault of the other."""
    codex_provider.write(_login("key-1", days=5))
    codex_provider.state(usage="401 Unauthorized")
    ask = codex_accounts._codex_answer

    def replaced_meanwhile(*args):
        monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
        codex_provider.write(_login("key-2", days=9))
        codex_provider.state(usage="200")
        return ask(*args)

    monkeypatch.setattr(codex_accounts, "_codex_answer", replaced_meanwhile)
    code, end = _report()
    assert code is None and abs(end - time.time() - 9 * DAY) < 60


def test_a_check_that_waited_keeps_the_answer_for_a_newer_login(codex_provider, monkeypatch):
    """Defect class: a check that began before a sign-in asks about the new login and notes the answer for the old one."""
    codex_provider.write(_login("key-1", days=6))
    checked = codex_accounts._checked_answer

    def signed_in_meanwhile(*args):
        monkeypatch.setattr(codex_accounts, "_checked_answer", checked)
        codex_provider.write(_login("key-2", days=9))
        assert _code() is None
        codex_provider.state(usage="503 Service Unavailable")
        return checked(*args)

    monkeypatch.setattr(codex_accounts, "_checked_answer", signed_in_meanwhile)
    assert _code() is None and codex_provider.state()["asked"] == 1


def test_a_login_that_ends_while_the_provider_is_asked_is_expired(codex_provider, always_ask, monkeypatch):
    """Defect class: the end is compared only before a slow check, so a login that has ended reads as signed in."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=0.5))
    assert _code() == "codex_account_renewal_late"  # it works
    ask = codex_accounts._codex_answer

    def slow(*args):
        answer = ask(*args)
        ahead[0] = DAY
        return answer

    monkeypatch.setattr(codex_accounts, "_codex_answer", slow)
    assert _code() == "codex_account_login_expired"


@pytest.mark.parametrize(("usage", "code"), [("200", None), ("401 Unauthorized", "codex_account_login_rejected")])
def test_an_answer_never_counts_for_a_login_that_came_later(codex_provider, monkeypatch, usage, code):
    """Defect class: a person signs in during a check, and the answer for the old login admits or refuses the new one."""
    codex_provider.write(_login("key-1", days=9))
    codex_provider.state(usage="401 Unauthorized" if code is None else "200")
    ask = codex_accounts._codex_answer

    def replaced_meanwhile(*args, **options):
        answer = ask(*args, **options)
        monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
        codex_provider.write(_login("key-person", days=8))
        codex_provider.state(usage=usage)
        return answer

    monkeypatch.setattr(codex_accounts, "_codex_answer", replaced_meanwhile)
    assert _code() == code
    assert codex_provider.state()["asked"] == 2


def test_a_full_disk_never_leaves_an_older_answer_in_force(codex_provider, always_ask, monkeypatch):
    """Defect class: a rejection that cannot be written leaves the acceptance on disk, and the next outage shows it."""
    codex_provider.write(_login("key-1", days=9))
    assert _code() is None
    monkeypatch.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    codex_provider.state(usage="401 Unauthorized")
    assert _code() == "codex_account_login_rejected"
    codex_provider.state(usage="503 Service Unavailable")
    assert _code() == "codex_account_login_unverified"
    assert not codex_provider.auth.with_name(codex_accounts._PROOF_FILE).exists()


def test_a_check_has_a_codex_home_of_its_own_that_does_not_stay(codex_provider):
    """Defect class: a setting in the account's home sends the login to another address, whose answer then counts, or
    Codex's own log keeps the account id after a check."""
    codex_provider.write(_login("key-1", days=9))
    codex_provider.auth.with_name("config.toml").write_text('chatgpt_base_url = "http://127.0.0.1:9/"\n')
    usual = os.umask(0o022)
    try:
        assert _code() is None
    finally:
        os.umask(usual)
    assert codex_provider.state()["found"] == ["0o700", ["auth.json"]]
    assert sorted(os.listdir(codex_provider.auth.parent)) == [codex_accounts._PROOF_FILE, "auth.json", "config.toml"]


@pytest.mark.parametrize("answer", ["200", "none"])
def test_a_check_removes_nothing_that_it_did_not_make(codex_provider, always_ask, monkeypatch, answer):
    """Defect class: a check clears a directory by its name, which the binding file gives to another account's login."""
    codex_provider.write(_login("key-1", days=9))
    kept = [codex_provider.auth.with_name(name) for name in (".login-check", codex_accounts._CHECK_DIR + "b")]
    for home in kept:
        home.mkdir(mode=0o700)
        (home / "auth.json").write_text("another account's login")
    if answer == "none":
        monkeypatch.setattr(codex_accounts, "_codex_answer", lambda *_: (_ for _ in ()).throw(OSError(errno.EIO, "broken")))
    for _ in range(2):
        assert _code() == (None if answer == "200" else "codex_account_login_unverified")
    assert [(home / "auth.json").read_text() for home in kept] == ["another account's login"] * 2
    assert len(list(codex_provider.auth.parent.glob(".login-check*"))) == 2


@pytest.mark.parametrize("step", ["_ask_provider", "_codex_answer"])
def test_a_sign_in_before_codex_opens_the_login_keeps_its_own_answer(codex_provider, monkeypatch, step):
    """Defect class: Codex checks the login that a person just put there, the acceptance is noted for the old one, and
    the good new login reads as unknown."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(usage="503 x", answers={"key-2": ["200"]})
    ask = getattr(codex_accounts, step)

    def signed_in_first(*args):
        monkeypatch.setattr(codex_accounts, step, ask)
        codex_provider.write(_login("key-2", days=9))
        return ask(*args)

    monkeypatch.setattr(codex_accounts, step, signed_in_first)
    assert _code() is None


def test_an_outage_that_quotes_a_refusal_is_no_refusal(codex_provider, always_ask):
    """Defect class: the text of a server error mentions 401, and a good account reads as signed out."""
    codex_provider.write(_login("key-1", days=9))
    codex_provider.state(usage='503 Service Unavailable; content-type=text/plain; body=upstream failed: 401 Unauthorized')
    assert _code() == "codex_account_login_unverified"


def _set(**fields):
    return lambda proof: proof.write_text(json.dumps({**json.loads(proof.read_text()), **fields}))


@pytest.mark.parametrize("damage", [
    _set(checked_at=math.nan), _set(since=math.inf), _set(silent_since="x"), _set(accepted=None), _set(accepted=1),
    lambda proof: proof.write_text(""), lambda proof: proof.write_text("null"), lambda proof: proof.write_text("[" * 1000),
    lambda proof: proof.write_text(proof.read_text()[:-1]), lambda proof: proof.write_bytes(b"\xff"),
    lambda proof: proof.write_text(" " * 5000), lambda proof: proof.chmod(0), lambda proof: proof.chmod(0o644),
    lambda proof: (proof.unlink(), proof.symlink_to(proof.with_name("auth.json")))])
def test_a_damaged_kept_answer_means_a_new_check(codex_provider, damage):
    """Defect class: a damaged proof file raises outside the typed refusals, or counts as a proof."""
    codex_provider.write(_login("key-1", days=9))
    assert _code() is None
    damage(codex_provider.auth.with_name(codex_accounts._PROOF_FILE))
    for _ in range(2):  # the new answer replaces it
        assert _code() is None
    assert codex_provider.state()["asked"] == 2
