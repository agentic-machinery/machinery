"""The provider environment carries the sense-proof directory and nothing else that is ambient."""



import contextlib
import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from lu_machinery import host_context
from lu_machinery.common.git_credentials import SELECTOR_ENV
from lu_machinery.dispatcher import agy_sandbox, environment, git, scope, site_deps, store, worker, write_boundary
from lu_machinery.dispatcher.providers import opencode
from lu_machinery.dispatcher.types import Invocation, ParsedResult, TaskSpec
from tests.agent_runtime.test_claude_account_worker import accounts as accounts
from tests.dispatcher.conftest import await_file as await_file
from tests.dispatcher.conftest import prior_worktree as prior_worktree
from tests.dispatcher.conftest import run_git as run_git
from tests.dispatcher.test_providers_b import _bind_agy_test_host, _bwrap_usable, _github_meta_path
from tests.dispatcher.test_site_deps_node import _write_fake_toolchain
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import build_host_layout

PROOF_DIR = "LU_SENSE_PROOF_DIR"
SENTINEL = "/fixture/sense-proofs"
LOGIN_NAMES = sorted({name for names in environment._AUTH.values() for name in names} | {"CODEX_ACCESS_TOKEN"})
PROVIDERS = [(agent, None) for agent in environment._AUTH] + [("opencode", "openrouter")]


def test_overflow_epics_cannot_admit_a_second_driver_on_the_anchor_lane(tmp_path, monkeypatch):
    """Each lane has one lease key, even when its first epic is not the smallest."""
    from lu_machinery.dispatcher import cli, ownership
    from lu_machinery.orchestration.issue_stream_audit import load_registry
    from lu_machinery.review.model_catalog import routing_model

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    for name in (ownership.TASK_ID_ENV, "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC"):
        monkeypatch.delenv(name, raising=False)

    def entry(stream):
        args = cli.build_parser().parse_args([
            "dispatch", "--agent", "codex", "--model", routing_model("orchestrator_seats", "codex"),
            "--mode", "orchestrator", "--stream", stream,
            "--initiator", "claude-cto", "--task-id", "turn-anchor", "--dry-run",
        ])
        return cli._orchestrator_entry(args, "codex", requested=True)

    registry = load_registry()
    for epics in registry.values():
        anchor = f"epic:{epics[0]}"
        for number in epics[1:]:
            with pytest.raises(ValueError, match=rf"^orchestrator_stream_not_anchor: .*{anchor}$"):
                entry(f"epic:{number}")
    for key in ("atlas-practice", "infra-harness", "seminars-bio"):
        anchor = f"epic:{registry[key][0]}"
        assert entry(anchor) == {"stream": anchor}


def test_already_admitted_overflow_turn_keeps_its_identity_and_child_linkage(tmp_path, monkeypatch):
    from lu_machinery.dispatcher import cli, ownership
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    stream = f"epic:{load_registry()['infra-harness'][-1]}"
    task = "turn-existing"
    monkeypatch.setenv(ownership.TASK_ID_ENV, task)
    store.record_path(task).write_text(json.dumps(dict(
        task_id=task, run_nonce="existing", status="running", orchestrator={"stream": stream},
    )))
    assert cli._parent_linkage("child")["parent_stream"] == stream
    assert environment.stream_lane(stream) == "infra"  # handoff verification
    spec = TaskSpec(task, "codex", "stub", None, "workspace-write", tmp_path, tmp_path / "p", tmp_path / "r",
                    options={"orchestrator_stream": stream, "orchestrator_run_nonce": "existing"})
    assert environment.child_env(spec)["SESSION_HANDOFF_AGENT"] == "codex-infra"


