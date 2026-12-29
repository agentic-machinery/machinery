"""A placed worker can spend review rounds only on its own pinned pull request."""

import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import cli, git, ownership, worker
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.orchestration import fleet_repos, pr_ownership
from lu_machinery.review import closeout_cli, record_cf_verdict
from tests.agent_runtime.product_roots import agent_runtime_roots as agent_runtime_roots
from tests.helpers.product_tree import configured_roots as configured_roots

TASK = "placed-writer"
NONCE = "a" * 32
CHILD_NONCE = "e" * 32
HEAD = "b" * 40
BRANCH = "codex/placed-writer"
REPO = "example/machinery"


@pytest.fixture
def authority(tmp_path, monkeypatch):
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    (tmp_path / f"{TASK}.json").write_text(json.dumps({
        "task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write",
        "placement": {"server": "test-peer"}, "repo": "machinery", "repository": REPO,
        "worktree_branch": BRANCH, "model": "gpt-6.2-sol",
    }), encoding="utf-8")
    pr = {"number": 17, "headRefOid": HEAD, "headRefName": BRANCH, "state": "OPEN", "isCrossRepository": False, "statusCheckRollup": []}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda repo, number, **_: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda key: SimpleNamespace(active_github=REPO))
    return pr


@pytest.mark.parametrize("repo", ["public", "machinery"])
@pytest.mark.parametrize("verb", ["review-budget", "review-resolve"])
def test_review_relay_finds_bound_checkout_without_shell_roots(authority, tmp_path, monkeypatch, capsys, repo, verb):
    """A forced command can read the task store but lacks both default and sibling checkout settings."""
    from tests.conftest import HOST_BINDING_ENV_VARS
    from tests.host_context.conftest import build_host_layout, installed_hook_env

    layout = build_host_layout(tmp_path / "host")
    settings = installed_hook_env(layout)
    tasks = Path(settings["LU_TASKS_DIR"])
    tasks.mkdir(parents=True)
    record = json.loads((tmp_path / f"{TASK}.json").read_text())
    record["repo"] = repo
    (tasks / f"{TASK}.json").write_text(json.dumps(record))
    for name in (*HOST_BINDING_ENV_VARS, "LU_REPOS_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LU_HOST_CONTEXT", str(layout.file))
    monkeypatch.setattr(os, "environ", os.environ.copy())  # the one-shot relay projects roots into its process
    monkeypatch.chdir(tmp_path)

    def budget(repository, number, *, head, review_profile):
        assert review_profile is None
        assert (repository, number, head) == (REPO, 17, HEAD)
        assert Path.cwd() == Path(layout.data["repos"][repo])
        return {"admitted": True}

    def moved_target(mode, root, *, pr_number, expected_head_sha):
        assert (mode, root, pr_number, expected_head_sha) == ("pr", Path(layout.data["repos"][repo]), 17, HEAD)
        assert Path.cwd() == Path(layout.data["repos"][repo])
        return SimpleNamespace(head_sha="c" * 40)

    monkeypatch.setattr(record_cf_verdict, "budget_check", budget)
    monkeypatch.setattr(closeout_cli, "resolve_review_target", moved_target)
    request = {"verb": verb, "task": TASK, "nonce": NONCE, "repo": REPO, "pr": 17, "head": HEAD}
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO())
    result = json.loads(capsys.readouterr().out)
    if verb == "review-budget":
        assert code == 0 and result == {"admitted": True}
    else:
        assert code == 1 and result["reason_code"] == "relay_review_head_moved"


@pytest.mark.parametrize("verb", ["review-budget", "review-resolve"])
def test_review_relay_never_opens_another_repository(authority, monkeypatch, capsys, verb):
    """A caller-supplied repository must not select a checkout outside the parent task."""
    monkeypatch.setattr(git, "resolve_repo", lambda key: pytest.fail("foreign checkout accessed"))
    request = {"verb": verb, "task": TASK, "nonce": NONCE, "repo": "other/repo", "pr": 17, "head": HEAD}
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO()) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_review_cross_repository"


@pytest.mark.parametrize(("changes", "code"), [
    ({"number": 18}, "relay_review_pr_mismatch"),
    ({"headRefOid": "c" * 40}, "relay_review_head_moved"),
    ({"headRefName": "codex/another-writer"}, "relay_review_branch_mismatch"),
    ({"isCrossRepository": True}, "relay_review_cross_repository"),
])
def test_review_relay_refuses_unowned_or_moved_pr(authority, changes, code, capsys):
    """Defect class: the placed task can spend a review on a PR or head outside its binding."""
    authority.update(changes)
    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": NONCE, "pr": 17, "head": HEAD,
        "repo": "machinery", "branch": BRANCH, "agent": "agy", "model": "gemini-4-neon-high",
        "effort": "high", "profile": "infra", "risk": "critical", "dry_run": True,
    }
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief")) == 3
    assert json.loads(capsys.readouterr().out)["error"] == code


def _commit(message, sha=HEAD, parents=1):
    return {"sha": sha, "commit": {"message": message}, "parents": [{"sha": "d" * 40}] * parents}


OWN = f"Change\n\nX-Agent: codex/{TASK}"


@pytest.fixture
def second_pr(authority, tmp_path, monkeypatch):
    """The writer's second open PR, whose child review main admits under the exact branch and head."""
    path = tmp_path / f"{TASK}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "agent": "codex", "pr": 17}))
    authority.update(number=18, headRefName=f"{BRANCH}-2")
    commits = [_commit(OWN, "1" * 40), _commit("Merge branch 'main'", "2" * 40, parents=2), _commit(OWN)]
    launched = []

    def admit(args, _submission=None):
        launched.append((args.branch, args.pinned_head, args.pr, args.review_author_model))
        reply = b"VERDICT: APPROVE\n"
        (tmp_path / "second-review.json").write_text(json.dumps({
            "schema_version": 2, "mode": args.mode, "require_review_verdict": True, "status": "done",
            "task_id": "second-review", "run_nonce": "e" * 32, "repository": REPO, "pr": args.pr,
            "parent_task_id": os.environ[ownership.TASK_ID_ENV], "parent_run_nonce": NONCE,
            "review_branch": args.branch, "pinned_head": args.pinned_head,
            "result_sha256": hashlib.sha256(reply).hexdigest(),
        }))
        (tmp_path / "second-review.result").write_bytes(reply)
        return 0

    monkeypatch.setattr(record_cf_verdict, "_pages", lambda request: list(commits))
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    return SimpleNamespace(pr=authority, commits=commits, launched=launched, tasks=tmp_path)


def _serve(capsys, verb, **fields):
    request = {"verb": verb, "task": TASK, "nonce": NONCE, **fields}
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief"))
    output = capsys.readouterr().out
    return code, json.loads(output) if output else None


def _dispatch_second(capsys, branch):
    return _serve(capsys, "review-dispatch", pr=18, head=HEAD, repo="machinery", branch=branch, agent="agy",
                  model="claude-opus-5-5", effort="high", profile="infra", risk="critical")


def test_a_writers_second_pr_is_reviewed_and_recorded_at_its_exact_head(second_pr, monkeypatch, capsys):
    """Defect class: a writer with several open PRs can have only the one on its recorded branch reviewed."""
    monkeypatch.setattr(record_cf_verdict, "record", lambda task, *, pr_number, **_: {"status": "posted", "pr": pr_number})
    assert _dispatch_second(capsys, f"{BRANCH}-2") == (0, None)
    assert second_pr.launched == [(f"{BRANCH}-2", HEAD, 18, "gpt-6.2-sol")]
    child = {"review_task": "second-review"}
    code, reply = _serve(capsys, "review-wait", **child, review_nonce="e" * 32)
    assert code == 0 and reply["result"] == "VERDICT: APPROVE\n"
    assert _serve(capsys, "review-record", **child, pr=18) == (0, {"status": "posted", "pr": 18})
    assert _serve(capsys, "pr-accept", repo=REPO, pr=18, head=HEAD)[1]["error"] == "relay_review_branch_mismatch"
    second_pr.pr["headRefOid"] = "c" * 40
    assert _serve(capsys, "review-wait", **child, review_nonce="e" * 32)[1]["error"] == "relay_review_head_moved"
    # The recorder decides on a moved head: it carries an approval over one clean update and refuses the rest.
    assert _serve(capsys, "review-record", **child, pr=18) == (0, {"status": "posted", "pr": 18})


@pytest.fixture
def coordinator_review(second_pr, monkeypatch):
    """A finished, sealed review of the writer's PR that the coordinator's session dispatched."""
    def write(reply=b"VERDICT: CHANGES_REQUESTED\n", **changes):
        child = {
            "schema_version": 2, "mode": "read-only", "require_review_verdict": True, "status": "done",
            "task_id": "ordered-review", "run_nonce": "e" * 32, "repository": REPO, "pr": second_pr.pr["number"],
            "parent_task_id": "claude-cto", "review_branch": second_pr.pr["headRefName"], "pinned_head": HEAD,
            "result_sha256": hashlib.sha256(reply).hexdigest(), **changes,
        }
        (second_pr.tasks / "ordered-review.json").write_text(json.dumps(child))
        (second_pr.tasks / "ordered-review.result").write_bytes(reply)

    calls = []
    monkeypatch.setattr(record_cf_verdict, "main", lambda argv: calls.append(argv) or 0)
    return SimpleNamespace(write=write, calls=calls, pr=second_pr.pr, commits=second_pr.commits)


ORDERED = {"review_task": "ordered-review"}


@pytest.mark.parametrize(("number", "branch"), [(17, BRANCH), (18, f"{BRANCH}-2")])
def test_branch_owner_finishes_a_review_another_session_ordered(coordinator_review, capsys, number, branch):
    """Defect class: a worker waits for the coordinator to record a verdict or label a fix on the worker's own PR."""
    coordinator_review.pr.update(number=number, headRefName=branch)
    coordinator_review.write()
    assert _serve(capsys, "review-record", **ORDERED, pr=number) == (0, None)
    coordinator_review.pr["headRefOid"] = "c" * 40  # the fix is pushed, then the finding is labelled
    coordinator_review.commits.append(_commit(OWN, "c" * 40))
    assert _serve(capsys, "review-finding", **ORDERED, pr=number, finding="F1", label="fixed") == (0, None)
    target = ["--task-id=ordered-review", f"--pr={number}"]
    assert coordinator_review.calls == [
        [*target, "--review-mode=cross_family"],
        ["finding-outcome", *target, "--label=fixed", "--finding=F1", "--evidence=Review brief"],
    ]


