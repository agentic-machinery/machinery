"""AGY account projection review mediation, with disposable task and forge state."""

import hashlib
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import checks, cli, git, ownership, placement, providers, store, worker, write_boundary
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.orchestration import fleet_repos, pr_ownership
from lu_machinery.review import closeout_cli, record_cf_verdict
from lu_machinery.telemetry import emit
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

TASK = "agy-author"
NONCE = "a" * 32
CHILD = "review-child"
CHILD_NONCE = "b" * 32
HEAD = "c" * 40
BRANCH = f"agy/{TASK}"
REPO = "example/machinery"
MODEL = current_sol()
BRIEF = b"Inspect the pinned change.\n"
RESULT = b"VERDICT: APPROVE\n"


@pytest.fixture
def author(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    artifacts = tasks / f"{TASK}.artifacts"
    artifacts.mkdir(parents=True)
    brief = artifacts / "review.md"
    brief.write_bytes(BRIEF)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.delenv(write_boundary.AGY_REVIEW_BROKER_ENV, raising=False)
    record = {
        "task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write", "agent": "agy",
        "repo": "machinery", "repository": REPO, "worktree_branch": BRANCH, "model": "gemini-4-neon-high",
        "trace_id": "d" * 32, "span_id": "e" * 16,
    }
    monkeypatch.setenv(emit.TRACEPARENT_ENV, emit.traceparent(record))
    store.record_path(TASK).write_text(json.dumps(record), encoding="utf-8")
    pr = {"number": 17, "state": "OPEN", "headRefOid": HEAD, "headRefName": BRANCH, "isCrossRepository": False}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda _: SimpleNamespace(active_github=REPO))
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {}))
    resolution = {"selected": {"invocation": f"dispatch --agent codex --model {MODEL} --effort high"}}
    resolve = Mock(return_value=(0, resolution))
    monkeypatch.setattr(closeout_cli, "resolve_placed_pr", resolve)
    request = {
        "pr": 17, "head": HEAD, "branch": BRANCH, "repo": "machinery", "agent": "codex", "model": MODEL,
        "effort": "high", "profile": "infra", "risk": "critical", "review_task": CHILD,
        "brief": brief.name, "brief_sha256": hashlib.sha256(BRIEF).hexdigest(),
    }
    return SimpleNamespace(tasks=tasks, brief=brief, record=record, request=request, pr=pr, resolve=resolve,
                           resolution=resolution)


def _host_request(monkeypatch, verb, fields):
    with monkeypatch.context() as context:
        context.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(fields).encode())))
        context.delenv(write_boundary.AGY_REVIEW_BROKER_ENV, raising=False)
        return peer_relay.local_review_main([TASK, NONCE, verb])


def _seal_child(author, **changes):
    child = {
        "task_id": CHILD, "run_nonce": CHILD_NONCE, "schema_version": 2, "status": "done", "mode": "read-only",
        "require_review_verdict": True, "parent_task_id": TASK, "parent_run_nonce": NONCE, "repo": "machinery",
        "repository": REPO, "review_branch": BRANCH, "pr": 17, "pinned_head": HEAD,
        "result_sha256": hashlib.sha256(RESULT).hexdigest(),
    } | changes
    store.record_path(CHILD).write_text(json.dumps(child), encoding="utf-8")
    (author.tasks / f"{CHILD}.result").write_bytes(RESULT)


