"""Two AGY (Gemini) accounts: per-account choice, per-account pool keys, and the one-account no-change rule.

Defect classes these tests fail on: an account-b run that silently uses account a's login or meter
(cross-account attribution), a single-account fleet whose records, pools or argv change (AC-03), and a
binding that is accepted although it is shared, public, linked or missing its login (fail-open binding).
"""

import dataclasses
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime import agy_accounts, model_pause
from lu_machinery.agent_runtime import usage as usage_mod
from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused
from lu_machinery.api import model_stats_rows, planning, runtime_router, state_router, subscription_usage, subscriptions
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
    """A bound account-b home inside the user's HOME, holding a private login (fixture bytes, never a real one)."""
    (tmp_path / "home-a").mkdir()
    home = tmp_path / "home-a" / "agy-b"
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
    for name in _AUTH:
        monkeypatch.delenv(name, raising=False)
    # The routing budget is a fixture: no pool is held unless a case says so (never the live Monitor).
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {}})
    return home


def _spec(tmp_path, **changes):
    spec = TaskSpec("agy-account", "agy", GEMINI, "high", "read-only", tmp_path,
                    tmp_path / "prompt", tmp_path / "result")
    return dataclasses.replace(spec, **changes)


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
    assert agy_accounts.bound_login_files() == []
    assert "AGY_APP_DATA_DIR" not in child_env(spec) and agy_accounts.ACCOUNTS_FILE_ENV not in child_env(spec)
    assert dispatch_admission.subscription_meter("agy", model=GEMINI) == "agy:gemini"
    assert dispatch_admission.subscription_meter("agy", model="claude-opus-5-5-high") == "agy:claude_gpt"
    assert state_router._in_flight_pool_key("agy", {"model": GEMINI}, None) == "agy:gemini"
    assert "AGY b Gemini" not in subscriptions.active_pool_ids()
    assert subscriptions.active_pool_ids() == {
        account: pool for account, pool in subscriptions.POOL_IDS.items()
        if pool not in {"agy:gemini:b", "agy:claude_gpt:b"}}
    assert runtime_router.routing_pools() == runtime_router.ROUTING_POOLS
    assert subscription_usage.subscription_refresh_keys() == subscription_usage.SUBSCRIPTION_REFRESH_KEYS
    assert state_router._agy_account_rows(current_time=datetime.now(UTC), usage_dir=None, is_stale=False,
                                          in_flight={}, fresh_probe=None) is None
    # The pace file's AGY routes apply only to a two-account fleet: account a keeps its meter reset.
    statuses = subscriptions.pool_statuses({"providers": []}, plans={}, config=subscriptions.read_pace_config())
    assert set(statuses) == set(subscriptions.active_pool_ids().values())
    assert statuses["agy:gemini"]["route"] is None and statuses["agy:gemini"]["target_model"] is None


def test_configured_agy_alias_requires_a_distinct_private_home(account_b, tmp_path, monkeypatch):
    """A new label must reach its own login, pool and canary, even with an explicit environment."""
    override = tmp_path / "agent_defaults.yaml"
    override.write_text("""accounts:
  agy:
    bound_accounts: [b, account-x]
    aliases: {extra: account-x}
    default: extra
""")
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    binding = Path(os.environ[agy_accounts.ACCOUNTS_FILE_ENV])
    data = json.loads(binding.read_text())
    with pytest.raises(AgyAccountRefused, match="agy_account_unbound"):
        agy_accounts.agy_account_env("account-x", os.environ)
    data["accounts"]["account-x"] = {"agy_home": str(account_b)}
    binding.write_text(json.dumps(data))
    assert account_b.joinpath(*agy_accounts.LOGIN_PARTS) in agy_accounts.bound_login_files()
    with pytest.raises(AgyAccountRefused, match="agy_account_binding_invalid"):
        agy_accounts.agy_account_env("extra", os.environ)
    home = account_b.parent / "extra"
    home.mkdir(mode=0o700)
    data["accounts"]["account-x"] = {"agy_home": str(home)}
    binding.write_text(json.dumps(data))
    with pytest.raises(AgyAccountRefused, match="agy_account_not_logged_in"):
        agy_accounts.agy_account_env("extra", os.environ)
    login = home.joinpath(*agy_accounts.LOGIN_PARTS)
    login.parent.mkdir(parents=True)
    login.write_bytes(b"fixture-login-x")
    login.chmod(0o600)
    assert admission.agy_account("agy", None, mode="read-only", model=GEMINI) == {"agy_account": "account-x"}
    assert agy_accounts.agy_pool("extra", GEMINI) == "agy:gemini:account-x"
    assert agy_accounts.agy_account_of_record({"agy_account": "account-x"}) == "account-x"
    env = dict(os.environ)
    monkeypatch.delenv("LU_CONFIG_DIR")
    assert agy_accounts.agy_account_env("extra", env)["HOME"] == str(home)
    assert login in agy_accounts.bound_login_files(env)
    assert "account-x" in agy_accounts.configured_agy_accounts(env)
    binding.unlink()
    with pytest.raises(AgyAccountRefused, match="agy_account_binding_missing"):
        agy_accounts.agy_account_env("account-x", env)
    override.unlink()
    with pytest.raises(AgyAccountRefused, match="agy_account_unknown"):
        agy_accounts.agy_account_home("account-x", env)


