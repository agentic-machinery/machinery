"""Placed writers use the authority's task store and PR ledger across separate checkouts."""

import hashlib
import io
import json
import logging
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lu_machinery.dispatcher import cli, git, ownership, path_grants, placement, store
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.orchestration import fleet_repos, pr_ownership
from lu_machinery.review import record_cf_verdict as recorder
from tests.dispatcher.conftest import run_git
from tests.host_context.conftest import build_host_layout

TASK = "placed-successor"
NONCE = "a" * 32
REPO = "agentic-machinery/machinery"
BRANCH = "topic"


@pytest.fixture
def placed(tmp_path, monkeypatch):
    """Run both ends of the wire with distinct task directories, replacing only transport and forge."""
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    tasks = tmp_path / "authority" / "tasks"
    tasks.mkdir(parents=True)
    root = tmp_path / "checkout"
    root.mkdir()
    run_git(root, "init", "--template=", "-b", "main")
    path = tasks / f"{TASK}.json"
    path.write_text(json.dumps({
        "schema_version": 2, "task_id": TASK, "run_nonce": NONCE, "status": "running",
        "placement": {"server": "peer"}, "mode": "workspace-write", "repo": "machinery", "repository": REPO, "repository_id": REPO,
        "worktree_path": str(root), "publish_branch": BRANCH, "worktree_branch": "codex/successor",
        "agent": "codex", "model": "gpt-6.3-astra", "owned_paths": ["original.py"],
    }))
    pr = {"number": 17, "headRefOid": "b" * 40, "headRefName": BRANCH, "state": "OPEN", "isCrossRepository": False, "statusCheckRollup": []}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **kw: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda key: SimpleNamespace(active_github=REPO))
    monkeypatch.setattr(git, "resolve_repo", lambda key: (root, {}))
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv("LU_PLACED_LAUNCH", f"{TASK}:{placement.run_hash(TASK, NONCE)}:1")
    monkeypatch.setenv(peer_relay.RELAY_ENV, "test-authority")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "peer" / "tasks"))
    monkeypatch.setattr(peer_relay, "placed_head", lambda: "b" * 40)

    def ssh(alias, request, body):
        assert alias == "test-authority"
        with monkeypatch.context() as host, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            host.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
            host.delenv(ownership.TASK_ID_ENV)
            host.delenv(peer_relay.RELAY_ENV)
            host.setenv("LU_TASKS_DIR", str(tasks))
            code = peer_relay.serve("peer", json.dumps(request), io.BytesIO((body or "").encode()))
        return subprocess.CompletedProcess([], code, out.getvalue().encode(), err.getvalue().encode())

    monkeypatch.setattr(peer_relay, "_ssh", ssh)
    return SimpleNamespace(tasks=tasks, path=path, root=root, pr=pr)


def test_placed_status_sees_grant_after_launch_and_rejects_stale_run(placed, monkeypatch, capsys):
    """A launch snapshot cannot show a later grant, and a different run's grant cannot authorize a path."""
    args = ["status", TASK, "--run-nonce", NONCE]
    assert cli.main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert before["status"] == "running" and before["owned_path_grants"] == []
    with monkeypatch.context() as coordinator:
        coordinator.delenv(ownership.TASK_ID_ENV)
        coordinator.setenv("LU_TASKS_DIR", str(placed.tasks))
        grant = store.grant_paths(TASK, NONCE, ["extra.py"], "test reason", "test approval")
    assert cli.main(args) == 0
    after = json.loads(capsys.readouterr().out)
    assert after["owned_path_grants"][0]["grant_id"] == grant["grant_id"]
    assert ownership.effective_scope(after) == ["original.py", "extra.py"]
    assert "worktree_path" not in after
    assert cli.main([*args[:-1], "d" * 32]) != 0
    assert grant["grant_id"] not in capsys.readouterr().out
    assert cli.main(["status", "other-task"]) != 0
    capsys.readouterr()
    with monkeypatch.context() as stale:
        stale.setenv("LU_PLACED_LAUNCH", f"{TASK}:{placement.run_hash(TASK, 'd' * 32)}:1")
        assert cli.main(["status", TASK]) != 0
        assert grant["grant_id"] not in capsys.readouterr().out
    placed.path.write_text(json.dumps({**json.loads(placed.path.read_text()), "settling_at": "now"}))
    assert cli.main(["status", TASK]) != 0
    assert grant["grant_id"] not in capsys.readouterr().out


def test_grant_of_a_path_only_main_leaves_out_reaches_the_peer_hook(placed, monkeypatch, capsys, tmp_path):
    """Defect class: main's sparse rules refuse a grant for a file the placed checkout has, or the peer's
    owned-path hook does not see the grant (or lets an ungranted sibling through)."""
    run_git(placed.root, "sparse-checkout", "set", "--no-cone", "/*", "!/data/")
    checkout = tmp_path / "peer-checkout"
    run_git(tmp_path, "init", "--template=", "-b", "main", str(checkout))
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(checkout))
    (checkout / "data").mkdir()

    def staged(name):
        (checkout / name).write_text("edited on the peer\n")
        run_git(checkout, "add", name)
        code = ownership.main(["--worktree", str(checkout), "staged"])
        return code, capsys.readouterr().err

    def grant(path):
        with monkeypatch.context() as coordinator:
            coordinator.delenv(ownership.TASK_ID_ENV)
            coordinator.setenv("LU_TASKS_DIR", str(placed.tasks))
            return store.grant_paths(TASK, NONCE, [path], "test reason", "test approval")

    assert staged("data/new.json")[0] == 1
    assert grant("data/new.json")["effective_scope"] == ["original.py", "data/new.json"]
    assert staged("data/new.json") == (0, "")
    code, refusal = staged("data/other.json")
    assert code == 1 and "  - data/other.json\n" in refusal and "  - data/new.json\n" not in refusal
    # A task on main keeps its own checkout's sparse refusal, whatever its placement record looks like.
    record = json.loads(placed.path.read_text())
    for own in ({"server": placement.MAIN}, None, {}):
        placed.path.write_text(json.dumps({**record, "placement": own}))
        with pytest.raises(ValueError, match="sparse-excluded"):
            grant("data/late.json")


