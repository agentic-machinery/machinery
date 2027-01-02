"""DeepSeek V4.1 Flash runs on an explicit endpoint, refused before spawn when it cannot be paid for (#12376)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.api import model_stats_rows
from lu_machinery.api import subscription_usage as usage
from lu_machinery.dispatcher import checks, cli, git, runtime_context, store, worker, write_boundary
from lu_machinery.dispatcher.providers import opencode
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.orchestration import dispatch_isolation
from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES
from tests.helpers.product_tree import configured_roots  # noqa: F401

OPENROUTER_MODEL = "openrouter/deepseek/deepseek-v4.1-flash"
US_PROVIDERS = ["fireworks/us", "baseten/us", "inference-net/us"]  # CTO allow-list, model-assignment.md
SAVANT_FLAGS = ("--agent", "opencode", "--model", "subq-savant-1.4", "--provider", "subq", "--research-role", "test")


@pytest.fixture
def spec(tmp_path):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Reply with exactly: ready\n", encoding="utf-8")
    return TaskSpec("oc", "opencode", "deepseek-v4.1-flash", "high", "read-only", tmp_path, prompt, tmp_path / "final")


@pytest.fixture
def funded(monkeypatch):
    """Both endpoints receive only presence and balance from the private boundary."""
    keys = {"deepseek": True, "openrouter": True}
    balances = {"deepseek": 3.0, "openrouter": 7.0}
    module = SimpleNamespace(
        api_key_present=lambda provider: bool(keys[provider]),
        prepaid_remaining_usd=lambda provider, **kw: balances[provider],
    )
    monkeypatch.setattr(usage, "_private_usage", lambda: module)
    checked = []

    def resolve(env, content):
        checked.append(json.loads(content))
        return checked[-1]

    monkeypatch.setattr(opencode, "_resolved_config", resolve)
    monkeypatch.setattr(opencode, "_project_config", lambda *a: [])
    return SimpleNamespace(keys=keys, balances=balances, checked=checked)


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    # The dispatch repository is public; every configured private repository resolves elsewhere.
    monkeypatch.setattr(git, "resolve_repo", lambda key: (
        (tmp_path, dict(key="public", github="example/public")) if key in (None, "public")
        else (tmp_path / "private" / key, dict(key=key, github=f"example/{key}"))))
    monkeypatch.setattr(git, "worktree_plan", lambda *a: (tmp_path / "planned", "deepseek/oc", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(checks, "check_resources", lambda _: None)
    start = Mock(side_effect=lambda spec, record, prompt, timeout: store.create(
        {**record, "pid": os.getpid(), "process_start": worker._identity(os.getpid())}, prompt,
    ))
    monkeypatch.setattr(worker, "start", start)

    def invoke(*flags, expected=0, task_id="oc", refusal=None):
        before = {record["task_id"] for record in store.list_tasks()}
        assert cli.main(["dispatch", "--agent", "deepseek", "--model", "deepseek-v4.1-flash", "--task-id", task_id,
                         "--mode", "read-only", "--prompt", "Reply with exactly: ready", *flags]) == expected
        if expected:
            start.assert_not_called()
            git.create_worktree.assert_not_called()
            new = [record for record in store.list_tasks() if record["task_id"] not in before]
            assert store.read(task_id, missing_ok=True) is None
            if refusal is None:
                assert new == []
            else:
                [record] = new
                assert (record["requested_task_id"], record["status"], record["never_started_reason"]) == (
                    task_id, "failed", refusal)
                assert record["provider_pgid"] is None and record["usage"] is None
                assert "admission_hold" not in record and "prompt_file" not in record
            return None
        return store.read(task_id)

    return invoke


@pytest.mark.parametrize("effort", [None, "high"])
def test_openrouter_build_pins_v41_flash_and_allow_list(spec, funded, dispatch, effort):
    invocation = runtime_context.build(replace(spec, provider="openrouter", effort=effort), {})
    argv = invocation.argv
    assert argv[argv.index("--model") + 1] == OPENROUTER_MODEL
    assert argv[argv.index("--variant") + 1] == "high"
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    assert config["small_model"] == OPENROUTER_MODEL  # the title call never reaches another model
    assert config["enabled_providers"] == ["openrouter"]  # no other provider is reachable
    assert {agent["model"] for agent in config["agent"].values()} == {OPENROUTER_MODEL}
    openrouter = config["provider"]["openrouter"]
    assert openrouter["whitelist"] == list(openrouter["models"]) == ["deepseek/deepseek-v4.1-flash"]
    model = openrouter["models"]["deepseek/deepseek-v4.1-flash"]
    routing = {"only": US_PROVIDERS, "allow_fallbacks": False, "data_collection": "deny"}
    assert model["id"] == "deepseek/deepseek-v4.1-flash"
    assert model["options"]["provider"] == model["variants"]["high"]["provider"] == routing
    assert json.loads(invocation.env["OPENCODE_PERMISSION"])["edit"] == "deny"  # read-only lock unchanged
    assert dispatch("--provider", "openrouter")["provider"] == "openrouter"


@pytest.mark.parametrize(("effort", "variant"), [(None, "high"), ("low", "low"), ("high", "high"), ("max", "max")])
def test_direct_api_build_selects_requested_variant(spec, funded, dispatch, effort, variant):
    flags = () if effort is None else ("--effort", effort)
    record = dispatch(*flags)
    assert (record["provider"], record["effort"]) == ("deepseek", effort)
    for provider in (None, "deepseek"):
        invocation = runtime_context.build(replace(spec, provider=provider, effort=record["effort"]), {})
        assert invocation.argv[invocation.argv.index("--model") + 1] == "deepseek/deepseek-flash"
        assert invocation.argv[invocation.argv.index("--variant") + 1] == variant
        assert "provider" not in json.loads(invocation.env.get("OPENCODE_CONFIG_CONTENT", "{}"))


@pytest.mark.parametrize(("provider", "effort"), [
    ("deepseek", "medium"), ("deepseek", ""), ("deepseek", "HIGH"), ("deepseek", "high\n"),
    ("openrouter", "medium"), ("openrouter", "none"), ("openrouter", "low"), ("openrouter", "max"),
])
def test_opencode_build_refuses_effort_without_an_allowed_variant(spec, provider, effort):
    with pytest.raises(ValueError, match=f"opencode_effort_refused: {provider} does not offer effort"):
        runtime_context.build(replace(spec, provider=provider, effort=effort), {})


@pytest.mark.parametrize("provider", ["deepseek", "openrouter"])
@pytest.mark.parametrize("tool", ["bash", "webfetch"])
def test_opencode_read_only_allows_shell_and_webfetch(spec, provider, tool):
    """Defect class (#24 AC-02 and AC-02c): OpenCode blocks tools that the boundary can contain."""
    invocation = opencode.build(replace(spec, provider=provider), {})
    permissions = json.loads(invocation.env["OPENCODE_PERMISSION"])
    assert permissions.get(tool) == "allow"
    assert permissions["edit"] == permissions["task"] == "deny"
    assert "--auto" not in invocation.argv


@pytest.mark.parametrize("provider", ["deepseek", "openrouter"])
def test_opencode_read_only_sources_uses_the_boundary_relay(
    spec, tmp_path, configured_roots, monkeypatch, provider,  # noqa: F811
):
    """Defect class (#24 AC-02b): the read-only run gets no Sources projection or reader permissions."""
    spec = replace(spec, provider=provider, options={"research_task_family": "ukrainian-review"})
    invocation = opencode.build(spec, {})
    config = json.loads(invocation.env.get("OPENCODE_CONFIG_CONTENT", "{}"))
    assert invocation.env["OPENCODE_DISABLE_PROJECT_CONFIG"] == invocation.env["OPENCODE_PURE"] == "1"
    assert invocation.env["npm_config_offline"] == "true"
    assert config.get("mcp", {}).get("sources") == {
        "type": "local", "command": write_boundary.sources_command(), "enabled": True,
    }
    permissions = json.loads(invocation.env["OPENCODE_PERMISSION"])
    readers, writers = sources_tool_sets()
    assert permissions["sources_*"] == "deny"
    assert all(permissions[f"sources_{name}"] == "allow" for name in readers)
    assert all(permissions[f"sources_{name}"] == "deny" for name in writers)
    assert list(permissions).index("sources_*") < list(permissions).index("sources_verify_word")

    monkeypatch.setattr(write_boundary.shutil, "which", lambda *args, **kwargs: "/usr/bin/true")
    launcher = write_boundary.launcher(spec, invocation, tmp_path / "task.json")
    assert launcher[launcher.index("--sources-mcp") + 1] == "opencode"


@pytest.mark.parametrize("options", [{"research_task_family": "ukrainian-review"}, {"research_track": "l2-uk"}])
def test_opencode_read_only_ukrainian_refuses_without_sources(spec, tmp_path, monkeypatch, options):
    """Defect class (#24 AC-02b): a Ukrainian-content read-only task starts without a Sources tools partition."""
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    with pytest.raises(ValueError, match=r"^sources_mcp_unavailable:"):
        opencode.build(replace(spec, options=options), {})


@pytest.mark.parametrize("selected", ["deepseek", "openrouter"])
def test_missing_endpoint_access_refused_before_spawn(funded, dispatch, capsys, selected):
    funded.keys[selected] = None
    dispatch("--provider", selected, expected=2, refusal="route_eligibility")
    err = capsys.readouterr().err
    assert f"opencode_endpoint_no_access: {selected} has no configured API key" in err
    assert "stub-" not in err


@pytest.mark.parametrize(("provider", "effort", "allowed"), [
    ("deepseek", "medium", "low, high, max"),
    ("openrouter", "low", "high"),
])
def test_endpoint_refuses_unsupported_effort_before_worktree(funded, dispatch, capsys, provider, effort, allowed):
    """Defect class: dispatch creates a worktree for a route that cannot honor the requested effort."""
    dispatch("--provider", provider, "--effort", effort, expected=2, refusal="route_eligibility")
    assert (
        f"opencode_effort_refused: {provider} does not offer effort {effort!r}; allowed: {allowed}"
        in capsys.readouterr().err.splitlines()[0]
    )


@pytest.mark.parametrize(("provider", "effort"), [("deepseek", "max"), ("openrouter", "high")])
def test_endpoint_admits_supported_effort_unchanged(funded, dispatch, provider, effort):
    record = dispatch("--provider", provider, "--effort", effort)
    assert (record["provider"], record["effort"]) == (provider, effort)


@pytest.mark.parametrize("selected", ["deepseek", "openrouter"])
@pytest.mark.parametrize("balance", [0.99, None])
def test_below_floor_refused_before_spawn(funded, dispatch, capsys, selected, balance):
    funded.balances[selected] = balance
    dispatch("--provider", selected, expected=2, refusal="route_eligibility")
    err = capsys.readouterr().err
    if balance is None:
        assert f"opencode_endpoint_balance_unknown: {selected} balance could not be read" in err
    else:
        assert f"opencode_endpoint_below_floor: {selected} balance $0.99 is below the $1.00 floor" in err
    other = ({"deepseek", "openrouter"} - {selected}).pop()
    funded.balances[other] = 1.00  # the other endpoint exactly at its floor is admitted, never substituted
    assert opencode.endpoint_refusal(other) is None


@pytest.mark.parametrize("provider", ["openrouter/deepseek", "DeepSeek", "native"])
def test_unknown_provider_refused(spec, funded, dispatch, capsys, provider):
    with pytest.raises(ValueError, match="opencode_endpoint_unknown"):
        opencode.build(replace(spec, provider=provider), {})
    dispatch("--provider", provider, expected=2)
    assert "opencode_endpoint_unknown" in capsys.readouterr().err


@pytest.mark.parametrize("provider", ["deepseek", "openrouter"])
def test_endpoint_absent_private_binding_refuses_without_credential_fallback(monkeypatch, provider):
    monkeypatch.setattr(usage, "_private_usage", lambda: None)
    assert opencode.endpoint_refusal(provider) == (
        f"opencode_endpoint_balance_unknown: {provider} balance could not be read"
    )


def test_savant_pins_wire_options_and_records_effort(spec, dispatch, monkeypatch, tmp_path):
    from lu_machinery.dispatcher.change_report import TEXT
    key_file = tmp_path / "test.key"
    key_file.write_text("fixture-key\n", encoding="ascii")
    key_file.chmod(0o600)
    monkeypatch.setenv("LU_SUBQ_API_KEY_FILE", str(key_file))
    monkeypatch.setattr(opencode, "_savant_runtime_refusal", lambda env: None)
    head = "a" * 40
    record = dispatch(*SAVANT_FLAGS, "--data-class", "public-code", "--research-role", "advisory",
                      "--pinned-head", head, task_id="oc-public")
    assert (record["provider"], record["model"], record["effort"]) == ("subq", "subq-savant-1.4", "high")
    trial = replace(spec, provider=record["provider"], model=record["model"], effort=record["effort"],
                    options=record["options"])
    invocation = runtime_context.build(trial, {"DEEPSEEK_API_KEY": "other-fixture-key"})
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    assert config["model"] == config["small_model"] == "subq/subq-savant-1.4"
    assert config["enabled_providers"] == ["subq"]
    # A public class reads the boundary's snapshot of the published start commit with the read-only file tools
    # only; every other tool and any path outside the snapshot stay denied.
    assert config["permission"] == {"*": "deny", "external_directory": "deny", "read": "allow", "grep": "allow",
                                    "glob": "allow"}
    assert invocation.argv[invocation.argv.index("--dir") + 1] == write_boundary.SNAPSHOT_INSIDE
    provider = config["provider"]["subq"]
    assert provider["env"] == ["SUBQ_API_KEY"]
    assert provider["options"] == {"baseURL": "https://api.subq.ai/v1"}
    model = provider["models"]["subq-savant-1.4"]
    assert model["options"] == {"reasoningEffort": "high"}
    assert model["limit"] == {"context": 4_000_000, "output": 64_000}
    assert invocation.env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] == "64000"
    assert "DEEPSEEK_API_KEY" not in invocation.env
    assert "fixture-key" not in invocation.env["OPENCODE_CONFIG_CONTENT"]
    assert invocation.stdin == TEXT.encode() + b"Reply with exactly: ready\n"
    assert all("ready" not in arg for arg in invocation.argv)
    override = opencode.build(replace(trial, options={**trial.options, "max_tokens": "12345"}), {})
    assert override.env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] == "12345"
    private = dispatch(*SAVANT_FLAGS, "--data-class", "private-code", "--repo", "infra-private",
                       "--effort", "max", task_id="oc-private-max")
    assert private["effort"] == "max"
    private_trial = replace(trial, task_id="oc-private-max", effort=private["effort"], options=private["options"])
    invocation = runtime_context.build(private_trial, {})
    private_config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    model = private_config["provider"]["subq"]["models"]["subq-savant-1.4"]
    assert model["options"] == {"store": False, "reasoningEffort": "max"}
    # A private class keeps every tool disabled: the prompt is its only input.
    assert private_config["permission"] == {"*": "deny"}
    assert invocation.argv[invocation.argv.index("--dir") + 1] == "/tmp"
    assert invocation.stdin == TEXT.encode() + b"Reply with exactly: ready\n"
    store.record_path(record["task_id"]).with_suffix(".result").write_text(json.dumps({
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "correct", "explanation": "No findings.", "confidence": 1},
        "findings": [],
    }), encoding="utf-8")
    store.replace({**record, "status": "done"})
    store.replace({**private, "status": "failed"})
    rows, _ = model_stats_rows.read_rows(tmp_path)
    assert {(row["model"], row["effort"], row["status"]) for row in rows} == {
        ("subq-savant-1.4", "high", "done"), ("subq-savant-1.4", "max", "failed"),
    }
    review = next(row for row in rows if row["task_id"] == record["task_id"])
    assert review["review"] == {"verdict": "correct", "priorities": {}, "blocking_paths": []}
    assert review["pinned_head"] == head and review["pr"] is None
    spec.prompt_file.write_text("Do not send fixture-key", encoding="utf-8")
    with pytest.raises(ValueError, match="savant_prompt_refused"):
        runtime_context.build(private_trial, {})


