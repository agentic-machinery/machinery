"""Operator-approved account selection and meter arithmetic checks."""

import base64
import dataclasses
import errno
import json
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
from lu_machinery.dispatcher import admission, cli, hands_serve, placement, store, worker, write_boundary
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


DAY = 86400.0
# A stand-in for ``codex app-server``: it answers a usage request with the status the provider has, and counts a run
# that could have renewed the login. ``provider`` holds that state.
FAKE_CODEX = '''#!{python} -I
import json, os, sys
from pathlib import Path
provider = Path({provider!r})
for line in sys.stdin:
    request = json.loads(line)
    if request.get("id") != 2:
        continue
    state = json.loads(provider.read_text())
    answer = {{"error": {{"code": -32603, "message": "routing discovery failed"}}}}
    state["could_renew"] += "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in os.environ
    if request["method"] == "account/rateLimits/read":
        state["asked"] += 1
        own = Path(os.environ["CODEX_HOME"])
        state["found"] = [oct(own.stat().st_mode & 0o777), os.listdir(own)]
        (own / "logs.sqlite").write_text("acct-fixture")
        key = json.loads((own / "auth.json").read_text())["tokens"]["refresh_token"]
        usage = state.get("answers", {{}}).get(key) or [state["usage"]]
        usage = usage.pop(0)
        provider.write_text(json.dumps(state))
        text = "failed to fetch codex rate limits: GET usage failed: %s ; body=" % usage
        answer = {{"result": {{"rateLimits": {{}}}}}} if usage == "200" else {{"error": {{"message": text}}}}
    print(json.dumps({{"id": 2, **answer}}), flush=True)
'''


def _login(key, days):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time() + days * DAY)}).encode()).decode().rstrip("=")
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "2026-12-14T00:00:00Z", "tokens": {
        "id_token": f"h.{claims}.s", "access_token": f"h.{claims}.s", "refresh_token": key, "account_id": "acct-fixture"}}


@pytest.fixture
def codex_provider(tmp_path, monkeypatch):
    """Account a's home and the stand-in provider: ``write(login)`` signs in, ``state(**change)`` reads or sets it."""
    home = tmp_path / "home"
    auth = home / ".codex" / "auth.json"
    auth.parent.mkdir(parents=True)
    provider = tmp_path / "provider.json"
    provider.write_text(json.dumps({"usage": "200", "could_renew": 0, "asked": 0}))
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

    return SimpleNamespace(auth=auth, write=write, state=state)


def _placed():
    """What placement decides once a round of the Monitor has asked the provider."""
    codex_accounts.login_reports()
    codex_accounts.require_usable_codex_login("sub")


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
    monkeypatch.setattr(codex_accounts, "_incidents", {})
    monkeypatch.setattr(codex_accounts, "_unsent", [])
    monkeypatch.setattr(codex_accounts, "_seen", set())
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
    return SimpleNamespace(sent=sent, peers=peers, round=codex_accounts.alert_broken_logins)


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
    assert codex_provider.state()["asked"] == 3 and codex_provider.state()["could_renew"] == 0


def test_server_offers_a_codex_account_only_with_a_proven_login(codex_provider, monkeypatch):
    """Defect class: a server keeps offering an account whose login broke, and every placed run fails there; or its answer
    to main waits for a silent provider, and main drops the whole server."""
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    codex_provider.write(_login("key-1", days=5))
    assert "codex:sub" not in hands_serve.runnable_accounts()
    codex_accounts.login_reports()
    monkeypatch.setattr(codex_accounts, "_codex_answer", lambda *_: pytest.fail("placement waits for the provider"))
    assert "codex:sub" in hands_serve.runnable_accounts()
    codex_provider.write(_login("key-2", days=-1))
    offered = hands_serve.runnable_accounts()
    assert "codex:sub" not in offered and {"agy:a", "claude:a"} <= set(offered)


@pytest.mark.parametrize("change", [
    lambda auth: auth.chmod(0o640), lambda auth: auth.chmod(0o602), lambda auth: auth.write_text("[]"),
    lambda auth: auth.write_text("x" * 70000), lambda auth: (auth.rename(auth.with_name("o")), auth.symlink_to("o"))])