@pytest.mark.parametrize(("agent", "model", "name", "email_slug"), [
    ("agy", "gemini-4-neon-high", "Gemini", "gemini"),
    ("agy", "claude-opus-5-5-high", "Claude", "claude"),
    ("claude", "claude-opus-5-5", "Claude", "claude"),
    ("codex", "gpt-6.2-sol", "OpenAI", "openai"),
    ("cursor", "claude-opus-5-5", "Claude", "claude"),
    ("cursor", "unresolvable", "LU Unknown", "unknown"),
    ("grok", "grok-4.7", "Grok", "grok"),
    ("opencode", "google-ais/gemma-4-31b-it", "DeepSeek", "deepseek"),
])
def test_dispatched_worker_commit_does_not_lose_family_identity(tmp_path, monkeypatch, agent, model, name, email_slug):
    primary = tmp_path / "primary"
    primary.mkdir()
    run_git(primary, "init", "--template=")
    run_git(primary, "config", "--local", "user.name", "LU Unattributed")
    run_git(primary, "config", "--local", "user.email", "unattributed@local.invalid")
    run_git(primary, "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "Base")
    worktree = primary / ".worktrees" / "dispatch" / agent / "identity"
    run_git(primary, "worktree", "add", "--detach", str(worktree))

    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Parent Worker")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "parent@local.invalid")
    prompt = tmp_path / "prompt"
    prompt.write_text("Fixture task", encoding="utf-8")
    # OpenCode's pinned DeepSeek endpoint can differ from the requested model.
    provider = "deepseek" if agent == "opencode" else None
    spec = TaskSpec("identity", agent, model, "high", "workspace-write", worktree, prompt, tmp_path / "r", provider=provider)
    env = worker._provider_env(spec)
    if agent == "opencode":
        env = opencode.build(spec, env).env
    subprocess.run(
        ["git", "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "Worker commit"],
        env=env, cwd=worktree, capture_output=True, check=True, timeout=30,
    )

    identity = f"{name} <{email_slug}@local.invalid>"
    assert run_git(worktree, "log", "-1", "--format=%an <%ae>%n%cn <%ce>").splitlines() == [identity, identity]


@pytest.mark.parametrize(("agent", "provider"), PROVIDERS)
def test_child_env_carries_sense_proof_dir_and_strips_logins(tmp_path, monkeypatch, agent, provider):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    for name in (*LOGIN_NAMES, "GH_TOKEN"):
        monkeypatch.setenv(name, "fixture-credential")
    spec = TaskSpec("fixture", agent, "stub", None, "read-only", tmp_path, tmp_path / "prompt", tmp_path / "final",
                    provider=provider)

    monkeypatch.setenv(PROOF_DIR, SENTINEL)
    env = environment.child_env(spec)
    assert env[PROOF_DIR] == SENTINEL
    own = set(environment._AUTH[agent]) if provider is None else {"OPENROUTER_API_KEY"}
    assert set(LOGIN_NAMES) & env.keys() <= own
    assert "GH_TOKEN" not in env

    monkeypatch.delenv(PROOF_DIR)
    assert PROOF_DIR not in environment.child_env(spec)

    # Every worker's hooks refuse without the configured shared-state anchor (#100), so it
    # reaches each provider in either mode.
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path / "product"))
    monkeypatch.setenv("LEARN_UKRAINIAN_STATE_ROOT", str(tmp_path))
    for mode in ("read-only", "workspace-write"):
        monkeypatch.setenv(write_boundary.BROKER_ENV, "untrusted-inherited-marker")
        child = worker._provider_env(replace(spec, mode=mode))
        assert child.get(write_boundary.BROKER_ENV) == (
            write_boundary._BROKER_INSIDE if agent == "claude" and mode == "read-only" else None)
        assert child["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"] == str(tmp_path)
        if mode == "workspace-write":
            assert child["LEARN_UKRAINIAN_PYTHON"] == sys.executable
            assert child["LU_PRODUCT_ROOT"] == str(tmp_path / "product")
            assert child["LEARN_UKRAINIAN_STATE_ROOT"] == str(tmp_path)
            assert "GH_TOKEN" not in child
            assert set(LOGIN_NAMES) & child.keys() <= own
            # The launcher must not mark hook configuration as host-only, which would strip it
            # before the contained provider starts. No sandbox or credential store is needed here.
            monkeypatch.setattr(write_boundary, "credential_files", lambda *_: [])
            argv = write_boundary.launcher(spec, Invocation(["/bin/sh"], None, child, None), tmp_path / "task.json")
            for name in ("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", "LEARN_UKRAINIAN_PYTHON", "LU_PRODUCT_ROOT",
                         "LEARN_UKRAINIAN_STATE_ROOT"):
                assert f"{name}={child[name]}" not in argv
            # Workspace-write workers configure Sources outside the shared boundary.
            write_argv = write_boundary.launcher(replace(spec, mode=mode), Invocation(["/bin/sh"], None, child, None),
                                                 tmp_path / "task.json")
            assert "--sources-mcp" not in write_argv[:write_argv.index("--")]
            read_only = argv[:argv.index("--")]
            projected = read_only[read_only.index("--sources-mcp") + 1] if "--sources-mcp" in read_only else None
            assert projected == (agent if agent in ("claude", "codex", "cursor", "opencode") else None)
            # Defect class (#2468): the Monitor read relay reaches a route whose provider may not receive private
            # projects' journal and task rows (API-key, third-party and write routes), or misses Claude and Codex.
            assert ("--monitor-reads" in read_only) == (agent in ("claude", "codex"))
            assert "--monitor-reads" not in write_argv[:write_argv.index("--")]
            # Defect class: the launcher's host GitHub reads inherit a provider's private config root (the Savant
            # route's), so gh reads anonymously and the boundary refuses. They keep the dispatcher's login.
            monkeypatch.delenv("GH_CONFIG_DIR", raising=False)
            monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
            monkeypatch.setenv("HOME", str(tmp_path / "host-home"))
            private = {**child, "XDG_CONFIG_HOME": str(tmp_path / "private")}
            host = write_boundary.launcher(spec, Invocation(["/bin/sh"], None, private, None), tmp_path / "task.json")
            host = host[:host.index("--")]
            assert f"GH_CONFIG_DIR={tmp_path / 'host-home' / '.config' / 'gh'}" in host
            assert "XDG_CONFIG_HOME=" in host

    # A missing anchor stays missing; worker Git metadata must never fill it in.
    monkeypatch.delenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT")
    assert "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT" not in environment.child_env(replace(spec, mode="workspace-write"))


@pytest.mark.parametrize(("agent", "provider"), PROVIDERS)
def test_every_read_only_provider_receives_machinery_interpreter(tmp_path, monkeypatch, agent, provider):
    """Defect class: per-provider env forwarding drift in the no-shims path."""
    monkeypatch.setattr(environment, "npm_shim_dir", lambda: None)
    monkeypatch.setenv("LU_PYTHON", sys.executable)
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    product = str(tmp_path / "product")
    monkeypatch.setenv("LU_PRODUCT_ROOT", product)
    spec = TaskSpec("fixture", agent, "stub", None, "read-only", tmp_path, tmp_path / "p", tmp_path / "f",
                    provider=provider)

    child = worker._provider_env(spec)

    assert child["LU_PYTHON"] == child["LEARN_UKRAINIAN_PYTHON"] == sys.executable
    assert child["LU_PRODUCT_ROOT"] == product