def test_placed_task_gets_a_listed_path_from_main_and_nothing_else(placed, monkeypatch, capsys):
    """Defect class: a placed request is granted on the peer, for another run, or past main's rule (#3322)."""
    listed = "tests/api/test_news.py"
    for name, text in ((listed, ""), ("lu_machinery/ci/pr-affected-guards.txt", "")):
        (placed.root / name).parent.mkdir(parents=True, exist_ok=True)
        (placed.root / name).write_text(text)
    run_git(placed.root, "add", "-A")
    run_git(placed.root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "base")
    run_git(placed.root, "update-ref", "refs/remotes/origin/HEAD", "HEAD")
    monkeypatch.setattr(git, "resolve_repo", lambda key: (placed.root, {"github": REPO}))

    def ask(path, task=TASK, nonce=NONCE):
        code = cli.main(["request-paths", task, "--run-nonce", nonce, "--owned-path", path, "--reason", "Pins it"])
        return code, capsys.readouterr().out

    before = placed.path.read_bytes()
    assert ask(listed, task="other-task")[0] == 2
    assert json.loads(ask(listed, nonce="d" * 32)[1])["error"] == "relay_task_run_mismatch"
    code, refusal = ask("lu_machinery/dispatcher/store.py")
    assert code == 3 and json.loads(refusal) == {
        "error": "path_grant_needs_coordinator", "content_included": False, "reason": "not_on_the_allowlist",
        "next": path_grants.Refused("not_on_the_allowlist").next_step}
    assert ask("tests/../x.py")[0] == 2
    # Main's worktree has a plain file there; in the checkout the worker edits it is a link (#2950).
    link = Path(os.environ[ownership.PLACED_WORKTREE_ENV]) / listed
    link.parent.mkdir(parents=True)
    link.symlink_to("conftest.py")
    assert ask(listed)[0] == 2
    link.unlink()
    assert placed.path.read_bytes() == before
    code, receipt = ask(listed)
    assert code == 0 and str(placed.root) not in receipt
    assert json.loads(receipt)["effective_scope"] == ["original.py", listed]
    [grant] = json.loads(placed.path.read_text())["owned_path_grants"]
    assert grant["automatic"] and grant["rules"] == {listed: "python-tests"}
    assert cli.main(["status", TASK]) == 0
    assert ownership.effective_scope(json.loads(capsys.readouterr().out)) == ["original.py", listed]
    placed.path.write_text(json.dumps({**json.loads(before), "orchestrator": {"stream": "epic:1"}}))
    assert json.loads(ask(listed)[1])["error"] == "relay_turn_writer_refused"


