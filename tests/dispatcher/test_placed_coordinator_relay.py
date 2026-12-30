"""Placed coordinator turns on a peer export turn identity and complete dispatch, review and handoff relays."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lu_machinery.control_plane import driver_tracker
from lu_machinery.dispatcher import cli, environment, git, ownership, placement, store, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.fleet_comms.cli import EXIT_ERROR, EXIT_OK
from lu_machinery.fleet_comms.cli import main as fleet_main
from lu_machinery.orchestration import fleet_repos, pr_ownership
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.review import closeout_cli
from lu_machinery.review import record_cf_verdict as recorder
from tests.dispatcher.conftest import run_git

COORD_TASK = "turn-b01b-placed-coord"
COORD_NONCE = "a" * 32
CHILD_NONCE = "b" * 32
REPO_KEY = "machinery"
REPO_SLUG = "agentic-machinery/machinery"
PR_HEAD = "c" * 40
PR_BRANCH = "codex/worker-change"


def _registered_stream() -> tuple[str, str]:
    stream = f"epic:{load_registry()['curriculum-upgrade'][0]}"
    return stream, environment.stream_lane(stream)


@pytest.fixture
def placed_coordinator_env(tmp_path, monkeypatch):
    """Wire peer CLI calls to main's peer_relay.serve across separate peer and authority task stores."""
    stream, lane = _registered_stream()
    tasks = tmp_path / "authority" / "tasks"
    tasks.mkdir(parents=True)
    peer_tasks = tmp_path / "peer" / "tasks"
    peer_tasks.mkdir(parents=True)
    root = tmp_path / "checkout"
    root.mkdir()
    run_git(root, "init", "--template=", "-b", "main")
    (tasks / f"{COORD_TASK}.json").write_text(json.dumps({
        "schema_version": 2,
        "task_id": COORD_TASK,
        "run_nonce": COORD_NONCE,
        "status": "running",
        "started_at": "2026-12-20T09:00:00+00:00",
        "placement": {"server": "peer", "reason": "peer preferred"},
        "mode": "workspace-write",
        "repo": REPO_KEY,
        "repository": REPO_SLUG,
        "agent": "agy",
        "agy_account": "b",
        "model": "gemini-4-neon-high",
        "initiator": "claude-cto",
        "orchestrator": {"stream": stream},
        "owned_paths": [],
    }))
    pr = {
        "number": 42,
        "headRefOid": PR_HEAD,
        "headRefName": PR_BRANCH,
        "state": "OPEN",
        "isCrossRepository": False,
    }
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **kw: dict(pr))
    monkeypatch.setattr(
        fleet_repos,
        "resolve_active_fleet_repo",
        lambda key, **_kw: SimpleNamespace(
            active_github=REPO_SLUG,
            repo=SimpleNamespace(key=REPO_KEY, authorized_visibility="public"),
        ),
    )
    monkeypatch.setattr(git, "resolve_repo", lambda key: (root, {}))

    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "peer-checkout"))
    monkeypatch.setenv(ownership.TASK_ID_ENV, COORD_TASK)
    monkeypatch.setenv("LU_INBOX_WORKER", f"{COORD_TASK}-{COORD_NONCE}")
    monkeypatch.setenv("SESSION_EPIC", lane)
    monkeypatch.setenv(peer_relay.RELAY_ENV, "test-authority")
    monkeypatch.setenv("LU_TASKS_DIR", str(peer_tasks))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)

    verbs: list[str] = []

    def ssh(alias, request, body):
        assert alias == "test-authority"
        verbs.append(request["verb"])
        with (
            monkeypatch.context() as host,
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            host.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
            host.delenv(ownership.TASK_ID_ENV, raising=False)
            host.delenv("LU_INBOX_WORKER", raising=False)
            host.delenv(peer_relay.RELAY_ENV, raising=False)
            host.setenv("LU_TASKS_DIR", str(tasks))
            code = peer_relay.serve("peer", json.dumps(request), io.BytesIO((body or "").encode("utf-8")))
        return subprocess.CompletedProcess([], code, out.getvalue().encode("utf-8"), err.getvalue().encode("utf-8"))

    monkeypatch.setattr(peer_relay, "_ssh", ssh)
    return SimpleNamespace(tasks=tasks, peer_tasks=peer_tasks, root=root, pr=pr, stream=stream, lane=lane, verbs=verbs)


def test_placed_orchestrator_launch_exports_coordinator_identity_and_enables_child_dispatch(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: run_placed_provider omits orchestrator_stream/run_nonce from reconstructed options,
    leaving LU_INBOX_WORKER unset on the peer so coordinator dispatches fail with relay_turn_writer_refused."""
    stream, lane = _registered_stream()
    identity = environment.orchestrator_identity(stream, agent="agy", model="gemini-4-neon-high", already_admitted=True)

    worktree = tmp_path / "checkout"
    worktree.mkdir()
    run_git(worktree, "init", "--template=", "-b", "main")
    run_git(worktree, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")

    prompt_file = tmp_path / "turn.prompt"
    prompt_file.write_text("Coordinate one worker turn.", encoding="utf-8")
    spec = TaskSpec(
        task_id=COORD_TASK,
        agent="agy",
        model="gemini-4-neon-high",
        effort="high",
        mode="workspace-write",
        worktree=worktree,
        prompt_file=prompt_file,
        final_file=tmp_path / "turn.final",
        options={"orchestrator_stream": stream, "orchestrator_run_nonce": COORD_NONCE},
        agy_account="b",
    )
    record = {
        "task_id": COORD_TASK,
        "run_nonce": COORD_NONCE,
        "initiator": "claude-cto",
        "owned_paths": [],
        "repo": REPO_KEY,
        "hard_timeout": 3600,
        "silence_timeout": 600,
        "initial_response_timeout": 300,
        "orchestrator": {"stream": stream},
    }
    monkeypatch.setattr("lu_machinery.dispatcher.write_boundary.github_networks", lambda: ["140.82.112.0/20"])
    blobs = placement.pack_launch(spec, record, {}, placement.PlacementSettings.upload_budget_bytes)

    # Confirm wire options omit orchestrator_stream/run_nonce while top-level orchestrator carries the stream.
    wire_spec = json.loads(blobs["spec"])
    assert "orchestrator_stream" not in wire_spec["options"]
    assert "orchestrator_run_nonce" not in wire_spec["options"]
    assert wire_spec["orchestrator"] == {"stream": stream}

    peer_state = tmp_path / "peer_state"
    run_dir = peer_state / "runs" / "h" / "launches" / "1" / "out"
    run_dir.mkdir(parents=True)
    shim_dir = tmp_path / "agent_runtime" / "shims"
    shim_dir.mkdir(parents=True)
    fake_git = shim_dir / "git"
    fake_git.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_git.chmod(0o700)

    head_sha = run_git(worktree, "rev-parse", "HEAD")
    monkeypatch.setenv(peer_relay.RELAY_ENV, "main-fleet")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "peer_tasks"))
    monkeypatch.setattr(worker, "_placed_write_start", lambda wt, **kw: head_sha)
    monkeypatch.setattr(worker, "_finish_placed_write", lambda *a, **kw: None)
    monkeypatch.setattr("lu_machinery.dispatcher.scratch.start", lambda *a, **kw: None)
    monkeypatch.setattr("lu_machinery.dispatcher.agy_sandbox.placed_sources_required", lambda *a, **kw: False)
    monkeypatch.setattr(worker, "_admit_invocation", lambda _spec, inv, _rec: inv)
    monkeypatch.setattr(
        worker,
        "_build_invocation",
        lambda built_spec, **kw: Invocation(
            argv=[sys.executable, "-c", "pass"],
            stdin=b"",
            env={**worker._provider_env(built_spec), "PATH": f"{shim_dir}:{os.environ.get('PATH', '')}"},
            final_file=built_spec.final_file,
        ),
    )

    captured_env: dict[str, str] = {}

    class _FakeProc:
        pid = 99999
        returncode = 0

        def poll(self):
            return 0

        def terminate(self):
            pass

    def fake_popen(argv, **kwargs):
        captured_env.update(kwargs["env"])
        return _FakeProc()

    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(worker, "_raise_child_oom_score_adj", lambda _pid: None)
    monkeypatch.setattr(worker, "communicate", lambda *a, **kw: False)

    env_before = dict(os.environ)
    with patch.dict(os.environ):
        rc = worker.run_placed_provider(
            task_id=COORD_TASK,
            run_nonce=COORD_NONCE,
            launch_number=1,
            worktree=worktree,
            run_dir=run_dir,
            peer_state=peer_state,
            blobs=blobs,
        )
    assert dict(os.environ) == env_before
    assert rc == 0
    assert captured_env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] == COORD_TASK
    assert captured_env["LU_INBOX_WORKER"] == f"{COORD_TASK}-{COORD_NONCE}"
    assert captured_env["SESSION_HANDOFF_AGENT"] == identity.slot
    assert captured_env["SESSION_EPIC"] == lane
    assert captured_env[ownership.PLACED_WORKTREE_ENV] == str(worktree)
    assert captured_env[peer_relay.RELAY_ENV] == "main-fleet"

    # Using that exact launched environment, CLI dispatch routes through turn-dispatch.
    with monkeypatch.context() as child_env:
        for key in (
            ownership.TASK_ID_ENV,
            ownership.PLACED_WORKTREE_ENV,
            "LU_INBOX_WORKER",
            peer_relay.RELAY_ENV,
        ):
            child_env.setenv(key, captured_env[key])
        assert peer_relay.placed_coordinator() is True
        seen_verbs: list[str] = []

        def fake_forward(verb, fields, body=None, **kw):
            seen_verbs.append(verb)
            print(json.dumps({"task_id": "worker-1", "run_nonce": CHILD_NONCE}))
            return 0

        child_env.setattr(peer_relay, "coordinator_forward", fake_forward)
        assert cli.main([
            "dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "workspace-write",
            "--repo", REPO_KEY, "--task-id", "worker-1", "--owned-path", "a.py", "--prompt", "Do work", "--worktree",
        ]) == 0
        assert capsys.readouterr().out.splitlines() == ["worker-1", CHILD_NONCE]
        assert seen_verbs == ["turn-dispatch"]


@pytest.mark.parametrize("command", ["dispatch", "coordinator-relay"])
def test_a_start_that_asks_for_state_alone_reaches_main_with_that_wish(monkeypatch, tmp_path, command):
    """Defect class: the relay drops or refuses the flag, so private work ordered from the peer shows its text."""
    from lu_machinery.fleet_comms import cli as fleet_cli

    sent: list[dict] = []
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)  # a read-only reviewer runs this test inside one
    monkeypatch.setattr(peer_relay, "coordinator_forward", lambda _verb, fields, _body=None, **_kw: sent.append(fields) or 1)
    order = ["--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--task-id", "worker-1", "--prompt", "Work",
             "--app-shows", "state"]
    if command == "dispatch":
        with pytest.MonkeyPatch.context() as output:
            output.setattr(peer_relay, "_print_started", lambda *_a: 0)
            peer_relay.turn_dispatch(cli.build_parser().parse_args(["dispatch", *order]), None)
    else:
        args = fleet_cli.build_parser().parse_args(["coordinator-relay", "turn-dispatch", "--idempotency-key", "worker-1", *order])
        args.func(args)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    request = {"verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE, **sent[0]}
    assert set(sent[0]) <= peer_relay._COORDINATOR_DISPATCH_FIELDS
    peer_relay._validate_coordinator_fields(request)
    argv = peer_relay._coordinator_dispatch_argv(request, "Work", child_task_id="worker-1")
    assert cli.build_parser().parse_args(argv).app_shows == "state"
    with pytest.raises(peer_relay.Refused):
        peer_relay._validate_coordinator_fields({**request, "app_shows": "text"})


def test_a_repeated_turn_request_with_the_wish_closes_the_child_that_it_finds(placed_coordinator_env, monkeypatch, capsys):
    """Defect class (#4063): the wish makes the repeat another request, so it is refused, or it is lost."""
    started = []

    def admit(args, _submission=None):
        started.append(args.task_id)
        store.record_path(args.task_id).write_text(json.dumps({
            "schema_version": 2, "task_id": args.task_id, "run_nonce": CHILD_NONCE, "status": "running", "mode": args.mode,
            "parent_task_id": COORD_TASK, "parent_run_nonce": COORD_NONCE, "app_shows": "text",
        }))
        print(args.task_id, CHILD_NONCE, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    command = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--task-id", "worker-1",
               "--prompt", "Work"]
    for flags, shows in ([], "text"), (["--app-shows", "state"], "state"), ([], "state"):
        assert cli.main([*command, *flags]) == 0, capsys.readouterr()
        assert json.loads((placed_coordinator_env.tasks / "worker-1.json").read_text())["app_shows"] == shows
    assert started == ["worker-1"]


def test_coordinator_turn_dispatch_configures_host_context_in_bare_ssh_env(
    tmp_path, monkeypatch, capsys,
):
    """Defect classes:
    1. peer_relay._serve_coordinator invoked under sshd without LU_PRODUCT_ROOT fails child
       turn-dispatch with ProductRootError -> relay_turn_dispatch_refused (turn-b01b-stories6).
    2. In-process peer_relay.serve() calls configure_native_hook_roots(), writing previously
       absent variables (LU_PRIMARY_REPO_ROOT, LU_PRODUCT_ROOT, LU_PYTHON) into os.environ
       outside monkeypatch.delenv()'s undo scope, leaking LU_PRIMARY_REPO_ROOT into later
       tests on the same pytest-xdist worker and breaking alias validation (#2044 / #3128).
    """
    from importlib.metadata import version

    from lu_machinery import host_context
    from lu_machinery.common.repo_root import PRIMARY_ROOT_ENV, PRODUCT_ROOT_ENV, STATE_ROOT_ENV
    from tests.host_context.conftest import build_host_layout

    stream, _lane = _registered_stream()
    layout = build_host_layout(tmp_path / "layout")
    layout.data["runtime"].update(python=sys.executable, lu_machinery=version("lu-machinery"))
    layout.data["products"]["public"]["python"] = sys.executable
    layout.write()
    expected_product = Path(layout.data["repos"]["public"]).resolve()
    tasks = Path(layout.data["state_root"]) / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / f"{COORD_TASK}.json").write_text(json.dumps({
        "schema_version": 2,
        "task_id": COORD_TASK,
        "run_nonce": COORD_NONCE,
        "status": "running",
        "started_at": "2026-12-20T09:00:00+00:00",
        "placement": {"server": "peer", "reason": "peer preferred"},
        "mode": "workspace-write",
        "repo": "public",
        "repository": "learn-ukrainian/learn-ukrainian.github.io",
        "agent": "agy",
        "agy_account": "b",
        "model": "gemini-4-neon-high",
        "initiator": "claude-cto",
        "orchestrator": {"stream": stream},
        "owned_paths": [],
    }))
    observed_product: list[str | None] = []

    def fake_dispatch(args, _submission=None):
        observed_product.append(os.environ.get(PRODUCT_ROOT_ENV))
        if not os.environ.get(PRODUCT_ROOT_ENV):
            raise ValueError("no product is configured: LU_PRODUCT_ROOT missing")
        (tasks / f"{args.task_id}.json").write_text(json.dumps({
            "schema_version": 2,
            "task_id": args.task_id,
            "run_nonce": CHILD_NONCE,
            "status": "running",
            "mode": args.mode,
            "parent_task_id": COORD_TASK,
            "parent_run_nonce": COORD_NONCE,
        }))
        print(args.task_id, CHILD_NONCE, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)

    # Simulate an sshd forced command on main: host.v1.json exists, but all shell root env vars are unset.
    # Snapshot and restore the full process environment so every variable configure_native_hook_roots()
    # populates (including previously absent keys like LU_PRIMARY_REPO_ROOT) is removed on exit.
    env_before = dict(os.environ)
    request = {
        "verb": "turn-dispatch",
        "task": COORD_TASK,
        "nonce": COORD_NONCE,
        "idempotency_key": "worker-bare-ssh",
        "agent": "codex",
        "model": "gpt-6.2-sol",
        "mode": "workspace-write",
        "repo": "public",
        "task_id": "worker-bare-ssh",
        "owned_path": ["a.py"],
    }
    with patch.dict(os.environ):
        os.environ[host_context.CONTEXT_ENV] = str(layout.file)
        for key in (
            PRODUCT_ROOT_ENV, STATE_ROOT_ENV, PRIMARY_ROOT_ENV,
            "LU_PRIMARY_REPO_ROOT", "LU_STATE_ROOT", "LU_TASKS_DIR",
            "LU_PYTHON", "LEARN_UKRAINIAN_PYTHON",
            "LEARN_UKRAINIAN_BATCH_STATE_DIR", "LEARN_UKRAINIAN_OWNERSHIP_LEDGER",
            "FLEET_COMMS_ROOT", "LU_GITHUB_CACHE_DIR",
        ):
            os.environ.pop(key, None)
        code = peer_relay.serve("peer", json.dumps(request), io.BytesIO(b"Do work"))
    assert dict(os.environ) == env_before
    out = capsys.readouterr().out
    assert code == 0, out
    assert json.loads(out)["task_id"] == "worker-bare-ssh"
    assert observed_product == [str(expected_product)]


def test_placed_coordinator_full_review_loop_resolves_checks_budget_records_and_labels_findings(
    placed_coordinator_env, tmp_path, monkeypatch, capsys,
):
    """Defect class: placed coordinator review commands hit writer review-* verbs (and read the coordinator's
    own main HEAD for budget checks), failing with relay_turn_writer_refused."""
    state_file = tmp_path / "closeout.json"
    state_file.write_text(json.dumps({
        "target": {
            "mode": "pr",
            "base_sha": "1" * 40,
            "head_sha": PR_HEAD,
            "changed_paths": ["lu_machinery/dispatcher/worker.py"],
            "non_test_loc": 10,
            "clean_tree": True,
            "description": "PR 42",
            "base_ref_name": "main",
        },
        "target_args": {"mode": "pr", "pr": 42, "repo_root": str(placed_coordinator_env.root)},
    }))

    # 1. Reviewer resolution routes through turn-review-resolve (not writer review-resolve).
    monkeypatch.setattr(
        closeout_cli,
        "resolve_placed_pr",
        lambda repo, repository, number, head, author_model, fields: (
            0,
            {
                "selected": {
                    "model": "claude-opus-5-5",
                    "family": "anthropic",
                    "invocation": "dispatch --agent claude --model claude-opus-5-5 --effort high",
                },
                "routing_snapshot": {"freshness": "fresh"},
                "resolved_for": {"repo": repo, "repository": repository, "pr": number, "head": head, "author": author_model},
            },
        ),
    )
    assert closeout_cli.main([
        "--state-file", str(state_file), "resolve-reviewer",
        "--repository", REPO_SLUG, "--author-model", "gemini-4-neon-high",
        "--review-profile", "infra", "--domain", "infra", "--risk", "critical",
    ]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["selected"]["model"] == "claude-opus-5-5"
    assert resolved["resolved_for"] == {
        "repo": REPO_KEY, "repository": REPO_SLUG, "pr": 42, "head": PR_HEAD, "author": "gemini-4-neon-high",
    }

    # 2. Budget check routes through turn-review-budget and reads the open PR's actual head (not placed_head()).
    monkeypatch.setattr(peer_relay, "placed_head", lambda: (_ for _ in ()).throw(AssertionError("must not read peer HEAD")))
    monkeypatch.setattr(
        recorder,
        "budget_check",
        lambda repo, pr_num, *, head, review_profile: {
            "admitted": True, "repository": repo, "pr": pr_num, "head": head, "profile": review_profile,
        },
    )
    assert recorder.budget_check_main(["--repository", REPO_SLUG, "--pr", "42", "--review-profile", "infra"]) == 0
    budget = json.loads(capsys.readouterr().out)
    assert budget == {"admitted": True, "repository": REPO_SLUG, "pr": 42, "head": PR_HEAD, "profile": "infra"}

    # 3. Dispatch review child, wait with --reply, record verdict and label a finding outcome.
    review_task = "review-child-42"
    reply_bytes = b"VERDICT: APPROVE\n"
    reply_sha = hashlib.sha256(reply_bytes).hexdigest()

    def fake_dispatch(args, _submission=None):
        (placed_coordinator_env.tasks / f"{review_task}.json").write_text(json.dumps({
            "schema_version": 2,
            "task_id": review_task,
            "run_nonce": CHILD_NONCE,
            "mode": "read-only",
            "status": "done",
            "require_review_verdict": True,
            "review_mode": "cross_family",
            "review_profile": args.review_profile,
            "review_branch": args.branch,
            "pr": args.pr,
            "pinned_head": args.pinned_head,
            "repo": REPO_KEY,
            "repository": REPO_SLUG,
            "parent_task_id": COORD_TASK,
            "parent_run_nonce": COORD_NONCE,
            "result_sha256": reply_sha,
        }))
        (placed_coordinator_env.tasks / f"{review_task}.result").write_bytes(reply_bytes)
        print(review_task, CHILD_NONCE, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--effort", "high",
        "--mode", "read-only", "--worktree", "--repo", REPO_KEY, "--task-id", review_task,
        "--branch", PR_BRANCH, "--pinned-head", PR_HEAD, "--pr", "42",
        "--review-profile", "infra", "--review-author-model", "gemini-4-neon-high",
        "--risk", "critical", "--review-mode", "cross_family", "--require-review-verdict",
        "--prompt", "Review PR 42",
    ]) == 0
    assert capsys.readouterr().out.splitlines() == [review_task, CHILD_NONCE]

    monkeypatch.setattr(
        recorder,
        "record",
        lambda task_id, *, pr_number, review_mode, **kw: {
            "status": "posted", "task_id": task_id, "pr": pr_number, "review_mode": review_mode,
        },
    )
    assert recorder.main(["--task-id", review_task, "--pr", "42"]) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded == {"status": "posted", "task_id": review_task, "pr": 42, "review_mode": "cross_family"}

    monkeypatch.setattr(
        recorder,
        "record_finding_outcome",
        lambda task_id, *, pr_number, finding_id, label, evidence: {
            "status": "recorded", "task_id": task_id, "pr": pr_number,
            "finding": finding_id, "label": label, "evidence": evidence,
        },
    )
    assert recorder.finding_outcome_main([
        "--task-id", review_task, "--pr", "42", "--finding", "F1", "--label", "fixed",
    ]) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome["status"] == "recorded" and outcome["finding"] == "F1" and outcome["label"] == "fixed"

    assert placed_coordinator_env.verbs == [
        "turn-review-resolve",
        "turn-review-budget",
        "turn-dispatch",
        "scope",  # The recorder checks the caller's stop status before forwarding the verdict.
        "turn-review-record",
        "turn-review-finding",
    ]


@pytest.mark.parametrize("defect,expected", [
    ("other_parent", "relay_child_not_owned"),
    ("unsealed", "relay_review_reply_unsealed"),
    ("moved_head", "relay_review_head_moved"),
    ("fork", "relay_review_cross_repository"),
    ("closed_pr", "relay_review_pr_not_open"),
    ("private_repo", "relay_review_cross_repository"),
])
def test_placed_coordinator_review_record_fails_closed_on_boundary_violations(
    placed_coordinator_env, monkeypatch, capsys, defect, expected,
):
    """Defect class: coordinator review relay accepts foreign children, unsealed replies, moved heads,
    forks, closed PRs, or private repositories."""
    review_task = f"review-bad-{defect}"
    child_doc = {
        "schema_version": 2,
        "task_id": review_task,
        "run_nonce": CHILD_NONCE,
        "mode": "read-only",
        "status": "done",
        "require_review_verdict": True,
        "review_mode": "cross_family",
        "review_profile": "infra",
        "review_branch": PR_BRANCH,
        "pr": 42,
        "pinned_head": PR_HEAD,
        "repo": REPO_KEY,
        "repository": REPO_SLUG,
        "parent_task_id": "turn-other" if defect == "other_parent" else COORD_TASK,
        "parent_run_nonce": COORD_NONCE,
        "result_sha256": None if defect == "unsealed" else ("f" * 64),
    }
    (placed_coordinator_env.tasks / f"{review_task}.json").write_text(json.dumps(child_doc))
    if defect == "moved_head":
        placed_coordinator_env.pr["headRefOid"] = "d" * 40
    elif defect == "fork":
        placed_coordinator_env.pr["isCrossRepository"] = True
    elif defect == "closed_pr":
        placed_coordinator_env.pr["state"] = "CLOSED"
    elif defect == "private_repo":
        monkeypatch.setattr(
            fleet_repos,
            "resolve_active_fleet_repo",
            lambda key, **_kw: SimpleNamespace(
                active_github="learn-ukrainian/private-repo",
                repo=SimpleNamespace(key="private", authorized_visibility="private"),
            ),
        )
    called = []
    monkeypatch.setattr(recorder, "record", lambda *a, **kw: called.append(a))

    rc = recorder.main(["--task-id", review_task, "--pr", "42"])
    assert rc == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == expected
    assert called == []


def test_placed_coordinator_driver_state_render_and_handoff_note_complete_handoff_receipt(
    placed_coordinator_env, tmp_path, monkeypatch, capsys,
):
    """Defect class: placed coordinator cannot render its lane or create a fresh handoff_note on main's
    tracker, blocking dispatch handoff-receipt."""
    logged_argv: list[str] = []
    log_file = tmp_path / "driver_state.log"
    fake_cli = tmp_path / "lu-driver-state"
    fake_cli.write_text(
        f"#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {str(log_file)!r}\n"
        f'if [ "$1" = "render" ]; then\n'
        f'  printf "LANE_CONTEXT %s\\n" "$3"\n'
        f'elif [ "$1" = "add" ]; then\n'
        f'  printf "C-4711\\n"\n'
        f'elif [ "$1" = "show" ]; then\n'
        f'  printf \'{{"id":"C-4711","alias":null,"kind":"handoff_note","status":"open",'
        f'"lane":"{placed_coordinator_env.lane}","created_utc":"2026-12-20T09:30:00Z"}}\\n\'\n'
        f'elif [ "$1" = "note" ]; then\n'
        f'  printf "C-4711\\n"\n'
        f'fi\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o700)
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(fake_cli))

    # Even if psycopg is absent on the peer, driver_tracker forwards placed coordinator verbs cleanly.
    monkeypatch.setitem(sys.modules, "psycopg", None)

    # 1. render own lane via driver_tracker.main
    assert driver_tracker.main(["render", "--lane", placed_coordinator_env.lane]) == 0
    assert f"--lane={placed_coordinator_env.lane}" in capsys.readouterr().out

    # 2. foreign lane render is refused before invoking lu-driver-state
    assert driver_tracker.main(["render", "--lane", "cto"]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_driver_state_lane_mismatch"

    # 3. add handoff_note on own lane via driver_tracker.main (body crosses on stdin)
    assert driver_tracker.main([
        "add", "--lane", placed_coordinator_env.lane, "--kind", "handoff_note",
        "--owner", "ignored-spoof", "--done-when", "Next turn reads note",
        "--statement", "Dispatched worker-1 and recorded review on PR 42.",
    ]) == 0
    handoff_id = capsys.readouterr().out.strip()
    assert handoff_id == "C-4711"

    # 4. foreign lane handoff_note and non-handoff kinds are refused
    assert driver_tracker.main([
        "add", "--lane", "cto", "--kind", "handoff_note",
        "--owner", "cto", "--done-when", "x", "--statement", "spoof",
    ]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_driver_state_lane_mismatch"

    assert driver_tracker.main([
        "add", "--lane", placed_coordinator_env.lane, "--kind", "goal",
        "--owner", placed_coordinator_env.lane, "--done-when", "x", "--statement", "not allowed",
    ]) == 2
    assert "handoff_note" in capsys.readouterr().err

    # 5. fleet_comms coordinator-relay driver-state render & handoff-note also work directly
    assert fleet_main(["coordinator-relay", "driver-state", "render", "--verbose"]) == EXIT_OK
    assert f"--lane={placed_coordinator_env.lane}" in capsys.readouterr().out
    assert fleet_main([
        "coordinator-relay", "driver-state", "handoff-note",
        "--done-when", "Next turn reconciles", "Second handoff body",
    ]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "C-4711"

    # 6. dispatch handoff-receipt verifies the created handoff_note and records receipt on main
    assert cli.main([
        "handoff-receipt", COORD_TASK, "--run-nonce", COORD_NONCE,
        "--stream", placed_coordinator_env.stream, "--handoff-ref", handoff_id, "--outcome", "done",
    ]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["handoff_ref"] == "C-4711" and receipt["outcome"] == "done"

    logged_argv = log_file.read_text(encoding="utf-8").splitlines()
    # Main pinned --owner and --lane to own_lane, never the peer's spoofed owner or foreign lane.
    render_lines = [line for line in logged_argv if line.startswith("render ")]
    assert len(render_lines) == 2
    assert all(f"--lane={placed_coordinator_env.lane}" in line and "--lane-only" in line for line in render_lines)
    add_lines = [line for line in logged_argv if line.startswith("add ")]
    assert len(add_lines) == 2
    assert all(f"--lane={placed_coordinator_env.lane}" in line for line in add_lines)
    assert all(f"--owner={placed_coordinator_env.lane}" in line for line in add_lines)
    assert all("ignored-spoof" not in line and "--lane=cto" not in line for line in add_lines)


def test_driver_state_render_lane_only_excludes_other_lane_owner_answers():
    """Defect class: relayed driver-state-render leaks recent owner answers from other lanes
    (such as cto) into the peer's rendered response (F1)."""
    from datetime import UTC, datetime

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    all_answers = [
        {"id": "C-0001", "lane": "stories", "statement": "Own lane ask", "utc": now, "answer": "Own lane answer"},
        {"id": "C-0002", "lane": "cto", "statement": "Secret CTO ask", "utc": now, "answer": "Secret CTO answer"},
    ]

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

    class _FakeConn:
        def execute(self, sql, params=()):
            if "SET LOCAL" in sql:
                return _FakeCursor([])
            if "FROM driver_state.event" in sql:
                if "AND i.lane=%s" in sql:
                    return _FakeCursor([row for row in all_answers if row["lane"] == params[1]])
                return _FakeCursor(all_answers)
            return _FakeCursor([])

    conn = _FakeConn()
    scoped_args = driver_tracker.parser().parse_args(["render", "--lane", "stories", "--lane-only"])
    scoped_out, code = driver_tracker.execute(conn, scoped_args)
    assert code == 0
    assert "Own lane answer" in scoped_out and "Own lane ask" in scoped_out
    assert "Secret CTO answer" not in scoped_out and "Secret CTO ask" not in scoped_out

    unscoped_args = driver_tracker.parser().parse_args(["render", "--lane", "stories"])
    unscoped_out, code = driver_tracker.execute(conn, unscoped_args)
    assert code == 0
    assert "Secret CTO answer" in unscoped_out


def test_mutating_coordinator_review_and_handoff_writes_hold_task_state_lock_against_settlement(
    placed_coordinator_env, tmp_path, monkeypatch, capsys,
):
    """Defect class: mutating coordinator relay writes (turn-review-record, turn-review-finding,
    driver-state-handoff) release task_state_lock before executing side effects, racing with settlement (F3)."""
    import fcntl

    lock_path = placed_coordinator_env.tasks / f"{COORD_TASK}.json.lock"

    def _assert_parent_lock_held() -> None:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    review_task = "review-lock-check"
    (placed_coordinator_env.tasks / f"{review_task}.json").write_text(json.dumps({
        "schema_version": 2,
        "task_id": review_task,
        "run_nonce": CHILD_NONCE,
        "mode": "read-only",
        "status": "done",
        "require_review_verdict": True,
        "review_mode": "cross_family",
        "review_profile": "infra",
        "review_branch": PR_BRANCH,
        "pr": 42,
        "pinned_head": PR_HEAD,
        "repo": REPO_KEY,
        "repository": REPO_SLUG,
        "parent_task_id": COORD_TASK,
        "parent_run_nonce": COORD_NONCE,
        "result_sha256": "e" * 64,
    }))

    lock_checks: list[str] = []

    def locked_record(task_id, *, pr_number, review_mode, **kw):
        _assert_parent_lock_held()
        lock_checks.append("record")
        return {"status": "posted"}

    def locked_finding(task_id, *, pr_number, finding_id, label, evidence):
        _assert_parent_lock_held()
        lock_checks.append("finding")
        return {"status": "recorded"}

    monkeypatch.setattr(recorder, "record", locked_record)
    monkeypatch.setattr(recorder, "record_finding_outcome", locked_finding)

    assert recorder.main(["--task-id", review_task, "--pr", "42"]) == 0
    capsys.readouterr()
    assert recorder.finding_outcome_main([
        "--task-id", review_task, "--pr", "42", "--finding", "F1", "--label", "fixed",
    ]) == 0
    capsys.readouterr()

    # Subprocess probe: flock on the parent task lock must see it held during driver-state add.
    probe_cli = tmp_path / "lu-driver-state-lock-probe"
    probe_cli.write_text(
        f"#!{sys.executable}\n"
        f"import fcntl, os, sys\n"
        f"fd = os.open({str(lock_path)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
        f"try:\n"
        f"    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        f"except BlockingIOError:\n"
        f"    print('C-9001')\n"
        f"    sys.exit(0)\n"
        f"sys.exit(99)\n",
        encoding="utf-8",
    )
    probe_cli.chmod(0o700)
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(probe_cli))
    assert driver_tracker.main([
        "add", "--lane", placed_coordinator_env.lane, "--kind", "handoff_note",
        "--owner", placed_coordinator_env.lane, "--done-when", "Reconciled",
        "--statement", "Locked handoff body",
    ]) == 0
    assert capsys.readouterr().out.strip() == "C-9001"
    assert lock_checks == ["record", "finding"]

    # Once settlement begins (settling_at set), all three mutating verbs refuse with zero writes.
    coord_path = placed_coordinator_env.tasks / f"{COORD_TASK}.json"
    coord_doc = json.loads(coord_path.read_text())
    coord_doc["settling_at"] = "2026-12-20T10:00:00+00:00"
    coord_path.write_text(json.dumps(coord_doc))

    assert recorder.main(["--task-id", review_task, "--pr", "42"]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_task_not_placed_here"
    assert recorder.finding_outcome_main([
        "--task-id", review_task, "--pr", "42", "--finding", "F1", "--label", "fixed",
    ]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_task_not_placed_here"
    assert driver_tracker.main([
        "add", "--lane", placed_coordinator_env.lane, "--kind", "handoff_note",
        "--owner", placed_coordinator_env.lane, "--done-when", "Reconciled",
        "--statement", "Late handoff body",
    ]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_task_not_placed_here"
    assert lock_checks == ["record", "finding"]


def test_placed_coordinator_status_report_publish_allowed_while_ordinary_writer_refused(
    placed_coordinator_env, tmp_path, monkeypatch, capsys,
):
    """Defect class: peer_relay refuses coordinator --kind status reports (orchestrator-turn.md),
    while ordinary write workers must stay restricted to --kind message."""
    plane = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused-legacy.db"))
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")

    # Coordinator publishes --kind status to claude-cto -> succeeds
    body = json.dumps({
        "schema": "coordinator-report.v1",
        "landed": "PR 42 reviewed.",
        "moving": "Waiting on merge.",
        "stuck": "",
        "need": "",
    })
    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    assert fleet_main([
        "channel", "publish", "cto", "-",
        "--sender", COORD_TASK, "--source", "cto", "--recipient", "claude-cto",
        "--kind", "status", "--idempotency-key", f"status-{COORD_TASK}-1",
    ]) == EXIT_OK
    published = json.loads(capsys.readouterr().out)
    assert published["kind"] == "status" and published["sender"] == COORD_TASK

    # Supervisory kinds remain refused for coordinators too
    monkeypatch.setattr("sys.stdin", io.StringIO("wake"))
    assert fleet_main([
        "channel", "publish", "cto", "-",
        "--sender", COORD_TASK, "--source", "cto", "--recipient", "claude-cto",
        "--kind", "wake", "--idempotency-key", f"wake-{COORD_TASK}-1",
    ]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_request_invalid"

    # Spoofing a coordinator's --sender without its bound LU_INBOX_WORKER is refused locally and on authority (F2).
    with monkeypatch.context() as spoof:
        spoof.delenv("LU_INBOX_WORKER", raising=False)
        monkeypatch.setattr("sys.stdin", io.StringIO(body))
        assert fleet_main([
            "channel", "publish", "cto", "-",
            "--sender", COORD_TASK, "--source", "cto", "--recipient", "claude-cto",
            "--kind", "status", "--idempotency-key", f"status-spoof-cli-{COORD_TASK}",
        ]) != EXIT_OK
        capsys.readouterr()

    # Raw relay calls with missing or wrong nonce for --kind status are refused on main with zero publishes.
    for bad_req, expected_err in (
        (
            {"verb": "publish", "task": COORD_TASK, "channel": "cto", "recipients": ["claude-cto"],
             "idempotency_key": "spoof-no-nonce", "kind": "status"},
            "relay_request_invalid",
        ),
        (
            {"verb": "publish", "task": COORD_TASK, "nonce": "f" * 32, "channel": "cto", "recipients": ["claude-cto"],
             "idempotency_key": "spoof-bad-nonce", "kind": "status"},
            "relay_coordinator_nonce_mismatch",
        ),
    ):
        with monkeypatch.context() as host:
            host.setenv("LU_TASKS_DIR", str(placed_coordinator_env.tasks))
            assert peer_relay.serve("peer", json.dumps(bad_req), io.BytesIO(body.encode("utf-8"))) == EXIT_ERROR
            assert json.loads(capsys.readouterr().out)["error"] == expected_err

    # Ordinary placed write worker is still refused --kind status even with its own matching nonce.
    writer_task = "placed-writer-1"
    (placed_coordinator_env.tasks / f"{writer_task}.json").write_text(json.dumps({
        "schema_version": 2,
        "task_id": writer_task,
        "run_nonce": CHILD_NONCE,
        "status": "running",
        "placement": {"server": "peer", "reason": "peer preferred"},
        "mode": "workspace-write",
        "initiator": "claude-cto",
        "owned_paths": ["a.py"],
    }))
    with monkeypatch.context() as writer_env:
        writer_env.setenv("LU_INBOX_WORKER", f"{writer_task}-{CHILD_NONCE}")
        monkeypatch.setattr("sys.stdin", io.StringIO(body))
        assert fleet_main([
            "channel", "publish", "cto", "-",
            "--sender", writer_task, "--source", "cto", "--recipient", "claude-cto",
            "--kind", "status", "--idempotency-key", f"status-{writer_task}-1",
        ]) == EXIT_ERROR
        assert json.loads(capsys.readouterr().out)["error"] == "relay_coordinator_not_authorized"


def test_coordinator_task_inbox_requires_run_nonce_to_protect_handoff_notice(
    placed_coordinator_env, tmp_path, monkeypatch, capsys,
):
    """Defect class: legacy peer relay receive/ack exposes a live coordinator's task inbox (and its
    watchdog handoff notice carrying the active run nonce) to any caller on the same peer (F2 R2)."""
    plane = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused-legacy.db"))
    notice = f"CONTEXT HANDOFF REQUIRED run_nonce={COORD_NONCE}"
    with monkeypatch.context() as host:
        host.setenv("LU_TASKS_DIR", str(placed_coordinator_env.tasks))
        with AuthorityService(root=plane) as service:
            service.create_channel("cto")
            service.publish_message(
                sender="coordinator-watchdog",
                body=notice,
                channel="cto",
                recipients=(COORD_TASK,),
                idempotency_key=f"handoff-notice-{COORD_TASK}",
            )

    # 1. Unauthenticated caller on the same peer (no LU_INBOX_WORKER) cannot read the coordinator's task inbox.
    with monkeypatch.context() as spoof:
        spoof.delenv("LU_INBOX_WORKER", raising=False)
        spoof.setenv(ownership.TASK_ID_ENV, "other-writer")
        assert fleet_main([
            "deliveries", "receive", "--recipient", COORD_TASK, "--worker-id", COORD_TASK,
        ]) == EXIT_ERROR
        out = capsys.readouterr().out
        assert json.loads(out)["error"] == "relay_coordinator_not_authorized"
        assert COORD_NONCE not in out

    # 2. Wrong nonce on raw receive is also refused with zero leakage.
    with monkeypatch.context() as host:
        host.setenv("LU_TASKS_DIR", str(placed_coordinator_env.tasks))
        assert peer_relay.serve(
            "peer",
            json.dumps({"verb": "receive", "task": COORD_TASK, "nonce": "f" * 32}),
            io.BytesIO(),
        ) == EXIT_ERROR
        out = capsys.readouterr().out
        assert json.loads(out)["error"] == "relay_coordinator_nonce_mismatch"
        assert COORD_NONCE not in out

    # 3. The owning coordinator run (with bound LU_INBOX_WORKER) drains and acks its task inbox cleanly.
    assert fleet_main([
        "deliveries", "receive", "--recipient", COORD_TASK, "--worker-id", COORD_TASK,
    ]) == EXIT_OK
    delivery = json.loads(capsys.readouterr().out)["delivery"]
    assert delivery["body"] == notice

    # 4. Unauthenticated ack of that delivery is refused; owning run acks it cleanly.
    with monkeypatch.context() as spoof:
        spoof.delenv("LU_INBOX_WORKER", raising=False)
        spoof.setenv(ownership.TASK_ID_ENV, "other-writer")
        assert fleet_main([
            "deliveries", "ack", delivery["delivery_id"],
            "--worker-id", COORD_TASK, "--fence-token", str(delivery["fence_token"]),
        ]) == EXIT_ERROR
        assert json.loads(capsys.readouterr().out)["error"] == "relay_coordinator_not_authorized"

    assert fleet_main([
        "deliveries", "ack", delivery["delivery_id"],
        "--worker-id", COORD_TASK, "--fence-token", str(delivery["fence_token"]),
    ]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