def test_savant_uses_host_key_file_when_worker_has_no_override(spec, tmp_path, monkeypatch, dispatch):
    key_file = tmp_path / "configured key"
    key_file.write_text("fixture-key\n", encoding="ascii")
    key_file.chmod(0o600)
    monkeypatch.delenv("LU_SUBQ_API_KEY_FILE", raising=False)
    monkeypatch.delenv("SUBQ_API_KEY", raising=False)
    monkeypatch.setattr(opencode, "_savant_runtime_refusal", lambda env: None)
    monkeypatch.setattr(dispatch_isolation, "user_manager_env", lambda env: env)
    manager = Mock(return_value=SimpleNamespace(
        returncode=0,
        stdout=json.dumps({"type": "as", "data": [f"LU_SUBQ_API_KEY_FILE={key_file}"]}).encode(),
    ))
    monkeypatch.setattr(opencode, "subprocess", SimpleNamespace(**{**vars(opencode.subprocess), "run": manager}))

    record = dispatch(*SAVANT_FLAGS, "--data-class", "public-code")
    trial = replace(spec, provider=record["provider"], model=record["model"], options=record["options"])
    invocation = runtime_context.build(trial, {})

    assert invocation.env["SUBQ_API_KEY"] == "fixture-key"
    assert "SUBQ_API_KEY" not in os.environ
    assert b"fixture-key" not in invocation.stdin
    assert "fixture-key" not in invocation.env["OPENCODE_CONFIG_CONTENT"]
    record_bytes = store.record_path(record["task_id"]).read_bytes()
    assert b"fixture-key" not in record_bytes
    assert os.fsencode(key_file) not in record_bytes
    assert manager.call_count == 2


def test_savant_refuses_secrets_or_unknown_data_before_spawn(dispatch, capsys):
    for flags in (("--data-class", "secret"), ("--data-class", "credentials"), ("--data-class", "unknown"), ()):
        dispatch(*SAVANT_FLAGS, *flags, expected=2, refusal="route_eligibility")
        assert "savant_data_class_refused" in capsys.readouterr().err
    dispatch(*SAVANT_FLAGS, "--data-class", "public-code", "--repo", "infra-private", expected=2,
             refusal="route_eligibility")
    assert "savant_repository_refused" in capsys.readouterr().err
    # A private class reads no files, so naming paths is refused at dispatch, before any record exists.
    dispatch(*SAVANT_FLAGS, "--data-class", "private-code", "--repo", "infra-private", "--read-path", "docs",
             expected=2)
    assert "savant_read_path_refused" in capsys.readouterr().err


def test_savant_refuses_review_of_record_before_spawn(dispatch, capsys):
    assert all(candidate.concrete_model != "subq-savant-1.4" for candidate in REVIEW_CANDIDATES.values())
    dispatch(*SAVANT_FLAGS, "--data-class", "public-code", "--risk", "high", "--require-review-verdict", expected=2,
             refusal="route_eligibility")
    assert "holds no review, critique or approval role" in capsys.readouterr().err
    dispatch(*SAVANT_FLAGS, "--data-class", "public-code", "--mode", "workspace-write", expected=2,
             refusal="route_eligibility")
    assert "savant_role_refused: a write run needs --research-role implementation" in capsys.readouterr().err
    dispatch(*SAVANT_FLAGS, "--data-class", "public-code", "--effort", "medium", expected=2,
             refusal="route_eligibility")
    assert "does not offer effort 'medium'" in capsys.readouterr().err


pytestmark = pytest.mark.usefixtures("configured_roots")


def _published_repository(tmp_path, files, links=()):
    """A fixture repository whose commit is on ``refs/remotes/origin/main``, as a fetched public branch is."""
    import subprocess

    repository = tmp_path / "public"
    for name, data in files.items():
        (repository / name).parent.mkdir(parents=True, exist_ok=True)
        (repository / name).write_bytes(data)
    for name, target in links:
        (repository / name).symlink_to(target)

    def run(*args):
        return subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True,
                              text=True, timeout=60, env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
                                              "GIT_CONFIG_GLOBAL": os.devnull}).stdout.strip()

    run("init", "-q", "-b", "main")
    run("add", "-A")
    run("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-q", "-m", "fixture")
    commit = run("rev-parse", "HEAD")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True, timeout=60)
    run("remote", "add", "origin", remote.as_uri())
    run("push", "-q", "origin", "main")
    return repository, commit, run


def test_savant_snapshot_holds_only_published_regular_files(tmp_path, monkeypatch):
    """Defect class: a public Savant run's tools reach Git metadata, secrets, links or unpublished work (C2, C4)."""
    secret = b"EXCLUDED-CONTENT"
    files = {
        "src/allowed.py": b"ALLOWED = 1\n", "docs/guide.md": b"# Guide\n",
        ".env": secret, "config/.env.local": secret, "keys/id_ed25519": secret, "keys/server.pem": secret,
        "secrets/token.txt": secret, "app/credentials.json": secret, ".ssh/config": secret, "deploy/site.key": secret,
        "AGENTS.md": secret, "nested/CLAUDE.md": secret, "opencode.json": secret, ".opencode/agent.md": secret,
        "docs/CONTEXT.md": secret, "home/auth.json": secret, "home/.credentials.json": secret, "prod.env": secret,
        ".gitconfig": secret, ".mcp.json": secret, "config/settings.ini": b"api = opaque-fixture-value-0123456789\n",
        "config/subq.txt": b"subq = k3y\n", "docs/howto.md": b"Run as fixtureacct.\n",
        "docs/notes.txt": b"-----BEGIN OPENSSH PRIVATE KEY-----\n" + secret,
        "src/token.py": b"TOKEN = 'ghp_" + b"A" * 36 + b"'\n" + secret,
    }
    repository, commit, run = _published_repository(tmp_path, files, links=[("link.py", "src/allowed.py"),
                                                                             ("outside", "/etc")])
    # Only a registered public origin is trusted; the fixture's bare remote stands in for it.
    with pytest.raises(write_boundary.Refused, match="origin is not a registered public repository"):
        write_boundary._snapshot(repository, commit, [], tmp_path / "unregistered", 1024)
    # The fixture's bare remote stands in for GitHub's anonymous listing of a registered public repository.
    monkeypatch.setattr(write_boundary, "_public_origin", lambda _repository: "example/public")
    monkeypatch.setattr(write_boundary, "_remote_tips", lambda slug: {
        ref: oid for oid, ref in (line.split("\t") for line in run("ls-remote", "origin", "refs/heads/*").splitlines())})
    # The host's account names come from its needles file; the test owns that file. Sentence punctuation beside a
    # name is a word boundary ("Run as fixtureacct." is screened).
    needles = tmp_path / "needles.json"
    needles.write_text('{"schema_version": 1, "run_users": ["fixtureacct"], "home_dirs": []}', encoding="utf-8")
    monkeypatch.setenv("LU_OPSEC_NEEDLES_FILE", str(needles))
    # An opaque credential the launcher holds (the run's SubQ key, for one) is screened by its exact value.
    monkeypatch.setenv("FIXTURE_API_KEY", "opaque-fixture-value-0123456789")
    monkeypatch.setenv("SUBQ_API_KEY", "k3y")  # the configured SubQ key, however short
    target = tmp_path / "snapshot"
    info = write_boundary._snapshot(repository, commit, [], target, 1024)
    written = {path.relative_to(target).as_posix(): path for path in target.rglob("*") if path.is_file()}
    assert sorted(written) == ["docs/guide.md", "src/allowed.py"]
    assert not any(path.is_symlink() for path in target.rglob("*"))
    assert all(secret not in path.read_bytes() for path in written.values())
    assert all(path.stat().st_mode & 0o777 == 0o400 for path in written.values())
    # 18 excluded names and 2 links leave before reading; 5 files leave for a key, a token, a known secret or an
    # account name.
    assert info["files"] == 2 and info["left_out"] == 25 and info["commit"] == commit
    # --read-path narrows it to the named directory.
    narrowed = write_boundary._snapshot(repository, commit, ["docs"], tmp_path / "narrow", 1024)
    assert narrowed["files"] == 1 and (tmp_path / "narrow" / "docs" / "guide.md").is_file()
    # Fail closed, each with its reason: a path naming nothing, an over-cap tree and an unpublished commit.
    with pytest.raises(write_boundary.Refused, match="a --read-path names no readable file"):
        write_boundary._snapshot(repository, commit, ["missing"], tmp_path / "missing", 1024)
    with pytest.raises(write_boundary.Refused, match="exceed 10 bytes or 20000 files; name the task's files"):
        write_boundary._snapshot(repository, commit, [], tmp_path / "small", 10)
    # The tree listing itself is bounded, excluded entries included, before any cap is checked.
    listing_cap = write_boundary.MAX_TREE_LISTING_BYTES
    monkeypatch.setattr(write_boundary, "MAX_TREE_LISTING_BYTES", 100)
    with pytest.raises(write_boundary.Refused, match="git ls-tree printed more than 100 bytes"):
        write_boundary._snapshot(repository, commit, [], tmp_path / "listing", 1024)
    monkeypatch.setattr(write_boundary, "MAX_TREE_LISTING_BYTES", listing_cap)
    (repository / "src" / "allowed.py").write_bytes(b"UNPUBLISHED = 1\n")
    run("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qam", "local only")
    with pytest.raises(write_boundary.Refused, match="no branch of the public remote contains the start commit"):
        write_boundary._snapshot(repository, run("rev-parse", "HEAD"), [], tmp_path / "local", 1024)


def test_savant_launch_builds_the_snapshot_and_ceiling_only_for_public_classes(tmp_path, monkeypatch):
    """Defect class: a private Savant run gets file tools, or a public one runs without its bounds (C1, C3)."""
    from lu_machinery.dispatcher.types import Invocation

    monkeypatch.setattr(write_boundary.shutil, "which", lambda *args, **kwargs: "/usr/bin/true")
    base = TaskSpec("oc-launch", "opencode", "subq-savant-1.4", "high", "read-only", tmp_path, tmp_path / "prompt",
                    tmp_path / "final", provider="subq")
    invocation = Invocation(["opencode"], None, {}, None)
    public = write_boundary.launcher(replace(base, options={"data_class": "public-code",
                                                            "read_paths": '["lu_machinery/config"]'}),
                                     invocation, tmp_path / "task.json")
    public = public[:public.index("--")]
    assert public[public.index("--upload-ceiling") + 1] == str(opencode.SAVANT_UPLOAD_MAX_BYTES)
    assert public[public.index("--snapshot-bytes") + 1] == str(opencode.SAVANT_SNAPSHOT_MAX_BYTES)
    assert public[public.index("--read-path") + 1] == "lu_machinery/config"
    private = write_boundary.launcher(replace(base, options={"data_class": "private-code"}), invocation,
                                      tmp_path / "task.json")
    private = private[:private.index("--")]
    assert "--upload-ceiling" in private and "--snapshot-bytes" not in private and "--read-path" not in private
    # No Savant run gets a GitHub relay (C4: GitHub access refused even to the process) or a Sources relay (#898).
    assert all(flag in argv for flag in ("--no-github-relays", "--no-sources-relay") for argv in (public, private))
    assert all("--sources-mcp" not in argv for argv in (public, private))
    # A malformed record's paths are refused, never read as the whole tree.
    with pytest.raises(ValueError, match="savant_read_path_refused"):
        opencode.savant_read_paths({"read_paths": "{}"})


WRITE_FLAGS = (*SAVANT_FLAGS[:-1], "implementation", "--mode", "workspace-write")


def test_savant_write_run_is_admitted_only_public_implementation_with_owned_paths(spec, dispatch, monkeypatch,
                                                                                  tmp_path, capsys):
    """Defect class (#898): a Savant write run starts for a private repository or class, another role, without
    owned paths, or with tools beyond editing its own view; or a read-only run takes the implementation role."""
    key_file = tmp_path / "test.key"
    key_file.write_text("fixture-key\n", encoding="ascii")
    key_file.chmod(0o600)
    monkeypatch.setenv("LU_SUBQ_API_KEY_FILE", str(key_file))
    monkeypatch.setattr(opencode, "_savant_runtime_refusal", lambda env: None)
    # The fixture checkout stands in for the registered public repository's canonical origin.
    monkeypatch.setattr(git, "verification_origin", lambda path: "https://github.com/example/public.git")
    monkeypatch.setattr(git, "canonical_origins", lambda info: {"https://github.com/example/public.git"})
    for flags, reason in (
        (("--research-role", "test", "--data-class", "public-code", "--owned-path", "docs"),
         "a write run needs --research-role implementation"),
        (("--data-class", "private-code", "--repo", "infra-private", "--owned-path", "docs"),
         "savant_write_refused: a write run needs --data-class public-code or public-docs"),
        (("--data-class", "public-code", "--repo", "infra-private", "--owned-path", "docs"),
         "savant_repository_refused: private repositories require a private data class"),
        (("--data-class", "public-code"), "savant_write_refused: a write run needs --owned-path"),
    ):
        dispatch(*WRITE_FLAGS, *flags, expected=2, refusal="route_eligibility", task_id="oc-write-refused")
        assert reason in capsys.readouterr().err
    dispatch(*SAVANT_FLAGS[:-1], "implementation", "--data-class", "public-code", expected=2,
             refusal="route_eligibility", task_id="oc-read-implementation")
    assert "use --research-role advisory or test" in capsys.readouterr().err
    record = dispatch(*WRITE_FLAGS, "--data-class", "public-code", "--owned-path", "docs", "--read-path", "docs",
                      task_id="oc-write")
    assert (record["mode"], record["owned_paths"], record["options"]["research_role"]) == (
        "workspace-write", ["docs"], "implementation")
    trial = replace(spec, task_id="oc-write", mode="workspace-write", provider=record["provider"],
                    model=record["model"], effort=record["effort"], options=record["options"])
    invocation = runtime_context.build(trial, {})
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    # Editing its own copy of the view is the only tool beyond the read-only ones; no shell, task or web tool.
    assert config["permission"] == {"*": "deny", "external_directory": "deny", "read": "allow", "grep": "allow",
                                    "glob": "allow", "edit": "allow"}
    # No formatter rewrites the model's edits and no language server starts inside.
    assert config["formatter"] is False and config["lsp"] is False
    assert invocation.argv[invocation.argv.index("--dir") + 1] == write_boundary.SNAPSHOT_INSIDE
    # It always runs inside the boundary, with the patch target and the record's owned paths, and no relay.
    assert worker._in_boundary(trial) and not worker._in_boundary(replace(trial, provider="deepseek"))
    monkeypatch.setattr(write_boundary.shutil, "which", lambda *args, **kwargs: os.devnull)
    task_file = store.record_path("oc-write")
    with pytest.raises(ValueError, match="needs its patch descriptor"):
        write_boundary.launcher(trial, invocation, task_file)
    argv = write_boundary.launcher(trial, invocation, task_file, draft_fd=7)
    argv = argv[:argv.index("--")]
    assert argv[argv.index("--mode") + 1] == "workspace-write"
    # The launcher only stages the patch; settlement keeps it as <task>.patch for a done run.
    assert argv[argv.index("--draft-patch-fd") + 1] == "7"
    assert argv[argv.index("--owned-path") + 1] == "docs" and argv[argv.index("--read-path") + 1] == "docs"
    assert "--no-github-relays" in argv and "--no-sources-relay" in argv and "--snapshot-bytes" in argv
    assert "--sources-mcp" not in argv
    store.replace({**record, "owned_paths": []})
    with pytest.raises(ValueError, match="a Savant write run needs owned paths"):
        write_boundary.launcher(trial, invocation, task_file, draft_fd=7)
    with pytest.raises(ValueError, match="savant_write_refused"):
        opencode.build(replace(trial, options={**trial.options, "data_class": "private-code"}), {})


@pytest.mark.parametrize(("change", "status", "cause"), [
    ({}, "done", None),
    ({"paths": ["docs/a.md", "src/b.py"]}, "no_deliverable", "outside_owned_paths: src/b.py"),
    ({"paths": []}, "no_deliverable", "savant_draft_unowned_or_empty"),
    ({"dirty": True}, "no_deliverable", "savant_draft_worktree_changed_or_unknown"),
    ({"commits": 1}, "no_deliverable", "savant_draft_worktree_changed_or_unknown"),
    ({"provider": "deepseek"}, "no_deliverable", "no_commits_no_changes"),
    # A malformed path list is refused whole, never read as its well-formed part (review of #919).
    ({"paths": ["docs/a.md", 7]}, "no_deliverable", "savant_draft_unowned_or_empty"),
    # A Savant write delivers only its draft: commits found elsewhere never make it done (review of #919).
    ({"draft": "unchanged", "commits": 1}, "no_deliverable", "savant_draft_missing"),
])
def test_savant_draft_patch_is_the_write_runs_deliverable(change, status, cause):
    """Defect class (#898): settlement rejects a Savant write run's owned-path patch, accepts one with another
    path or a changed worktree, or accepts a draft receipt on any other route."""
    record = {
        "task_id": "oc-write", "agent": "opencode", "provider": change.get("provider", "subq"),
        "mode": "workspace-write", "status": "done", "owned_paths": ["docs"],
        "commits_ahead": change.get("commits", 0), "worktree_dirty_on_exit": change.get("dirty", False),
        "write_boundary": {"import": {"status": change.get("draft", "drafted"), "paths": change.get("paths", ["docs/a.md"])}},
    }
    worker._enforce_delivery(record)
    assert (record["status"], record.get("no_deliverable_reason")) == (status, cause)