@pytest.mark.parametrize(("verb", "fields", "child", "branch", "error"), [
    ("review-record", {}, {}, "codex/another-writer", "relay_review_branch_mismatch"),
    ("review-finding", {"label": "fixed"}, {}, "codex/another-writer", "relay_review_branch_mismatch"),
    ("review-finding", {"label": "wrong"}, {}, BRANCH, "relay_review_label_not_owned"),
    ("review-record", {}, {"status": "running"}, BRANCH, "relay_review_reply_unsealed"),
    ("review-record", {}, {"result_sha256": None}, BRANCH, "relay_review_reply_unsealed"),
    ("review-record", {}, {"repository": "example/other"}, BRANCH, "relay_review_child_not_owned"),
    ("review-record", {}, {"require_review_verdict": False}, BRANCH, "relay_review_child_not_owned"),
    ("review-wait", {"review_nonce": "e" * 32}, {}, BRANCH, "relay_review_child_not_owned"),
])
def test_a_review_another_session_ordered_stays_closed_beyond_the_owners_step(
    coordinator_review, capsys, verb, fields, child, branch, error,
):
    """Defect class: a task without the PR branch acts on its review, or the owner disputes, forges or reads one."""
    coordinator_review.pr.update(number=17, headRefName=branch)
    coordinator_review.write(**child)
    assert _serve(capsys, verb, **ORDERED, **fields)[1]["error"] == error
    assert not coordinator_review.calls


@pytest.mark.parametrize("verb", ["review-record", "review-finding"])
@pytest.mark.parametrize(("field", "owner", "error"), [
    ("publish_branch", None, "relay_review_branch_mismatch"),
    ("publish_branch", "incumbent", "relay_review_branch_mismatch"),
    ("publish_branch", TASK, None),
    ("worktree_branch", "successor", "relay_review_branch_mismatch"),
])
def test_a_recorded_branch_needs_the_ledgers_ownership_for_anothers_review(
    coordinator_review, second_pr, monkeypatch, capsys, verb, field, owner, error,
):
    """Defect class: a takeover acts on the PR before it accepts it, or a predecessor after it handed it over."""
    path = second_pr.tasks / f"{TASK}.json"
    record = {**json.loads(path.read_text()), "worktree_branch": "codex/takeover", field: BRANCH}
    path.write_text(json.dumps(record))
    coordinator_review.pr.update(number=17, headRefName=BRANCH)
    coordinator_review.write()
    handoffs = {pr_ownership.pr_key(REPO, 17): {"successor": owner}} if owner else {}
    monkeypatch.setattr(pr_ownership, "load", lambda path: {"handoffs": handoffs})
    fields = {"label": "fixed"} if verb == "review-finding" else {}
    code, reply = _serve(capsys, verb, **ORDERED, **fields)
    assert (code, reply) == (0, None) if error is None else reply["error"] == error
    assert bool(coordinator_review.calls) is (error is None)


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_the_owner_records_an_item_judgment_review_another_session_ordered(coordinator_review, tmp_path, capsys):
    """Defect class: a Ukrainian reply that holds only its item judgments is refused as unreadable."""
    from tests.dispatcher.test_codex_read_only_scratch import _item_review_record

    reply = (
        "```ukrainian-item-judgments\n"
        '{"schema": "ukrainian-item-judgments.v1", "items": [{"id": "item-1", "verdict": "REQUEST_CHANGES", '
        '"finding": "Неточна форма.", "sources": "VESUM", "quote": "слово"}]}\n'
        "```\n"
    )
    coordinator_review.pr.update(number=17, headRefName=BRANCH)
    coordinator_review.write(reply.encode(), **_item_review_record(tmp_path))
    child = json.loads((tmp_path / "ordered-review.json").read_text())
    assert record_cf_verdict._item_judgments_or_review_verdict(child, reply) == ("CHANGES_REQUESTED", "unknown")
    assert _serve(capsys, "review-record", **ORDERED) == (0, None)
    assert len(coordinator_review.calls) == 1


def test_a_blocked_reply_without_findings_waits_for_the_cto(coordinator_review, capsys):
    """Defect class: the owner publishes a capability failure as a verdict before the CTO can classify it."""
    coordinator_review.pr.update(number=17, headRefName=BRANCH)
    coordinator_review.write(json.dumps({
        "schema_version": "code-review-findings.v1", "findings": [], "missing_capabilities": ["test-execution"],
        "overall": {"correctness": "uncertain", "explanation": "Tests could not run.", "confidence": 0.9,
                    "review_complete": True},
    }).encode())
    assert _serve(capsys, "review-record", **ORDERED)[1]["error"] == "relay_review_blocked_without_findings"
    assert not coordinator_review.calls


def _writer(task, **fields):
    return {"task_id": task, "mode": "workspace-write", "repository": REPO, "worktree_branch": f"codex/{task}", **fields}


@pytest.mark.parametrize(("branch", "other", "owned"), [
    (f"{BRANCH}b", None, True),
    (f"{BRANCH}-2-r1", _writer(f"{TASK}-2-r1", mode="read-only"), True),
    (f"{BRANCH}-2", _writer(f"{TASK}-2", repository="example/other"), True),
    (f"{BRANCH}-2", _writer(f"{TASK}-2"), False),
    (f"{BRANCH}-2-ci", _writer(f"{TASK}-2"), False),
    (f"{BRANCH}-2", _writer("takeover", publish_branch=f"{BRANCH}-2"), False),
    ("claude/placed-writer-2", None, False),
    ("codex/other-placed-writer", None, False),
])
def test_mains_task_records_decide_whose_branch_it_is(second_pr, capsys, branch, other, owned):
    """Defect class: a worker claims another's PR by writing its own ID into the commits it pushes there."""
    second_pr.pr["headRefName"] = branch
    if other:
        (second_pr.tasks / f"{other['task_id']}.json").write_text(json.dumps(other))
    code, reply = _dispatch_second(capsys, branch)
    assert bool(second_pr.launched) is owned
    assert (code, reply) == (0, None) if owned else reply["error"] == "relay_review_branch_mismatch"


@pytest.mark.parametrize(("successor", "error"), [
    (TASK, None), ("takeover", "relay_review_branch_mismatch"), (None, "relay_review_pr_unavailable"),
])
def test_a_handed_over_second_pr_belongs_to_its_successor(second_pr, monkeypatch, capsys, successor, error):
    """Defect class: a worker keeps review rights over a PR main handed to another, or when main cannot tell."""
    def load(path):
        if successor is None:
            raise pr_ownership.OwnershipError("ownership state unreadable")
        return {"handoffs": {pr_ownership.pr_key(REPO, 18): {"successor": successor}}}

    monkeypatch.setattr(pr_ownership, "load", load)
    code, reply = _dispatch_second(capsys, f"{BRANCH}-2")
    assert bool(second_pr.launched) is (error is None)
    assert (code, reply) == (0, None) if error is None else reply["error"] == error


@pytest.mark.parametrize(("commit", "changes", "error"), [
    (_commit("Change\n\nX-Agent: codex/another-writer", "3" * 40), {}, "relay_review_branch_mismatch"),
    (_commit(f"{OWN}\nX-Agent: codex/another-writer", "3" * 40), {}, "relay_review_branch_mismatch"),
    (_commit("Change without an author line", "3" * 40), {}, "relay_review_branch_mismatch"),
    (None, {}, "relay_review_branch_mismatch"),
    (_commit(OWN, "3" * 40), {"isCrossRepository": True}, "relay_review_cross_repository"),
    (_commit(OWN, "3" * 40), {"headRefOid": "c" * 40}, "relay_review_head_moved"),
])
def test_second_pr_with_foreign_commits_fork_or_other_head_is_refused(second_pr, capsys, commit, changes, error):
    """Defect class: the branch name alone admits another author's commits, a fork or an unlisted head."""
    if commit is None:
        second_pr.commits.pop()  # a truncated listing no longer holds the head
    else:
        second_pr.commits.insert(0, commit)
    second_pr.pr.update(changes)
    assert _dispatch_second(capsys, f"{BRANCH}-2")[1]["error"] == error
    assert not second_pr.launched


def test_placed_worker_dry_run_uses_main_dispatch_and_audits_the_binding(authority, tmp_path, monkeypatch, capsys):
    """Defect class: the peer dry-run uses its own task store and provider binding."""
    monkeypatch.setenv("LU_PLACED_WORKTREE", str(tmp_path))
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", TASK)
    monkeypatch.setenv(peer_relay.RELAY_ENV, "test-authority")
    def task_scope(alias, task, *, include_stop=False):
        assert (alias, task) == ("test-authority", TASK)
        if include_stop:
            return {"run_nonce": NONCE, "unread_stop": False}
        return {"run_nonce": NONCE}

    monkeypatch.setattr(peer_relay, "task_scope", task_scope)
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)

    def admit(args, _submission=None):
        assert cli._parent_linkage("review-child")["parent_run_nonce"] == NONCE
        assert args.repo == "machinery" and args.branch == BRANCH and args.pr == 17
        assert args.mode == "read-only" and args.require_review_verdict and args.dry_run
        assert args.review_author_model == "gpt-6.2-sol"
        assert args.prompt == "Read-only review brief."
        print(json.dumps({"start_sha": args.pinned_head, "argv": ["/main-only/path"]}))
        return 0

    def ssh(alias, request, body):
        with monkeypatch.context() as context:
            context.delenv("LU_PLACED_WORKTREE")
            context.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID")
            # The production relay and the peer are separate processes.
            context.setenv(peer_relay.RELAY_ENV, alias)
            code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(body.encode()))
            output = capsys.readouterr()
        return subprocess.CompletedProcess([], code, output.out.encode(), output.err.encode())

    monkeypatch.setattr(cli, "_dispatch", admit)
    monkeypatch.setattr(peer_relay, "_ssh", ssh)
    assert cli.main([
        "dispatch", "--agent", "agy", "--model", "gemini-4-neon-high", "--effort", "high", "--worktree",
        "--mode", "read-only", "--require-review-verdict", "--review-profile", "infra", "--risk", "critical",
        "--repo", "machinery", "--pr", "17", "--pinned-head", HEAD, "--branch", BRANCH,
        "--prompt", "Read-only review brief.", "--dry-run",
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {"admitted": True, "start_sha": HEAD, "pr": 17}
    receipt = json.loads((tmp_path / f"{TASK}.artifacts" / "peer-review.jsonl").read_text())
    assert {key: receipt[key] for key in ("task", "nonce", "verb", "pr", "head")} == {
        "task": TASK, "nonce": NONCE, "verb": "review-dispatch", "pr": 17, "head": HEAD,
    }


@pytest.mark.parametrize(("chosen", "asked", "starts"), [
    ("--agent opencode --provider gemini-a", "gemini-a", True), ("--agent opencode --provider gemini-b", "gemini-b", True),
    ("--agent opencode --provider gemini-a", "gemini-b", False), ("--agent agy", "gemini-a", False),
])
def test_a_placed_worker_starts_a_paid_review_only_on_the_account_main_chose(
    authority, tmp_path, monkeypatch, capsys, chosen, asked, starts,
):
    """Defect class (#3162): a worker on another server names a Gemini account itself, and main bills it although its
    own resolver chose the other account or a subscription."""
    seat = "--model gemini-4-neon-high --effort high"
    resolved = Mock(return_value=(0, {"selected": {"invocation": f"dispatch {chosen} {seat}"}}))
    monkeypatch.setattr(closeout_cli, "resolve_placed_pr", resolved)
    monkeypatch.setattr(peer_relay, "_configure_authority_host_context", lambda _code: None)
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))
    started = []
    monkeypatch.setattr(cli, "_dispatch", lambda args, _submission=None: started.append((args.agent, args.provider)) or 0)
    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": NONCE, "pr": 17, "head": HEAD, "repo": "machinery",
        "branch": BRANCH, "agent": "opencode", "provider": asked, "model": "gemini-4-neon-high", "effort": "high",
        "profile": "infra", "risk": "critical",
    }
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief"))
    output = capsys.readouterr().out
    assert (code, started) == ((0, [("opencode", asked)]) if starts else (3, [])), output
    assert starts or json.loads(output)["error"] == "relay_review_route_changed"


