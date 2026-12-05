"""Held worktree-lock identity includes the lock directory (#8663).

``worktree_lock`` refuses a reentry on this thread instead of waiting on
itself. Holding a path's lock in directory A must not count as holding it in
directory B, while the same directory spelled another way is the same lock.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lu_machinery.guardrails import worktree_containment
from lu_machinery.orchestration import worktree_claims


@pytest.fixture
def registered_trees(tmp_path, monkeypatch):
    trees = [tmp_path]
    monkeypatch.setattr(worktree_containment, "resolve_main_root", lambda _path: tmp_path)
    monkeypatch.setattr(worktree_containment, "registered_worktrees", lambda _path: trees)
    return trees


def test_holding_a_lock_in_one_dir_is_not_holding_it_in_another(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"

    with worktree_claims.worktree_lock(worktree, lock_dir=tmp_path / "locks-a"):
        # A different lock file is no reentry: nesting it cannot self-deadlock.
        with worktree_claims.worktree_lock(worktree, lock_dir=tmp_path / "locks-b", timeout_s=0.5):
            pass


def test_same_dir_through_another_spelling_is_a_reentry(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    (tmp_path / "locks").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "locks")

    with worktree_claims.worktree_lock(worktree, lock_dir=tmp_path / "locks"):
        with pytest.raises(worktree_claims.WorktreeLockReentry):
            with worktree_claims.worktree_lock(worktree, lock_dir=tmp_path / "alias", timeout_s=0.5):
                pass


@pytest.mark.parametrize("spelling", ["absolute", "relative", "subdir", "symlink", "parent"])
@pytest.mark.parametrize(
    "status", ["spawning", "running", "needs_finalize", "unknown", *sorted(worktree_claims.RELEASED_TASK_STATUSES)]
)
def test_review_input_claim_lifetime_and_real_paths(tmp_path, registered_trees, spelling, status):
    tree = tmp_path / "input-tree"
    tree.mkdir()
    registered_trees.append(tree)
    alias = tmp_path / "different-alias"
    alias.symlink_to(tree, target_is_directory=True)
    inputs = {
        "absolute": str(tree),
        "relative": tree.name,
        "subdir": str(tree / "inputs"),
        "symlink": str(alias),
        "parent": str(tmp_path),
    }[spelling]
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    state = tasks / "review.json"
    state.write_text(
        json.dumps(
            {
                "task_id": "review",
                "run_nonce": "run",
                "status": status,
                "worktree_path": str(tmp_path / "reviewer"),
                "review_contract": {"input_root": inputs},
            }
        )
    )
    # Neither owner exemption nor needs_finalize's settled proof can release inputs.
    refusal = worktree_claims.active_worktree_claim_refusal(
        tree,
        tasks_dir=tasks,
        repo_root=tmp_path,
        owner_task_id="review",
        settled_claim=lambda _record: True,
    )
    assert refusal == (
        None
        if spelling == "parent" or status in worktree_claims.RELEASED_TASK_STATUSES
        else "review input root claimed by active task review"
    )


@pytest.mark.parametrize("review_inputs_only", [False, True])
def test_primary_review_input_does_not_claim_unrelated_linked_tree(tmp_path, registered_trees, review_inputs_only):
    tree = tmp_path / ".worktrees/dispatch/codex/unrelated"
    registered_trees.append(tree)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "review.json").write_text(
        json.dumps({"task_id": "review", "status": "running", "review_contract": {"input_root": str(tmp_path)}})
    )
    assert (
        worktree_claims.active_worktree_claim_refusal(
            tree, tasks_dir=tasks, repo_root=tmp_path, review_inputs_only=review_inputs_only
        )
        is None
    )


@pytest.mark.parametrize("inner_first", [False, True])
@pytest.mark.parametrize("review_inputs_only", [False, True])
def test_nested_review_input_claims_only_deepest_registered_tree(
    tmp_path, registered_trees, inner_first, review_inputs_only
):
    outer = tmp_path / ".worktrees/dispatch/codex/outer"
    inner = outer / ".worktrees/dispatch/codex/inner"
    registered_trees.extend([inner, outer] if inner_first else [outer, inner])
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "review.json").write_text(
        json.dumps({"task_id": "review", "status": "running", "review_contract": {"input_root": str(inner / "inputs")}})
    )
    for tree, expected in ((outer, None), (inner, "review input root claimed by active task review")):
        assert (
            worktree_claims.active_worktree_claim_refusal(
                tree, tasks_dir=tasks, repo_root=tmp_path, review_inputs_only=review_inputs_only
            )
            == expected
        )


@pytest.mark.parametrize(
    "contract", [[], "invalid", {}, {"input_root": 7}, {"input_root": ""}, {"input_root": "\u0000"}]
)
def test_malformed_active_review_contract_fails_closed(tmp_path, contract):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "review.json").write_text(json.dumps({"status": "running", "review_contract": contract}))
    assert (
        worktree_claims.active_worktree_claim_refusal(
            tmp_path / "inputs",
            tasks_dir=tasks,
            repo_root=tmp_path,
        )
        == f"task record {tasks / 'review.json'} unreadable; refusing worktree removal"
    )


@pytest.mark.parametrize("review_inputs_only", [False, True])
@pytest.mark.parametrize("status", ["running", "needs_finalize", *sorted(worktree_claims.RELEASED_TASK_STATUSES)])
def test_review_attempt_inputs_claim_their_trees_until_terminal(tmp_path, registered_trees, review_inputs_only, status):
    """#9597: the manifest and code checkout claim their trees like the input root."""
    manifest_tree = tmp_path / ".worktrees/dispatch/codex/manifest"
    code_tree = tmp_path / ".worktrees/dispatch/claude/driver"
    unrelated = tmp_path / ".worktrees/dispatch/codex/unrelated"
    registered_trees.extend([manifest_tree, code_tree, unrelated])
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "review.json").write_text(
        json.dumps(
            {
                "task_id": "review",
                "run_nonce": "run",
                "status": status,
                "review_contract": {"input_root": str(tmp_path / "inputs")},
                "review_input_paths": [str(manifest_tree / "review.yaml"), str(code_tree), str(tmp_path)],
            }
        )
    )
    released = status in worktree_claims.RELEASED_TASK_STATUSES
    for tree, expected in (
        (manifest_tree, None if released else "review attempt input claimed by active task review"),
        (code_tree, None if released else "review attempt input claimed by active task review"),
        # A primary-checkout input claims no linked tree.
        (unrelated, None),
    ):
        assert (
            worktree_claims.active_worktree_claim_refusal(
                tree,
                tasks_dir=tasks,
                repo_root=tmp_path,
                owner_task_id="review",
                settled_claim=lambda _record: True,
                review_inputs_only=review_inputs_only,
            )
            == expected
        )