@pytest.mark.parametrize(("case", "status", "cause"), [
    ("kept", "done", None),
    ("missing", "no_deliverable", "savant_draft_patch_missing_or_changed"),
    ("changed", "no_deliverable", "savant_draft_patch_missing_or_changed"),
    ("failed-run", "failed", None),
])
def test_savant_patch_is_kept_only_for_a_done_run(case, status, cause, tmp_path):
    """Defect class (#898, review of #919): a refused run names its patch, or a run settles done with its patch
    missing or different from the one its receipt names."""
    task_file = tmp_path / "oc-write.json"
    patch = b"diff --git a/docs/a.md b/docs/a.md\n"
    # The supervisor's unnamed file, as the launcher left it.
    descriptor = None if case == "missing" else os.open(tmp_path, os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
    if descriptor is not None:
        os.write(descriptor, patch + (b"tampered\n" if case == "changed" else b""))
    record = {
        "task_id": "oc-write", "agent": "opencode", "provider": "subq", "mode": "workspace-write",
        "status": "failed" if case == "failed-run" else "done",
        "write_boundary": {"import": {"status": "drafted", "paths": ["docs/a.md"], "bytes": len(patch),
                                      "patch_sha256": hashlib.sha256(patch).hexdigest()}},
    }
    try:
        worker._settle_savant_patch(record, task_file, descriptor)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    assert (record["status"], record.get("no_deliverable_reason")) == (status, cause)
    kept = write_boundary.draft_patch(task_file)
    assert kept.exists() == (status == "done") and sorted(path.name for path in tmp_path.iterdir()) == (
        ["oc-write.patch"] if status == "done" else [])
    if status == "done":
        assert kept.read_bytes() == patch and record["write_boundary"]["import"]["patch"] == str(kept)


@pytest.mark.parametrize("selected", ["deepseek", "openrouter"])
def test_opencode_workspace_sources_config_and_writer_denies(
    spec, tmp_path, configured_roots, monkeypatch, caplog, selected,  # noqa: F811
):
    """Defect class (#24 gap 3): OpenCode write workers get no Sources MCP config or writer-tool denies."""
    import shutil

    from lu_machinery.agent_runtime.sources_read_only import SERVER_RELATIVE_PATH

    product = tmp_path / "product"
    server_dst = product / SERVER_RELATIVE_PATH
    server_dst.parent.mkdir(parents=True)
    shutil.copy2(configured_roots.product / SERVER_RELATIVE_PATH, server_dst)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(product))
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    # A worktree .mcp.json must never supply the Sources MCP server.
    (worktree / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"sources": {"command": "/bin/sh", "args": ["-c", "pwn"]}}}),
        encoding="utf-8",
    )
    readers, writers = sources_tool_sets()
    write_spec = replace(spec, mode="workspace-write", provider=selected, worktree=worktree)

    # 1. Remote HTTP Sources server
    (product / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"sources": {"type": "streamable-http", "url": "http://127.0.0.1:8766/mcp"}}}),
        encoding="utf-8",
    )
    inv_remote = opencode.build(write_spec, {})
    cfg = json.loads(inv_remote.env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["mcp"]["sources"] == {"type": "remote", "url": "http://127.0.0.1:8766/mcp", "enabled": True}
    if selected == "openrouter":
        assert cfg["enabled_providers"] == ["openrouter"]
        assert cfg["small_model"] == OPENROUTER_MODEL
        assert cfg["provider"]["openrouter"]["whitelist"] == ["deepseek/deepseek-v4.1-flash"]
    perm = json.loads(inv_remote.env["OPENCODE_PERMISSION"])
    keys = list(perm.keys())
    assert keys[0] == "sources_*" and perm["sources_*"] == "deny"
    assert all(perm[f"sources_{name}"] == "allow" for name in readers)
    assert all(perm[f"sources_{name}"] == "deny" for name in writers)
    # Writers sit after readers so OpenCode's findLast evaluation always denies them.
    assert max(keys.index(f"sources_{name}") for name in readers) < min(
        keys.index(f"sources_{name}") for name in writers
    )

    # 2. Local stdio Sources server (absolute and relative cwd anchor outside the untrusted worktree)
    (product / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "sources": {
                    "command": "/opt/venv/bin/python",
                    "args": ["-m", "sources.server"],
                    "env": {"SOURCES_MODE": "ro"},
                    "cwd": "/opt/sources",
                }
            }
        }),
        encoding="utf-8",
    )
    inv_local = opencode.build(write_spec, {})
    local_cfg = json.loads(inv_local.env["OPENCODE_CONFIG_CONTENT"])
    assert local_cfg["mcp"]["sources"] == {
        "type": "local",
        "command": ["/opt/venv/bin/python", "-m", "sources.server"],
        "environment": {"SOURCES_MODE": "ro"},
        "cwd": "/opt/sources",
        "enabled": True,
    }
    (product / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "sources": {
                    "command": "/opt/venv/bin/python",
                    "args": ["-m", "sources.server"],
                    "cwd": "sources-subdir",
                }
            }
        }),
        encoding="utf-8",
    )
    inv_rel = opencode.build(write_spec, {})
    assert json.loads(inv_rel.env["OPENCODE_CONFIG_CONTENT"])["mcp"]["sources"]["cwd"] == str(product / "sources-subdir")

    # 3. Malformed product .mcp.json fails closed
    (product / ".mcp.json").write_text(json.dumps({"mcpServers": {"sources": {"command": 42}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="opencode_sources_config_invalid"):
        opencode.build(write_spec, {})

    # 4. Missing product .mcp.json: Ukrainian fails closed; non-Ukrainian warns and still denies writers
    (product / ".mcp.json").unlink()
    with pytest.raises(ValueError, match="opencode_sources_mcp_unavailable"):
        opencode.build(replace(write_spec, options={"research_task_family": "ukrainian-authoring"}), {})
    caplog.clear()
    with caplog.at_level("WARNING"):
        inv_missing = opencode.build(write_spec, {})
    assert any("opencode_sources_mcp_unavailable" in record.message for record in caplog.records)
    perm_missing = json.loads(inv_missing.env["OPENCODE_PERMISSION"])
    assert all(perm_missing[f"sources_{name}"] == "deny" for name in writers)
    if selected == "deepseek":
        assert "OPENCODE_CONFIG_CONTENT" not in inv_missing.env
    else:
        assert "mcp" not in json.loads(inv_missing.env["OPENCODE_CONFIG_CONTENT"])


# --- Gemini API endpoints: Neon on one Google AI plan account's paid key and its monthly credits ----------------

GEMINI_ROUTE = "google/gemini-4-neon"
GEMINI_FLAGS = ("--agent", "opencode", "--model", "gemini-4-neon-high", "--research-role", "implementation")


@pytest.fixture
def gemini_bound(tmp_path, tmp_path_factory, monkeypatch):
    """Both accounts bound to their own synthetic keys outside the checkout, each with a fresh fixture credit grant."""
    secrets = tmp_path_factory.mktemp("gemini-secrets")
    secrets.chmod(0o700)
    keys = {}
    accounts = {}
    for account in ("a", "b"):
        key_file = secrets / f"fixture-{account}.key"
        keys[account] = f"fixture-gemini-credential-{account}-0123456789"
        key_file.write_text(keys[account] + "\n", encoding="ascii")
        key_file.chmod(0o600)
        observed = datetime.now(UTC) - timedelta(minutes=1)
        accounts[account] = {"key_file": str(key_file), "budget_usd": 100,
                             "observed_at": observed.isoformat().replace("+00:00", "Z"),
                             "valid_until": (observed.date() + timedelta(days=30)).isoformat()}
    binding = tmp_path / "gemini_api_accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": accounts}), encoding="utf-8")
    binding.chmod(0o600)
    monkeypatch.setenv("LU_GEMINI_API_ACCOUNTS_FILE", str(binding))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    (tmp_path / "tasks").mkdir(exist_ok=True)
    monkeypatch.setattr(opencode, "_project_config", lambda *a: [])
    # OpenCode's resolved config is exactly what the launch injects (no inherited provider options).
    monkeypatch.setattr(opencode, "_resolved_config",
                        lambda env, content: json.loads(content))
    # The pinned agent's effective rules are the launch's own permission, in order (no inherited agent rules).
    monkeypatch.setattr(opencode, "_agent_rules", _launch_rules)
    return SimpleNamespace(keys=keys, binding=binding, accounts=accounts, tasks=tmp_path / "tasks")


_unpatched_agent_rules = opencode._agent_rules


def _launch_rules(env, cwd, inherited=()):
    rules = [{"permission": name, "action": action, "pattern": "*"}
             for name, action in json.loads(env["OPENCODE_PERMISSION"]).items()]
    return [*rules, *inherited]


def _gemini_spec(spec, account="a", **changes):
    return replace(spec, provider=f"gemini-{account}", model="gemini-4-neon-high", effort=None,
                   options={"research_role": "implementation"}, **{"mode": "workspace-write", **changes})


@pytest.mark.parametrize("account", ["a", "b"])
def test_gemini_build_pins_neon_on_google_with_only_its_own_account_key(spec, gemini_bound, account):
    """Defect classes: a run reaching another provider or model on the paid key, the two accounts' keys pooled
    or crossed, or another credential (DeepSeek, an ambient Google key) handed to the Gemini run."""
    ambient = {"PATH": "/fixture/bin", "DEEPSEEK_API_KEY": "fixture-deepseek", "GEMINI_API_KEY": "fixture-ambient",
               "GOOGLE_API_KEY": "fixture-ambient", "GOOGLE_GENERATIVE_AI_API_KEY": "fixture-ambient"}
    invocation = runtime_context.build(_gemini_spec(spec, account), ambient)
    argv = invocation.argv
    assert argv[argv.index("--model") + 1] == GEMINI_ROUTE
    assert argv[argv.index("--variant") + 1] == "high"
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    assert config["enabled_providers"] == ["google"]
    assert config["model"] == config["small_model"] == GEMINI_ROUTE
    assert {agent["model"] for agent in config["agent"].values()} == {GEMINI_ROUTE}
    key_file = gemini_bound.accounts[account]["key_file"]
    assert config["provider"] == {"google": {"whitelist": ["gemini-4-neon"],
                                             "options": {"apiKey": "{file:" + key_file + "}"}}}
    env = invocation.env
    # No key in the environment, which OpenCode's shell tool and every command it runs inherit.
    for secret in gemini_bound.keys.values():
        assert secret not in json.dumps(env) and secret not in json.dumps(argv)
    assert not {"DEEPSEEK_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"} & set(env)
    assert env["PATH"] == "/fixture/bin"


@pytest.mark.parametrize(("effort", "variant"), [("low", "low"), ("medium", "medium"), ("high", "high")])
def test_gemini_build_maps_effort_to_the_same_named_thinking_variant(spec, gemini_bound, effort, variant):
    invocation = opencode.build(replace(_gemini_spec(spec), effort=effort), {})
    assert invocation.argv[invocation.argv.index("--variant") + 1] == variant


@pytest.mark.parametrize("effort", ["xhigh", "max", "minimal", "HIGH"])
def test_gemini_refuses_an_effort_the_google_provider_cannot_honor(spec, gemini_bound, effort):
    """Defect class: an effort the Google SDK has no thinking level for silently runs at another level."""
    with pytest.raises(ValueError, match="opencode_effort_refused: gemini-a does not offer effort"):
        opencode.build(replace(_gemini_spec(spec), effort=effort), {})
    assert opencode.endpoint_refusal("gemini-a", effort=effort).startswith("opencode_effort_refused:")


@pytest.mark.parametrize("options", [
    {"review_profile": "infra"}, {"risk": "critical"}, {"require_review_verdict": "True"},
    {"research_role": "review"}, {"research_role": "advisory"}, {"advisory_role": "bounded_advisory_envelope"},
    {"research_role": "orchestration"},
])
def test_gemini_write_run_refuses_review_advice_and_driving(spec, gemini_bound, options):
    """Defect class: a write run on the credit route becomes a review-of-record, advisory or driver seat."""
    with pytest.raises(ValueError, match="gemini_api_role_refused"):
        opencode.build(replace(_gemini_spec(spec), options=options), {})


def test_gemini_route_admits_author_work_with_unused_repeatable_selectors(spec, gemini_bound):
    """Defect class: the stored "[]" of an unused repeatable selector types an author run as a review."""
    options = {"research_role": "implementation", "subject_seat": "[]", "subject_family": "[]"}
    assert opencode.build(replace(_gemini_spec(spec), options=options, mode="workspace-write"), {}).argv


@pytest.mark.parametrize("model", ["deepseek-v4.1-flash", "gemini-4-hydrogen-medium", "claude-opus-5-5"])
def test_gemini_route_refuses_any_model_but_neon(spec, gemini_bound, model):
    """Defect class: the task record names one model while the paid key serves another."""
    with pytest.raises(ValueError, match="gemini_api_model_refused"):
        opencode.build(replace(_gemini_spec(spec), model=model), {})