@pytest.mark.parametrize("knows_nonce", [True, False])
@pytest.mark.parametrize("defect", [None, "other_parent", "other_nonce", "unsealed", "changed_reply"])
def test_peer_wait_returns_only_its_exact_childs_sealed_reply(authority, tmp_path, defect, knows_nonce, capsys):
    """Defect class: the relay exposes another writer's reply or returns unsealed result bytes.

    Defect class (#3320): a worker that lost its review's nonce cannot reach that review."""
    task = "review-child"
    nonce = "e" * 32
    reply = b"VERDICT: APPROVE\n"
    sealed = hashlib.sha256(reply).hexdigest()
    child = {
        "schema_version": 2, "mode": "read-only", "require_review_verdict": True, "status": "done",
        "task_id": task, "run_nonce": nonce, "parent_task_id": TASK, "parent_run_nonce": NONCE,
        "repository": REPO, "pr": 17, "review_branch": BRANCH, "pinned_head": HEAD,
        "result_sha256": sealed, "unrelated_state": "main-only",
    }
    if defect == "other_parent":
        child["parent_task_id"] = "unrelated-writer"
    if defect == "other_nonce":
        child["parent_run_nonce"] = "f" * 32
    if defect == "unsealed":
        del child["result_sha256"]
    (tmp_path / f"{task}.json").write_text(json.dumps(child), encoding="utf-8")
    (tmp_path / f"{task}.result").write_bytes(reply if defect != "changed_reply" else b"altered")
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": task,
               **({"review_nonce": nonce} if knows_nonce else {})}
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO())
    result = json.loads(capsys.readouterr().out)
    if defect:
        assert code == 3 and "result" not in result
        assert result["error"] == {
            "other_parent": "relay_review_child_not_owned",
            "other_nonce": "relay_review_child_not_owned",
            "unsealed": "relay_review_reply_unsealed",
            "changed_reply": "relay_review_reply_unavailable",
        }[defect]
    else:
        assert code == 0 and result["result"] == reply.decode() and result["run_nonce"] == nonce
        assert result["result_sha256"] == sealed and "unrelated_state" not in result


def test_wait_refuses_a_head_that_moves_during_settlement(authority, tmp_path, monkeypatch, capsys):
    """Defect class: the live head check precedes a wait that can outlast the reviewed head."""
    task, nonce = "review-child", "e" * 32
    child = {
        "schema_version": 2, "mode": "read-only", "require_review_verdict": True, "status": "running",
        "task_id": task, "run_nonce": nonce, "parent_task_id": TASK, "parent_run_nonce": NONCE,
        "repository": REPO, "pr": 17, "review_branch": BRANCH, "pinned_head": HEAD,
    }
    (tmp_path / f"{task}.json").write_text(json.dumps(child), encoding="utf-8")

    def finish_review(*args):
        authority["headRefOid"] = "c" * 40
        return {**child, "status": "done"}, 0

    monkeypatch.setattr(worker, "wait", finish_review)
    request = {
        "verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": task, "review_nonce": nonce, "timeout": 1,
    }
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO()) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_review_head_moved"


@pytest.mark.usefixtures("configured_roots")
def test_placed_budget_cannot_lose_profile_or_reset_published_heads(authority, tmp_path, monkeypatch, capsys):
    """A placed query must see the authority's PR comments even with no local review records."""
    from dataclasses import replace

    from tests.review.record_support import facts_for, recorded_verdict

    product = "learn-ukrainian/learn-ukrainian.github.io"
    parent = tmp_path / f"{TASK}.json"
    parent.write_text(json.dumps({**json.loads(parent.read_text()), "repo": "public", "repository": product}))
    active = fleet_repos.ActiveFleetRepo(repo=fleet_repos.load_fleet_repos()["public"], active_github=product,
                                         selector_value=product, selector_digest="0" * 64)
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda *a, **kw: active)
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {}))
    monkeypatch.setattr(record_cf_verdict, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(record_cf_verdict, "_review_repository_root", lambda *_: tmp_path)
    monkeypatch.setattr(record_cf_verdict, "_run_json", lambda *_: dict(authority))
    facts = replace(facts_for({"google"}, changed_paths=("curriculum/example.md",)), repository=product, head_sha=HEAD)
    monkeypatch.setattr(record_cf_verdict, "pr_review_facts", lambda *a, **kw: facts)
    comments = [recorded_verdict(f"{n:040x}", "CHANGES_REQUESTED", task_id=f"review-{n}") for n in range(5)]
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "identity", lambda _: "fleet")
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "comments", lambda *_: comments)
    monkeypatch.setattr(record_cf_verdict, "_repair_round", lambda **_: None)
    monkeypatch.setenv("LU_PLACED_WORKTREE", str(tmp_path))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(peer_relay.RELAY_ENV, "test-authority")
    monkeypatch.setattr(peer_relay, "task_scope", lambda *_: {"run_nonce": NONCE})
    monkeypatch.setattr(peer_relay, "placed_head", lambda: HEAD)

    def ssh(alias, request, body):
        with monkeypatch.context() as context:
            context.delenv("LU_PLACED_WORKTREE")
            context.delenv(peer_relay.RELAY_ENV)
            code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO())
            output = capsys.readouterr()
        return subprocess.CompletedProcess([], code, output.out.encode(), output.err.encode())

    monkeypatch.setattr(peer_relay, "_ssh", ssh)
    argv = ["--repository", product, "--pr", "17"]
    assert record_cf_verdict.budget_check_main([*argv, "--review-profile", "ukrainian"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["head"], result["budget"], result["rounds_used"], result["final_round"]) == (HEAD, 6, 5, True)
    assert record_cf_verdict.budget_check_main(argv) == 1
    assert "budget is 3 rounds" in json.loads(capsys.readouterr().out)["refusal"]


def test_budget_check_keeps_the_pin_on_its_second_forge_read(authority, tmp_path, monkeypatch, capsys):
    """Defect class: the budget command judges a newer head after the earlier relay check."""
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))

    def budget(repo, pr, *, head=None, review_profile=None):
        authority["headRefOid"] = "c" * 40
        if head == HEAD:
            raise record_cf_verdict.RecordError("PR head changed")
        return {"admitted": True}

    monkeypatch.setattr(record_cf_verdict, "budget_check", budget)
    request = {"verb": "review-budget", "task": TASK, "nonce": NONCE, "repo": REPO, "pr": 17, "head": HEAD}
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO()) == 1
    assert json.loads(capsys.readouterr().out)["refusal"] == "PR head changed"


@pytest.mark.parametrize("pushed_fix", [False, True])
def test_finding_outcome_binds_the_placed_author_and_prior_review(authority, tmp_path, monkeypatch, capsys, pushed_fix):
    """Defect class: rejection disposition loses author attribution or blocks the next round after a fix push."""
    task = "review-child"
    child = {
        "schema_version": 2, "mode": "read-only", "require_review_verdict": True, "status": "done",
        "task_id": task, "run_nonce": "e" * 32, "parent_task_id": TASK, "parent_run_nonce": NONCE,
        "repository": REPO, "pr": 17, "review_branch": BRANCH, "pinned_head": HEAD,
    }
    (tmp_path / f"{task}.json").write_text(json.dumps(child), encoding="utf-8")
    if pushed_fix:
        authority["headRefOid"] = "c" * 40
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "authority-caller")

    def record(task_id, *, pr_number, finding_id, label, evidence):
        assert os.environ.get(ownership.TASK_ID_ENV) == TASK
        assert (task_id, pr_number, finding_id, label, evidence) == (task, 17, "F1", "fixed", "Regression passed.")
        return {"status": "recorded"}

    monkeypatch.setattr(record_cf_verdict, "record_finding_outcome", record)
    request = {
        "verb": "review-finding", "task": TASK, "nonce": NONCE, "review_task": task,
        "pr": 17, "finding": "F1", "label": "fixed",
    }
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Regression passed.")) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "recorded"}
    assert os.environ.get(ownership.TASK_ID_ENV) == "authority-caller"