@pytest.mark.parametrize(("agent", "provider"), PROVIDERS)
def test_child_env_forwards_fleet_repo_selector_when_set_and_omits_when_absent(tmp_path, monkeypatch, agent, provider):
    """Defect class: dropped LU_FLEET_REPO_SELECTOR_FILE breaks active-slug resolution in dispatched workers."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    selector = "/fixture/fleet-repo-selector/selector.yaml"
    spec = TaskSpec("fixture", agent, "stub", None, "workspace-write", tmp_path, tmp_path / "prompt", tmp_path / "final",
                    provider=provider)

    monkeypatch.setenv(SELECTOR_ENV, selector)
    for mode in ("workspace-write", "read-only"):
        mode_spec = replace(spec, mode=mode)
        assert environment.child_env(mode_spec)[SELECTOR_ENV] == selector
        assert environment.probe_env(mode_spec)[SELECTOR_ENV] == selector
        assert worker._provider_env(mode_spec)[SELECTOR_ENV] == selector

    monkeypatch.delenv(SELECTOR_ENV, raising=False)
    for mode in ("workspace-write", "read-only"):
        assert SELECTOR_ENV not in environment.child_env(replace(spec, mode=mode))


@pytest.mark.usefixtures('configured_roots')
def test_supervise_restores_signal_handlers_after_cleanup(sandbox, monkeypatch):
    """Defect class: leaked signal disposition after in-process supervision."""
    from tests.dispatcher import stub_provider

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker.providers, "load", lambda _agent: stub_provider)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    spec = TaskSpec("signal-cleanup", "codex", "echo", None, "read-only", sandbox.repo,
                    sandbox.repo / "signal-cleanup.prompt", sandbox.tasks / "signal-cleanup.result")
    spec.prompt_file.write_bytes(b"literal final response")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "signal-cleanup.prompt")
    path = store.create(record, b"literal final response")
    (sandbox.tasks / "logs").mkdir()
    original_term, original_int = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)

    def previous_term(_signum, _frame):
        pass

    try:
        signal.signal(signal.SIGTERM, previous_term)
        worker.supervise(path, {}, 10)
        assert json.loads(path.read_text())["status"] == "done"
        assert signal.getsignal(signal.SIGTERM) is previous_term
        assert signal.getsignal(signal.SIGINT) is original_int
    finally:
        signal.signal(signal.SIGTERM, original_term)
        signal.signal(signal.SIGINT, original_int)


@pytest.mark.usefixtures('configured_roots')
def test_cancel_during_a_callee_that_absorbs_exceptions_still_cancels_before_launch(sandbox, monkeypatch):
    """#11994: the handler raised at an arbitrary bytecode, so a callee's broad handler absorbed the cancel."""
    from tests.dispatcher import stub_provider

    def absorbing_check(*_args, **_kwargs):
        with contextlib.suppress(Exception):  # a callee's broad handler
            signal.raise_signal(signal.SIGTERM)  # the handler runs before this call returns

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker.providers, "load", lambda _agent: stub_provider)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", absorbing_check)
    spec = TaskSpec("absorbed-cancel", "codex", "echo", None, "read-only", sandbox.repo,
                    sandbox.repo / "absorbed-cancel.prompt", sandbox.tasks / "absorbed-cancel.result")
    spec.prompt_file.write_bytes(b"literal final response")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "absorbed-cancel.prompt")
    path = store.create(record, b"literal final response")
    (sandbox.tasks / "logs").mkdir()
    original_term, original_int = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        worker.supervise(path, {}, 10)
    finally:
        signal.signal(signal.SIGTERM, original_term)
        signal.signal(signal.SIGINT, original_int)
    result = json.loads(path.read_text())
    assert (result["status"], result["error"], result["provider_pgid"]) == ("cancelled", "cancelled by client", None)
    assert not (sandbox.tasks / "absorbed-cancel.started").exists()


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("receipt", [None, "refused", "ran"])
def test_read_only_agy_run_needs_a_verified_boundary_receipt(sandbox, monkeypatch, receipt):
    """C-3027: the receipt, never the provider's output, decides a read-only AGY run and its Sources count."""
    from tests.dispatcher import stub_provider

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker.providers, "load", lambda _agent: stub_provider)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)

    def parse_agy_echo(stdout, *_args, **_kwargs):
        # AGY echoes the rules before the catalog. Reply only to the original request.
        header, request = stdout.split("\n</dispatch-context>\n\n", 1)
        assert "Dispatch change-report-v1." in header
        return ParsedResult(request.strip() + '\nchanges: "none"', None, None)

    monkeypatch.setattr(stub_provider, "parse", parse_agy_echo)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    discarded = []
    monkeypatch.setattr(agy_sandbox, "discard", discarded.append)
    spec = TaskSpec("agy-ro", "agy", "echo", None, "read-only", sandbox.repo,
                    sandbox.repo / "agy-ro.prompt", sandbox.tasks / "agy-ro.result")
    spec.prompt_file.write_bytes(b"VERDICT: APPROVE")
    head = run_git(sandbox.repo, "rev-parse", "HEAD")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main", head,
                              {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "agy-ro.prompt")
    path = store.create(record, b"VERDICT: APPROVE")
    (sandbox.tasks / "logs").mkdir()
    if receipt is not None:
        state = {"head": head, "clean": True}
        agy_sandbox.receipt_file(spec.final_file).write_text(json.dumps({
            "schema": agy_sandbox.SCHEMA, "task_id": "agy-ro", "status": receipt, "reason": "the sandbox canary failed",
            "canary": {"passed": receipt == "ran"}, "input": {"start": state, "end": state},
            "sources": {"completed": 4},
        }))
    worker.supervise(path, {}, 10)
    result = json.loads(path.read_text())
    assert discarded == ["agy-ro"]
    if receipt == "ran":
        assert (result["status"], result["sources_mcp_call_count"]) == ("done", 4)
        assert result["change_audit"]["reported"] == {"files": [], "outside": []}
        assert result["read_only_boundary"]["canary"] == {"passed": True}
    else:
        assert result["status"] == "failed" and "sources_mcp_call_count" not in result
        assert result["error"].startswith("agy_read_only_boundary: ")
    assert result.get("never_started_reason") is None  # The provider ran, even when its boundary receipt was invalid.


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("agent", ["codex", "agy"])
@pytest.mark.parametrize("boundary_status", ["refused", "interrupted", None])
def test_boundary_exit_125_needs_a_pre_launch_receipt(tmp_path, monkeypatch, agent, boundary_status):
    """Exit 125 can mean a boundary refusal, a failed running boundary or the provider's own exit."""
    from types import SimpleNamespace

    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker, "create_dispatch_lease", lambda *_a: None)
    monkeypatch.setattr(worker, "_discard_read_only_scratch", lambda *_a: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a: {})
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    marker = tasks / "provider-ran"
    argv = [sys.executable, "-c", "raise SystemExit(125)"]
    if boundary_status != "refused":
        argv = [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch(); sys.exit(125)",
                str(marker)]
    provider = SimpleNamespace(parse=lambda *_a: ParsedResult(None, None, "fixture exit 125"))
    monkeypatch.setattr(worker.providers, "load", lambda _agent: provider)
    monkeypatch.setattr(worker.runtime_context, "build", lambda _s, env: Invocation(argv, None, env, None))
    monkeypatch.setattr(write_boundary, "launcher", lambda _spec, invocation, _task: invocation.argv)
    spec = TaskSpec("boundary-ro", agent, "echo", None, "read-only", tmp_path,
                    tmp_path / "prompt", tasks / "boundary-ro.result")
    spec.prompt_file.write_text("Fixture prompt")
    record = store.new_record(spec, {"key": "public", "github": "fixture/repo"}, "main", "1" * 40,
                              {"research_owned_path": []})
    record["prompt_file"] = str(tasks / "boundary-ro.prompt")
    path = store.create(record, b"Fixture prompt")
    (tasks / "logs").mkdir()
    if boundary_status:
        boundary = write_boundary if agent == "codex" else agy_sandbox
        receipt_base = path if agent == "codex" else spec.final_file
        boundary.receipt_file(receipt_base).write_text(json.dumps({
            "schema": boundary.SCHEMA, "task_id": spec.task_id, "status": boundary_status, "mode": "read-only",
            "reason": "fixture boundary", "canary": {"passed": False},
        }))

    worker.supervise(path, {}, 10)

    result = store.read(spec.task_id)
    assert (result["status"], result["returncode"], result["usage"]) == ("failed", 125, None)
    assert result.get("never_started_reason") == ("boundary_refusal" if boundary_status == "refused" else None)
    assert marker.exists() == (boundary_status != "refused")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("flags,restored", [
    ([], set()), (["--full-checkout"], {"curriculum", "site/src/data"}),
    (["--sparse-include", "/curriculum/"], {"curriculum"}),
    (["--sparse-include", "curriculum", "--sparse-include", "site/src/data"], {"curriculum", "site/src/data"}),
    (["--owned-path", "data/projects/fixture.txt"], {"data/projects"}),
    (["--research-owned-path", "./data//projects/./**/*.json"], {"data/projects"}),
    (["--owned-path", "tests/projects/open_model_data/test_mine.py"], {"data/projects"}),
    (["--research-owned-path", "scripts/projects/open_model_data/**"], {"data/projects"}),
    (["--owned-path", "site"], {"site/src/content", "site/src/data"}),
    (["--owned-path", "curriculum/**", "--sparse-include", "data/projects"],
     {"curriculum", "data/projects", "registry/lexicon/source-inventory", "site/src/content"}),
    (["--owned-path", "data/projects-other", "--research-owned-path", "scripts/projects/open_model_database"], set()),
])
def test_sparse_dispatch_never_turns_on_sparse_checkout_in_primary_or_sibling_worktrees(sandbox, flags, restored):
    """Owned paths must restore required trees without changing another checkout's sparse settings."""
    excluded = {
        "curriculum", "wiki", "data/projects", "data/lexicon", "data/datasets", "data/processed",
        "registry/projects", "registry/lexicon/source-inventory",
        "registry/lexicon/source-inventory-review-decisions", "site/src/content", "site/src/data",
    }
    for directory in excluded | {"site/src/components", "registry/lexicon/kept"}:
        path = sandbox.repo / directory / "fixture.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tracked fixture")
    (sandbox.repo / "data/kept.txt").write_text("parent file")
    run_git(sandbox.repo, "add", "-f", *[f"{directory}/fixture.txt" for directory in excluded | {"site/src/components", "registry/lexicon/kept"}], "data/kept.txt")
    run_git(sandbox.repo, "commit", "-m", "heavy fixture trees")
    run_git(sandbox.repo, "push", "origin", "main")
    sibling = sandbox.repo.parent / "sibling"
    run_git(sandbox.repo, "worktree", "add", "-b", "sibling", str(sibling))
    untracked = sandbox.repo / "curriculum/untracked.txt"
    untracked.write_text("uncommitted primary file")
    mode = ["--mode", "workspace-write"] if "--owned-path" in flags else []
    task = sandbox.dispatch("blocked", *mode, *flags)
    worktree = Path(json.loads((sandbox.tasks / f"{task[0]}.json").read_text())["cwd"])
    await_file(sandbox.tasks / f"{task[0]}.started")
    for directory in excluded:
        assert (worktree / directory / "fixture.txt").exists() == ("--full-checkout" in flags or directory in restored)
    assert (worktree / "site/src/components/fixture.txt").exists()
    assert (worktree / "registry/lexicon/kept/fixture.txt").exists()
    assert (worktree / "data/kept.txt").exists()
    assert run_git(worktree, "status", "--porcelain") == ""
    assert untracked.read_text() == "uncommitted primary file"
    for checkout in (sandbox.repo, sibling):
        assert (checkout / "curriculum/fixture.txt").read_text() == "tracked fixture"
        config = run_git(checkout, "config", "--show-origin", "--list")
        assert "core.sparsecheckout=true" not in config.lower()
    assert run_git(sandbox.repo, "config", "--local", "--get", "extensions.worktreeConfig") == "true"
    if "--full-checkout" not in flags:
        origin = run_git(worktree, "config", "--show-origin", "--get", "core.sparseCheckout")
        assert origin.endswith("/config.worktree\ttrue")
    (sandbox.tasks / f"{task[0]}.release").touch()
    # A write task that commits nothing settles as undelivered; the sparse checkout is what this test covers.
    assert sandbox.settle(task, expected=1 if mode else 0)["worktree_disposition"] == "removed"