def test_a_login_that_is_not_private_or_not_a_login_is_refused_unasked(codex_provider, alerts, change):
    """Defect class: a login that others can read or change, or a broken file, is used and offered as a good one."""
    codex_provider.write(_login("key-1", days=9))
    _placed()
    change(codex_provider.auth)
    asked = codex_provider.state()["asked"]
    alerts.round()
    assert _refusal(_placed) == "codex_account_login_unreadable" and codex_provider.state()["asked"] == asked
    assert len(alerts.sent) == 1 and "codex_account_login_unreadable" in alerts.sent[0][1]


def test_an_unanswered_check_keeps_the_last_answer(codex_provider, monkeypatch):
    """Defect class: an outage of the check takes a good account out, or puts a rejected or unknown one back."""
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
    offered = lambda: (codex_accounts.login_reports(), "codex:sub" in hands_serve.runnable_accounts())[1]  # noqa: E731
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
    codex_provider.write(_login("key-4", days=-1))
    assert not offered()


def test_a_broken_login_raises_one_alert_and_a_short_outage_none(codex_provider, alerts, monkeypatch):
    """Defect class: a broken login stays silent, floods the inbox, or a short outage counts."""
    codex_provider.write(_login("key-1", days=9))
    alerts.round()
    codex_provider.state(usage="503 Service Unavailable")
    alerts.round()
    assert alerts.sent == []
    monkeypatch.setattr(codex_accounts, "_UNVERIFIED_ALERT_AFTER_S", 0.0)
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_login_unverified" in alerts.sent[0][1]
    codex_provider.state(usage="200")
    alerts.round()
    codex_provider.write(_login("key-4", days=-1))
    alerts.round()
    alerts.round()
    assert len(alerts.sent) == 2 and "codex_account_login_expired" in alerts.sent[1][1]
    assert "Codex a on server main" in alerts.sent[1][1]
    assert "key-" not in str(alerts.sent) and "acct-" not in str(alerts.sent)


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
    assert _refusal(_placed) in (
        "codex_account_login_rejected", "codex_account_login_unverified")


def test_who_waited_for_a_check_takes_its_answer(codex_provider):
    """Defect class: placement, page and Monitor each start a Codex of their own for the same question."""
    codex_provider.write(_login("key-1", days=9))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: _placed(), range(4)))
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
    row = codex_accounts.login_reports()[0]
    end = datetime.fromisoformat(row["ends_at"]).timestamp()
    assert row["code"] is None
    assert abs(end - time.time() - 9 * DAY) < 60


def test_a_check_that_waited_keeps_the_answer_for_a_newer_login(codex_provider, monkeypatch):
    """Defect class: a check that began before a sign-in writes over the new login's acceptance, and the next outage
    takes the good account out."""
    codex_provider.write(_login("key-1", days=6))
    checked = codex_accounts._checked_answer

    def signed_in_meanwhile(*args):
        monkeypatch.setattr(codex_accounts, "_checked_answer", checked)
        codex_provider.write(_login("key-2", days=9))
        _placed()
        codex_provider.state(usage="503 Service Unavailable")
        return checked(*args)

    monkeypatch.setattr(codex_accounts, "_checked_answer", signed_in_meanwhile)
    _placed()
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
    _placed()