@pytest.fixture
def round_two(tmp_path, monkeypatch, capsys):
    """A round-2 review request that main's real dispatch takes from outside any repository, up to its worker's start."""
    from contextlib import contextmanager

    from lu_machinery.api import model_stats_rows
    from lu_machinery.dispatcher import admission, checks, headroom, host_admission, providers
    from lu_machinery.review import target_resolution

    repository = "agentic-machinery/machinery"
    round1_head = "1" * 40
    repo_root = tmp_path / "machinery"
    repo_root.mkdir()
    subprocess.run(["git", "init", "--template=", str(repo_root)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_root), "remote", "add", "origin", f"https://github.com/{repository}.git"],
        check=True, capture_output=True,
    )
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    batch_state = tmp_path / "batch_state"
    tasks_dir = batch_state / "tasks"
    tasks_dir.mkdir(parents=True)

    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_dir))
    monkeypatch.setenv("LU_REPOS_ROOT", str(tmp_path))
    monkeypatch.chdir(outside)

    (tasks_dir / f"{TASK}.json").write_text(json.dumps({
        "task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write",
        "placement": {"server": "test-peer"}, "repo": "machinery", "repository": repository,
        "worktree_branch": BRANCH, "model": "gemini-4-neon-high",
    }), encoding="utf-8")
    # Record a round-1 verdict requirement and its author label so dispatch_budget_check enters budget_check(),
    # which it does only for a requirement that names a finding.
    model_stats_rows.record_finding_outcomes(batch_state, [
        model_stats_rows.verdict_outcome(
            task_id="review-round-1", repository=repository, pr=17, head=round1_head,
            started_at="2026-12-16T04:00:00Z", recorded_at="2026-12-16T04:05:00Z",
            finding_ids=["F1"], reviewer_model="claude-opus-5-6",
        ),
        model_stats_rows.verdict_outcome(
            task_id="review-round-1", repository=repository, pr=17, head=round1_head,
            started_at="2026-12-16T04:00:00Z", recorded_at="2026-12-16T04:10:00Z",
            label="fixed", evidence="Fixed round-1 blocker.", recorded_by=TASK,
        ),
    ])

    pr = {"number": 17, "headRefOid": HEAD, "headRefName": BRANCH, "state": "OPEN", "isCrossRepository": False, "statusCheckRollup": []}
    active = fleet_repos.ActiveFleetRepo(
        repo=fleet_repos.load_fleet_repos()["machinery"],
        active_github=repository,
        selector_value=repository,
        selector_digest="0" * 64,
    )
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda *a, **k: active)
    monkeypatch.setattr(target_resolution, "resolve_active_fleet_repo", lambda *a, **k: active)
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(admission, "claude_account", lambda *a, **k: {})
    monkeypatch.setattr(git, "resolve_repo", lambda _: (repo_root, {"key": "machinery", "github": repository}))
    monkeypatch.setattr(git, "review_branch_start", lambda *a, **k: HEAD)
    monkeypatch.setattr(git, "worktree_plan", lambda *a, **k: (tmp_path / "wt", "claude/review-r2", HEAD))
    before_launch: list[str] = []
    monkeypatch.setattr(git, "create_worktree", lambda *a, **k: before_launch.append(capsys.readouterr().out))
    monkeypatch.setattr(git, "registry_path", lambda *a, **k: None)
    monkeypatch.setattr(record_cf_verdict, "_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(record_cf_verdict, "_run_json", lambda *a, **k: dict(pr))
    monkeypatch.setattr(record_cf_verdict, "pr_review_facts", lambda *a, **k: None)
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "pr_file_rows", lambda *a, **k: [])
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "identity", lambda self: "bot-login")
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "comments", lambda self, *a, **k: [])
    monkeypatch.setattr(checks, "check_resources", lambda *a, **k: None)
    monkeypatch.setattr(checks, "check_review_required_checks", lambda *a, **k: None)
    monkeypatch.setattr(checks, "check_branch_author_families", lambda *a, **k: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *a, **k: None)
    monkeypatch.setattr(headroom, "check_runtime", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "check", lambda *a, **k: SimpleNamespace(admitted=True, meter=None))

    @contextmanager
    def reserve(*_args, on_published, **_kwargs):
        hold = {"run_nonce": CHILD_NONCE}
        on_published(hold)
        yield hold

    monkeypatch.setattr(host_admission, "reserve", reserve)

    started_cwds: list[Path] = []

    def fake_start(spec, *a, **k):
        started_cwds.append(Path.cwd())
        return 0

    monkeypatch.setattr(worker, "start", fake_start)
    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": NONCE, "pr": 17, "head": HEAD,
        "repo": "machinery", "branch": BRANCH, "agent": "claude", "model": "claude-opus-5-6",
        "effort": "high", "profile": "infra", "risk": "medium", "review_task": "review-round-2",
    }
    return SimpleNamespace(request=request, before_launch=before_launch, started=started_cwds, tasks=tasks_dir,
                           repo_root=repo_root, outside=outside)


@pytest.mark.parametrize("caller_gone", [False, True])
def test_review_dispatch_round_two_from_non_repo_cwd_runs_in_repository(round_two, monkeypatch, capsys, caller_gone):
    """Defect class: relayed review-dispatch runs outside any Git repository (as sshd does), so round 2
    with a round-1 verdict on record fails with review_budget_unavailable in budget_check -> _repo_root().

    Defect class (#3320): the caller gets the nonce only after the slow launch steps, or a caller that is gone by
    then stops the launch of the review whose record exists."""
    with monkeypatch.context() as context:
        if caller_gone:
            reader, writer = os.pipe()
            os.close(reader)
            context.setattr(sys, "stdout", os.fdopen(writer, "w"))
        code = peer_relay.serve("test-peer", json.dumps(round_two.request), io.BytesIO(b"Round 2 review brief."))
        if caller_gone:
            sys.stdout.close()  # what the process does at its end: a second failure would replace its exit status
    assert code == 0
    assert round_two.before_launch == ["" if caller_gone else f"review-round-2\n{CHILD_NONCE}\n"]
    assert capsys.readouterr().out == ""
    assert round_two.started == [round_two.repo_root]
    assert Path.cwd() == round_two.outside


@pytest.fixture
def full_host(monkeypatch):
    """Main's queue is on and every start is refused for load. No process waits behind a ticket."""
    from lu_machinery.dispatcher import host_admission, queue, store
    from lu_machinery.orchestration import dispatch_isolation

    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(queue, "_alive", lambda _ticket: True)
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO()), None))
    return host_admission.Refused("refused", 3, refusal_reason=store.RefusalReason.HOST_CAPACITY,
                                  admission_record={"limits_hit": ["load"]})


@pytest.mark.parametrize("outcome", ["available", "queue_off", "busy", "already_queued", "boundary", "ambiguous"])
def test_late_peer_slot_loss_cannot_drop_or_duplicate_a_relayed_review(
    round_two, full_host, monkeypatch, capsys, outcome,
):
    """#2948: losing the peer's last slot can waste a review, but an uncertain start must never run twice."""
    from contextlib import contextmanager

    from lu_machinery.dispatcher import agy_sandbox, host_admission, placement, providers, queue
    from lu_machinery.orchestration import dead_worker_state

    peer = placement.Decision("test-peer", "automatic", {"test-peer": 1.0})
    monkeypatch.setattr(host_admission, "plan_placement", lambda server, **kw: (
        (placement.Decision("main", "main"), (0, frozenset())) if server == "main" else (peer, (0, frozenset()))))
    monkeypatch.setattr(host_admission, "confirm_placement", lambda decision, **kw: decision)
    monkeypatch.setattr(agy_sandbox, "public_repository", lambda slug: True)
    monkeypatch.setattr(git, "verification_origin", lambda repo: "fixture")
    monkeypatch.setattr(git, "canonical_origins", lambda info: ["fixture"])
    monkeypatch.setattr(git, "_git", lambda *_a, **_kw: HEAD)
    checks, reservations, starts = [], [], []
    if outcome == "queue_off":
        monkeypatch.setattr(queue, "enabled", lambda: False)
    original = host_admission.reserve
    commands, real_main = [], cli.main
    monkeypatch.setattr(cli, "main", lambda argv, **kw: commands.append(argv) or real_main(argv, **kw))

    # An unpinned account would move to b on the next try.
    def choose(args, agent, *rest):
        args.claude_account = args.claude_account or ("b" if checks else "a")
        return {"source": "pace", "chosen": args.claude_account}

    monkeypatch.setattr(cli, "choose_account", choose)

    budget_lock = git.review_budget_lock
    in_budget = False

    @contextmanager
    def track_budget(*args, **kwargs):
        nonlocal in_budget
        with budget_lock(*args, **kwargs):
            in_budget = True
            try:
                yield
            finally:
                in_budget = False

    monkeypatch.setattr(git, "review_budget_lock", track_budget)

    def check(mode, *, spec, placed=False, **kw):
        assert not in_budget, "an admission scan may lock other records, outside the review lock"
        checks.append((placed, spec.task_id, spec.model, spec.claude_account, spec.options["pinned_head"], mode))
        if not placed and outcome in {"busy", "already_queued"} and len(checks) == 2:
            raise full_host
        return SimpleNamespace(admitted=True, meter=None)

    @contextmanager
    def reserve(*args, placement_decision, **kwargs):
        assert in_budget, "recheck the round under lock before either reservation"
        reservations.append((placement_decision.server, kwargs.get("run_nonce")))
        if placement_decision.server != "main":
            if outcome == "ambiguous":
                raise placement.PlacementError("placement_server_ineligible", "test-peer: reply lost")
            placement.reserve_slot(round_two.tasks, "test-peer", 0, args[0], CHILD_NONCE, lambda: pytest.fail("held"))
        with original(*args, **kwargs) as hold:
            yield hold

    monkeypatch.setattr(host_admission, "check", check)
    monkeypatch.setattr(host_admission, "reserve", reserve)
    monkeypatch.setattr(worker, "start", lambda spec, record, *a, **k: starts.append(record))
    if outcome == "boundary":
        monkeypatch.setattr(providers, "read_only_refusal", lambda agent, env=None: "local boundary unavailable" if env is not None else None)

    def retry(ticket):
        monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
        monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: SimpleNamespace(admitted=True))
        monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Round 2 review brief.")))
        monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
        monkeypatch.chdir(round_two.repo_root)
        return real_main(commands[0], initialize_process=True)

    def refuse_initial(*args, **kwargs):
        raise full_host

    if outcome == "already_queued":
        monkeypatch.setattr(host_admission, "check", refuse_initial)
    request = round_two.request
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Round 2 review brief."))
    output = capsys.readouterr()
    if outcome == "already_queued":
        assert code == 0 and not reservations
        [waiting] = queue.tickets()
        monkeypatch.setattr(host_admission, "check", check)
        assert retry(waiting) == os.EX_TEMPFAIL
    identity = ("review-round-2", "claude-opus-5-6", "a", HEAD, "read-only")
    peer_attempt = ("test-peer", waiting["run_nonce"] if outcome == "already_queued" else None)
    assert checks[:1] == [(True, *identity)], output
    if outcome in {"ambiguous", "boundary"}:
        assert code != 0 and not starts and not queue.tickets()
        assert reservations == [peer_attempt] and len(checks) == 1
        assert ("placement_server_ineligible" if outcome == "ambiguous" else "read_only_boundary") in output.out
        return
    assert code == 0 and checks == [(True, *identity), (False, *identity)], output
    main_nonce = None
    if outcome in {"busy", "already_queued"}:
        [ticket] = queue.tickets()
        main_nonce = ticket["run_nonce"]
        assert not starts and reservations == [peer_attempt]
        assert ticket["servers"] == ["main"] and ticket["writer_run"] == NONCE
        assert output.out.split() == [identity[0], ticket["run_nonce"]]
        capsys.readouterr()
        assert retry(ticket) == 0
        assert checks[2:] == [(False, *identity)]
    assert reservations == [peer_attempt, ("main", main_nonce)]
    [record] = starts
    assert record["server"] == record["placement"]["server"] == "main"
    if outcome == "available":
        assert record["placement"]["refused"] == {"test-peer": "does_not_fit"}
    assert "placement_prepare" not in record and record["pr"] == 17
    assert round_two.before_launch == [f"review-round-2\n{CHILD_NONCE}\n"]


