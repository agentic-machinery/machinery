"""A stopped Git checkout is neither authored deletions nor permission to discard untracked bytes."""

import json
from functools import partial

import pytest

from lu_machinery.dispatcher import git
from lu_machinery.hygiene import tmp_sweep
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.orchestration.test_scheduled_worktree_cleanup import _git


@pytest.fixture
def broken(configured_roots, monkeypatch):
    repo = configured_roots.primary
    tasks = repo / "batch_state/tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setenv("LU_STATE_ROOT", str(repo))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(git, "resolve_repo", lambda key: (repo, {}))
    monkeypatch.setattr(tmp_sweep, "liveness_snapshot", lambda path: ([], True, None))
    run = partial(_git, repo)
    (repo / ".gitignore").write_bytes(b"ignored\n")
    (repo / "part").write_bytes(b"original\r\n")
    run("add", ".")
    run("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    head = run("rev-parse", "HEAD")
    tree = repo / ".worktrees/dispatch/codex/stopped"
    run("worktree", "add", "--no-checkout", "-b", "codex/stopped", str(tree), head)
    (tree / "part").write_bytes((repo / "part").read_bytes())
    state = tasks / "stopped.json"
    state.write_text(json.dumps(dict(
        schema_version=2, task_id="stopped", requested_task_id="stopped", run_nonce="a" * 32,
        agent="codex", mode="read-only", status="failed", never_started_reason="setup_refusal",
        pid=None, provider_pgid=None, repo="test", options={}, worktree_branch="codex/stopped",
        worktree_start_sha=head, worktree_base_sha=head, worktree_path=str(tree),
        worktree_disposition="error", worktree_disposition_reason="settlement_failed",
    )))
    return repo, tree, state


def sweep(apply):
    result = cleanup.settle_terminal_worktrees(apply=apply, github=cleanup.GitHubReads())
    assert result["complete"], result
    return result["trees"]


@pytest.mark.parametrize("locked", [False, True])
def test_retry_removes_only_the_interrupted_checkout_and_keeps_its_branch(broken, locked):
    repo, tree, state = broken
    if locked:
        _git(repo, "worktree", "lock", "--reason", "initializing", str(tree))
        record = json.loads(state.read_text())
        record.update(status="crashed", returncode_reason="dispatch_died_after_admission")
        del record["never_started_reason"]
        state.write_text(json.dumps(record))
        (tree / "part").unlink()
    before = state.read_bytes()
    assert [row["task_id"] for row in sweep(False) if row.get("would_remove")] == ["stopped"]
    assert state.read_bytes() == before and tree.exists()
    assert sweep(True) == []
    assert not tree.exists() and str(tree) not in _git(repo, "worktree", "list", "--porcelain")
    assert _git(repo, "rev-parse", "codex/stopped") == _git(repo, "rev-parse", "main")
    assert json.loads(state.read_text())["worktree_disposition"] == "removed"


@pytest.mark.parametrize("fault", ["edited", "ignored", "index", "detached", "locked", "live", "unknown", "late", "unreadable", "launched"])
def test_failed_start_keeps_unique_bytes_and_uncertain_ownership(broken, monkeypatch, fault):
    repo, tree, state = broken
    if fault == "launched":
        state.write_text(json.dumps(dict(json.loads(state.read_bytes()), provider_started_at="2026-01-02T00:00:00Z")))
    elif fault == "unreadable":
        (tree / "directory").mkdir()
        original = type(tree).iterdir

        def denied(path):
            if path.name == "directory":
                raise PermissionError
            return original(path)

        monkeypatch.setattr(type(tree), "iterdir", denied)
    elif fault == "late":
        def insert(path):
            if not (tree / "late").exists():
                (tree / "late").write_text("only copy")
            return [], True, None

        monkeypatch.setattr(tmp_sweep, "liveness_snapshot", insert)
    elif fault == "edited":
        (tree / "part").write_bytes(b"original\n")
    elif fault == "ignored":
        (tree / ".gitignore").write_bytes((repo / ".gitignore").read_bytes())
        (tree / "ignored").write_bytes(b"unique")
    elif fault == "index":
        (tree / "part").write_bytes(b"only in index")
        _git(tree, "add", "part")
        (tree / "part").write_bytes((repo / "part").read_bytes())
    elif fault == "detached":
        orphan = _git(repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                      "commit-tree", "HEAD~^{tree}", "-m", "unreachable")
        _git(tree, "update-ref", "--no-deref", "HEAD", orphan)
    else:
        _git(repo, "worktree", "lock", "--reason", "manual" if fault == "locked" else "initializing", str(tree))
        if fault != "locked":
            refs = [(1, tree)] if fault == "live" else []
            monkeypatch.setattr(tmp_sweep, "liveness_snapshot", lambda path: (refs, fault == "live", None))
    assert not sweep(False)[0].get("would_remove")
    row, = sweep(True)
    assert row["reason"] == "removal_refused" and row["detail"], row
    assert (tree / "part").is_file()
    if fault in {"locked", "live", "unknown"}:
        assert "locked " in _git(repo, "worktree", "list", "--porcelain")