def test_a_login_that_ends_while_the_provider_is_asked_is_not_offered(codex_provider, monkeypatch):
    """Defect class: the end is compared only before a slow check, so work is placed on a login that has ended."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    monkeypatch.setattr(codex_accounts, "LOGIN_PROOF_MAX_AGE_S", 0.0)
    codex_provider.write(_login("key-1", days=0.5))
    _placed()
    ask = codex_accounts._codex_answer

    def slow(*args):
        answer = ask(*args)
        ahead[0] = DAY
        return answer

    monkeypatch.setattr(codex_accounts, "_codex_answer", slow)
    assert _refusal(_placed) == "codex_account_login_expired"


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
        _placed()
    else:
        assert _refusal(_placed) == "codex_account_login_rejected"
    assert codex_provider.state()["asked"] == 2


def test_a_full_disk_keeps_the_provider_s_last_word(codex_provider, alerts, monkeypatch):
    """Defect class: an answer that cannot be written leaves an older acceptance in force after a rejection, or an
    outage takes a good account out."""
    def full(*_, **__):
        raise OSError(errno.ENOSPC, "full")

    codex_provider.write(_login("key-1", days=9))
    _placed()
    monkeypatch.setattr(write_boundary, "_replace_below", full)
    codex_provider.state(usage="503 Service Unavailable")
    alerts.round()
    _placed()
    assert len(alerts.sent) == 1 and "codex_account_login_unverified" in alerts.sent[0][1]
    codex_provider.state(usage="401 Unauthorized")
    alerts.round()
    assert len(alerts.sent) == 2 and "codex_account_login_rejected" in alerts.sent[1][1]
    codex_provider.state(usage="503 Service Unavailable")
    assert _refusal(_placed) == "codex_account_login_unverified"


def test_a_new_login_whose_acceptance_cannot_be_kept_is_an_alert(codex_provider, alerts, monkeypatch):
    """Defect class: the disk is full, the server stops offering a good account, and its report says all is well."""
    replace = write_boundary._replace_below
    monkeypatch.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    codex_provider.write(_login("key-1", days=9))
    alerts.round()
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_proof_unkept" in alerts.sent[0][1]
    assert _refusal(lambda: codex_accounts.require_usable_codex_login("sub")) == "codex_account_login_unverified"
    monkeypatch.setattr(write_boundary, "_replace_below", replace)
    _placed()
    monkeypatch.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    alerts.round()  # the acceptance on disk still counts, so nothing is wrong
    assert len(alerts.sent) == 1 and codex_accounts.login_reports()[0]["code"] is None


def test_a_check_has_a_codex_home_of_its_own_that_does_not_stay(codex_provider):
    """Defect class: a setting in the account's home sends the login to another address, whose answer then counts, or
    Codex's own log keeps the account id after a check, or after one that was killed."""
    codex_provider.write(_login("key-1", days=9))
    codex_provider.auth.with_name("config.toml").write_text('chatgpt_base_url = "http://127.0.0.1:9/"\n')
    noted = codex_provider.auth.with_name(codex_accounts._CHECK_DIR)
    noted.mkdir(mode=0o755)
    (noted / "left-by-a-killed-check").touch()
    usual = os.umask(0o022)
    try:
        _placed()
    finally:
        os.umask(usual)
    assert codex_provider.state()["found"] == ["0o700", ["auth.json"]] and not noted.exists()


@pytest.mark.parametrize("step", ["_ask_provider", "_codex_answer"])
def test_a_sign_in_before_codex_opens_the_login_keeps_its_own_answer(codex_provider, monkeypatch, step):
    """Defect class: Codex checks the login that a person just put there, the acceptance is noted for the old one, and
    the good new login is not offered."""
    codex_provider.write(_login("key-1", days=6))
    codex_provider.state(usage="503 x", answers={"key-2": ["200"]})
    ask = getattr(codex_accounts, step)

    def signed_in_first(*args):
        monkeypatch.setattr(codex_accounts, step, ask)
        codex_provider.write(_login("key-2", days=9))
        return ask(*args)

    monkeypatch.setattr(codex_accounts, step, signed_in_first)
    _placed()