@pytest.mark.parametrize("change, answer", [
    ({}, None),
    ({"status": "done"}, "queued_review_writer_ended"),
    ({"settling_at": "2026-12-23T00:00:00Z"}, "queued_review_writer_ended"),
    ({"run_nonce": "b" * 32}, "queued_review_writer_ended"),
    ({"schema_version": 2, "pid": 2**30}, "queued_review_writer_ended"),
    ({"later": {"schema_version": 2, "pid": 2**30}}, "queued_review_writer_ended"),
    ({"pr": 18}, "queued_review_not_owned"),
    ({"worktree_branch": "codex/another-task"}, "queued_review_not_owned"),
], ids=["writer lives", "settled", "settling", "new run", "crashed", "crashed during the start", "other PR", "branch gone"])
def test_a_queued_review_starts_only_while_its_writer_may_still_ask_for_it(
    round_two, full_host, monkeypatch, capsys, change, answer,
):
    """Defect class (#3325): the writer ends while its review waits. The review still starts, costs a round, and
    nobody can read its verdict."""
    from lu_machinery.dispatcher import host_admission, queue
    from lu_machinery.orchestration import dead_worker_state

    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    commands, real_main = [], cli.main
    monkeypatch.setattr(cli, "main", lambda argv, **options: commands.append(argv) or real_main(argv, **options))
    monkeypatch.setattr(peer_relay, "_owns_branch", lambda *_a: False)
    admitted = host_admission.check

    def refuse(*_a, **_k):
        raise full_host

    monkeypatch.setattr(host_admission, "check", refuse)
    assert peer_relay.serve("test-peer", json.dumps(round_two.request), io.BytesIO(b"Round 2 review brief.")) == 0
    [ticket] = queue.tickets()
    assert round_two.started == [] and capsys.readouterr().out.split() == [ticket["task_id"], ticket["run_nonce"]]

    path = round_two.tasks / f"{TASK}.json"
    later = change.get("later", {})
    path.write_text(json.dumps({**json.loads(path.read_text()), **({} if later else change)}))
    monkeypatch.setattr(host_admission, "check", admitted)
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: SimpleNamespace(admitted=True))
    # The next try of the process that waits behind the ticket.
    monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Round 2 review brief.")))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.chdir(round_two.repo_root)
    lock_file = path.with_suffix(".json.lock")

    def can_settle():  # as ``store.begin_settlement`` of the writer's own supervisor must
        with lock_file.open("a") as other_process:
            try:
                fcntl.flock(other_process, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    reserve, settled = host_admission.reserve, []

    def reserving(*args, **kwargs):  # after the first look at the writer
        settled.append(can_settle())
        path.write_text(json.dumps({**json.loads(path.read_text()), **later}))
        return reserve(*args, **kwargs)

    monkeypatch.setattr(host_admission, "reserve", reserving)
    code = real_main(commands[0], initialize_process=True)
    assert can_settle()
    if answer is None:
        assert (code, len(round_two.started), settled) == (0, 1, [False])
    else:
        assert code not in (0, os.EX_TEMPFAIL) and round_two.started == []  # it ends, and does not wait on
        assert answer in capsys.readouterr().err


@pytest.mark.parametrize("comments_readable", [True, False])
def test_a_queued_review_starts_from_the_task_store(round_two, full_host, monkeypatch, capsys, comments_readable):
    """Defect class: the waiter starts a review in the task store, which is no repository, and the budget check looks
    for the checkout there. Every review that waited is refused. A budget that cannot be read must still refuse."""
    from contextlib import chdir

    from lu_machinery.dispatcher import host_admission, queue
    from lu_machinery.orchestration import dead_worker_state, dispatch_isolation
    from lu_machinery.orchestration.integration_sweep import SweepError

    class Pipe(io.BytesIO):
        def close(self):
            sent.append(self.getvalue())
            super().close()

    sent = []
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker",
                        lambda *_a, **_k: (SimpleNamespace(pid=os.getpid(), stdin=Pipe()), None))
    with monkeypatch.context() as busy:
        busy.setattr(host_admission, "check", Mock(side_effect=full_host))
        assert peer_relay.serve("test-peer", json.dumps(round_two.request), io.BytesIO(b"Round 2 review brief.")) == 0
    [ticket] = queue.tickets()
    assert round_two.started == []
    capsys.readouterr()

    def dispatch(command, *, input, cwd, env, **_kwargs):
        """The waiter's child in this process, so that it keeps the fixture's GitHub."""
        with monkeypatch.context() as child, chdir(cwd):
            child.setattr(os, "environ", env)
            child.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(input)))
            return cli.main(command[command.index("lu_machinery.dispatch") + 1:], initialize_process=True)

    if not comments_readable:
        monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "comments", Mock(side_effect=SweepError("unreadable")))
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: SimpleNamespace(admitted=True))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setattr(queue, "subprocess", SimpleNamespace(run=dispatch))
    code = queue._attempt(json.loads(sent[0]), b"Round 2 review brief.", f"{ticket['file']}:{ticket['run_nonce']}")
    error = capsys.readouterr().err
    if comments_readable:
        assert code == 0 and round_two.started == [round_two.tasks], error
    else:
        assert code not in (0, os.EX_TEMPFAIL) and round_two.started == []
        assert "comment lookup failed: unreadable" in error


def test_review_dispatch_codex_b_sub_under_ssh_short_path_and_typed_refusals(tmp_path, monkeypatch, capsys):
    """Defect class: sshd invokes peer_relay with a minimal PATH (/usr/local/bin:/usr/bin:/bin) that omits
    ~/.local/bin, so codex_account_env('b-sub') fails with codex_account_login_unverified when b-sub is healthy;
    and CodexAccountRefused codes collapse to opaque relay_review_dispatch_refused."""
    from lu_machinery.dispatcher import agy_sandbox, checks, headroom, host_admission, providers, runtime_context
    from tests.helpers import current_sol

    repository = "agentic-machinery/machinery"
    model = current_sol()
    repo_root = tmp_path / "machinery"
    repo_root.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    fake_home = tmp_path / "home"
    login_bin = fake_home / ".local" / "bin"
    login_bin.mkdir(parents=True)
    codex_bin = login_bin / "codex"
    codex_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    codex_home = fake_home / ".codex-b"
    codex_home.mkdir(mode=0o700)
    accounts_file = fake_home / "codex_accounts.json"
    accounts_file.write_text(
        json.dumps({"schema_version": 1, "accounts": {"b-sub": {"codex_home": str(codex_home), "budget_usd": 200}}}),
        encoding="utf-8",
    )
    accounts_file.chmod(0o600)

    short_path = "/usr/local/bin:/usr/bin:/bin"
    assert shutil.which("codex", path=short_path) is None

    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for var in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_dir))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(accounts_file))
    monkeypatch.setenv("PATH", short_path)

    (tasks_dir / f"{TASK}.json").write_text(json.dumps({
        "task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write",
        "placement": {"server": "test-peer"}, "repo": "machinery", "repository": repository,
        "worktree_branch": BRANCH, "model": "gemini-4-neon-high",
    }), encoding="utf-8")

    pr = {"number": 17, "headRefOid": HEAD, "headRefName": BRANCH, "state": "OPEN", "isCrossRepository": False, "statusCheckRollup": []}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda *a, **k: SimpleNamespace(active_github=repository))
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(git, "resolve_repo", lambda _: (repo_root, {"key": "machinery", "github": repository}))
    monkeypatch.setattr(git, "review_branch_start", lambda *a, **k: HEAD)
    monkeypatch.setattr(git, "worktree_plan", lambda *a, **k: (tmp_path / "wt", "codex/review-b", HEAD))
    monkeypatch.setattr(record_cf_verdict, "_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "pr_file_rows", lambda *a, **k: [])
    monkeypatch.setattr(checks, "check_branch_author_families", lambda *a, **k: None)
    monkeypatch.setattr(checks, "check_review_required_checks", lambda *a, **k: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *a, **k: None)
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "check", lambda *a, **k: SimpleNamespace(admitted=True, meter=None))
    monkeypatch.setattr(runtime_context, "build", lambda *a, **k: SimpleNamespace(argv=[str(codex_bin)]))

    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": NONCE, "pr": 17, "head": HEAD,
        "repo": "machinery", "branch": BRANCH, "agent": "codex", "model": model, "codex_account": "b-sub",
        "effort": "high", "profile": "infra", "risk": "medium", "dry_run": True,
    }

    # 1. Healthy b-sub under sshd minimal PATH succeeds via login-bin augmentation and restores PATH.
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief."))
    raw_out = capsys.readouterr().out
    assert code == 0, raw_out
    assert json.loads(raw_out) == {"admitted": True, "start_sha": HEAD, "pr": 17}
    assert os.environ["PATH"] == short_path

    # 1b. Unset PATH preserves os.defpath (so system git remains resolvable) and restores unset PATH on exit.
    seen_git: list[str | None] = []

    def check_git_on_path(*a, **k):
        seen_git.append(shutil.which("git"))
        return SimpleNamespace(argv=[str(codex_bin)])

    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setattr(runtime_context, "build", check_git_on_path)
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief."))
    raw_out = capsys.readouterr().out
    assert code == 0, raw_out
    assert json.loads(raw_out) == {"admitted": True, "start_sha": HEAD, "pr": 17}
    assert seen_git == [shutil.which("git", path=os.defpath)] and seen_git[0] is not None
    assert "PATH" not in os.environ
    monkeypatch.setenv("PATH", short_path)
    monkeypatch.setattr(runtime_context, "build", lambda *a, **k: SimpleNamespace(argv=[str(codex_bin)]))

    # 2. Logged-out b-sub surfaces codex_account_not_logged_in without leaking paths or account labels.
    codex_bin.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief."))
    raw_out = capsys.readouterr().out
    assert code == 3
    assert json.loads(raw_out) == {"error": "codex_account_not_logged_in", "content_included": False}
    for forbidden in (str(fake_home), "b-sub", ".codex-b"):
        assert forbidden not in raw_out

    # 3. Missing codex binary surfaces codex_account_login_unverified rather than relay_review_dispatch_refused.
    codex_bin.unlink()
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief."))
    raw_out = capsys.readouterr().out
    assert code == 3
    assert json.loads(raw_out) == {"error": "codex_account_login_unverified", "content_included": False}
    for forbidden in (str(fake_home), "b-sub", ".codex-b"):
        assert forbidden not in raw_out

    # 4. Unbound b-sub surfaces codex_account_unbound.
    other_home = fake_home / ".codex-api"
    other_home.mkdir(mode=0o700)
    accounts_file.write_text(
        json.dumps({"schema_version": 1, "accounts": {"api": {"codex_home": str(other_home), "budget_usd": 200}}}),
        encoding="utf-8",
    )
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief."))
    raw_out = capsys.readouterr().out
    assert code == 3
    assert json.loads(raw_out) == {"error": "codex_account_unbound", "content_included": False}
    for forbidden in (str(fake_home), "b-sub", ".codex-api"):
        assert forbidden not in raw_out