def test_a_missing_login_is_told_apart_from_an_account_that_is_not_here(account_b, monkeypatch):
    """Defect class (#2942): a server that never ran AGY reports a lost login, or a lost login reads as no account."""
    def code(label):
        with pytest.raises(AgyAccountRefused) as refused:
            agy_accounts.agy_login_home(label)
        assert refused.value.code in agy_accounts.AGY_LOGIN_CODES
        return refused.value.code

    assert code("a") == "agy_account_unbound" and agy_accounts.agy_login_home("b") == account_b
    login = Path(os.environ["HOME"]).joinpath(*agy_accounts.LOGIN_PARTS)
    login.parent.mkdir(parents=True)
    account_b.joinpath(*agy_accounts.LOGIN_PARTS).unlink()
    assert (code("a"), code("b")) == ("agy_account_not_logged_in", "agy_account_not_logged_in")
    login.write_bytes(b"fixture-login-a")
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    assert agy_accounts.agy_login_home("a") == Path(os.environ["HOME"]) and code("b") == "agy_account_binding_missing"
    monkeypatch.setattr(agy_accounts, "default_state_projected", lambda environ=None: True)
    assert code("a") == "agy_account_projected_state"  # here a's path shows b's login


def test_account_b_is_chosen_recorded_and_launched_on_its_own_login(account_b, tmp_path, monkeypatch,
                                                                       configured_roots):  # noqa: F811
    """AC-01: a dispatch names either account; the record and the sandbox use that account's login."""
    assert agy_accounts.configured_agy_accounts() == ("a", "b")
    assert admission.agy_account("agy", "b", mode="read-only", model=GEMINI) == {"agy_account": "b"}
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
    # The login stays out of every write-boundary view: its canary proves this path absent.
    assert agy_accounts.bound_login_files() == [account_b.joinpath(*agy_accounts.LOGIN_PARTS)]
    # b also runs native writes and Claude/GPT models.
    assert admission.agy_account("agy", "b", mode="workspace-write", model=GEMINI) == {"agy_account": "b"}
    assert admission.agy_account("agy", "b", mode="read-only", model="claude-opus-5-5-high") == {"agy_account": "b"}
    # b also takes formal reviews in the read-only sandbox, which copies b's login as for any read-only run (#2451).
    assert admission.agy_account("agy", "b", mode="read-only", model=GEMINI, review=True) == {"agy_account": "b"}
    # A native write on b runs AGY on b's own state, projected over the user's own: a's login and b's home are out
    # of view, and a token refresh (a new file renamed over the old) lands in b's own login, never in a's.
    a_state = Path(os.environ["HOME"], ".gemini", "antigravity-cli")
    a_state.mkdir(parents=True)
    (a_state / "antigravity-oauth-token").write_bytes(b"fixture-login-a")
    script = ('umask 077; cat "$HOME/.gemini/antigravity-cli/antigravity-oauth-token"; ls -A "$1"; '
              'printf refreshed > "$HOME/.gemini/antigravity-cli/next" && '
              'mv "$HOME/.gemini/antigravity-cli/next" "$HOME/.gemini/antigravity-cli/antigravity-oauth-token"')
    write_argv = agy_sandbox.account_write_launcher(spec, ["/bin/sh", "-c", script, "sh", str(account_b)])
    write_argv[0] = sys.executable
    run = subprocess.run(write_argv, env=dict(os.environ), capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout == "fixture-login-b" and "agy_account_projection: verified" in run.stderr
    assert agy_accounts.read_agy_account_login("b") == b"refreshed"
    assert (a_state / "antigravity-oauth-token").read_bytes() == b"fixture-login-a"
    # An ambient AGY key would run the write on another login: the launcher refuses before AGY starts.
    run = subprocess.run(write_argv, env={**os.environ, "GEMINI_API_KEY": "fixture-key"}, capture_output=True,
                         text=True, timeout=120, check=False)
    assert run.returncode == agy_sandbox.REFUSED and "agy_account_ambient_conflict" in run.stderr
    assert agy_accounts.read_agy_account_login("b") == b"refreshed"
    # Inside that projection the user's own AGY path holds b's login, so no account a AGY launch starts there: not
    # a's login staged (a review home, a bound attempt), an account a dispatch, a runner session or model check
    # (AgyAdapter), the bridge (ACP ask-agy, send-agy-ui) or a's /usage reading. Outside it, a is not refused; an
    # unreadable mount table cannot rule a projection out and counts as one.
    probe = ("import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
             "from lu_machinery.agent_runtime import agy_accounts, review_mcp\n"
             "from lu_machinery.agent_runtime.adapters.acpx import AcpxAgyShadowAdapter\n"
             "from lu_machinery.agent_runtime.adapters.agy import AgyAdapter\n"
             "from lu_machinery.ai_agent_bridge import _ui_agy\n"
             "from lu_machinery.api import subscription_usage\n"
             "from lu_machinery.dispatcher import admission\n"
             "print(agy_accounts.default_state_projected())\n"
             "for launch in (lambda: review_mcp.prepare_agy_permission_home(sys.argv[2]),\n"
             "               lambda: admission.agy_account('agy', None, mode='read-only', model=sys.argv[3]),\n"
             "               lambda: AgyAdapter().build_invocation(prompt='x', mode='danger', cwd=Path('.'),\n"
             "                   model=None, task_id=None, session_id=None, tool_config=None),\n"
             "               lambda: AcpxAgyShadowAdapter()._custom_agent_command(Path('.')),\n"
             "               lambda: _ui_agy.send(None, 'x')):\n"
             "    try: launch()\n"
             "    except ValueError as exc: print(str(exc).rsplit(' ', 1)[-1])\n"
             "    else: print('launched')\n"
             "print(subscription_usage._probe_antigravity_native(timeout_s=1)['error_code'])")
    repo = str(Path(agy_sandbox.__file__).resolve().parents[2])
    probe_argv = agy_sandbox.account_write_launcher(
        spec, [sys.executable, "-c", probe, repo, str(tmp_path / "review-home"), GEMINI])
    probe_argv[0] = sys.executable
    run = subprocess.run(probe_argv, env=dict(os.environ), capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout.split() == ["True", *["agy_account_projected_state"] * 5, "AGY_ACCOUNT_PROJECTED_STATE"]
    assert not (tmp_path / "review-home").exists()
    assert agy_accounts.default_state_projected() is False

    def unreadable(*_args, **_kwargs):
        raise PermissionError("fixture")

    monkeypatch.setattr(agy_accounts, "open", unreadable, raising=False)
    assert agy_accounts.default_state_projected() is True


def test_bound_review_attempt_on_b_stages_only_b_login(account_b, tmp_path, monkeypatch):
    """Defect class: a bound review attempt recorded on account b runs on account a's login (cross-account
    attribution), or an unknown label falls back to a's login instead of refusing (#2451)."""
    from lu_machinery.agent_runtime import attempt_boundary
    from lu_machinery.dispatcher import review_attempt
    from lu_machinery.review.isolation import ReviewIsolationError

    a_state = Path(os.environ["HOME"], ".gemini", "antigravity-cli")
    a_state.mkdir(parents=True)
    (a_state / "antigravity-oauth-token").write_bytes(b"fixture-login-a")
    record = {"run_nonce": "n"}
    route = review_attempt._route(_spec(tmp_path, agy_account="b"), record)
    assert route[attempt_boundary.AGY_ACCOUNT_KEY] == "b"
    assert attempt_boundary._agy_attempt_login(route[attempt_boundary.AGY_ACCOUNT_KEY]) == b"fixture-login-b"
    route_a = review_attempt._route(_spec(tmp_path, agy_account="a"), record)
    assert attempt_boundary._agy_attempt_login(route_a[attempt_boundary.AGY_ACCOUNT_KEY]) == b"fixture-login-a"
    assert attempt_boundary.AGY_ACCOUNT_KEY not in review_attempt._route(_spec(tmp_path), record)
    assert attempt_boundary._agy_attempt_login(None) == b"fixture-login-a"
    with pytest.raises(ReviewIsolationError, match="attempt_agy_account_unknown"):
        attempt_boundary._agy_attempt_login("c")
    (account_b / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").unlink()
    with pytest.raises(ReviewIsolationError, match="attempt_agy_account_not_logged_in"):
        attempt_boundary._agy_attempt_login("b")


@pytest.mark.parametrize(("change", "code"), [
    ("unsupported_mode", "agy_account_mode_unsupported"),
    ("review_write", "agy_account_review_unsupported"),
    ("home_outside_home", "agy_account_home_outside_home"),
    ("pool_held", "agy_account_pool_held"),
    ("other_seat", "agy_account_seat_unsupported"),
    ("ambient_key", "agy_account_ambient_conflict"),
    ("no_login", "agy_account_not_logged_in"),
    ("linked_login", "agy_account_login_not_private"),
    ("public_login", "agy_account_login_not_private"),
    ("public_home", "agy_account_home_not_private"),
    ("home_is_default", "agy_account_binding_is_default"),
    ("unknown_label", "agy_account_unknown"),
    ("extra_key", "agy_account_binding_invalid"),
    ("relative_override", "agy_account_binding_relative"),
])
def test_account_b_refuses_fail_closed(account_b, tmp_path, monkeypatch, change, code):
    """Every unusable binding or request refuses typed before any task exists; nothing falls back to a."""
    login = account_b / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    agent, label, mode, model, review = "agy", "b", "read-only", GEMINI, False
    if change == "unsupported_mode":
        mode = "unknown"
    elif change == "review_write":  # a review on b runs only in the read-only sandbox, never the write projection
        review, mode = True, "workspace-write"
    elif change == "pool_held":  # b's bound drain plan closes its pool: a pinned read-only run waits too
        monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {
            "agy:gemini": {"conserve": False}, "agy:gemini:b": {"conserve": True}}})
    elif change == "home_outside_home":
        (tmp_path / "home-elsewhere").mkdir()
        monkeypatch.setenv("HOME", str(tmp_path / "home-elsewhere"))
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
    elif change == "relative_override":  # resolved from this process's cwd it would be a valid binding
        monkeypatch.chdir(Path(os.environ["LU_AGY_ACCOUNTS_FILE"]).parent)
        monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", Path(os.environ["LU_AGY_ACCOUNTS_FILE"]).name)
        assert agy_accounts.agy_accounts_configured() and agy_accounts.bound_login_files() == []
    with pytest.raises(AgyAccountRefused, match=code):
        admission.agy_account(agent, label, mode=mode, model=model, review=review)
    if agent == "agy" and change in {"review", "pool_held"}:
        # Paced choice applies the same refusal: b is never picked for work it cannot run.
        record = {"mode": mode, "model": model, **({"pr": 1, "risk": "high"} if review else {})}
        assert code in (admission.account_refusal(agent, model, label, record) or "")


def test_neon_turn_cannot_take_b_from_pace_or_configuration(account_b, monkeypatch, tmp_path):
    """Only an explicit pin can move a turn to b, even if pace or a runtime override favors b."""
    from lu_machinery.config_layer import CONFIG_DIR_ENV

    monkeypatch.setattr(pool_selector, "read_budget", lambda: {
        "generated_at": datetime.now(UTC).isoformat(), "pools": {"agy:gemini:b": {
            "route": {"agent": "agy", "account": "b"}, "status": "cool", "pace_deficit_pct_per_hour": 5.0,
            "target_model": GEMINI}}})
    args = cli.build_parser().parse_args(["dispatch", "--agent", "agy", "--model", GEMINI, "--mode", "orchestrator"])
    args.mode = "workspace-write"  # normalized before choice
    choice = cli.choose_account(args, "agy", "orchestrator")
    assert choice["chosen"] == "a" and "agy_account_mode_unsupported" in choice["candidates"]["b"]["excluded"]
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    (tmp_path / "agent_defaults.yaml").write_text("accounts:\n  agy:\n    default: b\n")
    with pytest.raises(AgyAccountRefused, match="agy_account_mode_unsupported"):
        admission.agy_account("agy", None, mode="orchestrator", model=GEMINI)


@pytest.mark.parametrize(("change", "code"), [
    ("other_model", "agy_account_mode_unsupported"),
    ("other_provider", "agy_account_mode_unsupported"),
    ("review", "agy_account_review_unsupported"),
    ("missing", "agy_account_binding_missing"),
    ("duplicate", "agy_account_binding_invalid"),
    ("projected", "agy_account_projected_state"),
    ("unavailable", "agy_account_write_unavailable"),
    ("held", "agy_account_pool_held"),
])
def test_neon_turn_pin_cannot_bypass_account_gates(account_b, monkeypatch, change, code):
    """A pinned turn must fail closed on ambiguous binding, unsafe nesting or unavailable capacity."""
    binding = Path(os.environ[agy_accounts.ACCOUNTS_FILE_ENV])
    if change == "missing":
        binding.unlink()
    elif change == "duplicate":
        entry = json.dumps({"agy_home": str(account_b)})
        binding.write_text('{"schema_version":1,"accounts":{"b":' + entry + ',"b":' + entry + '}}')
    elif change == "projected":
        monkeypatch.setattr(agy_accounts, "default_state_projected", lambda: True)
    elif change == "unavailable":
        monkeypatch.setattr(agy_sandbox, "account_unavailable", lambda: "no projection")
    elif change == "held":
        monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {"agy:gemini:b": {"conserve": True}}})
    with pytest.raises(AgyAccountRefused, match=code):
        admission.agy_account("agy", "b", mode="orchestrator", review=change == "review",
                              model="gemini-4-hydrogen-medium" if change == "other_model" else GEMINI,
                              provider="gemini-b" if change == "other_provider" else None)