@pytest.mark.usefixtures('configured_roots')
def test_dispatch_without_a_curriculum_path_keeps_curriculum_inputs_excluded(sandbox):
    """A dispatch that owns no curriculum path does not gain the curriculum input trees."""
    owned = sandbox.repo / "docs/owned.md"
    owned.parent.mkdir(exist_ok=True)
    owned.write_text("owned")
    for directory in ("registry/lexicon/source-inventory", "site/src/content"):
        path = sandbox.repo / directory / "fixture.txt"
        path.parent.mkdir(parents=True)
        path.write_text("tracked fixture")
    run_git(sandbox.repo, "add", "-f", "docs/owned.md", "registry/lexicon/source-inventory/fixture.txt", "site/src/content/fixture.txt")
    run_git(sandbox.repo, "commit", "-m", "non-curriculum owned path")
    run_git(sandbox.repo, "push", "origin", "main")
    task = sandbox.dispatch("blocked", "--mode", "workspace-write", "--owned-path", "docs/owned.md")
    worktree = Path(json.loads((sandbox.tasks / f"{task[0]}.json").read_text())["cwd"])
    await_file(sandbox.tasks / f"{task[0]}.started")
    assert (worktree / "docs/owned.md").read_text() == "owned"
    assert not (worktree / "registry/lexicon/source-inventory/fixture.txt").exists()
    assert not (worktree / "site/src/content/fixture.txt").exists()
    (sandbox.tasks / f"{task[0]}.release").touch()
    assert sandbox.settle(task, expected=1)["worktree_disposition"] == "removed"


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("owned,gains", [
    ("scripts/lexicon", True), ("scripts/lexicon/x.py", True), ("scripts/**", True),
    ("scripts/dispatcher/cli.py", False),
])
def test_owning_a_lexicon_path_also_owns_the_fingerprint_its_gate_regenerates(sandbox, owned, gains):
    """The fingerprint is added once, so the record, the sparse checkout and the advisory binding agree (#12169)."""
    fingerprint = "site/src/data/lexicon-manifest.fingerprint.json"
    for relative in ("scripts/lexicon/x.py", fingerprint):
        (sandbox.repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (sandbox.repo / relative).write_text("tracked fixture")
    run_git(sandbox.repo, "add", "-f", "scripts/lexicon/x.py", fingerprint)
    run_git(sandbox.repo, "commit", "-m", "lexicon fixture")
    run_git(sandbox.repo, "push", "origin", "main")

    def binding(*paths):
        flags = [flag for path in paths for flag in ("--owned-path", path)]
        return sandbox.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "workspace-write",
                           "--task-id", "binding", "--prompt", "literal final response",
                           "--print-advisory-binding", *flags).stdout

    assert (binding(owned) == binding(owned, fingerprint)) is gains
    result = sandbox.cli("dispatch", "--agent", "sol", "--model", "blocked", "--prompt", "literal final response",
                         "--mode", "workspace-write", "--owned-path", owned)
    task = tuple(result.stdout.splitlines())
    assert (fingerprint in result.stderr) is gains
    record = json.loads((sandbox.tasks / f"{task[0]}.json").read_text())
    assert record["owned_paths"] == ([owned, fingerprint] if gains else [owned])
    await_file(sandbox.tasks / f"{task[0]}.started")
    assert (Path(record["cwd"]) / fingerprint).exists() is gains
    (sandbox.tasks / f"{task[0]}.release").touch()
    assert sandbox.settle(task, expected=1)["worktree_disposition"] == "removed"