@pytest.mark.parametrize(("stage", "expected"), [
    ("model_paused", {"error": "MODEL_PAUSED", "content_included": False}),
    ("credit_period", {"error": "CREDIT_PERIOD_MODEL_REFUSED", "content_included": False}),
    ("rate_limited", {"error": "rate_limited", "retry_after_s": 75, "content_included": False}),
    ("launch_refused", {"error": "worker_launch_refused", "content_included": False}),
])
def test_review_dispatch_preserves_typed_refusal_through_cli_dispatch_wrappers(
    tmp_path, monkeypatch, capsys, stage, expected,
):
    """Defect class: cli._dispatch re-wraps ModelPausedRefused, check_credit and RateLimitedError into
    host_admission.Refused, or swallows admission.LaunchRefused, losing their typed refusal codes or deferral
    wait before cli.main catches them."""
    from contextlib import nullcontext

    from lu_machinery.agent_runtime.errors import RateLimitedError
    from lu_machinery.agent_runtime.model_pause import ModelPausedRefused
    from lu_machinery.dispatcher import admission, agy_sandbox, checks, headroom, host_admission, providers
    from tests.helpers import current_sol

    repository = "agentic-machinery/machinery"
    model = current_sol()
    repo_root = tmp_path / "machinery"
    repo_root.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_dir))
    (tasks_dir / f"{TASK}.json").write_text(json.dumps({
        "task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write",
        "placement": {"server": "test-peer"}, "repo": "machinery", "repository": repository,
        "worktree_branch": BRANCH, "model": "gemini-4-neon-high",
    }), encoding="utf-8")

    pr = {"number": 17, "headRefOid": HEAD, "headRefName": BRANCH, "state": "OPEN", "isCrossRepository": False, "statusCheckRollup": []}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda *a, **k: SimpleNamespace(active_github=repository))
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(admission, "codex_account", lambda *a, **k: {"codex_account": "sub"})
    monkeypatch.setattr(git, "resolve_repo", lambda _: (repo_root, {"key": "machinery", "github": repository}))
    monkeypatch.setattr(git, "review_branch_start", lambda *a, **k: HEAD)
    monkeypatch.setattr(git, "worktree_plan", lambda *a, **k: (tmp_path / "wt", "codex/review-w", HEAD))
    monkeypatch.setattr(record_cf_verdict, "_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(record_cf_verdict.GitHubAdapter, "pr_file_rows", lambda *a, **k: [])
    monkeypatch.setattr(checks, "check_branch_author_families", lambda *a, **k: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *a, **k: None)
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *a, **k: None)
    monkeypatch.setattr(host_admission, "check", lambda *a, **k: SimpleNamespace(admitted=True, meter=None))

    if stage == "model_paused":
        monkeypatch.setattr(
            headroom, "check_plan",
            lambda *a, **k: (_ for _ in ()).throw(ModelPausedRefused(f"MODEL_PAUSED: {model} is paused")),
        )
        monkeypatch.setattr(host_admission, "check_credit", lambda *a, **k: None)
        monkeypatch.setattr(headroom, "check_runtime", lambda *a, **k: None)
    elif stage == "credit_period":
        monkeypatch.setattr(headroom, "check_plan", lambda *a, **k: None)
        monkeypatch.setattr(
            host_admission, "check_credit",
            lambda *a, **k: (_ for _ in ()).throw(
                host_admission.Refused("❌ dispatch refused: CREDIT_PERIOD_MODEL_REFUSED: lane codex:b", 2),
            ),
        )
        monkeypatch.setattr(headroom, "check_runtime", lambda *a, **k: None)
    elif stage == "rate_limited":
        monkeypatch.setattr(headroom, "check_plan", lambda *a, **k: None)
        monkeypatch.setattr(host_admission, "check_credit", lambda *a, **k: None)
        monkeypatch.setattr(
            headroom, "check_runtime",
            lambda *a, **k: (_ for _ in ()).throw(
                RateLimitedError("codex", model, "rate_limited 15s ago (3 events in last 5min)"),
            ),
        )
    else:
        monkeypatch.setattr(headroom, "check_plan", lambda *a, **k: None)
        monkeypatch.setattr(host_admission, "check_credit", lambda *a, **k: None)
        monkeypatch.setattr(headroom, "check_runtime", lambda *a, **k: None)
        monkeypatch.setattr(checks, "check_review_required_checks", lambda *a, **k: None)
        monkeypatch.setattr(checks, "check_review_budget", lambda *a, **k: None)
        monkeypatch.setattr(git, "review_budget_lock", lambda *a, **k: nullcontext(None))
        monkeypatch.setattr(git, "registry_path", lambda *a, **k: None)
        monkeypatch.setattr(git, "create_worktree", lambda *a, **k: None)
        monkeypatch.setattr(host_admission, "reserve", lambda *a, **k: nullcontext(None))
        monkeypatch.setattr(
            worker, "start",
            lambda *a, **k: (_ for _ in ()).throw(
                admission.LaunchRefused(
                    "Popen failed: OSError: /home/ops/.secret",
                    {"status": "failed", "error": "worker_spawn_failed: /home/ops/.secret"},
                ),
            ),
        )

    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": NONCE, "pr": 17, "head": HEAD,
        "repo": "machinery", "branch": BRANCH, "agent": "codex", "model": model,
        "effort": "high", "profile": "infra", "risk": "medium",
    }
    code = peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief."))
    raw_out = capsys.readouterr().out
    assert code == 3
    assert json.loads(raw_out) == expected
    for forbidden in ("codex:b", "/home/", ".secret"):
        assert forbidden not in raw_out


def test_a_relayed_review_waits_for_capacity_and_its_writer_can_follow_it(authority, full_host, tmp_path, monkeypatch, capsys):
    """Defect class (#3325): a placed writer's review is refused while the host is busy, so the writer
    needs its own retry loop; or it is queued, and the writer's wait says that the review is not its own."""
    from lu_machinery.dispatcher import queue, store
    from lu_machinery.dispatcher.types import StartRefusal

    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {"key": "machinery", "github": REPO}))
    monkeypatch.setattr(peer_relay, "_configure_authority_host_context", lambda _code: None)
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)

    def dispatch(args, submission):
        submission.bind(args, args.agent, "machinery", args.task_id, args.prompt.encode())
        submission.refused(full_host, StartRefusal.CAPACITY, full_host.refusal_reason)
        raise full_host

    monkeypatch.setattr(cli, "_dispatch", dispatch)

    def serve(verb, **fields):
        code = peer_relay.serve("test-peer", json.dumps({"verb": verb, "task": TASK, "nonce": NONCE, **fields}),
                                io.BytesIO(b"Review brief."))
        return code, capsys.readouterr().out

    review = {"pr": 17, "head": HEAD, "repo": "machinery", "branch": BRANCH, "agent": "codex", "model": "gpt-6.2-sol",
              "effort": "high", "profile": "code", "risk": "medium"}
    # Someone else's queued review with the same brief and target is not this writer's to follow.
    brief = b"Review brief."
    other = queue.submission(argv := ["dispatch", "--mode=read-only", "--worktree", "--require-review-verdict",
                                      "--repo=machinery", "--pr=17", f"--pinned-head={HEAD}", f"--branch={BRANCH}",
                                      "--agent=codex", "--model=gpt-6.2-sol", "--review-profile=code", "--task-id=elsewhere",
                                      "--prompt=Review brief."])
    other.bind(cli.build_parser().parse_args(argv), "codex", "machinery", "elsewhere", brief)
    with pytest.raises(queue.Queued):
        other.refused(full_host, StartRefusal.CAPACITY, full_host.refusal_reason)
    code, out = serve("review-dispatch", **review, review_task="elsewhere")
    assert (code, json.loads(out)) == (3, {"error": "task_id_queued", "content_included": False})

    code, out = serve("review-dispatch", **review, review_task="review", no_queue=True)
    assert code == 3 and [ticket["task_id"] for ticket in queue.tickets()] == ["elsewhere"]
    code, out = serve("review-dispatch", **review, review_task="review")
    assert code == 0
    task, run = out.split()
    assert serve("review-dispatch", **review, review_task="retry") == (0, f"{task}\n{run}\n")  # a repeat joins its own
    code, out = serve("review-wait", review_task=task, review_nonce=run)
    assert (code, json.loads(out)["status"], json.loads(out)["limits"]) == (124, "queued", ["load"])

    ticket = queue._find(task, run)
    queue._save({**ticket, "limits": ["load", "/private/settings.json", 7]})  # only codes cross to the peer
    assert json.loads(serve("review-wait", review_task=task, review_nonce=run)[1])["limits"] == ["load"]
    queue._save({**ticket, "writer_run": "f" * 32})
    code, out = serve("review-wait", review_task=task, review_nonce=run)
    assert (code, json.loads(out)["error"]) == (3, "relay_review_child_not_owned")

    queue._save(ticket)
    queue.cancel(task)  # any end in the queue: its record names no parent run
    code, out = serve("review-wait", review_task=task, review_nonce=run)
    assert (code, json.loads(out)["status"]) == (1, "cancelled")
    # A start that failed in the queue frees its ID. Used again, the first run's end stays readable under its own nonce.
    code, out = serve("review-dispatch", **review, review_task="again")
    lost = out.split()[1]
    queue._save({**queue._find("again", lost), "refusal_reason": "host_capacity"})  # what its last try ran into
    with monkeypatch.context() as gone:
        gone.setattr(queue, "_alive", lambda _ticket: False)
        code, out = serve("review-wait", review_task="again", review_nonce=lost)
    assert (code, json.loads(out)["refusal_reason"]) == (1, "queue_waiter_lost")
    code, out = serve("review-dispatch", **review, review_task="again")
    assert code == 0 and out.split()[1] != lost and store.read("again", missing_ok=True) is None
    code, out = serve("review-wait", review_task="again", review_nonce=lost)
    assert (code, json.loads(out)["status"], json.loads(out)["run_nonce"]) == (1, "failed", lost)