def test_account_write_shows_host_binding_and_selector_as_checked_read_only_copies(tmp_path, monkeypatch):
    """#2440: inside a bound-account write's user namespace root's files belong to the overflow user, so every
    reader of the host binding and fleet selector refused and the worker could not push, publish or message.

    Defect classes: a launch whose binding or selector those unchanged readers refuse inside the namespace, and a
    projection that launders a binding or selector they refuse outside into one they accept inside, and a
    nested write boundary that retries host ownership checks on the projected binding.
    """
    from lu_machinery import host_context
    from lu_machinery.common import git_credentials
    from lu_machinery.review.isolation import _resolve_fixed_system_executable

    monkeypatch.delenv("LU_CONFIG_DIR", raising=False)
    # The selector shares its directory with the binding; unvalidated host siblings (other, link) are absent inside (#2518).
    (selector_dir := tmp_path / "selector").mkdir()
    default = selector_dir / "host.v1.json"
    default.write_text(json.dumps({"schema": host_context.SCHEMA}))
    default.chmod(0o644)
    (selector_dir / "other").write_bytes(b"sibling")
    (selector_dir / "link").symlink_to("other")
    monkeypatch.setattr(host_context, "DEFAULT_PATH", default)
    (selector := selector_dir / "selector.yaml").write_bytes(b"version: 1\n")
    selector.chmod(0o444)
    selector_dir.chmod(0o555)
    env = {git_credentials.SELECTOR_ENV: str(selector)}
    # Outside, a default binding not owned by root and a selector the user owns on a writable filesystem are refused
    # by their own readers, and so never projected.
    with pytest.raises(agy_sandbox.Refused, match="host_binding_unprojectable: untrusted_context"):
        agy_sandbox._host_projections({})
    with pytest.raises(git_credentials.SelectorError, match="worker uid on a writable filesystem"):
        git_credentials.trusted_selector_bytes(env)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", tmp_path / "absent.json")
    with pytest.raises(agy_sandbox.Refused, match="fleet_selector_unprojectable"):
        agy_sandbox._host_projections(env)
    # No binding on the host and no selector named: nothing is projected.
    assert agy_sandbox._host_projections({}) == ([], [])
    # An explicit binding named by the caller is projected read-only onto a private tmpfs without host siblings (#2518).
    explicit_argv, explicit_fds = agy_sandbox._host_projections({host_context.CONTEXT_ENV: str(default)})
    try:
        assert "--tmpfs" in explicit_argv and str(selector_dir) in explicit_argv
        assert "--remount-ro" in explicit_argv and "--ro-bind-data" in explicit_argv
        assert str(default) in explicit_argv
        assert all(flag not in explicit_argv for flag in ("--dev-bind", "--dev-bind-try", "--bind", "--ro-bind", "--symlink"))
    finally:
        for fd in explicit_fds:
            os.close(fd)

    # Bytes that passed the root checks (faked here: a test cannot own a root file) are bound read-only, and the
    # unchanged readers accept them inside the namespace.
    binding = json.dumps({"schema": host_context.SCHEMA, "fixture": "binding"}).encode()
    monkeypatch.setattr(host_context, "DEFAULT_PATH", default)
    monkeypatch.setattr(host_context, "default_binding_bytes", lambda: binding)
    monkeypatch.setattr(git_credentials, "trusted_selector_bytes", lambda _env: (selector, b"version: 1\n"))
    argv, descriptors = agy_sandbox._host_projections(env)
    probe = ("import errno, os, sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
             "from lu_machinery import host_context\nfrom lu_machinery.common import git_credentials\n"
             "from lu_machinery.dispatcher import write_boundary\n"
             "path = Path(os.environ[host_context.CONTEXT_ENV])\n"
             "host_context.DEFAULT_PATH = path\n"
             "print(write_boundary._config_override_projection(os.environ))\n"
             "print(path == Path(sys.argv[2]), host_context._read_bytes(path, override=True).decode())\n"
             "print(git_credentials._read_host_selector_bytes(Path(sys.argv[3])).decode().strip())\n"
             "print(Path(sys.argv[3]).with_name('other').exists(), Path(sys.argv[3]).with_name('link').is_symlink())\n"
             "for target in (path, Path(sys.argv[3]), Path(sys.argv[3]).with_name('new')):\n"
             "    try: open(target, 'w')\n"
             "    except OSError as exc: print(errno.errorcode[exc.errno])\n")
    bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    try:
        run = subprocess.run(
            [str(bwrap), "--dev-bind", "/", "/", *argv, "--unshare-pid", "--proc", "/proc", "--die-with-parent", "--",
             sys.executable, "-I", "-c", probe, str(Path(agy_sandbox.__file__).resolve().parents[2]), str(default),
             str(selector)],
            pass_fds=descriptors, capture_output=True, text=True, timeout=120, check=False)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        "(None, [], [])", f"True {binding.decode()}", "version: 1", "False False", "EROFS", "EROFS", "EROFS",
    ]