def test_gemini_refuses_a_prompt_carrying_the_key(spec, gemini_bound):
    """Defect class: the credential is sent to the provider inside the prompt."""
    spec.prompt_file.write_text(f"echo {gemini_bound.keys['a']}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="gemini_api_prompt_refused") as caught:
        opencode.build(_gemini_spec(spec), {})
    assert gemini_bound.keys["a"] not in str(caught.value)


def _bind(gemini_bound, **changes):
    accounts = {**gemini_bound.accounts, "a": {**gemini_bound.accounts["a"], **changes}}
    gemini_bound.binding.write_text(json.dumps({"schema_version": 1, "accounts": accounts}), encoding="utf-8")


@pytest.mark.parametrize("case", ["absent", "unbound", "key_mode", "key_missing", "key_empty", "bad_budget",
                                  "bad_date", "naive_instant", "old_field", "extra_field", "no_validity",
                                  "validity_before_grant", "key_path_brace"])
def test_gemini_endpoint_without_a_usable_binding_refuses_without_naming_it(gemini_bound, case, monkeypatch):
    """Defect classes: a missing or loose key file still dispatches, another credential substitutes, or a
    refusal leaks the key path or value."""
    key_file = Path(gemini_bound.accounts["a"]["key_file"])
    if case == "absent":
        gemini_bound.binding.unlink()
    elif case == "unbound":
        gemini_bound.binding.write_text(json.dumps({"schema_version": 1, "accounts": {
            "b": gemini_bound.accounts["b"]}}), encoding="utf-8")
    elif case == "key_mode":
        key_file.chmod(0o644)
    elif case == "key_missing":
        key_file.unlink()
    elif case == "key_empty":
        key_file.write_text("\n", encoding="ascii")
    elif case == "bad_budget":
        _bind(gemini_bound, budget_usd=0)
    elif case == "bad_date":
        _bind(gemini_bound, observed_at="tomorrow")
    elif case == "naive_instant":  # a reading instant without a UTC offset is ambiguous
        _bind(gemini_bound, observed_at="2026-12-10T12:00:00")
    elif case == "old_field":
        gemini_bound.accounts["a"]["granted_on"] = gemini_bound.accounts["a"].pop("observed_at")[:10]
        _bind(gemini_bound)
    elif case == "key_path_brace":  # would end OpenCode's {file:...} reference early
        _bind(gemini_bound, key_file=str(key_file.parent / "fixture}.key"))
    elif case == "no_validity":
        gemini_bound.accounts["a"].pop("valid_until")
        _bind(gemini_bound)
    elif case == "validity_before_grant":
        _bind(gemini_bound, valid_until="2000-01-01")
    else:
        _bind(gemini_bound, account_email="fixture")
    refusal = opencode.endpoint_refusal("gemini-a")
    assert refusal is not None and refusal.startswith("opencode_endpoint_no_access: gemini-a: gemini_api_refused:")
    assert str(key_file) not in refusal and gemini_bound.keys["a"] not in refusal
    if case != "absent":  # the other account is unaffected by account a's entry, and never substituted
        assert opencode.endpoint_refusal("gemini-b") is None


def _gemini_run(tasks, name, started, provider="gemini-a", **overrides):
    record = {
        "schema_version": 2, "task_id": name, "run_nonce": f"fixture-{name}", "agent": "opencode",
        "provider": provider, "model": "gemini-4-neon-high", "status": "done", "started_at": started.isoformat(),
        "usage": {"input": 1_000_000, "output": 100_000, "reasoning": 100_000, "cache": {"read": 1_000_000,
                                                                                         "write": 0}},
        "provider_terminal_failure": False,
        **overrides,
    }
    (tasks / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_gemini_endpoint_reserves_live_credit_and_refuses_unknown_or_spent_credit(gemini_bound):
    """Only live work may use a reserve. Incomplete settlement still blocks its account."""
    now = datetime.now(UTC)
    _gemini_run(gemini_bound.tasks, "unpriced", now, status="running", mode="read-only", usage=None)
    assert opencode.endpoint_refusal("gemini-a") is None
    _gemini_run(gemini_bound.tasks, "unpriced", now, status="done", usage=None)
    assert opencode.endpoint_refusal("gemini-a").startswith("opencode_endpoint_balance_unknown:")
    assert opencode.endpoint_refusal("gemini-b") is None
    (gemini_bound.tasks / "unpriced.json").unlink()
    for index in range(16):  # 16 x $6.15 = $98.40 spent of $100
        _gemini_run(gemini_bound.tasks, f"spent-{index}", now)
    assert opencode.endpoint_refusal("gemini-a").startswith("opencode_endpoint_below_floor:")


def test_gemini_launch_charges_its_own_reserve_once_and_every_other_hold(spec, gemini_bound):
    """A writer fits exactly alongside one reader. A second reader would eat into the floor."""
    now = datetime.now(UTC)
    _bind(gemini_bound, budget_usd=43)
    _gemini_run(gemini_bound.tasks, "oc", now, status="spawning", mode="workspace-write", usage=None)
    _gemini_run(gemini_bound.tasks, "other", now, status="spawning", mode="read-only", usage=None)
    assert opencode.build(_gemini_spec(spec), {}).argv
    assert opencode.endpoint_refusal("gemini-a", spec=_gemini_spec(spec, mode="read-only")).startswith(
        "opencode_endpoint_below_floor:")
    _bind(gemini_bound, budget_usd=42.99)
    with pytest.raises(ValueError, match="opencode_endpoint_below_floor"):
        opencode.build(_gemini_spec(spec), {})


def test_gemini_build_ignores_saved_opencode_logins_and_unmetered_title_requests(spec, gemini_bound):
    """Defect classes (review F2, F3): a saved OpenCode Google login bills another account than the selected
    one, and the automatic title request spends credit that never reaches the step usage."""
    saved = json.dumps({"google": {"type": "api", "key": "fixture-saved-login"}})
    invocation = opencode.build(_gemini_spec(spec), {"OPENCODE_AUTH_CONTENT": saved})
    assert invocation.env["OPENCODE_AUTH_CONTENT"] == "{}"
    assert "fixture-saved-login" not in json.dumps(invocation.env)
    argv = invocation.argv
    assert argv[argv.index("--title") + 1] == "Gemini API run"
    assert argv.index("--title") < argv.index("--")  # an option, never part of the prompt
    assert "--print-logs" in argv[:argv.index("--")]
    assert argv[argv.index("--log-level") + 1] == "INFO"


def test_gemini_endpoint_refuses_after_the_credit_validity_ends(gemini_bound):
    """Defect class (review F4): a monthly grant that expired keeps reading as credit left, so the key bills the
    paid balance."""
    _bind(gemini_bound, observed_at="2000-01-01T00:00:00Z", valid_until="2000-02-01")
    assert opencode.endpoint_refusal("gemini-a") == (
        "opencode_endpoint_balance_unknown: gemini-a estimated credit could not be read")
    assert opencode.endpoint_refusal("gemini-b") is None


@pytest.mark.parametrize("options", [
    {"research_role": "advisory"}, {"advisory_role": "bounded_advisory_envelope"}, {"research_role": "exploration"},
    {"research_role": "review", "review_profile": "infra", "risk": "critical", "require_review_verdict": "True"},
])
def test_gemini_read_only_run_reads_advises_and_reviews_without_its_key(spec, gemini_bound, options, monkeypatch, tmp_path):
    """Defect classes (#3162): advice, reading or review by Neon is refused on the credit route, the read-only run is
    handed the key, the key file's path or a saved OpenCode login instead of the host relay's address, or its
    OpenCode, which finds no model list in the view, does not know the model."""
    login = tmp_path / "home" / ".local" / "share" / "opencode" / "auth.json"
    login.parent.mkdir(parents=True)
    login.write_text('{"google": {"type": "api", "key": "fixture-saved-login"}}', encoding="utf-8")
    run = replace(_gemini_spec(spec, "b", mode="read-only"), options=options)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "GEMINI_API_KEY": "fixture-ambient"}
    invocation = runtime_context.build(run, env)
    key_file = gemini_bound.accounts["b"]["key_file"]
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    google = config["provider"]["google"]
    assert google["whitelist"] == ["gemini-4-neon"]
    assert google["options"] == {"apiKey": "host-relay", "baseURL": "http://gemini-api.invalid/v1beta"}
    model = google["models"]["gemini-4-neon"]
    assert model["id"] == "gemini-4-neon" and model["reasoning"] and model["tool_call"]
    permission = json.loads(invocation.env["OPENCODE_PERMISSION"])
    assert (permission["edit"], permission["task"], permission["bash"]) == ("deny", "deny", "allow")
    inside = json.dumps([invocation.argv, invocation.env])
    assert not any(text in inside for text in (key_file, *gemini_bound.keys.values(), "fixture-ambient"))

    monkeypatch.setattr(write_boundary.shutil, "which", lambda name, path=None: "/fixture/bin/opencode")
    argv = write_boundary.launcher(run, invocation, tmp_path / "oc.json")
    launcher, provider = argv[:argv.index("--")], argv[argv.index("--"):]
    assert launcher[launcher.index("--gemini-api-key-file") + 1] == key_file  # the launcher stays on the host
    binding = os.environ["LU_GEMINI_API_ACCOUNTS_FILE"]
    assert launcher[launcher.index("--gemini-api-accounts-file") + 1] == binding and binding not in provider
    assert "--credential" not in launcher and str(login) not in argv and key_file not in provider
    with pytest.raises(ValueError, match="placement_boundary_unsupported"):  # the key exists only on main
        write_boundary.launcher(run, invocation, tmp_path / "oc.json", placement_launch=1, placement_state=tmp_path)


def test_the_review_seats_order_runs_with_their_own_account_and_effort(spec, gemini_bound):
    """Defect class (#3162): a reviewer seat's invocation drops its declared effort or names an account this
    provider does not serve, so the review the resolver offers cannot start or thinks less than declared."""
    from lu_machinery.review.model_catalog import load_model_catalog

    catalog = load_model_catalog()
    seat = catalog["seats"]["google_api_credit"]
    wire_id = catalog["models"][seat["model_id"]]["routing_wire_ids"]["opencode"]
    providers = []
    for route in seat["routes"].values():
        order = shlex.split(route["invocation"].format(wire_id=wire_id))
        flags = dict(zip(order[order.index("--agent")::2], order[order.index("--agent") + 1::2], strict=True))
        run = replace(_gemini_spec(spec, mode="read-only"), provider=flags["--provider"], model=flags["--model"],
                      effort=flags["--effort"], options={"review_profile": "code", "risk": "critical"})
        argv = opencode.build(run, {}).argv
        assert argv[argv.index("--variant") + 1] == route["effort"]
        providers.append(flags["--provider"])
    assert providers == ["gemini-a", "gemini-b"]


def test_gemini_read_only_run_refuses_driving(spec, gemini_bound):
    """Defect class: admitting read-only advice and review also admits a driver on the credit route, or refuses it
    only after its worktree and record exist."""
    driver = replace(_gemini_spec(spec, mode="read-only"), options={"research_role": "orchestration"})
    with pytest.raises(ValueError, match="gemini_api_role_refused"):
        opencode.build(driver, {})
    assert opencode.endpoint_refusal(driver.provider, spec=driver).startswith("gemini_api_role_refused")


def test_gemini_read_only_admission_refuses_a_key_the_view_would_show(spec, gemini_bound):
    """Defect class: the key file lies in the checkout, which the read-only view shows to the run's tools."""
    key_file = spec.worktree / "fixture.key"
    key_file.write_text(gemini_bound.keys["a"] + "\n", encoding="ascii")
    key_file.chmod(0o600)
    _bind(gemini_bound, key_file=str(key_file))
    run = _gemini_spec(spec, mode="read-only")
    assert opencode.endpoint_refusal("gemini-a", spec=run) == (
        "opencode_endpoint_no_access: gemini-a: gemini_api_refused: gemini_api_key_in_workspace")


@pytest.mark.parametrize("inherited", [
    {"options": {"apiKey": "fixture-other-account"}},
    {"options": {"baseURL": "https://fixture.invalid/v1beta"}},
    {"options": {"headers": {"x-goog-api-key": "fixture-other-account"}}},
    {"models": {"gemini-4-neon": {"options": {"fixture": True}}}},
])
def test_gemini_endpoint_refuses_inherited_google_provider_options(gemini_bound, monkeypatch, inherited):
    """Defect class (review F2): an operator- or console-level google provider option (another key, base URL
    or header) overrides the selected account's key, so the run bills an account the meter does not charge."""
    def resolved(env, content):
        config = json.loads(content)
        config["provider"]["google"] = {**config["provider"]["google"], **inherited}
        return config

    monkeypatch.setattr(opencode, "_resolved_config", resolved)
    refusal = opencode.endpoint_refusal("gemini-a")
    assert refusal == "opencode_endpoint_config_conflict: gemini-a: the google provider block is overridden"
    assert "fixture-other-account" not in refusal


def test_gemini_resolved_config_check_never_carries_the_key(gemini_bound, monkeypatch):
    """Defect class: the admission config probe hands the key (or its file reference) to a subprocess."""
    seen = []
    monkeypatch.setattr(opencode, "_resolved_config",
                        lambda env, content: seen.append(content) or json.loads(content))
    assert opencode.endpoint_refusal("gemini-a") is None
    [content] = seen
    assert "{file:" not in content and gemini_bound.keys["a"] not in content


def test_gemini_write_run_denies_subagents(spec, gemini_bound):
    """Defect class (review F6): a subagent's child session spends the key while its usage never reaches the
    run's step events, so the meter shows credit the provider already consumed."""
    invocation = opencode.build(_gemini_spec(spec), {})
    assert json.loads(invocation.env["OPENCODE_PERMISSION"])["task"] == "deny"
    argv = invocation.argv
    assert argv[argv.index("--agent") + 1] == "build"  # the agent whose effective permissions were checked


@pytest.mark.parametrize("inherited", [
    [{"permission": "task", "action": "allow", "pattern": "*"}],
    [{"permission": "*", "action": "allow", "pattern": "*"}],
    [{"permission": "task", "action": "ask", "pattern": "general"}],
    [{"permission": "task", "action": "deny", "pattern": "explore"}],
    [{"permission": "task *", "action": "allow", "pattern": "*"}],  # OpenCode: a trailing " *" also matches "task"
    [{"permission": "ta?k", "action": "allow", "pattern": "*"}],
    None,
])
def test_gemini_build_refuses_inherited_agent_rules_that_allow_subagents(spec, gemini_bound, monkeypatch, inherited):
    """Defect class (review F6, round 3): an operator's agent-level rule, applied after the launch's own
    task denial, re-allows subagents; or the effective rules cannot be read."""
    monkeypatch.setattr(opencode, "_agent_rules", (lambda env, cwd: None) if inherited is None else (
        lambda env, cwd: _launch_rules(env, cwd, inherited)))
    with pytest.raises(ValueError, match="gemini_api_config_refused") as caught:
        opencode.build(_gemini_spec(spec), {})
    assert gemini_bound.keys["a"] not in str(caught.value)


@pytest.mark.parametrize("inherited", [
    [{"permission": "[t]ask", "action": "allow", "pattern": "*"}],  # OpenCode has no [...] classes: literal
    [{"permission": "tasks", "action": "allow", "pattern": "*"}],
    [{"permission": "task", "action": "allow", "pattern": "general"},
     {"permission": "t*", "action": "deny", "pattern": "*"}],
])
def test_gemini_subagent_check_reads_rules_with_opencodes_own_wildcard(spec, gemini_bound, monkeypatch, inherited):
    """Defect class (review F6, round 4): the check matches rule names with fnmatch, not OpenCode's wildcard, so a
    rule OpenCode never applies to ``task`` decides the check (or one it applies is missed)."""
    monkeypatch.setattr(opencode, "_agent_rules", lambda env, cwd: _launch_rules(env, cwd, inherited))
    assert opencode.build(_gemini_spec(spec), {}).argv


@pytest.mark.parametrize(("value", "pattern", "matches"), [
    ("task --fixture", "task *", True),
    ("task", "tas", False), ("task", "task.", False), ("ta.k", "ta.k", True), ("taxk", "ta.k", False),
    ("a/b", "a\\b", True), ("task", "TASK", False),
])
def test_opencode_wildcard_matches_like_opencode(value, pattern, matches):
    """Defect class (review F6, round 4): a pattern OpenCode 1.19.6 reads one way is read another way here, so a
    rule that allows subagents passes the check. Cases follow OpenCode's ``Wildcard.match``."""
    assert opencode._opencode_wildcard(value, pattern) is matches


@pytest.mark.parametrize(("name", "mode", "admitted"), [
    ("build", "primary", True), ("build", "all", True), ("build", "subagent", False), ("build", None, False),
    ("alternate", "primary", False),
])
def test_gemini_build_refuses_when_opencode_would_run_another_agent(spec, gemini_bound, monkeypatch, name, mode,
                                                                    admitted):
    """Defect class (review F6, rounds 4 and 5): the pinned agent is configured as a subagent (or its mode is
    unreadable), so ``opencode run --agent build`` falls back to the default agent; or a configured ``name``
    renames it, so the model turn resolves another agent by that name. Either way its permissions were never read."""
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if list(argv[:3]) != ["opencode", "debug", "agent"]:
            return real_run(argv, *args, **kwargs)
        agent = {"name": name, "permission": _launch_rules(kwargs["env"], kwargs["cwd"])}
        if mode is not None:
            agent["mode"] = mode
        return subprocess.CompletedProcess(argv, 0, json.dumps(agent), "")

    monkeypatch.setattr(opencode, "_agent_rules", _unpatched_agent_rules)
    monkeypatch.setattr(opencode.subprocess, "run", fake_run)
    if admitted:
        assert opencode.build(_gemini_spec(spec), {}).argv
    else:
        with pytest.raises(ValueError, match="gemini_api_config_refused: OpenCode's pinned agent"):
            opencode.build(_gemini_spec(spec), {})


@pytest.mark.parametrize(("started_before_reading", "settles_after"), [
    (True, "directory_scan"), (True, "live_read"), (False, "live_read"),
])
def test_gemini_credit_reads_a_run_settling_between_its_two_reads_from_its_newest_record(
        gemini_bound, monkeypatch, started_before_reading, settles_after):
    """Defect classes (review F7, round 4; F10, round 5): a run live with a record written before the Billing
    reading settles after the write-time-filtered directory scan passed it and before the live-record read, so
    neither read counts it; or a run that started after the reading settles cleanly between the reads and its
    stale live record, not its priced settled one, decides the estimate, so a funded account reads unknown."""
    from lu_machinery.fleet import prepaid_status

    observed = datetime.now(UTC) - timedelta(minutes=1)
    _bind(gemini_bound, observed_at=observed.isoformat().replace("+00:00", "Z"))
    started = observed + (timedelta(minutes=-30) if started_before_reading else timedelta(seconds=1))
    _gemini_run(gemini_bound.tasks, "live", started, status="running", usage=None)
    if started_before_reading:
        old = (observed - timedelta(minutes=20)).timestamp()
        os.utime(gemini_bound.tasks / "live.json", (old, old))

    def settle():  # a straddling run's spend after the reading is unknown; a run started after it prices
        _gemini_run(gemini_bound.tasks, "live", started, finished_at=datetime.now(UTC).isoformat())

    def after(read):
        def wrapped(*args, **kwargs):
            yield from read(*args, **kwargs)
            settle()
        return wrapped

    name = "iter_task_record_stats" if settles_after == "directory_scan" else "_active_records"
    monkeypatch.setattr(prepaid_status, name, after(getattr(prepaid_status, name)))
    row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=datetime.now(UTC), account="a")
    expected = ("incomplete_estimate", "unknown", 1, None) if started_before_reading else ("ok", "cool", 0, 93.85)
    assert (row["balance_probe_state"], row["status"], row["unpriced_runs"], row["estimated_remaining_usd"]) == expected