def test_path_request_works_from_a_bare_ssh_command_and_tells_the_peer_nothing_else(tmp_path):
    """Defect class: main's roots are unset under sshd, or a scan warning sends its paths and task names (#3322)."""
    layout = build_host_layout(tmp_path)
    layout.data["runtime"].update(python=sys.executable, lu_machinery=version("lu-machinery"))
    layout.data["products"]["public"]["python"] = sys.executable
    layout.write()
    root, listed = Path(layout.data["repos"]["public"]), "site/tests/unit/plural.test.ts"
    for name in (listed, "scripts/ci/pr-affected-guards.txt"):
        (root / name).parent.mkdir(parents=True)
        (root / name).write_text("")
    run_git(root, "add", "-A")
    run_git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "base")
    run_git(root, "update-ref", "refs/remotes/origin/HEAD", "HEAD")
    tasks = Path(layout.data["state_root"]) / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "other-task.review-state.json").write_text("{}")
    (tasks / f"{TASK}.json").write_text(json.dumps({
        "schema_version": 2, "task_id": TASK, "run_nonce": NONCE, "status": "running", "mode": "workspace-write",
        "placement": {"server": "peer"}, "repo": "public", "worktree_path": str(root), "owned_paths": ["a.py"],
    }))
    request = {"verb": "request-paths", "task": TASK, "nonce": NONCE, "paths": [listed], "reason": "Pins it"}
    bare = {"PATH": os.defpath, "HOME": str(tmp_path), **layout.env}
    with (patch.dict(os.environ, bare, clear=True), patch.object(logging.getLogger(), "handlers", []),
          redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
        code = peer_relay.serve("peer", json.dumps(request), io.BytesIO())
    assert (code, err.getvalue()) == (0, ""), out.getvalue()
    assert json.loads(out.getvalue())["grant"]["rules"] == {listed: "site-unit-tests"}
    assert str(tmp_path) not in out.getvalue() and "other-task" not in out.getvalue()


@pytest.mark.parametrize("bad", ["../escape", "tests/../escape", "/absolute", "tests/line\nfeed", "tests/zero\u200bwidth"])
def test_placed_task_keeps_every_literal_path_refusal(placed, monkeypatch, bad):
    """Defect class: accepting a placed task's paths without main's sparse rules also drops the path checks."""
    before = placed.path.read_bytes()
    monkeypatch.delenv(ownership.TASK_ID_ENV)
    monkeypatch.setenv("LU_TASKS_DIR", str(placed.tasks))
    with pytest.raises(ValueError, match="literal repository-relative"):
        store.grant_paths(TASK, NONCE, ["valid.py", bad], "test reason", "test approval")
    assert placed.path.read_bytes() == before


@pytest.mark.parametrize("defect", [None, "moved", "wrong-branch", "no-binding", "dead", "other-owner", "fork"])
def test_takeover_checks_the_live_successor_and_persists_only_on_authority(placed, monkeypatch, capsys, defect):
    """Peer-local liveness loses a valid successor, while trusting the peer could displace a live owner."""
    monkeypatch.setattr(pr_ownership, "_rerun_allowance", lambda *args: "unspent")
    monkeypatch.setattr(pr_ownership, "liveness", lambda row: bool(row) and defect != "dead")
    if defect == "moved":
        placed.pr["headRefOid"] = "c" * 40
    if defect == "wrong-branch":
        placed.pr["headRefName"] = "another"
    if defect == "fork":
        placed.pr["isCrossRepository"] = True
    if defect == "no-binding":
        record = json.loads(placed.path.read_text())
        record["worktree_branch"] = record.pop("publish_branch")
        placed.path.write_text(json.dumps(record))
    if defect == "other-owner":
        owner = {**json.loads(placed.path.read_text()), "task_id": "owner", "worktree_branch": BRANCH}
        (placed.tasks / "owner.json").write_text(json.dumps(owner))
    code = pr_ownership.main(["accept", "--repo", REPO, "--pr", "17"])
    result = json.loads(capsys.readouterr().out)
    handoffs = pr_ownership.load(placed.tasks.parent / "pr_ownership" / "state.json")["handoffs"]
    assert not pr_ownership.state_path().exists()
    if defect:
        assert code != 0 and not handoffs
        assert result["error"] == {
            "moved": "relay_review_head_moved", "wrong-branch": "relay_review_branch_mismatch",
            "no-binding": "publish_branch_required", "fork": "relay_review_cross_repository",
            "dead": "relay_pr_ownership_refused", "other-owner": "relay_pr_ownership_refused",
        }[defect]
    else:
        assert code == 0 and result["accepted"]
        receipt = handoffs[pr_ownership.pr_key(REPO, 17)]
        assert receipt["successor"] == TASK and receipt["head"] == placed.pr["headRefOid"]


def test_a_moved_pr_reaches_the_placed_task_with_its_files_branch_and_history(placed, monkeypatch, capsys):
    """Defect class (#3414): the task a coordinator gave a PR to is refused on the peer: another branch in its dispatch,
    files outside its paths, or the last holder's commits counted as its own."""
    from lu_machinery.orchestration.integration_sweep import GitHubAdapter

    monkeypatch.setattr(pr_ownership, "_rerun_allowance", lambda *args: "unspent")
    monkeypatch.setattr(pr_ownership, "liveness", lambda row: bool(row) and row["status"] == "running")
    monkeypatch.setattr(GitHubAdapter, "pr_files", lambda self, repo, number: ["theirs.py"])
    record = json.loads(placed.path.read_text())
    del record["publish_branch"]
    placed.path.write_text(json.dumps(record))
    accept = ["accept", "--repo", REPO, "--pr", "17"]
    assert pr_ownership.main(accept) != 0
    move = ["move", "--repo", REPO, "--pr", "17", "--to", TASK, "--reason", "holder ended"]
    assert pr_ownership.main(move) == 1  # the peer's worker cannot give the order
    with monkeypatch.context() as coordinator:
        for name in (ownership.TASK_ID_ENV, ownership.PLACED_WORKTREE_ENV, peer_relay.RELAY_ENV):
            coordinator.delenv(name)
        coordinator.setenv("LU_TASKS_DIR", str(placed.tasks))
        capsys.readouterr()
        assert pr_ownership.main(move) == 0, capsys.readouterr().out
        main_record = {**store.read(TASK), "worktree_branch": "codex/successor"}
        assert git._delivery_refs(main_record) == ["refs/heads/codex/successor", f"refs/heads/{BRANCH}"]
    assert pr_ownership.main(accept) == 0
    scope = ownership._load_record(TASK)
    assert ownership.effective_scope(scope) == ["original.py", "theirs.py"]
    assert ownership.inherited_heads(scope) == ["b" * 40]


@pytest.fixture
def scoped(placed, monkeypatch):
    """A placed task whose dispatch names no branch; ``scope`` sets what its brief put in its PR scope."""
    from lu_machinery.orchestration.integration_sweep import GitHubAdapter

    monkeypatch.setattr(pr_ownership, "_rerun_allowance", lambda *args: "unspent")
    monkeypatch.setattr(pr_ownership, "liveness", lambda row: bool(row) and row["status"] == "running")
    monkeypatch.setattr(GitHubAdapter, "pr_files", lambda self, repo, number: [f"theirs-{number}.py"])
    monkeypatch.setattr(peer_relay, "placed_head", lambda: placed.pr["headRefOid"])

    def scope(*items, **fields):
        record = {**json.loads(placed.path.read_text()), "pr_scope": list(items), **fields}
        record.pop("publish_branch", None)
        placed.path.write_text(json.dumps(record))

    def accept(number, branch="claude/holder", head=None):
        placed.pr.update(number=number, headRefName=branch, headRefOid=head or f"{number:040x}")
        return pr_ownership.main(["accept", "--repo", REPO, "--pr", str(number)])

    return SimpleNamespace(**vars(placed), scope=scope, accept=accept)


@pytest.mark.parametrize("scope", [["all"], ["21", "22", "23", "24", "25"]])
def test_one_dispatch_takes_five_foreign_prs_in_a_row(scoped, capsys, scope):
    """Defect class (#3414): a task whose card names several PRs is held to one branch and one folder."""
    scoped.scope(*scope)
    for number in range(21, 26):
        assert scoped.accept(number, f"claude/holder-{number}") == 0, capsys.readouterr().out
    record = json.loads(scoped.path.read_text())
    assert ownership.effective_scope(record) == ["original.py", *(f"theirs-{number}.py" for number in range(21, 26))]
    assert [given["branch"] for given in ownership.given_prs(record)] == [f"claude/holder-{n}" for n in range(21, 26)]
    handoffs = pr_ownership.load(scoped.tasks.parent / "pr_ownership" / "state.json")["handoffs"]
    assert {handoff["successor"] for handoff in handoffs.values()} == {TASK} and len(handoffs) == 5
    # Accepting one again, at its own newer head, must not turn its new commits into inherited ones.
    before = scoped.path.read_bytes()
    assert scoped.accept(25, "claude/holder-25", head="c" * 40) == 0
    assert scoped.path.read_bytes() == before


def test_a_scoped_task_never_takes_over_its_own_pr(scoped, capsys):
    """Defect class: accepting its own PR hides the task's work from the owned-path check and grants it files."""
    scoped.scope("all")
    assert scoped.accept(21, json.loads(scoped.path.read_text())["worktree_branch"]) == 0, capsys.readouterr().out
    assert not ownership.inherited_heads(json.loads(scoped.path.read_text()))


@pytest.mark.parametrize(("defect", "error"), [
    ("outside", "relay_review_branch_mismatch"), ("none", "relay_review_branch_mismatch"),
    ("read-only", "relay_review_parent_mismatch"), ("holder", "relay_pr_ownership_refused"),
    ("fork", "relay_review_cross_repository"),
])
def test_a_pr_scope_opens_no_other_pr(scoped, capsys, defect, error):
    """Defect class: a scope lets a task take a PR it was not given, or one another task still works on."""
    scoped.scope(*{"outside": ["2", "210"], "none": []}.get(defect, ["all"]),
                 mode="read-only" if defect == "read-only" else "workspace-write")
    if defect == "holder":
        holder = {**json.loads(scoped.path.read_text()), "task_id": "holder", "worktree_branch": "claude/holder"}
        (scoped.tasks / "holder.json").write_text(json.dumps(holder))
    scoped.pr["isCrossRepository"] = defect == "fork"
    before = scoped.path.read_bytes()
    assert scoped.accept(21) != 0
    assert json.loads(capsys.readouterr().out)["error"] == error
    assert scoped.path.read_bytes() == before
    assert not pr_ownership.load(scoped.tasks.parent / "pr_ownership" / "state.json")["handoffs"]


def test_placed_accept_never_drops_an_explicit_empty_predecessor(placed, monkeypatch):
    """An empty queue-custody argument must not silently become an ordinary ownership transfer."""
    monkeypatch.setattr(pr_ownership, "liveness", bool)
    monkeypatch.setattr(pr_ownership, "_rerun_allowance", lambda *args: "unspent")
    assert pr_ownership.main(["accept", "--repo", REPO, "--pr", "17", "--from", ""]) == 2
    assert not (placed.tasks.parent / "pr_ownership" / "state.json").exists()


def test_budget_before_resolution_fetches_only_pinned_head_without_moving_refs(placed, tmp_path, monkeypatch, capsys):
    """The peer pushed a new commit whose object is absent from the authority's otherwise related history."""
    origin = tmp_path / "origin"
    origin.mkdir()
    run_git(origin, "init", "--template=", "-b", "main")
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    run_git(origin, *identity, "commit", "--allow-empty", "-m", "Base")
    base = run_git(origin, "rev-parse", "HEAD")
    run_git(placed.root, "remote", "add", "origin", str(origin))
    run_git(placed.root, "fetch", "--no-write-fetch-head", "origin")
    run_git(origin, "switch", "-c", BRANCH)
    (origin / "original.py").write_text("value = 1\n")
    run_git(origin, "add", "original.py")
    run_git(origin, *identity, "commit", "-m", f"Change\n\nX-Agent: codex/{TASK}")
    head = run_git(origin, "rev-parse", "HEAD")
    run_git(origin, "switch", "main")
    placed.pr["headRefOid"] = head
    monkeypatch.setattr(peer_relay, "placed_head", lambda: head)
    monkeypatch.setattr(recorder, "_review_github", lambda _: SimpleNamespace(stored=REPO, active=REPO))
    monkeypatch.setattr(recorder, "_review_repository_root", lambda *_: placed.root)
    monkeypatch.setattr(recorder, "_run_json", lambda *_: dict(placed.pr))
    monkeypatch.setattr(recorder, "_pages", lambda *_: [{"sha": head}])
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda _: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda *_: [])
    monkeypatch.setattr(recorder, "_repair_round", lambda **_: None)
    refs = run_git(placed.root, "show-ref")
    assert run_git(origin, "merge-base", "main", head) == base
    with pytest.raises(subprocess.CalledProcessError):
        run_git(placed.root, "cat-file", "-e", head)
    code = recorder.budget_check_main(["--repository", REPO, "--pr", "17", "--review-profile", "ukrainian"])
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["admitted"] and result["head"] == head, result
    assert run_git(placed.root, "merge-base", "origin/main", head) == base
    assert run_git(placed.root, "show-ref") == refs
    assert not (placed.root / ".git" / "FETCH_HEAD").exists()


