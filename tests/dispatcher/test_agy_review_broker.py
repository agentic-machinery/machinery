"""AGY account projection review mediation, with disposable task and forge state."""

import fcntl
import hashlib
import io
import json
import os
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


@pytest.fixture
def projected_turn(author, monkeypatch, capsys):
    record = author.record | dict(schema_version=2, agy_account="b", orchestrator={"stream": "epic:1122"})
    store.record_path(TASK).write_text(json.dumps(record))
    monkeypatch.setenv("LU_INBOX_WORKER", f"{TASK}-{NONCE}")
    monkeypatch.setenv(write_boundary.AGY_REVIEW_BROKER_ENV, "/broker.sock")

    def broker(verb, fields, *, path):
        assert path == "/broker.sock" and verb in write_boundary._AGY_TURN_VERBS
        code = _host_request(monkeypatch, verb, fields)
        captured = capsys.readouterr()
        return {"returncode": code, "stdout": captured.out, "stderr": captured.err}

    monkeypatch.setattr(write_boundary, "broker_call", broker)


@pytest.mark.parametrize("review", [False, True])
def test_projected_turn_dispatches_on_host_without_writer_repo_restriction(projected_turn, author, monkeypatch, capsys, review):
    """A b coordinator must not spawn in its PID namespace or use an author's own-branch review gate."""
    calls = []

    def admit(args, _submission=None):
        assert write_boundary.AGY_REVIEW_BROKER_ENV not in os.environ
        assert cli._parent_linkage(CHILD) == dict(parent_task_id=TASK, parent_run_nonce=NONCE, parent_stream="epic:1122")
        assert args.repo == "public" and args.prompt.encode() == BRIEF and args.worktree == ""
        if review:
            assert args.require_review_verdict and args.mode == "read-only"
            assert (args.pr, args.branch, args.pinned_head, args.risk) == (17, "other/branch", HEAD, "critical")
        else:
            assert args.mode == "workspace-write" and args.owned_path == ["src/file.py"]
        calls.append(args.task_id)
        print(CHILD, CHILD_NONCE, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_dispatch", admit)
    command = ["dispatch", "--agent", "codex", "--model", MODEL, "--effort", "high", "--worktree",
               "--repo", "public", "--task-id", CHILD, "--prompt-file", str(author.brief)]
    if review:
        command += ["--mode", "read-only", "--require-review-verdict", "--pr", "17", "--branch", "other/branch",
                    "--pinned-head", HEAD, "--review-profile", "infra", "--risk", "critical"]
    else:
        command += ["--mode", "workspace-write", "--owned-path", "src/file.py"]
    # Defect class (#2996): the relay refuses the flag that ask-<seat> and the run ledger always pass.
    assert cli.main([*command, "--no-queue"]) == 0
    assert calls == [CHILD]
    assert capsys.readouterr().out.splitlines() == [CHILD, CHILD_NONCE]


def test_projected_turn_cancels_only_its_own_child_on_host(projected_turn, author, monkeypatch, capsys):
    """A sandbox PID lookup can silently miss a live host supervisor or signal an unrelated process."""
    def cancel(task, nonce):
        assert write_boundary.AGY_REVIEW_BROKER_ENV not in os.environ
        assert (task, nonce) == (CHILD, CHILD_NONCE)
        return dict(task_id=task, run_nonce=nonce, status="cancelled")

    monkeypatch.setattr(worker, "cancel", cancel)
    _seal_child(author, status="running")
    assert cli.main(["cancel", CHILD, "--run-nonce", CHILD_NONCE]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cancelled"
    _seal_child(author, status="running", parent_run_nonce="f" * 32)
    assert cli.main(["cancel", CHILD]) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_child_not_owned"


def test_projected_turn_cannot_silently_drop_options_or_accept_a_foreign_handle(author, monkeypatch, capsys):
    """A relay must preserve the admitted request and never make an unrelated child look launched."""
    send = Mock(return_value={"returncode": 0, "stdout": json.dumps({"task_id": "other", "run_nonce": CHILD_NONCE}),
                              "stderr": ""})
    monkeypatch.setattr(write_boundary, "broker_call", send)
    parse = cli.build_parser().parse_args
    args = ["dispatch", "--agent", "codex", "--model", MODEL, "--task-id", CHILD, "--prompt", "test"]
    for extra in (["--force-admission", "override"], ["--worktree", "foreign"], ["--cwd", "foreign"]):
        with pytest.raises(ValueError, match="relay_turn_option"):
            peer_relay.turn_dispatch(parse([*args, *extra]), "/broker.sock")
    send.assert_not_called()
    with pytest.raises(ValueError, match="relay_turn_dispatch_invalid_reply"):
        peer_relay.turn_dispatch(parse(args), "/broker.sock")
    assert capsys.readouterr().out == ""
    send.return_value = {"returncode": 3, "stdout": '{"error":"turn_child_cap"}', "stderr": ""}
    assert peer_relay.turn_dispatch(parse(args), "/broker.sock") == 3
    assert json.loads(capsys.readouterr().out) == {"error": "turn_child_cap"}


def test_turn_retry_after_lost_reply_does_not_dispatch_twice(author, monkeypatch, capsys):
    """Replaying the same child must return its original run, and a changed brief must fail closed."""
    record = author.record | dict(schema_version=2, agy_account="b", orchestrator={"stream": "epic:1122"})
    store.record_path(TASK).write_text(json.dumps(record))
    monkeypatch.setenv("LU_INBOX_WORKER", f"{TASK}-{NONCE}")
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    launches = []

    def admit(args, _submission=None):
        launches.append(args.task_id)
        print(args.task_id, CHILD_NONCE, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_dispatch", admit)
    fields = dict(idempotency_key=CHILD, mode="workspace-write", agent="codex", model=MODEL, task_id=CHILD)
    for replay in (False, True):
        assert _host_request(monkeypatch, "turn-dispatch", {"fields": fields, "body": "write"}) == 0
        reply = json.loads(capsys.readouterr().out)
        assert (reply["task_id"], reply["run_nonce"], reply["replayed"]) == (CHILD, CHILD_NONCE, replay)
    assert _host_request(monkeypatch, "turn-dispatch", {"fields": fields, "body": "changed"}) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_idempotency_conflict"
    assert launches == [CHILD]


@pytest.mark.parametrize("mutation", [
    {"orchestrator": None}, {"agy_account": "a"}, {"agent": "claude"}, {"mode": "read-only"},
    {"server": "peer", "placement": {"server": "peer"}}, {"settling_at": "now"}, {"status": "done"},
    {"run_nonce": "c" * 32}, {"span_id": "f" * 16}, {},
])
def test_host_refuses_forged_turn_dispatch_before_child_reservation(author, monkeypatch, capsys, mutation):
    """A writer or stale broker must not acquire coordinator privileges by sending a turn verb."""
    record = author.record | dict(schema_version=2, agy_account="b", orchestrator={"stream": "epic:1122"})
    if mutation:
        record.update(mutation)
    else:
        del record["orchestrator"]
    store.record_path(TASK).write_text(json.dumps(record))
    monkeypatch.setenv("LU_INBOX_WORKER", f"{TASK}-{NONCE}")
    monkeypatch.setattr(store, "reserve_relayed_dispatch", Mock(side_effect=AssertionError("unauthorized reserve")))
    fields = dict(idempotency_key=CHILD, mode="workspace-write", agent="codex", model=MODEL, task_id=CHILD)
    assert _host_request(monkeypatch, "turn-dispatch", {"fields": fields, "body": "write"}) == 3
    assert json.loads(capsys.readouterr().out)["content_included"] is False


@pytest.mark.parametrize("extra", [
    {"mode": "orchestrator"}, {"cwd": "/tmp"}, {"force_admission": "override"},
    {"task": "different"}, {"nonce": "c" * 32}, {"owned_path": ["../outside"]},
])
def test_host_rejects_turn_authority_and_path_overrides(author, monkeypatch, capsys, extra):
    """Dispatch mediation cannot allow arbitrary host paths, inherited authority or nested turns."""
    record = author.record | dict(schema_version=2, agy_account="b", orchestrator={"stream": "epic:1122"})
    store.record_path(TASK).write_text(json.dumps(record))
    monkeypatch.setenv("LU_INBOX_WORKER", f"{TASK}-{NONCE}")
    fields = dict(idempotency_key=CHILD, mode="workspace-write", agent="codex", model=MODEL, task_id=CHILD)
    assert _host_request(monkeypatch, "turn-dispatch", {"fields": fields | extra, "body": "write"}) == 3
    assert json.loads(capsys.readouterr().out)["error"] in {
        "relay_request_invalid", "relay_dispatch_mode_forbidden", "relay_dispatch_path_forbidden",
    }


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

    no_queue = []

    def admit(args, _submission=None):
        no_queue.append(args.no_queue)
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
    assert cli.main([*command, str(author.brief), "--no-queue"]) == 0  # the relay refused the flag (#2996)
    assert no_queue == [True]  # and then dropped it, so main would have queued the review (#3325)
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


@pytest.mark.parametrize("seat", [0, 1])
def test_broker_starts_either_seat_of_a_resolved_pair(author, monkeypatch, capsys, seat):
    """Defect class (#3414): a change with two author families resolves to two seats, and the broker starts neither."""
    pair = [("codex", MODEL), ("agy", "gemini-4-neon-high")]
    author.resolution.clear()
    author.resolution.update(selected=None, quorum=[
        {"invocation": f"dispatch --agent {agent} --model {model} --effort high"} for agent, model in pair])
    author.request.update(agent=pair[seat][0], model=pair[seat][1], author_model="claude-opus-5-6")
    started = []
    monkeypatch.setattr(cli, "_dispatch", lambda args, _submission=None: started.append(
        (args.model, args.review_author_model)) or 0)
    assert _host_request(monkeypatch, "review-dispatch", author.request) == 0, capsys.readouterr().out
    assert started == [(pair[seat][1], "claude-opus-5-6")]


@pytest.mark.parametrize("account", ["gemini-a", "gemini-b"])
@pytest.mark.parametrize("asked", ["same", "other", "none"])
def test_a_worker_starts_the_seat_that_bills_the_named_gemini_account(author, monkeypatch, capsys, account, asked):
    """Defect class (#3162): the resolver offers a worker Neon on a Gemini account's credit, and the relay drops or
    refuses the account, or starts the review on another account than the resolver chose."""
    seat = ["--agent", "opencode", "--model", "gemini-4-neon-high", "--effort", "high"]
    author.resolution["selected"]["invocation"] = " ".join(["dispatch", *seat, "--provider", account])
    monkeypatch.setenv(write_boundary.AGY_REVIEW_BROKER_ENV, "/broker.sock")
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)

    def broker(verb, fields, *, path):
        code = _host_request(monkeypatch, verb, fields)
        captured = capsys.readouterr()
        return {"returncode": code, "stdout": captured.out, "stderr": captured.err}

    started = []
    monkeypatch.setattr(write_boundary, "broker_call", broker)
    monkeypatch.setattr(cli, "_dispatch", lambda args, _submission=None: started.append((args.agent, args.provider)) or 0)
    provider = {"same": account, "other": "gemini-b" if account == "gemini-a" else "gemini-a", "none": None}[asked]
    code = cli.main(["dispatch", *seat, *(["--provider", provider] if provider else []), "--worktree", "--mode", "read-only",
                     "--require-review-verdict", "--review-profile", "infra", "--risk", "critical", "--repo", "machinery",
                     "--pr", "17", "--branch", BRANCH, "--pinned-head", HEAD, "--task-id", CHILD,
                     "--prompt-file", str(author.brief)])
    assert (code, started) == ((0, [("opencode", account)]) if asked == "same" else (3, []))
    if asked != "same":
        assert "relay_review_route_changed" in capsys.readouterr().out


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


def test_broker_wait_leaves_the_writer_lock_free(author, monkeypatch, capsys):
    """Defect class (F1 of #3348): the local route waits under the writer's lock, which its queued review needs to start."""
    _seal_child(author, status="running")
    free = []

    def wait(task, nonce, timeout):
        with open(f"{store.record_path(TASK)}.lock", "rb") as lock:  # a new descriptor, as another process has
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        free.append((task, nonce, timeout))
        _seal_child(author)
        return {}, 0

    monkeypatch.setattr(worker, "wait", wait)
    fields = {"review_task": CHILD, "review_nonce": CHILD_NONCE, "timeout": 5}
    assert _host_request(monkeypatch, "review-wait", fields) == 0
    assert free == [(CHILD, CHILD_NONCE, 5)] and json.loads(capsys.readouterr().out)["result"] == RESULT.decode()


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
@pytest.mark.parametrize("turn", [False, True])
def test_broker_dispatch_reaches_direct_budget_gate_before_launch(author, tmp_path, monkeypatch, capsys, turn):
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
    if turn:
        record = author.record | dict(schema_version=2, agy_account="b", orchestrator={"stream": "epic:1122"},
                                     repo="different", repository="org/different")
        store.record_path(TASK).write_text(json.dumps(record))
        monkeypatch.setenv("LU_INBOX_WORKER", f"{TASK}-{NONCE}")
        fields = dict(agent="codex", model=MODEL, effort="high", repo="machinery", mode="read-only",
                      task_id=CHILD, idempotency_key=CHILD, branch=BRANCH, pr=17, pinned_head=HEAD,
                      require_review_verdict=True, review_profile="infra", risk="critical")
        assert _host_request(monkeypatch, "turn-dispatch", {"fields": fields, "body": BRIEF.decode()}) == 3
        author.resolve.assert_not_called()
    else:
        assert _host_request(monkeypatch, "review-dispatch", author.request) == 3
        author.resolve.assert_called_once()
    assert json.loads(capsys.readouterr().out)["error"] == "REVIEW_BUDGET_EXHAUSTED"
    assert budget.called, diagnostics
    assert budget.call_args.args[2] == HEAD
    launch.assert_not_called()
    assert store.read(CHILD, missing_ok=True) is None