def test_owning_a_site_component_also_owns_the_lesson_schema_its_gate_regenerates():
    """A component owner is not blocked by the unowned schema the lesson-schema-drift hook rewrites (#12169)."""
    owned = ["site/src/components/LexiconPractice.tsx"]
    assert scope.with_generated_outputs(owned, "public") == ([*owned, "docs/lesson-schema.yaml"], ["docs/lesson-schema.yaml"])


@pytest.mark.parametrize(("repo_key", "added"), [
    ("public", ["docs/lesson-schema.yaml"]),
    ("machinery", []),
    ("unknown", []),
])
def test_generated_output_ownership_depends_on_repository_gate(repo_key, added):
    """Defect class: generated output granted in a repository without its gate."""
    owned = ["site/src/components/LexiconPractice.tsx"]
    assert scope.with_generated_outputs(owned, repo_key) == (owned + added, added)


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("redirected", [False, True])
def test_sparse_dispatch_never_turns_on_sparse_checkout_in_primary_with_git_redirects(sandbox, monkeypatch, redirected):
    tracked = sandbox.repo / "curriculum/tracked.txt"
    tracked.parent.mkdir(exist_ok=True)
    tracked.write_text("tracked primary file")
    run_git(sandbox.repo, "add", "-f", "curriculum")
    run_git(sandbox.repo, "commit", "-m", "excluded tree")
    untracked = tracked.with_name("untracked.txt")
    untracked.write_text("untracked primary file")
    sha = run_git(sandbox.repo, "rev-parse", "HEAD")
    path = sandbox.repo / ".worktrees/dispatch/sol/redirects"
    if redirected:
        for key, value in {
            "GIT_DIR": sandbox.repo / ".git", "GIT_WORK_TREE": sandbox.repo,
            "GIT_COMMON_DIR": sandbox.repo / ".git", "GIT_INDEX_FILE": sandbox.repo / ".git/index",
        }.items():
            monkeypatch.setenv(key, str(value))
    with monkeypatch.context() as injected:
        injected.setenv("GIT_CONFIG_PARAMETERS", "'core.sparseCheckout=false'")
        injected.setenv("GIT_CONFIG_COUNT", "2")
        injected.setenv("GIT_CONFIG_KEY_0", "core.worktree")
        injected.setenv("GIT_CONFIG_VALUE_0", str(sandbox.repo))
        injected.setenv("GIT_CONFIG_KEY_1", "core.hooksPath")
        injected.setenv("GIT_CONFIG_VALUE_1", str(sandbox.repo / "missing-hooks"))
        git.create_worktree(sandbox.repo, path, "sol/redirects", sha)
    if redirected:
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            monkeypatch.delenv(key)
    assert tracked.read_text() == "tracked primary file"
    assert untracked.read_text() == "untracked primary file"
    assert not (path / "curriculum").exists()
    primary = subprocess.run(
        ["git", "-C", str(sandbox.repo), "config", "--show-origin", "--get", "core.sparseCheckout"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert (primary.returncode, primary.stdout) == (1, "")
    assert run_git(path, "config", "--show-origin", "--get", "core.sparseCheckout").endswith("/config.worktree\ttrue")
    assert run_git(sandbox.repo, "diff", "--cached") == ""


@pytest.mark.usefixtures('configured_roots')
def test_sandbox_dispatch_never_starts_a_host_systemd_scope(sandbox):
    """Defect class: test sandbox escape. The dispatcher subprocess probed the host user manager and ran
    the stub worker in a real ``lu-worker-*`` scope, outside the in-process probe stub."""
    record = sandbox.settle(sandbox.dispatch())
    assert record["status"] == "done"
    assert record["launch_mode"] == "popen-fallback" and "launch_unit" not in record
    assert record["launch_fallback_reason"] == "forced: LU_DISPATCH_ISOLATION=fallback"


def _make_pinned_worktree(
    root: Path,
    *,
    nvmrc: str | None = None,
    root_engines: dict[str, str] | None = None,
    site_engines: dict[str, str] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if nvmrc is not None:
        (root / ".nvmrc").write_text(nvmrc, encoding="utf-8")
    if root_engines is not None:
        (root / "package.json").write_text(
            json.dumps({"name": "root-fixture", "version": "1.0.0", "engines": root_engines}),
            encoding="utf-8",
        )
    if site_engines is not None:
        site = root / "site"
        site.mkdir(parents=True, exist_ok=True)
        (site / "package.json").write_text(
            json.dumps({"name": "site-fixture", "version": "1.0.0", "engines": site_engines}),
            encoding="utf-8",
        )
    return root


def test_child_env_pins_worktree_node_and_npm_after_shims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: worker shell inherits host Node 22 instead of worktree-pinned Node 24/npm 11 or bypasses npm shims."""
    toolchains = tmp_path / "toolchains"
    toolchains.mkdir()
    bin_22 = _write_fake_toolchain(
        toolchains / "22", node_version="v22.23.4", npm_version="10.9.9", symlink_layout=True
    )
    bin_24 = _write_fake_toolchain(
        toolchains / "24", node_version="v24.22.3", npm_version="11.19.1", symlink_layout=True, npm_uses_env_node=True
    )
    ambient_path = os.pathsep.join([str(bin_22), "/usr/bin", "/bin"])
    monkeypatch.setenv("PATH", ambient_path)
    monkeypatch.delenv("AGENT_ORIGINAL_PATH", raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    toolchain_setting = str(toolchains / "{major}" / "bin")
    monkeypatch.setenv(site_deps.NODE_TOOLCHAIN_DIRS_ENV, toolchain_setting)

    product_wt = _make_pinned_worktree(
        tmp_path / "product-wt",
        nvmrc="24.22.3\n",
        root_engines={"node": "24.22.3", "npm": "11.19.1"},
        site_engines={"node": "24.22.3", "npm": "11.19.1"},
    )
    machinery_wt = _make_pinned_worktree(
        tmp_path / "machinery-wt",
        nvmrc="22\n",
        root_engines={"node": "22.x"},
    )

    product_spec = TaskSpec(
        "prod-node", "agy", "stub", None, "workspace-write", product_wt, tmp_path / "p", tmp_path / "f"
    )
    machinery_spec = TaskSpec(
        "mach-node", "agy", "stub", None, "workspace-write", machinery_wt, tmp_path / "p", tmp_path / "f"
    )

    prod_env = environment.child_env(product_spec)
    mach_env = environment.child_env(machinery_spec)

    shims = environment.npm_shim_dir()
    assert shims is not None
    assert prod_env[site_deps.NODE_TOOLCHAIN_DIRS_ENV] == toolchain_setting
    assert prod_env["PATH"].split(os.pathsep)[:2] == [str(shims), str(bin_24.resolve())]
    assert prod_env["AGENT_ORIGINAL_PATH"].split(os.pathsep)[0] == str(bin_24.resolve())
    assert mach_env["PATH"].split(os.pathsep)[:2] == [str(shims), str(bin_22.resolve())]
    assert mach_env["AGENT_ORIGINAL_PATH"].split(os.pathsep)[0] == str(bin_22.resolve())

    # Real resolution through PATH: node resolves directly to pinned binary; npm goes through shim to pinned npm.
    for worktree, env, exp_node, exp_npm in (
        (product_wt, prod_env, "v24.22.3", "11.19.1"),
        (machinery_wt, mach_env, "v22.23.4", "10.9.9"),
    ):
        node_out = subprocess.run(
            ["node", "--version"], cwd=worktree, env=env, capture_output=True, text=True, timeout=10, check=True
        )
        npm_out = subprocess.run(
            ["npm", "--version"], cwd=worktree, env=env, capture_output=True, text=True, timeout=10, check=True
        )
        which_npm = subprocess.run(
            ["/bin/sh", "-c", "command -v npm"], cwd=worktree, env=env, capture_output=True, text=True, timeout=10, check=True
        )
        assert node_out.stdout.strip() == exp_node
        assert npm_out.stdout.strip() == exp_npm
        assert Path(which_npm.stdout.strip()).resolve().parent == shims

    # Guard semantics stay intact: a shared node_modules symlink still refuses destructive npm install.
    shared_target = tmp_path / "shared-node-modules"
    shared_target.mkdir()
    (product_wt / "node_modules").symlink_to(shared_target)
    refused = subprocess.run(
        ["npm", "install"], cwd=product_wt, env=prod_env, capture_output=True, text=True, timeout=10, check=False
    )
    assert refused.returncode == 1 and "shim refused" in refused.stderr

    # Nested/repeated dispatch: idempotent on same worktree, and switches cleanly from 24 back to 22.
    monkeypatch.setenv("PATH", prod_env["PATH"])
    monkeypatch.setenv("AGENT_ORIGINAL_PATH", prod_env["AGENT_ORIGINAL_PATH"])
    repeated_prod = environment.child_env(product_spec)
    assert repeated_prod["PATH"].split(os.pathsep).count(str(bin_24.resolve())) == 1
    switched_mach = environment.child_env(machinery_spec)
    assert switched_mach["PATH"].split(os.pathsep)[:2] == [str(shims), str(bin_22.resolve())]
    assert switched_mach["AGENT_ORIGINAL_PATH"].split(os.pathsep)[0] == str(bin_22.resolve())


def test_child_env_refuses_unavailable_or_invalid_worktree_node_pin_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Defect class: silent fallback to wrong Node version when pinned toolchain is absent or pin files are hostile."""
    toolchains = tmp_path / "toolchains"
    toolchains.mkdir()
    bin_22 = _write_fake_toolchain(toolchains / "22", node_version="v22.23.4", npm_version="10.9.9")
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_22), "/usr/bin", "/bin"]))
    monkeypatch.delenv("AGENT_ORIGINAL_PATH", raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setenv(site_deps.NODE_TOOLCHAIN_DIRS_ENV, str(toolchains / "{major}" / "bin"))

    # Missing Node 24 toolchain -> node_toolchain_unavailable.
    missing_wt = _make_pinned_worktree(
        tmp_path / "missing-24", nvmrc="24.22.3\n", site_engines={"node": "24.22.3", "npm": "11.19.1"}
    )
    missing_spec = TaskSpec("miss", "codex", "stub", None, "workspace-write", missing_wt, tmp_path / "p", tmp_path / "f")
    with pytest.raises(site_deps.NodeToolchainError) as raised:
        environment.child_env(missing_spec)
    assert raised.value.code == "node_toolchain_unavailable"
    assert "24.22.3" in str(raised.value) and "11.19.1" in str(raised.value)

    # Conflicting root package.json vs site/package.json npm pins -> node_pin_conflict.
    conflict_wt = _make_pinned_worktree(
        tmp_path / "conflict-npm",
        nvmrc="22\n",
        root_engines={"node": "22.x", "npm": "10.9.9"},
        site_engines={"node": "22.x", "npm": "11.19.1"},
    )
    with pytest.raises(site_deps.NodeToolchainError) as conflict:
        environment.child_env(replace(missing_spec, worktree=conflict_wt))
    assert conflict.value.code == "node_pin_conflict"

    # Symlinked package.json or site directory -> node_pin_invalid.
    outside_pkg = tmp_path / "outside-package.json"
    outside_pkg.write_text(json.dumps({"engines": {"node": "22.x"}}), encoding="utf-8")
    symlink_pkg_wt = tmp_path / "symlink-pkg"
    symlink_pkg_wt.mkdir()
    (symlink_pkg_wt / "package.json").symlink_to(outside_pkg)
    with pytest.raises(site_deps.NodeToolchainError) as sym_pkg:
        environment.child_env(replace(missing_spec, worktree=symlink_pkg_wt))
    assert sym_pkg.value.code == "node_pin_invalid"

    symlink_site_wt = tmp_path / "symlink-site"
    symlink_site_wt.mkdir()
    (symlink_site_wt / "site").symlink_to(tmp_path)
    with pytest.raises(site_deps.NodeToolchainError) as sym_site:
        environment.child_env(replace(missing_spec, worktree=symlink_site_wt))
    assert sym_site.value.code == "node_pin_invalid"

    # Invalid LU_NODE_TOOLCHAIN_DIRS -> node_toolchain_config_invalid.
    monkeypatch.setenv(site_deps.NODE_TOOLCHAIN_DIRS_ENV, "relative/{major}/bin")
    with pytest.raises(site_deps.NodeToolchainError) as bad_cfg:
        environment.child_env(missing_spec)
    assert bad_cfg.value.code == "node_toolchain_config_invalid"


def test_child_env_handles_absent_worktree_and_no_shims_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: pre-creation cli child_env failing before worktree exists, or missing shims dropping pinned PATH."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.delenv(site_deps.NODE_TOOLCHAIN_DIRS_ENV, raising=False)

    absent_spec = TaskSpec(
        "not-yet-created", "codex", "stub", None, "workspace-write", tmp_path / "does-not-exist", tmp_path / "p", tmp_path / "f"
    )
    absent_env = environment.child_env(absent_spec)
    assert site_deps.NODE_TOOLCHAIN_DIRS_ENV not in absent_env

    # When shims are unavailable and no shared node_modules symlink exists, pinned toolchain still leads PATH.
    toolchains = tmp_path / "toolchains"
    toolchains.mkdir()
    bin_24 = _write_fake_toolchain(toolchains / "24", node_version="v24.22.3", npm_version="11.19.1")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv(site_deps.NODE_TOOLCHAIN_DIRS_ENV, str(toolchains / "{major}" / "bin"))
    monkeypatch.setattr(environment, "npm_shim_dir", lambda: None)
    pinned_wt = _make_pinned_worktree(tmp_path / "pinned-no-shims", nvmrc="24.22.3\n")
    no_shim_env = environment.child_env(replace(absent_spec, worktree=pinned_wt))
    assert no_shim_env["PATH"].split(os.pathsep)[0] == str(bin_24.resolve())


def test_agy_sandbox_node_toolchain_reads_admits_bin_and_modules_and_refuses_unsafe_roots(tmp_path: Path):
    """Defect class: AGY sandbox exposing forbidden roots/credentials/primary checkout or omitting npm's lib/node_modules."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    primary = tmp_path / "primary"
    (primary / "bin").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    (worktree / "bin").mkdir(parents=True)

    toolchains = tmp_path / "toolchains"
    toolchains.mkdir()
    bin_24 = _write_fake_toolchain(
        toolchains / "24", node_version="v24.22.3", npm_version="11.19.1", symlink_layout=True
    )
    resolved_bin = bin_24.resolve()
    reads = agy_sandbox._node_toolchain_reads(resolved_bin, home=home, reject_root=primary, worktree=worktree)
    assert reads == [resolved_bin, resolved_bin.parent / "lib" / "node_modules"]

    for forbidden in (Path("/"), home, home / ".ssh", primary / "bin", worktree / "bin"):
        with pytest.raises(agy_sandbox.Refused, match="node_toolchain_sandbox_refused"):
            agy_sandbox._node_toolchain_reads(forbidden, home=home, reject_root=primary, worktree=worktree)


@pytest.mark.skipif(not _bwrap_usable(), reason="needs a usable unprivileged bubblewrap")
def test_agy_sandbox_exposes_pinned_node_toolchain_read_only_and_refuses_missing_pin(
    tmp_path: Path, monkeypatch, configured_roots,
):
    """Defect class: read-only AGY bubblewrap sandbox hiding /opt/lu-node or failing to put pinned Node on PATH."""
    _bind_agy_test_host(monkeypatch, build_host_layout(tmp_path / "host"), configured_roots.product)
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / ".nvmrc").write_text("24.22.3\n", encoding="utf-8")
    (repo / "site").mkdir()
    (repo / "site" / "package.json").write_text(
        json.dumps({"name": "site-fixture", "engines": {"node": "24.22.3", "npm": "11.19.1"}}),
        encoding="utf-8",
    )
    run_git(repo, "add", ".nvmrc", "site/package.json")
    run_git(repo, "-c", "user.email=s@example.invalid", "-c", "user.name=S", "commit", "-q", "-m", "pin node 24")
    worktree = tmp_path / "worktree"
    run_git(repo, "worktree", "add", "-q", "--detach", str(worktree), "main")

    toolchains = tmp_path / "toolchains"
    toolchains.mkdir()
    _write_fake_toolchain(
        toolchains / "24", node_version="v24.22.3", npm_version="11.19.1", symlink_layout=True, npm_uses_env_node=True
    )
    app = tmp_path / "agy-home"
    app.mkdir()
    (app / "antigravity-oauth-token").write_text("token", encoding="utf-8")

    def _run_sandbox(task_id: str, toolchain_env: str) -> tuple[subprocess.CompletedProcess[str], dict]:
        receipt_path = tmp_path / f"{task_id}.sandbox.json"
        argv = [
            sys.executable, "-I", "-c", agy_sandbox._BOOTSTRAP,
            str(agy_sandbox.machinery_path("dispatcher/agy_sandbox.py").parents[2]),
            "--task-id", task_id, "--worktree", str(worktree),
            "--scratch", str(tmp_path / f"scratch-{task_id}"),
            "--receipt", str(receipt_path),
            "--", "/bin/sh", "-c", 'printf "%s|%s\\n" "$(node --version)" "$(npm --version)"',
        ]
        env = {
            **os.environ,
            "AGY_APP_DATA_DIR": str(app),
            "PATH": _github_meta_path(tmp_path),
            site_deps.NODE_TOOLCHAIN_DIRS_ENV: toolchain_env,
        }
        proc = subprocess.run(argv, env=env, cwd=worktree, capture_output=True, text=True, timeout=120, check=False)
        return proc, json.loads(receipt_path.read_text(encoding="utf-8"))

    ok_proc, ok_receipt = _run_sandbox("agy-node-ok", str(toolchains / "{major}" / "bin"))
    assert (ok_proc.returncode, ok_receipt["status"]) == (0, "ran"), (ok_receipt.get("reason"), ok_proc.stderr)
    assert ok_receipt["canary"]["passed"] is True
    assert ok_proc.stdout.strip() == "v24.22.3|11.19.1"

    missing_proc, missing_receipt = _run_sandbox("agy-node-missing", str(tmp_path / "absent" / "{major}" / "bin"))
    assert missing_proc.returncode == agy_sandbox.REFUSED
    assert missing_receipt["status"] == "refused"
    assert str(missing_receipt.get("reason", "")).startswith("node_toolchain_unavailable:")


def test_child_env_forwards_non_git_state_repos_and_profile_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: child_env dropping an explicit host binding or legacy roots."""
    from lu_machinery.common import repo_root

    state = tmp_path / "state"
    repos = tmp_path / "repos"
    state.mkdir(mode=0o700)
    repos.mkdir()
    host_profile = tmp_path / "profile.v1.json"
    host_profile.write_text("{}", encoding="utf-8")

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_REPOS_ROOT", str(repos))
    monkeypatch.setenv("LU_PROFILE_PATH", str(host_profile))

    spec = TaskSpec("roots", "agy", "stub", None, "workspace-write", tmp_path, tmp_path / "p", tmp_path / "f")
    for mode in ("workspace-write", "read-only"):
        child = environment.child_env(replace(spec, mode=mode))
        assert child["LU_STATE_ROOT"] == str(state)
        assert child["LU_REPOS_ROOT"] == str(repos)
        assert child["LU_PROFILE_PATH"] == str(host_profile)

    # Alias-only LEARN_UKRAINIAN_STATE_ROOT + LEARN_UKRAINIAN_PRIMARY_REPO_ROOT must also
    # reach read-only workers so they converge on the state root instead of the primary.
    primary = tmp_path / "primary"
    for part in ("objects", "refs"):
        (primary / ".git" / part).mkdir(parents=True)
    (primary / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    monkeypatch.delenv("LU_STATE_ROOT")
    monkeypatch.delenv("LU_PRIMARY_REPO_ROOT", raising=False)
    monkeypatch.setenv("LEARN_UKRAINIAN_STATE_ROOT", str(state))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(primary))
    for agent in ("agy", "codex"):
        ro_child = environment.child_env(replace(spec, agent=agent, mode="read-only"))
        assert ro_child["LEARN_UKRAINIAN_STATE_ROOT"] == str(state)
        assert ro_child["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"] == str(primary)
        assert repo_root.state_root(env=ro_child) == state

    # The host launcher needs the source selector before it projects the state view.
    context_path = tmp_path / "host.v1.json"
    context_path.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state)}))
    monkeypatch.setenv("LU_HOST_CONTEXT", str(context_path))
    for name, value in host_context._state_assertions(state).items():
        monkeypatch.setenv(name, str(value))
    for mode in ("workspace-write", "read-only"):
        assert environment.child_env(replace(spec, mode=mode))["LU_HOST_CONTEXT"] == str(context_path)