@pytest.mark.parametrize("profile", ["code", "infra", "ukrainian"])
def test_profile_survives_placed_dispatch_wait_and_verdict_recording(placed, monkeypatch, capsys, profile):
    """A placed review must reach the recorder with the admitted child's profile, parent and exact head."""
    task, nonce = "review-child", "e" * 32
    head = placed.pr["headRefOid"]

    def admit(args, _submission=None):
        assert args.review_profile == profile and args.pinned_head == head
        assert args.job_kind == kind
        assert args.require_review_verdict and args.review_mode == "cross_family"
        reply = b"VERDICT: APPROVE\n"
        (placed.tasks / f"{task}.json").write_text(json.dumps({
            "schema_version": 2, "task_id": task, "run_nonce": nonce, "mode": args.mode, "status": "done",
            "require_review_verdict": True, "review_profile": args.review_profile, "review_branch": args.branch,
            "pr": args.pr, "pinned_head": args.pinned_head, "repository": REPO, "parent_task_id": TASK,
            "parent_run_nonce": NONCE, "result_sha256": hashlib.sha256(reply).hexdigest(),
        }))
        (placed.tasks / f"{task}.result").write_bytes(reply)
        print(task, nonce, sep="\n")
        return 0

    def record(task_id, *, pr_number, review_mode, **kwargs):
        assert (task_id, pr_number, review_mode) == (task, 17, "cross_family")
        child, _ = recorder._task(task_id, store.tasks_dir())
        assert child["review_profile"] == profile and child["pinned_head"] == head
        return {"status": "posted"}

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    kind = "ukrainian_review" if profile == "ukrainian" else "code_review"
    monkeypatch.setattr(recorder, "record", record)
    code = cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--effort", "high", "--worktree",
        "--mode", "read-only", "--require-review-verdict", "--review-profile", profile, "--risk", "high", "--job-kind", kind,
        "--repo", "machinery", "--pr", "17", "--pinned-head", head, "--branch", BRANCH, "--prompt", "Review PR",
    ])
    assert code == 0 and capsys.readouterr().out.splitlines() == [task, nonce]
    assert cli.main(["wait", task, "--run-nonce", nonce, "--timeout", "1"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["status"] == "done" and "result" not in status
    assert cli.main(["wait", task, "--run-nonce", nonce, "--reply"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == "VERDICT: APPROVE\n"
    assert recorder.main(["--task-id", task, "--pr", "17"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "posted"


def test_review_of_a_placed_writer_names_the_run_that_wrote_the_change(placed, monkeypatch, capsys):
    """A review started for a writer on the second server lost the writer's trace, so no review time joined its run."""
    from lu_machinery.telemetry import emit

    writer = emit.mint_trace()
    placed.path.write_text(json.dumps({**json.loads(placed.path.read_text()), **writer}))
    foreign = emit.traceparent(emit.mint_trace())
    monkeypatch.setenv(emit.TRACEPARENT_ENV, foreign)  # main's own process may belong to another run
    seen = {}

    def admit(args, _submission=None):
        seen.update(cli._parent_linkage("review-child"), trace=emit.mint_trace())
        emit.join_inbound_trace(seen["trace"], os.environ)
        print("review-child", "e" * 32, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--effort", "high", "--worktree",
        "--mode", "read-only", "--require-review-verdict", "--review-profile", "code", "--risk", "high", "--job-kind", "code_review",
        "--repo", "machinery", "--pr", "17", "--pinned-head", placed.pr["headRefOid"], "--branch", BRANCH,
        "--prompt", "Review PR",
    ]) == 0
    capsys.readouterr()
    assert seen["parent_run_nonce"] == NONCE
    assert seen["review_author_span"]["span_id"] == writer["span_id"]
    assert (seen["trace"]["trace_id"], seen["trace"]["parent_span_id"]) == (writer["trace_id"], writer["span_id"])
    assert os.environ[emit.TRACEPARENT_ENV] == foreign


@pytest.mark.parametrize("kind", ["helper", "review"])
def test_a_placed_writers_helper_and_review_keep_the_wish_for_state(placed, monkeypatch, capsys, kind):
    """Defect class (#4063): the relay refuses or drops the flag, so a writer cannot close the view of its child."""
    order = b"Follow-up cap: 2.\n"
    placed.path.with_suffix(".prompt").write_bytes(order)
    placed.path.write_text(json.dumps({**json.loads(placed.path.read_text()), "prompt_sha256": store.digest(order)}))
    started = []

    def admit(args, _submission=None):
        started.append(getattr(args, "app_shows", None))
        print("child", "e" * 32, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    command = ["dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only", "--worktree",
               "--prompt", "Read this", "--app-shows", "state"]
    if kind == "review":
        command += ["--effort", "high", "--require-review-verdict", "--review-profile", "code", "--risk", "high",
                    "--repo", "machinery", "--pr", "17", "--pinned-head", placed.pr["headRefOid"], "--branch", BRANCH]
    cli.main(command)
    assert started == ["state"], capsys.readouterr()
    fields = {"agent": "claude", "model": "claude-opus-5-5", "mode": "read-only"}
    assert peer_relay._helper_request(TASK, {**fields, "app_shows": "state"})
    with pytest.raises(peer_relay.Refused):
        peer_relay._helper_request(TASK, {**fields, "app_shows": "text"})


@pytest.mark.parametrize("named", [True, False])
def test_a_repeated_helper_request_with_the_wish_closes_the_helper_that_it_finds(placed, monkeypatch, capsys, named):
    """Defect class (#4063): the wish makes the repeat another request, so it is refused, starts twice or is lost."""
    order = b"Follow-up cap: 1.\n"
    placed.path.with_suffix(".prompt").write_bytes(order)
    placed.path.write_text(json.dumps({**json.loads(placed.path.read_text()), "prompt_sha256": store.digest(order)}))
    started = []

    def admit(args, _submission=None):
        started.append(args.task_id)
        store.record_path(args.task_id).write_text(json.dumps({
            "schema_version": 2, "task_id": args.task_id, "run_nonce": "e" * 32, "mode": args.mode, "status": "running",
            "repository": REPO, "repo": args.repo, "placement": {"server": args.server}, "app_shows": "text",
            "parent_task_id": TASK, "parent_run_nonce": NONCE,
        }))
        print(args.task_id, "e" * 32, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "_dispatch", admit)
    command = ["dispatch", "--agent", "claude", "--model", "claude-opus-5-5", "--mode", "read-only", "--worktree",
               "--prompt", "Read this", *(["--task-id", "helper"] if named else [])]
    answers = []
    for flags in ([], [], ["--app-shows", "state"], []):
        assert cli.main([*command, *flags]) == 0, capsys.readouterr()
        answers.append(capsys.readouterr().out)
        shows = json.loads((placed.tasks / f"{started[0]}.json").read_text())["app_shows"]
        assert shows == ("text" if len(answers) < 3 else "state")
    assert len(started) == 1 and len(set(answers)) == 1


def test_placed_helper_registers_on_authority_and_uses_its_own_inbox(placed, monkeypatch, capsys, tmp_path):
    """A peer-local start leaves the helper unknown to the authority, unable to ask or collect a reply."""
    from lu_machinery.fleet_comms import cli as mail
    from lu_machinery.fleet_comms.authority import AuthorityService

    child, run = "placed-helper", "e" * 32
    order = b"Follow-up cap: 1.\n"
    placed.path.with_suffix(".prompt").write_bytes(order)
    placed.path.write_text(json.dumps({**json.loads(placed.path.read_text()), "prompt_sha256": store.digest(order)}))
    plane = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused.db"))
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    starts = []

    def admit(args, submission=None):
        assert store.tasks_dir() == placed.tasks
        assert args.server == "peer" and args.mode == "read-only" and args.repo == "machinery"
        submission.bind(args, args.agent, args.repo, child, args.prompt.encode())
        with submission.writer_held():
            assert submission.request["writer_run"] == NONCE and submission.request["submitter"] == TASK
            starts.append(args.task_id)
        store.record_path(child).write_text(json.dumps({
            "schema_version": 2, "task_id": child, "run_nonce": run, "mode": args.mode, "status": "running",
            "repository": REPO, "repo": args.repo, "placement": {"server": args.server}, **cli._parent_linkage(child),
        }))
        print(child, run, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_dispatch", admit)
    command = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--worktree",
               "--prompt", "Read the documentation", "--task-id"]
    assert cli.main([*command, child]) == 0
    assert capsys.readouterr().out.splitlines() == [child, run]
    assert cli.main([*command, "over-cap"]) == 3
    assert json.loads(capsys.readouterr().out)["error"] == "relay_helper_cap_reached"
    assert starts == [child]
    with monkeypatch.context() as host, AuthorityService(root=plane) as service:
        host.setenv("LU_TASKS_DIR", str(placed.tasks))
        service.create_channel("cto")
        service.publish_message(sender=TASK, body="instructions", channel="cto", recipients=(child,),
                                idempotency_key="to-helper")
    # The read-only launch broker runs Fleet on the host with the child's identity.
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV)
    monkeypatch.setenv(ownership.TASK_ID_ENV, child)
    monkeypatch.setenv("LU_PLACED_LAUNCH", f"{child}:{placement.run_hash(child, run)}:1")
    assert mail.main(["deliveries", "receive", "--recipient", child, "--worker-id", child]) == 0
    delivery = json.loads(capsys.readouterr().out)["delivery"]
    assert delivery["body"] == "instructions"
    assert mail.main(["deliveries", "ack", delivery["delivery_id"], "--worker-id", child,
                      "--fence-token", str(delivery["fence_token"])]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
    assert mail.main(["channel", "publish", "cto", "question: details?", "--sender", child, "--recipient", TASK,
                      "--source", "read-only-worker", "--kind", "question", "--idempotency-key", "ask-helper"]) == 0
    assert json.loads(capsys.readouterr().out)["sender"] == child
    assert mail.main(["deliveries", "receive", "--recipient", TASK, "--worker-id", TASK]) != 0
    monkeypatch.setenv("LU_PLACED_LAUNCH", f"{child}:{placement.run_hash(child, 'f' * 32)}:1")
    assert mail.main(["deliveries", "receive", "--recipient", child, "--worker-id", child]) != 0


@pytest.mark.parametrize("operation", ["status", "wait", "cancel"])
def test_placed_parent_follows_only_its_queued_helper(placed, monkeypatch, capsys, operation):
    """A queued helper has a ticket but no task record. Its owner must be checked before following or signalling."""
    from lu_machinery.dispatcher import queue, worker

    child, run = "helper", "e" * 32
    with monkeypatch.context() as host:
        host.setenv("LU_TASKS_DIR", str(placed.tasks))
        queue.directory().mkdir()
        path = queue.directory() / "queued.json"
    ticket = {"task_id": child, "run_nonce": run, "mode": "read-only", "review": False, "pr": None, "pinned_head": None,
              "agent": "codex", "model": "gpt-6.2-sol", "repo": "machinery", "server": "peer", "servers": ["peer"],
              "submitter": TASK, "writer_run": NONCE, "brief_sha256": "b" * 64, "limits": ["load"], "tries": 1,
              "queued_at": "2026-12-01T10:00:00Z", "cancelling": False, "file": path.name,
              "pid": os.getpid(), "process_start": worker._identity(os.getpid())}
    args = [operation, child, "--run-nonce", run]
    if operation == "wait":
        args += ["--timeout", "1"]
    for change in ({"writer_run": "f" * 32}, {"submitter": "foreign"}, {"server": "another"}, {"repo": "other"}):
        path.write_text(json.dumps(ticket | change))
        assert cli.main(args) != 0
        assert "queued" not in capsys.readouterr().out and path.exists()
    path.write_text(json.dumps(ticket))
    assert cli.main(args) == (124 if operation == "wait" else 0)
    answer = json.loads(capsys.readouterr().out)
    assert answer["status"] == ("cancelled" if operation == "cancel" else "queued")
    assert answer["run_nonce"] == run and "brief_sha256" not in answer
    assert path.exists() == (operation != "cancel")


def test_queued_helper_must_still_belong_to_a_live_writer_at_admission(placed, monkeypatch):
    """The queue must refuse to start a helper after a parent replacement, move or settlement."""
    from lu_machinery.dispatcher import queue

    monkeypatch.setenv("LU_TASKS_DIR", str(placed.tasks))
    parent = json.loads(placed.path.read_text())
    job = queue.Submission([])
    job.ticket = {"writer_run": NONCE, "submitter": TASK, "mode": "read-only", "review": False,
                  "repo": "machinery", "server": "peer", "branch": None, "pr": None, "pinned_head": None}
    with job.writer_held():
        assert cli._parent_linkage("queued-helper")["parent_run_nonce"] == NONCE
    for change in ({"run_nonce": "f" * 32}, {"placement": {"server": "another"}}, {"status": "done"}):
        placed.path.write_text(json.dumps(parent | change))
        with pytest.raises(ValueError, match=r"^queued_(review_writer_ended|helper_not_owned):"), job.writer_held():
            pytest.fail("the queue started an orphan helper")


def test_placed_helper_wait_returns_only_exact_runs_sealed_result(placed, capsys):
    """A registered ordinary helper must be readable by its parent without granting review access."""
    child, run = "helper", "e" * 32
    answer = b"sealed answer"
    record = {"schema_version": 2, "task_id": child, "run_nonce": run, "status": "done", "mode": "read-only",
              "repo": "machinery", "repository": REPO, "repository_id": REPO, "parent_task_id": TASK, "parent_run_nonce": NONCE,
              "placement": {"server": "peer"}, "result_sha256": store.digest(answer)}
    (placed.tasks / f"{child}.result").write_bytes(answer)
    path = placed.tasks / f"{child}.json"
    command = ["wait", child, "--run-nonce", run, "--reply"]
    path.write_text(json.dumps(record | {"parent_run_nonce": "f" * 32}))
    assert cli.main(command) == 3
    assert "sealed answer" not in capsys.readouterr().out
    path.write_text(json.dumps(record))
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)["result"] == answer.decode()
    (placed.tasks / f"{child}.result").write_bytes(b"tampered")
    assert cli.main(command) == 0
    assert "result_unavailable" in json.loads(capsys.readouterr().out)


def test_placed_usage_reads_only_own_numeric_allowance(placed, monkeypatch, capsys):
    """The peer lacks private probes. A fresh read must select the launch account on main and project only numbers."""
    from lu_machinery.agent_runtime import model_pause
    from lu_machinery.fleet import usage

    placed.path.write_text(json.dumps({**json.loads(placed.path.read_text()), "codex_account": "b-sub"}))
    calls = []

    def reading(lane, *, account):
        calls.append((lane, account))
        return 12.5

    monkeypatch.setattr(model_pause, "weekly_used_pct_reading", reading)
    monkeypatch.setattr(usage, "_attach_status_observations", lambda *_: pytest.fail("peer read private tools"))
    monkeypatch.setattr("lu_machinery.api.subscription_usage.refresh_provider_usage_data",
                        lambda *_: pytest.fail("peer tried to probe subscriptions"))
    monkeypatch.setattr("lu_machinery.api.subscription_usage.refresh_api_account_data", lambda *_: None)
    assert usage.main(["json", "--fresh"]) == 0
    assert json.loads(capsys.readouterr().out) == {"remaining_pct": 87.5}
    assert calls == [("codex:b", None)]
    monkeypatch.setattr(model_pause, "weekly_used_pct_reading", lambda *_a, **_kw: None)
    assert usage.main(["show"]) == 1
    assert not capsys.readouterr().out


def test_running_helper_control_never_signals_a_foreign_parent_or_replacement(placed, monkeypatch, capsys):
    """Cancellation by name must freeze the authorized run before signalling, even if the ID is reused."""
    from lu_machinery.dispatcher import worker

    child, run = "running-helper", "e" * 32
    record = {"schema_version": 2, "task_id": child, "run_nonce": run, "status": "running", "mode": "read-only",
              "repo": "machinery", "repository": REPO, "parent_task_id": TASK, "parent_run_nonce": NONCE,
              "placement": {"server": "peer"}}
    path = placed.tasks / f"{child}.json"
    cancelled = []

    def cancel(task, nonce):
        cancelled.append((task, nonce))
        return {**record, "status": "cancelled"}

    monkeypatch.setattr(worker, "cancel", cancel)
    path.write_text(json.dumps(record))
    assert cli.main(["status", child]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "running"
    for change in ({"parent_task_id": "foreign"}, {"parent_run_nonce": "a1" * 16},
                   {"mode": "workspace-write"}, {"require_review_verdict": True}, {"placement": {"server": "another"}}):
        path.write_text(json.dumps(record | change))
        assert cli.main(["cancel", child]) != 0
    path.write_text(json.dumps(record))
    assert cli.main(["cancel", child, "--run-nonce", "f" * 32]) != 0
    assert cli.main(["cancel", child]) == 0
    assert cancelled == [(child, run)]


def test_reader_meter_uses_bound_broker_without_account_selector(placed, monkeypatch, capsys, tmp_path):
    """The provider cannot reach SSH. Only a fixed broker read may cross its boundary."""
    from lu_machinery.dispatcher import write_boundary as wb
    from lu_machinery.fleet import usage

    broker = wb._Broker.__new__(wb._Broker)
    broker.deferred_delivery = tmp_path / "deferred"
    monkeypatch.setattr(wb, "project_interpreter", lambda: Path(sys.executable))
    monkeypatch.setenv(wb.BROKER_ENV, "socket")
    monkeypatch.setattr(usage, "read_budget", lambda **_: pytest.fail("provider probed private tooling"))

    def run(argv, key):
        assert argv[1:] == ["-I", "-m", "lu_machinery.fleet.usage", "json"]
        return {"returncode": 0, "stdout": '{"remaining_pct":43}', "stderr": ""}

    def call(verb, payload):
        assert verb in wb._BROKER_VERBS
        return getattr(broker, "_" + verb.replace("-", "_"))(payload)

    monkeypatch.setattr(broker, "_run", run)
    monkeypatch.setattr(wb, "broker_call", call)
    assert usage.main(["json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"remaining_pct": 43}
    with pytest.raises(wb._BrokerRefusal):
        broker._fleet_usage({"account": "other"})


def test_placed_diagnostics_never_read_private_inventory(placed, monkeypatch, capsys):
    """The diagnostic commands must not enumerate accounts or try to refresh a fleet snapshot."""
    from lu_machinery.fleet import usage

    monkeypatch.setattr(usage, "doctor", lambda: pytest.fail("read private inventory"))
    monkeypatch.setattr(usage, "read_budget", lambda **_: pytest.fail("read fleet snapshot"))
    for command in ("doctor", "qa"):
        assert usage.main([command]) == 1
        assert not capsys.readouterr().out


def test_usage_rejects_replaced_turn_and_foreign_selectors(placed, monkeypatch, capsys):
    """Turns have no writer scope. A replacement must not inherit the previous turn's meter access."""
    from lu_machinery.agent_runtime import model_pause
    from lu_machinery.fleet import usage

    record = {**json.loads(placed.path.read_text()), "orchestrator": {}, "codex_account": "sub"}
    placed.path.write_text(json.dumps(record))
    monkeypatch.setenv("LU_INBOX_WORKER", f"{TASK}-{NONCE}")
    monkeypatch.setattr(model_pause, "weekly_used_pct_reading", lambda *_a, **_kw: 18)
    assert usage.main(["json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"remaining_pct": 82}
    code, _ = peer_relay.review_call("usage", {"account": "other"})
    assert code != 0
    placed.path.write_text(json.dumps({**record, "run_nonce": "b" * 32}))
    assert usage.main(["json"]) == 1
    assert not capsys.readouterr().out
