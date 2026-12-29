"""Legacy launch-admission tests ported to the v2 dispatcher (C-2188 unit D).

Each test names its legacy source; assertions are adapted to the v2 entry points only.
"""

import dataclasses
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.dispatcher import admission, cli, git, host_admission, providers, store, worker
from lu_machinery.dispatcher.environment import child_env
from lu_machinery.dispatcher.types import Invocation, ParsedResult, TaskSpec
from lu_machinery.lib import rules_core
from tests.agent_runtime.attempt_boundary_support import CLAUDE_AMBIENT_AUTH, _private_json
from tests.agent_runtime.product_roots import agent_runtime_roots, configured_roots  # noqa: F401
from tests.agent_runtime.test_claude_account_worker import (  # noqa: F401  (fixtures)
    _calls,
    _run,
    accounts,
    timed_logins,
)
from tests.helpers import current_sol

CURRENT_SOL = current_sol()

pytestmark = pytest.mark.usefixtures("agent_runtime_roots")


@pytest.fixture(autouse=True)
def launch_interpreter(monkeypatch):
    """The installed dispatcher uses the same interpreter as its test process."""
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)




@pytest.mark.parametrize("agent", providers.PROVIDERS)
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_worker_git_transport_restricts_network_only_in_read_only_mode(tmp_path, monkeypatch, agent, mode):
    """#11797: an explicit push URL must not escape the read-only worker's transport policy."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "https:ssh:ext")
    spec = TaskSpec("transport", agent, "m", None, mode, tmp_path, tmp_path / "prompt", tmp_path / "final")
    env = child_env(spec)
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], env=env, check=True, timeout=10)
    subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "--allow-empty", "-m", "fixture"],
        cwd=tmp_path, env=env, check=True, timeout=10,
    )
    # A disposable helper makes transport admission observable without contacting a host.
    marker = tmp_path / "transport-started"
    helper = tmp_path / "git-remote-https"
    helper.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n")
    helper.chmod(0o755)
    env["GIT_EXEC_PATH"] = str(tmp_path)
    result = subprocess.run(
        ["git", "-c", "protocol.https.allow=always", "push", "https://example.invalid/repo.git", "HEAD"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    if mode == "read-only":
        assert result.returncode != 0
        assert "transport 'https' not allowed" in result.stderr
        assert not marker.exists()
        for protocol, url in (("ssh", "ssh://example.invalid/repo.git"),
                              ("git", "git://example.invalid/repo.git"),
                              ("ext", "ext::unused-helper")):
            refused = subprocess.run(
                ["git", "-c", f"protocol.{protocol}.allow=always", "push", url, "HEAD"],
                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
            )
            assert refused.returncode != 0
            assert f"transport '{protocol}' not allowed" in refused.stderr
    else:
        assert marker.exists(), result.stderr
    # The issue's local-protocol alternative preserves local Git operations in both modes.
    remote = tmp_path / "local.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], env=env, check=True, timeout=10)
    subprocess.run(["git", "push", remote.as_uri(), "HEAD:refs/heads/proof"], cwd=tmp_path,
                   env=env, capture_output=True, check=True, timeout=10)
    local_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, env=env,
                                capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    remote_head = subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "refs/heads/proof"], env=env,
                                 capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    assert remote_head == local_head


def _refuse_side_effects(monkeypatch, tmp_path):
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    for target, name in ((git, "create_worktree"), (git, "resolve_repo"), (worker, "start")):
        monkeypatch.setattr(target, name, lambda *_a, _name=name, **_k: pytest.fail(f"{_name} ran before refusal"))
    return tasks


# ----------------------------------------------------------------- Claude account (#10619)


def _labelled(accounts, monkeypatch, label="b", mode="workspace-write"):  # noqa: F811
    monkeypatch.setenv("PATH", f"{accounts.binary.parent}{os.pathsep}{os.environ['PATH']}")
    prompt = accounts.workdir / "prompt.txt"
    prompt.write_text("do the task")
    spec = TaskSpec(
        "labelled", "claude", "m", None, mode, accounts.workdir, prompt, accounts.workdir / "final",
        claude_account=label,
    )
    # The fixture CLI logs its calls through a variable the v2 environment does not pass on.
    env = {**child_env(spec), "LU_FAKE_CLAUDE_DUMP": str(accounts.dump), "LU_TASK_SCRATCH": str(accounts.workdir)}
    return spec, providers.load("claude").build(spec, env)


@pytest.mark.parametrize(
    ("name", "settings"),
    [
        ("settings.local.json", {"apiKeyHelper": "fixture-helper-command"}),
        ("settings.json", {"apiKeyHelper": "fixture-helper-command"}),
        ("settings.local.json", {"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}),
    ],
)
def test_bound_label_checkout_setting_that_changes_auth_is_refused(accounts, monkeypatch, name, settings):  # noqa: F811
    """Ported from tests/agent_runtime/test_claude_account_worker.py::test_bound_label_checkout_setting_that_changes_auth_is_refused.

    A project or local setting the run still loads cannot switch its authentication.
    """
    _private_json(accounts.workdir / ".claude" / name, settings)
    spec, invocation = _labelled(accounts, monkeypatch)

    with pytest.raises(ValueError) as refused:
        admission.claude_launch(spec, invocation)

    assert str(refused.value) == "CLAUDE_ACCOUNT_REFUSED: claude_account_auth_method_conflict"
    assert len(_calls(accounts, "auth_status")) == 1
    assert _calls(accounts, "run") == []


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
def test_bound_label_runs_with_only_the_bound_login_directory(accounts, monkeypatch, mode):  # noqa: F811
    """Ported from tests/agent_runtime/test_claude_account_worker.py::test_bound_label_runs_with_only_the_bound_login_directory.

    Label b's worker runs behind the launch guard in the bound login directory, with no user-scope
    settings and no other credential source, in either mode.
    """
    spec, invocation = _labelled(accounts, monkeypatch, mode=mode)
    launched = admission.claude_launch(spec, invocation)

    completed = subprocess.run(
        launched.argv, input=launched.stdin, env=launched.env, cwd=spec.worktree, capture_output=True, timeout=60
    )

    assert completed.returncode == 0, completed.stderr
    seen = _run(accounts)
    env = seen["env"]
    assert env["CLAUDE_CONFIG_DIR"] == str(accounts.config_dir)
    assert not {name for name in env if name.upper() in CLAUDE_AMBIENT_AUTH or name.upper().startswith("ANTHROPIC_")}
    assert not [name for name, value in env.items() if accounts.bound_token in value or accounts.default_token in value]
    assert accounts.profile_calls == [accounts.bound_token]
    argv = seen["argv"]
    assert argv[argv.index("--setting-sources") + 1] == "project,local"
    assert str(accounts.config_dir) not in repr(argv) + repr(launched.argv)


@pytest.fixture
def api_key_accounts(accounts, tmp_path):  # noqa: F811
    """``accounts`` plus API-key labels kk and szb, each bound to a helper-only directory (C-2643)."""
    binding = tmp_path / "private-config" / "claude_accounts.json"
    accounts.api_dirs = {label: bind_api_key_label(binding, tmp_path / f"api-{label}", label) for label in ("kk", "szb")}
    return accounts


def test_exhausted_api_account_is_refused_before_worktree(tmp_path, monkeypatch, capsys):
    """A pinned exhausted key must fail at admission, before repository setup or launch."""
    tasks = _refuse_side_effects(monkeypatch, tmp_path)
    tasks.mkdir(exist_ok=True)
    (tasks / "spent.json").write_text(json.dumps({
        "task_id": "spent", "schema_version": 2, "agent": "claude", "claude_account": "kk",
        "status": "failed", "started_at": datetime.now(UTC).isoformat(), "duration_s": 1,
        "returncode": 1, "error": "Credit balance is too low",
    }))
    assert cli.main(["dispatch", "--agent", "claude", "--claude-account", "kk",
                     "--model", "claude-opus-5-6", "--worktree", "--prompt", "test"]) == 2
    assert "credit_exhausted" in capsys.readouterr().err
    [refused] = [json.loads(p.read_text()) for p in tasks.glob("*.json") if p.stem != "spent"]
    assert refused["never_started_reason"] == "account_check"
    assert refused["refusal_reason"] == "credit_exhausted"


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
@pytest.mark.parametrize("label", ["kk", "szb"])
def test_api_key_label_runs_on_its_bound_key_helper(api_key_accounts, monkeypatch, label, mode):
    """An API-key label's run authenticates through its bound directory's helper and nothing else.

    No ambient CLAUDE_CONFIG_DIR is needed: the binding supplies the directory, the run's one
    --settings is that directory's helper-only file, and the receipt names the helper.
    """
    from lu_machinery.agent_runtime.attempt_boundary import claude_account_auth_receipt, reset_claude_account_receipts

    reset_claude_account_receipts()
    spec, invocation = _labelled(api_key_accounts, monkeypatch, label, mode)
    settings_file = str(api_key_accounts.api_dirs[label] / "settings.json")
    launched = admission.claude_launch(spec, invocation)

    completed = subprocess.run(
        launched.argv, input=launched.stdin, env=launched.env, cwd=spec.worktree, capture_output=True, timeout=60
    )

    assert completed.returncode == 0, completed.stderr
    seen = _run(api_key_accounts)
    env, argv = seen["env"], seen["argv"]
    assert env["CLAUDE_CONFIG_DIR"] == str(api_key_accounts.api_dirs[label])
    assert not {name for name in env if name.upper() in CLAUDE_AMBIENT_AUTH or name.upper().startswith("ANTHROPIC_")}
    assert argv.count("--settings") == 1 and argv[argv.index("--settings") + 1] == settings_file
    assert argv[argv.index("--setting-sources") + 1] == "project,local"
    assert "fixture-helper-command" not in repr(argv) + repr(launched.argv)
    assert api_key_accounts.profile_calls == []  # no login account to ask the provider about
    for status in _calls(api_key_accounts, "auth_status"):  # JSON, then text
        assert status["argv"][status["argv"].index("--settings") + 1] == settings_file
    assert claude_account_auth_receipt(label, source="explicit")["method"] == "api_key_helper"
    reset_claude_account_receipts()


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("checkout_bedrock", "claude_account_auth_method_conflict"),
        ("status_endpoint", "claude_account_status_override"),
        ("settings_changed", "claude_account_settings_changed"),
    ],
)
def test_api_key_label_launch_refuses_a_competing_source(api_key_accounts, monkeypatch, case, code):
    """Whatever the run would still load must leave the helper the only, unchanged credential."""
    spec, invocation = _labelled(api_key_accounts, monkeypatch, "kk")
    local = api_key_accounts.workdir / ".claude" / "settings.local.json"
    fake = {}
    if case == "checkout_bedrock":
        _private_json(local, {"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}})
    elif case == "status_endpoint":
        fake["LU_FAKE_CLAUDE_STATUS_MODE"] = "text_endpoint"
    else:  # a checkout settings file the digest binds changes while it is verified
        local.parent.mkdir()
        fake["LU_FAKE_CLAUDE_STATUS_TOUCH"] = str(local)
    invocation = Invocation(invocation.argv, invocation.stdin, {**invocation.env, **fake}, invocation.final_file)

    with pytest.raises(ValueError) as refused:
        admission.claude_launch(spec, invocation)

    assert str(refused.value) == f"CLAUDE_ACCOUNT_REFUSED: {code}"
    assert _calls(api_key_accounts, "run") == []


def test_api_key_label_child_env_names_its_bound_directory(api_key_accounts, tmp_path, monkeypatch):
    """The read-only policy check before launch examines the bound directory, never the default one."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(api_key_accounts.config_dir))  # an unrelated ambient value
    spec = TaskSpec("t", "claude", "m", None, "read-only", tmp_path, tmp_path / "p", tmp_path / "f")
    for label in ("kk", "szb"):
        env = child_env(dataclasses.replace(spec, claude_account=label))
        assert env["CLAUDE_CONFIG_DIR"] == str(api_key_accounts.api_dirs[label])
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(tmp_path / "absent.json"))
    assert "CLAUDE_CONFIG_DIR" not in child_env(dataclasses.replace(spec, claude_account="kk"))
    home = api_key_accounts.home
    assert child_env(dataclasses.replace(spec, claude_account="b"))["CLAUDE_CONFIG_DIR"] == str(home / ".claude-b")


