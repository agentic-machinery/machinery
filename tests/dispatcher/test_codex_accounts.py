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
from lu_machinery.dispatcher import admission, cli, store, worker, write_boundary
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
    assert codex_provider.state()["asked"] == 3 and codex_provider.state()["could_renew"] == 0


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
    assert _code() is None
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