def test_a_second_rejection_is_told_when_the_acceptance_between_could_not_be_kept(codex_provider, alerts, monkeypatch):
    """Defect class: an acceptance on a full disk looks like silence, and the next rejection counts as the first one."""
    monkeypatch.setattr(write_boundary, "_replace_below", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    for usage in ("401 x", "200", "401 x", "200"):
        codex_provider.state(usage=usage)
        alerts.round()
        ahead[0] += 600.0
    codes = [key.rsplit(":", 1)[1] for key, _ in alerts.sent]
    assert codes == ["codex_account_login_rejected", "codex_account_proof_unkept"] * 2
    assert len({key for key, _ in alerts.sent}) == 4  # Fleet Comms drops a repeated key


def test_an_outage_that_quotes_a_refusal_is_no_refusal(codex_provider):
    """Defect class: the text of a server error mentions 401, and a good account is taken out."""
    codex_provider.write(_login("key-1", days=9))
    _placed()
    codex_provider.state(usage='503 Service Unavailable; content-type=text/plain; body=upstream failed: 401 Unauthorized')
    assert _refusal(lambda: codex_accounts.codex_login_end("sub", max_age_s=0)) == "codex_account_login_unverified"
    _placed()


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
        assert _refusal(_placed) == "codex_account_login_rejected"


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


def test_one_rejection_is_one_alert_whatever_the_disk_does(codex_provider, alerts, monkeypatch):
    """Defect class: a rejection that cannot be written at first counts as another one later, or a real second one or
    that of a new login is taken for the first."""
    replace = write_boundary._replace_below

    def full(*_, **__):
        raise OSError(errno.ENOSPC, "full")

    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    for usage, disk, sent in (("401 x", full, 1), ("401 x", full, 1), ("503 x", full, 2), ("503 x", full, 2),
                              ("401 x", replace, 2), ("401 x", full, 2), ("401 x", replace, 2), ("200", full, 3),  # nobody can use that acceptance
                              ("401 x", replace, 4)):
        ahead[0] += 600.0
        if disk is full:  # what was kept is lost too
            codex_provider.auth.with_name(codex_accounts._PROOF_FILE).unlink(missing_ok=True)
        monkeypatch.setattr(write_boundary, "_replace_below", disk)
        codex_provider.state(usage=usage)
        alerts.round()
        assert len(alerts.sent) == sent
    codex_provider.write(_login("key-2", days=8))
    alerts.round()
    assert len(alerts.sent) == 5


def test_one_broken_login_is_one_alert_across_a_restart_and_a_silence(codex_provider, alerts, monkeypatch):
    """Defect class: a restarted Monitor, or a peer that was silent for a moment, repeats an alert under a new key."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    codex_provider.state(usage="401 Unauthorized")
    missing = [{"account": "b-sub", "ends_at": None, "code": "codex_account_not_logged_in", "alert": True, "version": 0}]
    for answer in (missing, None, missing):
        alerts.peers["peer-x"] = answer
        alerts.round()
        ahead[0] += 600.0
    assert len(alerts.sent) == 2
    alerts.peers.clear()
    codex_accounts._incidents.clear()
    alerts.round()
    assert len({key for key, _ in alerts.sent}) == 2  # Fleet Comms keeps one message for each key


def test_a_recovery_between_two_rounds_makes_the_next_rejection_a_new_one(codex_provider, alerts, monkeypatch):
    """Defect class: only the server itself saw that the login worked again, and the second break stays silent."""
    ahead = [0.0]
    monkeypatch.setattr(codex_accounts, "time", SimpleNamespace(time=lambda: time.time() + ahead[0]))
    codex_provider.write(_login("key-1", days=9))
    for usage, ask, sent in (("401 x", alerts.round, 1), ("401 x", alerts.round, 1), ("200", codex_accounts.login_reports, 1),
                             ("401 x", alerts.round, 2)):
        ahead[0] += 600.0
        codex_provider.state(usage=usage)
        ask()
        assert len(alerts.sent) == sent


def test_an_alert_that_could_not_be_sent_is_sent_later(codex_provider, alerts, monkeypatch):
    """Defect class: one failed message, and nobody ever hears of the broken login, above all if it works again soon."""
    publish = codex_accounts.subprocess.run
    codex_provider.write(_login("key-1", days=-1))
    monkeypatch.setattr(codex_accounts.subprocess, "run", lambda *_, **__: SimpleNamespace(returncode=1))
    alerts.round()
    alerts.round()
    codex_provider.write(_login("key-2", days=9))  # a person repaired it
    monkeypatch.setattr(codex_accounts.subprocess, "run", publish)
    alerts.round()
    alerts.round()
    assert len(alerts.sent) == 1 and "codex_account_login_expired" in alerts.sent[0][1]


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