# Claude Code 2.1.312 ``claude doctor`` for a helper-only directory, with or without its settings loaded.
_HELPER_DOCTOR = (
    "Managed settings (remote): not fetched \u2014 no usable credentials for the settings fetch\n"
    "Organization policy: not fetched: no API key or claude.ai sign-in for the policy lookup "
    "(apiKeyHelper keys are not used for it)\n"
)


def test_api_key_label_read_only_policy_check_admits_a_helper_directory(api_key_accounts, monkeypatch):
    """The managed-policy check reads only the remote-settings line, which a helper directory reports as not fetched."""
    from lu_machinery.dispatcher.providers import claude as claude_provider

    monkeypatch.setattr(claude_provider.subprocess, "run", lambda *_a, **_k: SimpleNamespace(stdout=_HELPER_DOCTOR))
    env = {"PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": str(api_key_accounts.api_dirs["kk"])}
    assert providers.read_only_refusal("claude", env) is None
    _private_json(api_key_accounts.api_dirs["kk"] / "remote-settings.json", {"permissions": {}})
    assert "server-managed settings cache holds a policy" in providers.read_only_refusal("claude", env)


# ----------------------------------------------------------------- rules core


def test_delegate_dispatch_without_the_core_refuses(tmp_path, monkeypatch, missing_core, capsys):
    """Ported from tests/test_rules_core_loading.py::test_delegate_dispatch_without_the_core_refuses."""
    tasks = _refuse_side_effects(monkeypatch, tmp_path)

    assert cli.main(["dispatch", "--agent", "codex", "--model", "m", "--prompt", "the source prompt"]) == 2

    err = capsys.readouterr().err
    assert "dispatch refused" in err
    assert "agents_extensions/shared/rules/core.md" in err
    [record] = tasks.glob("*.json")
    refusal = json.loads(record.read_text())
    assert (refusal["status"], refusal["never_started_reason"], refusal["usage"]) == ("failed", "setup_refusal", None)
    assert refusal["provider_pgid"] is None and "admission_hold" not in refusal


def test_delegate_content_seat_without_the_addendum_refuses(
    tmp_path, monkeypatch, core_without_addendum, capsys
):
    """Ported from tests/test_rules_core_loading.py::test_delegate_content_seat_without_the_addendum_refuses."""
    monkeypatch.setenv(rules_core.SEAT_ENV, "content")
    tasks = _refuse_side_effects(monkeypatch, tmp_path)

    assert cli.main(["dispatch", "--agent", "codex", "--model", "m", "--prompt", "the source prompt"]) == 2

    assert "core-curriculum.md" in capsys.readouterr().err
    [record] = tasks.glob("*.json")
    refusal = json.loads(record.read_text())
    assert refusal["never_started_reason"] == "setup_refusal"
    assert refusal["provider_pgid"] is None and refusal["usage"] is None


def test_review_admission_refusal_persists_reason_text_in_task_record(tmp_path, monkeypatch):
    """CTO-approved NEON-SOLTIER-1120 defect class: review admission refusal loses exception reason text."""
    from lu_machinery.dispatcher.types import StartRefusal

    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    args = SimpleNamespace(
        task_id="review-refused-1",
        dry_run=False,
        print_advisory_binding=False,
        model="gemini-4-neon-high",
        effort="high",
        mode="read-only",
        repo="machinery",
        pr=999,
        pinned_head="a" * 40,
        research_task_family=None,
        data_class=None,
        review_profile="infra",
        risk="critical",
        review_author_model="claude-opus-5-6",
    )

    with (
        pytest.raises(ValueError, match="no eligible reviewer"),
        admission.record_refusal(args, "agy", StartRefusal.REVIEW_SETUP),
    ):
        raise ValueError("REVIEW_ATTEMPT_IDENTITY_REFUSED:\n  no eligible reviewer\x1b[0m for critical")

    [record_file] = sorted(tasks.glob("*.json"))
    recorded = json.loads(record_file.read_text(encoding="utf-8"))
    assert recorded["status"] == "failed"
    assert recorded["never_started_reason"] == "review_setup_refusal"
    assert recorded["error"] == (
        "review_setup_refusal: REVIEW_ATTEMPT_IDENTITY_REFUSED: no eligible reviewer [0m for critical"
    )
    assert recorded["requested_task_id"] == "review-refused-1"
    assert recorded["review_profile"] == "infra" and recorded["review_risk"] == "critical"

    # Empty, already-prefixed, and oversized details stay typed, non-duplicated, and bounded.
    assert store._format_refusal_error(StartRefusal.REVIEW_SETUP, "") == "review_setup_refusal"
    assert store._format_refusal_error(
        StartRefusal.REVIEW_SETUP, "review_setup_refusal: exact reason"
    ) == "review_setup_refusal: exact reason"
    oversized = store._format_refusal_error(StartRefusal.REVIEW_SETUP, "x" * 700)
    assert len(oversized) == store._MAX_REFUSAL_ERROR_CHARS and oversized.endswith("...")