@pytest.mark.parametrize("review_inputs_only", [False, True])
def test_rootless_isolated_contract_preserves_worker_claim(tmp_path, review_inputs_only):
    tree = tmp_path / "worker"
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "review.json").write_text(
        json.dumps(
            {
                "task_id": "review",
                "status": "running",
                "worktree_path": str(tree),
                "review_access": "isolated",
                "review_contract": {"prompt_sha256": "a" * 64},
            }
        )
    )
    refusal = worktree_claims.active_worktree_claim_refusal(
        tree,
        tasks_dir=tasks,
        repo_root=tmp_path,
        review_inputs_only=review_inputs_only,
    )
    assert refusal == (None if review_inputs_only else "worktree claimed by active task review")


def test_non_record_json_beside_the_records_never_blocks_removal_but_a_truncated_record_refuses(tmp_path):
    """A worker's JSON proof list in the task-record directory refused every settlement removal."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    tree = tmp_path / "worker"
    (tasks / "worker.json").write_text(json.dumps({"task_id": "worker", "status": "done", "worktree_path": str(tree)}))
    (tasks / "other.cli-proof.json").write_text(json.dumps({"proofs": [{"worktree": str(tree), "ok": True}]}))
    assert worktree_claims.active_worktree_claim_refusal(tree, tasks_dir=tasks, repo_root=tmp_path) is None
    # An array is not foreign: it may hold a record, so it refuses as a damaged one does (#1440).
    (tasks / "other.cli-proof.json").write_text(json.dumps([{"worktree": str(tree), "ok": True}]))
    assert (
        worktree_claims.active_worktree_claim_refusal(tree, tasks_dir=tasks, repo_root=tmp_path)
        == f"task record {tasks / 'other.cli-proof.json'} unreadable; refusing worktree removal"
    )
    (tasks / "other.cli-proof.json").unlink()
    (tasks / "other.json").write_text('{"task_id": "other", "status": "running", "worktree_path": ')
    assert (
        worktree_claims.active_worktree_claim_refusal(tree, tasks_dir=tasks, repo_root=tmp_path)
        == f"task record {tasks / 'other.json'} unreadable; refusing worktree removal"
    )


@pytest.mark.parametrize("unreadable", ["invalid-json", "permission"])
def test_unreadable_review_record_fails_closed(tmp_path, monkeypatch, unreadable):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    state = tasks / "review.json"
    state.write_text('{"status": "running", "review_contract":')
    if unreadable == "permission":
        read = Path.read_bytes

        def denied(path):
            if path == state:
                raise PermissionError("test denial")
            return read(path)

        monkeypatch.setattr(Path, "read_bytes", denied)
    assert (
        worktree_claims.active_worktree_claim_refusal(
            tmp_path / "inputs",
            tasks_dir=tasks,
            repo_root=tmp_path,
        )
        == f"task record {tasks / 'review.json'} unreadable; refusing worktree removal"
    )


def test_shared_remover_preserves_review_inputs_then_releases(tmp_path, registered_trees, monkeypatch):
    from tests.orchestration.test_worktree_claims_cli import _linked, _primary, configure_state_anchor

    monkeypatch.delenv("TMPDIR", raising=False)
    configure_state_anchor(tmp_path / "state-anchor", monkeypatch)
    primary = _primary(tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    state = tasks / "review.json"
    tree = _linked(primary, "codex/inputs", tmp_path / "inputs")
    registered_trees.append(tree)
    record = {"status": "running", "task_id": "review", "review_contract": {"input_root": str(tree)}}
    calls = []
    real_run = worktree_claims.safe_git

    def observing_runner(argv, **kwargs):
        calls.append(argv)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(worktree_claims, "safe_git", observing_runner)

    def remove():
        return worktree_claims.remove_unclaimed_worktree(
            tree,
            repo_root=primary,
            control_root=primary,
            tasks_dir=tasks,
            lock_dir=tmp_path / "locks",
            owner_task_id=None,
            reason="test",
        )

    state.write_text(json.dumps(record))
    assert remove().action == "skipped"
    assert not any(argv[:2] == ["worktree", "remove"] for argv in calls)
    record["status"] = "failed"
    state.write_text(json.dumps(record))
    assert remove().action == "removed"
    assert any(argv[:2] == ["worktree", "remove"] for argv in calls)


def test_plan_lock_probe_is_read_only_and_releases_its_probe(tmp_path):
    tree, locks = tmp_path / "inputs", tmp_path / "locks"
    assert worktree_claims.existing_worktree_lock_refusal(tree, lock_dir=locks) is None
    assert not locks.exists()
    with worktree_claims.worktree_lock(tree, lock_dir=locks):
        assert worktree_claims.existing_worktree_lock_refusal(tree, lock_dir=locks) == worktree_claims.LOCK_BUSY
    assert worktree_claims.existing_worktree_lock_refusal(tree, lock_dir=locks) is None
    with worktree_claims.worktree_lock(tree, lock_dir=locks, timeout_s=0):
        pass


@pytest.mark.parametrize("failure", ["open", "flock"])
def test_plan_lock_probe_fails_closed_on_unreadable_lock(tmp_path, monkeypatch, failure):
    tree, locks = tmp_path / "inputs", tmp_path / "locks"
    with worktree_claims.worktree_lock(tree, lock_dir=locks):
        pass

    def denied(*_args):
        raise PermissionError("fixture unreadable lock")

    if failure == "open":
        monkeypatch.setattr(worktree_claims.os, "open", denied)
    else:
        monkeypatch.setattr(worktree_claims.fcntl, "flock", denied)
    assert worktree_claims.existing_worktree_lock_refusal(tree, lock_dir=locks) == worktree_claims.LOCK_UNAVAILABLE


def test_repository_registration_reads_the_primary_and_fails_closed(tmp_path, monkeypatch):
    # #9597: one registration source for the removal guard and dispatch's input and scratch checks.
    seen = []
    trees = [tmp_path, tmp_path / "linked"]
    monkeypatch.setattr(worktree_containment, "resolve_main_root", lambda path: seen.append(path) or tmp_path)
    monkeypatch.setattr(worktree_containment, "registered_worktrees", lambda _path: trees)
    assert worktree_claims.repository_registration(tmp_path / "repo") == (tmp_path, trees)
    assert seen == [tmp_path / "repo"]
    monkeypatch.setattr(worktree_containment, "registered_worktrees", lambda _path: [])
    with pytest.raises(ValueError, match="worktree registration unavailable"):
        worktree_claims.repository_registration(tmp_path)

    def outside_git(_path):
        raise worktree_containment.NotAGitRepositoryError("fixture outside git")

    monkeypatch.setattr(worktree_containment, "resolve_main_root", outside_git)
    with pytest.raises(ValueError, match="worktree registration unavailable"):
        worktree_claims.repository_registration(tmp_path)


def test_disjoint_worktree_remove_and_create_no_lock_convoy(tmp_path, monkeypatch):
    """Defect class: repository-wide lock contention."""
    import threading

    from lu_machinery.dispatcher import git as dispatcher_git
    from lu_machinery.fleet import ignored_task_output
    from tests.orchestration.test_worktree_claims_cli import _git, _primary, configure_state_anchor

    state_root = configure_state_anchor(tmp_path / "state-anchor", monkeypatch)
    primary = _primary(tmp_path)
    head = _git(primary, "rev-parse", "HEAD")
    tasks = state_root / "batch_state" / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    lock_dir = worktree_claims.repository_lock_dir(state_root)

    tree_a = primary / ".worktrees" / "dispatch" / "codex" / "disjoint-a"
    tree_b = primary / ".worktrees" / "dispatch" / "codex" / "disjoint-b"
    tree_c = primary / ".worktrees" / "dispatch" / "codex" / "disjoint-c"
    dispatcher_git.create_worktree(primary, tree_a, "codex/disjoint-a", head)
    # Seed a helper creator + finished task so tree_a exercises the full removal pipeline.
    (tasks / "disjoint-a.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "task_id": "disjoint-a",
                "run_nonce": "nonce-a",
                "status": "done",
                "worktree_path": str(tree_a),
                "worktree_start_sha": head,
                "options": {},
            }
        ),
        encoding="utf-8",
    )

    # 1. Removal paused in artifact preservation on tree_a must not block create_worktree on disjoint tree_b.
    entered_preserve = threading.Event()
    release_preserve = threading.Event()
    real_preserve = ignored_task_output.preserve_worktree_artifacts

    def gated_preserve(worktree, *args, **kwargs):
        if Path(worktree).resolve() == tree_a.resolve():
            entered_preserve.set()
            assert release_preserve.wait(timeout=10), "timed out waiting to release preserve gate"
        return real_preserve(worktree, *args, **kwargs)

    monkeypatch.setattr(ignored_task_output, "preserve_worktree_artifacts", gated_preserve)
    removal_result: list[worktree_claims.WorktreeRemoval] = []

    def remove_a() -> None:
        removal_result.append(
            worktree_claims.remove_unclaimed_worktree(
                tree_a,
                repo_root=primary,
                control_root=state_root,
                tasks_dir=tasks,
                lock_dir=lock_dir,
                owner_task_id="disjoint-a",
                reason="disjoint test",
            )
        )

    remover = threading.Thread(target=remove_a)
    remover.start()
    try:
        assert entered_preserve.wait(timeout=10), "removal never entered preservation"
        dispatcher_git.create_worktree(primary, tree_b, "codex/disjoint-b", head)
        assert tree_b.is_dir()
    finally:
        release_preserve.set()
        remover.join(timeout=15)
    assert len(removal_result) == 1 and removal_result[0].action == "removed", removal_result
    assert not tree_a.exists()

    # 2. create_worktree paused in deploy_agent_extensions on tree_c must not block removal of disjoint tree_b.
    entered_deploy = threading.Event()
    release_deploy = threading.Event()

    def gated_deploy(path, _commit):
        if Path(path).resolve() == tree_c.resolve():
            entered_deploy.set()
            assert release_deploy.wait(timeout=10), "timed out waiting to release deploy gate"
        return False

    monkeypatch.setattr(dispatcher_git, "deploy_agent_extensions", gated_deploy)
    create_error: list[BaseException] = []

    def create_c() -> None:
        try:
            dispatcher_git.create_worktree(primary, tree_c, "codex/disjoint-c", head, deploy_agents=True)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            create_error.append(exc)

    creator = threading.Thread(target=create_c)
    creator.start()
    try:
        assert entered_deploy.wait(timeout=10), "create_worktree never entered deploy_agent_extensions"
        remove_b = worktree_claims.remove_unclaimed_worktree(
            tree_b,
            repo_root=primary,
            control_root=state_root,
            tasks_dir=tasks,
            lock_dir=lock_dir,
            owner_task_id=None,
            reason="disjoint while deploying",
            lock_timeout_s=1.0,
        )
        assert remove_b.action == "removed", remove_b
        # Same-worktree removal on tree_c STILL fails closed with LOCK_BUSY while tree_c is being created.
        remove_c_busy = worktree_claims.remove_unclaimed_worktree(
            tree_c,
            repo_root=primary,
            control_root=state_root,
            tasks_dir=tasks,
            lock_dir=lock_dir,
            owner_task_id=None,
            reason="same tree busy check",
            lock_timeout_s=0.0,
        )
        assert remove_c_busy.action == "skipped" and remove_c_busy.reason == worktree_claims.LOCK_BUSY
    finally:
        release_deploy.set()
        creator.join(timeout=15)
    assert not create_error, create_error
    assert tree_c.is_dir()