pytestmark = [pytest.mark.usefixtures('configured_roots')]


@pytest.mark.parametrize("case", ["placed", "ordinary", "unbound host"])
def test_a_task_dispatched_by_a_placed_worker_uses_the_hosts_task_store(tmp_path, monkeypatch, case):
    """Defect class (#3193): the supervisor kept its parent's launch-private task view under its own task ID, so the
    host binding refused every task-store read and the run crashed with ``StateRootError``. On a host without a
    binding (#3215 F10) the dispatcher and its supervisor must still read one store."""
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.dispatcher import ownership

    host_layout = build_host_layout(tmp_path / "host")
    state = Path(host_layout.data["state_root"])
    run = state / "hands/runs" / ("a" * 24)
    view = run / "launches/1/out/.task"
    view.mkdir(parents=True)
    parent = {**host_layout.env, host_context.CONTEXT_ENV: str(host_layout.file), "LU_TASKS_DIR": str(view),
              "LU_PLACED_LAUNCH": f"parent:{run.name}:1", ownership.PLACED_WORKTREE_ENV: str(run / "checkout"),
              ownership.TASK_ID_ENV: "parent"}
    if case == "unbound host":
        monkeypatch.setattr(os, "environ", {
            "PATH": os.environ["PATH"], "HOME": str(tmp_path), "LU_STATE_ROOT": str(state),
            **{name: parent[name] for name in ("LU_TASKS_DIR", "LU_PLACED_LAUNCH", ownership.TASK_ID_ENV)}})
        dispatcher = tasks_dir()
        monkeypatch.setattr(os, "environ", {**worker._supervisor_trace_env({}), ownership.TASK_ID_ENV: "child"})
        assert tasks_dir() == dispatcher
        return
    if case == "ordinary":
        del parent["LU_PLACED_LAUNCH"]
        parent["LU_TASKS_DIR"] = str(state / "batch_state/tasks")
    monkeypatch.setattr(os, "environ", dict(parent))
    child = {**worker._supervisor_trace_env({}), ownership.TASK_ID_ENV: "child"}
    if case == "ordinary":  # it keeps its own settings
        assert child["LU_TASKS_DIR"] == parent["LU_TASKS_DIR"]
    monkeypatch.setattr(os, "environ", child)
    assert tasks_dir() == state / "batch_state/tasks"