# ----------------------------------------------------------------- plan headroom and runtime exhaustion (unit D6)


@pytest.fixture
def headroom_box(tmp_path, monkeypatch, sandbox):
    from lu_machinery.agent_runtime import model_pause, usage
    from lu_machinery.dispatcher.providers import claude

    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    (tasks / "logs").mkdir(exist_ok=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    policy = tmp_path / "model-pause.json"
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy))
    monkeypatch.delenv("LU_BYPASS_RATE_LIMIT", raising=False)
    monkeypatch.setattr(usage, "_usage_dir", lambda: tmp_path)
    usage._reset_rate_limit_cache_for_tests()
    monkeypatch.setattr(admission, "claude_account", lambda agent, label: (
        {"claude_account": label or "a", "claude_account_source": "explicit"} if agent == "claude" else {}
    ))
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a: None)
    monkeypatch.setattr(git, "resolve_repo", lambda *_a: (tmp_path, {"key": "public"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a: (tmp_path / "planned", "fixture", "a" * 40))
    monkeypatch.setattr(host_admission, "check", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_k: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a: {})
    monkeypatch.setattr(admission, "claude_launch", lambda _spec, invocation: invocation)
    launches = []

    reply = 'literal final response\nchanges: "none"'

    def build(spec, env):
        launches.append((spec.agent, spec.model, spec.claude_account))
        stdin = json.dumps({"message": {"content": [{"text": "fixture"}]}}).encode() if spec.agent == "agy" else None
        output = reply
        if spec.agent == "claude":
            events = (
                {"type": "assistant", "parent_tool_use_id": None, "message": {"model": spec.model}},
                {"type": "result", "subtype": "success", "result": output,
                 "modelUsage": {spec.model: {"canonicalModel": spec.model}}},
            )
            output = "\n".join(map(json.dumps, events))
        return Invocation([sys.executable, "-c", f"print({output!r})"], stdin, env, None)

    stub = SimpleNamespace(build=build, parse=lambda *_a: ParsedResult(reply, None, None))
    monkeypatch.setattr(claude, "build", build)
    monkeypatch.setattr(providers, "load", lambda agent: claude if agent == "claude" else stub)

    def meter(a_used=84.0, b_used=11.0, codex_used=30.0, agy_weekly=None, agy_five_hour=0.0, agy_stale=False):
        import io

        window = dict(left_pct=None, resets_at=None, pace=None, pace_delta_pct=None, leftover_pct=None)
        payload = {
            "agents": {"claude": {"status": "hot", "codexbar": {
                "stale": False, "freshness": "fresh", "weekly_used_pct": a_used,
            }, "runtime": {"headroom_blocked": True}}, "codex": {"status": "cool", "codexbar": {
                "stale": False, "freshness": "fresh", "weekly_used_pct": codex_used,
            }}},
            "claude_accounts": {"claude:b": {
                "session5h": window | {"left_pct": 100.0},
                "weekly": window | {"left_pct": None if b_used is None else 100 - b_used},
                "updated": None, "age_s": 60.0, "stale": False, "status": "ok", "reason": None,
            }},
        }
        if agy_weekly is not None:
            weekly = agy_weekly if isinstance(agy_weekly, dict) else {
                "used_pct": agy_weekly, "remaining_pct": 100 - agy_weekly,
            }
            windows = {
                "five_hour": {"used_pct": agy_five_hour, "remaining_pct": 100 - agy_five_hour},
                "weekly": weekly,
            }
            payload["agents"]["gemini"] = {
                "status": "hot",
                "codexbar": {
                    "stale": agy_stale,
                    "freshness": "stale_last_good" if agy_stale else "fresh",
                    "weekly_used_pct": 22.0,
                    "claude_gpt_windows": windows,
                },
                "claude_gpt_windows": windows,
            }
        monkeypatch.setattr(model_pause.urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(json.dumps(payload).encode()))

    def set_policy(value):
        policy.write_text(json.dumps(value))

    def dispatch(*flags, agent="claude", model="claude-opus-5-6"):
        return cli.main(["dispatch", "--agent", agent, "--model", model, "--prompt", "Explain the result",
                         "--dry-run", *flags])

    def supervise(label="a", *, agent="claude", model="claude-opus-5-6", mode="read-only"):
        prompt = tmp_path / "prompt"
        prompt.write_text("Explain the result")
        spec = TaskSpec("headroom-worker", agent, model, None, mode, tmp_path, prompt, tmp_path / "result", label)
        record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "fixture", "a" * 40,
                                  {"research_owned_path": []})
        record["prompt_file"] = str(tasks / "headroom-worker.prompt")
        path = store.create(record, prompt.read_bytes())
        worker.supervise(path, {}, 10)
        return json.loads(path.read_text())

    meter()
    set_policy({"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 80}]})
    yield SimpleNamespace(meter=meter, policy=set_policy, dispatch=dispatch, supervise=supervise,
                          launches=launches, tasks=tasks, root=tmp_path)
    usage._reset_rate_limit_cache_for_tests()


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.parametrize("label", ["a", "b"])
@pytest.mark.parametrize("force", [[], ["--force-admission", "operator host override"]])
def test_plan_headroom_stop_cannot_be_bypassed_by_pin_or_host_override(headroom_box, capsys, mode, label, force):
    """Granted D6 defect class: v2 launches a pinned account at the plan-headroom threshold."""
    box = headroom_box
    box.meter(a_used=80.0 if label == "a" else 11.0, b_used=80.0 if label == "b" else 11.0)
    assert box.dispatch("--mode", mode, "--claude-account", label, "--account-reason", "pinned account", *force) == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # A refused pin must not emit a successful plan or launch receipt.
    assert captured.err == "❌ MODEL_HEADROOM: claude-opus-5-6 is held for plan headroom\n"
    assert box.launches == []
    assert list(box.tasks.glob("*.json")) == []


@pytest.mark.parametrize("block", ["pause", "headroom", "runtime"])
@pytest.mark.parametrize("agent,model", [("claude", "claude-opus-5-6"), ("codex", CURRENT_SOL)])
def test_paused_or_exhausted_lane_never_silently_substitutes(headroom_box, capsys, block, agent, model):
    """Granted D6 defect class: a refused/exhausted v2 route silently launches a different model."""
    box = headroom_box
    if block == "runtime":
        box.policy({})
        records = [{"ts": (datetime.now(UTC) - timedelta(seconds=age)).isoformat(), "agent": agent,
                    "model": model, "outcome": "rate_limited"} for age in (30, 10)]
        (box.root / f"usage_{agent}-fixture.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records))
    elif block == "pause":
        box.policy({"pauses": [{"pattern": model, "until": "2999-01-01T00:00:00Z"}]})
    else:
        box.meter(a_used=100.0, codex_used=100.0)
        box.policy({"headroom": [{"lane": agent, "pattern": model, "max_weekly_used_pct": 80}]})
    if block != "runtime":
        assert box.dispatch(agent=agent, model=model) == 2
        expected = "MODEL_PAUSED" if block == "pause" else "MODEL_HEADROOM"
        assert expected in capsys.readouterr().err
        assert list(box.tasks.glob("*.json")) == []
    record = box.supervise(agent=agent, model=model)
    assert record["status"] == ("rate_limited" if block == "runtime" else "failed")
    assert record["never_started_reason"] == "headroom"
    assert record["provider_pgid"] is None and record["usage"] is None
    assert record["agent"] == agent and record["model"] == model
    assert record["returncode"] is None
    assert record["finished_at"] is not None
    assert box.launches == []


@pytest.mark.parametrize("label,refused", [("b", False), ("a", True), (None, True)])
def test_worker_admission_reads_the_records_claude_account(headroom_box, label, refused):
    """Ported from tests/test_model_pause.py::test_worker_admission_reads_the_records_claude_account."""
    record = headroom_box.supervise(label)
    assert record["status"] == ("failed" if refused else "done"), record.get("error")
    if refused:
        assert record["error"] == "MODEL_HEADROOM: claude-opus-5-6 is held for plan headroom"
        assert record["never_started_reason"] == "headroom"
        assert record["provider_pgid"] is None and record["usage"] is None
        assert headroom_box.launches == []
    else:
        assert headroom_box.launches == [("claude", "claude-opus-5-6", "b")]
        assert record["resolved_model"] == "claude-opus-5-6"


def test_invoke_rate_limit_short_circuit(headroom_box, monkeypatch):
    """Ported from tests/test_agent_runtime.py::test_invoke_rate_limit_short_circuit."""
    from lu_machinery.agent_runtime import usage

    headroom_box.policy({})
    monkeypatch.setattr(usage, "has_headroom", lambda *_a, **_k: (False, "cached rate limit"))
    record = headroom_box.supervise(agent="codex", model=CURRENT_SOL)
    assert record["status"] == "rate_limited"
    assert record["error"] == f"codex/{CURRENT_SOL} rate limited: cached rate limit"
    assert record["returncode"] is None
    assert headroom_box.launches == []


def test_headroom_stop_refuses_matching_models_only(headroom_box, capsys, monkeypatch):
    """Ported from tests/test_model_pause.py::test_headroom_stop_refuses_matching_models_only."""
    from lu_machinery.agent_runtime import model_pause, target_admission
    from lu_machinery.dispatcher import headroom
    from lu_machinery.fleet.claude_account_lane import no_claude_account

    assert headroom_box.dispatch(model="claude-opus-5-6") == 2
    assert "MODEL_HEADROOM: claude-opus-5-6" in capsys.readouterr().err
    assert headroom_box.dispatch(agent="codex", model=CURRENT_SOL) == 0
    # A Claude model on another route is outside the native plan cap.
    for model in ("claude-opus-5-5-high",):
        assert headroom_box.dispatch(agent="agy", model=model) == 0
        for review in (False, True):
            headroom.check_plan("agy", model, {}, review=review)
            target_admission._refuse_paused(
                [model], claude_account=no_claude_account(), seat="agy", review=review,
            )
    real = getattr(model_pause.routing_budget_used_pct, "__wrapped__", model_pause.routing_budget_used_pct)
    monkeypatch.setattr(model_pause, "routing_budget_used_pct", real)
    headroom_box.meter(agy_weekly=10.0)
    assert headroom_box.dispatch(agent="agy", model="claude-opus-5-5-high") == 0
    headroom_box.meter(agy_weekly=100.0)
    assert headroom_box.dispatch(agent="agy", model="claude-opus-5-5-high") == 2
    assert "MODEL_HEADROOM: claude-opus-5-5-high" in capsys.readouterr().err
    headroom_box.meter(agy_weekly=10.0, agy_five_hour=100.0)
    assert headroom_box.dispatch(agent="agy", model="claude-opus-5-5-high") == 2
    headroom_box.meter(agy_weekly=10.0, agy_stale=True)
    assert headroom_box.dispatch(agent="agy", model="claude-opus-5-5-high") == 2
    assert "MODEL_HEADROOM_USAGE_UNKNOWN" in capsys.readouterr().err
    headroom_box.meter(agy_weekly=100.0)
    assert headroom_box.dispatch(agent="agy", model="gemini-4-hydrogen-medium") == 0
    headroom_box.meter(agy_weekly={"used_pct": float("nan"), "remaining_pct": 90})
    assert headroom_box.dispatch(agent="agy", model="claude-opus-5-5-high") == 2
    assert "MODEL_HEADROOM_USAGE_UNKNOWN" in capsys.readouterr().err


def test_unreadable_usage_refuses_dispatch(headroom_box, capsys):
    """A matching active cap refuses admission without a usable meter."""
    headroom_box.meter(a_used=None, b_used=None)
    assert headroom_box.dispatch() == 2
    assert "MODEL_HEADROOM_USAGE_UNKNOWN" in capsys.readouterr().err
    assert headroom_box.launches == []
    assert list(headroom_box.tasks.glob("*.json")) == []


def test_pause_lifts_by_itself_after_until(headroom_box):
    """Ported from tests/test_model_pause.py::test_pause_lifts_by_itself_after_until."""
    headroom_box.policy({"pauses": [{"pattern": "claude-*", "until": "2000-01-01T00:00:00Z"}]})
    assert headroom_box.dispatch() == 0


def _commit(repo):
    for args in (("add", "uv.lock"), ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, timeout=10)


def _helper_repo(box, monkeypatch):
    """A public repository whose planned worktree does not exist yet and starts at its one commit."""
    box.policy({})
    repo = box.root / "repo"
    repo.mkdir()
    (repo / "uv.lock").write_text("version = 1\n")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/example/repo.git"],
                   check=True, timeout=10)
    _commit(repo)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=10).strip()
    monkeypatch.setattr(git, "resolve_repo", lambda *_a: (repo, {"key": "public", "github": "example/repo"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (repo / "planned", "fixture", head))
    return repo


_HELPER_WRITE = ("--mode", "workspace-write", "--worktree", "--owned-path", "uv.lock")
_BOUNDED_BRIEF = (*_HELPER_WRITE, "--research-task-family", "bounded_implementation", "--research-role",
                  "implementation", "--verify-command", "true")


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "haiku"])
@pytest.mark.parametrize(("flags", "refusal"), [
    pytest.param((), "MECHANICAL_TASK_REFUSED", id="untyped-read"),
    pytest.param(_HELPER_WRITE, "MECHANICAL_TASK_REFUSED", id="untyped-implementation"),
    pytest.param((*_HELPER_WRITE, "--research-task-family", "code", "--research-role", "implementation"),
                 "MECHANICAL_TASK_REFUSED", id="generic-implementation"),
    pytest.param((*_HELPER_WRITE, "--research-task-family", "bounded_implementation", "--research-role",
                  "driver", "--verify-command", "true"), "BOUNDED_DRIVER_BRIEF_REFUSED", id="bounded-driving"),
    pytest.param(("--research-role", "advisory"), "MECHANICAL_TASK_REFUSED", id="advisory"),
    pytest.param((*_HELPER_WRITE, "--research-task-family", "routine_mechanical", "--research-role", "driver"),
                 "MECHANICAL_TASK_REFUSED", id="driving"),
    pytest.param(("--review-profile", "code", "--risk", "low"), "holds no review", id="review"),
    pytest.param((*_HELPER_WRITE, "--research-task-family", "routine_mechanical", "--research-role", "implementation"),
                 None, id="routine-mechanical"),
    pytest.param(("--owned-path", "uv.lock", "--research-task-family", "routine_mechanical"), None,
                 id="routine-mechanical-read"),
    pytest.param(("--owned-path", "uv.lock", "--research-task-family", "mechanical_classification", "--research-role",
                  "classification", "--verify-command", "true"), None, id="classification"),
    pytest.param((*_HELPER_WRITE, "--research-task-family", "bounded_implementation", "--research-role",
                  "implementation", "--verify-command", "true"), None, id="bounded-implementation"),
    pytest.param(("--owned-path", "uv.lock", "--research-task-family", "readonly_recon", "--research-role", "recon",
                  "--verify-command", "true"), None, id="recon"),
])
def test_dispatch_admits_haiku_for_typed_helper_work_only(headroom_box, monkeypatch, capsys, model, flags, refusal):
    """#2643: dispatch launched Haiku for untyped work because the helper-only gate was never called there."""
    _helper_repo(headroom_box, monkeypatch)
    result = headroom_box.dispatch(*flags, "--dry-run", agent="claude", model=model)
    output = capsys.readouterr()
    assert result == (0 if refusal is None else 2), output.err
    assert refusal is None or refusal in output.err
    assert headroom_box.launches == [] or refusal is None


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.parametrize(("agent", "model"), [("grok", "grok-4.7"), ("cursor", "grok-4.7-high")])
def test_dispatch_refuses_the_closed_grok_model_on_every_route(headroom_box, monkeypatch, capsys, agent, model, mode):
    """Defect class: a model closed for the fleet still starts through one of its routes or modes."""
    _helper_repo(headroom_box, monkeypatch)
    flags = _HELPER_WRITE if mode == "workspace-write" else ()
    assert headroom_box.dispatch(*flags, "--dry-run", agent=agent, model=model) == 2
    assert "model grok-4.7 is closed" in capsys.readouterr().err
    assert headroom_box.launches == []


@pytest.mark.parametrize(("model", "flags", "refusal"), [
    pytest.param("claude-sonnet-5-6", _BOUNDED_BRIEF, None, id="bounded"),
    pytest.param("sonnet", _BOUNDED_BRIEF, None, id="bounded-alias"),
    pytest.param("claude-sonnet-5-5", _BOUNDED_BRIEF, "is retired in the model catalog", id="sonnet-5-5"),
    pytest.param("claude-sonnet-5-6", _HELPER_WRITE, "MECHANICAL_TASK_REFUSED", id="untyped"),
    pytest.param("claude-sonnet-5-6", ("--review-profile", "code", "--risk", "low"), "holds no review", id="review"),
    pytest.param("claude-sonnet-5-6", (*_HELPER_WRITE, "--research-task-family", "routine_mechanical"),
                 "MECHANICAL_TASK_REFUSED", id="helper-family"),
    pytest.param("claude-sonnet-5-6", (*_BOUNDED_BRIEF, "--owned-path", "start-claude.sh"),
                 "security-sensitive", id="security-code"),
    pytest.param("claude-sonnet-5-6", (*_BOUNDED_BRIEF, "--research-track", "l2-uk-en"),
                 "Ukrainian", id="ukrainian"),
])
def test_dispatch_admits_sonnet_for_bounded_work_only(headroom_box, monkeypatch, capsys, model, flags, refusal):
    """Defect class (#3160): Sonnet 5.6 runs work outside a bounded brief, or Sonnet 5.5 runs at all."""
    repo = _helper_repo(headroom_box, monkeypatch)
    (repo / "start-claude.sh").write_text("true\n")  # an owned path must exist
    result = headroom_box.dispatch(*flags, "--dry-run", agent="claude", model=model)
    output = capsys.readouterr()
    assert result == (0 if refusal is None else 2), output.err
    assert refusal is None or refusal in output.err


def test_an_advisor_envelope_does_not_widen_what_haiku_may_do(headroom_box, monkeypatch, capsys):
    """#2643 defect class: a valid envelope admits a helper-only model to an excluded role."""
    from lu_machinery.dispatcher import checks

    _helper_repo(headroom_box, monkeypatch)
    envelope = SimpleNamespace(owned_paths=["uv.lock"], state_record=lambda *_a, **_k: {})
    monkeypatch.setattr(checks.advisory, "load_envelope", lambda *_a, **_k: envelope)
    flags = ("--owned-path", "uv.lock", "--research-task-family", "mechanical_classification", "--advisory-task", "envelope")
    assert headroom_box.dispatch(*flags, "--research-role", "driver", "--dry-run", agent="claude", model="haiku") == 2
    assert "MECHANICAL_TASK_REFUSED" in capsys.readouterr().err
    assert headroom_box.dispatch(
        *flags, "--research-role", "classification", "--dry-run", agent="claude", model="haiku") == 0


def test_helper_content_is_read_from_the_commit_the_task_starts_at(headroom_box, monkeypatch, capsys):
    """#2643 defect class: the gate reads the primary checkout while Haiku runs on another commit."""
    repo = _helper_repo(headroom_box, monkeypatch)
    (repo / "uv.lock").write_text("назва = 1\n")
    _commit(repo)
    start = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=10).strip()
    subprocess.run(["git", "-C", str(repo), "reset", "-q", "--hard", "HEAD~1"], check=True, timeout=10)
    flags = (*_HELPER_WRITE, "--research-task-family", "routine_mechanical", "--dry-run")
    assert headroom_box.dispatch(*flags, agent="claude", model="haiku") == 0
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (repo / "planned", "fixture", start))
    capsys.readouterr()
    assert headroom_box.dispatch(*flags, agent="claude", model="haiku") == 2
    assert "without Cyrillic" in capsys.readouterr().err