@pytest.mark.parametrize("detail, reason", [
    ("dispatcher: worktree_add_failed: /home/fixture/tree", "worktree_add_failed"), ("no such file", "setup_refusal")])
def test_a_writer_sees_that_its_review_failed_before_its_worker_started(
    authority, tmp_path, monkeypatch, capsys, detail, reason,
):
    """Defect class (#3325): the checkout of a review fails after its hold, and its writer hears that the review is
    not its own."""
    from lu_machinery.dispatcher import store
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration import dispatch_admission

    (tree := tmp_path / "partial-tree").mkdir()
    owner = dispatch_admission.new_admission_hold(CHILD_NONCE)
    hold = {"schema_version": 2, "task_id": "review", "run_nonce": CHILD_NONCE, "status": "spawning", "agent": "codex",
            "mode": "read-only", "repo": "machinery", "pid": None, "started_at": owner["admitted_at"], "finished_at": None,
            "admission_hold": owner, "parent_task_id": TASK, "parent_run_nonce": NONCE, "worktree_path": str(tree)}
    store._write(store.record_path("review"), hold, exclusive=True)
    store.record_admission_refusal("review", "codex", {"mode": "read-only", "repo": "machinery"}, StartRefusal.SETUP,
                                   hold=hold, detail=detail)
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE}
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"")) == 1
    out = capsys.readouterr().out
    assert (json.loads(out)["status"], json.loads(out)["refusal_reason"]) == ("failed", reason)
    assert "/home/fixture" not in out
    path = store.record_path("review")
    path.write_text(json.dumps({**json.loads(path.read_text()), "parent_run_nonce": "f" * 32}))
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"")) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_review_child_not_owned"


def _lock_is_free(path):
    with open(f"{path}.lock", "rb") as lock:  # a new descriptor, as another process has
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def test_a_writers_wait_records_the_verdict_a_dead_supervisor_left(authority, tmp_path, monkeypatch, capsys):
    """Defect class (F4 of #3469): the review is done, its supervisor died before the recorder ran, and the writer's wait
    hands over the reply an hour before the verdict; or it holds the writer's lock while GitHub answers."""
    from lu_machinery.dispatcher import store, verdict_record
    from lu_machinery.orchestration import dead_worker_state

    reply = b"finished review"
    (tmp_path / "review.result").write_bytes(reply)
    store._write(store.record_path("review"), {
        "schema_version": 2, "mode": "read-only", "require_review_verdict": True, "status": "done", "task_id": "review",
        "run_nonce": CHILD_NONCE, "parent_task_id": TASK, "parent_run_nonce": NONCE, "repository": REPO, "pr": 17,
        "review_branch": BRANCH, "pinned_head": HEAD, "result_sha256": hashlib.sha256(reply).hexdigest(),
        "verdict_record": {"state": "pending"}}, exclusive=True)
    recorded = []

    def record(review):
        recorded.append(_lock_is_free(store.record_path(TASK)))
        return "recorded", "the recorder's receipt"

    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _record: False)
    monkeypatch.setattr(verdict_record, "_record", record)
    monkeypatch.setattr(verdict_record, "_tell", lambda _record: "message")
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE,
               "timeout": 1}
    for _look in range(2):
        assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO()) == 0
        assert json.loads(capsys.readouterr().out)["result"] == reply.decode()
    assert recorded == [True] and store.read("review")["verdict_record"]["state"] == "recorded"


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_review_can_start_while_its_writer_waits_for_it(authority, monkeypatch, capsys, status):
    """Defect class (F1 of #3348): the wait holds the writer's lock, which a queued review needs to start, so the wait
    itself keeps the review out until the time is over. A wait for a running one keeps out the writer's other review."""
    from lu_machinery.dispatcher import store, worker

    review = {"task_id": "review", "run_nonce": CHILD_NONCE, "status": status, "pr": 17, "pinned_head": HEAD,
              "review_branch": BRANCH}
    monkeypatch.setattr(peer_relay, "_queued_review", lambda *_a: dict(review) if review["status"] == "queued" else None)
    monkeypatch.setattr(peer_relay, "_review_child", lambda *_a: (dict(review), True))
    waits = []

    def wait(task, nonce, timeout):
        waits.append((task, nonce, timeout, _lock_is_free(store.record_path(TASK))))
        review["status"] = "running"  # it started during the wait
        return dict(review), 124

    monkeypatch.setattr(worker, "wait", wait)
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE}
    assert peer_relay.serve("test-peer", json.dumps({**request, "timeout": 10}), io.BytesIO(b"")) == 124
    assert json.loads(capsys.readouterr().out)["status"] == "running"
    assert waits == [("review", CHILD_NONCE, 10, True)]  # one wait, one time limit
    # Without a limit it answers at once: a wait of 0 would have no end.
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"")) == 124 and len(waits) == 1
    # Another run of the writer gets the refusal, not a wait.
    other = {**request, "nonce": "f" * 32, "timeout": 10}
    assert peer_relay.serve("test-peer", json.dumps(other), io.BytesIO(b"")) == 3 and len(waits) == 1


def test_a_writer_that_ends_during_its_wait_gets_no_reply(authority, tmp_path, monkeypatch, capsys):
    """Defect class (F1 of #3348): the check before the wait stands for the reply after it, which then goes to a run that
    has ended."""
    from lu_machinery.dispatcher import store, worker

    child = {"task_id": "review", "run_nonce": CHILD_NONCE, "status": "running"}
    monkeypatch.setattr(peer_relay, "_queued_review", lambda *_a: None)
    monkeypatch.setattr(peer_relay, "_review_child", lambda *_a: (child, True))

    def wait(*_a):
        path = store.record_path(TASK)
        path.write_text(json.dumps({**json.loads(path.read_text()), "status": "done"}))
        return child, 124

    monkeypatch.setattr(worker, "wait", wait)
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE}
    assert peer_relay.serve("test-peer", json.dumps({**request, "timeout": 10}), io.BytesIO(b"")) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_task_not_placed_here"


def test_an_error_during_the_wait_tells_the_peer_nothing_of_main(authority, monkeypatch, capsys):
    """Defect class (#3325): the wait settles a dead review with Git, outside the relay's error handler, and a failed
    command sends the peer a traceback with paths of main."""
    from lu_machinery.dispatcher import worker

    child = {"task_id": "review", "run_nonce": CHILD_NONCE, "status": "running", "pr": 17, "pinned_head": HEAD,
             "review_branch": BRANCH}
    monkeypatch.setattr(peer_relay, "_queued_review", lambda *_a: None)
    monkeypatch.setattr(peer_relay, "_review_child", lambda *_a: (child, True))

    def wait(*_a):
        raise subprocess.TimeoutExpired(["git", "-C", "/home/fixture"], 1)

    monkeypatch.setattr(worker, "wait", wait)
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE}
    peer_relay.serve("test-peer", json.dumps({**request, "timeout": 10}), io.BytesIO(b""))
    answer = capsys.readouterr()
    assert isinstance(json.loads(answer.out), dict) and "/home/fixture" not in answer.out + answer.err


@pytest.mark.parametrize("message, code", [
    ("task id already exists; choose a new task id", "task_id_exists"),
    ("task_id_queued: task id already queued for another job; choose a new task id", "task_id_queued"),
    ("task_id_relaunch_refused: its tree /home/fixture/tree is still there", "task_id_relaunch_refused"),
])
def test_a_writer_hears_that_its_task_id_is_taken(authority, full_host, tmp_path, monkeypatch, capsys, message, code):
    """Defect class (F8 of #3348): the id is taken while main checks, and the writer hears "no capacity" and tries the
    same id again."""
    from lu_machinery.dispatcher import queue
    from lu_machinery.dispatcher.types import StartRefusal

    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {"key": "machinery", "github": REPO}))
    monkeypatch.setattr(peer_relay, "_configure_authority_host_context", lambda _code: None)
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)

    def dispatch(args, submission):
        submission.bind(args, args.agent, "machinery", args.task_id, args.prompt.encode())
        monkeypatch.setattr(submission, "_enqueue", lambda _ticket: (_ for _ in ()).throw(queue.Conflict(message)))
        submission.refused(full_host, StartRefusal.CAPACITY, full_host.refusal_reason)

    monkeypatch.setattr(cli, "_dispatch", dispatch)
    request = {"verb": "review-dispatch", "task": TASK, "nonce": NONCE, "pr": 17, "head": HEAD, "repo": "machinery",
               "branch": BRANCH, "agent": "codex", "model": "gpt-6.2-sol", "effort": "high", "profile": "code",
               "risk": "medium", "review_task": "review"}
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"Review brief.")) == 3
    assert json.loads(capsys.readouterr().out) == {"error": code, "content_included": False}