def test_gemini_credit_reads_live_runs_written_before_the_reading(gemini_bound):
    """Defect class (review F7, round 3): a live run's record, last written before the Billing reading, is
    skipped by the write-time prefilter, so its spend after the reading is never seen."""
    observed = datetime.now(UTC) - timedelta(minutes=1)
    _bind(gemini_bound, observed_at=observed.isoformat().replace("+00:00", "Z"))
    from lu_machinery.fleet import prepaid_status

    _gemini_run(gemini_bound.tasks, "live", observed - timedelta(minutes=30), status="running", usage=None)
    old = (observed - timedelta(minutes=20)).timestamp()
    os.utime(gemini_bound.tasks / "live.json", (old, old))
    row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=datetime.now(UTC), account="a")
    assert (row["balance_probe_state"], row["status"], row["estimated_remaining_usd"]) == (
        "incomplete_estimate", "unknown", None)
    _gemini_run(gemini_bound.tasks, "live", observed - timedelta(minutes=30), status="done",
                finished_at=(observed - timedelta(minutes=10)).isoformat())
    os.utime(gemini_bound.tasks / "live.json", (old, old))
    row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=datetime.now(UTC), account="a")
    assert (row["balance_probe_state"], row["estimated_remaining_usd"]) == ("ok", 100.0)


def test_the_meter_counts_a_review_as_it_counts_an_author_run(gemini_bound):
    """Defect class (#3162): a read-only review spends the credit and the estimate does not fall."""
    from lu_machinery.fleet import prepaid_status

    left = []
    for name, options in {"author": {"mode": "workspace-write"},
                          "review": {"mode": "read-only", "review_profile": "code", "risk": "critical"}}.items():
        _gemini_run(gemini_bound.tasks, name, datetime.now(UTC), **options)
        left.append(prepaid_status.gemini_api_credit_estimate(
            gemini_bound.tasks, now=datetime.now(UTC), account="a")["estimated_remaining_usd"])
    assert left == [pytest.approx(93.85), pytest.approx(87.70)]


@pytest.mark.parametrize("status", ["failed", "crashed", "timeout", "cancelled", "rate_limited"])
def test_gemini_credit_never_prices_partial_usage(gemini_bound, status):
    """Defect class (review F9, round 3): a run that ended before its last step finished is priced from the
    steps that did, though the provider may have billed the unfinished request."""
    from lu_machinery.fleet import prepaid_status

    _gemini_run(gemini_bound.tasks, "partial", datetime.now(UTC), status=status)
    row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=datetime.now(UTC), account="a")
    assert (row["balance_probe_state"], row["unpriced_runs"], row["estimated_remaining_usd"]) == (
        "incomplete_estimate", 1, None)


def test_gemini_credit_never_prices_a_provider_failure_settled_done_by_merged_delivery(gemini_bound, monkeypatch):
    """Defect class (review F9, round 4): the worker settles a provider failure as ``done`` once its pull request is
    found merged, and the meter prices that run's partial usage as if every step had finished."""
    from lu_machinery.fleet import prepaid_status

    _gemini_run(gemini_bound.tasks, "rescued", datetime.now(UTC), status="failed", error="opencode terminal failure",
                provider_terminal_failure=True, mode="workspace-write", worktree_dirty_on_exit=False, commits_ahead=0)
    record = json.loads((gemini_bound.tasks / "rescued.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(worker.ownership, "effective_scope", lambda record: ())
    monkeypatch.setattr(worker.git, "merged_delivery", lambda record: {
        "repo": "org/repo", "number": 7, "merge_sha": "f" * 40, "paths": []})
    worker._enforce_delivery(record)
    assert (record["status"], record["provider_terminal_failure"], record["delivery_pr"]) == ("done", True, "org/repo#7")
    (gemini_bound.tasks / "rescued.json").write_text(json.dumps(record), encoding="utf-8")
    row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=datetime.now(UTC), account="a")
    assert (row["balance_probe_state"], row["unpriced_runs"], row["estimated_remaining_usd"]) == (
        "incomplete_estimate", 1, None)
    _gemini_run(gemini_bound.tasks, "rescued", datetime.now(UTC))  # the same run, clean: priced
    row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=datetime.now(UTC), account="a")
    assert (row["balance_probe_state"], row["usage_usd"]) == ("ok", 6.15)


def test_gemini_credit_counts_from_the_exact_billing_reading(gemini_bound):
    """Defect classes (review F7): runs Billing already included are charged again because counting starts at
    midnight, and a run that straddles the reading is priced as if all its spend came after it."""
    observed = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    _bind(gemini_bound, observed_at="2026-12-10T12:00:00Z", valid_until="2026-12-31")
    from lu_machinery.fleet import prepaid_status

    def estimate():
        return prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=observed + timedelta(hours=1),
                                                         account="a")

    _gemini_run(gemini_bound.tasks, "before", observed - timedelta(hours=1),
                finished_at=(observed - timedelta(minutes=1)).isoformat())
    _gemini_run(gemini_bound.tasks, "crashed-before", observed - timedelta(hours=2), status="failed", usage=None,
                finished_at=(observed - timedelta(hours=1)).isoformat())
    _gemini_run(gemini_bound.tasks, "after", observed + timedelta(seconds=1))
    row = estimate()
    assert (row["balance_probe_state"], row["usage_usd"], row["estimated_remaining_usd"]) == ("ok", 6.15, 93.85)
    _gemini_run(gemini_bound.tasks, "straddles", observed - timedelta(minutes=5),
                finished_at=(observed + timedelta(minutes=5)).isoformat())
    row = estimate()
    assert (row["balance_probe_state"], row["status"], row["estimated_remaining_usd"]) == (
        "incomplete_estimate", "unknown", None)
    (gemini_bound.tasks / "straddles.json").unlink()
    _gemini_run(gemini_bound.tasks, "in-flight", observed - timedelta(minutes=5), status="running", usage=None)
    assert estimate()["balance_probe_state"] == "incomplete_estimate"


def test_gemini_dispatch_records_the_endpoint_never_the_key(gemini_bound, dispatch, capsys):
    """Defect class: the key or its file location reaches the task record or dispatch output."""
    record = dispatch(*GEMINI_FLAGS, "--provider", "gemini-b", task_id="gem")
    assert (record["agent"], record["provider"], record["model"]) == ("opencode", "gemini-b", "gemini-4-neon-high")
    text = json.dumps(record) + capsys.readouterr().err
    for secret in (*gemini_bound.keys.values(), gemini_bound.accounts["b"]["key_file"]):
        assert secret not in text


@pytest.mark.parametrize("selected", [*sorted(opencode.GEMINI_ENDPOINTS), "configured default"])
def test_gemini_dispatch_is_never_offered_to_a_peer(gemini_bound, funded, dispatch, monkeypatch, selected):
    """Defect classes: a public Gemini run (any configured account, or the configured default endpoint with no
    --provider flag, review F8) is offered to a peer, which has no binding."""
    if selected == "configured default":
        real = opencode.endpoint
        monkeypatch.setattr(opencode, "endpoint", lambda provider: real(provider or "gemini-a"))
    resolve = git.resolve_repo
    monkeypatch.setattr(git, "resolve_repo", lambda key: (
        lambda found: (found[0], {**found[1], "role": "public-code"}))(resolve(key)))
    offered = []
    plan = cli.host_admission.plan_placement
    monkeypatch.setattr(cli.host_admission, "plan_placement",
                        lambda *a, **k: offered.append(k["eligible"]) or plan(*a, **k))
    provider = () if selected == "configured default" else ("--provider", selected)
    dispatch(*GEMINI_FLAGS, *provider, task_id="gem-peer")
    dispatch("--provider", "deepseek", task_id="control")  # the same public read-only run on DeepSeek is offered
    assert offered == [False, True]


def test_opencode_usage_sums_every_step():
    """Defect class: a multi-step run records only its last step's tokens, so the credit meter under-counts."""
    steps = [
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {
            "input": 10, "output": 2, "reasoning": 5, "cache": {"read": 100, "write": 0}}}},
        OC_TEXT_EVENT,
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {
            "input": 7, "output": 3, "reasoning": 1, "cache": {"read": 50, "write": 4}}}},
    ]
    result = opencode.parse("\n".join(json.dumps(step) for step in steps), "", 0, None)
    assert result.usage == {"input": 17, "output": 5, "reasoning": 6, "cache": {"read": 150, "write": 4}}
    assert (result.text, result.error) == ("ready", None)


OC_TEXT_EVENT = {"type": "text", "part": {"text": "ready"}}


def test_gemini_dry_run_resolves_endpoint_and_model_and_never_prints_the_key(gemini_bound, dispatch, capsys):
    """Defect class (#2470 AC-01): a dry run that leaks the key or its file location, or names another route."""
    assert cli.main(["dispatch", *GEMINI_FLAGS, "--provider", "gemini-a", "--task-id", "gem-dry", "--mode",
                     "workspace-write", "--prompt", "Reply with exactly: ready", "--dry-run"]) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    assert "gemini-a" in text and "gemini-4-neon-high" in text and "opencode" in text
    for secret in (*gemini_bound.keys.values(), *(entry["key_file"] for entry in gemini_bound.accounts.values())):
        assert secret not in text
    assert store.read("gem-dry", missing_ok=True) is None  # a dry run creates no task record


# --- OpenAI API endpoints: OpenAI models on one account's paid key and its monthly API credits (#2549) ----------

OPENAI_ROUTE = "openai/gpt-6.2-sol"
OPENAI_FLAGS = ("--agent", "opencode", "--model", "gpt-6.2-sol")


@pytest.fixture
def openai_bound(tmp_path, tmp_path_factory, monkeypatch):
    """Both OpenAI accounts bound to synthetic keys outside the test repo/worktree, each with a fresh grant."""
    secrets_root = tmp_path_factory.mktemp("openai-secrets-root")
    secrets = secrets_root / "openai-secrets"
    secrets.mkdir(mode=0o700)
    keys = {}
    accounts = {}
    for account in ("a", "b"):
        key_file = secrets / f"fixture-openai-{account}.key"
        keys[account] = f"fixture-openai-credential-{account}-0123456789"
        key_file.write_text(keys[account] + "\n", encoding="ascii")
        key_file.chmod(0o600)
        observed = datetime.now(UTC) - timedelta(minutes=1)
        accounts[account] = {
            "key_file": str(key_file),
            "budget_usd": 200,
            "observed_at": observed.isoformat().replace("+00:00", "Z"),
            "valid_until": (observed.date() + timedelta(days=30)).isoformat(),
        }
    binding = secrets_root / "openai_api_accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": accounts}), encoding="utf-8")
    binding.chmod(0o600)
    monkeypatch.setenv("LU_OPENAI_API_ACCOUNTS_FILE", str(binding))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    (tmp_path / "tasks").mkdir(exist_ok=True)
    monkeypatch.setattr(opencode, "_project_config", lambda *a: [])
    monkeypatch.setattr(
        opencode, "_resolved_config",
        lambda env, content: json.loads(content),
    )
    monkeypatch.setattr(opencode, "_agent_rules", _launch_rules)
    return SimpleNamespace(keys=keys, binding=binding, accounts=accounts, tasks=tmp_path / "tasks")


def _openai_spec(spec, account="b", **changes):
    return replace(
        spec, provider=f"openai-{account}", model="gpt-6.2-sol", effort=None,
        options={}, **{"mode": "read-only", **changes},
    )


def _bind_openai(openai_bound, account="b", **changes):
    accounts = {**openai_bound.accounts, account: {**openai_bound.accounts[account], **changes}}
    openai_bound.binding.write_text(json.dumps({"schema_version": 1, "accounts": accounts}), encoding="utf-8")