@pytest.mark.parametrize("defect", [None, "missing_pair", "trial_pair", "input", "head", "role", "label", "write"])
def test_trial_shadow_requires_qualified_matching_task(headroom_box, monkeypatch, capsys, defect):
    """Trial admission must reject unqualified or mismatched task evidence."""
    from lu_machinery.dispatcher import headroom

    box = headroom_box
    box.policy({})
    monkeypatch.setattr(git, "resolve_repo", lambda *_a: (box.root, {"key": "public", "github": "example/repo"}))
    now = datetime.now(UTC)
    entry = {"model": CURRENT_SOL, "roles": ["authoring"], "reason": "New role measurement with no prior runs",
             "start": (now - timedelta(days=1)).isoformat(), "review_date": (now + timedelta(days=1)).isoformat(),
             "decided_by": "cto", "evidence": {"window_start": (now - timedelta(days=2)).isoformat(),
                 "window_end": (now - timedelta(days=1)).isoformat(), "dispatch_records": []}}
    (box.root / "model-roles.json").write_text(json.dumps({"bans": [], "trials": [entry]}))
    qualified = {"task_id": "qualified", "run_nonce": "qualified-run", "model": "claude-opus-5-6",
                 "agent": "claude", "mode": "read-only", "research_role": "authoring", "status": "done",
                 "repository_id": "example/repo", "worktree_base_sha": "a" * 40,
                 "prompt_sha256": store.digest(b"Explain the result")}
    trial = {**qualified, "task_id": "trial", "model": CURRENT_SOL, "agent": "codex", "schema_version": 2,
             "trial_role": "authoring", "trial_qualified_task": "qualified", "trial_label": "trial"}
    if defect == "trial_pair":
        qualified["trial_label"] = "trial"
    elif defect == "input":
        qualified["prompt_sha256"] = "b" * 64
    elif defect == "head":
        qualified["worktree_base_sha"] = "b" * 40
    elif defect == "role":
        qualified["research_role"] = "recon"
    elif defect == "label":
        trial.pop("trial_label")
    elif defect == "write":
        trial["mode"] = "workspace-write"
    if defect != "missing_pair":
        (box.tasks / "qualified.json").write_text(json.dumps(qualified))
    flags = ["--trial-role", "authoring", "--trial-qualified-task", "qualified", "--pinned-head", "a" * 40,
             "--research-role", "authoring"]
    if defect in {"label", "write"}:
        with pytest.raises(ValueError, match="MODEL_ROLE_TRIAL_REFUSED"):
            headroom.check_plan("codex", CURRENT_SOL, trial)
    else:
        result = box.dispatch(*flags, agent="codex", model=CURRENT_SOL)
        assert result == (0 if defect is None else 2)
        if defect is not None:
            assert "MODEL_ROLE_TRIAL_REFUSED" in capsys.readouterr().err
        else:
            headroom.check_plan("codex", CURRENT_SOL, trial)
    assert box.launches == ([("codex", CURRENT_SOL, None)] if defect is None else [])


