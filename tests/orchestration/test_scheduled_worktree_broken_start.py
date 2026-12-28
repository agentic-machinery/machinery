"""A stopped Git checkout is neither authored deletions nor permission to discard untracked bytes."""

import json
import os
import time
from functools import partial
from pathlib import Path

import pytest

from lu_machinery.dispatcher import git
from lu_machinery.hygiene import tmp_sweep
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from lu_machinery.orchestration import worktree_claims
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
    (repo / "missing").write_bytes(b"missing\n")
    run("add", ".")
    run("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    head = run("rev-parse", "HEAD")
    run("update-ref", "refs/remotes/origin/main", head)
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


def _stale_lock(path: Path, *, data: bytes = b"", age_s: float = 25 * 3600) -> Path:
    path.write_bytes(data)
    os.utime(path, (time.time() - age_s,) * 2)
    return path


@pytest.mark.parametrize("prefix", [b"", b"orig"])
def test_interrupted_checkout_truncated_file_with_stale_index_lock_is_removed(broken, monkeypatch, prefix):
    """Defect class: interrupted reset leaving one truncated file and a stale empty index.lock stays stuck or fails retry."""
    repo, tree, state = broken
    (tree / "part").write_bytes(prefix)
    lock = _stale_lock(Path(_git(tree, "rev-parse", "--absolute-git-dir")) / "index.lock")
    main_lock = _stale_lock(repo / ".git/index.lock")
    assert [r["task_id"] for r in sweep(False) if r.get("would_remove")] == ["stopped"]
    if prefix:
        real_git, failed = worktree_claims.safe_git, []
        monkeypatch.setattr(worktree_claims, "safe_git", lambda a, **k: (failed.append(1) or (_ for _ in ()).throw(PermissionError("busy"))) if a[:2] == ["worktree", "remove"] and not failed else real_git(a, **k))
        assert sweep(True)[0]["reason"] == "removal_refused" and lock.exists() and tree.exists()
    assert lock.exists() and tree.exists() and main_lock.exists() and sweep(True) == []
    assert not tree.exists() and not lock.exists() and main_lock.exists()
    assert json.loads(state.read_text())["worktree_disposition_reason"] == "interrupted_checkout"
    assert worktree_claims.stale_index_lock_refusal(repo / ".git", repo)[1] is not None


@pytest.mark.parametrize("fault", [
    "fresh_lock", "nonempty_lock", "symlink_lock", "unreadable_lock", "lock_holder",
    "scan_incomplete", "other_lock", "two_prefixes", "prefix_no_lock", "prefix_with_index", "active_task",
])
def test_stale_index_lock_guards_refuse_unsafe_locks_and_other_locks(broken, monkeypatch, fault):
    """Defect class: unsafe, fresh, held, unreadable, or non-index locks removed during broken-start cleanup."""
    repo, tree, state = broken
    admin = Path(_git(tree, "rev-parse", "--absolute-git-dir"))
    if fault in {"two_prefixes", "prefix_no_lock", "prefix_with_index"}:
        (tree / "part").write_bytes(b"orig")
    if fault == "prefix_with_index":
        _git(tree, "read-tree", "--empty")
    lock = None if fault == "prefix_no_lock" else admin / "index.lock"
    if fault == "symlink_lock" and lock is not None:
        lock.symlink_to(_stale_lock(repo / "empty"))
    elif lock is not None:
        _stale_lock(lock, data=b"x" if fault == "nonempty_lock" else b"", age_s=3600 if fault == "fresh_lock" else 25 * 3600)
    if fault == "unreadable_lock":
        original = type(admin).lstat
        monkeypatch.setattr(type(admin), "lstat", lambda p: (_ for _ in ()).throw(PermissionError()) if p == lock else original(p))
    elif fault in {"lock_holder", "scan_incomplete"}:
        monkeypatch.setattr(tmp_sweep, "liveness_snapshot", lambda _p: ([(1, lock)] if fault == "lock_holder" else [], fault == "lock_holder", None))
    elif fault == "other_lock":
        _stale_lock(admin / "HEAD.lock")
    elif fault == "two_prefixes":
        (tree / ".gitignore").write_bytes(b"ign")
    elif fault == "active_task":
        state.write_text(json.dumps(dict(json.loads(state.read_bytes()), status="running")))
        assert sweep(True) == [] and tree.exists() and lock is not None and lock.exists()
        return
    dry, row = sweep(False)[0], sweep(True)[0]
    assert not dry.get("would_remove") and row["reason"] == "removal_refused" and row["detail"] and tree.exists()
    assert fault not in {"two_prefixes", "prefix_no_lock", "prefix_with_index"} or row["detail"] == "file differs from HEAD"
    assert (lock is None or os.path.lexists(lock)) and (fault != "other_lock" or (admin / "HEAD.lock").exists())


def test_interrupted_checkout_with_unpushed_commits_is_retained(broken):
    """Defect class: interrupted checkout whose HEAD has commits on no remote is removed instead of retained."""
    repo, tree, state = broken
    head = _git(repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "local only")
    _git(repo, "update-ref", "refs/heads/codex/stopped", head)
    state.write_text(json.dumps(dict(json.loads(state.read_bytes()), worktree_start_sha=head)))
    lock = _stale_lock(Path(_git(tree, "rev-parse", "--absolute-git-dir")) / "index.lock")
    dry, row = sweep(False)[0], sweep(True)[0]
    assert not dry.get("would_remove") and "no remote" in (dry.get("detail") or "")
    assert row["reason"] == "removal_refused" and "no remote" in (row.get("detail") or "")
    assert "no remote" in json.loads(state.read_text()).get("worktree_disposition_detail", "") and tree.exists() and lock.exists()