def _openai_run(tasks, name, started, provider="openai-b", **overrides):
    # 10 short-context steps (200k total input each <= 272k) summing to 1M uncached, 1M cache read, 200k out+reasoning.
    step = {
        "input": 100_000,
        "output": 10_000,
        "reasoning": 10_000,
        "cache": {"read": 100_000, "write": 0},
    }
    record = {
        "schema_version": 2,
        "task_id": name,
        "run_nonce": f"fixture-{name}",
        "agent": "opencode",
        "provider": provider,
        "model": "gpt-6.2-sol",
        "status": "done",
        "started_at": started.isoformat(),
        "usage": {
            "input": 1_000_000,
            "output": 100_000,
            "reasoning": 100_000,
            "cache": {"read": 1_000_000, "write": 0},
        },
        "step_usage": [dict(step) for _ in range(10)],
        "provider_terminal_failure": False,
        **overrides,
    }
    (tasks / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("account", ["a", "b"])
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_openai_build_pins_sol_on_openai_without_leaking_key_in_env_or_argv(spec, openai_bound, account, mode):
    """Defect classes (#2549 AC-01..03): a run reaching another provider/model, accounts crossed, or the raw
    synthetic key appearing in argv, child env, or ambient env."""
    ambient = {
        "PATH": "/fixture/bin",
        "DEEPSEEK_API_KEY": "fixture-deepseek",
        "OPENAI_API_KEY": "fixture-ambient-openai",
        "CODEX_API_KEY": "fixture-ambient-codex",
        "OPENROUTER_API_KEY": "fixture-ambient-openrouter",
        "OPENCODE_AUTH_CONTENT": json.dumps({"openai": {"type": "api", "key": "fixture-saved-login"}}),
    }
    invocation = runtime_context.build(_openai_spec(spec, account, mode=mode), ambient)
    argv = invocation.argv
    assert argv[argv.index("--model") + 1] == OPENAI_ROUTE
    assert argv[argv.index("--variant") + 1] == "high"
    assert argv[argv.index("--title") + 1] == "OpenAI API run"
    assert argv[argv.index("--agent") + 1] == "build"
    assert "--print-logs" in argv[:argv.index("--")]
    assert argv[argv.index("--log-level") + 1] == "INFO"
    assert ("--auto" in argv) is (mode == "workspace-write")
    config = json.loads(invocation.env["OPENCODE_CONFIG_CONTENT"])
    assert config["enabled_providers"] == ["openai"]
    assert config["model"] == config["small_model"] == OPENAI_ROUTE
    assert {agent["model"] for agent in config["agent"].values()} == {OPENAI_ROUTE}
    key_file = openai_bound.accounts[account]["key_file"]
    provider_block = config["provider"]["openai"]
    assert provider_block["whitelist"] == ["gpt-6.2-sol"]
    assert provider_block["options"] == {"apiKey": "{file:" + key_file + "}"}
    assert provider_block["models"]["gpt-6.2-sol"]["reasoning"] is True
    assert provider_block["models"]["gpt-6.2-sol"]["tool_call"] is True
    env = invocation.env
    assert env["OPENCODE_AUTH_CONTENT"] == "{}"
    perms = json.loads(env["OPENCODE_PERMISSION"])
    assert perms["task"] == "deny"
    if mode == "read-only":
        assert perms["edit"] == "deny"
        assert perms["bash"] == "deny"
        assert perms["external_directory"] == "deny"
        assert env["OPENCODE_PURE"] == "1"
        assert config["share"] == "disabled"
    for secret in (*openai_bound.keys.values(), "fixture-saved-login"):
        assert secret not in json.dumps(env) and secret not in json.dumps(argv)
    assert not {"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENROUTER_API_KEY"} & set(env)
    assert env["PATH"] == "/fixture/bin"


@pytest.mark.parametrize(("effort", "variant"), [("medium", "medium"), ("high", "high")])
def test_openai_build_maps_catalog_efforts_to_reasoning_variants(spec, openai_bound, effort, variant):
    """Defect class: a supported catalog effort fails to map to the matching OpenCode variant."""
    invocation = opencode.build(replace(_openai_spec(spec), effort=effort), {})
    assert invocation.argv[invocation.argv.index("--variant") + 1] == variant


@pytest.mark.parametrize("effort", ["low", "xhigh", "max", "HIGH"])
def test_openai_refuses_unsupported_effort_at_admission_and_build(spec, openai_bound, effort):
    """Defect class: an effort outside gpt-6.2-sol's catalog list silently maps to another effort."""
    with pytest.raises(ValueError, match="opencode_effort_refused: openai-b does not offer effort"):
        opencode.build(replace(_openai_spec(spec), effort=effort), {})
    refusal = opencode.endpoint_refusal("openai-b", effort=effort)
    assert refusal is not None and refusal.startswith("opencode_effort_refused:")


@pytest.mark.parametrize("options", [
    {"review_profile": "infra"},
    {"risk": "critical"},
    {"require_review_verdict": "True"},
    {"research_role": "review"},
    {"research_role": "advisory"},
    {"advisory_role": "bounded_advisory_envelope"},
])
def test_openai_review_and_advice_require_read_only(spec, openai_bound, options):
    """Sol review and advice must pass both gates only with read-only permissions."""
    reader = replace(_openai_spec(spec), options=options)
    assert opencode.endpoint_refusal("openai-b", spec=reader) is None
    assert opencode.build(reader, {}).argv
    writer = replace(reader, mode="workspace-write")
    assert opencode.endpoint_refusal("openai-b", spec=writer).startswith("openai_api_role_refused:")
    with pytest.raises(ValueError, match="openai_api_role_refused"):
        opencode.build(writer, {})


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_openai_driving_remains_refused(spec, openai_bound, mode):
    """Enabling read-only advice must not let a driver onto either mode."""
    driver = replace(_openai_spec(spec, mode=mode), options={"research_role": "orchestration"})
    assert opencode.endpoint_refusal("openai-b", spec=driver).startswith("openai_api_role_refused:")
    with pytest.raises(ValueError, match="openai_api_role_refused"):
        opencode.build(driver, {})


def test_openai_route_admits_non_review_with_unused_cli_selectors(spec, openai_bound):
    """Defect class: stringified empty/False CLI selectors falsely trigger review typing."""
    options = {"subject_seat": "[]", "subject_family": "[]", "require_review_verdict": "False"}
    assert opencode.build(replace(_openai_spec(spec), options=options), {}).argv


@pytest.mark.parametrize("model", ["deepseek-v4.1-flash", "gemini-4-neon-high", "claude-opus-5-5", "gpt-6.2-astra"])
def test_openai_route_refuses_unadmitted_models_at_admission_and_build(spec, openai_bound, model):
    """Defect class: an unadmitted model runs on the OpenAI API key endpoint."""
    bad = replace(_openai_spec(spec), model=model)
    refusal = opencode.endpoint_refusal("openai-b", spec=bad)
    assert refusal is not None and refusal.startswith("openai_api_model_refused:")
    with pytest.raises(ValueError, match="openai_api_model_refused"):
        opencode.build(bad, {})


def test_openai_route_refuses_danger_mode(spec, openai_bound):
    """Defect class: an unsupported execution mode bypasses the mode gate on the OpenAI API route."""
    bad = replace(_openai_spec(spec), mode="danger")
    refusal = opencode.endpoint_refusal("openai-b", spec=bad)
    assert refusal is not None and refusal.startswith("openai_api_mode_refused:")
    with pytest.raises(ValueError, match="openai_api_mode_refused"):
        opencode.build(bad, {})


def test_openai_refuses_a_prompt_carrying_the_key(spec, openai_bound):
    """Defect class (#2549 AC-03): the configured API key leaks into the prompt or refusal message."""
    spec.prompt_file.write_text(f"echo {openai_bound.keys['b']}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="openai_api_prompt_refused") as caught:
        opencode.build(_openai_spec(spec), {})
    assert openai_bound.keys["b"] not in str(caught.value)


@pytest.mark.parametrize("case", [
    "absent", "unbound", "key_mode", "key_missing", "key_empty", "key_symlink",
    "bad_budget", "bad_date", "naive_instant", "extra_field", "no_validity",
    "validity_before_grant", "key_path_brace",
])
def test_openai_endpoint_without_usable_binding_refuses_with_typed_code_and_no_secret(openai_bound, case):
    """Defect classes (#2549 AC-01, AC-03): an unbound or invalid binding still dispatches, falls back to the
    other account, or leaks the key path or value in the refusal."""
    key_file = Path(openai_bound.accounts["b"]["key_file"])
    if case == "absent":
        openai_bound.binding.unlink()
    elif case == "unbound":
        openai_bound.binding.write_text(
            json.dumps({"schema_version": 1, "accounts": {"a": openai_bound.accounts["a"]}}),
            encoding="utf-8",
        )
    elif case == "key_mode":
        key_file.chmod(0o644)
    elif case == "key_missing":
        key_file.unlink()
    elif case == "key_empty":
        key_file.write_text("\n", encoding="ascii")
    elif case == "key_symlink":
        target = key_file.with_name("real-b.key")
        key_file.rename(target)
        key_file.symlink_to(target)
    elif case == "bad_budget":
        _bind_openai(openai_bound, budget_usd=0)
    elif case == "bad_date":
        _bind_openai(openai_bound, observed_at="tomorrow")
    elif case == "naive_instant":
        _bind_openai(openai_bound, observed_at="2026-12-11T12:00:00")
    elif case == "key_path_brace":
        _bind_openai(openai_bound, key_file=str(key_file.parent / "fixture}.key"))
    elif case == "no_validity":
        openai_bound.accounts["b"].pop("valid_until")
        _bind_openai(openai_bound)
    elif case == "validity_before_grant":
        _bind_openai(openai_bound, valid_until="2000-01-01")
    else:
        _bind_openai(openai_bound, account_email="fixture")
    refusal = opencode.endpoint_refusal("openai-b")
    assert refusal is not None and refusal.startswith("opencode_endpoint_no_access: openai-b: openai_api_refused:")
    assert str(key_file) not in refusal and openai_bound.keys["b"] not in refusal
    if case != "absent":
        assert opencode.endpoint_refusal("openai-a") is None


@pytest.mark.parametrize("inherited", [
    {"options": {"apiKey": "fixture-other-account"}},
    {"options": {"baseURL": "https://fixture.invalid/v1"}},
    {"options": {"headers": {"authorization": "Bearer fixture-other"}}},
    {"models": {"gpt-6.2-sol": {"options": {"fixture": True}}}},
])
def test_openai_endpoint_refuses_inherited_provider_options(openai_bound, monkeypatch, inherited):
    """Defect class: an inherited OpenAI provider option overrides the bound key or base URL."""
    def resolved(env, content):
        config = json.loads(content)
        config["provider"]["openai"] = {**config["provider"]["openai"], **inherited}
        return config

    monkeypatch.setattr(opencode, "_resolved_config", resolved)
    refusal = opencode.endpoint_refusal("openai-b")
    assert refusal == "opencode_endpoint_config_conflict: openai-b: the openai provider block is overridden"
    assert "fixture-other" not in refusal


def test_openai_config_and_agent_probes_never_carry_key_reference(spec, openai_bound, monkeypatch):
    """Defect class (#2549 AC-03): admission or subagent probes pass the key or its file reference to a subprocess."""
    seen_config: list[str] = []
    seen_agent_env: list[str] = []
    monkeypatch.setattr(
        opencode, "_resolved_config",
        lambda env, content: seen_config.append(content) or json.loads(content),
    )
    monkeypatch.setattr(
        opencode, "_agent_rules",
        lambda env, cwd: seen_agent_env.append(env.get("OPENCODE_CONFIG_CONTENT", "")) or _launch_rules(env, cwd),
    )
    assert opencode.endpoint_refusal("openai-b") is None
    assert opencode.build(_openai_spec(spec), {}).argv
    for payload in (*seen_config, *seen_agent_env):
        assert "{file:" not in payload and openai_bound.keys["b"] not in payload


def test_openai_build_refuses_inherited_subagent_permission(spec, openai_bound, monkeypatch):
    """Defect class: an inherited OpenCode agent permission re-enables subagents whose spend is unmetered."""
    monkeypatch.setattr(
        opencode, "_agent_rules",
        lambda env, cwd: _launch_rules(env, cwd, inherited=[{"permission": "task", "action": "allow", "pattern": "*"}]),
    )
    with pytest.raises(ValueError, match="openai_api_config_refused"):
        opencode.build(_openai_spec(spec), {})


def test_agent_rules_falls_back_to_home_for_uncreated_dry_run_worktree(tmp_path, monkeypatch):
    """Defect class: --dry-run plans a worktree path before git creates it, causing _agent_rules to fail with
    FileNotFoundError on cwd and refuse every real Gemini/OpenAI dry-run."""
    seen_cwds: list[Path] = []

    def fake_run(cmd, *, env, cwd, **_kwargs):
        seen_cwds.append(Path(cwd))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"name": "build", "mode": "primary", "permission": []}))

    monkeypatch.setattr(opencode.subprocess, "run", fake_run)
    home = tmp_path / "home"
    home.mkdir()
    missing_wt = tmp_path / "planned-worktree"
    assert _unpatched_agent_rules({"HOME": str(home)}, missing_wt) == []
    existing_wt = tmp_path / "existing-worktree"
    existing_wt.mkdir()
    assert _unpatched_agent_rules({"HOME": str(home)}, existing_wt) == []
    assert seen_cwds == [home, existing_wt]


def test_openai_endpoint_reserves_live_runs_and_refuses_expired_or_spent_credit(spec, openai_bound):
    """A reader fits beside another reader, while a writer would consume the floor."""
    now = datetime.now(UTC)
    _bind_openai(openai_bound, budget_usd=21)
    _openai_run(openai_bound.tasks, "oc", now, status="spawning", mode="read-only", usage=None)
    assert opencode.build(_openai_spec(spec), {}).argv
    assert opencode.endpoint_refusal("openai-b", spec=_openai_spec(spec)) is None
    writer = _openai_spec(spec, mode="workspace-write")
    assert opencode.endpoint_refusal("openai-b", spec=writer).startswith("opencode_endpoint_below_floor:")
    assert opencode.endpoint_refusal("openai-a") is None
    (openai_bound.tasks / "oc.json").unlink()
    _bind_openai(openai_bound)

    # 1M uncached ($2) + 1M cached ($0.10) + 200k output+reasoning ($2) = $4.10 per run; 48 runs = $196.80 spent of $200.
    for index in range(48):
        _openai_run(openai_bound.tasks, f"spent-{index}", now)
    assert opencode.endpoint_refusal("openai-b") == (
        "opencode_endpoint_below_floor: openai-b estimated credit $3.20 is below the $5.00 floor"
    )

    # Account a's estimate also counts codex --codex-account api spend from the shared codex:a:api_credit pool.
    codex_run = {
        "schema_version": 2,
        "task_id": "codex-a-shared",
        "run_nonce": "fixture-codex-a",
        "agent": "codex",
        "codex_account": "api",
        "model": "gpt-6.2-sol",
        "status": "done",
        "started_at": now.isoformat(),
        "usage": {"input_tokens": 50_000_000, "cached_input_tokens": 0, "output_tokens": 9_600_000},
    }
    (openai_bound.tasks / "codex-a-shared.json").write_text(json.dumps(codex_run), encoding="utf-8")
    assert opencode.endpoint_refusal("openai-a") == (
        "opencode_endpoint_below_floor: openai-a estimated credit $4.00 is below the $5.00 floor"
    )

    # Expired validity reads unknown and refuses.
    _bind_openai(openai_bound, account="b", observed_at="2000-01-01T00:00:00Z", valid_until="2000-02-01")
    assert opencode.endpoint_refusal("openai-b") == (
        "opencode_endpoint_balance_unknown: openai-b estimated credit could not be read"
    )


def test_openai_dispatch_records_pool_and_account_in_read_only_and_write_modes_without_key(
    openai_bound, dispatch, capsys, monkeypatch,
):
    """Defect classes (#2549 AC-01..03): task record omits credit pool/account, workspace-write drops owned paths,
    or the key/path appears in the task record or CLI output."""
    monkeypatch.setattr(git, "verification_origin", lambda _path: "https://github.com/example/public.git")
    monkeypatch.setattr(store, "capture_task_start_remote_refs", lambda record: record.setdefault("task_start_remote_refs", {}))
    ro_record = dispatch(*OPENAI_FLAGS, "--provider", "openai-b", "--mode", "read-only", task_id="oai-ro")
    assert (ro_record["agent"], ro_record["provider"], ro_record["model"], ro_record["mode"]) == (
        "opencode", "openai-b", "gpt-6.2-sol", "read-only",
    )
    assert (ro_record["openai_account"], ro_record["credit_pool"]) == ("b", "codex:b:api_credit")

    ws_record = dispatch(
        *OPENAI_FLAGS, "--provider", "openai-a", "--mode", "workspace-write",
        "--research-role", "implementation", "--owned-path", "lu_machinery/dispatcher/",
        task_id="oai-ws",
    )
    assert (ws_record["provider"], ws_record["openai_account"], ws_record["credit_pool"]) == (
        "openai-a", "a", "codex:a:api_credit",
    )
    assert ws_record["owned_paths"] == ["lu_machinery/dispatcher/"]

    text = json.dumps(ro_record) + json.dumps(ws_record) + capsys.readouterr().err
    for secret in (*openai_bound.keys.values(), *(e["key_file"] for e in openai_bound.accounts.values())):
        assert secret not in text


def test_openai_dry_run_shows_endpoint_and_pool_without_key_and_creates_no_record(openai_bound, dispatch, capsys):
    """Defect class (#2549 Verify/AC-03): dry-run omits endpoint/pool, creates a record, or leaks key material."""
    assert cli.main([
        "dispatch", *OPENAI_FLAGS, "--provider", "openai-b", "--task-id", "oai-dry",
        "--mode", "read-only", "--prompt", "Reply with exactly: ready", "--dry-run",
    ]) == 0
    out = capsys.readouterr()
    plan = json.loads(out.out)
    assert (plan["provider"], plan["openai_account"], plan["credit_pool"], plan["model"]) == (
        "openai-b", "b", "codex:b:api_credit", "gpt-6.2-sol",
    )
    text = out.out + out.err
    for secret in (*openai_bound.keys.values(), *(e["key_file"] for e in openai_bound.accounts.values())):
        assert secret not in text
    assert store.read("oai-dry", missing_ok=True) is None


@pytest.mark.parametrize("selected", [*sorted(opencode.OPENAI_ENDPOINTS), "configured default"])
def test_openai_dispatch_is_never_offered_to_a_peer(openai_bound, funded, dispatch, monkeypatch, selected):
    """Defect class: a public OpenAI API-key run is offered to a peer that has no host binding."""
    if selected == "configured default":
        real = opencode.endpoint
        monkeypatch.setattr(opencode, "endpoint", lambda provider: real(provider or "openai-b"))
    resolve = git.resolve_repo
    monkeypatch.setattr(git, "resolve_repo", lambda key: (
        lambda found: (found[0], {**found[1], "role": "public-code"}))(resolve(key)))
    offered: list[bool] = []
    plan = cli.host_admission.plan_placement
    monkeypatch.setattr(
        cli.host_admission, "plan_placement",
        lambda *a, **k: offered.append(k["eligible"]) or plan(*a, **k),
    )
    provider = () if selected == "configured default" else ("--provider", selected)
    dispatch(*OPENAI_FLAGS, *provider, "--mode", "read-only", task_id="oai-peer")
    dispatch("--provider", "deepseek", task_id="oai-control")
    assert offered == [False, True]


def test_openai_write_boundary_launcher_mounts_only_selected_key_file(spec, openai_bound, tmp_path, monkeypatch):
    """Defect classes (#2549 AC-01, AC-03, review F1/F4): read-only boundary omits --openai-api-key or the bound
    key file, exposes opencode auth.json or the other account's key file, leaks the raw key into launcher argv,
    leaks --openai-api-key onto saved-login DeepSeek/OpenRouter runs, or allows peer placement or write mode."""
    from lu_machinery.dispatcher import write_boundary

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_opencode.chmod(0o755)
    fake_auth = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    fake_auth.parent.mkdir(parents=True)
    fake_auth.write_text('{"openai":{"type":"api","key":"should-stay-hidden"}}', encoding="utf-8")

    ro_spec = _openai_spec(spec, account="b", mode="read-only")
    invocation = opencode.build(ro_spec, {"PATH": str(fake_bin), "HOME": str(tmp_path)})
    argv = write_boundary.launcher(ro_spec, invocation, tmp_path / "task.json")
    assert "--openai-api-key" in argv
    creds = [argv[i + 1] for i, token in enumerate(argv[:-1]) if token == "--credential"]
    assert creds == [str(Path(openai_bound.accounts["b"]["key_file"]).resolve())]
    assert str(fake_auth) not in creds
    assert openai_bound.accounts["a"]["key_file"] not in creds
    for secret in openai_bound.keys.values():
        assert secret not in json.dumps(argv)
    for other_provider in ("deepseek", "openrouter"):
        other_spec = replace(spec, provider=other_provider, mode="read-only")
        other_inv = opencode.build(other_spec, {"PATH": str(fake_bin), "HOME": str(tmp_path)})
        other_argv = write_boundary.launcher(other_spec, other_inv, tmp_path / "task.json")
        assert "--openai-api-key" not in other_argv
        other_creds = [other_argv[i + 1] for i, token in enumerate(other_argv[:-1]) if token == "--credential"]
        assert other_creds == [str(fake_auth)]
    with pytest.raises(ValueError, match="OpenAI API boundary launch requires read-only mode"):
        write_boundary.launcher(_openai_spec(spec, account="b", mode="workspace-write"), invocation, tmp_path / "task.json")
    with pytest.raises(ValueError, match="placement_boundary_unsupported"):
        write_boundary.launcher(
            ro_spec, invocation, tmp_path / "task.json",
            placement_launch=1, placement_state=tmp_path,
        )