@pytest.fixture
def core_without_addendum(monkeypatch, tmp_path):
    """A missing product addendum must refuse the content seat."""
    product = tmp_path / "product-without-addendum"
    marker = product / "curriculum/l2-uk-en/curriculum.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("levels: {}\n")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product))
    return product / rules_core.RULES_DIR_REL


@pytest.fixture
def missing_core(monkeypatch, tmp_path):
    """A missing packaged core must refuse before the launch boundary."""
    empty = tmp_path / "no-core"
    empty.mkdir()
    packaged = rules_core.machinery_path
    monkeypatch.setattr(rules_core, "machinery_path", lambda rel:
                        empty / "core.md" if rel == rules_core.CORE_REL else packaged(rel))
    return empty


def bind_api_key_label(binding, config_dir, label="kk"):
    """Bind the fixture helper without introducing another credential source."""
    config_dir.mkdir(mode=0o700)
    _private_json(config_dir / "settings.json", {"apiKeyHelper": "fixture-helper-command"})
    _private_json(config_dir / ".claude.json", {"firstStartTime": "fixture"})
    data = json.loads(binding.read_text())
    data["accounts"][label] = {"config_dir": str(config_dir)}
    _private_json(binding, data)
    return config_dir


def _weekly_row(now, used, *, started_hours_ago, window_hours=168):
    """A fresh account row ``started_hours_ago`` into its weekly window with ``used`` percent used."""
    reset = now + timedelta(hours=window_hours - started_hours_ago)
    stamp = lambda moment: moment.isoformat().replace("+00:00", "Z")  # noqa: E731
    expected = 100.0 * started_hours_ago / window_hours
    return {
        "reading": {"status": "fresh", "read_at": stamp(now)},
        "weekly": {"status": "ok", "used_pct": used, "used_pct_exact": used, "left_pct": 100 - used,
                   "resets_at": stamp(reset), "reset_passed": False, "window_minutes": window_hours * 60},
        "pace": {"status": "ok", "state": "on_pace", "headroom_pct": round(expected - used, 1),
                 "expected_used_pct": round(expected, 1), "lasts_to_reset": True, "runs_out_at": None,
                 "runs_out_in_s": None},
    }