def test_per_account_pool_keys_meters_and_headroom(account_b, tmp_path, monkeypatch):
    """AC-02: account b's pool, meter row, plan headroom and runtime headroom are its own, never a's."""
    assert dispatch_admission.subscription_meter("agy", model=GEMINI, agy_account="b") == "agy:gemini:b"
    assert dispatch_admission.subscription_meter("agy", model=GEMINI, agy_account="a") == "agy:gemini"
    claude = "claude-opus-5-5-high"
    assert dispatch_admission.subscription_meter("agy", model=claude, agy_account="b") == "agy:claude_gpt:b"
    assert dispatch_admission.subscription_meter("agy", model=claude, agy_account="a") == "agy:claude_gpt"
    assert state_router._in_flight_pool_key("agy", {"model": claude, "agy_account": "b"}, None) == "agy:claude_gpt:b"
    assert state_router._in_flight_pool_key("agy", {"model": claude}, None) == "agy:claude_gpt"
    # b's Claude/GPT pool has its own row, meter, headroom lane, allowance and drain-plan hold.
    claude_row = {"agy_account": "b", "status": "cool", "codexbar": {
        "primary_remaining_pct": 70.0, "secondary_remaining_pct": 60.0, "freshness": "fresh"}}
    assert dispatch_admission._meter_observation(
        "agy:claude_gpt:b", {"agy_accounts": {"agy:claude_gpt:b": claude_row}})[0] == claude_row
    assert worker._allowance_pool({"agent": "agy", "model": claude, "agy_account": "b"})[:2] == (
        "agy_claude:b", "agy_claude:b")
    assert model_stats_rows._allowance({"allowance": {"pool": "agy_claude:b"}})["pool"] == "agy_claude:b"
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {
        "agy:gemini:b": {"conserve": False}, "agy:claude_gpt:b": {"conserve": True}}})
    # Dispatch processes may still share an older answer that shows the pool open (#3334).
    monkeypatch.setattr(pool_selector, "shared_budget", lambda: {"pools": {}})
    assert admission._agy_pool_held("b", claude) and not admission._agy_pool_held("b", GEMINI)
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {"pools": {}})
    assert dispatch_admission._meter_record({"agent": "agy", "model": GEMINI, "agy_account": "b"}) == "agy:gemini:b"
    b_row = {"agy_account": "b", "status": "cool", "codexbar": {
        "weekly_used_pct": 12.0, "freshness": "fresh", "weekly_resets_at": "2099-01-01T00:00:00Z"}}
    budget = {"agents": {"gemini": {"codexbar": {"weekly_used_pct": 90.0}}}, "agy_accounts": {"agy:gemini:b": b_row}}
    assert dispatch_admission._meter_observation("agy:gemini:b", budget)[0] == b_row
    assert dispatch_admission._meter_observation("agy:gemini:b", {"agents": budget["agents"]})[0] == {}
    assert state_router._in_flight_pool_key("agy", {"model": GEMINI, "agy_account": "b"}, None) == "agy:gemini:b"
    assert state_router._in_flight_pool_key("agy", {"model": GEMINI, "agy_account": "a"}, None) == "agy:gemini"
    # The settled run's allowance samples keep b's pool in Model Stats, and Planning reads them for b's pool.
    reading = {"pool": worker._allowance_pool({"agent": "agy", "model": GEMINI, "agy_account": "b"})[0]}
    assert model_stats_rows._allowance({"allowance": reading})["pool"] == "gemini:b"
    rates = {"gemini": {"tasks": 3, "points_per_hour": 1.0}, "gemini:b": {"tasks": 7, "points_per_hour": 1.0}}
    rows = {row["pool"]: row for row in planning.forecast(planning.MeterSnapshot({}, {}, {}), rates,
                                                          now=datetime.now(UTC))}
    assert rows["agy:gemini:b"]["worker_samples"] == 7 and rows["agy:gemini"]["worker_samples"] == 3
    # A native worker's boundary gets the supervisor's AGY binding (filtered out of the worker's environment),
    # so its canary proves b's login absent; an empty override (no bound account) is passed as empty.
    spec = _spec(tmp_path)
    for value in (os.environ["LU_AGY_ACCOUNTS_FILE"], ""):
        monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", value)
        argv = write_boundary.launcher(spec, SimpleNamespace(argv=["sh"], env={"PATH": os.defpath}, final_file=None),
                                       tmp_path / "task.json")
        assert f"LU_AGY_ACCOUNTS_FILE={value}" in argv and argv[argv.index(f"LU_AGY_ACCOUNTS_FILE={value}") - 1] == "--host-env"
    # A relative override is pinned in the dispatcher's own directory before admission, so a launch from a task
    # worktree elsewhere still passes (and its canary probes) the file admission read.
    binding = Path(os.environ.get("LU_AGY_ACCOUNTS_FILE") or tmp_path / "agy_accounts.json")
    (tmp_path / "task-worktree").mkdir()
    monkeypatch.chdir(binding.parent)
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", binding.name)
    agy_accounts.pin_accounts_override(os.environ)
    assert os.environ["LU_AGY_ACCOUNTS_FILE"] == str(binding)
    monkeypatch.chdir(tmp_path / "task-worktree")
    argv = write_boundary.launcher(spec, SimpleNamespace(argv=["sh"], env={"PATH": os.defpath}, final_file=None),
                                   tmp_path / "task.json")
    assert argv[argv.index(f"LU_AGY_ACCOUNTS_FILE={binding}") - 1] == "--host-env"
    agy_accounts.pin_accounts_override(empty := {"LU_AGY_ACCOUNTS_FILE": ""})
    assert empty == {"LU_AGY_ACCOUNTS_FILE": ""}
    # Pinning keeps the target: `..` after a symbolic link is resolved by the reader, never folded away.
    agy_accounts.pin_accounts_override(linked := {"LU_AGY_ACCOUNTS_FILE": "link/../agy_accounts.json"})
    assert linked["LU_AGY_ACCOUNTS_FILE"] == os.path.join(os.getcwd(), "link/../agy_accounts.json")
    assert worker._allowance_pool({"agent": "agy", "model": GEMINI, "agy_account": "b"})[:2] == ("gemini:b", "gemini:b")
    assert worker._allowance_pool({"agent": "agy", "model": GEMINI})[:2] == ("gemini", "gemini")
    assert "agy:gemini:b" in pool_selector.budget_sources(
        {"agents": {}, "agy_accounts": {"agy:gemini:b": b_row}}, datetime.now(UTC))
    policy = tmp_path / "model_pause.json"
    policy.write_text(json.dumps({"headroom": [{"lane": "gemini", "pattern": "gemini-*", "max_weekly_used_pct": 80}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy))
    lanes = [entry["lane"] for entry in model_pause.policy_for_seat("agy", agy_account="b")["headroom"]]
    assert "gemini:b" in lanes and "gemini" not in lanes
    assert "agy_claude:b" in lanes and "agy_claude" not in lanes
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


def test_bound_b_attempt_runner_records_and_limits_stay_on_b(account_b, tmp_path, monkeypatch):
    """Defect class: a bound review attempt on b writes its usage as account a's, so b's rate limits stop a (or a's
    stop b) and a's runtime lane counts b's outcomes (cross-account attribution, #2451)."""
    from lu_machinery.dispatcher import review_attempt

    now = 1_900_000_000.0  # one fixed clock for the records and every headroom read (no wall-clock ageing)
    usage_mod._reset_rate_limit_cache_for_tests()
    monkeypatch.delenv("LU_BYPASS_RATE_LIMIT", raising=False)
    monkeypatch.setattr(usage_mod, "_usage_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_mod, "time", SimpleNamespace(time=lambda: now))
    try:
        assert usage_mod.current_agy_account() == "a"
        review_attempt._bind_agy_account(_spec(tmp_path, agy_account="b"))  # the attempt supervisor, as run() does
        assert usage_mod.current_agy_account() == "b"
        for age in (30, 20):
            usage_mod.write_record({
                "ts": datetime.fromtimestamp(now - age, tz=UTC).isoformat(), "agent": "agy",
                "entrypoint": "dispatch", "model": GEMINI, "outcome": "rate_limited"})
        for path in tmp_path.glob("usage_agy-*.jsonl"):
            os.utime(path, (now, now))
        rows = [json.loads(line) for path in tmp_path.glob("usage_agy-*.jsonl") for line in path.read_text().splitlines()]
        assert [row.get("agy_account") for row in rows] == ["b", "b"]
        assert usage_mod.has_headroom("agy", GEMINI)[0] is False  # the bound runner's own pre-call check
        assert usage_mod.has_headroom("agy", GEMINI, agy_account="b")[0] is False
        assert usage_mod.has_headroom("agy", GEMINI, agy_account="a")[0] is True
        assert usage_mod.summarize_lane_runtime("agy", usage_dir=tmp_path)["rate_limited"] == 0
        usage_mod._reset_rate_limit_cache_for_tests()  # a fresh process reads the files only
        assert usage_mod.has_headroom("agy", GEMINI, agy_account="a")[0] is True
        assert usage_mod.has_headroom("agy", GEMINI, agy_account="b")[0] is False
    finally:
        usage_mod._reset_rate_limit_cache_for_tests()


def test_account_b_meter_probe_routing_row_and_pace_pool(account_b, monkeypatch):
    """AC-02: account b's /usage runs on its own home, feeds only its own row, and is its own paced pool."""
    seen = {}
    payload = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.75, "reset_time": "2099-01-08T00:00:00Z"},
        {"window": "5h", "remaining_fraction": 1.0, "reset_time": "2099-01-01T05:00:00Z"}]},
        {"name": "Claude and GPT Models", "buckets": [
            {"window": "weekly", "remaining_fraction": 0.4, "reset_time": "2099-01-08T00:00:00Z"},
            {"window": "5h", "remaining_fraction": 0.9, "reset_time": "2099-01-01T05:00:00Z"}]}]}}}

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
    # b's Claude/GPT group is its own row from the same probe: never its Gemini numbers, never a's windows.
    claude_row = rows["agy:claude_gpt:b"]
    assert claude_row["agy_account"] == "b" and claude_row["in_flight"] == 0
    assert claude_row["codexbar"]["secondary_remaining_pct"] == 40.0
    assert claude_row["codexbar"]["primary_remaining_pct"] == 90.0 and claude_row["remaining_pct"] == 40.0
    assert model_pause._used_pct_from_view(view, "agy_claude:b", None, datetime.now(UTC)) == 60.0
    assert model_pause._used_pct_from_view(view, "agy_claude", None, datetime.now(UTC)) is None
    page = subscriptions._monitor_account({**result, "freshness": "fresh"}, datetime.now(UTC), provider="agy",
                                          claude_gpt=True)
    assert page["weekly"]["used_pct"] == 60.0
    # An unbound or logged-out account b is its own unavailable row, never account a's numbers.
    (account_b / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").unlink()
    missing = subscription_usage.fetch_provider_usage("gemini:b", timeout_s=1)
    assert missing["agy_account"] == "b" and missing.get("weekly_used_pct") is None
    unknown = state_router._agy_account_rows(current_time=datetime.now(UTC), usage_dir=None, is_stale=False,
                                             in_flight=None, fresh_probe=missing)
    assert unknown["agy:claude_gpt:b"]["remaining_pct"] is None and unknown["agy:claude_gpt:b"]["status"] == "unknown"
    assert subscriptions.active_pool_ids()["AGY b Claude/GPT"] == "agy:claude_gpt:b"
    assert ("agy:claude_gpt:b", "AGY b Claude/GPT") in runtime_router.routing_pools()
    assert subscriptions.active_pool_ids()["AGY b Gemini"] == "agy:gemini:b"
    # The pool view reads every active pool's reset-credit source: b's pool must have one (was a KeyError).
    pool_view = state_router._pool_view({}, None)
    assert pool_view["agy:gemini:b"]["reset_credits"]["source"] == "agy_cli_usage"
    assert pool_view["agy:claude_gpt:b"]["reset_credits"]["source"] == "agy_cli_usage"
    assert ("agy:gemini:b", "AGY b Gemini") in runtime_router.routing_pools()
    statuses = subscriptions.pool_statuses({"providers": []}, plans={}, config=subscriptions.read_pace_config())
    assert statuses["agy:gemini:b"]["route"] == {"agent": "agy", "account": "b"}
    assert statuses["agy:gemini"]["route"] == {"agent": "agy", "account": "a"}
    # The Claude/GPT pools carry no route: the pace choice ranks Gemini pools only.
    assert statuses["agy:claude_gpt:b"]["route"] is None