def test_child_env_names_only_the_tasks_own_page_and_survives_a_damaged_record(tmp_path, monkeypatch):
    """Defect class: a worker labels its messages with its dispatcher's or another task's page, or a missing label
    stops the launch."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setenv(store.PAGE_ENV, "bio/page-of-the-dispatcher")
    spec = TaskSpec("page-writer", "claude", "stub", None, "workspace-write", tmp_path, tmp_path / "p", tmp_path / "f")

    def launched(record: str) -> str | None:
        (tasks / "page-writer.json").write_text(record, encoding="utf-8")
        return environment.child_env(spec).get(store.PAGE_ENV)

    assert launched(json.dumps({"task_id": "page-writer", "page": "bio/oleksa-dovbush"})) == "bio/oleksa-dovbush"
    assert launched(json.dumps({"task_id": "page-writer"})) is None
    assert launched(json.dumps({"task_id": "another-task", "page": "bio/oleksa-dovbush"})) is None
    assert launched("{damaged") is None


@pytest.mark.usefixtures("configured_roots")
def test_configured_claude_subscription_keeps_its_guard_and_private_login(accounts, tmp_path, monkeypatch):
    from lu_machinery.agent_runtime import attempt_boundary as boundary
    from lu_machinery.agent_runtime.env_sanitize import CLAUDE_LAUNCH_GUARD_EXIT
    from lu_machinery.dispatcher import admission
    from lu_machinery.review.isolation import ReviewIsolationError
    from tests.dispatcher.test_admission_ports import _labelled

    monkeypatch.setattr(boundary, "_verified_claude_auth", {})
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    (tmp_path / "agent_defaults.yaml").write_text("accounts:\n  claude:\n    default: b\n")
    assert boundary.resolve_dispatch_claude_account(None) == ("b", "config-override")
    assert boundary.resolve_claude_account_label(None) == "a"
    assert boundary.linux_claude_auth("b") == {"CLAUDE_CODE_OAUTH_TOKEN": accounts.bound_token}
    spec, invocation = _labelled(accounts, monkeypatch)
    assert invocation.env["CLAUDE_CONFIG_DIR"] == str(accounts.config_dir)
    admitted = worker._admit_invocation(spec, invocation, {})
    view = Path(admitted.env["CLAUDE_CONFIG_DIR"])
    assert view.is_relative_to(accounts.workdir)
    access = json.loads((view / ".credentials.json").read_text())["claudeAiOauth"]
    assert access["accessToken"] == accounts.bound_token and "refreshToken" not in access
    failure = "CLAUDE_ACCOUNT_REFUSED: claude_account_settings_changed"
    for label in ("b", "a", None, "unknown", "kk"):
        assert worker._claude_retry(replace(spec, claude_account=label), None, CLAUDE_LAUNCH_GUARD_EXIT,
                                    "", failure) is (label == "b")
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", "")
    with pytest.raises(ReviewIsolationError, match="claude_account_binding_missing"):
        boundary.linux_claude_auth("b")
    with pytest.raises(ValueError, match="claude_account_binding_missing"):
        admission.claude_launch(spec, invocation)


def test_disabled_claude_labels_cannot_reach_a_bound_login(accounts, tmp_path, monkeypatch):
    from lu_machinery.agent_runtime import attempt_boundary as boundary
    from lu_machinery.review.isolation import ReviewIsolationError

    (tmp_path / "agent_defaults.yaml").write_text(
        "accounts:\n  claude:\n    subscription_labels: [a]\n    api_key_labels: [kk, metered]\n")
    env = {**os.environ, "LU_CONFIG_DIR": str(tmp_path)}
    with pytest.raises(boundary.ClaudeAccountRefused, match="claude_account_unknown"):
        boundary.load_claude_account_binding("b", environ=env)
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    for label in ("b", "szb", "metered"):
        with pytest.raises(ReviewIsolationError, match="claude_account_unknown"):
            boundary.linux_claude_auth(label)
        assert environment.claude_config_dir(label) is None
    with pytest.raises(ReviewIsolationError, match="claude_account_api_key_route_unsupported"):
        boundary.linux_claude_auth("kk")