def test_unpinned_dispatch_goes_to_the_pool_behind_pace_not_one_ahead_of_it(monkeypatch):
    """Defect class: an unpinned dispatch goes to a pool ahead of pace while another is behind.

    Both Claude accounts are two days into their week. Account a, the default, has used 60
    percent and burns ahead of its target; account b has used 10 percent and is behind. Monitor's
    pool verdicts (with the pace file's reset models) and the published routing budget feed the
    dispatcher, which must put the unpinned dispatch on b and record every candidate's deficit.
    A pin still wins and records its reason.
    """
    from lu_machinery.api import state_router, subscriptions
    from lu_machinery.dispatcher import pool_selector

    now = datetime.now(UTC).replace(microsecond=0)
    rows = [{"account": "Claude a", **_weekly_row(now, 60.0, started_hours_ago=48)},
            {"account": "Claude b", **_weekly_row(now, 10.0, started_hours_ago=48)}]
    snapshot = {"sources": {"usage_cache": {"status": "ok"}}, "providers": [{"provider": "claude", "accounts": rows}]}
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda now=None: snapshot)
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings())
    monkeypatch.delenv(subscriptions.DRAIN_PLAN_ENV, raising=False)
    pool_pace = state_router._pool_pace(now)
    budget = state_router._public_routing_budget({
        "generated_at": now.isoformat(), "pools": state_router._pool_view(pool_pace, {"claude:a": 3, "claude:b": 1}),
        "credit_pools": pool_pace["credit_pools"],
    })
    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    monkeypatch.setattr(admission, "default_account", lambda agent: ("a", "builtin"))
    monkeypatch.setattr(admission, "account_refusal", lambda agent, model, label, record: None)

    args = cli.build_parser().parse_args(["dispatch", "--agent", "claude", "--model", "claude-opus-5-6", "--prompt", "x"])
    record = cli.choose_account(args, "claude")

    assert (record["chosen"], record["source"], record["reason"], args.claude_account) == ("b", "pace", "default_ahead_of_line", "b")
    deficits = {label: candidate["deficit_pct_per_hour"] for label, candidate in record["candidates"].items()}
    assert deficits["a"] < 0 < deficits["b"]
    assert budget["pools"]["claude:b"]["extra_workers"] >= 1 and budget["pools"]["claude:a"]["extra_workers"] == 0
    # Without deplete_within_hours, the target is the weekly reset (120 hours after now).
    target = datetime.fromisoformat(budget["pools"]["claude:b"]["target_at"].replace("Z", "+00:00"))
    assert target == now + timedelta(hours=120)

    pinned = cli.build_parser().parse_args(["dispatch", "--agent", "claude", "--model", "claude-opus-5-6",
                                            "--prompt", "x", "--claude-account", "a", "--account-reason", "owner order"])
    assert cli.choose_account(pinned, "claude") | {"schema": None} == {
        "schema": None, "agent": "claude", "chosen": "a", "source": "explicit", "reason": "owner order"}


@pytest.mark.parametrize(("agent", "model", "labels"), [
    ("codex", "gpt-6.2-sol", ("sub", "b-sub")), ("agy", "gemini-4-neon-high", ("a", "b")),
    ("claude", "claude-opus-5-6", ("a", "b")),
])
@pytest.mark.parametrize("flags", [("--pr", "42", "--risk", "high"), ("--risk", "high"), ()])
def test_unpinned_review_goes_to_the_account_behind_pace(monkeypatch, agent, model, labels, flags):
    """Defect class: a review stays on the default account, ahead of its pace, while the seat's twin is behind.

    A read-only run without review flags takes the same choice. An account the resolver named still wins.
    """
    from lu_machinery.agent_runtime import agy_accounts
    from lu_machinery.dispatcher import pool_selector

    now = datetime.now(UTC)
    rows = {f"{agent}:{label}": {
        "route": {"agent": agent, "account": label}, "status": "cool", "target_model": "rolling", "used_pct": used,
        "weekly_resets_at": (now + timedelta(days=2)).isoformat(), "pace_deficit_pct_per_hour": deficit,
    } for label, used, deficit in zip(labels, (92.0, 30.0), (-0.4, 1.1), strict=True)}
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {"generated_at": now.isoformat(), "pools": rows})
    monkeypatch.setattr(agy_accounts, "agy_accounts_configured", lambda: True)
    monkeypatch.setattr(admission, "default_account", lambda agent: (labels[0], "builtin"))
    monkeypatch.setattr(admission, "account_refusal", lambda agent, model, label, record: None)
    argv = ["dispatch", "--agent", agent, "--model", model, "--mode", "read-only", "--prompt", "x", *flags]

    args = cli.build_parser().parse_args(argv)
    record = cli.choose_account(args, agent)
    assert (record["chosen"], record["source"], record["reason"]) == (labels[1], "pace", "largest_deficit")
    assert getattr(args, f"{agent}_account") == labels[1]
    assert record["candidates"][labels[0]]["deficit_pct_per_hour"] == -0.4

    pinned = cli.build_parser().parse_args([*argv, f"--{agent}-account", labels[0], "--account-reason", "resolver"])
    assert cli.choose_account(pinned, agent)["source"] == "explicit"
    assert getattr(pinned, f"{agent}_account") == labels[0]


def test_review_account_meets_the_gates_of_a_review_not_of_other_work(monkeypatch):
    """Defect class: a plan stop that never binds reviews takes an account out of a review's pace choice."""
    from lu_machinery.agent_runtime import model_pause
    from lu_machinery.dispatcher import headroom, host_admission

    policy = {**model_pause.load_policy(), "headroom": [
        {"lane": "codex:b", "pattern": "gpt-*", "max_weekly_used_pct": 0.0}]}
    monkeypatch.setattr(model_pause, "load_policy", lambda *args, **kwargs: policy)
    monkeypatch.setattr(model_pause, "routing_budget_used_pct", lambda *args, **kwargs: 10.0)
    monkeypatch.setattr(admission, "codex_account", lambda agent, label: {"codex_account": label})
    monkeypatch.setattr(host_admission, "check_credit", lambda *args: None)
    monkeypatch.setattr(headroom, "check_runtime", lambda *args, **kwargs: None)
    record = {"mode": "read-only"}
    assert "MODEL_HEADROOM:" in str(admission.account_refusal("codex", "gpt-6.2-sol", "b-sub", record))
    assert admission.account_refusal("codex", "gpt-6.2-sol", "b-sub", {**record, "pr": 42, "risk": "high"}) is None


def test_unknown_pace_is_never_treated_as_a_preference():
    """Defect class: unknown pace treated as a preference.

    Account b is far behind pace, but the default account a has no current pace (a stale
    reading, or a Monitor that applied no reset model). An unread or old snapshot is unknown too.
    Each keeps the default and records why; none of them moves the dispatch to b.
    """
    from lu_machinery.dispatcher import pool_pace

    now = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)

    def pool(account, **row):
        return {"route": {"agent": "claude", "account": account}, "status": "cool", "target_model": "fixed_anchor",
                "required_burn_pct_per_hour": 2.0, "burn_pct_per_hour": 0.5, "pace_deficit_pct_per_hour": 1.5, **row}

    def budget(a, generated=now):
        return {"generated_at": generated.isoformat(), "pools": {"claude:a": a, "claude:b": pool("b")}}

    def choose(snapshot):
        return pool_pace.choose("claude", "a", snapshot, lambda label: None, now=now)

    for a in (pool("a", status="unknown", pace_deficit_pct_per_hour=None),
              pool("a", target_model=None, pace_deficit_pct_per_hour=0.1)):
        record = choose(budget(a))
        assert (record["chosen"], record["source"], record["reason"]) == ("a", "default", "pace_unknown:a")
        assert record["candidates"]["b"]["deficit_pct_per_hour"] == 1.5
    for snapshot, reason in ((None, "budget_unreadable"), (budget(pool("a"), now - timedelta(hours=1)), "budget_stale")):
        assert (choose(snapshot)["chosen"], choose(snapshot)["reason"]) == ("a", reason)


@pytest.mark.parametrize(("case", "reason"), [
    ("content", "language"), ("missing", "binding"), ("abbreviation", None), ("advisory-service", "advisory"),
])
def test_short_rules_never_skip_content_or_verification(tmp_path, monkeypatch, capsys, case, reason):
    """Trial selection cannot override the content seat or survive missing release evidence."""
    tasks = _refuse_side_effects(monkeypatch, tmp_path)
    argv = ["dispatch", "--agent", "codex", "--model", "gpt-6.3-astra", "--mode", "workspace-write",
            "--research-role", "author", "--research-task-family", "code", "--owned-path", "parser.py",
            "--prompt", "Full-send. Repair the parser."]
    if case == "abbreviation":
        with pytest.raises(SystemExit) as exc:
            cli.main([*argv, "--rul", "short"])
        assert exc.value.code == 2 and "spell --rules short explicitly" in capsys.readouterr().err
        return
    if case == "content":
        monkeypatch.setenv("LU_RULES_SEAT", "content")
    if case == "missing":
        monkeypatch.setattr(rules_core, "machinery_path", lambda _: tmp_path / "absent")
    if case == "advisory-service":
        argv.append("--print-advisory-binding")
    assert cli.main([*argv, "--rules", "short"]) == 2
    assert "short_rules_" + reason in capsys.readouterr().err
    if case == "advisory-service":
        assert not list(tasks.glob("*.json"))
    else:
        record, = tasks.glob("*.json")
        assert json.loads(record.read_text())["refusal_reason"] == "short_rules_" + reason


_EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
_WARNING = 'strict mode: missing type "object"'


def _failed_stream(*events, **fields):
    result = {"type": "result", "subtype": "success", "is_error": True, "result": _EXPIRED,
              "usage": {"input_tokens": 0, "output_tokens": 0}, "modelUsage": {}, "total_cost_usd": 0, **fields}
    return "\n".join(map(json.dumps, [*events, result]))


@pytest.mark.parametrize("worked,repaired", [(False, False), (False, True), (True, False)])
def test_expired_login_rechecks_admission_once_and_never_replays_work(headroom_box, monkeypatch, worked, repaired):
    """Defect class: the same stale invocation runs twice, work is repeated, or a stderr warning hides expiry."""

    admissions = []

    def admit(spec, invocation):
        admissions.append(spec.claude_account)
        if repaired and len(admissions) == 2:
            return invocation
        activity = [{"type": "tool_progress"}] if worked else []
        script = f"import sys; print({_WARNING!r},file=sys.stderr); print({_failed_stream(*activity)!r}); sys.exit(1)"
        return Invocation([sys.executable, "-c", script], None, invocation.env, None)

    monkeypatch.setattr(admission, "claude_launch", admit)
    record = headroom_box.supervise("b")
    assert admissions == ["b"] * (1 if worked else 2)
    assert record["status"] == ("done" if repaired else "failed")
    if not repaired:
        assert _EXPIRED in record["error"] and _WARNING not in record["error"]


def test_placed_claude_failure_reports_expiry_without_echoing_stderr(tmp_path):
    """Defect class: placement appends strict-mode noise to a generic exit and loses the authentication cause."""
    output = {"stdout": _failed_stream().encode(), "stderr": _WARNING.encode()}
    failures = []
    run = SimpleNamespace(imported_output=lambda n, name: output.get(name),
                          abandon=lambda status, error: failures.append((status, error)))
    spec = TaskSpec("peer", "claude", "m", None, "read-only", tmp_path, tmp_path / "p", tmp_path / "f", "b")
    worker._settle_placed_provider(run, spec, {}, SimpleNamespace(n=2, returncode=1),
                                   tmp_path / "stdout", tmp_path / "stderr", None)
    assert failures[0][0] == "failed" and _EXPIRED in failures[0][1] and _WARNING not in failures[0][1]


def test_retry_needs_an_unambiguous_prework_claude_expiry():
    """Defect class: a partial, malformed, already charged or ordinary model answer is replayed."""
    from lu_machinery.dispatcher.providers import claude

    first = _failed_stream()
    for stream in (first + "\n{}", "bad\n" + first, first + "\n" + first, _failed_stream(total_cost_usd=1),
                   _failed_stream(usage={"server_tool_use": {"future_requests": 1}}),
                   _failed_stream(usage={"input_tokens": 1}), _failed_stream(modelUsage={"other": {}}),
                   _failed_stream({"type": "assistant", "message": {"model": "claude-opus-5-6"}}),
                   _failed_stream({"type": "user", "message": {"content": [{"type": "tool_result"}]}}),
                   _failed_stream(is_error=False), _failed_stream(result="some other error")):
        parsed = claude.parse(stream, _EXPIRED, 1, None)
        assert not getattr(parsed, "retry_login", False)
    first = _failed_stream(usage={"input_tokens": 0, "output_tokens": 0, "iterations": [], "speed": "standard"})
    parsed = claude.parse(first, _WARNING, 1, None, output_schema={"type": "object"})
    assert getattr(parsed, "retry_login", False) and parsed.text is None


def test_confined_login_has_no_renewal_key_and_guard_still_binds_access(accounts, monkeypatch, tmp_path):  # noqa: F811
    """Defect class: the boundary mounts a renewable login or its projection breaks the exact access-token guard."""
    from lu_machinery.agent_runtime import env_sanitize
    from lu_machinery.dispatcher import write_boundary

    spec, invocation = _labelled(accounts, monkeypatch, mode="read-only")
    invocation.env[write_boundary.BROKER_ENV] = write_boundary._BROKER_INSIDE
    admitted = worker._admit_invocation(spec, invocation, {})
    args = SimpleNamespace(claude_login=str(accounts.config_dir), worktree=spec.worktree, scratch=tmp_path, mode=spec.mode)
    boundary = write_boundary._Boundary(args, {})
    projection, reads = boundary._claude_login(accounts.home, spec.worktree)
    (access,) = reads
    assert set(access.iterdir()) == {access / ".credentials.json"}
    file = projection[0] / ".credentials.json"
    assert file.exists()
    credential = json.loads(file.read_text())
    assert "refreshToken" not in credential["claudeAiOauth"]
    assert credential["claudeAiOauth"]["accessToken"] == accounts.bound_token
    assert "--credential" not in write_boundary.launcher(spec, admitted, tmp_path / "task.json")
    accounts.config_dir.rename(tmp_path / "original")
    projection[0].rename(accounts.config_dir)
    # Model the read-only directory mount above the private configuration.
    (tmp_path / "original" / access.name).rename(access)
    command = dict(cwd=spec.worktree, env=admitted.env, input=admitted.stdin, capture_output=True, timeout=30)
    assert subprocess.run(admitted.argv, check=False, **command).returncode == 0
    # Swap in the other account's actual projection. Only the access token should differ.
    args.claude_login = str(accounts.home / ".claude")
    default, other_invocation = _labelled(accounts, monkeypatch, label="a", mode="read-only")
    other_invocation.env[write_boundary.BROKER_ENV] = write_boundary._BROKER_INSIDE
    worker._admit_invocation(default, other_invocation, {})
    other, _ = boundary._claude_login(accounts.home, spec.worktree)
    replacement = other[0] / ".credentials.json"
    assert json.loads(replacement.read_text())["claudeAiOauth"] == {
        **credential["claudeAiOauth"], "accessToken": accounts.default_token,
    }
    replacement.replace(accounts.config_dir / ".credentials.json")
    assert subprocess.run(admitted.argv, check=False, **command).returncode == env_sanitize.CLAUDE_LAUNCH_GUARD_EXIT


@pytest.mark.parametrize("label", ["a", "b"])
def test_writer_uses_only_selected_access_for_cli_auth(accounts, monkeypatch, label):  # noqa: F811
    """Defect class: an unconfined writer invokes Claude's automatic token exchange."""
    spec, invocation = _labelled(accounts, monkeypatch, label=label)
    admitted = worker._admit_invocation(spec, invocation, {})
    expected = accounts.default_token if label == "a" else accounts.bound_token
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in admitted.env
    assert expected not in admitted.env.values()
    view = Path(admitted.env["CLAUDE_CONFIG_DIR"])
    record = json.loads((view / ".credentials.json").read_text())["claudeAiOauth"]
    assert record["accessToken"] == expected and record["subscriptionType"] == "max"
    assert "refreshToken" not in record
    assert "CLAUDE_CODE_OAUTH_REFRESH_TOKEN" not in admitted.env
    assert expected not in repr(admitted.argv)


def test_second_writer_starts_without_policy_pollution_but_foreign_cache_still_refuses(accounts, monkeypatch):  # noqa: F811
    """Defect class: hiding the plan triggers a policy fetch that prevents the next start."""
    for _ in range(2):
        spec, invocation = _labelled(accounts, monkeypatch)
        admitted = worker._admit_invocation(spec, invocation, {})
        subprocess.run(admitted.argv, env=admitted.env, cwd=spec.worktree, input=admitted.stdin,
                       capture_output=True, timeout=30, check=True)
    assert len(_calls(accounts, "run")) == 2
    _private_json(accounts.config_dir / "remote-settings.json", {})
    with pytest.raises(ValueError, match="claude_account_policy_cache_present"):
        worker._admit_invocation(*_labelled(accounts, monkeypatch), {})