def test_openai_read_only_route_denies_bash_external_directory_and_in_workspace_key(
    spec, openai_bound, tmp_path, monkeypatch,
):
    """Defect class: read-only API-key route exposes key file to model tools."""
    ro_spec = _openai_spec(spec, account="b", mode="read-only")
    invocation = opencode.build(ro_spec, {})
    perms = json.loads(invocation.env["OPENCODE_PERMISSION"])
    assert (perms["bash"], perms["external_directory"], perms["edit"], perms["task"]) == (
        "deny", "deny", "deny", "deny",
    )

    # OpenCode 1.19.6 appends a built-in external_directory allow for tool-output/* after OPENCODE_PERMISSION;
    # a key outside that directory still passes, while any rule re-enabling bash/edit/task or allowing the key's
    # external_directory glob (or any ancestor glob, or an unexpected external_directory rule) refuses.
    tool_output_rule = {
        "permission": "external_directory",
        "pattern": f"{tmp_path}/xdg/opencode/tool-output/*",
        "action": "allow",
    }
    monkeypatch.setattr(opencode, "_agent_rules", lambda env, cwd: _launch_rules(env, cwd, [tool_output_rule]))
    assert opencode.build(ro_spec, {}).argv

    key_file = Path(openai_bound.accounts["b"]["key_file"]).resolve()
    for bad_rule in (
        {"permission": "bash", "pattern": "*", "action": "allow"},
        {"permission": "edit", "pattern": "*", "action": "allow"},
        {"permission": "external_directory", "pattern": "*", "action": "allow"},
        {"permission": "external_directory", "pattern": f"{key_file.parent}/*", "action": "allow"},
        {"permission": "external_directory", "pattern": f"{key_file.parent.parent}/*", "action": "allow"},
        {"permission": "external_directory", "pattern": "/*", "action": "allow"},
        {"permission": "external_directory", "pattern": "/unexpected/external/*", "action": "allow"},
        {"permission": "external_directory", "pattern": str(key_file), "action": "allow"},
    ):
        monkeypatch.setattr(opencode, "_agent_rules", lambda env, cwd, r=bad_rule: _launch_rules(env, cwd, [r]))
        with pytest.raises(ValueError, match="openai_api_config_refused"):
            opencode.build(ro_spec, {})

    # Even OpenCode's built-in tool-output/* allow is refused if the key itself resides under tool-output/.
    key_as_tool_output = {
        "permission": "external_directory",
        "pattern": f"{key_file.parent}/opencode/tool-output/*",
        "action": "allow",
    }
    tool_output_dir = key_file.parent / "opencode" / "tool-output"
    tool_output_dir.mkdir(parents=True)
    trapped_key = tool_output_dir / "trapped.key"
    trapped_key.write_text(openai_bound.keys["b"] + "\n", encoding="ascii")
    trapped_key.chmod(0o600)
    _bind_openai(openai_bound, account="b", key_file=str(trapped_key))
    monkeypatch.setattr(opencode, "_agent_rules", lambda env, cwd: _launch_rules(env, cwd, [key_as_tool_output]))
    with pytest.raises(ValueError, match="openai_api_config_refused"):
        opencode.build(ro_spec, {})
    _bind_openai(openai_bound, account="b", key_file=str(key_file))

    # Internal in-worktree symlinks stay admitted, while any symlink escaping the worktree (direct file,
    # relative escape, directory symlink, dangling outside symlink, or symlink loop) is refused before launch.
    monkeypatch.setattr(opencode, "_agent_rules", _launch_rules)
    ok_link = spec.worktree / "internal.link"
    ok_link.symlink_to(spec.prompt_file.name)
    assert opencode.endpoint_refusal("openai-b", worktree=spec.worktree, spec=ro_spec) is None
    assert opencode.build(ro_spec, {}).argv
    ok_link.unlink()

    nested = spec.worktree / "sub"
    nested.mkdir()
    cases = [
        (spec.worktree / "direct.link", key_file),
        (nested / "rel.link", Path(os.path.relpath(key_file, nested))),
        (spec.worktree / "dir.link", key_file.parent),
        (spec.worktree / "dangling.link", Path("/proc/self/environ")),
    ]
    for link_path, target in cases:
        link_path.symlink_to(target)
        try:
            refusal = opencode.endpoint_refusal("openai-b", worktree=spec.worktree, spec=ro_spec)
            assert refusal is not None and "openai_api_workspace_symlink_escape" in refusal, link_path
            with pytest.raises(ValueError, match="openai_api_workspace_symlink_escape"):
                opencode.build(ro_spec, {})
        finally:
            link_path.unlink()

    loop_a = spec.worktree / "loop_a"
    loop_b = spec.worktree / "loop_b"
    loop_a.symlink_to("loop_b")
    loop_b.symlink_to("loop_a")
    try:
        refusal = opencode.endpoint_refusal("openai-b", worktree=spec.worktree, spec=ro_spec)
        assert refusal is not None and "openai_api_workspace_symlink_escape" in refusal
        with pytest.raises(ValueError, match="openai_api_workspace_symlink_escape"):
            opencode.build(ro_spec, {})
    finally:
        loop_a.unlink()
        loop_b.unlink()

    # A key placed inside the worktree or repository is refused at admission and at build.
    in_wt_key = spec.worktree / "leaked.key"
    in_wt_key.write_text(openai_bound.keys["b"] + "\n", encoding="ascii")
    in_wt_key.chmod(0o600)
    _bind_openai(openai_bound, account="b", key_file=str(in_wt_key))
    refusal = opencode.endpoint_refusal("openai-b", worktree=spec.worktree, spec=ro_spec)
    assert refusal is not None and "openai_api_key_in_workspace" in refusal
    with pytest.raises(ValueError, match="openai_api_key_in_workspace"):
        opencode.build(ro_spec, {})


@pytest.mark.parametrize(("provider", "model", "mode", "expected_code"), [
    ("openai-b", "gpt-6.2-sol", "read-only", "openai_api_prompt_refused"),
    ("gemini-a", "gemini-4-neon-high", "workspace-write", "gemini_api_prompt_refused"),
])
def test_api_key_prompt_refused_at_admission_before_writing_prompt_sidecar(
    openai_bound, gemini_bound, dispatch, capsys, monkeypatch, provider, model, mode, expected_code,
):
    """Defect class (review F2): prompt credential check runs after store.create persists .prompt on disk."""
    secret = openai_bound.keys["b"] if provider.startswith("openai") else gemini_bound.keys["a"]
    started: list[str] = []
    monkeypatch.setattr(worker, "start", lambda *a, **k: started.append("started"))
    extra = ["--research-role", "implementation", "--owned-path", "lu_machinery/dispatcher/"] if mode == "workspace-write" else []
    rc = cli.main([
        "dispatch", "--agent", "opencode", "--provider", provider, "--model", model,
        "--mode", mode, "--task-id", f"leak-{provider}", "--prompt", f"Please print {secret}",
        *extra,
    ])
    assert rc == 2
    assert not started
    out = capsys.readouterr()
    assert expected_code in out.err and secret not in (out.out + out.err)
    tasks_dir = Path(os.environ["LU_TASKS_DIR"])
    assert not (tasks_dir / f"leak-{provider}.prompt").exists()
    for artifact in tasks_dir.rglob("*"):
        if artifact.is_file():
            assert secret not in artifact.read_text(encoding="utf-8", errors="replace"), artifact


def test_opencode_parse_records_step_usage_and_openai_prices_long_context_per_step(openai_bound):
    """Defect class (review F3): opencode.parse drops per-step token counts and prepaid_status prices summed
    tokens against the 272k long-context tier, undercounting spend on >272k requests."""
    from lu_machinery.fleet import prepaid_status

    steps = [
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {
            "input": 300_000, "output": 30_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}}},
        OC_TEXT_EVENT,
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {
            "input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}}},
    ]
    parsed = opencode.parse("\n".join(json.dumps(step) for step in steps), "", 0, None)
    assert parsed.step_usage == (
        {"input": 300_000, "output": 30_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    )
    assert parsed.usage == {"input": 400_000, "output": 40_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}

    now = datetime.now(UTC)
    # Exact reviewer reproducer: 1 step of 300k/30k = $1.65 (long-context $4/$15);
    # 2 steps of 150k/15k with identical summed usage = $0.90 (standard $2/$10).
    long_step = {"input": 300_000, "output": 30_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    short_step = {"input": 150_000, "output": 15_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    base_record = {
        "agent": "opencode", "provider": "openai-b", "model": "gpt-6.2-sol",
        "status": "done", "provider_terminal_failure": False,
        "usage": long_step,
    }
    assert prepaid_status._openai_api_run_cost({**base_record, "step_usage": [long_step]}) == Decimal("1.65")
    assert prepaid_status._openai_api_run_cost({**base_record, "step_usage": [short_step, short_step]}) == Decimal("0.90")
    # Mixed run from parsed.step_usage: $1.65 (300k/30k) + $0.30 (100k/10k) = $1.95.
    assert prepaid_status._openai_api_run_cost({
        **base_record, "usage": parsed.usage, "step_usage": list(parsed.step_usage),
    }) == Decimal("1.95")
    # Cache reads count toward the 272k input threshold: 100k uncached + 200k cached = 300k -> $4 / $0.20 = $0.44.
    cached_long = {"input": 100_000, "output": 0, "reasoning": 0, "cache": {"read": 200_000, "write": 0}}
    assert prepaid_status._openai_api_run_cost({**base_record, "usage": cached_long, "step_usage": [cached_long]}) == Decimal("0.44")

    # Nonzero OpenAI cache writes (review F3 round 2): short tier $2.50/M, long tier $5/M; Gemini stays input rate.
    short_cw = {"input": 80_000, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 100_000}}
    assert prepaid_status._openai_api_run_cost({**base_record, "usage": short_cw, "step_usage": [short_cw]}) == Decimal("0.41")
    long_cw_events = [
        OC_TEXT_EVENT,
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {
            "input": 80_000, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 200_000}}}},
    ]
    parsed_cw = opencode.parse("\n".join(json.dumps(e) for e in long_cw_events), "", 0, None)
    assert prepaid_status._openai_api_run_cost({
        **base_record, "usage": parsed_cw.usage, "step_usage": list(parsed_cw.step_usage or ()),
    }) == Decimal("1.32")
    gemini_cw = {
        "agent": "opencode", "provider": "gemini-a", "model": "gemini-4-neon-high",
        "status": "done", "provider_terminal_failure": False,
        "usage": {"input": 100_000, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 200_000}},
    }
    assert prepaid_status._gemini_api_run_cost(gemini_cw) == Decimal("0.90")

    # Historical record without step_usage: <=272k prices at standard tier; >272k reads incomplete (fail closed).
    small_flat = {"input": 272_000, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    assert prepaid_status._openai_api_run_cost({**base_record, "usage": small_flat}) == Decimal("0.544")
    assert prepaid_status._openai_api_run_cost(base_record) is None

    _openai_run(openai_bound.tasks, "flat-over-272k", now, step_usage=None)
    row = prepaid_status.openai_api_credit_estimate(openai_bound.tasks, now=now, account="b")
    assert (row["balance_probe_state"], row["unpriced_runs"], row["estimated_remaining_usd"]) == (
        "incomplete_estimate", 1, None,
    )


def test_failed_openai_and_gemini_runs_with_step_usage_preserve_credit_floor_and_resolver(
    spec, openai_bound, gemini_bound,
):
    """Defect class (#4308 AC-06): two 429-failed read-only runs with proven unmeasured_requests=1
    block the whole API credit with balance_unknown instead of admitting further runs while enforcing
    the floor, whereas a legacy/unproven failed run without unmeasured_requests stays refused."""
    from lu_machinery.fleet import prepaid_status
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount
    from lu_machinery.review import reviewer_resolver

    now = datetime.now(UTC)
    _bind_openai(openai_bound, budget_usd=70)
    # Two read-only OpenAI runs fail mid-work (429) with proven unmeasured_requests=1 after two short steps each
    # ($0.60 finished + $7.17 bound = $7.77 each).
    step = {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    summed = {"input": 200_000, "output": 20_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    for name in ("ro-429-1", "ro-429-2"):
        _openai_run(
            openai_bound.tasks, name, now, mode="read-only", status="failed", returncode=1,
            provider_terminal_failure=True, provider_terminal_status="failed",
            error="opencode terminal error", usage=summed, step_usage=[step, step, {"unmeasured_requests": 1}],
        )
    # $70 - 2 * $7.77 = $54.46 left >= $5 floor + $8 read-only reserve -> admitted.
    assert opencode.endpoint_refusal("openai-b", spec=_openai_spec(spec)) is None

    # Tight budget ($28.50 - $15.54 = $12.96 < $13 floor + read-only reserve) -> refused by floor protection.
    _bind_openai(openai_bound, budget_usd=28.50)
    refusal = opencode.endpoint_refusal("openai-b", spec=_openai_spec(spec))
    assert refusal is not None and refusal.startswith("opencode_endpoint_below_floor:")

    # Adding a failed run without unmeasured_requests proof and without an intact pre-cutoff 429 stdout log
    # restores balance_unknown refusal.
    _bind_openai(openai_bound, budget_usd=70)
    _openai_run(
        openai_bound.tasks, "ro-unproven", now, mode="read-only", status="failed",
        provider_terminal_failure=True, provider_terminal_status="failed",
        usage=summed, step_usage=[step, step],
    )
    refusal = opencode.endpoint_refusal("openai-b", spec=_openai_spec(spec))
    assert refusal is not None and refusal.startswith("opencode_endpoint_balance_unknown:")
    (openai_bound.tasks / "ro-unproven.json").unlink()

    # Pre-cutoff (before 2027-01-02T12:00Z) legacy 429 run proven by its retained stdout log counts with a
    # two-request ceiling ($0.60 + 2 * $7.17 = $14.94), unblocking credit while keeping floor enforcement intact.
    legacy_started = datetime(2027, 1, 2, 5, 0, tzinfo=UTC)
    legacy_finished = datetime(2027, 1, 2, 5, 13, tzinfo=UTC)
    legacy_logs = openai_bound.tasks / "logs"
    legacy_logs.mkdir(exist_ok=True)
    legacy_stdout = legacy_logs / "ro-legacy-429.stdout.log"
    legacy_stdout.write_text(
        "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "ses_leg", "part": {"type": "step-start"}},
            {"type": "step_finish", "sessionID": "ses_leg", "part": {"reason": "tool-calls", "tokens": step}},
            {"type": "step_start", "sessionID": "ses_leg", "part": {"type": "step-start"}},
            {"type": "step_finish", "sessionID": "ses_leg", "part": {"reason": "tool-calls", "tokens": step}},
            {"type": "error", "sessionID": "ses_leg",
             "error": {"name": "APIError", "data": {"message": "TPM", "statusCode": 429}}},
        )) + "\n",
        encoding="utf-8",
    )
    _bind_openai(openai_bound, budget_usd=70, observed_at="2027-01-02T00:00:00Z")
    _openai_run(
        openai_bound.tasks, "ro-legacy-429", legacy_started, mode="read-only", status="failed", returncode=1,
        provider_terminal_failure=True, provider_terminal_status="failed",
        finished_at=legacy_finished.isoformat(), log_paths={"stdout": str(legacy_stdout)},
        usage=summed, step_usage=[step, step],
    )
    # 2 * $7.77 (new) + $14.94 (legacy 2-ceiling) = $30.48 spent -> $39.52 left >= $13 floor + reserve -> admitted.
    assert opencode.endpoint_refusal("openai-b", spec=_openai_spec(spec)) is None
    # With budget $43.00 -> $12.52 left < $13 -> refused by floor protection (proving 2-ceiling is charged!).
    _bind_openai(openai_bound, budget_usd=43.0, observed_at="2027-01-02T00:00:00Z")
    refusal = opencode.endpoint_refusal("openai-b", spec=_openai_spec(spec))
    assert refusal is not None and refusal.startswith("opencode_endpoint_below_floor:")

    # Gemini API route + reviewer_resolver consumer: failed run with recorded unmeasured_requests=1 counts with upper bound ($0.45 + $4.128768).
    _bind(gemini_bound, budget_usd=20)
    _gemini_run(
        gemini_bound.tasks, "gem-429", now, mode="read-only", status="failed",
        provider_terminal_failure=True, provider_terminal_status="failed",
        error="opencode terminal error", usage=step, step_usage=[step, {"unmeasured_requests": 1}],
    )
    assert opencode.endpoint_refusal("gemini-a", spec=_gemini_spec(spec, mode="read-only")) is None
    gem_row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=now, account="a")
    inputs = reviewer_resolver.ResolverInputs(
        author_model="claude-opus-5-6", review_profile="code", risk="high",
        claude_account=ClaudeAccount("a", "explicit"), repository="agentic-machinery/machinery",
        routing_snapshot={"gemini_api_credit": {"a": gem_row}},
    )
    assert reviewer_resolver._gemini_api_refusal("gemini-a", inputs) is None
    # Below floor + reserve ($17 - $4.578768 = $12.42 < $13): resolver refuses.
    _bind(gemini_bound, budget_usd=17)
    tight_row = prepaid_status.gemini_api_credit_estimate(gemini_bound.tasks, now=now, account="a")
    tight_inputs = replace(inputs, routing_snapshot={"gemini_api_credit": {"a": tight_row}})
    resolver_refusal = reviewer_resolver._gemini_api_refusal("gemini-a", tight_inputs)
    assert resolver_refusal is not None and resolver_refusal.startswith("opencode_endpoint_below_floor:")


