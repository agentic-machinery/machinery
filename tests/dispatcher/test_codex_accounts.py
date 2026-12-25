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
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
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


DAY = 86400.0
# A stand-in for ``codex app-server``: it renews the login of its CODEX_HOME with a single-use key, saves before it
# answers, and answers a usage request with the status the provider has. ``provider`` holds that state.
FAKE_CODEX = '''#!{python} -I
import json, os, sys, time
from pathlib import Path
provider = Path({provider!r}); auth = Path(os.environ["CODEX_HOME"]) / "auth.json"
for line in sys.stdin:
    request = json.loads(line)
    if request.get("id") != 2:
        continue
    state = json.loads(provider.read_text())
    login = json.loads(auth.read_text())
    answer = {{"error": {{"code": -32603, "message": "routing discovery failed"}}}}
    if request["method"] == "account/read" and request["params"]["refreshToken"]:
        if "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in os.environ and login["tokens"]["refresh_token"] not in state["used"]:
            state["used"].append(login["tokens"]["refresh_token"])
            provider.write_text(json.dumps(state))
            if "pause" in state:  # tell the test that the key is spent, then wait for it, but not for ever
                Path(state["pause"] + ".spent").touch()
                limit = time.monotonic() + 60
                while not Path(state["pause"] + ".go").exists() and time.monotonic() < limit:
                    time.sleep(0.01)
            if state["next"] is not None:
                auth.write_text(json.dumps(state["next"]))
    elif request["method"] == "account/rateLimits/read":
        state["asked"] += 1
        provider.write_text(json.dumps(state))
        text = "failed to fetch codex rate limits: GET usage failed: %s ; body=" % state["usage"]
        answer = {{"result": {{"rateLimits": {{}}}}}} if state["usage"] == "200" else {{"error": {{"message": text}}}}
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

    return SimpleNamespace(auth=auth, write=write, state=state, saved=lambda: json.loads(auth.read_text()))


def _refusal(call):
    with pytest.raises(CodexAccountRefused) as refused:
        call()
    return refused.value.code


@pytest.fixture
def alerts(codex_provider, monkeypatch):
    """Main's own round over the logins, with ``peers`` as the other servers' answers; ``sent`` is what it published."""
    sent, peers = [], {}

    def publish(argv, **options):
        sent.append((argv[argv.index("--idempotency-key") + 1], options["input"]))
        return SimpleNamespace(returncode=0)

    def ask(server, timeout):
        if peers[server] is None:
            raise placement.HandsUnreachable("peer")
        return peers[server]

    config = SimpleNamespace(servers=peers, hands=lambda server: SimpleNamespace(
        codex_logins=lambda *, timeout: ask(server, timeout)))
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: config)
    monkeypatch.setattr(codex_accounts.subprocess, "run", publish)
    monkeypatch.setattr(codex_accounts, "_alerted", set())
    monkeypatch.setattr(codex_accounts, "_broken_since", {})
    monkeypatch.setattr(codex_accounts, "_seen", set())
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
    return SimpleNamespace(sent=sent, peers=peers, round=codex_accounts.alert_broken_logins)


def test_login_is_renewed_days_ahead_and_saved_once(codex_provider):
    """Defect class: nobody renews in time, or the renewed login is not the one the next worker reads."""
    codex_provider.write(_login("key-1", days=8))
    assert codex_accounts.renew_codex_login("sub") is False
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    assert codex_accounts.renew_codex_login("sub") is True
    assert codex_provider.saved()["tokens"]["refresh_token"] == "key-2"
    assert codex_provider.auth.stat().st_mode & 0o777 == 0o600
    assert codex_accounts.renew_codex_login("sub") is False
    assert codex_provider.state()["used"] == ["key-1"]


def test_a_run_that_starts_as_another_ends_does_not_use_the_spent_key(codex_provider, monkeypatch):
    """Defect class: the login is read before the lock, or the lock goes away with its directory."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    lock = codex_accounts.fcntl.flock

    def another_run_ends_first(descriptor, how):
        monkeypatch.setattr(codex_accounts.fcntl, "flock", lock)
        assert codex_accounts.renew_codex_login("sub") is True
        assert os.fstat(descriptor).st_nlink > 0  # the same directory still carries the lock
        lock(descriptor, how)

    monkeypatch.setattr(codex_accounts.fcntl, "flock", another_run_ends_first)
    assert codex_accounts.renew_codex_login("sub") is False
    assert codex_provider.state()["used"] == ["key-1"] and codex_provider.saved()["tokens"]["refresh_token"] == "key-2"


def _ended_group():
    done = subprocess.Popen([sys.executable, "-c", ""], start_new_session=True)
    done.wait(timeout=30)
    return done.pid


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
    attempt = codex_provider.auth.parent / codex_accounts._RENEWAL_DIR / codex_accounts._ATTEMPT_FILE
    group = int(attempt.read_text().split()[1])
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_busy"
    Path(pause + ".go").touch()
    wait_until(lambda: not _runs(group), message="Codex ends")
    assert codex_accounts.renew_codex_login("sub") is True
    assert codex_provider.saved()["tokens"]["refresh_token"] == "key-2" and codex_provider.state()["used"] == ["key-1"]


def test_a_key_with_an_unknown_outcome_waits_for_the_last_day(codex_provider, alerts):
    """Defect class: a renewal that was sent and never came back is repeated, or nobody is told to sign in again."""
    codex_provider.write(_login("key-1", days=6.5))  # the provider takes the key, and no new login arrives
    for _ in range(2):
        assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_unknown"
        codex_provider.state(used=[], next=_login("key-2", days=10))  # a second use would be seen, and would work
        assert codex_provider.saved()["tokens"]["refresh_token"] == "key-1"
        alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_renewal_unknown" in alerts.sent[0][1]
    end = codex_accounts._login_end(codex_provider.auth.read_bytes())
    assert time.strftime("ends at %Y-%m-%dT%H:%M:%SZ", time.gmtime(end)) in alerts.sent[0][1]
    codex_provider.write(_login("key-1", days=0.5))
    codex_provider.state(next=None)
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_unknown"
    codex_provider.state(used=[], next=_login("key-2", days=10))
    assert codex_accounts.renew_codex_login("sub") is True


@pytest.mark.parametrize("days", [6, 0.5])
def test_an_outage_does_not_put_the_key_at_risk(codex_provider, days):
    """Defect class: the key is sent while the provider cannot be reached, so its fate is unknown."""
    codex_provider.write(_login("key-1", days=days))
    codex_provider.state(usage="503 Service Unavailable", next=_login("key-2", days=10))
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_login_unverified"
    assert codex_provider.state()["used"] == []
    codex_provider.state(usage="200")
    assert codex_accounts.renew_codex_login("sub") is True


def _record_attempt(codex_provider):
    """What a renewal of the login in use leaves when it is killed after its Codex ended."""
    record = codex_provider.auth.parent / codex_accounts._RENEWAL_DIR / codex_accounts._ATTEMPT_FILE
    record.write_text(codex_accounts._attempt_record(
        codex_accounts._key_digest(codex_provider.auth.read_bytes()), _ended_group()))
    return record


@pytest.mark.parametrize(("change", "outcome"), [
    ({"last_refresh": "2026-12-20T00:00:00Z"}, True), ({"tokens": "account_id"}, "codex_account_renewal_refused")])
def test_a_saved_renewal_survives_a_change_beside_its_key(codex_provider, change, outcome):
    """Defect class: another field of the login changes after the key was sent, so the renewal counts as foreign: it
    is removed and the spent key is sent again."""
    login = _login("key-1", days=6)
    codex_provider.write(login)
    codex_provider.state(used=["key-1"])
    left = codex_provider.auth.parent / codex_accounts._RENEWAL_DIR
    left.mkdir(mode=0o700)
    (left / "auth.json").write_text(json.dumps(_login("key-2", days=10)))
    _record_attempt(codex_provider)
    codex_provider.write({**login, **change} if "last_refresh" in change
                         else {**login, "tokens": {**login["tokens"], "account_id": "acct-damaged"}})
    if outcome is True:
        assert codex_accounts.renew_codex_login("sub") is True and codex_provider.saved()["tokens"]["refresh_token"] == "key-2"
    else:
        assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == outcome and (left / "auth.json").exists()
    assert codex_provider.state()["used"] == ["key-1"]


@pytest.mark.parametrize(("days", "name"), [(6, "attempt"), (0.5, "attempt"), (0.5, "auth.json")])
def test_a_saved_renewal_survives_a_read_error(codex_provider, days, name):
    """Defect class: a file that cannot be read counts as absent, so the only valid login is deleted."""
    codex_provider.write(_login("key-1", days=days))
    codex_provider.state(used=["key-1"])
    left = codex_provider.auth.parent / codex_accounts._RENEWAL_DIR
    left.mkdir(mode=0o700)
    (left / "auth.json").write_text(json.dumps(_login("key-2", days=10)))
    _record_attempt(codex_provider)
    (left / name).chmod(0)
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_failed"
    (left / name).chmod(0o600)
    assert codex_accounts.renew_codex_login("sub") is True
    assert codex_provider.saved()["tokens"]["refresh_token"] == "key-2" and codex_provider.state()["used"] == ["key-1"]


@pytest.mark.parametrize("damage", [
    lambda text: "", lambda text: text[1:], lambda text: text[64:], lambda text: text[:-1], lambda text: text.split()[0],
    lambda text: ("1" if text[0] == "0" else "0") + text[1:],
    lambda text: text.replace(" ", " 1", 1), lambda text: text.replace(" ", " -", 1), lambda text: "\u00e9" + text])
def test_a_damaged_record_stops_the_renewal_and_keeps_what_was_saved(codex_provider, damage):
    """Defect class: a damaged record counts as one for another login or process, so the saved renewal is removed."""
    codex_provider.write(_login("key-1", days=6))
    left = codex_provider.auth.parent / codex_accounts._RENEWAL_DIR
    left.mkdir(mode=0o700)
    (left / "auth.json").write_text(json.dumps(_login("key-2", days=10)))
    record = _record_attempt(codex_provider)
    record.write_text(damage(record.read_text()))
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_failed"
    assert (left / "auth.json").exists() and codex_provider.state()["used"] == []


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
        assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_failed"
    assert codex_provider.state()["used"] == [] and codex_accounts.renew_codex_login("sub") is True


def test_a_sign_in_during_a_renewal_wins(codex_provider, monkeypatch):
    """Defect class: the renewal of the old login replaces the one a person has just made, at once or at the next run."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=_login("key-2", days=10))
    ask = codex_accounts._codex_answer

    def sign_in_meanwhile(home, method, params, **options):
        answer = ask(home, method, params, **options)
        if method == "account/read":
            codex_provider.write(_login("key-person", days=5))
        return answer

    monkeypatch.setattr(codex_accounts, "_codex_answer", sign_in_meanwhile)
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_login_changed"
    assert codex_provider.saved()["tokens"]["refresh_token"] == "key-person"
    monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
    codex_provider.state(next=_login("key-3", days=10))
    assert codex_accounts.renew_codex_login("sub") is True  # renews the person's login, not the one left before
    assert codex_provider.state()["used"] == ["key-1", "key-person"]
    assert codex_provider.saved()["tokens"]["refresh_token"] == "key-3"


@pytest.mark.parametrize("change", [{"account": "acct-other"}, {"drop": "id_token"}, {"empty": "refresh_token"}])
def test_a_renewal_of_another_shape_is_refused_and_kept(codex_provider, change):
    """Defect class: another account's or a stripped login replaces the good one, or the only new login is deleted."""
    other = _login("key-2", days=10, account=change.get("account", "acct-fixture"))
    other["tokens"].pop(change.get("drop"), None)
    if "empty" in change:
        other["tokens"][change["empty"]] = ""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(next=other)
    for _ in range(2):  # the second run must neither overwrite nor adopt it
        assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_refused"
        assert codex_provider.saved()["tokens"]["refresh_token"] == "key-1"
        kept = codex_provider.auth.parent / codex_accounts._RENEWAL_DIR / "auth.json"
        assert json.loads(kept.read_text()) == other
        report = codex_accounts.login_reports()[0]
        assert (report["code"], report["alert"]) == ("codex_account_renewal_refused", True)


def test_only_a_login_the_provider_accepts_is_proven(codex_provider):
    """Defect class: a login file is taken for a login (``codex login status``), or a check spends the renewal key."""
    end = lambda **options: codex_accounts.codex_login_end("sub", **options)  # noqa: E731
    assert _refusal(end) == "codex_account_not_logged_in"
    codex_provider.write(_login("key-1", days=-1))
    assert _refusal(end) == "codex_account_login_expired"
    codex_provider.write(_login("key-2", days=5))
    codex_provider.state(usage="503 Service Unavailable")
    assert _refusal(end) == "codex_account_login_unverified"
    codex_provider.state(usage="401 Unauthorized")
    assert _refusal(end) == "codex_account_login_unverified"  # the kept answer
    assert _refusal(lambda: end(max_age_s=0)) == "codex_account_login_rejected"
    codex_provider.state(usage="200")
    codex_provider.write(_login("key-3", days=9))  # a new sign-in is checked at once
    assert abs(end().timestamp() - time.time() - 9 * DAY) < 60
    assert codex_provider.state()["asked"] == 3 and codex_provider.state()["used"] == []


def test_server_offers_a_codex_account_only_with_a_proven_login(codex_provider, monkeypatch):
    """Defect class: a server keeps offering an account whose login broke, and every placed run fails there."""
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    codex_provider.write(_login("key-1", days=5))
    assert "codex:sub" in hands_serve.runnable_accounts()
    codex_provider.write(_login("key-2", days=-1))
    offered = hands_serve.runnable_accounts()
    assert "codex:sub" not in offered and {"agy:a", "claude:a"} <= set(offered)


def test_an_unanswered_check_keeps_the_last_answer(codex_provider, monkeypatch):
    """Defect class: an outage of the check takes a good account out, or puts a rejected or unknown one back."""
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
    offered = lambda: "codex:sub" in hands_serve.runnable_accounts()  # noqa: E731
    outage, rejected = {"usage": "503 Service Unavailable"}, {"usage": "401 Unauthorized"}
    codex_provider.write(_login("key-1", days=9))
    codex_provider.state(**outage)
    assert not offered() and not offered()  # never accepted yet, however often it is asked
    codex_provider.state(usage="200")
    assert offered()
    codex_provider.state(**outage)
    assert offered() and offered()
    assert _refusal(lambda: codex_accounts.codex_login_end("sub")) == "codex_account_login_unverified"
    codex_provider.state(**rejected)
    assert not offered()
    codex_provider.state(**outage)
    assert not offered()
    codex_provider.write(_login("key-2", days=6))
    codex_provider.state(usage="200", next=_login("key-3", days=10))
    assert codex_accounts.renew_codex_login("sub") is True
    codex_provider.state(**outage)
    assert offered()  # the provider issued it a moment ago
    codex_provider.write(_login("key-4", days=-1))
    assert not offered()


def test_a_broken_login_raises_one_alert_and_a_short_outage_none(codex_provider, alerts, monkeypatch, capsys):
    """Defect class: a broken login stays silent when no timer runs, floods the inbox, or a short outage counts."""
    codex_provider.write(_login("key-1", days=9))
    alerts.round()
    codex_provider.state(usage="503 Service Unavailable")
    alerts.round()
    assert alerts.sent == []
    monkeypatch.setattr(codex_accounts, "_UNVERIFIED_ALERT_AFTER_S", 0.0)
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_login_unverified" in alerts.sent[0][1]
    codex_provider.state(usage="200")
    assert codex_accounts.main(["renew"]) == 0
    codex_provider.write(_login("key-2", days=6.5))  # due for a renewal, and there is time
    alerts.round()
    assert len(alerts.sent) == 1
    codex_provider.write(_login("key-3", days=5.5))  # nobody renewed it for more than a day
    alerts.round()
    codex_provider.write(_login("key-4", days=-1))
    alerts.round()
    alerts.round()
    assert ["codex_account_renewal_failed" in alerts.sent[1][1], "codex_account_login_expired" in alerts.sent[2][1],
            len(alerts.sent)] == [True, True, 3]
    assert "Codex a on server main" in alerts.sent[2][1]
    printed = capsys.readouterr().out + str(alerts.sent)
    assert "key-" not in printed and "acct-" not in printed


def test_main_raises_the_alert_of_a_peer(codex_provider, alerts, monkeypatch):
    """Defect class: a login breaks on a peer, which cannot send a message itself, or a silent peer goes unnoticed."""
    codex_provider.write(_login("key-1", days=9))
    broken = {"account": "b-sub", "ends_at": None, "code": "codex_account_login_rejected", "alert": True, "version": 7}
    alerts.peers.update({"peer-w": None, "peer-x": [{**broken, "account": "sub", "alert": False}, broken]})
    alerts.round()
    alerts.round()
    [(key, text)] = alerts.sent
    assert key == "codex-login:peer-x:b-sub:7:codex_account_login_rejected" and "Codex b on server peer-x" in text
    monkeypatch.setattr(codex_accounts, "_UNVERIFIED_ALERT_AFTER_S", 0.0)  # the silence lasts
    alerts.round()
    alerts.round()
    assert len(alerts.sent) == 2 and "server peer-w" in alerts.sent[1][1]


@pytest.mark.parametrize("full_disk", [False, True])
def test_checks_of_one_login_never_overlap(codex_provider, monkeypatch, full_disk):
    """Defect class: a check that was accepted before a rejection ends after it and puts the rejected account back."""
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
        first = pool.submit(codex_accounts.codex_login_end, "sub", max_age_s=0)
        assert asked.wait(20)
        monkeypatch.setattr(codex_accounts, "_codex_answer", refused_later)
        second = pool.submit(_refusal, lambda: codex_accounts.codex_login_end("sub", max_age_s=0))
        assert not wait([second], timeout=0.3).done  # it waits for the first
        go.set()
        first.result(20)
        assert second.result(20) == "codex_account_login_rejected"
    monkeypatch.setattr(write_boundary, "_replace_below", replace)
    monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
    codex_provider.state(usage="503 Service Unavailable")
    assert _refusal(lambda: codex_accounts.require_usable_codex_login("sub")) in (
        "codex_account_login_rejected", "codex_account_login_unverified")


def test_who_waited_for_a_check_takes_its_answer(codex_provider):
    """Defect class: servers, timer and Monitor each start a Codex of their own for the same question."""
    codex_provider.write(_login("key-1", days=9))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: codex_accounts.require_usable_codex_login("sub"), range(4)))
    assert codex_provider.state()["asked"] == 1


def test_a_report_is_about_one_login_only(codex_provider, alerts, monkeypatch):
    """Defect class: the timer replaces a late login during a report, which then warns of the old one under the new
    one's name, so the warning is missing when the new one is late itself."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=5.5))
    ask = codex_accounts._codex_answer

    def replaced_meanwhile(*args, **options):
        monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
        codex_provider.write(_login("key-2", days=10))
        return ask(*args, **options)

    monkeypatch.setattr(codex_accounts, "_codex_answer", replaced_meanwhile)
    alerts.round()
    assert alerts.sent == []
    ahead[0] = 4.5 * DAY
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_renewal_failed" in alerts.sent[0][1]


@pytest.mark.parametrize(("usage", "offered"), [("200", True), ("401 Unauthorized", False)])
def test_an_answer_never_counts_for_a_login_that_came_later(codex_provider, monkeypatch, usage, offered):
    """Defect class: a person signs in during a check, and the answer for the old login admits or refuses the new one."""
    codex_provider.write(_login("key-1", days=9))
    codex_provider.state(usage="200" if not offered else "401 Unauthorized")
    ask = codex_accounts._codex_answer

    def replaced_meanwhile(*args, **options):
        answer = ask(*args, **options)
        monkeypatch.setattr(codex_accounts, "_codex_answer", ask)
        codex_provider.write(_login("key-person", days=8))
        codex_provider.state(usage=usage)
        return answer

    monkeypatch.setattr(codex_accounts, "_codex_answer", replaced_meanwhile)
    if offered:
        codex_accounts.require_usable_codex_login("sub")
    else:
        assert _refusal(lambda: codex_accounts.require_usable_codex_login("sub")) == "codex_account_login_rejected"
    assert codex_provider.state()["asked"] == 2


def test_a_full_disk_keeps_the_provider_s_last_word(codex_provider, alerts, monkeypatch):
    """Defect class: an answer that cannot be written leaves an older acceptance in force after a rejection, or an
    outage takes a good account out."""
    def full(*_, **__):
        raise OSError(errno.ENOSPC, "full")

    codex_provider.write(_login("key-1", days=9))
    codex_accounts.require_usable_codex_login("sub")
    monkeypatch.setattr(write_boundary, "_replace_below", full)
    codex_provider.state(usage="503 Service Unavailable")
    alerts.round()
    codex_accounts.require_usable_codex_login("sub")
    assert len(alerts.sent) == 1 and "codex_account_login_unverified" in alerts.sent[0][1]
    codex_provider.state(usage="401 Unauthorized")
    alerts.round()
    assert len(alerts.sent) == 2 and "codex_account_login_rejected" in alerts.sent[1][1]
    codex_provider.state(usage="503 Service Unavailable")
    assert _refusal(lambda: codex_accounts.require_usable_codex_login("sub")) == "codex_account_login_unverified"


def test_an_outage_that_quotes_a_refusal_is_no_refusal(codex_provider):
    """Defect class: the text of a server error mentions 401, and a good account is taken out."""
    codex_provider.write(_login("key-1", days=9))
    codex_accounts.require_usable_codex_login("sub")
    codex_provider.state(usage='503 Service Unavailable; content-type=text/plain; body=upstream failed: 401 Unauthorized')
    assert _refusal(lambda: codex_accounts.codex_login_end("sub", max_age_s=0)) == "codex_account_login_unverified"
    codex_accounts.require_usable_codex_login("sub")


def test_an_outage_after_a_rejection_is_an_alert_of_its_own(codex_provider, alerts, monkeypatch):
    """Defect class: a known rejection hides that the check gets no answer any more."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    for usage, minutes, sent in (("401 x", 0, 1), ("503 x", 1, 1), ("503 x", 20, 1), ("503 x", 20, 2), ("503 x", 20, 2),
                                 ("401 x", 1, 2), ("503 x", 1, 2), ("503 x", 40, 3)):
        ahead[0] += minutes * 60.0
        codex_provider.state(usage=usage)
        alerts.round()
        assert len(alerts.sent) == sent
        assert _refusal(lambda: codex_accounts.require_usable_codex_login("sub")) == "codex_account_login_rejected"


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
    codex_accounts.codex_login_end("sub")
    damage(codex_provider.auth.with_name(codex_accounts._PROOF_FILE))
    for _ in range(2):  # the new answer replaces it
        codex_accounts.codex_login_end("sub")
    assert codex_provider.state()["asked"] == 2


def test_two_problems_of_one_login_are_two_alerts(codex_provider, alerts):
    """Defect class: a check without an answer hides that a renewal has an unknown outcome."""
    codex_provider.write(_login("key-1", days=6.5))
    assert _refusal(lambda: codex_accounts.renew_codex_login("sub")) == "codex_account_renewal_unknown"
    codex_provider.state(usage="503 Service Unavailable")
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_renewal_unknown" in alerts.sent[0][1]


def test_a_login_that_goes_missing_twice_is_two_alerts(codex_provider, alerts, monkeypatch):
    """Defect class: without a file there is nothing to tell two losses apart, so the second one is silent."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    for losses in (1, 2):
        codex_provider.write(_login("key-1", days=9))
        alerts.round()
        codex_provider.auth.unlink()
        for _ in range(2):
            ahead[0] += 600.0
            alerts.round()
        assert len({key for key, _ in alerts.sent}) == len(alerts.sent) == losses


def test_each_outage_raises_its_own_alert(codex_provider, alerts, monkeypatch):
    """Defect class: after one outage, a later one on the same login stays silent."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    for usage, alerted in (("503 x", 1), ("200", 1), ("503 x", 2), ("401 x", 3), ("200", 3), ("401 x", 4)):
        codex_provider.state(usage=usage)
        for _ in range(3):
            ahead[0] += codex_accounts._UNVERIFIED_ALERT_AFTER_S
            alerts.round()
        assert len(alerts.sent) == alerted


def test_each_long_silence_of_a_peer_is_one_alert(codex_provider, alerts, monkeypatch):
    """Defect class: the clock of a silence starts again at every question, so a server that is gone stays unnoticed."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    for alerted in (1, 2):
        alerts.peers["peer-w"] = None
        for minutes, sent in ((0, alerted - 1), (20, alerted - 1), (20, alerted), (20, alerted)):
            ahead[0] += minutes * 60.0
            alerts.round()
            assert len(alerts.sent) == sent
        alerts.peers["peer-w"] = []
        ahead[0] += 60.0
        alerts.round()


def test_a_missing_account_is_an_alert_only_where_it_was_expected(codex_provider, alerts, monkeypatch, tmp_path):
    """Defect class: a server that never had an account raises an alert for it, or one that lost its account none."""
    codes = lambda: [row["code"] for row in codex_accounts.login_reports()]  # noqa: E731
    codex_provider.write(_login("key-1", days=9))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(tmp_path / "none.json"))  # only the default account
    alerts.round()
    assert alerts.sent == [] and codes() == [None, "codex_account_unbound"]
    codex_provider.auth.parent.rename(tmp_path / "gone")
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_not_logged_in" in alerts.sent[0][1]
    monkeypatch.setenv("PATH", "/nonexistent")  # no Codex either: such a server never had the account
    monkeypatch.setattr(codex_accounts, "_seen", set())
    alerts.round()
    assert len(alerts.sent) == 1 and codes() == ["codex_account_unbound"] * 2


def test_a_peer_that_loses_a_bound_account_is_an_alert(codex_provider, alerts):
    """Defect class: the binding of a working account disappears, and the server just stops naming it."""
    codex_provider.write(_login("key-1", days=9))
    bound = {"account": "b-sub", "ends_at": "2030-01-01T00:00:00Z", "code": None, "alert": False, "version": 0}
    gone = {**bound, "ends_at": None, "code": "codex_account_unbound"}
    alerts.peers["peer-x"] = [gone]
    alerts.round()
    alerts.peers["peer-x"] = [bound]
    alerts.round()
    assert alerts.sent == []
    alerts.peers["peer-x"] = [gone]
    alerts.round()
    assert len(alerts.sent) == 1 and "Codex b on server peer-x" in alerts.sent[0][1]