@pytest.mark.parametrize("target", ["account", "worker"])
def test_writer_refuses_policy_link_appearing_after_admission(accounts, monkeypatch, target):  # noqa: F811
    """Defect class: a policy entry added to either input after verification evades the launch guard."""
    from lu_machinery.agent_runtime import env_sanitize

    spec, invocation = _labelled(accounts, monkeypatch)
    admitted = worker._admit_invocation(spec, invocation, {})
    root = accounts.config_dir if target == "account" else Path(admitted.env["CLAUDE_CONFIG_DIR"])
    (root / "remote-settings.json").symlink_to(root / "absent")
    result = subprocess.run(admitted.argv, env=admitted.env, cwd=spec.worktree, input=admitted.stdin,
                            capture_output=True, timeout=30, check=False)
    assert result.returncode == env_sanitize.CLAUDE_LAUNCH_GUARD_EXIT
    assert not _calls(accounts, "run")


@pytest.mark.parametrize("label", ["a", "b"])
@pytest.mark.parametrize("failure", ["identity", "spawn", "recovery"])
def test_unsent_exchange_keeps_verified_access_for_running_tasks(
    timed_logins, accounts, monkeypatch, label, failure,  # noqa: F811
):
    """Defect class: a timer tick that sends nothing logs out an already admitted task."""
    timer = timed_logins.timer
    if failure == "recovery":
        timed_logins.lost.touch()
        assert timer._claude_round(label, renew=True)[0]["code"] == "claude_account_renewal_unknown"
    admitted = worker._admit_invocation(*_labelled(accounts, monkeypatch, label=label), {})
    view = Path(admitted.env["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
    before = view.read_bytes()

    def unavailable(*args, **kwargs):
        raise timer.ClaudeAccountRefused("claude_account_identity_unavailable")

    if failure == "identity":
        monkeypatch.setattr(timer.claude, "_claude_selected_identity", unavailable)
        expected = "claude_account_identity_unavailable"
    elif failure == "spawn":
        monkeypatch.setattr(timer.claude, "_run_claude_renewal", lambda *_: False)
        expected = "claude_account_renewal_failed"
    else:
        expected = "claude_account_renewal_unknown"
    report, renewed = timer._claude_round(label, renew=True)
    assert not renewed and report["code"] == expected
    assert view.exists() and view.read_bytes() == before
    if failure == "recovery":
        assert timed_logins.calls.read_text().split() == [label]
    else:
        assert not timed_logins.calls.exists()


def test_rejected_rotation_leaves_no_access_for_a_running_task(timed_logins, accounts, monkeypatch):  # noqa: F811
    """Defect class: a running task can read a rejected replacement or fall back to a revoked login."""
    admitted = worker._admit_invocation(*_labelled(accounts, monkeypatch), {})
    view = Path(admitted.env["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
    assert view.exists()
    cli = timed_logins.renew_cli
    cli.write_text(cli.read_text().replace('subscriptionType="max"', 'subscriptionType="pro"'))
    assert timed_logins.timer._claude_round("b", renew=True)[0]["code"] == "claude_account_renewal_refused"
    assert not view.exists()
    assert timed_logins.calls.read_text().split() == ["b"]


@pytest.mark.parametrize("label", ["a", "b"])
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_running_task_sees_verified_rotation_without_receiving_renewal(
    timed_logins, accounts, monkeypatch, tmp_path, label, mode,  # noqa: F811
):
    """Defect class: the same open task keeps the revoked access, or reads unverified access during renewal."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from lu_machinery.dispatcher import write_boundary

    spec, invocation = _labelled(accounts, monkeypatch, label=label, mode=mode)
    if mode == "read-only":
        invocation.env[write_boundary.BROKER_ENV] = write_boundary._BROKER_INSIDE
    admitted = worker._admit_invocation(spec, invocation, {})
    if mode == "read-only":
        args = SimpleNamespace(claude_login=str(timed_logins.homes[label]), worktree=spec.worktree, scratch=tmp_path, mode=mode)
        projection, _ = write_boundary._Boundary(args, {})._claude_login(accounts.home, spec.worktree)
        view = projection[0]
    else:
        view = Path(admitted.env.get("CLAUDE_CONFIG_DIR") or timed_logins.homes[label])
    access = view / ".credentials.json"
    timer = timed_logins.timer
    prove = timer._prove_claude_login
    verifying, finish, reading = Event(), Event(), Event()

    def pause(record, account):
        if timed_logins.calls.exists():
            verifying.set()
            assert finish.wait(10)
        prove(record, account)

    def read():
        reading.set()
        return json.loads(access.read_text())["claudeAiOauth"]

    before = read()
    reading.clear()
    monkeypatch.setattr(timer, "_prove_claude_login", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        renewed = pool.submit(timer._claude_round, label, renew=True)
        try:
            assert verifying.wait(10)
            # A non-blocking open proves the kernel is holding readers until verification.
            with pytest.raises(BlockingIOError):
                os.close(os.open(access, os.O_RDONLY | os.O_NONBLOCK))
            waiting = pool.submit(read)
            assert reading.wait(10)
        finally:
            finish.set()
        assert renewed.result()[1]
        during = waiting.result()
    assert during == read()
    assert during["accessToken"] != before["accessToken"]
    assert all("refreshToken" not in item for item in (before, during))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in admitted.env
    assert timed_logins.calls.read_text().split() == [label]


def test_placed_expiry_relaunches_once_on_the_same_peer(tmp_path, monkeypatch):
    """Defect class: the sealed no-work expiry ends a peer run or gives the next launch its own retry budget."""
    starts, failures = [], []
    state = {"h": "c" * 24, "status": "running", "launches": {}}

    def start(n, digest):
        starts.append((n, digest))
        return SimpleNamespace(n=n, returncode=1)

    def abandon(status, message):
        state["status"] = status
        failures.append(message)

    run = SimpleNamespace(prepare=lambda data: True, hands=object(), settings=SimpleNamespace(upload_budget_bytes=512),
                          read=lambda: state, start=start, cancel_marked=lambda: False, abandon=abandon,
                          imported_output=lambda n, name: {"stdout": _failed_stream().encode()}.get(name))
    monkeypatch.setattr(worker.placement, "launch_blobs", lambda *_a, **_kw: {"prompt": b"test"})
    monkeypatch.setattr(worker.placement, "upload", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.store, "replace", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker, "communicate", lambda *_a, **_kw: None)
    spec = TaskSpec("peer", "claude", "m", None, "read-only", tmp_path, tmp_path / "p", tmp_path / "f", "b")
    worker._supervise_placed_provider(run, spec, {"placement_prepare": {}, "run_nonce": "a" * 32}, tmp_path / "task",
                                     tmp_path / "stdout", tmp_path / "stderr", 100, None, lambda: False)
    assert [n for n, _ in starts] == [1, 2] and starts[0][1] == starts[1][1]
    assert len(failures) == 1 and _EXPIRED in failures[0]


@pytest.mark.parametrize("parent", ["a", "b"])
def test_worker_login_cannot_override_a_child_account_or_refuse_a_label(accounts, monkeypatch, parent):  # noqa: F811
    """Defect class: the parent writer's pinned login reaches a supervisor or blocks a labelled child."""
    from lu_machinery.agent_runtime.attempt_boundary import linux_claude_auth

    spec, invocation = _labelled(accounts, monkeypatch, label=parent)
    admitted = worker._admit_invocation(spec, invocation, {})
    for name, value in admitted.env.items():
        if name.startswith(("CLAUDE_", "LU_CLAUDE_")):
            monkeypatch.setenv(name, value)
    child = worker._supervisor_trace_env({})
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in child and "CLAUDE_CONFIG_DIR" not in child
    assert admission.claude_account("claude", "b")["claude_account"] == "b"
    assert linux_claude_auth("a") == {"CLAUDE_CODE_OAUTH_TOKEN": accounts.default_token}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-override")
    with pytest.raises(ValueError, match="claude_account_ambient_conflict"):
        admission.claude_account("claude", "b")


def test_expired_login_deadline_during_fresh_admission_never_crashes_a_writer(headroom_box, monkeypatch):
    """Defect class: the retry spends the deadline before settlement locals have been assigned."""
    import time

    admissions = []
    clock = SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=time.sleep)
    monkeypatch.setattr(worker, "time", clock)

    def admit(spec, invocation, **kwargs):
        admissions.append(spec.claude_account)
        if len(admissions) == 2:
            clock.monotonic = lambda: time.monotonic() + 60
        script = f"import sys; print({_failed_stream()!r}); sys.exit(1)"
        return Invocation([sys.executable, "-c", script], None, invocation.env, None)

    monkeypatch.setattr(admission, "claude_launch", admit)
    record = headroom_box.supervise("b", mode="workspace-write")
    assert admissions == ["b", "b"]
    assert record["status"] == "timeout" and _EXPIRED in record["error"]