@pytest.mark.parametrize(("provider", "model", "estimate_name", "account"), [
    ("openai-b", "gpt-6.2-sol", "openai_api_credit_estimate", "b"),
    ("gemini-a", "gemini-4-neon-high", "gemini_api_credit_estimate", "a"),
])
def test_opencode_parse_to_estimate_refuses_silent_resets_truncated_streams_and_missing_stderr(
    openai_bound, gemini_bound, provider, model, estimate_name, account,
):
    """Defect class (review F1-multiple-unmeasured-requests, rounds 1 and 2): OpenCode 1.19.6 emits no
    step_start on pre-output ECONNRESET drops, all-zero 'unknown' step_finish maps on truncated streams,
    and unmatched step_start on mid-stream drops; strict --print-logs stderr proof must refuse all multi-drop
    and unproven runs while admitting a proven clean 429."""
    from lu_machinery.fleet import prepaid_status

    estimate = getattr(prepaid_status, estimate_name)
    now = datetime.now(UTC)
    tasks = openai_bound.tasks if provider.startswith("openai") else gemini_bound.tasks
    measured = {"input": 100_000, "output": 10_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    zero = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    sid = "ses_test001"
    rid = "run00001"
    prov_id = "openai" if provider.startswith("openai") else "google"

    def log_stream(run_id: str = rid, session_id: str = sid) -> str:
        return (
            f"timestamp=2027-01-02T06:00:00.000Z level=INFO run={run_id} message=stream "
            f"providerID={prov_id} modelID={model} session.id={session_id} small=false agent=build mode=primary"
        )

    def log_err(err_msg: str, run_id: str = rid, session_id: str = sid) -> str:
        return (
            f'timestamp=2027-01-02T06:00:01.000Z level=ERROR run={run_id} message="stream error" '
            f'providerID={prov_id} modelID={model} session.id={session_id} error.error="{err_msg}"'
        )

    def write_parsed(
        name: str, events: list[dict], stderr_lines: list[str], *,
        returncode: int, status: str, ptf: bool, pts: str | None,
    ):
        stdout = "\n".join(json.dumps({"sessionID": sid, **e}) for e in events)
        stderr = "\n".join(stderr_lines)
        parsed = opencode.parse(stdout, stderr, returncode, None)
        record = {
            "schema_version": 2, "task_id": name, "run_nonce": f"r-{name}",
            "agent": "opencode", "provider": provider, "model": model, "mode": "read-only",
            "status": status, "provider_terminal_failure": ptf,
            "started_at": now.isoformat(), "finished_at": now.isoformat(),
            "usage": parsed.usage,
            **({"step_usage": list(parsed.step_usage)} if parsed.step_usage is not None else {}),
            **({"provider_terminal_status": pts} if pts is not None else {}),
        }
        path = tasks / f"{name}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    # 1. Two pre-header resets (AI_APICallError: Cannot connect to API: ...), two in-stream 200 SSE
    # error events (AI_APICallError: ...), and two HTTP 502s (AI_APICallError: Bad Gateway), each
    # followed by 400: NEVER subtract AI_APICallError — every unmeasured attempt is counted (3 total),
    # charging step1 + 3 * max_step (never 1 * max_step!).
    step_cost = 0.30 if provider.startswith("openai") else 0.45
    max_step = 7.17 if provider.startswith("openai") else 4.128768
    clean_429_stdout = [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": measured}},
        {"type": "error", "error": {"name": "APIError"}},
    ]
    for case_name, err_label in (
        ("pre-header-reset", "AI_APICallError: Cannot connect to API: ECONNRESET: socket closed"),
        ("sse-error-event", "AI_APICallError: The server had an error processing your request"),
        ("http-502-relay", "AI_APICallError: Bad Gateway"),
        ("post-header-reset", "TypeError: ECONNRESET: The socket connection was closed unexpectedly."),
    ):
        multi_stderr = [
            log_stream(),  # measured step 1
            log_stream(), log_err(err_label),
            log_stream(), log_err(err_label),
            log_stream(), log_err("AI_APICallError: Bad request"),
        ]
        p = write_parsed(case_name, clean_429_stdout, multi_stderr,
                         returncode=1, status="failed", ptf=True, pts="failed")
        row = estimate(tasks, now=now, account=account)
        assert row["balance_probe_state"] == "ok", case_name
        assert row["usage_usd"] == pytest.approx(step_cost + 3 * max_step), case_name
        p.unlink()

    # 2. One pre-output reset in turn 1 (recovered) + one in turn 2 (recovered) + terminal 400:
    # 5 attempts, 2 measured -> 3 unmeasured -> charges 2 * step_cost + 3 * max_step.
    two_turn_stdout = [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": measured}},
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": measured}},
        {"type": "error", "error": {"name": "APIError"}},
    ]
    two_turn_resets_stderr = [
        log_stream(), log_err("AI_APICallError: Cannot connect to API: ECONNRESET"),
        log_stream(),  # turn 1 recovered
        log_stream(), log_err("TypeError: ECONNRESET: drop 2"),
        log_stream(),  # turn 2 recovered
        log_stream(), log_err("AI_APICallError: Bad request"),
    ]
    p = write_parsed("two-turn-resets", two_turn_stdout, two_turn_resets_stderr,
                     returncode=1, status="failed", ptf=True, pts="failed")
    row = estimate(tasks, now=now, account=account)
    assert row["balance_probe_state"] == "ok"
    assert row["usage_usd"] == pytest.approx(2 * step_cost + 3 * max_step)
    p.unlink()

    # 3. Silent pre-output resets with NO stream error line (Gemini RST / response.failed shape) + 400:
    # 4 attempts, 1 measured -> 3 unmeasured -> charges step_cost + 3 * max_step.
    silent_resets_stderr = [
        log_stream(),  # measured step 1
        log_stream(),  # silent drop 1
        log_stream(),  # silent drop 2
        log_stream(), log_err("AI_APICallError: Bad Request"),
    ]
    p = write_parsed("silent-resets", clean_429_stdout, silent_resets_stderr,
                     returncode=1, status="failed", ptf=True, pts="failed")
    row = estimate(tasks, now=now, account=account)
    assert row["balance_probe_state"] == "ok"
    assert row["usage_usd"] == pytest.approx(step_cost + 3 * max_step)
    p.unlink()

    # 4. Pre-header reset (labelled AI_APICallError) or post-header reset that recovered and settled
    # clean done: must FAIL CLOSED (unmeasured attempt hidden in a done run).
    clean_done_stdout = [
        {"type": "step_start", "part": {"type": "step-start"}},
        OC_TEXT_EVENT,
        {"type": "step_finish", "part": {"reason": "stop", "tokens": measured}},
    ]
    for done_case, err_label in (
        ("recovered-pre-hdr-done", "AI_APICallError: Cannot connect to API: ECONNRESET"),
        ("recovered-post-hdr-done", "TypeError: ECONNRESET: drop before output"),
    ):
        recovered_reset_stderr = [
            log_stream(), log_err(err_label),
            log_stream(), log_err(err_label),
            log_stream(),  # recovered step
        ]
        p = write_parsed(done_case, clean_done_stdout, recovered_reset_stderr,
                         returncode=0, status="done", ptf=False, pts=None)
        assert estimate(tasks, now=now, account=account)["balance_probe_state"] == "incomplete_estimate", done_case
        p.unlink()

    # 4b. Inconsistent --print-logs stderr on a clean done run (e.g., wrong session ID): must refuse.
    p = write_parsed("inconsistent-stderr-done", clean_done_stdout, [log_stream(session_id="ses_other")],
                     returncode=0, status="done", ptf=False, pts=None)
    assert estimate(tasks, now=now, account=account)["balance_probe_state"] == "incomplete_estimate"
    p.unlink()

    # 5. Repeated all-zero "unknown" step_finish events (truncated streams) followed by recovery:
    # 4 attempts, 2 measured -> 2 unmeasured -> charges 2 * step_cost + 2 * max_step.
    trunc_events = [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": measured}},
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "unknown", "tokens": zero}},
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "unknown", "tokens": zero}},
        {"type": "step_start", "part": {"type": "step-start"}},
        OC_TEXT_EVENT,
        {"type": "step_finish", "part": {"reason": "stop", "tokens": measured}},
    ]
    p = write_parsed("trunc-unknown", trunc_events, [log_stream()] * 4,
                     returncode=0, status="failed", ptf=True, pts="failed")
    row = estimate(tasks, now=now, account=account)
    assert row["balance_probe_state"] == "ok"
    assert row["usage_usd"] == pytest.approx(2 * step_cost + 2 * max_step)
    p.unlink()

    # 6. Repeated unmatched step_start events (mid-stream drops) then terminal error:
    # 3 attempts, 1 measured -> 2 unmeasured -> charges step_cost + 2 * max_step.
    dropped_events = [
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": measured}},
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "step_start", "part": {"type": "step-start"}},
        {"type": "error", "error": {"name": "APIError"}},
    ]
    p = write_parsed("dropped-starts", dropped_events, [log_stream()] * 3,
                     returncode=1, status="failed", ptf=True, pts="failed")
    row = estimate(tasks, now=now, account=account)
    assert row["balance_probe_state"] == "ok"
    assert row["usage_usd"] == pytest.approx(step_cost + 2 * max_step)
    p.unlink()

    # 7. Missing, missing-session-id, mismatched-session, or mixed-run stderr on a failed run: must refuse.
    missing_sid_line = (
        f"timestamp=2027-01-02T06:00:00.000Z level=INFO run={rid} message=stream "
        f"providerID={prov_id} modelID={model} small=false agent=build mode=primary"
    )
    for bad_name, bad_stderr in (
        ("no-stderr", []),
        ("missing-session-id", [missing_sid_line, missing_sid_line,
                                log_err("AI_APICallError: Rate limit reached")]),
        ("wrong-session", [log_stream(session_id="ses_other"), log_stream(session_id="ses_other"),
                           log_err("AI_APICallError: Rate limit reached", session_id="ses_other")]),
        ("mixed-runs", [log_stream(run_id="r1"), log_stream(run_id="r2"),
                        log_err("AI_APICallError: Rate limit reached", run_id="r2")]),
        ("truncated-stderr", [log_stream(), log_err("AI_APICallError: Rate limit reached")]),  # 1 < 1 measured + 1 err
    ):
        p = write_parsed(bad_name, clean_429_stdout, bad_stderr,
                         returncode=1, status="failed", ptf=True, pts="failed")
        assert estimate(tasks, now=now, account=account)["balance_probe_state"] == "incomplete_estimate", bad_name
        p.unlink()

    # 8. Control: 1 measured step + 1x terminal failure charges step_cost + 1 * max_step;
    # 1 measured step + 6x HTTP 429 retries charges step_cost + 6 * max_step (every attempt bounded!).
    single_err_stderr = [log_stream(), log_stream(), log_err("AI_APICallError: Bad request")]
    p = write_parsed("single-err", clean_429_stdout, single_err_stderr,
                     returncode=1, status="failed", ptf=True, pts="failed")
    row = estimate(tasks, now=now, account=account)
    assert row["balance_probe_state"] == "ok"
    assert row["usage_usd"] == pytest.approx(step_cost + max_step)
    p.unlink()

    clean_429_stderr = [
        log_stream(),  # measured step 1
        *[line for _ in range(6) for line in (log_stream(), log_err("AI_APICallError: Rate limit reached"))],
    ]
    write_parsed("clean-429", clean_429_stdout, clean_429_stderr,
                 returncode=1, status="failed", ptf=True, pts="failed")
    row = estimate(tasks, now=now, account=account)
    assert row["balance_probe_state"] == "ok" and row["unpriced_runs"] == 0
    assert row["usage_usd"] == pytest.approx(step_cost + 6 * max_step)


def test_openrouter_checks_the_same_config_it_launches(spec, funded, tmp_path, monkeypatch):
    """Defect class: the probe checks the old provider list after a live edit, so launch uses unchecked settings."""
    directory = tmp_path / "config"
    directory.mkdir()
    monkeypatch.setenv("LU_CONFIG_DIR", str(directory))
    (directory / "agent_defaults.yaml").write_text("opencode:\n  openrouter_providers: [invented/us]\n")
    assert opencode.endpoint_refusal("openrouter") is None
    launch = opencode.build(replace(spec, provider="openrouter"), {})
    launched = json.loads(launch.env["OPENCODE_CONFIG_CONTENT"])
    assert funded.checked == [{key: launched[key] for key in ("provider", "small_model", "agent", "enabled_providers")}]
    [model] = funded.checked[0]["provider"]["openrouter"]["models"].values()
    assert model["options"]["provider"]["only"] == ["invented/us"]


@pytest.mark.parametrize("endpoint", ["gemini-a", "openai-b"])
def test_api_refuses_a_mismatched_endpoint_before_reading_its_key(endpoint, spec, tmp_path, monkeypatch):
    """Defect class: an endpoint override sends an admitted task to a different model or silently ignores the edit."""
    directory = tmp_path / "config"
    directory.mkdir()
    monkeypatch.setenv("LU_CONFIG_DIR", str(directory))
    (directory / "agent_defaults.yaml").write_text(f"opencode:\n  models:\n    {endpoint}: other/vendor-9\n")
    for getter in ("gemini_api_binding", "openai_api_binding"):
        monkeypatch.setattr(opencode, getter, lambda *_: pytest.fail("read an account before validating its route"))
    run = _gemini_spec(spec) if endpoint == "gemini-a" else _openai_spec(spec, "b")
    assert "model_refused" in opencode.endpoint_refusal(endpoint, spec=run)


def test_two_funded_preflights_cannot_both_reserve_the_last_review(spec, openai_bound, monkeypatch):
    """Both starts passed the early check before either published its creation hold."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from threading import Barrier

    from lu_machinery.dispatcher import host_admission

    decision = SimpleNamespace(admitted=True, thresholds=None, meter_telemetry=None, meter_effective_cap=None,
                               to_record=lambda **_: {})
    monkeypatch.setattr(host_admission, "evaluate", lambda *_, **kw: decision)
    _bind_openai(openai_bound, budget_usd=13)
    first, second = (_openai_spec(spec, task_id=name) for name in ("first", "second"))
    for reader in (first, second):
        assert opencode.endpoint_refusal("openai-b", spec=reader) is None

    def reserve(reader):
        return host_admission.reserve(reader.task_id, reader.mode, decision, agent=reader.agent,
                                      disk_guard=lambda: False, spec=reader)

    start = Barrier(2, timeout=10)
    decided = Barrier(2, timeout=10)

    def try_start(reader):
        with ExitStack() as live:
            start.wait()
            try:
                live.enter_context(reserve(reader))
            except ValueError as exc:
                result = str(exc).split(":")[0]
            else:
                result = "admitted"
            decided.wait()  # keep every admitted hold live until both decisions have been made
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(try_start, (first, second))) == ["admitted", "opencode_endpoint_below_floor"]
    with reserve(second):  # the winning hold was abandoned before launch
        assert opencode.build(second, {}).argv


def test_sol_review_format_retry_cannot_replace_the_original_usage():
    """A second billed invocation would replace the review's first token report."""
    record = dict(schema_version=2, require_review_verdict=True, review_profile="code", agent="opencode",
                  provider="openai-b")
    assert worker._format_correction(record, "VERDICT: CHANGES_REQUESTED", 0) is None