@pytest.mark.parametrize("decision", [None, placement.Decision(placement.MAIN, "--server")])
def test_dispatch_and_wait_use_same_worker_identity_and_seal(author, monkeypatch, capsys, decision):
    """Defect class: the projected CLI falls back to nested dispatch or loses the exact parent run binding."""
    if decision is not None:
        author.record.update(server=decision.server, placement=decision.to_record())
        store.record_path(TASK).write_text(json.dumps(author.record), encoding="utf-8")
    monkeypatch.setenv(write_boundary.AGY_REVIEW_BROKER_ENV, "/broker.sock")
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)

    def broker(verb, fields, *, path):
        assert path == "/broker.sock"
        code = _host_request(monkeypatch, verb, fields)
        captured = capsys.readouterr()
        return {"returncode": code, "stdout": captured.out, "stderr": captured.err}

    def admit(args):
        linkage = cli._parent_linkage(CHILD)
        assert (linkage["parent_task_id"], linkage["parent_run_nonce"]) == (TASK, NONCE)
        assert args.repo == "machinery" and args.pr == 17 and args.pinned_head == HEAD and args.branch == BRANCH
        assert args.require_review_verdict and args.mode == "read-only" and args.worktree == ""
        assert args.review_profile == "infra" and args.risk == "critical"
        assert args.prompt.encode() == BRIEF
        _seal_child(author)
        print(CHILD)
        print(CHILD_NONCE)
        return 0

    monkeypatch.setattr(write_boundary, "broker_call", broker)
    monkeypatch.setattr(cli, "_dispatch", admit)
    command = ["dispatch", "--agent", "codex", "--model", MODEL, "--effort", "high", "--worktree", "--mode", "read-only",
               "--require-review-verdict", "--review-profile", "infra", "--risk", "critical", "--repo", "machinery",
               "--pr", "17", "--branch", BRANCH, "--pinned-head", HEAD, "--task-id", CHILD, "--prompt-file"]
    assert cli.main([*command, str(author.brief.parent.parent / author.brief.name)]) == 2
    assert "relay_review_brief_outside_artifacts" in capsys.readouterr().err
    assert cli.main([*command, str(author.brief)]) == 0
    assert capsys.readouterr().out.splitlines() == [CHILD, CHILD_NONCE]
    assert cli.main(["wait", CHILD, "--run-nonce", CHILD_NONCE, "--reply"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["result"] == RESULT.decode() and result["result_sha256"] == hashlib.sha256(RESULT).hexdigest()
    assert "result_file" not in result
    author.resolve.assert_called_once()
    records = [json.loads(row) for row in (author.brief.parent / "peer-review.jsonl").read_text().splitlines()]
    assert [row["verb"] for row in records] == ["review-dispatch", "review-resolved", "review-wait"]
    assert records[1]["resolver"] == author.resolution and records[1]["brief_sha256"] == author.request["brief_sha256"]


@pytest.mark.parametrize("fields", [
    {"server": "peer", "placement": {"server": "peer"}}, {"server": "peer"},
    {"server": placement.MAIN, "placement": {"server": "peer"}},
    {"server": placement.MAIN, "placement": {}}, {"placement": {"server": placement.MAIN}},
])
def test_local_review_rejects_nonlocal_or_inconsistent_parent(author, monkeypatch, capsys, fields):
    """The host must recheck the parent's locality before dispatching a review."""
    store.record_path(TASK).write_text(json.dumps(author.record | fields), encoding="utf-8")
    launch = Mock(side_effect=AssertionError("a refused review reached dispatch"))
    monkeypatch.setattr(cli, "_dispatch", launch)
    assert _host_request(monkeypatch, "review-dispatch", author.request) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_review_parent_mismatch"
    launch.assert_not_called()


@pytest.mark.parametrize(("defect", "reason"), [
    ("foreign", "relay_review_branch_mismatch"), ("moved", "relay_review_head_moved"),
    ("other-pr", "relay_review_pr_mismatch"),
    ("outside", "relay_request_invalid"), ("linked", "relay_review_brief_unavailable"),
    ("changed", "relay_review_brief_changed"), ("route", "relay_review_route_changed"),
])
def test_broker_refuses_review_outside_author_scope(author, monkeypatch, capsys, defect, reason):
    """Defect class: a worker spends a review round on an unauthorized target, brief or reviewer route."""
    if defect == "foreign":
        author.pr["headRefName"] = "agy/other-author"
    elif defect == "moved":
        author.pr["headRefOid"] = "f" * 40
    elif defect == "other-pr":
        store.record_path(TASK).write_text(json.dumps({**author.record, "pr": 18}), encoding="utf-8")
    elif defect == "outside":
        author.request["brief"] = "../review.md"
    elif defect == "linked":
        outside = author.tasks / "other-artifact.md"
        author.brief.rename(outside)
        author.brief.symlink_to(outside)
    elif defect == "changed":
        author.brief.write_bytes(b"Another brief.\n")
    else:
        author.request["model"] = "other-model"
    launch = Mock(side_effect=AssertionError("a refused review reached dispatch"))
    monkeypatch.setattr(cli, "_dispatch", launch)
    assert _host_request(monkeypatch, "review-dispatch", author.request) == 3
    assert json.loads(capsys.readouterr().out)["error"] == reason
    launch.assert_not_called()


@pytest.mark.parametrize(("defect", "reason"), [
    ("foreign", "relay_review_child_not_owned"), ("parent-run", "relay_review_child_not_owned"),
    ("child-run", "relay_review_child_not_owned"), ("moved", "relay_review_head_moved"),
    ("unsealed", "relay_review_reply_unsealed"), ("corrupt", "relay_review_reply_unavailable"),
])
def test_broker_wait_refuses_unowned_stale_or_unsealed_reply(author, monkeypatch, capsys, defect, reason):
    """Defect class: a review reply crosses a task, run, live-head or integrity boundary."""
    _seal_child(author, **{
        "foreign": {"parent_task_id": "another-writer"}, "parent-run": {"parent_run_nonce": "f" * 32},
        "child-run": {"run_nonce": "f" * 32}, "unsealed": {"result_sha256": None},
    }.get(defect, {}))
    if defect == "moved":
        author.pr["headRefOid"] = "f" * 40
    elif defect == "corrupt":
        (author.tasks / f"{CHILD}.result").write_bytes(b"Replaced result.")
    assert _host_request(monkeypatch, "review-wait", {"review_task": CHILD, "review_nonce": CHILD_NONCE}) == 3
    assert json.loads(capsys.readouterr().out) == {"error": reason, "content_included": False}


def test_broker_refuses_resolver_state_error_without_exposing_traceback(author, monkeypatch, capsys):
    """Defect class: a resolver state failure escapes the host's typed refusal boundary."""
    author.resolve.side_effect = closeout_cli.CloseoutStateError("resolver state unavailable")
    launch = Mock(side_effect=AssertionError("a refused review reached dispatch"))
    monkeypatch.setattr(cli, "_dispatch", launch)

    assert _host_request(monkeypatch, "review-dispatch", author.request) == 3
    output = capsys.readouterr()
    assert json.loads(output.out) == {"error": "relay_review_resolution_unavailable", "content_included": False}
    assert not output.err
    launch.assert_not_called()


@pytest.mark.usefixtures("configured_roots")
def test_broker_dispatch_reaches_direct_budget_gate_before_launch(author, tmp_path, monkeypatch, capsys):
    """Defect class: the host path launches a review without the direct dispatcher's budget admission."""
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, dict(key="machinery", github=REPO)))
    monkeypatch.setattr(git, "review_branch_start", lambda *a, **k: HEAD)
    monkeypatch.setattr(git, "worktree_plan", lambda *a, **k: (tmp_path, "codex/review", HEAD))
    monkeypatch.setattr(record_cf_verdict, "_pr", lambda *a: dict(author.pr))
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "pr_file_rows", lambda *a: [])
    monkeypatch.setattr(checks, "check_resources", lambda _: None)
    monkeypatch.setattr(checks, "check_review_required_checks", lambda *a: None)
    monkeypatch.setattr(checks, "check_branch_author_families", lambda *a, **k: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *a: None)
    from lu_machinery.dispatcher import agy_sandbox

    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    budget = Mock(side_effect=ValueError("REVIEW_BUDGET_EXHAUSTED"))
    launch = Mock(side_effect=AssertionError("exhausted budget reached worker start"))
    monkeypatch.setattr(checks, "check_review_budget", budget)
    monkeypatch.setattr(worker, "start", launch)
    direct = cli.main
    diagnostics = []

    def observe_admission(*args, **kwargs):
        code = direct(*args, **kwargs)
        diagnostics.append(sys.stderr.getvalue())
        return code

    monkeypatch.setattr(cli, "main", observe_admission)
    assert _host_request(monkeypatch, "review-dispatch", author.request) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "REVIEW_BUDGET_EXHAUSTED"
    assert budget.called, diagnostics
    assert budget.call_args.args[2] == HEAD
    author.resolve.assert_called_once()
    launch.assert_not_called()
    assert store.read(CHILD, missing_ok=True) is None