@pytest.mark.parametrize("failure, reason", [
    ({"error": "worker_spawn_failed: /home/fixture/python"}, "worker_spawn_failed"),
    ({"error": "/home/fixture/python", "returncode_reason": "dispatch_isolation_failed"}, "dispatch_isolation_failed"),
    (None, "spawn_setup_failed"),
], ids=["named in the error", "named beside it", "any other error"])
def test_a_writer_sees_why_the_supervisor_of_its_review_never_ran(authority, monkeypatch, capsys, failure, reason):
    """Defect class (F7 of #3348): the launch fails once the prompt is written, and the writer hears "failed" without
    the recorded reason."""
    from lu_machinery.dispatcher import admission, store, worker

    record = {"schema_version": 2, "task_id": "review", "run_nonce": CHILD_NONCE, "status": "spawning", "agent": "codex",
              "mode": "read-only", "repo": "machinery", "repository": REPO, "pid": None, "started_at": store.now(),
              "prompt_file": str(store.record_path("review").with_suffix(".prompt")), "require_review_verdict": True,
              "review_branch": BRANCH, "pr": 17, "pinned_head": HEAD, "parent_task_id": TASK, "parent_run_nonce": NONCE}
    path = store.record_path("review")
    store._write(path, record, exclusive=True)
    exc = OSError("/home/fixture") if failure is None else admission.LaunchRefused("no", {"status": "failed", **failure})
    worker._record_failed_launch(path, SimpleNamespace(task_id="review"), record, exc)
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE}
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"")) == 1
    out = capsys.readouterr().out
    assert (json.loads(out)["status"], json.loads(out)["refusal_reason"]) == ("failed", reason)
    assert "/home/fixture" not in out


@pytest.mark.parametrize("ended_by", ["observer", "admission", "an error without a code"])
def test_a_writer_hears_a_code_when_the_supervisor_of_its_review_dies_first(authority, monkeypatch, capsys, ended_by):
    """Defect class (F7 of #3348): the supervisor is gone before its provider ran, no one recorded a code for that, and
    the writer hears "crashed" with an empty reason."""
    from lu_machinery.dispatcher import host_admission, store, worker
    from lu_machinery.orchestration import dead_worker_state

    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    record = {"schema_version": 2, "task_id": "review", "run_nonce": CHILD_NONCE, "status": "running", "agent": "codex",
              "mode": "read-only", "repo": "machinery", "repository": REPO, "pid": 2**30, "process_start": None,
              "started_at": store.now(), "prompt_file": str(store.record_path("review").with_suffix(".prompt")),
              "require_review_verdict": True, "review_branch": BRANCH, "pr": 17, "pinned_head": HEAD,
              "parent_task_id": TASK, "parent_run_nonce": NONCE}
    store._write(path := store.record_path("review"), record, exclusive=True)
    if ended_by == "observer":
        monkeypatch.setattr(git, "snapshot_delivery", lambda *_a: {})
        monkeypatch.setattr(worker, "_spec", lambda *_a: SimpleNamespace(worktree=None))
        monkeypatch.setattr(worker.change_audit, "settle", lambda *_a, **_k: None)
        monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_k: None)
        worker._observe(dict(record, process_start="gone"))
    elif ended_by == "admission":
        assert host_admission.heal_dead(path, record)
    else:
        store._write(path, {**record, "status": "failed", "error": "OSError: /home/fixture", "finished_at": store.now()})
    request = {"verb": "review-wait", "task": TASK, "nonce": NONCE, "review_task": "review", "review_nonce": CHILD_NONCE}
    assert peer_relay.serve("test-peer", json.dumps(request), io.BytesIO(b"")) == 1
    out = capsys.readouterr().out
    assert "/home/fixture" not in out and (json.loads(out)["status"], json.loads(out)["refusal_reason"]) == (
        ("failed", "provider_start_not_recorded") if ended_by.startswith("an error") else ("crashed", "worker_process_dead"))


@pytest.mark.parametrize("parent, run, answered_by", [
    (TASK, "e" * 32, "here"), (TASK, "f" * 32, "main"), ("unrelated-writer", "e" * 32, "main"), (None, "e" * 32, "main"),
    (None, None, "main"),
])
def test_a_placed_worker_waits_for_its_own_child_where_the_child_runs(
    tmp_path, monkeypatch, capsys, parent, run, answered_by,
):
    """Defect class (#3193): main was asked for a task that a placed worker dispatched on its own server, and refused
    it as unknown. The worker also gets that child's sealed reply. Main still answers for every other run, such as a
    relayed review with the same task ID."""
    scope = {"task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write", "repository": REPO}
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.delenv("LU_INBOX_WORKER", raising=False)
    monkeypatch.setattr(peer_relay, "task_scope", lambda alias, task, **_: dict(scope))
    (tmp_path / f"{TASK}.json").write_text(json.dumps({  # another run, dispatched on this server under the same ID
        **scope, "schema_version": 2, "run_nonce": "c" * 32, "status": "done", "repository_id": REPO,
    }), encoding="utf-8")
    linkage = cli._parent_linkage("child")
    assert linkage == {"parent_task_id": TASK, "parent_run_nonce": NONCE}
    if parent is not None:
        (tmp_path / "child.result").write_bytes(b"sealed reply")
        (tmp_path / "child.json").write_text(json.dumps({
            **linkage, "parent_task_id": parent, "schema_version": 2, "task_id": "child", "run_nonce": "e" * 32,
            "status": "done", "mode": "read-only", "repository": REPO, "repository_id": REPO,
            "result_sha256": hashlib.sha256(b"sealed reply").hexdigest(),
        }), encoding="utf-8")
    relayed = []
    monkeypatch.setattr(peer_relay, "print_review_call", lambda verb, request, **kw: relayed.append(
        (request["review_task"], request["review_nonce"])) or 0)
    assert cli.main(["wait", "child", *(["--run-nonce", run] if run else []), "--reply"]) == 0
    if answered_by == "main":
        assert relayed == [("child", run)]
        return
    assert relayed == [] and json.loads(capsys.readouterr().out)["result"] == "sealed reply"
    scope["run_nonce"] = "d" * 32  # a later run of the parent does not own this child
    assert cli.main(["wait", "child", "--run-nonce", run, "--reply"]) == 0
    assert json.loads(capsys.readouterr().out)["result_unavailable"] == "parent_run_mismatch"


def _hand(second_pr, number, successor):
    """Main's ledger as an accepted or moved handoff leaves it."""
    path = pr_ownership.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with pr_ownership.locked(path) as data:
        data["handoffs"][pr_ownership.pr_key(REPO, number)] = {
            "successor": successor, "predecessor": "old-holder", "accepted_at": "2026-12-23T20:00:00+00:00",
            "head": HEAD, "custody": [], "rerun_allowance": "unspent",
        }


@pytest.fixture
def foreign_pr(coordinator_review, second_pr, tmp_path, monkeypatch):
    """Another agent's open PR, with its commits and the review that agent ordered; main gave the PR to this task."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    (tmp_path / "tasks").mkdir()
    (tmp_path / f"{TASK}.json").rename(tmp_path / "tasks" / f"{TASK}.json")
    second_pr.tasks = tmp_path / "tasks"
    second_pr.pr.update(number=19, headRefName="claude/old-holder")
    second_pr.commits[:] = [_commit("Change\n\nX-Agent: claude/old-holder")]
    coordinator_review.write(parent_task_id="old-holder", parent_run_nonce="f" * 32)
    _hand(second_pr, 19, TASK)
    return SimpleNamespace(**vars(coordinator_review), tasks=second_pr.tasks, launched=second_pr.launched)


def test_the_ledgers_owner_finishes_anothers_pr_on_its_own_branch(foreign_pr, monkeypatch, capsys):
    """Defect class (#3414): a task that owns another agent's PR by main's ledger is refused for the PR's branch name."""
    code, reply = _serve(capsys, "review-wait", **ORDERED, review_nonce="e" * 32)
    assert code == 0 and reply["result"] == "VERDICT: CHANGES_REQUESTED\n"
    assert _serve(capsys, "review-record", **ORDERED, pr=19) == (0, None)
    assert _serve(capsys, "review-finding", **ORDERED, pr=19, finding="F1", label="wrong") == (0, None)
    monkeypatch.setattr(cli, "_dispatch", lambda args, _submission=None: foreign_pr.launched.append(args.pr) or 0)
    assert _serve(capsys, "review-dispatch", pr=19, head=HEAD, repo="machinery", branch="claude/old-holder", agent="agy",
                  model="gemini-4-neon-high", effort="high", profile="infra", risk="critical") == (0, None)
    assert foreign_pr.launched == [19]


@pytest.mark.parametrize("branch", [BRANCH, f"{BRANCH}-2"])
@pytest.mark.parametrize(("verb", "fields"), [
    ("review-record", {}), ("review-finding", {"label": "fixed"}), ("review-budget", {"head": HEAD}),
])
def test_the_old_holder_cannot_act_on_a_pr_that_moved(foreign_pr, capsys, branch, verb, fields):
    """Defect class (#3414): two writers at once, because the old holder keeps its recorded branch or own review."""
    foreign_pr.pr.update(number=17, headRefName=branch)
    foreign_pr.write(parent_task_id=TASK, parent_run_nonce=NONCE)
    _hand(foreign_pr, 17, "new-holder")
    request = {**fields, "pr": 17} if verb == "review-budget" else {**ORDERED, **fields}
    assert _serve(capsys, verb, **request)[1]["error"] == "relay_review_branch_mismatch"
    assert not foreign_pr.calls


@pytest.mark.parametrize(("moved", "refused"), [("new-holder", True), (TASK, False)])
def test_a_queued_review_starts_only_for_the_prs_owner(foreign_pr, moved, refused):
    """Defect class (#3414): the old holder's waiting review starts after its PR moved, and spends the new owner's round."""
    foreign_pr.pr.update(number=17, headRefName=BRANCH)
    _hand(foreign_pr, 17, moved)
    ticket = {"submitter": TASK, "writer_run": NONCE, "branch": BRANCH, "pr": 17, "pinned_head": HEAD}
    if refused:
        with pytest.raises(ValueError, match="queued_review_not_owned"):
            peer_relay.check_queued_writer(ticket)
    else:
        peer_relay.check_queued_writer(ticket)


def test_each_seat_of_a_two_family_change_can_name_the_other_familys_author(second_pr, capsys):
    """Defect class (#3414): the owner of a change with two author families cannot start its own family's seat."""
    code, reply = _serve(capsys, "review-dispatch", pr=18, head=HEAD, repo="machinery", branch=f"{BRANCH}-2", agent="codex",
                         model="gpt-6.2-sol", author_model="claude-opus-5-6", effort="high", profile="infra", risk="critical")
    assert (code, reply) == (0, None)
    assert second_pr.launched == [(f"{BRANCH}-2", HEAD, 18, "claude-opus-5-6")]
